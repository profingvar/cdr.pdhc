"""FHIR R5 read / search / vread / $everything / $stats.

Implements platform-plan §1.3. Endpoints (all under /api/v1/fhir/):

  GET  /<Type>                            — Search
  GET  /<Type>/<guid>                     — read instance
  GET  /<Type>/<guid>/_history            — version list
  GET  /<Type>/<guid>/_history/<vid>      — vread specific snapshot
  GET  /Patient/<guid>/$everything        — patient compartment Bundle
  GET  /Observation/$stats                — numeric summary stats
  GET  /events                            — change_feed long-poll (§1.5)

NO TERMINOLOGY HERE, and this header used to say otherwise. Until 2026-10-31
it listed three more endpoints:

  POST /CodeSystem/$lookup                — proxy to termbank.pdhc
  POST /ConceptMap/$translate             — proxy to xlate.pdhc
  POST /ValueSet/$validate-code           — proxy to plan.pdhc

**None of them has existed since 2026-06-28.** They were deleted deliberately
by #290 (SSOT phase 4, commit 6b86e7c, −105 lines): they were pure HTTP
passthroughs, cdr held no terminology data, and plan.pdhc has owned
terminology since 2026-06-22. Clients call plan.pdhc / termbank.pdhc /
xlate.pdhc directly.

The code was right for four months and the header advertised a capability the
module does not have — the same class as #804, where a docstring's promise was
mistaken for a check. Recorded rather than silently deleted so the next person
reading an old client, a stale integration note or this file's history finds
the reason here instead of concluding the routes were lost by accident.

Search supports the demonstrator subset called out in §1.3.a:
patient, code, date (ge/le), category, _tag, _has, _include,
_revinclude, plus chained search ``patient.identifier=…``.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import and_, or_

from app import db
from app.auth import patient_scope_clause, scope_org_guids
from app.models.resources import (
    ChangeFeed,
    history_model,
    live_model,
)
from app.services.analysis_consent import (
    check_patient_allowed,
    consent_allowed_guids,
)
from app.services.clinical_note import sql_may_be_note
from app.services.read_audit import record_read_audit


# ---------------------------------------------------------------------------
# #1061: the patient's care unit for record.pdhc, and for nobody else
# ---------------------------------------------------------------------------
#
# record.pdhc reads Observations here with its own READ-ONLY key (#1054), so
# this service answers it organisation-blind, and record must apply spärr
# itself (eps care-access-check). That check needs the unit the result was
# AUTHORED under: the patient's care unit at order time,
# `observation.patient_org_guid` (#768/#809) -- never `org_guid`, which is the
# PERFORMER. That column is not in the stored FHIR body, so record could only
# find it through its own vidimering tasks, which exist for results after the
# sync started; every older result was withheld.
#
# So, on a read made with record's key and only then, each Observation carries
#     meta.tag {system: "urn:pdhc:patient-org-guid", code: <guid>}
# A meta.tag is security/workflow metadata in FHIR, never clinical content,
# and record strips it before anything is exported. The STORED raw_json is
# never touched: the tag goes on a copy. A row with no patient_org_guid gets
# no tag (record then withholds the result and counts it). Other callers see
# exactly what they saw before (narrowest list that works).
PATIENT_ORG_TAG_SYSTEM = "urn:pdhc:patient-org-guid"
PATIENT_ORG_TAG_SERVICES = frozenset({"record.pdhc"})

#: analyse.pdhc's nodes count per clinic, and need the same unit for it. Only
#: when the read asks (`_pdhc_patient_org=1`): analyse also passes rows on to
#: other callers, and those must keep looking as they did.
PATIENT_ORG_ON_REQUEST_SERVICES = frozenset({"analyse.pdhc"})

#: #1070/#1044: a service that only ever sees CARE-recorded rows. eps derives
#: the patient card from these Conditions, and a patient-generated row is never
#: an EPS source, so the search drops rows with a data_origin for it.
CARE_RECORDED_ONLY_SERVICES = frozenset({"eps.pdhc"})

#: T-0022: a Clinical Note is free text written for care. A service that reads
#: for analysis never gets one; nor does a person, see `_notes_withheld`.
NO_CLINICAL_NOTES_SERVICES = frozenset({"analyse.pdhc"})


def _notes_withheld() -> bool:
    """True when this caller may not see Clinical Notes: an analysis service,
    or any person who is not a system administrator (the loader admits those
    through the analysis phase only, auth.has_analysis_access)."""
    if getattr(g, "source_service", None) in NO_CLINICAL_NOTES_SERVICES:
        return True
    blob = getattr(g, "access_blob", None) or {}
    return blob.get("user_type") != "service" and not blob.get("is_su_admin")


def _without_notes(query, Model):
    """`query` minus Clinical Notes, for a caller they are withheld from. In
    SQL, so that `_count`, `_pdhc_counts` and `_has` leave them out too."""
    if (Model.__tablename__ in ("observation", "observation_history", "change_feed")
            and _notes_withheld()):
        return query.filter(~sql_may_be_note(Model))
    return query


def _wants_patient_org() -> bool:
    source = getattr(g, "source_service", None)
    return source in PATIENT_ORG_TAG_SERVICES or (
        source in PATIENT_ORG_ON_REQUEST_SERVICES
        and request.args.get("_pdhc_patient_org") == "1")


def _out(row, resource_type: str):
    """The FHIR body to serve for `row`: its stored raw_json, or for a caller
    that may have it a copy of an Observation with the patient-org tag."""
    body = row.raw_json
    if (resource_type != "Observation" or not _wants_patient_org()
            or not isinstance(body, dict)):
        return body
    org = getattr(row, "patient_org_guid", None)
    if not org:
        return body
    out = dict(body)
    meta = dict(out.get("meta") or {})
    tags = [t for t in (meta.get("tag") or [])
            if not (isinstance(t, dict) and t.get("system") == PATIENT_ORG_TAG_SYSTEM)]
    tags.append({"system": PATIENT_ORG_TAG_SYSTEM, "code": str(org)})
    meta["tag"] = tags
    out["meta"] = meta
    return out


def _row_patient_guid(row) -> str | None:
    """Patient rows identify themselves; every other type carries
    patient_guid (§1.1.b common columns)."""
    return getattr(row, "patient_guid", None) or getattr(row, "guid", None)


log = logging.getLogger(__name__)


bp = Blueprint("fhir_read", __name__)


_RESOURCE_TYPES = [
    "Patient", "Observation", "QuestionnaireResponse", "Condition",
    "MedicationStatement", "MedicationRequest", "AllergyIntolerance",
    "Procedure", "Encounter", "DiagnosticReport",
    "ClinicalImpression",   # #1054
    "Flag",                 # operator 2026-12-02: medical alerts
    "Immunization", "DeviceUsage",   # operator 2026-12-02: patient summary
]


def _operation_outcome(severity: str, code: str, text: str) -> dict:
    return {
        "resourceType": "OperationOutcome",
        "issue": [{
            "severity": severity,
            "code": code,
            "details": {"text": text},
        }],
    }


def _service_scope_headers() -> tuple[bool, list[str]]:
    """``(X-Is-Admin == "1", X-Org-Guids)`` -- but only when THIS request was
    authenticated by a valid service key (auth._service_key_outcome sets
    ``g.source_service`` and the loader a ``user_type == "service"`` blob).
    For anyone else, including every SSO user, ``(False, [])``: DEBT-26, the
    headers are caller-controlled and must never widen a person's scope."""
    blob = getattr(g, "access_blob", None) or {}
    if not (getattr(g, "source_service", None)
            and blob.get("user_type") == "service"):
        return False, []
    is_admin = request.headers.get("X-Is-Admin") == "1"
    orgs = [s.strip() for s in request.headers.get("X-Org-Guids", "").split(",")
            if s.strip()]
    return is_admin, orgs


