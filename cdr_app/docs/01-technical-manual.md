# cdr.pdhc — Technical Manual

> **One codebase, five instances (CDR 1–5).** All five run the *identical*
> software and schema. They differ only in configuration — chiefly the
> `CDR_READ_LOCKDOWN` flag (see §3) — and in the data they hold.

## 1. Overview

cdr.pdhc is the platform's clinical data repository. It ingests normalised
observations from the gateways, stores every FHIR resource type in its own
per-type table (with full version history), exposes a FHIR R5 read/search
surface plus a care-delivery clinical surface, and — on CDR 1 only —
forwards concept-mapped data to the Cambio CDR sandbox.

**Ports:** 9046 (Flask/gunicorn, bound to `127.0.0.1`), 9047 (PostgreSQL),
9048–9049 reserved. Health at `GET /healthz` (also `GET /api/v1/health`).

## 2. Storage model — per-FHIR-type tables

The authoritative store is a **set of per-resource-type tables**, one live
table per FHIR type plus a matching `*_history` twin. This replaced the old
three-layer (`raw → standard → canonical`) design; the old tables still
exist but are legacy (see §2.3).

### 2.1 Per-type live + history tables

`app/models/resources.py` builds, from a single `RESOURCES` list, one live
ORM model and one history model for each of these ten FHIR R5 types:

| FHIR type | Live table | History table |
|-----------|-----------|----------------|
| Patient | `patient` | `patient_history` |
| Observation | `observation` | `observation_history` |
| QuestionnaireResponse | `questionnaire_response` | `questionnaire_response_history` |
| Condition | `condition` | `condition_history` |
| MedicationStatement | `medication_statement` | `medication_statement_history` |
| MedicationRequest | `medication_request` | `medication_request_history` |
| AllergyIntolerance | `allergy_intolerance` | `allergy_intolerance_history` |
| Procedure | `procedure` | `procedure_history` |
| Encounter | `encounter` | `encounter_history` |
| DiagnosticReport | `diagnostic_report` | `diagnostic_report_history` |

Every live table shares these common columns:

```
guid, patient_guid, org_guid, code_canonical, effective_at, raw_json,
source, source_request_id, meta_tag, version_id, sync_group_id,
mapping_version, etag, received_at, created_at, updated_at
```

plus a few type-specific columns (e.g. `observation` adds `value_quantity`,
`value_unit`, `value_string`, `value_code`, `status`; `patient` adds
`identifiers`, `names`, `gender`, `birth_date`, `active`). The full FHIR
resource is always kept verbatim in `raw_json`; the extracted columns exist
only to index and search.

**Time fields (#294 RFC E1):** `effective_at` is the clinical measurement
time; `received_at` is when the platform first saw the payload; `created_at`
is when this row was written; `updated_at` is the last version bump.

**History tables** carry the same columns (minus the live-only ones) plus
`superseded_at` and `superseded_by_request_id`. The primary key is the
composite `(guid, version_id)` — one row per historical version.

**`code_canonical`** is the concept key a row is searched by. On live CDR 1
it is dominantly the **Path-B embedded-GUID form** `urn:pdhc:concept/<guid>`
— the plan.pdhc Concept GUID is the last path segment. Display resolution
parses that GUID out and looks it up via plan.pdhc (see §6.2).

### 2.1c The patient's care unit on record.pdhc's Observation reads (#1061)

On a `GET /api/v1/fhir/Observation` search, read, `_history` or vread made with
**record.pdhc's key only**, each Observation carries
`meta.tag {system: "urn:pdhc:patient-org-guid", code: <patient_org_guid>}` -
the patient's care unit at order time (#768/#809), never `org_guid` (the
performer). record reads organisation-blind with its read-only key and applies
spärr itself (eps care-access-check per author unit); this is the author unit.
The tag goes on a copy: the stored `raw_json` is never modified. A row with no
`patient_org_guid` gets no tag, and a stored tag in that system is replaced,
not duplicated. Every other caller sees exactly the stored body
(`fhir_read.PATIENT_ORG_TAG_SERVICES`). record strips the tag before export.
Tests: `tests/test_patient_org_tag_1061.py`.

### 2.1b Every history is append-only; ClinicalImpression; observation versions (#1054)

- **History guard on all eleven types** (`app/models/history_guard.py`,
  `GUARDED`): an ORM event refuses UPDATE/DELETE of any `*_history` row and a
  trigger (Postgres + SQLite) refuses them in raw SQL. `install()` refuses to
  start if a history model is missing from `GUARDED`. The one escape is
  `history_purge()` (DELETE only, its own transaction; on psql
  `BEGIN; SET LOCAL cdr.allow_history_purge = 'on'; DELETE ...; COMMIT;`).
  UPDATE is refused even then. Measured before widening: nothing in any repo
  updates or deletes a history row.
