"""Policy shell: selection, fail-closed defaults, lossless guarantee, round-trip."""

from __future__ import annotations

import json

import pytest

from terse import transforms
from terse.policy import Policy, Rule, apply, apply_joined, default_policy, load_policy

RECORDS = json.dumps({"result": [{"id": i, "url": "https://x.example/api/items", "ok": True}
                                 for i in range(20)]})


def _policy():
    return Policy(rules=[
        Rule(tool_glob="gh.*", tiers=("minify", "tabularize", "dictionary")),
        Rule(tool_glob="kb.*", tiers=("minify", "tabularize")),
        Rule(tool_glob="*.rate_limit", tiers=()),
    ])


def test_select_first_match_wins_else_default():
    p = _policy()
    assert p.select("gh.api.repos").tiers == ("minify", "tabularize", "dictionary")
    assert p.select("kb.read.search").tiers == ("minify", "tabularize")
    assert p.select("gh.api.rate_limit").tiers == ("minify", "tabularize", "dictionary")  # gh.* first
    # unmatched -> lossless default, never empty
    assert p.select("unknown.tool").tiers == ("minify", "tabularize", "dictionary")


def test_select_falls_back_to_bare_name_for_multiproxy_peer_qualified_tool():
    # Regression: a corpus captured through multiproxy stores each payload under a
    # peer-qualified name (e.g. "gh__gh.api.repos") to avoid same-named-tool
    # collisions across peers, but a policy rule is authored against the downstream
    # tool's own bare name — select() must still find it, not silently fall through
    # to the lossless default (which made fluency --drop-eval report zero signal for
    # any multiproxy-captured corpus).
    p = _policy()
    assert p.select("gh__gh.api.repos").tiers == ("minify", "tabularize", "dictionary")
    assert p.select("gh__kb.read.search").tiers == ("minify", "tabularize")
    # a rule authored for the QUALIFIED name still wins outright when one exists
    qualified = Policy(rules=[Rule(tool_glob="gh__special.*", tiers=())])
    assert qualified.select("gh__special.tool").tiers == ()
    # single-proxy corpora (no "__") are completely unaffected
    assert p.select("unknown.tool").tiers == ("minify", "tabularize", "dictionary")


def test_select_server_scoped_rule_matches_a_server_that_does_not_self_prefix():
    # Regression (#83): a server-scoped rule like "runecho.*" only ever matched servers
    # that happen to self-prefix their own tool names. runecho calls its tool plain
    # "structure", so the rule silently missed and fell through to the defaults — and
    # nothing said so. With the server known, the qualified candidate makes it match.
    p = Policy(rules=[Rule(tool_glob="runecho.*", tiers=("minify",))])
    assert p.select("structure").tiers == ("minify", "tabularize", "dictionary")  # pre-#83
    assert p.select("structure", server="runecho").tiers == ("minify",)           # fixed
    # a server whose rule doesn't match still falls through to the defaults
    assert p.select("structure", server="codegraph").tiers == ("minify", "tabularize",
                                                               "dictionary")


def test_select_does_not_double_qualify_a_self_prefixed_tool():
    # kb names its OWN tools "kb.read.*", so qualifying by server must not synthesize
    # "kb.kb.read.search" and miss the "kb.*" rule the user actually wrote.
    p = _policy()
    assert p.select("kb.read.search", server="kb").tiers == ("minify", "tabularize")


def test_select_server_qualified_candidate_outranks_a_bare_rule():
    # A server-scoped rule is the more specific intent, so it wins over a bare-name rule
    # regardless of declaration order — mirroring how multiproxy's peer-qualified
    # candidate already outranks its bare fallback.
    p = Policy(rules=[Rule(tool_glob="structure", tiers=()),
                      Rule(tool_glob="runecho.*", tiers=("minify",))])
    assert p.select("structure", server="runecho").tiers == ("minify",)
    assert p.select("structure").tiers == ()          # no server: bare rule still wins


def test_select_server_none_is_byte_identical_to_pre_83_behavior():
    # The whole change is additive: every existing candidate is still tried in its
    # original order, so a policy that matched before matches the same rule now.
    p = _policy()
    for tool in ("gh.api.repos", "kb.read.search", "gh.api.rate_limit", "unknown.tool",
                 "gh__gh.api.repos", "gh__kb.read.search"):
        assert p.select(tool).tiers == p.select(tool, server=None).tiers


def test_select_server_scoped_rule_matches_a_multiproxy_peer_qualified_tool():
    # multiproxy passes the peer's config name as `server`, and its tool arrives
    # peer-qualified ("runecho__structure"). The qualified candidate is built from the
    # BARE part, so a "runecho.*" rule matches there too — the separator is "__", so
    # without this the peer-qualified name would miss the dot-globbed rule as well.
    p = Policy(rules=[Rule(tool_glob="runecho.*", tiers=("minify",))])
    assert p.select("runecho__structure", server="runecho").tiers == ("minify",)


