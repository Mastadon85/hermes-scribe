# Phased Implementation & Verification Plan

Complete each phase in order. Stop at each **Gate** and present test output + findings before starting the next phase.

---

## Phase 0 — Local Hermes & LCM-X Discovery (Completed)
**Goal:** Confirm exact runtime contracts against Hermes Agent v1.0.3 (remote Linux host + local Windows Desktop) and `hermes-lcm-x` (`lcm.db`) before writing plugin code.
- [x] Verify Hermes Agent v1.0.3 plugin lifecycle, manifest v2 (`config_schema`), `ctx.register_skill`, JSON-string tool returns, `state.db` schema (`messages.id` + `message_uid`), and `@hermes/plugin-sdk` + `dashboard/plugin_api.py` contracts.
- [x] Pivot architecture to a standard companion plugin running alongside active `context.engine: lcm-x` (`hermes-lcm-x` v0.31.4).
- [x] Phase 0.5 delta inspection: verify live `$HERMES_HOME/lcm.db` schema (`summary_nodes`, recursive `source_ids`/`source_type`, `messages.observed_at`, `occurrence_bindings`, `host_uid_bindings`, `2000-01-01` sentinel filtering) and verified plugin hooks (`pre_llm_call`, `post_compaction`, `on_session_start`, `on_session_reset`).
- [x] Document all verified contracts in `docs/HERMES_COMPAT.md` and rewrite `AGENTS.md`, `docs/SPEC.md`, `docs/PLAN.md`, and `docs/STATUS.md`.

**Gate 0:** `docs/HERMES_COMPAT.md` + pivoted docs merged to `main` and approved before Phase 1.

---

## Phase 1 — Backend Companion Plugin (`phase-1-backend`)
**Goal:** Build and test the complete Python backend companion plugin (Pinboard store, 3 A/B/C sync modes via hooks, `scribe_pinboard` tool + skill, strictly read-only `lcm.db` reader, and `dashboard/plugin_api.py` REST API) with zero collision against `hermes-lcm-x`.
- [x] Create `plugin.yaml` (`manifest_version: 2`, `config_schema`, `provides_tools`, `provides_hooks`) and `config.py`.
- [x] Build `pinboard_store.py` (WAL-mode `$HERMES_HOME/plugin-data/hermes-scribe/pinboard.db`, CRUD, token budget guardrails, `user > agent > auto` priority protection, per-session version tracking, and `sync_metrics` table).
- [x] Build `sync.py` implementing all 3 configurable Pinboard sync modes (`header_rewrite` via `llm_request` middleware, `header_plus_tail_delta` & `pull_tool_with_flag` via `pre_llm_call` + `post_compaction`) wired into `on_session_start` / `on_session_reset` with background-platform filtering, 7,500-char hard cap, and fail-open safety.
- [x] Build `lcm_reader.py` (strictly `mode=ro` URI reader for `$HERMES_HOME/lcm.db`, `summary_nodes` listing with sentinel-safe `observed_at` / `occurrence_bindings` timestamp ordering, recursive source-turn expansion for depth 0+ nodes, `host_uid_bindings` join, and graceful empty/missing-DB handling).
- [x] Build `provenance.py` (strictly `mode=ro` snippet → `(session_id, msg_id, message_uid)` resolver over `state.db` / `lcm.db`).
- [x] Build `tools.py` (`scribe_pinboard` returning JSON strings + broadcasting `pinboard_updated` events), `skills/scribe-pinboard/SKILL.md` (registered via `ctx.register_skill`), and `__init__.py` (`register(ctx)`).
- [x] Build `dashboard/manifest.json` and `dashboard/plugin_api.py` (FastAPI `APIRouter` for Pinboard CRUD, read-only Session Notes, Verbatim Turn Drawer turns, metrics, and live `sync_mode` switching).
- [x] Write comprehensive offline `pytest` suite (temporary `HERMES_HOME`, synthetic read-only `lcm.db` with `2000-01-01` sentinels and multi-depth rollups, synthetic `state.db`, FastAPI TestClient route tests) plus an **A/B/C sync-mode comparison test/report** comparing `header_rewrite` vs `header_plus_tail_delta` vs `pull_tool_with_flag` across a multi-turn + compaction scenario.

**Gate 1:** All 14 offline `pytest` tests pass, `plugin.yaml` parses cleanly with Hermes v1.0.3, and A/B/C sync-mode comparison table generated. Awaiting user approval before deploying backend and starting Phase 2.

