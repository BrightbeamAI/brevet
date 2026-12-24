"""Brevet: change control for what AI agents learn.

Start with 'brevet demo' (the whole loop, offline) or 'brevet playground'
(the loop step by step in a browser). 'brevet <command> --help' explains
each command below.
"""

from __future__ import annotations

import getpass
import json
import shlex
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml

from brevet import __version__
from brevet.anchor import anchor as anchor_head
from brevet.anchor import check as check_anchors
from brevet.anchor import configured as configured_anchors
from brevet.approvals import (
    ApproverKey,
    PendingRequests,
    apply_if_ready,
    awaits,
    close_request,
    create_key,
    describe_request,
    has_key,
    identity_policy,
    identity_problems,
    identity_report,
    is_recorded,
    key_dir,
    load_key,
    local_identities,
    register_from_chain,
    request_promotions,
    request_recall,
    request_register_add,
    request_register_revoke,
    request_release,
    request_rollback,
    request_threshold,
    sign_request,
    use_ssh_key,
)
from brevet.chap_bridge import mirror_for, mirror_state
from brevet.consent import normalise, withdraw
from brevet.delta import dream_cycle, overlapping
from brevet.display import describe_capability, one_line
from brevet.harness import compare, inventory
from brevet.identity import require_identity
from brevet.ledger import Ledger
from brevet.lifecycle import CapabilityStore, governing
from brevet.models import AgentManifest, CapabilitiesLock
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
from brevet.serving import current_release, file_drift
from brevet.workdir import ensure_workdir
from brevet.workspace import NoWorkspace, Workspace, open_workspace

app = typer.Typer(add_completion=False, help=__doc__, pretty_exceptions_enable=False)
approver_app = typer.Typer(no_args_is_help=True, help=(
    "Register the people whose signatures this workspace requires. Once the first "
    "approver is registered, every dawn decision, release, rollback and recall must "
    "be signed."))
app.add_typer(approver_app, name="approver")
consent_app = typer.Typer(no_args_is_help=True, help=(
    "Consent: stop learning from a participant who withdraws it."))
app.add_typer(consent_app, name="consent")

WORKDIR = Annotated[str, typer.Option(help="the workspace folder")]
MANIFEST = Annotated[str | None, typer.Option(
    help="the manifest (default: agent.yaml beside the workspace folder, or inside it)")]

EVERY_EVAL_CASE = "eval_cases"


def _plural(n: int, word: str, plural: str | None = None) -> str:
    return f"{n} {word if n == 1 else (plural or word + 's')}"


def _open(workdir: str, manifest_path: str | None = None) -> tuple[Workspace, Ledger, CapabilityStore]:
    """The workspace a command works on, with its evidence chain and store."""
    if manifest_path and not Path(manifest_path).expanduser().exists():
        raise FileNotFoundError(f"no manifest at {manifest_path}")
    ws = open_workspace(workdir, manifest_path)
    ledger = ws.ledger()
    finish_publishing(ws.workdir, ledger)
    return ws, ledger, ws.store()


def _options(ws: Workspace) -> str:
    """The options that name this workspace from any folder."""
    named = open_workspace(ws.workdir).manifest_path != ws.manifest_path
    return f"--workdir {shlex.quote(str(ws.workdir))}" \
        + (f" --manifest-path {shlex.quote(str(ws.manifest_path))}" if named else "")


# ------------------------------------------------------------- signing

def _signer_identity(prefer: str | None = None, identity: str | None = None) -> str:
    """The local approver key to sign with."""
    local = local_identities()
    if identity:
        if identity not in local:
            raise FileNotFoundError(f"no approver key for {identity} in {key_dir()}")
        return identity
    if prefer and prefer in local:
        return prefer
    if not local:
        raise FileNotFoundError(f"no approver key in {key_dir()}; create one with "
                                f"'brevet approver add'")
    if len(local) > 1:
        raise ValueError(f"several approver keys on this machine ({', '.join(local)}); "
                         f"choose one with --identity")
    return local[0]


def _unlock(identity: str) -> ApproverKey:
    return load_key(identity, getpass.getpass(f"Passphrase for {identity}: "))


def _describe(result: dict) -> str:
    if "validation_state" in result:
        return (f"{result['capability_id']} is now {result['validation_state']} "
                f"(authority layer: {result['authority_layer']})")
    if "to" in result:
        restored = f", restoring release {result['restores']}" if result.get("restores") else ""
        return (f"released {result['from']} -> {result['to']} on the {result['channel']} "
                f"channel{restored}, locking "
                f"{_plural(result['locked'], 'capability', 'capabilities')}")
    if "recall_id" in result:
        flagged = ", ".join(result.get("affected_releases") or [])
        return "recalled" + (f"; releases flagged: {flagged}" if flagged else "")
    if "change" in result:
        return f"register change applied ({result['change']} {result.get('identity')})"
    if "to_version" in result:
        return f"released {result['from_version']} -> {result['to_version']}"
    if "outcome" in result:
        return f"{result['outcome']} {result['capability_id']}"
    return "it is on the evidence chain"


