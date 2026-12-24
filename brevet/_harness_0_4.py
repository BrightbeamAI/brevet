"""How 0.4.0 described a live agent, kept for the locks it wrote.

A release locks digests of what the agent was made of. 0.5.0 describes more of
it, so its digests differ for the same agent. A lock written by 0.4.0 is
compared with the description 0.4.0 would have given, and the next release
locks the new one. Nothing here changes any more.
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import inspect
from typing import Any

from brevet.canonical import object_sha256
from brevet.harness import _get, _is_library, _qualname, _redact
from brevet.models import HarnessComponent

_INSTRUCTIONS = ("instructions", "system_prompt", "system_message", "instruction")
_SETTINGS = ("model_settings", "temperature", "max_turns", "max_iterations",
             "permission_mode", "allowed_tools", "disallowed_tools", "output_type",
             "setting_sources")
_SUBAGENTS = ("handoffs", "sub_agents", "agents")
_TOOL_FUNCTIONS = ("func", "fn", "function", "coroutine", "async_fn", "_func", "_fn",
                   "__wrapped__")


def _source(fn: Any) -> str:
    if isinstance(fn, functools.partial):
        # bound arguments by type and value, since a memory address changes
        return (_source(fn.func) + object_sha256(_plain(list(fn.args)))
                + object_sha256(_plain(dict(fn.keywords))))
    if _is_library(fn):
        return _qualname(fn)  # a library upgrade is recorded under env
    try:
        return inspect.getsource(fn)
    except (OSError, TypeError):
        return _qualname(fn)


def _plain(value: Any, depth: int = 0) -> Any:
    """A deterministic, JSON-able description of a value for hashing. It does
    not recurse into arbitrary objects, whose state may change from run to
    run; it records their type instead."""
    if depth > 6:
        return "..."
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(v, depth + 1) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_plain(v, depth + 1) for v in value), key=repr)
    if isinstance(value, dict):
        return {str(k): _plain(v, depth + 1) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, type):
        schema = getattr(value, "model_json_schema", None)
        if callable(schema):
            with contextlib.suppress(Exception):  # fall back to the name
                return _plain(schema(), depth + 1)
        return {"type": _qualname(value)}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        with contextlib.suppress(Exception):  # not every model_dump takes mode
            return _plain(dump(mode="json"), depth + 1)
    if dataclasses.is_dataclass(value):  # field by field; asdict would deep-copy
        return _plain({f.name: getattr(value, f.name, None)
                       for f in dataclasses.fields(value)}, depth + 1)
    if callable(value):
        return {"callable": _qualname(value), "source": _source(value)}
    return {"type": _qualname(type(value))}


def _tool_function(tool: Any) -> Any:
    """The user's function behind a tool object, where the framework keeps it."""
    if inspect.isfunction(tool):
        return tool
    for attr in _TOOL_FUNCTIONS:
        fn = _get(tool, attr)
        if inspect.isfunction(fn) or isinstance(fn, functools.partial):
            return fn
    return None


def _instruction_text(value: Any) -> Any:
    """Instructions as text, from the shapes frameworks keep them in."""
    if isinstance(value, (list, tuple)):
        return [_instruction_text(v) for v in value]
    if isinstance(value, (str, dict)) or value is None:
        return value
    for attr in ("instruction", "content", "text", "function"):
        inner = _get(value, attr)
        if inner is not None and inner is not value:
            return _instruction_text(inner)
    if callable(value):
        return _source(value)
    return _plain(value)


def _tools_of(holder: Any) -> list[Any]:
    """Tools from the places frameworks keep them: a tools list or dict,
    AutoGen's private list and workbenches, a Pydantic AI toolset, and the
    tool nodes of a LangGraph graph."""
    found: list[Any] = []
    for value in (_get(holder, "tools"), _get(holder, "_tools"),
                  _get(_get(holder, "_function_toolset"), "tools")):
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, (list, tuple, set)):
            found += [t for t in value if not isinstance(t, (str, bytes, int, float))]
    benches = _get(holder, "_workbench")
    for bench in benches if isinstance(benches, (list, tuple)) else [benches]:
        tools = _get(bench, "_tools") if bench is not None else None
        if isinstance(tools, (list, tuple)):
            found += list(tools)
    nodes = _get(holder, "nodes")
    if isinstance(nodes, dict):
        for node in nodes.values():
            by_name = _get(_get(node, "bound"), "tools_by_name")
            if isinstance(by_name, dict):
                found += list(by_name.values())
    unique: dict[int, Any] = {}
    for tool in found:
        unique.setdefault(id(tool), tool)
    return list(unique.values())


