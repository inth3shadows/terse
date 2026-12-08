"""Multi-downstream fan-out proxy (#5 Half B): ONE `terse proxy --config` process
fronting N downstream MCP peers (any mix of stdio and HTTP, via `transport.py`),
merging their `tools/list` into one namespace, routing `tools/call` back to the owning
peer, and sharing the drop-to-retrieve store across all of them.

This is explicitly an ergonomics feature (single policy/primer/process) — MCP clients
already multiplex servers natively — so the v1 scope below is deliberately
proportionate. Documented limitations are fine; silent gaps are not:
  - A server-initiated request FROM a downstream that expects a client reply
    (sampling/createMessage, roots) is forwarded to the client with its id rewritten
    to a router-namespaced one (`_rewrite_server_request`); the client's reply is
    routed back to the originating peer with the original id restored
    (`route_client_line`'s method-is-None branch) — an id whose peer isn't known
    (unrecognized, already answered, or evicted past `_SERVER_REQ_MAX`) is dropped
    rather than guessed at.
  - `initialize`, `tools/list`, `prompts/list`, `resources/list`,
    `resources/templates/list`, and `ping` are BROADCAST to every peer and their
    replies AGGREGATED into one (concat the lists — a `tools`/`prompts` name gains a
    `{peer}__` prefix ONLY when two or more peers export it (#168), `resources` keep
    their own `uri`; union the capabilities; a single format primer). `tools/call` and
    `prompts/get` are ROUTED to the one owning peer, resolved through the table the
    merge built. The `{peer}__` split survives ONLY in the pre-listing window: once any
    listing has installed, an unadvertised name is a clean -32601, never a speculative
    dispatch (splitting one would execute a stale call on the WRONG peer — see
    `_resolve`). `resources/read`, `resources/subscribe`, and
    `resources/unsubscribe` are fanned out SCATTER-GATHER — a resource `uri` isn't
    peer-namespaced, so every peer is asked and the first success `result` is the one
    kept — a peer that doesn't own the `uri` errors and is discarded; on a `uri` owned
    by two peers, the first-arriving success is kept — a documented tie-break, not a
    silent one. A scatter-gathered
    reply is forwarded verbatim from the winning peer — it does NOT pass through that
    peer's Interceptor, so resource-read payloads are not terse-compressed (reads
    aren't the compression target, and diffing a payload picked non-deterministically
    across peers would be incorrect anyway).
  - Any OTHER client method that still carries an id (e.g. `completion/complete`,
    `logging/setLevel`) is forwarded to peer 0 ONLY, logged to stderr unconditionally
    (not gated behind --debug — silently dropping N-1 peers' data from the reply is
    exactly the kind of gap this file promises not to hide); a caller who needs one of
    those merged can front that server alone. Building bespoke merge logic for every
    remaining MCP method is disproportionate for a feature the issue calls
    "ergonomics, modest value".
  - A broadcast (`initialize`/`tools/list`) blocks on every peer up to
    `BROADCAST_TIMEOUT` seconds; a peer that never answers can't wedge it — the reply
    goes out with whatever DID arrive, and the missing peer(s) are logged to stderr.
    EXCEPT once a snapshot exists for this exact peers config (#270, `RouterSnapshot`):
    `initialize` and the list methods are then answered from it at once, the peers start
    in the background, and a live list that differs from the snapshot is announced with
    one `notifications/*/list_changed`. Without a usable snapshot (first run, edited
    config, corrupt file) the blocking path above runs unchanged and writes one.

Reused, unchanged: `Interceptor` (per peer, sharing one drop store via its optional
`store`/`store_lock` kwargs — see proxy.py), `pump()` (one reader thread PER PEER for
the server->client direction — that direction genuinely is 1:1, so pump is the right
tool there), `SWALLOW`, `TERSE_PRIMER`, `RETRIEVE_TOOL_DEF`, `transport.build_transport`.
New here: the client->server fan-out loop (NOT pump — fan-out from one source to N
destinations is a genuinely different shape), collision-only tool naming/routing, and
broadcast id-remapping/merge.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from threading import Lock, Thread
from typing import Any, TextIO

from . import lossy as lossy_mod
from . import policy as policy_mod
from ._secure_io import mkdir_restricted, write_restricted
from .era import ClientEra, server_request_reply
from .proxy import (
    NONOBJECT_PARAMS_MESSAGE,
    PRIMER_ALWAYS,
    PRIMER_HEAD,
    RETRIEVE_TOOL_DEF,
    SWALLOW,
    Interceptor,
    PrimerLatch,
    _build_capture_and_audit,
    _encodable,
    _ignore_sigterm,
    _install_sigterm_to_exit,
    _new_session_id,
    _restore_sigterm,
    _transport_pid,
    _wire_teardown,
    error_line,
    escape_surrogates,
    has_nonobject_params,
    pump,
    union_primer,
)
from .stats import (
    build_primer_writer,
    build_retrieve_writer,
    build_router_session_writer,
    build_stats_writer,
    default_stats_log,
    router_ledger_label,
)
from .transport import StdioTransport, Transport, build_transport
from .wirelog import (
    WireTap,
    may_exclude,
    open_wire_tap,
    retrieve_handle,
    server_excluded,
)

# Tool-name prefix separator — defined in policy.py (not here) so Policy.select can
# recognize and strip it when matching a captured, peer-qualified corpus tool name
# against a rule authored for the downstream tool's own bare name.
PREFIX_SEP = policy_mod.PREFIX_SEP

# How long a broadcast (initialize/tools/list) waits for every peer before merging
# whatever arrived and moving on. Module-level so a test can shrink it (a dead-peer
# test that waited the real default would need 30+ seconds of real time for no reason).
BROADCAST_TIMEOUT = 30.0

# A routed tools/call or prompts/get has NO timer by default, matching the single-server
# proxy: a tool may legitimately run for minutes, and a timeout here answered -32001 while
# the server kept working and then swallowed its real result. A dead peer is covered
# without one: when its reader hits EOF, every call still pending on it is answered
# (`Router.peer_exited`). `--routed-timeout SECONDS` restores a cap for whoever wants one.
ROUTED_TIMEOUT: float | None = None

# Stdio recovery is demand-driven, with a fixed handshake deadline even when tool
# calls have no timeout. Hitting the rolling-window cap latches until client restart.
RESTART_TIMEOUT = 10.0
RESTART_BACKOFF = 0.5
RESTART_LIMIT = 3
RESTART_WINDOW = 300.0

# `Router._routed_timers.pop` default: tells "not pending" apart from "pending, no timer".
_NOT_PENDING: Any = object()

# Client methods whose N peer replies are AGGREGATED into one merged reply (concat the
# lists / union the capabilities / one primer). Each has a branch in `_merge_broadcast`.
_AGGREGATE_METHODS = ("initialize", "tools/list", "prompts/list",
                      "resources/list", "resources/templates/list", "ping")
# Client methods fanned out to every peer but resolved SCATTER-GATHER: the first peer
# to return a success `result` wins, the rest are swallowed. Used for by-`uri` reads,
# whose owning peer can't be known from the request alone the way a prefixed
# tools/call's / prompts/get's can (a resource `uri` isn't peer-namespaced).
_SCATTER_METHODS = ("resources/read", "resources/subscribe", "resources/unsubscribe")
# Everything that fans out through `_broadcast` — aggregate and scatter share the same
# id-remap/collect/timeout machinery and differ only in `_merge_broadcast`. Anything
# else that still carries an id (not tools/call, not prompts/get, not one of these)
# falls through to the documented "forward to peer 0 only" path.
_BROADCAST_METHODS = _AGGREGATE_METHODS + _SCATTER_METHODS

# The aggregate list methods a persisted snapshot can answer before the peers are up
# (#270), each mapped to the notification that tells the client its answer changed. The
# two resources lists share one notification: MCP has no separate one for templates.
_SNAPSHOT_LISTS = {
    "tools/list": "notifications/tools/list_changed",
    "prompts/list": "notifications/prompts/list_changed",
    "resources/list": "notifications/resources/list_changed",
    "resources/templates/list": "notifications/resources/list_changed",
}
# Everything a snapshot holds. `initialize` and `tools/list` are required (a snapshot
# without them answers nothing a client waits on); the other lists are kept when a client
# asked for them in the session that wrote it.
_SNAPSHOT_KINDS = ("initialize", *_SNAPSHOT_LISTS)
_SNAPSHOT_VERSION = 2   # 2: + the client protocolVersion the replies were negotiated for
# A snapshot no session has saved or been served in this long belongs to a directory,
# config or keying that is gone; `RouterSnapshot.save` deletes it. A live one is rewritten whenever its replies
# change and otherwise costs nothing to re-create (one blocking initialize).
_SNAPSHOT_MAX_AGE = 30 * 86400

# Bound on `Router._local_id_map` (broadcast-local id -> broadcast seq). Entries are
# deliberately NOT popped as soon as a broadcast finishes (a late, post-finish reply
# must still resolve to "already done" and be swallowed rather than leak to the client
# — see `_maybe_collect`/`_finish_broadcast`), so growth is bounded by eviction instead,
# the same LRU-cap shape `Interceptor.PENDING_MAX`/`DROPPED_MAX` already use elsewhere
# in this codebase. Sized generously (a broadcast is a rare event, not a hot path).
_LOCAL_ID_MAP_MAX = 4096

# Max backlog per peer's outbound sender queue. Past this a peer is not draining (a
# stalled/hung HTTP peer); further lines are dropped for THAT peer rather than growing
# proxy memory without bound — see _PeerSender.send.
_PEER_QUEUE_MAX = 10_000

# Bound on `Router._server_requests` (router-local id -> (peer_idx, original id)),
# mirroring `_LOCAL_ID_MAP_MAX`'s reasoning: a peer that keeps issuing server-initiated
# requests (sampling/createMessage, roots) the client never answers can't grow this
# unboundedly — an evicted entry just means that particular late reply is dropped.
_SERVER_REQ_MAX = 1024

# Bound on `Router._routed_timed_out`. UNLIKE `_local_id_map`'s eviction (harmless: a
# broadcast-local id is namespaced, so an evicted-then-late reply just fails to match
# anything and is dropped), a routed call's id is the CLIENT'S OWN live id — an
# evicted-then-late reply looks exactly like a real second answer and WOULD be
# delivered to the client, double-answering it. `_timeout_routed_call` now ages entries
# out primarily by TIME (`Router._routed_timed_out_ttl`, a multiple of
# `broadcast_timeout`), not population count: an id is dropped once it's old enough
# that its peer's reply is essentially never coming. A plain OrderedDict is still
# FIFO-ordered by insertion time, so a population cap alone would evict in the SAME
# oldest-first order age-based eviction does — the fix here is sizing `_MAX` large
# enough (not 4096) that a realistic burst of concurrent timeouts during a peer stall
# never forces population-based eviction to remove something still younger than the
# TTL; `_MAX` remains only as a backstop against truly pathological/unbounded growth.
_ROUTED_TIMED_OUT_MAX = 65536


@dataclass
class Peer:
    """One downstream MCP peer, wired into the shared drop store. `inter` is this
    peer's own `Interceptor` — its diff/compress state is per-peer (a `tools/call`
    result is only ever compressed against ITS OWN prior result for the same tool),
    but its drop-to-retrieve store is the one shared across every `Peer` (built once
    in `run_multi_proxy` and injected into each `Interceptor` via `store`/`store_lock`)."""
    name: str
    transport: Transport
    inter: Interceptor
    spec: DownstreamSpec | None = None


@dataclass
class DownstreamSpec:
    """One parsed `downstreams[]` entry from a `--config` file, before a `Peer` (which
    needs a live `Transport` + `Interceptor`) is built from it."""
    name: str
    target: list[str]              # a stdio command, or a single-element [url]
    headers: dict[str, str]
    policy_path: str | None     # resolved relative to the config file; None = use the default
    env: dict[str, str] | None = None   # stdio only: merged over the router's own environ
    cwd: str | None = None              # stdio only: the peer's working directory
    # What the peer's replies depend on in the router's cwd (`snapshot_scope`); None =
    # undeclared, so a snapshot is per directory. Only for a peer that inherits the cwd.
    snapshot_markers: tuple[str, ...] | None = None


_LOG_REPR_MAX = 200


def _clip(text: str) -> str:
    """`text` cut to `_LOG_REPR_MAX` chars for a stderr line: ids, methods and exception
    messages carry client input, so an unbounded one makes a 1 MB id a 1 MB log line."""
    if len(text) <= _LOG_REPR_MAX:
        return text
    return f"{text[:_LOG_REPR_MAX]}...(+{len(text) - _LOG_REPR_MAX} chars)"


def _short(value: object) -> str:
    """`repr(value)`, clipped (see `_clip`)."""
    return _clip(repr(value))


def _bad_id(mid: object) -> bool:
    """True for a present id that is not a usable JSON-RPC id: not a str/number (bool
    included, unhashable ones especially), a NaN/Infinity that would echo as invalid JSON
    (#512), or a str with a lone surrogate that no client write could encode (#518)."""
    if mid is None:
        return False
    if isinstance(mid, bool) or not isinstance(mid, (str, int, float)):
        return True
    if isinstance(mid, float):
        return not math.isfinite(mid)
    return isinstance(mid, str) and not _encodable(mid)


def load_multi_config(path: str) -> list[DownstreamSpec]:
    """Parse + validate a `--config` JSON file:
    `{"downstreams": [{"name": "gh", "policy": "gh.json", "command": [...]},
                       {"name": "kb", "url": "https://...", "headers": {...}}]}`.
    `name` must be unique — it becomes the tool-prefix/routing key, so a duplicate
    would make `tools/call` routing ambiguous. Each entry needs exactly one of
    `command` (a stdio launch command) or `url` (a single HTTP/SSE endpoint). A
    relative `policy` path is resolved against the CONFIG file's directory (not the
    process cwd) so a policy bundle can ship alongside its config regardless of where
    `terse proxy --config` is invoked from. Raises ValueError with a clear message on
    any malformed entry; raises OSError/json.JSONDecodeError (a ValueError subclass)
    on a missing/unparseable file — the caller reports both as a clean config error."""
    config_path = Path(path)
    doc = json.loads(config_path.read_text(encoding="utf-8"))
    downstreams = doc.get("downstreams")
    if not isinstance(downstreams, list) or not downstreams:
        raise ValueError(f"{path}: 'downstreams' must be a non-empty list")

    specs: list[DownstreamSpec] = []
    seen: set[str] = set()
    for i, d in enumerate(downstreams):
        if not isinstance(d, dict):
            raise ValueError(f"{path}: downstreams[{i}] must be an object")
        name = d.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"{path}: downstreams[{i}] is missing a non-empty 'name'")
        if name in seen:
            raise ValueError(f"{path}: duplicate downstream name {name!r} — 'name' must "
                             "be unique (it becomes the tool-prefix/routing key)")
        if PREFIX_SEP in name:
            # `_route_call` splits a routed tool name on the FIRST "__", so a name that
            # itself contains "__" is ambiguous against another peer whose name is its
            # prefix (e.g. "gh" and "gh__api" would both match a "gh__api__foo" call —
            # silently to the wrong one). Reject at config-load time instead.
            raise ValueError(f"{path}: downstream name {name!r} must not contain "
                             f"{PREFIX_SEP!r} — that's the tool-prefix separator")
        seen.add(name)

        url, command = d.get("url"), d.get("command")
        if url and command:
            raise ValueError(f"{path}: downstream {name!r} has both 'url' and 'command' "
                             "— give exactly one")
        if url:
            if not isinstance(url, str):
                raise ValueError(f"{path}: downstream {name!r}: 'url' must be a string")
            target = [url]
        elif command:
            if not isinstance(command, list) or not all(isinstance(c, str) for c in command):
                raise ValueError(f"{path}: downstream {name!r}: 'command' must be a list "
                                 "of strings")
            target = list(command)
        else:
            raise ValueError(f"{path}: downstream {name!r} needs a 'command' or a 'url'")

        headers = d.get("headers") or {}
        if not isinstance(headers, dict):
            raise ValueError(f"{path}: downstream {name!r}: 'headers' must be an object")

        # `env`/`cwd` reapply, at the router, the per-server launch environment the MCP
        # CLIENT would have applied had this peer still been its own top-level entry
        # (#179). They only mean something for a process the router launches, so a URL
        # peer carrying them is a config mistake worth naming rather than dropping: a
        # silently-ignored `env` is how a credential-bearing key goes missing.
        env = d.get("env")
        if env is not None:
            if not isinstance(env, dict):
                raise ValueError(f"{path}: downstream {name!r}: 'env' must be an object")
            # Scalars are COERCED, not rejected: an MCP client's own spawn coerces, so
            # `{"PORT": 3000}` is a working entry in the config this file is generated
            # from. Rejecting it would take down the whole fleet — every peer, not just
            # this one — at router launch, long after the installer reported success.
            # Containers and null stay hard errors: those are mistakes, not conventions.
            bad = [k for k, v in env.items() if not isinstance(v, str | int | float | bool)]
            if bad:
                raise ValueError(f"{path}: downstream {name!r}: 'env' values must be "
                                 f"scalars; {', '.join(sorted(bad))} is not")
            env = {str(k): str(v) for k, v in env.items()}
        cwd = d.get("cwd")
        if cwd is not None:
            if not isinstance(cwd, str):
                raise ValueError(f"{path}: downstream {name!r}: 'cwd' must be a string")
            if not cwd:
                # `Popen(cwd="")` fails with a bare `[Errno 2] ... : ''` naming nothing.
                raise ValueError(f"{path}: downstream {name!r}: 'cwd' must not be empty")
        if url and (env is not None or cwd is not None):
            raise ValueError(f"{path}: downstream {name!r}: 'env'/'cwd' apply to a "
                             "'command' downstream only — a 'url' peer launches no "
                             "process, so they would be silently ignored")

        markers = d.get("snapshot_markers")
        if markers is not None:
            if not isinstance(markers, list) or not all(
                    isinstance(m, str) and m and not Path(m).is_absolute()
                    and ".." not in Path(m).parts for m in markers):
                raise ValueError(f"{path}: downstream {name!r}: 'snapshot_markers' must be "
                                 "a list of relative paths (e.g. [\".codegraph\"]), "
                                 "without '..'")
            if url or cwd is not None:
                raise ValueError(f"{path}: downstream {name!r}: 'snapshot_markers' applies "
                                 "only to a 'command' downstream that inherits the router's "
                                 "cwd (no 'cwd' of its own)")
            markers = tuple(markers)

        policy_path = d.get("policy")
        if policy_path is not None:
            if not isinstance(policy_path, str):
                raise ValueError(f"{path}: downstream {name!r}: 'policy' must be a string")
            p = Path(policy_path)
            policy_path = str(p if p.is_absolute() else config_path.parent / p)

        specs.append(DownstreamSpec(name=name, target=target,
                                    headers={str(k): str(v) for k, v in headers.items()},
                                    policy_path=policy_path, env=env, cwd=cwd,
                                    snapshot_markers=markers))
    return specs


