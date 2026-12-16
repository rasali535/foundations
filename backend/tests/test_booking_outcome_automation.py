from datetime import datetime, timedelta, timezone
import pytest
from mongomock_motor import AsyncMongoMockClient

from services.notification_outbox import NotificationOutbox
from services.booking_outcome_automation import BookingOutcomeAutomation


@pytest.mark.asyncio
async def test_outcome_prompt_waits_15_minutes_and_never_changes_status():
    db = AsyncMongoMockClient()["booking_outcomes"]
    await NotificationOutbox.indexes(db)
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    end = now - timedelta(minutes=14, seconds=59)
    await db.therapists.insert_one({
        "id": "therapist-123", "active": True,
        "whatsapp_phone": "+26771234567", "whatsapp_notifications_enabled": True,
    })
    await db.bookings.insert_one({
        "id": "booking-12345678", "client_id": "client-1",
        "therapist_id": "therapist-123", "status": "confirmed",
        "ends_at": end.isoformat(),
    })

    assert await BookingOutcomeAutomation.enqueue_due_prompts(db, now=now) == 0
    assert await db.notification_outbox.count_documents({}) == 0

    now += timedelta(seconds=1)
    assert await BookingOutcomeAutomation.enqueue_due_prompts(db, now=now) == 1
    assert await BookingOutcomeAutomation.enqueue_due_prompts(db, now=now) == 0
    assert await db.notification_outbox.count_documents({}) == 1
    booking = await db.bookings.find_one({"id": "booking-12345678"})
    assert booking["status"] == "confirmed"


@pytest.mark.asyncio
async def test_outcome_prompt_skips_cancelled_and_already_prompted_bookings():
    db = AsyncMongoMockClient()["booking_outcomes"]
    await NotificationOutbox.indexes(db)
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    await db.therapists.insert_one({
        "id": "therapist-123", "active": True,
        "whatsapp_phone": "+26771234567", "whatsapp_notifications_enabled": True,
    })
    for ident, status, sent in (
        ("cancelled-123", "cancelled", None),
        ("done-12345678", "completed", None),
        ("prompted-123", "confirmed", now.isoformat()),
    ):
        row = {"id": ident, "client_id": "client-1", "therapist_id": "therapist-123",
               "status": status, "ends_at": (now - timedelta(hours=1)).isoformat()}
        if sent:
            row["session_outcome_prompt_sent_at"] = sent
        await db.bookings.insert_one(row)

    assert await BookingOutcomeAutomation.enqueue_due_prompts(db, now=now) == 0
    assert await db.notification_outbox.count_documents({}) == 0


