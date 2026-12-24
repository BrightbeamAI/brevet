"""Brevet's front doors: the MCP server, the command line, and the example that
connects Claude."""

import asyncio
import json
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import brevet
from brevet import cli
from brevet.approvals import (
    PendingRequests,
    create_key,
    hex_to_ssh,
    load_key,
    local_identities,
    use_ssh_key,
)
from brevet.canonical import Signer
from brevet.ledger import Ledger
from brevet.lifecycle import CapabilityStore
from tests.chap_support import desk
from tests.support import GROUP, PASSPHRASE, QA, approver, attest, learn, make, minor

ALICE = "human:alice@example.org"
BOB = "human:bob@example.org"
COWORK = Path(__file__).parent.parent / "examples" / "claude-cowork"


@pytest.fixture
def run(monkeypatch, capsys):
    """Run a brevet command; returns its exit code and what it printed."""
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASSPHRASE)

    def call(*argv):
        monkeypatch.setattr("sys.argv", ["brevet", *map(str, argv)])
        try:
            cli.main()
            code = 0
        except SystemExit as e:
            code = e.code or 0
        shown = capsys.readouterr()
        return code, shown.out + shown.err
    return call


def tool(server, name, **arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    content = getattr(result, "content", result)
    if isinstance(content, tuple):
        content = content[0]
    return json.loads(content[0].text)


def serve(folder):
    pytest.importorskip("mcp")
    from brevet.mcp_server import build_server
    return build_server(str(folder / ".brevet"), str(folder / "agent.yaml"))


def promotions(agent):
    return [e["body"] for e in agent.ledger.read("brevet.promotion")]


# ------------------------------------------------------------- the MCP server

def test_an_argument_a_tool_does_not_know_is_refused(tmp_path):
    make(tmp_path)
    server = serve(tmp_path)
    with pytest.raises(Exception, match="final_text"):
        tool(server, "brevet_record", task="t", family="f", draft="d", final_text="lost")
    assert not (tmp_path / ".brevet" / "ledger.jsonl").exists()
    for each in asyncio.run(server.list_tools()):
        schema = each.model_dump(by_alias=True)["inputSchema"]
        assert schema["additionalProperties"] is False, each.name


def test_one_decision_covers_every_eval_case(tmp_path):
    agent = make(tmp_path)
    rule = learn(agent, promote=False)
    server = serve(tmp_path)
    waiting = tool(server, "brevet_dawn_pending", eval_cases=2)
    assert [r["capability_id"] for r in waiting["rules"]] == [rule]
    assert "seal wear" in waiting["rules"][0]["content"]
    assert len(waiting["eval_cases"]) == 2 and waiting["eval_cases_waiting"] == 4
    decided = tool(server, "brevet_dawn_decide", capability_id="eval_cases", outcome="promote",
                   approver=QA, notes="checked against the batch records")
    assert decided["decided"] == 4
    assert {p["notes"] for p in promotions(agent)} == {"checked against the batch records"}
    status = tool(server, "brevet_status")
    assert (status["pending_rules"], status["pending_eval_cases"]) == (1, 0)
    with pytest.raises(Exception, match="no eval case waits"):
        tool(server, "brevet_dawn_decide", capability_id="eval_cases", outcome="reject",
             approver=QA)
    # What was set aside is out of the queue until it is asked for.
    tool(server, "brevet_dawn_decide", capability_id=rule, outcome="hold", approver=QA)
    assert tool(server, "brevet_dawn_pending")["rules"] == []
    (held,) = tool(server, "brevet_dawn_pending", set_aside=True)["rules"]
    assert held["state"] == "held"


def test_a_decision_on_several_capabilities_is_all_or_nothing(tmp_path):
    agent = make(tmp_path)
    rule = learn(agent, promote=False)
    server = serve(tmp_path)
    cases = [c["capability_id"] for c in tool(server, "brevet_dawn_pending")["eval_cases"]]
    out = tool(server, "brevet_dawn_decide", capability_id=f"{rule}, {cases[0]}",
               outcome="promote", approver=QA)
    assert [e["capability_id"] for e in out["each"]] == [rule, cases[0]]
    taken = len(promotions(agent))
    with pytest.raises(Exception, match="cap_unknown"):
        tool(server, "brevet_dawn_decide", capability_id=cases[1] + ",cap_unknown",
             outcome="promote", approver=QA)
    assert len(promotions(agent)) == taken
    approver(agent, ALICE)
    with pytest.raises(Exception, match="cap_unknown"):
        tool(server, "brevet_dawn_decide", capability_id=cases[1] + ",cap_unknown",
             outcome="promote", approver=ALICE)
    assert PendingRequests(agent.workdir).pending() == []


def test_a_request_shows_the_decision_and_a_command_that_runs(tmp_path, run):
    folder = tmp_path / "a folder with spaces"
    agent = make(folder)
    rule = learn(agent, promote=False)
    approver(agent, ALICE)
    create_key(ALICE, PASSPHRASE)   # as on the approver's own machine
    out = tool(serve(folder), "brevet_dawn_decide", capability_id=rule, outcome="promote",
               approver=ALICE, notes="seen twice this month")
    assert out["status"] == "awaiting_signature" and promotions(agent) == []
    assert "seal wear" in out["asks_for"] and "seen twice this month" in out["asks_for"]
    argv = shlex.split(out["command"])
    assert argv[1] == "approve" and argv[-1] == str(agent.workdir)


def test_status_names_covered_rules_and_the_mirror(tmp_path):
    agent = make(tmp_path, runtime_safety={"evidence": {
        "ledger": "chap:wsp_brevet@http://127.0.0.1:9/chap"}})
    first = learn(agent, 3)
    older = CapabilityStore(agent.workdir / "capabilities.jsonl").all()[first]
    second = learn(agent, 3)   # the same correction, over the six there are now
    # 0.4.0 left the first rule promoted beside the one that grew out of it.
    CapabilityStore(agent.workdir / "capabilities.jsonl").add(older)
    status = tool(serve(tmp_path), "brevet_status")
    assert status["covered_rules"] == {first: second}
    assert status["chap_mirror"]["mirror"] == "chap:wsp_brevet@http://127.0.0.1:9/chap"
    assert status["chap_mirror"]["waiting"] > 0


def test_a_record_can_name_the_chap_task_of_the_same_verdict(tmp_path):
    agent = make(tmp_path)
    server = serve(tmp_path)
    tool(server, "brevet_record", task="t", family="f", draft="a", final="b",
         rationale="why", tags="x", chap_task="tsk_1")
    (body,) = [e["body"] for e in agent.ledger.read("brevet.override")]
    assert body["chap_task_id"] == "tsk_1" and body["participant"] == QA


# ------------------------------------------------------------- the command line

def test_init_names_the_owner(tmp_path, run):
    code, said = run("init", "--directory", tmp_path / "a", "--owner", "alice@example.org")
    assert code == 0 and "nobody is named" not in said
    data = yaml.safe_load((tmp_path / "a" / "agent.yaml").read_text())
    assert data["identity_policy"]["owner"] == ALICE
    code, said = run("init", "--directory", tmp_path / "b")
    assert code == 0 and "nobody is named yet" in said
    code, said = run("init", "--directory", tmp_path / "c", "--owner", "agent:me")
    assert code == 1 and "agent:" in said and not (tmp_path / "c").exists()


@pytest.mark.parametrize("command", [
    ("status",), ("dream",), ("dawn",), ("verify",), ("evals",), ("recalls",), ("harness",),
    ("benchmark",), ("anchor",), ("mirror",), ("approve",), ("approver", "list"),
    ("chap-ingest", "log.jsonl"),
    ("release", "--to-version", "0.2.0", "--approver", QA),
    ("rollback", "0.1.0", "--approver", QA),
    ("recall", "cap_x", "--reason", "wrong", "--issued-by", QA),
    ("consent", "withdraw", "--participant", QA, "--issued-by", QA)])
def test_a_mistyped_workspace_is_an_error_everywhere(tmp_path, run, command):
    code, said = run(*command, "--workdir", tmp_path / "typo")
    assert code == 1 and "no Brevet workspace at" in said
    assert list(tmp_path.iterdir()) == []


def test_dawn_shows_and_decides_with_notes(tmp_path, run):
    agent = make(tmp_path)
    rule = learn(agent, promote=False)
    at = ("--workdir", agent.workdir)
    code, listing = run("dawn", *at)
    assert code == 0 and rule in listing and "4 eval cases to check" in listing
    code, shown = run("dawn", *at, "--show", rule)
    assert code == 0 and "seal wear" in shown
    code, said = run("dawn", *at, "--decide", f"{rule}:hold", "--approver", QA,
                     "--notes", "wait for the audit")
    assert code == 0 and promotions(agent)[0]["notes"] == "wait for the audit"
    assert rule not in run("dawn", *at)[1]
    assert f"{rule}" in run("dawn", *at, "--set-aside")[1]
    code, said = run("dawn", *at, "--decide", f"{rule}:promote", "--decide",
                     "eval_cases:promote", "--approver", QA)
    assert code == 0 and said.count("is now promoted_to_advisory") == 5
    code, said = run("dawn", *at, "--decide", "promote", "--approver", QA)
    assert code == 2 and "capability_id:outcome" in said


def test_commands_use_the_manifest_of_their_workspace(tmp_path, run, monkeypatch):
    agent = make(tmp_path / "project")
    learn(agent)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "agent.yaml").write_text("agent: another\nversion: 0.1.0\n")
    monkeypatch.chdir(elsewhere)
    code, said = run("release", "--workdir", agent.workdir, "--to-version", "0.2.0",
                     "--approver", QA)
    assert code == 0 and "0.1.0 -> 0.2.0" in said and "no eval evidence given" in said
    assert (elsewhere / "agent.yaml").read_text() == "agent: another\nversion: 0.1.0\n"
    assert not (elsewhere / "capabilities.lock").exists()


def test_reports_exit_with_an_error_when_something_is_wrong(tmp_path, run):
    agent = make(tmp_path, files={"prompts/a.md": "one"})
    at = ("--workdir", agent.workdir)
    attest(agent)
    assert run("harness", *at)[0] == 0
    (tmp_path / "prompts" / "a.md").write_text("two")
    code, said = run("harness", *at)
    assert code == 1 and "prompts/a.md" in said
    code, said = run("anchor", *at)
    assert code == 1 and "no anchor" in said.lower()
    code, said = run("mirror", *at)
    assert code == 1 and "none declared" in said
    assert run("verify", *at)[0] == 0
    path = agent.ledger.path
    path.write_text(path.read_text().replace('"channel":"trial"', '"channel":"production"')
                    .replace('"channel": "trial"', '"channel": "production"'))
    code, said = run("verify", *at)
    assert code == 1 and "BROKEN" in said


def test_mirror_sends_what_waits(tmp_path, run):
    with desk(tmp_path) as (url, _coordinator):
        agent = make(tmp_path, runtime_safety={"evidence": {"ledger": "chap:wsp_desk@" + url}})
        Ledger(agent.workdir / "ledger.jsonl").append("brevet.note", {"text": "while away"})
        agent.run("t")
        code, said = run("mirror", "--workdir", agent.workdir)
        assert code == 0 and "0 waiting, 0 refused for good" in said


