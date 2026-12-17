"""Module 2 service layer: Battery Pack & Spare Parts Inventory Control (Processes 2.1–2.5)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import math
import re

from flask import current_app
import psycopg

from core.audit import log_audit
from core.database import db_connection, next_prefixed_id, today_myt
from core.validators import MAX_DECIMAL_10_2, MAX_DECIMAL_12_2, MAX_INT32, parse_decimal, parse_int, quantize_2dp, too_long

VALID_CATEGORIES = (
    "Battery Pack",
    "Inverter",
    "BMS Module",
    "Charging Cable",
    "Thermal Coolant",
)
VALID_GRADES = ("Grade A", "Grade B", "Grade C")
VALID_PACK_STATUSES = ("In_Stock", "Allocated", "Installed", "Refurbishing", "Scrapped")
VALID_HEALTH_STATUSES = ("Serviceable", "Low_Stock", "Quarantined", "Discontinued")
MAX_ORDER_QTY = 1_000_000
BAT_SERIAL_RE = re.compile(r"^BAT-SN-\d{4}-\d{4}$")


def compute_rop(daily_burn_rate: Decimal, lead_time_days: int, safety_stock: int) -> int:
    """Compute Reorder Point = ceil(Daily_Burn_Rate * Lead_Time_Days) + Safety_Stock."""
    burn_d = Decimal(str(daily_burn_rate))
    if burn_d < Decimal("0") or lead_time_days < 1 or safety_stock < 0:
        raise ValueError(
            "[ERR-2.5] Invalid ROP parameters: lead_time_days >= 1, non-negative burn/safety stock."
        )
    return math.ceil(burn_d * Decimal(lead_time_days)) + safety_stock


def compute_soh_and_grade(current_kwh: Decimal, initial_kwh: Decimal) -> tuple[Decimal, str, str]:
    """Compute SoH% (2 d.p.) and derive Grade_Status and initial Pack_Status."""
    soh = ((current_kwh / initial_kwh) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if soh >= Decimal("85.00"):
        return soh, "Grade A", "In_Stock"
    if soh >= Decimal("70.00"):
        return soh, "Grade B", "Refurbishing"
    return soh, "Grade C", "Scrapped"


def sync_prime_battery_stock(c, part_id: str, delta: int) -> int:
    """Adjust SPARE_PART.stock_qty by delta (-1 or +1) under FOR UPDATE and sync Serviceable/Low_Stock."""
    part = c.execute(
        "SELECT stock_qty, reorder_level, health_status FROM spare_part WHERE part_id = %s FOR UPDATE",
        (part_id,),
    ).fetchone()
    if part is None or part["health_status"] == "Discontinued":
        return 0
    new_qty = min(max(int(part["stock_qty"]) + delta, 0), MAX_INT32)
    new_health = part["health_status"]
    if delta < 0 and part["health_status"] == "Serviceable" and new_qty <= int(part["reorder_level"]):
        new_health = "Low_Stock"
    elif delta > 0 and part["health_status"] == "Low_Stock" and new_qty > int(part["reorder_level"]):
        new_health = "Serviceable"
    c.execute(
        "UPDATE spare_part SET stock_qty = %s, health_status = %s WHERE part_id = %s",
        (new_qty, new_health, part_id),
    )
    return delta


def register_spare_part(
    *,
    preferred_vendor_id: str,
    part_sku: str,
    part_name: str,
    category: str,
    nominal_voltage_v: object,
    unit_cost: object,
    daily_burn_rate: object = "0.50",
    safety_stock: object = "0",
    reorder_qty: object = "1",
    stock_qty: object = "0",
    bin_location: str,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.1 (Spare Part): Register a new SPARE_PART SKU with computed ROP."""
    clean_vendor = (preferred_vendor_id or "").strip()
    clean_sku = (part_sku or "").strip()
    clean_name = (part_name or "").strip()
    clean_cat = (category or "").strip()
    clean_bin = (bin_location or "").strip()

    errors: list[str] = []
    if not clean_vendor or not clean_sku or not clean_name or not clean_bin:
        errors.append("Vendor, Part SKU, Part Name, and Bin Location are required.")
    if too_long(clean_sku, 40) or too_long(clean_name, 120) or too_long(clean_bin, 30):
        errors.append("Part_SKU (<=40), Part_Name (<=120), or Bin_Location (<=30) exceeds max length.")
    if clean_cat not in VALID_CATEGORIES:
        errors.append(f"Invalid category '{clean_cat}'.")

    voltage = parse_decimal(nominal_voltage_v)
    if voltage is not None:
        voltage = quantize_2dp(voltage)
    if voltage is None or voltage < Decimal("0") or voltage > Decimal("99999.99"):
        errors.append("Nominal_Voltage_V must be between 0 and 99999.99.")

    cost = parse_decimal(unit_cost)
    if cost is not None:
        cost = quantize_2dp(cost)
    if cost is None or cost <= Decimal("0") or cost > MAX_DECIMAL_10_2:
        errors.append(f"Unit_Cost must be > 0 and <= {MAX_DECIMAL_10_2}.")

    burn_rate = parse_decimal(daily_burn_rate if daily_burn_rate is not None and str(daily_burn_rate).strip() != "" else "0.50")
    if burn_rate is not None:
        burn_rate = quantize_2dp(burn_rate)
    if burn_rate is None or burn_rate < Decimal("0") or burn_rate > Decimal("999999.99"):
        errors.append("Daily_Burn_Rate must be between 0 and 999999.99.")

    safety = parse_int(safety_stock if safety_stock is not None and str(safety_stock).strip() != "" else "0")
    if safety is None or safety < 0 or safety > MAX_INT32:
        errors.append("Safety_Stock must be between 0 and 2,147,483,647.")

    roq = parse_int(reorder_qty)
    if roq is None or roq < 1 or roq > MAX_ORDER_QTY:
        errors.append(f"Reorder_Qty must be between 1 and {MAX_ORDER_QTY:,}.")

    qty = parse_int(stock_qty if stock_qty is not None and str(stock_qty).strip() != "" else "0")
    if qty is None or qty < 0 or qty > MAX_INT32:
        errors.append("Stock_Qty must be between 0 and 2,147,483,647.")

    if errors:
        return False, "ERR-2.1", f"[ERR-2.1] {' '.join(errors)}", None

    def _run(c):
        try:
            with c.transaction():
                vendor = c.execute(
                    "SELECT vendor_id, lead_time_days FROM vendor WHERE vendor_id = %s",
                    (clean_vendor,),
                ).fetchone()
                if vendor is None:
                    return False, "ERR-2.1", f"[ERR-2.1] Preferred vendor '{clean_vendor}' not found.", None

                dup = c.execute(
                    "SELECT part_id FROM spare_part WHERE LOWER(part_sku) = LOWER(%s)",
                    (clean_sku,),
                ).fetchone()
                if dup is not None:
                    return False, "ERR-2.1", f"[ERR-2.1] Duplicate Part_SKU '{clean_sku}' already exists.", None

                rop = compute_rop(burn_rate, vendor["lead_time_days"], safety)
                if rop > MAX_INT32:
                    return False, "ERR-2.1", "[ERR-2.1] Computed Reorder_Level exceeds 2,147,483,647.", None
                health = "Low_Stock" if qty <= rop else "Serviceable"

                part_id = next_prefixed_id(c, "spare_part", "part_id", "PRT-", 3)
                c.execute(
                    """
                    INSERT INTO spare_part (
                        part_id, preferred_vendor_id, part_sku, part_name, category,
                        nominal_voltage_v, unit_cost, daily_burn_rate, safety_stock,
                        reorder_level, reorder_qty, stock_qty, bin_location, health_status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        part_id,
                        clean_vendor,
                        clean_sku,
                        clean_name,
                        clean_cat,
                        voltage,
                        cost,
                        burn_rate,
                        safety,
                        rop,
                        roq,
                        qty,
                        clean_bin,
                        health,
                    ),
                )
        except psycopg.errors.UniqueViolation:
            return False, "ERR-2.1", f"[ERR-2.1] Duplicate Part_SKU '{clean_sku}' already exists.", None
        return (
            True,
            "OK-2.1",
            f"[OK-2.1] Spare part {part_id} ({clean_sku}) registered (ROP: {rop}, Status: {health}).",
            {"part_id": part_id, "part_sku": clean_sku, "reorder_level": rop, "health_status": health},
        )

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)


def register_battery_pack(
    *,
    battery_serial_no: str,
    part_id: str,
    po_id: str | None = None,
    nominal_voltage_v: object,
    initial_capacity_kwh: object,
    current_capacity_kwh: object,
    cycle_count: object = "0",
    bin_location: str,
    staff_id: str | None = None,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.1 (Battery Pack): Register serialized BATTERY_INVENTORY pack with zero double-counting."""
    clean_serial = (battery_serial_no or "").strip().upper()
    clean_part = (part_id or "").strip()
    clean_po = (po_id or "").strip() or None
    clean_bin = (bin_location or "").strip()

    errors: list[str] = []
    if not BAT_SERIAL_RE.match(clean_serial):
        errors.append("Battery_Serial_No must match ^BAT-SN-[0-9]{4}-[0-9]{4}$.")
    if not clean_part or not clean_bin:
        errors.append("Part_ID and Bin_Location are required.")
    if too_long(clean_bin, 30):
        errors.append("Bin_Location cannot exceed 30 characters.")

    voltage = parse_decimal(nominal_voltage_v)
    if voltage is not None:
        voltage = quantize_2dp(voltage)
    if voltage is None or voltage <= Decimal("0") or voltage > Decimal("99999.99"):
        errors.append("Nominal_Voltage_V must be > 0 and <= 99999.99 for BATTERY_INVENTORY.")

    init_cap = parse_decimal(initial_capacity_kwh)
    curr_cap = parse_decimal(current_capacity_kwh)
    if init_cap is not None:
        init_cap = quantize_2dp(init_cap)
    if curr_cap is not None:
        curr_cap = quantize_2dp(curr_cap)
    if init_cap is None or init_cap <= Decimal("0") or init_cap > Decimal("9999.99"):
        errors.append("Initial_Capacity_kWh must be > 0 and <= 9999.99.")
    if curr_cap is None or curr_cap <= Decimal("0") or curr_cap > Decimal("9999.99"):
        errors.append("Current_Capacity_kWh must be > 0 and <= 9999.99.")
    if init_cap is not None and curr_cap is not None and curr_cap > init_cap:
        errors.append("Current_Capacity_kWh cannot exceed Initial_Capacity_kWh.")

    cycles = parse_int(cycle_count if cycle_count is not None and str(cycle_count).strip() != "" else "0")
    if cycles is None or cycles < 0 or cycles > MAX_INT32:
        errors.append("Cycle_Count must be between 0 and 2,147,483,647.")

    def _run(c):
        try:
            with c.transaction():
                if clean_serial and BAT_SERIAL_RE.match(clean_serial):
                    dup = c.execute(
                        "SELECT battery_serial_no FROM battery_inventory WHERE battery_serial_no = %s",
                        (clean_serial,),
                    ).fetchone()
                    if dup is not None:
                        errors.insert(0, f"Duplicate Battery_Serial_No '{clean_serial}'.")

                if errors:
                    return False, "ERR-2.1", f"[ERR-2.1] {' '.join(errors)}", None

                part = c.execute(
                    "SELECT part_id, category, stock_qty, reorder_level, health_status FROM spare_part WHERE part_id = %s FOR UPDATE",
                    (clean_part,),
                ).fetchone()
                if part is None:
                    return False, "ERR-2.1", f"[ERR-2.1] Linked Spare Part '{clean_part}' not found.", None
                if part["category"] != "Battery Pack":
                    return False, "ERR-2.1", f"[ERR-2.1] Linked Spare Part '{clean_part}' must have category 'Battery Pack' (got '{part['category']}').", None
                if part["health_status"] in ("Quarantined", "Discontinued"):
                    return False, "ERR-2.1", f"[ERR-2.1] Linked Spare Part '{clean_part}' is {part['health_status']}.", None

                if clean_po is not None:
                    po = c.execute(
                        "SELECT po_id, po_status FROM purchase_order WHERE po_id = %s FOR UPDATE",
                        (clean_po,),
                    ).fetchone()
                    if po is None:
                        return False, "ERR-2.1", f"[ERR-2.1] Linked Purchase Order '{clean_po}' not found.", None
                    if po["po_status"] != "Received":
                        return False, "ERR-2.1", f"[ERR-2.1] Linked Purchase Order '{clean_po}' must be Received (got '{po['po_status']}').", None
                    po_line = c.execute(
                        "SELECT received_qty, inspection_status FROM po_line_item WHERE po_id = %s AND part_id = %s",
                        (clean_po, clean_part),
                    ).fetchone()
                    if po_line is None or po_line["inspection_status"] not in ("Passed", "Partial_Reject") or int(po_line["received_qty"]) <= 0:
                        return (
                            False,
                            "ERR-2.1",
                            f"[ERR-2.1] Purchase Order '{clean_po}' has no QA-accepted received quantity for '{clean_part}'.",
                            None,
                        )
                    already_logged = c.execute(
                        "SELECT COUNT(*) AS cnt FROM battery_inventory WHERE po_id = %s AND part_id = %s",
                        (clean_po, clean_part),
                    ).fetchone()["cnt"]
                    if int(already_logged) >= int(po_line["received_qty"]):
                        return (
                            False,
                            "ERR-2.1",
                            f"[ERR-2.1] All {po_line['received_qty']} received unit(s) for '{clean_part}' on '{clean_po}' are already serialized.",
                            None,
                        )

                soh_pct, grade_status, pack_status = compute_soh_and_grade(curr_cap, init_cap)
                disposal_remarks = (
                    "Auto-quarantined on intake (<70% SoH)" if pack_status == "Scrapped" else None
                )

                c.execute(
                    """
                    INSERT INTO battery_inventory (
                        battery_serial_no, part_id, po_id, nominal_voltage_v,
                        initial_capacity_kwh, current_capacity_kwh, cycle_count,
                        soh_pct, grade_status, pack_status, bin_location,
                        disposal_remarks, disposed_date
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        CASE WHEN %s = 'Scrapped' THEN CURRENT_DATE ELSE NULL END
                    )
                    """,
                    (
                        clean_serial,
                        clean_part,
                        clean_po,
                        voltage,
                        init_cap,
                        curr_cap,
                        cycles,
                        soh_pct,
                        grade_status,
                        pack_status,
                        clean_bin,
                        disposal_remarks,
                        pack_status,
                    ),
                )

                stock_incremented = False
                if clean_po is None and grade_status == "Grade A":
                    sync_prime_battery_stock(c, clean_part, +1)
                    stock_incremented = True
                elif clean_po is not None and grade_status in ("Grade B", "Grade C"):
                    # PO receipt already counted all accepted units as prime stock; remove non-Grade A packs
                    sync_prime_battery_stock(c, clean_part, -1)

                if pack_status == "Scrapped":
                    log_audit(
                        c,
                        staff_id=staff_id or "STF-000",
                        module_code="M2",
                        action_type="BATTERY_AUTO_QUARANTINE",
                        entity_type="BATTERY_INVENTORY",
                        entity_id=clean_serial,
                        old_value=None,
                        new_value=f"pack_status=Scrapped, grade=Grade C, soh={soh_pct}",
                        remarks=disposal_remarks,
                    )
        except psycopg.errors.UniqueViolation:
            return False, "ERR-2.1", f"[ERR-2.1] Duplicate Battery_Serial_No '{clean_serial}'.", None

        return (
            True,
            "OK-2.1",
            f"[OK-2.1] Pack {clean_serial} registered (SoH: {soh_pct:.2f}%, {grade_status}, {pack_status}).",
            {
                "battery_serial_no": clean_serial,
                "soh_pct": soh_pct,
                "grade_status": grade_status,
                "pack_status": pack_status,
                "stock_incremented": stock_incremented,
            },
        )

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)


