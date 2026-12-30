"""T-0013: dashboard.pdhc creates a Clinical Note through /api/v1/record.

The canonicaliser is the REAL one with XLATE_BASE_URL unset, as on cdr1, and
any HTTP call fails the test. Synthetic data only.
"""
from __future__ import annotations

import json
import logging
import uuid

import pytest
import requests

from app import db
from app.models import AuditLog, IngestRaw
from app.models.resources import ChangeFeed, live_model
from app.services import clinical_note as cn
from tests.test_review_1044 import _isolate, clinical_app  # noqa: F401

KEY = "test-dashboard-journal-write-1064"
EPS_KEY = "test-eps-record-write"
DOCTOR = "d0c70000-0000-4000-8000-000000000013"
AUTHOR_UNIT = "aaaaaaaa-0000-4000-8000-00000000000a"
PATIENT_UNIT = "bbbbbbbb-0000-4000-8000-00000000000b"
PLAN = "ca4e0000-0000-4000-8000-000000000013"
READ = {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": "test-dash-1044"}
CLINICAL = {**READ, "X-Access-Purpose": "care-delivery"}
URL = "/api/v1/record/fhir/Observation"
Obs = live_model("Observation")


@pytest.fixture
def c(clinical_app, monkeypatch):  # noqa: F811
    monkeypatch.delenv("XLATE_BASE_URL", raising=False)
    monkeypatch.setitem(clinical_app.config, "DASHBOARD_JOURNAL_WRITE_KEY", KEY)
    monkeypatch.setitem(clinical_app.config, "EPS_RECORD_WRITE_KEY", EPS_KEY)

    def no_network(*args, **kwargs):
        raise AssertionError("a note must not cause an upstream call")
    monkeypatch.setattr(requests.Session, "request", no_network)
    assert not hasattr(clinical_app, "_canonicaliser")
    return clinical_app.test_client()


def headers(**extra):
    h = {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": KEY,
         "X-Operator-User-Guid": DOCTOR, "X-Operator-User-Role": "nurse",
         "X-Patient-Org-Guid": PATIENT_UNIT, "X-Org-Guid": AUTHOR_UNIT,
         "X-Request-Id": str(uuid.uuid4()), **extra}
    return {k: v for k, v in h.items() if v is not None}


def body(**extra):
    """The shape dashboard.pdhc's build_observation sends (T-0014)."""
    org = {"reference": f"Organization/{AUTHOR_UNIT}", "type": "Organization",
           "identifier": {"value": AUTHOR_UNIT}, "display": "Unit A"}
    fhir = {
        "resourceType": "Observation", "id": str(uuid.uuid4()), "status": "final",
        "category": [{"coding": [{
            "system": "http://terminology.hl7.org/CodeSystem/observation-category",
            "code": "clinical-note", "display": "Clinical Note"}]}],
        "code": {"coding": [
            {"system": "https://plan.pdhc.se/concepts", "code": cn.CONCEPT_GUID,
             "display": "Clinical Note"},
            {"system": "http://loinc.org", "code": "34109-9", "display": "Note"}],
            "text": "SECRETHEADER"},
        "subject": {"reference": f"Patient/{uuid.uuid4()}"},
        "basedOn": [{"reference": f"CarePlan/{PLAN}"}],
        "effectiveDateTime": "2026-12-30T08:00:00+00:00",
        "issued": "2026-12-30T08:00:00+00:00",
        "performer": [org, {"reference": f"Practitioner/{DOCTOR}",
                            "type": "Practitioner", "display": "Dr Test"}],
        "valueString": "SECRETTEXT",
        "extension": [{"url": cn.EXT_HEADER, "valueString": "SECRETHEADER"},
                      {"url": cn.EXT_ORIGIN, "valueCode": "spontaneous"},
                      {"url": cn.EXT_AUTHOR_ORG, "valueReference": org}], **extra}
    return {k: v for k, v in fhir.items() if v is not None}


def lab(**extra):
    return body(code={"coding": [{"system": "http://loinc.org", "code": "4548-4"}]},
                **extra)


def nothing_stored():
    return (Obs.query.count(), IngestRaw.query.count(), ChangeFeed.query.count()) == (0, 0, 0)


# --- the success path ---------------------------------------------------------------

def test_a_note_is_stored_and_every_reader_gets_it(c):
    b = body()
    pid = b["subject"]["reference"].split("/")[1]
    r = c.post(URL, json=b, headers=headers())
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["id"] == b["id"] and r.get_json()["meta"]["versionId"] == "1"

    row = db.session.get(Obs, b["id"])
    assert (row.source, row.status, row.value_string, row.care_plan_guid) == (
        "dashboard.pdhc", "final", "SECRETTEXT", PLAN)
    assert (row.org_guid, row.patient_org_guid) == (AUTHOR_UNIT, PATIENT_UNIT)
    assert row.code_canonical == f"urn:pdhc:concept/{cn.CONCEPT_GUID}"
    assert row.raw_json["code"] == b["code"]
    raw = db.session.get(IngestRaw, row.ingest_raw_guid)
    assert raw.payload_json["on_behalf_of_user_guid"] == DOCTOR

    # vidimering: the feed, then the version it names
    r = c.get("/api/v1/fhir/events?resource_type=Observation", headers=READ)
    (e,) = r.get_json()["events"]
    assert {k: e[k] for k in ("event_type", "resource_guid", "version_id", "status",
                              "patient_guid", "patient_org_guid", "org_guid",
                              "care_plan_guid", "source", "data_origin")} == {
        "event_type": "create", "resource_guid": b["id"], "version_id": 1,
        "status": "final", "patient_guid": pid, "patient_org_guid": PATIENT_UNIT,
        "org_guid": AUTHOR_UNIT, "care_plan_guid": PLAN,
        "source": "dashboard.pdhc", "data_origin": None}
    assert "SECRET" not in r.get_data(as_text=True)
    v = c.get(f"/api/v1/fhir/Observation/{b['id']}/_history/1", headers=READ).get_json()
    assert cn.is_clinical_note(v) and v["basedOn"] == b["basedOn"]

    # the clinical reads, scoped as a colleague at the PATIENT's unit
    h = {**CLINICAL, "X-Org-Guids": PATIENT_UNIT}
    (p,) = c.get(f"/api/v1/clinical/patient/{pid}/series", headers=h).get_json()["points"]
    assert p["value_string"] == "SECRETTEXT"
    assert p["clinical_note"] == {
        "header": "SECRETHEADER", "origin": "spontaneous",
        "author": {"type": "Practitioner", "guid": DOCTOR, "display": "Dr Test"},
        "author_org_guid": AUTHOR_UNIT, "care_plan_guid": PLAN}
    d = c.get(f"/api/v1/clinical/observation/{b['id']}", headers=h).get_json()
    assert d["clinical_note"] == p["clinical_note"]


def test_the_note_is_in_the_operator_list(c, clinical_app, monkeypatch):  # noqa: F811
    b = body()
    assert c.post(URL, json=b, headers=headers()).status_code == 201
    from app import auth
    monkeypatch.setattr(auth, "validate_sso_token", lambda token: {
        "user_guid": str(uuid.uuid4()), "user_type": "professional",
        "is_su_admin": True, "affiliations": []})
    with c.session_transaction() as s:
        s["sso_token"] = "placeholder"  # noqa: S105  # a fake session
    (i,) = c.get("/api/v1/recent-observations").get_json()["items"]
    assert i["display"] == "Clinical Note" and i["clinical_note"]["care_plan_guid"] == PLAN


def test_text_and_header_are_not_in_audit_or_logs(c, caplog):
    caplog.set_level(logging.DEBUG)
    b = body()
    assert c.post(URL, json=b, headers=headers()).status_code == 201
    for bad in (b, body(valueString="SECRET" * 200), lab(), body(basedOn=None)):
        r = c.post(URL, json=bad, headers=headers())
        assert r.status_code in (409, 422) and "SECRET" not in r.get_data(as_text=True)
    audits = AuditLog.query.filter(AuditLog.event_type.like("record.write%")).all()
    assert [a.event_type for a in audits].count("record.write") == 1 and len(audits) == 5
    assert all(a.actor_guid == DOCTOR for a in audits)
    assert "SECRET" not in json.dumps([a.payload_snapshot for a in audits])
    assert "SECRET" not in caplog.text


# --- the canonicaliser --------------------------------------------------------------

def test_without_the_door_rule_the_real_canonicaliser_refuses_the_same_body(c):
    """The control: the generic route translates the codes, and cannot here."""
    r = c.post("/api/v1/fhir/Observation", json=body(),
               headers={"X-Source-Service": "gateway.pdhc",
                        "X-Service-Key": "test-gateway-key"})
    assert r.status_code == 422
    assert r.get_json()["issue"][0]["diagnostics"] == "xlate_not_configured"


# --- what the door refuses ------------------------------------------------------------

CONCEPT = {"system": "https://plan.pdhc.se/concepts", "code": cn.CONCEPT_GUID}
HBA1C = {"system": "http://loinc.org", "code": "4548-4"}


@pytest.mark.parametrize("extra, code", [
    # a lab value categorised as a note, with and without text
    ({"code": {"coding": [HBA1C]}}, "clinical_note_only"),
    ({"code": {"coding": [HBA1C]}, "valueString": None,
      "valueQuantity": {"value": 50}}, "clinical_note_only"),
    ({"code": {"coding": [{"system": "http://loinc.org", "code": "34109-9"}]}},
     "clinical_note_only"),                             # LOINC alone
    ({"code": {"coding": [CONCEPT, HBA1C]}}, "clinical_note_only"),
    ({"code": {"coding": [{**CONCEPT, "system": "http://x"}]}}, "clinical_note_only"),
    ({"code": {"coding": [CONCEPT, {"system": "http://loinc.org", "code": "11488-4"}]}},
     "clinical_note_only"),
    ({"code": None}, "clinical_note_only"), ({"code": "x"}, "clinical_note_only"),
    # a note that carries something more
    ({"valueQuantity": {"value": 50}}, "clinical_note_unexpected_field"),
    ({"component": []}, "clinical_note_unexpected_field"),
    ({"note": [{"text": "SECRET"}]}, "clinical_note_unexpected_field"),
    # the note's own limits
    ({"valueString": "a" * 1025}, "clinical_note_too_long"),
    ({"valueString": " "}, "clinical_note_empty"),
    ({"extension": [{"url": cn.EXT_HEADER, "valueString": "h" * 121}]},
     "clinical_note_header_invalid"),
    ({"basedOn": None}, "clinical_note_care_plan_missing"),
    ({"status": "corrected"}, "clinical_note_status_invalid"),
    ({"status": "entered-in-error"}, "clinical_note_status_invalid"),
])
def test_anything_but_a_clean_note_is_422_and_stores_nothing(c, extra, code):
    r = c.post(URL, json=body(**extra), headers=headers())
    assert r.status_code == 422 and code in json.dumps(r.get_json())
    assert nothing_stored()
    assert AuditLog.query.filter_by(event_type="record.write.refused").count() == 1


@pytest.mark.parametrize("extra, status", [
    ({"X-Operator-User-Guid": None}, 422), ({"X-Patient-Org-Guid": None}, 422),
    ({"X-Service-Key": "wrong"}, 403), ({"X-Service-Key": "test-dash-1044"}, 403),
    ({"X-Source-Service": "eps.pdhc", "X-Service-Key": EPS_KEY}, 403),
    ({"X-Source-Service": "gateway.pdhc", "X-Service-Key": "test-gateway-key"}, 403)])
def test_the_doors_own_rules_still_hold(c, extra, status):
    assert c.post(URL, json=body(), headers=headers(**extra)).status_code == status
    assert nothing_stored()


def test_a_second_post_of_the_same_id_is_409_and_changes_nothing(c):
    b = body()
    assert c.post(URL, json=b, headers=headers()).status_code == 201
    r = c.post(URL, json={**b, "valueString": "other"}, headers=headers())
    assert r.status_code == 409 and "PUT" not in json.dumps(r.get_json())
    db.session.expire_all()
    row = db.session.get(Obs, b["id"])
    assert (row.version_id, row.value_string) == (1, "SECRETTEXT")
    assert ChangeFeed.query.count() == IngestRaw.query.count() == 1


def test_put_is_refused_even_on_dashboards_own_note(c):
    b = body()
    assert c.post(URL, json=b, headers=headers()).status_code == 201
    r = c.put(f"{URL}/{b['id']}", json={**b, "valueString": "other"},
              headers=headers(**{"If-Match": 'W/"1"'}))
    assert r.status_code == 403
    db.session.expire_all()
    assert db.session.get(Obs, b["id"]).version_id == 1


def test_dashboard_still_cannot_write_on_the_generic_routes(c):
    for path in ("/api/v1/fhir/Observation", "/api/v1/ingest"):
        r = c.post(path, json=body(), headers=READ)
        assert r.status_code in (401, 403)
    assert nothing_stored()
