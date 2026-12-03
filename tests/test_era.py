"""MCP 2026-07-28 at the client edge (#600, era.py): a client that opens with
`server/discover` is answered through the `initialize` path, and the servers behind
terse never see the new protocol."""
import io
import json
import pathlib
import sys
import time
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


# --- #603 review round 1 (ledger .review/pr-603.md) ---

def test_f1_router_refusing_a_second_discover_does_not_end_the_first():
    t0, t1 = _FakePeerTransport(), _FakePeerTransport()
    peers = [Peer("a", t0, Interceptor(POL)), Peer("b", t1, Interceptor(POL))]
    out = io.StringIO()
    router = Router(peers, out, Lock(), broadcast_timeout=1000)
    try:
        router.route_client_line(_line(DISCOVER))
        router.route_client_line(_line(DISCOVER))          # same id, still pending
        for i in (0, 1):
            router.from_peer(i)(_line({"jsonrpc": "2.0", "id": f"terse-b0-{i}",
                                       "result": INIT_RESULT}))
        router.route_client_line(_line({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                        "params": {"name": "a__x", "_meta": META}}))
    finally:
        router.close_senders()
    got = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    assert [("error" in m, "supportedVersions" in m.get("result", {})) for m in got] == [
        (True, False), (False, True)]
    calls = [json.loads(ln) for ln in t0.out.getvalue().splitlines()
             if '"tools/call"' in ln]
    assert calls and "_meta" not in calls[0]["params"]


class _HeldInput:
    """Client stdin that stays open until `done(cout)` (or 10 s): a real client keeps
    the connection open, and terse half-closes the server's stdin at client EOF."""

    def __init__(self, lines, cout, done):
        self.lines, self.cout, self.done = lines, cout, done

    def __iter__(self):
        yield from self.lines
        deadline = time.monotonic() + 10
        while not self.done(self.cout.getvalue()) and time.monotonic() < deadline:
            time.sleep(0.02)


def _run_single(tmp_path, monkeypatch, lines, hold_until=None, **env):
    log = tmp_path / "seen.jsonl"
    monkeypatch.setenv("FAKE_STRICT_ERA", "1")
    monkeypatch.setenv("FAKE_METHOD_LOG", str(log))
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    raw = [(ln if isinstance(ln, str) else _line(ln)) + "\n" for ln in lines]
    cout = io.StringIO()
    cin = (io.StringIO("".join(raw)) if hold_until is None
           else _HeldInput(raw, cout, hold_until))
    wire = tmp_path / "wire"
    assert run_proxy([sys.executable, str(FAKE)], POL, stdin=cin, stdout=cout,
                     wire_log=str(wire)) == 0
    sent = [json.loads(ln) for f in wire.rglob("*.jsonl") for ln in f.read_text().splitlines()]
    return _by_id(cout), _seen(log), sent


@pytest.mark.parametrize("method,expected", [
    ("roots/list", {"error": {"code": -32601, "message": SERVER_REQUEST_REFUSED_MESSAGE}}),
    ("ping", {"result": {}})])
def test_f2_f5_single_proxy_answers_a_server_request_itself(tmp_path, monkeypatch,
                                                            method, expected):
    got, _, sent = _run_single(tmp_path, monkeypatch, [
        DISCOVER, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "fake.ask", "arguments": {"method": method},
                              "_meta": META}}],
        hold_until=lambda out: '"id": 1' in out or '"id":1' in out)
    assert all(m.get("method") is None for m in got.values())   # nothing asked the client
    answers = [json.loads(r["line"]) for r in sent
               if r.get("hop") == "server_out" and r.get("jsonrpc_id") == "srv-1"]
    assert answers == [{"jsonrpc": "2.0", "id": "srv-1", **expected}]
    assert "result" in got[1]          # the call itself still completes


def test_f5_router_answers_a_peer_ping_with_an_empty_result():
    t0, t1 = _FakePeerTransport(), _FakePeerTransport()
    peers = [Peer("a", t0, Interceptor(POL)), Peer("b", t1, Interceptor(POL))]
    router = Router(peers, io.StringIO(), Lock(), broadcast_timeout=1000)
    try:
        router.route_client_line(_line(DISCOVER))
        assert router.from_peer(0)(_line({"jsonrpc": "2.0", "id": 8,
                                          "method": "ping"})) is SWALLOW
    finally:
        router.close_senders()
    sent = [json.loads(ln) for ln in t0.out.getvalue().splitlines() if ln.strip()]
    assert {"jsonrpc": "2.0", "id": 8, "result": {}} in sent


