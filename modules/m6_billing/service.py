"""Module 6 service layer: UF-3 Prorated Warranty Calculator, Invoicing, Settlement & Voiding."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP

from flask import current_app
import psycopg

from core.audit import log_audit
from core.database import db_connection, next_prefixed_id, now_myt, today_myt
from core.validators import MAX_DECIMAL_10_2, MAX_INT32, parse_date, parse_decimal, parse_int, quantize_2dp, too_long
from modules.m2_inventory.service import sync_prime_battery_stock

WARRANTY_MAX_YEARS = Decimal("8.0")
WARRANTY_MAX_KM = Decimal("160000")
DAYS_PER_YEAR = Decimal("365.25")
DAYS_PER_MONTH = Decimal("30.4375")
SOH_THRESHOLD = Decimal("70.00")
TIER1_MAX_U = Decimal("0.5000")
TIER2_MAX_U = Decimal("1.0000")
MAX_COPAY_PCT = Decimal("95.00")

VALID_PAYMENT_STATUSES = ("Draft", "Unpaid", "Partially_Paid", "Settled", "Voided")
VALID_CLAIM_STATUSES = ("No_Claim", "Pending_OEM", "Warranty_Approved", "Warranty_Rejected")
VALID_COVERAGE_TYPES = ("Not_Applicable", "Fully_Covered", "Prorated_CoPay", "Out_Of_Warranty")


def _q4(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def calculate_prorated_warranty(
    *,
    registration_date: date | str,
    invoice_date: date | datetime | str,
    claim_mileage_km: int | str,
    tested_soh_pct: Decimal | float | str | None,
    battery_price: Decimal | float | str = Decimal("0.00"),
    other_parts_subtotal: Decimal | float | str = Decimal("0.00"),
    labor_subtotal: Decimal | float | str = Decimal("0.00"),
    discount_amount: Decimal | float | str = Decimal("0.00"),
    has_battery_swap: bool | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 6.5 (UF-3): 8-Year / 160,000 km Prorated Warranty Eligibility & Settlement Calculator."""
    reg_date = parse_date(registration_date)
    inv_date = parse_date(invoice_date)

    if reg_date is None or inv_date is None:
        return False, "ERR-6.5", "[ERR-6.5] Invalid registration_date or invoice_date (expected YYYY-MM-DD).", None

    if inv_date < reg_date:
        return False, "ERR-6.5", "[ERR-6.5] Invoice_Date cannot be earlier than Vehicle Registration_Date.", None

    mileage = claim_mileage_km if isinstance(claim_mileage_km, int) else parse_int(claim_mileage_km)
    if mileage is None or mileage < 0 or mileage > MAX_INT32:
        return False, "ERR-6.5", "[ERR-6.5] Claim_Mileage_km must be between 0 and 2,147,483,647.", None

    soh: Decimal | None = None
    if tested_soh_pct is not None and str(tested_soh_pct).strip() != "":
        soh = parse_decimal(tested_soh_pct)
        if soh is not None:
            soh = quantize_2dp(soh)
        if soh is None or soh < Decimal("0") or soh > Decimal("100"):
            return False, "ERR-6.5", "[ERR-6.5] Tested_SoH_Pct must be between 0.00 and 100.00.", None

    p_bat = parse_decimal(battery_price)
    p_other = parse_decimal(other_parts_subtotal)
    p_labor = parse_decimal(labor_subtotal)
    disc = parse_decimal(discount_amount)
    if any(x is None or x < Decimal("0") or x > MAX_DECIMAL_10_2 for x in (p_bat, p_other, p_labor, disc)):
        return False, "ERR-6.5", f"[ERR-6.5] Monetary amounts must be between 0.00 and {MAX_DECIMAL_10_2}.", None

    p_bat = quantize_2dp(p_bat)
    p_other = quantize_2dp(p_other)
    p_labor = quantize_2dp(p_labor)
    disc = quantize_2dp(disc)
    parts_subtotal = quantize_2dp(p_bat + p_other)

    days_elapsed = Decimal((inv_date - reg_date).days)
    months_elapsed = quantize_2dp(days_elapsed / DAYS_PER_MONTH)
    years_elapsed = quantize_2dp(days_elapsed / DAYS_PER_YEAR)
    r_age_raw = (days_elapsed / DAYS_PER_YEAR) / WARRANTY_MAX_YEARS
    r_km_raw = Decimal(mileage) / WARRANTY_MAX_KM
    u_raw = max(r_age_raw, r_km_raw)
    r_age = _q4(r_age_raw)
    r_km = _q4(r_km_raw)
    u = _q4(u_raw)

    is_battery_claim = soh is not None and (has_battery_swap is True or (has_battery_swap is None and p_bat > Decimal("0.00")))

    if not is_battery_claim:
        # Case 0: Non-Warranty / No Battery Claim
        coverage_type = "Not_Applicable"
        claim_status = "No_Claim"
        copay_pct = Decimal("100.00")
        deduction = Decimal("0.00")
        co_pay = Decimal("0.00")
        case_label = "Case 0: Non-Warranty / No Battery Claim"
    elif soh >= SOH_THRESHOLD:
        # Case 1: Healthy Battery (SoH >= 70.00%)
        coverage_type = "Out_Of_Warranty"
        claim_status = "No_Claim"
        copay_pct = Decimal("100.00")
        deduction = Decimal("0.00")
        co_pay = p_bat if (has_battery_swap or p_bat > Decimal("0.00")) else Decimal("0.00")
        case_label = "Case 1: Healthy Battery (SoH >= 70%)"
    elif u_raw > TIER2_MAX_U:
        # Case 2: Expired Warranty Window (U > 1.00)
        coverage_type = "Out_Of_Warranty"
        claim_status = "Warranty_Rejected"
        copay_pct = Decimal("100.00")
        deduction = Decimal("0.00")
        co_pay = p_bat
        case_label = "Case 2: Expired Warranty Window (U > 1.00)"
    elif u_raw <= TIER1_MAX_U:
        # Case 3: Tier 1 Fully Covered Free Replacement (U <= 0.50)
        coverage_type = "Fully_Covered"
        claim_status = "Warranty_Approved"
        copay_pct = Decimal("0.00")
        deduction = quantize_2dp(p_bat + p_labor)
        co_pay = Decimal("0.00")
        case_label = "Case 3: Tier 1 Fully Covered (U <= 0.50)"
    else:
        # Case 4: Tier 2 Prorated Co-Pay Replacement (0.50 < U <= 1.00)
        coverage_type = "Prorated_CoPay"
        claim_status = "Pending_OEM"
        copay_pct = min(MAX_COPAY_PCT, quantize_2dp(u * Decimal("100")))
        co_pay = quantize_2dp(p_bat * copay_pct / Decimal("100"))
        deduction = quantize_2dp(p_bat - co_pay)
        case_label = "Case 4: Tier 2 Prorated Co-Pay (0.50 < U <= 1.00)"

    max_disc = max(Decimal("0.00"), quantize_2dp((parts_subtotal + p_labor) - deduction))
    if disc > max_disc:
        return False, "ERR-6.5", f"[ERR-6.5] Discount_Amount (RM {disc:,.2f}) cannot exceed billable charges (RM {max_disc:,.2f}).", None

    grand_total = max(Decimal("0.00"), quantize_2dp((parts_subtotal + p_labor) - deduction - disc))
    oem_subsidy_pct = quantize_2dp(Decimal("100.00") - copay_pct) if coverage_type in ("Fully_Covered", "Prorated_CoPay") else Decimal("0.00")

    payload = {
        "registration_date": reg_date,
        "invoice_date": inv_date,
        "days_elapsed": int(days_elapsed),
        "months_elapsed": months_elapsed,
        "years_elapsed": years_elapsed,
        "claim_mileage_km": mileage,
        "tested_soh_pct": soh,
        "r_age": r_age,
        "r_km": r_km,
        "u": u,
        "dominant_driver": "Mileage" if r_km >= r_age else "Age",
        "case_label": case_label,
        "warranty_coverage_type": coverage_type,
        "warranty_claim_status": claim_status,
        "prorated_copay_pct": copay_pct,
        "oem_subsidy_pct": oem_subsidy_pct,
        "battery_price": p_bat,
        "other_parts_subtotal": p_other,
        "parts_subtotal": parts_subtotal,
        "labor_subtotal": p_labor,
        "discount_amount": disc,
        "warranty_deduction_amt": deduction,
        "co_pay_amount": co_pay,
        "grand_total": grand_total,
    }
    msg = (
        f"[OK-6.5] {case_label}: U={u}, Co-Pay {copay_pct}% (RM {co_pay:,.2f}), "
        f"OEM Subsidy RM {deduction:,.2f}, Grand Total RM {grand_total:,.2f}."
    )
    return True, "OK-6.5", msg, payload


