"""Unit tests for v0.2 Whiteboard Hygiene:
- Idempotent SQLite schema migration on legacy pinboard.db
- Autonomous agent check/uncheck on user pins (with checked_by/checked_reason)
- Hard-delete (remove/unpin) still blocked on user pins
- Queryable Checked archive via tool read(status="checked", query=...) & REST API
- Budget reclamation on check & budget check on uncheck
- Delta/flag sync on check/uncheck, checked count in header, and 75% budget-pressure nudge
- Bulk clear_checked endpoint
- LCM-X reader child_node_ids for Tab 2 DAG Tree view
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_dashboard_api():
    spec = importlib.util.spec_from_file_location("test_scribe_api_v02", REPO_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_idempotent_schema_migration_preserves_legacy_pins(scribe_pkg: Any, tmp_path: Path) -> None:
    db_path = tmp_path / "plugin-data" / "hermes-scribe" / "pinboard.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # Create a legacy v0.1 pinboard_items table WITHOUT status/checked_* columns.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE pinboard_items (
            pin_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            text TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'note',
            source TEXT NOT NULL DEFAULT 'user',
            priority INTEGER NOT NULL DEFAULT 3,
            source_msg_id INTEGER NULL,
            source_message_uid TEXT NULL,
            source_node_id INTEGER NULL,
            active INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO pinboard_items
            (pin_id, session_id, text, category, source, priority, active, version, created_at, updated_at)
        VALUES
            ('pin_legacy01', 'sess-mig', 'Keep TEI on port 8085.', 'constraint', 'user', 3, 1, 1, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    # Open with PinboardStore twice to prove migration is idempotent and lossless.
    store1 = scribe_pkg.PinboardStore(db_path)
    store2 = scribe_pkg.PinboardStore(db_path)

    items = store2.list_items("sess-mig", status="active")
    assert len(items) == 1
    assert items[0].pin_id == "pin_legacy01"
    assert items[0].text == "Keep TEI on port 8085."
    assert items[0].status == "active"
    assert items[0].checked_at is None
    assert items[0].checked_by is None
    assert items[0].checked_reason is None

    # Verify new columns exist in SQLite table_info.
    check_conn = sqlite3.connect(str(db_path))
    cols = {r[1] for r in check_conn.execute("PRAGMA table_info(pinboard_items)").fetchall()}
    check_conn.close()
    assert {"status", "checked_at", "checked_by", "checked_reason"}.issubset(cols)
    assert store1.count_checked("sess-mig") == 0


def test_agent_can_check_and_uncheck_user_pins_but_cannot_hard_delete(
    scribe_pkg: Any, temp_hermes_home: Path
) -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    rt = scribe_pkg.ScribeRuntime(
        hermes_home=temp_hermes_home,
        event_broadcaster=lambda ev, payload: events.append((ev, payload)),
    )
    sid = "sess-hygiene-01"
    user_pin = rt.store.add_pin(sid, "Finish migrating OAuth callback to PKCE.", category="spec", source="user")

    # 1. Agent checks off the USER pin via action="resolve" (alias for "check") with reason.
    check_res = json.loads(
        rt.tool_handler(
            {"action": "resolve", "pin_id": user_pin.pin_id, "reason": "PKCE migration merged and verified"},
            session_id=sid,
        )
    )
    assert check_res["ok"] is True
    assert check_res["action"] == "check"
    assert check_res["item"]["status"] == "checked"
    assert check_res["item"]["checked_by"] == "agent"
    assert check_res["item"]["checked_reason"] == "PKCE migration merged and verified"
    assert check_res["item"]["checked_at"] is not None
    assert check_res["active_count"] == 0
    assert check_res["checked_count"] == 1
    assert any(ev == "pinboard_updated" and data.get("action") == "check" for ev, data in events)

    # 2. Agent queries the checked archive by substring (matching text OR checked_reason).
    read_checked = json.loads(
        rt.tool_handler({"action": "read", "status": "checked", "query": "pkce"}, session_id=sid)
    )
    assert read_checked["ok"] is True
    assert len(read_checked["items"]) == 1
    assert read_checked["items"][0]["pin_id"] == user_pin.pin_id
    assert read_checked["checked_count"] == 1

    read_by_reason = json.loads(
        rt.tool_handler({"action": "read", "status": "checked", "query": "merged and verified"}, session_id=sid)
    )
    assert len(read_by_reason["items"]) == 1

    read_miss = json.loads(
        rt.tool_handler({"action": "read", "status": "checked", "query": "nonexistent"}, session_id=sid)
    )
    assert read_miss["items"] == []

    # 3. Hard-delete (remove / unpin) on USER pin is STILL blocked without confirm_user_pin=True!
    del_blocked = json.loads(
        rt.tool_handler({"action": "remove", "pin_id": user_pin.pin_id}, session_id=sid)
    )
    assert del_blocked["ok"] is False
    assert del_blocked["code"] == "user_pin_protected"

    # 4. Agent unchecks (reopens) the user pin cleanly.
    uncheck_res = json.loads(
        rt.tool_handler({"action": "reopen", "pin_id": user_pin.pin_id}, session_id=sid)
    )
    assert uncheck_res["ok"] is True
    assert uncheck_res["action"] == "uncheck"
    assert uncheck_res["item"]["status"] == "active"
    assert uncheck_res["item"]["checked_at"] is None
    assert uncheck_res["item"]["checked_by"] is None
    assert uncheck_res["item"]["checked_reason"] is None
    assert uncheck_res["active_count"] == 1
    assert uncheck_res["checked_count"] == 0


def test_budget_reclamation_on_check_and_75pct_nudge(scribe_pkg: Any, temp_hermes_home: Path) -> None:
    rt = scribe_pkg.ScribeRuntime(
        hermes_home=temp_hermes_home,
        config_overrides={"sync_mode": "header_plus_tail_delta", "max_tokens": 100},
    )
    sid = "sess-budget-75"

    # Pin ~82 tokens (> 75% of 100 max_tokens).
    big_text = "A" * 300  # ~75 + header overhead ~= 80-82 tokens
    big_pin = rt.store.add_pin(sid, big_text, category="spec", source="user", max_tokens=100)
    assert rt.store.session_snapshot(sid, max_tokens=100)["est_tokens"] > 75

    # pre_llm_call on Turn 1 includes full Pinboard AND the 75% budget-pressure 1-line hint.
    t1 = rt.sync.on_pre_llm_call(session_id=sid, is_first_turn=True)
    assert t1 is not None
    assert "[Active Pinboard" in t1["context"]
    assert "Pinboard budget notice:" in t1["context"]
    assert 'action="check"' in t1["context"]

    # Unchanged Turn 2 should NOT spam the budget notice again for the same version.
    t2 = rt.sync.on_pre_llm_call(session_id=sid, is_first_turn=False)
    assert t2 is None

    # Adding another 40-token pin fails while big_pin is active.
    with pytest.raises(scribe_pkg.pinboard_store.PinboardBudgetError):
        rt.store.add_pin(sid, "B" * 160, category="note", source="user", max_tokens=100)

    # Check off big_pin -> budget is reclaimed immediately!
    rt.store.check_pin(big_pin.pin_id, actor="agent", reason="Completed spec review")
    snap_after_check = rt.store.session_snapshot(sid, max_tokens=100)
    assert snap_after_check["est_tokens"] == 0
    assert snap_after_check["active_count"] == 0
    assert snap_after_check["checked_count"] == 1

    # Now the 40-token pin succeeds cleanly.
    small_pin = rt.store.add_pin(sid, "B" * 160, category="note", source="user", max_tokens=100)
    assert small_pin.status == "active"

    # Turn 3 emits a delta showing the checked-off pin (with agent reason) and the new pin,
    # and NO budget-pressure notice because active tokens are now ~45 (< 75).
    t3 = rt.sync.on_pre_llm_call(session_id=sid, is_first_turn=False)
    assert t3 is not None
    assert "[Pinboard Delta" in t3["context"]
    assert "1 active · 1 checked" in t3["context"]
    assert "- Checked off:" in t3["context"]
    assert "Completed spec review" in t3["context"]
    assert "Pinboard budget notice:" not in t3["context"]

    # Trying to uncheck big_pin while small_pin (~45 tok) is active exceeds 100 tok budget.
    with pytest.raises(scribe_pkg.pinboard_store.PinboardBudgetError):
        rt.store.uncheck_pin(big_pin.pin_id, max_tokens=100)


def test_header_checked_count_isolation_and_pull_flag_on_check(
    scribe_pkg: Any, temp_hermes_home: Path
) -> None:
    rt = scribe_pkg.ScribeRuntime(
        hermes_home=temp_hermes_home,
        config_overrides={"sync_mode": "header_plus_tail_delta", "max_tokens": 1500},
    )
    sid = "sess-isolation"
    p_keep = rt.store.add_pin(sid, "Active constraint: port 8081.", category="constraint", source="user")
    p_done = rt.store.add_pin(sid, "Old secret draft detail that must NOT appear when checked.", category="note", source="agent")
    rt.store.check_pin(p_done.pin_id, actor="agent", reason="Superseded")

    # Full render injects ONLY active pin and mentions checked count in header.
    t1 = rt.sync.on_pre_llm_call(session_id=sid, is_first_turn=True)
    assert t1 is not None
    assert p_keep.text in t1["context"]
    assert p_done.text not in t1["context"]
    assert "1 active · 1 checked" in t1["context"]
    assert 'scribe_pinboard(action="read", status="checked")' in t1["context"]

    # Switch to pull_tool_with_flag and verify unchecking bumps version and emits pull flag.
    rt.set_sync_mode("pull_tool_with_flag")
    rt.store.mark_injected(sid, rt.store.get_session_state(sid).current_version, clear_full_refresh=True)
    assert rt.sync.on_pre_llm_call(session_id=sid, is_first_turn=False) is None

    rt.store.uncheck_pin(p_done.pin_id)
    flag_turn = rt.sync.on_pre_llm_call(session_id=sid, is_first_turn=False)
    assert flag_turn is not None
    assert "2 active pins" in flag_turn["context"]


def test_rest_api_check_uncheck_clear_checked_and_child_node_ids(
    scribe_pkg: Any, temp_hermes_home: Path, synthetic_state_db: Path, synthetic_lcm_db: Path
) -> None:
    del synthetic_state_db, synthetic_lcm_db
    scribe_pkg.ensure_runtime(hermes_home=temp_hermes_home, force_new=True)
    api = _load_dashboard_api()

    sid = "sess-demo-001"
    p1 = api.post_pinboard_pin({"session_id": sid, "text": "Task one complete.", "category": "note"})["item"]
    p2 = api.post_pinboard_pin({"session_id": sid, "text": "Keep WAL mode.", "category": "constraint"})["item"]

    # Check p1 via REST.
    chk = api.post_check_pinboard_pin(p1["pin_id"], {"reason": "Done in PR #12", "actor": "user"})
    assert chk["ok"] is True
    assert chk["item"]["status"] == "checked"
    assert chk["pinboard"]["active_count"] == 1
    assert chk["pinboard"]["checked_count"] == 1

    # GET /pinboard returns active items + checked_items in one call.
    snap = api.get_pinboard(session_id=sid, category=None, status="active", query=None)
    assert len(snap["items"]) == 1
    assert snap["items"][0]["pin_id"] == p2["pin_id"]
    assert len(snap["checked_items"]) == 1
    assert snap["checked_items"][0]["pin_id"] == p1["pin_id"]

    # Uncheck p1, then check again and bulk clear_checked.
    unchk = api.post_uncheck_pinboard_pin(p1["pin_id"])
    assert unchk["item"]["status"] == "active"
    assert unchk["pinboard"]["checked_count"] == 0

    api.post_check_pinboard_pin(p1["pin_id"], {"reason": "Archived"})
    cleared = api.post_clear_checked_pins({"session_id": sid})
    assert cleared["ok"] is True
    assert cleared["deleted"] == 1
    assert cleared["pinboard"]["checked_count"] == 0
    assert cleared["pinboard"]["active_count"] == 1

    # Verify lcm_reader returns child_node_ids for Tab 2 DAG Tree view.
    notes_res = api.get_session_notes(session_id=sid, depth=None)
    by_id = {n["node_id"]: n for n in notes_res["notes"]}
    assert by_id[30]["depth"] == 1
    assert by_id[30]["child_node_ids"] == [20, 10]
    assert by_id[10]["child_node_ids"] == []
    assert by_id[20]["child_node_ids"] == []


def test_legacy_scratchpad_db_auto_migrates_to_pinboard_db(scribe_pkg: Any, tmp_path: Path) -> None:
    data_dir = tmp_path / "plugin-data" / "hermes-scribe"
    data_dir.mkdir(parents=True, exist_ok=True)
    legacy_db = data_dir / "scratchpad.db"

    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE scratchpad_items (
            pin_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            text TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'note',
            source TEXT NOT NULL DEFAULT 'user',
            priority INTEGER NOT NULL DEFAULT 3,
            source_msg_id INTEGER NULL,
            source_message_uid TEXT NULL,
            source_node_id INTEGER NULL,
            active INTEGER NOT NULL DEFAULT 1,
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE scratchpad_session_state (
            session_id TEXT PRIMARY KEY,
            current_version INTEGER NOT NULL DEFAULT 0,
            last_injected_version INTEGER NOT NULL DEFAULT 0,
            needs_full_refresh INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE sync_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            sync_mode TEXT NOT NULL,
            turn_index INTEGER NOT NULL DEFAULT 0,
            event_type TEXT NOT NULL,
            injected_tokens_est INTEGER NOT NULL DEFAULT 0,
            active_pin_count INTEGER NOT NULL DEFAULT 0,
            scratchpad_version INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        INSERT INTO scratchpad_items
            (pin_id, session_id, text, category, source, priority, active, version, created_at, updated_at)
        VALUES
            ('pin_old01', 'sess-old', 'Keep port 8081.', 'constraint', 'user', 3, 1, 2, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z');
        INSERT INTO scratchpad_session_state
            (session_id, current_version, last_injected_version, needs_full_refresh, updated_at)
        VALUES
            ('sess-old', 2, 1, 0, '2026-12-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    pinboard_db = data_dir / "pinboard.db"
    assert not pinboard_db.exists()
    store = scribe_pkg.PinboardStore(pinboard_db)
    assert pinboard_db.exists()
    items = store.list_items("sess-old", status="active")
    assert len(items) == 1
    assert items[0].pin_id == "pin_old01"
    assert items[0].text == "Keep port 8081."
    state = store.get_session_state("sess-old")
    assert state.current_version == 2
    assert state.last_injected_version == 1
