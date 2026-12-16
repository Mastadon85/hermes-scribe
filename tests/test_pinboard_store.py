"""Unit tests for pinboard_store.py (WAL mode, CRUD, priorities, budgets, delta versions)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest


def test_wal_mode_and_crud(scribe_pkg, temp_hermes_home: Path) -> None:
    store = scribe_pkg.pinboard_store.PinboardStore(
        temp_hermes_home / "plugin-data" / "hermes-scribe" / "pinboard.db"
    )
    conn = sqlite3.connect(str(store.db_path))
    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    conn.close()
    assert str(mode).lower() == "wal"

    sid = "sess-1"
    p_user = store.add_pin(
        sid,
        "API must stay on port 8081.",
        category="constraint",
        source="user",
        source_msg_id=1001,
        source_message_uid="11111111111111111111111111111111",
    )
    p_agent = store.add_pin(sid, "Check /health after restart.", category="note", source="agent")
    p_auto = store.add_pin(sid, "Observed TEI on 8085.", category="spec", source="auto")

    items = store.list_items(sid)
    assert [i.pin_id for i in items] == [p_user.pin_id, p_agent.pin_id, p_auto.pin_id]
    assert items[0].priority == 3
    assert items[1].priority == 2
    assert items[2].priority == 1
    assert items[0].source_msg_id == 1001
    assert items[0].source_message_uid == "11111111111111111111111111111111"

    # Filter by category
    constraints = store.list_items(sid, category="constraint")
    assert len(constraints) == 1 and constraints[0].pin_id == p_user.pin_id

    # Update increments session version and item version
    updated = store.update_pin(p_agent.pin_id, text="Verify /health returns 200.", category="decision")
    assert updated.text == "Verify /health returns 200."
    assert updated.category == "decision"
    assert updated.version == 4

    # Agent cannot unpin a user pin without confirm_user_pin=True
    with pytest.raises(PermissionError):
        store.unpin(p_user.pin_id, actor="agent", confirm_user_pin=False)

    # Agent can unpin its own pin
    removed = store.unpin(p_agent.pin_id, actor="agent")
    assert removed.active is False
    assert removed.version == 5

    # Delta lookup since version 3 returns both updated/unpinned changes
    changed = store.list_changed_since(sid, since_version=3)
    assert any(c.pin_id == p_agent.pin_id and not c.active for c in changed)


def test_budget_and_auto_pin_eviction_protects_user_pins(scribe_pkg, temp_hermes_home: Path) -> None:
    store = scribe_pkg.pinboard_store.PinboardStore(temp_hermes_home / "pinboard.db")
    BudgetErr = scribe_pkg.pinboard_store.PinboardBudgetError
    sid = "sess-budget"

    user_pin = store.add_pin(sid, "User invariant: never drop prod DB.", source="user", max_tokens=100)
    a1 = store.add_pin(sid, "Auto note 1", source="auto", max_tokens=100, max_auto_pins=2)
    a2 = store.add_pin(sid, "Auto note 2", source="auto", max_tokens=100, max_auto_pins=2)
    # 3rd auto pin evicts oldest auto pin (a1) while keeping user_pin untouched.
    a3 = store.add_pin(sid, "Auto note 3", source="auto", max_tokens=100, max_auto_pins=2)

    active_ids = {i.pin_id for i in store.list_items(sid)}
    assert user_pin.pin_id in active_ids
    assert a1.pin_id not in active_ids
    assert {a2.pin_id, a3.pin_id}.issubset(active_ids)

    # Exceeding token cap raises PinboardBudgetError cleanly
    with pytest.raises(BudgetErr) as exc_info:
        store.add_pin(sid, "x" * 600, source="agent", max_tokens=100)
    assert exc_info.value.max_tokens == 100
    assert exc_info.value.proposed_tokens > 100
