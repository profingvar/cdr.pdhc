"""T-0023: coded signals derived from Clinical Notes. Synthetic data only."""
# ruff: noqa: S101 -- assert is how pytest tests
from __future__ import annotations

import json
import logging
import uuid

import pytest

from app import db
from app.api.patient_extract import build_extract
from app.models import CambioDeliveryLog, FhirResource, IngestRaw
from app.models.resources import ChangeFeed, history_model, live_model
from app.services import clinical_note as cn
from app.services import note_extractor as nx
from app.services.cambio_client import CambioClient
from app.services.cambio_exclusions import (
    NOTE_EXTRACT, excluded_reason, excluded_reason_any_version)
from tests.test_clinical_note_cambio_t0013 import cycle, lab, queue_by_hand
from tests.test_clinical_note_t0013 import (
    AUTHOR_ORG, DASH, GATEWAY, LOINC_ONLY, ORG, PLAN, SIM, ingest, note)
from tests.test_external_read import H, ORG_IN, wired  # noqa: F401
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate, clinical_app  # noqa: F401

Obs = live_model("Observation")
Hist = history_model("Observation")
MIRROR = {"X-Source-Service": "mirror.pdhc", "X-Service-Key": "s-key"}
NOTE_TEXT = "SECRETTEXT Hon är försämrad och har bröstsmärta."
CREATED = "observations_created"


def signals(text, origin=None):
    return nx.extract_signals(text, origin)


def secret_note(**extra):
    return note(text=NOTE_TEXT, header="SECRETHEADER", **extra)


def store(client, fhir, **context):
    r = ingest(client, fhir, clinical_context={"patient_org_guid": ORG_IN, **context})
    assert r.status_code == 202, r.get_json()
    return fhir["id"]


def derived(note_guid=None, status="final"):
    db.session.expire_all()
    rows = Obs.query.filter_by(source=nx.NOTE_EXTRACT_SOURCE, status=status).all()
    return {r.raw_json["code"]["coding"][0]["code"]: r for r in rows
            if note_guid is None
            or r.raw_json["derivedFrom"] == [{"reference": f"Observation/{note_guid}"}]}


# --- the rules --------------------------------------------------------------------

@pytest.mark.parametrize("concept,text", [
    (nx.WORSENING, "Patienten är försämrad sedan igår"),
    (nx.WORSENING, "Klar FÖRSÄMRING"),
    (nx.WORSENING, "Det är värre på natten"),
    (nx.WORSENING, "tilltagande trötthet"),
    (nx.WORSENING, "Ökade besvär"),
    (nx.WORSENING, "ökat\n besvär"),
    (nx.WORSENING, "Symptoms are worsening"),
    (nx.WORSENING, "Feels worse today"),
    (nx.WORSENING, "Fo\u0308rsa\u0308mring"),                   # decomposed ö, ä
    (nx.ADHERENCE, "Har glömt ta tabletterna"),
    (nx.ADHERENCE, "har slutat med metformin"),
    (nx.ADHERENCE, "Har inte tagit medicinen"),
    (nx.ADHERENCE, "Behandlingen avbrutits? Ja, avbrutit"),
    (nx.ADHERENCE, "Besväras av biverkningar"),
    (nx.ADHERENCE, "missat dos i går"),
    (nx.ADHERENCE, "One missed dose"),
    (nx.ADHERENCE, "She stopped taking it"),
    (nx.ADHERENCE, "Reports side effects"),
    (nx.ADHERENCE, "Patient is non-adherent"),
    (nx.ADHERENCE, "adherence issue"),
    (nx.FOLLOW_UP, "Återbesök om två veckor"),
    (nx.FOLLOW_UP, "Behöver uppföljning"),
    (nx.FOLLOW_UP, "Ber oss kontakta dottern"),
    (nx.FOLLOW_UP, "Vi ska ringa upp i morgon"),
    (nx.FOLLOW_UP, "hör av sig vid behov"),
    (nx.FOLLOW_UP, "Follow-up in May"),
    (nx.FOLLOW_UP, "please follow up"),
    (nx.FOLLOW_UP, "wants a callback"),
    (nx.FOLLOW_UP, "Call back tomorrow"),
    (nx.FOLLOW_UP, "re-evaluate the dose"),
    (nx.RED_FLAG, "Bröstsmärta vid ansträngning"),
    (nx.RED_FLAG, "uttalad andnöd"),
    (nx.RED_FLAG, "svårt att andas"),
    (nx.RED_FLAG, "en svimning"),
    (nx.RED_FLAG, "har svimmat"),
    (nx.RED_FLAG, "Akut!"),
    (nx.RED_FLAG, "suicidtankar"),
    (nx.RED_FLAG, "suicidal"),
    (nx.RED_FLAG, "Chest pain since noon"),
    (nx.RED_FLAG, "dyspnea"),
    (nx.RED_FLAG, "shortness of breath"),
    (nx.RED_FLAG, "syncope"),
    (nx.RED_FLAG, "fainting"),
])
def test_a_mention_is_true_and_only_for_its_own_concept(concept, text):
    got = signals(text)
    assert [c for c in nx.TERMS if got[c]] == [concept]


