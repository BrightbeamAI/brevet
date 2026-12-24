"""Brevet as an MCP server.

Any MCP client (Claude Code, Claude Desktop, Cursor, an agent of your own)
gets Brevet as tools: capture, the dream cycle, dawn decisions, releases,
rollback, recall, acknowledgements, anchoring and verification. Evals run
from Python, and their runs are bound to releases made here. Start with:

    brevet mcp --workdir /path/to/.brevet

or register in a client config, pointing BREVET_HOME at a folder that holds
agent.yaml and .brevet/ (clients may start servers from any directory). The
folder must exist: ``brevet init`` creates it, and a server pointed at a path
with no workspace says so, since an empty workspace made there would look
like one with nothing to follow:

    {"mcpServers": {"brevet": {"command": "brevet", "args": ["mcp"],
                               "env": {"BREVET_HOME": "/path/to/workspace"}}}}

Authority invariants hold over MCP as in code: promotion, release, rollback
and recall tools require a ``human:`` or ``mission_group:`` identity and refuse
every other namespace, including agent:, model: and dream:. Signed approvals
(below) make the identity provable: an agent that can call every tool still
cannot sign.

A call with an argument the tool does not know is refused, so a misspelt
option never passes for one that was heard.

Automatic capture is opt-in: set ``BREVET_AUTO_CAPTURE=1`` in the server's
environment, or ``runtime_safety.evidence.auto_capture: true`` in the
manifest, to instruct sessions to record corrections without being asked.

Once the workspace registers approvers (``brevet approver add``), the dawn,
release, rollback and recall tools no longer act directly: each returns a
request that a person signs in a terminal with ``brevet approve``. An agent
can ask for a decision but cannot take it.
"""

from __future__ import annotations

import functools
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any

try:  # MCP SDK 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError
except ImportError:  # pragma: no cover
    try:  # MCP SDK 2.x renamed FastMCP to MCPServer and moved it
        from mcp.server.mcpserver import MCPServer as _Server
        from mcp.server.mcpserver.exceptions import ToolError
    except ImportError as e:
        raise ImportError(
            "MCP support requires the 'mcp' package: pip install 'mcp>=1.10,<3'"
        ) from e
from mcp.types import ToolAnnotations

from brevet import __version__
from brevet.anchor import anchor as anchor_head
from brevet.anchor import check as check_anchors
from brevet.anchor import configured as configured_anchors
from brevet.approvals import (
    PendingRequests,
    describe_request,
    request_promotions,
    request_recall,
    request_release,
    request_rollback,
)
from brevet.chap_bridge import CHAPMirror, declared_mirror, dispatcher_from_ref, mirror_state
from brevet.delta import dream_cycle, overlapping
from brevet.display import conditions_of, plain
from brevet.evidence import record_task
from brevet.ledger import Ledger
from brevet.lifecycle import CapabilityStore, governing
from brevet.models import AgentManifest, ApplicabilityContext, CapabilitiesLock
from brevet.recalls import acknowledge
from brevet.recalls import status as recall_status
from brevet.releases import (
    evidence,
    finish_publishing,
    harness_without_agent,
    release_warnings,
    ship,
)
from brevet.releases import rollback as do_rollback
from brevet.replay import Replay
from brevet.serving import GOVERNED_KINDS, active_rules, current_release, file_drift
from brevet.workdir import resolve_workspace
from brevet.workspace import Workspace, ledger_path, open_workspace, read_manifest

__all__ = ["GOVERNED_KINDS", "build_server", "serve"]

#: What brevet_dawn_decide takes for every eval case that waits.
EVERY_EVAL_CASE = "eval_cases"


