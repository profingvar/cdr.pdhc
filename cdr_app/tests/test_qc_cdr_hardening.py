"""QC batch 2 — cdr.pdhc hardening (DEBT-25, DEBT-26, DEBT-27).

Most tests here run against an app of their OWN with AUTH_MODE=sso and no
conftest header shim: the shim turns X-Is-Admin / X-Org-Guids into an access
blob, which is exactly the behaviour these tests must prove production does
NOT have. SSO is faked at `app.auth.validate_sso_token`; everything after it
(the loader, the analysis-phase gate, Rule 24 scoping) is the real code.

No value in this file is a real credential.
"""
from __future__ import annotations

import pytest
from sqlalchemy.pool import StaticPool

from app import auth as auth_mod
from app import create_app, db
from app.models.resources import live_model
from app.routes.auth import safe_next
from app.services.canonicalisation import CanonicalisationResult

SIM_KEY = "sim-placeholder"           # test-only, not a credential
ICD11_KEY = "icd11-placeholder"       # test-only, not a credential
SIM = {"X-Source-Service": "sim.pdhc", "X-Service-Key": SIM_KEY}

ORG_A = "care-unit-aaaa"
ORG_B = "care-unit-bbbb"
PAT_A = "pat-aaaa-0001"
PAT_B = "pat-bbbb-0002"

SU_BLOB = {"user_guid": "11111111-0000-0000-0000-000000000001",
           "email": "su@test", "user_type": "professional",
           "is_su_admin": True, "effective_phases": ["analysis"],
           "affiliations": []}


def _user_blob(*units):
    return {"user_guid": "22222222-0000-0000-0000-000000000002",
            "email": "analyst@test", "user_type": "professional",
            "is_su_admin": False, "effective_phases": ["analysis"],
            "affiliations": [{"affiliation_guid": f"aff-{u}",
                              "care_unit_guid": u} for u in units]}


class _FakeCanonicaliser:
    def canonicalise(self, fhir):
        return CanonicalisationResult(status="ok", rewritten=fhir,
                                      primary_canonical_uri=None)


def _sso_app(**cfg):
    app = create_app(dict({
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:",
        "SQLALCHEMY_ENGINE_OPTIONS": {"connect_args": {"check_same_thread": False},
                                      "poolclass": StaticPool},
        "AUTH_MODE": "sso",
        "SSO_BASE_URL": "https://sso.invalid",
        "CAMBIO_DELIVERY_ENABLED": False,
        "SIM_PDHC_SERVICE_KEY": SIM_KEY,
        "ICD11_PDHC_SERVICE_KEY": ICD11_KEY,
    }, **cfg))
    app._canonicaliser = _FakeCanonicaliser()
    with app.app_context():
        db.create_all()
    return app


@pytest.fixture
def sso_app():
    return _sso_app()


def _login(client, monkeypatch, blob):
    """A logged-in browser: a session token the (faked) SSO accepts."""
    monkeypatch.setattr(auth_mod, "validate_sso_token", lambda token: dict(blob))
    with client.session_transaction() as s:
        s["sso_token"] = "session-token-placeholder"


def _obs(patient, unit):
    return {"resourceType": "Observation", "status": "final",
            "patient_org_guid": unit,
            "subject": {"reference": f"Patient/{patient}"},
            "code": {"coding": [{"system": "http://loinc.org", "code": "4548-4"}]},
            "valueQuantity": {"value": 6.1, "unit": "%"},
            "effectiveDateTime": "2026-04-01T10:00:00Z"}


def _seed(app):
    """One observation per care unit, written by sim with its service key.
    X-Org-Guid (the performer) is set to the same unit so the change feed,
    which is scoped on the performer, splits the same way."""
    c = app.test_client()
    for pat, unit in ((PAT_A, ORG_A), (PAT_B, ORG_B)):
        r = c.post("/api/v1/fhir/Observation", json=_obs(pat, unit),
                   headers={**SIM, "X-Org-Guid": unit})
        assert r.status_code == 201, r.get_json()


# ---------------------------------------------------------------------------
# DEBT-25 — /api/v1/recent-observations
# ---------------------------------------------------------------------------

def test_recent_observations_refuses_a_non_su_sso_user(sso_app, monkeypatch):
    c = sso_app.test_client()
    _login(c, monkeypatch, _user_blob(ORG_A))
    r = c.get("/api/v1/recent-observations")
    assert r.status_code == 403
    assert r.get_json()["error"] == "restricted"


