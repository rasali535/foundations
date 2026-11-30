from datetime import datetime, timedelta, timezone
import logging
import pytest
import pytest_asyncio
import bcrypt
from httpx import AsyncClient, ASGITransport
from mongomock_motor import AsyncMongoMockClient

from server import app, USERS_DB, RATE_LIMIT_STORE
from models import BookingCreateRequest, Organisation, OrganisationContact
from services.crm_service import CRMService
from services.intake_service import IntakeService
from services.booking_service import BookingService
from services.corporate_entitlement_service import CorporateEntitlementService
from services.setmore_service import SetmoreService, SetmoreError
from services.notification_service import NotificationService
from services.whatsapp_booking_bot_service import WhatsAppBookingBotService
from services.therapist_service import DEFAULT_THERAPISTS


def _future_slot_iso(days: int = 10, hour: int = 10) -> str:
    dt = (datetime.now(timezone.utc) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )
    # Ensure weekday (Mon-Fri)
    while dt.weekday() >= 5:
        dt += timedelta(days=1)
    return dt.isoformat()


@pytest_asyncio.fixture
async def mock_db():
    client = AsyncMongoMockClient()
    db = client["test_family_guardian_e2e"]
    for t in DEFAULT_THERAPISTS:
        await db.therapists.insert_one(dict(t))
    return db


@pytest_asyncio.fixture
async def api_app(mock_db):
    RATE_LIMIT_STORE.clear()
    app.state.db = mock_db
    USERS_DB["e2e_admin"] = {
        "password_hash": bcrypt.hashpw(b"adminpass123", bcrypt.gensalt()).decode(),
        "role": "admin",
        "name": "E2E Admin",
        "therapist_id": None,
    }
    USERS_DB["e2e_therapist"] = {
        "password_hash": bcrypt.hashpw(b"therapistpass123", bcrypt.gensalt()).decode(),
        "role": "therapist",
        "name": "Caroline Sithole",
        "therapist_id": "therapist-caroline-sithole",
    }
    USERS_DB["e2e_staff"] = {
        "password_hash": bcrypt.hashpw(b"staffpass123", bcrypt.gensalt()).decode(),
        "role": "staff",
        "name": "Front Desk",
        "therapist_id": None,
    }
    return app


def _minor_intake_payload(**overrides):
    base = {
        "full_name": "Klaus Chiwartze",
        "dob": "2016-08-20",
        "gender": "Male",
        "phone": "",
        "email": "",
        "emergency_contact_name": "Ali Chiwartze",
        "emergency_contact_relationship": "Father",
        "emergency_contact_phone": "+26771234567",
        "reason_for_seeking_therapy": "School transition anxiety",
        "support_needed": ["Individual counselling", "Anxiety"],
        "wellbeing_symptoms": ["Anxiety or panic"],
        "safety_screen": {
            "self_harm": "No",
            "harm_others": "No",
            "unsafe_environment": "No",
            "abuse_experienced": "No",
        },
        "consent_acknowledged": True,
        "typed_signature": "Ali Chiwartze",
        "consent_date": "2026-11-30",
        "is_minor_intake": True,
        "guardian_full_name": "Ali Chiwartze",
        "guardian_email": "ali.chiwartze@example.com",
        "guardian_phone": "+26771234567",
        "guardian_relationship": "parent",
    }
    base.update(overrides)
    return base


# ==================== 1. Guardian-Only + Multiple Children + Independent Intakes ====================

