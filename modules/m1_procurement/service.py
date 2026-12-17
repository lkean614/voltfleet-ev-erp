"""Module 1 service layer: Vendor onboarding, PO lifecycle, and Shipment QA receipt."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from flask import current_app
import psycopg

from core.database import db_connection, next_prefixed_id, today_myt
from core.validators import (
    MAX_DECIMAL_10_2,
    MAX_DECIMAL_12_2,
    MAX_INT32,
    is_valid_email,
    is_valid_phone,
    parse_date,
    parse_decimal,
    parse_int,
    quantize_2dp,
    too_long,
)

VALID_PO_STATUSES = ("Draft", "Submitted", "Received", "Cancelled")
VALID_VENDOR_STATUSES = ("Approved", "Blacklisted", "Inactive")
VALID_INSPECTION_STATUSES = ("Passed", "Partial_Reject", "Failed")


def list_spare_parts(conn=None) -> list[dict]:
    """Return active spare parts catalog ordered by part_id."""
    sql = """
        SELECT part_id, preferred_vendor_id, part_sku, part_name, category,
               nominal_voltage_v, unit_cost, stock_qty, reorder_level, bin_location, health_status
        FROM spare_part
        WHERE health_status NOT IN ('Discontinued', 'Quarantined')
        ORDER BY part_id
    """
    if conn is not None:
        return conn.execute(sql).fetchall()
    with db_connection(current_app.config) as c:
        return c.execute(sql).fetchall()


def list_vendors(vendor_status: str | None = None, query: str | None = None, conn=None) -> list[dict]:
    """Return OEM vendors with pending Submitted PO count."""
    conditions = []
    params: list = []

    if vendor_status and vendor_status != "All":
        conditions.append("v.vendor_status = %s")
        params.append(vendor_status)

    q_clean = (query or "").strip()
    if q_clean:
        like = f"%{q_clean}%"
        conditions.append(
            "(v.vendor_id ILIKE %s OR v.company_name ILIKE %s OR v.oem_code ILIKE %s OR v.contact_person ILIKE %s)"
        )
        params.extend([like, like, like, like])

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"""
        SELECT v.*,
               COUNT(po.po_id) FILTER (WHERE po.po_status = 'Submitted') AS active_po_count
        FROM vendor v
        LEFT JOIN purchase_order po ON po.vendor_id = v.vendor_id
        {where_sql}
        GROUP BY v.vendor_id
        ORDER BY v.vendor_id
    """
    if conn is not None:
        return conn.execute(sql, params).fetchall()
    with db_connection(current_app.config) as c:
        return c.execute(sql, params).fetchall()


def search_pos_and_vendors(
    *,
    status: str | None = None,
    vendor_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    query: str | None = None,
    vendor_status: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 1.2: Search & filter Purchase Orders (with line items) and OEM Vendors."""
    clean_status = (status or "").strip()
    if clean_status and clean_status != "All" and clean_status not in VALID_PO_STATUSES:
        return False, "ERR-1.2", f"[ERR-1.2] Invalid PO status filter: {clean_status}.", None

    clean_vstatus = (vendor_status or "").strip()
    if clean_vstatus and clean_vstatus != "All" and clean_vstatus not in VALID_VENDOR_STATUSES:
        return False, "ERR-1.2", f"[ERR-1.2] Invalid Vendor status filter: {clean_vstatus}.", None

    parsed_from: date | None = None
    parsed_to: date | None = None
    if (date_from or "").strip():
        parsed_from = parse_date(date_from)
        if parsed_from is None:
            return False, "ERR-1.2", "[ERR-1.2] Invalid Start Date format (expected YYYY-MM-DD).", None
    if (date_to or "").strip():
        parsed_to = parse_date(date_to)
        if parsed_to is None:
            return False, "ERR-1.2", "[ERR-1.2] Invalid End Date format (expected YYYY-MM-DD).", None

    if parsed_from and parsed_to and parsed_from > parsed_to:
        return False, "ERR-1.2", "[ERR-1.2] Start Date cannot be later than End Date.", None

    conditions = []
    params: list = []

    if clean_status and clean_status != "All":
        conditions.append("po.po_status = %s")
        params.append(clean_status)

    clean_vendor_id = (vendor_id or "").strip()
    if clean_vendor_id and clean_vendor_id != "All":
        conditions.append("po.vendor_id = %s")
        params.append(clean_vendor_id)

    if parsed_from:
        conditions.append("po.order_date >= %s")
        params.append(parsed_from)

    if parsed_to:
        conditions.append("po.order_date <= %s")
        params.append(parsed_to)

    q_clean = (query or "").strip()
    if q_clean:
        like = f"%{q_clean}%"
        conditions.append(
            "(po.po_id ILIKE %s OR v.company_name ILIKE %s OR v.oem_code ILIKE %s OR COALESCE(po.po_remarks, '') ILIKE %s)"
        )
        params.extend([like, like, like, like])

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    with db_connection(current_app.config) as conn:
        pos = conn.execute(
            f"""
            SELECT po.po_id, po.vendor_id, po.order_date, po.expected_delivery_date,
                   po.received_date, po.po_status, po.total_amount, po.po_remarks,
                   v.company_name, v.oem_code, v.lead_time_days, v.vendor_status
            FROM purchase_order po
            JOIN vendor v ON v.vendor_id = po.vendor_id
            {where_sql}
            ORDER BY po.order_date DESC, po.po_id DESC
            """,
            params,
        ).fetchall()

        po_ids = [p["po_id"] for p in pos]
        items_by_po: dict[str, list[dict]] = {pid: [] for pid in po_ids}
        if po_ids:
            line_rows = conn.execute(
                """
                SELECT li.po_id, li.part_id, li.ordered_qty, li.received_qty,
                       li.agreed_unit_price, li.inspection_status, li.inspection_remarks,
                       sp.part_sku, sp.part_name, sp.nominal_voltage_v, sp.bin_location, sp.stock_qty
                FROM po_line_item li
                JOIN spare_part sp ON sp.part_id = li.part_id
                WHERE li.po_id = ANY(%s)
                ORDER BY li.part_id
                """,
                (po_ids,),
            ).fetchall()
            for row in line_rows:
                items_by_po[row["po_id"]].append(dict(row))

        enriched_pos = []
        for p in pos:
            d = dict(p)
            d["line_items"] = items_by_po.get(p["po_id"], [])
            enriched_pos.append(d)

        vendors = list_vendors(vendor_status=clean_vstatus or None, query=q_clean or None, conn=conn)

    status_label = clean_status if clean_status and clean_status != "All" else "all"
    return (
        True,
        "OK-1.2",
        f"[OK-1.2] Retrieved {len(enriched_pos)} matching {status_label} POs with line items.",
        {"pos": enriched_pos, "vendors": vendors},
    )


