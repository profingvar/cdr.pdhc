"""T-0023: coded signals from Clinical Notes, extracted before the mirror.

A Clinical Note's text never leaves this CDR. This module reads it here, with
fixed rules and nothing else (no network, no model), and stores six coded
Observations about it (c201..c206). They hold a boolean or a code, never text,
so the mirror may copy them for analysis. Nobody in care entered or checked
them: they never go to Cambio, the external read door or the patient extract.

``flask extract-notes`` runs it, by hand or on a cron just before mirror.pdhc.

The same text always gives the same answer for a given RULESET_VERSION, so
CHANGE THE VERSION WHENEVER A RULE CHANGES. Every note is then extracted again
and the rows of the old ruleset are withdrawn.

Never put a note's text or header in a result, an error or a log line.
"""
from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
import uuid
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from app import db
from app.models import ClinicalContext
from app.models.resources import live_model
from app.services import clinical_note
from app.services.clinical_note import (
    DERIVED_TAG, NOTE_EXTRACT_CONCEPTS, NOTE_EXTRACT_SOURCE)
from app.services.resource_writer import WriteContext, write_resource
from app.services.synthetic import (
    CDR_SIM_SYSTEM, allowed_mirror_runs, allowed_run, run_ids, synthetic_reason)

log = logging.getLogger(__name__)

RULESET_VERSION = "deterministic-v1.0.0"
EXT_EXTRACTOR_VERSION = "urn:pdhc:fhir:extension:extractor-version"
CONCEPT_SYSTEM = "https://plan.pdhc.se/concepts"
#: The system gateway.pdhc uses for a single-choice answer; the codes are the
#: values plan.pdhc lists for c205 and c206.
VALUE_SYSTEM = "https://plan.pdhc.se/api/v1/lookup/values"

(WORSENING, ADHERENCE, FOLLOW_UP, RED_FLAG, LENGTH_BUCKET, ORIGIN_TYPE) = (
    NOTE_EXTRACT_CONCEPTS)

INACTIVE = ("entered-in-error", "cancelled")

# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------

#: Whole words, any case. ``*`` = any ending; a space = any white space.
TERMS = {
    WORSENING: (
        "försämr*", "värre", "tilltagande", "ökat besvär", "ökade besvär",
        "worsen*", "worse"),
    ADHERENCE: (
        "glömt ta", "slutat med", "inte tagit", "avbrutit", "biverkning*",
        "missat dos*", "missed dose*", "stopped taking", "side effect*",
        "non-adheren*", "adherence issue*"),
    FOLLOW_UP: (
        "återbesök*", "uppföljning*", "kontakta", "ringa upp", "hör av",
        "follow-up*", "follow up*", "callback*", "call back", "re-evaluat*"),
    RED_FLAG: (
        "bröstsmärt*", "andnöd", "svårt att andas", "svimning*", "svimmat",
        "akut", "suicid*", "chest pain*", "dyspnea", "shortness of breath",
        "syncope", "fainting"),
}
#: One of these among the NEGATION_WINDOW words before a term negates it.
NEGATIONS = frozenset({
    "ingen", "inga", "inget", "inte", "ej", "utan", "aldrig", "förnekar", "nekar",
    "no", "not", "without", "never", "denies", "denied", "denying"})
NEGATION_WINDOW = 3
#: The window never reaches back past one of these, so that "Ingen feber.
#: Försämring sedan igår" and "inga biverkningar men försämrad" count.
_BOUNDARY = re.compile(r"[.!?:](?=\s|$)|[;\n\r]|\b(?:men|but)\b")
_WORD = re.compile(r"[\w'-]+")


def _pattern(terms) -> re.Pattern:
    alternatives = []
    for term in terms:
        stem = r"\s+".join(re.escape(w) for w in term.rstrip("*").split(" "))
        alternatives.append(stem + (r"\w*" if term.endswith("*") else ""))
    return re.compile(rf"(?<!\w)(?:{'|'.join(alternatives)})(?!\w)")


_PATTERNS = {concept: _pattern(terms) for concept, terms in TERMS.items()}


def _negated(text: str, start: int) -> bool:
    clause = _BOUNDARY.split(text[:start])[-1]
    words = _WORD.findall(clause)[-NEGATION_WINDOW:]
    return any(w in NEGATIONS or w.endswith("n't") for w in words)


def _mentions(concept: str, text: str) -> bool:
    """True when at least one mention of the concept's terms is not negated."""
    return any(not _negated(text, m.start())
               for m in _PATTERNS[concept].finditer(text))


def _length_bucket(n: int) -> str:
    return "short" if n <= 100 else "medium" if n <= 400 else "long"


