"""Real CHAP coordinators for tests: in-process, on a store, or served by the
desk server that chap-coordinator ships."""

import contextlib
import threading

import pytest

GENESIS = "sha256:" + "0" * 64
PROFILES = ["core/1.0", "review/1.0", "audit-scitt/1.0"]


class Calls:
    """Calls to an in-process coordinator, as whoever ``who`` says."""

    def __init__(self, coordinator, workspace="wsp"):
        self.coordinator, self.workspace, self.n = coordinator, workspace, 0

    def __call__(self, method, who=None, **params):
        self.n += 1
        params = {"workspace": self.workspace, **({"from": who} if who else {}), **params}
        out = self.coordinator.dispatch({"jsonrpc": "2.0", "id": f"t{self.n}",
                                         "method": method, "params": params})
        assert "error" not in out, (method, out["error"])
        return out["result"]


def coordinator(store=None, profiles=PROFILES, **options):
    chap = pytest.importorskip("chap_coordinator")
    if store is not None:
        from chap_coordinator.storage.sqlite import SqliteStore
        store = SqliteStore(str(store))
    return chap.Coordinator(chap.CoordinatorOptions(default_profiles=profiles, store=store,
                                                    **options))


@contextlib.contextmanager
def desk(tmp_path, *, agent="agent:brevet_runtime", signatures=False, workspace="wsp_desk"):
    """CHAP's desk server on a free port. Skips before chap-coordinator 0.3.5."""
    server = pytest.importorskip("chap_coordinator.server")
    import json
    path = tmp_path / "chap.config.json"
    profiles = PROFILES + (["security-signed/1.0"] if signatures else [])
    path.write_text(json.dumps({
        "workspace": workspace, "profiles": profiles, "port": 0, "store": "./chap-desk.db",
        "require_signatures": signatures,
        "humans": [{"uri": "human:alice@example.org", "display_name": "Alice",
                    "role": "reviewer"}],
        "agent": {"uri": agent, "display_name": "Agent"}}))
    config = server.load_config(path)
    server.reconcile_signed_profile(config)
    coord = server.make_coordinator(config)
    server.bootstrap(coord, config)
    httpd = server.make_server(config, coord, announce=False)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/chap", coord
    finally:
        httpd.shutdown()
        httpd.server_close()


def link(entries):
    """The same entries with the hash chain a coordinator would have written."""
    from brevet.chap_log import entry_hash
    prev = GENESIS
    for entry in entries:
        entry["prev_hash"] = prev
        prev = entry_hash(entry)
    return entries


def write_log(path, entries):
    import json
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path
