"""hermes-scribe — Companion Pinboard & Read-Only LCM-X Session Notes plugin for Hermes Agent.

Standard companion plugin (NOT a ContextEngine) designed to run cleanly alongside
``context.engine: lcm-x`` with zero collision and zero background LLM calls.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from .clarify_capture import ClarifyDecisionCapture
from .config import PLUGIN_ID, ScribeConfig, get_hermes_home_dir, load_scribe_config, save_sync_mode
from .lcm_reader import LcmSessionNotesReader
from .provenance import lookup_message_context, resolve_snippet_provenance
from .pinboard_store import PinboardStore
from .sync import PinboardSyncEngine
from .tools import SCRIBE_PINBOARD_SCHEMA, make_pinboard_tool_handler

logger = logging.getLogger(__name__)

_RUNTIME_LOCK = threading.RLock()
_RUNTIME: Optional["ScribeRuntime"] = None


def _broadcast_event(event: str, payload: dict[str, Any]) -> None:
    """Best-effort broadcast to connected Hermes Desktop clients (never raises)."""
    try:
        from hermes_cli.plugin_events import broadcast_plugin_event

        broadcast_plugin_event(PLUGIN_ID, event, payload)
    except Exception:
        logger.debug("hermes-scribe event broadcast skipped (%s)", event, exc_info=True)


class ScribeRuntime:
    """Shared runtime container used by agent hooks, tool handler, and dashboard API."""

    def __init__(
        self,
        *,
        hermes_home: Optional[Path] = None,
        get_config: Optional[Callable[[str, Any], Any]] = None,
        set_config: Optional[Callable[[str, Any], None]] = None,
        config_overrides: Optional[dict[str, Any]] = None,
        event_broadcaster: Optional[Callable[[str, dict[str, Any]], None]] = None,
    ) -> None:
        self.hermes_home = get_hermes_home_dir(hermes_home)
        self._get_config = get_config
        self._set_config = set_config
        self._overrides = dict(config_overrides or {})
        self._broadcaster = event_broadcaster or _broadcast_event
        self._lock = threading.RLock()

        initial_cfg = self.get_config()
        self.store = PinboardStore(initial_cfg.resolved_pinboard_db_path(self.hermes_home))
        self.sync = PinboardSyncEngine(
            self.store,
            self.get_config,
            on_notes_updated=self.notify_notes_updated,
        )
        self.clarify = ClarifyDecisionCapture(
            self.store,
            self.get_config,
            on_pinboard_updated=self.notify_pinboard_updated,
        )
        self.tool_handler = make_pinboard_tool_handler(
            store=self.store,
            config_loader=self.get_config,
            state_db_path_loader=lambda: self.get_config().resolved_state_db_path(self.hermes_home),
            lcm_db_path_loader=lambda: self.get_config().resolved_lcm_db_path(self.hermes_home),
            on_pinboard_updated=self.notify_pinboard_updated,
        )

    def get_config(self) -> ScribeConfig:
        with self._lock:
            overrides = dict(self._overrides)
        return load_scribe_config(self._get_config, overrides=overrides)

    def set_sync_mode(self, sync_mode: str) -> ScribeConfig:
        cleaned = save_sync_mode(sync_mode, set_config=self._set_config)
        with self._lock:
            self._overrides["sync_mode"] = cleaned
        cfg = self.get_config()
        self._broadcaster("config_updated", {"sync_mode": cfg.sync_mode})
        return cfg

    def lcm_reader(self) -> LcmSessionNotesReader:
        cfg = self.get_config()
        return LcmSessionNotesReader(
            cfg.resolved_lcm_db_path(self.hermes_home),
            state_db_path=cfg.resolved_state_db_path(self.hermes_home),
        )

    def resolve_snippet(self, *, session_id: str, snippet: str) -> dict[str, Any]:
        cfg = self.get_config()
        prov = resolve_snippet_provenance(
            session_id=session_id,
            snippet=snippet,
            state_db_path=cfg.resolved_state_db_path(self.hermes_home),
            lcm_db_path=cfg.resolved_lcm_db_path(self.hermes_home),
        )
        return prov.to_dict()

    def lookup_pin_source(
        self,
        pin_id: str,
        *,
        window: int = 2,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        item = self.store.get_item(pin_id)
        if item is None:
            raise KeyError(f"Pinboard pin not found: {pin_id}")
        if item.source_node_id is not None:
            turns = self.lcm_reader().get_node_source_turns(
                item.source_node_id, limit=limit, offset=offset
            )
            return {
                "kind": "lcm_node",
                "node_id": item.source_node_id,
                "pin": item.to_dict(),
                **turns,
            }
        cfg = self.get_config()
        ctx = lookup_message_context(
            session_id=item.session_id,
            msg_id=item.source_msg_id,
            message_uid=item.source_message_uid,
            state_db_path=cfg.resolved_state_db_path(self.hermes_home),
            window=window,
        )
        return {"kind": "state_message", "pin": item.to_dict(), **ctx}

    def notify_pinboard_updated(self, session_id: str, version: int, action: str) -> None:
        self._broadcaster(
            "pinboard_updated",
            {"session_id": session_id, "version": version, "action": action},
        )

    def notify_notes_updated(self, session_id: str) -> None:
        self._broadcaster("notes_updated", {"session_id": session_id})

    def get_session_telemetry(self, session_id: str) -> dict[str, Any]:
        """Aggregate read-only LCM-X, Pinboard, and KV-cache sync telemetry in one call."""
        cfg = self.get_config()
        lcm_payload = self.lcm_reader().get_session_telemetry(session_id) if session_id else None
        pb_and_sync = self.store.get_telemetry_breakdown(
            session_id,
            sync_mode=cfg.sync_mode,
            max_tokens=cfg.max_tokens,
        )
        return {
            "session_id": session_id,
            "lcm": lcm_payload,
            "pinboard": pb_and_sync["pinboard"],
            "sync": pb_and_sync["sync"],
        }


def ensure_runtime(
    *,
    hermes_home: Optional[Path] = None,
    get_config: Optional[Callable[[str, Any], Any]] = None,
    set_config: Optional[Callable[[str, Any], None]] = None,
    config_overrides: Optional[dict[str, Any]] = None,
    force_new: bool = False,
) -> ScribeRuntime:
    """Return the active process-wide ScribeRuntime (shared with dashboard/plugin_api.py)."""
    global _RUNTIME
    with _RUNTIME_LOCK:
        if _RUNTIME is None or force_new:
            _RUNTIME = ScribeRuntime(
                hermes_home=hermes_home,
                get_config=get_config,
                set_config=set_config,
                config_overrides=config_overrides,
            )
        return _RUNTIME


def register(ctx: Any) -> None:
    """Hermes Agent plugin entry point."""
    hermes_home: Optional[Path] = None
    try:
        owner_home = getattr(getattr(ctx, "_manager", None), "owner_home", None)
        if owner_home is not None:
            hermes_home = Path(owner_home)
    except Exception:
        hermes_home = None

    get_cfg = getattr(ctx, "get_config", None)
    set_cfg = getattr(ctx, "set_config", None)
    runtime = ensure_runtime(
        hermes_home=hermes_home,
        get_config=get_cfg if callable(get_cfg) else None,
        set_config=set_cfg if callable(set_cfg) else None,
        force_new=True,
    )

    # 1. Register scribe_pinboard tool (always returns JSON string)
    ctx.register_tool(
        name="scribe_pinboard",
        toolset="scribe",
        schema=SCRIBE_PINBOARD_SCHEMA,
        handler=runtime.tool_handler,
        description="Read or update the session Pinboard.",
        emoji="📝",
    )

    # 2. Register standard lifecycle hooks (zero collision with context.engine: lcm-x)
    ctx.register_hook("pre_llm_call", runtime.sync.on_pre_llm_call)
    ctx.register_hook("post_compaction", runtime.sync.on_post_compaction)
    ctx.register_hook("post_tool_call", runtime.clarify.on_post_tool_call)
    ctx.register_hook("transform_tool_result", runtime.clarify.on_transform_tool_result)
    ctx.register_hook("on_session_start", runtime.sync.on_session_start)
    ctx.register_hook("on_session_reset", runtime.sync.on_session_reset)

    # 3. Register llm_request middleware (active ONLY when sync_mode == 'header_rewrite')
    register_mw = getattr(ctx, "register_middleware", None)
    if callable(register_mw):
        register_mw("llm_request", runtime.sync.on_llm_request)

    # 4. Register paired read-only skill explicitly (Gate 0 rule)
    skill_path = Path(__file__).resolve().parent / "skills" / "scribe-pinboard" / "SKILL.md"
    register_skill = getattr(ctx, "register_skill", None)
    if callable(register_skill) and skill_path.exists():
        register_skill(
            "scribe-pinboard",
            skill_path,
            description="Discipline for using hermes-scribe's Pinboard alongside hermes-lcm-x.",
        )

    cfg = runtime.get_config()
    logger.info(
        "hermes-scribe registered (sync_mode=%s, clarify_capture=%s, max_tokens=%d, max_chars=%d, db=%s)",
        cfg.sync_mode,
        cfg.clarify_decision_capture,
        cfg.max_tokens,
        cfg.max_chars,
        runtime.store.db_path,
    )
