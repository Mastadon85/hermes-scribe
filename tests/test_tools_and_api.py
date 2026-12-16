"""Unit tests for register(ctx), scribe_pinboard JSON-string tool, and FastAPI dashboard routes."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


class FakePluginContext:
    """Minimal stand-in for Hermes PluginContext verifying Gate 0 registration rules."""

    def __init__(self, hermes_home: Path, settings: dict[str, Any] | None = None) -> None:
        self._manager = SimpleNamespace(owner_home=hermes_home)
        self.settings = dict(settings or {})
        self.tools: dict[str, dict[str, Any]] = {}
        self.hooks: dict[str, list[Any]] = {}
        self.middleware: dict[str, list[Any]] = {}
        self.skills: dict[str, Path] = {}

    def get_config(self, key: str, default: Any = None) -> Any:
        return self.settings.get(key, default)

    def set_config(self, key: str, value: Any) -> None:
        self.settings[key] = value

    def register_tool(self, name: str, toolset: str, schema: dict, handler: Any, **kwargs: Any) -> None:
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kwargs}

    def register_hook(self, hook_name: str, callback: Any) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)

    def register_middleware(self, kind: str, callback: Any) -> None:
        self.middleware.setdefault(kind, []).append(callback)

    def register_skill(self, name: str, path: Path, description: str = "") -> None:
        assert Path(path).exists(), f"Skill file missing: {path}"
        self.skills[name] = Path(path)


def test_register_wires_tools_hooks_middleware_and_skill(
    scribe_pkg, temp_hermes_home: Path, synthetic_state_db: Path, synthetic_lcm_db: Path
) -> None:
    ctx = FakePluginContext(temp_hermes_home, {"sync_mode": "header_plus_tail_delta", "max_tokens": 1500})
    scribe_pkg.register(ctx)

    # Gate 0/0.5 verification: NOT a ContextEngine, registers standard companion surfaces
    assert "scribe_pinboard" in ctx.tools
    assert set(ctx.hooks.keys()) == {
        "pre_llm_call",
        "post_compaction",
        "post_tool_call",
        "transform_tool_result",
        "on_session_start",
        "on_session_reset",
    }
    assert "llm_request" in ctx.middleware
    assert "scribe-pinboard" in ctx.skills

    handler = ctx.tools["scribe_pinboard"]["handler"]

    # Gate 0 rule: EVERY tool call MUST return a JSON-encoded string (never a raw dict)
    raw_pin = handler(
        {
            "action": "pin",
            "text": "API listens on 8081.",
            "category": "decision",
            "snippet": "port 8081 because 8080 conflicts with reverse-proxy",
        },
        session_id="sess-demo-001",
    )
    assert isinstance(raw_pin, str)
    pinned = json.loads(raw_pin)
    assert pinned["ok"] is True
    assert pinned["item"]["source"] == "agent"
    assert pinned["item"]["source_msg_id"] == 1001
    assert pinned["item"]["source_message_uid"] == "11111111111111111111111111111111"

    raw_read = handler({"action": "read"}, session_id="sess-demo-001")
    assert isinstance(raw_read, str)
    read_data = json.loads(raw_read)
    assert read_data["ok"] is True
    assert read_data["active_count"] == 1

    pin_id = pinned["item"]["pin_id"]
    raw_upd = handler({"action": "update", "pin_id": pin_id, "text": "API listens on 8081 (verified)."}, session_id="sess-demo-001")
    assert isinstance(raw_upd, str)
    assert json.loads(raw_upd)["item"]["text"] == "API listens on 8081 (verified)."

    raw_unpin = handler({"action": "unpin", "pin_id": pin_id}, session_id="sess-demo-001")
    assert isinstance(raw_unpin, str)
    assert json.loads(raw_unpin)["ok"] is True


def test_dashboard_manifest_and_fastapi_routes(
    scribe_pkg, temp_hermes_home: Path, synthetic_state_db: Path, synthetic_lcm_db: Path
) -> None:
    fastapi = pytest.importorskip("fastapi")
    testclient = pytest.importorskip("fastapi.testclient")

    manifest_path = REPO_ROOT / "dashboard" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["name"] == "hermes-scribe"
    assert manifest["api"] == "plugin_api.py"

    # Register runtime against temp_hermes_home
    ctx = FakePluginContext(temp_hermes_home, {"sync_mode": "header_plus_tail_delta"})
    scribe_pkg.register(ctx)

    # Load dashboard/plugin_api.py standalone exactly as Hermes web_server does
    spec = importlib.util.spec_from_file_location("_test_scribe_plugin_api", REPO_ROOT / "dashboard" / "plugin_api.py")
    assert spec is not None and spec.loader is not None
    api_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api_mod)

    app = fastapi.FastAPI()
    app.include_router(api_mod.router, prefix="/api/plugins/hermes-scribe")
    client = testclient.TestClient(app)

    # Health
    r = client.get("/api/plugins/hermes-scribe/health")
    assert r.status_code == 200
    assert r.json()["lcm_db_available"] is True

    # Pin via REST with highlight snippet -> automatic server-side provenance resolution!
    r = client.post(
        "/api/plugins/hermes-scribe/pinboard/pin",
        json={
            "session_id": "sess-demo-001",
            "text": "Never touch prod compose directly.",
            "category": "constraint",
            "source": "user",
            "snippet": "Never modify prod compose directly",
        },
    )
    assert r.status_code == 200
    pin_item = r.json()["item"]
    assert pin_item["source_msg_id"] == 1003
    assert pin_item["source_message_uid"] == "33333333333333333333333333333333"

    # Lookup source context for that pin
    r_src = client.get(f"/api/plugins/hermes-scribe/pinboard/{pin_item['pin_id']}/source")
    assert r_src.status_code == 200
    assert r_src.json()["anchor_msg_id"] == 1003

    # Inline edit via PATCH
    r_patch = client.patch(
        f"/api/plugins/hermes-scribe/pinboard/{pin_item['pin_id']}",
        json={"text": "Stage compose edits in compose.staging.yml only."},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["item"]["text"] == "Stage compose edits in compose.staging.yml only."

    # Read-only Session Notes from synthetic lcm.db
    r_notes = client.get("/api/plugins/hermes-scribe/notes", params={"session_id": "sess-demo-001"})
    assert r_notes.status_code == 200
    notes = r_notes.json()["notes"]
    assert len(notes) == 3

    # Verbatim Turn Drawer endpoint on depth-1 rollup node 30
    r_turns = client.get("/api/plugins/hermes-scribe/notes/30/turns")
    assert r_turns.status_code == 200
    assert r_turns.json()["total"] == 4
    assert [t["store_id"] for t in r_turns.json()["turns"]] == [1, 2, 3, 4]

    # Promoted pin from LCM-X rollup node 30 supports paginated source lookup (Issue #1)
    r_prom = client.post(
        "/api/plugins/hermes-scribe/pinboard/pin",
        json={
            "session_id": "sess-demo-001",
            "text": "Promoted rollup summary note",
            "category": "note",
            "source": "user",
            "source_node_id": 30,
        },
    )
    assert r_prom.status_code == 200
    prom_pin_id = r_prom.json()["item"]["pin_id"]
    r_prom_src = client.get(
        f"/api/plugins/hermes-scribe/pinboard/{prom_pin_id}/source",
        params={"limit": 2, "offset": 0},
    )
    assert r_prom_src.status_code == 200
    prom_payload = r_prom_src.json()
    assert prom_payload["kind"] == "lcm_node"
    assert prom_payload["node_id"] == 30
    assert prom_payload["total"] == 4
    assert [t["store_id"] for t in prom_payload["turns"]] == [1, 2]
    r_prom_more = client.get(
        f"/api/plugins/hermes-scribe/notes/{prom_payload['node_id']}/turns",
        params={"limit": 2, "offset": 2},
    )
    assert r_prom_more.status_code == 200
    assert [t["store_id"] for t in r_prom_more.json()["turns"]] == [3, 4]
    client.delete(f"/api/plugins/hermes-scribe/pinboard/{prom_pin_id}")

    # Live sync_mode switch for A/B/C testing
    r_mode = client.post(
        "/api/plugins/hermes-scribe/config/sync-mode",
        json={"sync_mode": "pull_tool_with_flag"},
    )
    assert r_mode.status_code == 200
    assert r_mode.json()["sync_mode"] == "pull_tool_with_flag"
    assert ctx.settings["sync_mode"] == "pull_tool_with_flag"

    # Delete pin
    r_del = client.delete(f"/api/plugins/hermes-scribe/pinboard/{pin_item['pin_id']}")
    assert r_del.status_code == 200
    assert r_del.json()["pinboard"]["active_count"] == 0
