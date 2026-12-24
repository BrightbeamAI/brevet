"""Signed approvals: proof that a named person took each decision.

An approver holds an Ed25519 key that lives outside the workspace, encrypted
with a passphrase only they know. An agent that can call every Brevet tool
still cannot approve anything, because it cannot sign. Once a workspace
registers its first approver, every dawn decision, release and recall must
carry approver signatures:

    request   anyone, including an agent over MCP, asks for a decision; the
              exact decision is stored in the workspace as a pending request
    approve   the person reads in a terminal what it does (``brevet approve``),
              unlocks their key with the passphrase and signs it
    apply     with enough signatures (the named human, or the threshold of a
              mission group's members), Brevet applies the decision and
              records the signatures on the evidence chain

A request names the chain it was made on, so a signature given for one
workspace does nothing in another, and it is used once. A signed request that
is declined, or that can no longer be applied as it was signed, is closed on
the chain, and its signatures are worth nothing after that.

The approver register lives on the evidence chain as ``brevet.approver``
envelopes. The first approver registers themselves; every later change must
be signed by an approver already registered, and a new key must also sign its
own registration, proving its holder has it. No member acting alone can
weaken a mission group: changing its threshold, adding or removing a member,
or replacing a member's key needs the group's own quorum, and founding a
further group needs the quorum of one that exists. An approver can always
withdraw their own key, except the last one. ``verify_approvals`` replays the
chain and checks every signature against the register as it stood then
(``brevet.replay``).

Who holds each key is checked against an identity source the organisation
already trusts, when the manifest names one (``runtime_safety.approvals``):

    allowed_signers: <path>   an OpenSSH allowed-signers file, the format git
                              uses for signed commits, mapping each person's
                              email to their public keys (``BREVET_ALLOWED_SIGNERS``
                              names one too)
    github: true              each approver names their GitHub account, and the
                              key must be one of the keys GitHub publishes for it

An approver key can be the person's existing SSH key (``brevet approver add
--ssh-key``), so the key an organisation already verified is the one that
signs. The SSH key needs a passphrase, or any program on the machine could
sign with it. A registration whose key the identity source does not list is
refused. Register at least two approvers, so a lost key can be revoked and
replaced by the other.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import struct
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from brevet.canonical import canonical_json, content_sha256, object_sha256, write_new_file
from brevet.display import describe_capability, one_line, plain
from brevet.identity import require_identity
from brevet.models import AgentManifest, HarnessComponent, _now, new_id
from brevet.replay import (  # verify_envelopes: for existing imports
    REQUEST_FIELDS,
    Needs,
    Register,
    Replay,
    decider_of,
    verify_envelopes,  # noqa: F401
)
from brevet.workdir import append_line, read_lines
from brevet.workspace import (
    NotNow,
    UnreadableManifest,
    Workspace,
    absolute,
    find_manifest,
    open_workspace,
    workspace_lock,
)

MIN_PASSPHRASE = 8

# ------------------------------------------------------------- keys

def key_dir(directory: str | Path | None = None) -> Path:
    """Where approver keys live: outside any workspace, by default
    ~/.config/brevet/approvers (override with BREVET_APPROVER_DIR)."""
    if directory:
        return Path(directory).expanduser()
    env = os.environ.get("BREVET_APPROVER_DIR")
    return Path(env).expanduser() if env else Path.home() / ".config" / "brevet" / "approvers"


def _stem(identity: str) -> str:
    return re.sub(r"[^A-Za-z0-9._@-]", "_", identity)


@dataclass
class ApproverKey:
    identity: str
    _key: Ed25519PrivateKey = field(repr=False)

    @property
    def public_key(self) -> str:
        return self._key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()

    def sign(self, payload: dict[str, Any]) -> str:
        return self._key.sign(canonical_json(payload).encode("utf-8")).hex()


def create_key(identity: str, passphrase: str,
               directory: str | Path | None = None) -> ApproverKey:
    """Create a passphrase-protected approver key for a person."""
    who = require_identity(identity, role="approver key holder")
    if not who.startswith("human:"):
        raise ValueError("approver keys belong to people: use a human:<who> identity, "
                         "and register it as a member of a mission group")
    if len(passphrase or "") < MIN_PASSPHRASE:
        raise ValueError(f"choose a passphrase of at least {MIN_PASSPHRASE} characters")
    d = _own_folder(key_dir(directory))
    pem_path = d / f"{_stem(who)}.pem"
    if pem_path.exists() or (d / f"{_stem(who)}.json").exists():
        raise FileExistsError(f"an approver key for {who} already exists in {d}")
    key = Ed25519PrivateKey.generate()
    write_new_file(pem_path, key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(passphrase.encode("utf-8"))))
    approver = ApproverKey(who, key)
    _describe_key(d, approver)
    return approver


def _own_folder(d: Path) -> Path:
    if not d.exists():
        d.mkdir(parents=True)
        try:
            d.chmod(0o700)
        except OSError:  # pragma: no cover
            pass
    return d


def _describe_key(d: Path, key: ApproverKey, **more: str) -> None:
    (d / f"{_stem(key.identity)}.json").write_text(json.dumps(
        {"identity": key.identity, "public_key": key.public_key, **more, "created_at": _now()},
        indent=2), encoding="utf-8")


def has_key(identity: str, directory: str | Path | None = None) -> bool:
    """Whether this machine has an approver key for a person, registered or
    not, so a registration that was refused can be asked for again with it."""
    d, stem = key_dir(directory), _stem(require_identity(identity, role="approver key holder"))
    return any((d / f"{stem}{ending}").exists() for ending in (".pem", ".json"))


def use_ssh_key(identity: str, ssh_key: str | Path,
                directory: str | Path | None = None) -> str:
    """Make a person's existing Ed25519 SSH key their approver key. Only the
    path is recorded; the private key stays where it is, under its own
    passphrase. Returns the public key."""
    who = require_identity(identity, role="approver key holder")
    if not who.startswith("human:"):
        raise ValueError("approver keys belong to people: use a human:<who> identity")
    path = Path(ssh_key).expanduser()
    pub = path.with_name(path.name + ".pub")
    if not path.exists():
        raise FileNotFoundError(f"no SSH key at {path}")
    if not pub.exists():
        raise FileNotFoundError(f"the public half of {path} ({pub}) is missing")
    _refuse_open_key(path, ", or leave out --ssh-key to create an approver key")
    public_key = ssh_to_hex(pub.read_text(encoding="utf-8"))
    d = _own_folder(key_dir(directory))
    meta = d / f"{_stem(who)}.json"
    if meta.exists() or (d / f"{_stem(who)}.pem").exists():
        raise FileExistsError(f"an approver key for {who} already exists in {d}")
    meta.write_text(json.dumps({"identity": who, "public_key": public_key,
                                "ssh_key": str(path.resolve()), "created_at": _now()},
                               indent=2), encoding="utf-8")
    return public_key


def _refuse_open_key(path: Path, otherwise: str = "") -> None:
    """Refuse an SSH key that opens without a passphrase: its signature would
    say nothing about who used it."""
    try:
        serialization.load_ssh_private_key(path.read_bytes(), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        return
    raise PermissionError(
        f"the SSH key at {path} has no passphrase, so any program on this machine, an agent "
        f"included, could sign with it. Give it one with 'ssh-keygen -p -f {path}'{otherwise}")


def load_key(identity: str, passphrase: str,
             directory: str | Path | None = None) -> ApproverKey:
    """Unlock a person's approver key with their passphrase."""
    who = require_identity(identity, role="approver key holder")
    d = key_dir(directory)
    pem_path = d / f"{_stem(who)}.pem"
    meta_path = d / f"{_stem(who)}.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    if pem_path.exists():
        data, load = pem_path.read_bytes(), serialization.load_pem_private_key
    elif meta.get("ssh_key"):
        _refuse_open_key(Path(meta["ssh_key"]))
        data, load = Path(meta["ssh_key"]).read_bytes(), serialization.load_ssh_private_key
    else:
        raise FileNotFoundError(f"no approver key for {who} in {d}")
    try:
        key = load(data, password=(passphrase or "").encode("utf-8") or None)
    except UnsupportedAlgorithm:
        raise RuntimeError('a passphrase-protected SSH key needs the bcrypt package: '
                           'pip install "brevet[ssh]"') from None
    except (ValueError, TypeError):
        raise PermissionError(f"wrong passphrase for {who}") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise TypeError(f"the approver key for {who} is not an Ed25519 key")
    approver = ApproverKey(who, key)
    if meta.get("public_key") and meta["public_key"] != approver.public_key:
        raise PermissionError(f"the key for {who} no longer matches the one recorded")
    if not meta:   # the process that created the key stopped before describing it
        _describe_key(d, approver)
    return approver


