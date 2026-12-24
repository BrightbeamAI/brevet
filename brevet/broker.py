"""The tool broker: the agent's tool calls checked against what the manifest grants.

The manifest declares the agent's tools in four tiers (``bindings.tools``),
the read/act contract:

    read            looks things up; always allowed
    suggest         drafts something a person decides on; always allowed
    act             changes something; allowed on the trial and production
                    channels, and refused on shadow, where nothing is acted on
    controlled_act  changes something consequential; allowed only in
                    production, and only with a person's grant for that call

A name may be a pattern (``mcp__github__*``). A tool matching several tiers
takes the strictest. Declaring any tool switches the broker on, and from then
on a tool that is not declared is refused, a tool declared under a misspelt
tier included. ``runtime_safety.loop.budgets`` caps the tool calls and tool
errors per task.

The channel counts only for the manifest of the latest release. A manifest
that was edited, or never released, is held to the shadow channel, and so is
every task of an evaluation: evaluating an agent performs nothing.

Every refusal and every act or controlled_act call is recorded on the
evidence chain as a ``brevet.tool_call`` envelope, with the person who
granted it where one did.

The broker reaches the tools of a wrapped agent wherever the framework lets
it: Claude Agent SDK hooks, OpenAI Agents function tools and MCP servers,
LangChain, LangGraph and CrewAI tools, Pydantic AI tools, AutoGen tools and
teams, LlamaIndex tools and any agent that keeps its tools in ``tools``. An
agent whose manifest declares tools does not run with a tool the broker can
see and cannot check, unless that tool is declared under read or suggest.
Tools in your own code go through ``agent.tool`` (a decorator). In Claude
Code, ``brevet hook`` applies the released policy to Claude's tool calls as a
PreToolUse hook.

A tool that several wrapped agents share is checked for the agent whose task
is running.
"""

from __future__ import annotations

import contextvars
import fnmatch
import functools
import inspect
import json
import threading
import typing
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from brevet.identity import require_identity

TIERS = ("read", "suggest", "act", "controlled_act")
_STRICTNESS = {tier: i for i, tier in enumerate(TIERS)}
_TASK: contextvars.ContextVar[str | None] = contextvars.ContextVar("brevet_task", default=None)
_BROKER: contextvars.ContextVar[Any] = contextvars.ContextVar("brevet_broker", default=None)
#: Tool objects whose call was checked and is running, so a tool that calls
#: through several of its own methods is checked once.
_INSIDE: contextvars.ContextVar[tuple[int, ...]] = contextvars.ContextVar(
    "brevet_inside_tool", default=())


class ToolRefused(PermissionError):
    """A tool call the manifest does not allow."""


@dataclass
class Decision:
    allowed: bool
    tool: str
    tier: str | None
    reason: str
    granted_by: str | None = None
    ask: bool = False   # for hooks: let the client ask the person


def _names(value: Any) -> list[str]:
    """The tools under one tier: a list, or a single name or pattern."""
    if value is None:
        return []
    return [value] if isinstance(value, str) else [str(p) for p in value] \
        if isinstance(value, (list, tuple, set, dict)) else [str(value)]


def _budget(value: Any) -> int | None:
    """A cap on calls or errors. One that is no number allows none."""
    if value is None:
        return None
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


