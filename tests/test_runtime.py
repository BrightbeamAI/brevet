"""The wrapped agent: which tools it may call, which rules reach it, what
counts as a change to it, and what an evaluation does."""

import asyncio
import enum
import functools
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import typing
from types import SimpleNamespace as NS

import pytest
import yaml

import brevet
from brevet import broker as broker_mod
from brevet.adapters import _text_of
from brevet.assist import OllamaAssist
from brevet.evidence import harvest_override
from brevet.harness import describe_agent
from brevet.ledger import Ledger
from brevet.models import AgentManifest, CapabilitiesLock, HarnessComponent
from brevet.recalls import status as recall_status
from brevet.replay import Replay
from brevet.runner import EvalRunner, decision_scorer
from tests.support import QA, attest, follows_rules, learn, make

ACT = {"bindings": {"tools": {"act": ["send_email"]}}}


def calls(agent):
    return [(e["body"]["agent"], e["body"]["tool"], e["body"]["allowed"], e["body"]["channel"])
            for e in agent.ledger.read("brevet.tool_call")]


# ------------------------------------------------------------- the tool broker

class Agent:
    """An agent that keeps what it is given and answers through ``answer``."""

    def __init__(self, answer=lambda agent, task: "ran", **held):
        self.answer = answer
        vars(self).update(held)

    def __call__(self, task):
        return self.answer(self, task)


def _holders(send):
    """The places an agent can keep a tool, each with a way to call it."""
    class ByRun:
        name, description = "send_email", "d"

        def _run(self, to):
            return send(to)

    class ByCall:
        def __call__(self, to):
            return send(to)
    ByCall.__name__ = "send_email"

    bench = NS(_tools=[NS(name="send_email", _func=send)])
    return {
        "list": ({"tools": [send]}, lambda a: a.tools[0]),
        "dict": ({"tools": {"send_email": send}}, lambda a: a.tools["send_email"]),
        "tuple": ({"tools": (send,)}, lambda a: a.tools[0]),
        "partial": ({"tools": [functools.partial(send)]}, lambda a: a.tools[0]),
        "object": ({"tools": [ByCall()]}, lambda a: a.tools[0]),
        "tool class": ({"tools": [ByRun()]}, lambda a: a.tools[0]._run),
        "team": ({"_participants": [NS(_workbench=[bench])]}, lambda a: bench._tools[0]._func),
        "crew task": ({"agents": [NS(tools=[])], "tasks": [NS(tools=[ByRun()])]},
                      lambda a: a.tasks[0].tools[0]._run),
        "runner": ({"agent": NS(tools=[send])}, lambda a: a.agent.tools[0]),
    }


@pytest.mark.parametrize("where", sorted(_holders(print)))
def test_an_act_tool_is_refused_on_shadow_wherever_the_agent_keeps_it(tmp_path, where):
    sent = []

    def send_email(to):
        sent.append(to)
        return "sent"
    held, tool = _holders(send_email)[where]
    agent = make(tmp_path, Agent(lambda agent, task: str(tool(agent)(task)), **held), **ACT)
    assert "Refused by Brevet" in agent.run("ops").output
    assert sent == [] and agent.status()["tools_guarded"] == ["send_email"]
    assert calls(agent) == [("triage", "send_email", False, "shadow")]


def test_a_call_that_goes_through_two_methods_of_a_tool_counts_once(tmp_path):
    class Tool:
        name, description = "look", "d"

        def _run(self, q):
            return f"found {q}"

        async def _arun(self, q):
            return self._run(q)
    tool = Tool()
    manifest = AgentManifest(agent="a", bindings={"tools": {"read": ["look"]}},
                             runtime_safety={"loop": {"budgets": {"max_tool_calls": 2}}})
    broker = broker_mod.ToolBroker(lambda: manifest, None)
    broker_mod.install(NS(tools=[tool]), broker)
    with broker.running("t"):
        assert asyncio.run(tool._arun("a")) == "found a" and tool._run("b") == "found b"
        assert "budget of 2" in tool._run("c")


