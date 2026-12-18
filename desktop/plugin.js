// Hermes Scribe — Two-Tab Desktop Side Pane (Pinboard + Session Notes)
//
// Plain uncompiled ESM loaded directly by Hermes Desktop:
// - No JSX syntax (uses jsx/jsxs from react/jsx-runtime)
// - Only the three allowed imports: @hermes/plugin-sdk, react, react/jsx-runtime
// - Talks exclusively to /api/plugins/hermes-scribe/* via ctx.rest()
// - Listens to plugin.hermes-scribe.* gateway events for live refresh (no tight polling)

import { host, useValue } from '@hermes/plugin-sdk'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const PLUGIN_ID = 'hermes-scribe'
const EVENT_PINBOARD = `plugin.${PLUGIN_ID}.pinboard_updated`
const EVENT_NOTES = `plugin.${PLUGIN_ID}.notes_updated`
const EVENT_CONFIG = `plugin.${PLUGIN_ID}.config_updated`
const FALLBACK_POLL_MS = 30000

const CATEGORIES = [
  { id: 'all', label: 'All' },
  { id: 'constraint', label: 'Constraint' },
  { id: 'decision', label: 'Decision' },
  { id: 'spec', label: 'Spec' },
  { id: 'parking_lot', label: 'Parking Lot' },
  { id: 'note', label: 'Note' }
]

const PIN_CATEGORIES = CATEGORIES.filter(c => c.id !== 'all')

const SYNC_MODES = [
  { id: 'header_plus_tail_delta', label: 'Delta (Default)', short: 'Delta' },
  { id: 'header_rewrite', label: 'Header Rewrite', short: 'Header' },
  { id: 'pull_tool_with_flag', label: 'Pull Flag', short: 'Pull Flag' }
]

const SOURCE_LABELS = {
  user: 'You',
  agent: 'Agent',
  auto: 'Auto'
}

const WRAPPED_ERROR_RE = /^Error invoking remote method '[^']*': (?:Error: )?(?:\d{3}: )?/

/* ---------- Pure helpers (exported for headless node --test verification) ---------- */

export function unwrapApiError(err) {
  if (!err) return 'Unknown error'
  if (typeof err === 'string') return err
  if (typeof err.detail === 'string' && err.detail) return err.detail
  const raw = String(err.message || err)
  const stripped = raw.replace(WRAPPED_ERROR_RE, '')
  if (stripped !== raw && stripped.startsWith('{')) {
    try {
      const parsed = JSON.parse(stripped)
      if (parsed && typeof parsed.detail === 'string') return parsed.detail
      if (parsed && typeof parsed.error === 'string') return parsed.error
    } catch {
      // Keep unwrapped string
    }
  }
  return stripped
}

const CATEGORY_LABELS = Object.fromEntries(CATEGORIES.map(c => [c.id, c.label]))

export function formatCategoryLabel(category) {
  const key = String(category || 'note').trim().toLowerCase()
  if (!key) return 'Note'
  if (CATEGORY_LABELS[key]) return CATEGORY_LABELS[key]
  return key
    .split(/[_-]+/)
    .filter(Boolean)
    .map(part => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ')
}

export function formatCompactTokens(count) {
  const n = Number(count)
  if (!Number.isFinite(n) || n <= 0) return '0'
  if (n >= 1000000) return `${(n / 1000000).toFixed(2)}M`
  if (n >= 1000) return `${(n / 1000).toFixed(1)}k`
  return String(Math.round(n))
}

export function formatShortTime(iso) {
  if (!iso || typeof iso !== 'string') return ''
  const dt = new Date(iso)
  if (Number.isNaN(dt.getTime())) return ''
  // Reject 2000-01-01 / 1970-01-01 sentinel dates defensively on the client as well.
  if (dt.getUTCFullYear() <= 2000) return ''
  try {
    return dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  } catch {
    return iso.slice(11, 16)
  }
}

export function formatTimeRange(startIso, endIso) {
  const start = formatShortTime(startIso)
  const end = formatShortTime(endIso)
  if (start && end && start !== end) return `${start}–${end}`
  return end || start || ''
}

const TRAILING_EXPAND_HINT_RE =
  /(?:\r?\n){0,2}[*_#\s>-]*Expand\s+for\s+details\s+about\s*:\s*[\s\S]*$/i

export function stripExpandHintParagraph(summary, expandHint) {
  const text = String(summary || '')
  if (!text) return ''
  const hint = typeof expandHint === 'string' ? expandHint.trim() : ''
  if (!hint) return text.trim()
  const cleaned = text.replace(TRAILING_EXPAND_HINT_RE, '').trim()
  return cleaned || text.trim()
}

const INLINE_MD_RE = /(`[^`\n]+`|\*\*[^*\n]+\*\*)/g

export function parseInlineTokens(line) {
  const input = String(line || '')
  if (!input) return []
  const tokens = []
  let lastIndex = 0
  INLINE_MD_RE.lastIndex = 0
  let match
  while ((match = INLINE_MD_RE.exec(input)) !== null) {
    if (match.index > lastIndex) {
      tokens.push({ type: 'text', value: input.slice(lastIndex, match.index) })
    }
    const raw = match[0]
    if (raw.startsWith('`') && raw.endsWith('`')) {
      tokens.push({ type: 'code', value: raw.slice(1, -1) })
    } else if (raw.startsWith('**') && raw.endsWith('**')) {
      tokens.push({ type: 'bold', value: raw.slice(2, -2) })
    } else {
      tokens.push({ type: 'text', value: raw })
    }
    lastIndex = match.index + raw.length
  }
  if (lastIndex < input.length) {
    tokens.push({ type: 'text', value: input.slice(lastIndex) })
  }
  return tokens
}

export function parseSummaryMarkdown(text) {
  const lines = String(text || '').replace(/\r\n/g, '\n').split('\n')
  const blocks = []
  let listBlock = null
  let paraLines = []

  const flushPara = () => {
    if (paraLines.length > 0) {
      blocks.push({ type: 'paragraph', text: paraLines.join(' ').trim() })
      paraLines = []
    }
  }
  const flushList = () => {
    if (listBlock) {
      blocks.push(listBlock)
      listBlock = null
    }
  }

  for (const rawLine of lines) {
    const trimmed = rawLine.trim()
    if (!trimmed) {
      flushPara()
      flushList()
      continue
    }
    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/)
    if (headingMatch) {
      flushPara()
      flushList()
      blocks.push({ type: 'heading', level: headingMatch[1].length, text: headingMatch[2].trim() })
      continue
    }
    const ulMatch = trimmed.match(/^(?:[-*•])\s+(.+)$/)
    if (ulMatch) {
      flushPara()
      if (!listBlock || listBlock.ordered) {
        flushList()
        listBlock = { type: 'list', ordered: false, items: [] }
      }
      listBlock.items.push(ulMatch[1].trim())
      continue
    }
    const olMatch = trimmed.match(/^\d+[.)]\s+(.+)$/)
    if (olMatch) {
      flushPara()
      if (!listBlock || !listBlock.ordered) {
        flushList()
        listBlock = { type: 'list', ordered: true, items: [] }
      }
      listBlock.items.push(olMatch[1].trim())
      continue
    }
    flushList()
    paraLines.push(trimmed)
  }
  flushPara()
  flushList()
  return blocks
}

export function createPetCaller({ pet, getSettings, nowFn = () => Date.now() }) {
  let lastSpokeAt = 0
  return {
    say(text, { tone = 'info', ttlMs = 6500 } = {}) {
      try {
        const settings = typeof getSettings === 'function' ? getSettings() : null
        if (!settings || settings.pet_callouts !== true) return false
        if (!pet || typeof pet.say !== 'function') return false
        if (pet.visible && typeof pet.visible.get === 'function' && !pet.visible.get()) {
          return false
        }
        const minIntervalMs = Math.max(5, Number(settings.pet_min_interval_s) || 60) * 1000
        const now = Number(nowFn())
        if (lastSpokeAt > 0 && now - lastSpokeAt < minIntervalMs) {
          return false
        }
        const clean = String(text || '').replace(/\s+/g, ' ').trim().slice(0, 120)
        if (!clean) return false
        pet.say(clean, { id: 'scribe', tone, ttlMs })
        lastSpokeAt = now
        return true
      } catch {
        return false
      }
    }
  }
}

export function normalizeModelBadge(model) {
  if (typeof model !== 'string') return null
  const trimmed = model.trim()
  return trimmed.length > 0 ? trimmed : null
}

export function computeBudgetPercent(estTokens, maxTokens) {
  const est = Math.max(0, Number(estTokens) || 0)
  const max = Math.max(1, Number(maxTokens) || 1500)
  return Math.min(100, Math.round((est / max) * 100))
}

export function budgetTone(pct) {
  if (pct >= 95) return 'danger'
  if (pct >= 80) return 'warn'
  return 'ok'
}

export function filterPinsByCategory(items, category) {
  const list = Array.isArray(items) ? items : []
  if (!category || category === 'all') return list
  return list.filter(item => item && item.category === category)
}

export function partitionPinboardItems(data, categoryFilter = 'all') {
  const rawItems = Array.isArray(data?.items) ? data.items : []
  const rawChecked = Array.isArray(data?.checked_items)
    ? data.checked_items
    : rawItems.filter(item => item && item.status === 'checked')
  const rawActive = rawItems.filter(item => item && item.status !== 'checked')
  return {
    activeItems: filterPinsByCategory(rawActive, categoryFilter),
    checkedItems: filterPinsByCategory(rawChecked, categoryFilter)
  }
}

export function formatCheckedAttribution(item) {
  if (!item || item.status !== 'checked') return ''
  const reason = typeof item.checked_reason === 'string' ? item.checked_reason.trim() : ''
  if (item.checked_by === 'agent') {
    return reason ? `Checked by Agent · ${reason}` : 'Checked by Agent'
  }
  return reason ? `Checked · ${reason}` : ''
}

export function formatPinDisplayText(text, isExpanded, previewChars = 220) {
  const fullText = String(text || '')
  const isLongPin = fullText.length > previewChars || fullText.split('\n').length > 3
  const displayText =
    isLongPin && !isExpanded ? `${fullText.slice(0, previewChars).trimEnd()}…` : fullText
  return { fullText, isLongPin, displayText }
}

export function filterNotesByDepth(notes, depthFilter) {
  const list = Array.isArray(notes) ? notes : []
  if (!depthFilter || depthFilter === 'all') return list
  if (depthFilter === 'leaf') return list.filter(n => Number(n.depth || 0) === 0)
  if (depthFilter === 'rollup') return list.filter(n => Number(n.depth || 0) > 0)
  return list
}

export function noteMatchesQuery(note, query) {
  const q = String(query || '').trim().toLowerCase()
  if (!q) return true
  if (!note) return false
  const fields = [note.headline, note.summary, note.expand_hint, note.model]
  return fields.some(val => typeof val === 'string' && val.toLowerCase().includes(q))
}

export function buildNotesDagTree(notes) {
  const list = Array.isArray(notes) ? notes : []
  const byId = new Map()
  const orderIndex = new Map()
  list.forEach((n, idx) => {
    if (n && n.node_id !== undefined && n.node_id !== null) {
      byId.set(n.node_id, n)
      orderIndex.set(n.node_id, idx)
    }
  })

  const childrenByParentId = new Map()
  const condensedIds = new Set()
  for (const note of list) {
    if (!note || !Array.isArray(note.child_node_ids) || note.child_node_ids.length === 0) continue
    const children = []
    const seen = new Set()
    for (const cid of note.child_node_ids) {
      if (cid === note.node_id || seen.has(cid)) continue
      const child = byId.get(cid)
      if (child) {
        seen.add(cid)
        children.push(child)
        condensedIds.add(cid)
      }
    }
    if (children.length > 0) {
      children.sort((a, b) => (orderIndex.get(a.node_id) ?? 0) - (orderIndex.get(b.node_id) ?? 0))
      childrenByParentId.set(note.node_id, children)
    }
  }

  const frontierNotes = list.filter(n => n && !condensedIds.has(n.node_id))
  return { frontierNotes, childrenByParentId, condensedIds }
}

export function filterNotesTreeByQuery(frontierNotes, childrenByParentId, query) {
  const q = String(query || '').trim()
  if (!q) {
    return { visibleFrontier: frontierNotes, autoExpandParentIds: new Set() }
  }
  const autoExpandParentIds = new Set()
  const subtreeMatches = (note, visited = new Set()) => {
    if (!note || visited.has(note.node_id)) return false
    visited.add(note.node_id)
    const selfHit = noteMatchesQuery(note, q)
    const kids = childrenByParentId.get(note.node_id) || []
    let childHit = false
    for (const kid of kids) {
      if (subtreeMatches(kid, visited)) childHit = true
    }
    if (childHit) autoExpandParentIds.add(note.node_id)
    return selfHit || childHit
  }
  const visibleFrontier = (frontierNotes || []).filter(n => subtreeMatches(n))
  return { visibleFrontier, autoExpandParentIds }
}

export function computePillPosition(mousePos, rect, viewport, pillSize = { width: 256, height: 34 }) {
  const vw = Math.max(320, Number(viewport?.width) || 1280)
  const vh = Math.max(240, Number(viewport?.height) || 800)
  const pw = Math.max(120, Number(pillSize?.width) || 256)
  const ph = Math.max(28, Number(pillSize?.height) || 34)
  const margin = 10

  const hasMouse =
    mousePos &&
    Number.isFinite(Number(mousePos.x)) &&
    Number.isFinite(Number(mousePos.y)) &&
    (Number(mousePos.x) > 0 || Number(mousePos.y) > 0)

  const anchorX = hasMouse ? Number(mousePos.x) : Number(rect?.right ?? rect?.left ?? 0)
  const anchorY = hasMouse ? Number(mousePos.y) : Number(rect?.top ?? 0)

  // Center horizontally around mouse release X, clamped inside viewport.
  const left = Math.round(Math.max(margin, Math.min(vw - pw - margin, anchorX - pw / 2)))
  // Prefer just above the cursor release point; flip below if too close to the top edge.
  let top = anchorY - ph - 12
  if (top < margin) {
    top = Math.min(vh - ph - margin, anchorY + 14)
  }
  return { left, top: Math.round(Math.max(margin, top)) }
}

export function burnVelocityColor(tokPerMin, maxTokPerMin) {
  const val = Number(tokPerMin)
  const cap = Number(maxTokPerMin)
  if (!Number.isFinite(val) || val <= 0 || !Number.isFinite(cap) || cap <= 0) {
    return 'color-mix(in srgb, var(--hs-ink) 12%, transparent)'
  }
  const t = Math.max(0, Math.min(1, val / cap))
  if (t >= 0.8) return 'color-mix(in srgb, var(--hs-danger) 82%, var(--hs-warn))'
  if (t >= 0.55) return 'color-mix(in srgb, var(--hs-warn) 82%, var(--hs-accent))'
  if (t >= 0.3) return 'color-mix(in srgb, var(--hs-accent) 70%, transparent)'
  return 'color-mix(in srgb, var(--hs-accent) 32%, transparent)'
}

export function formatTelemetryMarkdown(telemetry) {
  if (!telemetry || typeof telemetry !== 'object') return ''
  const lines = ['# Hermes Scribe — Session Telemetry']
  const sid = telemetry.session_id || ''
  if (sid) lines.push(`- **Session:** \`${sid}\``)
  const lcm = telemetry.lcm
  if (lcm) {
    const ratio = Number(lcm.compression_ratio || 0).toFixed(1)
    const saved = Number(lcm.saved_pct || 0).toFixed(1)
    const cadMin = lcm.cadence?.avg_min != null ? `${Number(lcm.cadence.avg_min).toFixed(1)} min` : 'n/a'
    const cadMsgs = lcm.cadence?.avg_msgs != null ? `${Number(lcm.cadence.avg_msgs).toFixed(1)} msgs` : 'n/a'
    lines.push(
      `- **Compression:** ${ratio}× (${saved}% saved · ${formatCompactTokens(lcm.total_raw_tokens)} → ${formatCompactTokens(lcm.frontier_summary_tokens)} tok · ${formatCompactTokens(lcm.reclaimed_tokens)} reclaimed)`
    )
    lines.push(
      `- **Cadence:** avg ${cadMin} / ${cadMsgs} per compaction (${lcm.total_messages || 0} msgs across ${lcm.node_count || 0} nodes)`
    )
    const dc = lcm.depth_counts || { d0: 0, d1: 0, d2_plus: 0 }
    lines.push(`- **DAG Depths:** D0=${dc.d0 || 0}, D1=${dc.d1 || 0}, D2+=${dc.d2_plus || 0} (frontier=${formatCompactTokens(lcm.frontier_summary_tokens)} tok)`)
    if (lcm.peak_burn) {
      const peakAt = formatShortTime(lcm.peak_burn.start_iso)
      lines.push(
        `- **Peak Burn Velocity:** ${formatCompactTokens(lcm.peak_burn.tok_per_min)} tok/min${peakAt ? ` @ ${peakAt}` : ''} (#${lcm.peak_burn.index || lcm.peak_burn.node_id})`
      )
    }
  } else {
    lines.push('- **LCM-X Compaction:** Not available / 0 summaries yet')
  }

  const pb = telemetry.pinboard
  const sync = telemetry.sync
  if (pb) {
    lines.push(
      `- **Pinboard:** ${pb.est_tokens || 0} / ${pb.max_tokens || 1500} tok (${Number(pb.budget_pct || 0).toFixed(1)}% · ${pb.active_count || 0} active, ${pb.checked_count || 0} checked)`
    )
  }
  if (sync) {
    const cleanStr = sync.cache_clean_pct != null ? `${Number(sync.cache_clean_pct).toFixed(1)}%` : 'n/a'
    lines.push(
      `- **KV-Cache Sync (${sync.sync_mode || 'header_plus_tail_delta'}):** ${cleanStr} cache-clean turns (${sync.turn_count || 0} turns · avg ${Number(sync.avg_injected_tokens_per_turn || 0).toFixed(1)} tok/turn · ~${formatCompactTokens(sync.est_tokens_saved || 0)} tok saved)`
    )
  }

  const series = Array.isArray(lcm?.series) ? lcm.series : []
  if (series.length > 0) {
    lines.push('')
    lines.push('## Compaction Ledger')
    lines.push('| # | Time | Raw → Sum | Ratio | tok/m | Msgs | Topic |')
    lines.push('| --- | --- | --- | --- | --- | --- | --- |')
    for (const pt of series) {
      const timeRange = formatTimeRange(pt.start_iso, pt.end_iso) || '—'
      const rawSum = `${formatCompactTokens(pt.raw_tokens)} → ${formatCompactTokens(pt.summary_tokens)}`
      const ratioStr = pt.ratio ? `${Number(pt.ratio).toFixed(1)}×` : '—'
      const velStr = pt.tok_per_min != null ? `${formatCompactTokens(pt.tok_per_min)}` : '—'
      const topic = String(pt.headline || '').replace(/\|/g, '\\|')
      lines.push(`| ${pt.index} | ${timeRange} | ${rawSum} | ${ratioStr} | ${velStr} | ${pt.msg_count || 0} | ${topic} |`)
    }
  }
  return lines.join('\n')
}

