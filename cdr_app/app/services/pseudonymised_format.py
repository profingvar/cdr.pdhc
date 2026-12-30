"""Common Pseudonymised CDR Format v1.0: the patient fields (Phase 1a).

The specification is cdr_app/docs/pseudonymised_cdr_format.md. This module is
the one place the three new patient fields are checked and turned into FHIR:

  birth_month       int 1..12, only together with birth_year
  consent_flags     the six-key object below, or null
  federation_token  lowercase hex HMAC (64..128 chars), or null

Each field has two homes on a Patient row, written together: a column (for
SQL filters) and the stored FHIR body (what every read serves). The FHIR body
stays plain R5: birth_month becomes the month of a partial ``birthDate``
("YYYY-MM", valid FHIR), and the other two become ``urn:pdhc:fhir:extension:*``
extensions, the convention this CDR already uses for its own extensions.
A reader that knows none of this sees the same Patient as before.
"""
from __future__ import annotations

import re
from datetime import date, datetime

FORMAT_VERSION = "1.0"

FEDERATION_TOKEN_URL = "urn:pdhc:fhir:extension:federation-token"
CONSENT_FLAGS_URL = "urn:pdhc:fhir:extension:consent-flags"

#: The fields this format adds to a mirrored patient. All optional on the
#: wire, so a mirror.pdhc that does not send them yet keeps working.
PATIENT_V1_KEYS = frozenset({"birth_month", "consent_flags", "federation_token"})

CONSENT_BOOLEANS = ("quality_followup", "research", "sparr_active",
                    "opt_out_secondary_use")
CONSENT_STRINGS = ("consent_version", "consent_updated_at")
CONSENT_KEYS = frozenset(CONSENT_BOOLEANS + CONSENT_STRINGS)

_TOKEN = re.compile(r"^[0-9a-f]{64,128}$")


class FormatError(ValueError):
    """A value that does not meet the format. The message names the field."""


def check_birth_month(value, birth_year=None, *, need_year: bool = True):
    """None, or an int 1..12. A month without a year means nothing."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise FormatError("birth_month must be an integer 1-12 or null")
    if not 1 <= value <= 12:
        raise FormatError("birth_month must be between 1 and 12")
    if need_year and birth_year is None:
        raise FormatError("birth_month needs birth_year")
    return value


def _iso_date_or_datetime(text: str) -> bool:
    try:
        date.fromisoformat(text)
        return True
    except ValueError:
        pass
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def check_consent_flags(value):
    """None, or exactly the six agreed keys with the agreed types.

    Strict on purpose: a block with a missing or extra key is refused rather
    than half-understood. Absence of the whole block is allowed and means
    "no recorded consent" to every reader (fail-closed, INV-04).
    """
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != CONSENT_KEYS:
        raise FormatError("consent_flags must hold exactly: "
                          + ", ".join(sorted(CONSENT_KEYS)))
    for k in CONSENT_BOOLEANS:
        if not isinstance(value[k], bool):
            raise FormatError(f"consent_flags.{k} must be true or false")
    for k in CONSENT_STRINGS:
        if not isinstance(value[k], str) or not value[k].strip():
            raise FormatError(f"consent_flags.{k} must be a non-empty string")
    if not _iso_date_or_datetime(value["consent_updated_at"]):
        raise FormatError("consent_flags.consent_updated_at must be an ISO 8601 "
                          "date or date-time")
    return {k: value[k] for k in sorted(CONSENT_KEYS)}


def check_federation_token(value):
    """None, or a lowercase hex HMAC digest (SHA-256 = 64 chars, max 128)."""
    if value is None:
        return None
    if not isinstance(value, str) or not _TOKEN.match(value):
        raise FormatError("federation_token must be lowercase hex, 64-128 "
                          "characters (HMAC-SHA256 = 64)")
    return value


def consent_allows(flags, purpose: str) -> bool:
    """The fail-closed rule, for readers: True only on an explicit yes.

    purpose is ``quality_followup`` or ``research``. Absent flags, a spärr or
    an opt-out from secondary use all mean no.
    """
    if not isinstance(flags, dict) or purpose not in ("quality_followup", "research"):
        return False
    if flags.get("sparr_active") is not False:
        return False
    if flags.get("opt_out_secondary_use") is not False:
        return False
    return flags.get(purpose) is True


def birth_date_text(birth_year, birth_month) -> str | None:
    """FHIR partial birthDate: "YYYY" or "YYYY-MM"."""
    if birth_year is None:
        return None
    if birth_month is None:
        return f"{int(birth_year):04d}"
    return f"{int(birth_year):04d}-{int(birth_month):02d}"


def fhir_extensions(consent_flags, federation_token) -> list:
    """The two fields as FHIR R5 extensions (none when both are null)."""
    out = []
    if federation_token is not None:
        out.append({"url": FEDERATION_TOKEN_URL, "valueString": federation_token})
    if consent_flags is not None:
        sub = [{"url": k, "valueBoolean": consent_flags[k]} for k in CONSENT_BOOLEANS]
        sub += [{"url": k, "valueString": consent_flags[k]} for k in CONSENT_STRINGS]
        out.append({"url": CONSENT_FLAGS_URL, "extension": sub})
    return out


def columns_from_fhir(fhir: dict) -> dict:
    """The three columns, read back from a FHIR Patient body.

    Used by the generic FHIR write path. A value that does not meet the format
    is stored as NULL (and so, for consent, read as "no"); the body itself is
    kept as sent, as for every other column extracted here.
    """
    out = {"birth_month": None, "consent_flags": None, "federation_token": None}
    bd = fhir.get("birthDate")
    if isinstance(bd, str) and re.match(r"^\d{4}-\d{2}", bd):
        try:
            out["birth_month"] = check_birth_month(int(bd[5:7]), need_year=False)
        except FormatError:
            pass
    for ext in fhir.get("extension") or []:
        if not isinstance(ext, dict):
            continue
        try:
            if ext.get("url") == FEDERATION_TOKEN_URL:
                out["federation_token"] = check_federation_token(ext.get("valueString"))
            elif ext.get("url") == CONSENT_FLAGS_URL:
                flags = {}
                for sub in ext.get("extension") or []:
                    if isinstance(sub, dict) and sub.get("url") in CONSENT_KEYS:
                        flags[sub["url"]] = (sub["valueBoolean"] if "valueBoolean" in sub
                                             else sub.get("valueString"))
                out["consent_flags"] = check_consent_flags(flags)
        except FormatError:
            pass
    return out
