# cdr.pdhc — Progress

## Status

Implementation in progress. Core service built 2026-04-10.
15 tests passing (health, ingest, transformer, cambio).

Platform-plan Phase 1 in flight (CDR completion). §1.1 schema migration
done 2026-04-24 — adds 9 FHIR per-type live tables + 9 history tables +
sync_group + cdr_audit_plan_miss + change_feed. Migration round-trips
clean on fresh Postgres.

---

## Phase 1 — Foundation
- [x] 1.a Project scaffold
- [x] 1.b Docker and database setup
- [x] 1.c start.sh
- [x] 1.d safe_restart.sh

## Phase 2 — Database schema
- [x] 2.a Layer 1 — Raw Store
- [x] 2.b Layer 2 — Standard Store (FHIR + openEHR)
- [x] 2.c Layer 3 — Canonical Store
- [x] 2.d Provenance and context store
- [ ] 2.e Vector store
- [x] 2.f Deduplication registry
- [x] 2.g Audit and governance
- [x] 2.h LOINC-to-archetype mapping table

## Phase 3 — Ingest API
- [x] 3.a Service key authentication
- [x] 3.b Unified ingest endpoint
- [x] 3.c Ingest processing pipeline
- [x] 3.d Batch ingest
- [x] 3.e FHIR↔openEHR transformation service

## Phase 3f — Cambio CDR sandbox delivery
- [x] 3f.a Patient identity mapping (cambio_patient_map table)
- [x] 3f.b Delivery tracking (cambio_delivery_log table)
- [x] 3f.c Delivery pipeline (async worker, retry with backoff)
- [x] 3f.d Token management (OAuth2 client credentials, caching)
- [x] 3f.e Cambio API client (FHIR + openEHR delivery)
- [x] 3f.f Delivery status endpoint

## Phase 4 — Query API
- [x] 4.a FHIR R5 read endpoints
- [x] 4.b openEHR query endpoint
- [x] 4.c Canonical query endpoints
- [ ] 4.d Provenance query
- [ ] 4.e Vector similarity search

## Phase 5 — GDPR compliance
- [ ] 5.a Patient erasure
- [ ] 5.b Patient data export
- [ ] 5.c Retention policy
- [ ] 5.d Consent tracking

## Phase 6 — Gateway integration adapters
- [ ] 6.a gateway.pdhc adapter
- [ ] 6.b 2gate.pdhc adapter
- [ ] 6.c Resilience

## Phase 7 — Frontend
- [ ] 7.a Dashboard
- [ ] 7.b Patient data viewer
- [ ] 7.c Mapping manager
- [ ] 7.d GDPR tools
- [ ] 7.e System status

## Phase 8 — FHIR CapabilityStatement
- [x] 8.a CapabilityStatement

## Phase 9 — Testing
- [x] 9.a Unit tests (15 passing)
- [ ] 9.b Integration tests
- [ ] 9.c Full endpoint test script

## Phase 10 — Deployment
- [ ] 10.a Documentation
- [ ] 10.b Server preparation
- [ ] 10.c Web deployment

---

## Platform-plan Phase 1 (CDR completion) — overlay on the local plan above

Per `../plans/CDR_sim_dashboard_execution_plan.md` §1.

### 2026-11-20 — backfill: patient_org_guid on gateway's 40 observations
- 40 observations from MMD's client (via gateway, 19-20 Nov, one patient) had patient_org_guid NULL because gateway dropped it (fixed in gateway 0354efe, deployed today). Every one is basedOn one of three request.pdhc ServiceRequests, all for that patient and all recording patient org Hackathon_klin1; set from that, per row, in one transaction that committed only on exactly 40.
- Before: pg_dump -Fc ~/backups/predeploy/patorg_backfill/cdr1_pre_backfill_20261120T124229Z.dump (mode 600). After: 0 observations in cdr1 without patient_org_guid.

### 2026-11-20 — external read door: FHIR view
- `GET /external/v1/patients/<guid>/$everything` (also `%24everything`): the same datapoints as `/patients/<guid>`, as a FHIR R5 searchset Bundle (`application/fhir+json`). Same gate (sso read grant), same organisation scope and ips consent; outside the grant is a 404 OperationOutcome. `_type` filters by resource type.
- Built only from the picked-out datapoints (`_datapoint`), never raw_json: no Patient resource (resources reference `Patient/<guid>`), no name, personnummer or notes. Code `urn:pdhc:concept/<guid>` becomes system+code; care plan as `basedOn`; days since first datapoint as an extension. ips demographics stay in the JSON view.
- `_patient_points` shared by both views. 6 tests in tests/test_external_read.py (leak, scope and mimetype mutation-checked). Suite 597 passed. Deployed to cdr1 2026-11-20 (overlay, image tag `cdr_app-app:pre_fhirext`, backup ~/backups/predeploy/fhirext_cdr1/): health 200, hash ok, route answers 401 without a key and asks sso about a bad one; smoke cdr1 18/18, gateway 9/9, analyse 9/9, rosetta 10/10 after.

### §1.1 Schema — DONE (2026-04-24)
- [x] §1.1.a–c — per-type FHIR resource tables (patient, observation,
  questionnaire_response, condition, medication_statement,
  medication_request, allergy_intolerance, procedure, encounter,
  diagnostic_report). Common columns + composite index
  `(patient_guid, org_guid, code_canonical, effective_at)` + sync_group
  index + org index + code index.
- [x] §1.1.e — matching `*_history` tables, PK `(guid, version_id)`.
- [x] §1.1.f — `version_id` column on every live row.
- [x] §1.1.g — `sync_group` table.
- [x] §1.1.h — `mapping_version` column on every resource.
- [x] §1.1.i — `change_feed` table (also covers Phase 1.5 plumbing).
- [x] §1.2.d.ii — `cdr_audit_plan_miss` table.
- [ ] §1.1.d — `cdr_audit` event-detail append-only table is partially
  covered by the existing `audit_log` table; verify column shape on
  next pass.

### §1.2 Ingest — DONE (2026-04-24)
- [x] §1.2.a — `POST /api/v1/fhir/Bundle` (transaction + batch dispatch).
- [x] §1.2.b — `POST /api/v1/fhir/<Type>` per-resource endpoints.
- [x] §1.2.c — write-side canonicalisation step 1 (xlate.pdhc /translate
  via `app/services/xlate_client.py`).
- [x] §1.2.d — step 2 (plan.pdhc $validate-code via
  `app/services/plan_client.py`); rewrites `coding[]` so the canonical
  is at index 0 with foreign codings preserved.
- [x] §1.2.d.i — xlate miss → 422 + xlate_miss OperationOutcome with
  `issue.location`.
- [x] §1.2.d.ii — plan miss → 422 + plan_miss OperationOutcome and
  `cdr_audit_plan_miss` upsert (seen_count, first_seen_at, last_seen_at,
  last_request_id).
- [x] §1.2.e — dedup keys per resource type
  (Observation/QR/Condition/MedStmt/MedReq/Encounter/Procedure/AllergyIntol/DxReport/Patient).
- [x] §1.2.f — provenance stamping in `meta.source / .tag / .security`.
- [x] §1.2.g — history copy on update + version_id increment.
- [x] §1.2.h — ETag (`W/"<n>"`) on every read, If-Match required for
  PUT, returns 412 on mismatch.
- [x] §1.2.i — sync_group_id minted on every write.
- [x] §1.2.j — mapping_version stamped on every resource.
- 16 new pytest tests pass; 31/31 total.

### §1.3 Query surface — DONE (2026-04-24)
- [x] §1.3.a — `GET /api/v1/fhir/<Type>` Search with patient / code /
  date / _id / _tag / _count.
- [x] §1.3.b–c — `GET /Observation/$stats` returns
  `{n, min, max, mean, sd, p25, p50, p75, histogram[]}` (live
  aggregation; materialised-view caching deferred to perf-tuning pass).
- [x] §1.3.d — `_has:Observation:patient:code=<code>` reverse-chain.
- [x] §1.3.e — `GET /Patient/<guid>/$everything` with `_since`,
  `_type`, `_count`. Org-scoped via Rule 24.
- [x] §1.3.f — chained search: `Observation?patient.identifier=...`
  (and `subject.identifier`).
- [x] §1.3.g — `_include` (e.g. `Observation:patient`) and
  `_revinclude` (e.g. `Observation:patient` against Patient search).
- [x] §1.3.h — `GET /<Type>/<guid>/_history` (version list) and
  `GET /<Type>/<guid>/_history/<vid>` (vread).
- [x] §1.3.i — `POST /api/v1/fhir/Bundle` covered by §1.2.
- [x] §1.3.j — terminology shims:
    - `POST /CodeSystem/$lookup` → termbank.pdhc
    - `POST /ConceptMap/$translate` → xlate.pdhc
    - `POST /ValueSet/$validate-code` → plan.pdhc
- 24 new tests in `test_fhir_read.py`; 55/55 total.

### §1.5 Event backbone — DONE (2026-04-24)
- [x] `change_feed` table created in §1.1.
- [x] Write-path inserts a `change_feed` row on every create / update
  (§1.2); no DB triggers needed since we own the writer.
- [x] `GET /api/v1/fhir/events?since=&_count=&resource_type=` — pull-based
  long-poll surface for sibling services (dashboard, simulator, other
  CDRs). Org-scoped per Rule 24.

### §3.1 Multi-instance compose — DONE (2026-04-26)
- [x] §3.1.a — `cdr_app/docker-compose.yml` parametrised on
  COMPOSE_PROJECT_NAME / CDR_INSTANCE / APP_PORT / DB_PORT / DB_VOLUME.
  Defaults match local-dev so nothing breaks for existing workflows.
- [x] §3.1.b — `deploy/stamp.sh N` emits `.env` for instance N (1..5);
  port-block computed from N (no operator math required).
- [x] §3.1.c — port blocks documented in `deploy/README.md` table:
  9046/9045, 9146/9145, 9246/9245, 9346/9345, 9446/9445.
- [x] §3.1.d — per-instance `shared/` layout described.

### §3.2 SSO client registration — operator action (pending)
Documented in `deploy/README.md`. Each instance N needs
`SSO_CLIENT_ID_CDR{N}` / `SSO_CLIENT_SECRET_CDR{N}` in
`sso.pdhc/.env` plus `https://cdr{N}.pdhc.se/auth/callback` in
`ALLOWED_CALLBACK_URLS`.

### §3.3 Reverse-proxy server blocks — operator action (pending)
Each instance needs an nginx server block proxying
`cdr{N}.pdhc.se → 127.0.0.1:{APP_PORT}`. Same TLS chain as the rest
of pdhc.se.

### §3.4 Seeding runs — DONE (locally; needs live CDRs to actually run)
- Profiles authored in sim.pdhc: `cohort_{nord,syd,vast,ost,mitt}.yaml`.
- `sim.pdhc/seed_all.sh` drives the five runs; SEEDING.md in
  sim.pdhc captures the audit trail.

### §3.5 Backups — diff drafted (operator applies on miserver)
- `deploy/server_backup_all.diff` shows the change to add
  `cdr_pdhc_{1..5}_db` pg_dumps to `server_backup_all.sh`.

### §3.6 Phase 3 tests
- Smoke / isolation / auth / seeding-validation / backup-restore
  tests are server-side and operator-collaborative; they are not
  drafted as pytest because they need real running instances.

## Known issues

