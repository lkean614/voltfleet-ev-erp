"""Module 4 Flask routes: HV Service Bay Scheduling, UF-2 Conflict Validator & Work Order Execution."""

from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from core.auth import current_staff, require_role
from modules.m4_workorders.service import (
    EXECUTION_WORK_STATUSES,
    VALID_QC_RESULTS,
    VALID_WORK_STATUSES,
    cancel_work_order,
    get_schedule_and_workloads,
    get_work_order_detail,
    list_dispatch_options,
    schedule_work_order,
    update_work_order_execution,
    validate_work_order_slot,
)

m4_bp = Blueprint("m4", __name__)

READ_ROLES = ("Admin", "Workshop_Manager", "Technician", "Billing_Officer")
EXECUTE_ROLES = ("Admin", "Workshop_Manager", "Technician")
DISPATCH_ROLES = ("Admin", "Workshop_Manager")


@m4_bp.get("/m4/schedule", endpoint="schedule")
@require_role(*READ_ROLES)
def schedule():
    """Process 4.2: Daily/weekly bay schedule timeline and technician workloads."""
    date_str = request.args.get("date", "")
    bay_id = request.args.get("bay_id", "All")
    technician_id = request.args.get("technician_id", "All")
    work_status = request.args.get("work_status", "All")

    has_filters = any(
        k in request.args for k in ("date", "bay_id", "technician_id", "work_status")
    )

    ok, _code, message, payload = get_schedule_and_workloads(
        date_str=date_str,
        bay_id=bay_id,
        technician_id=technician_id,
        work_status=work_status,
    )
    if not ok:
        flash(message, "error")
        _, _, _, fallback = get_schedule_and_workloads()
        payload = fallback or {"work_orders": [], "bays": [], "technicians": [], "bay_lanes": {}}
    elif has_filters:
        flash(message, "ok")

    staff = current_staff()
    can_dispatch = staff is not None and staff["role"] in DISPATCH_ROLES

    return render_template(
        "m4_workorders/13_m4_bay_schedule_timeline.html",
        work_orders=payload["work_orders"],
        bays=payload["bays"],
        technicians=payload["technicians"],
        bay_lanes=payload.get("bay_lanes", {}),
        bay_date_lanes=payload.get("bay_date_lanes", {}),
        schedule_dates=payload.get("schedule_dates", []),
        work_statuses=VALID_WORK_STATUSES,
        can_dispatch=can_dispatch,
        filters={
            "date": date_str,
            "bay_id": bay_id,
            "technician_id": technician_id,
            "work_status": work_status,
        },
    )


@m4_bp.get("/m4/workorders", endpoint="workorders")
@require_role(*READ_ROLES)
def workorders():
    """Work orders directory alias rendering the schedule & work order queue."""
    return schedule()


@m4_bp.route("/m4/dispatch", methods=["GET", "POST"], endpoint="dispatch")
@require_role(*DISPATCH_ROLES)
def dispatch():
    """Process 4.5 (UF-2 4-Gate Validator) & Process 4.1 (Schedule Work Order)."""
    options = list_dispatch_options()
    validation_result = None
    validation_ok = None

    if request.method == "POST":
        action = request.form.get("action", "schedule").strip().lower()
        form_data = {
            "vehicle_id": request.form.get("vehicle_id", ""),
            "servicepkg_id": request.form.get("servicepkg_id", ""),
            "bay_id": request.form.get("bay_id", ""),
            "technician_id": request.form.get("technician_id", ""),
            "start_datetime": request.form.get("start_datetime", ""),
            "diagnostic_notes": request.form.get("diagnostic_notes", ""),
        }

        if action == "validate":
            ok, _code, message, payload = validate_work_order_slot(
                vehicle_id=form_data["vehicle_id"],
                servicepkg_id=form_data["servicepkg_id"],
                bay_id=form_data["bay_id"],
                technician_id=form_data["technician_id"],
                start_datetime=form_data["start_datetime"],
            )
            flash(message, "ok" if ok else "error")
            validation_ok = ok
            validation_result = payload
        else:
            staff = current_staff()
            ok, _code, message, payload = schedule_work_order(
                vehicle_id=form_data["vehicle_id"],
                servicepkg_id=form_data["servicepkg_id"],
                bay_id=form_data["bay_id"],
                technician_id=form_data["technician_id"],
                start_datetime=form_data["start_datetime"],
                diagnostic_notes=form_data["diagnostic_notes"],
                staff_id=staff["staff_id"],
            )
            if ok:
                flash(message, "ok")
                start_dt = payload["start_datetime"]
                return redirect(url_for("m4.schedule", date=start_dt.strftime("%Y-%m-%d")))
            flash(message, "error")
            validation_ok = False
            validation_result = payload
    else:
        form_data = {
            "vehicle_id": request.args.get("vehicle_id", ""),
            "servicepkg_id": request.args.get("servicepkg_id", ""),
            "bay_id": request.args.get("bay_id", ""),
            "technician_id": request.args.get("technician_id", ""),
            "start_datetime": request.args.get("start_datetime", "2026-11-16 09:00"),
            "diagnostic_notes": "",
        }
        if all(
            form_data[k]
            for k in ("vehicle_id", "servicepkg_id", "bay_id", "technician_id", "start_datetime")
        ):
            ok, _code, message, payload = validate_work_order_slot(
                vehicle_id=form_data["vehicle_id"],
                servicepkg_id=form_data["servicepkg_id"],
                bay_id=form_data["bay_id"],
                technician_id=form_data["technician_id"],
                start_datetime=form_data["start_datetime"],
            )
            flash(message, "ok" if ok else "error")
            validation_ok = ok
            validation_result = payload

    return render_template(
        "m4_workorders/14_m4_schedule_wo_uf2_validator.html",
        options=options,
        form_data=form_data,
        validation_ok=validation_ok,
        validation_result=validation_result,
    )