def _sign_and_apply(ws: Workspace, request_ids: list[str], *, identity: str | None = None,
                    prefer: str | None = None) -> bool:
    """Show each request, sign it and apply it. False when one could not be."""
    pending, shown, well = PendingRequests(ws.workdir), [], True
    for rid in request_ids:
        if is_recorded(ws.workdir, pending.get(rid), ws.manifest_path):
            done = apply_if_ready(ws.workdir, rid, manifest_path=ws.manifest_path)
            typer.echo(f"{rid} was signed and recorded earlier: {_describe(done['result'])}.\n")
            continue
        try:
            text = describe_request(ws.workdir, pending.get(rid), manifest_path=ws.manifest_path)
        except (OSError, ValueError, KeyError) as e:
            typer.echo(f"{rid} cannot be shown, so it is not signed: {_text(e)}\n")
            well = False
            continue
        typer.echo(f"{text}\n")
        shown.append(rid)
    if not shown:
        return well
    key = _unlock(_signer_identity(prefer, identity))
    for rid in shown:
        try:
            sign_request(ws.workdir, rid, key)
            out = apply_if_ready(ws.workdir, rid, manifest_path=ws.manifest_path)
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            status = pending.get(rid).get("status")
            then = {"pending": "It still waits; approve it again once that is solved.",
                    "applied": "The decision itself is recorded."}.get(
                        str(status), "The request is closed; ask for the decision again.")
            typer.echo(f"Could not apply {rid}: {_text(e)}. {then}")
            well = False
            continue
        if out["status"] == "applied":
            typer.echo(f"Signed {rid} as {key.identity}: {_describe(out['result'])}.")
        else:
            typer.echo(f"Signed {rid} as {key.identity}. Not applied yet: "
                       f"{'; '.join(out.get('needs', []))}.")
    return well


def _request_then_offer(ws: Workspace, requests: list[dict], *, prefer: str | None = None) -> None:
    """Report new approval requests, and sign them at once if this terminal
    has a usable approver key."""
    ids = [r["request_id"] for r in requests]
    typer.echo(f"This workspace requires signed approvals. Requested: "
               f"{_plural(len(ids), 'decision')}.")
    for r in requests:
        typer.echo(f"  {r['request_id']}  {r['summary']}")
    if sys.stdin.isatty() and local_identities() and typer.confirm(
            "Review and sign now?" if len(ids) > 1 else "Review and sign it now?", default=True):
        if not _sign_and_apply(ws, ids, prefer=prefer):
            raise typer.Exit(1)
        return
    typer.echo(f"Nothing has changed yet. To review and sign: brevet approve {' '.join(ids)} "
               f"{_options(ws)}")


# ------------------------------------------------------------- the workspace

@app.command()
def version() -> None:
    """Show the installed Brevet version."""
    typer.echo(f"brevet {__version__}")


