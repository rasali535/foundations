from fastapi import APIRouter, HTTPException, Depends, Request, status, Query, Response
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from uuid import uuid4
from motor.motor_asyncio import AsyncIOMotorDatabase

from models import (
    Invoice,
    InvoiceItem,
    InvoicePreviewResponse,
    InvoiceCreateRequest,
    InvoiceCancelRequest,
    SESSION_RATES
)
from services.billing_service import BillingService
from services.audit_service import AuditService

invoice_router = APIRouter(tags=["Invoicing"])

def get_db(request: Request) -> AsyncIOMotorDatabase:
    return request.app.state.db

def get_current_user(request: Request) -> Dict[str, Any]:
    user_id = request.session.get("user_id")
    role = request.session.get("role")
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return {
        "user_id": user_id,
        "role": role,
        "name": request.session.get("name", user_id),
        "organisation_id": request.session.get("organisation_id")
    }

def require_admin(request: Request) -> Dict[str, Any]:
    user = get_current_user(request)
    if user.get("role") not in ["super_admin", "admin"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin billing access required")
    return user

def require_hr_user(request: Request) -> Dict[str, Any]:
    user = get_current_user(request)
    if user.get("role") not in ["hr_admin", "hr_viewer", "super_admin", "admin"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Corporate HR access required")
    org_id = user.get("organisation_id")
    if user.get("role") in ["hr_admin", "hr_viewer"] and not org_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No corporate organisation associated with HR account")
    return user

# ==================== Admin Invoice Endpoints ====================

@invoice_router.get("/invoices/preview", response_model=InvoicePreviewResponse, response_model_exclude={"client_id"})
async def preview_invoice(
    request: Request,
    organisation_id: Optional[str] = Query(None, description="ID of organisation to bill"),
    client_id: Optional[str] = Query(None, description="CRM payer ID for a private invoice"),
    billing_period_start: str = Query(..., description="YYYY-MM-DD"),
    billing_period_end: str = Query(..., description="YYYY-MM-DD"),
    included_client_ids: Optional[List[str]] = Query(None),
    user: Dict = Depends(require_admin)
):
    """
    Live preview of completed uninvoiced sessions for an organisation.
    """
    db = get_db(request)
    if client_id and not organisation_id:
        return await BillingService.preview_private_invoice(db, client_id, billing_period_start, billing_period_end, included_client_ids)
    if organisation_id and not client_id:
        return await BillingService.preview_invoice(db, organisation_id, billing_period_start, billing_period_end)
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provide exactly one of organisation_id or client_id.")

@invoice_router.post("/invoices/private-session-payment")
async def record_private_session_payment(
    request: Request,
    payload: Dict[str, Any],
    user: Dict = Depends(require_admin)
):
    """Record a negotiated session fee and full or partial payment for a private payer."""
    db = get_db(request)
    payer_id = str(payload.get("payer_client_id") or "").strip()
    booking_id = str(payload.get("booking_id") or "").strip()
    if not payer_id or not booking_id:
        raise HTTPException(status_code=400, detail="payer_client_id and booking_id are required")
    booking = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    if not booking:
        raise HTTPException(status_code=404, detail="Session not found")
    if booking.get("organisation_id"):
        raise HTTPException(status_code=400, detail="Corporate-attributed sessions cannot be reconciled as private")
    explicit_payer = booking.get("payer_client_id") or booking.get("guardian_client_id")
    patient = await db.crm_clients.find_one({"id": booking.get("client_id")}, {"_id": 0, "billing_client_id": 1, "primary_guardian_id": 1})
    resolved_payer = explicit_payer or (patient or {}).get("billing_client_id") or (patient or {}).get("primary_guardian_id") or booking.get("client_id")
    if resolved_payer != payer_id:
        raise HTTPException(status_code=403, detail="This session is not linked to the selected private payer")
    if booking.get("status") == "no_show" and booking.get("cancellation_billing_status") == "non_billable":
        raise HTTPException(status_code=400, detail="This no-show is explicitly marked non-billable")
    try:
        negotiated_rate = round(float(payload.get("negotiated_rate")), 2)
        if negotiated_rate < 0:
            raise ValueError()
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="A valid non-negative negotiated_rate is required")
    previous = await db.private_session_payments.find(
        {"payer_client_id": payer_id, "booking_id": booking_id}, {"_id": 0}
    ).to_list(1000)
    already_paid = sum(float(p.get("amount_paid") or 0) for p in previous)
    remaining = max(0.0, round(negotiated_rate - already_paid, 2))
    mark_paid = bool(payload.get("mark_paid"))
    if mark_paid:
        amount = remaining
    else:
        try:
            amount = round(float(payload.get("amount_paid")), 2)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Enter an amount paid or choose mark paid")
    if amount <= 0 or amount > remaining:
        raise HTTPException(status_code=400, detail=f"Payment must be greater than zero and no more than the remaining balance ({remaining:.2f})")
    now = datetime.now(timezone.utc).isoformat()
    payment = {
        "id": str(uuid4()), "payer_client_id": payer_id, "booking_id": booking_id,
        "patient_client_id": booking.get("client_id"), "negotiated_rate": negotiated_rate,
        "amount_paid": amount, "payment_date": str(payload.get("payment_date") or now[:10]),
        "reference": str(payload.get("reference") or "").strip() or None,
        "notes": str(payload.get("notes") or "").strip() or None,
        "recorded_by": user.get("user_id"), "created_at": now
    }
    await db.private_session_payments.insert_one(payment)
    new_paid = round(already_paid + amount, 2)
    await AuditService.log_activity(
        db=db, action="private_session_payment_recorded",
        actor_user_id=user.get("user_id"), actor_name=user.get("name"),
        metadata={"payer_client_id": payer_id, "booking_id": booking_id, "amount_paid": amount,
                  "negotiated_rate": negotiated_rate, "fully_paid": new_paid >= negotiated_rate}
    )
    return {"success": True, "payment": {k: v for k, v in payment.items() if k != "_id"},
            "total_paid": new_paid, "negotiated_rate": negotiated_rate,
            "balance": max(0.0, round(negotiated_rate - new_paid, 2)),
            "status": "paid" if new_paid >= negotiated_rate else "partially_paid"}

@invoice_router.get("/invoices/private-statement")
async def private_client_statement(
    request: Request,
    client_id: str = Query(...),
    included_client_ids: List[str] = Query(...),
    billing_period_start: str = Query(...),
    billing_period_end: str = Query(...),
    user: Dict = Depends(require_admin)
):
    """Professional account statement using private-client rates, never corporate contract rates."""
    db = get_db(request)
    payer = await db.crm_clients.find_one(
        {"id": client_id},
        {"_id": 0, "id": 1, "first_name": 1, "last_name": 1, "email": 1, "phone": 1, "billing_address": 1, "location": 1}
    )
    if not payer:
        raise HTTPException(status_code=404, detail="Private billing payer not found")

    patient_ids = list(dict.fromkeys([client_id, *included_client_ids]))
    patients = await db.crm_clients.find(
        {
            "id": {"$in": patient_ids},
            "$or": [{"organisation_id": None}, {"organisation_id": {"$exists": False}}, {"organisation_id": ""}]
        },
        {"_id": 0, "id": 1, "first_name": 1, "last_name": 1, "date_of_birth": 1, "is_minor": 1}
    ).to_list(1000)
    # Only private CRM profiles can be attached to a private payer statement.
    patient_ids = [p["id"] for p in patients if p.get("id")]
    patient_by_id = {p["id"]: p for p in patients if p.get("id")}
    names = {
        p["id"]: " ".join(x for x in [p.get("first_name"), p.get("last_name")] if x).strip()
        for p in patients if p.get("id")
    }

    bookings = await db.bookings.find({
        "client_id": {"$in": patient_ids},
        "$or": [{"organisation_id": None}, {"organisation_id": {"$exists": False}}, {"organisation_id": ""}],
        "starts_at": {"$gte": billing_period_start, "$lte": billing_period_end + "T23:59:59"}
    }, {"_id": 0}).to_list(10000)

    labels = {
        "completed": "Completed session", "no_show": "No-show session",
        "cancelled": "Cancelled appointment", "late_cancelled_billable": "Late cancellation",
        "rescheduled": "Rescheduled appointment", "confirmed": "Scheduled session",
        "pending": "Pending appointment"
    }
    booking_ids = [b.get("id") for b in bookings if b.get("id")]
    payment_rows = await db.private_session_payments.find(
        {"payer_client_id": client_id, "booking_id": {"$in": booking_ids}},
        {"_id": 0}
    ).to_list(50000)
    payments_by_booking = {}
    for payment in payment_rows:
        payments_by_booking.setdefault(payment.get("booking_id"), []).append(payment)
    for rows in payments_by_booking.values():
        rows.sort(key=lambda p: (p.get("payment_date") or "", p.get("created_at") or ""))

    def is_child_patient(patient, session_date):
        if patient.get("is_minor") is True:
            return True
        dob = patient.get("date_of_birth")
        if not dob:
            return False
        try:
            birth_date = datetime.fromisoformat(str(dob).replace("Z", "+00:00")).date()
            on_date = datetime.fromisoformat(str(session_date).replace("Z", "+00:00")).date()
            age = on_date.year - birth_date.year - ((on_date.month, on_date.day) < (birth_date.month, birth_date.day))
            return age < 18
        except (TypeError, ValueError):
            return False

    events = []
    for booking in bookings:
        booking_payer_id = booking.get("payer_client_id")
        patient_id = booking.get("client_id")
        # The selected payer may include a patient's own privately attributed
        # sessions. Do not include sessions assigned to a different third-party
        # payer unless that payer is the account holder selected for this statement.
        if booking_payer_id and booking_payer_id not in {client_id, patient_id}:
            continue
        state = booking.get("status", "unknown")
        # A no-show is billable unless an administrator explicitly recorded it as non-billable.
        billable = (
            state in {"completed", "late_cancelled_billable"}
            or (state == "no_show" and booking.get("cancellation_billing_status") != "non_billable")
        )
        session_payments = payments_by_booking.get(booking.get("id"), [])
        patient = patient_by_id.get(booking.get("client_id"), {})
        child_rate = is_child_patient(patient, booking.get("starts_at") or "")
        hourly_rate = 400.0 if child_rate else 500.0
        hours_by_type = BillingService._billable_hour_counts([booking])
        normalized_type = BillingService._normalise_session_type(str(booking.get("session_type") or "individual"))
        hours = float(hours_by_type.get(normalized_type, 1) or 1)
        standard_rate = round(hourly_rate * hours, 2)
        agreed_rate = (
            float(session_payments[-1].get("negotiated_rate"))
            if session_payments and session_payments[-1].get("negotiated_rate") is not None
            else float(booking.get("negotiated_rate") or standard_rate)
        )
        paid_amount = round(sum(float(p.get("amount_paid") or 0) for p in session_payments), 2)
        session_balance = max(0.0, round(agreed_rate - paid_amount, 2)) if billable else None
        events.append({
            "date": str(booking.get("starts_at") or "")[:10],
            "type": "session",
            "booking_id": booking.get("id"),
            "reference": booking.get("id"),
            "description": labels.get(state, state.replace("_", " ").title()),
            "client": names.get(booking.get("client_id"), "Selected client"),
            "session_type": booking.get("session_type"),
            "status": state,
            "age_category": "Child" if child_rate else "Adult",
            "hours": hours,
            "hourly_rate": hourly_rate,
            "billing_status": "Billable" if billable else "Not billable",
            "amount": agreed_rate if billable else None,
            "negotiated_rate": agreed_rate if billable else None,
            "amount_paid": paid_amount,
            "balance": session_balance,
            "payment_status": ("Paid" if session_balance == 0 else "Partially paid" if paid_amount else "Unpaid") if billable else "Not billable",
            "notes": booking.get("cancellation_reason") if state in {"cancelled", "late_cancelled_billable", "no_show"} else None
        })
        for payment in session_payments:
            events.append({
                "date": payment.get("payment_date") or "",
                "type": "payment",
                "booking_id": booking.get("id"),
                "reference": payment.get("reference"),
                "description": f"Session payment — {labels.get(state, state)}",
                "client": names.get(booking.get("client_id"), "Selected client"),
                "status": "paid",
                "billing_status": "Payment received",
                "amount": -float(payment.get("amount_paid") or 0),
                "notes": payment.get("notes")
            })

    invoices = await db.invoices.find({
        "client_id": client_id,
        "payer_type": "private_client",
        "billing_period_start": {"$lte": billing_period_end},
        "billing_period_end": {"$gte": billing_period_start},
        "status": {"$ne": "cancelled"}
    }, {"_id": 0}).to_list(1000)
    for invoice in invoices:
        events.append({
            "date": str(invoice.get("created_at") or invoice.get("billing_period_end") or "")[:10],
            "type": "invoice",
            "reference": invoice.get("invoice_number"),
            "description": f"Invoice {invoice.get('invoice_number', '')}",
            "client": "Account",
            "status": invoice.get("status"),
            "billing_status": str(invoice.get("status", "")).replace("_", " ").title(),
            "amount": float(invoice.get("total") or 0),
            "notes": None
        })
        if invoice.get("paid_at") or invoice.get("status") == "paid":
            events.append({
                "date": str(invoice.get("paid_at") or "")[:10],
                "type": "payment",
                "reference": invoice.get("invoice_number"),
                "description": f"Payment received — {invoice.get('invoice_number', '')}",
                "client": "Account",
                "status": "paid",
                "billing_status": "Invoice payment",
                "amount": -float(invoice.get("total") or 0),
                "notes": None
            })

    events.sort(key=lambda event: (event.get("date") or "", 0 if event.get("type") in {"session", "invoice"} else 1))
    invoiced_total = round(sum(float(e.get("amount") or 0) for e in events if e.get("type") == "invoice"), 2)
    account_payments = round(sum(abs(float(e.get("amount") or 0)) for e in events if e.get("type") == "payment" and not e.get("booking_id")), 2)
    session_charges = round(sum(float(e.get("amount") or 0) for e in events if e.get("type") == "session" and e.get("billing_status") == "Billable"), 2)
    session_payments = round(sum(abs(float(e.get("amount") or 0)) for e in events if e.get("type") == "payment" and e.get("booking_id")), 2)
    return {
        "payer_name": " ".join(x for x in [payer.get("first_name"), payer.get("last_name")] if x).strip(),
        "payer_email": payer.get("email"),
        "payer_phone": payer.get("phone"),
        "payer_address": payer.get("billing_address") or payer.get("location"),
        "period_start": billing_period_start,
        "period_end": billing_period_end,
        "currency": "BWP",
        "rate_schedule": {"adult_hourly": 500, "child_hourly": 400, "label": "Private client rates"},
        "selected_clients": [names.get(pid, "Selected client") for pid in patient_ids],
        "events": events,
        "totals": {
            "invoiced": invoiced_total,
            "payments": account_payments,
            "outstanding": round(invoiced_total - account_payments, 2),
            "billable_no_shows": sum(1 for e in events if e.get("type") == "session" and e.get("description") == "No-show session" and e.get("billing_status") == "Billable"),
            "session_charges": session_charges,
            "session_payments": session_payments,
            "session_outstanding": round(max(0.0, session_charges - session_payments), 2)
        }
    }

@invoice_router.post("/invoices", status_code=status.HTTP_201_CREATED)
async def create_draft_invoice(
    request: Request,
    payload: InvoiceCreateRequest,
    user: Dict = Depends(require_admin)
):
    """
    Generate draft corporate invoice from completed uninvoiced sessions.
    """
    db = get_db(request)
    if payload.client_id and not payload.organisation_id:
        invoice, items = await BillingService.create_private_draft_invoice(
            db=db, client_id=payload.client_id, start_date=payload.billing_period_start,
            end_date=payload.billing_period_end, due_date=payload.due_date,
            invoice_notes=payload.invoice_notes, actor_user_id=user.get("user_id"), actor_name=user.get("name"),
            custom_rates=payload.custom_rates, included_client_ids=payload.included_client_ids
        )
    elif payload.organisation_id and not payload.client_id:
        invoice, items = await BillingService.create_draft_invoice(
            db=db, organisation_id=payload.organisation_id, start_date=payload.billing_period_start,
            end_date=payload.billing_period_end, due_date=payload.due_date,
            purchase_order_reference=payload.purchase_order_reference,
            billing_contact_name=payload.billing_contact_name, billing_email=payload.billing_email,
            billing_phone=payload.billing_phone, billing_address=payload.billing_address,
            invoice_notes=payload.invoice_notes, actor_user_id=user.get("user_id"), actor_name=user.get("name")
        )
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provide exactly one of organisation_id or client_id.")
    return {
        # Keep the private payer reference internal; never expose CRM IDs in invoice APIs.
        "invoice": invoice.model_dump(exclude={"client_id"}),
        "items": [it.model_dump() for it in items]
    }

@invoice_router.get("/invoices", response_model=List[Invoice], response_model_exclude={"client_id"})
async def list_invoices(
    request: Request,
    organisation_id: Optional[str] = Query(None),
    client_id: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    search: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    user: Dict = Depends(require_admin)
):
    """
    List all corporate invoices with multi-attribute filtering.
    """
    db = get_db(request)
    query: Dict[str, Any] = {}
    if organisation_id:
        query["organisation_id"] = organisation_id
    if client_id:
        query["client_id"] = client_id
    if status_filter and status_filter.lower() != "all":
        query["status"] = status_filter.lower()
    if start_date:
        query["billing_period_start"] = {"$gte": start_date}
    if end_date:
        query["billing_period_end"] = {"$lte": end_date}
    if search:
        query["$or"] = [
            {"invoice_number": {"$regex": search, "$options": "i"}},
            {"organisation_name": {"$regex": search, "$options": "i"}},
            {"bill_to_details.name": {"$regex": search, "$options": "i"}}
        ]

    docs = await db.invoices.find(query, {"_id": 0}).sort("created_at", -1).to_list(limit)
    return docs

@invoice_router.get("/invoices/{invoice_id}")
async def get_invoice_detail(
    request: Request,
    invoice_id: str,
    user: Dict = Depends(require_admin)
):
    """
    Retrieve full invoice details with aggregate line items.
    """
    db = get_db(request)
    invoice_doc = await db.invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice_doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
    
    items = await db.invoice_items.find({"invoice_id": invoice_id}, {"_id": 0}).to_list(100)
    return {
        "invoice": invoice_doc,
        "items": items
    }

@invoice_router.post("/invoices/{invoice_id}/issue")
async def issue_invoice(
    request: Request,
    invoice_id: str,
    user: Dict = Depends(require_admin)
):
    """
    Transition invoice from draft to issued. Locks amounts and timestamps issued_at.
    """
    db = get_db(request)
    return await BillingService.issue_invoice(
        db, invoice_id, actor_user_id=user.get("user_id"), actor_name=user.get("name")
    )

@invoice_router.post("/invoices/{invoice_id}/pay")
async def mark_invoice_paid(
    request: Request,
    invoice_id: str,
    user: Dict = Depends(require_admin)
):
    """
    Mark issued invoice as paid.
    """
    db = get_db(request)
    return await BillingService.mark_invoice_paid(
        db, invoice_id, actor_user_id=user.get("user_id"), actor_name=user.get("name")
    )

@invoice_router.post("/invoices/{invoice_id}/cancel")
async def cancel_invoice(
    request: Request,
    invoice_id: str,
    payload: InvoiceCancelRequest = InvoiceCancelRequest(),
    user: Dict = Depends(require_admin)
):
    """
    Cancel an invoice and release linked bookings for potential re-invoicing.
    """
    db = get_db(request)
    return await BillingService.cancel_invoice(
        db, invoice_id, reason=payload.reason, actor_user_id=user.get("user_id"), actor_name=user.get("name")
    )

@invoice_router.get("/invoices/{invoice_id}/pdf")
async def download_invoice_pdf(
    request: Request,
    invoice_id: str,
    user: Dict = Depends(require_admin)
):
    """
    Download aggregate corporate PDF invoice for FCA Admin.
    """
    db = get_db(request)
    invoice_doc = await db.invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice_doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")

    items_docs = await db.invoice_items.find({"invoice_id": invoice_id}, {"_id": 0}).to_list(100)
    items = [InvoiceItem(**it) for it in items_docs]
    invoice = Invoice(**invoice_doc)
    org = await db.organisations.find_one({"id": invoice.organisation_id}, {"_id": 0}) if invoice.organisation_id else None

    pdf_bytes = BillingService.generate_invoice_pdf(invoice, items, org)

    await AuditService.log_activity(
        db=db,
        action="invoice_downloaded",
        actor_user_id=user.get("user_id"),
        actor_name=user.get("name"),
        metadata={"invoice_id": invoice_id, "invoice_number": invoice.invoice_number, "caller": "admin"}
    )

    filename = f"FCA_Invoice_{invoice.invoice_number}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )

# ==================== Corporate HR Portal Invoice Endpoints ====================

@invoice_router.get("/hr/invoices")
async def list_hr_invoices(
    request: Request,
    user: Dict = Depends(require_hr_user)
):
    """
    List issued/paid invoices strictly for the HR user's authenticated organisation.
    Draft and cancelled invoices are hidden from HR.
    """
    db = get_db(request)
    org_id = user.get("organisation_id")
    if not org_id and user.get("role") in ["super_admin", "admin"]:
        # Admin inspecting HR view
        org_id = request.query_params.get("organisation_id")

    if not org_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Organisation ID required")

    # HR only sees issued and paid invoices
    docs = await db.invoices.find(
        {"organisation_id": org_id, "status": {"$in": ["issued", "paid"]}},
        {"_id": 0}
    ).sort("created_at", -1).to_list(100)

    # Return safe representation with zero booking linkage
    safe_invoices = []
    for d in docs:
        safe_invoices.append({
            "id": d.get("id"),
            "invoice_number": d.get("invoice_number"),
            "organisation_name": d.get("organisation_name"),
            "billing_period_start": d.get("billing_period_start"),
            "billing_period_end": d.get("billing_period_end"),
            "currency": d.get("currency", "BWP"),
            "total_sessions": d.get("total_sessions"),
            "subtotal": d.get("subtotal"),
            "total": d.get("total"),
            "status": d.get("status"),
            "issued_at": d.get("issued_at"),
            "due_date": d.get("due_date"),
            "paid_at": d.get("paid_at")
        })

    return safe_invoices

@invoice_router.get("/hr/invoices/{invoice_id}/pdf")
async def download_hr_invoice_pdf(
    request: Request,
    invoice_id: str,
    user: Dict = Depends(require_hr_user)
):
    """
    Download aggregate corporate PDF invoice for an authenticated HR user.
    Enforces strict tenant isolation: HR can only download their own organisation's invoices.
    """
    db = get_db(request)
    org_id = user.get("organisation_id")

    invoice_doc = await db.invoices.find_one({"id": invoice_id}, {"_id": 0})
    if not invoice_doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")

    # Strict multi-tenant verification
    if user.get("role") in ["hr_admin", "hr_viewer"]:
        if invoice_doc.get("organisation_id") != org_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. Cannot access invoices belonging to another organisation."
            )
        if invoice_doc.get("status") not in ["issued", "paid"]:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. Only issued or paid invoices are available."
            )

    items_docs = await db.invoice_items.find({"invoice_id": invoice_id}, {"_id": 0}).to_list(100)
    items = [InvoiceItem(**it) for it in items_docs]
    invoice = Invoice(**invoice_doc)
    org = await db.organisations.find_one({"id": invoice.organisation_id}, {"_id": 0})

    pdf_bytes = BillingService.generate_invoice_pdf(invoice, items, org)

    await AuditService.log_activity(
        db=db,
        action="invoice_downloaded",
        actor_user_id=user.get("user_id"),
        actor_name=user.get("name"),
        metadata={"invoice_id": invoice_id, "invoice_number": invoice.invoice_number, "caller": "hr"}
    )

    filename = f"FCA_Corporate_Invoice_{invoice.invoice_number}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )
