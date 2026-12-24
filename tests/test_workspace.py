"""Opening a workspace the same way everywhere, and files that survive a
write that stops half-way."""

import json
import os
import subprocess
import sys
import threading

import pytest

from brevet.models import AgentManifest
from brevet.workdir import append_line, file_lock, read_lines, resolve_workspace
from brevet.workspace import (
    NoWorkspace,
    UnreadableManifest,
    find_manifest,
    ledger_path,
    open_workspace,
    read_manifest,
)


def test_a_mistyped_folder_never_becomes_a_workspace(tmp_path):
    with pytest.raises(NoWorkspace, match="no Brevet workspace at"):
        open_workspace(tmp_path / ".brevt")
    assert not (tmp_path / ".brevt").exists()
    ws = open_workspace(tmp_path / ".brevet", create=True)
    assert (ws.workdir / ".gitignore").exists()


def test_the_manifest_is_found_beside_the_workspace_then_inside_it(tmp_path):
    wd = tmp_path / ".brevet"
    wd.mkdir()
    assert find_manifest(wd) == tmp_path / "agent.yaml"   # where brevet init writes it
    (wd / "agent.yaml").write_text("agent: inside")        # where brevet.wrap writes it
    assert open_workspace(wd).manifest().agent == "inside"
    (tmp_path / "agent.yaml").write_text("agent: beside")
    assert open_workspace(wd).manifest().agent == "beside"


def test_paths_do_not_depend_on_the_folder_a_command_runs_in(tmp_path, monkeypatch):
    (tmp_path / ".brevet").mkdir()
    (tmp_path / "agent.yaml").write_text("agent: a")
    monkeypatch.chdir(tmp_path)
    ws = open_workspace(".brevet")
    monkeypatch.chdir("/")
    assert ws.workdir == tmp_path / ".brevet" and ws.manifest().agent == "a"


def test_the_mcp_server_uses_the_manifest_of_its_workspace(tmp_path, monkeypatch):
    for name in ("BREVET_HOME", "BREVET_WORKDIR", "BREVET_MANIFEST"):
        monkeypatch.delenv(name, raising=False)
    wd = tmp_path / ".brevet"
    wd.mkdir()
    (wd / "agent.yaml").write_text("agent: wrapped")
    assert resolve_workspace(str(wd)) == (wd, wd / "agent.yaml")
    monkeypatch.setenv("BREVET_HOME", str(tmp_path))
    assert resolve_workspace() == (wd, wd / "agent.yaml")


@pytest.mark.parametrize("text, reason", [
    ("agent: [unclosed", "not valid YAML at line"),
    ("just a sentence", "is not a manifest"),
    ("version: 1.0.0", "agent"),
])
def test_an_unreadable_manifest_says_what_is_wrong(tmp_path, text, reason):
    path = tmp_path / "agent.yaml"
    path.write_text(text)
    with pytest.raises(UnreadableManifest) as e:
        read_manifest(path)
    assert str(path) in str(e.value) and reason in str(e.value)


def test_one_rule_says_where_the_evidence_chain_is(tmp_path):
    def named(ref):
        m = AgentManifest(agent="a", runtime_safety={"evidence": {"ledger": ref}})
        return ledger_path(tmp_path, m)
    assert ledger_path(tmp_path, None) == tmp_path / "ledger.jsonl"
    assert named("file:./evidence.jsonl") == tmp_path / "evidence.jsonl"
    assert named("chap:reviews") == tmp_path / "ledger.jsonl"  # the chain is kept locally too


def test_read_lines_keeps_every_character_json_leaves_in_a_string(tmp_path):
    path = tmp_path / "store.jsonl"
    text = "first\u2028second\x85third"
    append_line(path, json.dumps({"t": text}, ensure_ascii=False))
    append_line(path, json.dumps({"t": "next"}))
    assert [json.loads(x)["t"] for x in read_lines(path)] == [text, "next"]


def test_a_thread_can_take_a_lock_it_holds(tmp_path):
    path = tmp_path / "workspace"
    done = threading.Event()

    def nested():
        with file_lock(path), file_lock(path):
            done.set()
    t = threading.Thread(target=nested, daemon=True)
    t.start()
    t.join(5)
    assert done.is_set()


def test_a_lock_keeps_other_processes_out(tmp_path):
    path = tmp_path / "workspace"
    code = ("import sys, time\nfrom brevet.workdir import file_lock\n"
            "with file_lock(sys.argv[1]):\n print('in', flush=True)\n")
    with file_lock(path):
        with file_lock(path):
            pass  # leaving the inner block must not release the lock
        p = subprocess.Popen([sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE,
                             env={**os.environ, "PYTHONPATH": os.getcwd()}, text=True)
        with pytest.raises(subprocess.TimeoutExpired):
            p.wait(1)
    assert p.communicate(timeout=10)[0].strip() == "in"
