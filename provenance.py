"""Read-only deterministic provenance resolver for highlight-to-pin and message lookup.

Resolves a highlighted text snippet in a session back to ``(session_id, msg_id, message_uid)``
by querying ``$HERMES_HOME/state.db`` (and falling back to ``$HERMES_HOME/lcm.db``) strictly
in read-only URI mode (``mode=ro``), avoiding any brittle DOM scraping in Hermes Desktop.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .lcm_reader import open_readonly_sqlite

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MessageProvenance:
    session_id: str
    msg_id: Optional[int] = None
    message_uid: Optional[str] = None
    role: Optional[str] = None
    source_db: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "msg_id": self.msg_id,
            "message_uid": self.message_uid,
            "role": self.role,
            "source_db": self.source_db,
        }


def _normalize_whitespace(text: str) -> str:
    return " ".join(str(text or "").split())


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        return {str(r["name"]) for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()}
    except sqlite3.Error:
        return set()


def resolve_snippet_provenance(
    *,
    session_id: str,
    snippet: str,
    state_db_path: Optional[Path] = None,
    lcm_db_path: Optional[Path] = None,
    timeout_s: float = 2.0,
) -> MessageProvenance:
    """Resolve a highlighted snippet to the most recent matching message in ``session_id``.

    Checks ``state.db`` first (authoritative global ``messages.id`` + ``message_uid``),
    then falls back to ``lcm.db`` (``messages`` + ``host_uid_bindings``). Fail-open: returns
    empty provenance on missing DBs or no match.
    """
    if not session_id or not snippet or not snippet.strip():
        return MessageProvenance(session_id=session_id or "")

    needle_raw = snippet.strip()
    needle_norm = _normalize_whitespace(needle_raw).lower()
    # Keep LIKE probe bounded to a meaningful substring.
    like_probe = needle_raw[:200]

    # 1. Try state.db read-only
    if state_db_path is not None and Path(state_db_path).exists():
        found = _search_state_db(
            Path(state_db_path),
            session_id=session_id,
            like_probe=like_probe,
            needle_norm=needle_norm,
            timeout_s=timeout_s,
        )
        if found is not None:
            return found

    # 2. Fallback to lcm.db read-only
    if lcm_db_path is not None and Path(lcm_db_path).exists():
        found = _search_lcm_db(
            Path(lcm_db_path),
            session_id=session_id,
            like_probe=like_probe,
            needle_norm=needle_norm,
            timeout_s=timeout_s,
        )
        if found is not None:
            return found

    return MessageProvenance(session_id=session_id)


def _search_state_db(
    db_path: Path,
    *,
    session_id: str,
    like_probe: str,
    needle_norm: str,
    timeout_s: float,
) -> Optional[MessageProvenance]:
    try:
        conn = open_readonly_sqlite(db_path, timeout_s=timeout_s)
    except Exception as exc:
        logger.debug("hermes-scribe state.db provenance open skipped: %s", exc)
        return None
    try:
        cols = _table_columns(conn, "messages")
        if not {"id", "session_id", "content"}.issubset(cols):
            return None
        uid_sel = "message_uid" if "message_uid" in cols else "NULL AS message_uid"
        role_sel = "role" if "role" in cols else "NULL AS role"

        # Fast exact substring lookup (most recent matching row first).
        row = conn.execute(
            f"""
            SELECT id, {uid_sel}, {role_sel}, content
              FROM messages
             WHERE session_id = ?
               AND content IS NOT NULL
               AND instr(content, ?) > 0
             ORDER BY id DESC
             LIMIT 1
            """,
            (session_id, like_probe),
        ).fetchone()
        if row is not None:
            return MessageProvenance(
                session_id=session_id,
                msg_id=int(row["id"]),
                message_uid=str(row["message_uid"]) if row["message_uid"] else None,
                role=str(row["role"]) if row["role"] else None,
                source_db="state.db",
            )

        # Whitespace/case-normalized fallback over the most recent 250 messages in the session.
        rows = conn.execute(
            f"""
            SELECT id, {uid_sel}, {role_sel}, content
              FROM messages
             WHERE session_id = ?
               AND content IS NOT NULL
             ORDER BY id DESC
             LIMIT 250
            """,
            (session_id,),
        ).fetchall()
        for r in rows:
            if needle_norm in _normalize_whitespace(str(r["content"])).lower():
                return MessageProvenance(
                    session_id=session_id,
                    msg_id=int(r["id"]),
                    message_uid=str(r["message_uid"]) if r["message_uid"] else None,
                    role=str(r["role"]) if r["role"] else None,
                    source_db="state.db",
                )
        return None
    except sqlite3.Error as exc:
        logger.warning("hermes-scribe state.db provenance query failed: %s", exc)
        return None
    finally:
        conn.close()


def _search_lcm_db(
    db_path: Path,
    *,
    session_id: str,
    like_probe: str,
    needle_norm: str,
    timeout_s: float,
) -> Optional[MessageProvenance]:
    try:
        conn = open_readonly_sqlite(db_path, timeout_s=timeout_s)
    except Exception as exc:
        logger.debug("hermes-scribe lcm.db provenance open skipped: %s", exc)
        return None
    try:
        cols = _table_columns(conn, "messages")
        if not {"store_id", "session_id", "content"}.issubset(cols):
            return None
        has_uid = bool(_table_columns(conn, "host_uid_bindings"))
        rows = conn.execute(
            """
            SELECT store_id, role, content
              FROM messages
             WHERE session_id = ?
               AND content IS NOT NULL
             ORDER BY store_id DESC
             LIMIT 250
            """,
            (session_id,),
        ).fetchall()
        matched_row = None
        for r in rows:
            content = str(r["content"])
            if like_probe in content or needle_norm in _normalize_whitespace(content).lower():
                matched_row = r
                break
        if matched_row is None:
            return None

        uid: Optional[str] = None
        if has_uid:
            urow = conn.execute(
                """
                SELECT uid FROM host_uid_bindings
                 WHERE store_id = ?
                 ORDER BY CASE WHEN kind = 'canonical' THEN 0 ELSE 1 END
                 LIMIT 1
                """,
                (int(matched_row["store_id"]),),
            ).fetchone()
            if urow is not None and urow["uid"]:
                uid = str(urow["uid"])

        return MessageProvenance(
            session_id=session_id,
            msg_id=None,
            message_uid=uid,
            role=str(matched_row["role"]) if matched_row["role"] else None,
            source_db="lcm.db",
        )
    except sqlite3.Error as exc:
        logger.warning("hermes-scribe lcm.db provenance query failed: %s", exc)
        return None
    finally:
        conn.close()


def lookup_message_context(
    *,
    session_id: str,
    msg_id: Optional[int] = None,
    message_uid: Optional[str] = None,
    state_db_path: Optional[Path] = None,
    window: int = 2,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Fetch a small read-only verbatim window around a Scratchpad pin's source message."""
    if state_db_path is None or not Path(state_db_path).exists():
        return {"available": False, "turns": [], "error": "state_db_not_found"}
    try:
        conn = open_readonly_sqlite(Path(state_db_path), timeout_s=timeout_s)
    except Exception as exc:
        return {"available": False, "turns": [], "error": str(exc)}

    try:
        cols = _table_columns(conn, "messages")
        if not {"id", "session_id", "role", "content"}.issubset(cols):
            return {"available": False, "turns": [], "error": "messages_table_invalid"}
        uid_sel = "message_uid" if "message_uid" in cols else "NULL AS message_uid"
        ts_sel = "timestamp" if "timestamp" in cols else "NULL AS timestamp"

        anchor_id = msg_id
        if anchor_id is None and message_uid and "message_uid" in cols:
            arow = conn.execute(
                "SELECT MAX(id) AS id FROM messages WHERE session_id = ? AND message_uid = ?",
                (session_id, message_uid),
            ).fetchone()
            if arow is not None and arow["id"] is not None:
                anchor_id = int(arow["id"])

        if anchor_id is None:
            return {"available": True, "turns": [], "error": "message_not_found"}

        w = max(0, min(int(window), 10))
        before = conn.execute(
            f"""
            SELECT id, session_id, role, content, {uid_sel}, {ts_sel}
              FROM messages
             WHERE session_id = ? AND id < ?
             ORDER BY id DESC
             LIMIT ?
            """,
            (session_id, anchor_id, w),
        ).fetchall()
        center_and_after = conn.execute(
            f"""
            SELECT id, session_id, role, content, {uid_sel}, {ts_sel}
              FROM messages
             WHERE session_id = ? AND id >= ?
             ORDER BY id ASC
             LIMIT ?
            """,
            (session_id, anchor_id, w + 1),
        ).fetchall()
        combined = list(reversed(before)) + list(center_and_after)
        return {
            "available": True,
            "anchor_msg_id": anchor_id,
            "turns": [
                {
                    "msg_id": int(r["id"]),
                    "session_id": str(r["session_id"]),
                    "role": str(r["role"]),
                    "content": str(r["content"] or ""),
                    "message_uid": str(r["message_uid"]) if r["message_uid"] else None,
                    "timestamp": r["timestamp"],
                    "is_anchor": int(r["id"]) == anchor_id,
                }
                for r in combined
            ],
        }
    except sqlite3.Error as exc:
        logger.warning("hermes-scribe state.db message lookup failed: %s", exc)
        return {"available": False, "turns": [], "error": str(exc)}
    finally:
        conn.close()
