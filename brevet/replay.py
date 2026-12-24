"""What the evidence chain says, read once and in order.

``Replay`` takes the envelopes of a chain one at a time and keeps what the
rest of Brevet needs from them: the register of approvers, the decisions that
count and the ones that do not, the recalls, the releases and the
acknowledgements. Locks, serving, recalls, the benchmark and a wrapped agent
all read the chain through it, so they agree on which decisions count.

Once a workspace registers an approver, a decision counts only with the
signatures it needs, over exactly what it does, on the chain it was asked for
on, and once. A decision that fails its checks grants nothing. It is listed in
``invalid`` with the reason, by its place in the chain: the id an envelope
carries is part of the report and never decides whether it counts.

The checks have grown with Brevet. A record is replayed under the rules of the
version that wrote it: every envelope since 0.4.0 names the runtime that wrote
it, and from the first one written by a version on, the rules of that version
hold for everything after it. An old-style record appended later is judged by
the new rules.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from brevet.canonical import GENESIS, Signer, object_sha256

DECISION_KINDS = ("brevet.promotion", "brevet.release", "brevet.recall")

#: Kinds whose envelopes change what an agent may use, or who may decide it.
GOVERNING_KINDS = (*DECISION_KINDS, "brevet.approver")

#: What a request adds to the decision it asks for.
REQUEST_FIELDS = {"request_id", "requested_at", "chain"}


class Needs(str):
    """A problem that more signatures would solve."""


# ------------------------------------------------------------- payloads

def _given(payload: dict[str, Any], optional: dict[str, Any]) -> dict[str, Any]:
    """The payload with the optional fields that are set. A field left out is
    a field the version that signed the decision did not know."""
    return {**payload, **{k: v for k, v in optional.items() if v}}


def promotion_payload(capability_id: str, outcome: str, to_layer: str | None,
                      content_hash: str, approver: str, notes: str, *,
                      capability_kind: str | None = None,
                      conditions_digest: str | None = None,
                      supersedes: list[str] | None = None) -> dict[str, Any]:
    return _given({"kind": "brevet.promotion", "capability_id": capability_id,
                   "outcome": outcome, "to_layer": to_layer, "content_hash": content_hash,
                   "approver": approver, "notes": notes},
                  {"capability_kind": capability_kind, "conditions_digest": conditions_digest,
                   "supersedes": supersedes})


def release_payload(agent: str, from_version: str | None, to_version: str, channel: str,
                    lockfile_hash: str, delta_held_in: Any, delta_held_out: Any,
                    rationale: str, approver: str, manifest_hash: str,
                    evals: dict[str, Any] | None = None,
                    restores: str | None = None,
                    set_aside: list[str] | None = None,
                    renamed_from: str | None = None) -> dict[str, Any]:
    return _given({"kind": "brevet.release", "agent": agent, "from_version": from_version,
                   "to_version": to_version, "channel": channel, "lockfile_hash": lockfile_hash,
                   "manifest_hash": manifest_hash, "delta_held_in": delta_held_in,
                   "delta_held_out": delta_held_out, "evals": evals, "restores": restores,
                   "set_aside": set_aside, "rationale": rationale, "approver": approver},
                  {"renamed_from": renamed_from})


def evals_of(eval_summary: dict[str, Any] | None) -> dict[str, Any]:
    """What a release approval covers of its evidence: measured runs,
    attested deltas or a rollback."""
    es = eval_summary or {}
    return {"source": es.get("source"), "before": es.get("before"), "after": es.get("after")}


def recall_payload(capability_id: str, content_hash: str | None, reason: str,
                   reason_class: str, severity: str, action: str,
                   issued_by: str) -> dict[str, Any]:
    return {"kind": "brevet.recall", "capability_id": capability_id,
            "content_hash": content_hash, "reason": reason, "reason_class": reason_class,
            "severity": severity, "action": action, "issued_by": issued_by}


def expected_from_envelope(kind: str, body: dict[str, Any]) -> dict[str, Any]:
    """The payload a decision envelope's approval must have signed."""
    if kind == "brevet.promotion":
        return promotion_payload(body.get("capability_id"), body.get("outcome"),
                                 body.get("to_layer"), body.get("content_hash"),
                                 body.get("approver"), body.get("notes", ""),
                                 capability_kind=body.get("capability_kind"),
                                 conditions_digest=body.get("conditions_digest"),
                                 supersedes=body.get("supersedes"))
    if kind == "brevet.release":
        es = body.get("eval_summary") or {}
        return release_payload(body.get("agent"), body.get("from_version"),
                               body.get("to_version"), body.get("channel"),
                               body.get("lockfile_hash"), es.get("delta_held_in"),
                               es.get("delta_held_out"), body.get("rationale") or "",
                               body.get("approved_by"), body.get("manifest_hash"),
                               evals_of(es), body.get("restores"), body.get("set_aside"),
                               body.get("renamed_from"))
    return recall_payload(body.get("capability_id"), body.get("content_hash"),
                          body.get("reason"), body.get("reason_class"), body.get("severity"),
                          body.get("action"), body.get("issued_by"))


