"""Module 5 Flask routes: Customer & EV Directory, Registration, Odometer/Booking Update, and Deactivation."""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from core.auth import current_staff, require_role
from core.database import today_myt
from modules.m5_fleet.service import (
    DEFAULT_SERVICE_INTERVAL_MONTHS,
    _add_months,
    deactivate_customer,
    deactivate_vehicle,
    get_vehicle_detail,
    list_active_customers,
    list_available_batteries,
    register_customer_and_vehicle,
    search_fleet_directory,
    update_customer_contact,
    update_vehicle_and_contact,
)

m5_bp = Blueprint("m5", __name__)


@m5_bp.get("/m5/fleet")
@require_role("Admin", "Workshop_Manager", "Billing_Officer")
def fleet():
    """Process 5.2: Customer & EV Fleet Directory with interval status badges."""
    query = request.args.get("q", "")
    customer_type = request.args.get("customer_type", "All")
    interval_status = request.args.get("interval_status", "All")
    tab = request.args.get("tab", "vehicles")

    has_filters = any(
        k in request.args for k in ("q", "customer_type", "interval_status")
    ) and (query.strip() != "" or customer_type != "All" or interval_status != "All")

    ok, _code, message, payload = search_fleet_directory(
        query=query,
        customer_type=customer_type,
        interval_status=interval_status,
    )

    if not ok:
        flash(message, "error")
        vehicles = payload["vehicles"] if payload else []
        customers = payload["customers"] if payload else []
    else:
        vehicles = payload["vehicles"]
        customers = payload["customers"]
        if has_filters:
            flash(message, "ok")

    staff = current_staff()
    can_write = staff is not None and staff["role"] in ("Admin", "Billing_Officer")

    return render_template(
        "m5_fleet/16_m5_customer_vehicle_directory.html",
        vehicles=vehicles,
        customers=customers,
        can_write=can_write,
        filters={
            "q": query,
            "customer_type": customer_type,
            "interval_status": interval_status,
            "tab": tab,
        },
    )


@m5_bp.get("/m5/fleet/register")
@require_role("Admin", "Billing_Officer")
def register_page():
    """Render Register Customer & EV Vehicle form (17_m5_register_customer_vehicle)."""
    today = today_myt()
    return render_template(
        "m5_fleet/17_m5_register_customer_vehicle.html",
        active_customers=list_active_customers(),
        available_batteries=list_available_batteries(),
        today=today.isoformat(),
        default_next_service_date=_add_months(today, DEFAULT_SERVICE_INTERVAL_MONTHS).isoformat(),
    )


@m5_bp.post("/m5/fleet/register")
@require_role("Admin", "Billing_Officer")
def register_submit():
    """Process 5.1: Register new Customer (or link existing) and EV Vehicle asset."""
    staff = current_staff()
    ok, _code, message, _payload = register_customer_and_vehicle(
        existing_customer_id=request.form.get("existing_customer_id"),
        owner_name=request.form.get("owner_name", ""),
        customer_type=request.form.get("customer_type", "Individual"),
        phone=request.form.get("phone", ""),
        email=request.form.get("email", ""),
        address=request.form.get("address", ""),
        plate_no=request.form.get("plate_no", ""),
        vin=request.form.get("vin", ""),
        vehicle_make=request.form.get("vehicle_make", ""),
        vehicle_model=request.form.get("vehicle_model", ""),
        registration_date=request.form.get("registration_date", ""),
        battery_capacity_kwh=request.form.get("battery_capacity_kwh", ""),
        current_mileage_km=request.form.get("current_mileage_km", ""),
        next_service_mileage_km=request.form.get("next_service_mileage_km"),
        next_service_date=request.form.get("next_service_date"),
        preferred_booking_date=request.form.get("preferred_booking_date"),
        battery_serial_no=request.form.get("battery_serial_no"),
        staff_id=staff["staff_id"] if staff else None,
    )
    flash(message, "ok" if ok else "error")
    if ok:
        return redirect(url_for("m5.fleet"))
    return redirect(url_for("m5.register_page"))


@m5_bp.get("/m5/vehicles/<vehicle_id>/update")
@require_role("Admin", "Billing_Officer")
def vehicle_update_page(vehicle_id: str):
    """Render Odometer Log & Booking Reschedule screen (18_m5_odometer_booking_update)."""
    vehicle = get_vehicle_detail(vehicle_id)
    if vehicle is None:
        flash(f"[ERR-5.3] Vehicle {vehicle_id} not found.", "error")
        return redirect(url_for("m5.fleet"))
    return render_template(
        "m5_fleet/18_m5_odometer_booking_update.html",
        vehicle=vehicle,
        available_batteries=list_available_batteries(),
    )


@m5_bp.post("/m5/vehicles/<vehicle_id>/update")
@require_role("Admin", "Billing_Officer")
def vehicle_update_submit(vehicle_id: str):
    """Process 5.3: Update odometer, booking date, service interval, and customer contact."""
    staff = current_staff()
    ok, _code, message, _payload = update_vehicle_and_contact(
        vehicle_id=vehicle_id,
        new_mileage_km=request.form.get("new_mileage_km"),
        preferred_booking_date=request.form.get("preferred_booking_date"),
        next_service_date=request.form.get("next_service_date"),
        next_service_mileage_km=request.form.get("next_service_mileage_km"),
        battery_serial_no=request.form.get("battery_serial_no"),
        owner_name=request.form.get("owner_name"),
        phone=request.form.get("phone"),
        email=request.form.get("email"),
        address=request.form.get("address"),
        staff_id=staff["staff_id"] if staff else None,
    )
    flash(message, "ok" if ok else "error")
    if ok:
        return redirect(url_for("m5.fleet"))
    return redirect(url_for("m5.vehicle_update_page", vehicle_id=vehicle_id))


@m5_bp.post("/m5/customers/<customer_id>/update")
@require_role("Admin", "Billing_Officer")
def customer_update_submit(customer_id: str):
    """Process 5.3: Update customer contact details directly from the directory."""
    staff = current_staff()
    ok, _code, message, _payload = update_customer_contact(
        customer_id=customer_id,
        owner_name=request.form.get("owner_name", ""),
        phone=request.form.get("phone") or request.form.get("contact_phone", ""),
        email=request.form.get("email") or request.form.get("contact_email", ""),
        address=request.form.get("address", ""),
        staff_id=staff["staff_id"] if staff else None,
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m5.fleet", tab="customers"))


@m5_bp.post("/m5/vehicles/<vehicle_id>/status")
@require_role("Admin", "Billing_Officer")
def vehicle_status_submit(vehicle_id: str):
    """Process 5.4: Mark vehicle Sold or Decommissioned with WO/invoice lock."""
    staff = current_staff()
    ok, _code, message, _payload = deactivate_vehicle(
        vehicle_id=vehicle_id,
        target_status=request.form.get("target_status", "Sold"),
        staff_id=staff["staff_id"] if staff else None,
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m5.fleet"))


@m5_bp.post("/m5/customers/<customer_id>/deactivate")
@require_role("Admin", "Billing_Officer")
def customer_deactivate_submit(customer_id: str):
    """Process 5.4: Mark customer account Inactive with WO/invoice lock."""
    staff = current_staff()
    ok, _code, message, _payload = deactivate_customer(
        customer_id=customer_id,
        staff_id=staff["staff_id"] if staff else None,
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m5.fleet", tab="customers"))
