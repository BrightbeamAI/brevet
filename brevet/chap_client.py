"""Calls to a CHAP coordinator.

The mirror (``brevet.chap_bridge``), the anchors (``brevet.anchor``) and the
import of reviews (``brevet.chap_evidence``) all make their calls here, as the
participant ``agent:brevet_runtime``, to a coordinator served over HTTP or to
one running in this process.

Where a workspace requires signatures, Brevet signs its calls with a key of
its own, kept in the workspace folder and registered when it joins. That needs
``chap-coordinator`` 0.3.5 or later (``pip install "brevet[chap]"``).

CHAP takes whole numbers only, because decimals do not hash the same in every
language. ``chap_value`` turns each decimal into a string and lists where it
did, so ``original_value`` can give the exact value back.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from brevet.models import new_id

PARTICIPANT = "agent:brevet_runtime"

#: The CHAP refusals that say a call was unsigned or its key is not known.
_UNSIGNED = {-32070, -32071}

#: The CHAP refusals that joining the workspace answers.
MEMBERS_ONLY = {-32011, *_UNSIGNED}
_BOOTSTRAP = {"workspace.create", "participant.join"}

_down: dict[str, float] = {}   # coordinators that did not answer, left alone for a while
DOWN_FOR = 60.0


class Unreachable(Exception):
    """No answer from the coordinator, or an answer that is not CHAP's."""


class Refused(Exception):
    """The coordinator refused the call. ``code`` is its JSON-RPC error code."""

    def __init__(self, method: str, error: dict[str, Any]):
        self.method = method
        self.code = error.get("code")
        self.message = str(error.get("message") or "refused")
        data = error.get("data")
        self.data = data if isinstance(data, dict) else {}
        super().__init__(f"{method}: {self.message}")

    @property
    def of_the_message(self) -> bool:
        """The call itself can never be accepted as it stands, whoever sends it
        and whenever, for example because it is too large."""
        return self.code in (-32600, -32602) and self.method not in _BOOTSTRAP \
            and "unknown workspace" not in self.message.lower()


def chap_value(value: Any) -> tuple[Any, list[str]]:
    """``value`` as CHAP can hold it: each decimal as a string, with the JSON
    Pointers of the places that were changed."""
    changed: list[str] = []

    def walk(v: Any, at: str) -> Any:
        if isinstance(v, float):
            if v.is_integer() and abs(v) < 2**53:
                return int(v)
            changed.append(at)
            return repr(v)
        if isinstance(v, int) and not isinstance(v, bool) and abs(v) >= 2**53:
            changed.append(at)
            return repr(v)
        if isinstance(v, dict):
            return {str(k): walk(x, f"{at}/{_escape(str(k))}") for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x, f"{at}/{i}") for i, x in enumerate(v)]
        return v
    return walk(value, ""), changed


def original_value(value: Any, changed: list[str]) -> Any:
    """Undo ``chap_value``."""
    out = json.loads(json.dumps(value))
    for pointer in changed:
        keys = [k.replace("~1", "/").replace("~0", "~") for k in pointer.split("/")[1:]]
        parent = out
        for k in keys[:-1]:
            parent = parent[int(k)] if isinstance(parent, list) else parent[k]
        if not keys:
            return json.loads(out)
        last: Any = int(keys[-1]) if isinstance(parent, list) else keys[-1]
        parent[last] = json.loads(parent[last])
    return out


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


class CHAPClient:
    """One workspace of one coordinator, called as ``agent:brevet_runtime``.

    ``target`` is the coordinator's URL or a ``chap_coordinator.Coordinator``.
    ``keys`` is the folder for the signing key, needed only where the workspace
    requires signatures."""

    def __init__(self, target: Any, workspace: str, *, keys: Path | None = None,
                 timeout: float = 5.0):
        self.url = target.rstrip("/") if isinstance(target, str) else None
        self.coordinator = None if isinstance(target, str) else target
        self.workspace = workspace
        self.keys = keys
        self.timeout = timeout
        self.joined = False
        self._signer: Any = None

    # ------------------------------------------------------------ calls

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        """The result of a call. Raises ``Refused`` or ``Unreachable``."""
        params = {"workspace": self.workspace, "from": PARTICIPANT, **params}
        envelope = {"jsonrpc": "2.0", "id": new_id("rpc"), "method": method, "params": params}
        if self._signer is not None and method not in _BOOTSTRAP:
            params["ts"] = datetime.now(timezone.utc).isoformat(
                timespec="milliseconds").replace("+00:00", "Z")
            envelope = self._signer.sign(envelope)
        answer = self.coordinator.dispatch(envelope) if self.coordinator is not None \
            else self._post(envelope)
        error = answer.get("error")
        if error:
            refused = Refused(method, error if isinstance(error, dict) else {"message": error})
            if refused.code in _UNSIGNED and self._signer is None and method not in _BOOTSTRAP:
                self._sign_from_now_on()
                return self.call(method, **{k: v for k, v in params.items()
                                            if k not in ("workspace", "from", "ts")})
            raise refused
        return answer.get("result") or {}

    def _post(self, envelope: dict[str, Any]) -> dict[str, Any]:
        assert self.url is not None
        if _down.get(self.url, 0.0) > time.monotonic():
            raise Unreachable(f"{self.url} did not answer a moment ago")
        request = urllib.request.Request(
            self.url, data=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raw = e.read()   # CHAP answers a refusal with a body in some transports
            if not _is_answer(raw):
                raise Unreachable(f"{self.url} answered HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            _down[self.url] = time.monotonic() + DOWN_FOR
            raise Unreachable(f"{self.url} did not answer: {getattr(e, 'reason', e)}") from None
        if not _is_answer(raw):
            raise Unreachable(f"{self.url} answered, but not as a CHAP endpoint. The endpoint "
                              f"of a CHAP desk server ends in /chap")
        return json.loads(raw)

    # ------------------------------------------------------------ joining

    def join(self) -> None:
        """Make sure the workspace exists and Brevet is a member of it."""
        if self.joined:
            return
        try:
            self.call("workspace.create")
        except Refused as e:
            if "already" not in e.message.lower():
                raise
        params: dict[str, Any] = {"type": "agent", "role": "drafter",
                                  "display_name": "Brevet"}
        try:
            if self._signer is not None:
                params["jwks"] = {"keys": [self._signer.public_jwk]}
            self.call("participant.join", **params)
        except Refused as e:
            if "already" in e.message.lower():
                pass
            elif "sign" in e.message.lower() and self._signer is None:
                self._sign_from_now_on()
                params["jwks"] = {"keys": [self._signer.public_jwk]}
                self.call("participant.join", **params)
            else:
                raise
        self.joined = True

    def _sign_from_now_on(self) -> None:
        try:
            from chap_coordinator.client import Signer
        except ImportError:
            raise Unreachable('this CHAP workspace takes signed calls only, and signing needs '
                              'chap-coordinator 0.3.5 or later: pip install -U "brevet[chap]"'
                              ) from None
        if self.keys is None:
            raise Unreachable("this CHAP workspace takes signed calls only, and there is no "
                              "folder to keep a signing key in")
        self._signer = Signer.load_or_create(PARTICIPANT, self.keys)


def _is_answer(raw: bytes) -> bool:
    try:
        body = json.loads(raw)
    except ValueError:
        return False
    return isinstance(body, dict) and ("result" in body or "error" in body)
