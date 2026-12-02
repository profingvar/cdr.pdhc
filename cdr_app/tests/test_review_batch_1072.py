"""#1072: bulk vidimering - POST /api/v1/reviews/approve-batch.

All or nothing, the operator's bearer only, doctor/nurse at EACH row's care
unit, pending v1 originals only, one `review.approved` audit per row with a
shared batch_id. Every gate goes through the real route with AUTH_MODE=sso;
only the HTTP call to sso.pdhc is replaced (as in test_review_1044).
"""
from __future__ import annotations

import uuid

import pytest

from app import db
from app.models import AuditLog
from app.models.resources import live_model
from app.services import review as rv
from tests.test_card_1049 import _send as _send_card
from tests.test_review_1044 import (BLOBS, GATEWAY, PATIENTAPP, PATIENTAPP_KEY,
                                    SIM, UNIT_A, UNIT_B, _bearer, _ingest)

Obs = live_model("Observation")
URL = "/api/v1/reviews/approve-batch"


@pytest.fixture(autouse=True)
def _sso_on(app, monkeypatch):
    from app import auth
    monkeypatch.setitem(app.config, "AUTH_MODE", "sso")
    monkeypatch.setitem(app.config, "PATIENTAPP_PDHC_SERVICE_KEY", PATIENTAPP_KEY)
    monkeypatch.setattr(auth, "validate_sso_token", lambda token: BLOBS.get(token))


@pytest.fixture(autouse=True)
def _isolate(app):
    from app.models.history_guard import history_purge

    def _wipe():
        with app.app_context():
            db.session.rollback()
        with app.app_context(), history_purge(db.session):
            for table in ("clinical_context", "observation", "observation_history",
                          "fhir_resources", "cambio_delivery_log", "audit_log",
                          "dedupe_registry", "change_feed", "ingest_raw"):
                db.session.execute(db.text(f"DELETE FROM {table}"))
    _wipe()
    yield
    _wipe()


def _pending_v1(client, n, unit=UNIT_A):
    return [_ingest(client, unit=unit, value=f"Svar {i}")[0] for i in range(n)]


def _state():
    """(statuses by guid, endorsement count, approved audits)."""
    db.session.expire_all()
    rows = Obs.query.filter(Obs.review_status.isnot(None)).all()
    ends = Obs.query.filter(Obs.endorses_guid.isnot(None)).count()
    audits = AuditLog.query.filter_by(event_type="review.approved").all()
    return {r.guid: r.review_status for r in rows}, ends, audits


def _nothing_written(guids):
    statuses, ends, audits = _state()
    assert all(statuses[g] == "pending" for g in guids if g in statuses)
    assert ends == 0 and audits == []


# ---------------------------------------------------------------------------
# success
# ---------------------------------------------------------------------------

def test_a_doctor_approves_N_rows_in_one_batch(client):
    guids = _pending_v1(client, 3)
    r = client.post(URL, json={"guids": guids + [guids[0]]},   # a duplicate
                    headers=_bearer("doctor-a"))
    assert r.status_code == 200, r.get_json()
    out = r.get_json()
    assert [a["guid"] for a in out["approved"]] == guids        # deduped, in order
    statuses, ends, audits = _state()
    assert all(statuses[g] == "endorsed" for g in guids)
    assert ends == 3
    # one review.approved per row, all with the one batch_id
    assert len(audits) == 3
    assert {a.payload_snapshot["batch_id"] for a in audits} == {out["batch_id"]}
    assert {a.payload_snapshot["original_guid"] for a in audits} == set(guids)
    assert {a.payload_snapshot["endorsement_guid"] for a in audits} == \
        {a["endorsement_guid"] for a in out["approved"]}
    assert all(a.actor_guid == BLOBS["doctor-a"]["user_guid"] for a in audits)
    for a in out["approved"]:
        end = db.session.get(Obs, a["endorsement_guid"])
        assert end.endorses_guid == a["guid"] and end.data_origin is None


def test_the_single_row_approve_audit_carries_no_batch_id(client):
    (guid,) = _pending_v1(client, 1)
    assert client.post(f"/api/v1/reviews/{guid}/approve",
                       headers=_bearer("nurse-a")).status_code == 201
    (a,) = _state()[2]
    assert "batch_id" not in a.payload_snapshot


# ---------------------------------------------------------------------------
# all or nothing
# ---------------------------------------------------------------------------

def test_one_FOREIGN_row_refuses_the_whole_batch(client):
    mine = _pending_v1(client, 2)
    (foreign,) = _pending_v1(client, 1, unit=UNIT_B)
    r = client.post(URL, json={"guids": mine + [foreign]},
                    headers=_bearer("doctor-a"))
    assert r.status_code == 403
    assert r.get_json()["refused"] == [{"guid": foreign, "reason": "forbidden"}]
    _nothing_written(mine + [foreign])
    (denied,) = AuditLog.query.filter_by(event_type="review.denied").all()
    assert denied.payload_snapshot["target_guid"] == foreign
    assert denied.payload_snapshot["why"] == "not_affiliated"
    assert denied.payload_snapshot["batch_id"]
    assert denied.data_subject_guid is None