export function formatTelemetryJson(telemetry) {
  return JSON.stringify(telemetry || {}, null, 2)
}

export function createScribeApi(restFn) {
  return {
    getPinboard(sessionId, category = null, status = 'active', query = null) {
      const qs = new URLSearchParams({ session_id: sessionId })
      if (category && category !== 'all') qs.set('category', category)
      if (status && status !== 'active') qs.set('status', status)
      if (query && String(query).trim()) qs.set('query', String(query).trim())
      return restFn(`/pinboard?${qs.toString()}`)
    },
    addPin(payload) {
      return restFn('/pinboard/pin', { method: 'POST', body: payload })
    },
    updatePin(pinId, payload) {
      return restFn(`/pinboard/${encodeURIComponent(pinId)}`, { method: 'PATCH', body: payload })
    },
    checkPin(pinId, reason = '') {
      const body = reason && String(reason).trim() ? { reason: String(reason).trim(), actor: 'user' } : { actor: 'user' }
      return restFn(`/pinboard/${encodeURIComponent(pinId)}/check`, { method: 'POST', body })
    },
    uncheckPin(pinId) {
      return restFn(`/pinboard/${encodeURIComponent(pinId)}/uncheck`, { method: 'POST', body: {} })
    },
    clearChecked(sessionId) {
      return restFn('/pinboard/clear-checked', { method: 'POST', body: { session_id: sessionId } })
    },
    deletePin(pinId) {
      return restFn(`/pinboard/${encodeURIComponent(pinId)}`, { method: 'DELETE' })
    },
    getPinSource(pinId, windowSize = 2, limit = null, offset = null) {
      const qs = new URLSearchParams({ window: String(windowSize) })
      if (limit !== null && limit !== undefined) qs.set('limit', String(limit))
      if (offset !== null && offset !== undefined) qs.set('offset', String(offset))
      return restFn(`/pinboard/${encodeURIComponent(pinId)}/source?${qs.toString()}`)
    },
    getNotes(sessionId, depth = null) {
      const qs = new URLSearchParams({ session_id: sessionId })
      if (depth !== null && depth !== undefined) qs.set('depth', String(depth))
      return restFn(`/notes?${qs.toString()}`)
    },
    getNodeTurns(nodeId, limit = 60, offset = 0) {
      return restFn(`/notes/${encodeURIComponent(String(nodeId))}/turns?limit=${limit}&offset=${offset}`)
    },
    getTelemetry(sessionId) {
      const qs = new URLSearchParams({ session_id: sessionId })
      return restFn(`/telemetry?${qs.toString()}`)
    },
    getConfig() {
      return restFn('/config')
    },
    setSyncMode(syncMode) {
      return restFn('/config/sync-mode', { method: 'POST', body: { sync_mode: syncMode } })
    }
  }
}

/* ---------- Module-scoped event bus & runtime bridge ---------- */

let pluginCtx = null
let cachedSettings = { pet_callouts: false, pet_min_interval_s: 60 }
let petCaller = null
const eventSubscribers = new Set()

function refreshCachedSettings() {
  if (!pluginCtx || typeof pluginCtx.rest !== 'function') return
  const api = createScribeApi((path, opts) => pluginCtx.rest(path, opts))
  api
    .getConfig()
    .then(res => {
      if (res && res.config && typeof res.config === 'object') {
        cachedSettings = {
          pet_callouts: Boolean(res.config.pet_callouts),
          pet_min_interval_s: Number(res.config.pet_min_interval_s) || 60
        }
      }
    })
    .catch(() => {
      // Non-fatal: keep default pet_callouts=false when offline or unauthenticated.
    })
}

function notifySubscribers(eventType, payload) {
  eventSubscribers.forEach(fn => {
    try {
      fn(eventType, payload)
    } catch (err) {
      console.error('[hermes-scribe] subscriber error', err)
    }
  })
}

function useScribeEvents(handler) {
  const ref = useRef(handler)
  ref.current = handler
  useEffect(() => {
    const fn = (eventType, payload) => ref.current(eventType, payload)
    eventSubscribers.add(fn)
    return () => eventSubscribers.delete(fn)
  }, [])
}

function getFocusedSessionId() {
  const stored = host?.state?.focusedStoredSessionId?.get?.()
  if (stored) return String(stored)
  const runtime = host?.state?.focusedSessionId?.get?.()
  if (runtime) return String(runtime)
  const active = host?.state?.activeSessionId?.get?.()
  return active ? String(active) : ''
}

function getApi() {
  if (!pluginCtx || typeof pluginCtx.rest !== 'function') {
    throw new Error('hermes-scribe is not connected to backend')
  }
  return createScribeApi((path, opts) => pluginCtx.rest(path, opts))
}

/* ---------- Scoped Native-Theme Styles ---------- */

const CSS_TEXT = `
.hs-root {
  --hs-ink: var(--ui-text-primary, #e6e8ec);
  --hs-muted: var(--ui-text-tertiary, #8c95a3);
  --hs-sub: var(--ui-text-secondary, #b2b9c4);
  --hs-bg: var(--ui-bg-editor, transparent);
  --hs-surface: var(--ui-bg-tertiary, rgba(127, 127, 127, 0.12));
  --hs-border: var(--ui-stroke, rgba(127, 127, 127, 0.22));
  --hs-accent: var(--ui-accent, #5b9cf6);
  --hs-ok: var(--ui-green, #3fb950);
  --hs-warn: var(--ui-yellow, #d29922);
  --hs-danger: var(--ui-red, #f85149);
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  color: var(--hs-ink);
  background: var(--hs-bg);
  font-size: 12.5px;
  line-height: 1.45;
  position: relative;
  box-sizing: border-box;
}
.hs-root *, .hs-root *::before, .hs-root *::after { box-sizing: border-box; }
.hs-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 10px 6px;
  border-bottom: 1px solid var(--hs-border);
  flex-shrink: 0;
}
.hs-tabs { display: flex; gap: 3px; min-width: 0; }
.hs-tab {
  appearance: none;
  border: 1px solid transparent;
  background: transparent;
  color: var(--hs-muted);
  padding: 4px 7px;
  border-radius: 6px;
  font-size: 11.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.hs-tab:hover { color: var(--hs-ink); background: var(--hs-surface); }
.hs-tab.active {
  color: var(--hs-ink);
  background: var(--hs-surface);
  border-color: var(--hs-border);
}
.hs-count {
  font-size: 10.5px;
  padding: 0 5px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--hs-ink) 10%, transparent);
  color: var(--hs-sub);
}
.hs-unread-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  background: var(--hs-accent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--hs-accent) 28%, transparent);
  flex-shrink: 0;
}
.hs-icon-btn {
  appearance: none;
  border: 1px solid var(--hs-border);
  background: transparent;
  color: var(--hs-sub);
  border-radius: 6px;
  min-height: 24px;
  min-width: 24px;
  padding: 3px 8px;
  font-size: 11px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.hs-icon-btn:hover { color: var(--hs-ink); background: var(--hs-surface); }
.hs-icon-btn:disabled { opacity: 0.45; cursor: default; }
.hs-sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
.hs-tabpanel {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.hs-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.hs-meter-box {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 8px 9px;
  border-radius: 8px;
  border: 1px solid var(--hs-border);
  background: var(--hs-surface);
}
.hs-meter-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 11.5px;
}
.hs-bar {
  height: 5px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--hs-ink) 12%, transparent);
  overflow: hidden;
}
.hs-bar-fill { height: 100%; border-radius: 999px; transition: width 160ms ease; }
.hs-bar-fill.ok { background: var(--hs-accent); }
.hs-bar-fill.warn { background: var(--hs-warn); }
.hs-bar-fill.danger { background: var(--hs-danger); }
.hs-select {
  background: var(--hs-bg);
  color: var(--hs-ink);
  border: 1px solid var(--hs-border);
  border-radius: 5px;
  padding: 2px 6px;
  font-size: 11px;
}
.hs-pills { display: flex; flex-wrap: wrap; gap: 4px; }
.hs-pill {
  appearance: none;
  border: 1px solid var(--hs-border);
  background: transparent;
  color: var(--hs-muted);
  border-radius: 999px;
  padding: 2px 8px;
  font-size: 11px;
  cursor: pointer;
}
.hs-pill:hover { color: var(--hs-ink); }
.hs-pill.active {
  color: var(--hs-ink);
  border-color: var(--hs-accent);
  background: color-mix(in srgb, var(--hs-accent) 16%, transparent);
}
.hs-form {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px;
  border-radius: 8px;
  border: 1px solid var(--hs-border);
  background: var(--hs-surface);
}
.hs-input, .hs-textarea {
  width: 100%;
  background: var(--hs-bg);
  color: var(--hs-ink);
  border: 1px solid var(--hs-border);
  border-radius: 6px;
  padding: 6px 8px;
  font: inherit;
  resize: vertical;
}
.hs-input:focus, .hs-textarea:focus, .hs-select:focus {
  outline: none;
  border-color: var(--hs-accent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--hs-accent) 40%, transparent);
}
.hs-tab:focus-visible,
.hs-pill:focus-visible,
.hs-btn:focus-visible,
.hs-icon-btn:focus-visible,
.hs-note-head:focus-visible,
.hs-checked-toggle:focus-visible,
.hs-child-toggle:focus-visible,
.hs-link-btn:focus-visible,
.hs-checkbox:focus-visible,
.hs-search-clear:focus-visible {
  outline: 2px solid color-mix(in srgb, var(--hs-accent) 75%, transparent);
  outline-offset: 1px;
}
.hs-row { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.hs-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.hs-row-between { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.hs-btn {
  appearance: none;
  border: 1px solid var(--hs-border);
  background: transparent;
  color: var(--hs-ink);
  border-radius: 6px;
  padding: 4px 9px;
  font-size: 11.5px;
  cursor: pointer;
}
.hs-btn:hover { background: var(--hs-surface); }
.hs-btn:disabled { opacity: 0.45; cursor: default; }
.hs-btn.primary {
  border-color: var(--hs-accent);
  background: color-mix(in srgb, var(--hs-accent) 18%, transparent);
}
.hs-btn.danger:hover {
  border-color: var(--hs-danger);
  color: var(--hs-danger);
}
.hs-card {
  border: 1px solid var(--hs-border);
  border-radius: 8px;
  padding: 8px 9px;
  background: color-mix(in srgb, var(--hs-ink) 3%, transparent);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.hs-card.checked {
  opacity: 0.72;
  background: color-mix(in srgb, var(--hs-ink) 1.5%, transparent);
}
.hs-card.jump-highlight {
  border-color: var(--hs-accent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--hs-accent) 32%, transparent);
}
.hs-pin-layout {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}
.hs-pin-main {
  flex: 1 1 auto;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.hs-checkbox-hit {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 24px;
  min-height: 24px;
  margin: -2px 0 0 -4px;
  flex-shrink: 0;
  cursor: pointer;
}
.hs-checkbox {
  appearance: auto;
  margin: 0;
  width: 16px;
  height: 16px;
  flex-shrink: 0;
  cursor: pointer;
  accent-color: var(--hs-accent);
}
.hs-card-text {
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--hs-ink);
}
.hs-card-text.checked {
  text-decoration: line-through;
  color: var(--hs-muted);
}
.hs-checked-section {
  margin-top: 4px;
  padding-top: 8px;
  border-top: 1px solid var(--hs-border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.hs-checked-toggle {
  appearance: none;
  border: 0;
  background: transparent;
  color: var(--hs-sub);
  padding: 2px 0;
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
.hs-checked-toggle:hover { color: var(--hs-ink); }
.hs-agent-reason {
  font-size: 10.5px;
  color: var(--hs-muted);
  padding: 2px 6px;
  border-radius: 5px;
  background: var(--hs-surface);
  align-self: flex-start;
  word-break: break-word;
}
.hs-search-wrap {
  position: relative;
  display: flex;
  align-items: center;
}
.hs-search-input {
  width: 100%;
  background: var(--hs-bg);
  color: var(--hs-ink);
  border: 1px solid var(--hs-border);
  border-radius: 6px;
  padding: 5px 24px 5px 8px;
  font: inherit;
  font-size: 11.5px;
}
.hs-search-input:focus {
  outline: none;
  border-color: var(--hs-accent);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--hs-accent) 40%, transparent);
}
.hs-search-clear {
  position: absolute;
  right: 5px;
  appearance: none;
  border: 0;
  background: transparent;
  color: var(--hs-muted);
  cursor: pointer;
  font-size: 12px;
  padding: 1px 4px;
}
.hs-search-clear:hover { color: var(--hs-ink); }
.hs-child-toggle {
  appearance: none;
  border: 0;
  background: transparent;
  color: var(--hs-accent);
  padding: 2px 0;
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
  align-self: flex-start;
}
.hs-child-toggle:hover { text-decoration: underline; }
.hs-child-branch {
  margin-top: 4px;
  padding-left: 10px;
  border-left: 2px solid color-mix(in srgb, var(--hs-accent) 40%, var(--hs-border));
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.hs-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 500;
  border: 1px solid var(--hs-border);
  color: var(--hs-sub);
}
.hs-badge.src-user {
  border-color: color-mix(in srgb, var(--hs-accent) 55%, transparent);
  color: var(--hs-accent);
}
.hs-badge.src-agent {
  border-color: color-mix(in srgb, var(--hs-ok) 50%, transparent);
  color: var(--hs-ok);
}
.hs-badge.src-auto {
  border-color: color-mix(in srgb, var(--hs-warn) 50%, transparent);
  color: var(--hs-warn);
}
.hs-badge.depth-rollup {
  border-color: color-mix(in srgb, var(--hs-accent) 55%, transparent);
  color: var(--hs-accent);
}
.hs-note-head {
  appearance: none;
  border: 0;
  background: transparent;
  color: inherit;
  padding: 0;
  width: 100%;
  text-align: left;
  cursor: pointer;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.hs-note-headline {
  font-weight: 500;
  color: var(--hs-ink);
  word-break: break-word;
}
.hs-meta { color: var(--hs-muted); font-size: 11px; }
.hs-note-body {
  padding-top: 6px;
  border-top: 1px solid var(--hs-border);
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.hs-summary-md {
  display: flex;
  flex-direction: column;
  gap: 6px;
  color: var(--hs-sub);
  font-family: inherit;
  font-size: 12.5px;
  line-height: 1.5;
  word-break: break-word;
}
.hs-md-h {
  margin: 2px 0 0;
  font-weight: 600;
  color: var(--hs-ink);
  font-size: 12.5px;
}
.hs-md-p {
  margin: 0;
}
.hs-md-list {
  margin: 0;
  padding-left: 16px;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.hs-md-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11.5px;
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--hs-surface);
  color: var(--hs-ink);
  border: 1px solid color-mix(in srgb, var(--hs-border) 75%, transparent);
}
.hs-link-btn {
  appearance: none;
  border: 0;
  background: transparent;
  color: var(--hs-accent);
  padding: 0;
  font-size: 11px;
  font-weight: 500;
  cursor: pointer;
  align-self: flex-start;
}
.hs-link-btn:hover { text-decoration: underline; }
.hs-hint {
  font-size: 11px;
  color: var(--hs-muted);
  padding: 5px 7px;
  border-radius: 6px;
  background: var(--hs-surface);
}
.hs-empty {
  padding: 20px 12px;
  text-align: center;
  color: var(--hs-muted);
  border: 1px dashed var(--hs-border);
  border-radius: 8px;
  font-size: 12px;
}
.hs-error {
  padding: 7px 9px;
  border-radius: 6px;
  border: 1px solid color-mix(in srgb, var(--hs-danger) 55%, transparent);
  background: color-mix(in srgb, var(--hs-danger) 12%, transparent);
  color: var(--hs-danger);
  font-size: 11.5px;
}
.hs-drawer {
  position: absolute;
  inset: 0;
  z-index: 20;
  background: var(--ui-bg-editor, #16181d);
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.hs-drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 9px 10px;
  border-bottom: 1px solid var(--hs-border);
  flex-shrink: 0;
}
.hs-drawer-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.hs-turn {
  border: 1px solid var(--hs-border);
  border-radius: 7px;
  padding: 7px 8px;
  background: var(--hs-surface);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.hs-turn.anchor { border-color: var(--hs-accent); }
.hs-turn-content {
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 11.5px;
  color: var(--hs-sub);
  margin: 0;
}
/* --- Tab 3: Metrics Pure-SVG Cockpit --- */
.hs-m-card {
  border: 1px solid var(--hs-border);
  border-radius: 8px;
  padding: 8px 9px;
  background: color-mix(in srgb, var(--hs-ink) 3%, transparent);
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.hs-m-title {
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.05em;
  text-transform: uppercase;
  color: var(--hs-muted);
}
.hs-m-kpi-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
}
.hs-m-kpi {
  border: 1px solid var(--hs-border);
  border-radius: 7px;
  padding: 7px 7px 6px;
  background: var(--hs-surface);
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.hs-m-kpi-val {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 15px;
  font-weight: 700;
  color: var(--hs-ink);
  line-height: 1.2;
}
.hs-m-kpi-sub {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10px;
  color: var(--hs-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.hs-m-ghost-track {
  height: 8px;
  border-radius: 999px;
  background: repeating-linear-gradient(
    -45deg,
    color-mix(in srgb, var(--hs-ink) 8%, transparent),
    color-mix(in srgb, var(--hs-ink) 8%, transparent) 4px,
    color-mix(in srgb, var(--hs-ink) 14%, transparent) 4px,
    color-mix(in srgb, var(--hs-ink) 14%, transparent) 8px
  );
  overflow: hidden;
  border: 1px solid color-mix(in srgb, var(--hs-border) 80%, transparent);
}
.hs-m-ghost-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--hs-accent);
  min-width: 3px;
}
.hs-m-svg {
  width: 100%;
  height: auto;
  display: block;
  overflow: visible;
}
.hs-m-tooltip {
  font-size: 11px;
  color: var(--hs-sub);
  padding: 5px 7px;
  border-radius: 6px;
  background: var(--hs-surface);
  border: 1px solid var(--hs-border);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.hs-m-mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.hs-m-warn-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  border: 1px solid color-mix(in srgb, var(--hs-warn) 60%, transparent);
  background: color-mix(in srgb, var(--hs-warn) 14%, transparent);
  color: var(--hs-warn);
}
.hs-m-depth-row {
  display: grid;
  grid-template-columns: 30px 1fr 26px;
  align-items: center;
  gap: 6px;
  font-size: 10.5px;
}
.hs-m-depth-track {
  height: 7px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--hs-ink) 10%, transparent);
  overflow: hidden;
}
.hs-m-depth-fill {
  height: 100%;
  border-radius: 999px;
}
.hs-m-seg-bar {
  height: 7px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--hs-ink) 12%, transparent);
  overflow: hidden;
  display: flex;
}
.hs-m-seg-user { background: var(--hs-accent); height: 100%; }
.hs-m-seg-agent { background: var(--hs-ok); height: 100%; }
.hs-m-seg-auto { background: var(--hs-warn); height: 100%; }
.hs-m-kv-grid {
  display: flex;
  align-items: center;
  gap: 10px;
}
.hs-m-ledger-wrap {
  max-height: 220px;
  overflow-y: auto;
  border-top: 1px solid var(--hs-border);
  padding-top: 6px;
}
.hs-m-ledger {
  width: 100%;
  border-collapse: collapse;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 10px;
}
.hs-m-ledger th {
  text-align: left;
  color: var(--hs-muted);
  font-weight: 600;
  padding: 3px 4px;
  border-bottom: 1px solid var(--hs-border);
}
.hs-m-ledger td {
  padding: 4px 4px;
  color: var(--hs-sub);
  border-bottom: 1px solid color-mix(in srgb, var(--hs-border) 50%, transparent);
  white-space: nowrap;
}
.hs-m-ledger tr.clickable { cursor: pointer; }
.hs-m-ledger tr.clickable:hover td {
  color: var(--hs-ink);
  background: var(--hs-surface);
}
.hs-float-pill {
  position: fixed;
  z-index: 9999;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 7px;
  border-radius: 999px;
  background: var(--ui-bg-editor, var(--card, #181c24));
  color: var(--ui-text-primary, var(--foreground, #f0f3f8));
  border: 1px solid var(--ui-accent, var(--accent, #5b9cf6));
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.48), 0 0 0 1px rgba(0, 0, 0, 0.25);
  backdrop-filter: blur(10px);
  font-size: 11.5px;
  font-family: inherit;
  white-space: nowrap;
}
.hs-float-pill button {
  appearance: none;
  border: 0;
  background: transparent;
  color: inherit;
  padding: 2px 7px;
  border-radius: 999px;
  cursor: pointer;
  font-size: 11.5px;
  font-weight: 500;
}
.hs-float-pill button:hover {
  background: color-mix(in srgb, var(--ui-accent, #5b9cf6) 28%, transparent);
}
`

