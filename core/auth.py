"""Session authentication, 5-role RBAC decorators, and role-scoped sidebar navigation."""

from __future__ import annotations

from functools import wraps
from typing import Callable

from flask import abort, current_app, flash, g, redirect, render_template, session, url_for
from werkzeug.security import check_password_hash

from core.database import db_connection

ALL_ROLES = (
    "Admin",
    "Procurement_Officer",
    "Workshop_Manager",
    "Technician",
    "Billing_Officer",
)

# Role-scoped sidebar navigation matching Hallmark Coral 4-group layout + Admin
NAV_GROUPS = [
    {
        "label": "Overview",
        "items": [
            {
                "label": "Executive dashboard",
                "href": "/dashboard",
                "endpoint": "admin.dashboard",
                "icon": "grid",
                "roles": ALL_ROLES,
            },
        ],
    },
    {
        "label": "Procurement & inventory",
        "items": [
            {
                "label": "Purchase orders & vendors",
                "href": "/m1/procurement",
                "endpoint": "m1.procurement",
                "icon": "truck",
                "roles": ("Admin", "Procurement_Officer"),
            },
            {
                "label": "Shipment QA inspection",
                "href": "/m1/qa",
                "endpoint": "m1.qa",
                "icon": "check",
                "roles": ("Admin", "Procurement_Officer"),
            },
            {
                "label": "Battery & parts catalog",
                "href": "/m2/inventory",
                "endpoint": "m2.inventory",
                "icon": "battery",
                "roles": ("Admin", "Procurement_Officer", "Workshop_Manager", "Technician", "Billing_Officer"),
            },
            {
                "label": "SoH & reorder engine",
                "href": "/m2/soh-rop",
                "endpoint": "m2.soh_rop",
                "icon": "gauge",
                "roles": ("Admin", "Procurement_Officer"),
            },
        ],
    },
    {
        "label": "Workshop operations",
        "items": [
            {
                "label": "Service packages & BOM",
                "href": "/m3/packages",
                "endpoint": "m3.packages",
                "icon": "box",
                "roles": ("Admin", "Workshop_Manager", "Technician"),
            },
            {
                "label": "Bay schedule timeline",
                "href": "/m4/schedule",
                "endpoint": "m4.schedule",
                "icon": "calendar",
                "roles": ("Admin", "Workshop_Manager", "Technician", "Billing_Officer"),
            },
            {
                "label": "Work orders & scheduling",
                "href": "/m4/workorders",
                "endpoint": "m4.workorders",
                "icon": "wrench",
                "roles": ("Admin", "Workshop_Manager", "Technician", "Billing_Officer"),
            },
        ],
    },
    {
        "label": "Fleet & billing",
        "items": [
            {
                "label": "Customers & EV directory",
                "href": "/m5/fleet",
                "endpoint": "m5.fleet",
                "icon": "car",
                "roles": ("Admin", "Workshop_Manager", "Billing_Officer"),
            },
            {
                "label": "Invoices & OEM claims",
                "href": "/m6/billing",
                "endpoint": "m6.billing",
                "icon": "receipt",
                "roles": ("Admin", "Billing_Officer"),
            },
            {
                "label": "Warranty calculator",
                "href": "/m6/warranty",
                "endpoint": "m6.warranty",
                "icon": "sliders",
                "roles": ("Admin", "Billing_Officer"),
            },
        ],
    },
    {
        "label": "Administration",
        "items": [
            {
                "label": "Staff & access",
                "href": "/admin/staff",
                "endpoint": "admin.staff_list",
                "icon": "users",
                "roles": ("Admin",),
            },
            {
                "label": "Audit log",
                "href": "/admin/audit-log",
                "endpoint": "admin.audit_log",
                "icon": "shield",
                "roles": ("Admin",),
            },
        ],
    },
]


def get_sidebar_nav(role: str | None) -> list[dict]:
    """Return sidebar navigation groups filtered to routes authorized for `role`."""
    if not role:
        return []
    filtered_groups = []
    for group in NAV_GROUPS:
        items = [item for item in group["items"] if role in item["roles"]]
        if items:
            filtered_groups.append({"label": group["label"], "items": items})
    return filtered_groups


def authenticate_staff(email: str, password: str) -> tuple[bool, str, str, dict | None]:
    """Verify staff email + salted password hash and Active account status."""
    clean_email = (email or "").strip().lower()
    if not clean_email or not password:
        return False, "ERR-AUTH", "[ERR-AUTH] Staff email and password are required.", None

    with db_connection(current_app.config) as conn:
        row = conn.execute(
            """
            SELECT staff_id, full_name, email, password_hash, role, technician_id, account_status
            FROM staff_user
            WHERE LOWER(email) = %s
            """,
            (clean_email,),
        ).fetchone()

    if row is None or not check_password_hash(row["password_hash"], password):
        return False, "ERR-AUTH", "[ERR-AUTH] Invalid staff email or password.", None

    if row["account_status"] != "Active":
        return False, "ERR-AUTH", "[ERR-AUTH] Staff account is Inactive. Contact an Administrator.", None

    staff_payload = {
        "staff_id": row["staff_id"],
        "full_name": row["full_name"],
        "email": row["email"],
        "role": row["role"],
        "technician_id": row["technician_id"],
        "account_status": row["account_status"],
    }
    return True, "OK-AUTH", f"[OK-AUTH] Welcome back, {row['full_name']}.", staff_payload


def current_staff() -> dict | None:
    """Return the currently signed-in staff_user dict from g/session, or None."""
    if hasattr(g, "_current_staff"):
        return g._current_staff

    staff_id = session.get("staff_id")
    if not staff_id:
        g._current_staff = None
        return None

    with db_connection(current_app.config) as conn:
        row = conn.execute(
            """
            SELECT staff_id, full_name, email, role, technician_id, account_status
            FROM staff_user
            WHERE staff_id = %s
            """,
            (staff_id,),
        ).fetchone()

    if row is None or row["account_status"] != "Active":
        session.clear()
        g._current_staff = None
        return None

    g._current_staff = dict(row)
    return g._current_staff


def login_required(view: Callable) -> Callable:
    """Require an authenticated Active staff session; redirect to /login otherwise."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        staff = current_staff()
        if staff is None:
            flash("[ERR-AUTH] Please sign in to access the workshop portal.", "error")
            return redirect(url_for("admin.login"))
        return view(*args, **kwargs)

    return wrapped


def require_role(*allowed_roles: str) -> Callable:
    """Require an authenticated staff session whose role is in allowed_roles (else 403)."""

    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def wrapped(*args, **kwargs):
            staff = current_staff()
            if staff is None:
                flash("[ERR-AUTH] Please sign in to access the workshop portal.", "error")
                return redirect(url_for("admin.login"))
            if staff["role"] not in allowed_roles:
                return render_template("shared/403.html", required_roles=allowed_roles), 403
            return view(*args, **kwargs)

        return wrapped

    return decorator