def decider_of(payload: dict[str, Any]) -> str:
    return payload.get("approver") or payload.get("issued_by") or ""


# ------------------------------------------------------------- register

@dataclass
class Register:
    """The approvers a workspace recognises, rebuilt from the evidence chain."""

    approvers: dict[str, dict[str, Any]] = field(default_factory=dict)
    thresholds: dict[str, int] = field(default_factory=dict)
    head: str | None = None  # chain hash of the last register change applied

    def active(self) -> dict[str, dict[str, Any]]:
        return {i: a for i, a in self.approvers.items() if a["active"]}

    @property
    def enabled(self) -> bool:
        """Signed approvals are required once any approver is registered."""
        return bool(self.active())

    def members(self, group: str) -> set[str]:
        return {i for i, a in self.active().items() if group in a["groups"]}

    def groups(self) -> set[str]:
        """The mission groups that have a member."""
        return {g for a in self.active().values() for g in a["groups"]}

    def threshold(self, group: str) -> int:
        return self.thresholds.get(group, 1)

    def valid_signers(self, payload: dict[str, Any],
                      signatures: list[dict[str, Any]] | None) -> tuple[set[str], list[str]]:
        """Active approvers whose signatures over ``payload`` verify, and the
        problems with any signature that does not."""
        good: set[str] = set()
        problems: list[str] = []
        for sig in signatures or []:
            who = sig.get("identity") if isinstance(sig, dict) else None
            entry = self.active().get(who) if isinstance(who, str) else None
            if entry is None:
                problems.append(f"{who} is not an active approver")
            elif sig.get("public_key") != entry["public_key"]:
                problems.append(f"{who} signed with a key that is not registered")
            elif not Signer.verify(entry["public_key"], payload, sig.get("signature", "")):
                problems.append(f"the signature by {who} does not verify")
            else:
                good.add(who)
        return good, problems

    def quorum_problems(self, group: str, signers: set[str]) -> list[str]:
        """A mission group's consent to a change in it: its threshold of
        signatures from its members as they stand before the change (all of
        them, if fewer remain than the threshold)."""
        members = self.members(group)
        need = min(self.threshold(group), len(members))
        have = len(signers & members)
        if have < need:
            return [Needs(f"changing {group} needs {need} signature(s) from its members; "
                          f"it has {have}")]
        return []

    def change_problems(self, record: dict[str, Any], *, history: bool = False,
                        current: bool = True) -> list[str]:
        """Check a register change against the register as it stands.

        No member acting alone can weaken a mission group: changing its
        threshold, adding or removing a member, or replacing a member's key
        needs the group's own quorum. Once a mission group exists, a further
        one needs the quorum of a group that exists, so an approver cannot
        found a group of their own to decide with. An approver may always
        withdraw their own key or leave a group, since that only gives up
        authority. ``history`` replays a change recorded under 0.3.0, and
        ``current=False`` one recorded under 0.4.0, by the rules it was made
        with."""
        payload = record.get("payload") if isinstance(record, dict) else None
        if not isinstance(payload, dict) or payload.get("kind") != "brevet.approver":
            return ["not a register change"]
        if record.get("payload_hash") != object_sha256(payload):
            return ["the payload hash does not match the payload"]
        sigs = [s for s in record.get("signatures") or [] if isinstance(s, dict)]
        if history and not payload.get("group_quorum"):
            return self._change_problems_0_3(payload, sigs)
        problems = self._change_problems(payload, sigs, current=current)
        if payload.get("after") != self.head:
            # signed for another state of the register, or on another chain
            problems.append("the approver register changed since this change was requested; "
                            "request it again")
        return problems

    @staticmethod
    def _signed_itself(payload: dict[str, Any], sigs: list[dict[str, Any]]) -> bool:
        """Whether a new key signed its own registration."""
        return any(s.get("identity") == payload.get("identity")
                   and s.get("public_key") == payload.get("public_key")
                   and Signer.verify(payload.get("public_key", ""), payload,
                                     s.get("signature", "")) for s in sigs)

    def _change_problems(self, payload: dict[str, Any], sigs: list[dict[str, Any]], *,
                         current: bool) -> list[str]:
        change, who = payload.get("change"), payload.get("identity")
        signers, problems = self.valid_signers(payload, sigs)
        if change == "add":
            if not str(who or "").startswith("human:"):
                return [f"{who} is not a person: approver keys belong to human:<who>"]
            if not self._signed_itself(payload, sigs):
                return [f"the new key for {who} must sign its own registration"]
            if not self.enabled:
                return []  # the first approver registers themselves
            existing = self.active().get(who)
            before = set(existing["groups"]) if existing else set()
            after = set(payload.get("groups") or [])
            out: list[str] = []
            if existing is None:
                if not signers - {who}:
                    return [Needs(f"registering {who} needs the signature of another active "
                                  f"approver")]
            elif payload.get("public_key") != existing["public_key"] and who not in signers:
                # a replacement key without the current one: the approver's
                # groups recover it, or another approver if it has none
                if before:
                    out += [p for g in sorted(before) for p in self.quorum_problems(g, signers)]
                elif not signers - {who}:
                    return [Needs(f"replacing the key of {who} needs its current key or the "
                                  f"signature of another active approver")]
            for group in sorted(after - before):
                if self.members(group):
                    out += self.quorum_problems(group, signers)
                    continue
                others = self.groups()
                if current and others:
                    if all(self.quorum_problems(g, signers) for g in others):
                        out.append(Needs(f"creating {group} needs the quorum of a mission group "
                                         f"that exists ({', '.join(sorted(others))})"))
                elif not signers - {who}:
                    out.append(Needs(f"creating {group} needs the signature of another active "
                                     f"approver"))
            if who not in signers:
                out += [p for g in sorted(before - after)
                        for p in self.quorum_problems(g, signers)]
            return out
        if change == "revoke":
            if who not in self.active():
                return [f"{who} is not an active approver"]
            if len(self.active()) == 1:
                return ["the last active approver cannot be revoked"]
            if not signers:
                return problems + [Needs("a revocation needs an active approver's signature")]
            if who in signers:
                return []  # withdrawing one's own key
            return [p for g in sorted(self.active()[who]["groups"])
                    for p in self.quorum_problems(g, signers)]
        if change == "threshold":
            group, count = payload.get("group"), payload.get("threshold")
            members = self.members(group or "")
            if not isinstance(count, int) or count < 1 or count > len(members):
                return [(f"{group} has {len(members)} active member(s); "
                         f"its threshold must be between 1 and that number")]
            if not signers & members:
                return problems + [Needs(f"a threshold change needs the signature of a member "
                                         f"of {group}")]
            return self.quorum_problems(group or "", signers)
        return [f"unknown register change {change!r}"]

    def _change_problems_0_3(self, payload: dict[str, Any],
                             sigs: list[dict[str, Any]]) -> list[str]:
        """The register rules of 0.3.0, for replaying changes made under it."""
        change, who = payload.get("change"), payload.get("identity")
        signers, problems = self.valid_signers(payload, sigs)
        if change == "add":
            if not self._signed_itself(payload, sigs):
                return [f"the new key for {who} must sign its own registration"]
            if not self.enabled:
                return []
            existing = self.active().get(who)
            rotation = (existing is not None and
                        sorted(existing["groups"]) == sorted(payload.get("groups") or []))
            if not (rotation and signers) and not (signers - {who}):
                return [f"registering {who} needs the signature of another active approver"]
            return []
        if change == "revoke":
            if who not in self.active():
                return [f"{who} is not an active approver"]
            if len(self.active()) == 1:
                return ["the last active approver cannot be revoked"]
            return [] if signers else problems + ["a revocation needs an active approver's signature"]
        if change == "threshold":
            group, count = payload.get("group"), payload.get("threshold")
            members = self.members(group or "")
            if not isinstance(count, int) or count < 1 or count > len(members):
                return [(f"{group} has {len(members)} active member(s); "
                         f"its threshold must be between 1 and that number")]
            if not signers & members:
                return problems + [f"a threshold change needs the signature of a member of {group}"]
            return []
        return [f"unknown register change {change!r}"]

    def apply(self, record: dict[str, Any], chain_hash: str | None = None) -> None:
        payload = record["payload"]
        self.head = chain_hash
        if payload["change"] == "add":
            self.approvers[payload["identity"]] = {
                "public_key": payload["public_key"],
                "groups": sorted(payload.get("groups") or []), "active": True,
                "github": payload.get("github")}
        elif payload["change"] == "revoke":
            self.approvers[payload["identity"]]["active"] = False
        elif payload["change"] == "threshold":
            self.thresholds[payload["group"]] = payload["threshold"]

    def approval_problems(self, approval: dict[str, Any] | None,
                          expected: dict[str, Any], *, history: bool = False) -> list[str]:
        """Why ``approval`` does not authorise the decision ``expected``.
        ``history`` accepts a release approval signed under 0.3.0, before they
        covered the manifest."""
        payload = approval.get("payload") if isinstance(approval, dict) else None
        if not isinstance(payload, dict):
            return ["the decision carries no approval"]
        if history and expected.get("kind") == "brevet.release" and "manifest_hash" not in payload:
            expected = {k: v for k, v in expected.items()
                        if k not in ("manifest_hash", "evals", "restores", "set_aside")}
        problems = []
        if approval.get("payload_hash") != object_sha256(payload):
            problems.append("the payload hash does not match the payload")
        differs = sorted({k for k, v in expected.items() if payload.get(k) != v}
                         | (set(payload) - set(expected) - REQUEST_FIELDS))
        if differs:
            problems.append("the signed request does not match this decision "
                            f"({', '.join(differs)})")
        signers, sig_problems = self.valid_signers(payload, approval.get("signatures"))
        problems += sig_problems
        who = decider_of(expected)
        if who.startswith("human:"):
            allowed, need = ({who} if who in self.active() else set()), 1
        else:
            allowed, need = self.members(who), self.threshold(who)
        if not allowed:
            problems.append(f"{who} has no active registered approver")
        elif len(signers & allowed) < need:
            problems.append(Needs(f"{who} needs {need} signature(s) from "
                                  f"{', '.join(sorted(allowed))}; it has "
                                  f"{len(signers & allowed)}"))
        return problems