# ------------------------------------------------------------- identity

def ssh_to_hex(line: str) -> str:
    """The raw Ed25519 public key in an OpenSSH ``ssh-ed25519 AAAA...`` line."""
    parts = line.split()
    idx = next((i for i, p in enumerate(parts) if p == "ssh-ed25519"), None)
    if idx is None or idx + 1 >= len(parts):
        raise ValueError("not an ssh-ed25519 public key")
    blob = base64.b64decode(parts[idx + 1])
    (n,) = struct.unpack(">I", blob[:4])
    kind, rest = blob[4:4 + n], blob[4 + n:]
    (m,) = struct.unpack(">I", rest[:4])
    if kind != b"ssh-ed25519" or m != 32:
        raise ValueError("not an ssh-ed25519 public key")
    return rest[4:36].hex()


def hex_to_ssh(public_key: str) -> str:
    raw = bytes.fromhex(public_key)
    blob = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", len(raw)) + raw
    return "ssh-ed25519 " + base64.b64encode(blob).decode("ascii")


_OPTION = re.compile(r'(cert-authority|(?:namespaces|valid-after|valid-before)="[^"]*"'
                     r'|(?:namespaces|valid-after|valid-before)=[^\s,"]*)')
_KEYTYPE = re.compile(r"^(ssh-|ecdsa-|sk-)")


def _signer_line(line: str) -> dict[str, Any] | None:
    """One allowed-signers entry: principals, options and the Ed25519 key."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    head = re.match(r'("([^"]*)"|\S+)\s+(.*)', line)
    if not head:
        return None
    principals, rest = (head.group(2) if head.group(2) is not None else head.group(1)), head.group(3)
    options: dict[str, str] = {}
    if not _KEYTYPE.match(rest):
        parts = re.match(r'((?:[^\s"]|"[^"]*")+)\s+(.*)', rest)
        if not parts:
            return None
        for item in re.findall(r'(?:[^,"]|"[^"]*")+', parts.group(1)):
            if not _OPTION.fullmatch(item):
                return None  # an option OpenSSH would not accept: the line vouches for nothing
            key, _, value = item.partition("=")
            options[key] = value.strip('"')
        rest = parts.group(2)
    if "cert-authority" in options:
        return None  # a certificate authority vouches for certificates, and this is a raw key
    tokens = rest.split()
    if len(tokens) < 2 or tokens[0] != "ssh-ed25519":
        return None
    return {"principals": [p for p in principals.split(",") if p],
            "key": ssh_to_hex(" ".join(tokens[:2])),
            "namespaces": options.get("namespaces"),
            "valid_after": options.get("valid-after"),
            "valid_before": options.get("valid-before")}


def allowed_signers(path: str | Path) -> list[dict[str, Any]]:
    """The Ed25519 entries of an OpenSSH allowed-signers file (the format git
    uses for signed commits). Malformed lines and certificate authorities are
    skipped."""
    out = []
    for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        try:
            entry = _signer_line(line)
        except (ValueError, struct.error, IndexError):
            continue
        if entry:
            out.append(entry)
    return out


def _ssh_time(text: str | None, *, end: bool) -> Any:
    """An allowed-signers timestamp: YYYYMMDD[HHMM[SS]], UTC with a Z."""
    from datetime import datetime, timezone
    if not text:
        return None
    utc = text.endswith(("Z", "z"))
    digits = text.rstrip("Zz")
    fmt = {8: "%Y%m%d", 12: "%Y%m%d%H%M", 14: "%Y%m%d%H%M%S"}.get(len(digits))
    if fmt is None:
        raise ValueError(f"unreadable allowed-signers time {text!r}")
    zone = timezone.utc if utc else datetime.now().astimezone().tzinfo
    when = datetime.strptime(digits + "+0000", fmt + "%z").replace(tzinfo=zone)
    if len(digits) == 8 and end:
        when = when.replace(hour=23, minute=59, second=59)
    return when


def signer_listed(email: str, key: str, entries: list[dict[str, Any]]) -> bool:
    """Whether an entry lists this key for this email now: its principals
    match (``!`` negates), its namespaces allow Brevet (or git, whose file it
    may be) and its validity window holds."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    for entry in entries:
        if entry["key"] != key:
            continue
        positive = [p for p in entry["principals"] if not p.startswith("!")]
        negative = [p[1:] for p in entry["principals"] if p.startswith("!")]
        if not any(fnmatch.fnmatchcase(email.lower(), p.lower()) for p in positive) \
                or any(fnmatch.fnmatchcase(email.lower(), p.lower()) for p in negative):
            continue
        spaces = entry.get("namespaces")
        if spaces is not None and not {"brevet", "git"} & {n.strip() for n in spaces.split(",")}:
            continue
        try:
            after = _ssh_time(entry.get("valid_after"), end=False)
            before = _ssh_time(entry.get("valid_before"), end=True)
        except ValueError:
            continue
        if (after and now < after) or (before and now > before):
            continue
        return True
    return False


