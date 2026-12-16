"""Unit tests for sync.py — all 3 A/B/C sync modes, platform filter, char cap, and fail-open."""

from __future__ import annotations

from pathlib import Path


def _make_engine(scribe_pkg, db_path: Path, **cfg_kwargs):
    store = scribe_pkg.pinboard_store.PinboardStore(db_path)
    cfg = scribe_pkg.config.config_from_mapping(cfg_kwargs)
    notes_events: list[str] = []
    engine = scribe_pkg.sync.PinboardSyncEngine(
        store,
        lambda: cfg,
        on_notes_updated=notes_events.append,
    )
    return store, engine, notes_events


def test_header_plus_tail_delta_lifecycle(scribe_pkg, temp_hermes_home: Path) -> None:
    store, engine, notes_events = _make_engine(
        scribe_pkg, temp_hermes_home / "sp.db", sync_mode="header_plus_tail_delta"
    )
    sid = "sess-delta"
    p1 = store.add_pin(sid, "Bind API to 8081.", category="constraint", source="user")

    # llm_request middleware is a strict no-op in header_plus_tail_delta mode
    req = {"messages": [{"role": "system", "content": "You are Hermes."}]}
    assert engine.on_llm_request(req, session_id=sid, platform="desktop") is None

    # Turn 1: full Pinboard injected via pre_llm_call (replayed via api_content on subsequent turns)
    t1 = engine.on_pre_llm_call(session_id=sid, is_first_turn=True, platform="desktop")
    assert t1 is not None and "[Active Pinboard (v1, 1 pinned)" in t1["context"]
    assert "Bind API to 8081." in t1["context"]

    # Turn 2 (unchanged): returns None (0 tokens, preserves Turn 1 api_content prefix cache)
    assert engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop") is None

    # Mid-session user edit -> Turn 3 receives compact delta ONLY
    p2 = store.add_pin(sid, "Stage edits in compose.staging.yml.", category="decision", source="user")
    t3 = engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop")
    assert t3 is not None and "[Pinboard Delta (v1->v2, 2 active)]" in t3["context"]
    assert "Stage edits in compose.staging.yml." in t3["context"]
    assert "Bind API to 8081." not in t3["context"]

    # Turn 4 (unchanged again): returns None
    assert engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop") is None

    # Unpin p1 -> Turn 5 delta reports removal
    store.unpin(p1.pin_id, actor="user")
    t5 = engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop")
    assert t5 is not None and "- Unpinned:" in t5["context"]

    # post_compaction fires -> notifies Desktop & triggers clean full refresh on next turn
    engine.on_post_compaction(session_id=sid)
    assert notes_events == [sid]
    t6 = engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop")
    assert t6 is not None and "[Active Pinboard (v3, 1 pinned)" in t6["context"]
    assert p2.text in t6["context"]
    assert p1.text not in t6["context"]


def test_pull_tool_with_flag_lifecycle(scribe_pkg, temp_hermes_home: Path) -> None:
    store, engine, _ = _make_engine(
        scribe_pkg, temp_hermes_home / "sp.db", sync_mode="pull_tool_with_flag"
    )
    sid = "sess-pull"
    store.add_pin(sid, "Secret constraint text that must NOT be dumped in flag.", source="user")

    t1 = engine.on_pre_llm_call(session_id=sid, is_first_turn=True, platform="desktop")
    assert t1 is not None
    assert 'call scribe_pinboard(action="read")' in t1["context"]
    assert "Secret constraint text" not in t1["context"]

    # Unchanged Turn 2: no flag
    assert engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop") is None

    # Edit triggers new flag
    store.add_pin(sid, "Second pin.", source="user")
    t3 = engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop")
    assert t3 is not None and "(v2, 2 active pins)" in t3["context"]

    # post_compaction re-emits flag on next turn
    engine.on_post_compaction(session_id=sid)
    t4 = engine.on_pre_llm_call(session_id=sid, is_first_turn=False, platform="desktop")
    assert t4 is not None and "(v2, 2 active pins)" in t4["context"]


