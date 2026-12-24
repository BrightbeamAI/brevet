"""Releases: published whole or finished later, numbered once, and rolled back
to exactly what was shipped."""

import json
import os
import stat
import threading

import pytest
import yaml

import brevet
from brevet import releases
from brevet.benchmark import profile
from brevet.canonical import Signer
from brevet.lifecycle import release
from brevet.models import AgentManifest, CapabilityObject, Provenance
from brevet.replay import Replay
from brevet.serving import active_rules
from brevet.workdir import write_atomic
from brevet.workspace import NotNow, read_manifest, unknown_settings
from tests.support import GROUP, QA, attest, follows_rules, killed, learn, make, manifest_of


def active(agent):
    return active_rules(agent.workdir, agent.manifest_path)


# ------------------------------------------------------------- publishing

@pytest.mark.parametrize("reader", ["session", "agent"])
def test_a_release_cut_off_before_its_files_is_finished_by_the_next_reader(tmp_path, reader):
    agent = make(tmp_path)
    learn(agent)
    attest(agent)
    killed(lambda: attest(agent, "0.3.0"), after="brevet.release")
    assert manifest_of(agent).version == "0.2.0"
    if reader == "session":
        assert active(agent)["agent_version"] == "0.3.0"
    else:
        agent.run("the next task")
        assert agent.manifest.version == "0.3.0"
    assert manifest_of(agent).version == "0.3.0"
    assert not (agent.workdir / "publishing.json").exists()


def test_a_release_that_was_never_recorded_leaves_nothing(tmp_path):
    agent = make(tmp_path)
    attest(agent)
    before = agent.manifest_path.read_text()
    killed(lambda: attest(agent, "0.3.0"), before="brevet.release")
    assert active(agent)["agent_version"] == "0.2.0"
    assert agent.manifest_path.read_text() == before
    attest(agent, "0.3.0")   # and the version is still free


def test_an_edit_made_after_the_cut_is_not_overwritten(tmp_path):
    agent = make(tmp_path)
    killed(lambda: attest(agent), after="brevet.release")
    edited = agent.manifest_path.read_text() + "description: mine\n"
    agent.manifest_path.write_text(edited)
    assert "error" in active(agent)
    assert agent.manifest_path.read_text() == edited


