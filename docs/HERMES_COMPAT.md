# Hermes Agent Compatibility & Contract Verification (`Phase 0`)

Verified against the live local/remote Hermes installations before writing any plugin implementation code.

## 1. Inspected Environments

| Surface | Location | Version / Commit | Runtime |
| --- | --- | --- | --- |
| **Hermes Agent (primary backend)** | Remote Linux host → `$HERMES_HOME` | Hermes Agent `v1.0.3 (2026.9.24)` · commit `0d1146454c1f` | Python `3.14.9` |
| **Hermes Desktop (UI client)** | Windows local (`%LOCALAPPDATA%\hermes\`) | Identical `hermes-agent` checkout `0d1146454c1f` | Electron Desktop in `"connectionMode": "remote"` → `http://<gateway-host>:9120` |

**Active remote `config.yaml` highlights (verified):**
- `context.engine: compressor`
- `compression.in_place: true`, `threshold: 0.55`, `protect_first_n: 1`, `protect_last_n: 10`, `tail_mode: lean`, `prepare_ahead: true`
- `plugins.enabled` is an explicit allow-list (includes `hermes-canvas`, `rtk-rewrite`, `heartbeat2`, etc.); `warm_compaction` is installed in `/home/hermes/.hermes/plugins/warm_compaction` (currently in `plugins.disabled`) and serves as a live local reference for a `ContextEngine` + `PluginContext` plugin.

---

## 2. Verified `ContextEngine` Contract (`agent/context_engine.py`)

### Required Abstract Members
```python
class ContextEngine(ABC):
    @property
    @abstractmethod
    def name(self) -> str: ...

    @abstractmethod
    def update_from_response(self, usage: dict[str, Any]) -> None: ...

    @abstractmethod
    def should_compress(self, prompt_tokens: int | None = None) -> bool: ...

    @abstractmethod
    def compress(
        self,
        messages: list[dict[str, Any]],
        current_tokens: Optional[int] = None,
        focus_topic: Optional[str] = None,
        force: bool = False,
        memory_context: str = "",
    ) -> list[dict[str, Any]]: ...
```

### Required Instance/Class Attributes
Read directly by `run_agent.py` and `agent/agent_init.py`:
- `last_prompt_tokens: int = 0` (must reset to `0`, **not** `-1`, in `on_session_reset()`; `-1` is a reserved post-compression sentinel)
- `last_completion_tokens: int = 0`
- `last_total_tokens: int = 0`
- `threshold_tokens: int = 0`
- `context_length: int = 0`
- `compression_count: int = 0`
- `threshold_percent: float = 0.75`
- `protect_first_n: int = 3`
- `protect_last_n: int = 6`
- `emit_automatic_compaction_status: bool = True`

### Verified Optional Hooks & Exact Signatures
- `on_turn_complete(self, messages: list[dict[str, Any]], usage: dict[str, Any] | None = None, **kwargs: Any) -> None`
  - Called in `agent/conversation_loop.py` with deep structural clones (`_clone_message_for_send`), return value ignored, fail-open.
  - Best-effort (abnormal early exits like content-policy block or terminal provider errors may skip it).
  - `kwargs` may include `turn_id`, `task_id`, `api_call_count`, `interrupted`, `failed`, `turn_exit_reason`.
- `select_context(self, request_messages: list[dict[str, Any]], *, conversation_messages: list[dict[str, Any]] | None = None, incoming_message: dict[str, Any] | None = None, budget_tokens: int = 0) -> list[dict[str, Any]] | None`
  - Called on every provider request (including retries) **before** cache-control breakpoints and sanitizers.
  - Returning `None` leaves the request byte-identical (zero cache impact). Returning a non-empty list of dicts replaces the request for that call only (never mutates persisted history).
- `prune_tool_results_only(self, messages: list[dict[str, Any]], current_tokens: int | None = None, *, cold_cache: bool = False, turn_start: int | None = None) -> tuple[list[dict[str, Any]], int]`
  - Note exact method name: `prune_tool_results_only` (not `prune_tool_results`).
- `bind_session_state(self, session_db, session_id, persistence=None) -> None`
  - Invoked on agent start, `/new`, `/resume`, `/branch`, gateway hygiene, and cold `/compress`.
  - Must accept `persistence` (or `**kwargs`) to avoid a `DeprecationWarning`; prefer reading `state.db` via `persistence` (`persistence_assembly.Persistence`) rather than the deprecated `hermes_state.SessionDB` (removed in v0.27.0).
- `on_session_start(self, session_id: str, **kwargs) -> None`
  - After compression commits, receives `boundary_reason="compression"`, `old_session_id=...` (identical IDs when `compression.in_place: true`).
- `on_session_end(self, session_id: str, messages: list[dict[str, Any]]) -> None`
- `on_session_reset(self) -> None`
- `should_compress_info(self, prompt_tokens: int | None = None) -> tuple[bool, str | None]`
- `should_compress_preflight(self, messages: list[dict[str, Any]]) -> bool`
- `should_defer_preflight_to_real_usage(self, rough_tokens: int) -> bool`
- `has_content_to_compress(self, messages: list[dict[str, Any]]) -> bool`
- `get_tool_schemas(self) -> list[dict[str, Any]]`
- `handle_tool_call(self, name: str, args: dict[str, Any], **kwargs) -> str`
  - **CRITICAL:** Must return a **JSON string** (`json.dumps(...)`), NOT a Python `dict`. `kwargs` includes `messages` (live in-memory list).
- `clone_for_agent(self) -> ContextEngine`
  - Default is `copy.deepcopy(self)`. Must be overridden so each `AIAgent` (parent, subagent, gateway session) gets isolated token counters and shares only the thread-safe SQLite store / worker reference.
- `update_model(self, model: str, context_length: int, base_url: str = "", api_key: str = "", provider: str = "", api_mode: str = "") -> None`
  - Host sets `engine.model_thresholds` before calling `update_model()`. Base implementation already calls `agent.context_compressor.resolve_model_threshold(...)`.

### Thread Safety Contract
When `compression.context_timeout_seconds > 0` (default), Hermes runs `compress()` and boundary callbacks on a pooled daemon thread with a host timeout. Multiple sessions may compact concurrently. Do not rely on `threading.local` shared with the main turn thread, and ensure all SQLite access uses WAL mode + thread-safe connections.

---

## 3. Plugin Discovery, Manifest & Loading (`plugins/context_engine/__init__.py`, `agent/agent_init.py`, `hermes_cli/plugins_manifest.py`)

### Two-Stage Context Engine Resolution
When `context.engine` is set to `<engine_name>` (anything other than `""`, `"default"`, or `"compressor"`), `_select_context_engine()` in `agent/agent_init.py` resolves in two stages:

1. **Stage 1 — Direct directory loader (`plugins/context_engine/__init__.py`):**
   - Looks up `$HERMES_HOME/plugins/<engine_name>/` (**exact directory name match**).
   - Checks that `__init__.py` mentions `register_context_engine` or `ContextEngine`.
   - Calls `register(_EngineCollector)` where `_EngineCollector` ONLY exposes `register_context_engine()` and `register_command()` (no `get_config`, `register_auxiliary_task`, `register_skill`, `register_rpc`, `ctx.llm`, or `emit_to_session`).
2. **Stage 2 — General plugin manager fallback (`hermes_cli/plugins.py`):**
   - If Stage 1 returns `None`, checks `get_plugin_context_engine()` registered by an enabled plugin in `plugins.enabled` (which received the full `PluginContext`).
   - Verifies `_candidate.name == _engine_name`, then calls `_candidate.clone_for_agent()`.

### Implications for `hermes-scribe`
Because `hermes-scribe` uses skills (`ctx.register_skill`), config schema (`ctx.get_config`), auxiliary task registration (`ctx.register_auxiliary_task`), and Phase 2 dashboard routes (`dashboard/plugin_api.py`, which Hermes **only** imports when the plugin is in `plugins.enabled`):
- `hermes-scribe` should be installed at `$HERMES_HOME/plugins/hermes-scribe/` and listed in `plugins.enabled`.
- In `register(ctx)`, detect the minimal `_EngineCollector` context (matching `warm_compaction/__init__.py`): if full `PluginContext` APIs are absent and the plugin is enabled via the general loader, defer to Stage 2 (or register a lightweight standalone engine only if invoked standalone).
- **Name consistency:** Either set `engine.name = "hermes-scribe"` and `context.engine: "hermes-scribe"` (matches folder name, `plugin.yaml` `name`, `plugins.enabled`, `plugins.entries.hermes-scribe`, `/api/plugins/hermes-scribe/`, and `desktop-plugins/hermes-scribe/` — **recommended**), OR keep `engine.name = "scribe"` with `context.engine: "scribe"` + `plugins.enabled: [hermes-scribe]` (which works ONLY via Stage 2 and cannot be loaded standalone via Stage 1).

### `plugin.yaml` Schema (`manifest_version: 2`)
Verified valid fields in `hermes_cli/plugins_manifest.py`:
- `manifest_version: 2`, `name`, `version`, `description`, `kind: standalone`, `author`, `license`, `homepage`, `tags`, `requires_hermes`, `config_schema`, `provides_tools`, `provides_hooks`, `config_keys`.
- Declaring `config_schema` in `plugin.yaml` automatically renders a native **Settings → Plugins → Hermes Scribe** form in Hermes Desktop, persisted under `plugins.entries.hermes-scribe.settings` and read via `ctx.get_config(key, default)`.
- **Skill registration:** `skills/smart-compaction/SKILL.md` is not auto-discovered from `skills/` alone; `register(ctx)` must call `ctx.register_skill("smart-compaction", Path(__file__).parent / "skills" / "smart-compaction" / "SKILL.md", description=...)`, exposing it as `hermes-scribe:smart-compaction`.

### Configuration Key Validation (`hermes_cli/config.py`)
`hermes config check` validates root keys against `_KNOWN_ROOT_KEYS`. A top-level `scribe:` key in `config.yaml` will trigger an unknown-key warning.
- **Recommended:** Store plugin settings under `plugins.entries.hermes-scribe.settings` (with `config_schema` in `plugin.yaml`) and register the auxiliary model slot via `ctx.register_auxiliary_task("scribe", ...)` (which creates a first-class `auxiliary.scribe` block in `config.yaml` and Hermes's model pickers).

---

## 4. Auxiliary LLM & Thinking-Disable Contract (`agent/auxiliary_client.py`, `agent/auxiliary_profile_gates.py`, `ctx.llm`)

Verified two clean integration paths:
1. **First-class Hermes auxiliary route (recommended primary):**
   - `ctx.register_auxiliary_task("scribe", display_name="Scribe Pre-Compaction", description=..., defaults=...)`
   - Calls can use `agent.auxiliary_client.call_llm(task="scribe", messages=..., max_tokens=..., reasoning_config={"enabled": False}, ...)` or `ctx.llm.complete_structured(..., task="scribe")`.
   - `agent/auxiliary_profile_gates.py::resolve_aux_extra_body_reasoning` recognizes `reasoning_config={"enabled": False}` and strips all `PROFILE_REASONING_KEYS` (`reasoning`, `reasoning_effort`, `thinking`, `thinking_config`, `thinking_budget`, `enable_thinking`, `think`, `verbosity`) so thinking tokens cannot exhaust `max_tokens`.
   - Note: `ctx.llm.complete()` / `complete_structured()` enforce a fail-closed trust gate on `provider=`/`model=` overrides unless the operator configures `auxiliary.scribe` (which requires NO extra trust-gate grant for the plugin's own registered task!).
2. **Direct OpenAI-compatible / Gemini adapter (for offline benchmarks & explicit endpoint overrides):**
   - When configured with an explicit `aux_base_url` / `aux_provider` (e.g., local `Qwen3.5-4B` on `http://localhost:8080/v1` or Gemini/OpenRouter in standalone replay tests), `worker.py` can also dispatch via a thin pluggable client passing `enable_thinking: False` / `reasoning_effort: "none"` as appropriate for the target endpoint.

---

## 5. `state.db` Schema & `session_search` Scroll Mode Verification

Verified directly against live `$HERMES_HOME/state.db` and `tools/session_search_tool.py`:

### Live Tables & Key Columns
- **`sessions`:**
  - `id TEXT PRIMARY KEY` (e.g., `20261213_091029_5859a623`)
  - `parent_session_id TEXT`, `end_reason TEXT`, `started_at REAL`, `ended_at REAL`, `title TEXT`, `source TEXT`, `model TEXT`, `rewind_count INTEGER`, `transcript_revision INTEGER`
- **`messages`:**
  - `id INTEGER PRIMARY KEY` (**global autoincrement integer across all sessions**, e.g. `147721..147723` — NOT a 0-based per-session index!)
  - `session_id TEXT NOT NULL`, `role TEXT NOT NULL`, `content TEXT`, `tool_call_id TEXT`, `tool_calls TEXT`, `tool_name TEXT`, `timestamp REAL NOT NULL`
  - `active INTEGER NOT NULL DEFAULT 1`, `compacted INTEGER NOT NULL DEFAULT 0`, `_compressed_summary INTEGER NOT NULL DEFAULT 0`
  - `message_uid TEXT` (32-hex durable logical ID), `absorbed_message_uids TEXT`, `tool_call_uids TEXT`, `tool_call_uid TEXT`

### Durable Message Identity (`agent/message_metadata.py`)
- Every persisted message dict on `on_turn_complete()` and `compress()` unconditionally carries `message_uid` (matching `messages.message_uid` in `state.db`), preserved across restarts, in-place compactions, rewinds, and branches.
- `_row_id` (physical `messages.id`) is only present on some paths and changes on copy.
- **Provenance design:** Record both resolved `first_msg_id` / `last_msg_id` (real `messages.id` integers queried from `state.db` via `message_uid` when `_row_id` is absent) AND `message_uids_json` (for exact rewind/branch/in-memory correlation).

### `session_search` Scroll Mode Compatibility
- Invoked as `session_search(session_id=<sid>, around_message_id=<int messages.id>, window=5)`.
- `_anchor_in_live_context()` rejects anchors still active/uncompacted (`active=1, compacted=0`) in the live session, and **permits** compacted rows (`compacted=1`, set by in-place compaction) and compression-ended parent sessions (`end_reason='compression'`).
- Rewind/undo rows (`active=0, compacted=0`) are never exposed as compacted history.
- Therefore, storing real `messages.id` integers makes our chunk pointers 100% compatible with both native `session_search` scroll mode and our dedicated `scribe_expand_chunk(session_id, first_msg_id, last_msg_id)` tool.

---

## 6. Desktop Plugin SDK, Backend API & Pet Verification (`desktop-plugin-sdk.md`, `hermes-canvas`)

### Desktop Frontend (`desktop/plugin.js`)
- Plain uncompiled ESM; **no JSX syntax** (must use `jsx()` / `jsxs()` from `react/jsx-runtime`).
- Only 3 allowed imports: `@hermes/plugin-sdk`, `react`, `react/jsx-runtime`.
- Right-hand docked pane registration:
  ```javascript
  ctx.register({
    id: 'pane',
    area: 'panes',
    title: 'Scribe',
    data: { placement: 'right', width: '360px' },
    render: () => jsx(ScribePane, {})
  })
  ```
- Live session state atoms: `host.state.focusedSessionId`, `host.state.focusedStoredSessionId`, `host.state.busyBySession`.
- Backend REST calls: `ctx.rest('/notes?session_id=...')` → routes to `/api/plugins/<id>/notes`.
- Live backend → Desktop push events: Python calls `hermes_cli.plugin_events.broadcast_plugin_event("<id>", "<event>", payload)` → Desktop listens via `ctx.onEvent("plugin.<id>.<event>", handler)`.

### Backend Mount (`dashboard/manifest.json` + `dashboard/plugin_api.py`)
- **Required file missing from `SPEC.md`:** `dashboard/manifest.json`:
  ```json
  {
    "name": "hermes-scribe",
    "label": "Hermes Scribe",
    "description": "Session Notes and Scratchpad API for Hermes Scribe.",
    "version": "0.1.0",
    "api": "plugin_api.py"
  }
  ```
- `dashboard/plugin_api.py` exports `router = APIRouter()`, mounted at `/api/plugins/<id>/`.
- Hermes imports `plugin_api.py` standalone (outside the plugin package), so it should resolve the shared loaded plugin module/SQLite store cleanly (following `hermes-canvas/dashboard/plugin_api.py`).
- Only imported when the plugin is enabled in `plugins.enabled`.

### Remote Desktop Packaging Caveat
- Because Windows Hermes Desktop connects remotely to `<gateway-host>:9120`, Electron's auto-sync of `plugins/<id>/desktop/plugin.js` → `desktop-plugins/<id>/` does **not** reach the remote host's filesystem.
- In Phase 2, the Python + `dashboard/` half installs on the remote Hermes host (`$HERMES_HOME/plugins/hermes-scribe/`), and `desktop/plugin.js` installs into local Windows `%LOCALAPPDATA%\hermes\desktop-plugins\hermes-scribe\plugin.js` (or via Desktop's "Install from Git" with Desktop target checked).

### Highlight-to-Pin & Jump-to-Turn Reality Check
- `@hermes/plugin-sdk` does **not** provide a built-in transcript selection hook or `host.scrollToMessage(msgId)` API, and catalog rule 8 discourages fragile internal DOM scraping.
- **Clean Phase 2 approach:**
  - **Highlight-to-Pin:** Use `ctx.addEventListener(document, 'mouseup', ...)` (tracked & auto-disposed by SDK) to detect non-empty `window.getSelection()` within `[data-chat-surface]`, show a floating `"Pin to Scratchpad"` pill at the selection rect, and resolve `source_msg_id` deterministically on the backend by matching the selected snippet against `state.db` messages for `focusedStoredSessionId`.
  - **Jump to turn ↗:** Open a built-in **Verbatim Turn Drawer** inside the Scribe pane showing the exact raw messages `[first_msg_id..last_msg_id]` fetched via `ctx.rest` (works even after compaction removes those messages from the live transcript view!), plus `host.openSession(sessionId)` for prior sessions.

### Pet Integration (Phase 3) — Confirmed First-Class API!
- `ctx.pet.say(text, { id?, tone?, ttlMs? })`, `ctx.pet.clear(id?)`, and `ctx.pet.visible` (`ReadableAtom<boolean>`) are built into `@hermes/plugin-sdk`.
- Plain text (120-char cap), plugin-attributed, TTL clamped to 1–30s, built-in rate limit, auto-cleaned on dispose, silent when pet is disabled.

---

## 7. Spec & Rule Adjustments Needed Before Phase 1

Summary checklist of mismatches between `docs/SPEC.md` / `AGENTS.md` / `docs/PLAN.md` and the verified Hermes v1.0.3 runtime:

1. **Tool return format (`AGENTS.md` Rule 8):** Change "Return plain `dict` payloads from agent tools" → **"Return JSON-encoded strings (`json.dumps({...})`) from `ContextEngine.handle_tool_call()` and plugin tool handlers."**
2. **Engine name & directory alignment (`SPEC.md` §§2, 9):** Align plugin directory, `plugin.yaml` `name`, `engine.name`, and `context.engine` to `"hermes-scribe"` (recommended, so directory discovery, `plugins.enabled`, `/api/plugins/hermes-scribe/`, and `desktop-plugins/hermes-scribe/` all match cleanly), OR explicitly require `plugins.enabled: [hermes-scribe]` if keeping `context.engine: "scribe"`.
3. **Config placement (`SPEC.md` §9):** Move settings out of a bare top-level `scribe:` section (which triggers `hermes config check` unknown-key warnings) into `plugins.entries.hermes-scribe.settings` (with `config_schema` in `plugin.yaml`) + `auxiliary.scribe` via `ctx.register_auxiliary_task("scribe", ...)`, while keeping direct endpoint override support for local models and offline replay tests.
4. **Exact `ContextEngine` method signatures (`SPEC.md` §6, `PLAN.md` Phase 0):**
   - Update `compress()` signature to include `current_tokens: Optional[int] = None` and `memory_context: str = ""`.
   - Implement `bind_session_state(self, session_db, session_id, persistence=None)` using `persistence` (not deprecated `hermes_state`).
   - Rename `prune_tool_results` → `prune_tool_results_only` in `PLAN.md` if ever overridden.
5. **Durable provenance columns (`SPEC.md` §3):** Add `message_uids_json` alongside real global `first_msg_id` / `last_msg_id` (`messages.id` integers from `state.db`) in `chunk_records` so pointers match `session_search` scroll mode while surviving restarts/rewinds/branches.
6. **Skill registration (`SPEC.md` §2):** Register `skills/smart-compaction/SKILL.md` explicitly via `ctx.register_skill(...)` in `register(ctx)`.
7. **Phase 2 Desktop manifest & remote install (`SPEC.md` §§2, 8):** Add required `dashboard/manifest.json` alongside `dashboard/plugin_api.py`, note local Windows `desktop-plugins/hermes-scribe/` deployment for remote-gateway Desktop, and use server-side snippet→`msg_id` matching + in-pane Verbatim Turn Drawer for highlight-to-pin / jump-to-turn.

---

## 8. Phase 0.5 Delta Verification — Pivoted Companion-Plugin Architecture (`hermes-lcm-x` + Standard Hooks)

Following the architecture pivot to run `hermes-scribe` as a **standard companion plugin** alongside active `context.engine: lcm-x` (`hermes-lcm-x` v0.31.4), two new integration seams were verified directly against Hermes v1.0.3 source and a live `lcm.db`.

### 8.1 Verified `hermes-lcm-x` Live `lcm.db` Schema & Conventions
Inspected `/home/hermes/.hermes/lcm.db` (5.0 MB, WAL mode with `lcm.db-wal` / `lcm.db-shm`) opened strictly read-only (`file:/home/hermes/.hermes/lcm.db?mode=ro`, `uri=True`).

- **Exact path:** `$HERMES_HOME/lcm.db`
- **Safe read-only connection:** `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)` + `PRAGMA query_only = ON;` (never acquires write locks or alters WAL state).
- **`summary_nodes` (Session Notes primary table):**
  ```sql
  CREATE TABLE summary_nodes (
      node_id INTEGER PRIMARY KEY AUTOINCREMENT,
      session_id TEXT NOT NULL,
      depth INTEGER NOT NULL DEFAULT 0,
      summary TEXT NOT NULL,
      token_count INTEGER DEFAULT 0,
      source_token_count INTEGER DEFAULT 0,
      source_ids TEXT NOT NULL DEFAULT '[]',
      source_type TEXT NOT NULL DEFAULT 'messages',  -- 'messages' (depth 0) | 'nodes' (depth > 0)
      created_at REAL NOT NULL,
      earliest_at REAL,
      latest_at REAL,
      expand_hint TEXT DEFAULT ''
  );
  ```
  - Companion table `summary_node_provenance(node_id INTEGER PRIMARY KEY, escalation_level INTEGER, model TEXT, created_at REAL)` records the summarizing model.
  - `expand_hint` already stores a concise hint of omitted details for each chunk.
- **Recursive message lineage (`source_ids` + `source_type`):**
  - Leaf nodes (`source_type = 'messages'`): `source_ids` is a JSON array of `lcm.db` `messages.store_id` integers.
  - Higher-depth rollups (`source_type = 'nodes'`): `source_ids` is a JSON array of child `summary_nodes.node_id` integers. Walking recursively (`WITH RECURSIVE` over `json_each(source_ids)` — verified in `hermes-lcm-x/vector_store.py`) resolves any summary node at any depth to its exact leaf `messages.store_id` rows.
- **`messages` table in `lcm.db`:**
  - `store_id INTEGER PRIMARY KEY AUTOINCREMENT`, `session_id TEXT NOT NULL`, `source TEXT`, `conversation_id TEXT`, `role TEXT NOT NULL`, `content TEXT`, `tool_call_id TEXT`, `tool_calls TEXT`, `tool_name TEXT`, `timestamp REAL NOT NULL`, `token_estimate INTEGER`, `pinned INTEGER`, `ingested_at REAL`, `observed_at REAL`, `observed_at_source TEXT`, `sender_id TEXT`, `sender_source TEXT`.
- **Durable `message_uid` bridge (`host_uid_bindings`):**
  - `host_uid_bindings(store_id INTEGER, uid TEXT, lineage_key TEXT, kind TEXT, ...)` maps `lcm.db` `messages.store_id` directly to Hermes `state.db`'s 32-hex `messages.message_uid` (verified: canonical rows carry the exact 32-hex UID).
- **Session ID alignment (verified live):**
  - `lcm.db` `summary_nodes.session_id` matches `state.db` `sessions.id` directly (e.g., `local-<64-hex-session-id>`).
  - `lcm.db` `messages.conversation_id` matches `state.db` `sessions.session_key` (e.g., `agent:main:local:dm:local-<64-hex-session-id>`).
  - `lcm_lifecycle_state(conversation_id, current_session_id, last_finalized_session_id)` tracks session rotations if needed.
- **Timestamp & `2000-01-01` sentinel ordering (verified in `lcm.db` + `hermes-lcm-x`):**
  - `occurrence_bindings(occ_id, lineage, ordinal, store_id, identity_digest, stamp, disposition, tag, key_rank, view_seq)` tracks monotonic `ordinal` and optional `stamp` (TEXT float string); there is no column literally named `event_time`.
  - `messages.observed_at` carries the host message's real Unix timestamp (with `observed_at_source = 'host_message_timestamp'`), which `hermes-lcm-x` itself uses for `event_time_start` / `event_time_end` (`MIN/MAX(m.observed_at)` across source messages).
  - Replayed/synthetic rows can carry `2000-01-01` sentinel timestamps (`946684800` / `< 946771200`). Our read-only reader MUST filter out sentinel timestamps (`<= 946771200`) and compute display/sort times using:
    1. `MIN/MAX(m.observed_at)` over source messages (excluding sentinels), falling back to
    2. `occurrence_bindings.stamp` (cast to `REAL`, excluding sentinels), falling back to
    3. `summary_nodes.earliest_at` / `latest_at` (excluding sentinels), falling back to
    4. `summary_nodes.created_at`, with deterministic tie-breaking on `MIN(occurrence_bindings.ordinal)` then `summary_nodes.node_id`.

### 8.2 Verified Standard Plugin Hooks for Scratchpad Sync (Zero Collision with `lcm-x`)
Verified against `apps/docs/content/en/developer-guide/plugins/index.md`, `agent/compaction_events.py`, and installed `skill-retrieval`:

- **`pre_llm_call` hook (`ctx.register_hook("pre_llm_call", callback)`):**
  - Fires once per turn before the tool-call loop. Receives `session_id`, `user_message`, `model`, `is_first_turn`, `**kwargs`.
  - Returning `{"context": text}` appends `text` **ephemerally to the current turn's user message** (never mutates persisted `state.db` history and never modifies the system prompt — preserving provider prompt-cache prefixes!).
  - Returning `None` injects nothing (0 tokens, byte-identical request).
  - Multiple plugins' `pre_llm_call` returns are joined cleanly with `\n\n` (zero collision with `skill-retrieval`, `planning-with-files`, or `hermes-lcm-x`).
  - Default spill threshold is `10,000` characters (`hooks.output_spill.max_chars`); our default `1,500`-token Scratchpad cap (~6,000 chars) stays safely under the spill limit.
- **`post_compaction` hook (`ctx.register_hook("post_compaction", callback)`):**
  - Fires **once per committed compaction** from `agent/compaction_events.py::fire_post_compaction` on every compaction path (including `hermes-lcm-x` compactions!).
  - Payload includes `session_id`, `outcome="committed"`, `tokens_before`, `tokens_after`, `in_place`, `session_rotated`, `compression_count`.
  - Enables exact trigger points for:
    - Marking the session `needs_full_refresh = True` in `header_plus_tail_delta` mode (so the full Scratchpad re-anchors right after compaction without breaking prefix cache mid-session).
    - Broadcasting `broadcast_plugin_event("hermes-scribe", "notes_updated", {"session_id": session_id})` so Desktop Tab 2 refreshes new `lcm.db` summary nodes immediately!
- **`on_session_start` & `on_session_reset` hooks:**
  - Cleanly reset per-session in-memory sync cursors (`last_injected_version`, `needs_full_refresh`) without touching persisted `scratchpad.db` pins.
- **Plugin data directory:**
  - Store `scratchpad.db` under `$HERMES_HOME/plugin-data/hermes-scribe/scratchpad.db` (standard Hermes plugin data root, matching `hermes_cli/plugins_state.py`).

---

## 9. Phase 1 Pre-Implementation Verification — `pre_llm_call` Replay Semantics (`agent/turn_context.py`)

Verified directly against `agent/turn_context.py` (SHA-256 `6f3011df92976b4c...`) and `agent/turn_api_request.py`:

### 9.1 Verified `api_content` Sidecar Replay Behavior
- `_collect_pre_llm_call_context()` invokes `pre_llm_call` with `session_id`, `task_id`, `turn_id`, `user_message`, `conversation_history`, `is_first_turn`, `model`, `platform`, `parent_session_id`, `sender_id` and enforces `hooks.output_spill.max_chars` (default `10,000` chars).
- `_stamp_api_content_sidecar()` (lines 1153–1200) persists the composed wire text (`compose_user_api_content(...)`, which includes `pre_llm_call`'s `{"context": ...}`) into `messages.api_content` in `state.db` and onto the live message dict (`msg["api_content"]`), while keeping `messages.content` clean for UI display.
- `build_api_messages()` (lines 1551–1626) **replays `api_content` byte-for-byte on every subsequent turn** of the session until compaction drops or summarizes that historical user row. This is Hermes's prompt-cache stability invariant.

### 9.2 Exact Sync-Mode Design Under Real Replay Semantics
Because `pre_llm_call` output IS persisted in `api_content` and replayed across turns:
1. **`header_plus_tail_delta` (default) → `pre_llm_call` + `post_compaction`:**
   - First turn with active pins (or first turn after `post_compaction`): `pre_llm_call` returns the full rendered `[Active Scratchpad]`. Hermes stamps it into that turn's `api_content` and replays it automatically on subsequent turns at 100% prefix-cache hit rate.
   - Unchanged subsequent turns: `pre_llm_call` returns `None` (0 extra tokens appended).
   - Mid-session edit turns (`current_version > last_injected_version`): `pre_llm_call` returns only a compact `[Scratchpad Delta (vM→vN)]` diff of added/updated/unpinned pins, keeping all prior turns' `api_content` byte-identical.
   - On `post_compaction`: sets `needs_full_refresh = 1` so the next turn re-injects the consolidated full Scratchpad cleanly.
2. **`pull_tool_with_flag` → `pre_llm_call` + `post_compaction`:**
   - Never injects full Scratchpad text via `pre_llm_call`.
   - When `needs_full_refresh == 1` (with active pins) or `current_version > last_injected_version`: `pre_llm_call` returns a single 1-line notice `[Scratchpad updated (vN, K active pins) — call scribe_scratchpad(action="read") if relevant]`. Unchanged turns return `None`.
3. **`header_rewrite` → `llm_request` middleware (`agent/turn_api_request.py:165`):**
   - If `header_rewrite` used `pre_llm_call` on every turn, `api_content` replay would accumulate `N` duplicate full copies of the Scratchpad across `N` turns.
   - Instead, `header_rewrite` uses `ctx.register_middleware("llm_request", ...)` to inject/replace the single `[Active Scratchpad]` block ephemerally into the outgoing request's system/header slot (`request["messages"]` system message for OpenAI/Chat Completions, `request["system"]` for Anthropic native, or `request["instructions"]` for Codex/Responses) without ever writing to `api_content`.
   - In `header_plus_tail_delta` and `pull_tool_with_flag` modes, the `llm_request` middleware is an instant no-op (`return None`).
- **Background platform filter:** Both `pre_llm_call` and `llm_request` skip injection when `session_id` is empty or `platform.lower()` is in `{"subagent", "curator", "cron", "webhook"}`.
- **Hard character ceiling:** All rendered `pre_llm_call` and `llm_request` Scratchpad payloads enforce a hard cap of `<= 7,500` chars (well below Hermes's `10,000`-char hook output spill limit).

---

## 10. Phase 3 Verification — `post_tool_call`, `transform_tool_result`, and `clarify` Semantics

Verified directly against Hermes v1.0.3 source (`tools/calls.py`, `agent/inline_tool_executors.py`, `agent/tool_executor.py`, `agent/agent_runtime_helpers.py`, `tools/clarify_tool.py`, `plugins/security-guidance/__init__.py`, and `apps/desktop/src/components/assistant-ui/clarify/parse.ts`):

- **`post_tool_call` is observer-only:** `tools/calls.py::_emit_post_tool_call_hook` (and `agent/inline_tool_executors.py::emit_terminal_post_tool_call`) ignores hook return values. It fires on every completed tool call — including inline-dispatched `clarify` in both sequential and concurrent paths — making it the right hook for `clarify_decision_capture: "auto_pin"`.
- **`transform_tool_result` decorates tool outputs (like `security-guidance`):** `tools/calls.py::_apply_transform_tool_result_hook` (and `agent/inline_tool_executors.py::apply_transform_tool_result`, called right after `post_tool_call` in `agent/tool_executor.py:1860` and `agent/agent_runtime_helpers.py:2039`) replaces the tool result string with the first `str` return (`None` = unchanged, fail-open).
- **`clarify` JSON contract & Desktop UI safety:**
  - `tools/clarify_tool.py::_result` returns JSON: `{"responses": [{"question", "choices_offered", "status": "answered"|"skipped"|"unanswered", "user_response"}], "outcome": "submitted"|"cancelled"|"timed_out"|"undelivered", "notice"?}`.
  - Hermes Desktop's settled Clarify card (`apps/desktop/src/components/assistant-ui/clarify/parse.ts::readClarifyResult`) parses the stored tool result string via `JSON.parse`. Therefore, in `clarify_decision_capture: "agent_nudge"` mode, `hermes-scribe` embeds `"scribe_hint"` as a JSON key inside the parsed dict and re-serializes valid JSON rather than appending raw non-JSON text after `}`.
