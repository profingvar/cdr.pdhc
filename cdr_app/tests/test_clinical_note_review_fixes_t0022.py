"""T-0022: Clinical Notes stay out of analysis reads, the EPS review queue and
export, and the mirror's manifest. Synthetic data only."""
from __future__ import annotations

import uuid

import pytest
from flask import g

from app import db
from app.models import DedupeRegistry, IngestRaw
from app.models.resources import ChangeFeed, live_model
from app.services import clinical_note as cn
from app.services import review as rv
from tests.test_clinical_note_t0013 import (
    CATEGORY_ONLY, GATEWAY, LOINC_ONLY, SIM, ingest, note)
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate  # noqa: F401

UNIT = "aaaaaaaa-0000-4000-8000-00000000000a"
CTX = {"patient_org_guid": UNIT}
PATIENT_REPORTED = {"data_origin": "patient_generated", "review_required": True}
Obs = live_model("Observation")

SERVICE_KEYS = {"analyse.pdhc": ("ANALYSE_PDHC_SERVICE_KEY", "k-analyse"),
                "dashboard.pdhc": ("DASHBOARD_PDHC_SERVICE_KEY", "k-dash"),
                "record.pdhc": ("RECORD_PDHC_SERVICE_KEY", "k-record")}


def _service(name):
    return {"X-Source-Service": name, "X-Service-Key": SERVICE_KEYS[name][1]}


#: X-Aff-Role / X-Is-Admin: conftest's shim for a logged-in person's blob.
WITHHELD = {"analyse": _service("analyse.pdhc"),
            "researcher": {"X-Aff-Role": "researcher", "X-Aff-Org": UNIT},
            "clinician": {"X-Aff-Role": "doctor", "X-Aff-Org": UNIT}}
ALLOWED = {"dashboard": _service("dashboard.pdhc"),
           "record": _service("record.pdhc"),
           "su-admin": {"X-Is-Admin": "1"}}


@pytest.fixture(autouse=True)
def _keys(app, monkeypatch):
    for config_key, value in SERVICE_KEYS.values():
        monkeypatch.setitem(app.config, config_key, value)


@pytest.fixture
def read(client):
    def _read(path, headers):
        # The suite's outer app context keeps `g` between requests; a real
        # request starts with an empty one.
        for name in ("source_service", "access_blob"):
            g.pop(name, None)
        return client.get(f"/api/v1/fhir/{path}", headers=headers)
    return _read


def _for(patient, fhir):
    return {**fhir, "subject": {"reference": f"Patient/{patient}"}}


def _lab(patient):
    return _for(patient, note(
        header=None, category=None, valueString=None, basedOn=None,
        code={"coding": [{"system": "http://loinc.org", "code": "4548-4"}]},
        valueQuantity={"value": 6.4, "unit": "%"}))


def _ids(response):
    assert response.status_code == 200, response.get_json()
    return {e["resource"]["id"] for e in response.get_json()["entry"]}


@pytest.fixture
def stored(client, fake_canon):  # noqa: F811
    """A patient with one lab value and one note that has two versions."""
    pid = str(uuid.uuid4())
    r = client.post("/api/v1/fhir/Patient", headers={**SIM, "X-Org-Guid": UNIT},
                    json={"resourceType": "Patient", "id": pid,
                          "identifier": [{"system": "urn:test", "value": pid}]})
    assert r.status_code == 201, r.get_json()
    db.session.get(live_model("Patient"), pid).patient_org_guid = UNIT
    db.session.commit()
    n, lab = _for(pid, note(text="SECRETTEXT", header="SECRETHEADER")), _lab(pid)
    for f in (n, {**n, "status": "corrected", "valueString": "SECRETTEXT 2"}, lab):
        assert ingest(client, f, clinical_context=CTX).status_code == 202
    return pid, n["id"], lab["id"]


# --- Finding 1: every read in fhir_read ------------------------------------------------