@pytest.mark.parametrize("text", [
    "ingen försämring", "Ingen tydlig försämring", "inte värre", "Ej tilltagande",
    "utan ökade besvär", "not worse", "no worsening", "isn't worse", "isn\u2019t worse",
    "inga biverkningar", "Har inte glömt ta tabletterna", "har inte slutat med dem",
    "no side effects", "No missed doses", "denies side effects", "no adherence issues",
    "inget återbesök", "ingen uppföljning", "no follow-up", "no follow up needed",
    "behöver inte kontakta oss",
    "ingen bröstsmärta", "ej andnöd", "no chest pain", "denies dyspnea",
    "förnekar bröstsmärta", "ingen bröstsmärta eller andnöd",
    "without shortness of breath", "inte akut",
])
def test_a_negated_mention_is_false(text):
    got = signals(text)
    assert not any(got[c] for c in nx.TERMS)
    assert all(got[c] is False for c in nx.TERMS)


@pytest.mark.parametrize("concept,text", [
    # four words back is outside the window
    (nx.WORSENING, "inte alls så mycket värre"),
    # so the last item of a longer list counts: a known limit of the ruleset
    (nx.RED_FLAG, "ingen feber, bröstsmärta eller andnöd"),
    # a new sentence, line, or "men"/"but" ends the negation
    (nx.WORSENING, "Ingen feber. Försämring sedan igår"),
    (nx.WORSENING, "Ingen feber\nFörsämring"),
    (nx.WORSENING, "ingen feber men försämrad"),
    (nx.RED_FLAG, "no fever but chest pain"),
    # one mention that stands is enough
    (nx.RED_FLAG, "Ingen andnöd i vila. I går kväll dock andnöd."),
])
def test_the_negation_window_has_an_end(concept, text):
    assert signals(text)[concept] is True


@pytest.mark.parametrize("text", [
    "Patienten mår bra.", "Patient is well.", "subakut förlopp", "Worsestershire",
    "kontaktallergi", "ändakuten"])
def test_part_of_another_word_is_not_a_mention(text):
    assert not any(signals(text)[c] for c in nx.TERMS)


@pytest.mark.parametrize("n,bucket", [
    (1, "short"), (100, "short"), (101, "medium"), (400, "medium"),
    (401, "long"), (1024, "long")])
def test_length_bucket(n, bucket):
    assert signals("å" * n)[nx.LENGTH_BUCKET] == bucket
    assert signals("  " + "å" * n + "\n")[nx.LENGTH_BUCKET] == bucket


@pytest.mark.parametrize("origin,expected", [
    ("scheduled", "scheduled"), ("spontaneous", "spontaneous"),
    (None, "spontaneous"), ("SECRET", "spontaneous")])
def test_origin_type(origin, expected):
    assert signals("x", origin)[nx.ORIGIN_TYPE] == expected


def test_the_result_is_all_six_and_reproducible():
    first = signals(NOTE_TEXT, "scheduled")
    assert list(first) == [f"00000000-0000-4000-8000-00000000c20{n}" for n in range(1, 7)]
    assert all(signals(NOTE_TEXT, "scheduled") == first for _ in range(20))
    for blank in ("", "  \n", None):
        with pytest.raises(ValueError):
            signals(blank)


