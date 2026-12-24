"""Opening a workspace.

A workspace is a folder (``.brevet/`` by default) with the evidence chain,
the capability store and the signing key of one agent. The command line, the
MCP server, the approval flow and the wrapped agent all open it here, so they
agree on which manifest applies, which file holds the evidence chain and
which lock a change takes.

The manifest is the one named explicitly, or else the ``agent.yaml`` beside
the workspace folder (where ``brevet init`` writes it), or else the one inside
it (where ``brevet.wrap`` writes a starter manifest).
"""

from __future__ import annotations

import os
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


class NoWorkspace(FileNotFoundError):
    """The folder named is not a Brevet workspace."""


class UnreadableManifest(ValueError):
    """The manifest exists and cannot be read as one."""


def absolute(path: str | Path) -> Path:
    """The path from the root, with symlinks left as named: anchors know a
    workspace by its path as named, so following a link would give the same
    workspace a second identity."""
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def read_manifest(path: str | Path) -> AgentManifest:
    """The manifest at ``path``. Text that is not a manifest raises
    ``UnreadableManifest`` with the file and the reason in its message."""
    p = Path(path)
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        reason = getattr(e, "problem", None) or "it is not valid YAML"
        raise UnreadableManifest(f"{p} is not valid YAML{where}: {reason}") from None
    except UnicodeDecodeError:
        raise UnreadableManifest(f"{p} is not UTF-8 text") from None
    if not isinstance(data, dict):
        raise UnreadableManifest(f"{p} is not a manifest: it must be a list of settings "
                                 f"that starts with agent: <name>")
    try:
        return AgentManifest(**data)
    except (TypeError, ValueError) as e:
        detail = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
                           for err in e.errors()) if hasattr(e, "errors") else str(e)
        raise UnreadableManifest(f"{p} is not a valid manifest ({detail})") from None


def find_manifest(workdir: str | Path) -> Path:
    """Where the manifest of a workspace is: beside the folder, or inside it.
    Without either, the place ``brevet init`` would write it."""
    wd = absolute(workdir)
    beside, inside = wd.parent / "agent.yaml", wd / "agent.yaml"
    return inside if inside.exists() and not beside.exists() else beside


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
    """The workspace at ``workdir``. A folder that is not there raises
    ``NoWorkspace``, unless ``create`` is set, so a mistyped path never makes a
    second workspace beside the real one."""
    wd = absolute(workdir)
    if create:
        ensure_workdir(wd)
    elif not wd.is_dir():
        raise NoWorkspace(f"no Brevet workspace at {wd}. Create one with 'brevet init', or "
                          f"give the folder that holds the evidence chain with --workdir")
    return Workspace(wd, absolute(manifest_path) if manifest_path else find_manifest(wd))