def test_capture_defaults_true_and_parses_false(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({
        "version": 1,
        "policies": [
            {"match": {"tool": "secret-broker.*"}, "tiers": [], "capture": False},
            {"match": {"tool": "gh.*"}, "tiers": ["minify"]},
        ],
    }), encoding="utf-8")
    pol = load_policy(p)
    assert pol.select("secret-broker.reveal").capture is False
    assert pol.select("gh.items").capture is True        # omitted -> pre-#85 behavior
    assert Rule("x", ()).capture is True                 # dataclass default


@pytest.mark.parametrize("bad", ["false", "no", 0, 1, None, [], {}])
def test_capture_rejects_a_non_bool_rather_than_silently_enabling_itself(tmp_path, bad):
    # THE failure direction that matters (#85): every wrong-typed value in Python is
    # truthy (`bool("false") is True`), so a lax coercion would silently turn the guard
    # back ON — writing the very payloads it was written to keep off disk. Fail at load.
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1,
                             "policies": [{"match": {"tool": "x.*"}, "tiers": [],
                                           "capture": bad}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="'capture' must be true or false"):
        load_policy(p)


def test_capture_is_a_registered_rule_key(tmp_path):
    # Strict-key validation (#77) rejects unknown keys, so a `capture` that wasn't
    # registered would make every policy using it fail to load — the guard must be
    # spelled exactly this way to work at all.
    from terse.policy import _RULE_KEYS
    assert "capture" in _RULE_KEYS


def test_require_server_name_defaults_false_and_parses_true(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({
        "version": 1,
        "policies": [
            {"match": {"tool": "secret-broker.*"}, "tiers": [], "capture": False,
             "require_server_name": True},
            {"match": {"tool": "gh.*"}, "tiers": ["minify"]},
        ],
    }), encoding="utf-8")
    pol = load_policy(p)
    assert pol.select("secret-broker.reveal").require_server_name is True
    assert pol.select("gh.items").require_server_name is False  # omitted -> default
    assert Rule("x", ()).require_server_name is False           # dataclass default


@pytest.mark.parametrize("bad", ["true", "yes", 0, 1, None, [], {}])
def test_require_server_name_rejects_a_non_bool(tmp_path, bad):
    # Same failure direction as `capture` (#85): a lax coercion of a truthy-looking
    # non-bool would silently enable a check that then never actually blocks startup
    # the way the operator who wrote `true` intended.
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1,
                             "policies": [{"match": {"tool": "x.*"}, "tiers": [],
                                           "require_server_name": bad}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="'require_server_name' must be true or false"):
        load_policy(p)


@pytest.mark.parametrize("bad_fields", ["drop-to-retrieve", 0, 1, None, []])
def test_fields_rejects_a_non_dict_value_rather_than_loading_silently(tmp_path, bad_fields):
    # #328: 'fields' is the highest-stakes key (marks data lossy/critical) but was the
    # only sibling key with no load-time shape check at all — it either silently never
    # fired or crashed Rule.lossy_fields() downstream. Fail at load, like every other key.
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1,
                             "policies": [{"match": {"tool": "x.*"}, "tiers": [],
                                           "fields": bad_fields}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="'fields' must be an object"):
        load_policy(p)


@pytest.mark.parametrize("bad_spec", ["drop-to-retrieve", 0, None, []])
def test_fields_rejects_a_non_dict_per_path_spec(tmp_path, bad_spec):
    # The manifestation in the issue's repro: {"fields": {"result[].body":
    # "drop-to-retrieve"}} instead of {"result[].body": {"lossy": "drop-to-retrieve"}}.
    # This loaded with zero error/warning and silently never dropped the field, or — on a
    # never_lossy server — crashed Rule.lossy_fields()'s unguarded `v.get("lossy")`.
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1,
                             "policies": [{"match": {"tool": "x.*"}, "tiers": [],
                                           "fields": {"result[].body": bad_spec}}]}),
                 encoding="utf-8")
    with pytest.raises(ValueError, match=r"'fields' spec for \['result\[\]\.body'\]"):
        load_policy(p)


def test_fields_accepts_a_well_formed_spec(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1,
                             "policies": [{"match": {"tool": "x.*"}, "tiers": [],
                                           "fields": {"result[].body":
                                                      {"lossy": "drop-to-retrieve"}}}]}),
                 encoding="utf-8")
    pol = load_policy(p)
    rule = pol.select("x.y")
    assert rule.fields == {"result[].body": {"lossy": "drop-to-retrieve"}}
    assert rule.lossy_fields() == ["result[].body"]


