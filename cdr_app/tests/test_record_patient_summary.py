"""Operator 2026-12-02: the patient summary's entries are entered on eps.pdhc's
"Ändra" page and stored in ONE place, the CDR, every change a logged version,
the author (name + guid) kept on every entry.

    Varningar                 Flag
    Allergier                 AllergyIntolerance
    Läkemedel                 MedicationStatement
    Vaccinationer             Immunization      (table added by 3e8b1d6fa47c)
    Åtgärder                  Procedure
    Implantat och hjälpmedel  DeviceUsage       (R5 name; table 3e8b1d6fa47c)

eps.pdhc writes all six through the journal's door (record_write.py) with its
own key; dashboard.pdhc keeps exactly the set it had. Synthetic GUIDs only;
in-memory SQLite, nothing reaches a real CDR.
"""
from __future__ import annotations

import copy
import uuid

import pytest
import sqlalchemy as sa

from app import db
from app.models import AuditLog, IngestRaw
from app.models.history_guard import history_purge
from app.models.resources import history_model, live_model
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate  # noqa: F401
from tests.test_record_writers_1064 import DASH, DOCTOR, UNIT, _h, _keys  # noqa: F401

P = lambda: str(uuid.uuid4())   # noqa: E731

EPS_KEY = "test-eps-record-write-summary"
EPS = {"X-Source-Service": "eps.pdhc", "X-Service-Key": EPS_KEY}
#: The entry's author as eps sends it: a Practitioner reference by GUID with
#: the name as display. Not the operator header -- they may differ (a nurse
#: records what a doctor prescribed), and both must survive.
AUTHOR_GUID = "a0700000-0000-4000-8000-00000000a001"
AUTHOR = {"reference": f"Practitioner/{AUTHOR_GUID}", "display": "Dr Anna Andersson"}

TABLES = ("flag", "allergy_intolerance", "medication_statement", "immunization",
          "procedure", "device_usage")


@pytest.fixture(autouse=True)
def _wipe(app):
    def _w():
        with app.app_context():
            db.session.rollback()
        with app.app_context(), history_purge(db.session):
            for t in TABLES:
                db.session.execute(db.text(f"DELETE FROM {t}_history"))
                db.session.execute(db.text(f"DELETE FROM {t}"))
    _w()
    yield
    _w()


@pytest.fixture
def eps_key(app, monkeypatch):
    monkeypatch.setitem(app.config, "EPS_RECORD_WRITE_KEY", EPS_KEY)


# --- one body per section, each carrying its R5 author field ---------------

def _flag(pid, v="active"):
    return {"resourceType": "Flag", "status": v,
            "subject": {"reference": f"Patient/{pid}"},
            "code": {"text": "Bärare av MRSA"},
            "period": {"start": "2026-12-02T10:00:00+00:00"},
            "author": AUTHOR}


def _allergy(pid, v="active"):
    # R5 AllergyIntolerance names the patient `patient`, not `subject`.
    return {"resourceType": "AllergyIntolerance",
            "patient": {"reference": f"Patient/{pid}"},
            "clinicalStatus": {"coding": [{
                "system": "http://terminology.hl7.org/CodeSystem/allergyintolerance-clinical",
                "code": v}]},
            "code": {"text": "Penicillin"},
            "recordedDate": "2026-12-02T10:00:00+00:00",
            "participant": [{"function": {"coding": [{
                "system": "http://terminology.hl7.org/CodeSystem/provenance-participant-type",
                "code": "author"}]}, "actor": AUTHOR}]}


def _med(pid, v="recorded"):
    return {"resourceType": "MedicationStatement", "status": v,
            "subject": {"reference": f"Patient/{pid}"},
            "medication": {"concept": {"text": "Metformin 500 mg"}},
            "effectivePeriod": {"start": "2026-11-01T00:00:00+00:00",
                                "end": "2027-11-01T00:00:00+00:00"},
            "informationSource": [AUTHOR]}


def _imm(pid, v="completed"):
    return {"resourceType": "Immunization", "status": v,
            "patient": {"reference": f"Patient/{pid}"},
            "vaccineCode": {"text": "Influensavaccin 2026/27"},
            "occurrenceDateTime": "2026-10-15T09:00:00+00:00",
            "primarySource": True,
            "informationSource": {"reference": AUTHOR},
            "performer": [{"function": {"coding": [{
                "system": "http://terminology.hl7.org/CodeSystem/v2-0443",
                "code": "AP"}]}, "actor": AUTHOR}]}


def _proc(pid, v="completed"):
    return {"resourceType": "Procedure", "status": v,
            "subject": {"reference": f"Patient/{pid}"},
            "code": {"text": "Appendektomi"},
            "occurrenceDateTime": "2019-05-03T00:00:00+00:00",
            "recorder": AUTHOR}


