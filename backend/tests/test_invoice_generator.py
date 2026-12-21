import pytest
import pytest_asyncio
import bcrypt
from httpx import AsyncClient, ASGITransport
from mongomock_motor import AsyncMongoMockClient
from decimal import Decimal

from server import app, USERS_DB, RATE_LIMIT_STORE
from models import (
    Therapist, Organisation, OrganisationUser, CRMClient, Booking,
    SESSION_RATES, DEFAULT_CURRENCY
)
from services.billing_service import BillingService

FORBIDDEN_INVOICE_PII = {
    "first_name", "last_name", "client_name", "email", "phone",
    "client_id", "client_number", "booking_id", "therapist_id",
    "therapist_name", "intake_id", "clinical", "triage_level"
}

ALLOWED_BUSINESS_CONTACT_PATHS = {
    "invoice.issuer_details.email",
    "invoice.issuer_details.phone",
    "invoice.bill_to_details.email",
    "invoice.bill_to_details.phone",
}

def scan_for_pii(obj, path=""):
    findings = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            curr_path = f"{path}.{k}" if path else k
            if k.lower() in FORBIDDEN_INVOICE_PII and curr_path not in ALLOWED_BUSINESS_CONTACT_PATHS:
                findings.append(f"Forbidden PII key found: '{curr_path}'")
            findings.extend(scan_for_pii(v, curr_path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            findings.extend(scan_for_pii(item, f"{path}[{idx}]"))
    return findings


@pytest_asyncio.fixture
async def billing_test_app():
    RATE_LIMIT_STORE.clear()
    client = AsyncMongoMockClient()
    mock_db = client["test_foundations_db"]
    app.state.db = mock_db

    # Seed system users
    USERS_DB.clear()
    USERS_DB["admin"] = {
        "password_hash": bcrypt.hashpw(b"adminpass123", bcrypt.gensalt()).decode(),
        "role": "admin",
        "name": "FCA Operations Admin",
        "therapist_id": None
    }
    USERS_DB["therapist1"] = {
        "password_hash": bcrypt.hashpw(b"therapistpass", bcrypt.gensalt()).decode(),
        "role": "therapist",
        "name": "Staff Therapist",
        "therapist_id": "th-01"
    }

    # Seed Organisation A
    org_a = Organisation(
        id="org-test-a",
        name="Corporate Client A",
        code="CORP-A",
        status="active",
        allocated_sessions=100
    )
    await mock_db.organisations.insert_one(org_a.model_dump())

    # Seed Organisation B
    org_b = Organisation(
        id="org-test-b",
        name="Corporate Client B",
        code="CORP-B",
        status="active",
        allocated_sessions=50
    )
    await mock_db.organisations.insert_one(org_b.model_dump())

    # Seed HR User for Org A
    hr_a = OrganisationUser(
        id="hr-user-a",
        organisation_id="org-test-a",
        user_id="hr_user_a",
        email="hr_a@corp-a.com",
        name="HR Director A",
        role="hr_admin",
        password_hash=bcrypt.hashpw(b"hrpassA123!", bcrypt.gensalt()).decode()
    )
    await mock_db.organisation_users.insert_one(hr_a.model_dump())
    USERS_DB["hr_user_a"] = {
        "password_hash": hr_a.password_hash,
        "role": "hr_admin",
        "name": "HR Director A",
        "organisation_id": "org-test-a"
    }

    # Seed HR User for Org B
    hr_b = OrganisationUser(
        id="hr-user-b",
        organisation_id="org-test-b",
        user_id="hr_user_b",
        email="hr_b@corp-b.com",
        name="HR Director B",
        role="hr_admin",
        password_hash=bcrypt.hashpw(b"hrpassB123!", bcrypt.gensalt()).decode()
    )
    await mock_db.organisation_users.insert_one(hr_b.model_dump())
    USERS_DB["hr_user_b"] = {
        "password_hash": hr_b.password_hash,
        "role": "hr_admin",
        "name": "HR Director B",
        "organisation_id": "org-test-b"
    }

    return app, mock_db


@pytest.mark.asyncio
async def test_billing_rates_and_calculation():
    """Verify centralized rates and exact Decimal financial arithmetic: 10 Individual + 3 Couple + 2 Family = BWP 6,500.00"""
    assert SESSION_RATES["individual"] == Decimal("350.00")
    assert SESSION_RATES["couple"] == Decimal("600.00")
    assert SESSION_RATES["family"] == Decimal("600.00")

    counts = {
        "individual": 10,
        "couple": 3,
        "family": 2
    }
    items, subtotal, total, total_sessions = BillingService.calculate_totals(counts)

    assert total_sessions == 15
    assert subtotal == Decimal("6500.00")
    assert total == Decimal("6500.00")

    item_dict = {it.session_type: it for it in items}
    assert item_dict["individual"].quantity == 10
    assert item_dict["individual"].unit_price == 350.0
    assert item_dict["individual"].line_total == 3500.0

    assert item_dict["couple"].quantity == 3
    assert item_dict["couple"].unit_price == 600.0
    assert item_dict["couple"].line_total == 1800.0

    assert item_dict["family"].quantity == 2
    assert item_dict["family"].unit_price == 600.0
    assert item_dict["family"].line_total == 1200.0


@pytest.mark.asyncio
async def test_billable_hours_round_up_and_keep_couple_rate():
    bookings = [
        {"session_type": "individual", "starts_at": "2026-10-01T10:00:00+00:00", "ends_at": "2026-10-01T11:30:00+00:00"},
        {"session_type": "couple", "starts_at": "2026-10-01T12:00:00+00:00", "ends_at": "2026-10-01T14:00:00+00:00"},
        {"session_type": "couple", "starts_at": "2026-10-02T12:00:00+00:00", "ends_at": "2026-10-02T14:01:00+00:00"},
        {"session_type": "couple", "starts_at": "2026-10-03T12:00:00+00:00", "ends_at": "2026-10-03T14:15:00+00:00"},
    ]
    counts = BillingService._billable_hour_counts(bookings)
    assert counts == {"individual": 2, "couple": 7}
    items, subtotal, total, billable_hours = BillingService.calculate_totals(
        counts,
        rates={"individual": Decimal("350.00"), "couple": Decimal("600.00"), "family": Decimal("600.00")},
    )
    item_map = {item.session_type: item for item in items}
    assert item_map["couple"].quantity == 7
    assert item_map["couple"].unit_price == 600.0
    assert item_map["couple"].line_total == 4200.0
    assert item_map["individual"].line_total == 700.0
    assert billable_hours == 9
    assert total == subtotal == Decimal("4900.00")


@pytest.mark.asyncio
async def test_billable_status_enforcement(billing_test_app):
    """Verify only status = 'completed' sessions are billable; pending, confirmed, cancelled, rescheduled, no_show are excluded."""
    app, db = billing_test_app

    # Create client for Org A
    client_a = CRMClient(
        id="client-a-1",
        first_name="Alice",
        last_name="Smith",
        email="alice@corp-a.com",
        phone="+26771000001",
        client_number="FCA-001",
        organisation_id="org-test-a"
    )
    await db.crm_clients.insert_one(client_a.model_dump())

    # Create bookings with various statuses
    statuses = ["completed", "confirmed", "pending", "cancelled", "rescheduled", "no_show"]
    for idx, st in enumerate(statuses):
        b = Booking(
            id=f"booking-status-{idx}",
            client_id="client-a-1",
            therapist_id="th-01",
            session_type="individual",
            session_mode="in_person",
            starts_at="2026-09-15T10:00:00Z",
            ends_at="2026-09-15T11:00:00Z",
            status=st
        )
        await db.bookings.insert_one(b.model_dump())

    # Query uninvoiced completed sessions
    eligible = await BillingService.get_uninvoiced_completed_sessions(
        db, organisation_id="org-test-a", start_date="2026-09-01", end_date="2026-09-30"
    )

    assert len(eligible) == 1
    assert eligible[0]["id"] == "booking-status-0"
    assert eligible[0]["status"] == "completed"


@pytest.mark.asyncio
async def test_duplicate_billing_prevention(billing_test_app):
    """Verify that generating an invoice links completed bookings, and subsequent generation excludes already-billed sessions."""
    app, db = billing_test_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})

        # Create client for Org A
        client = CRMClient(
            id="client-dup-test",
            first_name="Bob",
            last_name="Test",
            email="bob@corp-a.com",
            phone="+26771000002",
            client_number="FCA-002",
            organisation_id="org-test-a"
        )
        await db.crm_clients.insert_one(client.model_dump())

        # Seed 5 completed sessions
        for i in range(5):
            b = Booking(
                id=f"booking-dup-{i}",
                client_id="client-dup-test",
                therapist_id="th-01",
                session_type="individual",
                session_mode="in_person",
                starts_at=f"2026-09-0{i+1}T10:00:00Z",
                ends_at=f"2026-09-0{i+1}T11:00:00Z",
                status="completed"
            )
            await db.bookings.insert_one(b.model_dump())

        # Preview invoice: should show 5 sessions, BWP 1,750
        prev_resp = await ac.get(
            "/api/invoices/preview?organisation_id=org-test-a&billing_period_start=2026-09-01&billing_period_end=2026-09-30"
        )
        assert prev_resp.status_code == 200
        prev_data = prev_resp.json()
        assert prev_data["total_sessions"] == 5
        assert prev_data["total"] == 1750.0

        # Generate draft invoice
        gen_resp = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-a",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30",
            "due_date": "2026-10-15"
        })
        assert gen_resp.status_code == 201
        inv_data = gen_resp.json()["invoice"]
        inv_id = inv_data["id"]
        assert inv_data["invoice_number"].startswith("FCA-INV-2026-")
        assert inv_data["total"] == 1750.0

        # Verify bookings in DB now have active_invoice_id set
        for i in range(5):
            b_doc = await db.bookings.find_one({"id": f"booking-dup-{i}"})
            assert b_doc.get("active_invoice_id") == inv_id

        # Attempt second preview: MUST show 0 sessions remaining
        prev_resp2 = await ac.get(
            "/api/invoices/preview?organisation_id=org-test-a&billing_period_start=2026-09-01&billing_period_end=2026-09-30"
        )
        assert prev_resp2.status_code == 200
        assert prev_resp2.json()["total_sessions"] == 0
        assert prev_resp2.json()["total"] == 0.0

        # Attempt second invoice creation: MUST be rejected with 400 Bad Request
        gen_resp2 = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-a",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30"
        })
        assert gen_resp2.status_code == 400
        assert "No eligible completed uninvoiced sessions" in gen_resp2.json()["detail"]