def get_po_with_items(po_id: str) -> dict | None:
    """Fetch a single PO with vendor details and line items."""
    with db_connection(current_app.config) as conn:
        po = conn.execute(
            """
            SELECT po.*, v.company_name, v.oem_code, v.lead_time_days, v.vendor_status
            FROM purchase_order po
            JOIN vendor v ON v.vendor_id = po.vendor_id
            WHERE po.po_id = %s
            """,
            (po_id,),
        ).fetchone()
        if po is None:
            return None
        items = conn.execute(
            """
            SELECT li.*, sp.part_sku, sp.part_name, sp.nominal_voltage_v,
                   sp.bin_location, sp.stock_qty, sp.reorder_level, sp.health_status, sp.unit_cost
            FROM po_line_item li
            JOIN spare_part sp ON sp.part_id = li.part_id
            WHERE li.po_id = %s
            ORDER BY li.part_id
            """,
            (po_id,),
        ).fetchall()
    result = dict(po)
    result["line_items"] = [dict(i) for i in items]
    return result


def onboard_vendor(
    *,
    company_name: str,
    oem_code: str,
    contact_person: str,
    phone: str,
    email: str,
    address: str,
    lead_time_days: object,
    vendor_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 1.1 (sub-function): Onboard a new OEM Vendor with Approved default status."""
    c_name = (company_name or "").strip()
    c_oem = (oem_code or "").strip()
    c_contact = (contact_person or "").strip()
    c_phone = (phone or "").strip()
    c_email = (email or "").strip().lower()
    c_addr = (address or "").strip()

    if not all([c_name, c_oem, c_contact, c_phone, c_email, c_addr]):
        return False, "ERR-1.1", "[ERR-1.1] All vendor profile fields are required.", None

    if (
        too_long(c_name, 100)
        or too_long(c_oem, 30)
        or too_long(c_contact, 80)
        or too_long(c_phone, 20)
        or too_long(c_email, 100)
        or too_long(c_addr, 255)
    ):
        return False, "ERR-1.1", "[ERR-1.1] One or more vendor fields exceed maximum allowed length.", None

    if not is_valid_email(c_email):
        return False, "ERR-1.1", "[ERR-1.1] Invalid vendor email address.", None

    if not is_valid_phone(c_phone):
        return False, "ERR-1.1", "[ERR-1.1] Invalid vendor phone number (9-15 digits/hyphens).", None

    lead_days = parse_int(lead_time_days)
    if lead_days is None or lead_days < 1 or lead_days > 3650:
        return False, "ERR-1.1", "[ERR-1.1] Lead_Time_Days must be an integer between 1 and 3650.", None

    try:
        with db_connection(current_app.config) as conn:
            with conn.transaction():
                dup = conn.execute(
                    """
                    SELECT vendor_id FROM vendor
                    WHERE LOWER(company_name) = LOWER(%s)
                       OR LOWER(oem_code) = LOWER(%s)
                       OR LOWER(email) = LOWER(%s)
                    """,
                    (c_name, c_oem, c_email),
                ).fetchone()
                if dup is not None:
                    return (
                        False,
                        "ERR-1.1",
                        f"[ERR-1.1] Vendor with matching Company_Name, OEM_Code, or Email already exists ({dup['vendor_id']}).",
                        None,
                    )

                new_id = (vendor_id or "").strip() or next_prefixed_id(conn, "vendor", "vendor_id", "VND-", 3)
                row = conn.execute(
                    """
                    INSERT INTO vendor (
                        vendor_id, company_name, oem_code, contact_person,
                        phone, email, address, lead_time_days, vendor_status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'Approved')
                    RETURNING *
                    """,
                    (new_id, c_name, c_oem, c_contact, c_phone, c_email, c_addr, lead_days),
                ).fetchone()
    except psycopg.errors.UniqueViolation:
        return (
            False,
            "ERR-1.1",
            "[ERR-1.1] Vendor with matching Company_Name, OEM_Code, or Email already exists.",
            None,
        )

    return (
        True,
        "OK-1.1",
        f"[OK-1.1] Vendor {row['vendor_id']} ({row['company_name']}) onboarded as Approved.",
        dict(row),
    )


def _validate_line_items(conn, line_items: list[dict], err_code: str) -> tuple[bool, str, list[dict] | None]:
    """Validate PO line items, check part existence/uniqueness, and compute line subtotals."""
    if not line_items:
        return False, f"[{err_code}] At least one PO line item is required.", None

    validated: list[dict] = []
    seen_parts: set[str] = set()
    for idx, item in enumerate(line_items, start=1):
        part_id = (item.get("part_id") or "").strip()
        if not part_id:
            return False, f"[{err_code}] Line {idx}: Part_ID is required.", None
        if part_id in seen_parts:
            return False, f"[{err_code}] Duplicate Part_ID {part_id} in PO line items.", None
        seen_parts.add(part_id)

        qty = parse_int(item.get("ordered_qty"))
        if qty is None or qty < 1 or qty > 1_000_000:
            return False, f"[{err_code}] Ordered_Qty must be between 1 and 1,000,000 (got {item.get('ordered_qty')}).", None

        price = parse_decimal(item.get("agreed_unit_price"))
        if price is not None:
            price = quantize_2dp(price)
        if price is None or price <= Decimal("0") or price > MAX_DECIMAL_10_2:
            return False, f"[{err_code}] Agreed_Unit_Price must be > 0 and <= {MAX_DECIMAL_10_2} (got {item.get('agreed_unit_price')}).", None

        part = conn.execute(
            "SELECT part_id, health_status FROM spare_part WHERE part_id = %s",
            (part_id,),
        ).fetchone()
        if part is None:
            return False, f"[{err_code}] Spare Part {part_id} does not exist.", None
        if part["health_status"] in ("Discontinued", "Quarantined"):
            return False, f"[{err_code}] Cannot order {part['health_status']} Spare Part {part_id}.", None

        validated.append(
            {
                "part_id": part_id,
                "ordered_qty": qty,
                "agreed_unit_price": price,
            }
        )
    return True, "", validated


def create_purchase_order(
    *,
    vendor_id: str,
    line_items: list[dict],
    order_date: str | date | None = None,
    po_status: str = "Draft",
    po_remarks: str | None = None,
    po_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 1.1: Create a Draft or Submitted Purchase Order with auto-calculated ETA & Total."""
    clean_vendor_id = (vendor_id or "").strip()
    clean_status = (po_status or "Draft").strip()
    if clean_status not in ("Draft", "Submitted"):
        return False, "ERR-1.1", "[ERR-1.1] Initial PO_Status must be Draft or Submitted.", None

    if order_date is None or (isinstance(order_date, str) and not order_date.strip()):
        parsed_order_date = today_myt()
    else:
        parsed_order_date = parse_date(order_date)
        if parsed_order_date is None:
            return False, "ERR-1.1", "[ERR-1.1] Invalid Order_Date (expected YYYY-MM-DD).", None

    clean_remarks = (po_remarks or "").strip()
    if too_long(clean_remarks, 255):
        return False, "ERR-1.1", "[ERR-1.1] PO_Remarks cannot exceed 255 characters.", None

    try:
        with db_connection(current_app.config) as conn:
            with conn.transaction():
                vendor = conn.execute(
                    "SELECT vendor_id, company_name, lead_time_days, vendor_status FROM vendor WHERE vendor_id = %s FOR SHARE",
                    (clean_vendor_id,),
                ).fetchone()
                if vendor is None:
                    return False, "ERR-1.1", f"[ERR-1.1] Vendor {clean_vendor_id} not found.", None

                if vendor["vendor_status"] != "Approved":
                    return (
                        False,
                        "ERR-1.1",
                        f"[ERR-1.1] Cannot issue PO to {vendor['vendor_status']} vendor {clean_vendor_id}.",
                        None,
                    )

                ok_items, err_msg, validated_items = _validate_line_items(conn, line_items, "ERR-1.1")
                if not ok_items or validated_items is None:
                    return False, "ERR-1.1", err_msg, None

                try:
                    expected_delivery = parsed_order_date + timedelta(days=int(vendor["lead_time_days"]))
                except OverflowError:
                    return False, "ERR-1.1", "[ERR-1.1] Order_Date plus Lead_Time_Days exceeds valid calendar date range.", None
                total_amount = sum(
                    (Decimal(it["ordered_qty"]) * it["agreed_unit_price"] for it in validated_items),
                    Decimal("0.00"),
                ).quantize(Decimal("0.01"))
                if total_amount > MAX_DECIMAL_12_2:
                    return False, "ERR-1.1", "[ERR-1.1] PO Total_Amount exceeds maximum allowed currency limit.", None

                year_prefix = f"PO-{parsed_order_date.year}-"

                new_po_id = (po_id or "").strip() or next_prefixed_id(conn, "purchase_order", "po_id", year_prefix, 3)
                po_row = conn.execute(
                    """
                    INSERT INTO purchase_order (
                        po_id, vendor_id, order_date, expected_delivery_date,
                        po_status, total_amount, po_remarks
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING *
                    """,
                    (
                        new_po_id,
                        clean_vendor_id,
                        parsed_order_date,
                        expected_delivery,
                        clean_status,
                        total_amount,
                        clean_remarks or None,
                    ),
                ).fetchone()

                for it in validated_items:
                    conn.execute(
                        """
                        INSERT INTO po_line_item (po_id, part_id, ordered_qty, agreed_unit_price)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (new_po_id, it["part_id"], it["ordered_qty"], it["agreed_unit_price"]),
                    )
    except psycopg.errors.UniqueViolation:
        return False, "ERR-1.1", "[ERR-1.1] Purchase Order ID already exists.", None

    payload = dict(po_row)
    payload["line_items"] = validated_items
    return (
        True,
        "OK-1.1",
        f"[OK-1.1] {clean_status} {new_po_id} created (Total: RM {total_amount:,.2f}).",
        payload,
    )


def update_draft_po(
    *,
    po_id: str,
    line_items: list[dict],
    po_status: str = "Draft",
    po_remarks: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 1.3 (Draft mode): Update Draft PO line items, recalculate Total_Amount, and/or submit."""
    clean_po_id = (po_id or "").strip()
    target_status = (po_status or "Draft").strip()
    if target_status not in ("Draft", "Submitted"):
        return False, "ERR-1.3", "[ERR-1.3] Target status must be Draft or Submitted.", None

    clean_remarks = (po_remarks or "").strip()
    if too_long(clean_remarks, 255):
        return False, "ERR-1.3", "[ERR-1.3] PO_Remarks cannot exceed 255 characters.", None

    with db_connection(current_app.config) as conn:
        with conn.transaction():
            po = conn.execute(
                """
                SELECT po.po_id, po.po_status, po.vendor_id, v.vendor_status
                FROM purchase_order po
                JOIN vendor v ON v.vendor_id = po.vendor_id
                WHERE po.po_id = %s
                FOR UPDATE OF po
                """,
                (clean_po_id,),
            ).fetchone()
            if po is None:
                return False, "ERR-1.3", f"[ERR-1.3] Purchase Order {clean_po_id} not found.", None

            if po["po_status"] != "Draft":
                return (
                    False,
                    "ERR-1.3",
                    f"[ERR-1.3] Cannot edit {clean_po_id} because PO_Status is {po['po_status']}.",
                    None,
                )

            if target_status == "Submitted" and po["vendor_status"] != "Approved":
                return (
                    False,
                    "ERR-1.3",
                    f"[ERR-1.3] Cannot submit {clean_po_id} because vendor {po['vendor_id']} is {po['vendor_status']}.",
                    None,
                )

            ok_items, err_msg, validated_items = _validate_line_items(conn, line_items, "ERR-1.3")
            if not ok_items or validated_items is None:
                return False, "ERR-1.3", err_msg, None

            total_amount = sum(
                (Decimal(it["ordered_qty"]) * it["agreed_unit_price"] for it in validated_items),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
            if total_amount > MAX_DECIMAL_12_2:
                return False, "ERR-1.3", "[ERR-1.3] PO Total_Amount exceeds maximum allowed currency limit.", None

            conn.execute("DELETE FROM po_line_item WHERE po_id = %s", (clean_po_id,))
            for it in validated_items:
                conn.execute(
                    """
                    INSERT INTO po_line_item (po_id, part_id, ordered_qty, agreed_unit_price)
                    VALUES (%s, %s, %s, %s)
                    """,
                    (clean_po_id, it["part_id"], it["ordered_qty"], it["agreed_unit_price"]),
                )
            updated_po = conn.execute(
                """
                UPDATE purchase_order
                SET po_status = %s,
                    total_amount = %s,
                    po_remarks = %s
                WHERE po_id = %s
                RETURNING *
                """,
                (target_status, total_amount, clean_remarks or None, clean_po_id),
            ).fetchone()

    payload = dict(updated_po)
    payload["line_items"] = validated_items
    action_word = "submitted" if target_status == "Submitted" else "updated"
    return (
        True,
        "OK-1.3",
        f"[OK-1.3] {clean_po_id} {action_word} (Total: RM {total_amount:,.2f}).",
        payload,
    )


def submit_draft_po(po_id: str) -> tuple[bool, str, str, dict | None]:
    """Process 1.3 (Submit shortcut): Transition Draft PO -> Submitted."""
    clean_po_id = (po_id or "").strip()
    with db_connection(current_app.config) as conn:
        with conn.transaction():
            po = conn.execute(
                """
                SELECT po.po_id, po.po_status, po.vendor_id, v.vendor_status
                FROM purchase_order po
                JOIN vendor v ON v.vendor_id = po.vendor_id
                WHERE po.po_id = %s
                FOR UPDATE OF po
                """,
                (clean_po_id,),
            ).fetchone()
            if po is None:
                return False, "ERR-1.3", f"[ERR-1.3] Purchase Order {clean_po_id} not found.", None
            if po["po_status"] != "Draft":
                return (
                    False,
                    "ERR-1.3",
                    f"[ERR-1.3] Cannot submit {clean_po_id} because PO_Status is {po['po_status']}.",
                    None,
                )
            if po["vendor_status"] != "Approved":
                return (
                    False,
                    "ERR-1.3",
                    f"[ERR-1.3] Cannot submit {clean_po_id} because vendor {po['vendor_id']} is {po['vendor_status']}.",
                    None,
                )
            bad_part = conn.execute(
                """
                SELECT sp.part_id, sp.health_status
                FROM po_line_item li
                JOIN spare_part sp ON sp.part_id = li.part_id
                WHERE li.po_id = %s AND sp.health_status IN ('Quarantined', 'Discontinued')
                ORDER BY li.part_id
                LIMIT 1
                """,
                (clean_po_id,),
            ).fetchone()
            if bad_part is not None:
                return (
                    False,
                    "ERR-1.3",
                    f"[ERR-1.3] Cannot submit {clean_po_id} because part {bad_part['part_id']} is {bad_part['health_status']}.",
                    None,
                )
            row = conn.execute(
                "UPDATE purchase_order SET po_status = 'Submitted' WHERE po_id = %s RETURNING *",
                (clean_po_id,),
            ).fetchone()
    return True, "OK-1.3", f"[OK-1.3] Draft {clean_po_id} submitted to vendor.", dict(row)


def receive_shipment_qa(
    *,
    po_id: str,
    inspections: list[dict],
    received_date: str | date | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 1.3 (Shipment Arrival & QA): Record QA verdicts and atomically increment stock."""
    clean_po_id = (po_id or "").strip()
    if received_date is None or (isinstance(received_date, str) and not received_date.strip()):
        parsed_recv_date = today_myt()
    else:
        parsed_recv_date = parse_date(received_date)
        if parsed_recv_date is None:
            return False, "ERR-1.3", "[ERR-1.3] Invalid Received_Date (expected YYYY-MM-DD).", None

    with db_connection(current_app.config) as conn:
        with conn.transaction():
            po = conn.execute(
                "SELECT po_id, po_status, order_date FROM purchase_order WHERE po_id = %s FOR UPDATE",
                (clean_po_id,),
            ).fetchone()
            if po is None:
                return False, "ERR-1.3", f"[ERR-1.3] Purchase Order {clean_po_id} not found.", None
            if po["po_status"] != "Submitted":
                return (
                    False,
                    "ERR-1.3",
                    f"[ERR-1.3] Cannot receive {clean_po_id} because PO_Status is {po['po_status']}.",
                    None,
                )
            if parsed_recv_date < po["order_date"]:
                return (
                    False,
                    "ERR-1.3",
                    f"[ERR-1.3] Received_Date ({parsed_recv_date}) cannot be earlier than Order_Date ({po['order_date']}).",
                    None,
                )

            existing_lines = conn.execute(
                "SELECT part_id, ordered_qty FROM po_line_item WHERE po_id = %s ORDER BY part_id",
                (clean_po_id,),
            ).fetchall()
            ordered_by_part = {row["part_id"]: int(row["ordered_qty"]) for row in existing_lines}
            if not ordered_by_part:
                return False, "ERR-1.3", f"[ERR-1.3] {clean_po_id} has no line items.", None

            insp_by_part: dict[str, dict] = {}
            for item in inspections:
                part_id = (item.get("part_id") or "").strip()
                if part_id not in ordered_by_part:
                    return False, "ERR-1.3", f"[ERR-1.3] Part {part_id} is not on {clean_po_id}.", None
                if part_id in insp_by_part:
                    return False, "ERR-1.3", f"[ERR-1.3] Duplicate inspection entry for Part {part_id}.", None

                ordered_qty = ordered_by_part[part_id]
                recv_qty = parse_int(item.get("received_qty"))
                if recv_qty is None or recv_qty < 0:
                    return False, "ERR-1.3", f"[ERR-1.3] Received_Qty for {part_id} must be >= 0.", None
                if recv_qty > ordered_qty:
                    return (
                        False,
                        "ERR-1.3",
                        f"[ERR-1.3] Received_Qty ({recv_qty}) cannot exceed Ordered_Qty ({ordered_qty}).",
                        None,
                    )

                qa_status = (item.get("inspection_status") or "").strip()
                if qa_status not in VALID_INSPECTION_STATUSES:
                    return False, "ERR-1.3", f"[ERR-1.3] Invalid Inspection_Status: {qa_status}.", None

                remarks = (item.get("inspection_remarks") or "").strip()
                if too_long(remarks, 255):
                    return False, "ERR-1.3", "[ERR-1.3] Inspection_Remarks cannot exceed 255 characters.", None

                if qa_status == "Failed":
                    if recv_qty != 0:
                        return (
                            False,
                            "ERR-1.3",
                            "[ERR-1.3] Failed inspection requires Received_Qty == 0.",
                            None,
                        )
                    if not remarks:
                        return (
                            False,
                            "ERR-1.3",
                            "[ERR-1.3] Inspection_Remarks is mandatory when Inspection_Status is Failed.",
                            None,
                        )

                if qa_status == "Partial_Reject":
                    if recv_qty <= 0 or recv_qty >= ordered_qty:
                        return (
                            False,
                            "ERR-1.3",
                            f"[ERR-1.3] Partial_Reject requires 0 < Received_Qty < Ordered_Qty ({ordered_qty}).",
                            None,
                        )
                    if not remarks:
                        return (
                            False,
                            "ERR-1.3",
                            "[ERR-1.3] Inspection_Remarks is mandatory when Inspection_Status is Partial_Reject.",
                            None,
                        )

                if qa_status == "Passed" and recv_qty < ordered_qty:
                    return (
                        False,
                        "ERR-1.3",
                        f"[ERR-1.3] Inspection_Status 'Passed' is disallowed when Received_Qty ({recv_qty}) < Ordered_Qty ({ordered_qty}).",
                        None,
                    )

                if recv_qty < ordered_qty and not remarks:
                    return (
                        False,
                        "ERR-1.3",
                        "[ERR-1.3] Inspection_Remarks is mandatory whenever Received_Qty < Ordered_Qty.",
                        None,
                    )

                insp_by_part[part_id] = {
                    "part_id": part_id,
                    "received_qty": recv_qty,
                    "inspection_status": qa_status,
                    "inspection_remarks": remarks or None,
                }

            if set(insp_by_part.keys()) != set(ordered_by_part.keys()):
                return False, "ERR-1.3", "[ERR-1.3] All PO line items must be inspected.", None

            for part_id in sorted(insp_by_part):
                data = insp_by_part[part_id]
                if data["inspection_status"] in ("Passed", "Partial_Reject") and data["received_qty"] > 0:
                    cur_part = conn.execute(
                        "SELECT stock_qty FROM spare_part WHERE part_id = %s FOR UPDATE",
                        (part_id,),
                    ).fetchone()
                    if cur_part is not None and int(cur_part["stock_qty"]) + data["received_qty"] > MAX_INT32:
                        return (
                            False,
                            "ERR-1.3",
                            f"[ERR-1.3] Receiving {data['received_qty']} unit(s) for {part_id} would exceed maximum stock limit.",
                            None,
                        )

            stock_updates: list[str] = []
            for part_id, data in insp_by_part.items():
                conn.execute(
                    """
                    UPDATE po_line_item
                    SET received_qty = %s,
                        inspection_status = %s,
                        inspection_remarks = %s
                    WHERE po_id = %s AND part_id = %s
                    """,
                    (
                        data["received_qty"],
                        data["inspection_status"],
                        data["inspection_remarks"],
                        clean_po_id,
                        part_id,
                    ),
                )
                if data["inspection_status"] in ("Passed", "Partial_Reject") and data["received_qty"] > 0:
                    sp_row = conn.execute(
                        """
                        UPDATE spare_part
                        SET stock_qty = stock_qty + %s
                        WHERE part_id = %s
                        RETURNING part_id, stock_qty, reorder_level, health_status
                        """,
                        (data["received_qty"], part_id),
                    ).fetchone()
                    if (
                        sp_row is not None
                        and sp_row["stock_qty"] > sp_row["reorder_level"]
                        and sp_row["health_status"] == "Low_Stock"
                    ):
                        conn.execute(
                            "UPDATE spare_part SET health_status = 'Serviceable' WHERE part_id = %s",
                            (part_id,),
                        )
                    stock_updates.append(f"{part_id} +{data['received_qty']}")

            po_row = conn.execute(
                """
                UPDATE purchase_order
                SET po_status = 'Received',
                    received_date = %s
                WHERE po_id = %s
                RETURNING *
                """,
                (parsed_recv_date, clean_po_id),
            ).fetchone()

    summary = ", ".join(stock_updates) if stock_updates else "0 units accepted"
    return (
        True,
        "OK-1.3",
        f"[OK-1.3] {clean_po_id} marked Received; {summary}.",
        {"po": dict(po_row), "inspections": list(insp_by_part.values())},
    )


def delete_or_cancel_po(po_id: str) -> tuple[bool, str, str, dict | None]:
    """Process 1.4: Permanently delete Draft PO (cascade) or cancel Submitted PO."""
    clean_po_id = (po_id or "").strip()
    with db_connection(current_app.config) as conn:
        with conn.transaction():
            po = conn.execute(
                "SELECT po_id, po_status FROM purchase_order WHERE po_id = %s FOR UPDATE",
                (clean_po_id,),
            ).fetchone()
            if po is None:
                return False, "ERR-1.4", f"[ERR-1.4] Purchase Order {clean_po_id} not found.", None

            status = po["po_status"]
            if status == "Received":
                return (
                    False,
                    "ERR-1.4",
                    f"[ERR-1.4] Cannot delete {clean_po_id} because shipment has already been Received.",
                    None,
                )
            if status == "Cancelled":
                return False, "ERR-1.4", f"[ERR-1.4] {clean_po_id} is already Cancelled.", None

            if status == "Draft":
                conn.execute("DELETE FROM purchase_order WHERE po_id = %s", (clean_po_id,))
                return (
                    True,
                    "OK-1.4",
                    f"[OK-1.4] Unsubmitted Draft {clean_po_id} deleted.",
                    {"po_id": clean_po_id, "action": "deleted"},
                )

            # status == 'Submitted'
            row = conn.execute(
                "UPDATE purchase_order SET po_status = 'Cancelled' WHERE po_id = %s RETURNING *",
                (clean_po_id,),
            ).fetchone()
            return (
                True,
                "OK-1.4",
                f"[OK-1.4] Submitted {clean_po_id} cancelled.",
                dict(row),
            )


def blacklist_vendor(vendor_id: str) -> tuple[bool, str, str, dict | None]:
    """Process 1.4: Deactivate a non-compliant vendor as Blacklisted if no Submitted POs are pending."""
    clean_vendor_id = (vendor_id or "").strip()
    with db_connection(current_app.config) as conn:
        with conn.transaction():
            vendor = conn.execute(
                "SELECT vendor_id, company_name, vendor_status FROM vendor WHERE vendor_id = %s FOR UPDATE",
                (clean_vendor_id,),
            ).fetchone()
            if vendor is None:
                return False, "ERR-1.4", f"[ERR-1.4] Vendor {clean_vendor_id} not found.", None

            if vendor["vendor_status"] == "Blacklisted":
                return False, "ERR-1.4", f"[ERR-1.4] Vendor {clean_vendor_id} is already Blacklisted.", None

            pending = conn.execute(
                "SELECT COUNT(*) AS cnt FROM purchase_order WHERE vendor_id = %s AND po_status = 'Submitted'",
                (clean_vendor_id,),
            ).fetchone()
            if pending and pending["cnt"] > 0:
                return (
                    False,
                    "ERR-1.4",
                    f"[ERR-1.4] Cannot blacklist {clean_vendor_id} while {pending['cnt']} Submitted PO(s) are pending.",
                    None,
                )

            row = conn.execute(
                "UPDATE vendor SET vendor_status = 'Blacklisted' WHERE vendor_id = %s RETURNING *",
                (clean_vendor_id,),
            ).fetchone()

    return (
        True,
        "OK-1.4",
        f"[OK-1.4] Vendor {clean_vendor_id} ({row['company_name']}) marked Blacklisted.",
        dict(row),
    )
