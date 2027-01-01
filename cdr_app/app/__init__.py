"""cdr.pdhc — Clinical Data Repository for the PDHC platform."""
import os
import logging
from urllib.parse import urlsplit

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate

db = SQLAlchemy()
migrate = Migrate()

logger = logging.getLogger(__name__)


def create_app(config_override=None):
    app = Flask(__name__)

    # DEBT-27 / INV-04: no credential fallbacks. An unset DATABASE_URL or
    # FLASK_SECRET_KEY stays empty here and _refuse_insecure_config() below
    # stops the app outside testing/development, instead of booting on a
    # well-known placeholder.
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get("DATABASE_URL", "")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET_KEY", "")

    # Cambio sandbox config
    app.config["CAMBIO_DELIVERY_ENABLED"] = os.environ.get("CAMBIO_DELIVERY_ENABLED", "false").lower() == "true"
    app.config["CAMBIO_CLIENT_ID"] = os.environ.get("CAMBIO_CLIENT_ID", "")
    app.config["CAMBIO_CLIENT_SECRET"] = os.environ.get("CAMBIO_CLIENT_SECRET", "")
    app.config["CAMBIO_TOKEN_URL"] = os.environ.get("CAMBIO_TOKEN_URL", "")
    app.config["CAMBIO_BASE_URL"] = os.environ.get("CAMBIO_BASE_URL", "")
    app.config["CAMBIO_TENANT"] = os.environ.get("CAMBIO_TENANT", "sandbox-dev")
    app.config["CAMBIO_COMMISSION_HSA_ID"] = os.environ.get("CAMBIO_COMMISSION_HSA_ID", "")
    app.config["CAMBIO_HEALTHCARE_UNIT_HSA_ID"] = os.environ.get("CAMBIO_HEALTHCARE_UNIT_HSA_ID", "")
    app.config["CAMBIO_HEALTHCARE_PROVIDER_HSA_ID"] = os.environ.get("CAMBIO_HEALTHCARE_PROVIDER_HSA_ID", "")
    app.config["CAMBIO_ORG_ID"] = os.environ.get("CAMBIO_ORG_ID", "")

    # SSO config
    # DEBT-27 / INV-04: fail closed. Unset means SSO; "off" (a dev SU user
    # for every request) is refused outside testing/development below.
    app.config["AUTH_MODE"] = (os.environ.get("AUTH_MODE", "").strip().lower()
                               or "sso")
    app.config["SSO_BASE_URL"] = os.environ.get("SSO_BASE_URL", "")
    app.config["SSO_CLIENT_ID"] = os.environ.get("SSO_CLIENT_ID", "")
    app.config["SSO_CLIENT_SECRET"] = os.environ.get("SSO_CLIENT_SECRET", "")
    app.config["SSO_CALLBACK_URL"] = os.environ.get("SSO_CALLBACK_URL", "")

    # ---- #816: session cookie hardening ------------------------------
    # This cookie carries the SSO token and the access blob, on a service
    # that holds clinical data. nginx terminates TLS and proxies plain HTTP
    # to gunicorn, so Flask sees an http request and cannot infer Secure; it
    # has to be set deliberately. The vhost's `return 301 https://` does not
    # close the gap — a browser holding a non-Secure cookie attaches it to
    # the cleartext request and only THEN gets the redirect. HSTS prevents
    # that first request and is absent from cdr.pdhc.se.conf (operator-only,
    # #816 Part B).
    #
    # This file is the codebase of cdr1, cdr2 AND cdr3, so one edit covers
    # all three.
    #
    # SESSION_COOKIE_SECURE in the environment overrides it, for debugging a
    # logged-in page on 127.0.0.1:9046 through an ssh forward, which is plain
    # HTTP. An EMPTY value counts as unset, not false.
    _cookie_secure = os.environ.get("SESSION_COOKIE_SECURE", "").strip()
    app.config["SESSION_COOKIE_SECURE"] = (
        _cookie_secure.lower() in ("1", "true", "yes") if _cookie_secure
        else app.config["AUTH_MODE"] != "off")
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    # 'Lax', NOT 'Strict', and load-bearing: SSO login finishes with a
    # top-level GET redirect from sso.pdhc.se back to SSO_CALLBACK_URL
    # above. Lax sends the cookie on a top-level navigation; Strict
    # withholds it and breaks login with no error anyone can read.
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

    # Service keys for inbound from gateways
    app.config["GATEWAY_PDHC_SERVICE_KEY"] = os.environ.get("GATEWAY_PDHC_SERVICE_KEY", "")
    # icd11.pdhc projects a FHIR Condition per diagnosis episode (WRITE).
    # Empty admits nobody: KNOWN_FHIR_SERVICES names the identity, and the
    # key is what lets it in. Both are needed.
    app.config["ICD11_PDHC_SERVICE_KEY"] = os.environ.get("ICD11_PDHC_SERVICE_KEY", "")
    # TWOGATE_PDHC_SERVICE_KEY was read here until #732 removed the 2gate.pdhc
    # ingest identity (never built). Nothing reads it now, so the variable is
    # inert wherever it is still set; unset it on any instance that has it.
    app.config["SIM_PDHC_SERVICE_KEY"] = os.environ.get("SIM_PDHC_SERVICE_KEY", "")
    app.config["DASHBOARD_PDHC_SERVICE_KEY"] = os.environ.get("DASHBOARD_PDHC_SERVICE_KEY", "")
    # #541 — analyse.pdhc's read identity (extracted analyse-layer reader).
    app.config["ANALYSE_PDHC_SERVICE_KEY"] = os.environ.get("ANALYSE_PDHC_SERVICE_KEY", "")

    # #1044: the patient app's key for ONE route, GET
    # /api/v1/reviews/by-patient/<guid> (app/api/reviews.py owns the
    # allowlist). Deliberately NOT a KNOWN_FHIR_SERVICES entry: that would
    # grant the whole FHIR surface. Empty admits nobody.
    app.config["PATIENTAPP_PDHC_SERVICE_KEY"] = os.environ.get("PATIENTAPP_PDHC_SERVICE_KEY", "")
    # #1054: record.pdhc. Reads /api/v1/fhir/* (read-only entry in
    # KNOWN_FHIR_SERVICES) for its lab-report export. It wrote through
    # /api/v1/record until #1064 step 6; that door no longer admits it.
    # cdr1 only (D1); empty admits nobody.
    app.config["RECORD_PDHC_SERVICE_KEY"] = os.environ.get("RECORD_PDHC_SERVICE_KEY", "")
    # #1070: eps.pdhc reads Conditions (read-only, Condition paths only). Set on
    # cdr2 (D2: icd11's register); empty elsewhere admits nobody.
    app.config["EPS_PDHC_SERVICE_KEY"] = os.environ.get("EPS_PDHC_SERVICE_KEY", "")
    # #1064: dashboard.pdhc's WRITE key for /api/v1/record (the journal moved
    # there). Its own key, not DASHBOARD_PDHC_SERVICE_KEY, so a leaked read key
    # can never write. Empty = the door admits dashboard nobody (D1: cdr1 only).
    app.config["DASHBOARD_JOURNAL_WRITE_KEY"] = os.environ.get("DASHBOARD_JOURNAL_WRITE_KEY", "")
    # Operator 2026-12-02: eps.pdhc's "Ändra patientsammanfattning" writes
    # alert information here (AllergyIntolerance/Flag only, WRITER_TYPES).
    app.config["EPS_RECORD_WRITE_KEY"] = os.environ.get("EPS_RECORD_WRITE_KEY", "")

    # Read-side lockdown (#293). When true, only X-Source-Service:
    # dashboard.pdhc is permitted on read endpoints. Ingest paths are
    # public and unaffected. cdr1 (cdr.pdhc.se) deliberately ships
    # false because gateway writes to cdr1 directly per SSOT; cdr2-5
    # + cdr_6 ship true so analyse is the sole reader of those.
    app.config["CDR_READ_LOCKDOWN"] = (
        os.environ.get("CDR_READ_LOCKDOWN", "").lower() in ("1", "true", "yes")
    )

    # #944: the clinical read surface (#468, /api/v1/clinical/*) belongs to the
    # CLINICAL repository only. cdr2/cdr3 are analysis repositories and never
    # registered it — by hand-edited copies of this file, which is how they
    # drifted into a separate codebase. One codebase now, the role is config:
    # default ON (cdr1 unchanged); analysis CDRs set CDR_CLINICAL_READ=false.
    # Unset means the default, never "off": an analysis CDR that loses the key
    # gains a surface it should not have, so set it explicitly there.
    app.config["CDR_CLINICAL_READ"] = (
        os.environ.get("CDR_CLINICAL_READ", "true").strip().lower()
        not in ("0", "false", "no", "off")
    )

    # Canonicalisation: when sim emits FHIR resources whose
    # coding[0].system = https://plan.pdhc.se/Concept, the canonicaliser
    # short-circuits the xlate hop and trusts plan.pdhc as the authority.
    # STRICT_CANONICALISATION=false additionally relaxes the plan-validate
    # step on transient unreachability so seeding doesn't deadlock if
    # plan.pdhc is briefly unreachable.
    app.config["PLAN_BASE_URL"] = os.environ.get("PLAN_BASE_URL", "")
    # #422 — consent verdicts (analysis-filter) come from ips.pdhc, being
    # renamed eps.pdhc (#1024): EPS_* is read first, IPS_* is the deprecated
    # fallback, and both unset stays "" (no default, #833). The config KEYS
    # keep their IPS_* names; only the environment names moved.
    from .services.eps_settings import eps_env
    app.config["IPS_BASE_URL"] = eps_env("BASE_URL")
    app.config["STRICT_CANONICALISATION"] = (
        os.environ.get("STRICT_CANONICALISATION", "true").lower() in ("true", "1", "yes")
    )

    # The pseudonymised mirror (app/api/mirror.py). SOURCE belongs on the
    # clinical CDR, TARGET on the analysis CDR that receives the copy. Empty
    # admits nobody; the pseudonym key itself is never given to a CDR.
    app.config["MIRROR_SOURCE_KEY"] = os.environ.get("MIRROR_SOURCE_KEY", "")
    app.config["MIRROR_TARGET_KEY"] = os.environ.get("MIRROR_TARGET_KEY", "")

    # T-0039: simulated runs the mirror may copy, by exact sim_run_id, comma
    # separated. Empty (the default) admits none. Read through
    # services/synthetic.allowed_mirror_runs; never consulted for Cambio.
    app.config["CDR_ALLOW_MIRROR_SIM_RUN_IDS"] = os.environ.get(
        "CDR_ALLOW_MIRROR_SIM_RUN_IDS", "")

    # CDR_ENV: "production" unless set. Only "development" / "testing" relax
    # the startup guard below (local runs without SSO or a real secret).
    app.config["CDR_ENV"] = (os.environ.get("CDR_ENV", "").strip().lower()
                             or "production")

    if config_override:
        app.config.update(config_override)

    _refuse_insecure_config(app)
    if not app.config.get("SECRET_KEY"):
        # Only reachable in testing/development (the guard above refused
        # everywhere else): a random per-process key, never a known string.
        import secrets
        app.config["SECRET_KEY"] = secrets.token_hex(32)

    # nginx terminates TLS and proxies to gunicorn on 127.0.0.1: trust ONE
    # proxy hop for the client address, scheme and host, so url_for(...,
    # _external=True) and redirects say https://<public host>.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    from .api.mirror import bp as mirror_bp, check_roles as check_mirror_roles
    check_mirror_roles(app)
    app.register_blueprint(mirror_bp, url_prefix="/api/v1/mirror")

    db.init_app(app)
    migrate.init_app(app, db)

    from .auth import install_request_loader, register_cli
    install_request_loader(app)
    from .api.mirror import guard_mirrored_rows
    app.before_request(guard_mirrored_rows)   # after the loader: needs the caller
    register_cli(app)

    from .routes.auth import bp as auth_bp
    from .routes.views import bp as views_bp
    app.register_blueprint(auth_bp)
    app.register_blueprint(views_bp)

    from .api import (
        health_bp, ingest_bp, fhir_bp, fhir_write_bp, fhir_read_bp,
        cambio_bp, provenance_bp, stats_bp, clinical_read_bp,
    )
    app.register_blueprint(health_bp)
    app.register_blueprint(ingest_bp, url_prefix="/api/v1")
    app.register_blueprint(fhir_bp, url_prefix="/api/v1/fhir")
    app.register_blueprint(fhir_write_bp, url_prefix="/api/v1/fhir")
    app.register_blueprint(fhir_read_bp, url_prefix="/api/v1/fhir")
    app.register_blueprint(cambio_bp, url_prefix="/api/v1/cambio")
    app.register_blueprint(provenance_bp, url_prefix="/api/v1")
    # #292 shim — see api/__init__.py for the rationale.
    app.register_blueprint(stats_bp, url_prefix="/api/v1")
    # #468 / #462 D6 — care-delivery read surface for the clinical dashboard.
    # Registered on the clinical repository only (#944, see CDR_CLINICAL_READ).
    if app.config["CDR_CLINICAL_READ"]:
        app.register_blueprint(clinical_read_bp, url_prefix="/api/v1/clinical")
        # #1044: the review queue for patient-reported EPS answers is care
        # delivery too, so it follows the same role flag. An analysis CDR has
        # no review routes, and its ingest refuses `review_required` by name
        # (ingest_pipeline): a pending answer nobody can review is a dead end.
        from .api.reviews import bp as reviews_bp
        app.register_blueprint(reviews_bp, url_prefix="/api/v1/reviews")

    # #984: the read log takes refusals made upstream (icd11), and a
    # break-glass read whose log write failed is withheld (after_request).
    from .api.read_audit_events import bp as read_audit_events_bp
    app.register_blueprint(read_audit_events_bp, url_prefix="/api/v1")
    # #1045: one patient's access log, for a person (loggkontroll). On every
    # CDR: each holds its own read log.
    from .api.access_log import bp as access_log_bp
    app.register_blueprint(access_log_bp, url_prefix="/api/v1")
    # #1054: the journal's write door (dashboard.pdhc since #1064). On every
    # CDR; the key decides (D1: set on cdr1 only).
    from .api.record_write import bp as record_write_bp
    app.register_blueprint(record_write_bp, url_prefix="/api/v1/record")
    # #1059: everything this CDR holds about one patient, for record.pdhc's
    # extract (plans/record_pdhc_extract_contract.md). On every CDR.
    from .api.patient_extract import bp as patient_extract_bp
    app.register_blueprint(patient_extract_bp, url_prefix="/api/v1")
    # 2026-11-19: external read door (time-limited sso read grants).
    from .api.external_read import bp as external_read_bp
    app.register_blueprint(external_read_bp, url_prefix="/external/v1")
    from .services.read_audit import install as install_read_audit
    install_read_audit(app)

    # Start Cambio delivery scheduler if enabled
    if app.config["CAMBIO_DELIVERY_ENABLED"] and not app.config.get("TESTING"):
        _start_delivery_scheduler(app)

    return app


