"""Tier 2: Admin operational governance service (Staff User management, Audit Log queries, Reset DB)."""

from __future__ import annotations

import psycopg

from core.auth import ALL_ROLES
from core.audit import log_audit
from core.database import next_prefixed_id
from core.init_db import SEED_SQL_PATH, SEED_STAFF_USERS
from core.validators import is_valid_email
from werkzeug.security import generate_password_hash


def list_staff_and_technicians(conn: psycopg.Connection) -> dict:
    """Fetch all staff_user accounts (with linked technician name) and all technicians."""
    staff_users = conn.execute(
        """
        SELECT
            s.staff_id,
            s.full_name,
            s.email,
            s.role,
            s.technician_id,
            s.account_status,
            s.created_at,
            t.tech_name,
            t.cert_level
        FROM staff_user s
        LEFT JOIN technician t ON t.technician_id = s.technician_id
        ORDER BY s.staff_id
        """
    ).fetchall()

    technicians = conn.execute(
        """
        SELECT technician_id, tech_name, cert_level, tech_status
        FROM technician
        ORDER BY technician_id
        """
    ).fetchall()

    return {
        "staff_users": staff_users,
        "technicians": technicians,
        "roles": ALL_ROLES,
    }


def _validate_technician_link(
    conn: psycopg.Connection,
    technician_id: str | None,
    *,
    role: str,
    exclude_staff_id: str | None = None,
) -> tuple[bool, str, str | None]:
    """Validate Technician_ID matches role and is not linked to another staff_user."""
    clean_tech = (technician_id or "").strip() or None
    if role == "Technician" and clean_tech is None:
        return False, "[ERR-ADMIN] Technician role requires a linked Technician_ID.", None
    if role != "Technician" and clean_tech is not None:
        return False, "[ERR-ADMIN] Only Technician accounts can be linked to a Technician_ID.", None
    if clean_tech is None:
        return True, "", None

    tech_row = conn.execute(
        "SELECT technician_id FROM technician WHERE technician_id = %s",
        (clean_tech,),
    ).fetchone()
    if tech_row is None:
        return False, f"[ERR-ADMIN] Technician {clean_tech} does not exist.", None

    conflict = conn.execute(
        """
        SELECT staff_id FROM staff_user
        WHERE technician_id = %s AND (%s::text IS NULL OR staff_id <> %s)
        """,
        (clean_tech, exclude_staff_id, exclude_staff_id),
    ).fetchone()
    if conflict is not None:
        return (
            False,
            f"[ERR-ADMIN] Technician {clean_tech} is already linked to {conflict['staff_id']}.",
            None,
        )
    return True, "", clean_tech


