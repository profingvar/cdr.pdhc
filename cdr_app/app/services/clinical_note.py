"""PDHC Clinical Note v1.0 (T-0013): recognise, check and describe a note.

A Clinical Note is a FHIR Observation holding 1..1024 characters of free text.
request, gateway and dashboard check it first; this CDR checks it again,
because it is the last place that can refuse a note before it is a record.

Never put the note's text or header in an error, a log line or the change
feed: both are free text about a patient.
"""
from __future__ import annotations

import re

CONCEPT_GUID = "00000000-0000-4000-8000-00000000c101"
CONCEPT_NAME = "Clinical Note"
LOINC_CODE = "11488-4"
#: The second spelling is what a coding is rewritten to on canonicalisation.
LOINC_SYSTEMS = frozenset({"http://loinc.org",
                           "https://termbank.pdhc.se/CodeSystem/loinc"})
CATEGORY_CODE = "clinical-note"
EXT_HEADER = "urn:pdhc:fhir:extension:clinical-note-header"
EXT_ORIGIN = "urn:pdhc:fhir:extension:note-origin"
EXT_AUTHOR_ORG = "urn:pdhc:fhir:extension:author-organization"
ORIGINS = ("scheduled", "spontaneous")
MAX_TEXT = 1024      # observation.value_string is exactly this wide
MAX_HEADER = 120

#: A note is final when it is stored. The other three exist only so that a
#: stored note can be corrected or withdrawn (#1054); a draft never gets here.
STATUSES = ("final", "amended", "corrected", "entered-in-error")

_GUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _codings(concept) -> list[dict]:
    return _dicts(concept.get("coding")) if isinstance(concept, dict) else []


def is_clinical_note(fhir) -> bool:
    """By concept GUID, LOINC code or category: any ONE of them is enough, so
    a producer that forgets one does not slip past the checks."""
    # The ingest stores a body without resourceType as an Observation.
    if (not isinstance(fhir, dict)
            or fhir.get("resourceType", "Observation") != "Observation"):
        return False
    for c in _codings(fhir.get("code")):
        code = str(c.get("code") or "").strip()
        if code.lower() == CONCEPT_GUID:
            return True
        if code == LOINC_CODE and c.get("system") in LOINC_SYSTEMS:
            return True
    return any(c.get("code") == CATEGORY_CODE
               for cat in _dicts(fhir.get("category")) for c in _codings(cat))


def _header_error(value) -> str | None:
    if (not isinstance(value, str) or "\x00" in value
            or not 1 <= len(value.strip()) <= MAX_HEADER):
        return ("clinical_note_header_invalid: the note header must be "
                f"1..{MAX_HEADER} characters")
    return None


def check(fhir: dict) -> tuple[dict, str | None]:
    """``(resource to store, None)`` or ``(fhir, why it is refused)``.

    Anything that is not a Clinical Note is returned untouched. For a note
    the text and header are trimmed (lengths are counted after that) and an
    absent status becomes ``final``. The input is never mutated.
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
    return out, None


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
    A note's header sits in ``code.text`` and may name the patient."""
    if not is_clinical_note(fhir):
        return fhir

    def coded(concept):
        return {"coding": [{k: c[k] for k in ("system", "code") if c.get(k)}
                           for c in _codings(concept)]}
    out = {**fhir, "code": coded(fhir.get("code"))}
    if "category" in fhir:
        out["category"] = [coded(c) for c in _dicts(fhir["category"])]
    return out