def test_f3_a_lone_surrogate_in_client_info_still_never_reaches_the_server(tmp_path,
                                                                          monkeypatch):
    raw = ('{"jsonrpc":"2.0","id":"d","method":"server/discover","params":{"_meta":'
           '{"io.modelcontextprotocol/clientInfo":{"name":"\\ud800x","version":"1"}}}}')
    got, seen, _ = _run_single(tmp_path, monkeypatch, [raw])
    assert [s["method"] for s in seen] == ["initialize", "notifications/initialized"]
    assert got["d"]["result"]["supportedVersions"] == [MODERN_VERSION]


def test_f4_single_proxy_adopts_the_handshake_when_the_client_falls_back(tmp_path,
                                                                        monkeypatch):
    # Claude Code gives up on discover after ~3 s and sends initialize on the same
    # connection; the server is still answering the initialize terse already sent.
    got, seen, _ = _run_single(tmp_path, monkeypatch, [
        DISCOVER,
        {"jsonrpc": "2.0", "id": 0, "method": "initialize",
         "params": {"protocolVersion": LEGACY_VERSION, "capabilities": {},
                    "clientInfo": CLIENT_INFO}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}],
        FAKE_INIT_DELAY="0.5")
    assert [s["method"] for s in seen] == ["initialize", "notifications/initialized",
                                           "tools/list"]
    assert "server-discover-probe-1" not in got          # the client gave up on it
    assert got[0]["result"]["protocolVersion"]           # an initialize result, id 0
    assert got[1]["result"]["tools"]