_GITHUB_NAME = re.compile(r"[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}")


def github_name(name: str, what: str = "account") -> str:
    """A GitHub account or organisation name. Anything else, such as a path,
    would send the check to another page."""
    if not _GITHUB_NAME.fullmatch(str(name)):
        raise ValueError(f"{one_line(name)!r} is not the name of a GitHub {what}")
    return str(name)


def github_keys(user: str) -> set[str] | None:
    """The Ed25519 keys GitHub publishes for an account, or None when GitHub
    cannot be reached."""
    github_name(user)
    try:
        with urllib.request.urlopen(f"https://github.com/{user}.keys", timeout=10) as resp:
            text = resp.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    keys = set()
    for line in text.splitlines():
        try:
            keys.add(ssh_to_hex(line))
        except ValueError:
            continue
    return keys


def github_member(org: str, user: str) -> bool | None:
    """Whether an account is a public member of a GitHub organisation, or
    None when GitHub cannot be reached."""
    url = (f"https://api.github.com/orgs/{github_name(org, 'organisation')}/public_members/"
           f"{github_name(user)}")
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status == 204
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def identity_policy(workdir: str | Path,
                    manifest_path: str | Path | None = None) -> dict[str, Any]:
    """Where approver identities are checked. Sources outside the workspace
    come first: ``~/.config/brevet/approvals.yaml`` (or ``BREVET_CONFIG_DIR``)
    and ``BREVET_ALLOWED_SIGNERS``; then ``runtime_safety.approvals`` in the
    released manifest (the manifest on disk only before any release), found
    at ``manifest_path`` or, without one, beside the workspace folder. Every
    allowed-signers file named must list a key. A manifest that is named and
    missing, or that cannot be read, stops the check with an error."""
    import yaml

    from brevet.anchor import config_dir
    from brevet.releases import released_manifest
    files: list[str] = []
    policy: dict[str, Any] = {}

    def take(source: dict[str, Any], folder: Path) -> None:
        if source.get("allowed_signers"):   # a relative path starts at the file that names it
            files.append(str(folder / Path(str(source["allowed_signers"])).expanduser()))
        for key in ("github", "github_org"):
            if source.get(key):
                policy[key] = source[key]

    user = config_dir() / "approvals.yaml"
    if user.exists():
        take(yaml.safe_load(user.read_text(encoding="utf-8")) or {}, user.parent)
    if os.environ.get("BREVET_ALLOWED_SIGNERS"):
        files.append(os.environ["BREVET_ALLOWED_SIGNERS"])
    if manifest_path is not None and not Path(manifest_path).expanduser().exists():
        raise PermissionError(f"cannot read the approver identity policy: the manifest "
                              f"{manifest_path} does not exist")
    ws = open_workspace(workdir, manifest_path, create=True)
    if ws.manifest_path.exists():
        try:
            manifest, _ = released_manifest(ws.workdir, ws.manifest_path,
                                            ws.ledger(anchoring=False, mirror=False))
        except (yaml.YAMLError, ValueError) as e:
            raise NotNow(f"cannot read the approver identity policy: {e}") from None
        take(((manifest.runtime_safety or {}).get("approvals")) or {}, ws.manifest_path.parent)
    if files:
        policy["allowed_signers"] = files
    return policy


class Unreachable(str):
    """A check that could not be made."""


def identity_problems(payload: dict[str, Any], policy: dict[str, Any]) -> list[str]:
    """Why the identity source does not vouch for a new approver key."""
    who, key = payload.get("identity", ""), payload.get("public_key", "")
    email = who.split(":", 1)[1] if ":" in who else who
    problems = []
    files = policy.get("allowed_signers") or []
    for path in [files] if isinstance(files, str) else files:
        try:
            listed = signer_listed(email, key, allowed_signers(path))
        except OSError as e:
            problems.append(f"the allowed-signers file {path} cannot be read: {e}")
            continue
        if not listed:
            problems.append(f"the allowed-signers file {path} does not list this key for {email}")
    if policy.get("github") or policy.get("github_org"):
        user = payload.get("github")
        if not user:
            problems.append(f"{who} must name their GitHub account (--github)")
        else:
            try:
                keys = github_keys(user)
            except ValueError as e:
                return [*problems, str(e)]
            if keys is None:
                problems.append(Unreachable("GitHub could not be reached to verify the key; "
                                            "try again"))
            elif key not in keys:
                problems.append(f"GitHub does not publish this key for {user}")
            org = policy.get("github_org")
            if org and keys is not None:
                member = github_member(org, user)
                if member is None:
                    problems.append(Unreachable("GitHub could not be reached to check "
                                                "membership; try again"))
                elif not member:
                    problems.append(f"{user} is not a public member of the {org} organisation")
    return problems


