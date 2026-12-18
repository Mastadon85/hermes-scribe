"""Offline tests for v0.2 telemetry aggregation (/telemetry) and Issue #9 headline cleanup."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from test_tools_and_api import FakePluginContext


def _create_telemetry_lcm_db(
    lcm_path: Path,
    *,
    session_id: str,
    leaf_specs: list[tuple[int, float, float, int, int, int, str]],
    rollup_specs: list[tuple[int, list[int], int, int, float, float, str]] | None = None,
) -> None:
    """Create a synthetic lcm.db for telemetry math & sentinel/clamping tests.

    leaf_specs: [(node_id, start_ts, end_ts, raw_tokens, summary_tokens, msg_count, summary_text)]
    rollup_specs: [(node_id, child_ids, summary_tokens, child_sum_tokens, start_ts, end_ts, summary_text)]
    """
    if lcm_path.exists():
        lcm_path.unlink()
    conn = sqlite3.connect(str(lcm_path))
    conn.executescript(
        """
        CREATE TABLE messages (
            store_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            timestamp REAL NOT NULL,
            observed_at REAL
        );
        CREATE TABLE occurrence_bindings (
            occ_id INTEGER PRIMARY KEY AUTOINCREMENT,
            lineage TEXT NOT NULL,
            ordinal INTEGER,
            store_id INTEGER,
            identity_digest BLOB NOT NULL,
            stamp TEXT,
            disposition TEXT NOT NULL
        );
        CREATE TABLE summary_nodes (
            node_id INTEGER PRIMARY KEY,
            session_id TEXT NOT NULL,
            depth INTEGER NOT NULL DEFAULT 0,
            summary TEXT NOT NULL,
            token_count INTEGER DEFAULT 0,
            source_token_count INTEGER DEFAULT 0,
            source_ids TEXT NOT NULL DEFAULT '[]',
            source_type TEXT NOT NULL DEFAULT 'messages',
            created_at REAL NOT NULL,
            earliest_at REAL,
            latest_at REAL,
            expand_hint TEXT DEFAULT ''
        );
        """
    )

    next_store_id = 1
    for node_id, start_ts, end_ts, raw_tok, sum_tok, msg_count, summary in leaf_specs:
        sids: list[int] = []
        for idx in range(msg_count):
            sid = next_store_id
            next_store_id += 1
            if msg_count <= 1:
                ts = start_ts
            else:
                ts = start_ts + ((end_ts - start_ts) * idx / (msg_count - 1))
            conn.execute(
                "INSERT INTO messages (store_id, session_id, role, content, timestamp, observed_at) VALUES (?, ?, 'user', ?, ?, ?)",
                (sid, session_id, f"msg {sid}", ts, ts),
            )
            conn.execute(
                "INSERT INTO occurrence_bindings (lineage, ordinal, store_id, identity_digest, stamp, disposition) VALUES (?, ?, ?, ?, ?, 'stored')",
                (session_id, sid * 10, sid, f"d{sid}".encode(), str(ts)),
            )
            sids.append(sid)
        conn.execute(
            """
            INSERT INTO summary_nodes
                (node_id, session_id, depth, summary, token_count, source_token_count, source_ids, source_type, created_at, earliest_at, latest_at)
            VALUES (?, ?, 0, ?, ?, ?, ?, 'messages', ?, ?, ?)
            """,
            (node_id, session_id, summary, sum_tok, raw_tok, json.dumps(sids), end_ts, start_ts, end_ts),
        )

    for node_id, child_ids, sum_tok, child_sum_tok, start_ts, end_ts, summary in (rollup_specs or []):
        conn.execute(
            """
            INSERT INTO summary_nodes
                (node_id, session_id, depth, summary, token_count, source_token_count, source_ids, source_type, created_at, earliest_at, latest_at)
            VALUES (?, ?, 1, ?, ?, ?, ?, 'nodes', ?, ?, ?)
            """,
            (node_id, session_id, summary, sum_tok, child_sum_tok, json.dumps(child_ids), end_ts, start_ts, end_ts),
        )

    conn.commit()
    conn.close()


def test_headline_skip_list_covers_all_seven_observed_generic_labels(scribe_pkg) -> None:
    dh = scribe_pkg.lcm_reader.derive_headline

    cases = [
        ("## User goal\n- Retire legacy cron dispatcher cleanly.", "Retire legacy cron dispatcher cleanly."),
        ("### Completed (this session)\n- Merged execution guard PR.", "Merged execution guard PR."),
        ("## Active Focus\n- Corporate events pipeline cutover.", "Corporate events pipeline cutover."),
        ("**Active decisions & commitments**\n- Keep lcm.db strictly read-only.", "Keep lcm.db strictly read-only."),
        ("### Compressed conversation state\n- All 533 unit tests green.", "All 533 unit tests green."),
        ("## Commands / state\n- Ran pytest across staging branch.", "Ran pytest across staging branch."),
        ("### Historical Task Snapshot\n- Port 8081 migration completed.", "Port 8081 migration completed."),
        ("Active Focus: Corporate Events Pipeline", "Corporate Events Pipeline"),
        ("User goal: Migrate gateway off port 8080", "Migrate gateway off port 8080"),
    ]
    for summary, expected in cases:
        assert dh(summary) == expected


def test_telemetry_math_clamping_sentinels_and_d0_warning(scribe_pkg, temp_hermes_home: Path) -> None:
    session_id = "sess-telemetry-001"
    base_ts = 1797450000.0
    # 10 Depth-0 leaves:
    # - Node 1: 6 min (21,900 -> 1,500 tok, 4 msgs)
    # - Node 2: 10 seconds -> MUST clamp duration_min to 1.0 (12,000 raw -> 12,000 tok/min, NOT 72,000!)
    # - Node 3: 2000-01-01 sentinel timestamp -> MUST be excluded from velocity/cadence (tok_per_min=None)
    # - Nodes 4..10: 10 min each (20,000 -> 1,000 tok, 4 msgs)
    leaf_specs = [
        (1, base_ts, base_ts + 360.0, 21900, 1500, 4, "## User goal\n- First concrete chunk"),
        (2, base_ts + 400.0, base_ts + 410.0, 12000, 600, 2, "### Active Focus\n- Fast tool burst"),
        (3, 946684800.0, 946684800.0, 15000, 750, 3, "## Commands / state\n- Sentinel timestamp chunk"),
    ]
    for i in range(4, 11):
        t_start = base_ts + (i * 600.0)
        leaf_specs.append((i, t_start, t_start + 600.0, 20000, 1000, 4, f"Active Focus: Sprint item {i}"))

    lcm_path = temp_hermes_home / "lcm.db"
    _create_telemetry_lcm_db(lcm_path, session_id=session_id, leaf_specs=leaf_specs)

    reader = scribe_pkg.LcmSessionNotesReader(lcm_path)
    tel = reader.get_session_telemetry(session_id)
    assert tel is not None
    assert tel["node_count"] == 10
    assert tel["frontier_count"] == 10
    assert tel["total_raw_tokens"] == 21900 + 12000 + 15000 + 7 * 20000
    assert tel["frontier_summary_tokens"] == 1500 + 600 + 750 + 7 * 1000
    assert tel["reclaimed_tokens"] == tel["total_raw_tokens"] - tel["frontier_summary_tokens"]
    assert tel["compression_ratio"] == round(tel["total_raw_tokens"] / tel["frontier_summary_tokens"], 1)
    assert tel["depth_counts"] == {"d0": 10, "d1": 0, "d2_plus": 0}
    assert tel["d0_rollup_warning"] is True
    # Median cadence ignores short/long outliers (durations: 6m, 0.167m, 7x 10m -> median 10.0m)
    assert tel["cadence"]["avg_min"] == 10.0

    by_id = {pt["node_id"]: pt for pt in tel["series"]}
    # Node 2 clamped to 1.0 min -> 12000 tok/min (not 72000)
    assert by_id[2]["duration_min"] == 1.0
    assert by_id[2]["tok_per_min"] == 12000.0
    assert tel["peak_burn"]["node_id"] == 2
    assert tel["peak_burn"]["tok_per_min"] == 12000.0

    # Node 3 sentinel excluded from velocity & timestamps
    assert by_id[3]["start_ts"] is None
    assert by_id[3]["end_ts"] is None
    assert by_id[3]["duration_min"] is None
    assert by_id[3]["tok_per_min"] is None
    assert by_id[3]["headline"] == "Sentinel timestamp chunk"

    # Now add a Depth-1 rollup over nodes 1..4: warning clears and raw tokens are NOT double-counted
    _create_telemetry_lcm_db(
        lcm_path,
        session_id=session_id,
        leaf_specs=leaf_specs,
        rollup_specs=[(100, [1, 2, 3, 4], 1200, 3850, base_ts, base_ts + 3000.0, "Rollup arc 1")],
    )
    tel2 = reader.get_session_telemetry(session_id)
    assert tel2 is not None
    assert tel2["depth_counts"] == {"d0": 10, "d1": 1, "d2_plus": 0}
    assert tel2["frontier_depth_counts"] == {"d0": 6, "d1": 1, "d2_plus": 0}
    assert tel2["d0_rollup_warning"] is False
    # Total raw tokens stay identical (rollup's child_sum_tok=3850 is NOT double-counted!)
    assert tel2["total_raw_tokens"] == tel["total_raw_tokens"]
    # Frontier summary tokens drop from (1500+600+750+1000=3850) to 1200 for those 4 leaves!
    assert tel2["frontier_summary_tokens"] == 1200 + 6 * 1000


def test_telemetry_endpoint_missing_lcm_db_degrades_gracefully(scribe_pkg, temp_hermes_home: Path) -> None:
    ctx = FakePluginContext(hermes_home=temp_hermes_home)
    scribe_pkg.register(ctx)
    rt = scribe_pkg.ensure_runtime(hermes_home=temp_hermes_home)

    # Seed Pinboard + sync metrics with NO lcm.db present
    rt.store.add_pin("sess-solo", "Stage all edits in staging compose", category="constraint", source="user")
    rt.store.add_pin("sess-solo", "API listens on port 8081", category="decision", source="agent")
    done = rt.store.add_pin("sess-solo", "Old checked task", category="parking_lot", source="auto")
    rt.store.check_pin(done.pin_id, actor="agent", reason="Completed")

    # Simulate 5 turns in header_plus_tail_delta: 1 full_inject + 3 noop + 1 delta_inject => 4/5 = 80% clean
    rt.store.record_metric(session_id="sess-solo", sync_mode="header_plus_tail_delta", event_type="full_inject", injected_tokens_est=120, active_pin_count=2, pinboard_version=1)
    for _ in range(3):
        rt.store.record_metric(session_id="sess-solo", sync_mode="header_plus_tail_delta", event_type="noop", injected_tokens_est=0, active_pin_count=2, pinboard_version=1)
    rt.store.record_metric(session_id="sess-solo", sync_mode="header_plus_tail_delta", event_type="delta_inject", injected_tokens_est=25, active_pin_count=2, pinboard_version=2)

    import importlib.util

    api_path = Path(__file__).resolve().parent.parent / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("test_telemetry_plugin_api", api_path)
    assert spec and spec.loader
    plugin_api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin_api)

    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/hermes-scribe")
    client = TestClient(app)

    resp = client.get("/api/plugins/hermes-scribe/telemetry", params={"session_id": "sess-solo"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["lcm"] is None
    assert body["pinboard"]["active_count"] == 2
    assert body["pinboard"]["checked_count"] == 1
    assert body["pinboard"]["by_source"]["user"]["count"] == 1
    assert body["pinboard"]["by_source"]["agent"]["count"] == 1
    assert body["pinboard"]["by_category"]["constraint"]["count"] == 1
    assert body["sync"]["turn_count"] == 5
    assert body["sync"]["cache_clean_turns"] == 4
    assert body["sync"]["cache_clean_pct"] == 80.0
    assert body["sync"]["avg_injected_tokens_per_turn"] == 29.0
    assert body["sync"]["est_tokens_saved"] > 0