@dataclass
class _PendingBroadcast:
    """Bookkeeping for one in-flight broadcast (`initialize` or `tools/list`), keyed by
    a router-local, globally-unique SEQUENCE NUMBER — not the client's request id.
    A client id is only unique among an individual client's in-flight requests; keying
    by seq instead means two broadcasts can never collide even if a client illegally
    reuses an id while the first is still in flight (JSON-RPC forbids that, but a
    misbehaving client is exactly the case worth being safe against — see `_broadcast`).
    `client_id` is kept so the eventual merged reply can be written with the id the
    client actually used. `parts` collects each peer's parsed reply as it arrives (peer
    index -> the full JSON-RPC message, so a peer error is distinguishable from a peer
    that hasn't answered yet); `remaining` shrinks to empty as replies land, or the
    broadcast is force-completed by `Router._timeout_broadcast` once `BROADCAST_TIMEOUT`
    elapses. Peer-local ids aren't stored here — they're deterministic from
    `(seq, peer_idx)` (`f"terse-b{seq}-{i}"`), recomputed wherever needed instead of
    tracked in a second structure that could drift out of sync with `_local_id_map`."""
    kind: str
    client_id: Any
    seq: int
    remaining: set[int]
    # Keep dead incarnations excluded even if the peer restarts before other replies.
    exited: set[int] = field(default_factory=set)
    # The router-local sequence number this broadcast is keyed by in `_pending`. Carried
    # on the object (not just as the dict key) so a merge can tell whether it is installing
    # a listing NEWER than the one already installed — see `_merge_tools_list` (#168).
    # REQUIRED, deliberately without a default: a sentinel default fails OPEN on the first
    # listing (-1 >= -1) and silently CLOSED on every one after, which is two different
    # wrong behaviours selected by timing.
    parts: dict[int, dict] = field(default_factory=dict)
    timer: threading.Timer | None = None
    done: bool = False
    # A BACKGROUND broadcast (#270): the router's own, owed to no client. When set,
    # `_finish_broadcast` hands the finished broadcast here instead of writing a reply, and
    # `_broadcast` keeps it out of `_active_seq` (it has no client id to supersede).
    on_done: Callable[[_PendingBroadcast], None] | None = None


def router_snapshot_path(config_path: str, cwd: str | None = None) -> Path:
    """Where the router persists its snapshot (#270): beside the savings ledger, under
    `$XDG_STATE_HOME/terse/router-snapshots/`, one file per peers config — and per
    snapshot scope, when `cwd` is given (see `snapshot_scope`).

    Keyed by the config's RESOLVED path, not by its fingerprint: an edited config then
    overwrites its own stale file instead of orphaning one per edit. Whether the file may
    be served is decided by the fingerprint stored INSIDE it (`peers_fingerprint`)."""
    ident = str(Path(config_path).resolve()) + ("" if cwd is None else "\0" + cwd)
    key = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16]
    return default_stats_log().parent / "router-snapshots" / f"{key}.json"


def snapshot_scope(specs: list[DownstreamSpec]) -> str | None:
    """What a snapshot's replies depend on beyond the peers config: None when no peer
    inherits the router's cwd (no `cwd` in its entry); otherwise the cwd itself, unless
    EVERY inheriting peer declares `snapshot_markers`, in which case a scope built from
    those markers alone (`_marker_scope`).

    A peer's replies can depend on where it runs. On the live fleet the codegraph peer
    serves its tools only under a `.codegraph/` index and is a zero-tool null server
    everywhere else. A snapshot served where the peers would answer differently is a
    list_changed, the very cache bust #270 removes, and an `initialize.instructions`
    naming tools that do not exist there, which nothing in MCP can correct mid-session.
    So the scope is in both the snapshot's path and its fingerprint.

    Per directory by default, so every new directory (most per-session worktrees) blocks
    on its first initialize (#479). Declared markers lift that exactly as far as they are
    true: every worktree whose `.codegraph` links to the same index shares one snapshot,
    and every directory with no index shares another. Keying by git repo instead was
    built and rejected (2026-09-30): 9 of the operator's repos mix indexed and unindexed
    worktrees (Claude Code's own agent worktrees have no index), so one key per repo
    served the wrong replies on every switch between them."""
    if all(s.cwd is not None for s in specs):
        return None
    cwd = os.getcwd()
    inheriting = [s for s in specs if s.cwd is None]
    if any(s.snapshot_markers is None for s in inheriting):
        return cwd
    return _marker_scope(inheriting, Path(cwd))


def _marker_scope(specs: list[DownstreamSpec], cwd: Path) -> str:
    """`{peer: {marker: resolved nearest match, or None}}` as canonical JSON. The nearest
    match is the first `<dir>/<marker>` that exists walking up from `cwd` to the root,
    resolved through symlinks, so worktrees linking one index resolve alike. Prefixed so
    it can never collide with a directory path in `router_snapshot_path`."""
    def nearest(marker: str) -> str | None:
        for d in (cwd, *cwd.parents):
            candidate = d / marker
            try:
                if candidate.exists():
                    return str(candidate.resolve())
            except OSError:
                continue
        return None
    doc = {s.name: {m: nearest(m) for m in s.snapshot_markers or ()} for s in specs}
    return "markers:" + json.dumps(doc, sort_keys=True, separators=(",", ":"))


