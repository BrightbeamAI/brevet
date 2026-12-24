"""Every model round-trips through its published JSON Schema."""

import json
from pathlib import Path

import pytest

jsonschema = pytest.importorskip("jsonschema")

SCHEMAS = Path(__file__).resolve().parents[1] / "schemas"


def _validate(schema_file: str, instance: dict) -> None:
    schema = json.loads((SCHEMAS / schema_file).read_text())
    jsonschema.Draft202012Validator(schema).validate(instance)


def test_capability_object_schema():
    from brevet.delta import mine
    from brevet.models import OverrideRecord
    ovr = [OverrideRecord(task_id=f"t{i}", intent_preserved=False, draft="a", final="b",
                          tags=["x"], task_family="f") for i in range(3)]
    cap = mine(ovr)[0]
    _validate("capability_object.schema.json", json.loads(cap.model_dump_json()))


def test_agent_manifest_schema():
    from brevet.models import AgentManifest
    m = AgentManifest(
        agent="demo_agent", version="0.1.0",
        identity_policy={"agent_id": "demo_agent", "owner": "human:o@x.com"},
        prompt_architecture={}, bindings={},
        cognitive_core={"model_policy": {"local_default": "ollama:gemma4:12b"}},
        runtime_safety={"loop": {"policy": "react"},
                        "evidence": {"ledger": "file:./ledger.jsonl"}},
    )
    _validate("agent_manifest.schema.json", json.loads(m.model_dump_json()))


def test_lock_release_recall_schemas(tmp_path):
    from brevet.canonical import Signer
    from brevet.delta import mine
    from brevet.ledger import Ledger
    from brevet.lifecycle import CapabilityStore, dawn_decide, recall, release
    from brevet.models import (
        AgentManifest,
        AuthorityLayer,
        OverrideRecord,
        ReleaseChannel,
        ReleaseRecord,
    )

    store, led = CapabilityStore(tmp_path / "c.jsonl"), Ledger(tmp_path / "l.jsonl")
    cand = mine([OverrideRecord(task_id=f"t{i}", intent_preserved=False, draft="a",
                                final="b", tags=["x"], task_family="f") for i in range(3)])[0]
    store.add(cand)
    dawn_decide(store, led, cand.capability_id, "promote", approver="mission_group:rft",
                to_layer=AuthorityLayer.advisory)
    _manifest, lock, record = release(
        AgentManifest(agent="demo_agent",
                      identity_policy={"agent_id": "demo_agent", "owner": "h"},
                      cognitive_core={"model_policy": {"local_default": "ollama:gemma4:12b"}},
                      prompt_architecture={}, bindings={},
                      runtime_safety={"loop": {"policy": "react"},
                                      "evidence": {"ledger": "file:./l.jsonl"}}),
        store, led, Signer(tmp_path / "k.pem"),
        to_version="0.2.0", channel=ReleaseChannel.shadow, approver="mission_group:rft")
    _validate("capabilities_lock.schema.json", json.loads(lock.model_dump_json()))
    _validate("release_record.schema.json", json.loads(record.model_dump_json()))
    notice = recall(store, led, cand.capability_id, reason="r", reason_class="stale",
                    severity="low", issued_by="mission_group:rft",
                    releases=[ReleaseRecord(**e["body"]) for e in led.read("brevet.release")])
    _validate("recall_notice.schema.json", json.loads(notice.model_dump_json()))


def test_what_a_workspace_writes_follows_the_schemas(tmp_path, monkeypatch):
    """A lock with harness components, and records with approver signatures."""
    import yaml

    import brevet
    from brevet import cli
    from brevet.approvals import request_promotion, request_recall, request_release
    from tests.support import QA, approver, learn, make, manifest_of, signed

    agent = make(tmp_path / "a", files={"prompts/a.md": "one"},
                 runtime_safety={"evidence": {"ledger": "file:./ledger.jsonl"}},
                 prompt_architecture={"refusal_triggers": []},
                 cognitive_core={"model_policy": {"local_default": "ollama:gemma4:12b"}},
                 **{"identity_policy": {"agent_id": "triage", "owner": QA,
                                        "mission_group": ["mission_group:quality"]},
                    "x-note": "kept by the owner"})
    key, _ = approver(agent, QA)
    rule = learn(agent, promote=False)
    signed(agent, request_promotion(agent.workdir, agent.store, rule, "promote", approver=QA), key)
    signed(agent, request_release(
        agent.workdir, manifest_of(agent), agent.store, to_version="0.2.0", channel="trial",
        approver=QA, eval_summary={"delta_held_in": 0.1, "delta_held_out": 0.0},
        manifest_path=agent.manifest_path, harness=agent.harness_inventory()), key)
    signed(agent, request_recall(agent.workdir, agent.store, rule, reason="r", issued_by=QA), key)
    (release,) = [e["body"] for e in agent.ledger.read("brevet.release")]
    (recall,) = [e["body"] for e in agent.ledger.read("brevet.recall")]
    assert release["approval"] and recall["approval"]
    _validate("release_record.schema.json", release)
    _validate("recall_notice.schema.json", recall)
    lock = json.loads((tmp_path / "a" / "capabilities.lock").read_text())
    assert {c["scheme"] for c in lock["harness"]} == {2} and lock["resolved"][0]["promotion_ref"]
    _validate("capabilities_lock.schema.json", lock)

    # The manifests Brevet writes for you
    monkeypatch.setattr("sys.argv", ["brevet", "init", "--directory", str(tmp_path / "b"),
                                     "--owner", QA])
    with pytest.raises(SystemExit):
        cli.main()
    brevet.wrap(lambda task: "x", workdir=tmp_path / "c")
    for written in (tmp_path / "a" / "agent.yaml", tmp_path / "b" / "agent.yaml",
                    tmp_path / "c" / "agent.yaml"):
        manifest = yaml.safe_load(written.read_text())
        assert list(jsonschema.Draft202012Validator(json.loads(
            (SCHEMAS / "agent_manifest.schema.json").read_text())).iter_errors(manifest)) == []
