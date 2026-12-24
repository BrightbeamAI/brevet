"""Opening a workspace.

A workspace is a folder (``.brevet/`` by default) with the evidence chain,
the capability store and the signing key of one agent. The command line, the
MCP server, the approval flow and the wrapped agent all open it here, so they
agree on which manifest applies, which file holds the evidence chain and
which lock a change takes.

The manifest is the one named explicitly, or else the ``agent.yaml`` beside
the workspace folder (where ``brevet init`` writes it), or else the one inside
it (where ``brevet.wrap`` writes a starter manifest). Where both exist, a
released one counts before one that was never released.
"""

from __future__ import annotations

import os
import shlex
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from brevet.models import AgentManifest
from brevet.workdir import ensure_workdir, file_lock

if TYPE_CHECKING:
    from brevet.canonical import Signer
    from brevet.ledger import Ledger
    from brevet.lifecycle import CapabilityStore


class NotNow(PermissionError):
    """A refusal that has nothing to do with the decision asked for: a chain
    that does not verify, a folder that cannot be written, a source that does
    not answer. The same request can go through later."""


class NoWorkspace(FileNotFoundError):
    """The folder named is not a Brevet workspace."""


class UnreadableManifest(ValueError):
    """The manifest exists and cannot be read as one."""


def absolute(path: str | Path) -> Path:
    """The path from the root, with symlinks left as named: anchors know a
    workspace by its path as named, so following a link would give the same
    workspace a second identity."""
    return Path(os.path.abspath(os.path.expanduser(str(path))))


class _Loader(yaml.SafeLoader):
    """YAML as a manifest uses it. A date stays the text that was written: a
    manifest is signed as JSON, which has no dates."""