def _org_filter(query, Live, *, request_args=None):
    """Apply Rule 24 org-scoping.

    Authoritative source is the SSO / service-key access blob loaded by
    ``app.auth.install_request_loader`` into ``g.access_blob``:
        - ``is_su_admin = True``  → bypass scoping (admin sees all).
        - ``affiliations[].care_unit_guid`` → scope to that set (the legacy
          ``organization_ids`` is no longer read, 2026-11-14).
    The legacy ``X-Is-Admin`` / ``X-Org-Guids`` headers are honoured ONLY
    for a caller authenticated by a valid service key (DEBT-26). For a
    person (SSO session) they are ignored: a browser can send any header.

    Every row read passes here, so this is also where Clinical Notes are
    withheld from analysis callers (T-0022).
    """
    query = _without_notes(query, Live)
    blob = getattr(g, "access_blob", None) or {}
    if blob.get("is_su_admin"):
        return query
    # M0 #416: Zone-1 scope from affiliations[] only (the organization_ids
    # fallback was removed 2026-11-14), shared with auth._blob_to_user.
    #
    # #818 — scoped on patient_org_guid, NOT org_guid. Rule 24 asks "rows whose
    # PATIENT belongs to one of my care units"; org_guid is the PERFORMER, so
    # the old filter asked a different question. It also compared two different
    # IDENTIFIER SPACES and therefore matched nothing: measured 2026-10-20,
    # `scope_org_guids` returns affiliations[].care_unit_guid and every one of
    # sso's 10 affiliation rows holds a care-unit/organisation guid, while
    # `org_guid` holds the ips CLINIC guid (cdr2: performer 02b83b6b/880d2fe5
    # against patient org 7d55624c/560fcbe4, and no clinic's care_unit_guid
    # equals any performer value). So this was failing CLOSED for every
    # non-admin reader rather than over-granting, and the repoint restores
    # access it never actually gave. patient_org_guid is indexed per resource
    # table (ix_<table>_patient_org) and set on every live model via
    # _common_live_columns, so this applies to every FHIR resource type.
    org_ids = scope_org_guids(blob)
    if org_ids:
        return query.filter(patient_scope_clause(Live, org_ids))

    # Legacy header path, service-key callers only (DEBT-26). Same column,
    # same reason: X-Org-Guids carries the caller's care units, which is the
    # patient-org question.
    hdr_admin, hdr_orgs = _service_scope_headers()
    if hdr_admin:
        return query
    if hdr_orgs:
        return query.filter(patient_scope_clause(Live, hdr_orgs))

    # Nothing to scope by — non-admin user with no orgs sees nothing.
    # Fail closed, on the same column the two branches above scope by.
    return query.filter(Live.patient_org_guid == "__no_org__")


# ---------------------------------------------------------------------------
# GET /<Type>/<guid>  — instance read (§1.3 / FHIR read interaction)
# ---------------------------------------------------------------------------