@pytest.mark.parametrize("who", WITHHELD)
def test_no_read_gives_an_analysis_caller_a_note(read, stored, who):
    pid, nid, lid = stored
    h = WITHHELD[who]
    for path in (f"Observation/{nid}", f"Observation/{nid}/_history",
                 f"Observation/{nid}/_history/1", f"Observation/{nid}/_history/2"):
        r = read(path, h)
        assert r.status_code == 404 and "SECRET" not in r.get_data(as_text=True), path
    for path, expected in (
            ("Observation", {lid}), (f"Observation?patient={pid}", {lid}),
            (f"Observation?_id={nid}", set()),
            (f"Observation?code=urn:pdhc:concept|{cn.CONCEPT_GUID}", set()),
            ("Patient?_revinclude=Observation:patient", {pid, lid}),
            (f"Patient?_has:Observation:patient:code={cn.CONCEPT_GUID}", set()),
            ("Patient?_has:Observation:patient:code=4548-4", {pid}),
            (f"Patient/{pid}/$everything", {pid, lid})):
        r = read(path, h)
        assert _ids(r) == expected, path
        assert "SECRET" not in r.get_data(as_text=True)
    counts = read("Observation?_pdhc_counts=patient,code", h).get_json()["counts"]
    assert [(c["code"], c["n"]) for c in counts] == [("http://loinc.org/4548-4", 1)]
    # the lab value is still readable, one by one too
    for path in (f"Observation/{lid}", f"Observation/{lid}/_history",
                 f"Observation/{lid}/_history/1"):
        assert read(path, h).status_code == 200


@pytest.mark.parametrize("who", ALLOWED)
def test_care_services_and_the_administrator_read_notes_as_before(read, stored, who):
    pid, nid, lid = stored
    h = ALLOWED[who]
    assert read(f"Observation/{nid}", h).get_json()["valueString"] == "SECRETTEXT 2"
    assert read(f"Observation/{nid}/_history", h).get_json()["total"] == 2
    assert read(f"Observation/{nid}/_history/1", h).get_json()["valueString"] == "SECRETTEXT"
    assert _ids(read("Observation", h)) == {nid, lid}
    assert _ids(read("Patient?_revinclude=Observation:patient", h)) == {pid, nid, lid}
    assert _ids(read(f"Patient?_has:Observation:patient:code={cn.CONCEPT_GUID}", h)) == {pid}
    assert _ids(read(f"Patient/{pid}/$everything", h)) == {pid, nid, lid}


def test_a_note_does_not_use_up_the_page(client, read):
    """Filtered in SQL: with _count=1 the newest row is a note, and the caller
    still gets the lab value rather than an empty page."""
    pid = str(uuid.uuid4())
    lab = {**_lab(pid), "effectiveDateTime": "2026-01-01T08:00:00+00:00"}
    for f in (lab, _for(pid, note())):
        assert ingest(client, f, clinical_context=CTX).status_code == 202
    assert _ids(read("Observation?_count=1", WITHHELD["analyse"])) == {lab["id"]}


def test_the_feed_does_not_tell_an_analysis_caller_about_a_note(read, stored):
    _, nid, lid = stored
    def guids(who):
        return {e["resource_guid"] for e in read(
            "events?resource_type=Observation", who).get_json()["events"]}
    assert guids(WITHHELD["analyse"]) == {lid}
    assert guids(ALLOWED["dashboard"]) == {nid, lid}


UPPER = {"code": {"coding": [{"system": "urn:other", "code": cn.CONCEPT_GUID.upper()}]},
         "category": None}
TERMBANK = {"code": {"coding": [{"system": "https://termbank.pdhc.se/CodeSystem/loinc",
                                 "code": "34109-9"}]}, "category": None}


@pytest.mark.parametrize("markers", [LOINC_ONLY, CATEGORY_ONLY, UPPER, TERMBANK])
def test_any_one_marker_is_enough(client, app, read, monkeypatch, markers):
    fhir = note(**markers)
    assert cn.may_be_clinical_note(fhir)
    assert ingest(client, fhir, clinical_context=CTX).status_code == 202
    assert read(f"Observation/{fhir['id']}", WITHHELD["analyse"]).status_code == 404
    assert _ids(read("Observation", WITHHELD["analyse"])) == set()
    assert _ids(read("Observation", ALLOWED["dashboard"])) == {fhir["id"]}
    assert _manifest(client, app, monkeypatch) == []


def test_a_row_without_code_or_that_mentions_the_code_in_text_is_kept(client, read):
    """No NULL surprise, and the text itself is never what decides."""
    bare = note(header=None, category=None, code=None)
    talk = note(text=f"34109-9 clinical-note {cn.CONCEPT_GUID}", header=None,
                category=None, code={"text": "Free answer"})
    for f in (bare, talk):
        assert ingest(client, f, clinical_context=CTX).status_code == 202
    assert _ids(read("Observation", WITHHELD["analyse"])) == {bare["id"], talk["id"]}