function StyleTag() {
  return jsx('style', { children: CSS_TEXT })
}

/* ---------- Highlight-to-Pin Floating Pill (No Brittle DOM Scraping) ---------- */

function installSelectionPill(ctx) {
  if (typeof document === 'undefined' || typeof window === 'undefined') return () => {}

  let pillEl = null
  let currentText = ''
  let dragStartedInTranscript = false
  let downPos = null

  const removePill = () => {
    if (pillEl && pillEl.parentNode) {
      pillEl.parentNode.removeChild(pillEl)
    }
    pillEl = null
    currentText = ''
  }

  const isInsideTranscript = (node) => {
    const el = node && node.nodeType === 1 ? node : node?.parentElement
    if (!el || typeof el.closest !== 'function') return false
    if (
      el.closest(
        '.hs-root, .hs-float-pill, input, textarea, select, button, a, [contenteditable="true"], [role="dialog"], [role="menu"], [role="textbox"]'
      )
    ) {
      return false
    }
    return Boolean(el.closest('[data-chat-surface]'))
  }

  const pinSelection = async (category) => {
    const text = currentText.trim()
    removePill()
    if (!text) return
    const sessionId = getFocusedSessionId()
    if (!sessionId) {
      host?.notify?.({ kind: 'warning', message: 'Open a chat session to pin to Pinboard.' })
      return
    }
    try {
      const api = getApi()
      // Save the complete highlighted text (server enforces max_tokens cleanly) so
      // long pins expand verbatim via Show more / Show less without silent 480-char clipping.
      await api.addPin({
        session_id: sessionId,
        text,
        snippet: text.slice(0, 240),
        category,
        source: 'user'
      })
      notifySubscribers(EVENT_PINBOARD, { session_id: sessionId, action: 'pin' })
      host?.notify?.({ kind: 'info', message: 'Pinned selection to Scribe Pinboard.' })
    } catch (err) {
      host?.notifyError?.(err, unwrapApiError(err))
    }
  }

  const copySelection = async () => {
    const text = currentText.trim()
    removePill()
    if (!text) return
    try {
      if (typeof ctx.os?.writeClipboard === 'function') {
        await ctx.os.writeClipboard(text)
      } else if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text)
      } else {
        throw new Error('Clipboard API unavailable')
      }
      host?.notify?.({ kind: 'info', message: 'Copied to clipboard.' })
    } catch (err) {
      host?.notifyError?.(err, unwrapApiError(err))
    }
  }

  const showPill = (mousePos, rect, text) => {
    removePill()
    currentText = text
    const el = document.createElement('div')
    el.className = 'hs-float-pill'
    // Ensure solid opaque backing even if the Scribe pane itself is currently closed/unmounted.
    el.style.backgroundColor = 'var(--ui-bg-editor, var(--card, #181c24))'
    el.style.color = 'var(--ui-text-primary, var(--foreground, #f0f3f8))'

    const btnCopy = document.createElement('button')
    btnCopy.type = 'button'
    btnCopy.textContent = 'Copy'
    btnCopy.title = 'Copy selected text to clipboard'
    btnCopy.addEventListener('mousedown', e => e.preventDefault())
    btnCopy.addEventListener('click', () => void copySelection())

    const btnPin = document.createElement('button')
    btnPin.type = 'button'
    btnPin.textContent = '📌 Pin'
    btnPin.title = 'Pin selection to Scribe Pinboard'
    btnPin.addEventListener('mousedown', e => e.preventDefault())
    btnPin.addEventListener('click', () => void pinSelection('note'))

    const btnConstraint = document.createElement('button')
    btnConstraint.type = 'button'
    btnConstraint.textContent = 'Constraint'
    btnConstraint.title = 'Pin as a high-priority constraint'
    btnConstraint.addEventListener('mousedown', e => e.preventDefault())
    btnConstraint.addEventListener('click', () => void pinSelection('constraint'))

    el.appendChild(btnCopy)
    el.appendChild(btnPin)
    el.appendChild(btnConstraint)

    // Append off-screen first to measure exact pill width/height, then anchor cleanly to mouse release point.
    el.style.visibility = 'hidden'
    el.style.top = '0px'
    el.style.left = '0px'
    document.body.appendChild(el)
    const measured = el.getBoundingClientRect()
    const pos = computePillPosition(
      mousePos,
      rect,
      { width: window.innerWidth, height: window.innerHeight },
      { width: measured.width || 256, height: measured.height || 34 }
    )
    el.style.top = `${pos.top}px`
    el.style.left = `${pos.left}px`
    el.style.visibility = 'visible'
    pillEl = el
  }

  const checkSelection = (mousePos, targetNode) => {
    if (!dragStartedInTranscript) {
      removePill()
      return
    }
    if (!isInsideTranscript(targetNode)) {
      removePill()
      return
    }
    const sel = window.getSelection?.()
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      removePill()
      return
    }
    const text = String(sel.toString() || '').trim()
    if (text.length < 6) {
      removePill()
      return
    }
    if (!isInsideTranscript(sel.anchorNode) || !isInsideTranscript(sel.focusNode)) {
      removePill()
      return
    }
    const range = sel.getRangeAt(0)
    const rect = range.getBoundingClientRect()
    if (!rect || (rect.width === 0 && rect.height === 0)) {
      removePill()
      return
    }
    showPill(mousePos, rect, text)
  }

  const onMouseDown = (ev) => {
    if (pillEl && ev.target && pillEl.contains(ev.target)) return
    removePill()
    if (ev.button !== 0) {
      dragStartedInTranscript = false
      downPos = null
      return
    }
    dragStartedInTranscript = isInsideTranscript(ev.target)
    downPos = dragStartedInTranscript ? { x: ev.clientX, y: ev.clientY } : null
  }

  const onMouseUp = (ev) => {
    if (pillEl && ev.target && pillEl.contains(ev.target)) return
    const startedHere = dragStartedInTranscript
    const startPt = downPos
    dragStartedInTranscript = false
    downPos = null
    if (!startedHere || ev.button !== 0) {
      removePill()
      return
    }
    // Require either a real mouse drag (> 3px) or multi-click (double/triple-click word/line select)
    // so a plain single click never respawns a pill for a stale selection.
    const moved =
      startPt &&
      Math.hypot((ev.clientX || 0) - startPt.x, (ev.clientY || 0) - startPt.y) > 3
    const isMultiClick = Number(ev.detail || 0) >= 2
    if (!moved && !isMultiClick) {
      removePill()
      return
    }
    const mousePos = { x: ev?.clientX, y: ev?.clientY }
    const targetNode = ev?.target
    ctx.setTimeout(() => {
      dragStartedInTranscript = true
      checkSelection(mousePos, targetNode)
      dragStartedInTranscript = false
    }, 10)
  }

  const onKeyDown = (ev) => {
    if (ev.key === 'Escape') {
      dragStartedInTranscript = false
      removePill()
    }
  }

  const onScroll = () => {
    if (pillEl) removePill()
  }

  // Pointer/mouse selection triggers the floating pill; touch and keyboard users
  // can add pins directly via the Pinboard composer or Verbatim Turn Drawer.
  const d1 = ctx.addEventListener(document, 'mouseup', onMouseUp)
  const d2 = ctx.addEventListener(document, 'mousedown', onMouseDown)
  const d3 = ctx.addEventListener(document, 'keydown', onKeyDown)
  const d4 = ctx.addEventListener(document, 'scroll', onScroll, true)
  return () => {
    removePill()
    d1()
    d2()
    d3()
    d4()
  }
}

/* ---------- Verbatim Turn Drawer Component ---------- */

const DRAWER_FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'

