"""Configurable A/B/C Pinboard sync engine for hermes-scribe.

Wired to verified Hermes v1.0.3 plugin hooks and middleware with zero collision
against ``hermes-lcm-x``:

- ``header_rewrite``: uses ``llm_request`` middleware to inject/replace a single
  ephemeral ``[Active Pinboard]`` block into the outgoing request's system/header
  slot on every API call without touching ``api_content`` (preventing cumulative
  N-turn duplication).
- ``header_plus_tail_delta`` (default): uses ``pre_llm_call`` + ``post_compaction``.
  Injects full Pinboard once at session start (or first turn with pins) and again
  after compaction; Hermes's ``api_content`` sidecar replays that base turn cleanly
  with 100% prefix-cache reuse, and mid-session edits append only a compact
  ``[Pinboard Delta]`` on the edit turn.
- ``pull_tool_with_flag``: uses ``pre_llm_call`` + ``post_compaction``. Never dumps
  full Pinboard text; appends only a 1-line notice on edit/post-compaction turns
  prompting ``scribe_pinboard(action="read")``.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
from typing import Any, Callable, Optional

from .config import HARD_MAX_CHARS_CEILING, IGNORED_PLATFORMS, ScribeConfig
from .pinboard_store import PinboardItem, PinboardStore, estimate_tokens

logger = logging.getLogger(__name__)

HEADER_BLOCK_START = "<!-- hermes-scribe:pinboard:start -->"
HEADER_BLOCK_END = "<!-- hermes-scribe:pinboard:end -->"
BUDGET_PRESSURE_RATIO = 0.75
_HEADER_BLOCK_RE = re.compile(
    r"\n*" + re.escape(HEADER_BLOCK_START) + r".*?" + re.escape(HEADER_BLOCK_END) + r"\n*",
    re.DOTALL,
)


def should_skip_injection(*, session_id: Optional[str], platform: Optional[str]) -> bool:
    """Guardrail #2: never inject on missing session_id or background/synthetic platforms."""
    if not session_id or not isinstance(session_id, str) or not session_id.strip():
        return True
    plat = str(platform or "").strip().lower()
    if plat in IGNORED_PLATFORMS:
        return True
    return False


def _effective_char_cap(config: ScribeConfig) -> int:
    """Guardrail #3: enforce hard character ceiling strictly below Hermes's 10,000-char spill cap."""
    return min(max(500, int(config.max_chars)), HARD_MAX_CHARS_CEILING)


def _format_pin_line(item: PinboardItem, *, prefix: str = "-") -> str:
    src_label = {"user": "You", "agent": "Agent", "auto": "Auto"}.get(item.source, item.source)
    return f"{prefix} [{item.category}|{src_label}|{item.pin_id}] {item.text}"


def render_budget_pressure_hint(active_tokens: int, max_tokens: int) -> str:
    """Return a compact 1-line budget-pressure nudge when active tokens exceed 75% of max_tokens."""
    if max_tokens <= 0 or active_tokens <= BUDGET_PRESSURE_RATIO * max_tokens:
        return ""
    pct = round((active_tokens / max_tokens) * 100)
    return (
        f"[Pinboard budget notice: {active_tokens}/{max_tokens} est tokens ({pct}%) — "
        'check off completed or superseded pins via scribe_pinboard(action="check", pin_id=..., reason=...) to free space.]'
    )


def _append_within_cap(base: str, extra: str, cap: int) -> str:
    """Append ``extra`` to ``base`` while strictly honoring the hard character cap."""
    if not extra:
        return base[:cap]
    if not base:
        return extra[:cap]
    if len(base) + 1 + len(extra) <= cap:
        return f"{base}\n{extra}"
    avail = cap - len(extra) - 2
    if avail >= 64:
        return f"{base[:avail].rstrip()}…\n{extra}"
    return base[:cap]


