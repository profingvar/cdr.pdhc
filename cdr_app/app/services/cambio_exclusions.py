"""What is never delivered to Cambio, whatever the configuration says.

CLINICAL NOTES (Martin, 2026-12-30, T-0013): kept out of Cambio for now. A note
is free text about a patient, and what an outside party has received cannot be
taken back. This is a rule in code and deliberately NOT a setting: turning
CAMBIO_DELIVERY_ENABLED on must never release a note. To change the decision,
change this module and its tests.

SIGNALS DERIVED FROM A NOTE (T-0023) are kept out by the same rule: they are
made by a machine for analysis, and nobody in care has checked them.

Asked in three places: the ingest never queues a note, the worker skips one
that was queued some other way (before it contacts Cambio at all), and the
client refuses to send one. The reason is stored in cambio_delivery_log and
shown by the status API, so it must never hold the note's text or header.

A guard fails closed: ANY marker of a note (concept, LOINC, category) holds the
Observation back, although only the concept makes it a Clinical Note elsewhere.
"""
from __future__ import annotations

from app import db
from app.models.resources import history_model, live_model
from app.services.clinical_note import is_note_extract, may_be_clinical_note

CLINICAL_NOTE = "excluded: a Clinical Note is not delivered to Cambio (T-0013)"
NOTE_EXTRACT = ("excluded: a signal derived from a Clinical Note is not delivered "
                "to Cambio (T-0023)")


def excluded_reason(fhir) -> str | None:
    """None when this body may be delivered, else why not."""
    if may_be_clinical_note(fhir):
        return CLINICAL_NOTE
    return NOTE_EXTRACT if is_note_extract(fhir) else None


def excluded_reason_any_version(fhir) -> str | None:
    """The same, also when another stored version of the Observation is held
    back: a later version that lost its codes may still hold a note's text."""
    reason = excluded_reason(fhir)
    guid = fhir.get("id") if isinstance(fhir, dict) else None
    if (reason or not isinstance(guid, str)
            or fhir.get("resourceType", "Observation") != "Observation"):
        return reason
    for M in (live_model("Observation"), history_model("Observation")):
        for (raw,) in db.session.query(M.raw_json).filter(M.guid == guid):
            reason = excluded_reason(raw)
            if reason:
                return reason
    return None
