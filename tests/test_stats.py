"""Savings ledger: payload-free records, rotation, aggregation, the stats report."""

from __future__ import annotations

import json

import pytest

from terse import stats as stats_mod
from terse.stats import (
    aggregate,
    append_stats,
    build_record,
    build_stats_report,
    build_stats_writer,
    build_version_section,
    canonical_tool,
    classify_decision,
    default_stats_log,
    load_stats,
    parse_window,
    server_label,
)
from terse.tokenize import count_cl100k

RAW = json.dumps({"result": [{"id": i, "status": "active"} for i in range(20)]}, indent=2)


# --- decision classification (text-sniff, no proxy state) ---

def test_classify_decision_covers_all_four_labels():
    assert classify_decision(RAW, RAW, passthrough=True) == "passthrough"
    assert classify_decision(RAW, RAW, passthrough=False) == "unchanged"
    assert classify_decision(RAW, '{"__terse_diff__":1,"shape":"rows"}',
                             passthrough=False) == "diff"
    assert classify_decision(RAW, '{"__terse_textdiff__":1,"ops":[]}',
                             passthrough=False) == "diff"
    assert classify_decision(RAW, '{"__terse_table__":1,"n":20}',
                             passthrough=False) == "compressed"


def test_classify_decision_diff_marker_only_counts_in_envelope_head():
    # A compressed payload that merely CONTAINS the marker string deep inside (e.g. a
    # tool result about terse itself) must not be misread as a diff.
    emitted = '{"__terse_table__":1,"rows":[["__terse_diff__"]]}'
    assert classify_decision(RAW, emitted, passthrough=False) == "compressed"


# --- record shape: the payload-free property ---

def test_build_record_stores_sizes_and_labels_never_content():
    rec = build_record("runecho-mcp", "structure", RAW, '{"__terse_table__":1}',
                       passthrough=False)
    assert rec["server"] == "runecho-mcp" and rec["tool"] == "structure"
    assert rec["decision"] == "compressed"
    assert rec["raw_chars"] == len(RAW) and rec["out_chars"] == len('{"__terse_table__":1}')
    assert isinstance(rec["ts"], int)
    # tokens are ints with tiktoken installed (the dev environment), or None without
    assert rec["raw_tokens"] is None or rec["raw_tokens"] > rec["out_tokens"] > 0
    # the property that makes always-on safe: no payload content in any value
    assert "active" not in json.dumps(rec)


def test_server_label_stdio_url_and_empty():
    assert server_label(["/home/x/.local/bin/runecho-mcp"]) == "runecho-mcp"
    assert server_label(["https://kb.example.com/mcp"]) == "kb.example.com"
    assert server_label([]) == "unknown"


def test_default_stats_log_honors_xdg_state_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert default_stats_log() == tmp_path / "terse" / "stats.jsonl"


# --- append/load: rotation, torn lines, the since filter ---

def test_append_and_load_roundtrip(tmp_path):
    log = tmp_path / "nested" / "stats.jsonl"       # parent created on demand
    for i in range(3):
        append_stats({"ts": 100 + i, "raw_chars": 10, "out_chars": 5}, log)
    recs = load_stats(log)
    assert [r["ts"] for r in recs] == [100, 101, 102]


def test_append_rotates_past_max_bytes_and_load_reads_both_generations(tmp_path):
    log = tmp_path / "stats.jsonl"
    rec = {"ts": 1, "raw_chars": 10, "out_chars": 5}
    append_stats(rec, log, max_bytes=1)             # write 1: creates the live file
    append_stats(rec, log, max_bytes=1)             # write 2: rotates, then appends
    assert (tmp_path / "stats.jsonl.1").exists()
    assert len(load_stats(log)) == 2                # .1 + live both loaded


