# Common Pseudonymised CDR Format — v1.0

Status: **v1.0 — Live across `cdr.pdhc`, `mirror.pdhc` (`RULES = 4`), `sim.pdhc`, and `analyse.pdhc` (2026-12-30).**
Every reader still treats missing optional fields fail-closed (see §4).

Source plan: `pdhc-knowledge/architecture/analyse-renovation-plan.md` §1–2.
Code: `app/services/pseudonymised_format.py`, `app/api/mirror.py`
(`POST /api/v1/mirror/target/upsert`), migration `5f1c2a9d7e3b`.

## 1. Scope

One schema for the pseudonymised patient on every analytical CDR (cdr2,
cdr3, cdrnorrland and later regional ones). The clinical CDR (cdr1) is not
pseudonymised and is out of scope, except that it also stores the columns
when a FHIR Patient carries them (§5.3).

Clinical resources (Observation, Condition) keep the shape the mirror
already sends; this version changes the **patient** only.

## 2. The pseudonymised patient

| Field (wire / column) | Type | Required | Meaning |
|---|---|---|---|
| `guid` | UUID string | yes | Regional pseudonym `P_region`, made by mirror.pdhc with `K_region`. No lookup table is stored anywhere. |
| `version_id` | integer | yes | Version of the source patient. |
| `mapping_version` | string | yes | Version of mirror.pdhc's rules. |
| `gender` (FHIR `gender`, the format's `sex`) | `female` \| `male` \| `other` \| `unknown` \| null | yes (may be null) | Administrative sex as FHIR R5 `gender`. |
| `birth_year` | integer `YYYY` \| null | yes (may be null) | Year of birth. Never the full date. |
| `birth_month` | integer `1`–`12` \| null | no | Month of birth. Refused without `birth_year`. `0`, `13`, strings and booleans are refused (422). |
| `consent_flags` | object \| null | no | §4. |
| `federation_token` | lowercase hex, 64–128 chars \| null | no | §3. HMAC-SHA256 gives 64. |

The three last fields are optional on the wire so a mirror.pdhc that does not
send them yet keeps working. Any **other** field is refused (422), as before.
An upsert writes all three every time: a field the mirror stops sending
becomes null on the next run, never stale.

Database (`patient` and `patient_history`): `birth_month SMALLINT NULL`,
`consent_flags JSONB NULL` (JSON on SQLite), `federation_token
VARCHAR(128) NULL`, index `ix_patient_federation_token` on the live table.
Rows written before the migration read null.

### 2.1 How a reader sees it (FHIR R5 Patient)

`GET /api/v1/fhir/Patient?patient=<guid>,…` and `GET
/api/v1/fhir/Patient/<guid>` serve the stored FHIR body. On a mirror target a
service must send `X-Access-Purpose` (`statistics` or `quality_registry`).

```json
{
  "resourceType": "Patient",
  "id": "6f0c…",
  "gender": "female",
  "birthDate": "1984-07",
  "extension": [
    {"url": "urn:pdhc:fhir:extension:federation-token",
     "valueString": "<64 lowercase hex>"},
    {"url": "urn:pdhc:fhir:extension:consent-flags",
     "extension": [
       {"url": "quality_followup",      "valueBoolean": true},
       {"url": "research",              "valueBoolean": true},
       {"url": "sparr_active",          "valueBoolean": false},
       {"url": "opt_out_secondary_use", "valueBoolean": false},
       {"url": "consent_version",       "valueString": "1.0"},
       {"url": "consent_updated_at",    "valueString": "2026-12-30"}
     ]}
  ]
}
```

- `birth_year` and `birth_month` are the FHIR partial date `birthDate`:
  `"YYYY"` without a month, `"YYYY-MM"` with one. A reader that takes only
  the year (analyse.pdhc today) is unaffected.
- `sex` is FHIR `gender`.
- `consent_flags` and `federation_token` are extensions under this CDR's
  existing `urn:pdhc:fhir:extension:*` convention. A patient without them
  has no `extension` key at all, exactly as before.

## 3. `federation_token`: two-tier pseudonymisation (travelling patients)

A patient seen in two regions has two regional pseudonyms, and a federated
query would count them twice. The fix has two tiers:

1. **Tier 1, at rest:** `guid = P_region = HMAC-SHA256(K_region, canonical_id)`,
   one key per region. Regions cannot correlate each other's databases.
2. **Tier 2, linkage:** `federation_token = HMAC-SHA256(K_fed, canonical_id)`,
   with a key shared by participating mirror nodes (demonstrator), later a
   per-study key `K_study` issued by the study governance body.

`canonical_id` is the normalised national identifier (12 digits,
`YYYYMMDDNNNN`), not a regional guid. Keys are held by mirror.pdhc only;
**no CDR ever holds `K_region`, `K_fed` or `K_study`.**

Rules for readers:

- A token never leaves the node. analyse.pdhc sends only sketches
  (HyperLogLog or similar) to its coordinator, which merges them for a
  deduplicated count.
- A token is not shown in any UI, export or log.
- An overlap between regions of `1..k-1` patients is suppressed.

## 4. `consent_flags`: fail-closed

```json
{"quality_followup": true, "research": true, "sparr_active": false,
 "opt_out_secondary_use": false, "consent_version": "1.0",
 "consent_updated_at": "2026-12-30"}
```

- All six keys, no others. The four flags are booleans;
  `consent_version` is a non-empty string; `consent_updated_at` is an
  ISO 8601 date or date-time. Anything else is refused (422).
- Source: eps.pdhc.se, carried by mirror.pdhc on every run (API only,
  INV-11). This lets a CDR without an eps link (e.g. cdrnorrland) enforce
  consent locally.

**Fail-closed rule (INV-04).** A patient may be used for a purpose only if
all of these hold; otherwise the patient is excluded for that purpose:

1. `consent_flags` is present (not absent, not null);
2. `sparr_active` is `false`;
3. `opt_out_secondary_use` is `false`;
4. the flag for the purpose (`quality_followup` or `research`) is `true`.

`pseudonymised_format.consent_allows(flags, purpose)` implements this rule.
cdr.pdhc stores and serves the flags; the CDR does **not** filter on them in
this version. Enforcement is the reader's (analyse.pdhc, Phase 3), on top of
the existing purpose check (`X-Access-Purpose`) on mirror targets.

## 5. Writing the format

### 5.1 Mirror target (the only writer on cdr2/cdr3/cdrnorrland)

`POST /api/v1/mirror/target/upsert`, `X-Source-Service: mirror.pdhc`,
`X-Service-Key` = `MIRROR_TARGET_KEY`:

```json
{"patients": [{"guid": "…", "version_id": 3,
               "mapping_version": "mirror-4-a1b2c3d4-c0100",
               "gender": "female", "birth_year": 1984, "birth_month": 7,
               "consent_flags": {…}, "federation_token": "…"}],
 "observations": [], "conditions": []}
```

### 5.2 Mirror source (cdr1)

`POST /api/v1/mirror/source/fetch` sends, per patient, `guid`,
`version_id`, `gender` and `birth_year` as before, and now also
`birth_month` and `federation_token` (T-0002). Each of the two new keys
carries the source patient's value when present and `null` when absent, so
existing callers that ignore unknown keys are unaffected. `consent_flags` is
not sent: `mirror.pdhc` (`RULES = 4`) derives it from `eps.pdhc.se`.

### 5.3 Generic FHIR write

On a CDR that accepts FHIR Patient writes, `birthDate` with a month fills
`birth_month`, and the two extensions above fill `consent_flags` and
`federation_token`. A value that does not meet the format is stored as null
(for consent: "no").

## 6. Legal classification (GDPR)

Data in this format is **pseudonymised personal data** under GDPR
Art. 4(5), not anonymous data: it can be attributed to a person with
additional information (the keys and the national identifier), which is
kept separately by mirror.pdhc under technical and organisational measures.
It therefore stays personal data (Recital 26) and health data (Art. 9).
Consequences:

- An analytical CDR needs a legal basis and a purpose, like any processing
  of health data. The purpose header and `consent_flags` record the latter.
- Data minimisation (Art. 5(1)(c)): no names, identifiers, exact birth date
  or notes; year and month of birth only.
- `federation_token` is linkable across regions by design. Its key is the
  most sensitive part of the scheme; with per-study keys (Phase 2) two
  studies cannot link the same patient.
- Results leave a node only as aggregates with `k` suppression.

This classification is the design intent; it has **not** been reviewed by a
data protection officer or lawyer (unverified).
