# Technical Specification: `hermes-scribe`

## 1. Overview
`hermes-scribe` is a lightweight **companion plugin + two-tab Hermes Desktop side pane** designed to run cleanly alongside `hermes-lcm-x` (`context.engine: lcm-x`) with zero collision and zero redundant LLM summarization calls.

### Mental Model ("Professor's Lecture")
- **Chat pane** = fast, verbose oral lecture (managed by `hermes-lcm-x` for lossless compaction and DAG recall).
- **Tab 1 — Pinboard** = high-priority, token-budgeted, editable shorthand pinned by the user (manual entry, highlight-to-pin pill, or promoting a note) or the agent (`scribe_pinboard` tool). Backed by a small WAL-mode SQLite DB (`pinboard.db`).
- **Tab 2 — Session Notes ("Class Notes")** = clean, human-readable chronological view of the chunk summaries `hermes-lcm-x` is already writing to `$HERMES_HOME/lcm.db` (opened strictly **read-only**, `mode=ro`), with one-click **Promote to Pinboard** and a **Verbatim Turn Drawer** to inspect exact source turns.

### Core Goals
- **Zero collision with `hermes-lcm-x`:** Standard companion plugin (not a `ContextEngine`), using verified Hermes plugin hooks (`pre_llm_call`, `post_compaction`, `on_session_start`, `on_session_reset`) and strictly read-only SQLite reads on `lcm.db` / `state.db`.
- **A/B/C testable Pinboard sync:** Three configurable `sync_mode` strategies (`header_rewrite`, `header_plus_tail_delta`, `pull_tool_with_flag`) with per-session metrics so token overhead, prefix-cache impact, and edit awareness can be measured head-to-head.
- **Human inspectability & control:** Clean, native Hermes Desktop right-hand side pane with inline editing, token meter, highlight-to-pin, and Verbatim Turn Drawer — no raw DB IDs or hashes cluttering primary UI, and no brittle DOM scraping.
- **Zero extra LLM cost by default:** No background auxiliary LLM calls in v1.

---

## 2. Package Layout & Remote Deployment Split

### Repository / Backend Plugin Layout (`$HERMES_HOME/plugins/hermes-scribe/`)
```text
hermes-scribe/
├── plugin.yaml                      # manifest_version: 2, config_schema, provides_tools, provides_hooks
├── __init__.py                      # register(ctx): hooks, scribe_pinboard tool, skill, runtime singleton
├── config.py                        # Typed settings reader over plugins.entries.hermes-scribe.settings
├── pinboard_store.py              # WAL SQLite store ($HERMES_HOME/plugin-data/hermes-scribe/pinboard.db)
├── sync.py                          # 3 configurable Pinboard sync strategies + session delta/metrics tracker
├── lcm_reader.py                    # Strictly read-only (mode=ro) reader for $HERMES_HOME/lcm.db + recursive turns
├── provenance.py                    # Read-only snippet -> (session_id, msg_id, message_uid) resolver over state.db/lcm.db
├── tools.py                         # scribe_pinboard tool schema + JSON-string handler
├── skills/
│   └── scribe-pinboard/
│       └── SKILL.md                 # Paired read-only skill registered via ctx.register_skill(...)
├── dashboard/
│   ├── manifest.json                # Required dashboard/Desktop API mount manifest
│   └── plugin_api.py                # FastAPI router mounted under /api/plugins/hermes-scribe/
├── desktop/
│   └── plugin.js                    # Plain uncompiled ESM Desktop side pane (Phase 2/3)
├── scripts/
│   └── deploy-desktop.ps1           # Copies desktop/plugin.js to %LOCALAPPDATA%\hermes\desktop-plugins\hermes-scribe\
└── tests/                           # Offline pytest suite + A/B/C sync mode benchmark harness
```