@pytest.mark.asyncio
async def test_organisation_isolation(billing_test_app):
    """Verify Org A invoice strictly includes Org A sessions, and HR user from Org A cannot access Org B invoices."""
    app, db = billing_test_app

    # Create clients for Org A and Org B
    client_a = CRMClient(id="client-iso-a", first_name="A", last_name="A", email="a@a.com", phone="+26771", client_number="FCA-A", organisation_id="org-test-a")
    client_b = CRMClient(id="client-iso-b", first_name="B", last_name="B", email="b@b.com", phone="+26772", client_number="FCA-B", organisation_id="org-test-b")
    await db.crm_clients.insert_many([client_a.model_dump(), client_b.model_dump()])

    # Seed 10 sessions for Org A
    for i in range(10):
        b = Booking(
            id=f"b-org-a-{i}", client_id="client-iso-a", therapist_id="th-01",
            session_type="individual", session_mode="in_person",
            starts_at="2026-09-10T10:00:00Z", ends_at="2026-09-10T11:00:00Z", status="completed"
        )
        await db.bookings.insert_one(b.model_dump())

    # Seed 8 sessions for Org B
    for i in range(8):
        b = Booking(
            id=f"b-org-b-{i}", client_id="client-iso-b", therapist_id="th-01",
            session_type="individual", session_mode="in_person",
            starts_at="2026-09-10T10:00:00Z", ends_at="2026-09-10T11:00:00Z", status="completed"
        )
        await db.bookings.insert_one(b.model_dump())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # Admin creates Invoice for Org A and Org B
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})
        
        inv_a_resp = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-a",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30"
        })
        assert inv_a_resp.status_code == 201
        inv_a_id = inv_a_resp.json()["invoice"]["id"]
        assert inv_a_resp.json()["invoice"]["total_sessions"] == 10
        assert inv_a_resp.json()["invoice"]["total"] == 3500.0

        inv_b_resp = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-b",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30"
        })
        assert inv_b_resp.status_code == 201
        inv_b_id = inv_b_resp.json()["invoice"]["id"]
        assert inv_b_resp.json()["invoice"]["total_sessions"] == 8
        assert inv_b_resp.json()["invoice"]["total"] == 2800.0

        # Issue both invoices
        await ac.post(f"/api/invoices/{inv_a_id}/issue")
        await ac.post(f"/api/invoices/{inv_b_id}/issue")

        # Log out admin
        await ac.post("/api/logout")

        # Log in as HR User A
        hr_login = await ac.post("/api/login", json={"username": "hr_user_a", "password": "hrpassA123!"})
        assert hr_login.status_code == 200

        # HR A lists invoices: MUST only see Org A's invoice
        hr_list = await ac.get("/api/hr/invoices")
        assert hr_list.status_code == 200
        invoices_seen = hr_list.json()
        assert len(invoices_seen) == 1
        assert invoices_seen[0]["id"] == inv_a_id

        # HR A attempts to download Org B's PDF: MUST return 403 Forbidden
        tamper_pdf = await ac.get(f"/api/hr/invoices/{inv_b_id}/pdf")
        assert tamper_pdf.status_code == 403

        # HR A downloads own PDF: MUST return 200 OK
        own_pdf = await ac.get(f"/api/hr/invoices/{inv_a_id}/pdf")
        assert own_pdf.status_code == 200
        assert own_pdf.headers["content-type"] == "application/pdf"
        assert own_pdf.content.startswith(b"%PDF-")