- Local dev DB at revision `1be600110381` (an orphan from before
  ticket #78). Needs `flask db stamp 8aa2748e0139 && flask db upgrade`
  before §1.2 work can run against it. The Phase 1.1 migration was
  validated against a fresh `cdr_test_phase1` Postgres DB.

## 2026-04-28 — Multi-CDR canary + plan.pdhc indirection + service-key + seeded

5-CDR demonstrator deploy completed end-to-end:

- Steps 4–7 of the deploy-time smoke protocol (`plans/test_inventory.md`
  Section B) all green: 4 stamped `.env` files, 4 docker-compose ups,
  `flask db upgrade` × 4 (revision `2b6d8e6624ce`), `/healthz` 200 with
  `database: connected` on every public hostname.
- Two compose-template fixes caught during the cdr2 canary
  (`docker-compose.yml`): port mapping was double-parametrised
  (`${APP_PORT}:${APP_PORT}` while Dockerfile listens on hardcoded
  9046) and the `volumes: - .:/app` bind mount hid the image's code
  under an empty Colima dir.
- Service-key auth path added to the SSO request loader: sim.pdhc
  posts FHIR Bundles with `X-Source-Service: sim.pdhc` +
  `X-Service-Key: $SIM_PDHC_SERVICE_KEY` and gets a synthetic
  SU-equivalent access blob. Existing SSO flow unchanged.
- Canonicaliser short-circuits on `https://plan.pdhc.se/Concept`
  system codings: resolves the GUID via plan.pdhc, composes the
  termbank canonical URI, promotes that coding, no xlate hop.
  Encounter dispatch in `_CODE_PATHS` corrected to walk `code` (not
  `class`).
- 4 CDRs seeded with 100 patients each, 730-day window, plan.pdhc
  indirection through the canonicaliser. Final state stored as
  proper LOINC / SNOMED / ICD-10 / ATC URIs in `code_canonical`.

### §3.5 Backups — exercised
- Ad-hoc cdr1..5 pg_dump produced 5 dumps (29 KB legacy + 3-10 MB
  per seeded instance). Restore-smoke on cdr3 returned exact-match
  row counts (100 / 10800 / 512). The diff in
  `deploy/server_backup_all.diff` is still pending operator
  integration into `~/backup_pdhc_family.sh` (covered by Block D ack
  in `plans/post_seed_followups.md`).

## Known issues

- Local dev DB at revision `1be600110381` (an orphan from before
  ticket #78). Needs `flask db stamp 8aa2748e0139 && flask db upgrade`
  before §1.2 work can run against it. The Phase 1.1 migration was
  validated against a fresh `cdr_test_phase1` Postgres DB.
- `fhir_read._org_filter` ignores `g.access_blob.is_su_admin`; service-
  key callers and proper SSO admins need the legacy `X-Is-Admin: 1`
  header today (`plans/post_seed_followups.md` Block G3).
- nginx `client_body_temp` blocked by macOS provenance — Block B.
- PlanClient should treat HTTP 429 as transient, not plan_miss —
  Block A.

---

## #468 / #462 D6 — care-delivery read surface for the clinical dashboard (2026-07-13)

The rebuilt dashboard.pdhc (#462) reads CDR1 under a CARE-DELIVERY basis,
not analysis-consent. Two facts shaped the design:
  1. #422 (check_patient_allowed) ALREADY passes through for service-key
     callers (_operator_blob returns None when service_source set) — so a
     dashboard service-key read is already consent-bypassed = the
     care-delivery basis for consent. No change needed there.
  2. BUT the service blob is is_su_admin=True, so fhir_read._org_filter
     short-circuits and returns ALL orgs — it ignores X-Org-Guids. Reusing
     it for a care-delivery read would leak every org's patients.

New blueprint `api/clinical_read.py` (mounted /api/v1/clinical) does its OWN
explicit org scoping from X-Org-Guids / X-Is-Admin, and requires the caller
to be the dashboard.pdhc service declaring X-Access-Purpose: care-delivery:
  - GET /api/v1/clinical/patients — org's patients that HAVE data, with
    name/birth_date (from patient table) + observation_count +
    last_observed_at, most-recent-activity first. Feeds #465 picker.
  - GET /api/v1/clinical/patient/<guid>/summary — per-concept
    (code_canonical) counts + first/last + unit, count desc. Feeds #466
    sorted parameter dropdown.
Spärr enforced dashboard-side (operator #469 Q1); CDR-side spärr
(defense-in-depth) deferred. /api/v1/clinical added to _is_read_path so
CDR_READ_LOCKDOWN admits dashboard.pdhc.

Tests: test_clinical_read.py 7/7. Full suite 131 passed. NOT deployed —
cdr1 already has DASHBOARD_PDHC_SERVICE_KEY in its config (auth.py
KNOWN_FHIR_SERVICES); a deploy needs the key value present in cdr1's .env
and matching dashboard's DASHBOARD_PDHC_SERVICE_KEY.

## #464 — CDR1 care-delivery series endpoint (2026-07-13)
Added GET /api/v1/clinical/patient/<guid>/series to clinical_read.py: the
actual time-series points (code_canonical, effective_at, value_quantity→float,
unit, value_string, org_guid), filtered by ?code (repeatable) + ?from/?to
(effective_at ge/le), ordered oldest→newest, capped (10k default/50k max).
org_guid on every point so the dashboard applies spärr on its side (#469 Q1).
Same care-delivery guard + org scoping as the #468 endpoints. Tests 11/11 in
test_clinical_read.py; full suite 135 passed.

## #471 item 5 — concept display names via plan.pdhc (2026-07-15)
LIVE-DATA finding (read-only query of cdr_pdhc_db, operator-approved): prod
code_canonical is dominantly `urn:pdhc:concept/<concept-guid>` (7064/7065 rows;
14 distinct codes; ZERO termbank URIs). The concept GUID is embedded in
code_canonical — so display resolution is: parse the guid, then plan.pdhc
CodeSystem/$lookup → display (cached in PlanClient, FAIL-OPEN). Added
PlanClient.lookup_display + clinical_read.resolve_display; the summary endpoint
now returns a `display` per parameter (dashboard dropdown/legend uses it, falls
back to the raw code). Skips entirely when PLAN_BASE_URL is unset (tests/
plan-less envs). Tests 15/15 in test_clinical_read; full suite 139 passed.
Remaining #471: item 1 (retire legacy view, blocked #469 Q6), item 2 (#212
re-home, needs legal #437), item 4 (spärr lift refinement — now EASY since the
guid is embedded in code_canonical: parse → compare to lift_concept_guids; still
legal-sensitive, deferred).

---

## 2026-09-23 — #664 + #665: enablers for the analyse.pdhc reconstruction

Both raised by analyse.pdhc AN-0 discovery (#642). 159 tests pass, up from a
clean 142 baseline. NOT DEPLOYED.

**#664 — a registered analysis service may declare a read purpose.**
`analysis_consent._operator_blob()` returned None for any service-key caller,
so every machine read passed the #422 consent gate untouched. That reasoning
("a machine identity has no role to derive a purpose from") holds for
dashboard.pdhc and sim, which read under a sibling's operator context. It does
not hold for an analyse node, whose purpose is an explicit parameter of the
analysis spec.

`declared_service_purpose()` reads `X-Access-Purpose` from a machine caller
and, when present, filters on it. Both entry points (`consent_allowed_guids`,
`check_patient_allowed`) now go through one `_resolve_purpose()` rather than
each testing the blob themselves.

The safety property: **declaring can only ever reduce access**, because the
alternative is the pass-through. A caller that sends no header behaves exactly
as before, so dashboard.pdhc and sim are untouched.

Three guards, each with a test:
- Only the SECONDARY purposes are declarable (research, statistics,
  quality_registry). `administration` is never blocked by ips, so allowing a
  service to declare it would turn the gate into a bypass.
- `research` requires `X-Research-Project-Guids`; consent is per project.
- A human operator cannot declare — the header is a machine affordance, and an
  operator's purpose comes from their role. Otherwise a header would let them
  pick a softer purpose than their role implies.
- ips down still fails closed (503) for a machine, exactly as for an operator.

**#665 — `clinical_context.author_org_guid`.** The platform had fields for who
ORDERED (`requesting_org_guid`) and who SUBMITTED (`provider_org_guid`) but
none for who AUTHORED. Migration `a1b2c3d4e5f6`, additive and nullable.

Two deliberate non-decisions, both from analyse.pdhc ADR-0006:
- **No backfill.** `author = provider` is a guess that becomes
  indistinguishable from a declared fact once written. NULL means unknown.
- **No `performer` fallback in provenance.** On this platform gateway stamps
  the authenticated SUBMITTER into FHIR `performer`, so filling author from
  performer would recreate exactly the conflation the field exists to end.

The asymmetry worth repeating: `provider_org_guid` is AUTHENTICATED (from the
PAT, unfalsifiable); `author_org_guid` can only be DECLARED, because only the
submitter knows. Anything filtering on it is trusting the submitter.

**Test-isolation note.** `tests/test_ingest.py` asserts on
`IngestRaw.query.first()` and `OpenEhrComposition.query.first()`, which only
mean anything when those tables hold one row. The new `test_author_org.py`
creates ingest rows, so it wipes the ingest tables before AND after itself. It
neither inherits another test's rows nor leaks its own; `test_ingest.py` was
left alone.

**Operator note for deployment:** the migration runs against every CDR
instance (cdr.pdhc, cdr1-5, cdr_6). Additive and nullable, so it is safe
instance by instance, and nothing reads the column until gateway.pdhc #666
starts populating it.

---

## 2026-09-23 — #664 + #665 DEPLOYED to cdr1 (cdr.pdhc)

Live and functionally verified. `healthz` 200, alembic head `a1b2c3d4e5f6`,
`clinical_context.author_org_guid` and its index present.

Verified in the running container, not just deployed: a service declaring
`statistics` is filtered; a service declaring nothing still passes through
(dashboard.pdhc and sim unaffected); `administration` is refused with 400;
`research` without project guids is refused with 400.

**The deploy method matters, and nearly went wrong.** Checksumming the deployed
tree against local found **six** differing files, not the four I changed —
`app/__init__.py` and `app/auth.py` differ too. Those carry the **#541
federation wiring**: `ANALYSE_PDHC_SERVICE_KEY`, `analyse.pdhc` as a trusted
service identity, and `_ANALYSE_READER_SOURCES`. **Local git has it; cdr1
production does not.**

A wholesale file copy would have silently admitted analyse.pdhc as a trusted
reader on cdr1 — a real authorisation change nobody asked for, shipped as a
side effect of an unrelated deploy.

So: the four files I changed were each verified **byte-identical to HEAD~1**
before copying, which proves copying them applies my change and nothing else.
The two divergent files were left untouched, and there is an explicit
post-copy check that `auth.py` still lacks the #541 wiring.

That is a better instrument than the surgical string edits
`infra_cdr_prod_behind_local_git` prescribes — it is deterministic and
verifiable — but only because the baseline was *proven* first. Where a file
does not match its baseline, the surgical rule still stands.

**NOT deployed to cdr2–cdr5 or cdr_6.** Those are the instances that memory
records as behind local git, and there is no urgency: nothing reads
`author_org_guid` until gateway #666 populates it, and nothing sends
`X-Access-Purpose` until an analyse node exists, which needs transport that is
not built. Doing five divergent instances for zero current benefit is risk
without return. They should be done as their own scheduled piece of work,
each baseline-checked the same way.

**Open, and it predates today:** cdr1 is missing the #541 wiring that cdr2–5
have. Whether that is deliberate (analyse federates cdr2–6, not cdr1) or drift
is worth settling — it is exactly the kind of gap that is invisible until
something fails.

---

## 2026-09-23 — cdr1 read wiring brought in line with cdr2–5 (#541 gap)

Operator: the wiring to get data out of cdr1 should be identical to every
other CDR. It was not, and that is now fixed and verified.

**What the gap actually was.** Diffing cdr1's `auth.py` against cdr2's showed
divergence in BOTH directions, which is why it had gone unnoticed:

- cdr1 has things cdr2 lacks and *should* lack — the `gateway.pdhc` write
  identity (patient-demographics upsert) and the `/api/v1/clinical`
  care-delivery read surface. Both are cdr1-specific and correct.
- cdr2–5 have the **#541 analyse wiring** that cdr1 lacked: `analyse.pdhc` as
  a trusted service identity, and its inclusion in the read-lockdown
  allow-list.

So a federated read that worked against every other CDR failed **only** on
cdr1 — the CDR that matters most, since it is the primary analysis record.

**Three surgical edits**, chosen so cdr1 keeps what is legitimately its own:
`analyse.pdhc` added to the trusted-services map *alongside* `gateway.pdhc`;
the read-lockdown check widened from `!= "dashboard.pdhc"` to
`not in ("dashboard.pdhc", "analyse.pdhc")`; and `ANALYSE_PDHC_SERVICE_KEY`
read from config as cdr2–5 do. The key was copied from cdr2 and verified to
hash identically across cdr1, cdr2, analyse and the running container.

**Verified functionally, not just deployed:** `analyse.pdhc` against cdr1
`/api/v1/stats` returns 200 where it previously could not authenticate, a
wrong key still returns 403, and cdr2 returns 200 for the same call.

**Deliberately NOT applied:** local git's `_ANALYSE_READER_SOURCES` refactor.
It exists in HEAD but on **no deployed CDR**, so shipping it to cdr1 alone
would have created a *new* asymmetry while fixing an old one. The deployed
form on cdr2–5 is what cdr1 now matches.

**Still open:** all five instances run an older form of this code than local
git. A proper reconcile-prod-to-local for cdr2–5 remains the follow-up it has
been since #541.

---

## 2026-09-23 — #689: #664 + #665 rolled out to cdr2–cdr5

Deployed and verified on all four. Each: alembic head `a1b2c3d4e5f6`, a
single head, `clinical_context.author_org_guid` present, `#664`'s
`declared_service_purpose` live **inside the container**, `/healthz` 200,
zero errors in the log. 41 containers on the mini, none unhealthy.

The consent-gate asymmetry is closed: a federated analysis query fanning out
across cdr1–cdr5 is now consent-enforced on every node rather than on one.

### cdr_6 is NOT in scope, and the ticket was wrong to include it

Established before touching anything:

- Its tables are `cdr_6_observations` / `cdr_6_read_audit`. **There is no
  `clinical_context` table**, so #665 has nothing to add a column to.
- Its alembic lineage is entirely separate — head `0006_add_observation_unit`,
  numbered migrations `0001`–`0006`, not the hash lineage cdr1–5 share.
  Applying `a1b2c3d4e5f6` there would fail on a missing `down_revision`.
- Its `analysis_consent.py` is a different, shorter file (110 lines) whose
  `_operator_blob()` does **not** contain the `service_source` bug #664
  fixed — it has no service-caller branch at all.

cdr_6 is a different service that shares a name prefix. Whether a service-key
caller can reach its consent gate is a real question, but a different one;
ticketed separately rather than forced through here.

### Method

The standing rule for these boxes is *never file-overwrite deployed cdr2–5
source* — a wholesale copy previously dropped `clinical_read_bp` and produced
a crash-loop. So:

- Verified cdr2–5's `analysis_consent.py` and `ingest_pipeline.py` were
  **byte-identical to local's pre-#664 versions** (`1cd93ab`), i.e. no
  server-only edits to lose.
- Copied **three files only**. Confirmed afterwards that `app/__init__.py`
  still has no `clinical_read` on cdr2–5 — that divergence from cdr1 is real
  and was left alone, which is exactly what a wholesale copy would have
  destroyed.
- Checked every model `ingest_pipeline.py` imports exists on cdr2 before
  rebuilding.
- `py_compile` per file with automatic restore of the saved copy on failure.
- `docker-compose up -d --build` (source is baked; no mounts) then
  `flask db upgrade` per container — nothing auto-migrates on boot here.

### Backups

`~/backups/predeploy/cdr2-5/20260923T185955Z/` — pg_dump per CDR, 513–515 MB
gzipped each. Disk checked first (48 GB free) given this box's disk-full
history. `clinical_context` held **0 rows** in all four beforehand, so the
migration added a column to an empty table.

---

## 2026-09-24 — #698: FHIR `value-quantity` search

171 tests pass (+12). **DEPLOYED to cdr1 2026-09-24** — see the deploy note at the end of this entry.

`GET /api/v1/fhir/Observation?code=<concept>&value-quantity=ge5` now works.
It filters on the indexed `value_quantity` column, so an analysis node can
narrow a cohort in SQL instead of reading every candidate and discarding most
of them.

FHIR prefix syntax (`eq`/`ne`/`gt`/`ge`/`lt`/`le`, default `eq`) with an
optional `|system|code` unit.

### The safety property

The filter is applied **before** `_consent_filter`, exactly like `code` and
`date` already are. That is safe because the rows that come back are still
consent-filtered: this narrows what is READ without widening what is
RETURNED. A test pins it — with the consent verdict stubbed to allow nobody,
a matching search returns zero rows.

The warning in the ticket was about a different design — one where a *count*
is returned before the consent join. Nothing here does that.

### Two decisions

- **A unit, if given, is matched, never ignored.** Comparing 5 mg against a
  row holding 5 g would be a wrong answer that looks like a right one.
- **A malformed value is a 400, not a silently dropped predicate.** The
  existing `date` filter returns the query unchanged when it cannot parse —
  a pre-existing weakness left alone, but not one to copy. Dropping a value
  predicate returns MORE rows than were asked for and the caller cannot tell
  it from a genuinely wider cohort. Same class of bug as the analyse cohort
  one (#696).

`value-quantity` is declared in the CapabilityStatement **for Observation
only**, since that is the one live table with a numeric value column.
Advertising it everywhere would send a client looking for a bug in its own
request when Patient answers 400.

### Not wired on the analyse side

cdr can now answer the question; analyse does not yet ask it. The push-down
needs care — it must preserve "spärr before read" and agree with
`cohort_criteria`'s ANY-observation semantics, or the two paths will disagree
about who is in a cohort. Ticketed separately rather than bolted on here.

### Deployed to cdr1 2026-09-24

`cdr_pdhc_app` rebuilt and verified. Markers live **inside the container**:
`_apply_value_quantity_filter` ×2, `_SearchParamError` ×5,
`_value_search_params` ×2. `/healthz` 200, zero errors, 41 containers on the
mini, none unhealthy. Data intact (7420 observations, head `a1b2c3d4e5f6`).

`/api/v1/fhir/metadata` is SSO-gated (302), so the CapabilityStatement
content was not re-verified on the server; it is covered by
`test_capability_statement_declares_value_quantity_only_where_it_works`.

The #541 analyse read wiring in `app/auth.py` was checked before **and**
after and is intact — that was a server-side fix, and only the two #698
files were copied.

Predeploy tar: `~/backups/predeploy/cdr.pdhc/app_20260924T091125Z.tar.gz`
Rollback image: `sha256:64109fdda6ba5`

~~**cdr2–5 do not have #698.**~~ — rolled out 2026-09-24, see below.

### A compose warning, investigated and benign

The rebuild printed:

```
volume "cdr_pdhc_pgdata" already exists but was created for project
"cdr_pdhc" (expected "cdr_app")
```

That looks like the compose-project-name class of incident that has cost
data here before, so it was chased down before going further. It is benign:

- cdr1 **deliberately** pins `COMPOSE_PROJECT_NAME=cdr_app` in its `.env`,
  so `cdr_app` is the intended project. The containers already carried that
  label; the rebuild did not change it.
- The volume is declared `name: ${DB_VOLUME:-cdr_pdhc_pgdata}`, an explicit
  name, so it resolves the same under any project. `cdr_pdhc_db` is mounted
  on `cdr_pdhc_pgdata` as it should be.
- The warning is docker comparing the volume's *creation-time* project label
  against the current one.

**One real finding, left alone:** an orphan volume `cdr_app_pgdata` exists,
created **2026-04-10**, used by **no container**, holding **47 MB** (the live
volume is 217 MB). It predates this deploy by five months. Not empty, so not
something to remove without a decision — flagged for the operator.

### #698 rolled out to cdr2–cdr5, 2026-09-24

All four rebuilt and verified: `_apply_value_quantity_filter` ×2 and
`_value_search_params` ×2 **inside each container**, `/healthz` 200, zero
errors, 41 containers on the mini, none unhealthy. `value-quantity` is now
uniform across cdr1–cdr5, so a federated push-down cannot behave differently
per source.

Code-only — no migration. Confirmed unchanged afterwards: every CDR still at
head `a1b2c3d4e5f6` with `clinical_context` untouched.

**Pre-deploy check, which is the part that mattered.** cdr2–5 diverge from
cdr1 (they have no `clinical_read_bp`, and a wholesale copy once crash-looped
them). So both target files were compared first: on all four they were
**byte-identical to local's pre-#698 versions**, i.e. the divergence does not
touch `fhir_read.py` or `fhir_api.py`. Copying local's versions was therefore
safe, and only those two files (plus the test) were copied.

Method as for #689: cdr2 deployed and verified first as a canary, then 3–5
with `py_compile` and automatic restore of the saved copy on failure.

Backups: `~/backups/predeploy/cdr2-5-698/20260924T092836Z/` (api dir per CDR).

---

## 2026-09-24 — #701 (cdr half): a patient allow-list on the FHIR search

178 tests pass (+7). **Not deployed.**

`patient` / `subject` now accept one guid, a comma-separated list, or the
parameter repeated — all meaning "any of these".

**Why this exists, which is the whole point.** An analysis node excludes
spärr-blocked patients *before* it reads, and that ordering is the security
argument rather than a detail. Without an allow-list a candidate query could
not honour it: the CDR would hand back rows belonging to blocked patients
before the node had excluded them. Now the node filters first and passes the
survivors.

Chosen over teaching cdr's search to apply spärr itself (which would make
every FHIR search depend on ips being reachable, changing that endpoint's
failure mode for readers well beyond analyse) and over accepting that a
candidate query reads blocked patients (which is exactly what the codebase
refuses for aggregates).

### Two decisions

- **Repeated parameters are ORed, not ANDed.** Strict FHIR ANDs repeated
  params; on a single-valued subject reference that can only ever match
  nothing, so no legitimate client depends on that reading and unioning
  cannot change an answer that was previously non-empty. Comma-separated is
  the canonical form and is real FHIR OR syntax.
- **An oversized list is refused, never truncated.** A guid plus separator is
  37 bytes, so a few hundred fit in a normal request line; the cap is 500 and
  the error names it so the caller can batch. Silently truncating would
  analyse fewer patients than the node asked about, and nothing downstream
  could tell.

The analyse half (AN-14, #701) is still to do: the node must spärr-filter,
batch, and keep `cohort_criteria` as the authority so the fast path can only
ever be an optimisation of the slow one.

## #718 — observation.effective_at was unindexed; unfiltered searches seq-scanned 2.6M rows (2026-09-30)

Found by analyse's #708 sibling smoke. Every FHIR search in
`api/fhir_read.py` ends in `ORDER BY effective_at DESC NULLS LAST LIMIT n`.
The existing composite `(patient_guid, org_guid, code_canonical, effective_at)`
cannot serve that when no patient is given — the leading columns are
unconstrained — so Postgres seq-scanned and sorted the whole table.

Measured on cdr2, 2.6M rows, with the real call analyse makes when no patient
is selected (`_count=10000`, unfiltered):

| | |
|---|---|
| before | **23,498 ms**, external merge sort spilling **~1.5 GB per worker** — about **4.4 GB of temp writes for one query** |
| after | **118 ms**, Index Scan, no sort at all |

Index is 17 MB per 2.6M-row CDR; 68 MB across the five.

**The disk risk was the serious part.** Five CDRs are queried in parallel, so
one unfiltered analyse page could write ~22 GB of temporary files on a host
with 47 GB free. 2026-05-22 is the precedent for what filling that disk does —
it corrupted Colima's containerd.

**cdr_6 already had an effective_at index** and answered the same query in
6 ms. That is what pointed at the cause: the one CDR that was fast was the one
with the index.

### Applied

`CREATE INDEX CONCURRENTLY` (no write lock, droppable) on cdr1–cdr5 by hand
for immediate relief, then migration `b5c6d7e8f9a0` so it is permanent and a
fresh CDR gets it. All five were at `a1b2c3d4e5f6`, exactly its
`down_revision`, so it applies cleanly and is a no-op index-wise via
`IF NOT EXISTS`.

Plain `CREATE INDEX` in the migration rather than `CONCURRENTLY`, because
alembic runs inside a transaction and `CONCURRENTLY` cannot — and anywhere the
migration actually builds something, the table is new and empty.

### Verified end to end

analyse's smoke went from `mode=error; 1 of 5 ok` at a 15 s timeout to
`mode=complete; 5 endpoints returned data` in **14 ms**.

### Not done

The API still permits an unfiltered `_count=10000` observation search, which is
now fast but is still "give me ten thousand arbitrary rows". Whether that
should be allowed at all is a separate question for cdr and analyse together.

## 2026-10-02 — #708: cdr1 gets a sibling smoke, and it found two things

`cdr_app/deploy/smoke_siblings.py`, built on the pattern #708 names — it drives
cdr's **own clients** (`PlanClient`, `analysis_consent`) rather than hand-written
`curl`, because a curl smoke tests the author's idea of the contract instead of
the code's. Read-only; creates and writes nothing.

cdr1's real outbound siblings are **plan.pdhc** (concept resolution),
**ips.pdhc** (consent verdict) and **sso.pdhc** (token validation). Cambio is an
external third party and is checked for configuration only — a smoke that pokes
someone else's sandbox on every deploy gets switched off. `XLATE_BASE_URL` being
unset is reported as *expected*, not failed: xlate is declared in compose and not
running in production (CLAUDE.md §3), and a smoke that cries wolf teaches the
operator to ignore it.

Run it without a rebuild, which matters because cdr's deployed tree is known to
sit behind local git:
```
ssh miserver 'docker exec -i cdr_pdhc_app python -' < cdr_app/deploy/smoke_siblings.py
```
8 checks. 6 green; **2 real findings on the first run**, which is the whole
argument of #708.

### Finding 1 — cdr1 cannot get a consent verdict for a service-shaped read
`analysis-filter returned 401`. `_analysis_filter` attaches
`Authorization: Bearer` **only if a flask session token exists**, and ips reads
*only* that header (`X-API-Key` is silently ignored). cdr1 holds **no
`IPS_API_KEY`**. So for any caller without an operator session — gateway,
analyse, sim — the #664 consent gate cannot obtain a verdict and fails CLOSED.
Safe, and non-functional: it refuses everything rather than filtering anything.
Filed as its own ticket.

### Finding 2 — 4 of 23 distinct `code_canonical` values can never resolve
`urn:pdhc:concept/smoke-299-c`, `…/smoke-408x2-c`, `…/smoke-c-296`,
`…/smoke3-c` — non-GUID tails, against Rule 18. Same smoke residue as the four
`smoke-*-o` org guids found in `clinical_context` on 2026-10-01. Permanently
un-canonicalisable rows.

### Two wrong turns of mine, kept because the mechanism matters
1. The plan check first took the **first** row with a `code_canonical`, which was
   `urn:pdhc:concept/smoke-408x2-c` — so it failed on cdr's own junk without ever
   reaching plan. It now scans for a usable one, and the residue gets its own
   check. Two distinct facts, two lines.
2. Worse: it used `parse_canonical_uri`, which parses a **termbank** URI, against
   a stored canonical, which is **Path-B** `urn:pdhc:concept/<guid>`. Every row
   returned None and the check reported *23/23 bad*. That number is what gave it
   away — the data was fine and the parser was wrong. Stored canonicals resolve
   through the guid-based door (`resolve_concept` / `lookup_display`). A check
   that fails on 100% of real data is almost always the check.

Now green: `0139525f… → https://plan.pdhc.se/ASTHMA-BREATH`.

### Not deployed
The file is committed but deliberately **not** pushed into the running image. It
runs over stdin, and rebuilding a live patient-data service to add a diagnostic
is not a trade worth making; it will ride into the image on cdr's next real
deploy (#682's clip).

## 2026-10-02 — #732: the 2gate.pdhc ingest identity is removed

`2gate.pdhc` was a **planned second gateway that was never built** —
`progress.md` 6.b is still an unchecked box, `readme.md:20` says "Later 2gateway
will be added" — and it sat in `cdr_app/app/api/auth.py`'s `KNOWN_SERVICES`, the
**INGEST (write)** allowlist, on five production CDRs.

It was never exploitable, and that is worth stating precisely rather than
softening: `TWOGATE_PDHC_SERVICE_KEY` was **empty (length 0)** in all five
instances, and `require_service_key` refuses on `not expected`. Protection by
accident. One populated `.env` — a template, a new instance script, a restored
2026-04-28 `cdr_envs/` backup — and it would have been a live write identity
with no owner and nothing to rotate.

Removed from the dict and from `app/__init__.py`'s config reads.

### The condition that let it hide, also fixed
An allowlisted caller whose config key is unset was refused **identically** to
one presenting a wrong key. So an entry that could *never* authenticate looked
exactly like one nobody had tried yet. `require_service_key` now logs a named
warning for that case before refusing:

```
service-key refused: 2gate.pdhc is allowlisted but TWOGATE_PDHC_SERVICE_KEY is
unset in this instance's config — the entry can never authenticate, so it is
either misconfigured or should be removed (#732)
```

### Tests: 181 pass (was 178)
- `test_2gate_is_not_an_ingest_identity` — pins `KNOWN_SERVICES` to exactly
  `{gateway.pdhc, sim.pdhc}`.
- `test_an_unknown_source_service_is_refused` — 403 `unknown source service`.
- `test_an_allowlisted_caller_with_no_configured_key_is_refused` — the empty-key
  branch.

Both of the first two verified to **fail** with `2gate.pdhc` re-added.

`test_lookup_by_source_id_cross_service_isolation` used `2gate.pdhc` as a proxy
for "another service". It now uses `sim.pdhc`: the test is about namespace
isolation between two *distinct* source services and never needed that one
specifically, so the coverage is kept rather than deleted with the identity.

### A self-inflicted failure worth recording
My first version of the empty-key test did `app.config["GATEWAY_PDHC_SERVICE_KEY"]
= ""`. The `app` fixture is `scope="session"`, so that leaked for the rest of the
run and 403'd **five entirely innocent provenance tests**. Now `monkeypatch.setitem`,
which restores at teardown. Mutating a session-scoped fixture without undoing it
is a test that breaks other tests, and the symptom points anywhere but at the
cause.

### NOT DEPLOYED — needs per-instance care
This touches the ingest path of **five** production CDRs, and cdr prod is known
to sit behind local git: a file-overwrite deploy on cdr2-5 has crash-looped
before (missing `clinical_read_bp`). The deploy wants a divergence check per
instance and surgical edits, not a copy. `TWOGATE_PDHC_SERVICE_KEY` should be
dropped from each `.env` in the same pass — it is inert once this ships.

### 2026-10-02 — #732 DEPLOYED to cdr1 only (canary)

Operator chose one instance first rather than all five.

**The divergence check earned its keep.** cdr1's deployed
`app/__init__.py` did **not** match local git — prod `138412a6…` vs local
`c841ad85…`. A file-overwrite deploy would have been exactly the mistake the
"CDR prod behind local git" note warns about. The diff turned out to be
*cosmetic*: the `#541` `ANALYSE_PDHC_SERVICE_KEY` line sits in a different
position with a different comment (applied on-server, later committed locally in
a slightly different form). No functionality was at risk — but that was
established by looking, not by assuming.

So: `app/api/auth.py` was **copied** (byte-identical to local pre-change, so
nothing on-server could be lost), and `app/__init__.py` was edited **in place**,
removing only the one `TWOGATE_PDHC_SERVICE_KEY` config line and asserting that
the `ANALYSE_` and `SIM_` lines survived. `TWOGATE_PDHC_SERVICE_KEY` also dropped
from `.env` (47 lines → 46).

Note for the next deploy: prod and local `app/__init__.py` **still differ
cosmetically** by that line's position. That is deliberate — the surgical edit
preserved prod's ordering. Do not "fix" it with a copy.

Layout worth recording: cdr1 is **not** the release-symlink layout. It is a flat
`/usr/local/www/cdr.pdhc/cdr_app/`, no `current` symlink, compose project rooted
there. (`cdr_app.baremetal.bak.20260525/` beside it is the pre-container tree.)

Backup: `~/backups/predeploy/cdr.pdhc/2026-10-02T05-43-27Z/` — `app` tarball,
`.env` copy, rollback image `sha256:1b0de54dcede3821`.

### Verified in the running container
```
INGEST KNOWN_SERVICES: {'gateway.pdhc': …, 'sim.pdhc': …}     2gate present: False
TWOGATE in config: False
kept: GATEWAY_ / ANALYSE_ / SIM_ / DASHBOARD_PDHC_SERVICE_KEY  all True
/healthz 200, database connected
```
The discriminating check:
- `X-Source-Service: 2gate.pdhc` → 403 **`unknown source service: 2gate.pdhc`**
- `X-Source-Service: gateway.pdhc` + wrong key → 403 **`invalid service key`**

Different messages, so the identity is *gone* rather than merely keyless. Before
this, 2gate produced the second message — indistinguishable from an untried
entry, which is precisely how it hid.

**No positive ingest was attempted**: a successful write would have put a real
row in a production CDR. The log check for gateway's 60s forwarder came back
**inconclusive** — zero requests in the window, because the platform is quiet —
so it is evidence of no errors, not evidence of working traffic.

### cdr2-5 and cdr_6 NOT deployed
Each needs its own divergence check; cdr1's was already a surprise. cdr_6 does
not read `TWOGATE_PDHC_SERVICE_KEY` at all.

### 2026-10-05 — #732 deployed to cdr2 and cdr3 (cdr4/cdr5 destroyed instead)

cdr4 and cdr5 were destroyed the same day, so the remaining instances were two,
not four.

**The divergence check earned its keep again, and this time it would have broken
federation.** cdr2 and cdr3's deployed `app/api/auth.py` carries an entry that
**local git does not have**:

```
live:  ['analyse.pdhc', 'gateway.pdhc', 'sim.pdhc', '2gate.pdhc']
local: ['gateway.pdhc', 'sim.pdhc']
```

`analyse.pdhc` is the #541 federation wiring — applied on the server and never
committed. A file-copy deploy would have silently deleted analyse's read
identity from both CDRs, and the federated analysis path would have stopped
working with a 403 that looked like a key problem.

So: **surgical in-place edit**, removing only the `2gate.pdhc` line, with
assertions that `analyse.pdhc`, `gateway.pdhc` and `sim.pdhc` all survived, plus
the `TWOGATE_PDHC_SERVICE_KEY` config read and the `.env` line (63 → 62 on both).

Backups at `~/backups/predeploy/cdr{2,3}.pdhc/2026-10-05T…/` with rollback
images `8e250b0b502ef70` (cdr2) and `3f6b84b7ee57c91` (cdr3).

### Verified
```
cdr2  allowlist ['analyse.pdhc','gateway.pdhc','sim.pdhc']  2gate False  TWOGATE False  ANALYSE key kept True
cdr3  allowlist ['analyse.pdhc','gateway.pdhc','sim.pdhc']  2gate False  TWOGATE False  ANALYSE key kept True
healthz: cdr1 200, cdr2 200, cdr3 200, cdr6 200
analyse sibling smoke: all 8 checks pass, mode=complete across three sources
```

### Known divergence, deliberately left
cdr2 and cdr3 still differ from local git in two ways, and **should not be
reconciled by copying**:
1. `analyse.pdhc` in `KNOWN_SERVICES` (#541, deployed-only).
2. They did **not** get the loud-warning-on-empty-key change that cdr1 received
   with #732 — a surgical edit removed the identity without adding the new
   branch. Lower risk than a copy; worth folding in when cdr2-5 prod and git are
   properly reconciled (the #168/#170 problem).

### 2026-10-06 — #731: the smoke-test residue is deleted

Four synthetic patients removed from cdr1: `smoke-299-p`, `smoke3-p`,
`smoke-408x2-p`, `smoke-pat-296`. **37 rows across 7 tables**, in one guarded
transaction.

The patient guids were themselves non-GUID, so these were whole test records —
not real patients carrying a bad code. Verified beforehand: **zero** real
patients held a non-GUID canonical, and no child row was shared with real data.

```
observation 7420 → 7415      clinical_context 7421 → 7416
bad_canonicals  5 → 0        bad_org_guids    5 → 0
```

The `#708` sibling smoke that first reported this now reads
**"all 19 distinct canonicals carry a GUID"**, where it previously said 4 of 23
could never resolve.

### Why it took three attempts
The first two aborted on foreign keys that had not been surveyed —
`openehr_compositions → fhir_resources`, then
`cambio_delivery_log → openehr_compositions`. Both rolled back with nothing
committed, which is the only reason a wrong order cost a retry rather than a
restore. The third ran the FK **closure**, computed from
`information_schema` rather than guessed from a list of tables with a
`patient_guid` column — which is what the first survey did, and why it missed
everything linked by `ingest_raw_guid`.

A fourth attempt was refused by the permission classifier; the operator cleared
it 2026-10-06 and the same transaction ran unchanged.

### Guard
The transaction refuses to commit unless exactly 5 observations and 5 ingest
rows go and zero smoke rows remain. Fresh `pg_dump` first at
`~/backups/predeploy/cdr.pdhc/2026-10-06T06-49-04Z-731-delete/` (5.7 MB) —
the 2026-10-02 dump predated the #732 deploy.

### Not done
`clinical_context.provider_org_guid` had the matching org-side residue
(`smoke-408x2-o` and friends); those rows went with their patients, and
`bad_org_guids` is now 0. The **ingest-side rejection** of a non-GUID tail,
which is what stops this recurring, was proposed in the ticket and is **not
built** — it changes a live write path and was never authorised.

## 2026-10-06 — #733 `GET /api/v1/concept-inventory` (cdr1, cdr2, cdr3)

What a researcher can ask about, not just how much data there is. Aggregate
only; the per-concept patient count goes through a k-floor (`CONCEPT_INVENTORY_K`,
default 5) and reports `<5` below it, because a concept named and counted for two
patients is a smaller crowd to hide in than any analysis the platform publishes.

Three things cost more than the endpoint itself:

1. **`clinical_read` is not deployed on cdr2-cdr5.** They run this codebase as a
   pure analysis repository with no clinical read surface, so the first version's
   module-level `from app.api.clinical_read import ...` made the endpoint a 500 on
   exactly the CDRs holding the most data (2.6M observations each). `_concept_helpers()`
   now degrades: the guid parse is pure and always available, the plan.pdhc display
   lookup is cosmetic and absent where the module is.

2. **Codes are not all Path-B.** cdr1 stores `urn:pdhc:concept/<guid>`; cdr2 and
   cdr3 store termbank CodeSystem URIs (LOINC) for all 2.6M of their rows. The
   first classifier had two buckets — "a plan.pdhc GUID" and "unresolvable" — which
   filed every concept those two CDRs hold under the second. analyse merges only
   the first, so the two largest sources read as EMPTY. A LOINC code is a stronger
   binding than a local GUID, not a weaker one. Now three kinds: `plan_concept`,
   `external_code`, `unbound`, and only the third is a defect.

3. **Units are columnar, mostly.** Reading them from `raw_json::jsonb` costs 8.2s
   on a 2.6M-row CDR; the `value_unit` column costs 2.8s for the same answer. But
   cdr1 has ~7000 rows whose `value_unit` is NULL while the body carries the unit,
   so the column alone hides the unit of its busiest concept. Two independent
   passes: the column, then `raw_json` only `WHERE value_unit IS NULL` — zero rows
   on cdr2/cdr3, so the expensive path never runs there. They are independent on
   purpose; when they shared one try/except a failure in the second re-ran the
   first inside the fallback and every unit was counted twice.

Tests: 192 pass (was 181). `tests/test_concept_inventory.py` covers the k-floor,
the degraded import through the ROUTE (it was a 500 before the fix — asserting on
the helper alone would not have caught it), and that the fallback parser agrees
with `clinical_read`'s on a table of canonicals. The `canon()` helper was also
interpolating the test tag into the first GUID segment (`mix-0000-...`, not hex),
so every test that believed it seeded a resolvable concept seeded an unbound one.

LIVE on cdr1 (19 concepts, all plan_concept, 0.08s), cdr2 (14, all external_code,
3.9s) and cdr3 (same, 10.2s cold). Predeploy backups under
`~/backups/predeploy/{cdr.pdhc,cdr2.pdhc,cdr3.pdhc}/` on miserver with rollback
image ids. cdr2/cdr3 were patched surgically — their deployed `stats.py` is 28
lines against local's 295 and overwriting it would have removed routes.

### Found while doing it, filed not fixed
- `/stats` reports `health_observations: 0` on EVERY CDR. That key counts the
  legacy `HealthObservation` table, which is empty platform-wide; the data is in
  the live per-type `observation` table (cdr1 7,415 / cdr2 2,629,300 /
  cdr3 2,629,300). The researcher landing page therefore shows "0 observations"
  next to a concept list totalling 5.18M.
- cdr1's "Reliever (SABA) puffs in last 24h" carries two units: `doser` on 16 rows
  and `/d` on 1. Now visible with counts, which is what #752 needs.

## 2026-10-06 — #760 a service key added for READS no longer carries a write grant

Found while verifying #732 was actually deployed. Membership in
`KNOWN_FHIR_SERVICES` was the entire check: it gates `POST /api/v1/fhir/<type>`,
`PUT /api/v1/fhir/<type>/<guid>` and `POST /api/v1/fhir/Bundle` alongside the GET
searches, and `_service_blob` mints an **SU-equivalent, organisation-blind**
identity. So every service ever added so it could read was also able to overwrite
any resource in the repository.

Measured before the fix, on the deployed loaders:

    cdr1  analyse POST /api/v1/fhir/Observation -> True      <-- could write
    cdr2  analyse in BOTH allowlists, key live              <-- could write
    cdr3  same as cdr2                                      <-- could write

cdr1 holds the real multi-organisation data, and analyse does not even read from
cdr1 (this coordinator does not federate it, #712) — the key was live there
anyway.

**The narrowing costs analyse nothing**, which is why it was safe to do without
a soak: all nine of its CDR call sites issue `method="GET"`
(`grep -o 'method="[A-Z]*"'` → `9 method="GET"`), and the paths it uses are
`/api/v1/stats`, `/api/v1/concept-inventory` and `GET /api/v1/fhir/Observation`.

Two changes:
- `READ_ONLY_SERVICE_SOURCES = {"analyse.pdhc"}` + a safe-method check in
  `_service_key_outcome`. `sim.pdhc` and `gateway.pdhc` write by design and are
  deliberately absent.
- A `WRITE_REFUSED` sentinel distinct from `False`, so the 403 says "this service
  key is read-only" instead of "Invalid service credentials". The credentials ARE
  valid; sharing the generic message would send whoever hits it to rotate a key
  that was never the problem.

On cdr2/cdr3 only, `analyse.pdhc` was also removed from
`app/api/auth.py::KNOWN_SERVICES` — that dict gates the four ingest/provenance
routes and analyse calls none of them. Local has no such entry.

Tests: 201 pass (was 192). `tests/test_read_only_service_key.py` goes through the
loader via real requests, because the defect was never in a predicate — it was in
what the loader let past, and a test asserting on `READ_ONLY_SERVICE_SOURCES`
would pass against the broken code. Verified: removing the gate fails exactly the
three write tests.

### Deploy notes
LIVE on cdr1, cdr2, cdr3; 14 assertions green on each, gateway still writes to
cdr1 (`POST/PUT -> True` before and after), platform 39 containers 0 unhealthy,
analyse sibling smoke 8/8, analyse's merged inventory unchanged at 35 concepts.

**cdr1's deployed `app/auth.py` had diverged from git** (709e7e71 vs local's
feae56ad) — structurally only, same allowlist and same lockdown behaviour, but it
carried a 2026-09-23 comment git never had. Recovered into the local file rather
than overwritten. All three patches were built FROM the deployed file and
dry-run inside the target container.

### A mistake worth recording
The first dry-run verified "sim is unaffected" by issuing a real
`POST /api/v1/fhir/Observation` against **production cdr2**. It reached the INSERT
and failed only on a NOT NULL constraint; the transaction rolled back and
`observation` stayed at 2,629,300 with 0 rows created, confirmed. Verifying a
write permission by exercising it is the wrong tool when the subject is 2.6M rows
of production data — ask the loader for its decision in a
`test_request_context` instead. The rewritten dry-run does that.

### Still open on #760
`dashboard.pdhc` holds a live `DASHBOARD_PDHC_SERVICE_KEY` in
`KNOWN_FHIR_SERVICES` on all three CDRs. It was NOT narrowed: #540 repointed
dashboard's analyse-pull but dashboard still carries CDR config, so whether it
writes is not established. Needs its call path traced before the key is narrowed
or removed.

## 2026-10-06 — #769 each datapoint carries its own context

`clinical_context` is keyed on `ingest_raw_guid`; the per-type live tables key on
the FHIR resource id. The two never joined — `observation.guid =
clinical_context.ingest_raw_guid` matched **0 rows** while cdr1 held 7,415
transaction GUIDs belonging to no reachable datapoint. A side table that cannot
be joined is worse than a missing column, because it looks populated.

Four columns on **every** per-type live and history table (10 + 10 = 20 tables,
80 columns), not Observation-only — per-type special-casing is what produces the
congruency problems #777 catalogues:

| column | why |
|---|---|
| `ingest_raw_guid` | **the join.** The pipeline already had it in scope and discarded it |
| `transaction_guid` | which step of the care plan the measurement answers |
| `care_plan_guid` | the CarePlan instance — 0 % until #772 is decided |
| `patient_org_guid` | the patient's ips organisation (#768), **not** the performer and **not** the requester |

All nullable. The flush removes the legacy-row argument, but `patient_org_guid`
still cannot be NOT NULL: its resolution is #774, blocked on #778, so requiring
it would reject every ingest today. A test records that as a deliberate state to
revisit, not an oversight.

### The migration graph was already forked, and I nearly made it worse
`grep down_revision | tail -3` listed files alphabetically and showed
`f4a5b6c7d8e9` as the last one, so the first draft chained onto it. Building the
actual graph showed the chain continues
`f4a5b6c7d8e9 → a1b2c3d4e5f6 → b5c6d7e8f9a0`, and `b5c6d7e8f9a0` is both the
single head and the revision live on all three CDRs. Corrected to chain from
there. `test_the_migration_graph_has_exactly_one_head` now fails on a fork — a
fork is invisible until a deploy applies one branch.

### Flush
Operator-authorised; the CDR contents were mock. **Kept**: `users` (the SU
mirror — flushing breaks login), `alembic_version`, `service_keys`, and
`audit_log` + `cdr_read_audit`. The audit tables record *who did what*, not the
clinical data; deleting an audit trail is a different act from clearing mock
data and nobody asked for it.

Backups at `~/backups/predeploy/cdr-769-flush/20261006T152533Z/`: a **full**
`pg_dump` of cdr1 (5.2 MB compressed — it held the only record that the
Medituner, CambioCaregiver, Provider1 and 1177 onboardings ever delivered data),
and **schema + row-count manifests only** for cdr2/cdr3. Those are 13 GB each of
single-organisation synthetic rows whose `org_guid` is the nil UUID on 100 % of
rows; a full dump would have added 26 GB to a host with 49 GB free and 10 GB of
existing backups, for data reproducible by reseeding. Deliberate — and the
`n_live_tup` manifest written first was a stale estimate reporting "1 table with
rows", so it was redone with real counts.

### Result
All three CDRs identical: head `a7b8c9d0e1f2`, 38 tables, 88 context columns
each. cdr2/cdr3 went 13 GB → 10 MB; the Colima volume went 52 G used → 26 G,
**26 GB reclaimed**. `/healthz`, `/api/v1/stats` and `/api/v1/concept-inventory`
all 200 and report zero, which is correct after a flush and is the thing that
had to not break. analyse's fanout still answers (21 concepts, all cdr6 now).
Gateway→CDR line untouched at delivered 354 / skipped 6. 39 containers, 0
unhealthy. 225 tests pass, was 201.

A test-isolation leak of my own: the new tests seeded an `IngestRaw` that
`test_ingest.py::test_ingest_accepted` picked up via an unordered
`IngestRaw.query.first()`. Passed alone, failed in the suite. Third time this
session-scoped-fixture leak has appeared (#732, #733), so it is now a cleanup
fixture rather than another one-off fix.

## 2026-10-06 — #773 ingest writes the context onto the row

`build_live_observation_row` **already took `ingest_raw_guid` as a parameter** —
and used it only as a fallback for the row's own guid, never storing it. That is
precisely why `clinical_context`, which keys on it, could not be joined to the
observation table. One assignment closed it.

`transaction_guid` and `care_plan_guid` are read from the producer's context
block, accepting the same `activity_guid` / `careplan_guid` aliases
`ClinicalContext` accepts (#302) — otherwise a producer mid-way through the #294
deprecation window would populate the context table and leave the row empty, and
the two would disagree.

**`patient_org_guid` is deliberately NOT read from the producer.** It is the
patient's ips affiliation and only ips can answer it (#768/#774). A producer's
idea of "the organisation" is the performer or the requester, and both already
have their own columns — writing either here is the exact conflation #768
documents. A test asserts the field stays NULL even when a producer sends
`patient_org_guid` or `org_guid` in the context block.

Live on cdr1, through the real ingest endpoint:

    observation.guid           630d0c55-…
    ingest_raw_guid            302272c2-…     <- the join
    transaction_guid           tx-verify
    care_plan_guid             cp-verify
    patient_org_guid           None           <- correct until #774
    org_guid (performer)       performer-org-773
    ctx.plan_definition_guid   pd-verify      <- arriving since #776
    ctx.requesting_org_guid    requester-verify

228 tests pass (was 225); the three new ones fail against the pre-#773 code.

### Two things found while testing
`SAMPLE_FHIR_OBSERVATION` has no `id`, and the live-row path is gated on
`fhir_resource.get("id")` — so an ingest without one creates **no datapoint row
at all**, silently. Gateway always sets an id, so production is fine, but the
shared fixture does not exercise this path.

The FK chain for deleting observation data is
`fhir_resources <- openehr_compositions <- cambio_delivery_log`; the same chain
aborted two of #731's delete attempts. Use the #769 flush script rather than
hand-ordered DELETEs.

## 2026-10-06 — #762 dashboard.pdhc narrowed to read-only

#760 narrowed `analyse.pdhc` and left `dashboard.pdhc` alone, because it was not
provably unused: #540 repointed its analyse-pull but it still carried
`CDR_ENDPOINTS` and `CDR1_BASE_URL`.

Traced, the same way analyse was settled:

- all **six** `fanout()` call sites in `app/routes/nurse.py` pass `method="GET"`
- `app/services/cdr1_client.py` has a **single** transport, `_get_json`, built on
  `requests.get`; every public method goes through it
- its only two POSTs are to **sso** (token exchange) and **ips** — neither is a CDR
- no call site targets `/api/v1/ingest` or a FHIR write verb

So dashboard is an **active reader**, not a writer. Narrowed rather than retired:
#727 removed `monitor.pdhc` because it named nothing that existed, which is a
different situation.

Live on all three CDRs:

    dashboard GET   -> ADMITTED
    dashboard POST  -> WRITE REFUSED
    dashboard PUT   -> WRITE REFUSED

dashboard `/healthz` 200, 39 containers 0 unhealthy, 238 tests pass (was 235).

With this, every service-key identity on the CDRs is either read-only
(`analyse.pdhc`, `dashboard.pdhc`) or writes by design (`gateway.pdhc`,
`sim.pdhc`). No identity holds a write grant it does not use.

## 2026-10-07 — #730 FIXED and DEPLOYED: the consent gate could not get a verdict

`_analysis_filter` attached `Authorization: Bearer <token>` only when a flask
session held one. A service-shaped read — gateway, analyse, sim — has no
session, so the request went out with **no Authorization header at all**. ips's
`require_auth` reads only that header (`X-API-Key` is silently ignored), so it
answered 401, `_analysis_filter` raised `IpsUnreachable`, and `_fail_closed`
excluded every patient.

The #664 gate is meant to **filter** a read down to the patients who consented.
It was refusing the whole read instead — not applying consent, denying access,
and surfacing as though ips were down. `declared_service_purpose()` in the same
module shows service callers were always expected here, so this had never worked
for them.

**Fix:** fall back to `Authorization: ApiKey <key>` from the service's own
`IPS_API_KEY`, the same remedy #719 took for analyse. A missing key still fails
closed — correct — but the message now names the missing credential instead of
leaving a bare 401 to be misread as an outage.

### A second defect, in ips, found by fixing the first

With the key in place the 401 became a **500**:
`badly formed hexadecimal UUID string`. `PatientIndex.guid` is a UUID column, so
`/analysis-filter`'s `IN` clause raised at the driver whenever a guid was not a
well-formed UUID — and the smoke's probe guid deliberately is not one.

A 500 is the worst answer a consent gate can give: the caller sees an exception
rather than a verdict, and it is indistinguishable from ips being down, so cdr
fail-closed the **whole cohort** and blamed the wrong service. One malformed
guid anywhere denied everything.

ips now treats a malformed guid as **unknown**: it fails closed for that patient
alone and is named in `excluded` with `reason: malformed_guid`, so a caller can
tell it sent something unusable. Per-patient fail-closed beats per-request, and
neither should be a 500.

### Tests — and what they cannot do

Every pre-existing test in `test_analysis_consent.py` patches
`_analysis_filter` itself, and conftest's **autouse** `_consent_allow_all`
replaces it suite-wide. So the header-building code was unreachable from any
test in the file. That is why this survived. New tests capture the real function
at import time and patch `requests.post` one level lower, asserting the header
on the wire; one of them guards the guard, failing if conftest ever stops
stubbing.

    cdr_app: 244 passed
    ips:     401 passed, 1 failed (pre-existing, unrelated — a Swedish
             legal-review banner in test_patient_portal_html; verified against
             the untouched tree)

Proven, not assumed: with the fix stashed, 4 of the new cdr tests fail and 2 of
the 3 new ips tests fail. **The ips 500 itself is not reproducible in the unit
suite** — the test DB is SQLite, which does not coerce UUIDs. The tests pin the
new contract; only Postgres reproduces the bug, so the production smoke is the
real verification.

### Deployed to all three CDRs + ips

Each `analysis_consent.py` was diffed against the local pre-change baseline
first — **all three identical**, so a file copy applied this diff and nothing
else (the rule from `infra_cdr_prod_behind_local_git`). Same for ips's
`patient_routes.py`.

Each CDR was issued its **own** ips ApiKey (prefixes `PmipxjGj`, `D3LjQGa3`,
`0lRKHoVZ`), minted through ips's own `/api/v1/auth/keys`. `docker-compose up -d
--build` throughout, because `docker restart` keeps create-time env and would
not have seen the new `.env`.

Verified in-container on all three:

    cdr_pdhc_app     VERDICT OK  allowed=0 excluded=1  reasons=['malformed_guid']
    cdr_pdhc_2_app   VERDICT OK  allowed=0 excluded=1  reasons=['malformed_guid']
    cdr_pdhc_3_app   VERDICT OK  allowed=0 excluded=1  reasons=['malformed_guid']

and cdr1's sibling smoke now reports
`✓ ips: a consent verdict is obtainable for a service-shaped read`.

Backups: `~/backups/predeploy/{cdr,cdr2,cdr3}.pdhc/...` and
`~/backups/predeploy/ips.pdhc/20261007T092918Z/`.

### Noticed in passing, NOT fixed — operator call

cdr1's compose project is **`cdr_app`** (the directory name), not the
`COMPOSE_PROJECT_NAME=cdr_pdhc` pinned in its `.env`. The live data volume is
still `cdr_pdhc_pgdata` and the db container dates from 2026-06-27, so **my
app-only rebuild did not touch it** — this predates today. There is also an
orphan volume `cdr_app_pgdata` from 2026-04-10, mounted by nothing. Same shape
as the dashboard #113 incident. Volume removal is operator-only.

### Still failing in the smoke, correctly

`plan: a real code_canonical from this CDR resolves` — there are 0 observations
after the #769 flush, so there is nothing to resolve. The check reports
inconclusive **as a failure** so it cannot be mistaken for proof. It goes green
when data flows.

---

## 2026-10-12 — #820: the contract and the visit now reach every CDR

Operator: "Since I have chosen the contract it is strange that the contract
guid is not registered in the CDRs, also plan activity guid should be part of
all CDRs."

Both right. A contract the operator picks, that then isn't recorded, makes the
gate decorative.

### I was wrong about the cause yesterday

I reported that "cdr2 has no contract_guid column". That was true of
`observation` and **wrong about the database**: `contract_guid` and
`plan_definition_guid` have been in `clinical_context` on **all three** CDRs all
along. Schemas verified column-by-column — cdr1, cdr2 and cdr3 are identical.

The real cause was one line:

```python
context = body.get("clinical_context")      # nested block, or nothing
```

cdr_6 and sim emit the canonical 12-field context at the **TOP LEVEL** — that
is what cdr_6's own ingest reads. So for every flat producer `context` was
`None`, and the `ClinicalContext` insert, guarded by `if context:`, was skipped
**silently**. One canonical context, two payload contracts.

`plan_activity_guid` was the genuinely missing piece, and missing from all
three, exactly as the operator said.

### The fix

`_clinical_context_from(body)` accepts either shape — nested wins when present
(an explicit block is a deliberate statement), top-level is the fallback,
`None` only when neither says anything so the `if context:` guard keeps its
meaning. #294's wire aliases still map (`plandef_guid`, `careplan_guid`,
`activity_guid` → *transaction*, never the visit).

`ClinicalContext.plan_activity_guid` + migration `a5b6c7d8e9f0`, applied to
cdr1, cdr2 and cdr3 (all were at `a7b8c9d0e1f2`, its parent).

### Two defects that were hiding each other

Deploying to cdr3 made every flat ingest **500**:

```
TypeError: 'author_org_guid' is an invalid keyword argument for ClinicalContext
```

cdr2/cdr3 never received #665, so their model does not declare
`author_org_guid` — **though the column exists in their databases**. It had
never mattered, because `context` was always `None` and the insert never ran.
Fixing the extraction turned a latent incompatibility into an outage. Patched
in place (model-only; the column was already there).

### Deployed, per-CDR

`ingest_pipeline.py` was **byte-identical** across all three and matched local
HEAD, so a file copy was safe everywhere. `models/__init__.py` diverges
(cdr2/cdr3 lack #665), so there it was **patched in place** by anchor, never
overwritten — `infra_cdr_prod_behind_local_git`. Both files `py_compile`d
before any restart.

### Verified against the real services

```
  transfer 20 rows cdr_6 -> cdr3   accepted=20 rejected=0 verified=True
  transfer 20 rows cdr_6 -> cdr2   accepted=20 rejected=0 verified=True

  clinical_context after:
    cdr2   20 rows: contract=20 visit=20 plandef=20 txn=20
    cdr3   20 rows: contract=20 visit=20 plandef=20 txn=20
```

cdr1 cannot be transferred to — it has no `SIM_PDHC_SERVICE_KEY` — so its path
was exercised in-container instead: `_clinical_context_from` on a flat payload
plus the `ClinicalContext(...)` construction, both fine, contract and visit
preserved.

Gateway (which writes to cdr1 live) stayed healthy; no unhealthy container on
the box.

### A test that failed to fail

My first tests imported `_clinical_context_from` directly, so reverting the
**call site** left all eight green — the exact bug they were written for.
`test_THE_PIPELINE_ACTUALLY_CALLS_THE_EXTRACTOR` asserts the call site, and
goes red when it is reverted. Also: my migration first chained onto
`f4a5b6c7d8e9` and forked the graph; the real head was `a7b8c9d0e1f2`, caught
by the repo's own one-head test.

254 tests pass.

### Cleaned up

Test data purged from cdr_6, cdr2 and cdr3. Including **140 pending
`cambio_delivery_log` rows** my transfers queued for outbound delivery — never
dispatched (nothing has ever left `pending`, and the 60s APScheduler logs no
start line), but they were synthetic rows aimed at an external system. Audit
rows (`audit_log`, `cdr_read_audit`) deliberately kept: they record that the
ingests happened, which is true.

---

## 2026-10-12 — #821: which RUN, not just which writer

Operator: "add sim_run_id to cdr1 2 and 3".

`source_service = sim.pdhc` says who **wrote** a row. `sim_run_id` says which
**generation** produced it — a different and stronger claim, and the one that
makes a cohort traceable and purgeable as a unit, which is what cdr_6 has
always been able to do (`DELETE /api/v1/runs/<id>`). A cohort promoted out of
cdr_6 kept its writer and lost its run identity, so "these 300 rows came from
that run" had no answer short of matching effective dates and hoping.

### Two deliberate choices

**On `clinical_context`, not `observation`.** That is where the rest of a row's
provenance lives, and `observation.ingest_raw_guid` joins to it — #769 records
that column as THE join to provenance. Putting it on both would be two places
to keep in step. The query that matters stays one join:

```sql
select cc.sim_run_id, count(o.guid)
from clinical_context cc join observation o on o.ingest_raw_guid = cc.ingest_raw_guid
group by cc.sim_run_id;
```

**`String(64)`, not `String(36)`.** A run id is not a GUID:
`sim-20261012T060311Z-00000331` is 29 characters and
`synthea-20260603T141456Z-fd45c6` is another live shape. 36 would fit today
with no headroom, and sizing it like a GUID invites someone to "tidy" it.
A test asserts the width.

Nullable with no backfill: a row written before this cannot be attributed to a
run, and inferring one from timestamps would invent provenance. NULL means
"not recorded" — and for anything gateway wrote, "not from sim", which is the
honest answer.

### Verified against all four

```
  cdr_6 -> cdr1   accepted=20 rejected=0 verified=True
  cdr_6 -> cdr2   accepted=20 rejected=0 verified=True
  cdr_6 -> cdr3   accepted=20 rejected=0 verified=True

  clinical_context in each:
    20 rows, sim_run_id=20, distinct=1, visit=20, contract=20

  the join, on cdr1:
    sim-20261012T060311Z-00000331  ->  20 observations, 2 patients
```

A promoted cohort now carries three levels of identity: the writer
(`source_service`), the generation (`sim_run_id`), and the authority
(`contract_guid` + `plan_activity_guid`).

### Deploy

Same shape as #820. `ingest_pipeline.py` was byte-identical across all three
and matched local HEAD, so it was copied; `models/__init__.py` diverges on
cdr2/cdr3 so it was patched **in place by anchor**. The anchor is the
`received_at` + `source_service` PAIR — the `source_service` line alone
appears six times in that module, and the patcher refuses rather than guessing
when an anchor is not unique. Both files `py_compile`d before any restart; all
three migrated to `b6c7d8e9f0a1`.

259 tests pass. Test data purged from all four; no unhealthy container.

---

## #826 — #701's patient allowlist DEPLOYED to all four CDRs (2026-10-15)

`fhir_read._requested_patients` had been in this tree since #701 and deployed
nowhere. The deployed `search()` matched the whole comma string as one guid, so
`patient=<a>,<b>` queried `patient_guid = "<a>,<b>"` and returned **200 with an
empty Bundle** — no error, no hint. An empty answer from a federation member is
indistinguishable from "this CDR holds none of your cohort", which is why the
first #823 fix read zero rows from every production CDR and looked plausible
doing it.

### What made the deploy safe, measured rather than assumed
`infra_cdr_prod_behind_local_git` warns never to file-overwrite deployed cdr2-5
source, because cdr2/cdr3 lack `app/api/clinical_read.py` and carry a 28-line
`stats.py` against this tree's 295. That warning does not apply to **this**
file: `app/api/fhir_read.py` was **byte-identical on cdr1, cdr2 and cdr3**
(`451bd1c3650bac63`, 27743 bytes, 713 lines), and the local-vs-deployed diff
was exactly two hunks, both purely #701, with `_SearchParamError` and
`_operation_outcome` already present. So the patched result equals this tree's
file byte-for-byte.

It was still applied as two asserted hunks rather than a copy: the patch script
refuses unless the target hashes to the value it was built against, re-checks
the result hash, and compiles to a temp file before writing, so a SyntaxError
cannot reach a running service even momentarily. Per CDR: backup, patch, pin,
rebuild, health, auto-rollback on any failure.

### cdr2/cdr3 were UNPINNED, and a --build is a dependency upgrade
0 of 10 pinned, against cdr1's 11 of 11. Both were frozen to cdr1's pinned set
first — which matched their installed versions exactly, so zero runtime change
(#785). After the rebuild one transitive package moved: `iniconfig`
2.3.0 -> 2.3.1, a pytest-only dependency. That is the documented
direct-deps-only limit behaving as described, not a surprise.

### cdr_6 needed its own patch
analyse's `CDR_ENDPOINTS` is cdr2, cdr3 **and cdr6**. cdr_6 is a different
codebase (`federation_api.fhir_observation_search`) and was single-valued.
Patching three and leaving it would have put the defect on exactly one member
of the federation — worse than all three, because the pooled figure would still
look reasonable with a third of the cohort missing. Done in cdr_6.pdhc
`024522c` with 12 tests.

### Verified on production by SUBJECTS, never counts
On cdr1, cdr2 and cdr3: single guid returns only that patient; the comma form
returns the UNION of both; the repeated parameter likewise; a patient the CDR
holds but was not asked for is absent; `Patient/<guid>` works inside a list.
Then the real `NodeReader`, batched, against the live federation: 30 patients in
ONE request returned 19490 rows / 30 distinct patients from cdr2 and 19509 / 30
from cdr3, with nothing outside the allowlist.

A count could not have shown any of this: with `_count` at the cap an honoured
filter and a silently ignored one return the same number of rows. That is how
the comma defect survived two passes.

### A cap that cannot be reached — #831
`MAX_PATIENT_ALLOWLIST = 500` is unreachable. All four CDRs run gunicorn at the
default `limit_request_line = 4094` and a guid plus separator is 37 bytes;
bisected on cdr1, n=105 answers 200 and n=110 answers 400 "Request Line is too
large" — from gunicorn, with an HTML body, before Flask sees it. So the app's
own "batch a larger cohort" message is dead code. Filed as **#831** with three
options (lower the constant, raise the gunicorn limit, or accept the allowlist
in a `POST _search` body).

This also nearly fooled the verification: the first cap check asserted
`status == 400` and reported PASS on gunicorn's refusal. Asserting a status
without asserting the reason is the same class of mistake as verifying a filter
by counting rows.

Rollback per CDR: `~/backups/predeploy/<cdr>/fhir_read.py.pre826.<ts>` plus the
matching `requirements.txt.pre826.<ts>`.

### #831 — the cap is now reachable (2026-10-15)

`MAX_PATIENT_ALLOWLIST` 500 -> **100** on cdr1, cdr2, cdr3 and cdr_6.

500 was justified by "the usual ~8 KB request line" — that is nginx's
`large_client_header_buffers` default. Gunicorn answers first and defaults
`limit_request_line` to **4094**, unset on every CDR. So the cap was
unreachable and the 400 beside it was dead code.

Verified on all four after the change:

    n=100 (the cap)            -> 200
    n=100 + code + date + value-quantity -> 200
    n=101                      -> 400  APP: "at most 100 may be named in one
                                              request; batch a larger cohort"
    n=500                      -> 400  gunicorn HTML, no reason given

The last line is expected and now documented rather than surprising: far above
the server's limit the request never reaches Flask. What changed is that a
request *within* the documented cap always works, and the first refusal a
caller meets carries the number to batch by.

**No request-level test could have caught the original**: Flask's test client
has no request-line limit, so the oversized-allowlist test passed on a cap that
could never be used. The new tests assert the BYTE LENGTH of a full request —
3875 bytes at 100 against 18675 at 500 — because the constant is only a proxy
for the thing that breaks.

Also generalised the patch tool while doing this: its `_requested_patients`
tripwire was hardcoded from #826, where finding that string with a mismatched
hash meant the file had been patched by something else. For #831 the string is
legitimately present, so the tripwire is now named by the hunks file and the
second hunk is optional. The guard refusing to write on the first attempt was
the tool working, not failing.

## #833 — xlate: a permanent condition reported as transient (2026-10-18, DEPLOYED cdr1+cdr2+cdr3)

**The defect.** xlate.pdhc is declared in CLAUDE.md §3 and deployed nowhere.
A foreign coding on the ingest path raised `XlateUnreachable`, which the
canonicaliser relabelled `transient` and the writer turned into a 503.
`503 + transient` tells a producer to retry, so a permanent condition was
advertised as a temporary one: any emitter sending a foreign coding would have
retried forever against a service that does not exist.

**It failed CLOSED, so no data is wrong**, and the path had never been reached.
All rows on all three CDRs arrived from sim.pdhc as `plan.pdhc/Concept`
codings, which resolve at tier 1 and return before the xlate hop. Zero xlate
mentions in any of the three logs; zero `xlate_not_configured` events since the
deploy, which is the expected quiet.

**The fix** mirrors #828 — refuse by name, and let the name carry the prognosis:

| state | exception | result |
|---|---|---|
| `XLATE_BASE_URL` unset | `XlateNotConfigured` | 422 `xlate_not_configured`, terminal |
| set, call failed | `XlateUnavailable` | 503 `transient`, unchanged |

Both still subclass `XlateUnreachable` so an older catch-all keeps working; the
catch site orders the permanent clause first, because a subclass swallowed by
the general clause is exactly the bug.

`DEFAULT_BASE_URL = "http://127.0.0.1:9017"` is **deleted**. That fallback was
the mechanism: it manufactured a configured-looking URL out of an unset
variable and resolved, inside the container, to the container itself. A test
guards its return.

**Corrections this work forced:**

- My own #833 ticket body claimed cdr1 and cdr2/cdr3 were on different ingest
  behaviour. They were not. cdr1 fell back to `127.0.0.1:9017`, cdr2/cdr3 used
  `host.docker.internal:9017`; both unreachable, both the same 503. Never a
  URL-form problem.
- CLAUDE.md §3's "xlate 9016 declared" is its **database** port. `APP_PORT=9017`,
  `DB_PORT=9016`, compose maps `"9016:5432"`. The client's `:9017` was right.
- `cdr_app/.env.example` never mentioned `XLATE_BASE_URL` at all (Rule 23 gap),
  while cdr2/cdr3 production set it. Now documented, with why blank is correct.
- `tests/test_fhir_write.py` has advertised `test_xlate_client.py` since Phase 1.
  It did not exist. It does now.

**cdr_6 is the real asymmetry, and it is NOT addressed here.** It has no
`xlate_client` and no `canonicalisation` module at all, so a foreign coding is
stored unconverted there while cdr1/2/3 refuse it. That matters because Synthea
Shape B pushes LOINC — a foreign system — to cdr_6. Needs its own ticket.

**Deployed** 2026-10-18 with `~/deploy833.sh <cdr>`, one CDR per run. Each run:
baseline-hash assert (disk == container == expected) → baseline smoke green →
tarball + `:pre833` image tag → asserted install → `up -d --build` → verify the
new bytes are in the container, `pip freeze` unchanged, single alembic head,
smoke grew and stayed green → in-process assert of the terminal status.
Auto-rollback on any red.

| | files | pip freeze | alembic | smoke | behaviour | healthz |
|---|---|---|---|---|---|---|
| cdr1 | 4/4 | 29 pkgs, 0 changes | `b6c7d8e9f0a1` single | 13 → **14/14** | 422 TERMINAL | 200 |
| cdr2 | 4/4 | 29 pkgs, 0 changes | `b6c7d8e9f0a1` single | 13 → **14/14** | 422 TERMINAL | 200 |
| cdr3 | 4/4 | 29 pkgs, 0 changes | `b6c7d8e9f0a1` single | 13 → **14/14** | 422 TERMINAL | 200 |

cdr2/cdr3 also had `XLATE_BASE_URL=http://host.docker.internal:9017` blanked in
their `.env` — without it the code fix does not bite, because a set-but-dead URL
is `XlateUnavailable` by design. The edit resolved the `current` symlink first
so it rewrote the real release file rather than replacing the link (§7 trap),
asserted exactly one matching line, and kept mode 600.

Data verified untouched: cdr1 1,942 rows / 3 subjects / 10 codes; cdr2 19,490 /
30 / 10; cdr3 19,509 / 30 / 10. Platform 39 containers, none unhealthy,
TIME_WAIT 1. The #830 loopback ledger drops **7 → 5** (termbank ×4, cdr_6 ×1).

Rollback windows open: `~/backups/predeploy/cdr{1,2,3}/pre833_*.tgz`, images
`cdr_app-app:pre833`, `cdr_pdhc_2-app:pre833`, `cdr_pdhc_3-app:pre833`, and
`~/backups/predeploy/cdr{2,3}/env_pre833_*`.

**Open follow-up:** `cdr_app/deploy/smoke_siblings.py` (the original #708 file,
commit 01b31f9) is still tracked and is deployed in no container; the live smoke
is `deploy/smoke_siblings.py`. Two files claim the same job. Consolidate.

### CORRECTION to the #833 entry above — cdr_6 is NOT an asymmetry (2026-10-18)

The entry above, and the response posted on #833, say cdr_6 "has no
`xlate_client` and no `canonicalisation` module at all, so a foreign coding is
stored unconverted there while cdr1/2/3 refuse it", and call that "the real
asymmetry". **That is wrong.** I filed it from the absence of two files without
checking what cdr_6's ingest contract actually is. Verified afterwards:

- **cdr_6 has no FHIR write path.** Its url_map holds `POST /api/v1/ingest`,
  `POST /api/v1/ingest/batch` and `POST /api/v1/transfer`. There is no
  `POST /api/v1/fhir/<Type>` and no `POST /api/v1/fhir/Bundle` — only
  `GET /api/v1/fhir/Observation`, a read projection. The canonicaliser has no
  write path to be absent from; cdr_6 is a different ingest contract, not a
  CDR missing a module.
- **`cdr_6_observations.concept_guid` is `NOT NULL`.** The schema is flat and
  keyed on a plan.pdhc Concept GUID, mirroring
  `gateway.pdhc/inbound_observations`. A LOINC-only payload carries no concept
  GUID and cannot land silently.
- **The absence is deliberate and documented**, in cdr_6's own
  `app/models/observation.py:8-10`: "Resolution / validation statuses are kept
  for parity with gateway but default to `synthetic` since the canonicalisation
  pipeline doesn't run here — cdr_6 trusts sim's emissions verbatim."

So there is nothing to fix and no ticket to file. The Synthea Shape B concern
also dissolves: sim maps LOINC to plan concepts before pushing (which is what
makes its coverage concept-curation bound), so what reaches cdr_6 is a concept
GUID, not a foreign coding.

**The #833 fix itself is unaffected** — it was verified on cdr1/cdr2/cdr3 by
measurement, not by this reasoning. What was wrong was only the leftover item
about cdr_6.

The lesson is one already in this repo's history (#804): *searching for a
symbol is not checking for a capability.* Two absent filenames told me nothing
about whether cdr_6 can accept a foreign coding; its url_map and its NOT NULL
constraint answered that, and they say no.

#833 is closed and the board has no edit or reopen, so the incorrect claim
stands in its response. This entry is the correction of record.

## #836 — two sibling smokes, consolidated to one (2026-10-18)

`cdr_app/deploy/smoke_siblings.py` (the #708 original, commit 01b31f9, updated
by 3cf1ba4 for #730) and `deploy/smoke_siblings.py` (c35fa88, 2026-10-16) both
claimed the same job. Only the second was deployed — `find / -name
smoke_siblings.py` inside all three CDR containers returned exactly one copy
each, at `/app/deploy/`. I wrote the second without finding the first, because a
root-level `grep` skips service repo contents: grep here is ugrep and the root
`.gitignore` is a whitelist. **An empty result is not absence.**

**The old file was NOT redundant**, which is why it was read before deletion
rather than after. Four of its nine checks had no equivalent in the live file:

| ported check | why it mattered |
|---|---|
| `plan: a REAL code_canonical from this CDR resolves` | the live file only probed `$validate-code` with an invented code. This takes a canonical off a live row and resolves it, so it tests the actual contract — the probe-only version could pass while every stored row was unresolvable |
| `data: every stored code_canonical carries a GUID (Rule 18)` | a canonical with a non-GUID tail can never resolve, so the row is permanently un-canonicalisable. No equivalent anywhere |
| `ips: a consent verdict IS obtainable for a service-shaped read` (#730) | the complement of the fail-closed check. That one proves the gate cannot fail OPEN; this proves it does not fail CLOSED in normal operation — the failure that looks like safety and silently returns nothing |
| `cambio: delivery config is coherent (not called)` | catches "delivery enabled but credentials missing". No equivalent |

Its `xlate: absent as expected` check was genuinely superseded by #833's, and
its four config/sso checks are covered better in the live file. Those were
dropped.

**All four ported checks were negative-tested** — a check that cannot go red is
worse than no check:

- `PLAN_BASE_URL=http://127.0.0.1:1` → both plan checks go red
- `IPS_BASE_URL=http://127.0.0.1:1` → the verdict check goes red while
  fail-closed goes green, confirming they are complementary and not redundant
- `concept_guid()` returns None for a LOINC tail, an empty tail, the termbank
  URI form and None — so the Rule 18 check would genuinely catch bad data
- cambio: enabled-with-a-blank-value goes red

**One mistake worth recording.** My first attempt to negative-test cambio set
`CAMBIO_DELIVERY_ENABLED=true` and ran `create_app()` inside the production
container. `app/__init__.py:134` starts the real APScheduler delivery worker on
that flag, against live Cambio sandbox credentials. Nothing was delivered —
the trigger is `interval, seconds=60` so the first fire is *after* a minute and
the smoke process exits in under a second; `cambio_delivery_log` shows 0 rows
today, latest 2026-10-13. But it was harmless by a 60-second margin, not by
design. The check's logic is now a module-level pure function,
`cambio_verdict(cfg)`, taking a mapping, so the enabled-but-incomplete branch
is testable with a dict and nobody has to enable a delivery flag to test it.

**Repo-wide sweep** (`git ls-files | grep smoke_siblings` per repo, since grep
cannot be trusted here): cdr.pdhc was the only genuine duplicate. contract.pdhc
has three matching files but they are a smoke, a legitimate `.sh` runner that
execs it inside `contract-api-1`, and a test about it. All other repos have
exactly one.

Deployed: 18/18 green on cdr1, cdr2, cdr3, installed to both the release dir
and the container, then `up -d --build` on each so the image carries it too —
leaving a cp-only container ahead of its image is the drift that #833's own
step-0 guard exists to catch. Verified after the rebuild: pip freeze unchanged
(29 packages each), healthz 200, row counts unchanged (1,942 / 19,490 /
19,509), the #833 split still intact, 39 containers none unhealthy. Prior
copies saved to `~/backups/predeploy/cdr{1,2,3}/smoke_siblings_pre836_*.py`.

## #818 — Rule 24 scopes on the patient's org (2026-10-20, DEPLOYED)

Repointed `_org_filter` from `org_guid` (the PERFORMER) to `patient_org_guid`
at all three sites, including the fail-closed sentinel. Deployed to cdr1, cdr2
and cdr3.

**The ticket's premise was wrong, in our favour.** It expected access to move
both ways, with performer-affiliated readers losing ~95% of cdr1. It moved in
one direction only, because the old filter compared two **disjoint identifier
spaces** and matched nothing:

| | holds |
|---|---|
| `scope_org_guids(blob)` | `affiliations[].care_unit_guid` — all 10 rows in sso's `affiliations` are care-unit/organisation guids |
| `observation.org_guid` | the ips **clinic** guid |

No clinic's `care_unit_guid` equals any performer value, so Rule 24 was failing
**closed** for every non-admin reader. Measured in-container before the change
on cdr1: a reader scoped to UAS's care unit `7d55624c` saw **0** of 1942 rows.
After: 1942, and the clinic-guid reader sees 0.

**cdr2 is the verification the ticket said was impossible**, because it now
holds two organisations:

    patient-org 560fcbe4 (KS)  -> 32641   (exactly KS's rows)
    patient-org 7d55624c (UAS) -> 19490   (exactly UAS's rows)
    PERFORMER   02b83b6b       -> 0
    PERFORMER   880d2fe5       -> 0

Scoping was verified by calling `_org_filter` with a fake access blob inside a
`test_request_context` in the running container — never by issuing an
authenticated read, because a service-key blob is SU-equivalent and would
bypass the filter under test (#760's lesson).

**Second half, surfaced by the test suite.** `POST /api/v1/fhir/<Type>` never
set `patient_org_guid` — `WriteContext` had no such field and `resource_writer`
no reference — so every row written through the FHIR API would have become
admin-only after the repoint. Latent, not live: all 73,582 rows across the
three CDRs came from sim through the ingest pipeline, which sets it, and 0 are
NULL. `WriteContext` carries it now, stamped on both live-row inserts, sourced
from an `X-Patient-Org-Guid` header or the body's clinical context in either
payload shape (#820's both-shapes rule).

**The fixtures had been hiding this.** They used ONE value for performer and
patient org, so a filter on either column passed identically. `PATIENT_ORG` is
now deliberately distinct from `ORG`, and the new test asserting a
performer-org reader sees NOTHING fails with `0 != 1` if the filter is
reverted — verified by doing exactly that.

**Known asymmetry, left open:** `/api/v1/fhir/events` still scopes on
`change_feed.org_guid`, because that table has no `patient_org_guid` column. A
reader can therefore see feed events for rows they cannot read. Recorded in
`tests/test_fhir_read.py` (`FEED_HEADERS`) rather than papered over; closing it
needs a migration.

293 tests green; cdr1/cdr2/cdr3 sibling smokes 18/18 each; row counts and NULL
counts unchanged on all three; 41 containers, 0 unhealthy. Backups:
`backups/predeploy/cdr.pdhc/818_cdr{1,2,3}_20261020T1246-1247Z`.

## #872 — the basis for an acceptance is now recorded (2026-11-01)

plan.pdhc answers `$validate-code` per code, except for a canonical library
flagged `whole_system_answer_space`, where it answers `result: true` for any
code in the system and says so with a `whole_system` boolean. **Measured
2026-11-01: nothing in the workspace read that boolean** — our own
`PlanClient._parse_parameters` carried it into a dict no code inspected. So
an ICD-11 diagnosis and a planned LOINC measurement were indistinguishable in
this repository's record of *why* each was accepted.

New table `cdr_audit_whole_system_accept`, the deliberate mirror of
`cdr_audit_plan_miss`: same columns, same dedup on `canonical_uri` with
`seen_count`. One says what plan refused, the other what plan accepted without
being asked about the specific code; read together they answer "on what basis
is this code here?". Wired on BOTH accept sites — the termbank-prefixed branch
and the xlate-translated one.

Tests: **11 new, 315/315 total.** Four of the eleven are controls asserting
that a per-code acceptance records nothing; proven by disabling the
`whole_system` check, which turned exactly those red (2 failed / 9 passed) and
nothing else.

Migration `c8d9e0f1a2b3` applied, reverted and re-applied against real
Postgres (`cdr_pdhc_db`/`cdr_db`), head confirmed. **Not deployed.** Additive,
no backfill — rows written before it have no recorded basis and cannot get
one, so an empty table does not mean no system-level acceptances happened.

Full account, including why the result type was not widened and how the first
write-path control failed on its own setup: `changed_files.md`, 2026-11-01.

### #874 — the assertion gate now asks plan, 2026-11-02

#857's gate named one canonical library. #872 flagged a second twelve days
later and the gate did not notice. It now reads
`whole_system_answer_space` from plan's own published table
(`GET /api/v1/lookup/canonical-libs`, unauthenticated, cached 60 s), with
`WHOLE_SYSTEM_LIBS_FLOOR = {icd11-mms}` as a level it cannot regress below —
so a plan outage can only make the set smaller than reality, never empty.

Matching is exact (the predecessor's `f"/{lib}/" in system` could not tell
`icd10` from `icd10-se`), and a `canonical_lib_url` is honoured only when one
library holds it, because `icd10` carries a copy of `snomed`'s (#875).

Every flagged library admits nobody; permission is per library.

**337 passed.** Controls proven by deliberate breakage (3 / 2 / 4 red).
**NOT deployed.** The deploy is its own decision: #857's gate has never been
in production, and `auth.py` also adds the `icd11.pdhc` write identity, which
needs an operator-set service key.

Blast radius measured on 73 589 resources across cdr1/2/3: zero carry an
ICD-10 or ICD-11 coding, with a positive control confirming the searches ran.

Full account: `changed_files.md`, 2026-11-02.

## #874 — DEPLOYED 2026-11-04. The ticket was wrong on both counts.

The useful part of this ticket is the correction, so it is recorded before the
fix. Both stated problems are false, measured rather than argued:

| #874 claims | measured 2026-11-04 |
|---|---|
| "the gate is not deployed AT ALL" | **deployed** since image build `2026-11-02T06:42:27Z` — the same day the ticket was filed — and **wired**: `app/api/fhir_write.py:44` imports it, line 156 calls it |
| its evidence, `grep -c icd11_assertion_refused_for` → 0 | the symbol is `whole_system_assertion_refused_for`. The name the ticket grepped exists **nowhere**: not locally, not deployed, not in any commit. The probe measured a name that never existed |
| "when deployed it still will not cover icd10" | **false.** `flagged_systems()` asks plan and merges a floor; plan publishes **icd10 and icd11-mms** as whole-system answer spaces on the live `/api/v1/lookup/canonical-libs` |

This is #804's lesson a second time — searching for a symbol is not checking
for a capability — and `changed_files.md`'s own 2026-11-02 note saying the gate
was "NOT deployed … 0 occurrences in the running cdr1" was stale by **hours**:
the image carrying it was built at 06:42 that morning.

**The one real gap was not in the ticket.** The live floor was `{icd11-mms}`
only. #872 flagged `icd10` in plan production on 2026-11-02 and did not add it
to the floor, so a plan outage left every service identity free to assert any
ICD-10 code — exactly the window the floor exists to close, left open for the
one library that had just been flagged. Proven test-first: the guard failed
before the fix, with *"a plan outage disarmed the gate for icd10"*.

Now `{icd11-mms, icd10}`, and `WHOLE_SYSTEM_ASSERTING_SERVICES` carries its
first entry that admits anybody: `{"icd10": frozenset({"sim.pdhc"})}`.

**Narrowed from the decision as drafted**, which also granted `icd11-mms`: sim
emits **zero** ICD-11 codings (0 references against 22 for icd10, with a
working control), so that would have been a right with no consumer.

**Verified by BEHAVIOUR in the deployed container, 11 checks, every control
holding:**

| | |
|---|---|
| sim.pdhc, real dual-coded diagnosis (SNOMED 44054006 + ICD-10 E11) | permitted |
| gateway.pdhc, same resource | REFUSED — the grant is per identity |
| sim.pdhc, ICD-11 | REFUSED — the grant is per library |
| sim / gateway / analyse, SNOMED alone | permitted — so the rows above measure the gated coding and not the resource |
| a human caller, dual-coded | permitted — the rule is about machine identities |
| **plan SILENT, gateway.pdhc, icd10** | **REFUSED** — this was permitted before the floor fix |
| plan SILENT, sim.pdhc, icd10 | permitted — widening the floor did not revoke the grant |
| plan SILENT, gateway.pdhc, SNOMED | permitted — so the two rows above are not a gate that refuses everything |

347 tests pass (gate suite 33 → 43). Four mutations — grant revoked,
over-granted by library, over-granted by identity, icd10 dropped from the floor
— fail 5, 10, 5 and 2. Sibling smoke 18/18, "Created nothing". `/healthz` 200.

**Blast radius: zero, and that was already measured.** No producer has ever
sent a classification code to any CDR (0 of 1 949 / 52 131 / 19 509, positive
control on `coding`, 2026-11-02). Both changes are forward-looking.

### The deploy itself, and the first attempt that silently did nothing

cdr1 has **no bind mount** — `/app` is baked — so the deploy is a `--build`,
which rebakes the whole host directory. Two things were measured before
touching it: all 11 requirements are pinned (so the rebuild is not also a
dependency upgrade, #785), and 30 of 31 `app/*.py` were byte-identical
host-to-container.

The one that differed was `app/__init__.py:18`, a `DATABASE_URL` **default**
that is dead code because the container sets the env (len=78). The host copy
carried `change-me-in-production`; the container still carried the dead 8-char
dev default #848 removed from the tree. So
the running image predated #848's source fix, and the rebuild **removed** the
dead published literal rather than risking anything — confirmed after: 0
occurrences of the dead literal, 1 of the placeholder.

**The first attempt rebuilt the OLD source and reported success.** The copy
step did not run, the build did, and `/healthz` stayed 200 with a green
container — a rebuild of unchanged files is indistinguishable from a successful
deploy. The second attempt used a script whose third step **compares remote
hashes against local and aborts without building** if they do not match. For a
baked-image service that gate is not optional: there is no other signal that
the thing you edited is the thing that got built.

## 2026-11-05 — #869: one canonical-URI rule, and ICD-11 reaches it

375 tests pass (was 353). **Not deployed** — the Mac had no route to miserver
when this was written, and cdr1/cdr2/cdr3 are three separately deployed
codebases.

### The ticket asked for a third canonical form. There must not be one

`https://termbank.pdhc.se/CodeSystem/icd11-mms/<code>` is Path A unchanged. It
was already in this suite's own fixtures, termbank owns the vocabulary
(icd11.pdhc's Rule 18), and plan already knows `icd11-mms` at SYSTEM
granularity (#874), so an 85,000-code classification needs no row per code.
The four decisions, as ratified:

| | |
|---|---|
| stored shape | the termbank form — no new form |
| release segment | NOT in the canonical. icd11 carries it in `coding.version` (its Rule 28), so the identity key is release-free and two statements of one entity collide for dedup and search |
| postcoordination | the FULL cluster expression, unescaped |
| where the rule lives | `plan_client`, beside the two parsers |

Postcoordination needed a measurement, not a judgement: `parse_canonical_uri`'s
refnumber group is `(.+)` and not `([^/]+)`, so `BD13&XT8W&XS3A/CA60.3`
round-trips through build-then-parse unchanged. Escaping would have changed
every existing Path-A value in every CDR for no gain.

### What was actually broken was a level deeper than the ticket looked

The ticket named the two READER predicates, `stats.py:26` and
`clinical_read.py:160`. Those implement a *different* rule — plan-concept
Path B — and are untouched; a test pins that an ICD-11 canonical is correctly
"not a plan concept" to both, with a control that a Path-B canonical still
yields its GUID. What ICD-11 rows lack from those readers is a human label,
which is a display gap, not a parse bug.

The real split was the BUILDER, in two copies — `canonicalisation.py`'s method
and `resource_writer.py`'s function, the latter with the termbank prefix as a
bare LITERAL rather than even the shared constant. So a system either had
learned about was unknown to the other. The two parsers in `plan_client`
already carried the note *"a second copy somewhere else is how the two drift
apart"*; it simply did not cover the builder.

### And the WHO system was already in the codebase, in the wrong layer

`auth.py` has held `ICD11_WHO_SYSTEM` → `icd11-mms` since **#874, written the
previous day**, for the whole-system assertion gate, with the comment "WHO's
own URI is what appears on a raw FHIR Condition from a real producer". The
canonicaliser did not know it. So the coding fell to the xlate branch — and
xlate is deployed NOWHERE (#833) — and the row was stored with
`code_canonical` NULL: unsearchable by code, weakly deduplicated.

That also dissolves the objection I raised before measuring, that a cdr-side
mapping would put vocabulary knowledge in the service which explicitly does
not own vocabulary. The mapping was already there, with a documented reason.
It now lives in `plan_client` and `auth` imports it, and a test asserts the
gate and the canonicaliser hold the **same object**.

`SYSTEM_ALIASES` is deliberately tiny, and its docstring states the admission
rule: a system belongs there only when the mapping is a pure RENAME with no
code transformation. Anything that needs the code itself changed is xlate's
job and must not be added.

### Order is now a documented rule, not an accident of a loop

The first canonicalisable coding wins. icd11 sends the asserted cluster and
sometimes a pre-coordinated `simplified_to` equivalent, which its own comment
calls "additional information, not a replacement" — so the cluster must come
first or cdr would store the simplification as the row's identity. Pinned,
with a control that reversing the order picks the other, so the test measures
ORDER rather than a preference for clusters that no code implements.

### Five mutations, and a test that had to read the parse tree

Fail 9, 6, 3, 2 and 1 — the alias removed, the builder escaping the code, the
loop reverting to a bare prefix test, the loop picking the last coding, and
`auth` keeping its own dict.

The "there is one builder" test asserts on the **parse tree**, because the
docstrings written for #869 quote the termbank prefix in order to explain it,
and a substring search would match the prose explaining the fix. That is the
#885/#904/#912 instrument error, and #924's — where it happened inside the
credential auditor itself. It also carries a control that the builder itself
*does* contain the rule, without which the two assertions would pass on a
codebase where the rule had been deleted outright.

## #931 — CDRs read plan with a key (2026-11-16)
PlanClient's single requests.get now carries X-Source-Service + X-Service-Key
(read from the environment at call time). cdr1 = cdr.pdhc; cdr2/cdr3 name
themselves via PLAN_SOURCE_SERVICE. A test pins that chokepoint as the only
raw requests call in plan_client. pytest: 446 passed.

## #942 (2026-11-16): the canonical URI format is owned by termbank.pdhc (app/canonical_uri.py + conformance/canonical_uri_cases.json); the concept URN by plan.pdhc (planp/app/concept_urn.py + conformance/concept_urn_cases.json). Consumers keep byte-identical corpus copies in their tests; tools/check_canonical_uri_conformance.py in the workspace fails on drift or on a literal that breaks the grammar.

## #984/#985 (2026-11-16): operator decision — the CDR is the record for diagnoses (and observations); icd11 codes into the CDR; the ips EPS is a summary derived from the CDR (`derive-conditions-from-cdr`); the dashboard chips read the EPS. EPS Conditions were backfilled into their home CDR (`import-eps-conditions`); those with no home CDR stay, marked not CDR-backed.


## 2026-11-17 — #984: `cdr_read_audit` is THE ONE access log for diagnoses
Operator decision (ticket #984): icd11.pdhc is now a client of this CDR and its
own `read_audit` is no longer written, so three gaps had to close here:

1. **The user.** icd11's reads landed as `caller_service=icd11.pdhc` + session
   id only. Now `X-Operator-User-Guid` from a service in
   `read_audit.ON_BEHALF_SERVICES = {icd11.pdhc, dashboard.pdhc}` is stored in
   the new `on_behalf_of_user_guid` — a recorded claim of that service, like
   the session id. From any other caller the on-behalf headers are ignored and
   a WARNING is logged.
2. **Refusals.** `POST /api/v1/read-audit/events` (allow-listed services only,
   strict validation, 400 by name, append-only, never a read of patient data)
   lets a refusal that never reached the CDR land as one `outcome=denied` row
   (`response_status` 403). dashboard.pdhc is read-only (#760); this exact path
   is the one exemption (`auth.READ_AUDIT_EVENTS_PATH`).
3. **Break-glass.** `X-Access-Basis: break_glass` + `X-Break-Glass-Reason`
   (URL-encoded, <= 500) -> `outcome=break_glass`, `detail.reason`. Logged reads
   are confirmed in `X-CDR-Read-Audit-Id`; a break-glass read whose log write
   failed is withheld as `503 BREAK_GLASS_AUDIT_UNAVAILABLE`.

The table was NOT guarded before (checked: only `history_guard` existed, for
condition/encounter history). It is now append-only by ORM event + trigger
(`app/models/read_audit_guard.py`), sharing `history_purge()` as the single
escape (DELETE only). `tests/test_read_audit.py`'s cleanup now goes through
that purge.

Migration **`a9b8c7d6e5f4`** (revises `e1f2a3b4c5d6`): three nullable columns +
index `ix_cdr_read_audit_on_behalf_of_user_guid` + the trigger. Tested on the
scratch Postgres 16 cluster: upgrade from base to head, columns/index/trigger
present, raw UPDATE and DELETE refused, purge flag allows DELETE but not UPDATE;
downgrade to `e1f2a3b4c5d6` removes columns, index, trigger and function (a raw
UPDATE then succeeds); upgrade again re-adds them with the old row's
`outcome` NULL (= served). Cluster stopped afterwards.

pytest: **538 -> 572 passed** (`tests/test_read_audit_984.py`, 34 tests).
Mutation controls, each reverted:
- M1 headers accepted from any service -> 2 fail (unlisted service, operator)
- M2 events accepted from any service -> 1 fails (`..._UNLISTED_service_is_403`)
- M3 `outcome` dropped from the event row -> 5 fail
- M4 the break-glass 503 hook disabled -> 1 fails
- M5 trigger DDL not installed -> 3 fail

Deploy: this CDR must go out BEFORE icd11's matching change (icd11 refuses a
break-glass read the CDR does not confirm). No .env change; run
`flask db upgrade` (the trigger comes with it). icd11.pdhc needs its key here
(already live on cdr2 since #1005); dashboard.pdhc only if it starts posting.

## 2026-11-18 — /stats patient count (b624010)
- `patients` = Patient rows UNION observation patient_guids (ingest_raw only when both empty). It counted the Patient table and fell back only when that table was empty, so cdr1 (2 Patient rows from gateway, observations for 8 patients incl. 6 from sim) reported 2 to analyse.
- Tests: tests/test_stats_patient_count.py (+2; the key one fails on the old code), 574 pass. Query 5-14 ms on cdr1/2/3.
- Deployed as overlay images to cdr1, cdr2, cdr3 (rollback tags `:pre_stats`, `stats.py.pre_stats` in each source dir). Health 200, sibling smokes 18/18 on all three. analyse now reports cdr1 8, cdr2 120, cdr3 30.

## 2026-11-18 — Observation count mode deployed (ed8e527)
`_pdhc_counts=patient,code` on FHIR search, used by analyse's cohort preview.
Overlay deploy to cdr1/cdr2/cdr3 (baseline 52225111647b → 4cb5607b72dd), health 200,
sibling smokes 18/18 on each. Rollback: image tag `:pre_counts`, file `fhir_read.py.pre_counts`.

## 2026-11-19 — external read door (e8da214, 2e3fa7d)
- `GET /external/v1/patients` and `/external/v1/patients/<guid>` with `Authorization: Bearer rg.…`. Each request validates the grant with sso (`cdr` = cdr1/cdr2/cdr3 from CDR_INSTANCE). Scope: `patient_org_guid` in the grant's organisations, then ips consent for the grant's OWN purpose and projects (fails closed). Out-of-scope, absent and opted-out patients get the same 404.
- Patient view: every non-Patient resource as picked fields (type, guid, code, value/unit/code/string, status, effective_at, `day` = whole days since the patient's first datapoint) + the ips summary. Never raw_json. Read audit `caller_service = read-grant:<guid>`.
- Tests: test_external_read.py 12. Suite 591 passed.
- Deployed as overlay images to cdr1/2/3 (rollback `:pre_extread`, files `*.pre_extread.<ts>`). Verified on each: 401 without a key, 401 invalid_key for a junk key (so sso is consulted), own ips key 200 on external-summary.
- Not yet verified: a read with a real key (InterSystems' grant is live, unused at time of writing).

## 2026-11-19 — 8 MMD observations relabelled (operator: "märk om")
- Patient 28a29239… (MMD_plan, SR a4dbcff2): 8 observations had been stored under cgm_mean_glucose (d83a8dac) though they were sleep, systolic/diastolic BP, anxiety and stress. Cause in plan.pdhc (single goal stamped on every activity) + gateway labelling by goal concept; fixed and deployed in plan 3f6d2fe / request 37e274a.
- Relabelled by transaction_guid in observation (code_canonical, raw_json) and fhir_resources.resource_json; the CGM values stay glucose. ingest_raw and gateway's cdr_delivery_log deliberately left as received. Dump first: ~/backups/predeploy/cdr.pdhc/pre_relabel_mmd_*.pgdump (verified).
- Values MMD sent AFTER the deploy (18:5x) arrived correctly labelled with no intervention — the end-to-end check of the fix.
- 2026-11-19 (operator: "ta bort stress 8 och 9"): the two stress values outside the 1-7 scale (78e99b36 = 9, d2d7506b = 8) deleted with their ingest_raw, fhir_resources, clinical_context, openehr_compositions, cambio_delivery_log and dedupe_registry rows (one transaction, exactly 2 targets asserted). Full dump first: ~/backups/predeploy/cdr.pdhc/pre_del_stress_*.pgdump (verified). Stress 4 and 5 remain. Gateway now refuses such values (OUT_OF_SCALE).

## 2026-11-20 — #682 CLIP: cdr's openEHR retired (code done, NOT deployed)
Operator decision 2026-11-20 "Clip now": the #682 gate counted as met. Rosetta: AQL round-trip proven 2026-07-23, emitter output accepted by ASHA for all templates 2026-11-19; rosetta's own delivery stays OFF by operator decision. cdr's path delivered nothing: CAMBIO_DELIVERY_ENABLED=false on cdr1/2/3, 0 calls to /api/v1/openehr in 30 days, no service outside cdr references it, and no producer ever sent an openehr_composition (ingest_raw, all three CDRs).
- Removed: transformer, openehr API, Cambio EHR + composition delivery, OpenEhrComposition/LoincArchetypeMap models, delivery_log.openehr_comp_guid. Ingest now refuses an openehr_composition (422) instead of storing it.
- Migration b0c1d2e3f4a5: delete delivery_log rows of type openehr, drop the column, drop openehr_compositions (4 059 / 52 131 / 19 509 rows on cdr1/2/3) and loinc_archetype_map (0). Downgrade recreates the schema empty; data from the pre-deploy pg_dump.
- Baseline: the 12 touched files are byte-identical to git in all three containers; all three at alembic a9b8c7d6e5f4.
- Tests: 588 passed. New tests fail against the old ingest pipeline (6 failed).
- **DEPLOYED 2026-11-20 05:53Z to cdr1, cdr2, cdr3** (overlay on image tag `:pre682`, transformer.py and openehr_api.py removed from the image). Per CDR: baseline hash check, pg_dump of openehr_compositions + loinc_archetype_map + cambio_delivery_log verified (3/3 tables) to `~/backups/predeploy/cdr682_<ts>_<container>/`, health 200, hashes match, then `flask db upgrade` a9b8c7d6e5f4 -> b0c1d2e3f4a5. After: 0 tables left, column gone, 0 openehr log rows; removed 4 059 / 52 131 / 19 509 compositions. /stats 302 as before (unauthenticated). Sibling smokes green: cdr1/2/3 18/18, gateway 9, analyse 9, rosetta 10, dashboard 13. Release dirs synced (`*.pre682.<ts>`).
- Rollback: image `:pre682` + `flask db downgrade a9b8c7d6e5f4` (empty schema) + pg_restore from the dump.
- 2026-11-20 (operator): cdr2 — 4 700 orphan rows of sim run sim-20261120T055729Z-00000025 deleted (ingest_raw, clinical_context, dedupe_registry; 4 700 each, asserted; no other table referenced them). They came from sim web pushing bare rows (fixed sim.pdhc 4c031ea). Dump: ~/backups/predeploy/cdr2_simorphans_20261120T060206Z/.

## 2026-11-20 — Patient search by patient list (demographics for analysis nodes)
- `GET /api/v1/fhir/Patient?patient=a,b` matched nothing: the filter used `patient_guid`, NULL on every Patient row. Now matches on the row's own guid. Consent filter and 503 fail-closed apply as for Observation.
- Year-only `birthDate` round-trips. Tests: test_fhir_read (+2), test_analysis_consent (+1), proven failing without the fix. Suite 591 passed. Not yet deployed.

### 2026-11-21 — #1014 data_origin: patient-generated data flagged
- Opt-in (operator 2026-11-21): `patient_generated`, or NULL = produced/endorsed by healthcare. A policy meaning, deliberately unlike #665's "NULL = unknown".
- Stored on clinical_context (indexed) and on every per-type live + history row; returned per point by /clinical/patient/<g>/series and in /clinical/observation/<g> context. Any other value → 422 before ingest_raw or dedupe is written.
- Migration c1d4e7f0a2b5 (additive, nullable, no backfill). 19 new tests (7 fail with the fix reverted); suite 616 passed.
- Deployed 2026-11-21 to cdr1, cdr2 and cdr3 (overlay; image tags `*:pre_origin`; pg_dumps in ~/backups/predeploy/origin_cdr{1,2,3}/). Migrated from the old container first, then code. Live check per CDR inside a rolled-back transaction: patient_generated stored on context + row, absent stays NULL, a bad value rejected with nothing stored; ingest_raw count unchanged. 21 data_origin columns on each. Smoke --all green before and after.

## 2026-11-22 — #1024 eps rename code DEPLOYED

- Overlay image on the running one, baseline-hashed first; rollback tag `:pre_eps`, replaced release files kept as `*.pre_eps.<ts>`.
- Health 200 and file hashes verified in the container; sibling smoke green before (pre-rename smoke) and after.
- No behaviour change until `EPS_*` is set in .env: operator script `/tmp/epsdep/eps_env.sh <group>` (refuses until https://eps.pdhc.se answers as eps.pdhc).
- cdr2/cdr3 also received the pending `f1c398e` ($everything view of external_read.py), so all three CDRs now run the same external_read.py.

## 2026-11-22 — #1044 review of patient-reported EPS answers + endorsement row (code done, NOT deployed)
Contract: ../plans/patient_app_contract.md s4 (epic #1039). Docs: #1046.
- Storage: `review_status`, `review_reason`, `reviewed_by_user_guid`, `reviewed_by_name`, `reviewed_at`, `endorses_guid` on every per-type live + history table (20 tables). Migration d5e6f7a8b9c0 on c1d4e7f0a2b5: nullable, no default, no backfill; two indexes per live table (`ix_<t>_review_status`, `ix_<t>_endorses`). Not on clinical_context: the status has one home.
- Ingest: `review_required: true` needs `data_origin = patient_generated` and sets `pending`; named 422s, nothing stored. Optional `clinical_context.group` kept in resolved_context_json.
- Scope column: `observation.patient_org_guid` (the patient's organisation from the request context), NOT `org_guid` (the performer).
- Routes at /api/v1/reviews (clinical repository only, CDR_CLINICAL_READ): list, approve, reject with the operator's SSO bearer; gate = professional + affiliation to the row's patient_org_guid with role doctor or nurse; admin lists, does not decide. by-patient with PATIENTAPP_PDHC_SERVICE_KEY, its own allowlist.
- Approval = conditional flip + new observation row (+ ingest_raw + clinical_context + audit_log) in one transaction. Generic FHIR write refuses (409) to rewrite a reviewed row.
- Readers: clinical series + detail carry the review fields. `flask export-eps-endorsements` = endorsement rows only.
- Tests: tests/test_review_1044.py (90), test_clinical_read_role_944.py adjusted. Suite 636 -> 726 passed. Auth is ON (AUTH_MODE=sso) in every review test; only the HTTP call to sso is replaced.
- Controls (logic reverted, run, restored; each fails on its assertion): unit not matched 3 fail; any role 2; user_type unchecked 7; admin decides 2; second decision allowed 5 (the route check alone removed: 0, the conditional UPDATE still answers 409; the UPDATE condition alone removed: 1); reject without reason 5; review_required without patient_generated 2; non-boolean flag 4; status key not compared 1; patientapp added to KNOWN_FHIR_SERVICES 2; status key accepted on professional routes 2; flip rewrites the value 3; flip moves updated_at 3; routes on an analysis CDR 2; analysis CDR accepts the flag 1; FHIR PUT guard removed 1; flip committed before the endorsement 1; export without the data_origin condition 1, without the endorses condition 1; top-level flag dropped 1; list unscoped 3; must_change_password ignored 2; endorsement keeps data_origin 4.
- Not verified: the migration against Postgres (run on SQLite through alembic Operations, populated table, upgrade twice + downgrade). Nothing run against a live CDR.
- Deploy (operator): pg_dump, `flask db upgrade` c1d4e7f0a2b5 -> d5e6f7a8b9c0 on cdr1, cdr2 and cdr3 (same code, so the same schema), then the code. `PATIENTAPP_PDHC_SERVICE_KEY` in cdr1's .env only (matching patientapp.pdhc); cdr2/cdr3 leave it unset. No other env change.

## 2026-11-22 — #1044 follow-up: the clinical read scopes on the patient's care unit (code done, NOT deployed)
Measured in code before changing anything:
- `/api/v1/clinical/*` (patients, summary, series, observation detail): one helper, `_apply_org_scope`; for a non-admin it was `org_guid IN (X-Org-Guids)`, nothing else. `org_guid` is the PERFORMER (`build_live_observation_row` reads it from `performer[0]`).
- `fhir_read._org_filter`: `patient_org_guid IN (affiliations[].care_unit_guid)`, header fallback on the same column, else the `__no_org__` sentinel.
- Why they differed: both scoped on `org_guid` when the clinical read was built (#468). #818 (2026-10-20) repointed `_org_filter`'s three sites to `patient_org_guid`; the clinical read scopes for itself (the service blob is SU-equivalent, so it cannot call `_org_filter`) and was not touched. dashboard.pdhc sends `scope_org_guids` = affiliation care units in `X-Org-Guids`, so the clinical read compared care units with performers. For a patient-app answer the performer is the patient app's own organisation: the treating clinician could not see the original.
- A whole move to `patient_org_guid` WOULD drop rows: every row with `org_guid` in the caller's units and `patient_org_guid` NULL or another unit. In this repo that is all 22 org-scoped tests of tests/test_clinical_read.py (fixtures set org_guid only). On cdr1 the record says 0 observations lacked patient_org_guid on 2026-11-20 and #818 measured performer and care-unit guids as disjoint, but that is not re-measured here (local only).
Option taken: keep the performer clause, add the patient-organisation clause beside it. `patient_org_guid IN units OR org_guid IN units`. The first clause is `auth.patient_scope_clause`, now also what `fhir_read._org_filter` calls (no behaviour change there), so there is one definition of the Rule 24 predicate. Nothing visible before is hidden; what is added is exactly "patient listed at my care unit". A row with NULL patient_org_guid is reached as before (performer or admin) and never through the care-unit clause.
- Left as is, and said plainly: the performer clause can still show a row whose patient is listed at another unit. That is existing behaviour, not new. Retire the clause once this returns 0 on cdr1 for the units in use: `select count(*) from observation where org_guid = any(:units) and (patient_org_guid is null or patient_org_guid <> all(:units))`.
- Tests (tests/test_review_1044.py, +8, own app, AUTH_MODE=sso, through the dashboard service-key door): affiliated non-admin sees original + pending + endorsement, each marked; affiliated elsewhere sees none (series, patients, summary, detail 404); NULL patient org; legacy performer rows still visible; admin unchanged; door unchanged; analysis CDR 404; one shared clause (parse tree). Suite 726 -> 734.
- Controls: old predicate 3 fail; no scope 8; performer clause dropped 24; NULL counted as mine 6; shared clause on the performer 43; fhir_read spelling its own predicate 1; no-orgs unrestricted 2. The admin, door and analysis-CDR tests are invariants: they pass before and after by design.
- Deploy: code only, no migration, no env. cdr2/cdr3 have no clinical surface; they get the same fhir_read.py (identical behaviour).

## 2026-11-22 — #1049 patient card section versions (code done, NOT deployed)
Contract: ../plans/patient_app_contract.md s7.4 (epic #1039, v2 #1049). Builds on #1044 (438d6e3, 193000f, 290c39e).
- Storage: `card_section`, `card_version` on every per-type live + history table, beside the review columns. Migration e6f7a8b9c0d1 on d5e6f7a8b9c0 (single head): nullable, no default, no backfill; `ix_<t>_card_version` per live table. `review_status` gains `superseded` (String(16), no schema change).
- Ingest: card fields from the clinical context (nested or flat). Assumptions checked: the ingest route, pipeline and live-row builder require no service_request_guid (only patient_guid), and #1044's review checks need none either; so a card answer with no SR/care plan/contract is accepted (tested). Named 422s: incomplete_card, invalid_card_section, invalid_card_version, card_requires_review, card_section_mismatch, card_needs_patient_org, card_version_conflict, card_version_closed. A `Patient` performer is no longer read as org_guid (it would have put the patient's guid in the organisation column).
- Supersede: storing a card answer turns every PENDING row of the same patient + section with another version into `superseded` (reviewed_at set, no reviewer), in the ingest's transaction (tested by failing the ingest after the supersede: nothing superseded).
- Routes: GET /api/v1/reviews/cards, POST .../cards/<v>/approve (optional per-row amend) and .../reject; s4.2 gate unchanged; 409 already_decided / superseded; one transaction per decision; endorsement rows copy card_section/card_version. Per-row routes refuse a card row (409 card_row); v1 list and v1 by-patient hold only rows without card_version. GET /api/v1/reviews/card/by-patient/<g> on the existing patientapp key, GET only.
- Export: card_section, card_version (reviewed_at already there).
- Refactor: review.approve split into _prepare (validate, no write) + _endorse (writes, no commit); approve / approve_card own the transaction. #1044 behaviour unchanged (its 98 tests pass unmodified except the head assertion, which now checks d5e6f7a8b9c0 is in the single line rather than being the head).
- Tests: tests/test_card_1049.py (74), AUTH_MODE=sso, real routes, real keys; only validate_sso_token is replaced. Suite 735 -> 809 passed.
- Controls: 32 mutations, each run against test_card_1049 + test_review_1044 and restored with a hash check; every one fails at least one test on its assertion (except "model has no card_version", which fails at collection/mapping, an ERROR rather than an assertion). No survivors. The "no service_request_guid" test is a characterisation: nothing needed changing, so there is no revert that makes it fail except disabling card handling as a whole.
- Not verified: the migration against Postgres (SQLite + alembic Operations, populated table, upgrade twice + downgrade). Concurrency on Postgres: two different versions ingested at the same instant under READ COMMITTED can both end pending; a decision racing a supersede is handled by the conditional UPDATE (tested on SQLite only). An OLD version delivered after a newer one would supersede the newer (the CDR orders by arrival; gateway must deliver in send order). Nothing run against a live CDR.
- Deploy (operator): pg_dump, then `flask db upgrade` d5e6f7a8b9c0 -> e6f7a8b9c0d1 on cdr1, cdr2, cdr3 (same code, same schema); then the code. No env change.

## 2026-11-22 — #1049 end-to-end seam check (local, loopback)
- Real sso -> eps -> gateway -> cdr -> dashboard -> patientapp chain run over HTTP. One cdr defect: `export-eps-endorsements` emitted `reviewed_at` WITHOUT an offset when the backend drops tzinfo (SQLite), and eps's derivation refuses such a file ("cannot be ordered across offsets"), so nothing reached the EPS. Fix: `_utc_iso` in app/services/review.py (every reviewed_at is written as UTC, so naive = UTC). On Postgres (timestamptz) the value was already aware; the export is now backend-independent.
- Test: test_card_1049.py::test_the_exported_reviewed_at_carries_its_timezone (real CLI); fails without the fix on its assertion. Suite 809 -> 810 passed.


## 2026-11-24 — #1045 loggkontroll: a patient's access log for a person (LOCAL, not deployed)

- `GET /api/v1/access-log/patients/<guid>?from&to&limit` (app/api/access_log.py), on every CDR. Rows: `cdr_read_audit` (served/denied/break_glass, incl. reads a service made on a user's behalf), `ingest_raw` (writes: which service, when), review decisions (who endorsed/rejected). One shape shared with eps and request; dashboard.pdhc merges them.
- Door: the professional's own SSO bearer (reviews door), self-authenticating (`auth._public_path`); a service key is never looked at. Gate: SU, or a professional when the patient has a row here whose `patient_org_guid` is one of their affiliated care units (`auth.patient_scope_clause`, the clinical-read predicate). Otherwise the same flat 403 as a patient not held. The read is logged in `cdr_read_audit` (resource_type `ReadAudit`), the refusal as `outcome='denied'` (`record_read_audit` gained an `outcome` argument; a service's break-glass claim still wins).
- Tests: tests/test_access_log_1045.py (8). Suite 810 -> 818 passed. 7 mutation controls (scope, SU, read audit, patient type, denied outcome, loader bypass), each fails on an assertion.
- Deploy: code only, no migration, no `.env` key. cdr1 first (dashboard asks cdr1 only); cdr2/cdr3 get the same code.

## 2026-11-24 — #1054 record.pdhc stage 2, cdr part (LOCAL, not deployed)
Plan: ../plans/record_pdhc_plan.md (approved; s2, s4.1, s5, s7 stage 2).
- **History append-only on all 11 types** (history_guard.GUARDED; `install()` refuses a history model GUARDED does not name). Measured first, across every workspace repo: nothing UPDATEs or DELETEs a `*_history` row; documented manual deletions touched live/side tables only. Purges that reach history: `history_purge()` / `SET LOCAL cdr.allow_history_purge = 'on'`.
- **`version_written_at`** on every history table (when that version was written); NULL on older rows, no back-fill.
- **ClinicalImpression**: table + history + guard, status / encounter_guid (indexed) / date_at / performer_guid; FHIR read, vread, _history, search by patient and `encounter` (400 on a type without the column). CapabilityStatement lists no create/update for it.
- **record.pdhc identity** (D1: cdr1 only; key unset = admits nobody):
  - reads: `KNOWN_FHIR_SERVICES` entry, READ-ONLY (#760 narrowing) and confined to `/api/v1/fhir/` (new `SERVICE_PATH_PREFIXES`); in `ON_BEHALF_SERVICES` so its reads log the professional.
  - writes: own door `/api/v1/record/fhir/<Encounter|ClinicalImpression>` (POST create, PUT version with If-Match), self-authenticating; requires X-Operator-User-Guid + X-Patient-Org-Guid; ingest_raw row + audit_log `record.write` / `record.write.refused`. POST never dedups onto another writer's row; PUT only on record's own rows, same patient. Whole-system gate applies.
  - generic FHIR write + Bundle refuse ClinicalImpression (403).
  - Why not a per-type allowlist on KNOWN_FHIR_SERVICES: it gates POST/PUT/Bundle for every type with an SU-equivalent blob; the check would have to be repeated in Bundle, upsert-by-id and dedup.
- **Observation status + versions on ingest**: status one of preliminary/final/amended/corrected/entered-in-error (else 422). Identity = `Observation.id` (= the live guid, the ingest's existing idempotence key, set by gateway from the source id). A same-id report with a different body = version n+1 (current row to observation_history, live row rewritten as the new version, change_feed `update`); used to be dropped silently. 409 `conflict`, nothing stored: status_regression, observation_entered_in_error, observation_id_conflict (other patient), observation_source_conflict (other service), review_locked. A new version without status: 422.
- **Found and fixed on the way:**
  - `ingest_raw.headers_json` stored the caller's `X-Service-Key` in clear on every ingest (measured with a test client). Now filtered (`safe_headers`). **Existing rows on cdr1/2/3 still hold gateway's and sim's keys** — operator decision: rotate those keys and/or scrub the column (ingest_raw is not trigger-guarded).
  - The writer crashed on an R5 Encounter (`class` is a list in R5); both forms read now.
- Migration f7a8b9c0d1e2 (on e6f7a8b9c0d1): CI tables, version_written_at x11, triggers x11. Verified on SQLite (populated, upgrade twice, downgrade, columns/indexes = models) AND on a throwaway local Postgres 16: full chain base -> head, 11 triggers, UPDATE refused even in a purge, DELETE only inside the purge, downgrade (back to #984's two triggers) and re-upgrade.
- Tests: tests/test_record_stage2_1054.py (75). Test cleanups that deleted history rows now go through `history_purge()` (test_fhir_read, test_analysis_consent, test_card_1049, test_review_1044). Suite 818 -> 898 at this commit.
- Controls (mutation script, each restored with a hash check): 30 reverts of the stage-2 fixes, each fails a test on its assertion (GUARDED narrowed fails at import, by design: install() refuses).
- Deploy (operator): pg_dump; `flask db upgrade` e6f7a8b9c0d1 -> f7a8b9c0d1e2 on cdr1, cdr2, cdr3 (same code); then code. `RECORD_PDHC_SERVICE_KEY` in cdr1's .env only (matching record.pdhc); cdr2/cdr3 leave it unset. gateway must send the source's stable id for a correction to become a version.

## 2026-11-24 — #1059 record.pdhc stage 6b, cdr extract endpoint (LOCAL, not deployed)
Contract: ../plans/record_pdhc_extract_contract.md (`pdhc.patient-extract/1`).
- `GET /api/v1/patient-extract/<guid>` (app/api/patient_extract.py), on every CDR. Door + gate imported from #1045's access_log.py (SSO bearer; SU, or a professional whose affiliated unit is a patient_org_guid of this patient's rows here). Out of scope = the same flat 403 as a patient not held, never an empty extract. Service keys are not a door.
- Content: every resource in live + history, ALL versions oldest first; sections encounters, clinical_impressions, observations, questionnaire_responses, conditions, medications, allergies, procedures, diagnostic_reports, endorsements (only non-empty ones; endorsement rows not repeated under observations). Per version: event_time, recorded_at (live updated_at; history version_written_at, else ingest_raw.received_at, else null), author (reviewer / record's on-behalf professional / service only), status, summary_sv, fhir. The Patient row (personnummer) is never included. complete=true always (no cap).
- Audit: cdr_read_audit resource_type `PatientExtract`, detail.action `patient_extract`, outcome served / denied.
- Tests: tests/test_patient_extract_1059.py (8); counts compared with a direct DB count (distinct guids, live UNION history, endorsements split). Suite 898 -> 906.
- Also verified against a throwaway local Postgres 16 (JSONB/timestamptz): versions and recorded_at as on SQLite.
- Controls: 7 mutations; 6 fail on an assertion (no scope check, refusal not audited, served not audited, history omitted, endorsements double-counted, newest-first). "Patient row included" changes nothing: Patient rows carry no patient_guid, so they cannot enter the extract (an invariant, not a tested check).
- Open: a professional at ANY of the patient's units gets the WHOLE extract, rows from other units included (contract: "allt tjänsten har"). Large CGM series are returned in full (no cap, complete=true).
- Deploy: code only, after #1054's migration (the extract reads version_written_at and clinical_impression). No env.

## 2026-11-24 — #1059 follow-up: extract gate follows D9 (LOCAL, not deployed)
- The extract reused the #1045 access-log gate (any professional whose unit holds the patient). Now `patient_extract.d9_allows`: SU, or a doctor/nurse affiliation (`affiliations[].role`) to a unit holding a `patient_org_guid` of the patient; an affiliation marked ended/inactive is skipped. Matches eps 211a7c7 / sso 013f544. Access-log endpoint unchanged (a test proves other_care still reads it). Refusal unchanged: same flat 403 + denied audit.
- Tests: +5 in tests/test_patient_extract_1059.py (doctor/nurse/SU served; other_care same refusal as not-held, logged; access log unaffected; doctor elsewhere + other_care here refused; ended affiliation refused). Controls: revert to the #1045 gate fails 3 tests; role check removed, role from any affiliation, ended counted, SU dropped each fail on an assertion. Suite 906 -> 911 passed.

## 2026-11-25 — #1056 record.pdhc stage 4 (vidimering), cdr part (LOCAL, not deployed) — readme 6.d

- `ingest_pipeline.py`: `_emit_observation_feed()` writes a change_feed row for
  a new Observation (`create`) as well as a new version (`update`); the
  payload_summary carries status, patient_org_guid, requester_user_guid,
  service_request_guid, data_origin, source (`FEED_OBSERVATION_KEYS`).
  FOUND: before this, a v1 Observation never reached the feed.
- `fhir_read.py` events: those fields on each row. `clinical_read.py`
  observation detail: `version`, `status`.
- Tests: **918 passed** (912 before); `tests/test_vidimering_feed_1056.py` (6).
  Revert controls (PYTHONDONTWRITEBYTECODE=1): no create emission (4 fail) ·
  no event fields (4) · no version in detail (1) · patient_org taken from the
  performer's org_guid (3).
- Deploy: all three CDRs share this code (#944); cdr1 is the one record reads.
  No migration, no env change. Must precede record's stage 4 deploy.

## 2026-11-25 #1057 — record stage 5 (medicinska beslut), local, NOT deployed

- A decision is a ClinicalImpression with `meta.profile` journal-beslut, written
  through the record door (#1054) unchanged. `tests/test_decision_shape_1057.py`
  proves supportingInfo, finding, problem (logical ref to a cdr2 Condition),
  the patient-information extension and meta.profile survive create with a
  pre-minted id, a PUT v2 and `_history`.
- `patient_extract.summary_sv` now labels a ClinicalImpression "Medicinskt
  beslut" only with that profile, else "Journalanteckning" (before, every note
  was called a decision). Section renamed "Journalanteckningar och medicinska
  beslut". This changes text in record's PDF extract.
- Suite: 920 passed (was 918). Revert control: labelling every CI a decision
  fails the new test.
- No migration, no env, no key. gateway→cdr1, cdr1→rosetta, cdr1→analyse
  untouched. Deploy any time before record's stage 5.

## #1061 patient-org tag for record.pdhc (2026-11-27, local)
- Observation reads with record.pdhc's key carry meta.tag urn:pdhc:patient-org-guid = patient_org_guid (never org_guid); stored raw_json untouched; other callers unchanged. Suite 920 -> 926 passed; the 3 positive tests fail with the tagging removed. Not yet deployed (cdr1/2/3, fhir_read.py only).

## #1064 step 1 — /api/v1/record gets a second writer (2026-11-27, LOCAL, not deployed)
- `record_write.py`: `WRITERS = {record.pdhc: RECORD_PDHC_SERVICE_KEY, dashboard.pdhc: DASHBOARD_JOURNAL_WRITE_KEY}`; key looked up per `X-Source-Service`; unset key admits that writer nobody. PUT ownership is `row.source in JOURNAL_SOURCES` (both), so dashboard can version posts record wrote; a row of any other source stays 409. IngestRaw / AuditLog / WriteContext carry the REAL caller.
- `__init__.py` reads `DASHBOARD_JOURNAL_WRITE_KEY` (new env key, cdr1 only, D1; set by operator script rc15, step 2). `fhir_write.py` refusal text: "only through /api/v1/record".
- Tests: `tests/test_record_writers_1064.py` (18). Suite **944 passed** (926 before). Controls (PYTHONDONTWRITEBYTECODE=1): ownership reverted to own-rows-only (`row.source != caller`) -> 2 fail; per-writer lookup replaced by record's key for every name -> 8 fail.
- Deploy: cdr1, cdr2, cdr3 (one codebase, #944). Without the key no behaviour changes. Files: cdr_app/app/api/record_write.py, cdr_app/app/api/fhir_write.py, cdr_app/app/__init__.py.

## #1064 step 1 deployed 2026-11-27 (dormant)
- 708380a on cdr1/2/3 (image :pre1064). dashboard.pdhc is a second journal writer; DASHBOARD_JOURNAL_WRITE_KEY unset, so the door admits it nobody until rc15 (cdr1 only, D1).

## #1064 step 6 — record.pdhc leaves the write door (2026-11-30, LOCAL, not deployed)
- `record_write.py`: `WRITERS = {dashboard.pdhc: DASHBOARD_JOURNAL_WRITE_KEY}` only. `JOURNAL_SOURCES` keeps both, so dashboard can still version posts record wrote before the cutover. record.pdhc's read entry (`KNOWN_FHIR_SERVICES`, `SERVICE_PATH_PREFIXES`, `READ_ONLY_SERVICE_SOURCES`, `PATIENT_ORG_TAG_SERVICES`, `ON_BEHALF_SERVICES`) unchanged — its lab export needs it. Comments/docs say the door is the journal's, dashboard its only writer.
- Tests: `test_record_writers_1064.py` reworked (record's rows from before step 6 are made with the step-1 map restored for the setup only), new `test_record_is_no_longer_a_writer`, `test_record_cannot_version_even_its_own_old_row`, `test_control_record_back_in_the_map_would_write`; `test_record_stage2_1054.py` and `test_patient_extract_1059.py` write through the door as dashboard.pdhc; new `test_records_own_key_no_longer_opens_the_door`.
- Suite **946 passed** (944 before). Control (PYTHONDONTWRITEBYTECODE=1): record restored to `WRITERS` -> 6 fail.
- No migration, no env change (`RECORD_PDHC_SERVICE_KEY` stays as record's read key). Deploy cdr1/cdr2/cdr3 (one codebase): `cdr_app/app/api/record_write.py`, `cdr_app/app/auth.py`, `cdr_app/app/api/fhir_write.py`, `cdr_app/app/api/fhir_api.py`, `cdr_app/app/__init__.py` (comments only in the last four). Must follow record's step 6 deploy only in the sense that record no longer writes; the order does not matter because record release F already writes nothing.

## #1065 step 8 proof (2026-11-30)
- tests/test_record_vardplan_1065.py: the record door takes dashboard's
  care-plan note with an identifier-only supportingInfo
  (https://request.pdhc.se/fhir/CarePlan|<guid>) and a correction keeps it.
  No cdr code change. Suite 946 -> 948.

## #1072 patient-extract: data_origin + review_status on every item (2026-12-02, LOCAL, not deployed)
- `app/api/patient_extract.py`: each item also carries `data_origin` and `review_status`, read from the item's CURRENT row (live, else last history). Additive: section routing, counts and the `endorsement` routing flag (still deleted before the answer leaves) unchanged. `plans/record_pdhc_extract_contract.md` gained the rule (optional item fields; record's validator unchanged, it allows unknown item keys).
- Tests: `tests/test_patient_extract_origin_1072.py` (3): endorsed/pending/rejected originals carry `patient_generated` + their status, the endorsement row and a lab value carry null/null; required contract keys intact; record.pdhc's own validator (`record.pdhc/app/extract/contract.py`, loaded from the sibling checkout, skipped if absent) accepts the answer.
- Suite 979 -> 1006 passed (+3 mine; +24 from the parallel #1072 approve-batch work in reviews.py/review.py). Control: patient_extract.py at HEAD -> `test_every_item_carries_origin_and_review_status` fails on its assertion.
- Deploy: code only, cdr1/2/3 (one codebase). No migration, no env. Must precede or accompany record.pdhc's #1072 change only for the new presentation; record reads an older cdr exactly as before.

## #1072 POST /api/v1/reviews/approve-batch — bulk vidimering (2026-12-02, LOCAL, not deployed)
- `app/api/reviews.py::approve_batch`: body `{"guids": [...], "note"?}`, the professional's door (`_professional()`, operator bearer; no service key looked at). >200 guids as sent -> 400 `too_many`; empty/non-string -> 400 `invalid_guids`; duplicates collapsed in order. Per guid, scope BEFORE state: not found / not doctor-nurse at `patient_org_guid` -> `forbidden` (flat; each audited `review.denied` with why + `batch_id`, as the single-row path); card row -> `card_row`; not pending -> `already_decided`. Any refusal -> nothing written, `403` if any `forbidden` else `409`, body `{"error":"batch_refused","refused":[{"guid","reason"}]}`. Success `200 {"approved":[{"guid","endorsement_guid"}],"batch_id"}`.
- `app/services/review.py::approve_batch`: one transaction; reuses `_prepare` + `_endorse` (no copied endorsement logic) and writes one `review.approved` per row via the new `_audit_approved` (now also used by single `approve`; snapshot identical, plus `batch_id` in a batch). A concurrent decision makes `_flip` raise -> whole batch rolled back -> 409. `audit_denied` takes an optional `batch_id`. `MAX_BATCH = 200`.
- Listing (`GET /api/v1/reviews`) items gain `display` (`summary_of`: coded display / Ja-Nej / value + unit) so a task answer (no EPS section) reads plainly in the dashboard. Label already = FHIR `code.text` (gateway puts the concept name there).
- Tests `tests/test_review_batch_1072.py` (24): N rows -> N endorsements + N audits with one batch_id; single approve has no batch_id; one foreign / unknown / already-decided / card guid -> nothing written; concurrent decision mid-batch rolls back earlier rows; >200 -> 400; malformed -> 400; no bearer 401; gateway/sim/patientapp keys 401; admin, other unit, other_care, patient, must_change -> 403 and nothing written; listing carries display.
- Suite 979 -> 1006 passed (+24 mine, +3 the parallel patient-extract work).
- Controls (guard reverted, run, restored): scope check -> 2 fail; card check -> 1 fail; MAX_BATCH check -> 1 fail; per-row commit instead of one transaction -> 1 fail; batch_id dropped from the audit -> 1 fail. Pending check removed -> still passes, because `_flip`'s conditional UPDATE refuses the row and the route answers the same 409; the route check is the readable first layer, the UPDATE the binding one.
- Deploy: code only, cdr1/2/3 (one codebase; the routes exist only where CDR_CLINICAL_READ). No migration, no env.

## Patient summary stored in the CDR — Immunization + DeviceUsage; eps writes six types (2026-12-02, LOCAL, not deployed)
Operator 2026-12-02: the patient summary's entries (Varningar=Flag, Allergier=AllergyIntolerance, Läkemedel=MedicationStatement, Vaccinationer=Immunization, Åtgärder=Procedure, Implantat och hjälpmedel=DeviceUsage) are entered on eps.pdhc's "Ändra" page and stored only in the CDR, every change a logged version, the author kept on every entry.
- New tables `immunization`/`immunization_history`, `device_usage`/`device_usage_history` (R5 DeviceUsage, not DeviceUseStatement), built like Flag (0c3450c): model, GUARDED (append-only), migration **3e8b1d6fa47c** (down c9299081d0e0, single head), extractors (Immunization: `patient`, `occurrenceDateTime`, `vaccineCode`; DeviceUsage: `patient`, `timingDateTime` / `timingPeriod.start` / `dateAsserted`, `device.concept`), canonicalisation paths, fhir_api/fhir_read lists, eps read prefixes.
- `record_write.py`: `RECORD_WRITE_TYPES` + MedicationStatement, Immunization, Procedure, DeviceUsage. `WRITER_TYPES["eps.pdhc"]` = the six summary types. `WRITER_TYPES` now lists dashboard.pdhc explicitly with its previous set (Encounter, ClinicalImpression, AllergyIntolerance, Flag) and has NO default: a writer not listed may write nothing (it used to get all of RECORD_WRITE_TYPES, so widening that set would have widened dashboard silently).
- Found and fixed: the door read the patient only from `subject`. R5 AllergyIntolerance, Immunization and DeviceUsage name it `patient`, so an R5-correct allergy from eps (no `subject`) was refused 422; the Flag-day test body carried both fields, which hid it. `_patient_of` now reads either; both present must agree, else 422.
- Author: stored as sent (Flag.author, AllergyIntolerance.participant, MedicationStatement.informationSource, Immunization.performer + informationSource, Procedure.recorder, DeviceUsage.informationSource), in the live row, the served resource and the history row after a new version. The acting professional (X-Operator-User-Guid) is in ingest_raw.payload_json.on_behalf_of_user_guid (joined from the row by ingest_raw_guid) and in the `record.write` audit row's actor_guid. No new meta tag was added.
- Tests: `tests/test_record_patient_summary.py` (31). Suite **1006 -> 1051 passed** (31 new + 14 new parametrised cases from RESOURCES gaining two types).
- Controls (mutated, run, restored): `_patient_of` subject-only -> 8 fail; WRITER_TYPES default-to-all without a dashboard entry -> 5 fail; eps lacking Immunization/DeviceUsage -> 9 fail; no vaccine/device branch in `_primary_code_canonical` -> 1 fail; canonicaliser not splitting dotted specs -> 1 fail; types missing from fhir_read -> 2 fail; author fields stripped before the write -> 6 fail; DeviceUsage time not extracted -> 3 fail.
- Not done: `patient_extract.py` SECTIONS/EXTRACT_TYPES do not include Flag, Immunization or DeviceUsage (record.pdhc's extract contract would have to change with it).
- Deploy: cdr1/2/3 (one codebase), with `flask db upgrade` (3e8b1d6fa47c after c9299081d0e0). eps.pdhc's writes need EPS_RECORD_WRITE_KEY on cdr1 only (unchanged).

## #1093 inkrement 1a (2026-12-11) — cdr: care_plan_guid från basedOn
DEPLOYED cdr1/2/3 (kirurgisk docker cp + build-context + restart; tagg pre1093 rollback; health 200 alla tre).
_extract_per_type_columns sätter nu care_plan_guid för Encounter och ClinicalImpression ur basedOn: CarePlan/<guid>.
Additivt/bakåtkompatibelt (NULL när ingen plan). Kod-only, ingen migration (kolumnen fanns). Full cdr-svit 1053 gröna;
bind-testet faller mot ogjord fix. EJ committad/pushad än. NÄSTA: dashboard skickar basedOn + planval i vårdkontaktsformulären.

## 2026-12-24 — the read log records the purpose a service states
Deployed cdr1 and cdr2 (rollback tag `:pretrend`), not cdr3. `cdr_read_audit.purpose` holds statistics, research
or quality_registry as stated; free text is not stored. On a mirrored CDR a read refused for its purpose is
logged as denied. Suite 1060. Rows from before the deploy have no purpose.

## 2026-12-25: cdr3 and cdrnorrland aligned with cdr2

- Four files (`app/__init__.py`, `app/api/mirror.py`, `app/auth.py`, `app/services/read_audit.py`) layered on the running images; container and source hashes equal git on both. All four CDRs now run the same code.
- The mirror doors answer 403 on cdr3 (no key set). cdr3 smoke 18/18, analyse smoke 9/9, row counts on cdrnorrland unchanged.
- Rollback: image tags `cdr_pdhc_3-app:prealign` (miserver), `cdr_pdhc_2-app:prealign` (Hetzner); tgz `prealign_*` in `~/backups/predeploy/`.
- cdrnorrland cleaned the same day (operator approved the counts): 10 Condition, 10 change_feed, 26,225 cdr_read_audit and 81,398 audit_log rows copied from cdr2, 2 users, 2 dumps, the source archive and an old `.env` copy. One count-checked transaction; append-only trigger re-enabled; 0 rows left naming the 7 patients; 11,400 observations and 50 patients kept. The operator states all 7 are test persons.
- Open: cdr2's keys were on that server 2026-12-21 to 12-25 and are still live; rotation proposed.
- Plan for moving diagnoses to cdr1: `plans/diagnoses_to_cdr1.md` (workspace repo).
- Open: cdr2's purpose rule covers Observation and Patient, not Condition: a service key read Condition with no stated purpose (200).
- Later 2026-12-25: mirror doors take diagnoses (code, status, dates); cdr2 refuses a service that reads Condition with no purpose, except icd11 and eps while the register is still there. Deployed to all four CDRs. cdr 1060, mirror 65 tests. Rollback tag `:prediag`.

## 2026-12-30 — Common Pseudonymised CDR Format v1.0, Phase 1a (branch `feat/pseudonymised-cdr-format-v1`, not merged, not deployed)
- `patient` and `patient_history` gain nullable `birth_month` (1–12), `consent_flags` (JSON) and `federation_token` (String(128), indexed on the live table). Migration `5f1c2a9d7e3b` (on `3e8b1d6fa47c`), additive, idempotent, reversible; existing rows read NULL.
- `POST /api/v1/mirror/target/upsert` takes the three as optional patient fields, refuses bad values with 422, and writes all three every time (a field no longer sent becomes NULL). Patients sent with only the five old fields are stored exactly as before.
- FHIR Patient reads serve them in the body: `birthDate` "YYYY-MM", extensions `urn:pdhc:fhir:extension:consent-flags` and `urn:pdhc:fhir:extension:federation-token`. The generic FHIR write fills the columns from the same body.
- Spec: `cdr_app/docs/pseudonymised_cdr_format.md`, linked from readme.md and the technical manual §4.3b.
- Not done here: mirror.pdhc sending the fields (Phase 1b); `/mirror/source/fetch` unchanged; the CDR does not filter on consent_flags (reader's job, fail-closed).
- Tests: `tests/test_pseudonymised_cdr_format_v1.py` 38 passed (round trip, 16 refused values incl. birth_month 0/13, backward compatibility, fail-closed helper, migration). Full suite 1166 passed (Python 3.12, SQLite). gitleaks: no leaks.