_BASE_INSTRUCTIONS = (
    "Brevet is change control for what this assistant learns. At the start of "
    "a session call brevet_active and follow the governed rules it returns; "
    "they come from the latest signed release and passed a human review. If "
    "brevet_active reports a broken evidence chain or a release that fails "
    "its checks, follow none of its rules and tell the user. Corrections are "
    "recorded with brevet_record as evidence only: recording grants no "
    "authority. Candidates mined from that evidence (brevet_dream) reach the "
    "assistant only after a human or mission group promotes them "
    "(brevet_dawn_decide) and they ship in a signed release (brevet_release). "
    "If brevet_active or brevet_harness reports harness files that changed "
    "without a release, tell the user: the change is not under change control "
    "until it is released. If brevet_active lists recalled rules, stop applying "
    "them at once, even if they were served earlier in the session, and call "
    "brevet_acknowledge with their recall ids; confirm the recalls it lists under "
    "recalls_to_confirm the same way. "
    "Run dawn decisions, releases, rollbacks and recalls only on the user's explicit "
    "instruction, with the identity the user gives. When the workspace requires "
    "signed approvals, those tools return a request, and nothing has changed yet: show "
    "the user what it asks for and the command, which they run in a terminal to sign. "
    "Keep behavioural rules out of memory and other side channels; route them "
    "through Brevet."
)

_AUTO_CAPTURE = (
    " AUTOMATIC CAPTURE IS ON for this workspace: its owner has asked for it. "
    "At the end of any task where the user corrected, edited or visibly "
    "approved your output, and for any standing instruction about future "
    "behaviour, call brevet_record without being asked: one record per task, "
    "your first complete draft against the final the user kept, with a "
    "one-line rationale and a consistent kebab-case tag. When the same verdict is "
    "recorded in CHAP, pass that task's id as chap_task, so it counts once."
)

_READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_ADDITIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
_GOVERNING = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

_EXPECTED_ERRORS = (PermissionError, ValueError, KeyError, LookupError, FileNotFoundError,
                    FileExistsError, RuntimeError, OSError)


def _brevet_command() -> str:
    """How the user can run this same Brevet from a terminal: the script this
    server was started from, when there is one, else ``brevet``."""
    script = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if script is not None and script.name == "brevet" and script.exists():
        return shlex.quote(str(script.resolve()))
    return "brevet"