class ToolPolicy:
    """The read/act contract as one manifest declares it. ``held_to_shadow``
    says why the manifest's own channel does not count, where it does not."""

    def __init__(self, manifest: Any, *, held_to_shadow: str = ""):
        tools = (manifest.bindings or {}).get("tools") or {}
        declared = tools if isinstance(tools, dict) else {"": tools}
        self.tiers = {tier: _names(declared.get(tier)) for tier in TIERS}
        self.unknown_tiers = [str(k) for k, v in declared.items() if k not in TIERS and v]
        self.enforced = any(declared.values())
        self.held_to_shadow = held_to_shadow
        self.channel = "shadow" if held_to_shadow \
            else (manifest.release or {}).get("channel", "shadow")
        budgets = ((manifest.runtime_safety or {}).get("loop") or {}).get("budgets") or {}
        budgets = budgets if isinstance(budgets, dict) else {}
        self.max_calls = _budget(budgets.get("max_tool_calls"))
        self.max_errors = _budget(budgets.get("max_tool_errors"))

    def tier_of(self, name: str) -> str | None:
        found = [tier for tier in TIERS
                 if any(fnmatch.fnmatchcase(name, pattern) for pattern in self.tiers[tier])]
        return max(found, key=_STRICTNESS.__getitem__) if found else None

    def decide(self, name: str, *, granted_by: str | None = None,
               calls: int = 0, errors: int = 0) -> Decision:
        if not self.enforced:
            return Decision(True, name, None, "no tools are declared, so none are brokered")
        tier = self.tier_of(name)
        if tier is None:
            wrong = f" (it has no tier called {', '.join(map(repr, self.unknown_tiers))})" \
                if any(self.unknown_tiers) else ""
            return Decision(False, name, None,
                            f"{name} is not declared under bindings.tools{wrong}")
        if self.max_calls is not None and calls >= self.max_calls:
            return Decision(False, name, tier,
                            f"the task reached its budget of {self.max_calls} tool calls")
        if self.max_errors is not None and errors >= self.max_errors:
            return Decision(False, name, tier,
                            f"the task reached its budget of {self.max_errors} tool errors")
        if tier in ("read", "suggest"):
            return Decision(True, name, tier, f"{tier} tools are always allowed")
        if self.channel == "shadow":
            return Decision(False, name, tier,
                            f"{name} is {'an' if tier == 'act' else 'a'} {tier} tool, and "
                            f"{self.held_to_shadow or 'on the shadow channel'} nothing is "
                            f"acted on")
        if tier == "act":
            return Decision(True, name, tier, f"act tools run on the {self.channel} channel")
        if self.channel != "production":
            return Decision(False, name, tier,
                            f"{name} is a controlled_act tool, which runs only in production")
        if not granted_by:
            return Decision(False, name, tier,
                            f"{name} is a controlled_act tool and needs a person's grant "
                            f"for this call", ask=True)
        return Decision(True, name, tier, f"granted by {granted_by}", granted_by=granted_by)


