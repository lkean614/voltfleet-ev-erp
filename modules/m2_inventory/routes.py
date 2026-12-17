"""Module 2 Flask routes: Battery & Parts Catalog, Intake, Stock-take & HazMat Scrap Control."""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from core.auth import current_staff, require_role
from modules.m2_inventory.service import (
    VALID_CATEGORIES,
    VALID_GRADES,
    VALID_HEALTH_STATUSES,
    VALID_PACK_STATUSES,
    browse_inventory,
    discontinue_spare_part,
    evaluate_battery_soh_bench_test,
    get_rop_overview,
    list_pos_for_intake,
    list_vendors_for_parts,
    register_battery_pack,
    register_spare_part,
    run_warehouse_rop_scan,
    scrap_battery_pack,
    update_battery_bin_or_reading,
    update_spare_part_stocktake,
)

m2_bp = Blueprint("m2", __name__)

READ_ROLES = ("Admin", "Procurement_Officer", "Workshop_Manager", "Technician", "Billing_Officer")
WRITE_ROLES = ("Admin", "Procurement_Officer")


@m2_bp.get("/m2/inventory", endpoint="inventory")
@m2_bp.get("/m2/catalog", endpoint="catalog")
@require_role(*READ_ROLES)
def catalog():
    """Process 2.2: Browse & filter live SPARE_PART and BATTERY_INVENTORY catalog."""
    if "tab" not in request.args and request.args.get("health_status", "All") != "All":
        tab = "parts"
    else:
        tab = request.args.get("tab", "batteries")
    category = request.args.get("category", "All")
    bin_location = request.args.get("bin_location", "")
    query = request.args.get("q", "")

    if tab == "parts":
        grade_status = "All"
        pack_status = "All"
        min_soh = ""
        max_soh = ""
        health_status = request.args.get("health_status", "All")
        tab_filter_keys = ("category", "health_status", "bin_location", "q")
    else:
        grade_status = request.args.get("grade_status", "All")
        pack_status = request.args.get("pack_status", "All")
        min_soh = request.args.get("min_soh", "")
        max_soh = request.args.get("max_soh", "")
        health_status = "All"
        tab_filter_keys = ("category", "grade_status", "pack_status", "bin_location", "min_soh", "max_soh", "q")

    has_filters = any(k in request.args for k in tab_filter_keys)

    ok, _code, message, payload = browse_inventory(
        category=category,
        grade_status=grade_status,
        pack_status=pack_status,
        health_status=health_status,
        bin_location=bin_location,
        min_soh=min_soh,
        max_soh=max_soh,
        query=query,
    )

    if not ok:
        flash(message, "error")
        _, _, _, fallback = browse_inventory()
        batteries = fallback["batteries"] if fallback else []
        parts = fallback["parts"] if fallback else []
        low_stock_parts = fallback["low_stock_parts"] if fallback else []
    else:
        batteries = payload["batteries"]
        parts = payload["parts"]
        low_stock_parts = payload["low_stock_parts"]
        if has_filters:
            flash(message, "ok")

    staff = current_staff()
    can_write = staff is not None and staff["role"] in WRITE_ROLES

    return render_template(
        "m2_inventory/07_m2_battery_parts_catalog.html",
        batteries=batteries,
        parts=parts,
        low_stock_parts=low_stock_parts,
        can_write=can_write,
        categories=VALID_CATEGORIES,
        grades=VALID_GRADES,
        pack_statuses=VALID_PACK_STATUSES,
        health_statuses=VALID_HEALTH_STATUSES,
        filters={
            "category": category,
            "grade_status": grade_status,
            "pack_status": pack_status,
            "health_status": health_status,
            "bin_location": bin_location,
            "min_soh": min_soh,
            "max_soh": max_soh,
            "q": query,
            "tab": tab,
        },
    )


