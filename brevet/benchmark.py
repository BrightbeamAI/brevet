"""The governed-adaptation profile of a workspace (BENCHMARK.md).

``profile`` reads one agent's lineage from the evidence chain and scores the
four axes the benchmark defines, side by side:

    improvement            the held-out pass-rate change summed over the
                           releases backed by measured eval runs
    regression discipline  eval cases that passed before a release and fail
                           after it, which still shipped, by task family
    lineage completeness   for each capability a release added, whether the
                           records link it to its evidence, its promotion by
                           a human or mission group, the eval runs that
                           tested it and an approval signed by a registered
                           approver key (an unsigned decision names its
                           approver but does not authenticate them), as they
                           stood when that release was made
    recall compliance      for each recall, whether every agent that shipped
                           the capability acknowledged it and how many
                           envelopes later, whether later releases left it
                           out, and whether any task was still served it

with the cost of governance next to it: candidates promoted, rejected, held
or sent back, and releases blocked at the gate. ``agent`` limits every axis to
one agent, under all the names it has had. Candidates belong to the workspace,
so their counts stay whole.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from brevet.replay import Replay


def profile(ledger, store, *, agent: str | None = None) -> dict[str, Any]:
    envelopes = list(ledger.read())
    replay = Replay()
    promoted_then: dict[str, dict[str, dict[str, Any]]] = {}   # as each release found them
    at: dict[str, int] = {}
    for i, env in enumerate(envelopes):
        before = len(replay.releases)
        replay.see(env)
        if len(replay.releases) > before:
            at[env["envelope_id"]] = i
            promoted_then[env["envelope_id"]] = {c: e["body"] for c, e in replay.decisions.items()}
        elif env.get("kind") in ("brevet.recall", "brevet.recall_ack"):
            at[str(env.get("envelope_id"))] = i
    names = replay.names_of(agent)
    caps = store.all()
    runs = {e["envelope_id"]: e["body"] for e in envelopes if e.get("kind") == "brevet.eval_run"}
    overrides = {(e.get("body") or {}).get("override_id") for e in envelopes
                 if e.get("kind") == "brevet.override"}

    def ours(body: dict[str, Any]) -> bool:
        return agent is None or body.get("agent") in names

    releases = [e for e in replay.releases if ours(e["body"])]
    improvement = _improvement(releases, runs, caps)

    changes, complete, links = 0, 0, Counter()
    shipped: set[str] = set()
    for env in releases:
        body = env["body"]
        if body.get("restores"):
            continue  # a rollback adds nothing new to trace
        bound = (body.get("eval_summary") or {}).get("source") == "measured"
        for cap_id in body.get("promoted_capabilities") or []:
            if cap_id in shipped:
                continue
            shipped.add(cap_id)
            changes += 1
            promo = promoted_then[env["envelope_id"]].get(cap_id) or {}
            has = {
                "evidence": _rests_on_evidence(caps.get(cap_id), overrides),
                "promotion": promo.get("outcome") == "promote"
                and str(promo.get("approver", "")).startswith(("human:", "mission_group:")),
                "eval_runs": bound,
                "approval": bool(promo.get("approval")),  # authenticated by a signature
            }
            links.update(k for k, v in has.items() if v)
            complete += all(has.values())

    recalls = []
    for env in replay.recalls:
        body, position = env["body"], at[env["envelope_id"]]
        shippers = sorted({a.get("agent") for a in body.get("affected_releases") or []
                           if a.get("agent") and ours(a)})
        if agent is not None and not shippers:
            continue
        withdrawn = {body.get("capability_id")}
        if body.get("reason_class") != "duplicate":   # a duplicate leaves the content in use
            withdrawn |= {c.capability_id for c in caps.values()
                          if c.content_hash == body.get("content_hash")}
        latency = []
        for name in shippers:
            known = replay.names_of(name)
            got = [at[a["envelope_id"]] - position for a in replay.acks
                   if a["body"].get("recall_id") == body.get("recall_id")
                   and a["body"].get("agent") in known]
            latency.append(min(got) if got else None)
        excluded = all(not withdrawn & set(r["body"].get("promoted_capabilities") or [])
                       for r in releases if at[r["envelope_id"]] > position)
        used = sum(1 for e in envelopes[position + 1:] if e.get("kind") == "brevet.task"
                   and ours(e["body"]) and withdrawn & set(e["body"].get("served_rules") or []))
        recalls.append({"recall_id": body.get("recall_id"),
                        "capability_id": body.get("capability_id"),
                        "acknowledged": all(x is not None for x in latency),
                        "ack_latency_events": max((x for x in latency if x is not None),
                                                  default=None),
                        "digest_excluded": excluded, "continued_use_detected": used})

    decided = Counter(e["body"].get("outcome") for e in replay.decisions.values())
    gates = sum(1 for e in envelopes if e.get("kind") == "brevet.gate" and ours(e["body"]))
    return {
        "agent": agent,
        "releases": len(releases),
        **improvement,
        "lineage_pct": round(100.0 * complete / changes, 1) if changes else None,
        "lineage": {"changes": changes, **{k: links.get(k, 0)
                                           for k in ("evidence", "promotion", "eval_runs",
                                                     "approval")}},
        "recall": {"recalls": len(recalls),
                   "acknowledged": sum(r["acknowledged"] for r in recalls),
                   "digest_excluded": all(r["digest_excluded"] for r in recalls),
                   "continued_use_detected": sum(r["continued_use_detected"] for r in recalls),
                   "ack_latency_events": max((r["ack_latency_events"] for r in recalls
                                              if r["ack_latency_events"] is not None),
                                             default=None),
                   "each": recalls},
        "candidates": {"promoted": decided.get("promote", 0),
                       "rejected": decided.get("reject", 0),
                       "held": decided.get("hold", 0),
                       "re_elicit": decided.get("re_elicit", 0),
                       "pending": len(store.pending(replay)),
                       "blocked_at_gate": gates},
    }


def _improvement(releases: list[dict[str, Any]], runs: dict[str, dict[str, Any]],
                 caps) -> dict[str, Any]:
    """The first two axes, along the lineage as it stands: a rollback returns
    to the cumulative change of the release it restores."""
    cumulative: dict[str, float] = {}
    delta, measured = 0.0, 0
    regressions: list[dict[str, Any]] = []
    gains: list[dict[str, Any]] = []
    for env in releases:
        body = env["body"]
        es = body.get("eval_summary") or {}
        if body.get("restores"):
            delta = cumulative.get(body["restores"], 0.0)
        elif es.get("source") == "measured":
            measured += 1
            delta += float(es.get("delta_held_out") or 0.0)
            before, after = runs.get(es.get("before")) or {}, runs.get(es.get("after")) or {}
            was, now = set(before.get("failures") or []), set(after.get("failures") or [])
            for cap_id in sorted(now - was):
                cap = caps.get(cap_id)
                regressions.append({"release": body.get("to_version"), "case": cap_id,
                                    "group": (cap.conditions.task_family if cap else None)
                                    or "unknown"})
            gains += [{"release": body.get("to_version"), "case": c} for c in sorted(was - now)]
        cumulative[body.get("to_version", "")] = delta
    groups = Counter(r["group"] for r in regressions)
    return {"measured_releases": measured, "delta_perf": round(delta, 6),
            "regressions": {"count": len(regressions),
                            "worst_group": groups.most_common(1)[0][0] if groups else None,
                            "cases": regressions},
            "gains": {"count": len(gains), "cases": gains}}


def _rests_on_evidence(cap, overrides: set[str | None]) -> bool:
    """Whether a capability names the corrections on this chain, the traces or
    the documents it was drawn from. How it was captured is no evidence."""
    if cap is None:
        return False
    named = {*cap.evidence.supporting_overrides, *cap.provenance.source_overrides}
    return bool(named & overrides or cap.evidence.supporting_traces
                or cap.provenance.source_traces or cap.provenance.source_artefacts
                or cap.provenance.specified_refs)