def render_full_pinboard(
    items: list[PinboardItem],
    *,
    version: int,
    checked_count: int = 0,
    max_chars: int = HARD_MAX_CHARS_CEILING,
) -> str:
    """Render the full active Pinboard block within a hard character ceiling."""
    if not items and checked_count <= 0:
        return ""
    cap = min(max(200, int(max_chars)), HARD_MAX_CHARS_CEILING)
    if checked_count > 0:
        count_clause = (
            f"{len(items)} active · {checked_count} checked — "
            'use scribe_pinboard(action="read", status="checked") to inspect'
        )
    else:
        count_clause = f"{len(items)} pinned"
    if not items:
        header = f"[Active Pinboard (v{version}, {count_clause})]"
        return header[:cap]
    header = (
        f"[Active Pinboard (v{version}, {count_clause}) — "
        "High-priority session Pinboard; 'You' pins take precedence. "
        "Manage via scribe_pinboard.]"
    )
    lines: list[str] = [header]
    used = len(header)
    omitted = 0
    for idx, item in enumerate(items):
        line = _format_pin_line(item)
        # Reserve room for a possible truncation footer.
        reserve = 96 if idx < len(items) - 1 else 0
        if used + 1 + len(line) + reserve > cap:
            omitted = len(items) - idx
            break
        lines.append(line)
        used += 1 + len(line)
    if omitted > 0:
        footer = f"... (+{omitted} more pins omitted for size — call scribe_pinboard(action='read'))"
        if used + 1 + len(footer) <= cap:
            lines.append(footer)
    result = "\n".join(lines)
    if len(result) > cap:
        result = result[: cap - 1].rstrip() + "…"
    return result


def render_pinboard_delta(
    changed_items: list[PinboardItem],
    *,
    from_version: int,
    to_version: int,
    active_count: int,
    checked_count: int = 0,
    max_chars: int = HARD_MAX_CHARS_CEILING,
) -> str:
    """Render a compact mid-session Pinboard delta within the hard character ceiling."""
    if not changed_items:
        return ""
    cap = min(max(200, int(max_chars)), HARD_MAX_CHARS_CEILING)
    checked_suffix = (
        f' · {checked_count} checked — use scribe_pinboard(action="read", status="checked") to inspect'
        if checked_count > 0
        else ""
    )
    header = f"[Pinboard Delta (v{from_version}->v{to_version}, {active_count} active{checked_suffix})]"
    lines: list[str] = [header]
    used = len(header)
    omitted = 0
    for idx, item in enumerate(changed_items):
        if item.active and item.status == "active":
            prefix = "+ Updated/Pinned:"
            line = _format_pin_line(item, prefix=prefix)
        elif item.active and item.status == "checked":
            prefix = "- Checked off:"
            line = _format_pin_line(item, prefix=prefix)
            if item.checked_reason:
                who = item.checked_by or "user"
                line = f"{line} ({who}: {item.checked_reason})"
            elif item.checked_by:
                line = f"{line} (by {item.checked_by})"
        else:
            prefix = "- Unpinned:"
            line = _format_pin_line(item, prefix=prefix)
        reserve = 88 if idx < len(changed_items) - 1 else 0
        if used + 1 + len(line) + reserve > cap:
            omitted = len(changed_items) - idx
            break
        lines.append(line)
        used += 1 + len(line)
    if omitted > 0:
        footer = f"... (+{omitted} more changes — call scribe_pinboard(action='read'))"
        if used + 1 + len(footer) <= cap:
            lines.append(footer)
    result = "\n".join(lines)
    if len(result) > cap:
        result = result[: cap - 1].rstrip() + "…"
    return result


def render_pull_flag(*, version: int, active_count: int, checked_count: int = 0) -> str:
    """Render the minimal 1-line flag for ``pull_tool_with_flag`` mode."""
    if checked_count > 0:
        return (
            f"[Pinboard updated (v{version}, {active_count} active · {checked_count} checked) — "
            'call scribe_pinboard(action="read") if relevant]'
        )
    noun = "pin" if active_count == 1 else "pins"
    return (
        f"[Pinboard updated (v{version}, {active_count} active {noun}) — "
        'call scribe_pinboard(action="read") if relevant]'
    )


