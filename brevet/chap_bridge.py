"""Mirroring the evidence chain to CHAP.

Brevet keeps its own append-only chain and can copy every envelope into a CHAP
workspace, as a ``task.create`` and ``task.complete`` pair from
``agent:brevet_runtime``. The manifest says where, under
``runtime_safety.evidence.ledger``:

- ``chap:<workspace>`` runs CHAP's own Python coordinator in this process, on
  a SQLite store in the workspace folder (``chap.db``). It needs the
  ``chap-coordinator`` package (``pip install "brevet[chap]"``).
- ``chap:<workspace>@<url>``, or ``BREVET_CHAP_URL``, sends the same calls to a
  coordinator served at that URL.

Give the mirror a CHAP workspace of its own. A CHAP desk server admits the one
agent its ``chap.config.json`` names, so the server that takes the mirror names
``agent:brevet_runtime``.

A mirror problem never stops the local chain. What cannot be delivered waits
in ``chap_outbox.jsonl`` and goes first, in order, with the next envelope; each
create carries the envelope's hash as its idempotency key, so a retry never
makes a second task. An envelope that CHAP can never take is kept in
``chap_refused.jsonl``. ``mirror_state`` says what is waiting and why.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from brevet.chap_client import PARTICIPANT, CHAPClient, Refused, Unreachable, chap_value
from brevet.models import _now
from brevet.workdir import append_line, file_lock, read_lines, write_atomic

#: The profiles of a mirror workspace Brevet creates in-process. audit-scitt
#: turns on CHAP's own hash chain.
PROFILES = ["core/1.0", "review/1.0", "audit-scitt/1.0"]

#: The largest record sent whole. CHAP takes a call of up to 1 MiB by default.
MAX_RECORD = 1_000_000

#: Waiting envelopes sent with one new one, so a long queue does not hold up a run.
_BATCH = 200


def mirror_record(envelope: dict[str, Any]) -> dict[str, Any]:
    """What the CHAP task holds of one envelope: all of it, with decimals as
    strings (``decimals`` lists where), or its digest where it is too large."""
    body, decimals = chap_value(envelope.get("body") or {})
    record: dict[str, Any] = {
        "envelope_id": envelope.get("envelope_id"), "created_at": envelope.get("created_at"),
        "runtime": envelope.get("runtime"), "refs": envelope.get("refs") or [],
        "body": body, "prev_hash": envelope.get("prev_hash"),
        "chain_hash": envelope.get("chain_hash")}
    if decimals:
        record["decimals"] = decimals
    size = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
    if size > MAX_RECORD:
        from brevet.canonical import object_sha256
        record["body"] = {"kept_locally": True, "bytes": size,
                          "sha256": object_sha256(envelope.get("body") or {})}
        record.pop("decimals", None)
    return {k: v for k, v in record.items() if v is not None}


class CHAPMirror:
    """Delivers envelopes to one CHAP workspace, in order."""

    def __init__(self, workspace: str, workdir: Path):
        self.workspace = workspace
        self.workdir = Path(workdir)
        self.outbox = self.workdir / "chap_outbox.jsonl"
        self._client: CHAPClient | None = None

    def _connect(self) -> CHAPClient:
        raise NotImplementedError

    # ------------------------------------------------------------ delivery

    def dispatch(self, envelope: dict[str, Any]) -> bool:
        """Deliver an envelope, after any that wait. True when it arrived."""
        with file_lock(self.outbox):
            waiting = self._waiting()
            _, left = self._deliver([*waiting[:_BATCH], envelope] if len(waiting) <= _BATCH
                                    else waiting[:_BATCH])
            rest = left + waiting[_BATCH:] + ([envelope] if len(waiting) > _BATCH else [])
            if rest or waiting:
                self._keep(rest)
        return not rest

    def flush(self) -> tuple[int, int]:
        """Send everything that waits. Returns (sent, still waiting)."""
        with file_lock(self.outbox):
            waiting = self._waiting()
            sent, left = self._deliver(waiting)
            if waiting:
                self._keep(left)
        return sent, len(left)

    def _deliver(self, envelopes: list[dict[str, Any]]) -> tuple[int, list[dict[str, Any]]]:
        """Send envelopes in order until one has to wait. Returns how many were
        dealt with, and the rest."""
        for i, envelope in enumerate(envelopes):
            try:
                self._send(envelope)
            except Refused as e:
                if not e.of_the_message:
                    self._note(str(e))
                    return i, envelopes[i:]
                append_line(self.workdir / "chap_refused.jsonl", json.dumps(
                    {"refused_at": _now(), "reason": str(e), "envelope": envelope},
                    ensure_ascii=False))
            except Unreachable as e:
                self._note(str(e))
                return i, envelopes[i:]
            except Exception as e:  # noqa: BLE001 - a store or coordinator fault; the chain is safe
                self._client = None
                self._note(f"{type(e).__name__}: {e}")
                return i, envelopes[i:]
        self._note(None)
        return len(envelopes), []

    def _send(self, envelope: dict[str, Any]) -> None:
        kind = str(envelope.get("kind") or "brevet.artefact")
        record = mirror_record(envelope)
        for attempt in range(4):
            client = self._client = self._client or self._connect()
            try:
                client.join()
                task = client.call("task.create", kind=kind, input=record, assignee=PARTICIPANT,
                                   idempotency_key=str(envelope.get("chain_hash")))
                if task.get("state") != "completed":
                    client.call("task.complete", task_id=task["task_id"],
                                output={"chain_hash": envelope.get("chain_hash")})
                return
            except Refused as e:
                lost = "unknown workspace" in e.message.lower()   # an in-memory server restarted
                busy = e.data.get("reason") == "store"            # another process wrote first
                if attempt == 3 or not (lost or busy):
                    raise
                client.joined = False if lost else client.joined
                time.sleep(0.05 * attempt)

    # ------------------------------------------------------------ the queue

    def _waiting(self) -> list[dict[str, Any]]:
        out = []
        for line in read_lines(self.outbox):
            try:
                envelope = json.loads(line)
            except ValueError:
                continue
            if isinstance(envelope, dict):
                out.append(envelope)
        return out

    def _keep(self, envelopes: list[dict[str, Any]]) -> None:
        if envelopes or self.outbox.exists():
            write_atomic(self.outbox, "".join(
                json.dumps(e, ensure_ascii=False) + "\n" for e in envelopes))

    def _note(self, problem: str | None) -> None:
        """Keep the reason the mirror is behind, for ``mirror_state``."""
        path = self.workdir / "chap_mirror.json"
        if problem is None and not path.exists():
            return
        known = _read_json(path)
        if known.get("problem") != problem:
            write_atomic(path, json.dumps({"problem": problem, "since": _now()}, indent=2) + "\n")


class EmbeddedCHAPDispatcher(CHAPMirror):
    """Mirror through CHAP's own coordinator, running in this process."""

    def __init__(self, workspace: str, db_path: Path):
        super().__init__(workspace, Path(db_path).parent)
        self.db_path = Path(db_path)

    def _connect(self) -> CHAPClient:
        try:
            from chap_coordinator import Coordinator, CoordinatorOptions
            from chap_coordinator.storage.sqlite import SqliteStore
        except ImportError:
            raise Unreachable('the manifest asks for a CHAP mirror, and chap-coordinator is not '
                              'installed: pip install "brevet[chap]"') from None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        coordinator = Coordinator(CoordinatorOptions(
            default_profiles=PROFILES, store=SqliteStore(str(self.db_path))))
        return CHAPClient(coordinator, self.workspace, keys=self.workdir / "keys")

    @property
    def coordinator(self) -> Any:
        """The coordinator, started if need be."""
        self._client = self._client or self._connect()
        return self._client.coordinator