def test_lossy_fields_ignores_a_non_dict_spec_built_directly():
    # Defense in depth (#328): a Rule constructed directly (bypassing load_policy's
    # _coerce_fields — a test, dropeval.py, or any other direct caller) must not crash
    # lossy_fields() the way the never-lossy/credential-server path did before this fix.
    rule = Rule("x.*", (), fields={"result[].body": "drop-to-retrieve"})
    assert rule.lossy_fields() == []


def test_require_server_name_is_a_registered_rule_key():
    from terse.policy import _RULE_KEYS
    assert "require_server_name" in _RULE_KEYS


def test_require_server_name_does_not_change_select_matching():
    # The field gates proxy STARTUP (see test_proxy.py), not rule matching — `select()`
    # itself must behave identically with or without it, on both the matched and the
    # unmatched-fallback path.
    with_flag = Policy(rules=[Rule("secret-broker.*", (), capture=False,
                                   require_server_name=True)])
    without_flag = Policy(rules=[Rule("secret-broker.*", (), capture=False)])
    for server in (None, "secret-broker", "other"):
        a = with_flag.select("secret.reveal", server=server)
        b = without_flag.select("secret.reveal", server=server)
        assert (a.tiers, a.capture) == (b.tiers, b.capture)


def test_apply_passes_server_through_to_rule_selection():
    p = Policy(rules=[Rule(tool_glob="runecho.*", tiers=())])   # () = passthrough
    raw = json.dumps({"result": [{"id": 1, "k": "v"}, {"id": 2, "k": "v"}]})
    assert apply(raw, "structure", p).text != raw                        # defaults ran
    assert apply(raw, "structure", p, server="runecho").skipped is True  # rule matched


def test_apply_is_lossless_for_every_tier_combo():
    p = _policy()
    for tool in ("gh.api.repos", "kb.read.search", "totally.unknown"):
        result = apply(RECORDS, tool, p)
        assert transforms.decompress(result.text) == json.loads(RECORDS)


def test_skip_passes_through_unchanged():
    p = Policy(rules=[Rule(tool_glob="x.rate_limit", tiers=())])
    result = apply(RECORDS, "x.rate_limit", p)
    assert result.skipped is True
    assert result.text == RECORDS


def test_non_json_passes_through():
    p = default_policy()
    result = apply("not json at all", "any.tool", p)
    assert result.skipped is True
    assert result.text == "not json at all"


def test_deferred_lossy_mode_is_warned_not_executed():
    # summarize is still deferred — warned and left lossless (truncate + drop-to-retrieve
    # are now implemented; see test_lossy.py / test_drop.py)
    p = Policy(rules=[Rule(tool_glob="gh.*", tiers=("minify", "tabularize"),
                           fields={"result[].body": {"lossy": "summarize"}})])
    result = apply(RECORDS, "gh.api.x", p)
    assert any("not implemented" in w for w in result.warnings)
    assert transforms.decompress(result.text) == json.loads(RECORDS)


def test_truncate_on_absent_field_is_lossless_noop():
    # RECORDS has no 'body' field, so truncate finds nothing to cut -> stays lossless
    p = Policy(rules=[Rule(tool_glob="gh.*", tiers=("minify", "tabularize"),
                           fields={"result[].body": {"lossy": "truncate"}})])
    result = apply(RECORDS, "gh.api.x", p)
    assert transforms.decompress(result.text) == json.loads(RECORDS)


def test_has_terse_marker_detects_reserved_keys_at_any_depth():
    assert transforms.has_terse_marker({"__terse_table__": 1, "cols": [], "rows": []})
    assert transforms.has_terse_marker({"a": [{"__terse_dict__": 1}]})        # nested in a list
    assert transforms.has_terse_marker({"x": {"y": {"__terse_diff__": 1}}})   # deeply nested
    assert not transforms.has_terse_marker({"result": [{"id": 1}, {"id": 2}]})
    assert not transforms.has_terse_marker({"terse_table": 1, "~0": "not a marker"})


def test_has_terse_marker_detects_the_absent_sentinel_as_a_VALUE():
    """ABSENT_MARKER is the one marker the codec writes into a CELL, so it collides as a
    string value and never as a key — a key-only screen would be a silent no-op for it."""
    assert transforms.has_terse_marker({"a": transforms.ABSENT_MARKER})
    assert transforms.has_terse_marker([{"x": 1}, {"x": transforms.ABSENT_MARKER}])
    assert transforms.has_terse_marker(transforms.ABSENT_MARKER)              # bare string
    assert transforms.has_terse_marker({"deep": {"er": [transforms.ABSENT_MARKER]}})
    assert not transforms.has_terse_marker({"a": "__terse_absent"})           # near-miss
    assert not transforms.has_terse_marker({transforms.ABSENT_MARKER: 1})     # key is fine


