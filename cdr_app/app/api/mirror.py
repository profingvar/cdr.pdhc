"""The pseudonymised mirror's two doors (plans/cdr1_cdr2_pseudonymised_mirror.md).

One job, mirror.pdhc, copies a pseudonymised subset of the clinical repository
into an analysis repository. It compares two manifests on every run, so it
needs no cursor, and an approval, a withdrawal and a deletion are all just a
difference.

  SOURCE (clinical CDR, ``MIRROR_SOURCE_KEY``): what may be copied. Names,
  identifiers, the exact birth date and notes are never sent, not even to the
  job. The job drops the rest (display texts inside codings).
  TARGET (analysis CDR, ``MIRROR_TARGET_KEY``): takes the pseudonymised rows,
  and is the only place on this surface that deletes. It can only touch rows it
  wrote itself (``source = mirror.pdhc``).

The pseudonym key is held by the job and never by a CDR. No instance may be
both ends, and a clinical repository may never be a target: ``check_roles``
refuses to start in that case.
"""
from __future__ import annotations

import hmac
import re
import uuid
from datetime import datetime, timezone

from flask import Blueprint, abort, current_app, g, jsonify, request
from sqlalchemy import and_, or_

from app import db
from app.models import AuditLog
from app.models.resources import live_model
from app.services.read_audit import record_read_audit

bp = Blueprint("mirror", __name__)

SOURCE = "mirror.pdhc"
PAGE = 1000
BATCH = 200

#: Producers whose rows are real clinical process data. sim.pdhc is absent on
#: purpose: a simulated row must never reach the mirror by way of the clinical
#: repository. A new producer stays out until it is named here.
SOURCE_PRODUCERS = ("gateway.pdhc", "cdr.pdhc/review")

#: FHIR keys the job needs to rebuild an Observation. No text, note or subject.
FHIR_KEYS = ("status", "code", "category", "component", "valueQuantity",
             "valueCodeableConcept", "valueBoolean", "valueInteger")

PATIENT_KEYS = frozenset({"guid", "version_id", "mapping_version", "gender",
                          "birth_year"})
OBSERVATION_KEYS = frozenset({
    "guid", "version_id", "mapping_version", "patient_guid", "org_guid",
    "patient_org_guid", "code_canonical", "effective_at", "fhir"})
#: What a mirrored Observation body may hold. Anything else is refused.
TARGET_FHIR_KEYS = frozenset(FHIR_KEYS)


def check_roles(app) -> None:
    source = app.config.get("MIRROR_SOURCE_KEY")
    target = app.config.get("MIRROR_TARGET_KEY")
    if source and target:
        raise RuntimeError("MIRROR_SOURCE_KEY and MIRROR_TARGET_KEY are both "
                           "set: a CDR cannot be both ends of the mirror")
    if target and app.config.get("CDR_CLINICAL_READ"):
        raise RuntimeError("MIRROR_TARGET_KEY is set on a clinical repository "
                           "(CDR_CLINICAL_READ is on)")


def _require(config_key: str) -> None:
    expected = current_app.config.get(config_key) or ""
    given = request.headers.get("X-Service-Key") or ""
    named = request.headers.get("X-Source-Service") == SOURCE
    if not (expected and named
            and hmac.compare_digest(given.encode(), expected.encode())):
        abort(403, description="invalid service key")


def _audit(action: str, **counts) -> None:
    db.session.add(AuditLog(source_service=SOURCE, event_type=action,
                            payload_snapshot=counts))


def _json_list(name: str, limit: int = BATCH) -> list:
    body = request.get_json(silent=True)
    items = body.get(name, []) if isinstance(body, dict) else None
    if not isinstance(items, list) or len(items) > limit:
        abort(400, description=f"'{name}' must be a list of at most {limit}")
    return items


def _iso(value) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:                       # sqlite drops the zone
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


#: What a mirrored CDR may be read for (operator 2026-12-24).
MIRROR_PURPOSES = frozenset({"statistics", "quality_registry"})
_MIRRORED = re.compile(r"/api/v1/(fhir|canonical)/(Observation|Patient)(/|$)", re.I)


