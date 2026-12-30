"""T-0013: Clinical Notes in the patient extract (journalutdrag).

Through the real route with AUTH_MODE=sso, as test_patient_extract_1059.
Synthetic data only.
"""
from __future__ import annotations

import importlib.util
import json
import uuid

import pytest

from app.models import ReadAudit
from tests.test_clinical_note_t0013 import AUTHOR, AUTHOR_ORG, LOINC_ONLY, PLAN, note
from tests.test_patient_extract_1059 import (  # noqa: F401 -- fixtures
    DOCTOR, GATEWAY, JOURNAL, X, _obs_version, _section, _wipe)
from tests.test_patient_extract_origin_1072 import _RECORD_CONTRACT
from tests.test_review_1044 import (  # noqa: F401 -- fixtures
    UNIT_A, _bearer, _isolate, _sso_on)

LINES = ("Rad ett\n\nRad två: åäö <b>&\n" + "x" * 1024)[:1023] + "!"


@pytest.fixture
def pid():
    return str(uuid.uuid4())


def of(pid, **kw):
    return note(subject={"reference": f"Patient/{pid}"}, **kw)


def ingest(client, pid, fhir, **context):
    r = client.post("/api/v1/ingest", headers=GATEWAY, json={
        "patient_guid": pid, "source_type": "fhir", "fhir_resource": fhir,
        "clinical_context": {"patient_org_guid": UNIT_A, **context}})
    assert r.status_code == 202, r.get_json()


def extract(client, pid, who="nurse-a"):
    r = client.get(X(pid), headers=_bearer(who))
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def the_note(body):
    (item,) = _section(body, "clinical_notes")["items"]
    return item


def test_a_note_has_its_own_section_with_header_and_full_text(client, pid):
    fhir = of(pid, text=LINES, header="Telefonsamtal", origin="scheduled")
    assert len(LINES) == 1024
    ingest(client, pid, fhir)
    _obs_version(client, pid, str(uuid.uuid4()), "final", 6.1)
    body = extract(client, pid)
    assert [(s["key"], s["title_sv"], s["count"]) for s in body["sections"]] == [
        ("clinical_notes", "Kliniska anteckningar", 1),
        ("observations", "Observationer och svar", 1)]
    item = the_note(body)
    (v,) = item["versions"]
    assert v.pop("recorded_at") and v.pop("event_time").startswith("2026-12-30T08:00")
    assert v.pop("fhir")["valueString"] == LINES
    assert v == {
        "version": 1, "status": "final", "summary_sv": "Telefonsamtal: " + LINES,
        "author": {"guid": AUTHOR, "name": "Dr Test", "role": None,
                   "service": "gateway.pdhc"},
        "header": "Telefonsamtal", "origin": "scheduled",
        "author_org_guid": AUTHOR_ORG, "care_plan_guid": PLAN}
    item.pop("versions")
    assert item == {"resource_type": "Observation", "id": fhir["id"],
                    "current_status": "final", "data_origin": None,
                    "review_status": None}


def test_the_section_comes_after_clinical_impressions(client, pid):
    from app.api.patient_extract import SECTIONS
    keys = [k for k, _, _ in SECTIONS]
    assert keys[1:4] == ["clinical_impressions", "clinical_notes", "observations"]


def test_plans_concept_name_does_not_replace_the_header(client, pid, monkeypatch):
    import app.api.patient_extract as pe
    monkeypatch.setattr(pe, "_term", lambda row: "Clinical Note")
    ingest(client, pid, of(pid, text="Text", header="Egen rubrik"))
    (v,) = the_note(extract(client, pid))["versions"]
    assert v["summary_sv"] == "Egen rubrik: Text"


def test_a_note_from_dashboard_names_the_professional_and_the_role(client, pid):
    for author, role in ((DOCTOR, "doctor"), (AUTHOR, None)):
        fhir = of(pid, performer=[{"reference": f"Practitioner/{author}",
                                   "display": "Dr Test"}])
        r = client.post("/api/v1/record/fhir/Observation", json=fhir, headers=JOURNAL)
        assert r.status_code == 201, r.get_json()
        item = next(i for i in _section(extract(client, pid), "clinical_notes")["items"]
                    if i["id"] == fhir["id"])
        assert item["versions"][0]["author"] == {
            "guid": author, "name": "Dr Test", "role": role, "service": "dashboard.pdhc"}


def test_a_patient_written_note_keeps_its_origin(client, pid):
    fhir = of(pid, performer=[{"reference": f"Patient/{pid}", "type": "Patient",
                               "display": "Patient"}])
    ingest(client, pid, fhir, data_origin="patient_generated")
    item = the_note(extract(client, pid))
    assert (item["data_origin"], item["review_status"]) == ("patient_generated", None)
    assert item["versions"][0]["author"] == {
        "guid": pid, "name": "Patient", "role": "patient", "service": "gateway.pdhc"}


def test_a_note_that_names_no_author_names_only_the_service(client, pid):
    ingest(client, pid, of(pid, performer=None))
    assert the_note(extract(client, pid))["versions"][0]["author"] == {
        "guid": None, "name": None, "role": None, "service": "gateway.pdhc"}


def test_every_version_of_a_corrected_note_is_there(client, pid):
    fhir = of(pid, text="Första", header="Rubrik 1")
    ingest(client, pid, fhir)
    second = of(pid, id=fhir["id"], text="Andra", header="Rubrik 2", status="corrected")
    ingest(client, pid, second)
    # a later version without the concept stays in the note's section
    ingest(client, pid, {**second, "code": {"text": "Annat"}, "valueString": "Tredje"})
    body = extract(client, pid)
    item = the_note(body)
    assert [(v["version"], v["status"], v["summary_sv"]) for v in item["versions"]] == [
        (1, "final", "Rubrik 1: Första"), (2, "corrected", "Rubrik 2: Andra"),
        (3, "corrected", "Annat Tredje")]
    assert item["current_status"] == "corrected"
    assert _section(body, "observations") is None


def test_the_loinc_code_alone_stays_among_the_observations(client, pid):
    ingest(client, pid, of(pid, **LOINC_ONLY))
    body = extract(client, pid)
    assert [s["key"] for s in body["sections"]] == ["observations"]
    assert "header" not in body["sections"][0]["items"][0]["versions"][0]


def test_the_gate_holds_and_the_audit_row_has_no_note(client, pid):
    ingest(client, pid, of(pid, text="SECRETTEXT", header="SECRETHEADER"))
    r = client.get(X(pid), headers=_bearer("nurse-b"))
    assert r.status_code == 403 and "SECRET" not in r.get_data(as_text=True)
    extract(client, pid)
    rows = ReadAudit.query.filter_by(patient_guid=pid, resource_type="PatientExtract").all()
    assert sorted(a.outcome for a in rows) == ["denied", "served"]
    dump = json.dumps([{c.name: str(getattr(a, c.name)) for c in a.__table__.columns}
                       for a in rows])
    assert "SECRET" not in dump


@pytest.mark.skipif(not _RECORD_CONTRACT.is_file(), reason="record.pdhc not beside cdr.pdhc")
def test_record_pdhcs_validator_accepts_the_section(client, pid):
    spec = importlib.util.spec_from_file_location("record_contract_t0013", _RECORD_CONTRACT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fhir = of(pid, text=LINES)
    ingest(client, pid, fhir)
    ingest(client, pid, {**fhir, "status": "corrected", "valueString": "Ny"})
    assert mod.validate(extract(client, pid), patient_guid=pid, is_eps=False) == []