def update_spare_part_stocktake(
    *,
    part_id: str,
    stock_qty: object,
    safety_stock: object | None = None,
    daily_burn_rate: object | None = None,
    reorder_qty: object | None = None,
    bin_location: str | None = None,
    stocktake_remarks: str,
    staff_id: str,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.3 (Spare Part): Physical stock-take, ROP parameter tuning & audit log."""
    clean_part = (part_id or "").strip()
    clean_remarks = (stocktake_remarks or "").strip()

    if len(clean_remarks) < 5 or too_long(clean_remarks, 255):
        return (
            False,
            "ERR-2.3",
            "[ERR-2.3] Stocktake_Remarks is mandatory (5–255 characters).",
            None,
        )

    def _run(c):
        with c.transaction():
            part = c.execute(
                """
                SELECT sp.*, v.lead_time_days
                FROM spare_part sp
                JOIN vendor v ON v.vendor_id = sp.preferred_vendor_id
                WHERE sp.part_id = %s
                FOR UPDATE OF sp
                """,
                (clean_part,),
            ).fetchone()
            if part is None:
                return False, "ERR-2.3", f"[ERR-2.3] Spare part '{clean_part}' not found.", None
            if part["health_status"] == "Discontinued":
                return False, "ERR-2.3", f"[ERR-2.3] Cannot adjust stock-take on Discontinued spare part '{clean_part}'.", None

            new_qty = parse_int(stock_qty) if stock_qty is not None and str(stock_qty).strip() != "" else part["stock_qty"]
            if new_qty is None or new_qty < 0 or new_qty > MAX_INT32:
                return False, "ERR-2.3", "[ERR-2.3] Stock_Qty must be between 0 and 2,147,483,647.", None

            new_safety = (
                parse_int(safety_stock)
                if safety_stock is not None and str(safety_stock).strip() != ""
                else part["safety_stock"]
            )
            if new_safety is None or new_safety < 0 or new_safety > MAX_INT32:
                return False, "ERR-2.3", "[ERR-2.3] Safety_Stock must be between 0 and 2,147,483,647.", None

            if daily_burn_rate is not None and str(daily_burn_rate).strip() != "":
                new_burn = parse_decimal(daily_burn_rate)
                if new_burn is not None:
                    new_burn = quantize_2dp(new_burn)
            else:
                new_burn = part["daily_burn_rate"]
            if new_burn is None or new_burn < Decimal("0") or new_burn > Decimal("999999.99"):
                return False, "ERR-2.3", "[ERR-2.3] Daily_Burn_Rate must be between 0 and 999999.99.", None

            new_roq = (
                parse_int(reorder_qty)
                if reorder_qty is not None and str(reorder_qty).strip() != ""
                else part["reorder_qty"]
            )
            if new_roq is None or new_roq < 1 or new_roq > MAX_ORDER_QTY:
                return False, "ERR-2.3", f"[ERR-2.3] Reorder_Qty must be between 1 and {MAX_ORDER_QTY:,}.", None

            new_bin = (bin_location or "").strip() or part["bin_location"]
            if too_long(new_bin, 30):
                return False, "ERR-2.3", "[ERR-2.3] Bin_Location cannot exceed 30 characters.", None
            new_rop = compute_rop(new_burn, part["lead_time_days"], new_safety)
            if new_rop > MAX_INT32:
                return False, "ERR-2.3", "[ERR-2.3] Computed Reorder_Level exceeds 2,147,483,647.", None

            new_health = part["health_status"]
            if part["health_status"] in ("Serviceable", "Low_Stock"):
                if new_qty > new_rop:
                    new_health = "Serviceable"
                elif part["health_status"] == "Serviceable" and new_qty <= new_rop:
                    new_health = "Low_Stock"

            old_summary = (
                f"stock_qty={part['stock_qty']}, safety_stock={part['safety_stock']}, "
                f"burn={part['daily_burn_rate']}, rop={part['reorder_level']}, health={part['health_status']}"
            )
            new_summary = (
                f"stock_qty={new_qty}, safety_stock={new_safety}, "
                f"burn={new_burn}, rop={new_rop}, health={new_health}"
            )

            c.execute(
                """
                UPDATE spare_part
                SET stock_qty = %s,
                    safety_stock = %s,
                    daily_burn_rate = %s,
                    reorder_qty = %s,
                    reorder_level = %s,
                    bin_location = %s,
                    health_status = %s,
                    last_stocktake_date = CURRENT_DATE,
                    stocktake_remarks = %s
                WHERE part_id = %s
                """,
                (
                    new_qty,
                    new_safety,
                    new_burn,
                    new_roq,
                    new_rop,
                    new_bin,
                    new_health,
                    clean_remarks,
                    clean_part,
                ),
            )
            log_audit(
                c,
                staff_id=staff_id,
                module_code="M2",
                action_type="STOCKTAKE_UPDATE",
                entity_type="SPARE_PART",
                entity_id=clean_part,
                old_value=old_summary,
                new_value=new_summary,
                remarks=clean_remarks,
            )

        return (
            True,
            "OK-2.3",
            f"[OK-2.3] Stock-take & ROP updated for {clean_part} (Stock: {new_qty}, ROP: {new_rop}, Status: {new_health}).",
            {
                "part_id": clean_part,
                "stock_qty": new_qty,
                "reorder_level": new_rop,
                "health_status": new_health,
            },
        )

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)


def update_battery_bin_or_reading(
    *,
    battery_serial_no: str,
    bin_location: str,
    current_capacity_kwh: object | None = None,
    cycle_count: object | None = None,
    remarks: str | None = None,
    staff_id: str,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.3 (Battery Pack): Bin relocation and optional bench test reading update."""
    clean_serial = (battery_serial_no or "").strip().upper()
    clean_bin = (bin_location or "").strip()
    if not clean_bin or too_long(clean_bin, 30):
        return False, "ERR-2.3", "[ERR-2.3] Bin_Location is required (max 30 characters).", None

    def _run(c):
        with c.transaction():
            bat = c.execute(
                "SELECT * FROM battery_inventory WHERE battery_serial_no = %s FOR UPDATE",
                (clean_serial,),
            ).fetchone()
            if bat is None:
                return False, "ERR-2.3", f"[ERR-2.3] Battery pack '{clean_serial}' not found.", None

            if bat["pack_status"] == "Scrapped":
                return (
                    False,
                    "ERR-2.3",
                    f"[ERR-2.3] Cannot update battery pack {clean_serial} because its status is 'Scrapped'.",
                    None,
                )

            if bat["pack_status"] == "Installed" and clean_bin != bat["bin_location"]:
                return (
                    False,
                    "ERR-2.3",
                    f"[ERR-2.3] Cannot relocate battery pack {clean_serial} while status is 'Installed'.",
                    None,
                )

            old_status = bat["pack_status"]
            old_grade = bat["grade_status"]
            new_cap = bat["current_capacity_kwh"]
            new_soh = bat["soh_pct"]
            new_grade = old_grade
            new_status = old_status
            cap_changed = False

            if current_capacity_kwh is not None and str(current_capacity_kwh).strip() != "":
                parsed_cap = parse_decimal(current_capacity_kwh)
                if parsed_cap is not None:
                    parsed_cap = quantize_2dp(parsed_cap)
                if parsed_cap is None or parsed_cap <= Decimal("0") or parsed_cap > bat["initial_capacity_kwh"]:
                    return (
                        False,
                        "ERR-2.3",
                        "[ERR-2.3] Current_Capacity_kWh must be > 0 and <= Initial_Capacity_kWh.",
                        None,
                    )
                new_cap = parsed_cap
                new_soh, new_grade, target_status = compute_soh_and_grade(new_cap, bat["initial_capacity_kwh"])
                if old_status in ("In_Stock", "Refurbishing"):
                    new_status = target_status
                cap_changed = True

            new_cycles = bat["cycle_count"]
            if cycle_count is not None and str(cycle_count).strip() != "":
                parsed_cycles = parse_int(cycle_count)
                if parsed_cycles is None or parsed_cycles < 0 or parsed_cycles > MAX_INT32:
                    return False, "ERR-2.3", "[ERR-2.3] Cycle_Count must be between 0 and 2,147,483,647.", None
                new_cycles = parsed_cycles

            clean_remarks = (remarks or "").strip() or f"Relocated bin {bat['bin_location']} -> {clean_bin}"
            if too_long(clean_remarks, 255):
                return False, "ERR-2.3", "[ERR-2.3] Remarks cannot exceed 255 characters.", None

            auto_quarantined = cap_changed and old_status in ("In_Stock", "Refurbishing") and new_grade == "Grade C"

            if auto_quarantined:
                c.execute(
                    """
                    UPDATE battery_inventory
                    SET bin_location = %s,
                        current_capacity_kwh = %s,
                        soh_pct = %s,
                        grade_status = %s,
                        pack_status = 'Scrapped',
                        cycle_count = %s,
                        last_tested_date = CURRENT_TIMESTAMP,
                        disposal_remarks = %s,
                        disposed_date = CURRENT_DATE
                    WHERE battery_serial_no = %s
                    """,
                    (clean_bin, new_cap, new_soh, new_grade, new_cycles, AUTO_QUARANTINE_REMARKS, clean_serial),
                )
            else:
                c.execute(
                    """
                    UPDATE battery_inventory
                    SET bin_location = %s,
                        current_capacity_kwh = %s,
                        soh_pct = %s,
                        grade_status = %s,
                        pack_status = %s,
                        cycle_count = %s,
                        last_tested_date = CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE last_tested_date END
                    WHERE battery_serial_no = %s
                    """,
                    (clean_bin, new_cap, new_soh, new_grade, new_status, new_cycles, cap_changed, clean_serial),
                )

            if cap_changed:
                if old_status == "In_Stock" and old_grade == "Grade A" and new_grade in ("Grade B", "Grade C"):
                    sync_prime_battery_stock(c, bat["part_id"], -1)
                elif old_status == "Refurbishing" and new_grade == "Grade A":
                    sync_prime_battery_stock(c, bat["part_id"], +1)

            log_audit(
                c,
                staff_id=staff_id,
                module_code="M2",
                action_type="BATTERY_AUTO_QUARANTINE" if auto_quarantined else "BATTERY_RELOCATE",
                entity_type="BATTERY_INVENTORY",
                entity_id=clean_serial,
                old_value=f"bin={bat['bin_location']}, cap={bat['current_capacity_kwh']}, grade={old_grade}, status={old_status}",
                new_value=f"bin={clean_bin}, cap={new_cap}, grade={new_grade}, status={'Scrapped' if auto_quarantined else new_status}",
                remarks=AUTO_QUARANTINE_REMARKS if auto_quarantined else clean_remarks,
            )

        quarantine_msg = "; auto-quarantined to Scrapped (Grade C)" if auto_quarantined else ""
        return (
            True,
            "OK-2.3",
            f"[OK-2.3] Battery pack {clean_serial} updated (Bin: {clean_bin}){quarantine_msg}.",
            {"battery_serial_no": clean_serial, "bin_location": clean_bin},
        )

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)


