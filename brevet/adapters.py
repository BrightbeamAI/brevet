"""Framework adapters.

Brevet binds to whatever you already build on. Every supported framework
exposes the same seam (invoke with a task, observe a trace, intercept the
human-facing output), and an adapter is nothing more than that seam mapping.

Built-in adapters (auto-detected from the wrapped object's class/module):

    callable            any fn(task[, context]) -> str
    langgraph           compiled LangGraph apps (.stream / .invoke)
    deepagents          create_deep_agent() agents
    claude_agent_sdk    Claude Agent SDK clients (async .query)
    autogen             AutoGen AgentChat (.run) / classic (.generate_reply)
    llamaindex          LlamaIndex agents (.chat / async .run)
    pydantic_ai         Pydantic AI Agent (.run_sync)
    google_adk          Google ADK runners (.run / InMemoryRunner)
    crewai              CrewAI Crew (.kickoff)
    openai_agents       OpenAI Agents SDK Agent (via agents.Runner)

Community frameworks register in one line:

    @brevet.register_adapter("myframework", prefixes=("myframework",))
    class MyAdapter(BaseAdapter):
        def invoke(self, task, context): ...

Adapters are duck-typed and defensive: they try the framework's stable public
entry points in order and raise a clear error naming the seam if none fit.
Execution stays in your framework. The only change Brevet makes to the
wrapped object is to route its declared tools through the tool broker
(``brevet.broker``), so each call is checked against the manifest.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import weakref
from collections.abc import Awaitable, Callable
from typing import Any

Trace = list[dict[str, Any]]


class AdapterError(RuntimeError):
    pass


class _Loops(threading.local):
    """The event loops one wrapped agent runs on: one for each thread that calls
    it. A loop stays from one task to the next, so the connections and the
    background tasks an async agent opened are still there, and calls from
    several threads do not wait for each other."""

    loop: _Idle | None = None
    helper: _Helper | None = None

    def run(self, work: Callable[[], Awaitable[Any]]) -> Any:
        async def main() -> Any:
            return await work()
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if self.loop is None:
                self.loop = _Idle()
            return _complete(self.loop.loop, main())
        # called from within a running loop, which cannot run another call
        if self.helper is None:
            self.helper = _Helper()
        return self.helper.run(main())


class _Idle:
    """An event loop that runs only while a call does."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        weakref.finalize(self, _end, self.loop)


def _end(loop: asyncio.AbstractEventLoop) -> None:
    """Close a loop whose agent is gone, and what the agent left running on it."""
    if loop.is_running() or loop.is_closed():
        return
    try:
        asyncio.get_running_loop()
        return   # a loop cannot be run from within another; it is dropped as it is
    except RuntimeError:
        pass
    left = asyncio.all_tasks(loop)
    for task in left:
        task.cancel()

    async def finish() -> None:
        await asyncio.gather(*left, return_exceptions=True)
        await loop.shutdown_asyncgens()

    loop.run_until_complete(finish())
    loop.close()