def test_mcp_servers_are_checked_call_by_call():
    asked = []

    class Server:
        name = "crm"

        async def call_tool(self, name, arguments):
            asked.append(name)
            return "done"
    server = Server()
    manifest = AgentManifest(agent="a", bindings={"tools": {"read": ["mcp__crm__get_*", "find"],
                                                            "act": ["mcp__crm__*"]}})
    broker_mod.install(NS(mcp_servers=[server]), broker_mod.ToolBroker(lambda: manifest, None))
    try:
        refusal = asyncio.run(server.call_tool("delete", {}))
        assert "nothing is acted on" in str(refusal)
    except broker_mod.ToolRefused:
        pass   # without the MCP SDK there is no result to put it in
    assert asked == []


def test_an_agent_does_not_run_with_a_tool_that_cannot_be_checked(tmp_path):
    # Both are run by the model's provider.
    hosted = [NS(name="web_search"), {"type": "code_interpreter"}]
    agent = make(tmp_path / "a", Agent(tools=hosted), **ACT)
    with pytest.raises(PermissionError, match="cannot check the calls to code_interpreter, web_s"):
        agent.run("x")
    allowed = make(tmp_path / "b", agent.adapter.target, bindings={
        "tools": {"read": ["web_search", "code_*"]}})
    assert allowed.run("x").output == "ran"


def test_a_tool_two_agents_share_answers_to_the_one_that_runs(tmp_path):
    sent = []

    class Tool:
        name, description = "send_email", "d"

        def __init__(self):
            self.func = lambda to: sent.append(to) or "sent"

    class Agent:
        def __init__(self, tool, first=None):
            self.tools, self.first = [tool], first

        def __call__(self, task):
            if self.first:
                self.first.run("from the other")
            return self.tools[0].func(task)
    tool = Tool()
    trial = make(tmp_path / "b", Agent(tool), agent="b", **ACT)
    attest(trial)
    shadow = make(tmp_path / "a", Agent(tool, first=trial), agent="a", **ACT)
    assert "Refused by Brevet" in shadow.run("mine").output
    assert sent == ["from the other"]
    assert calls(shadow) == [("a", "send_email", False, "shadow")]
    assert calls(trial) == [("b", "send_email", True, "trial")]
    assert "Refused" in tool.func("outside any task")   # one of the two refuses it


def test_a_channel_counts_only_behind_a_release(tmp_path):
    sent = []
    agent = make(tmp_path / "a", release={"channel": "production"}, **ACT)
    send = agent.tool(lambda to: sent.append(to), name="send_email")
    with pytest.raises(PermissionError, match="no release of triage"):
        agent.run("x")
    with pytest.raises(broker_mod.ToolRefused, match="until this agent.yaml is released"):
        send("ops")
    trial = make(tmp_path / "b", **ACT)
    attest(trial)
    trial.ledger.path.unlink()
    with pytest.raises(PermissionError, match="no release of triage"):
        trial.run("its chain is gone")
    assert sent == []


def test_a_tier_written_otherwise_never_opens_the_broker():
    def policy(tools):
        return broker_mod.ToolPolicy(AgentManifest(agent="a", bindings={"tools": tools}))
    one = policy({"read": "mcp__github__get_*"})
    assert one.decide("mcp__github__get_issue").allowed and not one.decide("Bash").allowed
    typo = policy({"controlled-act": ["issue_refund"]})
    refused = typo.decide("issue_refund")
    assert not refused.allowed and "no tier called 'controlled-act'" in refused.reason
    assert not policy(["Bash"]).decide("Bash").allowed
    limit = broker_mod.ToolPolicy(AgentManifest(agent="a", bindings={"tools": {"read": ["*"]}},
                                                runtime_safety={"loop": {"budgets": {
                                                    "max_tool_calls": "ten"}}}))
    assert not limit.decide("Read").allowed


def test_a_person_is_asked_only_for_a_call_that_can_go_ahead():
    asked = []

    def broker(channel):
        manifest = AgentManifest(agent="a", bindings={"tools": {"controlled_act": ["pay"]}},
                                 release={"channel": channel})
        return broker_mod.ToolBroker(lambda: manifest, None,
                                     grantor=lambda tool, args: asked.append(tool) or QA)
    assert not broker("trial").check("pay").allowed and asked == []
    assert broker("production").check("pay").allowed and asked == ["pay"]


