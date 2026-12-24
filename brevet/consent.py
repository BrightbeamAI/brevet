"""Consent: whose judgements the dream cycle may learn from.

The manifest declares a consent scope under ``runtime_safety.dream``:

    consent_scope: consented_sources_only    learn only from the workspace
                                             owner (identity_policy.owner) and
                                             the people listed in ``consented``
    consent_scope: all_recorded              learn from every recorded
                                             override (the default when no
                                             scope is declared)

Under ``consented_sources_only`` a manifest that names nobody, such as a
starter manifest with its placeholder owner, lets the dream cycle learn from
nobody, and the cycle says so.

A participant who withdraws consent is left out of every later dream cycle,
and each capability built on their overrides (candidates, promoted rules and
eval cases alike) is recalled with the reason ``consent_withdrawn``. Nothing
is deleted: the overrides stay on the evidence chain as the record of what
happened, and stop counting.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from brevet.identity import require_identity

SCOPES = ("consented_sources_only", "all_recorded")

#: The owners a new manifest carries until someone is named.
PLACEHOLDER_OWNERS = {"human:unset@local", "human:owner@example.com"}


def normalise(identity: str | None) -> str:
    """An identity as consent compares it: a bare email counts as human:, and
    case does not matter (emails are compared case-insensitively)."""
    who = (identity or "").strip()
    if who and ":" not in who and "@" in who:
        who = f"human:{who}"
    return who.casefold()


def withdrawn(ledger) -> set[str]:
    """Participants whose consent stands withdrawn on the evidence chain."""
    state: dict[str, bool] = {}
    for env in ledger.read("brevet.consent"):
        body = env.get("body") or {}
        if body.get("participant"):
            state[normalise(body["participant"])] = bool(body.get("withdrawn"))
    return {who for who, gone in state.items() if gone}


@dataclass(frozen=True)
class Consent:
    """Whether the dream cycle may learn from one participant's overrides:
    ``consent("human:me@example.com")``."""

    scope: str
    named: frozenset[str]
    gone: frozenset[str]

    def __call__(self, participant: str) -> bool:
        who = normalise(participant)
        if who in self.gone:
            return False
        return self.scope == "all_recorded" or who in self.named or "*" in self.named

    @property
    def note(self) -> str:
        """What to do when nobody's overrides may be used yet, or nothing."""
        if self.scope == "all_recorded" or self.named:
            return ""
        return ("agent.yaml allows learning from consented people only, and names nobody yet. "
                "Set identity_policy.owner to human:<email>, or list people under "
                "runtime_safety.dream.consented")


def dream_settings(manifest: Any) -> dict[str, Any]:
    """The manifest's ``runtime_safety.dream`` block."""
    dream = ((manifest.runtime_safety or {}).get("dream") if manifest is not None else None) or {}
    if not isinstance(dream, dict):
        raise ValueError("runtime_safety.dream must be a block of settings, such as "  # noqa: TRY004
                         "consent_scope: consented_sources_only")
    return dream


def allowed(manifest: Any, ledger) -> Consent:
    """Whose overrides the dream cycle may learn from."""
    dream = dream_settings(manifest)
    scope = dream.get("consent_scope", "all_recorded")
    if scope not in SCOPES:
        raise ValueError(f"runtime_safety.dream.consent_scope must be one of "
                         f"{', '.join(SCOPES)}; got {scope!r}")
    listed = dream.get("consented") or []
    if isinstance(listed, str):   # one name written without the list
        listed = [listed]
    owner = (manifest.identity_policy or {}).get("owner") if manifest is not None else None
    named = {normalise(str(x)) for x in [owner, *listed] if x} - PLACEHOLDER_OWNERS
    return Consent(scope, frozenset(named), frozenset(withdrawn(ledger)))


def record_withdrawal(ledger, store, participant: str, *, issued_by: str,
                      reason: str = "") -> dict[str, Any]:
    """Record that a participant withdrew consent and return the capabilities
    built on their overrides, which must now be recalled (``withdraw`` does
    both)."""
    from brevet.delta import load_overrides
    from brevet.models import RevocationStatus

    who = normalise(participant)
    if not who:
        raise ValueError("name the participant whose consent is withdrawn")
    by = require_identity(issued_by, role="consent withdrawal recorder")
    ledger.append("brevet.consent", {"participant": who, "withdrawn": True, "issued_by": by,
                                     "reason": reason or "consent withdrawn"})
    theirs = {o.override_id for o in load_overrides(ledger) if normalise(o.participant) == who}
    derived = sorted(c.capability_id for c in store.all().values()
                     if c.revocation_status == RevocationStatus.active
                     and theirs & set(c.provenance.source_overrides))
    return {"participant": who, "overrides": len(theirs), "derived": derived}


def withdraw(workdir: Path | str, ledger, store, participant: str, *, issued_by: str,
             reason: str = "") -> dict[str, Any]:
    """A participant withdraws consent: their overrides stop counting, and
    every capability built on them is recalled. Where decisions are signed,
    each recall is requested, and takes effect with its signature.

    Returns the ``participant``, the number of their ``overrides``, the
    capabilities ``derived`` from them, and for each of those, in the same
    order, a recall id under ``recalled`` or the id of the request to sign
    under ``requested``."""
    from brevet.approvals import register_from_chain, request_recall
    from brevet.lifecycle import recall
    from brevet.models import ReleaseRecord
    from brevet.workspace import workspace_lock

    with workspace_lock(workdir):
        out = record_withdrawal(ledger, store, participant, issued_by=issued_by, reason=reason)
        out |= {"recalled": [], "requested": []}
        why = f"consent withdrawn by {out['participant']}"
        signed = register_from_chain(ledger).enabled
        releases = [] if signed else [ReleaseRecord(**e["body"])
                                      for e in ledger.read("brevet.release")]
        for cap_id in out["derived"]:
            if signed:
                request = request_recall(workdir, store, cap_id, reason=why, issued_by=issued_by,
                                         reason_class="consent_withdrawn", action="quarantine")
                out["requested"].append(request["request_id"])
            else:
                notice = recall(store, ledger, cap_id, reason=why, issued_by=issued_by,
                                reason_class="consent_withdrawn", severity="high",
                                releases=releases, action="quarantine")
                out["recalled"].append(notice.recall_id)
    return out
