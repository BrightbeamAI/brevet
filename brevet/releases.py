"""Publishing releases, keeping their archive, and rolling back.

A release consists of an envelope on the evidence chain and two files, the
signed manifest and ``capabilities.lock``. ``ship`` makes them in an order that
survives a process stopped halfway:

1. a copy of everything the release ships goes to the workspace archive;
2. ``publishing.json`` notes which files are about to change, and how;
3. the release is recorded on the chain;
4. the files are written, and the note is removed.

Until step 3 nothing has been released. After it, whatever process next reads
the workspace finishes step 4 (``finish_publishing``). The archive holds:

    releases/<version>.json    the signed manifest, the lock and the digest
                               of every harness file the release named
    objects/<sha256>           the content of those files, stored once by
                               digest however many releases share them

A rollback returns the agent to an earlier release as a new, signed release:
the earlier manifest and harness files come back, the capability set is the
one that release locked, as it locked it, minus anything recalled or decided
against since, and the release record names the version it restores. The chain
stays append-only; nothing is deleted, and a file whose content is in no
release is set aside in the workspace before it is replaced. Code that lives
outside the named files (the agent program itself) is restored from version
control; until it matches the restored release, the drift check stops the
agent outside the shadow channel.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from brevet.canonical import object_sha256
from brevet.harness import _collect, _file_digest, _patterns, lock_digest
from brevet.models import AgentManifest, CapabilitiesLock, HarnessComponent, LockedCapability, _now
from brevet.replay import Replay
from brevet.workdir import TEMPORARY, replace_file, write_atomic
from brevet.workspace import (
    NotNow,
    absolute,
    parse_manifest,
    read_manifest,
    workspace_lock,
)

_CHANNELS = ("shadow", "trial", "production")


def lock_path_for(workdir: Path, manifest_path: Path | None) -> Path:
    return (manifest_path.parent if manifest_path else workdir) / "capabilities.lock"


def _file_paths(manifest: AgentManifest, manifest_path: Path | None,
                workdir: Path) -> dict[str, Path]:
    base = manifest_path.parent if manifest_path else Path(".")
    exclude = [manifest_path, base / "capabilities.lock"] if manifest_path else None
    return _collect(_patterns(manifest), base, exclude, [workdir])


def _safe_path(label: str, manifest_path: Path | None) -> Path:
    """Where a harness file label lives, refused when a symlink would carry a
    write somewhere else. The label was taken from the real path, so nothing
    on it was a link then."""
    if ".." in Path(label).parts:
        raise ValueError(f"refusing the harness file label {label!r}: it climbs out of its folder")
    if label.startswith("~/"):
        root, rel = Path.home(), label[2:]
    elif label.startswith("/"):
        root, rel = Path("/"), label.lstrip("/")
    else:
        root, rel = manifest_path.parent if manifest_path else Path("."), label
    path = root / rel
    if os.path.realpath(path) != os.path.normpath(os.path.join(os.path.realpath(root), rel)):
        raise ValueError(f"refusing {label}: a symlink on its path leads elsewhere")
    return path


# ------------------------------------------------------------- the archive

def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _object_path(workdir: Path, digest: str) -> Path:
    return workdir / "objects" / digest.split(":", 1)[-1]


def _object(workdir: Path, digest: str) -> bytes | None:
    """The archived content for a digest, only if it still hashes to it."""
    path = _object_path(workdir, digest)
    if not path.is_file():
        return None
    data = path.read_bytes()
    return data if _digest(data) == digest else None


def _archive_path(workdir: Path, agent: str, version: str) -> Path:
    """The archive of a release. Agents that share a workspace and a version
    number each keep their own."""
    path = workdir / "releases" / f"{version}.json"
    if path.exists() and _archived_agent(path) not in (None, agent):
        return path.with_name(f"{re.sub(r'[^A-Za-z0-9._-]', '_', agent)}-{version}.json")
    return path


def _archived_agent(path: Path) -> str | None:
    found = _read_archive(str(path), _stamp(path))
    return found[0].lock.agent if found else None


def _stamp(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_mtime_ns, st.st_size


def _load(path: Path) -> dict[str, Any] | None:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def archive(workdir: Path, manifest: AgentManifest, lock: CapabilitiesLock,
            manifest_path: Path | None) -> Path:
    """Keep the release's manifest, lock and named files in the workspace."""
    files: dict[str, str] = {}
    modes: dict[str, int] = {}
    locked = {c.component_id[5:]: c.digest for c in lock.harness if c.kind == "file"}
    for label, path in _file_paths(manifest, manifest_path, workdir).items():
        data = path.read_bytes() if label in locked else b""
        if locked.get(label) != _digest(data):
            continue  # changed after the inventory was taken; the lock is authoritative
        target = _object_path(workdir, locked[label])
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_file(target, data)
        files[label], modes[label] = locked[label], path.stat().st_mode & 0o777
    record = {"agent": lock.agent, "version": lock.agent_version,
              "manifest": manifest.model_dump(mode="json"),
              "lock": lock.model_dump(mode="json"), "files": files, "modes": modes}
    out = _archive_path(workdir, lock.agent, lock.agent_version)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(out, json.dumps(record, indent=2, sort_keys=True))
    return out