def list_vendors_for_parts(conn=None) -> list[dict]:
    """Return all vendors ordered by vendor_id for spare part registration."""
    sql = "SELECT vendor_id, company_name, lead_time_days, vendor_status FROM vendor ORDER BY vendor_id"
    if conn is not None:
        return conn.execute(sql).fetchall()
    with db_connection(current_app.config) as c:
        return c.execute(sql).fetchall()


def list_pos_for_intake(conn=None) -> list[dict]:
    """Return Purchase Orders ordered by po_id DESC for optional PO linking."""
    sql = "SELECT po_id, vendor_id, po_status FROM purchase_order ORDER BY po_id DESC"
    if conn is not None:
        return conn.execute(sql).fetchall()
    with db_connection(current_app.config) as c:
        return c.execute(sql).fetchall()


def browse_inventory(
    *,
    category: str | None = None,
    grade_status: str | None = None,
    pack_status: str | None = None,
    health_status: str | None = None,
    bin_location: str | None = None,
    min_soh: object = None,
    max_soh: object = None,
    query: str | None = None,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.2: Browse and filter live SPARE_PART and BATTERY_INVENTORY catalog."""
    clean_cat = (category or "").strip()
    if clean_cat and clean_cat != "All" and clean_cat not in VALID_CATEGORIES:
        return False, "ERR-2.2", f"[ERR-2.2] Invalid category filter: {clean_cat}.", None

    clean_grade = (grade_status or "").strip()
    if clean_grade and clean_grade != "All" and clean_grade not in VALID_GRADES:
        return False, "ERR-2.2", f"[ERR-2.2] Invalid battery grade filter: {clean_grade}.", None

    clean_pack = (pack_status or "").strip()
    if clean_pack and clean_pack != "All" and clean_pack not in VALID_PACK_STATUSES:
        return False, "ERR-2.2", f"[ERR-2.2] Invalid pack status filter: {clean_pack}.", None

    clean_health = (health_status or "").strip()
    if clean_health and clean_health != "All" and clean_health not in VALID_HEALTH_STATUSES:
        return False, "ERR-2.2", f"[ERR-2.2] Invalid health status filter: {clean_health}.", None

    parsed_min: Decimal | None = None
    parsed_max: Decimal | None = None
    if min_soh is not None and str(min_soh).strip() != "":
        parsed_min = parse_decimal(min_soh)
        if parsed_min is None or parsed_min < Decimal("0") or parsed_min > Decimal("100"):
            return False, "ERR-2.2", "[ERR-2.2] Minimum SoH must be between 0% and 100%.", None

    if max_soh is not None and str(max_soh).strip() != "":
        parsed_max = parse_decimal(max_soh)
        if parsed_max is None or parsed_max < Decimal("0") or parsed_max > Decimal("100"):
            return False, "ERR-2.2", "[ERR-2.2] Maximum SoH must be between 0% and 100%.", None

    if parsed_min is not None and parsed_max is not None and parsed_min > parsed_max:
        return (
            False,
            "ERR-2.2",
            f"[ERR-2.2] Minimum SoH ({parsed_min}%) cannot exceed Maximum SoH ({parsed_max}%).",
            None,
        )

    bat_conds = []
    bat_params: list = []
    part_conds = []
    part_params: list = []

    if clean_cat and clean_cat != "All":
        bat_conds.append("sp.category = %s")
        bat_params.append(clean_cat)
        part_conds.append("sp.category = %s")
        part_params.append(clean_cat)

    if clean_grade and clean_grade != "All":
        bat_conds.append("bi.grade_status = %s")
        bat_params.append(clean_grade)

    if clean_pack and clean_pack != "All":
        bat_conds.append("bi.pack_status = %s")
        bat_params.append(clean_pack)

    if clean_health and clean_health != "All":
        bat_conds.append("sp.health_status = %s")
        bat_params.append(clean_health)
        part_conds.append("sp.health_status = %s")
        part_params.append(clean_health)

    clean_bin = (bin_location or "").strip()
    if clean_bin:
        like_bin = f"%{clean_bin}%"
        bat_conds.append("bi.bin_location ILIKE %s")
        bat_params.append(like_bin)
        part_conds.append("sp.bin_location ILIKE %s")
        part_params.append(like_bin)

    if parsed_min is not None:
        bat_conds.append("bi.soh_pct >= %s")
        bat_params.append(parsed_min)
    if parsed_max is not None:
        bat_conds.append("bi.soh_pct <= %s")
        bat_params.append(parsed_max)

    clean_q = (query or "").strip()
    if clean_q:
        like_q = f"%{clean_q}%"
        bat_conds.append(
            "(bi.battery_serial_no ILIKE %s OR bi.part_id ILIKE %s OR sp.part_sku ILIKE %s "
            "OR sp.part_name ILIKE %s OR bi.bin_location ILIKE %s)"
        )
        bat_params.extend([like_q, like_q, like_q, like_q, like_q])
        part_conds.append(
            "(sp.part_id ILIKE %s OR sp.part_sku ILIKE %s OR sp.part_name ILIKE %s OR sp.bin_location ILIKE %s)"
        )
        part_params.extend([like_q, like_q, like_q, like_q])

    bat_where = f"WHERE {' AND '.join(bat_conds)}" if bat_conds else ""
    part_where = f"WHERE {' AND '.join(part_conds)}" if part_conds else ""

    bat_sql = f"""
        SELECT bi.*, sp.part_sku, sp.part_name, sp.category, sp.health_status
        FROM battery_inventory bi
        JOIN spare_part sp ON sp.part_id = bi.part_id
        {bat_where}
        ORDER BY bi.battery_serial_no
    """
    part_sql = f"""
        SELECT sp.*, v.company_name AS vendor_name, v.lead_time_days,
               (sp.stock_qty <= sp.reorder_level) AS is_low_stock
        FROM spare_part sp
        JOIN vendor v ON v.vendor_id = sp.preferred_vendor_id
        {part_where}
        ORDER BY sp.part_id
    """
    low_sql = """
        SELECT part_id, part_name, stock_qty, reorder_level, health_status
        FROM spare_part
        WHERE health_status NOT IN ('Discontinued', 'Quarantined') AND stock_qty <= reorder_level
        ORDER BY part_id
    """

    def _run(c):
        batteries = c.execute(bat_sql, bat_params).fetchall()
        parts = c.execute(part_sql, part_params).fetchall()
        low_stock = c.execute(low_sql).fetchall()
        return batteries, parts, low_stock

    if conn is not None:
        batteries, parts, low_stock = _run(conn)
    else:
        with db_connection(current_app.config) as c:
            batteries, parts, low_stock = _run(c)

    return (
        True,
        "OK-2.2",
        f"[OK-2.2] Displays {len(batteries)} serialized battery pack(s) and {len(parts)} spare part SKU(s).",
        {
            "batteries": batteries,
            "parts": parts,
            "low_stock_parts": low_stock,
        },
    )


def scrap_battery_pack(
    *,
    battery_serial_no: str,
    disposal_remarks: str,
    staff_id: str,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.4: Write off & scrap a battery pack with mandatory DOE HazMat disposal remarks."""
    clean_serial = (battery_serial_no or "").strip().upper()
    clean_remarks = (disposal_remarks or "").strip()

    def _run(c):
        stock_decremented = False
        with c.transaction():
            bat = c.execute(
                "SELECT * FROM battery_inventory WHERE battery_serial_no = %s FOR UPDATE",
                (clean_serial,),
            ).fetchone()
            if bat is None:
                return False, "ERR-2.4", f"[ERR-2.4] Battery pack '{clean_serial}' not found.", None

            if bat["pack_status"] in ("Allocated", "Installed"):
                return (
                    False,
                    "ERR-2.4",
                    f"[ERR-2.4] Cannot scrap pack {clean_serial} while status is '{bat['pack_status']}'; Disposal_Remarks mandatory (>= 10 chars).",
                    None,
                )

            if bat["pack_status"] == "Scrapped":
                return False, "ERR-2.4", f"[ERR-2.4] Battery pack {clean_serial} is already Scrapped.", None

            if len(clean_remarks) < 10 or too_long(clean_remarks, 255):
                return (
                    False,
                    "ERR-2.4",
                    "[ERR-2.4] Disposal_Remarks is mandatory (10–255 characters, e.g., DOE HazMat manifest).",
                    None,
                )

            c.execute(
                """
                UPDATE battery_inventory
                SET pack_status = 'Scrapped',
                    grade_status = 'Grade C',
                    disposed_date = CURRENT_DATE,
                    disposal_remarks = %s
                WHERE battery_serial_no = %s
                """,
                (clean_remarks, clean_serial),
            )

            if bat["pack_status"] == "In_Stock" and bat["grade_status"] == "Grade A":
                sync_prime_battery_stock(c, bat["part_id"], -1)
                stock_decremented = True

            log_audit(
                c,
                staff_id=staff_id,
                module_code="M2",
                action_type="BATTERY_SCRAP",
                entity_type="BATTERY_INVENTORY",
                entity_id=clean_serial,
                old_value=f"pack_status={bat['pack_status']}, grade={bat['grade_status']}",
                new_value="pack_status=Scrapped, grade=Grade C",
                remarks=clean_remarks,
            )

        return (
            True,
            "OK-2.4",
            f"[OK-2.4] Battery pack {clean_serial} scrapped (Grade C); disposal logged.",
            {
                "battery_serial_no": clean_serial,
                "pack_status": "Scrapped",
                "grade_status": "Grade C",
                "stock_decremented": stock_decremented,
            },
        )

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)