class CHAPDispatcher(CHAPMirror):
    """Mirror to a coordinator served over HTTP."""

    def __init__(self, url: str, workspace_id: str, outbox: Path):
        super().__init__(workspace_id, Path(outbox).parent)
        self.outbox = Path(outbox)
        self.url = url.rstrip("/")

    def _connect(self) -> CHAPClient:
        return CHAPClient(self.url, self.workspace, keys=self.workdir / "keys")


# ---------------------------------------------------------------- the manifest

def declared_mirror(manifest: Any) -> str | None:
    """The ``chap:`` reference a manifest declares, if any."""
    evidence = (getattr(manifest, "runtime_safety", None) or {}).get("evidence") or {}
    ref = str(evidence.get("ledger") or "") if isinstance(evidence, dict) else ""
    return ref if ref.startswith("chap:") else None


def dispatcher_from_ref(ledger_ref: str, workdir: Path) -> CHAPMirror | None:
    """The mirror for a ledger reference: none for ``file:...``, a served
    coordinator for ``chap:<workspace>@<url>`` (or ``BREVET_CHAP_URL``), and one
    in this process for ``chap:<workspace>``. It connects with the first
    envelope, so a command that only reads never opens a coordinator."""
    if not ledger_ref.startswith("chap:"):
        return None
    workspace, _, url = ledger_ref[5:].partition("@")
    url = url or os.environ.get("BREVET_CHAP_URL", "")
    if url:
        return CHAPDispatcher(url, workspace, Path(workdir) / "chap_outbox.jsonl")
    return EmbeddedCHAPDispatcher(workspace, Path(workdir) / "chap.db")


def mirror_for(workdir: Path, manifest: Any = None) -> CHAPMirror | None:
    """The mirror the workspace's manifest declares, or None."""
    if manifest is None:
        from brevet.anchor import _manifest_beside
        manifest = _manifest_beside(Path(workdir))
    ref = declared_mirror(manifest)
    return dispatcher_from_ref(ref, Path(workdir)) if ref else None


def mirror_state(workdir: str | Path, manifest: Any = None) -> dict[str, Any]:
    """Where envelopes are mirrored, how many wait to be sent, how many CHAP
    refused for good, and what the last delivery ran into."""
    wd = Path(workdir)
    if manifest is None:
        from brevet.anchor import _manifest_beside
        manifest = _manifest_beside(wd)
    note = _read_json(wd / "chap_mirror.json")
    return {"mirror": declared_mirror(manifest),
            "waiting": len(read_lines(wd / "chap_outbox.jsonl")),
            "refused": len(read_lines(wd / "chap_refused.jsonl")),
            "problem": note.get("problem"),
            "since": note.get("since") if note.get("problem") else None}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