def peers_fingerprint(specs: list[DownstreamSpec], cwd: str | None = None) -> str:
    """sha256 over every parsed `downstreams[]` entry — name, target, headers, env, cwd,
    resolved policy path, snapshot markers — plus the snapshot scope (`snapshot_scope`,
    passed as `cwd`). Any edit to the peers config changes it, and a snapshot written
    under a different fingerprint is never served. An entry with no `snapshot_markers`
    hashes exactly as it did before the field existed, so adding the field to the code
    did not invalidate every saved snapshot.

    Policy CONTENTS and the terse version are deliberately not in it: the snapshot stores
    each peer's RAW replies and the router re-merges them live (`_stored_pb`), so the
    retrieve tool, the primer mode and `serverInfo.version` always come from the running
    process. Only the digest is written — `headers` and `env` can carry credentials."""
    peers = [{k: v for k, v in asdict(s).items()
              if not (k == "snapshot_markers" and v is None)} for s in specs]
    doc = json.dumps({"peers": peers, "cwd": cwd},
                     sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(doc.encode("utf-8")).hexdigest()


def _init_view(result: dict) -> dict:
    """The part of a merged `initialize` result a client acts on, for comparing a served
    snapshot with the live one. `serverInfo` is left out: it names this process. Callers
    merge from CONFIG-ordered parts (`Router._stable_init_view`), because the real merge
    joins instructions in arrival order and two peers swapping arrival would otherwise
    read as a change."""
    return {"instructions": result.get("instructions"),
            "capabilities": result.get("capabilities")}


class RouterSnapshot:
    """The persisted replies of the last complete session (#270): for each kind in
    `_SNAPSHOT_KINDS`, peer name -> that peer's `{"result": ...}` or `{"error": ...}`,
    in arrival order (`_merge_initialize` takes the first-arriving protocolVersion) — plus
    the `protocolVersion` the CLIENT requested in that session. The peers' `initialize`
    replies were negotiated against that request, so they may only answer a client asking
    for the same one (`Router._fast_initialize`).

    Every failure is a fallback, never a crash: a missing, unreadable, corrupt, foreign or
    wrongly-shaped file loads as None, and the router blocks on its peers exactly as it did
    before snapshots existed. A write that fails is reported once and otherwise ignored."""

    def __init__(self, path: Path, fingerprint: str):
        self.path = Path(path)
        self.fingerprint = fingerprint
        self._warned = False

    def load(self) -> tuple[dict[str, dict[str, dict]], str] | None:
        """(parts, client protocolVersion), or None for anything that cannot be served."""
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:  # UnicodeDecodeError is a ValueError too
            sys.stderr.write(f"[terse-multiproxy] snapshot {self.path} unreadable ({exc}); "
                             "initialize will wait on every peer\n")
            return None
        if not isinstance(doc, dict) or doc.get("version") != _SNAPSHOT_VERSION \
                or doc.get("fingerprint") != self.fingerprint:
            return None   # an edited peers config is routine, not worth a warning
        parts, protocol = doc.get("parts"), doc.get("protocol")
        if not isinstance(parts, dict) or not isinstance(protocol, str):
            return None
        out: dict[str, dict[str, dict]] = {}
        for kind in _SNAPSHOT_KINDS:
            per_peer = parts.get(kind)
            if per_peer is None:
                continue
            if not isinstance(per_peer, dict) or not all(
                    isinstance(v, dict) for v in per_peer.values()):
                return None
            out[kind] = per_peer
        if "initialize" not in out or "tools/list" not in out:
            return None
        # Every kind must cover the same peers. The fingerprint already pins the peer set,
        # so a mismatch here means a hand-edited or truncated file; one peer's missing
        # tools would otherwise be served as though that peer exported nothing.
        names = set(out["initialize"])
        if any(set(per_peer) != names for per_peer in out.values()):
            return None
        # A snapshot is rewritten only when its replies change, so an in-use one on a
        # stable fleet would look abandoned to `_prune`. Being served counts as use.
        try:
            os.utime(self.path)
        except OSError:
            pass
        return out, protocol

    def save(self, parts: dict[str, dict[str, dict]], protocol: str) -> None:
        try:
            # The `terse` state dir first: `mkdir_restricted` pins only the leaf, so a router
            # that saved before the ledger existed left `~/.local/state/terse` at 0755.
            # A pre-existing directory keeps its mode, so this never chmods the operator's.
            mkdir_restricted(self.path.parent.parent)
            mkdir_restricted(self.path.parent)
            # Atomic (temp + os.replace): a router killed mid-write leaves the previous
            # snapshot or the new one, never half of one.
            write_restricted(self.path, json.dumps(
                {"version": _SNAPSHOT_VERSION, "fingerprint": self.fingerprint,
                 "protocol": protocol, "parts": parts}, separators=(",", ":"), ensure_ascii=False))
        except OSError as exc:
            if not self._warned:
                self._warned = True
                sys.stderr.write(f"[terse-multiproxy] could not write snapshot "
                                 f"{self.path} ({exc}); the next session's initialize "
                                 "will wait on every peer\n")
            return
        self._prune()

    def _prune(self) -> None:
        """Delete sibling snapshots neither saved nor served for `_SNAPSHOT_MAX_AGE`
        (`load` touches the file it serves). Best-effort and silent:
        a file another router is replacing right now is young, and a failed unlink only
        leaves a stale file that no fingerprint will ever serve."""
        cutoff = time.time() - _SNAPSHOT_MAX_AGE
        try:
            siblings = list(self.path.parent.glob("*.json"))
        except OSError:
            return
        for f in siblings:
            try:
                if f != self.path and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                continue


@dataclass
class _Warm:
    """One session answered from the snapshot (#270), from its `initialize` until the live
    reconcile replaces it.

    `seq` is a broadcast seq RESERVED at initialize, before any of the peers' own
    broadcasts are issued: every snapshot-served listing installs its routing table at it,
    so the live listings — always issued later, so always a higher seq — win the
    `_merge_tools_list` seq guard, and a snapshot listing answered after them is refused
    as stale and answered with the live table instead.

    The live refresh needs BOTH `init_done` (every peer answered its `initialize`) and
    `client_ready` (the client's `notifications/initialized` has been forwarded): a peer
    is entitled to refuse requests before that notification, and the per-peer sender queue
    only orders what is already in it."""
    seq: int
    parts: dict[str, dict[str, dict]]
    init_done: bool = False
    client_ready: bool = False
    refreshing: bool = False
    outstanding: set[str] = field(default_factory=set)
    fresh: dict[str, _PendingBroadcast] = field(default_factory=dict)
    # What the client was told at initialize: the merged `instructions`/`capabilities`
    # (before the listChanged flags were added) and the list_changed notifications those
    # capabilities declared — the only ones `_reconcile` may send.
    served_init: dict = field(default_factory=dict)
    advertised: frozenset[str] = frozenset()
    live_init: _PendingBroadcast | None = None


class _PeerSender:
    """Per-peer background writer (#5): `send()` enqueues a line and returns
    immediately; a single worker thread per peer drains its queue and does the actual
    write+flush (which, for an `HttpTransport` peer, is a BLOCKING network round-trip —
    see `transport.HttpTransport._post`). One worker per peer preserves that peer's own
    line ORDER (FIFO queue, single consumer) while letting different peers' sends
    proceed independently.

    Without this, the client->server fan-out ran on ONE thread (`Router.route_client_line`,
    by design — see the module docstring), so writing to a slow HTTP peer blocked that
    same thread from even STARTING to write to any other peer — serializing all peer
    traffic behind whichever peer was currently slowest, and for a broadcast, consuming
    the shared `BROADCAST_TIMEOUT` budget before a healthy peer further down the peer
    list was ever contacted."""

    _STOP: Any = object()
    # How long `close` waits for the worker to drain before giving up on it.
    _CLOSE_JOIN = 2.0

    def __init__(self, transport: Transport, debug: bool = False,
                 wire: WireTap | None = None, peer: str | None = None):
        self._transport = transport
        self._debug = debug
        # The wire log's server_out tap: a line is recorded once — at its real write, or
        # as `dropped` where it is discarded instead (queue full, evicted at close).
        self._wire = wire
        self._peer = peer
        # BOUNDED: an unbounded queue let a client hammering one stalled HTTP peer grow
        # memory without limit (its single worker drains slower than sends arrive). The
        # bound turns that runaway into a dropped line for the already-broken peer instead
        # — other peers' senders are independent, so healthy peers are unaffected.
        self._q: queue.Queue[Any] = queue.Queue(maxsize=_PEER_QUEUE_MAX)
        self._overflowed = False
        self._thread = Thread(target=self._run, daemon=True)
        self._thread.start()

    def send(self, line: str, origin: str | None = None, *,
             wire_context: str | None = None) -> None:
        # The exclusion decision of the client (or peer) line this send derives from is
        # taken HERE, on the producing thread, and carried to the worker's tap.
        ctx = wire_context or (self._wire.context() if self._wire is not None else None)
        try:
            self._q.put_nowait((line, origin, ctx))
        except queue.Full:
            if self._wire is not None:
                self._wire.tap("server_out", line, peer=self._peer, status="dropped",
                               origin="queue_full", inherit=ctx)
            # Peer worker can't keep up (stalled/hung peer). Drop rather than block the
            # shared routing thread or grow memory. Announce the first drop so a silently
            # falling-behind peer is visible; stay quiet after to avoid a stderr flood.
            if not self._overflowed:
                self._overflowed = True
                sys.stderr.write(
                    f"[terse-multiproxy] peer send queue full ({_PEER_QUEUE_MAX}); this "
                    "peer is not draining — dropping line(s) to bound memory\n")

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is self._STOP:
                return
            line, origin, ctx = item
            line = escape_surrogates(line)     # writable as UTF-8 (#564)
            if self._wire is not None:
                self._wire.tap("server_out", line, peer=self._peer, origin=origin,
                               inherit=ctx)
            try:
                w = self._transport.outbound()
                w.write(line + "\n")
                w.flush()
            except Exception as exc:  # noqa: BLE001 — one peer's send failure must
                                       # never crash its worker thread or any other peer
                if self._wire is not None:
                    self._wire.event("write_error", peer=self._peer,
                                     error=f"{type(exc).__name__}: {_clip(str(exc))}")
                if self._debug:
                    sys.stderr.write(f"[terse-multiproxy] send failed: {exc}\n")

    def close(self) -> None:
        # Enqueue STOP without ever blocking: against a FULL bounded queue a plain put()
        # would deadlock shutdown behind a stalled peer. No more sends happen after close,
        # so evicting a queued line to make room is safe — we're tearing this peer down.
        while True:
            try:
                self._q.put_nowait(self._STOP)
                break
            except queue.Full:
                try:
                    evicted = self._q.get_nowait()
                except queue.Empty:
                    continue
                self._record_evicted(evicted)
        self._thread.join(timeout=self._CLOSE_JOIN)
        if not self._thread.is_alive():
            return
        # The worker is stuck in a write (a hung HTTP POST, say), so whatever is still
        # queued behind it will never be written. Record each as dropped, keeping the
        # wire log's "written, or recorded as dropped" promise (#521). Each item leaves
        # the queue once, so a worker that unsticks meanwhile writes (and records) only
        # what it takes itself. STOP goes back in, so such a worker still exits.
        while True:
            try:
                evicted = self._q.get_nowait()
            except queue.Empty:
                break
            self._record_evicted(evicted)
        try:
            self._q.put_nowait(self._STOP)
        except queue.Full:
            pass

    def _record_evicted(self, item: Any) -> None:
        if self._wire is not None and item is not self._STOP:
            self._wire.tap("server_out", item[0], peer=self._peer,
                           status="dropped", origin="evicted", inherit=item[2])


class _ClientOut:
    """A peer pump's client stream (`Router.peer_sink`). Lock-free on purpose: `pump`
    already holds `out_lock` around its write+flush, and `_write_client` takes it."""

    def __init__(self, router: Router) -> None:
        self._router = router

    def write(self, text: str) -> None:
        if not self._router.client_gone:
            try:
                self._router.out.write(text)
            except OSError as exc:
                self._router._client_write_failed(exc)

    def flush(self) -> None:
        if not self._router.client_gone:
            try:
                self._router.out.flush()
            except OSError as exc:
                self._router._client_write_failed(exc)


class Router:
    """Owns id-remapping, collision-only tool naming, broadcast/merge, and routing for a
    multi-peer session. One `Router` per `run_multi_proxy` call; long-lived for the
    session's duration.

    Two directions, deliberately asymmetric (see module docstring): `route_client_line`
    is called once per client->server line, from a dedicated loop (fan-out, not pump);
    `from_peer(i)` returns a `pump()`-compatible transform for peer i's server->client
    reader thread (that direction genuinely is 1:1, so pump is the right tool)."""

    def __init__(self, peers: list[Peer], out: TextIO, out_lock: Lock, *,
                 debug: bool = False, broadcast_timeout: float = BROADCAST_TIMEOUT,
                 routed_timeout: float | None = ROUTED_TIMEOUT,
                 primer_latch: PrimerLatch | None = None,
                 on_session: Callable[[str], None] | None = None,
                 snapshot: RouterSnapshot | None = None,
                 wire: WireTap | None = None):
        self.peers = peers
        # The wire log (wirelog.py), or None. Every client-facing write goes through
        # `_write_client`, which records it; peer writes are recorded by `_PeerSender`.
        # Its exclusion gate asks `_wire_resolve` where a client request goes.
        self.wire = wire
        if wire is not None:
            wire.resolve = self._wire_resolve
        # Writes one `router_session` ledger row per client `initialize` (#212) -- the
        # proof, for `primer_liability`, that a LAZY router ran this session even when no
        # result ever attached its primer. Fail-open: see `_broadcast`.
        self.on_session = on_session
        # The LAZY union primer (#212), shared by every peer's Interceptor: attached once
        # per session to the first terse-marked result from ANY peer, instead of riding
        # `initialize.instructions` into every turn's system prompt. None keeps the old
        # eager path (`_merge_initialize` prepends `union_primer`) -- tests pin both.
        # Measured before building: 71% of router sessions never see a terse marker,
        # and the eager primer was 0.25% of all spend (program plan, 2.2).
        self.primer_latch = primer_latch
        if primer_latch is not None:
            primer_latch.set_text(union_primer([(p.inter.policy, p.name) for p in peers],
                                               structured_wrap=True))
        self.by_name = {p.name: i for i, p in enumerate(peers)}
        self.out = out
        self.out_lock = out_lock
        # Set by `_write_client` when a write to the client fails with OSError (broken
        # pipe, closed fd): nothing can be answered again, so the client loop stops.
        self.client_gone = False
        self.era = ClientEra()   # which MCP era the client speaks (#600, era.py)
        self.debug = debug
        self.broadcast_timeout = broadcast_timeout
        self.routed_timeout = routed_timeout
        # True if ANY peer's policy enables drop-to-retrieve — gates whether the merged
        # tools/list advertises the single synthetic terse.retrieve tool at all, mirroring
        # single-peer Interceptor.policy.has_drop() (#10).
        #
        # Each peer is gated against its OWN name (#168), the same correction `union_primer`
        # already applies: peers commonly share one policy file, so an unscoped scan asked
        # "does this FILE contain a drop rule" and answered yes for every peer as soon as
        # any one of them had one. That is only invisible here because the router's answer
        # is an `any()` — but the per-peer value is what `_augment_initialize` sizes the
        # union primer from, and it decides retrieve-tool advertisement for a single proxy.
        self.has_drop = any(p.inter.policy.has_drop(p.inter.server_name) for p in peers)
        # One background sender per peer (index-aligned with `peers`) so a slow HTTP
        # peer's blocking send can't stall routing to any other peer — see _PeerSender.
        self._senders = [_PeerSender(p.transport, debug=debug, wire=wire, peer=p.name)
                         for p in peers]

        # Routing tables built by `_merge_tools_list` / `_merge_prompts_list` (#168):
        # exposed name -> (peer index, the bare name that peer actually expects). Names
        # are prefixed ONLY on a genuine cross-peer collision, so most tools are exposed
        # verbatim and these tables are what makes them routable.
        #
        # READERS (`_resolve`, on the client-reader thread) take no lock: each merge
        # assigns a COMPLETE, freshly-built dict in one statement, so a reader sees the
        # whole previous table or the whole new one, never a half-populated one. (A plain
        # `dict` mutated in place would not be safe; do not "optimize" these into
        # `.update()` calls.)
        #
        # The table is exactly what the most recent listing advertised. Live peers
        # that miss a listing contribute nothing (terse#178). Known-dead peers that
        # can still restart retain their last tools/prompts in the listing itself,
        # so advertised bare names keep reaching the on-demand recovery path (#610).
        #
        # WRITERS still hold `_route_lock`, for ORDERING rather than for the assignment
        # itself. Two listings with different client ids are concurrently pending
        # (`_active_seq` only supersedes a reuse of the SAME id), and merges run on any
        # peer-reader thread AND on the timeout `Timer` thread, with `_merge_broadcast`
        # called OUTSIDE `_pending_lock`. A broadcast timing out after BROADCAST_TIMEOUT
        # would otherwise install a 30-second-old snapshot over a newer complete one,
        # resurrecting a tool its peer has since dropped. `_*_route_seq` records the seq
        # behind the installed table so a late listing is answered but not installed.
        # ONE attribute per surface, holding (installed_seq, route). Routing needs BOTH
        # — the table to look a name up in, and whether any listing has ever installed
        # (which arms the pre-listing prefix fallback). Read as two attributes they could
        # be torn: a reader preempted between the loads would pair the PRE-install table
        # with the POST-install seq, missing the lookup AND suppressing the fallback, so a
        # tool that is both advertised and routable answers -32601 — precisely when the
        # first tools/list lands, which is when a real client sends its first tools/call.
        # The third element is the DIAGNOSIS: which configured peers contributed nothing to
        # the listing this table was built from, and why (`_silent_peers`). It rides inside
        # the same tuple for the same reason `seq` does — it describes this table, it is
        # installed and replaced atomically with it under the same seq guard, and it dies
        # with it. That is the "derived, not accumulated" shape terse#178 asks for: nothing
        # here outlives the listing that produced it, so none of the read-modify-write that
        # sank retention is reintroduced. It informs ERROR TEXT only and never a routing
        # decision — the table is still exactly what the most recent listing advertised.
        self._route_lock = Lock()
        self._tool_state: tuple[int, dict[str, tuple[int, str]],
                                tuple[tuple[str, str], ...]] = (-1, {}, ())
        self._prompt_state: tuple[int, dict[str, tuple[int, str]],
                                  tuple[tuple[str, str], ...]] = (-1, {}, ())
        # What the installed table advertises, so a listing refused as stale can be
        # answered with names that are actually routable rather than its own stale view.
        # Stored as a COPY: the caller appends RETRIEVE_TOOL_DEF to its own list after the
        # lock, and aliasing would let that append accumulate into the stored one — a
        # stale reply would then advertise `terse.retrieve` twice, which is a duplicate
        # tool name on the wire and an MCP protocol violation.
        self._tool_entries: list[dict] = []
        self._prompt_entries: list[dict] = []
        # Bare names ever seen exported by two or more DISTINCT peers in one listing, per
        # surface. Fed into the next listing's `reserved` so a name stays qualified even on
        # a listing its rival missed — closing the naming half of terse#178, where `search`
        # flipped between bare and `gh__search` depending on whether `kb` answered.
        #
        # This IS state outliving a listing, which #178's "derived, not accumulated" advice
        # warns against — but it is a far narrower kind than the retention that was
        # withdrawn. It holds no peer identity, no liveness and no route, so it cannot
        # resurrect a tool, cannot keep an erroring peer's routes alive, and cannot erase a
        # live peer: the three defect classes that sank that design. It means only "this
        # string, once, collided", and it is never consulted to decide WHERE a call goes.
        #
        # Its own lock, deliberately NOT `_route_lock`. `_expose_names` runs during a merge
        # BEFORE the seq check, so sharing the lock would tie ratchet updates to installed
        # listings only — no safety gain, and it adds a lock-ordering edge between the
        # peer-reader and Timer threads. Updates are a commutative union, so racing writers
        # converge on the same SET whatever the interleaving; the lock guards only the set's
        # own structure, never an ordering.
        #
        # What that commutativity does NOT buy is atomicity between reading the set and
        # installing a table. Both run outside `_route_lock`, and merges run concurrently
        # (peer-reader threads and the Timer thread, multiple broadcasts in flight under
        # distinct client ids). So a merge can read the snapshot as empty, a second merge
        # can commit a contest, and the first can then install a bare name at the higher
        # seq — reproducing for one listing exactly the flip this ratchet removes. Left
        # unclosed on purpose: serializing the read with the install is the lock-ordering
        # edge above, and the outcome is a self-healing single-listing regression to the
        # PREVIOUS behavior, never a corrupt table or a misroute. It is a narrowing, not a
        # proof.
        #
        # NEVER INVALIDATED, only added to. If a peer exports a colliding name in exactly
        # one listing and never again, its rival stays qualified for the process lifetime,
        # which costs the allowlist stability #168 bought until a restart. That is a
        # deliberate trade against the alternative — un-ratcheting on a listing that merely
        # LOOKS uncontested is the read-modify-write over shared state that sank #178's
        # retention design, since "the contest ended" and "the rival was silent" are
        # indistinguishable from one listing. Growth needs no eviction for a separate
        # reason: the set is bounded by the distinct names the fleet exports, a closed set
        # that is not client-controlled.
        self._contested_lock = Lock()
        self._contested_tools: set[str] = set()
        self._contested_prompts: set[str] = set()

        self._pending_lock = Lock()
        # keyed by broadcast SEQUENCE NUMBER, not client id — see _PendingBroadcast.
        self._pending: dict[int, _PendingBroadcast] = {}
        self._broadcast_seq = 0
        # client id -> the seq of that client id's currently-active broadcast, if any.
        # Lets a reused client id (a protocol violation, but one worth failing safe
        # against) cancel/abandon the PRIOR broadcast's seq without touching its still-
        # live _local_id_map entries — those remain valid pointers to the old (now
        # abandoned) seq, so a late reply for them still resolves through _pending.get()
        # to "not found" and is swallowed, never misattributed to the new broadcast.
        self._active_seq: dict[Any, int] = {}
        # peer-local broadcast id -> the seq it belongs to. Doubles as the "is this id
        # one of ours" check: from_peer() looks here first, so an unknown id (a normal
        # routed tools/call response) is a clean miss, not a string-parse guess. NOT
        # popped when a broadcast finishes — a reply arriving after the merge already
        # went out must still resolve here and be swallowed (see _maybe_collect), not
        # fall through to a peer's Interceptor as an unsolicited message. Bounded by
        # _LOCAL_ID_MAP_MAX eviction instead of eager per-broadcast cleanup.
        self._local_id_map: OrderedDict[Any, int] = OrderedDict()
        # router-local id -> (peer_idx, original id), for a server-initiated request
        # forwarded to the client (see _rewrite_server_request) so the client's eventual
        # reply can be routed back to the peer that actually asked, with its original id
        # restored — instead of the prior v1 gap (misdelivered to peer 0). Bounded by
        # _SERVER_REQ_MAX eviction.
        self._server_requests: OrderedDict[str, tuple[int, Any]] = OrderedDict()
        self._server_req_seq = 0
        # Client ids forwarded to peer 0 by the no-handler passthrough below, which registers
        # no routed timer. With `_routed_timers` this is the full set of ids a peer may
        # answer: any other reply is a peer speaking for a call it was never sent. Bounded
        # by _SERVER_REQ_MAX eviction, like `_server_requests`.
        self._passthrough_ids: OrderedDict[Any, None] = OrderedDict()
        # (peer index, client id) -> its Timer, or None without `routed_timeout`: every
        # routed (single-peer) call awaiting its reply. Whoever pops an entry answers the
        # client: the real reply in from_peer, the timer, the peer's exit
        # (`peer_exited`) or the shutdown drain; the others then do nothing. Keyed by
        # PEER as well as id: a client may reuse an id for a call to another peer once
        # the first was answered, and a late reply from the first peer must not answer
        # the second call.
        self._routed_timers: dict[tuple[int, Any], threading.Timer | None] = {}
        # Signalled whenever an entry leaves `_routed_timers`; `drain_routed_calls` waits
        # on it. Built on `_pending_lock`, which every pop already holds.
        self._routed_cv = threading.Condition(self._pending_lock)
        # (peer index, id) of routed calls already answered with a synthesized error,
        # mapped to the monotonic time that happened — the peer's eventual real (late)
        # reply must be swallowed here, not double-delivered. Aged out by
        # `_routed_timed_out_ttl`, not by population count (see `_ROUTED_TIMED_OUT_MAX`).
        self._routed_timed_out: OrderedDict[tuple[int, Any], float] = OrderedDict()
        self._routed_timed_out_ttl = (routed_timeout or broadcast_timeout) * 4
        # Peers whose reader hit EOF: broadcasts skip them; routed stdio calls can
        # request a private restart while all other calls fail immediately.
        self._exited_peers: set[int] = set()
        self._warned_exit: set[int] = set()   # peers whose exit has been logged once
        self._initialize_params: dict | None = None
        self._restart_history: dict[int, list[float]] = {}
        self._restart_last_exit: dict[int, float] = {}
        self._restart_gave_up: set[int] = set()
        self._restart_reason: dict[int, str] = {}
        self._restart_waiting: dict[int, dict[Any, tuple[str, str | None]]] = {}
        self._restart_threads: dict[int, Thread] = {}
        self._reader_threads: list[Thread] = []
        self._reader_eof: set[int] = set()
        self._stopping = threading.Event()
        self._private_replies: dict[tuple[int, str], tuple[threading.Event, dict]] = {}
        self._listed_tools: dict[int, list] = {}
        self._listed_prompts: dict[int, list] = {}

        # The fast initialize (#270). A broadcast `initialize` waits on the slowest peer
        # (4.2s on the live fleet, 2026-09-26), and a headless client sends its first
        # inference request before that: terse's tools then arrive on turn 2 and the whole
        # prompt prefix is re-written (`cache_miss_reason: tools_changed`). With a snapshot
        # for this exact peers config, `initialize` and the list methods are answered from
        # it at once while the peers start in the background; a routed call to a peer that
        # is not up yet simply waits in that peer's FIFO sender queue behind its own
        # `initialize`, bounded by the same routed-call timeout as ever.
        #
        # `_persisted` is the snapshot as last loaded or written (None: no usable one, so
        # this session blocks exactly as before). `_live_parts` collects this process's own
        # COMPLETE replies per kind — a broadcast a peer timed out on is never recorded, so
        # a degraded listing cannot overwrite a good snapshot. `_warm` is the session being
        # served from the snapshot, if any. `_persisted_protocol` / `_client_protocol` are
        # the client protocolVersion the persisted / live replies answer (see
        # `RouterSnapshot`). All of these are guarded by `_snap_lock`.
        self.snapshot = snapshot
        loaded = snapshot.load() if snapshot is not None else None
        if loaded is not None and set(loaded[0]["initialize"]) != set(self.by_name):
            loaded = None
        self._persisted: dict[str, dict[str, dict]] | None = loaded[0] if loaded else None
        self._persisted_protocol: str | None = loaded[1] if loaded else None
        self._client_protocol: str | None = None
        self._live_parts: dict[str, dict[str, dict]] = {}
        self._warm: _Warm | None = None
        self._snap_lock = Lock()

    # ---------- client -> server ----------

    def _wire_resolve(self, msg: dict) -> tuple[str | None, bool] | None:
        """The wire log's decision for one parsed client message: where it goes, mirroring
        `_dispatch_client`. A tools/call / prompts/get name resolves to (peer, bare name)
        through the same table and `_resolve` `_route_call` uses, then THAT peer's policy
        decides, exactly as its Interceptor will (peer-qualified name, peer as server).
        Anything else is broadcast to every peer (a notification, or one of
        `_BROADCAST_METHODS`) or sent to peer 0, and is excluded when any peer it reaches
        is excluded as a whole. A response (no method) is matched by id in the tap."""
        assert self.wire is not None
        method, params = msg.get("method"), msg.get("params")
        if not isinstance(method, str):
            return None
        whole = self.wire.excluded_peers
        if method not in ("tools/call", "prompts/get"):
            targets = (self.peers if msg.get("id") is None or method in _BROADCAST_METHODS
                       else self.peers[:1])
            for p in targets:
                if p.name in whole:
                    return whole[p.name], True
            return None
        if not isinstance(params, dict):
            return None                 # answered -32602 by the router, sent nowhere
        name = params.get("name")
        if method == "tools/call" and name == lossy_mod.RETRIEVE_TOOL:
            # The origin map is shared by every peer; it names the DROPPING peer and the
            # qualified tool, so the reply is excluded iff that result was.
            origin = (self.peers[0].inter._drop_origin.get(retrieve_handle(params) or "")
                      if self.peers else None)
            idx = self.by_name.get(origin[0]) if origin is not None else None
            if origin is None or idx is None:
                return None
            peer, tool = self.peers[idx], origin[1]
        else:
            seq, route, _ = self._tool_state if method == "tools/call" else self._prompt_state
            target = self._resolve(name, route, seq >= 0)
            if target is None:
                return None
            peer = self.peers[target[0]]
            tool = f"{peer.name}{PREFIX_SEP}{target[1]}"
        if peer.name in whole:
            return whole[peer.name], True
        if method != "tools/call":
            return None
        rule = peer.inter.policy.select(tool, peer.name)
        return rule.tool_glob, not rule.capture

    def route_client_line(self, line: str) -> None:
        """Route one raw JSON-RPC line from the real client. Unparseable JSON (including
        nesting deep enough to raise RecursionError) is ignored; a malformed id or method
        is answered with -32600 before any state is touched; anything dispatch raises is
        logged and answered with -32603, so the client hears about it. The client loop in
        `run_multi_proxy` additionally contains anything that still escapes."""
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):   # JSONDecodeError is a ValueError
            return
        if not isinstance(msg, dict):
            return
        if self._reject_invalid_request(msg):
            return
        try:
            self._dispatch_client(msg, line)
        except Exception as exc:  # noqa: BLE001 — answer the client rather than go silent
            if self.client_gone:
                return  # already said once; no reply could be written anyway (#516)
            mid, method = msg.get("id"), msg.get("method")
            sys.stderr.write(f"[terse-multiproxy] internal error routing {_short(method)} "
                             f"(id {_short(mid)}): {type(exc).__name__}: "
                             f"{_clip(str(exc))}\n")
            if mid is not None and method is not None:  # a request; never a notification
                self._write_error(mid, -32603, "terse-multiproxy: internal error")

    def _reject_invalid_request(self, msg: dict) -> bool:
        """True after answering (or dropping) a message whose id or method is not a
        JSON-RPC type (see `_bad_id`), or that carries an id but is neither a request nor a
        response (#513). Checked up front so an unhashable id never reaches a pending-map
        lookup and leaves half-registered state behind, and an id no client write can
        encode never reaches a peer or timer thread (#518)."""
        mid, method = msg.get("id"), msg.get("method")
        bad_id = _bad_id(mid)
        bad_method = method is not None and not isinstance(method, str)
        if (not bad_id and method is None and mid is not None
                and "result" not in msg and "error" not in msg):
            # Not a response either: the client is waiting on this id, so say so (#513).
            if self.debug:
                sys.stderr.write(f"[terse-multiproxy] message with id {_short(mid)} has "
                                 "no method, result or error; rejected\n")
            self._write_error(mid, -32600, "terse-multiproxy: invalid request")
            return True
        if not (bad_id or bad_method):
            return False
        if self.debug:
            sys.stderr.write(f"[terse-multiproxy] invalid request (id {_short(mid)}, "
                             f"method {_short(method)}); rejected\n")
        # A response (no method) is never answered; a notification likewise. JSON-RPC 2.0
        # §5: when the id itself is invalid it cannot be echoed, so the reply carries null.
        if method is not None and mid is not None:
            self._write_error(None if bad_id else mid, -32600,
                              "terse-multiproxy: invalid request")
        return True

    def _dispatch_client(self, msg: dict, line: str) -> None:
        # MCP 2026-07-28 at the client edge (era.py, #600): `server/discover` becomes the
        # `initialize` + `initialized` every path below already handles, and a modern
        # request loses the `_meta` keys the peers' old-era connections reject. The
        # replacements go straight to `_dispatch_one`, never back through the era.
        reply, forward = self.era.on_client(msg)
        if reply:
            # Not through `era.reply`: a refusal of a second discover carries the pending
            # one's id and would be taken for its answer (#603 review, F1).
            self._write_client(reply, status="local_answer", origin="era", translate=False)
        if forward is None:
            self._dispatch_one(msg, line)
            return
        try:
            # allow_nan=False: a number past double range parsed to inf would go out as
            # the non-JSON `Infinity`; that message is then dispatched as it came.
            lines = [json.dumps(m, separators=(",", ":"), ensure_ascii=False,
                                allow_nan=False) for m in forward]
        except ValueError:
            self._dispatch_one(msg, line)
            return
        for m, ln in zip(forward, lines, strict=True):
            self._dispatch_one(m, ln)

    def _dispatch_one(self, msg: dict, line: str) -> None:
        method, mid = msg.get("method"), msg.get("id")

        if method == "initialize" and not has_nonobject_params(msg):
            params = msg.get("params")
            self._initialize_params = params if isinstance(params, dict) else {}

        if method == "tools/call":
            self._route_call(msg)
            return

        if method == "prompts/get":
            # Routed to one peer exactly like tools/call, through the table the merged
            # prompts/list built (`prompt_route`), with the `<peer>__` split as a
            # fallback — prompts are qualified only on a cross-peer collision (#168).
            self._route_prompt_get(msg)
            return

        if method == "initialize" and self._fast_initialize(msg):
            return
        if method in _SNAPSHOT_LISTS and self._serve_warm(msg, method):
            return

        if method in _BROADCAST_METHODS:
            self._broadcast(msg, method)
            return

        if mid is None:
            # A notification (no id at all): fan out fire-and-forget, no reply to track.
            if method is not None:
                if method == "notifications/cancelled":
                    # A cancelled passthrough call is never answered (MCP), so its id
                    # would sit in `_passthrough_ids` until FIFO eviction pushed out a
                    # live one — whose real reply would then be dropped as unowned.
                    params = msg.get("params")
                    rid = params.get("requestId") if isinstance(params, dict) else None
                    if rid is not None and not _bad_id(rid):
                        with self._pending_lock:
                            self._passthrough_ids.pop(rid, None)
                            # The replacement has not received queued calls yet, so
                            # forwarding cancellation to live peers cannot cancel them.
                            # Remove them under the same lock that dispatches replay.
                            for idx, waiting in self._restart_waiting.items():
                                if rid in waiting:
                                    del waiting[rid]
                                    timer = self._routed_timers.pop((idx, rid), None)
                                    if timer is not None:
                                        timer.cancel()
                            self._routed_cv.notify_all()
                self._broadcast_notification(line)
                if method == "notifications/initialized":
                    self._client_initialized()
            return

        if method is None:
            # A JSON-RPC response (never carries "method") with an id: the client's
            # reply to some peer's earlier server-initiated request, whose id
            # `_rewrite_server_request` rewrote specifically so it could be routed back
            # here — a peer-chosen id isn't namespaced across peers, so two peers could
            # otherwise pick colliding ids for unrelated requests. An id we don't
            # recognize (unknown, already answered, or evicted past _SERVER_REQ_MAX) is
            # dropped rather than forwarded to an arbitrary peer that never asked for it.
            with self._pending_lock:
                entry = self._server_requests.pop(mid, None)
            if entry is not None:
                peer_idx, orig_id = entry
                restored = dict(msg)
                restored["id"] = orig_id
                self._write_peer(peer_idx, json.dumps(restored, separators=(",", ":"),
                                                       ensure_ascii=False))
            elif self.debug:
                sys.stderr.write(f"[terse-multiproxy] reply for unknown id {_short(mid)} — "
                                 "no peer is waiting on it; dropped\n")
            return

        # Scope decision (see module docstring): anything else that still carries an id
        # — completion/complete, logging/setLevel, ... (the list/read/ping methods are
        # handled above) — is NOT worth bespoke broadcast/merge machinery. Forward to
        # peer 0 only, and say so on stderr (unconditionally — silently dropping N-1
        # peers' data from the reply is exactly the kind of gap this file promises not
        # to hide); a caller who needs more can front that server alone.
        if self.peers:
            sys.stderr.write(
                f"[terse-multiproxy] {_short(method)} has no broadcast/route handler; "
                f"forwarding to peer 0 ({self.peers[0].name!r}) only "
                "(scope — see multiproxy.py's module docstring)\n")
            if msg.get("id") is not None:
                with self._pending_lock:
                    self._passthrough_ids[msg["id"]] = None
                    while len(self._passthrough_ids) > _SERVER_REQ_MAX:
                        self._passthrough_ids.popitem(last=False)
            self._write_peer(0, line)

    def _params_or_reject(self, msg: dict) -> dict | None:
        """`msg`'s params as a dict (absent/null is `{}`), or None after answering a
        non-object value with -32602 (a notification, having no id, is dropped
        silently). `or {}` alone passes a truthy list/string/number, whose `.get` would
        raise out of the client loop and end the session."""
        if not has_nonobject_params(msg):
            params = msg.get("params")
            return params if isinstance(params, dict) else {}
        if msg.get("id") is not None:
            self._write_error(msg["id"], -32602, NONOBJECT_PARAMS_MESSAGE)
        elif self.debug:
            sys.stderr.write(f"[terse-multiproxy] notification {_short(msg.get('method'))} "
                             "with non-object params; dropped\n")
        return None

    def _route_call(self, msg: dict) -> None:
        params = self._params_or_reject(msg)
        if params is None:
            return
        name = params.get("name")
        mid = msg.get("id")

        if name == lossy_mod.RETRIEVE_TOOL:
            # Unprefixed and answered by us: the store is shared, so ANY peer's
            # Interceptor sees every handle regardless of which peer dropped it.
            # SWALLOW — this never reaches a downstream, which has no such tool.
            reply = self.peers[0].inter.answer_retrieve(
                json.dumps(msg, separators=(",", ":"), ensure_ascii=False))
            if reply is not None:
                self._write_client(reply, status="local_answer", origin="retrieve")
            return

        seq, route, silent = self._tool_state  # ONE load — see __init__
        target = self._resolve(name, route, seq >= 0)
        if target is not None:
            idx, bare = target
            rewritten = dict(msg)
            rewritten["params"] = {**params, "name": bare}
            rewritten_line = json.dumps(rewritten, separators=(",", ":"),
                                        ensure_ascii=False)
            # The CLIENT's original id passes through unchanged: exactly one peer
            # ever answers a routed call, so there's no id collision risk here (that
            # risk only exists for the broadcast methods, which DO remap ids).
            # tool_name is the PEER-QUALIFIED name (e.g. "gh__search") — capture/
            # audit bookkeeping must not collide two different peers' same-named
            # tools into one corpus bucket, even though the wire line sent to the
            # downstream uses the bare name it actually expects. It stays qualified
            # even when the tool is EXPOSED bare (#168): collision-only prefixing is a
            # client-facing naming choice and must not silently un-bucket the corpus.
            self.peers[idx].inter.note_request(
                rewritten_line, tool_name=f"{self.peers[idx].name}{PREFIX_SEP}{bare}")
            self._dispatch_routed(idx, rewritten_line, mid)
            return

        # Not advertised and not a resolvable peer prefix — a legible JSON-RPC error,
        # not a crash or a silent hang, so the client sees exactly why the call went
        # nowhere.
        #
        # `silent` is the half terse#178 left open: a non-conformant client holding names
        # from an earlier listing gets -32601 for a tool whose peer is ALIVE and merely
        # missed a broadcast, and the bare message reads as "no such tool ever". Naming the
        # peers that contributed nothing to the listing behind this table turns that into an
        # actionable one — re-read `tools/list` — without carrying a single route forward.
        # Appended only when non-empty: on a complete listing this says nothing, and a
        # permanent suffix would be noise on the common case.
        # `empty` is excluded, matching the stderr filter at the merge. A peer that
        # legitimately exports zero tools — a prompts-only or resources-only server, common
        # in a fleet — is `empty` on EVERY listing, so including it would append "re-read
        # tools/list" to every unknown-tool error this install ever produces, advice that
        # can never change anything. Only the reasons a re-read might actually fix qualify.
        if mid is not None:
            actionable = [(n, w) for n, w in silent if w != "empty"]
            detail = ""
            if actionable:
                detail = ("; peer(s) "
                          + ", ".join(f"{n} ({w})" for n, w in actionable)
                          + " contributed no tools to the listing this table was built "
                            "from, so their tools are absent from it — re-read tools/list")
            self._write_client(json.dumps(
                {"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32601,
                    "message": f"terse-multiproxy: unknown tool {name!r} (expected a "
                              f"name from tools/list, or '<peer>{PREFIX_SEP}<tool>' for "
                              f"one of: {', '.join(self.by_name)}){detail}"}},
                separators=(",", ":"), ensure_ascii=False))

    @property
    def tool_route(self) -> dict[str, tuple[int, str]]:
        """The installed tools routing table. Read `_tool_state` for routing — this
        accessor drops the seq half and must not be used to derive `listed`."""
        return self._tool_state[1]

    @property
    def prompt_route(self) -> dict[str, tuple[int, str]]:
        """The installed prompts routing table — see `tool_route`."""
        return self._prompt_state[1]

    def _resolve(self, name: Any, route: dict[str, tuple[int, str]],
                 listed: bool) -> tuple[int, str] | None:
        """Resolve a client-supplied tool/prompt name to `(peer index, bare name)`.

        The routing table built by the merge is consulted FIRST, and an exact hit always
        wins. That ordering is what makes collision-only prefixing safe for a peer whose
        own tool name happens to contain `__`: an advertised name is never re-read as a
        speculative `<peer>__<tool>` split.

        The prefix split remains as a FALLBACK, but ONLY while no listing has EVER been
        installed (`listed` is False) — a client calling before the first listing lands.
        Returns None when neither resolves.

        `listed` is deliberately NOT "the table is empty". An empty table is a routine
        state, not a pre-listing one: a listing in which every peer timed out installs
        `{}`, and most MCP servers answer `prompts/list` with -32601, so `prompt_route`
        would be empty FOREVER and the fallback would never disarm.

        The fallback is deliberately not used once a listing exists. Applying it to any
        unadvertised name silently executed stale calls on the WRONG SERVER: with peer
        `gh` exporting a tool literally named `kb__thing` (exposed verbatim, since nothing
        collides), a client holding that name after `gh` dropped it would have the call
        split and dispatched to peer `kb` as `thing` — with the client's arguments, and
        succeeding. An unknown name after a listing is a -32601, which is what MCP means.

        KNOWN GAP, now genuinely bounded to the pre-listing window: with an empty table
        there is no information to resolve with, so that same `{otherpeer}__{tool}` name
        is split and misrouted. Refusing instead would break the legitimate pre-listing
        call this fallback exists for, and no conformant client calls a tool it has not
        listed."""
        if not isinstance(name, str):
            return None
        hit = route.get(name)
        if hit is not None:
            return hit
        if listed:
            return None
        peer_name, sep, bare = name.partition(PREFIX_SEP)
        if sep and bare and peer_name in self.by_name:
            return self.by_name[peer_name], bare
        return None

    def _route_prompt_get(self, msg: dict) -> None:
        """Route a `prompts/get` to the single peer that owns that prompt name — the
        prompts counterpart to `_route_call`, resolved through the same
        advertised-name-first table (`_merge_prompts_list` fills `prompt_route` exactly
        as `_merge_tools_list` fills `tool_route`).
        Unlike `_route_call` this does NOT `note_request`: note_request only tracks
        tools/call (a prompts/get reply is a plain passthrough through the peer's
        Interceptor), so registering it would be a no-op anyway."""
        params = self._params_or_reject(msg)
        if params is None:
            return
        name = params.get("name")
        mid = msg.get("id")
        seq, route, _ = self._prompt_state     # ONE load — see __init__
        target = self._resolve(name, route, seq >= 0)
        if target is not None:
            idx, bare = target
            rewritten = dict(msg)
            rewritten["params"] = {**params, "name": bare}
            rewritten_line = json.dumps(rewritten, separators=(",", ":"),
                                        ensure_ascii=False)
            self._dispatch_routed(idx, rewritten_line, mid)
            return
        if mid is not None:
            self._write_client(json.dumps(
                {"jsonrpc": "2.0", "id": mid, "error": {
                    "code": -32601,
                    "message": f"terse-multiproxy: unknown prompt {name!r} (expected a "
                              f"name from prompts/list, or '<peer>{PREFIX_SEP}<prompt>' "
                              f"for one of: {', '.join(self.by_name)})"}},
                separators=(",", ":"), ensure_ascii=False))

    def _dispatch_routed(self, idx: int, line: str, mid: Any) -> None:
        """Send an already-rewritten routed request to peer `idx` and, if it carries an
        id, register it as pending (with a timer under `routed_timeout`) — shared by
        `_route_call` (tools/call) and `_route_prompt_get` (prompts/get)."""
        if mid is None:
            self._write_peer(idx, line)
            return
        key = (idx, mid)
        timer = None
        if self.routed_timeout is not None:
            timer = threading.Timer(self.routed_timeout,
                                    self._timeout_routed_call, args=(mid, idx))
            timer.daemon = True
        # Registered BEFORE the peer write below (mirroring _broadcast's own
        # bookkeeping-then-send order): a peer fast enough to reply before this line ran
        # would otherwise race from_peer's pop against this registration, leaving an
        # orphaned entry that is later answered a second time. Cancel-and-replace any
        # prior entry for this key, in case a client reuses an id (a protocol violation,
        # but one worth failing safe against).
        with self._pending_lock:
            exited = idx in self._exited_peers
            restart = exited and self._can_restart(idx)
            if not exited or restart:
                if restart and timer is None:
                    timer = threading.Timer(RESTART_TIMEOUT, self._timeout_routed_call,
                                            args=(mid, idx), kwargs={"restart": True})
                    timer.daemon = True
                prior = self._routed_timers.pop(key, None)
                if prior is not None:
                    prior.cancel()
                self._routed_timers[key] = timer
                if restart:
                    waiting = self._restart_waiting.setdefault(idx, {})
                    if len(waiting) >= _PEER_QUEUE_MAX:
                        del self._routed_timers[key]
                        raise RuntimeError("peer restart queue full")
                    waiting[mid] = (line, self.wire.context() if self.wire is not None else None)
        if exited:
            if restart:
                try:
                    if timer is not None:
                        timer.start()
                    self._queue_restart(idx)
                except BaseException:
                    with self._pending_lock:
                        self._routed_timers.pop(key, None)
                        self._restart_waiting.get(idx, {}).pop(mid, None)
                        self._routed_cv.notify_all()
                    if timer is not None:
                        timer.cancel()
                    raise
            else:
                self._answer_routed(idx, mid, self._dead_reason(idx), origin="peer_exit")
            return
        # Undo the registration if the send cannot happen (#511): the caller's catch-all
        # answers -32603, and a still-registered entry would be answered again later.
        try:
            if timer is not None:
                timer.start()
            self._write_peer(idx, line)
        except BaseException:
            with self._pending_lock:
                if self._routed_timers.get(key, _NOT_PENDING) is timer:
                    del self._routed_timers[key]
                    self._routed_cv.notify_all()
            if timer is not None:
                timer.cancel()
            raise

    def _can_restart(self, idx: int) -> bool:
        peer = self.peers[idx]
        return (isinstance(peer.transport, StdioTransport) and peer.spec is not None
                and self._initialize_params is not None and not self._stopping.is_set()
                and not self.client_gone and idx not in self._restart_gave_up)

    def _dead_reason(self, idx: int) -> str:
        why = self._restart_reason.get(idx, "exited before answering")
        if idx in self._restart_gave_up:
            why = f"gave up restarting after {RESTART_LIMIT} attempts in {RESTART_WINDOW:g}s; {why}"
        elif self._can_restart(idx):
            return f"{why}; the next routed call attempts peer recovery"
        return f"{why}; restarting the client recovers this peer"

    def _queue_restart(self, idx: int) -> None:
        left = []
        with self._pending_lock:
            if idx in self._restart_threads or not self._restart_waiting.get(idx):
                return
            worker = Thread(target=self._restart_peer, args=(idx,), daemon=True)
            self._restart_threads[idx] = worker
            try:
                worker.start()
            except Exception as exc:
                del self._restart_threads[idx]
                self._restart_reason[idx] = f"could not start recovery: {_clip(str(exc))}"
                waiting = self._restart_waiting.pop(idx, {})
                left = [(mid, self._routed_timers.pop((idx, mid))) for mid in waiting
                        if (idx, mid) in self._routed_timers]
                self._routed_cv.notify_all()
        for mid, timer in left:
            if timer is not None:
                timer.cancel()
            self._answer_routed(idx, mid, self._dead_reason(idx), origin="peer_exit")

    def start_peer_reader(self, idx: int) -> Thread:
        """Capture this incarnation: an old reader must never retire its replacement."""
        peer = self.peers[idx]
        transform = self.from_peer(idx)

        def current(line: str) -> Any:
            if self.peers[idx] is not peer:
                return SWALLOW
            return transform(line)

        reader = Thread(target=_peer_reader,
                        args=(peer, self.peer_sink(), current, self.out_lock, self.wire,
                              partial(self.peer_exited, idx, peer.transport)), daemon=True)
        with self._pending_lock:
            self._reader_threads = [t for t in self._reader_threads if t.is_alive()]
            self._reader_threads.append(reader)
            try:
                reader.start()
            except BaseException:
                self._reader_threads.remove(reader)
                raise
        return reader

    def _private_request(self, idx: int, method: str, params: dict,
                         deadline: float) -> dict:
        event = threading.Event()
        reply: dict = {}
        with self._pending_lock:
            if self._stopping.is_set():
                raise RuntimeError("peer recovery stopped during shutdown")
            if idx in self._reader_eof:
                raise RuntimeError(f"restart {method} failed (peer exited)")
            seq = self._broadcast_seq
            self._broadcast_seq += 1
            mid = f"terse-restart-{seq}-{idx}"
            self._private_replies[idx, mid] = (event, reply)
        try:
            self._write_peer(idx, json.dumps({"jsonrpc": "2.0", "id": mid,
                                             "method": method, "params": params}),
                             "router_internal")
            if not event.wait(max(0, deadline - time.monotonic())):
                raise RuntimeError(f"restart {method} timed out")
            result = reply.get("result")
            if not isinstance(result, dict):
                error = reply.get("error")
                if method == "tools/list" and isinstance(error, dict) and error.get("code") == -32601:
                    return {"tools": []}  # prompts-only peers need no tools capability
                raise RuntimeError(f"restart {method} failed (peer exited or refused handshake)")
            return result
        finally:
            with self._pending_lock:
                self._private_replies.pop((idx, mid), None)

    def _restart_peer(self, idx: int) -> None:
        """One attempt per demand, shared by calls arriving during that attempt.

        Waiting calls stay in the normal pending map, so their timer or the shutdown
        drain can claim them. EOF only claims calls already dispatched to a process.
        Private handshakes bypass Interceptor.note_request: a peer restart is not a
        client reconnect and must not clear the shared retrieve store or primer latch.
        """
        ready = False
        gave_up = False
        failure: str | None = None
        replacement: Peer | None = None
        try:
            budget = min(RESTART_TIMEOUT, self.routed_timeout or RESTART_TIMEOUT)
            deadline = time.monotonic() + budget
            with self._pending_lock:
                history = self._restart_history.setdefault(idx, [])
                history[:] = [t for t in history if time.monotonic() - t < RESTART_WINDOW]
                if self._stopping.is_set() or not self._restart_waiting.get(idx):
                    return
                if len(history) >= RESTART_LIMIT:
                    self._restart_gave_up.add(idx)
                    gave_up = True
                    return
                delay = (max(0, self._restart_last_exit[idx]
                             + RESTART_BACKOFF * 2 ** (len(history) - 1)
                             - time.monotonic()) if history else 0)
            if self._stopping.wait(min(delay, budget)):
                return
            with self._pending_lock:
                waiting = self._restart_waiting.get(idx, {})
                if self._stopping.is_set() or not waiting:
                    return
                if time.monotonic() >= deadline:
                    # Timed-out calls remain queued until this worker drains them;
                    # cancellations remove them. Count only an actual missed demand.
                    history.append(time.monotonic())
                    raise RuntimeError("restart backoff exceeded deadline")
                if not any((idx, mid) in self._routed_timers for mid in waiting):
                    return
            old = self.peers[idx]
            spec = old.spec
            assert spec is not None
            self._senders[idx].close()
            old.transport.close()
            with self._pending_lock:
                if self._stopping.is_set() or not any(
                        (idx, mid) in self._routed_timers
                        for mid in self._restart_waiting.get(idx, {})):
                    return
                # Reaching process creation is an attempt even if spawning raises.
                # Cancellation and shutdown before this point consume no attempt.
                history.append(time.monotonic())
            try:
                transport = build_transport(spec.target, env=spec.env, cwd=spec.cwd)
            except OSError:
                with self._pending_lock:
                    self._restart_last_exit[idx] = time.monotonic()
                raise
            replacement = Peer(old.name, transport, old.inter, spec)
            with self._pending_lock:
                # Process creation may have raced teardown. Keep this child local so
                # finally reaps it even if close_senders already finished its join.
                if self._stopping.is_set():
                    return
                self.peers[idx] = replacement
                self._reader_eof.discard(idx)
                self._senders[idx] = _PeerSender(transport, debug=self.debug,
                                                 wire=self.wire, peer=old.name)
            if self.wire is not None:
                self.wire.event("peer_start", peer=old.name, pid=_peer_pid(replacement))
            self.start_peer_reader(idx)
            self.end_warm()
            with self._snap_lock:
                self._live_parts.clear()  # never persist a mix of process incarnations
            self._private_request(idx, "initialize", self._initialize_params or {}, deadline)
            self._write_peer(idx, json.dumps({"jsonrpc": "2.0",
                                              "method": "notifications/initialized"}),
                             "router_internal")
            listing = self._private_request(idx, "tools/list", {}, deadline)
            tools = listing.get("tools")
            if not isinstance(tools, list):
                raise RuntimeError("restart tools/list returned a malformed list")
            with self._pending_lock:
                if self._stopping.is_set():
                    return
                # EOF can follow the private listing reply immediately. Do not revive
                # a process whose reader has already finished.
                if idx in self._reader_eof or not _peer_alive(replacement):
                    raise RuntimeError("restarted peer exited before dispatch")
                if time.monotonic() >= deadline:
                    raise RuntimeError("restart handshake exceeded deadline")
                waiting = self._restart_waiting.get(idx, {})
                for mid, (line, wire_context) in waiting.items():
                    if (idx, mid) in self._routed_timers:
                        if self.routed_timeout is None:
                            timer = self._routed_timers[idx, mid]
                            if timer is not None:
                                timer.cancel()
                            self._routed_timers[idx, mid] = None
                        self._write_peer(idx, line, wire_context=wire_context)
                self._exited_peers.discard(idx)
                self._warned_exit.discard(idx)
                self._restart_reason.pop(idx, None)
                self._restart_waiting.pop(idx, None)
                ready = True
            with self._route_lock:
                changed = self._tool_state[0] >= 0 and self._listed_tools.get(idx, []) != tools
                self._listed_tools[idx] = tools
            if changed:
                self._write_client(json.dumps({"jsonrpc": "2.0",
                                               "method": "notifications/tools/list_changed"}),
                                   origin="router_internal")
        except Exception as exc:  # one broken peer cannot end this worker silently
            failure = _clip(str(exc))
        finally:
            if not ready and replacement is not None:
                replacement.transport.close()
            left = []
            with self._pending_lock:
                if not ready:
                    self._exited_peers.add(idx)
                    if failure is not None:
                        previous = self._restart_reason.get(idx, "peer exited")
                        if failure not in previous:
                            self._restart_reason[idx] = _clip(f"{failure}; {previous}")
                    waiting = self._restart_waiting.pop(idx, {})
                    left = [(mid, self._routed_timers.pop((idx, mid))) for mid in waiting
                            if (idx, mid) in self._routed_timers]
                    self._routed_cv.notify_all()
                self._restart_threads.pop(idx, None)
                again = ready and bool(self._restart_waiting.get(idx))
            if gave_up:
                sys.stderr.write(f"[terse-multiproxy] peer {self.peers[idx].name!r} "
                                 "gave up restarting; its surfaces vanish from later listings\n")
                # Clients still know the retained names until they re-list. Tell
                # them to refresh only surfaces that actually advertised this peer.
                with self._route_lock:
                    notes = [f"notifications/{key}/list_changed"
                             for key, state in (("tools", self._tool_state),
                                                ("prompts", self._prompt_state))
                             if any(owner == idx for owner, _ in state[1].values())]
                for note in notes:
                    self._write_client(json.dumps({"jsonrpc": "2.0", "method": note}),
                                       origin="router_internal")
            for mid, timer in left:
                if timer is not None:
                    timer.cancel()
                self._answer_routed(idx, mid, self._dead_reason(idx), origin="peer_exit")
            if again:
                self._queue_restart(idx)

    def _broadcast(self, msg: dict, kind: str,
                   on_done: Callable[[_PendingBroadcast], None] | None = None) -> None:
        """Fan `msg` out to every peer under broadcast-local ids and collect the replies.
        With `on_done` the broadcast is the router's own (#270): nothing is written to the
        client, and the finished broadcast is handed to `on_done` instead."""
        if not self.peers:
            return
        client_id = msg.get("id")
        with self._pending_lock:
            seq = self._broadcast_seq
            self._broadcast_seq += 1
            # A client reusing an id while its prior broadcast is still in flight is
            # already a JSON-RPC protocol violation (ids must be unique among in-flight
            # requests) — fail safe against it anyway rather than trust it never
            # happens: abandon the PRIOR broadcast under ITS OWN seq (cancel its timer,
            # drop it from `_pending`) instead of overwriting shared state it still
            # references. Every broadcast gets a globally unique seq, so there is never
            # a live local-id collision between two broadcasts even under this
            # misbehavior — a late reply for the abandoned one resolves via
            # `_local_id_map` to a seq no longer in `_pending` and is safely swallowed
            # (see `_maybe_collect`), never misattributed to the new broadcast.
            prior_seq = self._active_seq.get(client_id) if on_done is None else None
            if prior_seq is not None:
                prior = self._pending.pop(prior_seq, None)
                if prior is not None and prior.timer is not None:
                    prior.timer.cancel()
            pb = _PendingBroadcast(kind=kind, client_id=client_id, seq=seq,
                                   remaining=set(range(len(self.peers))), on_done=on_done,
                                   exited=set(self._exited_peers))
            self._pending[seq] = pb
            if on_done is None:
                self._active_seq[client_id] = seq
            for i in range(len(self.peers)):
                self._local_id_map[f"terse-b{seq}-{i}"] = seq
            while len(self._local_id_map) > _LOCAL_ID_MAP_MAX:
                self._local_id_map.popitem(last=False)
            timer = threading.Timer(self.broadcast_timeout, self._timeout_broadcast,
                                    args=(seq,))
            timer.daemon = True
            pb.timer = timer
        try:
            timer.start()
            self._fan_out(msg, kind, seq, on_done)
            with self._pending_lock:
                # Every peer still owed an answer has already exited (or there was no
                # live one to begin with): merge now instead of waiting out the timer.
                only_dead = not pb.done and pb.remaining <= pb.exited
            if only_dead:
                self._finish_broadcast(seq)
        except BaseException:
            # Undo the registration (#511): the caller's catch-all answers -32603, and a
            # broadcast left pending would answer the same id again when its timer fired
            # (or, unstarted, make `drain_pending_broadcasts`' join raise).
            with self._pending_lock:
                if self._pending.get(seq) is pb:
                    del self._pending[seq]
                if self._active_seq.get(client_id) == seq:
                    del self._active_seq[client_id]
            timer.cancel()
            raise
        if kind == "initialize" and self.on_session is not None:
            try:
                # `on_done` is set only by `_fast_initialize`: the client was already
                # answered from the snapshot, so this session started warm.
                self.on_session("warm" if on_done is not None else "cold")
            except Exception as exc:  # noqa: BLE001 — a ledger sink is never load-bearing
                if self.debug:
                    sys.stderr.write(f"[terse-multiproxy] session ledger: {exc}\n")

    def _fan_out(self, msg: dict, kind: str, seq: int,
                 on_done: Callable[[_PendingBroadcast], None] | None) -> None:
        """Send broadcast `seq` to every peer under its broadcast-local ids."""
        for i, peer in enumerate(self.peers):
            with self._pending_lock:
                pb = self._pending.get(seq)
                if pb is None or i in pb.exited:
                    continue
            rewritten = dict(msg)
            rewritten["id"] = f"terse-b{seq}-{i}"
            line = json.dumps(rewritten, separators=(",", ":"), ensure_ascii=False)
            # For "initialize" this also resets this peer's OWN diff/pending/dropped
            # state (note_request's reconnect handling) — correct on a real client
            # reconnect, and since `dropped` is the SHARED store, harmlessly idempotent
            # when called once per peer. For "tools/list" note_request is a no-op (it
            # only acts on initialize/tools/call methods) — calling it unconditionally
            # here is simpler than branching on `kind`.
            peer.inter.note_request(line)
            if kind == "initialize":
                # note_request just set init_id to this broadcast-local id, but this
                # peer's reply is intercepted by _maybe_collect/_merge_initialize below
                # — it never reaches transform_response, so its one-time reset never
                # fires. Clear it immediately: multiproxy builds its own merged
                # initialize reply, so this peer's init_id has no other purpose.
                peer.inter.clear_init_id()
            self._write_peer(i, line, "router_broadcast" if on_done is None
                             else "router_internal")

    def _broadcast_notification(self, line: str) -> None:
        for idx, sender in enumerate(self._senders):
            if idx not in self._exited_peers:
                sender.send(line)

    def _write_peer(self, idx: int, line: str, origin: str | None = None, *,
                    wire_context: str | None = None) -> None:
        # Enqueued to the peer's own background sender (#5): never blocks this thread
        # on a peer's network round-trip, so one slow HTTP peer can't stall routing to
        # any OTHER peer — see _PeerSender's docstring.
        if wire_context is None:
            self._senders[idx].send(line, origin)
        else:
            self._senders[idx].send(line, origin, wire_context=wire_context)

    def _write_client(self, line: str, *, status: str = "synthesized",
                      origin: str = "router", translate: bool = True) -> None:
        """Every router-originated client line (peer passthroughs go through `pump`).
        `status`/`origin` label it in the wire log. A merged or snapshot-served reply holds
        every peer's share, so with any peer excluded as a whole it is excluded outright
        (over-excluding a list is the safe direction) — whatever its id says."""
        # A no-op unless a `server/discover` is waiting for its `initialize` reply.
        if translate:
            line = self.era.reply(line)
        line = escape_surrogates(line)      # writable as UTF-8 (#564)
        record = None
        if self.wire is not None:
            # A second guard, kept on purpose (#526): the id-based exclusion already
            # covers these replies, since the client request behind them reached an
            # excluded peer and registered its id. The rule recorded is the first
            # excluded peer's glob, whichever peer caused it.
            force = None
            if origin in ("router_broadcast", "snapshot") and self.wire.excluded_peers:
                force = next(iter(self.wire.excluded_peers.values()))
            # Parsed here, before the lock; recorded inside it, in stdout order (#535).
            record = self.wire.stage("client_out", line, status=status, origin=origin,
                                     force=force)
        with self.out_lock:
            if record is not None:
                record()
            if self.client_gone:
                return  # nothing can be delivered any more (#516)
            try:
                self.out.write(line + "\n")
                self.out.flush()
            except OSError as exc:
                self._client_write_failed(exc)

    def _client_write_failed(self, exc: OSError) -> None:
        """The one rule for a failed client write, on any thread (#516). EAGAIN is
        transient: that line is lost, the client is not. Anything else means the client's
        stdout is gone: say so once; later writes become no-ops and the client loop ends
        at its next line. Callers hold `out_lock`."""
        if isinstance(exc, BlockingIOError):
            sys.stderr.write(f"[terse-multiproxy] client write would block; line dropped: "
                             f"{_clip(str(exc))}\n")
            return
        if not self.client_gone:
            self.client_gone = True
            sys.stderr.write(f"[terse-multiproxy] client stdout is gone: "
                             f"{type(exc).__name__}: {_clip(str(exc))}\n")

    def peer_sink(self) -> _ClientOut:
        """The `dst` for a peer's `pump` thread: its writes follow the same rule as
        `_write_client`, so a dead pipe hit first by a peer reply ends the session and no
        reader thread dies with a BrokenPipeError traceback (#516)."""
        return _ClientOut(self)

    def _write_error(self, mid: Any, code: int, message: str) -> None:
        """Write one JSON-RPC error envelope to the client. Never raises: it is what the
        error paths fall back on, so it must not be the next thing that fails.
        `ensure_ascii=True` escapes a lone surrogate in a client id (`"\\ud800"`), which
        strict UTF-8 stdout cannot encode; a failed write is noted once and dropped."""
        line = error_line(mid, code, message)
        try:
            self._write_client(line, origin="error_writer")
        except ValueError as exc:
            sys.stderr.write(f"[terse-multiproxy] could not write {code} reply (id "
                             f"{_short(mid)}): {type(exc).__name__}: {_clip(str(exc))}\n")

    def close_senders(self) -> None:
        """Stop every peer's background sender thread (#5). Called once, after the
        client->server fan-out loop and `drain_pending_broadcasts` finish, before
        `run_multi_proxy` tears the peers' transports down — so no sender is still
        mid-write when its transport closes underneath it."""
        self._stopping.set()
        with self._pending_lock:
            workers = list(self._restart_threads.values())
            for event, _ in self._private_replies.values():
                event.set()
        for worker in workers:
            worker.join(timeout=RESTART_TIMEOUT + 1)
        for sender in self._senders:
            sender.close()

    # ---------- server -> client ----------

    def from_peer(self, peer_idx: int) -> Callable[[str], Any]:
        """The `pump()` transform for peer `peer_idx`'s server->client reader thread.
        `pump` calls it unguarded, so anything it raises is contained here: one bad line
        must not end the reader and lose every later reply from this peer (#510)."""
        def _transform(line: str) -> Any:
            try:
                return _route(line)
            except Exception as exc:  # noqa: BLE001 — fail open, like the not-JSON case
                sys.stderr.write(f"[terse-multiproxy] peer {self.peers[peer_idx].name} "
                                 f"line forwarded unchanged: {type(exc).__name__}: "
                                 f"{_clip(str(exc))}\n")
                return None

        def _route(line: str) -> Any:
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):   # JSONDecodeError is a ValueError
                return None  # not JSON — forward unchanged, fail-open like proxy.py
            if isinstance(msg, dict) and (
                    _bad_id(msg.get("id"))
                    or (msg.get("method") is not None
                        and not isinstance(msg.get("method"), str))):
                # Same check as the client side: such an id cannot match anything the
                # router issued or the client sent, and would raise in the lookups below.
                if self.debug:
                    sys.stderr.write(f"[terse-multiproxy] peer "
                                     f"{self.peers[peer_idx].name} sent an invalid id "
                                     f"{_short(msg.get('id'))} or method "
                                     f"{_short(msg.get('method'))}; dropped\n")
                return SWALLOW
            if (isinstance(msg, dict)
                    and msg.get("method") == "notifications/tools/list_changed"
                    and peer_idx in self._restart_threads):
                return SWALLOW  # the private tools probe decides whether to notify
            if isinstance(msg, dict) and msg.get("id") is not None:
                if msg.get("method") is None:
                    with self._pending_lock:
                        private = self._private_replies.get((peer_idx, msg["id"]))
                        if private is not None:
                            event, reply = private
                            reply.update(msg)
                            event.set()
                            return SWALLOW
                if self._maybe_collect(peer_idx, msg):
                    return SWALLOW  # a broadcast-local-id reply: never forwarded as-is
                if (msg.get("method") is not None
                        and "result" not in msg and "error" not in msg):
                    # A server-initiated request FROM this peer (sampling/createMessage,
                    # roots, ...) expecting a client reply: rewrite its id so the reply
                    # can be routed back to THIS peer specifically (see
                    # _rewrite_server_request / route_client_line's method-is-None
                    # branch), instead of the prior v1 gap where it was forwarded
                    # verbatim and any reply defaulted to peer 0. Checked BEFORE
                    # `_routed_timers` below: a peer's own request id is unnamespaced and
                    # drawn from the same space a client's routed-call id lives in, so
                    # treating it as a possible routed-call reply first could pop/cancel
                    # an unrelated in-flight call's timeout purely on id coincidence.
                    if self.era.modern:
                        # A modern client never answers one (era.py), so the peer would
                        # wait out its own timeout. It was told the client has no
                        # capabilities; this answers a peer that asks anyway.
                        self._write_peer(peer_idx,
                                         escape_surrogates(server_request_reply(msg)))
                        return SWALLOW
                    return self._rewrite_server_request(peer_idx, msg)
                key = (peer_idx, msg["id"])
                with self._pending_lock:
                    timer = self._routed_timers.pop(key, _NOT_PENDING)
                    if timer is not _NOT_PENDING:
                        self._routed_cv.notify_all()
                    already_answered = (timer is _NOT_PENDING
                                        and key in self._routed_timed_out)
                    if already_answered:
                        del self._routed_timed_out[key]
                    # Neither routed to this peer nor passed through to it: a reply to an
                    # id this peer never received. Client ids are small sequential ints,
                    # so a hostile peer could otherwise answer another peer's in-flight
                    # call first and have its forged result accepted as the real one.
                    unowned = (timer is _NOT_PENDING and not already_answered
                               and not (peer_idx == 0 and self._passthrough_ids.pop(
                                   msg["id"], _NOT_PENDING) is not _NOT_PENDING))
                if isinstance(timer, threading.Timer):
                    timer.cancel()
                if already_answered:
                    # A timeout or the shutdown drain already answered the client — this
                    # is the peer's late real reply arriving after the fact; swallow it
                    # rather than double-answering.
                    return SWALLOW
                if unowned:
                    sys.stderr.write(f"[terse-multiproxy] peer {self.peers[peer_idx].name} "
                                     f"replied to id {_short(msg['id'])} it was never sent; "
                                     "dropped\n")
                    return SWALLOW
            # A normal routed response (or the v1 forward-to-peer-0 passthrough): run it
            # through THIS peer's own Interceptor so its per-peer diff/drop/compress
            # state applies correctly. `note_request` was told the REWRITTEN/bare tool
            # name, so `transform_response`'s pending.pop(id) already resolves to the
            # bare name here — exactly right for compression; the client-facing prefix
            # only matters for tools/list, which is handled entirely in the merge path
            # below and never reaches transform_response (SWALLOWed above).
            return self.peers[peer_idx].inter.transform_response(line)
        return _transform

    def _rewrite_server_request(self, peer_idx: int, msg: dict) -> str:
        """Rewrite a server-initiated request's id to a router-local one and remember
        (peer_idx, original id) so `route_client_line` can restore it and deliver the
        client's eventual reply back to THIS peer. A peer-chosen id isn't namespaced —
        two peers could independently pick the same id for unrelated requests — so
        without this rewrite the client's reply would be ambiguous by construction, not
        just misrouted by policy. Bounded by `_SERVER_REQ_MAX` eviction (see module
        docstring): an evicted entry just means that particular late reply is dropped."""
        with self._pending_lock:
            local_id = f"terse-s{self._server_req_seq}"
            self._server_req_seq += 1
            self._server_requests[local_id] = (peer_idx, msg.get("id"))
            while len(self._server_requests) > _SERVER_REQ_MAX:
                self._server_requests.popitem(last=False)
        rewritten = dict(msg)
        rewritten["id"] = local_id
        return json.dumps(rewritten, separators=(",", ":"), ensure_ascii=False)

    def _maybe_collect(self, peer_idx: int, msg: dict) -> bool:
        """If `msg.id` is a router-issued broadcast-local id, record it into the
        matching pending broadcast and return True (the caller must SWALLOW — the
        peer-local-id message itself is never forwarded). False means this id is NOT
        one of ours — a normal routed response, handle it the usual way."""
        mid = msg["id"]
        with self._pending_lock:
            # `.get`, not `.pop`: a reply that arrives AFTER its broadcast already
            # finished (timed out or fully merged) must still resolve here and be
            # swallowed below (pb is None/done -> True) rather than fall through to
            # transform_response as an unsolicited message. _local_id_map entries are
            # bounded by eviction (_LOCAL_ID_MAP_MAX in _broadcast), not by popping here.
            seq = self._local_id_map.get(mid)
            if seq is None:
                return False
            if not str(mid).endswith(f"-{peer_idx}"):
                return True  # another peer's broadcast-local id: swallow, never record
            pb = self._pending.get(seq)
            if pb is None or pb.done:
                return True  # already merged/timed out — a late arrival; swallow, drop
            pb.parts[peer_idx] = msg
            pb.remaining.discard(peer_idx)
            # A peer that has exited will never answer: waiting on it only stalls the
            # merge to the full timeout. `remaining` itself keeps it, so `_record` still
            # refuses to snapshot a listing that lacks it.
            remaining_empty = pb.remaining <= pb.exited
        if remaining_empty:
            self._finish_broadcast(seq)
        return True

    def drain_pending_broadcasts(self) -> None:
        """Block until every currently in-flight broadcast has been merged and replied
        to. Each is still bounded by its own `broadcast_timeout` (via the `threading.
        Timer` already scheduled for it — joining a Timer thread that has already fired
        `.cancel()` returns immediately), so this can never hang. Called once, right
        after the client's stdin hits EOF, before `run_multi_proxy` tears peers down: a
        client that disconnects immediately after e.g. `initialize`, before any peer
        answered, must not lose that reply just because shutdown started before the
        broadcast's own timer had a chance to fire."""
        with self._pending_lock:
            timers = [pb.timer for pb in self._pending.values() if pb.timer is not None]
        for timer in timers:
            timer.join(timeout=self.broadcast_timeout + 1.0)

    def cancel_timers(self) -> None:
        """Cancel every pending broadcast and routed-call timer: what the drains wait out
        for a client that can still be answered, and pointless once it cannot (#516)."""
        with self._pending_lock:
            timers = [pb.timer for pb in self._pending.values() if pb.timer is not None]
            timers += [t for t in self._routed_timers.values() if t is not None]
        for timer in timers:
            timer.cancel()

    def drain_routed_calls(self) -> None:
        """The routed-call counterpart to `drain_pending_broadcasts`, run at client EOF:
        give every in-flight routed call a bounded grace to reply, then answer what is
        left with -32001 instead of severing it at teardown. The grace is
        `routed_timeout` when set (each call's own timer fires within it) and otherwise
        `broadcast_timeout`: with no timer, a peer that never answers and never exits
        would otherwise hold the process open for good after its client is gone."""
        grace = (self.routed_timeout + 1.0 if self.routed_timeout is not None
                 else self.broadcast_timeout)
        with self._routed_cv:
            self._routed_cv.wait_for(lambda: not self._routed_timers, timeout=grace)
            left = list(self._routed_timers.items())
            self._routed_timers.clear()
            now = time.monotonic()
            for key, _ in left:
                self._routed_timed_out[key] = now
        for (idx, mid), timer in left:
            if timer is not None:
                timer.cancel()
            self._answer_routed(idx, mid, "timed out (no reply before the client "
                                "disconnected)", origin="timeout", cancel=True)

    def peer_exited(self, idx: int, transport: Transport | None = None) -> None:
        """Peer `idx`'s reader hit EOF: nothing will answer its pending routed calls, so
        answer each with -32001 now. Later routed calls can restart a stdio peer;
        broadcasts always skip dead incarnations, including during recovery."""
        with self._pending_lock:
            if transport is not None and self.peers[idx].transport is not transport:
                return
            self._exited_peers.add(idx)
            self._reader_eof.add(idx)
            self._restart_last_exit[idx] = time.monotonic()
            proc = getattr(self.peers[idx].transport, "proc", None)
            code = proc.poll() if proc is not None else None
            self._restart_reason[idx] = ("exited before answering" if code is None
                                         else f"exited before answering (exit code {code})")
            for (peer_idx, _), (event, _) in self._private_replies.items():
                if peer_idx == idx:
                    event.set()
            waiting = self._restart_waiting.get(idx, {})
            gone = [key for key in self._routed_timers
                    if key[0] == idx and key[1] not in waiting]
            left = [(key, self._routed_timers.pop(key)) for key in gone]
            if left:
                self._routed_cv.notify_all()
            # A broadcast still waiting on this peer would otherwise sit until its full
            # timeout (30s) — and so would every later ping/listing (#582). Finish any
            # whose only outstanding peers are now all dead.
            for pb in self._pending.values():
                if idx in pb.remaining:
                    pb.exited.add(idx)
            stalled = [seq for seq, pb in self._pending.items()
                       if not pb.done and idx in pb.remaining
                       and pb.remaining <= pb.exited]
        for (_, mid), timer in left:
            if timer is not None:
                timer.cancel()
            self._answer_routed(idx, mid, self._dead_reason(idx), origin="peer_exit")
        if idx not in self._warned_exit:
            self._warned_exit.add(idx)
            listing_effect = ("tools and prompts stay listed for recovery; "
                              "resources vanish from later listings" if self._can_restart(idx)
                              else "its surfaces vanish from later listings")
            sys.stderr.write(f"[terse-multiproxy] peer {self.peers[idx].name!r} exited; "
                             f"broadcasts no longer wait on this incarnation; {listing_effect}\n")
        for seq in stalled:
            # One merge failing must not skip the rest (they would fall back to their
            # full timeout), nor escape into the reader thread's `finally`.
            try:
                self._finish_broadcast(seq)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[terse-multiproxy] finishing a broadcast after peer "
                                 f"{self.peers[idx].name!r} exited failed: {exc}\n")

    def _timeout_broadcast(self, seq: int) -> None:
        with self._pending_lock:
            pb = self._pending.get(seq)
            if pb is None or pb.done:
                return
            missing = sorted(pb.remaining)
            client_id = pb.client_id
        names = [self.peers[i].name for i in missing]
        sys.stderr.write(f"[terse-multiproxy] broadcast (client id {_short(client_id)}) timed "
                         f"out after {self.broadcast_timeout}s waiting on peer(s) {names}; "
                         "merging with whatever arrived — a dead/slow peer never wedges "
                         "the proxy\n")
        self._finish_broadcast(seq)

    def _timeout_routed_call(self, mid: Any, peer_idx: int, *, restart: bool = False) -> None:
        """Fires if a routed (single-peer) call's target peer never replies within
        `routed_timeout` — the routed-call counterpart to `_timeout_broadcast`.
        Whichever side (this timer, or the real reply in `from_peer`) wins the race to
        pop `_routed_timers[(peer_idx, mid)]` is the one that answers the client; if this
        timer wins, the key is remembered in `_routed_timed_out` so the peer's eventual
        late real reply is swallowed instead of double-answering the client."""
        key = (peer_idx, mid)
        with self._pending_lock:
            waiting = mid in self._restart_waiting.get(peer_idx, {})
            if restart and (not waiting or self._routed_timers.get(key)
                            is not threading.current_thread()):
                return  # recovery cancelled its temporary timer before dispatch
            if self._routed_timers.pop(key, _NOT_PENDING) is _NOT_PENDING:
                return  # the real reply already arrived and cancelled this timer
            self._routed_cv.notify_all()
            now = time.monotonic()
            self._routed_timed_out[key] = now
            # Age out first (see _ROUTED_TIMED_OUT_MAX's comment): a burst of unrelated
            # timeouts must not evict an id that's still plausibly awaiting its own
            # peer's very late reply just because it happens to be the oldest entry.
            while self._routed_timed_out:
                oldest_mid, inserted_at = next(iter(self._routed_timed_out.items()))
                if now - inserted_at <= self._routed_timed_out_ttl:
                    break
                del self._routed_timed_out[oldest_mid]
            # Population cap as a backstop against pathological unbounded growth.
            while len(self._routed_timed_out) > _ROUTED_TIMED_OUT_MAX:
                self._routed_timed_out.popitem(last=False)
        why = f"timed out after {RESTART_TIMEOUT if restart else self.routed_timeout}s"
        if waiting:
            why += f" waiting for recovery; {self._dead_reason(peer_idx)}"
        self._answer_routed(peer_idx, mid, why, origin="timeout", cancel=not waiting)

    def _answer_routed(self, peer_idx: int, mid: Any, why: str, *, origin: str,
                       cancel: bool = False) -> None:
        """Answer a routed call the peer did not, with -32001. The caller has already
        popped it from `_routed_timers`, so nothing else answers it. With `cancel`, the
        peer, which may still be working on it, is sent `notifications/cancelled`."""
        peer_name = self.peers[peer_idx].name if 0 <= peer_idx < len(self.peers) else "?"
        sys.stderr.write(f"[terse-multiproxy] peer {peer_name!r} {why} (routed call id="
                         f"{_short(mid)}); replying with an error\n")
        self._write_client(json.dumps(
            {"jsonrpc": "2.0", "id": mid, "error": {
                "code": -32001,
                "message": f"terse-multiproxy: peer {peer_name!r} {why}"}},
            separators=(",", ":"), ensure_ascii=False), origin=origin)
        if cancel:
            self._write_peer(peer_idx, json.dumps(
                {"jsonrpc": "2.0", "method": "notifications/cancelled",
                 "params": {"requestId": mid, "reason": f"terse-multiproxy: {why}"}},
                separators=(",", ":"), ensure_ascii=False), origin)

    def _finish_broadcast(self, seq: int) -> None:
        with self._pending_lock:
            pb = self._pending.pop(seq, None)
            if pb is None or pb.done:
                return
            pb.done = True
            if pb.timer is not None:
                pb.timer.cancel()
            if self._active_seq.get(pb.client_id) == seq:
                self._active_seq.pop(pb.client_id, None)
            # `_local_id_map` entries for this seq are deliberately left in place (see
            # __init__/_maybe_collect) — they're bounded by eviction, not popped here,
            # so a reply that arrives after this point still resolves to "seq not in
            # _pending" and is safely swallowed instead of leaking to the client.

        if pb.on_done is not None:
            # Fail-open: this runs on a peer's reader thread (or a Timer), and the snapshot
            # is an optimization — a bug in it must not kill that peer's output stream.
            try:
                pb.on_done(pb)
            except Exception as exc:  # noqa: BLE001
                sys.stderr.write(f"[terse-multiproxy] snapshot bookkeeping failed: {exc}\n")
            return
        body = self._merge_broadcast(pb)
        self._write_client(json.dumps(
            {"jsonrpc": "2.0", "id": pb.client_id, **body},
            separators=(",", ":"), ensure_ascii=False), origin="router_broadcast")
        # After the reply, so the client never waits on a snapshot write.
        if pb.kind in _SNAPSHOT_KINDS and self.snapshot is not None:
            try:
                self._record(pb)
                self._maybe_persist()
            except Exception as exc:  # noqa: BLE001 — same fail-open reasoning as above
                sys.stderr.write(f"[terse-multiproxy] snapshot bookkeeping failed: {exc}\n")

    # ---------- the snapshot (#270) ----------

    def _stored_pb(self, kind: str, per_peer: dict[str, dict],
                   seq: int) -> _PendingBroadcast:
        """A finished broadcast rebuilt from stored replies, so a snapshot is answered by
        the SAME merge code as a live listing — naming, the retrieve tool, the primer mode
        and the routing-table install all come from this process, never from the file."""
        return _PendingBroadcast(kind=kind, client_id=None, seq=seq, remaining=set(),
                                 parts={self.by_name[n]: p for n, p in per_peer.items()
                                        if n in self.by_name},
                                 done=True)

    def _by_peer(self, pb: _PendingBroadcast) -> dict[str, dict]:
        """A broadcast's replies as stored: peer name -> its result-or-error, in arrival
        order. The JSON-RPC id is dropped (it is a broadcast-local one)."""
        return {self.peers[i].name: {k: part[k] for k in ("result", "error") if k in part}
                for i, part in pb.parts.items()}

    def _stable_init_view(self, pb: _PendingBroadcast) -> dict:
        """`_init_view` of `pb` merged with its parts in CONFIG order instead of arrival
        order, so the served-vs-live comparison sees content changes only."""
        ordered = _PendingBroadcast(kind=pb.kind, client_id=None, seq=pb.seq,
                                    remaining=set(), done=True,
                                    parts={i: pb.parts[i] for i in sorted(pb.parts)})
        return _init_view(self._merge_initialize(ordered))

    def _fast_initialize(self, msg: dict) -> bool:
        """Answer the client's `initialize` from the snapshot and start the peers' own
        handshake in the background. False (the caller broadcasts as before) when there is
        no usable snapshot.

        Also False when the client asks for a different `protocolVersion` than the one the
        snapshot's replies were negotiated for: the stored peer replies (and the
        protocolVersion `_merge_initialize` takes from them) answer THAT request, not this
        one. The blocking path then negotiates afresh and persists the new pairing.

        This path advertises `listChanged` for tools and for prompts/resources when the
        merged capabilities declare those surfaces. Stdio recovery also advertises tools
        and declared prompts changes on the cold path. A client may ignore an undeclared
        notification, so `_reconcile` sends only those this snapshot handshake advertised."""
        params = msg.get("params")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        with self._snap_lock:
            self._client_protocol = requested if isinstance(requested, str) else None
            snap = self._persisted
            same_protocol = (self._client_protocol is not None
                             and self._client_protocol == self._persisted_protocol)
        if snap is None or not same_protocol or not self.peers:
            return False
        with self._pending_lock:
            seq = self._broadcast_seq     # reserved — see _Warm
            self._broadcast_seq += 1
        warm = _Warm(seq=seq, parts=snap)
        with self._snap_lock:
            self._warm = warm             # a re-initialize supersedes any earlier session
        stored = self._stored_pb("initialize", snap["initialize"], seq)
        result = self._merge_initialize(stored)
        caps = result["capabilities"]
        warm.served_init = self._stable_init_view(stored)
        advertised = dict(caps)
        for surface in ("tools", "prompts", "resources"):
            cap = caps.get(surface)
            if surface == "tools" or isinstance(cap, dict):
                advertised[surface] = {**(cap if isinstance(cap, dict) else {}),
                                       "listChanged": True}
        result["capabilities"] = advertised
        warm.advertised = frozenset(
            note for kind, note in _SNAPSHOT_LISTS.items()
            if kind.split("/")[0] in advertised)
        # Reply BEFORE the peers are even written to. The client's next line (normally
        # `notifications/initialized`) is read by this same thread after we return, so it
        # still reaches every peer's queue behind the `initialize` below.
        self._write_client(json.dumps({"jsonrpc": "2.0", "id": msg.get("id"),
                                       "result": result},
                                      separators=(",", ":"), ensure_ascii=False),
                           origin="snapshot")
        try:
            self._broadcast(msg, "initialize", on_done=partial(self._warm_initialized, warm))
        except Exception as exc:  # noqa: BLE001 — answered above; never answer twice (#511)
            # The client already has its reply, so the catch-all must not send -32603 for
            # the same id. Leave the warm session: with its broadcast undone, list methods
            # are no longer served from a snapshot nothing will replace.
            with self._snap_lock:
                if self._warm is warm:
                    self._warm = None
            sys.stderr.write(f"[terse-multiproxy] background initialize failed: "
                             f"{type(exc).__name__}: {_clip(str(exc))}\n")
        return True

    def _serve_warm(self, msg: dict, kind: str) -> bool:
        """Answer a list method from the snapshot while its session is warm. False (the
        caller broadcasts) once the live lists have replaced it, or when the snapshot has
        no entry for `kind` — that one then waits on the peers, as it always did."""
        with self._snap_lock:
            warm = self._warm
        if warm is None or kind not in warm.parts:
            return False
        body = self._merge_broadcast(self._stored_pb(kind, warm.parts[kind], warm.seq))
        self._write_client(json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), **body},
                                      separators=(",", ":"), ensure_ascii=False),
                           origin="snapshot")
        return True

    def _client_initialized(self) -> None:
        with self._snap_lock:
            warm = self._warm
            if warm is None:
                return
            warm.client_ready = True
        self._maybe_refresh(warm)

    def _warm_initialized(self, warm: _Warm, pb: _PendingBroadcast) -> None:
        """Every peer answered (or timed out on) the background `initialize`. Recorded but
        not persisted: a snapshot is only written from a whole live set, in `_reconcile`."""
        self._record(pb)
        with self._snap_lock:
            warm.init_done = True
            warm.live_init = pb
        self._maybe_refresh(warm)

    def _maybe_refresh(self, warm: _Warm) -> None:
        """Once the peers are initialized and the client has said so, ask every peer for
        each list the snapshot answered, as the router's own background broadcasts."""
        with self._snap_lock:
            if (self._warm is not warm or warm.refreshing
                    or not (warm.init_done and warm.client_ready)):
                return
            warm.refreshing = True
            kinds = [k for k in _SNAPSHOT_LISTS if k in warm.parts]
            warm.outstanding = set(kinds)   # filled BEFORE the first broadcast can finish
        for kind in kinds:
            self._broadcast({"jsonrpc": "2.0", "id": "terse-refresh", "method": kind,
                             "params": {}}, kind,
                            on_done=partial(self._warm_refreshed, warm, kind))

    def _warm_refreshed(self, warm: _Warm, kind: str, pb: _PendingBroadcast) -> None:
        with self._snap_lock:
            warm.fresh[kind] = pb
            warm.outstanding.discard(kind)
            if warm.outstanding or self._warm is not warm:
                return
            self._warm = None   # from here on, list methods are broadcast as usual
        self._reconcile(warm)

    def _reconcile(self, warm: _Warm) -> None:
        """Install the live lists, persist them if complete and new, and tell the client
        about any list that differs from what the snapshot served — once per notification,
        and not at all when nothing changed (the common case: a stable fleet).

        Compared on the stored per-peer replies rather than on the merged lists: the merge
        is a function of those replies, so equal replies can only produce an equal list,
        and the comparison stays free of the merge's side effects. A peer that timed out
        makes its list differ, which is right: its tools are no longer routable.

        `initialize` is compared too, on what the client actually reads (`instructions`,
        `capabilities`), but it can only be REPORTED: MCP has no notification that
        re-sends `initialize`, so this session keeps the stale instructions (e.g. naming a
        peer's tools that the live peer no longer serves). The live replies were recorded
        by `_warm_initialized`, so `_maybe_persist` below corrects the NEXT session."""
        notes: list[str] = []
        for kind, note in _SNAPSHOT_LISTS.items():
            pb = warm.fresh.get(kind)
            if pb is None:
                continue
            self._merge_broadcast(pb)    # installs the live table: its seq > warm.seq
            if (self._by_peer(pb) != warm.parts.get(kind) and note in warm.advertised
                    and note not in notes):
                notes.append(note)
            self._record(pb)
        live_init = warm.live_init
        if live_init is not None and not live_init.remaining \
                and self._stable_init_view(live_init) != warm.served_init:
            sys.stderr.write("[terse-multiproxy] the live initialize differs from the "
                             "snapshot this session was answered from (instructions or "
                             "capabilities); it cannot be re-sent mid-session, so the "
                             "snapshot is updated for the next one\n")
        self._maybe_persist()
        for note in notes:
            self._write_client(json.dumps({"jsonrpc": "2.0", "method": note},
                                          separators=(",", ":")), origin="reconcile")

    def _record(self, pb: _PendingBroadcast) -> None:
        """Keep a COMPLETE broadcast's replies as this process's live view of `pb.kind`.
        A broadcast that finished on its timeout (some peer still in `remaining`) is not
        recorded: persisting it would serve that peer as tool-less next session."""
        if self.snapshot is None or pb.kind not in _SNAPSHOT_KINDS or pb.remaining:
            return
        live = self._by_peer(pb)
        with self._snap_lock:
            self._live_parts[pb.kind] = live

    def _maybe_persist(self) -> None:
        """Write the snapshot when this process has a live `initialize` and `tools/list`
        and they (or any other recorded list) differ from what is on disk. Kinds this
        session never asked for are carried over from the previous snapshot — same
        fingerprint, same peers. Never while a session is still warm: its live view is
        only complete at `_reconcile`."""
        if self.snapshot is None:
            return
        with self._snap_lock:
            live, protocol = self._live_parts, self._client_protocol
            if (self._warm is not None or protocol is None
                    or "initialize" not in live or "tools/list" not in live):
                return
            # Kinds are carried over only from a snapshot for the SAME client protocol.
            same = protocol == self._persisted_protocol
            merged = {**((self._persisted or {}) if same else {}), **live}
            if same and merged == self._persisted:
                return
            self._persisted, self._persisted_protocol = merged, protocol
            # Under the lock so two finishing broadcasts cannot write out of order.
            self.snapshot.save(merged, protocol)

    def end_warm(self) -> None:
        """Drop the warm session at client EOF, BEFORE the shutdown drains: nothing is owed
        to a departed client, so the background initialize must not go on to start a live
        refresh against peers that are about to be closed."""
        with self._snap_lock:
            self._warm = None

    # ---------- broadcast merges ----------

    def _merge_broadcast(self, pb: _PendingBroadcast) -> dict:
        """Turn a finished broadcast's collected peer parts into the JSON-RPC reply BODY
        — a `{"result": ...}` for the aggregate methods, or `{"result"|"error": ...}`
        for a scatter-gather one (first success wins; if every peer errored, the first
        error is surfaced). Returned as the reply's result-or-error half so
        `_finish_broadcast` can splice in the client id and jsonrpc envelope."""
        kind = pb.kind
        if kind == "initialize":
            return {"result": self._merge_initialize(pb)}
        if kind == "tools/list":
            return {"result": self._merge_tools_list(pb)}
        if kind == "prompts/list":
            return {"result": self._merge_prompts_list(pb)}
        if kind == "resources/list":
            return {"result": self._merge_list(pb, "resources")}
        if kind == "resources/templates/list":
            return {"result": self._merge_list(pb, "resourceTemplates")}
        if kind == "ping":
            return {"result": {}}  # MCP ping's result is an empty object
        return self._scatter_first_success(pb)  # _SCATTER_METHODS

    def _collect_named(self, pb: _PendingBroadcast, key: str) -> list[tuple[int, dict]]:
        """Every peer's `result[key]` entries that have a string `name`, paired with the
        index of the peer that owns them, in config order. Pass 1 of the collision-only
        naming used for both tools and prompts.

        A peer that errored, timed out, or replied with an unusable shape
        contributes nothing. Callers pass a merge-only view that also includes last
        listed names for known-dead peers that can still restart (#610). Those names
        are both advertised and routed; no names survive outside the listing view.
        `_silent_peers` diagnoses the same view without affecting routing.
        """
        out: list[tuple[int, dict]] = []
        for i in range(len(self.peers)):
            result = pb.parts.get(i, {}).get("result")
            items = result.get(key) if isinstance(result, dict) else None
            if not isinstance(items, list):
                continue  # errored, never answered, or replied oddly — nothing to expose
            for it in items:
                if isinstance(it, dict) and isinstance(it.get("name"), str):
                    out.append((i, it))
        return out

    def _silent_peers(self, pb: _PendingBroadcast,
                      key: str) -> tuple[tuple[str, str], ...]:
        """(peer name, why) for every configured peer that contributed no `key` entries.

        terse#178's closing advice is explicit: *decide the semantics of "the peer did not
        answer" up front — an explicit JSON-RPC error, an empty list, a malformed result and
        a true timeout are four different things, and conflating any of them is where round
        3's defect came from.* So they are four values here, distinguished at the one place
        that can still see the reply, and never collapsed to a boolean:

          no reply   absent from `pb.parts` — the peer timed out or exited without
                     restartable retained names. Already reported on stderr.
          error      answered, with a JSON-RPC error. A live peer refusing the method is a
                     different operational problem from a dead one.
          empty      answered with a well-formed EMPTY list. Not a fault at all — a peer is
                     allowed to export nothing — so it is reported without a warning.
          malformed  answered with something that is not a list under `result[key]`.

        Callers pass the same merge-only view as `_collect_named`: a dead peer's
        retained names count as contributions while it can restart. This is diagnosis,
        not routing. A peer named here is absent from the advertised named entries; the
        point is to say WHY, where today a `-32601` says only "unknown tool" and reads as
        "no such tool ever" for a tool whose peer is alive and merely was slow.
        """
        out: list[tuple[str, str]] = []
        for i in range(len(self.peers)):
            part = pb.parts.get(i)
            if part is None:
                why = "no reply"
            elif "error" in part:
                why = "error"
            else:
                result = part.get("result")
                items = result.get(key) if isinstance(result, dict) else None
                if not isinstance(items, list):
                    why = "malformed"
                elif not any(isinstance(it, dict) and isinstance(it.get("name"), str)
                             for it in items):
                    # Also covers a non-empty list of unusable entries: from the client's
                    # side that is indistinguishable from exporting nothing, and calling it
                    # `malformed` would accuse a peer that answered perfectly well.
                    why = "empty"
                else:
                    continue
            out.append((self.peers[i].name, why))
        return tuple(out)

    def _expose_names(self, owned: list[tuple[int, dict]],
                      reserved: tuple[str, ...] = ()
                      ) -> tuple[list[dict], dict, set[str]]:
        """Name each entry for the client and build its routing table (#168).

        A bare name claimed by exactly ONE peer is exposed VERBATIM; only a name two or
        more peers both export is qualified as `{peer}__{bare}`. Unconditional prefixing
        was multiproxy's sole unshippable defect — it renamed every tool, so a client
        allowlist written against the unwrapped servers stopped matching — while the
        collision it defends against is empty on a real fleet.

        `reserved` names are pre-claimed by the router itself, so a peer exporting one is
        forced to qualify rather than shadowing it.

        A collision seen ONCE stays qualified, even on later listings the rival peer
        missed (terse#178). Naming was previously computed from one listing alone, so if
        `gh` and `kb` both exported `search` and `kb` missed a broadcast, gh's copy was
        exposed bare as `search` that listing and re-qualified to `gh__search` the next —
        a client caching either name got a -32601 for the other. `reserved` now also
        carries the caller's contested-name ratchet, which is what makes the name stable
        across the gap.

        REMAINING LIMITATION — the ratchet can only fire once a contest has been WITNESSED,
        so it closes one ordering and not the other:

          - `kb` answers, then goes silent  -> CLOSED. `search` is already ratcheted, so it
            stays `gh__search` across the gap.
          - `kb` silent on the FIRST listing, then returns -> STILL FLIPS. Nothing had
            contested `search` yet, so that listing exposes it bare, and the listing where
            `kb` returns re-qualifies it. A client that cached the bare name gets a -32601,
            and #226's diagnosis cannot explain that one: on the listing where the rival
            RETURNS, no peer is silent, so the error names nobody.

        Closing the second ordering needs knowledge of what a peer exports BEFORE it has
        ever answered, which the router has no source for — the only candidates are
        carrying routes forward (withdrawn, below) or unconditional prefixing (#168's
        defect). Pinned by
        `test_a_rival_silent_on_the_first_listing_still_flips_the_name`, so the gap is
        executable rather than a claim in prose.

        What is deliberately NOT done is carrying ROUTES forward from peers that did not
        answer — tried and withdrawn (terse#178) after it turned every listing into a
        read-modify-write over shared state and produced 11 defects across 3 review
        rounds. The ratchet is names only; see `Router.__init__` for why that distinction
        is what makes it safe.

        **Every entry's qualified form is reserved too, unconditionally.** Without that, a
        peer exporting a tool named literally `{otherpeer}__{tool}` is exposed verbatim
        (its own bare name collides with nothing) and lands on the exact name a
        genuinely-collided peer was qualified to — advertising a DUPLICATE name and
        hijacking the other peer's calls. Reserving only the *collided* entries' qualified
        forms was not enough: that made the reservation a single forward pass over config
        order, so a depth-2 shadow chain (`x`, `a__x`, `c__a__x`) still produced a
        duplicate when the peers happened to be ordered one way and not the other.
        Reserving all of them is order-independent and needs no fixpoint.

        Returns `(renamed_entries, {exposed: (peer_idx, bare)}, contested_bare_names)`.
        The caller commits the third element to the ratchet for its own surface — this
        function stays free of that state so it remains a pure function of its inputs and
        can be tested one listing at a time. At the fixpoint no two
        exposed names can be equal unless a peer listed the SAME name twice — a
        bare-vs-bare clash qualifies both, a bare-vs-qualified clash contests the bare one
        into qualifying, and two equal qualified forms require equal (peer, name) pairs,
        which peer-name uniqueness (`load_multi_config`) reduces to that one case.
        Qualification cannot disambiguate it; it is not silently dropped — last writer wins in the table, matching
        the merged list's own order, and the warning is UNCONDITIONAL, not --debug-gated,
        for the same reason the peer-0 fallback notice is: a silently unaddressable tool
        is exactly the kind of gap this module promises not to hide.
        """
        # A name is CONTESTED when something other than this entry would put that exact
        # string on the wire: another entry sharing the bare name, a `reserved` name, or
        # another entry whose QUALIFIED form lands on it. The third clause is recursive —
        # qualifying an entry changes what it emits, which can contest a further name —
        # so this is a monotone fixpoint, not a count. Three rounds of review each broke a
        # one-pass approximation of it: a forward-only reservation missed depth-2 chains,
        # reserving every qualified form renamed a peer's own sibling, and excluding the
        # entry's own peer let a genuinely-emitted qualified form shadow that same peer's
        # verbatim tool. The fixpoint has none of those edges because it asks the only
        # question that matters — is this exact string emitted by anyone else?
        #
        # Terminates: each round only ever ADDS to `qualified`, bounded by len(owned).
        bares = [it["name"] for _, it in owned]
        quals = [f"{self.peers[idx].name}{PREFIX_SEP}{it['name']}" for idx, it in owned]
        base = dict.fromkeys(reserved, 1)
        for b in bares:
            base[b] = base.get(b, 0) + 1
        qualified = [base[b] > 1 for b in bares]

        # The ratchet's input: bare names two or more DISTINCT peers both export in THIS
        # listing. Three deliberate exclusions, each of which would break something:
        #
        #  - a name qualified only because it is in `reserved` is NOT a contest. Counting it
        #    would make the ratchet self-feeding — every reserved-qualified name would enter
        #    the set, come back as `reserved` next listing, and re-qualify itself forever,
        #    ending at the unconditional prefixing #168 removed as multiproxy's one
        #    unshippable defect.
        #  - "distinct peers", not a count of `bares`, so ONE peer listing the same name
        #    twice (a broken peer — see `test_an_unresolvable_duplicate_warns_without_debug`)
        #    cannot permanently poison that name. Qualification can't disambiguate that case
        #    anyway; the duplicate is dropped, not renamed.
        #  - the fixpoint's DERIVED qualifications are not fed in either, and do not need to
        #    be: re-qualifying the bare collision on a later listing re-emits the same
        #    qualified form, which drives the same fixpoint to the same derived result. The
        #    depth-2 chain (`x`, `a__x`, `c__a__x`) stays stable from the bare seed alone.
        by_bare: dict[str, set[int]] = {}
        for (idx, _), b in zip(owned, bares, strict=True):
            by_bare.setdefault(b, set()).add(idx)
        contested = {b for b, idxs in by_bare.items() if len(idxs) > 1}
        while True:
            emitted = {q for q, isq in zip(quals, qualified, strict=True) if isq}
            newly = [i for i, b in enumerate(bares) if not qualified[i] and b in emitted]
            if not newly:
                break
            for i in newly:
                qualified[i] = True

        entries: list[dict] = []
        route: dict[str, tuple[int, str]] = {}
        for i, (idx, it) in enumerate(owned):
            exposed = quals[i] if qualified[i] else bares[i]
            if exposed in route:
                # DROP the shadowed entry rather than advertising the name twice. A
                # duplicate tool name is an MCP protocol violation, and a client that
                # rejects the listing over it loses EVERY tool from EVERY peer — a blast
                # radius wildly out of proportion to one unaddressable tool. First writer
                # wins, so which survivor is kept is config order, not arrival order.
                sys.stderr.write(
                    f"[terse-multiproxy] name collision on {exposed!r}: peer "
                    f"{self.peers[route[exposed][0]].name!r} keeps it; "
                    f"{self.peers[idx].name!r}'s copy is DROPPED from tools/list "
                    f"(a duplicate name would invalidate the whole listing)\n")
                continue
            entries.append({**it, "name": exposed})
            route[exposed] = (idx, bares[i])
        return entries, route, contested

    def _retained_listing(self, pb: _PendingBroadcast, key: str) -> _PendingBroadcast:
        """Include last advertised names for dead stdio peers in the merge only.

        Bare-name calls must still reach recovery. Live timeouts/errors/empty lists
        never retain names, and snapshots still require real, complete replies.
        """
        with self._route_lock:
            listed = self._listed_tools if key == "tools" else self._listed_prompts
            retained = {i: {"result": {key: listed[i]}}
                        for i in pb.exited if i not in pb.parts and i in listed
                        and self._can_restart(i)}
        return replace(pb, parts={**retained, **pb.parts})

    def _merge_tools_list(self, pb: _PendingBroadcast) -> dict:
        """Concat every peer's tools under collision-only `{peer}__` prefixes (#168 —
        see `_expose_names`); append the single unprefixed `RETRIEVE_TOOL_DEF` exactly
        once (never per-peer — each peer's own `Interceptor._inject_retrieve_tool` is
        bypassed here since the peer-local-id reply never reaches `transform_response`),
        and only if some peer's policy actually enables drop-to-retrieve, matching
        single-peer behavior.

        `RETRIEVE_TOOL` is reserved unconditionally, not just when `has_drop` — a peer
        exporting that name must be qualified either way, since whether the router also
        advertises its own retrieve is a policy detail the client can't see."""
        listing = self._retained_listing(pb, "tools")
        with self._contested_lock:
            sticky = tuple(self._contested_tools)
        tools, table, contested = self._expose_names(
            self._collect_named(listing, "tools"),
            reserved=(lossy_mod.RETRIEVE_TOOL, *sticky))
        # Committed OUTSIDE the seq guard below, deliberately: a contested-name fact is not
        # falsified by its listing being superseded. If two peers really did both export
        # `search`, that stays true whether or not this listing's TABLE was the one
        # installed. Gating it on `pb.seq` would drop information for no safety gain, and
        # would put route-shaped reasoning next to a variable whose misuse is exactly how
        # #178's round-3 defect (a stale install resurrecting a dropped tool) happened.
        if contested:
            with self._contested_lock:
                self._contested_tools |= contested
        silent = self._silent_peers(listing, "tools")
        with self._route_lock:
            if pb.seq >= self._tool_state[0]:
                self._tool_state = (pb.seq, table, silent)
                self._tool_entries = list(tools)   # COPY — see __init__
                self._listed_tools = {
                    i: part["result"]["tools"] for i, part in listing.parts.items()
                    if isinstance(part.get("result"), dict)
                    and isinstance(part["result"].get("tools"), list)}
                # Warn only for the reasons nothing else warns about. A `no reply` peer was
                # already named by `_timeout_broadcast`, or by `peer_exited` when it died
                # (a broadcast completes on arrival, on timeout, or once every outstanding
                # peer has exited, so those are the only ways to be absent), and `empty` is a peer
                # exercising its right to export nothing. Warning inside the seq guard, not
                # before it, so a listing refused as stale does not report peers that are
                # missing from a table which was never installed.
                notable = [(n, w) for n, w in silent if w in ("error", "malformed")]
                if notable:
                    sys.stderr.write(
                        "[terse-multiproxy] tools/list: "
                        + ", ".join(f"{n!r} ({w})" for n, w in notable)
                        + " contributed no tools — their tools are absent from this "
                          "listing and not routable until the next one\n")
            else:
                # Refused as stale — but this client is still owed a reply, and answering
                # from THIS listing would advertise names the installed table does not
                # hold (a tools/call on one would be -32601 straight after being told it
                # exists). Answer with what is actually routable instead.
                tools = list(self._tool_entries)
        if self.has_drop:
            tools.append(RETRIEVE_TOOL_DEF)
        return {"tools": tools}

    def _merge_initialize(self, pb: _PendingBroadcast) -> dict:
        """`protocolVersion` = the first-arriving peer's (documented; peers are expected
        to agree in practice). `capabilities` = a shallow dict-union (last-peer-wins on a
        key clash — no ordering guarantee stronger than "arrival order", documented).
        `serverInfo` names US, not any one peer (merging N identities into one isn't
        meaningful). `instructions` = each peer's own non-empty instructions (skipping one that
        already carries the primer, so a peer that is ITSELF a terse proxy doesn't duplicate
        it) -- preceded by ONE union primer (#168) only on the eager path; with a
        `primer_latch` the primer attaches lazily to a result instead (#212)."""
        protocol_version: str | None = None
        capabilities: dict = {}
        restartable_prompts = False
        instructions_parts: list[str] = []
        # Iterate pb.parts in ITS OWN (insertion) order, not range(len(self.peers))
        # (fixed config order) — pb.parts[peer_idx] = msg is only ever written under
        # _pending_lock as each reply genuinely lands (see _maybe_collect), so its
        # insertion order IS true arrival order, matching this method's own
        # "first-arriving"/"arrival order" contract below.
        for idx, part in pb.parts.items():
            result = part.get("result")
            if not isinstance(result, dict):
                continue
            if protocol_version is None and isinstance(result.get("protocolVersion"), str):
                protocol_version = result["protocolVersion"]
            caps = result.get("capabilities")
            if isinstance(caps, dict):
                capabilities.update(caps)
                peer = self.peers[idx]
                if (isinstance(caps.get("prompts"), dict)
                        and isinstance(peer.transport, StdioTransport) and peer.spec is not None):
                    restartable_prompts = True
            instr = result.get("instructions")
            if isinstance(instr, str) and instr.strip() and PRIMER_HEAD not in instr:
                instructions_parts.append(instr)
        if protocol_version is None:
            protocol_version = "2024-11-05"  # every peer errored/timed out — a safe fallback
        if any(isinstance(p.transport, StdioTransport) and p.spec is not None
               for p in self.peers):
            tools_cap = capabilities.get("tools")
            capabilities["tools"] = {**(tools_cap if isinstance(tools_cap, dict) else {}),
                                      "listChanged": True}
        if restartable_prompts:
            prompts_cap = capabilities.get("prompts")
            capabilities["prompts"] = {**(prompts_cap if isinstance(prompts_cap, dict) else {}),
                                        "listChanged": True}
        # ONE primer for the whole router, covering the UNION of what any peer can emit
        # (#168). Peers may carry different policies (`downstreams[].policy`), and a form
        # documented by none of them is a form the client will never see — but a form ANY
        # peer can emit must be documented, so the union is the only sound scope here.
        # Lazy router (#212): the union primer is NOT sent here -- the shared latch attaches
        # it to the first terse-marked result. Peers' own instructions still ride along.
        instructions = ("" if self.primer_latch is not None
                        else union_primer([(p.inter.policy, p.name) for p in self.peers]))
        if instructions_parts:
            instructions = ((instructions + "\n\n") if instructions else "") \
                + "\n\n".join(instructions_parts)
        from . import __version__
        merged = {
            "protocolVersion": protocol_version,
            "capabilities": capabilities,
            "serverInfo": {"name": "terse", "version": __version__},
        }
        # OMIT the key rather than advertise `"instructions": ""` when no peer can emit a
        # terse form and none supplied its own — empty-string and absent are a real
        # distinction to a client that renders an instructions block, and the single-proxy
        # path (`_augment_initialize`) already forwards unchanged in that case.
        if instructions:
            merged["instructions"] = instructions
        return merged

    def _merge_prompts_list(self, pb: _PendingBroadcast) -> dict:
        """Concat every peer's prompts under the same collision-only naming as tools —
        the prompts analogue of `_merge_tools_list` (a prompt is invoked by `prompts/get`
        name, so the routing table lets `_route_prompt_get` reach the owning peer exactly
        like a tools/call). Naming MUST match the tools rule: two surfaces that disagree
        about when a name is qualified would be a client-visible inconsistency, not an
        optimization. Pagination cursors are dropped, same as tools/list.

        Prompt names share no namespace with `RETRIEVE_TOOL`, so the only thing reserved
        here is this surface's own contested-name ratchet — kept in a SEPARATE set from
        the tools one for the same reason: the two namespaces are disjoint, and a name
        contested among prompts must not force a same-named tool to qualify."""
        listing = self._retained_listing(pb, "prompts")
        with self._contested_lock:
            sticky = tuple(self._contested_prompts)
        prompts, table, contested = self._expose_names(
            self._collect_named(listing, "prompts"), reserved=sticky)
        if contested:
            with self._contested_lock:
                self._contested_prompts |= contested
        with self._route_lock:
            if pb.seq >= self._prompt_state[0]:
                # Third element is always `()` here, deliberately. Prompts keep the same
                # tuple SHAPE as tools so the two cannot drift into different unpackings,
                # but carry no diagnosis: most MCP servers answer `prompts/list` with
                # -32601 (see `_route_prompt_get`), so "this peer contributed no prompts"
                # is the norm rather than a signal, and reporting it would train a reader
                # to ignore the line that matters on the tools side.
                self._prompt_state = (pb.seq, table, ())
                self._prompt_entries = list(prompts)   # COPY — see __init__
                self._listed_prompts = {
                    i: part["result"]["prompts"] for i, part in listing.parts.items()
                    if isinstance(part.get("result"), dict)
                    and isinstance(part["result"].get("prompts"), list)}
            else:
                prompts = list(self._prompt_entries)   # see _merge_tools_list
        return {"prompts": prompts}

    def _merge_list(self, pb: _PendingBroadcast, key: str) -> dict:
        """Concat every peer's list under `key` (`resources` / `resourceTemplates`).
        Unlike tools/prompts these are NOT prefixed: a resource is addressed by its own
        `uri`, which has scheme structure a `{peer}__` prefix would corrupt — so
        `resources/read` is fanned out scatter-gather (see `_scatter_first_success`)
        rather than routed by prefix. Pagination cursors are dropped, same as
        tools/list; a config-index iteration order keeps merged output deterministic."""
        items: list[dict] = []
        for i in range(len(self.peers)):
            result = pb.parts.get(i, {}).get("result")
            peer_items = result.get(key) if isinstance(result, dict) else None
            if isinstance(peer_items, list):
                items.extend(it for it in peer_items if isinstance(it, dict))
        return {key: items}

    def _scatter_first_success(self, pb: _PendingBroadcast) -> dict:
        """Resolve a scatter-gathered method (`resources/read` & friends): return the
        first peer reply carrying a `result` (in arrival order — `pb.parts` is insertion-
        ordered by real arrival, see `_merge_initialize`), forwarded verbatim. A peer
        that doesn't own the `uri` answers with an `error`, which is discarded; only if
        EVERY peer errored (or none answered) is an error surfaced — the first peer's
        error if there is one, else a synthesized timeout-style error."""
        for part in pb.parts.values():
            if isinstance(part, dict) and "result" in part:
                return {"result": part["result"]}
        for part in pb.parts.values():
            if isinstance(part, dict) and isinstance(part.get("error"), dict):
                return {"error": part["error"]}
        return {"error": {
            "code": -32001,
            "message": f"terse-multiproxy: no peer answered {pb.kind!r}"}}