# ------------------------------------------------------------- the eras of a chain

_RUNTIME = re.compile(r"brevet/(\d+)\.(\d+)")


class _Eras:
    """Which version's rules a chain has reached. See the module's docstring."""

    def __init__(self) -> None:
        self.reached: tuple[int, int] = (0, 0)
        self.quorum = False
        self.manifest = False

    def see(self, env: dict[str, Any]) -> None:
        runtime = env.get("runtime")
        if runtime:   # written by 0.4.0 or later
            named = _RUNTIME.match(str(runtime))
            version = (int(named[1]), int(named[2])) if named else (0, 4)
            self.reached = max(self.reached, version, (0, 4))

    @property
    def current(self) -> bool:
        """Whether the rules of 0.5.0 hold: a signed request names the chain
        it was made on, and a further mission group needs a quorum."""
        return self.reached >= (0, 5)

    def register_history(self, payload: dict[str, Any]) -> bool:
        if payload.get("group_quorum"):
            self.quorum = True
        return not (self.quorum or self.reached >= (0, 4))

    def release_history(self, payload: dict[str, Any]) -> bool:
        if "manifest_hash" in payload:
            self.manifest = True
        return not (self.manifest or self.reached >= (0, 4))


# ------------------------------------------------------------- the replay

class Replay:
    """The state of a chain after the envelopes seen so far.

    ``invalid`` lists the decisions and register changes that do not count,
    each with its ``envelope_id``, ``kind`` and ``problem``."""

    def __init__(self, envelopes: Iterable[dict[str, Any]] = ()):
        self.register = Register()
        self.invalid: list[dict[str, str]] = []
        self.signed = self.unsigned = self.register_changes = 0
        self.decisions: dict[str, dict[str, Any]] = {}   # capability -> its latest decision
        self.replaced: dict[str, str] = {}               # rule -> the promoted one that replaced it
        self.recalls: list[dict[str, Any]] = []
        self.releases: list[dict[str, Any]] = []
        self.acks: list[dict[str, Any]] = []
        self.count = 0
        self._release_log: list[tuple[dict[str, Any], str]] = []   # each release, and its problem
        self._heads: set[str] = set()
        self._ids: set[str] = set()
        self._applied: set[str] = set()       # request ids used by a decision
        self._closed: dict[str, str] = {}     # request ids closed unused, and why
        self._eras = _Eras()
        for env in envelopes:
            self.see(env)

    # ------------------------------------------------------------ reading

    def see(self, env: dict[str, Any]) -> None:
        """Take the next envelope of the chain."""
        self._eras.see(env)
        kind, body = env.get("kind"), env.get("body")
        if kind in GOVERNING_KINDS:
            problems = self._envelope_problems(env)
            if not problems:
                problems = self.problems(kind, body, current=self._eras.current)
            if problems:
                self.invalid.append({"envelope_id": str(env.get("envelope_id") or ""),
                                     "kind": kind, "problem": "; ".join(problems)})
            else:
                self._take(kind, body, env)
            if kind == "brevet.release" and isinstance(body, dict):
                self._release_log.append((env, "; ".join(problems)))
        elif isinstance(body, dict):
            if kind == "brevet.recall_ack":
                self.acks.append(env)
            elif kind == "brevet.request" and body.get("status") == "closed":
                self._closed.setdefault(str(body.get("request_id")), str(body.get("reason")))
        self._heads.add(str(env.get("chain_hash")))
        self._ids.add(str(env.get("envelope_id")))
        self.count += 1

    def _envelope_problems(self, env: dict[str, Any]) -> list[str]:
        eid = env.get("envelope_id")
        if not isinstance(eid, str) or not eid:
            return ["the envelope has no id"]
        if eid in self._ids:
            return ["another envelope on the chain has the same id"]
        if not isinstance(env.get("body"), dict):
            return ["the envelope cannot be read"]
        return []

    def problems(self, kind: str, body: dict[str, Any], *, current: bool = True) -> list[str]:
        """Why a decision or a register change would not count if it were the
        next envelope of the chain. ``current`` applies this version's rules."""
        if kind == "brevet.approver":
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
            history = self._eras.register_history(payload)
            return [*self.register.change_problems(body, history=history, current=current),
                    *self.request_problems(payload, current=current and not history)]
        approval = body.get("approval")
        controlled = kind == "brevet.promotion" and body.get("outcome") == "promote" \
            and body.get("to_layer") == "controlled" \
            and not str(body.get("approver") or "").startswith("mission_group:")
        problems = ["promotion to controlled needs a mission group"] \
            if controlled and (current or approval) else []
        if not self.register.enabled:
            return [*problems, *(["an approval recorded before any approver was registered"]
                                 if approval else [])]
        payload = approval.get("payload") if isinstance(approval, dict) else None
        payload = payload if isinstance(payload, dict) else {}
        history = kind == "brevet.release" and self._eras.release_history(payload)
        problems += self.register.approval_problems(
            approval, expected_from_envelope(kind, body), history=history)
        if approval:
            problems += self.request_problems(payload, current=current and not history)
        return problems

    def request_problems(self, payload: dict[str, Any], *, current: bool = True) -> list[str]:
        """Whether a signed request is still good: it has an id, was neither
        used nor closed, and was made on this chain."""
        rid = payload.get("request_id")
        if not isinstance(rid, str) or not rid:
            return ["the signed request has no request id"]
        if rid in self._applied:
            return [f"request {rid} has already been applied"]
        if rid in self._closed:
            return [f"request {rid} was closed without being applied"]
        if current:
            if not payload.get("chain"):
                return [(f"request {rid} was made by an earlier version of Brevet and does not "
                         f"name its evidence chain; ask for the decision again")]
            if payload["chain"] not in self._heads and payload["chain"] != GENESIS:
                return [f"request {rid} was made on another evidence chain"]
        return []

    def _take(self, kind: str, body: dict[str, Any], env: dict[str, Any]) -> None:
        signed = body if kind == "brevet.approver" else body.get("approval")
        if signed:
            self._applied.add(signed["payload"].get("request_id"))
        if kind == "brevet.approver":
            self.register.apply(body, env.get("chain_hash"))
            self.register_changes += 1
            return
        if signed:
            self.signed += 1
        else:
            self.unsigned += 1
        capability = str(body.get("capability_id"))
        if kind == "brevet.promotion":
            self.decisions[capability] = env
            self.replaced.pop(capability, None)
            if body.get("outcome") == "promote":
                for other in body.get("supersedes") or []:
                    if other != capability and self.outcome(other) == "promote":
                        self.replaced[other] = capability
        elif kind == "brevet.recall":
            self.recalls.append(env)
        else:
            self.releases.append(env)

    # ------------------------------------------------------------ asking

    def outcome(self, capability_id: str) -> str | None:
        """The latest decision on a capability that counts."""
        env = self.decisions.get(capability_id)
        return env["body"].get("outcome") if env else None

    def recall_of(self, capability_id: str, content_hash: str | None = None
                  ) -> dict[str, Any] | None:
        """The recall that withdrew a capability, by its id or by its content.
        A recall of a duplicate copy leaves the content to the copy that stays."""
        for env in self.recalls:
            body = env["body"]
            if body.get("capability_id") == capability_id:
                return body
            if content_hash and body.get("content_hash") == content_hash \
                    and body.get("reason_class") != "duplicate":
                return body
        return None

    def newest_release(self, agent: str | None) -> tuple[dict[str, Any] | None, str]:
        """The newest release of an agent, followed through its renames, and
        why that release does not count, if it does not."""
        found, problem, name = None, "", agent
        for env, why in self._release_log:
            body = env["body"]
            renamed = found is not None and not why and body.get("renamed_from") == name
            if body.get("agent") == name or renamed:
                found, problem, name = env, why, body.get("agent")
        return found, problem

    def names_of(self, agent: str | None) -> set[str | None]:
        """Every name an agent's releases carry, before and after renames."""
        names, known = {agent}, 0
        while len(names) > known:
            known = len(names)
            for env in self.releases:
                pair = {env["body"].get("agent"), env["body"].get("renamed_from")} - {None}
                if len(pair) == 2 and pair & names:
                    names |= pair
        return names

    def request_used(self, request_id: str | None) -> bool:
        return request_id in self._applied or request_id in self._closed

    def applied_requests(self) -> set[str]:
        """The signed requests that a decision on the chain has used."""
        return self._applied

    def report(self) -> dict[str, Any]:
        """The approvals on the chain, as ``brevet verify`` reports them."""
        return {"signing_required": self.register.enabled,
                "approvers": len(self.register.active()),
                "register_changes": self.register_changes, "signed": self.signed,
                "unsigned_before_signing": self.unsigned, "invalid": list(self.invalid)}


def verify_envelopes(envelopes: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Check every register change and every decision among the envelopes of a
    chain, in order. Decisions taken before the first approver was registered
    count as unsigned; after that, each needs a valid approval, used once."""
    return Replay(envelopes).report()