def test_failed_calls_use_up_the_error_budget_on_every_path():
    async def down(*args, **kwargs):
        raise RuntimeError("down")

    def later():   # a plain function that returns something to await
        return down()
    manifest = AgentManifest(agent="a", bindings={"tools": {"read": ["*"]}},
                             runtime_safety={"loop": {"budgets": {"max_tool_errors": 2}}})
    invoked, served = NS(name="t", on_invoke_tool=down), NS(call_tool=down)
    awaited = NS(name="t", func=later)
    for target, call in (
            (NS(tools=[invoked]), lambda: invoked.on_invoke_tool(None, "{}")),
            (NS(_function_toolset=NS(tools={}), _user_toolsets=[served], _dynamic_toolsets=[]),
             lambda: served.call_tool("t", {}, None, None)),
            (NS(tools=[awaited]), lambda: awaited.func())):
        broker = broker_mod.ToolBroker(lambda: manifest, None)
        broker_mod.install(target, broker)
        failures = 0

        async def attempt(call=call):
            out = call()
            return await out if asyncio.iscoroutine(out) else out
        with broker.running("task"):
            for _ in range(5):
                try:
                    asyncio.run(attempt())
                except RuntimeError:
                    failures += 1
        assert failures == 2


# ------------------------------------------------------------- evaluation

def test_failed_calls_count_in_the_claude_agent_sdk(monkeypatch):
    class HookMatcher:
        def __init__(self, matcher=None, hooks=()):
            self.matcher, self.hooks = matcher, list(hooks)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", NS(HookMatcher=HookMatcher, types=NS(
        HookEvent=typing.Literal["PreToolUse", "PostToolUseFailure"])))
    manifest = AgentManifest(agent="a", bindings={"tools": {"read": ["Read"]}},
                             runtime_safety={"loop": {"budgets": {"max_tool_errors": 2}}})
    broker, options = broker_mod.ToolBroker(lambda: manifest, None), NS(hooks=None,
                                                                        can_use_tool=None)
    broker_mod.install(options, broker)
    broker_mod.install(options, broker)
    ((before,), (failed,)) = (options.hooks[e] for e in ("PreToolUse", "PostToolUseFailure"))
    call = {"tool_name": "Read", "tool_input": {}}
    with broker.running("t"):
        for _ in range(2):
            assert asyncio.run(before.hooks[0](call, "1", None)) == {}
            asyncio.run(failed.hooks[0]({**call, "error": "no such file"}, "1", None))
        refused = asyncio.run(before.hooks[0](call, "2", None))
    assert "budget of 2 tool errors" in str(refused)


def test_an_evaluation_performs_nothing(tmp_path):
    sent = []

    def works(task, context):
        try:
            send(task)
        except broker_mod.ToolRefused as e:
            refusals.append(str(e))
        return "severity: minor"
    refusals = []
    agent = make(tmp_path, works, **ACT)
    send = agent.tool(lambda to: sent.append(to), name="send_email")
    learn(agent)
    attest(agent)
    agent.run("a real task")
    assert sent == ["a real task"]
    agent.evaluate()
    assert sent == ["a real task"] and "during an evaluation" in refusals[-1]


def test_a_repeat_that_fails_is_a_result(tmp_path):
    seen = [0]

    def flaky(task, context):
        seen[0] += 1
        if seen[0] == 7:
            raise TimeoutError("the model timed out")
        return "severity: major"
    agent = make(tmp_path, runtime_safety={"evals": {"repeats": 3}})
    learn(agent)
    before = agent.evaluate(baseline=True)
    agent.adapter.target = flaky
    after = agent.evaluate()
    assert after["errors"] == ["TimeoutError: the model timed out"] and after["n_cases"] == 4
    assert sum(not p for r in after["results"] for p in r["passes"]) == 1
    agent.release(to_version="0.2.0", channel="trial", approver=QA, evals=(before, after))
    agent.adapter.target = lambda task, context: 1 / 0
    with pytest.raises(RuntimeError, match="no eval case could be run: ZeroDivisionError"):
        agent.evaluate()


