"""MCP 2026-07-28 at the client edge (#600, era.py): a client that opens with
`server/discover` is answered through the `initialize` path, and the servers behind
terse never see the new protocol."""
import io
import json
import pathlib
import sys
from threading import Lock

import pytest

from terse.era import (
    DISCOVER_BUSY_MESSAGE,
    LEGACY_VERSION,
    LISTEN_REFUSED_MESSAGE,
    MODERN_VERSION,
    SERVER_REQUEST_REFUSED_MESSAGE,
    ClientEra,
)
from terse.multiproxy import Peer, Router, run_multi_proxy
from terse.policy import Policy, Rule
from terse.proxy import PRIMER_HEAD, SWALLOW, Interceptor, run_proxy

FAKE = pathlib.Path(__file__).parent / "fake_mcp_server.py"
TIERS = ("minify", "tabularize", "dictionary")
POL = Policy(rules=[Rule("gh.*", TIERS)])
CLIENT_INFO = {"name": "claude-code", "version": "2.1.335"}
META = {"io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {"roots": {"listChanged": True}},
        "io.modelcontextprotocol/clientInfo": CLIENT_INFO}
DISCOVER = {"jsonrpc": "2.0", "id": "server-discover-probe-1", "method": "server/discover",
            "params": {"_meta": META}}
INIT_RESULT = {"protocolVersion": LEGACY_VERSION, "capabilities": {"tools": {}},
               "serverInfo": {"name": "terse", "version": "1"}, "instructions": "use it"}


def _line(obj):
    return json.dumps(obj, separators=(",", ":"))


# --- ClientEra on its own ---

def test_discover_becomes_initialize_then_initialized_with_the_same_id():
    era = ClientEra()
    reply, forward = era.on_client(DISCOVER)
    assert reply is None and era.modern
    init, note = forward
    assert init == {"jsonrpc": "2.0", "id": "server-discover-probe-1", "method": "initialize",
                    "params": {"protocolVersion": LEGACY_VERSION, "capabilities": {},
                               "clientInfo": CLIENT_INFO}}
    assert note == {"jsonrpc": "2.0", "method": "notifications/initialized"}


@pytest.mark.parametrize("params", [None, {}, {"_meta": {}},
                                    {"_meta": {"io.modelcontextprotocol/clientInfo": "x"}},
                                    {"_meta": {"io.modelcontextprotocol/clientInfo":
                                               {"name": 1, "version": "0"}}}])
def test_discover_without_a_usable_client_info_gets_a_default(params):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "server/discover"}
    if params is not None:
        msg["params"] = params
    _, (init, _) = ClientEra().on_client(msg)
    assert init["params"]["clientInfo"] == {"name": "mcp-client", "version": "0"}


def test_a_discover_notification_is_dropped():
    era = ClientEra()
    assert era.on_client({"jsonrpc": "2.0", "method": "server/discover"}) == (None, [])
    assert not era.modern


def test_the_initialize_reply_goes_back_as_a_discover_result():
    era = ClientEra()
    era.on_client(DISCOVER)
    other = _line({"jsonrpc": "2.0", "id": 7, "result": {"x": 1}})
    assert era.reply(other) is other          # not the discover's id: untouched
    out = json.loads(era.reply(_line({"jsonrpc": "2.0", "id": "server-discover-probe-1",
                                      "result": INIT_RESULT})))
    assert out == {"jsonrpc": "2.0", "id": "server-discover-probe-1", "result": {
        "supportedVersions": [MODERN_VERSION], "capabilities": {"tools": {}},
        "instructions": "use it", "ttlMs": 0, "cacheScope": "private",
        "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "terse", "version": "1"}},
        "resultType": "complete"}}


def test_an_id_of_another_json_type_is_not_the_discover():
    era = ClientEra()
    era.on_client({**DISCOVER, "id": 1})
    for other in (1.0, "1", True):
        line = _line({"jsonrpc": "2.0", "id": other, "result": INIT_RESULT})
        assert era.reply(line) is line