def test_the_condition_is_valid_postgres():
    from sqlalchemy.dialects import postgresql
    sql = str(db.select(Obs.guid).where(~cn.sql_may_be_note(Obs)).compile(
        dialect=postgresql.dialect()))
    assert "CAST((observation.raw_json -> " in sql and "NOT" in sql


# --- Finding 3: never in the EPS review queue or its export ------------------------------

@pytest.mark.parametrize("markers", [{}, LOINC_ONLY, CATEGORY_ONLY])
@pytest.mark.parametrize("nested", [True, False])
def test_a_note_cannot_be_put_up_for_review(client, markers, nested):
    fhir = note(text="SECRETTEXT", **markers)
    context = {**CTX, **PATIENT_REPORTED}
    r = ingest(client, fhir, **({"clinical_context": context} if nested else context))
    assert r.status_code == 422
    assert "clinical_note_review_not_allowed" in r.get_json()["errors"][0]
    assert "SECRET" not in r.get_data(as_text=True)
    assert db.session.get(Obs, fhir["id"]) is None
    assert (IngestRaw.query.count() == DedupeRegistry.query.count()
            == ChangeFeed.query.count() == 0)


def test_a_patients_note_without_the_flag_and_a_reviewed_answer_are_accepted(client):
    n = note()
    assert ingest(client, n, clinical_context={
        **CTX, "data_origin": "patient_generated", "review_required": False}
    ).status_code == 202
    assert db.session.get(Obs, n["id"]).review_status is None
    answer = note(header=None, category=None, code={"text": "Allergi mot"})
    assert ingest(client, answer, clinical_context={**CTX, **PATIENT_REPORTED}
                  ).status_code == 202
    assert db.session.get(Obs, answer["id"]).review_status == rv.PENDING


@pytest.mark.parametrize("markers", [{}, LOINC_ONLY, CATEGORY_ONLY])
def test_a_note_marked_as_an_endorsement_is_not_exported(client, app, monkeypatch, markers):
    """Written behind the ingest's back: the export must hold on its own."""
    pid = str(uuid.uuid4())
    n = _for(pid, note(text="SECRETTEXT", **markers))
    answer = _for(pid, note(header=None, category=None, code={"text": "Allergi mot"}))
    for f in (n, answer):
        assert ingest(client, f).status_code == 202
        db.session.get(Obs, f["id"]).endorses_guid = str(uuid.uuid4())
    db.session.commit()
    for patient in (pid, None):
        assert [r["guid"] for r in rv.export_endorsements(patient)] == [answer["id"]]


# --- Finding 6: not in the mirror's manifest ----------------------------------------------

MIRROR = {"X-Source-Service": "mirror.pdhc", "X-Service-Key": "s-key"}


def _manifest(client, app, monkeypatch):
    monkeypatch.setitem(app.config, "MIRROR_SOURCE_KEY", "s-key")
    r = client.get("/api/v1/mirror/source/manifest", headers=MIRROR)
    assert r.status_code == 200
    return [i["guid"] for i in r.get_json()["items"]]


def test_the_mirror_is_offered_the_lab_value_and_not_the_note(
        client, app, monkeypatch, stored):
    pid, nid, lid = stored
    alone = note()                          # a patient with nothing but a note
    assert ingest(client, alone).status_code == 202
    assert _manifest(client, app, monkeypatch) == [lid]
    r = client.post("/api/v1/mirror/source/fetch", headers=MIRROR,
                    json={"observations": [nid, lid, alone["id"]]})
    assert [o["guid"] for o in r.get_json()["observations"]] == [lid]
    assert "SECRET" not in r.get_data(as_text=True)


@pytest.mark.parametrize("markers", [{}, LOINC_ONLY, CATEGORY_ONLY])
def test_without_free_text_still_strips_a_note(markers):
    """Defence in depth: the source door no longer lists one."""
    fhir = note(header="SECRETHEADER", **markers)
    fhir["code"].setdefault("coding", [{"system": "x", "code": "y"}])
    fhir["code"]["coding"][0]["display"] = "SECRETDISPLAY"
    if fhir.get("category"):
        fhir["category"][0]["text"] = "SECRETCATEGORY"
    out = cn.without_free_text(fhir)
    assert "SECRET" not in str({k: out.get(k) for k in ("code", "category")})
    assert cn.may_be_clinical_note(out)
