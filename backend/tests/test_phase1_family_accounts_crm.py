import logging
import pytest
import pytest_asyncio
import bcrypt
from pydantic import ValidationError
from httpx import AsyncClient, ASGITransport
from mongomock_motor import AsyncMongoMockClient

from server import app, USERS_DB, RATE_LIMIT_STORE
from models import (
    CRMClient,
    CRMClientCreate,
    CRMClientUpdate,
    BookingCreateRequest,
)
from services.crm_service import (
    CRMService,
    ClientValidationError,
    AmbiguousMinorMatchError,
)
from services.booking_service import BookingService
from services.therapist_service import DEFAULT_THERAPISTS
from services.setmore_service import SetmoreService, SetmoreError


@pytest_asyncio.fixture
async def mock_db():
    client = AsyncMongoMockClient()
    db = client["test_phase1_family_crm"]
    for t in DEFAULT_THERAPISTS:
        await db.therapists.insert_one(dict(t))
    return db


@pytest_asyncio.fixture
async def api_app(mock_db):
    RATE_LIMIT_STORE.clear()
    app.state.db = mock_db
    USERS_DB["phase1_admin"] = {
        "password_hash": bcrypt.hashpw(b"adminpass123", bcrypt.gensalt()).decode(),
        "role": "admin",
        "name": "Phase 1 Admin",
        "therapist_id": None,
    }
    return app


# ==================== 1 & 2. Adult Registration & Contact Validation ====================

@pytest.mark.asyncio
async def test_adult_registration_and_legacy_defaults(mock_db):
    payload = CRMClientCreate(
        first_name="Ali",
        last_name="Chiwartze",
        email="ali.chiwartze@example.com",
        phone="+267 71 234 567",
        date_of_birth="1985-04-12",
    )
    adult, is_new = await CRMService.find_or_create_client(mock_db, payload.model_dump())

    assert is_new is True
    assert adult.client_number.startswith("FCA-")
    assert adult.is_minor is False
    assert adult.primary_guardian_id is None
    assert adult.guardian_relationship is None
    assert adult.billing_client_id is None
    assert adult.email == "ali.chiwartze@example.com"
    assert adult.phone == "+26771234567"

    # Backward compatibility: legacy document stored without new Phase 1 fields loads cleanly
    await mock_db.crm_clients.insert_one({
        "id": "legacy-adult-1",
        "client_number": "FCA-999001",
        "first_name": "Legacy",
        "last_name": "Client",
        "email": "legacy@example.com",
        "phone": "+26770000001",
        "status": "active",
    })
    loaded = await CRMService.get_client_by_id(mock_db, "legacy-adult-1")
    assert loaded is not None
    assert loaded.is_minor is False
    assert loaded.primary_guardian_id is None
    assert loaded.billing_client_id is None
    assert loaded.guardian_consent_status is None


def test_adult_email_and_phone_validation_remains_strict():
    with pytest.raises(ValidationError):
        CRMClientCreate(
            first_name="NoEmail",
            last_name="Adult",
            phone="+267 71 000 001",
        )

    with pytest.raises(ValidationError):
        CRMClientCreate(
            first_name="BlankEmail",
            last_name="Adult",
            email="",
            phone="+267 71 000 001",
        )

    with pytest.raises(ValidationError):
        CRMClientCreate(
            first_name="NoPhone",
            last_name="Adult",
            email="nophone@example.com",
        )

    with pytest.raises(ValidationError):
        CRMClientCreate(
            first_name="BadEmail",
            last_name="Adult",
            email="not-an-email",
            phone="+267 71 000 001",
        )


# ==================== 3, 4 & 5. Minor Registration, Guardian Validation & Separation ====================

@pytest.mark.asyncio
async def test_minor_registration_without_contact_details_and_independent_profile(mock_db):
    parent, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ali@example.com",
        "phone": "+267 71 111 222",
    })

    minor_payload = CRMClientCreate(
        first_name="Klaus",
        last_name="Chiwartze",
        date_of_birth="2016-08-20",
        is_minor=True,
        primary_guardian_id=parent.id,
        guardian_relationship="parent",
        guardian_consent_status="granted",
    )
    child, is_new = await CRMService.find_or_create_client(
        mock_db, minor_payload.model_dump(), actor_id="admin-1", actor_name="Admin"
    )

    assert is_new is True
    assert child.id != parent.id
    assert child.client_number != parent.client_number
    assert child.is_minor is True
    assert child.primary_guardian_id == parent.id
    assert child.guardian_relationship == "parent"
    assert child.billing_client_id == parent.id
    assert child.guardian_consent_status == "granted"
    assert child.guardian_consent_recorded_at is not None
    assert child.guardian_consent_recorded_by == "admin-1"
    # Must NOT substitute parent's email or phone onto the child
    assert child.email is None
    assert child.phone is None

    # Confirm both records remain completely separate in MongoDB
    total = await mock_db.crm_clients.count_documents({})
    assert total == 2


