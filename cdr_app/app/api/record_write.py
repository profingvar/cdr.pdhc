"""#1054: the journal's WRITE door -- Encounter and ClinicalImpression, and
since 2026-12-02 the alert information (AllergyIntolerance, Flag) and the rest
of the patient summary (MedicationStatement, Immunization, Procedure,
DeviceUsage), which eps.pdhc's "Ändra" page writes. Since 2026-12-30 also the
Clinical Note (T-0013), the ONE Observation written here:

    POST /api/v1/record/fhir/Observation    dashboard.pdhc only, create only

It must be coded with the note's plan concept and hold nothing but the note
(clinical_note.journal_error); any other Observation is 422. PUT is 403:
correcting a note is not in scope. Its codes are fixed, so this path asks
neither xlate nor plan. Refusals and audit rows never hold its text or header.

The author of a summary entry is the body's own author field
(Flag.author, AllergyIntolerance.participant, MedicationStatement.
informationSource, Immunization.performer / informationSource,
Procedure.recorder, DeviceUsage.informationSource); it is stored as sent.
The acting professional is X-Operator-User-Guid, kept in ingest_raw and in
the audit row of every version.

    POST /api/v1/record/fhir/<Encounter|ClinicalImpression>          create
    PUT  /api/v1/record/fhir/<Encounter|ClinicalImpression>/<guid>   new version

The journal creates the vårdkontakt (Encounter), the note and the medical
decision (ClinicalImpression) here. It was record.pdhc's (#1054); since
#1064 (cutover 2026-11-29, step 6 2026-11-30) the journal is dashboard.pdhc's
and dashboard is the ONLY writer. The path keeps its name (B2). record.pdhc
still READS through /api/v1/fhir/* for its lab-report export, where its entry
in KNOWN_FHIR_SERVICES is read-only (#760 narrowing) and confined to that
prefix; it no longer writes anything anywhere.

WHY A DOOR OF ITS OWN and not a write entry in KNOWN_FHIR_SERVICES: that dict
gates POST/PUT/Bundle for EVERY type, and the blob it mints is SU-equivalent
and organisation-blind. A per-type allowlist bolted onto it would have to be
re-checked inside the Bundle dispatcher, the upsert-by-body-id path and the
dedup path, each a way to land on a row of another type or another writer.
Here the whole surface is two verbs on the types listed below, nothing else is routable
(no DELETE, no Bundle), and every request must say WHO it acts for.

Per request, all required:
  X-Source-Service + X-Service-Key, looked up PER WRITER in WRITERS (#1064):
      dashboard.pdhc -> DASHBOARD_JOURNAL_WRITE_KEY (the journal's home)
      record.pdhc left the map in #1064 step 6: its key is a READ key now.
      An unset key admits that writer nobody (D1: set on cdr1 only). Any
      other name, or a key presented under the wrong name, is refused.
  X-Operator-User-Guid  the professional the journal authenticated (a GUID)
  X-Patient-Org-Guid    the patient's care unit (Rule 24 scopes on it)
Optional: X-Operator-User-Role, X-Org-Guid (performer org), X-Request-Id.

Rules:
  * POST always CREATES. A body id that already exists is 409; the dedup
    path is never used, so a POST can never land on another writer's row
    (an icd11 Encounter with the same start, say).
  * PUT makes version n+1 of a row a JOURNAL writer wrote (any of
    JOURNAL_SOURCES, #1064: dashboard must be able to correct and cancel the
    posts record wrote before the move, so record.pdhc stays in that set
    although it no longer writes), for the same patient, and requires If-Match (428 without it, 412 when stale). The
    old version moves to *_history, which is append-only (history_guard).
  * Each accepted write keeps the request as it arrived in ingest_raw (so
    it is in the patient's access log, #1045) and an audit_log row
    `record.write` naming the acting professional. Refusals after a valid
    key are audited as `record.write.refused`.
"""
from __future__ import annotations

import hmac
import logging
import uuid

from flask import Blueprint, current_app, g, jsonify, request

from app import db
from app.models import AuditLog, IngestRaw
from app.models.resources import live_model
from app.services import clinical_note
from app.services.ingest_pipeline import safe_headers