def discontinue_spare_part(
    *,
    part_id: str,
    remarks: str,
    staff_id: str,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.4 (Spare Part): Discontinue a zero-stock SPARE_PART SKU."""
    clean_part = (part_id or "").strip()
    clean_remarks = (remarks or "").strip()
    if len(clean_remarks) < 5 or too_long(clean_remarks, 255):
        return False, "ERR-2.4", "[ERR-2.4] Discontinue remarks must be 5–255 characters.", None

    def _run(c):
        with c.transaction():
            part = c.execute(
                "SELECT part_id, stock_qty, health_status FROM spare_part WHERE part_id = %s FOR UPDATE",
                (clean_part,),
            ).fetchone()
            if part is None:
                return False, "ERR-2.4", f"[ERR-2.4] Spare part '{clean_part}' not found.", None
            if part["health_status"] == "Discontinued":
                return False, "ERR-2.4", f"[ERR-2.4] Spare part {clean_part} is already Discontinued.", None
            if int(part["stock_qty"]) > 0:
                return False, "ERR-2.4", f"[ERR-2.4] Cannot discontinue {clean_part} while Stock_Qty is {part['stock_qty']} (> 0).", None

            open_po = c.execute(
                """
                SELECT po.po_id
                FROM po_line_item li
                JOIN purchase_order po ON po.po_id = li.po_id
                WHERE li.part_id = %s AND po.po_status IN ('Draft', 'Submitted')
                LIMIT 1
                """,
                (clean_part,),
            ).fetchone()
            if open_po is not None:
                return False, "ERR-2.4", f"[ERR-2.4] Cannot discontinue {clean_part} while referenced on open PO {open_po['po_id']}.", None

            active_pkg = c.execute(
                """
                SELECT sp.servicepkg_id
                FROM package_part_bom b
                JOIN service_package sp ON sp.servicepkg_id = b.servicepkg_id
                WHERE b.part_id = %s AND sp.package_status = 'Active'
                LIMIT 1
                """,
                (clean_part,),
            ).fetchone()
            if active_pkg is not None:
                return False, "ERR-2.4", f"[ERR-2.4] Cannot discontinue {clean_part} while used in active service package {active_pkg['servicepkg_id']}.", None

            active_bat = c.execute(
                """
                SELECT battery_serial_no, pack_status
                FROM battery_inventory
                WHERE part_id = %s AND pack_status != 'Scrapped'
                LIMIT 1
                """,
                (clean_part,),
            ).fetchone()
            if active_bat is not None:
                return False, "ERR-2.4", f"[ERR-2.4] Cannot discontinue {clean_part} while active battery {active_bat['battery_serial_no']} is {active_bat['pack_status']}.", None

            c.execute(
                "UPDATE spare_part SET health_status = 'Discontinued', stocktake_remarks = %s WHERE part_id = %s",
                (clean_remarks, clean_part),
            )
            log_audit(
                c,
                staff_id=staff_id,
                module_code="M2",
                action_type="PART_DISCONTINUE",
                entity_type="SPARE_PART",
                entity_id=clean_part,
                old_value=f"health_status={part['health_status']}",
                new_value="health_status=Discontinued",
                remarks=clean_remarks,
            )
        return True, "OK-2.4", f"[OK-2.4] Spare part {clean_part} marked Discontinued.", {"part_id": clean_part}

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)


# ---------------------------------------------------------------------------
# Process 2.5 (UF-1): Battery SoH Grading & Automated Safety Stock ROP Engine
# ---------------------------------------------------------------------------

AUTO_QUARANTINE_REMARKS = "Auto-quarantined by UF-1 SoH Engine (<70% SoH)"


def evaluate_battery_soh_bench_test(
    *,
    battery_serial_no: str,
    initial_capacity_kwh: object,
    current_capacity_kwh: object,
    cycle_count: object = None,
    staff_id: str,
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 2.5 (UF-1 Part A): Grade a battery pack by exact Decimal SoH with warehouse-held guard."""
    clean_serial = (battery_serial_no or "").strip().upper()
    if not clean_serial:
        return False, "ERR-2.5", "[ERR-2.5] Battery_Serial_No is required.", None

    init_cap = parse_decimal(initial_capacity_kwh)
    curr_cap = parse_decimal(current_capacity_kwh)
    if init_cap is not None:
        init_cap = quantize_2dp(init_cap)
    if curr_cap is not None:
        curr_cap = quantize_2dp(curr_cap)
    if (
        init_cap is None
        or curr_cap is None
        or init_cap <= Decimal("0")
        or curr_cap <= Decimal("0")
        or init_cap > Decimal("9999.99")
        or curr_cap > init_cap
    ):
        return (
            False,
            "ERR-2.5",
            "[ERR-2.5] Invalid capacity readings: Initial and Current Capacity must be > 0 and <= 9999.99 kWh, with Current <= Initial.",
            None,
        )

    parsed_cycles: int | None = None
    if cycle_count is not None and str(cycle_count).strip() != "":
        parsed_cycles = parse_int(cycle_count)
        if parsed_cycles is None or parsed_cycles < 0 or parsed_cycles > MAX_INT32:
            return False, "ERR-2.5", "[ERR-2.5] Cycle_Count must be an integer between 0 and 2,147,483,647.", None

    def _run(c):
        with c.transaction():
            bat = c.execute(
                """
                SELECT bi.*, sp.part_sku, sp.part_name
                FROM battery_inventory bi
                JOIN spare_part sp ON sp.part_id = bi.part_id
                WHERE bi.battery_serial_no = %s
                FOR UPDATE OF bi
                """,
                (clean_serial,),
            ).fetchone()
            if bat is None:
                return False, "ERR-2.5", f"[ERR-2.5] Battery pack '{clean_serial}' not found.", None
            if bat["pack_status"] == "Scrapped":
                return False, "ERR-2.5", f"[ERR-2.5] Battery pack '{clean_serial}' is Scrapped and cannot be re-graded.", None

            soh_pct, grade_status, target_status = compute_soh_and_grade(curr_cap, init_cap)
            old_status = bat["pack_status"]
            old_grade = bat["grade_status"]
            is_warehouse_held = old_status in ("In_Stock", "Refurbishing")
            new_status = target_status if is_warehouse_held else old_status
            auto_quarantined = is_warehouse_held and grade_status == "Grade C"
            final_cycles = parsed_cycles if parsed_cycles is not None else bat["cycle_count"]

            stock_delta = 0
            if auto_quarantined:
                c.execute(
                    """
                    UPDATE battery_inventory
                    SET initial_capacity_kwh = %s,
                        current_capacity_kwh = %s,
                        cycle_count = %s,
                        soh_pct = %s,
                        grade_status = %s,
                        pack_status = 'Scrapped',
                        last_tested_date = CURRENT_TIMESTAMP,
                        disposal_remarks = %s,
                        disposed_date = CURRENT_DATE
                    WHERE battery_serial_no = %s
                    """,
                    (
                        init_cap,
                        curr_cap,
                        final_cycles,
                        soh_pct,
                        grade_status,
                        AUTO_QUARANTINE_REMARKS,
                        clean_serial,
                    ),
                )
                log_audit(
                    c,
                    staff_id=staff_id,
                    module_code="M2",
                    action_type="BATTERY_AUTO_QUARANTINE",
                    entity_type="BATTERY_INVENTORY",
                    entity_id=clean_serial,
                    old_value=f"pack_status={old_status}, grade={old_grade}, soh={bat['soh_pct']}",
                    new_value=f"pack_status=Scrapped, grade=Grade C, soh={soh_pct}",
                    remarks=AUTO_QUARANTINE_REMARKS,
                )
            else:
                c.execute(
                    """
                    UPDATE battery_inventory
                    SET initial_capacity_kwh = %s,
                        current_capacity_kwh = %s,
                        cycle_count = %s,
                        soh_pct = %s,
                        grade_status = %s,
                        pack_status = %s,
                        last_tested_date = CURRENT_TIMESTAMP
                    WHERE battery_serial_no = %s
                    """,
                    (
                        init_cap,
                        curr_cap,
                        final_cycles,
                        soh_pct,
                        grade_status,
                        new_status,
                        clean_serial,
                    ),
                )

            if old_status == "In_Stock" and old_grade == "Grade A" and grade_status in ("Grade B", "Grade C"):
                stock_delta = sync_prime_battery_stock(c, bat["part_id"], -1)
            elif old_status == "Refurbishing" and grade_status == "Grade A":
                stock_delta = sync_prime_battery_stock(c, bat["part_id"], +1)

        guard_note = "" if is_warehouse_held else f" (Pack_Status '{old_status}' preserved)"
        quarantine_note = "; auto-quarantined to Scrapped" if auto_quarantined else ""
        return (
            True,
            "OK-2.5",
            f"[OK-2.5] Pack {clean_serial} graded {grade_status} ({soh_pct:.2f}%), status {new_status}{guard_note}{quarantine_note}.",
            {
                "battery_serial_no": clean_serial,
                "part_id": bat["part_id"],
                "part_sku": bat["part_sku"],
                "part_name": bat["part_name"],
                "initial_capacity_kwh": init_cap,
                "current_capacity_kwh": curr_cap,
                "cycle_count": final_cycles,
                "soh_pct": soh_pct,
                "grade_status": grade_status,
                "pack_status": new_status,
                "old_pack_status": old_status,
                "warehouse_held_guard_applied": not is_warehouse_held,
                "auto_quarantined": auto_quarantined,
                "stock_delta": stock_delta,
            },
        )

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)


