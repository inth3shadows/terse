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
- In a modern session, the `io.modelcontextprotocol/*` keys are stripped from each
  request's `params._meta`: a Python `mcp` 2.x server whose connection began with
  `initialize` rejects any request carrying them (-32600, verified on 2.3.0).
- `subscriptions/listen` is answered -32601 here. Claude Code carries on without it,
  and still re-lists on an unsolicited `notifications/tools/list_changed` (verified on
  2.1.335), which is how the router reports a changed tool list.
- The servers are told the client has no capabilities: a modern client never answers
  a server-to-client request (`roots/list` went unanswered in the same check), so a
  server must not be invited to send one.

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
INITIALIZED = '{"jsonrpc":"2.0","method":"notifications/initialized"}'
LISTEN_REFUSED_MESSAGE = ("Method not found: subscriptions/listen (terse sends "
                          "list_changed notifications without a subscription)")
SERVER_REQUEST_REFUSED_MESSAGE = ("the client speaks MCP 2026-07-28, which has no "
                                  "server-to-client requests (terse)")
DISCOVER_BUSY_MESSAGE = "server/discover is already in progress on this connection"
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
        self._answer: dict | None = None

    @staticmethod
    def concerns(line: str) -> bool:
        """Cheap pre-check for a raw client line, so a legacy session parses nothing
        extra. A JSON escape (`\\/`, `\\u....`) could spell a method name, so a line
        holding one is checked too."""
        return "discover" in line or "initialize" in line or "\\" in line

    def on_client(self, msg: dict) -> tuple[str | None, list[dict] | None]:
        """Decide what to do with one parsed client message. Returns `(reply, forward)`:
        `reply` is a line to write to the client now (or None); `forward` is None to
        send `msg` on unchanged, else the messages to send downstream instead, in order
        (empty: send nothing)."""
        method = msg.get("method")
        if method == DISCOVER_METHOD:
            return self._begin(msg)
        if method == "initialize":
            with self._lock:     # the client chose the old era (or reconnected into it)
                self.modern = False
                self._pending = _UNSET
                self._answer = None
            return None, None
        if not self.modern or not isinstance(method, str):
            return None, None
        if method == LISTEN_METHOD:
            mid = msg.get("id")
            reply = None if mid is None else _error(mid, -32601, LISTEN_REFUSED_MESSAGE)
            return reply, []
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
        params = msg.get("params")
        meta = params.get("_meta") if isinstance(params, dict) else None
        info = meta.get(META_PREFIX + "clientInfo") if isinstance(meta, dict) else None
        if not (isinstance(info, dict) and isinstance(info.get("name"), str)
                and isinstance(info.get("version"), str)):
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
            result = msg.get("result")
            if not isinstance(result, dict):
                self.modern = False  # the client gets the error and falls back to initialize
                return line
            self._answer = discover_result(result)
            answer = self._answer
        return _dumps({"jsonrpc": "2.0", "id": msg["id"], "result": answer})


def _strip_meta(msg: dict) -> dict | None:
    """`msg` without the `io.modelcontextprotocol/*` keys in `params._meta` (and without
    `_meta` if nothing else was in it), or None when it has none to strip."""
    params = msg.get("params")
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if not isinstance(meta, dict) or not any(
            isinstance(k, str) and k.startswith(META_PREFIX) for k in meta):
        return None
    kept = {k: v for k, v in meta.items() if not k.startswith(META_PREFIX)}
    new_params = {k: v for k, v in params.items() if k != "_meta"}
    if kept:
        new_params["_meta"] = kept
    return {**msg, "params": new_params}