def _complete(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    task = loop.create_task(coro)
    try:
        return loop.run_until_complete(task)
    except BaseException:
        if not task.done():   # interrupted from outside
            task.cancel()
            loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
        raise


class _Helper:
    """A thread with an event loop of its own, for a caller whose thread runs
    one already. A call keeps the context of whoever makes it, which says which
    task a tool call belongs to."""

    def __init__(self) -> None:
        loop = self.loop = asyncio.new_event_loop()
        threading.Thread(target=_serve, args=(loop,), name="brevet-agent", daemon=True).start()
        # when the program ends, the thread simply ends with it
        weakref.finalize(self, loop.call_soon_threadsafe, loop.stop).atexit = False

    def run(self, coro: Any) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result()
        except BaseException:
            future.cancel()
            raise


def _serve(loop: asyncio.AbstractEventLoop) -> None:
    loop.run_forever()
    _end(loop)


def _block_text(item: Any) -> str | None:
    """The text of one content block, "" for a block of another type, or None
    for something that is no content block."""
    text, kind = (item.get("text"), item.get("type")) if isinstance(item, dict) \
        else (getattr(item, "text", None), getattr(item, "type", None))
    if isinstance(text, str):
        return text
    return "" if isinstance(kind, str) else None


def _text_of(obj: Any) -> str:
    """Best-effort extraction of the human-facing text from a framework result."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, (list, tuple)) and obj:   # a message in several blocks
        blocks = [_block_text(item) for item in obj]
        if all(b is not None for b in blocks) and any(blocks):
            return "".join(b for b in blocks if b)
    for attr in ("final_output", "output", "response", "content", "raw", "data", "result", "text"):
        if hasattr(obj, attr):
            val = getattr(obj, attr)
            if isinstance(val, str) and val:
                return val
            if val is not None and not callable(val):
                return _text_of(val) if not isinstance(val, (int, float, bool)) else str(val)
    if isinstance(obj, dict):
        msgs = obj.get("messages")
        if msgs:
            return _text_of(msgs[-1])
        for key in ("output", "response", "content", "result"):
            if key in obj:
                return _text_of(obj[key])
    if isinstance(obj, (list, tuple)) and obj:
        return _text_of(obj[-1])
    return str(obj)


class BaseAdapter:
    """The whole adapter contract: one method."""

    name = "base"

    def __init__(self, target: Any):
        self.target = target

    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        raise NotImplementedError

    def run_async(self, work: Callable[[], Any]) -> Any:
        """The result of ``work()``, called and awaited on an event loop that
        stays with this agent, for a target whose entry point is asynchronous."""
        async def go() -> Any:
            started = work()
            return await started if inspect.isawaitable(started) else started
        return self.__dict__.setdefault("_loops", _Loops()).run(go)

    def takes_context(self) -> bool:
        """Whether the agent receives the context dict, and with it the
        governed rules Brevet serves for each task."""
        return False

    def inventory(self) -> list:
        """The wrapped agent's components for the harness bill of materials
        (digests and labels only). Override for a more precise inventory."""
        from brevet.harness import describe_agent
        return describe_agent(self.target, framework=self.name,
                              memory=self.__dict__.setdefault("_built_with", {}))

    def _fail(self, tried: list[str]) -> tuple[str, Trace]:
        raise AdapterError(
            f"brevet[{self.name}]: could not find an entry point on "
            f"{type(self.target).__name__} (tried: {', '.join(tried)}). "
            f"Wrap a lower-level object, or register a custom adapter: "
            f"brevet.register_adapter(...)"
        )


# --------------------------------------------------------------- registry

_REGISTRY: dict[str, type[BaseAdapter]] = {}
_PREFIXES: list[tuple[str, str]] = []  # (module_prefix, adapter_name)


def register_adapter(name: str, *, prefixes: tuple[str, ...] = ()) -> Callable:
    def deco(cls: type[BaseAdapter]) -> type[BaseAdapter]:
        cls.name = name
        _REGISTRY[name] = cls
        for p in prefixes:
            _PREFIXES.append((p, name))
        return cls
    return deco


def get_adapter(name: str) -> type[BaseAdapter]:
    if name not in _REGISTRY:
        raise AdapterError(f"unknown adapter '{name}'; known: {sorted(_REGISTRY)}")
    return _REGISTRY[name]


def detect(target: Any) -> str:
    """Auto-detect the right adapter from the class hierarchy's modules."""
    modules: list[str] = []
    for cls in type(target).__mro__:
        modules.append(getattr(cls, "__module__", "") or "")
    # A plain function's module is wherever the user defined it, which says
    # nothing about the framework (a user module named `agents` is not the
    # OpenAI Agents SDK), so only framework objects contribute their module.
    if not (inspect.isfunction(target) or inspect.ismethod(target)
            or inspect.isbuiltin(target)):
        modules.append(getattr(target, "__module__", "") or "")
    # longest prefix wins (e.g. 'google.adk' beats 'google')
    best: tuple[int, str] | None = None
    for prefix, name in _PREFIXES:
        for mod in modules:
            if (mod == prefix or mod.startswith(prefix + ".")) and (
                    best is None or len(prefix) > best[0]):
                best = (len(prefix), name)
    if best:
        return best[1]
    if callable(target):
        return "callable"
    raise AdapterError(
        f"brevet could not auto-detect a framework for {type(target).__name__}; "
        f"pass adapter=<name>, one of {sorted(_REGISTRY)}"
    )


# --------------------------------------------------------------- adapters

def _accepts_context(fn: Callable) -> bool:
    """True if fn can be called positionally as fn(task, context)."""
    try:
        params = list(inspect.signature(fn).parameters.values())
    except (ValueError, TypeError):  # some builtins have no signature
        return False
    positional = [p for p in params
                  if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    return len(positional) >= 2 or any(p.kind == p.VAR_POSITIONAL for p in params)


@register_adapter("callable")
class CallableAdapter(BaseAdapter):
    def takes_context(self) -> bool:
        return _accepts_context(self.target)

    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        fn = self.target
        # The arity is settled before the call, so the user's function runs
        # once and its own errors reach the caller unchanged.
        args = (task, context) if _accepts_context(fn) else (task,)

        async def collect(pieces: Any) -> str:
            return "".join([_text_of(piece) async for piece in pieces])

        if inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(
                getattr(fn, "__call__", None)):  # noqa: B004 - an object whose call is async
            out = self.run_async(lambda: fn(*args))
        else:
            out = fn(*args)
            if inspect.isawaitable(out):
                started = out
                out = self.run_async(lambda: started)
        if inspect.isasyncgen(out):
            stream = out
            out = self.run_async(lambda: collect(stream))
        elif inspect.isgenerator(out):   # an agent that streams its answer
            out = "".join(_text_of(piece) for piece in out)
        return _text_of(out), [{"step": "invoke", "input": task}]


@register_adapter("langgraph", prefixes=("langgraph",))
class LangGraphAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        payload = {"messages": [("user", task)]}
        if hasattr(self.target, "stream"):
            trace: Trace = []
            final: Any = None
            # stream_mode="values": each chunk is the full state; the last
            # chunk is the final state carrying the answer.
            for state in self.target.stream(payload, stream_mode="values"):
                trace.append({"step": "state", "data": str(state)[:2000]})
                final = state
            return _text_of(final), trace
        if hasattr(self.target, "invoke"):
            result = self.target.invoke(payload)
            return _text_of(result), [{"step": "invoke"}]
        return self._fail(["stream", "invoke"])


@register_adapter("deepagents", prefixes=("deepagents",))
class DeepAgentsAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        if hasattr(self.target, "invoke"):
            result = self.target.invoke({"messages": [{"role": "user", "content": task}]})
            msgs = result.get("messages", []) if isinstance(result, dict) else []
            return _text_of(result), [{"step": "invoke", "n_messages": len(msgs)}]
        return self._fail(["invoke"])


@register_adapter("claude_agent_sdk", prefixes=("claude_agent_sdk", "claude_code_sdk"))
class ClaudeAgentSDKAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        client = self.target

        async def _go() -> tuple[str, Trace]:
            trace: Trace = []
            texts: list[str] = []
            final = None
            if hasattr(client, "connect"):
                await client.connect()
            await client.query(task)
            async for message in client.receive_response():
                trace.append({"step": type(message).__name__})
                for block in getattr(message, "content", []) or []:
                    text = getattr(block, "text", None)
                    if text:
                        texts.append(text)
                if type(message).__name__ == "ResultMessage":
                    final = getattr(message, "result", None)
                    break
            # the result is the answer; what came before it is the work on it
            return (final or "\n".join(texts), trace)

        if hasattr(client, "query") and hasattr(client, "receive_response"):
            return self.run_async(_go)
        return self._fail(["query/receive_response (ClaudeSDKClient)"])


@register_adapter("autogen", prefixes=("autogen", "autogen_agentchat", "autogen_core"))
class AutoGenAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        t = self.target
        if hasattr(t, "run"):  # autogen-agentchat AssistantAgent / teams
            result = self.run_async(lambda: t.run(task=task))
            msgs = getattr(result, "messages", []) or []
            trace = [{"step": "message", "source": getattr(m, "source", "?")} for m in msgs]
            return _text_of(msgs[-1] if msgs else result), trace
        if hasattr(t, "generate_reply"):  # classic ConversableAgent
            reply = t.generate_reply(messages=[{"role": "user", "content": task}])
            if inspect.isawaitable(reply):
                started = reply
                reply = self.run_async(lambda: started)
            return _text_of(reply), [{"step": "generate_reply"}]
        return self._fail(["run", "generate_reply"])


@register_adapter("llamaindex", prefixes=("llama_index",))
class LlamaIndexAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        t = self.target
        if hasattr(t, "chat"):  # AgentRunner / ReActAgent
            resp = t.chat(task)
            return _text_of(resp), [{"step": "chat"}]
        if hasattr(t, "run"):  # AgentWorkflow / newer workflow agents
            result = self.run_async(lambda: t.run(user_msg=task))
            return _text_of(result), [{"step": "run"}]
        if hasattr(t, "query"):  # query engines
            return _text_of(t.query(task)), [{"step": "query"}]
        return self._fail(["chat", "run", "query"])


@register_adapter("pydantic_ai", prefixes=("pydantic_ai",))
class PydanticAIAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        t = self.target
        if inspect.iscoroutinefunction(getattr(t, "run", None)):
            result, step = self.run_async(lambda: t.run(task)), "run"
        elif hasattr(t, "run_sync"):
            result, step = t.run_sync(task), "run_sync"
        else:
            return self._fail(["run", "run_sync"])
        usage = getattr(result, "usage", None)
        return _text_of(result), [{"step": step,
                                   "usage": str(usage() if callable(usage) else usage)[:500]}]


@register_adapter("google_adk", prefixes=("google.adk",))
class GoogleADKAdapter(BaseAdapter):
    """A Google ADK runner. Each task gets a session of its own, unless the
    context names one (``session_id``, ``user_id``)."""

    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        t = self.target
        who = {"user_id": str(context.get("user_id", "brevet")),
               "session_id": str(context.get("session_id", context.get("task_id", "brevet")))}
        if hasattr(t, "run_async") and hasattr(t, "session_service"):
            return self._read(self.run_async(lambda: self._events(who, task)))
        if hasattr(t, "run"):
            try:
                events = t.run(**who, new_message=self._message(task))
            except TypeError:
                events = t.run(task)
            return self._read(list(events))
        return self._fail(["run_async and session_service (Runner/InMemoryRunner)", "run"])

    @staticmethod
    def _message(task: str) -> Any:
        try:
            from google.genai import types
        except ImportError:
            return task
        return types.Content(role="user", parts=[types.Part(text=task)])

    async def _events(self, who: dict[str, str], task: str) -> list[Any]:
        sessions, app = self.target.session_service, {"app_name": self.target.app_name}

        async def ask(method: Any) -> Any:   # a session service was synchronous once
            out = method(**app, **who)
            return await out if inspect.isawaitable(out) else out

        if await ask(sessions.get_session) is None:
            await ask(sessions.create_session)
        return [event async for event in self.target.run_async(
            **who, new_message=self._message(task))]

    @staticmethod
    def _read(events: list[Any]) -> tuple[str, Trace]:
        """The text of the final responses, or all text where none is final."""
        def text(event: Any) -> str:
            parts = getattr(getattr(event, "content", None), "parts", None) or []
            return "".join(p.text for p in parts if getattr(p, "text", None)
                           and not getattr(p, "thought", None))

        whole = [e for e in events if not getattr(e, "partial", None)]
        final = [e for e in whole if callable(getattr(e, "is_final_response", None))
                 and e.is_final_response()]
        texts = [found for e in final or whole if (found := text(e))]
        return "\n".join(texts), [{"step": type(e).__name__} for e in events]


@register_adapter("crewai", prefixes=("crewai",))
class CrewAIAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        t = self.target
        if hasattr(t, "kickoff"):
            result = t.kickoff(inputs={"task": task, "input": task})
            return _text_of(result), [{"step": "kickoff"}]
        return self._fail(["kickoff"])


@register_adapter("openai_agents", prefixes=("agents.agent",))
class OpenAIAgentsAdapter(BaseAdapter):
    def invoke(self, task: str, context: dict[str, Any]) -> tuple[str, Trace]:
        try:
            from agents import Runner  # openai-agents SDK
        except ImportError as e:
            raise AdapterError("brevet[openai_agents]: `pip install openai-agents`") from e
        result = self.run_async(lambda: Runner.run(self.target, task))
        items = getattr(result, "new_items", []) or []
        return _text_of(result), [{"step": type(i).__name__} for i in items]