# --- the stored rows ---------------------------------------------------------------

def test_the_derived_rows(client):
    fhir = secret_note(origin="scheduled")
    nid = store(client, fhir)
    assert nx.extract_pending_notes() == {
        "notes_scanned": 1, CREATED: 6, "observations_skipped_existing": 0,
        "observations_withdrawn": 0, "dry_run": False}
    source, rows = db.session.get(Obs, nid), derived(nid)
    assert sorted(rows) == list(cn.NOTE_EXTRACT_CONCEPTS)
    values = {}
    for concept, r in rows.items():
        body = r.raw_json
        assert (r.source, r.data_origin, r.review_status, r.status) == (
            "cdr.pdhc/note_extract", None, None, "final")
        assert (r.patient_guid, r.org_guid, r.patient_org_guid, r.care_plan_guid,
                r.effective_at) == (source.patient_guid, source.org_guid, ORG_IN,
                                    PLAN, source.effective_at)
        assert r.org_guid == ORG
        assert r.code_canonical == f"urn:pdhc:concept/{concept}"
        assert r.value_string is None
        assert r.source_request_id == nx.dedupe_key(nid, 1, concept)
        assert body["code"] == {"coding": [{
            "system": "https://plan.pdhc.se/concepts", "code": concept,
            "display": cn.NOTE_EXTRACT_CONCEPTS[concept]}]}
        assert body["subject"] == {"reference": f"Patient/{source.patient_guid}"}
        assert body["effectiveDateTime"] == fhir["effectiveDateTime"]
        assert body["basedOn"] == [{"reference": f"CarePlan/{PLAN}"}]
        assert {"system": "urn:pdhc:tag:derived", "code": "note-extract-v1"} in body["meta"]["tag"]
        assert body["extension"] == [
            {"url": "urn:pdhc:fhir:extension:extractor-version",
             "valueString": "deterministic-v1.0.0"},
            {"url": cn.EXT_AUTHOR_ORG,
             "valueReference": {"reference": f"Organization/{AUTHOR_ORG}"}}]
        assert "valueString" not in body and "category" not in body
        assert cn.is_note_extract(body) and not cn.may_be_clinical_note(body)
        values[concept] = body.get("valueBoolean", (
            body.get("valueCodeableConcept") or {}).get("coding"))
    system = "https://plan.pdhc.se/api/v1/lookup/values"
    assert values == {
        nx.WORSENING: True, nx.ADHERENCE: False, nx.FOLLOW_UP: False, nx.RED_FLAG: True,
        nx.LENGTH_BUCKET: [{"system": system, "code": "short", "display": "short"}],
        nx.ORIGIN_TYPE: [{"system": system, "code": "scheduled", "display": "scheduled"}]}


def test_no_text_or_header_in_rows_feed_or_logs(client, caplog):
    caplog.set_level(logging.DEBUG)
    nid = store(client, secret_note(subject={
        "reference": f"Patient/{uuid.uuid4()}", "display": "SECRETNAME"}))
    caplog.clear()
    result = nx.extract_pending_notes()
    dump = json.dumps([[r.raw_json, r.meta_tag] for r in derived(nid).values()])
    feed = [e for e in ChangeFeed.query.all() if e.resource_guid != nid]
    assert len(feed) == 6
    for text in (dump, str([e.payload_summary for e in feed]), caplog.text, str(result)):
        assert "SECRET" not in text and "bröstsmärta" not in text
    assert cn.EXT_HEADER not in dump
    # what dashboard's vidimering sync skips on
    assert {e.payload_summary["source"] for e in feed} == {"cdr.pdhc/note_extract"}


def test_a_note_without_optional_parts(client):
    nid = store(client, note(extension=None, effectiveDateTime=None))
    nx.extract_pending_notes()
    body = derived(nid)[nx.ORIGIN_TYPE].raw_json
    assert body["valueCodeableConcept"]["coding"][0]["code"] == "spontaneous"
    assert "effectiveDateTime" not in body                  # never invented
    assert len(body["extension"]) == 1


# --- idempotency and versions ---------------------------------------------------------