@pytest.mark.asyncio
async def test_privacy_and_zero_pii_on_invoices(billing_test_app):
    """Verify zero client names, client numbers, emails, phone numbers, booking IDs, therapist identities appear on invoice JSON or PDF."""
    app, db = billing_test_app

    # Create client with distinctive sensitive names
    client = CRMClient(
        id="client-pii-check",
        first_name="ConfidentialClientFirst",
        last_name="PrivateClientLast",
        email="confidential@corp-a.com",
        phone="+26779998888",
        client_number="FCA-SECRET-999",
        organisation_id="org-test-a"
    )
    await db.crm_clients.insert_one(client.model_dump())

    booking = Booking(
        id="booking-pii-check",
        client_id="client-pii-check",
        therapist_id="th-01",
        session_type="individual",
        session_mode="in_person",
        starts_at="2026-09-12T09:00:00Z",
        ends_at="2026-09-12T10:00:00Z",
        status="completed"
    )
    await db.bookings.insert_one(booking.model_dump())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})
        
        # Create invoice
        gen_resp = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-a",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30"
        })
        assert gen_resp.status_code == 201
        data = gen_resp.json()
        inv_id = data["invoice"]["id"]

        # Scan JSON API response
        findings = scan_for_pii(data)
        assert len(findings) == 0, f"PII found in invoice response: {findings}"

        # Text search against forbidden strings in JSON
        raw_json_text = gen_resp.text
        assert "ConfidentialClientFirst" not in raw_json_text
        assert "PrivateClientLast" not in raw_json_text
        assert "confidential@corp-a.com" not in raw_json_text
        assert "+26779998888" not in raw_json_text
        assert "FCA-SECRET-999" not in raw_json_text
        assert "booking-pii-check" not in raw_json_text

        # Generate & inspect PDF
        pdf_resp = await ac.get(f"/api/invoices/{inv_id}/pdf")
        assert pdf_resp.status_code == 200
        pdf_bytes = pdf_resp.content
        assert pdf_bytes.startswith(b"%PDF-")

        # Scan raw PDF stream for sensitive plain text
        assert b"ConfidentialClientFirst" not in pdf_bytes
        assert b"PrivateClientLast" not in pdf_bytes
        assert b"confidential@corp-a.com" not in pdf_bytes
        assert b"+26779998888" not in pdf_bytes
        assert b"FCA-SECRET-999" not in pdf_bytes
        assert b"booking-pii-check" not in pdf_bytes