@m2_bp.get("/m2/intake")
@require_role(*WRITE_ROLES)
def intake():
    """Render Battery Intake, Spare Part SKU Registration, Stock-Take & HazMat Scrap Control."""
    _, _, _, payload = browse_inventory()
    batteries = payload["batteries"] if payload else []
    parts = payload["parts"] if payload else []
    selected_serial = request.args.get("serial", "")
    selected_part = request.args.get("part_id", "")

    return render_template(
        "m2_inventory/08_m2_register_battery_scrap_modal.html",
        batteries=batteries,
        parts=parts,
        vendors=list_vendors_for_parts(),
        purchase_orders=list_pos_for_intake(),
        categories=VALID_CATEGORIES,
        selected_serial=selected_serial,
        selected_part=selected_part,
    )


@m2_bp.post("/m2/parts")
@require_role(*WRITE_ROLES)
def create_part():
    ok, _code, message, _payload = register_spare_part(
        preferred_vendor_id=request.form.get("preferred_vendor_id", ""),
        part_sku=request.form.get("part_sku", ""),
        part_name=request.form.get("part_name", ""),
        category=request.form.get("category", ""),
        nominal_voltage_v=request.form.get("nominal_voltage_v", ""),
        unit_cost=request.form.get("unit_cost", ""),
        daily_burn_rate=request.form.get("daily_burn_rate", "0.50"),
        safety_stock=request.form.get("safety_stock", "0"),
        reorder_qty=request.form.get("reorder_qty", "1"),
        stock_qty=request.form.get("stock_qty", "0"),
        bin_location=request.form.get("bin_location", ""),
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m2.inventory" if ok else "m2.intake", tab="parts"))


@m2_bp.post("/m2/batteries")
@require_role(*WRITE_ROLES)
def create_battery():
    staff = current_staff()
    ok, _code, message, _payload = register_battery_pack(
        battery_serial_no=request.form.get("battery_serial_no", ""),
        part_id=request.form.get("part_id", ""),
        po_id=request.form.get("po_id", ""),
        nominal_voltage_v=request.form.get("nominal_voltage_v", ""),
        initial_capacity_kwh=request.form.get("initial_capacity_kwh", ""),
        current_capacity_kwh=request.form.get("current_capacity_kwh", ""),
        cycle_count=request.form.get("cycle_count", "0"),
        bin_location=request.form.get("bin_location", ""),
        staff_id=staff["staff_id"] if staff else None,
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m2.inventory" if ok else "m2.intake"))


@m2_bp.post("/m2/parts/<part_id>/stocktake")
@require_role(*WRITE_ROLES)
def stocktake_part(part_id: str):
    staff = current_staff()
    ok, _code, message, _payload = update_spare_part_stocktake(
        part_id=part_id,
        stock_qty=request.form.get("stock_qty"),
        safety_stock=request.form.get("safety_stock"),
        daily_burn_rate=request.form.get("daily_burn_rate"),
        reorder_qty=request.form.get("reorder_qty"),
        bin_location=request.form.get("bin_location"),
        stocktake_remarks=request.form.get("stocktake_remarks", ""),
        staff_id=staff["staff_id"],
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m2.inventory", tab="parts") if ok else url_for("m2.intake", part_id=part_id))


@m2_bp.post("/m2/parts/<part_id>/discontinue")
@require_role(*WRITE_ROLES)
def discontinue_part(part_id: str):
    staff = current_staff()
    ok, _code, message, _payload = discontinue_spare_part(
        part_id=part_id,
        remarks=request.form.get("remarks", ""),
        staff_id=staff["staff_id"],
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m2.inventory", tab="parts") if ok else url_for("m2.intake", part_id=part_id))


@m2_bp.post("/m2/batteries/<serial_no>/relocate")
@require_role(*WRITE_ROLES)
def relocate_battery(serial_no: str):
    staff = current_staff()
    ok, _code, message, _payload = update_battery_bin_or_reading(
        battery_serial_no=serial_no,
        bin_location=request.form.get("bin_location", ""),
        current_capacity_kwh=request.form.get("current_capacity_kwh"),
        cycle_count=request.form.get("cycle_count"),
        remarks=request.form.get("remarks", ""),
        staff_id=staff["staff_id"],
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m2.inventory") if ok else url_for("m2.intake", serial=serial_no))


@m2_bp.post("/m2/batteries/<serial_no>/scrap")
@require_role(*WRITE_ROLES)
def scrap_battery(serial_no: str):
    staff = current_staff()
    ok, _code, message, _payload = scrap_battery_pack(
        battery_serial_no=serial_no,
        disposal_remarks=request.form.get("disposal_remarks", ""),
        staff_id=staff["staff_id"],
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m2.inventory") if ok else url_for("m2.intake", serial=serial_no))


@m2_bp.route("/m2/soh-rop", methods=["GET", "POST"], endpoint="soh_rop")
@m2_bp.route("/m2/uf1", methods=["GET", "POST"], endpoint="uf1")
@require_role(*WRITE_ROLES)
def soh_rop():
    """Process 2.5 (UF-1): Battery SoH Grading & Automated Safety Stock ROP Engine."""
    staff = current_staff()
    soh_result = None
    created_pos: list[dict] = []
    warnings: list[str] = []
    rop_rows = None

    if request.method == "POST":
        action = (request.form.get("action") or "both").strip()
        grade_ok = True

        if action in ("grade", "both"):
            grade_ok, _code, message, payload = evaluate_battery_soh_bench_test(
                battery_serial_no=request.form.get("battery_serial_no", ""),
                initial_capacity_kwh=request.form.get("initial_capacity_kwh", ""),
                current_capacity_kwh=request.form.get("current_capacity_kwh", ""),
                cycle_count=request.form.get("cycle_count"),
                staff_id=staff["staff_id"],
            )
            flash(message, "ok" if grade_ok else "error")
            if grade_ok:
                soh_result = payload

        if (action == "rop_scan") or (action == "both" and grade_ok):
            rop_ok, _rop_code, rop_msg, rop_payload = run_warehouse_rop_scan()
            flash(rop_msg, "ok" if rop_ok else "error")
            if rop_ok and rop_payload:
                rop_rows = get_rop_overview()
                created_pos = rop_payload["created_pos"]
                warnings = rop_payload["warnings"]

    _, _, _, inv_payload = browse_inventory()
    batteries = inv_payload["batteries"] if inv_payload else []
    if rop_rows is None:
        rop_rows = get_rop_overview()

    selected_serial = (
        request.form.get("battery_serial_no")
        or request.args.get("serial")
        or (soh_result["battery_serial_no"] if soh_result else None)
    )
    selected_battery = None
    for b in batteries:
        if selected_serial and b["battery_serial_no"] == selected_serial:
            selected_battery = b
            break
    if selected_battery is None and batteries:
        selected_battery = next((b for b in batteries if b["pack_status"] != "Scrapped"), batteries[0])

    if soh_result is None and selected_battery is not None:
        soh_result = {
            "battery_serial_no": selected_battery["battery_serial_no"],
            "part_id": selected_battery["part_id"],
            "part_sku": selected_battery["part_sku"],
            "part_name": selected_battery["part_name"],
            "initial_capacity_kwh": selected_battery["initial_capacity_kwh"],
            "current_capacity_kwh": selected_battery["current_capacity_kwh"],
            "cycle_count": selected_battery["cycle_count"],
            "soh_pct": selected_battery["soh_pct"],
            "grade_status": selected_battery["grade_status"],
            "pack_status": selected_battery["pack_status"],
            "warehouse_held_guard_applied": selected_battery["pack_status"] in ("Installed", "Allocated"),
            "auto_quarantined": False,
        }

    return render_template(
        "m2_inventory/09_m2_uf1_soh_rop_engine.html",
        batteries=batteries,
        selected_battery=selected_battery,
        soh_result=soh_result,
        rop_rows=rop_rows,
        created_pos=created_pos,
        warnings=warnings,
    )