def test_the_second_run_creates_nothing(client):
    nid = store(client, note())
    assert nx.extract_pending_notes()[CREATED] == 6
    before = {r.guid: (r.version_id, r.updated_at) for r in derived(nid).values()}
    again = nx.extract_pending_notes()
    assert (again[CREATED], again["observations_skipped_existing"]) == (0, 6)
    assert {r.guid: (r.version_id, r.updated_at) for r in derived(nid).values()} == before
    assert Hist.query.count() == 0


def test_only_what_is_missing_is_created(client):
    nid = store(client, note())
    nx.extract_pending_notes()
    db.session.delete(derived(nid)[nx.RED_FLAG])
    db.session.commit()
    again = nx.extract_pending_notes()
    assert (again[CREATED], again["observations_skipped_existing"]) == (1, 5)
    assert len(derived(nid)) == 6


def test_two_equal_notes_at_the_same_time_are_two_facts(client):
    pid = f"Patient/{uuid.uuid4()}"
    ids = [store(client, note(subject={"reference": pid})) for _ in range(2)]
    assert nx.extract_pending_notes()[CREATED] == 12
    assert [len(derived(i)) for i in ids] == [6, 6]


def test_a_correction_replaces_the_signals_of_the_old_version(client):
    fhir = note(text="Mår bra")
    nid = store(client, fhir)
    nx.extract_pending_notes()
    old = {r.guid for r in derived(nid).values()}
    store(client, {**fhir, "status": "corrected", "valueString": "Hon är försämrad"})
    run = nx.extract_pending_notes()
    assert (run[CREATED], run["observations_withdrawn"]) == (6, 6)
    new = derived(nid)
    assert new[nx.WORSENING].raw_json["valueBoolean"] is True
    assert {r.guid for r in derived(nid, "entered-in-error").values()} == old
    run = nx.extract_pending_notes()
    assert (run[CREATED], run["observations_withdrawn"]) == (0, 0)


def test_a_withdrawn_note_takes_its_signals_with_it(client, app, monkeypatch):
    fhir = note()
    nid = store(client, fhir)
    nx.extract_pending_notes()
    assert len(manifest(client, app, monkeypatch)) == 6
    store(client, {**fhir, "status": "entered-in-error"})
    assert nx.extract_pending_notes(dry_run=True)["observations_withdrawn"] == 6
    assert len(derived(nid)) == 6                           # the dry run did nothing
    run = nx.extract_pending_notes()
    assert (run["notes_scanned"], run[CREATED], run["observations_withdrawn"]) == (0, 0, 6)
    assert derived(nid) == {}
    assert manifest(client, app, monkeypatch) == []


def test_a_new_ruleset_extracts_again(client, monkeypatch):
    nid = store(client, note())
    nx.extract_pending_notes()
    monkeypatch.setattr(nx, "RULESET_VERSION", "deterministic-v9")
    run = nx.extract_pending_notes()
    assert (run[CREATED], run["observations_withdrawn"]) == (6, 6)
    assert len(derived(nid)) == 6


def test_limit_works_through_a_backlog(client):
    for _ in range(3):
        store(client, note())
    assert [nx.extract_pending_notes(limit=2)[CREATED] for _ in range(3)] == [12, 6, 0]


def test_an_overlapping_run_is_not_an_error(client, monkeypatch):
    """The other run stores the rows after this one has listed what is missing."""
    nid = store(client, note())
    real = nx.write_resource

    def raced(*a, **kw):
        monkeypatch.setattr(nx, "write_resource", real)
        raise nx.IntegrityError("insert", {}, Exception("duplicate key"))
    monkeypatch.setattr(nx, "write_resource", raced)
    assert nx.extract_pending_notes()[CREATED] == 0
    assert nx.extract_pending_notes()[CREATED] == 6
    assert len(derived(nid)) == 6


def test_a_note_stored_without_text_does_not_stop_the_run(client):
    bad, good = store(client, note()), store(client, note())
    row = db.session.get(Obs, bad)
    row.raw_json = {k: v for k, v in row.raw_json.items() if k != "valueString"}
    db.session.commit()
    assert nx.extract_pending_notes()[CREATED] == 6
    assert derived(bad) == {} and len(derived(good)) == 6


