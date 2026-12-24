"""Importing CHAP reviews as evidence.

A deployment that records its reviews in CHAP needs no second record in
Brevet. ``ingest`` reads the audit log of a CHAP workspace
(``brevet.chap_log``) and writes each person's decision to the evidence chain,
in the form ``brevet_record`` uses, so the dream cycle mines both alike:

    decide.override  a brevet.override with CHAP's own diff, rationale, tags
                     and intent_preserved
    decide.reject    a brevet.override that reached a different decision
                     (intent_preserved false), with the comment as rationale
    decide.approve   a brevet.artefact accepted as it was

Only a person's decision counts, since an override is an expert's judgement;
one that an agent or a service made is counted in the summary and left out.
Calls that CHAP refused are left out too, and so are the tasks that Brevet
itself mirrors or anchors into the workspace.

Each decision is filed under the kind of its own task (``TaskOrigins``), also
when tasks are finished in another order than they were created, and when a
task was escalated or superseded into a new one.

An import can be repeated. A cursor remembers how far each log was read, and a
decision that is on the evidence chain already is never written twice. A
session may also record a correction itself with ``brevet_record`` and name the
CHAP task it belongs to (``chap_task``), or put the id that ``brevet_record``
returned into the CHAP task's input as ``brevet_task``. Either link makes the
two records one judgement. Without a link, a correction recorded in-session
with the same family, draft and final absorbs one CHAP decision, and one that
looks alike (the same person, within half an hour, with a tag or a family in
common) is imported and counted under ``possible_duplicates``.

Importing creates evidence only; it grants no authority.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from brevet.chap_client import PARTICIPANT
from brevet.chap_log import (
    EMPTY,
    FAILED,
    MAKERS,
    UNHASHED,
    VERIFIED,
    Log,
    TaskOrigins,
    accepted_call,
    named_task,
    read_logs,
)
from brevet.delta import MARKER_TAGS
from brevet.ledger import Ledger
from brevet.models import OverrideRecord
from brevet.workdir import write_atomic
from brevet.workspace import absolute, open_workspace

INGEST_TAG = "chap-ingest"
_DECIDE_METHODS = {"decide.override", "decide.approve", "decide.reject"}
_ALIKE_WITHIN = 30 * 60   # seconds between two records of what may be one judgement


# ------------------------------------------------------------ patches

def _apply_patch(artefact: Any, diff: list[dict[str, Any]]) -> Any | None:
    """The artefact after a CHAP override's JSON Patch (RFC 6902), or None when
    the patch does not apply; the diff itself is always kept as CHAP holds it."""
    try:
        doc = json.loads(json.dumps(artefact))
        for op in diff:
            doc = _patch_once(doc, op)
        return doc
    except (KeyError, IndexError, ValueError, TypeError):
        return None


def _patch_once(doc: Any, op: dict[str, Any]) -> Any:
    kind = op["op"]
    if kind in ("move", "copy"):
        value = _at(doc, op["from"])
        if kind == "move":
            doc = _patch_once(doc, {"op": "remove", "path": op["from"]})
        return _patch_once(doc, {"op": "add", "path": op["path"],
                                 "value": json.loads(json.dumps(value))})
    if kind == "test":
        if _at(doc, op["path"]) != op.get("value"):
            raise ValueError("the patch tests for another value")
        return doc
    if kind not in ("add", "replace", "remove"):
        raise ValueError(f"unknown patch operation {kind!r}")
    keys = _keys(op["path"])
    if not keys:
        return None if kind == "remove" else op["value"]
    parent = _at(doc, op["path"].rsplit("/", 1)[0])
    last = keys[-1]
    if isinstance(parent, list):
        at = len(parent) if last == "-" and kind == "add" else int(last)
        if kind == "add":
            parent.insert(at, op["value"])
        elif kind == "replace":
            parent[at] = op["value"]
        else:
            del parent[at]
    elif kind == "add":
        parent[last] = op["value"]
    elif kind == "replace":
        parent[last]   # must be there
        parent[last] = op["value"]
    else:
        del parent[last]
    return doc


def _keys(path: str) -> list[str]:
    if path and not path.startswith("/"):
        raise ValueError(f"not a JSON Pointer: {path!r}")
    return [k.replace("~1", "/").replace("~0", "~") for k in path.split("/")[1:]]


def _at(doc: Any, path: str) -> Any:
    for key in _keys(path):
        doc = doc[int(key)] if isinstance(doc, list) else doc[key]
    return doc


# ------------------------------------------------------------ in-session records

def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, indent=2)


def _norm(value: Any) -> str:
    """Comparable text for a draft or final: CHAP carries artefacts as JSON and
    a session records plain text, so the same content differs by quoting."""
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return value.strip()
        return _norm(decoded) if not isinstance(decoded, str) else decoded.strip()
    return _canon(value).strip()


def _fingerprint_key(family: str, draft: Any, final: Any) -> str:
    """Identity of a captured correction, whatever path it took."""
    text = _canon([family or "", _norm(draft), _norm(final)])
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:32]


class _InSession:
    """Corrections a session recorded itself, against which CHAP's are checked."""

    def __init__(self, ledger: Ledger, matched: Counter[str]):
        self.fingerprints: Counter[str] = Counter()
        self.linked: set[str] = set()          # CHAP tasks a session named
        self.records: set[str] = set()         # its brevet.task envelopes
        self.alike: list[tuple[str, float, set[str], str]] = []
        for env in ledger.read():
            body = env.get("body") or {}
            if env.get("kind") == "brevet.task" and body.get("source") != "chap":
                self.records.add(str(env.get("envelope_id")))
                if body.get("chap_task_id"):
                    self.linked.add(str(body["chap_task_id"]))
            elif env.get("kind") == "brevet.override" and not _from_chap(body):
                if body.get("chap_task_id"):
                    self.linked.add(str(body["chap_task_id"]))
                    continue
                self.fingerprints[_fingerprint_key(body.get("task_family", ""),
                                                   body.get("draft"), body.get("final"))] += 1
                self.alike.append((str(body.get("participant") or "").casefold(),
                                   _seconds(env.get("created_at")),
                                   set(body.get("tags") or []) - MARKER_TAGS,
                                   str(body.get("task_family") or "")))
        self.fingerprints -= matched

    def looks_like(self, who: str, when: Any, tags: list[str], family: str) -> bool:
        at = _seconds(when)
        return any(person == who.casefold() and abs(at - t) <= _ALIKE_WITHIN
                   and (family == f or set(tags) - MARKER_TAGS & marks)
                   for person, t, marks, f in self.alike)