### Remote-Gateway Deployment Topology (Verified in Phase 0)
When Hermes Desktop runs locally on Windows/macOS in remote mode connected to a remote Hermes gateway (`<gateway-host>:9120`):
- **Backend (Hermes Agent host):** `$HERMES_HOME/plugins/hermes-scribe/` (listed in `plugins.enabled` in `$HERMES_HOME/config.yaml`). Serves agent hooks, `scribe_pinboard` tool, skill, and `/api/plugins/hermes-scribe/*` REST routes.
- **Frontend (Windows local):** `%LOCALAPPDATA%\hermes\desktop-plugins\hermes-scribe\plugin.js` (deployed via `scripts/deploy-desktop.ps1` or Desktop's "Install from Git" with Desktop target checked). Calls backend via `ctx.rest(...)` and listens for `plugin.hermes-scribe.*` live events.

---

## 3. Data Models

### 3.1 Pinboard Store (`pinboard_store.py`)
Stored at `$HERMES_HOME/plugin-data/hermes-scribe/pinboard.db` (`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;`).

#### Table: `pinboard_items`
- `pin_id` (`TEXT PRIMARY KEY`): short deterministic/UUID slug (`pin_<10hex>`)
- `session_id` (`TEXT NOT NULL`, indexed): Hermes session ID (`sessions.id` / `focusedStoredSessionId`)
- `text` (`TEXT NOT NULL`): concise pinned fact/constraint/decision/note
- `category` (`TEXT NOT NULL DEFAULT 'note'`): `constraint | decision | spec | parking_lot | note`
- `source` (`TEXT NOT NULL DEFAULT 'user'`): `user | agent | auto`
- `priority` (`INTEGER NOT NULL`): `3` (`user`) > `2` (`agent`) > `1` (`auto`); `user` pins are never auto-evicted
- `source_msg_id` (`INTEGER NULL`): global `state.db` `messages.id` (programmatic provenance)
- `source_message_uid` (`TEXT NULL`): durable 32-hex `messages.message_uid` (survives compaction/rewinds/branches)
- `source_node_id` (`INTEGER NULL`): `lcm.db` `summary_nodes.node_id` when promoted from Tab 2 Session Notes
- `active` (`INTEGER NOT NULL DEFAULT 1`): `1` = active, `0` = soft-unpinned (retained briefly for delta diffing & audit)
- `version` (`INTEGER NOT NULL DEFAULT 1`): monotonic per-session revision counter stamped on every insert/edit/unpin
- `created_at` (`TEXT NOT NULL`): ISO-8601 UTC timestamp
- `updated_at` (`TEXT NOT NULL`): ISO-8601 UTC timestamp

#### Table: `pinboard_session_state`
- `session_id` (`TEXT PRIMARY KEY`)
- `current_version` (`INTEGER NOT NULL DEFAULT 0`): incremented on any pin add/edit/unpin in this session
- `last_injected_version` (`INTEGER NOT NULL DEFAULT 0`): last version delivered to the LLM in this session
- `needs_full_refresh` (`INTEGER NOT NULL DEFAULT 1`): set to `1` on session start, `/reset`, or `post_compaction`
- `updated_at` (`TEXT NOT NULL`)

#### Table: `sync_metrics` (A/B/C Benchmarking)
- `id` (`INTEGER PRIMARY KEY AUTOINCREMENT`)
- `session_id` (`TEXT NOT NULL`, indexed)
- `sync_mode` (`TEXT NOT NULL`): `header_rewrite | header_plus_tail_delta | pull_tool_with_flag`
- `turn_index` (`INTEGER NOT NULL`)
- `event_type` (`TEXT NOT NULL`): `full_inject | delta_inject | flag_inject | noop | tool_read | post_compaction`
- `injected_tokens_est` (`INTEGER NOT NULL DEFAULT 0`)
- `active_pin_count` (`INTEGER NOT NULL DEFAULT 0`)
- `pinboard_version` (`INTEGER NOT NULL DEFAULT 0`)
- `created_at` (`TEXT NOT NULL`)

### 3.2 Read-Only LCM-X Session Notes Reader (`lcm_reader.py`)
Opens `$HERMES_HOME/lcm.db` **strictly read-only** (`file:<path>?mode=ro`, `uri=True`, `timeout=5.0`, `PRAGMA query_only = ON;`).

- **Reading `summary_nodes`:**
  - Filters by `session_id` (also resolves session lineage / `lcm_lifecycle_state` if a session rotated).
  - Returns `node_id`, `session_id`, `depth`, `summary`, `headline` (derived cleanly in Python from first markdown heading / first sentence, <= 12 words), `token_count`, `source_token_count`, `source_type`, `source_count`, `expand_hint`, `model` (LEFT JOIN `summary_node_provenance`), and real `event_time_start` / `event_time_end`.
- **Sentinel-safe timestamp ordering (verified quirk):**
  - Rejects `2000-01-01` sentinel timestamps (`<= 946771200`).
  - Resolves `event_time_start` / `event_time_end` per node from leaf source messages' `messages.observed_at` (excluding sentinels) → fallback `CAST(occurrence_bindings.stamp AS REAL)` (excluding sentinels) → fallback `summary_nodes.earliest_at` / `latest_at` (excluding sentinels) → fallback `summary_nodes.created_at`.
  - Orders chronologically by `(event_time_start, min_ordinal, node_id)`.
- **Recursive Verbatim Source Turns lookup (`get_node_source_turns(node_id)`):**
  - Uses a `WITH RECURSIVE` CTE over `summary_nodes.source_ids` (`source_type = 'nodes'` → recurse into child `summary_nodes`; `source_type = 'messages'` → collect leaf `messages.store_id`) to fetch the exact verbatim messages from `lcm.db` `messages`, LEFT JOINing `host_uid_bindings` (`kind = 'canonical'`) to attach durable `message_uid` and resolving global `state.db` `messages.id` when available.
- **Graceful degradation:**
  - If `lcm.db` does not exist or the session has 0 `summary_nodes`, returns `{"available": True/False, "notes": [], "empty_reason": ...}` without raising.

---

## 4. Configurable Pinboard Sync Strategies (`sync.py` — A/B/C Testable)

Implemented via standard Hermes plugin hooks (`pre_llm_call`, `post_compaction`, `on_session_start`, `on_session_reset`) with zero collision against `hermes-lcm-x` or other plugins (`skill-retrieval`, `planning-with-files`).

| Mode Key | Hook Behavior (`pre_llm_call` returns `{"context": ...}` or `None`) | Token Overhead | Cache / Prompt Behavior |
| --- | --- | --- | --- |
| `header_rewrite` | Injects the **full active Pinboard** block on **every turn** (when >= 1 active pin exists). | Highest (repeats full Pinboard every turn) | Baseline strategy; maximum visibility every turn. |
| `header_plus_tail_delta` *(default)* | Injects the **full active Pinboard** only on session start (`is_first_turn` / `needs_full_refresh=1`) and on the first turn after `post_compaction`. On intervening turns: returns `None` if unchanged, or appends a compact `[Pinboard Delta (vM→vN)]` listing only items added/edited/unpinned since `last_injected_version`. | Low (0 tokens on unchanged turns; tiny delta on edit turns) | Optimal balance of prefix stability and live human-edit awareness. |
| `pull_tool_with_flag` | Never injects full Pinboard text via `pre_llm_call`. When `needs_full_refresh=1` (with active pins) or `current_version > last_injected_version`, appends only a 1-line flag: `[Pinboard updated (vN, K active pins) — call scribe_pinboard(action="read") if relevant]`. Returns `None` on unchanged turns. | Lowest (0 tokens on unchanged turns; ~20 tokens on edit turns) | Pull-on-demand for tight budgets or heavy human editing. |

### Guardrails
- **Hard token budget:** `max_tokens` (default `1500`, estimated via rough chars/4 + metadata overhead). Adding/updating a pin checks budget; agent/auto pins cannot evict `user` pins (`priority=3`). If over budget, `scribe_pinboard` returns a clear structured JSON error with current/max tokens so the agent can condense or unpin stale items.
- **Spill safety:** Rendered Pinboard output is strictly bounded under Hermes's `10,000`-char `hooks.output_spill.max_chars` default so it never spills to a temp file.
- **Fail-open:** Any error in `pre_llm_call` / `post_compaction` logs a warning and returns `None`.

---

## 5. Agent Tool & Paired Skill

### Tool: `scribe_pinboard` (`tools.py`)
Registered via `ctx.register_tool("scribe_pinboard", toolset="scribe", ...)` and **always returns a JSON string (`json.dumps({...})`)**:
- `action="read"`: returns active pins (optionally filtered by `category`), `version`, `est_tokens`, `max_tokens`, and logs a `tool_read` metric event.
- `action="pin"`: adds an item (`text`, `category`, optional `source_msg_id` / `source_message_uid`, `source="agent"`), enforcing token budget.
- `action="update"`: updates an existing item's `text` or `category` by `pin_id` (incrementing session `version`).
- `action="unpin"`: soft-deactivates `pin_id` (refuses to unpin `user` items unless `confirm_user_pin=True` or user explicitly requested it).
- All mutations broadcast `broadcast_plugin_event("hermes-scribe", "pinboard_updated", {"session_id": sid, "version": v})` so Hermes Desktop updates live.

### Skill: `skills/scribe-pinboard/SKILL.md`
Registered explicitly in `register(ctx)` via `ctx.register_skill("scribe-pinboard", ...)`, exposing `hermes-scribe:scribe-pinboard`. Concise discipline rules:
- Treat Pinboard pins as high-priority working constraints/decisions (human `You` pins take precedence).
- Keep pins short (1–2 sentences), avoid duplicating routine chatter, update/unpin superseded items, and call `scribe_pinboard(action="read")` when notified in `pull_tool_with_flag` mode.

---

## 6. Dashboard REST API & Desktop Side Pane

### Backend API (`dashboard/manifest.json` + `dashboard/plugin_api.py`)
Mounted by Hermes under `/api/plugins/hermes-scribe/`:
- `GET /pinboard?session_id=<sid>` — active pins, token usage/budget, current version, active `sync_mode`.
- `POST /pinboard/pin` — create pin (supports optional `snippet` for server-side `(msg_id, message_uid)` provenance resolution via `provenance.py`, or `source_node_id` when promoted from Tab 2).
- `PATCH /pinboard/{pin_id}` — inline edit `text` / `category`.
- `DELETE /pinboard/{pin_id}` — unpin item.
- `GET /notes?session_id=<sid>` — read-only `lcm.db` `summary_nodes` (chronological by real event time, with depth, token ratio, headline, summary, `expand_hint`, and graceful empty state).
- `GET /notes/{node_id}/turns` — recursive verbatim source turns for the **Verbatim Turn Drawer** (with role, real timestamp, content preview/full toggle, tool call summaries, `msg_id`, `message_uid`).
- `GET /metrics?session_id=<sid>` — recent A/B/C sync metrics summary (total injected tokens, event counts by type, current `sync_mode`).
- `POST /config/sync-mode` — switch `sync_mode` live (persisted via Hermes plugin settings) for A/B/C testing.

### Desktop Side Pane (`desktop/plugin.js` — Phase 2)
Plain uncompiled ESM (`jsx`/`jsxs` from `react/jsx-runtime`, imports strictly limited to `@hermes/plugin-sdk`, `react`, `react/jsx-runtime`):
- **Right-hand docked pane:** `ctx.register({ id: 'pane', area: 'panes', title: 'Scribe', data: { placement: 'right', width: '360px' }, render: ... })`.
- **Session binding:** Tracks `useValue(host.state.focusedStoredSessionId)` (fallback `focusedSessionId`), refreshes on `ctx.onEvent('plugin.hermes-scribe.pinboard_updated', ...)` and `ctx.onEvent('plugin.hermes-scribe.notes_updated', ...)` with a gentle poll fallback.
- **Tab 1 — Pinboard (default):**
  - Live token meter (`est_tokens / max_tokens`), category filter pills (`All | Constraints | Decisions | Specs | Parking Lot | Notes`), inline add input, inline edit/unpin controls, `You / Agent / Auto` source badges, and `View source ↗` link (opens Verbatim Turn Drawer when provenance is present).
  - Compact footer toggle/indicator for current `sync_mode` (`header_rewrite` / `header_plus_tail_delta` / `pull_tool_with_flag`) to make A/B/C testing effortless.
- **Tab 2 — Session Notes:**
  - Chronological list of collapsed 1-line LCM-X chunk cards (`Depth 0 · 599 tok ← 39.8k · <headline>`), expanding on click to show formatted summary text, `expand_hint`, **Promote to Pinboard** button, and **View Source Turns ↗** button (opens in-pane **Verbatim Turn Drawer**).
  - Clean empty state when a session has 0 LCM-X summaries yet or `lcm.db` is unavailable.
- **Highlight-to-Pin Floating Pill:**
  - Uses `ctx.addEventListener(document, 'mouseup', ...)` (tracked & auto-disposed) to detect non-empty `window.getSelection()` within `[data-chat-surface]`, displays a floating `"Pin to Pinboard"` pill at the selection bounding box, and POSTs `{ session_id, text, snippet }` to `/pinboard/pin` where the backend deterministically resolves `(source_msg_id, source_message_uid)` against `state.db` / `lcm.db` without scraping internal DOM classes.

### Optional Pet & Activity Polish (Phase 3)
- Feature-detect `ctx.pet?.say` and `ctx.pet?.visible?.get()`; off by default (`pet_callouts: false`).
- Rate-limited (default `pet_min_interval_s: 60`) short plain-text callouts when a new LCM-X summary lands or a Pinboard item is pinned.
- Subtle header activity indicator in the Scribe pane when new summaries or Pinboard updates arrive.

---

## 7. Configuration Schema (`plugin.yaml` → `plugins.entries.hermes-scribe.settings`)

No top-level keys added to `~/.hermes/config.yaml`. All settings live cleanly under `plugins.entries.hermes-scribe.settings` via `manifest_version: 2` `config_schema`:

```yaml
plugins:
  enabled:
    - hermes-scribe
  entries:
    hermes-scribe:
      settings:
        sync_mode: "header_plus_tail_delta"   # header_rewrite | header_plus_tail_delta | pull_tool_with_flag
        max_tokens: 1500
        max_auto_pins: 10
        lcm_db_path: ""                       # optional override; defaults to $HERMES_HOME/lcm.db
        pet_callouts: false                   # Phase 3 optional
        pet_min_interval_s: 60
```

---

## 8. Parked / Future Backlog (Out of Scope for v1)

Preserved from initial design exploration so these ideas are not lost, but explicitly **not** built in v1:
- **Agent-controlled Tool Preservation Dial (`0–3`):** Deterministic tool output stripping levels (`pointer_only`, `signature_outcome`, `errors_and_diffs`, `verbatim_capped`) with auto-decay guardrails — deferred because `hermes-lcm-x` currently owns compaction/tool preservation; could be revisited later as a `transform_tool_result` middleware or upstream contribution to `hermes-lcm-x`.
- **Automatic Secondary-Brain Pin Extraction:** Optional zero-extra-call or auxiliary-task extraction of `pin_candidates` (or reading `hermes-lcm-x`'s assertion extraction tables in `lcm.db`) to propose `Auto` Pinboard pins — parked until human + agent Pinboard workflows and A/B/C sync modes are validated.
