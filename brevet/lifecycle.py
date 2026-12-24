"""The capability store, the dawn gate, releases and recall.

This module holds the three stages that change what an agent may use: the
dawn gate, releases and recall.

This is the circadian contract: a conforming deployment runs exactly one
signed release and changes it only between releases, and what the next
release contains is a human decision taken at the dawn gate. The wrapper
holds a running agent to that release: the harness drift check
(``brevet.harness``) stops it on any unreleased change to its files, its
code or its tools outside the shadow channel.

Nothing in this module can promote a capability by itself. Every decision
names the identity that took it, and only ``human:<who>`` and
``mission_group:<name>`` identities are accepted: ``agent:``, ``model:``,
``dream:`` and every other namespace are refused, so a candidate cannot be
promoted under a machine identity (the same rule Metis applies to tacit
fragments). Promotion to Controlled needs a mission group, the one the
manifest names where it names one. Once a workspace registers approvers,
every decision must also carry their signatures (see ``brevet.approvals``);
before that, the identity supplied is recorded as given.

The evidence chain decides, and the store follows. The store keeps what each
capability says; whether it may be used is on the chain. A decision is
written to the chain first and to the store second, and a store that missed
one, because its process stopped in between, is brought level before the next
decision (``governing``). Nothing is decided on a chain that does not replay
or does not hold its anchored heads.

Each decision has a ``prepare_*`` step, which validates it and returns the
exact payload an approver signs, and an apply step, which checks the
approval and records the decision."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from brevet import anchor as anchors
from brevet.canonical import Signer, content_sha256, object_sha256
from brevet.evals import conservative_gate
from brevet.harness import lock_digest
from brevet.identity import require_identity
from brevet.models import (
    AgentManifest,
    AuthorityLayer,
    CapabilitiesLock,
    CapabilityKind,
    CapabilityObject,
    HarnessComponent,
    LockedCapability,
    RecallNotice,
    ReleaseChannel,
    ReleaseRecord,
    RevocationStatus,
    ValidationState,
    _now,
)
from brevet.replay import Replay, evals_of, promotion_payload, recall_payload, release_payload
from brevet.workdir import append_line, read_lines
from brevet.workspace import NotNow, workspace_lock

DAWN_OUTCOMES = ("promote", "hold", "reject", "re_elicit")
RECALL_REASONS = ("incorrect", "unsafe", "consent_withdrawn", "superseded", "stale",
                  "compliance", "duplicate", "other")
RECALL_SEVERITIES = ("low", "medium", "high", "critical")
RECALL_ACTIONS = ("quarantine", "rollback", "re_review")

_VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_LAYERS = [layer.value for layer in AuthorityLayer]   # weakest first

__all__ = ["require_identity"]  # re-exported for existing imports


def _body(record) -> dict[str, Any]:
    """An envelope body for a release or recall; the fields a decision can do
    without appear only when they are set."""
    body = record.model_dump(mode="json")
    for key in ("approval", "restores", "set_aside", "renamed_from"):
        if body.get(key) is None:
            body.pop(key, None)
    return body


def _version_tuple(version: str) -> tuple[int, int, int] | None:
    m = _VERSION.match(version or "")
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


# ------------------------------------------------------------- the store

class Capabilities(dict[str, CapabilityObject]):
    """Each capability as the store last wrote it, by id. The earlier versions
    stay at hand, since a release locks one version and the store moves on."""

    def __init__(self, lines: list[str] | None = None):
        super().__init__()
        self._versions: dict[str, list[dict[str, Any]]] = {}
        for line in lines or []:
            try:
                raw = json.loads(line)
            except ValueError:
                continue  # a damaged line is skipped; releases re-check hashes
            if isinstance(raw, dict) and isinstance(raw.get("capability_id"), str):
                self._versions.setdefault(raw["capability_id"], []).append(raw)
        for cid, versions in self._versions.items():
            newest = next((c for raw in reversed(versions) if (c := _read(raw))), None)
            if newest is not None:
                self[cid] = newest

    def as_released(self, entry: LockedCapability) -> CapabilityObject | None:
        """The version a release locked: the same content under the same
        conditions. None when the store does not hold it."""
        newest = self.get(entry.capability_id)
        if newest is not None and is_entry(newest, entry):
            return newest
        for raw in reversed(self._versions.get(entry.capability_id, [])):
            cap = _read(raw)
            if cap is not None and is_entry(cap, entry):
                return cap
        return None

    def first_promoted(self, capability_id: str) -> CapabilityObject | None:
        """The version the store held when the capability was first promoted."""
        for raw in self._versions.get(capability_id, []):
            if str(raw.get("validation_state", "")).startswith("promoted_to_"):
                return _read(raw)
        return None


def _read(raw: dict[str, Any]) -> CapabilityObject | None:
    try:
        return CapabilityObject(**raw)
    except (ValueError, TypeError):
        return None


def is_entry(cap: CapabilityObject, entry: LockedCapability) -> bool:
    """Whether a stored version is the one a lock names: the same content,
    kind and conditions."""
    return (content_sha256(cap.content) == entry.content_hash
            and cap.kind.value == entry.kind
            and (not entry.conditions_digest
                 or cap.conditions.digest() == entry.conditions_digest))


class CapabilityStore:
    """Flat JSONL store of capability objects (one line per version)."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def add(self, cap: CapabilityObject) -> None:
        append_line(self.path, cap.model_dump_json())

    def all(self) -> Capabilities:
        return Capabilities(read_lines(self.path))

    def pending(self, replay: Replay | None = None, *,
                set_aside: bool = False) -> list[CapabilityObject]:
        """The candidates waiting for a decision at dawn: rules first, the most
        recurrent at the top, then eval cases. ``set_aside`` adds the ones held
        or sent back for another look. With ``replay``, the evidence chain says
        what was decided, whatever the store missed."""
        waiting = {ValidationState.captured, ValidationState.tier2_pending}
        if set_aside:
            waiting |= {ValidationState.held, ValidationState.re_elicit}
        caps = [standing(c, replay) if replay is not None else c for c in self.all().values()]
        found = [c for c in caps if c.validation_state in waiting
                 and c.revocation_status == RevocationStatus.active]
        return sorted(found, key=lambda c: (c.kind == CapabilityKind.eval_case,
                                            -c.evidence.recurrence_count))


