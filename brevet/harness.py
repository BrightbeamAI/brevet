"""The harness bill of materials and the drift check.

A release locks the learned capabilities and, beside them, the harness the
agent runs with:

    files   the files the manifest names in ``bindings.harness_files``:
            prompts, skills, tool code, MCP configuration, anything whose
            change alters what the agent does
    agent   what the live agent object exposes: its code, instructions,
            model and settings, tools (with their descriptions and input
            schemas), MCP servers, sub-agents and graph structure
    env     the versions of Brevet, Python and the agent framework's
            libraries

What is kept is a digest and a short label. Code from Python itself, or from the
framework packages whose versions ``env`` records, is recorded by name, so a
framework upgrade shows up under ``env``. Any other code, your own installed
packages included, is hashed. Secret values (API keys, passwords, tokens in
``env`` and ``headers`` maps) count by name.

What code was built with counts as well: the variables a function closes
over, its default arguments, and the attributes of an object of your own
class, such as the prompt a factory was given. Each is a component of its own
(``agent:bound:prompt``, ``agent:state:limit``), taken as it was when the
agent was wrapped, so a counter or a history that changes while the agent
works is no change to the agent. A value that differs from one start of the
program to the next can be left out by name under
``runtime_safety.harness.ignore``, a list of component ids or patterns.

Before each run the wrapper takes the same inventory again and compares it
with the release. Outside the shadow channel, a file or agent component that
changed without a release stops the run; library changes are recorded but do
not stop it, unless the manifest's ``runtime_safety.harness`` says otherwise.
Each distinct drift is recorded once as a ``brevet.drift`` envelope.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import enum
import fnmatch
import functools
import hashlib
import inspect
import os
import re
import sys
import sysconfig
import uuid
from collections.abc import Iterator
from importlib import metadata
from pathlib import Path
from typing import Any

from brevet.canonical import object_sha256
from brevet.models import AgentManifest, CapabilitiesLock, HarnessComponent
from brevet.workdir import TEMPORARY

#: Distributions whose versions describe each framework's runtime.
FRAMEWORK_DISTRIBUTIONS: dict[str, tuple[str, ...]] = {
    "langgraph": ("langgraph", "langgraph-prebuilt", "langgraph-checkpoint", "langchain-core",
                  "langchain"),
    "deepagents": ("deepagents", "langgraph", "langgraph-prebuilt", "langgraph-checkpoint",
                   "langchain-core", "langchain"),
    "claude_agent_sdk": ("claude-agent-sdk",),
    "autogen": ("autogen-agentchat", "autogen-core", "autogen-ext"),
    "llamaindex": ("llama-index-core", "llama-index"),
    "pydantic_ai": ("pydantic-ai", "pydantic-ai-slim", "pydantic-graph"),
    "google_adk": ("google-adk", "google-genai"),
    "crewai": ("crewai", "crewai-tools"),
    "openai_agents": ("openai-agents", "openai"),
}
SCHEME = 2   # how this version describes a component
DEFAULT_POLICY = {"on_drift": "block", "env": "record"}
_ALLOWED_POLICY = {"on_drift": ("block", "record"), "env": ("record", "block")}
MAX_FILES = 5000
_SKIP_DIRS = {".brevet", ".git", "__pycache__", "node_modules", ".venv", "venv"}
_SKIP_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
_CACHE_FROM = 1 << 20   # hash small files every time; cache only large ones
_DIGESTS: dict[tuple[str, int, int, int, int], str] = {}

_INSTRUCTIONS = ("instructions", "system_prompt", "system_message", "instruction")
_PRIVATE_INSTRUCTIONS = ("_instructions", "_system_prompts", "_system_prompt_functions",
                         "_system_messages")   # Pydantic AI and AutoGen keep them here
_SETTINGS = ("model_settings", "temperature", "max_turns", "max_iterations",
             "permission_mode", "allowed_tools", "disallowed_tools", "output_type",
             "setting_sources", "_output_type", "_max_tool_iterations", "_reflect_on_tool_use")
_UNORDERED = {"allowed_tools", "disallowed_tools", "setting_sources"}
_SUBAGENTS = ("handoffs", "sub_agents", "agents", "_handoffs", "_participants")
_SCHEMAS = ("params_json_schema", "args_schema", "parameters", "input_schema", "inputSchema",
            "json_schema", "_args_type")
_ENV_MAPS = {"env", "headers", "extra_headers", "default_headers", "http_headers"}
_SECRET = re.compile(r"(^|_)(api_?key|access_token|auth_token|refresh_token|secret|"
                     r"client_secret|password|passwd|authorization|bearer)$", re.IGNORECASE)
_ENV_SECRET = re.compile(r"(^|[_-])(token|pat|key|secret|password|passwd|authorization|"
                         r"bearer|credentials?)$", re.IGNORECASE)
_STDLIB = tuple(sorted({str(Path(p).resolve()) for key in ("stdlib", "platstdlib")
                        if (p := sysconfig.get_paths().get(key))}))
_FRAMEWORK: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "brevet_framework", default=None)
#: What each object was built with when it was first described, by id; the
#: object is kept beside it, so the id stays its own.
Memory = dict[Any, tuple[Any, Any]]
_BUILT_WITH: contextvars.ContextVar[Memory | None] = contextvars.ContextVar(
    "brevet_built_with", default=None)
_SOURCES: dict[Any, str] = {}   # the text of each code object as first read


# ------------------------------------------------------------- digests

def lock_digest(lock: CapabilitiesLock) -> str:
    """The digest a release records for its lock. A lock with no harness
    section keeps the digest earlier releases used."""
    caps = [r.model_dump() for r in lock.resolved]
    if not lock.harness and not lock.harness_sources:
        return object_sha256(caps)
    return object_sha256({"agent": lock.agent, "agent_version": lock.agent_version,
                          "capabilities": caps,
                          "harness": [h.model_dump(exclude={"scheme"} if h.scheme == 1 else None)
                                      for h in lock.harness],
                          "harness_sources": sorted(lock.harness_sources)})


def _file_digest(path: Path) -> str:
    st = path.stat()
    # an edit can restore a file's size and mtime; its ctime moves on
    key = (str(path), st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
    if st.st_size >= _CACHE_FROM and key in _DIGESTS:
        return _DIGESTS[key]
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    digest = "sha256:" + h.hexdigest()
    if st.st_size >= _CACHE_FROM:
        if len(_DIGESTS) > 10_000:
            _DIGESTS.clear()
        _DIGESTS[key] = digest
    return digest


def _qualname(obj: Any) -> str:
    mod = getattr(obj, "__module__", "") or ""
    name = getattr(obj, "__qualname__", None) or getattr(obj, "__name__", None) \
        or type(obj).__qualname__
    return f"{mod}.{name}" if mod else str(name)


@functools.cache
def _library_files(framework: str | None) -> frozenset[str]:
    """Source files of the packages whose versions ``env`` records: Brevet
    and the framework's own distributions."""
    out: set[str] = set()
    for dist in ("brevet", *FRAMEWORK_DISTRIBUTIONS.get(framework or "", ())):
        try:
            found = metadata.distribution(dist)
        except metadata.PackageNotFoundError:
            continue
        for f in found.files or ():
            if f.suffix == ".py":
                with contextlib.suppress(OSError, ValueError):
                    out.add(str(Path(str(found.locate_file(f))).resolve()))
    return frozenset(out)