def _fetch_rop_candidates(conn) -> tuple[list[dict], dict[str, int]]:
    """Fetch non-discontinued spare parts with vendor metadata and active PO pipeline quantities."""
    parts = conn.execute(
        """
        SELECT sp.part_id, sp.preferred_vendor_id, sp.part_sku, sp.part_name, sp.category,
               sp.unit_cost, sp.daily_burn_rate, sp.safety_stock, sp.reorder_level,
               sp.reorder_qty, sp.stock_qty, sp.health_status,
               v.company_name, v.lead_time_days, v.vendor_status
        FROM spare_part sp
        JOIN vendor v ON v.vendor_id = sp.preferred_vendor_id
        WHERE sp.health_status NOT IN ('Discontinued', 'Quarantined')
        ORDER BY sp.part_id
        """
    ).fetchall()

    pipeline_rows = conn.execute(
        """
        SELECT li.part_id, COALESCE(SUM(li.ordered_qty - li.received_qty), 0) AS pipeline_qty
        FROM po_line_item li
        JOIN purchase_order po ON po.po_id = li.po_id
        WHERE po.po_status IN ('Draft', 'Submitted')
        GROUP BY li.part_id
        """
    ).fetchall()
    pipeline_map = {r["part_id"]: int(r["pipeline_qty"]) for r in pipeline_rows}
    return [dict(p) for p in parts], pipeline_map