@pytest.mark.asyncio
async def test_missing_therapist_whatsapp_is_flagged_for_admin_followup():
    db = AsyncMongoMockClient()["booking_outcomes"]
    await db.bookings.insert_one({
        "id": "booking-12345678", "client_id": "client-1",
        "therapist_id": "therapist-123", "status": "confirmed",
        "ends_at": (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(),
    })
    await BookingOutcomeAutomation.enqueue_due_prompts(db)
    booking = await db.bookings.find_one({"id": "booking-12345678"})
    assert booking["status"] == "confirmed"
    assert booking["session_outcome_followup_required"] is True
    assert await db.notification_outbox.count_documents({}) == 0


@pytest.mark.asyncio
async def test_outcome_reply_is_limited_to_assigned_therapist_and_records_status():
    from services.booking_service import BookingService
    from models import BookingStatusUpdateRequest

    db = AsyncMongoMockClient()["booking_outcomes"]
    end = datetime.now(timezone.utc) - timedelta(minutes=20)
    await db.bookings.insert_one({
        "id": "booking-12345678", "client_id": "client-1",
        "therapist_id": "therapist-123", "status": "confirmed",
        "session_type": "individual", "session_mode": "in_person",
        "starts_at": (end - timedelta(hours=1)).isoformat(), "ends_at": end.isoformat(),
    })
    booking, error = await BookingService.update_booking_status(
        db, "booking-12345678",
        BookingStatusUpdateRequest(status="completed", send_notifications=False),
        actor_id="whatsapp:therapist-123", actor_name="Therapist",
    )
    assert error is None
    assert booking.status == "completed"
    audit = await db.crm_activity_log.find_one({"booking_id": "booking-12345678"})
    assert audit["action"] == "booking_completed"



@pytest.mark.asyncio
async def test_whatsapp_outcome_button_updates_only_assigned_therapist_booking():
    from routers.meta_whatsapp_router import _handle_therapist_booking_decision

    db = AsyncMongoMockClient()["booking_outcomes"]
    end = datetime.now(timezone.utc) - timedelta(minutes=20)
    await db.therapists.insert_one({
        "id": "therapist-123", "name": "Test Therapist", "active": True,
        "whatsapp_phone": "+26771234567",
    })
    await db.bookings.insert_one({
        "id": "booking-12345678", "client_id": "client-1",
        "therapist_id": "therapist-123", "status": "confirmed",
        "session_type": "individual", "session_mode": "in_person",
        "starts_at": (end - timedelta(hours=1)).isoformat(), "ends_at": end.isoformat(),
    })

    reply = await _handle_therapist_booking_decision(
        db, "+26771234567", "FCA_SESSION_OUTCOME:NO_SHOW:booking-12345678"
    )
    booking = await db.bookings.find_one({"id": "booking-12345678"})

    assert "no-show" in reply
    assert booking["status"] == "no_show"
    audit = await db.crm_activity_log.find_one({"booking_id": "booking-12345678"})
    assert audit["actor_user_id"] == "whatsapp:therapist-123"


@pytest.mark.asyncio
async def test_whatsapp_outcome_button_rejects_wrong_therapist():
    from routers.meta_whatsapp_router import _handle_therapist_booking_decision

    db = AsyncMongoMockClient()["booking_outcomes"]
    end = datetime.now(timezone.utc) - timedelta(minutes=20)
    await db.therapists.insert_one({
        "id": "therapist-other", "name": "Other Therapist", "active": True,
        "whatsapp_phone": "+26771999999",
    })
    await db.bookings.insert_one({
        "id": "booking-12345678", "client_id": "client-1",
        "therapist_id": "therapist-123", "status": "confirmed",
        "session_type": "individual", "session_mode": "in_person",
        "starts_at": (end - timedelta(hours=1)).isoformat(), "ends_at": end.isoformat(),
    })

    reply = await _handle_therapist_booking_decision(
        db, "+26771999999", "FCA_SESSION_OUTCOME:COMPLETED:booking-12345678"
    )
    booking = await db.bookings.find_one({"id": "booking-12345678"})

    assert "under your therapist profile" in reply
    assert booking["status"] == "confirmed"



@pytest.mark.asyncio
async def test_unanswered_outcome_prompt_is_flagged_after_24_hours_once():
    db = AsyncMongoMockClient()["booking_outcomes"]
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    await db.bookings.insert_one({
        "id": "booking-12345678", "client_id": "client-1",
        "status": "confirmed",
        "session_outcome_prompt_sent_at": (now - timedelta(hours=25)).isoformat(),
    })

    assert await BookingOutcomeAutomation.flag_unresolved_outcomes(db, now=now) == 1
    assert await BookingOutcomeAutomation.flag_unresolved_outcomes(db, now=now) == 0
    booking = await db.bookings.find_one({"id": "booking-12345678"})
    assert booking["status"] == "confirmed"
    assert booking["session_outcome_followup_required"] is True
    audit = await db.crm_activity_log.find_one({"booking_id": "booking-12345678"})
    assert audit["action"] == "booking_outcome_followup_required"



@pytest.mark.asyncio
async def test_session_without_delivered_prompt_is_flagged_after_24_hours():
    db = AsyncMongoMockClient()["booking_outcomes"]
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    await db.bookings.insert_one({
        "id": "booking-no-prompt", "client_id": "client-1",
        "status": "confirmed",
        "ends_at": (now - timedelta(hours=25)).isoformat(),
    })

    assert await BookingOutcomeAutomation.flag_unresolved_outcomes(db, now=now) == 1
    booking = await db.bookings.find_one({"id": "booking-no-prompt"})
    assert booking["status"] == "confirmed"
    assert booking["session_outcome_followup_required"] is True
    assert booking["session_outcome_followup_reason"] == "therapist_outcome_prompt_not_delivered"