def test_load_skips_torn_lines_and_filters_since(tmp_path):
    log = tmp_path / "stats.jsonl"
    append_stats({"ts": 100, "raw_chars": 1, "out_chars": 1}, log)
    with log.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 200, "raw_ch')            # a torn line from a crashed writer
    append_stats({"ts": 300, "raw_chars": 1, "out_chars": 1}, log)
    assert [r["ts"] for r in load_stats(log)] == [100, 300]
    assert [r["ts"] for r in load_stats(log, since_ts=200)] == [300]


def test_parse_window_units_and_rejects_garbage():
    assert parse_window("30m") == 1800
    assert parse_window("24h") == 86400
    assert parse_window("7d") == 7 * 86400
    for bad in ("", "7", "d7", "3 days", "-1d"):
        try:
            parse_window(bad)
        except ValueError:
            continue
        raise AssertionError(f"parse_window accepted {bad!r}")


# --- aggregation ---

def _rec(server="s", tool="t", decision="compressed", raw_t=100, out_t=40,
         raw_c=400, out_c=160, ts=1, diff_reason=None):
    rec = {"ts": ts, "server": server, "tool": tool, "decision": decision,
           "raw_chars": raw_c, "out_chars": out_c,
           "raw_tokens": raw_t, "out_tokens": out_t}
    if diff_reason is not None:
        rec["diff_reason"] = diff_reason
    return rec


def test_aggregate_totals_decisions_and_per_tool_rows():
    agg = aggregate([
        _rec(tool="a", decision="diff", raw_t=100, out_t=10),
        _rec(tool="a", decision="compressed", raw_t=100, out_t=50),
        _rec(tool="b", decision="unchanged", raw_t=10, out_t=10),
    ])
    assert agg["total"]["blocks"] == 3              # one ledger record per result BLOCK (#141)
    assert agg["total"]["raw_tokens"] == 210 and agg["total"]["out_tokens"] == 70
    assert agg["decisions"] == {"diff": 1, "compressed": 1, "unchanged": 1}
    rows = agg["tools"]
    assert rows[0]["tool"] == "a"                   # sorted by tokens saved, desc
    assert rows[0]["blocks"] == 2 and rows[0]["diffs"] == 1


def test_aggregate_keeps_untokenized_records_out_of_token_totals():
    # A record written without tiktoken must not blend char-sized zeros into the token
    # sums — it is counted separately so the report can show the gap explicitly.
    agg = aggregate([_rec(raw_t=100, out_t=40),
                     _rec(raw_t=None, out_t=None, raw_c=1000, out_c=100)])
    assert agg["total"]["raw_tokens"] == 100 and agg["total"]["out_tokens"] == 40
    assert agg["total"]["untokenized"] == 1
    assert agg["total"]["raw_chars"] == 1400        # chars always cover everything


def test_aggregate_ignores_non_ledger_records():
    assert aggregate([{"ts": 1, "something": "else"}])["total"]["blocks"] == 0


def test_aggregate_tallies_diff_reasons_and_tolerates_their_absence():
    # Phase 1: the diff_reason breakdown counts only records that carry the field, so a
    # ledger mixing old (no reason) and new records aggregates cleanly.
    agg = aggregate([
        _rec(diff_reason="emitted"),
        _rec(diff_reason="no_prior"),
        _rec(diff_reason="not_smaller_diff_args"),
        _rec(),  # older record, no diff_reason — must not become a phantom bucket
    ])
    assert agg["diff_reasons"] == {"emitted": 1, "no_prior": 1, "not_smaller_diff_args": 1}


def test_aggregate_diff_reasons_empty_when_no_record_has_one():
    assert aggregate([_rec(), _rec()])["diff_reasons"] == {}


# --- report rendering ---

def test_report_shows_savings_and_per_tool_rows():
    agg = aggregate([_rec(server="runecho", tool="structure", decision="diff",
                          raw_t=1000, out_t=100)])
    out = build_stats_report(agg, log_path="/x/stats.jsonl", window="7d")
    assert "last 7d" in out
    assert "1,000 -> 100" in out and "saved 900" in out and "90.0%" in out
    assert "runecho" in out and "structure" in out and "diff=1" in out


