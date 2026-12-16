"""Clarify tool decision tracking for hermes-scribe.

Supports three configurable modes via ``clarify_decision_capture``:
- ``agent_nudge`` (default): via Hermes's ``transform_tool_result`` hook, embeds a
  1-line ``scribe_hint`` key into submitted ``clarify`` JSON results (keeping valid
  JSON so Hermes Desktop's settled Clarify card parser never breaks) reminding the
  agent to pin lasting decisions with ``scribe_pinboard(action="pin", category="decision")``.
- ``auto_pin``: via Hermes's ``post_tool_call`` observer hook, automatically inserts
  submitted non-binary ``clarify`` answers as ``category="decision"``, ``source="auto"``
  so they honor ``user > agent > auto`` budget eviction and stay 1-click editable in Tab 1.
- ``off``: disabled (no-op).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Optional

from .config import IGNORED_PLATFORMS, ScribeConfig
from .pinboard_store import PinboardBudgetError, PinboardStore

logger = logging.getLogger(__name__)

PINBOARD_NUDGE_HINT = (
    "If any submitted clarify answer settles a lasting design, scope, or workflow decision "
    "(skipping one-off confirmations), pin a concise 1-line summary via "
    "scribe_pinboard(action='pin', category='decision')."
)

MAX_AUTO_PIN_CHARS = 240

_RECOMMENDED_SUFFIX_RE = re.compile(r"\s*\(recommended\)\s*$", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]+")
_WHITESPACE_RE = re.compile(r"\s+")

# Pure confirmation / go-ahead / cancel tokens and short phrases.
_PURE_CONFIRM_PHRASES = frozenset({
    "yes", "y", "yeah", "yep", "yup", "sure", "ok", "okay",
    "confirm", "confirmed", "proceed", "continue", "go", "go ahead",
    "run", "run it", "run now", "do it", "apply", "apply now",
    "execute", "execute now", "start", "start now", "approve", "approved",
    "lgtm", "sounds good", "looks good", "all good",
    "no", "n", "nope", "nah", "cancel", "cancelled", "canceled",
    "abort", "stop", "skip", "not now", "later", "wait", "hold off",
    "decline", "deny", "reject", "nevermind", "never mind",
})

_PURE_CONFIRM_COMPOUND_RE = re.compile(
    r"^(?:yes|y|yeah|yep|ok|okay|sure|no|n|nope|proceed|continue|confirm|go ahead|run|do it|apply|execute|start|approve|cancel|abort|stop|skip|not now|wait|decline)"
    r"(?:\s+(?:please|now|ahead|it|this|that|proceed|continue|confirm|cancel|abort|stop|skip|run|run it|run now|do it|go ahead|apply|apply now|execute|start|thanks|thank you|for now|not now|later)){0,3}$"
)

_CONFIRM_QUESTION_RE = re.compile(
    r"\b(?:"
    r"proceed|go ahead|run now|run this|run it|execute now|ready to|"
    r"shall i (?:proceed|continue|run|start|apply|deploy|commit|push|delete|overwrite|go ahead)|"
    r"should i (?:proceed|continue|run|start|apply|deploy|commit|push|delete|overwrite|go ahead)|"
    r"do you want me to (?:proceed|continue|run|start|apply|deploy|commit|push|delete|overwrite|go ahead)|"
    r"continue now|apply now|deploy now|commit now|push now|are you sure|please confirm|confirm before"
    r")\b",
    re.IGNORECASE,
)


def _normalize_phrase(text: str) -> str:
    """Lowercase, strip '(Recommended)' and punctuation, collapse whitespace."""
    cleaned = _RECOMMENDED_SUFFIX_RE.sub("", str(text or "").strip())
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned.lower())
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def is_pure_confirm_phrase(text: str) -> bool:
    """Return True if *text* is purely a binary confirmation/proceed/cancel phrase."""
    norm = _normalize_phrase(text)
    if not norm:
        return True
    if norm in _PURE_CONFIRM_PHRASES:
        return True
    return bool(_PURE_CONFIRM_COMPOUND_RE.match(norm))


def is_confirm_question(question: str) -> bool:
    """Return True if *question* asks for a one-off action/proceed confirmation."""
    text = _WHITESPACE_RE.sub(" ", str(question or "")).strip()
    if not text:
        return True
    if _CONFIRM_QUESTION_RE.search(text):
        return True
    return len(text) <= 20 and _normalize_phrase(text) in {
        "proceed", "continue", "confirm", "ready", "go ahead", "run now", "apply", "ok", "okay",
    }


def _normalize_answer_text(user_response: Any) -> str:
    """Flatten a clarify user_response (str or list[str]) into clean single-line text."""
    if isinstance(user_response, list):
        parts = [_WHITESPACE_RE.sub(" ", str(item)).strip() for item in user_response if str(item or "").strip()]
        return ", ".join(parts)
    if user_response is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(user_response)).strip()


def is_binary_confirmation(
    question: str,
    choices_offered: Optional[list[str]],
    user_response: Any,
) -> bool:
    """Return True when a clarify response is an ephemeral binary confirm prompt.

    Skips prompts like Yes/No, Proceed/Cancel, Run now/Not now — while preserving
    substantive design/scope choices and any custom free-text 'Other' answers.
    """
    if isinstance(user_response, list):
        items = [str(item or "").strip() for item in user_response if str(item or "").strip()]
        if not items:
            return True
        answer_is_confirm = all(is_pure_confirm_phrase(item) for item in items)
    else:
        answer_text = _normalize_answer_text(user_response)
        if not answer_text:
            return True
        answer_is_confirm = is_pure_confirm_phrase(answer_text)

    # Substantive choice or custom "Other" free-text answer -> always keep.
    if not answer_is_confirm:
        return False

    # Pure confirmation answer: check whether choices were pure binary confirm labels
    # or the question itself was a one-off proceed/run confirmation.
    valid_choices = [
        str(choice).strip()
        for choice in (choices_offered or [])
        if isinstance(choice, str) and choice.strip()
    ]
    if valid_choices and all(is_pure_confirm_phrase(choice) for choice in valid_choices):
        return True
    if is_confirm_question(question):
        return True
    return False


def format_clarify_decision_pin(question: str, answer: str) -> str:
    """Format a submitted clarify Q/A into a concise 1-line decision pin."""
    clean_q = _WHITESPACE_RE.sub(" ", str(question or "")).strip().rstrip("?").strip()
    clean_a = _WHITESPACE_RE.sub(" ", str(answer or "")).strip()
    combined = f"{clean_q}: {clean_a}" if clean_q else clean_a
    if len(combined) <= MAX_AUTO_PIN_CHARS:
        return combined
    return combined[: MAX_AUTO_PIN_CHARS - 1].rstrip() + "…"


def parse_clarify_result(result: Any) -> Optional[dict[str, Any]]:
    """Parse a clarify tool result (JSON string or dict) if well-formed."""
    parsed: Any = result
    if isinstance(result, str):
        stripped = result.strip()
        if not stripped.startswith("{"):
            return None
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            return None
    if not isinstance(parsed, dict):
        return None
    if not isinstance(parsed.get("responses"), list):
        return None
    return parsed


def extract_clarify_decisions(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Extract lasting non-binary answered decisions from a submitted clarify payload."""
    if str(payload.get("outcome") or "").strip().lower() != "submitted":
        return []
    responses = payload.get("responses")
    if not isinstance(responses, list):
        return []

    decisions: list[dict[str, str]] = []
    for entry in responses:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("status") or "").strip().lower() != "answered":
            continue
        raw_answer = entry.get("user_response")
        answer_text = _normalize_answer_text(raw_answer)
        if not answer_text:
            continue
        question = str(entry.get("question") or "").strip()
        choices = entry.get("choices_offered")
        choices_list = choices if isinstance(choices, list) else None
        if is_binary_confirmation(question, choices_list, raw_answer):
            continue
        decisions.append({
            "question": question,
            "answer": answer_text,
            "pin_text": format_clarify_decision_pin(question, answer_text),
        })
    return decisions


