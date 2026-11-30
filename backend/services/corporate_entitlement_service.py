from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from motor.motor_asyncio import AsyncIOMotorDatabase

from models import now_iso


CAT_TZ = ZoneInfo("Africa/Gaborone")
ENTITLEMENT_STATUSES = ["pending", "confirmed", "completed", "late_cancelled_billable", "no_show"]
DEFAULT_SESSIONS_PER_MONTH = 4


class CorporateEntitlementService:
    """Corporate roster and monthly session entitlement rules.

    Each active roster member receives four sessions every calendar month, with
    a maximum of one entitlement-consuming booking per calendar week. Additional
    sessions are month-specific and require therapist/clinical-lead approval.
    """

    @staticmethod
    def normalize_email(value: Optional[str]) -> str:
        return str(value or "").strip().lower()

    @staticmethod
    def _parse_reference(reference: Optional[Any] = None) -> datetime:
        if reference is None:
            return datetime.now(CAT_TZ)
        if isinstance(reference, datetime):
            dt = reference
        else:
            dt = datetime.fromisoformat(str(reference).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(CAT_TZ)

    @staticmethod
    def month_key(reference: Optional[Any] = None) -> str:
        return CorporateEntitlementService._parse_reference(reference).strftime("%Y-%m")

    @staticmethod
    def month_bounds_utc(reference: Optional[Any] = None) -> Tuple[str, str]:
        local = CorporateEntitlementService._parse_reference(reference)
        start = datetime(local.year, local.month, 1, tzinfo=CAT_TZ)
        if local.month == 12:
            end = datetime(local.year + 1, 1, 1, tzinfo=CAT_TZ)
        else:
            end = datetime(local.year, local.month + 1, 1, tzinfo=CAT_TZ)
        return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()

    @staticmethod
    def week_bounds_utc(reference: Any) -> Tuple[str, str]:
        local = CorporateEntitlementService._parse_reference(reference)
        week_start_date = local.date() - timedelta(days=local.weekday())
        start = datetime.combine(week_start_date, datetime.min.time(), tzinfo=CAT_TZ)
        end = start + timedelta(days=7)
        return start.astimezone(timezone.utc).isoformat(), end.astimezone(timezone.utc).isoformat()

    @staticmethod
    async def get_contact_for_client(
        db: AsyncIOMotorDatabase,
        client: Any,
    ) -> Optional[Dict[str, Any]]:
        def value(field: str):
            return client.get(field) if isinstance(client, dict) else getattr(client, field, None)

        organisation_id = value("organisation_id")
        if not organisation_id:
            return None

        contact_id = value("organisation_contact_id")
        if contact_id:
            doc = await db.organisation_contacts.find_one(
                {"id": str(contact_id), "organisation_id": organisation_id, "active": True},
                {"_id": 0},
            )
            if doc:
                return doc

        email = CorporateEntitlementService.normalize_email(value("email"))
        if not email:
            return None

        doc = await db.organisation_contacts.find_one(
            {"organisation_id": organisation_id, "email_normalized": email, "active": True},
            {"_id": 0},
        )
        if doc:
            client_id = value("id")
            if client_id:
                await db.crm_clients.update_one(
                    {"id": client_id},
                    {"$set": {"organisation_contact_id": doc["id"], "updated_at": now_iso()}},
                )
        return doc

    @staticmethod
    def _approved_extra_for_month(contact: Dict[str, Any], month_key: str) -> int:
        monthly = contact.get("extra_sessions_by_month") or {}
        if isinstance(monthly, dict):
            return max(int(monthly.get(month_key) or 0), 0)
        return 0

    @staticmethod
    def _client_booking_attribution_filter(client: Any) -> Dict[str, Any]:
        def value(field: str):
            return client.get(field) if isinstance(client, dict) else getattr(client, field, None)

        client_id = str(value("id") or "")
        organisation_id = value("organisation_id")
        link_source = value("organisation_link_source")

        if link_source == "historical_migration" and organisation_id:
            return {
                "client_id": client_id,
                "organisation_id": organisation_id,
            }

        if organisation_id:
            return {
                "client_id": client_id,
                "$or": [
                    {"organisation_id": organisation_id},
                    {"organisation_id": None},
                ],
            }

        return {"client_id": client_id}

    @staticmethod
    async def contact_usage(
        db: AsyncIOMotorDatabase,
        client: Any,
        reference: Optional[Any] = None,
        exclude_booking_id: Optional[str] = None,
    ) -> int:
        def value(field: str):
            return client.get(field) if isinstance(client, dict) else getattr(client, field, None)

        start_iso, end_iso = CorporateEntitlementService.month_bounds_utc(reference)
        organisation_id = value("organisation_id")
        client_id = str(value("id") or "")

        shares_pool = True
        if organisation_id:
            org = await db.organisations.find_one(
                {"id": organisation_id},
                {"_id": 0, "dependant_shares_employee_allocation": 1},
            )
            if org is not None:
                shares_pool = bool(org.get("dependant_shares_employee_allocation", True))

        if organisation_id and shares_pool:
            contact = await CorporateEntitlementService.get_contact_for_client(db, client)
            if contact and contact.get("id"):
                pool_docs = await db.crm_clients.find(
                    {
                        "organisation_id": organisation_id,
                        "organisation_contact_id": contact["id"],
                    },
                    {"_id": 0, "id": 1},
                ).to_list(200)
                pool_ids = list({client_id, *(d["id"] for d in pool_docs if d.get("id"))})
                if len(pool_ids) > 1:
                    query: Dict[str, Any] = {
                        "client_id": {"$in": pool_ids},
                        "$or": [
                            {"organisation_id": organisation_id},
                            {"organisation_id": None},
                        ],
                        "starts_at": {"$gte": start_iso, "$lt": end_iso},
                        "status": {"$in": ENTITLEMENT_STATUSES},
                    }
                    if exclude_booking_id:
                        query["id"] = {"$ne": exclude_booking_id}
                    return await db.bookings.count_documents(query)

        query = CorporateEntitlementService._client_booking_attribution_filter(client)
        query.update({
            "starts_at": {"$gte": start_iso, "$lt": end_iso},
            "status": {"$in": ENTITLEMENT_STATUSES},
        })
        if exclude_booking_id:
            query["id"] = {"$ne": exclude_booking_id}
        return await db.bookings.count_documents(query)

    @staticmethod
    async def has_weekly_booking(
        db: AsyncIOMotorDatabase,
        client: Any,
        reference: Any,
        exclude_booking_id: Optional[str] = None,
    ) -> bool:
        start_iso, end_iso = CorporateEntitlementService.week_bounds_utc(reference)
        query = CorporateEntitlementService._client_booking_attribution_filter(client)
        query.update({
            "starts_at": {"$gte": start_iso, "$lt": end_iso},
            "status": {"$in": ENTITLEMENT_STATUSES},
        })
        if exclude_booking_id:
            query["id"] = {"$ne": exclude_booking_id}
        return await db.bookings.find_one(query, {"_id": 1}) is not None

    @staticmethod
    async def has_session_within_six_days(
        db: AsyncIOMotorDatabase,
        client: Any,
        reference: Any,
        exclude_booking_id: Optional[str] = None,
    ) -> bool:
        """Rolling 144-hour gap, including sessions across calendar weeks/months."""
        start = CorporateEntitlementService._parse_reference(reference).astimezone(timezone.utc)
        lower = (start - timedelta(days=6)).isoformat()
        upper = (start + timedelta(days=6)).isoformat()
        query = CorporateEntitlementService._client_booking_attribution_filter(client)
        query.update({
            "starts_at": {"$gt": lower, "$lt": upper},
            "status": {"$in": ENTITLEMENT_STATUSES},
        })
        if exclude_booking_id:
            query["id"] = {"$ne": exclude_booking_id}
        return await db.bookings.find_one(query, {"_id": 1}) is not None

    @staticmethod
    async def remaining_for_client(
        db: AsyncIOMotorDatabase,
        client: Any,
        reference: Optional[Any] = None,
        exclude_booking_id: Optional[str] = None,
    ) -> Optional[Dict[str, int]]:
        def value(field: str):
            return client.get(field) if isinstance(client, dict) else getattr(client, field, None)

        organisation_id = value("organisation_id")
        client_id = value("id")
        if not organisation_id or not client_id:
            return None

        contact = await CorporateEntitlementService.get_contact_for_client(db, client)
        month_key = CorporateEntitlementService.month_key(reference)
        if not contact:
            return {
                "base": 0,
                "extra": 0,
                "limit": 0,
                "used": 0,
                "remaining": 0,
                "month": month_key,
            }

        base = int(contact.get("base_session_allocation") or DEFAULT_SESSIONS_PER_MONTH)
        extra = CorporateEntitlementService._approved_extra_for_month(contact, month_key)
        limit = max(base + extra, 0)
        used = await CorporateEntitlementService.contact_usage(
            db, client, reference=reference, exclude_booking_id=exclude_booking_id
        )
        return {
            "base": base,
            "extra": extra,
            "limit": limit,
            "used": used,
            "remaining": max(limit - used, 0),
            "month": month_key,
        }

    @staticmethod
    def _age_years(dob_str: Optional[str], reference: Optional[Any] = None) -> Optional[int]:
        if not dob_str:
            return None
        try:
            born = datetime.fromisoformat(str(dob_str).strip()[:10]).date()
        except Exception:
            return None
        ref_date = CorporateEntitlementService._parse_reference(reference).date()
        years = ref_date.year - born.year - ((ref_date.month, ref_date.day) < (born.month, born.day))
        return years

    @staticmethod
    async def validate_dependant_eligibility(
        db: AsyncIOMotorDatabase,
        organisation: Optional[Dict[str, Any]],
        guardian_client: Any = None,
        guardian_email: Optional[str] = None,
        child_dob: Optional[str] = None,
        reference: Optional[Any] = None,
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """Strictly verify whether a child/dependant qualifies for corporate-sponsored counselling."""
        if not organisation or organisation.get("status") != "active":
            return False, "This corporate organisation is not active.", None

        if not organisation.get("dependant_counselling_enabled", False):
            return False, (
                f"{organisation.get('name', 'This organisation')} does not currently have "
                "child/dependant counselling benefits enabled under its corporate agreement."
            ), None

        org_id = organisation.get("id")
        contact = None

        if guardian_client is not None:
            g_contact_id = (
                guardian_client.get("organisation_contact_id")
                if isinstance(guardian_client, dict)
                else getattr(guardian_client, "organisation_contact_id", None)
            )
            if g_contact_id:
                contact = await db.organisation_contacts.find_one(
                    {"id": str(g_contact_id), "organisation_id": org_id, "active": True},
                    {"_id": 0},
                )
            if not contact:
                g_email = (
                    guardian_client.get("email")
                    if isinstance(guardian_client, dict)
                    else getattr(guardian_client, "email", None)
                )
                guardian_email = guardian_email or g_email

        norm_email = CorporateEntitlementService.normalize_email(guardian_email)
        if not contact and norm_email:
            contact = await db.organisation_contacts.find_one(
                {"organisation_id": org_id, "email_normalized": norm_email, "active": True},
                {"_id": 0},
            )

        if not contact:
            return False, (
                "Only children of active registered employees are eligible for corporate-sponsored counselling. "
                "The guardian is not linked to an active employee roster record for this organisation."
            ), None

        if contact.get("dependant_counselling_eligible") is False:
            return False, (
                "This employee account is not covered for child/dependant counselling under the corporate benefit."
            ), None

        max_age = int(organisation.get("dependant_max_age") or 18)
        age = CorporateEntitlementService._age_years(child_dob, reference=reference)
        if age is not None and age > max_age:
            return False, (
                f"Corporate dependant counselling covers dependants up to age {max_age}."
            ), None

        return True, None, contact

    @staticmethod
    async def validate_slot(
        db: AsyncIOMotorDatabase,
        client: Any,
        starts_at: Any,
        exclude_booking_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        def value(field: str):
            return client.get(field) if isinstance(client, dict) else getattr(client, field, None)

        organisation_id = value("organisation_id")
        if organisation_id and value("is_minor"):
            org = await db.organisations.find_one({"id": organisation_id}, {"_id": 0})
            guardian_id = value("primary_guardian_id")
            guardian_doc = (
                await db.crm_clients.find_one({"id": guardian_id}, {"_id": 0})
                if guardian_id
                else None
            )
            eligible, reason, _ = await CorporateEntitlementService.validate_dependant_eligibility(
                db,
                organisation=org,
                guardian_client=guardian_doc,
                child_dob=value("date_of_birth"),
                reference=starts_at,
            )
            if not eligible:
                return False, reason

        entitlement = await CorporateEntitlementService.remaining_for_client(
            db, client, reference=starts_at
        )
        if entitlement is None:
            return True, None
        if entitlement["limit"] <= 0:
            return False, (
                "Your corporate email is not currently linked to an active FCA employee roster entry. "
                "Please contact your organisation or FCA before booking."
            )
        if entitlement["remaining"] <= 0:
            return False, (
                f"You have used your {entitlement['limit']} allocated corporate session(s) for "
                f"{entitlement['month']}. Additional sessions require therapist approval."
            )

        if await CorporateEntitlementService.has_weekly_booking(
            db, client, starts_at, exclude_booking_id=exclude_booking_id
        ):
            return False, (
                "Corporate counselling allows one session per calendar week. "
                "Please choose a date in another week."
            )
        if await CorporateEntitlementService.has_session_within_six_days(
            db, client, starts_at, exclude_booking_id=exclude_booking_id
        ):
            return False, (
                "Please allow at least 6 full days (144 hours) between counselling "
                "sessions, including across calendar weeks."
            )
        return True, None

    @staticmethod
    async def organisation_pool_summary(
        db: AsyncIOMotorDatabase,
        organisation_id: str,
        reference: Optional[Any] = None,
    ) -> Dict[str, int]:
        contacts = await db.organisation_contacts.find(
            {
                "organisation_id": organisation_id,
                "active": True,
                "email_normalized": {"$nin": [None, ""]},
            },
            {"_id": 0, "base_session_allocation": 1, "extra_sessions_by_month": 1},
        ).to_list(50000)

        month_key = CorporateEntitlementService.month_key(reference)
        member_count = len(contacts)
        base_sessions = sum(
            int(contact.get("base_session_allocation") or DEFAULT_SESSIONS_PER_MONTH)
            for contact in contacts
        )
        approved_extra_sessions = sum(
            CorporateEntitlementService._approved_extra_for_month(contact, month_key)
            for contact in contacts
        )
        return {
            "member_count": member_count,
            "base_sessions": base_sessions,
            "approved_extra_sessions": approved_extra_sessions,
            "allocated_sessions": base_sessions + approved_extra_sessions,
            "month": month_key,
        }
