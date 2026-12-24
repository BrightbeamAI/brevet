"""What an agent may follow: the governed rules of a release, checked before
they are served.

``active_rules`` is what the MCP tool ``brevet_active`` returns, and what the
Claude Cowork example writes to its rules file when no MCP server is
attached; ``resolve`` is what a wrapped agent receives with each task. All
three apply the same checks:

- the evidence chain replays intact and holds every head anchored outside
  the workspace;
- the lock is the one the chain recorded for the latest release;
- that release's approval signatures are valid, and once approvers are
  registered it carries them (other invalid decisions are reported; they
  grant nothing, since locks and the register ignore them);
- the manifest is the one recorded and signed for that release;
- each rule is served exactly as it was released, content and conditions,
  whatever the store holds by now; a rule that was recalled is listed as
  recalled and left out; a rule the store no longer has as it was released,
  or switched off there without a recall or decision on the chain, is
  withheld and reported;
- a rule is served only inside its validity window and, when the task's
  context is known, only where its conditions match (conditions first).

On a failed check nothing is served. A rule that a newer promotion replaces
stays in use until the release that ships the newer one. Harness files changed
since the release are reported.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from brevet import anchor as anchors
from brevet.canonical import object_sha256
from brevet.harness import compare, inventory, lock_digest
from brevet.ledger import Ledger
from brevet.lifecycle import (
    Capabilities,
    CapabilityStore,
    is_entry,
    switched_off,
    verify_manifest_signature,
)
from brevet.models import AgentManifest, ApplicabilityContext, CapabilitiesLock
from brevet.recalls import flagged, is_acknowledged
from brevet.replay import Replay
from brevet.workdir import write_atomic
from brevet.workspace import UnreadableManifest, ledger_path, read_manifest

#: Capability kinds that govern live agent behaviour. Eval cases, tool
#: bindings and memory fragments stay in the workspace; they are never
#: served to a session as rules to follow.
GOVERNED_KINDS = {"prompt_rule", "skill", "escalation_rule", "loop_policy"}


def load_manifest(mpath: Path) -> AgentManifest | None:
    return read_manifest(mpath) if mpath.exists() else None


def load_lock(wd: Path, mpath: Path | None) -> CapabilitiesLock | None:
    """The lock on disk: beside the manifest, or in the workspace for an agent
    whose manifest is not a file. A damaged one reads as a lock of nothing,
    which matches no release."""
    from brevet.releases import load_lock_file, lock_path_for
    path = lock_path_for(wd, mpath)
    if not path.exists():
        return None
    return load_lock_file(path) or CapabilitiesLock(agent="", agent_version="")


def file_drift(lock: CapabilitiesLock | None, manifest: AgentManifest | None,
               wd: Path, mpath: Path) -> list[dict[str, Any]]:
    """Harness files that changed since the release locked them."""
    if lock is None or manifest is None or "files" not in lock.harness_sources:
        return []
    live, _ = inventory(manifest, mpath, workdir=wd, sources=["files"])
    return compare([c for c in lock.harness if c.kind == "file"], live)


# ------------------------------------------------------------- the current release

def current_release(wd: Path, mpath: Path | None, manifest: AgentManifest | None,
                    replay: Replay) -> tuple[dict[str, Any] | None, CapabilitiesLock | None, str]:
    """The release an agent is on: what the evidence chain recorded, the lock
    it shipped and why it cannot be used, if it cannot. A ``capabilities.lock``
    that is missing is written again from the archive; one that was changed is
    not, so the change is seen."""
    from brevet.releases import lock_path_for, released_lock
    path = lock_path_for(wd, mpath)
    on_disk = load_lock(wd, mpath)
    name = on_disk.agent if on_disk and on_disk.agent else manifest.agent if manifest else None
    newest, problem = replay.newest_release(name)
    if newest is None and on_disk is None and replay.releases:
        newest, problem = replay.releases[-1], ""   # renamed, and its lock is gone
    if newest is None:
        return None, None, ("capabilities.lock has no release on the evidence chain"
                            if on_disk is not None else "")
    body = newest["body"]
    version = body.get("to_version")
    if on_disk is not None and not (
            lock_digest(on_disk) == on_disk.lockfile_hash == body.get("lockfile_hash")):
        return body, None, (f"capabilities.lock does not match the digest recorded for "
                            f"release {version}")
    lock = on_disk or released_lock(wd, mpath, body)
    if lock is None:
        return body, None, (f"capabilities.lock is missing, and the workspace keeps no archive "
                            f"of release {version}")
    if on_disk is None:
        try:
            write_atomic(path, lock.model_dump_json(indent=2))
        except OSError:
            pass  # a read-only project still serves from the archive
    if problem:
        return body, lock, (f"release {version} carries invalid approval signatures "
                            f"({problem.split('; ')[0]}); run brevet verify")
    if replay.register.enabled and not body.get("approval"):
        return body, lock, (f"approvers are registered, but release {version} carries no "
                            f"approver signatures; release again with their signatures")
    return body, lock, ""


# ------------------------------------------------------------- the rules

def resolve(lock: CapabilitiesLock, caps: Capabilities, replay: Replay, *,
            context: ApplicabilityContext | None = None,
            at: datetime | None = None) -> dict[str, list]:
    """Sort a lock's governed entries into the rules to serve and the ones
    that are recalled, decided against since the release, withheld, out of
    their validity window or not applicable to this context."""
    now = at or datetime.now(timezone.utc)
    out: dict[str, list] = {"rules": [], "recalled": [], "decided_against": [], "withheld": [],
                            "expired": [], "not_applicable": [], "changed": []}
    for entry in lock.resolved:
        cid = entry.capability_id
        if entry.kind not in GOVERNED_KINDS:
            continue
        recall = replay.recall_of(cid, entry.content_hash)
        if recall is not None:
            out["recalled"].append({
                "capability_id": cid, "recall_id": recall.get("recall_id"),
                "reason": recall.get("reason"), "severity": recall.get("severity"),
                "action": recall.get("action")})
            continue
        if replay.outcome(cid) not in (None, "promote"):
            out["decided_against"].append(cid)
            continue
        cap = caps.as_released(entry)
        if cap is None or switched_off(caps.get(cid) or cap, replay):
            out["withheld"].append(cid)
            continue
        if not cap.conditions.in_effect(now):
            out["expired"].append(cid)
            continue
        if context is not None and not cap.conditions.matches(context):
            out["not_applicable"].append(cid)
            continue
        if cap is not caps.get(cid) and not is_entry(caps[cid], entry):
            out["changed"].append(cid)
        decision = (replay.decisions.get(cid) or {}).get("body") or {}
        out["rules"].append({
            "capability_id": cid,
            "kind": entry.kind,
            "authority_layer": entry.authority_layer,
            "approved_by": decision["approver"] if decision.get("approver")
            and decision.get("to_layer") == entry.authority_layer else entry.approved_by,
            "content_hash": entry.content_hash,
            "content": cap.content.strip(),
            "conditions": {k: v for k, v in cap.conditions.model_dump().items() if v},
        })
    return out


def rules_text(rules: list[dict[str, Any]], version: str | None = None) -> str:
    """The governed rules as a plain block an agent can read."""
    if not rules:
        return ""
    head = f"Governed rules (Brevet release {version})" if version else "Governed rules"
    lines = [head + ", approved by people; follow each where its conditions apply:"]
    for r in rules:
        cond = ", ".join(f"{k}={v}" for k, v in r["conditions"].items())
        text = r["content"].replace("\n", "\n  ")
        lines.append(f"- [{r['authority_layer']}] {text}" + (f" ({cond})" if cond else ""))
    return "\n".join(lines)


def active_rules(wd: Path, mpath: Path, *, ledger: Ledger | None = None,
                 store: CapabilityStore | None = None,
                 context: ApplicabilityContext | None = None) -> dict[str, Any]:
    """The governed rules a session may follow now, or the reason there are none."""
    from brevet.releases import finish_publishing

    def nothing(reason: str, *, chain_ok: bool, **more: Any) -> dict[str, Any]:
        return {"count": 0, "active": [], "chain_ok": chain_ok, **more,
                "error": f"{reason}; follow no governed rules and tell the user"}

    try:
        manifest = load_manifest(mpath)
        ledger = ledger or Ledger(ledger_path(wd, manifest), anchoring=False)
        if finish_publishing(wd, ledger):
            manifest = load_manifest(mpath)
    except (UnreadableManifest, RuntimeError, OSError) as e:
        return nothing(str(e), chain_ok=True)
    ok, n = ledger.verify()
    if not ok:
        return {"count": 0, "active": [], "chain_ok": False,
                "error": f"the evidence chain is broken at envelope {n + 1}; follow no "
                         f"governed rules and tell the user to run brevet verify"}
    anchor_report = anchors.check(ledger, wd, manifest=manifest)
    if not anchor_report["ok"]:
        return nothing("the evidence chain does not match its anchors ("
                       + "; ".join(anchor_report["problems"]) + ")", chain_ok=False)
    replay = Replay(ledger.read())
    body, lock, problem = current_release(wd, mpath, manifest, replay)
    if body is None and not problem:
        return {"count": 0, "active": [], "chain_ok": True, "note": "no signed release yet"}
    known = {"agent": body.get("agent"), "agent_version": body.get("to_version")} if body else {}
    if problem or lock is None or body is None:
        return nothing(problem, chain_ok=True, **known)
    version, digest = body.get("to_version"), lock.lockfile_hash
    manifest_changed = bool(
        manifest is not None and body.get("manifest_hash")
        and object_sha256(manifest.unsigned_payload()) != body["manifest_hash"])
    signature = "not checked: this release predates recorded signing keys"
    if body.get("signer_public_key"):
        if (manifest is None or manifest.version != version or manifest_changed
                or not verify_manifest_signature(manifest, body["signer_public_key"])
                or (manifest.release or {}).get("lockfile_hash") != digest):
            return nothing(f"the manifest is not the one signed for release {version}",
                           chain_ok=True, **known)
        signature = "verified"
    if not manifest_changed and manifest is not None:
        from brevet.releases import ensure_archive
        ensure_archive(wd, manifest, lock, mpath, body)

    caps = (store or CapabilityStore(wd / "capabilities.jsonl")).all()
    sorted_ = resolve(lock, caps, replay, context=context)
    names = replay.names_of(lock.agent)
    out: dict[str, Any] = {
        "agent": lock.agent,
        "agent_version": lock.agent_version,
        "lockfile_hash": lock.lockfile_hash,
        "chain_ok": True,
        "anchors": _anchor_summary(anchor_report),
        "signature": signature,
        "signed_approvals": ("required and verified" if replay.register.enabled
                             else "not required in this workspace"),
        "count": len(sorted_["rules"]),
        "active": sorted_["rules"],
    }
    if sorted_["recalled"]:
        for item in sorted_["recalled"]:
            item["acknowledged"] = is_acknowledged(replay, item["recall_id"], names, "mcp")
        out["recalled"] = sorted_["recalled"]
        if not all(item["acknowledged"] for item in sorted_["recalled"]):
            out["recall_notice"] = (
                "these rules were recalled: stop applying them now, even if they were "
                "served earlier in this session, then call brevet_acknowledge with their "
                "recall ids")
    confirm = _recalls_to_confirm(replay, names,
                                  {item["recall_id"] for item in sorted_["recalled"]})
    if confirm:
        out["recalls_to_confirm"] = confirm
        out["confirm_notice"] = (
            "these recalls flagged earlier releases of this agent and are not in the release "
            "served here; call brevet_acknowledge with their recall ids to confirm")
    if sorted_["decided_against"]:
        out["decided_against"] = sorted_["decided_against"]
        out["decided_against_notice"] = (
            "a person has decided against these rules since the release that ships them, so "
            "they are no longer served; the next release leaves them out")
    if sorted_["expired"]:
        out["expired"] = sorted_["expired"]
    if sorted_["not_applicable"]:
        out["not_applicable"] = sorted_["not_applicable"]
    if sorted_["withheld"]:
        out["withheld"] = sorted_["withheld"]
        out["warning"] = ("these capabilities are missing, switched off without a recall, or "
                          "their content or conditions no longer match the release, so they "
                          "were not served; tell the user")
    if sorted_["changed"]:
        out["changed_since_release"] = sorted_["changed"]
        out["changed_notice"] = ("the workspace holds a later version of these rules, which no "
                                 "release has shipped; they are served as they were released")
    if replay.invalid:
        out["approvals_warning"] = (f"{len(replay.invalid)} other decision(s) on the evidence "
                                    f"chain do not count, because their signatures are missing "
                                    f"or invalid; tell the user to run brevet verify")
    if manifest_changed:
        out["manifest_warning"] = (f"agent.yaml changed after release {version}; tell the "
                                   f"user the change is not under change control until they "
                                   f"release it")
    drift = file_drift(lock, manifest, wd, mpath)
    if drift:
        out["harness_drift"] = drift
        out["harness_warning"] = ("harness files changed since this release; tell the user "
                                  "they are not under change control until released")
    return out


def _recalls_to_confirm(replay: Replay, names: set[str | None],
                        served: set[str | None]) -> list[dict]:
    """Recalls that flagged this agent's releases, are not in the release
    served now and that no session has confirmed yet."""
    return [{"recall_id": r.get("recall_id"), "capability_id": r.get("capability_id"),
             "reason": r.get("reason")}
            for r in (e["body"] for e in replay.recalls)
            if r.get("recall_id") and r["recall_id"] not in served and flagged(r, names)
            and not is_acknowledged(replay, r["recall_id"], names, "mcp")]


def _anchor_summary(report: dict[str, Any]) -> str:
    if not report["configured"]:
        return "none configured"
    reached = [t for t in report["targets"] if t.get("reachable")]
    missed = [t["ref"] for t in report["targets"] if not t.get("reachable")]
    text = f"verified against {len(reached)} of {len(report['targets'])} anchor(s)"
    if missed:
        text += f"; unreachable: {', '.join(missed)}"
    if report.get("unanchored"):
        text += (f"; {report['unanchored']} governing step(s) since the last anchor, "
                 f"waiting to be anchored (brevet anchor)")
    return text