def _is_library(obj: Any) -> bool:
    """True for code from Python itself or from a package whose version the
    ``env`` components record, so its changes arrive as recorded upgrades.
    Any other code, the user's own installed packages included, is not."""
    target = obj.func if isinstance(obj, functools.partial) else obj
    target = getattr(target, "__func__", target)  # bound methods
    if not (inspect.isclass(target) or inspect.isfunction(target)
            or inspect.ismethod(target) or inspect.isbuiltin(target)):
        target = type(target)
    module = inspect.getmodule(target)
    if module is None:
        return False
    name = getattr(module, "__name__", "")
    if name == "builtins" or name in sys.builtin_module_names:
        return True
    file = getattr(module, "__file__", None)
    if not file:
        return False
    path = Path(file).resolve()
    if "site-packages" in path.parts or "dist-packages" in path.parts:
        return str(path) in _library_files(_FRAMEWORK.get())
    return any(str(path).startswith(root + os.sep) for root in _STDLIB)


def _is_own(obj: Any) -> bool:
    """True for code of the project itself: it comes neither with Python nor
    from an installed package. Only such objects are looked into, since the
    state of a client or a connection changes while it works."""
    cls = obj if inspect.isclass(obj) else type(obj)
    module = inspect.getmodule(cls)
    if module is None or getattr(module, "__name__", "") == "__main__":
        return True
    file = getattr(module, "__file__", None)
    if not file:
        return False
    path = Path(file).resolve()
    return not ({"site-packages", "dist-packages"} & set(path.parts)
                or any(str(path).startswith(root + os.sep) for root in _STDLIB))


