import hashlib
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from motor.motor_asyncio import AsyncIOMotorDatabase

from models import BookingCreateRequest, now_iso
from services.booking_service import BookingService
from services.crm_service import CRMService, AmbiguousMinorMatchError, ClientValidationError
from services.whatsapp_booking_bot_fast_slots import fast_slot_options
from services.corporate_entitlement_service import CorporateEntitlementService

PUBLIC_SITE_BASE_URL = os.environ.get("PUBLIC_SITE_URL", "https://academyfoundations.com").rstrip("/")


CAT_TZ = ZoneInfo("Africa/Gaborone")
DEFAULT_MONTHLY_LIMIT = max(1, int(os.environ.get("FCA_MONTHLY_SESSION_LIMIT", "4")))
BOT_SESSION_TTL_HOURS = max(1, int(os.environ.get("WHATSAPP_BOT_SESSION_TTL_HOURS", "24")))
ACCESS_TOKEN_TTL_DAYS = max(1, int(os.environ.get("WHATSAPP_BOOKING_TOKEN_TTL_DAYS", "7")))
MAX_SLOT_OPTIONS = 6
ENTITLEMENT_STATUSES = ["pending", "confirmed", "completed", "late_cancelled_billable", "no_show"]


def normalize_sender(value: Optional[str]) -> Optional[str]:
    digits = re.sub(r"\D", "", str(value or ""))
    if not (8 <= len(digits) <= 15):
        return None
    return f"+{digits}"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _sender_hash(sender: str) -> str:
    return hashlib.sha256(sender.encode("utf-8")).hexdigest()


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _format_cat(value: str) -> str:
    return _parse_iso(value).astimezone(CAT_TZ).strftime("%a %d %b %Y, %H:%M CAT")


def _month_bounds_utc(reference: datetime) -> Tuple[str, str]:
    local = reference.astimezone(CAT_TZ)
    start = datetime(local.year, local.month, 1, tzinfo=CAT_TZ)
    if local.month == 12:
        end = datetime(local.year + 1, 1, 1, tzinfo=CAT_TZ)
    else:
        end = datetime(local.year, local.month + 1, 1, tzinfo=CAT_TZ)
    return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()