def test_an_error_reply_passes_through_and_the_client_falls_back():
    era = ClientEra()
    era.on_client(DISCOVER)
    err = _line({"jsonrpc": "2.0", "id": "server-discover-probe-1",
                 "error": {"code": -32603, "message": "boom"}})
    assert era.reply(err) is err
    assert not era.modern
    # The fallback `initialize` is an ordinary old-era session from here on.
    assert era.on_client({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) == (None, None)
    assert era.on_client({"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                          "params": {"_meta": META}}) == (None, None)


def test_a_repeat_discover_is_answered_from_the_first_without_a_new_handshake():
    era = ClientEra()
    era.on_client(DISCOVER)
    era.reply(_line({"jsonrpc": "2.0", "id": "server-discover-probe-1", "result": INIT_RESULT}))
    reply, forward = era.on_client({**DISCOVER, "id": 9})
    assert forward == []
    got = json.loads(reply)
    assert got["id"] == 9 and got["result"]["supportedVersions"] == [MODERN_VERSION]


def test_a_discover_while_one_is_in_progress_is_refused():
    era = ClientEra()
    era.on_client(DISCOVER)
    reply, forward = era.on_client({**DISCOVER, "id": 2})
    assert forward == []
    assert json.loads(reply)["error"] == {"code": -32600, "message": DISCOVER_BUSY_MESSAGE}


def test_a_modern_request_loses_only_the_protocol_meta_keys():
    era = ClientEra()
    era.on_client(DISCOVER)
    msg = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
           "params": {"name": "gh.x", "_meta": {**META, "progressToken": 5}}}
    assert era.on_client(msg) == (None, [{"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                         "params": {"name": "gh.x",
                                                    "_meta": {"progressToken": 5}}}])
    bare = {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {"_meta": META}}
    assert era.on_client(bare) == (None, [{"jsonrpc": "2.0", "id": 4, "method": "tools/list",
                                          "params": {}}])
    plain = {"jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {}}
    assert era.on_client(plain) == (None, None)


def test_an_old_era_session_forwards_everything_unchanged():
    era = ClientEra()
    for msg in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": META}},
                {"jsonrpc": "2.0", "id": 3, "method": "subscriptions/listen"}):
        assert era.on_client(msg) == (None, None)


def test_listen_is_refused_in_a_modern_session():
    era = ClientEra()
    era.on_client(DISCOVER)
    reply, forward = era.on_client({"jsonrpc": "2.0", "id": "listen:0",
                                    "method": "subscriptions/listen", "params": {"_meta": META}})
    assert forward == []
    assert json.loads(reply)["error"] == {"code": -32601, "message": LISTEN_REFUSED_MESSAGE}
    assert era.on_client({"jsonrpc": "2.0", "method": "subscriptions/listen"}) == (None, [])


# --- end to end, against a server that rejects the new protocol like mcp 2.x does ---

def _client_lines():
    return [DISCOVER,
            {"jsonrpc": "2.0", "id": "listen:0", "method": "subscriptions/listen",
             "params": {"_meta": META}},
            {"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {"_meta": META}},
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
             "params": {"name": "gh.api.items", "arguments": {}, "_meta": META}}]


def _by_id(cout):
    return {m["id"]: m for m in (json.loads(ln) for ln in cout.getvalue().splitlines()
                                 if ln.strip())}


def _seen(log):
    return [json.loads(ln) for ln in log.read_text().splitlines()]


def _assert_server_saw_only_the_old_era(seen):
    assert [s["method"] for s in seen] == ["initialize", "notifications/initialized",
                                           "tools/list", "tools/call"]
    assert seen[0]["init"] == {"protocolVersion": LEGACY_VERSION, "capabilities": {},
                               "clientInfo": CLIENT_INFO}
    assert all(not s["meta"] for s in seen)


def test_single_proxy_serves_a_modern_client(tmp_path, monkeypatch):
    log = tmp_path / "seen.jsonl"
    monkeypatch.setenv("FAKE_STRICT_ERA", "1")
    monkeypatch.setenv("FAKE_METHOD_LOG", str(log))
    cin = io.StringIO("".join(_line(m) + "\n" for m in _client_lines()))
    cout = io.StringIO()
    assert run_proxy([sys.executable, str(FAKE)], POL, stdin=cin, stdout=cout,
                     lazy_primer=False, wire_log=str(tmp_path / "wire")) == 0
    got = _by_id(cout)
    found = got["server-discover-probe-1"]["result"]
    assert found["supportedVersions"] == [MODERN_VERSION]
    assert found["instructions"].startswith(PRIMER_HEAD)        # the primer's new home
    assert found["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "fake"
    assert got["listen:0"]["error"]["code"] == -32601
    assert [t["name"] for t in got[0]["result"]["tools"]][0] == "gh.api.items"
    assert "error" not in got[1] and got[1]["result"]["content"]
    _assert_server_saw_only_the_old_era(_seen(log))


def test_router_serves_a_modern_client_and_attaches_the_lazy_primer(tmp_path):
    logs = {n: tmp_path / f"{n}.jsonl" for n in ("gh", "kb")}
    cfg = tmp_path / "multi.json"
    cfg.write_text(json.dumps({"downstreams": [
        {"name": "gh", "command": [sys.executable, str(FAKE)],
         "env": {"FAKE_STRICT_ERA": "1", "FAKE_METHOD_LOG": str(logs["gh"])}},
        {"name": "kb", "command": [sys.executable, str(FAKE)],
         "env": {"FAKE_STRICT_ERA": "1", "FAKE_METHOD_LOG": str(logs["kb"]),
                 "FAKE_TOOLS": "kb.read"}}]}), encoding="utf-8")
    lines = _client_lines()
    # Piped input reaches the call before the list reply has built the route table, so
    # name the peer, as the other end-to-end router tests do.
    lines[3]["params"]["name"] = "gh__gh.api.items"
    cin = io.StringIO("".join(_line(m) + "\n" for m in lines))
    cout = io.StringIO()
    assert run_multi_proxy(str(cfg), POL, stdin=cin, stdout=cout) == 0
    got = _by_id(cout)
    found = got["server-discover-probe-1"]["result"]
    assert found["supportedVersions"] == [MODERN_VERSION]
    assert found["capabilities"]["stdio_peer"] is True          # both peers merged in
    assert got["listen:0"]["error"]["code"] == -32601
    names = {t["name"] for t in got[0]["result"]["tools"]}
    assert {"gh.api.items", "kb.read"} <= names         # no collision: bare names
    assert "result" in got[1], got[1]
    assert got[1]["result"]["content"][0]["text"].startswith(PRIMER_HEAD)
    _assert_server_saw_only_the_old_era(_seen(logs["gh"]))
    # kb got no tools/call: its share of the session is the handshake and the list.
    kb = _seen(logs["kb"])
    assert [s["method"] for s in kb] == ["initialize", "notifications/initialized",
                                         "tools/list"]
    assert all(not s["meta"] for s in kb)


class _FakePeerTransport:
    def __init__(self):
        self.out = io.StringIO()

    def inbound(self):
        return iter([])

    def outbound(self):
        return self.out


def test_router_answers_a_peer_request_itself_in_a_modern_session():
    t0, t1 = _FakePeerTransport(), _FakePeerTransport()
    peers = [Peer("a", t0, Interceptor(POL)), Peer("b", t1, Interceptor(POL))]
    out = io.StringIO()
    router = Router(peers, out, Lock(), broadcast_timeout=1000)
    try:
        router.route_client_line(_line(DISCOVER))
        ask = _line({"jsonrpc": "2.0", "id": "cg-srv-1", "method": "roots/list"})
        assert router.from_peer(0)(ask) is SWALLOW
    finally:
        router.close_senders()
    sent = [json.loads(ln) for ln in t0.out.getvalue().splitlines() if ln.strip()]
    answer = [m for m in sent if m.get("id") == "cg-srv-1"]
    assert answer == [{"jsonrpc": "2.0", "id": "cg-srv-1", "error": {
        "code": -32601, "message": SERVER_REQUEST_REFUSED_MESSAGE}}]
    assert "roots/list" not in out.getvalue()