#: Values that are known, published placeholders, never real secrets.
_PLACEHOLDER_SECRETS = frozenset({
    "", "dev", "dev-secret", "secret", "changeme", "change-me",
    "change-me-in-production", "changeit", "please-change", "replace-me",
    "test", "password", "xxx",
})


def _is_placeholder(value) -> bool:
    v = (value or "").strip().lower()
    return v in _PLACEHOLDER_SECRETS or v.startswith("change-me")


def _refuse_insecure_config(app) -> None:
    """DEBT-27 / INV-04: refuse to start on an insecure configuration.

    Outside testing (``TESTING``) and development (``CDR_ENV=development`` or
    ``testing``) the app will not run with AUTH_MODE=off, an empty or
    placeholder FLASK_SECRET_KEY, or a DATABASE_URL that is empty or carries
    an empty or placeholder password. Raising here stops gunicorn from
    booting, which is the fail-closed direction: a CDR that cannot start is
    visible; one that runs with every visitor as SU is not.
    """
    if app.config.get("TESTING") or app.config.get("CDR_ENV") in (
            "development", "testing"):
        return
    problems = []
    mode = app.config.get("AUTH_MODE")
    if mode not in ("sso",):
        problems.append(f"AUTH_MODE={mode!r} (only 'sso' outside development)")
    if _is_placeholder(app.config.get("SECRET_KEY")):
        problems.append("FLASK_SECRET_KEY is empty or a placeholder")
    uri = app.config.get("SQLALCHEMY_DATABASE_URI") or ""
    if not uri:
        problems.append("DATABASE_URL is unset")
    elif not uri.startswith("sqlite"):
        try:
            password = urlsplit(uri).password
        except ValueError:
            password = None
        if _is_placeholder(password):
            problems.append("DATABASE_URL has an empty or placeholder password")
    if problems:
        raise RuntimeError(
            "refusing to start (INV-04 fail-closed): " + "; ".join(problems)
            + ". Set CDR_ENV=development only for a local, non-production run.")


def _start_delivery_scheduler(app):
    """Start background APScheduler for Cambio delivery cycles."""
    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        from app.services.cambio_worker import run_delivery_cycle

        scheduler = BackgroundScheduler()
        scheduler.add_job(
            run_delivery_cycle,
            "interval",
            seconds=60,
            args=[app],
            id="cambio_delivery",
            replace_existing=True,
        )
        scheduler.start()
        logger.info("Cambio delivery scheduler started (60s interval)")
    except Exception as e:
        logger.warning("Could not start Cambio delivery scheduler: %s", e)
