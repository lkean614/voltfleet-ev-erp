"""Module 5 service layer: Customer & EV registration, directory search, odometer/booking control, and deactivation."""

from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal
import re

from flask import current_app
import psycopg

from core.audit import log_audit
from core.database import db_connection, next_prefixed_id, today_myt
from modules.m2_inventory.service import sync_prime_battery_stock
from core.validators import (
    MAX_INT32,
    PLATE_RE,
    is_valid_email,
    is_valid_phone,
    is_valid_vin,
    parse_date,
    parse_decimal,
    parse_int,
    too_long,
)

VALID_CUSTOMER_TYPES = ("Individual", "Corporate_Fleet")
VALID_INTERVAL_FILTERS = ("All", "OVERDUE", "DUE_SOON", "OK", "UPCOMING")
VALID_DEACTIVATE_VEHICLE_STATUSES = ("Sold", "Decommissioned")
DEFAULT_SERVICE_INTERVAL_KM = 15000
DEFAULT_SERVICE_INTERVAL_MONTHS = 6
DUE_SOON_KM_THRESHOLD = 1500
DUE_SOON_DAYS_THRESHOLD = 30


def _add_months(base: date, months: int) -> date:
    """Add calendar months to `base`, clamping day to the target month's last day."""
    total_months = (base.year * 12 + (base.month - 1)) + months
    year = total_months // 12
    month = (total_months % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(base.day, last_day))


def compute_interval_status(
    current_mileage_km: int,
    next_service_mileage_km: int,
    next_service_date: date,
    *,
    today: date | None = None,
) -> str:
    """Return 'OVERDUE', 'DUE_SOON', or 'OK' for a vehicle's preventive service interval."""
    ref = today or today_myt()
    if current_mileage_km >= next_service_mileage_km or ref > next_service_date:
        return "OVERDUE"
    km_remaining = next_service_mileage_km - current_mileage_km
    days_remaining = (next_service_date - ref).days
    if km_remaining <= DUE_SOON_KM_THRESHOLD or days_remaining <= DUE_SOON_DAYS_THRESHOLD:
        return "DUE_SOON"
    return "OK"


def _has_active_work_order(conn, *, vehicle_id: str | None = None, customer_id: str | None = None) -> bool:
    """Return True if the target vehicle or customer has any Work Order not Ready/Cancelled."""
    if vehicle_id is not None:
        row = conn.execute(
            """
            SELECT 1 FROM work_order
            WHERE vehicle_id = %s AND work_status NOT IN ('Ready', 'Cancelled')
            LIMIT 1
            """,
            (vehicle_id,),
        ).fetchone()
        return row is not None
    row = conn.execute(
        """
        SELECT 1
        FROM work_order wo
        JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
        WHERE v.customer_id = %s AND wo.work_status NOT IN ('Ready', 'Cancelled')
        LIMIT 1
        """,
        (customer_id,),
    ).fetchone()
    return row is not None


def _has_open_invoice(conn, *, vehicle_id: str | None = None, customer_id: str | None = None) -> bool:
    """Return True if the target vehicle or customer has an Unpaid or Partially_Paid invoice."""
    if vehicle_id is not None:
        row = conn.execute(
            """
            SELECT 1
            FROM invoice_warranty iw
            JOIN work_order wo ON wo.workorder_id = iw.workorder_id
            WHERE wo.vehicle_id = %s AND iw.payment_status IN ('Draft', 'Unpaid', 'Partially_Paid')
            LIMIT 1
            """,
            (vehicle_id,),
        ).fetchone()
        return row is not None
    row = conn.execute(
        """
        SELECT 1
        FROM invoice_warranty iw
        JOIN work_order wo ON wo.workorder_id = iw.workorder_id
        JOIN vehicle v ON v.vehicle_id = wo.vehicle_id
        WHERE v.customer_id = %s AND iw.payment_status IN ('Draft', 'Unpaid', 'Partially_Paid')
        LIMIT 1
        """,
        (customer_id,),
    ).fetchone()
    return row is not None


def list_active_customers(conn=None) -> list[dict]:
    """Return Active customers ordered by customer_id."""
    sql = """
        SELECT customer_id, owner_name, customer_type, phone, email, address, registration_date, account_status
        FROM customer
        WHERE account_status = 'Active'
        ORDER BY customer_id
    """
    if conn is not None:
        return conn.execute(sql).fetchall()
    with db_connection(current_app.config) as c:
        return c.execute(sql).fetchall()


def list_available_batteries(conn=None) -> list[dict]:
    """Return Grade A In_Stock battery packs not yet mounted in any vehicle."""
    sql = """
        SELECT b.battery_serial_no, b.part_id, b.soh_pct, b.grade_status, b.pack_status
        FROM battery_inventory b
        JOIN spare_part sp ON sp.part_id = b.part_id
        LEFT JOIN vehicle v ON v.battery_serial_no = b.battery_serial_no
        WHERE b.pack_status = 'In_Stock'
          AND b.grade_status = 'Grade A'
          AND sp.health_status NOT IN ('Quarantined', 'Discontinued')
          AND v.vehicle_id IS NULL
        ORDER BY b.battery_serial_no
    """
    if conn is not None:
        return conn.execute(sql).fetchall()
    with db_connection(current_app.config) as c:
        return c.execute(sql).fetchall()