@contextlib.contextmanager
def _remembering(memory: Memory | None) -> Iterator[Memory]:
    """Describe objects with what they were built with, as ``memory`` has it
    from an earlier description."""
    current = _BUILT_WITH.get()
    if memory is None and current is not None:
        yield current
        return
    token = _BUILT_WITH.set({} if memory is None else memory)
    try:
        yield _BUILT_WITH.get() or {}
    finally:
        _BUILT_WITH.reset(token)


def source_digest(fn: Any) -> str:
    """The digest of a function, class or callable object and of everything it
    was built with."""
    with _remembering(None):
        return object_sha256(_source(fn))


def _unguarded(fn: Any) -> Any:
    """What stands behind the tool broker's guard: guarding a tool is no change
    to it."""
    return getattr(fn, "__brevet_original__", fn)


def _text(fn: Any) -> str:
    """The source of a function or class. It is read once: when its file
    changes while the program runs, the running code does not."""
    if _is_library(fn):
        return _qualname(fn)  # a library upgrade is recorded under env
    code = getattr(inspect.unwrap(getattr(fn, "__func__", fn)), "__code__", None) or fn
    if code not in _SOURCES:
        try:
            _SOURCES[code] = inspect.getsource(fn)
        except (OSError, TypeError):
            _SOURCES[code] = _qualname(fn)
    return _SOURCES[code]


def _class_text(cls: type) -> str:
    """The source of a class, and of the classes of your own it builds on."""
    return "\n".join(_text(c) for c in cls.__mro__ if c is cls or _is_own(c))


def _source(fn: Any) -> str:
    """A function's source with a digest of what it was built with."""
    fn = _unguarded(fn)
    if isinstance(fn, functools.partial):
        return _source(fn.func) + object_sha256(_redact(dict(_bound(fn))))
    if not (inspect.isroutine(fn) or inspect.isclass(fn)):   # an object called as a function
        return _class_text(type(fn)) + object_sha256(_redact(dict(_state(fn))))
    if _is_library(fn):
        return _qualname(fn)
    bound = dict(_bound(fn))
    return _text(fn) + (object_sha256(_redact(bound)) if bound else "")


def _bound(fn: Any) -> list[tuple[str, Any]]:
    """What a function was built with: the arguments of a partial, the
    variables it closes over, its defaults and the object it is a method of.
    Read when the function is first described and kept."""
    with _remembering(None) as memory:
        key = ("bound", id(fn) if not inspect.ismethod(fn) else (id(fn.__self__), fn.__func__))
        if key not in memory:
            memory[key] = (fn, [])   # a function that closes over itself ends here
            memory[key] = (fn, list(_read_bound(fn)))
        return memory[key][1]