export function VerbatimTurnDrawer({ drawer, onClose, onLoadMore, onQuickPin }) {
  const [expandedMap, setExpandedMap] = useState({})
  const drawerRef = useRef(null)
  const closeBtnRef = useRef(null)
  const prevFocusRef = useRef(null)
  const wasOpenRef = useRef(false)
  const isOpen = Boolean(drawer)

  useEffect(() => {
    if (isOpen && !wasOpenRef.current) {
      prevFocusRef.current = typeof document !== 'undefined' ? document.activeElement : null
      if (closeBtnRef.current && typeof closeBtnRef.current.focus === 'function') {
        closeBtnRef.current.focus()
      }
    } else if (!isOpen && wasOpenRef.current) {
      const prev = prevFocusRef.current
      prevFocusRef.current = null
      if (prev && typeof prev.focus === 'function' && prev.isConnected !== false) {
        try {
          prev.focus()
        } catch {
          // Ignore focus restoration errors on detached elements
        }
      }
    }
    wasOpenRef.current = isOpen
  }, [isOpen])

  useEffect(() => {
    if (!isOpen || typeof document === 'undefined') return
    const onKeyDown = (ev) => {
      if (ev.key === 'Escape') {
        ev.preventDefault()
        ev.stopPropagation()
        if (typeof onClose === 'function') onClose()
        return
      }
      if (ev.key === 'Tab' && drawerRef.current) {
        const focusables = Array.from(
          drawerRef.current.querySelectorAll(DRAWER_FOCUSABLE_SELECTOR)
        )
        if (!focusables.length) return
        const first = focusables[0]
        const last = focusables[focusables.length - 1]
        if (ev.shiftKey && document.activeElement === first) {
          ev.preventDefault()
          last.focus()
        } else if (!ev.shiftKey && document.activeElement === last) {
          ev.preventDefault()
          first.focus()
        }
      }
    }
    document.addEventListener('keydown', onKeyDown, true)
    return () => document.removeEventListener('keydown', onKeyDown, true)
  }, [isOpen, onClose])

  if (!drawer) return null
  const turns = Array.isArray(drawer.turns) ? drawer.turns : []
  const canPaginate =
    drawer.canLoadMore !== false &&
    (drawer.kind === 'node' || drawer.nodeId != null || drawer.kind == null)
  const hasMore =
    canPaginate && Number(drawer.total || 0) > turns.length && typeof onLoadMore === 'function'

  const toggleTurn = (key) => {
    setExpandedMap(prev => ({ ...prev, [key]: !prev[key] }))
  }

  return jsxs('div', {
    ref: drawerRef,
    className: 'hs-drawer',
    role: 'dialog',
    'aria-modal': 'true',
    'aria-label': 'Verbatim source turns',
    children: [
      jsxs('div', {
        className: 'hs-drawer-head',
        children: [
          jsxs('div', {
            children: [
              jsx('div', { className: 'hs-note-headline', children: drawer.title || 'Source Turns' }),
              jsx('div', {
                className: 'hs-meta',
                children: drawer.loading
                  ? 'Loading verbatim turns…'
                  : `${turns.length}${drawer.total ? ` of ${drawer.total}` : ''} turn${turns.length === 1 ? '' : 's'}`
              })
            ]
          }),
          jsx('button', {
            ref: closeBtnRef,
            type: 'button',
            className: 'hs-btn',
            onClick: onClose,
            children: 'Close'
          })
        ]
      }),
      jsxs('div', {
        className: 'hs-drawer-body',
        children: [
          drawer.error ? jsx('div', { className: 'hs-error', children: drawer.error }) : null,
          !drawer.loading && !drawer.error && turns.length === 0
            ? jsx('div', { className: 'hs-empty', children: 'No source turns linked to this item.' })
            : null,
          ...turns.map((turn, idx) => {
            const key = `${turn.store_id ?? turn.msg_id ?? idx}`
            const content = String(turn.content || '')
            const isLong = content.length > 520
            const isExpanded = !!expandedMap[key]
            const shown = isLong && !isExpanded ? `${content.slice(0, 520)}…` : content
            const tsLabel = formatShortTime(turn.event_time_iso)
            const toolNames = Array.isArray(turn.tool_calls)
              ? turn.tool_calls
                  .map(tc => tc?.function?.name || tc?.name || '')
                  .filter(Boolean)
              : []
            return jsxs(
              'div',
              {
                className: `hs-turn${turn.is_anchor ? ' anchor' : ''}`,
                children: [
                  jsxs('div', {
                    className: 'hs-row-between',
                    children: [
                      jsxs('div', {
                        className: 'hs-row',
                        children: [
                          jsx('span', { className: 'hs-badge', children: turn.role || 'message' }),
                          turn.tool_name ? jsx('span', { className: 'hs-badge', children: turn.tool_name }) : null,
                          toolNames.length
                            ? jsx('span', { className: 'hs-meta', children: `tools: ${toolNames.join(', ')}` })
                            : null,
                          tsLabel ? jsx('span', { className: 'hs-meta', children: tsLabel }) : null
                        ]
                      }),
                      content.trim().length > 0 && typeof onQuickPin === 'function'
                        ? jsx('button', {
                            type: 'button',
                            className: 'hs-icon-btn',
                            onClick: () => onQuickPin(turn),
                            title: 'Pin excerpt from this turn to Pinboard',
                            children: 'Pin'
                          })
                        : null
                    ]
                  }),
                  shown
                    ? jsx('pre', { className: 'hs-turn-content', children: shown })
                    : jsx('span', { className: 'hs-meta', children: '(tool invocation / empty text)' }),
                  isLong
                    ? jsx('button', {
                        type: 'button',
                        className: 'hs-icon-btn',
                        style: { alignSelf: 'flex-start' },
                        onClick: () => toggleTurn(key),
                        children: isExpanded ? 'Show less' : `Show full (${content.length} chars)`
                      })
                    : null
                ]
              },
              key
            )
          }),
          hasMore && !drawer.loading
            ? jsx('button', {
                type: 'button',
                className: 'hs-btn',
                onClick: onLoadMore,
                children: `Load more turns (${drawer.total - turns.length} remaining)`
              })
            : null
        ]
      })
    ]
  })
}

function renderInlineNodes(line, keyPrefix) {
  const tokens = parseInlineTokens(line)
  return tokens.map((tok, idx) => {
    const k = `${keyPrefix}-${idx}`
    if (tok.type === 'code') {
      return jsx('code', { className: 'hs-md-code', children: tok.value }, k)
    }
    if (tok.type === 'bold') {
      return jsx('strong', { children: tok.value }, k)
    }
    return tok.value
  })
}

export function MarkdownSummary({ text }) {
  const blocks = useMemo(() => parseSummaryMarkdown(text), [text])
  if (!blocks.length) return null
  return jsx('div', {
    className: 'hs-summary-md',
    children: blocks.map((blk, i) => {
      if (blk.type === 'heading') {
        return jsx('h4', { className: 'hs-md-h', children: renderInlineNodes(blk.text, `h${i}`) }, `b-${i}`)
      }
      if (blk.type === 'list') {
        const tag = blk.ordered ? 'ol' : 'ul'
        return jsx(
          tag,
          {
            className: 'hs-md-list',
            children: blk.items.map((item, j) =>
              jsx('li', { children: renderInlineNodes(item, `l${i}-${j}`) }, `li-${j}`)
            )
          },
          `b-${i}`
        )
      }
      return jsx('p', { className: 'hs-md-p', children: renderInlineNodes(blk.text, `p${i}`) }, `b-${i}`)
    })
  })
}

/* ---------- Tab 1: Pinboard ---------- */

const PIN_PREVIEW_CHARS = 220

export function PinboardTab({
  sessionId,
  data,
  loading,
  error,
  api,
  onReload,
  onOpenPinSource
}) {
  const [categoryFilter, setCategoryFilter] = useState('all')
  const [draftText, setDraftText] = useState('')
  const [draftCategory, setDraftCategory] = useState('constraint')
  const [saving, setSaving] = useState(false)
  const [actionError, setActionError] = useState('')
  const [editingId, setEditingId] = useState(null)
  const [editText, setEditText] = useState('')
  const [editCategory, setEditCategory] = useState('note')
  const [expandedPins, setExpandedPins] = useState({})
  const [showChecked, setShowChecked] = useState(false)

  const togglePinExpand = (pinId) => {
    setExpandedPins(prev => ({ ...prev, [pinId]: !prev[pinId] }))
  }

  const { activeItems: items, checkedItems } = useMemo(
    () => partitionPinboardItems(data, categoryFilter),
    [data, categoryFilter]
  )

  const estTokens = Number(data?.est_tokens || 0)
  const maxTokens = Number(data?.max_tokens || 1500)
  const totalChecked = Number(data?.checked_count ?? checkedItems.length)
  const pct = computeBudgetPercent(estTokens, maxTokens)
  const tone = budgetTone(pct)
  const syncMode = data?.sync_mode || 'header_plus_tail_delta'

  const handleAdd = async (ev) => {
    ev.preventDefault()
    const cleaned = draftText.trim()
    if (!cleaned || !sessionId || saving) return
    setSaving(true)
    setActionError('')
    try {
      await api.addPin({
        session_id: sessionId,
        text: cleaned,
        category: draftCategory,
        source: 'user'
      })
      setDraftText('')
      await onReload()
    } catch (err) {
      setActionError(unwrapApiError(err))
    } finally {
      setSaving(false)
    }
  }

  const startEdit = (item) => {
    setEditingId(item.pin_id)
    setEditText(item.text)
    setEditCategory(item.category || 'note')
    setActionError('')
  }

  const handleSaveEdit = async (pinId) => {
    const cleaned = editText.trim()
    if (!cleaned || saving) return
    setSaving(true)
    setActionError('')
    try {
      await api.updatePin(pinId, { text: cleaned, category: editCategory })
      setEditingId(null)
      await onReload()
    } catch (err) {
      setActionError(unwrapApiError(err))
    } finally {
      setSaving(false)
    }
  }

  const handleCheck = async (pinId) => {
    if (saving) return
    setSaving(true)
    setActionError('')
    try {
      await api.checkPin(pinId)
      if (editingId === pinId) setEditingId(null)
      await onReload()
    } catch (err) {
      setActionError(unwrapApiError(err))
    } finally {
      setSaving(false)
    }
  }

  const handleUncheck = async (pinId) => {
    if (saving) return
    setSaving(true)
    setActionError('')
    try {
      await api.uncheckPin(pinId)
      await onReload()
    } catch (err) {
      setActionError(unwrapApiError(err))
    } finally {
      setSaving(false)
    }
  }

  const handleClearChecked = async () => {
    if (saving || !sessionId) return
    setSaving(true)
    setActionError('')
    try {
      await api.clearChecked(sessionId)
      await onReload()
    } catch (err) {
      setActionError(unwrapApiError(err))
    } finally {
      setSaving(false)
    }
  }

  const handleUnpin = async (pinId) => {
    if (saving) return
    setSaving(true)
    setActionError('')
    try {
      await api.deletePin(pinId)
      if (editingId === pinId) setEditingId(null)
      await onReload()
    } catch (err) {
      setActionError(unwrapApiError(err))
    } finally {
      setSaving(false)
    }
  }

  const handleSyncModeChange = async (ev) => {
    const nextMode = ev.target.value
    setActionError('')
    try {
      await api.setSyncMode(nextMode)
      await onReload()
    } catch (err) {
      setActionError(unwrapApiError(err))
    }
  }

  const renderPinCard = (item, isChecked) => {
    const isEditing = !isChecked && editingId === item.pin_id
    const hasSource =
      item.source_msg_id !== null && item.source_msg_id !== undefined
        ? true
        : Boolean(item.source_message_uid || item.source_node_id)
    const srcLabel = SOURCE_LABELS[item.source] || item.source || 'You'
    const attribution = isChecked ? formatCheckedAttribution(item) : ''
    const { isLongPin, displayText } = formatPinDisplayText(
      item.text,
      !!expandedPins[item.pin_id],
      PIN_PREVIEW_CHARS
    )
    const isExpanded = !!expandedPins[item.pin_id]

    return jsx(
      'div',
      {
        className: `hs-card${isChecked ? ' checked' : ''}`,
        children: jsxs('div', {
          className: 'hs-pin-layout',
          children: [
            jsx('label', {
              className: 'hs-checkbox-hit',
              title: isChecked ? 'Restore pin to active Pinboard' : 'Check off pin (move to Checked archive)',
              children: jsx('input', {
                type: 'checkbox',
                className: 'hs-checkbox',
                checked: isChecked,
                disabled: saving,
                onChange: () => void (isChecked ? handleUncheck(item.pin_id) : handleCheck(item.pin_id)),
                'aria-label': isChecked ? 'Uncheck pin' : 'Check off pin'
              })
            }),
            jsxs('div', {
              className: 'hs-pin-main',
              children: [
                jsxs('div', {
                  className: 'hs-row-between',
                  children: [
                    jsxs('div', {
                      className: 'hs-row',
                      children: [
                        jsx('span', { className: `hs-badge src-${item.source || 'user'}`, children: srcLabel }),
                        jsx('span', { className: 'hs-badge', children: formatCategoryLabel(item.category) }),
                        jsx('span', { className: 'hs-meta', children: `${item.est_tokens || 0} tok` })
                      ]
                    }),
                    jsxs('div', {
                      className: 'hs-actions',
                      children: [
                        hasSource
                          ? jsx('button', {
                              type: 'button',
                              className: 'hs-icon-btn',
                              onClick: () => onOpenPinSource(item),
                              title: 'View source turn in Verbatim Turn Drawer',
                              children: 'Source ↗'
                            })
                          : null,
                        !isChecked && !isEditing
                          ? jsx('button', {
                              type: 'button',
                              className: 'hs-icon-btn',
                              onClick: () => startEdit(item),
                              children: 'Edit'
                            })
                          : null,
                        jsx('button', {
                          type: 'button',
                          className: 'hs-icon-btn',
                          disabled: saving,
                          onClick: () => void handleUnpin(item.pin_id),
                          title: 'Delete pin permanently',
                          'aria-label': 'Delete pin permanently',
                          children: '×'
                        })
                      ]
                    })
                  ]
                }),
                isEditing
                  ? jsxs('div', {
                      style: { display: 'flex', flexDirection: 'column', gap: '6px' },
                      children: [
                        jsx('textarea', {
                          className: 'hs-textarea',
                          rows: 3,
                          placeholder: 'Edit pin text…',
                          'aria-label': 'Edit pin text',
                          value: editText,
                          onChange: e => setEditText(e.target.value)
                        }),
                        jsxs('div', {
                          className: 'hs-row-between',
                          children: [
                            jsx('select', {
                              className: 'hs-select',
                              'aria-label': 'Edit pin category',
                              value: editCategory,
                              onChange: e => setEditCategory(e.target.value),
                              children: PIN_CATEGORIES.map(cat =>
                                jsx('option', { value: cat.id, children: cat.label }, cat.id)
                              )
                            }),
                            jsxs('div', {
                              className: 'hs-row',
                              children: [
                                jsx('button', {
                                  type: 'button',
                                  className: 'hs-btn',
                                  onClick: () => setEditingId(null),
                                  children: 'Cancel'
                                }),
                                jsx('button', {
                                  type: 'button',
                                  className: 'hs-btn primary',
                                  disabled: saving || !editText.trim(),
                                  onClick: () => void handleSaveEdit(item.pin_id),
                                  children: 'Save'
                                })
                              ]
                            })
                          ]
                        })
                      ]
                    })
                  : jsxs('div', {
                      style: { display: 'flex', flexDirection: 'column', gap: '4px' },
                      children: [
                        jsx('div', {
                          className: `hs-card-text${isChecked ? ' checked' : ''}`,
                          children: displayText
                        }),
                        isLongPin
                          ? jsx('button', {
                              type: 'button',
                              className: 'hs-link-btn',
                              onClick: () => togglePinExpand(item.pin_id),
                              children: isExpanded ? 'Show less' : 'Show more'
                            })
                          : null,
                        attribution
                          ? jsx('div', { className: 'hs-agent-reason', children: attribution })
                          : null
                      ]
                    })
              ]
            })
          ]
        })
      },
      item.pin_id
    )
  }

  return jsxs('div', {
    className: 'hs-body',
    children: [
      jsxs('div', {
        className: 'hs-meter-box',
        children: [
          jsxs('div', {
            className: 'hs-meter-row',
            children: [
              jsx('span', {
                className: 'hs-meta',
                children: `Budget: ${estTokens} / ${maxTokens} tok (${pct}%)`
              }),
              jsxs('label', {
                className: 'hs-row',
                children: [
                  jsx('span', { className: 'hs-meta', children: 'Sync:' }),
                  jsx('select', {
                    className: 'hs-select',
                    value: syncMode,
                    onChange: handleSyncModeChange,
                    'aria-label': 'Pinboard sync mode',
                    children: SYNC_MODES.map(m =>
                      jsx('option', { value: m.id, children: m.label }, m.id)
                    )
                  })
                ]
              })
            ]
          }),
          jsx('div', {
            className: 'hs-bar',
            children: jsx('div', {
              className: `hs-bar-fill ${tone}`,
              style: { width: `${pct}%` }
            })
          })
        ]
      }),
      jsx('div', {
        className: 'hs-pills',
        children: CATEGORIES.map(cat =>
          jsx(
            'button',
            {
              type: 'button',
              className: `hs-pill${categoryFilter === cat.id ? ' active' : ''}`,
              onClick: () => setCategoryFilter(cat.id),
              children: cat.label
            },
            cat.id
          )
        )
      }),
      jsxs('form', {
        className: 'hs-form',
        onSubmit: handleAdd,
        children: [
          jsx('textarea', {
            className: 'hs-textarea',
            rows: 2,
            placeholder: 'Pin a constraint, decision, or spec (or highlight text in chat)…',
            'aria-label': 'New pin text',
            value: draftText,
            onChange: e => setDraftText(e.target.value)
          }),
          jsxs('div', {
            className: 'hs-row-between',
            children: [
              jsx('select', {
                className: 'hs-select',
                value: draftCategory,
                onChange: e => setDraftCategory(e.target.value),
                'aria-label': 'Pin category',
                children: PIN_CATEGORIES.map(cat =>
                  jsx('option', { value: cat.id, children: cat.label }, cat.id)
                )
              }),
              jsx('button', {
                type: 'submit',
                className: 'hs-btn primary',
                disabled: saving || !draftText.trim() || !sessionId,
                children: saving ? 'Saving…' : '+ Pin'
              })
            ]
          })
        ]
      }),
      error ? jsx('div', { className: 'hs-error', children: error }) : null,
      actionError ? jsx('div', { className: 'hs-error', children: actionError }) : null,
      loading && !data
        ? jsx('div', { className: 'hs-empty', children: 'Loading Pinboard…' })
        : items.length === 0
          ? jsx('div', {
              className: 'hs-empty',
              children:
                categoryFilter === 'all'
                  ? totalChecked > 0
                    ? 'All pins checked off. Expand Checked below or add a new pin above.'
                    : 'No pins yet. Add one above, highlight text in chat, or promote a chunk from Session Notes.'
                  : `No active pins in "${formatCategoryLabel(categoryFilter)}".`
            })
          : jsx('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '8px' },
              children: items.map(item => renderPinCard(item, false))
            }),
      checkedItems.length > 0 || totalChecked > 0
        ? jsxs('div', {
            className: 'hs-checked-section',
            children: [
              jsxs('div', {
                className: 'hs-row-between',
                children: [
                  jsx('button', {
                    type: 'button',
                    className: 'hs-checked-toggle',
                    onClick: () => setShowChecked(prev => !prev),
                    'aria-expanded': showChecked,
                    children: `${showChecked ? '▾' : '▸'} Checked (${checkedItems.length})`
                  }),
                  totalChecked > 0
                    ? jsx('button', {
                        type: 'button',
                        className: 'hs-icon-btn',
                        disabled: saving,
                        onClick: () => void handleClearChecked(),
                        title: 'Permanently clear all checked items for this session',
                        children: 'Clear checked'
                      })
                    : null
                ]
              }),
              showChecked
                ? checkedItems.length === 0
                  ? jsx('div', {
                      className: 'hs-meta',
                      children: `No checked pins in "${formatCategoryLabel(categoryFilter)}".`
                    })
                  : jsx('div', {
                      style: { display: 'flex', flexDirection: 'column', gap: '6px' },
                      children: checkedItems.map(item => renderPinCard(item, true))
                    })
                : null
            ]
          })
        : null
    ]
  })
}

