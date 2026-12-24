"""Importing reviews from every kind of CHAP source, without touching the
source, and counting each judgement once."""

import json
import shutil
import sqlite3
import time

import pytest

from brevet.chap_evidence import ingest
from brevet.chap_log import read_logs
from brevet.delta import dream_cycle, load_overrides
from brevet.ledger import Ledger
from brevet.lifecycle import CapabilityStore
from tests.chap_support import Calls, coordinator, desk, link, write_log

HUMAN, AGENT = "human:alice@example.org", "agent:assistant"


def _review(call, kind, draft, *, decide="decide.override", who=HUMAN, **decision):
    task = call("task.create", HUMAN, kind=kind, assignee=AGENT,
                input={"request": f"a {kind}", **decision.pop("input", {})})["task_id"]
    call("task.complete", AGENT, task_id=task, output={"summary": draft})
    call("review.request", AGENT, task_id=task, to=who, artefact={"summary": draft})
    call(decide, who, task_id=task, **decision)
    return task


def _corrected(call, kind="write_email", **extra):
    return _review(call, kind, "draft", rationale="too casual", tags=["tone"],
                   diff=[{"op": "replace", "path": "/summary", "value": "final"}], **extra)


def _workspace(store=None, **options):
    call = Calls(coordinator(store, **options), "wsp_reviews")
    call("workspace.create")
    call("participant.join", HUMAN, type="human")
    call("participant.join", AGENT, type="agent")
    return call


def _overrides(tmp_path):
    return load_overrides(Ledger(tmp_path / ".brevet" / "ledger.jsonl"))


# ---------------------------------------------------------------- sources

def test_a_store_is_read_without_being_changed(tmp_path):
    """Opening a store with a newer coordinator converts it, and the one that
    owns it can then no longer open it."""
    db = tmp_path / "chap.db"
    _corrected(_workspace(db))
    with sqlite3.connect(db) as c:   # settle what is still in the write-ahead log
        c.execute("pragma wal_checkpoint(truncate)")
    before = db.read_bytes()
    out = ingest(str(db), workdir=tmp_path / ".brevet")
    assert out["overrides"] == 1 and out["chain"] == "verified"
    assert db.read_bytes() == before


def test_a_store_written_by_an_older_release_is_read(tmp_path):
    """Before 0.3.2 a store held each workspace as one JSON document."""
    log = read_logs(str(_sink_of(tmp_path)))[0]
    db = tmp_path / "old.db"
    from brevet.chap_log import entry_hash
    with sqlite3.connect(db) as c:
        c.execute("create table chap_workspaces (id text primary key, data text, "
                  "version integer, updated_at text)")
        c.execute("insert into chap_workspaces values (?, ?, 1, '')", (
            log.workspace, json.dumps({"audit": log.entries, "chain_enabled": True,
                                       "chain_head": entry_hash(log.entries[-1])})))
    out = ingest(str(db), workdir=tmp_path / ".brevet")
    assert out["overrides"] == 1 and out["chain"] == "verified"
    assert "can only be checked" not in out["chain_note"]


def _sink_of(tmp_path):
    call = _workspace()
    _corrected(call)
    return write_log(tmp_path / "audit-wsp_reviews.jsonl", call("audit.read")["entries"])


def test_a_changed_entry_is_found_and_named(tmp_path):
    sink = _sink_of(tmp_path)
    entries = [json.loads(x) for x in sink.read_text().splitlines()]
    changed = next(i for i, e in enumerate(entries)
                   if e["envelope"]["method"] == "task.complete")
    entries[changed]["envelope"]["params"]["output"]["summary"] = "something else"
    write_log(sink, entries)
    out = ingest(str(sink), workdir=tmp_path / ".brevet")
    assert out["chain"] == "failed"
    assert out["chain_note"] == f"entry {changed} was changed after it was recorded"
    with pytest.raises(RuntimeError, match="nothing was imported"):
        ingest(str(sink), workdir=tmp_path / ".strict", strict=True)