def identity_report(register: Register, policy: dict[str, Any]) -> dict[str, Any]:
    """Every active approver's key checked against the identity source,
    however it reached the register. ``unverified`` lists keys the source
    does not vouch for; ``unchecked`` lists checks that could not be made
    (GitHub unreachable)."""
    unverified, unchecked = [], []
    for who, entry in sorted(register.active().items()):
        for problem in identity_problems({"identity": who, "public_key": entry["public_key"],
                                          "github": entry.get("github")}, policy):
            (unchecked if isinstance(problem, Unreachable) else unverified).append(
                {"identity": who, "problem": problem})
    return {"approvers": len(register.active()), "unverified": unverified,
            "unchecked": unchecked}


def local_identities(directory: str | Path | None = None) -> list[str]:
    """Identities with an approver key on this machine."""
    d = key_dir(directory)
    if not d.exists():
        return []
    out = []
    for meta in d.glob("*.json"):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if (meta.with_suffix(".pem").exists() or data.get("ssh_key")) and data.get("identity"):
            out.append(data["identity"])
    return sorted(out)


# ------------------------------------------------------------- reading the chain

def register_from_chain(ledger) -> Register:
    """The register as the evidence chain defines it now; changes that fail
    their checks are ignored here and reported by ``verify_approvals``."""
    return Replay(ledger.read()).register


def verify_approvals(ledger) -> dict[str, Any]:
    """Replay the chain and check every register change and every decision
    (``brevet.replay``)."""
    return Replay(ledger.read()).report()


def authorise(replay: Replay, kind: str, body: dict[str, Any]) -> None:
    """Refuse a decision that the chain would not count.

    Without registered approvers, decisions stay unsigned. With them, a valid
    approval is required, and each signed request can be applied only once."""
    approval = body if kind == "brevet.approver" else body.get("approval")
    if replay.register.enabled and approval is None:
        raise PermissionError(
            "this workspace requires signed approvals: request the decision, then sign "
            "it in a terminal with 'brevet approve'")
    if kind != "brevet.approver" and not replay.register.enabled and approval is not None:
        raise ValueError("no approvers are registered in this workspace, so it does "
                         "not take signed approvals; register one with "
                         "'brevet approver add'")
    problems = replay.problems(kind, body)
    if problems:
        what = "register change" if kind == "brevet.approver" else \
            "signed approval" if approval is not None else "decision"
        raise PermissionError(f"{what} rejected: " + "; ".join(problems))


# ------------------------------------------------------------- requests

