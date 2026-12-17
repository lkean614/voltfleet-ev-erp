"""Module 1 Flask routes: PO & Vendor Directory, Create/Edit PO, and Shipment QA."""

from __future__ import annotations

from flask import Blueprint, flash, redirect, render_template, request, url_for

from core.auth import require_role
from core.database import today_myt
from modules.m1_procurement.service import (
    blacklist_vendor as blacklist_vendor_svc,
    create_purchase_order,
    delete_or_cancel_po as delete_or_cancel_po_svc,
    get_po_with_items,
    list_spare_parts,
    list_vendors,
    onboard_vendor,
    receive_shipment_qa,
    search_pos_and_vendors,
    submit_draft_po,
    update_draft_po,
)

m1_bp = Blueprint("m1", __name__)


@m1_bp.get("/m1/procurement")
@require_role("Admin", "Procurement_Officer")
def procurement():
    """Process 1.2: PO & Vendor Directory with multi-criteria search/filter."""
    status = request.args.get("status", "All")
    vendor_id = request.args.get("vendor_id", "All")
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")
    query = request.args.get("q", "")
    vendor_status = request.args.get("vendor_status", "All")
    tab = request.args.get("tab", "pos")

    has_filters = any(
        k in request.args for k in ("status", "vendor_id", "date_from", "date_to", "q", "vendor_status")
    )

    ok, _code, message, payload = search_pos_and_vendors(
        status=status,
        vendor_id=vendor_id,
        date_from=date_from,
        date_to=date_to,
        query=query,
        vendor_status=vendor_status,
    )

    if not ok:
        flash(message, "error")
        _, _, _, fallback = search_pos_and_vendors()
        pos = fallback["pos"] if fallback else []
        vendors = fallback["vendors"] if fallback else []
        all_vendors = vendors
    else:
        pos = payload["pos"]
        vendors = payload["vendors"]
        all_vendors = list_vendors() if (query.strip() or vendor_status != "All") else vendors
        if has_filters:
            if tab == "vendors":
                flash(f"[OK-1.2] Found {len(vendors)} vendor(s).", "ok")
            else:
                flash(message, "ok")

    return render_template(
        "m1_procurement/04_m1_po_vendor_directory.html",
        pos=pos,
        vendors=vendors,
        all_vendors=all_vendors,
        filters={
            "status": status,
            "vendor_id": vendor_id,
            "date_from": date_from,
            "date_to": date_to,
            "q": query,
            "vendor_status": vendor_status,
            "tab": tab,
        },
    )


@m1_bp.get("/m1/pos/new")
@require_role("Admin", "Procurement_Officer")
def new_po_page():
    """Render Create OEM Purchase Order form (05_m1_create_po_modal)."""
    vendors = list_vendors()
    parts = list_spare_parts()
    return render_template(
        "m1_procurement/05_m1_create_po_modal.html",
        vendors=vendors,
        parts=parts,
        po=None,
        today=today_myt().isoformat(),
    )


def _extract_po_line_items_from_form() -> list[dict]:
    """Parse parallel form arrays (part_id, ordered_qty, agreed_unit_price) into line item dicts."""
    part_ids = request.form.getlist("part_id")
    qtys = request.form.getlist("ordered_qty")
    prices = request.form.getlist("agreed_unit_price")
    items = []
    for idx, pid in enumerate(part_ids):
        items.append(
            {
                "part_id": pid,
                "ordered_qty": qtys[idx] if idx < len(qtys) else None,
                "agreed_unit_price": prices[idx] if idx < len(prices) else None,
            }
        )
    return items


@m1_bp.post("/m1/vendors")
@require_role("Admin", "Procurement_Officer")
def create_vendor():
    """Process 1.1: Onboard a new OEM Vendor."""
    ok, _code, message, _payload = onboard_vendor(
        company_name=request.form.get("company_name", ""),
        oem_code=request.form.get("oem_code", ""),
        contact_person=request.form.get("contact_person", ""),
        phone=request.form.get("phone", ""),
        email=request.form.get("email", ""),
        address=request.form.get("address", ""),
        lead_time_days=request.form.get("lead_time_days", ""),
    )
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m1.procurement", tab="vendors"))


@m1_bp.post("/m1/pos")
@require_role("Admin", "Procurement_Officer")
def create_po():
    """Process 1.1: Create a Draft or Submitted Purchase Order."""
    ok, _code, message, _payload = create_purchase_order(
        vendor_id=request.form.get("vendor_id", ""),
        order_date=request.form.get("order_date", ""),
        po_status=request.form.get("po_status", "Draft"),
        po_remarks=request.form.get("po_remarks", ""),
        line_items=_extract_po_line_items_from_form(),
    )
    flash(message, "ok" if ok else "error")
    if not ok:
        return redirect(url_for("m1.new_po_page"))
    return redirect(url_for("m1.procurement"))