def test_recent_observations_serves_an_su_sso_user(sso_app, monkeypatch):
    _seed(sso_app)
    c = sso_app.test_client()
    _login(c, monkeypatch, SU_BLOB)
    r = c.get("/api/v1/recent-observations")
    assert r.status_code == 200, r.get_json()
    assert len(r.get_json()["items"]) == 2


def test_recent_observations_is_closed_under_read_lockdown(monkeypatch):
    app = _sso_app(CDR_READ_LOCKDOWN=True)
    c = app.test_client()
    _login(c, monkeypatch, SU_BLOB)       # even a system administrator
    r = c.get("/api/v1/recent-observations")
    assert r.status_code == 403


def test_recent_observations_refuses_a_service_key(sso_app):
    """The service blob is SU-equivalent by construction; it must not open
    this operator view."""
    r = sso_app.test_client().get("/api/v1/recent-observations", headers=SIM)
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# DEBT-26 — scope headers from a person are ignored
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("spoof", [
    {"X-Is-Admin": "1"},
    {"X-Org-Guids": ORG_B},
    {"X-Is-Admin": "1", "X-Org-Guids": f"{ORG_A},{ORG_B}"},
])
def test_fhir_search_ignores_scope_headers_from_an_sso_user(sso_app, monkeypatch,
                                                            spoof):
    _seed(sso_app)
    c = sso_app.test_client()
    _login(c, monkeypatch, _user_blob(ORG_A))
    r = c.get("/api/v1/fhir/Observation", headers=spoof)
    assert r.status_code == 200, r.get_json()
    patients = {e["resource"]["subject"]["reference"]
                for e in r.get_json().get("entry", [])}
    assert patients == {f"Patient/{PAT_A}"}, "a header widened a person's scope"


@pytest.mark.parametrize("spoof", [{"X-Org-Guids": ORG_B}, {"X-Is-Admin": "1"}])
def test_an_sso_user_with_no_unit_cannot_borrow_one_by_header(sso_app,
                                                              monkeypatch,
                                                              spoof):
    """Before DEBT-26 this is where the headers were read: a person with no
    affiliation fell through to them."""
    _seed(sso_app)
    c = sso_app.test_client()
    _login(c, monkeypatch, _user_blob())
    r = c.get("/api/v1/fhir/Observation", headers=spoof)
    assert r.get_json()["total"] == 0


@pytest.mark.parametrize("spoof", [
    {"X-Is-Admin": "1"},
    {"X-Org-Guids": ORG_B},
])
def test_events_ignores_scope_headers_from_an_sso_user(sso_app, monkeypatch,
                                                       spoof):
    _seed(sso_app)
    c = sso_app.test_client()
    _login(c, monkeypatch, _user_blob(ORG_A))
    r = c.get("/api/v1/fhir/events?since=0", headers=spoof)
    assert r.status_code == 200
    units = {e["org_guid"] for e in r.get_json()["events"]}
    assert units == {ORG_A}


def test_events_with_no_unit_and_a_header_is_empty(sso_app, monkeypatch):
    _seed(sso_app)
    c = sso_app.test_client()
    _login(c, monkeypatch, _user_blob())
    r = c.get("/api/v1/fhir/events?since=0", headers={"X-Org-Guids": ORG_B})
    assert r.get_json()["count"] == 0


def test_a_service_key_caller_still_reads_everything(sso_app):
    """Service contracts are unchanged: a valid key is organisation-blind."""
    _seed(sso_app)
    r = sso_app.test_client().get("/api/v1/fhir/Observation", headers=SIM)
    assert r.get_json()["total"] == 2


# ---------------------------------------------------------------------------
# DEBT-26 — FHIR writes: services and SU only
# ---------------------------------------------------------------------------

def _bundle():
    return {"resourceType": "Bundle", "type": "batch", "entry": [
        {"resource": _obs(PAT_A, ORG_A),
         "request": {"method": "POST", "url": "Observation"}}]}


@pytest.mark.parametrize("method,path,body", [
    ("post", "/api/v1/fhir/Observation", _obs(PAT_A, ORG_A)),
    ("put", "/api/v1/fhir/Observation/some-guid",
     {**_obs(PAT_A, ORG_A), "id": "some-guid"}),
    ("post", "/api/v1/fhir/Bundle", _bundle()),
])
def test_a_non_su_sso_user_cannot_write_fhir(sso_app, monkeypatch, method,
                                             path, body):
    c = sso_app.test_client()
    _login(c, monkeypatch, _user_blob(ORG_A))
    r = getattr(c, method)(path, json=body, headers={"X-Is-Admin": "1"})
    assert r.status_code == 403, r.get_json()
    assert r.get_json()["resourceType"] == "OperationOutcome"
    with sso_app.app_context():
        assert live_model("Observation").query.count() == 0