def generate_invoice(
    *,
    workorder_id: str,
    replacement_battery_sn: str | None = None,
    invoice_date: date | datetime | str | None = None,
    claim_mileage_km: int | str | None = None,
    tested_soh_pct: Decimal | float | str | None = None,
    discount_amount: Decimal | float | str = Decimal("0.00"),
    initial_payment_status: str = "Unpaid",
    oem_feedback_remarks: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 6.1: Generate itemized Invoice from Ready QC-passed Work Order with atomic battery swap sync."""
    clean_wo_id = (workorder_id or "").strip()
    if not clean_wo_id:
        return False, "ERR-6.1", "[ERR-6.1] WorkOrder_ID is required.", None

    if initial_payment_status not in ("Draft", "Unpaid"):
        return False, "ERR-6.1", "[ERR-6.1] Initial Payment_Status must be 'Draft' or 'Unpaid'.", None

    if too_long((oem_feedback_remarks or "").strip(), 255):
        return False, "ERR-6.1", "[ERR-6.1] OEM_Feedback_Remarks cannot exceed 255 characters.", None

    clean_bat_sn = (replacement_battery_sn or "").strip().upper() or None
    inv_dt = now_myt()
    if invoice_date is not None and str(invoice_date).strip() != "":
        if isinstance(invoice_date, datetime):
            inv_dt = invoice_date
        elif isinstance(invoice_date, date):
            inv_dt = datetime.combine(invoice_date, datetime.min.time())
        else:
            parsed = parse_date(str(invoice_date))
            if parsed is None:
                return False, "ERR-6.1", "[ERR-6.1] Invalid Invoice_Date format (expected YYYY-MM-DD).", None
            inv_dt = datetime.combine(parsed, datetime.min.time())

    try:
        with db_connection(current_app.config) as conn:
            with conn.transaction():
                wo = conn.execute(
                    """
                    SELECT wo.workorder_id, wo.vehicle_id, wo.servicepkg_id, wo.work_status, wo.qc_result,
                           v.registration_date, v.current_mileage_km, v.battery_serial_no AS current_battery_sn,
                           sp.base_price AS labor_subtotal
                    FROM work_order wo
                    JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
                    JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
                    WHERE wo.workorder_id = %s
                    FOR UPDATE OF wo, v
                    """,
                    (clean_wo_id,),
                ).fetchone()

                if wo is None:
                    return False, "ERR-6.1", f"[ERR-6.1] Work Order {clean_wo_id} not found.", None

                if wo["work_status"] != "Ready" or wo["qc_result"] != "Passed":
                    return (
                        False,
                        "ERR-6.1",
                        f"[ERR-6.1] Cannot generate invoice until Work Order {clean_wo_id} reaches 'Ready' status with 'Passed' QC.",
                        None,
                    )

                existing = conn.execute(
                    """
                    SELECT invoice_id FROM invoice_warranty
                    WHERE workorder_id = %s AND payment_status <> 'Voided'
                    """,
                    (clean_wo_id,),
                ).fetchone()
                if existing is not None:
                    return (
                        False,
                        "ERR-6.1",
                        f"[ERR-6.1] Work Order {clean_wo_id} already has active invoice {existing['invoice_id']}.",
                        None,
                    )

                used_rows = conn.execute(
                    """
                    SELECT wup.part_id, wup.quantity_used, wup.unit_price_snapshot, sp.category
                    FROM workorder_used_part wup
                    JOIN spare_part sp ON sp.part_id = wup.part_id
                    WHERE wup.workorder_id = %s
                    """,
                    (clean_wo_id,),
                ).fetchall()
                used_parts_subtotal = quantize_2dp(
                    sum((Decimal(r["quantity_used"]) * Decimal(r["unit_price_snapshot"]) for r in used_rows), Decimal("0.00"))
                )
                used_part_ids = {r["part_id"] for r in used_rows}

                battery_price = Decimal("0.00")
                other_parts_subtotal = used_parts_subtotal
                has_battery_swap = False
                bat_part_id_to_deduct: str | None = None

                if clean_bat_sn is not None:
                    bat_row = conn.execute(
                        """
                        SELECT bi.battery_serial_no, bi.part_id, bi.pack_status, bi.grade_status,
                               sp.unit_cost, sp.health_status AS part_health_status
                        FROM battery_inventory bi
                        JOIN spare_part sp ON sp.part_id = bi.part_id
                        WHERE bi.battery_serial_no = %s
                        FOR UPDATE OF bi
                        """,
                        (clean_bat_sn,),
                    ).fetchone()
                    if bat_row is None:
                        return False, "ERR-6.1", f"[ERR-6.1] Replacement battery {clean_bat_sn} not found.", None
                    if bat_row["part_health_status"] in ("Quarantined", "Discontinued"):
                        return (
                            False,
                            "ERR-6.1",
                            f"[ERR-6.1] Replacement battery {clean_bat_sn} linked part {bat_row['part_id']} is '{bat_row['part_health_status']}'.",
                            None,
                        )
                    if bat_row["pack_status"] != "In_Stock":
                        return (
                            False,
                            "ERR-6.1",
                            f"[ERR-6.1] Replacement battery {clean_bat_sn} is '{bat_row['pack_status']}', expected 'In_Stock'.",
                            None,
                        )
                    if bat_row["grade_status"] != "Grade A":
                        return (
                            False,
                            "ERR-6.1",
                            f"[ERR-6.1] Replacement battery {clean_bat_sn} is '{bat_row['grade_status']}', only Grade A packs can be installed.",
                            None,
                        )
                    mounted_elsewhere = conn.execute(
                        "SELECT vehicle_id FROM vehicle WHERE battery_serial_no = %s AND vehicle_id <> %s",
                        (clean_bat_sn, wo["vehicle_id"]),
                    ).fetchone()
                    if mounted_elsewhere is not None:
                        return (
                            False,
                            "ERR-6.1",
                            f"[ERR-6.1] Replacement battery {clean_bat_sn} is already mounted in {mounted_elsewhere['vehicle_id']}.",
                            None,
                        )
                    has_battery_swap = True
                    if bat_row["part_id"] in used_part_ids:
                        matched = next(r for r in used_rows if r["part_id"] == bat_row["part_id"])
                        battery_price = quantize_2dp(Decimal(matched["unit_price_snapshot"]))
                        other_parts_subtotal = quantize_2dp(
                            sum(
                                (
                                    Decimal(r["quantity_used"] - (1 if r["part_id"] == bat_row["part_id"] else 0))
                                    * Decimal(r["unit_price_snapshot"])
                                    for r in used_rows
                                ),
                                Decimal("0.00"),
                            )
                        )
                    else:
                        battery_price = quantize_2dp(Decimal(bat_row["unit_cost"]))
                        other_parts_subtotal = used_parts_subtotal
                        bat_part_id_to_deduct = bat_row["part_id"]
                elif tested_soh_pct is not None and str(tested_soh_pct).strip() != "":
                    used_bat = next((r for r in used_rows if r["category"] == "Battery Pack"), None)
                    if used_bat is not None:
                        has_battery_swap = True
                        battery_price = quantize_2dp(Decimal(used_bat["unit_price_snapshot"]))
                        other_parts_subtotal = quantize_2dp(
                            sum(
                                (
                                    Decimal(r["quantity_used"] - (1 if r["part_id"] == used_bat["part_id"] else 0))
                                    * Decimal(r["unit_price_snapshot"])
                                    for r in used_rows
                                ),
                                Decimal("0.00"),
                            )
                        )

                mileage_val = wo["current_mileage_km"] if claim_mileage_km is None or str(claim_mileage_km).strip() == "" else claim_mileage_km
                parsed_mileage = mileage_val if isinstance(mileage_val, int) else parse_int(mileage_val)
                if parsed_mileage is None or parsed_mileage < int(wo["current_mileage_km"]):
                    return (
                        False,
                        "ERR-6.1",
                        f"[ERR-6.1] Claim_Mileage_km ({parsed_mileage}) cannot be less than vehicle odometer ({wo['current_mileage_km']:,} km).",
                        None,
                    )

                ok, code, msg, calc = calculate_prorated_warranty(
                    registration_date=wo["registration_date"],
                    invoice_date=inv_dt.date(),
                    claim_mileage_km=mileage_val,
                    tested_soh_pct=tested_soh_pct,
                    battery_price=battery_price,
                    other_parts_subtotal=other_parts_subtotal,
                    labor_subtotal=Decimal(wo["labor_subtotal"]),
                    discount_amount=discount_amount,
                    has_battery_swap=has_battery_swap,
                )
                if not ok or calc is None:
                    return False, code, msg, None

                final_payment_status = (
                    "Draft"
                    if initial_payment_status == "Draft"
                    else ("Settled" if calc["grand_total"] == Decimal("0.00") else initial_payment_status)
                )
                clean_remarks = (oem_feedback_remarks or "").strip() or None

                invoice_id = next_prefixed_id(
                    conn,
                    "invoice_warranty",
                    "invoice_id",
                    f"INV-{today_myt().year}-",
                    4,
                    start_num=500,
                )
                conn.execute(
                    """
                    INSERT INTO invoice_warranty (
                        invoice_id, workorder_id, replacement_battery_sn, invoice_date,
                        claim_mileage_km, tested_soh_pct, warranty_coverage_type, warranty_claim_status,
                        prorated_copay_pct, parts_subtotal, labor_subtotal, discount_amount,
                        warranty_deduction_amt, co_pay_amount, grand_total, amount_paid,
                        payment_status, oem_feedback_remarks
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        invoice_id,
                        clean_wo_id,
                        clean_bat_sn,
                        inv_dt,
                        calc["claim_mileage_km"],
                        calc["tested_soh_pct"],
                        calc["warranty_coverage_type"],
                        calc["warranty_claim_status"],
                        calc["prorated_copay_pct"],
                        calc["parts_subtotal"],
                        calc["labor_subtotal"],
                        calc["discount_amount"],
                        calc["warranty_deduction_amt"],
                        calc["co_pay_amount"],
                        calc["grand_total"],
                        Decimal("0.00"),
                        final_payment_status,
                        clean_remarks,
                    ),
                )

                if clean_bat_sn is not None:
                    old_sn = wo["current_battery_sn"]
                    if old_sn and old_sn != clean_bat_sn:
                        conn.execute(
                            """
                            UPDATE battery_inventory
                            SET pack_status = 'Refurbishing',
                                bin_location = 'HV-REFURB-INTAKE'
                            WHERE battery_serial_no = %s AND pack_status = 'Installed'
                            """,
                            (old_sn,),
                        )
                    conn.execute(
                        "UPDATE battery_inventory SET pack_status = 'Installed', bin_location = %s WHERE battery_serial_no = %s",
                        (f"VEH-MOUNT-{wo['vehicle_id']}"[:30], clean_bat_sn),
                    )
                    conn.execute(
                        "UPDATE vehicle SET battery_serial_no = %s WHERE vehicle_id = %s",
                        (clean_bat_sn, wo["vehicle_id"]),
                    )
                    if bat_part_id_to_deduct is not None:
                        sync_prime_battery_stock(conn, bat_part_id_to_deduct, -1)

                created = conn.execute(
                    "SELECT * FROM invoice_warranty WHERE invoice_id = %s",
                    (invoice_id,),
                ).fetchone()
    except psycopg.errors.UniqueViolation:
        return False, "ERR-6.1", f"[ERR-6.1] Work Order {clean_wo_id} already has an active invoice.", None

    return (
        True,
        "OK-6.1",
        (
            f"[OK-6.1] Invoice {invoice_id} generated (Parts: RM {calc['parts_subtotal']:,.2f}, "
            f"Labor: RM {calc['labor_subtotal']:,.2f}, Prorated Co-Pay: RM {calc['co_pay_amount']:,.2f}, "
            f"Net Total: RM {calc['grand_total']:,.2f})."
        ),
        dict(created),
    )