def guard_mirrored_rows():
    """before_request, on a TARGET only.

    A mirrored patient cannot be recognised by eps, so its consent filter lets
    them through for everything but research. The decision about what they may be
    used for is therefore made here: a service must state one of the agreed
    purposes. Conditions are not mirrored (icd11 and eps own them) and are not
    affected. And nobody but the mirror writes patients or measurements here:
    a simulated patient among the mirrored ones could not be told apart.
    """
    if not current_app.config.get("MIRROR_TARGET_KEY"):
        return None
    path, method = request.path, request.method
    if method in ("POST", "PUT") and (
            path.startswith("/api/v1/ingest") or _MIRRORED.match(path)
            or path == "/api/v1/fhir/Bundle"):
        return jsonify(error="mirror_only", message=(
            "this CDR takes patients and measurements from the mirror only")), 403
    mirrored = _MIRRORED.match(path)
    if (mirrored and getattr(g, "source_service", None)
            and (request.headers.get("X-Access-Purpose") or "").strip().lower()
            not in MIRROR_PURPOSES):
        record_read_audit(resource_type=mirrored.group(2).capitalize(),
                          response_status=403, outcome="denied",
                          detail={"refusal_code": "PURPOSE_REQUIRED"})
        return jsonify(error="purpose_required", message=(
            "this CDR holds pseudonymised patients: state X-Access-Purpose, "
            f"one of {', '.join(sorted(MIRROR_PURPOSES))}")), 403
    return None


# -- source ---------------------------------------------------------------

def _eligible(Obs):
    """Care's own data, in its current version.

    A patient-reported answer is never copied itself. When care approves it,
    review.py writes a NEW row (review_status NULL, data_origin NULL), and that
    row is what qualifies here, so an approved answer is copied exactly once.
    """
    return and_(
        Obs.source.in_(SOURCE_PRODUCERS),
        Obs.patient_guid.isnot(None),
        Obs.review_status.is_(None),
        or_(Obs.data_origin.is_(None), Obs.data_origin != "patient_generated"),
        or_(Obs.status.is_(None),
            Obs.status.notin_(("entered-in-error", "cancelled"))))


@bp.get("/source/manifest")
def source_manifest():
    _require("MIRROR_SOURCE_KEY")
    Obs, Pat = live_model("Observation"), live_model("Patient")
    after = request.args.get("after", "")
    rows = (db.session.query(Obs.guid, Obs.patient_guid, Obs.version_id,
                             Pat.version_id)
            .outerjoin(Pat, Pat.guid == Obs.patient_guid)
            .filter(_eligible(Obs), Obs.guid > after)
            .order_by(Obs.guid).limit(PAGE).all())
    return jsonify(
        items=[{"guid": g, "patient_guid": p, "version_id": v,
                "patient_version_id": pv} for g, p, v, pv in rows],
        next=rows[-1][0] if len(rows) == PAGE else None)


@bp.post("/source/fetch")
def source_fetch():
    _require("MIRROR_SOURCE_KEY")
    Obs, Pat = live_model("Observation"), live_model("Patient")
    observations = (db.session.query(Obs)
                    .filter(_eligible(Obs), Obs.guid.in_(_json_list("observations")))
                    .all())
    patients = (db.session.query(Pat)
                .filter(Pat.guid.in_(_json_list("patients"))).all())
    out = {
        "observations": [{
            "guid": r.guid, "version_id": r.version_id,
            "patient_guid": r.patient_guid, "org_guid": r.org_guid,
            "patient_org_guid": r.patient_org_guid,
            "code_canonical": r.code_canonical,
            "effective_at": _iso(r.effective_at),
            "fhir": {k: (r.raw_json or {}).get(k) for k in FHIR_KEYS
                     if (r.raw_json or {}).get(k) is not None},
        } for r in observations],
        "patients": [{
            "guid": r.guid, "version_id": r.version_id, "gender": r.gender,
            "birth_year": r.birth_date.year if r.birth_date else None,
        } for r in patients],
    }
    _audit("mirror_source_fetch", observations=len(observations),
           patients=len(patients))
    db.session.commit()
    return jsonify(out)


# -- target ---------------------------------------------------------------

