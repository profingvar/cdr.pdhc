"""T-0013: Clinical Note v1.0 in cdr1. Synthetic data only."""
from __future__ import annotations

import copy
import importlib.util
import json
import pathlib
import shutil
import subprocess
import uuid

import pytest

from app import db
from app.models import DedupeRegistry, IngestRaw
from app.models.resources import ChangeFeed, history_model, live_model
from app.services import clinical_note as cn
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate, clinical_app  # noqa: F401

GATEWAY = {"X-Source-Service": "gateway.pdhc", "X-Service-Key": "test-gateway-key"}
SIM = {"X-Source-Service": "sim.pdhc", "X-Service-Key": "test-sim-key"}
DASH = {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": "test-dash-1044",
        "X-Access-Purpose": "care-delivery", "X-Is-Admin": "1",
        "X-Admin-Read-Reason": "test"}
ADMIN = {"X-Is-Admin": "1"}
ORG = "cccccccc-0000-4000-8000-00000000000c"
AUTHOR = "d0c70000-0000-4000-8000-000000000013"
AUTHOR_ORG = "eeeeeeee-0000-4000-8000-00000000000e"
PLAN = "ca4e0000-0000-4000-8000-000000000013"
XSS = "<script>alert(1)</script><img src=x onerror='alert(2)'>\"&"
Obs = live_model("Observation")

CODINGS = {
    "concept": {"system": "https://plan.pdhc.se/concepts", "code": cn.CONCEPT_GUID},
    "loinc": {"system": "http://loinc.org", "code": "34109-9"},
}


def note(text="Patient is well.", header="Phone call", origin="spontaneous", **extra):
    fhir = {
        "resourceType": "Observation", "id": str(uuid.uuid4()), "status": "final",
        "category": [{"coding": [{
            "system": "http://terminology.hl7.org/CodeSystem/observation-category",
            "code": "clinical-note"}]}],
        "code": {"coding": [
            {"system": "urn:pdhc:concept", "code": cn.CONCEPT_GUID,
             "display": "Clinical Note"},
            {**CODINGS["concept"], "display": "Clinical Note"},
            {**CODINGS["loinc"], "display": "Note"}],
            "text": header or "Clinical Note"},
        "subject": {"reference": f"Patient/{uuid.uuid4()}"},
        "effectiveDateTime": "2026-12-30T08:00:00+00:00",
        "basedOn": [{"reference": f"CarePlan/{PLAN}"}],
        "performer": [
            {"type": "Organization", "identifier": {"value": ORG}},
            {"reference": f"Practitioner/{AUTHOR}", "display": "Dr Test"}],
        "extension": [
            {"url": cn.EXT_ORIGIN, "valueCode": origin},
            {"url": cn.EXT_AUTHOR_ORG,
             "valueReference": {"reference": f"Organization/{AUTHOR_ORG}"}}],
        "valueString": text}
    if header is not None:
        fhir["extension"].append({"url": cn.EXT_HEADER, "valueString": header})
    fhir.update(extra)
    return {k: v for k, v in fhir.items() if v is not None}


def ingest(client, fhir, **body):
    return client.post("/api/v1/ingest", headers=GATEWAY, json={
        "patient_guid": fhir["subject"]["reference"].split("/")[1],
        "source_type": "fhir", "fhir_resource": fhir, **body})


def row(guid):
    db.session.expire_all()
    return db.session.get(Obs, guid)


# --- what counts as a note ------------------------------------------------------

@pytest.mark.parametrize("fhir", [
    {"code": {"coding": [CODINGS["concept"]]}},
    {"code": {"coding": [{"system": "urn:pdhc:concept",
                          "code": cn.CONCEPT_GUID.upper()}]}},
])
def test_the_concept_makes_it_a_note(client, fhir):
    fhir = {"resourceType": "Observation", "id": str(uuid.uuid4()),
            "subject": {"reference": f"Patient/{uuid.uuid4()}"}, **fhir}
    assert cn.is_clinical_note(fhir)
    r = ingest(client, fhir)                              # and it has no text
    assert r.status_code == 422 and "clinical_note_empty" in r.get_json()["errors"][0]


LOINC_ONLY = {"code": {"coding": [CODINGS["loinc"]], "text": "SECRETHEADER"},
              "category": None}