class ToolBroker:
    """Checks each tool call of one agent and records the ones that matter.

    ``grantor`` is asked for controlled_act calls: a callable taking the tool
    name and its arguments and returning the ``human:`` or ``mission_group:``
    identity that grants the call, or None to refuse it. It is asked only when
    nothing else stands in the way of the call. ``released`` says whether the
    manifest is the latest release, whose channel is the one that counts."""

    def __init__(self, manifest: Callable[[], Any], ledger: Any, *,
                 agent: Callable[[], str] | None = None,
                 grantor: Callable[[str, dict[str, Any]], str | None] | None = None,
                 released: Callable[[], bool] | None = None,
                 record: str = "act"):
        self._manifest = manifest
        self.ledger = ledger
        self._agent = agent or (lambda: getattr(manifest(), "agent", "agent"))
        self.grantor = grantor
        self._released = released or (lambda: True)
        self.record = record  # "act" (refusals and act tiers), "all" or "refusals"
        self._count = threading.Lock()
        self._calls: dict[str, int] = {}
        self._errors: dict[str, int] = {}
        self.guarded: list[str] = []
        self.unguarded: set[str] = set()  # tools seen on the agent that cannot be checked
        self._active: set[str] = set()  # tasks running now, for tools run in other threads
        self._evaluating: set[str] = set()

    # ------------------------------------------------------------ whose call it is

    @contextmanager
    def running(self, task_id: str, *, evaluation: bool = False, calls: int = 0) -> Iterator[None]:
        """Mark the calls made meanwhile as belonging to one task."""
        self._active.add(task_id)
        if evaluation:
            self._evaluating.add(task_id)
        if calls:
            self._calls[task_id] = calls
        tokens = _TASK.set(task_id), _BROKER.set(self), _INSIDE.set(())
        try:
            yield
        finally:
            _TASK.reset(tokens[0])
            _BROKER.reset(tokens[1])
            _INSIDE.reset(tokens[2])
            for kept in (self._active, self._evaluating):
                kept.discard(task_id)
            for counts in (self._calls, self._errors):
                counts.pop(task_id, None)

    def _task_id(self) -> str | None:
        """The task a call belongs to. A framework may run a tool in another
        thread, out of reach of the task's context; then the call belongs to
        the one task running, or to no task when several are."""
        task_id = _TASK.get()
        if _BROKER.get() is self and task_id in self._active:
            return task_id
        active = list(self._active)   # the context is another agent's, or an earlier task's
        return active[0] if len(active) == 1 else None

    def policy(self, task_id: str | None = None) -> ToolPolicy:
        """The policy in force for a task."""
        held = "during an evaluation" if task_id in self._evaluating \
            or (task_id is None and self._evaluating) else ""
        policy = ToolPolicy(self._manifest(), held_to_shadow=held)
        if policy.enforced and policy.channel != "shadow" and not self._released():
            policy = ToolPolicy(self._manifest(), held_to_shadow="until this agent.yaml is "
                                                                 "released")
        return policy

    # ------------------------------------------------------------ checking

    def check(self, name: str, args: dict[str, Any] | None = None) -> Decision:
        task_id = self._task_id()
        policy = self.policy(task_id)
        with self._count:
            decision = policy.decide(name, calls=self._calls.get(task_id or "", 0),
                                     errors=self._errors.get(task_id or "", 0))
            if decision.allowed and task_id:
                self._calls[task_id] = self._calls.get(task_id, 0) + 1
        if decision.ask and self.grantor is not None:
            who = self.grantor(name, args or {})   # the person decides outside the lock
            if who:
                decision = policy.decide(name, granted_by=require_identity(
                    who, role="tool grantor"))
                if task_id:
                    with self._count:
                        self._calls[task_id] = self._calls.get(task_id, 0) + 1
        wanted = (self.record == "all" or not decision.allowed
                  or (self.record == "act" and decision.tier in ("act", "controlled_act")))
        if policy.enforced and wanted and self.ledger is not None:
            body = {"agent": self._agent(), "task_id": task_id, "tool": name,
                    "tier": decision.tier, "allowed": decision.allowed,
                    "reason": decision.reason, "channel": policy.channel}
            if decision.ask:
                body["asked"] = True
            if decision.granted_by:
                body["granted_by"] = decision.granted_by
            if args:
                body["args_digest"] = _digest(args)
            self.ledger.append("brevet.tool_call", body, refs=[task_id] if task_id else [])
        return decision

    def failed(self) -> None:
        """Count an error against the running task's budget."""
        task_id = self._task_id()
        if task_id:
            with self._count:
                self._errors[task_id] = self._errors.get(task_id, 0) + 1

    def refuse_unguarded(self) -> None:
        """Refuse to run an agent with a tool that is not allowed by itself and
        whose calls cannot be checked."""
        policy = self.policy()
        if not policy.enforced:
            return
        loose = sorted(n for n in self.unguarded if policy.tier_of(n) not in ("read", "suggest"))
        if loose:
            raise PermissionError(
                f"refusing to run {self._agent()}: Brevet cannot check the calls to "
                f"{', '.join(loose[:5])}. Declare a tool that only looks things up under "
                f"bindings.tools.read, or guard it with agent.tool")

    # ------------------------------------------------------------ guarding

    def guard(self, fn: Callable, name: str | None = None, *,
              on_refusal: str = "raise", tool: Any = None) -> Callable:
        """``fn``, with every call checked first. A refused call raises
        ``ToolRefused`` (``on_refusal="raise"``), or returns the refusal as
        the tool's result (``"message"``), so a framework's model reads why
        and carries on. ``tool`` is the object ``fn`` belongs to, whose other
        methods may call it."""
        if _mine(fn, self):
            return fn
        called = name or _name_of(fn)
        fn, sharing = _shared(fn, self)
        whose = functools.partial(_whose, self, sharing, called)
        inside = id(tool) if tool is not None else None

        def refused(decision: Decision) -> Any:
            message = f"Refused by Brevet: {decision.reason}"
            if on_refusal == "message":
                return message
            if on_refusal == "pair":  # tools that return (content, artifact)
                return message, None
            raise ToolRefused(f"refused by Brevet: {decision.reason}")

        async def finish(started: Any, broker: ToolBroker) -> Any:
            try:
                return await started
            except Exception:
                broker.failed()
                raise

        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def guarded_async(*args, **kwargs):
                if inside in _INSIDE.get():
                    return await fn(*args, **kwargs)
                broker = whose()
                decision = broker.check(called, _args(fn, args, kwargs))
                if not decision.allowed:
                    return refused(decision)
                token = _INSIDE.set((*_INSIDE.get(), inside)) if inside is not None else None
                try:
                    return await finish(fn(*args, **kwargs), broker)
                finally:
                    if token is not None:
                        _INSIDE.reset(token)
            _mark(guarded_async, self, fn, sharing, called)
            return guarded_async

        @functools.wraps(fn)
        def guarded(*args, **kwargs):
            if inside in _INSIDE.get():
                return fn(*args, **kwargs)
            broker = whose()
            decision = broker.check(called, _args(fn, args, kwargs))
            if not decision.allowed:
                return refused(decision)
            token = _INSIDE.set((*_INSIDE.get(), inside)) if inside is not None else None
            try:
                out = fn(*args, **kwargs)
            except Exception:
                broker.failed()
                raise
            finally:
                if token is not None:
                    _INSIDE.reset(token)
            return finish(out, broker) if inspect.iscoroutine(out) else out
        _mark(guarded, self, fn, sharing, called)
        return guarded


