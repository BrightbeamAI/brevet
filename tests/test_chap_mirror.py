"""The CHAP mirror and the CHAP anchors, against real coordinators."""

import json
import sqlite3

import pytest
import yaml

import brevet
from brevet import anchor as anchors
from brevet import chap_client
from brevet.chap_bridge import (
    CHAPDispatcher,
    EmbeddedCHAPDispatcher,
    mirror_state,
)
from brevet.chap_client import PARTICIPANT, chap_value, original_value
from brevet.ledger import Ledger
from tests.chap_support import desk


@pytest.fixture(autouse=True)
def _forget_unreachable():
    chap_client._down.clear()
    yield
    chap_client._down.clear()


def _mirrored(coord, workspace):
    """The mirrored envelopes on a CHAP log, oldest first."""
    answer = coord.dispatch({"jsonrpc": "2.0", "id": 1, "method": "audit.read",
                             "params": {"workspace": workspace, "from": PARTICIPANT}})
    entries = answer["result"]["entries"]
    done = [e["envelope"]["params"]["task_id"] for e in entries
            if (e.get("envelope") or {}).get("method") == "task.complete"]
    creates = [e["envelope"]["params"] for e in entries
               if (e.get("envelope") or {}).get("method") == "task.create"]
    assert len(done) == len(creates)
    return [(c["kind"], c["input"]) for c in creates]


def test_every_envelope_reaches_the_mirror_decimals_included(tmp_path):
    d = EmbeddedCHAPDispatcher("wsp_mirror", tmp_path / "chap.db")
    ledger = Ledger(tmp_path / "ledger.jsonl", dispatcher=d, anchoring=False)
    body = {"delta_held_in": 0.5, "delta_held_out": 0.0, "a/b": {"runs": [0.25, 3]}}
    ledger.append("brevet.release", body)
    ledger.append("brevet.eval_run", {"held_in_pass_rate": 1 / 3})
    records = _mirrored(d.coordinator, "wsp_mirror")
    assert [k for k, _ in records] == ["brevet.release", "brevet.eval_run"]
    first = records[0][1]
    assert first["body"]["delta_held_in"] == "0.5"
    assert first["decimals"] == ["/delta_held_in", "/a~1b/runs/0"]
    assert original_value(first["body"], first["decimals"]) == body
    assert first["chain_hash"] == next(ledger.read())["chain_hash"]
    assert mirror_state(tmp_path)["waiting"] == 0


def test_chap_value_round_trips():
    for value in (0.1, {"x": [1.5, {"y/z~": 2.25}], "n": 2**60, "s": "0.5", "b": True}, [1.0]):
        changed, where = chap_value(value)
        assert original_value(changed, where) == value


def test_a_record_chap_would_refuse_for_its_size_is_mirrored_by_digest(tmp_path):
    d = EmbeddedCHAPDispatcher("wsp_mirror", tmp_path / "chap.db")
    Ledger(tmp_path / "ledger.jsonl", dispatcher=d, anchoring=False).append(
        "brevet.artefact", {"output": "x" * 1_200_000})
    (_, record), = _mirrored(d.coordinator, "wsp_mirror")
    assert record["body"]["kept_locally"] is True and record["body"]["bytes"] > 1_200_000


def test_envelopes_wait_in_order_while_the_coordinator_is_away(tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl", anchoring=False,
                    dispatcher=CHAPDispatcher("http://127.0.0.1:9", "wsp_desk",
                                              tmp_path / "chap_outbox.jsonl"))
    for i in range(3):
        ledger.append("brevet.task", {"i": i})
    state = mirror_state(tmp_path)
    assert state["waiting"] == 3 and "127.0.0.1:9 did not answer" in state["problem"]
    with desk(tmp_path) as (url, coord):
        ledger.dispatcher = CHAPDispatcher(url, "wsp_desk", tmp_path / "chap_outbox.jsonl")
        ledger.append("brevet.task", {"i": 3})
        assert [r["body"]["i"] for _, r in _mirrored(coord, "wsp_desk")] == [0, 1, 2, 3]
    state = mirror_state(tmp_path)
    assert state["waiting"] == 0 and state["problem"] is None