@pytest.mark.asyncio
async def test_guardian_only_registration_and_multiple_children_isolation(mock_db):
    guardian, is_new = await CRMService.register_guardian_only(
        mock_db,
        {
            "full_name": "Ali Chiwartze",
            "email": "ali@example.com",
            "phone": "+26771234567",
        },
    )
    assert is_new is True
    assert guardian.record_role == "guardian_only"
    assert await mock_db.crm_intake_submissions.count_documents({"client_id": guardian.id}) == 0

    klaus, _ = await CRMService.register_minor_dependent(
        mock_db,
        guardian_id=guardian.id,
        minor_data={
            "full_name": "Klaus Chiwartze",
            "date_of_birth": "2016-08-20",
            "guardian_relationship": "parent",
            "guardian_consent_status": "granted",
        },
    )
    maya, _ = await CRMService.register_minor_dependent(
        mock_db,
        guardian_id=guardian.id,
        minor_data={
            "full_name": "Maya Chiwartze",
            "date_of_birth": "2018-04-11",
            "guardian_relationship": "parent",
            "guardian_consent_status": "granted",
        },
    )

    dependents = await CRMService.list_dependents_for_guardian(mock_db, guardian.id)
    assert {d.id for d in dependents} == {klaus.id, maya.id}
    assert klaus.email is None and klaus.phone is None
    assert maya.email is None and maya.phone is None
    assert await mock_db.client_relationships.count_documents({"guardian_client_id": guardian.id, "status": "active"}) == 2


# ==================== 2. Guardian-Submitted Private Intake & Booking Roles ====================

@pytest.mark.asyncio
async def test_private_guardian_intake_and_booking_roles(api_app):
    db = api_app.state.db
    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.post("/api/clinical/intake", json=_minor_intake_payload())
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["is_minor"] is True
        assert data["guardian_client_id"] is not None
        assert data["client_id"] != data["guardian_client_id"]
        assert data["payer_type"] == "private_client"

        # Guardian remains guardian_only with zero clinical intakes
        guardian_doc = await db.crm_clients.find_one({"id": data["guardian_client_id"]}, {"_id": 0})
        assert guardian_doc["record_role"] == "guardian_only"
        assert await db.crm_intake_submissions.count_documents({"client_id": data["guardian_client_id"]}) == 0

        # Child has independent intake with submitted_as_role == "guardian"
        child_intakes = await db.crm_intake_submissions.find({"client_id": data["client_id"]}, {"_id": 0}).to_list(10)
        assert len(child_intakes) == 1
        assert child_intakes[0]["submitted_as_role"] == "guardian"
        assert child_intakes[0]["submitted_by_client_id"] == data["guardian_client_id"]

        # Public booking for the child preserves all 5 separated roles
        slot_iso = _future_slot_iso(days=10, hour=10)
        b_res = await ac.post("/api/bookings/public", json={
            "client_id": data["client_id"],
            "session_type": "individual",
            "session_mode": "in_person",
            "starts_at": slot_iso,
            "guardian_client_id": data["guardian_client_id"],
            "payer_type": "private_client",
        })
        assert b_res.status_code == 200, b_res.text
        booking_doc = await db.bookings.find_one({"id": b_res.json()["id"]}, {"_id": 0})
        assert booking_doc["client_id"] == data["client_id"]
        assert booking_doc["guardian_client_id"] == data["guardian_client_id"]
        assert booking_doc["booked_by_client_id"] == data["guardian_client_id"]
        assert booking_doc["payer_type"] == "private_client"
        assert booking_doc["payer_client_id"] == data["guardian_client_id"]
        assert booking_doc["setmore_customer_client_id"] == data["guardian_client_id"]


# ==================== 3. Corporate Dependant Eligibility & Payer Separation ====================

