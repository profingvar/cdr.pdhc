"""PDHC Clinical Note v1.0 (T-0013): recognise, check and describe a note.

A Clinical Note is a FHIR Observation holding 1..1024 characters of free text.
request, gateway and dashboard check it first; this CDR checks it again,
because it is the last place that can refuse a note before it is a record.

Every note belongs to the patient's ongoing CarePlan (Martin, 2026-12-30), so
`check` refuses one that names none. `describe` stays tolerant: a reader shows
what is stored and says null for what is missing.

Two questions, two functions. `is_clinical_note` (the concept GUID) is what a
note IS: limits, list, feed, reads, journal door. `may_be_clinical_note` (any
marker) is only for the privacy guards, which fail closed. `journal_error`
decides what dashboard may create through /api/v1/record.

Never put the note's text or header in an error, a log line or the change
feed: both are free text about a patient.
"""
from __future__ import annotations

import re

from sqlalchemy import Text, cast, func, or_

CONCEPT_GUID = "00000000-0000-4000-8000-00000000c101"
CONCEPT_NAME = "Clinical Note"
LOINC_CODE = "34109-9"      # LOINC "Note"
#: The second spelling is what a coding is rewritten to on canonicalisation.
LOINC_SYSTEMS = frozenset({"http://loinc.org",
                           "https://termbank.pdhc.se/CodeSystem/loinc"})
CATEGORY_CODE = "clinical-note"
CONCEPT_SYSTEMS = frozenset({"https://plan.pdhc.se/concepts", "urn:pdhc:concept",
                             "https://plan.pdhc.se/api/v1/concepts"})
#: The row's `code_canonical` for a note written through the journal door: the
#: platform's canonical spelling of a plan concept (#787).
CONCEPT_CANONICAL = f"urn:pdhc:concept/{CONCEPT_GUID}"
#: All a note created through the journal door may hold. An allowlist, so no
#: second value and no second free-text field (`note`, `text`) gets in.
JOURNAL_KEYS = frozenset({
    "resourceType", "id", "meta", "status", "category", "code", "subject",
    "basedOn", "effectiveDateTime", "issued", "performer", "valueString",
    "extension"})
EXT_HEADER = "urn:pdhc:fhir:extension:clinical-note-header"
EXT_ORIGIN = "urn:pdhc:fhir:extension:note-origin"
EXT_AUTHOR_ORG = "urn:pdhc:fhir:extension:author-organization"
ORIGINS = ("scheduled", "spontaneous")
MAX_TEXT = 1024      # observation.value_string is exactly this wide
MAX_HEADER = 120

#: A note is final when it is stored. The other three exist only so that a
#: stored note can be corrected or withdrawn (#1054); a draft never gets here.
STATUSES = ("final", "amended", "corrected", "entered-in-error")

#: T-0023: the coded signals note_extractor.py derives from a note. They hold no
#: text, and nobody in care entered or checked them. Kept here so that a guard
#: can recognise one without importing the extractor.
NOTE_EXTRACT_SOURCE = "cdr.pdhc/note_extract"
DERIVED_TAG = {"system": "urn:pdhc:tag:derived", "code": "note-extract-v1"}
NOTE_EXTRACT_CONCEPTS = {
    "00000000-0000-4000-8000-00000000c201": "Note: Symptom Worsening",
    "00000000-0000-4000-8000-00000000c202": "Note: Medication Adherence Issue",
    "00000000-0000-4000-8000-00000000c203": "Note: Follow-up Requested",
    "00000000-0000-4000-8000-00000000c204": "Note: Red Flag Mentioned",
    "00000000-0000-4000-8000-00000000c205": "Note: Length Bucket",
    "00000000-0000-4000-8000-00000000c206": "Note: Origin Type",
}

_GUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _codings(concept) -> list[dict]:
    return _dicts(concept.get("coding")) if isinstance(concept, dict) else []


def _is_observation(fhir) -> bool:
    # The ingest stores a body without resourceType as an Observation.
    return (isinstance(fhir, dict)
            and fhir.get("resourceType", "Observation") == "Observation")


def is_clinical_note(fhir) -> bool:
    """IDENTITY: the note's concept GUID in ``code``, and nothing else counts.
    dashboard.pdhc uses the same rule, so whatever is listed as a note here
    also gets its vidimering task there."""
    return _is_observation(fhir) and any(
        str(c.get("code") or "").strip().lower() == CONCEPT_GUID
        for c in _codings(fhir.get("code")))


def may_be_clinical_note(fhir) -> bool:
    """PRIVACY: concept GUID, LOINC code or category, any ONE of them. For the
    guards that keep free text inside (mirror source, Cambio), so that a note
    which lost its concept coding is still held back. Never use it to decide
    what a note IS."""
    if not _is_observation(fhir):
        return False
    return (is_clinical_note(fhir)
            or any(c.get("system") in LOINC_SYSTEMS
                   and str(c.get("code") or "").strip() == LOINC_CODE
                   for c in _codings(fhir.get("code")))
            or any(c.get("code") == CATEGORY_CODE
                   for cat in _dicts(fhir.get("category")) for c in _codings(cat)))


