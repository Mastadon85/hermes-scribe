"""WAL-mode SQLite store for hermes-scribe Pinboard pins, sync state, and A/B/C metrics.

Stored under ``$HERMES_HOME/plugin-data/hermes-scribe/pinboard.db``.
Thread-safe across concurrent agent/dashboard/gateway threads (per-operation short-lived
connections or thread-local WAL connections with ``busy_timeout=5000``).
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

VALID_CATEGORIES = frozenset({"constraint", "decision", "spec", "parking_lot", "note"})
VALID_SOURCES = frozenset({"user", "agent", "auto"})
VALID_PIN_STATUSES = frozenset({"active", "checked"})
VALID_STATUS_FILTERS = frozenset({"active", "checked", "all"})
SOURCE_PRIORITY: dict[str, int] = {"user": 3, "agent": 2, "auto": 1}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pinboard_items (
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
    status TEXT NOT NULL DEFAULT 'active',
    checked_at REAL NULL,
    checked_by TEXT NULL,
    checked_reason TEXT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pinboard_session_active
    ON pinboard_items(session_id, active, priority DESC, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_pinboard_session_version
    ON pinboard_items(session_id, version);

CREATE TABLE IF NOT EXISTS pinboard_session_state (
    session_id TEXT PRIMARY KEY,
    current_version INTEGER NOT NULL DEFAULT 0,
    last_injected_version INTEGER NOT NULL DEFAULT 0,
    needs_full_refresh INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    sync_mode TEXT NOT NULL,
    turn_index INTEGER NOT NULL DEFAULT 0,
    event_type TEXT NOT NULL,
    injected_tokens_est INTEGER NOT NULL DEFAULT 0,
    active_pin_count INTEGER NOT NULL DEFAULT 0,
    pinboard_version INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sync_metrics_session
    ON sync_metrics(session_id, id DESC);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ts_to_iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError, TypeError):
        return None


def estimate_tokens(text: str) -> int:
    """Fast, deterministic rough token estimate (~4 chars/token, matching Hermes rough estimator)."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def estimate_item_tokens(text: str, category: str = "note", source: str = "user") -> int:
    """Estimated rendered token cost of one Pinboard bullet line."""
    # Accounts for "- [category|source] <text>\n" formatting overhead.
    return estimate_tokens(f"- [{category}|{source}] {text}\n")


@dataclass(frozen=True)
class PinboardItem:
    pin_id: str
    session_id: str
    text: str
    category: str
    source: str
    priority: int
    source_msg_id: Optional[int]
    source_message_uid: Optional[str]
    source_node_id: Optional[int]
    active: bool
    version: int
    created_at: str
    updated_at: str
    status: str = "active"
    checked_at: Optional[float] = None
    checked_by: Optional[str] = None
    checked_reason: Optional[str] = None

    @property
    def est_tokens(self) -> int:
        return estimate_item_tokens(self.text, self.category, self.source)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pin_id": self.pin_id,
            "session_id": self.session_id,
            "text": self.text,
            "category": self.category,
            "source": self.source,
            "priority": self.priority,
            "source_msg_id": self.source_msg_id,
            "source_message_uid": self.source_message_uid,
            "source_node_id": self.source_node_id,
            "active": self.active,
            "status": self.status,
            "checked_at": self.checked_at,
            "checked_at_iso": _ts_to_iso(self.checked_at),
            "checked_by": self.checked_by,
            "checked_reason": self.checked_reason,
            "version": self.version,
            "est_tokens": self.est_tokens,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class SessionSyncState:
    session_id: str
    current_version: int
    last_injected_version: int
    needs_full_refresh: bool
    updated_at: str


class PinboardBudgetError(ValueError):
    """Raised when adding/updating a pin exceeds the configured Pinboard token budget."""

    def __init__(self, message: str, *, current_tokens: int, proposed_tokens: int, max_tokens: int) -> None:
        super().__init__(message)
        self.current_tokens = current_tokens
        self.proposed_tokens = proposed_tokens
        self.max_tokens = max_tokens


