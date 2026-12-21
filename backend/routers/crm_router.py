from fastapi import APIRouter, HTTPException, Depends, Request, status, Query
from typing import List, Dict, Any, Optional
from models import (
    CRMClient, CRMClientCreate, CRMClientUpdate,
    CRMNote, CRMNoteCreate, CRMNoteUpdate,
    HistoricalOrganisationLinkRequest, now_iso
)
from services.crm_service import CRMService, ClientValidationError, AmbiguousMinorMatchError
from services.intake_service import IntakeService
from services.therapist_service import TherapistService
from services.booking_service import BookingService
from services.audit_service import AuditService
from services.hr_service import HRReportingService
from datetime import datetime, timezone, timedelta

crm_router = APIRouter(prefix="/crm", tags=["CRM"])

def get_db(request: Request):
    return request.app.state.db

def get_current_user(request: Request) -> Dict[str, Any]:
    user = request.state.user if hasattr(request.state, "user") else None
    if not user:
        user_id = request.session.get("user_id")
        role = request.session.get("role")
        if not user_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        user = {
            "user_id": user_id,
            "role": role,
            "name": request.session.get("name", user_id),
            "therapist_id": request.session.get("therapist_id")
        }
    return user

def require_crm_access(request: Request):
    user = get_current_user(request)
    allowed = ["super_admin", "admin", "staff", "clinical_admin", "therapist"]
    if user.get("role") not in allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied to CRM operations")
    return user


def require_super_admin(request: Request):
    user = get_current_user(request)
    if user.get("role") != "super_admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Super admin access required")
    return user

async def is_therapist_assigned_to_client(db, therapist_id: Optional[str], client_id: str) -> bool:
    if not therapist_id or not client_id:
        return False
    booking = await db.bookings.find_one({"client_id": client_id, "therapist_id": therapist_id})
    return bool(booking)

# ==================== Super Admin Session Counters ====================
@crm_router.get("/dashboard/session-counters")
async def get_session_counters(
    request: Request,
    user: Dict = Depends(require_super_admin),
):
    """Global and organisation-level monthly session aggregates for Super Admins."""
    db = get_db(request)
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
    month_end = (now.replace(day=28) + timedelta(days=4)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    ).isoformat()
    period_filter = {"starts_at": {"$gte": month_start, "$lt": month_end}}
    organisations = await db.organisations.find(
        {}, {"_id": 0, "id": 1, "name": 1}
    ).sort("name", 1).to_list(1000)

    rows = []
    totals = {
        "total_sessions": 0, "completed": 0, "upcoming": 0,
        "cancelled": 0, "no_show": 0,
        "individual": 0, "couple": 0, "family": 0,
    }
    for organisation in organisations:
        org_id = organisation.get("id")
        if not org_id:
            continue
        query = await HRReportingService._organisation_booking_query(
            db, org_id, period_filter
        )
        bookings = await db.bookings.find(
            query, {"_id": 0, "status": 1, "session_type": 1, "starts_at": 1}
        ).to_list(50000)
        counts = {
            "total_sessions": len(bookings),
            "completed": sum(1 for b in bookings if b.get("status") == "completed"),
            "upcoming": sum(
                1 for b in bookings
                if b.get("status") in ("confirmed", "pending")
                and (b.get("starts_at") or "") >= now.isoformat()
            ),
            "cancelled": sum(1 for b in bookings if b.get("status") == "cancelled"),
            "no_show": sum(1 for b in bookings if b.get("status") == "no_show"),
            "individual": sum(1 for b in bookings if b.get("session_type") == "individual"),
            "couple": sum(1 for b in bookings if b.get("session_type") in ("couple", "couples")),
            "family": sum(1 for b in bookings if b.get("session_type") == "family"),
        }
        rows.append({
            "organisation_id": org_id,
            "organisation_name": organisation.get("name") or "Organisation",
            **counts,
        })
        for key, value in counts.items():
            totals[key] += value

    return {
        "period": now.strftime("%B %Y"),
        "period_start": month_start,
        "period_end": month_end,
        "totals": totals,
        "organisations": rows,
    }