def test_a_retry_after_a_lost_answer_makes_no_second_task(tmp_path):
    with desk(tmp_path) as (url, coord):
        d = CHAPDispatcher(url, "wsp_desk", tmp_path / "chap_outbox.jsonl")
        envelope = {"kind": "brevet.task", "envelope_id": "env_1", "body": {"a": 1},
                    "chain_hash": "sha256:" + "1" * 64}
        assert d.dispatch(envelope)
        assert d.dispatch(envelope)   # as if the first answer never arrived
        assert len(_mirrored(coord, "wsp_desk")) == 1


def test_the_mirror_and_the_anchors_sign_where_a_workspace_requires_it(tmp_path):
    with desk(tmp_path, signatures=True) as (url, _):
        d = CHAPDispatcher(url, "wsp_desk", tmp_path / "chap_outbox.jsonl")
        assert d.dispatch({"kind": "brevet.task", "body": {"a": 1}, "chain_hash": "sha256:01"}), \
            mirror_state(tmp_path)["problem"]
        t = anchors.target(f"chap:wsp_desk@{url}", tmp_path)
        record = {"workspace": "ws_1", "count": 1, "chain_hash": "sha256:02"}
        assert t.write(record) and t.write(record)   # the second is the same anchor
        assert [r["count"] for r in t.read("ws_1")] == [1]
        assert next((tmp_path / "keys").glob("agent_brevet_runtime*")).stat().st_mode & 0o77 == 0


def test_a_server_that_does_not_admit_brevet_says_so(tmp_path):
    with desk(tmp_path, agent="agent:assistant") as (url, _):
        d = CHAPDispatcher(url, "wsp_desk", tmp_path / "chap_outbox.jsonl")
        assert not d.dispatch({"kind": "brevet.task", "body": {}, "chain_hash": "sha256:01"})
        assert "agent:brevet_runtime is not a member" in mirror_state(tmp_path)["problem"]
        assert mirror_state(tmp_path)["waiting"] == 1


def test_a_url_that_is_no_chap_endpoint_is_named(tmp_path):
    with desk(tmp_path) as (url, _):
        d = CHAPDispatcher(url.removesuffix("/chap"), "wsp_desk", tmp_path / "chap_outbox.jsonl")
        assert not d.dispatch({"kind": "brevet.task", "body": {}, "chain_hash": "sha256:01"})
        problem = mirror_state(tmp_path)["problem"]
        assert "HTTP 40" in problem or "ends in /chap" in problem


def test_a_damaged_mirror_store_never_stops_the_local_chain(tmp_path):
    pytest.importorskip("chap_coordinator")
    manifest = tmp_path / "agent.yaml"
    manifest.write_text(yaml.safe_dump({"agent": "a", "runtime_safety": {
        "evidence": {"ledger": "chap:wsp_mirror"}}}))
    agent = brevet.wrap(lambda task: "ok", manifest=manifest, workdir=tmp_path / ".brevet")
    agent.run("one")
    db = sqlite3.connect(tmp_path / ".brevet" / "chap.db")
    tables = [r[0] for r in db.execute("select name from sqlite_master where type='table'")]
    db.execute(f"update {'chap_meta' if 'chap_meta' in tables else 'chap_workspaces'} "
               f"set data = '{{broken'")
    db.commit()
    db.close()
    fresh = brevet.wrap(lambda task: "ok", manifest=manifest, workdir=tmp_path / ".brevet")
    assert fresh.run("two").output == "ok"
    assert fresh.verify()[0]
    state = mirror_state(tmp_path / ".brevet", fresh.manifest)
    assert state["mirror"] == "chap:wsp_mirror"
    waiting = [json.loads(x)["kind"] for x in
               (tmp_path / ".brevet" / "chap_outbox.jsonl").read_text().splitlines()] \
        if state["waiting"] else []
    # 0.2.8 starts such a store empty; later releases refuse it, and the envelopes wait
    assert waiting in ([], ["brevet.task", "brevet.artefact"])
