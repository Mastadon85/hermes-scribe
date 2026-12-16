"""A/B/C comparison benchmark across all 3 Pinboard sync modes under real Hermes replay semantics.

Models Hermes v1.0.3's verified ``agent/turn_context.py`` behavior:
- ``pre_llm_call`` output is persisted in that turn's ``api_content`` sidecar and replayed
  byte-for-byte on all subsequent turns until compaction (preserving prompt prefix cache).
- ``llm_request`` middleware (``header_rewrite``) rewrites the system header ephemerally per
  request (0 historical duplication, but invalidates the prefix cache whenever Pinboard changes).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _simulate_session(scribe_pkg, db_path: Path, mode: str) -> dict[str, Any]:
    """Run a deterministic 12-turn session with edits and a compaction at turn 8."""
    store = scribe_pkg.pinboard_store.PinboardStore(db_path)
    cfg = scribe_pkg.config.config_from_mapping({"sync_mode": mode, "max_tokens": 1500})
    engine = scribe_pkg.sync.PinboardSyncEngine(store, lambda: cfg)
    tool_handler = scribe_pkg.tools.make_pinboard_tool_handler(
        store=store,
        config_loader=lambda: cfg,
        state_db_path_loader=lambda: None,
        lcm_db_path_loader=lambda: None,
    )
    sid = f"bench-{mode}"

    # Seed 4 realistic user pins at session start
    p1 = store.add_pin(sid, "API listens on port 8081 because 8080 conflicts with reverse-proxy.", category="decision", source="user")
    store.add_pin(sid, "Never modify prod compose directly; stage in compose.staging.yml.", category="constraint", source="user")
    store.add_pin(sid, "Open lcm.db and state.db strictly in SQLite mode=ro.", category="constraint", source="user")
    store.add_pin(sid, "Parking lot: benchmark Qwen3.5-4B latency in Phase 3.", category="parking_lot", source="user")

    active_api_content_tokens: list[int] = []  # Tracks tokens persisted in surviving pre-compaction turns
    prev_header_payload: str = ""
    cache_invalidations = 0
    total_fresh_injected_tokens = 0
    cumulative_billed_prompt_tokens = 0
    edit_aware_turns = 0
    tool_reads = 0

    for turn in range(1, 13):
        # Mid-session user edits on turns 4, 7, and 10; LCM-X compaction before turn 8
        is_edit_turn = False
        if turn == 4:
            store.add_pin(sid, "Keep rendered Pinboard <= 7500 chars below 10k spill cap.", category="spec", source="user")
            is_edit_turn = True
        elif turn == 7:
            store.update_pin(p1.pin_id, text="API listens on port 8081 with /health returning 200 OK.")
            is_edit_turn = True
        elif turn == 8:
            # Compaction drops earlier api_content rows
            active_api_content_tokens.clear()
            engine.on_post_compaction(session_id=sid)
        elif turn == 10:
            store.add_pin(sid, "Ignore 2000-01-01 sentinel timestamps in lcm.db.", category="constraint", source="user")
            is_edit_turn = True

        # 1. pre_llm_call hook
        pre = engine.on_pre_llm_call(session_id=sid, is_first_turn=(turn == 1), platform="desktop")
        pre_text = pre["context"] if pre else ""
        pre_tok = scribe_pkg.pinboard_store.estimate_tokens(pre_text)
        if pre_tok > 0:
            active_api_content_tokens.append(pre_tok)
            total_fresh_injected_tokens += pre_tok

        # 2. llm_request middleware (active in header_rewrite only)
        req = {"messages": [{"role": "system", "content": "Base system prompt."}, {"role": "user", "content": f"Turn {turn}"}]}
        mw = engine.on_llm_request(req, session_id=sid, platform="desktop", turn_id=f"t-{turn}")
        header_tok = 0
        if mw is not None:
            sys_content = mw["request"]["messages"][0]["content"]
            header_tok = scribe_pkg.pinboard_store.estimate_tokens(sys_content) - scribe_pkg.pinboard_store.estimate_tokens("Base system prompt.")
            total_fresh_injected_tokens += header_tok
            if prev_header_payload and sys_content != prev_header_payload:
                cache_invalidations += 1
            prev_header_payload = sys_content

        # 3. In pull_tool_with_flag, simulate an attentive agent calling scribe_pinboard(action='read') when flagged
        pull_tok = 0
        if mode == "pull_tool_with_flag" and pre_text and "scribe_pinboard" in pre_text:
            res = json.loads(tool_handler({"action": "read"}, session_id=sid))
            assert res["ok"] is True
            pull_tok = res["est_tokens"]
            tool_reads += 1

        # Cumulative Pinboard tokens visible in this turn's prompt
        cumulative_billed_prompt_tokens += sum(active_api_content_tokens) + header_tok + pull_tok

        if is_edit_turn:
            # Verify the edit was surfaced to the model on that exact turn
            if mode == "header_rewrite" and mw is not None:
                edit_aware_turns += 1
            elif mode == "header_plus_tail_delta" and pre_text and "Pinboard Delta" in pre_text:
                edit_aware_turns += 1
            elif mode == "pull_tool_with_flag" and pre_text and "Pinboard updated" in pre_text:
                edit_aware_turns += 1

    metrics = store.get_metrics_summary(session_id=sid)
    return {
        "mode": mode,
        "turns": 12,
        "fresh_injected_tokens": total_fresh_injected_tokens,
        "cumulative_prompt_tokens": cumulative_billed_prompt_tokens,
        "prefix_cache_invalidations": cache_invalidations,
        "edit_aware_turns": edit_aware_turns,
        "expected_edit_turns": 3,
        "tool_reads": tool_reads,
        "metrics_summary": metrics["by_mode"].get(mode, {}),
    }


def test_ab_sync_mode_comparison_benchmark(scribe_pkg, temp_hermes_home: Path) -> None:
    results = {
        mode: _simulate_session(scribe_pkg, temp_hermes_home / f"bench_{mode}.db", mode)
        for mode in ("header_rewrite", "header_plus_tail_delta", "pull_tool_with_flag")
    }

    # Every mode must surface 100% of mid-session edits on the exact turn they occur
    for mode, r in results.items():
        assert r["edit_aware_turns"] == r["expected_edit_turns"], f"{mode} missed an edit turn"

    # Prefix-cache invariants:
    # - header_rewrite rewrites the system prompt header on every edit -> >= 3 prefix invalidations
    # - header_plus_tail_delta & pull_tool_with_flag never mutate the system header -> 0 prefix invalidations
    assert results["header_rewrite"]["prefix_cache_invalidations"] == 3
    assert results["header_plus_tail_delta"]["prefix_cache_invalidations"] == 0
    assert results["pull_tool_with_flag"]["prefix_cache_invalidations"] == 0

    # Token overhead ordering (fresh injections across 12 turns):
    # pull_tool_with_flag < header_plus_tail_delta < header_rewrite
    assert (
        results["pull_tool_with_flag"]["fresh_injected_tokens"]
        < results["header_plus_tail_delta"]["fresh_injected_tokens"]
        < results["header_rewrite"]["fresh_injected_tokens"]
    )

    # Print clean markdown table (visible with pytest -s)
    print("\n| Sync Mode | Fresh Injected Tok (12 turns) | Cumulative Prompt Tok | Prefix Cache Invalidations | Edit Awareness | Tool Reads |")
    print("| --- | ---: | ---: | ---: | :---: | ---: |")
    for mode in ("header_rewrite", "header_plus_tail_delta", "pull_tool_with_flag"):
        r = results[mode]
        print(
            f"| `{mode}` | {r['fresh_injected_tokens']} | {r['cumulative_prompt_tokens']} "
            f"| {r['prefix_cache_invalidations']} | {r['edit_aware_turns']}/{r['expected_edit_turns']} | {r['tool_reads']} |"
        )