@bp.get("/<resource_type>/<guid>")
def read_instance(resource_type: str, guid: str):
    if resource_type not in _RESOURCE_TYPES:
        return jsonify(_operation_outcome(
            "error", "not-supported",
            f"Resource type '{resource_type}' is not handled by cdr.pdhc.",
        )), 404

    Live = live_model(resource_type)
    q = db.session.query(Live).filter(Live.guid == guid)
    q = _org_filter(q, Live)
    row = q.one_or_none()
    if row is None:
        return jsonify(_operation_outcome("error", "not-found", "resource not found")), 404
    check_patient_allowed(_row_patient_guid(row))  # #422
    record_read_audit(resource_type=resource_type,  # X1 #443
                      patient_guid=_row_patient_guid(row), n_rows=1)
    resp = jsonify(_out(row, resource_type))
    resp.headers["ETag"] = row.etag or f'W/"{row.version_id}"'
    return resp, 200


# ---------------------------------------------------------------------------
# GET /<Type>/<guid>/_history  — version list (§1.3.h)
# ---------------------------------------------------------------------------

@bp.get("/<resource_type>/<guid>/_history")
def history_list(resource_type: str, guid: str):
    if resource_type not in _RESOURCE_TYPES:
        return jsonify(_operation_outcome(
            "error", "not-supported", "unsupported resource type",
        )), 404

    Live = live_model(resource_type)
    Hist = history_model(resource_type)

    live_q = _org_filter(db.session.query(Live).filter(Live.guid == guid), Live)
    live_row = live_q.one_or_none()
    hist_rows = (
        _org_filter(db.session.query(Hist).filter(Hist.guid == guid), Hist)
        .order_by(Hist.version_id.desc())
        .all()
    )
    if live_row is None and not hist_rows:
        return jsonify(_operation_outcome("error", "not-found", "resource not found")), 404
    check_patient_allowed(_row_patient_guid(live_row or hist_rows[0]))  # #422
    record_read_audit(resource_type=resource_type,  # X1 #443
                      patient_guid=_row_patient_guid(live_row or hist_rows[0]),
                      n_rows=(1 if live_row else 0) + len(hist_rows))

    entries = []
    if live_row is not None:
        entries.append({
            "fullUrl": f"{resource_type}/{guid}/_history/{live_row.version_id}",
            "resource": _out(live_row, resource_type),
        })
    for r in hist_rows:
        entries.append({
            "fullUrl": f"{resource_type}/{guid}/_history/{r.version_id}",
            "resource": _out(r, resource_type),
        })
    bundle = {
        "resourceType": "Bundle",
        "type": "history",
        "timestamp": _now_iso(),
        "total": len(entries),
        "entry": entries,
    }
    return jsonify(bundle), 200


# ---------------------------------------------------------------------------
# GET /<Type>/<guid>/_history/<vid>  — vread (§1.3.h)
# ---------------------------------------------------------------------------

@bp.get("/<resource_type>/<guid>/_history/<int:vid>")
def vread(resource_type: str, guid: str, vid: int):
    if resource_type not in _RESOURCE_TYPES:
        return jsonify(_operation_outcome(
            "error", "not-supported", "unsupported resource type",
        )), 404

    Live = live_model(resource_type)
    Hist = history_model(resource_type)

    live_row = _org_filter(
        db.session.query(Live).filter(Live.guid == guid),
        Live,
    ).one_or_none()
    if live_row is not None and live_row.version_id == vid:
        check_patient_allowed(_row_patient_guid(live_row))  # #422
        record_read_audit(resource_type=resource_type,  # X1 #443
                          patient_guid=_row_patient_guid(live_row), n_rows=1)
        resp = jsonify(_out(live_row, resource_type))
        resp.headers["ETag"] = live_row.etag or f'W/"{vid}"'
        return resp, 200

    hist_row = _org_filter(
        db.session.query(Hist).filter(Hist.guid == guid, Hist.version_id == vid),
        Hist,
    ).one_or_none()
    if hist_row is None:
        return jsonify(_operation_outcome("error", "not-found", "version not found")), 404
    check_patient_allowed(_row_patient_guid(hist_row))  # #422
    record_read_audit(resource_type=resource_type,  # X1 #443
                      patient_guid=_row_patient_guid(hist_row), n_rows=1)
    resp = jsonify(_out(hist_row, resource_type))
    resp.headers["ETag"] = hist_row.etag or f'W/"{vid}"'
    return resp, 200


# ---------------------------------------------------------------------------
# GET /<Type>  — search (§1.3.a, §1.3.f, §1.3.g)
# ---------------------------------------------------------------------------

