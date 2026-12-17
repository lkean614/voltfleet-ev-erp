"""Module 3 service layer: Standardized Service Package & BOM Catalog (Processes 3.1–3.4)."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from flask import current_app
import psycopg

from core.audit import log_audit
from core.database import db_connection, next_prefixed_id
from core.validators import MAX_DECIMAL_8_2, MAX_DECIMAL_10_2, parse_decimal, parse_int, quantize_2dp, too_long

VALID_CATEGORIES = (
    "Preventive Maintenance",
    "HV Battery Service",
    "Powertrain & Inverter",
    "Thermal & Cooling",
    "Diagnostics",
)
VALID_HAZARD_CLASSES = (
    "Class_1_Standard",
    "Class_2_Low_Voltage",
    "Class_3_HV_Live",
)
VALID_CERT_LEVELS = (1, 2, 3)
VALID_PACKAGE_STATUSES = ("Active", "Archived", "Discontinued")


def _compute_base_price(hours: Decimal, rate: Decimal) -> Decimal:
    """Compute Base_Price = Decimal(hours * rate).quantize(0.01)."""
    return (hours * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _validate_package_fields(
    *,
    package_name: str,
    category: str,
    hazard_class: str,
    required_cert_level: object,
    estimated_labor_hours: object,
    labor_rate_per_hour: object,
    package_description: str,
    package_status: str = "Active",
) -> tuple[list[str], dict]:
    """Validate and parse core SERVICE_PACKAGE fields."""
    errors: list[str] = []
    clean_name = (package_name or "").strip()
    clean_cat = (category or "").strip()
    clean_hazard = (hazard_class or "").strip()
    clean_desc = (package_description or "").strip()
    clean_status = (package_status or "Active").strip()

    if not clean_name or too_long(clean_name, 100):
        errors.append("Package_Name is required (max 100 characters).")
    if clean_cat not in VALID_CATEGORIES:
        errors.append(f"Invalid Category '{clean_cat}'.")
    if clean_hazard not in VALID_HAZARD_CLASSES:
        errors.append(f"Invalid Hazard_Class '{clean_hazard}'.")
    if clean_status not in VALID_PACKAGE_STATUSES:
        errors.append(f"Invalid Package_Status '{clean_status}'.")
    if not clean_desc or too_long(clean_desc, 255):
        errors.append("Package_Description is required (max 255 characters).")

    cert_level = parse_int(required_cert_level)
    if cert_level not in VALID_CERT_LEVELS:
        errors.append("Required_Cert_Level must be 1, 2, or 3.")

    hours = parse_decimal(estimated_labor_hours)
    if hours is not None:
        hours = quantize_2dp(hours)
    if hours is None or hours < Decimal("0.5") or hours > Decimal("999.99"):
        errors.append("Estimated_Labor_Hours must be between 0.5 and 999.99.")

    rate = parse_decimal(labor_rate_per_hour)
    if rate is not None:
        rate = quantize_2dp(rate)
    if rate is None or rate <= Decimal("0") or rate > MAX_DECIMAL_8_2:
        errors.append(f"Labor_Rate_Per_Hour must be > 0 and <= {MAX_DECIMAL_8_2}.")

    if clean_hazard == "Class_3_HV_Live" and cert_level != 3:
        errors.append("Class_3_HV_Live packages require Level 3 certification.")

    parsed = {
        "package_name": clean_name,
        "category": clean_cat,
        "hazard_class": clean_hazard,
        "required_cert_level": cert_level,
        "estimated_labor_hours": hours,
        "labor_rate_per_hour": rate,
        "package_description": clean_desc,
        "package_status": clean_status,
    }
    return errors, parsed


def _validate_and_resolve_bom(conn, bom_items: list[dict] | None) -> tuple[list[str], list[dict]]:
    """Validate BOM rows against SPARE_PART and return resolved part metadata."""
    errors: list[str] = []
    resolved: list[dict] = []
    seen_parts: set[str] = set()

    for idx, item in enumerate(bom_items or [], start=1):
        part_id = (item.get("part_id") or "").strip()
        if not part_id:
            errors.append(f"BOM row {idx}: Part_ID is required.")
            continue
        if part_id in seen_parts:
            errors.append(f"BOM row {idx}: Duplicate Part_ID '{part_id}'.")
            continue
        seen_parts.add(part_id)

        qty = parse_int(item.get("required_qty"))
        if qty is None or qty < 1 or qty > 1_000_000:
            errors.append(f"BOM part {part_id}: Required_Qty must be between 1 and 1,000,000.")

        part_row = conn.execute(
            "SELECT part_id, part_name, category, unit_cost, health_status FROM spare_part WHERE part_id = %s",
            (part_id,),
        ).fetchone()
        if part_row is None:
            errors.append(f"BOM part '{part_id}' does not exist in SPARE_PART.")
            continue
        if part_row["health_status"] in ("Discontinued", "Quarantined"):
            errors.append(f"BOM part '{part_id}' is {part_row['health_status']} and cannot be bundled.")
            continue

        raw_mandatory = item.get("is_mandatory", True)
        if isinstance(raw_mandatory, str):
            is_mandatory = raw_mandatory.strip().lower() in ("1", "true", "yes", "on")
        else:
            is_mandatory = bool(raw_mandatory)

        resolved.append(
            {
                "part_id": part_id,
                "required_qty": qty or 0,
                "is_mandatory": is_mandatory,
                "category": part_row["category"],
                "unit_cost": part_row["unit_cost"],
            }
        )

    return errors, resolved


def _bom_readiness_status(
    stock_qty: int,
    required_qty: int,
    reorder_level: int,
    health_status: str = "Serviceable",
) -> str:
    """Compute live warehouse readiness label for a BOM component."""
    if health_status in ("Quarantined", "Discontinued"):
        return health_status
    if stock_qty < required_qty:
        return "Shortage"
    if stock_qty <= reorder_level:
        return "Below_ROP"
    return "Ready"


def list_spare_parts_for_bom(*, conn=None) -> list[dict]:
    """Return active SPARE_PART rows ordered by part_id for BOM selector dropdowns."""
    with db_connection(current_app.config, conn=conn) as c:
        return c.execute(
            """
            SELECT part_id, part_sku, part_name, category, nominal_voltage_v,
                   unit_cost, stock_qty, reorder_level, bin_location, health_status
            FROM spare_part
            WHERE health_status NOT IN ('Discontinued', 'Quarantined')
            ORDER BY part_id
            """
        ).fetchall()


def get_service_package(servicepkg_id: str, *, conn=None) -> dict | None:
    """Fetch a single SERVICE_PACKAGE with its BOM items and active work order IDs."""
    clean_id = (servicepkg_id or "").strip()
    if not clean_id:
        return None
    with db_connection(current_app.config, conn=conn) as c:
        pkg = c.execute(
            "SELECT * FROM service_package WHERE servicepkg_id = %s",
            (clean_id,),
        ).fetchone()
        if pkg is None:
            return None

        bom_items = c.execute(
            """
            SELECT b.servicepkg_id, b.part_id, b.required_qty, b.is_mandatory,
                   p.part_sku, p.part_name, p.category, p.nominal_voltage_v,
                   p.unit_cost, p.stock_qty, p.reorder_level, p.bin_location, p.health_status
            FROM package_part_bom b
            JOIN spare_part p ON p.part_id = b.part_id
            WHERE b.servicepkg_id = %s
            ORDER BY b.part_id
            """,
            (clean_id,),
        ).fetchall()

        active_wos = c.execute(
            """
            SELECT workorder_id, work_status
            FROM work_order
            WHERE servicepkg_id = %s AND work_status NOT IN ('Ready', 'Cancelled')
            ORDER BY workorder_id
            """,
            (clean_id,),
        ).fetchall()

    enriched_bom = []
    bom_cost = Decimal("0.00")
    for item in bom_items:
        row = dict(item)
        row["readiness_status"] = _bom_readiness_status(
            row["stock_qty"], row["required_qty"], row["reorder_level"], row["health_status"]
        )
        row["line_cost"] = (Decimal(row["required_qty"]) * row["unit_cost"]).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        bom_cost += row["line_cost"]
        enriched_bom.append(row)

    pkg_dict = dict(pkg)
    pkg_dict["bom_items"] = enriched_bom
    pkg_dict["bom_parts_cost"] = bom_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    pkg_dict["total_estimated_cost"] = (pkg_dict["base_price"] + pkg_dict["bom_parts_cost"]).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    pkg_dict["active_workorders"] = [dict(w) for w in active_wos]
    pkg_dict["is_booking_ready"] = all(
        b["stock_qty"] >= b["required_qty"] and b["health_status"] not in ("Quarantined", "Discontinued")
        for b in enriched_bom
        if b["is_mandatory"]
    )
    return pkg_dict


def create_service_package(
    *,
    package_name: str,
    category: str,
    hazard_class: str,
    required_cert_level: object,
    estimated_labor_hours: object,
    labor_rate_per_hour: object,
    package_description: str,
    bom_items: list[dict] | None = None,
    staff_id: str = "STF-000",
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 3.1: Create SERVICE_PACKAGE + PACKAGE_PART_BOM rows with computed Base_Price."""
    errors, parsed = _validate_package_fields(
        package_name=package_name,
        category=category,
        hazard_class=hazard_class,
        required_cert_level=required_cert_level,
        estimated_labor_hours=estimated_labor_hours,
        labor_rate_per_hour=labor_rate_per_hour,
        package_description=package_description,
    )

    with db_connection(current_app.config, conn=conn) as c:
        if parsed["package_name"]:
            dup = c.execute(
                "SELECT servicepkg_id FROM service_package WHERE LOWER(package_name) = LOWER(%s)",
                (parsed["package_name"],),
            ).fetchone()
            if dup is not None:
                errors.append(f"Package_Name '{parsed['package_name']}' already exists ({dup['servicepkg_id']}).")

        bom_errors, resolved_bom = _validate_and_resolve_bom(c, bom_items)
        errors.extend(bom_errors)
        if not resolved_bom and not bom_errors:
            errors.append("At least one spare part BOM item is required.")
        if any(item["category"] == "Battery Pack" for item in resolved_bom) and parsed["required_cert_level"] is not None and parsed["required_cert_level"] < 3:
            errors.append("Packages with a 'Battery Pack' BOM part require Level 3 certification.")

        if errors:
            return False, "ERR-3.1", f"[ERR-3.1] {' '.join(errors)}", None

        base_price = _compute_base_price(parsed["estimated_labor_hours"], parsed["labor_rate_per_hour"])
        if base_price > MAX_DECIMAL_10_2:
            return False, "ERR-3.1", f"[ERR-3.1] Base_Price exceeds maximum allowed limit ({MAX_DECIMAL_10_2}).", None

        try:
            with c.transaction():
                pkg_id = next_prefixed_id(c, "service_package", "servicepkg_id", "PKG-", 3)
                c.execute(
                    """
                    INSERT INTO service_package (
                        servicepkg_id, package_name, category, hazard_class,
                        required_cert_level, estimated_labor_hours, labor_rate_per_hour,
                        base_price, package_description, package_status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'Active')
                    """,
                    (
                        pkg_id,
                        parsed["package_name"],
                        parsed["category"],
                        parsed["hazard_class"],
                        parsed["required_cert_level"],
                        parsed["estimated_labor_hours"],
                        parsed["labor_rate_per_hour"],
                        base_price,
                        parsed["package_description"],
                    ),
                )
                for item in resolved_bom:
                    c.execute(
                        """
                        INSERT INTO package_part_bom (servicepkg_id, part_id, required_qty, is_mandatory)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (pkg_id, item["part_id"], item["required_qty"], item["is_mandatory"]),
                    )
                log_audit(
                    c,
                    staff_id=staff_id,
                    module_code="M3",
                    action_type="CREATE_SERVICE_PACKAGE",
                    entity_type="SERVICE_PACKAGE",
                    entity_id=pkg_id,
                    new_value=f"{parsed['package_name']} | Base_Price={base_price} | BOM={len(resolved_bom)}",
                )
        except psycopg.errors.UniqueViolation:
            return False, "ERR-3.1", f"[ERR-3.1] Package_Name '{parsed['package_name']}' already exists.", None

    return (
        True,
        "OK-3.1",
        f"[OK-3.1] Package {pkg_id} created (Base Price: RM {base_price:.2f}).",
        {
            "servicepkg_id": pkg_id,
            "base_price": base_price,
            "bom_count": len(resolved_bom),
        },
    )


def search_service_packages(
    *,
    category: str = "All",
    hazard_class: str = "All",
    required_cert_level: str = "All",
    package_status: str = "All",
    max_labor_hours: object = "",
    query: str = "",
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 3.2: Search & filter service packages with live BOM stock readiness."""
    clean_cat = (category or "All").strip()
    clean_hazard = (hazard_class or "All").strip()
    clean_cert_raw = str(required_cert_level if required_cert_level is not None else "All").strip()
    clean_status = (package_status or "All").strip()
    clean_max_hours_raw = str(max_labor_hours if max_labor_hours is not None else "").strip()
    clean_query = (query or "").strip()

    errors: list[str] = []
    if clean_cat != "All" and clean_cat not in VALID_CATEGORIES:
        errors.append(f"Invalid Category filter '{clean_cat}'.")
    if clean_hazard != "All" and clean_hazard not in VALID_HAZARD_CLASSES:
        errors.append(f"Invalid Hazard_Class filter '{clean_hazard}'.")
    if clean_status != "All" and clean_status not in VALID_PACKAGE_STATUSES:
        errors.append(f"Invalid Package_Status filter '{clean_status}'.")

    cert_filter: int | None = None
    if clean_cert_raw != "All" and clean_cert_raw != "":
        cert_filter = parse_int(clean_cert_raw)
        if cert_filter not in VALID_CERT_LEVELS:
            errors.append(f"Invalid Required_Cert_Level filter '{clean_cert_raw}'.")

    max_hours_filter: Decimal | None = None
    if clean_max_hours_raw != "":
        max_hours_filter = parse_decimal(clean_max_hours_raw)
        if max_hours_filter is None or max_hours_filter <= Decimal("0"):
            errors.append("Maximum Labor Hours filter must be a positive number.")

    if errors:
        return False, "ERR-3.2", f"[ERR-3.2] {' '.join(errors)}", None

    sql = "SELECT * FROM service_package WHERE 1=1"
    params: list[object] = []

    if clean_cat != "All":
        sql += " AND category = %s"
        params.append(clean_cat)
    if clean_hazard != "All":
        sql += " AND hazard_class = %s"
        params.append(clean_hazard)
    if cert_filter is not None:
        sql += " AND required_cert_level = %s"
        params.append(cert_filter)
    if clean_status != "All":
        sql += " AND package_status = %s"
        params.append(clean_status)
    if max_hours_filter is not None:
        sql += " AND estimated_labor_hours <= %s"
        params.append(max_hours_filter)
    if clean_query:
        like_pat = f"%{clean_query}%"
        sql += " AND (servicepkg_id ILIKE %s OR package_name ILIKE %s OR package_description ILIKE %s)"
        params.extend([like_pat, like_pat, like_pat])

    sql += " ORDER BY servicepkg_id"

    with db_connection(current_app.config, conn=conn) as c:
        pkg_rows = c.execute(sql, tuple(params)).fetchall()
        pkg_ids = [r["servicepkg_id"] for r in pkg_rows]

        bom_by_pkg: dict[str, list[dict]] = {pid: [] for pid in pkg_ids}
        bom_flat: list[dict] = []
        active_wos_by_pkg: dict[str, list[dict]] = {pid: [] for pid in pkg_ids}

        if pkg_ids:
            bom_rows = c.execute(
                """
                SELECT b.servicepkg_id, b.part_id, b.required_qty, b.is_mandatory,
                       p.part_sku, p.part_name, p.category, p.unit_cost,
                       p.stock_qty, p.reorder_level, p.bin_location, p.health_status
                FROM package_part_bom b
                JOIN spare_part p ON p.part_id = b.part_id
                WHERE b.servicepkg_id = ANY(%s)
                ORDER BY b.servicepkg_id, b.part_id
                """,
                (pkg_ids,),
            ).fetchall()

            for b in bom_rows:
                item = dict(b)
                item["readiness_status"] = _bom_readiness_status(
                    item["stock_qty"], item["required_qty"], item["reorder_level"], item["health_status"]
                )
                item["line_cost"] = (Decimal(item["required_qty"]) * item["unit_cost"]).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                bom_by_pkg[item["servicepkg_id"]].append(item)
                bom_flat.append(item)

            wo_rows = c.execute(
                """
                SELECT servicepkg_id, workorder_id, work_status
                FROM work_order
                WHERE servicepkg_id = ANY(%s) AND work_status NOT IN ('Ready', 'Cancelled')
                ORDER BY workorder_id
                """,
                (pkg_ids,),
            ).fetchall()
            for w in wo_rows:
                active_wos_by_pkg[w["servicepkg_id"]].append(dict(w))

    packages: list[dict] = []
    for r in pkg_rows:
        pkg = dict(r)
        items = bom_by_pkg[pkg["servicepkg_id"]]
        pkg["bom_items"] = items
        pkg["bom_parts_cost"] = sum((i["line_cost"] for i in items), Decimal("0.00")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        pkg["active_workorders"] = active_wos_by_pkg[pkg["servicepkg_id"]]
        pkg["is_booking_ready"] = all(
            i["stock_qty"] >= i["required_qty"] and i["health_status"] not in ("Quarantined", "Discontinued")
            for i in items
            if i["is_mandatory"]
        )
        packages.append(pkg)

    return (
        True,
        "OK-3.2",
        f"[OK-3.2] Retrieved {len(packages)} service package(s) with live BOM stock status.",
        {"packages": packages, "bom_rows": bom_flat},
    )


def update_service_package(
    *,
    servicepkg_id: str,
    package_name: str,
    category: str,
    hazard_class: str,
    required_cert_level: object,
    estimated_labor_hours: object,
    labor_rate_per_hour: object,
    package_description: str,
    package_status: str = "Active",
    bom_items: list[dict] | None = None,
    staff_id: str = "STF-000",
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 3.3: Update package pricing, cert level, and BOM rows."""
    clean_id = (servicepkg_id or "").strip()
    if not clean_id:
        return False, "ERR-3.3", "[ERR-3.3] ServicePkg_ID is required.", None

    errors, parsed = _validate_package_fields(
        package_name=package_name,
        category=category,
        hazard_class=hazard_class,
        required_cert_level=required_cert_level,
        estimated_labor_hours=estimated_labor_hours,
        labor_rate_per_hour=labor_rate_per_hour,
        package_description=package_description,
        package_status=package_status,
    )

    try:
        with db_connection(current_app.config, conn=conn) as c:
            with c.transaction():
                existing = c.execute(
                    "SELECT * FROM service_package WHERE servicepkg_id = %s FOR UPDATE",
                    (clean_id,),
                ).fetchone()
                if existing is None:
                    return False, "ERR-3.3", f"[ERR-3.3] Service package '{clean_id}' not found.", None

                active_wos = c.execute(
                    """
                    SELECT workorder_id
                    FROM work_order
                    WHERE servicepkg_id = %s AND work_status NOT IN ('Ready', 'Cancelled')
                    ORDER BY workorder_id
                    """,
                    (clean_id,),
                ).fetchall()
                if active_wos:
                    wo_list = ", ".join(w["workorder_id"] for w in active_wos)
                    return (
                        False,
                        "ERR-3.3",
                        f"[ERR-3.3] Cannot edit or deactivate {clean_id} while active Work Order(s) {wo_list} are in progress.",
                        None,
                    )

                if parsed["package_name"]:
                    dup = c.execute(
                        """
                        SELECT servicepkg_id FROM service_package
                        WHERE LOWER(package_name) = LOWER(%s) AND servicepkg_id <> %s
                        """,
                        (parsed["package_name"], clean_id),
                    ).fetchone()
                    if dup is not None:
                        errors.append(f"Package_Name '{parsed['package_name']}' already belongs to {dup['servicepkg_id']}.")

                bom_errors, resolved_bom = _validate_and_resolve_bom(c, bom_items)
                errors.extend(bom_errors)
                if not resolved_bom and not bom_errors:
                    errors.append("At least one spare part BOM item is required.")

                has_battery_pack = any(item["category"] == "Battery Pack" for item in resolved_bom)
                if has_battery_pack and parsed["required_cert_level"] is not None and parsed["required_cert_level"] < 3:
                    errors.append(
                        "Cannot downgrade Required_Cert_Level below 3 while BOM includes a 'Battery Pack' part."
                    )

                if errors:
                    return False, "ERR-3.3", f"[ERR-3.3] {' '.join(errors)}", None

                new_base_price = _compute_base_price(parsed["estimated_labor_hours"], parsed["labor_rate_per_hour"])
                if new_base_price > MAX_DECIMAL_10_2:
                    return False, "ERR-3.3", f"[ERR-3.3] Base_Price exceeds maximum allowed limit ({MAX_DECIMAL_10_2}).", None

                c.execute(
                    """
                    UPDATE service_package
                    SET package_name = %s,
                        category = %s,
                        hazard_class = %s,
                        required_cert_level = %s,
                        estimated_labor_hours = %s,
                        labor_rate_per_hour = %s,
                        base_price = %s,
                        package_description = %s,
                        package_status = %s
                    WHERE servicepkg_id = %s
                    """,
                    (
                        parsed["package_name"],
                        parsed["category"],
                        parsed["hazard_class"],
                        parsed["required_cert_level"],
                        parsed["estimated_labor_hours"],
                        parsed["labor_rate_per_hour"],
                        new_base_price,
                        parsed["package_description"],
                        parsed["package_status"],
                        clean_id,
                    ),
                )
                c.execute("DELETE FROM package_part_bom WHERE servicepkg_id = %s", (clean_id,))
                for item in resolved_bom:
                    c.execute(
                        """
                        INSERT INTO package_part_bom (servicepkg_id, part_id, required_qty, is_mandatory)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (clean_id, item["part_id"], item["required_qty"], item["is_mandatory"]),
                    )
                log_audit(
                    c,
                    staff_id=staff_id,
                    module_code="M3",
                    action_type="UPDATE_SERVICE_PACKAGE",
                    entity_type="SERVICE_PACKAGE",
                    entity_id=clean_id,
                    old_value=f"Base_Price={existing['base_price']}, Cert={existing['required_cert_level']}",
                    new_value=f"Base_Price={new_base_price}, Cert={parsed['required_cert_level']}, BOM={len(resolved_bom)}",
                )
    except psycopg.errors.UniqueViolation:
        return False, "ERR-3.3", f"[ERR-3.3] Package_Name '{parsed['package_name']}' already exists.", None

    return (
        True,
        "OK-3.3",
        f"[OK-3.3] {clean_id} updated (New Base Price: RM {new_base_price:.2f}).",
        {"servicepkg_id": clean_id, "base_price": new_base_price, "bom_count": len(resolved_bom)},
    )


def archive_service_package(
    *,
    servicepkg_id: str,
    staff_id: str = "STF-000",
    conn=None,
) -> tuple[bool, str, str, dict | None]:
    """Process 3.4: Soft-archive a service package if zero active WORK_ORDERs reference it."""
    clean_id = (servicepkg_id or "").strip()
    if not clean_id:
        return False, "ERR-3.4", "[ERR-3.4] ServicePkg_ID is required.", None

    with db_connection(current_app.config, conn=conn) as c:
        with c.transaction():
            existing = c.execute(
                "SELECT servicepkg_id, package_status FROM service_package WHERE servicepkg_id = %s FOR UPDATE",
                (clean_id,),
            ).fetchone()
            if existing is None:
                return False, "ERR-3.4", f"[ERR-3.4] Service package '{clean_id}' not found.", None
            if existing["package_status"] == "Archived":
                return False, "ERR-3.4", f"[ERR-3.4] Service package '{clean_id}' is already Archived.", None

            active_wos = c.execute(
                """
                SELECT workorder_id
                FROM work_order
                WHERE servicepkg_id = %s AND work_status NOT IN ('Ready', 'Cancelled')
                ORDER BY workorder_id
                """,
                (clean_id,),
            ).fetchall()

            if active_wos:
                wo_list = ", ".join(w["workorder_id"] for w in active_wos)
                return (
                    False,
                    "ERR-3.4",
                    f"[ERR-3.4] Cannot archive {clean_id} while active Work Order(s) {wo_list} are in progress.",
                    None,
                )

            c.execute(
                "UPDATE service_package SET package_status = 'Archived' WHERE servicepkg_id = %s",
                (clean_id,),
            )
            log_audit(
                c,
                staff_id=staff_id,
                module_code="M3",
                action_type="ARCHIVE_SERVICE_PACKAGE",
                entity_type="SERVICE_PACKAGE",
                entity_id=clean_id,
                old_value=existing["package_status"],
                new_value="Archived",
            )

    return (
        True,
        "OK-3.4",
        f"[OK-3.4] Service package {clean_id} archived.",
        {"servicepkg_id": clean_id, "package_status": "Archived"},
    )