def _from_chap(body: dict[str, Any]) -> bool:
    return (str(body.get("trace_ref") or "").startswith("chap:")
            or INGEST_TAG in (body.get("tags") or []))


def _seconds(when: Any) -> float:
    try:
        t = datetime.fromisoformat(str(when).replace("Z", "+00:00"))
    except ValueError:
        return float("-inf")
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


# ------------------------------------------------------------ mapping

class _Task:
    """What the log says about one CHAP task."""

    def __init__(self, kind: str = "chap_task", request: str = "", ours: bool = False,
                 session: str = ""):
        self.kind, self.request = kind, request
        self.ours = ours          # a record Brevet mirrored or anchored
        self.session = session    # the brevet.task a session linked it to
        self.artefact: Any = None
        self.certain = True


COUNTS = ("overrides", "approvals", "rejections", "duplicates_skipped", "possible_duplicates",
          "not_by_a_person", "uncertain")


def _import_log(ledger: Ledger, log: Log, after_seq: int, *, session: _InSession,
                matched: Counter[str], imported: set[tuple[Any, Any, Any]],
                family_map: Mapping[str, str], create_ids: Mapping[int, str] | None
                ) -> dict[str, int]:
    counts = dict.fromkeys(COUNTS, 0)
    origins = TaskOrigins(log.entries, dict(create_ids or {}))
    tasks: dict[str, _Task] = {}
    waiting: list[tuple[int, _Task]] = []   # tasks whose id is not known yet, oldest first
    guessed: list[int] = []

    def task_of(task_id: str) -> _Task:
        """The task an id belongs to. An id that nothing settles goes to the
        call nearest to it in time, the oldest where there are several. That
        one, and every later id the guess could have taken a call from, is
        counted as uncertain."""
        if task_id not in tasks:
            fits = [w for w in waiting if origins.fits(task_id, w[0])]
            if not fits:
                tasks[task_id] = _Task()   # made before this log begins
                return tasks[task_id]
            pos, task = min(fits, key=lambda w: origins.apart(task_id, w[0]))
            waiting.remove((pos, task))
            task.certain = origins.only_one(task_id, pos, [p for p, _ in waiting] + guessed)
            if not task.certain:
                guessed.append(pos)
            tasks[task_id] = task
        return tasks[task_id]

    for pos, entry in enumerate(log.entries):
        method, params = accepted_call(entry)
        if not method:
            continue
        task_id = named_task(method, params)
        if method in MAKERS:
            before = task_of(task_id) if task_id else None   # escalated or superseded
            # control.supersede and escalate.raise describe the task they make
            new = next((params[k] for k in ("successor_task", "new_task")
                        if isinstance(params.get(k), dict)), params)
            given = new.get("input") if isinstance(new.get("input"), dict) else {}
            task = _Task(
                kind=str(new.get("kind") or (before.kind if before else "chap_task")),
                request=str(given.get("request") or (before.request if before else "")),
                ours=params.get("from") == PARTICIPANT or bool(before and before.ours),
                session=str(given.get("brevet_task") or (before.session if before else "")))
            if pos in origins.made:
                tasks.setdefault(origins.made[pos], task)
            elif not task.ours:   # Brevet's own tasks never shift the binding of others
                waiting.append((pos, task))
            continue
        if not task_id or params.get("from") == PARTICIPANT:
            continue
        task = task_of(task_id)
        if method in ("task.complete", "review.request"):
            artefact = params.get("artefact") if params.get("artefact") is not None \
                else params.get("output")
            if artefact is not None:
                task.artefact = artefact
        elif method in _DECIDE_METHODS and entry.get("seq", 0) > after_seq and not task.ours:
            _import_decision(ledger, log.workspace, entry, method, params, task_id, task,
                             family_map, session, matched, imported, counts)
    return counts