def test_report_shows_diff_reason_breakdown_when_present():
    agg = aggregate([_rec(decision="diff", diff_reason="emitted"),
                     _rec(decision="compressed", diff_reason="not_smaller_diff_args")])
    out = build_stats_report(agg, log_path="/x/stats.jsonl")
    assert "diff reasons:" in out
    assert "emitted=1" in out and "not_smaller_diff_args=1" in out


def test_report_omits_diff_reason_line_for_legacy_ledger():
    # A ledger of only pre-Phase-1 records has no reasons — the line must not appear.
    out = build_stats_report(aggregate([_rec()]), log_path="/x/stats.jsonl")
    assert "diff reasons:" not in out


def test_report_headline_and_table_count_blocks_not_results():
    # #141 pt2: one ledger record is emitted per result BLOCK, so the count is a block
    # count — label it `blocks`, not `results`, which read as call volume and moved with
    # join behaviour (a joined result -> 1, its per-block fallback -> N).
    agg = aggregate([_rec(tool="a"), _rec(tool="a")])
    out = build_stats_report(agg, log_path="/x")
    assert "blocks: 2" in out                       # honest headline
    assert "results:" not in out                    # the misleading label is gone
    header = next(line for line in out.splitlines() if "diff%" in line)
    assert "blocks" in header and "results" not in header


def test_report_empty_ledger_says_so():
    out = build_stats_report(aggregate([]), log_path="/x/stats.jsonl")
    assert "no results recorded" in out


def test_report_empty_window_points_at_the_window_not_at_nothing_ever():
    # A --since window that filters everything out isn't the same as an empty ledger:
    # the old message ("no results recorded") pointed at the wrong cause.
    out = build_stats_report(aggregate([]), log_path="/x", window="30m")
    assert "no results in the last 30m" in out
    assert "widen --since" in out
    assert "no results recorded" not in out


def test_report_all_untokenized_falls_back_to_chars_explicitly():
    agg = aggregate([_rec(raw_t=None, out_t=None, raw_c=1000, out_c=100)])
    out = build_stats_report(agg, log_path="/x")
    assert "tokens: unavailable" in out and "1,000 -> 100" in out


def test_report_per_tool_table_uses_chars_when_untokenized_not_all_zeros():
    # Without tiktoken at record time, the per-tool table used to render every token
    # column as 0 while the header honestly showed char savings — the most useful part
    # of the report went blank. It must mirror the header and fall back to chars.
    agg = aggregate([_rec(server="rune", tool="structure",
                          raw_t=None, out_t=None, raw_c=1000, out_c=100)])
    out = build_stats_report(agg, log_path="/x")
    assert "chr raw" in out and "chr out" in out  # table switched units, labeled
    assert "tok raw" not in out                    # no token column shown at all
    # the per-tool row carries real char numbers + a computed saving, not zeros
    table = out.splitlines()[-1]
    assert "structure" in table and "1,000" in table and "90.0%" in table


def test_report_shows_diff_hit_rate_per_tool():
    # The diff hit rate (diffs / blocks) is the metric the ledger exists for; a bare
    # count is meaningless without its denominator.
    agg = aggregate([_rec(tool="a", decision="diff"),
                     _rec(tool="a", decision="diff"),
                     _rec(tool="a", decision="compressed"),
                     _rec(tool="a", decision="compressed")])
    out = build_stats_report(agg, log_path="/x")
    assert "diff%" in out
    table = out.splitlines()[-1]
    assert table.split()[2] == "4" and table.split()[3] == "2"  # blocks, diffs
    assert "50%" in table                                       # 2 / 4 hit rate


# --- the proxy-side writer callback ---