def test_absent_sentinel_collision_would_have_lost_a_field_without_the_guard():
    """Proves the guard is load-bearing, not decorative. In a column carrying BOTH an
    explicit null and an absent key, absent cells encode as ABSENT_MARKER — so a record
    whose real value IS that string decodes as "key absent" and the field vanishes. The
    round-trip gate catches it, but only by throwing the whole payload's compression away
    AND recording a `gate_fail` that `policy_gen` reads as "this tool defeats the codec".
    The guard screens it one layer earlier, at `apply`."""
    # Wide enough that the table beats plain minify — `compress_with`'s emit-only-if-smaller
    # backstop otherwise ships the plain form, and the collision never gets the chance to
    # bite. That is a size accident, not a guarantee, which is why the guard is the fix.
    recs = []
    for i in range(10):
        d = {"name": f"symbol_number_{i}", "kind": "function",
             "signature": "(a,b,c)->int"}
        if i % 2 == 0:
            d["line"] = i * 10
        if i % 4 == 0:
            d["note"] = None                              # explicit null -> sentinel column
        elif i % 4 == 1:
            d["note"] = transforms.ABSENT_MARKER          # a REAL value that collides
        recs.append(d)                                    # else: note absent

    # Without the guard this is what the codec would do to it: three records silently
    # lose "note" entirely, and only the round-trip gate stands between that and the wire.
    assert transforms.roundtrip_ok(recs) is False
    decoded = transforms.decompress(transforms.compress(recs))
    assert [r for r in decoded if "note" not in r] != [r for r in recs if "note" not in r]

    # With it, `apply` never hands the payload to the codec at all.
    raw = json.dumps(recs)
    result = apply(raw, "gh.api.x", _policy())
    assert result.skipped is True
    assert result.text == raw
    assert any("reserved terse marker" in w for w in result.warnings)


def test_marker_collision_payload_passes_through_uncompressed():
    # A payload that already carries a reserved marker can't be compressed: the consumer
    # reads the marker per the primer and would mis-reconstruct the user's own dict. The
    # guard leaves it verbatim and warns, rather than silently corrupting it (#6).
    collide = json.dumps({"__terse_table__": 1, "cols": ["a"], "rows": [[1]]})
    p = _policy()
    result = apply(collide, "gh.api.x", p)
    assert result.skipped is True
    assert result.text == collide                                  # emitted verbatim
    assert any("reserved terse marker" in w for w in result.warnings)
    # the danger the guard averts: compressing then decompressing this payload mangles it
    assert transforms.decompress(transforms.compress(json.loads(collide))) != json.loads(collide)


def test_marker_collision_guard_does_not_touch_normal_payloads():
    p = _policy()
    result = apply(RECORDS, "gh.api.x", p)
    assert result.skipped is False
    assert transforms.decompress(result.text) == json.loads(RECORDS)


def test_tabularize_only_smaller_than_passthrough_but_lossless():
    p = Policy(rules=[Rule(tool_glob="*", tiers=("minify", "tabularize"))])
    result = apply(RECORDS, "any", p)
    assert len(result.text) < len(RECORDS)
    assert transforms.decompress(result.text) == json.loads(RECORDS)


def test_load_example_policy_validates(tmp_path):
    # The shipped example must parse and select sensibly.
    import pathlib
    example = pathlib.Path(__file__).resolve().parents[1] / "policy.example.json"
    p = load_policy(example)
    assert p.select("gh.api.repos").tiers == ("minify", "tabularize", "dictionary")
    assert p.select("kb.read.list_nodes").tiers == ("minify", "tabularize", "dictionary")
    assert p.select("gh.api.rate_limit").tiers == ("minify", "tabularize", "dictionary")  # gh.* before *.rate_limit
    assert p.select("ci.api.rate_limit").tiers == ()


def test_example_policy_guards_secret_broker_crown_jewels():
    # A fresh install that copies policy.example.json verbatim must not be exposed to
    # either of the two things that would let a credential leak: (1) any tool other than
    # list_credentials must be tiers:[]/capture:false, since #85's whole point is that a
    # FUTURE secret-broker tool that returns a value inherits zero retention automatically,
    # not by an operator remembering to add a rule; (2) the deny-all rule's safety depends
    # on --server-name reaching Policy.select, so it must declare require_server_name (#243)
    # rather than silently going unreachable if that flag is ever dropped.
    import pathlib
    example = pathlib.Path(__file__).resolve().parents[1] / "policy.example.json"
    p = load_policy(example)

    listed = p.select("secret.list_credentials", server="secret-broker")
    assert listed.tiers == ("minify", "tabularize", "dictionary")
    assert listed.capture is False

    for tool in ("secret.reveal_credential", "secret.inject_env", "secret.call_gemini",
                "secret.anything_not_yet_written"):
        r = p.select(tool, server="secret-broker")
        assert r.tiers == () and r.capture is False, tool

    denyall = p.select("secret.reveal_credential", server="secret-broker")
    assert denyall.require_server_name is True