@bp.get("/<resource_type>")
def search(resource_type: str):
    if resource_type not in _RESOURCE_TYPES:
        return jsonify(_operation_outcome(
            "error", "not-supported", "unsupported resource type",
        )), 404

    Live = live_model(resource_type)

    q = _org_filter(db.session.query(Live), Live)
    if (getattr(g, "source_service", None) in CARE_RECORDED_ONLY_SERVICES
            and hasattr(Live, "data_origin")):
        q = q.filter(Live.data_origin.is_(None))   # #1070/#1044

    # ----- chained search: patient.identifier=... ------------------------
    chained_pat_ident = request.args.get("patient.identifier") \
                        or request.args.get("subject.identifier")
    if chained_pat_ident:
        Patient = live_model("Patient")
        # Match against any identifier value in the JSONB array.
        # SQLite JSONB-ish: we filter in Python after fetching candidates.
        candidate_pats = _filter_patients_by_identifier(Patient, chained_pat_ident)
        pat_guids = [p.guid for p in candidate_pats]
        if not pat_guids:
            q = q.filter(False)
        else:
            q = q.filter(Live.patient_guid.in_(pat_guids))

    # ----- _has reverse-chain (§1.3.d) -----------------------------------
    # Syntax: _has:<TargetType>:<refField>:<targetParam>=<value>
    # Example on Patient: _has:Observation:patient:code=4548-4 →
    #   Patients who have an Observation with code=4548-4 referencing them.
    for has_arg in [k for k in request.args.keys() if k.startswith("_has:")]:
        q = _apply_has_filter(q, Live, resource_type, has_arg, request.args.get(has_arg))

    # ----- direct params -------------------------------------------------
    # patient / subject. Accepts ONE guid, a comma-separated list, or the
    # parameter repeated — all treated as "any of these" (#701).
    #
    # Comma-separated is FHIR's OR syntax and is the canonical form here.
    # Repeated parameters are strictly an AND in FHIR, which on a
    # single-valued subject reference can only ever match nothing, so no
    # legitimate client depends on that reading; unioning them instead is
    # useful and cannot change any answer that was previously non-empty.
    #
    # The reason this exists: an analysis node excludes spärr-blocked
    # patients BEFORE it reads, and that ordering is the security argument,
    # not a detail. Passing the surviving patients as an allow-list is what
    # lets a node narrow a cohort here without the CDR first handing back
    # rows belonging to blocked patients.
    try:
        patient_guids = _requested_patients()
    except _SearchParamError as e:
        return jsonify(_operation_outcome("error", "invalid", str(e))), 400
    if patient_guids:
        # A Patient row IS the patient: its own guid is the key and its
        # patient_guid column (a common column) is always NULL. Filtering
        # Patient on patient_guid matched nothing, so an analysis node could
        # not read demographics for its cohort in one call (2026-11-20).
        if resource_type == "Patient" or not hasattr(Live, "patient_guid"):
            col = Live.guid
        else:
            col = Live.patient_guid
        q = q.filter(col.in_(patient_guids))

    code = request.args.get("code")
    if code:
        q = _filter_by_code(q, Live, code)

    # date=ge2024-01-01 / date=le2024-12-31  (FHIR prefix syntax)
    for date_arg in request.args.getlist("date"):
        q = _apply_date_filter(q, Live, date_arg)

    # value-quantity=ge5 / ge5||mg  (#698) — lets an analysis node narrow a
    # cohort in SQL instead of reading every candidate. Applied BEFORE the
    # consent filter, exactly like `code` and `date`: the rows that come back
    # are still consent-filtered, so this narrows what is read without
    # widening what is returned.
    try:
        for qty_arg in request.args.getlist("value-quantity"):
            q = _apply_value_quantity_filter(q, Live, qty_arg)
    except _SearchParamError as e:
        # 400 with a reason, not a 500 and not a silent pass. A dropped value
        # predicate returns more rows than were asked for, and the caller
        # cannot tell the difference from a genuinely wider cohort.
        return jsonify(_operation_outcome("error", "invalid", str(e))), 400

    # _id
    for id_arg in request.args.getlist("_id"):
        q = q.filter(Live.guid == id_arg)

    # encounter=<guid> or Encounter/<guid> (#1054): on a type whose table
    # carries the encounter (ClinicalImpression). Elsewhere a 400, not a
    # silently ignored filter that returns MORE rows than were asked for.
    enc_arg = request.args.get("encounter")
    if enc_arg is not None:
        if not hasattr(Live, "encounter_guid"):
            return jsonify(_operation_outcome(
                "error", "not-supported",
                f"encounter is not a search parameter on {resource_type}")), 400
        q = q.filter(Live.encounter_guid == enc_arg.strip().rsplit("/", 1)[-1])

    # _pdhc_counts=patient,code — how many rows per (patient, code), counted
    # in SQL (2026-11-18, analyse's cohort preview and its minimum-measures
    # filter). It rides on THIS search so the org scope above, every filter
    # above, the consent filter and the read audit apply exactly as they do to
    # the rows themselves; a separate endpoint would have to re-implement all
    # four and could drift. Rows are never returned, only counts.
    counts_arg = request.args.get("_pdhc_counts")
    if counts_arg is not None:
        if counts_arg != "patient,code":
            return jsonify(_operation_outcome(
                "error", "invalid",
                "_pdhc_counts supports only 'patient,code'")), 400
        if not (hasattr(Live, "patient_guid") and hasattr(Live, "code_canonical")):
            return jsonify(_operation_outcome(
                "error", "not-supported",
                f"_pdhc_counts is not available on {resource_type}")), 400
        from sqlalchemy import func
        grouped = (q.with_entities(Live.patient_guid, Live.code_canonical,
                                   func.count())
                   .filter(Live.patient_guid.isnot(None))
                   .group_by(Live.patient_guid, Live.code_canonical)
                   .all())
        guids = {p for p, _, _ in grouped}
        allowed = consent_allowed_guids(guids) if guids else set()
        out = [{"patient": p, "code": c, "n": int(n)}
               for p, c, n in grouped if p in allowed]
        record_read_audit(resource_type=resource_type,
                          n_rows=sum(r["n"] for r in out))
        return jsonify({"resourceType": "PdhcCounts",
                        "group_by": ["patient", "code"],
                        "counts": out}), 200

    # _tag — looks at meta_tag JSON array for {system, code} matches.
    tag_arg = request.args.get("_tag")
    if tag_arg:
        # JSONB arrays — use the raw column. Fallback to Python filter on SQLite.
        # Postgres-specific search would be `meta_tag @> '[{"code": "..."}]'` but
        # we keep it dialect-portable: pull a candidate set then filter in Python.
        rows = q.limit(1000).all()
        rows = [r for r in rows if _has_tag(r.meta_tag or [], tag_arg)]
        rows = _consent_filter(rows)  # #422
        record_read_audit(resource_type=resource_type, n_rows=len(rows))  # X1 #443
        return _bundle_searchset(rows, resource_type, with_includes=False)

    # _count + sort (default to most recent first by effective_at).
    # Cap raised from 500 → 30000 (2026-04-28 F1 data-shape) so the
    # nurse AGP can read a full 90-day CGM-raw window (~26k points)
    # in one fetch. Gunicorn's 120s timeout + nginx proxy_buffering
    # off (Block B') comfortably handle 30k-row responses.
    count = min(int(request.args.get("_count", 100)), 30000)
    if hasattr(Live, "effective_at"):
        q = q.order_by(Live.effective_at.desc().nullslast())
    q = q.limit(count)

    rows = q.all()
    rows = _consent_filter(rows)  # #422
    record_read_audit(resource_type=resource_type, n_rows=len(rows))  # X1 #443
    return _bundle_searchset(rows, resource_type)


