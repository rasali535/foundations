# Pameltech Labs Booking SaaS — Phase 1 Repository Audit

**Repository:** `rasali535/foundations`  
**Audit branch:** `feat/pameltech-white-label-platform-foundation`  
**Product owner:** Pameltech Labs  
**Technology partner:** Ras Ali Labs  
**Pilot tenant:** Foundations Counselling Academy  
**Status:** Initial static repository audit; not a production penetration test or full runtime verification.

## 1. Executive summary

The repository is a useful starting point for the SaaS. It already contains a substantial booking and institution-management foundation: FastAPI, MongoDB, React, CRM, booking/calendar workflows, therapist management, an HR portal, organisation records, a scheduling gateway, Setmore integration, notification delivery, and audit-related services.

However, the current application is still configured and implemented primarily as a single Foundations deployment. It is **not yet safe to onboard unrelated institutions as tenants**. Some organisation-aware data structures exist, but organisation identifiers are not consistently enforced as a security boundary across every route and collection.

The recommended strategy is to evolve this repository in controlled stages, preserve Foundations as the first tenant, and avoid a disruptive rewrite.

## 2. What is already present

### Backend
- FastAPI application in `backend/server.py`, backed by MongoDB via Motor.
- Separate routers for CRM, bookings, therapists, admin, HR, invoices, Meta WhatsApp and Messenger.
- Dedicated `SchedulingService` that selects the internal calendar or Setmore adapter.
- Setmore API adapter with token refresh, staff/service lookup, slot retrieval and booking reconciliation.
- Notification outbox, WhatsApp reminder dispatcher and Resend email integration.
- Staff-user bootstrap and role-based access patterns.
- MongoDB collections and indexes for bookings, CRM, organisations, organisation contacts, notifications and related records.

### Frontend
- React 19 SPA with separate public website, admin CRM/booking portal and corporate HR portal.
- Existing admin routes include bookings, calendar, therapists, organisations, invoices, CRM and settings.
- HR routes include utilisation, reports, invoices and booking ledger.

### Existing organisation-aware foundations
- CRM client, intake submission and booking models include organisation-related fields.
- Startup creates an organisation code index and organisation-contact indexes.
- An organisation admin page and organisation-aware intake route already exist.
- These are useful building blocks, but do not alone establish complete tenant isolation.

## 3. Initial risks and gaps to resolve before selling access to other institutions

### P0 — Tenant isolation is not yet demonstrated
The inspected CRM router contains queries that retrieve clients, bookings, counts, activity and related records without consistently adding an authenticated tenant scope. For example, general CRM dashboard counts and client searches can operate across the whole collection for non-therapist roles. The CRM client model permits a nullable `organisation_id`, which is currently meaningful for private-client workflows but is not sufficient to identify the owning SaaS tenant.

**Required:** Resolve the tenant from a trusted server-side context and enforce it in every tenant-owned database query and write. A request body, query parameter, or client-controlled organisation ID must never be trusted as the authority for tenant access.

### P0 — Separate tenant identity from client/employer organisation
The current `organisation_id` fields represent an employer/client organisation relationship in Foundations workflows. That is not necessarily the same thing as the SaaS customer tenant.

**Required:** Introduce a distinct immutable `tenant_id` (or `institution_id`) for SaaS ownership. Preserve existing employer/EAP organisation links as a separate domain concept. Do not repurpose existing `organisation_id` values or silently migrate them into tenant identity.

### P0 — Authentication and platform roles need explicit tenant semantics
The bootstrap account is created with the global `super_admin` role and no organisation association. Existing roles include super-admin, admin, staff, therapist and clinical-admin patterns.

**Required:** Define platform-level roles separately from tenant-level roles. A Pameltech platform operator must not automatically become a member of every tenant's clinical/HR data. Tenant administrators and staff must be restricted to their own tenant. Add explicit tenant membership and role checks to every protected router.

### P1 — Scheduling and integrations are configured globally
`SchedulingService` currently selects its provider from the process-wide `FCA_SCHEDULING_PROVIDER` environment variable. Setmore credentials, timezone and related integration configuration are also process-level settings. This cannot safely support multiple institutions with independent calendars and credentials.

**Required:** Introduce a per-tenant integration configuration and adapter resolution layer. Keep provider secrets encrypted and never return them to the browser. The existing Setmore adapter should remain available as one provider, while the internal scheduler remains available. Foundations' current configuration must be preserved during migration.

### P1 — Foundations branding and deployment configuration are embedded
The inspected backend contains Foundations-specific application title, service identifiers, bootstrap environment names, CORS defaults/canonical origins, email sender and notification defaults. The Render blueprint provisions a Foundations-specific service and database name.

**Required:** Move tenant-facing identity, branding, public URLs, timezone, notification sender configuration and booking policies into tenant configuration. Keep platform deployment settings separate from tenant settings. Custom domains should be introduced only with verified domain ownership and tenant-domain mapping.

### P1 — Indexes need tenant-aware redesign
Several indexes are global (for example, client number uniqueness and email/phone lookup), while some organisation indexes exist. Global uniqueness may create collisions between unrelated tenants, and indexes alone do not enforce access control.

**Required:** Review each collection and define tenant-scoped indexes, commonly compound indexes beginning with `tenant_id`. Preserve globally unique identifiers only where there is a clear platform-wide reason. Add migration checks before changing unique constraints.

### P1 — Sensitive counselling and employer-sponsored data require strict separation
The existing product includes private counselling, employer-sponsored workflows, HR aggregate reporting and a booking ledger. This is a sensitive boundary and must not be weakened by generalising the product.