def test_example_policy_opts_exa_search_into_tiers_without_widening_the_deny_all():
    # #143: exa_search earned its own rule (measured safe + measured real, see the rule's
    # _comment) ahead of the crown-jewel deny-all. Pin both directions: the carve-out must
    # actually fire for exa_search, and it must not accidentally widen the deny-all glob so
    # some OTHER tool starts matching it too (e.g. a future "secret-broker.secret.exa_search2"
    # or a typo'd glob that's broader than intended).
    import pathlib
    example = pathlib.Path(__file__).resolve().parents[1] / "policy.example.json"
    p = load_policy(example)

    exa = p.select("secret.exa_search", server="secret-broker")
    assert exa.tiers == ("minify", "tabularize", "dictionary")
    assert exa.capture is False

    for tool in ("secret.reveal_credential", "secret.inject_env", "secret.list_credentials2"):
        r = p.select(tool, server="secret-broker")
        assert r.tiers == () and r.capture is False, tool


def test_invalid_tier_rejected(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": 1, "policies": [{"match": {"tool": "*"}, "tiers": ["bogus"]}]}))
    with pytest.raises(ValueError):
        load_policy(bad)


def test_unsupported_version_rejected(tmp_path):
    bad = tmp_path / "v2.json"
    bad.write_text(json.dumps({"version": 2}))
    with pytest.raises(ValueError):
        load_policy(bad)


def test_load_policy_rejects_unknown_keys_at_every_level(tmp_path):
    # A typo'd key silently reverting to default behavior is a trap — the loader
    # rejects unknown keys loudly at every level (audit fix #3). "_"-prefixed
    # annotation keys (policy_gen's _comment/_suggested_fields*) stay exempt.
    import pytest

    from terse.policy import load_policy

    def _write(doc):
        p = tmp_path / "p.json"
        p.write_text(json.dumps(doc))
        return p

    base = {"version": 1, "defaults": {"tiers": ["minify"]}, "policies": []}

    for doc, needle in [
        ({**base, "polices": []}, "polices"),                        # top-level typo
        ({**base, "diff_keyframe_intervall": 3}, "intervall"),       # top-level typo
        ({**base, "defaults": {"tiers": ["minify"], "teirs": []}}, "teirs"),
        ({**base, "policies": [{"match": {"tool": "x"}, "tiers": [], "feilds": {}}]}, "feilds"),
        ({**base, "policies": [{"match": {"tool": "x", "name": "y"}, "tiers": []}]}, "name"),
    ]:
        with pytest.raises(ValueError, match=needle):
            load_policy(_write(doc))

    # underscore-prefixed annotations pass at every level (the policy_gen convention)
    ok = {"version": 1, "_comment": "hi",
          "defaults": {"tiers": ["minify"], "_note": "x"},
          "policies": [{"_comment": "c", "match": {"tool": "x", "_why": "w"},
                        "tiers": [], "_suggested_fields": {"a": {}}}]}
    pol = load_policy(_write(ok))
    assert pol.rules[0].tool_glob == "x"


def test_never_lossy_server_suppresses_a_lossy_field():
    # On a never-lossy server (credential/personal store), a field marked lossy is kept
    # fully lossless — the structural floor from the security review. Enforced on the
    # verified server identity, not a tool-name match.
    raw = json.dumps({"result": [{"id": 1, "body": "x" * 200}]})
    rule = Rule(tool_glob="*", tiers=("minify", "tabularize"),
                fields={"result[].body": {"lossy": "truncate", "max": 5}})

    # (a) baked never_lossy list — identity-based, catches a store whose name looks innocuous
    pol = Policy(rules=[rule], never_lossy_servers=frozenset({"kb"}))
    kb = apply(raw, "kb.read.x", pol, server="kb")
    assert transforms.decompress(kb.text) == json.loads(raw)          # fully lossless
    assert any("never-lossy" in w for w in kb.warnings)

    # (b) non-overridable name floor — server not in the list, but its name screams secrets
    sec = apply(raw, "reveal", pol, server="secret-broker")
    assert transforms.decompress(sec.text) == json.loads(raw)
    assert any("never-lossy" in w for w in sec.warnings)

    # (c) an ordinary server: the same lossy field IS applied (truncated -> not lossless)
    ok = apply(raw, "x", pol, server="runecho")
    assert any("truncated" in w for w in ok.warnings)
    assert "x" * 200 not in ok.text                                   # the long body was cut


def test_server_never_lossy_predicate():
    pol = Policy(rules=[], never_lossy_servers=frozenset({"kb", "sb-run"}))
    assert pol.server_never_lossy("kb")                 # baked list
    assert pol.server_never_lossy("sb-run")             # baked list (launcher alias, no secret word)
    assert pol.server_never_lossy("secret-broker")      # floor: "secret"
    assert pol.server_never_lossy("acme-vault")         # floor: "vault"
    assert pol.server_never_lossy("my-authgw")          # floor: "auth"
    assert not pol.server_never_lossy("runecho")
    assert not pol.server_never_lossy(None)              # unknown identity is NOT auto-excluded
    assert not pol.server_never_lossy("")


def test_never_lossy_servers_loads_from_policy_json(tmp_path):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1, "never_lossy_servers": ["kb", "sb-run"],
                             "policies": []}), encoding="utf-8")
    pol = load_policy(p)
    assert pol.server_never_lossy("kb") and pol.server_never_lossy("sb-run")