@pytest.mark.asyncio
async def test_corporate_dependant_eligibility_enforcement_and_payer_separation(mock_db):
    org_covered = Organisation(
        id="org-covered",
        name="Covered Corp",
        code="CORP-COV",
        status="active",
        dependant_counselling_enabled=True,
        dependant_max_age=18,
    )
    org_uncovered = Organisation(
        id="org-uncovered",
        name="Uncovered Corp",
        code="CORP-NO",
        status="active",
        dependant_counselling_enabled=False,
    )
    await mock_db.organisations.insert_one(org_covered.model_dump())
    await mock_db.organisations.insert_one(org_uncovered.model_dump())

    emp_contact = OrganisationContact(
        id="contact-emp-1",
        organisation_id="org-covered",
        name="Ali Employee",
        email="ali.emp@covered.com",
        active=True,
    )
    emp_doc = emp_contact.model_dump()
    emp_doc["email_normalized"] = "ali.emp@covered.com"
    await mock_db.organisation_contacts.insert_one(emp_doc)

    # 1. Blocked when org does not enable dependant counselling
    with pytest.raises(ValueError, match="child/dependant counselling benefits enabled"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                organisation_code="CORP-NO",
                guardian_email="ali.emp@covered.com",
            ),
        )

    # 2. Blocked when guardian is not on active employee roster
    with pytest.raises(ValueError, match="active registered employees"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                organisation_code="CORP-COV",
                guardian_email="outsider@gmail.com",
            ),
        )

    # 3. Blocked when child exceeds dependant_max_age
    with pytest.raises(ValueError, match="up to age 18"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                organisation_code="CORP-COV",
                guardian_email="ali.emp@covered.com",
                dob="2000-01-01",
            ),
        )

    # 4. Allowed for eligible active employee's child -> employer is payer, guardian is responsible contact
    result = await IntakeService.process_intake_submission(
        mock_db,
        _minor_intake_payload(
            organisation_code="CORP-COV",
            guardian_email="ali.emp@covered.com",
            dob="2015-06-15",
        ),
    )
    assert result["payer_type"] == "organisation"
    child_id = result["client_id"]
    guardian_id = result["guardian_client_id"]

    booking, err = await BookingService.create_booking_request(
        mock_db,
        BookingCreateRequest(
            client_id=child_id,
            session_type="individual",
            session_mode="virtual",
            starts_at=_future_slot_iso(days=12, hour=11),
            guardian_client_id=guardian_id,
            booked_by_client_id=guardian_id,
            payer_type="organisation",
            organisation_id="org-covered",
            send_notifications=False,
            source="website_intake",
        ),
    )
    assert err is None
    assert booking.client_id == child_id
    assert booking.guardian_client_id == guardian_id
    assert booking.payer_type == "organisation"
    assert booking.organisation_id == "org-covered"
    assert booking.payer_client_id is None
    assert booking.setmore_customer_client_id == guardian_id


# ==================== 4. WhatsApp Child Registration, Child Booking & Shared CRM Records ====================

@pytest.mark.asyncio
async def test_whatsapp_child_registration_booking_shared_records_and_handoff(mock_db, monkeypatch):
    # Pre-existing registered guardian (no clinical intake required)
    guardian, _ = await CRMService.register_guardian_only(
        mock_db,
        {
            "full_name": "Ali Chiwartze",
            "email": "ali.wa@example.com",
            "phone": "+26771234567",
        },
    )
    sender = "+26771234567"

    # Open menu -> verify options 7 & 8 and booking menu options 1-6
    r0 = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "MENU")
    assert "7. Register a child/dependant" in r0
    assert "8. Book for a registered child" in r0

    # Via booking menu (1 -> 1 -> choose_type shows 1-6)
    await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "1")
    r_type = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "1")
    assert "4. Register a child/dependant" in r_type
    assert "5. Book for a registered child" in r_type
    assert "6. Speak to the team" in r_type

    # Option 4: Register a child/dependant
    r_name = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "4")
    assert "child's full name" in r_name.lower()

    r_dob = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "Klaus Chiwartze")
    assert "YYYY-MM-DD" in r_dob

    r_rel = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "2016-08-20")
    assert "1. Parent" in r_rel

    r_consent = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "1")
    assert "Reply YES" in r_consent

    r_done = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "YES")
    assert "Klaus has been registered" in r_done
    assert "/intake?minor=1&token=" in r_done
    assert "child=" not in r_done
    assert "clinical intake is never collected over WhatsApp" in r_done

    # Extract cryptographically secure token from WhatsApp reply
    import re
    token_match = re.search(r"token=([A-Za-z0-9_-]{20,})", r_done)
    assert token_match is not None
    raw_intake_token = token_match.group(1)

    # Confirm child exists in shared CRM and website intake reuses the SAME record via secure token
    dependents = await CRMService.list_dependents_for_guardian(mock_db, guardian.id)
    assert len(dependents) == 1
    klaus = dependents[0]

    intake_res = await IntakeService.process_intake_submission(
        mock_db,
        _minor_intake_payload(
            child_intake_token=raw_intake_token,
            guardian_email="ali.wa@example.com",
            guardian_phone="+26771234567",
        ),
    )
    assert intake_res["client_id"] == klaus.id
    assert await mock_db.crm_clients.count_documents({"primary_guardian_id": guardian.id}) == 1

    # Mock slot options for WhatsApp child booking flow
    future_start = _future_slot_iso(days=14, hour=10)
    future_end = _future_slot_iso(days=14, hour=11)

    async def fake_slot_options(db, client_doc, mode, session_type):
        return [{"starts_at": future_start, "ends_at": future_end, "therapist_id": "therapist-caroline-sithole", "therapist_name": "Caroline Sithole"}]

    monkeypatch.setattr(WhatsAppBookingBotService, "_slot_options", staticmethod(fake_slot_options))

    # Option 8: Book for a registered child
    r_kids = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "8")
    assert "1. Klaus Chiwartze" in r_kids

    r_mode = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "1")
    assert "Booking for Klaus" in r_mode

    r_slots = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "2")  # Virtual
    assert "Reply" in r_slots

    r_confirm_prompt = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "1")
    assert "Confirm" in r_confirm_prompt

    r_booked = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "1")
    assert "Klaus" in r_booked
    assert "received" in r_booked.lower()

    booked_doc = await mock_db.bookings.find_one({"client_id": klaus.id}, {"_id": 0})
    assert booked_doc is not None
    assert booked_doc["guardian_client_id"] == guardian.id
    assert booked_doc["booked_by_client_id"] == guardian.id
    assert booked_doc["payer_type"] == "private_client"
    assert booked_doc["setmore_customer_client_id"] == guardian.id

    # Option 6: Human handoff still works
    r_handoff = await WhatsAppBookingBotService.handle_inbound(mock_db, sender, "6")
    assert "FCA administration has been notified" in r_handoff