@dataclass(frozen=True)
class Archived:
    """What the workspace keeps of one release, checked against the chain."""

    manifest: AgentManifest
    lock: CapabilitiesLock
    modes: dict[str, int]
    entries: dict[str, LockedCapability]


@functools.lru_cache(maxsize=32)
def _read_archive(path: str, stamp: tuple[int, int]) -> tuple[Archived, str, str] | None:
    found = _load(Path(path))
    try:
        lock = CapabilitiesLock(**found["lock"])
        manifest = AgentManifest(**found["manifest"])
    except (KeyError, TypeError, ValueError):
        return None
    modes = {str(k): int(v) for k, v in (found.get("modes") or {}).items()}
    return (Archived(manifest, lock, modes, {e.capability_id: e for e in lock.resolved}),
            lock_digest(lock), object_sha256(manifest.unsigned_payload()))


def archived_release(workdir: Path, body: dict[str, Any]) -> Archived | None:
    """The archive of the release a chain envelope records, or None when the
    workspace keeps none or it is not what the chain recorded."""
    path = _archive_path(workdir, str(body.get("agent")), str(body.get("to_version")))
    if not path.is_file():
        return None
    found = _read_archive(str(path), _stamp(path))
    if found is None or found[1] != body.get("lockfile_hash") \
            or (body.get("manifest_hash") and found[2] != body["manifest_hash"]):
        return None
    return found[0]


def released_lock(workdir: Path, manifest_path: Path | None, body: dict[str, Any]
                  ) -> CapabilitiesLock | None:
    """The lock a release on the chain recorded: the file beside the manifest
    or in the workspace, or else the archived copy."""
    for folder in dict.fromkeys(p for p in (manifest_path and manifest_path.parent, workdir) if p):
        lock = load_lock_file(folder / "capabilities.lock")
        if lock is not None and lock_digest(lock) == body.get("lockfile_hash"):
            return lock
    kept = archived_release(workdir, body)
    return kept.lock if kept else None


def released_entry(workdir: Path, replay: Replay, capability_id: str) -> LockedCapability | None:
    """How the newest release that shipped a capability locked it."""
    from brevet.workspace import find_manifest
    for env in reversed(replay.releases):
        body = env["body"]
        if capability_id not in (body.get("promoted_capabilities") or []):
            continue
        kept = archived_release(workdir, body)
        if kept is None:
            lock = released_lock(workdir, find_manifest(workdir), body)
            entries = {e.capability_id: e for e in lock.resolved} if lock else {}
        else:
            entries = kept.entries
        if capability_id in entries:
            return entries[capability_id]
    return None


def ensure_archive(workdir: Path, manifest: AgentManifest, lock: CapabilitiesLock | None,
                   manifest_path: Path | None, release: dict[str, Any]) -> None:
    """Archive a release made before releases were archived, the first time
    its manifest and lock are seen on disk exactly as released, so a later
    edit to agent.yaml cannot take the released manifest with it."""
    if lock is None or not release.get("to_version") \
            or archived_release(workdir, release) is not None:
        return
    if (not release.get("manifest_hash")
            or object_sha256(manifest.unsigned_payload()) != release["manifest_hash"]
            or lock.agent_version != release["to_version"]
            or lock_digest(lock) != release.get("lockfile_hash")):
        return
    try:
        archive(workdir, manifest, lock, manifest_path)
    except OSError:
        pass  # a read-only workspace still serves; the archive waits for the next look