def extract_signals(note_text: str, note_origin: str | None) -> dict[str, bool | str]:
    """``{concept guid: value}``, always all six. Pure: no I/O, no logging."""
    if not isinstance(note_text, str) or not note_text.strip():
        raise ValueError("a Clinical Note without text has no signals")
    stripped = note_text.strip()
    # One spelling of å, ä, ö and of the apostrophe, whatever keyboard sent it.
    text = unicodedata.normalize("NFC", stripped).lower().replace("\u2019", "'")
    out: dict[str, bool | str] = {c: _mentions(c, text) for c in TERMS}
    out[LENGTH_BUCKET] = _length_bucket(len(stripped))
    out[ORIGIN_TYPE] = (note_origin if note_origin in clinical_note.ORIGINS
                        else "spontaneous")
    return out


# ---------------------------------------------------------------------------
# One derived Observation
# ---------------------------------------------------------------------------

def dedupe_key(note_guid: str, note_version: int, concept_guid: str) -> str:
    """The same note version, concept and ruleset always give this key. Stored
    as the row's ``source_request_id``."""
    parts = (note_guid, str(note_version), concept_guid, RULESET_VERSION)
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def derived_guid(note_guid: str, note_version: int, concept_guid: str) -> str:
    """The derived row's own guid, from its key: the primary key itself makes a
    second copy impossible, also when two runs overlap."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "urn:pdhc:note-extract:" + dedupe_key(
        note_guid, note_version, concept_guid)))


def _effective(note) -> str | None:
    """As the note writes it, if that is a time and nothing else."""
    raw = note.raw_json.get("effectiveDateTime")
    try:
        datetime.fromisoformat(raw)
        return raw
    except (TypeError, ValueError):
        pass
    at = note.effective_at
    if at is None:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).isoformat()


def build_observation(note, concept_guid: str, value: bool | str) -> dict:
    """The FHIR R5 body. Every part is a constant, a guid, a time or a code;
    nothing else is copied from the note (a reference may carry a name)."""
    about = clinical_note.describe(note.raw_json, care_plan=note.care_plan_guid)
    body = {
        "resourceType": "Observation",
        "meta": {"tag": [dict(DERIVED_TAG)]},
        "status": "final",
        "code": {"coding": [{"system": CONCEPT_SYSTEM, "code": concept_guid,
                             "display": NOTE_EXTRACT_CONCEPTS[concept_guid]}]},
        "subject": {"reference": f"Patient/{note.patient_guid}"},
        "derivedFrom": [{"reference": f"Observation/{note.guid}"}],
        "extension": [{"url": EXT_EXTRACTOR_VERSION, "valueString": RULESET_VERSION}],
    }
    effective = _effective(note)
    if effective:
        body["effectiveDateTime"] = effective
    if about["care_plan_guid"]:
        body["basedOn"] = [{"reference": f"CarePlan/{about['care_plan_guid']}"}]
    if about["author_org_guid"]:
        body["extension"].append({
            "url": clinical_note.EXT_AUTHOR_ORG,
            "valueReference": {
                "reference": f"Organization/{about['author_org_guid']}"}})
    if isinstance(value, bool):
        body["valueBoolean"] = value
    else:
        body["valueCodeableConcept"] = {"coding": [
            {"system": VALUE_SYSTEM, "code": value, "display": value}]}
    return body


def _write(body: dict, *, guid: str, key: str, org_guid, patient_org_guid,
           sim_run_id: str | None = None) -> None:
    concept = body["code"]["coding"][0]["code"]
    write_resource(body, WriteContext(
        org_guid=org_guid, patient_org_guid=patient_org_guid,
        source=NOTE_EXTRACT_SOURCE, source_request_id=key,
        mapping_version=RULESET_VERSION,
        # T-0039: a signal from a simulated note stays marked as simulated.
        sim_run_id=sim_run_id,
        primary_canonical_uri=f"urn:pdhc:concept/{concept}"),
        # By guid, never by the writer's value-based dedupe: two notes at the
        # same time with the same answer are two facts.
        update_by_guid=guid)


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def _active_notes(Obs) -> list[tuple[str, int, str | None]]:
    """``(guid, version, sim run)`` of every note to extract, without loading
    its text. The run is None for a real note.

    A simulated note is left out: its derived rows would carry this module's
    source and so slip past the mirror's rule that no simulated row is copied.
    T-0039: unless its run is named in CDR_ALLOW_MIRROR_SIM_RUN_IDS.
    """
    rows = (db.session.query(Obs.guid, Obs.version_id, Obs.raw_json["code"],
                             Obs.source, Obs.meta_tag, ClinicalContext.sim_run_id,
                             ClinicalContext.source_service)
            .outerjoin(ClinicalContext,
                       ClinicalContext.ingest_raw_guid == Obs.ingest_raw_guid)
            .filter(clinical_note.sql_may_be_note(Obs),
                    Obs.patient_guid.isnot(None),
                    db.func.coalesce(Obs.status, "").notin_(INACTIVE))
            .order_by(Obs.guid).all())
    found, simulated, runs = {}, set(), {}
    for guid, version, code, source, tags, sim_run_id, context_source in rows:
        if not clinical_note.is_clinical_note({"code": code}):
            continue
        tagged = any(isinstance(t, dict) and t.get("system") == CDR_SIM_SYSTEM
                     for t in (tags if isinstance(tags, list) else []))
        if tagged or synthetic_reason(source_service=source,
                                      context_source=context_source,
                                      sim_run_id=sim_run_id):
            simulated.add(guid)
        runs.setdefault(guid, set()).update(run_ids(tags, sim_run_id))
        found[guid] = version
    allowed = allowed_mirror_runs()
    run_of = {g: allowed_run(runs[g], allowed) for g in simulated}
    return [(g, v, run_of.get(g)) for g, v in found.items()
            if g not in simulated or run_of[g]]


def _withdraw(Obs, guid: str) -> None:
    """The note was corrected or withdrawn, or the ruleset replaced: this answer
    no longer stands. The mirror then removes its copy."""
    row = db.session.get(Obs, guid)
    _write({**row.raw_json, "status": "entered-in-error",
            "meta": {"tag": [dict(DERIVED_TAG)]}},
           guid=guid, key=row.source_request_id, org_guid=row.org_guid,
           patient_org_guid=row.patient_org_guid,
           sim_run_id=next(iter(run_ids(row.meta_tag)), None))


def _extract_one(Obs, guid: str, version: int, missing: list[str],
                 sim_run_id: str | None = None) -> int:
    """Store the missing signals of one note; how many were stored."""
    note = db.session.get(Obs, guid)
    if note is None or note.version_id != version or note.status in INACTIVE:
        return 0                     # changed since it was listed: next run
    about = clinical_note.describe(note.raw_json)
    try:
        signals = extract_signals(note.raw_json.get("valueString"), about["origin"])
    except ValueError:
        log.warning("note_extract: Observation/%s has no text, skipped", guid)
        return 0
    try:
        for concept in missing:
            _write(build_observation(note, concept, signals[concept]),
                   guid=derived_guid(guid, version, concept),
                   key=dedupe_key(guid, version, concept),
                   org_guid=note.org_guid, patient_org_guid=note.patient_org_guid,
                   sim_run_id=sim_run_id)
        db.session.commit()
    except IntegrityError:           # another run stored them first
        db.session.rollback()
        log.warning("note_extract: Observation/%s was extracted by another run", guid)
        return 0
    return len(missing)


def extract_pending_notes(*, dry_run: bool = False, limit: int | None = None) -> dict:
    """Extract every note version that has no derived rows yet, and withdraw
    derived rows whose note version is no longer current. Counts only.

    ``limit`` caps the notes extracted, not those looked at, so repeated runs
    work through a backlog. Commits per note: an interrupted run loses nothing.
    """
    Obs = live_model("Observation")
    notes = _active_notes(Obs)
    stored = dict(db.session.query(Obs.guid, Obs.status)
                  .filter(Obs.source == NOTE_EXTRACT_SOURCE).all())
    current: set[str] = set()
    pending, skipped = [], 0
    for guid, version, run in notes:
        wanted = {c: derived_guid(guid, version, c) for c in NOTE_EXTRACT_CONCEPTS}
        current.update(wanted.values())
        # T-0039: taking a run off the list withdraws its signals; listing it
        # again brings the same rows back.
        missing = [c for c, g in wanted.items()
                   if g not in stored or (run and stored[g] in INACTIVE)]
        skipped += len(wanted) - len(missing)
        if missing:
            pending.append((guid, version, missing, run))
    outdated = sorted(g for g, status in stored.items()
                      if status not in INACTIVE and g not in current)

    if not dry_run:
        for guid in outdated:
            _withdraw(Obs, guid)
        db.session.commit()
    created = done = 0
    for guid, version, missing, run in pending:
        if limit is not None and done >= limit:
            break
        n = (len(missing) if dry_run
             else _extract_one(Obs, guid, version, missing, run))
        created += n
        done += bool(n)
    counts = {"notes_scanned": len(notes), "observations_created": created,
              "observations_skipped_existing": skipped,
              "observations_withdrawn": len(outdated), "dry_run": bool(dry_run)}
    log.info("note_extract: %s", counts)
    return counts
