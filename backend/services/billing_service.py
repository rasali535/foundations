from datetime import datetime, timezone
from decimal import Decimal
import io
import logging
import math
import html
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from uuid import uuid4
from fastapi import HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from models import (
    now_iso,
    Invoice,
    InvoiceItem,
    InvoiceBookingLink,
    InvoicePreviewItem,
    InvoicePreviewResponse,
    SESSION_RATES,
    SESSION_TYPE_DESCRIPTIONS,
    DEFAULT_CURRENCY,
    InvoiceProfile
)
from services.audit_service import AuditService

# ReportLab imports for safe PDF generation
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable, Image as RLImage
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT

class BillingService:
    @staticmethod
    async def get_next_invoice_number(db: AsyncIOMotorDatabase, year: Optional[int] = None) -> str:
        """
        Generate atomic sequential invoice number in format FCA-INV-YYYY-0001
        Uses system_counters with concurrency protection.
        """
        if year is None:
            year = datetime.now(timezone.utc).year
        counter_id = f"invoice_number_seq_{year}"
        try:
            counter = await db.system_counters.find_one_and_update(
                {"_id": counter_id},
                {"$inc": {"seq": 1}},
                upsert=True,
                return_document=True
            )
            seq = counter.get("seq", 1) if counter else 1
            return f"FCA-INV-{year}-{seq:04d}"
        except Exception as e:
            logging.warning(f"Counter increment fallback for invoice number: {e}")
            count = await db.invoices.count_documents({"invoice_number": {"$regex": f"^FCA-INV-{year}-"}})
            return f"FCA-INV-{year}-{count + 1:04d}"

    @staticmethod
    async def get_uninvoiced_completed_sessions(
        db: AsyncIOMotorDatabase,
        organisation_id: str,
        start_date: str,
        end_date: str
    ) -> List[Dict[str, Any]]:
        """
        Find billable, uninvoiced sessions for an organisation within a date range.

        Organisation attribution rules:
        1. A booking explicitly stamped with organisation_id is authoritative. This
           includes historical sessions selected during a migration/link operation.
        2. Older corporate bookings that predate booking-level attribution may still
           be billed via the client's current organisation link, but only when the
           booking has no organisation_id at all.
        3. status must be one of ['completed', 'late_cancelled_billable'].
        4. starts_at must fall within [start_date, end_date].
        5. Any booking already linked to an active invoice is excluded.
        """
        # Current organisation members are used only for the legacy fallback below.
        # Explicit booking-level organisation attribution always takes precedence.
        client_docs = await db.crm_clients.find(
            {"organisation_id": organisation_id},
            {"id": 1, "organisation_link_source": 1, "_id": 0}
        ).to_list(10000)
        legacy_client_ids = [
            c["id"]
            for c in client_docs
            if c.get("id") and c.get("organisation_link_source") != "historical_migration"
        ]

        # Find all booking IDs already attached to an active invoice (draft, issued, paid)
        active_invoices = await db.invoices.find(
            {"organisation_id": organisation_id, "status": {"$in": ["draft", "issued", "paid"]}},
            {"id": 1, "_id": 0}
        ).to_list(10000)
        active_invoice_ids = [inv["id"] for inv in active_invoices if "id" in inv]

        linked_booking_docs = []
        if active_invoice_ids:
            linked_booking_docs = await db.invoice_booking_links.find(
                {"invoice_id": {"$in": active_invoice_ids}},
                {"booking_id": 1, "_id": 0}
            ).to_list(50000)
        already_invoiced_booking_ids = set(l["booking_id"] for l in linked_booking_docs if "booking_id" in l)

        # Query all potentially billable bookings and resolve organisation ownership
        # from the booking snapshot first. This makes selected historical sessions
        # immediately visible on invoice preview/generation for the attributed org.
        booking_cursor = db.bookings.find({
            "status": {"$in": ["completed", "late_cancelled_billable"]},
            "$or": [
                {"organisation_id": organisation_id},
                {
                    "client_id": {"$in": legacy_client_ids},
                    "$or": [
                        {"organisation_id": None},
                        {"organisation_id": {"$exists": False}},
                    ],
                },
            ],
        })
        all_completed = await booking_cursor.to_list(20000)

        eligible_bookings = []
        for b in all_completed:
            # Check date range using ISO date prefix YYYY-MM-DD
            starts_at = b.get("starts_at", "")
            date_str = starts_at[:10] if len(starts_at) >= 10 else ""
            if not date_str:
                continue
            if date_str < start_date or date_str > end_date:
                continue
            
            # Double-billing check: must not be in already_invoiced_booking_ids
            bid = b.get("id")
            if bid in already_invoiced_booking_ids:
                continue
            # Also check direct active_invoice_id if set
            if b.get("active_invoice_id") and b.get("active_invoice_id") in active_invoice_ids:
                continue

            eligible_bookings.append(b)

        return eligible_bookings

    @staticmethod
    async def get_uninvoiced_private_sessions(db: AsyncIOMotorDatabase, payer_client_id: str, start_date: str, end_date: str, included_client_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Return billable private bookings for one payer; corporate-attributed bookings are never included."""
        payer = await db.crm_clients.find_one({"id": payer_client_id}, {"_id": 0})
        if not payer:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Private billing client not found")
        active_ids = [d.get("id") for d in await db.invoices.find(
            {"client_id": payer_client_id, "payer_type": "private_client", "status": {"$in": ["draft", "issued", "paid"]}},
            {"id": 1, "_id": 0}
        ).to_list(10000) if d.get("id")]
        linked_ids = set()
        if active_ids:
            links = await db.invoice_booking_links.find(
                {"invoice_id": {"$in": active_ids}}, {"booking_id": 1, "_id": 0}
            ).to_list(50000)
            linked_ids = {x.get("booking_id") for x in links if x.get("booking_id")}
        if included_client_ids is None:
            linked_patients = await db.crm_clients.find(
                {"$or": [{"billing_client_id": payer_client_id}, {"primary_guardian_id": payer_client_id}]},
                {"_id": 0, "id": 1}
            ).to_list(10000)
            selected_patient_ids = {payer_client_id} | {p.get("id") for p in linked_patients if p.get("id")}
        else:
            # Explicitly selected private CRM profiles are authorised by the admin
            # for this payer's invoice/statement, even when no guardian relationship
            # exists in CRM. Corporate-attributed bookings remain excluded below.
            selected_docs = await db.crm_clients.find(
                {"id": {"$in": list(set(included_client_ids) | {payer_client_id})}},
                {"_id": 0, "id": 1, "organisation_id": 1}
            ).to_list(10000)
            selected_patient_ids = {
                doc.get("id") for doc in selected_docs
                if doc.get("id") and doc.get("organisation_id") in (None, "")
            } | {payer_client_id}
        # Fetch by billable status, then apply payer/organisation rules in Python.
        # MongoDB's equality-to-None branch does not include empty-string legacy
        # organisation_id values, which silently dropped otherwise-private bookings.
        bookings = await db.bookings.find(
            {"status": {"$in": ["completed", "late_cancelled_billable", "no_show"]}},
            {"_id": 0}
        ).to_list(50000)
        eligible = []
        for booking in bookings:
            payer_type = booking.get("payer_type")
            if payer_type not in (None, "", "private_client"):
                continue
            # Any non-empty organisation attribution is authoritative, even if
            # payer_type was incorrectly left as private_client.
            if booking.get("organisation_id") not in (None, ""):
                continue
            day = str(booking.get("starts_at") or "")[:10]
            if not day or day < start_date or day > end_date or booking.get("id") in linked_ids:
                continue
            active_id = booking.get("active_invoice_id")
            if active_id and await db.invoices.find_one(
                {"id": active_id, "status": {"$in": ["draft", "issued", "paid"]}}, {"id": 1}
            ):
                continue
            patient = await db.crm_clients.find_one(
                {"id": booking.get("client_id")},
                {"_id": 0, "billing_client_id": 1, "primary_guardian_id": 1}
            )
            # Prefer explicit booking payer/guardian attribution, then CRM billing
            # relationships. This rolls a payer's own sessions and linked adult/minor
            # patient profiles into the same invoice.
            resolved = (
                booking.get("payer_client_id")
                or booking.get("guardian_client_id")
                or (patient or {}).get("billing_client_id")
                or (patient or {}).get("primary_guardian_id")
                or booking.get("client_id")
            )
            is_billable = (
                booking.get("status") in {"completed", "late_cancelled_billable"}
                or (
                    booking.get("status") == "no_show"
                    and booking.get("cancellation_billing_status") != "non_billable"
                )
            )
            # A selected client's own self-attributed booking belongs on this payer's
            # invoice when the admin explicitly selected that client. Only a genuinely
            # unrelated third-party payer should block the booking.
            explicit_booking_payer = booking.get("payer_client_id")
            explicit_other_payer = explicit_booking_payer and explicit_booking_payer not in {
                payer_client_id, booking.get("client_id")
            }
            explicitly_selected = included_client_ids is not None and booking.get("client_id") in set(included_client_ids)
            payer_matches = resolved == payer_client_id or explicitly_selected
            if (
                booking.get("client_id") in selected_patient_ids
                and payer_matches
                and is_billable
                and not explicit_other_payer
            ):
                eligible.append(booking)
        return eligible

    @staticmethod
    async def preview_private_invoice(db: AsyncIOMotorDatabase, client_id: str, start_date: str, end_date: str, included_client_ids: Optional[List[str]] = None) -> InvoicePreviewResponse:
        payer = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
        if not payer:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Private billing client not found")
        sessions = await BillingService.get_uninvoiced_private_sessions(db, client_id, start_date, end_date, included_client_ids)
        items, subtotal, total, total_sessions = await BillingService._private_invoice_totals(db, sessions)
        name = " ".join(x for x in [payer.get("first_name"), payer.get("last_name")] if x).strip() or "Private Client"
        return InvoicePreviewResponse(
            client_id=client_id, payer_type="private_client", organisation_name=name,
            billing_period_start=start_date, billing_period_end=end_date, currency=DEFAULT_CURRENCY,
            items=items, total_sessions=total_sessions, subtotal=float(subtotal), total=float(total)
        )

    @staticmethod
    async def create_private_draft_invoice(db: AsyncIOMotorDatabase, client_id: str, start_date: str, end_date: str,
                                           due_date: Optional[str] = None, invoice_notes: Optional[str] = None,
                                           actor_user_id: Optional[str] = None, actor_name: Optional[str] = None,
                                           custom_rates: Optional[Dict[str, float]] = None,
                                           included_client_ids: Optional[List[str]] = None) -> Tuple[Invoice, List[InvoiceItem]]:
        payer = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
        if not payer:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Private billing client not found")
        sessions = await BillingService.get_uninvoiced_private_sessions(db, client_id, start_date, end_date, included_client_ids)
        if not sessions:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="No eligible uninvoiced private sessions found for this client and billing period.")
        previews, subtotal, total, total_sessions = await BillingService._private_invoice_totals(
            db, sessions, custom_rates=custom_rates
        )
        profile = await BillingService._invoice_profile(db)
        if not due_date:
            due_date = (datetime.now(timezone.utc) + __import__("datetime").timedelta(days=30)).date().isoformat()
        name = " ".join(x for x in [payer.get("first_name"), payer.get("last_name")] if x).strip() or "Private Client"
        invoice = Invoice(
            invoice_number=await BillingService.get_next_invoice_number(db, int(start_date[:4]) if start_date[:4].isdigit() else datetime.now(timezone.utc).year),
            organisation_id=None, organisation_name=name, client_id=client_id, payer_type="private_client",
            billing_period_start=start_date, billing_period_end=end_date, currency=DEFAULT_CURRENCY,
            subtotal=float(subtotal), total=float(total), total_sessions=total_sessions, status="draft",
            due_date=due_date, created_by=actor_user_id, invoice_notes=invoice_notes,
            issuer_details=profile.model_dump(),
            bill_to_details={"name": name, "email": payer.get("email"), "phone": payer.get("phone"),
                             "address": payer.get("billing_address") or payer.get("location")},
            created_at=now_iso(), updated_at=now_iso()
        )
        items = [InvoiceItem(invoice_id=invoice.id, session_type=x.session_type, description=x.description,
                             quantity=x.quantity, unit_price=x.unit_price, line_total=x.line_total, created_at=now_iso())
                 for x in previews]
        links = [InvoiceBookingLink(invoice_id=invoice.id, booking_id=b["id"],
                                    session_type=str(b.get("session_type", "individual")),
                                    starts_at=b.get("starts_at"), created_at=now_iso())
                 for b in sessions if b.get("id")]
        await db.invoices.insert_one(invoice.model_dump())
        if items:
            await db.invoice_items.insert_many([x.model_dump() for x in items])
        if links:
            await db.invoice_booking_links.insert_many([x.model_dump() for x in links])
            await db.bookings.update_many({"id": {"$in": [x.booking_id for x in links]}},
                                          {"$set": {"active_invoice_id": invoice.id, "updated_at": now_iso()}})
        await AuditService.log_activity(db=db, action="private_invoice_created", actor_user_id=actor_user_id,
            actor_name=actor_name, metadata={"invoice_id": invoice.id, "invoice_number": invoice.invoice_number,
            "client_id": client_id, "total_sessions": total_sessions, "total_amount": float(total)})
        return invoice, items

    @staticmethod
    async def _private_session_charge_details(
        db: AsyncIOMotorDatabase,
        sessions: List[Dict[str, Any]],
        custom_rates: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Return per-booking charges using the exact rate and duration rules used by private invoices."""
        overrides = BillingService._private_custom_rates(custom_rates) or {}
        patient_ids = list({str(b.get("client_id")) for b in sessions if b.get("client_id")})
        patients = await db.crm_clients.find(
            {"id": {"$in": patient_ids}},
            {"_id": 0, "id": 1, "date_of_birth": 1, "is_minor": 1}
        ).to_list(10000)
        patient_by_id = {p.get("id"): p for p in patients}
        details: Dict[str, Dict[str, Any]] = {}

        for booking in sessions:
            session_type = BillingService._normalise_session_type(booking.get("session_type", "individual"))
            hours = int(BillingService._billable_hour_counts([booking]).get(session_type, 1) or 1)
            age_category = None
            if session_type == "individual":
                patient = patient_by_id.get(booking.get("client_id"), {})
                is_child = patient.get("is_minor") is True
                dob = patient.get("date_of_birth")
                if dob:
                    try:
                        birth_date = datetime.fromisoformat(str(dob).replace("Z", "+00:00")).date()
                        session_date = datetime.fromisoformat(str(booking.get("starts_at", "")).replace("Z", "+00:00")).date()
                        age = session_date.year - birth_date.year - ((session_date.month, session_date.day) < (birth_date.month, birth_date.day))
                        is_child = age < 18
                    except (TypeError, ValueError):
                        pass
                age_category = "Child" if is_child else "Adult"
                rate_key = "individual_child" if is_child else "individual_adult"
            else:
                rate_key = session_type

            # An individual override deliberately consolidates adult and child
            # sessions into the same invoice line, preserving legacy behavior.
            if rate_key.startswith("individual_") and "individual" in overrides:
                rate_key = "individual"
            defaults = {
                "individual_adult": Decimal("500.00"),
                "individual_child": Decimal("400.00"),
                "individual": Decimal("500.00"),
                "couple": Decimal("600.00"),
                "family": Decimal("600.00"),
            }
            rate = overrides.get(rate_key, defaults.get(rate_key, Decimal("0.00")))
            details[str(booking.get("id") or id(booking))] = {
                "rate_key": rate_key,
                "hours": hours,
                "unit_price": rate,
                "line_total": (Decimal(hours) * rate).quantize(Decimal("0.01")),
                "age_category": age_category,
            }
        return details

    @staticmethod
    async def _private_invoice_totals(
        db: AsyncIOMotorDatabase,
        sessions: List[Dict[str, Any]],
        custom_rates: Optional[Dict[str, float]] = None,
    ) -> Tuple[List[InvoicePreviewItem], Decimal, Decimal, int]:
        """Aggregate invoice lines from the shared per-booking private charge calculation."""
        details = await BillingService._private_session_charge_details(db, sessions, custom_rates)
        counts: Dict[str, int] = {}
        rates: Dict[str, Decimal] = {}
        for booking in sessions:
            detail = details.get(str(booking.get("id") or id(booking)))
            if not detail:
                continue
            key = detail["rate_key"]
            counts[key] = counts.get(key, 0) + detail["hours"]
            rates[key] = detail["unit_price"]

        descriptions = {
            "individual_adult": "Adult Individual Session",
            "individual_child": "Child Individual Session",
            "individual": "Individual Sessions",
            "couple": "Couples Session",
            "family": "Family Session",
        }
        items: List[InvoicePreviewItem] = []
        subtotal = Decimal("0.00")
        total_sessions = 0
        for rate_key, quantity in counts.items():
            if quantity <= 0:
                continue
            rate = rates[rate_key]
            line_total = (Decimal(quantity) * rate).quantize(Decimal("0.01"))
            subtotal += line_total
            total_sessions += quantity
            items.append(InvoicePreviewItem(
                session_type=rate_key,
                description=descriptions.get(rate_key, f"{rate_key.replace('_', ' ').title()} Session"),
                quantity=quantity,
                unit_price=float(rate),
                line_total=float(line_total)
            ))
        total = subtotal.quantize(Decimal("0.01"))
        return items, subtotal, total, total_sessions

    @staticmethod
    def _private_custom_rates(custom_rates: Optional[Dict[str, float]]) -> Optional[Dict[str, Decimal]]:
        if not custom_rates:
            return None
        allowed = {"individual", "couple", "family"}
        if set(custom_rates) - allowed:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported private invoice rate type.")
        rates: Dict[str, Decimal] = {}
        for session_type, value in custom_rates.items():
            try:
                rate = Decimal(str(value))
            except Exception:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid {session_type} rate.")
            if not rate.is_finite() or rate < 0:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{session_type.capitalize()} rate must be a non-negative amount.")
            rates[session_type] = rate.quantize(Decimal("0.01"))
        return rates

    @staticmethod
    def _normalise_session_type(value: Any) -> str:
        """Map legacy singular/plural session labels to the canonical billing categories."""
        raw = str(value or "individual").strip().lower().replace("-", "_").replace(" ", "_")
        aliases = {
            "individuals": "individual",
            "individual_session": "individual",
            "individual_sessions": "individual",
            "couples": "couple",
            "couple_session": "couple",
            "couples_session": "couple",
            "couple_sessions": "couple",
            "couples_sessions": "couple",
            "families": "family",
            "family_session": "family",
            "family_sessions": "family",
        }
        return aliases.get(raw, raw)

    @staticmethod
    def _billable_hour_counts(bookings: List[Dict[str, Any]]) -> Dict[str, int]:
        """Round each booking duration using the 15-minute grace rule, grouped by canonical session type."""
        counts: Dict[str, int] = {}
        for booking in bookings:
            stype = BillingService._normalise_session_type(booking.get("session_type", "individual"))
            try:
                start = datetime.fromisoformat(str(booking["starts_at"]).replace("Z", "+00:00"))
                end = datetime.fromisoformat(str(booking["ends_at"]).replace("Z", "+00:00"))
                minutes = (end - start).total_seconds() / 60
                if minutes <= 0:
                    raise ValueError("Booking end must be after start")
                complete_hours = int(minutes // 60)
                extra_minutes = minutes - (complete_hours * 60)
                # Allow up to 14 minutes beyond a whole hour without adding
                # another billable hour. At 15 minutes, round up.
                hours = max(1, complete_hours + (1 if extra_minutes >= 15 else 0))
            except (KeyError, TypeError, ValueError):
                hours = 1
            counts[stype] = counts.get(stype, 0) + hours
        return counts

    @staticmethod
    def _organisation_rates(org: Dict[str, Any]) -> Dict[str, Decimal]:
        return {
            "individual": Decimal(str(org.get("rate_individual"))) if org.get("rate_individual") is not None else SESSION_RATES["individual"],
            "couple": Decimal(str(org.get("rate_couple"))) if org.get("rate_couple") is not None else SESSION_RATES["couple"],
            "family": Decimal(str(org.get("rate_family"))) if org.get("rate_family") is not None else SESSION_RATES["family"],
        }

    @staticmethod
    async def _invoice_profile(db: AsyncIOMotorDatabase) -> InvoiceProfile:
        doc = await db.invoice_profiles.find_one({"_id": "default"})
        if not doc:
            return InvoiceProfile()
        doc.pop("_id", None)
        return InvoiceProfile(**doc)

    @staticmethod
    def calculate_totals(
        session_counts: Dict[str, int],
        rates: Optional[Dict[str, Decimal]] = None,
    ) -> Tuple[List[InvoicePreviewItem], Decimal, Decimal, int]:
        """Calculate invoice items with organisation-specific rates when configured."""
        items: List[InvoicePreviewItem] = []
        subtotal = Decimal("0.00")
        total_sessions = 0
        rate_map = rates or SESSION_RATES

        for s_type in ["individual", "couple", "family"]:
            qty = session_counts.get(s_type, 0)
            if qty > 0:
                rate = rate_map.get(s_type, SESSION_RATES.get(s_type, Decimal("0.00")))
                line_total = Decimal(qty) * rate
                subtotal += line_total
                total_sessions += qty
                items.append(InvoicePreviewItem(
                    session_type=s_type,
                    description=SESSION_TYPE_DESCRIPTIONS.get(s_type, f"{s_type.capitalize()} Counselling"),
                    quantity=qty,
                    unit_price=float(rate),
                    line_total=float(line_total)
                ))

        for s_type, qty in session_counts.items():
            if s_type not in ["individual", "couple", "family"] and qty > 0:
                rate = rate_map.get(s_type, SESSION_RATES.get(s_type, Decimal("350.00")))
                line_total = Decimal(qty) * rate
                subtotal += line_total
                total_sessions += qty
                items.append(InvoicePreviewItem(
                    session_type=s_type,
                    description=SESSION_TYPE_DESCRIPTIONS.get(s_type, f"{s_type.capitalize()} Counselling"),
                    quantity=qty,
                    unit_price=float(rate),
                    line_total=float(line_total)
                ))

        total = subtotal
        return items, subtotal, total, total_sessions

    @staticmethod
    async def preview_invoice(
        db: AsyncIOMotorDatabase,
        organisation_id: str,
        start_date: str,
        end_date: str
    ) -> InvoicePreviewResponse:
        """
        Generate live preview of completed uninvoiced sessions without modifying the database.
        """
        org = await db.organisations.find_one({"id": organisation_id})
        if not org:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organisation not found")

        eligible_sessions = await BillingService.get_uninvoiced_completed_sessions(
            db, organisation_id, start_date, end_date
        )

        counts = BillingService._billable_hour_counts(eligible_sessions)

        rates = BillingService._organisation_rates(org)
        items, subtotal, total, total_sessions = BillingService.calculate_totals(counts, rates=rates)

        return InvoicePreviewResponse(
            organisation_id=organisation_id,
            organisation_name=org.get("name", "Unknown Organisation"),
            billing_period_start=start_date,
            billing_period_end=end_date,
            currency=str(org.get("billing_currency") or DEFAULT_CURRENCY).upper(),
            items=items,
            total_sessions=total_sessions,
            subtotal=float(subtotal),
            total=float(total)
        )

    @staticmethod
    async def create_draft_invoice(
        db: AsyncIOMotorDatabase,
        organisation_id: str,
        start_date: str,
        end_date: str,
        due_date: Optional[str] = None,
        purchase_order_reference: Optional[str] = None,
        billing_contact_name: Optional[str] = None,
        billing_email: Optional[str] = None,
        billing_phone: Optional[str] = None,
        billing_address: Optional[str] = None,
        invoice_notes: Optional[str] = None,
        actor_user_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Tuple[Invoice, List[InvoiceItem]]:
        """
        Create a new draft invoice linked to completed sessions.
        Atomically establishes invoice_booking_links and locks bookings from double-billing.
        """
        org = await db.organisations.find_one({"id": organisation_id})
        if not org:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Organisation not found")

        eligible_sessions = await BillingService.get_uninvoiced_completed_sessions(
            db, organisation_id, start_date, end_date
        )
        if not eligible_sessions:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No eligible completed uninvoiced sessions found for this organisation and billing period."
            )

        counts = BillingService._billable_hour_counts(eligible_sessions)

        rates = BillingService._organisation_rates(org)
        items_preview, subtotal, total, total_sessions = BillingService.calculate_totals(counts, rates=rates)
        profile = await BillingService._invoice_profile(db)
        currency = str(org.get("billing_currency") or DEFAULT_CURRENCY).upper()

        if not due_date:
            payment_terms_days = max(int(org.get("payment_terms_days") or 30), 0)
            due_date = (datetime.now(timezone.utc) + __import__("datetime").timedelta(days=payment_terms_days)).date().isoformat()

        issuer_details = profile.model_dump()
        bill_to_details = {
            "name": org.get("name", "Corporate Client"),
            "contact_name": billing_contact_name or org.get("billing_contact_name") or org.get("contact_person"),
            "email": billing_email or org.get("billing_email") or org.get("contact_email"),
            "phone": billing_phone or org.get("billing_phone") or org.get("contact_phone"),
            "address": billing_address or org.get("billing_address"),
            "registration_number": org.get("registration_number"),
            "tax_number": org.get("tax_number"),
        }

        year = int(start_date[:4]) if len(start_date) >= 4 and start_date[:4].isdigit() else datetime.now(timezone.utc).year
        invoice_number = await BillingService.get_next_invoice_number(db, year)

        invoice = Invoice(
            invoice_number=invoice_number,
            organisation_id=organisation_id,
            organisation_name=org.get("name", "Corporate Client"),
            billing_period_start=start_date,
            billing_period_end=end_date,
            currency=currency,
            subtotal=float(subtotal),
            total=float(total),
            total_sessions=total_sessions,
            status="draft",
            due_date=due_date,
            created_by=actor_user_id,
            purchase_order_reference=purchase_order_reference or org.get("purchase_order_reference"),
            invoice_notes=invoice_notes or org.get("invoice_notes"),
            issuer_details=issuer_details,
            bill_to_details=bill_to_details,
            created_at=now_iso(),
            updated_at=now_iso()
        )

        # Create Invoice Items
        invoice_items: List[InvoiceItem] = []
        for prev in items_preview:
            item = InvoiceItem(
                invoice_id=invoice.id,
                session_type=prev.session_type,
                description=prev.description,
                quantity=prev.quantity,
                unit_price=prev.unit_price,
                line_total=prev.line_total,
                created_at=now_iso()
            )
            invoice_items.append(item)

        # Create Booking Links
        booking_links: List[InvoiceBookingLink] = []
        booking_ids: List[str] = []
        for b in eligible_sessions:
            bid = b.get("id")
            booking_ids.append(bid)
            booking_links.append(InvoiceBookingLink(
                invoice_id=invoice.id,
                booking_id=bid,
                session_type=str(b.get("session_type", "individual")),
                starts_at=b.get("starts_at"),
                created_at=now_iso()
            ))

        # Atomic persistence
        await db.invoices.insert_one(invoice.model_dump())
        if invoice_items:
            await db.invoice_items.insert_many([it.model_dump() for it in invoice_items])
        if booking_links:
            await db.invoice_booking_links.insert_many([bl.model_dump() for bl in booking_links])

        # Mark active_invoice_id on bookings
        if booking_ids:
            await db.bookings.update_many(
                {"id": {"$in": booking_ids}},
                {"$set": {"active_invoice_id": invoice.id, "updated_at": now_iso()}}
            )

        # Audit log
        await AuditService.log_activity(
            db=db,
            action="invoice_created",
            actor_user_id=actor_user_id,
            actor_name=actor_name,
            metadata={
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "organisation_id": organisation_id,
                "total_sessions": total_sessions,
                "total_amount": float(total)
            }
        )

        return invoice, invoice_items

    @staticmethod
    async def issue_invoice(
        db: AsyncIOMotorDatabase,
        invoice_id: str,
        actor_user_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Invoice:
        """
        Transition invoice from draft -> issued.
        Sets issued_at timestamp and locks financial record.
        """
        invoice_doc = await db.invoices.find_one({"id": invoice_id})
        if not invoice_doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
        if invoice_doc.get("status") != "draft":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot issue invoice with status '{invoice_doc.get('status')}'. Must be draft."
            )

        now = now_iso()
        await db.invoices.update_one(
            {"id": invoice_id},
            {"$set": {"status": "issued", "issued_at": now, "updated_at": now}}
        )

        updated_doc = await db.invoices.find_one({"id": invoice_id})
        updated_invoice = Invoice(**updated_doc)

        await AuditService.log_activity(
            db=db,
            action="invoice_issued",
            actor_user_id=actor_user_id,
            actor_name=actor_name,
            metadata={
                "invoice_id": invoice_id,
                "invoice_number": updated_invoice.invoice_number,
                "organisation_id": updated_invoice.organisation_id,
                "issued_at": now
            }
        )

        return updated_invoice

    @staticmethod
    async def mark_invoice_paid(
        db: AsyncIOMotorDatabase,
        invoice_id: str,
        actor_user_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Invoice:
        """
        Transition invoice from issued -> paid.
        Stores paid_at timestamp.
        """
        invoice_doc = await db.invoices.find_one({"id": invoice_id})
        if not invoice_doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
        if invoice_doc.get("status") != "issued":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot mark invoice as paid with status '{invoice_doc.get('status')}'. Must be issued."
            )

        now = now_iso()
        await db.invoices.update_one(
            {"id": invoice_id},
            {"$set": {"status": "paid", "paid_at": now, "updated_at": now}}
        )

        updated_doc = await db.invoices.find_one({"id": invoice_id})
        updated_invoice = Invoice(**updated_doc)

        await AuditService.log_activity(
            db=db,
            action="invoice_marked_paid",
            actor_user_id=actor_user_id,
            actor_name=actor_name,
            metadata={
                "invoice_id": invoice_id,
                "invoice_number": updated_invoice.invoice_number,
                "organisation_id": updated_invoice.organisation_id,
                "paid_at": now
            }
        )

        return updated_invoice

    @staticmethod
    async def cancel_invoice(
        db: AsyncIOMotorDatabase,
        invoice_id: str,
        reason: Optional[str] = "Cancelled by admin",
        actor_user_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Invoice:
        """
        Cancels an invoice, preserves historical invoice record, and releases
        linked bookings so they can be re-invoiced if needed.
        """
        invoice_doc = await db.invoices.find_one({"id": invoice_id})
        if not invoice_doc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invoice not found")
        if invoice_doc.get("status") == "cancelled":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invoice is already cancelled.")

        now = now_iso()
        # Find all linked bookings
        links = await db.invoice_booking_links.find({"invoice_id": invoice_id}).to_list(10000)
        booking_ids = [l["booking_id"] for l in links if "booking_id" in l]

        # Release active_invoice_id from bookings
        if booking_ids:
            await db.bookings.update_many(
                {"id": {"$in": booking_ids}, "active_invoice_id": invoice_id},
                {"$set": {"active_invoice_id": None, "updated_at": now}}
            )

        # Update invoice status to cancelled
        await db.invoices.update_one(
            {"id": invoice_id},
            {"$set": {
                "status": "cancelled",
                "cancelled_at": now,
                "cancellation_reason": reason,
                "updated_at": now
            }}
        )

        updated_doc = await db.invoices.find_one({"id": invoice_id})
        updated_invoice = Invoice(**updated_doc)

        await AuditService.log_activity(
            db=db,
            action="invoice_cancelled",
            actor_user_id=actor_user_id,
            actor_name=actor_name,
            metadata={
                "invoice_id": invoice_id,
                "invoice_number": updated_invoice.invoice_number,
                "organisation_id": updated_invoice.organisation_id,
                "cancellation_reason": reason,
                "released_bookings_count": len(booking_ids)
            }
        )

        return updated_invoice

    @staticmethod
    def generate_invoice_pdf(
        invoice: Invoice,
        items: List[InvoiceItem],
        organisation: Optional[Dict[str, Any]] = None
    ) -> bytes:
        """
        Generate a professional, privacy-preserving PDF invoice using ReportLab.
        STRICT COMPLIANCE:
        - Only aggregate line items (quantity, unit rate, line total)
        - Bill to: Organisation name
        - ZERO client names, emails, phone numbers, CRM IDs, or clinical information
        """
        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            rightMargin=40,
            leftMargin=40,
            topMargin=40,
            bottomMargin=40
        )

        styles = getSampleStyleSheet()
        
        # Define bespoke styles
        title_style = ParagraphStyle(
            'InvoiceTitle',
            parent=styles['Heading1'],
            fontName='Helvetica-Bold',
            fontSize=18,
            leading=22,
            textColor=colors.HexColor("#0f172a")
        )
        subtitle_style = ParagraphStyle(
            'InvoiceSubtitle',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#64748b")
        )
        badge_style = ParagraphStyle(
            'StatusBadge',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=11,
            leading=14,
            alignment=TA_RIGHT,
            textColor=colors.HexColor("#0f766e") if invoice.status in ["issued", "paid"] else colors.HexColor("#b45309")
        )
        meta_label_style = ParagraphStyle(
            'MetaLabel',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#475569")
        )
        meta_value_style = ParagraphStyle(
            'MetaValue',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=13,
            textColor=colors.HexColor("#0f172a")
        )
        table_header_style = ParagraphStyle(
            'TableHeader',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=9,
            leading=11,
            textColor=colors.HexColor("#ffffff")
        )
        table_cell_style = ParagraphStyle(
            'TableCell',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=12,
            textColor=colors.HexColor("#1e293b")
        )
        table_cell_right_style = ParagraphStyle(
            'TableCellRight',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=9,
            leading=12,
            alignment=TA_RIGHT,
            textColor=colors.HexColor("#1e293b")
        )
        table_total_style = ParagraphStyle(
            'TableTotal',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=10,
            leading=14,
            alignment=TA_RIGHT,
            textColor=colors.HexColor("#0f172a")
        )
        privacy_note_style = ParagraphStyle(
            'PrivacyNote',
            parent=styles['Italic'],
            fontName='Helvetica-Oblique',
            fontSize=8,
            leading=11,
            textColor=colors.HexColor("#94a3b8"),
            alignment=TA_CENTER
        )

        elements = []

        def safe(value: Any) -> str:
            return html.escape(str(value or ""))

        issuer = invoice.issuer_details or {}
        if not issuer:
            issuer = InvoiceProfile().model_dump()
        bill_to = invoice.bill_to_details or {}

        issuer_name = issuer.get("trading_name") or issuer.get("legal_name") or "Foundations Counselling Academy"
        issuer_subtitle_parts = [
            issuer.get("legal_name") if issuer.get("legal_name") != issuer_name else None,
            issuer.get("address"),
            issuer.get("email"),
            issuer.get("phone"),
            issuer.get("website"),
        ]
        issuer_subtitle = "<br/>".join(safe(v) for v in issuer_subtitle_parts if v)

        # Header Block
        logo_path = Path(__file__).resolve().parents[1] / "assets" / "foundations-logo.png"
        brand_parts = []
        if logo_path.exists():
            logo = RLImage(str(logo_path))
            max_logo_width = 150
            max_logo_height = 64
            scale = min(
                max_logo_width / float(logo.imageWidth),
                max_logo_height / float(logo.imageHeight),
                1.0,
            )
            logo.drawWidth = logo.imageWidth * scale
            logo.drawHeight = logo.imageHeight * scale
            brand_parts.append(logo)
        brand_parts.append(Paragraph(safe(issuer_name).upper(), title_style))
        brand_table = Table([[part] for part in brand_parts], colWidths=[330])
        brand_table.setStyle(TableStyle([
            ('LEFTPADDING', (0,0), (-1,-1), 0),
            ('RIGHTPADDING', (0,0), (-1,-1), 0),
            ('TOPPADDING', (0,0), (-1,-1), 0),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
        ]))

        header_table_data = [
            [
                brand_table,
                Paragraph(f"INVOICE<br/><b>{safe(invoice.invoice_number)}</b>", ParagraphStyle(
                    'InvNum', parent=styles['Heading2'], fontName='Helvetica-Bold', fontSize=14, leading=17, alignment=TA_RIGHT, textColor=colors.HexColor("#0f766e")
                ))
            ],
            [
                Paragraph(issuer_subtitle or "Corporate Counselling & Well-being Services", subtitle_style),
                Paragraph(f"Status: <b>{invoice.status.upper()}</b>", badge_style)
            ]
        ]
        header_table = Table(header_table_data, colWidths=[340, 190])
        header_table.setStyle(TableStyle([
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('LEFTPADDING', (0,0), (-1,-1), 0),
            ('RIGHTPADDING', (0,0), (-1,-1), 0),
            ('BOTTOMPADDING', (0,0), (-1,-1), 2),
        ]))
        elements.append(header_table)
        elements.append(Spacer(1, 15))
        elements.append(HRFlowable(width="100%", thickness=1, color=colors.HexColor("#cbd5e1"), spaceAfter=15))

        # Bill To & Meta Section
        org_name = bill_to.get("name") or invoice.organisation_name
        bill_to_lines = [f"<b>Bill To:</b><br/>{safe(org_name)}"]
        if bill_to.get("contact_name"):
            bill_to_lines.append(f"Attn: {safe(bill_to.get('contact_name'))}")
        if bill_to.get("address"):
            bill_to_lines.append(safe(bill_to.get("address")))
        if bill_to.get("email"):
            bill_to_lines.append(safe(bill_to.get("email")))
        if bill_to.get("phone"):
            bill_to_lines.append(safe(bill_to.get("phone")))
        if bill_to.get("registration_number"):
            bill_to_lines.append(f"Registration: {safe(bill_to.get('registration_number'))}")
        if bill_to.get("tax_number"):
            bill_to_lines.append(f"Tax No: {safe(bill_to.get('tax_number'))}")
        bill_to_text = "<br/>".join(bill_to_lines)

        meta_right_data = [
            [Paragraph("Issue Date:", meta_label_style), Paragraph(invoice.issued_at[:10] if invoice.issued_at else invoice.created_at[:10], meta_value_style)],
            [Paragraph("Billing Period:", meta_label_style), Paragraph(f"{invoice.billing_period_start} to {invoice.billing_period_end}", meta_value_style)],
            [Paragraph("Payment Currency:", meta_label_style), Paragraph(invoice.currency, meta_value_style)],
        ]
        if invoice.due_date:
            meta_right_data.append([Paragraph("Due Date:", meta_label_style), Paragraph(invoice.due_date, meta_value_style)])
        if invoice.purchase_order_reference:
            meta_right_data.append([Paragraph("PO / Reference:", meta_label_style), Paragraph(safe(invoice.purchase_order_reference), meta_value_style)])
        if invoice.paid_at:
            meta_right_data.append([Paragraph("Paid Date:", meta_label_style), Paragraph(invoice.paid_at[:10], meta_value_style)])

        meta_right_table = Table(meta_right_data, colWidths=[90, 140])
        meta_right_table.setStyle(TableStyle([
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('BOTTOMPADDING', (0,0), (-1,-1), 2),
            ('TOPPADDING', (0,0), (-1,-1), 2),
            ('LEFTPADDING', (0,0), (-1,-1), 0),
            ('RIGHTPADDING', (0,0), (-1,-1), 0),
        ]))

        info_table_data = [
            [Paragraph(bill_to_text, meta_value_style), meta_right_table]
        ]
        info_table = Table(info_table_data, colWidths=[300, 230])
        info_table.setStyle(TableStyle([
            ('VALIGN', (0,0), (-1,-1), 'TOP'),
            ('LEFTPADDING', (0,0), (-1,-1), 0),
            ('RIGHTPADDING', (0,0), (-1,-1), 0),
        ]))
        elements.append(info_table)
        elements.append(Spacer(1, 25))

        # Items Table
        table_rows = [
            [
                Paragraph("Description", table_header_style),
                Paragraph("Session Type", table_header_style),
                Paragraph("Billable Hours", ParagraphStyle('HRight1', parent=table_header_style, alignment=TA_RIGHT)),
                Paragraph(f"Hourly Rate ({safe(invoice.currency)})", ParagraphStyle('HRight2', parent=table_header_style, alignment=TA_RIGHT)),
                Paragraph(f"Line Total ({safe(invoice.currency)})", ParagraphStyle('HRight3', parent=table_header_style, alignment=TA_RIGHT)),
            ]
        ]

        for item in items:
            table_rows.append([
                Paragraph(item.description, table_cell_style),
                Paragraph(item.session_type.capitalize(), table_cell_style),
                Paragraph(str(item.quantity), table_cell_right_style),
                Paragraph(f"{item.unit_price:,.2f}", table_cell_right_style),
                Paragraph(f"{item.line_total:,.2f}", table_cell_right_style)
            ])

        # Summary Rows
        table_rows.append([
            "",
            "",
            Paragraph(f"<b>{invoice.total_sessions}</b>", table_cell_right_style),
            Paragraph("<b>TOTAL</b>", table_total_style),
            Paragraph(f"<b>{safe(invoice.currency)} {invoice.total:,.2f}</b>", table_total_style)
        ])

        col_widths = [190, 110, 65, 80, 85]
        items_table = Table(table_rows, colWidths=col_widths)
        items_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#0f766e")),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 8),
            ('GRID', (0, 0), (-1, -2), 0.5, colors.HexColor("#e2e8f0")),
            ('LINEBELOW', (0, -1), (-1, -1), 1.5, colors.HexColor("#0f766e")),
            ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor("#f8fafc")),
        ]))
        elements.append(items_table)

        elements.append(Spacer(1, 25))

        payment_lines = []
        if issuer.get("bank_name"):
            payment_lines.append(f"<b>Bank:</b> {safe(issuer.get('bank_name'))}")
        if issuer.get("account_name"):
            payment_lines.append(f"<b>Account Name:</b> {safe(issuer.get('account_name'))}")
        if issuer.get("account_number"):
            payment_lines.append(f"<b>Account Number:</b> {safe(issuer.get('account_number'))}")
        if issuer.get("branch_code"):
            payment_lines.append(f"<b>Branch Code:</b> {safe(issuer.get('branch_code'))}")
        if issuer.get("swift_code"):
            payment_lines.append(f"<b>SWIFT:</b> {safe(issuer.get('swift_code'))}")
        if issuer.get("payment_instructions"):
            payment_lines.append(safe(issuer.get("payment_instructions")))
        if payment_lines:
            elements.append(Paragraph("<b>Payment Details</b><br/>" + "<br/>".join(payment_lines), meta_value_style))
            elements.append(Spacer(1, 14))

        if invoice.invoice_notes:
            elements.append(Paragraph(f"<b>Invoice Note:</b><br/>{safe(invoice.invoice_notes)}", meta_value_style))
            elements.append(Spacer(1, 14))

        if issuer.get("footer_note"):
            elements.append(Paragraph(safe(issuer.get("footer_note")), subtitle_style))
            elements.append(Spacer(1, 16))

        # Bottom Privacy & Compliance Statement
        elements.append(HRFlowable(width="100%", thickness=0.5, color=colors.HexColor("#e2e8f0"), spaceAfter=12))
        elements.append(Paragraph(
            "Confidential Corporate Billing Record — Aggregate Service Statement.<br/>"
            "In strict compliance with psychological data protection standards and client confidentiality protocols, "
            "individual client names, employee numbers, appointment times, and clinical case details are strictly excluded from all billing statements.",
            privacy_note_style
        ))

        doc.build(elements)
        pdf_bytes = buffer.getvalue()
        buffer.close()
        return pdf_bytes
