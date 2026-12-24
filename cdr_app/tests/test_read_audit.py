"""X1 (#407/#443) — read-audit rows on cdr's FHIR read surface."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app import db
from app.models import ReadAudit
from app.services import read_audit as ra
from tests.test_analysis_consent import (
    DOCTOR,
    RESEARCHER,
    _seed_two_patients,
    fake_canon,        # noqa: F401 — fixture reuse
    clean_tables,      # noqa: F401
)


@pytest.fixture(autouse=True)
def _clean_audit(app):
    with app.app_context():
        # #984: the table is append-only; the one escape is history_purge().
        from app.models.history_guard import history_purge
        with history_purge(db.session):
            db.session.execute(db.text("DELETE FROM cdr_read_audit"))
    yield


def _rows(app):
    with app.app_context():
        return db.session.query(ReadAudit).all()


def test_operator_search_writes_tuple_row(client, fake_canon, app):
    _seed_two_patients(client)
    r = client.get("/api/v1/fhir/Observation", headers=RESEARCHER)
    assert r.status_code == 200
    rows = _rows(app)
    assert len(rows) == 1
    row = rows[0]
    assert row.route == "GET /api/v1/fhir/<resource_type>"
    assert row.resource_type == "Observation"
    assert row.caller_service is None
    assert row.role_guid == "role-researcher"
    assert row.purpose == "research"
    assert row.access_basis == "research_consent"
    assert row.n_rows_returned == 2


def test_operator_instance_read_row(client, fake_canon, app):
    _seed_two_patients(client)
    from app.models.resources import live_model
    with app.app_context():
        obs = db.session.query(live_model("Observation")).first()
        guid, pat = obs.guid, obs.patient_guid
    r = client.get(f"/api/v1/fhir/Observation/{guid}", headers=DOCTOR)
    assert r.status_code == 200
    row = _rows(app)[0]
    assert row.patient_guid == pat
    assert (row.purpose, row.access_basis) == ("statistics", "same_unit")
    assert row.role_guid == "role-doctor"


def test_service_read_has_caller_but_null_tuple(client, fake_canon, app):
    _seed_two_patients(client)
    r = client.get("/api/v1/fhir/Observation",
                   headers={"X-Source-Service": "sim.pdhc",
                            "X-Service-Key": "test-sim-key"})
    assert r.status_code == 200
    row = _rows(app)[0]
    assert row.caller_service == "sim.pdhc"
    assert row.caller_user_guid is None
    assert row.role_guid is None and row.purpose is None
    assert row.access_basis is None


def test_admin_read_purpose_administration(client, fake_canon, app):
    _seed_two_patients(client)
    r = client.get("/api/v1/fhir/Observation", headers={"X-Is-Admin": "1"})
    assert r.status_code == 200
    row = _rows(app)[0]
    assert (row.purpose, row.access_basis) == ("administration", "su_admin")


def test_audit_failure_does_not_break_read(client, fake_canon, app):
    _seed_two_patients(client)
    with patch.object(ra, "ReadAudit", side_effect=RuntimeError("boom")):
        r = client.get("/api/v1/fhir/Observation", headers=DOCTOR)
    assert r.status_code == 200
    assert _rows(app) == []


def test_service_read_carries_forwarded_operator_sid(client, fake_canon, app):
    """X2 chain-of-custody: a machine hop forwarding the operator's sid
    (dashboard federation) lands it on the read-audit row."""
    _seed_two_patients(client)
    r = client.get("/api/v1/fhir/Observation",
                   headers={"X-Source-Service": "sim.pdhc",
                            "X-Service-Key": "test-sim-key",
                            "X-Operator-Session-Id": "sid-chain-1"})
    assert r.status_code == 200
    row = _rows(app)[0]
    assert row.caller_service == "sim.pdhc"
    assert row.session_id == "sid-chain-1"


# -- the purpose a service states (2026-12-24) ----------------------------

SIM = {"X-Source-Service": "sim.pdhc", "X-Service-Key": "test-sim-key"}


@pytest.mark.parametrize("stated", ["statistics", " Quality_Registry "])
def test_a_services_stated_purpose_is_logged(client, fake_canon, app, stated):
    from app.services import analysis_consent as ac
    _seed_two_patients(client)
    with patch.object(ac, "_analysis_filter",
                      return_value={"allowed": [], "excluded": []}):
        r = client.get("/api/v1/fhir/Observation",
                       headers={**SIM, "X-Access-Purpose": stated})
    assert r.status_code == 200
    row, = _rows(app)
    assert (row.caller_service, row.purpose) == ("sim.pdhc", stated.strip().lower())
    assert row.access_basis is None and row.role_guid is None


def test_free_text_never_reaches_the_purpose_column(app):
    from flask import g
    with app.test_request_context("/api/v1/fhir/Observation", headers={
            "X-Access-Purpose": "Anna Andersson"}):
        g.access_blob = {"service_source": "sim.pdhc"}
        ra.record_read_audit(resource_type="Observation")
    row, = _rows(app)
    assert row.purpose is None


def test_an_operator_cannot_state_a_purpose_by_header(client, fake_canon, app):
    _seed_two_patients(client)
    client.get("/api/v1/fhir/Observation",
               headers={**DOCTOR, "X-Access-Purpose": "quality_registry"})
    row, = _rows(app)
    assert row.purpose == "statistics"             # derived from the role


@pytest.mark.parametrize("stated,logged", [(None, None), ("research", "research")])
def test_a_refused_read_of_a_mirrored_cdr_is_logged(client, app, monkeypatch,
                                                    stated, logged):
    monkeypatch.setitem(app.config, "MIRROR_TARGET_KEY", "k")
    headers = {**SIM, **({"X-Access-Purpose": stated} if stated else {})}
    r = client.get("/api/v1/fhir/Observation", headers=headers)
    assert r.status_code == 403
    row, = _rows(app)
    assert (row.outcome, row.response_status, row.purpose) == ("denied", 403, logged)
    assert (row.caller_service, row.resource_type) == ("sim.pdhc", "Observation")
    assert row.detail == {"refusal_code": "PURPOSE_REQUIRED"}