def test_an_su_sso_user_may_write_fhir(sso_app, monkeypatch):
    c = sso_app.test_client()
    _login(c, monkeypatch, SU_BLOB)
    r = c.post("/api/v1/fhir/Observation", json=_obs(PAT_A, ORG_A))
    assert r.status_code == 201, r.get_json()


def test_a_write_service_key_may_write_fhir(sso_app):
    r = sso_app.test_client().post("/api/v1/fhir/Observation",
                                   json=_obs(PAT_A, ORG_A), headers=SIM)
    assert r.status_code == 201, r.get_json()


# ---------------------------------------------------------------------------
# DEBT-26 — the mirror target (cdr2) refuses every non-mirror FHIR write
# ---------------------------------------------------------------------------

@pytest.fixture
def mirror_target():
    return _sso_app(MIRROR_TARGET_KEY="mirror-target-placeholder",
                    CDR_CLINICAL_READ=False)


@pytest.mark.parametrize("method,path", [
    ("post", "/api/v1/fhir/Observation"),
    ("post", "/api/v1/fhir/Patient"),
    ("post", "/api/v1/fhir/AllergyIntolerance"),
    ("post", "/api/v1/fhir/Flag"),
    ("post", "/api/v1/fhir/Encounter"),
    ("post", "/api/v1/fhir/MedicationStatement"),
    ("post", "/api/v1/fhir/QuestionnaireResponse"),
    ("put", "/api/v1/fhir/Immunization/x-1"),
    ("put", "/api/v1/fhir/Procedure/x-2"),
    ("post", "/api/v1/fhir/Bundle"),
    ("post", "/api/v1/ingest"),
])
def test_the_mirror_target_refuses_non_mirror_writes(mirror_target, method,
                                                     path):
    r = getattr(mirror_target.test_client(), method)(
        path, json={"resourceType": path.split("/")[4]
                    if path.startswith("/api/v1/fhir/") else "x"},
        headers=SIM)
    assert r.status_code == 403
    assert r.get_json()["error"] == "mirror_only"


def test_the_register_still_writes_conditions_on_the_mirror_target(
        mirror_target):
    """icd11.pdhc's Condition writes are the documented exception."""
    r = mirror_target.test_client().post(
        "/api/v1/fhir/Condition",
        json={"resourceType": "Condition"},
        headers={"X-Source-Service": "icd11.pdhc", "X-Service-Key": ICD11_KEY})
    assert (r.get_json() or {}).get("error") != "mirror_only"


def test_the_register_cannot_write_other_types_on_the_mirror_target(
        mirror_target):
    r = mirror_target.test_client().post(
        "/api/v1/fhir/AllergyIntolerance",
        json={"resourceType": "AllergyIntolerance"},
        headers={"X-Source-Service": "icd11.pdhc", "X-Service-Key": ICD11_KEY})
    assert r.status_code == 403
    assert r.get_json()["error"] == "mirror_only"


# ---------------------------------------------------------------------------
# DEBT-27 — fail-closed configuration
# ---------------------------------------------------------------------------

#: Low-entropy on purpose: obviously not a secret, and not a placeholder the
#: guard refuses.
GOOD_SECRET = "unit-test-session-signing-value-not-used-anywhere-else"
GOOD_DB = "postgresql+psycopg2://cdr_user:unit-test-db-value@db:5432/cdr_db"


