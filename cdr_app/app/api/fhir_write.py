"""FHIR write API for the CDR — platform-plan §1.2.

Endpoints:

  - ``POST /api/v1/fhir/Bundle`` — transaction-bundle endpoint, per-entry
    dispatch (§1.2.a, §1.3.i).
  - ``POST /api/v1/fhir/<Type>`` — single-resource write (§1.2.b).
  - ``PUT /api/v1/fhir/<Type>/<guid>`` — update (with optimistic
    concurrency via ``If-Match``).

Every write goes through:

    canonicalise → dedup-lookup → insert-or-update-with-history →
    sync_group → mapping_version → change_feed.

Errors:
  - 422 + ``xlate_miss`` OperationOutcome   (§1.2.d.i)
  - 422 + ``plan_miss`` OperationOutcome    (§1.2.d.ii)
  - 422 + ``xlate_not_configured``          when this CDR has no xlate
    service at all, so the coding can never be translated here (#833).
    Terminal on purpose — distinct from the 503 below, which invites a
    retry.
  - 422 + ``clinical_note_*``               a Clinical Note whose text, header
    or status breaks the v1.0 limits, or that names no CarePlan (T-0013)
  - 412 Precondition Failed on stale If-Match (§1.2.h)
  - 503 + ``transient`` OperationOutcome   when xlate or plan unreachable
  - 400 / 404 / 405 for malformed bodies / unknown types / wrong verb
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request

from app.services.canonicalisation import (
    CanonicalisationResult,
    Canonicaliser,
    operation_outcome_plan_miss,
    operation_outcome_transient,
    operation_outcome_xlate_miss,
    operation_outcome_xlate_not_configured,
    record_plan_miss,
    record_whole_system_accept,
)
from app.auth import fhir_write_refusal, whole_system_assertion_refused_for
from app.services import clinical_note
from app.services.plan_client import PlanClient
from app.services.resource_writer import (
    EtagMismatch,
    IntegerPatientReference,
    ReviewLocked,
    UnknownResourceType,
    WriteContext,
    write_resource,
)
from app.services.xlate_client import XlateClient
from app import db


log = logging.getLogger(__name__)


bp = Blueprint("fhir_write", __name__)


@bp.before_request
def _only_services_and_su_write():
    """DEBT-26: every route on this blueprint writes. A regular SSO user gets
    403 here, before any body is read (auth.fhir_write_refusal)."""
    reason = fhir_write_refusal()
    if reason:
        return jsonify(_operation_outcome("error", "forbidden", reason)), 403
    return None


# ---------------------------------------------------------------------------
# Lazy singletons — one xlate / plan client per app
# ---------------------------------------------------------------------------

def _get_canonicaliser() -> Canonicaliser:
    if not hasattr(current_app, "_canonicaliser"):
        xlate = XlateClient()
        plan = PlanClient()
        current_app._canonicaliser = Canonicaliser(xlate=xlate, plan=plan)
    return current_app._canonicaliser


# ---------------------------------------------------------------------------
# Request → WriteContext extractor
# ---------------------------------------------------------------------------

def _patient_org_guid_from_request() -> str | None:
    """The PATIENT's organisation for this write (#818).

    Header first, then the clinical context in the body — accepting BOTH
    payload shapes for the same reason `ingest_pipeline._clinical_context_from`
    does (#820): a producer that puts the canonical fields at the top level
    must not be silently dropped. Returns None when nothing says, so the
    column stays NULL rather than being invented; a NULL is visible only to
    admins once Rule 24 scopes on this column, which is the fail-closed
    direction.
    """
    hdr = (request.headers.get("X-Patient-Org-Guid") or "").strip()
    if hdr:
        return hdr
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return None
    nested = body.get("clinical_context")
    if isinstance(nested, dict) and nested.get("patient_org_guid"):
        return str(nested["patient_org_guid"]).strip() or None
    v = body.get("patient_org_guid")
    return str(v).strip() or None if v else None


def _extract_context() -> WriteContext:
    return WriteContext(
        # #1006: NULL when the producer does not say. This used to default to
        # "00000000-0000-0000-0000-000000000000", an invented organisation
        # indistinguishable from a real one (icd11's 9 Conditions landed with
        # it). Same rule as patient_org_guid (#818): unknown reads as unknown.
        org_guid=((request.headers.get("X-Org-Guid") or "").strip()
                  or (request.args.get("org_guid") or "").strip()
                  or None),
        patient_org_guid=_patient_org_guid_from_request(),
        source=request.headers.get("X-Source-Service") or "unknown",
        source_request_id=request.headers.get("X-Request-Id"),
        sim_run_id=request.headers.get("X-Sim-Run-Id"),
        if_match_etag=request.headers.get("If-Match"),
        mapping_version=current_app.config.get("MAPPING_VERSION") or os.environ.get("MAPPING_VERSION"),
    )


def _operation_outcome(severity: str, code: str, text: str) -> dict:
    return {
        "resourceType": "OperationOutcome",
        "issue": [{
            "severity": severity,
            "code": code,
            "details": {"text": text},
        }],
    }


# ---------------------------------------------------------------------------
# Single-resource write helpers
# ---------------------------------------------------------------------------

#: #1054: types written ONLY through /api/v1/record (by the journal: record.pdhc
#: until #1064, dashboard.pdhc since). The
#: generic surface below is open to every write identity in
#: KNOWN_FHIR_SERVICES (sim, gateway, icd11), none of which authors medical
#: decisions; a decision written here would carry no acting professional.
RECORD_ONLY_TYPES = frozenset({"ClinicalImpression"})


def _write_one(fhir: dict, ctx: WriteContext, *,
               resource_id: str | None = None,
               update_by_guid: str | None = None,
               via_record: bool = False) -> tuple[dict, int, dict]:
    """Run the canonicalisation + write path for one resource.

    Returns ``(body, http_status, response_headers)``.
    ``via_record`` is passed only by app/api/record_write.py.
    """
    rt = fhir.get("resourceType")
    if not rt:
        return _operation_outcome(
            "error", "structure", "resource missing resourceType"
        ), 400, {}
    if rt in RECORD_ONLY_TYPES and not via_record:
        return _operation_outcome(
            "error", "forbidden",
            f"{rt} is written only through /api/v1/record "
            f"(#1054, #1064)"), 403, {}

    # T-0023: only this CDR marks a row as derived from a note. The extractor
    # calls write_resource itself, so whatever comes through here is inbound.
    fhir = clinical_note.strip_derived_tag(fhir)

    # T-0013: a Clinical Note's text and header. Before canonicalisation, so a
    # note that is refused anyway costs no upstream call.
    fhir, note_error = clinical_note.check(fhir)
    if note_error:
        return _operation_outcome("error", "value", note_error), 422, {}

    # #857 / #874 — checked BEFORE canonicalisation, which costs an upstream
    # round trip we would only throw away. This is an authorisation refusal,
    # not a content one, so 403 rather than the 422 the plan_miss / xlate_miss
    # paths return: the code may be perfectly valid and still not this
    # caller's to assert.
    #
    # It also has to run here rather than on the canonicalisation result,
    # which would be the authoritative signal (#872's `whole_system_accepts`):
    # that result only covers the code paths `_CODE_PATHS` walks, so a
    # fabricated classification code in `bodySite` or `evidence.code` would
    # pass. The gate is deliberately broader than the canonicaliser.
    refusal = whole_system_assertion_refused_for(fhir)
    if refusal:
        log.warning("whole_system_assertion_refused: %s", refusal)
        return _operation_outcome("error", "forbidden", refusal), 403, {}

    if via_record and rt == "Observation":
        # T-0013: the journal door lets in one Observation, the Clinical Note,
        # and has checked that its code is the note's own concept and LOINC
        # (clinical_note.journal_error). There is nothing to translate, and
        # cdr1 has no xlate: asking would refuse every note (#833).
        result = CanonicalisationResult(
            status="ok", rewritten=fhir,
            primary_canonical_uri=clinical_note.CONCEPT_CANONICAL)
    else:
        result = _get_canonicaliser().canonicalise(fhir)

    if result.status == "transient":
        return operation_outcome_transient(
            result.transient_reason or "upstream service unreachable"
        ), 503, {}

    if result.status == "xlate_not_configured":
        # 422, not 503: xlate does not exist on this deployment, so a
        # retry can never succeed (#833). Logged at error level because
        # it means a producer is sending codings this CDR cannot accept.
        log.error(
            "xlate_not_configured: refusing %s write, XLATE_BASE_URL unset", rt
        )
        return operation_outcome_xlate_not_configured(result.misses), 422, {}

    if result.status == "xlate_miss":
        return operation_outcome_xlate_miss(result.misses), 422, {}

    if result.status == "plan_miss":
        # Bookkeep each plan_miss canonical (§1.2.d.ii). Caller commits.
        for miss in result.misses:
            if miss.kind == "plan_miss":
                record_plan_miss(db.session, miss, request_id=ctx.source_request_id)
        return operation_outcome_plan_miss(result.misses), 422, {}

    # status == ok
    rewritten = result.rewritten or fhir
    ctx.primary_canonical_uri = result.primary_canonical_uri
    # Record codings plan accepted at SYSTEM level rather than per code
    # (#872). Mirrors the plan_miss bookkeeping above: the write proceeds
    # either way, but afterwards the repository can say on what basis each
    # code got in. Caller commits.
    for note in result.whole_system_accepts:
        record_whole_system_accept(
            db.session, note, request_id=ctx.source_request_id)
    # FHIR R5 "update as create" (PUT-by-id semantics): when the body
    # carries an `id` and the caller didn't pass an explicit
    # update_by_guid, route through the update-by-guid path so the
    # writer upserts under that id (insert-if-missing, version-bump if
    # present) rather than minting a new UUID. Required for sim
    # provenance — every Observation/Condition references
    # Patient/<sim_guid>, and sim re-emits the same logical fact across
    # daily bundles using a stable content-addressed id, so we MUST
    # upsert by id or the second occurrence trips the unique constraint
    # on the per-type guid column. Applies to direct POSTs and Bundle
    # entries (sim's bundles use `request.method=PUT`, but the
    # dispatcher previously dropped that and forced POST semantics).
    if resource_id is None and update_by_guid is None:
        body_id = rewritten.get("id")
        if isinstance(body_id, str) and body_id:
            update_by_guid = body_id
    try:
        outcome = write_resource(
            rewritten, ctx,
            resource_id=resource_id,
            update_by_guid=update_by_guid,
        )
    except IntegerPatientReference as e:
        return _operation_outcome("error", "value", str(e)), 422, {}
    except UnknownResourceType as e:
        return _operation_outcome("error", "not-supported", str(e)), 422, {}
    except EtagMismatch as e:
        return _operation_outcome("error", "conflict", str(e)), 412, {}
    except ReviewLocked as e:
        return _operation_outcome("error", "conflict", str(e)), 409, {}

    headers = {
        "ETag": outcome.etag,
        "Location": f"/api/v1/fhir/{outcome.location}",
    }
    status = 201 if outcome.operation == "created" else 200
    return outcome.resource, status, headers


# ---------------------------------------------------------------------------
# POST /api/v1/fhir/<Type>
# ---------------------------------------------------------------------------

@bp.post("/<resource_type>")
def post_resource(resource_type: str):
    """Create a new resource of ``resource_type``.

    Body must be a single FHIR resource whose ``resourceType`` matches
    the URL path.
    """
    fhir = request.get_json(silent=True)
    if not isinstance(fhir, dict):
        return jsonify(_operation_outcome(
            "error", "structure", "request body must be a FHIR resource (JSON object)"
        )), 400

    if fhir.get("resourceType") != resource_type:
        return jsonify(_operation_outcome(
            "error",
            "structure",
            f"resourceType '{fhir.get('resourceType')}' "
            f"does not match URL path '/{resource_type}'",
        )), 400

    ctx = _extract_context()
    try:
        body, status, headers = _write_one(fhir, ctx)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    resp = jsonify(body)
    resp.status_code = status
    for k, v in headers.items():
        resp.headers[k] = v
    return resp


# ---------------------------------------------------------------------------
# PUT /api/v1/fhir/<Type>/<guid>  — update with optimistic concurrency
# ---------------------------------------------------------------------------

@bp.put("/<resource_type>/<guid>")
def put_resource(resource_type: str, guid: str):
    """Update an existing resource. Requires ``If-Match`` for the current
    version's ETag (§1.2.h)."""
    fhir = request.get_json(silent=True)
    if not isinstance(fhir, dict):
        return jsonify(_operation_outcome(
            "error", "structure", "request body must be a FHIR resource"
        )), 400

    if fhir.get("resourceType") != resource_type:
        return jsonify(_operation_outcome(
            "error", "structure", "resourceType / URL mismatch"
        )), 400

    fhir["id"] = guid
    ctx = _extract_context()
    try:
        body, status, headers = _write_one(fhir, ctx, update_by_guid=guid)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    resp = jsonify(body)
    resp.status_code = status
    for k, v in headers.items():
        resp.headers[k] = v
    return resp


# ---------------------------------------------------------------------------
# POST /api/v1/fhir/Bundle  — transaction / batch dispatch
# ---------------------------------------------------------------------------

@bp.post("/Bundle")
def post_bundle():
    """Per-entry dispatch of a transaction or batch Bundle.

    For ``type=transaction``: atomic — any per-entry failure rolls back
    the whole bundle.
    For ``type=batch``: per-entry error reporting; successful entries
    persist, failed entries get an OperationOutcome in their slot.
    """
    bundle = request.get_json(silent=True)
    if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
        return jsonify(_operation_outcome(
            "error", "structure", "request body must be a FHIR Bundle"
        )), 400

    btype = bundle.get("type", "batch")
    if btype not in ("transaction", "batch"):
        return jsonify(_operation_outcome(
            "error",
            "value",
            f"Bundle.type '{btype}' must be 'transaction' or 'batch'",
        )), 400

    ctx = _extract_context()
    entries = bundle.get("entry") or []

    response_entries: list[dict] = []
    if btype == "transaction":
        # Run each entry; on first failure, rollback the whole bundle.
        try:
            for i, entry in enumerate(entries):
                fhir = entry.get("resource")
                if not isinstance(fhir, dict):
                    raise _BundleEntryError(
                        index=i, status=400,
                        body=_operation_outcome(
                            "error", "structure",
                            f"entry[{i}].resource must be a FHIR resource",
                        ),
                    )
                body, status, headers = _write_one(fhir, ctx)
                if status >= 400:
                    raise _BundleEntryError(index=i, status=status, body=body)
                response_entries.append({
                    "response": {
                        "status": str(status),
                        "location": headers.get("Location"),
                        "etag": headers.get("ETag"),
                    },
                    "resource": body,
                })
            db.session.commit()
        except _BundleEntryError as e:
            db.session.rollback()
            return jsonify({
                "resourceType": "Bundle",
                "type": "transaction-response",
                "issue_at_entry": e.index,
                "issue": e.body,
            }), e.status
    else:
        # Batch: per-entry commits; failed entries don't poison successful ones.
        for i, entry in enumerate(entries):
            fhir = entry.get("resource")
            if not isinstance(fhir, dict):
                response_entries.append({
                    "response": {
                        "status": "400",
                        "outcome": _operation_outcome(
                            "error", "structure",
                            f"entry[{i}].resource must be a FHIR resource",
                        ),
                    }
                })
                continue
            try:
                body, status, headers = _write_one(fhir, ctx)
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            response_entries.append({
                "response": {
                    "status": str(status),
                    "location": headers.get("Location"),
                    "etag": headers.get("ETag"),
                    "outcome": body if status >= 400 else None,
                },
                "resource": body if status < 400 else None,
            })

    return jsonify({
        "resourceType": "Bundle",
        "type": f"{btype}-response",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "entry": response_entries,
    }), 200


class _BundleEntryError(Exception):
    def __init__(self, *, index: int, status: int, body: dict):
        self.index = index
        self.status = status
        self.body = body