def load_lock_file(path: Path) -> CapabilitiesLock | None:
    try:
        return CapabilitiesLock(**json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None


# ------------------------------------------------------------- publishing

def ship(workdir: Path | str, manifest_path: Path | None, manifest: AgentManifest, store, ledger,
         signer, *, changes: dict[str, Any] | None = None, **options: Any):
    """Make a release: check it, record it on the chain and write its files.
    ``options`` are those of ``brevet.lifecycle.release``; ``changes`` are the
    harness files a rollback restores and sets aside. Returns the signed
    manifest, the lock and the release record."""
    from brevet.lifecycle import release
    wd = absolute(workdir)
    with workspace_lock(wd):
        finish_publishing(wd, ledger)

        def prepare(signed: AgentManifest, lock: CapabilitiesLock) -> None:
            _writable(wd, manifest_path, changes)
            archive(wd, signed, lock, manifest_path)
            _note(wd, signed, lock, manifest_path, changes)

        try:
            out = release(manifest, store, ledger, signer, before_recording=prepare, **options)
        finally:
            finish_publishing(wd, ledger)   # a release not recorded leaves nothing to finish
    if ledger.anchoring:
        ledger.anchor()
    return out


def publish(workdir: Path, manifest: AgentManifest, lock: CapabilitiesLock,
            manifest_path: Path | None) -> None:
    """Archive a release that is on the chain already and write its files."""
    archive(workdir, manifest, lock, manifest_path)
    _note(workdir, manifest, lock, manifest_path, None)
    _write(workdir, json.loads((workdir / _NOTE).read_text(encoding="utf-8")))
    (workdir / _NOTE).unlink()


_NOTE = "publishing.json"


def _note(workdir: Path, manifest: AgentManifest, lock: CapabilitiesLock,
          manifest_path: Path | None, changes: dict[str, Any] | None) -> None:
    """Write down what publishing is about to do. The lock goes first, so a
    reader never sees a manifest that names a lock not yet written."""
    files = [(lock_path_for(workdir, manifest_path), lock.model_dump_json(indent=2))]
    if manifest_path:
        files.append((manifest_path, _manifest_text(manifest, manifest_path)))
    write_atomic(workdir / _NOTE, json.dumps({
        "agent": manifest.agent, "version": manifest.version,
        "manifest_hash": object_sha256(manifest.unsigned_payload()),
        "write": [{"path": str(absolute(path)), "text": text, "was": _content_digest(path)}
                  for path, text in files],
        **(changes or {})}))


def _content_digest(path: Path) -> str | None:
    return _digest(path.read_bytes()) if path.is_file() else None


def finish_publishing(workdir: Path | str, ledger) -> bool:
    """Finish a release whose process stopped between recording it and writing
    its files, or wait for the one that is writing them now. A file edited
    since then is left alone. True when there was something to wait for."""
    note = Path(workdir) / _NOTE
    if not note.exists():
        return False
    with workspace_lock(workdir):
        plan = _load(note)
        if plan is None:
            return True   # finished by the process that held the lock
        if any(e.get("body", {}).get("agent") == plan.get("agent")
               and e["body"].get("to_version") == plan.get("version")
               and e["body"].get("manifest_hash") == plan.get("manifest_hash")
               for e in ledger.read("brevet.release")):
            try:
                _write(Path(workdir), plan)
            except OSError as e:
                raise RuntimeError(
                    f"release {plan.get('version')} is recorded on the evidence chain, but its "
                    f"files could not all be written ({e.strerror or e}: {e.filename}). Brevet "
                    f"finishes it the next time it runs here") from None
        note.unlink(missing_ok=True)
    return True


def _write(workdir: Path, plan: dict[str, Any]) -> None:
    for item in plan.get("set_aside_files") or []:
        src, dest = Path(item["path"]), Path(item["to"])
        if src.is_file() and not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
    for item in plan.get("restore") or []:
        path = Path(item["path"])
        now = _content_digest(path)
        if now == item["digest"]:
            continue
        data = _object(workdir, item["digest"])
        if data is None:
            raise FileNotFoundError(2, "the archived content changed", item["label"])
        if now is not None and _object(workdir, now) is None:   # in no release: keep it
            aside = Path(item["keep"])
            if not aside.exists():
                aside.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, aside)
        path.parent.mkdir(parents=True, exist_ok=True)
        for left in path.parent.glob(f".{path.name}.*{TEMPORARY}"):
            left.unlink(missing_ok=True)
        replace_file(path, data, item.get("mode"))
    for item in plan.get("write") or []:
        path = Path(item["path"])
        if _content_digest(path) == item.get("was"):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, item["text"])