def _whose(newest: ToolBroker, sharing: list[weakref.ref], name: str) -> ToolBroker:
    """The broker that checks this call, of the agents that share the tool:
    the one whose task is running, here or, for a tool that runs in another
    thread, anywhere. When that does not settle it, one that refuses decides.
    The guard holds on to the newest broker; an agent wrapped earlier counts
    for as long as the program keeps it."""
    brokers = [newest, *(b for b in (r() for r in sharing) if b not in (None, newest))]
    running = _BROKER.get()
    if running in brokers:
        return running
    busy = [b for b in brokers if b._active]
    if len(busy) == 1:
        return busy[0]
    candidates = busy or brokers
    return next((b for b in candidates if not b.policy().decide(name).allowed), candidates[0])


def _name_of(fn: Any) -> str:
    if getattr(fn, "__brevet_guarded__", False) and hasattr(fn, "__brevet_tool__"):
        return fn.__brevet_tool__
    inner = fn.func if isinstance(fn, functools.partial) else fn
    return str(getattr(inner, "__name__", None) or getattr(inner, "name", None)
               or type(inner).__name__)


def _mark(wrapper: Callable, broker: ToolBroker, original: Callable,
          sharing: list[weakref.ref] | None = None, name: str = "") -> None:
    if name:
        wrapper.__brevet_tool__ = name
        if not hasattr(original, "__name__"):   # a partial or an object has none to copy
            wrapper.__name__ = wrapper.__qualname__ = name
        if wrapper.__doc__ is None:   # a method can inherit its text, and a schema quotes it
            wrapper.__doc__ = inspect.getdoc(original)
    wrapper.__brevet_guarded__ = True
    wrapper.__brevet_broker__ = weakref.ref(broker)
    wrapper.__brevet_original__ = original
    wrapper.__brevet_sharing__ = sharing or [weakref.ref(broker)]


def _mine(fn: Any, broker: ToolBroker) -> bool:
    ref = getattr(fn, "__brevet_broker__", None)
    return isinstance(ref, weakref.ref) and ref() is broker


def _shared(fn: Any, broker: ToolBroker) -> tuple[Any, list[weakref.ref]]:
    """What a guard stands in front of, and the brokers that guard it: this one
    and those of the agents wrapped earlier with the same tool."""
    earlier = [r for r in getattr(fn, "__brevet_sharing__", []) if r() not in (None, broker)]
    return getattr(fn, "__brevet_original__", fn), [weakref.ref(broker), *earlier]


def _args(fn: Callable, args: tuple, kwargs: dict) -> dict[str, Any]:
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        return dict(bound.arguments)
    except (TypeError, ValueError):
        return {"args": list(args), **kwargs}


def _digest(args: dict[str, Any]) -> str:
    from brevet.canonical import object_sha256
    try:
        return object_sha256(json.loads(json.dumps(args, default=str)))
    except (TypeError, ValueError):
        return object_sha256(repr(sorted(args)))


