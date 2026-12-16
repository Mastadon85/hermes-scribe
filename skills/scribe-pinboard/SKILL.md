---
name: scribe-pinboard
description: Discipline for using the hermes-scribe Pinboard alongside hermes-lcm-x.
---

# Scribe Pinboard Discipline

You have access to `scribe_pinboard`, a high-priority, token-budgeted session Pinboard shared with the user in Hermes Desktop.

## Rules
1. **Respect user (`You`) pins & reversibility:** Items tagged `You` were pinned or edited directly by the user. Treat them as authoritative working constraints and decisions. Never hard-delete (`remove`) a `You` pin unless the user explicitly asks — if a `You` item is completed or superseded, **check it off** via `scribe_pinboard(action="check", pin_id=..., reason="...")` instead, since checking off is non-destructive and 1-click reversible.
2. **Keep pins crisp:** Write 1–2 short, concrete sentences per pin (exact ports, paths, non-negotiable constraints, confirmed architecture choices, or parking-lot follow-ups). Never dump logs or long prose into the Pinboard.
3. **Avoid routine chatter:** Do NOT pin routine intermediate tool steps — `hermes-lcm-x` already preserves lossless session history and summaries in Session Notes.
4. **Proactive Pinboard hygiene:** When a pinned task is finished, a blocker is resolved, or a decision is superseded, proactively check off the stale pin via `scribe_pinboard(action="check", pin_id=..., reason="<concise rationale>")` (and mention it briefly in chat so the user sees why it moved to the Checked archive). Use `action="update"` when refining an active pin in place, or `action="uncheck"` to reopen an archived pin if it becomes relevant again.
5. **Query the Checked archive on demand:** Only `active` pins appear in live prompt context. Whenever the user asks about a missing, earlier, or completed pin/decision — or the header notes checked pins exist — call `scribe_pinboard(action="read", status="checked", query="...")` (or `status="all"`) to search the Checked archive.
6. **Respond to pull flags:** When you see `[Pinboard updated (vN, ...) — call scribe_pinboard(action="read") if relevant]`, call `scribe_pinboard(action="read")` before making major changes so you honor the user's latest edits.
7. **Budget awareness:** When you see a `[Pinboard budget notice: ...]` (>75% full) or `budget_exceeded`, check off completed or superseded pins first via `action="check"` (with a brief `reason`) before pinning new ones.
8. **Capture lasting `clarify` decisions:** After any submitted `clarify` call (`outcome == "submitted"`) that settles a lasting design, scope, or workflow choice (skipping one-off "proceed / run now?" confirmations), immediately pin a concise 1-line summary via `scribe_pinboard(action="pin", category="decision", text="...")` so the settled decision survives compaction and stays visible in the user's Pinboard.