@pytest.mark.asyncio
async def test_minor_rejected_without_valid_guardian(mock_db):
    # Missing guardian in Pydantic schema
    with pytest.raises(ValidationError):
        CRMClientCreate(
            first_name="Klaus",
            last_name="Chiwartze",
            is_minor=True,
        )

    # Non-existent guardian rejected by CRMService
    with pytest.raises(ClientValidationError, match="was not found"):
        await CRMService.find_or_create_client(mock_db, {
            "first_name": "Klaus",
            "last_name": "Chiwartze",
            "is_minor": True,
            "primary_guardian_id": "non-existent-guardian-id",
        })

    # Minor cannot be assigned as guardian of another minor
    parent, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ali@example.com",
        "phone": "+267 71 111 222",
    })
    first_child, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Klaus",
        "last_name": "Chiwartze",
        "date_of_birth": "2016-08-20",
        "is_minor": True,
        "primary_guardian_id": parent.id,
        "guardian_relationship": "parent",
    })
    with pytest.raises(ClientValidationError, match="minor client cannot be assigned"):
        await CRMService.find_or_create_client(mock_db, {
            "first_name": "Baby",
            "last_name": "Chiwartze",
            "date_of_birth": "2020-01-01",
            "is_minor": True,
            "primary_guardian_id": first_child.id,
        })

    # Archived adult cannot be assigned as guardian
    archived_adult, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Old",
        "last_name": "Account",
        "email": "archived@example.com",
        "phone": "+267 71 999 000",
    })
    await mock_db.crm_clients.update_one({"id": archived_adult.id}, {"$set": {"status": "archived"}})
    with pytest.raises(ClientValidationError, match="archived client cannot be assigned"):
        await CRMService.find_or_create_client(mock_db, {
            "first_name": "Second",
            "last_name": "Child",
            "is_minor": True,
            "primary_guardian_id": archived_adult.id,
        })


# ==================== 6 & 7. Shared Contact Isolation & Adult Deduplication ====================

@pytest.mark.asyncio
async def test_shared_parent_child_contact_details_do_not_collide(mock_db):
    parent, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ali@example.com",
        "phone": "+267 71 111 222",
    })

    # Even if a minor is submitted with the parent's email and phone,
    # it must create an independent child record and NOT match the parent.
    child, is_new = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Klaus",
        "last_name": "Chiwartze",
        "date_of_birth": "2015-03-10",
        "email": "ali@example.com",
        "phone": "+267 71 111 222",
        "is_minor": True,
        "primary_guardian_id": parent.id,
        "guardian_relationship": "parent",
    })

    assert is_new is True
    assert child.id != parent.id
    assert child.is_minor is True
    assert child.primary_guardian_id == parent.id

    # Subsequent adult lookup with the same email/phone must still match Ali, never Klaus
    matched_adult_by_email, is_new_email = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ALI@EXAMPLE.COM",
        "phone": "",
    })
    assert is_new_email is False
    assert matched_adult_by_email.id == parent.id

    matched_adult_by_phone, is_new_phone = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "",
        "phone": "+267-71-111-222",
    })
    assert is_new_phone is False
    assert matched_adult_by_phone.id == parent.id


@pytest.mark.asyncio
async def test_adult_deduplication_preserved(mock_db):
    c1, is_new1 = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Naledi",
        "last_name": "Modise",
        "email": "naledi@example.com",
        "phone": "",
    })
    assert is_new1 is True

    # Matching by normalized email enriches missing phone
    c2, is_new2 = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Naledi",
        "last_name": "Modise",
        "email": "  NALEDI@example.com ",
        "phone": "+267 72 555 666",
    })
    assert is_new2 is False
    assert c2.id == c1.id
    assert c2.phone == "+26772555666"

    # Matching by normalized phone returns same adult
    c3, is_new3 = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Naledi",
        "last_name": "Modise",
        "email": "other@example.com",
        "phone": "+267-72-555-666",
    })
    assert is_new3 is False
    assert c3.id == c1.id


