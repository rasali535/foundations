import hashlib
import hmac
import os
import logging
from typing import List, Dict, Any, Optional
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Depends, Request, status, Query
from pydantic import BaseModel, Field

from models import (
    Booking, BookingCreateRequest, MultiBookingCreateRequest,
    BookingAssignmentRequest, TherapistBookingDecisionRequest,
    BookingRescheduleRequest, BookingStatusUpdateRequest, now_iso
)
from services.booking_service import BookingService
from services.whatsapp_booking_bot_service import WhatsAppBookingBotService
from services.whatsapp_booking_bot_fast_slots import fast_slot_options
from services.whatsapp_booking_bot_day_flow import install_day_first_flow
from services.whatsapp_notification_resilience import install_whatsapp_retry_wrappers
from services.therapist_service import TherapistService
from services.scheduling_service import SchedulingService
from services.audit_service import AuditService

# Keep slot discovery optimized and present WhatsApp availability as day -> time.
# The existing booking service remains authoritative for conflict checks, CRM writes,
# entitlement validation and notifications.
WhatsAppBookingBotService._slot_options = staticmethod(fast_slot_options)
install_day_first_flow(WhatsAppBookingBotService)
install_whatsapp_retry_wrappers()

booking_router = APIRouter(prefix="/bookings", tags=["Bookings"])


class BookingAmendmentRequest(BaseModel):
    session_type: str = Field(..., pattern="^(individual|couple|family)$")
    reason: str = Field(..., min_length=3, max_length=500)


class BookingTimeEditRequest(BaseModel):
    starts_at: str
    ends_at: str
    reason: str = Field(..., min_length=3, max_length=500)


class WhatsAppInboundMessage(BaseModel):
    sender: str = Field(..., min_length=8, max_length=32)
    text: str = Field(..., min_length=1, max_length=4096)
    message_id: Optional[str] = Field(default=None, max_length=256)


def get_db(request: Request):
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
        "therapist_id": request.session.get("therapist_id"),
    }


def require_super_admin(request: Request):
    user = get_current_user(request)
    if user.get("role") != "super_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super Admin permissions required")
    return user