CATEGORY_ONLY = {"code": {"text": "SECRETHEADER"}}


@pytest.mark.parametrize("markers", [LOINC_ONLY, CATEGORY_ONLY])
def test_loinc_or_category_alone_is_not_a_note_but_its_text_is_guarded(
        client, app, monkeypatch, markers):
    fhir = note(text="SECRETTEXT" * 60, basedOn=None, **markers)
    assert not cn.is_clinical_note(fhir) and cn.may_be_clinical_note(fhir)
    # identity: stored as any observation (no CarePlan needed), not listed as a note
    assert ingest(client, fhir).status_code == 202
    (i,) = client.get("/api/v1/recent-observations", headers=ADMIN).get_json()["items"]
    assert i["clinical_note"] is None and i["display"] != "Clinical Note"
    # privacy: the mirror's source door sends no text or header
    monkeypatch.setitem(app.config, "MIRROR_SOURCE_KEY", "s-key")
    r = client.post("/api/v1/mirror/source/fetch", json={"observations": [fhir["id"]]},
                    headers={"X-Source-Service": "mirror.pdhc", "X-Service-Key": "s-key"})
    assert len(r.get_json()["observations"]) == 1
    assert "SECRET" not in r.get_data(as_text=True)


@pytest.mark.parametrize("fhir", [
    None, [], "x", {}, {"code": "x"}, {"code": {"coding": None}},
    {"code": {"coding": ["x"]}, "category": "x"}, {"category": [{"coding": {}}]},
    {"code": {"coding": [{"system": "http://snomed.info/sct", "code": "34109-9"}]}},
    # LOINC's consult note is a real document type, not a PDHC note.
    {"code": {"coding": [{"system": "http://loinc.org", "code": "11488-4"}]}},
    {"resourceType": "Condition", "code": {"coding": [CODINGS["loinc"]]}},
])
def test_other_and_malformed_bodies_are_not_notes(fhir):
    assert cn.is_clinical_note(fhir) is False
    assert cn.may_be_clinical_note(fhir) is False
    assert cn.check(fhir) == (fhir, None) and cn.describe(fhir) is None


def test_an_ordinary_text_answer_is_not_limited(client):
    fhir = note(text="", header=None, category=None, code={"text": "Free answer"})
    assert ingest(client, fhir).status_code == 202


# --- the limits, at both write doors ----------------------------------------------

@pytest.fixture(params=["ingest", "fhir"])
def write(request, client, fake_canon):  # noqa: F811
    if request.param == "ingest":
        return lambda fhir: (ingest(client, fhir), 202)
    return lambda fhir: (client.post("/api/v1/fhir/Observation", json=fhir,
                                     headers={**SIM, "X-Org-Guid": ORG}), 201)


@pytest.mark.parametrize("text", ["a" * 1024, "å" * 1024, "🩺" * 1024,
                                  "  " + "a" * 1024 + "\n"])
def test_1024_characters_are_accepted_and_stored_whole(write, text):
    fhir = note(text=text)
    r, ok = write(fhir)
    assert r.status_code == ok, r.get_json()
    stored = row(fhir["id"])
    assert stored.value_string == stored.raw_json["valueString"] == text.strip()
    assert len(stored.value_string) == 1024 and stored.status == "final"


@pytest.mark.parametrize("change, code", [
    ({"valueString": "a" * 1025}, "clinical_note_too_long"),
    ({"valueString": "🩺" * 1025}, "clinical_note_too_long"),
    ({"valueString": ""}, "clinical_note_empty"),
    ({"valueString": " \n\t "}, "clinical_note_empty"),
    ({"valueString": None}, "clinical_note_empty"),
    ({"valueString": 7}, "clinical_note_empty"),
    ({"valueString": "a\x00b"}, "clinical_note_invalid_text"),
    ({"header": "h" * 121}, "clinical_note_header_invalid"),
    ({"header": "  "}, "clinical_note_header_invalid"),
    ({"header": None, "code": {"coding": [CODINGS["concept"]], "text": "h" * 121}},
     "clinical_note_header_invalid"),
    ({"status": "preliminary"}, "clinical_note_status_invalid"),
    ({"basedOn": None}, "clinical_note_care_plan_missing"),
    ({"basedOn": [{"reference": "ServiceRequest/" + PLAN}]},
     "clinical_note_care_plan_missing"),
    ({"basedOn": [{"reference": "CarePlan/x"}]}, "clinical_note_care_plan_missing"),
])
def test_a_note_outside_the_limits_is_422_and_leaves_nothing(write, change, code):
    fhir = note(**change)
    r, _ = write(fhir)
    assert r.status_code == 422 and code in json.dumps(r.get_json())
    assert row(fhir["id"]) is None
    assert ChangeFeed.query.count() == IngestRaw.query.count() == 0
    assert DedupeRegistry.query.count() == 0


