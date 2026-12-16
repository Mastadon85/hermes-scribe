"""Unit tests for clarify tool decision tracking (agent_nudge, auto_pin, off)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def _clarify_json(outcome: str, responses: list[dict[str, Any]], notice: str | None = None) -> str:
    payload: dict[str, Any] = {"responses": responses, "outcome": outcome}
    if notice is not None:
        payload["notice"] = notice
    return json.dumps(payload, ensure_ascii=False)


def _make_runtime(
    scribe_pkg: Any, tmp_path: Path, *, mode: str = "agent_nudge", **extra: Any
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    overrides = {"clarify_decision_capture": mode, **extra}
    rt = scribe_pkg.ScribeRuntime(
        hermes_home=tmp_path,
        config_overrides=overrides,
        event_broadcaster=lambda ev, payload: events.append((ev, payload)),
    )
    return rt, events


def test_binary_confirmation_filtering(scribe_pkg: Any) -> None:
    is_binary_confirmation = scribe_pkg.clarify_capture.is_binary_confirmation
    # Obvious binary confirm prompts should be skipped.
    assert is_binary_confirmation("Proceed with running the migration?", ["Yes", "No"], "Yes")
    assert is_binary_confirmation("Ready to deploy now?", ["Proceed", "Cancel"], "Proceed")
    assert is_binary_confirmation("Run tests now?", ["Yes, run now (Recommended)", "Not now"], "Yes, run now")
    assert is_binary_confirmation("Continue?", None, "ok")
    assert is_binary_confirmation("Shall I proceed with pushing to origin?", None, "Go ahead")

    # Substantive choices and custom "Other" answers MUST be captured.
    assert not is_binary_confirmation(
        "Which database engine should we use?",
        ["SQLite WAL", "PostgreSQL"],
        "SQLite WAL",
    )
    assert not is_binary_confirmation(
        "Proceed with port 8080?",
        ["Yes", "No"],
        "Use port 8081 instead so it does not collide with proxy",
    )
    assert not is_binary_confirmation(
        "Which UI polish items should we include?",
        ["Markdown rendering", "Pet callouts", "Unread dot"],
        ["Markdown rendering", "Unread dot"],
    )
    assert not is_binary_confirmation(
        "What branch naming pattern should we standardize on?",
        None,
        "phase-<n>-<slug>",
    )


def test_extract_clarify_decisions_ignores_non_submitted_and_skipped(scribe_pkg: Any) -> None:
    extract_clarify_decisions = scribe_pkg.clarify_capture.extract_clarify_decisions
    responses = [
        {
            "question": "Storage backend?",
            "choices_offered": ["SQLite", "Postgres"],
            "status": "answered",
            "user_response": "SQLite",
        },
        {
            "question": "Optional caching layer?",
            "choices_offered": ["Redis", "None"],
            "status": "skipped",
            "user_response": None,
        },
    ]

    for outcome in ("cancelled", "timed_out", "undelivered"):
        assert extract_clarify_decisions({"outcome": outcome, "responses": responses}) == []

    submitted = extract_clarify_decisions({"outcome": "submitted", "responses": responses})
    assert len(submitted) == 1
    assert submitted[0]["pin_text"] == "Storage backend: SQLite"


def test_agent_nudge_appends_valid_json_hint_only_for_substantive_submitted(scribe_pkg: Any, tmp_path: Path) -> None:
    PINBOARD_NUDGE_HINT = scribe_pkg.clarify_capture.PINBOARD_NUDGE_HINT
    rt, _ = _make_runtime(scribe_pkg, tmp_path, mode="agent_nudge")

    raw = _clarify_json(
        "submitted",
        [
            {
                "question": "Sync strategy for local GPU?",
                "choices_offered": ["header_plus_tail_delta", "header_rewrite"],
                "status": "answered",
                "user_response": "header_plus_tail_delta",
            }
        ],
    )
    transformed = rt.clarify.on_transform_tool_result(
        tool_name="clarify",
        result=raw,
        session_id="sess-nudge",
    )
    assert isinstance(transformed, str)
    parsed = json.loads(transformed)
    assert parsed["outcome"] == "submitted"
    assert len(parsed["responses"]) == 1
    assert parsed["scribe_hint"] == PINBOARD_NUDGE_HINT

    # Non-submitted outcomes must pass through unchanged (None).
    for outcome in ("cancelled", "timed_out", "undelivered"):
        res = rt.clarify.on_transform_tool_result(
            tool_name="clarify",
            result=_clarify_json(outcome, [{"question": "Storage?", "choices_offered": ["A", "B"], "status": "answered", "user_response": "A"}]),
            session_id="sess-nudge",
        )
        assert res is None

    # Pure binary confirm prompt should not trigger a nudge.
    confirm_raw = _clarify_json(
        "submitted",
        [
            {
                "question": "Proceed with deploy now?",
                "choices_offered": ["Proceed", "Cancel"],
                "status": "answered",
                "user_response": "Proceed",
            }
        ],
    )
    assert rt.clarify.on_transform_tool_result(tool_name="clarify", result=confirm_raw, session_id="sess-nudge") is None

    # Non-clarify tools must pass through unchanged.
    assert rt.clarify.on_transform_tool_result(tool_name="terminal", result=raw, session_id="sess-nudge") is None

    # agent_nudge must NOT auto-insert into pinboard.db.
    assert rt.store.list_items("sess-nudge") == []


def test_auto_pin_inserts_auto_decision_and_respects_budget_and_dedup(scribe_pkg: Any, tmp_path: Path) -> None:
    rt, events = _make_runtime(scribe_pkg, tmp_path, mode="auto_pin", max_auto_pins=2)
    sid = "sess-autopin"

    # Seed a protected user pin so we verify auto_pin respects user > agent > auto priority.
    rt.store.add_pin(sid, "Never touch production DB directly.", category="constraint", source="user")

    payload = _clarify_json(
        "submitted",
        [
            {
                "question": "Proceed with running tests now?",
                "choices_offered": ["Yes", "No"],
                "status": "answered",
                "user_response": "Yes",
            },
            {
                "question": "Which API listener port?",
                "choices_offered": ["8081", "9000"],
                "status": "answered",
                "user_response": "8081",
            },
            {
                "question": "Include which polish items?",
                "choices_offered": ["Markdown", "Unread dot", "Pet"],
                "status": "answered",
                "user_response": ["Markdown", "Unread dot"],
            },
        ],
    )

    # transform_tool_result must be a no-op in auto_pin mode.
    assert rt.clarify.on_transform_tool_result(tool_name="clarify", result=payload, session_id=sid) is None

    # post_tool_call inserts the two substantive decisions (skipping Yes/No confirm).
    rt.clarify.on_post_tool_call(tool_name="clarify", result=payload, session_id=sid)
    items = rt.store.list_items(sid)
    auto_items = [it for it in items if it.source == "auto"]
    assert len(auto_items) == 2
    assert all(it.category == "decision" for it in auto_items)
    texts = {it.text for it in auto_items}
    assert "Which API listener port: 8081" in texts
    assert "Include which polish items: Markdown, Unread dot" in texts
    assert any(ev == "pinboard_updated" and data.get("action") == "auto_pin" for ev, data in events)

    # Re-running same clarify payload deduplicates cleanly (no duplicate rows).
    rt.clarify.on_post_tool_call(tool_name="clarify", result=payload, session_id=sid)
    assert len([it for it in rt.store.list_items(sid) if it.source == "auto"]) == 2

    # Cancelled / timed_out clarify calls must never insert auto pins.
    cancelled = _clarify_json(
        "cancelled",
        [
            {
                "question": "Pick theme?",
                "choices_offered": ["Dark", "Light"],
                "status": "answered",
                "user_response": "Dark",
            }
        ],
    )
    rt.clarify.on_post_tool_call(tool_name="clarify", result=cancelled, session_id=sid)
    assert len([it for it in rt.store.list_items(sid) if it.source == "auto"]) == 2

    # Adding a third auto pin evicts oldest auto pin (max_auto_pins=2) while keeping user pin intact.
    third = _clarify_json(
        "submitted",
        [
            {
                "question": "Branch policy?",
                "choices_offered": ["Feature branches", "Direct main"],
                "status": "answered",
                "user_response": "Feature branches",
            }
        ],
    )
    rt.clarify.on_post_tool_call(tool_name="clarify", result=third, session_id=sid)
    final_items = rt.store.list_items(sid)
    assert any(it.source == "user" and "production DB" in it.text for it in final_items)
    assert len([it for it in final_items if it.source == "auto"]) == 2
    assert any("Branch policy: Feature branches" == it.text for it in final_items)


def test_clarify_capture_off_mode_and_add_action_alias(scribe_pkg: Any, tmp_path: Path) -> None:
    rt, _ = _make_runtime(scribe_pkg, tmp_path, mode="off")
    raw = _clarify_json(
        "submitted",
        [
            {
                "question": "Pick cache backend?",
                "choices_offered": ["SQLite", "Memory"],
                "status": "answered",
                "user_response": "SQLite",
            }
        ],
    )
    assert rt.clarify.on_transform_tool_result(tool_name="clarify", result=raw, session_id="sess-off") is None
    rt.clarify.on_post_tool_call(tool_name="clarify", result=raw, session_id="sess-off")
    assert rt.store.list_items("sess-off") == []

    # Verify scribe_pinboard accepts action="add" as a clean alias for action="pin".
    res = json.loads(
        rt.tool_handler(
            {"action": "add", "category": "decision", "text": "Use SQLite WAL for Pinboard."},
            session_id="sess-off",
        )
    )
    assert res["ok"] is True
    assert res["action"] == "pin"
    assert res["item"]["category"] == "decision"