log = logging.getLogger(__name__)

bp = Blueprint("record_write", __name__)

#: #1064: who may write through this door, and the config key holding each
#: writer's OWN key. A writer is admitted only with its own key under its own
#: name; the stored source is the real caller, so the history says who wrote
#: which version.
#: #1064 step 6: record.pdhc is no longer a writer (the journal moved to
#: dashboard.pdhc); RECORD_PDHC_SERVICE_KEY stays in config as record's READ
#: key (KNOWN_FHIR_SERVICES, its lab-report export) and opens nothing here.
WRITERS = {"dashboard.pdhc": "DASHBOARD_JOURNAL_WRITE_KEY",
           # Operator 2026-12-02: eps's edit page for the patient summary.
           # Its OWN key, and only the summary's types (WRITER_TYPES).
           "eps.pdhc": "EPS_RECORD_WRITE_KEY"}
#: Operator 2026-12-02: the patient summary's sections, entered on eps's
#: "Ändra" page and stored only here: Varningar (Flag), Allergier
#: (AllergyIntolerance), Läkemedel (MedicationStatement), Vaccinationer
#: (Immunization), Åtgärder (Procedure), Implantat och hjälpmedel
#: (DeviceUsage, the R5 name).
SUMMARY_TYPES = frozenset({"AllergyIntolerance", "Flag", "MedicationStatement",
                           "Immunization", "Procedure", "DeviceUsage"})
#: What each writer may write. EVERY writer is listed: a writer missing here
#: is refused everything (no default), so widening RECORD_WRITE_TYPES can
#: never silently widen a writer. eps never writes an Encounter or a medical
#: decision; dashboard keeps exactly the set it had before the summary types
#: were added (journal posts + alert information), plus since T-0013
#: Observation, which CREATE_ONLY_TYPES and clinical_note.journal_error narrow
#: to creating a Clinical Note.
WRITER_TYPES = {
    "dashboard.pdhc": frozenset({"Encounter", "ClinicalImpression",
                                 "AllergyIntolerance", "Flag", "Observation"}),
    "eps.pdhc": SUMMARY_TYPES,
}
#: Whose rows may be VERSIONED here. Kept separate from WRITERS on purpose:
#: record.pdhc stopped writing in #1064 step 6, but the posts it wrote before
#: the move must still be correctable, so it stays in this set.
JOURNAL_SOURCES = frozenset({"record.pdhc", "dashboard.pdhc", "eps.pdhc"})
#: The ONLY types the journal may write (plan s4.1).
RECORD_WRITE_TYPES = frozenset({"Encounter", "ClinicalImpression",
                                # Operator 2026-12-02: alert information is
                                # changed in ONE place, every change logged.
                                # The journal (dashboard) writes it here; eps
                                # and the cards derive from it.
                                "AllergyIntolerance", "Flag",
                                # Operator 2026-12-02: the rest of the
                                # patient summary (eps's "Ändra" page).
                                "MedicationStatement", "Immunization",
                                "Procedure", "DeviceUsage",
                                # T-0013: a Clinical Note, nothing else.
                                "Observation"})
#: Types with no PUT here (T-0013: correcting a note is not in scope).
CREATE_ONLY_TYPES = frozenset({"Observation"})


def _outcome(code: str, text: str) -> dict:
    return {"resourceType": "OperationOutcome",
            "issue": [{"severity": "error", "code": code,
                       "details": {"text": text}}]}


def _guid(value) -> str | None:
    try:
        return str(uuid.UUID(str(value).strip()))
    except (ValueError, TypeError, AttributeError):
        return None


def authenticate() -> tuple[bool, tuple | None]:
    """(True, None) for a WRITERS entry with its own key, else (False, response).

    On success the caller's name is in ``g.record_writer``.
    """
    source = (request.headers.get("X-Source-Service") or "").strip()
    key = (request.headers.get("X-Service-Key") or "").strip()
    if not source or not key:
        return False, (jsonify(_outcome("login", "missing X-Source-Service or "
                                        "X-Service-Key")), 401)
    config_key = WRITERS.get(source)
    if config_key is None:
        return False, (jsonify(_outcome(
            "forbidden", f"only {', '.join(sorted(WRITERS))} write through "
            "/api/v1/record")), 403)
    expected = current_app.config.get(config_key, "") or ""
    if not expected:
        log.warning("record write refused: %s is unset on this CDR, so the "
                    "door admits %s nobody (#1054/#1064, D1: cdr1 only)",
                    config_key, source)
        return False, (jsonify(_outcome("forbidden", "invalid service key")), 403)
    if not hmac.compare_digest(key.encode(), expected.encode()):
        return False, (jsonify(_outcome("forbidden", "invalid service key")), 403)
    g.record_writer = source
    return True, None