# ------------------------------------------------------------- installing

def install(target: Any, broker: ToolBroker) -> list[str]:
    """Route the wrapped agent's tools through the broker where its framework
    allows. Safe to repeat: tools added since are guarded, guarded ones are
    left alone. Returns the names of the tools now guarded; the ones that
    cannot be are in ``broker.unguarded``."""
    names: list[str] = []
    broker.unguarded = set()
    _install(target, broker, names, set(), depth=0)
    broker.guarded = sorted(set(names))
    broker.unguarded -= set(names)
    return broker.guarded


_PLAIN = (str, bytes, int, float, bool)


def _get(obj: Any, attr: str) -> Any:
    try:
        return getattr(obj, attr, None)
    except Exception:  # noqa: BLE001 - a property may raise; treat as absent
        return None


def _set(obj: Any, attr: str, value: Any) -> bool:
    """Set an attribute, on a frozen object or a model that checks its fields
    as well. False when the object keeps its own."""
    for put in (setattr, object.__setattr__):
        try:
            put(obj, attr, value)
        except Exception:  # noqa: BLE001, S112 - each kind of object refuses in its own way
            continue
        if _get(obj, attr) is value:
            return True
    return False


def _install(target: Any, broker: ToolBroker, names: list[str], seen: set[int],
             depth: int) -> None:
    if target is None or id(target) in seen or depth > 6 or isinstance(target, _PLAIN):
        return
    seen.add(id(target))
    options = _get(target, "options")
    if options is not None and hasattr(options, "hooks"):  # Claude Agent SDK client
        _install_claude_sdk(options, broker, names)
    if hasattr(target, "hooks") and hasattr(target, "can_use_tool"):  # ClaudeAgentOptions
        _install_claude_sdk(target, broker, names)
        return   # its hook sees every call, whatever tool or server makes it
    nodes = _get(target, "nodes")
    if isinstance(nodes, dict):  # LangGraph compiled graphs, subgraphs included
        for node in nodes.values():
            bound = _get(node, "bound")
            tools = _get(bound, "tools_by_name")
            if isinstance(tools, dict):
                for tool in tools.values():
                    _guard_tool(tool, broker, names, seen, depth)
            elif isinstance(_get(bound, "nodes"), dict):
                _install(bound, broker, names, seen, depth + 1)
    if _get(target, "_function_toolset") is not None:  # Pydantic AI
        _install_pydantic_ai(target, broker, names)
        return
    for attr in ("_tools", "tools"):
        _install_tools(target, attr, broker, names, seen, depth)
    servers = _get(target, "mcp_servers")   # OpenAI Agents
    for server in servers if isinstance(servers, (list, tuple)) else []:
        if callable(_get(server, "call_tool")):
            _guard_server(server, broker, names)
    workbench = _get(target, "_workbench")  # AutoGen AgentChat
    for bench in workbench if isinstance(workbench, (list, tuple)) else [workbench]:
        if bench is None:
            continue
        before = len(names)
        _install(bench, broker, names, seen, depth + 1)
        if len(names) == before and callable(_get(bench, "call_tool")) \
                and _get(bench, "_tools") is None:   # an MCP workbench
            _guard_server(bench, broker, names)
    # nested agents: handoffs, teams, crews and the agent a runner runs
    for attr in ("handoffs", "sub_agents", "agents", "_participants", "tasks"):
        subs = _get(target, attr)
        for sub in subs.values() if isinstance(subs, dict) \
                else subs if isinstance(subs, (list, tuple)) else ():
            behind = _get(sub, "_agent_ref")   # an OpenAI Agents handoff
            for each in (sub, _get(sub, "agent"), behind() if callable(behind) else None):
                _install(each, broker, names, seen, depth + 1)
    runs = _get(target, "agent")
    if runs is not None and not inspect.isroutine(runs):
        _install(runs, broker, names, seen, depth + 1)