# ------------------------------------------------------------- what the chain says

_STATES = {
    "promote": (None, RevocationStatus.active),   # the state names the layer
    "hold": (ValidationState.held, RevocationStatus.active),
    "reject": (ValidationState.rejected, RevocationStatus.rejected),
    "re_elicit": (ValidationState.re_elicit, RevocationStatus.active),
}


def standing(cap: CapabilityObject, replay: Replay) -> CapabilityObject:
    """The capability with the state the evidence chain gives it: ``cap``
    itself where the two agree, or where the chain has no decision on it."""
    cid = cap.capability_id
    recalled = any(e["body"].get("capability_id") == cid for e in replay.recalls)
    decision = replay.decisions.get(cid)
    layer, provenance = cap.authority_layer, cap.provenance
    if recalled:
        state, status = ValidationState.withdrawn, RevocationStatus.withdrawn
    elif cid in replay.replaced:
        state, status = ValidationState.superseded, RevocationStatus.superseded
        layer = AuthorityLayer.evidence
    elif decision is None:
        return cap
    else:
        body = decision["body"]
        if body.get("outcome") not in _STATES:
            return cap
        state, status = _STATES[body["outcome"]]
        layer = AuthorityLayer.evidence
        if state is None:
            try:
                layer = AuthorityLayer(body.get("to_layer"))
                state = ValidationState(f"promoted_to_{layer.value}")
            except ValueError:
                return cap
            who = str(body.get("approver") or "")
            group = who.startswith("mission_group:")
            provenance = cap.provenance.model_copy(update={
                "mission_group_reviewed_by": who if group else None,
                "human_confirmed_by": None if group else who})
    if (cap.validation_state, cap.revocation_status, cap.authority_layer) \
            == (state, status, layer):
        return cap
    return cap.model_copy(update={"validation_state": state, "revocation_status": status,
                                  "authority_layer": layer, "provenance": provenance,
                                  "lineage": list(cap.lineage), "updated_at": _now()})


def switched_off(cap: CapabilityObject, replay: Replay) -> bool:
    """Whether the store revokes a capability that the chain does not: the
    process recording a recall or a rejection stopped before the chain had it,
    or the store was edited. Such a rule is withheld until a person decides."""
    return cap.revocation_status != RevocationStatus.active \
        and standing(cap, replay).revocation_status == RevocationStatus.active


def checked_replay(ledger, workdir: Path | str) -> Replay:
    """The chain read for a decision. A chain that does not replay, or does not
    hold a head anchored outside the workspace, takes no decision: the part
    that is missing could be the one that requires signatures."""
    ok, n = ledger.verify()
    if not ok:
        raise NotNow(f"the evidence chain is broken at envelope {n + 1}, so no decision can be "
                     f"recorded on it; run brevet verify")
    if anchors.configured(workdir, ledger.manifest):
        report = anchors.check(ledger, workdir, manifest=ledger.manifest)
        if not report["ok"]:
            raise NotNow("the evidence chain does not match its anchors, so no decision can be "
                         "recorded on it: " + "; ".join(report["problems"]))
    return Replay(ledger.read())