def _writer() -> str:
    """The authenticated writer of this request (set by authenticate())."""
    return g.get("record_writer") or "unknown"


def _audit(event: str, *, user, patient, snapshot: dict) -> None:
    db.session.add(AuditLog(
        event_type=event, actor_guid=user, data_subject_guid=patient,
        source_service=_writer(),
        correlation_id=request.headers.get("X-Correlation-Id"),
        ip_address=request.remote_addr, payload_snapshot=snapshot))


def _refuse(status: int, code: str, text: str, *, user=None, patient=None,
            resource_type=None, guid=None):
    """Audit a refusal made AFTER the key was accepted, then answer."""
    try:
        _audit("record.write.refused", user=user, patient=patient,
               snapshot={"resource_type": resource_type, "guid": guid,
                         "status": status, "reason": text[:300],
                         "method": request.method})
        db.session.commit()
    except Exception:  # noqa: BLE001 -- the refusal stands either way
        db.session.rollback()
        log.warning("record.write.refused audit failed", exc_info=True)
    return jsonify(_outcome(code, text)), status


def _patient_of(fhir: dict) -> str | None:
    """The patient the body is about, from `subject` or -- R5 Immunization,
    DeviceUsage and AllergyIntolerance name it so -- `patient`.

    Both present must agree; a body naming two patients is refused (None),
    since the row would otherwise be scoped to one and say the other.
    """
    found = []
    for field in ("subject", "patient"):
        el = fhir.get(field)
        if el is None:
            continue
        ref = ((el.get("reference") if isinstance(el, dict) else "") or "").strip()
        if not ref.startswith("Patient/"):
            return None
        found.append(_guid(ref.split("/", 1)[1]))
    if not found or None in found or len(set(found)) != 1:
        return None
    return found[0]


@bp.post("/fhir/<resource_type>")
def create(resource_type: str):
    return _write(resource_type, None)


@bp.put("/fhir/<resource_type>/<guid>")
def update(resource_type: str, guid: str):
    return _write(resource_type, guid)


