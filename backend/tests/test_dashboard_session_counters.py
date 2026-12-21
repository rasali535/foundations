from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient

from routers.crm_router import get_session_counters


@pytest.mark.asyncio
async def test_super_admin_session_counter_scopes_to_organisations_and_counts_couple_once():
    client = AsyncMongoMockClient()
    db = client["test_foundations_db"]
    now = datetime.now(timezone.utc)
    starts_at = now.isoformat()

    await db.organisations.insert_many([
        {"id": "org-a", "name": "Organisation A"},
        {"id": "org-b", "name": "Organisation B"},
    ])
    await db.bookings.insert_many([
        {
            "id": "a-couple", "organisation_id": "org-a",
            "starts_at": starts_at, "status": "completed",
            "session_type": "couple",
        },
        {
            "id": "a-couple-alias", "organisation_id": "org-a",
            "starts_at": starts_at, "status": "completed",
            "session_type": "couples",
        },
        {
            "id": "b-individual", "organisation_id": "org-b",
            "starts_at": (now + timedelta(hours=1)).isoformat(), "status": "confirmed",
            "session_type": "individual",
        },
        {
            "id": "private", "starts_at": starts_at,
            "status": "completed", "session_type": "individual",
        },
    ])
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=db)))

    result = await get_session_counters(request, user={"role": "super_admin"})

    assert result["totals"]["total_sessions"] == 3
    assert result["totals"]["completed"] == 2
    assert result["totals"]["upcoming"] == 1
    assert result["totals"]["couple"] == 2
    assert result["totals"]["individual"] == 1
    assert len(result["organisations"]) == 2

    org_a = next(row for row in result["organisations"] if row["organisation_id"] == "org-a")
    org_b = next(row for row in result["organisations"] if row["organisation_id"] == "org-b")
    assert org_a["total_sessions"] == 2
    assert org_a["couple"] == 2
    assert org_b["total_sessions"] == 1
    assert org_b["upcoming"] == 1
