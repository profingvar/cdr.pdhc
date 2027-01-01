"""T-0039: CDR_ALLOW_MIRROR_SIM_RUN_IDS. Synthetic data only.

The payloads are the ones `sim generate-analysis-cohort --target-cdr cdr1` sends
(sim.pdhc: analysis_cohort.py, cli._build_fhir_observation, client.py), through
the same routes and with the same headers.
"""
# ruff: noqa: S101 -- assert is how pytest tests
from __future__ import annotations

import json
import logging
import uuid

import pytest

from app import create_app, db
from app.api import mirror
from app.models import CambioDeliveryLog, ClinicalContext
from app.models.resources import live_model
from app.services import clinical_note as cn
from app.services import note_extractor as nx
from app.services.synthetic import allowed_mirror_runs, synthetic_reason
from tests.test_clinical_note_cambio_t0013 import cycle, queue_by_hand
from tests.test_clinical_note_t0013 import (
    CATEGORY_ONLY, LOINC_ONLY, ORG, PLAN, SIM, ingest, note)
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_note_extractor_t0023 import CREATED, MIRROR, NOTE_TEXT, derived
from tests.test_review_1044 import _isolate  # noqa: F401

RUN = "acohort-42-1a2b3c4d"
OTHER = "acohort-42-1a2b3c4e"
VITAL = "5e95aab1-0000-4000-8000-000000000001"
Obs, Con, Pat = map(live_model, ("Observation", "Condition", "Patient"))


@pytest.fixture(autouse=True)
def _source_door(app, monkeypatch):
    monkeypatch.setitem(app.config, "MIRROR_SOURCE_KEY", "s-key")


@pytest.fixture
def allow(app, monkeypatch):
    def _set(text):
        monkeypatch.setitem(app.config, "CDR_ALLOW_MIRROR_SIM_RUN_IDS", text)
    return _set


def run_tag(run):
    return {"system": "https://sim.pdhc.se/CodeSystem/synthetic/run", "code": run,
            "display": f"sim_run_id={run}"}


def push(client, run, fhir):
    """One item as sim's push_flat_rows sends it."""
    fhir = {**fhir, "meta": {"tag": [run_tag(run)]}}
    r = client.post("/api/v1/ingest/batch", headers={**SIM, "X-Sim-Run-Id": run}, json=[{
        "patient_guid": fhir["subject"]["reference"].split("/")[1],
        "care_plan_guid": PLAN, "provider_org_guid": ORG, "patient_org_guid": ORG,
        "sim_run_id": run, "cohort_name": "analysis-cohort", "fhir_resource": fhir}])
    assert r.status_code < 300 and not r.get_json().get("rejected"), r.get_json()
    return fhir["id"]


def vital(patient):
    return {"resourceType": "Observation", "id": str(uuid.uuid4()), "status": "final",
            "code": {"coding": [{"system": "urn:pdhc:concept", "code": VITAL}]},
            "subject": {"reference": f"Patient/{patient}"},
            "effectiveDateTime": "2026-12-01T08:00:00+00:00",
            "performer": [{"identifier": {"value": ORG}}],
            "valueQuantity": {"value": 72.0, "unit": "/min"}}


def push_patient(client, run, patient):
    r = client.post("/api/v1/fhir/Bundle", headers={**SIM, "X-Sim-Run-Id": run}, json={
        "resourceType": "Bundle", "type": "batch", "entry": [{
            "request": {"method": "PUT", "url": f"Patient/{patient}"},
            "resource": {"resourceType": "Patient", "id": patient, "gender": "female",
                         "birthDate": "1961", "meta": {"tag": [run_tag(run)]}}}]})
    assert r.status_code < 300, r.get_json()
    assert db.session.get(Pat, patient).source == "sim.pdhc"


def condition(client, run, patient):
    r = client.post("/api/v1/fhir/Condition", headers={**SIM, "X-Sim-Run-Id": run}, json={
        "resourceType": "Condition", "subject": {"reference": f"Patient/{patient}"},
        "code": {"coding": [{"system": "http://snomed.info/sct", "code": "44054006"}]},
        "onsetDateTime": "2026-01-01"})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["id"]


def cohort(client, run):
    """(patient, vital, note) of one simulated patient in cdr1."""
    patient = str(uuid.uuid4())
    push_patient(client, run, patient)
    text = note(text=NOTE_TEXT, header="SECRETHEADER",
                subject={"reference": f"Patient/{patient}"})
    return patient, push(client, run, vital(patient)), push(client, run, text)


def manifest(client, kind="Observation"):
    out, after = [], ""
    while after is not None:                   # as mirror.pdhc's client pages
        r = client.get("/api/v1/mirror/source/manifest", headers=MIRROR,
                       query_string={"kind": kind, "after": after})
        assert r.status_code == 200
        out += [i["guid"] for i in r.get_json()["items"]]
        after = r.get_json()["next"]
    return out