@pytest.mark.asyncio
async def test_rbac_access_control(billing_test_app):
    """Verify only super_admin and admin can access admin invoice endpoints; therapist, staff, anonymous are blocked."""
    app, db = billing_test_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # Anonymous access: 401 Unauthorized
        anon_resp = await ac.get("/api/invoices")
        assert anon_resp.status_code == 401

        # Therapist access: 403 Forbidden
        await ac.post("/api/login", json={"username": "therapist1", "password": "therapistpass"})
        th_resp = await ac.get("/api/invoices")
        assert th_resp.status_code == 403

        th_gen = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-a",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30"
        })
        assert th_gen.status_code == 403
        await ac.post("/api/logout")

        # Admin access: 200 OK
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})
        admin_resp = await ac.get("/api/invoices")
        assert admin_resp.status_code == 200


@pytest.mark.asyncio
async def test_status_transitions_and_booking_lock(billing_test_app):
    """Verify draft -> issued -> paid transitions; verify issued booking cannot change status; verify cancellation releases bookings."""
    app, db = billing_test_app

    # Create client and 1 completed booking
    client = CRMClient(id="client-lock-test", first_name="Lock", last_name="Test", email="lock@corp-a.com", phone="+26770000000", client_number="FCA-LOCK", organisation_id="org-test-a")
    await db.crm_clients.insert_one(client.model_dump())

    b = Booking(
        id="booking-lock-1", client_id="client-lock-test", therapist_id="th-01",
        session_type="individual", session_mode="in_person",
        starts_at="2026-09-18T10:00:00Z", ends_at="2026-09-18T11:00:00Z", status="completed"
    )
    await db.bookings.insert_one(b.model_dump())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})

        # 1. Create draft invoice
        gen_resp = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-a",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30"
        })
        inv_id = gen_resp.json()["invoice"]["id"]
        assert gen_resp.json()["invoice"]["status"] == "draft"

        # 2. Issue invoice
        issue_resp = await ac.post(f"/api/invoices/{inv_id}/issue")
        assert issue_resp.status_code == 200
        assert issue_resp.json()["status"] == "issued"
        assert issue_resp.json()["issued_at"] is not None

        # 3. Attempt to alter booking status while locked in issued invoice: MUST FAIL
        alter_resp = await ac.post("/api/bookings/booking-lock-1/status", json={"status": "cancelled"})
        assert alter_resp.status_code == 400
        assert "locked in historical issued invoice" in alter_resp.json()["detail"]

        # 4. Mark invoice paid
        pay_resp = await ac.post(f"/api/invoices/{inv_id}/pay")
        assert pay_resp.status_code == 200
        assert pay_resp.json()["status"] == "paid"
        assert pay_resp.json()["paid_at"] is not None

        # 5. Create another draft invoice to test cancellation and booking release
        b2 = Booking(
            id="booking-release-test", client_id="client-lock-test", therapist_id="th-01",
            session_type="couple", session_mode="in_person",
            starts_at="2026-09-20T10:00:00Z", ends_at="2026-09-20T11:00:00Z", status="completed"
        )
        await db.bookings.insert_one(b2.model_dump())

        gen2 = await ac.post("/api/invoices", json={
            "organisation_id": "org-test-a",
            "billing_period_start": "2026-09-01",
            "billing_period_end": "2026-09-30"
        })
        inv2_id = gen2.json()["invoice"]["id"]
        assert gen2.json()["invoice"]["total_sessions"] == 1

        # Check booking has active_invoice_id
        b2_doc = await db.bookings.find_one({"id": "booking-release-test"})
        assert b2_doc.get("active_invoice_id") == inv2_id

        # Cancel inv2
        cancel_resp = await ac.post(f"/api/invoices/{inv2_id}/cancel", json={"reason": "Test billing cancellation"})
        assert cancel_resp.status_code == 200
        assert cancel_resp.json()["status"] == "cancelled"

        # Verify b2 active_invoice_id is released
        b2_doc_after = await db.bookings.find_one({"id": "booking-release-test"})
        assert b2_doc_after.get("active_invoice_id") is None

        # Verify b2 can now be reinvoiced
        prev_again = await ac.get("/api/invoices/preview?organisation_id=org-test-a&billing_period_start=2026-09-01&billing_period_end=2026-09-30")
        assert prev_again.status_code == 200
        assert prev_again.json()["total_sessions"] == 1
        assert prev_again.json()["total"] == 600.0