class Governing:
    """A workspace held for decisions: see ``governing``."""

    def __init__(self, store: CapabilityStore, ledger, replay: Replay):
        self.store, self.ledger, self.replay = store, ledger, replay
        self.caps = store.all()
        for cap in list(self.caps.values()):
            if not switched_off(cap, replay):
                self._keep(cap)

    def _keep(self, cap: CapabilityObject, note: str = "") -> CapabilityObject:
        """Bring one capability in the store level with the chain."""
        now = standing(cap, self.replay)
        if now is not cap or note:
            if note:
                now = now.model_copy(update={"lineage": [*now.lineage, note],
                                             "updated_at": _now()})
            self.store.add(now)
            self.caps[now.capability_id] = now
        return now

    def record(self, kind: str, body: dict[str, Any], *, refs: list[str] | None = None,
               anchor: bool = True) -> None:
        """Check a decision by the rules that replay will use, and write it to
        the chain."""
        from brevet.approvals import authorise
        authorise(self.replay, kind, body)
        eid, env = self.ledger.append(kind, body, refs=refs, anchor=anchor), self.ledger.newest
        if env is None or env["envelope_id"] != eid:   # another thread appended since
            env = next(e for e in self.ledger.read(kind) if e.get("envelope_id") == eid)
        self.replay.see(env)

    def decide(self, capability_id: str, outcome: str, *, approver: str,
               to_layer: AuthorityLayer | str = AuthorityLayer.advisory, notes: str = "",
               approval: dict[str, Any] | None = None) -> CapabilityObject:
        """One dawn decision. See ``dawn_decide``."""
        cap, _layer, who, payload = prepare_promotion(
            self.store, capability_id, outcome, approver=approver, to_layer=to_layer,
            notes=notes, replay=self.replay, caps=self.caps, manifest=self.ledger.manifest)
        body = {k: v for k, v in payload.items() if k != "kind"}
        self.record("brevet.promotion", body if approval is None else
                    {**body, "approval": approval}, refs=[capability_id])
        decided = self._keep(cap, f"dawn:{outcome}:{who}")
        for other in payload.get("supersedes") or []:
            if other in self.caps:
                self._keep(self.caps[other], f"superseded_by:{capability_id}")
        return decided

    def decide_each(self, decisions: dict[str, str], *, approver: str,
                    to_layer: AuthorityLayer | str = AuthorityLayer.advisory,
                    notes: str = "") -> list[CapabilityObject]:
        """Several dawn decisions, an outcome for each capability id. All are
        checked before the first is recorded, so a mistake in one takes none."""
        for cid, outcome in decisions.items():
            prepare_promotion(self.store, cid, outcome, approver=approver, to_layer=to_layer,
                              notes=notes, replay=self.replay, caps=self.caps,
                              manifest=self.ledger.manifest)
        return [self.decide(cid, outcome, approver=approver, to_layer=to_layer, notes=notes)
                for cid, outcome in decisions.items()]

    def recall(self, capability_id: str, *, reason: str, reason_class: str, severity: str,
               issued_by: str, action: str = "rollback",
               releases: list[ReleaseRecord] | None = None,
               approval: dict[str, Any] | None = None) -> RecallNotice:
        """One recall. See ``recall``."""
        cap, who, _payload = prepare_recall(
            self.store, capability_id, reason=reason, reason_class=reason_class,
            severity=severity, issued_by=issued_by, action=action, replay=self.replay,
            caps=self.caps)
        shipped = [(r.agent, r.to_version, r.promoted_capabilities) for r in releases] \
            if releases is not None else [
                (e["body"].get("agent"), e["body"].get("to_version"),
                 e["body"].get("promoted_capabilities") or []) for e in self.replay.releases]
        # the content is withdrawn wherever a release carried it, unless one copy
        # of it was recalled as a duplicate of another
        ids = {capability_id} | ({c.capability_id for c in self.caps.values()
                                  if c.content_hash == cap.content_hash}
                                 if reason_class != "duplicate" else set())
        now = _now()
        notice = RecallNotice(
            capability_id=capability_id, content_hash=cap.content_hash, reason=reason,
            reason_class=reason_class, severity=severity, issued_by=who, action=action,
            affected_releases=[{"agent": agent, "version": version, "resolved_action": action,
                                "resolved_at": now}
                               for agent, version, listed in shipped if ids & set(listed)],
            completed_at=now, approval=approval)
        self.record("brevet.recall", _body(notice), refs=[capability_id])
        self._keep(cap, f"recall:{who}")
        return notice