def fetch(client, **wanted):
    r = client.post("/api/v1/mirror/source/fetch", headers=MIRROR, json=wanted)
    assert r.status_code == 200
    return r


def fetched(client, guids, name="observations"):
    return sorted(o["guid"] for o in fetch(client, **{name: list(guids)}).get_json()[name])


# --- off by default, and only exact ids ---------------------------------------------

@pytest.mark.parametrize("listed", [
    None, "", " , ,", "*", "acohort-*", "acohort-42-*", "%", "acohort-42-%", "_" * 19,
    "acohort-42-1a2b3c4_", ".*", OTHER, RUN[:-1], RUN + "0", RUN.upper(), f'"{RUN}"',
    f"{RUN} {OTHER}", f"{RUN};{OTHER}",
    # text that stands in every simulated row's tags, but is not its run id
    "sim_run_id", "ingest_at", "https://sim.pdhc.se/CodeSystem/synthetic/run"])
def test_anything_but_the_exact_run_id_blocks_everything(
        client, fake_canon, allow, listed):  # noqa: F811
    allow(listed)
    patient, vid, nid = cohort(client, RUN)
    cid = condition(client, RUN, patient)
    run = nx.extract_pending_notes()
    assert (run["notes_scanned"], run[CREATED]) == (0, 0) and derived() == {}
    assert manifest(client) == [] and manifest(client, "Condition") == []
    assert fetched(client, [vid, nid]) == []
    assert fetched(client, [cid], "conditions") == []


