import re
import logging
from typing import Optional, Dict, Any, List, Tuple
from motor.motor_asyncio import AsyncIOMotorDatabase
from models import (
    CRMClient, CRMClientCreate, CRMClientUpdate,
    ClientRelationship,
    CRMNote, CRMNoteCreate, CRMNoteUpdate,
    VALID_GUARDIAN_CONSENT_STATUSES, VALID_CLIENT_RECORD_ROLES, now_iso
)
from services.audit_service import AuditService


class ClientValidationError(ValueError):
    """Raised when client registration or update violates guardian/contact rules."""


class AmbiguousMinorMatchError(ValueError):
    """Raised when a minor registration ambiguously matches existing dependent records."""


def normalize_email(email: Optional[str]) -> str:
    if not email:
        return ""
    return str(email).strip().lower()

def normalize_phone(phone: Optional[str]) -> str:
    if not phone:
        return ""
    # Strip whitespace, spaces, parentheses, dashes
    cleaned = re.sub(r'[\s\(\)\-\.]+', '', str(phone).strip())
    return cleaned

def normalize_name(value: Optional[str]) -> str:
    if not value:
        return ""
    return re.sub(r'\s+', ' ', str(value).strip().lower())

def normalize_dob(value: Optional[str]) -> str:
    if not value:
        return ""
    return str(value).strip()