@contextmanager
def governing(store: CapabilityStore, ledger) -> Iterator[Governing]:
    """Hold a workspace while decisions are taken. No other process changes it
    meanwhile, its chain is checked and read once, and its store is level with
    the chain. Several decisions in one block share that reading."""
    from brevet.releases import finish_publishing
    workdir = store.path.parent
    with workspace_lock(workdir):
        finish_publishing(workdir, ledger)
        yield Governing(store, ledger, checked_replay(ledger, workdir))


# ------------------------------------------------------------- the dawn gate

def prepare_promotion(
    store: CapabilityStore,
    capability_id: str,
    outcome: str,
    *,
    approver: str,
    to_layer: AuthorityLayer | str = AuthorityLayer.advisory,
    notes: str = "",
    replay: Replay | None = None,
    caps: Capabilities | None = None,
    manifest: AgentManifest | None = None,
) -> tuple[CapabilityObject, AuthorityLayer, str, dict[str, Any]]:
    """Validate a dawn decision and return the capability, the target layer,
    the approver and the payload an approver signs. The payload binds what the
    person read: the content, what kind of capability it is, the conditions it
    applies under and the rules it replaces."""
    if outcome not in DAWN_OUTCOMES:
        raise ValueError(f"outcome must be one of {', '.join(DAWN_OUTCOMES)}; got {outcome!r}")
    try:
        layer = AuthorityLayer(to_layer)
    except ValueError:
        raise ValueError(f"the layer to promote to is advisory or controlled; "
                         f"got {to_layer!r}") from None
    if outcome == "promote" and layer == AuthorityLayer.evidence:
        raise ValueError("promotion raises a capability to advisory or controlled")
    controlled = outcome == "promote" and layer == AuthorityLayer.controlled
    who = require_identity(approver, role="dawn approver", mission_group=controlled)
    named = ((manifest.identity_policy or {}).get("mission_group") if manifest is not None
             else None)
    named = [named] if isinstance(named, str) else list(named or [])
    if controlled and named and who not in named:
        raise PermissionError(f"promotion to controlled is for {' or '.join(named)}, which "
                              f"identity_policy.mission_group names in agent.yaml; got {who}")
    caps = caps if caps is not None else store.all()
    if capability_id not in caps:
        raise KeyError(f"unknown capability '{capability_id}'")
    cap = caps[capability_id]
    if replay is not None:
        cap = standing(cap, replay)
    if (closed := _closed(cap, replay)):
        raise ValueError(f"capability '{capability_id}' is {closed} "
                         f"and can no longer be decided at dawn")
    if content_sha256(cap.content) != cap.content_hash:
        raise ValueError(f"capability '{capability_id}' no longer matches its recorded content "
                         f"hash; the capability store was edited")
    promote = outcome == "promote"
    if promote and (unread := cap.conditions.unreadable_bounds()):
        raise ValueError(f"capability '{capability_id}' has a validity bound that cannot be "
                         f"read ({', '.join(unread)}); write it like 2026-12-31 or "
                         f"2026-12-31T17:00:00Z")
    supersedes = [c for c in cap.supersedes if c != capability_id and (
        replay is None or (replay.outcome(c) == "promote" and c not in replay.replaced
                           and replay.recall_of(c) is None))] if promote else []
    payload = promotion_payload(capability_id, outcome, layer.value if promote else None,
                                cap.content_hash, who, notes, capability_kind=cap.kind.value,
                                conditions_digest=cap.conditions.digest(),
                                supersedes=supersedes)
    return cap, layer, who, payload


def _closed(cap: CapabilityObject, replay: Replay | None) -> str:
    """Why no further dawn decision may be taken on a capability, if so. Only
    the chain closes one: a store that says more was edited, or its process
    stopped before the decision was recorded."""
    status = cap.revocation_status
    if replay is None:
        return "" if status == RevocationStatus.active else status.value
    if any(e["body"].get("capability_id") == cap.capability_id for e in replay.recalls):
        return "recalled"
    if replay.outcome(cap.capability_id) == "reject":
        return "rejected"
    if status == RevocationStatus.superseded and cap.capability_id not in replay.replaced:
        return "superseded by a later candidate"
    return ""