_Loader.yaml_implicit_resolvers = {
    first: [r for r in resolvers if r[0] != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()}


def read_manifest(path: str | Path) -> AgentManifest:
    """The manifest at ``path``. Text that is not a manifest raises
    ``UnreadableManifest`` with the file and the reason in its message."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise UnreadableManifest(f"{p} is not UTF-8 text") from None
    return parse_manifest(text, p)


def parse_manifest(text: str, p: Path) -> AgentManifest:
    """``read_manifest`` for text already read from ``p``."""
    try:
        data = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        reason = getattr(e, "problem", None) or "it is not valid YAML"
        raise UnreadableManifest(f"{p} is not valid YAML{where}: {reason}") from None
    if not isinstance(data, dict):
        raise UnreadableManifest(f"{p} is not a manifest: it must be a list of settings "
                                 f"that starts with agent: <name>")
    try:
        return AgentManifest(**data)
    except (TypeError, ValueError) as e:
        detail = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
                           for err in e.errors()) if hasattr(e, "errors") else str(e)
        raise UnreadableManifest(f"{p} is not a valid manifest ({detail})") from None


def unknown_settings(path: str | Path) -> list[str]:
    """Top-level settings of a manifest that Brevet does not know, which have
    no effect. A name that starts with ``x-`` is the owner's own note."""
    p = Path(path)
    data = yaml.load(p.read_text(encoding="utf-8"), Loader=_Loader)
    return sorted(str(k) for k in data if k not in AgentManifest.model_fields
                  and not str(k).startswith("x-")) if isinstance(data, dict) else []


def find_manifest(workdir: str | Path, *, or_inside: bool = False) -> Path:
    """Where the manifest of a workspace is: beside the folder, or inside it.
    Without either, the place ``brevet init`` would write it, or the place
    ``brevet.wrap`` does with ``or_inside``. An ``agent.yaml`` of some other
    tool beside the folder is no manifest of Brevet's."""
    wd = absolute(workdir)
    beside, inside = wd.parent / "agent.yaml", wd / "agent.yaml"
    outer, inner = _is_manifest(beside), _is_manifest(inside)
    if outer and inner:
        return inside if _released(inside) and not _released(beside) else beside
    return beside if outer or not (inner or or_inside) else inside


def _is_manifest(path: Path) -> bool:
    """Whether a file is a manifest or a damaged one, which its owner has to
    see. A file that reads as something else belongs to another tool."""
    if not path.exists():
        return False
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
    except (yaml.YAMLError, UnicodeDecodeError, OSError):
        return True
    return not isinstance(data, dict) or isinstance(data.get("agent"), str) \
        or bool(_BLOCKS & set(data))


#: The blocks of a manifest that no other tool's file is likely to have.
_BLOCKS = {"identity_policy", "prompt_architecture", "cognitive_core", "runtime_safety"}


def _released(path: Path) -> bool:
    try:
        return bool(read_manifest(path).signature)
    except (UnreadableManifest, OSError):
        return False


def ledger_path(workdir: str | Path, manifest: AgentManifest | None) -> Path:
    """The file that holds the evidence chain: ``runtime_safety.evidence.ledger``
    when it names one (``file:<path>``, read from the workspace folder), and
    ``ledger.jsonl`` otherwise, a ``chap:`` ledger included, since the chain is
    kept locally and mirrored."""
    evidence: Any = ((manifest.runtime_safety or {}).get("evidence") if manifest else None) or {}
    ref = str(evidence.get("ledger") or "") if isinstance(evidence, dict) else ""
    name = os.path.expanduser(ref[5:].strip()) if ref.startswith("file:") else ""
    return absolute(Path(workdir) / (name or "ledger.jsonl"))


def workspace_lock(workdir: str | Path) -> AbstractContextManager[None]:
    """Held around each change that reads the workspace before it writes: a
    decision, a signature, a release, a dream cycle. Two processes making such
    changes take turns, so neither acts on what the other is about to replace.
    The same thread may take it again."""
    return file_lock(absolute(workdir) / "workspace")


@dataclass(frozen=True)
class Workspace:
    workdir: Path
    manifest_path: Path

    def manifest(self) -> AgentManifest | None:
        """The manifest on disk, or None when there is none yet."""
        return read_manifest(self.manifest_path) if self.manifest_path.exists() else None

    def require_manifest(self) -> AgentManifest:
        m = self.manifest()
        if m is None:
            raise FileNotFoundError(
                f"no manifest at {self.manifest_path}; create one with 'brevet init "
                f"--directory {self.manifest_path.parent}'")
        return m

    @property
    def ledger_path(self) -> Path:
        return ledger_path(self.workdir, self.manifest())

    def ledger(self, *, anchoring: bool = True, mirror: bool = True) -> Ledger:
        """The evidence chain, anchored and mirrored where the manifest says."""
        from brevet.chap_bridge import mirror_for
        from brevet.ledger import Ledger
        m = self.manifest()
        return Ledger(ledger_path(self.workdir, m), manifest=m, anchoring=anchoring,
                      dispatcher=mirror_for(self.workdir, m) if mirror else None)

    def store(self) -> CapabilityStore:
        from brevet.lifecycle import CapabilityStore
        return CapabilityStore(self.workdir / "capabilities.jsonl")

    def signer(self) -> Signer:
        from brevet.canonical import Signer
        return Signer(self.workdir / "keys" / "brevet_ed25519.pem")

    def lock(self) -> AbstractContextManager[None]:
        return workspace_lock(self.workdir)


def open_workspace(workdir: str | Path, manifest_path: str | Path | None = None, *,
                   create: bool = False) -> Workspace:
    """The workspace at ``workdir``. A ``.brevet`` that is not there is made
    when its manifest exists, as in a fresh clone of a project that keeps
    ``agent.yaml`` and leaves the workspace out; any other folder only with
    ``create``. Otherwise a missing one raises ``NoWorkspace``, so a mistyped
    path never makes a second workspace beside the real one."""
    wd = absolute(workdir)
    mpath = absolute(manifest_path) if manifest_path else find_manifest(wd)
    if create or (not wd.is_dir() and wd.name == ".brevet" and mpath.exists()):
        ensure_workdir(wd)
    elif not wd.is_dir():
        raise NoWorkspace(
            f"no Brevet workspace at {wd}. Create one with 'brevet init --directory "
            f"{shlex.quote(str(wd.parent))} --owner human:<email>', or give the folder that "
            f"holds it with --workdir, or BREVET_HOME for a server")
    return Workspace(wd, mpath)