def _import_decision(ledger: Ledger, workspace: str, entry: dict[str, Any], method: str,
                     params: dict[str, Any], task_id: str, task: _Task,
                     family_map: Mapping[str, str], session: _InSession, matched: Counter[str],
                     imported: set[tuple[Any, Any, Any]], counts: dict[str, int]) -> None:
    seq, when = entry.get("seq"), entry.get("arrived")
    if (workspace, seq, when) in imported or task_id in session.linked \
            or task.session in session.records:
        counts["duplicates_skipped"] += 1
        return
    who = str(params.get("from") or "")
    if not who.startswith("human:"):
        counts["not_by_a_person"] += 1
        return
    family = family_map.get(task.kind, task.kind)
    draft = _canon(task.artefact) if task.artefact is not None else ""
    tags = [str(t) for t in params.get("tags") or []]
    override: OverrideRecord | None = None
    if method == "decide.override":
        diff = params.get("diff") or []
        final = _apply_patch(task.artefact, diff) if task.artefact is not None else None
        override = OverrideRecord(
            task_id="", trace_ref=f"chap:{workspace}#{seq}", participant=who,
            intent_preserved=bool(params.get("intent_preserved", True)), diff=diff,
            draft=draft, final=_canon(final) if final is not None else None,
            rationale=str(params.get("rationale") or ""), tags=[*tags, INGEST_TAG],
            task_family=family, chap_task_id=task_id)
    elif method == "decide.reject":   # the person reached a different decision
        override = OverrideRecord(
            task_id="", trace_ref=f"chap:{workspace}#{seq}", participant=who,
            intent_preserved=False, diff=[], draft=draft, final="",
            rationale=str(params.get("comment") or ""), tags=[*tags, INGEST_TAG, "rejected"],
            task_family=family, chap_task_id=task_id)
    if override is not None:
        key = _fingerprint_key(family, override.draft, override.final)
        if session.fingerprints[key] > 0:   # the same correction, recorded in-session
            session.fingerprints[key] -= 1
            matched[key] += 1
            counts["duplicates_skipped"] += 1
            return
        if session.looks_like(who, when, tags, family):
            counts["possible_duplicates"] += 1
    if not task.certain:
        counts["uncertain"] += 1
    record = {
        "task": task.request or f"CHAP task {task_id}", "task_family": family,
        "agent": "agent:chap-ingest", "agent_version": "n/a", "channel": "chap",
        "source": "chap", "chap_workspace": workspace, "chap_task_id": task_id,
        "chap_seq": seq, "decided_at": when}
    if params.get("via"):
        record["chap_via"] = str(params["via"])
    if not task.certain:
        record["chap_task_kind_uncertain"] = True
    brevet_task = ledger.append("brevet.task", record)
    ledger.append("brevet.artefact", {"task_id": brevet_task, "output": draft, "trace_len": 0,
                                      "trace": []}, refs=[brevet_task])
    if override is None:   # decide.approve
        ledger.append("brevet.artefact", {"task_id": brevet_task, "accepted_verbatim": True,
                                          "comment": str(params.get("comment") or "")},
                      refs=[brevet_task])
        counts["approvals"] += 1
        return
    override.task_id = brevet_task
    ledger.append("brevet.override", override.model_dump(), refs=[brevet_task])
    counts["overrides" if method == "decide.override" else "rejections"] += 1


