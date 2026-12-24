"""Reading a CHAP audit log.

A log comes from one of three places:

- **a file** ``audit-<workspace>.jsonl``, or a folder of them, as an
  ``on_audit`` listener writes it;
- **a store** (``*.db``), the SQLite file a coordinator keeps. It is read from
  a copy in memory. A coordinator that opens a store written by an older
  release rewrites it, and the older one can then no longer open it, so
  Brevet never opens the original for writing;
- **a coordinator** at an ``http(s)://`` URL.

Each entry of a hashed log carries the hash of the one before it, so every
entry but the last can be checked from the log alone; the last one needs the
hash the coordinator holds, which a store has too. ``check_chain`` does that.

An entry records the call that was made, and a ``task.create`` was sent before
its task had an id. ``task_origins`` finds which call made which task: from
0.3.7 CHAP names it in the entry (``made``), and in an older log the time
inside each task id shows which call it belongs to.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.parse import quote

from brevet.chap_client import MEMBERS_ONLY, CHAPClient, Refused, Unreachable
from brevet.workdir import read_lines
from brevet.workspace import absolute

GENESIS = "sha256:" + "0" * 64

VERIFIED, UNHASHED, FAILED, EMPTY = "verified", "unhashed", "failed", "empty"


@dataclass
class Log:
    """The audit log of one CHAP workspace, oldest entry first."""

    workspace: str
    entries: list[dict[str, Any]] = field(default_factory=list)
    chain: str = EMPTY        # verified | unhashed | failed | empty
    note: str = ""            # what the check found, in a sentence


# ------------------------------------------------------------- the hash chain

def _jcs(value: Any) -> str:
    """The canonical JSON CHAP hashes (RFC 8785, whole numbers only)."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: k.encode("utf-16-be", "surrogatepass"))
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{_jcs(value[k])}"
                              for k in keys) + "}"
    if isinstance(value, list):
        return "[" + ",".join(_jcs(v) for v in value) + "]"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return json.dumps(value, ensure_ascii=False)


def entry_hash(entry: dict[str, Any]) -> str:
    """The hash of an entry: over the call that was accepted, or over a refusal
    and its outcome, followed by the hash of the entry before."""
    record = {"outcome": entry["outcome"], "request": entry.get("request")} \
        if entry.get("outcome") is not None else entry.get("envelope")
    data = _jcs(record) + str(entry.get("prev_hash"))
    return "sha256:" + hashlib.sha256(data.encode("utf-8", "surrogatepass")).hexdigest()


def check_chain(entries: list[dict[str, Any]], head: str | None = None) -> tuple[str, str]:
    """Whether a log holds together, and what that rests on. ``head`` is the
    hash of the newest entry, where the source knows it."""
    if not entries:
        return EMPTY, "the log has no entries"
    seqs = [e.get("seq") for e in entries]
    for before, seq in zip([None, *seqs], seqs):
        if not isinstance(seq, int) or (before is not None and seq != before + 1):
            return FAILED, f"entries are missing after entry {before}" if before is not None \
                else "the first entry has no number"
    if not any(e.get("prev_hash") for e in entries):
        return UNHASHED, ("this CHAP workspace keeps no hash chain (the audit-scitt/1.0 profile "
                          "is off), so the log cannot be checked")
    if seqs[0] == 0 and entries[0].get("prev_hash") != GENESIS:
        return FAILED, "the first entry does not start the chain"
    for i, entry in enumerate(entries):
        following = entries[i + 1].get("prev_hash") if i + 1 < len(entries) else head
        if not str(entry.get("prev_hash") or "").startswith("sha256:"):
            return FAILED, f"entry {seqs[i]} does not say which entry it follows"
        if following and entry_hash(entry) != following:
            return FAILED, f"entry {seqs[i]} was changed after it was recorded"
    note = f"all {len(entries)} entries match their hashes"
    if seqs[0] > 0:
        note += f", from entry {seqs[0]} on"
    if head is None:
        note += "; the newest one can only be checked against the coordinator"
    return VERIFIED, note


# ------------------------------------------------------------------- sources

def read_logs(source: str, workspace: str | None = None, *,
              keys: Path | None = None) -> list[Log]:
    """The logs at ``source``, each with its chain checked. A path where
    nothing is yet gives no logs, since a scheduled import can run before the
    first review. ``keys`` is the folder for the key that signs the calls to a
    coordinator that takes signed calls only."""
    if source.startswith(("http://", "https://")):
        return [_served(source, workspace, keys)]
    path = absolute(source)
    if path.suffix == ".db":
        return _store(path, workspace)
    logs = _files(path)
    return [log for log in logs if workspace in (None, log.workspace)]