def filter_invoices(
    *,
    payment_status: str = "All",
    warranty_claim_status: str = "All",
    warranty_coverage_type: str = "All",
    date_from: str = "",
    date_to: str = "",
    query: str = "",
) -> tuple[bool, str, str, dict | None]:
    """Process 6.2: Search and filter Invoices & Warranty Claims with live receivables and OEM subsidy totals."""
    p_status = (payment_status or "All").strip()
    w_status = (warranty_claim_status or "All").strip()
    c_type = (warranty_coverage_type or "All").strip()
    d_from_str = (date_from or "").strip()
    d_to_str = (date_to or "").strip()
    kw = (query or "").strip()

    if p_status != "All" and p_status not in VALID_PAYMENT_STATUSES:
        return False, "ERR-6.2", f"[ERR-6.2] Invalid Payment_Status filter: {p_status}.", None
    if w_status != "All" and w_status not in VALID_CLAIM_STATUSES:
        return False, "ERR-6.2", f"[ERR-6.2] Invalid Warranty_Claim_Status filter: {w_status}.", None
    if c_type != "All" and c_type not in VALID_COVERAGE_TYPES:
        return False, "ERR-6.2", f"[ERR-6.2] Invalid Warranty_Coverage_Type filter: {c_type}.", None

    d_from = parse_date(d_from_str) if d_from_str else None
    d_to = parse_date(d_to_str) if d_to_str else None
    if d_from_str and d_from is None:
        return False, "ERR-6.2", "[ERR-6.2] Invalid Date_From format (expected YYYY-MM-DD).", None
    if d_to_str and d_to is None:
        return False, "ERR-6.2", "[ERR-6.2] Invalid Date_To format (expected YYYY-MM-DD).", None
    if d_from and d_to and d_from > d_to:
        return False, "ERR-6.2", "[ERR-6.2] Invalid date filter: Date_From cannot be after Date_To.", None

    where_clauses = ["1=1"]
    params: list = []

    if p_status != "All":
        where_clauses.append("iw.payment_status = %s")
        params.append(p_status)
    if w_status != "All":
        where_clauses.append("iw.warranty_claim_status = %s")
        params.append(w_status)
    if c_type != "All":
        where_clauses.append("iw.warranty_coverage_type = %s")
        params.append(c_type)
    if d_from is not None:
        where_clauses.append("iw.invoice_date::date >= %s")
        params.append(d_from)
    if d_to is not None:
        where_clauses.append("iw.invoice_date::date <= %s")
        params.append(d_to)
    if kw:
        like = f"%{kw}%"
        where_clauses.append(
            "(iw.invoice_id ILIKE %s OR iw.workorder_id ILIKE %s OR v.plate_no ILIKE %s OR c.owner_name ILIKE %s)"
        )
        params.extend([like, like, like, like])

    sql = f"""
        SELECT iw.*, wo.vehicle_id, wo.servicepkg_id,
               v.plate_no, v.vehicle_make, v.vehicle_model, v.registration_date,
               c.customer_id, c.owner_name, sp.package_name
        FROM invoice_warranty iw
        JOIN work_order wo ON wo.workorder_id = iw.workorder_id
        JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
        JOIN customer c ON c.customer_id = v.customer_id
        JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
        WHERE {' AND '.join(where_clauses)}
        ORDER BY iw.invoice_date DESC, iw.invoice_id DESC
    """

    with db_connection(current_app.config) as conn:
        rows = [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
        summary_row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN payment_status <> 'Voided' THEN amount_paid ELSE 0 END), 0) AS settled_revenue,
                COALESCE(SUM(CASE WHEN payment_status IN ('Unpaid', 'Partially_Paid') THEN (grand_total - amount_paid) ELSE 0 END), 0) AS outstanding_receivables,
                COALESCE(SUM(CASE WHEN warranty_claim_status = 'Pending_OEM' AND payment_status <> 'Voided' THEN warranty_deduction_amt ELSE 0 END), 0) AS pending_oem_subsidies,
                COALESCE(SUM(CASE WHEN warranty_claim_status = 'Warranty_Approved' AND payment_status <> 'Voided' THEN warranty_deduction_amt ELSE 0 END), 0) AS approved_oem_subsidies,
                COUNT(*) FILTER (WHERE payment_status IN ('Unpaid', 'Partially_Paid')) AS unpaid_count,
                COUNT(*) FILTER (WHERE warranty_claim_status = 'Pending_OEM' AND payment_status <> 'Voided') AS pending_oem_count,
                COUNT(*) FILTER (WHERE warranty_claim_status = 'Warranty_Approved' AND payment_status <> 'Voided') AS approved_oem_count
            FROM invoice_warranty
            """
        ).fetchone()

    summary = dict(summary_row) if summary_row else {
        "settled_revenue": Decimal("0.00"),
        "outstanding_receivables": Decimal("0.00"),
        "pending_oem_subsidies": Decimal("0.00"),
        "approved_oem_subsidies": Decimal("0.00"),
        "unpaid_count": 0,
        "pending_oem_count": 0,
        "approved_oem_count": 0,
    }
    return (
        True,
        "OK-6.2",
        f"[OK-6.2] Displays {len(rows)} matching invoice & warranty record(s).",
        {"invoices": rows, "summary": summary},
    )


def update_invoice_settlement(
    *,
    invoice_id: str,
    issue_draft: bool = False,
    additional_payment_rm: Decimal | float | str | None = None,
    discount_amount: Decimal | float | str | None = None,
    warranty_claim_status: str | None = None,
    oem_feedback_remarks: str | None = None,
    staff_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 6.3: Issue Draft, record payment, apply discount, and process OEM warranty feedback."""
    clean_id = (invoice_id or "").strip()
    if not clean_id:
        return False, "ERR-6.3", "[ERR-6.3] Invoice_ID is required.", None
    if too_long((oem_feedback_remarks or "").strip(), 255):
        return False, "ERR-6.3", "[ERR-6.3] OEM_Feedback_Remarks cannot exceed 255 characters.", None

    with db_connection(current_app.config) as conn:
        with conn.transaction():
            row = conn.execute(
                "SELECT * FROM invoice_warranty WHERE invoice_id = %s FOR UPDATE",
                (clean_id,),
            ).fetchone()
            if row is None:
                return False, "ERR-6.3", f"[ERR-6.3] Invoice {clean_id} not found.", None

            if row["payment_status"] == "Voided":
                return False, "ERR-6.3", f"[ERR-6.3] Cannot modify Voided invoice {clean_id}.", None

            payment_status = row["payment_status"]
            amount_paid = quantize_2dp(Decimal(row["amount_paid"]))
            parts_subtotal = quantize_2dp(Decimal(row["parts_subtotal"]))
            labor_subtotal = quantize_2dp(Decimal(row["labor_subtotal"]))
            discount = quantize_2dp(Decimal(row["discount_amount"]))
            deduction = quantize_2dp(Decimal(row["warranty_deduction_amt"]))
            co_pay = quantize_2dp(Decimal(row["co_pay_amount"]))
            coverage_type = row["warranty_coverage_type"]
            copay_pct = quantize_2dp(Decimal(row["prorated_copay_pct"]))
            claim_status = row["warranty_claim_status"]
            grand_total = quantize_2dp(Decimal(row["grand_total"]))
            remarks = row["oem_feedback_remarks"]

            if issue_draft:
                if payment_status != "Draft":
                    return False, "ERR-6.3", f"[ERR-6.3] Invoice {clean_id} is '{payment_status}', not 'Draft'.", None
                payment_status = "Settled" if grand_total == Decimal("0.00") else "Unpaid"

            if warranty_claim_status is not None and str(warranty_claim_status).strip() != "":
                new_claim_status = warranty_claim_status.strip()
                if new_claim_status not in VALID_CLAIM_STATUSES:
                    return False, "ERR-6.3", f"[ERR-6.3] Invalid Warranty_Claim_Status: {new_claim_status}.", None
                if new_claim_status != claim_status:
                    if claim_status in ("No_Claim", "Warranty_Rejected"):
                        return (
                            False,
                            "ERR-6.3",
                            f"[ERR-6.3] Cannot transition Warranty_Claim_Status from '{claim_status}' to '{new_claim_status}'.",
                            None,
                        )
                    if new_claim_status == "No_Claim":
                        return (
                            False,
                            "ERR-6.3",
                            f"[ERR-6.3] Cannot reset active claim from '{claim_status}' to 'No_Claim'.",
                            None,
                        )
                    if claim_status == "Warranty_Approved" and new_claim_status == "Pending_OEM":
                        return (
                            False,
                            "ERR-6.3",
                            "[ERR-6.3] Cannot revert an approved OEM warranty claim back to 'Pending_OEM'.",
                            None,
                        )
                    claim_status = new_claim_status
                    if new_claim_status == "Warranty_Rejected":
                        bat_co_pay = min(
                            parts_subtotal,
                            quantize_2dp(Decimal(row["warranty_deduction_amt"]) + Decimal(row["co_pay_amount"])),
                        )
                        if bat_co_pay == Decimal("0.00"):
                            used_bat = conn.execute(
                                """
                                SELECT COALESCE(SUM(wup.quantity_used * wup.unit_price_snapshot), 0) AS bat_total
                                FROM workorder_used_part wup
                                JOIN spare_part sp ON sp.part_id = wup.part_id
                                WHERE wup.workorder_id = %s AND sp.category = 'Battery Pack'
                                """,
                                (row["workorder_id"],),
                            ).fetchone()
                            if used_bat is not None and Decimal(used_bat["bat_total"]) > Decimal("0.00"):
                                bat_co_pay = min(parts_subtotal, quantize_2dp(Decimal(used_bat["bat_total"])))
                            elif row["replacement_battery_sn"]:
                                bat_p = conn.execute(
                                    """
                                    SELECT sp.unit_cost FROM battery_inventory bi
                                    JOIN spare_part sp ON sp.part_id = bi.part_id
                                    WHERE bi.battery_serial_no = %s
                                    """,
                                    (row["replacement_battery_sn"],),
                                ).fetchone()
                                if bat_p is not None:
                                    bat_co_pay = min(parts_subtotal, quantize_2dp(Decimal(bat_p["unit_cost"])))
                        deduction = Decimal("0.00")
                        coverage_type = "Out_Of_Warranty"
                        copay_pct = Decimal("100.00")
                        co_pay = bat_co_pay
                        grand_total = max(Decimal("0.00"), quantize_2dp((parts_subtotal + labor_subtotal) - discount))
                        if payment_status == "Settled" and amount_paid < grand_total:
                            payment_status = "Partially_Paid" if amount_paid > Decimal("0.00") else "Unpaid"

            if discount_amount is not None and str(discount_amount).strip() != "":
                parsed_disc = parse_decimal(discount_amount)
                if parsed_disc is None or parsed_disc < Decimal("0.00") or parsed_disc > MAX_DECIMAL_10_2:
                    return False, "ERR-6.3", f"[ERR-6.3] Discount_Amount must be between RM 0.00 and {MAX_DECIMAL_10_2}.", None
                new_disc = quantize_2dp(parsed_disc)
                if new_disc != discount:
                    if payment_status == "Settled":
                        return False, "ERR-6.3", f"[ERR-6.3] Cannot modify Discount_Amount on Settled invoice {clean_id}.", None
                    max_disc = max(Decimal("0.00"), quantize_2dp((parts_subtotal + labor_subtotal) - deduction))
                    if new_disc > max_disc:
                        return False, "ERR-6.3", f"[ERR-6.3] Discount_Amount cannot exceed net billable charges (RM {max_disc:,.2f}).", None
                discount = new_disc
                grand_total = max(Decimal("0.00"), quantize_2dp((parts_subtotal + labor_subtotal) - deduction - discount))
                if grand_total < amount_paid:
                    return (
                        False,
                        "ERR-6.3",
                        f"[ERR-6.3] Discount pushes Grand_Total (RM {grand_total:,.2f}) below Amount_Paid (RM {amount_paid:,.2f}).",
                        None,
                    )
                if payment_status != "Draft" and amount_paid == grand_total:
                    payment_status = "Settled"

            if additional_payment_rm is not None and str(additional_payment_rm).strip() != "":
                if payment_status == "Draft":
                    return (
                        False,
                        "ERR-6.3",
                        f"[ERR-6.3] Cannot record payment on Draft invoice {clean_id}; issue the draft first.",
                        None,
                    )
                pay = parse_decimal(additional_payment_rm)
                if pay is None or pay > MAX_DECIMAL_10_2:
                    return False, "ERR-6.3", f"[ERR-6.3] Additional payment must be > RM 0.00 and <= {MAX_DECIMAL_10_2}.", None
                pay = quantize_2dp(pay)
                if pay <= Decimal("0.00"):
                    return False, "ERR-6.3", "[ERR-6.3] Additional payment must be at least RM 0.01.", None
                if amount_paid + pay > grand_total:
                    outstanding = quantize_2dp(grand_total - amount_paid)
                    return (
                        False,
                        "ERR-6.3",
                        f"[ERR-6.3] Payment amount cannot exceed outstanding balance (RM {outstanding:,.2f}).",
                        None,
                    )
                amount_paid = quantize_2dp(amount_paid + pay)
                payment_status = "Settled" if amount_paid == grand_total else "Partially_Paid"

            if oem_feedback_remarks is not None:
                remarks = oem_feedback_remarks.strip() or None

            conn.execute(
                """
                UPDATE invoice_warranty
                SET warranty_coverage_type = %s,
                    warranty_claim_status = %s,
                    prorated_copay_pct = %s,
                    discount_amount = %s,
                    warranty_deduction_amt = %s,
                    co_pay_amount = %s,
                    grand_total = %s,
                    amount_paid = %s,
                    payment_status = %s,
                    oem_feedback_remarks = %s
                WHERE invoice_id = %s
                """,
                (
                    coverage_type,
                    claim_status,
                    copay_pct,
                    discount,
                    deduction,
                    co_pay,
                    grand_total,
                    amount_paid,
                    payment_status,
                    remarks,
                    clean_id,
                ),
            )
            if staff_id and (claim_status != row["warranty_claim_status"] or discount != quantize_2dp(Decimal(row["discount_amount"]))):
                log_audit(
                    conn,
                    staff_id=staff_id,
                    module_code="M6",
                    action_type="INVOICE_SETTLEMENT_UPDATE",
                    entity_type="INVOICE_WARRANTY",
                    entity_id=clean_id,
                    old_value=f"claim={row['warranty_claim_status']}, discount={row['discount_amount']}, total={row['grand_total']}",
                    new_value=f"claim={claim_status}, discount={discount}, total={grand_total}",
                    remarks=remarks,
                )
            updated = conn.execute(
                "SELECT * FROM invoice_warranty WHERE invoice_id = %s",
                (clean_id,),
            ).fetchone()

    return (
        True,
        "OK-6.3",
        f"[OK-6.3] Invoice {clean_id} updated: status {payment_status}, paid RM {amount_paid:,.2f} / RM {grand_total:,.2f}.",
        dict(updated),
    )


