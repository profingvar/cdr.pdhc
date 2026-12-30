"""#1064: the /api/v1/record write door's writers.

Step 1 gave the door a writer map (WRITERS: name -> its OWN config key) and
made ownership a set (JOURNAL_SOURCES), so dashboard can correct and cancel
posts record wrote before the move. Step 6 (after the cutover) removed
record.pdhc from WRITERS: dashboard.pdhc is the only writer, record's key is a
read key, and record's OLD rows stay correctable because record stays in
JOURNAL_SOURCES. Rows "record wrote" are made here by putting record back in
the map for the setup only (`_legacy_record_row`) — exactly the history cdr1
holds from before the cutover.

Controls are written in as tests: ``test_control_old_single_source_check_
refuses_dashboard`` restores the pre-#1064 ownership check and shows it would
refuse the very PUT this ticket needs.

Synthetic GUIDs only. Grants are checked through the route against the suite's
in-memory SQLite; nothing reaches a real CDR.
"""
from __future__ import annotations

import uuid

import pytest

from app import db
from app.models import AuditLog, IngestRaw
from app.models.history_guard import history_purge
from app.models.resources import history_model, live_model
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate  # noqa: F401

RECORD_KEY = "placeholder-d"
DASH_WRITE_KEY = "test-dashboard-journal-write-1064"
DASH_READ_KEY = "test-dashboard-read-1064"
RECORD = {"X-Source-Service": "record.pdhc", "X-Service-Key": RECORD_KEY}
DASH = {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": DASH_WRITE_KEY}
SIM = {"X-Source-Service": "sim.pdhc", "X-Service-Key": "test-sim-key"}
ICD11 = {"X-Source-Service": "icd11.pdhc", "X-Service-Key": "placeholder-e"}
DOCTOR = "d0c70000-0000-4000-8000-000000001064"
UNIT = "aaaaaaaa-0000-4000-8000-00000000000a"
P = lambda: str(uuid.uuid4())   # noqa: E731


@pytest.fixture(autouse=True)
def _keys(app, monkeypatch):
    monkeypatch.setitem(app.config, "RECORD_PDHC_SERVICE_KEY", RECORD_KEY)
    monkeypatch.setitem(app.config, "DASHBOARD_JOURNAL_WRITE_KEY", DASH_WRITE_KEY)
    monkeypatch.setitem(app.config, "DASHBOARD_PDHC_SERVICE_KEY", DASH_READ_KEY)
    monkeypatch.setitem(app.config, "ICD11_PDHC_SERVICE_KEY", "placeholder-e")


@pytest.fixture(autouse=True)
def _wipe(app):
    def _w():
        with app.app_context():
            db.session.rollback()
        with app.app_context(), history_purge(db.session):
            for t in ("clinical_impression_history", "clinical_impression",
                      "encounter_history", "encounter", "cdr_read_audit"):
                db.session.execute(db.text(f"DELETE FROM {t}"))
    _w()
    yield
    _w()


def _h(writer, **extra):
    h = dict(writer, **{"X-Operator-User-Guid": DOCTOR, "X-Patient-Org-Guid": UNIT,
                        "X-Operator-User-Role": "doctor"})
    h.update(extra)
    return {k: v for k, v in h.items() if v is not None}


def _enc(patient, status="in-progress"):
    return {"resourceType": "Encounter", "status": status,
            "subject": {"reference": f"Patient/{patient}"},
            "class": [{"coding": [{"code": "AMB"}]}],
            "period": {"start": "2026-11-27T09:00:00+00:00"}}


def _post(client, writer, pid):
    return client.post("/api/v1/record/fhir/Encounter", json=_enc(pid), headers=_h(writer))


# --- the map ---------------------------------------------------------------

def _legacy_record_row(client, monkeypatch, pid):
    """A row record.pdhc wrote BEFORE step 6 (the map as it was then)."""
    from app.api import record_write as rw
    with monkeypatch.context() as m:
        m.setattr(rw, "WRITERS", {"record.pdhc": "RECORD_PDHC_SERVICE_KEY",
                                  "dashboard.pdhc": "DASHBOARD_JOURNAL_WRITE_KEY"})
        # 2026-12-02: WRITER_TYPES has no default any more (an unlisted
        # writer may write nothing), so the old map names record's types too.
        m.setitem(rw.WRITER_TYPES, "record.pdhc",
                  frozenset({"Encounter", "ClinicalImpression"}))
        r = _post(client, RECORD, pid)
    assert r.status_code == 201, r.get_json()
    return r.get_json()["id"]


def test_writer_map_and_journal_sources():
    from app.api import record_write as rw
    # step 6: dashboard is the only writer; record keeps its rows correctable
    assert rw.WRITERS == {"dashboard.pdhc": "DASHBOARD_JOURNAL_WRITE_KEY",
                          "eps.pdhc": "EPS_RECORD_WRITE_KEY"}
    assert rw.JOURNAL_SOURCES == {"record.pdhc", "dashboard.pdhc", "eps.pdhc"}
    # operator 2026-12-02: eps writes the patient summary's six types;
    # dashboard keeps exactly the set it had (journal posts + alert info)
    assert rw.WRITER_TYPES == {
        "dashboard.pdhc": {"Encounter", "ClinicalImpression",
                           "AllergyIntolerance", "Flag",
                           "Observation"},   # T-0013: a Clinical Note only
        "eps.pdhc": {"AllergyIntolerance", "Flag", "MedicationStatement",
                     "Immunization", "Procedure", "DeviceUsage"}}
    assert set(rw.WRITER_TYPES) == set(rw.WRITERS)   # every writer is listed
    # the write key is a key of its own, never the read key
    assert "DASHBOARD_PDHC_SERVICE_KEY" not in rw.WRITERS.values()


def test_create_app_reads_the_dashboard_write_key(monkeypatch):
    from app import create_app
    monkeypatch.setenv("DASHBOARD_JOURNAL_WRITE_KEY", "placeholder-f")
    a = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    assert a.config["DASHBOARD_JOURNAL_WRITE_KEY"] == "placeholder-f"


# --- each writer with its own key ------------------------------------------

@pytest.mark.parametrize("writer,name", [(DASH, "dashboard.pdhc")])
def test_each_writer_writes_with_its_own_key_and_is_stored_as_itself(client, writer, name):
    pid = P()
    r = _post(client, writer, pid)
    assert r.status_code == 201, r.get_json()
    row = db.session.get(live_model("Encounter"), r.get_json()["id"])
    assert row.source == name
    raw = db.session.get(IngestRaw, row.ingest_raw_guid)
    assert raw.source_service == name
    a = AuditLog.query.filter_by(event_type="record.write").one()
    assert a.source_service == name and a.actor_guid == DOCTOR


@pytest.mark.parametrize("hdr", [
    {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": RECORD_KEY},   # record's key, dashboard's name
    {"X-Source-Service": "record.pdhc", "X-Service-Key": DASH_WRITE_KEY},  # and the reverse
    {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": DASH_READ_KEY},  # read key never writes
    {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": "wrong"},
])
def test_a_key_is_valid_only_under_its_own_writers_name(client, hdr):
    r = client.post("/api/v1/record/fhir/Encounter", json=_enc(P()),
                    headers=dict(_h(DASH), **hdr))
    assert r.status_code == 403
    assert live_model("Encounter").query.count() == 0


def test_record_is_no_longer_a_writer(client):
    """#1064 step 6: record.pdhc's own key under its own name is refused at
    the door, for create AND for a new version, and nothing is stored."""
    pid = P()
    r = _post(client, RECORD, pid)
    assert r.status_code == 403
    assert "dashboard.pdhc" in r.get_json()["issue"][0]["details"]["text"]
    assert "record.pdhc" not in r.get_json()["issue"][0]["details"]["text"]
    gid = _post(client, DASH, pid).get_json()["id"]
    r = client.put(f"/api/v1/record/fhir/Encounter/{gid}", json=_enc(pid, "completed"),
                   headers=_h(RECORD, **{"If-Match": 'W/"1"'}))
    assert r.status_code == 403
    assert live_model("Encounter").query.count() == 1             # dashboard's only
    assert db.session.get(live_model("Encounter"), gid).version_id == 1
    assert IngestRaw.query.filter_by(source_service="record.pdhc").count() == 0


def test_control_record_back_in_the_map_would_write(client, monkeypatch):
    """CONTROL for test_record_is_no_longer_a_writer: with record restored to
    WRITERS (the step 1-5 map) the same request is admitted."""
    _legacy_record_row(client, monkeypatch, P())
    assert live_model("Encounter").query.filter_by(source="record.pdhc").count() == 1


def test_an_unset_dashboard_key_admits_nobody_and_record_does_not_stand_in(
        app, client, monkeypatch):
    monkeypatch.setitem(app.config, "DASHBOARD_JOURNAL_WRITE_KEY", "")
    assert _post(client, DASH, P()).status_code == 403
    assert _post(client, {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": ""},
                 P()).status_code == 401
    assert _post(client, RECORD, P()).status_code == 403
    assert live_model("Encounter").query.count() == 0


def test_a_service_outside_the_map_is_refused(client):
    assert _post(client, SIM, P()).status_code == 403
    assert live_model("Encounter").query.count() == 0


# --- ownership is a set ----------------------------------------------------

def test_dashboard_versions_a_row_record_wrote(client, monkeypatch):
    pid = P()
    gid = _legacy_record_row(client, monkeypatch, pid)
    r = client.put(f"/api/v1/record/fhir/Encounter/{gid}", json=_enc(pid, "completed"),
                   headers=_h(DASH, **{"If-Match": 'W/"1"'}))
    assert r.status_code == 200, r.get_json()
    live = db.session.get(live_model("Encounter"), gid)
    hist = history_model("Encounter").query.filter_by(guid=gid).one()
    # the history tells who wrote which version
    assert (live.version_id, live.source) == (2, "dashboard.pdhc")
    assert (hist.version_id, hist.source) == (1, "record.pdhc")


def test_record_cannot_version_even_its_own_old_row(client, monkeypatch):
    pid = P()
    gid = _legacy_record_row(client, monkeypatch, pid)
    r = client.put(f"/api/v1/record/fhir/Encounter/{gid}", json=_enc(pid, "completed"),
                   headers=_h(RECORD, **{"If-Match": 'W/"1"'}))
    assert r.status_code == 403
    assert db.session.get(live_model("Encounter"), gid).version_id == 1


def test_neither_writer_versions_a_row_another_service_wrote(client, fake_canon):
    pid = P()
    r = client.post("/api/v1/fhir/Encounter", json=_enc(pid), headers=SIM)
    assert r.status_code == 201
    sim_id = r.get_json()["id"]
    for w, code in ((DASH, 409), (RECORD, 403)):
        r = client.put(f"/api/v1/record/fhir/Encounter/{sim_id}", json=_enc(pid, "completed"),
                       headers=_h(w, **{"If-Match": 'W/"1"'}))
        assert r.status_code == code
    assert db.session.get(live_model("Encounter"), sim_id).version_id == 1


def test_an_icd11_row_is_not_versioned_through_the_door(client):
    """A row whose source is icd11.pdhc (it writes Conditions/Encounters on
    cdr2) stays out of reach, whoever asks."""
    pid = P()
    gid = _post(client, DASH, pid).get_json()["id"]
    db.session.get(live_model("Encounter"), gid).source = "icd11.pdhc"
    db.session.commit()
    r = client.put(f"/api/v1/record/fhir/Encounter/{gid}", json=_enc(pid, "completed"),
                   headers=_h(DASH, **{"If-Match": 'W/"1"'}))
    assert r.status_code == 409
    assert "journal writer" in r.get_json()["issue"][0]["details"]["text"]


def test_control_old_single_source_check_refuses_dashboard(client, monkeypatch):
    """CONTROL. The pre-#1064 check was ``row.source != "record.pdhc"``.
    Restore it (as a one-member JOURNAL_SOURCES) and the PUT this ticket needs
    is refused, so test_dashboard_versions_a_row_record_wrote is real evidence."""
    from app.api import record_write as rw
    pid = P()
    gid = _legacy_record_row(client, monkeypatch, pid)
    monkeypatch.setattr(rw, "JOURNAL_SOURCES", frozenset({"dashboard.pdhc"}))
    r = client.put(f"/api/v1/record/fhir/Encounter/{gid}", json=_enc(pid, "completed"),
                   headers=_h(DASH, **{"If-Match": 'W/"1"'}))
    assert r.status_code == 409


def test_control_a_shared_key_lookup_would_admit_the_cross_key(client, monkeypatch, app):
    """CONTROL. If both names looked up ONE key (no per-writer lookup), record's
    key under dashboard's name would be admitted — which the cross-key test
    refuses. Simulated by pointing both names at record's key."""
    from app.api import record_write as rw
    monkeypatch.setattr(rw, "WRITERS", {"record.pdhc": "RECORD_PDHC_SERVICE_KEY",
                                        "dashboard.pdhc": "RECORD_PDHC_SERVICE_KEY"})
    r = client.post("/api/v1/record/fhir/Encounter", json=_enc(P()),
                    headers=dict(_h(DASH), **{"X-Service-Key": RECORD_KEY}))
    assert r.status_code == 201


def test_refusal_after_a_valid_key_is_audited_under_the_real_writer(client):
    r = client.post("/api/v1/record/fhir/DiagnosticReport",
                    json={"resourceType": "DiagnosticReport", "status": "final",
                          "subject": {"reference": f"Patient/{P()}"}},
                    headers=_h(DASH))
    assert r.status_code == 403
    assert "dashboard.pdhc may write only" in r.get_json()["issue"][0]["details"]["text"]
    a = AuditLog.query.filter_by(event_type="record.write.refused").one()
    assert a.source_service == "dashboard.pdhc"


def test_generic_fhir_refusal_text_names_the_door_not_one_writer(client, fake_canon):
    r = client.post("/api/v1/fhir/ClinicalImpression",
                    json={"resourceType": "ClinicalImpression", "status": "completed",
                          "subject": {"reference": f"Patient/{P()}"}}, headers=SIM)
    assert r.status_code == 403
    text = r.get_json()["issue"][0]["details"]["text"]
    assert "only through /api/v1/record" in text and "record.pdhc" not in text


# --- #1093: bind the vårdkontakt (and decision) to the patient's vårdplan ---

CARE_PLAN_1093 = "cccccccc-0000-4000-8000-00000000c1a9"


def test_1093_encounter_binds_to_care_plan_from_basedon(client):
    pid = str(uuid.uuid4())
    enc = _enc(pid)
    enc["basedOn"] = [{"reference": f"CarePlan/{CARE_PLAN_1093}"}]
    r = client.post("/api/v1/record/fhir/Encounter", json=enc, headers=_h(DASH))
    assert r.status_code == 201, r.get_json()
    row = db.session.get(live_model("Encounter"), r.get_json()["id"])
    assert row.care_plan_guid == CARE_PLAN_1093


def test_1093_unbound_encounter_has_no_care_plan(client):
    pid = str(uuid.uuid4())
    r = _post(client, DASH, pid)          # no basedOn -> stays NULL, as before
    assert r.status_code == 201, r.get_json()
    row = db.session.get(live_model("Encounter"), r.get_json()["id"])
    assert row.care_plan_guid is None