# --- which notes ---------------------------------------------------------------------------

def test_only_active_real_clinical_notes_are_read(client, fake_canon):  # noqa: F811
    store(client, note(status="entered-in-error"))
    store(client, note(**LOINC_ONLY))                        # identity is the concept
    store(client, note(), sim_run_id="run-1")                # simulated, by context
    store(client, note(), source_service="sim.pdhc")         # simulated, by origin
    r = client.post("/api/v1/fhir/Observation", json=note(), headers=SIM)
    assert r.status_code == 201                              # simulated, by producer
    orphan, cancelled = store(client, note()), store(client, note())
    db.session.get(Obs, orphan).patient_guid = None
    db.session.get(Obs, cancelled).status = "cancelled"
    db.session.commit()
    run = nx.extract_pending_notes()
    assert (run["notes_scanned"], run[CREATED]) == (0, 0)
    assert derived() == {}


# --- the mirror --------------------------------------------------------------------------------

def manifest(client, app, monkeypatch):
    monkeypatch.setitem(app.config, "MIRROR_SOURCE_KEY", "s-key")
    r = client.get("/api/v1/mirror/source/manifest", headers=MIRROR)
    assert r.status_code == 200
    return [i["guid"] for i in r.get_json()["items"]]


def test_the_mirror_gets_the_signals_and_not_the_note(client, app, monkeypatch):
    nid = store(client, secret_note())
    assert manifest(client, app, monkeypatch) == []
    nx.extract_pending_notes()
    rows = derived(nid)
    guids = sorted(r.guid for r in rows.values())
    assert manifest(client, app, monkeypatch) == guids
    r = client.post("/api/v1/mirror/source/fetch", headers=MIRROR,
                    json={"observations": [nid, *guids]})
    text = r.get_data(as_text=True)
    assert "SECRET" not in text and "valueString" not in text and nid not in text
    got = {o["guid"]: o for o in r.get_json()["observations"]}
    assert sorted(got) == guids
    for concept, row in rows.items():
        o = got[row.guid]
        assert o["code_canonical"] == f"urn:pdhc:concept/{concept}"
        value = "valueCodeableConcept" if concept in (
            nx.LENGTH_BUCKET, nx.ORIGIN_TYPE) else "valueBoolean"
        assert set(o["fhir"]) == {"status", "code", value}
        assert o["fhir"][value] == row.raw_json[value]       # False is sent, not dropped


# --- isolation from care ------------------------------------------------------------------------

def test_cambio_never_gets_a_signal(client, app, monkeypatch):
    nid = store(client, note())
    nx.extract_pending_notes()
    bodies = [r.raw_json for r in derived(nid).values()]
    assert CambioDeliveryLog.query.filter_by(status="pending").count() == 0
    for body in bodies:
        assert excluded_reason(body) == NOTE_EXTRACT
        assert excluded_reason_any_version({"resourceType": "Observation",
                                            "id": body["id"]}) == NOTE_EXTRACT
        with pytest.raises(ValueError):
            CambioClient.deliver_fhir_observation(body, "cp")
    # queued by hand, it is skipped before Cambio is contacted
    CambioDeliveryLog.query.delete()
    queue_by_hand(bodies[0])
    assert cycle(app, monkeypatch) == (0, [])
    db.session.expire_all()
    (entry,) = CambioDeliveryLog.query.all()
    assert (entry.status, entry.last_error) == ("skipped", NOTE_EXTRACT)


def test_the_external_door_never_gives_a_signal(client, wired):  # noqa: F811
    fhir = note()
    nid = store(client, fhir)
    nx.extract_pending_notes()
    assert len(derived(nid)) == 6
    patient = fhir["subject"]["reference"].split("/")[1]
    r = client.get(f"/external/v1/patients/{patient}", headers=H)
    assert r.status_code == 200 and r.get_json()["datapoints"] == []
    r = client.get(f"/external/v1/patients/{patient}/$everything", headers=H)
    assert r.status_code == 200 and r.get_json()["entry"] == []


