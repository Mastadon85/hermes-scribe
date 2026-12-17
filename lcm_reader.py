"""Strictly read-only (``mode=ro``) reader for ``hermes-lcm-x``'s ``$HERMES_HOME/lcm.db``.

Safety invariants:
- ALWAYS opens SQLite via URI ``file:<path>?mode=ro`` with ``uri=True``, short busy timeout,
  and ``PRAGMA query_only = ON``. Never writes, creates, or alters ``lcm.db``.
- Filters out ``2000-01-01`` sentinel timestamps (``<= 946771200``) and derives real
  chronological bounds from leaf messages' ``observed_at`` -> ``occurrence_bindings.stamp``
  -> ``summary_nodes.earliest_at/latest_at`` -> ``summary_nodes.created_at``, with
  deterministic tie-breaking on ``MIN(occurrence_bindings.ordinal)`` then ``node_id``.
- Recursively expands higher-depth rollups (``source_type = 'nodes'``) to leaf
  ``messages.store_id`` rows for the Verbatim Turn Drawer.
- Degrades gracefully when ``lcm.db`` is missing, unreadable, or has 0 summaries for a session.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

logger = logging.getLogger(__name__)

# 2000-01-02T00:00:00Z — filters out 2000-01-01 (946684800) synthetic sentinel timestamps.
SENTINEL_TS_CEILING = 946771200.0

_HEADING_PREFIX_RE = re.compile(r"^#+\s*")
_MARKDOWN_DECOR_RE = re.compile(r"(?:\*\*?|__|`)")
_WHITESPACE_RE = re.compile(r"\s+")
_GENERIC_HEADLINE_LABELS = frozenset({
    "goal",
    "user goal",
    "summary",
    "overview",
    "context",
    "current state",
    "notes",
    "active task",
    "active focus",
    "active decisions & commitments",
    "active decisions and commitments",
    "completed (this session)",
    "compressed conversation state",
    "commands / state",
    "commands/state",
    "historical task snapshot",
    "arc-level outcomes",
    "arc level outcomes",
    "outcomes",
    "key outcomes",
    "key decisions",
    "decisions",
    "decisions made",
    "progress",
    "status",
    "background",
    "accomplishments",
    "next steps",
    "consolidated rollup",
    "session summary",
    "open items",
    "constraints",
})
_GENERIC_PREFIX_RE = re.compile(
    r"^(?:current\s+state|active\s+task|active\s+focus|user\s+goal|completed\s*\(this\s+session\)|arc[- ]level\s+outcomes|goal|summary|overview|status|topic|focus)\s*[:—-]\s*",
    re.IGNORECASE,
)


def open_readonly_sqlite(db_path: Path, *, timeout_s: float = 2.0) -> sqlite3.Connection:
    """Open an existing SQLite database in strict read-only URI mode."""
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")
    # Percent-encode path safely for SQLite URI on both POSIX and Windows.
    posix = resolved.as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    uri = f"file:{quote(posix, safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout_s, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    conn.execute(f"PRAGMA busy_timeout = {int(timeout_s * 1000)};")
    return conn


def _parse_real_timestamp(value: Any) -> Optional[float]:
    """Return a valid Unix timestamp float if non-sentinel (> 2000-01-02), else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if ts > SENTINEL_TS_CEILING else None
    text = str(value).strip()
    if not text:
        return None
    try:
        ts = float(text)
        return ts if ts > SENTINEL_TS_CEILING else None
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        return ts if ts > SENTINEL_TS_CEILING else None
    except ValueError:
        return None


