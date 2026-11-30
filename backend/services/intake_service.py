import logging
from typing import Dict, Any, List, Optional
from motor.motor_asyncio import AsyncIOMotorDatabase
from models import CRMIntakeSubmission, CRMClient, now_iso
from services.crm_service import CRMService
from services.audit_service import AuditService
from services.meta_whatsapp_template_service import MetaWhatsAppTemplateService
from services.corporate_entitlement_service import CorporateEntitlementService
from services.notification_service import NotificationService

class IntakeService:
    @staticmethod
    async def process_intake_submission(
        db: AsyncIOMotorDatabase,
        payload: Dict[str, Any],
        source: str = "website_intake"
    ) -> Dict[str, Any]:
        """
        Process an incoming intake submission:
        1. Extract client identity details
        2. Find or create CRM client
        3. Save intake record in crm_intake_submissions linked to client_id
        4. Log immutable audit entry
        """
        from services.phone_validation import international_phone
        from services.notification_outbox import NotificationOutbox
        payload = dict(payload)
        is_minor_intake = bool(payload.get("is_minor_intake", False))
        if is_minor_intake:
            if payload.get("guardian_phone"):
                payload["guardian_phone"] = international_phone(payload.get("guardian_phone"))
            if payload.get("phone"):
                payload["phone"] = international_phone(payload.get("phone"))
        else:
            payload["phone"] = international_phone(payload.get("phone"))
        # Safety / Triage assessment
        safety = payload.get("safety_screen", {})
        if isinstance(safety, dict):
            is_high_risk = (
                safety.get("self_harm") == "Yes" or
                safety.get("harm_others") == "Yes" or
                safety.get("unsafe_environment") == "Yes" or
                safety.get("abuse_experienced") == "Yes"
            )
            safeguarding_restricted = (
                is_minor_intake and (
                    safety.get("unsafe_environment") == "Yes" or
                    safety.get("abuse_experienced") == "Yes"
                )
            )
        else:
            is_high_risk = (
                payload.get("self_harm") == "Yes" or
                payload.get("harm_others") == "Yes" or
                payload.get("unsafe") == "Yes" or
                payload.get("abuse") == "Yes"
            )
            safeguarding_restricted = (
                is_minor_intake and (
                    payload.get("unsafe") == "Yes" or
                    payload.get("abuse") == "Yes"
                )
            )

        triage_level = "HIGH_PRIORITY_ESCALATION" if is_high_risk else "ROUTINE_COUNSELLING"

        # Resolve corporate/EAP source on the server. The public URL only supplies a
        # code; organisation identity is always looked up from the database so a
        # caller cannot forge an organisation name/id.
        requested_org_code = str(payload.get("organisation_code") or "").strip().upper()
        organisation = None
        if requested_org_code:
            organisation = await db.organisations.find_one(
                {"code": {"$regex": f"^{__import__('re').escape(requested_org_code)}$", "$options": "i"}, "status": "active"},
                {"_id": 0}
            )
            if not organisation:
                raise ValueError("Invalid or inactive corporate intake link")

        source_type = "corporate" if organisation else "private"

        organisation_contact = None
        guardian_client = None
        pending_child_intake_token: Optional[str] = None

        if is_minor_intake:
            guardian_email = payload.get("guardian_email")
            guardian_phone = payload.get("guardian_phone")
            guardian_full_name = payload.get("guardian_full_name")
            if not guardian_full_name or not guardian_email or not guardian_phone:
                raise ValueError("Guardian full name, email, and phone are required for a child/dependant intake.")

            if organisation:
                eligible, reason, organisation_contact = await CorporateEntitlementService.validate_dependant_eligibility(
                    db,
                    organisation=organisation,
                    guardian_email=guardian_email,
                    child_dob=payload.get("dob") or payload.get("date_of_birth"),
                )
                if not eligible:
                    raise ValueError(reason or "Dependant is not eligible for corporate-sponsored counselling.")

            # Register or reuse guardian WITHOUT creating a therapy patient intake for the guardian
            guardian_client, _ = await CRMService.register_guardian_only(
                db,
                {
                    "full_name": guardian_full_name,
                    "email": guardian_email,
                    "phone": guardian_phone,
                    "organisation_id": organisation.get("id") if organisation else None,
                    "organisation_name": organisation.get("name") if organisation else None,
                    "organisation_contact_id": organisation_contact.get("id") if organisation_contact else None,
                },
                actor_id="website_intake",
                actor_name="Website Intake",
            )

            # Register or resolve independent child patient profile.
            # Security rule: linking to an existing child record (dependent_client_id or
            # child_intake_token) ALWAYS requires a valid, unexpired, single-use token
            # bound to both this guardian and the child. A child ID alone is never accepted.
            from services.child_intake_token_service import ChildIntakeTokenService

            dependent_client_id = str(payload.get("dependent_client_id") or "").strip() or None
            child_intake_token = str(payload.get("child_intake_token") or "").strip() or None
            if dependent_client_id or child_intake_token:
                # Validate without consuming yet so downstream validation/DB failures
                # never burn a guardian's single-use token.
                token_doc = await ChildIntakeTokenService.verify(
                    db,
                    raw_token=child_intake_token,
                    guardian_client_id=guardian_client.id,
                    expected_dependent_client_id=dependent_client_id,
                    expected_organisation_id=organisation.get("id") if organisation else None,
                )
                resolved_child_id = token_doc["dependent_client_id"]
                existing_child = await CRMService.get_client_by_id(db, resolved_child_id)
                if not existing_child or not existing_child.is_minor or existing_child.primary_guardian_id != guardian_client.id:
                    raise ValueError("Selected child record does not match this guardian.")
                crm_client, is_new = existing_child, False
                pending_child_intake_token = child_intake_token
            else:
                minor_data = {
                    "full_name": payload.get("full_name") or payload.get("name"),
                    "first_name": payload.get("first_name"),
                    "last_name": payload.get("last_name"),
                    "email": payload.get("email"),
                    "phone": payload.get("phone"),
                    "dob": payload.get("dob") or payload.get("date_of_birth"),
                    "gender": payload.get("gender"),
                    "location": payload.get("location"),
                    "preferred_contact_method": payload.get("preferred_contact_method") or payload.get("contact_method") or "WhatsApp",
                    "emergency_contact_name": payload.get("emergency_contact_name") or payload.get("emergency_name"),
                    "emergency_contact_relationship": payload.get("emergency_contact_relationship") or payload.get("emergency_relationship"),
                    "emergency_contact_phone": payload.get("emergency_contact_phone") or payload.get("emergency_phone"),
                    "guardian_relationship": payload.get("guardian_relationship") or "parent",
                    "guardian_consent_status": "granted" if payload.get("consent_acknowledged") else "pending",
                    "guardian_consent_signature": payload.get("typed_signature"),
                    "organisation_id": organisation.get("id") if organisation else None,
                    "organisation_name": organisation.get("name") if organisation else None,
                    "organisation_contact_id": organisation_contact.get("id") if organisation_contact else None,
                    "tags": [f"corporate:{organisation.get('code')}", "minor"] if organisation else ["private", "minor"],
                }
                crm_client, is_new = await CRMService.register_minor_dependent(
                    db,
                    guardian_id=guardian_client.id,
                    minor_data=minor_data,
                    actor_id="website_intake",
                    actor_name="Website Intake",
                )
        else:
            if organisation:
                email_normalized = CorporateEntitlementService.normalize_email(payload.get("email"))
                if not email_normalized:
                    raise ValueError(
                        "A registered work email is required for organisation/EAP intake."
                    )

                organisation_contact = await db.organisation_contacts.find_one(
                    {
                        "organisation_id": organisation.get("id"),
                        "email_normalized": email_normalized,
                        "active": True,
                    },
                    {"_id": 0},
                )
                if not organisation_contact:
                    raise ValueError(
                        "The email address entered does not match the active employee roster for this organisation. "
                        "Please use your registered work email or contact your organisation administrator."
                    )

            # Client profile fields extraction
            client_data = {
                "full_name": payload.get("full_name") or payload.get("name"),
                "first_name": payload.get("first_name"),
                "last_name": payload.get("last_name"),
                "email": payload.get("email"),
                "phone": payload.get("phone"),
                "dob": payload.get("dob") or payload.get("date_of_birth"),
                "gender": payload.get("gender"),
                "location": payload.get("location"),
                "preferred_contact_method": payload.get("preferred_contact_method") or payload.get("contact_method") or "Phone call",
                "emergency_contact_name": payload.get("emergency_contact_name") or payload.get("emergency_name"),
                "emergency_contact_relationship": payload.get("emergency_contact_relationship") or payload.get("emergency_relationship"),
                "emergency_contact_phone": payload.get("emergency_contact_phone") or payload.get("emergency_phone"),
                "organisation_id": organisation.get("id") if organisation else None,
                "organisation_name": organisation.get("name") if organisation else None,
                "organisation_contact_id": organisation_contact.get("id") if organisation_contact else None,
                "tags": [f"corporate:{organisation.get('code')}"] if organisation else ["private"]
            }

            # Find or create CRM client
            crm_client, is_new = await CRMService.find_or_create_client(db, client_data)
            # If a guardian_only adult later submits their own adult clinical intake, upgrade to patient_and_guardian
            if crm_client.record_role == "guardian_only":
                await db.crm_clients.update_one(
                    {"id": crm_client.id},
                    {"$set": {"record_role": "patient_and_guardian", "updated_at": now_iso()}},
                )
                crm_client.record_role = "patient_and_guardian"

        # Existing private clients may later arrive through a corporate/EAP link.
        # Attach an organisation only when no organisation is already assigned.
        # Never silently move a client between two corporate accounts.
        if organisation and not crm_client.organisation_id:
            await db.crm_clients.update_one(
                {"id": crm_client.id, "$or": [{"organisation_id": None}, {"organisation_id": {"$exists": False}}]},
                {"$set": {
                    "organisation_id": organisation.get("id"),
                    "organisation_name": organisation.get("name"),
                    "organisation_contact_id": organisation_contact.get("id") if organisation_contact else None,
                    "updated_at": now_iso()
                }, "$addToSet": {"tags": f"corporate:{organisation.get('code')}"}}
            )
            refreshed = await db.crm_clients.find_one({"id": crm_client.id}, {"_id": 0})
            if refreshed:
                crm_client = CRMClient(**refreshed)
        elif organisation and crm_client.organisation_id != organisation.get("id"):
            raise ValueError("This client is already linked to a different corporate account")

        if organisation and organisation_contact and getattr(crm_client, "organisation_contact_id", None) != organisation_contact.get("id"):
            await db.crm_clients.update_one(
                {"id": crm_client.id, "organisation_id": organisation.get("id")},
                {"$set": {
                    "organisation_contact_id": organisation_contact.get("id"),
                    "updated_at": now_iso(),
                }}
            )
            refreshed = await db.crm_clients.find_one({"id": crm_client.id}, {"_id": 0})
            if refreshed:
                crm_client = CRMClient(**refreshed)

        # Store intake submission record
        intake_record = CRMIntakeSubmission(
            client_id=crm_client.id,
            client_number=crm_client.client_number,
            submission_data=payload,
            triage_level=triage_level,
            is_high_risk=is_high_risk,
            source=source,
            source_type=source_type,
            organisation_id=organisation.get("id") if organisation else None,
            organisation_name=organisation.get("name") if organisation else None,
            organisation_code=organisation.get("code") if organisation else None,
            submitted_by_client_id=guardian_client.id if guardian_client else None,
            submitted_as_role="guardian" if guardian_client else "self",
            guardian_consent_signature=payload.get("typed_signature") if guardian_client else None,
            safeguarding_restricted=safeguarding_restricted,
            version="1.1",
            submitted_at=now_iso(),
            created_at=now_iso()
        )

        if pending_child_intake_token:
            from services.child_intake_token_service import ChildIntakeTokenService
            await ChildIntakeTokenService.consume(db, pending_child_intake_token)
            try:
                await db.crm_intake_submissions.insert_one(intake_record.model_dump())
            except Exception:
                await ChildIntakeTokenService.release(db, pending_child_intake_token)
                raise
        else:
            await db.crm_intake_submissions.insert_one(intake_record.model_dump())

        await NotificationOutbox.admin_alert(
            db, "admin_intake_received", intake_record.id, crm_client.id,
            url=f"/admin/crm/clients/{crm_client.id}",
        )

        # Notify FCA that a secure intake is waiting in the portal. The email
        # intentionally contains no client identity or clinical intake content.
        try:
            intake_alert = await NotificationService.send_secure_intake_alert({
                "intake_id": intake_record.id,
                "created_at": intake_record.created_at,
                "source_type": source_type,
            })
            await db.crm_intake_submissions.update_one(
                {"id": intake_record.id},
                {"$set": {
                    "notification_status": intake_alert.get("notification_status"),
                    "notification_reference": intake_alert.get("notification_reference"),
                    "notification_updated_at": now_iso(),
                }}
            )
            if intake_alert.get("notification_status") != "sent":
                await NotificationOutbox.enqueue(db, f"intake-email:{intake_record.id}", "intake_email", {
                    "intake_id": intake_record.id, "created_at": intake_record.created_at, "source_type": source_type,
                })
                logging.warning(
                    "INTAKE_ALERT resend_failed intake_id=%s error=%s",
                    intake_record.id,
                    intake_alert.get("notification_error"),
                )
        except Exception as exc:
            # Intake persistence must never fail because email delivery is unavailable.
            logging.warning(
                "INTAKE_ALERT delivery_exception intake_id=%s error=%s",
                intake_record.id,
                exc.__class__.__name__,
            )

        # Intake acknowledgement is operational only; clinical/triage details are
        # deliberately never placed in WhatsApp template variables.
        ack_target = guardian_client if (is_minor_intake and guardian_client) else crm_client
        try:
            if getattr(ack_target, "phone", None) and MetaWhatsAppTemplateService.configured():
                acknowledgement = await MetaWhatsAppTemplateService.send(
                    db,
                    phone=ack_target.phone,
                    event="intake_received",
                    variables={"client_name": ack_target.first_name or "Client"},
                    client_id=crm_client.id,
                )
                from services.notification_outbox import retryable
                if acknowledgement.status == "failed" and retryable(acknowledgement.error_message):
                    await NotificationOutbox.enqueue(db, f"intake-client:{intake_record.id}", "client_intake", {"client_id": ack_target.id, "notification_id": acknowledgement.id})
        except Exception as exc:
            # Intake persistence must never fail because a notification provider is unavailable.
            __import__("logging").warning(
                "Intake WhatsApp acknowledgement failed: %s", exc.__class__.__name__
            )

        # Audit log
        await AuditService.log_activity(
            db,
            action="intake_received",
            client_id=crm_client.id,
            metadata={
                "intake_id": intake_record.id,
                "client_number": crm_client.client_number,
                "triage_level": triage_level,
                "is_new_client": is_new,
                "is_minor": bool(crm_client.is_minor),
                "submitted_by_client_id": guardian_client.id if guardian_client else None,
                "source": source,
                "source_type": source_type,
                "organisation_id": organisation.get("id") if organisation else None,
                "organisation_code": organisation.get("code") if organisation else None
            }
        )

        return {
            "status": "intake_received",
            "intake_id": intake_record.id,
            "client_id": crm_client.id,
            "client_number": crm_client.client_number,
            "is_minor": bool(crm_client.is_minor),
            "guardian_client_id": guardian_client.id if guardian_client else None,
            "payer_type": "organisation" if organisation else "private_client",
            "is_new_client": is_new,
            "triage_level": triage_level,
            "source_type": source_type,
            "organisation": {
                "id": organisation.get("id"),
                "name": organisation.get("name"),
                "code": organisation.get("code")
            } if organisation else None,
            "escalation_advisory": "If you are in immediate danger or distress, please dial 999 immediately or contact emergency services." if is_high_risk else "Our clinical team will review your submission and contact you to schedule your session.",
            "created_at": intake_record.created_at
        }

    @staticmethod
    async def get_client_intakes(db: AsyncIOMotorDatabase, client_id: str) -> List[CRMIntakeSubmission]:
        cursor = db.crm_intake_submissions.find({"client_id": client_id}, {"_id": 0}).sort("created_at", -1)
        docs = await cursor.to_list(100)
        return [CRMIntakeSubmission(**d) for d in docs]