@m4_bp.post("/m4/workorders/schedule", endpoint="schedule_wo")
@require_role(*DISPATCH_ROLES)
def schedule_wo():
    """Process 4.1 direct POST endpoint."""
    staff = current_staff()
    ok, _code, message, payload = schedule_work_order(
        vehicle_id=request.form.get("vehicle_id", ""),
        servicepkg_id=request.form.get("servicepkg_id", ""),
        bay_id=request.form.get("bay_id", ""),
        technician_id=request.form.get("technician_id", ""),
        start_datetime=request.form.get("start_datetime", ""),
        diagnostic_notes=request.form.get("diagnostic_notes", ""),
        staff_id=staff["staff_id"],
    )
    if ok:
        flash(message, "ok")
        return redirect(url_for("m4.workorder_detail", workorder_id=payload["workorder_id"]))
    flash(message, "error")
    return redirect(url_for("m4.dispatch"))


@m4_bp.get("/m4/workorders/<workorder_id>", endpoint="workorder_detail")
@require_role(*READ_ROLES)
def workorder_detail(workorder_id: str):
    """Process 4.3: Work Order execution, parts deduction & HV QC sign-off view."""
    wo = get_work_order_detail(workorder_id)
    if wo is None:
        abort(404)
    options = list_dispatch_options()
    staff = current_staff()
    can_dispatch = staff is not None and staff["role"] in DISPATCH_ROLES
    can_execute = staff is not None and staff["role"] in EXECUTE_ROLES
    if can_execute and staff["role"] == "Technician" and staff["technician_id"] != wo["technician_id"]:
        can_execute = False
    return render_template(
        "m4_workorders/15_m4_work_order_qc_parts.html",
        wo=wo,
        spare_parts=options["spare_parts"],
        work_statuses=EXECUTION_WORK_STATUSES,
        qc_results=VALID_QC_RESULTS,
        can_dispatch=can_dispatch,
        can_execute=can_execute,
    )


@m4_bp.post("/m4/workorders/<workorder_id>", endpoint="workorder_execute")
@require_role(*EXECUTE_ROLES)
def workorder_execute(workorder_id: str):
    """Process 4.3: Update Work Order stage, notes, consumed parts & QC sign-off."""
    staff = current_staff()
    ok, code, message, _payload = update_work_order_execution(
        workorder_id,
        work_status=request.form.get("work_status", ""),
        diagnostic_notes=request.form.get("diagnostic_notes", ""),
        qc_result=request.form.get("qc_result", "Pending"),
        qc_remarks=request.form.get("qc_remarks", ""),
        part_id=request.form.get("part_id", ""),
        quantity_used=request.form.get("quantity_used", ""),
        staff_id=staff["staff_id"],
        actor_role=staff["role"],
        actor_technician_id=staff["technician_id"],
    )
    if code == "ERR-4.3-AUTH":
        return render_template("shared/403.html", required_roles=("Assigned Technician", "Workshop_Manager", "Admin")), 403
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m4.workorder_detail", workorder_id=workorder_id))


@m4_bp.post("/m4/workorders/<workorder_id>/cancel", endpoint="cancel_wo")
@require_role(*DISPATCH_ROLES)
def cancel_wo(workorder_id: str):
    """Process 4.4: Cancel an unstarted Booked Work Order."""
    staff = current_staff()
    ok, _code, message, _payload = cancel_work_order(
        workorder_id,
        staff_id=staff["staff_id"],
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m4.schedule"))