# ==================== 8. Minor Deduplication & Ambiguous Failure ====================

@pytest.mark.asyncio
async def test_minor_deduplication_exact_distinct_and_ambiguous(mock_db):
    parent, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ali@example.com",
        "phone": "+267 71 111 222",
    })

    klaus, is_new1 = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Klaus",
        "last_name": "Chiwartze",
        "date_of_birth": "2016-08-20",
        "is_minor": True,
        "primary_guardian_id": parent.id,
        "guardian_relationship": "parent",
    })
    assert is_new1 is True

    # Exact match (same guardian + normalized name + DOB) returns existing minor
    klaus_again, is_new2 = await CRMService.find_or_create_client(mock_db, {
        "first_name": "  klaus ",
        "last_name": "CHIWARTZE",
        "date_of_birth": "2016-08-20",
        "is_minor": True,
        "primary_guardian_id": parent.id,
    })
    assert is_new2 is False
    assert klaus_again.id == klaus.id

    # Different sibling under same parent creates distinct record
    maya, is_new_maya = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Maya",
        "last_name": "Chiwartze",
        "date_of_birth": "2018-02-14",
        "is_minor": True,
        "primary_guardian_id": parent.id,
        "guardian_relationship": "parent",
    })
    assert is_new_maya is True
    assert maya.id != klaus.id

    # Ambiguous: same name under same guardian WITHOUT DOB must fail safely (no auto-merge)
    with pytest.raises(AmbiguousMinorMatchError):
        await CRMService.find_or_create_client(mock_db, {
            "first_name": "Klaus",
            "last_name": "Chiwartze",
            "is_minor": True,
            "primary_guardian_id": parent.id,
        })

    # Ambiguous: existing minor has NO DOB and new submission has same name + DOB -> must fail safely
    no_dob_child, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Lukas",
        "last_name": "Chiwartze",
        "is_minor": True,
        "primary_guardian_id": parent.id,
    })
    assert no_dob_child.date_of_birth is None

    with pytest.raises(AmbiguousMinorMatchError):
        await CRMService.find_or_create_client(mock_db, {
            "first_name": "Lukas",
            "last_name": "Chiwartze",
            "date_of_birth": "2019-05-05",
            "is_minor": True,
            "primary_guardian_id": parent.id,
        })


@pytest.mark.asyncio
async def test_crm_api_minor_endpoints_and_error_codes(api_app):
    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        login_res = await ac.post("/api/login", json={"username": "phase1_admin", "password": "adminpass123"})
        assert login_res.status_code == 200

        # 1. Create parent via API
        p_res = await ac.post("/api/crm/clients", json={
            "first_name": "Ali",
            "last_name": "Chiwartze",
            "email": "ali.api@example.com",
            "phone": "+267 71 333 444",
        })
        assert p_res.status_code == 200
        parent_id = p_res.json()["id"]

        # 2. Adult without email rejected with 422
        bad_adult = await ac.post("/api/crm/clients", json={
            "first_name": "Bad",
            "last_name": "Adult",
            "phone": "+267 71 000 000",
        })
        assert bad_adult.status_code == 422

        # 3. Minor without email/phone succeeds with valid guardian
        m_res = await ac.post("/api/crm/clients", json={
            "first_name": "Klaus",
            "last_name": "Chiwartze",
            "date_of_birth": "2016-08-20",
            "is_minor": True,
            "primary_guardian_id": parent_id,
            "guardian_relationship": "parent",
            "guardian_consent_status": "granted",
        })
        assert m_res.status_code == 200
        m_data = m_res.json()
        assert m_data["is_minor"] is True
        assert m_data["primary_guardian_id"] == parent_id
        assert m_data["billing_client_id"] == parent_id
        assert m_data["email"] is None
        assert m_data["phone"] is None

        # 4. Minor with unknown guardian returns 400
        bad_minor = await ac.post("/api/crm/clients", json={
            "first_name": "Ghost",
            "last_name": "Child",
            "is_minor": True,
            "primary_guardian_id": "does-not-exist",
        })
        assert bad_minor.status_code == 400

        # 5. Ambiguous minor duplicate (same name, missing DOB) returns 409
        ambig = await ac.post("/api/crm/clients", json={
            "first_name": "Klaus",
            "last_name": "Chiwartze",
            "is_minor": True,
            "primary_guardian_id": parent_id,
        })
        assert ambig.status_code == 409


