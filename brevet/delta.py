"""The dream cycle: mining recurring overrides into candidate capabilities.

This module reads the overrides experts recorded against the agent's
drafts and looks for ones that keep recurring. Each recurring group
becomes one candidate capability, with no authority until a human
promotes it at the dawn gate.

How overrides are grouped: two overrides belong together when they share
the same task family, the same override kind and the same first tag. The
kind is *substituting* (the expert reached a different decision; recorded
as ``hard_fail``) or *refining* (same decision, better expressed;
``soft_fail``). This grouping key follows the failure signature of
Self-Harness, phi = (cause, causal_status, mechanism). The paper calls the
comparison between what was actually done and what the signed harness
specified the difference signal, written enacted ⊖ specified.

What counts: one person's judgement of one task counts once in a group,
however often they saved it, and the newest record of it is the one used. A
CHAP task with several rounds of review is one task.

When a group is proposed again: a candidate nobody has decided on yet, or
that was held or sent back, is replaced as soon as the group gains a
correction. After a promotion, a rejection or a recall the group must gain
as many new corrections as a first candidate needs. A candidate drawn from
the same group as promoted rules names them in ``supersedes``: promoting it
retires them, so one lesson is not served twice.

Nothing here can promote anything: every candidate starts in the Evidence
layer with validation_state=captured. ``dream_cycle`` runs one cycle and
adds only what is new, so it can run every night.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from brevet.consent import allowed, dream_settings, normalise
from brevet.models import (
    ApplicabilityContext,
    CapabilityEvidence,
    CapabilityKind,
    CapabilityObject,
    OverrideRecord,
    Provenance,
    RevocationStatus,
    SourcePathway,
    ValidationState,
    _now,
    new_id,
)

MIN_RECURRENCE = 3  # endogenous candidates need recurrence before proposal

#: Tags that say how an override arrived. The mechanism a group of overrides
#: shares is named by a tag that says what they are about.
MARKER_TAGS = frozenset({"chap-ingest", "rejected"})

_UNTAGGED = "untagged"
_REASONS = 5          # the newest reasons a candidate quotes
_REASON_LENGTH = 240  # the characters it quotes of each

#: One person's judgement of one task.
Judgement = tuple[str, str]


@dataclass(frozen=True)
class FailureSignature:
    cause: str            # verifier- or override-grounded terminal cause
    causal_status: str    # hard_fail (substituting) | soft_fail (refining)
    mechanism: str        # abstract agent mechanism, from tags or trace shape


def signature_of(override: OverrideRecord) -> FailureSignature:
    mechanism = next((t for t in override.tags if t and t not in MARKER_TAGS), _UNTAGGED)
    return FailureSignature(
        cause=f"override:{override.task_family}",
        causal_status="soft_fail" if override.intent_preserved else "hard_fail",
        mechanism=mechanism,
    )


def judgement_of(override: OverrideRecord) -> Judgement:
    """The task and the person an override belongs to."""
    return (override.chap_task_id or override.task_id or override.override_id,
            normalise(override.participant))


def _groups(overrides: Iterable[OverrideRecord]
            ) -> dict[FailureSignature, dict[Judgement, OverrideRecord]]:
    """The overrides by signature, the newest record of each judgement."""
    groups: dict[FailureSignature, dict[Judgement, OverrideRecord]] = defaultdict(dict)
    for override in overrides:   # oldest first
        members = groups[signature_of(override)]
        members.pop(judgement_of(override), None)
        members[judgement_of(override)] = override
    return groups


# ------------------------------------------------------- what was proposed before

def _promoted(cap: CapabilityObject) -> bool:
    return cap.revocation_status == RevocationStatus.active and cap.validation_state in (
        ValidationState.promoted_to_advisory, ValidationState.promoted_to_controlled)


def _undecided(cap: CapabilityObject) -> bool:
    """Pending, held or sent back for another look."""
    return (cap.revocation_status in (RevocationStatus.active,
                                      RevocationStatus.under_re_elicitation)
            and not _promoted(cap)
            and cap.validation_state != ValidationState.superseded)


class Proposed:
    """The capabilities drawn from each group of overrides so far."""

    def __init__(self, caps: Iterable[CapabilityObject], recorded: Iterable[OverrideRecord],
                 leave_out: Iterable[str] = ()):
        by_id = {o.override_id: o for o in recorded}
        out = set(leave_out)
        self._by_signature: dict[FailureSignature,
                                 list[tuple[CapabilityObject, frozenset[Judgement]]]] = \
            defaultdict(list)
        for cap in caps:
            if cap.capability_id in out or cap.kind == CapabilityKind.eval_case:
                continue
            sources = [by_id[i] for i in cap.provenance.source_overrides if i in by_id]
            signatures = {signature_of(o) for o in sources}
            if len(signatures) == 1:
                self._by_signature[signatures.pop()].append(
                    (cap, frozenset(judgement_of(o) for o in sources)))

    def wants(self, signature: FailureSignature, judgements: Iterable[Judgement]) -> bool:
        """Whether a group holds enough that is new to put before a person."""
        now, before = set(judgements), self._by_signature.get(signature, [])
        decided = set().union(*(j for cap, j in before if not _undecided(cap)
                                and cap.validation_state != ValidationState.superseded))
        seen = set().union(*(j for _, j in before))
        return len(now - decided) >= MIN_RECURRENCE and bool(now - seen)

    def undecided(self, signature: FailureSignature) -> list[CapabilityObject]:
        return [cap for cap, _ in self._by_signature.get(signature, []) if _undecided(cap)]

    def promoted(self, signature: FailureSignature) -> list[CapabilityObject]:
        return [cap for cap, _ in self._by_signature.get(signature, []) if _promoted(cap)]

    def covered(self) -> dict[str, str]:
        """Each promoted rule whose corrections another promoted rule holds as
        well, with that rule: the two tell the agent the same thing twice."""
        out = {}
        for group in self._by_signature.values():
            rules = [(cap, j) for cap, j in group if _promoted(cap)]
            for cap, j in rules:
                wider = [(len(k), other.capability_id) for other, k in rules if j < k]
                if wider:
                    out[cap.capability_id] = max(wider)[1]
        return out


def overlapping(ledger, store) -> dict[str, str]:
    """The promoted rules another promoted rule already covers, as
    ``{rule: the rule that covers it}``. Rejecting or recalling the covered
    one leaves the lesson in a single rule."""
    return Proposed(store.all().values(), load_overrides(ledger)).covered()


# ---------------------------------------------------------------------- mining

def mine(
    overrides: Iterable[OverrideRecord],
    *,
    model_family: str | None = None,
    run_id: str | None = None,
    assist=None,
    ledger=None,
    proposed: Proposed | None = None,
) -> list[CapabilityObject]:
    """Cluster overrides by exact signature agreement (deterministic,
    evaluator-grounded, no latent similarity search) and emit one candidate
    per cluster with recurrence >= MIN_RECURRENCE. With ``proposed``, a
    cluster that holds nothing new since its last candidate is skipped before
    any drafting, and a candidate names the promoted rules it replaces."""
    run_id = run_id or new_id("dream")
    proposed = proposed or Proposed([], [])
    candidates: list[CapabilityObject] = []
    for sig, group in sorted(_groups(overrides).items(),
                             key=lambda kv: len(kv[1]), reverse=True):
        members = list(group.values())
        if len(members) < MIN_RECURRENCE or not proposed.wants(sig, group):
            continue
        reasons = [m.rationale for m in reversed(members)]
        kind, content, assist_used = _draft_intervention(
            sig, reasons, assist=assist, ledger=ledger, count=len(members))
        kind_of = "substituting" if sig.causal_status == "hard_fail" else "refining"
        cand = CapabilityObject(
            title=(f"{sig.mechanism}: {len(members)} {kind_of} overrides "
                   f"in {_family_of(sig)}"),
            kind=kind,
            content=content,
            source_pathway=SourcePathway.endogenous,
            provenance=Provenance(
                mined_by=run_id,
                source_overrides=[m.override_id for m in members],
                source_traces=[m.trace_ref for m in members if m.trace_ref],
                capture_method="delta_mining/override_clustering",
            ),
            conditions=ApplicabilityContext(
                task_family=members[0].task_family, model_family=model_family
            ),
            evidence=CapabilityEvidence(
                recurrence_count=len(members),
                supporting_overrides=[m.override_id for m in members],
                evidence_strength="weak" if len(members) < 6 else "moderate",
                uncertainty=("These corrections carry no tag, so they may be about different "
                             "things." if sig.mechanism == _UNTAGGED else None),
            ),
            confidence=min(0.2 + 0.05 * len(members), 0.6),
            supersedes=[c.capability_id for c in proposed.promoted(sig)],
        )
        if assist_used:
            cand.provenance.model_provider = assist.provider
            cand.provenance.model_name = assist.model
            cand.provenance.model_output_status = "draft"
        cand.seal()
        candidates.append(cand)
    return candidates


def dream_cycle(ledger, store, *, model_family: str | None = None,
                assist=None, consent=None, manifest=None) -> dict[str, Any]:
    """Run one dream cycle and add only what is new.

    The manifest's ``runtime_safety.dream`` block decides what the cycle may
    do: ``enabled: false`` switches it off, ``consent_scope`` says whose
    overrides it learns from (``brevet.consent``), and ``eval_cases: false``
    leaves out eval cases, which are otherwise compiled once per task whose
    decision an expert changed and whose final they kept. ``consent`` replaces
    the manifest's scope with a check of the caller's own.

    The summary counts the ``overrides`` read, the ``candidates`` and
    ``eval_cases`` added, the older candidates ``superseded`` and the overrides
    left out ``without_consent``. A ``note`` says why a cycle could not learn."""
    settings = dream_settings(manifest)
    out: dict[str, Any] = {"overrides": 0, "candidates": 0, "eval_cases": 0, "superseded": 0,
                           "without_consent": 0}
    if settings.get("enabled", True) is False:
        return {**out, "note": "the dream cycle is switched off in agent.yaml "
                               "(runtime_safety.dream.enabled: false)"}
    from brevet.workspace import workspace_lock

    may = consent if consent is not None else allowed(manifest, ledger)
    recorded = load_overrides(ledger)
    overrides = [o for o in recorded if may(o.participant)]
    out["overrides"] = len(overrides)
    out["without_consent"] = len(recorded) - len(overrides)
    if recorded and getattr(may, "note", ""):
        out["note"] = may.note
    # a recall for withdrawn consent says nothing about what the others wrote
    without = {b.get("capability_id") for e in ledger.read("brevet.recall")
               if (b := e.get("body") or {}).get("reason_class") == "consent_withdrawn"}
    # a model may take its time over the wording, so nothing is held meanwhile
    drafts = mine(overrides, model_family=model_family, assist=assist, ledger=ledger,
                  proposed=Proposed(store.all().values(), recorded, leave_out=without))
    by_id = {o.override_id: o for o in overrides}
    with workspace_lock(store.path.parent):
        existing = list(store.all().values())   # a person may have decided since
        proposed = Proposed(existing, recorded, leave_out=without)
        known_hashes = {c.content_hash for c in existing if c.content_hash}
        for cand in drafts:
            members = [by_id[i] for i in cand.provenance.source_overrides]
            signature = signature_of(members[0])
            if cand.content_hash in known_hashes \
                    or not proposed.wants(signature, map(judgement_of, members)):
                continue  # it exists already, possibly recalled, or was decided meanwhile
            cand.supersedes = [c.capability_id for c in proposed.promoted(signature)]
            for old in proposed.undecided(signature):
                _supersede(store, old, cand)
                out["superseded"] += 1
            store.add(cand)
            ledger.append("brevet.candidate",
                          {"capability_id": cand.capability_id, "title": cand.title,
                           "recurrence": cand.evidence.recurrence_count,
                           "content_hash": cand.content_hash,
                           **({"supersedes": cand.supersedes} if cand.supersedes else {})},
                          refs=[cand.capability_id])
            known_hashes.add(cand.content_hash)
            out["candidates"] += 1
        if settings.get("eval_cases", True) is not False:
            out["eval_cases"] = _compile_cases(store, existing, recorded, overrides)
    return out


def _supersede(store, old: CapabilityObject, new: CapabilityObject) -> None:
    """Set an undecided candidate aside for the one that covers it now."""
    old.validation_state = ValidationState.superseded
    old.revocation_status = RevocationStatus.superseded
    old.lineage.append(f"superseded_by:{new.capability_id}")
    old.updated_at = _now()
    store.add(old)


def _compile_cases(store, existing: list[CapabilityObject], recorded: list[OverrideRecord],
                   overrides: list[OverrideRecord]) -> int:
    """One eval case per judgement that changed the agent's decision and kept
    a final. When the expert saved another final since, the case for it
    replaces the earlier one."""
    from brevet.evals import compile_eval_case

    by_id = {o.override_id: o for o in recorded}
    compiled: dict[Judgement, CapabilityObject] = {}
    sources: set[str] = set()
    for cap in existing:
        if cap.kind == CapabilityKind.eval_case:
            sources.update(cap.provenance.source_overrides)
            for i in cap.provenance.source_overrides:
                if i in by_id and (_undecided(cap) or _promoted(cap)):
                    compiled[judgement_of(by_id[i])] = cap
    newest = {judgement_of(o): o for o in overrides if not o.intent_preserved and o.final}
    added = 0
    for judgement, override in newest.items():
        if override.override_id in sources:
            continue
        case, old = compile_eval_case(override), compiled.get(judgement)
        if old is not None:
            before = by_id[old.provenance.source_overrides[0]]
            if (before.draft, before.final) == (override.draft, override.final):
                continue   # saved again as it was
            if _promoted(old):
                case.supersedes = [old.capability_id]
            else:
                _supersede(store, old, case)
        store.add(case)
        added += 1
    return added


# --------------------------------------------------------------- the wording

def _family_of(sig: FailureSignature) -> str:
    """The task family a signature came from, for human-readable text."""
    return sig.cause.split(":", 1)[1] if sig.cause.startswith("override:") else sig.cause


def _shorten(text: str, limit: int = _REASON_LENGTH) -> str:
    """A reason on one line, cut after a whole sentence where one fits, and
    otherwise between two words."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    head = text[:limit + 1]
    stop = max(head.rfind(mark) for mark in (". ", "! ", "? ", "; "))
    if stop >= limit // 3:
        return head[:stop + 1].rstrip(";")
    space = head.rfind(" ", 0, limit - 3)
    return head[:space if space > 0 else limit - 4].rstrip(" ,;:") + " ..."