def _iso_or_none(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def derive_headline(summary: str, *, max_words: int = 12, max_chars: int = 96) -> str:
    """Extract a clean, substantive <=12-word headline from an LCM-X summary body.

    Skips label-only heading lines (e.g., ``Active Task``, ``Arc-Level Outcomes``,
    ``Current State``) and strips redundant label prefixes so collapsed cards show
    the actual topic.
    """
    if not summary:
        return "Session summary"
    candidate = ""
    fallback_label = ""
    for raw_line in summary.splitlines():
        line = _HEADING_PREFIX_RE.sub("", raw_line.strip())
        line = _MARKDOWN_DECOR_RE.sub("", line).strip(" -•*:")
        if not line:
            continue
        if line.lower().startswith("expand for details about"):
            continue
        if line.lower() in _GENERIC_HEADLINE_LABELS:
            if not fallback_label:
                fallback_label = line
            continue
        stripped = _GENERIC_PREFIX_RE.sub("", line).strip(" -•*:")
        if stripped and stripped.lower() not in _GENERIC_HEADLINE_LABELS:
            candidate = stripped
            break
        if not fallback_label:
            fallback_label = line
    if not candidate:
        candidate = fallback_label or _WHITESPACE_RE.sub(" ", _MARKDOWN_DECOR_RE.sub("", summary)).strip()
    # Keep first sentence if concise.
    for sep in (". ", "; ", " — "):
        if sep in candidate and candidate.index(sep) >= 16:
            candidate = candidate[: candidate.index(sep)]
            break
    words = candidate.split()
    if len(words) > max_words:
        candidate = " ".join(words[:max_words]).rstrip(",;:") + "…"
    if len(candidate) > max_chars:
        candidate = candidate[: max_chars - 1].rstrip() + "…"
    return candidate or "Session summary"


def _parse_int_list(raw: Any) -> list[int]:
    if isinstance(raw, list):
        out: list[int] = []
        for item in raw:
            try:
                out.append(int(item))
            except (TypeError, ValueError):
                continue
        return out
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return _parse_int_list(parsed)
        except json.JSONDecodeError:
            return []
    return []


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        return {str(r["name"]) for r in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()}
    except sqlite3.Error:
        return set()


class LcmSessionNotesReader:
    """Strictly read-only reader for ``hermes-lcm-x``'s ``lcm.db``."""

    def __init__(self, lcm_db_path: Path, *, state_db_path: Optional[Path] = None, timeout_s: float = 2.0) -> None:
        self.lcm_db_path = Path(lcm_db_path)
        self.state_db_path = Path(state_db_path) if state_db_path is not None else None
        self.timeout_s = timeout_s

    def _resolve_session_ids(self, conn: sqlite3.Connection, session_id: str) -> list[str]:
        """Resolve a session_id (plus rotated siblings via lcm_lifecycle_state if present)."""
        if not session_id:
            return []
        ids: list[str] = [session_id]
        if _table_exists(conn, "lcm_lifecycle_state"):
            try:
                rows = conn.execute(
                    """
                    SELECT conversation_id, current_session_id, last_finalized_session_id
                      FROM lcm_lifecycle_state
                     WHERE conversation_id = ?
                        OR current_session_id = ?
                        OR last_finalized_session_id = ?
                    """,
                    (session_id, session_id, session_id),
                ).fetchall()
                for r in rows:
                    for col in ("current_session_id", "last_finalized_session_id"):
                        val = r[col]
                        if isinstance(val, str) and val and val not in ids:
                            ids.append(val)
            except sqlite3.Error:
                pass
        return ids

    def _collect_leaf_store_ids(self, conn: sqlite3.Connection, node_id: int) -> list[int]:
        """Walk summary_nodes recursively to collect leaf ``messages.store_id`` values."""
        # Use Python BFS/DFS over summary_nodes so it works even on SQLite builds without JSON1.
        visited_nodes: set[int] = set()
        stack: list[int] = [int(node_id)]
        leaf_ids: list[int] = []
        seen_leaves: set[int] = set()

        while stack:
            current = stack.pop()
            if current in visited_nodes:
                continue
            visited_nodes.add(current)
            row = conn.execute(
                "SELECT source_ids, source_type FROM summary_nodes WHERE node_id = ?",
                (current,),
            ).fetchone()
            if row is None:
                continue
            src_type = str(row["source_type"] or "messages").strip().lower()
            ids = _parse_int_list(row["source_ids"])
            if src_type == "messages":
                for sid in ids:
                    if sid not in seen_leaves:
                        seen_leaves.add(sid)
                        leaf_ids.append(sid)
            else:
                # Reverse so pop() preserves original chronological child order.
                for child_id in reversed(ids):
                    if child_id not in visited_nodes:
                        stack.append(child_id)
        leaf_ids.sort()
        return leaf_ids

    def _compute_leaf_time_bounds(
        self,
        conn: sqlite3.Connection,
        leaf_store_ids: list[int],
        *,
        has_observed_at: bool,
        has_occ: bool,
    ) -> tuple[Optional[float], Optional[float], Optional[int]]:
        """Return ``(event_time_start, event_time_end, min_ordinal)`` ignoring 2000-01-01 sentinels."""
        if not leaf_store_ids:
            return None, None, None

        per_msg_times: list[float] = []
        ordinals: list[int] = []

        chunk_size = 400
        for start in range(0, len(leaf_store_ids), chunk_size):
            batch = leaf_store_ids[start : start + chunk_size]
            placeholders = ",".join("?" for _ in batch)

            occ_stamp_by_store: dict[int, float] = {}
            if has_occ:
                occ_rows = conn.execute(
                    f"""
                    SELECT store_id, ordinal, stamp FROM occurrence_bindings
                     WHERE store_id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for r in occ_rows:
                    if r["ordinal"] is not None:
                        try:
                            ordinals.append(int(r["ordinal"]))
                        except (TypeError, ValueError):
                            pass
                    st = _parse_real_timestamp(r["stamp"])
                    if st is not None and r["store_id"] is not None:
                        sid = int(r["store_id"])
                        if sid not in occ_stamp_by_store or st < occ_stamp_by_store[sid]:
                            occ_stamp_by_store[sid] = st

            cols = "store_id, timestamp" + (", observed_at" if has_observed_at else "")
            rows = conn.execute(
                f"SELECT {cols} FROM messages WHERE store_id IN ({placeholders})",
                batch,
            ).fetchall()
            for r in rows:
                sid = int(r["store_id"])
                obs = _parse_real_timestamp(r["observed_at"]) if has_observed_at else None
                ts = obs or occ_stamp_by_store.get(sid) or _parse_real_timestamp(r["timestamp"])
                if ts is not None:
                    per_msg_times.append(ts)

        min_ord = min(ordinals) if ordinals else None
        if not per_msg_times:
            return None, None, min_ord
        return min(per_msg_times), max(per_msg_times), min_ord

    def list_session_notes(self, session_id: str, *, depth: Optional[int] = None) -> dict[str, Any]:
        """List chronological LCM-X ``summary_nodes`` for a session (read-only, fail-open)."""
        if not session_id:
            return {
                "available": self.lcm_db_path.exists(),
                "session_id": "",
                "notes": [],
                "empty_reason": "no_session_selected",
            }
        if not self.lcm_db_path.exists():
            return {
                "available": False,
                "session_id": session_id,
                "notes": [],
                "empty_reason": "lcm_db_not_found",
            }

        try:
            conn = open_readonly_sqlite(self.lcm_db_path, timeout_s=self.timeout_s)
        except Exception as exc:
            logger.warning("hermes-scribe could not open lcm.db read-only: %s", exc)
            return {
                "available": False,
                "session_id": session_id,
                "notes": [],
                "empty_reason": f"lcm_db_unavailable: {exc}",
            }

        try:
            if not _table_exists(conn, "summary_nodes"):
                return {
                    "available": False,
                    "session_id": session_id,
                    "notes": [],
                    "empty_reason": "summary_nodes_table_missing",
                }

            session_ids = self._resolve_session_ids(conn, session_id)
            placeholders = ",".join("?" for _ in session_ids)
            has_prov = _table_exists(conn, "summary_node_provenance")
            has_msg = _table_exists(conn, "messages")
            msg_cols = _table_columns(conn, "messages") if has_msg else set()
            has_observed_at = "observed_at" in msg_cols
            has_occ = _table_exists(conn, "occurrence_bindings")

            params: list[Any] = list(session_ids)
            depth_clause = ""
            if depth is not None:
                depth_clause = " AND sn.depth = ?"
                params.append(int(depth))

            if has_prov:
                sql = f"""
                    SELECT sn.node_id, sn.session_id, sn.depth, sn.summary,
                           sn.token_count, sn.source_token_count, sn.source_ids,
                           sn.source_type, sn.created_at, sn.earliest_at, sn.latest_at,
                           sn.expand_hint, sp.model AS model, sp.escalation_level AS escalation_level
                      FROM summary_nodes sn
                      LEFT JOIN summary_node_provenance sp ON sp.node_id = sn.node_id
                     WHERE sn.session_id IN ({placeholders}){depth_clause}
                     ORDER BY sn.node_id ASC
                """
            else:
                sql = f"""
                    SELECT sn.node_id, sn.session_id, sn.depth, sn.summary,
                           sn.token_count, sn.source_token_count, sn.source_ids,
                           sn.source_type, sn.created_at, sn.earliest_at, sn.latest_at,
                           sn.expand_hint, '' AS model, NULL AS escalation_level
                      FROM summary_nodes sn
                     WHERE sn.session_id IN ({placeholders}){depth_clause}
                     ORDER BY sn.node_id ASC
                """

            rows = conn.execute(sql, params).fetchall()
            if not rows:
                return {
                    "available": True,
                    "session_id": session_id,
                    "notes": [],
                    "empty_reason": "no_summaries_yet",
                }

            notes: list[dict[str, Any]] = []
            for r in rows:
                node_id = int(r["node_id"])
                direct_ids = _parse_int_list(r["source_ids"])
                leaf_store_ids = self._collect_leaf_store_ids(conn, node_id) if has_msg else []
                leaf_start, leaf_end, min_ord = (
                    self._compute_leaf_time_bounds(
                        conn, leaf_store_ids, has_observed_at=has_observed_at, has_occ=has_occ
                    )
                    if has_msg
                    else (None, None, None)
                )

                node_earliest = _parse_real_timestamp(r["earliest_at"])
                node_latest = _parse_real_timestamp(r["latest_at"])
                node_created = _parse_real_timestamp(r["created_at"])

                event_start = leaf_start if leaf_start is not None else (node_earliest or node_created)
                event_end = leaf_end if leaf_end is not None else (node_latest or event_start)
                summary_text = str(r["summary"] or "")

                raw_model = r["model"]
                cleaned_model = str(raw_model).strip() if raw_model is not None else ""
                model_val: Optional[str] = cleaned_model or None

                src_type_str = str(r["source_type"] or "messages").strip().lower()
                notes.append(
                    {
                        "node_id": node_id,
                        "session_id": str(r["session_id"]),
                        "depth": int(r["depth"] or 0),
                        "headline": derive_headline(summary_text),
                        "summary": summary_text,
                        "token_count": int(r["token_count"] or 0),
                        "source_token_count": int(r["source_token_count"] or 0),
                        "source_type": src_type_str,
                        "child_node_ids": direct_ids if src_type_str == "nodes" else [],
                        "source_count": len(leaf_store_ids) if leaf_store_ids else len(direct_ids),
                        "direct_source_count": len(direct_ids),
                        "expand_hint": str(r["expand_hint"] or ""),
                        "model": model_val,
                        "escalation_level": r["escalation_level"],
                        "event_time_start": event_start,
                        "event_time_end": event_end,
                        "event_time_start_iso": _iso_or_none(event_start),
                        "event_time_end_iso": _iso_or_none(event_end),
                        "created_at": node_created,
                        "created_at_iso": _iso_or_none(node_created),
                        "_sort_ordinal": min_ord if min_ord is not None else (1 << 62),
                    }
                )

            # Order leaves (depth 0) by event_time_start and rollups (depth > 0) by event_time_end
            # (completion time) so rollups appear chronologically after the leaves they summarize.
            notes.sort(
                key=lambda n: (
                    (
                        n["event_time_end"]
                        if int(n["depth"]) > 0 and n["event_time_end"] is not None
                        else n["event_time_start"]
                    )
                    if (
                        (int(n["depth"]) > 0 and n["event_time_end"] is not None)
                        or n["event_time_start"] is not None
                    )
                    else float("inf"),
                    int(n["depth"]),
                    n["_sort_ordinal"],
                    n["node_id"],
                )
            )
            for n in notes:
                n.pop("_sort_ordinal", None)

            return {
                "available": True,
                "session_id": session_id,
                "notes": notes,
                "empty_reason": None,
            }
        except sqlite3.Error as exc:
            logger.warning("hermes-scribe failed reading lcm.db summary_nodes: %s", exc)
            return {
                "available": False,
                "session_id": session_id,
                "notes": [],
                "empty_reason": f"lcm_db_error: {exc}",
            }
        finally:
            conn.close()

    def get_session_telemetry(
        self,
        session_id: str,
        *,
        d0_warning_threshold: int = 10,
    ) -> Optional[dict[str, Any]]:
        """Aggregate read-only LCM-X compaction & DAG telemetry for a session.

        Returns ``None`` gracefully when ``lcm.db`` is missing, unreadable, or has
        zero summary nodes for the session. Excludes sentinel timestamps
        (``<= 2000-01-02``) from velocity/cadence math and clamps burn velocity
        denominators to ``max(duration_min, 1.0)``.
        """
        listing = self.list_session_notes(session_id)
        if not listing.get("available"):
            return None
        notes: list[dict[str, Any]] = list(listing.get("notes") or [])
        if not notes:
            return None

        condensed_ids: set[int] = set()
        for n in notes:
            if int(n.get("depth") or 0) > 0:
                for cid in n.get("child_node_ids") or []:
                    try:
                        condensed_ids.add(int(cid))
                    except (TypeError, ValueError):
                        continue

        frontier_nodes = [n for n in notes if int(n["node_id"]) not in condensed_ids]
        d0_nodes = [n for n in notes if int(n.get("depth") or 0) == 0]

        def _bucket_depths(items: list[dict[str, Any]]) -> dict[str, int]:
            d0 = d1 = d2_plus = 0
            for it in items:
                d = int(it.get("depth") or 0)
                if d <= 0:
                    d0 += 1
                elif d == 1:
                    d1 += 1
                else:
                    d2_plus += 1
            return {"d0": d0, "d1": d1, "d2_plus": d2_plus}

        depth_counts = _bucket_depths(notes)
        frontier_depth_counts = _bucket_depths(frontier_nodes)

        # Base compaction series: Depth-0 leaves carry raw turn token counts;
        # fall back to frontier nodes only if a synthetic fixture has no Depth-0 leaves.
        compaction_nodes = d0_nodes if d0_nodes else frontier_nodes
        compaction_nodes = sorted(
            compaction_nodes,
            key=lambda n: (
                n["event_time_end"]
                if n.get("event_time_end") is not None
                else (n["event_time_start"] if n.get("event_time_start") is not None else float("inf")),
                int(n["node_id"]),
            ),
        )

        total_raw_tokens = sum(max(0, int(n.get("source_token_count") or 0)) for n in compaction_nodes)
        total_messages = sum(max(0, int(n.get("source_count") or 0)) for n in compaction_nodes)
        frontier_summary_tokens = sum(max(0, int(n.get("token_count") or 0)) for n in frontier_nodes)
        reclaimed_tokens = max(0, total_raw_tokens - frontier_summary_tokens)
        compression_ratio = (
            round(total_raw_tokens / frontier_summary_tokens, 1)
            if frontier_summary_tokens > 0 and total_raw_tokens > 0
            else 0.0
        )
        saved_pct = (
            round((reclaimed_tokens / total_raw_tokens) * 100.0, 1)
            if total_raw_tokens > 0
            else 0.0
        )
        avg_leaf_tokens = (
            round(sum(max(0, int(n.get("token_count") or 0)) for n in d0_nodes) / len(d0_nodes))
            if d0_nodes
            else 0
        )

        series: list[dict[str, Any]] = []
        valid_starts: list[float] = []
        valid_ends: list[float] = []
        valid_durations: list[float] = []
        peak_burn: Optional[dict[str, Any]] = None

        for idx, n in enumerate(compaction_nodes, start=1):
            start_ts = _parse_real_timestamp(n.get("event_time_start"))
            end_ts = _parse_real_timestamp(n.get("event_time_end"))
            raw_tok = max(0, int(n.get("source_token_count") or 0))
            sum_tok = max(0, int(n.get("token_count") or 0))
            msg_cnt = max(0, int(n.get("source_count") or 0))
            ratio = round(raw_tok / sum_tok, 1) if sum_tok > 0 and raw_tok > 0 else 0.0

            duration_min: Optional[float] = None
            tok_per_min: Optional[float] = None
            if start_ts is not None and end_ts is not None and end_ts >= start_ts:
                raw_dur_min = (end_ts - start_ts) / 60.0
                clamped_min = max(raw_dur_min, 1.0)
                duration_min = round(clamped_min, 2)
                tok_per_min = round(raw_tok / clamped_min, 1)
                valid_starts.append(start_ts)
                valid_ends.append(end_ts)
                valid_durations.append(raw_dur_min)

            point = {
                "index": idx,
                "node_id": int(n["node_id"]),
                "depth": int(n.get("depth") or 0),
                "start_ts": start_ts,
                "end_ts": end_ts,
                "start_iso": _iso_or_none(start_ts),
                "end_iso": _iso_or_none(end_ts),
                "duration_min": duration_min,
                "raw_tokens": raw_tok,
                "summary_tokens": sum_tok,
                "ratio": ratio,
                "tok_per_min": tok_per_min,
                "msg_count": msg_cnt,
                "headline": str(n.get("headline") or "Session summary"),
            }
            series.append(point)
            if tok_per_min is not None and (peak_burn is None or tok_per_min > float(peak_burn["tok_per_min"])):
                peak_burn = {
                    "node_id": int(n["node_id"]),
                    "index": idx,
                    "tok_per_min": tok_per_min,
                    "start_ts": start_ts,
                    "start_iso": _iso_or_none(start_ts),
                    "headline": str(n.get("headline") or "Session summary"),
                }

        wall_duration_min: Optional[float] = None
        avg_min: Optional[float] = None
        if valid_starts and valid_ends:
            span_min = max(0.0, (max(valid_ends) - min(valid_starts)) / 60.0)
            wall_duration_min = round(span_min, 1)
            if len(valid_durations) > 0:
                avg_min = round(
                    (span_min / len(valid_durations)) if span_min > 0 else (sum(valid_durations) / len(valid_durations)),
                    1,
                )

        avg_msgs = round(total_messages / len(series), 1) if series else 0.0
        d0_rollup_warning = (
            frontier_depth_counts["d0"] >= max(1, int(d0_warning_threshold))
            and (depth_counts["d1"] + depth_counts["d2_plus"]) == 0
        )

        return {
            "available": True,
            "node_count": len(notes),
            "frontier_count": len(frontier_nodes),
            "total_raw_tokens": total_raw_tokens,
            "frontier_summary_tokens": frontier_summary_tokens,
            "reclaimed_tokens": reclaimed_tokens,
            "compression_ratio": compression_ratio,
            "saved_pct": saved_pct,
            "total_messages": total_messages,
            "wall_duration_min": wall_duration_min,
            "cadence": {
                "avg_min": avg_min,
                "avg_msgs": avg_msgs,
            },
            "depth_counts": depth_counts,
            "frontier_depth_counts": frontier_depth_counts,
            "avg_leaf_tokens": avg_leaf_tokens,
            "d0_rollup_warning": d0_rollup_warning,
            "peak_burn": peak_burn,
            "series": series,
        }

    def _resolve_state_msg_ids_by_uids(self, uids: list[str]) -> dict[str, int]:
        """Optionally map 32-hex ``message_uid`` values to global ``state.db`` ``messages.id``."""
        if not uids or self.state_db_path is None or not self.state_db_path.exists():
            return {}
        try:
            conn = open_readonly_sqlite(self.state_db_path, timeout_s=self.timeout_s)
        except Exception:
            return {}
        try:
            if not _table_exists(conn, "messages"):
                return {}
            cols = _table_columns(conn, "messages")
            if "message_uid" not in cols:
                return {}
            mapping: dict[str, int] = {}
            chunk_size = 400
            for i in range(0, len(uids), chunk_size):
                batch = uids[i : i + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT message_uid, MAX(id) AS msg_id
                      FROM messages
                     WHERE message_uid IN ({placeholders})
                     GROUP BY message_uid
                    """,
                    batch,
                ).fetchall()
                for r in rows:
                    if r["message_uid"] and r["msg_id"] is not None:
                        mapping[str(r["message_uid"])] = int(r["msg_id"])
            return mapping
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def get_node_source_turns(
        self,
        node_id: int,
        *,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return exact verbatim source turns for a summary node (recursively expanding rollups)."""
        if not self.lcm_db_path.exists():
            return {
                "available": False,
                "node_id": int(node_id),
                "turns": [],
                "total": 0,
                "error": "lcm_db_not_found",
            }
        try:
            conn = open_readonly_sqlite(self.lcm_db_path, timeout_s=self.timeout_s)
        except Exception as exc:
            logger.warning("hermes-scribe could not open lcm.db for turns: %s", exc)
            return {
                "available": False,
                "node_id": int(node_id),
                "turns": [],
                "total": 0,
                "error": str(exc),
            }

        try:
            if not _table_exists(conn, "summary_nodes") or not _table_exists(conn, "messages"):
                return {
                    "available": False,
                    "node_id": int(node_id),
                    "turns": [],
                    "total": 0,
                    "error": "required_tables_missing",
                }
            node_row = conn.execute(
                "SELECT node_id, session_id, depth, source_type, summary, expand_hint FROM summary_nodes WHERE node_id = ?",
                (int(node_id),),
            ).fetchone()
            if node_row is None:
                return {
                    "available": True,
                    "node_id": int(node_id),
                    "turns": [],
                    "total": 0,
                    "error": "node_not_found",
                }

            leaf_store_ids = self._collect_leaf_store_ids(conn, int(node_id))
            total = len(leaf_store_ids)
            if total == 0:
                return {
                    "available": True,
                    "node_id": int(node_id),
                    "session_id": str(node_row["session_id"]),
                    "depth": int(node_row["depth"] or 0),
                    "headline": derive_headline(str(node_row["summary"] or "")),
                    "turns": [],
                    "total": 0,
                }

            msg_cols = _table_columns(conn, "messages")
            has_observed_at = "observed_at" in msg_cols
            has_occ = _table_exists(conn, "occurrence_bindings")
            has_uid = _table_exists(conn, "host_uid_bindings")

            # Fetch all leaf messages first so we sort accurately by real event_time + ordinal before paging.
            raw_turns: list[dict[str, Any]] = []
            uids_seen: list[str] = []
            chunk_size = 400
            for start in range(0, len(leaf_store_ids), chunk_size):
                batch = leaf_store_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                obs_col = ", m.observed_at AS observed_at" if has_observed_at else ", NULL AS observed_at"
                rows = conn.execute(
                    f"""
                    SELECT m.store_id, m.session_id, m.role, m.content,
                           m.tool_call_id, m.tool_calls, m.tool_name,
                           m.timestamp, m.token_estimate{obs_col}
                      FROM messages m
                     WHERE m.store_id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()

                occ_by_store: dict[int, tuple[Optional[int], Optional[float]]] = {}
                if has_occ:
                    for orow in conn.execute(
                        f"SELECT store_id, MIN(ordinal) AS ord, MIN(stamp) AS st FROM occurrence_bindings WHERE store_id IN ({placeholders}) GROUP BY store_id",
                        batch,
                    ).fetchall():
                        occ_by_store[int(orow["store_id"])] = (
                            int(orow["ord"]) if orow["ord"] is not None else None,
                            _parse_real_timestamp(orow["st"]),
                        )

                uid_by_store: dict[int, str] = {}
                if has_uid:
                    for urow in conn.execute(
                        f"""
                        SELECT store_id, uid
                          FROM host_uid_bindings
                         WHERE store_id IN ({placeholders})
                         ORDER BY CASE WHEN kind = 'canonical' THEN 0 ELSE 1 END, created_at ASC
                        """,
                        batch,
                    ).fetchall():
                        sid = int(urow["store_id"])
                        if sid not in uid_by_store and urow["uid"]:
                            uid_by_store[sid] = str(urow["uid"])

                for r in rows:
                    sid = int(r["store_id"])
                    ordinal, occ_stamp = occ_by_store.get(sid, (None, None))
                    event_time = (
                        _parse_real_timestamp(r["observed_at"])
                        or occ_stamp
                        or _parse_real_timestamp(r["timestamp"])
                    )
                    uid = uid_by_store.get(sid)
                    if uid:
                        uids_seen.append(uid)

                    tool_calls_parsed: Any = None
                    raw_tc = r["tool_calls"]
                    if isinstance(raw_tc, str) and raw_tc.strip():
                        try:
                            tool_calls_parsed = json.loads(raw_tc)
                        except json.JSONDecodeError:
                            tool_calls_parsed = raw_tc

                    raw_turns.append(
                        {
                            "store_id": sid,
                            "session_id": str(r["session_id"]),
                            "role": str(r["role"]),
                            "content": str(r["content"] or ""),
                            "tool_name": str(r["tool_name"]) if r["tool_name"] else None,
                            "tool_call_id": str(r["tool_call_id"]) if r["tool_call_id"] else None,
                            "tool_calls": tool_calls_parsed,
                            "token_estimate": int(r["token_estimate"] or 0),
                            "message_uid": uid,
                            "msg_id": None,
                            "event_time": event_time,
                            "event_time_iso": _iso_or_none(event_time),
                            "_ordinal": ordinal if ordinal is not None else (1 << 62),
                        }
                    )

            raw_turns.sort(
                key=lambda t: (
                    t["_ordinal"],
                    t["event_time"] if t["event_time"] is not None else float("inf"),
                    t["store_id"],
                )
            )

            # Page after canonical ordering, then enrich state.db global msg_id for paged rows.
            safe_offset = max(0, int(offset))
            safe_limit = max(1, min(int(limit), 500))
            paged = raw_turns[safe_offset : safe_offset + safe_limit]
            paged_uids = [t["message_uid"] for t in paged if t.get("message_uid")]
            uid_to_msg_id = self._resolve_state_msg_ids_by_uids(paged_uids)
            for t in paged:
                uid = t.get("message_uid")
                if uid and uid in uid_to_msg_id:
                    t["msg_id"] = uid_to_msg_id[uid]
                t.pop("_ordinal", None)

            return {
                "available": True,
                "node_id": int(node_id),
                "session_id": str(node_row["session_id"]),
                "depth": int(node_row["depth"] or 0),
                "headline": derive_headline(str(node_row["summary"] or "")),
                "expand_hint": str(node_row["expand_hint"] or ""),
                "total": total,
                "offset": safe_offset,
                "limit": safe_limit,
                "turns": paged,
            }
        except sqlite3.Error as exc:
            logger.warning("hermes-scribe failed expanding lcm.db node %s: %s", node_id, exc)
            return {
                "available": False,
                "node_id": int(node_id),
                "turns": [],
                "total": 0,
                "error": str(exc),
            }
        finally:
            conn.close()