class CRMService:
    @staticmethod
    async def _validate_guardian(
        db: AsyncIOMotorDatabase,
        guardian_id: Optional[str],
        exclude_client_id: Optional[str] = None,
    ) -> CRMClient:
        cleaned_id = str(guardian_id or "").strip()
        if not cleaned_id:
            raise ClientValidationError("A minor client must have a valid primary_guardian_id.")
        if exclude_client_id and cleaned_id == exclude_client_id:
            raise ClientValidationError("A client cannot be assigned as their own primary guardian.")

        guardian_doc = await db.crm_clients.find_one({"id": cleaned_id}, {"_id": 0})
        if not guardian_doc:
            raise ClientValidationError(f"Primary guardian client '{cleaned_id}' was not found.")
        if guardian_doc.get("is_minor"):
            raise ClientValidationError("A minor client cannot be assigned as a primary guardian.")
        if guardian_doc.get("status") == "archived":
            raise ClientValidationError("An archived client cannot be assigned as a primary guardian.")
        return CRMClient(**guardian_doc)

    @staticmethod
    async def _validate_billing_client(
        db: AsyncIOMotorDatabase,
        billing_client_id: Optional[str],
    ) -> Optional[CRMClient]:
        cleaned_id = str(billing_client_id or "").strip()
        if not cleaned_id:
            return None
        doc = await db.crm_clients.find_one({"id": cleaned_id}, {"_id": 0})
        if not doc:
            raise ClientValidationError(f"Billing client '{cleaned_id}' was not found.")
        if doc.get("is_minor"):
            raise ClientValidationError("A minor client cannot be assigned as the billing client.")
        return CRMClient(**doc)

    @staticmethod
    async def get_next_client_number(db: AsyncIOMotorDatabase) -> str:
        """
        Generate atomic sequence number in format FCA-000001
        """
        try:
            counter = await db.system_counters.find_one_and_update(
                {"_id": "client_number_seq"},
                {"$inc": {"seq": 1}},
                upsert=True,
                return_document=True
            )
            seq = counter.get("seq", 1) if counter else 1
            return f"FCA-{seq:06d}"
        except Exception:
            # Fallback based on total count
            count = await db.crm_clients.count_documents({})
            return f"FCA-{count + 1:06d}"

    @staticmethod
    async def find_or_create_client(
        db: AsyncIOMotorDatabase,
        client_data: Dict[str, Any],
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Tuple[CRMClient, bool]:
        """
        Find existing client or create a new one.

        Adult matching hierarchy (preserved):
        1. Explicit client_id
        2. Exact normalized email (non-minor records only)
        3. Exact normalized phone (non-minor records only)
        4. Otherwise create new adult client

        Minor matching hierarchy:
        1. Explicit client_id
        2. Validated primary_guardian_id + normalized name + date_of_birth
           (never matches by email/phone; ambiguous matches raise AmbiguousMinorMatchError)
        3. Otherwise create new independent minor client without substituting guardian contact details

        Returns (CRMClient, is_new: bool)
        """
        client_id = client_data.get("id") or client_data.get("client_id")
        is_minor = bool(client_data.get("is_minor", False))
        email = normalize_email(client_data.get("email"))
        phone = normalize_phone(client_data.get("phone"))

        # 1. Match by explicit ID (adults and minors)
        if client_id:
            doc = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
            if doc:
                return CRMClient(**doc), False

        # Resolve name fields up front (used for minor dedup and new client creation)
        first_name = (client_data.get("first_name") or "").strip()
        last_name = (client_data.get("last_name") or "").strip()
        if not first_name and client_data.get("full_name"):
            parts = client_data["full_name"].strip().split(" ", 1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else ""

        dob = normalize_dob(client_data.get("date_of_birth") or client_data.get("dob")) or None

        if is_minor:
            guardian = await CRMService._validate_guardian(db, client_data.get("primary_guardian_id"))

            raw_billing_id = str(client_data.get("billing_client_id") or "").strip() or None
            if raw_billing_id and raw_billing_id != guardian.id:
                await CRMService._validate_billing_client(db, raw_billing_id)
                billing_client_id = raw_billing_id
            else:
                billing_client_id = guardian.id

            # Deduplicate strictly within this guardian's minors by normalized name + DOB.
            # Never match a minor against any parent/adult record via email or phone.
            norm_first = normalize_name(first_name)
            norm_last = normalize_name(last_name)
            existing_minors = await db.crm_clients.find(
                {"primary_guardian_id": guardian.id, "is_minor": True},
                {"_id": 0},
            ).to_list(200)

            same_name = [
                m for m in existing_minors
                if normalize_name(m.get("first_name")) == norm_first
                and normalize_name(m.get("last_name")) == norm_last
            ]

            if same_name:
                if dob:
                    exact_dob_matches = [
                        m for m in same_name
                        if normalize_dob(m.get("date_of_birth")) == dob
                    ]
                    if len(exact_dob_matches) == 1:
                        return CRMClient(**exact_dob_matches[0]), False
                    if len(exact_dob_matches) > 1:
                        raise AmbiguousMinorMatchError(
                            "Multiple existing minor records match this guardian, name, and date of birth. "
                            "Manual review is required."
                        )
                    missing_dob_siblings = [
                        m for m in same_name
                        if not normalize_dob(m.get("date_of_birth"))
                    ]
                    if missing_dob_siblings:
                        raise AmbiguousMinorMatchError(
                            "An existing minor with the same name under this guardian has no date of birth recorded. "
                            "Manual review is required before creating or merging."
                        )
                else:
                    raise AmbiguousMinorMatchError(
                        "An existing minor with the same name is already registered under this guardian. "
                        "Provide date_of_birth or review existing dependent records."
                    )

            consent_status = (str(client_data.get("guardian_consent_status") or "").strip().lower() or "pending")
            if consent_status not in VALID_GUARDIAN_CONSENT_STATUSES:
                raise ClientValidationError(
                    f"Invalid guardian_consent_status '{consent_status}'. "
                    f"Must be one of {sorted(VALID_GUARDIAN_CONSENT_STATUSES)}."
                )
            consent_recorded_at = client_data.get("guardian_consent_recorded_at")
            if not consent_recorded_at and consent_status in {"granted", "verified", "revoked"}:
                consent_recorded_at = now_iso()
            consent_recorded_by = client_data.get("guardian_consent_recorded_by") or (
                actor_id if consent_recorded_at else None
            )

            guardian_relationship = (str(client_data.get("guardian_relationship") or "").strip() or None)
            client_number = await CRMService.get_next_client_number(db)
            new_client = CRMClient(
                client_number=client_number,
                first_name=first_name or "Client",
                last_name=last_name or "",
                email=email or None,
                phone=phone or None,
                date_of_birth=dob,
                gender=client_data.get("gender"),
                location=client_data.get("location"),
                preferred_contact_method=client_data.get("preferred_contact_method") or "Phone call",
                emergency_contact_name=client_data.get("emergency_contact_name"),
                emergency_contact_relationship=client_data.get("emergency_contact_relationship"),
                emergency_contact_phone=client_data.get("emergency_contact_phone"),
                organisation_id=client_data.get("organisation_id"),
                organisation_name=client_data.get("organisation_name"),
                organisation_contact_id=client_data.get("organisation_contact_id"),
                is_minor=True,
                record_role="patient",
                primary_guardian_id=guardian.id,
                guardian_relationship=guardian_relationship,
                billing_client_id=billing_client_id,
                guardian_consent_status=consent_status,
                guardian_consent_recorded_at=consent_recorded_at,
                guardian_consent_recorded_by=consent_recorded_by,
                guardian_consent_signature=client_data.get("guardian_consent_signature"),
                status="active",
                tags=client_data.get("tags", []),
                created_at=now_iso(),
                updated_at=now_iso(),
            )

            await db.crm_clients.insert_one(new_client.model_dump())

            # Persist explicit relationship record in client_relationships
            rel = ClientRelationship(
                guardian_client_id=guardian.id,
                dependent_client_id=new_client.id,
                relationship_type=guardian_relationship or "parent",
                is_primary=True,
                is_billing_responsible=(billing_client_id == guardian.id),
                can_book=True,
                can_receive_notifications=True,
                status="active",
            )
            await db.client_relationships.update_one(
                {"guardian_client_id": guardian.id, "dependent_client_id": new_client.id},
                {"$set": rel.model_dump()},
                upsert=True,
            )

            # Upgrade guardian's record_role if currently a plain patient
            if guardian.record_role == "patient":
                await db.crm_clients.update_one(
                    {"id": guardian.id},
                    {"$set": {"record_role": "patient_and_guardian", "updated_at": now_iso()}},
                )

            await AuditService.log_activity(
                db,
                action="client_created",
                actor_user_id=actor_id,
                actor_name=actor_name,
                client_id=new_client.id,
                metadata={
                    "client_number": new_client.client_number,
                    "is_minor": True,
                    "primary_guardian_id": guardian.id,
                },
            )
            return new_client, True

        # ==================== Adult Flow (Preserved Behaviour) ====================
        # 2. Match by exact normalized Email (non-minor records only)
        if email:
            doc = await db.crm_clients.find_one(
                {"email": email, "is_minor": {"$ne": True}}, {"_id": 0}
            )
            if doc:
                update_fields = {}
                from services.phone_validation import international_phone
                try:
                    international_phone(doc.get("phone"))
                    current_phone_valid = True
                except ValueError:
                    current_phone_valid = False
                if phone and not current_phone_valid:
                    update_fields["phone"] = phone
                if update_fields:
                    update_fields["updated_at"] = now_iso()
                    await db.crm_clients.update_one({"id": doc["id"]}, {"$set": update_fields})
                    doc.update(update_fields)
                return CRMClient(**doc), False

        # 3. Match by exact normalized Phone (non-minor records only)
        if phone:
            doc = await db.crm_clients.find_one(
                {"phone": phone, "is_minor": {"$ne": True}}, {"_id": 0}
            )
            if doc:
                update_fields = {}
                if email and not doc.get("email"):
                    update_fields["email"] = email
                if update_fields:
                    update_fields["updated_at"] = now_iso()
                    await db.crm_clients.update_one({"id": doc["id"]}, {"$set": update_fields})
                    doc.update(update_fields)
                return CRMClient(**doc), False

        # Validate optional billing_client_id for adult if provided
        raw_billing_id = str(client_data.get("billing_client_id") or "").strip() or None
        if raw_billing_id:
            await CRMService._validate_billing_client(db, raw_billing_id)

        # 4. Create new adult client
        requested_role = str(client_data.get("record_role") or "patient").strip().lower()
        if requested_role not in VALID_CLIENT_RECORD_ROLES:
            requested_role = "patient"
        client_number = await CRMService.get_next_client_number(db)
        new_client = CRMClient(
            client_number=client_number,
            first_name=first_name or "Client",
            last_name=last_name or "",
            email=email,
            phone=phone,
            date_of_birth=dob,
            gender=client_data.get("gender"),
            location=client_data.get("location"),
            preferred_contact_method=client_data.get("preferred_contact_method") or "Phone call",
            emergency_contact_name=client_data.get("emergency_contact_name"),
            emergency_contact_relationship=client_data.get("emergency_contact_relationship"),
            emergency_contact_phone=client_data.get("emergency_contact_phone"),
            organisation_id=client_data.get("organisation_id"),
            organisation_name=client_data.get("organisation_name"),
            organisation_contact_id=client_data.get("organisation_contact_id"),
            record_role=requested_role,
            is_minor=False,
            primary_guardian_id=None,
            guardian_relationship=None,
            billing_client_id=raw_billing_id,
            status="active",
            tags=client_data.get("tags", []),
            created_at=now_iso(),
            updated_at=now_iso()
        )

        await db.crm_clients.insert_one(new_client.model_dump())
        await AuditService.log_activity(
            db,
            action="client_created",
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=new_client.id,
            metadata={"client_number": new_client.client_number, "email": new_client.email}
        )
        return new_client, True

    @staticmethod
    async def get_client_by_id(db: AsyncIOMotorDatabase, client_id: str) -> Optional[CRMClient]:
        doc = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
        return CRMClient(**doc) if doc else None

    @staticmethod
    async def update_client(
        db: AsyncIOMotorDatabase,
        client_id: str,
        update_data: CRMClientUpdate,
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None
    ) -> Optional[CRMClient]:
        existing_doc = await db.crm_clients.find_one({"id": client_id}, {"_id": 0})
        if not existing_doc:
            return None

        data = {k: v for k, v in update_data.model_dump(exclude_unset=True).items() if v is not None}
        if "email" in data:
            data["email"] = normalize_email(data["email"])
        if "phone" in data:
            data["phone"] = normalize_phone(data["phone"])

        resulting_is_minor = data.get("is_minor", existing_doc.get("is_minor", False))
        resulting_guardian_id = data.get("primary_guardian_id", existing_doc.get("primary_guardian_id"))

        if resulting_is_minor:
            await CRMService._validate_guardian(db, resulting_guardian_id, exclude_client_id=client_id)
        elif "primary_guardian_id" in data and data["primary_guardian_id"]:
            await CRMService._validate_guardian(db, data["primary_guardian_id"], exclude_client_id=client_id)

        if "billing_client_id" in data and data["billing_client_id"]:
            await CRMService._validate_billing_client(db, data["billing_client_id"])

        if "guardian_consent_status" in data:
            consent_status = str(data["guardian_consent_status"]).strip().lower()
            if consent_status not in VALID_GUARDIAN_CONSENT_STATUSES:
                raise ClientValidationError(
                    f"Invalid guardian_consent_status '{consent_status}'. "
                    f"Must be one of {sorted(VALID_GUARDIAN_CONSENT_STATUSES)}."
                )
            data["guardian_consent_status"] = consent_status
            if consent_status in {"granted", "verified", "revoked"} and not data.get("guardian_consent_recorded_at"):
                data["guardian_consent_recorded_at"] = now_iso()
                if actor_id and not data.get("guardian_consent_recorded_by"):
                    data["guardian_consent_recorded_by"] = actor_id

        data["updated_at"] = now_iso()
        res = await db.crm_clients.update_one({"id": client_id}, {"$set": data})
        if res.matched_count == 0:
            return None

        updated_client = await CRMService.get_client_by_id(db, client_id)
        if updated_client:
            await AuditService.log_activity(
                db,
                action="client_updated",
                actor_user_id=actor_id,
                actor_name=actor_name,
                client_id=client_id,
                metadata={"updated_fields": list(data.keys())}
            )
        return updated_client

    @staticmethod
    async def search_clients(
        db: AsyncIOMotorDatabase,
        query: str = "",
        status: Optional[str] = None,
        organisation_id: Optional[str] = None,
        skip: int = 0,
        limit: int = 50,
        client_ids_filter: Optional[List[str]] = None
    ) -> Tuple[List[CRMClient], int]:
        filter_dict: Dict[str, Any] = {}
        if client_ids_filter is not None:
            filter_dict["id"] = {"$in": client_ids_filter}
        if status:
            filter_dict["status"] = status
        if organisation_id:
            filter_dict["organisation_id"] = organisation_id

        if query:
            clean_q = query.strip()
            regex = {"$regex": clean_q, "$options": "i"}
            filter_dict["$or"] = [
                {"first_name": regex},
                {"last_name": regex},
                {"email": regex},
                {"phone": regex},
                {"client_number": regex},
                {"organisation_name": regex}
            ]

        total = await db.crm_clients.count_documents(filter_dict)
        cursor = db.crm_clients.find(filter_dict, {"_id": 0}).sort("created_at", -1).skip(skip).limit(limit)
        docs = await cursor.to_list(limit)
        clients = [CRMClient(**d) for d in docs]
        return clients, total

    # ==================== CRM Administrative Notes ====================
    @staticmethod
    async def create_note(
        db: AsyncIOMotorDatabase,
        client_id: str,
        note_data: CRMNoteCreate,
        author_id: str,
        author_name: str
    ) -> CRMNote:
        note = CRMNote(
            client_id=client_id,
            author_user_id=author_id,
            author_name=author_name,
            content=note_data.content,
            is_pinned=note_data.is_pinned,
            created_at=now_iso(),
            updated_at=now_iso()
        )
        await db.crm_notes.insert_one(note.model_dump())
        await AuditService.log_activity(
            db,
            action="note_created",
            actor_user_id=author_id,
            actor_name=author_name,
            client_id=client_id,
            metadata={"note_id": note.id, "is_pinned": note.is_pinned}
        )
        return note

    @staticmethod
    async def update_note(
        db: AsyncIOMotorDatabase,
        note_id: str,
        update_data: CRMNoteUpdate,
        actor_id: str,
        actor_name: str
    ) -> Optional[CRMNote]:
        data = {k: v for k, v in update_data.model_dump(exclude_unset=True).items() if v is not None}
        data["updated_at"] = now_iso()
        
        note_doc = await db.crm_notes.find_one({"id": note_id}, {"_id": 0})
        if not note_doc:
            return None

        await db.crm_notes.update_one({"id": note_id}, {"$set": data})
        updated = await db.crm_notes.find_one({"id": note_id}, {"_id": 0})
        await AuditService.log_activity(
            db,
            action="note_updated",
            actor_user_id=actor_id,
            actor_name=actor_name,
            client_id=note_doc.get("client_id"),
            metadata={"note_id": note_id, "updated_fields": list(data.keys())}
        )
        return CRMNote(**updated) if updated else None

    @staticmethod
    async def delete_note(
        db: AsyncIOMotorDatabase,
        note_id: str,
        actor_id: str,
        actor_name: str
    ) -> bool:
        note_doc = await db.crm_notes.find_one({"id": note_id}, {"_id": 0})
        if not note_doc:
            return False

        res = await db.crm_notes.delete_one({"id": note_id})
        if res.deleted_count > 0:
            await AuditService.log_activity(
                db,
                action="note_deleted",
                actor_user_id=actor_id,
                actor_name=actor_name,
                client_id=note_doc.get("client_id"),
                metadata={"note_id": note_id}
            )
            return True
        return False

    @staticmethod
    async def list_notes(db: AsyncIOMotorDatabase, client_id: str) -> List[CRMNote]:
        cursor = db.crm_notes.find({"client_id": client_id}, {"_id": 0}).sort([("is_pinned", -1), ("created_at", -1)])
        docs = await cursor.to_list(500)
        return [CRMNote(**d) for d in docs]

    # ==================== Shared Guardian & Dependent Services ====================
    @staticmethod
    async def register_guardian_only(
        db: AsyncIOMotorDatabase,
        guardian_data: Dict[str, Any],
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None,
    ) -> Tuple[CRMClient, bool]:
        """Register or reuse an adult guardian without creating a clinical patient intake."""
        payload = dict(guardian_data)
        payload["is_minor"] = False
        payload["record_role"] = "guardian_only"

        email = normalize_email(payload.get("email"))
        phone = normalize_phone(payload.get("phone"))
        if not email and not phone:
            raise ClientValidationError("Guardian registration requires a valid email or phone number.")

        guardian, is_new = await CRMService.find_or_create_client(
            db, payload, actor_id=actor_id, actor_name=actor_name
        )
        if not is_new and guardian.record_role == "patient":
            await db.crm_clients.update_one(
                {"id": guardian.id},
                {"$set": {"record_role": "patient_and_guardian", "updated_at": now_iso()}},
            )
            guardian.record_role = "patient_and_guardian"
        return guardian, is_new

    @staticmethod
    async def register_minor_dependent(
        db: AsyncIOMotorDatabase,
        guardian_id: str,
        minor_data: Dict[str, Any],
        actor_id: Optional[str] = None,
        actor_name: Optional[str] = None,
    ) -> Tuple[CRMClient, bool]:
        """Single authoritative minor/dependent registration used by Website, WhatsApp, and Admin."""
        payload = dict(minor_data)
        payload["is_minor"] = True
        payload["primary_guardian_id"] = guardian_id
        payload["record_role"] = "patient"
        return await CRMService.find_or_create_client(
            db, payload, actor_id=actor_id, actor_name=actor_name
        )

    @staticmethod
    async def list_dependents_for_guardian(
        db: AsyncIOMotorDatabase,
        guardian_id: str,
    ) -> List[CRMClient]:
        """Return active minor dependents linked to the given guardian."""
        if not guardian_id:
            return []
        rel_docs = await db.client_relationships.find(
            {"guardian_client_id": guardian_id, "status": "active"},
            {"_id": 0, "dependent_client_id": 1},
        ).to_list(200)
        rel_ids = {r["dependent_client_id"] for r in rel_docs if r.get("dependent_client_id")}

        query: Dict[str, Any] = {
            "is_minor": True,
            "status": {"$ne": "archived"},
            "$or": [{"primary_guardian_id": guardian_id}],
        }
        if rel_ids:
            query["$or"].append({"id": {"$in": list(rel_ids)}})

        docs = await db.crm_clients.find(query, {"_id": 0}).sort("created_at", 1).to_list(200)
        return [CRMClient(**d) for d in docs]

    @staticmethod
    async def get_primary_guardian_for_client(
        db: AsyncIOMotorDatabase,
        client: Any,
    ) -> Optional[CRMClient]:
        """Resolve the primary guardian CRMClient for a minor client, if any."""
        is_minor = client.get("is_minor") if isinstance(client, dict) else getattr(client, "is_minor", False)
        guardian_id = (
            client.get("primary_guardian_id")
            if isinstance(client, dict)
            else getattr(client, "primary_guardian_id", None)
        )
        if not is_minor or not guardian_id:
            return None
        return await CRMService.get_client_by_id(db, str(guardian_id))

    @staticmethod
    async def resolve_guardian_by_phone(
        db: AsyncIOMotorDatabase,
        phone: str,
    ) -> Tuple[Optional[CRMClient], int]:
        """Resolve an adult guardian CRMClient by normalized phone digits.

        Returns (guardian, match_count). When match_count > 1 (e.g., shared family
        number), returns (None, match_count) so callers fail safely rather than guessing.
        """
        digits = re.sub(r"\D", "", str(phone or ""))
        if not digits:
            return None, 0
        candidates = await db.crm_clients.find(
            {"phone": {"$nin": [None, ""]}, "is_minor": {"$ne": True}, "status": {"$ne": "archived"}},
            {"_id": 0},
        ).to_list(2000)
        matched = []
        for doc in candidates:
            doc_digits = re.sub(r"\D", "", str(doc.get("phone") or ""))
            if not doc_digits:
                continue
            if doc_digits == digits or (len(digits) >= 8 and doc_digits.endswith(digits[-8:])):
                matched.append(doc)
        if len(matched) == 1:
            return CRMClient(**matched[0]), 1
        return None, len(matched)
