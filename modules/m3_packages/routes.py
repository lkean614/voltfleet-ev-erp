"""Module 3 Flask routes: Standardized Service Package & BOM Catalog (Processes 3.1–3.4)."""

from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from core.auth import current_staff, require_role
from modules.m3_packages.service import (
    VALID_CATEGORIES,
    VALID_CERT_LEVELS,
    VALID_HAZARD_CLASSES,
    VALID_PACKAGE_STATUSES,
    archive_service_package,
    create_service_package,
    get_service_package,
    list_spare_parts_for_bom,
    search_service_packages,
    update_service_package,
)

m3_bp = Blueprint("m3", __name__)

READ_ROLES = ("Admin", "Workshop_Manager", "Technician")
WRITE_ROLES = ("Admin", "Workshop_Manager")


def _parse_bom_form() -> list[dict]:
    """Extract BOM rows from POST form arrays (bom_part_id, bom_required_qty, bom_is_mandatory)."""
    part_ids = request.form.getlist("bom_part_id")
    qtys = request.form.getlist("bom_required_qty")
    mandatories = request.form.getlist("bom_is_mandatory")
    items: list[dict] = []
    for idx, pid in enumerate(part_ids):
        clean_pid = (pid or "").strip()
        qty_val = qtys[idx] if idx < len(qtys) else ""
        if not clean_pid:
            continue
        mandatory_val = mandatories[idx] if idx < len(mandatories) else "1"
        is_mandatory = str(mandatory_val).strip().lower() in ("1", "true", "yes", "on")
        items.append(
            {
                "part_id": clean_pid,
                "required_qty": qty_val,
                "is_mandatory": is_mandatory,
            }
        )
    return items


@m3_bp.get("/m3/packages", endpoint="packages")
@require_role(*READ_ROLES)
def packages():
    """Process 3.2: Browse & filter Service Packages with live BOM stock readiness."""
    category = request.args.get("category", "All")
    hazard_class = request.args.get("hazard_class", "All")
    required_cert_level = request.args.get("required_cert_level", "All")
    package_status = request.args.get("package_status", "All")
    max_labor_hours = request.args.get("max_labor_hours", "")
    query = request.args.get("q", "")
    selected_id = request.args.get("selected", "")

    has_filters = any(
        k in request.args
        for k in (
            "category",
            "hazard_class",
            "required_cert_level",
            "package_status",
            "max_labor_hours",
            "q",
        )
    )

    ok, _code, message, payload = search_service_packages(
        category=category,
        hazard_class=hazard_class,
        required_cert_level=required_cert_level,
        package_status=package_status,
        max_labor_hours=max_labor_hours,
        query=query,
    )

    if not ok:
        flash(message, "error")
        _, _, _, fallback = search_service_packages()
        pkg_list = fallback["packages"] if fallback else []
    else:
        pkg_list = payload["packages"]
        if has_filters:
            flash(message, "ok")

    selected_pkg = next((p for p in pkg_list if p["servicepkg_id"] == selected_id), None)
    if selected_pkg is None and pkg_list:
        selected_pkg = pkg_list[0]

    staff = current_staff()
    can_write = staff is not None and staff["role"] in WRITE_ROLES

    return render_template(
        "m3_packages/10_m3_service_package_catalog.html",
        packages=pkg_list,
        selected_pkg=selected_pkg,
        can_write=can_write,
        categories=VALID_CATEGORIES,
        hazard_classes=VALID_HAZARD_CLASSES,
        cert_levels=VALID_CERT_LEVELS,
        package_statuses=VALID_PACKAGE_STATUSES,
        filters={
            "category": category,
            "hazard_class": hazard_class,
            "required_cert_level": str(required_cert_level),
            "package_status": package_status,
            "max_labor_hours": max_labor_hours,
            "q": query,
        },
    )


@m3_bp.get("/m3/packages/new")
@require_role(*WRITE_ROLES)
def new_package_form():
    """Render Create Service Package & BOM form."""
    return render_template(
        "m3_packages/11_m3_create_edit_package_bom.html",
        mode="create",
        pkg=None,
        bom_items=[],
        spare_parts=list_spare_parts_for_bom(),
        categories=VALID_CATEGORIES,
        hazard_classes=VALID_HAZARD_CLASSES,
        cert_levels=VALID_CERT_LEVELS,
        package_statuses=VALID_PACKAGE_STATUSES,
    )


@m3_bp.post("/m3/packages/new")
@require_role(*WRITE_ROLES)
def create_package():
    """Process 3.1: Create SERVICE_PACKAGE + PACKAGE_PART_BOM rows."""
    staff = current_staff()
    bom_items = _parse_bom_form()

    ok, _code, message, payload = create_service_package(
        package_name=request.form.get("package_name", ""),
        category=request.form.get("category", ""),
        hazard_class=request.form.get("hazard_class", ""),
        required_cert_level=request.form.get("required_cert_level", ""),
        estimated_labor_hours=request.form.get("estimated_labor_hours", ""),
        labor_rate_per_hour=request.form.get("labor_rate_per_hour", ""),
        package_description=request.form.get("package_description", ""),
        bom_items=bom_items,
        staff_id=staff["staff_id"] if staff else "STF-000",
    )

    if not ok:
        flash(message, "error")
        return render_template(
            "m3_packages/11_m3_create_edit_package_bom.html",
            mode="create",
            pkg={
                "package_name": request.form.get("package_name", ""),
                "category": request.form.get("category", ""),
                "hazard_class": request.form.get("hazard_class", ""),
                "required_cert_level": request.form.get("required_cert_level", ""),
                "estimated_labor_hours": request.form.get("estimated_labor_hours", ""),
                "labor_rate_per_hour": request.form.get("labor_rate_per_hour", ""),
                "package_description": request.form.get("package_description", ""),
                "package_status": "Active",
            },
            bom_items=bom_items,
            spare_parts=list_spare_parts_for_bom(),
            categories=VALID_CATEGORIES,
            hazard_classes=VALID_HAZARD_CLASSES,
            cert_levels=VALID_CERT_LEVELS,
            package_statuses=VALID_PACKAGE_STATUSES,
        )

    flash(message, "ok")
    return redirect(url_for("m3.packages", selected=payload["servicepkg_id"]))