def _writable(workdir: Path, manifest_path: Path | None, changes: dict[str, Any] | None) -> None:
    """Refuse before anything is recorded when the files cannot be written."""
    paths = [lock_path_for(workdir, manifest_path), *([manifest_path] if manifest_path else [])]
    paths += [Path(i["path"]) for key in ("restore", "set_aside_files")
              for i in (changes or {}).get(key) or []]
    for path in paths:
        folder = Path(os.path.realpath(path)).parent
        while not folder.exists():
            folder = folder.parent
        if not os.access(folder, os.W_OK | os.X_OK):
            raise NotNow(f"nothing was released: {folder} is not writable, and {path.name} has "
                         f"to be written there")


def _manifest_text(manifest: AgentManifest, path: Path) -> str:
    """agent.yaml as a release writes it: the file as its owner wrote it,
    comments included, with the new version, release and signature. Where that
    would not read back as the signed manifest, the whole of it is written."""
    whole = yaml.safe_dump(manifest.model_dump(exclude_none=False), sort_keys=False)
    try:
        text = path.read_text(encoding="utf-8")
        for key in ("version", "release", "signature"):
            text = _replace_block(text, key, yaml.safe_dump({key: getattr(manifest, key)},
                                                            sort_keys=False))
        return text if parse_manifest(text, path) == manifest else whole
    except (OSError, ValueError):
        return whole


def _replace_block(text: str, key: str, block: str) -> str:
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if re.match(rf"{key}\s*:", line)), None)
    if start is None:
        return text + ("" if not text or text.endswith("\n") else "\n") + block
    end = start + 1
    while end < len(lines) and (lines[end][:1] in " \t" or not lines[end].strip()):
        end += 1
    while end > start + 1 and not lines[end - 1].strip():   # blank lines stay where they were
        end -= 1
    return "".join(lines[:start]) + block + "".join(lines[end:])


# ------------------------------------------------------------- rolling back