def dawn_decide(
    store: CapabilityStore,
    ledger,
    capability_id: str,
    outcome: str,
    *,
    approver: str,
    to_layer: AuthorityLayer | str = AuthorityLayer.advisory,
    notes: str = "",
    approval: dict[str, Any] | None = None,
) -> CapabilityObject:
    """Apply one dawn-gate decision. Rejection never means deletion: a
    rejected capability remains governed evidence of what was considered."""
    with governing(store, ledger) as workspace:
        return workspace.decide(capability_id, outcome, approver=approver, to_layer=to_layer,
                                notes=notes, approval=approval)


# ------------------------------------------------------------- the lock

def build_lock(manifest: AgentManifest, store: CapabilityStore,
               harness: tuple[list[HarnessComponent], list[str]] | None = None,
               ledger=None, *, replay: Replay | None = None,
               caps: Capabilities | None = None,
               entries: list[LockedCapability] | None = None) -> CapabilitiesLock:
    """Resolve the releasable capabilities into a lock, with the harness
    components the release runs with when ``harness`` is given.

    The evidence chain (``ledger``, or a ``replay`` of it) says which
    capabilities are promoted, by whom and to which layer. A recalled
    capability is left out, and so is any other with the same content, so
    recalled content cannot return under a new identifier. The release is
    refused when the store no longer holds a promoted capability as it was
    promoted, or marks one as promoted that the chain does not. ``entries``
    locks exactly those entries, as a rollback does."""
    lock = CapabilitiesLock(agent=manifest.agent, agent_version=manifest.version)
    if harness is not None:
        lock.harness, lock.harness_sources = list(harness[0]), sorted(harness[1])
    if replay is None and ledger is not None:
        replay = Replay(ledger.read())
    if entries is not None:
        lock.resolved = list(entries)
        lock.lockfile_hash = lock_digest(lock)
        return lock
    caps = caps if caps is not None else store.all()
    withdrawn = {c.content_hash for c in caps.values()
                 if c.revocation_status == RevocationStatus.withdrawn and c.content_hash} \
        if replay is None else set()
    for cap in caps.values():
        cid = cap.capability_id
        if replay is None:
            if cap.releasable and cap.content_hash not in withdrawn:
                lock.resolved.append(_entry(_intact(cap)))
            continue
        if replay.recall_of(cid, cap.content_hash) or cid in replay.replaced:
            continue
        decision = replay.decisions.get(cid)
        if decision is None or decision["body"].get("outcome") != "promote":
            if cap.releasable and decision is None:
                raise ValueError(f"capability '{cid}' is marked promoted in the store, but the "
                                 f"evidence chain has no matching promotion; the capability "
                                 f"store was edited. Decide on it again at dawn")
            continue  # evidence-layer and revoked material is never locked in
        if switched_off(cap, replay):
            raise ValueError(f"capability '{cid}' is {cap.revocation_status.value} in the store, "
                             f"but the evidence chain has no such decision. Recall it again, or "
                             f"decide on it again at dawn")
        _as_promoted(_intact(cap), decision["body"], caps, store, replay)
        lock.resolved.append(_entry(standing(cap, replay), decision))
    lock.lockfile_hash = lock_digest(lock)
    return lock


def _intact(cap: CapabilityObject) -> CapabilityObject:
    if content_sha256(cap.content) != cap.content_hash:
        raise ValueError(f"capability '{cap.capability_id}' no longer matches its "
                         f"recorded content hash; the capability store was edited")
    return cap


def _as_promoted(cap: CapabilityObject, decision: dict[str, Any], caps: Capabilities,
                 store: CapabilityStore, replay: Replay) -> None:
    """Refuse a capability that is not what was promoted. Before 0.5.0 a
    promotion did not record the conditions and the kind, and before 0.4.0 not
    the content either; what it did not record is taken from the newest
    release that shipped the capability, or from the store's own history."""
    promoted = {"content": decision.get("content_hash"),
                "conditions": decision.get("conditions_digest"),
                "kind": decision.get("capability_kind")}
    if not all(promoted.values()):
        from brevet.releases import released_entry
        entry = released_entry(store.path.parent, replay, cap.capability_id)
        first = None if entry is not None else caps.first_promoted(cap.capability_id)
        known = ({"content": entry.content_hash, "conditions": entry.conditions_digest,
                  "kind": entry.kind} if entry is not None else
                 {"content": first.content_hash, "conditions": first.conditions.digest(),
                  "kind": first.kind.value} if first is not None else {})
        promoted = {k: v or known.get(k) for k, v in promoted.items()}
    now = {"content": cap.content_hash, "conditions": cap.conditions.digest(),
           "kind": cap.kind.value}
    changed = [k for k, v in promoted.items() if v and v != now[k]]
    if changed:
        raise ValueError(f"the evidence chain has no matching promotion for capability "
                         f"'{cap.capability_id}': its {' and '.join(changed)} changed after it "
                         f"was promoted. Decide on it again at dawn")


