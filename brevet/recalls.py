"""Recall acknowledgements: proof that running agents stopped using a
recalled capability.

A recall is recorded once, on the evidence chain. Every place an agent
receives its governed rules then confirms, on the same chain, that the
recalled capability no longer reaches the agent:

    wrapped agent   Brevet serves the agent its rules with each task, so a
                    recalled rule is withheld from the next task on, and
                    that task acknowledges it. An agent that does not take
                    its rules from Brevet cannot be shown to have stopped:
                    outside the shadow channel it refuses to run until a
                    release without the capability (a new release or a
                    rollback), and the first task under that release
                    acknowledges it.
    MCP session     ``brevet_active`` lists the recalled rules and tells the
                    assistant to stop applying them; the assistant then calls
                    ``brevet_acknowledge``.

A recall is complete when every agent that shipped the capability has
acknowledged it. ``brevet recalls`` and ``brevet_status`` show what is
still open. A recall that lacks the signatures its workspace requires is no
recall, and is left out everywhere here.
"""

from __future__ import annotations

from typing import Any

from brevet.models import _now
from brevet.replay import Replay


def acknowledge(ledger, recall: dict[str, Any], *, agent: str, release: str | None,
                serving_point: str, how: str, task_id: str | None = None) -> str:
    """Record that one serving point stopped giving the agent this capability."""
    body = {"recall_id": recall.get("recall_id"), "capability_id": recall.get("capability_id"),
            "content_hash": recall.get("content_hash"), "agent": agent, "release": release,
            "serving_point": serving_point, "how": how, "acknowledged_at": _now()}
    if task_id:
        body["task_id"] = task_id
    return ledger.append("brevet.recall_ack", body,
                         refs=[x for x in (task_id, recall.get("capability_id")) if x])


def is_acknowledged(replay: Replay, recall_id: str | None, names: set[str | None],
                    serving_point: str | None = None) -> bool:
    """Whether an agent, under any of its names, confirmed a recall."""
    return any(a["body"].get("recall_id") == recall_id and a["body"].get("agent") in names
               and serving_point in (None, a["body"].get("serving_point"))
               for a in replay.acks)


def flagged(recall: dict[str, Any], names: set[str | None]) -> bool:
    """Whether a recall flagged a release of an agent, under any of its names."""
    return any(a.get("agent") in names for a in recall.get("affected_releases") or [])


def status(ledger, replay: Replay | None = None) -> list[dict[str, Any]]:
    """Each recall with the agents that shipped it, who has acknowledged it,
    and whether it is complete."""
    replay = replay or Replay(ledger.read())
    out = []
    for r in (e["body"] for e in replay.recalls):
        agents = sorted({a.get("agent") for a in r.get("affected_releases") or []
                         if a.get("agent")})
        confirmed = [a["body"] for a in replay.acks
                     if a["body"].get("recall_id") == r.get("recall_id")]
        waiting = [name for name in agents
                   if not is_acknowledged(replay, r.get("recall_id"), replay.names_of(name))]
        out.append({"recall_id": r.get("recall_id"), "capability_id": r.get("capability_id"),
                    "issued_at": r.get("issued_at"), "reason": r.get("reason"),
                    "action": r.get("action"),
                    "affected": [{"agent": a.get("agent"), "version": a.get("version")}
                                 for a in r.get("affected_releases") or []],
                    "acknowledged": [{"agent": a.get("agent"), "release": a.get("release"),
                                      "serving_point": a.get("serving_point"),
                                      "how": a.get("how"), "at": a.get("acknowledged_at")}
                                     for a in confirmed],
                    "waiting_for": waiting, "complete": not waiting})
    return out
