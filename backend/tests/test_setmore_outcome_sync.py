import os
from datetime import datetime, timedelta, timezone

import pytest
from mongomock_motor import AsyncMongoMockClient

from services.setmore_outcome_sync import SetmoreOutcomeSync


@pytest.mark.asyncio
async def test_setmore_cancellation_uses_existing_billing_and_audit_path(monkeypatch):
    from services.booking_service import BookingService

    db = AsyncMongoMockClient()["setmore_outcomes"]
    now = datetime.now(timezone.utc)
    await db.bookings.insert_one({
        "id": "booking-setmore-123", "client_id": "client-1",
        "therapist_id": "therapist-1", "status": "confirmed",
        "session_type": "individual", "session_mode": "in_person",
        "starts_at": (now + timedelta(hours=2)).isoformat(),
        "ends_at": (now + timedelta(hours=3)).isoformat(),
        "setmore_appointment_id": "setmore-appointment-1",
    })
    monkeypatch.setenv("SETMORE_STATUS_SYNC_V2", "true")
    monkeypatch.setenv("SETMORE_REFRESH_TOKEN", "test-refresh-token")

    async def token():
        return "test-access-token"

    async def get_json(url, **kwargs):
        assert url.endswith("/bookings/setmore-appointment-1")
        assert kwargs["headers"]["Authorization"] == "Bearer test-access-token"
        return {"data": {"status": "CANCELLED", "label": ""}}

    monkeypatch.setattr("services.setmore_outcome_sync._access_token", token)
    monkeypatch.setattr("services.setmore_outcome_sync._get_json", get_json)

    updated = await SetmoreOutcomeSync.reconcile_due(db)
    booking = await db.bookings.find_one({"id": "booking-setmore-123"})
    audit = await db.crm_activity_log.find_one({"booking_id": "booking-setmore-123"})

    assert updated == 1
    assert booking["status"] == "late_cancelled_billable"
    assert booking["cancellation_billing_status"] == "billable"
    assert booking["cancelled_by"] == "setmore_sync"
    assert audit["action"] == "booking_cancelled"


@pytest.mark.asyncio
async def test_setmore_polling_is_disabled_unless_explicitly_enabled(monkeypatch):
    db = AsyncMongoMockClient()["setmore_outcomes"]
    monkeypatch.delenv("SETMORE_STATUS_SYNC_V2", raising=False)
    monkeypatch.setenv("SETMORE_REFRESH_TOKEN", "test-refresh-token")

    async def should_not_call():
        raise AssertionError("Setmore token should not be requested when polling is disabled")

    monkeypatch.setattr("services.setmore_outcome_sync._access_token", should_not_call)
    assert await SetmoreOutcomeSync.reconcile_due(db) == 0