def _entry(cap: CapabilityObject, decision: dict[str, Any] | None = None) -> LockedCapability:
    body = decision["body"] if decision else {}
    return LockedCapability(
        capability_id=cap.capability_id,
        kind=cap.kind.value,
        content_hash=cap.content_hash,
        authority_layer=cap.authority_layer.value,
        conditions_digest=cap.conditions.digest(),
        approved_by=body.get("approver") or cap.provenance.mission_group_reviewed_by
        or cap.provenance.human_confirmed_by or "unrecorded",
        approved_at=(decision or {}).get("created_at") or cap.updated_at,
        promotion_ref=(decision or {}).get("envelope_id"),
        evidence_refs=cap.evidence.supporting_overrides[:20])


def weaker_layer(one: str, other: str) -> str:
    """The layer with less authority of two."""
    return min(one, other, key=_LAYERS.index)


# ------------------------------------------------------------- releases

@dataclass
class ReleasePlan:
    """A release that passed its checks: what will be signed and recorded."""

    manifest: AgentManifest   # as it will be signed
    lock: CapabilitiesLock
    record: ReleaseRecord     # without the signing key and the approval
    payload: dict[str, Any]   # what an approver signs


def prepare_release(
    manifest: AgentManifest,
    store: CapabilityStore,
    *,
    to_version: str,
    channel: ReleaseChannel | str,
    approver: str,
    eval_summary: dict | None = None,
    rationale: str = "",
    harness: tuple[list[HarnessComponent], list[str]] | None = None,
    ledger=None,
    replay: Replay | None = None,
    caps: Capabilities | None = None,
    entries: list[LockedCapability] | None = None,
    restores: str | None = None,
    set_aside: list[str] | None = None,
) -> ReleasePlan:
    """Validate a release. The payload an approver signs names the lock (with
    its harness components), the manifest and the evidence behind the numbers
    exactly as they will be recorded, so an approval covers them all.

    The evidence is ``eval_summary["source"]``: ``measured`` (bound to eval
    runs by ``brevet.evals.bind_evals``), ``attested`` (deltas the approver
    vouches for; the default) or ``rollback`` (a return to an earlier release,
    which needs no gate and must ship what that release did). Production
    releases need measured runs unless the manifest sets
    ``runtime_safety.evals.allow_attested``."""
    from brevet.releases import check_restores
    who = require_identity(approver, role="release approver")
    try:
        channel = ReleaseChannel(channel)
    except ValueError:
        raise ValueError(f"channel must be shadow, trial or production; "
                         f"got {channel!r}") from None
    if replay is None and ledger is not None:
        replay = Replay(ledger.read())
    renamed_from, newest = _lineage(manifest, replay)
    from_version = (newest or {}).get("to_version") or manifest.version
    _check_version(to_version, manifest, replay, renamed_from)
    es = {"source": "attested", **(eval_summary or {})}
    if es["source"] not in ("measured", "attested", "rollback"):
        raise ValueError(f"unknown eval source {es['source']!r}")
    if (es["source"] == "rollback") != (restores is not None):
        raise ValueError("a rollback names the release it restores, and only a rollback does")
    allow_attested = bool(((manifest.runtime_safety or {}).get("evals") or {})
                          .get("allow_attested"))
    if (channel == ReleaseChannel.production and es["source"] == "attested"
            and not allow_attested):
        raise ValueError(
            "release blocked: production releases need measured eval runs (pass the "
            "'before' and 'after' runs), or set runtime_safety.evals.allow_attested")
    if channel != ReleaseChannel.shadow and es["source"] != "rollback" \
            and not conservative_gate(_delta(es, "delta_held_in"), _delta(es, "delta_held_out")):
        given = " and ".join(f"{key} {'not given' if es.get(key) is None else es[key]}"
                             for key in ("delta_held_in", "delta_held_out"))
        reason = (f"release blocked: the conservative gate needs both deltas at 0 or more and "
                  f"at least one above it; here {given}")
        if ledger is not None:  # the cost of governance stays on the record
            ledger.append("brevet.gate", {
                "agent": manifest.agent, "to_version": to_version, "channel": channel.value,
                "reason": reason, "delta_held_in": es.get("delta_held_in"),
                "delta_held_out": es.get("delta_held_out"), "source": es["source"]})
        raise ValueError(reason)
    signed = manifest.model_copy(deep=True, update={"version": to_version})
    lock = build_lock(signed, store, harness, replay=replay, caps=caps, entries=entries)
    if es["source"] == "measured":
        # whatever path the summary took, it must follow from runs on the chain that
        # evaluated exactly this lock and manifest
        if ledger is None:
            raise ValueError("a measured release needs the evidence chain its runs are on")
        from brevet.evals import bind_evals
        bound = bind_evals(ledger, es.get("before"), es.get("after"), agent=manifest.agent,
                           lock=lock, harness=harness, manifest=manifest, store=store,
                           replay=replay)
        for key in ("delta_held_in", "delta_held_out"):
            if abs(float(es.get(key) or 0.0) - bound[key]) > 1e-9:
                raise ValueError(f"the release's {key} does not follow from its eval runs")
    if restores is not None and replay is not None:
        check_restores(store.path.parent, replay, manifest, lock, channel.value, restores)
    signed.release = {"channel": channel.value, "lockfile_hash": lock.lockfile_hash}
    signed.signature = None
    manifest_hash = object_sha256(signed.unsigned_payload())
    record = ReleaseRecord(
        agent=manifest.agent, from_version=from_version, to_version=to_version,
        channel=channel, promoted_capabilities=[r.capability_id for r in lock.resolved],
        manifest_hash=manifest_hash, lockfile_hash=lock.lockfile_hash, eval_summary=es,
        approved_by=who, rollback_to=from_version, rationale=rationale, restores=restores,
        set_aside=set_aside or None, renamed_from=renamed_from)
    payload = release_payload(manifest.agent, from_version, to_version, channel.value,
                              lock.lockfile_hash, es.get("delta_held_in"),
                              es.get("delta_held_out"), rationale, who, manifest_hash,
                              evals_of(es), restores, set_aside or None, renamed_from)
    return ReleasePlan(signed, lock, record, payload)