def _describe(target: Any) -> list[HarnessComponent]:
    out: dict[str, HarnessComponent] = {}

    def add(cid: str, value: Any, detail: str = "") -> None:
        cid = f"agent:{cid}"
        if cid not in out:
            out[cid] = HarnessComponent(component_id=cid, kind="agent",
                                        digest=object_sha256(_redact(_plain(value))),
                                        detail=detail[:120])

    if inspect.isfunction(target) or inspect.ismethod(target) or inspect.isbuiltin(target) \
            or isinstance(target, functools.partial):
        add("code", _source(target), _qualname(target))
        return list(out.values())

    for holder in (target, _get(target, "options")):  # Claude Agent SDK keeps settings in options
        if holder is None:
            continue
        for attr in _INSTRUCTIONS:
            value = _get(holder, attr)
            if isinstance(value, (str, dict)) and value:
                add("instructions", value, attr)
            elif callable(value) and not _is_library(value):  # not a framework method
                add("instructions", _source(value), attr)
        for attr in ("_instructions", "_system_prompts", "_system_prompt_functions",
                     "_system_messages"):  # Pydantic AI and AutoGen keep them here
            value = _get(holder, attr)
            if value:
                add(f"instructions:{attr.strip('_')}", _instruction_text(value), attr)
        model = (_get(holder, "model") or _get(holder, "model_name") or _get(holder, "_model")
                 or _get(holder, "_model_client"))
        if model is not None:
            config = _get(model, "_raw_config")
            name = model if isinstance(model, str) else (
                _get(model, "model") or _get(model, "model_name")
                or (config.get("model") if isinstance(config, dict) else None)
                or _qualname(type(model)))
            add("model", str(name), str(name))
        for attr in (*_SETTINGS, "_output_type", "_max_tool_iterations", "_reflect_on_tool_use"):
            value = _get(holder, attr)
            if (value is not None and not callable(value)) or isinstance(value, type):
                add(f"settings:{attr.strip('_')}", value, attr)
        for guarded in _tools_of(holder):
            tool = getattr(guarded, "__brevet_original__", guarded)
            name = str(_get(tool, "name") or _get(tool, "_name") or _get(tool, "__name__")
                       or _qualname(type(tool)))
            schema = next((s for s in (_get(tool, "params_json_schema"), _get(tool, "args_schema"),
                                       _get(tool, "parameters"), _get(tool, "input_schema"),
                                       _get(tool, "inputSchema"), _get(tool, "json_schema"),
                                       _get(_get(tool, "function_schema"), "json_schema"),
                                       _get(tool, "_args_type"))
                           if s is not None and not inspect.ismethod(s)), None)
            described = {"name": name,
                         "description": (_get(tool, "description") or _get(tool, "_description")
                                         or inspect.getdoc(tool)),
                         "schema": _plain(schema)}
            fn = _tool_function(tool)
            if fn is not None and not _is_library(fn):
                described["code"] = _source(fn)
            add(f"tool:{name}", described, name)
        servers = _get(holder, "mcp_servers")
        if isinstance(servers, dict):
            for name, cfg in servers.items():
                add(f"mcp:{name}", cfg, str(name))
        elif isinstance(servers, (list, tuple)):
            for server in servers:
                name = str(_get(server, "name") or _qualname(type(server)))
                add(f"mcp:{name}", _get(server, "params") or server, name)
        for attr in (*_SUBAGENTS, "_handoffs"):
            subs = _get(holder, attr)
            names = list(subs) if isinstance(subs, dict) else None
            if isinstance(subs, dict):
                subs = list(subs.values())
            if isinstance(subs, (list, tuple)) and subs:
                described = [{"name": str((names[i] if names else None) or _get(s, "name")
                                          or _get(s, "role") or _qualname(type(s))),
                              "role": _get(s, "role"), "goal": _get(s, "goal"),
                              "description": _get(s, "description"),
                              "instructions": _instruction_text(
                                  _get(s, "instructions") or _get(s, "prompt")
                                  or _get(s, "backstory") or _get(s, "system_message")),
                              "tools": _plain(_get(s, "tools")),
                              "model": _plain(_get(s, "model"))}
                             for i, s in enumerate(subs)]
                add(f"subagents:{attr.strip('_')}", described, f"{len(subs)} {attr.strip('_')}")

    nodes = _get(target, "nodes")
    if isinstance(nodes, dict):  # LangGraph: the code of each node you wrote
        for name, node in nodes.items():
            bound = _get(node, "bound")
            fn = _get(bound, "func") or _get(bound, "afunc")
            if callable(fn) and not _is_library(fn):
                add(f"node:{name}", _source(fn), str(name))
    get_graph = _get(target, "get_graph")
    if callable(get_graph):
        with contextlib.suppress(Exception):  # graph structure is optional
            graph = get_graph()
            nodes_ = sorted(str(n) for n in getattr(graph, "nodes", {}))
            edges = sorted((str(e.source), str(e.target)) for e in getattr(graph, "edges", []))
            add("graph", {"nodes": nodes_, "edges": edges}, f"{len(nodes_)} nodes")

    if not out:  # a library class is named, so its upgrades are recorded under env
        cls = type(target)
        add("class", _source(cls), _qualname(cls))
    return sorted(out.values(), key=lambda c: c.component_id)