def _evaluate_rop_parts(conn, *, check_limits: bool = False) -> list[dict]:
    """Compute ROP, effective stock, and recommended order quantities for active spare parts."""
    parts, pipeline_map = _fetch_rop_candidates(conn)
    evaluated: list[dict] = []
    for p in parts:
        rop = compute_rop(
            Decimal(p["daily_burn_rate"]),
            int(p["lead_time_days"]),
            int(p["safety_stock"]),
        )
        if check_limits and rop > MAX_INT32:
            raise ValueError(f"[ERR-2.5] Computed Reorder_Level for {p['part_id']} exceeds 2,147,483,647.")
        pipeline_qty = pipeline_map.get(p["part_id"], 0)
        effective = int(p["stock_qty"]) + pipeline_qty
        triggered = effective <= rop
        order_qty = (
            max(int(p["reorder_qty"]), (rop + int(p["reorder_qty"])) - effective)
            if triggered
            else 0
        )
        if check_limits and order_qty > MAX_ORDER_QTY:
            raise ValueError(f"[ERR-2.5] Recommended order qty for {p['part_id']} exceeds {MAX_ORDER_QTY:,}.")
        evaluated.append(
            {
                **p,
                "computed_rop": rop,
                "pipeline_qty": pipeline_qty,
                "effective_stock": effective,
                "deficit": max(rop - effective, 0),
                "triggered": triggered,
                "recommended_order_qty": order_qty,
            }
        )
    return evaluated