class WhatsAppBookingBotService:
    @staticmethod
    def main_menu(first_name: Optional[str] = None) -> str:
        greeting = f"Hello {first_name}," if first_name else "Hello,"
        return (
            f"{greeting} welcome to FCA WhatsApp Booking.\n\n"
            "1. Book a session\n"
            "2. My appointments\n"
            "3. Reschedule\n"
            "4. Cancel an appointment\n"
            "5. Session balance\n"
            "6. Speak to FCA\n"
            "7. Register a child/dependant\n"
            "8. Book for a registered child\n\n"
            "Reply with a number. Send MENU at any time to return here."
        )

    @staticmethod
    async def issue_access_token(db: AsyncIOMotorDatabase, client_id: str, source: str = "intake") -> str:
        raw_token = secrets.token_urlsafe(18)
        created = datetime.now(timezone.utc)
        await db.whatsapp_booking_tokens.insert_one(
            {
                "token_hash": _token_hash(raw_token),
                "client_id": client_id,
                "source": source,
                "created_at": created,
                "expires_at": created + timedelta(days=ACCESS_TOKEN_TTL_DAYS),
                "used_at": None,
            }
        )
        return raw_token

    @staticmethod
    async def _bind_token_to_sender(
        db: AsyncIOMotorDatabase, sender: str, token: str
    ) -> Optional[Dict[str, Any]]:
        token_doc = await db.whatsapp_booking_tokens.find_one(
            {
                "token_hash": _token_hash(token),
                "used_at": None,
                "expires_at": {"$gt": datetime.now(timezone.utc)},
            },
            {"_id": 0},
        )
        if not token_doc:
            return None
        client_doc = await db.crm_clients.find_one(
            {"id": token_doc["client_id"], "status": {"$ne": "archived"}},
            {"_id": 0},
        )
        if not client_doc:
            return None

        now = now_iso()
        await db.crm_clients.update_one(
            {"id": client_doc["id"]},
            {"$set": {"whatsapp_phone": sender, "whatsapp_verified_at": now, "updated_at": now}},
        )
        await db.whatsapp_booking_tokens.update_one(
            {"token_hash": token_doc["token_hash"], "used_at": None},
            {"$set": {"used_at": datetime.now(timezone.utc), "bound_sender_hash": _sender_hash(sender)}},
        )
        client_doc["whatsapp_phone"] = sender
        client_doc["whatsapp_verified_at"] = now
        return client_doc

    @staticmethod
    async def _resolve_client(
        db: AsyncIOMotorDatabase, sender: str, token: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if token:
            bound = await WhatsAppBookingBotService._bind_token_to_sender(db, sender, token)
            return (bound, None) if bound else (None, "invalid_token")

        verified = await db.crm_clients.find_one(
            {"whatsapp_phone": sender, "whatsapp_verified_at": {"$exists": True}, "is_minor": {"$ne": True}},
            {"_id": 0},
        )
        if verified:
            return verified, None

        candidates = await db.crm_clients.find(
            {"phone": sender, "status": {"$ne": "archived"}, "is_minor": {"$ne": True}},
            {"_id": 0},
        ).to_list(3)
        if len(candidates) == 1:
            doc = candidates[0]
            now = now_iso()
            await db.crm_clients.update_one(
                {"id": doc["id"]},
                {"$set": {"whatsapp_phone": sender, "whatsapp_verified_at": now, "updated_at": now}},
            )
            doc["whatsapp_phone"] = sender
            doc["whatsapp_verified_at"] = now
            return doc, None
        if len(candidates) > 1:
            return None, "ambiguous_phone"
        return None, "not_found"

    @staticmethod
    async def _get_session(db: AsyncIOMotorDatabase, sender: str) -> Dict[str, Any]:
        doc = await db.whatsapp_bot_sessions.find_one({"whatsapp_phone": sender}, {"_id": 0})
        if not doc:
            return {"state": "menu", "context": {}, "handoff_active": False}
        try:
            updated = _parse_iso(doc.get("updated_at", now_iso()))
            if datetime.now(timezone.utc) - updated > timedelta(hours=BOT_SESSION_TTL_HOURS):
                return {"state": "menu", "context": {}, "handoff_active": False}
        except Exception:
            pass
        return doc

    @staticmethod
    async def _save_session(
        db: AsyncIOMotorDatabase,
        sender: str,
        client_id: str,
        state: str,
        context: Optional[Dict[str, Any]] = None,
        handoff_active: bool = False,
    ) -> None:
        now = now_iso()
        await db.whatsapp_bot_sessions.update_one(
            {"whatsapp_phone": sender},
            {
                "$set": {
                    "client_id": client_id,
                    "state": state,
                    "context": context or {},
                    "handoff_active": handoff_active,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    @staticmethod
    async def _monthly_usage(
        db: AsyncIOMotorDatabase, client_doc: Dict[str, Any], reference: datetime
    ) -> Tuple[int, int, int]:
        limit = int(client_doc.get("monthly_session_limit") or DEFAULT_MONTHLY_LIMIT)
        start_iso, end_iso = _month_bounds_utc(reference)
        used = await db.bookings.count_documents(
            {
                "client_id": client_doc["id"],
                "starts_at": {"$gte": start_iso, "$lt": end_iso},
                "status": {"$in": ENTITLEMENT_STATUSES},
            }
        )
        return limit, used, max(limit - used, 0)

    @staticmethod
    async def _slot_options(
        db: AsyncIOMotorDatabase, client_doc: Dict[str, Any], session_mode: str, session_type: str = "individual"
    ) -> List[Dict[str, Any]]:
        """Use the single scheduling gateway for WhatsApp self-service availability."""
        return await fast_slot_options(db, client_doc, session_mode, session_type)

    @staticmethod
    def _render_slots(slots: List[Dict[str, Any]]) -> str:
        if not slots:
            return (
                "No self-service appointment slots are available right now. "
                "Reply 6 to speak to FCA or MENU to return to the main menu."
            )
        lines = ["Available appointments:"]
        for index, slot in enumerate(slots, 1):
            lines.append(f"{index}. {_format_cat(slot['starts_at'])}")
        lines.append("\nReply with the appointment number, or MENU to go back.")
        return "\n".join(lines)

    @staticmethod
    async def _show_appointments(db: AsyncIOMotorDatabase, client_id: str) -> str:
        rows = await db.bookings.find(
            {
                "client_id": client_id,
                "starts_at": {"$gte": datetime.now(timezone.utc).isoformat()},
                "status": {"$in": ["pending", "confirmed"]},
            },
            {"_id": 0},
        ).sort("starts_at", 1).limit(6).to_list(6)

        if not rows:
            return "You have no upcoming FCA appointments.\n\nSend MENU for more options."

        lines = ["Your upcoming FCA appointments:"]
        for index, booking in enumerate(rows, 1):
            lines.append(
                f"{index}. {_format_cat(booking['starts_at'])} — "
                f"{booking.get('session_type', 'session').capitalize()} — "
                f"{'Virtual' if booking.get('session_mode') == 'virtual' else 'In-Person'}"
            )
        lines.append("\nSend MENU for more options.")
        return "\n".join(lines)

    @staticmethod
    async def handle_inbound(
        db: AsyncIOMotorDatabase, sender_value: str, text_value: str
    ) -> Optional[str]:
        sender = normalize_sender(sender_value)
        raw_text = str(text_value or "").strip()
        if not sender or not raw_text:
            return None

        from services.client_reschedule_service import ClientRescheduleService
        reschedule_reply = await ClientRescheduleService.handle(db, sender, raw_text, WhatsAppBookingBotService)
        if reschedule_reply is not None:
            return reschedule_reply

        token = None
        token_match = re.match(r"^BOOK\s+([A-Za-z0-9_-]{10,128})$", raw_text, flags=re.IGNORECASE)
        if token_match:
            token = token_match.group(1)

        client_doc, identity_error = await WhatsAppBookingBotService._resolve_client(
            db, sender, token=token
        )
        if not client_doc:
            if identity_error == "invalid_token":
                return "This FCA booking link is invalid or expired. Please contact FCA for a new booking invitation."
            if identity_error == "ambiguous_phone":
                return (
                    "This WhatsApp number matches more than one FCA client record. "
                    "For your privacy, self-service booking has been paused. Please contact FCA."
                )
            return (
                "We could not securely match this WhatsApp number to an FCA client record. "
                "If you completed an intake, use the FCA booking link sent to you or contact FCA administration."
            )

        client_id = client_doc["id"]
        first_name = client_doc.get("first_name")
        text = raw_text.upper()
        session = await WhatsAppBookingBotService._get_session(db, sender)

        if token or text in {"MENU", "START", "HELP", "BOT"}:
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "menu", {}, handoff_active=False
            )
            return WhatsAppBookingBotService.main_menu(first_name)

        aliases = {
            "BOOK": "1",
            "BOOK APPOINTMENT": "1",
            "MY BOOKINGS": "2",
            "MY APPOINTMENTS": "2",
            "APPOINTMENTS": "2",
            "RESCHEDULE": "3",
            "CANCEL": "4",
            "BALANCE": "5",
            "SESSION BALANCE": "5",
            "AGENT": "6",
            "HUMAN": "6",
            "FCA": "6",
            "REGISTER CHILD": "7",
            "ADD CHILD": "7",
            "BOOK CHILD": "8",
        }
        text = aliases.get(text, text)

        if session.get("handoff_active"):
            return None

        state = session.get("state", "menu")
        context = session.get("context") or {}

        async def _trigger_handoff() -> str:
            await db.whatsapp_handoffs.insert_one(
                {
                    "client_id": client_id,
                    "sender_hash": _sender_hash(sender),
                    "status": "pending",
                    "created_at": now_iso(),
                }
            )
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "handoff", {}, handoff_active=True
            )
            return (
                "FCA administration has been notified that you would like assistance. "
                "A team member will respond here. Send MENU to return to self-service booking."
            )

        async def _start_register_child() -> str:
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "register_child_name", {}
            )
            return (
                "Let's register your child or dependant.\n\n"
                "Please reply with the child's full name (for example: Klaus Chiwartze).\n"
                "Send MENU at any time to cancel."
            )

        async def _start_choose_child() -> str:
            dependents = await CRMService.list_dependents_for_guardian(db, client_id)
            if not dependents:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return (
                    "You do not have any registered children or dependants linked to this account yet.\n\n"
                    "Reply 7 to register a child/dependant, or send MENU for more options."
                )
            child_items = [
                {
                    "id": d.id,
                    "name": f"{d.first_name} {d.last_name}".strip(),
                    "first_name": d.first_name,
                    "date_of_birth": d.date_of_birth,
                }
                for d in dependents
            ]
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "choose_child", {"children": child_items}
            )
            lines = ["Select the child you are booking for:", ""]
            for idx, child in enumerate(child_items, 1):
                lines.append(f"{idx}. {child['name']}")
            lines.append("\nReply with a number, or send MENU to return.")
            return "\n".join(lines)

        if state == "menu":
            if text == "1":
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "choose_mode", {})
                return "How would you like your session?\n\n1. In-Person\n2. Virtual\n\nReply 1 or 2."
            if text == "2":
                return await WhatsAppBookingBotService._show_appointments(db, client_id)
            if text == "3":
                return (
                    "Self-service rescheduling is the next booking-bot stage. "
                    "For now, reply 6 to speak to FCA or MENU to continue."
                )
            if text == "4":
                return (
                    "Self-service cancellation is the next booking-bot stage. "
                    "For now, reply 6 to speak to FCA or MENU to continue."
                )
            if text == "5":
                month_name = datetime.now(CAT_TZ).strftime("%B %Y")
                if client_doc.get("organisation_id"):
                    entitlement = await CorporateEntitlementService.remaining_for_client(
                        db, client_doc, reference=datetime.now(CAT_TZ)
                    )
                    if not entitlement or entitlement["limit"] <= 0:
                        return (
                            "Your corporate email is not linked to an active employee roster entry. "
                            "Please contact your organisation or FCA.\n\nSend MENU for more options."
                        )
                    return (
                        f"{month_name} corporate session balance:\n"
                        f"Used / reserved: {entitlement['used']} of {entitlement['limit']}\n"
                        f"Remaining: {entitlement['remaining']}\n\n"
                        "Corporate allocation is 4 sessions per month, maximum one session per calendar week. "
                        "Therapist-approved extra sessions apply only to the approved month.\n\n"
                        "Send MENU for more options."
                    )

                limit, used, remaining = await WhatsAppBookingBotService._monthly_usage(
                    db, client_doc, datetime.now(timezone.utc)
                )
                return (
                    f"{month_name} session balance:\n"
                    f"Used / reserved: {used} of {limit}\n"
                    f"Remaining: {remaining}\n\n"
                    "Timely cancellations do not consume an allocation. "
                    "Late cancellations and no-shows may consume one.\n\nSend MENU for more options."
                )
            if text == "6":
                return await _trigger_handoff()
            if text == "7":
                return await _start_register_child()
            if text == "8":
                return await _start_choose_child()
            return WhatsAppBookingBotService.main_menu(first_name)

        # ==================== Register a Child / Dependant Flow ====================
        if state == "register_child_name":
            if len(raw_text) < 2 or len(raw_text) > 120:
                return "Please enter the child's full name (2 to 120 characters)."
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "register_child_dob", {"child_full_name": raw_text}
            )
            return (
                f"Thank you. What is {raw_text}'s date of birth?\n\n"
                "Please reply in YYYY-MM-DD format (for example: 2016-08-20)."
            )

        if state == "register_child_dob":
            dob_str = raw_text.strip()
            try:
                dob_date = datetime.strptime(dob_str, "%Y-%m-%d").date()
                if dob_date > datetime.now(CAT_TZ).date():
                    return "Date of birth cannot be in the future. Please enter YYYY-MM-DD (for example: 2016-08-20)."
            except ValueError:
                return "Please enter the date of birth in YYYY-MM-DD format (for example: 2016-08-20)."
            context["child_dob"] = dob_str
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "register_child_relationship", context
            )
            return (
                "What is your relationship to the child?\n\n"
                "1. Parent\n"
                "2. Legal guardian\n"
                "3. Other authorised guardian\n\n"
                "Reply 1, 2 or 3."
            )

        if state == "register_child_relationship":
            rel_map = {"1": "parent", "2": "legal_guardian", "3": "other"}
            if text not in rel_map:
                return "Please reply 1 for Parent, 2 for Legal guardian, or 3 for Other authorised guardian."
            context["guardian_relationship"] = rel_map[text]
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "register_child_consent", context
            )
            child_name = context.get("child_full_name", "this child")
            return (
                f"Please confirm parental/guardian consent for {child_name}:\n\n"
                "Reply YES to confirm you are legally authorised to register this child and consent to Foundations creating their confidential patient profile, or NO to cancel."
            )

        if state == "register_child_consent":
            if text in {"NO", "N", "CANCEL"}:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return "Child registration cancelled. Send MENU for more options."
            if text not in {"YES", "Y", "CONFIRM"}:
                return "Please reply YES to confirm guardian consent, or NO to cancel."

            # Determine optional corporate dependant eligibility (never bypasses rules)
            org_id = None
            org_name = None
            org_code = None
            org_contact_id = None
            if client_doc.get("organisation_id"):
                org = await db.organisations.find_one({"id": client_doc["organisation_id"]}, {"_id": 0})
                eligible, _, contact = await CorporateEntitlementService.validate_dependant_eligibility(
                    db,
                    organisation=org,
                    guardian_client=client_doc,
                    child_dob=context.get("child_dob"),
                )
                if eligible and org and contact:
                    org_id = org["id"]
                    org_name = org.get("name")
                    org_code = org.get("code")
                    org_contact_id = contact["id"]

            try:
                child, is_new = await CRMService.register_minor_dependent(
                    db,
                    guardian_id=client_id,
                    minor_data={
                        "full_name": context.get("child_full_name"),
                        "date_of_birth": context.get("child_dob"),
                        "guardian_relationship": context.get("guardian_relationship", "parent"),
                        "guardian_consent_status": "granted",
                        "guardian_consent_signature": f"{client_doc.get('first_name', '')} {client_doc.get('last_name', '')}".strip(),
                        "organisation_id": org_id,
                        "organisation_name": org_name,
                        "organisation_contact_id": org_contact_id,
                        "tags": [f"corporate:{org_code}", "minor"] if org_code else ["private", "minor"],
                    },
                    actor_id=f"whatsapp:{client_id}",
                    actor_name=f"{first_name or 'Guardian'} (WhatsApp)",
                )
            except AmbiguousMinorMatchError:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return (
                    "We found a similar child record already linked to your account and paused to protect patient privacy. "
                    "Reply 6 to speak to the FCA team so we can verify safely."
                )
            except ClientValidationError as exc:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return f"Could not complete registration: {exc}\n\nReply 6 to speak to the team or send MENU."

            await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
            from services.child_intake_token_service import ChildIntakeTokenService
            intake_token = await ChildIntakeTokenService.issue(
                db,
                guardian_client_id=client_id,
                dependent_client_id=child.id,
                organisation_id=org_id,
            )
            intake_path = f"/intake/{org_code}" if org_code else "/intake"
            intake_url = f"{PUBLIC_SITE_BASE_URL}{intake_path}?minor=1&token={intake_token}"
            status_word = "registered" if is_new else "found"
            return (
                f"{child.first_name} has been {status_word} under your guardian profile ({child.client_number}).\n\n"
                "For clinical privacy, clinical intake is never collected over WhatsApp. "
                f"Please complete {child.first_name}'s secure single-use intake link here:\n{intake_url}\n\n"
                "Reply 8 (or BOOK CHILD) to book an appointment for a registered child, or send MENU."
            )

        # ==================== Book for a Registered Child Flow ====================
        if state == "choose_child":
            children = context.get("children") or []
            try:
                idx = int(text) - 1
            except Exception:
                return "Please reply with one of the child numbers listed above, or send MENU."
            if not (0 <= idx < len(children)):
                return "That selection is not valid. Please reply with one of the listed child numbers."

            chosen = children[idx]
            child_doc = await db.crm_clients.find_one(
                {"id": chosen["id"], "primary_guardian_id": client_id, "is_minor": True},
                {"_id": 0},
            )
            if not child_doc:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return "That child record is no longer linked to your account. Send MENU to try again."

            # Evaluate corporate dependant eligibility
            payer_type = "private_client"
            eligible_org_id = None
            corp_ineligible_reason = None
            if client_doc.get("organisation_id"):
                org = await db.organisations.find_one({"id": client_doc["organisation_id"]}, {"_id": 0})
                eligible, reason, _ = await CorporateEntitlementService.validate_dependant_eligibility(
                    db,
                    organisation=org,
                    guardian_client=client_doc,
                    child_dob=child_doc.get("date_of_birth"),
                )
                if eligible and org:
                    payer_type = "organisation"
                    eligible_org_id = org["id"]
                else:
                    corp_ineligible_reason = reason

            new_ctx = {
                "patient_client_id": child_doc["id"],
                "patient_name": child_doc.get("first_name") or "your child",
                "guardian_client_id": client_id,
                "payer_type": payer_type,
                "organisation_id": eligible_org_id,
                "session_type": "individual",
            }
            if corp_ineligible_reason:
                await WhatsAppBookingBotService._save_session(
                    db, sender, client_id, "confirm_private_child_funding", new_ctx
                )
                return (
                    f"Note: {corp_ineligible_reason}\n\n"
                    f"Would you like to book {new_ctx['patient_name']}'s session as a private family booking (paid by guardian)?\n\n"
                    "1. Continue as Private booking\n"
                    "2. Speak to the team"
                )

            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "choose_child_mode", new_ctx
            )
            funding_label = "Corporate benefit" if payer_type == "organisation" else "Private"
            return (
                f"Booking for {new_ctx['patient_name']} ({funding_label}).\n\n"
                "How would you like the session?\n\n1. In-Person\n2. Virtual\n\nReply 1 or 2."
            )

        if state == "confirm_private_child_funding":
            if text == "2":
                return await _trigger_handoff()
            if text != "1":
                return "Reply 1 to continue as a Private booking, or 2 to speak to the team."
            context["payer_type"] = "private_client"
            context["organisation_id"] = None
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "choose_child_mode", context
            )
            return (
                f"Booking for {context.get('patient_name', 'your child')} (Private).\n\n"
                "How would you like the session?\n\n1. In-Person\n2. Virtual\n\nReply 1 or 2."
            )

        if state == "choose_child_mode":
            if text not in {"1", "2"}:
                return "Please reply 1 for In-Person or 2 for Virtual."
            mode = "in_person" if text == "1" else "virtual"
            patient_doc = await db.crm_clients.find_one({"id": context.get("patient_client_id")}, {"_id": 0})
            if not patient_doc:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return "Child profile could not be found. Send MENU to try again."
            slots = await WhatsAppBookingBotService._slot_options(db, patient_doc, mode, "individual")
            if not slots:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return WhatsAppBookingBotService._render_slots([])
            context["session_mode"] = mode
            context["session_type"] = "individual"
            context["slots"] = slots
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "choose_slot", context
            )
            return WhatsAppBookingBotService._render_slots(slots)

        if state == "choose_mode":
            if text not in {"1", "2"}:
                return "Please reply 1 for In-Person or 2 for Virtual."
            session_mode = "in_person" if text == "1" else "virtual"
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "choose_type", {"session_mode": session_mode}
            )
            return (
                "Choose booking option:\n\n"
                "1. Individual booking\n"
                "2. Couple booking\n"
                "3. Family booking\n"
                "4. Register a child/dependant\n"
                "5. Book for a registered child\n"
                "6. Speak to the team\n\n"
                "Reply 1, 2, 3, 4, 5 or 6."
            )

        if state == "choose_type":
            if text == "4":
                return await _start_register_child()
            if text == "5":
                return await _start_choose_child()
            if text == "6":
                return await _trigger_handoff()
            type_map = {"1": "individual", "2": "couple", "3": "family"}
            if text not in type_map:
                return "Please reply 1 for Individual, 2 for Couple, 3 for Family, 4 to Register a child/dependant, 5 to Book for a registered child, or 6 to Speak to the team."
            mode = context.get("session_mode")
            if mode not in {"in_person", "virtual"}:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return WhatsAppBookingBotService.main_menu(first_name)

            slots = await WhatsAppBookingBotService._slot_options(db, client_doc, mode, type_map[text])
            if not slots:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return WhatsAppBookingBotService._render_slots([])

            await WhatsAppBookingBotService._save_session(
                db,
                sender,
                client_id,
                "choose_slot",
                {"session_mode": mode, "session_type": type_map[text], "slots": slots},
            )
            return WhatsAppBookingBotService._render_slots(slots)

        if state == "choose_slot":
            slots = context.get("slots") or []
            try:
                index = int(text) - 1
            except Exception:
                return "Please reply with one of the appointment numbers shown."
            if not (0 <= index < len(slots)):
                return "That appointment number is not available. Please choose one of the listed options."
            selected = slots[index]
            context["selected_slot"] = selected
            await WhatsAppBookingBotService._save_session(
                db, sender, client_id, "confirm_booking", context
            )
            return (
                "Confirm this appointment?\n\n"
                f"{_format_cat(selected['starts_at'])}\n"
                f"{context.get('session_type', 'session').capitalize()} — "
                f"{'Virtual' if context.get('session_mode') == 'virtual' else 'In-Person'}\n\n"
                "A suitable therapist will be assigned based on availability and your counselling needs.\n\n"
                "1. Confirm\n2. Choose another time"
            )

        if state == "confirm_booking":
            if text == "2":
                slots = await WhatsAppBookingBotService._slot_options(
                    db, client_doc, context.get("session_mode"), context.get("session_type", "individual")
                )
                context["slots"] = slots
                context.pop("selected_slot", None)
                await WhatsAppBookingBotService._save_session(
                    db, sender, client_id, "choose_slot", context
                )
                return WhatsAppBookingBotService._render_slots(slots)
            if text != "1":
                return "Reply 1 to confirm or 2 to choose another time."

            selected = context.get("selected_slot")
            if not selected:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return "That booking selection expired. Send BOOK to start again."

            booking_patient_id = context.get("patient_client_id") or client_id
            patient_for_usage = client_doc
            if booking_patient_id != client_id:
                fetched_patient = await db.crm_clients.find_one({"id": booking_patient_id}, {"_id": 0})
                if fetched_patient:
                    patient_for_usage = fetched_patient

            _, _, remaining = await WhatsAppBookingBotService._monthly_usage(
                db, patient_for_usage, _parse_iso(selected["starts_at"])
            )
            if remaining <= 0:
                await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
                return (
                    "Your session allocation is already fully used or reserved for that month. "
                    "Send BOOK to view other available dates or reply 6 to speak to FCA."
                )

            booking, error = await BookingService.create_booking_request(
                db,
                BookingCreateRequest(
                    client_id=booking_patient_id,
                    therapist_id=None,
                    session_type=context["session_type"],
                    session_mode=context["session_mode"],
                    starts_at=selected["starts_at"],
                    ends_at=selected["ends_at"],
                    guardian_client_id=context.get("guardian_client_id"),
                    booked_by_client_id=client_id,
                    payer_type=context.get("payer_type"),
                    organisation_id=context.get("organisation_id"),
                    send_notifications=False,
                    source="whatsapp",
                ),
                actor_id="whatsapp-self-service",
                actor_name="WhatsApp Client Self-Service",
            )
            await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
            if error or not booking:
                return (
                    f"That appointment could not be booked: {error or 'the slot is no longer available.'}\n\n"
                    "Send BOOK to see fresh availability."
                )
            for_line = f"Patient: {context['patient_name']}\n" if context.get("patient_name") else ""
            return (
                "Your booking request has been received. ✅\n"
                f"{for_line}"
                f"{_format_cat(booking.starts_at)}\n\n"
                "Status: Awaiting therapist confirmation.\n"
                "FCA will assign an available therapist. You will receive a booking confirmation after the therapist accepts.\n\n"
                "Send MENU for more options."
            )

        await WhatsAppBookingBotService._save_session(db, sender, client_id, "menu", {})
        return WhatsAppBookingBotService.main_menu(first_name)