def test_an_unknown_guid_answers_the_same_flat_refusal(client):
    mine = _pending_v1(client, 2)
    ghost = str(uuid.uuid4())
    r = client.post(URL, json={"guids": mine + [ghost]}, headers=_bearer("doctor-a"))
    assert r.status_code == 403
    assert r.get_json()["refused"] == [{"guid": ghost, "reason": "forbidden"}]
    _nothing_written(mine)
    (denied,) = AuditLog.query.filter_by(event_type="review.denied").all()
    assert denied.payload_snapshot["why"] == "not_found"


def test_one_ALREADY_DECIDED_row_refuses_the_whole_batch(client):
    guids = _pending_v1(client, 3)
    assert client.post(f"/api/v1/reviews/{guids[1]}/reject", json={"reason": "fel"},
                       headers=_bearer("doctor-a")).status_code == 200
    r = client.post(URL, json={"guids": guids}, headers=_bearer("doctor-a"))
    assert r.status_code == 409
    assert r.get_json()["refused"] == [{"guid": guids[1], "reason": "already_decided"}]
    statuses, ends, audits = _state()
    assert statuses[guids[0]] == statuses[guids[2]] == "pending"
    assert ends == 0 and audits == []


def test_one_CARD_row_refuses_the_whole_batch(client):
    guids = _pending_v1(client, 2)
    card = _send_card(client, patient=str(uuid.uuid4()), version=str(uuid.uuid4()))
    r = client.post(URL, json={"guids": guids + [card]}, headers=_bearer("doctor-a"))
    assert r.status_code == 409
    assert r.get_json()["refused"] == [{"guid": card, "reason": "card_row"}]
    _nothing_written(guids + [card])


def test_a_concurrent_decision_inside_the_batch_rolls_back_every_row(app, client):
    """The service itself is all-or-nothing: if the flip of a LATER row
    matches nothing, the earlier rows' endorsements are not kept."""
    guids = _pending_v1(client, 3)
    doc = BLOBS["doctor-a"]
    unit = rv.may_decide(doc, UNIT_A)
    with app.test_request_context("/"):
        rows = [db.session.get(Obs, g) for g in guids]
        # someone else decides the last row after the route's check
        db.session.execute(Obs.__table__.update()
                           .where(Obs.guid == guids[2])
                           .values(review_status="rejected"))
        db.session.commit()
        with pytest.raises(rv.AlreadyDecided):
            rv.approve_batch([(r, unit) for r in rows],
                             actor={"user_guid": doc["user_guid"], "name": "D"},
                             batch_id="b-1")
    statuses, ends, audits = _state()
    assert statuses[guids[0]] == statuses[guids[1]] == "pending"
    assert ends == 0 and audits == []


# ---------------------------------------------------------------------------
# input and the door
# ---------------------------------------------------------------------------

def test_more_than_200_guids_is_400_and_nothing_is_written(client):
    (guid,) = _pending_v1(client, 1)
    guids = [guid] + [str(uuid.uuid4()) for _ in range(rv.MAX_BATCH)]
    r = client.post(URL, json={"guids": guids}, headers=_bearer("doctor-a"))
    assert r.status_code == 400 and r.get_json()["error"] == "too_many"
    _nothing_written([guid])


@pytest.mark.parametrize("body", [None, {}, {"guids": []}, {"guids": "x"},
                                  {"guids": [1, 2]}, {"guids": [""]}])
def test_a_malformed_body_is_400(client, body):
    r = client.post(URL, json=body, headers=_bearer("doctor-a"))
    assert r.status_code == 400 and r.get_json()["error"] == "invalid_guids"


def test_no_bearer_is_401(client):
    guids = _pending_v1(client, 2)
    r = client.post(URL, json={"guids": guids})
    assert r.status_code == 401
    _nothing_written(guids)


@pytest.mark.parametrize("headers", [GATEWAY, SIM, PATIENTAPP])
def test_a_service_key_cannot_decide(client, headers):
    guids = _pending_v1(client, 2)
    r = client.post(URL, json={"guids": guids}, headers=headers)
    assert r.status_code == 401
    _nothing_written(guids)


@pytest.mark.parametrize("who,status", [("admin", 403), ("nurse-b", 403),
                                        ("othercare-a", 403), ("patient", 403),
                                        ("mustchange", 403)])
def test_who_may_not_decide_writes_nothing(client, who, status):
    guids = _pending_v1(client, 2)
    r = client.post(URL, json={"guids": guids}, headers=_bearer(who))
    assert r.status_code == status
    _nothing_written(guids)


def test_the_queue_item_carries_a_display_text(client):
    (guid,) = _pending_v1(client, 1)
    items = client.get("/api/v1/reviews", headers=_bearer("doctor-a")).get_json()["items"]
    (it,) = [i for i in items if i["guid"] == guid]
    assert it["display"] == "Svar 0" and it["label"] == "Allergi mot"