@m3_bp.get("/m3/packages/<servicepkg_id>/edit")
@require_role(*WRITE_ROLES)
def edit_package_form(servicepkg_id: str):
    """Render Edit Service Package & BOM form."""
    pkg = get_service_package(servicepkg_id)
    if pkg is None:
        abort(404)

    return render_template(
        "m3_packages/11_m3_create_edit_package_bom.html",
        mode="edit",
        pkg=pkg,
        bom_items=pkg["bom_items"],
        spare_parts=list_spare_parts_for_bom(),
        categories=VALID_CATEGORIES,
        hazard_classes=VALID_HAZARD_CLASSES,
        cert_levels=VALID_CERT_LEVELS,
        package_statuses=VALID_PACKAGE_STATUSES,
    )


@m3_bp.post("/m3/packages/<servicepkg_id>/edit")
@require_role(*WRITE_ROLES)
def edit_package(servicepkg_id: str):
    """Process 3.3: Update package pricing, cert level, and BOM rows."""
    pkg = get_service_package(servicepkg_id)
    if pkg is None:
        abort(404)

    staff = current_staff()
    bom_items = _parse_bom_form()

    ok, _code, message, _payload = update_service_package(
        servicepkg_id=servicepkg_id,
        package_name=request.form.get("package_name", pkg["package_name"]),
        category=request.form.get("category", pkg["category"]),
        hazard_class=request.form.get("hazard_class", pkg["hazard_class"]),
        required_cert_level=request.form.get("required_cert_level", pkg["required_cert_level"]),
        estimated_labor_hours=request.form.get("estimated_labor_hours", pkg["estimated_labor_hours"]),
        labor_rate_per_hour=request.form.get("labor_rate_per_hour", pkg["labor_rate_per_hour"]),
        package_description=request.form.get("package_description", pkg["package_description"]),
        package_status=request.form.get("package_status", pkg["package_status"]),
        bom_items=bom_items,
        staff_id=staff["staff_id"] if staff else "STF-000",
    )

    if not ok:
        flash(message, "error")
        return render_template(
            "m3_packages/11_m3_create_edit_package_bom.html",
            mode="edit",
            pkg={
                "servicepkg_id": servicepkg_id,
                "package_name": request.form.get("package_name", pkg["package_name"]),
                "category": request.form.get("category", pkg["category"]),
                "hazard_class": request.form.get("hazard_class", pkg["hazard_class"]),
                "required_cert_level": request.form.get("required_cert_level", pkg["required_cert_level"]),
                "estimated_labor_hours": request.form.get("estimated_labor_hours", pkg["estimated_labor_hours"]),
                "labor_rate_per_hour": request.form.get("labor_rate_per_hour", pkg["labor_rate_per_hour"]),
                "base_price": pkg["base_price"],
                "package_description": request.form.get("package_description", pkg["package_description"]),
                "package_status": request.form.get("package_status", pkg["package_status"]),
                "active_workorders": pkg.get("active_workorders", []),
            },
            bom_items=bom_items,
            spare_parts=list_spare_parts_for_bom(),
            categories=VALID_CATEGORIES,
            hazard_classes=VALID_HAZARD_CLASSES,
            cert_levels=VALID_CERT_LEVELS,
            package_statuses=VALID_PACKAGE_STATUSES,
        )

    flash(message, "ok")
    return redirect(url_for("m3.packages", selected=servicepkg_id))


@m3_bp.get("/m3/packages/readiness")
@m3_bp.get("/m3/packages/<servicepkg_id>/readiness")
@require_role(*READ_ROLES)
def bom_readiness(servicepkg_id: str | None = None):
    """Display live warehouse BOM stock readiness matrix for a package or all packages."""
    _, _, _, payload = search_service_packages()
    all_packages = payload["packages"] if payload else []
    bom_rows = payload["bom_rows"] if payload else []

    selected_pkg = None
    if servicepkg_id:
        selected_pkg = get_service_package(servicepkg_id)
        if selected_pkg is None:
            abort(404)
        bom_rows = [r for r in bom_rows if r["servicepkg_id"] == servicepkg_id]
    elif all_packages:
        selected_pkg = all_packages[0]

    return render_template(
        "m3_packages/12_m3_package_bom_availability.html",
        selected_pkg=selected_pkg,
        packages=all_packages,
        bom_rows=bom_rows,
        filtered_pkg_id=servicepkg_id,
    )


@m3_bp.post("/m3/packages/<servicepkg_id>/archive")
@require_role(*WRITE_ROLES)
def archive_package(servicepkg_id: str):
    """Process 3.4: Archive a service package if zero active Work Orders reference it."""
    staff = current_staff()
    ok, _code, message, _payload = archive_service_package(
        servicepkg_id=servicepkg_id,
        staff_id=staff["staff_id"] if staff else "STF-000",
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m3.packages", selected=servicepkg_id))
