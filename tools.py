"""Agent-callable ``scribe_pinboard`` tool schema and JSON-string handler.

Gate 0 invariant: EVERY tool handler MUST return a JSON-encoded string
(``json.dumps({...})``), never a raw Python ``dict``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from .config import ScribeConfig
from .provenance import resolve_snippet_provenance
from .pinboard_store import (
    PinboardBudgetError,
    PinboardStore,
    VALID_CATEGORIES,
    VALID_STATUS_FILTERS,
)

logger = logging.getLogger(__name__)

SCRIBE_PINBOARD_SCHEMA: dict[str, Any] = {
    "name": "scribe_pinboard",
    "description": (
        "Read or manage the active session's Pinboard of high-priority pinned "
        "constraints, decisions, specs, parking-lot items, and notes. You may check off ('check') "
        "or restore ('uncheck') any pin including user pins (recording a concise reason for full "
        "reversibility); hard-deleting ('remove') a user ('You') pin still requires explicit confirmation."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["read", "pin", "update", "check", "uncheck", "remove"],
                "description": (
                    "Operation to perform: 'read' (supports status='active'|'checked'|'all' and query), "
                    "'pin' (alias 'add'), 'update', 'check' (alias 'resolve'), 'uncheck' (alias 'reopen'), "
                    "or 'remove' (alias 'unpin')."
                ),
            },
            "text": {
                "type": "string",
                "description": "Concise 1-2 sentence text for 'pin' or 'update'.",
            },
            "category": {
                "type": "string",
                "enum": sorted(VALID_CATEGORIES),
                "description": "Pin category ('constraint', 'decision', 'spec', 'parking_lot', or 'note').",
            },
            "status": {
                "type": "string",
                "enum": sorted(VALID_STATUS_FILTERS),
                "description": "Filter for 'read': 'active' (default), 'checked' (archived), or 'all'.",
            },
            "query": {
                "type": "string",
                "description": "Optional case-insensitive substring filter for 'read' (matches text or checked_reason).",
            },
            "pin_id": {
                "type": "string",
                "description": "Target pin_id (e.g., 'pin_a1b2c3d4e5') required for 'update', 'check', 'uncheck', and 'remove'.",
            },
            "reason": {
                "type": "string",
                "description": "Optional short rationale when checking off a pin via action='check'.",
            },
            "snippet": {
                "type": "string",
                "description": "Optional short verbatim quote from the chat so Python can attach deterministic message provenance.",
            },
            "source_node_id": {
                "type": "integer",
                "description": "Optional LCM-X summary node_id when promoting a Session Note.",
            },
            "confirm_user_pin": {
                "type": "boolean",
                "description": "Set true ONLY when the user explicitly asked to hard-delete ('remove') one of their own 'You' pins.",
            },
        },
        "required": ["action"],
    },
}


def _json_ok(**payload: Any) -> str:
    return json.dumps({"ok": True, **payload}, ensure_ascii=False)


def _json_error(error: str, **extra: Any) -> str:
    return json.dumps({"ok": False, "error": error, **extra}, ensure_ascii=False)


def make_pinboard_tool_handler(
    *,
    store: PinboardStore,
    config_loader: Callable[[], ScribeConfig],
    state_db_path_loader: Callable[[], Optional[Path]],
    lcm_db_path_loader: Callable[[], Optional[Path]],
    on_pinboard_updated: Optional[Callable[[str, int, str], None]] = None,
) -> Callable[..., str]:
    """Build the ``scribe_pinboard`` handler returning JSON-encoded strings."""

    def handle_scribe_pinboard(args: dict[str, Any], **kwargs: Any) -> str:
        try:
            payload = args if isinstance(args, dict) else {}
            raw_action = str(payload.get("action") or "").strip().lower()
            action_aliases = {
                "add": "pin",
                "resolve": "check",
                "reopen": "uncheck",
                "unpin": "remove",
            }
            action = action_aliases.get(raw_action, raw_action)
            session_id = str(kwargs.get("session_id") or payload.get("session_id") or "").strip()
            if not session_id:
                return _json_error("No active session_id available for scribe_pinboard.")

            cfg = config_loader()

            if action == "read":
                category = payload.get("category")
                status = str(payload.get("status") or "active").strip().lower()
                query = payload.get("query")
                snap = store.session_snapshot(
                    session_id,
                    category=category,
                    status=status,
                    query=str(query) if query is not None else None,
                    max_tokens=cfg.max_tokens,
                )
                store.record_metric(
                    session_id=session_id,
                    sync_mode=cfg.sync_mode,
                    event_type="tool_read",
                    injected_tokens_est=snap["est_tokens"],
                    active_pin_count=snap["active_count"],
                    pinboard_version=snap["version"],
                )
                return _json_ok(
                    action="read",
                    sync_mode=cfg.sync_mode,
                    query=str(query).strip() if query else None,
                    **snap,
                )

            if action == "pin":
                text = str(payload.get("text") or "").strip()
                if not text:
                    return _json_error("action='pin' requires non-empty 'text'.")
                category = str(payload.get("category") or "note").strip().lower()
                snippet = str(payload.get("snippet") or "").strip()
                source_node_id = payload.get("source_node_id")

                msg_id: Optional[int] = None
                message_uid: Optional[str] = None
                if snippet:
                    prov = resolve_snippet_provenance(
                        session_id=session_id,
                        snippet=snippet,
                        state_db_path=state_db_path_loader(),
                        lcm_db_path=lcm_db_path_loader(),
                    )
                    msg_id = prov.msg_id
                    message_uid = prov.message_uid

                item = store.add_pin(
                    session_id,
                    text,
                    category=category,
                    source="agent",
                    source_msg_id=msg_id,
                    source_message_uid=message_uid,
                    source_node_id=int(source_node_id) if source_node_id is not None else None,
                    max_tokens=cfg.max_tokens,
                    max_auto_pins=cfg.max_auto_pins,
                )
                snap = store.session_snapshot(session_id, max_tokens=cfg.max_tokens)
                if callable(on_pinboard_updated):
                    on_pinboard_updated(session_id, snap["version"], "pin")
                return _json_ok(
                    action="pin",
                    item=item.to_dict(),
                    version=snap["version"],
                    est_tokens=snap["est_tokens"],
                    max_tokens=cfg.max_tokens,
                )

            if action == "update":
                pin_id = str(payload.get("pin_id") or "").strip()
                if not pin_id:
                    return _json_error("action='update' requires 'pin_id'.")
                text_val = payload.get("text")
                cat_val = payload.get("category")
                if text_val is None and cat_val is None:
                    return _json_error("action='update' requires 'text' and/or 'category'.")
                item = store.update_pin(
                    pin_id,
                    text=str(text_val) if text_val is not None else None,
                    category=str(cat_val) if cat_val is not None else None,
                    max_tokens=cfg.max_tokens,
                )
                snap = store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
                if callable(on_pinboard_updated):
                    on_pinboard_updated(item.session_id, snap["version"], "update")
                return _json_ok(
                    action="update",
                    item=item.to_dict(),
                    version=snap["version"],
                    est_tokens=snap["est_tokens"],
                    max_tokens=cfg.max_tokens,
                )

            if action == "check":
                pin_id = str(payload.get("pin_id") or "").strip()
                if not pin_id:
                    return _json_error("action='check' requires 'pin_id'.")
                reason = payload.get("reason")
                item = store.check_pin(
                    pin_id,
                    actor="agent",
                    reason=str(reason) if reason is not None else None,
                )
                snap = store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
                if callable(on_pinboard_updated):
                    on_pinboard_updated(item.session_id, snap["version"], "check")
                return _json_ok(
                    action="check",
                    item=item.to_dict(),
                    version=snap["version"],
                    est_tokens=snap["est_tokens"],
                    max_tokens=cfg.max_tokens,
                    active_count=snap["active_count"],
                    checked_count=snap["checked_count"],
                )

            if action == "uncheck":
                pin_id = str(payload.get("pin_id") or "").strip()
                if not pin_id:
                    return _json_error("action='uncheck' requires 'pin_id'.")
                item = store.uncheck_pin(pin_id, actor="agent", max_tokens=cfg.max_tokens)
                snap = store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
                if callable(on_pinboard_updated):
                    on_pinboard_updated(item.session_id, snap["version"], "uncheck")
                return _json_ok(
                    action="uncheck",
                    item=item.to_dict(),
                    version=snap["version"],
                    est_tokens=snap["est_tokens"],
                    max_tokens=cfg.max_tokens,
                    active_count=snap["active_count"],
                    checked_count=snap["checked_count"],
                )

            if action == "remove":
                pin_id = str(payload.get("pin_id") or "").strip()
                if not pin_id:
                    return _json_error(f"action={raw_action!r} requires 'pin_id'.")
                confirm = bool(payload.get("confirm_user_pin", False))
                item = store.unpin(pin_id, actor="agent", confirm_user_pin=confirm)
                snap = store.session_snapshot(item.session_id, max_tokens=cfg.max_tokens)
                if callable(on_pinboard_updated):
                    on_pinboard_updated(item.session_id, snap["version"], "unpin")
                return _json_ok(
                    action=raw_action if raw_action in {"remove", "unpin"} else "remove",
                    pin_id=item.pin_id,
                    version=snap["version"],
                    est_tokens=snap["est_tokens"],
                    max_tokens=cfg.max_tokens,
                    active_count=snap["active_count"],
                    checked_count=snap["checked_count"],
                )

            return _json_error(
                f"Unknown action {raw_action!r}; expected one of: read, pin, update, check, uncheck, remove."
            )
        except PinboardBudgetError as exc:
            return _json_error(
                str(exc),
                code="budget_exceeded",
                current_tokens=exc.current_tokens,
                proposed_tokens=exc.proposed_tokens,
                max_tokens=exc.max_tokens,
            )
        except PermissionError as exc:
            return _json_error(str(exc), code="user_pin_protected")
        except KeyError as exc:
            return _json_error(str(exc), code="not_found")
        except ValueError as exc:
            return _json_error(str(exc), code="invalid_argument")
        except Exception as exc:
            logger.warning("scribe_pinboard tool failed: %s", exc, exc_info=True)
            return _json_error(f"Internal error in scribe_pinboard: {exc}")

    return handle_scribe_pinboard