def _draft_intervention(
    sig: FailureSignature, rationales: list[str], *, assist=None, ledger=None,
    count: int = 0,
) -> tuple[CapabilityKind, str, bool]:
    """Draft a candidate's text from a cluster of overrides and their reasons,
    the newest first.

    Deterministic template by default, written in plain language because a
    human reads it at the dawn gate. A ModelAssist, where one is given, may word
    the rule better. The call is logged as a brevet.model_assist envelope, its
    output is a draft, and the template is used when it fails.
    Returns (kind, content, assist_used).
    """
    unique = list(dict.fromkeys(s for r in rationales if (s := _shorten(r))))[:_REASONS]
    listed = " ".join(f"({i}) {r}" for i, r in enumerate(unique, 1)) if len(unique) > 1 \
        else "".join(unique)
    why = f"Their reason{'s, newest first' if len(unique) > 1 else ''}: {listed}" if unique \
        else "They recorded no reason."
    about = "" if sig.mechanism == _UNTAGGED else f" tagged '{sig.mechanism}'"
    where = f"In {_family_of(sig)} work{about}, reviewers"
    times = f"{count} times" if count else "repeatedly"
    if sig.causal_status == "hard_fail":
        template = (f"{where} changed the agent's decision {times}. "
                    f"Follow their decision when the same situation comes up. {why}")
    else:
        template = (f"{where} kept the agent's decision and reworded it {times}. "
                    f"Word it their way from the first draft. {why}")

    if assist is not None and getattr(assist, "provider", "none") != "none":
        from brevet.assist import log_assist
        prompt = (
            "You draft ONE minimal harness rule for an LLM agent. Evidence:\n"
            f"- what the corrections are about: {sig.mechanism} ({sig.causal_status})\n"
            f"- the reviewers' reasons: {listed or 'none recorded'}\n"
            "Reply with a single imperative rule (<=60 words), no preamble. "
            "The rule must only restate what the evidence supports."
        )
        drafted = assist.draft(prompt)
        if ledger is not None:
            log_assist(ledger, assist, purpose="draft_intervention",
                       prompt=prompt, output=drafted, used=bool(drafted))
        if drafted:
            rule = drafted.strip()
            rule += "" if rule.endswith((".", "!", "?")) else "."
            return CapabilityKind.prompt_rule, f"{rule} {why}", True

    return CapabilityKind.prompt_rule, template, False


# ------------------------------------------------------------------- the evidence

def load_overrides(ledger) -> list[OverrideRecord]:
    """Every override on the evidence chain, oldest first. An override that was
    imported from CHAP, or that a session linked to a CHAP task, names it."""
    out: list[OverrideRecord] = []
    chap_tasks: dict[str, str] = {}
    for env in ledger.read():
        body = env.get("body")
        if not isinstance(body, dict):
            continue
        if env.get("kind") == "brevet.task" and body.get("chap_task_id"):
            chap_tasks[str(env.get("envelope_id"))] = str(body["chap_task_id"])
        elif env.get("kind") == "brevet.override":
            try:
                override = OverrideRecord(**body)
            except (TypeError, ValueError):
                continue  # a malformed body is evidence of nothing
            if not override.chap_task_id:
                override.chap_task_id = chap_tasks.get(override.task_id)
            out.append(override)
    return out
