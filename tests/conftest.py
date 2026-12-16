"""Shared offline pytest fixtures for hermes-scribe.

Loads the repository root as a proper package (``hermes_scribe``) matching Hermes's
directory-plugin loading semantics, and builds isolated temporary ``HERMES_HOME``
fixtures with synthetic ``lcm.db`` and ``state.db`` databases.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_scribe_package():
    """Import the repository root as package ``hermes_scribe``."""
    pkg_name = "hermes_scribe"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        REPO_ROOT / "__init__.py",
        submodule_search_locations=[str(REPO_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def scribe_pkg():
    return load_scribe_package()


@pytest.fixture()
def temp_hermes_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "hermes_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


@pytest.fixture()
def synthetic_state_db(temp_hermes_home: Path) -> Path:
    """Create a realistic Hermes v1.0.3 state.db fixture."""
    db_path = temp_hermes_home / "state.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            started_at REAL NOT NULL,
            title TEXT,
            session_key TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            compacted INTEGER NOT NULL DEFAULT 0,
            message_uid TEXT
        );
        """
    )
    sid = "sess-demo-001"
    conn.execute(
        "INSERT INTO sessions (id, source, started_at, title, session_key) VALUES (?, ?, ?, ?, ?)",
        (sid, "desktop", 1797356000.0, "Scribe Companion Design", f"agent:main:local:dm:{sid}"),
    )
    rows = [
        (1001, sid, "user", "Let's bind the API listener to port 8081 because 8080 conflicts with reverse-proxy.", 1797356100.0, "11111111111111111111111111111111"),
        (1002, sid, "assistant", "Updated docker-compose.yml to expose port 8081 and verified /health returns 200 OK.", 1797356120.0, "22222222222222222222222222222222"),
        (1003, sid, "user", "Never modify prod compose directly; always stage in compose.staging.yml.", 1797356200.0, "33333333333333333333333333333333"),
        (1004, sid, "assistant", "Understood — staging edits go to compose.staging.yml only.", 1797356220.0, "44444444444444444444444444444444"),
        (1005, sid, "user", "Also keep TEI embeddings on port 8085 and do not touch lcm.db for writes.", 1797356300.0, "55555555555555555555555555555555"),
    ]
    conn.executemany(
        """
        INSERT INTO messages (id, session_id, role, content, timestamp, active, compacted, message_uid)
        VALUES (?, ?, ?, ?, ?, 1, 1, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()
    return db_path


@pytest.fixture()
def synthetic_lcm_db(temp_hermes_home: Path) -> Path:
    """Create a realistic hermes-lcm-x v0.31.4 lcm.db fixture with 2000-01-01 sentinels and depth-1 rollups."""
    db_path = temp_hermes_home / "lcm.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE messages (
            store_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            source TEXT DEFAULT 'desktop',
            conversation_id TEXT DEFAULT '',
            role TEXT NOT NULL,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL NOT NULL,
            token_estimate INTEGER DEFAULT 0,
            pinned INTEGER DEFAULT 0,
            ingested_at REAL,
            observed_at REAL,
            observed_at_source TEXT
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
        CREATE TABLE host_uid_bindings (
            store_id INTEGER NOT NULL,
            uid TEXT NOT NULL,
            lineage_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            binding_version INTEGER NOT NULL DEFAULT 1,
            created_at REAL
        );
        CREATE TABLE summary_nodes (
            node_id INTEGER PRIMARY KEY AUTOINCREMENT,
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
        CREATE TABLE summary_node_provenance (
            node_id INTEGER PRIMARY KEY,
            escalation_level INTEGER NOT NULL DEFAULT 0,
            model TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE TABLE lcm_lifecycle_state (
            conversation_id TEXT PRIMARY KEY,
            current_session_id TEXT,
            last_finalized_session_id TEXT
        );
        """
    )
    sid = "sess-demo-001"
    sentinel_2000 = 946684800.0  # 2000-01-01T00:00:00Z sentinel!

    # Messages 1-2 have sentinel 2000-01-01 raw timestamps, real observed_at at t=1797356100..1797356120
    # Messages 3-4 have sentinel 2000-01-01 raw timestamps AND null observed_at on msg 4 (resolved via occurrence stamp)
    msg_rows = [
        (1, sid, "user", "Let's bind the API listener to port 8081 because 8080 conflicts with reverse-proxy.", None, sentinel_2000, 24, 1797356100.0, "host_message_timestamp"),
        (2, sid, "assistant", "Updated docker-compose.yml to expose port 8081 and verified /health returns 200 OK.", json.dumps([{"id": "call_1", "function": {"name": "terminal"}}]), sentinel_2000, 31, 1797356120.0, "host_message_timestamp"),
        (3, sid, "user", "Never modify prod compose directly; always stage in compose.staging.yml.", None, sentinel_2000, 18, 1797356200.0, "host_message_timestamp"),
        (4, sid, "assistant", "Understood — staging edits go to compose.staging.yml only.", None, sentinel_2000, 15, None, None),
        (5, sid, "user", "Also keep TEI embeddings on port 8085 and do not touch lcm.db for writes.", None, 1797356300.0, 22, 1797356300.0, "host_message_timestamp"),
    ]
    conn.executemany(
        """
        INSERT INTO messages (store_id, session_id, role, content, tool_calls, timestamp, token_estimate, observed_at, observed_at_source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        msg_rows,
    )

    occ_rows = [
        (1, sid, 100, 1, b"d1", "1797356100.0", "stored"),
        (2, sid, 200, 2, b"d2", "1797356120.0", "stored"),
        (3, sid, 300, 3, b"d3", "1797356200.0", "stored"),
        (4, sid, 400, 4, b"d4", "1797356220.0", "stored"),
        (5, sid, 500, 5, b"d5", "1797356300.0", "stored"),
    ]
    conn.executemany(
        "INSERT INTO occurrence_bindings (occ_id, lineage, ordinal, store_id, identity_digest, stamp, disposition) VALUES (?, ?, ?, ?, ?, ?, ?)",
        occ_rows,
    )

    uid_rows = [
        (1, "11111111111111111111111111111111", sid, "canonical", 1797356100.0),
        (2, "22222222222222222222222222222222", sid, "canonical", 1797356120.0),
        (3, "33333333333333333333333333333333", sid, "canonical", 1797356200.0),
        (4, "44444444444444444444444444444444", sid, "canonical", 1797356220.0),
        (5, "55555555555555555555555555555555", sid, "canonical", 1797356300.0),
    ]
    conn.executemany(
        "INSERT INTO host_uid_bindings (store_id, uid, lineage_key, kind, created_at) VALUES (?, ?, ?, ?, ?)",
        uid_rows,
    )

    # Deliberately insert node_id=10 (later event time) BEFORE node_id=20 (earlier event time)
    # and stamp sentinel 2000-01-01 into earliest_at/latest_at to verify sentinel-safe real sorting!
    nodes = [
        (10, sid, 0, "## Goal\nStage compose changes in compose.staging.yml and protect prod compose.", 120, 4200, json.dumps([3, 4]), "messages", 1797356250.0, sentinel_2000, sentinel_2000, "compose.staging.yml diff"),
        (20, sid, 0, "Moved API listener to port 8081 after reverse-proxy port 8080 conflict.", 150, 5400, json.dumps([1, 2]), "messages", 1797356150.0, sentinel_2000, sentinel_2000, "reverse-proxy port binding logs"),
        (30, sid, 1, "## Consolidated Rollup\nAPI runs on 8081; stage edits in compose.staging.yml only.", 180, 9600, json.dumps([20, 10]), "nodes", 1797356400.0, sentinel_2000, sentinel_2000, "full port and compose details"),
    ]
    conn.executemany(
        """
        INSERT INTO summary_nodes
            (node_id, session_id, depth, summary, token_count, source_token_count, source_ids, source_type, created_at, earliest_at, latest_at, expand_hint)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        nodes,
    )
    conn.executemany(
        "INSERT INTO summary_node_provenance (node_id, escalation_level, model, created_at) VALUES (?, ?, ?, ?)",
        [
            (10, 0, "gemini-2.5-flash-lite", 1797356250.0),
            (20, 0, "gemini-2.5-flash-lite", 1797356150.0),
            (30, 0, "gemini-2.5-flash-lite", 1797356400.0),
        ],
    )
    conn.commit()
    conn.close()
    return db_path