def _consent_filter(rows: list) -> list:
    """Drop rows whose patient is excluded by the operator's role-derived
    purpose (#422). One batched ips call per request; pass-through for
    machine/SU contexts (consent_allowed_guids handles the gating)."""
    guids = {_row_patient_guid(r) for r in rows if _row_patient_guid(r)}
    if not guids:
        return rows
    allowed = consent_allowed_guids(guids)
    if allowed == guids:
        return rows
    return [r for r in rows if _row_patient_guid(r) in allowed]


def _filter_patients_by_identifier(Patient, ident_value: str):
    """Find patient rows whose identifiers JSONB array contains a match.

    ``ident_value`` is either ``"<system>|<value>"`` or just ``"<value>"``.
    """
    parts = ident_value.split("|", 1)
    sys, val = (parts[0], parts[1]) if len(parts) == 2 else (None, parts[0])

    # Pull a bounded candidate set and filter in Python — keeps the code
    # dialect-portable. Volumes are small enough for the demo set; a
    # Postgres-specific JSONB containment query is the obvious upgrade.
    rows = db.session.query(Patient).limit(2000).all()
    out = []
    for r in rows:
        for ident in (r.identifiers or []):
            if val and ident.get("value") != val:
                continue
            if sys and ident.get("system") != sys:
                continue
            out.append(r)
            break
    return out


def _filter_by_code(q, Live, code_arg: str):
    """``code`` may be ``system|code``, ``url|code``, or just ``code``.

    When the caller supplies the system, the equality match against the
    indexed `code_canonical` column is enough — adding a `LIKE '%/<code>'`
    OR-fallback forces a sequential scan on the per-type tables (2M+
    rows on the demo CDRs), which made `$stats` take 4 s+ and timed out
    the dashboard's 2 s fanout. The bare-code path keeps the LIKE since
    no equality form is available."""
    parts = code_arg.split("|", 1)
    if len(parts) == 2:
        system, code = parts
        canonical_with_system = f"{system.rstrip('/')}/{code}"
        return q.filter(Live.code_canonical == canonical_with_system)
    return q.filter(Live.code_canonical.like(f"%/{parts[0]}"))


def _apply_has_filter(q, Live, resource_type: str, has_key: str, value: str):
    """``_has:<Type>:<refField>:<param>=<value>`` reverse-chain.

    Currently supports ``_has:<Type>:patient:code=<code>`` over per-type
    tables that have ``patient_guid`` and ``code_canonical``. Other
    combinations fall through unchanged.
    """
    parts = has_key.split(":")
    if len(parts) != 4:
        return q
    _, target_type, ref_field, param = parts
    if target_type not in _RESOURCE_TYPES:
        return q
    if ref_field != "patient":
        return q
    Target = live_model(target_type)
    if not hasattr(Target, "patient_guid"):
        return q

    # A withheld note must not be found by asking who has one (T-0022).
    inner = _without_notes(db.session.query(Target.patient_guid), Target).distinct()
    if param == "code" and value:
        inner = _filter_by_code(inner, Target, value)
    else:
        return q
    pat_guids = [r[0] for r in inner.all() if r[0] is not None]
    if not pat_guids:
        return q.filter(False)
    if resource_type == "Patient":
        return q.filter(Live.guid.in_(pat_guids))
    if hasattr(Live, "patient_guid"):
        return q.filter(Live.patient_guid.in_(pat_guids))
    return q


def _apply_date_filter(q, Live, date_arg: str):
    """Honour FHIR prefix syntax: gt / ge / lt / le / eq."""
    prefix = date_arg[:2]
    raw = date_arg[2:] if prefix in ("gt", "ge", "lt", "le", "eq") else date_arg
    if prefix not in ("gt", "ge", "lt", "le", "eq"):
        prefix = "eq"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return q
    col = getattr(Live, "effective_at", None)
    if col is None:
        return q
    if prefix == "gt":
        return q.filter(col > dt)
    if prefix == "ge":
        return q.filter(col >= dt)
    if prefix == "lt":
        return q.filter(col < dt)
    if prefix == "le":
        return q.filter(col <= dt)
    return q.filter(col == dt)