def test_legacy_session_type_aliases_keep_individual_and_couples_rates_separate():
    bookings = [
        {"session_type": "individuals", "starts_at": "2026-10-01T10:00:00Z", "ends_at": "2026-10-01T11:00:00Z"},
        {"session_type": "couples", "starts_at": "2026-10-01T12:00:00Z", "ends_at": "2026-10-01T13:00:00Z"},
        {"session_type": "couples_session", "starts_at": "2026-10-02T12:00:00Z", "ends_at": "2026-10-02T13:00:00Z"},
    ]
    counts = BillingService._billable_hour_counts(bookings)
    assert counts == {"individual": 1, "couple": 2}

    items, subtotal, total, billable_hours = BillingService.calculate_totals(counts)
    item_map = {item.session_type: item for item in items}
    assert item_map["individual"].description == "Individual Session"
    assert item_map["individual"].unit_price == 350.0
    assert item_map["individual"].line_total == 350.0
    assert item_map["couple"].description == "Couples Session"
    assert item_map["couple"].unit_price == 600.0
    assert item_map["couple"].line_total == 1200.0
    assert billable_hours == 3
    assert total == subtotal == Decimal("1550.00")


@pytest.mark.asyncio
async def test_private_invoice_consolidates_sessions_and_bills_guardian_not_child(billing_test_app):
    app, db = billing_test_app
    guardian = CRMClient(id="guardian-payer", first_name="Morgan", last_name="Guardian", email="morgan@example.com", phone="+26771000000", client_number="FCA-G-001", record_role="patient_and_guardian")
    child = CRMClient(id="minor-patient", first_name="Taylor", last_name="Child", client_number="FCA-C-001", primary_guardian_id="guardian-payer", billing_client_id="guardian-payer", record_role="patient", is_minor=True)
    adult_dependent = CRMClient(id="adult-dependent", first_name="Jordan", last_name="Adult", email="jordan@example.com", phone="+26771000009", client_number="FCA-A-009", billing_client_id="guardian-payer", record_role="patient", is_minor=False)
    await db.crm_clients.insert_many([guardian.model_dump(), child.model_dump(), adult_dependent.model_dump()])
    bookings = [Booking(id=f"private-{i}", client_id="minor-patient", payer_type="private_client", payer_client_id="guardian-payer", session_type="individual", session_mode="in_person", starts_at=f"2026-09-0{i+1}T10:00:00Z", ends_at=f"2026-09-0{i+1}T11:00:00Z", status="completed") for i in range(2)]
    bookings.append(Booking(id="private-adult-dependent", client_id="adult-dependent", payer_type="private_client", session_type="individual", session_mode="in_person", starts_at="2026-09-04T10:00:00Z", ends_at="2026-09-04T11:00:00Z", status="completed"))
    corporate = Booking(id="corporate-not-private", client_id="minor-patient", payer_type="private_client", payer_client_id="guardian-payer", organisation_id="org-test-a", session_type="individual", session_mode="in_person", starts_at="2026-09-03T10:00:00Z", ends_at="2026-09-03T11:00:00Z", status="completed")
    for booking in bookings + [corporate]:
        await db.bookings.insert_one(booking.model_dump())
    preview = await BillingService.preview_private_invoice(db, "guardian-payer", "2026-09-01", "2026-09-30")
    assert preview.total_sessions == 3
    assert preview.organisation_name == "Morgan Guardian"
    invoice, items = await BillingService.create_private_draft_invoice(
        db, "guardian-payer", "2026-09-01", "2026-09-30", custom_rates={"individual": 275.50}
    )
    assert invoice.client_id == "guardian-payer"
    assert items[0].unit_price == 275.50
    assert items[0].line_total == 826.50
    assert invoice.total == 826.50
    assert invoice.organisation_id is None
    assert invoice.bill_to_details["name"] == "Morgan Guardian"
    assert invoice.total_sessions == 3 and len(items) == 1
    assert (await db.bookings.find_one({"id": "corporate-not-private"})).get("active_invoice_id") is None
    assert (await db.bookings.find_one({"id": "private-0"})).get("active_invoice_id") == invoice.id
    remaining = await BillingService.preview_private_invoice(db, "guardian-payer", "2026-09-01", "2026-09-30")
    assert remaining.total_sessions == 0