@app.command()
def init(agent: str = "my_agent", directory: str = ".",
         owner: str = typer.Option(None, help="the person whose corrections count: human:<email>"),
         force: bool = typer.Option(False, help="overwrite an existing agent.yaml")) -> None:
    """Create a starter manifest (agent.yaml) and the .brevet workspace beside it."""
    out = Path(directory) / "agent.yaml"
    if out.exists() and not force:
        raise FileExistsError(f"{out} already exists; pass --force to replace it")
    named = f"human:{owner.strip()}" if owner and ":" not in owner else owner
    who = require_identity(named, role="workspace owner") if named else "human:owner@example.com"
    manifest = AgentManifest(
        agent=agent,
        description="Scaffolded by brevet init.",
        identity_policy={"agent_id": agent, "owner": who,
                         "mission_group": None, "may": [], "may_not": []},
        prompt_architecture={"system_prompt": "You are a careful assistant.",
                             "refusal_triggers": []},
        cognitive_core={"model_policy": {"local_default": "ollama:gemma4:12b",
                                         "allowed_remote": ["claude"]}},
        bindings={"tools": {"read": [], "suggest": [], "act": [], "controlled_act": []},
                  "memory": {"procedural": True, "semantic": True, "episodic": True,
                             "tacit": None},
                  "capabilities_lock": "capabilities.lock"},
        runtime_safety={"loop": {"policy": "react", "max_iterations": 8},
                        "evidence": {"ledger": "file:./ledger.jsonl",
                                     "profiles": ["core/1.0", "review/1.0", "brevet/1.0"],
                                     "capture_overrides": True},
                        "evals": {"regression_suite": None, "gate": "conservative", "repeats": 3},
                        "dream": {"enabled": True, "consent_scope": "consented_sources_only"}},
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(yaml.safe_dump(manifest.model_dump(exclude_none=False), sort_keys=False),
                   encoding="utf-8")
    ensure_workdir(Path(directory) / ".brevet")
    typer.echo(f"wrote {out} and {Path(directory) / '.brevet'}/")
    if not named:
        typer.echo("The dream cycle learns from consented people only, and nobody is named yet: "
                   "set identity_policy.owner in agent.yaml to your human:<email>.")


@app.command()
def chap_ingest(
    source: str = typer.Argument(..., help="a CHAP audit file or folder, a coordinator .db file, or a URL"),
    workdir: WORKDIR = ".brevet",
    workspace: str = typer.Option(None, help="the CHAP workspace id; needed for a URL, and for a .db file that holds several"),
    strict: bool = typer.Option(False, help="import nothing unless the CHAP hash chain verifies"),
) -> None:
    """Import CHAP review verdicts as overrides.

    CHAP is the capture surface; Brevet remains the learning gate. Imported
    overrides, approvals and rejections feed the dream cycle exactly like
    overrides recorded with record_final, and a verdict already recorded
    in-session is not counted twice."""
    from brevet.chap_evidence import ingest

    ws, _ledger, _store = _open(workdir)
    s = ingest(source, workdir=ws.workdir, workspace=workspace, strict=strict)
    typer.echo(
        f"Imported from CHAP: {_plural(s['overrides'], 'override')}, "
        f"{_plural(s['approvals'], 'approval')}, {_plural(s['rejections'], 'rejection')} from "
        f"{_plural(len(s['workspaces']), 'workspace')}; "
        f"{s['duplicates_skipped']} already recorded and skipped.")
    typer.echo(f"  Hash chain: {s['chain']} ({s['chain_note']}).")
    for key, text in (
            ("not_by_a_person", "taken by an agent or a service, and left out"),
            ("possible_duplicates", "look like a correction this workspace recorded itself"),
            ("uncertain", "whose kind of task the log does not settle")):
        if s[key]:
            typer.echo(f"  {_plural(s[key], 'decision')} {text}.")
    if s["chain"] == "failed":
        raise typer.Exit(1)


# ------------------------------------------------------------- dream and dawn

@app.command()
def dream(
    workdir: WORKDIR = ".brevet",
    manifest_path: MANIFEST = None,
    model_family: str = typer.Option(None, help="the model family the candidates apply to; "
                                                "leave unset for rules that apply to any model"),
    assist: str = typer.Option("none", help="model assist: none or ollama (local, drafts only, always logged)"),
    assist_model: str = typer.Option("gemma4:12b", help="the local model that drafts candidate "
                                                        "wording when --assist ollama is set"),
) -> None:
    """The dream cycle: mine recurring overrides into candidates, with no authority until promoted."""
    from brevet.assist import from_name
    ws, ledger, store = _open(workdir, manifest_path)
    s = dream_cycle(ledger, store, model_family=model_family,
                    assist=from_name(assist, assist_model), manifest=ws.manifest())
    extra = f" {_plural(s['superseded'], 'older candidate')} superseded." if s["superseded"] else ""
    typer.echo(f"Dream: {_plural(s['overrides'], 'override')} mined into "
               f"{_plural(s['candidates'], 'new candidate')} and "
               f"{_plural(s['eval_cases'], 'new eval case')}, all at the Evidence layer "
               f"(no authority).{extra}")
    if s["without_consent"]:
        typer.echo(f"{_plural(s['without_consent'], 'override')} left out: no consent from "
                   f"the participant (runtime_safety.dream).")
    if s.get("note"):
        typer.echo(f"{s['note'][0].upper()}{s['note'][1:]}.")


@app.command()
def dawn(
    workdir: WORKDIR = ".brevet",
    manifest_path: MANIFEST = None,
    decide: Annotated[list[str] | None, typer.Option(
        help="capability_id:outcome, where outcome is promote, hold, reject or re_elicit; repeat "
             "for several, or write eval_cases:outcome for every eval case that waits")] = None,
    approver: str = typer.Option(None, help="who decides: human:<email> or mission_group:<name>"),
    layer: str = typer.Option("advisory", help="authority layer to promote to: advisory or controlled (needs a mission group)"),
    notes: str = typer.Option("", help="why, kept with the decision"),
    show: str = typer.Option(None, help="show one candidate in full"),
    set_aside: bool = typer.Option(False, help="list the candidates held or sent back as well"),
) -> None:
    """The dawn gate: show the pending candidates, or record decisions on them."""
    ws, ledger, store = _open(workdir, manifest_path)
    replay = Replay(ledger.read())
    caps = store.all()
    titles = {cid: c.title for cid, c in caps.items()}
    if show:
        if show not in caps:
            raise KeyError(f"unknown capability '{show}'")
        typer.echo(describe_capability(caps[show], replaces=titles))
        return
    waiting = store.pending(replay, set_aside=set_aside)
    cases = [c for c in waiting if c.kind.value == "eval_case"]
    if not decide:
        if not waiting:
            typer.echo("Dawn: no candidates are pending.")
        for c in waiting:
            if c.kind.value != "eval_case":
                state = "" if c.validation_state.value == "captured" \
                    else f"  ({c.validation_state.value})"
                typer.echo(describe_capability(c, replaces=titles) + state + "\n")
        if cases:
            typer.echo(f"{_plural(len(cases), 'eval case')} to check, each an expert's final that "
                       f"the agent must match:")
            for c in cases[:10]:
                typer.echo(f"  {c.capability_id}  {one_line(_expected(c), 90)}")
            if len(cases) > 10:
                typer.echo(f"  and {len(cases) - 10} more")
            typer.echo("  See one in full with --show <id>; decide on all of them with "
                       "--decide eval_cases:promote.")
        return
    if not approver:
        raise typer.BadParameter("--approver is required: dawn decisions need a named human or mission group")
    chosen: dict[str, str] = {}
    for item in decide:
        cap_id, colon, outcome = item.rpartition(":")
        if not colon or not cap_id:
            raise typer.BadParameter("write --decide as capability_id:outcome, "
                                     "for example cap_123:promote")
        if cap_id == EVERY_EVAL_CASE and not cases:
            raise ValueError("no eval case waits for a decision")
        for cid in [c.capability_id for c in cases] if cap_id == EVERY_EVAL_CASE else [cap_id]:
            chosen.setdefault(cid, outcome)
    if replay.register.enabled:
        _request_then_offer(ws, request_promotions(
            ws.workdir, store, chosen, approver=approver, to_layer=layer, notes=notes,
            manifest_path=ws.manifest_path), prefer=approver.strip())
        return
    with governing(store, ledger) as workspace:
        decided = workspace.decide_each(chosen, approver=approver, to_layer=layer, notes=notes)
    for cap in decided:
        typer.echo(f"Dawn: {cap.capability_id} is now {cap.validation_state.value} (authority "
                   f"layer: {cap.authority_layer.value}), decided by {approver.strip()}.")


def _expected(case: Any) -> str:
    try:
        return str(json.loads(case.content).get("expected_final") or case.title)
    except (ValueError, AttributeError):
        return case.title


# ------------------------------------------------------------- releases

@app.command()
def release(
    manifest_path: MANIFEST = None,
    workdir: WORKDIR = ".brevet",
    to_version: str = typer.Option(...),
    channel: str = typer.Option("shadow", help="shadow, trial or production"),
    approver: str = typer.Option(..., help="human:<email> or mission_group:<name>"),
    eval_before: str = typer.Option(None, help="the 'before' eval run (its run_ref; see brevet evals)"),
    eval_after: str = typer.Option(None, help="the 'after' eval run; the deltas then come from the runs"),
    delta_in: float = typer.Option(None, help="held-in delta you attest, when there are no eval runs"),
    delta_out: float = typer.Option(None, help="held-out delta you attest, when there are no eval runs"),
    rationale: str = typer.Option("", help="why this release is being made"),
) -> None:
    """Pass the conservative gate, then sign and release the next version with its capabilities.lock."""
    ws, ledger, store = _open(workdir, manifest_path)
    manifest = ws.require_manifest()
    if bool(eval_before) != bool(eval_after):
        raise ValueError("give both --eval-before and --eval-after, or neither")
    replay = Replay(ledger.read())
    harness = harness_without_agent(ws.workdir, ws.manifest_path, manifest, replay)
    summary = evidence(ledger, store, manifest, harness, to_version=to_version,
                       approver=approver, evals=(eval_before, eval_after) if eval_before else None,
                       delta_in=delta_in, delta_out=delta_out)
    for text in release_warnings(manifest, ws.manifest_path, ws.workdir):
        typer.echo(f"Warning: {text}.")
    if replay.register.enabled:
        _request_then_offer(ws, [request_release(
            ws.workdir, manifest, store, to_version=to_version, channel=channel,
            approver=approver, eval_summary=summary, rationale=rationale,
            manifest_path=ws.manifest_path, harness=harness)], prefer=approver.strip())
        return
    _signed, lock, record = ship(
        ws.workdir, ws.manifest_path, manifest, store, ledger, ws.signer(),
        to_version=to_version, channel=channel, approver=approver,
        eval_summary=summary, rationale=rationale, harness=harness)
    harness_note = f" and {_plural(len(lock.harness), 'harness component')}" if lock.harness \
        else (" and no part of the harness (name files under bindings.harness_files, or release "
              "from Python)")
    source = ("measured by eval runs" if summary["source"] == "measured"
              else "no eval evidence given" if summary["delta_held_in"] is None
              and summary["delta_held_out"] is None else f"deltas attested by {approver}")
    typer.echo(f"Release: {record.from_version} -> {record.to_version} on the {channel} "
               f"channel, signed ({source}); capabilities.lock lists "
               f"{_plural(len(lock.resolved), 'capability', 'capabilities')}{harness_note}.")


@app.command()
def rollback(
    to_version: str = typer.Argument(..., help="the earlier release to return to"),
    manifest_path: MANIFEST = None,
    workdir: WORKDIR = ".brevet",
    approver: str = typer.Option(..., help="human:<email> or mission_group:<name>"),
    as_version: str = typer.Option(None, help="version of the new release (default: next patch)"),
    channel: str = typer.Option(None, help="channel of the new release (default: as before)"),
    rationale: str = typer.Option("", help="why the agent is rolled back"),
    remove_added: bool = typer.Option(False, help="set aside harness files added since that release"),
) -> None:
    """Return the agent to an earlier release, as a new signed release."""
    ws, ledger, store = _open(workdir, manifest_path)
    manifest = ws.require_manifest()
    if register_from_chain(ledger).enabled:
        _request_then_offer(ws, [request_rollback(
            ws.workdir, manifest, store, target=to_version, approver=approver,
            as_version=as_version, channel=channel, rationale=rationale,
            remove_added=remove_added, manifest_path=ws.manifest_path)], prefer=approver.strip())
        return
    manifest, lock, record, plan = do_rollback(
        ws.workdir, ledger, store, ws.signer(), ws.manifest_path, manifest, target=to_version,
        approver=approver, as_version=as_version, channel=channel, rationale=rationale,
        remove_added=remove_added)
    typer.echo(f"Rollback: {record.from_version} -> {record.to_version} restores release "
               f"{to_version}; {_plural(len(lock.resolved), 'capability', 'capabilities')} "
               f"locked, {_plural(len(plan['restored_files']), 'harness file')} restored.")
    for item in plan["dropped"]:
        typer.echo(f"  left out {item['capability_id']}: {item['why']}")
    if plan["kept"]:
        typer.echo(f"  edits that were in no release are kept in {ws.workdir / 'set-aside'}: "
                   f"{', '.join(plan['kept'])}")


@app.command()
def evals(workdir: WORKDIR = ".brevet") -> None:
    """List the recorded eval runs, to bind a release to its 'before' and 'after' runs."""
    _ws, ledger, _store = _open(workdir)
    runs = list(ledger.read("brevet.eval_run"))
    if not runs:
        typer.echo("Evals: no runs recorded; run agent.evaluate() in Python.")
        return
    for e in runs:
        b = e["body"]
        kind = "before (current release)" if b.get("baseline") else "after (candidate)"
        typer.echo(f"  {e['envelope_id']}  {e.get('created_at', '')[:19]}  {kind}  "
                   f"held-in {b.get('held_in_pass_rate', 0):.2f}  "
                   f"held-out {b.get('held_out_pass_rate', 0):.2f}  {b.get('n_cases', 0)} cases")


@app.command()
def recall(
    capability_id: str,
    workdir: WORKDIR = ".brevet",
    manifest_path: MANIFEST = None,
    reason: str = typer.Option(...),
    reason_class: str = typer.Option("incorrect", help="incorrect, unsafe, consent_withdrawn, superseded, stale, compliance, duplicate (one copy of content another capability keeps) or other"),
    severity: str = typer.Option("high", help="low, medium, high or critical"),
    action: str = typer.Option("rollback", help="what affected releases should do: quarantine, rollback or re_review"),
    issued_by: str = typer.Option(..., help="human:<email> or mission_group:<name>"),
) -> None:
    """Recall a capability and flag every release whose lockfile contains it."""
    ws, ledger, store = _open(workdir, manifest_path)
    if register_from_chain(ledger).enabled:
        _request_then_offer(ws, [request_recall(
            ws.workdir, store, capability_id, reason=reason, issued_by=issued_by,
            reason_class=reason_class, severity=severity, action=action,
            manifest_path=ws.manifest_path)], prefer=issued_by.strip())
        return
    with governing(store, ledger) as workspace:
        notice = workspace.recall(capability_id, reason=reason, reason_class=reason_class,
                                  severity=severity, issued_by=issued_by, action=action)
    typer.echo(f"Recall: {capability_id} recalled; "
               f"{_plural(len(notice.affected_releases), 'release')} that shipped it "
               f"flagged for {notice.action}.")


# ------------------------------------------------------------- checks and reports

@app.command()
def verify(workdir: WORKDIR = ".brevet", manifest_path: MANIFEST = None) -> None:
    """Replay the evidence chain, check it against its anchors and check every approval."""
    ws, ledger, _store = _open(workdir, manifest_path)
    if not ledger.path.exists():
        raise NoWorkspace(f"no evidence chain at {ledger.path}; is --workdir right?")
    manifest = ws.manifest()
    ok, n = ledger.verify()
    if ok:
        typer.echo(f"Verify: evidence chain intact ({_plural(n, 'envelope')}).")
    else:
        typer.echo(f"Verify: evidence chain BROKEN at envelope {n + 1}; "
                   f"the {n} envelopes before it are intact.")
    anchored = check_anchors(ledger, ws.workdir, manifest=manifest)
    if anchored["configured"]:
        for t in anchored["targets"]:
            state = (f"{t.get('anchors', 0)} head(s), latest at envelope {t.get('latest', 0)}"
                     if t.get("reachable") else "unreachable")
            typer.echo(f"Anchor {t['ref']}: {state}")
        for problem in anchored["problems"]:
            typer.echo(f"  {problem}")
        if anchored.get("unanchored"):
            typer.echo(f"  {anchored['unanchored']} governing step(s) since the last anchor; "
                       f"brevet anchor writes the current head")
    else:
        typer.echo("No anchor is configured, so a chain cut short or replaced as a whole would "
                   "not be noticed (see brevet anchor).")
    replay = Replay(ledger.read())
    report = replay.report()
    if report["signing_required"] or report["register_changes"] or report["invalid"]:
        typer.echo(f"Approvals: {report['signed']} signed, "
                   f"{report['unsigned_before_signing']} recorded before signing was required, "
                   f"{len(report['invalid'])} invalid.")
        for item in report["invalid"]:
            typer.echo(f"  {item['kind']} {item['envelope_id'] or '(no id)'}: {item['problem']}")
    unverified = []
    if report["signing_required"] and ok and anchored["ok"]:
        try:
            policy = identity_policy(ws.workdir, ws.manifest_path if manifest else None)
        except PermissionError as e:
            policy = {}
            typer.echo(f"Approver identities: not checked ({e}).")
        if policy:
            ident = identity_report(replay.register, policy)
            unverified = ident["unverified"]
            checked = ident["approvers"] - len({i["identity"] for i in unverified + ident["unchecked"]})
            typer.echo(f"Approver identities: {checked} of {ident['approvers']} verified "
                       f"against the identity source.")
            for item in unverified + ident["unchecked"]:
                typer.echo(f"  {item['identity']}: {item['problem']}")
    raise typer.Exit(0 if ok and anchored["ok"] and not report["invalid"] and not unverified
                     else 1)


@app.command()
def anchor(workdir: WORKDIR = ".brevet", manifest_path: MANIFEST = None) -> None:
    """Write the evidence chain's head to its anchors outside the workspace."""
    ws, ledger, _store = _open(workdir, manifest_path)
    out = anchor_head(ledger, ws.workdir, manifest=ws.manifest())
    if not out["targets"]:
        typer.echo(f"Anchor: {out.get('note', 'nothing to anchor')}. Add references under "
                   f"runtime_safety.evidence.anchors, in BREVET_ANCHORS or in "
                   f"~/.config/brevet/anchors, such as file:/Volumes/backup/brevet-anchors.jsonl.")
        raise typer.Exit(1)
    for t in out["targets"]:
        typer.echo(f"Anchor {t['ref']}: " + ("written" if t["written"] else
                                              t.get("error") or "queued, will retry"))
    typer.echo(f"Head: envelope {out.get('count')}, {out.get('chain_hash')}.")
    if not out["anchored"]:
        raise typer.Exit(1)


@app.command()
def mirror(workdir: WORKDIR = ".brevet", manifest_path: MANIFEST = None) -> None:
    """Send the envelopes that wait for the CHAP mirror, and show how it stands."""
    ws, _ledger, _store = _open(workdir, manifest_path)
    manifest = ws.manifest()
    target = mirror_for(ws.workdir, manifest)
    if target is None:
        typer.echo("Mirror: none declared. Name one in agent.yaml under "
                   "runtime_safety.evidence.ledger, such as "
                   "chap:wsp_brevet@http://127.0.0.1:8787/chap.")
        raise typer.Exit(1)
    sent, waiting = target.flush()
    state = mirror_state(ws.workdir, manifest)
    typer.echo(f"Mirror {state['mirror']}: {_plural(sent, 'envelope')} sent, {waiting} waiting, "
               f"{state['refused']} refused for good.")
    if state["problem"]:
        typer.echo(f"  {state['problem']} (since {str(state['since'])[:19]})")
    if waiting:
        raise typer.Exit(1)


@app.command()
def benchmark(workdir: WORKDIR = ".brevet",
              agent: str = typer.Option(None, help="one agent's lineage")) -> None:
    """Score the workspace's lineage on the four governed-adaptation axes (BENCHMARK.md)."""
    from brevet.benchmark import profile
    _ws, ledger, store = _open(workdir)
    typer.echo(json.dumps(profile(ledger, store, agent=agent), indent=2))


@app.command()
def recalls(workdir: WORKDIR = ".brevet") -> None:
    """List recalls, the agents that shipped each capability, and their acknowledgements."""
    _ws, ledger, _store = _open(workdir)
    items = recall_status(ledger)
    if not items:
        typer.echo("Recalls: none.")
        return
    for r in items:
        state = "complete" if r["complete"] else f"waiting for {', '.join(r['waiting_for'])}"
        typer.echo(f"  {r['recall_id']}  {r['capability_id']}  {state}")
        for a in r["acknowledged"]:
            typer.echo(f"      acknowledged by {a['agent']} {a['release'] or ''} "
                       f"({a['serving_point']}): {a['how']}")
    if any(not r["complete"] for r in items):
        raise typer.Exit(1)


def _released(ws: Workspace, manifest: AgentManifest | None, replay: Replay
              ) -> tuple[CapabilitiesLock | None, str]:
    _body, lock, problem = current_release(ws.workdir, ws.manifest_path, manifest, replay)
    return lock, problem


@app.command()
def status(workdir: WORKDIR = ".brevet", manifest_path: MANIFEST = None) -> None:
    """Show the version, capabilities by authority layer, and evidence-chain health."""
    ws, ledger, store = _open(workdir, manifest_path)
    replay = Replay(ledger.read())
    by_layer: dict[str, int] = {}
    for c in store.all().values():
        if c.revocation_status.value == "active":
            by_layer[c.authority_layer.value] = by_layer.get(c.authority_layer.value, 0) + 1
    ok, n = ledger.verify()
    m = ws.manifest()
    line = f"{m.agent} v{m.version} [{m.release.get('channel', 'shadow')}]  " if m else ""
    waiting = store.pending(replay)
    cases = sum(c.kind.value == "eval_case" for c in waiting)
    layers = ", ".join(f"{k} {v}" for k, v in sorted(by_layer.items())) or "none"
    chain = f"intact ({_plural(n, 'envelope')})" if ok else f"BROKEN at envelope {n + 1}"
    typer.echo(f"{line}capabilities: {layers}  recalled: {len(replay.recalls)}  "
               f"pending at dawn: {_plural(len(waiting) - cases, 'rule')}, "
               f"{_plural(cases, 'eval case')}  evidence chain: {chain}")
    if replay.register.enabled:
        asked = len(PendingRequests(ws.workdir).pending())
        typer.echo(f"signed approvals: required ({len(replay.register.active())} approver(s), "
                   f"{asked} request(s) awaiting signatures)")
    if replay.invalid:
        typer.echo(f"decisions that do not count: {len(replay.invalid)} (brevet verify)")
    refs = configured_anchors(ws.workdir, m)
    if refs:
        typer.echo(f"anchors: {len(refs)} configured ({', '.join(refs)})")
    state = mirror_state(ws.workdir, m)
    if state["mirror"]:
        typer.echo(f"CHAP mirror: {state['mirror']}, {state['waiting']} waiting, "
                   f"{state['refused']} refused"
                   + (f"; {state['problem']}" if state["problem"] else ""))
    open_recalls = [r for r in recall_status(ledger, replay) if not r["complete"]]
    if open_recalls:
        typer.echo(f"recalls: {len(open_recalls)} waiting for acknowledgement "
                   f"(brevet recalls)")
    covered = overlapping(ledger, store)
    if covered:
        typer.echo("rules another promoted rule already covers (reject them at dawn to leave the "
                   "lesson in one):")
        for cid, by in covered.items():
            typer.echo(f"  {cid} is covered by {by}")
    lock, problem = _released(ws, m, replay)
    if problem:
        typer.echo(f"release: {problem}")
    if lock is not None and lock.harness_sources:
        drift = file_drift(lock, m, ws.workdir, ws.manifest_path)
        typer.echo(f"harness: {_plural(len(lock.harness), 'component')} locked "
                   f"({', '.join(lock.harness_sources)}); "
                   f"{_plural(len(drift), 'file')} changed since the release")


@app.command()
def harness(manifest_path: MANIFEST = None, workdir: WORKDIR = ".brevet") -> None:
    """Compare the harness files with the latest release and list what changed.

    Files are declared in the manifest under bindings.harness_files. The live
    agent's components and library versions are checked by brevet.wrap()
    before each run, since only the running program can see them."""
    ws, ledger, _store = _open(workdir, manifest_path)
    manifest = ws.require_manifest()
    lock, problem = _released(ws, manifest, Replay(ledger.read()))
    if problem:
        typer.echo(f"Harness: {problem}.")
        raise typer.Exit(1)
    if lock is None:
        typer.echo("Harness: no release yet, so nothing to compare.")
        return
    typer.echo(f"Harness: release {lock.agent_version} locks "
               f"{_plural(len(lock.harness), 'component')} "
               f"({', '.join(lock.harness_sources) or 'none'}).")
    for text in release_warnings(manifest, ws.manifest_path, ws.workdir):
        typer.echo(f"Warning: {text}.")
    if not (manifest.bindings or {}).get("harness_files"):
        typer.echo("No harness files are declared; add bindings.harness_files to the manifest "
                   "to put prompts, skills, tool code or MCP configuration under change control.")
        return
    if "files" not in lock.harness_sources:
        typer.echo("The latest release did not lock harness files; the next release will.")
        return
    locked = [c for c in lock.harness if c.kind == "file"]
    live, _ = inventory(manifest, ws.manifest_path, workdir=ws.workdir, sources=["files"],
                        like=locked)
    changes = compare(locked, live)
    if not changes:
        typer.echo("Harness files: no changes since that release.")
        return
    for c in changes:
        typer.echo(f"  {c['change']:8}  {c['component_id']}")
    typer.echo(f"{_plural(len(changes), 'harness file')} changed without a release.")
    raise typer.Exit(1)


# ------------------------------------------------------------- approvals

@app.command()
def approve(
    request_ids: Annotated[list[str] | None, typer.Argument(
        help="requests to review and sign; with none, list them")] = None,
    all_pending: bool = typer.Option(False, "--all", help="every request that waits for you"),
    decline: str = typer.Option(None, help="close the requests named, with this reason, unsigned"),
    identity: str = typer.Option(None, help="the local approver key to sign with"),
    workdir: WORKDIR = ".brevet",
    manifest_path: str = typer.Option(None, help="the manifest a release writes "
                                                 "(default: the one recorded with the request)"),
) -> None:
    """Review and sign pending decisions; each is applied once its signatures suffice."""
    ws, ledger, _store = _open(workdir)
    pending = PendingRequests(ws.workdir).pending()
    register = register_from_chain(ledger)
    if not request_ids and not all_pending:
        if not pending:
            typer.echo("No requests are waiting for signatures.")
            return
        for r in pending:
            signed = ", ".join(s["identity"] for s in r["signatures"]) or "no signatures yet"
            typer.echo(f"  {r['request_id']}  {r['summary']}  ({signed})")
        typer.echo("Review and sign with: brevet approve <request_id> ..., or brevet approve --all")
        return
    known = {r["request_id"]: r for r in pending}
    if all_pending:
        who = _signer_identity(identity=identity)
        chosen = [rid for rid, r in known.items() if who in awaits(r, register)
                  or any(s["identity"] == who for s in r["signatures"])]
        if not chosen:
            typer.echo(f"No request waits for {who}.")
            return
    else:
        chosen = list(request_ids or [])
    unknown = [rid for rid in chosen if rid not in known]
    if unknown:
        raise KeyError(f"not waiting for signatures: {', '.join(unknown)}")
    if decline is not None:
        for rid in chosen:
            close_request(ws.workdir, rid, f"declined: {decline}" if decline else "declined")
            typer.echo(f"Declined {rid}; it can no longer be signed or applied.")
        return
    well = True
    for path in dict.fromkeys(manifest_path or known[rid].get("manifest_path") for rid in chosen):
        group = [rid for rid in chosen
                 if (manifest_path or known[rid].get("manifest_path")) == path]
        named = path if path and Path(path).is_absolute() or manifest_path else None
        well = _sign_and_apply(open_workspace(workdir, named), group, identity=identity) and well
    if not well:
        raise typer.Exit(1)


@approver_app.command("add")
def approver_add(
    identity: str = typer.Option(..., help="the person, written human:<email>"),
    group: Annotated[list[str] | None, typer.Option(
        "--group", help="a mission group they belong to; repeat for several")] = None,
    ssh_key: str = typer.Option(None, help="use this Ed25519 SSH key, which needs a passphrase, "
                                           "as the approver key"),
    github: str = typer.Option(None, help="their GitHub account, which must publish the key"),
    workdir: WORKDIR = ".brevet",
    manifest_path: MANIFEST = None,
) -> None:
    """Create a passphrase-protected approver key (or use an SSH key) and register it.

    A key this machine already holds for the person is used again, so a
    registration that was refused can be asked for once more."""
    ws, ledger, _store = _open(workdir, manifest_path)
    first = not register_from_chain(ledger).enabled
    if has_key(identity):
        typer.echo(f"Using the approver key {identity} already has in {key_dir()}.")
        key = _unlock(identity)
    elif ssh_key:
        use_ssh_key(identity, ssh_key)
        key = _unlock(identity)  # the SSH key signs its own registration
    else:
        passphrase = getpass.getpass(f"New passphrase for {identity}: ")
        if getpass.getpass("Repeat the passphrase: ") != passphrase:
            raise ValueError("the passphrases differ")
        key = create_key(identity, passphrase)
    named = ws.manifest_path if ws.manifest_path.exists() else None
    req = request_register_add(ws.workdir, key, group, github=github, manifest_path=named)
    out = apply_if_ready(ws.workdir, req["request_id"], manifest_path=named)
    if out["status"] == "applied":
        groups = f" in {', '.join(sorted(group))}" if group else ""
        typer.echo(f"Registered {key.identity}{groups}; the key is in {key_dir()}.")
        if first:
            typer.echo("Signed approvals are now required for dawn decisions, releases and "
                       "recalls in this workspace. Release again with their signatures "
                       "(brevet release) before running outside shadow or serving rules: "
                       "only signed releases count from now on.")
    else:
        typer.echo(f"Key ready in {key_dir()}. Registration request {req['request_id']} needs "
                   f"another approver: brevet approve {req['request_id']} {_options(ws)}")


@approver_app.command("list")
def approver_list(workdir: WORKDIR = ".brevet", manifest_path: MANIFEST = None) -> None:
    """Show the registered approvers, their groups and group thresholds."""
    ws, ledger, _store = _open(workdir, manifest_path)
    register = register_from_chain(ledger)
    if not register.approvers:
        typer.echo("No approvers are registered; decisions are recorded unsigned.")
    try:
        policy = identity_policy(ws.workdir, ws.manifest_path if manifest_path else None)
    except PermissionError as e:
        typer.echo(f"Identity checks unavailable: {e}")
        policy = {}
    for who, entry in sorted(register.approvers.items()):
        state = "active" if entry["active"] else "revoked"
        groups = ", ".join(entry["groups"]) or "no groups"
        checked = ""
        if policy and entry["active"]:
            problems = identity_problems({"identity": who, "public_key": entry["public_key"],
                                          "github": entry.get("github")}, policy)
            checked = "  identity verified" if not problems else f"  NOT VERIFIED: {problems[0]}"
        typer.echo(f"  {who}  {state}  key {entry['public_key'][:16]}...  {groups}{checked}")
    for group, count in sorted(register.thresholds.items()):
        typer.echo(f"  {group} needs {count} signature(s)")
    local = local_identities()
    if local:
        typer.echo(f"Approver keys on this machine: {', '.join(local)}")


@approver_app.command("revoke")
def approver_revoke(identity: str = typer.Option(...), workdir: WORKDIR = ".brevet") -> None:
    """Revoke an approver. Approvers can withdraw their own key, except the last
    one; revoking someone in a mission group needs that group's quorum."""
    ws, _ledger, _store = _open(workdir)
    _request_then_offer(ws, [request_register_revoke(ws.workdir, identity)])


@approver_app.command("threshold")
def approver_threshold(group: str = typer.Option(..., help="mission_group:<name>"),
                       count: int = typer.Option(..., help="signatures its decisions need"),
                       workdir: WORKDIR = ".brevet") -> None:
    """Set how many members of a mission group must sign its decisions."""
    ws, _ledger, _store = _open(workdir)
    _request_then_offer(ws, [request_threshold(ws.workdir, group, count)])


@consent_app.command("withdraw")
def consent_withdraw(
    participant: str = typer.Option(..., help="whose consent is withdrawn, e.g. human:<email>"),
    issued_by: str = typer.Option(..., help="who records it: human:<email> or mission_group:<name>"),
    reason: str = typer.Option("", help="why"),
    workdir: WORKDIR = ".brevet",
) -> None:
    """Stop learning from a participant and recall every capability built on their overrides."""
    ws, ledger, store = _open(workdir)
    out = withdraw(ws.workdir, ledger, store, participant, issued_by=issued_by, reason=reason)
    if not out["overrides"]:
        typer.echo(f"Note: no override by {normalise(participant)} is on the evidence chain.")
    typer.echo(f"Consent withdrawn for {out['participant']}: their "
               f"{_plural(out['overrides'], 'override')} no longer count"
               f"{'s' if out['overrides'] == 1 else ''}.")
    for cap_id, recall_id in zip(out["derived"], out["recalled"]):
        typer.echo(f"  recalled {cap_id} ({recall_id})")
    if out["requested"]:
        typer.echo(f"  {_plural(len(out['requested']), 'recall')} to sign: brevet approve "
                   f"{' '.join(out['requested'])} {_options(ws)}")


# ------------------------------------------------------------- servers and demos

@app.command()
def playground(port: int = 8765, workdir: str = "",
               open_browser: bool = True) -> None:
    """Step through the governed evolution loop, stage by stage, in a browser."""
    from brevet.playground import serve
    try:
        serve(port=port, workdir=Path(workdir) if workdir else None,
              open_browser=open_browser)
    except OSError as e:
        raise RuntimeError(f"cannot serve the playground on port {port} ({e.strerror or e}); "
                           f"choose another with --port") from None


@app.command()
def mcp(
    workdir: str = typer.Option(None, help="the workspace folder (default: $BREVET_WORKDIR, "
                                           "$BREVET_HOME/.brevet or ./.brevet)"),
    manifest_path: str = typer.Option(None, help="the manifest (default: $BREVET_MANIFEST, or "
                                                 "the one that belongs to the workspace)"),
) -> None:
    """Serve Brevet as tools to an MCP client such as Claude Desktop (stdio): capture,
    the dream cycle, dawn decisions, releases, rollback, recall and verification."""
    # Errors go to stderr: stdout belongs to the JSON-RPC stream, and any stray
    # text corrupts it for the connected client.
    try:
        from brevet.mcp_server import serve
    except ImportError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from None
    serve(workdir, manifest_path)


@app.command()
def demo(directory: str = "brevet_demo") -> None:
    """Run the governed evolution loop once on synthetic deviation-triage data, offline."""
    from brevet.demo import run_demo
    run_demo(Path(directory), echo=typer.echo)


@app.command()
def hook(workdir: str = typer.Option(None, help="the workspace folder (default: as for brevet mcp)"),
         manifest_path: str = typer.Option(None, help="the manifest (default: as for brevet mcp)"),
         ) -> None:
    """Check one Claude Code tool call against the released tool tiers.

    Register it as both the PreToolUse and the PostToolUse hook. It reads the
    hook event from standard input and answers on standard output:
    nothing when the call is allowed, a denial (or a request to ask you, for
    a controlled_act tool) when it is not. The tiers and the channel come from
    the latest release, so an edit to agent.yaml counts once it is released. Anything
    that stops the check (no workspace, an unreadable event or manifest) blocks
    the call: Claude Code treats exit code 2 as a refusal."""
    from brevet.broker import hook_decision
    from brevet.releases import released_manifest
    from brevet.workdir import resolve_workspace
    try:
        event = json.loads(sys.stdin.read() or "{}")
        if not isinstance(event, dict):
            raise TypeError("the hook event is not an object")
        wd, mpath = resolve_workspace(workdir, manifest_path)
        ws = open_workspace(wd, mpath)
        if not mpath.exists():
            raise FileNotFoundError(f"no manifest at {mpath}")
        ledger = ws.ledger(anchoring=False)
        manifest, channel = released_manifest(ws.workdir, mpath, ledger)
        ledger.manifest = manifest
        decision = hook_decision(event, manifest, ledger, channel=channel)
    except Exception as e:  # noqa: BLE001 - every failure must refuse the call
        typer.echo(f"Brevet could not check this tool call, so it is refused: {e}", err=True)
        raise typer.Exit(2) from None
    if decision:
        typer.echo(json.dumps(decision))


_EXPECTED = (OSError, ValueError, KeyError, RuntimeError)


def _text(e: Exception) -> str:
    if isinstance(e, KeyError) and e.args:
        return str(e.args[0])
    if isinstance(e, OSError) and e.strerror:
        return f"{e.strerror}: {e.filename}" if e.filename else e.strerror
    return str(e)


def main() -> None:
    """Run the CLI. Refusals and bad input print one line that says what is wrong."""
    try:
        app()
    except _EXPECTED as e:
        typer.echo(f"error: {_text(e)}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