def test_build_stats_writer_appends_a_record(tmp_path):
    log = tmp_path / "stats.jsonl"
    writer = build_stats_writer(log, "runecho-mcp")
    writer("structure", RAW, '{"__terse_table__":1}', False)
    recs = load_stats(log)
    assert len(recs) == 1
    assert recs[0]["server"] == "runecho-mcp" and recs[0]["decision"] == "compressed"


def test_build_stats_writer_propagates_failures(tmp_path, monkeypatch):
    # The writer owns I/O and nothing else: it must NOT swallow. Stats stays never
    # load-bearing, but the swallow-and-warn-once belongs to the single caller that has
    # the per-sink bookkeeping, proxy.Interceptor._warn_sink — catching here too made
    # that unconditional first-failure warning dead code (#131). Pinned end-to-end by
    # test_proxy.py::test_run_proxy_broken_stats_log_warns_without_debug.
    def boom(*_a, **_kw):
        raise OSError("disk full")
    monkeypatch.setattr(stats_mod, "append_stats", boom)
    writer = build_stats_writer(tmp_path / "s.jsonl", "s")
    with pytest.raises(OSError, match="disk full"):
        writer("tool", RAW, RAW, False)


def test_record_counts_an_untouched_structuredcontent_duplicate(tmp_path):
    # #128: terse leaves `structuredContent` alone, so it costs full price on BOTH sides.
    # Measured against a real client, a structuredContent-emitting tool showed a large
    # text-block reduction and ZERO reduction in what the model received; a ledger that
    # counted only the text block reported a saving that was never delivered.
    emitted = '{"__terse_table__":1}'
    dup = json.dumps({"rows": [{"id": i} for i in range(20)]}, separators=(",", ":"))
    plain = build_record("s", "records", RAW, emitted, False)
    withsc = build_record("s", "records", RAW, emitted, False, None, dup)
    assert plain["structured_chars"] == 0
    assert withsc["structured_chars"] == len(dup)
    # the duplicate lands on both sides, so it can never look like a saving
    assert withsc["raw_chars"] == plain["raw_chars"] + len(dup)
    assert withsc["out_chars"] == plain["out_chars"] + len(dup)
    # ...and it shrinks the reported saving toward the truth
    assert (1 - withsc["out_chars"] / withsc["raw_chars"]) < \
           (1 - plain["out_chars"] / plain["raw_chars"])
    # the decision still names what terse DID to the text block
    assert withsc["decision"] == plain["decision"] == "compressed"


def test_structured_duplicate_is_counted_once_per_result_not_per_block(tmp_path):
    # It is per-RESULT; attributing it to every block of a multi-block result would
    # inflate the very number this exists to make honest.
    log = tmp_path / "s.jsonl"
    writer = build_stats_writer(log, "s")
    writer("records", RAW, RAW, False, None, '{"a":1}')
    writer("records", RAW, RAW, False, None, None)
    recs = load_stats(log)
    assert [r["structured_chars"] for r in recs] == [len('{"a":1}'), 0]


def test_compressed_structured_charges_each_side_its_own_size():
    # #141: once the typed field is compressed the two sides DIFFER — the raw side must
    # carry the original, the emitted side the compressed form. The pre-#141 code charged
    # the compressed size to BOTH, understating the wire saving. Passing distinct raw/out
    # values is what a compressing proxy now does.
    original = json.dumps({"rows": [{"id": i} for i in range(20)]}, separators=(",", ":"))
    compressed = '{"__terse_table__":1,"n":20,"cols":["id"],"rows":[[0]]}'  # smaller, illustrative
    rec = build_record("s", "records", RAW, RAW, False, None, original, compressed)
    assert rec["structured_chars"] == len(original)          # raw side: full price
    assert rec["structured_out_chars"] == len(compressed)    # emitted side: compressed
    assert rec["raw_chars"] == len(RAW) + len(original)
    assert rec["out_chars"] == len(RAW) + len(compressed)
    # The token split mirrors the char split, so the structured field's own saving stays
    # recoverable on both axes.
    assert rec["structured_tokens"] == count_cl100k(original)
    assert rec["structured_out_tokens"] == count_cl100k(compressed)
    # The saving is real, not the wash the pre-fix double-charge produced.
    assert rec["out_chars"] < rec["raw_chars"]