def _install_tools(target: Any, attr: str, broker: ToolBroker, names: list[str],
                   seen: set[int], depth: int) -> None:
    """Guard a collection of tools where the agent keeps it: a list, a tuple
    or a dict by name. A property that hands out copies keeps the originals,
    so what it holds cannot be guarded."""
    held = _get(target, attr)
    if isinstance(held, dict):
        items = {k: _guard_item(t, str(k), broker, names, seen, depth) for k, t in held.items()}
        if any(items[k] is not t for k, t in held.items()):
            held.update(items)
            _still_guarded(_get(target, attr), broker, names)
    elif isinstance(held, (list, tuple)):
        new = [_guard_item(t, None, broker, names, seen, depth) for t in held]
        if any(a is not b for a, b in zip(new, held, strict=True)):
            if isinstance(held, list):
                held[:] = new
            else:
                _set(target, attr, tuple(new))
            _still_guarded(_get(target, attr), broker, names)


def _still_guarded(held: Any, broker: ToolBroker, names: list[str]) -> None:
    for tool in (held.values() if isinstance(held, dict) else held or ()):
        if (inspect.isroutine(tool) or isinstance(tool, functools.partial)) \
                and not _mine(tool, broker):
            broker.unguarded.add(_name_of(tool))
            while _name_of(tool) in names:
                names.remove(_name_of(tool))


def _guard_item(tool: Any, key: str | None, broker: ToolBroker, names: list[str],
                seen: set[int], depth: int) -> Any:
    """One entry of a tools collection, guarded. An entry the framework or the
    model's provider runs out of reach is noted as unguarded."""
    if tool is None or isinstance(tool, _PLAIN):
        return tool
    if isinstance(tool, dict):   # a tool the provider runs, described as data
        inner = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        name = tool.get("name") or inner.get("name") or tool.get("type") or key
        broker.unguarded.add(str(name))
        return tool
    if inspect.isroutine(tool) or isinstance(tool, functools.partial):
        name = key or _name_of(tool)
        names.append(name)
        return broker.guard(tool, name, on_refusal="message")
    before = len(names)
    _guard_tool(tool, broker, names, seen, depth)
    if len(names) == before:
        if callable(tool) and not hasattr(tool, "name"):   # an object that is its own function
            names.append(_tool_name(tool, key))
            return broker.guard(tool, _tool_name(tool, key), on_refusal="message")
        broker.unguarded.add(_tool_name(tool, key))
    return tool


def _tool_name(tool: Any, key: str | None = None) -> str:
    return str(_get(tool, "name") or _get(_get(tool, "metadata"), "name") or key
               or _get(tool, "__name__") or type(tool).__name__)


def _install_pydantic_ai(agent: Any, broker: ToolBroker, names: list[str]) -> None:
    """Pydantic AI runs each tool through the function its ``Tool`` keeps
    (``function_schema.function``), whichever toolset copy the run uses, so
    that function is guarded: for the agent's own tools, for function
    toolsets passed in, and for the toolsets dynamic factories build, as
    they are built. Other toolsets, such as MCP servers, are guarded at
    ``call_tool``."""

    def guard_toolset(toolset: Any) -> None:
        tools = _get(toolset, "tools")
        if not isinstance(tools, dict):
            _guard_toolset(toolset, broker)
            return
        for name, tool in tools.items():
            schema = _get(tool, "function_schema")
            fn = _get(schema, "function")
            if callable(fn) and not _mine(fn, broker) and not _set(
                    schema, "function", broker.guard(fn, str(name), on_refusal="message")):
                broker.unguarded.add(str(name))
                continue
            names.append(str(name))

    guard_toolset(agent._function_toolset)
    for toolset in _get(agent, "_user_toolsets") or []:
        guard_toolset(toolset)
    for dynamic in _get(agent, "_dynamic_toolsets") or []:
        func = _get(dynamic, "toolset_func")
        if not callable(func) or _mine(func, broker):
            continue
        original, _sharing = _shared(func, broker)

        def built(ctx, _build=original):
            made = _build(ctx)
            if inspect.isawaitable(made):
                async def later():
                    toolset = await made
                    if toolset is not None:
                        guard_toolset(toolset)
                    return toolset
                return later()
            if made is not None:
                guard_toolset(made)
            return made
        _mark(built, broker, original)
        _set(dynamic, "toolset_func", built)
    for tool in _get(agent, "_builtin_tools") or []:   # run by the model's provider
        broker.unguarded.add(str(_get(tool, "kind") or type(tool).__name__))
    names.append("pydantic_ai:*")