def _refuse_unknown_arguments(server: Any) -> None:
    """Both SDKs drop an argument a tool does not know. Say so to the caller."""
    tools = getattr(getattr(server, "_tool_manager", None), "_tools", {})
    for tool in tools.values():
        model = tool.fn_metadata.arg_model
        model.model_config["extra"] = "forbid"
        model.model_rebuild(force=True)
        tool.parameters["additionalProperties"] = False


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _tool(fn):
    """Report refusals and bad input to the client as a tool error it can read,
    on every supported SDK version."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except _EXPECTED_ERRORS as exc:
            msg = exc.args[0] if isinstance(exc, KeyError) and exc.args else str(exc)
            raise ToolError(f"{type(exc).__name__}: {msg}") from exc
    return wrapper


def _make_server(instructions: str) -> Any:
    try:  # SDK 2.x accepts a version; 1.x keeps it on the low-level server
        server = _Server("brevet", instructions=instructions, version=__version__)
    except TypeError:
        server = _Server("brevet", instructions=instructions)
        low = getattr(server, "_mcp_server", None)
        if low is not None:
            try:
                low.version = __version__
            except AttributeError:  # pragma: no cover
                pass
    return server


def build_server(workdir: str | None = None, manifest_path: str | None = None) -> Any:
    wd, mpath = resolve_workspace(workdir, manifest_path)
    mirrors: dict[str, CHAPMirror | None] = {}   # one per reference, reused by every call

    def _workspace() -> Workspace:
        return open_workspace(wd, manifest_path or os.environ.get("BREVET_MANIFEST"))

    def _ledger(manifest: AgentManifest | None) -> Ledger:
        ref = declared_mirror(manifest)
        if ref and ref not in mirrors:
            mirrors[ref] = dispatcher_from_ref(ref, wd)
        return Ledger(ledger_path(wd, manifest), manifest=manifest,
                      dispatcher=mirrors[ref] if ref else None)

    def _open() -> tuple[Workspace, AgentManifest | None, Ledger, CapabilityStore]:
        ws = _workspace()
        manifest = ws.manifest()
        ledger = _ledger(manifest)
        if finish_publishing(wd, ledger):
            manifest = ws.manifest()
        return ws, manifest, ledger, ws.store()

    def _lock(ws: Workspace, manifest: AgentManifest | None, replay: Replay
              ) -> CapabilitiesLock | None:
        return current_release(ws.workdir, ws.manifest_path, manifest, replay)[1]

    try:
        m0 = read_manifest(mpath) if mpath.exists() else None
    except ValueError:   # each tool reports it when it is called
        m0 = None
    evidence_cfg = ((m0.runtime_safety or {}).get("evidence") if m0 else None) or {}
    auto = _truthy(os.environ.get("BREVET_AUTO_CAPTURE", "")) or _truthy(
        evidence_cfg.get("auto_capture", False))
    mcp = _make_server(_BASE_INSTRUCTIONS + (_AUTO_CAPTURE if auto else ""))

    def _awaiting(ws: Workspace, requests: list[dict[str, Any]]) -> str:
        ids = [r["request_id"] for r in requests]
        named = "" if ws.manifest_path == resolve_workspace(str(wd))[1] \
            else f" --manifest-path {shlex.quote(str(ws.manifest_path))}"
        out: dict[str, Any] = {
            "status": "awaiting_signature",
            "request_id" if len(ids) == 1 else "request_ids": ids[0] if len(ids) == 1 else ids,
            "summary": requests[0]["summary"] if len(ids) == 1
            else [r["summary"] for r in requests],
            "next": "Nothing has changed yet. Show the user what is asked for and have them sign "
                    "it in a terminal, where the whole decision is shown again; it is applied "
                    "once its signatures suffice.",
            "command": f"{_brevet_command()} approve {' '.join(ids)} "
                       f"--workdir {shlex.quote(str(wd))}{named}"}
        if len(ids) == 1:
            out["asks_for"] = describe_request(wd, requests[0], manifest_path=ws.manifest_path)
        return json.dumps(out)

    @mcp.tool(annotations=_ADDITIVE)
    @_tool
    def brevet_record(task: str, family: str, draft: str, final: str = "",
                      rationale: str = "", tags: str = "",
                      participant: str = "", chap_task: str = "") -> str:
        """Record one completed task as evidence: the agent's draft and the
        expert's final (the version actually used). An empty final, or one
        identical to the draft, means the draft was accepted as it was.
        family is the task family, the kind of work (for example
        weekly_summary); tags are comma-separated, and the first one names
        the problem, so recurring corrections should reuse it. The
        participant is the human who made the correction and defaults to the
        workspace owner named in the manifest. chap_task is the id of the CHAP
        task that carries the same verdict, when it is recorded there too, so
        the two count as one judgement. Recording creates evidence only; it
        grants no authority."""
        _ws, m, ledger, _store = _open()
        return json.dumps(record_task(
            ledger, m, task=task, family=family, draft=draft, final=final, rationale=rationale,
            tags=[t.strip() for t in tags.split(",") if t.strip()], participant=participant,
            chap_task=chap_task))

    @mcp.tool(annotations=_ADDITIVE)
    @_tool
    def brevet_chap_ingest(source: str, workspace: str = "",
                           strict: bool = False) -> str:
        """Import CHAP review verdicts as evidence: overrides (diff,
        rationale and intent_preserved carried through verbatim), rejections
        (substituting judgments) and approvals (accepted as they were), each
        where a person took it. CHAP is the capture surface; Brevet remains the
        learning gate. Importing creates evidence only and grants no authority.
        ``source`` is an audit JSONL file or folder, a coordinator SQLite
        ``.db`` file, or a served coordinator URL (which needs ``workspace``).
        ``strict`` imports nothing unless the log's hash chain verifies. A
        per-source cursor makes re-runs safe, so it can run daily."""
        from brevet.chap_evidence import ingest

        _workspace()
        return json.dumps(ingest(source, workdir=wd, workspace=workspace or None,
                                 strict=strict))

    @mcp.tool(annotations=_READ_ONLY)
    @_tool
    def brevet_status() -> str:
        """Agent status: version, channel, active capabilities by authority
        layer, recalled capabilities, the dawn queue, promoted rules that
        another one already covers, signed approvals, the harness, anchors, the
        CHAP mirror, open recalls and evidence-chain integrity."""
        ws, m, ledger, store = _open()
        ok, n = ledger.verify()
        replay = Replay(ledger.read())
        by_layer: dict[str, int] = {}
        for c in store.all().values():
            if c.revocation_status.value == "active":
                by_layer[c.authority_layer.value] = by_layer.get(c.authority_layer.value, 0) + 1
        waiting = store.pending(replay)
        cases = sum(c.kind.value == "eval_case" for c in waiting)
        lock = _lock(ws, m, replay)
        out: dict[str, Any] = {
            "agent": m.agent if m else None,
            "version": m.version if m else None,
            "channel": m.release.get("channel") if m else None,
            "workspace": str(wd), "manifest": str(ws.manifest_path) if m else None,
            "capabilities_by_layer": by_layer,
            "recalled": len(replay.recalls),
            "pending_dawn": len(waiting),
            "pending_rules": len(waiting) - cases, "pending_eval_cases": cases,
            "signed_approvals": {
                "required": replay.register.enabled,
                "approvers": len(replay.register.active()),
                "awaiting_signatures": len(PendingRequests(wd).pending()),
            },
            "harness": {
                "locked_components": len(lock.harness) if lock else 0,
                "sources": lock.harness_sources if lock else [],
                "file_drift": len(file_drift(lock, m, wd, ws.manifest_path))},
            "recalls_open": sum(not r["complete"] for r in recall_status(ledger, replay)),
            "anchors": configured_anchors(wd, m),
            "envelopes": n, "chain_ok": ok,
        }
        covered = overlapping(ledger, store)
        if covered:
            out["covered_rules"] = covered
            out["covered_rules_note"] = ("each of these rules says what the one beside it covers "
                                         "as well; rejecting the covered one at dawn leaves the "
                                         "lesson in a single rule")
        mirror = mirror_state(wd, m)
        if mirror["mirror"]:
            out["chap_mirror"] = mirror
        return json.dumps(out)

    @mcp.tool(annotations=_READ_ONLY)
    @_tool
    def brevet_harness() -> str:
        """Show the harness the latest release locked (files, agent components
        and library versions, as digests) and which declared harness files
        changed since, such as an edited prompt or a new skill. A change that
        is not released is not under change control: tell the user. The running
        agent's own components are checked by the program that wraps it."""
        ws, m, ledger, _store = _open()
        lock = _lock(ws, m, Replay(ledger.read()))
        if lock is None:
            return json.dumps({"release": None, "components": [],
                               "note": "no release yet"})
        return json.dumps({
            "release": lock.agent_version,
            "sources": lock.harness_sources,
            "components": [{"component_id": c.component_id, "kind": c.kind,
                            "detail": c.detail} for c in lock.harness],
            "harness_files_declared": bool(m and (m.bindings or {}).get("harness_files")),
            "warnings": release_warnings(m, ws.manifest_path, wd) if m else [],
            "file_drift": file_drift(lock, m, wd, ws.manifest_path),
        })

    @mcp.tool(annotations=_READ_ONLY)
    @_tool
    def brevet_active(task_family: str = "", domain: str = "", role: str = "",
                      environment: str = "", risk_class: str = "", task: str = "") -> str:
        """Return the governed rules of the latest signed release, checked
        before they are served: the evidence chain must replay intact and
        match its anchors, the lock must match the digest the chain recorded
        for that release, the release signature must verify, and each rule's
        content and conditions must match what was released. Call at session
        start and follow every rule returned, within its conditions. To
        receive only the rules for one task, pass its family, domain, role,
        environment or risk class, and its text as task (a rule's trigger
        and exclusions are looked for in it); a rule restricted to a role,
        environment or risk class is then served only when that is given.
        Recalled rules are listed under "recalled": stop applying them, then
        call brevet_acknowledge; recalls of earlier releases not yet confirmed
        are listed under "recalls_to_confirm", confirmed the same way. Eval
        cases are never served. On any failed check nothing is served."""
        ws = _workspace()
        context = ApplicabilityContext.of_task(
            task or None, task_family or None,
            {"domain": domain, "role": role, "environment": environment,
             "risk_class": risk_class})
        return json.dumps(active_rules(wd, ws.manifest_path, context=context))

    @mcp.tool(annotations=_ADDITIVE)
    @_tool
    def brevet_acknowledge(recall_ids: list[str]) -> str:
        """Confirm that this session has stopped applying recalled rules. Call
        after brevet_active lists them under "recalled", with their recall
        ids. Each confirmation is recorded on the evidence chain as the MCP
        serving point's acknowledgement of that recall."""
        ws, m, ledger, _store = _open()
        replay = Replay(ledger.read())
        lock = _lock(ws, m, replay)
        agent = (lock.agent if lock else None) or (m.agent if m else "agent")
        known = {e["body"].get("recall_id"): e["body"] for e in replay.recalls}
        served = {(replay.recall_of(e.capability_id, e.content_hash) or {}).get("recall_id")
                  for e in lock.resolved} if lock else set()
        done, unknown = [], []
        for rid in recall_ids:
            recall = known.get(rid)
            if recall is None:
                unknown.append(rid)
                continue
            how = ("the session was told to stop applying it, and brevet_active no longer "
                   "serves it" if rid in served else "it is not in the release served here")
            acknowledge(ledger, recall, agent=agent, release=lock.agent_version if lock else None,
                        serving_point="mcp", how=how)
            done.append(rid)
        out: dict[str, Any] = {"acknowledged": done}
        if unknown:
            out["unknown"] = unknown
        return json.dumps(out)

    @mcp.tool(annotations=_ADDITIVE)
    @_tool
    def brevet_anchor() -> str:
        """Write the evidence chain's current head to the anchors configured
        for this workspace (outside it), so a chain later cut short, rewritten
        or replaced is detected. Anchoring also happens after every governing
        step; call this to anchor recent evidence as well."""
        _ws, m, ledger, _store = _open()
        return json.dumps(anchor_head(ledger, wd, manifest=m))

    @mcp.tool(annotations=_ADDITIVE)
    @_tool
    def brevet_dream() -> str:
        """Run the dream cycle: group recurring overrides into Evidence-layer
        candidate capabilities and compile eval cases from them, as the
        manifest's runtime_safety.dream block allows. Only what is new is
        added. A "note" says why the cycle could not learn, if it could not.
        Candidates have no authority until a human or mission group promotes
        them."""
        _ws, m, ledger, store = _open()
        return json.dumps(dream_cycle(ledger, store, manifest=m))

    @mcp.tool(annotations=_READ_ONLY)
    @_tool
    def brevet_dawn_pending(eval_cases: int = 5, set_aside: bool = False) -> str:
        """List the candidates awaiting a dawn decision, rules first: what each
        one says, where it applies, what it rests on, and the promoted rules it
        would replace. Show the user a rule's content before asking for a
        decision. Eval cases follow, since their labels can be wrong: the first
        few are shown (eval_cases sets how many) and all are counted; one
        decision can cover them all. set_aside adds the candidates held or sent
        back earlier."""
        _ws, _m, ledger, store = _open()
        waiting = store.pending(Replay(ledger.read()), set_aside=set_aside)
        rules = [c for c in waiting if c.kind.value != "eval_case"]
        cases = [c for c in waiting if c.kind.value == "eval_case"]

        def shown(c: Any) -> dict[str, Any]:
            out = {"capability_id": c.capability_id, "kind": c.kind.value,
                   "recurrence": c.evidence.recurrence_count, "title": plain(c.title),
                   "content": plain(c.content), "applies_where": conditions_of(c) or "everywhere"}
            if c.validation_state.value != "captured":
                out["state"] = c.validation_state.value
            if c.evidence.uncertainty:
                out["note"] = c.evidence.uncertainty
            if c.supersedes:
                out["replaces"] = c.supersedes
            return out

        return json.dumps({"rules": [shown(c) for c in rules],
                           "eval_cases": [shown(c) for c in cases[:max(eval_cases, 0)]],
                           "eval_cases_waiting": len(cases)})

    @mcp.tool(annotations=_GOVERNING)
    @_tool
    def brevet_dawn_decide(capability_id: str, outcome: str, approver: str,
                           to_layer: str = "advisory", notes: str = "") -> str:
        """Apply one dawn-gate decision: promote, hold, reject or re_elicit.
        capability_id is one id, several separated by commas, or "eval_cases"
        for every eval case that waits; all of them get the same outcome, or
        none does when one cannot be decided.
        The approver must be human:<who> or mission_group:<name>; promotion
        to the controlled layer needs a mission group. Run only on the user's
        explicit instruction, with the identity the user gives. When the workspace
        requires signed approvals, this returns a request for the user to sign."""
        ws, _m, ledger, store = _open()
        ids = _chosen(capability_id, ledger, store)
        replay = Replay(ledger.read())
        if replay.register.enabled:
            return _awaiting(ws, request_promotions(
                wd, store, dict.fromkeys(ids, outcome), approver=approver, to_layer=to_layer,
                notes=notes, manifest_path=ws.manifest_path))
        with governing(store, ledger) as workspace:
            decided = workspace.decide_each(dict.fromkeys(ids, outcome), approver=approver,
                                            to_layer=to_layer, notes=notes)
        shown = [{"capability_id": cap.capability_id,
                  "validation_state": cap.validation_state.value,
                  "authority_layer": cap.authority_layer.value} for cap in decided]
        return json.dumps(shown[0] if len(shown) == 1 else {"decided": len(shown), "each": shown})

    @mcp.tool(annotations=_GOVERNING)
    @_tool
    def brevet_release(to_version: str, approver: str, channel: str = "shadow",
                       eval_before: str = "", eval_after: str = "",
                       delta_held_in: float | None = None, delta_held_out: float | None = None,
                       rationale: str = "") -> str:
        """Resolve promoted capabilities into capabilities.lock, sign the
        manifest (Ed25519, covering the lock's digest) and record the release.
        Trial and production releases need the conservative gate to pass.
        Give eval_before and eval_after (eval run references) to bind the
        release to measured runs, whose deltas are then used; otherwise give
        both delta_held_in and delta_held_out, which are recorded as attested
        by the approver, and which production releases accept only where the
        manifest allows it. Run only on the user's explicit instruction, with
        the identity the user gives. When the workspace requires signed
        approvals, this returns a request for the user to sign."""
        ws, _m, ledger, store = _open()
        manifest = ws.require_manifest()
        if bool(eval_before) != bool(eval_after):
            raise ValueError("give both eval_before and eval_after, or neither")
        replay = Replay(ledger.read())
        harness = harness_without_agent(wd, ws.manifest_path, manifest, replay)
        summary = evidence(ledger, store, manifest, harness, to_version=to_version,
                           approver=approver,
                           evals=(eval_before, eval_after) if eval_before else None,
                           delta_in=delta_held_in, delta_out=delta_held_out)
        if replay.register.enabled:
            return _awaiting(ws, [request_release(
                wd, manifest, store, to_version=to_version, channel=channel,
                approver=approver, eval_summary=summary, rationale=rationale,
                manifest_path=ws.manifest_path, harness=harness)])
        manifest, lock, record = ship(
            wd, ws.manifest_path, manifest, store, ledger, ws.signer(),
            to_version=to_version, channel=channel, approver=approver,
            eval_summary=summary, rationale=rationale, harness=harness)
        out = {"release_id": record.release_id,
               "from": record.from_version, "to": record.to_version,
               "channel": record.channel.value, "locked": len(lock.resolved),
               "rules": sum(e.kind != "eval_case" for e in lock.resolved),
               "harness_components": len(lock.harness),
               "evidence": "none given" if summary["source"] != "measured"
               and summary["delta_held_in"] is None and summary["delta_held_out"] is None
               else summary["source"]}
        found = release_warnings(manifest, ws.manifest_path, wd)
        if found:
            out["warnings"] = found
        return json.dumps(out)

    @mcp.tool(annotations=_GOVERNING)
    @_tool
    def brevet_rollback(to_version: str, approver: str, as_version: str = "",
                        channel: str = "", rationale: str = "",
                        remove_added: bool = False) -> str:
        """Return the agent to an earlier release as a new signed release: its
        manifest and harness files come back, and its capabilities as that
        release shipped them, minus any recalled or decided against since. Run
        only on the user's explicit instruction, with the identity the user
        gives. When the workspace requires signed approvals, this returns a
        request for the user to sign. Harness files added since that release
        block the rollback unless remove_added sets them aside in the
        workspace; an edit that is in no release is set aside as well."""
        ws, _m, ledger, store = _open()
        manifest = ws.require_manifest()
        if Replay(ledger.read()).register.enabled:
            return _awaiting(ws, [request_rollback(
                wd, manifest, store, target=to_version, approver=approver,
                as_version=as_version or None, channel=channel or None,
                rationale=rationale, remove_added=remove_added,
                manifest_path=ws.manifest_path)])
        manifest, lock, record, plan = do_rollback(
            wd, ledger, store, ws.signer(), ws.manifest_path,
            manifest, target=to_version, approver=approver, as_version=as_version or None,
            channel=channel or None, rationale=rationale, remove_added=remove_added)
        out = {"release_id": record.release_id, "from": record.from_version,
               "to": record.to_version, "restores": to_version,
               "locked": len(lock.resolved),
               "restored_files": plan["restored_files"],
               "left_out": plan["dropped"]}
        if plan["kept"]:
            out["edits_set_aside"] = plan["kept"]
        return json.dumps(out)

    @mcp.tool(annotations=_GOVERNING)
    @_tool
    def brevet_recall(capability_id: str, reason: str, issued_by: str,
                      reason_class: str = "incorrect", severity: str = "high",
                      action: str = "rollback") -> str:
        """Recall a capability: withdraw it, flag every release whose lockfile
        contains it, and append the recall notice to the evidence chain.
        reason_class is one of incorrect, unsafe, consent_withdrawn,
        superseded, stale, compliance, duplicate or other (duplicate withdraws
        one byte-identical copy and leaves the content to the copy that
        stays; every other reason withdraws the content wherever it appears);
        severity is low, medium, high
        or critical; action is quarantine, rollback or re_review. Run only on
        the user's explicit instruction, with the identity the user gives. When the
        workspace requires signed approvals, this returns a request for the user to
        sign."""
        ws, _m, ledger, store = _open()
        if Replay(ledger.read()).register.enabled:
            return _awaiting(ws, [request_recall(
                wd, store, capability_id, reason=reason, issued_by=issued_by,
                reason_class=reason_class, severity=severity, action=action,
                manifest_path=ws.manifest_path)])
        with governing(store, ledger) as workspace:
            notice = workspace.recall(capability_id, reason=reason, reason_class=reason_class,
                                      severity=severity, issued_by=issued_by, action=action)
        return json.dumps({"recall_id": notice.recall_id,
                           "affected_releases": notice.affected_releases})

    @mcp.tool(annotations=_READ_ONLY)
    @_tool
    def brevet_verify() -> str:
        """Replay the hash-linked evidence chain, check it against the heads
        anchored outside the workspace (a chain cut short, rewritten or
        replaced fails), and check every approval signature on it. The anchors
        report says whether any is configured: without one, only changes
        inside the chain are seen."""
        ws, m, ledger, _store = _open()
        ok, n = ledger.verify()
        replay = Replay(ledger.read())
        approvals = replay.report()
        anchored = check_anchors(ledger, wd, manifest=m)
        out = {"chain_ok": ok and anchored["ok"], "envelopes": n,
               "anchors": anchored, "approvals": {
                   "signing_required": approvals["signing_required"],
                   "signed": approvals["signed"],
                   "unsigned_before_signing": approvals["unsigned_before_signing"],
                   "invalid": approvals["invalid"]}}
        if approvals["signing_required"] and out["chain_ok"]:
            from brevet.approvals import identity_policy, identity_report
            try:
                policy = identity_policy(wd, ws.manifest_path if m else None)
            except PermissionError as e:
                out["approvals"]["identities"] = f"not checked: {e}"
            else:
                if policy:
                    out["approvals"]["identities"] = identity_report(replay.register, policy)
        return json.dumps(out)

    _refuse_unknown_arguments(mcp)
    return mcp


def _chosen(capability_id: str, ledger: Ledger, store: CapabilityStore) -> list[str]:
    """The capabilities a decision names."""
    ids = [part.strip() for part in capability_id.split(",") if part.strip()]
    if EVERY_EVAL_CASE in ids:
        cases = [c.capability_id for c in store.pending(Replay(ledger.read()))
                 if c.kind.value == "eval_case"]
        ids = [i for i in ids if i != EVERY_EVAL_CASE] + cases
        if not ids:
            raise ValueError("no eval case waits for a decision")
    if not ids:
        raise ValueError("name the capability to decide on")
    return list(dict.fromkeys(ids))


def serve(workdir: str | None = None, manifest_path: str | None = None) -> None:
    build_server(workdir, manifest_path).run()