**Required:** Preserve the distinction between a SaaS tenant, an employer organisation within a tenant, and a private client. Employer-facing reporting must remain aggregate/authorised and must not expose private counselling notes, intake details or clinical information. Keep CRM administrative notes distinct from clinical records.


### Additional P0 — Background jobs are currently global
The reminder dispatcher scans confirmed bookings across the bookings collection. The notification outbox and admin-alert delivery also resolve staff, bookings, clients and intake submissions by IDs without an explicit SaaS tenant context. This is expected in a single-tenant deployment but would allow cross-tenant processing or notification routing if multiple institutions were added without redesign.

**Required:** Every queued job must carry an immutable `tenant_id`; dispatch must validate tenant ownership of the referenced booking/client/staff member before sending or mutating state. Provider credentials, sender identities and timezone must be resolved from that tenant's integration/settings record. Scheduled workers must process tenants safely and independently.

### Additional P0 — CRM identity matching is global
The inspected CRM service finds existing clients by ID, email or phone across the entire CRM collection and generates client numbers from one global counter. Two unrelated institutions may legitimately have clients with the same email/phone, and the current matching flow could return or update another institution's record.

**Required:** All identity matching and client-number generation must be tenant-scoped. Existing Foundations records must be migrated into the Foundations tenant before enabling a second tenant. Define explicit rules for a person who independently uses two institutions; do not merge identities across tenants by default.

### Additional P1 — HR organisation scope is not the SaaS tenant scope
The HR portal has an aggregate-only response guard and binds HR accounts to an employer `organisation_id`. This is a valuable privacy control and should be retained. It is a different boundary from the institution that subscribes to the SaaS.

**Required:** Preserve employer organisation scoping and aggregate-only response validation, while also requiring the parent SaaS `tenant_id` for every HR account, organisation, report and export. An employer organisation ID must never be treated as proof of tenant membership.

## 4. Proposed target model

Use three distinct concepts:

1. **Tenant / institution** — the paying institution using the Pameltech platform (Foundations is tenant one).
2. **Tenant users and roles** — membership and permissions within that institution.
3. **Employer/client organisation** — an organisation served by the tenant, such as an employer participating in an EAP programme.

Every tenant-owned record must carry a server-assigned `tenant_id`. The tenant resolver should map a verified host or an authorised authenticated membership to one tenant. Public booking pages should resolve from a verified tenant slug/domain. The API must independently enforce that resolved tenant on every operation.

Suggested core collections:
- `tenants`
- `tenant_domains`
- `tenant_settings`
- `tenant_memberships`
- `tenant_subscriptions`
- `tenant_usage`
- `tenant_integrations`
- Existing tenant-owned collections (bookings, therapists, CRM clients, intake submissions, invoices, notification logs, availability blocks and audit events), extended with `tenant_id`.

Do not automatically add tenant scope to platform-global records such as platform operators, product plans or platform-level billing configuration.

## 5. Delivery plan

### Phase 1 — Audit and safety baseline (current)
- Map all routers, services, collections, auth dependencies and background jobs.
- Inventory Foundations-specific constants and environment variables.
- Identify all read/write paths that require tenant scoping.
- Define migration and regression test requirements.
- No production data or runtime behaviour changes.

### Phase 2 — Tenant foundation
- Add tenant, domain, settings and membership models.
- Add trusted tenant resolution middleware/dependencies.
- Separate platform roles from tenant roles.
- Add tenant-aware repository/query helpers and enforce tenant ownership on writes.
- Add migration tooling that assigns existing Foundations records to a single Foundations tenant without changing their employer organisation relationships.
- Add cross-tenant denial tests.

### Phase 3 — White-label institution configuration
- Tenant logo, name, theme, booking URL and verified custom domains.
- Tenant timezone, locale, service catalogue, booking policies and locations.
- Per-tenant email/WhatsApp settings and provider configuration.
- Configurable intake forms and notification templates.
- Keep Foundations defaults and public experience intact.

### Phase 4 — Commercial platform
- Pameltech platform administration.
- Plans, subscriptions, usage limits, billing events and onboarding.
- Tenant lifecycle, support tooling, audit trails and operational monitoring.
- Enterprise domain and integration controls.

### Phase 5 — Pilot and launch gates
- Regression test Foundations end-to-end.
- Create a second synthetic tenant with independent staff, clients, bookings, branding and integrations.
- Prove cross-tenant isolation for every route, background job, export, report, notification and file.
- Complete security/privacy review and backup/restore testing before onboarding paying customers.

## 6. Non-negotiable acceptance criteria

- No tenant can read, update, delete, enumerate or infer another tenant's records.
- Tenant scope is derived and enforced server-side, never trusted from user input.
- Every tenant-owned record is tenant-scoped, including background jobs and exports.
- Existing Foundations bookings, client records, employer relationships, Setmore mappings, reminder behaviour and HR privacy boundaries remain intact.
- A tenant can configure its own identity, services, staff, schedules, timezone, booking rules and notification providers.
- Platform administration is distinct from institution administration.
- Automated tests cover both allowed same-tenant access and denied cross-tenant access.
- No migration is run against production until backed up, rehearsed and explicitly approved.

## 7. Important audit limitations

This is an initial static review of the repository's README, application entry point, data models, scheduling and Setmore services, deployment blueprint and selected routers/services. It is not yet a complete line-by-line audit of every router, service, background task, frontend API call, database record or live deployment. The next engineering pass must complete that inventory before implementing tenant enforcement.

## 8. Product and partnership ownership

This is a Pameltech Labs product. Ras Ali Labs is the technology and development partner. Foundations Counselling Academy is the first pilot tenant and must remain independently branded and operationally/data-separated from other institutions. Do not introduce Ras Ali Labs or Ralion branding into the customer-facing booking product unless separately agreed.