def test_a_case_is_replayed_in_the_context_of_its_task(tmp_path):
    agent = make(tmp_path, follows_rules)
    who = {"role": "engineer", "note": "not a condition"}
    for i in range(4):
        done = agent.run(f"pump {i}", task_family="triage", context=who)
        agent.record_final(done.task_id, "severity: major", participant=QA, tags=["v"])
    agent.dream()
    for cap in agent.dawn():
        if cap.kind.value == "prompt_rule":
            cap.conditions.role = "engineer"
            agent.store.add(cap)
        agent.dawn(decide=(cap.capability_id, "promote"), approver=QA)
    assert agent.evaluate()["held_in_pass_rate"] == 1.0
    tasks = [e["body"] for e in agent.ledger.read("brevet.task")]
    assert tasks[0]["conditions"] == {"role": "engineer"}


def test_a_case_that_was_set_aside_is_not_used(tmp_path):
    agent = make(tmp_path)
    learn(agent, promote=False)
    cases = [c for c in agent.dawn() if c.kind.value == "eval_case"]
    agent.dawn(decide=(cases[0].capability_id, "hold"), approver=QA)
    agent.dawn(decide=(cases[1].capability_id, "reject"), approver=QA)
    assert agent.evaluate()["n_cases"] == 2


def test_the_scorer_counts_with_what_it_was_built_with(tmp_path):
    def judge(level):
        return lambda output, expected: level <= 0
    agent = make(tmp_path)
    learn(agent)
    strict = agent.evaluate(baseline=True, scorer=judge(1))
    lenient = agent.evaluate(scorer=judge(0))
    with pytest.raises(ValueError, match="differ in scorer digest"):
        agent.release(to_version="0.2.0", channel="trial", approver=QA, evals=(strict, lenient))


def test_equal_passes_in_another_order_are_no_improvement():
    one = {"held_in_pass_rate": (1 / 3 + 1 + 1) / 3, "held_out_pass_rate": 0.5}
    two = {"held_in_pass_rate": (1 + 1 + 1 / 3) / 3, "held_out_pass_rate": 0.5}
    assert EvalRunner.compare(one, two) == EvalRunner.compare(two, one)
    assert not EvalRunner.compare(one, two)["passed_gate"]


@pytest.mark.parametrize("mark", ["{}", "**{}**", '{{"severity": "{}"}}', "'{}'."])
def test_a_decision_word_counts_in_any_dress(mark):
    draft, final = mark.format("minor"), mark.format("major")
    assert harvest_override(task_id="t", draft=draft, final=final).intent_preserved is False
    assert not decision_scorer(draft, final)


# ------------------------------------------------------------- finals

def test_a_final_is_compared_with_the_draft_on_the_chain(tmp_path):
    """After a restart the draft was taken as empty, and every accepted output
    became a correction."""
    agent = make(tmp_path)
    done = agent.run("pump", task_family="triage")
    later = brevet.wrap(agent.adapter.target, manifest=agent.manifest_path, workdir=agent.workdir)
    assert later.record_final(done.task_id, done.output, participant=QA) is None
    override = later.record_final(done.task_id, "severity: major", participant=QA)
    assert (override.draft, override.task_family) == ("severity: minor", "triage")
    with pytest.raises(KeyError, match="no task 'env_nowhere'"):
        later.record_final("env_nowhere", "x")


def test_a_long_running_agent_forgets_old_drafts_not_their_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr("brevet.shell._DRAFTS_KEPT", 3)
    agent = make(tmp_path)
    tasks = [agent.run(f"t{i}").task_id for i in range(6)]
    assert len(agent._drafts) == 3
    assert agent.record_final(tasks[0], "severity: major", participant=QA) is not None


def test_a_workspace_can_switch_capture_off(tmp_path):
    agent = make(tmp_path, runtime_safety={"evidence": {"capture_overrides": False}})
    done = agent.run("pump")
    assert agent.record_final(done.task_id, "severity: major", participant=QA) is None
    assert list(agent.ledger.read("brevet.override")) == []