def _upsert_fenced_block(base_text: str, payload: str) -> str:
    """Replace or append the fenced hermes-scribe block inside a system prompt string."""
    cleaned = _HEADER_BLOCK_RE.sub("\n\n", base_text or "").strip()
    if not payload:
        return cleaned
    fenced = f"{HEADER_BLOCK_START}\n{payload}\n{HEADER_BLOCK_END}"
    return f"{cleaned}\n\n{fenced}" if cleaned else fenced


def _inject_into_system_content(content: Any, payload: str) -> Any:
    """Update either a plain string or a list of provider text blocks with the Pinboard block."""
    if isinstance(content, str):
        return _upsert_fenced_block(content, payload)
    if isinstance(content, list):
        blocks = copy.deepcopy(content)
        for idx, blk in enumerate(blocks):
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                if HEADER_BLOCK_START in blk["text"]:
                    updated = _upsert_fenced_block(blk["text"], payload)
                    if updated:
                        blk["text"] = updated
                    else:
                        blocks.pop(idx)
                    return blocks
        if payload:
            blocks.append({"type": "text", "text": f"{HEADER_BLOCK_START}\n{payload}\n{HEADER_BLOCK_END}"})
        return blocks
    return _upsert_fenced_block(str(content or ""), payload)


def apply_header_rewrite_to_request(request: dict[str, Any], payload: str) -> dict[str, Any]:
    """Return a copy of ``request`` with ``payload`` upserted in its system/header slot.

    Supports OpenAI Chat Completions (``messages[0]`` system/developer), Anthropic Messages
    (``system``), and OpenAI Responses / Codex (``instructions``). Never mutates caller input.
    """
    updated = copy.deepcopy(request)
    messages = updated.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") in {"system", "developer"}:
                msg["content"] = _inject_into_system_content(msg.get("content", ""), payload)
                return updated
        if "system" in updated:
            updated["system"] = _inject_into_system_content(updated["system"], payload)
            return updated
        if payload:
            messages.insert(0, {"role": "system", "content": _upsert_fenced_block("", payload)})
        return updated

    if "system" in updated:
        updated["system"] = _inject_into_system_content(updated["system"], payload)
        return updated

    if "instructions" in updated or "input" in updated:
        updated["instructions"] = _upsert_fenced_block(str(updated.get("instructions") or ""), payload)
        return updated

    return updated