def _build_peers(specs: list[DownstreamSpec], default_policy: policy_mod.Policy, *,
                 debug: bool, capture: Callable[[str, str], None] | None,
                 audit: Callable[[dict], None] | None,
                 store: OrderedDict[str, Any], store_lock: Lock,
                 dropped_bytes: list[int],
                 origins: dict[str, tuple[str, str, str, int | None]] | None = None,
                 retrieve_hits: dict[tuple[str, str], int] | None = None,
                 diff_override: bool | None = None,
                 diff_keyframe_override: int | None = None,
                 join_blocks_override: bool | None = None,
                 stats_log: str | None = None,
                 primer_latch: PrimerLatch | None = None,
                 primer_label: str | None = None) -> list[Peer]:
    """Build every `Peer`: its own `Transport` (stdio or HTTP, via `build_transport`)
    and its own `Interceptor` (per-peer diff/compress state, but the drop store —
    including its byte-eviction counter — is injected shared). Raises on a bad spec —
    OSError if a stdio peer can't be launched, ValueError if a peer's own policy file
    is malformed — and closes whatever peers WERE already built (their live
    children/connections) before re-raising, so a bad Nth peer doesn't orphan an
    earlier peer's already-launched child. Catches Exception broadly (not just
    OSError) since policy loading can fail for reasons unrelated to process launch.

    `diff_override`/`diff_keyframe_override` are applied to EVERY peer's policy, not
    just `default_policy`-derived ones — otherwise a peer with its own `policy_path`
    silently never sees the CLI's `--diff`/`--no-diff` (None = no CLI flag, leave
    each peer's own policy value alone), unlike a peer using the default."""
    peers: list[Peer] = []
    try:
        for spec in specs:
            pol = (policy_mod.load_policy(spec.policy_path) if spec.policy_path
                  else default_policy)
            if diff_override is not None:
                pol.diff = diff_override
            if diff_keyframe_override is not None:
                pol.diff_keyframe_interval = diff_keyframe_override
            if join_blocks_override is not None:
                pol.join_blocks = join_blocks_override
            # Per-peer stats writer so the ledger's `server` field is the peer's own
            # config name (the tool field is already peer-qualified; this keeps the
            # grouping key meaningful without parsing prefixes back out).
            # Stamped with the lazy router's label (#212): the per-row proof `primer_liability`
            # needs to bill this router once per session instead of per turn.
            stats = (build_stats_writer(stats_log, spec.name,
                                        router=primer_label if primer_latch is not None
                                        else None)
                     if stats_log is not None else None)
            stats_retrieve = (build_retrieve_writer(stats_log, spec.name)
                              if stats_log is not None else None)
            # lazy_primer=False: a peer never primes on its OWN -- that would attach one
            # primer per peer on top of the router's (#168). With `primer_latch` (#212) the
            # peer attaches the router's ONE union primer through the shared latch; without
            # it the router primes eagerly in `_merge_initialize`.
            #
            # The primer record is written under `primer_label` -- the ROUTER's label, never
            # this peer's. `_contested_labels` relies on a primer row under a PEER label
            # having been written by a standalone proxy answering to it (#396).
            stats_primer = (build_primer_writer(stats_log, primer_label)
                            if stats_log is not None and primer_latch is not None
                            and primer_label else None)
            inter = Interceptor(pol, debug=debug, capture=capture, audit=audit,
                                stats=stats, stats_retrieve=stats_retrieve,
                                stats_primer=stats_primer,
                                server_name=spec.name, store=store,
                                store_lock=store_lock, dropped_bytes=dropped_bytes,
                                origins=origins, retrieve_hits=retrieve_hits,
                                ledger_label=spec.name,
                                log_prefix="[terse-multiproxy]", lazy_primer=False,
                                shared_primer=primer_latch)
            transport = build_transport(spec.target, headers=spec.headers or None,
                                        env=spec.env, cwd=spec.cwd)
            peers.append(Peer(name=spec.name, transport=transport, inter=inter, spec=spec))
    except Exception:
        for peer in peers:
            peer.transport.close()
        raise
    return peers