def test_a_busy_port_is_named(tmp_path, run):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        code, said = run("playground", "--port", port, "--no-open-browser",
                         "--workdir", tmp_path / "play")
    assert code == 1 and f"port {port}" in said and "--port" in said


# ------------------------------------------------------------- signing in a terminal

def test_approve_all_signs_only_what_waits_for_you(tmp_path, run):
    agent = make(tmp_path)
    rule = learn(agent, promote=False)
    at = ("--workdir", agent.workdir)
    create_key(ALICE, PASSPHRASE)
    alice, _ = approver(agent, ALICE)   # the registered key is another one
    code, said = run("approve", "--all", *at)
    assert code == 0 and f"No request waits for {ALICE}" in said
    bob, _ = approver(agent, BOB, signers=[alice])
    assert run("dawn", *at, "--decide", f"{rule}:promote", "--approver", BOB)[0] == 0
    code, said = run("approve", "--all", *at)
    assert code == 0 and f"No request waits for {ALICE}" in said
    # Naming it is refused as well: the request asks for Bob.
    (req,) = PendingRequests(agent.workdir).pending()
    code, said = run("approve", req["request_id"], *at)
    assert code == 1 and "not the one registered" in said
    assert promotions(agent) == [] and bob.identity == BOB


def test_a_declined_request_is_closed(tmp_path, run):
    agent = make(tmp_path)
    rule = learn(agent, promote=False)
    at = ("--workdir", agent.workdir)
    code, said = run("approver", "add", "--identity", ALICE, *at)
    assert code == 0 and "now required" in said
    run("dawn", *at, "--decide", f"{rule}:promote", "--approver", ALICE)
    (req,) = PendingRequests(agent.workdir).pending()
    code, said = run("approve", req["request_id"], "--decline", "too broad", *at)
    assert code == 0 and "can no longer be signed" in said
    code, said = run("approve", req["request_id"], *at)
    assert code == 1 and "not waiting" in said
    assert promotions(agent) == []


def test_a_refused_registration_can_be_asked_for_again(tmp_path, run):
    signers = tmp_path / "allowed_signers"
    signers.write_text("")
    agent = make(tmp_path / "p", runtime_safety={"approvals": {"allowed_signers": str(signers)}})
    at = ("--workdir", agent.workdir)
    code, said = run("approver", "add", "--identity", ALICE, *at)
    assert code == 1 and "does not list this key" in said
    signers.write_text(f"alice@example.org {hex_to_ssh(load_key(ALICE, PASSPHRASE).public_key)}\n")
    code, said = run("approver", "add", "--identity", ALICE, *at)
    assert code == 0 and "Using the approver key" in said and "Registered" in said