def test_one_structured_value_still_lands_on_both_sides():
    # Backward-compat: a caller (or an older record) that passes a single `structured`
    # value — an UNTOUCHED typed field — must charge it identically to both sides, which
    # is exactly right when terse left the field alone.
    dup = '{"a":1}'
    rec = build_record("s", "records", RAW, RAW, False, None, dup)   # no structured_out
    assert rec["structured_chars"] == rec["structured_out_chars"] == len(dup)
    assert rec["raw_chars"] == rec["out_chars"]


# --- ledger identity + writer version -------------------------------------------------


def test_canonical_tool_strips_only_a_redundant_self_prefix():
    # The router qualifies a peer's tools with its own name, so ONE tool reaches the
    # ledger under two spellings depending on topology. Only the redundant one folds.
    assert canonical_tool("kb", "kb__kb.read.get") == "kb.read.get"
    assert canonical_tool("kb", "kb.read.get") == "kb.read.get"
    # A genuine CROSS-peer qualification must survive: the prefix is the only record of
    # which peer answered, so folding it would attribute gh's traffic to kb.
    assert canonical_tool("kb", "gh__search") == "gh__search"
    # Partial/near matches are not prefixes and must not be mangled.
    assert canonical_tool("kb", "kb_read") == "kb_read"
    assert canonical_tool("kbx", "kb__x") == "kb__x"


def test_canonical_tool_never_returns_an_empty_tool_name():
    # A tool named exactly `<server>__` would canonicalize to "" and silently merge with
    # any other row keyed on the empty string. The length guard is what stops that.
    assert canonical_tool("kb", "kb__") == "kb__"


def test_aggregate_merges_the_two_spellings_into_one_row():
    # The defect this fixes: the same tool split across two rows, so whichever an
    # operator read understated it. Read-time canonicalization also repairs records
    # already on disk, which a writer-side fix could never reach.
    recs = [
        {"ts": 1, "server": "kb", "tool": "kb.read.get", "decision": "compressed",
         "raw_chars": 100, "out_chars": 60, "raw_tokens": 50, "out_tokens": 30},
        {"ts": 2, "server": "kb", "tool": "kb__kb.read.get", "decision": "compressed",
         "raw_chars": 100, "out_chars": 60, "raw_tokens": 50, "out_tokens": 30},
    ]
    agg = aggregate(recs)
    assert len(agg["tools"]) == 1
    assert agg["tools"][0]["tool"] == "kb.read.get"
    assert agg["tools"][0]["blocks"] == 2
    assert agg["tools"][0]["raw_tokens"] == 100


def test_build_record_stamps_the_writing_version():
    from terse import __version__

    rec = build_record("s", "records", RAW, RAW, False)
    assert rec["version"] == __version__


def test_aggregate_splits_savings_by_writer_version():
    # Counts alone can't answer "did that release help?" — that needs token sums per
    # version, or the only available comparison is the payload-mix-confounded time axis
    # the field exists to replace.
    recs = [
        {"ts": 1, "version": "0.1.0", "server": "s", "tool": "t", "decision": "compressed",
         "raw_chars": 100, "out_chars": 90, "raw_tokens": 100, "out_tokens": 90},
        {"ts": 2, "version": "0.2.0", "server": "s", "tool": "t", "decision": "compressed",
         "raw_chars": 100, "out_chars": 50, "raw_tokens": 100, "out_tokens": 50},
    ]
    agg = aggregate(recs)
    assert agg["versions"]["0.1.0"] == {"blocks": 1, "tokenized": 1,
                                        "raw_tokens": 100, "out_tokens": 90}
    assert agg["versions"]["0.2.0"]["out_tokens"] == 50
    assert agg["total"]["unversioned"] == 0


