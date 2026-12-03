"""MCP 2026-07-28 at the client edge (#600).

A client that speaks MCP 2026-07-28 opens with `server/discover` and never sends
`initialize`; Claude Code does this when the server answers the probe. terse keeps
speaking the `initialize` era to every server behind it and translates at the client
edge, so the primer, the per-session resets, the router's snapshot and the session
ledger all run through the one `initialize` path they already use:

- `server/discover` becomes a 2025-11-25 `initialize` (same id) plus
  `notifications/initialized`, and the reply to that id goes back as a discover result.
  An error reply passes through and the connection stays in the old era, so the client
  falls back to `initialize` exactly as it did when terse refused the probe.
- Claude Code waits about 3 s for the discover answer, then gives up and sends
  `initialize` on the same connection (verified on 2.1.335 with a 12 s and a 40 s
  delay). A cold start (no router snapshot, a slow server) takes longer than that. The
  first client `initialize` after a discover is therefore never forwarded: the servers
  are already in (or done with) the handshake terse started, so that `initialize` gets
  the servers' reply under the client's id, as soon as it is in, and the client's
  `notifications/initialized` is dropped. This holds whether the reply lands before or
  after the client's `initialize` is read. The servers keep what terse told them: no
  client capabilities and protocol 2025-11-25, whatever the `initialize` asked for. If
  the servers' reply is an error, it answers the discover, and the client's fallback
  `initialize` is forwarded as a fresh attempt; only an `initialize` already adopted
  while the reply was pending gets the error itself. Once the
  client sends a request on the new protocol, it has taken the discover answer, and a
  later `initialize` is forwarded as its own re-handshake.
- In a modern session, the request-envelope keys (`io.modelcontextprotocol/`
  protocolVersion, clientCapabilities, clientInfo) are stripped from each request's
  `params._meta`: a Python `mcp` 2.x server whose connection began with `initialize`
  rejects a request carrying the protocolVersion key (-32600, verified on 2.3.0). Other
  `_meta` keys, including other reserved ones, pass through.
- `subscriptions/listen` is answered -32601 here. Claude Code carries on without it,
  and still re-lists on an unsolicited `notifications/tools/list_changed` (verified on
  2.1.335), which is how the router reports a changed tool list.
- The servers are told the client has no capabilities: a modern client never answers
  a server-to-client request (`roots/list` went unanswered in the same check), so a
  server must not be invited to send one. One that asks anyway is answered by terse
  (`server_request_reply`): `ping` with an empty result, anything else with -32601.

Not done here: `resultType` on every result (Claude Code accepts results without it,
and adding it would re-serialize every result line), and the new-era features (MRTR,
real subscriptions), which need a server that uses them.
"""

from __future__ import annotations

import json
from threading import Lock
from typing import Any

MODERN_VERSION = "2026-07-28"
LEGACY_VERSION = "2025-11-25"
DISCOVER_METHOD = "server/discover"
LISTEN_METHOD = "subscriptions/listen"
META_PREFIX = "io.modelcontextprotocol/"
ENVELOPE_KEYS = frozenset(META_PREFIX + k for k in
                          ("protocolVersion", "clientCapabilities", "clientInfo"))
INITIALIZED = '{"jsonrpc":"2.0","method":"notifications/initialized"}'
LISTEN_REFUSED_MESSAGE = ("Method not found: subscriptions/listen (terse sends "
                          "list_changed notifications without a subscription)")
SERVER_REQUEST_REFUSED_MESSAGE = ("the client speaks MCP 2026-07-28, which has no "
                                  "server-to-client requests (terse)")
DISCOVER_BUSY_MESSAGE = "server/discover is already in progress on this connection"
INITIALIZE_BUSY_MESSAGE = "initialize is already in progress on this connection"
_DEFAULT_CLIENT_INFO = {"name": "mcp-client", "version": "0"}
_UNSET: Any = object()


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _error(mid: Any, code: int, message: str) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": mid,
                       "error": {"code": code, "message": message}},
                      separators=(",", ":"), ensure_ascii=True)


def _same_id(a: Any, b: Any) -> bool:
    """JSON-RPC id equality without Python's `1 == 1.0 == True`."""
    return type(a) is type(b) and a == b


def discover_result(init: dict) -> dict:
    """The `server/discover` result carrying what an `initialize` result said."""
    caps = init.get("capabilities")
    out: dict[str, Any] = {"supportedVersions": [MODERN_VERSION],
                           "capabilities": caps if isinstance(caps, dict) else {}}
    instructions = init.get("instructions")
    if isinstance(instructions, str) and instructions:
        out["instructions"] = instructions
    out["ttlMs"] = 0
    out["cacheScope"] = "private"
    info = init.get("serverInfo")
    if isinstance(info, dict):
        out["_meta"] = {META_PREFIX + "serverInfo": info}
    out["resultType"] = "complete"
    return out