# ==================== 5. Setmore Guardian Customer Resolution & Safety ====================

@pytest.mark.asyncio
async def test_setmore_uses_guardian_customer_for_minor_appointments(mock_db, monkeypatch):
    guardian, _ = await CRMService.register_guardian_only(
        mock_db,
        {
            "full_name": "Ali Chiwartze",
            "email": "ali.setmore@example.com",
            "phone": "+26771234567",
        },
    )
    await mock_db.crm_clients.update_one(
        {"id": guardian.id},
        {"$set": {"setmore_customer_key": "setmore-guardian-ali-key"}},
    )
    klaus, _ = await CRMService.register_minor_dependent(
        mock_db,
        guardian_id=guardian.id,
        minor_data={
            "full_name": "Klaus Chiwartze",
            "date_of_birth": "2016-08-20",
            "guardian_relationship": "parent",
            "guardian_consent_status": "granted",
        },
    )

    booking = {
        "id": "booking-minor-setmore-1",
        "client_id": klaus.id,
        "guardian_client_id": guardian.id,
        "setmore_customer_client_id": guardian.id,
        "therapist_id": "therapist-caroline-sithole",
        "session_type": "individual",
        "session_mode": "in_person",
        "starts_at": _future_slot_iso(days=15, hour=10),
        "ends_at": _future_slot_iso(days=15, hour=11),
    }
    await mock_db.bookings.insert_one(dict(booking))

    captured_customer_keys = []

    async def fake_staff_key(cls, db, tid):
        return "staff-key-caroline"

    async def fake_service_key(cls, db, stype, smode, funding_scope="private"):
        return "service-key-ind"

    async def fake_api(cls, method, path, **kwargs):
        if method == "POST" and path == "/appointment/create":
            captured_customer_keys.append(kwargs["json"]["customer_key"])
            return {"data": {"appointment": {"key": "appt-key-123"}}}
        raise AssertionError(f"Unexpected Setmore call: {method} {path}")

    monkeypatch.setattr(SetmoreService, "resolve_staff_key", classmethod(fake_staff_key))
    monkeypatch.setattr(SetmoreService, "resolve_service_key", classmethod(fake_service_key))
    monkeypatch.setattr(SetmoreService, "_api", classmethod(fake_api))

    sync = await SetmoreService.create_appointment_for_booking(mock_db, booking, klaus)
    assert sync["customer_key"] == "setmore-guardian-ali-key"
    assert captured_customer_keys == ["setmore-guardian-ali-key"]
    # Child must NOT have been given a separate Setmore customer
    refreshed_klaus = await mock_db.crm_clients.find_one({"id": klaus.id}, {"_id": 0})
    assert refreshed_klaus.get("setmore_customer_key") is None


