"""The pseudonymised mirror's two doors (plans/cdr1_cdr2_pseudonymised_mirror.md).

One job, mirror.pdhc, copies a pseudonymised subset of the clinical repository
into an analysis repository. It compares two manifests on every run, so it
needs no cursor, and an approval, a withdrawal and a deletion are all just a
difference.

Only the patient is pseudonymised (operator 2026-12-26). Clinicians, clinics
and caregivers keep their identity; a patient or relative named as performer is
never sent.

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
from sqlalchemy import Text, and_, cast, or_, select

from app import db
from app.models import AuditLog, ClinicalContext
from app.models.resources import live_model
from app.services import clinical_note
from app.services.read_audit import record_read_audit
from app.services import pseudonymised_format as fmt
from app.services.synthetic import (
    SYNTHETIC_SOURCES, allowed_mirror_runs, allowed_run, run_ids)

bp = Blueprint("mirror", __name__)

SOURCE = "mirror.pdhc"
PAGE = 1000
BATCH = 200

#: Producers whose rows are real clinical process data. sim.pdhc is absent on
#: purpose: a simulated row must never reach the mirror by way of the clinical
#: repository. A new producer stays out until it is named here. The exception is
#: a run named in CDR_ALLOW_MIRROR_SIM_RUN_IDS (T-0039), see `_from_producer`.
#: NOTE_EXTRACT_SOURCE is the coded signals this CDR derives from a Clinical
#: Note (T-0023); the note itself is never copied, see `_eligible`.
SOURCE_PRODUCERS = ("gateway.pdhc", "cdr.pdhc/review",
                    clinical_note.NOTE_EXTRACT_SOURCE)
#: Diagnoses come from the register only: icd11 checks every code at entry.
CONDITION_PRODUCERS = ("icd11.pdhc",)

#: FHIR keys the job needs to rebuild an Observation. No text, note or subject.
FHIR_KEYS = ("status", "code", "category", "component", "valueQuantity",
             "valueCodeableConcept", "valueBoolean", "valueInteger",
             "performer", "extension")
#: The only extensions that are sent: who ordered the measurement.
ORDERED_BY = frozenset({"urn:pdhc:fhir:extension:requester",
                        "urn:pdhc:fhir:extension:requesting-organization"})
CARE_TYPES = frozenset({"Practitioner", "PractitionerRole", "Organization"})

#: The same for a Condition. When it was written down, its identifiers (one is
#: the real guid) and its extensions are never sent.
CONDITION_FHIR_KEYS = ("code", "clinicalStatus", "verificationStatus",
                       "onsetDateTime", "abatementDateTime",
                       "recorder", "asserter", "participant")

PATIENT_KEYS = frozenset({"guid", "version_id", "mapping_version", "gender",
                          "birth_year"})
#: Common Pseudonymised CDR Format v1.0 (docs/pseudonymised_cdr_format.md):
#: birth_month, consent_flags, federation_token. Optional on the wire, so a
#: mirror.pdhc that sends only PATIENT_KEYS keeps working; anything else is
#: still refused.
PATIENT_V1_FIELDS = fmt.PATIENT_V1_KEYS
OBSERVATION_KEYS = frozenset({
    "guid", "version_id", "mapping_version", "patient_guid", "org_guid",
    "patient_org_guid", "code_canonical", "effective_at", "fhir"})
CONDITION_KEYS = frozenset({
    "guid", "version_id", "mapping_version", "patient_guid",
    "patient_org_guid", "code_canonical", "fhir"})
#: What a mirrored Observation body may hold. Anything else is refused.
TARGET_FHIR_KEYS = frozenset(FHIR_KEYS)


def _is_care(actor) -> bool:
    """A clinician or an organisation, and not a patient or a relative."""
    if not isinstance(actor, dict):
        return False
    ref = actor.get("reference") or ""
    kind = actor.get("type") or str(ref).split("/")[0]
    return kind in CARE_TYPES and not re.search(
        r"(^|/)(patient|relatedperson)s?/", str(ref), re.I)


def _care_only(raw: dict | None, keys: tuple) -> dict:
    """The agreed keys of a FHIR body, without any person who is not care staff."""
    out = {k: raw[k] for k in keys if (raw or {}).get(k) is not None}
    for k in ("recorder", "asserter"):
        if k in out and not _is_care(out[k]):
            del out[k]
    for k, inner in (("performer", None), ("participant", "actor"),
                     ("extension", "valueReference")):
        if k in out:
            items = out[k] if isinstance(out[k], list) else []
            out[k] = [i for i in items if isinstance(i, dict)
                      and _is_care(i.get(inner) if inner else i)
                      and (k != "extension" or i.get("url") in ORDERED_BY)]
    return {k: v for k, v in out.items() if v != []}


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
_MIRRORED = re.compile(r"/api/v1/(fhir|canonical)/(Observation|Patient|Condition)(/|$)", re.I)
#: The diagnosis register (icd11) and the patient summary fed from it (eps) use
#: real guids. Where the register still lives on the mirrored CDR they keep
#: their access to Condition; once it has moved, their keys are removed there
#: and this admits nobody.
REGISTER_SERVICES = frozenset({"icd11.pdhc", "eps.pdhc"})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def guard_mirrored_rows():
    """before_request, on a TARGET only.

    A mirrored patient cannot be recognised by eps, so its consent filter lets
    them through for everything but research. The decision about what they may be
    used for is therefore made here: a service must state one of the agreed
    purposes. And nobody but the mirror writes patients, measurements or
    diagnoses here: a simulated patient among the mirrored ones could not be
    told apart. The exception is REGISTER_SERVICES.

    A person who logs in reads no rows here unless they are a system
    administrator. Clinics keep their real ids in the mirror, so the ordinary
    clinic scope would show staff their own patients with exact dates, and the
    pseudonyms would hide nothing. Results are read through analyse.pdhc.
    """
    if not current_app.config.get("MIRROR_TARGET_KEY"):
        return None
    path, method = request.path, request.method
    mirrored = _MIRRORED.match(path)
    if (mirrored and mirrored.group(2).lower() == "condition"
            and getattr(g, "source_service", None) in REGISTER_SERVICES):
        return None
    # DEBT-26: EVERY write to a FHIR resource type is refused here, not only
    # Patient/Observation/Condition/Bundle: an AllergyIntolerance or Flag
    # written straight to the target would sit beside pseudonymised patients
    # with nothing to say it was not mirrored. The register's Condition writes
    # (REGISTER_SERVICES) were let through above.
    if method in _WRITE_METHODS and (
            path.startswith("/api/v1/ingest") or mirrored
            or path.startswith("/api/v1/fhir/")
            or path.startswith("/api/v1/canonical/")):
        return jsonify(error="mirror_only", message=(
            "this CDR takes patients, measurements and diagnoses from "
            "the mirror only")), 403
    if (mirrored and not getattr(g, "source_service", None)
            and not (getattr(g, "access_blob", None) or {}).get("is_su_admin")):
        record_read_audit(resource_type=mirrored.group(2).capitalize(),
                          response_status=403, outcome="denied",
                          detail={"refusal_code": "MIRROR_NO_DIRECT_READ"})
        return jsonify(error="no_direct_read", message=(
            "this CDR holds pseudonymised patients: use analyse.pdhc")), 403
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

def _from_producer(Row, producers: tuple, runs: frozenset):
    """The row's producer is listed, or it may be from an allowed simulated run.

    For a simulated row this only narrows the search (any tag holding the run id
    as a whole value matches, in any key order); `_blocked` decides.
    """
    listed = Row.source.in_(producers)
    if not runs:
        return listed
    of_run = [Row.ingest_raw_guid.in_(
        select(ClinicalContext.ingest_raw_guid)
        .where(ClinicalContext.sim_run_id.in_(sorted(runs))))]
    of_run += [cast(Row.meta_tag, Text).contains(f'"{r}"', autoescape=True)
               for r in sorted(runs)]
    return or_(listed, and_(Row.source.in_(sorted(SYNTHETIC_SOURCES)), or_(*of_run)))


def _blocked(rows, runs: frozenset) -> set[str]:
    """The guids among ``rows`` that are simulated and not from an allowed run.

    A signal derived from a simulated note is asked too: it carries this CDR's
    own source, and must stop at once when its run is taken off the list, not
    first when `flask extract-notes` has withdrawn it.
    """
    stated = {r.guid: run_ids(r.meta_tag) for r in rows}
    simulated = [r for r in rows if r.source in SYNTHETIC_SOURCES
                 or (r.source == clinical_note.NOTE_EXTRACT_SOURCE and stated[r.guid])]
    raws = {r.ingest_raw_guid for r in simulated if r.ingest_raw_guid}
    context: dict[str, set] = {}
    if raws:
        for raw, run in (db.session.query(ClinicalContext.ingest_raw_guid,
                                          ClinicalContext.sim_run_id)
                         .filter(ClinicalContext.ingest_raw_guid.in_(raws))):
            context.setdefault(raw, set()).add(run)
    return {r.guid for r in simulated if not allowed_run(
        stated[r.guid] | (context.get(r.ingest_raw_guid, set()) - {None, ""}), runs)}


def _eligible(Obs, runs: frozenset):
    """Care's own data, in its current version.

    A patient-reported answer is never copied itself. When care approves it,
    review.py writes a NEW row (review_status NULL, data_origin NULL), and that
    row is what qualifies here, so an approved answer is copied exactly once.

    A Clinical Note is never copied (T-0022). mirror.pdhc drops it too, but one
    that is listed here is fetched again on every run, and its patient is
    created in the target with nothing to show. What is copied instead is
    the coded signals derived from it (T-0023, note_extractor.py); they are
    withdrawn, and so leave the target, when the note is.
    """
    return and_(
        _from_producer(Obs, SOURCE_PRODUCERS, runs),
        Obs.patient_guid.isnot(None),
        Obs.review_status.is_(None),
        or_(Obs.data_origin.is_(None), Obs.data_origin != "patient_generated"),
        or_(Obs.status.is_(None),
            Obs.status.notin_(("entered-in-error", "cancelled"))),
        ~clinical_note.sql_may_be_note(Obs))


def _eligible_condition(Con, runs: frozenset):
    """A diagnosis as it stands in the register, unless entered by mistake."""
    return and_(
        _from_producer(Con, CONDITION_PRODUCERS, runs),
        Con.patient_guid.isnot(None),
        Con.review_status.is_(None),
        or_(Con.data_origin.is_(None), Con.data_origin != "patient_generated"),
        or_(Con.verification_status.is_(None),
            Con.verification_status != "entered-in-error"))


_ELIGIBLE = {"Observation": _eligible, "Condition": _eligible_condition}


@bp.get("/source/manifest")
def source_manifest():
    _require("MIRROR_SOURCE_KEY")
    kind = request.args.get("kind", "Observation")
    if kind not in _ELIGIBLE:
        abort(400, description="kind must be Observation or Condition")
    Row, Pat = live_model(kind), live_model("Patient")
    after = request.args.get("after", "")
    runs = allowed_mirror_runs()
    rows = (db.session.query(Row.guid, Row.patient_guid, Row.version_id,
                             Pat.version_id.label("patient_version_id"),
                             Row.source, Row.meta_tag, Row.ingest_raw_guid)
            .outerjoin(Pat, Pat.guid == Row.patient_guid)
            .filter(_ELIGIBLE[kind](Row, runs), Row.guid > after)
            .order_by(Row.guid).limit(PAGE).all())
    blocked = _blocked(rows, runs)
    # `next` follows the rows read, so a page may be short and not the last.
    return jsonify(
        items=[{"guid": r.guid, "patient_guid": r.patient_guid,
                "version_id": r.version_id,
                "patient_version_id": r.patient_version_id}
               for r in rows if r.guid not in blocked],
        next=rows[-1].guid if len(rows) == PAGE else None)


@bp.post("/source/fetch")
def source_fetch():
    _require("MIRROR_SOURCE_KEY")
    Obs, Pat, Con = map(live_model, ("Observation", "Patient", "Condition"))
    runs = allowed_mirror_runs()

    def wanted(Row, eligible, name):
        rows = (db.session.query(Row)
                .filter(eligible(Row, runs), Row.guid.in_(_json_list(name))).all())
        blocked = _blocked(rows, runs)
        return [r for r in rows if r.guid not in blocked]
    conditions = wanted(Con, _eligible_condition, "conditions")
    observations = wanted(Obs, _eligible, "observations")
    # By guid, whoever wrote the patient: the job asks only for the patients of
    # the rows it was given above.
    patients = (db.session.query(Pat)
                .filter(Pat.guid.in_(_json_list("patients"))).all())
    out = {
        "observations": [{
            "guid": r.guid, "version_id": r.version_id,
            "patient_guid": r.patient_guid, "org_guid": r.org_guid,
            "patient_org_guid": r.patient_org_guid,
            "code_canonical": r.code_canonical,
            "effective_at": _iso(r.effective_at),
            "fhir": clinical_note.without_free_text(
                _care_only(r.raw_json, FHIR_KEYS)),
        } for r in observations],
        "conditions": [{
            "guid": r.guid, "version_id": r.version_id,
            "patient_guid": r.patient_guid,
            "patient_org_guid": r.patient_org_guid,
            "code_canonical": r.code_canonical,
            "fhir": _care_only(r.raw_json, CONDITION_FHIR_KEYS),
        } for r in conditions],
        "patients": [_source_patient_row(r) for r in patients],
    }
    _audit("mirror_source_fetch", observations=len(observations),
           conditions=len(conditions), patients=len(patients))
    db.session.commit()
    return jsonify(out)


# -- target ---------------------------------------------------------------


def _source_patient_row(r) -> dict:
    """Format one source patient for POST /api/v1/mirror/source/fetch (T-0002).

    Falls back to the leading 4-digit year in `raw_json.birthDate` when
    `birth_date` is NULL (e.g. partial FHIR birthDate "YYYY" or "YYYY-MM"),
    and never emits `birth_month` without `birth_year` (which target/upsert
    rejects with HTTP 422).
    """
    if r.birth_date is not None:
        birth_year = r.birth_date.year
    else:
        bd = (r.raw_json or {}).get("birthDate") if isinstance(r.raw_json, dict) else None
        birth_year = int(bd[:4]) if isinstance(bd, str) and len(bd) >= 4 and bd[:4].isdigit() else None
    return {
        "guid": r.guid,
        "version_id": r.version_id,
        "gender": r.gender,
        "birth_year": birth_year,
        "birth_month": r.birth_month if birth_year is not None else None,
        "federation_token": r.federation_token,
    }

@bp.get("/target/manifest")
def target_manifest():
    _require("MIRROR_TARGET_KEY")
    kind = request.args.get("kind")
    if kind not in ("Patient", *_ELIGIBLE):
        abort(400, description="kind must be Patient, Observation or Condition")
    M = live_model(kind)
    rows = (db.session.query(M.guid, M.version_id, M.mapping_version)
            .filter(M.source == SOURCE, M.guid > request.args.get("after", ""))
            .order_by(M.guid).limit(PAGE).all())
    return jsonify(
        items=[{"guid": g, "version_id": v, "mapping_version": m}
               for g, v, m in rows],
        next=rows[-1][0] if len(rows) == PAGE else None)


def _checked(item, allowed: frozenset, guids: tuple,
             optional: frozenset = frozenset()) -> dict:
    """The receiving end does not trust the sender to have dropped a field."""
    if not isinstance(item, dict) or not (
            allowed <= set(item) <= allowed | optional):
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


def _checked_patient(item) -> dict:
    """A mirrored patient: the five agreed fields, plus the v1.0 ones if sent."""
    item = _checked(item, PATIENT_KEYS, ("guid",), PATIENT_V1_FIELDS)
    year = item["birth_year"] or None     # the body below drops a falsy year
    try:
        return {**item,
                "birth_month": fmt.check_birth_month(item.get("birth_month"), year),
                "consent_flags": fmt.check_consent_flags(item.get("consent_flags")),
                "federation_token": fmt.check_federation_token(
                    item.get("federation_token"))}
    except fmt.FormatError as e:
        abort(422, description=str(e))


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
    patients = [_checked_patient(p) for p in _json_list("patients")]
    observations = [_checked(o, OBSERVATION_KEYS,
                             ("guid", "patient_guid", "org_guid",
                              "patient_org_guid"))
                    for o in _json_list("observations")]
    conditions = [_checked(c, CONDITION_KEYS,
                           ("guid", "patient_guid", "patient_org_guid"))
                  for c in _json_list("conditions")]
    for rows, agreed in ((observations, TARGET_FHIR_KEYS),
                         (conditions, frozenset(CONDITION_FHIR_KEYS))):
        for row in rows:
            if not isinstance(row["fhir"], dict) or set(row["fhir"]) - agreed:
                abort(422, description="a mirrored body holds a field that is "
                                       "not agreed")
            if _care_only(row["fhir"], tuple(row["fhir"])) != row["fhir"]:
                abort(422, description="a mirrored body names someone who is "
                                       "not care staff")
    for p in patients:
        body = {"resourceType": "Patient", "id": p["guid"]}
        if p["gender"]:
            body["gender"] = p["gender"]
        if p["birth_year"]:
            # "YYYY", or "YYYY-MM" with a birth_month: both are FHIR partial
            # dates, so a reader that takes only the year is unaffected.
            body["birthDate"] = fmt.birth_date_text(p["birth_year"],
                                                    p["birth_month"])
        extensions = fmt.fhir_extensions(p["consent_flags"],
                                         p["federation_token"])
        if extensions:
            body["extension"] = extensions
        # birth_date stays NULL: the column would need a day nobody may know.
        # The v1.0 fields are written every time, so one the mirror stops
        # sending becomes NULL (for consent: "no", fail-closed), never stale.
        _put(live_model("Patient"), p["guid"], {
            "raw_json": body, "gender": p["gender"], "source": SOURCE,
            "birth_month": p["birth_month"],
            "consent_flags": p["consent_flags"],
            "federation_token": p["federation_token"],
            "version_id": p["version_id"],
            "mapping_version": p["mapping_version"]})
    for o in observations:
        body = {"resourceType": "Observation", "id": o["guid"], **o["fhir"],
                "subject": {"reference": f"Patient/{o['patient_guid']}"}}
        if o["effective_at"]:
            body["effectiveDateTime"] = o["effective_at"]
        performers = body.pop("performer", [])
        if o["org_guid"] and not any(p.get("type") == "Organization"
                                     for p in performers):
            performers.append({
                "type": "Organization",
                "reference": f"Organization/{o['org_guid']}",
                "identifier": {"value": o["org_guid"]}})
        if performers:
            # The organisation first: analyse reads the first performer as it.
            body["performer"] = sorted(
                performers, key=lambda p: p.get("type") != "Organization")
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
    for c in conditions:
        body = {"resourceType": "Condition", "id": c["guid"], **c["fhir"],
                "subject": {"reference": f"Patient/{c['patient_guid']}"}}
        columns = _extract_per_type_columns(body, "Condition")
        _put(live_model("Condition"), c["guid"], {
            **columns,
            "raw_json": body, "source": SOURCE,
            "patient_guid": c["patient_guid"],
            "patient_org_guid": c["patient_org_guid"],
            "code_canonical": c["code_canonical"],
            "effective_at": columns["onset_at"],
            "version_id": c["version_id"],
            "mapping_version": c["mapping_version"]})
    done = {"patients": len(patients), "observations": len(observations),
            "conditions": len(conditions)}
    _audit("mirror_target_upsert", **done)
    db.session.commit()
    return jsonify(done)


@bp.post("/target/delete")
def target_delete():
    _require("MIRROR_TARGET_KEY")
    done = {}
    for name, kind in (("observations", "Observation"),
                       ("conditions", "Condition"), ("patients", "Patient")):
        M = live_model(kind)
        done[name] = (db.session.query(M)
                      .filter(M.source == SOURCE, M.guid.in_(_json_list(name)))
                      .delete(synchronize_session=False))
    _audit("mirror_target_delete", **done)
    db.session.commit()
    return jsonify(done)