def _dev(pid, v="active"):
    return {"resourceType": "DeviceUsage", "status": v,
            "patient": {"reference": f"Patient/{pid}"},
            "device": {"concept": {"text": "Pacemaker"}},
            "timingPeriod": {"start": "2024-02-01T00:00:00+00:00"},
            "informationSource": AUTHOR}


#: (type, body, author field(s), first status, second status)
SECTIONS = [
    ("Flag", _flag, ("author",), "active", "inactive"),
    ("AllergyIntolerance", _allergy, ("participant",), "active", "inactive"),
    ("MedicationStatement", _med, ("informationSource",), "recorded", "entered-in-error"),
    ("Immunization", _imm, ("performer", "informationSource"), "completed", "entered-in-error"),
    ("Procedure", _proc, ("recorder",), "completed", "entered-in-error"),
    ("DeviceUsage", _dev, ("informationSource",), "active", "completed"),
]
IDS = [s[0] for s in SECTIONS]


@pytest.mark.parametrize("rtype,make,author_fields,s1,s2", SECTIONS, ids=IDS)
def test_eps_writes_each_section_keeping_the_author_and_the_operator(
        client, eps_key, rtype, make, author_fields, s1, s2):
    pid = P()
    sent = make(pid, s1)
    r = client.post(f"/api/v1/record/fhir/{rtype}", json=copy.deepcopy(sent),
                    headers=_h(EPS))
    assert r.status_code == 201, r.get_json()
    rid = r.get_json()["id"]
    row = db.session.get(live_model(rtype), rid)
    assert row.source == "eps.pdhc" and row.patient_guid == pid
    assert row.patient_org_guid == UNIT
    assert row.effective_at is not None, "no clinical time extracted"
    # the author is stored exactly as sent, in the row AND the served resource
    for f in author_fields:
        assert row.raw_json[f] == sent[f], f
        assert r.get_json()[f] == sent[f], f
    # the acting professional is in the provenance of the version
    raw = db.session.get(IngestRaw, row.ingest_raw_guid)
    assert raw.payload_json["on_behalf_of_user_guid"] == DOCTOR
    assert raw.source_service == "eps.pdhc"
    # a change is a new version; the author survives it and the old one is kept
    r2 = client.put(f"/api/v1/record/fhir/{rtype}/{rid}", json=make(pid, s2),
                    headers=_h(EPS, **{"If-Match": 'W/"1"'}))
    assert r2.status_code == 200, r2.get_json()
    assert r2.get_json()["meta"]["versionId"] == "2"
    db.session.expire_all()
    row = db.session.get(live_model(rtype), rid)
    for f in author_fields:
        assert row.raw_json[f] == sent[f], f
    hist = history_model(rtype).query.filter_by(guid=rid).all()
    assert len(hist) == 1 and hist[0].raw_json[author_fields[0]] == sent[author_fields[0]]
    ev = AuditLog.query.filter_by(event_type="record.write").all()
    assert sorted((e.payload_snapshot["operation"], e.actor_guid, e.source_service)
                  for e in ev) == \
        [("create", DOCTOR, "eps.pdhc"), ("update", DOCTOR, "eps.pdhc")]


@pytest.mark.parametrize("rtype,make,author_fields,s1,s2", SECTIONS, ids=IDS)
def test_a_summary_write_without_the_operator_is_refused(
        client, eps_key, rtype, make, author_fields, s1, s2):
    r = client.post(f"/api/v1/record/fhir/{rtype}", json=make(P(), s1),
                    headers=_h(EPS, **{"X-Operator-User-Guid": None}))
    assert r.status_code == 422
    assert live_model(rtype).query.count() == 0


def test_per_type_columns_for_the_two_new_types_and_the_old_two(client, eps_key):
    pid = P()
    ids = {}
    for rtype, make in (("Immunization", _imm), ("DeviceUsage", _dev),
                        ("MedicationStatement", _med), ("Procedure", _proc)):
        r = client.post(f"/api/v1/record/fhir/{rtype}", json=make(pid), headers=_h(EPS))
        assert r.status_code == 201, r.get_json()
        ids[rtype] = db.session.get(live_model(rtype), r.get_json()["id"])
    imm, dev, med, proc = (ids[k] for k in ("Immunization", "DeviceUsage",
                                            "MedicationStatement", "Procedure"))
    assert (imm.status, imm.effective_at.isoformat()[:10]) == ("completed", "2026-10-15")
    assert (dev.status, dev.effective_at.isoformat()[:10]) == ("active", "2024-02-01")
    assert med.status == "recorded"
    assert med.effective_period_start.isoformat()[:10] == "2026-11-01"
    assert med.effective_period_end.isoformat()[:10] == "2027-11-01"
    # R5 occurrence[x] (#936), not R4 performed[x]
    assert proc.status == "completed" and proc.performed_at.isoformat()[:10] == "2019-05-03"


