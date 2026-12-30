"""Common Pseudonymised CDR Format v1.0, Phase 1a (docs/pseudonymised_cdr_format.md).

birth_month, consent_flags and federation_token on the pseudonymised patient:
the mirror target upsert takes and checks them, a FHIR read serves them, an
old-style upsert without them still works, and the migration is additive and
reversible.
"""
import importlib.util
import pathlib
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

from app import create_app, db
from app.models.resources import history_model, live_model
from app.services import pseudonymised_format as fmt

TARGET_KEY = "unit-test-mirror-target-value"
SIM_KEY = "unit-test-sim-reader-value"
MIRROR = {"X-Source-Service": "mirror.pdhc", "X-Service-Key": TARGET_KEY}
READER = {"X-Source-Service": "sim.pdhc", "X-Service-Key": SIM_KEY,
          "X-Access-Purpose": "statistics"}
TOKEN = "ab" * 32
FLAGS = {"quality_followup": True, "research": False, "sparr_active": False,
         "opt_out_secondary_use": False, "consent_version": "1.0",
         "consent_updated_at": "2026-12-30"}

MIGRATIONS = pathlib.Path(__file__).resolve().parents[1] / "migrations"
NEW_COLUMNS = ("birth_month", "consent_flags", "federation_token")


@pytest.fixture
def target():
    app = create_app({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"check_same_thread": False},
                                      "poolclass": StaticPool},
        "AUTH_MODE": "off",
        "CAMBIO_DELIVERY_ENABLED": False,
        "SIM_PDHC_SERVICE_KEY": SIM_KEY,
        "MIRROR_TARGET_KEY": TARGET_KEY,
        "CDR_CLINICAL_READ": False,
    })
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def _patient(**extra):
    p = {"guid": str(uuid.uuid4()), "version_id": 1, "mapping_version": "4",
         "gender": "female", "birth_year": 1984}
    p.update(extra)
    return p


def _upsert(app, *patients):
    return app.test_client().post("/api/v1/mirror/target/upsert",
                                  json={"patients": list(patients)},
                                  headers=MIRROR)


def _read(app, guid):
    r = app.test_client().get(f"/api/v1/fhir/Patient?patient={guid}",
                              headers=READER)
    assert r.status_code == 200, r.get_json()
    (entry,) = r.get_json()["entry"]
    return entry["resource"]


def _ext(body, url):
    return [e for e in body.get("extension", []) if e["url"] == url]


# ---------------------------------------------------------------------------
# 1. Round trip
# ---------------------------------------------------------------------------

def test_all_three_fields_round_trip_to_the_columns_and_the_fhir_read(target):
    p = _patient(birth_month=7, consent_flags=FLAGS, federation_token=TOKEN)
    r = _upsert(target, p)
    assert r.status_code == 200, r.get_json()
    row = db.session.get(live_model("Patient"), p["guid"])
    assert (row.birth_month, row.consent_flags, row.federation_token) == (
        7, FLAGS, TOKEN)
    assert row.gender == "female" and row.birth_date is None

    body = _read(target, p["guid"])
    assert body["birthDate"] == "1984-07"
    assert body["gender"] == "female"
    (tok,) = _ext(body, fmt.FEDERATION_TOKEN_URL)
    assert tok == {"url": fmt.FEDERATION_TOKEN_URL, "valueString": TOKEN}
    (cons,) = _ext(body, fmt.CONSENT_FLAGS_URL)
    got = {s["url"]: s.get("valueBoolean", s.get("valueString"))
           for s in cons["extension"]}
    assert got == FLAGS
    # Reading the body back gives the same columns (one definition, two homes).
    assert fmt.columns_from_fhir(body) == {
        "birth_month": 7, "consent_flags": FLAGS, "federation_token": TOKEN}


def test_instance_read_serves_the_same_body(target):
    p = _patient(birth_month=12, federation_token=TOKEN)
    assert _upsert(target, p).status_code == 200
    r = target.test_client().get(f"/api/v1/fhir/Patient/{p['guid']}",
                                 headers=READER)
    assert r.status_code == 200
    assert r.get_json()["birthDate"] == "1984-12"
    assert _ext(r.get_json(), fmt.FEDERATION_TOKEN_URL)


@pytest.mark.parametrize("month", [1, 12])
def test_birth_month_bounds_are_accepted(target, month):
    p = _patient(birth_month=month)
    assert _upsert(target, p).status_code == 200
    assert db.session.get(live_model("Patient"), p["guid"]).birth_month == month


# ---------------------------------------------------------------------------
# 2. Refused values (422) and nothing written
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"birth_month": 0},
    {"birth_month": 13},
    {"birth_month": "7"},
    {"birth_month": True},
    {"birth_month": 7, "birth_year": None},
    {"consent_flags": {**FLAGS, "research": "yes"}},
    {"consent_flags": {k: v for k, v in FLAGS.items() if k != "sparr_active"}},
    {"consent_flags": {**FLAGS, "extra": True}},
    {"consent_flags": {**FLAGS, "consent_updated_at": "yesterday"}},
    {"consent_flags": {**FLAGS, "consent_version": ""}},
    {"consent_flags": ["research"]},
    {"federation_token": "AB" * 32},
    {"federation_token": "ab" * 16},
    {"federation_token": "zz" * 32},
    {"federation_token": 12345},
    {"personnummer": "not-a-real-one"},
])
def test_bad_values_are_refused_and_nothing_is_written(target, bad):
    p = _patient(**bad)
    r = _upsert(target, p)
    assert r.status_code == 422, r.get_json()
    assert db.session.get(live_model("Patient"), p["guid"]) is None