def _files(path: Path) -> list[Log]:
    files = sorted(path.glob("audit-*.jsonl")) if path.is_dir() else [path] if path.is_file() \
        else []
    found: dict[str, list[dict[str, Any]]] = {}
    trouble: dict[str, str] = {}
    for f in files:
        entries, damaged = [], 0
        for line in read_lines(f):   # a last line still being written or synced is left out
            try:
                entry = json.loads(line)
            except ValueError:
                entry = None
            if isinstance(entry, dict):
                entries.append(entry)
            else:
                damaged += 1
        name = next((w for e in entries if (w := _workspace_of(e))),
                    f.stem.removeprefix("audit-"))
        if damaged:
            trouble[name] = f"{damaged} line(s) of {f.name} are damaged"
        found.setdefault(name, []).extend(entries)
    logs = []
    for name, entries in found.items():
        by_seq: dict[Any, dict[str, Any]] = {}
        for entry in entries:   # a sink written twice repeats entries
            known = by_seq.setdefault(entry.get("seq"), entry)
            if known != entry:
                trouble.setdefault(name, f"there are two different entries {entry.get('seq')}; "
                                         f"the coordinator may have restarted without its store")
        ordered = sorted(by_seq.values(),
                         key=lambda e: e["seq"] if isinstance(e.get("seq"), int) else -1)
        chain, note = check_chain(ordered)
        if name in trouble:
            chain, note = FAILED, trouble[name]
        if ordered:
            logs.append(Log(name, ordered, chain, note))
    return logs


def _workspace_of(entry: dict[str, Any]) -> str | None:
    call = entry.get("envelope") or entry.get("request") or {}
    name = (call.get("params") or {}).get("workspace") if isinstance(call, dict) else None
    return name if isinstance(name, str) and name else None


def _store(path: Path, workspace: str | None) -> list[Log]:
    if not path.is_file():
        raise FileNotFoundError(f"no CHAP coordinator store at {path}")
    db = sqlite3.connect(":memory:")
    try:
        try:
            original = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
            try:
                original.backup(db)
            finally:
                original.close()
        except sqlite3.Error as e:
            raise RuntimeError(f"cannot read the CHAP store at {path}: {e}") from None
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master "
                                                 "WHERE type = 'table'")}
        found: dict[str, tuple[list[dict[str, Any]], dict[str, Any]]] = {}
        if "chap_entries" in tables:   # since CHAP 0.3.2
            fields = {w: json.loads(d) for w, d in db.execute(
                "SELECT workspace, data FROM chap_meta")}
            for w, d in db.execute("SELECT workspace, data FROM chap_entries "
                                   "ORDER BY workspace, seq"):
                found.setdefault(w, ([], fields.get(w, {})))[0].append(json.loads(d))
        elif "chap_workspaces" in tables:
            for w, d in db.execute("SELECT id, data FROM chap_workspaces"):
                whole = json.loads(d)
                found[w] = (sorted(whole.get("audit") or [], key=lambda e: e.get("seq", 0)), whole)
        else:
            raise RuntimeError(f"{path} is not a CHAP coordinator store")
    except (ValueError, sqlite3.Error) as e:
        raise RuntimeError(f"cannot read the CHAP store at {path}: {e}") from None
    finally:
        db.close()
    if workspace is None and len(found) > 1:
        raise ValueError(f"{path} holds several CHAP workspaces; name one with workspace: "
                         f"{', '.join(sorted(found))}")
    if workspace is not None and workspace not in found:
        raise ValueError(f"{path} has no CHAP workspace {workspace}"
                         + (f"; it holds {', '.join(sorted(found))}" if found else ""))
    logs = []
    for name in [workspace] if workspace else found:
        entries, fields_ = found[name]
        head = fields_.get("chain_head") if fields_.get("chain_enabled") else None
        logs.append(Log(name, entries, *check_chain(entries, head)))
    return logs


def _served(url: str, workspace: str | None, keys: Path | None) -> Log:
    if not workspace:
        raise ValueError("a served CHAP coordinator holds many workspaces; name one with "
                         "workspace")
    client = CHAPClient(url, workspace, keys=keys, timeout=30.0)
    try:
        try:
            entries = client.call("audit.read").get("entries") or []
        except Refused as e:
            if e.code not in MEMBERS_ONLY:
                raise
            client.join()
            entries = client.call("audit.read").get("entries") or []
    except (Refused, Unreachable) as e:
        raise RuntimeError(f"cannot read the CHAP log at {url}: {e}") from None
    entries = sorted(entries, key=lambda e: e.get("seq", 0))
    chain, note = check_chain(entries)
    if chain == VERIFIED:
        try:
            verdict = client.call("audit.verify_chain")
            if not verdict.get("ok"):
                chain, note = FAILED, "the coordinator finds that its chain does not verify"
            else:
                note = f"all {len(entries)} entries match their hashes, the newest included"
        except (Refused, Unreachable):
            pass
    return Log(workspace, entries, chain, note)


# ------------------------------------------------- which call made which task

#: The calls that make a task.
MAKERS = {"task.create", "control.supersede", "escalate.raise"}

#: The calls a coordinator accepts only for a task it holds.
_NAMES_A_TASK = {"task.update", "task.complete", "review.request", "review.acknowledge",
                 "decide.approve", "decide.reject", "decide.override", "abstain.declare",
                 "control.cancel", "control.supersede", "whisper.ask", "task.route",
                 "review.depth", "escalate.auto"}

_BASE32 = {c: i for i, c in enumerate("0123456789ABCDEFGHJKMNPQRSTVWXYZ")}


