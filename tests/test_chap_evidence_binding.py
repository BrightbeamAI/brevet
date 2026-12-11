"""Binding each CHAP task.create to the task it made.

CHAP's audit log does not record the id a task.create returned, so ingest
binds a create to the next task-scoped call (FIFO). That misfiles a verdict
when tasks are completed out of order, and Brevet's own anchor records (which
are created and never completed) shift every later binding. These tests pin
the exact binding paths and the anchor exclusion."""

import json

from brevet.chap_evidence import ingest
from brevet.ledger import Ledger

GENESIS = "sha256:" + "0" * 64
WS = "wsp_bind"
HUMAN = "human:a@b.com"
AGENT = "agent:claude"


def _entry(seq, method, params, **extra):
    return {"seq": seq, "arrived": f"2026-08-13T16:00:{seq:02d}.000Z",
            "envelope": {"jsonrpc": "2.0", "id": f"rpc-{seq}", "method": method,
                         "params": {"workspace": WS, **params}},
            "prev_hash": GENESIS if seq == 0 else f"sha256:{seq:064x}", **extra}


def _out_of_order(extra_create_fields=None):
    """Two tasks of different kinds, completed and decided in the reverse
    order of their creation."""
    x = extra_create_fields or {}
    return [
        _entry(0, "workspace.create", {"profiles": ["core/1.0"]}),
        _entry(1, "participant.join", {"from": HUMAN, "type": "human"}),
        _entry(2, "task.create", {"from": HUMAN, "kind": "write_email",
                                  "input": {"request": "Email to Sam"}}, **x.get(2, {})),
        _entry(3, "task.create", {"from": HUMAN, "kind": "write_report",
                                  "input": {"request": "Weekly report"}}, **x.get(3, {})),
        _entry(4, "task.complete", {"from": AGENT, "task_id": "tsk_report",
                                    "output": {"text": "Report draft"}}),
        _entry(5, "decide.reject", {"from": HUMAN, "task_id": "tsk_report",
                                    "comment": "Lead with escalations"}),
        _entry(6, "task.complete", {"from": AGENT, "task_id": "tsk_email",
                                    "output": {"text": "Email draft"}}),
        _entry(7, "decide.reject", {"from": HUMAN, "task_id": "tsk_email",
                                    "comment": "Too casual"}),
    ]


def _sink(tmp_path, entries):
    path = tmp_path / f"audit-{WS}.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path


def _filed(tmp_path):
    """Each imported verdict's family and draft, by its CHAP task."""
    ledger = Ledger(tmp_path / ".brevet" / "ledger.jsonl")
    tasks = {e["envelope_id"]: e["body"] for e in ledger.read("brevet.task")}
    out = {}
    for ov in ledger.read("brevet.override"):
        task = tasks[ov["body"]["task_id"]]
        out[task["chap_task_id"]] = (ov["body"]["task_family"], json.loads(ov["body"]["draft"])["text"])
    return out


def test_fifo_misfiles_out_of_order_tasks_without_ids(tmp_path):
    # Documents the limitation the exact paths below remove.
    ingest(str(_sink(tmp_path, _out_of_order())), workdir=tmp_path / ".brevet")
    filed = _filed(tmp_path)
    assert filed["tsk_report"][0] == "write_email"


def test_create_ids_bind_each_create_to_its_task(tmp_path):
    ingest(str(_sink(tmp_path, _out_of_order())), workdir=tmp_path / ".brevet",
           create_ids={WS: {2: "tsk_email", 3: "tsk_report"}})
    assert _filed(tmp_path) == {"tsk_report": ("write_report", "Report draft"),
                                "tsk_email": ("write_email", "Email draft")}


def test_an_entry_that_records_its_task_id_binds_exactly(tmp_path):
    ids = {2: {"outcome": {"status": "accepted", "task_id": "tsk_email"}},
           3: {"outcome": {"status": "accepted", "task_id": "tsk_report"}}}
    ingest(str(_sink(tmp_path, _out_of_order(ids))), workdir=tmp_path / ".brevet")
    assert _filed(tmp_path)["tsk_report"] == ("write_report", "Report draft")


def test_brevets_own_anchor_records_do_not_shift_bindings(tmp_path):
    entries = [
        _entry(0, "workspace.create", {"profiles": ["core/1.0"]}),
        _entry(1, "participant.join", {"from": HUMAN, "type": "human"}),
        _entry(2, "task.create", {"from": "agent:brevet_runtime", "kind": "brevet.anchor",
                                  "input": {"kind": "brevet.anchor", "count": 3},
                                  "assignee": "agent:brevet_runtime"}),
        _entry(3, "task.create", {"from": HUMAN, "kind": "write_email",
                                  "input": {"request": "Email to Sam"}}),
        _entry(4, "task.complete", {"from": AGENT, "task_id": "tsk_email",
                                    "output": {"text": "Email draft"}}),
        _entry(5, "decide.reject", {"from": HUMAN, "task_id": "tsk_email",
                                    "comment": "Too casual"}),
    ]
    ingest(str(_sink(tmp_path, entries)), workdir=tmp_path / ".brevet")
    assert _filed(tmp_path) == {"tsk_email": ("write_email", "Email draft")}
