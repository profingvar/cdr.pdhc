"""T-0013: a Clinical Note never leaves for Cambio. Synthetic data only."""
from __future__ import annotations

import copy
import json
import logging
import uuid
from unittest.mock import patch

import pytest

from app import db
from app.models import AuditLog, CambioDeliveryLog, FhirResource, IngestRaw
from app.services import cambio_worker
from app.services.cambio_client import CambioClient
from app.services.cambio_exclusions import CLINICAL_NOTE
from tests.test_clinical_note_t0013 import (
    CATEGORY_ONLY, GATEWAY, LOINC_ONLY, ORG, SIM, ingest, note)
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate  # noqa: F401

DOOR = {"X-Source-Service": "dashboard.pdhc", "X-Service-Key": "test-door-key",
        "X-Operator-User-Guid": ORG, "X-Patient-Org-Guid": ORG}


def secret_note(**extra):
    return note(text="SECRETTEXT", header="SECRETHEADER", **extra)


def lab(**extra):
    return {"resourceType": "Observation", "id": str(uuid.uuid4()), "status": "final",
            "subject": {"reference": f"Patient/{uuid.uuid4()}"},
            "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
            "effectiveDateTime": "2026-12-30T08:00:00+00:00",
            "valueQuantity": {"value": 80, "unit": "kg"}, **extra}


def logs():
    db.session.expire_all()
    return CambioDeliveryLog.query.order_by(CambioDeliveryLog.created_at).all()


def cycle(app, monkeypatch):
    """One worker run with delivery ON: (patients created, bodies sent)."""
    monkeypatch.setitem(app.config, "CAMBIO_DELIVERY_ENABLED", True)
    with patch.object(CambioClient, "ensure_patient", return_value="cp") as ensure, \
         patch.object(CambioClient, "deliver_fhir_observation", return_value="f") as send:
        cambio_worker.run_delivery_cycle(app)
    return ensure.call_count, [c.args[0] for c in send.call_args_list]


# --- nothing is queued --------------------------------------------------------------

def test_ingest_logs_a_note_as_skipped_with_metadata_only(client):
    assert ingest(client, secret_note()).status_code == 202
    (entry,) = logs()
    assert (entry.status, entry.last_error) == ("skipped", CLINICAL_NOTE)
    (audit,) = AuditLog.query.filter_by(event_type="ingest.accepted")
    assert audit.payload_snapshot["cambio_eligible"] is False


@pytest.mark.parametrize("markers", [LOINC_ONLY, CATEGORY_ONLY])
def test_one_marker_is_enough_to_be_held_back(client, app, monkeypatch, markers):
    fhir = secret_note(**markers)
    assert ingest(client, fhir).status_code == 202
    queue_by_hand(fhir)
    assert cycle(app, monkeypatch) == (0, [])
    assert [(e.status, e.last_error) for e in logs()] == [("skipped", CLINICAL_NOTE)] * 2
    with pytest.raises(ValueError):
        CambioClient.deliver_fhir_observation(fhir, "cp")


def test_a_batch_queues_the_measurement_and_not_the_note(client):
    items = [{"patient_guid": str(uuid.uuid4()), "fhir_resource": f}
             for f in (secret_note(), lab())]
    client.post("/api/v1/ingest/batch", headers=GATEWAY, json=items)
    assert sorted((e.status, e.last_error) for e in logs()) == [
        ("pending", None), ("skipped", CLINICAL_NOTE)]


def test_the_fhir_route_and_the_journal_door_queue_nothing(client, app, fake_canon,  # noqa: F811
                                                           monkeypatch):
    monkeypatch.setitem(app.config, "DASHBOARD_JOURNAL_WRITE_KEY", "test-door-key")
    b = secret_note()
    assert client.post("/api/v1/fhir/Observation", json=b, headers=SIM).status_code == 201
    assert client.put(f"/api/v1/fhir/Observation/{b['id']}", headers=SIM,
                      json={**b, "status": "amended"}).status_code == 200
    r = client.post("/api/v1/record/fhir/Observation", json=secret_note(), headers=DOOR)
    assert r.status_code == 201, r.get_json()
    assert logs() == []


def test_no_later_version_is_queued_even_without_the_notes_codes(client):
    b = secret_note()
    assert ingest(client, b).status_code == 202
    assert ingest(client, {**b, "status": "corrected", "valueString": "x"}).status_code == 202
    bare = {**copy.deepcopy(b), "status": "corrected", "category": [],
            "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]}}
    assert ingest(client, bare).status_code == 202
    assert [(e.status, e.last_error) for e in logs()] == [("skipped", CLINICAL_NOTE)] * 3


def test_an_ordinary_observation_and_its_correction_are_still_queued(client):
    b = lab()
    assert ingest(client, b).status_code == 202
    assert ingest(client, {**b, "status": "corrected",
                           "valueQuantity": {"value": 81}}).status_code == 202
    assert [(e.status, e.last_error) for e in logs()] == [("pending", None)] * 2


# --- nothing is sent ------------------------------------------------------------------

def queue_by_hand(fhir):
    """A row put in the queue by something other than today's ingest."""
    pid = fhir["subject"]["reference"].split("/")[1]
    raw = IngestRaw(source_service="gateway.pdhc", patient_guid=pid, payload_json={},
                    payload_hash=uuid.uuid4().hex, source_type="fhir")
    db.session.add(raw)
    db.session.flush()
    row = FhirResource(ingest_raw_guid=raw.guid, patient_guid=pid, resource_json=fhir,
                       resource_type="Observation", source_service="gateway.pdhc")
    db.session.add(row)
    db.session.flush()
    db.session.add(CambioDeliveryLog(ingest_raw_guid=raw.guid, patient_guid=pid,
                                     fhir_resource_guid=row.guid, delivery_type="fhir",
                                     status="pending"))
    db.session.commit()


def test_the_worker_skips_a_queued_note_before_touching_cambio(client, app, monkeypatch,
                                                              caplog):
    caplog.set_level(logging.DEBUG)
    measurement = lab()
    queue_by_hand(secret_note())
    queue_by_hand(measurement)
    patients, sent = cycle(app, monkeypatch)
    assert patients == 1 and sent == [measurement]        # the control goes through
    assert sorted((e.status, e.attempt_count) for e in logs()) == [
        ("delivered", 1), ("skipped", 0)]
    assert "SECRET" not in caplog.text
    assert "SECRET" not in json.dumps([e.last_error for e in logs()])


def test_a_retry_does_not_release_a_note(client, app, monkeypatch):
    ingest(client, secret_note())
    (entry,) = logs()
    entry.status = "failed"
    db.session.commit()
    assert client.post("/api/v1/cambio/retry").get_json() == {"retried": 1}
    assert cycle(app, monkeypatch) == (0, [])
    assert [(e.status, e.last_error) for e in logs()] == [("skipped", CLINICAL_NOTE)]


def test_the_client_itself_refuses_a_note(app):
    with patch("app.services.cambio_client.requests.post") as post:
        with pytest.raises(ValueError) as err:
            CambioClient.deliver_fhir_observation(secret_note(), "cp")
    assert not post.called and str(err.value) == CLINICAL_NOTE