# ==================== Dashboard Operational Metrics ====================
@crm_router.get("/dashboard")
async def get_crm_dashboard(request: Request, user: Dict = Depends(require_crm_access)):
    db = get_db(request)
    role = user.get("role")
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    today_end = now.replace(hour=23, minute=59, second=59, microsecond=999999).isoformat()
    week_end = (now + timedelta(days=7)).isoformat()

    if role == "therapist":
        therapist_id = user.get("therapist_id")
        assigned_client_ids = await db.bookings.distinct("client_id", {"therapist_id": therapist_id})
        today_bookings_cursor = db.bookings.find({
            "therapist_id": therapist_id,
            "starts_at": {"$gte": today_start, "$lte": today_end}
        }, {"_id": 0}).sort("starts_at", 1)
        today_bookings = await today_bookings_cursor.to_list(100)

        upcoming_count = await db.bookings.count_documents({
            "therapist_id": therapist_id,
            "starts_at": {"$gte": today_start, "$lte": week_end},
            "status": {"$in": ["confirmed", "pending"]}
        })

        recent_clients_cursor = db.crm_clients.find({"id": {"$in": assigned_client_ids}}, {"_id": 0}).sort("created_at", -1).limit(5)
        recent_clients = await recent_clients_cursor.to_list(5)

        return {
            "kpis": {
                "total_clients": len(assigned_client_ids),
                "total_intakes": 0,
                "today_appointments_count": len(today_bookings),
                "upcoming_appointments_count": upcoming_count,
                "cancellations_count": 0,
                "no_show_count": 0
            },
            "today_bookings": today_bookings,
            "recent_clients": recent_clients,
            "recent_intakes": [],
            "recent_activity": []
        }

    total_clients = await db.crm_clients.count_documents({})
    total_intakes = await db.crm_intake_submissions.count_documents({})
    
    # Today's Bookings
    today_bookings_cursor = db.bookings.find({
        "starts_at": {"$gte": today_start, "$lte": today_end}
    }, {"_id": 0}).sort("starts_at", 1)
    today_bookings = await today_bookings_cursor.to_list(100)

    # Upcoming Bookings (Next 7 days)
    upcoming_count = await db.bookings.count_documents({
        "starts_at": {"$gte": today_start, "$lte": week_end},
        "status": {"$in": ["confirmed", "pending"]}
    })

    # Cancellations & No-Shows total
    cancellations_count = await db.bookings.count_documents({"status": "cancelled"})
    noshow_count = await db.bookings.count_documents({"status": "no_show"})

    # Recent Clients
    recent_clients_cursor = db.crm_clients.find({}, {"_id": 0}).sort("created_at", -1).limit(5)
    recent_clients = await recent_clients_cursor.to_list(5)

    # Recent Intakes
    if role == "staff":
        recent_intakes = []
    else:
        recent_intakes_cursor = db.crm_intake_submissions.find({}, {"_id": 0}).sort("created_at", -1).limit(5)
        recent_intakes = await recent_intakes_cursor.to_list(5)

    # Recent Activity
    recent_activity_cursor = db.crm_activity_log.find({}, {"_id": 0}).sort("created_at", -1).limit(10)
    recent_activity = await recent_activity_cursor.to_list(10)

    return {
        "kpis": {
            "total_clients": total_clients,
            "total_intakes": total_intakes if role != "staff" else 0,
            "today_appointments_count": len(today_bookings),
            "upcoming_appointments_count": upcoming_count,
            "cancellations_count": cancellations_count,
            "no_show_count": noshow_count
        },
        "today_bookings": today_bookings,
        "recent_clients": recent_clients,
        "recent_intakes": recent_intakes,
        "recent_activity": recent_activity
    }