def test_a_workspace_without_a_hash_chain_is_called_unhashed(tmp_path):
    db = tmp_path / "chap.db"
    _corrected(_workspace(db, profiles=["core/1.0", "review/1.0"]))
    out = ingest(str(db), workdir=tmp_path / ".brevet")
    assert out["overrides"] == 1 and out["chain"] == "unhashed"
    with pytest.raises(RuntimeError, match="keeps no hash chain"):
        ingest(str(db), workdir=tmp_path / ".strict", strict=True)


def test_a_served_coordinator_is_read_signed_or_not(tmp_path):
    for signatures in (False, True):
        home = tmp_path / str(signatures)
        home.mkdir()
        with desk(home, signatures=signatures) as (url, _):
            out = ingest(url, workdir=home / ".brevet", workspace="wsp_desk")
            assert out["chain"] == "verified", out
            with pytest.raises(ValueError, match="name one"):
                ingest(url, workdir=home / ".brevet")


def test_a_source_that_is_not_there_yet_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    out = ingest("~/chap-sink", workdir=tmp_path / ".brevet")
    assert out["chain"] == "empty" and str(tmp_path) not in out["chain_note"]
    (tmp_path / "chap-sink").mkdir()
    shutil.move(_sink_of(tmp_path), tmp_path / "chap-sink")
    assert ingest("~/chap-sink", workdir=tmp_path / ".brevet")["overrides"] == 1


def test_a_log_that_started_again_is_not_taken_for_one_already_read(tmp_path):
    """A coordinator restarted without its store numbers its entries from 0
    again, so the numbers alone do not identify a decision."""
    sink = _sink_of(tmp_path)
    assert ingest(str(sink), workdir=tmp_path / ".brevet")["overrides"] == 1
    time.sleep(0.005)
    _sink_of(tmp_path)
    assert ingest(str(sink), workdir=tmp_path / ".brevet")["overrides"] == 1


# ---------------------------------------------------------------- what counts

def test_only_a_persons_decision_is_evidence(tmp_path):
    call = _workspace()
    checker = "agent:checker"
    call("participant.join", checker, type="agent")
    _review(call, "write_email", "draft", decide="decide.reject", who=checker, comment="no")
    _corrected(call)
    call.coordinator.dispatch({"jsonrpc": "2.0", "id": 1, "method": "decide.approve", "params": {
        "workspace": "wsp_reviews", "from": AGENT, "task_id": "tsk_nope"}})   # refused
    out = ingest(str(write_log(tmp_path / "audit-w.jsonl", call("audit.read")["entries"])),
                 workdir=tmp_path / ".brevet")
    assert (out["overrides"], out["rejections"], out["not_by_a_person"]) == (1, 0, 1)
    assert [o.participant for o in _overrides(tmp_path)] == [HUMAN]


def test_a_refused_decision_is_not_a_decision(tmp_path):
    entries = link([
        _entry(0, "envelope", "workspace.create", {}),
        _entry(1, "envelope", "task.create", {"from": HUMAN, "kind": "k"}),
        _entry(2, "envelope", "task.complete", {"from": AGENT, "task_id": "t", "output": "x"}),
        {**_entry(3, "request", "decide.override", {"from": HUMAN, "task_id": "t", "diff": []}),
         "outcome": {"status": "refused", "code": -32011}}])
    out = ingest(str(write_log(tmp_path / "audit-w.jsonl", entries)),
                 workdir=tmp_path / ".brevet")
    assert out["chain"] == "verified" and out["overrides"] == 0


def _entry(seq, side, method, params):
    return {"seq": seq, "arrived": f"2026-12-01T10:00:0{seq}.000Z",
            side: {"jsonrpc": "2.0", "id": str(seq), "method": method,
                   "params": {"workspace": "w", **params}}}