# ==================== 6. Guardian Notification Routing & CRM Privacy RBAC ====================

@pytest.mark.asyncio
async def test_guardian_notification_routing_and_therapist_privacy_isolation(api_app):
    db = api_app.state.db
    guardian, _ = await CRMService.find_or_create_client(db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ali.notify@example.com",
        "phone": "+26771234567",
    })
    # Adult guardian also has their own separate intake
    await db.crm_intake_submissions.insert_one({
        "id": "guardian-private-intake",
        "client_id": guardian.id,
        "client_number": guardian.client_number,
        "submission_data": {"reason_for_seeking_therapy": "Parent confidential issue"},
        "triage_level": "ROUTINE_COUNSELLING",
        "is_high_risk": False,
        "created_at": "2026-11-30T10:00:00+00:00",
    })

    klaus, _ = await CRMService.register_minor_dependent(
        db,
        guardian_id=guardian.id,
        minor_data={
            "full_name": "Klaus Chiwartze",
            "date_of_birth": "2016-08-20",
            "guardian_relationship": "parent",
            "guardian_consent_status": "granted",
        },
    )

    # Notification recipient for contactless minor resolves to guardian
    recipient, minor_name = await NotificationService.resolve_notification_recipient(db, klaus)
    assert recipient.id == guardian.id
    assert recipient.email == "ali.notify@example.com"
    assert recipient.phone == "+26771234567"
    assert minor_name == "Klaus"

    # Assign Caroline ONLY to Klaus's booking (NOT to Ali)
    booking, err = await BookingService.create_booking(
        db,
        BookingCreateRequest(
            client_id=klaus.id,
            therapist_id="therapist-caroline-sithole",
            session_type="individual",
            session_mode="in_person",
            starts_at=_future_slot_iso(days=16, hour=10),
            send_notifications=False,
        ),
    )
    assert err is None

    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        # Therapist can view Klaus's profile (with guardian contact metadata)
        await ac.post("/api/login", json={"username": "e2e_therapist", "password": "therapistpass123"})
        klaus_res = await ac.get(f"/api/crm/clients/{klaus.id}")
        assert klaus_res.status_code == 200
        assert klaus_res.json()["primary_guardian"]["id"] == guardian.id

        # Therapist CANNOT access Ali's profile or Ali's confidential intakes (403!)
        ali_res = await ac.get(f"/api/crm/clients/{guardian.id}")
        assert ali_res.status_code == 403
        ali_intakes_res = await ac.get(f"/api/crm/clients/{guardian.id}/intakes")
        assert ali_intakes_res.status_code == 403

        # Staff CANNOT access Klaus's clinical intakes (403!)
        await ac.post("/api/login", json={"username": "e2e_staff", "password": "staffpass123"})
        staff_intakes = await ac.get(f"/api/crm/clients/{klaus.id}/intakes")
        assert staff_intakes.status_code == 403


# ==================== 7. Cryptographic Child Intake Token Security ====================

