"""Unit tests for strictly read-only lcm_reader.py and provenance.py."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


def test_open_readonly_sqlite_refuses_writes(scribe_pkg, synthetic_lcm_db: Path) -> None:
    conn = scribe_pkg.lcm_reader.open_readonly_sqlite(synthetic_lcm_db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM summary_nodes")
    finally:
        conn.close()


def test_lcm_reader_filters_2000_sentinels_and_sorts_by_real_event_time(
    scribe_pkg, synthetic_lcm_db: Path, synthetic_state_db: Path
) -> None:
    reader = scribe_pkg.lcm_reader.LcmSessionNotesReader(
        synthetic_lcm_db, state_db_path=synthetic_state_db
    )
    res = reader.list_session_notes("sess-demo-001")
    assert res["available"] is True
    assert res["empty_reason"] is None
    notes = res["notes"]
    assert len(notes) == 3

    # Depth-0 node 20 (real observed_at=1797356100, ordinal=100) MUST sort BEFORE node 10 (1797356200, ordinal=300)
    # even though node 10 had a smaller node_id and BOTH had 2000-01-01 sentinels in earliest_at/latest_at!
    depth0 = [n for n in notes if n["depth"] == 0]
    assert [n["node_id"] for n in depth0] == [20, 10]
    assert depth0[0]["event_time_start"] == 1797356100.0
    assert depth0[0]["event_time_end"] == 1797356120.0
    # Node 10 message 4 had null observed_at + sentinel raw timestamp -> fell back to occurrence_bindings.stamp (1797356220.0)!
    assert depth0[1]["event_time_start"] == 1797356200.0
    assert depth0[1]["event_time_end"] == 1797356220.0
    assert depth0[0]["model"] == "gemini-2.5-flash-lite"
    assert depth0[0]["token_count"] == 150
    assert depth0[0]["source_token_count"] == 5400

    # Depth-1 rollup node 30 recursively resolves leaf messages [1, 2, 3, 4]
    # and sorts AFTER both leaf nodes (by completion time event_time_end=1797356220.0)!
    assert [n["node_id"] for n in notes] == [20, 10, 30]
    rollup = [n for n in notes if n["depth"] == 1][0]
    assert rollup["node_id"] == 30
    assert rollup["source_type"] == "nodes"
    assert rollup["direct_source_count"] == 2
    assert rollup["source_count"] == 4
    assert rollup["event_time_start"] == 1797356100.0
    assert rollup["event_time_end"] == 1797356220.0
    # Generic "Consolidated Rollup" heading is skipped for substantive topic below it
    assert "API runs on 8081" in rollup["headline"]


def test_derive_headline_skips_generic_labels_and_strips_prefixes(scribe_pkg) -> None:
    dh = scribe_pkg.lcm_reader.derive_headline
    assert dh("## Active Task\n- Implement #563 scrubber alignment in chat_view.dart") == (
        "Implement #563 scrubber alignment in chat_view.dart"
    )
    assert dh("## Arc-Level Outcomes\n- Standardized PR workflow for rusty4444/ares") == (
        "Standardized PR workflow for rusty4444/ares"
    )
    assert dh("## Current State: #562 Jump-to-Latest Fix\n- Status: done") == (
        "#562 Jump-to-Latest Fix"
    )


def test_recursive_source_turns_expansion_and_state_msg_id_join(
    scribe_pkg, synthetic_lcm_db: Path, synthetic_state_db: Path
) -> None:
    reader = scribe_pkg.lcm_reader.LcmSessionNotesReader(
        synthetic_lcm_db, state_db_path=synthetic_state_db
    )
    # Expanding depth-1 rollup node 30 walks -> nodes [20, 10] -> leaf store_ids [1, 2, 3, 4]
    expanded = reader.get_node_source_turns(30)
    assert expanded["available"] is True
    assert expanded["total"] == 4
    turns = expanded["turns"]
    assert [t["store_id"] for t in turns] == [1, 2, 3, 4]
    assert [t["msg_id"] for t in turns] == [1001, 1002, 1003, 1004]
    assert turns[0]["message_uid"] == "11111111111111111111111111111111"
    # None of the event_times may be the 2000-01-01 sentinel
    assert all(t["event_time"] and t["event_time"] > 946771200.0 for t in turns)
    # Parsed tool_calls on store_id=2
    assert isinstance(turns[1]["tool_calls"], list)
    assert turns[1]["tool_calls"][0]["function"]["name"] == "terminal"


def test_lcm_reader_graceful_empty_and_missing_db(scribe_pkg, temp_hermes_home: Path, synthetic_lcm_db: Path) -> None:
    # Missing DB degrades cleanly
    missing_reader = scribe_pkg.lcm_reader.LcmSessionNotesReader(temp_hermes_home / "does_not_exist.db")
    missing_res = missing_reader.list_session_notes("sess-demo-001")
    assert missing_res["available"] is False
    assert missing_res["notes"] == []
    assert missing_res["empty_reason"] == "lcm_db_not_found"

    # Existing DB, session with 0 summaries yet
    reader = scribe_pkg.lcm_reader.LcmSessionNotesReader(synthetic_lcm_db)
    empty_res = reader.list_session_notes("sess-brand-new-999")
    assert empty_res["available"] is True
    assert empty_res["notes"] == []
    assert empty_res["empty_reason"] == "no_summaries_yet"


def test_lcm_reader_normalizes_blank_model_and_filters_epoch0_sentinels(
    scribe_pkg, synthetic_lcm_db: Path
) -> None:
    """Blank/whitespace model strings normalize to None (no empty badge) and epoch-0 is filtered."""
    conn = sqlite3.connect(str(synthetic_lcm_db))
    conn.execute(
        """
        INSERT INTO summary_nodes
            (node_id, session_id, depth, summary, token_count, source_token_count, source_ids, source_type, created_at, earliest_at, latest_at, expand_hint)
        VALUES (40, 'sess-epoch0', 0, 'Summary with blank model and epoch-0 provenance.', 90, 2000, '[]', 'messages', 1797357000.0, 0.0, 0.0, '')
        """
    )
    conn.execute(
        "INSERT INTO summary_node_provenance (node_id, escalation_level, model, created_at) VALUES (40, 0, '   ', 0.0)"
    )
    conn.commit()
    conn.close()

    reader = scribe_pkg.lcm_reader.LcmSessionNotesReader(synthetic_lcm_db)
    res = reader.list_session_notes("sess-epoch0")
    assert res["available"] is True
    assert len(res["notes"]) == 1
    note = res["notes"][0]
    assert note["model"] is None
    # Epoch-0 (0.0) in earliest_at/latest_at was rejected -> fell back to real created_at (1797357000.0)
    assert note["event_time_start"] == 1797357000.0
    assert note["event_time_end"] == 1797357000.0


def test_snippet_provenance_resolution_state_and_lcm_fallback(
    scribe_pkg, synthetic_state_db: Path, synthetic_lcm_db: Path
) -> None:
    # Resolves from state.db with global msg_id + durable 32-hex message_uid
    prov = scribe_pkg.provenance.resolve_snippet_provenance(
        session_id="sess-demo-001",
        snippet="always stage in compose.staging.yml",
        state_db_path=synthetic_state_db,
        lcm_db_path=synthetic_lcm_db,
    )
    assert prov.msg_id == 1003
    assert prov.message_uid == "33333333333333333333333333333333"
    assert prov.source_db == "state.db"

    # Fallback to lcm.db when state.db is absent (still attaches canonical 32-hex message_uid!)
    prov_lcm = scribe_pkg.provenance.resolve_snippet_provenance(
        session_id="sess-demo-001",
        snippet="conflicts with reverse-proxy",
        state_db_path=None,
        lcm_db_path=synthetic_lcm_db,
    )
    assert prov_lcm.msg_id is None
    assert prov_lcm.message_uid == "11111111111111111111111111111111"
    assert prov_lcm.source_db == "lcm.db"