class ClientEra:
    """Which protocol era the client on one connection speaks, and the translation
    that follows from it. Shared by the client-reader thread (`on_client`) and the
    thread that writes to the client (`reply`), hence the lock."""

    def __init__(self) -> None:
        self._lock = Lock()
        self.modern = False
        self._pending: Any = _UNSET      # id of the discover now being answered
        self._adopted: Any = _UNSET      # id of a fallback initialize that takes its reply
        self._fallback_open = False      # the next client initialize is a fallback
        self._init_reply: dict | None = None   # the servers' reply to terse's initialize
        self._drop_initialized = False   # the client's own `initialized` is a duplicate
        self._answer: dict | None = None

    @staticmethod
    def concerns(line: str) -> bool:
        """Cheap pre-check for a raw client line in an old-era session: False means
        `on_client` would leave it alone. Only `\\/` and `\\u....` can spell part of
        a method name in JSON, so other escapes (`\\n`, `\\"`) do not count. It may
        say True for a line that needs nothing (an escaped backslash before `u`), never
        False for one that does."""
        return ("discover" in line or "initialize" in line
                or "\\/" in line or "\\u" in line)

    def on_client(self, msg: dict) -> tuple[str | None, list[dict] | None]:
        """Decide what to do with one parsed client message. Returns `(reply, forward)`:
        `reply` is a line to write to the client now (or None); `forward` is None to
        send `msg` on unchanged, else the messages to send downstream instead, in order
        (empty: send nothing)."""
        method = msg.get("method")
        if method == DISCOVER_METHOD:
            return self._begin(msg)
        if method == "initialize":
            mid = msg.get("id")
            with self._lock:     # the client chose the old era (or fell back to it)
                self.modern = False
                self._answer = None
                if self._fallback_open and mid is not None:
                    self._fallback_open = False
                    self._drop_initialized = True
                    if self._pending is not _UNSET:
                        self._adopted = mid      # answered when the reply comes in
                        return None, []
                    if self._init_reply is not None:
                        return _dumps({**self._init_reply, "id": mid}), []
                if self._adopted is not _UNSET and mid is not None:
                    return _error(mid, -32600, INITIALIZE_BUSY_MESSAGE), []
                self._pending = _UNSET
                self._adopted = _UNSET
                self._fallback_open = False
                self._init_reply = None
                self._drop_initialized = False
            return None, None
        if method == "notifications/initialized" and self._drop_initialized:
            with self._lock:
                if self._drop_initialized:
                    self._drop_initialized = False
                    return None, []
        if not self.modern or not isinstance(method, str):
            return None, None
        if method == LISTEN_METHOD:
            mid = msg.get("id")
            reply = None if mid is None else _error(mid, -32601, LISTEN_REFUSED_MESSAGE)
            return reply, []
        if self._fallback_open and self._answer is not None and msg.get("id") is not None:
            with self._lock:     # a request, not a notification (a cancel of the probe)
                # The client took the discover answer, so a later `initialize` is its own
                # re-handshake, not a fallback, and is forwarded as before.
                if self._answer is not None:
                    self._fallback_open = False
        stripped = _strip_meta(msg)
        return None, (None if stripped is None else [stripped])

    def _begin(self, msg: dict) -> tuple[str | None, list[dict] | None]:
        mid = msg.get("id")
        if mid is None:
            return None, []          # a notification: nothing to answer, nothing to send
        with self._lock:
            if self._answer is not None:
                # A repeat on the same connection is not a reconnect (over stdio that is a
                # new process), so it gets the same answer and resets nothing.
                return _dumps({"jsonrpc": "2.0", "id": mid, "result": self._answer}), []
            if self._pending is not _UNSET:
                return _error(mid, -32600, DISCOVER_BUSY_MESSAGE), []
            self._pending = mid
            self.modern = True
            self._fallback_open = True
            self._init_reply = None
        params = msg.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        raw = meta.get(META_PREFIX + "clientInfo") if isinstance(meta, dict) else None
        # Only the string fields: anything else in it could fail to serialize (a number
        # past double range), and the discover must never go downstream raw.
        info = ({k: v for k, v in raw.items() if isinstance(v, str)}
                if isinstance(raw, dict) else {})
        if "name" not in info or "version" not in info:
            info = _DEFAULT_CLIENT_INFO
        init = {"jsonrpc": "2.0", "id": mid, "method": "initialize",
                "params": {"protocolVersion": LEGACY_VERSION, "capabilities": {},
                           "clientInfo": info}}
        return None, [init, json.loads(INITIALIZED)]

    def reply(self, line: str) -> str:
        """The client-bound `line`, converted to a discover result when it answers the
        discover in progress. Every other line comes back as it went in."""
        if self._pending is _UNSET:
            return line
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            return line
        if not isinstance(msg, dict) or "method" in msg:
            return line
        with self._lock:
            if self._pending is _UNSET or not _same_id(msg.get("id"), self._pending):
                return line
            self._pending = _UNSET
            adopted, self._adopted = self._adopted, _UNSET
            result = msg.get("result")
            if isinstance(result, dict):
                self._init_reply = {k: v for k, v in msg.items() if k != "id"}
            else:
                # The client gets the error and falls back; that initialize is a fresh
                # attempt, so it is forwarded.
                self._fallback_open = False
                self.modern = False
            if adopted is not _UNSET:
                # The client now waits on its `initialize`, not on the discover: the
                # reply is already an initialize reply, so only the id changes.
                return _dumps({**msg, "id": adopted})
            if not isinstance(result, dict):
                return line
            self._answer = discover_result(result)
            answer = self._answer
        return _dumps({"jsonrpc": "2.0", "id": msg["id"], "result": answer})


def server_request_reply(msg: dict) -> str:
    """terse's own answer to a server's request in a modern session, which the client
    would never answer: `ping` gets the empty result MCP requires, anything else -32601."""
    mid = msg.get("id")
    if msg.get("method") == "ping":
        return _dumps({"jsonrpc": "2.0", "id": mid, "result": {}})
    return _error(mid, -32601, SERVER_REQUEST_REFUSED_MESSAGE)


def _strip_meta(msg: dict) -> dict | None:
    """`msg` without the request-envelope keys in `params._meta` (and without `_meta`
    if nothing else was in it), or None when it has none to strip."""
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if not isinstance(meta, dict) or not any(k in ENVELOPE_KEYS for k in meta):
        return None
    kept = {k: v for k, v in meta.items() if k not in ENVELOPE_KEYS}
    new_params = {k: v for k, v in params.items() if k != "_meta"}
    if kept:
        new_params["_meta"] = kept
    return {**msg, "params": new_params}
