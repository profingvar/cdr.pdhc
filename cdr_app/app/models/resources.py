"""FHIR per-resource-type tables for the CDR canonical store.

Implements platform-plan execution §1.1: each FHIR resource type the CDR
holds gets its own table, plus a matching ``*_history`` table for
versioning, plus the cross-cutting ``sync_group``, ``cdr_audit_plan_miss``,
and ``change_feed`` tables.

Common columns on every per-type live table (§1.1.b):

    guid, patient_guid, org_guid, code_canonical, effective_at, raw_json,
    source, source_request_id, meta_tag, version_id, sync_group_id,
    mapping_version, etag, created_at, updated_at

History tables carry the same columns plus ``superseded_at`` and the
``superseded_by_request_id`` of the write that pushed the row to history.

These tables are additive — the legacy ``fhir_resources`` generic table
(see ``app/models/__init__.py``) stays in place for backwards compat
with the pre-platform-plan ingest path. New ingest (Phase 1.2) will
write into the per-type tables; the generic table is read-only legacy.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Text
from sqlalchemy.dialects.postgresql import JSONB as _PG_JSONB

from app import db


# Dialect-aware JSON: JSONB on Postgres (production), JSON on SQLite (tests).
# Lets us keep one ORM definition that works in both environments without
# the in-memory SQLite test fixture choking on a Postgres-only type.
JSONType = JSON().with_variant(_PG_JSONB(astext_type=Text()), "postgresql")


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Common column factories — used by both live and history tables
# ---------------------------------------------------------------------------

def _review_columns() -> list:
    """#1044: care's review of a patient-reported answer (contract s4.1).

    On the ORIGINAL (data_origin = 'patient_generated', sent with
    review_required): `review_status` goes pending -> endorsed | rejected
    (or, for a card answer, superseded by a newer version; #1049), once,
    together with who decided and when. Those are the ONLY columns of an
    original that ever change; its value, timestamps and origin stay as
    received (app/services/review.py does the flip with an explicit column
    list, and a test compares every other column before and after).

    On the ENDORSEMENT row (a NEW row written by care, data_origin NULL):
    `endorses_guid` = the original's guid, and reviewed_by_* / reviewed_at
    name its author, so a reader of either row needs no join.

    NULL review_status = not subject to review, which is every row written
    before this existed. All nullable, no default: adding them rewrites
    nothing. The status has ONE home, this row; clinical_context does not
    carry a copy that could drift from it.

    Fresh Column objects per call: a Column belongs to one table.
    """
    return [
        db.Column("review_status", db.String(16), nullable=True),
        db.Column("review_reason", db.Text, nullable=True),
        db.Column("reviewed_by_user_guid", db.String(36), nullable=True),
        db.Column("reviewed_by_name", db.String(255), nullable=True),
        db.Column("reviewed_at", db.DateTime(timezone=True), nullable=True),
        db.Column("endorses_guid", db.String(36), nullable=True),
        # #1049 (contract s7.4): a "Mitt patientkort" answer belongs to ONE
        # section of the card and ONE version of it (a uuid minted by the
        # patient app per send). The version is decided as a whole; a newer
        # pending version of the same section supersedes an older pending
        # one. NULL on every v1 answer and on everything not from the card.
        db.Column("card_section", db.String(16), nullable=True),
        db.Column("card_version", db.String(36), nullable=True),
    ]


def _common_live_columns() -> list:
    """Columns shared by every live FHIR per-type table.

    Time fields (#294 RFC E1):
    - ``effective_at`` — clinical measurement time (from the FHIR
      resource itself).
    - ``received_at``  — when the platform first saw this payload
      (mirrors IngestRaw.received_at).
    - ``created_at``   — when THIS row was written.
    - ``updated_at``   — last write/version on this row.
    """
    return [
        db.Column("guid", db.String(36), primary_key=True, default=_uuid),
        db.Column("patient_guid", db.String(36), nullable=True),  # null on Patient
        # #1006: nullable. NULL = the producer named no performer organisation;
        # it used to be filled with an invented all-zero guid.
        db.Column("org_guid", db.String(36), nullable=True),
        db.Column("code_canonical", db.String(512), nullable=True),
        db.Column("effective_at", db.DateTime(timezone=True), nullable=True),
        db.Column("raw_json", JSONType, nullable=False),
        db.Column("source", db.String(64), nullable=True),
        db.Column("source_request_id", db.String(64), nullable=True),
        db.Column("meta_tag", JSONType, nullable=True),
        db.Column("version_id", db.Integer, nullable=False, default=1),
        db.Column("sync_group_id", db.String(36), nullable=True),
        db.Column("mapping_version", db.String(64), nullable=True),
        db.Column("etag", db.String(64), nullable=True),
        db.Column("received_at", db.DateTime(timezone=True), default=_now, nullable=False),
        db.Column("created_at", db.DateTime(timezone=True), default=_now, nullable=False),
        db.Column("updated_at", db.DateTime(timezone=True), default=_now, onupdate=_now, nullable=False),
        # ---- per-datapoint context (#769) ---------------------------------
        # These four live ON THE ROW, deliberately, not in clinical_context.
        # clinical_context is keyed on ingest_raw_guid while this table's guid
        # is the FHIR resource id, so the two could not be joined at all:
        # 0 rows matched, and cdr1 held 7,415 transaction GUIDs that belonged to
        # no reachable datapoint. A side table that cannot be joined is worse
        # than a missing column, because it looks populated.
        #
        # ingest_raw_guid is the repair: it is the provenance key the pipeline
        # already had in scope and discarded.
        db.Column("ingest_raw_guid", db.String(36), nullable=True),
        db.Column("transaction_guid", db.String(36), nullable=True),
        db.Column("care_plan_guid", db.String(36), nullable=True),
        # The organisation the PATIENT was affiliated with in ips at request
        # time (#768) — NOT the performer (that is org_guid, soon
        # provider_org_guid) and NOT the requesting organisation. Three
        # different organisations; see #777.
        #
        # Nullable for now: the resolution path is #774 and is blocked on #778,
        # so a NOT NULL here would reject every ingest today. Tighten once #774
        # lands and the conformance test (#775) can prove it is always set.
        db.Column("patient_org_guid", db.String(36), nullable=True),
        # #1014: 'patient_generated', or NULL = produced/endorsed by
        # healthcare. On the row for the same reason as #769's four: the
        # series read the professional sees takes no join.
        db.Column("data_origin", db.String(32), nullable=True),
    ] + _review_columns()


def _common_history_columns() -> list:
    """Columns shared by every *_history table.

    Note: ``guid`` is NOT a primary key in the history table — multiple
    versions of the same resource share a guid, distinguished by
    ``version_id``. PK is the composite ``(guid, version_id)``.
    """
    return [
        db.Column("guid", db.String(36), nullable=False),
        db.Column("version_id", db.Integer, nullable=False),
        db.Column("patient_guid", db.String(36), nullable=True),
        db.Column("org_guid", db.String(36), nullable=True),  # #1006
        db.Column("code_canonical", db.String(512), nullable=True),
        db.Column("effective_at", db.DateTime(timezone=True), nullable=True),
        db.Column("raw_json", JSONType, nullable=False),
        db.Column("source", db.String(64), nullable=True),
        db.Column("source_request_id", db.String(64), nullable=True),
        db.Column("meta_tag", JSONType, nullable=True),
        db.Column("sync_group_id", db.String(36), nullable=True),
        db.Column("mapping_version", db.String(64), nullable=True),
        db.Column("etag", db.String(64), nullable=True),
        db.Column("superseded_at", db.DateTime(timezone=True), default=_now, nullable=False),
        db.Column("superseded_by_request_id", db.String(64), nullable=True),
        db.PrimaryKeyConstraint("guid", "version_id", name=None),
        # ---- per-datapoint context (#769) — mirrors the live table ---------
        # A history row must carry the same context as the live row it
        # supersedes, or a versioned read answers a different question from a
        # current one.
        db.Column("ingest_raw_guid", db.String(36), nullable=True),
        db.Column("transaction_guid", db.String(36), nullable=True),
        db.Column("care_plan_guid", db.String(36), nullable=True),
        db.Column("patient_org_guid", db.String(36), nullable=True),
        db.Column("data_origin", db.String(32), nullable=True),   # #1014
        # #1054: WHEN this version was written (the live row's updated_at at
        # the moment it was superseded). Without it an older version's
        # registration time was recoverable only through ingest_raw, and not
        # at all for a FHIR-API write. NULL on every row written before #1054
        # -- never back-filled with a guess (the extract says null).
        db.Column("version_written_at", db.DateTime(timezone=True), nullable=True),
    ] + _review_columns()                                         # #1044


# Resource types managed by this module. Each entry produces:
#   - a live table  ``<table>``
#   - a history table ``<table>_history``
#   - the per-type extra columns (if any)
#
# Tuple shape: (singular_name, table_name, extra_live_columns, extra_history_columns)
RESOURCES = [
    (
        "Patient",
        "patient",
        # Patient is FHIR-shaped: identifier[], name[], gender, birthDate, active.
        # Stored on top of the common columns. Patient has no patient_guid
        # (it IS the patient); patient_guid is left null and the resource's
        # own guid acts as the patient identifier elsewhere.
        [
            db.Column("identifiers", JSONType, nullable=True),
            db.Column("names", JSONType, nullable=True),
            db.Column("gender", db.String(16), nullable=True),
            db.Column("birth_date", db.Date, nullable=True),
            db.Column("active", db.Boolean, nullable=False, default=True),
            # Common Pseudonymised CDR Format v1.0 (docs/pseudonymised_cdr_format.md,
            # migration 5f1c2a9d7e3b). All three nullable, no default: every
            # row written before them reads NULL, and NULL consent_flags is
            # "no recorded consent" (fail-closed), never "consented".
            db.Column("birth_month", db.SmallInteger, nullable=True),
            db.Column("consent_flags", JSONType, nullable=True),
            db.Column("federation_token", db.String(128), nullable=True, index=True),
        ],
        [
            db.Column("identifiers", JSONType, nullable=True),
            db.Column("names", JSONType, nullable=True),
            db.Column("gender", db.String(16), nullable=True),
            db.Column("birth_date", db.Date, nullable=True),
            db.Column("active", db.Boolean, nullable=True),
            db.Column("birth_month", db.SmallInteger, nullable=True),
            db.Column("consent_flags", JSONType, nullable=True),
            db.Column("federation_token", db.String(128), nullable=True),
        ],
    ),
    (
        "Observation",
        "observation",
        [
            db.Column("value_quantity", db.Numeric(18, 6), nullable=True),
            db.Column("value_unit", db.String(64), nullable=True),
            db.Column("value_string", db.String(1024), nullable=True),
            db.Column("value_code", db.String(128), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
        [
            db.Column("value_quantity", db.Numeric(18, 6), nullable=True),
            db.Column("value_unit", db.String(64), nullable=True),
            db.Column("value_string", db.String(1024), nullable=True),
            db.Column("value_code", db.String(128), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
    ),
    (
        "QuestionnaireResponse",
        "questionnaire_response",
        [
            db.Column("questionnaire_canonical", db.String(512), nullable=True),
            db.Column("authored_at", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
        [
            db.Column("questionnaire_canonical", db.String(512), nullable=True),
            db.Column("authored_at", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
    ),
    (
        "Condition",
        "condition",
        [
            db.Column("onset_at", db.DateTime(timezone=True), nullable=True),
            db.Column("abatement_at", db.DateTime(timezone=True), nullable=True),
            db.Column("clinical_status", db.String(32), nullable=True),
            db.Column("verification_status", db.String(32), nullable=True),
        ],
        [
            db.Column("onset_at", db.DateTime(timezone=True), nullable=True),
            db.Column("abatement_at", db.DateTime(timezone=True), nullable=True),
            db.Column("clinical_status", db.String(32), nullable=True),
            db.Column("verification_status", db.String(32), nullable=True),
        ],
    ),
    (
        "MedicationStatement",
        "medication_statement",
        [
            db.Column("medication_canonical", db.String(512), nullable=True),
            db.Column("effective_period_start", db.DateTime(timezone=True), nullable=True),
            db.Column("effective_period_end", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
        [
            db.Column("medication_canonical", db.String(512), nullable=True),
            db.Column("effective_period_start", db.DateTime(timezone=True), nullable=True),
            db.Column("effective_period_end", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
    ),
    (
        "MedicationRequest",
        "medication_request",
        [
            db.Column("medication_canonical", db.String(512), nullable=True),
            db.Column("authored_on", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
            db.Column("intent", db.String(32), nullable=True),
        ],
        [
            db.Column("medication_canonical", db.String(512), nullable=True),
            db.Column("authored_on", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
            db.Column("intent", db.String(32), nullable=True),
        ],
    ),
    (
        "AllergyIntolerance",
        "allergy_intolerance",
        [
            db.Column("type", db.String(32), nullable=True),
            db.Column("category", db.String(32), nullable=True),
            db.Column("criticality", db.String(32), nullable=True),
            db.Column("clinical_status", db.String(32), nullable=True),
        ],
        [
            db.Column("type", db.String(32), nullable=True),
            db.Column("category", db.String(32), nullable=True),
            db.Column("criticality", db.String(32), nullable=True),
            db.Column("clinical_status", db.String(32), nullable=True),
        ],
    ),
    (
        # Operator 2026-12-02: alert information (uppmärksamhetsinformation)
        # has ONE writable home, here; eps and the cards derive from it. FHIR
        # Flag = a medical alert (EPS section "alerts"). Written only through
        # the journal's door (record_write.py), so every change is a version.
        "Flag",
        "flag",
        [
            db.Column("status", db.String(32), nullable=True),
            db.Column("category", db.String(64), nullable=True),
        ],
        [
            db.Column("status", db.String(32), nullable=True),
            db.Column("category", db.String(64), nullable=True),
        ],
    ),
    (
        # Operator 2026-12-02: the patient summary's "Vaccinationer". Entered
        # on eps's "Ändra" page, stored ONLY here, every change a version
        # (migration 3e8b1d6fa47c). FHIR R5 Immunization: patient is
        # `patient`, the time `occurrenceDateTime`, the vaccine `vaccineCode`.
        "Immunization",
        "immunization",
        [
            db.Column("status", db.String(32), nullable=True),
        ],
        [
            db.Column("status", db.String(32), nullable=True),
        ],
    ),
    (
        # Operator 2026-12-02: "Implantat och hjälpmedel". The R5 name is
        # DeviceUsage (R4's DeviceUseStatement was renamed). Patient is
        # `patient`, the time `timing[x]`, the device `device.concept`.
        "DeviceUsage",
        "device_usage",
        [
            db.Column("status", db.String(32), nullable=True),
        ],
        [
            db.Column("status", db.String(32), nullable=True),
        ],
    ),
    (
        "Procedure",
        "procedure",
        [
            db.Column("performed_at", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
        [
            db.Column("performed_at", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
        ],
    ),
    (
        "Encounter",
        "encounter",
        [
            db.Column("period_start", db.DateTime(timezone=True), nullable=True),
            db.Column("period_end", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
            db.Column("class_code", db.String(32), nullable=True),
        ],
        [
            db.Column("period_start", db.DateTime(timezone=True), nullable=True),
            db.Column("period_end", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
            db.Column("class_code", db.String(32), nullable=True),
        ],
    ),
    (
        "DiagnosticReport",
        "diagnostic_report",
        [
            db.Column("issued_at", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
            db.Column("conclusion", db.Text, nullable=True),
        ],
        [
            db.Column("issued_at", db.DateTime(timezone=True), nullable=True),
            db.Column("status", db.String(32), nullable=True),
            db.Column("conclusion", db.Text, nullable=True),
        ],
    ),
    # #1054 (record.pdhc stage 2, plan s4.1): the MEDICAL DECISION. Clinical
    # data, so it lives here beside the findings it rests on (#984: the CDR
    # is the record); record.pdhc stores only the signatures about it.
    # Written ONLY through /api/v1/record (app/api/record_write.py) by
    # record.pdhc; the generic FHIR write path refuses the type.
    (
        "ClinicalImpression",
        "clinical_impression",
        [
            db.Column("status", db.String(32), nullable=True),
            db.Column("encounter_guid", db.String(36), nullable=True, index=True),
            db.Column("date_at", db.DateTime(timezone=True), nullable=True),
            db.Column("performer_guid", db.String(36), nullable=True),
        ],
        [
            db.Column("status", db.String(32), nullable=True),
            db.Column("encounter_guid", db.String(36), nullable=True),
            db.Column("date_at", db.DateTime(timezone=True), nullable=True),
            db.Column("performer_guid", db.String(36), nullable=True),
        ],
    ),
]


# ---------------------------------------------------------------------------
# Build SQLAlchemy ORM classes dynamically from the RESOURCES table.
# We could declare 9 ORM classes by hand, but the boilerplate is
# substantial and identical. Building them through ``type()`` keeps the
# table list (above) the single source of truth.
# ---------------------------------------------------------------------------

_RESOURCE_MODELS: dict[str, type] = {}
_HISTORY_MODELS: dict[str, type] = {}


def _build_models():
    for fhir_name, table_name, extra_live, extra_hist in RESOURCES:
        # ----- live table ----------------------------------------------------
        live_cols = _common_live_columns() + list(extra_live)
        live_cols.append(
            db.Index(
                f"ix_{table_name}_pat_org_code_eff",
                "patient_guid", "org_guid", "code_canonical", "effective_at",
            )
        )
        live_cols.append(db.Index(f"ix_{table_name}_sync_group", "sync_group_id"))
        live_cols.append(db.Index(f"ix_{table_name}_org", "org_guid"))
        live_cols.append(db.Index(f"ix_{table_name}_code", "code_canonical"))
        # #769: ingest_raw_guid is THE join to provenance; patient_org_guid is
        # what Rule 24 scoping will filter on once #768 repoints it.
        live_cols.append(db.Index(f"ix_{table_name}_ingest_raw", "ingest_raw_guid"))
        live_cols.append(db.Index(f"ix_{table_name}_patient_org", "patient_org_guid"))
        # #1044: the review queue reads "pending, in my care units"; the
        # derivation and the status route follow endorses_guid.
        live_cols.append(db.Index(f"ix_{table_name}_review_status", "review_status"))
        live_cols.append(db.Index(f"ix_{table_name}_endorses", "endorses_guid"))
        # #1049: a card version is read and decided as a whole.
        live_cols.append(db.Index(f"ix_{table_name}_card_version", "card_version"))

        live_cls = type(
            fhir_name,
            (db.Model,),
            {
                "__tablename__": table_name,
                "__table_args__": tuple(c for c in live_cols if not isinstance(c, db.Column)),
                **{
                    c.name: c
                    for c in live_cols
                    if isinstance(c, db.Column)
                },
            },
        )
        _RESOURCE_MODELS[fhir_name] = live_cls
        globals()[fhir_name] = live_cls

        # ----- history table -------------------------------------------------
        hist_table = f"{table_name}_history"
        hist_cols = _common_history_columns() + list(extra_hist)
        hist_cols.append(db.Index(f"ix_{hist_table}_guid", "guid"))
        hist_cols.append(db.Index(f"ix_{hist_table}_org", "org_guid"))

        hist_cls_name = f"{fhir_name}History"
        hist_cls = type(
            hist_cls_name,
            (db.Model,),
            {
                "__tablename__": hist_table,
                "__table_args__": tuple(c for c in hist_cols if not isinstance(c, db.Column)),
                **{
                    c.name: c
                    for c in hist_cols
                    if isinstance(c, db.Column)
                },
            },
        )
        _HISTORY_MODELS[fhir_name] = hist_cls
        globals()[hist_cls_name] = hist_cls


_build_models()

# #984/#1054: every type's history is append-only (see history_guard).
from app.models import history_guard as _history_guard  # noqa: E402
_history_guard.install(_HISTORY_MODELS)


def live_model(fhir_resource_type: str):
    """Return the ORM class for a FHIR resource type string ('Observation' etc)."""
    return _RESOURCE_MODELS.get(fhir_resource_type)


def history_model(fhir_resource_type: str):
    return _HISTORY_MODELS.get(fhir_resource_type)


# ---------------------------------------------------------------------------
# Cross-cutting: sync_group, cdr_audit_plan_miss, change_feed
# ---------------------------------------------------------------------------

class SyncGroup(db.Model):
    """Links FHIR and openEHR representations of the same clinical fact.

    One row per logical clinical fact. The openEHR side may be a placeholder
    today (bidirectional mapping deferred); the ID is minted now so the
    wiring is ready. Per execution plan §1.1.g.
    """
    __tablename__ = "sync_group"

    sync_group_id = db.Column(db.String(36), primary_key=True, default=_uuid)
    origin_api = db.Column(db.String(16), nullable=False)  # 'fhir' | 'openehr'
    composition_guid = db.Column(db.String(36), nullable=True)
    fhir_resource_guids = db.Column(JSONType, nullable=True)  # array of guids
    mapping_version = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)


class CdrAuditPlanMiss(db.Model):
    """A canonical URI returned by xlate.pdhc that is not referenced from
    any active plan.pdhc Concept/ValueCatalog. Bookkept here so the
    workgroup can review and adopt out-of-band. Per execution plan
    §1.2.d.ii.
    """
    __tablename__ = "cdr_audit_plan_miss"

    guid = db.Column(db.String(36), primary_key=True, default=_uuid)
    canonical_uri = db.Column(db.String(512), nullable=False, unique=True)
    canonical_lib_name = db.Column(db.String(128), nullable=True)
    canonical_refnumber = db.Column(db.String(128), nullable=True)
    seen_count = db.Column(db.Integer, nullable=False, default=1)
    first_seen_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)
    last_seen_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)
    last_request_id = db.Column(db.String(64), nullable=True)


class CdrAuditWholeSystemAccept(db.Model):
    """A canonical URI that plan.pdhc accepted at SYSTEM level rather than
    per code (#872).

    The mirror image of ``CdrAuditPlanMiss``: that table records what plan
    refused, this one records what plan accepted *without being asked about
    the specific code*. Both are needed to answer "on what basis is this
    code in the repository?" after the fact.

    Why it exists. plan's ``$validate-code`` normally answers from a
    Concept/ValueCatalog row for that exact code. For a CLASSIFICATION
    (``canonical_libs.whole_system_answer_space``) it instead answers
    ``result: true`` for ANY code in the system, because ~85 000 ICD-11
    codes chosen at the point of care cannot be pre-enumerated. plan says so
    in the response — a ``whole_system`` boolean plus a message — and
    **nothing read it** (measured 2026-11-01: zero readers outside
    plan.pdhc). So an ICD-11 diagnosis and a planned LOINC measurement were
    indistinguishable in this repository's record of why each was accepted.

    Per-code existence for such a code is checked at ENTRY by icd11.pdhc
    against WHO's codeinfo, not here. This row is therefore not a warning —
    it is the provenance of the decision.
    """
    __tablename__ = "cdr_audit_whole_system_accept"

    guid = db.Column(db.String(36), primary_key=True, default=_uuid)
    canonical_uri = db.Column(db.String(512), nullable=False, unique=True)
    canonical_lib_name = db.Column(db.String(128), nullable=True)
    canonical_refnumber = db.Column(db.String(128), nullable=True)
    seen_count = db.Column(db.Integer, nullable=False, default=1)
    first_seen_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)
    last_seen_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)
    last_request_id = db.Column(db.String(64), nullable=True)


class ChangeFeed(db.Model):
    """Append-only event log emitted on every CDR write.

    The event backbone other services (dashboard, simulator, sibling CDRs)
    can subscribe to. Per execution plan §1.5.
    """
    __tablename__ = "change_feed"

    # BigInteger on Postgres (production scale) but Integer on SQLite where
    # only INTEGER PRIMARY KEY autoincrements via ROWID. The variant keeps
    # the in-memory test fixture working without ad-hoc seq fudging.
    seq = db.Column(
        db.BigInteger().with_variant(db.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    event_type = db.Column(db.String(32), nullable=False)  # 'create' | 'update' | 'delete'
    resource_type = db.Column(db.String(64), nullable=False)
    resource_guid = db.Column(db.String(36), nullable=False)
    patient_guid = db.Column(db.String(36), nullable=True)
    org_guid = db.Column(db.String(36), nullable=True)  # #1006
    version_id = db.Column(db.Integer, nullable=False)
    sync_group_id = db.Column(db.String(36), nullable=True)
    code_canonical = db.Column(db.String(512), nullable=True)
    source_request_id = db.Column(db.String(64), nullable=True)
    payload_summary = db.Column(JSONType, nullable=True)
    occurred_at = db.Column(db.DateTime(timezone=True), default=_now, nullable=False)

    __table_args__ = (
        db.Index("ix_change_feed_seq", "seq"),
        db.Index("ix_change_feed_type", "resource_type"),
        db.Index("ix_change_feed_org", "org_guid"),
        db.Index("ix_change_feed_pat", "patient_guid"),
        db.Index("ix_change_feed_occurred", "occurred_at"),
    )