/* ---------- Tab 2: Session Notes ("Class Notes" — Read-Only LCM-X) ---------- */

export function SessionNotesTab({
  data,
  loading,
  error,
  onPromote,
  onOpenNodeTurns,
  focusNodeId = null,
  focusNodeSeq = 0
}) {
  const [viewMode, setViewMode] = useState('tree')
  const [depthFilter, setDepthFilter] = useState('all')
  const [searchQuery, setSearchQuery] = useState('')
  const [expandedIds, setExpandedIds] = useState({})
  const [expandedChildrenIds, setExpandedChildrenIds] = useState({})
  const [promotingId, setPromotingId] = useState(null)
  const [highlightedNodeId, setHighlightedNodeId] = useState(null)
  const cardRefs = useRef({})

  const allNotes = Array.isArray(data?.notes) ? data.notes : []
  const hasRollups = useMemo(() => allNotes.some(n => Number(n.depth || 0) > 0), [allNotes])
  const { frontierNotes, childrenByParentId } = useMemo(
    () => buildNotesDagTree(allNotes),
    [allNotes]
  )

  useEffect(() => {
    if (focusNodeId == null || !focusNodeSeq) return
    const targetId = Number(focusNodeId)
    setSearchQuery('')
    setExpandedIds(prev => ({ ...prev, [targetId]: true }))
    // Expand any parent rollups containing targetId so the card is visible in Tree view.
    const parentsToOpen = {}
    for (const [parentId, kids] of childrenByParentId.entries()) {
      if (kids.some(k => Number(k.node_id) === targetId)) {
        parentsToOpen[parentId] = true
      }
    }
    if (Object.keys(parentsToOpen).length > 0) {
      setExpandedChildrenIds(prev => ({ ...prev, ...parentsToOpen }))
    }
    setHighlightedNodeId(targetId)
    const timer = setTimeout(() => {
      const el = cardRefs.current[targetId]
      if (el && typeof el.scrollIntoView === 'function') {
        try {
          el.scrollIntoView({ behavior: 'smooth', block: 'center' })
        } catch {
          el.scrollIntoView()
        }
      }
    }, 40)
    const clearTimer = setTimeout(() => setHighlightedNodeId(null), 2400)
    return () => {
      clearTimeout(timer)
      clearTimeout(clearTimer)
    }
  }, [focusNodeId, focusNodeSeq, childrenByParentId])
  const { visibleFrontier, autoExpandParentIds } = useMemo(
    () => filterNotesTreeByQuery(frontierNotes, childrenByParentId, searchQuery),
    [frontierNotes, childrenByParentId, searchQuery]
  )
  const visibleFlatNotes = useMemo(() => {
    const byDepth = filterNotesByDepth(allNotes, depthFilter)
    if (!searchQuery.trim()) return byDepth
    return byDepth.filter(n => noteMatchesQuery(n, searchQuery))
  }, [allNotes, depthFilter, searchQuery])

  const effectiveView = hasRollups ? viewMode : 'flat'
  const topLevelNotes = effectiveView === 'tree' ? visibleFrontier : visibleFlatNotes

  const toggleNote = (nodeId) => {
    setExpandedIds(prev => ({ ...prev, [nodeId]: !prev[nodeId] }))
  }

  const toggleChildren = (nodeId) => {
    setExpandedChildrenIds(prev => ({ ...prev, [nodeId]: !prev[nodeId] }))
  }

  const handlePromote = async (note) => {
    if (promotingId !== null) return
    setPromotingId(note.node_id)
    try {
      await onPromote(note)
    } finally {
      setPromotingId(null)
    }
  }

  let emptyMessage = 'No LCM-X summary chunks yet — summaries appear here automatically once compaction runs.'
  if (data && data.available === false) {
    emptyMessage = 'LCM-X database (lcm.db) is not available yet for this backend.'
  } else if (data?.empty_reason === 'no_session_selected') {
    emptyMessage = 'Select or start a chat session to view its LCM-X Session Notes.'
  } else if (allNotes.length > 0 && searchQuery.trim()) {
    emptyMessage = `No session notes matching "${searchQuery.trim()}".`
  }

  const renderNoteCard = (note, { showChildDisclosure = false, visited = new Set() } = {}) => {
    const expanded = !!expandedIds[note.node_id]
    const depth = Number(note.depth || 0)
    const modelBadge = normalizeModelBadge(note.model)
    const timeLabel = formatTimeRange(note.event_time_start_iso, note.event_time_end_iso)
    const tokText = `${formatCompactTokens(note.token_count)} tok ← ${formatCompactTokens(note.source_token_count)}`
    const summaryBody = stripExpandHintParagraph(note.summary || '', note.expand_hint)
    const rawChildren = showChildDisclosure ? childrenByParentId.get(note.node_id) || [] : []
    const childNotes = rawChildren.filter(c => !visited.has(c.node_id))
    const childrenOpen =
      childNotes.length > 0 &&
      (Boolean(expandedChildrenIds[note.node_id]) || autoExpandParentIds.has(note.node_id))
    const nextVisited = new Set(visited)
    nextVisited.add(note.node_id)

    return jsxs(
      'div',
      {
        ref: el => {
          if (el) cardRefs.current[note.node_id] = el
          else delete cardRefs.current[note.node_id]
        },
        className: `hs-card${highlightedNodeId === Number(note.node_id) ? ' jump-highlight' : ''}`,
        children: [
          jsxs('button', {
            type: 'button',
            className: 'hs-note-head',
            onClick: () => toggleNote(note.node_id),
            'aria-expanded': expanded,
            children: [
              jsxs('div', {
                className: 'hs-row',
                children: [
                  jsx('span', {
                    className: `hs-badge${depth > 0 ? ' depth-rollup' : ''}`,
                    children: `Depth ${depth}`
                  }),
                  jsx('span', { className: 'hs-meta', children: tokText }),
                  note.source_count
                    ? jsx('span', { className: 'hs-meta', children: `· ${note.source_count} msgs` })
                    : null,
                  timeLabel ? jsx('span', { className: 'hs-meta', children: `· ${timeLabel}` }) : null,
                  // Cleanly omit model badge when null/blank!
                  modelBadge ? jsx('span', { className: 'hs-badge', children: modelBadge }) : null
                ]
              }),
              jsx('div', {
                className: 'hs-note-headline',
                children: `${expanded ? '▾ ' : '▸ '}${note.headline || 'Session summary'}`
              })
            ]
          }),
          expanded
            ? jsxs('div', {
                className: 'hs-note-body',
                children: [
                  jsx(MarkdownSummary, { text: summaryBody }),
                  note.expand_hint
                    ? jsx('div', {
                        className: 'hs-hint',
                        children: `Omitted details: ${note.expand_hint}`
                      })
                    : null,
                  jsxs('div', {
                    className: 'hs-row',
                    children: [
                      jsx('button', {
                        type: 'button',
                        className: 'hs-btn primary',
                        disabled: promotingId === note.node_id,
                        onClick: () => void handlePromote(note),
                        children:
                          promotingId === note.node_id ? 'Promoting…' : 'Promote to Pinboard'
                      }),
                      jsx('button', {
                        type: 'button',
                        className: 'hs-btn',
                        onClick: () => onOpenNodeTurns(note),
                        children: 'View Source Turns ↗'
                      })
                    ]
                  })
                ]
              })
            : null,
          childNotes.length > 0
            ? jsxs('div', {
                style: { display: 'flex', flexDirection: 'column', gap: '4px' },
                children: [
                  jsx('button', {
                    type: 'button',
                    className: 'hs-child-toggle',
                    onClick: () => toggleChildren(note.node_id),
                    'aria-expanded': childrenOpen,
                    children: `${childrenOpen ? '▾' : '▸'} ${childNotes.length} child note${childNotes.length === 1 ? '' : 's'}`
                  }),
                  childrenOpen
                    ? jsx('div', {
                        className: 'hs-child-branch',
                        children: childNotes.map(child =>
                          renderNoteCard(child, {
                            showChildDisclosure: true,
                            visited: nextVisited
                          })
                        )
                      })
                    : null
                ]
              })
            : null
        ]
      },
      String(note.node_id)
    )
  }

  return jsxs('div', {
    className: 'hs-body',
    children: [
      allNotes.length > 0
        ? jsxs('div', {
            style: { display: 'flex', flexDirection: 'column', gap: '6px' },
            children: [
              hasRollups
                ? jsxs('div', {
                    className: 'hs-row-between',
                    children: [
                      jsxs('div', {
                        className: 'hs-pills',
                        children: [
                          jsx('button', {
                            type: 'button',
                            className: `hs-pill${viewMode === 'tree' ? ' active' : ''}`,
                            onClick: () => setViewMode('tree'),
                            children: `Tree (${frontierNotes.length})`
                          }),
                          jsx('button', {
                            type: 'button',
                            className: `hs-pill${viewMode === 'flat' ? ' active' : ''}`,
                            onClick: () => setViewMode('flat'),
                            children: `Flat (${allNotes.length})`
                          })
                        ]
                      }),
                      viewMode === 'flat'
                        ? jsxs('div', {
                            className: 'hs-pills',
                            children: [
                              jsx('button', {
                                type: 'button',
                                className: `hs-pill${depthFilter === 'all' ? ' active' : ''}`,
                                onClick: () => setDepthFilter('all'),
                                children: 'All'
                              }),
                              jsx('button', {
                                type: 'button',
                                className: `hs-pill${depthFilter === 'leaf' ? ' active' : ''}`,
                                onClick: () => setDepthFilter('leaf'),
                                children: 'Depth 0'
                              }),
                              jsx('button', {
                                type: 'button',
                                className: `hs-pill${depthFilter === 'rollup' ? ' active' : ''}`,
                                onClick: () => setDepthFilter('rollup'),
                                children: 'Rollups'
                              })
                            ]
                          })
                        : null
                    ]
                  })
                : null,
              jsxs('div', {
                className: 'hs-search-wrap',
                children: [
                  jsx('input', {
                    type: 'text',
                    className: 'hs-search-input',
                    placeholder: 'Search session notes…',
                    'aria-label': 'Search session notes',
                    value: searchQuery,
                    onChange: e => setSearchQuery(e.target.value)
                  }),
                  searchQuery
                    ? jsx('button', {
                        type: 'button',
                        className: 'hs-search-clear',
                        onClick: () => setSearchQuery(''),
                        'aria-label': 'Clear search',
                        children: '×'
                      })
                    : null
                ]
              })
            ]
          })
        : null,
      error ? jsx('div', { className: 'hs-error', children: error }) : null,
      loading && !data
        ? jsx('div', { className: 'hs-empty', children: 'Loading LCM-X Session Notes…' })
        : topLevelNotes.length === 0
          ? jsx('div', { className: 'hs-empty', children: emptyMessage })
          : jsx('div', {
              style: { display: 'flex', flexDirection: 'column', gap: '8px' },
              children: topLevelNotes.map(note =>
                renderNoteCard(note, { showChildDisclosure: effectiveView === 'tree' })
              )
            })
    ]
  })
}

/* ---------- Tab 3: Metrics (Pure-SVG Telemetry Cockpit) ---------- */

function copyTextToClipboard(text) {
  if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    return navigator.clipboard.writeText(text).then(() => true).catch(() => false)
  }
  return Promise.resolve(false)
}

