"""Shared Public Portal, Staff Login/Logout, Executive Dashboard, and Admin Audit Log routes."""

from __future__ import annotations

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for

from core.auth import authenticate_staff, current_staff, login_required, require_role
from core.database import db_connection
from modules.admin.service import (
    create_staff_user,
    get_dashboard_telemetry,
    list_audit_log,
    list_staff_and_technicians,
    reset_demo_database,
    reset_staff_password,
    toggle_staff_status,
    update_staff_user,
)

admin_bp = Blueprint("admin", __name__)


@admin_bp.get("/")
def portal():
    """Unauthenticated Public Operations Portal (zero private Customer/Invoice/live inventory data)."""
    return render_template("shared/03_operations_portal.html")


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    """Staff Login Portal backed by salted password hashes in staff_user."""
    if request.method == "GET":
        if current_staff() is not None:
            return redirect(url_for("admin.dashboard"))
        return render_template("shared/01_staff_login.html")

    email = request.form.get("email", "")
    password = request.form.get("password", "")
    ok, _code, message, staff = authenticate_staff(email, password)
    if not ok or staff is None:
        flash(message, "error")
        return render_template("shared/01_staff_login.html", email=email), 401

    session.clear()
    session["staff_id"] = staff["staff_id"]
    session["role"] = staff["role"]
    flash(message, "ok")
    return redirect(url_for("admin.dashboard"))


@admin_bp.post("/logout")
def logout():
    """Clear the staff session and redirect to /login."""
    session.clear()
    flash("[OK-AUTH] You have been signed out.", "ok")
    return redirect(url_for("admin.login"))


@admin_bp.get("/dashboard")
@login_required
def dashboard():
    """Authenticated Executive Workshop Dashboard."""
    with db_connection(current_app.config) as conn:
        telemetry = get_dashboard_telemetry(conn)
    return render_template("shared/02_executive_dashboard.html", **telemetry)


@admin_bp.get("/admin/audit-log")
@require_role("Admin")
def audit_log():
    """Admin-only view of NFR-2 audit_log entries."""
    module_code = request.args.get("module_code", "")
    action_type = request.args.get("action_type", "")
    staff_id = request.args.get("staff_id", "")
    with db_connection(current_app.config) as conn:
        entries = list_audit_log(
            conn,
            module_code=module_code,
            action_type=action_type,
            staff_id=staff_id,
        )
    return render_template(
        "shared/audit_log.html",
        entries=entries,
        filters={"module_code": module_code, "action_type": action_type, "staff_id": staff_id},
    )


@admin_bp.get("/admin/staff")
@require_role("Admin")
def staff_list():
    """Admin-only Staff User Management screen."""
    with db_connection(current_app.config) as conn:
        data = list_staff_and_technicians(conn)
    return render_template(
        "shared/staff_management.html",
        allow_demo_reset=bool(current_app.config.get("ALLOW_DEMO_RESET")),
        **data,
    )


@admin_bp.post("/admin/staff")
@require_role("Admin")
def staff_create():
    """Create a new Staff User account."""
    actor = current_staff()
    with db_connection(current_app.config) as conn:
        ok, _code, message, _payload = create_staff_user(
            conn,
            actor_staff_id=actor["staff_id"],
            full_name=request.form.get("full_name", ""),
            email=request.form.get("email", ""),
            password=request.form.get("password", ""),
            role=request.form.get("role", ""),
            technician_id=request.form.get("technician_id", ""),
        )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("admin.staff_list"))


@admin_bp.post("/admin/staff/<staff_id>/update")
@require_role("Admin")
def staff_update(staff_id: str):
    """Update a Staff User's role and/or linked Technician_ID."""
    actor = current_staff()
    with db_connection(current_app.config) as conn:
        ok, _code, message, _payload = update_staff_user(
            conn,
            actor_staff_id=actor["staff_id"],
            target_staff_id=staff_id,
            role=request.form.get("role", ""),
            technician_id=request.form.get("technician_id", ""),
        )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("admin.staff_list"))


@admin_bp.post("/admin/staff/<staff_id>/reset-password")
@require_role("Admin")
def staff_reset_password(staff_id: str):
    """Reset a Staff User's password."""
    actor = current_staff()
    with db_connection(current_app.config) as conn:
        ok, _code, message, _payload = reset_staff_password(
            conn,
            actor_staff_id=actor["staff_id"],
            target_staff_id=staff_id,
            new_password=request.form.get("new_password", ""),
        )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("admin.staff_list"))


@admin_bp.post("/admin/staff/<staff_id>/toggle-status")
@require_role("Admin")
def staff_toggle_status(staff_id: str):
    """Deactivate or reactivate a Staff User account."""
    actor = current_staff()
    with db_connection(current_app.config) as conn:
        ok, _code, message, _payload = toggle_staff_status(
            conn,
            actor_staff_id=actor["staff_id"],
            target_staff_id=staff_id,
        )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("admin.staff_list"))


@admin_bp.post("/admin/reset-db")
@require_role("Admin")
def reset_db():
    """Restore deterministic seed data in the active schema."""
    if not current_app.config.get("ALLOW_DEMO_RESET"):
        abort(403, description="Demo DB reset is disabled.")
    actor = current_staff()
    active_schema = current_app.config.get("DB_SCHEMA") or "public"
    with db_connection(current_app.config) as conn:
        ok, _code, message, _payload = reset_demo_database(
            conn,
            actor_staff_id=actor["staff_id"],
            schema=active_schema,
        )
    if ok:
        session["staff_id"] = "STF-000"
    flash(message, "ok" if ok else "error")
    return redirect(url_for("admin.staff_list"))
