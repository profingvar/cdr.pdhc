"""Write-side canonicalisation chain for the CDR.

For every ``CodeableConcept`` on an inbound resource, walks the foreign
codings through ``xlate.pdhc /translate`` to get a termbank canonical,
then through ``plan.pdhc /ValueSet/$validate-code`` to confirm the
canonical is in the working set. On success, rewrites the
CodeableConcept so that ``coding[0]`` is the canonical and the
original codings are preserved in ``coding[1..n]``. Platform-plan
§1.2.c–d.

Outcome possibilities for a single CodeableConcept:

  - ``ok`` — at least one foreign coding mapped clean through both
    services. ``coding[]`` rewritten in place.
  - ``xlate_miss`` — every foreign coding had no xlate mapping. Caller
    rejects with 422 + xlate_miss OperationOutcome (§1.2.d.i).
  - ``plan_miss`` — xlate produced a canonical but plan.pdhc did not
    confirm adoption. Caller rejects with 422 + plan_miss
    OperationOutcome AND writes a ``cdr_audit_plan_miss`` row
    (§1.2.d.ii).
  - ``xlate_not_configured`` — this CDR has no ``XLATE_BASE_URL``, so a
    foreign coding can never be translated here. Caller rejects with
    422 + ``xlate_not_configured`` (#833). Distinct from ``transient``
    because retrying cannot help.
  - ``transient`` — xlate or plan configured but unreachable on this
    attempt; caller returns 503 and the producer may retry.

A coding whose system already starts with ``https://termbank.pdhc.se/``
is considered already-canonical and short-circuits to ``ok`` without an
xlate hop (still validated against plan).

Resource paths walked: every ``coding`` array we recognise on the FHIR
resource. The exact set is per-resource-type (e.g. Observation.code,
Observation.valueCodeableConcept; Condition.code; MedicationStatement
.medicationCodeableConcept; etc.).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.services.xlate_client import (
    XlateClient,
    XlateNotConfigured,
    XlateUnavailable,
    XlateUnreachable,
)
from app.services.plan_client import (
    TERMBANK_PREFIX,
    PlanClient,
    PlanUnreachable,
    canonical_uri_for,
    canonical_system_for,
    is_canonicalisable_system,
    parse_canonical_uri,
)


log = logging.getLogger(__name__)

# TERMBANK_PREFIX now lives in plan_client beside the builder and the two
# parsers (#869). Re-exported here because this module's name for it is
# used in two more places below and in its own docstring.
PLAN_CONCEPT_SYSTEM = "https://plan.pdhc.se/Concept"


@dataclass
class CodeMiss:
    """Where a coding got rejected (xlate or plan) and which canonical /
    foreign code it concerns. Used to build the OperationOutcome and the
    plan-miss audit row."""

    kind: str  # 'xlate_miss' | 'plan_miss' | 'xlate_not_configured'
    location: str  # FHIR-path-ish: e.g. "Observation.code.coding[0]"
    foreign_system: str | None = None
    foreign_code: str | None = None
    canonical_uri: str | None = None
    canonical_lib_name: str | None = None
    canonical_refnumber: str | None = None


@dataclass
class WholeSystemAccept:
    """A coding plan.pdhc accepted at SYSTEM level, not per code (#872).

    Not a miss and never part of an OperationOutcome — the write proceeds.
    It is recorded so the repository can say afterwards WHY a code was
    accepted: because someone adopted that exact code, or because the whole
    classification is adopted and the per-code check happens elsewhere
    (icd11.pdhc against WHO, at entry)."""

    canonical_uri: str
    location: str
    canonical_lib_name: str | None = None
    canonical_refnumber: str | None = None


@dataclass
class CanonicalisationResult:
    """Return value of the canonicaliser.

    ``status`` is one of:
        ok | xlate_miss | plan_miss | xlate_not_configured | transient
    ``rewritten`` is the FHIR resource dict (possibly with rewritten
    codings); only meaningful when ``status == "ok"``.
    """
    status: str
    rewritten: dict | None = None
    misses: list[CodeMiss] = field(default_factory=list)
    transient_reason: str | None = None
    # The first canonical_uri we mapped through cleanly — used as the
    # row's `code_canonical` indexed column.
    primary_canonical_uri: str | None = None
    # Codings plan accepted at system level rather than per code (#872).
    # The writer records these; they do NOT affect ``status``.
    whole_system_accepts: list[WholeSystemAccept] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Per-resource-type code paths
# ---------------------------------------------------------------------------

# Map from FHIR resource type to a list of (json_path, kind) tuples that
# describe where canonical concepts live. The kind is informational —
# we walk every coding[] regardless.
from app.services.fhir_paths import get_path, medication_path, set_path  # noqa: E402

MEDICATION = "<medication>"   # a marker, resolved per resource (#936)

_CODE_PATHS: dict[str, list[str]] = {
    # ``code`` paths produce the row's code_canonical.
    "Observation": ["code", "valueCodeableConcept"],
    "Condition": ["code"],
    # MEDICATION resolves per resource to the R4 name, the R5 CodeableReference
    # (medication.concept) or ips's bare `medication` (#936, fhir_paths).
    "MedicationStatement": [MEDICATION],
    "MedicationRequest": [MEDICATION],
    "AllergyIntolerance": ["code"],
    "Flag": ["code"],
    # Operator 2026-12-02 (patient summary). A dotted spec is a nested path:
    # R5 DeviceUsage.device is a CodeableReference, its concept the coding.
    "Immunization": ["vaccineCode"],
    "DeviceUsage": ["device.concept"],
    "Procedure": ["code"],
    # Encounter.class is the FHIR-structural coding (HL7 v3-ActCode —
    # ambulatory / inpatient / emergency); we don't canonicalise it.
    # Encounter.code holds the clinical-concept reference.
    "Encounter": ["code"],
    "DiagnosticReport": ["code"],
    "QuestionnaireResponse": [],  # references a Questionnaire by canonical, no CodeableConcept on the body
    "Patient": [],  # no canonical concept on Patient
    # #1054: a medical decision (R5 has no ClinicalImpression.code). Its
    # findings point at Conditions/Observations by reference; any coding it
    # does carry still meets the whole-system assertion gate, which walks
    # every coding regardless of this table.
    "ClinicalImpression": [],
}


# ---------------------------------------------------------------------------
# Public canonicaliser
# ---------------------------------------------------------------------------

class Canonicaliser:
    """Wraps the two clients. One instance per Flask app."""

    def __init__(self, xlate: XlateClient, plan: PlanClient):
        self.xlate = xlate
        self.plan = plan

    def canonicalise(self, fhir_resource: dict) -> CanonicalisationResult:
        """Walk every CodeableConcept on the resource. Return a result that
        the writer can act on."""
        rt = fhir_resource.get("resourceType")
        if rt not in _CODE_PATHS:
            # Resource type with no code paths — pass through unchanged.
            return CanonicalisationResult(status="ok", rewritten=fhir_resource)

        rewritten = dict(fhir_resource)  # shallow copy; we'll set keys back
        primary_canonical: str | None = None
        misses: list[CodeMiss] = []
        accepts: list[WholeSystemAccept] = []

        for spec in _CODE_PATHS[rt]:
            keys = medication_path(rewritten) if spec == MEDICATION \
                else tuple(spec.split("."))
            cc = get_path(rewritten, keys)
            if cc is None:
                continue
            path = ".".join(keys)
            try:
                new_cc, canonical_uri, path_misses = self._canonicalise_codeable_concept(
                    cc, location=f"{rt}.{path}", accepts=accepts
                )
            except XlateNotConfigured as e:
                # ORDER MATTERS: this is a subclass of XlateUnreachable,
                # so it must be caught before the clause below or a
                # permanent condition gets reported as a retryable one
                # (#833 — the whole point of the split).
                return CanonicalisationResult(
                    status="xlate_not_configured",
                    misses=[CodeMiss(
                        kind="xlate_not_configured",
                        location=f"{rt}.{path}",
                        foreign_system=getattr(e, "system", None),
                        foreign_code=getattr(e, "code", None),
                    )],
                )
            except XlateUnreachable as e:
                # XlateUnavailable, plus any future sibling — a write
                # path should degrade to "retry later", never to a 500.
                return CanonicalisationResult(
                    status="transient",
                    transient_reason=f"xlate.pdhc unreachable: {e}",
                )
            except PlanUnreachable as e:
                return CanonicalisationResult(
                    status="transient",
                    transient_reason=f"plan.pdhc unreachable: {e}",
                )
            misses.extend(path_misses)
            if new_cc is not None:
                set_path(rewritten, keys, new_cc)
                if primary_canonical is None and canonical_uri:
                    primary_canonical = canonical_uri

        if misses:
            # Determine kind: plan_miss takes precedence (xlate succeeded
            # but plan rejected), else xlate_miss.
            kind = "plan_miss" if any(m.kind == "plan_miss" for m in misses) \
                   else "xlate_miss"
            return CanonicalisationResult(
                status=kind,
                rewritten=None,
                misses=misses,
            )

        return CanonicalisationResult(
            status="ok",
            rewritten=rewritten,
            primary_canonical_uri=primary_canonical,
            whole_system_accepts=accepts,
        )

    # ----- internals -----------------------------------------------------
    @staticmethod
    def _note_whole_system(accepts, plan_outcome, canonical_uri: str,
                           location: str) -> None:
        """Record that plan answered at SYSTEM level for this coding (#872).

        plan sends a ``whole_system`` boolean on exactly that branch. It has
        always been on the wire and nothing read it; this is the reader."""
        if accepts is None or not (plan_outcome or {}).get("whole_system"):
            return
        parsed = parse_canonical_uri(canonical_uri)
        lib, ref = (parsed[0], parsed[1]) if parsed else (None, None)
        accepts.append(WholeSystemAccept(
            canonical_uri=canonical_uri,
            location=location,
            canonical_lib_name=lib,
            canonical_refnumber=ref,
        ))

    def _canonicalise_codeable_concept(
        self, cc: dict, *, location: str,
        accepts: "list[WholeSystemAccept] | None" = None,
    ) -> tuple[dict | None, str | None, list[CodeMiss]]:
        """Process one CodeableConcept. Returns (rewritten_cc, canonical_uri, misses).

        On success, ``rewritten_cc`` has the canonical coding promoted to
        position [0] and the original codings preserved in [1..n]. On
        failure, ``rewritten_cc`` is None and ``misses`` is populated.
        """
        codings = list(cc.get("coding") or [])
        if not codings:
            return cc, None, []

        misses: list[CodeMiss] = []

        # First-pass — plan.pdhc Concept GUID indirection. Sim emits
        # coding[].system = https://plan.pdhc.se/Concept and the code is
        # the Concept GUID. plan.pdhc IS the canonical authority, so we
        # resolve once via /api/v1/concepts/<guid> and compose the
        # termbank-style canonical URI from canonical_lib + refnumber.
        # No xlate hop, no $validate-code (plan.pdhc would only have
        # given us the GUID if the Concept is adopted).
        for i, coding in enumerate(codings):
            if coding.get("system") != PLAN_CONCEPT_SYSTEM:
                continue
            concept_guid = coding.get("code")
            if not concept_guid:
                continue
            resolved = self.plan.resolve_concept(concept_guid)
            if not resolved:
                # GUID not found — terminal plan_miss. We deliberately
                # do NOT fall through to the termbank/xlate paths below:
                # an emitter that supplied a plan.pdhc/Concept coding
                # is asserting the GUID is authoritative, so a miss is
                # the emitter's bug, not a translation problem the
                # canonicaliser can paper over. Returning here also
                # prevents 503-bouncing through xlate when plan.pdhc
                # is reachable but the GUID is unknown (caught while
                # debugging sim → cdr_6 writes 2026-05-29).
                misses.append(CodeMiss(
                    kind="plan_miss",
                    location=f"{location}.coding[{i}]",
                    foreign_system=PLAN_CONCEPT_SYSTEM,
                    foreign_code=concept_guid,
                ))
                return None, None, misses
            canonical_coding = {
                "system": resolved["system"],
                "code": resolved["canonical_refnumber"],
                "display": resolved.get("display"),
            }
            new_codings = [canonical_coding] + codings  # original preserved
            return self._with_codings(cc, new_codings), resolved["canonical_uri"], []

        # If any coding is already canonicalisable, that's our chosen
        # canonical — verify against plan and we're done.
        #
        # ORDER IS SIGNIFICANT AND THAT IS NOW A DOCUMENTED RULE (#869). The
        # FIRST canonicalisable coding wins, so a producer sending more than
        # one must put the ASSERTED statement first. icd11.pdhc sends a
        # postcoordinated cluster and, when WHO defines one, a pre-coordinated
        # `simplified_to` equivalent — its own comment calls that "additional
        # information, not a replacement", so the cluster must come first or
        # cdr would store the simplification as the identity of the row.
        # A test pins this with two icd11-mms codings.
        #
        # `is_canonicalisable_system` rather than a bare TERMBANK_PREFIX test:
        # a raw WHO-coded Condition is canonicalisable by rename alone, and
        # before #869 it fell through to the xlate branch — which is deployed
        # NOWHERE (#833), so `code_canonical` came out NULL and the row was
        # unsearchable by code and only weakly deduplicated.
        for i, coding in enumerate(codings):
            sys_uri = coding.get("system", "")
            if is_canonicalisable_system(sys_uri):
                canonical_uri = self._coding_to_canonical_uri(coding)
                if canonical_uri is None:
                    continue
                plan_outcome = self.plan.validate_canonical(canonical_uri)
                if plan_outcome and plan_outcome.get("result"):
                    self._note_whole_system(
                        accepts, plan_outcome, canonical_uri,
                        f"{location}.coding[{i}]")
                    # Promote this coding to position 0 (it likely already is).
                    promoted = self._promote(codings, i)
                    return self._with_codings(cc, promoted), canonical_uri, []
                # plan miss
                parsed = parse_canonical_uri(canonical_uri)
                lib, ref = (parsed[0], parsed[1]) if parsed else (None, None)
                misses.append(CodeMiss(
                    kind="plan_miss",
                    location=f"{location}.coding[{i}]",
                    canonical_uri=canonical_uri,
                    canonical_lib_name=lib,
                    canonical_refnumber=ref,
                ))
                return None, None, misses

        # No termbank canonical present. Try xlate-translating each foreign
        # coding in order. First successful translate wins.
        for i, coding in enumerate(codings):
            sys_uri = coding.get("system")
            code_val = coding.get("code")
            if not sys_uri or not code_val:
                continue
            match = self.xlate.translate(sys_uri, code_val)
            if match is None:
                misses.append(CodeMiss(
                    kind="xlate_miss",
                    location=f"{location}.coding[{i}]",
                    foreign_system=sys_uri,
                    foreign_code=code_val,
                ))
                continue

            canonical_uri = match["canonical_uri"]
            plan_outcome = self.plan.validate_canonical(canonical_uri)
            if not plan_outcome or not plan_outcome.get("result"):
                parsed = parse_canonical_uri(canonical_uri)
                lib, ref = (parsed[0], parsed[1]) if parsed else (None, None)
                misses.append(CodeMiss(
                    kind="plan_miss",
                    location=f"{location}.coding[{i}]",
                    foreign_system=sys_uri,
                    foreign_code=code_val,
                    canonical_uri=canonical_uri,
                    canonical_lib_name=lib,
                    canonical_refnumber=ref,
                ))
                # Try other codings before giving up — a CodeableConcept may
                # have multiple foreign codings, and we accept the first one
                # that's both translatable AND adopted.
                continue

            # Success — build the canonical coding and promote it.
            self._note_whole_system(
                accepts, plan_outcome, canonical_uri, f"{location}.coding[{i}]")
            canonical_coding = {
                "system": canonical_system_for(match['canonical_system']),  # #942
                "code": match["canonical_code"],
                "display": match.get("display"),
            }
            new_codings = [canonical_coding] + codings  # original preserved
            return self._with_codings(cc, new_codings), canonical_uri, []

        # All foreign codings missed (or were skipped). misses list captures why.
        if not misses:
            # No usable system+code on any coding — treat as xlate miss with
            # an empty pointer so callers can produce a sensible message.
            misses.append(CodeMiss(
                kind="xlate_miss",
                location=f"{location}.coding[0]",
            ))
        return None, None, misses

    @staticmethod
    def _coding_to_canonical_uri(coding: dict) -> str | None:
        """Delegate to the one builder (#869). Kept as a method because the
        call sites read better, and because a copy of the rule here is what
        #869 was filed about."""
        return canonical_uri_for(coding.get("system"), coding.get("code"))

    @staticmethod
    def _promote(codings: list[dict], idx: int) -> list[dict]:
        if idx == 0:
            return list(codings)
        return [codings[idx]] + [c for j, c in enumerate(codings) if j != idx]

    @staticmethod
    def _with_codings(cc: dict, new_codings: list[dict]) -> dict:
        out = dict(cc)
        out["coding"] = new_codings
        return out


# ---------------------------------------------------------------------------
# OperationOutcome builders
# ---------------------------------------------------------------------------

def operation_outcome_xlate_miss(misses: list[CodeMiss]) -> dict:
    """Build the FHIR OperationOutcome body for a 422 xlate-miss response.

    Includes ``issue.location`` per execution-plan §1.2.d.i so the producer
    knows which coding to fix.
    """
    issues = []
    for m in misses:
        if m.kind != "xlate_miss":
            continue
        issues.append({
            "severity": "error",
            "code": "code-invalid",
            "details": {
                "text": (
                    f"No xlate mapping for system={m.foreign_system!r} "
                    f"code={m.foreign_code!r}"
                ),
            },
            "diagnostics": "xlate_miss",
            "location": [m.location],
        })
    if not issues:
        issues.append({
            "severity": "error",
            "code": "code-invalid",
            "details": {"text": "xlate_miss"},
            "diagnostics": "xlate_miss",
        })
    return {"resourceType": "OperationOutcome", "issue": issues}


def operation_outcome_xlate_not_configured(misses: list[CodeMiss]) -> dict:
    """Build the 422 body for a CDR that has no xlate service at all (#833).

    Terminal by design, and worded so the producer knows what to send
    instead rather than queueing the same resource forever. ``issue.code``
    is ``not-supported`` — the honest FHIR issue type: the coding is not
    invalid, this repository simply cannot translate it.
    """
    issues = []
    for m in misses:
        if m.kind != "xlate_not_configured":
            continue
        if m.foreign_system:
            what = (f"Foreign coding system={m.foreign_system!r} "
                    f"code={m.foreign_code!r} requires translation, but ")
        else:
            what = "This resource requires code translation, but "
        issues.append({
            "severity": "error",
            "code": "not-supported",
            "details": {
                "text": (
                    what
                    + "xlate.pdhc is not configured on this CDR "
                      "(XLATE_BASE_URL is unset). Do not retry — send a "
                      "coding whose system is https://plan.pdhc.se/Concept "
                      "or https://termbank.pdhc.se/, which need no "
                      "translation."
                ),
            },
            "diagnostics": "xlate_not_configured",
            "location": [m.location],
        })
    if not issues:
        issues.append({
            "severity": "error",
            "code": "not-supported",
            "details": {"text": "xlate_not_configured"},
            "diagnostics": "xlate_not_configured",
        })
    return {"resourceType": "OperationOutcome", "issue": issues}


def operation_outcome_plan_miss(misses: list[CodeMiss]) -> dict:
    issues = []
    for m in misses:
        if m.kind != "plan_miss":
            continue
        issues.append({
            "severity": "error",
            "code": "code-invalid",
            "details": {
                "text": (
                    f"Canonical {m.canonical_uri!r} is not referenced "
                    "from any active Concept or ValueCatalog in plan.pdhc"
                ),
            },
            "diagnostics": "plan_miss",
            "location": [m.location],
        })
    if not issues:
        issues.append({
            "severity": "error",
            "code": "code-invalid",
            "details": {"text": "plan_miss"},
            "diagnostics": "plan_miss",
        })
    return {"resourceType": "OperationOutcome", "issue": issues}


def operation_outcome_transient(reason: str) -> dict:
    return {
        "resourceType": "OperationOutcome",
        "issue": [{
            "severity": "error",
            "code": "transient",
            "details": {"text": reason},
            "diagnostics": "upstream-unreachable",
        }],
    }


# ---------------------------------------------------------------------------
# plan_miss audit row dedup helper — used by the writer to record one row
# per (canonical_uri) and increment seen_count on repeats.
# ---------------------------------------------------------------------------
def record_plan_miss(db_session, miss: CodeMiss, *, request_id: str | None) -> None:
    """Idempotently record a plan-miss canonical to ``cdr_audit_plan_miss``.

    First sighting → INSERT; subsequent → UPDATE (seen_count += 1,
    last_seen_at, last_request_id).
    """
    from app.models.resources import CdrAuditPlanMiss

    if not miss.canonical_uri:
        return

    row = db_session.query(CdrAuditPlanMiss).filter_by(
        canonical_uri=miss.canonical_uri
    ).one_or_none()
    now = datetime.now(timezone.utc)
    if row is None:
        row = CdrAuditPlanMiss(
            canonical_uri=miss.canonical_uri,
            canonical_lib_name=miss.canonical_lib_name,
            canonical_refnumber=miss.canonical_refnumber,
            seen_count=1,
            first_seen_at=now,
            last_seen_at=now,
            last_request_id=request_id,
        )
        db_session.add(row)
    else:
        row.seen_count = (row.seen_count or 0) + 1
        row.last_seen_at = now
        row.last_request_id = request_id


def record_whole_system_accept(db_session, note: "WholeSystemAccept", *,
                               request_id: str | None) -> None:
    """Idempotently record a system-level acceptance to
    ``cdr_audit_whole_system_accept`` (#872).

    Deliberately identical in shape to ``record_plan_miss``: one row per
    canonical_uri, ``seen_count`` on repeats. The two tables are read
    together — one says what plan refused, the other what plan accepted
    without being asked about the specific code.
    """
    from app.models.resources import CdrAuditWholeSystemAccept

    if not note.canonical_uri:
        return

    row = db_session.query(CdrAuditWholeSystemAccept).filter_by(
        canonical_uri=note.canonical_uri
    ).one_or_none()
    now = datetime.now(timezone.utc)
    if row is None:
        row = CdrAuditWholeSystemAccept(
            canonical_uri=note.canonical_uri,
            canonical_lib_name=note.canonical_lib_name,
            canonical_refnumber=note.canonical_refnumber,
            seen_count=1,
            first_seen_at=now,
            last_seen_at=now,
            last_request_id=request_id,
        )
        db_session.add(row)
    else:
        row.seen_count = (row.seen_count or 0) + 1
        row.last_seen_at = now
        row.last_request_id = request_id
