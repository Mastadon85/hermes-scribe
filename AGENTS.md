# AGENTS.md — Project Rules for hermes-scribe

## Mission
Build `hermes-scribe`, a standard Hermes Agent companion plugin + two-tab Hermes Desktop side pane that pairs cleanly with `hermes-lcm-x` (`context.engine: lcm-x`) with zero collision:
- **Tab 1 — Pinboard:** Editable, token-budgeted pinned context stored in WAL-mode `pinboard.db`, exposed via `scribe_pinboard` agent tool and three configurable A/B/C sync modes through Hermes plugin hooks (`pre_llm_call`, `post_compaction`, `on_session_start`, `on_session_reset`).
- **Tab 2 — Session Notes ("Class Notes"):** Strictly read-only (`mode=ro`) viewer over `hermes-lcm-x`'s `$HERMES_HOME/lcm.db` `summary_nodes`, with `Promote to Pinboard` and a Verbatim Turn Drawer for viewing exact source turns.

## Non-Negotiable Engineering Rules
1. **Do NOT implement a `ContextEngine` or competing summarizer:** `hermes-lcm-x` owns `context.engine: lcm-x`, compaction, and DAG summarization. `hermes-scribe` is a standard companion plugin using verified Hermes plugin hooks, tools, skills, and dashboard/Desktop APIs. Make zero background LLM calls by default.
2. **Verify Hermes APIs against local source / `docs/HERMES_COMPAT.md` first:** Never guess internal Hermes symbols, `lcm.db` columns, or `@hermes/plugin-sdk` exports.
3. **Phase-gated delivery:** Follow `docs/PLAN.md` strictly one phase at a time. Complete and verify Phase 1 (backend + `pytest` + A/B/C sync benchmarks) before Phase 2 Desktop UI, and Phase 2 before Phase 3 optional pet polish.
4. **Strictly read-only access to `lcm.db` and `state.db`:** Always open `$HERMES_HOME/lcm.db` and `$HERMES_HOME/state.db` in SQLite URI read-only mode (`file:...?mode=ro`, `uri=True`, `PRAGMA query_only = ON`, short busy timeout). Never write to `lcm.db` or `state.db`, and never mutate live transcripts outside documented ephemeral `pre_llm_call` context injection.
5. **Fail-open safety:** Any SQLite lock/missing-file error (e.g., `lcm.db` absent or 0 summaries yet), hook exception, or API error must log a warning and degrade gracefully (`return None` from hooks, clean empty state in UI) without crashing or blocking an active turn.
6. **Deterministic provenance & real timestamps:**
   - Attach `session_id`, global `msg_id`, durable 32-hex `message_uid`, and timestamps programmatically in Python — never ask an LLM to copy IDs.
   - Ignore `2000-01-01` sentinel timestamps (`<= 946771200`) when reading `lcm.db`; sort and display using real `observed_at` / occurrence timestamps with monotonic `ordinal` / `node_id` tie-breaking.
7. **Hermes v1.0.3 plugin conventions (Gate 0 approved):**
   - **Tool return format:** Every agent tool handler MUST return a JSON-encoded string (`json.dumps({...})`), never a raw Python `dict`.
   - **Config placement:** Store all settings under `plugins.entries.hermes-scribe.settings` declared via `config_schema` in `plugin.yaml` (`manifest_version: 2`). Do not add bare top-level keys to `config.yaml`.
   - **Skill registration:** Explicitly register `skills/scribe-pinboard/SKILL.md` via `ctx.register_skill(...)` in `register(ctx)`.
   - **Desktop / Dashboard split:** Ship `dashboard/manifest.json` alongside `dashboard/plugin_api.py`, and keep `desktop/plugin.js` plain uncompiled ESM (no JSX, only `@hermes/plugin-sdk`, `react`, `react/jsx-runtime`, no brittle internal DOM scraping).
8. **Code quality & testing:**
   - Python 3.11+ (compatible with Python 3.14) with type hints, concise comments, and explicit error handling.
   - Every new module requires offline `pytest` unit tests using a temporary `HERMES_HOME` (and synthetic read-only `lcm.db` / `state.db` fixtures).
   - Keep external Python dependencies minimal (standard library `sqlite3`, `json`, `hashlib`, `threading`, `pathlib`, plus FastAPI/Hermes packages already installed).

## Multi-Agent Git & Handoff Protocol
- **Shared ownership:** This repo is worked on by BOTH Antigravity IDE and Hermes Agent (local LLM).
- **Live baton (`docs/STATUS.md`):** Maintain `docs/STATUS.md` as the live baton file. Keep it short and always update it before stopping with:
  - Current Phase
  - Branch
  - Last Completed Step
  - Next Exact Task
  - Open Blockers
  - Exact test command to run
- **Frequent atomic milestones:** Commit and push small, atomic milestones frequently so either agent can resume cleanly via `git pull`.
- **Branch hygiene:** Never leave broken uncommitted edits on `main`; use feature branches (e.g., `phase-0-discovery`, `phase-1-backend`, `phase-2-desktop-ui`) or a clearly labeled `WIP:` commit if stopping mid-task.
- **Secrets & runtime data safety:** Never commit API keys, secrets, `.env` files, or real `state.db` / `lcm.db` files.