def _guard_toolset(toolset: Any, broker: ToolBroker) -> None:
    call = _get(toolset, "call_tool")
    if not callable(call) or _mine(call, broker):
        return
    original, sharing = _shared(call, broker)

    async def call_tool(name, tool_args, ctx, tool, _call=original):
        owner = _whose(broker, sharing, str(name))
        if _get(_get(tool, "tool_def"), "kind") != "output":
            decision = owner.check(str(name), tool_args if isinstance(tool_args, dict) else {})
            if not decision.allowed:
                return f"Refused by Brevet: {decision.reason}"
        try:
            return await _call(name, tool_args, ctx, tool)
        except Exception:
            owner.failed()
            raise
    _mark(call_tool, broker, original, sharing)
    if not _set(toolset, "call_tool", call_tool):
        broker.unguarded.add(type(toolset).__name__)


def _guard_server(server: Any, broker: ToolBroker, names: list[str]) -> None:
    """An MCP server whose tools an agent calls through ``call_tool``. Its
    tools go by their own names, or as ``mcp__<server>__<tool>`` where the
    manifest declares them so."""
    call, label = server.call_tool, str(_get(server, "name") or type(server).__name__)
    if not _mine(call, broker):
        original, sharing = _shared(call, broker)

        async def call_tool(name, arguments=None, *args, **kwargs):
            owner, full = _whose(broker, sharing, str(name)), f"mcp__{label}__{name}"
            known = full if owner.policy().tier_of(full) else str(name)
            decision = owner.check(known, arguments if isinstance(arguments, dict) else {})
            if not decision.allowed:
                return _mcp_refusal(f"Refused by Brevet: {decision.reason}")
            try:
                out = original(name, arguments, *args, **kwargs)
                return await out if inspect.isawaitable(out) else out
            except Exception:
                owner.failed()
                raise
        _mark(call_tool, broker, original, sharing)
        if not _set(server, "call_tool", call_tool):
            broker.unguarded.add(f"mcp__{label}")
            return
    names.append(f"mcp__{label}__*")


def _mcp_refusal(message: str) -> Any:
    """A refusal as an MCP result, which the model reads."""
    try:
        from mcp.types import CallToolResult, TextContent
        return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
    except Exception:  # noqa: BLE001 - without the SDK, or with another version of its types
        raise ToolRefused(message) from None


#: Where tool objects keep the code they run: a function, or else the method
#: their framework calls. The first group with anything in it is guarded.
_CODE = (("func", "coroutine", "function", "fn", "_func", "_fn", "async_fn", "_async_fn",
          "executor"),
         ("_run", "_arun"), ("run_json",), ("call", "acall"), ("run", "arun"),
         ("invoke", "ainvoke"))


def _guard_tool(tool: Any, broker: ToolBroker, names: list[str], seen: set[int],
                depth: int) -> None:
    name = _tool_name(tool)
    invoke = _get(tool, "on_invoke_tool")
    if callable(invoke):  # OpenAI Agents function tools, agents as tools included
        if not _mine(invoke, broker):
            original, sharing = _shared(invoke, broker)

            async def on_invoke(ctx, raw, _invoke=original, _name=name):
                try:
                    args = json.loads(raw) if raw else {}
                except ValueError:
                    args = {"input": raw}
                owner = _whose(broker, sharing, _name)
                decision = owner.check(_name, args if isinstance(args, dict) else {"input": args})
                if not decision.allowed:
                    return f"Refused by Brevet: {decision.reason}"
                try:
                    out = _invoke(ctx, raw)
                    return await out if inspect.isawaitable(out) else out
                except Exception:
                    owner.failed()
                    raise
            _mark(on_invoke, broker, original, sharing)
            if not _set(tool, "on_invoke_tool", on_invoke):
                return
        names.append(name)
        _install(_get(tool, "_agent_instance"), broker, names, seen, depth + 1)
        return
    pair = _get(tool, "response_format") == "content_and_artifact"
    for group in _CODE:
        found = False
        for attr in group:
            fn = _get(tool, attr)
            if not callable(fn) or inspect.isclass(fn):
                continue
            if _mine(fn, broker) or _set(tool, attr, broker.guard(
                    fn, name, on_refusal="pair" if pair else "message", tool=tool)):
                names.append(name)
                found = True
        if found:
            return