def void_invoice(
    *,
    invoice_id: str,
    remarks: str,
    staff_id: str,
) -> tuple[bool, str, str, dict | None]:
    """Process 6.4: Void Draft/Unpaid invoice with Amount_Paid == 0, log AUDIT_LOG, and unlock Work Order."""
    clean_id = (invoice_id or "").strip()
    clean_remarks = (remarks or "").strip()
    if not clean_id:
        return False, "ERR-6.4", "[ERR-6.4] Invoice_ID is required.", None

    with db_connection(current_app.config) as conn:
        with conn.transaction():
            row = conn.execute(
                "SELECT * FROM invoice_warranty WHERE invoice_id = %s FOR UPDATE",
                (clean_id,),
            ).fetchone()
            if row is None:
                return False, "ERR-6.4", f"[ERR-6.4] Invoice {clean_id} not found.", None

            if row["payment_status"] == "Voided":
                return False, "ERR-6.4", f"[ERR-6.4] Invoice {clean_id} is already Voided.", None

            if (
                Decimal(row["amount_paid"]) > Decimal("0.00")
                or row["payment_status"] == "Partially_Paid"
                or (row["payment_status"] == "Settled" and Decimal(row["grand_total"]) > Decimal("0.00"))
            ):
                return (
                    False,
                    "ERR-6.4",
                    "[ERR-6.4] Financial Audit Lock: Cannot void an invoice with recorded payments.",
                    None,
                )

            if len(clean_remarks) < 10 or too_long(clean_remarks, 255):
                return (
                    False,
                    "ERR-6.4",
                    "[ERR-6.4] Void reason is mandatory and must be 10–255 characters.",
                    None,
                )

            conn.execute(
                """
                UPDATE invoice_warranty
                SET payment_status = 'Voided',
                    oem_feedback_remarks = %s
                WHERE invoice_id = %s
                """,
                (clean_remarks, clean_id),
            )
            if row["replacement_battery_sn"]:
                # shortcut: prior swapped-out pack stays in Refurbishing; only replacement pack is restored to In_Stock
                rep_sn = row["replacement_battery_sn"]
                conn.execute(
                    "UPDATE vehicle SET battery_serial_no = NULL WHERE battery_serial_no = %s",
                    (rep_sn,),
                )
                bat = conn.execute(
                    "SELECT part_id, grade_status FROM battery_inventory WHERE battery_serial_no = %s AND pack_status = 'Installed' FOR UPDATE",
                    (rep_sn,),
                ).fetchone()
                if bat is not None:
                    if bat["grade_status"] == "Grade A":
                        conn.execute(
                            "UPDATE battery_inventory SET pack_status = 'In_Stock', bin_location = 'HV-BUNKER-RETURN' WHERE battery_serial_no = %s",
                            (rep_sn,),
                        )
                        in_used = conn.execute(
                            "SELECT 1 FROM workorder_used_part WHERE workorder_id = %s AND part_id = %s",
                            (row["workorder_id"], bat["part_id"]),
                        ).fetchone()
                        if in_used is None:
                            sync_prime_battery_stock(conn, bat["part_id"], +1)
                    elif bat["grade_status"] == "Grade B":
                        conn.execute(
                            "UPDATE battery_inventory SET pack_status = 'Refurbishing', bin_location = 'HV-REFURB-INTAKE' WHERE battery_serial_no = %s",
                            (rep_sn,),
                        )
                    else:
                        conn.execute(
                            "UPDATE battery_inventory SET pack_status = 'Scrapped', bin_location = 'HV-HAZMAT-QUAR' WHERE battery_serial_no = %s",
                            (rep_sn,),
                        )
                        log_audit(
                            conn,
                            staff_id=staff_id,
                            module_code="M6",
                            action_type="BATTERY_AUTO_QUARANTINE",
                            entity_type="BATTERY_INVENTORY",
                            entity_id=rep_sn,
                            old_value="Pack_Status=Installed",
                            new_value="Pack_Status=Scrapped (Grade C on invoice void)",
                            remarks=clean_remarks,
                        )
            log_audit(
                conn,
                staff_id=staff_id,
                module_code="M6",
                action_type="INVOICE_VOID",
                entity_type="INVOICE_WARRANTY",
                entity_id=clean_id,
                old_value=f"Payment_Status={row['payment_status']}",
                new_value="Payment_Status=Voided",
                remarks=clean_remarks,
            )

    return (
        True,
        "OK-6.4",
        f"[OK-6.4] Invoice {clean_id} voided; Work Order {row['workorder_id']} unlocked for re-billing.",
        {"invoice_id": clean_id, "workorder_id": row["workorder_id"]},
    )