export function MetricsTab({
  data,
  loading,
  error,
  api,
  onReload,
  onJumpToNote
}) {
  const [pulseMetric, setPulseMetric] = useState('ratio')
  const [hoveredIdx, setHoveredIdx] = useState(null)
  const [showLedger, setShowLedger] = useState(false)
  const [copyFeedback, setCopyFeedback] = useState('')
  const [savingMode, setSavingMode] = useState(false)

  const lcm = data?.lcm || null
  const pb = data?.pinboard || null
  const sync = data?.sync || null
  const series = Array.isArray(lcm?.series) ? lcm.series : []

  const handleCopy = async (kind) => {
    const payload = kind === 'json' ? formatTelemetryJson(data) : formatTelemetryMarkdown(data)
    const ok = await copyTextToClipboard(payload)
    setCopyFeedback(ok ? (kind === 'json' ? 'Copied JSON!' : 'Copied MD!') : 'Clipboard unavailable')
    setTimeout(() => setCopyFeedback(''), 1800)
  }

  const handleSyncModeChange = async (ev) => {
    const nextMode = ev.target.value
    if (!api || savingMode) return
    setSavingMode(true)
    try {
      await api.setSyncMode(nextMode)
      if (typeof onReload === 'function') await onReload()
    } catch {
      // Non-fatal; next refresh restores state
    } finally {
      setSavingMode(false)
    }
  }

  if (error) {
    return jsx('div', {
      className: 'hs-body',
      children: jsx('div', { className: 'hs-error', children: error })
    })
  }
  if (loading && !data) {
    return jsx('div', {
      className: 'hs-body',
      children: jsx('div', { className: 'hs-empty', children: 'Loading session telemetry…' })
    })
  }
  if (!data) {
    return jsx('div', {
      className: 'hs-body',
      children: jsx('div', { className: 'hs-empty', children: 'No telemetry available for this session yet.' })
    })
  }

  // --- Module 2: Compaction Pulse SVG geometry ---
  const chartW = 336
  const chartH = 112
  const padL = 30
  const padR = 8
  const padT = 10
  const padB = 20
  const plotW = chartW - padL - padR
  const plotH = chartH - padT - padB
  const maxRaw = Math.max(1, ...series.map(p => Number(p.raw_tokens || 0)))
  const metricValue = (pt) => {
    if (pulseMetric === 'size') return Number(pt.summary_tokens || 0)
    if (pulseMetric === 'msgs') return Number(pt.msg_count || 0)
    return Number(pt.ratio || 0)
  }
  const maxVal = Math.max(1, ...series.map(metricValue))
  const formatAxisVal = (v) => {
    if (pulseMetric === 'ratio') return `${Math.round(v)}×`
    if (pulseMetric === 'size') return formatCompactTokens(v)
    return String(Math.round(v))
  }
  const slotW = series.length > 0 ? plotW / series.length : plotW
  const barW = Math.max(4, Math.min(18, slotW * 0.52))
  const points = series.map((pt, i) => {
    const cx = padL + slotW * i + slotW / 2
    const val = metricValue(pt)
    const cy = padT + plotH - (val / maxVal) * plotH
    const rawH = (Number(pt.raw_tokens || 0) / maxRaw) * (plotH * 0.62)
    return { pt, i, cx, cy, rawH, rawY: padT + plotH - rawH }
  })
  const polylinePts = points.map(p => `${p.cx.toFixed(1)},${p.cy.toFixed(1)}`).join(' ')
  const hoveredPoint =
    hoveredIdx !== null && series[hoveredIdx] ? series[hoveredIdx] : null

  const firstTimeLabel = series.length ? formatShortTime(series[0].start_iso || series[0].end_iso) : ''
  const midTimeLabel =
    series.length >= 3
      ? formatShortTime(series[Math.floor(series.length / 2)].end_iso || series[Math.floor(series.length / 2)].start_iso)
      : ''
  const lastTimeLabel =
    series.length >= 2
      ? formatShortTime(series[series.length - 1].end_iso || series[series.length - 1].start_iso)
      : ''

  // --- Module 3: Burn Velocity Strip geometry ---
  const timedSeries = series.filter(p => p.tok_per_min != null && p.duration_min != null)
  const maxBurn = Math.max(1, ...timedSeries.map(p => Number(p.tok_per_min || 0)))
  const totalTimedMin = Math.max(
    1,
    timedSeries.reduce((sum, p) => sum + Math.max(1, Number(p.duration_min || 1)), 0)
  )
  const stripW = 336
  const stripH = 18
  const stripSegments = []
  let cursorX = 0
  for (const pt of timedSeries) {
    const segW = Math.max(6, (Math.max(1, Number(pt.duration_min || 1)) / totalTimedMin) * stripW)
    stripSegments.push({ pt, x: cursorX, w: segW })
    cursorX += segW
  }
  const scaleX = cursorX > 0 ? stripW / cursorX : 1

  // --- Module 4: DAG Depth Gauge ---
  const depthCounts = lcm?.depth_counts || { d0: 0, d1: 0, d2_plus: 0 }
  const maxDepthCount = Math.max(1, depthCounts.d0 || 0, depthCounts.d1 || 0, depthCounts.d2_plus || 0)

  // --- Module 5: Pinboard + KV-Cache Radial Arc ---
  const pbEst = Number(pb?.est_tokens || 0)
  const pbMax = Math.max(1, Number(pb?.max_tokens || 1500))
  const pbPct = Math.min(100, Math.round((pbEst / pbMax) * 100))
  const bySource = pb?.by_source || {}
  const userTok = Number(bySource.user?.est_tokens || 0)
  const agentTok = Number(bySource.agent?.est_tokens || 0)
  const autoTok = Number(bySource.auto?.est_tokens || 0)
  const userW = Math.min(100, (userTok / pbMax) * 100)
  const agentW = Math.min(100 - userW, (agentTok / pbMax) * 100)
  const autoW = Math.min(100 - userW - agentW, (autoTok / pbMax) * 100)
  const activeCategories = Object.entries(pb?.by_category || {}).filter(([, v]) => Number(v?.count || 0) > 0)

  const cacheCleanPct = sync?.cache_clean_pct
  const arcR = 38
  const arcLen = Math.PI * arcR
  const arcFillLen = cacheCleanPct != null ? (Math.max(0, Math.min(100, Number(cacheCleanPct))) / 100) * arcLen : 0

  const liveFootprintPct =
    lcm && Number(lcm.total_raw_tokens || 0) > 0
      ? Math.min(100, (Number(lcm.frontier_summary_tokens || 0) / Number(lcm.total_raw_tokens || 1)) * 100)
      : 0

  const maxLedgerRatio = Math.max(1, ...series.map(p => Number(p.ratio || 0)))

  return jsxs('div', {
    className: 'hs-body',
    children: [
      !lcm
        ? jsx('div', {
            className: 'hs-hint',
            children:
              'LCM-X compaction telemetry appears once summary chunks exist in lcm.db. Pinboard & KV-Cache telemetry is live below.'
          })
        : null,

      // Module 1: Hero KPIs + Proportional Ghost Bar
      lcm
        ? jsxs('div', {
            className: 'hs-m-card',
            children: [
              jsxs('div', {
                className: 'hs-m-kpi-grid',
                children: [
                  jsxs('div', {
                    className: 'hs-m-kpi',
                    children: [
                      jsx('span', { className: 'hs-m-title', children: 'Compression' }),
                      jsx('span', {
                        className: 'hs-m-kpi-val',
                        children: `${Number(lcm.compression_ratio || 0).toFixed(1)}×`
                      }),
                      jsx('span', {
                        className: 'hs-m-kpi-sub',
                        children: `${Number(lcm.saved_pct || 0).toFixed(1)}% saved`
                      })
                    ]
                  }),
                  jsxs('div', {
                    className: 'hs-m-kpi',
                    children: [
                      jsx('span', { className: 'hs-m-title', children: 'Reclaimed' }),
                      jsx('span', {
                        className: 'hs-m-kpi-val',
                        children: `${formatCompactTokens(lcm.reclaimed_tokens)} tok`
                      }),
                      jsx('span', {
                        className: 'hs-m-kpi-sub',
                        children: `${formatCompactTokens(lcm.total_raw_tokens)} → ${formatCompactTokens(lcm.frontier_summary_tokens)}`
                      })
                    ]
                  }),
                  jsxs('div', {
                    className: 'hs-m-kpi',
                    children: [
                      jsx('span', { className: 'hs-m-title', children: 'Cadence' }),
                      jsx('span', {
                        className: 'hs-m-kpi-val',
                        children:
                          lcm.cadence?.avg_min != null
                            ? `${Number(lcm.cadence.avg_min).toFixed(1)}m`
                            : '—'
                      }),
                      jsx('span', {
                        className: 'hs-m-kpi-sub',
                        children: `${(lcm.total_messages || 0).toLocaleString()} msgs`
                      })
                    ]
                  })
                ]
              }),
              jsxs('div', {
                style: { display: 'flex', flexDirection: 'column', gap: '4px' },
                children: [
                  jsxs('div', {
                    className: 'hs-row-between',
                    children: [
                      jsx('span', { className: 'hs-m-title', children: 'Live Footprint vs. Raw History' }),
                      jsx('span', {
                        className: 'hs-meta hs-m-mono',
                        children: `${liveFootprintPct.toFixed(1)}% (${formatCompactTokens(lcm.frontier_summary_tokens)} / ${formatCompactTokens(lcm.total_raw_tokens)})`
                      })
                    ]
                  }),
                  jsx('div', {
                    className: 'hs-m-ghost-track',
                    role: 'img',
                    'aria-label': `Live summary footprint is ${liveFootprintPct.toFixed(1)}% of total raw history`,
                    children: jsx('div', {
                      className: 'hs-m-ghost-fill',
                      style: { width: `${Math.max(1.5, liveFootprintPct)}%` }
                    })
                  })
                ]
              })
            ]
          })
        : null,

      // Module 2: Compaction Pulse Dual-Layer SVG Chart
      lcm && series.length > 0
        ? jsxs('div', {
            className: 'hs-m-card',
            children: [
              jsxs('div', {
                className: 'hs-row-between',
                children: [
                  jsx('span', { className: 'hs-m-title', children: 'Compaction Pulse' }),
                  jsxs('div', {
                    className: 'hs-pills',
                    children: [
                      ['ratio', 'Ratio ×'],
                      ['size', 'Size'],
                      ['msgs', 'Msgs']
                    ].map(([id, label]) =>
                      jsx(
                        'button',
                        {
                          type: 'button',
                          className: `hs-pill${pulseMetric === id ? ' active' : ''}`,
                          'aria-pressed': pulseMetric === id,
                          onClick: () => setPulseMetric(id),
                          children: label
                        },
                        id
                      )
                    )
                  })
                ]
              }),
              jsxs('svg', {
                className: 'hs-m-svg',
                viewBox: `0 0 ${chartW} ${chartH}`,
                role: 'img',
                'aria-label': 'Compaction pulse dual-layer chart',
                children: [
                  // Horizontal grid lines + Y-axis labels
                  ...[0, 0.5, 1].map((frac, idx) => {
                    const y = padT + plotH - frac * plotH
                    return jsxs(
                      'g',
                      {
                        children: [
                          jsx('line', {
                            x1: padL,
                            y1: y,
                            x2: chartW - padR,
                            y2: y,
                            stroke: 'currentColor',
                            strokeOpacity: frac === 0 ? 0.22 : 0.1,
                            strokeWidth: 1
                          }),
                          jsx('text', {
                            x: padL - 4,
                            y: y + 3,
                            textAnchor: 'end',
                            fill: 'currentColor',
                            fillOpacity: 0.55,
                            fontSize: 9,
                            fontFamily: 'ui-monospace, Menlo, Consolas, monospace',
                            children: formatAxisVal(maxVal * frac)
                          })
                        ]
                      },
                      `g-${idx}`
                    )
                  }),
                  // Background muted raw-token bars
                  ...points.map(({ pt, cx, rawY, rawH }) =>
                    jsx(
                      'rect',
                      {
                        x: cx - barW / 2,
                        y: rawY,
                        width: barW,
                        height: Math.max(2, rawH),
                        rx: 2,
                        fill: 'var(--hs-accent)',
                        fillOpacity: 0.2
                      },
                      `bar-${pt.node_id}`
                    )
                  ),
                  // Foreground metric polyline
                  points.length > 1
                    ? jsx('polyline', {
                        fill: 'none',
                        stroke: 'var(--hs-accent)',
                        strokeWidth: 1.8,
                        strokeLinecap: 'round',
                        strokeLinejoin: 'round',
                        points: polylinePts
                      })
                    : null,
                  // Interactive data points (click -> jump to Tab 2 card)
                  ...points.map(({ pt, i, cx, cy }) => {
                    const isHover = hoveredIdx === i
                    return jsxs(
                      'g',
                      {
                        style: { cursor: 'pointer' },
                        onMouseEnter: () => setHoveredIdx(i),
                        onMouseLeave: () => setHoveredIdx(null),
                        onClick: () => onJumpToNote?.(pt.node_id),
                        children: [
                          jsx('circle', {
                            cx,
                            cy,
                            r: isHover ? 4.5 : 3,
                            fill: isHover ? 'var(--hs-ink)' : 'var(--hs-accent)',
                            stroke: 'var(--hs-bg)',
                            strokeWidth: 1.2
                          }),
                          jsx('circle', {
                            cx,
                            cy,
                            r: 10,
                            fill: 'transparent',
                            children: jsx('title', {
                              children: `#${pt.index} · ${formatCompactTokens(pt.raw_tokens)} → ${formatCompactTokens(pt.summary_tokens)} (${Number(pt.ratio || 0).toFixed(1)}×) · Click to view in Session Notes`
                            })
                          })
                        ]
                      },
                      `pt-${pt.node_id}`
                    )
                  }),
                  // X-axis time labels
                  firstTimeLabel
                    ? jsx('text', {
                        x: padL,
                        y: chartH - 4,
                        textAnchor: 'start',
                        fill: 'currentColor',
                        fillOpacity: 0.55,
                        fontSize: 9,
                        fontFamily: 'ui-monospace, Menlo, Consolas, monospace',
                        children: firstTimeLabel
                      })
                    : null,
                  midTimeLabel
                    ? jsx('text', {
                        x: padL + plotW / 2,
                        y: chartH - 4,
                        textAnchor: 'middle',
                        fill: 'currentColor',
                        fillOpacity: 0.55,
                        fontSize: 9,
                        fontFamily: 'ui-monospace, Menlo, Consolas, monospace',
                        children: midTimeLabel
                      })
                    : null,
                  lastTimeLabel
                    ? jsx('text', {
                        x: chartW - padR,
                        y: chartH - 4,
                        textAnchor: 'end',
                        fill: 'currentColor',
                        fillOpacity: 0.55,
                        fontSize: 9,
                        fontFamily: 'ui-monospace, Menlo, Consolas, monospace',
                        children: lastTimeLabel
                      })
                    : null
                ]
              }),
              hoveredPoint
                ? jsxs('div', {
                    className: 'hs-m-tooltip',
                    children: [
                      jsx('span', {
                        className: 'hs-m-mono',
                        style: { color: 'var(--hs-ink)' },
                        children: `#${hoveredPoint.index} · ${formatTimeRange(hoveredPoint.start_iso, hoveredPoint.end_iso) || '—'} · ${formatCompactTokens(hoveredPoint.raw_tokens)} → ${formatCompactTokens(hoveredPoint.summary_tokens)} (${Number(hoveredPoint.ratio || 0).toFixed(1)}×) · ${hoveredPoint.msg_count} msgs`
                      }),
                      jsx('span', { className: 'hs-meta', children: hoveredPoint.headline })
                    ]
                  })
                : jsx('span', {
                    className: 'hs-meta',
                    children: 'Hover a point for stats · Click any point to jump to Session Notes'
                  })
            ]
          })
        : null,

      // Module 3: Burn Velocity Heatmap Strip
      lcm && series.length > 0
        ? jsxs('div', {
            className: 'hs-m-card',
            children: [
              jsxs('div', {
                className: 'hs-row-between',
                children: [
                  jsx('span', { className: 'hs-m-title', children: 'Burn Velocity (tok/min)' }),
                  jsx('span', {
                    className: 'hs-meta hs-m-mono',
                    children: lcm.peak_burn
                      ? `peak ${formatCompactTokens(lcm.peak_burn.tok_per_min)}/m${formatShortTime(lcm.peak_burn.start_iso) ? ` @ ${formatShortTime(lcm.peak_burn.start_iso)}` : ''}`
                      : 'no timing data'
                  })
                ]
              }),
              timedSeries.length > 0
                ? jsxs('div', {
                    style: { display: 'flex', flexDirection: 'column', gap: '4px' },
                    children: [
                      jsxs('svg', {
                        className: 'hs-m-svg',
                        viewBox: `0 0 ${stripW} ${stripH}`,
                        role: 'img',
                        'aria-label': 'Burn velocity heatmap across session timeline',
                        children: [
                          jsx('rect', {
                            x: 0,
                            y: 0,
                            width: stripW,
                            height: stripH,
                            rx: 4,
                            fill: 'color-mix(in srgb, var(--hs-ink) 8%, transparent)'
                          }),
                          ...stripSegments.map(({ pt, x, w }) =>
                            jsx(
                              'rect',
                              {
                                x: x * scaleX,
                                y: 0,
                                width: Math.max(2, w * scaleX - 1),
                                height: stripH,
                                rx: 2,
                                fill: burnVelocityColor(pt.tok_per_min, maxBurn),
                                style: { cursor: 'pointer' },
                                onClick: () => onJumpToNote?.(pt.node_id),
                                children: jsx('title', {
                                  children: `#${pt.index} · ${formatCompactTokens(pt.tok_per_min)} tok/min (${Number(pt.duration_min || 1).toFixed(1)}m) · ${pt.headline}`
                                })
                              },
                              `bv-${pt.node_id}`
                            )
                          )
                        ]
                      }),
                      jsxs('div', {
                        className: 'hs-row-between',
                        children: [
                          jsx('span', { className: 'hs-meta hs-m-mono', children: firstTimeLabel }),
                          jsx('span', { className: 'hs-meta hs-m-mono', children: midTimeLabel }),
                          jsx('span', { className: 'hs-meta hs-m-mono', children: lastTimeLabel })
                        ]
                      })
                    ]
                  })
                : jsx('span', {
                    className: 'hs-meta',
                    children: 'Waiting for non-sentinel turn timestamps to compute burn velocity.'
                  })
            ]
          })
        : null,

      // Module 4: DAG Frontier Health
      lcm
        ? jsxs('div', {
            className: 'hs-m-card',
            children: [
              jsxs('div', {
                className: 'hs-row-between',
                children: [
                  jsx('span', { className: 'hs-m-title', children: 'DAG Frontier Health' }),
                  lcm.d0_rollup_warning
                    ? jsx('span', {
                        className: 'hs-m-warn-pill',
                        children: `⚠ ${lcm.frontier_depth_counts?.d0 || depthCounts.d0} D0 · 0 rollups`
                      })
                    : jsx('span', {
                        className: 'hs-meta hs-m-mono',
                        children: `${depthCounts.d0} D0 · ${depthCounts.d1} D1${depthCounts.d2_plus ? ` · ${depthCounts.d2_plus} D2+` : ''}`
                      })
                ]
              }),
              ...[
                ['D2+', depthCounts.d2_plus || 0, 'var(--hs-ok)'],
                ['D1', depthCounts.d1 || 0, 'var(--hs-accent)'],
                ['D0', depthCounts.d0 || 0, lcm.d0_rollup_warning ? 'var(--hs-warn)' : 'var(--hs-accent)']
              ].map(([label, cnt, color]) =>
                jsxs(
                  'div',
                  {
                    className: 'hs-m-depth-row',
                    children: [
                      jsx('span', { className: 'hs-meta hs-m-mono', children: label }),
                      jsx('div', {
                        className: 'hs-m-depth-track',
                        children: jsx('div', {
                          className: 'hs-m-depth-fill',
                          style: {
                            width: cnt > 0 ? `${Math.max(4, (cnt / maxDepthCount) * 100)}%` : '0%',
                            background: color
                          }
                        })
                      }),
                      jsx('span', {
                        className: 'hs-meta hs-m-mono',
                        style: { textAlign: 'right' },
                        children: String(cnt)
                      })
                    ]
                  },
                  label
                )
              ),
              jsx('div', {
                className: 'hs-meta hs-m-mono',
                children: `Frontier load: ${formatCompactTokens(lcm.frontier_summary_tokens)} tok · Avg leaf: ${formatCompactTokens(lcm.avg_leaf_tokens)} tok`
              })
            ]
          })
        : null,

      // Module 5: Pinboard & KV-Cache Cockpit (Always available — works standalone without LCM-X!)
      jsxs('div', {
        className: 'hs-m-card',
        children: [
          jsxs('div', {
            className: 'hs-row-between',
            children: [
              jsx('span', { className: 'hs-m-title', children: 'Pinboard & KV-Cache' }),
              jsx('select', {
                className: 'hs-select',
                'aria-label': 'Pinboard sync mode',
                value: sync?.sync_mode || 'header_plus_tail_delta',
                disabled: savingMode,
                onChange: handleSyncModeChange,
                children: SYNC_MODES.map(m =>
                  jsx('option', { value: m.id, children: m.label }, m.id)
                )
              })
            ]
          }),
          jsxs('div', {
            style: { display: 'flex', flexDirection: 'column', gap: '4px' },
            children: [
              jsxs('div', {
                className: 'hs-row-between',
                children: [
                  jsx('span', {
                    className: 'hs-meta hs-m-mono',
                    children: `Budget: ${pbEst} / ${pbMax} tok (${pbPct}% · ${pb?.active_count || 0} active)`
                  }),
                  pb?.checked_count
                    ? jsx('span', { className: 'hs-meta', children: `${pb.checked_count} checked` })
                    : null
                ]
              }),
              jsxs('div', {
                className: 'hs-m-seg-bar',
                role: 'img',
                'aria-label': `Pinboard budget breakdown: ${userTok} user, ${agentTok} agent, ${autoTok} auto tokens`,
                children: [
                  userW > 0 ? jsx('div', { className: 'hs-m-seg-user', style: { width: `${userW}%` } }) : null,
                  agentW > 0 ? jsx('div', { className: 'hs-m-seg-agent', style: { width: `${agentW}%` } }) : null,
                  autoW > 0 ? jsx('div', { className: 'hs-m-seg-auto', style: { width: `${autoW}%` } }) : null
                ]
              }),
              jsxs('div', {
                className: 'hs-row',
                children: [
                  jsx('span', { className: 'hs-badge src-user', children: `You ${bySource.user?.count || 0}` }),
                  jsx('span', { className: 'hs-badge src-agent', children: `Agent ${bySource.agent?.count || 0}` }),
                  jsx('span', { className: 'hs-badge src-auto', children: `Auto ${bySource.auto?.count || 0}` }),
                  ...activeCategories.map(([cat, info]) =>
                    jsx('span', { className: 'hs-meta', children: `${formatCategoryLabel(cat)} ${info.count}` }, cat)
                  )
                ]
              })
            ]
          }),
          jsxs('div', {
            className: 'hs-m-kv-grid',
            children: [
              jsxs('svg', {
                width: 96,
                height: 54,
                viewBox: '0 0 96 54',
                role: 'img',
                'aria-label': `Cache-clean turns: ${cacheCleanPct != null ? `${cacheCleanPct}%` : 'no turns recorded yet'}`,
                style: { flexShrink: 0 },
                children: [
                  jsx('path', {
                    d: 'M 10 48 A 38 38 0 0 1 86 48',
                    fill: 'none',
                    stroke: 'color-mix(in srgb, var(--hs-ink) 14%, transparent)',
                    strokeWidth: 7,
                    strokeLinecap: 'round'
                  }),
                  cacheCleanPct != null
                    ? jsx('path', {
                        d: 'M 10 48 A 38 38 0 0 1 86 48',
                        fill: 'none',
                        stroke: Number(cacheCleanPct) >= 75 ? 'var(--hs-ok)' : 'var(--hs-warn)',
                        strokeWidth: 7,
                        strokeLinecap: 'round',
                        strokeDasharray: `${arcFillLen.toFixed(1)} ${arcLen.toFixed(1)}`
                      })
                    : null,
                  jsx('text', {
                    x: 48,
                    y: 42,
                    textAnchor: 'middle',
                    fill: 'var(--hs-ink)',
                    fontSize: 13,
                    fontWeight: 700,
                    fontFamily: 'ui-monospace, Menlo, Consolas, monospace',
                    children: cacheCleanPct != null ? `${Math.round(Number(cacheCleanPct))}%` : '—'
                  }),
                  jsx('text', {
                    x: 48,
                    y: 52,
                    textAnchor: 'middle',
                    fill: 'var(--hs-muted)',
                    fontSize: 8.5,
                    children: 'cache-clean'
                  })
                ]
              }),
              jsxs('div', {
                style: { display: 'flex', flexDirection: 'column', gap: '3px', minWidth: 0 },
                children: [
                  jsx('span', {
                    className: 'hs-meta hs-m-mono',
                    children: `Turns tracked: ${sync?.turn_count || 0} (${sync?.cache_clean_turns || 0} clean)`
                  }),
                  jsx('span', {
                    className: 'hs-meta hs-m-mono',
                    children: `Avg inject: ${Number(sync?.avg_injected_tokens_per_turn || 0).toFixed(1)} tok/turn`
                  }),
                  jsx('span', {
                    className: 'hs-meta hs-m-mono',
                    style: { color: 'var(--hs-ok)' },
                    children: `Saved vs. full rewrite: ~${formatCompactTokens(sync?.est_tokens_saved || 0)} tok`
                  })
                ]
              })
            ]
          })
        ]
      }),

      // Collapsible Compaction Ledger + Export Actions
      jsxs('div', {
        className: 'hs-m-card',
        children: [
          jsxs('div', {
            className: 'hs-row-between',
            children: [
              series.length > 0
                ? jsx('button', {
                    type: 'button',
                    className: 'hs-checked-toggle',
                    'aria-expanded': showLedger,
                    onClick: () => setShowLedger(prev => !prev),
                    children: `${showLedger ? '▾' : '▸'} Compaction Ledger (${series.length})`
                  })
                : jsx('span', { className: 'hs-m-title', children: 'Export Telemetry' }),
              jsxs('div', {
                className: 'hs-actions',
                children: [
                  copyFeedback ? jsx('span', { className: 'hs-meta', children: copyFeedback }) : null,
                  jsx('button', {
                    type: 'button',
                    className: 'hs-icon-btn',
                    onClick: () => void handleCopy('md'),
                    title: 'Copy telemetry & ledger as Markdown',
                    children: 'Copy MD'
                  }),
                  jsx('button', {
                    type: 'button',
                    className: 'hs-icon-btn',
                    onClick: () => void handleCopy('json'),
                    title: 'Copy raw telemetry JSON',
                    children: 'Copy JSON'
                  })
                ]
              })
            ]
          }),
          showLedger && series.length > 0
            ? jsx('div', {
                className: 'hs-m-ledger-wrap',
                children: jsxs('table', {
                  className: 'hs-m-ledger',
                  children: [
                    jsx('thead', {
                      children: jsxs('tr', {
                        children: [
                          jsx('th', { children: '#' }),
                          jsx('th', { children: 'Time' }),
                          jsx('th', { children: 'Raw → Sum' }),
                          jsx('th', { children: 'Ratio' }),
                          jsx('th', { children: 'tok/m' }),
                          jsx('th', { children: 'Msgs' })
                        ]
                      })
                    }),
                    jsx('tbody', {
                      children: series.map(pt => {
                        const rPct = Math.min(100, Math.round((Number(pt.ratio || 0) / maxLedgerRatio) * 100))
                        const vPct =
                          pt.tok_per_min != null
                            ? Math.min(100, Math.round((Number(pt.tok_per_min) / maxBurn) * 100))
                            : 0
                        return jsxs(
                          'tr',
                          {
                            className: 'clickable',
                            title: `Jump to Session Notes: ${pt.headline}`,
                            onClick: () => onJumpToNote?.(pt.node_id),
                            children: [
                              jsx('td', { children: String(pt.index) }),
                              jsx('td', { children: formatShortTime(pt.end_iso || pt.start_iso) || '—' }),
                              jsx('td', {
                                children: `${formatCompactTokens(pt.raw_tokens)}→${formatCompactTokens(pt.summary_tokens)}`
                              }),
                              jsx('td', {
                                style: {
                                  background: `linear-gradient(90deg, color-mix(in srgb, var(--hs-accent) 22%, transparent) ${rPct}%, transparent ${rPct}%)`
                                },
                                children: pt.ratio ? `${Number(pt.ratio).toFixed(1)}×` : '—'
                              }),
                              jsx('td', {
                                style:
                                  vPct > 0
                                    ? {
                                        background: `linear-gradient(90deg, color-mix(in srgb, var(--hs-warn) 22%, transparent) ${vPct}%, transparent ${vPct}%)`
                                      }
                                    : undefined,
                                children: pt.tok_per_min != null ? formatCompactTokens(pt.tok_per_min) : '—'
                              }),
                              jsx('td', { children: String(pt.msg_count || 0) })
                            ]
                          },
                          `row-${pt.node_id}`
                        )
                      })
                    })
                  ]
                })
              })
            : null
        ]
      })
    ]
  })
}