# --- #116: multi-block join (apply_joined) ---

def _rec_blocks(n, change=None):
    rows = [{"id": i, "status": "active", "url": "https://x.example/api/items"}
            for i in range(n)]
    if change is not None:
        rows[change]["status"] = "closed"
    return [json.dumps(r) for r in rows]


def test_join_blocks_defaults_on_and_loader_parses_false(tmp_path):
    assert Policy(rules=[]).join_blocks is True            # ON by default (#116)
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1, "join_blocks": False, "policies": []}),
                 encoding="utf-8")
    assert load_policy(p).join_blocks is False


def test_apply_joined_folds_records_across_blocks_losslessly():
    pol = Policy(rules=[Rule("gh.*", ("minify", "tabularize", "dictionary"))])
    raws = _rec_blocks(6)
    applied, curr, reason = apply_joined(raws, "gh.api.items", pol)
    assert reason == ""                                   # join applied
    assert transforms.TABLE_MARKER in applied.text        # records folded into one table
    assert transforms.decompress(applied.text) == [json.loads(r) for r in raws]  # lossless
    assert curr == [json.loads(r) for r in raws]          # raw parse is the diff base


def test_apply_joined_runs_lossy_per_block_not_over_the_array():
    # The §2 claim: a field path like `body` is authored against ONE record's shape, so it
    # must resolve per-block. If lossy ran AFTER the join, `body` would address the array
    # (which has no `body`) and truncate nothing.
    rule = Rule("gh.*", ("minify", "tabularize", "dictionary"),
                fields={"body": {"lossy": "truncate", "max": 5}})
    pol = Policy(rules=[rule])
    raws = [json.dumps({"id": 1, "body": "x" * 200}),
            json.dumps({"id": 2, "body": "y" * 200})]
    applied, curr, reason = apply_joined(raws, "gh.api.items", pol)
    assert reason == ""
    out = transforms.decompress(applied.text)
    assert [r["id"] for r in out] == [1, 2]
    assert all(len(r["body"]) < 200 for r in out)         # each record's body was cut
    assert "x" * 200 not in applied.text and "y" * 200 not in applied.text
    assert any("truncated" in w for w in applied.warnings)
    assert curr == [json.loads(r) for r in raws]          # base is the RAW (pre-lossy) parse


def test_apply_joined_never_lossy_server_keeps_the_join_fully_lossless():
    rule = Rule("*", ("minify", "tabularize"),
                fields={"body": {"lossy": "truncate", "max": 5}})
    pol = Policy(rules=[rule], never_lossy_servers=frozenset({"kb"}))
    raws = [json.dumps({"id": 1, "body": "x" * 200}),
            json.dumps({"id": 2, "body": "y" * 200})]
    applied, curr, reason = apply_joined(raws, "kb.read.x", pol, server="kb")
    assert reason == ""
    assert transforms.decompress(applied.text) == [json.loads(r) for r in raws]  # untouched
    assert any("never-lossy" in w for w in applied.warnings)


def test_apply_joined_refusal_reasons():
    pol = Policy(rules=[Rule("gh.*", ("minify", "tabularize", "dictionary"))])
    good = _rec_blocks(2)

    # join_blocks disabled
    off = Policy(rules=[Rule("gh.*", ("minify", "tabularize"))], join_blocks=False)
    assert apply_joined(good, "gh.api.items", off) == (None, None, "off")

    # explicit passthrough tier
    passthru = Policy(rules=[Rule("gh.*", ())])
    assert apply_joined(good, "gh.api.items", passthru) == (None, None, "passthrough")

    # a non-JSON block
    _, _, r = apply_joined([good[0], "not json {"], "gh.api.items", pol)
    assert r == "non_json"

    # a block that isn't a dict (a JSON array) — not a record sequence
    _, _, r = apply_joined([good[0], json.dumps([1, 2, 3])], "gh.api.items", pol)
    assert r == "heterogeneous"

    # a reserved terse marker key present
    _, _, r = apply_joined([json.dumps({transforms.TABLE_MARKER: 1}), good[0]],
                           "gh.api.items", pol)
    assert r == "marker"

    # nesting past the codec depth cap
    deep = {"leaf": 1}
    for _ in range(transforms.MAX_DEPTH + 5):
        deep = {"x": deep}
    _, _, r = apply_joined([json.dumps(deep), json.dumps(deep)], "gh.api.items", pol)
    assert r == "depth"