@bp.get("/target/manifest")
def target_manifest():
    _require("MIRROR_TARGET_KEY")
    kind = request.args.get("kind")
    if kind not in ("Patient", "Observation"):
        abort(400, description="kind must be Patient or Observation")
    M = live_model(kind)
    rows = (db.session.query(M.guid, M.version_id, M.mapping_version)
            .filter(M.source == SOURCE, M.guid > request.args.get("after", ""))
            .order_by(M.guid).limit(PAGE).all())
    return jsonify(
        items=[{"guid": g, "version_id": v, "mapping_version": m}
               for g, v, m in rows],
        next=rows[-1][0] if len(rows) == PAGE else None)


def _checked(item, allowed: frozenset, guids: tuple) -> dict:
    """The receiving end does not trust the sender to have dropped a field."""
    if not isinstance(item, dict) or set(item) != allowed:
        abort(422, description="a mirrored row must hold exactly the agreed fields")
    for name in guids:
        value = item[name]
        if value is None and name in ("org_guid", "patient_org_guid"):
            continue
        try:
            uuid.UUID(str(value))
        except ValueError:
            abort(422, description=f"{name} must be a guid")
    return item


def _put(M, guid: str, values: dict) -> None:
    row = db.session.get(M, guid)
    if row is None:
        row = M(guid=guid)
        db.session.add(row)
    elif row.source != SOURCE:
        abort(409, description="that guid belongs to another producer")
    for name, value in values.items():
        setattr(row, name, value)


@bp.post("/target/upsert")
def target_upsert():
    _require("MIRROR_TARGET_KEY")
    from app.services.resource_writer import _extract_per_type_columns
    patients = [_checked(p, PATIENT_KEYS, ("guid",))
                for p in _json_list("patients")]
    observations = [_checked(o, OBSERVATION_KEYS,
                             ("guid", "patient_guid", "org_guid",
                              "patient_org_guid"))
                    for o in _json_list("observations")]
    for o in observations:
        if not isinstance(o["fhir"], dict) or set(o["fhir"]) - TARGET_FHIR_KEYS:
            abort(422, description="a mirrored Observation body holds a field "
                                   "that is not agreed")
    for p in patients:
        body = {"resourceType": "Patient", "id": p["guid"]}
        if p["gender"]:
            body["gender"] = p["gender"]
        if p["birth_year"]:
            body["birthDate"] = f"{int(p['birth_year']):04d}"
        # birth_date stays NULL: the column would need a day nobody may know.
        _put(live_model("Patient"), p["guid"], {
            "raw_json": body, "gender": p["gender"], "source": SOURCE,
            "version_id": p["version_id"],
            "mapping_version": p["mapping_version"]})
    for o in observations:
        body = {"resourceType": "Observation", "id": o["guid"], **o["fhir"],
                "subject": {"reference": f"Patient/{o['patient_guid']}"}}
        if o["effective_at"]:
            body["effectiveDateTime"] = o["effective_at"]
        if o["org_guid"]:
            body["performer"] = [{
                "type": "Organization",
                "reference": f"Organization/{o['org_guid']}",
                "identifier": {"value": o["org_guid"]}}]
        _put(live_model("Observation"), o["guid"], {
            **_extract_per_type_columns(body, "Observation"),
            "raw_json": body, "source": SOURCE,
            "patient_guid": o["patient_guid"], "org_guid": o["org_guid"],
            "patient_org_guid": o["patient_org_guid"],
            "code_canonical": o["code_canonical"],
            "effective_at": (datetime.fromisoformat(o["effective_at"])
                             if o["effective_at"] else None),
            "version_id": o["version_id"],
            "mapping_version": o["mapping_version"]})
    _audit("mirror_target_upsert", observations=len(observations),
           patients=len(patients))
    db.session.commit()
    return jsonify(patients=len(patients), observations=len(observations))


@bp.post("/target/delete")
def target_delete():
    _require("MIRROR_TARGET_KEY")
    done = {}
    for name, kind in (("observations", "Observation"), ("patients", "Patient")):
        M = live_model(kind)
        done[name] = (db.session.query(M)
                      .filter(M.source == SOURCE, M.guid.in_(_json_list(name)))
                      .delete(synchronize_session=False))
    _audit("mirror_target_delete", **done)
    db.session.commit()
    return jsonify(done)