def _install_claude_sdk(options: Any, broker: ToolBroker, names: list[str]) -> None:
    """A PreToolUse hook that applies the policy to every Claude tool call, and
    one that counts the calls that fail, where the SDK reports them."""
    try:
        from claude_agent_sdk import HookMatcher
    except ImportError:
        return

    async def pre_tool_use(input_data, tool_use_id, context):
        name = str(input_data.get("tool_name", ""))
        decision = broker.check(name, input_data.get("tool_input") or {})
        if decision.allowed:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": "ask" if decision.ask else "deny",
                                       "permissionDecisionReason": decision.reason}}

    async def after_failure(input_data, tool_use_id, context):
        broker.failed()
        return {}

    hooks, changed = dict(options.hooks or {}), False
    wanted = {"PreToolUse": pre_tool_use}
    if _FAILED in _claude_sdk_events():   # an older SDK refuses an event it does not know
        wanted[_FAILED] = after_failure
    for event, hook in wanted.items():
        _mark(hook, broker, hook)
        kept = hooks.get(event) or []
        if any(_mine(h, broker) for m in kept for h in getattr(m, "hooks", [])):
            continue
        # replaces another wrapper's hook, keeps the user's own
        others = [m for m in kept if not any(getattr(h, "__brevet_guarded__", False)
                                             for h in getattr(m, "hooks", []))]
        hooks[event], changed = [HookMatcher(matcher=None, hooks=[hook]), *others], True
    if changed:
        options.hooks = hooks
    names.append("claude_agent_sdk:*")


_FAILED = "PostToolUseFailure"


def _claude_sdk_events() -> set[str]:
    """The hook events the installed Claude Agent SDK knows."""
    from claude_agent_sdk import types

    def within(hint: Any) -> Iterator[str]:
        if isinstance(hint, str):
            yield hint
        for part in typing.get_args(hint):
            yield from within(part)
    return set(within(getattr(types, "HookEvent", None)))


# ------------------------------------------------------------- Claude Code hook

def hook_decision(event: dict[str, Any], manifest: Any, ledger: Any | None,
                  channel: str | None = None) -> dict[str, Any]:
    """The answer to one Claude Code hook event. PreToolUse: nothing when the
    call is allowed, a denial (or a request to ask the person, for a
    controlled_act call) when it is not. PostToolUse: a controlled_act call
    the person allowed is recorded as granted. ``manifest`` should be the
    released manifest and ``channel`` the released channel, as
    ``brevet.releases.released_manifest`` returns them."""
    if channel is not None:
        manifest = manifest.model_copy(update={"release": {**(manifest.release or {}),
                                                           "channel": channel}})
    policy = ToolPolicy(manifest)
    name = str(event.get("tool_name", ""))
    session = event.get("session_id")
    event_name = event.get("hook_event_name", "PreToolUse")
    if event_name == "PostToolUse":
        if policy.enforced and policy.tier_of(name) == "controlled_act" and ledger is not None:
            ledger.append("brevet.tool_call", {
                "agent": manifest.agent, "task_id": session, "tool": name,
                "tier": "controlled_act", "allowed": True, "channel": policy.channel,
                "granted_by": "the person, asked by Claude Code"},
                refs=[session] if session else [])
        return {}
    if event_name != "PreToolUse":
        return {}
    budgeted = policy.max_calls is not None and ledger is not None
    broker = ToolBroker(lambda: manifest, ledger, record="all" if budgeted else "act")
    made = sum(1 for e in ledger.read("brevet.tool_call")
               if e["body"].get("task_id") == session and e["body"].get("allowed")) \
        if budgeted and session else 0
    if session:
        with broker.running(str(session), calls=made):
            decision = broker.check(name, event.get("tool_input") or {})
    else:
        decision = broker.check(name, event.get("tool_input") or {})
    if decision.allowed:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "ask" if decision.ask else "deny",
                                   "permissionDecisionReason": f"Brevet: {decision.reason}"}}