def is_note_extract(fhir) -> bool:
    """A signal derived from a note (T-0023), by its concept or its tag. The
    note itself never is, whatever tag its sender put on it. Where the row is at
    hand, its ``source`` is the surer test: only this CDR sets that."""
    if not _is_observation(fhir) or is_clinical_note(fhir):
        return False
    meta = fhir.get("meta")
    tags = _dicts(meta.get("tag")) if isinstance(meta, dict) else []
    return (any(str(c.get("code") or "").strip().lower() in NOTE_EXTRACT_CONCEPTS
                for c in _codings(fhir.get("code")))
            or any(all(t.get(k) == v for k, v in DERIVED_TAG.items()) for t in tags))


def strip_derived_tag(fhir):
    """An inbound Observation without any ``urn:pdhc:tag:derived`` tag (T-0023).
    Only note_extractor.py sets that tag, and it does not come through a door: a
    sender's own would hold an ordinary observation back from Cambio and from
    care. Returns a copy when something is removed, never mutates."""
    meta = fhir.get("meta") if _is_observation(fhir) else None
    tags = meta.get("tag") if isinstance(meta, dict) else None
    if not isinstance(tags, list):
        return fhir
    kept = [t for t in tags if not (isinstance(t, dict)
                                    and t.get("system") == DERIVED_TAG["system"])]
    if len(kept) == len(tags):
        return fhir
    out = {k: v for k, v in fhir.items() if k != "meta"}
    meta = {k: v for k, v in meta.items() if k != "tag"}
    if kept:
        meta["tag"] = kept
    if meta:
        out["meta"] = meta
    return out


def sql_may_be_note(Model):
    """`may_be_clinical_note` as an SQL condition, for a query that must leave
    notes out BEFORE it limits, counts or groups. Never NULL, so ``~`` is safe.

    ``Model`` is an Observation table, or the change feed, which has only
    ``code_canonical``. Only ``code`` and ``category`` are searched, never the
    note's text. It is slightly wider than the Python rule: the LOINC code
    counts under any code system.
    """
    # The concept GUID's only letter is its "c", so two patterns are every
    # spelling, without lower-casing millions of rows.
    guids = (CONCEPT_GUID, CONCEPT_GUID.upper())
    canonical = func.coalesce(Model.code_canonical, "")
    tests = [canonical.like(f"%{g}%") for g in guids]
    tests.append(canonical.in_(sorted(f"{s}/{LOINC_CODE}" for s in LOINC_SYSTEMS)))
    if hasattr(Model, "raw_json"):
        code, category = (func.coalesce(cast(Model.raw_json[k], Text), "")
                          for k in ("code", "category"))
        tests += [code.like(f"%{g}%") for g in guids]
        tests += [code.like(f'%"{LOINC_CODE}"%'),
                  category.like(f'%"{CATEGORY_CODE}"%')]
    return or_(*tests)


def _header_error(value) -> str | None:
    if (not isinstance(value, str) or "\x00" in value
            or not 1 <= len(value.strip()) <= MAX_HEADER):
        return ("clinical_note_header_invalid: the note header must be "
                f"1..{MAX_HEADER} characters")
    return None


def check(fhir: dict, *, care_plan=None) -> tuple[dict, str | None]:
    """``(resource to store, None)`` or ``(fhir, why it is refused)``.

    Anything that is not a Clinical Note is returned untouched. For a note
    the text and header are trimmed (lengths are counted after that) and an
    absent status becomes ``final``. The input is never mutated.

    ``care_plan`` is the CarePlan guid of the clinical context, for a route
    that has one (ingest); otherwise the note must name it in ``basedOn``.
    """
    if not is_clinical_note(fhir):
        return fhir, None
    text = fhir.get("valueString")
    if not isinstance(text, str) or not text.strip():
        return fhir, ("clinical_note_empty: valueString must hold "
                      f"1..{MAX_TEXT} characters")
    text = text.strip()
    if len(text) > MAX_TEXT:
        return fhir, (f"clinical_note_too_long: valueString is {len(text)} "
                      f"characters, the limit is {MAX_TEXT}")
    if "\x00" in text:      # Postgres cannot store it
        return fhir, "clinical_note_invalid_text: valueString holds a NUL character"

    # Without a resourceType the ingest would file it but make no live row.
    out = {**fhir, "resourceType": "Observation", "valueString": text}
    if isinstance(fhir.get("extension"), list):
        extensions = []
        for e in fhir["extension"]:
            if isinstance(e, dict) and e.get("url") == EXT_HEADER:
                err = _header_error(e.get("valueString"))
                if err:
                    return fhir, err
                e = {**e, "valueString": e["valueString"].strip()}
            extensions.append(e)
        out["extension"] = extensions
    # The header is also carried in code.text, so the same limit holds there.
    code = fhir.get("code")
    if isinstance(code, dict) and code.get("text") is not None:
        err = _header_error(code["text"])
        if err:
            return fhir, err
        out["code"] = {**code, "text": code["text"].strip()}

    status = fhir.get("status")
    if status is None:
        out["status"] = "final"
    elif status not in STATUSES:
        return fhir, ("clinical_note_status_invalid: a note is stored as "
                      f"final; accepted: {', '.join(STATUSES)}")
    if not resolve_care_plan(fhir, care_plan):
        return fhir, ("clinical_note_care_plan_missing: a Clinical Note must "
                      "name the patient's CarePlan (basedOn CarePlan/<guid>)")
    return out, None