def get_rop_overview(conn=None) -> list[dict]:
    """Read-only ROP status snapshot for all non-discontinued SPARE_PART SKUs."""
    if conn is not None:
        return _evaluate_rop_parts(conn)
    with db_connection(current_app.config) as c:
        return _evaluate_rop_parts(c)


def run_warehouse_rop_scan(*, conn=None) -> tuple[bool, str, str, dict | None]:
    """Process 2.5 (UF-1 Part B): Warehouse-wide ROP scan & grouped Draft PO generation."""

    def _run(c):
        with c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(hashtext(current_schema() || ':m2_rop_scan'))")
            try:
                evaluated = _evaluate_rop_parts(c, check_limits=True)
            except ValueError as exc:
                return False, "ERR-2.5", str(exc), None

            po_groups: dict[str, list[dict]] = {}
            warnings: list[str] = []
            for item in evaluated:
                if item["triggered"]:
                    if item["vendor_status"] == "Approved":
                        po_groups.setdefault(item["preferred_vendor_id"], []).append(item)
                    else:
                        warnings.append(
                            f"Skipped auto-PO for {item['part_id']} ({item['part_sku']}): "
                            f"preferred vendor {item['preferred_vendor_id']} ({item['company_name']}) is {item['vendor_status']}."
                        )

            # Pre-validate all vendor POs before writing any spare_part or purchase_order rows
            today = today_myt()
            planned_pos: list[dict] = []
            for vendor_id, items in po_groups.items():
                lead_days = int(items[0]["lead_time_days"])
                try:
                    expected_delivery = today + timedelta(days=lead_days)
                except OverflowError:
                    return False, "ERR-2.5", "[ERR-2.5] Vendor lead time exceeds valid calendar date range.", None
                total_amount = sum(
                    (Decimal(it["recommended_order_qty"]) * Decimal(it["unit_cost"]) for it in items),
                    Decimal("0.00"),
                ).quantize(Decimal("0.01"))
                if total_amount > MAX_DECIMAL_12_2:
                    return False, "ERR-2.5", "[ERR-2.5] Auto-PO Total_Amount exceeds maximum allowed currency limit.", None
                planned_pos.append(
                    {
                        "vendor_id": vendor_id,
                        "items": items,
                        "expected_delivery": expected_delivery,
                        "total_amount": total_amount,
                    }
                )

            for item in evaluated:
                new_health = item["health_status"]
                if item["triggered"]:
                    new_health = "Low_Stock"
                elif item["health_status"] == "Low_Stock" and int(item["stock_qty"]) > item["computed_rop"]:
                    new_health = "Serviceable"

                if new_health != item["health_status"] or item["computed_rop"] != int(item["reorder_level"]):
                    c.execute(
                        "UPDATE spare_part SET reorder_level = %s, health_status = %s WHERE part_id = %s",
                        (item["computed_rop"], new_health, item["part_id"]),
                    )
                    item["health_status"] = new_health

            created_pos: list[dict] = []
            year_prefix = f"PO-{today.year}-"
            for plan in planned_pos:
                vendor_id = plan["vendor_id"]
                items = plan["items"]
                new_po_id = next_prefixed_id(c, "purchase_order", "po_id", year_prefix, 3)
                c.execute(
                    """
                    INSERT INTO purchase_order (
                        po_id, vendor_id, order_date, expected_delivery_date,
                        po_status, total_amount, po_remarks
                    ) VALUES (%s, %s, %s, %s, 'Draft', %s, %s)
                    """,
                    (
                        new_po_id,
                        vendor_id,
                        today,
                        plan["expected_delivery"],
                        plan["total_amount"],
                        "Auto-generated by UF-1 Safety Stock ROP Engine",
                    ),
                )
                line_items_summary = []
                for it in items:
                    unit_price = Decimal(it["unit_cost"]).quantize(Decimal("0.01"))
                    c.execute(
                        """
                        INSERT INTO po_line_item (po_id, part_id, ordered_qty, agreed_unit_price)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (new_po_id, it["part_id"], it["recommended_order_qty"], unit_price),
                    )
                    line_items_summary.append(
                        {
                            "part_id": it["part_id"],
                            "part_sku": it["part_sku"],
                            "ordered_qty": it["recommended_order_qty"],
                            "agreed_unit_price": unit_price,
                        }
                    )

                created_pos.append(
                    {
                        "po_id": new_po_id,
                        "vendor_id": vendor_id,
                        "company_name": items[0]["company_name"],
                        "total_amount": plan["total_amount"],
                        "line_items": line_items_summary,
                    }
                )

        triggered_count = sum(1 for it in evaluated if it["triggered"])
        open_pipeline_count = sum(1 for it in evaluated if it["pipeline_qty"] > 0)
        warn_suffix = f" Warnings: {' '.join(warnings)}" if warnings else ""
        if created_pos:
            po_ids_str = ", ".join(p["po_id"] for p in created_pos)
            summary_msg = (
                f"[OK-2.5] ROP scan evaluated {len(evaluated)} SKU(s) ({triggered_count} Low_Stock); "
                f"Auto-generated Draft PO(s): {po_ids_str}.{warn_suffix}"
            )
        elif open_pipeline_count > 0:
            summary_msg = (
                f"[OK-2.5] ROP scan evaluated {len(evaluated)} SKU(s) ({triggered_count} Low_Stock); "
                f"no new Draft POs generated (existing open POs cover replenishment).{warn_suffix}"
            )
        else:
            summary_msg = (
                f"[OK-2.5] ROP scan evaluated {len(evaluated)} SKU(s) ({triggered_count} Low_Stock); "
                f"Auto-generated Draft PO(s): none.{warn_suffix}"
            )
        return (
            True,
            "OK-2.5",
            summary_msg,
            {
                "evaluated_parts": evaluated,
                "created_pos": created_pos,
                "warnings": warnings,
            },
        )

    if conn is not None:
        return _run(conn)
    with db_connection(current_app.config) as c:
        return _run(c)