def test_an_ssh_key_anyone_can_use_is_no_approver_key(tmp_path):
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key, path, keys = Ed25519PrivateKey.generate(), tmp_path / "id_ed25519", tmp_path / "keys"

    def write(protection):
        path.write_bytes(key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.OpenSSH,
                                           protection))
    path.with_name("id_ed25519.pub").write_bytes(
        key.public_key().public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH))
    write(ser.NoEncryption())
    with pytest.raises(PermissionError, match="has no passphrase"):
        use_ssh_key(ALICE, path, keys)
    assert local_identities(keys) == []
    # One registered by 0.4.0, or stripped of its passphrase since, does not sign either.
    write(ser.BestAvailableEncryption(PASSPHRASE.encode()))
    use_ssh_key(ALICE, path, keys)
    assert load_key(ALICE, PASSPHRASE, keys).identity == ALICE
    write(ser.NoEncryption())
    with pytest.raises(PermissionError, match="has no passphrase"):
        load_key(ALICE, "", keys)


# ------------------------------------------------------------- the Claude example

def cowork(root, *argv):
    env = {**os.environ, "PYTHONPATH": str(Path(brevet.__file__).parent.parent)}
    done = subprocess.run([sys.executable, str(COWORK / "tools" / "brevet_cowork.py"),
                           "--root", str(root), *map(str, argv)],
                          capture_output=True, text=True, env=env, check=False)
    return done.returncode, done.stdout + done.stderr


def test_the_cowork_tool_runs_the_loop(tmp_path):
    root = tmp_path / "workspace"
    agent = make(root, minor)
    (tmp_path / "draft").write_text("a draft - with a dash")
    (tmp_path / "final").write_text("a draft, with a comma")
    for i in range(3):
        code, said = cowork(root, "record", "--task", f"memo {i}", "--family", "memo",
                            "--draft-file", tmp_path / "draft", "--final-file",
                            tmp_path / "final", "--rationale", "house style",
                            "--tags", "no-dashes", "--chap-task", f"tsk_{i}")
        assert code == 0, said
    overrides = [e["body"] for e in agent.ledger.read("brevet.override")]
    assert {o["participant"] for o in overrides} == {QA}
    assert [o["chap_task_id"] for o in overrides] == ["tsk_0", "tsk_1", "tsk_2"]
    assert json.loads(cowork(root, "dream")[1])["candidates"] == 1
    rule = json.loads(cowork(root, "pending")[1])[0]
    assert rule["kind"] == "prompt_rule"
    assert cowork(root, "dawn", "--cap", rule["capability_id"], "--outcome", "promote",
                  "--approver", QA)[0] == 0
    assert cowork(root, "check")[0] == 1   # nothing written for a session to read yet
    assert cowork(root, "release", "--version", "0.2.0", "--approver", QA)[0] == 0
    assert cowork(root, "apply")[0] == 0 and cowork(root, "check")[0] == 0
    rules = root / "governed" / "ACTIVE_CAPABILITIES.md"
    assert rule["capability_id"] in rules.read_text()
    code, said = cowork(root, "recall", "--cap", rule["capability_id"], "--reason", "wrong",
                        "--issued-by", QA)
    assert code == 0 and json.loads(said)["affected_releases"] == ["0.2.0"]
    code, said = cowork(root, "check")
    assert code == 1 and "STALE" in said
    assert cowork(root, "apply")[0] == 0 and rule["capability_id"] not in rules.read_text()
    assert list(agent.ledger.read("brevet.recall_ack")) == []   # no session has confirmed


def test_claude_is_asked_before_it_decides_anything(tmp_path):
    pytest.importorskip("mcp")
    make(tmp_path)
    allowed = json.loads((COWORK / "settings" / "claude-settings.json").read_text())
    allowed = {name.removeprefix("mcp__brevet__") for name in allowed["permissions"]["allow"]}
    tools = {t.name: t.annotations.model_dump(by_alias=True)["destructiveHint"]
             for t in asyncio.run(serve(tmp_path).list_tools())}
    assert allowed == {name for name, governing in tools.items() if not governing}


def test_the_workspace_key_signs_no_approval(tmp_path):
    agent = make(tmp_path)
    approver(agent, ALICE, [GROUP])
    workspace_key = Signer(agent.workdir / "keys" / "brevet_ed25519.pem").public_key_hex()
    entry = next(agent.ledger.read("brevet.approver"))["body"]["payload"]
    assert entry["public_key"] != workspace_key