# ------------------------------------------------------------- the rules that reach it

def test_an_agent_that_remembers_is_told_of_a_recall(tmp_path):
    class Chat:
        def __init__(self):
            self.memory = []

        def chat(self, task):
            self.memory.append(task)
            return NS(response="severity: minor")
    Chat.__module__ = "llama_index.core.agent"
    chat = Chat()
    agent = make(tmp_path, chat)
    rule = learn(agent)
    attest(agent)
    agent.run("pump 9", task_family="triage")
    text = agent.store.all()[rule].content
    assert text in chat.memory[-1]
    agent.recall(rule, reason="faulty sensor", issued_by=QA)
    for _ in range(2):   # as long as its release still ships the rule
        agent.run("pump 10", task_family="triage")
        assert chat.memory[-1].startswith("Recalled rules")
        assert text in chat.memory[-1] and "faulty sensor" in chat.memory[-1]
    (ack,) = agent.ledger.read("brevet.recall_ack")
    assert "told the agent to stop applying it" in ack["body"]["how"]
    attest(agent, "0.3.0")
    agent.run("pump 11", task_family="triage")
    assert "Recalled" not in chat.memory[-1]


def test_on_shadow_an_agent_runs_without_rules_it_cannot_trust(tmp_path):
    agent = make(tmp_path)
    rule = learn(agent)
    attest(agent, channel="shadow")
    assert agent.run("pump", task_family="triage").rules == [rule]
    lock = tmp_path / "capabilities.lock"
    good = lock.read_text()
    data = json.loads(good)
    data["resolved"] = data["resolved"][:0]
    lock.write_text(json.dumps(data))
    with pytest.warns(UserWarning, match="without governed rules: capabilities.lock does not"):
        assert agent.run("pump", task_family="triage").rules == []
    lock.write_text(good)
    time.sleep(0.02)   # past the resolution of the file's times
    path = agent.ledger.path
    path.write_text(path.read_text().replace('"task": "pump 0', '"task": "pump X', 1))
    with pytest.warns(UserWarning, match="evidence chain is broken at envelope 1"):
        assert agent.run("pump", task_family="triage").rules == []