def next_patch(version: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def _release_on_chain(replay: Replay, agent: str, version: str) -> dict[str, Any]:
    names = replay.names_of(agent)
    found = [e["body"] for e in replay.releases if e["body"].get("agent") in names
             and e["body"].get("to_version") == version]
    if not found:
        raise ValueError(f"the evidence chain has no release {version} of {agent}")
    return found[-1]


def _archive_of(workdir: Path, body: dict[str, Any]) -> Archived:
    kept = archived_release(workdir, body)
    if kept is not None:
        return kept
    version = body.get("to_version")
    path = _archive_path(workdir, str(body.get("agent")), str(version))
    if not path.exists():
        raise FileNotFoundError(f"release {version} has no archive in {path.parent}; releases "
                                f"are archived from Brevet 0.4.0 on")
    found = _load(path) or {}
    try:
        same_lock = lock_digest(CapabilitiesLock(**found["lock"])) == body.get("lockfile_hash")
    except (KeyError, TypeError, ValueError):
        same_lock = False
    raise ValueError(f"the archive of release {version} does not match the "
                     f"{'manifest' if same_lock else 'lock'} the evidence chain recorded for it")


def _entry_now(entry: LockedCapability, replay: Replay, caps) -> tuple[LockedCapability | None, str]:
    """An archived entry as a rollback may ship it today, or why it may not.
    It keeps the layer it had then, or a lower one a person has set since."""
    from brevet.lifecycle import weaker_layer
    cid = entry.capability_id
    if replay.recall_of(cid, entry.content_hash):
        return None, "recalled"
    decision = replay.decisions.get(cid)
    if decision is None or decision["body"].get("outcome") != "promote":
        return None, "decided against"
    if caps.as_released(entry) is None:
        return None, "the store no longer holds it as that release shipped it"
    now = str(decision["body"].get("to_layer"))
    if weaker_layer(entry.authority_layer, now) == entry.authority_layer:
        return entry, ""
    return entry.model_copy(update={
        "authority_layer": now, "approved_by": decision["body"].get("approver"),
        "approved_at": decision.get("created_at"),
        "promotion_ref": decision.get("envelope_id")}), ""


def check_restores(workdir: Path, replay: Replay, manifest: AgentManifest,
                   lock: CapabilitiesLock, channel: str, version: str) -> None:
    """Refuse a release that calls itself a rollback and ships something else.
    A rollback needs no gate, so it may only bring back what passed one."""
    from brevet.evals import manifest_core
    body = _release_on_chain(replay, manifest.agent, version)
    then = _archive_of(workdir, body)
    if _CHANNELS.index(channel) > _CHANNELS.index(body.get("channel", "shadow")):
        raise ValueError(f"a rollback returns to release {version} on its {body.get('channel')} "
                         f"channel or a lower one, not {channel}; a wider channel needs a "
                         f"release with its own evidence")
    for entry in lock.resolved:
        was = then.entries.get(entry.capability_id)
        if was is None or (was.content_hash, was.conditions_digest, was.kind) != (
                entry.content_hash, entry.conditions_digest, entry.kind) \
                or not _no_higher(entry, was):
            raise ValueError(f"release {version} did not ship {entry.capability_id} like this, "
                             f"so this release does not restore it; it needs its own evidence")
    if manifest_core(manifest) != manifest_core(then.manifest) or sorted(
            (c.component_id, c.digest) for c in lock.harness) != sorted(
            (c.component_id, c.digest) for c in then.lock.harness):
        raise ValueError(f"release {version} shipped another agent.yaml or harness, so this "
                         f"release does not restore it; it needs its own evidence")


def _no_higher(entry: LockedCapability, was: LockedCapability) -> bool:
    from brevet.lifecycle import weaker_layer
    return weaker_layer(entry.authority_layer, was.authority_layer) == entry.authority_layer


def plan_rollback(workdir: Path, replay: Replay, store, manifest_path: Path | None,
                  target: str, *, agent: str) -> dict[str, Any]:
    """What rolling back to release ``target`` would ship and restore,
    checked against the evidence chain."""
    body = _release_on_chain(replay, agent, target)
    then = _archive_of(workdir, body)
    caps = store.all()
    entries, dropped = [], []
    for entry in then.lock.resolved:
        now, why = _entry_now(entry, replay, caps)
        if now is None:
            dropped.append({"capability_id": entry.capability_id, "why": why})
        else:
            entries.append(now)
    # What to restore comes from the archived lock, which the chain vouches for,
    # never from the archive's own file list; every object is re-hashed.
    restore, missing, locked = [], [], set()
    for comp in then.lock.harness:
        if comp.kind != "file":
            continue
        label = comp.component_id[5:]
        locked.add(label)
        path = _safe_path(label, manifest_path)
        current = _file_digest(path) if path.is_file() else None
        if current == comp.digest:
            continue
        if _object(workdir, comp.digest) is None:
            missing.append(label)
            continue
        restore.append({"label": label, "path": str(absolute(path)), "digest": comp.digest,
                        "now": current, "mode": then.modes.get(label),
                        "unreleased": current is not None and _object(workdir, current) is None})
    if missing:
        raise FileNotFoundError("the archive no longer holds the exact content of "
                                + ", ".join(missing))
    added = sorted(label for label in _file_paths(then.manifest, manifest_path, workdir)
                   if label not in locked)
    for label in added:
        _safe_path(label, manifest_path)
    harness = ([HarnessComponent(**c.model_dump()) for c in then.lock.harness],
               list(then.lock.harness_sources))
    return {"target": target, "manifest": then.manifest, "entries": entries, "dropped": dropped,
            "restore": restore, "added": added, "harness": harness,
            "channel": body.get("channel", "shadow")}


def _aside(workdir: Path, folder: Path, label: str) -> Path:
    """Where a file goes when it is set aside, beside any kept there before."""
    dest = folder / ("home" if label.startswith("~/") else "root" if label.startswith("/")
                     else "project") / label.removeprefix("~/").lstrip("/")
    n = 1
    while dest.exists():
        dest = dest.with_name(f"{dest.name}.{n}")
        n += 1
    return dest


def prepare_rollback(workdir: Path | str, ledger, store, manifest_path: Path | None,
                     current: AgentManifest, *, target: str, approver: str,
                     as_version: str | None = None, channel: str | None = None,
                     rationale: str = "", remove_added: bool = False,
                     replay: Replay | None = None) -> dict[str, Any]:
    """Validate a rollback and return its plan with the payload an approver
    signs (a release that names the version it restores)."""
    from brevet.lifecycle import prepare_release
    wd = absolute(workdir)
    replay = replay or Replay(ledger.read())
    plan = plan_rollback(wd, replay, store, manifest_path, target, agent=current.agent)
    if plan["added"] and not remove_added:
        raise ValueError(
            f"files added since release {target} would leave the restored agent "
            f"drifting: {', '.join(plan['added'][:5])}. Remove them, or roll back with "
            f"remove_added (--remove-added) to set them aside in the workspace")
    newest, _problem = replay.newest_release(current.agent)
    restored = plan["manifest"].model_copy(deep=True)
    restored.version, restored.signature = current.version, None
    following = (newest["body"].get("to_version") if newest else None) or current.version
    version = as_version or next_patch(following)
    chan = channel or plan["channel"]
    if chan not in _CHANNELS:
        raise ValueError(f"channel must be {', '.join(_CHANNELS)}; got {chan!r}")
    why = rationale or f"Roll back to {target}."
    set_aside = list(plan["added"]) if remove_added else []
    prepared = prepare_release(
        restored, store, to_version=version, channel=chan, approver=approver,
        eval_summary={"source": "rollback", "restores": target}, rationale=why,
        harness=plan["harness"], ledger=ledger, replay=replay, entries=plan["entries"],
        restores=target, set_aside=set_aside)
    folder = wd / "set-aside" / _now().replace(":", "-")
    changes = {
        "restore": [{**item, "keep": str(_aside(wd, folder, item["label"]))}
                    for item in plan["restore"]],
        "set_aside_files": [{"label": label, "path": str(absolute(_safe_path(label, manifest_path))),
                             "to": str(_aside(wd, folder, label))} for label in set_aside]}
    plan.update({"restored": restored, "version": version, "channel": chan, "rationale": why,
                 "lock": prepared.lock, "payload": prepared.payload, "set_aside": set_aside,
                 "approver": prepared.record.approved_by, "changes": changes,
                 "kept": [i["label"] for i in plan["restore"] if i["unreleased"]],
                 "restored_files": [i["label"] for i in plan["restore"]]
                 + [f"{label} (set aside)" for label in set_aside]})
    return plan


def describe_release(workdir: Path, replay: Replay, caps, plan: dict[str, Any]) -> list[str]:
    """What a release would change, in plain text: the evidence behind it, the
    rules and eval cases it adds or drops, and every harness component and
    setting that differs from the release before."""
    from brevet.approvals import _evidence_text
    from brevet.display import one_line, plain
    from brevet.harness import compare
    payload, lock = plan["payload"], plan["lock"]
    newest, _problem = replay.newest_release(payload.get("renamed_from") or payload["agent"])
    before = archived_release(workdir, newest["body"]) if newest else None
    if payload.get("restores"):
        what = (f"Roll {plain(payload['agent'])} back to release {payload['restores']}, as "
                f"release {payload['to_version']}")
        lines = []
    else:
        what = f"Release {plain(payload['agent'])} {payload['from_version']} -> {payload['to_version']}"
        lines = [f"  Evidence: {_evidence_text(plan['eval_summary'])}"]
    lines.insert(0, f"{what} on the {payload['channel']} channel, as {plain(payload['approver'])}.")
    if payload.get("renamed_from"):
        lines.append(f"  It was called {plain(payload['renamed_from'])} until now.")
    if payload.get("rationale"):
        lines.append(f"  Reason: {one_line(payload['rationale'], 600)}")
    was = before.entries if before else {}
    now = {e.capability_id: e for e in lock.resolved}

    def titled(cid: str, entry: LockedCapability) -> str:
        cap = caps.get(cid)
        return f"    {cid} [{entry.authority_layer}] {one_line(cap.title) if cap else ''}".rstrip()

    rules = {c: e for c, e in now.items() if e.kind != "eval_case"}
    lines.append(f"  Ships {len(rules)} rule(s) and {len(now) - len(rules)} eval case(s).")
    for label, picked in (
            ("Rules it adds", {c: e for c, e in rules.items() if c not in was}),
            ("Rules it drops", {c: e for c, e in was.items()
                                if c not in now and e.kind != "eval_case"}),
            ("Rules whose layer or conditions change", {
                c: e for c, e in rules.items() if c in was and (
                    e.authority_layer, e.conditions_digest) != (
                    was[c].authority_layer, was[c].conditions_digest)})):
        if picked:
            lines += [f"  {label}:", *(titled(c, e) for c, e in picked.items())]
    cases = [sum(e.kind == "eval_case" and c not in b for c, e in a.items())
             for a, b in ((now, was), (was, now))]
    if any(cases) and before:
        lines.append(f"  Eval cases: {cases[0]} added, {cases[1]} dropped")
    if plan.get("dropped"):
        lines += ["  Left out of the release it restores:",
                  *(f"    {d['capability_id']}: {d['why']}" for d in plan["dropped"])]
    changed = compare(before.lock.harness if before else [], lock.harness) if before else []
    if changed:
        lines += ["  Harness changes:",
                  *(f"    {c['change']}: {plain(c['component_id'])}" for c in changed)]
    settings = _changed_settings(before.manifest, plan.get("manifest_after")
                                 or plan["restored"]) if before else []
    if settings:
        lines.append(f"  Settings that change in agent.yaml: {', '.join(settings)}")
    if plan.get("restored_files"):
        lines += ["  Files on disk:", *(f"    restore {plain(i['label'])}" + (
            " (its content now is in no release; a copy is set aside)" if i["unreleased"] else "")
            for i in plan["restore"]), *(f"    set aside {plain(x)}" for x in plan["set_aside"])]
    return lines


def _changed_settings(was: AgentManifest, now: AgentManifest) -> list[str]:
    """The settings two manifests differ in, as ``block.setting``."""
    a, b = was.unsigned_payload(), now.unsigned_payload()
    out = []
    for key in sorted({*a, *b} - {"version", "release"}):
        x, y = a.get(key), b.get(key)
        if isinstance(x, dict) and isinstance(y, dict):
            out += [f"{key}.{k}" for k in sorted({*x, *y}) if x.get(k) != y.get(k)]
        elif x != y:
            out.append(key)
    return out


def rollback(workdir: Path | str, ledger, store, signer, manifest_path: Path | None,
             current: AgentManifest, *, target: str, approver: str,
             as_version: str | None = None, channel: str | None = None,
             rationale: str = "", approval: dict[str, Any] | None = None,
             remove_added: bool = False):
    """Return the agent to release ``target`` as a new signed release, and
    restore the harness files that release named. Returns the signed
    manifest, the lock, the release record and the plan."""
    with workspace_lock(workdir):
        finish_publishing(workdir, ledger)
        plan = prepare_rollback(workdir, ledger, store, manifest_path, current, target=target,
                                approver=approver, as_version=as_version, channel=channel,
                                rationale=rationale, remove_added=remove_added)
        manifest, lock, record = ship(
            workdir, manifest_path, plan["restored"], store, ledger, signer,
            changes=plan["changes"], to_version=plan["version"], channel=plan["channel"],
            approver=approver, eval_summary={"source": "rollback", "restores": target},
            rationale=plan["rationale"], approval=approval, harness=plan["harness"],
            entries=plan["entries"], restores=target, set_aside=plan["set_aside"])
    return manifest, lock, record, plan


# ------------------------------------------------------------- evidence and policy

def harness_without_agent(workdir: Path, manifest_path: Path, manifest: AgentManifest,
                          replay: Replay) -> tuple[list[HarnessComponent], list[str]]:
    """The harness a release locks when the running agent cannot be seen, as
    from the command line: the files the manifest names, and the agent and
    library components of the release before. Without that release's lock the
    next one would stop covering the agent, so it is refused."""
    from brevet.harness import inventory
    from brevet.lifecycle import _lineage
    _name, body = _lineage(manifest, replay)
    previous = released_lock(workdir, manifest_path, body) if body else None
    if body is not None and previous is None:
        raise NotNow(f"the capabilities.lock of release {body.get('to_version')} is missing or "
                     f"was changed, and the workspace keeps no archive of it. Restore the file "
                     f"from version control, then release")
    return inventory(manifest, manifest_path, workdir=workdir, previous=previous)


def evidence(ledger, store, manifest: AgentManifest, harness, *, to_version: str,
             approver: str, evals: tuple[Any, Any] | None = None, delta_in: float | None = None,
             delta_out: float | None = None) -> dict[str, Any]:
    """The eval summary a release records: bound to two eval runs when they
    are given (the deltas then come from the runs), otherwise the deltas the
    approver attests. An attested delta that was not given stays unknown, and
    an unknown delta passes no gate."""
    from brevet.evals import bind_evals
    from brevet.lifecycle import build_lock
    if evals is None or not all(evals):
        return {"source": "attested", "attested_by": approver, "delta_held_in": delta_in,
                "delta_held_out": delta_out, "gate": "conservative"}
    replay = Replay(ledger.read())
    preview = build_lock(manifest.model_copy(update={"version": to_version}), store, harness,
                         replay=replay)
    summary = bind_evals(ledger, evals[0], evals[1], agent=manifest.agent, lock=preview,
                         harness=harness, manifest=manifest, store=store, replay=replay)
    for given, key in ((delta_in, "delta_held_in"), (delta_out, "delta_held_out")):
        if given is not None and abs(given - summary[key]) > 1e-9:
            raise ValueError(f"{key} {given} differs from the measured {summary[key]}; "
                             f"leave the deltas to the eval runs")
    return summary


def released_manifest(workdir: Path, manifest_path: Path, ledger) -> tuple[AgentManifest, str]:
    """The manifest of the latest release on the chain, with its channel, for
    policies that must not follow unreleased edits to agent.yaml (the tool
    hook, the approver identity policy). Raises when it cannot be
    established: the chain must replay intact and hold its anchored heads."""
    from brevet import anchor as anchors
    finish_publishing(workdir, ledger)
    ok, n = ledger.verify()
    if not ok:
        raise PermissionError(f"the evidence chain is broken at envelope {n + 1}; "
                              f"run brevet verify")
    replay = Replay(ledger.read())
    on_disk = read_manifest(manifest_path)
    newest, problem = replay.newest_release(on_disk.agent)
    if newest is None and replay.releases:   # renamed in agent.yaml and not released yet
        newest, problem = replay.releases[-1], ""
    released, channel = on_disk, "shadow"  # nothing released: nothing may act
    if newest is not None:
        body = newest["body"]
        version, channel = body.get("to_version"), body.get("channel", "shadow")
        if problem:
            raise PermissionError(f"release {version} does not count ({problem}); "
                                  f"run brevet verify")
        kept = archived_release(workdir, body)
        if kept is not None:
            released = kept.manifest.model_copy(deep=True)
        elif not body.get("manifest_hash"):
            raise ValueError(f"release {version} predates recorded manifest digests, so its "
                             f"manifest cannot be established; release again")
        elif object_sha256(on_disk.unsigned_payload()) == body["manifest_hash"]:
            ensure_archive(workdir, on_disk, released_lock(workdir, manifest_path, body),
                           manifest_path, body)
        else:
            raise ValueError(f"agent.yaml is not the manifest of release {version}, and that "
                             f"release has no archive to read it from; release again")
    refs = anchors.configured(workdir, on_disk)
    refs += [r for r in anchors.configured(workdir, released) if r not in refs]
    report = anchors.check(ledger, workdir, manifest=released, refs=refs)
    if not report["ok"]:
        raise PermissionError("the evidence chain does not match its anchors: "
                              + "; ".join(report["problems"]))
    return released, channel


def release_warnings(manifest: AgentManifest, manifest_path: Path | str | None,
                     workdir: Path | str) -> list[str]:
    """What the person making a release should know about its manifest."""
    from brevet.harness import unmatched_patterns
    from brevet.workspace import unknown_settings
    out = []
    missing = unmatched_patterns(manifest, manifest_path, workdir=workdir)
    if missing:
        out.append(f"these bindings.harness_files patterns match no file, so nothing they name "
                   f"is under change control: {', '.join(missing)}")
    unknown = unknown_settings(manifest_path) if manifest_path and Path(manifest_path).exists() \
        else []
    if unknown:
        out.append(f"Brevet does not know these settings in {Path(manifest_path).name}, so they "
                   f"have no effect: {', '.join(unknown)}. A setting belongs under its block, "
                   f"such as bindings.harness_files")
    return out