@pytest.fixture
def prod_env(monkeypatch):
    for var in ("AUTH_MODE", "CDR_ENV", "TESTING", "CAMBIO_DELIVERY_ENABLED",
                "MIRROR_SOURCE_KEY", "MIRROR_TARGET_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("FLASK_SECRET_KEY", GOOD_SECRET)
    monkeypatch.setenv("DATABASE_URL", GOOD_DB)
    return monkeypatch


def test_auth_mode_defaults_to_sso(prod_env):
    app = create_app()
    assert app.config["AUTH_MODE"] == "sso"
    assert app.config["SESSION_COOKIE_SECURE"] is True


def test_auth_mode_off_is_refused_in_production(prod_env):
    prod_env.setenv("AUTH_MODE", "off")
    with pytest.raises(RuntimeError, match="AUTH_MODE"):
        create_app()


def test_auth_mode_off_is_allowed_in_development(prod_env):
    prod_env.setenv("AUTH_MODE", "off")
    prod_env.setenv("CDR_ENV", "development")
    assert create_app().config["AUTH_MODE"] == "off"


@pytest.mark.parametrize("value", ["", "dev-secret", "change-me",
                                   "change-me-in-production", "  "])
def test_a_missing_or_placeholder_secret_key_is_refused(prod_env, value):
    prod_env.setenv("FLASK_SECRET_KEY", value)
    with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY"):
        create_app()


def test_an_unset_secret_key_is_refused(prod_env):
    prod_env.delenv("FLASK_SECRET_KEY")
    with pytest.raises(RuntimeError, match="FLASK_SECRET_KEY"):
        create_app()


@pytest.mark.parametrize("url", [
    None,
    "postgresql+psycopg2://cdr_user:change-me-in-production@db:5432/cdr_db",
    "postgresql+psycopg2://cdr_user:@db:5432/cdr_db",
    "postgresql+psycopg2://cdr_user@db:5432/cdr_db",
])
def test_a_default_or_empty_database_password_is_refused(prod_env, url):
    if url is None:
        prod_env.delenv("DATABASE_URL")
    else:
        prod_env.setenv("DATABASE_URL", url)
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        create_app()


def test_testing_mode_gets_a_random_secret_not_a_known_one():
    a = create_app({"TESTING": True, "AUTH_MODE": "off",
                    "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    assert a.config["SECRET_KEY"] and a.config["SECRET_KEY"] != "dev-secret"


def test_proxy_headers_from_nginx_are_honoured(sso_app):
    """One trusted hop: the scheme and host nginx saw reach url_for."""
    from flask import url_for
    from werkzeug.middleware.proxy_fix import ProxyFix
    assert isinstance(sso_app.wsgi_app, ProxyFix)

    seen = {}

    @sso_app.get("/auth/__proxy_probe")
    def _probe():
        seen["url"] = url_for("auth.login", _external=True)
        return ""

    sso_app.test_client().get(
        "/auth/__proxy_probe", base_url="http://127.0.0.1:9046",
        headers={"X-Forwarded-Proto": "https",
                 "X-Forwarded-Host": "cdr.pdhc.se"})
    assert seen["url"] == "https://cdr.pdhc.se/auth/login"


# ---------------------------------------------------------------------------
# DEBT-27 — ?next= and OAuth state
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    "https://evil.example/", "http://evil.example", "//evil.example/x",
    "/\\evil.example", "\\\\evil.example", "javascript:alert(1)",
    "evil.example/x", "https:/evil.example", "/ok\r\nLocation: x",
])
def test_safe_next_rejects_off_site_targets(sso_app, bad):
    with sso_app.test_request_context("/", base_url="https://cdr.pdhc.se"):
        assert safe_next(bad) == "/"


@pytest.mark.parametrize("good,want", [
    ("/", "/"), ("/fhir?x=1", "/fhir?x=1"),
    ("https://cdr.pdhc.se/docs?a=b", "/docs?a=b"),
])
def test_safe_next_keeps_same_origin_paths(sso_app, good, want):
    with sso_app.test_request_context("/", base_url="https://cdr.pdhc.se"):
        assert safe_next(good) == want


def test_login_does_not_store_an_off_site_next(sso_app):
    c = sso_app.test_client()
    r = c.get("/auth/login?next=https://evil.example/steal")
    assert r.status_code == 302
    with c.session_transaction() as s:
        assert s["sso_next"] == "/"


def test_callback_never_redirects_off_site(sso_app, monkeypatch):
    monkeypatch.setattr("app.routes.auth.validate_sso_token",
                        lambda token: dict(SU_BLOB))
    c = sso_app.test_client()
    with c.session_transaction() as s:
        s["sso_state"] = "state-123"
        s["sso_next"] = "//evil.example/x"
    r = c.get("/auth/callback?token=t&state=state-123")
    assert r.status_code == 302
    assert r.headers["Location"] == "/"


@pytest.mark.parametrize("session_state,query", [
    (None, "token=t"),                 # neither side has a state
    (None, "token=t&state="),
    ("", "token=t&state="),            # both empty
    ("state-123", "token=t"),          # missing from the callback
    ("state-123", "token=t&state=other"),
])
def test_callback_rejects_missing_or_wrong_state(sso_app, monkeypatch,
                                                 session_state, query):
    monkeypatch.setattr("app.routes.auth.validate_sso_token",
                        lambda token: dict(SU_BLOB))
    c = sso_app.test_client()
    if session_state is not None:
        with c.session_transaction() as s:
            s["sso_state"] = session_state
    r = c.get(f"/auth/callback?{query}")
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/auth/login")
    with c.session_transaction() as s:
        assert "sso_token" not in s