# ==================== 9. Setmore Safety for Contactless Minors ====================

@pytest.mark.asyncio
async def test_setmore_blocks_first_name_only_matching_for_contactless_minor(mock_db, monkeypatch, caplog):
    parent, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ali@example.com",
        "phone": "+267 71 111 222",
    })
    child, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Klaus",
        "last_name": "Chiwartze",
        "date_of_birth": "2016-08-20",
        "is_minor": True,
        "primary_guardian_id": parent.id,
        "guardian_relationship": "parent",
    })

    customers_called = False

    async def fake_customers(*args, **kwargs):
        nonlocal customers_called
        customers_called = True
        return [{"key": "unrelated-klaus-key", "first_name": "Klaus", "email_id": "stranger@example.com"}]

    monkeypatch.setattr(SetmoreService, "customers", classmethod(lambda cls, *a, **kw: fake_customers(*a, **kw)))

    with caplog.at_level(logging.WARNING):
        with pytest.raises(SetmoreError, match="Cannot reliably match Setmore customer"):
            await SetmoreService.resolve_customer_key(mock_db, child)

    assert customers_called is False
    assert "SETMORE_CUSTOMER_RESOLUTION_BLOCKED" in caplog.text
    assert "reason=missing_contact_identifiers" in caplog.text

    # Explicit setmore_customer_key on a contactless minor still resolves safely
    await mock_db.crm_clients.update_one(
        {"id": child.id}, {"$set": {"setmore_customer_key": "explicit-klaus-key"}}
    )
    resolved = await SetmoreService.resolve_customer_key(mock_db, child)
    assert resolved == "explicit-klaus-key"


@pytest.mark.asyncio
async def test_setmore_does_not_match_unrelated_first_name_row_when_contact_differs(mock_db, monkeypatch):
    adult, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Klaus",
        "last_name": "Adult",
        "email": "klaus.real@example.com",
        "phone": "+267 71 555 000",
    })

    async def fake_customers(cls, first_name, email=None, phone=None):
        # Setmore returns 1 unrelated row sharing first_name but different email/phone
        return [{"key": "unrelated-key", "first_name": "Klaus", "email_id": "other@example.com", "cell_phone": "+26779999999"}]

    created_payloads = []

    async def fake_api(cls, method, path, **kwargs):
        if method == "POST" and path == "/customer/create":
            created_payloads.append(kwargs.get("json"))
            return {"data": {"customer": {"key": "newly-created-key"}}}
        raise AssertionError(f"Unexpected API call: {method} {path}")

    monkeypatch.setattr(SetmoreService, "customers", classmethod(fake_customers))
    monkeypatch.setattr(SetmoreService, "_api", classmethod(fake_api))

    key = await SetmoreService.resolve_customer_key(mock_db, adult)
    assert key == "newly-created-key"
    assert len(created_payloads) == 1
    assert created_payloads[0]["email_id"] == "klaus.real@example.com"


# ==================== 10. Existing Family Booking & Participants Still Work ====================

@pytest.mark.asyncio
async def test_existing_family_booking_with_participants_preserved(mock_db):
    parent, _ = await CRMService.find_or_create_client(mock_db, {
        "first_name": "Ali",
        "last_name": "Chiwartze",
        "email": "ali.family@example.com",
        "phone": "+267 71 444 555",
    })

    req = BookingCreateRequest(
        client_id=parent.id,
        therapist_id="therapist-caroline-sithole",
        session_type="family",
        session_mode="in_person",
        starts_at="2027-02-15T10:00:00Z",
        participants=[
            {"name": "Partner Chiwartze", "participant_role": "partner"},
            {"name": "Klaus Chiwartze", "participant_role": "child"},
        ],
        send_notifications=False,
    )

    booking, err = await BookingService.create_booking(mock_db, req)
    assert err is None
    assert booking is not None
    assert booking.session_type == "family"
    assert len(booking.participants) == 3
    assert {p.participant_role for p in booking.participants} == {"primary_client", "partner", "child"}