@pytest.mark.asyncio
async def test_child_intake_token_security_rejects_missing_invalid_altered_expired_reused_and_cross_guardian(mock_db):
    from services.child_intake_token_service import ChildIntakeTokenService

    guardian_a, _ = await CRMService.register_guardian_only(
        mock_db,
        {"full_name": "Ali Chiwartze", "email": "ali.a@example.com", "phone": "+26771111111"},
    )
    guardian_b, _ = await CRMService.register_guardian_only(
        mock_db,
        {"full_name": "Other Parent", "email": "other.b@example.com", "phone": "+26772222222"},
    )
    klaus, _ = await CRMService.register_minor_dependent(
        mock_db,
        guardian_id=guardian_a.id,
        minor_data={"full_name": "Klaus Chiwartze", "date_of_birth": "2016-08-20", "guardian_relationship": "parent"},
    )
    maya, _ = await CRMService.register_minor_dependent(
        mock_db,
        guardian_id=guardian_a.id,
        minor_data={"full_name": "Maya Chiwartze", "date_of_birth": "2018-04-11", "guardian_relationship": "parent"},
    )

    # 1. Child ID alone without token MUST be rejected
    with pytest.raises(ValueError, match="authorisation token is required"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                dependent_client_id=klaus.id,
                guardian_email="ali.a@example.com",
                guardian_phone="+26771111111",
            ),
        )

    # 2. Invalid / forged token MUST be rejected
    with pytest.raises(ValueError, match="Invalid child intake authorisation token"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                child_intake_token="forged-invalid-token-1234567890",
                guardian_email="ali.a@example.com",
                guardian_phone="+26771111111",
            ),
        )

    # 3. Altered child ID mismatching valid token MUST be rejected
    tok_klaus = await ChildIntakeTokenService.issue(mock_db, guardian_a.id, klaus.id)
    with pytest.raises(ValueError, match="does not match the specified child"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                dependent_client_id=maya.id,
                child_intake_token=tok_klaus,
                guardian_email="ali.a@example.com",
                guardian_phone="+26771111111",
            ),
        )

    # 4. Cross-guardian submission (Guardian B using Guardian A's token) MUST be rejected
    with pytest.raises(ValueError, match="not authorised for the guardian account"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                child_intake_token=tok_klaus,
                guardian_full_name="Other Parent",
                guardian_email="other.b@example.com",
                guardian_phone="+26772222222",
            ),
        )

    # 5. Valid single-use token succeeds once, and replay/reuse MUST be rejected
    ok_res = await IntakeService.process_intake_submission(
        mock_db,
        _minor_intake_payload(
            child_intake_token=tok_klaus,
            guardian_email="ali.a@example.com",
            guardian_phone="+26771111111",
        ),
    )
    assert ok_res["client_id"] == klaus.id

    with pytest.raises(ValueError, match="already been used"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                child_intake_token=tok_klaus,
                guardian_email="ali.a@example.com",
                guardian_phone="+26771111111",
            ),
        )

    # 6. Expired token MUST be rejected
    expired_tok = await ChildIntakeTokenService.issue(mock_db, guardian_a.id, maya.id, ttl_hours=-1)
    with pytest.raises(ValueError, match="expired"):
        await IntakeService.process_intake_submission(
            mock_db,
            _minor_intake_payload(
                full_name="Maya Chiwartze",
                dob="2018-04-11",
                child_intake_token=expired_tok,
                guardian_email="ali.a@example.com",
                guardian_phone="+26771111111",
            ),
        )


# ==================== 8. Corporate Shared vs Separate Dependant Allocation ====================