def test_nothing_is_released_when_the_files_cannot_be_written(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root writes anywhere")
    agent = make(tmp_path / "project")
    (tmp_path / "project").chmod(0o555)
    try:
        with pytest.raises(NotNow, match="is not writable"):
            attest(agent)
    finally:
        (tmp_path / "project").chmod(0o755)
    assert list(agent.ledger.read("brevet.release")) == []


def test_an_agent_keeps_working_while_another_process_releases(tmp_path, monkeypatch):
    """The chain named the new release a moment before its files arrived, and an
    anchor on the network made that moment long."""
    agent = make(tmp_path)
    attest(agent)
    other = brevet.wrap(agent.adapter.target, manifest=agent.manifest_path, workdir=agent.workdir)
    recorded, go_on = threading.Event(), threading.Event()
    write = releases._write

    def slow(workdir, plan):
        recorded.set()
        go_on.wait(5)
        write(workdir, plan)
    monkeypatch.setattr(releases, "_write", slow)
    releasing = threading.Thread(target=lambda: attest(other, "0.3.0"))
    releasing.start()
    assert recorded.wait(5)
    threading.Timer(0.3, go_on.set).start()
    agent.run("meanwhile")
    releasing.join()
    assert agent.manifest.version == "0.3.0"


def test_a_failed_release_leaves_the_running_agent_as_it_was(tmp_path, monkeypatch):
    agent = make(tmp_path)
    attest(agent)
    data = yaml.safe_load(agent.manifest_path.read_text())
    agent.manifest_path.write_text(yaml.safe_dump({**data, "description": "a draft"}))
    with pytest.raises(ValueError, match="conservative gate"):
        agent.release(to_version="0.3.0", channel="trial", approver=QA)
    append = agent.ledger.append
    monkeypatch.setattr(agent.ledger, "append", lambda kind, *a, **k: (_ for _ in ()).throw(
        OSError(28, "No space left on device")) if kind == "brevet.release" else append(kind, *a, **k))
    with pytest.raises(OSError, match="No space left"):
        attest(agent, "0.3.0")
    monkeypatch.undo()
    agent.run("still 0.2.0")
    assert agent.manifest.version == "0.2.0"
    assert attest(agent, "0.3.0").to_version == "0.3.0"


# ------------------------------------------------------------- the manifest

def test_a_release_keeps_the_comments_and_notes_of_agent_yaml(tmp_path):
    agent = make(tmp_path)
    text = ("# QA owns this file\nagent: triage   # the pump line\nversion: 0.1.0\n"
            f"identity_policy:\n  owner: {QA}\n  reviewed: 2026-10-01\n\nx-notes: call QA first\n")
    agent.manifest_path.write_text(text)
    agent.manifest_path.chmod(0o600)
    attest(agent)
    after = agent.manifest_path.read_text()
    for line in ("# QA owns this file", "agent: triage   # the pump line", "x-notes: call QA first"):
        assert line in after
    assert stat.S_IMODE(agent.manifest_path.stat().st_mode) == 0o600
    released = manifest_of(agent)
    assert (released.version, released.identity_policy["reviewed"]) == ("0.2.0", "2026-10-01")
    assert active(agent)["signature"] == "verified"


def test_a_linked_manifest_stays_a_link(tmp_path):
    agent = make(tmp_path)
    real = tmp_path / "repo" / "agent.yaml"
    real.parent.mkdir()
    agent.manifest_path.rename(real)
    agent.manifest_path.symlink_to(real)
    attest(agent)
    assert agent.manifest_path.is_symlink() and read_manifest(real).version == "0.2.0"


def test_settings_brevet_does_not_know_are_named(tmp_path):
    agent = make(tmp_path)
    with agent.manifest_path.open("a") as f:
        f.write("harness_files: [prompts/]\nx-mine: 1\n")
    assert unknown_settings(agent.manifest_path) == ["harness_files"]
    with pytest.warns(UserWarning, match="have no effect: harness_files"):
        attest(agent)


def test_atomic_writes_keep_the_mode(tmp_path):
    path = tmp_path / "f"
    path.write_text("one")
    path.chmod(0o640)
    write_atomic(path, "two")
    assert path.read_text() == "two" and stat.S_IMODE(path.stat().st_mode) == 0o640
    assert [p.name for p in tmp_path.iterdir()] == ["f"]


def test_a_signing_key_is_written_whole(tmp_path):
    key = tmp_path / "keys" / "k.pem"
    signer = Signer(key)
    signer.sign({})
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and [p.name for p in key.parent.iterdir()] \
        == ["k.pem"]
    key.write_bytes(b"")
    with pytest.raises(RuntimeError, match="cannot be read"):
        Signer(key).sign({})


# ------------------------------------------------------------- numbers and names

def test_a_version_is_used_once_whatever_agent_yaml_says(tmp_path):
    agent = make(tmp_path)
    attest(agent)
    older = agent.manifest_path.read_text()
    attest(agent, "0.3.0")
    agent.manifest_path.write_text(older)   # git checkout agent.yaml
    with pytest.raises(ValueError, match="higher than 0.3.0, the newest release"):
        attest(agent, "0.3.0")
    assert attest(agent, "0.4.0").from_version == "0.3.0"


def test_the_release_from_before_a_rename_does_not_run_again(tmp_path):
    agent = make(tmp_path)
    attest(agent)
    old = {p: (tmp_path / p).read_text() for p in ("agent.yaml", "capabilities.lock")}
    text = old["agent.yaml"].replace("agent: triage", "agent: triage_v2", 1)
    agent.manifest_path.write_text(text)
    renamed = brevet.wrap(agent.adapter.target, manifest=agent.manifest_path, workdir=agent.workdir)
    record = attest(renamed, "0.3.0")
    assert (record.agent, record.renamed_from) == ("triage_v2", "triage")
    renamed.run("under its new name")
    for name, content in old.items():
        (tmp_path / name).write_text(content)
    assert "does not match" in active(agent)["error"]
    with pytest.raises(PermissionError, match="latest release is 0.3.0"):
        brevet.wrap(agent.adapter.target, manifest=agent.manifest_path,
                    workdir=agent.workdir).run("the old one")


def test_a_renamed_agent_rolls_back_to_its_earlier_name(tmp_path):
    agent = make(tmp_path)
    attest(agent)
    agent.manifest_path.write_text(
        agent.manifest_path.read_text().replace("agent: triage", "agent: triage_v2", 1))
    renamed = brevet.wrap(agent.adapter.target, manifest=agent.manifest_path, workdir=agent.workdir)
    attest(renamed, "0.3.0")
    record = renamed.rollback("0.2.0", approver=QA)
    assert (record.agent, record.to_version, record.renamed_from) == ("triage", "0.3.1", "triage_v2")
    renamed.run("as triage again")


# ------------------------------------------------------------- the lock

def test_a_missing_lock_does_not_read_as_no_release(tmp_path):
    from typer.testing import CliRunner

    from brevet.cli import app
    agent = make(tmp_path)
    attest(agent)
    (tmp_path / "capabilities.lock").unlink()
    args = ["--workdir", str(agent.workdir)]
    assert "agent" in json.loads(CliRunner().invoke(app, ["benchmark", *args]).output)
    out = CliRunner().invoke(app, ["release", *args, "--to-version", "0.3.0", "--channel", "trial",
                                   "--approver", QA, "--delta-in", "0.1", "--delta-out", "0"])
    assert out.exit_code == 0, out.output

    def changed(task, context):
        return "never released"
    with pytest.raises(PermissionError, match="agent:code"):   # the agent is still locked
        brevet.wrap(changed, manifest=agent.manifest_path, workdir=agent.workdir).run("x")


def test_a_release_needs_the_lock_of_the_one_before(tmp_path):
    from brevet.releases import harness_without_agent
    agent = make(tmp_path)
    attest(agent)
    (tmp_path / "capabilities.lock").unlink()
    (agent.workdir / "releases" / "0.2.0.json").unlink()
    with pytest.raises(NotNow, match="is missing or was changed"):
        harness_without_agent(agent.workdir, agent.manifest_path, manifest_of(agent),
                              Replay(agent.ledger.read()))


# ------------------------------------------------------------- measured releases

def test_a_baseline_counts_once(tmp_path):
    """The 'before' run of an earlier release gave the next one the same
    improvement again."""
    agent = make(tmp_path, follows_rules)
    learn(agent)
    before = agent.evaluate(baseline=True)
    agent.release(to_version="0.2.0", channel="trial", approver=QA, evals=(before, agent.evaluate()))
    again = agent.evaluate()
    for hide_the_lock in (False, True):
        if hide_the_lock:
            (tmp_path / "capabilities.lock").unlink()
        with pytest.raises(ValueError, match="did not evaluate the current release, 0.2.0"):
            agent.release(to_version="0.3.0", channel="production", approver=QA,
                          evals=(before, again))
    assert profile(agent.ledger, agent.store)["delta_perf"] == 1.0


def test_a_baseline_runs_with_the_released_manifest(tmp_path):
    """An edit that keeps the rules away made the current release look worse
    than it is."""
    agent = make(tmp_path, follows_rules)
    learn(agent)
    agent.release(to_version="0.2.0", channel="trial", approver=QA,
                  evals=(agent.evaluate(baseline=True), agent.evaluate()))
    released = agent.manifest_path.read_text()
    agent.manifest_path.write_text(yaml.safe_dump(
        {**yaml.safe_load(released), "runtime_safety": {"serve_rules": "none"}}))
    edited = brevet.wrap(follows_rules, manifest=agent.manifest_path, workdir=agent.workdir)
    assert edited.evaluate(baseline=True)["held_in_pass_rate"] == 1.0
    assert edited.evaluate()["held_in_pass_rate"] == 0.0   # agent.yaml as it is on disk


# ------------------------------------------------------------- rollback

def test_a_rollback_brings_back_the_layer_and_conditions_of_that_release(tmp_path):
    agent = make(tmp_path)
    rule = learn(agent, promote=False)
    cap = agent.store.all()[rule]
    cap.conditions.role = "engineer"
    agent.store.add(cap)
    agent.dawn(decide=(rule, "promote"), approver=QA)
    attest(agent)
    cap = agent.store.all()[rule]
    cap.conditions.role = None
    agent.store.add(cap)
    agent.dawn(decide=(rule, "promote"), approver=GROUP, to_layer="controlled")
    attest(agent, "0.3.0")
    assert active(agent)["active"][0]["authority_layer"] == "controlled"
    agent.rollback("0.2.0", approver=QA)
    (served,) = active(agent)["active"]
    assert served["authority_layer"] == "advisory" and served["approved_by"] == QA
    assert served["conditions"] == {"task_family": "triage", "role": "engineer"}
    # a later release ships the rule as it was promoted last
    attest(agent, "0.4.0")
    assert active(agent)["active"][0]["conditions"] == {"task_family": "triage"}


def test_a_rollback_keeps_a_demotion_made_since(tmp_path):
    agent = make(tmp_path)
    rule = learn(agent, promote=False)
    agent.dawn(decide=(rule, "promote"), approver=GROUP, to_layer="controlled")
    attest(agent)
    agent.dawn(decide=(rule, "promote"), approver=QA)   # advisory from now on
    attest(agent, "0.3.0")
    agent.rollback("0.2.0", approver=QA)
    assert active(agent)["active"][0]["authority_layer"] == "advisory"


def test_only_a_rollback_can_call_itself_one(tmp_path):
    agent = make(tmp_path)
    attest(agent, channel="shadow")
    learn(agent)
    manifest = manifest_of(agent)
    for restores, reason in (("9.9.9", "has no release 9.9.9"), ("0.2.0", "did not ship")):
        with pytest.raises(ValueError, match=reason):
            release(manifest, agent.store, agent.ledger, agent.signer, to_version="0.3.0",
                    channel="shadow", approver=QA, eval_summary={"source": "rollback"},
                    restores=restores)
    with pytest.raises(ValueError, match="shadow channel or a lower one"):
        release(manifest, agent.store, agent.ledger, agent.signer, to_version="0.3.0",
                channel="trial", approver=QA, eval_summary={"source": "rollback"},
                restores="0.2.0", entries=[])


def test_a_rollback_keeps_file_modes_and_unreleased_edits(tmp_path):
    agent = make(tmp_path, files={"hooks/pre.sh": "#!/bin/sh\necho 1\n", "prompts/a.md": "one"})
    script, prompt = tmp_path / "hooks" / "pre.sh", tmp_path / "prompts" / "a.md"
    script.chmod(0o755)
    attest(agent)
    script.write_text("#!/bin/sh\necho 2\n")
    prompt.write_text("two")
    attest(agent, "0.3.0")
    prompt.write_text("a day of work that no release holds")
    agent.rollback("0.2.0", approver=QA)
    assert prompt.read_text() == "one" and stat.S_IMODE(script.stat().st_mode) == 0o755
    kept = [p for p in (agent.workdir / "set-aside").rglob("*") if p.is_file()]
    assert [p.read_text() for p in kept] == ["a day of work that no release holds"]


def test_a_rollback_cut_off_after_it_was_recorded_is_finished(tmp_path):
    agent = make(tmp_path, files={"prompts/a.md": "one"})
    attest(agent)
    (tmp_path / "prompts" / "a.md").write_text("two")
    (tmp_path / "prompts" / "new.md").write_text("added")
    attest(agent, "0.3.0")
    back = lambda: agent.rollback("0.2.0", approver=QA, remove_added=True)
    killed(back, before="brevet.release")
    assert (tmp_path / "prompts" / "new.md").exists()   # nothing moved yet
    killed(back, after="brevet.release")
    agent.run("the next task finishes it")
    assert (tmp_path / "prompts" / "a.md").read_text() == "one"
    assert not (tmp_path / "prompts" / "new.md").exists()
    assert agent.manifest.version == "0.3.1"


def test_a_home_reached_through_a_link_can_be_rolled_back(tmp_path, monkeypatch):
    (tmp_path / "disk" / "me" / "skills").mkdir(parents=True)
    (tmp_path / "home").symlink_to(tmp_path / "disk" / "me", target_is_directory=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    skill = tmp_path / "home" / "skills" / "a.md"
    skill.write_text("one")
    agent = make(tmp_path / "project", bindings={"harness_files": ["~/skills/"]})
    attest(agent)
    skill.write_text("two")
    attest(agent, "0.3.0")
    agent.rollback("0.2.0", approver=QA)
    assert skill.read_text() == "one"


# ------------------------------------------------------------- the profile

def test_how_a_capability_was_captured_is_no_evidence(tmp_path):
    agent = make(tmp_path)
    cap = CapabilityObject(title="t", kind="prompt_rule", content="x",
                           provenance=Provenance(capture_method="typed in by hand")).seal()
    agent.store.add(cap)
    agent.dawn(decide=(cap.capability_id, "promote"), approver=QA)
    attest(agent)
    assert profile(agent.ledger, agent.store)["lineage"]["evidence"] == 0


def test_the_profile_judges_a_release_by_what_was_decided_then(tmp_path):
    agent = make(tmp_path)
    rule = learn(agent)
    attest(agent)
    before = profile(agent.ledger, agent.store)["lineage"]
    agent.dawn(decide=(rule, "hold"), approver=QA)
    assert profile(agent.ledger, agent.store)["lineage"] == before
    agent.recall(rule, reason="x", issued_by=QA)
    agent.ledger.append("brevet.task", {"agent": "other", "task": "t", "served_rules": [rule]})
    assert profile(agent.ledger, agent.store)["recall"]["continued_use_detected"] == 1
    ours = profile(agent.ledger, agent.store, agent="triage")
    assert ours["recall"]["continued_use_detected"] == 0


def test_agents_that_share_a_workspace_keep_their_own_archives(tmp_path):
    one, two = make(tmp_path / "one"), tmp_path / "two" / "agent.yaml"
    two.parent.mkdir()
    two.write_text(yaml.safe_dump(AgentManifest(agent="billing").model_dump()))
    other = brevet.wrap(one.adapter.target, manifest=two, workdir=one.workdir)
    attest(one)
    attest(other)
    for agent in (one, other):
        (agent.manifest_path.parent / "capabilities.lock").unlink()
        agent.run("the lock comes back from the archive")