def require_staff_or_therapist(request: Request):
    user = get_current_user(request)
    allowed = ["super_admin", "admin", "staff", "therapist", "clinical_admin"]
    if user.get("role") not in allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    if user.get("role") == "therapist" and not user.get("therapist_id"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Therapist account is not linked to a therapist profile")
    return user


async def _require_therapist_booking_access(db, booking_id: str, user: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if user.get("role") != "therapist":
        return None
    booking_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    if not booking_doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking_doc.get("therapist_id") != user.get("therapist_id"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access to booking denied")
    return booking_doc


def require_baileys_adapter(request: Request) -> None:
    expected = os.environ.get("WHATSAPP_INBOUND_TOKEN") or os.environ.get("BAILEYS_SERVICE_TOKEN")
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="WhatsApp inbound adapter authentication is not configured",
        )
    supplied = request.headers.get("authorization", "")
    if not hmac.compare_digest(supplied, f"Bearer {expected}"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


@booking_router.post("/whatsapp/inbound")
async def whatsapp_booking_inbound(payload: WhatsAppInboundMessage, request: Request):
    require_baileys_adapter(request)
    db = get_db(request)

    if payload.message_id:
        result = await db.whatsapp_inbound_events.update_one(
            {"message_id": payload.message_id},
            {
                "$setOnInsert": {
                    "message_id": payload.message_id,
                    "sender_hash": hashlib.sha256(payload.sender.encode("utf-8")).hexdigest(),
                    "created_at": now_iso(),
                }
            },
            upsert=True,
        )
        if result.matched_count > 0 and result.upserted_id is None:
            return {"status": "duplicate", "reply": None}

    reply = await WhatsAppBookingBotService.handle_inbound(db, payload.sender, payload.text)
    return {"status": "processed", "reply": reply}




class PublicBookingCreate(BaseModel):
    client_id: str
    session_type: str = "individual"
    session_mode: str
    starts_at: str
    ends_at: Optional[str] = None
    organisation_code: Optional[str] = None
    guardian_client_id: Optional[str] = None
    payer_type: Optional[str] = None


class PublicBookingConfirmation(BaseModel):
    id: str
    session_type: str
    session_mode: str
    starts_at: str
    ends_at: str
    status: str
    location: Optional[str] = None
    assignment_status: str
    therapist_assignment: str = "Your booking request has been received and is awaiting therapist confirmation."


@booking_router.get("/public/availability")
async def public_booking_availability(
    request: Request,
    session_mode: str = Query(...),
    start_date: str = Query(...),
    days_ahead: int = Query(14, ge=1, le=30),
    client_id: Optional[str] = Query(None),
):
    """Public, privacy-safe slot discovery for the post-intake booking step."""
    mode = session_mode.lower()
    if mode not in ("virtual", "in_person"):
        raise HTTPException(status_code=400, detail="Invalid session mode")

    db = get_db(request)
    client_doc = None
    funding_scope = "private"
    if client_id:
        client_doc = await db.crm_clients.find_one({"id": client_id}, {"_id": 0, "organisation_id": 1})
        if client_doc and client_doc.get("organisation_id"):
            funding_scope = "organisation"

    therapists = await TherapistService.list_therapists(db, active_only=True, session_mode=mode)
    available = []
    earliest_booking = datetime.now(timezone.utc) + timedelta(hours=24)
    scheduling_errors = []
    for therapist in therapists:
        try:
            slots = await SchedulingService.get_available_slots(
                db, therapist_id=therapist.id, start_date=start_date, days_ahead=days_ahead,
                session_mode=mode,
                funding_scope=funding_scope,
            )
        except Exception as exc:
            scheduling_errors.append(exc)
            logging.exception(
                "PUBLIC_BOOKING_AVAILABILITY_FAILED therapist_id=%s mode=%s provider=%s",
                therapist.id,
                mode,
                SchedulingService.provider(),
            )
            continue

        for slot in slots:
            if not slot.get("is_available"):
                continue
            try:
                if datetime.fromisoformat(slot["starts_at"].replace("Z", "+00:00")).astimezone(timezone.utc) < earliest_booking:
                    continue
            except Exception:
                continue
            available.append({
                "starts_at": slot["starts_at"],
                "ends_at": slot["ends_at"],
                "date": slot["date"],
                "time_display": slot["time_display"],
            })

    if therapists and len(scheduling_errors) == len(therapists):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Live booking availability is temporarily unavailable. Please try again shortly.",
        )

    # When intake identifies the client, hide sessions within six days of an existing booking.
    if client_id:
        prior = await db.bookings.find({
            "client_id": client_id,
            "status": {"$in": ["pending", "confirmed", "completed", "late_cancelled_billable", "no_show"]},
        }, {"_id": 0, "starts_at": 1}).to_list(1000)
        previous = [datetime.fromisoformat(row["starts_at"].replace("Z", "+00:00")) for row in prior if row.get("starts_at")]
        available = [
            slot for slot in available
            if all(abs((datetime.fromisoformat(slot["starts_at"].replace("Z", "+00:00")) - booked).total_seconds()) >= 6 * 86400
                   for booked in previous)
        ]
    available.sort(key=lambda x: x["starts_at"])
    unique_slots = []
    seen_starts = set()
    for slot in available:
        if slot["starts_at"] in seen_starts:
            continue
        seen_starts.add(slot["starts_at"])
        unique_slots.append(slot)
    return {"session_mode": mode, "funding_scope": funding_scope, "slots": unique_slots}


@booking_router.post("/public", response_model=PublicBookingConfirmation)
async def create_public_booking(payload: PublicBookingCreate, request: Request):
    """Create a booking only for a CRM client produced by the intake workflow."""
    db = get_db(request)
    client = await db.crm_clients.find_one({"id": payload.client_id}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=404, detail="Please complete the intake form before booking.")

    if payload.organisation_code:
        organisation = await db.organisations.find_one(
            {"code": {"$regex": f"^{__import__('re').escape(payload.organisation_code.strip())}$", "$options": "i"}, "status": "active"},
            {"_id": 0},
        )
        if not organisation or client.get("organisation_id") != organisation.get("id"):
            raise HTTPException(status_code=400, detail="Corporate booking link does not match this intake.")
    elif client.get("organisation_id"):
        raise HTTPException(status_code=400, detail="Please use the corporate intake link assigned to your organisation.")

    booking_request = BookingCreateRequest(
        client_id=payload.client_id,
        therapist_id=None,
        session_type=payload.session_type,
        session_mode=payload.session_mode,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        guardian_client_id=payload.guardian_client_id,
        booked_by_client_id=payload.guardian_client_id or payload.client_id,
        payer_type=payload.payer_type,
        send_notifications=False,
        source="website_intake",
    )
    booking, err = await BookingService.create_booking_request(
        db, request=booking_request, actor_id="public_intake", actor_name="Website Intake"
    )
    if err:
        raise HTTPException(status_code=400, detail=err)
    return PublicBookingConfirmation(
        id=booking.id,
        session_type=booking.session_type,
        session_mode=booking.session_mode,
        starts_at=booking.starts_at,
        ends_at=booking.ends_at,
        status=booking.status,
        location=booking.location,
        assignment_status=booking.assignment_status,
    )


@booking_router.post("/{booking_id}/assign", response_model=Booking)
async def assign_booking_therapist(
    booking_id: str,
    payload: BookingAssignmentRequest,
    request: Request,
    user: Dict = Depends(require_super_admin),
):
    db = get_db(request)
    booking, err = await BookingService.assign_therapist(
        db,
        booking_id=booking_id,
        therapist_id=payload.therapist_id,
        actor_id=user.get("user_id"),
        actor_name=user.get("name"),
    )
    if err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
    return booking


@booking_router.post("/{booking_id}/therapist-decision", response_model=Booking)
async def therapist_booking_decision(
    booking_id: str,
    payload: TherapistBookingDecisionRequest,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist),
):
    if user.get("role") != "therapist":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Therapist permissions required")
    db = get_db(request)
    booking, err = await BookingService.therapist_decision(
        db,
        booking_id=booking_id,
        therapist_id=user.get("therapist_id"),
        decision=payload.decision,
        reason=payload.reason,
        request_reschedule=payload.request_reschedule,
        actor_id=user.get("user_id"),
        actor_name=user.get("name"),
    )
    if err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
    return booking


@booking_router.get("")
async def list_bookings(
    request: Request,
    client_id: Optional[str] = Query(None),
    therapist_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    session_type: Optional[str] = Query(None),
    session_mode: Optional[str] = Query(None),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    user: Dict = Depends(require_staff_or_therapist)
):
    db = get_db(request)
    if user.get("role") == "therapist" and user.get("therapist_id"):
        therapist_id = user.get("therapist_id")

    skip = (page - 1) * limit
    bookings, total = await BookingService.list_bookings(
        db,
        client_id=client_id,
        therapist_id=therapist_id,
        status=status,
        session_type=session_type,
        session_mode=session_mode,
        start_date=start_date,
        end_date=end_date,
        skip=skip,
        limit=limit
    )
    return {
        "bookings": bookings,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": (total + limit - 1) // limit if total > 0 else 1
    }


@booking_router.post("", response_model=Booking)
async def create_single_booking(
    payload: BookingCreateRequest,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist)
):
    db = get_db(request)
    if user.get("role") == "therapist":
        payload = payload.model_copy(update={"therapist_id": user.get("therapist_id")})
    booking, err = await BookingService.create_booking(
        db,
        request=payload,
        actor_id=user.get("user_id"),
        actor_name=user.get("name")
    )
    if err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
    return booking


