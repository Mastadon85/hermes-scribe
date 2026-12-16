"""Configuration loader for hermes-scribe.

Reads settings from ``plugins.entries.hermes-scribe.settings`` (via ``PluginContext.get_config``
when available, or directly from ``$HERMES_HOME/config.yaml`` for standalone/dashboard usage).
Never expects or writes bare top-level keys in ``config.yaml``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

PLUGIN_ID = "hermes-scribe"
VALID_SYNC_MODES = frozenset({"header_rewrite", "header_plus_tail_delta", "pull_tool_with_flag"})
DEFAULT_SYNC_MODE = "header_plus_tail_delta"
VALID_CLARIFY_MODES = frozenset({"agent_nudge", "auto_pin", "off"})
DEFAULT_CLARIFY_MODE = "agent_nudge"
DEFAULT_MAX_TOKENS = 1500
DEFAULT_MAX_CHARS = 7500
HARD_MAX_CHARS_CEILING = 7500  # Strictly below Hermes's 10,000-char hook spill threshold
DEFAULT_MAX_AUTO_PINS = 10
DEFAULT_PET_MIN_INTERVAL_S = 60

IGNORED_PLATFORMS = frozenset({"subagent", "curator", "cron", "webhook"})


@dataclass(frozen=True)
class ScribeConfig:
    """Resolved runtime settings for hermes-scribe."""

    sync_mode: str = DEFAULT_SYNC_MODE
    max_tokens: int = DEFAULT_MAX_TOKENS
    max_chars: int = DEFAULT_MAX_CHARS
    max_auto_pins: int = DEFAULT_MAX_AUTO_PINS
    lcm_db_path: str = ""
    clarify_decision_capture: str = DEFAULT_CLARIFY_MODE
    pet_callouts: bool = False
    pet_min_interval_s: int = DEFAULT_PET_MIN_INTERVAL_S

    def resolved_lcm_db_path(self, hermes_home: Optional[Path] = None) -> Path:
        if self.lcm_db_path.strip():
            return Path(self.lcm_db_path).expanduser()
        return get_hermes_home_dir(hermes_home) / "lcm.db"

    def resolved_state_db_path(self, hermes_home: Optional[Path] = None) -> Path:
        return get_hermes_home_dir(hermes_home) / "state.db"

    def resolved_pinboard_db_path(self, hermes_home: Optional[Path] = None) -> Path:
        return get_hermes_home_dir(hermes_home) / "plugin-data" / PLUGIN_ID / "pinboard.db"

    def to_dict(self) -> dict[str, Any]:
        return {
            "sync_mode": self.sync_mode,
            "max_tokens": self.max_tokens,
            "max_chars": self.max_chars,
            "max_auto_pins": self.max_auto_pins,
            "lcm_db_path": self.lcm_db_path,
            "clarify_decision_capture": self.clarify_decision_capture,
            "pet_callouts": self.pet_callouts,
            "pet_min_interval_s": self.pet_min_interval_s,
        }


def get_hermes_home_dir(override: Optional[Path] = None) -> Path:
    """Resolve the active HERMES_HOME directory cleanly across Hermes and offline tests."""
    if override is not None:
        return Path(override).expanduser()
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path.home() / ".hermes"


def _coerce_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(parsed, maximum))


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _normalize_sync_mode(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in VALID_SYNC_MODES:
            return cleaned
    return DEFAULT_SYNC_MODE


def _normalize_clarify_mode(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in VALID_CLARIFY_MODES:
            return cleaned
    return DEFAULT_CLARIFY_MODE


def config_from_mapping(raw: Mapping[str, Any] | None) -> ScribeConfig:
    """Build a validated ScribeConfig from a raw settings mapping."""
    data = raw if isinstance(raw, Mapping) else {}
    return ScribeConfig(
        sync_mode=_normalize_sync_mode(data.get("sync_mode")),
        max_tokens=_coerce_int(data.get("max_tokens"), DEFAULT_MAX_TOKENS, minimum=100, maximum=12000),
        max_chars=_coerce_int(
            data.get("max_chars"), DEFAULT_MAX_CHARS, minimum=500, maximum=HARD_MAX_CHARS_CEILING
        ),
        max_auto_pins=_coerce_int(data.get("max_auto_pins"), DEFAULT_MAX_AUTO_PINS, minimum=0, maximum=100),
        lcm_db_path=str(data.get("lcm_db_path") or "").strip(),
        clarify_decision_capture=_normalize_clarify_mode(data.get("clarify_decision_capture")),
        pet_callouts=_coerce_bool(data.get("pet_callouts"), False),
        pet_min_interval_s=_coerce_int(
            data.get("pet_min_interval_s"), DEFAULT_PET_MIN_INTERVAL_S, minimum=5, maximum=3600
        ),
    )


def _read_settings_from_hermes_config() -> dict[str, Any]:
    """Read plugins.entries.hermes-scribe.settings via Hermes config loader if available."""
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:
        return {}
    plugins = cfg.get("plugins")
    if not isinstance(plugins, Mapping):
        return {}
    entries = plugins.get("entries")
    if not isinstance(entries, Mapping):
        return {}
    entry = entries.get(PLUGIN_ID)
    if not isinstance(entry, Mapping):
        return {}
    settings = entry.get("settings")
    if isinstance(settings, Mapping):
        return dict(settings)
    legacy = entry.get("config")
    return dict(legacy) if isinstance(legacy, Mapping) else {}


def load_scribe_config(
    get_config: Optional[Callable[[str, Any], Any]] = None,
    overrides: Optional[Mapping[str, Any]] = None,
) -> ScribeConfig:
    """Resolve ScribeConfig from PluginContext.get_config or Hermes config.yaml."""
    raw: dict[str, Any] = {}
    if callable(get_config):
        for key in (
            "sync_mode",
            "max_tokens",
            "max_chars",
            "max_auto_pins",
            "lcm_db_path",
            "clarify_decision_capture",
            "pet_callouts",
            "pet_min_interval_s",
        ):
            try:
                val = get_config(key, None)
            except Exception as exc:
                logger.debug("hermes-scribe get_config(%s) failed: %s", key, exc)
                val = None
            if val is not None:
                raw[key] = val
    else:
        raw.update(_read_settings_from_hermes_config())

    if isinstance(overrides, Mapping):
        raw.update(overrides)
    return config_from_mapping(raw)


def save_sync_mode(
    sync_mode: str,
    set_config: Optional[Callable[[str, Any], None]] = None,
) -> str:
    """Validate and persist sync_mode via ``PluginContext.set_config`` when available."""
    cleaned = str(sync_mode or "").strip().lower()
    if cleaned not in VALID_SYNC_MODES:
        raise ValueError(
            f"Invalid sync_mode {sync_mode!r}; expected one of: {', '.join(sorted(VALID_SYNC_MODES))}"
        )
    if callable(set_config):
        set_config("sync_mode", cleaned)
    else:
        logger.debug("hermes-scribe set_config unavailable; sync_mode=%s applied in-memory", cleaned)
    return cleaned