def _write(resource_type: str, guid: str | None):
    ok, resp = authenticate()
    if not ok:
        return resp
    user = _guid(request.headers.get("X-Operator-User-Guid"))
    porg = _guid(request.headers.get("X-Patient-Org-Guid"))
    fhir = request.get_json(silent=True)
    patient = _patient_of(fhir) if isinstance(fhir, dict) else None
    kw = dict(user=user, patient=patient, resource_type=resource_type, guid=guid)

    allowed = WRITER_TYPES.get(_writer(), frozenset()) & RECORD_WRITE_TYPES
    if resource_type not in allowed:
        return _refuse(403, "forbidden",
                       f"{_writer()} may write only "
                       f"{', '.join(sorted(allowed))}", **kw)
    if guid is not None and resource_type in CREATE_ONLY_TYPES:
        return _refuse(403, "forbidden",
                       f"{resource_type} is created here, never changed", **kw)
    if not user:
        return _refuse(422, "required", "X-Operator-User-Guid (the acting "
                       "professional, a GUID) is required on every write", **kw)
    if not porg:
        return _refuse(422, "required", "X-Patient-Org-Guid (the patient's "
                       "care unit, a GUID) is required on every write", **kw)
    if not isinstance(fhir, dict):
        return _refuse(400, "structure", "the body must be a FHIR resource", **kw)
    if fhir.get("resourceType") != resource_type:
        return _refuse(400, "structure", "resourceType does not match the URL", **kw)
    if not patient:
        return _refuse(422, "required", "subject (or patient) must reference "
                       "one Patient/<guid>", **kw)
    if resource_type == "Observation":
        # Before anything is stored. The reason never repeats the note.
        note_error = clinical_note.journal_error(fhir)
        if note_error:
            return _refuse(422, "invalid", note_error, **kw)

    Live = live_model(resource_type)
    if guid is None:                                     # POST: create only
        new_id = fhir.get("id")
        if new_id is not None:
            new_id = _guid(new_id)
            if not new_id:
                return _refuse(400, "value", "id must be a GUID", **kw)
            if db.session.get(Live, new_id) is not None:
                return _refuse(409, "conflict", f"{resource_type}/{new_id} exists"
                               + ("" if resource_type in CREATE_ONLY_TYPES else
                                  "; PUT a new version with If-Match"), **kw)
        else:
            new_id = str(uuid.uuid4())
        target = new_id
        if_match = None
    else:                                                # PUT: version n+1
        target = _guid(guid)
        if not target:
            return _refuse(400, "value", "the id in the URL is not a GUID", **kw)
        row = db.session.get(Live, target)
        if row is None:
            return _refuse(404, "not-found", f"{resource_type}/{target} does not "
                           "exist; POST creates", **kw)
        if row.source not in JOURNAL_SOURCES:
            return _refuse(409, "conflict", f"{resource_type}/{target} was not "
                           "written by a journal writer "
                           f"({', '.join(sorted(JOURNAL_SOURCES))}) and is not "
                           "versioned here", **kw)
        if row.patient_guid != patient:
            return _refuse(409, "conflict", "a new version cannot move the "
                           "resource to another patient", **kw)
        if_match = (request.headers.get("If-Match") or "").strip()
        if not if_match:
            return _refuse(428, "required", "If-Match with the current version's "
                           "ETag is required", **kw)
    kw["guid"] = target
    fhir = dict(fhir)
    fhir["id"] = target

    from app.api.fhir_write import _write_one
    from app.services.resource_writer import WriteContext

    # The whole-system assertion gate (#857/#874) reads the caller from here;
    # no journal writer is named for any library, so a code it may not assert
    # is refused exactly as for any other service.
    source = _writer()
    g.access_blob = {"service_source": source, "user_type": "service",
                     "is_su_admin": False, "user_guid": None}
    operation = "create" if guid is None else "update"
    try:
        raw_payload = {"resource_type": resource_type, "operation": operation,
                       "fhir_resource": fhir, "on_behalf_of_user_guid": user,
                       "on_behalf_role": (request.headers.get("X-Operator-User-Role")
                                          or None),
                       "patient_org_guid": porg}
        raw = IngestRaw(source_service=source,
                        source_system_id=request.headers.get("X-Request-Id"),
                        patient_guid=patient, payload_json=raw_payload,
                        payload_hash=IngestRaw.compute_hash(raw_payload),
                        headers_json=safe_headers(request.headers),
                        source_type="record_fhir")
        db.session.add(raw)
        db.session.flush()
        ctx = WriteContext(
            org_guid=(request.headers.get("X-Org-Guid") or "").strip() or None,
            patient_org_guid=porg, source=source,
            source_request_id=request.headers.get("X-Request-Id"),
            if_match_etag=if_match, ingest_raw_guid=raw.guid,
            mapping_version=current_app.config.get("MAPPING_VERSION"))
        body, status, headers = _write_one(fhir, ctx, update_by_guid=target,
                                           via_record=True)
        if status >= 400:
            db.session.rollback()
            text = ((body.get("issue") or [{}])[0].get("details") or {}).get("text") \
                if isinstance(body, dict) else None
            _refuse(status, "invalid", text or "refused by the write path", **kw)
            return jsonify(body), status
        _audit("record.write", user=user, patient=patient, snapshot={
            "resource_type": resource_type, "guid": target,
            "version_id": int((body.get("meta") or {}).get("versionId") or 0),
            "operation": operation, "patient_org_guid": porg,
            "ingest_raw_guid": raw.guid,
            "on_behalf_role": raw_payload["on_behalf_role"]})
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    resp = jsonify(body)
    resp.status_code = status
    for k, v in headers.items():
        resp.headers[k] = v
    return resp