/* ---------- Root Three-Tab Side Pane ---------- */

export function ScribePane() {
  const storedSid = useValue(host.state.focusedStoredSessionId)
  const runtimeSid = useValue(host.state.focusedSessionId)
  const sessionId = String(storedSid || runtimeSid || '')

  const [activeTab, setActiveTab] = useState('pinboard')
  const [hasUnreadNotes, setHasUnreadNotes] = useState(false)
  const [pinboardData, setPinboardData] = useState(null)
  const [notesData, setNotesData] = useState(null)
  const [telemetryData, setTelemetryData] = useState(null)
  const [spLoading, setSpLoading] = useState(false)
  const [notesLoading, setNotesLoading] = useState(false)
  const [telemetryLoading, setTelemetryLoading] = useState(false)
  const [spError, setSpError] = useState('')
  const [notesError, setNotesError] = useState('')
  const [telemetryError, setTelemetryError] = useState('')
  const [drawer, setDrawer] = useState(null)
  const [jumpTarget, setJumpTarget] = useState({ nodeId: null, seq: 0 })

  const activeSessionRef = useRef(sessionId)
  activeSessionRef.current = sessionId
  const activeTabRef = useRef(activeTab)
  activeTabRef.current = activeTab
  const pinboardReqIdRef = useRef(0)
  const notesReqIdRef = useRef(0)
  const telemetryReqIdRef = useRef(0)
  const drawerReqIdRef = useRef(0)
  const pinboardTabRef = useRef(null)
  const notesTabRef = useRef(null)
  const metricsTabRef = useRef(null)

  const api = useMemo(() => {
    try {
      return getApi()
    } catch {
      return null
    }
  }, [])

  const loadPinboard = useCallback(async () => {
    const reqId = ++pinboardReqIdRef.current
    const targetSid = sessionId
    if (!targetSid || !api) {
      setPinboardData(null)
      setSpLoading(false)
      return
    }
    setSpLoading(true)
    try {
      const res = await api.getPinboard(targetSid)
      if (reqId !== pinboardReqIdRef.current || activeSessionRef.current !== targetSid) return
      setPinboardData(res)
      setSpError('')
    } catch (err) {
      if (reqId !== pinboardReqIdRef.current || activeSessionRef.current !== targetSid) return
      setSpError(unwrapApiError(err))
    } finally {
      if (reqId === pinboardReqIdRef.current && activeSessionRef.current === targetSid) {
        setSpLoading(false)
      }
    }
  }, [sessionId, api])

  const loadNotes = useCallback(async () => {
    const reqId = ++notesReqIdRef.current
    const targetSid = sessionId
    if (!targetSid || !api) {
      setNotesData(null)
      setNotesLoading(false)
      return
    }
    setNotesLoading(true)
    try {
      const res = await api.getNotes(targetSid)
      if (reqId !== notesReqIdRef.current || activeSessionRef.current !== targetSid) return
      setNotesData(res)
      setNotesError('')
    } catch (err) {
      if (reqId !== notesReqIdRef.current || activeSessionRef.current !== targetSid) return
      setNotesError(unwrapApiError(err))
    } finally {
      if (reqId === notesReqIdRef.current && activeSessionRef.current === targetSid) {
        setNotesLoading(false)
      }
    }
  }, [sessionId, api])

  const loadTelemetry = useCallback(async () => {
    const reqId = ++telemetryReqIdRef.current
    const targetSid = sessionId
    if (!targetSid || !api) {
      setTelemetryData(null)
      setTelemetryLoading(false)
      return
    }
    setTelemetryLoading(true)
    try {
      const res = await api.getTelemetry(targetSid)
      if (reqId !== telemetryReqIdRef.current || activeSessionRef.current !== targetSid) return
      setTelemetryData(res)
      setTelemetryError('')
    } catch (err) {
      if (reqId !== telemetryReqIdRef.current || activeSessionRef.current !== targetSid) return
      setTelemetryError(unwrapApiError(err))
    } finally {
      if (reqId === telemetryReqIdRef.current && activeSessionRef.current === targetSid) {
        setTelemetryLoading(false)
      }
    }
  }, [sessionId, api])

  const refreshAll = useCallback(() => {
    void loadPinboard()
    void loadNotes()
    if (activeTabRef.current === 'metrics') {
      void loadTelemetry()
    }
  }, [loadPinboard, loadNotes, loadTelemetry])

  const closeDrawer = useCallback(() => {
    drawerReqIdRef.current += 1
    setDrawer(null)
  }, [])

  useEffect(() => {
    drawerReqIdRef.current += 1
    telemetryReqIdRef.current += 1
    setDrawer(null)
    setHasUnreadNotes(false)
    setPinboardData(null)
    setNotesData(null)
    setTelemetryData(null)
    setSpError('')
    setNotesError('')
    setTelemetryError('')
    refreshAll()
  }, [sessionId, refreshAll])

  // Lazy-load Tab 3 telemetry only when Metrics tab is active.
  useEffect(() => {
    if (activeTab === 'metrics' && sessionId) {
      void loadTelemetry()
    }
  }, [activeTab, sessionId, loadTelemetry])

  useScribeEvents((eventType, payload) => {
    const evSid = payload?.session_id
    if (evSid && sessionId && evSid !== sessionId) return
    if (eventType === EVENT_PINBOARD || eventType === EVENT_CONFIG) {
      void loadPinboard()
      if (activeTabRef.current === 'metrics') void loadTelemetry()
    } else if (eventType === EVENT_NOTES) {
      if (activeTab !== 'notes') {
        setHasUnreadNotes(true)
      }
      void loadNotes()
      if (activeTabRef.current === 'metrics') void loadTelemetry()
    } else if (eventType === 'poll') {
      refreshAll()
    }
  })

  const handlePromoteNote = async (note) => {
    if (!sessionId || !api) return
    const text = (note.headline || note.summary || '').slice(0, 320).trim()
    if (!text) return
    try {
      await api.addPin({
        session_id: sessionId,
        text,
        category: 'note',
        source: 'user',
        source_node_id: note.node_id
      })
      await loadPinboard()
      setActiveTab('pinboard')
      host?.notify?.({ kind: 'info', message: 'Promoted note to Pinboard.' })
    } catch (err) {
      host?.notifyError?.(err, unwrapApiError(err))
    }
  }

  const openNodeTurns = async (note) => {
    if (!api) return
    const reqId = ++drawerReqIdRef.current
    const targetSid = sessionId
    setDrawer({
      kind: 'node',
      nodeId: note.node_id,
      canLoadMore: true,
      title: `Depth ${note.depth || 0} · ${note.headline || `Node #${note.node_id}`}`,
      loading: true,
      error: '',
      turns: [],
      total: 0,
      offset: 0
    })
    try {
      const res = await api.getNodeTurns(note.node_id, 60, 0)
      if (reqId !== drawerReqIdRef.current || activeSessionRef.current !== targetSid) return
      setDrawer({
        kind: 'node',
        nodeId: note.node_id,
        canLoadMore: true,
        title: `Depth ${note.depth || 0} · ${note.headline || `Node #${note.node_id}`}`,
        loading: false,
        error: res.error || '',
        turns: res.turns || [],
        total: res.total || 0,
        offset: (res.turns || []).length
      })
    } catch (err) {
      if (reqId !== drawerReqIdRef.current || activeSessionRef.current !== targetSid) return
      setDrawer(prev => (prev ? { ...prev, loading: false, error: unwrapApiError(err) } : null))
    }
  }

  const loadMoreDrawerTurns = async () => {
    if (!api || !drawer || !drawer.canLoadMore || drawer.nodeId == null || drawer.loading) return
    const reqId = ++drawerReqIdRef.current
    const targetSid = sessionId
    const nodeId = drawer.nodeId
    const nextOffset = drawer.offset || (Array.isArray(drawer.turns) ? drawer.turns.length : 0)
    setDrawer(prev => (prev ? { ...prev, loading: true } : null))
    try {
      const res = await api.getNodeTurns(nodeId, 60, nextOffset)
      if (reqId !== drawerReqIdRef.current || activeSessionRef.current !== targetSid) return
      setDrawer(prev =>
        prev
          ? {
              ...prev,
              loading: false,
              turns: [...prev.turns, ...(res.turns || [])],
              total: res.total ?? prev.total,
              offset: nextOffset + (res.turns || []).length
            }
          : null
      )
    } catch (err) {
      if (reqId !== drawerReqIdRef.current || activeSessionRef.current !== targetSid) return
      setDrawer(prev => (prev ? { ...prev, loading: false, error: unwrapApiError(err) } : null))
    }
  }

  const openPinSource = async (item) => {
    if (!api) return
    const reqId = ++drawerReqIdRef.current
    const targetSid = sessionId
    setDrawer({
      kind: 'pin',
      nodeId: item.source_node_id ?? null,
      canLoadMore: item.source_node_id != null,
      title: 'Pin Source Context',
      loading: true,
      error: '',
      turns: [],
      total: 0,
      offset: 0
    })
    try {
      const res = await api.getPinSource(item.pin_id, 2, 60, 0)
      if (reqId !== drawerReqIdRef.current || activeSessionRef.current !== targetSid) return
      const resolvedNodeId =
        res.kind === 'lcm_node' ? (res.node_id ?? item.source_node_id ?? null) : null
      const pageTurns = res.turns || []
      setDrawer({
        kind: 'pin',
        nodeId: resolvedNodeId,
        canLoadMore: resolvedNodeId != null,
        title: res.kind === 'lcm_node' ? 'Promoted Note Source Turns' : 'Source Message Context',
        loading: false,
        error: res.error || '',
        turns: pageTurns,
        total: res.total || pageTurns.length,
        offset: pageTurns.length
      })
    } catch (err) {
      if (reqId !== drawerReqIdRef.current || activeSessionRef.current !== targetSid) return
      setDrawer(prev => (prev ? { ...prev, loading: false, error: unwrapApiError(err) } : null))
    }
  }

  const handleQuickPinFromDrawer = async (turn) => {
    if (!sessionId || !api) return
    const raw = String(turn.content || '').trim()
    if (!raw) return
    const excerpt = raw.length > 1200 ? `${raw.slice(0, 1199).trim()}…` : raw
    try {
      await api.addPin({
        session_id: sessionId,
        text: excerpt,
        category: 'note',
        source: 'user',
        source_msg_id: turn.msg_id ?? null,
        source_message_uid: turn.message_uid ?? null
      })
      await loadPinboard()
      host?.notify?.({ kind: 'info', message: 'Pinned turn excerpt to Pinboard.' })
    } catch (err) {
      host?.notifyError?.(err, unwrapApiError(err))
    }
  }

  const handleJumpToNote = useCallback((nodeId) => {
    if (nodeId == null) return
    setActiveTab('notes')
    setHasUnreadNotes(false)
    setJumpTarget(prev => ({ nodeId: Number(nodeId), seq: prev.seq + 1 }))
  }, [])

  const handleTabKeyDown = (ev) => {
    const order = ['pinboard', 'notes', 'metrics']
    const refs = { pinboard: pinboardTabRef, notes: notesTabRef, metrics: metricsTabRef }
    const idx = order.indexOf(activeTab)
    let nextTab = null
    if (ev.key === 'ArrowRight') nextTab = order[(idx + 1) % order.length]
    else if (ev.key === 'ArrowLeft') nextTab = order[(idx - 1 + order.length) % order.length]
    else if (ev.key === 'Home') nextTab = order[0]
    else if (ev.key === 'End') nextTab = order[order.length - 1]
    if (!nextTab) return
    ev.preventDefault()
    setActiveTab(nextTab)
    if (nextTab === 'notes') setHasUnreadNotes(false)
    refs[nextTab]?.current?.focus?.()
  }

  const pinCount = Number(pinboardData?.active_count || 0)
  const noteCount = Array.isArray(notesData?.notes) ? notesData.notes.length : 0
  const activeTabId =
    activeTab === 'pinboard'
      ? 'hs-tab-pinboard'
      : activeTab === 'notes'
        ? 'hs-tab-notes'
        : 'hs-tab-metrics'
  const activePanelId =
    activeTab === 'pinboard'
      ? 'hs-panel-pinboard'
      : activeTab === 'notes'
        ? 'hs-panel-notes'
        : 'hs-panel-metrics'

  return jsxs('div', {
    className: 'hs-root',
    children: [
      jsx(StyleTag, {}),
      jsx('span', {
        className: 'hs-sr-only',
        role: 'status',
        'aria-live': 'polite',
        children: hasUnreadNotes ? 'New LCM-X session notes available.' : ''
      }),
      jsxs('div', {
        className: 'hs-header',
        children: [
          jsxs('div', {
            className: 'hs-tabs',
            role: 'tablist',
            'aria-label': 'Scribe views',
            onKeyDown: handleTabKeyDown,
            children: [
              jsxs('button', {
                ref: pinboardTabRef,
                id: 'hs-tab-pinboard',
                type: 'button',
                role: 'tab',
                'aria-selected': activeTab === 'pinboard',
                'aria-controls': 'hs-panel-pinboard',
                tabIndex: activeTab === 'pinboard' ? 0 : -1,
                className: `hs-tab${activeTab === 'pinboard' ? ' active' : ''}`,
                onClick: () => setActiveTab('pinboard'),
                children: [
                  'Pinboard',
                  jsx('span', { className: 'hs-count', children: String(pinCount) })
                ]
              }),
              jsxs('button', {
                ref: notesTabRef,
                id: 'hs-tab-notes',
                type: 'button',
                role: 'tab',
                'aria-selected': activeTab === 'notes',
                'aria-controls': 'hs-panel-notes',
                tabIndex: activeTab === 'notes' ? 0 : -1,
                className: `hs-tab${activeTab === 'notes' ? ' active' : ''}`,
                onClick: () => {
                  setActiveTab('notes')
                  setHasUnreadNotes(false)
                },
                children: [
                  'Session Notes',
                  jsx('span', { className: 'hs-count', children: String(noteCount) }),
                  hasUnreadNotes
                    ? jsx('span', {
                        className: 'hs-unread-dot',
                        title: 'New LCM-X session notes available',
                        'aria-hidden': 'true'
                      })
                    : null,
                  hasUnreadNotes
                    ? jsx('span', {
                        className: 'hs-sr-only',
                        children: ', new session notes available'
                      })
                    : null
                ]
              }),
              jsx('button', {
                ref: metricsTabRef,
                id: 'hs-tab-metrics',
                type: 'button',
                role: 'tab',
                'aria-selected': activeTab === 'metrics',
                'aria-controls': 'hs-panel-metrics',
                tabIndex: activeTab === 'metrics' ? 0 : -1,
                className: `hs-tab${activeTab === 'metrics' ? ' active' : ''}`,
                onClick: () => setActiveTab('metrics'),
                children: 'Metrics'
              })
            ]
          }),
          jsx('button', {
            type: 'button',
            className: 'hs-icon-btn',
            onClick: refreshAll,
            disabled: !sessionId,
            title: 'Refresh Pinboard, Session Notes, and Metrics',
            'aria-label': 'Refresh Pinboard, Session Notes, and Metrics',
            children: '↻'
          })
        ]
      }),
      jsx('div', {
        id: activePanelId,
        role: 'tabpanel',
        'aria-labelledby': activeTabId,
        className: 'hs-tabpanel',
        children: !sessionId
          ? jsx('div', {
              className: 'hs-body',
              children: jsx('div', {
                className: 'hs-empty',
                children: 'Open a chat session to use Scribe Pinboard, Session Notes, and Metrics.'
              })
            })
          : activeTab === 'pinboard'
            ? jsx(PinboardTab, {
                sessionId,
                data: pinboardData,
                loading: spLoading,
                error: spError,
                api,
                onReload: loadPinboard,
                onOpenPinSource: openPinSource
              })
            : activeTab === 'notes'
              ? jsx(SessionNotesTab, {
                  data: notesData,
                  loading: notesLoading,
                  error: notesError,
                  onPromote: handlePromoteNote,
                  onOpenNodeTurns: openNodeTurns,
                  focusNodeId: jumpTarget.nodeId,
                  focusNodeSeq: jumpTarget.seq
                })
              : jsx(MetricsTab, {
                  data: telemetryData,
                  loading: telemetryLoading,
                  error: telemetryError,
                  api,
                  onReload: loadTelemetry,
                  onJumpToNote: handleJumpToNote
                })
      }),
      jsx(VerbatimTurnDrawer, {
        drawer,
        onClose: closeDrawer,
        onLoadMore: loadMoreDrawerTurns,
        onQuickPin: handleQuickPinFromDrawer
      })
    ]
  })
}