@booking_router.post("/multi")
async def create_multi_booking(
    payload: MultiBookingCreateRequest,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist)
):
    db = get_db(request)
    if user.get("role") == "therapist":
        payload = payload.model_copy(update={"therapist_id": user.get("therapist_id")})
    result, err = await BookingService.create_multi_booking(
        db,
        request=payload,
        actor_id=user.get("user_id"),
        actor_name=user.get("name")
    )
    if err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
    return result


@booking_router.get("/{booking_id}", response_model=Booking)
async def get_booking_details(
    booking_id: str,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist)
):
    db = get_db(request)
    booking_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    if not booking_doc:
        raise HTTPException(status_code=404, detail="Booking not found")

    if (
        user.get("role") == "therapist"
        and user.get("therapist_id")
        and booking_doc.get("therapist_id") != user.get("therapist_id")
    ):
        raise HTTPException(status_code=403, detail="Access to booking denied")

    return Booking(**booking_doc)


@booking_router.patch("/{booking_id}/amend", response_model=Booking)
async def amend_booking_type(
    booking_id: str,
    payload: BookingAmendmentRequest,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist),
):
    """Allow administrators to amend the session type without recreating the booking."""
    if user.get("role") not in ("admin", "super_admin", "clinical_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator permissions required")

    db = get_db(request)
    booking_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    if not booking_doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

    current_type = booking_doc.get("session_type")
    if current_type == payload.session_type:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The booking already has this session type.")
    if booking_doc.get("status") not in ("pending", "confirmed"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only pending or confirmed bookings can be amended.")

    invoice_id = booking_doc.get("active_invoice_id")
    if invoice_id:
        invoice = await db.invoices.find_one({"id": invoice_id}, {"_id": 0, "status": 1, "invoice_number": 1})
        if invoice and invoice.get("status") in ("issued", "paid"):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This booking is locked by an issued or paid invoice. Resolve the invoice before amending the session type.")

    participant_count = len(booking_doc.get("participants") or [])
    result = await db.bookings.update_one(
        {"id": booking_id, "session_type": current_type, "status": {"$in": ["pending", "confirmed"]}},
        {"$set": {"session_type": payload.session_type, "updated_at": now_iso()}},
    )
    if result.modified_count != 1:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="The booking changed while you were editing it. Refresh and try again.")

    updated_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    updated_booking = Booking(**updated_doc)
    await AuditService.log_activity(
        db, action="booking_type_amended", actor_user_id=user.get("user_id"),
        actor_name=user.get("name"), client_id=updated_booking.client_id, booking_id=booking_id,
        metadata={
            "previous_session_type": current_type,
            "new_session_type": payload.session_type,
            "participant_count": participant_count,
            "reason": payload.reason,
        },
    )
    return updated_booking