def test_device_usage_timing_datetime_is_its_time():
    from app.services.resource_writer import _extract_effective_at
    b = {"resourceType": "DeviceUsage", "timingDateTime": "2025-03-04T00:00:00+00:00",
         "dateAsserted": "2026-01-01T00:00:00+00:00"}
    assert _extract_effective_at(b, "DeviceUsage").isoformat()[:10] == "2025-03-04"
    del b["timingDateTime"]
    assert _extract_effective_at(b, "DeviceUsage").isoformat()[:10] == "2026-01-01"


def test_primary_code_is_the_vaccine_and_the_device():
    from app.services.resource_writer import _primary_code_canonical
    tb = "https://termbank.pdhc.se/CodeSystem/atc"
    imm = {"resourceType": "Immunization", "vaccineCode": {"coding": [{"system": tb, "code": "J07BB02"}]},
           # a `code` on the body must NOT win for an Immunization
           "code": {"coding": [{"system": tb, "code": "X00"}]}}
    assert _primary_code_canonical(imm, "Immunization") == f"{tb}/J07BB02"
    dev = {"resourceType": "DeviceUsage",
           "device": {"concept": {"coding": [{"system": "https://termbank.pdhc.se/CodeSystem/sct",
                                              "code": "14106009"}]}}}
    assert _primary_code_canonical(dev, "DeviceUsage") == \
        "https://termbank.pdhc.se/CodeSystem/sct/14106009"
    assert _primary_code_canonical({"device": "not-a-dict"}, "DeviceUsage") is None


def test_the_canonicaliser_walks_vaccine_code_and_device_concept():
    from app.services.canonicalisation import Canonicaliser
    seen = []

    class _C(Canonicaliser):
        def _canonicalise_codeable_concept(self, cc, location, accepts=None):
            seen.append((location, cc["text"]))
            return None, None, []

    c = _C(xlate=None, plan=None)
    assert c.canonicalise({"resourceType": "Immunization",
                           "vaccineCode": {"text": "v"}}).status == "ok"
    assert c.canonicalise({"resourceType": "DeviceUsage",
                           "device": {"concept": {"text": "d"}}}).status == "ok"
    assert seen == [("Immunization.vaccineCode", "v"), ("DeviceUsage.device.concept", "d")]


@pytest.mark.parametrize("rtype,make", [("Immunization", _imm), ("DeviceUsage", _dev)])
def test_read_vread_history_and_search_by_patient(client, eps_key, rtype, make):
    pid, other = P(), P()
    rid = client.post(f"/api/v1/record/fhir/{rtype}", json=make(pid),
                      headers=_h(EPS)).get_json()["id"]
    client.post(f"/api/v1/record/fhir/{rtype}", json=make(other), headers=_h(EPS))
    client.put(f"/api/v1/record/fhir/{rtype}/{rid}", json=make(pid, "entered-in-error"),
               headers=_h(EPS, **{"If-Match": 'W/"1"'}))
    # AUTH_MODE=off -> dev SU on the loader
    got = client.get(f"/api/v1/fhir/{rtype}/{rid}")
    assert got.status_code == 200 and got.get_json()["status"] == "entered-in-error"
    assert client.get(f"/api/v1/fhir/{rtype}/{rid}/_history/1").get_json()["status"] == \
        make(pid)["status"]
    assert client.get(f"/api/v1/fhir/{rtype}/{rid}/_history").get_json()["total"] == 2
    s = client.get(f"/api/v1/fhir/{rtype}?patient={pid}").get_json()
    assert [e["resource"]["id"] for e in s["entry"]] == [rid]
    meta = client.get("/api/v1/fhir/metadata").get_json()
    assert rtype in {r["type"] for r in meta["rest"][0]["resource"]}


def test_eps_may_read_the_summary_types_and_nothing_new_beyond_them():
    from app.auth import SERVICE_PATH_PREFIXES
    p = set(SERVICE_PATH_PREFIXES["eps.pdhc"])
    assert {f"/api/v1/fhir/{t}" for t in IDS} <= p
    assert "/api/v1/fhir/Encounter" not in p and "/api/v1/fhir/Observation" not in p


@pytest.mark.parametrize("rtype,make", [("MedicationStatement", _med), ("Immunization", _imm),
                                        ("Procedure", _proc), ("DeviceUsage", _dev)])