#: A URL cannot carry an unbounded allow-list.
#:
#: Was 500 on the reasoning that a guid plus its separator is 37 bytes and "a
#: few hundred fit comfortably inside the usual ~8 KB request line". The 8 KB
#: figure was the wrong limit: it is nginx's `large_client_header_buffers`
#: default, and gunicorn — which answers first, being the server this app
#: actually runs under — defaults `limit_request_line` to **4094**.
#:
#: So 500 was unreachable, and the 400 below was dead code: a caller past the
#: limit got gunicorn's HTML "Request Line is too large", which names neither
#: the parameter nor the cap. Bisected against cdr1, 2026-10-15 (#831):
#:
#:     n=105  ->  200
#:     n=110  ->  400  "Request Line is too large"   (gunicorn, before Flask)
#:
#: 100 instead, so a request WITHIN the documented cap always works and the
#: message below is reachable. It is deliberately not 105: the measured edge
#: is where the patient list alone sits, and `code`, `date` and
#: `value-quantity` share that same request line.
#:
#: Raising this means raising `--limit-request-line` on every CDR and on the
#: reverse proxy too — see #831, which also records the alternative worth
#: preferring if cohorts ever outgrow a few hundred: FHIR's
#: `POST /Observation/_search` with form-encoded parameters, which removes the
#: ceiling rather than negotiating with it.
#:
#: A caller with a larger cohort batches; the node is expected to, and
#: `analyse.pdhc`'s `PATIENTS_PER_REQUEST` is 100 for this reason.
MAX_PATIENT_ALLOWLIST = 100


def _requested_patients() -> list[str]:
    """Every patient guid named by `patient` / `subject`, de-duplicated.

    Accepts "Patient/<guid>" and bare "<guid>", comma-separated lists, and
    the parameter repeated.
    """
    raw: list[str] = []
    for key in ("patient", "subject"):
        for value in request.args.getlist(key):
            raw.extend(value.split(","))

    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        guid = item.strip()
        if "/" in guid:
            guid = guid.rsplit("/", 1)[-1]
        if guid and guid not in seen:
            seen.add(guid)
            out.append(guid)
    if len(out) > MAX_PATIENT_ALLOWLIST:
        raise _SearchParamError(
            f"patient: at most {MAX_PATIENT_ALLOWLIST} may be named in one "
            f"request; batch a larger cohort")
    return out

#: FHIR prefixes on a quantity search. `ne` is included because the analysis
#: spec's Op enum has it, and a node that could express a predicate the CDR
#: silently dropped would get back more rows than it asked for.
_QTY_PREFIXES = ("eq", "ne", "gt", "ge", "lt", "le")


class _SearchParamError(ValueError):
    """A search parameter this CDR understands but cannot honour as written.

    Raised, never swallowed. Ignoring a malformed VALUE predicate returns
    MORE rows than were asked for, and the caller has no way to tell — the
    response looks like a legitimately wider cohort.
    """


def _apply_value_quantity_filter(q, Live, arg: str):
    """FHIR R5 ``value-quantity`` (#698).

    Syntax: ``[prefix][number]`` optionally followed by ``|system|code``,
    e.g. ``ge5``, ``ge5|http://unitsofmeasure.org|mg``, ``ge5||mg``.

    Filters on the indexed ``value_quantity`` column, so a caller can narrow
    a cohort instead of reading every candidate and discarding most of them.

    **A unit, if given, is matched, never ignored.** Comparing 5 mg against a
    row holding 5 g would be a wrong answer that looks like a right one.
    """
    col = getattr(Live, "value_quantity", None)
    if col is None:
        raise _SearchParamError(
            "value-quantity is not searchable on this resource type")

    body, _, unit_part = arg.partition("|")
    body = body.strip()
    prefix = body[:2].lower()
    if prefix in _QTY_PREFIXES:
        number = body[2:]
    else:
        prefix, number = "eq", body

    try:
        value = Decimal(number.strip())
    except (InvalidOperation, AttributeError):
        raise _SearchParamError(
            f"value-quantity: {number!r} is not a number") from None

    if unit_part:
        # "system|code" or "|code" or "code"
        pieces = unit_part.split("|")
        code = (pieces[-1] or "").strip()
        if code:
            ucol = getattr(Live, "value_unit", None)
            if ucol is None:
                raise _SearchParamError(
                    "value-quantity: a unit was given but this resource type "
                    "stores none")
            q = q.filter(ucol == code)

    ops = {
        "eq": col == value, "ne": col != value,
        "gt": col > value, "ge": col >= value,
        "lt": col < value, "le": col <= value,
    }
    # NULL never satisfies a numeric predicate in SQL, which is the correct
    # reading: a row with no numeric value is not a row below the threshold.
    return q.filter(ops[prefix])


def _has_tag(tags: list, tag_arg: str) -> bool:
    """``tag_arg`` is ``"system|code"`` or just ``"code"``."""
    parts = tag_arg.split("|", 1)
    sys, code = (parts[0], parts[1]) if len(parts) == 2 else (None, parts[0])
    for t in tags:
        if code and t.get("code") != code:
            continue
        if sys and t.get("system") != sys:
            continue
        return True
    return False