# ---------------------------------------------------------------------------
# 3. Backward compatibility
# ---------------------------------------------------------------------------

def test_an_upsert_without_the_new_fields_is_unchanged(target):
    """What mirror.pdhc sends today: the five agreed fields and no more."""
    p = _patient()
    assert _upsert(target, p).status_code == 200
    row = db.session.get(live_model("Patient"), p["guid"])
    assert (row.birth_month, row.consent_flags, row.federation_token) == (
        None, None, None)
    body = _read(target, p["guid"])
    assert body == {"resourceType": "Patient", "id": p["guid"],
                    "gender": "female", "birthDate": "1984"}


def test_explicit_nulls_are_the_same_as_absent(target):
    p = _patient(birth_month=None, consent_flags=None, federation_token=None)
    assert _upsert(target, p).status_code == 200
    assert "extension" not in _read(target, p["guid"])


def test_a_field_the_mirror_stops_sending_becomes_null_not_stale(target):
    p = _patient(birth_month=3, consent_flags=FLAGS, federation_token=TOKEN)
    assert _upsert(target, p).status_code == 200
    again = {k: v for k, v in p.items() if k not in fmt.PATIENT_V1_KEYS}
    again["version_id"] = 2
    assert _upsert(target, again).status_code == 200
    db.session.expire_all()
    row = db.session.get(live_model("Patient"), p["guid"])
    assert (row.birth_month, row.consent_flags, row.federation_token) == (
        None, None, None)
    assert _read(target, p["guid"])["birthDate"] == "1984"


def test_the_target_still_refuses_a_missing_agreed_field(target):
    p = _patient()
    del p["mapping_version"]
    assert _upsert(target, p).status_code == 422


def test_a_fhir_patient_write_fills_the_columns_on_a_clinical_cdr(client):
    """The generic write path (cdr1) reads the same fields from the body."""
    guid = str(uuid.uuid4())
    body = {"resourceType": "Patient", "id": guid, "gender": "male",
            "birthDate": "1990-03-15",
            "extension": fmt.fhir_extensions(FLAGS, TOKEN)}
    r = client.put(f"/api/v1/fhir/Patient/{guid}", json=body,
                   headers={"X-Source-Service": "sim.pdhc",
                            "X-Service-Key": "test-sim-key"})
    assert r.status_code in (200, 201), r.get_json()
    row = db.session.get(live_model("Patient"), guid)
    assert (row.birth_month, row.consent_flags, row.federation_token) == (
        3, FLAGS, TOKEN)


def test_a_fhir_patient_without_the_fields_stores_nulls(client):
    guid = str(uuid.uuid4())
    r = client.put(f"/api/v1/fhir/Patient/{guid}",
                   json={"resourceType": "Patient", "id": guid, "birthDate": "1990"},
                   headers={"X-Source-Service": "sim.pdhc",
                            "X-Service-Key": "test-sim-key"})
    assert r.status_code in (200, 201), r.get_json()
    row = db.session.get(live_model("Patient"), guid)
    assert (row.birth_month, row.consent_flags, row.federation_token) == (
        None, None, None)


# ---------------------------------------------------------------------------
# 4. Fail-closed consent rule (the reader's helper)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("flags,purpose,allowed", [
    (FLAGS, "quality_followup", True),
    (FLAGS, "research", False),
    (None, "quality_followup", False),
    ({}, "quality_followup", False),
    ({**FLAGS, "sparr_active": True}, "quality_followup", False),
    ({**FLAGS, "opt_out_secondary_use": True}, "quality_followup", False),
    ({**FLAGS, "research": True}, "research", True),
    (FLAGS, "marketing", False),
])
def test_consent_allows_is_fail_closed(flags, purpose, allowed):
    assert fmt.consent_allows(flags, purpose) is allowed


# ---------------------------------------------------------------------------
# 5. Schema and migration
# ---------------------------------------------------------------------------