@pytest.mark.asyncio
async def test_private_statement_uses_private_adult_and_child_rates_and_bills_uncommunicated_no_show(billing_test_app):
    """Private statements use P500 adult / P400 child rates without changing corporate defaults."""
    app, db = billing_test_app
    payer = CRMClient(
        id="private-statement-payer", first_name="Private", last_name="Payer",
        email="payer@example.com", phone="+26771000000", client_number="FCA-PRIVATE-PAYER"
    )
    child = CRMClient(
        id="private-statement-child", first_name="Young", last_name="Client",
        client_number="FCA-PRIVATE-CHILD", is_minor=True
    )
    await db.crm_clients.insert_many([payer.model_dump(), child.model_dump()])

    adult_session = Booking(
        id="private-statement-adult", client_id="private-statement-payer",
        payer_type="private_client", payer_client_id="private-statement-payer",
        session_type="individual", session_mode="in_person",
        starts_at="2026-12-10T10:00:00Z", ends_at="2026-12-10T11:00:00Z",
        status="completed"
    )
    child_session = Booking(
        id="private-statement-child-session", client_id="private-statement-child",
        payer_type="private_client", payer_client_id="private-statement-payer",
        session_type="individual", session_mode="in_person",
        starts_at="2026-12-11T10:00:00Z", ends_at="2026-12-11T11:00:00Z",
        status="completed"
    )
    no_show = Booking(
        id="private-statement-no-show", client_id="private-statement-payer",
        payer_type="private_client", payer_client_id="private-statement-payer",
        session_type="individual", session_mode="in_person",
        starts_at="2026-12-12T10:00:00Z", ends_at="2026-12-12T11:00:00Z",
        status="no_show"
    )
    await db.bookings.insert_many([
        adult_session.model_dump(), child_session.model_dump(), no_show.model_dump()
    ])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})
        response = await ac.get(
            "/api/invoices/private-statement",
            params=[
                ("client_id", "private-statement-payer"),
                ("included_client_ids", "private-statement-child"),
                ("billing_period_start", "2026-12-01"),
                ("billing_period_end", "2026-12-31")
            ]
        )

    assert response.status_code == 200
    events = {event["booking_id"]: event for event in response.json()["events"] if event.get("type") == "session"}
    assert events["private-statement-adult"]["hourly_rate"] == 500.0
    assert events["private-statement-child-session"]["hourly_rate"] == 400.0
    assert events["private-statement-no-show"]["billing_status"] == "Billable"
    assert response.json()["totals"]["billable_no_shows"] == 1
    assert SESSION_RATES["individual"] == Decimal("350.00")