# ==================== Clients Directory ====================
@crm_router.get("/clients")
async def list_clients(
    request: Request,
    query: str = Query("", description="Search name, email, phone, client number"),
    status: Optional[str] = Query(None),
    organisation_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    user: Dict = Depends(require_crm_access)
):
    db = get_db(request)
    role = user.get("role")
    skip = (page - 1) * limit

    if role == "therapist":
        therapist_id = user.get("therapist_id")
        assigned_client_ids = await db.bookings.distinct("client_id", {"therapist_id": therapist_id})
        clients, total = await CRMService.search_clients(
            db, query=query, status=status, organisation_id=organisation_id, skip=skip, limit=limit, client_ids_filter=assigned_client_ids
        )
        return {
            "clients": clients,
            "total": total,
            "page": page,
            "limit": limit,
            "total_pages": (total + limit - 1) // limit if total > 0 else 1
        }

    clients, total = await CRMService.search_clients(
        db, query=query, status=status, organisation_id=organisation_id, skip=skip, limit=limit
    )
    return {
        "clients": clients,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": (total + limit - 1) // limit if total > 0 else 1
    }

@crm_router.post("/clients", response_model=CRMClient)
async def create_client_manual(
    payload: CRMClientCreate,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    if user.get("role") == "therapist":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Therapist cannot create clients manually")
    db = get_db(request)
    try:
        client, _ = await CRMService.find_or_create_client(
            db,
            payload.model_dump(),
            actor_id=user.get("user_id"),
            actor_name=user.get("name")
        )
    except AmbiguousMinorMatchError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ClientValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return client

@crm_router.delete("/clients/{client_id}")
async def delete_client_profile(
    client_id: str,
    request: Request,
    user: Dict = Depends(require_super_admin),
):
    db = get_db(request)
    client = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found")

    booking_docs = await db.bookings.find(
        {"client_id": client_id},
        {"_id": 0, "id": 1, "active_invoice_id": 1}
    ).to_list(50000)
    booking_ids = [row.get("id") for row in booking_docs if row.get("id")]

    linked_invoice_ids = {
        row.get("active_invoice_id")
        for row in booking_docs
        if row.get("active_invoice_id")
    }
    if booking_ids:
        link_docs = await db.invoice_booking_links.find(
            {"booking_id": {"$in": booking_ids}},
            {"_id": 0, "invoice_id": 1}
        ).to_list(50000)
        linked_invoice_ids.update(
            row.get("invoice_id") for row in link_docs if row.get("invoice_id")
        )

    if linked_invoice_ids:
        linked_invoice_count = await db.invoices.count_documents({
            "id": {"$in": list(linked_invoice_ids)}
        })
        if linked_invoice_count:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This client has bookings linked to an invoice. "
                    "Remove or reconcile the invoice before deleting the CRM client."
                ),
            )

    await AuditService.log_activity(
        db,
        action="crm_client_deleted",
        actor_user_id=user.get("user_id"),
        actor_name=user.get("name"),
        metadata={
            "deleted_client_id": client_id,
            "deleted_client_number": client.get("client_number"),
            "deleted_name": " ".join(
                part for part in [client.get("first_name"), client.get("last_name")] if part
            ).strip() or None,
            "deleted_booking_count": len(booking_ids),
            "organisation_id": client.get("organisation_id"),
        },
    )

    if booking_ids:
        await db.invoice_booking_links.delete_many({"booking_id": {"$in": booking_ids}})
    await db.booking_batches.delete_many({"client_id": client_id})
    await db.bookings.delete_many({"client_id": client_id})
    await db.crm_intake_submissions.delete_many({"client_id": client_id})
    await db.crm_notes.delete_many({"client_id": client_id})
    await db.notification_log.delete_many({"client_id": client_id})
    await db.crm_clients.delete_one({"id": client_id})

    return {
        "status": "deleted",
        "client_id": client_id,
        "client_number": client.get("client_number"),
    }