def test_header_rewrite_uses_llm_request_middleware_across_wire_shapes(scribe_pkg, temp_hermes_home: Path) -> None:
    store, engine, _ = _make_engine(
        scribe_pkg, temp_hermes_home / "sp.db", sync_mode="header_rewrite"
    )
    sid = "sess-header"
    store.add_pin(sid, "Use strict mode=ro for lcm.db.", category="constraint", source="user")

    # pre_llm_call MUST return None in header_rewrite so api_content does not duplicate across turns!
    assert engine.on_pre_llm_call(session_id=sid, is_first_turn=True, platform="desktop") is None

    # 1. OpenAI Chat Completions wire shape
    openai_req = {
        "model": "qwen",
        "messages": [
            {"role": "system", "content": "Base system prompt."},
            {"role": "user", "content": "Hello"},
        ],
    }
    res = engine.on_llm_request(openai_req, session_id=sid, platform="desktop", turn_id="turn-1")
    assert res is not None
    assert "Use strict mode=ro for lcm.db." in res["request"]["messages"][0]["content"]
    # Original caller dict untouched
    assert "hermes-scribe" not in openai_req["messages"][0]["content"]

    # Repeated call on same request replaces block cleanly (no double nesting)
    res2 = engine.on_llm_request(res["request"], session_id=sid, platform="desktop", turn_id="turn-1")
    assert res2 is not None
    assert res2["request"]["messages"][0]["content"].count("<!-- hermes-scribe:pinboard:start -->") == 1

    # 2. Anthropic Messages wire shape (list of text blocks)
    anthropic_req = {
        "system": [{"type": "text", "text": "Anthropic system"}],
        "messages": [{"role": "user", "content": "Hi"}],
    }
    res_a = engine.on_llm_request(anthropic_req, session_id=sid, platform="desktop", turn_id="turn-2")
    assert res_a is not None and len(res_a["request"]["system"]) == 2
    assert "Use strict mode=ro for lcm.db." in res_a["request"]["system"][1]["text"]

    # 3. OpenAI Responses / Codex wire shape (instructions)
    codex_req = {"instructions": "Codex base", "input": [{"role": "user", "content": "Go"}]}
    res_c = engine.on_llm_request(codex_req, session_id=sid, platform="desktop", turn_id="turn-3")
    assert res_c is not None and "Use strict mode=ro for lcm.db." in res_c["request"]["instructions"]


def test_guardrail_platform_filter_and_hard_char_ceiling(scribe_pkg, temp_hermes_home: Path) -> None:
    store, engine, _ = _make_engine(
        scribe_pkg,
        temp_hermes_home / "sp.db",
        sync_mode="header_plus_tail_delta",
        max_tokens=10000,
        max_chars=99999,  # Must be clamped to HARD_MAX_CHARS_CEILING (7500)
    )
    sid = "sess-guardrails"
    store.add_pin(sid, "Keep pins bounded.", source="user", max_tokens=10000)

    # Guardrail #2: skip background/synthetic platforms and missing session_id
    for plat in ("subagent", "curator", "cron", "webhook", "SUBAGENT"):
        assert engine.on_pre_llm_call(session_id=sid, is_first_turn=True, platform=plat) is None
    assert engine.on_pre_llm_call(session_id="", is_first_turn=True, platform="desktop") is None
    assert engine.on_pre_llm_call(session_id=None, is_first_turn=True, platform="desktop") is None

    # Guardrail #3: hard character ceiling <= 7500 (strictly below Hermes's 10,000-char spill limit)
    for i in range(40):
        store.add_pin(sid, f"Constraint #{i}: " + ("important detail " * 25), source="user", max_tokens=10000)

    injected = engine.on_pre_llm_call(session_id=sid, is_first_turn=True, platform="desktop")
    assert injected is not None
    assert len(injected["context"]) <= 7500
    assert "more pins omitted for size" in injected["context"]