class PendingRequests:
    """Requests awaiting signatures, one JSON line per version (latest wins)."""

    def __init__(self, workdir: str | Path):
        self.path = Path(workdir) / "approvals.jsonl"

    def _all(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for line in read_lines(self.path):
            try:
                req = json.loads(line)
            except ValueError:
                continue
            if isinstance(req, dict) and req.get("request_id"):
                out[req["request_id"]] = req
        return out

    def save(self, request: dict[str, Any]) -> None:
        append_line(self.path, json.dumps(request, ensure_ascii=False))

    def get(self, request_id: str) -> dict[str, Any]:
        req = self._all().get(request_id)
        if req is None:
            raise KeyError(f"no approval request '{request_id}'")
        return req

    def pending(self) -> list[dict[str, Any]]:
        return [r for r in self._all().values() if r.get("status") == "pending"]


def _open(workdir: str | Path, manifest_path: str | Path | None = None) -> tuple[Workspace, Replay]:
    ws = open_workspace(workdir, manifest_path, create=True)
    return ws, Replay(ws.ledger(anchoring=False, mirror=False).read())


def create_request(workdir: str | Path, payload: dict[str, Any], *, summary: str,
                   manifest_path: str | Path | None = None,
                   more: dict[str, Any] | None = None) -> dict[str, Any]:
    """Store a decision awaiting signatures. Asking again for the same
    decision returns the request already pending. ``more`` is what applying
    the decision needs besides its payload."""
    ws = open_workspace(workdir, manifest_path, create=True)
    with ws.lock():
        for existing in PendingRequests(ws.workdir).pending():
            if _decision(existing["payload"]) == payload and existing["payload"].get("chain"):
                return existing
        rid = new_id("req")
        payload = {**payload, "request_id": rid, "requested_at": _now(),
                   "chain": ws.ledger(anchoring=False, mirror=False).head()}
        request = {"request_id": rid, "payload": payload, "payload_hash": object_sha256(payload),
                   "signatures": [], "status": "pending", "summary": one_line(summary, 600),
                   "manifest_path": str(absolute(manifest_path)) if manifest_path else None,
                   "created_at": payload["requested_at"], **(more or {})}
        PendingRequests(ws.workdir).save(request)
    return request


def _decision(payload: dict[str, Any]) -> dict[str, Any]:
    """What a request asks for, without what makes it a request."""
    return {k: v for k, v in payload.items() if k not in REQUEST_FIELDS}


def _manifest_of(workdir: Path, request: dict[str, Any],
                 manifest_path: str | Path | None) -> Path:
    """The manifest a request is about: the one named now, the one it was made
    with, or the workspace's own. An older request could hold a path relative
    to wherever it was made, which says nothing here."""
    named = manifest_path or request.get("manifest_path")
    if named and (manifest_path or Path(named).is_absolute()):
        return absolute(named)
    return find_manifest(workdir)


def awaits(request: dict[str, Any], register: Register) -> set[str]:
    """The approvers whose signature a request still waits for: the person it
    names, the members of its mission group, or, for a register change, every
    other approver."""
    payload = request.get("payload") or {}
    if payload.get("kind") == "brevet.approver":
        who = {payload.get("identity")} if payload.get("change") == "add" else set()
        found = set(register.active()) - who
    else:
        name = decider_of(payload)
        found = {name} & set(register.active()) if name.startswith("human:") \
            else register.members(name)
    return found - {s.get("identity") for s in request.get("signatures") or []}


def sign_request(workdir: str | Path, request_id: str, key: ApproverKey) -> dict[str, Any]:
    """Add one person's signature to a pending request. Signing twice with the
    same key changes nothing. Only an approver on the register can sign, or a
    new key its own registration."""
    ws, replay = _open(workdir)
    with ws.lock():
        store = PendingRequests(ws.workdir)
        req = store.get(request_id)
        if req.get("status") != "pending":
            raise ValueError(f"request {request_id} no longer waits for signatures: it "
                             f"{'was applied' if req.get('status') == 'applied' else 'is closed'}")
        payload = req["payload"]
        if req.get("payload_hash") != object_sha256(payload) \
                or payload.get("request_id") != request_id or not payload.get("chain"):
            raise PermissionError(f"request {request_id} was changed, or was made by an earlier "
                                  f"version of Brevet; ask for the decision again")
        if any(s.get("identity") == key.identity and s.get("public_key") == key.public_key
               for s in req["signatures"]):
            return req
        entry = replay.register.active().get(key.identity)
        own = payload.get("change") == "add" and payload.get("identity") == key.identity \
            and payload.get("public_key") == key.public_key
        if not own and (entry is None or entry["public_key"] != key.public_key):
            raise PermissionError(
                f"{key.identity} is not an active approver of this workspace" if entry is None
                else f"this key is not the one registered for {key.identity}")
        req["signatures"].append({"identity": key.identity, "public_key": key.public_key,
                                  "signature": key.sign(payload), "signed_at": _now()})
        store.save(req)
    return req


def close_request(workdir: str | Path, request_id: str, reason: str) -> dict[str, Any]:
    """Close a request nobody will apply. Signatures it already has are closed
    with it on the evidence chain, so they can never be used."""
    ws, replay = _open(workdir)
    with ws.lock():
        store = PendingRequests(ws.workdir)
        req = store.get(request_id)
        if req.get("status") != "pending":
            raise ValueError(f"request {request_id} no longer waits for signatures: it "
                             f"{'was applied' if req.get('status') == 'applied' else 'is closed'}")
        if req["signatures"] and not replay.request_used(request_id):
            ws.ledger().append("brevet.request", {
                "request_id": request_id, "status": "closed", "reason": reason,
                "payload_hash": req["payload_hash"]})
        req["status"], req["error"] = "failed", reason
        store.save(req)
    return req


def _approval(req: dict[str, Any], register: Register | None = None) -> dict[str, Any]:
    """The approval a request amounts to. With ``register``, the signatures of
    approvers who have left it since are dropped."""
    signatures = req["signatures"]
    if register is not None and req["payload"].get("change") != "add":
        active = register.active()
        signatures = [s for s in signatures if s.get("identity") in active
                      and active[s["identity"]]["public_key"] == s.get("public_key")]
    return {"payload": req["payload"], "payload_hash": req["payload_hash"],
            "signatures": signatures}


# ------------------------------------------------------------- asking for a decision

def request_register_add(workdir: str | Path, key: ApproverKey,
                         groups: list[str] | None = None,
                         github: str | None = None,
                         manifest_path: str | Path | None = None) -> dict[str, Any]:
    """Ask to register (or rotate) an approver key; the key signs its own
    registration, so whoever approves it knows its holder has it. The
    manifest named here is where the identity policy is read when the
    registration is applied."""
    if not require_identity(key.identity, role="approver").startswith("human:"):
        raise ValueError("approver keys belong to people: use a human:<who> identity")
    groups = sorted({require_identity(g, role="group", mission_group=True)
                     for g in (groups or [])})
    payload = {"kind": "brevet.approver", "change": "add", "identity": key.identity,
               "public_key": key.public_key, "groups": groups, "group_quorum": True,
               "after": _register_head(workdir)}
    if github:
        payload["github"] = github_name(github)
    req = create_request(workdir, payload, manifest_path=manifest_path,
                         summary=f"register {key.identity}"
                                 + (f" in {', '.join(groups)}" if groups else ""))
    return sign_request(workdir, req["request_id"], key)


def _register_head(workdir: str | Path) -> str | None:
    """The state of the register a change is requested for: the chain hash of
    the last register change applied. A signed change applies only to that
    state, so a request made earlier, or on another chain, cannot be replayed
    once the register has moved on."""
    return _open(workdir)[1].register.head


def request_register_revoke(workdir: str | Path, identity: str) -> dict[str, Any]:
    who = require_identity(identity, role="approver")
    return create_request(workdir, {"kind": "brevet.approver", "change": "revoke",
                                    "identity": who, "group_quorum": True,
                                    "after": _register_head(workdir)},
                          summary=f"revoke {who}")


def request_threshold(workdir: str | Path, group: str, count: int) -> dict[str, Any]:
    g = require_identity(group, role="group", mission_group=True)
    return create_request(workdir, {"kind": "brevet.approver", "change": "threshold",
                                    "group": g, "threshold": int(count), "group_quorum": True,
                                    "after": _register_head(workdir)},
                          summary=f"require {count} signature(s) for {g}")


def request_promotion(workdir: str | Path, store, capability_id: str, outcome: str, *,
                      approver: str, to_layer: str = "advisory", notes: str = "",
                      manifest_path: str | Path | None = None) -> dict[str, Any]:
    """Ask for one dawn decision."""
    return request_promotions(workdir, store, {capability_id: outcome}, approver=approver,
                              to_layer=to_layer, notes=notes, manifest_path=manifest_path)[0]


def request_promotions(workdir: str | Path, store, decisions: dict[str, str], *,
                       approver: str, to_layer: str = "advisory", notes: str = "",
                       manifest_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Ask for several dawn decisions, an outcome for each capability id. All
    are checked before the first is asked for, so a mistake in one asks for
    none."""
    from brevet.lifecycle import prepare_promotion
    ws, replay = _open(workdir, manifest_path)
    caps, manifest = store.all(), ws.manifest()
    asked = [(cid, outcome, prepare_promotion(
        store, cid, outcome, approver=approver, to_layer=to_layer, notes=notes, replay=replay,
        caps=caps, manifest=manifest)) for cid, outcome in decisions.items()]
    return [create_request(
        workdir, payload, manifest_path=manifest_path,
        summary=f"{outcome} {cid}{f' to {layer.value}' if outcome == 'promote' else ''} "
                f"as {who}: {cap.title}")
        for cid, outcome, (cap, layer, who, payload) in asked]


def request_release(workdir: str | Path, manifest: AgentManifest, store, *, to_version: str,
                    channel: str, approver: str, eval_summary: dict[str, Any] | None = None,
                    rationale: str = "", manifest_path: str | Path | None = None,
                    harness: tuple[list, list[str]] | None = None) -> dict[str, Any]:
    """Ask for a release. The request keeps the harness inventory it was made
    with, so the release ships exactly what was signed."""
    from brevet.lifecycle import prepare_release
    ws, replay = _open(workdir, manifest_path)
    plan = prepare_release(
        manifest, store, to_version=to_version, channel=channel, approver=approver,
        eval_summary=eval_summary, rationale=rationale, harness=harness,
        ledger=ws.ledger(), replay=replay)
    rules = sum(r.kind != "eval_case" for r in plan.lock.resolved)
    parts = [f"{rules} rule(s)", f"{len(plan.lock.resolved) - rules} eval case(s)"]
    if plan.lock.harness:
        parts.append(f"{len(plan.lock.harness)} harness component(s)")
    more: dict[str, Any] = {"eval_summary": plan.record.eval_summary}
    if harness is not None:
        more["harness"] = {"components": [c.model_dump() for c in harness[0]],
                           "sources": list(harness[1])}
    return create_request(
        workdir, plan.payload, manifest_path=manifest_path, more=more,
        summary=f"release {manifest.agent} {plan.record.from_version} -> {to_version} on the "
                f"{plan.record.channel.value} channel as {plan.record.approved_by}, locking "
                f"{', '.join(parts)}; evidence: {_evidence_text(plan.record.eval_summary)}")


def _evidence_text(summary: dict[str, Any]) -> str:
    source = summary.get("source")
    if source == "rollback":
        return "none needed, since it brings an earlier release back"
    if source != "measured" and summary.get("delta_held_in") is None \
            and summary.get("delta_held_out") is None:
        return "none given, which only a shadow release may do"
    deltas = ", ".join(f"{label} {'not given' if (v := summary.get(key)) is None else f'{v:+g}'}"
                       for key, label in (("delta_held_in", "held-in"),
                                          ("delta_held_out", "held-out")))
    return (f"measured by eval runs {summary.get('before')} and {summary.get('after')} ({deltas})"
            if source == "measured" else f"deltas the approver attests ({deltas})")


def request_rollback(workdir: str | Path, manifest: AgentManifest, store, *, target: str,
                     approver: str, as_version: str | None = None, channel: str | None = None,
                     rationale: str = "", remove_added: bool = False,
                     manifest_path: str | Path | None = None) -> dict[str, Any]:
    """Ask to roll back to an earlier release (a release that names the
    version it restores)."""
    from brevet.releases import prepare_rollback
    ws, replay = _open(workdir, manifest_path)
    plan = prepare_rollback(ws.workdir, ws.ledger(), store,
                            absolute(manifest_path) if manifest_path else None, manifest,
                            target=target, approver=approver, as_version=as_version,
                            channel=channel, rationale=rationale, remove_added=remove_added,
                            replay=replay)
    return create_request(
        workdir, plan["payload"], manifest_path=manifest_path,
        more={"remove_added": remove_added},
        summary=f"roll {manifest.agent} back to release {target} as {plan['version']} on the "
                f"{plan['channel']} channel as {plan['approver']}, locking "
                f"{len(plan['lock'].resolved)} capabilities")


def request_recall(workdir: str | Path, store, capability_id: str, *, reason: str,
                   issued_by: str, reason_class: str = "incorrect", severity: str = "high",
                   action: str = "rollback",
                   manifest_path: str | Path | None = None) -> dict[str, Any]:
    from brevet.lifecycle import prepare_recall
    _ws, replay = _open(workdir, manifest_path)
    cap, who, payload = prepare_recall(
        store, capability_id, reason=reason, reason_class=reason_class, severity=severity,
        issued_by=issued_by, action=action, replay=replay)
    return create_request(workdir, payload, manifest_path=manifest_path,
                          summary=f"recall {capability_id} as {who}: {cap.title}")


# ------------------------------------------------------------- showing a decision

def describe_request(workdir: str | Path, request: dict[str, Any], *,
                     manifest_path: str | Path | None = None) -> str:
    """What a pending request asks an approver to sign, in plain text. It is
    drawn from the payload the signature covers and from the workspace as it
    is now, and it raises ``ValueError`` when the two no longer agree."""
    payload = request["payload"]
    kind, wd = payload.get("kind"), absolute(workdir)
    ws, replay = _open(wd, _manifest_of(wd, request, manifest_path))
    lines = [f"{request['request_id']}, asked for at {str(payload.get('requested_at'))[:19]}Z"]
    if kind == "brevet.approver":
        lines += _describe_register_change(payload, replay.register)
    elif kind in ("brevet.promotion", "brevet.recall"):
        lines += _describe_decision(ws, payload, replay)
    elif kind == "brevet.release":
        lines += _describe_release(ws, request, replay)
    else:
        raise ValueError(f"unknown request kind {kind!r}")
    return "\n".join(lines)


def _describe_register_change(payload: dict[str, Any], register: Register) -> list[str]:
    who, change = plain(payload.get("identity") or payload.get("group")), payload.get("change")
    if change == "revoke":
        return [f"Remove {who} from the approvers."]
    if change == "threshold":
        group = payload.get("group", "")
        return [(f"Require {payload.get('threshold')} signature(s) for each decision of {who} "
                 f"(now {register.threshold(group)}, with {len(register.members(group))} "
                 f"member(s)).")]
    known = register.active().get(payload.get("identity", ""))
    new = known is None or known["public_key"] != payload.get("public_key")
    lines = [f"Register {who} as an approver." if known is None else
             f"Replace the key of {who}." if new else f"Change the groups of {who}.",
             f"  Key: {hex_to_ssh(payload.get('public_key', ''))}",
             f"  Mission groups: {', '.join(map(plain, payload.get('groups') or [])) or 'none'}"]
    if known is not None and sorted(known["groups"]) != sorted(payload.get("groups") or []):
        lines.append(f"  Mission groups now: {', '.join(known['groups']) or 'none'}")
    if payload.get("github"):
        lines.append(f"  GitHub account: {plain(payload['github'])}")
    return lines


def _describe_decision(ws: Workspace, payload: dict[str, Any], replay: Replay) -> list[str]:
    caps = ws.store().all()
    cid = payload.get("capability_id", "")
    cap = caps.get(cid)
    if cap is None:
        raise ValueError(f"unknown capability '{cid}'")
    seen = {"content_hash": cap.content_hash, "capability_kind": cap.kind.value,
            "conditions_digest": cap.conditions.digest()}
    if content_sha256(cap.content) != cap.content_hash or any(
            payload.get(k) and payload[k] != v for k, v in seen.items()):
        raise ValueError(f"{cid} changed since this request was made; ask for the decision again")
    shown = cap.model_copy(update={"supersedes": payload.get("supersedes") or []})
    text = describe_capability(shown, replaces={c: caps[c].title for c in caps})
    if payload["kind"] == "brevet.recall":
        shipped = [f"{e['body'].get('agent')} {e['body'].get('to_version')}"
                   for e in replay.releases
                   if cid in (e["body"].get("promoted_capabilities") or [])]
        return [f"Recall this capability, as {plain(payload.get('issued_by'))}:", text,
                (f"  Reason: {one_line(payload.get('reason'), 600)} "
                 f"({payload.get('reason_class')}, severity {payload.get('severity')})"),
                f"  Asked of releases that shipped it: {payload.get('action')}",
                f"  Shipped in: {', '.join(shipped) or 'no release'}"]
    what = {"promote": f"Promote this to {payload.get('to_layer')}", "hold": "Hold this",
            "reject": "Reject this", "re_elicit": "Send this back for another look"}
    outcome = payload.get("outcome")
    lines = [f"{what.get(outcome, outcome)}, as {plain(payload.get('approver'))}:", text]
    if payload.get("notes"):
        lines.append(f"  Decision notes: {one_line(payload['notes'], 600)}")
    return lines


def _describe_release(ws: Workspace, request: dict[str, Any], replay: Replay) -> list[str]:
    from brevet.releases import describe_release, release_warnings
    plan = _plan(ws, request, replay)
    if plan["payload"] != _decision(request["payload"]):
        differs = sorted(k for k in {*plan["payload"], *_decision(request["payload"])}
                         if plan["payload"].get(k) != request["payload"].get(k))
        raise ValueError(f"what this release would ship changed since it was asked for "
                         f"({', '.join(differs)}); ask for it again")
    return [*describe_release(ws.workdir, replay, ws.store().all(), plan),
            *(f"  Warning: {plain(text)}." for text in release_warnings(
                ws.require_manifest(), ws.manifest_path, ws.workdir))]


def _plan(ws: Workspace, request: dict[str, Any], replay: Replay) -> dict[str, Any]:
    """The release a request asks for, prepared again from the workspace."""
    from brevet.lifecycle import prepare_release
    from brevet.releases import prepare_rollback
    payload, store, ledger = request["payload"], ws.store(), ws.ledger()
    manifest = _manifest_for(ws, payload)
    if payload.get("restores"):
        return prepare_rollback(
            ws.workdir, ledger, store, ws.manifest_path, manifest, target=payload["restores"],
            approver=payload["approver"], as_version=payload["to_version"],
            channel=payload["channel"], rationale=payload.get("rationale", ""),
            remove_added=bool(request.get("remove_added")), replay=replay)
    harness = _harness_of(ws, manifest, request)
    summary = request.get("eval_summary") or {
        "source": (payload.get("evals") or {}).get("source") or "attested",
        "delta_held_in": payload["delta_held_in"], "delta_held_out": payload["delta_held_out"],
        "gate": "conservative"}
    plan = prepare_release(manifest, store, to_version=payload["to_version"],
                           channel=payload["channel"], approver=payload["approver"],
                           eval_summary=summary, rationale=payload.get("rationale", ""),
                           harness=harness, ledger=ledger, replay=replay)
    return {"payload": plan.payload, "lock": plan.lock, "manifest_after": plan.manifest,
            "harness": harness, "eval_summary": summary}


def _manifest_for(ws: Workspace, payload: dict[str, Any]) -> AgentManifest:
    """The manifest a release rewrites, which must belong to the agent the
    request names: the same command run in another project would otherwise
    overwrite that project's agent.yaml."""
    from brevet.releases import _release_on_chain
    if not ws.manifest_path.exists():
        raise NotNow(f"there is no manifest at {ws.manifest_path}; name it with --manifest-path")
    manifest = ws.require_manifest()
    names = {payload.get("agent"), payload.get("renamed_from")}
    if manifest.agent not in names:
        replay = Replay(ws.ledger(anchoring=False, mirror=False).read())
        try:   # a rollback may bring back the name the agent had before
            known = _release_on_chain(replay, manifest.agent, payload.get("restores") or "")
        except ValueError:
            known = {}
        if known.get("agent") != payload.get("agent"):
            raise PermissionError(f"{ws.manifest_path} belongs to {manifest.agent}, and this "
                                  f"request is about {payload.get('agent')}; name the right "
                                  f"manifest with --manifest-path")
    return manifest


def _harness_of(ws: Workspace, manifest: AgentManifest, request: dict[str, Any]
                ) -> tuple[list[HarnessComponent], list[str]] | None:
    """The harness a release was asked for with, refused when the files it
    names have changed since."""
    from brevet.harness import compare, file_components
    if not request.get("harness"):
        return None
    locked = [HarnessComponent(**c) for c in request["harness"]["components"]]
    sources = request["harness"]["sources"]
    if "files" in sources:
        mpath = ws.manifest_path
        live = file_components(manifest, mpath.parent,
                               exclude=[mpath, mpath.parent / "capabilities.lock"],
                               exclude_dirs=[ws.workdir])
        changed = compare([c for c in locked if c.kind == "file"], live)
        if changed:
            raise PermissionError("harness files changed since the release was requested: "
                                  + ", ".join(c["component_id"] for c in changed))
    return locked, sources


# ------------------------------------------------------------- applying a decision

def apply_if_ready(workdir: str | Path, request_id: str, *,
                   manifest_path: str | Path | None = None) -> dict[str, Any]:
    """Apply a request once its signatures suffice; otherwise say what it
    needs. A request that can no longer be applied as it was signed is closed.
    One that meets an obstacle with nothing to do with the decision, such as a
    manifest with a typing error, keeps its signatures and waits."""
    wd = absolute(workdir)
    with workspace_lock(wd):
        requests = PendingRequests(wd)
        req = requests.get(request_id)
        if req.get("status") != "pending":
            return {"request_id": request_id, "status": req.get("status"),
                    "result": req.get("result")}
        try:
            result = _apply(wd, req, manifest_path)
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            if _recorded(wd, req, manifest_path):   # decided; only what follows it is missing
                req["status"], req["result"] = "applied", {}
                requests.save(req)
            elif not _may_pass(exc):
                close_request(wd, request_id, str(exc.args[0] if exc.args else exc))
            raise
        if isinstance(result, list):
            return {"request_id": request_id, "status": "pending", "needs": result}
        req["status"], req["result"] = "applied", result
        requests.save(req)
        return {"request_id": request_id, "status": "applied", "result": result}


def _may_pass(exc: Exception) -> bool:
    """Whether an obstacle has nothing to do with the decision, so the request
    can go through once it is gone."""
    if isinstance(exc, PermissionError):   # ours, or the operating system's
        return isinstance(exc, NotNow) or exc.errno is not None
    return isinstance(exc, (OSError, UnreadableManifest, RuntimeError))


def is_recorded(workdir: str | Path, request: dict[str, Any],
                manifest_path: str | Path | None = None) -> bool:
    """Whether a request that still counts as pending was applied already: the
    process that recorded it on the chain stopped before it could say so.
    ``apply_if_ready`` then needs no further signature to finish it."""
    return _recorded(absolute(workdir), request, manifest_path)


def _recorded(wd: Path, req: dict[str, Any], manifest_path: str | Path | None) -> bool:
    try:
        _ws, replay = _open(wd, _manifest_of(wd, req, manifest_path))
    except (OSError, ValueError):
        return False
    return any(rid == req["request_id"] for rid in replay.applied_requests())


def _apply(wd: Path, req: dict[str, Any], manifest_path: str | Path | None
           ) -> dict[str, Any] | list[str]:
    """Apply a request and return its result, or the signatures it still needs."""
    from brevet.lifecycle import governing
    ws = open_workspace(wd, _manifest_of(wd, req, manifest_path))
    ledger, store = ws.ledger(), ws.store()
    payload, kind = req["payload"], req["payload"].get("kind")
    with governing(store, ledger) as workspace:
        replay = workspace.replay
        approval = _approval(req, replay.register)
        if req["request_id"] in replay.applied_requests():
            return _result_on_chain(replay, req["request_id"])   # recorded before a crash
        problems = replay.problems(kind, approval) if kind == "brevet.approver" else [
            *replay.register.approval_problems(approval, _decision(payload)),
            *replay.request_problems(payload)]
        if kind == "brevet.approver" and payload.get("change") == "add" and not problems:
            problems = identity_problems(payload, identity_policy(
                wd, manifest_path or (req.get("manifest_path") and ws.manifest_path)))
            if problems and all(isinstance(p, Unreachable) for p in problems):
                raise NotNow("; ".join(problems))
        if problems and all(isinstance(p, Needs) for p in problems):
            return [str(p) for p in problems]
        if problems:
            what = "register change" if kind == "brevet.approver" else "signed approval"
            raise PermissionError(f"{what} rejected: " + "; ".join(problems))
        if kind == "brevet.approver":
            workspace.record(kind, approval)
            return {"change": payload["change"],
                    "identity": payload.get("identity") or payload.get("group")}
        if kind == "brevet.promotion":
            cap = workspace.decide(
                payload["capability_id"], payload["outcome"], approver=payload["approver"],
                to_layer=payload.get("to_layer") or "advisory", notes=payload.get("notes", ""),
                approval=approval)
            return {"capability_id": cap.capability_id,
                    "validation_state": cap.validation_state.value,
                    "authority_layer": cap.authority_layer.value}
        if kind == "brevet.recall":
            notice = workspace.recall(
                payload["capability_id"], reason=payload["reason"],
                reason_class=payload["reason_class"], severity=payload["severity"],
                issued_by=payload["issued_by"], action=payload["action"], approval=approval)
            return {"recall_id": notice.recall_id,
                    "affected_releases": [r["version"] for r in notice.affected_releases]}
        if kind == "brevet.release":
            return _apply_release(ws, store, ledger, req, approval, replay)
    raise ValueError(f"unknown request kind {kind!r}")


def _apply_release(ws: Workspace, store, ledger, req: dict[str, Any],
                   approval: dict[str, Any], replay: Replay) -> dict[str, Any]:
    from brevet.releases import ship
    payload = req["payload"]
    plan = _plan(ws, req, replay)
    options = {"to_version": payload["to_version"], "channel": payload["channel"],
               "approver": payload["approver"], "approval": approval, "harness": plan["harness"]}
    if payload.get("restores"):
        _signed, lock, record = ship(
            ws.workdir, ws.manifest_path, plan["restored"], store, ledger, ws.signer(),
            changes=plan["changes"], eval_summary={"source": "rollback",
                                                   "restores": payload["restores"]},
            rationale=plan["rationale"], entries=plan["entries"], restores=payload["restores"],
            set_aside=plan["set_aside"], **options)
    else:
        _signed, lock, record = ship(
            ws.workdir, ws.manifest_path, _manifest_for(ws, payload), store, ledger, ws.signer(),
            eval_summary=plan["eval_summary"], rationale=payload.get("rationale", ""), **options)
    result = {"from": record.from_version, "to": record.to_version,
              "channel": record.channel.value, "locked": len(lock.resolved)}
    if payload.get("restores"):
        result |= {"restores": payload["restores"], "restored_files": plan["restored_files"],
                   "left_out": plan["dropped"]}
    return result


def _result_on_chain(replay: Replay, request_id: str) -> dict[str, Any]:
    """The result of a request that was recorded, and whose process stopped
    before it could say so."""
    for envelopes, fields in ((list(replay.decisions.values()), ("capability_id", "outcome")),
                              (replay.recalls, ("recall_id", "capability_id")),
                              (replay.releases, ("from_version", "to_version", "channel"))):
        for env in envelopes:
            payload = ((env["body"].get("approval") or {}).get("payload") or {})
            if payload.get("request_id") == request_id:
                return {"recorded": env["envelope_id"],
                        **{k: env["body"].get(k) for k in fields}}
    return {"recorded": request_id}