/* ---------- Plugin Registration ---------- */

export default {
  id: PLUGIN_ID,
  name: 'Hermes Scribe',
  description:
    'Companion Pinboard with Keep-style check-off archive and read-only LCM-X Session Notes DAG viewer.',
  register(ctx) {
    pluginCtx = ctx
    petCaller = createPetCaller({ pet: ctx.pet, getSettings: () => cachedSettings })
    refreshCachedSettings()

    ctx.onEvent(EVENT_PINBOARD, ev => {
      const payload = ev?.payload || ev
      notifySubscribers(EVENT_PINBOARD, payload)
      if (payload?.action === 'pin') {
        petCaller?.say('Pinned note to Scribe Pinboard.')
      }
    })
    ctx.onEvent(EVENT_NOTES, ev => {
      const payload = ev?.payload || ev
      notifySubscribers(EVENT_NOTES, payload)
      petCaller?.say('New session notes ready in Scribe.')
    })
    ctx.onEvent(EVENT_CONFIG, ev => {
      const payload = ev?.payload || ev
      refreshCachedSettings()
      notifySubscribers(EVENT_CONFIG, payload)
    })
    // Gentle safety poll only — live updates arrive via gateway events above.
    const stopPoll = ctx.setInterval(() => notifySubscribers('poll', null), FALLBACK_POLL_MS)

    const disposePill = installSelectionPill(ctx)
    ctx.onDispose(() => {
      if (typeof stopPoll === 'function') {
        stopPoll()
      }
      disposePill()
      try {
        ctx.pet?.clear?.('scribe')
      } catch {
        // Ignore if pet unavailable
      }
      petCaller = null
      eventSubscribers.clear()
      pluginCtx = null
    })

    const PANE_FULL_ID = `${PLUGIN_ID}:pane`
    ctx.register({
      id: 'pane',
      area: 'panes',
      title: '  Scribe',
      data: { placement: 'right', width: '380px' },
      render: () => jsx(ScribePane, {})
    })

    // Ensure a remembered Close/dismiss never strands the Scribe tab across
    // plugin reloads or toggle off/on cycles (matches Hermes Desktop SDK #102224).
    try {
      if (typeof host?.undismissPane === 'function') {
        host.undismissPane(PANE_FULL_ID)
      }
    } catch {
      // Non-fatal on older Desktop shells
    }

    // Command Palette entry (Ctrl+K -> "Open Scribe") to reveal/focus anytime.
    ctx.register({
      id: 'open-scribe',
      area: 'palette',
      data: {
        id: 'open-scribe',
        label: 'Open Scribe (Pinboard & Session Notes)',
        keywords: ['scribe', 'pinboard', 'session notes', 'lcm', 'notes'],
        run: () => {
          try {
            host?.undismissPane?.(PANE_FULL_ID)
            host?.revealPane?.(PANE_FULL_ID)
          } catch {
            // Non-fatal
          }
        }
      }
    })
  }
}