def test_dashboard_does_not_gain_the_new_summary_types(client, rtype, make):
    r = client.post(f"/api/v1/record/fhir/{rtype}", json=make(P()), headers=_h(DASH))
    assert r.status_code == 403
    assert live_model(rtype).query.count() == 0


def test_control_dashboard_keeps_its_previous_set(client):
    pid = P()
    for rtype, make in (("Flag", _flag), ("AllergyIntolerance", _allergy)):
        r = client.post(f"/api/v1/record/fhir/{rtype}", json=make(pid), headers=_h(DASH))
        assert r.status_code == 201, r.get_json()


def test_a_writer_without_a_types_entry_may_write_nothing(client, app, monkeypatch):
    """A name added to WRITERS but not to WRITER_TYPES gets no types (fail
    closed); before 2026-12-02 an unlisted writer got all of
    RECORD_WRITE_TYPES, so widening that set widened every such writer."""
    from app.api import record_write as rw
    monkeypatch.setitem(rw.WRITERS, "new.pdhc", "NEW_WRITE_KEY")
    monkeypatch.setitem(app.config, "NEW_WRITE_KEY", "k-new")
    r = client.post("/api/v1/record/fhir/Flag", json=_flag(P()),
                    headers=_h({"X-Source-Service": "new.pdhc", "X-Service-Key": "k-new"}))
    assert r.status_code == 403
    assert live_model("Flag").query.count() == 0


def test_a_body_naming_two_patients_is_refused(client, eps_key):
    b = _imm(P())
    b["subject"] = {"reference": f"Patient/{P()}"}
    r = client.post("/api/v1/record/fhir/Immunization", json=b, headers=_h(EPS))
    assert r.status_code == 422
    assert live_model("Immunization").query.count() == 0


def test_both_patient_fields_agreeing_is_accepted(client, eps_key):
    pid = P()
    b = _allergy(pid)
    b["subject"] = {"reference": f"Patient/{pid}"}
    assert client.post("/api/v1/record/fhir/AllergyIntolerance", json=b,
                       headers=_h(EPS)).status_code == 201


@pytest.mark.parametrize("table", ["immunization_history", "device_usage_history"])
def test_the_new_histories_are_append_only(app, table):
    H = history_model("Immunization" if table.startswith("imm") else "DeviceUsage")
    db.session.execute(sa.insert(H.__table__).values(
        guid=P(), version_id=1, raw_json={}, superseded_at=sa.func.now()))
    db.session.commit()
    for stmt in (f"UPDATE {table} SET source = 'x'", f"DELETE FROM {table}"):
        with pytest.raises(sa.exc.DatabaseError, match="append-only"):
            db.session.execute(db.text(stmt))
        db.session.rollback()


# --- the migration ---------------------------------------------------------

def _migration():
    import importlib.util
    from pathlib import Path
    p = next((Path(__file__).resolve().parents[1] / "migrations" / "versions")
             .glob("3e8b1d6fa47c_*.py"))
    spec = importlib.util.spec_from_file_location("m_summary", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_migration_is_the_single_head_on_top_of_flag():
    from pathlib import Path
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config()
    cfg.set_main_option("script_location",
                        str(Path(__file__).resolve().parents[1] / "migrations"))
    # 5f1c2a9d7e3b (pseudonymised format v1.0) went on top; this one must
    # stay in the single line.
    script = ScriptDirectory.from_config(cfg)
    (head,) = script.get_heads()
    mod = _migration()
    assert mod.revision == "3e8b1d6fa47c"
    assert mod.revision in {r.revision for r in script.walk_revisions("base", head)}
    assert mod.down_revision == "c9299081d0e0" and len(mod.revision) <= 32


def test_migration_creates_the_model_tables_append_only_and_reverses():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.pool import StaticPool
    mod = _migration()
    engine = sa.create_engine("sqlite://", poolclass=StaticPool)
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
            mod.upgrade()                                   # idempotent
        conn.commit()
        insp = sa.inspect(conn)
        for rtype in ("Immunization", "DeviceUsage"):
            for M in (live_model(rtype), history_model(rtype)):
                assert {c["name"] for c in insp.get_columns(M.__tablename__)} == \
                    {c.name for c in M.__table__.columns}
        for t in ("immunization_history", "device_usage_history"):
            conn.execute(sa.text(f"insert into {t} (guid, version_id, raw_json, "
                                 "superseded_at) values ('x-1', 1, '{}', '2026-12-02')"))
            with pytest.raises(sa.exc.DatabaseError, match="append-only"):
                conn.execute(sa.text(f"DELETE FROM {t}"))
        conn.rollback()
        with Operations.context(ctx):
            mod.downgrade()
        conn.commit()
        names = set(sa.inspect(conn).get_table_names())
        assert not names & {"immunization", "immunization_history",
                            "device_usage", "device_usage_history"}