@crm_router.get("/clients/{client_id}")
async def get_client_profile(
    client_id: str,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    db = get_db(request)
    role = user.get("role")

    # Access control for therapist: must be assigned via booking
    if role == "therapist":
        therapist_id = user.get("therapist_id")
        assigned = await is_therapist_assigned_to_client(db, therapist_id, client_id)
        if not assigned:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. Therapist is not assigned to this client."
            )

    client = await CRMService.get_client_by_id(db, client_id)
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")

    # Staff role does not have complete clinical intake access
    if role == "staff":
        intakes = []
    else:
        intakes = await IntakeService.get_client_intakes(db, client_id)

    # Bookings: If therapist, filter to therapist's sessions
    if role == "therapist":
        bookings, _ = await BookingService.list_bookings(db, client_id=client_id, therapist_id=user.get("therapist_id"), limit=100)
    else:
        bookings, _ = await BookingService.list_bookings(db, client_id=client_id, limit=100)

    # Fetch CRM Notes
    notes = await CRMService.list_notes(db, client_id)

    # Activity Log
    if role == "therapist":
        activity_logs = []
    else:
        activity_cursor = db.crm_activity_log.find({"client_id": client_id}, {"_id": 0}).sort("created_at", -1).limit(50)
        activity_logs = await activity_cursor.to_list(50)

    # Guardian / Dependents operational metadata (never exposes another person's clinical intakes)
    primary_guardian = None
    dependents = []
    if client.is_minor and client.primary_guardian_id:
        guardian_obj = await CRMService.get_client_by_id(db, client.primary_guardian_id)
        if guardian_obj:
            primary_guardian = {
                "id": guardian_obj.id,
                "client_number": guardian_obj.client_number,
                "first_name": guardian_obj.first_name,
                "last_name": guardian_obj.last_name,
                "email": guardian_obj.email,
                "phone": guardian_obj.phone,
                "record_role": guardian_obj.record_role,
            }
    elif role != "therapist":
        dep_objs = await CRMService.list_dependents_for_guardian(db, client_id)
        dependents = [
            {
                "id": d.id,
                "client_number": d.client_number,
                "first_name": d.first_name,
                "last_name": d.last_name,
                "date_of_birth": d.date_of_birth,
                "guardian_relationship": d.guardian_relationship,
                "guardian_consent_status": d.guardian_consent_status,
                "status": d.status,
            }
            for d in dep_objs
        ]

    return {
        "client": client,
        "intakes": intakes,
        "bookings": bookings,
        "notes": notes,
        "activity_logs": activity_logs,
        "primary_guardian": primary_guardian,
        "dependents": dependents,
    }

# ==================== Dedicated Intake Access Endpoints ====================
@crm_router.get("/clients/{client_id}/intakes")
async def list_client_intakes(
    client_id: str,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    db = get_db(request)
    role = user.get("role")

    if role == "staff":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Staff role cannot access clinical intake submissions")
    elif role == "therapist":
        therapist_id = user.get("therapist_id")
        assigned = await is_therapist_assigned_to_client(db, therapist_id, client_id)
        if not assigned:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. Therapist is not assigned to this client."
            )

    client = await CRMService.get_client_by_id(db, client_id)
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")

    intakes = await IntakeService.get_client_intakes(db, client_id)
    return intakes

@crm_router.get("/clients/{client_id}/intakes/{intake_id}")
async def get_single_intake(
    client_id: str,
    intake_id: str,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    db = get_db(request)
    role = user.get("role")

    if role == "staff":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Staff role cannot access clinical intake submissions")
    elif role == "therapist":
        therapist_id = user.get("therapist_id")
        assigned = await is_therapist_assigned_to_client(db, therapist_id, client_id)
        if not assigned:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. Therapist is not assigned to this client."
            )

    intake_doc = await db.crm_intake_submissions.find_one({"id": intake_id, "client_id": client_id}, {"_id": 0})
    if not intake_doc:
        raise HTTPException(status_code=404, detail="Intake submission not found")

    # Record immutable audit event (zero clinical content stored in audit metadata)
    await AuditService.log_activity(
        db,
        action="intake_viewed",
        actor_user_id=user.get("user_id"),
        actor_name=user.get("name"),
        client_id=client_id,
        metadata={"intake_id": intake_id}
    )

    return intake_doc