def get_vehicle_detail(vehicle_id: str, conn=None) -> dict | None:
    """Fetch a single vehicle joined with customer and mounted battery details."""
    sql = """
        SELECT v.*,
               c.owner_name, c.customer_type, c.phone, c.email, c.address, c.account_status,
               b.soh_pct, b.grade_status, b.pack_status
        FROM vehicle v
        JOIN customer c ON c.customer_id = v.customer_id
        LEFT JOIN battery_inventory b ON b.battery_serial_no = v.battery_serial_no
        WHERE v.vehicle_id = %s
    """
    if conn is not None:
        row = conn.execute(sql, (vehicle_id,)).fetchone()
    else:
        with db_connection(current_app.config) as c:
            row = c.execute(sql, (vehicle_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["interval_status"] = compute_interval_status(
        item["current_mileage_km"],
        item["next_service_mileage_km"],
        item["next_service_date"],
    )
    return item


def register_customer_and_vehicle(
    *,
    existing_customer_id: str | None = None,
    owner_name: str = "",
    customer_type: str = "Individual",
    phone: str = "",
    email: str = "",
    address: str = "",
    plate_no: str = "",
    vin: str = "",
    vehicle_make: str = "",
    vehicle_model: str = "",
    registration_date: str | date = "",
    battery_capacity_kwh: object = "",
    current_mileage_km: object = "",
    next_service_mileage_km: object = None,
    next_service_date: str | date | None = None,
    preferred_booking_date: str | date | None = None,
    battery_serial_no: str | None = None,
    staff_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 5.1: Register a new Customer (or link existing) and EV Vehicle asset."""
    today = today_myt()
    clean_existing_cust = (existing_customer_id or "").strip()

    if not clean_existing_cust:
        clean_owner = (owner_name or "").strip()
        clean_type = (customer_type or "Individual").strip()
        clean_phone = (phone or "").strip()
        clean_email = (email or "").strip().lower()
        clean_address = (address or "").strip()
        if not clean_owner or not clean_address:
            return False, "ERR-5.1", "[ERR-5.1] Owner name and billing address are required.", None
        if too_long(clean_owner, 100) or too_long(clean_address, 255) or too_long(clean_email, 100):
            return False, "ERR-5.1", "[ERR-5.1] Owner name, email, or address exceeds maximum allowed length.", None
        if clean_type not in VALID_CUSTOMER_TYPES:
            return False, "ERR-5.1", "[ERR-5.1] Customer type must be Individual or Corporate_Fleet.", None
        if not is_valid_phone(clean_phone):
            return False, "ERR-5.1", "[ERR-5.1] Invalid phone number format.", None
        if not is_valid_email(clean_email):
            return False, "ERR-5.1", "[ERR-5.1] Invalid email address format.", None

    clean_plate = re.sub(r"\s+", " ", (plate_no or "").strip().upper())
    clean_vin = (vin or "").strip().upper()
    clean_make = (vehicle_make or "").strip()
    clean_model = (vehicle_model or "").strip()
    clean_bat_sn = (battery_serial_no or "").strip().upper() or None

    if not clean_plate or not PLATE_RE.match(clean_plate):
        return False, "ERR-5.1", "[ERR-5.1] Invalid JPJ plate number format.", None
    if not is_valid_vin(clean_vin):
        return (
            False,
            "ERR-5.1",
            "[ERR-5.1] VIN must be exactly 17 alphanumeric characters (excluding I, O, Q).",
            None,
        )
    if not clean_make or not clean_model or too_long(clean_make, 40) or too_long(clean_model, 60):
        return False, "ERR-5.1", "[ERR-5.1] Vehicle make (<=40) and model (<=60) are required.", None

    reg_date = parse_date(registration_date)
    if reg_date is None:
        return False, "ERR-5.1", "[ERR-5.1] Valid vehicle registration date (YYYY-MM-DD) is required.", None
    if reg_date > today:
        return False, "ERR-5.1", "[ERR-5.1] Vehicle registration date cannot be in the future.", None

    cap_kwh = parse_decimal(battery_capacity_kwh)
    if cap_kwh is None or cap_kwh < Decimal("20") or cap_kwh > Decimal("200"):
        return False, "ERR-5.1", "[ERR-5.1] Battery capacity (kWh) must be between 20.00 and 200.00 kWh.", None

    mileage_km = parse_int(current_mileage_km)
    if mileage_km is None or mileage_km < 0 or mileage_km > MAX_INT32:
        return False, "ERR-5.1", "[ERR-5.1] Current mileage must be between 0 and 2,147,483,647.", None

    if next_service_mileage_km is None or str(next_service_mileage_km).strip() == "":
        target_mileage_km = min(mileage_km + DEFAULT_SERVICE_INTERVAL_KM, MAX_INT32)
    else:
        target_mileage_km = parse_int(next_service_mileage_km)
        if target_mileage_km is None or target_mileage_km < mileage_km or target_mileage_km > MAX_INT32:
            return (
                False,
                "ERR-5.1",
                "[ERR-5.1] Next service mileage must be >= current mileage and <= 2,147,483,647.",
                None,
            )

    if next_service_date is None or (isinstance(next_service_date, str) and next_service_date.strip() == ""):
        target_service_date = _add_months(today, DEFAULT_SERVICE_INTERVAL_MONTHS)
    else:
        target_service_date = parse_date(next_service_date)
        if target_service_date is None:
            return False, "ERR-5.1", "[ERR-5.1] Invalid next service date format.", None

    booking_date: date | None = None
    if preferred_booking_date is not None and (not isinstance(preferred_booking_date, str) or preferred_booking_date.strip() != ""):
        booking_date = parse_date(preferred_booking_date)
        if booking_date is None:
            return False, "ERR-5.1", "[ERR-5.1] Invalid preferred booking date format.", None
        if booking_date < today:
            return False, "ERR-5.1", "[ERR-5.1] Preferred booking date cannot be in the past.", None

    try:
        with db_connection(current_app.config) as conn:
            with conn.transaction():
                dup_plate = conn.execute(
                    "SELECT vehicle_id FROM vehicle WHERE UPPER(plate_no) = %s",
                    (clean_plate,),
                ).fetchone()
                if dup_plate is not None:
                    return (
                        False,
                        "ERR-5.1",
                        f"[ERR-5.1] Plate number {clean_plate} is already registered.",
                        None,
                    )

                dup_vin = conn.execute(
                    "SELECT vehicle_id FROM vehicle WHERE UPPER(vin) = %s",
                    (clean_vin,),
                ).fetchone()
                if dup_vin is not None:
                    return (
                        False,
                        "ERR-5.1",
                        f"[ERR-5.1] VIN {clean_vin} is already registered.",
                        None,
                    )

                bat_part_id: str | None = None
                if clean_bat_sn is not None:
                    bat = conn.execute(
                        """
                        SELECT b.battery_serial_no, b.part_id, b.pack_status, b.grade_status, sp.health_status AS part_health_status
                        FROM battery_inventory b
                        JOIN spare_part sp ON sp.part_id = b.part_id
                        WHERE b.battery_serial_no = %s
                        FOR UPDATE OF b
                        """,
                        (clean_bat_sn,),
                    ).fetchone()
                    if bat is None:
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Battery serial {clean_bat_sn} not found in inventory.",
                            None,
                        )
                    if bat["part_health_status"] in ("Quarantined", "Discontinued"):
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Battery {clean_bat_sn} linked part {bat['part_id']} is '{bat['part_health_status']}'.",
                            None,
                        )
                    if bat["pack_status"] != "In_Stock":
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Battery {clean_bat_sn} is '{bat['pack_status']}', expected 'In_Stock'.",
                            None,
                        )
                    if bat["grade_status"] != "Grade A":
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Battery {clean_bat_sn} is '{bat['grade_status']}', only Grade A packs can be mounted.",
                            None,
                        )
                    mounted = conn.execute(
                        "SELECT vehicle_id FROM vehicle WHERE battery_serial_no = %s",
                        (clean_bat_sn,),
                    ).fetchone()
                    if mounted is not None:
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Battery {clean_bat_sn} is already mounted in {mounted['vehicle_id']}.",
                            None,
                        )
                    bat_part_id = bat["part_id"]

                created_customer = False
                if clean_existing_cust:
                    existing_cust = conn.execute(
                        "SELECT customer_id, account_status FROM customer WHERE customer_id = %s FOR SHARE",
                        (clean_existing_cust,),
                    ).fetchone()
                    if existing_cust is None:
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Customer {clean_existing_cust} not found.",
                            None,
                        )
                    if existing_cust["account_status"] != "Active":
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Customer {clean_existing_cust} is not Active.",
                            None,
                        )
                    customer_id = clean_existing_cust
                else:
                    dup_email = conn.execute(
                        "SELECT customer_id FROM customer WHERE LOWER(email) = %s",
                        (clean_email,),
                    ).fetchone()
                    if dup_email is not None:
                        return (
                            False,
                            "ERR-5.1",
                            f"[ERR-5.1] Customer email {clean_email} is already registered.",
                            None,
                        )
                    customer_id = next_prefixed_id(conn, "customer", "customer_id", "CUST-", 3)
                    conn.execute(
                        """
                        INSERT INTO customer (
                            customer_id, owner_name, customer_type, phone, email, address, registration_date, account_status
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'Active')
                        """,
                        (customer_id, clean_owner, clean_type, clean_phone, clean_email, clean_address, today),
                    )
                    created_customer = True

                vehicle_id = next_prefixed_id(conn, "vehicle", "vehicle_id", "VEH-", 3)
                conn.execute(
                    """
                    INSERT INTO vehicle (
                        vehicle_id, customer_id, battery_serial_no, plate_no, vin,
                        vehicle_make, vehicle_model, registration_date, battery_capacity_kwh,
                        current_mileage_km, next_service_date, next_service_mileage_km,
                        preferred_booking_date, vehicle_status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Active')
                    """,
                    (
                        vehicle_id,
                        customer_id,
                        clean_bat_sn,
                        clean_plate,
                        clean_vin,
                        clean_make,
                        clean_model,
                        reg_date,
                        cap_kwh,
                        mileage_km,
                        target_service_date,
                        target_mileage_km,
                        booking_date,
                    ),
                )

                if clean_bat_sn is not None:
                    conn.execute(
                        "UPDATE battery_inventory SET pack_status = 'Installed', bin_location = %s WHERE battery_serial_no = %s",
                        (f"VEH-MOUNT-{vehicle_id}"[:30], clean_bat_sn),
                    )
                    if bat_part_id:
                        sync_prime_battery_stock(conn, bat_part_id, -1)

                if staff_id:
                    if created_customer:
                        log_audit(
                            conn,
                            staff_id=staff_id,
                            module_code="M5",
                            action_type="CREATE",
                            entity_type="CUSTOMER",
                            entity_id=customer_id,
                            new_value=f"{clean_owner} ({clean_type})",
                        )
                    log_audit(
                        conn,
                        staff_id=staff_id,
                        module_code="M5",
                        action_type="CREATE",
                        entity_type="VEHICLE",
                        entity_id=vehicle_id,
                        new_value=f"{clean_plate} / {clean_vin} ({mileage_km} km)",
                    )
    except psycopg.errors.UniqueViolation:
        return (
            False,
            "ERR-5.1",
            "[ERR-5.1] Duplicate plate number, VIN, battery serial, or customer email.",
            None,
        )

    return (
        True,
        "OK-5.1",
        f"[OK-5.1] Customer {customer_id} & Vehicle {vehicle_id} ({clean_plate}) registered.",
        {
            "customer_id": customer_id,
            "vehicle_id": vehicle_id,
            "next_service_mileage_km": target_mileage_km,
            "next_service_date": target_service_date.isoformat(),
        },
    )


def search_fleet_directory(
    *,
    query: str = "",
    customer_type: str = "All",
    interval_status: str = "All",
) -> tuple[bool, str, str, dict | None]:
    """Process 5.2: Search and filter Vehicle + Customer + Battery directory with interval badges."""
    clean_q = (query or "").strip()
    clean_ctype = (customer_type or "All").strip()
    clean_interval = (interval_status or "All").strip()

    if clean_ctype not in ("All", *VALID_CUSTOMER_TYPES):
        return False, "ERR-5.2", f"[ERR-5.2] Invalid customer type filter: {clean_ctype}.", None
    if clean_interval not in VALID_INTERVAL_FILTERS:
        return False, "ERR-5.2", f"[ERR-5.2] Invalid service interval filter: {clean_interval}.", None

    veh_conditions = []
    veh_params: list = []
    cust_conditions = []
    cust_params: list = []

    if clean_ctype != "All":
        veh_conditions.append("c.customer_type = %s")
        veh_params.append(clean_ctype)
        cust_conditions.append("c.customer_type = %s")
        cust_params.append(clean_ctype)

    if clean_q:
        like = f"%{clean_q}%"
        veh_conditions.append(
            "(v.plate_no ILIKE %s OR v.vin ILIKE %s OR c.owner_name ILIKE %s "
            "OR v.vehicle_id ILIKE %s OR v.vehicle_make ILIKE %s OR v.vehicle_model ILIKE %s)"
        )
        veh_params.extend([like, like, like, like, like, like])
        cust_conditions.append(
            "(c.customer_id ILIKE %s OR c.owner_name ILIKE %s OR c.email ILIKE %s OR c.phone ILIKE %s)"
        )
        cust_params.extend([like, like, like, like])

    veh_where = f"WHERE {' AND '.join(veh_conditions)}" if veh_conditions else ""
    cust_where = f"WHERE {' AND '.join(cust_conditions)}" if cust_conditions else ""

    with db_connection(current_app.config) as conn:
        raw_vehicles = conn.execute(
            f"""
            SELECT v.*,
                   c.owner_name, c.customer_type, c.phone, c.email, c.account_status,
                   b.soh_pct, b.grade_status, b.pack_status
            FROM vehicle v
            JOIN customer c ON c.customer_id = v.customer_id
            LEFT JOIN battery_inventory b ON b.battery_serial_no = v.battery_serial_no
            {veh_where}
            ORDER BY v.vehicle_id
            """,
            veh_params,
        ).fetchall()

        customers = conn.execute(
            f"""
            SELECT c.*,
                   COUNT(v.vehicle_id) AS vehicle_count
            FROM customer c
            LEFT JOIN vehicle v ON v.customer_id = c.customer_id
            {cust_where}
            GROUP BY c.customer_id
            ORDER BY c.customer_id
            """,
            cust_params,
        ).fetchall()

    today = today_myt()
    vehicles = []
    for row in raw_vehicles:
        item = dict(row)
        if item["vehicle_status"] in VALID_DEACTIVATE_VEHICLE_STATUSES:
            status = "N/A"
        else:
            status = compute_interval_status(
                item["current_mileage_km"],
                item["next_service_mileage_km"],
                item["next_service_date"],
                today=today,
            )
        item["interval_status"] = status
        if clean_interval == "All":
            vehicles.append(item)
        elif clean_interval == "UPCOMING" and status in ("OVERDUE", "DUE_SOON"):
            vehicles.append(item)
        elif status == clean_interval:
            vehicles.append(item)

    if clean_q and not vehicles and not customers:
        return (
            False,
            "ERR-5.2",
            f"[ERR-5.2] No customer or EV vehicle records match '{clean_q}'.",
            {"vehicles": [], "customers": []},
        )

    return (
        True,
        "OK-5.2",
        f"[OK-5.2] Listed {len(vehicles)} vehicle(s) and {len(customers)} customer(s).",
        {"vehicles": vehicles, "customers": [dict(c) for c in customers]},
    )


def update_vehicle_and_contact(
    *,
    vehicle_id: str,
    new_mileage_km: object = None,
    preferred_booking_date: str | date | None = None,
    next_service_date: str | date | None = None,
    next_service_mileage_km: object = None,
    battery_serial_no: str | None = None,
    owner_name: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    address: str | None = None,
    staff_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 5.3: Update monotonic odometer, booking/service dates, and customer contact info."""
    today = today_myt()
    clean_vid = (vehicle_id or "").strip()

    try:
        with db_connection(current_app.config) as conn:
            with conn.transaction():
                veh = conn.execute(
                    """
                    SELECT v.*, c.owner_name, c.phone, c.email, c.address
                    FROM vehicle v
                    JOIN customer c ON c.customer_id = v.customer_id
                    WHERE v.vehicle_id = %s
                    FOR UPDATE OF v, c
                    """,
                    (clean_vid,),
                ).fetchone()
                if veh is None:
                    return False, "ERR-5.3", f"[ERR-5.3] Vehicle {clean_vid} not found.", None
                if veh["vehicle_status"] in VALID_DEACTIVATE_VEHICLE_STATUSES:
                    return (
                        False,
                        "ERR-5.3",
                        f"[ERR-5.3] Cannot update vehicle {clean_vid} because its status is '{veh['vehicle_status']}'.",
                        None,
                    )

                updated_mileage = veh["current_mileage_km"]
                if new_mileage_km is not None and str(new_mileage_km).strip() != "":
                    parsed_mileage = parse_int(new_mileage_km)
                    if parsed_mileage is None or parsed_mileage < 0 or parsed_mileage > MAX_INT32:
                        return False, "ERR-5.3", "[ERR-5.3] Mileage must be between 0 and 2,147,483,647.", None
                    if parsed_mileage < veh["current_mileage_km"]:
                        return (
                            False,
                            "ERR-5.3",
                            f"[ERR-5.3] Odometer rollback blocked: New mileage ({parsed_mileage:,} km) "
                            f"cannot be less than {veh['current_mileage_km']:,} km.",
                            None,
                        )
                    updated_mileage = parsed_mileage

                updated_booking = veh["preferred_booking_date"]
                if preferred_booking_date is not None:
                    if isinstance(preferred_booking_date, str) and preferred_booking_date.strip() == "":
                        if veh["preferred_booking_date"] is not None and veh["vehicle_status"] == "In_Workshop":
                            return (
                                False,
                                "ERR-5.3",
                                f"[ERR-5.3] Cannot clear booking date while {clean_vid} is In_Workshop.",
                                None,
                            )
                        updated_booking = None
                    else:
                        parsed_booking = parse_date(preferred_booking_date)
                        if parsed_booking is None:
                            return False, "ERR-5.3", "[ERR-5.3] Invalid preferred booking date format.", None
                        if parsed_booking != veh["preferred_booking_date"]:
                            if veh["vehicle_status"] == "In_Workshop":
                                return (
                                    False,
                                    "ERR-5.3",
                                    f"[ERR-5.3] Cannot reschedule booking date while {clean_vid} is In_Workshop.",
                                    None,
                                )
                            if parsed_booking < today:
                                return (
                                    False,
                                    "ERR-5.3",
                                    "[ERR-5.3] Preferred booking date cannot be in the past.",
                                    None,
                                )
                        updated_booking = parsed_booking

                updated_next_date = veh["next_service_date"]
                if next_service_date is not None and (not isinstance(next_service_date, str) or next_service_date.strip() != ""):
                    parsed_next_date = parse_date(next_service_date)
                    if parsed_next_date is None:
                        return False, "ERR-5.3", "[ERR-5.3] Invalid next service date format.", None
                    updated_next_date = parsed_next_date

                updated_next_mileage = veh["next_service_mileage_km"]
                if next_service_mileage_km is not None and str(next_service_mileage_km).strip() != "":
                    parsed_next_mileage = parse_int(next_service_mileage_km)
                    if parsed_next_mileage is None or parsed_next_mileage < 0 or parsed_next_mileage > MAX_INT32:
                        return False, "ERR-5.3", "[ERR-5.3] Next service mileage must be between 0 and 2,147,483,647.", None
                    updated_next_mileage = parsed_next_mileage

                # Optional customer contact updates
                new_owner = veh["owner_name"] if owner_name is None else owner_name.strip()
                new_phone = veh["phone"] if phone is None else phone.strip()
                new_email = veh["email"] if email is None else email.strip().lower()
                new_address = veh["address"] if address is None else address.strip()

                if not new_owner or not new_address or too_long(new_owner, 100) or too_long(new_address, 255) or too_long(new_email, 100):
                    return False, "ERR-5.3", "[ERR-5.3] Customer owner name (<=100), email (<=100), and address (<=255) are required.", None
                if not is_valid_phone(new_phone):
                    return False, "ERR-5.3", "[ERR-5.3] Invalid customer phone number format.", None
                if not is_valid_email(new_email):
                    return False, "ERR-5.3", "[ERR-5.3] Invalid customer email format.", None

                if new_email != veh["email"].lower():
                    dup = conn.execute(
                        "SELECT customer_id FROM customer WHERE LOWER(email) = %s AND customer_id <> %s",
                        (new_email, veh["customer_id"]),
                    ).fetchone()
                    if dup is not None:
                        return (
                            False,
                            "ERR-5.3",
                            f"[ERR-5.3] Email {new_email} is already in use by {dup['customer_id']}.",
                            None,
                        )

                updated_bat_sn = veh["battery_serial_no"]
                if battery_serial_no is not None:
                    clean_bat_sn = battery_serial_no.strip().upper() or None
                    if clean_bat_sn != veh["battery_serial_no"]:
                        if veh["vehicle_status"] == "In_Workshop":
                            return (
                                False,
                                "ERR-5.3",
                                f"[ERR-5.3] Cannot swap or unmount battery pack while {clean_vid} is In_Workshop.",
                                None,
                            )
                        if clean_bat_sn is not None:
                            bat = conn.execute(
                                """
                                SELECT b.battery_serial_no, b.part_id, b.pack_status, b.grade_status, sp.health_status AS part_health_status
                                FROM battery_inventory b
                                JOIN spare_part sp ON sp.part_id = b.part_id
                                WHERE b.battery_serial_no = %s
                                FOR UPDATE OF b
                                """,
                                (clean_bat_sn,),
                            ).fetchone()
                            if bat is None:
                                return False, "ERR-5.3", f"[ERR-5.3] Battery serial {clean_bat_sn} not found in inventory.", None
                            if bat["part_health_status"] in ("Quarantined", "Discontinued"):
                                return False, "ERR-5.3", f"[ERR-5.3] Battery {clean_bat_sn} linked part {bat['part_id']} is '{bat['part_health_status']}'.", None
                            if bat["pack_status"] != "In_Stock":
                                return False, "ERR-5.3", f"[ERR-5.3] Battery {clean_bat_sn} is '{bat['pack_status']}', expected 'In_Stock'.", None
                            if bat["grade_status"] != "Grade A":
                                return False, "ERR-5.3", f"[ERR-5.3] Battery {clean_bat_sn} is '{bat['grade_status']}', only Grade A packs can be mounted.", None
                            mounted = conn.execute(
                                "SELECT vehicle_id FROM vehicle WHERE battery_serial_no = %s AND vehicle_id <> %s",
                                (clean_bat_sn, clean_vid),
                            ).fetchone()
                            if mounted is not None:
                                return False, "ERR-5.3", f"[ERR-5.3] Battery {clean_bat_sn} is already mounted in {mounted['vehicle_id']}.", None
                            conn.execute(
                                "UPDATE battery_inventory SET pack_status = 'Installed', bin_location = %s WHERE battery_serial_no = %s",
                                (f"VEH-MOUNT-{clean_vid}"[:30], clean_bat_sn),
                            )
                            sync_prime_battery_stock(conn, bat["part_id"], -1)
                        if veh["battery_serial_no"] is not None:
                            conn.execute(
                                "UPDATE battery_inventory SET pack_status = 'Refurbishing', bin_location = 'HV-REFURB-INTAKE' WHERE battery_serial_no = %s AND pack_status = 'Installed'",
                                (veh["battery_serial_no"],),
                            )
                        updated_bat_sn = clean_bat_sn

                conn.execute(
                    """
                    UPDATE vehicle
                    SET current_mileage_km = %s,
                        preferred_booking_date = %s,
                        next_service_date = %s,
                        next_service_mileage_km = %s,
                        battery_serial_no = %s
                    WHERE vehicle_id = %s
                    """,
                    (updated_mileage, updated_booking, updated_next_date, updated_next_mileage, updated_bat_sn, clean_vid),
                )

                if (
                    new_owner != veh["owner_name"]
                    or new_phone != veh["phone"]
                    or new_email != veh["email"].lower()
                    or new_address != veh["address"]
                ):
                    conn.execute(
                        """
                        UPDATE customer
                        SET owner_name = %s, phone = %s, email = %s, address = %s
                        WHERE customer_id = %s
                        """,
                        (new_owner, new_phone, new_email, new_address, veh["customer_id"]),
                    )

                if staff_id:
                    log_audit(
                        conn,
                        staff_id=staff_id,
                        module_code="M5",
                        action_type="UPDATE",
                        entity_type="VEHICLE",
                        entity_id=clean_vid,
                        old_value=f"mileage={veh['current_mileage_km']}, booking={veh['preferred_booking_date']}",
                        new_value=f"mileage={updated_mileage}, booking={updated_booking}",
                    )
    except psycopg.errors.UniqueViolation:
        return False, "ERR-5.3", "[ERR-5.3] Duplicate email or battery serial conflict.", None

    return (
        True,
        "OK-5.3",
        f"[OK-5.3] Vehicle {clean_vid} odometer ({updated_mileage:,} km) and booking details updated.",
        {"vehicle_id": clean_vid, "current_mileage_km": updated_mileage},
    )


def update_customer_contact(
    *,
    customer_id: str,
    owner_name: str,
    phone: str,
    email: str,
    address: str,
    staff_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 5.3: Update customer contact information directly."""
    clean_cid = (customer_id or "").strip()
    clean_owner = (owner_name or "").strip()
    clean_phone = (phone or "").strip()
    clean_email = (email or "").strip().lower()
    clean_address = (address or "").strip()

    if not clean_owner or not clean_address or too_long(clean_owner, 100) or too_long(clean_address, 255) or too_long(clean_email, 100):
        return False, "ERR-5.3", "[ERR-5.3] Owner name (<=100), email (<=100), and address (<=255) are required.", None
    if not is_valid_phone(clean_phone):
        return False, "ERR-5.3", "[ERR-5.3] Invalid phone number format.", None
    if not is_valid_email(clean_email):
        return False, "ERR-5.3", "[ERR-5.3] Invalid email address format.", None

    try:
        with db_connection(current_app.config) as conn:
            with conn.transaction():
                cust = conn.execute(
                    "SELECT * FROM customer WHERE customer_id = %s FOR UPDATE",
                    (clean_cid,),
                ).fetchone()
                if cust is None:
                    return False, "ERR-5.3", f"[ERR-5.3] Customer {clean_cid} not found.", None

                dup = conn.execute(
                    "SELECT customer_id FROM customer WHERE LOWER(email) = %s AND customer_id <> %s",
                    (clean_email, clean_cid),
                ).fetchone()
                if dup is not None:
                    return False, "ERR-5.3", f"[ERR-5.3] Email {clean_email} is already registered.", None

                conn.execute(
                    """
                    UPDATE customer
                    SET owner_name = %s, phone = %s, email = %s, address = %s
                    WHERE customer_id = %s
                    """,
                    (clean_owner, clean_phone, clean_email, clean_address, clean_cid),
                )
                if staff_id:
                    log_audit(
                        conn,
                        staff_id=staff_id,
                        module_code="M5",
                        action_type="UPDATE",
                        entity_type="CUSTOMER",
                        entity_id=clean_cid,
                        old_value=f"{cust['owner_name']} / {cust['phone']}",
                        new_value=f"{clean_owner} / {clean_phone}",
                    )
    except psycopg.errors.UniqueViolation:
        return False, "ERR-5.3", f"[ERR-5.3] Email {clean_email} is already registered.", None

    return True, "OK-5.3", f"[OK-5.3] Customer {clean_cid} contact details updated.", {"customer_id": clean_cid}


def deactivate_vehicle(
    *,
    vehicle_id: str,
    target_status: str = "Sold",
    staff_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 5.4: Mark a vehicle Sold or Decommissioned if no active WOs or unpaid invoices exist."""
    clean_vid = (vehicle_id or "").strip()
    clean_status = (target_status or "Sold").strip()
    if clean_status not in VALID_DEACTIVATE_VEHICLE_STATUSES:
        return (
            False,
            "ERR-5.4",
            "[ERR-5.4] Vehicle status must be 'Sold' or 'Decommissioned'.",
            None,
        )

    with db_connection(current_app.config) as conn:
        with conn.transaction():
            veh = conn.execute(
                "SELECT vehicle_id, vehicle_status, battery_serial_no FROM vehicle WHERE vehicle_id = %s FOR UPDATE",
                (clean_vid,),
            ).fetchone()
            if veh is None:
                return False, "ERR-5.4", f"[ERR-5.4] Vehicle {clean_vid} not found.", None
            if veh["vehicle_status"] in VALID_DEACTIVATE_VEHICLE_STATUSES:
                return (
                    False,
                    "ERR-5.4",
                    f"[ERR-5.4] Vehicle {clean_vid} is already {veh['vehicle_status']}.",
                    None,
                )

            if _has_active_work_order(conn, vehicle_id=clean_vid):
                return (
                    False,
                    "ERR-5.4",
                    f"[ERR-5.4] Cannot mark {clean_vid} as {clean_status} while linked to active Work Orders.",
                    None,
                )
            if _has_open_invoice(conn, vehicle_id=clean_vid):
                return (
                    False,
                    "ERR-5.4",
                    f"[ERR-5.4] Cannot mark {clean_vid} as {clean_status} while linked to unpaid invoices.",
                    None,
                )

            if clean_status == "Decommissioned" and veh["battery_serial_no"]:
                conn.execute(
                    "UPDATE battery_inventory SET pack_status = 'Refurbishing', bin_location = 'HV-REFURB-INTAKE' WHERE battery_serial_no = %s AND pack_status = 'Installed'",
                    (veh["battery_serial_no"],),
                )
                conn.execute(
                    "UPDATE vehicle SET vehicle_status = %s, battery_serial_no = NULL WHERE vehicle_id = %s",
                    (clean_status, clean_vid),
                )
            else:
                conn.execute(
                    "UPDATE vehicle SET vehicle_status = %s WHERE vehicle_id = %s",
                    (clean_status, clean_vid),
                )
            if staff_id:
                log_audit(
                    conn,
                    staff_id=staff_id,
                    module_code="M5",
                    action_type="DEACTIVATE",
                    entity_type="VEHICLE",
                    entity_id=clean_vid,
                    old_value=veh["vehicle_status"],
                    new_value=clean_status,
                )

    return (
        True,
        "OK-5.4",
        f"[OK-5.4] Vehicle {clean_vid} status updated to {clean_status}.",
        {"vehicle_id": clean_vid, "vehicle_status": clean_status},
    )


def deactivate_customer(
    *,
    customer_id: str,
    staff_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Process 5.4: Mark a Customer Inactive if zero active WOs and zero unpaid invoices exist."""
    clean_cid = (customer_id or "").strip()

    with db_connection(current_app.config) as conn:
        with conn.transaction():
            cust = conn.execute(
                "SELECT customer_id, account_status FROM customer WHERE customer_id = %s FOR UPDATE",
                (clean_cid,),
            ).fetchone()
            if cust is None:
                return False, "ERR-5.4", f"[ERR-5.4] Customer {clean_cid} not found.", None
            if cust["account_status"] == "Inactive":
                return False, "ERR-5.4", f"[ERR-5.4] Customer {clean_cid} is already Inactive.", None

            if _has_active_work_order(conn, customer_id=clean_cid):
                return (
                    False,
                    "ERR-5.4",
                    f"[ERR-5.4] Cannot deactivate {clean_cid} while linked to active Work Orders.",
                    None,
                )
            if _has_open_invoice(conn, customer_id=clean_cid):
                return (
                    False,
                    "ERR-5.4",
                    f"[ERR-5.4] Cannot deactivate {clean_cid} while linked to unpaid invoices.",
                    None,
                )
            active_veh = conn.execute(
                """
                SELECT vehicle_id FROM vehicle
                WHERE customer_id = %s AND vehicle_status NOT IN ('Sold', 'Decommissioned')
                LIMIT 1
                """,
                (clean_cid,),
            ).fetchone()
            if active_veh is not None:
                return (
                    False,
                    "ERR-5.4",
                    f"[ERR-5.4] Cannot deactivate {clean_cid} while active vehicle {active_veh['vehicle_id']} is still registered.",
                    None,
                )

            conn.execute(
                "UPDATE customer SET account_status = 'Inactive' WHERE customer_id = %s",
                (clean_cid,),
            )
            if staff_id:
                log_audit(
                    conn,
                    staff_id=staff_id,
                    module_code="M5",
                    action_type="DEACTIVATE",
                    entity_type="CUSTOMER",
                    entity_id=clean_cid,
                    old_value=cust["account_status"],
                    new_value="Inactive",
                )

    return (
        True,
        "OK-5.4",
        f"[OK-5.4] Customer {clean_cid} account deactivated (Inactive).",
        {"customer_id": clean_cid, "account_status": "Inactive"},
    )
