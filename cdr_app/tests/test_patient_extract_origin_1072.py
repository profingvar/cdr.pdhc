"""#1072: patient-extract items carry `data_origin` and `review_status`
(plans/patientapp_patient_tasks.md, cdr.pdhc second bullet), so record.pdhc
can keep a patient's ORIGINALS out of the journal part and list the
not-yet-endorsed ones separately. Additive: the contract shape is unchanged.

Through the real route (AUTH_MODE=sso, only the sso HTTP call replaced), as
test_patient_extract_1059.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from tests.test_patient_extract_1059 import (  # noqa: F401 -- fixtures
    X, _section, _wipe, patient)
from tests.test_review_1044 import (  # noqa: F401 -- fixtures and helpers
    UNIT_A, _bearer, _ingest, _isolate, _sso_on)


def _all_items(body):
    return {i["id"]: (s["key"], i) for s in body["sections"] for i in s["items"]}


def test_every_item_carries_origin_and_review_status(client, patient):
    pid = patient["pid"]
    pending, _ = _ingest(client, patient=pid, unit=UNIT_A, value="Nötter")
    rejected, _ = _ingest(client, patient=pid, unit=UNIT_A, value="Jordgubbar")
    r = client.post(f"/api/v1/reviews/{rejected}/reject", headers=_bearer("doctor-a"),
                    json={"reason": "fel patient"})
    assert r.status_code in (200, 201), r.get_json()

    b = client.get(X(pid), headers=_bearer("admin")).get_json()
    items = _all_items(b)
    for _, it in items.values():
        assert "data_origin" in it and "review_status" in it
        assert "endorsement" not in it            # the routing flag still never leaves

    # the three originals: patient_generated, with their own decision
    assert items[patient["answer"]][1]["data_origin"] == "patient_generated"
    assert items[patient["answer"]][1]["review_status"] == "endorsed"
    assert items[pending][1]["review_status"] == "pending"
    assert items[rejected][1]["review_status"] == "rejected"
    assert {items[g][0] for g in (patient["answer"], pending, rejected)} == {"observations"}

    # the endorsement row is care's data: no origin, and it is in its section
    end = _section(b, "endorsements")["items"]
    assert len(end) == 1 and end[0]["data_origin"] is None
    assert end[0]["versions"][0]["fhir"].get("extension") in (None, []) or all(
        e.get("url") != "urn:pdhc:fhir:extension:data-origin"
        for e in end[0]["versions"][0]["fhir"]["extension"])

    # care's own lab value: no origin, not subject to review
    lab = items[patient["lab"]][1]
    assert lab["data_origin"] is None and lab["review_status"] is None


def test_the_answer_still_satisfies_the_contract_record_validates(client, patient):
    """record.pdhc's validator (app/extract/contract.py) keeps the extra item
    keys as 'extra'; the contract's required keys are untouched."""
    b = client.get(X(patient["pid"]), headers=_bearer("admin")).get_json()
    for s in b["sections"]:
        assert s["count"] == len(s["items"])
        for it in s["items"]:
            assert {"resource_type", "id", "current_status", "versions"} <= set(it)
            assert it["versions"]


#: record.pdhc's own validator, when the sibling checkout is beside this one
#: (it is pure stdlib). Skipped elsewhere rather than copied: a copy could drift.
_RECORD_CONTRACT = (Path(__file__).resolve().parents[3] / "record.pdhc" / "app"
                    / "extract" / "contract.py")


@pytest.mark.skipif(not _RECORD_CONTRACT.is_file(), reason="record.pdhc not beside cdr.pdhc")
def test_record_pdhc_validator_accepts_the_answer(client, patient):
    spec = importlib.util.spec_from_file_location("record_extract_contract", _RECORD_CONTRACT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    pending, _ = _ingest(client, patient=patient["pid"], unit=UNIT_A, value="Nötter")
    b = client.get(X(patient["pid"]), headers=_bearer("admin")).get_json()
    assert mod.validate(b, patient_guid=patient["pid"], is_eps=False) == []
