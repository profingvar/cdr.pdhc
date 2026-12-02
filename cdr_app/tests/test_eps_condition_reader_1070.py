"""#1070: eps.pdhc reads Conditions from the CDR so the patient card stays
current (operator 2026-12-02: the card is STATE). Read-only, confined to the
Condition search and the change feed, and never sees a patient-generated row
(#1044). Grants are decided by _service_key_outcome; no write is issued."""
from __future__ import annotations

import uuid

import pytest

from app import db
from app.models.resources import live_model
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401

EPS_KEY = "test-eps-key-1070"
EPS = {"X-Source-Service": "eps.pdhc", "X-Service-Key": EPS_KEY}


@pytest.fixture(autouse=True)
def _key(app, monkeypatch):
    monkeypatch.setitem(app.config, "EPS_PDHC_SERVICE_KEY", EPS_KEY)


def _outcome(app, method, path, headers=EPS):
    from app.auth import _service_key_outcome
    with app.test_request_context(path, method=method, headers=headers):
        return _service_key_outcome(app)


@pytest.mark.parametrize("path", ["/api/v1/fhir/Condition",
                                  "/api/v1/fhir/events"])
def test_eps_reads_conditions_and_the_feed(app, path):
    assert _outcome(app, "GET", path) is True


@pytest.mark.parametrize("path", ["/api/v1/fhir/Observation", "/api/v1/fhir/Patient/x",
                                  "/api/v1/clinical/patients", "/api/v1/stats",
                                  "/api/v1/fhir/Encounter"])
def test_eps_is_confined_to_condition_paths(app, path):
    assert _outcome(app, "GET", path) is False


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_eps_cannot_write(app, method):
    from app.auth import WRITE_REFUSED
    assert _outcome(app, method, "/api/v1/fhir/Condition/x") is WRITE_REFUSED


def test_an_unset_eps_key_admits_nobody(app, monkeypatch):
    monkeypatch.setitem(app.config, "EPS_PDHC_SERVICE_KEY", "")
    assert _outcome(app, "GET", "/api/v1/fhir/Condition") is False


def _condition(patient, origin=None):
    C = live_model("Condition")
    g = str(uuid.uuid4())
    row = C(guid=g, patient_guid=patient,
            raw_json={"resourceType": "Condition", "id": g,
                      "subject": {"reference": f"Patient/{patient}"},
                      "code": {"text": "Hypertoni"}},
            data_origin=origin)
    db.session.add(row)
    db.session.commit()
    return g


def test_eps_never_sees_a_patient_generated_condition(app, client):
    p = str(uuid.uuid4())
    with app.app_context():
        care = _condition(p)
        own = _condition(p, origin="patient_generated")
    r = client.get(f"/api/v1/fhir/Condition?patient={p}", headers=EPS)
    assert r.status_code == 200, r.get_json()
    ids = {e["resource"]["id"] for e in r.get_json().get("entry", [])}
    assert ids == {care}
    assert own not in ids
