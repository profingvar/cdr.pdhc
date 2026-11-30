"""#1065 step 8: a vårdplansnotering through the journal's write door.

dashboard.pdhc writes a care-plan note as a ClinicalImpression whose
supportingInfo carries ONLY a logical reference — identifier
`https://request.pdhc.se/fhir/CarePlan|<guid>` — because the CarePlan lives in
request.pdhc, not in cdr1 (a literal `CarePlan/<id>` would resolve here, where
nothing is; the same reason as the decisions' Condition links, #984/#985).

The plan asked for proof that cdr1 takes such a body: this file is that proof,
through the real door (no cdr code changed by #1065). Synthetic GUIDs only.
"""
from __future__ import annotations

from app import db
from app.models.resources import history_model, live_model
from tests.test_record_writers_1064 import (DASH, _h, _keys, _post, _wipe, P)  # noqa: F401
from tests.test_fhir_write import clean_tables, fake_canon  # noqa: F401
from tests.test_review_1044 import _isolate  # noqa: F401

CAREPLAN_SYSTEM = "https://request.pdhc.se/fhir/CarePlan"
CAREPLAN = "c4e9a1a0-1065-4000-8000-000000000001"


def _vardplan(pid, enc, text="Vårdplan diabetes: följ upp HbA1c om tre månader."):
    return {"resourceType": "ClinicalImpression", "status": "completed",
            "description": "Vårdplansnotering",
            "subject": {"reference": f"Patient/{pid}"},
            "encounter": {"reference": f"Encounter/{enc}"},
            "effectiveDateTime": "2026-11-30T09:00:00+01:00",
            "date": "2026-11-30T09:00:00+01:00",
            "performer": {"reference": "Practitioner/d0c70000-0000-4000-8000-000000001064",
                          "display": "Doktor Test"},
            "summary": text,
            "supportingInfo": [{"identifier": {"system": CAREPLAN_SYSTEM, "value": CAREPLAN},
                                "display": "Diabetes typ 2 (aktiv vårdplan)"}]}


def test_the_door_takes_a_care_plan_note_with_only_a_logical_reference(client):
    pid = P()
    enc = _post(client, DASH, pid)
    assert enc.status_code == 201, enc.get_json()
    r = client.post("/api/v1/record/fhir/ClinicalImpression",
                    json=_vardplan(pid, enc.get_json()["id"]), headers=_h(DASH))
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    (si,) = body["supportingInfo"]
    assert si["identifier"] == {"system": CAREPLAN_SYSTEM, "value": CAREPLAN}
    assert "reference" not in si
    row = db.session.get(live_model("ClinicalImpression"), body["id"])
    assert row.source == "dashboard.pdhc"


def test_a_correction_keeps_the_logical_reference(client):
    pid = P()
    enc = _post(client, DASH, pid).get_json()["id"]
    r = client.post("/api/v1/record/fhir/ClinicalImpression", json=_vardplan(pid, enc),
                    headers=_h(DASH))
    ci = r.get_json()
    new = _vardplan(pid, enc, text="Rättad: följ upp HbA1c om två månader.")
    new["id"] = ci["id"]
    r2 = client.put(f"/api/v1/record/fhir/ClinicalImpression/{ci['id']}", json=new,
                    headers=_h(DASH, **{"If-Match": r.headers.get("ETag") or 'W/"1"'}))
    assert r2.status_code == 200, r2.get_json()
    assert r2.get_json()["meta"]["versionId"] == "2"
    assert r2.get_json()["supportingInfo"][0]["identifier"]["value"] == CAREPLAN
    assert db.session.query(history_model("ClinicalImpression")).filter_by(
        guid=ci["id"]).count() >= 1