def _peer_pid(peer: Peer) -> int | None:
    return _transport_pid(peer.transport)


def _peer_alive(peer: Peer) -> bool:
    proc = getattr(peer.transport, "proc", None)
    return proc is not None and proc.poll() is None


def _peer_reader(peer: Peer, cout: TextIO, transform: Callable[[str], Any], out_lock: Lock,
                 wire: WireTap | None, on_exit: Callable[[], None] | None = None) -> None:
    """One peer's server->client pump thread; with the wire log, taps both sides and
    records the peer's exit once its stdout reaches EOF (a crash mid-session included).
    `on_exit` runs last, however the pump ended (`Router.peer_exited`)."""
    try:
        _pump_peer(peer, cout, transform, out_lock, wire)
    finally:
        if on_exit is not None:
            on_exit()


def _pump_peer(peer: Peer, cout: TextIO, transform: Callable[[str], Any], out_lock: Lock,
               wire: WireTap | None) -> None:
    if wire is None:
        pump(peer.transport.inbound(), cout, transform, lock=out_lock)
        return
    tap, stage, name = wire.tap, wire.stage, peer.name
    try:
        # client_out inherits the server_in decision this thread just made (wirelog.py).
        pump(peer.transport.inbound(), cout, transform, lock=out_lock,
             on_read=lambda raw: tap("server_in", raw, peer=name),
             on_write=lambda out: stage("client_out", out))
    finally:
        proc = getattr(peer.transport, "proc", None)
        code = None
        if proc is not None:
            try:
                code = proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        wire.event("peer_exit", peer=name, pid=_peer_pid(peer), exit_code=code)


