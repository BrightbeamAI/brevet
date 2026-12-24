"""Workspaces for tests: an agent with something to learn, people who sign,
and a process that is killed at a chosen point."""

import multiprocessing
import os

import pytest
import yaml

import brevet
from brevet.approvals import (
    apply_if_ready,
    create_key,
    request_register_add,
    sign_request,
)
from brevet.models import AgentManifest
from brevet.workspace import read_manifest

QA = "human:qa@example.org"
GROUP = "mission_group:quality"
PASSPHRASE = "correct horse battery"


def minor(task, context):
    """An agent that rates everything as minor."""
    return "severity: minor"


def follows_rules(task, context):
    """An agent that rates a task as major once it is given a rule."""
    return "severity: major" if context.get("brevet", {}).get("rules") else "severity: minor"


def make(folder, target=minor, *, files=None, **manifest):
    """A wrapped agent whose manifest and workspace are in ``folder``. ``files``
    are harness files to write, by name."""
    folder.mkdir(parents=True, exist_ok=True)
    data = {"agent": "triage", "version": "0.1.0", "identity_policy": {"owner": QA}}
    if files:
        data["bindings"] = {"harness_files": sorted({n.split("/")[0] + "/" for n in files})}
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
    for key, value in manifest.items():
        data[key] = {**data.get(key, {}), **value} if isinstance(value, dict) else value
    (folder / "agent.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    return brevet.wrap(target, manifest=folder / "agent.yaml", workdir=folder / ".brevet")


def learn(agent, n=4, *, promote=True, tag="vibration"):
    """Correct ``n`` drafts the same way, dream, and promote what comes of it.
    Returns the id of the rule."""
    for i in range(n):
        done = agent.run(f"pump {i} vibration", task_family="triage")
        agent.record_final(done.task_id, "severity: major", participant=QA,
                           rationale="seal wear", tags=[tag])
    agent.dream()
    waiting = agent.dawn()
    rule = next(c for c in waiting if c.kind.value == "prompt_rule")
    if promote:
        for cap in waiting:
            agent.dawn(decide=(cap.capability_id, "promote"), approver=QA)
    return rule.capability_id


def attest(agent, version="0.2.0", channel="trial", approver=QA):
    return agent.release(to_version=version, channel=channel, approver=approver,
                         delta_in=0.1, delta_out=0.0)


def approver(agent, identity, groups=None, signers=(), folder="keys"):
    """Register a person as an approver, signed for by ``signers``."""
    key = create_key(identity, PASSPHRASE, agent.workdir.parent / folder)
    asked = request_register_add(agent.workdir, key, groups)
    out = signed(agent, asked, *signers)
    return key, out


def signed(agent, request, *keys):
    for key in keys:
        sign_request(agent.workdir, request["request_id"], key)
    return apply_if_ready(agent.workdir, request["request_id"])


def manifest_of(agent) -> AgentManifest:
    return read_manifest(agent.workdir.parent / "agent.yaml")


def killed(work, *, before=None, after=None):
    """Run ``work()`` in a process that dies at the append of an envelope of a
    kind, before it is written or right after it."""
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("needs a process that can be forked")

    def child():
        from brevet.ledger import Ledger
        append = Ledger.append

        def dies(self, kind, body, **options):
            if kind == before:
                os._exit(137)
            out = append(self, kind, body, **options)
            if kind == after:
                os._exit(137)
            return out
        Ledger.append = dies
        work()
        os._exit(0)
    process = multiprocessing.get_context("fork").Process(target=child)
    process.start()
    process.join()
    assert process.exitcode == 137
