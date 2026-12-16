# Project Status (Live Baton)

- **Current Phase:** `v0.1.0` Initial Public Release on `main` (Pinboard + Checked Archive + DAG Session Notes + Unified Desktop Pane)
- **Branch:** `main` (tagged `v0.1.0`)
- **Last Completed Step:** Published clean initial `v0.1.0` release — Companion Pinboard (`pinboard.db`, Keep-style check-off & queryable Checked archive, 3 A/B/C prompt sync modes, 75% budget-pressure nudge, autonomous agent check/uncheck with user hard-delete protection, `clarify` decision tracking, highlight-to-pin + Copy pill), strictly read-only LCM-X Session Notes DAG Tree/Flat viewer + Verbatim Turn Drawer, MIT `LICENSE`, `PINBOARD & NOTES` banner, and Rule-13 `README.md` disclosure.
- **Next Exact Task:** Ready for next feature branch off `main` (e.g., future backlog in `docs/SPEC.md` or user-requested enhancements).
- **Open Blockers:** None.
- **Exact Test Command:** `pytest -q tests/; node --test tests/desktop/plugin.test.mjs; Push-Location desktop; node --check plugin.js; Pop-Location`
