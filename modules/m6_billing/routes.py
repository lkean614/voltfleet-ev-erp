"""Module 6 Flask routes: Invoice & OEM Warranty Ledger, UF-3 Calculator, Settlement & Voiding."""

from __future__ import annotations

from decimal import Decimal

from flask import Blueprint, flash, redirect, render_template, request, url_for

from core.auth import current_staff, require_role
from core.database import today_myt
from modules.m6_billing.service import (
    VALID_CLAIM_STATUSES,
    VALID_COVERAGE_TYPES,
    VALID_PAYMENT_STATUSES,
    calculate_prorated_warranty,
    filter_invoices,
    generate_invoice,
    get_invoice_detail,
    list_available_replacement_batteries,
    list_billable_workorders,
    list_vehicles_for_calculator,
    update_invoice_settlement,
    void_invoice,
)

m6_bp = Blueprint("m6", __name__)


@m6_bp.get("/m6/billing")
@m6_bp.get("/m6/invoices")
@require_role("Admin", "Billing_Officer")
def billing():
    """Process 6.2: Service Invoices & OEM Warranty Claim Ledger."""
    payment_status = request.args.get("payment_status", "All")
    warranty_claim_status = request.args.get("warranty_claim_status", "All")
    warranty_coverage_type = request.args.get("warranty_coverage_type", "All")
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")
    query = request.args.get("q", "")

    has_filters = any(
        (
            payment_status not in ("", "All"),
            warranty_claim_status not in ("", "All"),
            warranty_coverage_type not in ("", "All"),
            bool(date_from.strip()),
            bool(date_to.strip()),
            bool(query.strip()),
        )
    )

    ok, _code, message, payload = filter_invoices(
        payment_status=payment_status,
        warranty_claim_status=warranty_claim_status,
        warranty_coverage_type=warranty_coverage_type,
        date_from=date_from,
        date_to=date_to,
        query=query,
    )
    if not ok:
        flash(message, "error")
        invoices = []
        summary = {
            "settled_revenue": Decimal("0.00"),
            "outstanding_receivables": Decimal("0.00"),
            "pending_oem_subsidies": Decimal("0.00"),
            "approved_oem_subsidies": Decimal("0.00"),
            "unpaid_count": 0,
            "pending_oem_count": 0,
            "approved_oem_count": 0,
        }
    else:
        invoices = payload["invoices"]
        summary = payload["summary"]
        if has_filters:
            flash(message, "ok")

    return render_template(
        "m6_billing/19_m6_invoice_warranty_ledger.html",
        invoices=invoices,
        summary=summary,
        billable_workorders=list_billable_workorders(),
        payment_statuses=VALID_PAYMENT_STATUSES,
        claim_statuses=VALID_CLAIM_STATUSES,
        coverage_types=VALID_COVERAGE_TYPES,
        filters={
            "payment_status": payment_status,
            "warranty_claim_status": warranty_claim_status,
            "warranty_coverage_type": warranty_coverage_type,
            "date_from": date_from,
            "date_to": date_to,
            "q": query,
        },
    )


@m6_bp.get("/m6/invoices/new")
@require_role("Admin", "Billing_Officer")
def new_invoice_page():
    """Render Generate Itemized Invoice & Warranty Claim form (Process 6.1)."""
    billable = list_billable_workorders()
    preselect_wo = request.args.get("workorder_id", "")
    vehicle_id = request.args.get("vehicle_id", "")
    if not preselect_wo and vehicle_id:
        match = next((wo for wo in billable if wo["vehicle_id"] == vehicle_id), None)
        if match:
            preselect_wo = match["workorder_id"]

    today_str = today_myt().isoformat()
    return render_template(
        "m6_billing/22_m6_generate_invoice.html",
        billable_workorders=billable,
        available_batteries=list_available_replacement_batteries(),
        today=today_str,
        preselect_wo=preselect_wo,
        prefill={
            "invoice_date": request.args.get("invoice_date") or today_str,
            "claim_mileage_km": request.args.get("claim_mileage_km", ""),
            "tested_soh_pct": request.args.get("tested_soh_pct", ""),
            "discount_amount": request.args.get("discount_amount") or "0.00",
        },
    )


@m6_bp.post("/m6/invoices/new")
@require_role("Admin", "Billing_Officer")
def create_invoice_submit():
    """Process 6.1: Generate itemized Invoice from Ready Work Order."""
    ok, _code, message, payload = generate_invoice(
        workorder_id=request.form.get("workorder_id", ""),
        replacement_battery_sn=request.form.get("replacement_battery_sn"),
        invoice_date=request.form.get("invoice_date"),
        claim_mileage_km=request.form.get("claim_mileage_km"),
        tested_soh_pct=request.form.get("tested_soh_pct"),
        discount_amount=request.form.get("discount_amount") or "0.00",
        initial_payment_status=request.form.get("initial_payment_status") or "Unpaid",
        oem_feedback_remarks=request.form.get("oem_feedback_remarks"),
    )
    flash(message, "ok" if ok else "error")
    if ok and payload:
        return redirect(url_for("m6.invoice_detail", invoice_id=payload["invoice_id"]))
    return redirect(url_for("m6.new_invoice_page"))