class ClarifyDecisionCapture:
    """Hooks for capturing submitted ``clarify`` decisions into Pinboard."""

    def __init__(
        self,
        store: PinboardStore,
        config_loader: Callable[[], ScribeConfig],
        *,
        on_pinboard_updated: Optional[Callable[[str, int, str], None]] = None,
    ) -> None:
        self._store = store
        self._config_loader = config_loader
        self._on_pinboard_updated = on_pinboard_updated

    def _should_skip_platform(self, platform: Optional[str]) -> bool:
        if not platform:
            return False
        return str(platform).strip().lower() in IGNORED_PLATFORMS

    def on_transform_tool_result(
        self,
        *,
        tool_name: str = "",
        args: Any = None,
        result: Any = None,
        session_id: str = "",
        platform: Optional[str] = None,
        **_: Any,
    ) -> Optional[str]:
        """``transform_tool_result`` hook: append ``scribe_hint`` in ``agent_nudge`` mode.

        Keeps the tool result valid JSON so Hermes Desktop's settled Clarify card
        renderer (`readClarifyResult`) parses it without errors.
        """
        try:
            if tool_name != "clarify" or not isinstance(result, str):
                return None
            if self._should_skip_platform(platform):
                return None
            cfg = self._config_loader()
            if cfg.clarify_decision_capture != "agent_nudge":
                return None
            parsed = parse_clarify_result(result)
            if parsed is None:
                return None
            decisions = extract_clarify_decisions(parsed)
            if not decisions:
                return None
            enriched = dict(parsed)
            enriched["scribe_hint"] = PINBOARD_NUDGE_HINT
            return json.dumps(enriched, ensure_ascii=False)
        except Exception as exc:
            logger.debug("hermes-scribe clarify transform_tool_result skipped: %s", exc)
            return None

    def on_post_tool_call(
        self,
        *,
        tool_name: str = "",
        args: Any = None,
        result: Any = None,
        session_id: str = "",
        platform: Optional[str] = None,
        **_: Any,
    ) -> None:
        """``post_tool_call`` observer hook: auto-pin decisions in ``auto_pin`` mode."""
        try:
            if tool_name != "clarify":
                return
            sid = str(session_id or "").strip()
            if not sid or self._should_skip_platform(platform):
                return
            cfg = self._config_loader()
            if cfg.clarify_decision_capture != "auto_pin":
                return
            parsed = parse_clarify_result(result)
            if parsed is None:
                return
            decisions = extract_clarify_decisions(parsed)
            if not decisions:
                return

            existing_items = self._store.list_items(sid)
            existing_norm = {
                _WHITESPACE_RE.sub(" ", item.text).strip().lower()
                for item in existing_items
            }

            inserted = 0
            for dec in decisions:
                pin_text = dec["pin_text"]
                norm_key = _WHITESPACE_RE.sub(" ", pin_text).strip().lower()
                if not norm_key or norm_key in existing_norm:
                    continue
                try:
                    self._store.add_pin(
                        sid,
                        pin_text,
                        category="decision",
                        source="auto",
                        max_tokens=cfg.max_tokens,
                        max_auto_pins=cfg.max_auto_pins,
                    )
                    existing_norm.add(norm_key)
                    inserted += 1
                except PinboardBudgetError as exc:
                    logger.info("hermes-scribe clarify auto_pin skipped (budget): %s", exc)
                    break

            if inserted > 0 and callable(self._on_pinboard_updated):
                snap = self._store.session_snapshot(sid, max_tokens=cfg.max_tokens)
                self._on_pinboard_updated(sid, snap["version"], "auto_pin")
        except Exception as exc:
            logger.warning("hermes-scribe clarify post_tool_call failed (fail-open): %s", exc)