def _migration():
    path = MIGRATIONS / "versions" / "5f1c2a9d7e3b_pseudonymised_cdr_format_v1.py"
    spec = importlib.util.spec_from_file_location("m_pseudo_v1", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_model_has_the_nullable_columns_live_and_history():
    for M in (live_model("Patient"), history_model("Patient")):
        cols = M.__table__.columns
        for name in NEW_COLUMNS:
            assert cols[name].nullable is True
            assert cols[name].default is None
    assert live_model("Patient").__table__.columns["federation_token"].index


def test_migration_is_the_single_head_on_top_of_the_summary_tables():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    script = ScriptDirectory.from_config(cfg)
    (head,) = script.get_heads()
    mod = _migration()
    assert "5f1c2a9d7e3b" in {r.revision for r in script.walk_revisions("base", head)}
    assert mod.down_revision == "3e8b1d6fa47c" and len(mod.revision) <= 32


def test_migration_on_a_POPULATED_table_is_additive_idempotent_and_reversible():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    mod = _migration()
    engine = sa.create_engine("sqlite://", poolclass=StaticPool)
    with engine.connect() as conn:
        for t in ("patient", "patient_history"):
            conn.execute(sa.text(f"create table {t} (guid varchar(36), "
                                 f"gender varchar(16))"))
        conn.execute(sa.text("insert into patient values ('p-1', 'female')"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.upgrade()
            mod.upgrade()                                  # idempotent
        insp = sa.inspect(conn)
        for t in ("patient", "patient_history"):
            assert set(NEW_COLUMNS) <= {c["name"] for c in insp.get_columns(t)}
        assert {i["name"] for i in insp.get_indexes("patient")} == {
            "ix_patient_federation_token"}
        assert not insp.get_indexes("patient_history")
        row = conn.execute(sa.text("select * from patient")).mappings().one()
        assert (row["guid"], row["gender"]) == ("p-1", "female")
        assert all(row[c] is None for c in NEW_COLUMNS)
        with Operations.context(ctx):
            mod.downgrade()
            mod.downgrade()                                # idempotent
        insp = sa.inspect(conn)
        for t in ("patient", "patient_history"):
            assert not set(NEW_COLUMNS) & {c["name"] for c in insp.get_columns(t)}
        assert conn.execute(sa.text("select count(*) from patient")).scalar() == 1


def test_migration_matches_the_model():
    """The columns the migration adds are the ones the ORM declares."""
    mod = _migration()
    model = live_model("Patient").__table__.columns
    for col in mod._columns():
        assert type(col.type).__name__ in (type(model[col.name].type).__name__,
                                           "JSON")
        if col.name == "federation_token":
            assert col.type.length == model[col.name].type.length == 128


# ---------------------------------------------------------------------------
# 6. Mirror source fetch carries birth_month and federation_token (T-0002)
# ---------------------------------------------------------------------------

SOURCE_KEY = "unit-test-mirror-source-value"
WRITER = {"X-Source-Service": "sim.pdhc", "X-Service-Key": "test-sim-key"}


def _source_fetch(app, client, guid):
    app.config["MIRROR_SOURCE_KEY"] = SOURCE_KEY
    r = client.post("/api/v1/mirror/source/fetch",
                    json={"patients": [guid]},
                    headers={"X-Source-Service": "mirror.pdhc",
                             "X-Service-Key": SOURCE_KEY})
    assert r.status_code == 200, r.get_json()
    (patient,) = r.get_json()["patients"]
    return patient


def test_source_fetch_emits_birth_month_and_federation_token(app, client):
    guid = str(uuid.uuid4())
    body = {"resourceType": "Patient", "id": guid, "gender": "female",
            # A full date: the generic write keeps birth_date (and so the
            # fetch's birth_year) only for full dates; birth_month comes from
            # the month part either way.
            "birthDate": "1984-07-15",
            "extension": [{"url": fmt.FEDERATION_TOKEN_URL,
                           "valueString": TOKEN}]}
    assert fmt.FEDERATION_TOKEN_URL == "urn:pdhc:fhir:extension:federation-token"
    r = client.put(f"/api/v1/fhir/Patient/{guid}", json=body, headers=WRITER)
    assert r.status_code in (200, 201), r.get_json()
    p = _source_fetch(app, client, guid)
    assert p["guid"] == guid
    assert (p["gender"], p["birth_year"]) == ("female", 1984)
    assert (p["birth_month"], p["federation_token"]) == (7, TOKEN)


def test_source_fetch_emits_nulls_when_the_fields_are_absent(app, client):
    guid = str(uuid.uuid4())
    r = client.put(f"/api/v1/fhir/Patient/{guid}",
                   json={"resourceType": "Patient", "id": guid,
                         "gender": "male", "birthDate": "1990"},
                   headers=WRITER)
    assert r.status_code in (200, 201), r.get_json()
    p = _source_fetch(app, client, guid)
    assert {"guid", "version_id", "gender", "birth_year", "birth_month",
            "federation_token"} <= set(p)
    assert p["birth_year"] == 1990
    assert (p["birth_month"], p["federation_token"]) == (None, None)


def test_source_fetch_partial_yyyy_mm_birthdate_emits_both_year_and_month(app, client):
    guid = str(uuid.uuid4())
    body = {"resourceType": "Patient", "id": guid, "gender": "female",
            "birthDate": "1984-07",
            "extension": [{"url": fmt.FEDERATION_TOKEN_URL,
                           "valueString": TOKEN}]}
    r = client.put(f"/api/v1/fhir/Patient/{guid}", json=body, headers=WRITER)
    assert r.status_code in (200, 201), r.get_json()
    p = _source_fetch(app, client, guid)
    assert (p["birth_year"], p["birth_month"], p["federation_token"]) == (1984, 7, TOKEN)