def _bundle_searchset(rows, resource_type: str, *, with_includes: bool = True) -> Any:
    """Build a FHIR searchset Bundle from a list of live ORM rows.

    Honours ``_include`` / ``_revinclude`` (§1.3.g) when requested.
    """
    entries = [{"resource": _out(r, resource_type),
                "fullUrl": f"{resource_type}/{r.guid}",
                "search": {"mode": "match"}}
               for r in rows]

    if with_includes:
        included_pats: dict[str, dict] = {}
        included_obs: dict[str, dict] = {}

        for inc in request.args.getlist("_include"):
            # _include=Observation:patient style — one supported variant
            target = _parse_include(inc, resource_type)
            if target == "patient" and hasattr(rows[0] if rows else None, "patient_guid"):
                Patient = live_model("Patient")
                pat_guids = list({r.patient_guid for r in rows if r.patient_guid})
                if pat_guids:
                    pats = (db.session.query(Patient)
                            .filter(Patient.guid.in_(pat_guids))
                            .all())
                    for p in pats:
                        included_pats[p.guid] = p.raw_json

        for inc in request.args.getlist("_revinclude"):
            # _revinclude=Observation:patient — when searching Patient
            target = _parse_revinclude(inc)
            if resource_type == "Patient" and target == "Observation":
                Obs = live_model("Observation")
                pat_guids = [r.guid for r in rows]
                if pat_guids:
                    obs = (_without_notes(db.session.query(Obs), Obs)
                           .filter(Obs.patient_guid.in_(pat_guids))
                           .limit(500)
                           .all())
                    for o in obs:
                        included_obs[o.guid] = o.raw_json

        for guid, body in included_pats.items():
            entries.append({"resource": body, "fullUrl": f"Patient/{guid}",
                            "search": {"mode": "include"}})
        for guid, body in included_obs.items():
            entries.append({"resource": body, "fullUrl": f"Observation/{guid}",
                            "search": {"mode": "include"}})

    bundle = {
        "resourceType": "Bundle",
        "type": "searchset",
        "timestamp": _now_iso(),
        "total": len([e for e in entries if e.get("search", {}).get("mode") == "match"]),
        "entry": entries,
    }
    return jsonify(bundle), 200


def _parse_include(inc: str, current_type: str) -> str | None:
    """``_include=Observation:patient`` → ``"patient"`` if current_type matches."""
    if ":" not in inc:
        return None
    src, ref = inc.split(":", 1)
    if src != current_type:
        return None
    return ref


def _parse_revinclude(rev: str) -> str | None:
    """``_revinclude=Observation:patient`` → ``"Observation"``."""
    if ":" not in rev:
        return None
    return rev.split(":", 1)[0]


# ---------------------------------------------------------------------------
# GET /Patient/<guid>/$everything   — patient compartment (§1.3.e)
# ---------------------------------------------------------------------------

@bp.get("/Patient/<guid>/$everything")
@bp.get("/Patient/<guid>/%24everything")
def patient_everything(guid: str):
    Patient = live_model("Patient")
    pat_q = _org_filter(db.session.query(Patient).filter(Patient.guid == guid), Patient)
    patient = pat_q.one_or_none()
    if patient is None:
        return jsonify(_operation_outcome("error", "not-found", "Patient not found")), 404
    check_patient_allowed(guid)  # #422 — gates the whole compartment
    record_read_audit(resource_type="Patient/$everything",  # X1 #443
                      patient_guid=guid)

    since = request.args.get("_since")
    types_filter = set((request.args.get("_type") or "").split(",")) - {""}
    count_cap = min(int(request.args.get("_count", 1000)), 5000)

    entries = [{
        "fullUrl": f"Patient/{guid}",
        "resource": patient.raw_json,
        "search": {"mode": "match"},
    }]

    other_types = [t for t in _RESOURCE_TYPES if t != "Patient"]
    for rt in other_types:
        if types_filter and rt not in types_filter:
            continue
        Live = live_model(rt)
        q = _org_filter(db.session.query(Live).filter(Live.patient_guid == guid), Live)
        if since:
            try:
                dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
                q = q.filter(Live.updated_at >= dt)
            except ValueError:
                pass
        for r in q.limit(count_cap).all():
            entries.append({
                "fullUrl": f"{rt}/{r.guid}",
                "resource": r.raw_json,
                "search": {"mode": "match"},
            })

    bundle = {
        "resourceType": "Bundle",
        "type": "searchset",
        "timestamp": _now_iso(),
        "total": len(entries),
        "entry": entries,
    }
    return jsonify(bundle), 200


# ---------------------------------------------------------------------------
# $stats / $agp moved to dashboard.pdhc app/analyse/aggregations.py
# (phase 3 of the CDR1/Analyse split, ticket #289). cdr1 is now pure
# storage; aggregation runs in the analyse layer over raw Observations
# fetched via GET /api/v1/fhir/Observation.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# GET /events  — change_feed long-poll (§1.5)
# ---------------------------------------------------------------------------