@pytest.mark.asyncio
async def test_corporate_dependant_shared_vs_separate_allocation(mock_db):
    # A. Shared allocation (dependant_shares_employee_allocation=True)
    org_shared = Organisation(
        id="org-shared",
        name="Shared Pool Corp",
        code="CORP-SHR",
        status="active",
        dependant_counselling_enabled=True,
        dependant_shares_employee_allocation=True,
    )
    await mock_db.organisations.insert_one(org_shared.model_dump())
    c_shared = OrganisationContact(
        id="contact-shared-1",
        organisation_id="org-shared",
        name="Parent Shared",
        email="shared@corp.com",
        active=True,
        base_session_allocation=4,
    ).model_dump()
    c_shared["email_normalized"] = "shared@corp.com"
    await mock_db.organisation_contacts.insert_one(c_shared)

    parent_s, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Parent", "last_name": "Shared",
        "email": "shared@corp.com", "phone": "+26771000001",
        "organisation_id": "org-shared", "organisation_name": "Shared Pool Corp",
        "organisation_contact_id": "contact-shared-1",
    })
    child_s, _ = await CRMService.register_minor_dependent(mock_db, parent_s.id, {
        "full_name": "Child Shared", "date_of_birth": "2016-05-01",
        "organisation_id": "org-shared", "organisation_name": "Shared Pool Corp",
        "organisation_contact_id": "contact-shared-1",
    })

    # Seed 2 bookings for parent + 2 bookings for child in the same month (2027-03)
    for idx, cid in enumerate([parent_s.id, parent_s.id, child_s.id, child_s.id]):
        await mock_db.bookings.insert_one({
            "id": f"b-shared-{idx}",
            "client_id": cid,
            "organisation_id": "org-shared",
            "starts_at": f"2027-03-{5 + idx * 7:02d}T10:00:00+00:00",
            "ends_at": f"2027-03-{5 + idx * 7:02d}T11:00:00+00:00",
            "status": "confirmed",
        })

    rem_shared = await CorporateEntitlementService.remaining_for_client(
        mock_db, child_s, reference="2027-03-28T10:00:00+00:00"
    )
    assert rem_shared["used"] == 4
    assert rem_shared["remaining"] == 0

    # B. Separate allocation (dependant_shares_employee_allocation=False)
    org_sep = Organisation(
        id="org-sep",
        name="Separate Pool Corp",
        code="CORP-SEP",
        status="active",
        dependant_counselling_enabled=True,
        dependant_shares_employee_allocation=False,
    )
    await mock_db.organisations.insert_one(org_sep.model_dump())
    c_sep = OrganisationContact(
        id="contact-sep-1",
        organisation_id="org-sep",
        name="Parent Separate",
        email="sep@corp.com",
        active=True,
        base_session_allocation=4,
    ).model_dump()
    c_sep["email_normalized"] = "sep@corp.com"
    await mock_db.organisation_contacts.insert_one(c_sep)

    parent_sep, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Parent", "last_name": "Separate",
        "email": "sep@corp.com", "phone": "+26771000002",
        "organisation_id": "org-sep", "organisation_name": "Separate Pool Corp",
        "organisation_contact_id": "contact-sep-1",
    })
    child_sep, _ = await CRMService.register_minor_dependent(mock_db, parent_sep.id, {
        "full_name": "Child Separate", "date_of_birth": "2016-05-01",
        "organisation_id": "org-sep", "organisation_name": "Separate Pool Corp",
        "organisation_contact_id": "contact-sep-1",
    })

    # Seed 4 bookings for parent in 2027-03 -> child still has 4 remaining!
    for idx in range(4):
        await mock_db.bookings.insert_one({
            "id": f"b-sep-parent-{idx}",
            "client_id": parent_sep.id,
            "organisation_id": "org-sep",
            "starts_at": f"2027-03-{2 + idx * 7:02d}T10:00:00+00:00",
            "ends_at": f"2027-03-{2 + idx * 7:02d}T11:00:00+00:00",
            "status": "confirmed",
        })

    rem_sep_child = await CorporateEntitlementService.remaining_for_client(
        mock_db, child_sep, reference="2027-03-28T10:00:00+00:00"
    )
    assert rem_sep_child["used"] == 0
    assert rem_sep_child["remaining"] == 4


# ==================== 9. Ambiguous WhatsApp Phone Safety ====================

@pytest.mark.asyncio
async def test_whatsapp_ambiguous_guardian_phone_pauses_safely(mock_db):
    # Two adult records sharing the same family phone number
    await mock_db.crm_clients.insert_many([
        {"id": "adult-1", "client_number": "FCA-900001", "first_name": "ParentA", "last_name": "One", "email": "a@example.com", "phone": "+26771999999", "status": "active", "is_minor": False},
        {"id": "adult-2", "client_number": "FCA-900002", "first_name": "ParentB", "last_name": "Two", "email": "b@example.com", "phone": "+26771999999", "status": "active", "is_minor": False},
    ])
    reply = await WhatsAppBookingBotService.handle_inbound(mock_db, "+26771999999", "MENU")
    assert "more than one FCA client record" in reply
    assert "paused" in reply.lower()