def test_the_setting_is_read_from_the_environment(monkeypatch):
    def configured():
        app = create_app({"TESTING": True, "AUTH_MODE": "off",
                          "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
        with app.app_context():
            return allowed_mirror_runs()
    monkeypatch.delenv("CDR_ALLOW_MIRROR_SIM_RUN_IDS", raising=False)
    assert configured() == frozenset()
    monkeypatch.setenv("CDR_ALLOW_MIRROR_SIM_RUN_IDS", f" {RUN} ,, {OTHER},")
    assert configured() == {RUN, OTHER}


def test_an_ignored_entry_is_logged_and_the_others_stand(app, allow, caplog):
    allow(f"*,{RUN}")
    with caplog.at_level(logging.WARNING):
        assert allowed_mirror_runs() == {RUN}
    assert "1 entr(ies) ignored" in caplog.text


# --- a named run passes ----------------------------------------------------------------

def test_a_named_run_goes_all_the_way_and_its_note_does_not(
        client, fake_canon, allow):  # noqa: F811
    patient, vid, nid = cohort(client, RUN)
    other, other_vital, other_note = cohort(client, OTHER)
    cid = condition(client, RUN, patient)
    other_condition = condition(client, OTHER, other)
    allow(f"{RUN}, acohort-not-here")

    run = nx.extract_pending_notes()
    assert (run["notes_scanned"], run[CREATED]) == (1, 6)
    rows = derived()
    assert sorted(rows) == list(cn.NOTE_EXTRACT_CONCEPTS) and derived(nid).keys() == rows.keys()
    for r in rows.values():
        assert r.source == "cdr.pdhc/note_extract" and r.value_string is None
        assert "SECRET" not in json.dumps(r.raw_json) and "valueString" not in r.raw_json
        assert synthetic_run(r) == RUN                      # still marked as simulated

    signals = [r.guid for r in rows.values()]
    assert manifest(client) == sorted([vid, *signals])
    assert manifest(client, "Condition") == [cid]
    r = fetch(client, observations=[vid, nid, other_vital, other_note, *signals],
              conditions=[cid, other_condition], patients=[patient])
    got = r.get_json()
    assert sorted(o["guid"] for o in got["observations"]) == sorted([vid, *signals])
    assert [c["guid"] for c in got["conditions"]] == [cid]
    (p,) = got["patients"]
    assert (p["guid"], p["gender"], p["birth_year"]) == (patient, "female", 1961)
    (v,) = [o for o in got["observations"] if o["guid"] == vid]
    assert v["fhir"]["valueQuantity"] == {"value": 72.0, "unit": "/min"}
    text = r.get_data(as_text=True)
    assert "SECRET" not in text and "valueString" not in text and nid not in text


def synthetic_run(row):
    return next(t["display"] for t in row.meta_tag
                if t["system"] == "https://cdr.pdhc.se/CodeSystem/sim")


@pytest.mark.parametrize("markers", [{}, LOINC_ONLY, CATEGORY_ONLY])
def test_any_marker_of_a_note_keeps_it_out_of_the_mirror(client, allow, markers):
    allow(RUN)
    nid = push(client, RUN, note(text=NOTE_TEXT, **markers))
    assert manifest(client) == [] and fetched(client, [nid]) == []


def test_the_mirrors_other_rules_hold_for_a_named_run(client, allow):
    allow(RUN)
    ids = [push(client, RUN, vital(uuid.uuid4())) for _ in range(4)]
    assert manifest(client) == sorted(ids)
    for guid, (column, value) in zip(ids, [
            ("status", "entered-in-error"), ("review_status", "pending"),
            ("data_origin", "patient_generated"), ("patient_guid", None)]):
        setattr(db.session.get(Obs, guid), column, value)
    db.session.commit()
    assert manifest(client) == [] and fetched(client, ids) == []


def test_real_rows_are_the_same_with_and_without_the_setting(client, allow):
    fhir = note()
    assert ingest(client, fhir).status_code == 202
    real = vital(uuid.uuid4())
    assert ingest(client, real).status_code == 202
    assert nx.extract_pending_notes()[CREATED] == 6
    before = manifest(client)
    assert len(before) == 7
    allow(RUN)
    assert manifest(client) == before and fetched(client, before) == before
    assert nx.extract_pending_notes()[CREATED] == 0


# --- which run a row belongs to ---------------------------------------------------------

def test_the_run_is_found_in_the_tag_or_in_the_context(client, allow):
    allow(RUN)
    by_tag, by_context, neither = (push(client, RUN, vital(uuid.uuid4())) for _ in range(3))
    note_by_context = push(client, RUN, note())
    for guid in (by_tag, neither):
        raw = db.session.get(Obs, guid).ingest_raw_guid
        ClinicalContext.query.filter_by(ingest_raw_guid=raw).one().sim_run_id = None
    for guid in (by_context, neither, note_by_context):
        db.session.get(Obs, guid).meta_tag = None
    db.session.commit()
    assert manifest(client) == sorted([by_tag, by_context])
    assert nx.extract_pending_notes()[CREATED] == 6


def test_a_row_that_names_two_runs_stays_out(client, allow):
    allow(RUN)
    vid, nid = push(client, RUN, vital(uuid.uuid4())), push(client, RUN, note())
    for guid in (vid, nid):
        db.session.get(Obs, guid).meta_tag = [run_tag(OTHER)]   # context says RUN
    db.session.commit()
    assert manifest(client) == [] and fetched(client, [vid]) == []
    assert nx.extract_pending_notes()["notes_scanned"] == 0


def test_a_page_of_blocked_rows_does_not_end_the_manifest(client, allow, monkeypatch):
    monkeypatch.setattr(mirror, "PAGE", 2)
    allow(RUN)
    ids = sorted(push(client, RUN, vital(uuid.uuid4())) for _ in range(5))
    for guid in ids[:4]:        # found by the query (context), refused after it
        db.session.get(Obs, guid).meta_tag = [run_tag(OTHER)]
    db.session.commit()
    assert manifest(client) == ids[4:]


# --- taken off the list again --------------------------------------------------------------

def test_off_the_list_stops_at_once_and_on_again_comes_back(client, allow):
    nid = push(client, RUN, note(text=NOTE_TEXT))
    allow(RUN)
    nx.extract_pending_notes()
    guids = sorted(r.guid for r in derived(nid).values())
    assert manifest(client) == guids
    allow("")
    assert manifest(client) == [] and fetched(client, guids) == []   # before the withdrawal
    assert nx.extract_pending_notes()["observations_withdrawn"] == 6
    assert derived(nid) == {}
    assert {synthetic_run(r) for r in derived(nid, "entered-in-error").values()} == {RUN}
    allow(RUN)
    assert nx.extract_pending_notes()[CREATED] == 6
    assert manifest(client) == guids
    assert nx.extract_pending_notes()[CREATED] == 0


# --- Cambio never ----------------------------------------------------------------------------

def test_cambio_gets_nothing_of_a_named_run(client, app, allow, monkeypatch, fake_canon):  # noqa: F811
    allow(RUN)
    assert synthetic_reason(source_service="sim.pdhc", sim_run_id=RUN)
    cohort(client, RUN)
    nx.extract_pending_notes()
    logs = CambioDeliveryLog.query.all()
    assert len(logs) == 2                       # the signals are never even logged
    assert all(e.status == "skipped" and "#1000" in e.last_error for e in logs)
    # queued some other way, the worker still skips them before contacting Cambio
    for e in logs:
        e.status, e.last_error = "pending", None
    queue_by_hand(next(iter(derived().values())).raw_json)
    assert cycle(app, monkeypatch) == (0, [])
    db.session.expire_all()
    assert {e.status for e in CambioDeliveryLog.query.all()} == {"skipped"}