# ------------------------------------------------------------ entry point

_MATCHED_KEY = "__matched__"


def ingest(
    source: str,
    *,
    workdir: Path | str = ".brevet",
    workspace: str | None = None,
    strict: bool = False,
    family_map: dict[str, str] | None = None,
    create_ids: Mapping[str, Mapping[int, str]] | None = None,
) -> dict[str, Any]:
    """Import the decisions of a CHAP audit log. Returns a summary.

    ``source`` is a JSONL file or a folder of them, a coordinator's ``.db``
    store, or a coordinator's URL. ``workspace`` names the CHAP workspace; it is
    needed for a URL, and for a store that holds several. ``strict`` imports
    nothing unless every hash in the log checks out. ``family_map`` renames task
    kinds to task families. ``create_ids`` gives, per CHAP workspace, the task
    each ``task.create`` made, by the entry's ``seq``, for a caller that knows
    better than the log does.

    The summary's ``chain`` says what the check of the log found: ``verified``,
    ``unhashed`` (the workspace keeps no hash chain), ``failed`` or ``empty``,
    with a sentence in ``chain_note``."""
    ws = open_workspace(workdir, create=True)
    logs = read_logs(source, workspace, keys=ws.workdir / "keys")
    chain, note = _overall(logs, source)
    if strict and chain in (FAILED, UNHASHED):
        raise RuntimeError(f"nothing was imported: {note}")
    summary: dict[str, Any] = {"source": source, "chain": chain, "chain_note": note,
                               "workspaces": {}, **dict.fromkeys(COUNTS, 0)}
    with ws.lock():
        ledger = ws.ledger()
        cursor_path = ws.workdir / "chap_cursor.json"
        cursors: dict[str, Any] = (
            json.loads(cursor_path.read_text(encoding="utf-8")) if cursor_path.exists() else {})
        matched: Counter[str] = Counter(cursors.pop(_MATCHED_KEY, None) or {})
        session = _InSession(ledger, matched)
        imported = {(b.get("chap_workspace"), b.get("chap_seq"), b.get("decided_at"))
                    for e in ledger.read("brevet.task")
                    if (b := e.get("body") or {}).get("source") == "chap"}
        served = source.startswith(("http://", "https://"))
        place = source if served else str(absolute(source))
        for log in logs:
            key = f"{place}::{log.workspace}"
            counts = _import_log(
                ledger, log, _read_up_to(cursors.get(key, cursors.get(
                    f"{source}::{log.workspace}")), log.entries),
                session=session, matched=matched, imported=imported,
                family_map=family_map or {}, create_ids=(create_ids or {}).get(log.workspace))
            if log.entries:
                cursors[key] = {k: log.entries[-1].get(k) for k in ("seq", "arrived")}
            summary["workspaces"][log.workspace] = counts
            for name in COUNTS:
                summary[name] += counts[name]
        cursors[_MATCHED_KEY] = dict(matched)
        write_atomic(cursor_path, json.dumps(cursors, indent=2))
    return summary


def _read_up_to(cursor: Any, entries: list[dict[str, Any]]) -> int:
    """The number of the last entry an earlier import read, or -1. A log whose
    entry there is another one was started again from 0."""
    if isinstance(cursor, int):   # written before 0.5.0
        cursor = {"seq": cursor}
    if not isinstance(cursor, dict) or not isinstance(cursor.get("seq"), int):
        return -1
    same = next((e for e in entries if e.get("seq") == cursor["seq"]), None)
    if same is None:
        newest = entries[-1].get("seq", -1) if entries else -1
        return cursor["seq"] if isinstance(newest, int) and newest > cursor["seq"] else -1
    return cursor["seq"] if cursor.get("arrived") in (None, same.get("arrived")) else -1


def _overall(logs: list[Log], source: str) -> tuple[str, str]:
    """The result of the check over every log read, the worst first."""
    if not logs:
        return EMPTY, f"there is no CHAP log at {source} yet"
    for state in (FAILED, UNHASHED, EMPTY, VERIFIED):
        found = [log for log in logs if log.chain == state]
        if found:
            names = "" if len(logs) == 1 else f"{', '.join(log.workspace for log in found)}: "
            return state, names + found[0].note
    return EMPTY, ""
