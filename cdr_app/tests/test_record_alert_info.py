"""Operator 2026-12-02: alert information is changed in ONE place, every change
logged. The journal (dashboard.pdhc) writes AllergyIntolerance and Flag through
cdr1's /api/v1/record door; eps reads them (read-only, those paths only).

Synthetic GUIDs only; in-memory SQLite, nothing reaches a real CDR.
"""
from __future__ import annotations

import uuid

import pytest

from app import db
from app.models import AuditLog
from app.models.history_guard import history_purge
from app.models.resources import history_model, live_model
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate  # noqa: F401
from tests.test_record_writers_1064 import DASH, _h, _keys  # noqa: F401

P = lambda: str(uuid.uuid4())   # noqa: E731


@pytest.fixture(autouse=True)
def _wipe(app):
    def _w():
        with app.app_context():
            db.session.rollback()
        with app.app_context(), history_purge(db.session):
            for t in ("flag_history", "flag", "allergy_intolerance_history",
                      "allergy_intolerance"):
                db.session.execute(db.text(f"DELETE FROM {t}"))
    _w()
    yield
    _w()


def _allergy(pid, status="active"):
    return {"resourceType": "AllergyIntolerance",
            "subject": {"reference": f"Patient/{pid}"},
            "patient": {"reference": f"Patient/{pid}"},
            "clinicalStatus": {"coding": [{
                "system": "http://terminology.hl7.org/CodeSystem/allergyintolerance-clinical",
                "code": status}]},
            "category": ["medication"], "criticality": "high",
            "code": {"text": "Penicillin"},
            "recordedDate": "2026-12-02T10:00:00+00:00"}


def _flag(pid, status="active"):
    return {"resourceType": "Flag", "status": status,
            "subject": {"reference": f"Patient/{pid}"},
            "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/flag-category",
                                      "code": "clinical"}]}],
            "code": {"text": "Bärare av MRSA"},
            "period": {"start": "2026-12-02T10:00:00+00:00"}}


@pytest.mark.parametrize("rtype,make", [("AllergyIntolerance", _allergy), ("Flag", _flag)])
def test_the_journal_writes_alert_information_and_every_change_is_a_logged_version(
        client, rtype, make):
    pid = P()
    r = client.post(f"/api/v1/record/fhir/{rtype}", json=make(pid), headers=_h(DASH))
    assert r.status_code == 201, r.get_json()
    rid = r.get_json()["id"]
    row = db.session.get(live_model(rtype), rid)
    assert row.source == "dashboard.pdhc" and row.patient_guid == pid
    # ended = a NEW version, the old one kept in history
    r2 = client.put(f"/api/v1/record/fhir/{rtype}/{rid}",
                    json=make(pid, "inactive"), headers=_h(DASH, **{"If-Match": 'W/"1"'}))
    assert r2.status_code == 200, r2.get_json()
    assert r2.get_json()["meta"]["versionId"] == "2"
    assert history_model(rtype).query.filter_by(guid=rid).count() == 1
    ev = AuditLog.query.filter_by(event_type="record.write").all()
    assert [e.payload_snapshot["operation"] for e in ev] == ["create", "update"]


def test_a_flag_row_carries_status_and_category(client):
    pid = P()
    r = client.post("/api/v1/record/fhir/Flag", json=_flag(pid), headers=_h(DASH))
    row = db.session.get(live_model("Flag"), r.get_json()["id"])
    assert (row.status, row.category) == ("active", "clinical")


def test_a_stale_version_is_refused(client):
    pid = P()
    rid = client.post("/api/v1/record/fhir/Flag", json=_flag(pid), headers=_h(DASH)).get_json()["id"]
    client.put(f"/api/v1/record/fhir/Flag/{rid}", json=_flag(pid, "inactive"),
               headers=_h(DASH, **{"If-Match": 'W/"1"'}))
    r = client.put(f"/api/v1/record/fhir/Flag/{rid}", json=_flag(pid),
                   headers=_h(DASH, **{"If-Match": 'W/"1"'}))
    assert r.status_code == 412


# ── eps.pdhc as a writer of alert information ONLY (operator 2026-12-02) ──

EPS_KEY = "test-eps-record-write"
EPS = {"X-Source-Service": "eps.pdhc", "X-Service-Key": EPS_KEY}


@pytest.fixture
def eps_key(app, monkeypatch):
    monkeypatch.setitem(app.config, "EPS_RECORD_WRITE_KEY", EPS_KEY)


def test_eps_writes_alert_information_with_its_own_key(client, eps_key):
    pid = P()
    r = client.post("/api/v1/record/fhir/Flag", json=_flag(pid), headers=_h(EPS))
    assert r.status_code == 201, r.get_json()
    assert db.session.get(live_model("Flag"), r.get_json()["id"]).source == "eps.pdhc"
    # and may version an alert the journal (dashboard) wrote, and vice versa
    rid = client.post("/api/v1/record/fhir/AllergyIntolerance", json=_allergy(pid),
                      headers=_h(DASH)).get_json()["id"]
    r2 = client.put(f"/api/v1/record/fhir/AllergyIntolerance/{rid}",
                    json=_allergy(pid, "inactive"), headers=_h(EPS, **{"If-Match": 'W/"1"'}))
    assert r2.status_code == 200, r2.get_json()


def test_eps_never_writes_a_journal_post(client, eps_key):
    enc = {"resourceType": "Encounter", "status": "in-progress",
           "subject": {"reference": f"Patient/{P()}"},
           "period": {"start": "2026-12-02T09:00:00+00:00"}}
    r = client.post("/api/v1/record/fhir/Encounter", json=enc, headers=_h(EPS))
    assert r.status_code == 403
    assert live_model("Encounter").query.count() == 0


def test_eps_unset_key_admits_nobody(client):
    r = client.post("/api/v1/record/fhir/Flag", json=_flag(P()), headers=_h(EPS))
    assert r.status_code == 403