def get_invoice_detail(invoice_id: str) -> dict | None:
    """Fetch full joined invoice, work order, vehicle, customer, package, and used parts for receipt view."""
    with db_connection(current_app.config) as conn:
        row = conn.execute(
            """
            SELECT iw.*, wo.vehicle_id, wo.servicepkg_id, wo.diagnostic_notes, wo.qc_result,
                   v.plate_no, v.vin, v.vehicle_make, v.vehicle_model, v.registration_date,
                   v.current_mileage_km, v.battery_serial_no AS current_battery_sn,
                   c.customer_id, c.owner_name, c.customer_type, c.phone AS customer_phone, c.email AS customer_email,
                   sp.package_name, sp.estimated_labor_hours, sp.base_price AS package_base_price
            FROM invoice_warranty iw
            JOIN work_order wo ON wo.workorder_id = iw.workorder_id
            JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
            JOIN customer c ON c.customer_id = v.customer_id
            JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
            WHERE iw.invoice_id = %s
            """,
            (invoice_id,),
        ).fetchone()
        if row is None:
            return None
        used_parts = [
            dict(r)
            for r in conn.execute(
                """
                SELECT wup.part_id, wup.quantity_used, wup.unit_price_snapshot, sp.part_name, sp.part_sku
                FROM workorder_used_part wup
                JOIN spare_part sp ON sp.part_id = wup.part_id
                WHERE wup.workorder_id = %s
                ORDER BY wup.part_id
                """,
                (row["workorder_id"],),
            ).fetchall()
        ]
    data = dict(row)
    data["used_parts"] = used_parts
    data["replacement_battery_item"] = None
    if row["replacement_battery_sn"]:
        with db_connection(current_app.config) as conn:
            rep_bat = conn.execute(
                """
                SELECT bi.part_id, sp.part_name
                FROM battery_inventory bi
                JOIN spare_part sp ON sp.part_id = bi.part_id
                WHERE bi.battery_serial_no = %s
                """,
                (row["replacement_battery_sn"],),
            ).fetchone()
        if rep_bat is not None and rep_bat["part_id"] not in {u["part_id"] for u in used_parts}:
            used_sum = sum(
                (Decimal(u["quantity_used"]) * Decimal(u["unit_price_snapshot"]) for u in used_parts),
                Decimal("0.00"),
            )
            data["replacement_battery_item"] = {
                "part_id": rep_bat["part_id"],
                "part_name": rep_bat["part_name"],
                "battery_serial_no": row["replacement_battery_sn"],
                "amount": max(Decimal("0.00"), quantize_2dp(Decimal(row["parts_subtotal"]) - used_sum)),
            }
    return data