@crm_router.put("/clients/{client_id}", response_model=CRMClient)
async def update_client_profile(
    client_id: str,
    payload: CRMClientUpdate,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    if user.get("role") == "therapist":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Therapist cannot edit core client profile")
    db = get_db(request)
    try:
        updated = await CRMService.update_client(
            db, client_id, payload, actor_id=user.get("user_id"), actor_name=user.get("name")
        )
    except ClientValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if not updated:
        raise HTTPException(status_code=404, detail="Client not found")
    return updated

@crm_router.post("/clients/{client_id}/organisation-link")
async def link_client_to_organisation_history(
    client_id: str,
    payload: HistoricalOrganisationLinkRequest,
    request: Request,
    user: Dict = Depends(require_crm_access),
):
    """Link an existing client to an organisation and attribute selected past bookings."""
    if user.get("role") not in ["super_admin", "admin"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin permissions are required for historical organisation attribution.",
        )

    db = get_db(request)
    client = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
    if not client:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found.")

    organisation = await db.organisations.find_one({"id": payload.organisation_id}, {"_id": 0})
    if not organisation:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organisation not found.")

    current_org_id = client.get("organisation_id")
    if current_org_id and current_org_id != payload.organisation_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Client is already linked to a different organisation. Remove or reconcile that link before migrating historical bookings.",
        )

    booking_ids = list(dict.fromkeys(payload.booking_ids or []))
    manual_sessions = list(payload.historical_sessions or [])
    if not booking_ids and not manual_sessions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select an existing previous booking or add at least one historical session.",
        )

    bookings = []
    if booking_ids:
        bookings = await db.bookings.find(
            {"id": {"$in": booking_ids}, "client_id": client_id},
            {"_id": 0},
        ).to_list(len(booking_ids))
        if len(bookings) != len(booking_ids):
            found_ids = {row.get("id") for row in bookings}
            missing = [booking_id for booking_id in booking_ids if booking_id not in found_ids]
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"One or more selected bookings do not belong to this client: {', '.join(missing[:5])}",
            )

    now = datetime.now(timezone.utc)
    validated_manual_sessions = []
    for index, session in enumerate(manual_sessions):
        if session.session_type not in ["individual", "couple", "family"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Historical session {index + 1} has an invalid session type.",
            )
        if session.session_mode not in ["in_person", "virtual"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Historical session {index + 1} has an invalid session mode.",
            )
        try:
            starts_at = datetime.fromisoformat(str(session.starts_at or "").replace("Z", "+00:00"))
            if starts_at.tzinfo is None:
                starts_at = starts_at.replace(tzinfo=timezone.utc)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Historical session {index + 1} has an invalid date.",
            )
        if starts_at > now:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Future dates cannot be added as historical organisation sessions.",
            )
        validated_manual_sessions.append((session, starts_at))

    for booking in bookings:
        try:
            starts_at = datetime.fromisoformat(str(booking.get("starts_at") or "").replace("Z", "+00:00"))
            if starts_at.tzinfo is None:
                starts_at = starts_at.replace(tzinfo=timezone.utc)
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A selected historical booking has an invalid date.",
            )
        if starts_at > now:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Future bookings cannot be marked as historical organisation sessions.",
            )
        existing_booking_org = booking.get("organisation_id")
        if existing_booking_org and existing_booking_org != payload.organisation_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A selected booking is already attributed to a different organisation.",
            )

    contact_doc = None
    email = str(client.get("email") or "").strip().lower()
    if payload.add_to_roster:
        if not email or "@" not in email:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Client needs a valid email address before being added to the organisation roster.",
            )
        contact_doc = await db.organisation_contacts.find_one(
            {"organisation_id": payload.organisation_id, "email_normalized": email},
            {"_id": 0},
        )
        contact_fields = {
            "name": f"{client.get('first_name') or ''} {client.get('last_name') or ''}".strip() or "Employee",
            "email": email,
            "email_normalized": email,
            "phone": client.get("phone") or None,
            "contact_type": "employee",
            "active": True,
            "updated_at": now_iso(),
        }
        if contact_doc:
            await db.organisation_contacts.update_one(
                {"id": contact_doc["id"]},
                {"$set": contact_fields},
            )
        else:
            contact_id = str(__import__("uuid").uuid4())
            contact_doc = {
                "id": contact_id,
                "organisation_id": payload.organisation_id,
                **contact_fields,
                "job_title": None,
                "department": None,
                "base_session_allocation": 4,
                "extra_sessions_approved": 0,
                "extra_sessions_by_month": {},
                "created_at": now_iso(),
            }
            await db.organisation_contacts.insert_one(contact_doc)

        contact_doc = await db.organisation_contacts.find_one(
            {"organisation_id": payload.organisation_id, "email_normalized": email},
            {"_id": 0},
        )

    linked_at = now_iso()
    organisation_contact_id = contact_doc.get("id") if contact_doc else client.get("organisation_contact_id")
    client_update = {
        "organisation_id": payload.organisation_id,
        "organisation_name": organisation.get("name"),
        "organisation_contact_id": organisation_contact_id,
        "organisation_linked_at": linked_at,
        "organisation_link_source": "historical_migration",
        "updated_at": linked_at,
    }
    await db.crm_clients.update_one({"id": client_id}, {"$set": client_update})

    booking_update = {
        "organisation_id": payload.organisation_id,
        "organisation_name": organisation.get("name"),
        "organisation_contact_id": organisation_contact_id,
        "organisation_attribution_source": "historical_migration",
        "organisation_attributed_at": linked_at,
        "organisation_attributed_by": user.get("user_id"),
        "updated_at": linked_at,
    }
    if booking_ids:
        await db.bookings.update_many(
            {"id": {"$in": booking_ids}, "client_id": client_id},
            {"$set": booking_update},
        )

    created_historical_ids = []
    if validated_manual_sessions:
        imported_bookings = []
        for session, starts_at in validated_manual_sessions:
            booking_id = str(__import__("uuid").uuid4())
            created_historical_ids.append(booking_id)
            ends_at = starts_at + timedelta(hours=1)
            imported_bookings.append({
                "id": booking_id,
                "booking_batch_id": None,
                "client_id": client_id,
                "client_number": client.get("client_number"),
                "client_name": " ".join(
                    part for part in [client.get("first_name"), client.get("last_name")] if part
                ).strip() or None,
                "client_email": client.get("email"),
                "client_phone": client.get("phone"),
                "organisation_id": payload.organisation_id,
                "organisation_name": organisation.get("name"),
                "organisation_contact_id": organisation_contact_id,
                "organisation_attribution_source": "historical_migration",
                "organisation_attributed_at": linked_at,
                "organisation_attributed_by": user.get("user_id"),
                "therapist_id": None,
                "therapist_name": None,
                "assignment_status": "accepted",
                "session_type": session.session_type,
                "session_mode": session.session_mode,
                "starts_at": starts_at.isoformat(),
                "ends_at": ends_at.isoformat(),
                "status": "completed",
                "participants": [],
                "notes": session.notes or "Historical session imported by admin.",
                "active_invoice_id": None,
                "created_at": linked_at,
                "updated_at": linked_at,
            })
        await db.bookings.insert_many(imported_bookings)

    all_attributed_ids = booking_ids + created_historical_ids
    attributed = await db.bookings.find(
        {"id": {"$in": all_attributed_ids}, "client_id": client_id},
        {"_id": 0},
    ).sort("starts_at", 1).to_list(len(all_attributed_ids))

    await AuditService.log_activity(
        db,
        action="client_historical_organisation_linked",
        actor_user_id=user.get("user_id"),
        actor_name=user.get("name"),
        client_id=client_id,
        metadata={
            "organisation_id": payload.organisation_id,
            "organisation_name": organisation.get("name"),
            "organisation_contact_id": contact_doc.get("id") if contact_doc else None,
            "booking_ids": all_attributed_ids,
            "created_historical_booking_ids": created_historical_ids,
            "booking_dates": [row.get("starts_at") for row in attributed],
            "historical_booking_count": len(attributed),
            "added_to_roster": bool(payload.add_to_roster),
        },
    )

    updated_client = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
    return {
        "client": updated_client,
        "organisation": {"id": organisation.get("id"), "name": organisation.get("name")},
        "roster_contact": contact_doc,
        "historical_bookings": attributed,
        "historical_booking_count": len(attributed),
    }


