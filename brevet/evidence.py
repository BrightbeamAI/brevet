"""Harvesting overrides.

An expert corrects the agent's draft and uses their own version, the
final. The difference between draft and final, with the expert's reason,
is the override, so if the workflow already keeps both, nobody fills in a
separate form. A line-level diff and a check on decision-bearing words
classify it as *refining* (decision kept, expression changed;
``intent_preserved`` true) or *substituting* (a different decision;
``intent_preserved`` false), using CHAP's field. The dream cycle treats
substituting overrides as hard signals and refining ones as soft."""

from __future__ import annotations

import difflib
import re
from typing import Any

from brevet.identity import require_identity
from brevet.models import AgentManifest, OverrideRecord

# Words that usually flip a decision when they appear in only one of draft and
# final. A crude test on purpose: it is the same on every machine, and a person
# sees what it made of an override at the dawn gate.
_DECISION_MARKERS = {
    "approve", "approved", "reject", "rejected", "escalate", "escalated",
    "critical", "major", "minor", "pass", "fail", "hold", "release",
    "recall", "close", "reopen", "not", "no", "never", "must",
}


def _decision_tokens(text: str) -> set[str]:
    """The decision words in a text, also between quotes, asterisks or the
    punctuation of a JSON answer."""
    return set(re.findall(r"[a-z]+", text.lower())) & _DECISION_MARKERS


def harvest_override(
    *,
    task_id: str,
    draft: str,
    final: str,
    participant: str = "human:unknown",
    rationale: str = "",
    tags: list[str] | None = None,
    task_family: str = "default",
) -> OverrideRecord | None:
    """Return an OverrideRecord if final differs from draft, else None."""
    if draft.strip() == final.strip():
        return None

    diff_ops = []
    sm = difflib.SequenceMatcher(a=draft.splitlines(), b=final.splitlines())
    for op, a0, a1, b0, b1 in sm.get_opcodes():
        if op == "equal":
            continue
        diff_ops.append(
            {
                "op": op,
                "draft_lines": draft.splitlines()[a0:a1],
                "final_lines": final.splitlines()[b0:b1],
            }
        )

    # Refining vs substituting: if the set of decision-bearing tokens changed,
    # the human likely reached a different decision.
    intent_preserved = _decision_tokens(draft) == _decision_tokens(final)

    return OverrideRecord(
        task_id=task_id,
        participant=participant,
        intent_preserved=intent_preserved,
        diff=diff_ops,
        draft=draft,
        final=final,
        rationale=rationale,
        tags=tags or [],
        task_family=task_family,
    )


def captures(manifest: AgentManifest | None) -> bool:
    """Whether this workspace records corrections: it does unless the manifest
    sets ``runtime_safety.evidence.capture_overrides: false``."""
    evidence = ((manifest.runtime_safety or {}).get("evidence") if manifest else None) or {}
    return not isinstance(evidence, dict) or evidence.get("capture_overrides", True) is not False


def record_task(ledger, manifest: AgentManifest | None, *, task: str, family: str, draft: str,
                final: str = "", rationale: str = "", tags: list[str] | None = None,
                participant: str = "", chap_task: str = "") -> dict[str, Any]:
    """Record one finished task of an agent that Brevet does not run, such as a
    chat assistant: its draft, and the version a person kept. An empty final,
    or one identical to the draft, means the draft was accepted as it was. The
    participant defaults to the workspace owner. ``chap_task`` names the CHAP
    task that carries the same verdict, so the two count as one judgement."""
    if not captures(manifest):
        return {"recorded": False, "note": "this workspace records no corrections: agent.yaml "
                                           "sets runtime_safety.evidence.capture_overrides to "
                                           "false"}
    owner = (manifest.identity_policy or {}).get("owner") if manifest else None
    who = require_identity(participant or owner or "human:unknown", role="participant")
    linked = {"chap_task_id": chap_task.strip()} if chap_task.strip() else {}
    task_id = ledger.append("brevet.task", {
        "task": task, "task_family": family,
        "agent": manifest.agent if manifest else "agent",
        "agent_version": manifest.version if manifest else "0.0.0",
        "channel": (manifest.release or {}).get("channel", "shadow") if manifest else "shadow",
        **linked})
    ledger.append("brevet.artefact", {"task_id": task_id, "output": draft, "trace_len": 0,
                                      "trace": []}, refs=[task_id])
    out = {"task_id": task_id, "family": family, "participant": who}
    override = harvest_override(task_id=task_id, draft=draft, final=final or draft,
                                participant=who, rationale=rationale, tags=tags or [],
                                task_family=family)
    if override is None:
        ledger.append("brevet.artefact", {"task_id": task_id, "accepted_verbatim": True},
                      refs=[task_id])
        return {**out, "accepted_verbatim": True}
    override.chap_task_id = linked.get("chap_task_id")
    ledger.append("brevet.override", override.model_dump(), refs=[task_id])
    return {**out, "override_harvested": True, "intent_preserved": override.intent_preserved}