def create_staff_user(
    conn: psycopg.Connection,
    *,
    actor_staff_id: str,
    full_name: str,
    email: str,
    password: str,
    role: str,
    technician_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Create a new STAFF_USER with salted password hash and write an AUDIT_LOG row."""
    clean_name = (full_name or "").strip()
    clean_email = (email or "").strip().lower()
    if not clean_name or len(clean_name) > 100:
        return False, "ERR-ADMIN", "[ERR-ADMIN] Full name is required (max 100 characters).", None
    if not is_valid_email(clean_email) or len(clean_email) > 100:
        return False, "ERR-ADMIN", "[ERR-ADMIN] A valid staff email address (max 100 chars) is required.", None
    if not (password or "").strip() or len(password) < 6:
        return False, "ERR-ADMIN", "[ERR-ADMIN] Password must be at least 6 characters.", None
    if role not in ALL_ROLES:
        return False, "ERR-ADMIN", f"[ERR-ADMIN] Invalid role: {role}.", None

    try:
        with conn.transaction():
            existing = conn.execute(
                "SELECT staff_id FROM staff_user WHERE LOWER(email) = %s",
                (clean_email,),
            ).fetchone()
            if existing is not None:
                return False, "ERR-ADMIN", f"[ERR-ADMIN] Email {clean_email} is already registered.", None

            ok_tech, tech_msg, clean_tech = _validate_technician_link(conn, technician_id, role=role)
            if not ok_tech:
                return False, "ERR-ADMIN", tech_msg, None

            new_staff_id = next_prefixed_id(conn, "staff_user", "staff_id", "STF-", 3)
            pw_hash = generate_password_hash(password)
            conn.execute(
                """
                INSERT INTO staff_user (
                    staff_id, full_name, email, password_hash, role, technician_id, account_status
                ) VALUES (%s, %s, %s, %s, %s, %s, 'Active')
                """,
                (new_staff_id, clean_name, clean_email, pw_hash, role, clean_tech),
            )
            log_audit(
                conn,
                staff_id=actor_staff_id,
                module_code="ADMIN",
                action_type="STAFF_CREATE",
                entity_type="STAFF_USER",
                entity_id=new_staff_id,
                old_value=None,
                new_value=f"Email={clean_email}; Role={role}; Technician_ID={clean_tech or 'None'}",
                remarks=f"Created staff account for {clean_name}",
            )
    except psycopg.errors.UniqueViolation:
        return False, "ERR-ADMIN", "[ERR-ADMIN] Duplicate staff email or linked Technician_ID.", None

    return (
        True,
        "OK-ADMIN",
        f"[OK-ADMIN] Staff account {new_staff_id} ({clean_email}) created as {role}.",
        {"staff_id": new_staff_id, "email": clean_email, "role": role, "technician_id": clean_tech},
    )


def _other_active_admins_exist(conn: psycopg.Connection, exclude_staff_id: str) -> bool:
    """Return True if at least one other Active Admin exists besides exclude_staff_id."""
    rows = conn.execute(
        """
        SELECT staff_id
        FROM staff_user
        WHERE role = 'Admin' AND account_status = 'Active' AND staff_id <> %s
        ORDER BY staff_id
        FOR UPDATE
        """,
        (exclude_staff_id,),
    ).fetchall()
    return len(rows) > 0


def update_staff_user(
    conn: psycopg.Connection,
    *,
    actor_staff_id: str,
    target_staff_id: str,
    role: str,
    technician_id: str | None = None,
) -> tuple[bool, str, str, dict | None]:
    """Update a Staff User's role and/or linked Technician_ID with last-Admin guard."""
    if role not in ALL_ROLES:
        return False, "ERR-ADMIN", f"[ERR-ADMIN] Invalid role: {role}.", None

    try:
        with conn.transaction():
            existing = conn.execute(
                "SELECT staff_id, full_name, role, technician_id, account_status FROM staff_user WHERE staff_id = %s FOR UPDATE",
                (target_staff_id,),
            ).fetchone()
            if existing is None:
                return False, "ERR-ADMIN", f"[ERR-ADMIN] Staff user {target_staff_id} not found.", None

            if (
                existing["role"] == "Admin"
                and existing["account_status"] == "Active"
                and role != "Admin"
                and not _other_active_admins_exist(conn, target_staff_id)
            ):
                return False, "ERR-ADMIN", "[ERR-ADMIN] Cannot change role of the last active Admin account.", None

            ok_tech, tech_msg, clean_tech = _validate_technician_link(
                conn, technician_id, role=role, exclude_staff_id=target_staff_id
            )
            if not ok_tech:
                return False, "ERR-ADMIN", tech_msg, None

            conn.execute(
                "UPDATE staff_user SET role = %s, technician_id = %s WHERE staff_id = %s",
                (role, clean_tech, target_staff_id),
            )
            log_audit(
                conn,
                staff_id=actor_staff_id,
                module_code="ADMIN",
                action_type="STAFF_UPDATE",
                entity_type="STAFF_USER",
                entity_id=target_staff_id,
                old_value=f"Role={existing['role']}; Technician_ID={existing['technician_id'] or 'None'}",
                new_value=f"Role={role}; Technician_ID={clean_tech or 'None'}",
                remarks=f"Updated role/technician link for {existing['full_name']}",
            )
    except psycopg.errors.UniqueViolation:
        return False, "ERR-ADMIN", "[ERR-ADMIN] Duplicate staff email or linked Technician_ID.", None

    return (
        True,
        "OK-ADMIN",
        f"[OK-ADMIN] Updated {target_staff_id} ({role}, Technician: {clean_tech or 'None'}).",
        {"staff_id": target_staff_id, "role": role, "technician_id": clean_tech},
    )


def reset_staff_password(
    conn: psycopg.Connection,
    *,
    actor_staff_id: str,
    target_staff_id: str,
    new_password: str,
) -> tuple[bool, str, str, dict | None]:
    """Reset a Staff User's salted password hash and write an AUDIT_LOG row."""
    if not (new_password or "").strip() or len(new_password) < 6:
        return False, "ERR-ADMIN", "[ERR-ADMIN] New password must be at least 6 characters.", None

    with conn.transaction():
        existing = conn.execute(
            "SELECT staff_id, full_name FROM staff_user WHERE staff_id = %s",
            (target_staff_id,),
        ).fetchone()
        if existing is None:
            return False, "ERR-ADMIN", f"[ERR-ADMIN] Staff user {target_staff_id} not found.", None

        pw_hash = generate_password_hash(new_password)
        conn.execute(
            "UPDATE staff_user SET password_hash = %s WHERE staff_id = %s",
            (pw_hash, target_staff_id),
        )
        log_audit(
            conn,
            staff_id=actor_staff_id,
            module_code="ADMIN",
            action_type="STAFF_PASSWORD_RESET",
            entity_type="STAFF_USER",
            entity_id=target_staff_id,
            old_value="password_hash=***",
            new_value="password_hash=***",
            remarks=f"Password reset for {existing['full_name']}",
        )

    return (
        True,
        "OK-ADMIN",
        f"[OK-ADMIN] Password reset for {target_staff_id}.",
        {"staff_id": target_staff_id},
    )


def toggle_staff_status(
    conn: psycopg.Connection,
    *,
    actor_staff_id: str,
    target_staff_id: str,
) -> tuple[bool, str, str, dict | None]:
    """Deactivate or reactivate a Staff User account; block deactivating last active Admin."""
    with conn.transaction():
        existing = conn.execute(
            "SELECT staff_id, full_name, role, account_status FROM staff_user WHERE staff_id = %s FOR UPDATE",
            (target_staff_id,),
        ).fetchone()
        if existing is None:
            return False, "ERR-ADMIN", f"[ERR-ADMIN] Staff user {target_staff_id} not found.", None

        old_status = existing["account_status"]
        new_status = "Inactive" if old_status == "Active" else "Active"
        action_type = "STAFF_DEACTIVATE" if new_status == "Inactive" else "STAFF_REACTIVATE"

        if (
            new_status == "Inactive"
            and existing["role"] == "Admin"
            and not _other_active_admins_exist(conn, target_staff_id)
        ):
            return (
                False,
                "ERR-ADMIN",
                "[ERR-ADMIN] Cannot deactivate the last active Admin account.",
                None,
            )

        conn.execute(
            "UPDATE staff_user SET account_status = %s WHERE staff_id = %s",
            (new_status, target_staff_id),
        )
        log_audit(
            conn,
            staff_id=actor_staff_id,
            module_code="ADMIN",
            action_type=action_type,
            entity_type="STAFF_USER",
            entity_id=target_staff_id,
            old_value=f"Account_Status={old_status}",
            new_value=f"Account_Status={new_status}",
            remarks=f"{'Deactivated' if new_status == 'Inactive' else 'Reactivated'} {existing['full_name']}",
        )

    return (
        True,
        "OK-ADMIN",
        f"[OK-ADMIN] Account {target_staff_id} is now {new_status}.",
        {"staff_id": target_staff_id, "account_status": new_status},
    )


def list_audit_log(
    conn: psycopg.Connection,
    *,
    module_code: str = "",
    action_type: str = "",
    staff_id: str = "",
) -> list[dict]:
    """Fetch NFR-2 audit_log entries with optional module, action, and staff filters."""
    clauses = []
    params: list[str] = []

    if module_code.strip():
        clauses.append("UPPER(a.module_code) = %s")
        params.append(module_code.strip().upper())
    if action_type.strip():
        clauses.append("UPPER(a.action_type) = %s")
        params.append(action_type.strip().upper())
    if staff_id.strip():
        clauses.append("UPPER(a.staff_id) = %s")
        params.append(staff_id.strip().upper())

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return conn.execute(
        f"""
        SELECT
            a.audit_id,
            a.staff_id,
            s.full_name,
            a.module_code,
            a.action_type,
            a.entity_type,
            a.entity_id,
            a.old_value,
            a.new_value,
            a.remarks,
            a.created_at
        FROM audit_log a
        LEFT JOIN staff_user s ON s.staff_id = a.staff_id
        {where_sql}
        ORDER BY a.audit_id DESC
        LIMIT 200
        """,
        tuple(params),
    ).fetchall()


def reset_demo_database(
    conn: psycopg.Connection,
    *,
    actor_staff_id: str,
    schema: str = "public",
) -> tuple[bool, str, str, dict]:
    """Truncate all 16 tables in the active schema and restore deterministic seed data."""
    seed_sql = SEED_SQL_PATH.read_text(encoding="utf-8")
    seed_ids = {row[0] for row in SEED_STAFF_USERS}
    audit_actor = actor_staff_id if actor_staff_id in seed_ids else "STF-000"

    with conn.transaction():
        conn.execute(
            """
            TRUNCATE TABLE
                audit_log,
                staff_user,
                invoice_warranty,
                workorder_used_part,
                work_order,
                vehicle,
                customer,
                technician,
                service_bay,
                package_part_bom,
                service_package,
                battery_inventory,
                po_line_item,
                purchase_order,
                spare_part,
                vendor
            RESTART IDENTITY CASCADE
            """
        )
        conn.execute(seed_sql)
        for staff_id, full_name, email, raw_pw, role, tech_id in SEED_STAFF_USERS:
            pw_hash = generate_password_hash(raw_pw)
            conn.execute(
                """
                INSERT INTO staff_user (
                    staff_id, full_name, email, password_hash, role, technician_id, account_status
                ) VALUES (%s, %s, %s, %s, %s, %s, 'Active')
                """,
                (staff_id, full_name, email, pw_hash, role, tech_id),
            )
        log_audit(
            conn,
            staff_id=audit_actor,
            module_code="ADMIN",
            action_type="ADMIN_RESET_DB",
            entity_type="DATABASE",
            entity_id=schema,
            old_value=None,
            new_value=f"Schema={schema} restored to deterministic seed",
            remarks="Admin triggered Reset Demo DB",
        )

    return (
        True,
        "OK-ADMIN",
        f"[OK-ADMIN] Deterministic demo seed data restored in schema '{schema}'.",
        {"schema": schema},
    )


def get_dashboard_telemetry(conn: psycopg.Connection) -> dict:
    """Query live PostgreSQL aggregates across M1-M6 for the Executive Workshop Dashboard."""
    wo_counts = conn.execute(
        """
        SELECT
            COUNT(*) FILTER (WHERE work_status NOT IN ('Ready', 'Cancelled')) AS active_wo_count,
            COUNT(*) FILTER (WHERE work_status = 'Booked') AS booked_count,
            COUNT(*) FILTER (WHERE work_status = 'Diagnostic') AS diagnostic_count,
            COUNT(*) FILTER (WHERE work_status = 'Waiting for Parts') AS waiting_parts_count,
            COUNT(*) FILTER (WHERE work_status = 'Repairing') AS repairing_count,
            COUNT(*) FILTER (WHERE work_status = 'QC Testing') AS qc_testing_count
        FROM work_order
        """
    ).fetchone()

    low_stock_rows = conn.execute(
        """
        SELECT part_id
        FROM spare_part
        WHERE health_status NOT IN ('Discontinued', 'Quarantined')
          AND (stock_qty <= reorder_level OR health_status = 'Low_Stock')
        ORDER BY part_id
        """
    ).fetchall()
    low_ids = [r["part_id"] for r in low_stock_rows]

    grade_a_row = conn.execute(
        """
        SELECT
            COUNT(*) AS cnt,
            MIN(soh_pct) AS min_soh,
            MAX(soh_pct) AS max_soh
        FROM battery_inventory
        WHERE grade_status = 'Grade A' AND pack_status = 'In_Stock'
        """
    ).fetchone()

    inv_row = conn.execute(
        """
        SELECT
            COALESCE(
                SUM(warranty_deduction_amt)
                FILTER (WHERE warranty_claim_status = 'Warranty_Approved' AND payment_status <> 'Voided'),
                0
            ) AS total_subsidy,
            COUNT(*) FILTER (WHERE payment_status IN ('Unpaid', 'Partially_Paid')) AS unpaid_invoices,
            COALESCE(
                SUM(grand_total - amount_paid)
                FILTER (WHERE payment_status IN ('Unpaid', 'Partially_Paid')),
                0
            ) AS unpaid_total,
            COUNT(*) FILTER (WHERE payment_status = 'Settled') AS settled_invoices,
            COALESCE(
                SUM(grand_total) FILTER (WHERE payment_status = 'Settled'),
                0
            ) AS settled_total
        FROM invoice_warranty
        """
    ).fetchone()

    bays = conn.execute(
        """
        SELECT
            sb.bay_id,
            sb.bay_name,
            sb.bay_type,
            sb.min_cert_required,
            sb.max_voltage_rating_v,
            sb.bay_status,
            aw.workorder_id AS active_workorder_id,
            aw.work_status AS active_work_status,
            aw.plate_no AS active_plate_no
        FROM service_bay sb
        LEFT JOIN LATERAL (
            SELECT w.workorder_id, w.work_status, v.plate_no
            FROM work_order w
            JOIN vehicle v ON v.vehicle_id = w.vehicle_id
            WHERE w.bay_id = sb.bay_id
              AND w.work_status NOT IN ('Ready', 'Cancelled')
            ORDER BY
                CASE WHEN w.work_status IN ('Repairing', 'Diagnostic', 'QC Testing') THEN 0 ELSE 1 END,
                w.start_datetime ASC
            LIMIT 1
        ) aw ON TRUE
        ORDER BY sb.bay_id
        """
    ).fetchall()

    work_orders = conn.execute(
        """
        SELECT
            w.workorder_id,
            w.work_status,
            w.start_datetime,
            w.est_completion_datetime,
            v.plate_no,
            v.vehicle_make,
            v.vehicle_model,
            c.owner_name,
            sp.servicepkg_id,
            sp.package_name,
            sp.required_cert_level,
            sb.bay_id,
            sb.bay_name,
            t.tech_name
        FROM work_order w
        JOIN vehicle v ON v.vehicle_id = w.vehicle_id
        JOIN customer c ON c.customer_id = v.customer_id
        JOIN service_package sp ON sp.servicepkg_id = w.servicepkg_id
        JOIN service_bay sb ON sb.bay_id = w.bay_id
        JOIN technician t ON t.technician_id = w.technician_id
        WHERE w.work_status NOT IN ('Ready', 'Cancelled')
        ORDER BY w.start_datetime ASC
        """
    ).fetchall()

    stage_breakdown = [
        {"stage": "Booked", "count": wo_counts["booked_count"]},
        {"stage": "Diagnostic", "count": wo_counts["diagnostic_count"]},
        {"stage": "Waiting for Parts", "count": wo_counts["waiting_parts_count"]},
        {"stage": "Repairing", "count": wo_counts["repairing_count"]},
        {"stage": "QC Testing", "count": wo_counts["qc_testing_count"]},
    ]

    stats = {
        "active_wo_count": wo_counts["active_wo_count"],
        "booked_count": wo_counts["booked_count"],
        "diagnostic_count": wo_counts["diagnostic_count"],
        "waiting_parts_count": wo_counts["waiting_parts_count"],
        "repairing_count": wo_counts["repairing_count"],
        "qc_testing_count": wo_counts["qc_testing_count"],
        "stage_breakdown": stage_breakdown,
        "low_stock_count": len(low_ids),
        "low_stock_ids": low_ids,
        "low_stock_names": ", ".join(low_ids) if low_ids else "All SKUs above ROP",
        "grade_a_in_stock": grade_a_row["cnt"],
        "grade_a_min_soh": grade_a_row["min_soh"],
        "grade_a_max_soh": grade_a_row["max_soh"],
        "total_subsidy": inv_row["total_subsidy"],
        "unpaid_invoices": inv_row["unpaid_invoices"],
        "unpaid_total": inv_row["unpaid_total"],
        "settled_invoices": inv_row["settled_invoices"],
        "settled_total": inv_row["settled_total"],
    }
    return {
        "stats": stats,
        "bays": bays,
        "work_orders": work_orders,
    }