def test_a_wrapped_agent_stays_with_its_workspace_when_the_program_moves(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    monkeypatch.chdir(tmp_path / "a")
    agent = brevet.wrap(lambda task, context: "severity: minor")
    agent.run("here")
    monkeypatch.chdir(tmp_path / "b")
    agent.run("there")
    assert not (tmp_path / "b" / ".brevet").exists() and agent.verify() == (True, 4)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    home = brevet.wrap(lambda task: "x", workdir="~/w/.brevet")
    assert home.manifest_path == tmp_path / "home" / "w" / ".brevet" / "agent.yaml"


def test_wrap_finds_the_manifest_init_wrote_and_leaves_other_tools_files_alone(tmp_path):
    from typer.testing import CliRunner

    from brevet.cli import app
    CliRunner().invoke(app, ["init", "--agent", "mine", "--directory", str(tmp_path)])
    agent = brevet.wrap(lambda task: "x", workdir=tmp_path / ".brevet")
    assert agent.manifest.agent == "mine" and agent.manifest_path == tmp_path / "agent.yaml"
    other = tmp_path / "other"
    other.mkdir()
    (other / "agent.yaml").write_text("name: a_tool_of_another_kind\nmodel: x\n")
    agent = brevet.wrap(lambda task: "x", workdir=other / ".brevet")
    assert agent.manifest_path == other / ".brevet" / "agent.yaml"


def test_several_threads_read_one_growing_chain(tmp_path):
    agent = make(tmp_path)
    attest(agent)
    elsewhere = Ledger(agent.ledger.path)
    for i in range(40):
        elsewhere.append("brevet.task", {"task": f"t{i}", "agent": "other"})
    problems = []

    def works():
        try:
            for _ in range(5):
                agent.run("x")
        except Exception as e:  # noqa: BLE001 - shown by the assertion
            problems.append(e)
    threads = [threading.Thread(target=works) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert problems == []
    assert agent._chain().count == len(list(agent.ledger.read()))
    assert [e["body"]["to_version"] for e in agent._chain().releases] == ["0.2.0"]


# ------------------------------------------------------------- what counts as a change

class Mode(enum.Enum):
    ask = 1
    bypass = 2


def _closure(prompt):
    return lambda task: prompt


def _default(prompt):
    def agent(task, *, prompt=prompt):
        return prompt
    return agent


class Bot:
    def __init__(self, prompt, seen=None):
        self.prompt, self.history = prompt, seen if seen is not None else []

    def answer(self, task):
        self.history.append(task)
        return self.prompt


class One:
    model = "m"

    def __call__(self, task):
        return "one"


class Two(One):
    def __call__(self, task):
        return "two"


def _refund(limit):
    class Refund:
        name, description = "refund", "d"
        if limit:
            def _run(self, amount):
                return "up to 10"
        else:
            def _run(self, amount):
                return "any amount"
    return Refund()


def _small(q):
    return 10


def _large(q):
    return 10**6


class Held:
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __call__(self, task):
        return "ran"


def _llama(name, fn):
    return NS(metadata=NS(name=name), _fn=fn)


CHANGES = {
    "a prompt in a closure": (lambda: _closure("one"), lambda: _closure("two")),
    "a prompt as a default": (lambda: _default("one"), lambda: _default("two")),
    "the object of a method": (lambda: Bot("one").answer, lambda: Bot("two").answer),
    "an attribute of the agent": (lambda: Held(limit=1), lambda: Held(limit=2)),
    "the code of an agent class": (One, Two),
    "the code of a tool class": (lambda: Held(tools=[_refund(True)]),
                                 lambda: Held(tools=[_refund(False)])),
    "the second of two tools": (lambda: Held(tools=[_llama("a", _small), _llama("b", _small)]),
                                lambda: Held(tools=[_llama("a", _small), _llama("b", _large)])),
    "one of two tools with one name": (
        lambda: Held(tools=[NS(name="t", func=_small), NS(name="t", func=_small)]),
        lambda: Held(tools=[NS(name="t", func=_small), NS(name="t", func=_large)])),
    "a system prompt beside instructions": (lambda: Held(instructions="a", system_prompt="one"),
                                            lambda: Held(instructions="a", system_prompt="two")),
    "a system prompt in parts": (lambda: Held(system_prompt=["one"]),
                                 lambda: Held(system_prompt=["two"])),
    "a mode": (lambda: Held(permission_mode=Mode.ask), lambda: Held(permission_mode=Mode.bypass)),
    "a tool of a sub-agent": (
        lambda: Held(agents=[Held(name="b", tools=[NS(name="t", func=_small)])]),
        lambda: Held(agents=[Held(name="b", tools=[NS(name="t", func=_large)])])),
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_a_change_to_the_agent_stops_it_until_it_is_released(tmp_path, change):
    before, after = CHANGES[change]
    agent = make(tmp_path, before())
    attest(agent)
    agent.run("as released")
    agent.adapter.target = before()   # made again the same way, as after a restart
    agent.run("the same agent")
    agent.adapter.target = after()
    with pytest.raises(PermissionError, match="its harness changed since that release"):
        agent.run("changed")


def test_what_changes_while_an_agent_works_is_no_change_to_it(tmp_path):
    def chat(history, task):
        history.append(task)
        return "x"
    for i, target in enumerate((functools.partial(chat, []), Bot("one").answer,
                                Held(count=0, id="6f1ed002-ab59-4d3f-9f1a-000000000001"))):
        agent = make(tmp_path / str(i), target)
        attest(agent)
        for _ in range(3):
            agent.run("x")
            if isinstance(target, Held):
                target.count += 1
    held = [c.digest for c in describe_agent(Held(id="6f1ed002-ab59-4d3f-9f1a-000000000001"))]
    assert held == [c.digest for c in describe_agent(Held(id="0a1ed002-ab59-4d3f-9f1a-0000000000ff"))]


def test_a_value_named_in_the_manifest_is_left_out_of_the_check(tmp_path):
    agent = make(tmp_path, Held(started="09:00", limit=1),
                 runtime_safety={"harness": {"ignore": ["agent:state:started"]}})
    attest(agent)
    agent.adapter.target = Held(started="10:30", limit=1)
    agent.run("started again")
    agent.adapter.target = Held(started="10:30", limit=2)
    with pytest.raises(PermissionError, match="agent:state:limit"):
        agent.run("changed")


def test_guarding_a_tool_is_no_change_to_it(tmp_path):
    class Crm:
        def lookup(self, q):
            return q
    target = Held(tools=[])
    agent = make(tmp_path, target)
    target.tools.append(NS(name="lookup", description="d", func=Crm().lookup))
    attest(agent)
    agent.run("one")
    agent.run("two")


def test_code_is_described_as_it_was_loaded(tmp_path):
    path = tmp_path / "loaded_agent.py"
    path.write_text("def helper(): pass\n\ndef agent(task):\n    return 'x'\n")
    spec = importlib.util.spec_from_file_location("loaded_agent", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["loaded_agent"] = module
    spec.loader.exec_module(module)
    agent = make(tmp_path / "project", module.agent)
    attest(agent)
    time.sleep(0.02)
    path.write_text("import json\n" + path.read_text())   # the lines move under the code
    agent.run("x")


def test_a_description_is_the_same_in_every_process():
    code = ("from brevet.harness import describe_agent\n"
            "class A: allowed_tools = list({'Read', 'Grep', 'Glob', 'Edit'}); tags = {'a', 'b', 'c'}\n"
            "a = A(); a.names = {'x', 'y', 'z'}\n"
            "print([c.digest for c in describe_agent(a)])")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    seen = {subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                           env={**env, "PYTHONHASHSEED": str(seed)}).stdout for seed in range(4)}
    assert len(seen) == 1


def test_files_behind_a_link_and_large_files_count(tmp_path):
    (tmp_path / "shared").mkdir()
    shared = tmp_path / "shared" / "S.md"
    shared.write_text("up to 10")
    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "refunds").symlink_to(tmp_path / "shared")
    (tmp_path / "skills" / "back").symlink_to(tmp_path / "skills")   # a circle ends
    large = tmp_path / "skills" / "large"
    large.write_text("A" * (1 << 20))
    agent = make(tmp_path, bindings={"harness_files": ["skills/"]})
    attest(agent)
    agent.run("x")
    st = large.stat()
    large.write_text("B" * (1 << 20))
    os.utime(large, ns=(st.st_atime_ns, st.st_mtime_ns))
    with pytest.raises(PermissionError, match="file:skills/large"):
        agent.run("x")
    large.write_text("A" * (1 << 20))
    agent.run("x")
    shared.write_text("anything")
    with pytest.raises(PermissionError, match="file:shared/S.md"):
        agent.run("x")


def test_a_lock_from_0_4_0_still_matches_the_agent_it_locked(tmp_path):
    from brevet._harness_0_4 import _describe
    from brevet.harness import lock_digest
    target = Held(instructions="a", model="m", tools=[_refund(True)], limit=3)
    old = _describe(target)
    assert {c.scheme for c in old} == {1}
    agent = make(tmp_path, target)
    agent.adapter.inventory = None   # so the release locks what 0.4.0 would have
    released = []

    def as_0_4(*args, **kwargs):
        released.append(1)
        return old, ["agent"]
    agent.harness_inventory = as_0_4
    attest(agent)
    lock = CapabilitiesLock(**json.loads((tmp_path / "capabilities.lock").read_text()))
    assert lock_digest(lock) == lock.lockfile_hash and '"scheme": 1' in json.dumps(
        lock.model_dump())
    again = brevet.wrap(target, manifest=agent.manifest_path, workdir=agent.workdir)
    again.run("nothing changed")
    target.instructions = "b"
    with pytest.raises(PermissionError, match="agent:instructions"):
        again.run("changed")
    assert HarnessComponent(component_id="x", kind="env", digest="d").scheme == 1


# ------------------------------------------------------------- how it is called

def test_streamed_and_blocked_answers_are_whole():
    def stream(task):
        yield "severity: "
        yield "major"

    async def astream(task):
        yield "severity: "
        yield NS(text="minor")
    for target, answer in ((stream, "severity: major"), (astream, "severity: minor")):
        from brevet.adapters import CallableAdapter
        assert CallableAdapter(target).invoke("x", {})[0] == answer
    blocks = [{"type": "text", "text": "Major."}, {"type": "tool_use", "id": "1"},
              {"type": "text", "text": " Escalate."}]
    assert _text_of({"messages": [NS(content=blocks)]}) == "Major. Escalate."


def test_an_async_agent_keeps_its_connections(tmp_path):
    class Pooled:
        async def __call__(self, task):
            if not hasattr(self, "queue"):
                self.queue = asyncio.Queue()
                self.pump_task = asyncio.get_running_loop().create_task(self.pump())
            answer = asyncio.get_running_loop().create_future()
            await self.queue.put(answer)
            return await asyncio.wait_for(answer, 2)

        async def pump(self):
            while True:
                (await self.queue.get()).set_result("answer")
    agent = make(tmp_path / "a", Pooled())
    assert [agent.run("x").output for _ in range(2)] == ["answer", "answer"]

    async def inside():   # called from within a running loop
        return [other.run("x").output for _ in range(2)]
    other = make(tmp_path / "b", Pooled())
    assert asyncio.run(inside()) == ["answer", "answer"]


def test_google_adk_runners_get_a_session_and_answer_with_their_final_response(tmp_path):
    class Sessions:
        def __init__(self):
            self.made = []

        async def get_session(self, *, app_name, user_id, session_id):
            return session_id if session_id in self.made else None

        async def create_session(self, *, app_name, user_id, session_id):
            self.made.append(session_id)

    class Runner:
        app_name = "app"

        def __init__(self):
            self.session_service = Sessions()

        def run(self, **kwargs):
            raise AssertionError("the synchronous entry point is for trying things out")

        async def run_async(self, *, user_id, session_id, new_message):
            assert session_id in self.session_service.made

            def event(text, final):
                return NS(content=NS(parts=[NS(text=text)]), is_final_response=lambda: final)
            yield event("Let me look.", False)
            yield event("severity: major", True)
    Runner.__module__ = "google.adk.runners"
    runner = Runner()
    agent = make(tmp_path, runner)
    done = agent.run("pump")
    assert done.output == "severity: major" and runner.session_service.made == [done.task_id]


def test_a_model_answer_cut_short_falls_back_to_the_template(monkeypatch):
    import http.client

    class Cut:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            raise http.client.IncompleteRead(b'{"response": "x')
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: Cut())
    assert OllamaAssist().draft("x") is None


# ------------------------------------------------------------- the demonstrations

def test_the_demo_leaves_a_project_alone(tmp_path):
    from brevet.demo import run_demo
    (tmp_path / "agent.yaml").write_text(yaml.safe_dump({"agent": "mine", "version": "1.4.0"}))
    said = []
    with pytest.raises(SystemExit):
        run_demo(tmp_path, echo=said.append)
    assert "already holds agent.yaml" in said[0] and not (tmp_path / ".brevet").exists()


def test_a_double_click_runs_a_step_once(tmp_path):
    from brevet.playground import PlaygroundSession
    session = PlaygroundSession(tmp_path / "pg")
    out = []
    threads = [threading.Thread(target=lambda: out.append(session.run_step("work")["ok"]))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(out) == [False, True] and session.done == ["work"]
    session._step_override = lambda: 1 / 0
    assert "ZeroDivisionError" in session.run_step("override")["error"]


def test_recalls_are_confirmed_once_the_agent_worked_without_the_rule(tmp_path):
    agent = make(tmp_path)
    rule = learn(agent)
    attest(agent)
    agent.recall(rule, reason="x", issued_by=QA)
    assert not recall_status(agent.ledger)[0]["complete"]
    agent.run("x", task_family="triage")
    assert recall_status(agent.ledger, Replay(agent.ledger.read()))[0]["complete"]