def test_a_refusal_never_repeats_the_text_or_header(write):
    for fhir in (note(text="SECRET " * 200), note(header="SECRET " * 20)):
        r, _ = write(fhir)
        assert r.status_code == 422 and "SECRET" not in r.get_data(as_text=True)


def test_a_header_of_120_is_accepted_and_trimmed(write):
    fhir = note(header=" " + "h" * 120 + " ")
    r, ok = write(fhir)
    assert r.status_code == ok
    raw = row(fhir["id"]).raw_json
    assert raw["code"]["text"] == cn.describe(raw)["header"] == "h" * 120


def test_no_status_is_stored_as_final(write):
    fhir = note(status=None)
    r, ok = write(fhir)
    assert r.status_code == ok
    stored = row(fhir["id"])
    assert stored.status == stored.raw_json["status"] == "final"


def test_a_note_without_an_id_is_refused_on_ingest(client):
    r = ingest(client, note(id=None))
    assert r.status_code == 422 and "clinical_note_id_required" in r.get_json()["errors"][0]


def test_in_a_batch_only_the_bad_note_is_rejected(client):
    items = [{"patient_guid": str(uuid.uuid4()), "fhir_resource": f}
             for f in (note(), note(text="a" * 1025))]
    d = client.post("/api/v1/ingest/batch", headers=GATEWAY, json=items).get_json()
    assert [e["status"] for e in d["entries"]] == ["accepted", "rejected"]


def test_put_and_a_transaction_bundle_check_the_note_too(client, fake_canon):  # noqa: F811
    good, bad = note(), note(text="a" * 1025)
    assert client.put(f"/api/v1/fhir/Observation/{bad['id']}", json=bad,
                      headers=SIM).status_code == 422
    r = client.post("/api/v1/fhir/Bundle", headers=SIM, json={
        "resourceType": "Bundle", "type": "transaction",
        "entry": [{"resource": good}, {"resource": bad}]})
    assert r.status_code == 422 and row(good["id"]) is None


# --- CarePlan and the change feed ---------------------------------------------------

@pytest.mark.parametrize("origin", cn.ORIGINS)
def test_a_note_reaches_the_feed_as_final_with_its_careplan(write, client, origin):
    fhir = note(text="SECRETTEXT", header="SECRETHEADER", origin=origin)
    r, ok = write(fhir)
    assert r.status_code == ok
    stored = row(fhir["id"])
    assert stored.care_plan_guid == PLAN
    assert stored.raw_json["basedOn"] == fhir["basedOn"]
    r = client.get("/api/v1/fhir/events?resource_type=Observation", headers=ADMIN)
    (e,) = r.get_json()["events"]
    assert (e["event_type"], e["resource_guid"], e["version_id"], e["status"],
            e["care_plan_guid"], e["org_guid"]) == (
        "create", fhir["id"], 1, "final", PLAN, ORG)
    assert "SECRET" not in r.get_data(as_text=True)


def test_the_patients_unit_from_gateways_context_is_on_every_event(client):
    """dashboard routes the vidimering task by it; org_guid is the performer."""
    unit = "aaaaaaaa-0000-4000-8000-00000000000a"
    fhir = note()
    ctx = {"patient_org_guid": unit, "care_plan_guid": PLAN}
    assert ingest(client, fhir, clinical_context=ctx).status_code == 202
    later = {**fhir, "status": "corrected", "valueString": "New"}     # no context
    assert ingest(client, later).status_code == 202
    events = client.get("/api/v1/fhir/events?resource_type=Observation",
                        headers=ADMIN).get_json()["events"]
    assert [(e["version_id"], e["patient_org_guid"], e["org_guid"]) for e in events] == [
        (1, unit, ORG), (2, unit, ORG)]