class PinboardSyncEngine:
    """Coordinates Pinboard injection across all three A/B/C sync modes."""

    def __init__(
        self,
        store: PinboardStore,
        config_loader: Callable[[], ScribeConfig],
        *,
        on_notes_updated: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.store = store
        self._config_loader = config_loader
        self._on_notes_updated = on_notes_updated
        self._lock = threading.Lock()
        self._recorded_header_turns: dict[str, str] = {}
        self._last_budget_nudge_version: dict[str, int] = {}

    def _get_config(self) -> ScribeConfig:
        try:
            return self._config_loader()
        except Exception as exc:
            logger.warning("hermes-scribe failed to load config; using defaults: %s", exc)
            return ScribeConfig()

    def on_pre_llm_call(
        self,
        session_id: Optional[str] = None,
        user_message: Any = None,
        is_first_turn: bool = False,
        platform: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[dict[str, str]]:
        """Hermes ``pre_llm_call`` hook callback. Fail-open (returns ``None`` on error)."""
        del user_message, kwargs
        try:
            if should_skip_injection(session_id=session_id, platform=platform):
                return None
            assert session_id is not None

            cfg = self._get_config()
            state = self.store.get_session_state(session_id)
            active_items = self.store.list_items(session_id, status="active")
            checked_count = self.store.count_checked(session_id)
            max_chars = _effective_char_cap(cfg)

            active_tokens = sum(i.est_tokens for i in active_items)
            budget_hint = render_budget_pressure_hint(active_tokens, cfg.max_tokens)
            with self._lock:
                if not budget_hint:
                    self._last_budget_nudge_version.pop(session_id, None)
                    unseen_budget_hint = ""
                elif self._last_budget_nudge_version.get(session_id) != state.current_version:
                    unseen_budget_hint = budget_hint
                else:
                    unseen_budget_hint = ""

            if cfg.sync_mode == "header_rewrite":
                # Active pins are injected ephemerally in ``on_llm_request`` middleware.
                # Emit a 1-line 75% budget-pressure hint in pre_llm_call once per version when needed.
                if unseen_budget_hint:
                    with self._lock:
                        self._last_budget_nudge_version[session_id] = state.current_version
                    return {"context": unseen_budget_hint[:max_chars]}
                return None

            if cfg.sync_mode == "header_plus_tail_delta":
                return self._pre_llm_header_plus_tail_delta(
                    session_id=session_id,
                    cfg=cfg,
                    state_current_version=state.current_version,
                    state_last_injected=state.last_injected_version,
                    needs_full_refresh=state.needs_full_refresh or bool(is_first_turn),
                    active_items=active_items,
                    checked_count=checked_count,
                    budget_hint=budget_hint,
                    unseen_budget_hint=unseen_budget_hint,
                    max_chars=max_chars,
                )

            if cfg.sync_mode == "pull_tool_with_flag":
                return self._pre_llm_pull_tool_with_flag(
                    session_id=session_id,
                    cfg=cfg,
                    state_current_version=state.current_version,
                    state_last_injected=state.last_injected_version,
                    needs_full_refresh=state.needs_full_refresh or bool(is_first_turn),
                    active_items=active_items,
                    checked_count=checked_count,
                    budget_hint=budget_hint,
                    unseen_budget_hint=unseen_budget_hint,
                    max_chars=max_chars,
                )

            return None
        except Exception as exc:
            logger.warning("hermes-scribe pre_llm_call failed open: %s", exc)
            return None

    def _pre_llm_header_plus_tail_delta(
        self,
        *,
        session_id: str,
        cfg: ScribeConfig,
        state_current_version: int,
        state_last_injected: int,
        needs_full_refresh: bool,
        active_items: list[PinboardItem],
        checked_count: int,
        budget_hint: str,
        unseen_budget_hint: str,
        max_chars: int,
    ) -> Optional[dict[str, str]]:
        # Case 1: Full injection on session start, post-compaction, or first time pins exist.
        if needs_full_refresh or (state_last_injected == 0 and (active_items or checked_count > 0)):
            if not active_items and checked_count <= 0:
                self.store.record_metric(
                    session_id=session_id,
                    sync_mode=cfg.sync_mode,
                    event_type="noop",
                    injected_tokens_est=0,
                    active_pin_count=0,
                    pinboard_version=state_current_version,
                )
                return None
            rendered = render_full_pinboard(
                active_items,
                version=state_current_version,
                checked_count=checked_count,
                max_chars=max_chars,
            )
            if budget_hint:
                rendered = _append_within_cap(rendered, budget_hint, max_chars)
                with self._lock:
                    self._last_budget_nudge_version[session_id] = state_current_version
            self.store.mark_injected(session_id, state_current_version, clear_full_refresh=True)
            self.store.record_metric(
                session_id=session_id,
                sync_mode=cfg.sync_mode,
                event_type="full_inject",
                injected_tokens_est=estimate_tokens(rendered),
                active_pin_count=len(active_items),
                pinboard_version=state_current_version,
            )
            return {"context": rendered}

        # Case 2: Mid-session edits -> inject only compact delta (preserves earlier turns' prefix cache).
        if state_current_version > state_last_injected:
            changed = self.store.list_changed_since(session_id, state_last_injected)
            rendered = render_pinboard_delta(
                changed,
                from_version=state_last_injected,
                to_version=state_current_version,
                active_count=len(active_items),
                checked_count=checked_count,
                max_chars=max_chars,
            )
            if budget_hint:
                rendered = _append_within_cap(rendered, budget_hint, max_chars)
                with self._lock:
                    self._last_budget_nudge_version[session_id] = state_current_version
            self.store.mark_injected(session_id, state_current_version, clear_full_refresh=True)
            if rendered:
                self.store.record_metric(
                    session_id=session_id,
                    sync_mode=cfg.sync_mode,
                    event_type="delta_inject",
                    injected_tokens_est=estimate_tokens(rendered),
                    active_pin_count=len(active_items),
                    pinboard_version=state_current_version,
                )
                return {"context": rendered}

        # Case 3: Unchanged -> emit 1-line budget nudge once per version if over 75%, else noop.
        if unseen_budget_hint:
            with self._lock:
                self._last_budget_nudge_version[session_id] = state_current_version
            self.store.record_metric(
                session_id=session_id,
                sync_mode=cfg.sync_mode,
                event_type="budget_nudge",
                injected_tokens_est=estimate_tokens(unseen_budget_hint),
                active_pin_count=len(active_items),
                pinboard_version=state_current_version,
            )
            return {"context": unseen_budget_hint[:max_chars]}

        self.store.record_metric(
            session_id=session_id,
            sync_mode=cfg.sync_mode,
            event_type="noop",
            injected_tokens_est=0,
            active_pin_count=len(active_items),
            pinboard_version=state_current_version,
        )
        return None

    def _pre_llm_pull_tool_with_flag(
        self,
        *,
        session_id: str,
        cfg: ScribeConfig,
        state_current_version: int,
        state_last_injected: int,
        needs_full_refresh: bool,
        active_items: list[PinboardItem],
        checked_count: int,
        budget_hint: str,
        unseen_budget_hint: str,
        max_chars: int,
    ) -> Optional[dict[str, str]]:
        should_flag = (
            (needs_full_refresh and (bool(active_items) or checked_count > 0))
            or (state_current_version > state_last_injected)
        )
        if not should_flag:
            if unseen_budget_hint:
                with self._lock:
                    self._last_budget_nudge_version[session_id] = state_current_version
                self.store.record_metric(
                    session_id=session_id,
                    sync_mode=cfg.sync_mode,
                    event_type="budget_nudge",
                    injected_tokens_est=estimate_tokens(unseen_budget_hint),
                    active_pin_count=len(active_items),
                    pinboard_version=state_current_version,
                )
                return {"context": unseen_budget_hint[:max_chars]}
            self.store.record_metric(
                session_id=session_id,
                sync_mode=cfg.sync_mode,
                event_type="noop",
                injected_tokens_est=0,
                active_pin_count=len(active_items),
                pinboard_version=state_current_version,
            )
            return None

        flag = render_pull_flag(
            version=state_current_version,
            active_count=len(active_items),
            checked_count=checked_count,
        )
        if budget_hint:
            flag = _append_within_cap(flag, budget_hint, max_chars)
            with self._lock:
                self._last_budget_nudge_version[session_id] = state_current_version
        else:
            flag = flag[:max_chars]
        self.store.mark_injected(session_id, state_current_version, clear_full_refresh=True)
        self.store.record_metric(
            session_id=session_id,
            sync_mode=cfg.sync_mode,
            event_type="flag_inject",
            injected_tokens_est=estimate_tokens(flag),
            active_pin_count=len(active_items),
            pinboard_version=state_current_version,
        )
        return {"context": flag}

    def on_llm_request(
        self,
        request: dict[str, Any],
        *,
        session_id: Optional[str] = None,
        platform: Optional[str] = None,
        turn_id: Optional[str] = None,
        api_call_count: Optional[int] = None,
        **kwargs: Any,
    ) -> Optional[dict[str, Any]]:
        """Hermes ``llm_request`` middleware callback.

        Active ONLY in ``header_rewrite`` mode; instant no-op in all other modes.
        """
        del kwargs
        try:
            if not isinstance(request, dict):
                return None
            if should_skip_injection(session_id=session_id, platform=platform):
                return None
            assert session_id is not None

            cfg = self._get_config()
            if cfg.sync_mode != "header_rewrite":
                return None

            state = self.store.get_session_state(session_id)
            active_items = self.store.list_items(session_id, status="active")
            checked_count = self.store.count_checked(session_id)
            max_chars = _effective_char_cap(cfg)

            # Deduplicate per-turn telemetry across tool-loop retries in the same turn.
            turn_marker = str(turn_id or f"call:{api_call_count or 0}")
            should_record = True
            with self._lock:
                if turn_id and self._recorded_header_turns.get(session_id) == turn_marker:
                    should_record = False
                elif turn_id:
                    self._recorded_header_turns[session_id] = turn_marker

            if not active_items and checked_count <= 0:
                if should_record:
                    self.store.record_metric(
                        session_id=session_id,
                        sync_mode=cfg.sync_mode,
                        event_type="noop",
                        injected_tokens_est=0,
                        active_pin_count=0,
                        pinboard_version=state.current_version,
                    )
                return None

            rendered = render_full_pinboard(
                active_items,
                version=state.current_version,
                checked_count=checked_count,
                max_chars=max_chars,
            )
            rewritten = apply_header_rewrite_to_request(request, rendered)
            self.store.mark_injected(session_id, state.current_version, clear_full_refresh=True)
            if should_record:
                self.store.record_metric(
                    session_id=session_id,
                    sync_mode=cfg.sync_mode,
                    event_type="full_inject",
                    injected_tokens_est=estimate_tokens(rendered),
                    active_pin_count=len(active_items),
                    pinboard_version=state.current_version,
                )
            return {
                "request": rewritten,
                "source": "hermes-scribe",
                "reason": f"pinboard header_rewrite (v{state.current_version})",
            }
        except Exception as exc:
            logger.warning("hermes-scribe llm_request middleware failed open: %s", exc)
            return None

    def on_post_compaction(self, session_id: Optional[str] = None, **kwargs: Any) -> None:
        """Hermes ``post_compaction`` hook callback: force clean refresh and notify Desktop."""
        del kwargs
        try:
            if not session_id:
                return
            cfg = self._get_config()
            state = self.store.get_session_state(session_id)
            active_items = self.store.list_items(session_id)
            self.store.mark_needs_full_refresh(session_id)
            self.store.record_metric(
                session_id=session_id,
                sync_mode=cfg.sync_mode,
                event_type="post_compaction",
                injected_tokens_est=0,
                active_pin_count=len(active_items),
                pinboard_version=state.current_version,
            )
            if callable(self._on_notes_updated):
                self._on_notes_updated(session_id)
        except Exception as exc:
            logger.warning("hermes-scribe post_compaction failed open: %s", exc)

    def on_session_start(self, session_id: Optional[str] = None, **kwargs: Any) -> None:
        """Hermes ``on_session_start`` hook callback: anchor Pinboard on first turn."""
        del kwargs
        try:
            if session_id:
                self.store.mark_needs_full_refresh(session_id)
        except Exception as exc:
            logger.warning("hermes-scribe on_session_start failed open: %s", exc)

    def on_session_reset(
        self,
        session_id: Optional[str] = None,
        old_session_id: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """Hermes ``on_session_reset`` hook callback: clear per-session sync cursors."""
        del kwargs
        try:
            for sid in (session_id, old_session_id):
                if sid:
                    self.store.mark_needs_full_refresh(sid, reset_injected_version=True)
                    with self._lock:
                        self._recorded_header_turns.pop(sid, None)
                        self._last_budget_nudge_version.pop(sid, None)
        except Exception as exc:
            logger.warning("hermes-scribe on_session_reset failed open: %s", exc)