def _record_in_session(tmp_path, chap_task=None, **override):
    ledger = Ledger(tmp_path / ".brevet" / "ledger.jsonl")
    link_ = {"chap_task_id": chap_task} if chap_task else {}
    task = ledger.append("brevet.task", {"task": "an email", "task_family": "write_email", **link_})
    ledger.append("brevet.override", {
        "override_id": "ovr_local", "task_id": task, "participant": HUMAN,
        "intent_preserved": True, "diff": [], "draft": "the whole draft", "final": "the final",
        "rationale": "too casual", "tags": ["tone"], "task_family": "write_email",
        **link_, **override}, refs=[task])
    return task


def test_a_session_that_names_the_chap_task_counts_once(tmp_path):
    call = _workspace()
    task = _corrected(call)
    _record_in_session(tmp_path, chap_task=task)
    sink = write_log(tmp_path / "audit-w.jsonl", call("audit.read")["entries"])
    out = ingest(str(sink), workdir=tmp_path / ".brevet")
    assert out["overrides"] == 0 and out["duplicates_skipped"] == 1
    assert len(_overrides(tmp_path)) == 1


def test_a_chap_task_that_names_the_session_record_counts_once(tmp_path):
    recorded = _record_in_session(tmp_path)
    call = _workspace()
    _corrected(call, input={"brevet_task": recorded})
    sink = write_log(tmp_path / "audit-w.jsonl", call("audit.read")["entries"])
    out = ingest(str(sink), workdir=tmp_path / ".brevet")
    assert out["overrides"] == 0 and out["duplicates_skipped"] == 1


def test_a_likely_double_record_is_imported_and_counted(tmp_path):
    """Without a link nothing is dropped: the summary says what to look at."""
    call = _workspace()
    _corrected(call)
    _record_in_session(tmp_path)
    sink = write_log(tmp_path / "audit-w.jsonl", call("audit.read")["entries"])
    out = ingest(str(sink), workdir=tmp_path / ".brevet")
    assert out["overrides"] == 1 and out["possible_duplicates"] == 1


def test_several_verdicts_on_one_deliverable_count_as_one_correction(tmp_path):
    """Three rounds of rejection on one CHAP task are one recurring problem
    seen once, and three tasks with the same problem are a pattern."""
    call = _workspace()
    task = call("task.create", HUMAN, kind="write_email", assignee=AGENT, input={})["task_id"]
    for n in range(3):
        call("task.complete", AGENT, task_id=task, output={"summary": f"draft {n}"})
        call("review.request", AGENT, task_id=task, to=HUMAN, artefact={"summary": f"draft {n}"})
        call("decide.reject", HUMAN, task_id=task, comment="too casual", request_revision=True)
    wd = tmp_path / ".brevet"
    ingest(str(write_log(tmp_path / "audit-w.jsonl", call("audit.read")["entries"])), workdir=wd)
    ledger, store = Ledger(wd / "ledger.jsonl"), CapabilityStore(wd / "capabilities.jsonl")
    assert len(load_overrides(ledger)) == 3
    assert dream_cycle(ledger, store)["candidates"] == 0
    for _ in range(2):
        _review(call, "write_email", "draft", decide="decide.reject", comment="too casual")
    ingest(str(write_log(tmp_path / "audit-w.jsonl", call("audit.read")["entries"])), workdir=wd)
    assert dream_cycle(ledger, store)["candidates"] == 1


def test_brevets_own_mirrored_tasks_are_never_evidence(tmp_path):
    from brevet.chap_bridge import EmbeddedCHAPDispatcher
    d = EmbeddedCHAPDispatcher("wsp_reviews", tmp_path / "chap.db")
    ledger = Ledger(tmp_path / "ledger.jsonl", dispatcher=d, anchoring=False)
    call = Calls(d.coordinator, "wsp_reviews")
    ledger.append("brevet.candidate", {"title": "x"})
    call("participant.join", HUMAN, type="human")
    call("participant.join", AGENT, type="agent")
    ledger.append("brevet.candidate", {"title": "y"})
    _corrected(call)
    out = ingest(str(tmp_path / "chap.db"), workdir=tmp_path / ".brevet")
    assert out["overrides"] == 1 and out["uncertain"] == 0
    assert _overrides(tmp_path)[0].task_family == "write_email"