def test_the_patient_extract_has_the_note_and_no_signal(client):
    fhir = note()
    nid, pid = store(client, fhir), fhir["subject"]["reference"].split("/")[1]
    nx.extract_pending_notes()
    # a correction puts withdrawn signals in the history as well
    store(client, {**fhir, "status": "corrected", "valueString": "Ny text"})
    nx.extract_pending_notes()
    assert Hist.query.filter_by(source=nx.NOTE_EXTRACT_SOURCE).count() == 6
    body = build_extract(pid)
    assert [(s["key"], [i["id"] for i in s["items"]]) for s in body["sections"]] == [
        ("clinical_notes", [nid])]


def test_a_senders_tag_or_code_hides_nothing_from_the_patient_extract(client):
    """Only this CDR's own `source` keeps a row out of the journal copy."""
    tag = {"meta": {"tag": [dict(cn.DERIVED_TAG)]}}
    tagged_note = note(**tag)
    assert not cn.is_note_extract(tagged_note)
    pid = tagged_note["subject"]["reference"].split("/")[1]
    answer = note(header=None, category=None, code={"text": "Svar"},
                  subject=tagged_note["subject"], **tag)
    ids = {store(client, tagged_note), store(client, answer)}
    assert {i["id"] for s in build_extract(pid)["sections"] for i in s["items"]} == ids


# --- a sender's own derived tag ----------------------------------------------------------------------

OTHER_TAG = {"system": "urn:example:tag", "code": "keep"}


@pytest.mark.parametrize("code", ["note-extract-v1", "anything"])
def test_a_spoofed_tag_is_removed_and_the_observation_is_still_delivered(
        client, app, monkeypatch, code):
    spoof = {"system": "urn:pdhc:tag:derived", "code": code}
    fhir = lab(meta={"tag": [spoof, OTHER_TAG]})
    store(client, fhir)
    assert db.session.get(Obs, fhir["id"]).meta_tag == [OTHER_TAG]
    bodies = [db.session.get(Obs, fhir["id"]).raw_json,
              FhirResource.query.one().resource_json,
              IngestRaw.query.one().payload_json["fhir_resource"]]
    assert all(b["meta"] == {"tag": [OTHER_TAG]} for b in bodies)
    (entry,) = CambioDeliveryLog.query.all()
    assert (entry.status, entry.last_error) == ("pending", None)
    _, sent = cycle(app, monkeypatch)
    assert [b["id"] for b in sent] == [fhir["id"]]
    # a corrected version with the tag is stripped and queued as well
    store(client, {**fhir, "status": "corrected"})
    db.session.expire_all()
    assert db.session.get(Obs, fhir["id"]).meta_tag == [OTHER_TAG]
    assert CambioDeliveryLog.query.filter_by(status="skipped").count() == 0
    assert CambioDeliveryLog.query.filter_by(status="pending").count() == 1


def test_a_spoofed_tag_is_removed_in_a_batch(client):
    fhir = lab(meta={"tag": [dict(cn.DERIVED_TAG)]})
    r = client.post("/api/v1/ingest/batch", headers=GATEWAY, json={"items": [{
        "patient_guid": fhir["subject"]["reference"].split("/")[1],
        "source_type": "fhir", "fhir_resource": fhir}]})
    assert r.status_code < 300, r.get_json()
    assert "meta" not in db.session.get(Obs, fhir["id"]).raw_json
    assert CambioDeliveryLog.query.one().status == "pending"


@pytest.mark.parametrize("how", ["post", "put", "bundle"])
def test_a_spoofed_tag_is_removed_at_the_fhir_door(client, fake_canon, how):  # noqa: F811
    fhir = lab(meta={"tag": [dict(cn.DERIVED_TAG), OTHER_TAG]})
    url = "/api/v1/fhir/Observation"
    if how == "post":
        r = client.post(url, json=fhir, headers=GATEWAY)
    elif how == "put":
        r = client.put(f"{url}/{fhir['id']}", json=fhir, headers=GATEWAY)
    else:
        r = client.post("/api/v1/fhir/Bundle", headers=GATEWAY, json={
            "resourceType": "Bundle", "type": "transaction", "entry": [{
                "resource": fhir,
                "request": {"method": "POST", "url": "Observation"}}]})
    assert r.status_code in (200, 201), r.get_json()
    stored = db.session.get(Obs, fhir["id"])
    assert OTHER_TAG in stored.meta_tag
    for tags in (stored.meta_tag, stored.raw_json["meta"]["tag"]):
        assert "urn:pdhc:tag:derived" not in [t["system"] for t in tags]
    assert excluded_reason(stored.raw_json) is None