@pytest.mark.asyncio
async def test_private_invoice_preview_and_draft_use_adult_and_child_private_rates(billing_test_app):
    """Private invoices use P500 adult and P400 child rates; shared defaults remain unchanged."""
    _, db = billing_test_app
    payer = CRMClient(
        id="private-rate-payer", first_name="Private", last_name="Payer",
        client_number="FCA-PRIVATE-RATE-PAYER"
    )
    child = CRMClient(
        id="private-rate-child", first_name="Child", last_name="Patient",
        client_number="FCA-PRIVATE-RATE-CHILD", is_minor=True
    )
    await db.crm_clients.insert_many([payer.model_dump(), child.model_dump()])
    bookings = [
        Booking(
            id="private-rate-adult-booking", client_id="private-rate-payer",
            payer_type="private_client", payer_client_id="private-rate-payer",
            session_type="individual", session_mode="in_person",
            starts_at="2026-12-10T10:00:00Z", ends_at="2026-12-10T11:00:00Z",
            status="completed"
        ),
        Booking(
            id="private-rate-child-booking", client_id="private-rate-child",
            payer_type="private_client", payer_client_id="private-rate-payer",
            session_type="individual", session_mode="in_person",
            starts_at="2026-12-11T10:00:00Z", ends_at="2026-12-11T11:00:00Z",
            status="completed"
        )
    ]
    await db.bookings.insert_many([booking.model_dump() for booking in bookings])

    preview = await BillingService.preview_private_invoice(
        db, "private-rate-payer", "2026-12-01", "2026-12-31", ["private-rate-child"]
    )
    preview_lines = {item.session_type: item for item in preview.items}
    assert preview_lines["individual_adult"].unit_price == 500.0
    assert preview_lines["individual_child"].unit_price == 400.0
    assert preview.total == 900.0

    invoice, items = await BillingService.create_private_draft_invoice(
        db, "private-rate-payer", "2026-12-01", "2026-12-31",
        included_client_ids=["private-rate-child"]
    )
    invoice_lines = {item.session_type: item for item in items}
    assert invoice_lines["individual_adult"].unit_price == 500.0
    assert invoice_lines["individual_child"].unit_price == 400.0
    assert invoice.total == 900.0
    assert SESSION_RATES["individual"] == Decimal("350.00")