def test_f4_router_adopts_the_handshake_when_the_client_falls_back(tmp_path):
    log = tmp_path / "gh.jsonl"
    cfg = tmp_path / "multi.json"
    cfg.write_text(json.dumps({"downstreams": [
        {"name": "gh", "command": [sys.executable, str(FAKE)],
         "env": {"FAKE_STRICT_ERA": "1", "FAKE_METHOD_LOG": str(log),
                 "FAKE_INIT_DELAY": "0.5"}}]}), encoding="utf-8")
    cin = io.StringIO("".join(_line(m) + "\n" for m in [
        DISCOVER,
        {"jsonrpc": "2.0", "id": 0, "method": "initialize",
         "params": {"protocolVersion": LEGACY_VERSION, "capabilities": {}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"}]))
    cout = io.StringIO()
    assert run_multi_proxy(str(cfg), POL, stdin=cin, stdout=cout) == 0
    got = _by_id(cout)
    assert [s["method"] for s in _seen(log)] == ["initialize", "notifications/initialized"]
    assert "server-discover-probe-1" not in got
    assert got[0]["result"]["protocolVersion"]


def test_f6_only_the_envelope_keys_are_stripped():
    era = ClientEra()
    era.on_client(DISCOVER)
    keep = {"io.modelcontextprotocol/related-task": {"taskId": "t1"}, "progressToken": 2}
    _, forward = era.on_client({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                "params": {"name": "x", "_meta": {**META, **keep}}})
    assert forward[0]["params"]["_meta"] == keep


@pytest.mark.parametrize("line,expected", [
    ('{"id":1,"method":"tools/call","params":{"arguments":{"t":"a\\nb \\"q\\""}}}', False),
    ('{"id":1,"method":"server\\/discover"}', True),
    ('{"id":1,"method":"\\u0069nitialize"}', True)])
def test_f7_the_precheck_ignores_escapes_that_cannot_spell_a_method(line, expected):
    assert ClientEra.concerns(line) is expected


def test_f8_a_request_the_parse_would_not_hold_is_forwarded_as_it_came(tmp_path,
                                                                     monkeypatch):
    raw = ('{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"fake.echo",'
           '"arguments":{"a":1e400},"_meta":' + json.dumps(META) + '}}')
    _, _, sent = _run_single(tmp_path, monkeypatch, [DISCOVER, raw])
    out = [r["line"] for r in sent if r.get("hop") == "server_out" and r.get("jsonrpc_id") == 4]
    assert out == [raw]


@pytest.mark.parametrize("router", [False, True])
def test_f9_an_escaped_discover_is_translated(tmp_path, monkeypatch, router):
    raw = ('{"jsonrpc":"2.0","id":"e","method":"server\\/discover","params":{"_meta":'
           + json.dumps(META) + '}}')
    if not router:
        got, seen, _ = _run_single(tmp_path, monkeypatch, [raw])
    else:
        log = tmp_path / "gh.jsonl"
        cfg = tmp_path / "multi.json"
        cfg.write_text(json.dumps({"downstreams": [
            {"name": "gh", "command": [sys.executable, str(FAKE)],
             "env": {"FAKE_STRICT_ERA": "1", "FAKE_METHOD_LOG": str(log)}}]}),
            encoding="utf-8")
        cout = io.StringIO()
        assert run_multi_proxy(str(cfg), POL, stdin=io.StringIO(raw + "\n"),
                               stdout=cout) == 0
        got, seen = _by_id(cout), _seen(log)
    assert got["e"]["result"]["supportedVersions"] == [MODERN_VERSION]
    assert "server/discover" not in [s["method"] for s in seen]


def test_f9_an_old_era_line_that_only_names_discover_is_forwarded_byte_for_byte(
        tmp_path, monkeypatch):
    lines = ['{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
             '{"jsonrpc":"2.0","method":"notifications/initialized"}',
             '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"fake.echo",'
             '"arguments":{"q":"server/discover \\u00e9 initialize"}}}']
    _, _, sent = _run_single(tmp_path, monkeypatch, lines)
    out = [r["line"] for r in sent if r.get("hop") == "server_out"]
    assert out == lines


# --- #603 review round 2 (ledger .review/feat-discover-modern.md) ---

def _answered_era():
    era = ClientEra()
    era.on_client(DISCOVER)
    era.reply(_line({"jsonrpc": "2.0", "id": "server-discover-probe-1", "result": INIT_RESULT}))
    return era


def test_r2_3_a_fallback_after_the_reply_landed_is_served_from_it():
    era = _answered_era()
    reply, forward = era.on_client({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                    "params": {"protocolVersion": LEGACY_VERSION}})
    assert forward == [] and not era.modern
    assert json.loads(reply) == {"jsonrpc": "2.0", "id": 0, "result": INIT_RESULT}
    assert era.on_client({"jsonrpc": "2.0", "method": "notifications/initialized"}) == (
        None, [])
    # Only the first one is a fallback; a later initialize is the client's own again.
    assert era.on_client({"jsonrpc": "2.0", "id": 5, "method": "initialize"}) == (None, None)


def test_r2_3_a_fallback_after_a_failed_handshake_is_forwarded():
    era = ClientEra()
    era.on_client(DISCOVER)
    era.reply(_line({"jsonrpc": "2.0", "id": "server-discover-probe-1",
                     "error": {"code": -32603, "message": "boom"}}))
    assert era.on_client({"jsonrpc": "2.0", "id": 0, "method": "initialize"}) == (None, None)


def test_r2_3_router_serves_a_late_fallback_without_a_second_initialize():
    t0, t1 = _FakePeerTransport(), _FakePeerTransport()
    peers = [Peer("a", t0, Interceptor(POL)), Peer("b", t1, Interceptor(POL))]
    out = io.StringIO()
    router = Router(peers, out, Lock(), broadcast_timeout=1000)
    try:
        router.route_client_line(_line(DISCOVER))
        for i in (0, 1):
            router.from_peer(i)(_line({"jsonrpc": "2.0", "id": f"terse-b0-{i}",
                                       "result": INIT_RESULT}))
        router.route_client_line(_line({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                                        "params": {"protocolVersion": LEGACY_VERSION}}))
        router.route_client_line(_line({"jsonrpc": "2.0",
                                        "method": "notifications/initialized"}))
    finally:
        router.close_senders()
    got = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    assert [m["id"] for m in got] == ["server-discover-probe-1", 0]
    assert got[1]["result"]["protocolVersion"] == LEGACY_VERSION
    for t in (t0, t1):
        assert _sent(t).count("initialize") == 1
        assert _sent(t).count("notifications/initialized") == 1


def _sent(t):
    return [json.loads(ln).get("method") for ln in t.out.getvalue().splitlines() if ln.strip()]


def test_r2_5_a_second_fallback_while_one_is_adopted_is_refused():
    era = ClientEra()
    era.on_client(DISCOVER)
    assert era.on_client({"jsonrpc": "2.0", "id": 0, "method": "initialize"}) == (None, [])
    reply, forward = era.on_client({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert forward == [] and json.loads(reply)["error"]["code"] == -32600
    out = json.loads(era.reply(_line({"jsonrpc": "2.0", "id": "server-discover-probe-1",
                                      "result": INIT_RESULT})))
    assert out["id"] == 0                      # the adopted one still gets its answer


def test_r2_1_a_long_float_still_reaches_the_server_without_the_envelope(tmp_path,
                                                                       monkeypatch):
    raw = ('{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"fake.echo",'
           '"arguments":{"x":3.14159265358979323846},"_meta":' + json.dumps(META) + '}}')
    got, seen, _ = _run_single(tmp_path, monkeypatch, [DISCOVER, raw])
    assert "result" in got[4], got[4]
    assert all(not s["meta"] for s in seen)


def test_r2_4_router_dispatches_an_inf_message_as_it_came():
    t0, t1 = _FakePeerTransport(), _FakePeerTransport()
    peers = [Peer("a", t0, Interceptor(POL)), Peer("b", t1, Interceptor(POL))]
    router = Router(peers, io.StringIO(), Lock(), broadcast_timeout=1000)
    raw = ('{"jsonrpc":"2.0","id":7,"method":"completion/complete","params":{"argument":'
           '{"value":1e400},"_meta":' + json.dumps(META) + '}}')
    try:
        router.route_client_line(_line(DISCOVER))
        router.route_client_line(raw)
    finally:
        router.close_senders()
    lines = t0.out.getvalue().splitlines()
    assert raw in lines and not any("Infinity" in ln for ln in lines)


# --- #603 review round 3 ---

def test_r3_2_client_info_keeps_only_its_string_fields():
    meta = {**META, "io.modelcontextprotocol/clientInfo":
            {"name": "c", "version": "1", "websiteUrl": "u", "n": 1e400, "icons": [1]}}
    _, (init, _) = ClientEra().on_client({**DISCOVER, "params": {"_meta": meta}})
    assert init["params"]["clientInfo"] == {"name": "c", "version": "1", "websiteUrl": "u"}
    json.dumps(init, allow_nan=False)            # always serializable


def test_r3_3_after_a_modern_request_a_later_initialize_is_forwarded():
    era = _answered_era()
    era.on_client({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                   "params": {"_meta": META}})
    assert era.on_client({"jsonrpc": "2.0", "id": 9, "method": "initialize"}) == (None, None)


def test_r3_7_a_server_request_does_not_hold_up_results_behind_a_slow_http_post():
    # #603 review R2-2: the answer to a server's request used to be written on the thread
    # that reads the server, behind `down_lock`, which the client pump holds for a whole
    # HTTP round trip; a fast result then waited for an unrelated slow call.
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method, mid = msg.get("method"), msg.get("id")
            if mid is None or method is None:
                self.send_response(202)
                self.end_headers()
                return
            ctype = "application/json"
            if method == "initialize":
                body = _line({"jsonrpc": "2.0", "id": mid, "result": INIT_RESULT})
            elif msg["params"]["name"] == "fast":
                ctype = "text/event-stream"
                body = "".join("data: " + _line(m) + "\n\n" for m in (
                    {"jsonrpc": "2.0", "id": "srv-1", "method": "ping"},
                    {"jsonrpc": "2.0", "id": mid, "result": {"content": [
                        {"type": "text", "text": "fast"}]}}))
            else:
                time.sleep(2)
                body = _line({"jsonrpc": "2.0", "id": mid, "result": {"content": [
                    {"type": "text", "text": "slow"}]}})
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    arrived = {}
    start = time.monotonic()

    class Out(io.StringIO):
        def write(self, s):
            for ln in s.splitlines():
                if ln.strip():
                    arrived.setdefault(json.loads(ln).get("id"), time.monotonic() - start)
            return super().write(s)

    cout = Out()

    class In:
        def __iter__(self):
            yield _line(DISCOVER) + "\n"
            while ("server-discover-probe-1" not in arrived
                   and time.monotonic() - start < 10):
                time.sleep(0.01)
            # fast first: its stream carries a server `ping` whose answer, on the old
            # code, waited for `down_lock` while the client pump was inside slow's POST.
            for i, name in ((1, "fast"), (2, "slow")):
                yield _line({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                             "params": {"name": name, "arguments": {}, "_meta": META}}) + "\n"
            while 2 not in arrived and time.monotonic() - start < 10:
                time.sleep(0.01)

    try:
        assert run_proxy([f"http://127.0.0.1:{srv.server_port}/mcp"], POL, stdin=In(),
                         stdout=cout, stats_log=None) == 0
    finally:
        srv.shutdown()
    assert arrived[1] < arrived[2] - 1.0, arrived       # fast did not wait for slow


def test_r4_1_a_notification_between_answer_and_fallback_keeps_the_window_open():
    era = _answered_era()
    era.on_client({"jsonrpc": "2.0", "method": "notifications/cancelled",
                   "params": {"requestId": "server-discover-probe-1", "_meta": META}})
    reply, forward = era.on_client({"jsonrpc": "2.0", "id": 0, "method": "initialize"})
    assert forward == [] and json.loads(reply)["id"] == 0      # served, not forwarded