def _read_bound(fn: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(fn, functools.partial):
        for i, value in enumerate(fn.args):
            yield f"argument {i}", _value(value)
        for name, value in fn.keywords.items():
            yield name, _value(value)
        return
    owner = getattr(fn, "__self__", None)
    if owner is not None and not inspect.ismodule(owner) and not inspect.isclass(owner):
        for name, value in _state(owner):
            yield f"self.{name}", value
    target = inspect.unwrap(getattr(fn, "__func__", fn))
    code = getattr(target, "__code__", None)
    if code is None:
        return
    for name, cell in zip(code.co_freevars, getattr(target, "__closure__", None) or (),
                          strict=False):
        with contextlib.suppress(ValueError):  # a cell not filled yet
            yield name, _value(cell.cell_contents)
    defaults = getattr(target, "__defaults__", None) or ()
    positional = code.co_varnames[:code.co_argcount]
    for name, value in zip(positional[len(positional) - len(defaults):], defaults, strict=False):
        yield name, _value(value)
    for name, value in (getattr(target, "__kwdefaults__", None) or {}).items():
        yield name, _value(value)


def _state(owner: Any) -> list[tuple[str, Any]]:
    """The attributes of an object of your own class, as they were when it was
    first described."""
    with _remembering(None) as memory:
        key = ("state", id(owner))
        if key not in memory:
            memory[key] = (owner, [])   # an object that refers to itself ends here
            if hasattr(owner, "__dict__") and _is_own(owner):
                memory[key] = (owner, [
                    (str(k), _value(v))
                    for k, v in sorted(vars(owner).items(), key=lambda kv: str(kv[0]))
                    if not getattr(v, "__brevet_guarded__", False)])
        return memory[key][1]


def _redact(value: Any, env: bool = False) -> Any:
    """Secret values by name only, so a rotated key or token is not a change
    to the agent; every other setting, in ``env`` and ``headers`` maps too,
    keeps its value."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if (_ENV_SECRET if env else _SECRET).search(k) and not isinstance(v, (dict, list)):
                out[k] = "<set>" if v else "<unset>"
            else:
                out[k] = _redact(v, env=k.lower() in _ENV_MAPS)
        return out
    if isinstance(value, list):
        return [_redact(v, env) for v in value]
    return value


def _value(value: Any, within: tuple[int, ...] = ()) -> Any:
    """A deterministic, JSON-able description of a value for hashing: plain
    data by value, code by its source, an object of your own class by its
    attributes, and every other object by its type, since its state may change
    from run to run. An id drawn at random is described as one."""
    if isinstance(value, enum.Enum):
        return f"{_qualname(type(value))}.{value.name}"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return "<uuid>" if _is_uuid(value) else value
    if isinstance(value, (bytes, bytearray)):
        return {"bytes": hashlib.sha256(value).hexdigest()}
    if isinstance(value, os.PathLike):
        return os.fspath(value) if isinstance(os.fspath(value), str) else str(value)
    if isinstance(value, type):
        schema = getattr(value, "model_json_schema", None)
        if callable(schema):
            with contextlib.suppress(Exception):  # fall back to the name
                return _value(schema(), within)
        return {"type": _qualname(value)}
    if id(value) in within or len(within) > 40:
        return {"type": _qualname(type(value))}
    within = (*within, id(value))
    if isinstance(value, dict):
        return {str(k): _value(v, within)
                for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (set, frozenset)):
        return sorted((_value(v, within) for v in value), key=repr)
    if isinstance(value, (list, tuple)):
        return [_value(v, within) for v in value]
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        with contextlib.suppress(Exception):  # not every model_dump takes mode
            return _value(dump(mode="json"), within)
    if dataclasses.is_dataclass(value):  # field by field; asdict would deep-copy
        return {f.name: _value(getattr(value, f.name, None), within)
                for f in dataclasses.fields(value)}
    if inspect.isroutine(value) or isinstance(value, functools.partial):
        return {"callable": _qualname(_unguarded(value)), "source": _source(value)}
    if _is_own(value) and hasattr(value, "__dict__"):
        return {"type": _qualname(type(value)), "source": _class_text(type(value)),
                "state": dict(_state(value))}
    return {"type": _qualname(type(value))}


def _is_uuid(text: str) -> bool:
    if len(text) not in (32, 36):
        return False
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def _get(obj: Any, attr: str) -> Any:
    try:
        return getattr(obj, attr, None)
    except Exception:  # noqa: BLE001 - a property may raise; treat as absent
        return None


# ------------------------------------------------------------- files

def _label(path: Path, base: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        pass
    try:
        return "~/" + path.resolve().relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def _matches(base: Path, pattern: str) -> list[Path]:
    """Paths a pattern names. Uses pathlib, so the folder names around the
    pattern are never read as wildcards and hidden files are included."""
    target = Path(os.path.expanduser(pattern))
    root, rel = (Path(target.anchor), str(target.relative_to(target.anchor))) \
        if target.is_absolute() else (base, pattern)
    if rel in ("", "."):
        return [root]
    try:
        return list(root.glob(rel))
    except (ValueError, OSError):
        return []


def _patterns(manifest: AgentManifest) -> list[str]:
    patterns = (manifest.bindings or {}).get("harness_files") or []
    return [patterns] if isinstance(patterns, str) else [str(p) for p in patterns]


def _files_under(folder: Path, *, follow: bool = True) -> Iterator[Path]:
    """Every file under a folder, in the folders it links to as well."""
    if not follow:   # as 0.4.0 looked
        yield from (p for p in folder.rglob("*") if p.is_file())
        return
    seen: set[str] = set()
    for at, folders, names in os.walk(folder, followlinks=True):
        real = os.path.realpath(at)
        if real in seen:   # a link back to a folder above it
            folders.clear()
            continue
        seen.add(real)
        folders[:] = sorted(f for f in folders if f not in _SKIP_DIRS)
        yield from (Path(at) / name for name in sorted(names))


def _collect(patterns: list[str], base: Path, exclude: list[Path] | None,
             exclude_dirs: list[Path] | None, *, follow: bool = True) -> dict[str, Path]:
    skip = {p.resolve() for p in (exclude or []) if p is not None}
    skip_dirs = [d.resolve() for d in (exclude_dirs or []) if d is not None]
    found: dict[str, Path] = {}
    for pattern in patterns:
        for path in _matches(base, pattern):
            for f in _files_under(path, follow=follow) if path.is_dir() else [path]:
                if not f.is_file() or f.name in _SKIP_NAMES or f.name.endswith(TEMPORARY):
                    continue
                resolved = f.resolve()
                if resolved in skip or any(d == resolved or d in resolved.parents
                                           for d in skip_dirs):
                    continue
                label = _label(f, base)
                if any(part in _SKIP_DIRS for part in Path(label).parts):
                    continue
                found[label] = f
                if len(found) > MAX_FILES:
                    raise ValueError(f"bindings.harness_files matches more than {MAX_FILES} "
                                     f"files; narrow the patterns")
    return found


def file_components(manifest: AgentManifest, base: Path,
                    exclude: list[Path] | None = None,
                    exclude_dirs: list[Path] | None = None, *,
                    scheme: int = SCHEME) -> list[HarnessComponent]:
    """Hash every file the manifest's ``bindings.harness_files`` patterns name.
    A pattern may be relative to the manifest's folder, absolute, or start
    with ``~``; a folder includes everything under it, in the folders it links
    to as well. The workspace itself, the manifest and the lock are never part
    of the harness."""
    found = _collect(_patterns(manifest), base, exclude, exclude_dirs, follow=scheme > 1)
    return [HarnessComponent(component_id=f"file:{label}", kind="file", scheme=scheme,
                             digest=_file_digest(path), detail=f"{path.stat().st_size} bytes")
            for label, path in sorted(found.items())]


def unmatched_patterns(manifest: AgentManifest, manifest_path: str | Path | None, *,
                       workdir: str | Path | None = None) -> list[str]:
    """The ``harness_files`` patterns that name no file a release would lock,
    such as a misspelt folder or one inside the workspace."""
    mpath = Path(manifest_path) if manifest_path else None
    base = mpath.parent if mpath else Path(".")
    exclude = [mpath, base / "capabilities.lock"] if mpath else None
    exclude_dirs = [Path(workdir)] if workdir else None
    return [p for p in _patterns(manifest)
            if not _collect([p], base, exclude, exclude_dirs)]


# ------------------------------------------------------------- agent

def describe_agent(target: Any, framework: str | None = None, *, scheme: int = SCHEME,
                   memory: Memory | None = None) -> list[HarnessComponent]:
    """Best-effort inventory of a live agent object from public attributes
    that agent frameworks commonly expose. Adapters may refine it.
    ``framework`` names the adapter, so the framework's own code is recorded
    by name and its upgrades under ``env``. ``memory`` keeps what the agent was
    built with from one description to the next."""
    token = _FRAMEWORK.set(framework)
    try:
        if scheme == 1:
            from brevet._harness_0_4 import _describe as describe_as_0_4
            return describe_as_0_4(target)
        with _remembering(memory):
            return _describe(target)
    finally:
        _FRAMEWORK.reset(token)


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
    return _source(value) if callable(value) else _value(value)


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


def _tool_code(tool: Any) -> list[str]:
    """The source of the functions a tool object runs, wherever its class or
    its framework keeps them."""
    from brevet.broker import _CODE
    if inspect.isroutine(tool) or isinstance(tool, functools.partial):
        return [_source(tool)]
    invoke = _unguarded(_get(tool, "on_invoke_tool"))   # OpenAI Agents
    behind = _get(invoke, "__wrapped__") or _get(invoke, "_get_wrapped_callable")
    if inspect.ismethod(behind):
        with contextlib.suppress(Exception):   # a tool made by hand wraps no function
            behind = behind()
    groups = [[behind]] if callable(behind) else [[_get(tool, a) for a in g] for g in _CODE]
    for group in groups:
        own = [_source(fn) for fn in group if callable(fn) and not inspect.isclass(fn)
               and not _is_library(_unguarded(fn))]
        if own:
            return own
    return [_class_text(type(tool))] if _is_own(tool) else []


def _describe_tool(tool: Any) -> tuple[str, dict[str, Any]]:
    if isinstance(tool, dict):   # a tool the model's provider runs
        inner = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        return str(tool.get("name") or inner.get("name") or tool.get("type")), {"tool": _value(tool)}
    tool = _unguarded(tool)
    inner = tool.func if isinstance(tool, functools.partial) else tool
    metadata = _get(tool, "metadata")
    name = str(_get(tool, "name") or _get(tool, "_name") or _get(metadata, "name")
               or _get(inner, "__name__") or _qualname(type(tool)))
    schema = next((v for v in (*(_get(tool, a) for a in _SCHEMAS),
                               _get(_get(tool, "function_schema"), "json_schema"),
                               _get(metadata, "fn_schema"))
                   if v is not None and not inspect.ismethod(v)), None)
    return name, {
        "name": name,
        "description": _get(tool, "description") or _get(tool, "_description")
        or _get(metadata, "description") or inspect.getdoc(inner),
        "schema": _value(schema), "code": _tool_code(tool),
        "state": dict(_state(tool)) if not inspect.isroutine(tool)
        and not isinstance(tool, functools.partial) else {}}


def _describe(target: Any, depth: int = 0) -> list[HarnessComponent]:
    out: dict[str, HarnessComponent] = {}

    def add(cid: str, value: Any, detail: str = "") -> None:
        digest = object_sha256(_redact(_value(value)))
        cid = f"agent:{cid}"
        n = 2
        while cid in out and out[cid].digest != digest:   # two tools of one name both count
            cid = f"{cid.rsplit('#', 1)[0]}#{n}"
            n += 1
        out[cid] = HarnessComponent(component_id=cid, kind="agent", digest=digest,
                                    detail=detail[:120], scheme=SCHEME)

    if inspect.isroutine(target) or isinstance(target, functools.partial):
        fn = target
        while isinstance(fn, functools.partial):
            for name, value in _bound(fn):
                add(f"bound:{name}", {name: value}, name)
            fn = fn.func
        add("code", _text(fn), _qualname(fn))
        if not _is_library(fn):
            for name, value in _bound(fn):
                add(f"bound:{name}", {name: value}, name)
        return list(out.values())

    for holder in (target, _get(target, "options")):  # Claude Agent SDK keeps settings in options
        if holder is None:
            continue
        for attr in _INSTRUCTIONS:
            value = _get(holder, attr)
            if isinstance(value, (str, dict, list, tuple)) and value:
                add(attr, _instruction_text(value), attr)
            elif callable(value) and not _is_library(value):  # not a framework method
                add(attr, _source(value), attr)
        for attr in _PRIVATE_INSTRUCTIONS:
            value = _get(holder, attr)
            if value:
                add(f"instructions:{attr.strip('_')}", _instruction_text(value), attr)
        model = (_get(holder, "model") or _get(holder, "model_name") or _get(holder, "_model")
                 or _get(holder, "_model_client") or _get(holder, "llm"))
        if model is not None:
            config = _get(model, "_raw_config")
            named = [model, _get(model, "model"), _get(model, "model_name"),
                     config.get("model") if isinstance(config, dict) else None]
            name = next((n for n in named if isinstance(n, str) and n), None) \
                or _qualname(type(model))
            add("model", name, name)
        for attr in _SETTINGS:
            value = _get(holder, attr)
            if value is None or (callable(value) and not isinstance(value, type)):
                continue
            if attr in _UNORDERED and isinstance(value, (list, tuple, set, frozenset)):
                value = sorted((_value(v) for v in value), key=repr)
            add(f"settings:{attr.strip('_')}", value, attr)
        for tool in _tools_of(holder):
            name, described = _describe_tool(tool)
            add(f"tool:{name}", described, name)
        servers = _get(holder, "mcp_servers")
        if isinstance(servers, dict):
            for name, cfg in servers.items():
                add(f"mcp:{name}", cfg, str(name))
        elif isinstance(servers, (list, tuple)):
            for server in servers:
                name = str(_get(server, "name") or _qualname(type(server)))
                add(f"mcp:{name}", _get(server, "params") or server, name)
        for attr in _SUBAGENTS:
            _describe_subagents(_get(holder, attr), attr, add, depth)
    runs = _get(target, "agent")   # a runner names the agent it runs
    if runs is not None and not isinstance(runs, str) and not inspect.isroutine(runs) and depth < 4:
        for part in _describe(runs, depth + 1):
            add(f"runs:{part.component_id.removeprefix('agent:')}", part.digest, part.detail)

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

    cls = type(target)
    if _is_own(target):   # a class of your own: its code, and what it was built with
        add("class", _class_text(cls), _qualname(cls))
        described = {*_INSTRUCTIONS, *_PRIVATE_INSTRUCTIONS, *_SETTINGS, *_SUBAGENTS, "tools",
                     "_tools", "mcp_servers", "options", "model", "model_name", "nodes", "agent"}
        for name, value in _state(target):
            if name not in described:
                add(f"state:{name}", {name: value}, name)
    elif not out:  # a library class is named, so its upgrades are recorded under env
        add("class", _source(cls), _qualname(cls))
    return sorted(out.values(), key=lambda c: c.component_id)


def _describe_subagents(subs: Any, attr: str, add: Any, depth: int) -> None:
    """Each agent this one can hand work to, with everything it is made of."""
    if isinstance(subs, dict):
        named = [(str(k), v) for k, v in subs.items()]
    elif isinstance(subs, (list, tuple)):
        named = [("", v) for v in subs]
    else:
        return
    for key, sub in named:
        behind = _get(sub, "_agent_ref")
        agent = _get(sub, "agent") or (behind() if callable(behind) else None) or sub
        name = key or str(_get(agent, "name") or _get(agent, "role") or _qualname(type(agent)))
        described = {k: _value(_get(sub, k)) for k in ("role", "goal", "description", "backstory",
                                                       "prompt", "tool_name", "tool_description")
                     if _get(sub, k) is not None}
        if depth < 4 and not isinstance(agent, (str, dict)):
            described["parts"] = {c.component_id: c.digest for c in _describe(agent, depth + 1)}
        elif isinstance(agent, dict):
            described["parts"] = _value(agent)
        add(f"{attr.strip('_')}:{name}", described, name)


@functools.cache
def _env(framework: str | None) -> tuple[HarnessComponent, ...]:
    return tuple(_env_components(framework))


def env_components(framework: str | None = None) -> list[HarnessComponent]:
    """Brevet, Python and framework library versions (read once per process)."""
    return list(_env(framework))


def _env_components(framework: str | None) -> list[HarnessComponent]:
    from brevet import __version__

    def comp(name: str, version: str) -> HarnessComponent:
        return HarnessComponent(component_id=f"env:{name}", kind="env", scheme=SCHEME,
                                digest=object_sha256(version), detail=version)

    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    out = [comp("brevet", __version__), comp("python", python)]
    for dist in FRAMEWORK_DISTRIBUTIONS.get(framework or "", ()):
        try:
            out.append(comp(dist, metadata.version(dist)))
        except metadata.PackageNotFoundError:
            continue
    return out


# ------------------------------------------------------------- inventory

def inventory(manifest: AgentManifest, manifest_path: str | Path | None, *,
              adapter: Any = None, workdir: str | Path | None = None,
              sources: list[str] | None = None,
              previous: CapabilitiesLock | None = None,
              like: list[HarnessComponent] | None = None
              ) -> tuple[list[HarnessComponent], list[str]]:
    """The harness components to lock or to compare, and the sources taken.

    Files are inventoried when the manifest declares ``harness_files``; the
    live agent and library versions when an adapter is given, and otherwise
    carried over from the last release (``previous``, or the lock on disk).
    ``sources`` restricts the inventory, so a comparison takes only what a
    release locked, and ``like`` takes it the way the locked components were
    described, by this version or by 0.4.0."""

    def scheme(kind: str) -> int:
        return min((c.scheme for c in like or [] if c.kind == kind), default=SCHEME)

    want = set(sources) if sources is not None else {"files", "agent", "env"}
    mpath = Path(manifest_path) if manifest_path else None
    base = mpath.parent if mpath else Path(".")
    comps: list[HarnessComponent] = []
    used: list[str] = []
    if "files" in want and (manifest.bindings or {}).get("harness_files"):
        comps += file_components(manifest, base,
                                 exclude=[mpath, base / "capabilities.lock"] if mpath else None,
                                 exclude_dirs=[Path(workdir)] if workdir else None,
                                 scheme=scheme("file"))
        used.append("files")
    if adapter is not None and "agent" in want:
        from brevet.adapters import BaseAdapter
        listing = getattr(adapter, "inventory", None)
        own = callable(listing) and type(adapter).inventory is not BaseAdapter.inventory
        if own or (callable(listing) and scheme("agent") == SCHEME):
            comps += listing()
        else:
            comps += describe_agent(getattr(adapter, "target", adapter), scheme=scheme("agent"),
                                    framework=getattr(adapter, "name", None))
        used.append("agent")
    if adapter is not None and "env" in want:
        comps += env_components(getattr(adapter, "name", None))
        used.append("env")
    if adapter is None and sources is None:
        # Releasing without the running agent (the CLI, the MCP server): keep
        # the agent and library components the last release locked, so a
        # wrapped agent is still checked against them.
        previous = previous or load_lock(base / "capabilities.lock") or (
            load_lock(Path(workdir) / "capabilities.lock") if workdir else None)
        for source in ("agent", "env"):
            if previous is not None and source in previous.harness_sources:
                comps += [c for c in previous.harness if c.kind == source]
                used.append(source)
    unique = {c.component_id: c for c in comps if not ignored(c.component_id, manifest)}
    return sorted(unique.values(), key=lambda c: c.component_id), used


def compare(locked: list[HarnessComponent],
            live: list[HarnessComponent]) -> list[dict[str, str]]:
    """What changed between the released harness and the live one."""
    before = {c.component_id: c for c in locked}
    now = {c.component_id: c for c in live}
    changes = []
    for cid in sorted(set(before) | set(now)):
        was, live = before.get(cid), now.get(cid)
        if live is None:
            change = "removed"
        elif was is None:
            change = "added"
        elif was.digest != live.digest:
            change = "changed"
        else:
            continue
        changes.append({"component_id": cid, "kind": (live or was).kind, "change": change,
                        "released": was.digest if was else None,
                        "now": live.digest if live else None})
    return changes


def ignored(component_id: str, manifest: AgentManifest) -> bool:
    """Whether the manifest leaves a component out of the drift check."""
    configured = (manifest.runtime_safety or {}).get("harness") or {}
    patterns = configured.get("ignore") if isinstance(configured, dict) else None
    return any(fnmatch.fnmatchcase(component_id, str(p))
               for p in ([patterns] if isinstance(patterns, str) else patterns or []))


def policy(manifest: AgentManifest) -> dict[str, str]:
    """The drift policy. A value it does not recognise means block, so a typo
    can never switch the check off."""
    configured = (manifest.runtime_safety or {}).get("harness") or {}
    if not isinstance(configured, dict):
        configured = {}
    out = dict(DEFAULT_POLICY)
    for key, allowed in _ALLOWED_POLICY.items():
        if key in configured:
            out[key] = configured[key] if configured[key] in allowed else "block"
    return out


def blocking(changes: list[dict[str, str]], manifest: AgentManifest) -> list[dict[str, str]]:
    """The changes that stop a run outside the shadow channel."""
    rules = policy(manifest)
    return [c for c in changes
            if (c["kind"] in ("file", "agent") and rules["on_drift"] == "block")
            or (c["kind"] == "env" and rules["env"] == "block")]


def drift_digest(changes: list[dict[str, str]]) -> str:
    return object_sha256(changes)


def load_lock(path: str | Path) -> CapabilitiesLock | None:
    p = Path(path)
    if not p.exists():
        return None
    import json
    return CapabilitiesLock(**json.loads(p.read_text(encoding="utf-8")))