def accepted_call(entry: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The method and parameters of a call that took effect; a refusal is
    recorded with its outcome and gives nothing."""
    call = entry.get("envelope")
    if not isinstance(call, dict) or entry.get("outcome") is not None:
        return "", {}
    params = call.get("params")
    return str(call.get("method") or ""), params if isinstance(params, dict) else {}


def named_task(method: str, params: dict[str, Any]) -> str | None:
    """The task a call is about."""
    task = params.get("original_task_id") if method == "escalate.raise" \
        else params.get("task_id") if method in _NAMES_A_TASK else None
    return task if isinstance(task, str) and task else None


def _made_at(task_id: str) -> int | None:
    """The millisecond an id was made in: a ULID begins with it."""
    ulid = task_id.partition("_")[2]
    if len(ulid) != 26 or any(c not in _BASE32 for c in ulid):
        return None
    ms = 0
    for c in ulid[:10]:
        ms = ms * 32 + _BASE32[c]
    return ms


def _arrived(entry: dict[str, Any]) -> int | None:
    try:
        when = datetime.fromisoformat(str(entry["arrived"]).replace("Z", "+00:00"))
        return round(when.timestamp() * 1000)
    except (KeyError, ValueError):
        return None


class TaskOrigins:
    """Which call made which task.

    ``made`` maps the position of each call to its task where that is certain:
    the entry names the task, or the caller of ``ingest`` does, or only one
    call fits the time in the id. ``fits`` and ``apart`` narrow down the rest."""

    def __init__(self, entries: list[dict[str, Any]], known: dict[int, str] | None = None):
        self.made: dict[int, str] = {}
        self._arrived: list[int] | None = None
        calls, named = [], set()
        for pos, entry in enumerate(entries):
            method, params = accepted_call(entry)
            task = named_task(method, params)
            if task:
                named.add(task)
            if method in MAKERS:
                made = (known or {}).get(entry.get("seq")) \
                    or (entry.get("made") or {}).get("task_id")
                if isinstance(made, str) and made:
                    self.made[pos] = made
                else:
                    calls.append(pos)
        named -= set(self.made.values())
        times = [_arrived(e) for e in entries]
        if calls and named and None not in times \
                and all(a <= b for a, b in pairwise(times)):
            whole = [t for t in times if t is not None]
            later = entries[0].get("seq", 0) != 0
            ids = sorted((ms, i) for i in named if (ms := _made_at(i)) is not None
                         and not (later and ms <= whole[0]))
            pairs = self._pair(ids, calls, whole)
            if pairs is not None:
                self._arrived = whole
                self.made.update(pairs)

    @staticmethod
    def _pair(ids: list[tuple[int, str]], calls: list[int],
              arrived: list[int]) -> dict[int, str] | None:
        """The pairs the times leave no choice about. A coordinator handles one
        call at a time, so an id was made between the entry before its call and
        the entry after it. Giving the ids out from the front and from the back
        shows the earliest and the latest call each can belong to; where the
        two agree there is one answer. None where some id fits no call, which
        means the ids and the entries were not timed by the same clock. CHAP's
        analytics package reads older logs by the same rule."""
        last = len(arrived) - 1
        opens = [arrived[max(p - 1, 0)] for p in calls]
        closes = [arrived[min(p + 1, last)] for p in calls]
        first, at = [], -1
        for ms, _ in ids:
            at = max(at + 1, bisect_left(closes, ms))
            if at >= len(calls) or opens[at] > ms:
                return None
            first.append(at)
        latest, at = [], len(calls)
        for ms, _ in reversed(ids):
            at = min(at - 1, bisect_right(opens, ms) - 1)
            latest.append(at)
        together = Counter(ms for ms, _ in ids)
        return {calls[a]: task for (ms, task), a, b in zip(ids, first, reversed(latest))
                if a == b and together[ms] == 1}

    def fits(self, task_id: str, pos: int) -> bool:
        """Whether the call at ``pos`` could have made this task, as far as the
        times say."""
        ms = _made_at(task_id)
        if ms is None or self._arrived is None:
            return True
        last = len(self._arrived) - 1
        return self._arrived[max(pos - 1, 0)] <= ms <= self._arrived[min(pos + 1, last)]

    def apart(self, task_id: str, pos: int) -> int:
        """How many milliseconds lie between the call at ``pos`` and the making
        of this task; 0 where the times say nothing."""
        ms = _made_at(task_id)
        return 0 if ms is None or self._arrived is None else abs(self._arrived[pos] - ms)

    def only_one(self, task_id: str, pos: int, others: list[int]) -> bool:
        """Whether the call at ``pos`` is the only one that made this task. A
        coordinator makes the id while it handles the call, so the two are at
        most a millisecond or so apart: one call that near, with every other
        one further away, settles it. Without times, one call left does."""
        if _made_at(task_id) is None or self._arrived is None:
            return not others
        near = 2
        return self.apart(task_id, pos) <= near and all(
            self.apart(task_id, p) > near for p in others) \
            or not any(self.fits(task_id, p) for p in others)