def _delta(summary: dict[str, Any], key: str) -> float:
    value = summary.get(key)
    return -1.0 if value is None else float(value)


def _lineage(manifest: AgentManifest, replay: Replay | None
             ) -> tuple[str | None, dict[str, Any] | None]:
    """The name an agent had before, when agent.yaml renamed it since its last
    release, and the release this one follows. The renamed file still names
    the lock of the release it was edited from."""
    if replay is None:
        return None, None
    newest, _problem = replay.newest_release(manifest.agent)
    if newest is not None:
        name = newest["body"].get("agent")   # a rollback can bring an earlier name back
        return (name if name != manifest.agent else None), newest["body"]
    lock = (manifest.release or {}).get("lockfile_hash")
    before = [e["body"] for e in replay.releases if lock and e["body"].get("lockfile_hash") == lock
              and e["body"].get("agent") != manifest.agent]
    return (before[-1].get("agent"), before[-1]) if before else (None, None)


def _check_version(to_version: str, manifest: AgentManifest, replay: Replay | None,
                   renamed_from: str | None) -> None:
    """A version is used once: it must be higher than the manifest's and than
    every release of this agent on the chain, whatever agent.yaml says."""
    target = _version_tuple(to_version)
    if target is None:
        raise ValueError(f"to_version must be written like 1.2.3; got {to_version!r}")
    current = _version_tuple(manifest.version)
    if current is not None and target <= current:
        raise ValueError(f"to_version {to_version} must be higher than the current "
                         f"version {manifest.version}")
    names = replay.names_of(renamed_from or manifest.agent) | {manifest.agent} if replay else set()
    shipped = [v for e in (replay.releases if replay else []) if e["body"].get("agent") in names
               and (v := _version_tuple(e["body"].get("to_version") or ""))]
    if shipped and target <= max(shipped):
        newest = ".".join(map(str, max(shipped)))
        raise ValueError(f"to_version {to_version} must be higher than {newest}, the newest "
                         f"release on the evidence chain (agent.yaml says {manifest.version})")


