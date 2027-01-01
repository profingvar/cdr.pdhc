"""Is this row synthetic? One rule, used by every place that could let it
leave the platform (#1000).

Synthetic data is labelled with real concepts and looks like real care. Once
it reaches an external party (Cambio) it becomes that party's record and
cannot be taken back from here, so the Cambio queue must never carry it.

A row is synthetic when its writer is a generator, or when it carries the id
of a generation run. Either is sufficient: a cohort promoted by cdr-transfer
keeps its sim_run_id (#821) even if the hop that wrote it was not sim.

T-0039: for a demonstrator, named runs may pass `flask extract-notes` and the
mirror's source door (`CDR_ALLOW_MIRROR_SIM_RUN_IDS`, empty by default). That
never makes a row less synthetic: `synthetic_reason`, which guards Cambio, does
not know the list exists.
"""
import logging
import re

from flask import current_app

log = logging.getLogger(__name__)

#: Services whose every row is generated, never observed.
SYNTHETIC_SOURCES = frozenset({"sim.pdhc"})

#: The two tags that name a row's run: sim.pdhc's own (in ``code``), and the one
#: this CDR stamps from X-Sim-Run-Id on a FHIR write (in ``display``).
SIM_RUN_SYSTEM = "https://sim.pdhc.se/CodeSystem/synthetic/run"
CDR_SIM_SYSTEM = "https://cdr.pdhc.se/CodeSystem/sim"

#: What a listed run id may look like; clinical_context.sim_run_id holds 64
#: characters. No wildcard character is in it, so "*" can never be listed.
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")


def synthetic_reason(*, source_service=None, context_source=None, sim_run_id=None):
    """None for real data; otherwise the reason, in words, for the audit."""
    for src in (source_service, context_source):
        if src and src in SYNTHETIC_SOURCES:
            return f"synthetic: source {src} (#1000)"
    if sim_run_id:
        return f"synthetic: sim_run_id {sim_run_id} (#1000)"
    return None


def allowed_mirror_runs() -> frozenset[str]:
    """The run ids in CDR_ALLOW_MIRROR_SIM_RUN_IDS. Empty = none (default).
    Anything that is not one exact id, a wildcard above all, is ignored."""
    text = current_app.config.get("CDR_ALLOW_MIRROR_SIM_RUN_IDS") or ""
    listed = {part.strip() for part in text.split(",")} - {""}
    runs = frozenset(r for r in listed if _RUN_ID.fullmatch(r))
    if len(runs) != len(listed):
        log.warning("CDR_ALLOW_MIRROR_SIM_RUN_IDS: %d entr(ies) ignored, not an "
                    "exact sim_run_id", len(listed) - len(runs))
    return runs


def run_ids(tags, *context_runs) -> set[str]:
    """Every run id a row states, in its ``meta.tag`` and its clinical context.
    A run tag without a usable id counts as "", which is never allowed."""
    found = {r for r in context_runs if r}
    for t in tags if isinstance(tags, list) else []:
        if isinstance(t, dict) and t.get("system") in (SIM_RUN_SYSTEM, CDR_SIM_SYSTEM):
            value = t.get("code" if t["system"] == SIM_RUN_SYSTEM else "display")
            found.add(value if isinstance(value, str) else "")
    return found


def allowed_run(found: set[str], allowed: frozenset[str]) -> str | None:
    """The row's run when it may pass, else None. A row that names no run, or
    two different ones, is not identified and stays out."""
    return next(iter(found)) if len(found) == 1 and found <= allowed else None