def test_records_predating_the_version_field_are_counted_not_bucketed():
    # A record with no version is an UNKNOWN writer, not a writer named None: bucketing
    # it under a "None" key would put it in the comparison table as if it were a release.
    recs = [
        {"ts": 1, "server": "s", "tool": "t", "decision": "compressed",
         "raw_chars": 10, "out_chars": 8, "raw_tokens": 10, "out_tokens": 8},
    ]
    agg = aggregate(recs)
    assert agg["versions"] == {}
    assert agg["total"]["unversioned"] == 1
    assert "None" not in agg["versions"]


def test_version_section_is_suppressed_when_nothing_is_versioned():
    # Every pre-existing ledger is all-unversioned; a table of one "unknown" row states
    # the obvious at the cost of a screen.
    agg = aggregate([
        {"ts": 1, "server": "s", "tool": "t", "decision": "compressed",
         "raw_chars": 10, "out_chars": 8, "raw_tokens": 10, "out_tokens": 8},
    ])
    assert build_version_section(agg) == []


def test_version_section_warns_when_the_table_is_partial():
    # Versioned rows beside unversioned ones is the case where a reader would otherwise
    # mistake a partial table for the whole window.
    agg = aggregate([
        {"ts": 1, "version": "0.2.0", "server": "s", "tool": "t", "decision": "compressed",
         "raw_chars": 100, "out_chars": 50, "raw_tokens": 100, "out_tokens": 50},
        {"ts": 2, "server": "s", "tool": "t", "decision": "compressed",
         "raw_chars": 10, "out_chars": 8, "raw_tokens": 10, "out_tokens": 8},
    ])
    text = "\n".join(build_version_section(agg))
    assert "0.2.0" in text
    assert "predate the version field" in text


def test_context_basis_is_the_typed_field_alone_when_one_rode_along():
    # #420: wire = text + typed field; context = what a mirror-discarding client reads.
    original = json.dumps({"rows": [{"id": i} for i in range(20)]}, separators=(",", ":"))
    compressed = '{"__terse_table__":1,"n":20,"cols":["id"],"rows":[[0]]}'
    rec = build_record("s", "records", RAW, "{}", False, None, original, compressed)
    assert stats_mod.context_tokens(rec, rec["raw_tokens"], rec["out_tokens"]) == (
        rec["structured_tokens"], rec["structured_out_tokens"])
    # No typed field: the text block IS the context, so the two bases are identical.
    plain = build_record("s", "records", RAW, "{}", False)
    assert stats_mod.context_tokens(plain, plain["raw_tokens"], plain["out_tokens"]) == (
        plain["raw_tokens"], plain["out_tokens"])
    # A pre-split record carries only the raw side and could not have been rewritten, so it
    # proves nothing about the client and stays on the wire basis.
    legacy = {"structured_tokens": 7}
    assert stats_mod.context_tokens(legacy, 50, 40) == (50, 40)


def test_an_untouched_typed_field_stays_on_the_wire_basis():
    # Review of #420: `"leave"` (every client under `"auto"` since #605) records the typed
    # field untouched, and an unlisted client may read the TEXT block. Zeroing its saving
    # made `saved_per_block` read `never` and the verdict UNWRAP a server paying for itself.
    dup = json.dumps({"rows": [{"id": i} for i in range(20)]}, separators=(",", ":"))
    rec = build_record("s", "records", RAW, "{}", False, None, dup, dup)
    assert rec["structured_tokens"] == rec["structured_out_tokens"] > 0
    assert stats_mod.context_tokens(rec, rec["raw_tokens"], rec["out_tokens"]) == (
        rec["raw_tokens"], rec["out_tokens"])