@m6_bp.route("/m6/warranty", methods=["GET", "POST"])
@require_role("Admin", "Billing_Officer")
def warranty():
    """Process 6.5 (UF-3): 8-Year / 160,000 km Prorated Warranty Eligibility Calculator."""
    vehicles = list_vehicles_for_calculator()
    selected_vehicle_id = request.values.get("vehicle_id", "").strip()
    selected_vehicle = next((v for v in vehicles if v["vehicle_id"] == selected_vehicle_id), None)

    # Default canonical example on initial GET, or prefill from selected vehicle
    default_reg = selected_vehicle["registration_date"].isoformat() if selected_vehicle else "2021-05-10"
    default_mileage = str(selected_vehicle["current_mileage_km"]) if selected_vehicle else "112500"

    default_inv = today_myt().isoformat() if selected_vehicle else "2026-11-09"
    reg_date = request.values.get("registration_date") if "registration_date" in request.values else default_reg
    inv_date = request.values.get("invoice_date") if "invoice_date" in request.values else default_inv
    mileage = request.values.get("claim_mileage_km") if "claim_mileage_km" in request.values else default_mileage
    soh = request.values.get("tested_soh_pct", "66.50")
    bat_price = request.values.get("battery_price", "18500.00")
    other_parts = request.values.get("other_parts_subtotal") or "0.00"
    labor = request.values.get("labor_subtotal", "600.00")
    discount = request.values.get("discount_amount") or "0.00"

    ok, _code, message, result = calculate_prorated_warranty(
        registration_date=reg_date,
        invoice_date=inv_date,
        claim_mileage_km=mileage,
        tested_soh_pct=soh,
        battery_price=bat_price,
        other_parts_subtotal=other_parts,
        labor_subtotal=labor,
        discount_amount=discount,
    )
    if request.method == "POST" or any(k in request.args for k in ("registration_date", "claim_mileage_km", "tested_soh_pct", "vehicle_id")):
        flash(message, "ok" if ok else "error")

    return render_template(
        "m6_billing/20_m6_uf3_warranty_calculator.html",
        vehicles=vehicles,
        selected_vehicle_id=selected_vehicle_id,
        result=result,
        inputs={
            "vehicle_id": selected_vehicle_id,
            "registration_date": reg_date,
            "invoice_date": inv_date,
            "claim_mileage_km": mileage,
            "tested_soh_pct": soh,
            "battery_price": bat_price,
            "other_parts_subtotal": other_parts,
            "labor_subtotal": labor,
            "discount_amount": discount,
        },
    )


@m6_bp.get("/m6/invoices/<invoice_id>")
@require_role("Admin", "Billing_Officer")
def invoice_detail(invoice_id: str):
    """Render Itemized Invoice Settlement & OEM Claim Feedback screen (21_m6_invoice_settlement_receipt)."""
    invoice = get_invoice_detail(invoice_id)
    if invoice is None:
        flash(f"[ERR-6.3] Invoice {invoice_id} not found.", "error")
        return redirect(url_for("m6.billing"))
    balance_due = max(Decimal("0.00"), Decimal(invoice["grand_total"]) - Decimal(invoice["amount_paid"]))
    return render_template(
        "m6_billing/21_m6_invoice_settlement_receipt.html",
        invoice=invoice,
        balance_due=balance_due,
        claim_statuses=VALID_CLAIM_STATUSES,
    )


@m6_bp.post("/m6/invoices/<invoice_id>/settle")
@require_role("Admin", "Billing_Officer")
def settle_invoice_submit(invoice_id: str):
    """Process 6.3: Issue Draft, record payment, apply discount, or update OEM claim feedback."""
    staff = current_staff()
    ok, _code, message, _payload = update_invoice_settlement(
        invoice_id=invoice_id,
        issue_draft=request.form.get("issue_draft") == "1",
        additional_payment_rm=request.form.get("additional_payment_rm"),
        discount_amount=request.form.get("discount_amount"),
        warranty_claim_status=request.form.get("warranty_claim_status"),
        oem_feedback_remarks=request.form.get("oem_feedback_remarks"),
        staff_id=staff["staff_id"] if staff else None,
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m6.invoice_detail", invoice_id=invoice_id))


@m6_bp.post("/m6/invoices/<invoice_id>/void")
@require_role("Admin", "Billing_Officer")
def void_invoice_submit(invoice_id: str):
    """Process 6.4: Void Draft/Unpaid invoice with mandatory remarks and AUDIT_LOG entry."""
    staff = current_staff()
    ok, _code, message, _payload = void_invoice(
        invoice_id=invoice_id,
        remarks=request.form.get("remarks", ""),
        staff_id=staff["staff_id"] if staff else "STF-000",
    )
    flash(message, "ok" if ok else "error")
    if ok:
        return redirect(url_for("m6.billing"))
    return redirect(url_for("m6.invoice_detail", invoice_id=invoice_id))