def test_apply_falls_back_to_lossless_when_codec_self_check_fails(monkeypatch):
    # Verify-before-emit: if the always-on Tier-0/0.5 codec ever produced output that did
    # not round-trip, apply() must fall back to the plain lossless minified form rather
    # than ship a corrupt payload. Simulate a latent codec bug by making decompress return
    # the wrong value, then assert the emitted text still reconstructs the original exactly.
    p = _policy()
    monkeypatch.setattr("terse.policy.transforms.decompress",
                        lambda _text: {"corrupted": "not the original"})
    result = apply(RECORDS, "gh.api.repos", p)
    assert json.loads(result.text) == json.loads(RECORDS)  # lossless despite the "bug"
    assert result.tiers == ()
    assert any("self-check failed" in w for w in result.warnings)


def test_structured_defaults_to_auto_and_accepts_only_known_literals(tmp_path):
    # Strict for the same reason `capture` is: this decides whether terse rewrites a field
    # carrying a declared outputSchema. A typo reverting to "leave" is a quiet no-op; a
    # typo enabling "compress" quietly rewrites a typed field. Both must fail at load.
    def write(rule):
        p = tmp_path / "p.json"
        p.write_text(json.dumps({"version": 1, "policies": [rule]}))
        return p
    assert load_policy(write({"match": {"tool": "*"}, "tiers": []})).rules[0].structured \
        == "auto"
    assert load_policy(write({"match": {"tool": "*"}, "tiers": [],
                              "structured": "compress"})).rules[0].structured == "compress"
    assert load_policy(write({"match": {"tool": "*"}, "tiers": [],
                              "structured": "replace"})).rules[0].structured == "replace"
    for bad in ("Compress", "Auto", "true", True, 1, None, "drop"):
        try:
            load_policy(write({"match": {"tool": "*"}, "tiers": [], "structured": bad}))
        except ValueError:
            continue
        raise AssertionError(f"load_policy accepted structured={bad!r}")


def test_structured_auto_leaves_claude_code_alone():
    # #605: Claude Code 2.1.335, served on MCP 2026-07-28 since v0.52.0, checks
    # `structuredContent` against the tool's `outputSchema`, so a compressed typed field
    # fails the call. "auto" must not compress it; explicit "compress" stays an opt-in.
    from terse.policy import STRUCTURED_SAFE_CLIENTS
    from terse.policy import structured_mode_for_client as resolve
    assert "claude-code" not in STRUCTURED_SAFE_CLIENTS
    assert resolve("auto", "claude-code") == "leave"
    assert resolve("compress", "claude-code") == "compress"


def test_auto_no_longer_counts_as_rewriting_the_typed_field(monkeypatch):
    # #605: with no client listed, "auto" cannot rewrite `structuredContent`, so the router
    # primer must not explain a typed-field wrapper. "compress" still counts, and "auto"
    # counts again once a client is listed.
    import terse.policy as policy_mod
    tiers = ("minify", "tabularize", "dictionary")
    assert not Policy(rules=[Rule("*", tiers)]).rewrites_structured()
    assert not Policy(rules=[]).rewrites_structured()
    assert Policy(rules=[Rule("*", tiers, structured="compress")]).rewrites_structured()
    monkeypatch.setattr(policy_mod, "STRUCTURED_SAFE_CLIENTS", frozenset({"listed-client"}))
    assert Policy(rules=[Rule("*", tiers)]).rewrites_structured()
    assert Policy(rules=[]).rewrites_structured()


def test_structured_mode_resolves_against_the_declared_client(monkeypatch):
    # "auto" is decided by the client's own `clientInfo.name`, and fails CLOSED: an
    # unknown client, or none at all, must never get the rewriting behavior (#128). The
    # list is empty since #605, so a hypothetical listed client keeps the mechanism tested.
    import terse.policy as policy_mod
    from terse.policy import structured_mode_for_client as resolve
    monkeypatch.setattr(policy_mod, "STRUCTURED_SAFE_CLIENTS", frozenset({"listed-client"}))
    assert resolve("auto", "listed-client") == "compress"    # measured not to validate
    assert resolve("auto", "some-other-client") == "leave"
    assert resolve("auto", None) == "leave"                  # no handshake seen
    assert resolve("auto", "Listed-Client") == "leave"        # exact match only
    # "auto" tops out at "compress" and never escalates to "replace": every mode up to
    # "compress" is invisible to a client that ignores the typed field, and "replace" is
    # the first one that removes information from the wire.
    assert resolve("auto", "listed-client") != "replace"
    # explicit settings always win over the resolution
    for client in ("listed-client", "some-other-client", None):
        assert resolve("leave", client) == "leave"
        assert resolve("compress", client) == "compress"
        assert resolve("replace", client) == "replace"