def release(
    manifest: AgentManifest,
    store: CapabilityStore,
    ledger,
    signer: Signer,
    *,
    to_version: str,
    channel: ReleaseChannel | str,
    approver: str,
    eval_summary: dict | None = None,
    rationale: str = "",
    approval: dict[str, Any] | None = None,
    harness: tuple[list[HarnessComponent], list[str]] | None = None,
    entries: list[LockedCapability] | None = None,
    restores: str | None = None,
    set_aside: list[str] | None = None,
    before_recording: Callable[[AgentManifest, CapabilitiesLock], None] | None = None,
) -> tuple[AgentManifest, CapabilitiesLock, ReleaseRecord]:
    """Sign the next version and record it on the evidence chain. The manifest
    given stays as it is; the signed one is returned with its lock.

    Non-shadow channels require the conservative gate to pass on the deltas
    in ``eval_summary`` (see ``prepare_release`` for measured, attested and
    rollback evidence). The signature covers the manifest, including the
    digest of the new capabilities.lock. A signed approval must match the
    lock, the manifest and the evidence exactly: if any changed after it was
    signed, the release is refused. ``harness`` (from
    ``brevet.harness.inventory``) locks the harness components as well.

    ``brevet.releases.ship`` also writes the files a release consists of.
    ``before_recording`` runs between the checks and the chain, and leaves
    anchoring to its caller."""
    with governing(store, ledger) as workspace:
        plan = prepare_release(
            manifest, store, to_version=to_version, channel=channel, approver=approver,
            eval_summary=eval_summary, rationale=rationale, harness=harness, ledger=ledger,
            replay=workspace.replay, caps=workspace.caps, entries=entries, restores=restores,
            set_aside=set_aside)
        signed, record = plan.manifest, plan.record
        public_key, payload = signer.public_key_hex(), signed.unsigned_payload()
        signed.signature = {
            "content_hash": record.manifest_hash,
            "algorithm": "ed25519",
            "signed_by": record.approved_by,
            "signed_at": _now(),
            "public_key": public_key,
            "signature": signer.sign(payload),
        }
        record.signer_public_key, record.approval = public_key, approval
        if before_recording is not None:
            before_recording(signed, plan.lock)
        workspace.record("brevet.release", _body(record), anchor=before_recording is None)
        return signed, plan.lock, record


def verify_manifest_signature(manifest: AgentManifest, public_key: str | None = None) -> bool:
    """True if the manifest carries a signature that verifies against
    ``public_key`` (default: the key recorded in the signature)."""
    sig = manifest.signature or {}
    key = public_key or sig.get("public_key")
    if not key or not sig.get("signature"):
        return False
    return Signer.verify(key, manifest.unsigned_payload(), sig["signature"])


# ------------------------------------------------------------- recall

def prepare_recall(
    store: CapabilityStore,
    capability_id: str,
    *,
    reason: str,
    reason_class: str,
    severity: str,
    issued_by: str,
    action: str = "rollback",
    replay: Replay | None = None,
    caps: Capabilities | None = None,
) -> tuple[CapabilityObject, str, dict[str, Any]]:
    """Validate a recall and return the capability, the issuer and the
    payload an approver signs."""
    who = require_identity(issued_by, role="recall issuer")
    if reason_class not in RECALL_REASONS:
        raise ValueError(f"reason_class must be one of {', '.join(RECALL_REASONS)}")
    if severity not in RECALL_SEVERITIES:
        raise ValueError(f"severity must be one of {', '.join(RECALL_SEVERITIES)}")
    if action not in RECALL_ACTIONS:
        raise ValueError(f"action must be one of {', '.join(RECALL_ACTIONS)}")
    if not (reason or "").strip():
        raise ValueError("a recall needs a reason")
    caps = caps if caps is not None else store.all()
    if capability_id not in caps:
        raise KeyError(f"unknown capability '{capability_id}'")

    def now(cap: CapabilityObject) -> CapabilityObject:
        return standing(cap, replay) if replay is not None else cap

    cap = now(caps[capability_id])
    recalled = any(e["body"].get("capability_id") == capability_id for e in replay.recalls) \
        if replay is not None else cap.revocation_status == RevocationStatus.withdrawn
    if recalled:
        raise ValueError(f"capability '{capability_id}' has already been recalled")
    if reason_class == "duplicate" and not any(
            c.capability_id != capability_id and c.content_hash == cap.content_hash
            and now(c).revocation_status == RevocationStatus.active for c in caps.values()):
        raise ValueError(f"no other capability in use holds the content of '{capability_id}', "
                         f"so it is not a duplicate; recall it with another reason")
    payload = recall_payload(capability_id, cap.content_hash, reason, reason_class,
                             severity, action, who)
    return cap, who, payload


def recall(
    store: CapabilityStore,
    ledger,
    capability_id: str,
    *,
    reason: str,
    reason_class: str,
    severity: str,
    issued_by: str,
    releases: list[ReleaseRecord] | None = None,
    action: str = "rollback",
    approval: dict[str, Any] | None = None,
) -> RecallNotice:
    """Withdraw one capability, flag every release that shipped its content,
    and record the recall notice on the evidence chain. ``releases`` limits the
    ones considered; without it, every release on the chain is."""
    with governing(store, ledger) as workspace:
        return workspace.recall(capability_id, reason=reason, reason_class=reason_class,
                                severity=severity, issued_by=issued_by, action=action,
                                releases=releases, approval=approval)