def _detach_dead_stdout() -> None:
    """Point fd 1 at /dev/null once the client's pipe is gone, so the interpreter's exit
    flush of what `sys.stdout` still buffers cannot fail and turn exit 0 into 120 (#516;
    the remedy the `signal` docs give for SIGPIPE)."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        finally:
            os.close(devnull)
    except (OSError, ValueError):   # no real fd behind sys.stdout: nothing to protect
        pass


def run_multi_proxy(
    config_path: str,
    default_policy: policy_mod.Policy,
    *,
    debug: bool = False,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    capture_dir: str | None = None,
    debug_log: str | None = None,
    broadcast_timeout: float = BROADCAST_TIMEOUT,
    routed_timeout: float | None = ROUTED_TIMEOUT,
    diff_override: bool | None = None,
    diff_keyframe_override: int | None = None,
    join_blocks_override: bool | None = None,
    stats_log: str | None = None,
    primer_mode: str = PRIMER_ALWAYS,
    wire_log: str | None = None,
    policy_path: str | None = None,
) -> int:
    """Load `config_path`, build one `Peer` per downstream (own `Transport` + own
    `Interceptor`, all sharing one drop store), spawn one `pump()` reader thread per
    peer (server->client) plus run the client->server fan-out loop on this thread, and
    block until the client's stdin hits EOF. `broadcast_timeout` overrides
    `BROADCAST_TIMEOUT` — a test-only knob so a dead-peer test doesn't need to wait out
    the real 30s default. `routed_timeout` caps a routed tools/call or prompts/get
    (`--routed-timeout`; None, the default, waits for the reply or the peer's exit).
    `diff_override`/`diff_keyframe_override` mirror cli.py's
    single-peer `--diff`/`--no-diff`/`--diff-keyframe-interval` CLI flags — applied to
    EVERY peer's policy in `_build_peers`, including one loaded from its own
    `policy_path`, so the flag is proxy-wide (not silently skipped for a peer with a
    custom policy); None means no flag was given and each policy keeps its own value.

    Return code: 2 for a bad/missing config (mirrors `run_proxy`'s `stdio_transport_error`
    path), 127 if a stdio peer can't be launched (mirrors `run_proxy`'s OSError path), 0
    once the client disconnects cleanly. There is no single child exit code to propagate
    (there are N children) — 0 means "the client's stdin hit EOF and every peer was
    closed", same meaning `run_proxy` gives an HTTP downstream today. A client whose stdout
    pipe died also ends with 0: that is how a client disconnects, not a proxy failure,
    and `_detach_dead_stdout` keeps the interpreter's exit flush from overriding it."""
    cin = stdin or sys.stdin
    cout = stdout or sys.stdout

    try:
        specs = load_multi_config(config_path)
    except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError subclass
        sys.stderr.write(f"[terse-multiproxy] {exc}\n")
        return 2

    # ONE session id across every peer: the peers share a corpus dir, and each peer's
    # `server` already disambiguates them — a per-peer id would only make the same run look
    # like N runs to a tune-time reader.
    conn = _new_session_id()
    capture, audit = _build_capture_and_audit(capture_dir, debug_log, conn)

    store: OrderedDict[str, Any] = OrderedDict()
    store_lock = Lock()
    dropped_bytes: list[int] = [0]
    # Shared for the same reason `store` is: any peer's Interceptor may answer a
    # terse.retrieve for a handle another peer dropped, and a private map would lose the
    # attribution exactly on the fleet shape that has a lossy-by-default rule (#251).
    origins: dict[str, tuple[str, str, str, int | None]] = {}
    # Shared like `origins`: a retrieve answered by peers[0] must retract the dropping
    # peer's rule (#252).
    retrieve_hits: dict[tuple[str, str], int] = {}

    # ONE lazy primer for the whole router (#212), recorded under `router_ledger_label` --
    # never a peer's name. The router is launched `proxy --config <peers>` and does not know
    # its own config name; the peers file's resolved path is the identity the scan shares.
    # `--primer` (#325) is ONE mode for the whole router: it lives on the shared latch, so
    # every peer reads the same answer to "does this session owe a primer".
    try:
        primer_latch = PrimerLatch(mode=primer_mode)
    except ValueError as exc:
        sys.stderr.write(f"[terse-multiproxy] {exc}\n")
        return 2
    primer_label = router_ledger_label(config_path)

    try:
        peers = _build_peers(specs, default_policy, debug=debug, capture=capture,
                             audit=audit, store=store, store_lock=store_lock,
                             dropped_bytes=dropped_bytes, origins=origins,
                             retrieve_hits=retrieve_hits,
                             diff_override=diff_override,
                             diff_keyframe_override=diff_keyframe_override,
                             join_blocks_override=join_blocks_override,
                             stats_log=stats_log, primer_latch=primer_latch,
                             primer_label=primer_label)
    except OSError as exc:
        sys.stderr.write(f"[terse-multiproxy] failed to launch a downstream peer: {exc}\n")
        return 127
    except ValueError as exc:
        sys.stderr.write(f"[terse-multiproxy] bad downstream policy: {exc}\n")
        return 2

    wire = None
    if wire_log is not None:
        excluded = {p.name: glob for p in peers
                    if (glob := server_excluded(p.inter.policy, p.name)) is not None}
        wire = open_wire_tap(wire_log, conn, excluded_peers=excluded,
                             may_exclude=may_exclude(p.inter.policy for p in peers))
    if wire is not None:
        from . import __version__
        wire.event("start", version=__version__, mode="multi", policy=policy_path,
                   config=config_path, peers=[p.name for p in peers],
                   argv={"argc": len(peers)})
        for p in peers:
            wire.event("peer_start", peer=p.name, pid=_peer_pid(p))

    out_lock = Lock()
    launch_dir = snapshot_scope(specs)
    router = Router(peers, cout, out_lock, debug=debug, broadcast_timeout=broadcast_timeout,
                    routed_timeout=routed_timeout,
                    primer_latch=primer_latch,
                    on_session=(build_router_session_writer(stats_log, primer_label)
                                if stats_log is not None else None),
                    snapshot=RouterSnapshot(router_snapshot_path(config_path, launch_dir),
                                            peers_fingerprint(specs, launch_dir)),
                    wire=wire)

    sigterm_token = _install_sigterm_to_exit()

    try:
        for i in range(len(peers)):
            router.start_peer_reader(i)

        # Client->server is a dedicated loop, not a pump thread: fan-out from one source
        # to N destinations is a genuinely different shape than pump's 1:1 line-in/
        # line-out (see module docstring). Running it inline on THIS thread means
        # "block until client stdin EOF" falls out of the for-loop ending, for free.
        # A strict decoder raises on invalid UTF-8 inside the iterator itself, outside the
        # per-line containment below, and would end the session (#517).
        if hasattr(cin, "reconfigure"):
            cin.reconfigure(errors="surrogateescape")
        for raw in cin:
            if wire is not None:
                wire.tap("client_in", raw)
            line = raw.rstrip("\n")
            if not line:
                continue
            if not _encodable(line):
                if debug:
                    sys.stderr.write("[terse-multiproxy] client line dropped: not valid "
                                     "UTF-8\n")
                continue
            try:
                router.route_client_line(line)
            except Exception as exc:  # noqa: BLE001 — one line must never end the session
                sys.stderr.write(f"[terse-multiproxy] client line dropped: "
                                 f"{type(exc).__name__}: {_clip(str(exc))}\n")
            # A dead client stdout ends the session like EOF: nothing can be answered
            # again, and carrying on would only log one failure per remaining line.
            if router.client_gone:
                sys.stderr.write("[terse-multiproxy] client stdout is gone; ending the "
                                 "session\n")
                break

        # A client that disconnects the instant after e.g. `initialize` — before any
        # peer answered — must still get its merged reply; wait out any broadcast still
        # in flight (bounded by its own timeout) before tearing peers down. Same
        # reasoning for a still-in-flight routed tools/call.
        router.end_warm()
        if router.client_gone:
            router.cancel_timers()      # their replies could not be written (#516)
        else:
            router.drain_pending_broadcasts()
            router.drain_routed_calls()

        # Stop every peer's background sender BEFORE closing any transport below —
        # otherwise a sender thread could still be mid-write to a transport that's
        # about to be torn down.
        router.close_senders()

        # Client EOF: let each peer wind down like run_proxy's client_to_server finally
        # does for a single stdio downstream — transport.half_close() (Transport
        # method, shared with proxy.py — see transport.py) handles the stdio-vs-HTTP
        # distinction internally, so this loop needs no isinstance check on the
        # concrete transport type. Then join every reader thread so no peer output is
        # still in flight when this function returns.
        for peer in peers:
            peer.transport.half_close()
        for t in router._reader_threads:
            t.join(timeout=2.0)
        return 0
    finally:
        _ignore_sigterm(sigterm_token)
        # Idempotent defense-in-depth: if the try block raised before reaching the
        # normal close_senders()/transport-teardown sequence above, stop every sender
        # here too before closing transports. A repeat call is a harmless no-op: the
        # sender thread already exited on the first STOP, so this just re-queues one
        # nobody will read and joins an already-finished thread.
        router.close_senders()
        if wire is not None:    # before the reaper, so `stop` survives a quick kill (#528)
            _wire_teardown(wire, [p.name for p in peers if _peer_alive(p)])
        # Idempotent last-resort reaper for every peer (SIGTERM/SIGKILL escalation for a
        # stdio child that didn't exit on its own; a harmless repeat close for HTTP).
        for peer in peers:
            peer.transport.close()
        _restore_sigterm(sigterm_token)
        if router.client_gone and cout is sys.stdout:
            _detach_dead_stdout()