def test_an_untouched_typed_field_read_by_the_client_saves_nothing_in_context():
    # #605: claude-code reads the typed field and discards the text block. With `auto` no
    # longer compressing that field, its row is untouched but tagged `typed_read`, and the
    # context basis is the field alone: no saving, rather than the discarded text's.
    dup = json.dumps({"rows": [{"id": i} for i in range(20)]}, separators=(",", ":"))
    rec = build_record("s", "records", RAW, "{}", False, None, dup, dup)
    rec["typed_read"] = True
    s = rec["structured_tokens"]
    assert stats_mod.context_tokens(rec, rec["raw_tokens"], rec["out_tokens"]) == (s, s)
    # Only a literal True counts.
    rec["typed_read"] = "yes"
    assert stats_mod.context_tokens(rec, rec["raw_tokens"], rec["out_tokens"]) == (
        rec["raw_tokens"], rec["out_tokens"])


def test_the_stats_writer_records_typed_read_only_when_set(tmp_path):
    log = tmp_path / "stats.jsonl"
    writer = stats_mod.build_stats_writer(log, "s")
    dup = json.dumps({"rows": [{"id": 1}]})
    writer("t", RAW, "{}", False, None, dup, dup, typed_read=True)
    writer("t", RAW, "{}", False, None, dup, dup)
    first, second = (json.loads(line) for line in log.read_text().splitlines())
    assert first["typed_read"] is True and "typed_read" not in second


def test_the_report_prints_both_bases_only_when_they_differ():
    original = json.dumps({"rows": [{"id": i} for i in range(20)]}, separators=(",", ":"))
    compressed = '{"__terse_table__":1,"n":20,"cols":["id"],"rows":[[0]]}'
    typed = build_record("s", "records", RAW, "{}", False, None, original, compressed)
    plain = build_record("s", "records", RAW, "{}", False)
    text = build_stats_report(aggregate([typed, plain]), log_path="l")
    ctx_raw = typed["structured_tokens"] + plain["raw_tokens"]
    ctx_out = typed["structured_out_tokens"] + plain["out_tokens"]
    # The NUMBERS, not just the label: a `context:` line printing the wire sums survived
    # the first version of this test.
    assert f"context:        {ctx_raw:,} -> {ctx_out:,}   saved {ctx_raw - ctx_out:,}" in text
    assert "context:" not in build_stats_report(aggregate([plain]), log_path="l")


def test_server_label_drops_url_userinfo():
    # `netloc` kept `user:pass@` and wrote it to every ledger row (#582).
    assert server_label(["https://bob:s3cr3t@mcp.example.com:8443/mcp"]) == "mcp.example.com:8443"
    assert server_label(["https://tok@mcp.example.com/mcp"]) == "mcp.example.com"


def test_load_stats_strips_userinfo_from_old_ledger_rows(tmp_path):
    log = tmp_path / "stats.jsonl"
    log.write_text("\n".join(json.dumps({"ts": 1, "server": s, "tool": "t"}) for s in
                             ("bob:s3cr3t@mcp.example.com", "tok@mcp.example.com",
                              "kb@work")) + "\n", encoding="utf-8")
    assert [r["server"] for r in load_stats(log)] == [
        "mcp.example.com", "mcp.example.com", "kb@work"]


@pytest.mark.parametrize("url", ["https://u:FAKE@[::1/x", "https://u:FAKE@/x"])
def test_server_label_survives_a_malformed_url_without_userinfo(url):
    # R3-3 (PR #584 round 4): urlparse raised on the bracket, crashing mcp-status, stats
    # and proxy startup; the hostless form was labelled `/x`.
    label = server_label([url])
    assert "FAKE" not in label and label != "/x" and label


def test_server_label_keeps_an_empty_netloc_url_as_before():
    assert server_label(["file:///srv/mcp.sock"]) == "file:///srv/mcp.sock"
