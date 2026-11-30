import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import List, Dict, Any, Optional, Tuple
from motor.motor_asyncio import AsyncIOMotorDatabase
from models import (
    Booking, BookingBatch, BookingParticipant,
    BookingCreateRequest, MultiBookingCreateRequest,
    BookingAssignmentRequest, TherapistBookingDecisionRequest,
    BookingRescheduleRequest, BookingStatusUpdateRequest,
    CRMClient, now_iso
)
from services.crm_service import CRMService
from services.therapist_service import TherapistService
from services.notification_service import NotificationService
from services.notification_outbox import NotificationOutbox
from services.therapist_notification_service import TherapistNotificationService
from services.audit_service import AuditService
from services.meta_whatsapp_template_service import MetaWhatsAppTemplateService
from services.scheduling_service import SchedulingService
from services.setmore_service import SetmoreService
from services.corporate_entitlement_service import CorporateEntitlementService


def parse_iso(dt_str: str) -> datetime:
    clean = dt_str.replace("Z", "+00:00")
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class BookingService:
    @staticmethod
    async def check_corporate_entitlement(
        db: AsyncIOMotorDatabase,
        client: CRMClient,
        starts_at: str,
    ) -> Tuple[bool, Optional[str]]:
        """Enforce corporate monthly + once-per-week rules for one slot."""
        if not getattr(client, "organisation_id", None):
            return True, None
        return await CorporateEntitlementService.validate_slot(db, client, starts_at)

    # ==================== Conflict / Double-Booking Validator ====================
    @staticmethod
    async def check_therapist_conflict(
        db: AsyncIOMotorDatabase,
        therapist_id: str,
        starts_at_str: str,
        ends_at_str: str,
        exclude_booking_id: Optional[str] = None
    ) -> Tuple[bool, Optional[str]]:
        """
        Validates whether a therapist is available for the given time slot.
        Returns (has_conflict: bool, conflict_reason: Optional[str])
        """
        try:
            req_start = parse_iso(starts_at_str)
            req_end = parse_iso(ends_at_str)
        except Exception as e:
            return True, f"Invalid date/time format: {e}"

        if req_end <= req_start:
            return True, "Appointment end time must be after start time."

        from services.slot_reservation_service import SlotReservationService
        pending = await SlotReservationService.busy(db, exclude_booking_id)
        if any(SlotReservationService.overlaps(req_start, req_end, b) for b in pending):
            return True, "This time is reserved by another pending appointment."

        # 1. Check existing active bookings
        query = {
            "therapist_id": therapist_id,
            "status": {"$in": ["confirmed", "pending"]},
            "starts_at": {"$lt": req_end.isoformat()},
            "ends_at": {"$gt": req_start.isoformat()}
        }
        if exclude_booking_id:
            query["id"] = {"$ne": exclude_booking_id}

        existing = await db.bookings.find_one(query, {"_id": 0})
        if existing:
            return True, f"Therapist already has an active appointment scheduled from {existing.get('starts_at')} to {existing.get('ends_at')}."

        # 2. Check therapist blocks / leave
        block_query = {
            "therapist_id": therapist_id,
            "starts_at": {"$lt": req_end.isoformat()},
            "ends_at": {"$gt": req_start.isoformat()}
        }
        existing_block = await db.therapist_blocks.find_one(block_query, {"_id": 0})
        if existing_block:
            reason = existing_block.get("reason") or "Unavailable / On Leave"
            return True, f"Therapist is blocked during this time ({reason})."

        return False, None

    @staticmethod
    async def _dispatch_booking_notifications(
        db: AsyncIOMotorDatabase,
        client: CRMClient,
        therapist: Any,
        bookings: List[Booking],
        booking_batch_id: Optional[str] = None
    ) -> None:
        """
        Dispatch each notification channel independently.

        A failure in email or client WhatsApp must never prevent the assigned therapist
        notification from being attempted. Therapist settings are refreshed immediately
        before dispatch so recently saved WhatsApp settings are used.
        """
        if not bookings:
            return

        try:
            await NotificationService.send_booking_email(
                db, client, bookings, booking_batch_id=booking_batch_id
            )
        except Exception as exc:
            logging.warning("Client booking email dispatch failed: %s", exc.__class__.__name__)

        try:
            await NotificationService.send_booking_whatsapp(
                db, client, bookings, booking_batch_id=booking_batch_id
            )
        except Exception as exc:
            logging.warning("Client booking WhatsApp dispatch failed: %s", exc.__class__.__name__)

        notification_therapist = therapist
        try:
            refreshed = await TherapistService.get_therapist_by_id(db, therapist.id)
            if refreshed:
                notification_therapist = refreshed
        except Exception as exc:
            logging.warning(
                "Could not refresh therapist notification settings for %s: %s",
                getattr(therapist, "id", "unknown"),
                exc.__class__.__name__
            )

        try:
            await TherapistNotificationService.send_booking_whatsapp(
                db,
                notification_therapist,
                client,
                bookings,
                booking_batch_id=booking_batch_id
            )
        except Exception as exc:
            logging.warning(
                "Therapist booking WhatsApp dispatch failed for %s: %s",
                getattr(notification_therapist, "id", "unknown"),
                exc.__class__.__name__
            )

    @staticmethod
    async def _resolve_booking_roles(
        db: AsyncIOMotorDatabase,
        client: CRMClient,
        request: Any,
        starts_at: str,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Resolve patient, guardian, initiator, payer, and Setmore customer roles."""
        if getattr(client, "is_minor", False):
            guardian_id = getattr(request, "guardian_client_id", None) or getattr(client, "primary_guardian_id", None)
            if not guardian_id:
                return None, "Minor appointments require a linked primary guardian."
            guardian = await CRMService.get_client_by_id(db, str(guardian_id))
            if not guardian or guardian.is_minor or guardian.status == "archived":
                return None, "Minor appointments require a valid active adult guardian."

            booked_by_id = getattr(request, "booked_by_client_id", None) or guardian.id
            req_payer_type = getattr(request, "payer_type", None)
            req_org_id = getattr(request, "organisation_id", None) or getattr(client, "organisation_id", None)

            if req_payer_type == "organisation" or (req_payer_type is None and req_org_id):
                if not req_org_id:
                    return None, "Corporate-sponsored child booking requires a valid active organisation."
                org = await db.organisations.find_one({"id": str(req_org_id)}, {"_id": 0})
                eligible, reason, contact = await CorporateEntitlementService.validate_dependant_eligibility(
                    db,
                    organisation=org,
                    guardian_client=guardian,
                    child_dob=client.date_of_birth,
                    reference=starts_at,
                )
                if not eligible:
                    return None, reason or "Child is not eligible for corporate-sponsored counselling."
                return {
                    "guardian_client_id": guardian.id,
                    "booked_by_client_id": booked_by_id,
                    "payer_type": "organisation",
                    "payer_client_id": None,
                    "setmore_customer_client_id": guardian.id,
                    "organisation_id": org["id"],
                    "organisation_name": org.get("name"),
                    "organisation_contact_id": contact["id"],
                }, None

            payer_client_id = (
                getattr(request, "payer_client_id", None)
                or getattr(client, "billing_client_id", None)
                or guardian.id
            )
            return {
                "guardian_client_id": guardian.id,
                "booked_by_client_id": booked_by_id,
                "payer_type": "private_client",
                "payer_client_id": payer_client_id,
                "setmore_customer_client_id": guardian.id,
                "organisation_id": None,
                "organisation_name": None,
                "organisation_contact_id": None,
            }, None

        # Adult flow — preserves exact existing attribution
        org_id = getattr(client, "organisation_id", None)
        return {
            "guardian_client_id": None,
            "booked_by_client_id": getattr(request, "booked_by_client_id", None) or client.id,
            "payer_type": "organisation" if org_id else "private_client",
            "payer_client_id": None if org_id else (getattr(client, "billing_client_id", None) or client.id),
            "setmore_customer_client_id": client.id,
            "organisation_id": org_id,
            "organisation_name": getattr(client, "organisation_name", None),
            "organisation_contact_id": getattr(client, "organisation_contact_id", None),
        }, None

    # ==================== Pending Booking Request Workflow ====================
    @staticmethod
    async def create_booking_request(
        db: AsyncIOMotorDatabase,
        request: BookingCreateRequest,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None,
    ) -> Tuple[Optional[Booking], Optional[str]]:
        """Store a client-selected slot as pending until a therapist accepts it."""
        client = await CRMService.get_client_by_id(db, request.client_id) if request.client_id else None
        if not client:
            return None, "A valid intake client is required before requesting an appointment."

        session_type = request.session_type.lower()
        session_mode = request.session_mode.lower()
        if session_type not in {"individual", "couple", "family"}:
            return None, "Invalid session type."
        if session_mode not in {"in_person", "virtual"}:
            return None, "Invalid session mode."

        try:
            start_dt = parse_iso(request.starts_at)
            end_dt = parse_iso(request.ends_at) if request.ends_at else start_dt + timedelta(minutes=60)
        except Exception as exc:
            return None, f"Invalid start/end timestamps: {exc}"
        if end_dt <= start_dt:
            return None, "Appointment end time must be after start time."
        # Clients booking through the public portal or WhatsApp must give 24 hours' notice.
        # Leave internal staff-created / historical bookings and therapist workflows unchanged.
        if start_dt < datetime.now(timezone.utc) + timedelta(hours=24):
            return None, "Please book your session at least 24 hours in advance (CAT)."

        starts_at_iso = start_dt.isoformat()
        ends_at_iso = end_dt.isoformat()
        # Self-service interval restriction applies to all client types.
        # Count pending and completed/non-cancelled sessions, in either direction.
        lower = (start_dt - timedelta(days=6)).isoformat()
        upper = (start_dt + timedelta(days=6)).isoformat()
        near_session = await db.bookings.find_one({
            "client_id": client.id,
            "starts_at": {"$gt": lower, "$lt": upper},
            "status": {"$in": ["pending", "confirmed", "completed", "late_cancelled_billable", "no_show"]},
        }, {"_id": 0, "id": 1})
        if near_session:
            return None, "Please allow at least 6 full days (144 hours) between your counselling sessions."
        entitlement_ok, entitlement_error = await BookingService.check_corporate_entitlement(
            db, client, starts_at_iso
        )
        if not entitlement_ok:
            return None, entitlement_error

        duplicate = await db.bookings.find_one(
            {
                "client_id": client.id,
                "starts_at": starts_at_iso,
                "status": {"$in": ["pending", "confirmed"]},
            },
            {"_id": 0, "id": 1},
        )
        if duplicate:
            return None, "You already have an active booking request for this time."

        participants = [
            BookingParticipant(
                client_id=client.id,
                name=f"{client.first_name} {client.last_name}".strip(),
                email=client.email,
                phone=client.phone,
                participant_role="primary_client",
                created_at=now_iso(),
            )
        ]
        for item in request.participants:
            participants.append(
                BookingParticipant(
                    name=item.get("name", "Participant"),
                    email=item.get("email"),
                    phone=item.get("phone"),
                    participant_role=item.get(
                        "participant_role",
                        "partner" if session_type == "couple" else "family_member",
                    ),
                    created_at=now_iso(),
                )
            )

        roles, role_error = await BookingService._resolve_booking_roles(
            db, client, request, starts_at_iso
        )
        if role_error or not roles:
            return None, role_error or "Unable to resolve booking roles."

        booking = Booking(
            client_id=client.id,
            client_number=client.client_number,
            client_name=f"{client.first_name} {client.last_name}".strip(),
            client_email=client.email,
            client_phone=client.phone,
            guardian_client_id=roles["guardian_client_id"],
            booked_by_client_id=roles["booked_by_client_id"],
            payer_type=roles["payer_type"],
            payer_client_id=roles["payer_client_id"],
            setmore_customer_client_id=roles["setmore_customer_client_id"],
            organisation_id=roles["organisation_id"],
            organisation_name=roles["organisation_name"],
            organisation_contact_id=roles["organisation_contact_id"],
            organisation_attribution_source="current_client_link" if roles["organisation_id"] else None,
            organisation_attributed_at=now_iso() if roles["organisation_id"] else None,
            organisation_attributed_by=actor_id if roles["organisation_id"] else None,
            therapist_id=None,
            therapist_name=None,
            assignment_status="awaiting_assignment",
            session_type=session_type,
            session_mode=session_mode,
            starts_at=starts_at_iso,
            ends_at=ends_at_iso,
            status="pending",
            location=request.location,
            participants=participants,
            notes=request.notes,
            created_at=now_iso(),
            updated_at=now_iso(),
        )
        for participant in booking.participants:
            participant.booking_id = booking.id

        from services.slot_reservation_service import SlotReservationService, SlotUnavailable
        try:
            async with SlotReservationService.hold(db, booking.id, booking.starts_at, booking.ends_at):
                await db.bookings.insert_one(booking.model_dump())
        except SlotUnavailable as exc:
            return None, str(exc)
        await AuditService.log_activity(
            db,
            action="booking_request_received",
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=client.id,
            booking_id=booking.id,
            metadata={
                "session_type": session_type,
                "session_mode": session_mode,
                "starts_at": starts_at_iso,
                "source": request.source,
                "assignment_status": "awaiting_assignment",
            },
        )
        await NotificationOutbox.admin_alert(
            db, "admin_booking_pending", booking.id, booking.client_id,
            booking_id=booking.id, url="/admin/bookings",
        )
        return booking, None

    @staticmethod
    async def assign_therapist(
        db: AsyncIOMotorDatabase,
        booking_id: str,
        therapist_id: str,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None,
    ) -> Tuple[Optional[Booking], Optional[str]]:
        booking_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        if not booking_doc:
            return None, "Booking request not found."
        if booking_doc.get("status") != "pending":
            return None, "Only pending booking requests can be assigned."
        if booking_doc.get("assignment_status") not in ("awaiting_assignment", "declined"):
            return None, "This booking is already assigned or awaiting a therapist response."

        therapist, err = await TherapistService.validate_and_route_therapist(
            db,
            session_mode=booking_doc.get("session_mode"),
            therapist_id=therapist_id,
        )
        if err or not therapist:
            return None, err or "The selected therapist is not available for this session mode."

        has_conflict, conflict_error = await BookingService.check_therapist_conflict(
            db,
            therapist.id,
            booking_doc["starts_at"],
            booking_doc["ends_at"],
            exclude_booking_id=booking_id,
        )
        if has_conflict:
            return None, conflict_error

        client = await CRMService.get_client_by_id(db, booking_doc["client_id"])
        if not client:
            return None, "Client record not found."

        funding_scope = "organisation" if getattr(client, "organisation_id", None) else "private"
        if SchedulingService.provider() == "setmore":
            try:
                target_start = parse_iso(booking_doc["starts_at"])
                slots = await SchedulingService.get_available_slots(
                    db,
                    therapist_id=therapist.id,
                    start_date=target_start.date().isoformat(),
                    days_ahead=1,
                    session_type=booking_doc.get("session_type") or "individual",
                    session_mode=booking_doc.get("session_mode") or "virtual",
                    funding_scope=funding_scope,
                    exclude_booking_id=booking_id,
                )
                exact_available = any(
                    slot.get("is_available")
                    and parse_iso(slot.get("starts_at", "")).isoformat() == target_start.isoformat()
                    for slot in slots
                    if slot.get("starts_at")
                )
                if not exact_available:
                    return None, "That therapist is not available for the requested time."
            except Exception as exc:
                logging.warning(
                    "Booking assignment availability check failed booking_id=%s therapist_id=%s error=%s",
                    booking_id,
                    therapist.id,
                    exc.__class__.__name__,
                )
                return None, "Live therapist availability could not be verified. Please try again."

        assigned_at = now_iso()
        update = {
            "therapist_id": therapist.id,
            "therapist_name": therapist.name,
            "assignment_status": "awaiting_acceptance",
            "assigned_at": assigned_at,
            "assigned_by": actor_id or actor_name,
            "therapist_response_at": None,
            "therapist_decline_reason": None,
            "reschedule_request_id": None,
            "updated_at": assigned_at,
        }
        claimed = await db.bookings.update_one({
            "id": booking_id, "status": "pending",
            "assignment_status": booking_doc.get("assignment_status"),
            "updated_at": booking_doc.get("updated_at"),
        }, {"$set": update})
        if not claimed.modified_count:
            return None, "Another administrator updated this booking. Refresh before assigning."
        updated_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        booking = Booking(**updated_doc)

        try:
            await TherapistNotificationService.send_booking_whatsapp(
                db, therapist, client, [booking]
            )
        except Exception as exc:
            logging.warning(
                "Therapist assignment notification failed booking_id=%s error=%s",
                booking_id,
                exc.__class__.__name__,
            )

        await AuditService.log_activity(
            db,
            action="booking_therapist_assigned",
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=booking.client_id,
            booking_id=booking.id,
            metadata={
                "therapist_id": therapist.id,
                "assignment_status": "awaiting_acceptance",
            },
        )
        return booking, None

    @staticmethod
    async def therapist_decision(
        db: AsyncIOMotorDatabase,
        booking_id: str,
        therapist_id: str,
        decision: str,
        reason: Optional[str] = None,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None,
        request_reschedule: bool = False,
    ) -> Tuple[Optional[Booking], Optional[str]]:
        booking_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        if not booking_doc:
            return None, "Booking request not found."
        if booking_doc.get("status") != "pending":
            return None, "This booking request is no longer awaiting confirmation."
        if booking_doc.get("therapist_id") != therapist_id:
            return None, "This booking request is not assigned to this therapist."
        if booking_doc.get("assignment_status") != "awaiting_acceptance":
            return None, "This assignment is not awaiting a therapist response."

        normalized = (decision or "").strip().lower()
        if normalized not in {"accept", "decline"}:
            return None, "Decision must be accept or decline."

        response_at = now_iso()
        if normalized == "decline":
            result = await db.bookings.update_one(
                {"id": booking_id, "status": "pending", "therapist_id": therapist_id,
                 "assignment_status": "awaiting_acceptance"},
                {"$set": {
                    "therapist_id": None,
                    "therapist_name": None,
                    "assignment_status": "declined",
                    "therapist_response_at": response_at,
                    "therapist_decline_reason": (reason or "").strip() or None,
                    "declined_by_therapist_id": therapist_id,
                    "updated_at": response_at,
                }},
            )
            if not result.modified_count:
                return None, "This assignment has already changed. Refresh and try again."
            updated_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
            booking = Booking(**updated_doc)
            await AuditService.log_activity(
                db,
                action="booking_therapist_declined",
                actor_user_id=actor_id,
                actor_name=actor_name,
                client_id=booking.client_id,
                booking_id=booking.id,
                metadata={"therapist_id": therapist_id, "reason": (reason or "").strip() or None},
            )
            await NotificationOutbox.admin_alert(
                db, "admin_booking_declined", f"{booking.id}:{response_at}", booking.client_id,
                booking_id=booking.id, url="/admin/bookings",
            )
            if request_reschedule:
                from services.client_reschedule_service import ClientRescheduleService
                return await ClientRescheduleService.request(db, booking_id, therapist_id)
            return booking, None

        therapist = await TherapistService.get_therapist_by_id(db, therapist_id)
        if not therapist:
            return None, "Therapist record not found."
        has_conflict, conflict_error = await BookingService.check_therapist_conflict(
            db,
            therapist_id,
            booking_doc["starts_at"],
            booking_doc["ends_at"],
            exclude_booking_id=booking_id,
        )
        if has_conflict:
            return None, conflict_error

        client = await CRMService.get_client_by_id(db, booking_doc["client_id"])
        if not client:
            return None, "Client record not found."

        funding_scope = "organisation" if getattr(client, "organisation_id", None) else "private"
        if SchedulingService.provider() == "setmore":
            try:
                target_start = parse_iso(booking_doc["starts_at"])
                slots = await SchedulingService.get_available_slots(
                    db,
                    therapist_id=therapist_id,
                    start_date=target_start.date().isoformat(),
                    days_ahead=1,
                    session_type=booking_doc.get("session_type") or "individual",
                    session_mode=booking_doc.get("session_mode") or "virtual",
                    funding_scope=funding_scope,
                    exclude_booking_id=booking_id,
                )
                exact_available = any(
                    slot.get("is_available")
                    and parse_iso(slot.get("starts_at", "")).isoformat() == target_start.isoformat()
                    for slot in slots
                    if slot.get("starts_at")
                )
                if not exact_available:
                    return None, "The requested time is no longer available. Ask FCA to reassign or reschedule it."
            except Exception:
                return None, "Live availability could not be verified. Please try again."

        location = booking_doc.get("location") or (
            therapist.default_location if booking_doc.get("session_mode") == "in_person" else None
        )
        virtual_link = booking_doc.get("virtual_meeting_link") or (
            therapist.virtual_meeting_link_template if booking_doc.get("session_mode") == "virtual" else None
        )
        booking_for_sync = Booking(**{
            **booking_doc,
            "location": location,
            "virtual_meeting_link": virtual_link,
        })

        sync_fields = {}
        if SchedulingService.provider() == "setmore":
            try:
                sync = await SetmoreService.create_appointment_for_booking(db, booking_for_sync, client)
                sync_fields = {
                    "setmore_appointment_id": sync["appointment_id"],
                    "setmore_staff_key": sync["staff_key"],
                    "setmore_service_key": sync["service_key"],
                    "setmore_customer_key": sync["customer_key"],
                    "setmore_sync_status": "synced",
                    "setmore_synced_at": now_iso(),
                    "setmore_sync_error": None,
                }
            except Exception as exc:
                logging.error(
                    "Setmore acceptance sync failed booking_id=%s error=%s",
                    booking_id,
                    exc.__class__.__name__,
                )
                return None, "Setmore could not confirm this appointment. Please ask FCA to review the booking."

        final_fields = {
            "status": "confirmed",
            "assignment_status": "accepted",
            "therapist_response_at": response_at,
            "location": location,
            "virtual_meeting_link": virtual_link,
            "updated_at": now_iso(),
            **sync_fields,
        }
        await db.bookings.update_one({"id": booking_id}, {"$set": final_fields})
        from services.slot_reservation_service import SlotReservationService
        await SlotReservationService.release(db, booking_id)
        updated_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        booking = Booking(**updated_doc)

        try:
            await NotificationService.send_booking_email(db, client, [booking])
        except Exception as exc:
            logging.warning("Accepted booking email failed booking_id=%s error=%s", booking_id, exc.__class__.__name__)
        try:
            await NotificationService.send_booking_whatsapp(db, client, [booking])
        except Exception as exc:
            logging.warning("Accepted booking WhatsApp failed booking_id=%s error=%s", booking_id, exc.__class__.__name__)

        await AuditService.log_activity(
            db,
            action="booking_therapist_accepted",
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=booking.client_id,
            booking_id=booking.id,
            metadata={
                "therapist_id": therapist_id,
                "status": "confirmed",
                "assignment_status": "accepted",
            },
        )
        return booking, None

    # ==================== Single Booking Creation ====================
    @staticmethod
    async def create_booking(
        db: AsyncIOMotorDatabase,
        request: BookingCreateRequest,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Tuple[Optional[Booking], Optional[str]]:
        """
        Creates a single appointment with validation, conflict protection, and notifications.
        """
        # 1. Resolve or Create CRM Client
        client = None
        if request.client_id:
            client = await CRMService.get_client_by_id(db, request.client_id)
        if not client:
            if not request.client_first_name or not request.client_email:
                return None, "Client information (ID or first_name + email) is required."
            client_dict = {
                "first_name": request.client_first_name,
                "last_name": request.client_last_name or "",
                "email": request.client_email,
                "phone": request.client_phone or "",
            }
            client, _ = await CRMService.find_or_create_client(db, client_dict, actor_id=actor_id, actor_name=actor_name)

        # Corporate entitlement is validated after the requested start time is parsed.

        # 2. Validate Session Type and Session Mode
        valid_types = ["individual", "couple", "family"]
        if request.session_type.lower() not in valid_types:
            return None, f"Invalid session_type '{request.session_type}'. Must be one of {valid_types}."

        valid_modes = ["in_person", "virtual"]
        if request.session_mode.lower() not in valid_modes:
            return None, f"Invalid session_mode '{request.session_mode}'. Must be one of {valid_modes}."

        session_type = request.session_type.lower()
        session_mode = request.session_mode.lower()

        # 3. Route & Validate Therapist
        therapist, err = await TherapistService.validate_and_route_therapist(
            db, session_mode=session_mode, therapist_id=request.therapist_id
        )
        if err or not therapist:
            return None, err or "Failed to assign a compatible therapist."

        # 4. Resolve Starts/Ends At
        try:
            start_dt = parse_iso(request.starts_at)
            if request.ends_at:
                end_dt = parse_iso(request.ends_at)
            else:
                slot_duration = therapist.slot_duration_minutes or 60
                end_dt = start_dt + timedelta(minutes=slot_duration)
        except Exception as e:
            return None, f"Invalid start/end timestamps: {e}"

        starts_at_iso = start_dt.isoformat()
        ends_at_iso = end_dt.isoformat()

        entitlement_ok, entitlement_error = await BookingService.check_corporate_entitlement(
            db, client, starts_at_iso
        )
        if not entitlement_ok:
            return None, entitlement_error

        # 5. Check Double-Booking Conflict
        has_conflict, conflict_msg = await BookingService.check_therapist_conflict(
            db, therapist.id, starts_at_iso, ends_at_iso
        )
        if has_conflict:
            return None, conflict_msg

        # 6. Build Location & Meeting Link
        location = request.location or (therapist.default_location if session_mode == "in_person" else None)
        virtual_link = request.virtual_meeting_link or (therapist.virtual_meeting_link_template if session_mode == "virtual" else None)

        # 7. Build Participants
        participants_list: List[BookingParticipant] = []
        primary_part = BookingParticipant(
            client_id=client.id,
            name=f"{client.first_name} {client.last_name}".strip(),
            email=client.email,
            phone=client.phone,
            participant_role="primary_client",
            created_at=now_iso()
        )
        participants_list.append(primary_part)

        for p in request.participants:
            part_obj = BookingParticipant(
                name=p.get("name", "Participant"),
                email=p.get("email"),
                phone=p.get("phone"),
                participant_role=p.get("participant_role", "partner" if session_type == "couple" else "family_member"),
                created_at=now_iso()
            )
            participants_list.append(part_obj)

        # 8. Create Booking Record
        roles, role_error = await BookingService._resolve_booking_roles(
            db, client, request, starts_at_iso
        )
        if role_error or not roles:
            return None, role_error or "Unable to resolve booking roles."

        booking = Booking(
            client_id=client.id,
            client_number=client.client_number,
            client_name=f"{client.first_name} {client.last_name}".strip(),
            client_email=client.email,
            client_phone=client.phone,
            guardian_client_id=roles["guardian_client_id"],
            booked_by_client_id=roles["booked_by_client_id"],
            payer_type=roles["payer_type"],
            payer_client_id=roles["payer_client_id"],
            setmore_customer_client_id=roles["setmore_customer_client_id"],
            organisation_id=roles["organisation_id"],
            organisation_name=roles["organisation_name"],
            organisation_contact_id=roles["organisation_contact_id"],
            organisation_attribution_source="current_client_link" if roles["organisation_id"] else None,
            organisation_attributed_at=now_iso() if roles["organisation_id"] else None,
            organisation_attributed_by=actor_id if roles["organisation_id"] else None,
            therapist_id=therapist.id,
            therapist_name=therapist.name,
            assignment_status="accepted",
            assigned_at=now_iso(),
            therapist_response_at=now_iso(),
            session_type=session_type,
            session_mode=session_mode,
            starts_at=starts_at_iso,
            ends_at=ends_at_iso,
            status="confirmed",
            location=location,
            virtual_meeting_link=virtual_link,
            participants=participants_list,
            notes=request.notes,
            created_at=now_iso(),
            updated_at=now_iso()
        )

        for p in booking.participants:
            p.booking_id = booking.id

        await db.bookings.insert_one(booking.model_dump())

        # Setmore is the calendar/availability authority when enabled. A booking is
        # not considered confirmed to the client unless it is also created there.
        if SchedulingService.provider() == "setmore":
            try:
                sync = await SetmoreService.create_appointment_for_booking(db, booking, client)
                booking.setmore_appointment_id = sync["appointment_id"]
                booking.setmore_staff_key = sync["staff_key"]
                booking.setmore_service_key = sync["service_key"]
                booking.setmore_customer_key = sync["customer_key"]
                booking.setmore_sync_status = "synced"
                booking.setmore_synced_at = now_iso()
            except Exception as exc:
                await db.bookings.delete_one({"id": booking.id})
                logging.error(
                    "Setmore booking sync failed booking_id=%s error=%s",
                    booking.id,
                    exc.__class__.__name__,
                )
                return None, "Setmore could not confirm this appointment. Please choose another available time or contact FCA."

        # 9. Audit Log
        await AuditService.log_activity(
            db,
            action="booking_created",
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=client.id,
            booking_id=booking.id,
            metadata={
                "session_type": session_type,
                "session_mode": session_mode,
                "therapist_id": therapist.id,
                "therapist_name": therapist.name,
                "starts_at": starts_at_iso,
                "source": request.source
            }
        )

        # 10. Notifications
        if request.send_notifications:
            await BookingService._dispatch_booking_notifications(
                db, client, therapist, [booking]
            )

        return booking, None

    # ==================== Multi-Booking / Batch Creation ====================
    @staticmethod
    async def create_multi_booking(
        db: AsyncIOMotorDatabase,
        request: MultiBookingCreateRequest,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """
        Creates multiple bookings in one batch (e.g. 4 monthly sessions).
        Atomically validates all slots first. Rejects if any slot is conflicted.
        """
        if not request.slots or len(request.slots) == 0:
            return None, "At least one slot must be provided for multi-booking."

        # 1. Resolve Client
        client = None
        if request.client_id:
            client = await CRMService.get_client_by_id(db, request.client_id)
        if not client:
            if not request.client_first_name or not request.client_email:
                return None, "Client information is required for multi-booking."
            client_dict = {
                "first_name": request.client_first_name,
                "last_name": request.client_last_name or "",
                "email": request.client_email,
                "phone": request.client_phone or "",
            }
            client, _ = await CRMService.find_or_create_client(db, client_dict, actor_id=actor_id, actor_name=actor_name)

        session_type = request.session_type.lower()
        session_mode = request.session_mode.lower()

        # Corporate multi-booking entitlement is validated per slot below.

        # 2. Route & Validate Therapist
        therapist, err = await TherapistService.validate_and_route_therapist(
            db, session_mode=session_mode, therapist_id=request.therapist_id
        )
        if err or not therapist:
            return None, err or "Failed to assign a compatible therapist."

        # 3. Pre-validate All Slots for conflicts and corporate monthly/weekly rules.
        slot_duration = therapist.slot_duration_minutes or 60
        validated_slots: List[Tuple[str, str, Optional[str]]] = []
        corporate_months = set()
        corporate_weeks = set()

        for idx, s in enumerate(request.slots, 1):
            try:
                s_dt = parse_iso(s.starts_at)
                e_dt = parse_iso(s.ends_at) if s.ends_at else (s_dt + timedelta(minutes=slot_duration))
            except Exception as e:
                return None, f"Slot #{idx} has invalid timestamp: {e}"

            s_iso = s_dt.isoformat()
            e_iso = e_dt.isoformat()

            # Reject closely spaced appointments within the same multi-booking batch.
            if any(abs((s_dt - parse_iso(previous_start)).total_seconds()) < 6 * 86400
                   for previous_start, _, _ in validated_slots):
                return None, "Each booked session must be at least 6 full days (144 hours) apart."

            if getattr(client, "organisation_id", None):
                month_key = CorporateEntitlementService.month_key(s_iso)
                week_start, _ = CorporateEntitlementService.week_bounds_utc(s_iso)
                corporate_months.add(month_key)
                if week_start in corporate_weeks:
                    return None, "Corporate multi-booking allows only one counselling session per calendar week."
                corporate_weeks.add(week_start)

                entitlement_ok, entitlement_error = await BookingService.check_corporate_entitlement(
                    db, client, s_iso
                )
                if not entitlement_ok:
                    return None, entitlement_error

            has_conflict, conflict_msg = await BookingService.check_therapist_conflict(
                db, therapist.id, s_iso, e_iso
            )
            if has_conflict:
                local_start = parse_iso(s.starts_at).astimezone(ZoneInfo("Africa/Gaborone"))
                return None, f"Slot #{idx} ({local_start.strftime('%Y-%m-%d %H:%M CAT')}) cannot be booked: {conflict_msg}"

            validated_slots.append((s_iso, e_iso, s.notes))

        if getattr(client, "organisation_id", None):
            if len(corporate_months) > 1:
                return None, "Corporate monthly booking must stay within one calendar month."
            reference = validated_slots[0][0]
            entitlement = await CorporateEntitlementService.remaining_for_client(db, client, reference=reference)
            if entitlement and len(validated_slots) > entitlement["remaining"]:
                return None, (
                    f"Only {entitlement['remaining']} corporate session(s) remain for {entitlement['month']}."
                )

        # 4. Create Booking Batch Record
        batch = BookingBatch(
            client_id=client.id,
            client_number=client.client_number,
            source=request.source,
            created_by=actor_id,
            total_slots=len(validated_slots),
            notes=request.notes,
            created_at=now_iso()
        )
        await db.booking_batches.insert_one(batch.model_dump())

        # 5. Create Individual Independent Booking Records
        created_bookings: List[Booking] = []
        location = request.location or (therapist.default_location if session_mode == "in_person" else None)
        virtual_link = request.virtual_meeting_link or (therapist.virtual_meeting_link_template if session_mode == "virtual" else None)

        for (s_iso, e_iso, slot_note) in validated_slots:
            participants_list: List[BookingParticipant] = []
            primary_part = BookingParticipant(
                client_id=client.id,
                name=f"{client.first_name} {client.last_name}".strip(),
                email=client.email,
                phone=client.phone,
                participant_role="primary_client",
                created_at=now_iso()
            )
            participants_list.append(primary_part)

            for p in request.participants:
                part_obj = BookingParticipant(
                    name=p.get("name", "Participant"),
                    email=p.get("email"),
                    phone=p.get("phone"),
                    participant_role=p.get("participant_role", "partner" if session_type == "couple" else "family_member"),
                    created_at=now_iso()
                )
                participants_list.append(part_obj)

            booking = Booking(
                booking_batch_id=batch.id,
                client_id=client.id,
                client_number=client.client_number,
                client_name=f"{client.first_name} {client.last_name}".strip(),
                client_email=client.email,
                client_phone=client.phone,
            organisation_id=getattr(client, "organisation_id", None),
            organisation_name=getattr(client, "organisation_name", None),
            organisation_contact_id=getattr(client, "organisation_contact_id", None),
            organisation_attribution_source="current_client_link" if getattr(client, "organisation_id", None) else None,
            organisation_attributed_at=now_iso() if getattr(client, "organisation_id", None) else None,
            organisation_attributed_by=actor_id if getattr(client, "organisation_id", None) else None,
                therapist_id=therapist.id,
                therapist_name=therapist.name,
                assignment_status="accepted",
                assigned_at=now_iso(),
                therapist_response_at=now_iso(),
                session_type=session_type,
                session_mode=session_mode,
                starts_at=s_iso,
                ends_at=e_iso,
                status="confirmed",
                location=location,
                virtual_meeting_link=virtual_link,
                participants=participants_list,
                notes=slot_note or request.notes,
                created_at=now_iso(),
                updated_at=now_iso()
            )

            for p in booking.participants:
                p.booking_id = booking.id

            await db.bookings.insert_one(booking.model_dump())

            if SchedulingService.provider() == "setmore":
                try:
                    sync = await SetmoreService.create_appointment_for_booking(db, booking, client)
                    booking.setmore_appointment_id = sync["appointment_id"]
                    booking.setmore_staff_key = sync["staff_key"]
                    booking.setmore_service_key = sync["service_key"]
                    booking.setmore_customer_key = sync["customer_key"]
                    booking.setmore_sync_status = "synced"
                    booking.setmore_synced_at = now_iso()
                except Exception as exc:
                    await db.bookings.delete_one({"id": booking.id})
                    logging.error(
                        "Setmore multi-booking sync failed batch_id=%s booking_id=%s error=%s",
                        batch.id,
                        booking.id,
                        exc.__class__.__name__,
                    )
                    await db.booking_batches.update_one(
                        {"id": batch.id},
                        {"$set": {
                            "total_slots": len(created_bookings),
                            "sync_warning": "setmore_partial_failure",
                            "updated_at": now_iso(),
                        }}
                    )
                    if not created_bookings:
                        await db.booking_batches.delete_one({"id": batch.id})
                        return None, "Setmore could not confirm the monthly booking plan. Please choose fresh availability."
                    break

            created_bookings.append(booking)

            await AuditService.log_activity(
                db,
                action="booking_created",
                actor_user_id=actor_id,
                actor_name=actor_name,
                client_id=client.id,
                booking_id=booking.id,
                booking_batch_id=batch.id,
                metadata={
                    "batch_id": batch.id,
                    "session_type": session_type,
                    "session_mode": session_mode,
                    "starts_at": s_iso
                }
            )

        # 6. Dispatch Consolidated Notification
        if request.send_notifications:
            await BookingService._dispatch_booking_notifications(
                db,
                client,
                therapist,
                created_bookings,
                booking_batch_id=batch.id
            )

        await db.booking_batches.update_one(
            {"id": batch.id},
            {"$set": {"total_slots": len(created_bookings), "updated_at": now_iso()}}
        )
        return {
            "batch_id": batch.id,
            "total_created": len(created_bookings),
            "requested_total": len(validated_slots),
            "partial": len(created_bookings) != len(validated_slots),
            "bookings": created_bookings,
            "client_id": client.id,
            "client_number": client.client_number
        }, None

    # ==================== Lifecycle: Reschedule, Status Update, Query ====================
    @staticmethod
    async def reschedule_booking(
        db: AsyncIOMotorDatabase,
        booking_id: str,
        request: BookingRescheduleRequest,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Tuple[Optional[Booking], Optional[str]]:
        booking_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        if not booking_doc:
            return None, "Booking not found."

        current_booking = Booking(**booking_doc)
        therapist_id = request.therapist_id or current_booking.therapist_id
        therapist = await TherapistService.get_therapist_by_id(db, therapist_id)
        if not therapist:
            return None, "Therapist not found."

        try:
            new_start_dt = parse_iso(request.new_starts_at)
            if request.new_ends_at:
                new_end_dt = parse_iso(request.new_ends_at)
            else:
                slot_duration = therapist.slot_duration_minutes or 60
                new_end_dt = new_start_dt + timedelta(minutes=slot_duration)
        except Exception as e:
            return None, f"Invalid reschedule timestamp: {e}"

        new_starts_at_iso = new_start_dt.isoformat()
        new_ends_at_iso = new_end_dt.isoformat()

        has_conflict, conflict_msg = await BookingService.check_therapist_conflict(
            db, therapist.id, new_starts_at_iso, new_ends_at_iso, exclude_booking_id=booking_id
        )
        if has_conflict:
            return None, f"Cannot reschedule to requested time: {conflict_msg}"

        update_fields = {
            "starts_at": new_starts_at_iso,
            "ends_at": new_ends_at_iso,
            "therapist_id": therapist.id,
            "therapist_name": therapist.name,
            "status": "confirmed",
            "updated_at": now_iso()
        }
        if request.reason:
            update_fields["notes"] = f"Rescheduled: {request.reason}. (Previous: {current_booking.starts_at})"

        await db.bookings.update_one({"id": booking_id}, {"$set": update_fields})
        updated_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        updated_booking = Booking(**updated_doc)

        await AuditService.log_activity(
            db,
            action="booking_rescheduled",
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=updated_booking.client_id,
            booking_id=booking_id,
            metadata={
                "previous_starts_at": current_booking.starts_at,
                "new_starts_at": new_starts_at_iso,
                "reason": request.reason
            }
        )

        if request.send_notifications:
            client = await CRMService.get_client_by_id(db, updated_booking.client_id)
            if client:
                try:
                    await NotificationService.send_booking_email(db, client, [updated_booking])
                except Exception as exc:
                    logging.warning("Reschedule email dispatch failed: %s", exc.__class__.__name__)
                try:
                    contact_client, minor_name = await NotificationService.resolve_notification_recipient(
                        db, client, bookings=[updated_booking]
                    )
                    local_dt = parse_iso(updated_booking.starts_at)
                    if local_dt.tzinfo is None:
                        local_dt = local_dt.replace(tzinfo=timezone.utc)
                    local_dt = local_dt.astimezone(__import__("zoneinfo").ZoneInfo("Africa/Gaborone"))
                    disp_name = contact_client.first_name or "Client"
                    if minor_name:
                        disp_name = f"{disp_name} (for {minor_name})"
                    await MetaWhatsAppTemplateService.send(
                        db,
                        phone=contact_client.phone,
                        event="booking_rescheduled",
                        variables={
                            "client_name": disp_name,
                            "appointment_date": local_dt.strftime("%a %d %b %Y"),
                            "appointment_time": local_dt.strftime("%H:%M CAT"),
                        },
                        client_id=client.id,
                        booking_id=updated_booking.id,
                        booking_batch_id=updated_booking.booking_batch_id,
                    )
                except Exception as exc:
                    logging.warning("Reschedule WhatsApp dispatch failed: %s", exc.__class__.__name__)
                try:
                    await TherapistNotificationService.send_booking_whatsapp(
                        db, therapist, client, [updated_booking]
                    )
                except Exception as exc:
                    logging.warning("Reschedule therapist WhatsApp dispatch failed: %s", exc.__class__.__name__)

        return updated_booking, None

    @staticmethod
    async def update_booking_status(
        db: AsyncIOMotorDatabase,
        booking_id: str,
        request: BookingStatusUpdateRequest,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None,
        _now_override: Optional[datetime] = None
    ) -> Tuple[Optional[Booking], Optional[str]]:
        booking_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        if not booking_doc:
            return None, "Booking not found."

        valid_statuses = ["pending", "confirmed", "completed", "cancelled", "late_cancelled_billable", "no_show"]
        if request.status not in valid_statuses:
            return None, f"Invalid status '{request.status}'. Must be one of {valid_statuses}."

        if (
            booking_doc.get("status") == "pending"
            and request.status == "confirmed"
            and booking_doc.get("assignment_status") != "accepted"
        ):
            return None, "Pending client booking requests can only be confirmed after the assigned therapist accepts."

        active_inv_id = booking_doc.get("active_invoice_id")
        if active_inv_id and request.status != booking_doc.get("status"):
            inv = await db.invoices.find_one({"id": active_inv_id})
            if inv and inv.get("status") in ["issued", "paid"]:
                return None, f"Booking status cannot be altered: it is locked in historical {inv.get('status')} invoice {inv.get('invoice_number', active_inv_id)}."

        update_fields = {
            "status": request.status,
            "updated_at": now_iso()
        }

        if request.status in ["cancelled", "late_cancelled_billable"]:
            starts_at_str = booking_doc.get("starts_at", "")
            cancel_dt: datetime = _now_override if _now_override is not None else datetime.now(timezone.utc)
            if cancel_dt.tzinfo is None:
                cancel_dt = cancel_dt.replace(tzinfo=timezone.utc)

            try:
                st_str = starts_at_str.replace("Z", "+00:00")
                start_dt = datetime.fromisoformat(st_str)
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=timezone.utc)
            except Exception:
                start_dt = cancel_dt

            time_diff = start_dt - cancel_dt
            total_seconds = time_diff.total_seconds()
            hours_before = round(total_seconds / 3600.0, 2)

            if total_seconds < 6 * 3600:
                final_status = "late_cancelled_billable"
                billing_status = "billable"
            else:
                final_status = "cancelled"
                billing_status = "non_billable"

            update_fields["status"] = final_status
            update_fields["cancellation_billing_status"] = billing_status
            update_fields["hours_before_session"] = hours_before
            update_fields["cancelled_at"] = cancel_dt.isoformat()
            update_fields["cancelled_by"] = actor_id

        if request.cancellation_reason:
            update_fields["cancellation_reason"] = request.cancellation_reason
        if request.notes:
            update_fields["notes"] = request.notes

        await db.bookings.update_one({"id": booking_id}, {"$set": update_fields})
        updated_doc = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
        updated_booking = Booking(**updated_doc)

        if updated_booking.status != "pending":
            from services.slot_reservation_service import SlotReservationService
            await SlotReservationService.release(db, booking_id)

        action_name = f"booking_{request.status}"
        await AuditService.log_activity(
            db,
            action=action_name,
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=updated_booking.client_id,
            booking_id=booking_id,
            metadata={
                "new_status": request.status,
                "cancellation_reason": request.cancellation_reason
            }
        )

        if request.send_notifications and updated_booking.status in ["cancelled", "late_cancelled_billable"]:
            client = await CRMService.get_client_by_id(db, updated_booking.client_id)
            if client:
                try:
                    contact_client, minor_name = await NotificationService.resolve_notification_recipient(
                        db, client, bookings=[updated_booking]
                    )
                    local_dt = parse_iso(updated_booking.starts_at)
                    if local_dt.tzinfo is None:
                        local_dt = local_dt.replace(tzinfo=timezone.utc)
                    local_dt = local_dt.astimezone(__import__("zoneinfo").ZoneInfo("Africa/Gaborone"))
                    disp_name = contact_client.first_name or "Client"
                    if minor_name:
                        disp_name = f"{disp_name} (for {minor_name})"
                    await MetaWhatsAppTemplateService.send(
                        db,
                        phone=contact_client.phone,
                        event="booking_cancelled",
                        variables={
                            "client_name": disp_name,
                            "appointment_date": local_dt.strftime("%a %d %b %Y"),
                            "appointment_time": local_dt.strftime("%H:%M CAT"),
                        },
                        client_id=client.id,
                        booking_id=updated_booking.id,
                        booking_batch_id=updated_booking.booking_batch_id,
                    )
                except Exception as exc:
                    logging.warning("Cancellation WhatsApp dispatch failed: %s", exc.__class__.__name__)

        return updated_booking, None

    @staticmethod
    async def list_bookings(
        db: AsyncIOMotorDatabase,
        client_id: Optional[str] = None,
        therapist_id: Optional[str] = None,
        status: Optional[str] = None,
        session_type: Optional[str] = None,
        session_mode: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        skip: int = 0,
        limit: int = 100
    ) -> Tuple[List[Booking], int]:
        filter_dict: Dict[str, Any] = {}
        if client_id:
            filter_dict["client_id"] = client_id
        if therapist_id:
            filter_dict["therapist_id"] = therapist_id
        if status:
            filter_dict["status"] = status
        if session_type:
            filter_dict["session_type"] = session_type
        if session_mode:
            filter_dict["session_mode"] = session_mode
        if start_date or end_date:
            date_filter = {}
            if start_date:
                date_filter["$gte"] = start_date
            if end_date:
                date_filter["$lte"] = end_date
            filter_dict["starts_at"] = date_filter

        total = await db.bookings.count_documents(filter_dict)
        cursor = db.bookings.find(filter_dict, {"_id": 0}).sort("starts_at", -1).skip(skip).limit(limit)
        docs = await cursor.to_list(limit)
        return [Booking(**d) for d in docs], total
