# Project Status (Live Baton)

- **Current Phase:** `v0.1.0` Initial Public Release on `main` (Pinboard + Checked Archive + DAG Session Notes + Unified Desktop Pane)
- **Branch:** `main` (tagged `v0.1.0`)
- **Last Completed Step:** Replaced screenshots with native lossless `2560×1344` PNGs (`assets/screenshot-pinboard.png`, `assets/screenshot-session-notes.png`, status bar cropped, zero downscaling) in `README.md` and re-validated `plugin-catalog/hermes-scribe.yaml` with 0 errors/warnings.
- **Next Exact Task:** User review of screenshots and queued Plugin Hub PR (`NousResearch/hermes-agent/plugin-catalog/hermes-scribe.yaml`), then clean up temporary `scribe-demo` profile.
- **Open Blockers:** None.
- **Exact Test Command:** `pytest -q tests/; node --test tests/desktop/plugin.test.mjs; Push-Location desktop; node --check plugin.js; Pop-Location`