---

## Phase 2 — Two-Tab Hermes Desktop Side Pane (`phase-2-desktop`)
**Goal:** Build the native uncompiled ESM Desktop side pane, highlight-to-pin pill, Verbatim Turn Drawer, and Windows deploy workflow.
- [x] Build `desktop/plugin.js` (plain ESM, `jsx`/`jsxs`, `@hermes/plugin-sdk` only):
  - Right-hand docked pane (`area: 'panes'`, `placement: 'right'`) with **Tab 1: Pinboard** (default) and **Tab 2: Session Notes**.
  - Tab 1: live token meter, category filters, inline add/edit/unpin, `You / Agent / Auto` badges, live `sync_mode` selector, and `Source ↗` drawer trigger.
  - Tab 2: chronological collapsed LCM-X chunk cards (`Depth N · X tok ← Y tok · headline`, omitting model pill cleanly when `model` is `null`), click-to-expand summary + `expand_hint`, `Promote to Pinboard`, `View Source Turns ↗`, and graceful empty state.
  - **Verbatim Turn Drawer:** in-pane inspection of exact source messages `[role, real timestamp, content, tool calls]` from `/notes/{node_id}/turns` and `/pinboard/{pin_id}/source`.
  - **Highlight-to-Pin Floating Pill:** `ctx.addEventListener(document, 'mouseup', ...)` over `[data-chat-surface]` reading `window.getSelection()` and resolving `(msg_id, message_uid)` server-side via `POST /pinboard/pin`.
  - Live updates via `ctx.onEvent('plugin.hermes-scribe.pinboard_updated', ...)`, `plugin.hermes-scribe.notes_updated`, and `plugin.hermes-scribe.config_updated` (no tight polling; 30s fallback only).
- [x] Add `scripts/deploy-desktop.ps1` and deploy `desktop/plugin.js` to `%LOCALAPPDATA%\hermes\desktop-plugins\hermes-scribe\plugin.js`.
- [x] Verify `node --check plugin.js`, add and pass headless `node --test` suite (`tests/desktop/plugin.test.mjs`, 6/6 passing), and keep all 15 Python `pytest` tests passing.

**Gate 2:** `desktop/plugin.js` validated, tested, and deployed locally; remote Phase 1 backend live and smoke-tested. Awaiting user live inspection in Hermes Desktop before merging `phase-2-desktop` and starting Phase 3.

---

## Phase 3 — UI Polish + Optional Pet & Live Activity (`phase-3-polish`)
**Goal:** Polish Session Notes and Pinboard ergonomics from live Desktop inspection and add lightweight, opt-in visual feedback without noise.
- [x] Safe lightweight Markdown rendering in expanded Session Notes (headings, `**bold**`, bullet/numbered lists, monospace inline `` `code` `` chips, proportional UI typography; zero new dependencies).
- [x] Deduplicate trailing `Expand for details about: ...` paragraph from expanded summary body when `expand_hint` is shown.
- [x] Smarter collapsed headlines in `lcm_reader.py` (skip generic label-only headings like `Active Task`, `Arc-Level Outcomes`, `Current State`, strip redundant prefixes, preserve snake_case identifiers).
- [x] Rollup (`Depth 1+`) completion-time ordering (`event_time_end`) and `start–end` time range display.
- [x] Expandable long Pinboard pins (`Show more / Show less` toggle without entering Edit mode).
- [x] Feature-detected, cooldown rate-limited `ctx.pet?.say(...)` callouts gated behind `pet_callouts: true` (default `false`) and `ctx.pet?.visible?.get()`, degrading silently when off/unavailable.
- [x] Subtle unread accent dot on the `Session Notes` tab when `plugin.hermes-scribe.notes_updated` fires after `post_compaction`, clearing on tab visit.
- [x] Clarify decision tracking (`clarify_decision_capture`: `agent_nudge` default via `transform_tool_result` JSON-safe `scribe_hint` | `auto_pin` via `post_tool_call` with binary-confirm filtering and `source="auto"` budget eviction | `off`) + `SKILL.md` rule and unit tests.

**Gate 3:** All 21 `pytest` tests, 9 `node --test` tests, `node --check`, and `hermes plugins validate` pass; backend + Desktop deployed and awaiting final Gate 3 review before merging `phase-3-polish` into `main`.