@booking_router.post("/{booking_id}/reschedule", response_model=Booking)
async def reschedule_booking(
    booking_id: str,
    payload: BookingRescheduleRequest,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist)
):
    db = get_db(request)
    await _require_therapist_booking_access(db, booking_id, user)
    if user.get("role") == "therapist" and payload.therapist_id and payload.therapist_id != user.get("therapist_id"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Therapists cannot transfer bookings to another therapist")
    if user.get("role") == "therapist":
        payload = payload.model_copy(update={"therapist_id": user.get("therapist_id")})
    booking, err = await BookingService.reschedule_booking(
        db,
        booking_id=booking_id,
        request=payload,
        actor_id=user.get("user_id"),
        actor_name=user.get("name")
    )
    if err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
    return booking


@booking_router.patch("/{booking_id}/times", response_model=Booking)
async def edit_booking_times(
    booking_id: str,
    payload: BookingTimeEditRequest,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist),
):
    """Admin-only correction of actual booking start/end times for accurate billing."""
    if user.get("role") not in ("admin", "super_admin", "clinical_admin"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator permissions required")
    try:
        start = datetime.fromisoformat(payload.starts_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(payload.ends_at.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="Start and end times must be valid ISO timestamps")
    if end <= start:
        raise HTTPException(status_code=400, detail="End time must be after start time")
    db = get_db(request)
    booking = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.get("active_invoice_id"):
        invoice = await db.invoices.find_one({"id": booking["active_invoice_id"]}, {"_id": 0, "status": 1})
        if invoice and invoice.get("status") in ("issued", "paid"):
            raise HTTPException(status_code=409, detail="Issued or paid invoice is locked. Cancel or resolve it before editing booking times.")
        if invoice and invoice.get("status") == "draft":
            raise HTTPException(status_code=409, detail="Cancel the draft invoice before editing booking times, then regenerate it.")
    now = now_iso()
    await db.bookings.update_one(
        {"id": booking_id},
        {"$set": {"starts_at": start.isoformat(), "ends_at": end.isoformat(), "updated_at": now,
                  "billing_time_edit_reason": payload.reason,
                  "billing_time_edited_by": user.get("user_id"),
                  "billing_time_edited_at": now}}
    )
    await AuditService.log_activity(
        db=db, action="booking_times_edited", actor_user_id=user.get("user_id"),
        actor_name=user.get("name"),
        metadata={"booking_id": booking_id, "old_starts_at": booking.get("starts_at"),
                  "old_ends_at": booking.get("ends_at"), "new_starts_at": start.isoformat(),
                  "new_ends_at": end.isoformat(), "reason": payload.reason}
    )
    updated = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    return Booking(**updated)


@booking_router.post("/{booking_id}/status", response_model=Booking)
async def update_booking_status(
    booking_id: str,
    payload: BookingStatusUpdateRequest,
    request: Request,
    user: Dict = Depends(require_staff_or_therapist)
):
    db = get_db(request)
    await _require_therapist_booking_access(db, booking_id, user)
    booking, err = await BookingService.update_booking_status(
        db,
        booking_id=booking_id,
        request=payload,
        actor_id=user.get("user_id"),
        actor_name=user.get("name")
    )
    if err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=err)
    return booking