# --- never-lossy floor coverage (security audit 2026-07-23) ---------------------------
# The floor's pattern matched credential-shaped WORDS only, so the two categories most
# likely to be catastrophic to lossily compress — password managers, whose names contain
# none of those words, and personal-data servers — sailed straight past it.

@pytest.mark.parametrize("server", [
    "1password", "onepassword", "op", "bitwarden", "lastpass", "dashlane", "keepass",
])
def test_never_lossy_floor_catches_password_managers(server):
    pol = Policy(rules=[], never_lossy_servers=frozenset())
    assert pol.server_never_lossy(server), f"{server} is a password manager"


@pytest.mark.parametrize("server", [
    "gmail", "mail", "inbox", "google-contacts", "calendar", "gdrive", "photos",
    # `mailbox` needs `mail` unbounded on the right: a trailing `\b` put the boundary
    # between `l` and `b`, where there is none, so it missed.
    "mailbox", "mailstore", "onedrive", "google-drive", "drive",
])
def test_never_lossy_floor_catches_personal_data_servers(server):
    # Not credentials, but the floor exists to stop a lossy transform silently eating
    # content the operator cannot afford to lose — a mailbox qualifies.
    pol = Policy(rules=[], never_lossy_servers=frozenset())
    assert pol.server_never_lossy(server)


@pytest.mark.parametrize("server", [
    "runecho", "codegraph", "lodestone", "shot-mcp", "filesystem", "openapi-tools",
    "operator-console", "playwright",
    # Browser-automation servers: an unbounded `drive` matched every one of these, which
    # would disable lossy on exactly the verbose output lossy exists for.
    "webdriver", "chromedriver", "selenium-driver", "driver",
])
def test_never_lossy_floor_does_not_overmatch_ordinary_servers(server):
    # The floor must stay a floor. `\bop\b` in particular is word-bounded on purpose:
    # unbounded it swallows the "op" inside "openapi" and "operator-console", which would
    # silently disable lossy on servers that were never sensitive.
    pol = Policy(rules=[], never_lossy_servers=frozenset())
    assert not pol.server_never_lossy(server)


# --- load-time validation of safety keys (audit 2026-11-12) ---
def _load_doc(tmp_path, doc):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps({"version": 1, **doc}), encoding="utf-8")
    return load_policy(p)


@pytest.mark.parametrize("bad", ["mybank", None, {"mybank": True}, ["ok", 3]])
def test_never_lossy_servers_must_be_a_list_of_names(tmp_path, bad):
    # A bare string used to load as the set of its characters, turning the floor off.
    with pytest.raises(ValueError, match="'never_lossy_servers' must be a list"):
        _load_doc(tmp_path, {"never_lossy_servers": bad})


def test_never_lossy_servers_list_loads(tmp_path):
    pol = _load_doc(tmp_path, {"never_lossy_servers": ["mybank"]})
    assert pol.server_never_lossy("mybank")


@pytest.mark.parametrize(("key", "bad"), [("max", "abc"), ("max", None), ("max", -3),
                                          ("max", 0), ("max", True), ("max", 2.5),
                                          ("max", float("inf")), ("min", "abc"),
                                          ("min", -1)])
def test_lossy_size_knobs_must_be_integers(tmp_path, key, bad):
    with pytest.raises(ValueError, match=f"'{key}' must be an integer"):
        _load_doc(tmp_path, {"policies": [{"match": {"tool": "x"}, "tiers": ["minify"],
                                           "fields": {"a": {"lossy": "truncate", key: bad}}}]})


def test_add_never_lossy_server_keeps_a_bare_string_whole():
    from terse.install_mcp import add_never_lossy_server
    doc = {"never_lossy_servers": "mybank"}
    assert add_never_lossy_server(doc, "kb")
    assert doc["never_lossy_servers"] == ["kb", "mybank"]


@pytest.mark.parametrize("ok", [50, "50", 120.0])
def test_lossy_size_knobs_that_int_accepts_still_load(tmp_path, ok):
    # These already worked at apply time (`int("50")`); rejecting them at load would take
    # a running proxy down for a config that compresses today.
    _load_doc(tmp_path, {"policies": [{"match": {"tool": "x"}, "tiers": ["minify"],
                                       "fields": {"a": {"lossy": "truncate", "max": ok}}}]})
