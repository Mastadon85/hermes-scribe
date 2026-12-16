![Hermes Scribe — Pinboard & Notes](assets/banner.jpg)

# `hermes-scribe`

Companion **Pinboard** and strictly read-only **LCM-X Session Notes ("Class Notes")** plugin + two-tab Hermes Desktop side pane for [Hermes Agent](https://github.com/NousResearch/hermes-agent). Tab 1 (**Pinboard**) works standalone on any Hermes setup; Tab 2 (**Session Notes**) lights up automatically alongside [`hermes-lcm-x`](https://github.com/electricsheephq/lcm-x) (`context.engine: lcm-x`) with zero collision and zero background LLM calls.

---

## Screenshots

### Tab 1 — Pinboard (Active Pins, Token Budget, Sync Switcher & Checked Archive)
![Hermes Scribe — Tab 1 Pinboard](assets/screenshot-pinboard.png)

### Tab 2 — Session Notes (Read-Only LCM-X DAG Tree & Flat Viewer)
![Hermes Scribe — Tab 2 Session Notes](assets/screenshot-session-notes.png)

---

## Features

### Tab 1 — Pinboard
- **Token-budgeted WAL SQLite store** (`$HERMES_HOME/plugin-data/hermes-scribe/pinboard.db`) with deterministic `(session_id, msg_id, message_uid)` provenance.
- **Google Keep-style check-off & queryable Checked archive:** Check off completed tasks or superseded decisions into a collapsible `Checked (N)` archive (faded & struck-through, zero prompt-token cost, 1-click restore, bulk `Clear checked`). Hermes can autonomously check/uncheck pins (recording `checked_by="agent"` and `checked_reason`) while hard-delete (`remove`) stays protected on user (`You`) pins.
- **3 Configurable A/B/C Sync Modes:**
  - `header_plus_tail_delta` *(default)* — Anchors full Pinboard on session start & `post_compaction`, emitting compact `[Pinboard Delta]` updates on mid-session edits to preserve KV/prefix caching.
  - `header_rewrite` — Ephemerally upserts `[Active Pinboard]` in the outgoing `llm_request` system/header slot without duplicating `api_content`.
  - `pull_tool_with_flag` — Emits a 1-line `[Pinboard updated ...]` flag on changes so Hermes pulls via `scribe_pinboard(action="read")` only when relevant.
- **75% budget-pressure nudge** in `pre_llm_call` prompting Hermes to check off finished or superseded pins before hitting `max_tokens`.
- **Highlight-to-Pin + Copy floating pill** inside the chat transcript (pointer/mouse drag; touch and keyboard users can pin via the Pinboard composer or Verbatim Turn Drawer), resolving exact message provenance server-side without brittle DOM scraping.
- **`clarify` decision tracking** (`clarify_decision_capture`: `agent_nudge` default | `auto_pin` | `off`) capturing submitted lasting decisions while filtering out binary Yes/No/Proceed confirmations.

### Tab 2 — Session Notes ("Class Notes" — Read-Only LCM-X Viewer)
- Opens `$HERMES_HOME/lcm.db` strictly **read-only** (`file:...?mode=ro`, `uri=True`, `PRAGMA query_only = ON`) — never writes or locks `hermes-lcm-x`.
- **DAG Tree (Default) vs. Flat view + keyword search:** Shows the active condensation frontier (top-level rollups + newer uncondensed Depth-0 leaves) with collapsible `▸ N child notes` subtrees and automatic subtree expansion during search.
- **Smart headlines & real timestamps:** Filters out `2000-01-01` / epoch-0 sentinel timestamps, orders rollups by completion time with `start–end` ranges, renders safe Markdown summaries, and deduplicates `expand_hint`.
- **Promote to Pinboard** and in-pane **Verbatim Turn Drawer** (`View Source Turns ↗`) resolving recursive rollup lineage back to exact raw turns.

---

## Configuration (`plugins.entries.hermes-scribe.settings`)

| Setting | Default | Description |
| --- | --- | --- |
| `sync_mode` | `"header_plus_tail_delta"` | `header_plus_tail_delta` \| `header_rewrite` \| `pull_tool_with_flag` |
| `max_tokens` | `1500` | Hard estimated token budget for active Pinboard pins per session |
| `max_chars` | `7500` | Hard rendered character cap (kept safely below Hermes's 10k hook spill limit) |
| `max_auto_pins` | `10` | Soft cap on `auto`-sourced pins (user pins are never auto-evicted) |
| `clarify_decision_capture` | `"agent_nudge"` | `agent_nudge` \| `auto_pin` \| `off` |
| `lcm_db_path` | `""` | Optional override path to `lcm.db` (defaults to `$HERMES_HOME/lcm.db`) |
| `pet_callouts` | `false` | Optional rate-limited Hermes Desktop pet speech-bubble callouts |
| `pet_min_interval_s` | `60` | Cooldown in seconds between optional pet callouts |

---

## Installation & Development

### Backend (Hermes Agent host)
```bash
hermes plugins install https://github.com/Mastadon85/hermes-scribe.git
hermes plugins enable hermes-scribe
```

### Desktop Side Pane (Windows remote-gateway dev)
```powershell
.\scripts\deploy-desktop.ps1
```
Then press **`Ctrl+K` → `Reload desktop plugins`** in Hermes Desktop (and **`Ctrl+K` → `Open Scribe`** anytime to focus the pane).

### Tests & Validation
```powershell
pytest -q tests/
node --test tests/desktop/plugin.test.mjs
Push-Location desktop; node --check plugin.js; Pop-Location
hermes plugins validate .
```

## Architecture Docs
- [docs/SPEC.md](docs/SPEC.md) — Full companion architecture & data model
- [docs/HERMES_COMPAT.md](docs/HERMES_COMPAT.md) — Verified Hermes Agent & `lcm.db` runtime contracts
- [docs/PLAN.md](docs/PLAN.md) — Phase-gated implementation checklist
- [docs/STATUS.md](docs/STATUS.md) — Live multi-agent handoff baton

## Security & Behavior Disclosure
- **Local storage:** Persists session Pinboard pins, checked-off archive entries, and A/B/C sync telemetry locally in `$HERMES_HOME/plugin-data/hermes-scribe/pinboard.db` (SQLite WAL mode).
- **Read-only host DB reads:** Opens `$HERMES_HOME/lcm.db` (if present) and `$HERMES_HOME/state.db` strictly read-only (`file:...?mode=ro`, `uri=True`, `PRAGMA query_only = ON`) to display Session Notes, Verbatim Turn Drawer excerpts, and deterministic snippet-to-message provenance. Never writes to `lcm.db` or `state.db`.
- **Prompt & tool hooks:** Injects active Pinboard items via `pre_llm_call` (`header_plus_tail_delta` / `pull_tool_with_flag`) or ephemeral `llm_request` middleware (`header_rewrite`), observes `clarify` tool calls (`post_tool_call` in `auto_pin` mode), and optionally adds a JSON `scribe_hint` key to submitted `clarify` results (`transform_tool_result` in `agent_nudge` mode).
- **Dashboard API:** Mounts `/api/plugins/hermes-scribe/*` on the Hermes plugin host for the Desktop side pane.
- **No external side effects:** Makes **zero** third-party network calls, **zero** background LLM calls, runs **zero** shell commands, stores **no** credentials or secrets, and contains **no** self-updating code.