def list_billable_workorders() -> list[dict]:
    """List Ready QC-passed Work Orders that do not currently have a non-voided invoice."""
    with db_connection(current_app.config) as conn:
        rows = conn.execute(
            """
            SELECT wo.workorder_id, wo.vehicle_id, wo.servicepkg_id,
                   v.plate_no, v.vehicle_make, v.vehicle_model, v.registration_date, v.current_mileage_km,
                   c.owner_name, sp.package_name, sp.base_price AS labor_subtotal
            FROM work_order wo
            JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
            JOIN customer c ON c.customer_id = v.customer_id
            JOIN service_package sp ON sp.servicepkg_id = wo.servicepkg_id
            WHERE wo.work_status = 'Ready'
              AND wo.qc_result = 'Passed'
              AND NOT EXISTS (
                  SELECT 1 FROM invoice_warranty iw
                  WHERE iw.workorder_id = wo.workorder_id AND iw.payment_status <> 'Voided'
              )
            ORDER BY wo.workorder_id
            """
        ).fetchall()
    return [dict(r) for r in rows]


def list_available_replacement_batteries() -> list[dict]:
    """List In_Stock Grade A batteries available for warranty/service replacement."""
    with db_connection(current_app.config) as conn:
        rows = conn.execute(
            """
            SELECT bi.battery_serial_no, bi.part_id, bi.soh_pct, bi.grade_status,
                   sp.part_name, sp.unit_cost
            FROM battery_inventory bi
            JOIN spare_part sp ON sp.part_id = bi.part_id
            WHERE bi.pack_status = 'In_Stock'
              AND bi.grade_status = 'Grade A'
              AND sp.health_status NOT IN ('Quarantined', 'Discontinued')
              AND NOT EXISTS (SELECT 1 FROM vehicle v WHERE v.battery_serial_no = bi.battery_serial_no)
            ORDER BY bi.battery_serial_no
            """
        ).fetchall()
    return [dict(r) for r in rows]


def list_vehicles_for_calculator() -> list[dict]:
    """List active vehicles for UF-3 calculator preset selection."""
    with db_connection(current_app.config) as conn:
        rows = conn.execute(
            """
            SELECT v.vehicle_id, v.plate_no, v.vehicle_make, v.vehicle_model,
                   v.registration_date, v.current_mileage_km, c.owner_name
            FROM vehicle v
            JOIN customer c ON c.customer_id = v.customer_id
            WHERE v.vehicle_status NOT IN ('Sold', 'Decommissioned')
            ORDER BY v.vehicle_id
            """
        ).fetchall()
    return [dict(r) for r in rows]

