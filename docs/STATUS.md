# Project Status (Live Baton)

- **Current Phase:** `v0.1.0` Initial Public Release on `main` (Pinboard + Checked Archive + DAG Session Notes + Unified Desktop Pane)
- **Branch:** `main` (tagged `v0.1.0`)
- **Last Completed Step:** Added cropped, zero-PII Hermes Desktop UI screenshots (`assets/screenshot-pinboard.jpg`, `assets/screenshot-session-notes.jpg`) to `README.md` and validated the Hermes Plugin Hub catalog entry (`plugin-catalog/hermes-scribe.yaml`) with 0 errors/warnings.
- **Next Exact Task:** User review of screenshots and queued Plugin Hub PR (`NousResearch/hermes-agent/plugin-catalog/hermes-scribe.yaml`), then clean up temporary `scribe-demo` profile.
- **Open Blockers:** None.
- **Exact Test Command:** `pytest -q tests/; node --test tests/desktop/plugin.test.mjs; Push-Location desktop; node --check plugin.js; Pop-Location`