def journal_error(fhir: dict) -> str | None:
    """Why dashboard may not create this Observation, or None.

    Stricter than `is_clinical_note`: the concept must be in a plan system
    and no other code may stand beside it, so a measurement that is merely
    categorised as a note is refused. That is also what makes it safe to store
    the note without asking xlate/plan about its codes (fhir_write).
    """
    codings = _codings(fhir.get("code"))
    def is_concept(c):
        return (c.get("system") in CONCEPT_SYSTEMS
                and str(c.get("code") or "").lower() == CONCEPT_GUID)
    if (not any(is_concept(c) for c in codings)
            or not all(is_concept(c) or (c.get("system") in LOINC_SYSTEMS
                                         and c.get("code") == LOINC_CODE)
                       for c in codings)):
        return ("clinical_note_only: the only Observation written here is a "
                "Clinical Note, coded with its plan concept and nothing else")
    if set(fhir) - JOURNAL_KEYS:
        return ("clinical_note_unexpected_field: a Clinical Note written here "
                f"may hold only {', '.join(sorted(JOURNAL_KEYS))}")
    if fhir.get("status") not in (None, "final"):
        return "clinical_note_status_invalid: a new note is final"
    return check(fhir)[1]


def _guid(value) -> str | None:
    return value if isinstance(value, str) and _GUID_RE.fullmatch(value) else None


def _reference_guid(ref) -> str | None:
    if not isinstance(ref, dict):
        return None
    ident = ref.get("identifier")
    return (_guid(ident.get("value") if isinstance(ident, dict) else None)
            or _guid(str(ref.get("reference") or "").rsplit("/", 1)[-1]))


def care_plan_guid(fhir) -> str | None:
    """The CarePlan in ``basedOn``: ``CarePlan/<guid>``, or a reference typed
    CarePlan (gateway writes its references as URLs plus ``type``)."""
    for ref in _dicts(fhir.get("basedOn") if isinstance(fhir, dict) else None):
        parts = str(ref.get("reference") or "").split("/")
        if (ref.get("type") == "CarePlan"
                or (len(parts) > 1 and parts[-2] == "CarePlan")):
            guid = _reference_guid(ref)
            if guid:
                return guid
    return None


def resolve_care_plan(fhir, stated=None) -> str | None:
    """The clinical context's CarePlan when it is a guid, else ``basedOn``'s."""
    return _guid(stated) or care_plan_guid(fhir)


def describe(fhir, *, care_plan: str | None = None) -> dict | None:
    """The note's metadata for a reader, or None when it is not a note.

    Every key is always present; what the note does not say is null. The
    header is free text: a page must escape it.
    """
    if not is_clinical_note(fhir):
        return None
    header = origin = author_org = None
    for e in _dicts(fhir.get("extension")):
        url = e.get("url")
        if url == EXT_HEADER and isinstance(e.get("valueString"), str):
            header = header or e["valueString"].strip()
        elif url == EXT_ORIGIN:
            value = e.get("valueCode") or e.get("valueString")
            origin = value if value in ORIGINS else origin
        elif url == EXT_AUTHOR_ORG:
            author_org = _reference_guid(e.get("valueReference"))
    if not header:
        code = fhir.get("code")
        text = code.get("text") if isinstance(code, dict) else None
        header = text.strip() if isinstance(text, str) else None
    author = None
    for p in _dicts(fhir.get("performer")):
        kind = p.get("type") or str(p.get("reference") or "").split("/")[0]
        if kind in ("Practitioner", "PractitionerRole", "Patient"):
            display = p.get("display")
            author = {"type": kind, "guid": _reference_guid(p),
                      "display": display if isinstance(display, str) else None}
            break
    return {
        "header": header or CONCEPT_NAME,
        "origin": origin,
        "author": author,
        # No fallback to `performer`: that is the submitter (#665).
        "author_org_guid": author_org,
        "care_plan_guid": care_plan or care_plan_guid(fhir),
    }


def without_free_text(fhir: dict) -> dict:
    """For the mirror's source door: `code` and `category` as system + code.
    Defence in depth: `sql_may_be_note` already keeps a note off that door.
    A note's header sits in ``code.text`` and may name the patient."""
    if not may_be_clinical_note(fhir):
        return fhir

    def coded(concept):
        return {"coding": [{k: c[k] for k in ("system", "code") if c.get(k)}
                           for c in _codings(concept)]}
    out = {**fhir, "code": coded(fhir.get("code"))}
    if "category" in fhir:
        out["category"] = [coded(c) for c in _dicts(fhir["category"])]
    return out