- **`version_written_at`** on every `*_history` table: when that version was
  written (the live row's `updated_at` when it was superseded). NULL on rows
  from before #1054.
- **`ClinicalImpression`** (the medical decision, record.pdhc plan s4.1):
  `clinical_impression` + `_history`, common columns plus `status`,
  `encounter_guid` (indexed), `date_at`, `performer_guid`. `effective_at` =
  `effectiveDateTime` / `effectivePeriod.start` / `date`. FHIR read, vread,
  `_history`, search by `patient` and `encounter` (`encounter=` on a type
  without the column is a 400). Written ONLY through `/api/v1/record` (§5.2c);
  the generic FHIR write path and the Bundle answer 403.
- **Observation status and versions on ingest.** `status` must be one of
  `preliminary, final, amended, corrected, entered-in-error` (else 422
  `invalid_observation_status`; absent is still accepted on a NEW observation).
  A report whose `fhir_resource.id` equals a stored observation becomes
  **version n+1**: the current row is copied to `observation_history`, the
  live row is rewritten as the new version (`version_id`, `etag W/"n"`,
  `meta.versionId`, the new `ingest_raw_guid` and `received_at`), and a
  `change_feed` `update` is emitted. Context columns the correction omits
  (`patient_org_guid`, `org_guid`, `transaction_guid`, `care_plan_guid`,
  `data_origin`) keep their previous value. A report identical to the stored
  body is not a version. Refused with **409** (`status: conflict`, nothing
  stored): `status_regression` (final/amended/corrected -> preliminary),
  `observation_entered_in_error` (nothing follows it),
  `observation_id_conflict` (another patient), `observation_source_conflict`
  (another service), `review_locked` (#1044 rows). A new version without a
  status: 422 `observation_status_required`.
- **`ingest_raw.headers_json` never holds credentials** (`safe_headers`):
  `X-Service-Key`, `Authorization`, `Cookie`, `X-SSO-Client-Secret` and
  `Proxy-Authorization` are dropped. Rows written before #1054 hold the
  calling service's key in clear.
- **R5 `Encounter.class`** (a list of CodeableConcept) is read; it used to
  crash the writer (R4's single Coding still works).

### 2.2 Cross-cutting tables

- **`sync_group`** — one row per logical clinical fact, linking the FHIR and
  openEHR representations. The openEHR side is a reserved placeholder today
  (bidirectional mapping deferred); the `sync_group_id` is minted now so the
  wiring is ready.
- **`change_feed`** — append-only event log; one row (`create`/`update`/
  `delete`) is emitted on every per-type write. Consumers poll it via
  `GET /api/v1/fhir/events` (§4.2).
- **`cdr_audit_plan_miss`** — a canonical URI returned by xlate.pdhc that no
  active plan.pdhc Concept references. Bookkept for out-of-band review.
- **`cdr_audit_whole_system_accept`** (#872) — the mirror of the row above:
  a canonical URI plan.pdhc accepted at **system** granularity rather than per
  code, because its canonical library is flagged `whole_system_answer_space`
  (`icd11-mms`, and `icd10` since 2026-11-02). plan answered `result: true`
  *without having been asked about that particular code* — an adoption
  statement about the code system, not a membership test. Deduped on
  `canonical_uri` with `seen_count`, like its sibling. One table says what plan
  REFUSED, the other what it assented to on system grounds; read together they
  answer "on what basis is this code in the repository?". Nothing is
  backfilled — the audit starts at first sighting after deploy.
- **`cdr_read_audit`** (X1 #407/#443) — one row per patient-touching FHIR
  read: caller service/user, org guids, route, resource type, patient guid,
  rows returned, HTTP status, and the session/role/purpose/access-basis
  tuple. Machine reads carry `caller_service` with a NULL role tuple.

  **Since #984 (operator 2026-11-17) this is THE ONE access log for
  diagnoses** (icd11.pdhc's own `read_audit` is no longer written). Migration
  `a9b8c7d6e5f4` adds three nullable columns:
  `on_behalf_of_user_guid` (String 36, indexed), `outcome` (String 16:
  `served` / `denied` / `break_glass`; rows from before the migration are
  NULL = served) and `detail` (JSON metadata: `reason`, `as_of`, `scope`,
  `refusal_code`, `action`, `resource` — never clinical content).

  - **On-behalf headers**, accepted ONLY from a service in
    `app/services/read_audit.py::ON_BEHALF_SERVICES` (`icd11.pdhc`,
    `dashboard.pdhc`); from anyone else they are ignored with a WARNING:
    `X-Operator-User-Guid` -> `on_behalf_of_user_guid` (a recorded CLAIM of
    the calling service, like `X-Operator-Session-Id`; `caller_user_guid`
    still only holds identities the CDR verified itself);
    `X-Access-Basis: break_glass` + `X-Break-Glass-Reason` (URL-encoded,
    <= 500 chars decoded; longer is cut and flagged `reason_truncated`) ->
    `outcome=break_glass`, `detail.reason`.
  - **Break-glass fails closed.** Every logged read is confirmed in the
    response header `X-CDR-Read-Audit-Id`. For an accepted break-glass
    request whose log write failed, an `after_request` hook replaces the
    answer with `503 BREAK_GLASS_AUDIT_UNAVAILABLE` (no data). Ordinary reads
    keep the best-effort posture (a failed write is a WARNING).
  - `$at` reads record `detail.as_of`; a search with a single `?patient=` is
    logged against that patient.
  - **`POST /api/v1/read-audit/events`** (`app/api/read_audit_events.py`) —
    a refusal made upstream that never reached the CDR. Service key from an
    `ON_BEHALF_SERVICES` source only (other services 403
    `SERVICE_NOT_PERMITTED`, operator sessions 403 `SERVICE_KEY_REQUIRED`).
    Body `{"patient_guid","user_guid","outcome":"denied"|"break_glass",
    "route","detail":{...}}`, validated strictly (unknown field or detail key,
    non-string detail value, overlong value, missing reason on break_glass ->
    400 with a `code`). One INSERT, no repository table read; `response_status`
    403 for denied; `detail.recorded_via = "event"`. 201 `{"id","outcome"}`;
    a failed write is 503 `AUDIT_WRITE_FAILED`, never swallowed. It is the
    one write path `dashboard.pdhc` (read-only, #760) is admitted to
    (`auth.READ_AUDIT_EVENTS_PATH`).
  - **Append-only** (`app/models/read_audit_guard.py`): ORM events refuse
    UPDATE/DELETE of a `ReadAudit` row and a trigger (Postgres + SQLite, same
    DDL as `history_guard.ddl_for`) refuses them in raw SQL. The only escape
    is the platform's one escape, `history_purge()`, which opens DELETE for
    its own transaction and never UPDATE. No production code uses it here.

### 2.3 Legacy tables (read-mostly)

The pre-platform-plan tables remain in place: `ingest_raw`, `fhir_resources`,
`openehr_compositions`, `health_observations`, `activities`, plus
`clinical_context`, `dedupe_registry`, `loinc_archetype_map`, `service_keys`,
`users`, `audit_log`, `cambio_patient_map`, `cambio_delivery_log`.

The **flat ingest path** (§4.1) still writes several of these — `ingest_raw`
(immutable payload + SHA-256), `fhir_resources`, an `openehr_compositions`
row generated by the transformer, `clinical_context`, `dedupe_registry`,
`cambio_delivery_log`, `audit_log` — because they back dedup, provenance and
Cambio delivery. But the **read/search surface no longer reads them**: step
3.5 of the flat ingest (#295) mirrors each Observation into the per-type
`observation` table, and all FHIR reads hit the per-type tables. So the
legacy standard/canonical tables (`fhir_resources`, `openehr_compositions`,
`health_observations`, `activities`) are effectively write-through legacy for
provenance, not the query store.

**Table count is 38 on CDR 1** (37 on cdr2/cdr3), not 13: 10 live + 10 history
+ 5 cross-cutting (`sync_group`, `change_feed`, `cdr_audit_plan_miss`,
`cdr_audit_whole_system_accept`, `cdr_read_audit`) + 13 legacy/infra tables.
`cdr_audit_whole_system_accept` exists on CDR 1 only so far (migration
`c8d9e0f1a2b3`, applied 2026-11-02); cdr2/cdr3 are one migration behind.
Counts exclude `alembic_version`.

## 3. The five CDRs and `CDR_READ_LOCKDOWN` (#293)

The single most important config difference between instances:

- **CDR 1 (`cdr.pdhc.se`)** — production clinical repository.
  `CDR_READ_LOCKDOWN=false`. Gateway writes real provider observations
  directly to CDR 1 (per SSOT), and CDR 1 forwards to Cambio.
- **CDR 2–5 (`cdr2…5.pdhc.se`)** — analysis instances.
  `CDR_READ_LOCKDOWN=true`. Populated with synthetic cohorts; only the
  analyse layer reads them.

**Under lockdown** (`_is_read_path` in `app/auth.py`), the read endpoints
(`/api/v1/fhir/*`, `/api/v1/openehr/*`, `/api/v1/stats`, `/api/v1/cambio/*`,
`/api/v1/clinical/*`) accept **only** the analyse-layer reader identities
`dashboard.pdhc` and `analyse.pdhc`. All other trusted services may still
**write**; they just cannot read a locked-down CDR. CDR 1, with the flag
false, serves reads to any valid trusted reader.

## 4. Data flow

### 4.1 Flat ingest (legacy wire, gateway → CDR 1)

`POST /api/v1/ingest` and `POST /api/v1/ingest/batch` (max 100). Service-key
auth via `KNOWN_SERVICES` (§5.1). Body must carry `patient_guid` and may
carry `fhir_resource`, `openehr_composition`, `canonical`, and
`clinical_context` blocks. `IngestPipeline.process` runs:

1. **Deduplicate** — SHA-256 of the payload vs `dedupe_registry` (scoped by
   source service). A repeat returns `200 {"status":"duplicate"}`.
2. **Store raw** — immutable `ingest_raw` insert.
3. **Store standard** — write the FHIR resource to `fhir_resources`; store or
   (from FHIR) **generate** an `openehr_compositions` row via the transformer
   (§6.1). If only openEHR arrived, generate the FHIR side.
   **3.5 Mirror to per-type** (#295) — build and insert the live
   `observation` row (this is what search reads).
4. **Store canonical** — `health_observations` or `activities` (legacy).
5. **Store context** — the canonical 12-field `clinical_context` row.
6. **Register dedupe** — add the hash to `dedupe_registry`.
7. **Enqueue Cambio** — create `cambio_delivery_log` rows (`pending` if a
   concept reference is present, else `skipped`). The X2 operator session id
   (`X-Operator-Session-Id`) is captured for later replay.
8. **Audit** — write `audit_log` with correlation id and client IP.

Returns `202 accepted`, `200 duplicate`, or `422 rejected`.

`GET /api/v1/ingest/by-source-id/<source_system_id>` (service-key,
source-scoped) confirms a prior delivery landed.

### 4.2 FHIR write (per-type path)

`POST /api/v1/fhir/<Type>`, `PUT /api/v1/fhir/<Type>/<guid>` (optimistic
concurrency via `If-Match`), and `POST /api/v1/fhir/Bundle` (transaction =
atomic; batch = per-entry). Each entry runs:

```
canonicalise → dedup-lookup → insert-or-update-with-history →
sync_group → mapping_version → change_feed
```

Canonicalisation resolves codings to a `code_canonical` (via xlate.pdhc /
plan.pdhc). A body carrying an `id` upserts by that id (FHIR "update as
create"), version-bumping and pushing the prior row to `*_history`. Error
outcomes: `422 xlate_miss`, `422 plan_miss` (also bookkept to
`cdr_audit_plan_miss`), `412` on stale `If-Match`, `503 transient` when xlate
or plan is unreachable.

On the **accept** path, a coding that plan assented to on whole-system grounds
(its answer carried `whole_system: true`) is bookkept to
`cdr_audit_whole_system_accept` (#872) on **both** accept branches — the
termbank-prefixed one and the xlate-translated one. The write proceeds either
way; the row records the *basis*, so a later reader can tell an individually
verified code from one admitted because its whole classification is adopted.

### 4.2b Clinical Note v1.0 (T-0013)

A Clinical Note is an Observation with 1..1024 characters of text in
`valueString`. dashboard.pdhc creates notes through `/api/v1/record` (§5.2c).
`app/services/clinical_note.py` recognises one by the plan concept GUID
`00000000-0000-4000-8000-00000000c101` in `code`, and by nothing else
(`is_clinical_note`, the same rule as dashboard.pdhc). A note is also coded LOINC
`34109-9` ("Note") and categorised `clinical-note`, but those alone do not make
one. The privacy guards are wider: **any** of the three markers holds the note
back (`may_be_clinical_note`; `sql_may_be_note` is the same rule in SQL). They
are the FHIR reads for analysis callers, the EPS review queue and export, the
mirror's source door, the external read door and the Cambio block (§7).

**Who does not get a note (T-0022).** On `/api/v1/fhir/*`, `analyse.pdhc` and
every person who is not a system administrator (they are admitted through the
analysis phase) are answered as if notes did not exist: `404` on the instance,
its history and vread; absent from search, `_pdhc_counts`, `_has`,
`_revinclude`, `$everything` and `/events`. `dashboard.pdhc`, `record.pdhc` and
the other services read notes as before.

Every write route (`/ingest`, `/fhir/*`, `/record`) answers `422`
and stores nothing when:

- the text is missing, blank or longer than 1024 Unicode characters;
- the header (extension `urn:pdhc:fhir:extension:clinical-note-header`, or
  `code.text`) is present but not 1..120 characters;
- no CarePlan is named (see below);
- the status is not `final` (`amended`, `corrected` and `entered-in-error` are
  accepted so that a stored note can be corrected or withdrawn, #1054). No
  status at all is stored as `final`;
- on `/ingest`, the Observation has no `id` (it would get no live row and no
  change-feed event);
- on `/ingest`, `review_required` is true (`clinical_note_review_not_allowed`,
  on any marker). A note is vidimerad in dashboard.pdhc, never reviewed for the
  EPS (§4.4b); the EPS export also leaves out any row that may be a note.

Text and header are trimmed before counting and storing. In a batch the entry
is `rejected` and the batch answers `200`, as for any other entry. Refusals
never repeat the text or header.

`care_plan_guid` on the row comes from the clinical context, else from
`basedOn` (`CarePlan/<guid>`). A note with neither is refused:
`422 clinical_note_care_plan_missing`. This also holds for a correction or
withdrawal. The `/fhir/*` and `/record` routes have no clinical context, so
there `basedOn` is required. The reads stay tolerant and show a missing
CarePlan as "not recorded". Feed events carry `care_plan_guid`; for a note written
through `/fhir/*` or `/record` they also carry `status`, `patient_org_guid`, `data_origin`
and `source`.

`/recent-observations`, `/clinical/patient/<guid>/series` and
`/clinical/observation/<guid>` return `clinical_note` = `{header, origin,
author, author_org_guid, care_plan_guid}`, null on every other row.
The mirror's source door neither lists nor sends a note (T-0022); should one
get there anyway, only its codes are sent, never `code.text`.

Migration `c1010a1b2c3d` widens `observation(_history).value_string` from 512
to 1024. **Run it before any producer sends notes:** Postgres refuses a longer
note otherwise.

### 4.2c Signals derived from a Clinical Note (T-0023)

A note's text never leaves cdr1. `app/services/note_extractor.py` reads it here
with fixed Swedish and English word rules (no network, no model) and stores six
coded Observations per note version. `mirror.pdhc` copies those for analysis.

| Concept (`00000000-0000-4000-8000-00000000…`) | Name | Value |
|---|---|---|
| `c201` | Note: Symptom Worsening | `valueBoolean` |
| `c202` | Note: Medication Adherence Issue | `valueBoolean` |
| `c203` | Note: Follow-up Requested | `valueBoolean` |
| `c204` | Note: Red Flag Mentioned | `valueBoolean` |
| `c205` | Note: Length Bucket | `short` (1–100 characters), `medium` (101–400), `long` (401–1024) |
| `c206` | Note: Origin Type | `scheduled`, `spontaneous` (also when the note does not say) |

Coded values use the system `https://plan.pdhc.se/api/v1/lookup/values`.

**Run it** just before mirror.pdhc, by hand or on a cron:
`docker exec cdr_pdhc_app flask extract-notes [--dry-run] [--limit N]`.
It prints counts, never text: `notes_scanned`, `observations_created`,
`observations_skipped_existing`, `observations_withdrawn`, `dry_run`.
`--limit` caps the notes extracted, so repeated runs work through a backlog.

**Rules** (`RULESET_VERSION = deterministic-v1.0.0`, word lists in `TERMS`). A
mention is true unless a negation (`ingen`, `inte`, `ej`, `utan`, `no`, `denies`, …)
is among the three words before it. The window stops at the end of a sentence or
line and at `men` / `but`. One mention that stands is enough. Known limits: a
negation further back is missed ("ingen feber, bröstsmärta eller andnöd" gives a
red flag for `andnöd`), so is one after the word, and a conditional ("kontakta
oss vid försämring") counts as a mention. **Change the version whenever a rule
changes**; every note is then extracted again and the old rows are withdrawn.

**Operations:** bumping `RULESET_VERSION` withdraws every derived row of the old ruleset at once.
The next mirror run may stop at its mass-delete guard and need `mirror.pdhc --allow-mass-delete`.

**The row.** `source` = `cdr.pdhc/note_extract`; `data_origin` and
`review_status` are null; patient, organisations, CarePlan, author organisation
and `effectiveDateTime` are the note's. `derivedFrom` names the note, `meta.tag`
holds `urn:pdhc:tag:derived` = `note-extract-v1`, and the extension
`urn:pdhc:fhir:extension:extractor-version` the ruleset. There is no
`valueString`, `value_string` or note header. The guid is computed from (note guid, note
version, concept, ruleset), and `source_request_id` is the SHA-256 of the same
four, so a second or overlapping run stores nothing twice.

**Which notes.** Status not `entered-in-error` or `cancelled`, a known patient,
and not simulated (`sim.pdhc`, or any `sim_run_id`): a derived row carries this
CDR's own source, and would otherwise bring simulated data past the mirror's
producer list. The exception is a run named in `CDR_ALLOW_MIRROR_SIM_RUN_IDS`
(§4.2d).

**Corrected or withdrawn notes.** The next run sets the rows of a note version
that is no longer current to `entered-in-error` (a new version, history kept).
The mirror then stops listing them and removes its copies.

**Where they do not go:** Cambio (§7), the external read door, the patient
extract (§7c) and the four `/clinical/*` reads (§4.4), where they are not counted
either and a derived guid gives 404. Any `urn:pdhc:tag:derived` tag on an inbound
Observation is removed before it is stored, so a sender cannot use it to hold an
ordinary observation back. Feed events carry `source`, on which dashboard.pdhc's vidimering
sync skips them.

### 4.2d Simulated runs through the mirror (T-0039)

For an end-to-end demonstration only. Rows from `sim.pdhc` stay out of
`flask extract-notes` and of the mirror's source door, unless cdr1's `.env` names
their run:

`CDR_ALLOW_MIRROR_SIM_RUN_IDS=<sim_run_id>[,<sim_run_id>…]`

- **Default empty: no run is allowed.** Only exact ids count (letters, digits,
  `.`, `_`, `:`, `-`, at most 64). `*` and anything else is ignored with a
  warning in the log.
- **The run of a row** is read from `clinical_context.sim_run_id` and from
  `meta.tag`: `https://sim.pdhc.se/CodeSystem/synthetic/run` (`code`), and
  `https://cdr.pdhc.se/CodeSystem/sim` (`display`), which this CDR stamps from
  `X-Sim-Run-Id`. There is no run column on the FHIR tables. A row that names no
  run, or two different ones, stays out.
- **What passes:** the run's Observations and Conditions in the manifest and
  fetch, and c201..c206 from its Clinical Notes. The derived rows keep
  `source` = `cdr.pdhc/note_extract` and carry the run id in `meta.tag`.
  Consent is still decided per patient by mirror.pdhc.
- **What never passes:** a Clinical Note through the mirror, and any simulated
  row to Cambio (§7). Neither rule reads this setting.
- **Patients** are fetched by guid whoever wrote them, as before: mirror.pdhc
  asks only for the patients of rows in the manifest. CarePlans are not mirrored.
- **Turn it off** by emptying the value and recreating the app container. The
  source door stops listing the run at once, the next `flask extract-notes`
  withdraws its signals, and the next mirror run removes the copies (its
  mass-delete guard may need `--allow-mass-delete`). In the target a copied row
  has `source` = `mirror.pdhc` and nothing that says it is simulated.

### 4.3 FHIR read / search

All under `/api/v1/fhir/` (`app/api/fhir_read.py`), reading the per-type
tables:

| Endpoint | Purpose |
|----------|---------|
| `GET /<Type>` | Search (see params below) |
| `GET /<Type>/<guid>` | Instance read (ETag) |
| `GET /<Type>/<guid>/_history` | Version list Bundle |
| `GET /<Type>/<guid>/_history/<vid>` | vread a specific version |
| `GET /Patient/<guid>/$everything` | Patient compartment Bundle |
| `GET /events` | `change_feed` long-poll (`?since=<seq>`) |
| `GET /metadata` | FHIR CapabilityStatement |

**Search parameters** are FHIR-standard (not the old `patient_guid` /
`loinc_code`):

- `patient` / `subject` — accepts `Patient/<guid>` or a bare guid.
- `code` — `system|code` (equality-matched against the indexed
  `code_canonical`) or a bare code (suffix match).
- `date` — FHIR prefix syntax `ge` / `le` / `gt` / `lt` / `eq`.
- `_id`, `_tag` (`system|code` against `meta_tag`), `_count` (cap 30000,
  default 100, most-recent-first by `effective_at`).
- `_has` reverse-chain, e.g. `_has:Observation:patient:code=<code>`.
- `_include` / `_revinclude` (e.g. `Observation:patient`).
- Chained `patient.identifier=<system>|<value>` (also `subject.identifier`).

Every read is org-scoped (Rule 24, §5.3), consent-filtered (§5.4), and
written to `cdr_read_audit`.

> Group aggregations (`$stats`, `$agp`) were moved out to the analyse layer
> (dashboard.pdhc) in the CDR1/analyse split (#289). CDR 1 is pure storage;
> analyse fetches raw Observations via search and aggregates locally.

### 4.3b The pseudonymised patient (Common Pseudonymised CDR Format v1.0)

The full specification is [pseudonymised_cdr_format.md](pseudonymised_cdr_format.md).
`patient` and `patient_history` carry three nullable columns (migration
`5f1c2a9d7e3b`): `birth_month` (1–12), `consent_flags` (JSON, six keys) and
`federation_token` (HMAC hex, indexed). `POST /api/v1/mirror/target/upsert`
accepts them as optional patient fields and refuses bad values with 422. A
read serves them in the FHIR body: `birthDate` `"YYYY-MM"`, and the extensions
`urn:pdhc:fhir:extension:consent-flags` and
`urn:pdhc:fhir:extension:federation-token`. Absent or null `consent_flags`
means no consent (fail-closed); the reader enforces it, the CDR does not filter.

### 4.4 Care-delivery clinical read surface (#468)

`app/api/clinical_read.py`, mounted at `/api/v1/clinical`. This serves the
rebuilt single-patient **clinical** dashboard (#462), which reads CDR 1 under
a **care-delivery** legal basis (vårdrelation + spärr), *not* the
analysis-consent basis:

| Endpoint | Returns |
|----------|---------|
| `GET /clinical/patients` | The org's patients that have Observation data, with counts |
| `GET /clinical/patient/<guid>/summary` | Per-concept counts + unit + first/last seen |
| `GET /clinical/patient/<guid>/series` | Time-series points (optional `code`, `from`, `to` filters) |

Guard (`_care_delivery_guard`): the request **must** carry
`X-Access-Purpose: care-delivery` **and** the service identity must be
`dashboard.pdhc`. Because the service blob is `is_su_admin`, the shared FHIR
org-filter would leak all orgs — so these endpoints do their **own** explicit
org scoping from the forwarded `X-Org-Guids` / `X-Is-Admin` headers (the
operator's affiliation care-unit guids). Consent (#422) is **bypassed** here:
a patient may be treatable while having declined research. Series points
carry `org_guid` so the dashboard can apply spärr (per-clinic blocks) on its
side. Concept display names are resolved via plan.pdhc (#471), fail-open.

**Scope predicate since #1044.** For a non-admin, all four routes
(`/patients`, `/patient/<g>/summary`, `/patient/<g>/series`,
`/observation/<g>`) apply one filter, `_apply_org_scope`:

    patient_org_guid IN (X-Org-Guids)  OR  org_guid IN (X-Org-Guids)

The first clause is the rule: the patient is listed at one of the operator's
care units. It is `auth.patient_scope_clause`, the same function the FHIR
read's Rule 24 filter calls, so the service has one definition of that
predicate. The second clause is the predicate these routes had on their own
until #1044 (the performer); #818 repointed the FHIR read and did not reach
this module. It is kept so that no row visible before disappears, and it is
the only way a row with no `patient_org_guid` is reached by a non-admin. A
row whose `patient_org_guid` is NULL is never in a care unit's scope through
the first clause. No `X-Org-Guids` and no admin: nothing. Admin
(`X-Is-Admin: 1` + reason) is unchanged. Before #1044 a patient-app answer
(performer = the patient app's organisation) was invisible to the treating
clinician here.

### 4.4b Review of patient-reported answers, and the endorsement row (#1044)

Clinical repository only: the routes are registered under the same role flag
as §4.4 (`CDR_CLINICAL_READ`). An analysis CDR (cdr2, cdr3) has none of them
and its ingest refuses `review_required` with `review_not_available_here`.

**Storage.** Six nullable columns on every per-type live table and its history
(migration `d5e6f7a8b9c0`, additive, no backfill, no rewrite):

| Column | Meaning |
|--------|---------|
| `review_status` | NULL = not subject to review. `pending`, `endorsed`, `rejected`: set on the ORIGINAL |
| `review_reason` | Text, required on a rejection |
| `reviewed_by_user_guid`, `reviewed_by_name`, `reviewed_at` | Who decided (on the original); the author (on the endorsement row) |
| `endorses_guid` | On the ENDORSEMENT row: the original's guid |

`clinical_context` has no copy: the status changes once and has one home. The
untouched submission is `ingest_raw.payload_json`, as for every ingest.

**Ingest.** `review_required: true` in the clinical context (or at the top
level) sets `review_status = 'pending'` on the live observation row. It
requires `data_origin = 'patient_generated'`, a JSON boolean, and a FHIR
Observation with an id that is not already stored; each failure is a named 422
(`review_required_without_patient_generated`, `invalid_review_required`,
`review_required_needs_observation`, `review_required_guid_exists`) and
nothing is stored. Optional `clinical_context.group` (a string, at most 64
characters) names the repeating-group instance the answer belongs to; it is
kept in `clinical_context.resolved_context_json["group"]`.

**Which organisation the gate scopes on: `observation.patient_org_guid`.** The
organisation the patient was listed at in eps when the request was made
(request.pdhc snapshots it, gateway forwards it as
`clinical_context.patient_org_guid`). It is the column the FHIR read filter
(#818) and the external read door scope on. `org_guid` is the PERFORMER (for a
patient-app answer, the patient app's own organisation) and is not used. A row
with no `patient_org_guid` can be listed by an admin and decided by nobody.

**Routes** (mounted at `/api/v1/reviews`; the request loader does not
authenticate them, the blueprint does):

| Route | Auth | Gate |
|-------|------|------|
| `GET /api/v1/reviews?status=pending\|endorsed\|rejected\|all[&patient_guid=][&limit=]` | `Authorization: Bearer <operator's SSO token>`, validated with sso on every request | `user_type = professional`, no forced password change. Sees originals whose `patient_org_guid` is a care unit where the caller's affiliation has role `doctor` or `nurse`. SU admin sees all. Anyone else: 403 `no_review_scope` |
| `POST /api/v1/reviews/<guid>/approve` body `{"value": <optional amended>, "note": "<optional>"}` | same | Affiliated to the row's `patient_org_guid` as `doctor` or `nurse`. Admin alone is not enough. 201 `{endorsement_guid, amended}` |
| `POST /api/v1/reviews/<guid>/reject` body `{"reason": "<required>"}` | same | Same gate. 422 `reason_required` without a reason. 200 |
| `GET /api/v1/reviews/by-patient/<patient guid>` | `X-Source-Service: patientapp.pdhc` + `X-Service-Key` (§5.2b) | That key only. 401 otherwise |

A decision on a guid that does not exist, on a row that is not a review item,
or on a row outside the caller's care units gets the same 403 body. A second
decision is 409 `already_decided`, told only to a caller inside the scope. No
service key opens the three professional routes.

**Approval** is one transaction: a conditional UPDATE flips the original
(`WHERE review_status = 'pending'`, so two simultaneous decisions cannot both
win), then the endorsement is written: a new `observation` row with a new
guid, the original's patient, concept, clinical time, transaction and patient
organisation, the original's value or the amended one, `data_origin` NULL,
`endorses_guid` = the original, `org_guid` = the endorsing care unit,
`reviewed_by_*` = the professional, `source = cdr.pdhc/review`; plus its own
`ingest_raw` and `clinical_context` rows (`author_org_guid` = the care unit).
Its FHIR carries `derivedFrom` -> the original, the unit and the professional
as `performer`, and no patient-generated tag. The flip writes only
`review_status`, `review_reason`, `reviewed_by_user_guid`, `reviewed_by_name`
and `reviewed_at`; the original's value, timestamps (including `updated_at`),
origin and raw FHIR are unchanged. An amended value must be of the original's
kind (number, text, yes/no, date) within the column limits, else 422.

The generic FHIR write path refuses (409) to rewrite an original or an
endorsement.

**Audit.** `audit_log`: `review.approved` and `review.rejected` in the same
transaction as the decision (actor, patient, original, endorsement, care unit,
role; no clinical value), `review.denied` for a refused decision (no patient).
The list and the patient-status read write `cdr_read_audit`.

**Readers.** `/clinical/patient/<g>/series` points and
`/clinical/observation/<g>` (`review` block) carry `review_status`,
`endorses_guid`, `reviewed_by_user_guid`, `reviewed_by_name`, `reviewed_at`,
always present, null when not applicable.

**EPS derivation.** `flask export-eps-endorsements [--patient GUID] [--out FILE]`
writes the JSON eps.pdhc derives from: endorsement rows only (`endorses_guid`
set AND `data_origin` NULL). An original is never in it, whatever its status.

### 4.4c The patient card: section versions (#1049)

Contract `plans/patient_app_contract.md` s7.4. Clinical repository only, like
§4.4b; an analysis CDR refuses a card answer with `review_not_available_here`
(a card answer is always a reviewed one) and has none of the routes.

**Storage.** Two more nullable columns beside the review columns, on every
per-type live table and its history (migration `e6f7a8b9c0d1` on
`d5e6f7a8b9c0`, additive, no backfill): `card_section` (`allergy`,
`medication`, `history`, `vaccination`, `contact`) and `card_version` (the
uuid the patient app mints for one send of one section). One index per live
table, `ix_<t>_card_version`. `review_status` gains `superseded`.

**Ingest.** gateway's s7.3 path sends, per answer, the s3.2 review context
plus `clinical_context.card_section` + `card_version` (also accepted flat).
No `service_request_guid`, care plan or contract is needed: nothing in the
ingest requires one, and v2 has no care order. Named 422s, nothing stored:
`incomplete_card` (one without the other), `invalid_card_section`,
`invalid_card_version` (not a uuid; stored lower-case canonical),
`card_requires_review` (no `review_required: true`), `card_section_mismatch`
(the linkId's prefix is another section), `card_needs_patient_org` (no care
unit: nobody could decide it), `card_version_conflict` (the version already
belongs to another patient, section or care unit) and `card_version_closed`
(the version is already decided or superseded). A performer of type
`Patient` (or a `Patient/` reference) is never read as `org_guid`: the
patient is not an organisation, so a card answer has `org_guid` NULL.

**Latest wins.** Storing a card answer marks every PENDING row of the same
patient and `card_section` with ANOTHER `card_version` as `superseded`
(`reviewed_at` = this ingest's receipt time, no reviewer, no reason), in the
ingest's own transaction. Rows of the same version, endorsed or rejected
versions, other sections, other patients and v1 answers (no
`card_section`) are untouched. "Older" means stored earlier; the CDR has no
other ordering.

**Routes** (same blueprint, same door and gate as §4.4b):

| Route | Gate / result |
|-------|---------------|
| `GET /api/v1/reviews/cards?status=pending\|endorsed\|rejected\|superseded\|all[&patient_guid=][&limit=]` | Doctor/nurse sees versions at their units, admin all, else 403 `no_review_scope`. `{items: [{card_version, patient_guid, patient_org_guid, section, status, submitted_at, decided_at, reason, rows: [{guid, link_id, group, label, value, display}], endorsed: {card_version, reviewed_at, rows: [... + original_guid]} \| null, can_decide}], total, limit, truncated}`. `endorsed` is the version currently in force for that patient and section (endorsed last, by `reviewed_at`), with the values care ENDORSED, for the diff; null when none or when it is the item itself |
| `POST /api/v1/reviews/cards/<card_version>/approve` body `{"amend": {"<row guid>": <value>}?, "note"?}` | Affiliated to the version's care unit as doctor/nurse. One endorsement row per row (§4.4b rules, `card_section`/`card_version` copied), all originals `endorsed`, one `review.card_approved` audit row, ONE transaction. 201 `{endorsed, amended, card_version, endorsement_guids, review_status}`. `amend` keys must be rows of the version (422 `unknown_row`); values validated as in §4.4b before any write; the same value is not an amendment |
| `POST /api/v1/reviews/cards/<card_version>/reject` body `{"reason"}` | Same gate; all rows `rejected` with the reason, one `review.card_rejected` row. 422 `reason_required` |
| `GET /api/v1/reviews/card/by-patient/<patient guid>` | `PATIENTAPP_PDHC_SERVICE_KEY` (§5.2b), GET only. `{sections: {<each of the five>: {latest: {card_version, submitted_at, status, reason, decided_at, answers: [{link_id, group, value, display}]} \| null, endorsed: {card_version, decided_at, answers} \| null}}}`. `latest` = the newest version that is not superseded. Answers are the patient's OWN (from the originals, never care's amended values); who decided is never returned; `reason` only when rejected; `decided_at` null while pending |

A second decision is 409 `already_decided`; a superseded version is 409
`superseded`. An unknown, malformed or out-of-scope version gets the same flat
403 as §4.4b. Every flip is the conditional UPDATE of §4.4b, so a version
superseded or decided between the check and the write leaves nothing written
and answers 409 `superseded` / `already_decided`.

**v1 alongside.** The per-row routes of §4.4b refuse a card answer with 409
`card_row` (+ `card_version`), after the scope check, so a version is never
decided piecemeal. `GET /api/v1/reviews` and `/by-patient/<g>` list only rows
WITHOUT `card_version`; card answers are in the two card routes.

**Export.** `flask export-eps-endorsements` rows also carry `card_section` and
`card_version` (null for v1); `reviewed_at` was already there. eps keeps, per
patient and section, only the rows of the latest endorsed version.

### 4.5 openEHR read

`GET /api/v1/openehr/composition/<guid>` — a single by-GUID read of a legacy
`openehr_compositions` row. The former search form
(`?patient_guid=&archetype_id=`) was moved to the analyse layer (#292); CDR 1
keeps only the storage-style per-GUID lookup.

### 4.6 Other read endpoints

- `GET /api/v1/stats` (#292 compatibility shim) — per-type row-count
  aggregate so the analyse-layer federation shape is uniform across CDRs.
- `GET /api/v1/observations/<guid>/provenance` (service-key) — a FHIR
  `collection` Bundle: the Observation plus its linked ServiceRequest,
  PlanDefinition, CarePlan, Contract, and requesting + provider Organizations,
  reconstructed from `clinical_context` and the resource's own back-refs.
  Missing context degrades gracefully.
- `GET /api/v1/cambio/status`, `/api/v1/cambio/patient/<guid>`,
  `POST /api/v1/cambio/retry` (§7).

## 5. Authentication and access control

### 5.1 Ingest (write) service keys — `KNOWN_SERVICES`

Header pair `X-Source-Service` + `X-Service-Key` (`app/api/auth.py`).
Accepted sources and the env var each key is matched against:

| Source service | Config / env var |
|----------------|------------------|
| `gateway.pdhc` | `GATEWAY_PDHC_SERVICE_KEY` |
| `2gate.pdhc` | `TWOGATE_PDHC_SERVICE_KEY` |
| `sim.pdhc` | `SIM_PDHC_SERVICE_KEY` |

### 5.2 FHIR/read trusted services — `KNOWN_FHIR_SERVICES`

Sibling services may read/write the FHIR surface with a service key
(`app/auth.py`), each keyed to its own env var:

| Source service | Config / env var | Role |
|----------------|------------------|------|
| `sim.pdhc` | `SIM_PDHC_SERVICE_KEY` | writes synthetic cohorts |
| `dashboard.pdhc` | `DASHBOARD_PDHC_SERVICE_KEY` | analyse-layer + clinical reader |
| `analyse.pdhc` | `ANALYSE_PDHC_SERVICE_KEY` | extracted analyse-layer reader (#541) |

| `record.pdhc` | `RECORD_PDHC_SERVICE_KEY` | utlämnande service (#1054; the journal moved to dashboard.pdhc, #1064): **read-only** here and confined to `/api/v1/fhir/` (`SERVICE_PATH_PREFIXES`), for its lab-report export. Writes nothing anywhere since #1064 step 6. In `read_audit.ON_BEHALF_SERVICES`. cdr1 only (D1) |

Under `CDR_READ_LOCKDOWN`, only `dashboard.pdhc` and `analyse.pdhc` may take
a **read** path; every listed service may still **write**. A valid
service-key request gets a synthetic `is_su_admin` blob tagged with
`service_source`, which downstream code uses to distinguish machine writes
from human operators.

### 5.2c The journal's write door — `/api/v1/record` (#1054, #1064)

Built for record.pdhc (#1054). The journal moved to dashboard.pdhc (#1064,
cutover 2026-11-29): step 1 added `WRITERS` (name -> that writer's OWN key)
and made PUT ownership a set (`JOURNAL_SOURCES`); step 6 removed
`record.pdhc` from `WRITERS`. **The only writer is `dashboard.pdhc`**
(`DASHBOARD_JOURNAL_WRITE_KEY`, never its read key). `record.pdhc` stays in
`JOURNAL_SOURCES` so the posts it wrote before the move can still be
corrected and voided by dashboard. The path keeps its name (B2).

`POST /api/v1/record/fhir/<Encounter|ClinicalImpression>` (create) and
`PUT /api/v1/record/fhir/<Encounter|ClinicalImpression>/<guid>` (new
version), `app/api/record_write.py`, self-authenticating
(`auth._public_path`). The alert and summary types are in `WRITER_TYPES`.
No other type, no DELETE, no Bundle.

**Clinical Note (T-0013).** `POST /api/v1/record/fhir/Observation`, for
`dashboard.pdhc` only, creates a Clinical Note and no other Observation:

- `code` must hold the plan concept `00000000-0000-4000-8000-00000000c101` and,
  beside it, at most LOINC `34109-9`. The category alone is not enough. Else
  `422 clinical_note_only`.
- Only the fields in `clinical_note.JOURNAL_KEYS` are accepted, so no second
  value and no second free-text field. Else `422 clinical_note_unexpected_field`.
- The status is `final` or absent, and the limits and CarePlan rule of §4.2b hold.
- PUT is `403`: correcting a note is not in scope.
- The codes are fixed by these checks, so neither xlate nor plan is asked (cdr1
  has no xlate). The row's `code_canonical` is `urn:pdhc:concept/<guid>`.
- `X-Org-Guid` is the author's unit and may differ from `X-Patient-Org-Guid`,
  which decides who may read the note and whose list it is vidimerad from.
- The text is stored in the row and in `ingest_raw`, never in `audit_log`, the
  change feed, a refusal or a log line.

- Headers, all required: `X-Source-Service: dashboard.pdhc`, `X-Service-Key`
  (= `DASHBOARD_JOURNAL_WRITE_KEY`; unset = the door admits nobody; any other
  name, including `record.pdhc`, is 403),
  `X-Operator-User-Guid` (the acting professional), `X-Patient-Org-Guid` (the
  patient's care unit). Optional `X-Operator-User-Role`, `X-Org-Guid`,
  `X-Request-Id`. `subject` must be `Patient/<guid>`.
- POST always creates (an existing body id is 409; the dedup path is never
  used). PUT versions only a row a journal writer wrote (`record.pdhc` before
  the move or `dashboard.pdhc`), for the same patient,
  with `If-Match` (428 without, 412 stale).
- Stored: an `ingest_raw` row (`source_type record_fhir`, payload with the
  resource, `on_behalf_of_user_guid`, role, `patient_org_guid`) whose guid is
  on the resource row; an `audit_log` `record.write` (actor = the
  professional). Refusals after a valid key: `record.write.refused`.
- The whole-system assertion gate (#857/#874) applies: no journal writer is
  permitted for any library.

Why a door of its own: a write entry in `KNOWN_FHIR_SERVICES` would grant
POST/PUT/Bundle on every type with an organisation-blind blob, and a per-type
check would have to be repeated in the Bundle, upsert-by-id and dedup paths.

### 5.2b The patient app's one route — `PATIENT_STATUS_SERVICES` (#1044)

A third, separate allowlist, in `app/api/reviews.py`:

| Source service | Config / env var | Admits |
|----------------|------------------|--------|
| `patientapp.pdhc` | `PATIENTAPP_PDHC_SERVICE_KEY` | `GET /api/v1/reviews/by-patient/<patient guid>` and (#1049) `GET /api/v1/reviews/card/by-patient/<patient guid>`, nothing else |

The name is in neither `KNOWN_SERVICES` nor `KNOWN_FHIR_SERVICES`, so the key
is refused (401/403) on every other route, including the other review routes.
An unset key admits nobody.

### 5.3 SSO (human operators)

`AUTH_MODE=sso` validates the session bearer token against
`sso.pdhc /api/auth/me/service` on **every** request (no blob caching, so an
SSO logout takes effect immediately). Access requires the analysis phase gate
— `is_su_admin`, or `user_type == "professional"` with `analysis` in the
session phases. `flask create-su` bootstraps an SU. `AUTH_MODE=off` (local
dev only) loads a dev SU blob.

**Fail closed at startup (DEBT-27, INV-04).** `AUTH_MODE` defaults to `sso`.
Unless `CDR_ENV=development` (or `testing`) the app refuses to start with
`AUTH_MODE=off`, an empty or placeholder `FLASK_SECRET_KEY` (`dev-secret`,
`change-me`, ...), or a `DATABASE_URL` that is unset or carries an empty or
placeholder password. Login keeps `?next=` to a same-origin path and rejects
a callback whose OAuth `state` is missing, empty or different. Service keys
are compared in constant time (`hmac.compare_digest`). `ProxyFix` trusts one
proxy hop (nginx) for client address, scheme and host.

**Org scoping (Rule 24):** non-admin reads are filtered to the operator's
Zone-1 care-unit guids — `affiliations[].care_unit_guid` only (the legacy
`organization_ids` fallback was removed 2026-11-14). Admins (`is_su_admin`)
see all. The `X-Is-Admin` / `X-Org-Guids` headers are honoured on the FHIR
read surface and `/fhir/events` **only** for a caller authenticated by a
valid service key; from a person (SSO session) they are ignored (DEBT-26).

**FHIR writes (DEBT-26).** `POST /api/v1/fhir/<Type>`, `PUT
/api/v1/fhir/<Type>/<guid>` and `POST /api/v1/fhir/Bundle` admit a valid
write service key or a person with `is_su_admin`. An ordinary SSO analysis
user gets 403. On a mirror target (`MIRROR_TARGET_KEY` set, cdr2) every
write to `/api/v1/fhir/*`, `/api/v1/canonical/*` and `/api/v1/ingest*` is
refused `mirror_only`, except Condition writes by the register services
(`icd11.pdhc`, `eps.pdhc`).

**Recent observations (DEBT-25).** `GET /api/v1/recent-observations` (the
front page's monitor) answers only a person with `is_su_admin`, and nobody
when `CDR_READ_LOCKDOWN` is true. The page shows "Restricted to
administrators." on 403.

### 5.4 Analysis consent / spärr filtering (#422)

`app/services/analysis_consent.py` enforces analysis-phase consent (EHDS
opt-out, per-project research consent, quality-registry opt-out). The verdict
comes from **ips.pdhc** (`POST /api/v1/patients/analysis-filter`) — nothing
is computed locally. The operator's purpose is derived from their **active
affiliation role** (researcher → research; quality/registry → quality_registry;
other clinical → statistics; SU-admin without affiliations → administration,
never blocked). `check_patient_allowed` gates a single patient (403 on
exclusion); `consent_allowed_guids` batch-filters a search result set. **Fail
closed:** if ips is unreachable, reads abort `503`. Service-key/machine
contexts and the care-delivery surface (§4.4) pass through — the sibling
holds the real operator context.

## 6. FHIR ↔ openEHR transformation

### 6.1 Flat-ingest transformer

`app/services/transformer.py` generates an openEHR composition from a FHIR
Observation on the flat-ingest path, using a LOINC-to-archetype seed map (11
entries: body weight, blood pressure, pulse, temperature, SpO2, height,
respiration, BMI, blood glucose, waist circumference, sleep). Unknown LOINC
codes fall back to `openEHR-EHR-OBSERVATION.laboratory_test_result.v1`. This
is the only path that materialises openEHR; the per-type write path defers
openEHR and only mints the `sync_group_id`.

### 6.2 Concept display (#471)

`clinical_read.resolve_display` parses the Concept GUID out of a Path-B
`code_canonical` (`urn:pdhc:concept/<guid>`) and resolves a human label via
plan.pdhc `CodeSystem/$lookup` (cached in `PlanClient`). Cosmetic and
fail-open — a miss shows the raw code.

## 7. Cambio CDR sandbox delivery (CDR 1)

Only observations with a concept reference are eligible; unmapped data stays
local (`cambio_delivery_log.status = skipped`). When
`CAMBIO_DELIVERY_ENABLED=true`, an APScheduler background worker runs a
delivery cycle every 60 s: ensure the patient exists in Cambio (FHIR Patient
+ openEHR EHR), deliver the FHIR Observation and openEHR Composition, retry
with backoff. The X2 operator session id captured at ingest is replayed as
`X-Operator-Session-Id` on the CDR 1 → Cambio hop so chain-of-custody
survives the async gap. Status/retry via `/api/v1/cambio/*`.

**Clinical Notes are never delivered to Cambio** (Martin, 2026-12-30, T-0013).
This is a rule in code (`app/services/cambio_exclusions.py`), not a setting:
`CAMBIO_DELIVERY_ENABLED` does not affect it. The ingest logs a note as
`skipped`, for every version; the worker skips one queued in any other way
before it contacts Cambio; `CambioClient` refuses to send one. The logged
reason never holds the text or header. `/fhir/*` and `/record` queue nothing
for any resource. Signals derived from a note (T-0023, §4.2c) are held back by the
same rule.

## 7b. Access log of one patient, for a person (#1045)

`GET /api/v1/access-log/patients/<guid>?from=<ISO>&to=<ISO, exclusive>&limit=<n ≤ 5000>`
(app/api/access_log.py), on every CDR. For dashboard.pdhc's loggkontroll
(patientdatalagen 4 kap. 3 §).

- **Door:** `Authorization: Bearer <operator SSO token>`, validated with sso
  every request; the path authenticates itself (`auth._public_path`), and a
  service key is never looked at.
- **Gate:** SU; or a professional when the patient has a row in this CDR whose
  `patient_org_guid` is one of their `affiliations[].care_unit_guid`
  (`auth.patient_scope_clause`). Otherwise the same 403 as a patient not held.
- **Rows:** `cdr_read_audit` (`read <type>`, outcome served/denied/break_glass,
  `user_guid` = the authenticated caller or the on-behalf claim, `via_service`),
  `ingest_raw` (`write <source_type>`, the source service), review decisions
  (`review endorsed|rejected`, reviewer). Keys: `id, at, user_guid,
  user_label, actor_type, via_service, action, outcome, route, resource_type,
  session_id, actor_units, basis, detail`.
- **Logged:** the read in `cdr_read_audit` (resource_type `ReadAudit`), a
  refusal with `outcome='denied'`.

## 7c. Patient extract (#1059)

`GET /api/v1/patient-extract/<guid>` (app/api/patient_extract.py), on every
CDR. Contract: `plans/record_pdhc_extract_contract.md`, schema
`pdhc.patient-extract/1`.

- **Door:** the access log's (§7b), imported from `app/api/access_log.py`.
- **Gate (D9, `d9_allows`), narrower than the access log's:** SU, or a
  professional with an affiliation in role `doctor` or `nurse`
  (`affiliations[].role`) to a care unit that is the `patient_org_guid` of a
  row of this patient. sso emits only active affiliations; one marked
  ended/inactive is skipped anyway. Any other role (e.g. `other_care`, who
  still reads the access log) and any other unit = the same 403 as a patient
  not held. Same rule as eps 211a7c7 and sso 013f544.
- **Content:** every resource of the patient in live + history, ALL versions
  oldest first. Sections (only non-empty ones): `encounters`,
  `clinical_impressions`, `clinical_notes`, `observations`, `questionnaire_responses`,
  `conditions`, `medications` (Statement + Request), `allergies`,
  `procedures`, `diagnostic_reports`, `endorsements` (rows with
  `endorses_guid`, not repeated under their type). Per version: `version`,
  `event_time` (`effective_at`), `recorded_at` (live `updated_at`; history
  `version_written_at`, else its ingest_raw's `received_at`, else null),
  `author {guid,name,role,service}` (reviewer of an endorsement; record's
  on-behalf professional; otherwise only the service), `status`,
  `summary_sv`, `fhir`. `service` = `cdr1.pdhc` / `cdr2.pdhc` / `cdr3.pdhc`
  (`CDR_INSTANCE`). `complete` is always true (nothing is cut).
- **Clinical Notes** (T-0013, Martin 2026-12-30) have their own section,
  `clinical_notes` ("Kliniska anteckningar"), and are not repeated under
  `observations`. `summary_sv` is `<the note's header>: <the full text>`, never cut
  and with its line breaks. Each version also has `header`, `origin`
  (`scheduled` / `spontaneous` / null), `author_org_guid` and `care_plan_guid`.
  `author` gives the guid and name the note states; `role` is the writer's role
  when the author made the write, `patient` for a note the patient wrote, else
  null. The text is not in the audit row.
- **Never included:** the Patient row (demographics, personnummer; eps owns
  identity); the signals derived from a Clinical Note for analysis (T-0023, §4.2c),
  decided on `source` alone, in live and history.
- **Logged:** `cdr_read_audit` resource_type `PatientExtract`,
  `detail.action = patient_extract`, outcome served / denied.

## 8. Health check

`GET /healthz` (and `GET /api/v1/health`) returns:

```json
{ "status": "ok", "service": "cdr.pdhc", "database": "connected" }
```

`status` is `ok` (HTTP 200) when the DB `SELECT 1` succeeds, `degraded`
(HTTP 503) otherwise; `database` is `connected` / `unavailable`. **There is
no `version` field.** CORS headers allow `https://www.pdhc.se/services.html`
to read the body cross-origin and drive the real status/DB dots.

## 9. Configuration (environment)

| Variable | Purpose |
|----------|---------|
| `DATABASE_URL` | PostgreSQL connection string. **Required**; no default (DEBT-27) |
| `FLASK_SECRET_KEY` | Session signing key. **Required**; empty or a placeholder stops startup |
| `CDR_ENV` | Unset = production. `development` / `testing` relax the startup guard (local only) |
| `AUTH_MODE` | `sso` (default) or `off` (refused unless `CDR_ENV=development`) |
| `SESSION_COOKIE_SECURE` | Unset = Secure whenever `AUTH_MODE` is not `off` (#816) |
| `CDR_CLINICAL_READ` | `true` (default) on cdr1, `false` on cdr2/cdr3 (#944) |
| `CDR_INSTANCE` | Compose prefix and grant name; unset on cdr1, `cdr_pdhc_2` / `cdr_pdhc_3` |
| `MIRROR_SOURCE_KEY` / `MIRROR_TARGET_KEY` | Pseudonymised mirror; source on cdr1, target on cdr2 |
| `CDR_ALLOW_MIRROR_SIM_RUN_IDS` | Simulated runs the mirror may copy, exact `sim_run_id`s, comma-separated (§4.2d). Empty (default) = none. **cdr1 only**, demonstrator |
| `ICD11_PDHC_SERVICE_KEY` / `EPS_PDHC_SERVICE_KEY` / `EPS_RECORD_WRITE_KEY` | icd11 Condition writes; eps reads; eps record writes |
| `MAPPING_VERSION` | Optional; stamped on FHIR writes |
| `SSO_BASE_URL` / `SSO_CLIENT_ID` / `SSO_CLIENT_SECRET` / `SSO_CALLBACK_URL` | SSO validation |
| `CDR_READ_LOCKDOWN` | `false` on CDR 1, `true` on CDR 2–5 (#293) |
| `GATEWAY_PDHC_SERVICE_KEY` / `SIM_PDHC_SERVICE_KEY` | Ingest service keys (`TWOGATE_PDHC_SERVICE_KEY` is no longer read, #732) |
| `DASHBOARD_PDHC_SERVICE_KEY` / `ANALYSE_PDHC_SERVICE_KEY` | Read/analyse service keys |
| `RECORD_PDHC_SERVICE_KEY` | record.pdhc (#1054): FHIR reads (read-only, lab-report export). No longer a write key (#1064 step 6). **cdr1 only** (D1); empty admits nobody |
| `DASHBOARD_JOURNAL_WRITE_KEY` | dashboard.pdhc (#1064): the only writer through `/api/v1/record` (§5.2c). **cdr1 only** (D1); empty admits nobody |
| `PATIENTAPP_PDHC_SERVICE_KEY` | patientapp.pdhc's key for the one patient-status route (#1044, §5.2b). Clinical repository only; empty admits nobody |
| `PLAN_BASE_URL` | plan.pdhc — canonicalisation + concept display |
| `EPS_BASE_URL` / `EPS_API_KEY` | eps.pdhc (formerly ips.pdhc) — consent analysis-filter (#422) and the external-read summary; e.g. `https://eps.pdhc.se`. Read first (#1024) |
| `IPS_BASE_URL` / `IPS_API_KEY` | **Deprecated** fallback, read only when the `EPS_*` name is empty. Both empty = not configured, no default (#833) |
| `STRICT_CANONICALISATION` | Relax plan-validate on transient unreachability when `false` |
| `CAMBIO_DELIVERY_ENABLED` | Activate the delivery worker (CDR 1) |
| `CAMBIO_CLIENT_ID` / `CAMBIO_CLIENT_SECRET` / `CAMBIO_TOKEN_URL` / `CAMBIO_BASE_URL` / `CAMBIO_TENANT` / `CAMBIO_*_HSA_ID` | Cambio sandbox credentials |

## 10. Operations

Cold start `bash start.sh`. Graceful restart of the CDR's own service only
(Rule 19 / CLAUDE.md §15) — never touch sibling services, volumes, or the
shared Colima VM. See the platform CLAUDE.md for the deploy layout, the
Postgres credential-drift trap, and the Docker/Colima gotchas.

## Port Allocation

All ports bind to `127.0.0.1` (loopback only); external traffic arrives
via the reverse proxy. Every instance runs identical software; only the
host port pair (`APP_PORT` / `DB_PORT`) differs. Inside every container
the app listens on `9046` and Postgres on `5432`.

| Instance | App (Gunicorn) | PostgreSQL |
|----------|----------------|------------|
| CDR 1 | 9046 | 9045 (local-dev default 9047) |
| CDR 2 | 9146 | 9145 |
| CDR 3 | 9246 | 9245 |
