"""Binding each CHAP task.create to the task it made.

A task.create was sent before its task had an id. From 0.3.7 CHAP names the
task in the entry, under ``made``. In older logs the time inside each id shows
which create it belongs to, and a caller can pass the pairs it knows. Without
any of these a create is bound to the next task-scoped call, which files a
verdict under the wrong kind when tasks are completed out of order. Brevet's
own mirrored and anchored tasks never take part in the binding."""

import json
import time

from brevet.chap_evidence import ingest
from brevet.ledger import Ledger
from tests.chap_support import Calls, coordinator, link, write_log

WS = "wsp_bind"
HUMAN = "human:a@b.com"
AGENT = "agent:claude"


def _entry(seq, method, params, **extra):
    return {"seq": seq, "arrived": f"2026-08-13T16:00:{seq:02d}.000Z",
            "envelope": {"jsonrpc": "2.0", "id": f"rpc-{seq}", "method": method,
                         "params": {"workspace": WS, **params}}, **extra}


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
    return write_log(tmp_path / f"audit-{WS}.jsonl", link(entries))


def _filed(tmp_path):
    """Each imported verdict's family and draft, by its CHAP task."""
    ledger = Ledger(tmp_path / ".brevet" / "ledger.jsonl")
    tasks = {e["envelope_id"]: e["body"] for e in ledger.read("brevet.task")}
    out = {}
    for ov in ledger.read("brevet.override"):
        task = tasks[ov["body"]["task_id"]]
        out[task["chap_task_id"]] = (ov["body"]["task_family"], json.loads(ov["body"]["draft"])["text"])
    return out


def test_reviews_that_nothing_ties_to_their_task_are_counted_as_uncertain(tmp_path):
    # These ids hold no time, as a real CHAP id does, so the oldest create is taken.
    out = ingest(str(_sink(tmp_path, _out_of_order())), workdir=tmp_path / ".brevet")
    assert _filed(tmp_path)["tsk_report"][0] == "write_email"
    assert out["uncertain"] == 2


def test_create_ids_bind_each_create_to_its_task(tmp_path):
    ingest(str(_sink(tmp_path, _out_of_order())), workdir=tmp_path / ".brevet",
           create_ids={WS: {2: "tsk_email", 3: "tsk_report"}})
    assert _filed(tmp_path) == {"tsk_report": ("write_report", "Report draft"),
                                "tsk_email": ("write_email", "Email draft")}


def test_an_entry_that_records_its_task_id_binds_exactly(tmp_path):
    ids = {2: {"made": {"task_id": "tsk_email"}}, 3: {"made": {"task_id": "tsk_report"}}}
    out = ingest(str(_sink(tmp_path, _out_of_order(ids))), workdir=tmp_path / ".brevet")
    assert _filed(tmp_path) == {"tsk_report": ("write_report", "Report draft"),
                                "tsk_email": ("write_email", "Email draft")}
    assert out["uncertain"] == 0


def test_the_times_in_an_older_log_settle_which_create_made_which_task(tmp_path):
    """A coordinator from before ``made``: its ids and entries hold the times."""
    log = tmp_path / f"audit-{WS}.jsonl"

    def keep(workspace, entry):   # an on_audit listener, as a launcher writes the sink
        data = {k: v for k, v in entry.to_dict().items() if k != "made"}
        with log.open("a") as f:
            f.write(json.dumps(data) + "\n")
    call = Calls(coordinator(on_audit=keep), WS)
    call("workspace.create")
    call("participant.join", HUMAN, type="human")
    call("participant.join", AGENT, type="agent")
    made = []
    for kind in ("write_email", "write_report", "write_slide"):
        made.append(call("task.create", HUMAN, kind=kind, assignee=AGENT,
                         input={"request": kind})["task_id"])
        time.sleep(0.005)
    for task in reversed(made):
        call("task.complete", AGENT, task_id=task, output={"text": task})
        call("review.request", AGENT, task_id=task, to=HUMAN, artefact={"text": task})
        call("decide.reject", HUMAN, task_id=task, comment="again")
    out = ingest(str(log), workdir=tmp_path / ".brevet")
    assert out["chain"] == "verified" and out["uncertain"] == 0
    assert {t: f for t, (f, _) in _filed(tmp_path).items()} == dict(
        zip(made, ("write_email", "write_report", "write_slide")))


def test_a_task_escalated_into_a_new_one_keeps_its_kind(tmp_path):
    other = "human:b@b.com"
    call = Calls(coordinator(), WS)
    call("workspace.create")
    call("participant.join", HUMAN, type="human")
    call("participant.join", other, type="human")
    call("participant.join", AGENT, type="agent")
    first = call("task.create", HUMAN, kind="write_email", assignee=AGENT,
                 input={"request": "Email to Sam"})["task_id"]
    time.sleep(0.005)
    call("task.create", HUMAN, kind="write_report", assignee=AGENT, input={})
    time.sleep(0.005)
    task = call("escalate.raise", HUMAN, original_task_id=first, reason="needs an expert",
                new_task={"assignee": AGENT})["new_task_id"]
    call("task.complete", AGENT, task_id=task, output={"text": "Email draft"})
    call("review.request", AGENT, task_id=task, to=HUMAN, artefact={"text": "Email draft"})
    call("decide.reject", HUMAN, task_id=task, comment="Too casual")
    entries = call("audit.read")["entries"]
    ingest(str(write_log(tmp_path / f"audit-{WS}.jsonl", entries)), workdir=tmp_path / ".brevet")
    assert _filed(tmp_path) == {task: ("write_email", "Email draft")}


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