@pytest.mark.parametrize("meta", [
    None, "x", {}, {"tag": None}, {"tag": "x"}, {"tag": ["x", OTHER_TAG]}])
def test_strip_leaves_everything_else_alone(meta):
    fhir = {"resourceType": "Observation", "meta": meta}
    assert cn.strip_derived_tag(fhir) is fhir
    assert cn.strip_derived_tag(None) is None


def test_strip_does_not_change_its_input():
    fhir = {"resourceType": "Observation", "meta": {"tag": [dict(cn.DERIVED_TAG)]}}
    assert cn.strip_derived_tag(fhir) == {"resourceType": "Observation"}
    assert fhir["meta"]["tag"] == [cn.DERIVED_TAG]


# --- the clinical reads --------------------------------------------------------------------------------

def test_the_clinical_reads_leave_out_active_and_withdrawn_signals(clinical_app):  # noqa: F811
    client = clinical_app.test_client()
    fhir = note()
    nid, pid = store(client, fhir), fhir["subject"]["reference"].split("/")[1]
    nx.extract_pending_notes()
    store(client, {**fhir, "status": "corrected", "valueString": "Ny text"})
    nx.extract_pending_notes()
    active, withdrawn = derived(nid), derived(nid, "entered-in-error")
    assert (len(active), len(withdrawn)) == (6, 6)
    # one signal without a time, which the paged series would count as undated
    active[nx.RED_FLAG].effective_at = None
    # a row whose source is NULL is not derived and must stay
    old = lab(subject=fhir["subject"])
    store(client, old)
    db.session.get(Obs, old["id"]).source = None
    db.session.commit()
    signal_guids = [r.guid for r in (*derived(nid).values(), *withdrawn.values())]
    ids = {nid, old["id"]}

    def get(path):
        return client.get(f"/api/v1/clinical/{path}", headers=DASH)

    (patient,) = get("patients").get_json()["patients"]
    assert (patient["patient_guid"], patient["observation_count"]) == (pid, 2)

    summary = get(f"patient/{pid}/summary").get_json()
    assert sum(p["count"] for p in summary["parameters"]) == 2
    assert not any(c in str(p["code"]) for p in summary["parameters"]
                   for c in cn.NOTE_EXTRACT_CONCEPTS)

    series = get(f"patient/{pid}/series").get_json()
    assert {p["observation_guid"] for p in series["points"]} == ids
    # signals do not use up the limit, and are not counted as undated
    paged = get(f"patient/{pid}/series?order=desc&limit=2").get_json()
    assert {p["observation_guid"] for p in paged["points"]} == ids
    assert (paged["truncated"], paged["undated_count"]) == (False, 0)

    for guid in signal_guids:
        assert get(f"observation/{guid}").status_code == 404
    for guid in ids:
        assert get(f"observation/{guid}").status_code == 200


def test_a_patient_with_only_signals_is_not_listed(clinical_app):  # noqa: F811
    client = clinical_app.test_client()
    nid = store(client, note())
    nx.extract_pending_notes()
    db.session.delete(db.session.get(Obs, nid))
    db.session.commit()
    assert len(derived()) == 6
    assert client.get("/api/v1/clinical/patients",
                      headers=DASH).get_json() == {"patients": [], "count": 0}


# --- the command ------------------------------------------------------------------------------------

def test_the_command(client, app):
    nid = store(client, secret_note())
    run = app.test_cli_runner().invoke
    dry = run(args=["extract-notes", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "observations_created=6" in dry.output and "dry_run=True" in dry.output
    assert derived(nid) == {}
    real = run(args=["extract-notes", "--limit", "5"])
    assert real.exit_code == 0 and "observations_created=6" in real.output
    assert "SECRET" not in dry.output + real.output
    assert len(derived(nid)) == 6
    assert "observations_created=0" in run(args=["extract-notes"]).output
    assert run(args=["extract-notes", "--limit", "0"]).exit_code == 2