# ==================== Administrative CRM Notes ====================
@crm_router.post("/clients/{client_id}/notes", response_model=CRMNote)
async def add_crm_note(
    client_id: str,
    payload: CRMNoteCreate,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    db = get_db(request)
    if user.get("role") == "therapist":
        assigned = await is_therapist_assigned_to_client(db, user.get("therapist_id"), client_id)
        if not assigned:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied. Therapist is not assigned to this client.")
    client = await CRMService.get_client_by_id(db, client_id)
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")

    note = await CRMService.create_note(
        db,
        client_id=client_id,
        note_data=payload,
        author_id=user.get("user_id"),
        author_name=user.get("name", "Staff")
    )
    return note

@crm_router.put("/notes/{note_id}", response_model=CRMNote)
async def update_crm_note(
    note_id: str,
    payload: CRMNoteUpdate,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    db = get_db(request)
    if user.get("role") == "therapist":
        note_doc = await db.crm_notes.find_one({"id": note_id}, {"_id": 0})
        if not note_doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found")
        assigned = await is_therapist_assigned_to_client(db, user.get("therapist_id"), note_doc.get("client_id"))
        if not assigned:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied. Therapist is not assigned to this client.")
        if note_doc.get("author_user_id") != user.get("user_id"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Therapists can only edit their own notes")
    updated = await CRMService.update_note(
        db,
        note_id=note_id,
        update_data=payload,
        actor_id=user.get("user_id"),
        actor_name=user.get("name", "Staff")
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Note not found")
    return updated

@crm_router.delete("/notes/{note_id}")
async def delete_crm_note(
    note_id: str,
    request: Request,
    user: Dict = Depends(require_crm_access)
):
    db = get_db(request)
    if user.get("role") == "therapist":
        note_doc = await db.crm_notes.find_one({"id": note_id}, {"_id": 0})
        if not note_doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Note not found")
        assigned = await is_therapist_assigned_to_client(db, user.get("therapist_id"), note_doc.get("client_id"))
        if not assigned:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied. Therapist is not assigned to this client.")
        if note_doc.get("author_user_id") != user.get("user_id"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Therapists can only delete their own notes")
    success = await CRMService.delete_note(
        db, note_id, actor_id=user.get("user_id"), actor_name=user.get("name", "Staff")
    )
    if not success:
        raise HTTPException(status_code=404, detail="Note not found")
    return {"status": "deleted", "note_id": note_id}

# ==================== Intake Submission Endpoint ====================
@crm_router.post("/intake")
async def submit_intake(payload: Dict[str, Any], request: Request):
    """
    Intake form ingestion endpoint:
    Atomically links submission to CRM client and logs intake event.
    """
    db = get_db(request)
    try:
        result = await IntakeService.process_intake_submission(db, payload, source="website_intake")
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
