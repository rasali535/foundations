from datetime import datetime, timezone
from typing import Optional, List, Dict, Any, Literal
from uuid import uuid4
from pydantic import BaseModel, Field, EmailStr, field_validator, model_validator

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

# ==================== User & Auth Models ====================

class User(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    email: EmailStr
    password_hash: str
    name: Optional[str] = None
    role: str = "staff"  # staff, admin, super_admin, therapist, clinical_admin
    therapist_id: Optional[str] = None  # Linked therapist ID if role is therapist
    active: bool = True
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)
    last_login_at: Optional[str] = None

class Session(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    user_id: str
    role: str
    expires_at: str = Field(default_factory=lambda: (datetime.now(timezone.utc) + __import__('datetime').timedelta(hours=24)).isoformat())
    csrf_token: str = Field(default_factory=lambda: str(uuid4()))

# ==================== CRM Client Models ====================

VALID_GUARDIAN_CONSENT_STATUSES = {"pending", "granted", "verified", "revoked"}
VALID_CLIENT_RECORD_ROLES = {"patient", "guardian_only", "patient_and_guardian"}

def _empty_str_to_none(value: Any) -> Any:
    if isinstance(value, str) and not value.strip():
        return None
    return value


class CRMClient(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    client_number: str  # e.g. "FCA-000001"
    first_name: str
    last_name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    date_of_birth: Optional[str] = None
    gender: Optional[str] = None
    location: Optional[str] = None
    preferred_contact_method: str = "Phone call"
    emergency_contact_name: Optional[str] = None
    emergency_contact_relationship: Optional[str] = None
    emergency_contact_phone: Optional[str] = None
    organisation_id: Optional[str] = None  # Nullable for private clients
    organisation_name: Optional[str] = None
    organisation_contact_id: Optional[str] = None  # Corporate roster member, when applicable
    organisation_linked_at: Optional[str] = None
    organisation_link_source: Optional[str] = None  # intake, admin, historical_migration
    record_role: str = "patient"  # patient, guardian_only, patient_and_guardian
    is_minor: bool = False
    primary_guardian_id: Optional[str] = None
    guardian_relationship: Optional[str] = None
    billing_client_id: Optional[str] = None
    guardian_consent_status: Optional[str] = None  # pending, granted, verified, revoked
    guardian_consent_recorded_at: Optional[str] = None
    guardian_consent_recorded_by: Optional[str] = None
    guardian_consent_signature: Optional[str] = None
    status: str = "active"  # active, inactive, archived, flagged_review
    tags: List[str] = Field(default_factory=list)
    setmore_customer_key: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class CRMClientCreate(BaseModel):
    first_name: str
    last_name: str
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    date_of_birth: Optional[str] = None
    gender: Optional[str] = None
    location: Optional[str] = None
    preferred_contact_method: str = "Phone call"
    emergency_contact_name: Optional[str] = None
    emergency_contact_relationship: Optional[str] = None
    emergency_contact_phone: Optional[str] = None
    organisation_id: Optional[str] = None
    organisation_name: Optional[str] = None
    organisation_contact_id: Optional[str] = None
    record_role: str = "patient"  # patient, guardian_only, patient_and_guardian
    is_minor: bool = False
    primary_guardian_id: Optional[str] = None
    guardian_relationship: Optional[str] = None
    billing_client_id: Optional[str] = None
    guardian_consent_status: Optional[str] = None
    guardian_consent_recorded_at: Optional[str] = None
    guardian_consent_recorded_by: Optional[str] = None
    guardian_consent_signature: Optional[str] = None
    status: str = "active"
    tags: List[str] = Field(default_factory=list)

    @field_validator(
        "email",
        "phone",
        "primary_guardian_id",
        "guardian_relationship",
        "billing_client_id",
        "guardian_consent_status",
        "guardian_consent_recorded_at",
        "guardian_consent_recorded_by",
        "guardian_consent_signature",
        mode="before",
    )
    @classmethod
    def normalize_blank_optional_strings(cls, value: Any) -> Any:
        return _empty_str_to_none(value)

    @model_validator(mode="after")
    def validate_minor_and_contact_requirements(self) -> "CRMClientCreate":
        role = (self.record_role or "patient").strip().lower()
        if role not in VALID_CLIENT_RECORD_ROLES:
            raise ValueError(
                f"Invalid record_role '{self.record_role}'. Must be one of {sorted(VALID_CLIENT_RECORD_ROLES)}."
            )
        self.record_role = role

        if self.guardian_consent_status is not None:
            normalized_consent = self.guardian_consent_status.strip().lower()
            if normalized_consent not in VALID_GUARDIAN_CONSENT_STATUSES:
                raise ValueError(
                    f"Invalid guardian_consent_status '{self.guardian_consent_status}'. "
                    f"Must be one of {sorted(VALID_GUARDIAN_CONSENT_STATUSES)}."
                )
            self.guardian_consent_status = normalized_consent

        if self.is_minor:
            if not self.primary_guardian_id:
                raise ValueError("A minor client must specify a valid primary_guardian_id.")
            self.record_role = "patient"
        else:
            if not self.email:
                raise ValueError("Email address is required for adult client registration.")
            if not self.phone or not self.phone.strip():
                raise ValueError("Phone number is required for adult client registration.")

        return self

class CRMClientUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    date_of_birth: Optional[str] = None
    gender: Optional[str] = None
    location: Optional[str] = None
    preferred_contact_method: Optional[str] = None
    emergency_contact_name: Optional[str] = None
    emergency_contact_relationship: Optional[str] = None
    emergency_contact_phone: Optional[str] = None
    organisation_id: Optional[str] = None
    organisation_name: Optional[str] = None
    organisation_contact_id: Optional[str] = None
    organisation_linked_at: Optional[str] = None
    organisation_link_source: Optional[str] = None
    record_role: Optional[str] = None
    is_minor: Optional[bool] = None
    primary_guardian_id: Optional[str] = None
    guardian_relationship: Optional[str] = None
    billing_client_id: Optional[str] = None
    guardian_consent_status: Optional[str] = None
    guardian_consent_recorded_at: Optional[str] = None
    guardian_consent_recorded_by: Optional[str] = None
    guardian_consent_signature: Optional[str] = None
    status: Optional[str] = None
    tags: Optional[List[str]] = None

    @field_validator(
        "email",
        "phone",
        "primary_guardian_id",
        "guardian_relationship",
        "billing_client_id",
        "guardian_consent_status",
        "guardian_consent_recorded_at",
        "guardian_consent_recorded_by",
        "guardian_consent_signature",
        mode="before",
    )
    @classmethod
    def normalize_blank_optional_strings(cls, value: Any) -> Any:
        return _empty_str_to_none(value)

    @model_validator(mode="after")
    def validate_consent_status(self) -> "CRMClientUpdate":
        if self.record_role is not None:
            role = self.record_role.strip().lower()
            if role not in VALID_CLIENT_RECORD_ROLES:
                raise ValueError(
                    f"Invalid record_role '{self.record_role}'. Must be one of {sorted(VALID_CLIENT_RECORD_ROLES)}."
                )
            self.record_role = role
        if self.guardian_consent_status is not None:
            normalized_consent = self.guardian_consent_status.strip().lower()
            if normalized_consent not in VALID_GUARDIAN_CONSENT_STATUSES:
                raise ValueError(
                    f"Invalid guardian_consent_status '{self.guardian_consent_status}'. "
                    f"Must be one of {sorted(VALID_GUARDIAN_CONSENT_STATUSES)}."
                )
            self.guardian_consent_status = normalized_consent
        return self


class ClientRelationship(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    guardian_client_id: str
    dependent_client_id: str
    relationship_type: str = "parent"  # parent, legal_guardian, foster_guardian, other
    is_primary: bool = True
    is_billing_responsible: bool = True
    can_book: bool = True
    can_receive_notifications: bool = True
    status: str = "active"  # active, revoked
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)
    revoked_at: Optional[str] = None

# ==================== Intake Submission Models ====================

class HistoricalOrganisationSessionInput(BaseModel):
    starts_at: str
    session_type: str = "individual"
    session_mode: str = "in_person"
    notes: Optional[str] = None


class HistoricalOrganisationLinkRequest(BaseModel):
    organisation_id: str
    booking_ids: List[str] = Field(default_factory=list)
    historical_sessions: List[HistoricalOrganisationSessionInput] = Field(default_factory=list)
    add_to_roster: bool = True


class CRMIntakeSubmission(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    client_id: str
    client_number: Optional[str] = None
    submission_data: Dict[str, Any]
    triage_level: str = "ROUTINE_COUNSELLING"
    is_high_risk: bool = False
    source: str = "website_intake"  # website_intake, admin_manual, partner_referral
    source_type: str = "private"  # private, corporate, referral
    organisation_id: Optional[str] = None
    organisation_name: Optional[str] = None
    organisation_code: Optional[str] = None
    submitted_by_client_id: Optional[str] = None
    submitted_as_role: str = "self"  # self, guardian
    guardian_consent_signature: Optional[str] = None
    safeguarding_restricted: bool = False
    version: str = "1.1"
    submitted_at: str = Field(default_factory=now_iso)
    created_at: str = Field(default_factory=now_iso)

# ==================== CRM Administrative Notes ====================
# STRICT REQUIREMENT: Administrative CRM notes are for logistics, scheduling, and admin follow-ups.
# Never for clinical notes or medical evaluations.

class CRMNote(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    client_id: str
    author_user_id: str
    author_name: str
    content: str
    is_pinned: bool = False
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class CRMNoteCreate(BaseModel):
    content: str
    is_pinned: bool = False

class CRMNoteUpdate(BaseModel):
    content: Optional[str] = None
    is_pinned: Optional[bool] = None

# ==================== Therapist Models ====================

class Therapist(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str
    email: EmailStr
    phone: Optional[str] = None
    active: bool = True
    supports_in_person: bool = True
    supports_virtual: bool = True
    specializations: List[str] = Field(default_factory=list)
    working_days: List[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])  # 0=Mon, 4=Fri
    working_hours_start: str = "08:00"
    working_hours_end: str = "17:00"
    slot_duration_minutes: int = 60
    default_location: Optional[str] = None
    virtual_meeting_link_template: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class TherapistCreate(BaseModel):
    name: str
    email: EmailStr
    phone: Optional[str] = None
    active: bool = True
    supports_in_person: bool = True
    supports_virtual: bool = True
    specializations: List[str] = Field(default_factory=list)
    working_days: List[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4])
    working_hours_start: str = "08:00"
    working_hours_end: str = "17:00"
    slot_duration_minutes: int = 60
    default_location: Optional[str] = None
    virtual_meeting_link_template: Optional[str] = None

class TherapistUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    active: Optional[bool] = None
    supports_in_person: Optional[bool] = None
    supports_virtual: Optional[bool] = None
    specializations: Optional[List[str]] = None
    working_days: Optional[List[int]] = None
    working_hours_start: Optional[str] = None
    working_hours_end: Optional[str] = None
    slot_duration_minutes: Optional[int] = None
    default_location: Optional[str] = None
    virtual_meeting_link_template: Optional[str] = None

class TherapistBlock(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    therapist_id: str
    type: str = "leave"  # leave, blocked_slot, manual_admin_block, public_holiday
    starts_at: str  # ISO string UTC
    ends_at: str    # ISO string UTC
    reason: Optional[str] = None
    created_by: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)

class TherapistBlockCreate(BaseModel):
    therapist_id: str
    type: str = "leave"
    starts_at: str
    ends_at: str
    reason: Optional[str] = None

# ==================== Booking Models ====================

class BookingParticipant(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    booking_id: Optional[str] = None
    client_id: Optional[str] = None
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    participant_role: str = "primary_client"  # primary_client, partner, parent, child, other
    created_at: str = Field(default_factory=now_iso)

class BookingBatch(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    client_id: str
    client_number: Optional[str] = None
    source: str = "admin"  # website, admin, whatsapp
    created_by: Optional[str] = None
    total_slots: int = 1
    notes: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)

class Booking(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    booking_batch_id: Optional[str] = None
    client_id: str
    client_number: Optional[str] = None
    client_name: Optional[str] = None
    client_email: Optional[str] = None
    client_phone: Optional[str] = None
    guardian_client_id: Optional[str] = None
    booked_by_client_id: Optional[str] = None
    payer_type: str = "private_client"  # private_client, organisation
    payer_client_id: Optional[str] = None
    setmore_customer_client_id: Optional[str] = None
    organisation_id: Optional[str] = None
    organisation_name: Optional[str] = None
    organisation_contact_id: Optional[str] = None
    organisation_attribution_source: Optional[str] = None  # current_client_link, historical_migration
    organisation_attributed_at: Optional[str] = None
    organisation_attributed_by: Optional[str] = None
    therapist_id: Optional[str] = None
    therapist_name: Optional[str] = None
    assignment_status: str = "awaiting_assignment"  # awaiting_assignment, awaiting_acceptance, accepted, declined
    assigned_at: Optional[str] = None
    assigned_by: Optional[str] = None
    therapist_response_at: Optional[str] = None
    therapist_decline_reason: Optional[str] = None
    declined_by_therapist_id: Optional[str] = None
    reschedule_request_id: Optional[str] = None
    session_type: str  # individual, couple, family
    session_mode: str  # in_person, virtual
    starts_at: str  # UTC ISO timestamp
    ends_at: str    # UTC ISO timestamp
    status: str = "confirmed"  # pending, confirmed, completed, cancelled, late_cancelled_billable, rescheduled, no_show
    location: Optional[str] = None
    virtual_meeting_link: Optional[str] = None
    cancellation_reason: Optional[str] = None
    cancelled_at: Optional[str] = None
    cancelled_by: Optional[str] = None
    hours_before_session: Optional[float] = None
    cancellation_billing_status: Optional[str] = None  # billable, non_billable
    rescheduled_from_id: Optional[str] = None
    participants: List[BookingParticipant] = Field(default_factory=list)
    notes: Optional[str] = None
    active_invoice_id: Optional[str] = None  # Reference to linked active invoice (draft, issued, paid)
    setmore_appointment_id: Optional[str] = None
    setmore_staff_key: Optional[str] = None
    setmore_service_key: Optional[str] = None
    setmore_customer_key: Optional[str] = None
    setmore_sync_status: Optional[str] = None  # pending_backfill, synced, failed
    setmore_synced_at: Optional[str] = None
    setmore_sync_error: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class SingleBookingSlot(BaseModel):
    starts_at: str  # ISO string
    ends_at: Optional[str] = None  # Defaults to starts_at + 60 min if omitted
    notes: Optional[str] = None

class BookingCreateRequest(BaseModel):
    client_id: Optional[str] = None  # If existing
    client_first_name: Optional[str] = None
    client_last_name: Optional[str] = None
    client_email: Optional[EmailStr] = None
    client_phone: Optional[str] = None
    therapist_id: Optional[str] = None  # If not provided, auto-routes based on session_mode
    session_type: str  # individual, couple, family
    session_mode: str  # in_person, virtual
    starts_at: str
    ends_at: Optional[str] = None
    location: Optional[str] = None
    virtual_meeting_link: Optional[str] = None
    participants: List[Dict[str, Any]] = Field(default_factory=list)
    notes: Optional[str] = None
    guardian_client_id: Optional[str] = None
    booked_by_client_id: Optional[str] = None
    payer_type: Optional[str] = None  # private_client, organisation
    payer_client_id: Optional[str] = None
    organisation_id: Optional[str] = None
    organisation_contact_id: Optional[str] = None
    send_notifications: bool = True
    source: str = "admin"  # website, admin, whatsapp

class MultiBookingCreateRequest(BaseModel):
    client_id: Optional[str] = None
    client_first_name: Optional[str] = None
    client_last_name: Optional[str] = None
    client_email: Optional[EmailStr] = None
    client_phone: Optional[str] = None
    therapist_id: Optional[str] = None
    session_type: str  # individual, couple, family
    session_mode: str  # in_person, virtual
    slots: List[SingleBookingSlot]  # E.g. 4 monthly appointment slots
    location: Optional[str] = None
    virtual_meeting_link: Optional[str] = None
    participants: List[Dict[str, Any]] = Field(default_factory=list)
    notes: Optional[str] = None
    guardian_client_id: Optional[str] = None
    booked_by_client_id: Optional[str] = None
    payer_type: Optional[str] = None
    payer_client_id: Optional[str] = None
    organisation_id: Optional[str] = None
    organisation_contact_id: Optional[str] = None
    send_notifications: bool = True
    source: str = "admin"

class BookingAssignmentRequest(BaseModel):
    therapist_id: str


class TherapistBookingDecisionRequest(BaseModel):
    decision: str  # accept, decline
    reason: Optional[str] = None
    request_reschedule: bool = False


class BookingRescheduleRequest(BaseModel):
    new_starts_at: str
    new_ends_at: Optional[str] = None
    therapist_id: Optional[str] = None
    reason: Optional[str] = None
    send_notifications: bool = True

class BookingStatusUpdateRequest(BaseModel):
    status: str  # completed, cancelled, late_cancelled_billable, no_show, confirmed
    cancellation_reason: Optional[str] = None
    cancellation_billing_status: Optional[str] = None
    # NOTE: cancellation_timestamp is intentionally NOT accepted from clients.
    # The server always uses its own UTC clock for billing classification.
    notes: Optional[str] = None
    send_notifications: bool = True

# ==================== Notification Models ====================

class NotificationLog(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    client_id: str
    booking_id: Optional[str] = None
    booking_batch_id: Optional[str] = None
    channel: str  # email, whatsapp
    recipient: str
    template: str
    status: str = "pending"  # pending, sent, failed
    subject: Optional[str] = None
    content_summary: Optional[str] = None
    provider_reference: Optional[str] = None
    error_message: Optional[str] = None
    meta_status: Optional[str] = None
    delivered_at: Optional[str] = None
    read_at: Optional[str] = None
    failed_at: Optional[str] = None
    sent_at: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)

# ==================== Activity & Audit Log Models ====================

class CRMActivityLog(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    actor_user_id: Optional[str] = None
    actor_name: Optional[str] = None
    client_id: Optional[str] = None
    booking_id: Optional[str] = None
    booking_batch_id: Optional[str] = None
    action: str  # client_created, intake_received, client_updated, note_created, note_updated, note_deleted, booking_created, booking_rescheduled, booking_cancelled, booking_completed, booking_no_show, email_sent, email_failed, whatsapp_sent, whatsapp_failed
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=now_iso)

# ==================== Corporate Organisation & HR Models ====================

HR_MIN_REPORTING_COUNT = 5  # Privacy threshold: buckets with fewer records are suppressed

class Organisation(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str
    code: str  # Unique code e.g. "CORP-LETS"
    status: str = "active"  # active, inactive, suspended
    contract_start: Optional[str] = None  # YYYY-MM-DD
    contract_end: Optional[str] = None    # YYYY-MM-DD
    allocated_sessions: Optional[int] = None  # Contract session pool
    contact_person: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    billing_contact_name: Optional[str] = None
    billing_email: Optional[str] = None
    billing_phone: Optional[str] = None
    billing_address: Optional[str] = None
    registration_number: Optional[str] = None
    tax_number: Optional[str] = None
    purchase_order_reference: Optional[str] = None
    billing_currency: str = "BWP"
    payment_terms_days: int = 30
    rate_individual: Optional[float] = None
    rate_couple: Optional[float] = None
    rate_family: Optional[float] = None
    dependant_counselling_enabled: bool = False
    dependant_max_age: int = 18
    dependant_shares_employee_allocation: bool = True
    invoice_notes: Optional[str] = None
    notes: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class OrganisationCreate(BaseModel):
    name: str
    code: str
    status: str = "active"
    contract_start: Optional[str] = None
    contract_end: Optional[str] = None
    allocated_sessions: Optional[int] = None
    contact_person: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    billing_contact_name: Optional[str] = None
    billing_email: Optional[str] = None
    billing_phone: Optional[str] = None
    billing_address: Optional[str] = None
    registration_number: Optional[str] = None
    tax_number: Optional[str] = None
    purchase_order_reference: Optional[str] = None
    billing_currency: str = "BWP"
    payment_terms_days: int = 30
    rate_individual: Optional[float] = None
    rate_couple: Optional[float] = None
    rate_family: Optional[float] = None
    dependant_counselling_enabled: bool = False
    dependant_max_age: int = 18
    dependant_shares_employee_allocation: bool = True
    invoice_notes: Optional[str] = None
    notes: Optional[str] = None

class OrganisationUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    status: Optional[str] = None
    contract_start: Optional[str] = None
    contract_end: Optional[str] = None
    allocated_sessions: Optional[int] = None
    contact_person: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    billing_contact_name: Optional[str] = None
    billing_email: Optional[str] = None
    billing_phone: Optional[str] = None
    billing_address: Optional[str] = None
    registration_number: Optional[str] = None
    tax_number: Optional[str] = None
    purchase_order_reference: Optional[str] = None
    billing_currency: Optional[str] = None
    payment_terms_days: Optional[int] = None
    rate_individual: Optional[float] = None
    rate_couple: Optional[float] = None
    rate_family: Optional[float] = None
    dependant_counselling_enabled: Optional[bool] = None
    dependant_max_age: Optional[int] = None
    dependant_shares_employee_allocation: Optional[bool] = None
    invoice_notes: Optional[str] = None
    notes: Optional[str] = None

class OrganisationContact(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    organisation_id: str
    name: str = ""
    email: Optional[str] = None
    phone: Optional[str] = None
    job_title: Optional[str] = None
    department: Optional[str] = None
    contact_type: str = "employee"  # employee, hr, billing, admin
    active: bool = True
    dependant_counselling_eligible: Optional[bool] = None  # None inherits organisation setting
    base_session_allocation: int = 4
    extra_sessions_approved: int = 0  # Legacy compatibility; new approvals are month-specific
    extra_sessions_by_month: Dict[str, int] = Field(default_factory=dict)
    extra_sessions_approved_by: Optional[str] = None
    extra_sessions_approved_by_name: Optional[str] = None
    extra_sessions_approved_at: Optional[str] = None
    extra_sessions_approval_reason: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class OrganisationContactBulkRow(BaseModel):
    name: str = ""
    email: Optional[str] = None
    phone: Optional[str] = None
    job_title: Optional[str] = None
    department: Optional[str] = None
    contact_type: str = "employee"

class OrganisationContactBulkRequest(BaseModel):
    contacts: List[OrganisationContactBulkRow]

class SessionAllocationApprovalRequest(BaseModel):
    extra_sessions: int
    month: Optional[str] = None  # YYYY-MM; defaults to current CAT month
    reason: Optional[str] = None

class InvoiceProfile(BaseModel):
    legal_name: str = "Foundations Counselling Academy"
    trading_name: Optional[str] = "Foundations Counselling Academy"
    registration_number: Optional[str] = None
    tax_number: Optional[str] = None
    address: str = "Plot 18680 Khuhurutse St, Phase 2, Gaborone, Botswana"
    email: str = "info@academyfoundations.com"
    phone: str = "+267 72 534 203"
    website: Optional[str] = "academyfoundations.com"
    bank_name: Optional[str] = None
    account_name: Optional[str] = None
    account_number: Optional[str] = None
    branch_code: Optional[str] = None
    swift_code: Optional[str] = None
    payment_instructions: Optional[str] = None
    footer_note: Optional[str] = "Thank you for your business."
    updated_at: str = Field(default_factory=now_iso)

class OrganisationUser(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    organisation_id: str
    user_id: str  # Maps to USERS_DB username/sub
    email: str
    name: str
    role: str = "hr_admin"  # hr_admin, hr_viewer
    password_hash: Optional[str] = None
    active: bool = True
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class HRPasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str


class OrganisationUserCreate(BaseModel):
    username: str
    password: str
    email: str
    name: str
    role: Literal["hr_admin", "hr_viewer"] = "hr_admin"

class AggregateMetric(BaseModel):
    count: Optional[int] = None
    display: str  # e.g. "42", "<5", "0"
    percentage: Optional[float] = None
    suppressed: bool = False

class HRContractStatus(BaseModel):
    organisation_id: str
    organisation_name: str
    contract_status: str
    contract_start: Optional[str] = None
    contract_end: Optional[str] = None
    allocated_sessions: Optional[int] = None
    allocation_month: Optional[str] = None
    member_count: int = 0
    base_sessions_per_member: int = 4
    approved_extra_sessions: int = 0
    sessions_used: int
    sessions_remaining: Optional[int] = None
    utilisation_percentage: Optional[float] = None
    is_configured: bool = False

class HRDashboardResponse(BaseModel):
    organisation_id: str
    organisation_name: str
    period: str
    total_sessions: AggregateMetric
    completed: AggregateMetric
    cancelled: AggregateMetric
    no_show: AggregateMetric
    session_types: Dict[str, AggregateMetric]
    session_modes: Dict[str, AggregateMetric]
    contract: HRContractStatus
    detailed_breakdown_available: bool = True
    privacy_notice: str = "All counts below the privacy threshold (5) are masked to safeguard employee anonymity."

# ==================== Corporate Billing & Invoice Models ====================

from decimal import Decimal

SESSION_RATES: Dict[str, Decimal] = {
    "individual": Decimal("350.00"),
    "couple": Decimal("600.00"),
    "family": Decimal("600.00")
}
DEFAULT_CURRENCY: str = "BWP"

SESSION_TYPE_DESCRIPTIONS: Dict[str, str] = {
    "individual": "Individual Session",
    "couple": "Couples Session",
    "family": "Family Session"
}

class InvoiceItem(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    invoice_id: str
    session_type: str  # individual, couple, family
    description: str
    quantity: int
    unit_price: float
    line_total: float
    created_at: str = Field(default_factory=now_iso)

class InvoiceBookingLink(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    invoice_id: str
    booking_id: str
    session_type: str
    starts_at: Optional[str] = None
    created_at: str = Field(default_factory=now_iso)

class Invoice(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    invoice_number: str  # e.g. "FCA-INV-2026-0001"
    organisation_id: Optional[str] = None
    organisation_name: str
    client_id: Optional[str] = None
    payer_type: str = "organisation"
    billing_period_start: str  # YYYY-MM-DD
    billing_period_end: str    # YYYY-MM-DD
    currency: str = "BWP"
    subtotal: float
    total: float
    total_sessions: int
    status: str = "draft"  # draft, issued, paid, cancelled
    issued_at: Optional[str] = None
    due_date: Optional[str] = None
    paid_at: Optional[str] = None
    cancelled_at: Optional[str] = None
    cancellation_reason: Optional[str] = None
    created_by: Optional[str] = None
    purchase_order_reference: Optional[str] = None
    invoice_notes: Optional[str] = None
    issuer_details: Dict[str, Any] = Field(default_factory=dict)
    bill_to_details: Dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class InvoicePreviewItem(BaseModel):
    session_type: str
    description: str
    quantity: int
    unit_price: float
    line_total: float

class InvoicePreviewResponse(BaseModel):
    organisation_id: Optional[str] = None
    organisation_name: str
    client_id: Optional[str] = None
    payer_type: str = "organisation"
    billing_period_start: str
    billing_period_end: str
    currency: str = "BWP"
    items: List[InvoicePreviewItem]
    total_sessions: int
    subtotal: float
    total: float

class InvoiceCreateRequest(BaseModel):
    organisation_id: Optional[str] = None
    client_id: Optional[str] = None
    payer_type: str = "organisation"
    billing_period_start: str  # YYYY-MM-DD
    billing_period_end: str    # YYYY-MM-DD
    due_date: Optional[str] = None
    purchase_order_reference: Optional[str] = None
    billing_contact_name: Optional[str] = None
    billing_email: Optional[str] = None
    billing_phone: Optional[str] = None
    billing_address: Optional[str] = None
    invoice_notes: Optional[str] = None
    custom_rates: Optional[Dict[str, float]] = None
    included_client_ids: Optional[List[str]] = None

class InvoiceCancelRequest(BaseModel):
    reason: Optional[str] = "Cancelled by admin"