@bp.get("/events")
def events():
    """Return change_feed events newer than the given ``since`` seq.

    Designed for short-poll usage (no SSE / websockets here): client passes
    ``?since=<seq>`` and gets the next batch up to ``_count`` rows. A
    ``next_since`` field tells the client what to pass next time.
    """
    since = int(request.args.get("since", 0))
    count = min(int(request.args.get("_count", 100)), 1000)
    type_filter = request.args.get("resource_type")

    q = _without_notes(db.session.query(ChangeFeed), ChangeFeed).filter(
        ChangeFeed.seq > since)
    if type_filter:
        q = q.filter(ChangeFeed.resource_type == type_filter)

    blob = getattr(g, "access_blob", None) or {}
    hdr_admin, hdr_orgs = _service_scope_headers()   # DEBT-26: services only
    if not blob.get("is_su_admin") and not hdr_admin:
        org_ids = scope_org_guids(blob) or hdr_orgs  # M0 #416: Zone-1 scope
        if org_ids:
            q = q.filter(ChangeFeed.org_guid.in_(org_ids))
        else:
            q = q.filter(False)
    q = q.order_by(ChangeFeed.seq.asc()).limit(count)
    rows = q.all()

    next_since = rows[-1].seq if rows else since
    return jsonify({
        "events": [{
            "seq": r.seq,
            "event_type": r.event_type,
            "resource_type": r.resource_type,
            "resource_guid": r.resource_guid,
            "patient_guid": r.patient_guid,
            "org_guid": r.org_guid,
            "version_id": r.version_id,
            "sync_group_id": r.sync_group_id,
            "code_canonical": r.code_canonical,
            "source_request_id": r.source_request_id,
            "occurred_at": r.occurred_at.isoformat() if r.occurred_at else None,
            # #1056: what the ingest feed rows say about an observation
            # (status, the patient's unit, the orderer...), null when absent.
            **_feed_observation_fields(r),
        } for r in rows],
        "next_since": next_since,
        "count": len(rows),
    }), 200


def _feed_observation_fields(row) -> dict:
    from app.services.ingest_pipeline import FEED_OBSERVATION_KEYS
    summary = row.payload_summary if isinstance(row.payload_summary, dict) else {}
    return {k: summary.get(k) for k in FEED_OBSERVATION_KEYS}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# #984: a diagnosis AS IT STOOD on a date (replaces icd11.pdhc's state_at)
#   GET /Condition/<guid>/$at?date=<ISO>        one Condition
#   GET /Condition/$at?patient=<guid>&date=<ISO> every Condition of a patient
# Replayed from the version history in CLINICAL time; see
# app/services/condition_asof.py for the exact rule.
# ---------------------------------------------------------------------------

def _asof_date():
    from app.services.condition_asof import parse_instant
    raw = request.args.get("date")
    if not raw:
        raise ValueError("date is required (ISO date or date-time with zone)")
    return parse_instant(raw)


def _condition_versions(filter_col, value) -> dict[str, list[tuple[int, dict]]]:
    Live, Hist = live_model("Condition"), history_model("Condition")
    out: dict[str, list[tuple[int, dict]]] = {}
    for M in (Live, Hist):
        q = _org_filter(db.session.query(M).filter(getattr(M, filter_col) == value), M)
        for row in q.all():
            out.setdefault(row.guid, []).append((row.version_id, row.raw_json))
    return out


@bp.get("/Condition/<guid>/$at")
@bp.get("/Condition/<guid>/%24at")
def condition_at(guid: str):
    from app.services.condition_asof import state_at
    try:
        as_of = _asof_date()
    except ValueError as exc:
        return jsonify(_operation_outcome("error", "invalid", str(exc))), 400
    versions = _condition_versions("guid", guid).get(guid)
    if not versions:
        return jsonify(_operation_outcome("error", "not-found", "resource not found")), 404
    patient = (versions[0][1].get("subject") or {}).get("reference", "").rsplit("/", 1)[-1] or None
    check_patient_allowed(patient)
    record_read_audit(resource_type="Condition", patient_guid=patient, n_rows=len(versions),
                      detail={"as_of": as_of.isoformat()})
    st = state_at(versions, as_of)
    if st is None:
        return jsonify(_operation_outcome(
            "information", "not-found", "the diagnosis was not yet asserted at that date")), 404
    vid, res, src = st
    resp = jsonify(res)
    resp.headers["X-CDR-Version"] = str(vid)
    resp.headers["X-CDR-Valid-From-Source"] = src
    return resp, 200


@bp.get("/Condition/$at")
@bp.get("/Condition/%24at")
def conditions_at():
    from app.services.condition_asof import state_at
    try:
        as_of = _asof_date()
        patients = _requested_patients()
    except (ValueError, _SearchParamError) as exc:
        return jsonify(_operation_outcome("error", "invalid", str(exc))), 400
    if len(patients) != 1:
        return jsonify(_operation_outcome("error", "invalid", "exactly one patient is required")), 400
    patient = patients[0]
    check_patient_allowed(patient)
    by_guid = _condition_versions("patient_guid", patient)
    record_read_audit(resource_type="Condition", patient_guid=patient,
                      n_rows=sum(len(v) for v in by_guid.values()),
                      detail={"as_of": as_of.isoformat()})
    entries = []
    for guid in sorted(by_guid):
        st = state_at(by_guid[guid], as_of)
        if st is None:
            continue
        vid, res, src = st
        entries.append({"fullUrl": f"Condition/{guid}/_history/{vid}", "resource": res,
                        "search": {"mode": "match", "extension": [{
                            "url": "https://cdr.pdhc.se/fhir/StructureDefinition/valid-from-source",
                            "valueCode": src}]}})
    return jsonify({"resourceType": "Bundle", "type": "searchset", "timestamp": _now_iso(),
                    "total": len(entries), "entry": entries}), 200
