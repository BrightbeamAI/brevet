"""Where a Brevet workspace lives, and safe access to its files.

A workspace is a folder (``.brevet/`` by default) that holds the evidence
chain, the capability store and the signing key. This module creates it
private to the user with a ``.gitignore`` that keeps it out of version
control, resolves its location for the MCP server, and serialises writes
from concurrent processes so two writers cannot break the evidence chain.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

#: The ending of the files written beside a file that is being replaced.
TEMPORARY = ".brevet-tmp"

GITIGNORE = (
    "# Created by Brevet. This folder holds a private signing key and the\n"
    "# evidence of real work, so it stays out of version control.\n"
    "*\n"
)


def ensure_workdir(path: str | Path) -> Path:
    """Create the workspace folder if needed, readable only by its owner,
    with a .gitignore that keeps it out of version control."""
    p = Path(path).expanduser()
    if not p.exists():
        p.mkdir(parents=True, exist_ok=True)
        try:
            p.chmod(0o700)
        except OSError:  # pragma: no cover - filesystems without POSIX modes
            pass
    gitignore = p / ".gitignore"
    if not gitignore.exists():
        try:
            gitignore.write_text(GITIGNORE, encoding="utf-8")
        except OSError:  # pragma: no cover
            pass
    return p


def resolve_workspace(workdir: str | None = None,
                      manifest_path: str | None = None) -> tuple[Path, Path]:
    """The workspace folder and manifest path to use.

    Explicit arguments win; then ``BREVET_WORKDIR`` and ``BREVET_MANIFEST``;
    then ``BREVET_HOME``, a folder holding ``agent.yaml`` and ``.brevet/``;
    then the current directory. A manifest that is not named is the one that
    belongs to the workspace (``brevet.workspace.find_manifest``). MCP clients
    may start servers from any directory, including ``/``, so a server should
    be given one of these. Both paths are returned from the root.
    """
    from brevet.workspace import absolute, find_manifest
    home = os.environ.get("BREVET_HOME")
    base = Path(home).expanduser() if home else Path(".")
    wd = absolute(workdir or os.environ.get("BREVET_WORKDIR") or base / ".brevet")
    named = manifest_path or os.environ.get("BREVET_MANIFEST")
    return wd, absolute(named) if named else find_manifest(wd)


_held = threading.local()


@contextmanager
def file_lock(path: str | Path) -> Iterator[None]:
    """Hold an exclusive lock on ``<path>.lock`` for the duration of the
    block, so processes changing the same file take turns. A thread that
    already holds the lock takes it again without waiting for itself."""
    lock_path = Path(str(path) + ".lock")
    key = os.path.abspath(lock_path)
    depth: dict[str, int] = _held.__dict__.setdefault("depth", {})
    if depth.get(key):
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as fh:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - Windows
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            depth[key] = 1
            try:
                yield
            finally:
                depth.pop(key, None)
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            depth[key] = 1
            try:
                yield
            finally:
                depth.pop(key, None)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


# ------------------------------------------------------- append-only files
#
# The evidence chain, the capability store and the approval requests are files
# of one JSON document per line. Only "\n" ends a line: str.splitlines also
# breaks at U+2028 and other characters that JSON leaves inside a string.

def _is_whole(raw: bytes) -> bool:
    import json
    try:
        return isinstance(json.loads(raw), dict)
    except ValueError:
        return False


def read_lines(path: str | Path) -> list[str]:
    """The lines of an append-only file. A last line that has no newline and
    is not a whole JSON document is still being written, or was cut off when
    a write failed, and is left out."""
    p = Path(path)
    if not p.exists():
        return []
    *lines, last = p.read_bytes().split(b"\n")
    if last.strip() and _is_whole(last):
        lines.append(last)
    return [raw.decode("utf-8", errors="replace") for raw in lines if raw.strip()]


def append_line(path: str | Path, line: str) -> None:
    """Add one line to an append-only file, under its lock.

    A line cut off by a full disk or a killed process would otherwise swallow
    the next one. It is moved to ``<name>.torn``, with the time, so the file
    goes on from its last whole line and nothing is lost."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(p), p.open("a+b") as f:
        end = f.seek(0, os.SEEK_END)
        if end:
            f.seek(end - 1)
            if f.read(1) != b"\n":
                start = _last_newline(f, end)
                f.seek(start)
                tail = f.read(end - start)
                if _is_whole(tail):
                    f.write(b"\n")
                else:
                    with p.with_name(f"{p.name}.torn").open("ab") as torn:
                        when = datetime.now(timezone.utc).isoformat()
                        torn.write(f"# cut off, set aside {when}\n".encode() + tail + b"\n")
                    f.truncate(start)
        f.write(line.encode("utf-8") + b"\n")
        f.flush()


def _last_newline(f, end: int) -> int:
    """The position after the last newline before ``end``, or 0."""
    pos = end
    while pos > 0:
        step = min(1 << 16, pos)
        f.seek(pos - step)
        at = f.read(step).rfind(b"\n")
        if at >= 0:
            return pos - step + at + 1
        pos -= step
    return 0


def write_atomic(path: str | Path, text: str) -> None:
    """Replace a file in one step, so a process reading it at the same moment
    sees the old version or the new one, whole. The file keeps its
    permissions, and a link keeps pointing where it did."""
    replace_file(Path(path), text.encode("utf-8"))


def replace_file(path: Path, data: bytes, mode: int | None = None) -> None:
    """``write_atomic`` for bytes. ``mode`` sets the permissions; without it
    they stay as they are."""
    target = Path(os.path.realpath(path))
    if mode is None and target.exists():
        mode = target.stat().st_mode & 0o7777
    tmp = target.with_name(f".{target.name}.{os.getpid()}{TEMPORARY}")
    try:
        tmp.write_bytes(data)
        if mode is not None:
            try:
                tmp.chmod(mode)
            except OSError:  # pragma: no cover - filesystems without POSIX modes
                pass
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