@pytest.mark.asyncio
async def test_private_statement_charges_match_invoice_preview(billing_test_app):
    app, db = billing_test_app
    payer, adult, child = "parity-payer", "parity-adult", "parity-child"
    await db.crm_clients.insert_many([
        {"id": payer, "first_name": "Account", "last_name": "Payer", "organisation_id": None},
        {"id": adult, "first_name": "Adult", "last_name": "Patient", "date_of_birth": "1990-01-01", "organisation_id": None},
        {"id": child, "first_name": "Child", "last_name": "Patient", "date_of_birth": "2015-01-01", "organisation_id": None},
    ])
    await db.bookings.insert_many([
        {"id": "parity-adult-session", "client_id": adult, "payer_client_id": payer, "session_type": "individual", "starts_at": "2026-12-03T10:00:00+00:00", "ends_at": "2026-12-03T11:00:00+00:00", "status": "completed"},
        {"id": "parity-child-session", "client_id": child, "payer_client_id": payer, "session_type": "individual", "starts_at": "2026-12-04T10:00:00+00:00", "ends_at": "2026-12-04T11:00:00+00:00", "status": "completed"},
        {"id": "parity-couple-session", "client_id": adult, "payer_client_id": payer, "session_type": "couples", "starts_at": "2026-12-05T10:00:00+00:00", "ends_at": "2026-12-05T11:00:00+00:00", "status": "completed"},
        {"id": "parity-no-show", "client_id": adult, "payer_client_id": payer, "session_type": "individual", "starts_at": "2026-12-06T10:00:00+00:00", "ends_at": "2026-12-06T11:00:00+00:00", "status": "no_show"},
        {"id": "parity-confirmed", "client_id": adult, "payer_client_id": payer, "session_type": "individual", "starts_at": "2026-12-07T10:00:00+00:00", "ends_at": "2026-12-07T11:00:00+00:00", "status": "confirmed"},
    ])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})
        params = [("client_id", payer), ("billing_period_start", "2026-12-01"), ("billing_period_end", "2026-12-31"), ("included_client_ids", adult), ("included_client_ids", child)]
        preview = await ac.get("/api/invoices/preview", params=params)
        statement = await ac.get("/api/invoices/private-statement", params=params)
    assert preview.status_code == 200, preview.text
    assert statement.status_code == 200, statement.text
    preview_data, statement_data = preview.json(), statement.json()
    assert preview_data["total_sessions"] == 4
    assert preview_data["total"] == 2000.0
    assert statement_data["totals"]["session_charges"] == preview_data["total"]
    assert statement_data["totals"]["billable_no_shows"] == 1
    billable = [e for e in statement_data["events"] if e.get("type") == "session" and e.get("billing_status") == "Billable"]
    assert round(sum(e["amount"] for e in billable), 2) == preview_data["total"]
    assert {e["booking_id"] for e in billable} == {"parity-adult-session", "parity-child-session", "parity-couple-session", "parity-no-show"}
    assert next(e for e in billable if e["booking_id"] == "parity-child-session")["amount"] == 400.0
    assert next(e for e in billable if e["booking_id"] == "parity-couple-session")["amount"] == 600.0



@pytest.mark.asyncio
async def test_selected_private_client_self_payer_is_included_but_unrelated_payer_is_excluded(billing_test_app):
    app, db = billing_test_app
    payer, patient, unrelated = "self-payer-account", "self-payer-patient", "unrelated-payer"
    await db.crm_clients.insert_many([
        {"id": payer, "first_name": "Account", "last_name": "Payer", "organisation_id": None},
        {"id": patient, "first_name": "Selected", "last_name": "Patient", "is_minor": True, "organisation_id": None},
        {"id": unrelated, "first_name": "Other", "last_name": "Payer", "organisation_id": None},
    ])
    await db.bookings.insert_many([
        {"id": "selected-self-paid-session", "client_id": patient, "payer_client_id": patient, "payer_type": "private_client", "session_type": "individual", "starts_at": "2026-12-08T10:00:00+00:00", "ends_at": "2026-12-08T11:00:00+00:00", "status": "completed"},
        {"id": "selected-third-party-session", "client_id": patient, "payer_client_id": unrelated, "payer_type": "private_client", "session_type": "individual", "starts_at": "2026-12-09T10:00:00+00:00", "ends_at": "2026-12-09T11:00:00+00:00", "status": "completed"},
    ])
    preview = await BillingService.preview_private_invoice(db, payer, "2026-12-01", "2026-12-31", [patient])
    assert preview.total_sessions == 1
    assert preview.total == 400.0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await ac.post("/api/login", json={"username": "admin", "password": "adminpass123"})
        statement = await ac.get("/api/invoices/private-statement", params=[("client_id", payer), ("included_client_ids", patient), ("billing_period_start", "2026-12-01"), ("billing_period_end", "2026-12-31")])
    assert statement.status_code == 200, statement.text
    billable = [event for event in statement.json()["events"] if event.get("type") == "session" and event.get("billing_status") == "Billable"]
    assert [event["booking_id"] for event in billable] == ["selected-self-paid-session"]
    assert statement.json()["totals"]["session_charges"] == preview.total
    assert "Selected Patient" in statement.json()["selected_clients"]

    invoice, invoice_items = await BillingService.create_private_draft_invoice(
        db, payer, "2026-12-01", "2026-12-31", included_client_ids=[patient]
    )
    assert invoice.total == preview.total
    assert invoice.total_sessions == preview.total_sessions
    assert sum(item.line_total for item in invoice_items) == preview.total