@m1_bp.get("/m1/pos/<po_id>/edit")
@require_role("Admin", "Procurement_Officer")
def edit_po_page(po_id: str):
    """Render Edit Draft PO form."""
    po = get_po_with_items(po_id)
    if po is None:
        flash(f"[ERR-1.3] Purchase Order {po_id} not found.", "error")
        return redirect(url_for("m1.procurement"))
    if po["po_status"] != "Draft":
        flash(f"[ERR-1.3] Cannot edit {po_id} because PO_Status is {po['po_status']}.", "error")
        return redirect(url_for("m1.procurement"))
    return render_template(
        "m1_procurement/05_m1_create_po_modal.html",
        vendors=list_vendors(),
        parts=list_spare_parts(),
        po=po,
        today=today_myt().isoformat(),
    )


@m1_bp.post("/m1/pos/<po_id>/edit")
@require_role("Admin", "Procurement_Officer")
def update_draft_po_route(po_id: str):
    """Process 1.3: Update Draft PO line items and/or submit."""
    ok, _code, message, _payload = update_draft_po(
        po_id=po_id,
        line_items=_extract_po_line_items_from_form(),
        po_status=request.form.get("po_status", "Draft"),
        po_remarks=request.form.get("po_remarks", ""),
    )
    flash(message, "ok" if ok else "error")
    if not ok:
        po = get_po_with_items(po_id)
        if po is not None and po["po_status"] == "Draft":
            return redirect(url_for("m1.edit_po_page", po_id=po_id))
        return redirect(url_for("m1.procurement"))
    return redirect(url_for("m1.procurement"))


@m1_bp.post("/m1/pos/<po_id>/submit")
@require_role("Admin", "Procurement_Officer")
def submit_po(po_id: str):
    """Process 1.3: Submit Draft PO."""
    ok, _code, message, _payload = submit_draft_po(po_id)
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m1.procurement"))


@m1_bp.post("/m1/pos/<po_id>/delete")
@require_role("Admin", "Procurement_Officer")
def delete_or_cancel_po(po_id: str):
    """Process 1.4: Delete Draft PO or Cancel Submitted PO."""
    ok, _code, message, _payload = delete_or_cancel_po_svc(po_id)
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m1.procurement"))


@m1_bp.post("/m1/vendors/<vendor_id>/blacklist")
@require_role("Admin", "Procurement_Officer")
def blacklist_vendor(vendor_id: str):
    """Process 1.4: Blacklist Vendor."""
    ok, _code, message, _payload = blacklist_vendor_svc(vendor_id)
    flash(message, "ok" if ok else "error")
    return redirect(url_for("m1.procurement", tab="vendors"))


@m1_bp.post("/m1/qa/<po_id>/receive")
@require_role("Admin", "Procurement_Officer")
def receive_shipment(po_id: str):
    """Process 1.3: Receive shipment & QA inspection."""
    part_ids = request.form.getlist("part_id")
    recv_qtys = request.form.getlist("received_qty")
    qa_statuses = request.form.getlist("inspection_status")
    remarks_list = request.form.getlist("inspection_remarks")
    inspections = []
    for idx, pid in enumerate(part_ids):
        inspections.append(
            {
                "part_id": pid,
                "received_qty": recv_qtys[idx] if idx < len(recv_qtys) else None,
                "inspection_status": qa_statuses[idx] if idx < len(qa_statuses) else None,
                "inspection_remarks": remarks_list[idx] if idx < len(remarks_list) else "",
            }
        )

    ok, _code, message, _payload = receive_shipment_qa(
        po_id=po_id,
        inspections=inspections,
        received_date=request.form.get("received_date", ""),
    )
    flash(message, "ok" if ok else "error")
    if not ok:
        return redirect(url_for("m1.qa", po_id=po_id))
    return redirect(url_for("m1.procurement"))


@m1_bp.get("/m1/qa")
@m1_bp.get("/m1/qa/<po_id>")
@require_role("Admin", "Procurement_Officer")
def qa(po_id: str | None = None):
    """Process 1.3: Shipment Arrival & QA Inspection page."""
    _, _, _, data = search_pos_and_vendors(status="Submitted")
    submitted_pos = data["pos"] if data else []

    selected_po = None
    if po_id:
        selected_po = get_po_with_items(po_id)
        if selected_po is None:
            flash(f"[ERR-1.3] Purchase Order {po_id} not found.", "error")
    elif submitted_pos:
        selected_po = submitted_pos[0]

    return render_template(
        "m1_procurement/06_m1_shipment_qa_inspection.html",
        submitted_pos=submitted_pos,
        selected_po=selected_po,
        today=today_myt().isoformat(),
    )