class PinboardStore:
    """Thread-safe WAL-mode SQLite persistence for hermes-scribe."""

    def __init__(self, db_path: Path, *, busy_timeout_ms: int = 5000) -> None:
        self.db_path = Path(db_path)
        self._busy_timeout_ms = max(500, int(busy_timeout_ms))
        self._write_lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self._busy_timeout_ms / 1000.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _maybe_migrate_legacy_db_file(self) -> None:
        """Copy legacy scratchpad.db into pinboard.db via SQLite backup if migrating from v0.1/v0.2."""
        if self.db_path.exists() or self.db_path.name != "pinboard.db":
            return
        legacy_path = self.db_path.with_name("scratchpad.db")
        if not legacy_path.exists():
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        src = sqlite3.connect(str(legacy_path), timeout=self._busy_timeout_ms / 1000.0)
        dst = sqlite3.connect(str(self.db_path), timeout=self._busy_timeout_ms / 1000.0)
        try:
            src.backup(dst)
            dst.commit()
            logger.info("hermes-scribe migrated legacy %s -> %s", legacy_path, self.db_path)
        finally:
            dst.close()
            src.close()

    def _init_db(self) -> None:
        with self._write_lock:
            self._maybe_migrate_legacy_db_file()
            conn = self._connect()
            try:
                self._rename_legacy_tables_locked(conn)
                conn.executescript(SCHEMA_SQL)
                self._migrate_schema_locked(conn)
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _rename_legacy_tables_locked(conn: sqlite3.Connection) -> None:
        """Idempotently rename legacy scratchpad_* tables/columns to pinboard_* before SCHEMA_SQL."""
        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if "scratchpad_items" in tables and "pinboard_items" not in tables:
            conn.execute("ALTER TABLE scratchpad_items RENAME TO pinboard_items")
        if "scratchpad_session_state" in tables and "pinboard_session_state" not in tables:
            conn.execute("ALTER TABLE scratchpad_session_state RENAME TO pinboard_session_state")
        if "sync_metrics" in tables:
            metric_cols = {
                str(r["name"]) for r in conn.execute("PRAGMA table_info(sync_metrics)").fetchall()
            }
            if "scratchpad_version" in metric_cols and "pinboard_version" not in metric_cols:
                conn.execute("ALTER TABLE sync_metrics RENAME COLUMN scratchpad_version TO pinboard_version")

    @staticmethod
    def _migrate_schema_locked(conn: sqlite3.Connection) -> None:
        """Idempotently migrate pre-v0.2 pinboard_items tables without data loss."""
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(pinboard_items)").fetchall()}
        migrations: tuple[tuple[str, str], ...] = (
            ("status", "ALTER TABLE pinboard_items ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"),
            ("checked_at", "ALTER TABLE pinboard_items ADD COLUMN checked_at REAL"),
            ("checked_by", "ALTER TABLE pinboard_items ADD COLUMN checked_by TEXT"),
            ("checked_reason", "ALTER TABLE pinboard_items ADD COLUMN checked_reason TEXT"),
        )
        for col_name, ddl in migrations:
            if col_name not in cols:
                conn.execute(ddl)
                cols.add(col_name)
        conn.execute(
            "UPDATE pinboard_items SET status = 'active' WHERE status IS NULL OR TRIM(status) = ''"
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_pinboard_session_status
                ON pinboard_items(session_id, active, status, priority DESC, updated_at DESC)
            """
        )

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> PinboardItem:
        keys = set(row.keys())
        raw_status = str(row["status"]).strip().lower() if "status" in keys and row["status"] else "active"
        status = raw_status if raw_status in VALID_PIN_STATUSES else "active"
        checked_at_raw = row["checked_at"] if "checked_at" in keys else None
        checked_at = float(checked_at_raw) if checked_at_raw is not None else None
        checked_by_raw = row["checked_by"] if "checked_by" in keys else None
        checked_by = str(checked_by_raw).strip() if checked_by_raw else None
        checked_reason_raw = row["checked_reason"] if "checked_reason" in keys else None
        checked_reason = str(checked_reason_raw).strip() if checked_reason_raw else None
        return PinboardItem(
            pin_id=str(row["pin_id"]),
            session_id=str(row["session_id"]),
            text=str(row["text"]),
            category=str(row["category"]),
            source=str(row["source"]),
            priority=int(row["priority"]),
            source_msg_id=int(row["source_msg_id"]) if row["source_msg_id"] is not None else None,
            source_message_uid=str(row["source_message_uid"]) if row["source_message_uid"] is not None else None,
            source_node_id=int(row["source_node_id"]) if row["source_node_id"] is not None else None,
            active=bool(row["active"]),
            status=status,
            checked_at=checked_at,
            checked_by=checked_by,
            checked_reason=checked_reason,
            version=int(row["version"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _ensure_session_state_locked(self, conn: sqlite3.Connection, session_id: str, now: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM pinboard_session_state WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO pinboard_session_state
                    (session_id, current_version, last_injected_version, needs_full_refresh, updated_at)
                VALUES (?, 0, 0, 1, ?)
                """,
                (session_id, now),
            )
            row = conn.execute(
                "SELECT * FROM pinboard_session_state WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return row

    def _bump_session_version_locked(self, conn: sqlite3.Connection, session_id: str, now: str) -> int:
        row = self._ensure_session_state_locked(conn, session_id, now)
        next_version = int(row["current_version"]) + 1
        conn.execute(
            """
            UPDATE pinboard_session_state
               SET current_version = ?, updated_at = ?
             WHERE session_id = ?
            """,
            (next_version, now, session_id),
        )
        return next_version

    def _active_tokens_locked(self, conn: sqlite3.Connection, session_id: str, exclude_pin_id: str = "") -> int:
        rows = conn.execute(
            """
            SELECT pin_id, text, category, source
              FROM pinboard_items
             WHERE session_id = ? AND active = 1 AND status = 'active'
            """,
            (session_id,),
        ).fetchall()
        total = 0
        for r in rows:
            if exclude_pin_id and r["pin_id"] == exclude_pin_id:
                continue
            total += estimate_item_tokens(str(r["text"]), str(r["category"]), str(r["source"]))
        return total

    def count_checked(self, session_id: str) -> int:
        """Return the number of checked-off (archived) pins for ``session_id``."""
        if not session_id:
            return 0
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                  FROM pinboard_items
                 WHERE session_id = ? AND active = 1 AND status = 'checked'
                """,
                (session_id,),
            ).fetchone()
            return int(row["cnt"] or 0) if row is not None else 0
        finally:
            conn.close()

    def list_items(
        self,
        session_id: str,
        *,
        category: Optional[str] = None,
        status: str = "active",
        query: Optional[str] = None,
        include_inactive: bool = False,
    ) -> list[PinboardItem]:
        """Return Pinboard items for ``session_id`` filtered by status/category/query."""
        if not session_id:
            return []
        cleaned_status = str(status or "active").strip().lower()
        if cleaned_status not in VALID_STATUS_FILTERS:
            raise ValueError(
                f"Unknown status {status!r}; expected one of: {', '.join(sorted(VALID_STATUS_FILTERS))}"
            )
        clauses = ["session_id = ?"]
        params: list[Any] = [session_id]
        if not include_inactive:
            clauses.append("active = 1")
            if cleaned_status in VALID_PIN_STATUSES:
                clauses.append("status = ?")
                params.append(cleaned_status)
        if category and category != "all":
            cat = category.strip().lower()
            if cat not in VALID_CATEGORIES:
                raise ValueError(f"Unknown category {category!r}; expected one of: {', '.join(sorted(VALID_CATEGORIES))}")
            clauses.append("category = ?")
            params.append(cat)
        cleaned_query = str(query or "").strip().lower()
        if cleaned_query:
            clauses.append("(instr(LOWER(text), ?) > 0 OR instr(LOWER(COALESCE(checked_reason, '')), ?) > 0)")
            params.extend([cleaned_query, cleaned_query])

        if cleaned_status == "checked":
            order_by = "ORDER BY COALESCE(checked_at, 0) DESC, updated_at DESC, pin_id ASC"
        elif cleaned_status == "all":
            order_by = (
                "ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END ASC, "
                "priority DESC, created_at ASC, pin_id ASC"
            )
        else:
            order_by = "ORDER BY priority DESC, created_at ASC, pin_id ASC"

        sql = "SELECT * FROM pinboard_items WHERE " + " AND ".join(clauses) + " " + order_by
        conn = self._connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_item(r) for r in rows]
        finally:
            conn.close()

    def list_changed_since(self, session_id: str, since_version: int) -> list[PinboardItem]:
        """Return items (active and soft-unpinned) whose version > since_version."""
        if not session_id:
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM pinboard_items
                 WHERE session_id = ? AND version > ?
                 ORDER BY version ASC, pin_id ASC
                """,
                (session_id, int(since_version)),
            ).fetchall()
            return [self._row_to_item(r) for r in rows]
        finally:
            conn.close()

    def get_item(self, pin_id: str) -> Optional[PinboardItem]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
            return self._row_to_item(row) if row is not None else None
        finally:
            conn.close()

    def get_session_state(self, session_id: str) -> SessionSyncState:
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                row = self._ensure_session_state_locked(conn, session_id, now)
                conn.commit()
                return SessionSyncState(
                    session_id=str(row["session_id"]),
                    current_version=int(row["current_version"]),
                    last_injected_version=int(row["last_injected_version"]),
                    needs_full_refresh=bool(row["needs_full_refresh"]),
                    updated_at=str(row["updated_at"]),
                )
            finally:
                conn.close()

    def mark_injected(self, session_id: str, version: int, *, clear_full_refresh: bool = True) -> None:
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                self._ensure_session_state_locked(conn, session_id, now)
                if clear_full_refresh:
                    conn.execute(
                        """
                        UPDATE pinboard_session_state
                           SET last_injected_version = ?, needs_full_refresh = 0, updated_at = ?
                         WHERE session_id = ?
                        """,
                        (int(version), now, session_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE pinboard_session_state
                           SET last_injected_version = ?, updated_at = ?
                         WHERE session_id = ?
                        """,
                        (int(version), now, session_id),
                    )
                conn.commit()
            finally:
                conn.close()

    def mark_needs_full_refresh(self, session_id: str, *, reset_injected_version: bool = False) -> None:
        if not session_id:
            return
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                self._ensure_session_state_locked(conn, session_id, now)
                if reset_injected_version:
                    conn.execute(
                        """
                        UPDATE pinboard_session_state
                           SET needs_full_refresh = 1, last_injected_version = 0, updated_at = ?
                         WHERE session_id = ?
                        """,
                        (now, session_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE pinboard_session_state
                           SET needs_full_refresh = 1, updated_at = ?
                         WHERE session_id = ?
                        """,
                        (now, session_id),
                    )
                conn.commit()
            finally:
                conn.close()

    def add_pin(
        self,
        session_id: str,
        text: str,
        *,
        category: str = "note",
        source: str = "user",
        source_msg_id: Optional[int] = None,
        source_message_uid: Optional[str] = None,
        source_node_id: Optional[int] = None,
        max_tokens: int = 1500,
        max_auto_pins: int = 10,
    ) -> PinboardItem:
        """Create a new Pinboard pin, enforcing token budget and auto-pin caps."""
        if not session_id or not isinstance(session_id, str):
            raise ValueError("session_id is required")
        cleaned_text = " ".join(str(text or "").strip().split())
        if not cleaned_text:
            raise ValueError("Pin text cannot be empty")
        cleaned_category = str(category or "note").strip().lower()
        if cleaned_category not in VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category {category!r}; expected one of: {', '.join(sorted(VALID_CATEGORIES))}"
            )
        cleaned_source = str(source or "user").strip().lower()
        if cleaned_source not in VALID_SOURCES:
            raise ValueError(
                f"Invalid source {source!r}; expected one of: {', '.join(sorted(VALID_SOURCES))}"
            )
        priority = SOURCE_PRIORITY[cleaned_source]
        now = utc_now_iso()

        with self._write_lock:
            conn = self._connect()
            try:
                # Enforce soft cap on auto pins by evicting oldest active auto pins (never user/agent pins).
                if cleaned_source == "auto" and max_auto_pins >= 0:
                    auto_rows = conn.execute(
                        """
                        SELECT pin_id FROM pinboard_items
                         WHERE session_id = ? AND active = 1 AND status = 'active' AND source = 'auto'
                         ORDER BY updated_at ASC, created_at ASC
                        """,
                        (session_id,),
                    ).fetchall()
                    overflow = len(auto_rows) - max(0, max_auto_pins - 1)
                    if overflow > 0 and max_auto_pins > 0:
                        evict_ids = [r["pin_id"] for r in auto_rows[:overflow]]
                        next_ver = self._bump_session_version_locked(conn, session_id, now)
                        for eid in evict_ids:
                            conn.execute(
                                "UPDATE pinboard_items SET active = 0, version = ?, updated_at = ? WHERE pin_id = ?",
                                (next_ver, now, eid),
                            )
                    elif max_auto_pins == 0:
                        raise PinboardBudgetError(
                            "Auto-pinning is disabled (max_auto_pins=0).",
                            current_tokens=self._active_tokens_locked(conn, session_id),
                            proposed_tokens=estimate_item_tokens(cleaned_text, cleaned_category, cleaned_source),
                            max_tokens=max_tokens,
                        )

                current_tokens = self._active_tokens_locked(conn, session_id)
                added_tokens = estimate_item_tokens(cleaned_text, cleaned_category, cleaned_source)
                if current_tokens + added_tokens > max_tokens:
                    raise PinboardBudgetError(
                        f"Pinboard token budget exceeded ({current_tokens + added_tokens} > {max_tokens} est tokens). "
                        "Condense or unpin an existing item first.",
                        current_tokens=current_tokens,
                        proposed_tokens=current_tokens + added_tokens,
                        max_tokens=max_tokens,
                    )

                version = self._bump_session_version_locked(conn, session_id, now)
                pin_id = f"pin_{uuid.uuid4().hex[:10]}"
                conn.execute(
                    """
                    INSERT INTO pinboard_items (
                        pin_id, session_id, text, category, source, priority,
                        source_msg_id, source_message_uid, source_node_id,
                        active, version, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        pin_id,
                        session_id,
                        cleaned_text,
                        cleaned_category,
                        cleaned_source,
                        priority,
                        int(source_msg_id) if source_msg_id is not None else None,
                        str(source_message_uid) if source_message_uid else None,
                        int(source_node_id) if source_node_id is not None else None,
                        version,
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                conn.commit()
                return self._row_to_item(row)
            finally:
                conn.close()

    def update_pin(
        self,
        pin_id: str,
        *,
        text: Optional[str] = None,
        category: Optional[str] = None,
        max_tokens: int = 1500,
    ) -> PinboardItem:
        """Edit an active pin's text and/or category, bumping session version."""
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                existing = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                if existing is None or not existing["active"]:
                    raise KeyError(f"Active Pinboard pin not found: {pin_id}")
                new_text = (
                    " ".join(str(text).strip().split())
                    if text is not None
                    else str(existing["text"])
                )
                if not new_text:
                    raise ValueError("Pin text cannot be empty")
                new_category = (
                    str(category).strip().lower()
                    if category is not None
                    else str(existing["category"])
                )
                if new_category not in VALID_CATEGORIES:
                    raise ValueError(
                        f"Invalid category {category!r}; expected one of: {', '.join(sorted(VALID_CATEGORIES))}"
                    )

                session_id = str(existing["session_id"])
                if str(existing["status"] or "active") == "active":
                    other_tokens = self._active_tokens_locked(conn, session_id, exclude_pin_id=pin_id)
                    updated_tokens = estimate_item_tokens(new_text, new_category, str(existing["source"]))
                    if other_tokens + updated_tokens > max_tokens:
                        raise PinboardBudgetError(
                            f"Pinboard token budget exceeded ({other_tokens + updated_tokens} > {max_tokens} est tokens).",
                            current_tokens=other_tokens + estimate_item_tokens(
                                str(existing["text"]), str(existing["category"]), str(existing["source"])
                            ),
                            proposed_tokens=other_tokens + updated_tokens,
                            max_tokens=max_tokens,
                        )

                version = self._bump_session_version_locked(conn, session_id, now)
                conn.execute(
                    """
                    UPDATE pinboard_items
                       SET text = ?, category = ?, version = ?, updated_at = ?
                     WHERE pin_id = ?
                    """,
                    (new_text, new_category, version, now, pin_id),
                )
                row = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                conn.commit()
                return self._row_to_item(row)
            finally:
                conn.close()

    def unpin(
        self,
        pin_id: str,
        *,
        actor: str = "user",
        confirm_user_pin: bool = False,
    ) -> PinboardItem:
        """Soft-unpin an item (active=0) and bump session version for delta tracking."""
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                existing = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                if existing is None or not existing["active"]:
                    raise KeyError(f"Active Pinboard pin not found: {pin_id}")
                if existing["source"] == "user" and actor != "user" and not confirm_user_pin:
                    raise PermissionError(
                        f"Pin {pin_id} was created by the user ('You'). "
                        "Ask the user before unpinning, or pass confirm_user_pin=True when explicitly instructed."
                    )
                session_id = str(existing["session_id"])
                version = self._bump_session_version_locked(conn, session_id, now)
                conn.execute(
                    """
                    UPDATE pinboard_items
                       SET active = 0, version = ?, updated_at = ?
                     WHERE pin_id = ?
                    """,
                    (version, now, pin_id),
                )
                row = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                conn.commit()
                return self._row_to_item(row)
            finally:
                conn.close()

    def check_pin(
        self,
        pin_id: str,
        *,
        actor: str = "user",
        reason: Optional[str] = None,
    ) -> PinboardItem:
        """Check off (archive) any pin — allowed for both user and agent (fully reversible)."""
        now = utc_now_iso()
        now_ts = time.time()
        cleaned_actor = "agent" if str(actor or "").strip().lower() == "agent" else "user"
        cleaned_reason = " ".join(str(reason or "").strip().split()) or None
        if cleaned_reason and len(cleaned_reason) > 200:
            cleaned_reason = cleaned_reason[:199].rstrip() + "…"

        with self._write_lock:
            conn = self._connect()
            try:
                existing = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                if existing is None or not existing["active"]:
                    raise KeyError(f"Pinboard pin not found: {pin_id}")
                session_id = str(existing["session_id"])
                already_checked = str(existing["status"] or "active") == "checked"
                if already_checked and (cleaned_reason is None or cleaned_reason == existing["checked_reason"]):
                    return self._row_to_item(existing)
                version = self._bump_session_version_locked(conn, session_id, now)
                conn.execute(
                    """
                    UPDATE pinboard_items
                       SET status = 'checked',
                           checked_at = ?,
                           checked_by = ?,
                           checked_reason = ?,
                           version = ?,
                           updated_at = ?
                     WHERE pin_id = ?
                    """,
                    (now_ts, cleaned_actor, cleaned_reason, version, now, pin_id),
                )
                row = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                conn.commit()
                return self._row_to_item(row)
            finally:
                conn.close()

    def uncheck_pin(
        self,
        pin_id: str,
        *,
        actor: str = "user",
        max_tokens: int = 1500,
    ) -> PinboardItem:
        """Restore a checked-off pin to active status, enforcing active token budget."""
        del actor
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                existing = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                if existing is None or not existing["active"]:
                    raise KeyError(f"Pinboard pin not found: {pin_id}")
                if str(existing["status"] or "active") == "active":
                    return self._row_to_item(existing)

                session_id = str(existing["session_id"])
                current_tokens = self._active_tokens_locked(conn, session_id)
                added_tokens = estimate_item_tokens(
                    str(existing["text"]), str(existing["category"]), str(existing["source"])
                )
                if current_tokens + added_tokens > max_tokens:
                    raise PinboardBudgetError(
                        f"Restoring pin exceeds Pinboard token budget ({current_tokens + added_tokens} > {max_tokens} est tokens). "
                        "Check off or condense an active pin first.",
                        current_tokens=current_tokens,
                        proposed_tokens=current_tokens + added_tokens,
                        max_tokens=max_tokens,
                    )

                version = self._bump_session_version_locked(conn, session_id, now)
                conn.execute(
                    """
                    UPDATE pinboard_items
                       SET status = 'active',
                           checked_at = NULL,
                           checked_by = NULL,
                           checked_reason = NULL,
                           version = ?,
                           updated_at = ?
                     WHERE pin_id = ?
                    """,
                    (version, now, pin_id),
                )
                row = conn.execute("SELECT * FROM pinboard_items WHERE pin_id = ?", (pin_id,)).fetchone()
                conn.commit()
                return self._row_to_item(row)
            finally:
                conn.close()

    def clear_checked(self, session_id: str) -> int:
        """Bulk-delete all checked-off pins for ``session_id``; returns deleted count."""
        if not session_id:
            return 0
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    """
                    DELETE FROM pinboard_items
                     WHERE session_id = ? AND active = 1 AND status = 'checked'
                    """,
                    (session_id,),
                )
                deleted = int(cur.rowcount or 0)
                if deleted > 0:
                    self._bump_session_version_locked(conn, session_id, now)
                conn.commit()
                return deleted
            finally:
                conn.close()

    def session_snapshot(
        self,
        session_id: str,
        *,
        category: Optional[str] = None,
        status: str = "active",
        query: Optional[str] = None,
        max_tokens: int = 1500,
    ) -> dict[str, Any]:
        """Structured snapshot of a session's Pinboard for tools and REST API."""
        cleaned_status = str(status or "active").strip().lower()
        items = self.list_items(session_id, category=category, status=cleaned_status, query=query)
        all_active = (
            items
            if (cleaned_status == "active" and (not category or category == "all") and not (query or "").strip())
            else self.list_items(session_id, status="active")
        )
        checked_items = self.list_items(session_id, category=category, status="checked", query=query)
        checked_count = (
            len(checked_items)
            if ((not category or category == "all") and not (query or "").strip())
            else self.count_checked(session_id)
        )
        est_tokens = sum(i.est_tokens for i in all_active)
        state = self.get_session_state(session_id) if session_id else None
        return {
            "session_id": session_id,
            "version": state.current_version if state else 0,
            "last_injected_version": state.last_injected_version if state else 0,
            "needs_full_refresh": state.needs_full_refresh if state else True,
            "est_tokens": est_tokens,
            "max_tokens": max_tokens,
            "active_count": len(all_active),
            "checked_count": checked_count,
            "status": cleaned_status,
            "items": [i.to_dict() for i in items],
            "checked_items": [i.to_dict() for i in checked_items],
        }

    def record_metric(
        self,
        *,
        session_id: str,
        sync_mode: str,
        event_type: str,
        injected_tokens_est: int = 0,
        active_pin_count: int = 0,
        pinboard_version: int = 0,
        turn_index: Optional[int] = None,
    ) -> None:
        """Append one A/B/C sync telemetry row."""
        now = utc_now_iso()
        with self._write_lock:
            conn = self._connect()
            try:
                if turn_index is None:
                    row = conn.execute(
                        "SELECT COALESCE(MAX(turn_index), 0) AS max_turn FROM sync_metrics WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    next_turn = int(row["max_turn"]) + (0 if event_type in {"tool_read", "post_compaction"} else 1)
                else:
                    next_turn = int(turn_index)
                conn.execute(
                    """
                    INSERT INTO sync_metrics (
                        session_id, sync_mode, turn_index, event_type,
                        injected_tokens_est, active_pin_count, pinboard_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        sync_mode,
                        next_turn,
                        event_type,
                        max(0, int(injected_tokens_est)),
                        max(0, int(active_pin_count)),
                        max(0, int(pinboard_version)),
                        now,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def get_metrics_summary(self, session_id: Optional[str] = None, *, limit: int = 50) -> dict[str, Any]:
        """Aggregate A/B/C sync metrics overall or for one session."""
        conn = self._connect()
        try:
            where = "WHERE session_id = ?" if session_id else ""
            params: tuple[Any, ...] = (session_id,) if session_id else ()
            agg_rows = conn.execute(
                f"""
                SELECT sync_mode, event_type, COUNT(*) AS event_count,
                       SUM(injected_tokens_est) AS total_tokens_est
                  FROM sync_metrics
                  {where}
                 GROUP BY sync_mode, event_type
                 ORDER BY sync_mode, event_type
                """,
                params,
            ).fetchall()
            recent_rows = conn.execute(
                f"""
                SELECT * FROM sync_metrics
                  {where}
                 ORDER BY id DESC
                 LIMIT ?
                """,
                params + (max(1, min(int(limit), 500)),),
            ).fetchall()

            by_mode: dict[str, dict[str, Any]] = {}
            for r in agg_rows:
                mode = str(r["sync_mode"])
                bucket = by_mode.setdefault(mode, {"total_injected_tokens_est": 0, "events": {}})
                ev = str(r["event_type"])
                cnt = int(r["event_count"])
                tok = int(r["total_tokens_est"] or 0)
                bucket["total_injected_tokens_est"] += tok
                bucket["events"][ev] = {"count": cnt, "tokens_est": tok}

            return {
                "session_id": session_id,
                "by_mode": by_mode,
                "recent": [dict(r) for r in recent_rows],
            }
        finally:
            conn.close()

    def get_telemetry_breakdown(
        self,
        session_id: str,
        *,
        sync_mode: str,
        max_tokens: int = 1500,
    ) -> dict[str, Any]:
        """Compute Pinboard budget breakdown and A/B/C KV-cache sync stats for one session."""
        active_items = self.list_items(session_id, status="active") if session_id else []
        checked_count = self.count_checked(session_id) if session_id else 0
        state = self.get_session_state(session_id) if session_id else None
        est_tokens = sum(i.est_tokens for i in active_items)
        safe_max = max(1, int(max_tokens))
        budget_pct = round(min(100.0, (est_tokens / safe_max) * 100.0), 1)

        by_category: dict[str, dict[str, int]] = {}
        by_source: dict[str, dict[str, int]] = {
            "user": {"count": 0, "est_tokens": 0},
            "agent": {"count": 0, "est_tokens": 0},
            "auto": {"count": 0, "est_tokens": 0},
        }
        for item in active_items:
            cat_bucket = by_category.setdefault(item.category, {"count": 0, "est_tokens": 0})
            cat_bucket["count"] += 1
            cat_bucket["est_tokens"] += item.est_tokens
            src_bucket = by_source.setdefault(item.source, {"count": 0, "est_tokens": 0})
            src_bucket["count"] += 1
            src_bucket["est_tokens"] += item.est_tokens

        pinboard_payload = {
            "active_count": len(active_items),
            "checked_count": checked_count,
            "est_tokens": est_tokens,
            "max_tokens": safe_max,
            "budget_pct": budget_pct,
            "version": state.current_version if state else 0,
            "by_category": by_category,
            "by_source": by_source,
        }

        conn = self._connect()
        try:
            turn_rows = (
                conn.execute(
                    """
                    SELECT sync_mode, event_type, injected_tokens_est,
                           active_pin_count, pinboard_version
                      FROM sync_metrics
                     WHERE session_id = ?
                       AND event_type NOT IN ('tool_read', 'post_compaction')
                     ORDER BY id ASC
                    """,
                    (session_id,),
                ).fetchall()
                if session_id
                else []
            )
        finally:
            conn.close()

        turn_count = len(turn_rows)
        cache_clean_turns = 0
        total_injected = 0
        est_full_rewrite = 0
        last_full_tokens = est_tokens
        prev_header_version: Optional[int] = None

        for row in turn_rows:
            r_mode = str(row["sync_mode"] or "")
            ev = str(row["event_type"] or "")
            inj = max(0, int(row["injected_tokens_est"] or 0))
            pin_cnt = max(0, int(row["active_pin_count"] or 0))
            pin_ver = int(row["pinboard_version"] or 0)
            total_injected += inj

            if ev == "full_inject" and inj > 0:
                last_full_tokens = inj

            if r_mode == "header_rewrite":
                if ev == "noop":
                    cache_clean_turns += 1
                elif ev == "full_inject":
                    if prev_header_version is not None and pin_ver == prev_header_version:
                        cache_clean_turns += 1
                    prev_header_version = pin_ver
                else:
                    cache_clean_turns += 1
            else:
                # header_plus_tail_delta & pull_tool_with_flag preserve prompt prefix on
                # noop, delta_inject, flag_inject, and budget_nudge; full_inject anchors.
                if ev != "full_inject":
                    cache_clean_turns += 1

            if pin_cnt > 0 or inj > 0:
                est_full_rewrite += max(last_full_tokens, inj)

        cache_clean_pct: Optional[float] = (
            round((cache_clean_turns / turn_count) * 100.0, 1) if turn_count > 0 else None
        )
        avg_injected = round(total_injected / turn_count, 1) if turn_count > 0 else 0.0
        est_saved = max(0, est_full_rewrite - total_injected)
        metrics_summary = self.get_metrics_summary(session_id=session_id, limit=50) if session_id else {"by_mode": {}}

        sync_payload = {
            "sync_mode": sync_mode,
            "turn_count": turn_count,
            "cache_clean_turns": cache_clean_turns,
            "cache_clean_pct": cache_clean_pct,
            "total_injected_tokens": total_injected,
            "avg_injected_tokens_per_turn": avg_injected,
            "est_full_rewrite_tokens": est_full_rewrite,
            "est_tokens_saved": est_saved,
            "by_mode": metrics_summary.get("by_mode") or {},
        }
        return {"pinboard": pinboard_payload, "sync": sync_payload}