def test_a_correction_is_a_new_version_and_a_withdrawal_is_possible(client):
    fhir = note()
    pid = fhir["subject"]["reference"].split("/")[1]
    assert ingest(client, fhir).status_code == 202
    for status in ("corrected", "entered-in-error"):
        later = {**copy.deepcopy(fhir), "status": status, "valueString": status}
        assert ingest(client, later).status_code == 202
    events = ChangeFeed.query.filter_by(patient_guid=pid).order_by(ChangeFeed.seq).all()
    assert [(e.event_type, e.payload_summary["status"], e.payload_summary["care_plan_guid"])
            for e in events] == [("create", "final", PLAN), ("update", "corrected", PLAN),
                                 ("update", "entered-in-error", PLAN)]


@pytest.mark.parametrize("based_on, expected", [
    ([{"reference": "ServiceRequest/" + ORG}, {"reference": "CarePlan/" + PLAN}], PLAN),
    ([{"reference": "https://request.pdhc.se/api/v1/care-plans/" + PLAN,
       "type": "CarePlan"}], PLAN),
    ([{"type": "CarePlan", "identifier": {"value": PLAN}}], PLAN),
    ([{"reference": "ServiceRequest/" + PLAN}], None),
    ([{"reference": "CarePlan/not-a-guid"}], None), ("x", None), (None, None)])
def test_the_careplan_is_read_from_basedon(based_on, expected):
    assert cn.care_plan_guid({"basedOn": based_on}) == expected


def test_the_context_careplan_wins_over_basedon(client):
    fhir, other = note(), str(uuid.uuid4())
    ingest(client, fhir, clinical_context={"care_plan_guid": other})
    assert row(fhir["id"]).care_plan_guid == other


@pytest.mark.parametrize("key", ["care_plan_guid", "careplan_guid"])
@pytest.mark.parametrize("nested", [True, False])
def test_the_careplan_may_come_from_the_context_alone(client, key, nested):
    fhir, context = note(basedOn=None), {key: PLAN}
    r = ingest(client, fhir, **({"clinical_context": context} if nested else context))
    assert r.status_code == 202, r.get_json()
    assert row(fhir["id"]).care_plan_guid == PLAN


def test_a_context_careplan_that_is_no_guid_does_not_count(client):
    bad = {"care_plan_guid": "unknown"}
    r = ingest(client, note(basedOn=None), clinical_context=bad)
    assert "clinical_note_care_plan_missing" in r.get_json()["errors"][0]
    fhir = note()
    assert ingest(client, fhir, clinical_context=bad).status_code == 202
    assert row(fhir["id"]).care_plan_guid == PLAN


def test_a_correction_must_name_the_careplan_too(client):
    fhir = note()
    assert ingest(client, fhir).status_code == 202
    later = {**fhir, "status": "corrected", "valueString": "New"}
    del later["basedOn"]
    assert ingest(client, later).status_code == 422
    assert row(fhir["id"]).version_id == 1


# --- reads --------------------------------------------------------------------------

EXPECTED = {"header": "Phone call", "origin": "scheduled",
            "author": {"type": "Practitioner", "guid": AUTHOR, "display": "Dr Test"},
            "author_org_guid": AUTHOR_ORG, "care_plan_guid": PLAN}


def test_the_operator_list_shows_the_note_and_leaves_other_rows_null(client):
    ingest(client, note(origin="scheduled", text="x" * 1024))
    ingest(client, note(header=None, category=None, code={"text": "Other"}))
    items = client.get("/api/v1/recent-observations", headers=ADMIN).get_json()["items"]
    (n,) = [i for i in items if i["clinical_note"]]
    assert len(items) == 2 and n["clinical_note"] == EXPECTED
    assert n["display"] == "Clinical Note" and n["value"] == "x" * 1024


