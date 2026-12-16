"""Post-session outcome prompting and reconciliation.

Elapsed appointments are never auto-marked completed/no-show. The service queues
an idempotent therapist prompt once the session has ended for at least 15 minutes.
"""
from datetime import timedelta, timezone

from services.notification_outbox import NotificationOutbox, utc_datetime, utc_now


class BookingOutcomeAutomation:
    PROMPT_DELAY_MINUTES = 15

    @staticmethod
    async def enqueue_due_prompts(db, now=None):
        current = now or utc_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        current = current.astimezone(timezone.utc)
        queued = 0

        # Parse each timestamp in Python: historical bookings may contain ISO
        # timestamps with different offsets, whose lexical ordering is unsafe.
        async for booking in db.bookings.find(
            {"status": "confirmed", "therapist_id": {"$exists": True, "$nin": [None, ""]}},
            {"_id": 0, "id": 1, "client_id": 1, "therapist_id": 1, "ends_at": 1,
             "session_outcome_prompt_sent_at": 1, "session_outcome_followup_required": 1},
        ):
            if booking.get("session_outcome_prompt_sent_at"):
                continue
            if not booking.get("id") or not booking.get("ends_at"):
                continue
            try:
                end_at = utc_datetime(booking["ends_at"])
            except (TypeError, ValueError):
                continue
            due_at = end_at + timedelta(minutes=BookingOutcomeAutomation.PROMPT_DELAY_MINUTES)
            if due_at > current:
                continue

            therapist = await db.therapists.find_one(
                {"id": booking["therapist_id"], "active": {"$ne": False}},
                {"_id": 0, "id": 1, "whatsapp_phone": 1, "whatsapp_notifications_enabled": 1},
            )
            if not therapist or not therapist.get("whatsapp_notifications_enabled") or not therapist.get("whatsapp_phone"):
                await db.bookings.update_one(
                    {"id": booking["id"], "status": "confirmed", "session_outcome_prompt_sent_at": {"$exists": False}},
                    {"$set": {
                        "session_outcome_followup_required": True,
                        "session_outcome_followup_reason": "therapist_whatsapp_unavailable",
                        "session_outcome_followup_checked_at": current.isoformat(),
                    }},
                )
                continue

            event_key = f"session-outcome:{booking['id']}:{end_at.isoformat()}"
            existing = await db.notification_outbox.find_one({"event_key": event_key}, {"_id": 1})
            if existing:
                continue
            await NotificationOutbox.enqueue(
                db,
                event_key,
                "therapist_outcome",
                {
                    "booking_id": booking["id"],
                    "client_id": booking.get("client_id"),
                    "therapist_id": booking["therapist_id"],
                    "ends_at": booking["ends_at"],
                },
                due_at=due_at.isoformat(),
            )
            queued += 1

        return queued

    @staticmethod
    async def flag_unresolved_outcomes(db, now=None, followup_hours: int = 24):
        """Flag unconfirmed outcomes or prompts that could not be delivered."""
        from services.audit_service import AuditService

        current = now or utc_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        current = current.astimezone(timezone.utc)
        flagged = 0
        async for booking in db.bookings.find(
            {
                "status": "confirmed",
                "session_outcome_followup_required": {"$ne": True},
            },
            {"_id": 0, "id": 1, "client_id": 1, "ends_at": 1, "session_outcome_prompt_sent_at": 1},
        ):
            sent_at_value = booking.get("session_outcome_prompt_sent_at")
            try:
                if sent_at_value:
                    reference_time = utc_datetime(sent_at_value)
                    reason = "therapist_outcome_unconfirmed"
                    audit_metadata = {"prompt_sent_at": sent_at_value}
                else:
                    reference_time = utc_datetime(booking["ends_at"])
                    reason = "therapist_outcome_prompt_not_delivered"
                    audit_metadata = {"session_ended_at": booking["ends_at"]}
            except (KeyError, TypeError, ValueError):
                continue
            if reference_time + timedelta(hours=followup_hours) > current:
                continue

            result = await db.bookings.update_one(
                {
                    "id": booking["id"],
                    "status": "confirmed",
                    "session_outcome_followup_required": {"$ne": True},
                },
                {"$set": {
                    "session_outcome_followup_required": True,
                    "session_outcome_followup_reason": reason,
                    "session_outcome_followup_checked_at": current.isoformat(),
                }},
            )
            if result.modified_count:
                audit_metadata["reason"] = reason
                await AuditService.log_activity(
                    db,
                    action="booking_outcome_followup_required",
                    actor_user_id="system:booking_outcome_automation",
                    actor_name="Booking Outcome Automation",
                    client_id=booking.get("client_id"),
                    booking_id=booking["id"],
                    metadata=audit_metadata,
                )
                flagged += 1
        return flagged
