#!/usr/bin/env python3
"""Bridge between Claude (Desktop / Cowork) and a Brevet workspace.

Treats the chat assistant as the governed agent: Claude drafts, the human
ships a final, and this tool records the pair as Brevet evidence. Sessions
take their governed rules from brevet_active; ``apply`` also writes the
latest signed release to a readable rules file, and recalls remove them.

Identities are read from the workspace's ``agent.yaml``
(``identity_policy.owner``), so this file contains nothing personal.
Authority decisions (dawn, release, recall) always require an explicit
``--approver`` / ``--issued-by``: the runtime rejects machine identities, and
this tool never defaults them. Where the workspace requires signed
approvals, take those decisions with ``brevet dawn``, ``brevet release`` and
``brevet recall``, which ask for the signature.

Subcommands
  record   log one task: Claude's draft + the human's shipped final
  dream    mine recorded overrides into candidate capabilities
  pending  list candidates awaiting a dawn decision
  dawn     apply one dawn decision (requires --approver)
  release  gate, lock, sign the next version (requires --approver)
  recall   withdraw a capability with proof (requires --issued-by)
  apply    regenerate governed/ACTIVE_CAPABILITIES.md from the signed
           release, excluding anything recalled since
  check    verify the evidence chain and that the governed file is in
           sync with the signed state
  verify   replay the evidence chain only

The workspace root defaults to the parent of this tools/ directory.
Run with the interpreter that has brevet installed (for the standard
setup: ``~/.brevet/venv/bin/python``).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent


def _open(root: str):
    """The workspace as the MCP server sees it: root/agent.yaml and
    root/.brevet/, so both paths record and release the same agent."""
    from brevet.workspace import open_workspace
    ws = open_workspace(Path(root) / ".brevet", Path(root) / "agent.yaml")
    return ws, ws.ledger(), ws.store()


def _emit(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


# ---------------------------------------------------------------- record
def cmd_record(a) -> None:
    from brevet.evidence import record_task
    ws, ledger, _store = _open(a.root)
    draft = Path(a.draft_file).read_text(encoding="utf-8")
    final = Path(a.final_file).read_text(encoding="utf-8") if a.final_file else ""
    _emit(record_task(ledger, ws.manifest(), task=a.task, family=a.family, draft=draft,
                      final=final, rationale=a.rationale, participant=a.participant or "",
                      tags=[t.strip() for t in a.tags.split(",") if t.strip()],
                      chap_task=a.chap_task))


# ------------------------------------------------------------- loop ops
def cmd_dream(a) -> None:
    from brevet.delta import dream_cycle
    ws, ledger, store = _open(a.root)
    _emit(dream_cycle(ledger, store, manifest=ws.manifest()))


def cmd_pending(a) -> None:
    from brevet.replay import Replay
    _ws, ledger, store = _open(a.root)
    _emit([{"capability_id": c.capability_id, "kind": c.kind.value,
            "title": c.title, "content": c.content, "recurrence": c.evidence.recurrence_count,
            "layer": c.authority_layer.value} for c in store.pending(Replay(ledger.read()))])


def cmd_dawn(a) -> None:
    from brevet.lifecycle import dawn_decide
    _ws, ledger, store = _open(a.root)
    cap = dawn_decide(store, ledger, a.cap, a.outcome, approver=a.approver,
                      to_layer=a.to_layer, notes=a.notes)
    _emit({"capability_id": cap.capability_id,
           "outcome": a.outcome, "layer": cap.authority_layer.value,
           "validation": cap.validation_state.value, "approver": a.approver})


def cmd_release(a) -> None:
    from brevet.releases import evidence, harness_without_agent, ship
    from brevet.replay import Replay
    ws, ledger, store = _open(a.root)
    manifest = ws.require_manifest()
    harness = harness_without_agent(ws.workdir, ws.manifest_path, manifest,
                                    Replay(ledger.read()))
    summary = evidence(ledger, store, manifest, harness, to_version=a.version,
                       approver=a.approver, delta_in=a.delta_in, delta_out=a.delta_out)
    _signed, lock, rec = ship(
        ws.workdir, ws.manifest_path, manifest, store, ledger, ws.signer(),
        to_version=a.version, channel=a.channel, approver=a.approver, eval_summary=summary,
        rationale=a.rationale, harness=harness)
    _emit({"from": rec.from_version, "to": rec.to_version, "locked": len(lock.resolved),
           "channel": rec.channel.value, "approver": a.approver})


def cmd_recall(a) -> None:
    from brevet.lifecycle import recall
    _ws, ledger, store = _open(a.root)
    n = recall(store, ledger, a.cap, reason=a.reason, reason_class=a.reason_class,
               severity="high", issued_by=a.issued_by)
    _emit({"recall_id": n.recall_id, "capability_id": n.capability_id,
           "affected_releases": [r["version"] for r in n.affected_releases]})


def _verified(root: str) -> tuple[bool, int]:
    from brevet.anchor import check
    ws, ledger, _store = _open(root)
    ok, n = ledger.verify()
    return ok and check(ledger, ws.workdir, manifest=ws.manifest())["ok"], n


def cmd_verify(a) -> None:
    ok, n = _verified(a.root)
    _emit({"chain_ok": ok, "envelopes": n})
    sys.exit(0 if ok else 1)


# ---------------------------------------------------------- apply/check
def _governed_text(root: Path) -> tuple[str, int, str]:
    """Deterministic content of the governed rules file: exactly what the
    MCP tool brevet_active would serve, after the same checks (chain,
    approvals, lock, signature, each rule's content and conditions)."""
    from brevet.serving import active_rules
    result = active_rules(root / ".brevet", root / "agent.yaml")
    head = ["# ACTIVE CAPABILITIES (governed by Brevet)",
            "",
            "Managed by `tools/brevet_cowork.py apply`. Never hand-edit:",
            "content here exists only because a named human promoted it and",
            "a signed release shipped it. Recalled items are removed.",
            ""]
    if result.get("error"):
        reason = result["error"].split("; follow no governed rules")[0]
        return "\n".join([*head, f"No governed rules: {reason}.", ""]), 0, reason
    if "lockfile_hash" not in result:
        return "\n".join([*head, "No signed release yet: no active capabilities.", ""]), 0, ""
    head += [f"Agent: {result['agent']}  Version: {result['agent_version']}",
             f"Lockfile hash: {result['lockfile_hash']}", ""]
    for key in ("warning", "manifest_warning", "harness_warning"):
        if result.get(key):
            head += [f"> Warning: {result[key].split('; tell the user')[0]}.", ""]
    body = []
    for rule in result["active"]:
        body += [f"## {rule['capability_id']}",
                 f"- kind: {rule['kind']}  |  authority: {rule['authority_layer']}",
                 f"- approved_by: {rule['approved_by']}",
                 f"- content_hash: {rule['content_hash']}",
                 "", rule["content"], ""]
    if not body:
        body = ["No active released capabilities (everything recalled or none released).", ""]
    return "\n".join(head + body), result["count"], ""


def cmd_apply(a) -> None:
    root = Path(a.root)
    text, n, error = _governed_text(root)
    target = root / "governed" / "ACTIVE_CAPABILITIES.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _emit({"written": str(target), "active_capabilities": n, **({"error": error} if error else {})})
    sys.exit(1 if error else 0)


def cmd_check(a) -> None:
    root = Path(a.root)
    ok, n = _verified(a.root)
    expected, count, error = _governed_text(root)
    target = root / "governed" / "ACTIVE_CAPABILITIES.md"
    state = ("missing" if not target.exists()
             else "in_sync" if target.read_text(encoding="utf-8") == expected else "STALE")
    _emit({"chain_ok": ok, "envelopes": n, "governed_file": state,
           "active_capabilities": count, **({"error": error} if error else {})})
    sys.exit(0 if ok and state == "in_sync" and not error else 1)


# ------------------------------------------------------------------ cli
def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", default=str(DEFAULT_ROOT),
                   help="the workspace folder that holds agent.yaml and .brevet/ "
                        "(default: the folder above tools/)")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("record", help="log Claude draft + human final")
    r.add_argument("--task", required=True)
    r.add_argument("--family", required=True)
    r.add_argument("--draft-file", required=True)
    r.add_argument("--final-file", help="omit if accepted verbatim")
    r.add_argument("--rationale", default="")
    r.add_argument("--tags", default="")
    r.add_argument("--participant", default=None,
                   help="defaults to identity_policy.owner from agent.yaml")
    r.add_argument("--chap-task", default="",
                   help="the CHAP task that carries the same verdict, if there is one")
    r.set_defaults(fn=cmd_record)

    sub.add_parser("dream", help="mine overrides").set_defaults(fn=cmd_dream)
    sub.add_parser("pending", help="dawn queue").set_defaults(fn=cmd_pending)

    d = sub.add_parser("dawn", help="one dawn decision")
    d.add_argument("--cap", required=True)
    d.add_argument("--outcome", required=True,
                   choices=["promote", "hold", "reject", "re_elicit"])
    d.add_argument("--approver", required=True,
                   help="human:<who> or mission_group:<which>; never defaulted")
    d.add_argument("--to-layer", default="advisory")
    d.add_argument("--notes", default="")
    d.set_defaults(fn=cmd_dawn)

    rl = sub.add_parser("release", help="lock + sign next version")
    rl.add_argument("--version", required=True)
    rl.add_argument("--channel", default="shadow", choices=["shadow", "trial", "production"])
    rl.add_argument("--approver", required=True)
    rl.add_argument("--delta-in", type=float, default=None,
                    help="held-in delta, measured or attested (trial and production)")
    rl.add_argument("--delta-out", type=float, default=None,
                    help="held-out delta, measured or attested (trial and production)")
    rl.add_argument("--rationale", default="")
    rl.set_defaults(fn=cmd_release)

    rc = sub.add_parser("recall", help="withdraw with proof")
    rc.add_argument("--cap", required=True)
    rc.add_argument("--reason", required=True)
    rc.add_argument("--reason-class", default="incorrect")
    rc.add_argument("--issued-by", required=True)
    rc.set_defaults(fn=cmd_recall)

    sub.add_parser("apply", help="materialise release into governed file"
                   ).set_defaults(fn=cmd_apply)
    sub.add_parser("check", help="chain + governed-file integrity"
                   ).set_defaults(fn=cmd_check)
    sub.add_parser("verify", help="replay the chain").set_defaults(fn=cmd_verify)

    a = p.parse_args()
    try:
        a.fn(a)
    except (OSError, ValueError, KeyError, RuntimeError) as e:
        print(f"error: {e.args[0] if isinstance(e, KeyError) and e.args else e}",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