def test_the_clinical_reads_carry_the_note(clinical_app):  # noqa: F811
    c = clinical_app.test_client()
    fhir = note(origin="scheduled")
    pid = fhir["subject"]["reference"].split("/")[1]
    assert ingest(c, fhir).status_code == 202
    (p,) = c.get(f"/api/v1/clinical/patient/{pid}/series", headers=DASH).get_json()["points"]
    assert p["clinical_note"] == EXPECTED and p["value_string"] == "Patient is well."
    d = c.get(f"/api/v1/clinical/observation/{fhir['id']}", headers=DASH).get_json()
    assert d["clinical_note"] == EXPECTED and d["status"] == "final"
    (s,) = c.get(f"/api/v1/clinical/patient/{pid}/summary", headers=DASH).get_json()["parameters"]
    assert s["display"] == "Clinical Note"


def test_missing_metadata_is_null_and_the_header_has_a_default():
    assert cn.describe({"code": {"coding": [CODINGS["concept"]]}}) == {
        "header": "Clinical Note", "origin": None, "author": None,
        "author_org_guid": None, "care_plan_guid": None}


# --- the page: the real script, run in node -------------------------------------------

def _render(client, item):
    page = client.get("/").get_data(as_text=True)
    start, end = page.index("function escapeHtml"), page.index("async function loadRecentObs")
    script = (page[start:end] + "\nprocess.stdout.write(noteRow("
              + json.dumps(item) + "));")
    return subprocess.run([shutil.which("node"), "-e", script], check=True,  # noqa: S603
                          capture_output=True, text=True, timeout=30).stdout


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")


@needs_node
@pytest.mark.parametrize("origin, tag", [("scheduled", "Scheduled"),
                                         ("spontaneous", "Spontaneous")])
def test_the_page_renders_a_note(client, origin, tag):
    ingest(client, note(origin=origin, text="å" * 1024))
    (item,) = client.get("/api/v1/recent-observations", headers=ADMIN).get_json()["items"]
    out = _render(client, item)
    for part in ("<strong>Clinical Note</strong>", "<strong>Phone call</strong>",
                 "å" * 1024, f">{tag}</span>", "Dr Test", AUTHOR_ORG[:8], PLAN):
        assert part in out


@needs_node
def test_every_value_on_the_page_is_escaped(client):
    bad = {"header": XSS, "origin": XSS, "author_org_guid": XSS, "care_plan_guid": XSS,
           "author": {"type": XSS, "guid": XSS, "display": XSS}}
    item = {"clinical_note": bad, "value": XSS, "patient_guid": XSS, "source": XSS,
            "org_guid": XSS, "received_at": XSS, "effective_at": XSS}
    for i in (item, {**item, "clinical_note": {**bad, "author": {"type": XSS}}}):
        out = _render(client, i)
        assert "<script" not in out and "<img" not in out and "onerror='" not in out
        assert "&lt;script&gt;" in out


def test_the_list_sends_notes_through_the_note_renderer(client):
    page = client.get("/").get_data(as_text=True)
    assert "if (o.clinical_note) return noteRow(o);" in page


# --- the mirror's source door, and the schema -------------------------------------------

def test_the_source_door_sends_no_text_header_or_display(client, app, monkeypatch):
    monkeypatch.setitem(app.config, "MIRROR_SOURCE_KEY", "s-key")
    fhir = note(text="SECRETTEXT", header="SECRETHEADER")
    fhir["code"]["coding"][0]["display"] = "SECRETDISPLAY"
    fhir["category"][0]["text"] = "SECRETCATEGORY"
    ingest(client, fhir)
    r = client.post("/api/v1/mirror/source/fetch", json={"observations": [fhir["id"]]},
                    headers={"X-Source-Service": "mirror.pdhc", "X-Service-Key": "s-key"})
    (sent,) = r.get_json()["observations"]
    assert cn.is_clinical_note(sent["fhir"])           # the job can still tell
    assert "SECRET" not in r.get_data(as_text=True)


def test_the_column_is_wide_enough_and_the_migration_is_the_head():
    for M in (Obs, history_model("Observation")):
        assert M.__table__.columns["value_string"].type.length == cn.MAX_TEXT
    path = (pathlib.Path(__file__).parents[1] / "migrations" / "versions"
            / "c1010a1b2c3d_clinical_note_text_width.py")
    spec = importlib.util.spec_from_file_location("m_note", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert (mod.NEW, mod.down_revision) == (cn.MAX_TEXT, "5f1c2a9d7e3b")
