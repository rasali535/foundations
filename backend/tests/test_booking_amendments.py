from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from routers.booking_router import BookingAmendmentRequest, amend_booking_type


def _request(db):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db)))


async def _booking(db, **overrides):
    starts = datetime.now(timezone.utc) + timedelta(days=7)
    doc = {
        "id": "booking-amend-1",
        "client_id": "client-1",
        "session_type": "individual",
        "session_mode": "virtual",
        "starts_at": starts.isoformat(),
        "ends_at": (starts + timedelta(hours=1)).isoformat(),
        "status": "confirmed",
        "participants": [],
    }
    doc.update(overrides)
    await db.bookings.insert_one(doc)
    return doc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("old_type", "new_type"),
    [
        ("individual", "couple"),
        ("individual", "family"),
        ("couple", "family"),
        ("family", "individual"),
        ("family", "couple"),
        ("couple", "individual"),
    ],
)
async def test_admin_can_amend_booking_type_and_audit_change(old_type, new_type):
    client = AsyncMongoMockClient()
    db = client["booking_amendment"]
    await _booking(db, session_type=old_type, participants=[{"client_id": "client-1", "name": "Test Client"}])
    user = {"user_id": "admin-1", "name": "Booking Admin", "role": "admin"}

    updated = await amend_booking_type(
        "booking-amend-1",
        BookingAmendmentRequest(session_type=new_type, reason="Client requested a change"),
        _request(db),
        user,
    )

    assert updated.id == "booking-amend-1"
    assert updated.session_type == new_type
    assert updated.starts_at
    assert len(updated.participants) == 1
    audit = await db.crm_activity_log.find_one({"booking_id": "booking-amend-1"}, {"_id": 0})
    assert audit["action"] == "booking_type_amended"
    assert audit["metadata"]["previous_session_type"] == old_type
    assert audit["metadata"]["new_session_type"] == new_type
    assert audit["metadata"]["reason"] == "Client requested a change"


@pytest.mark.asyncio
async def test_amendment_allows_setmore_linked_booking_and_preserves_appointment():
    client = AsyncMongoMockClient()
    db = client["booking_amendment_setmore"]
    starts = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    ends = (datetime.now(timezone.utc) + timedelta(days=7, hours=1)).isoformat()
    await _booking(
        db,
        setmore_appointment_id="setmore-appointment-1",
        setmore_service_key="setmore-service-1",
        starts_at=starts,
        ends_at=ends,
    )

    updated = await amend_booking_type(
        "booking-amend-1",
        BookingAmendmentRequest(session_type="couple", reason="Partner will attend"),
        _request(db),
        {"user_id": "admin-1", "name": "Admin", "role": "admin"},
    )

    assert updated.session_type == "couple"
    assert updated.setmore_appointment_id == "setmore-appointment-1"
    assert updated.setmore_service_key == "setmore-service-1"
    assert updated.starts_at == starts
    assert updated.ends_at == ends


@pytest.mark.asyncio
async def test_amendment_rejects_issued_invoice():
    client = AsyncMongoMockClient()
    db = client["booking_amendment_invoice"]
    await _booking(db, active_invoice_id="invoice-1")
    await db.invoices.insert_one({"id": "invoice-1", "status": "issued", "invoice_number": "INV-001"})

    with pytest.raises(HTTPException) as exc:
        await amend_booking_type(
            "booking-amend-1",
            BookingAmendmentRequest(session_type="family", reason="Family requested to attend"),
            _request(db),
            {"user_id": "admin-1", "name": "Admin", "role": "admin"},
        )

    assert exc.value.status_code == 409
    stored = await db.bookings.find_one({"id": "booking-amend-1"})
    assert stored["session_type"] == "individual"


@pytest.mark.asyncio
async def test_amendment_rejects_non_admin_role():
    client = AsyncMongoMockClient()
    db = client["booking_amendment_auth"]
    await _booking(db)

    with pytest.raises(HTTPException) as exc:
        await amend_booking_type(
            "booking-amend-1",
            BookingAmendmentRequest(session_type="couple", reason="Partner will attend"),
            _request(db),
            {"user_id": "therapist-1", "name": "Therapist", "role": "therapist"},
        )

    assert exc.value.status_code == 403
