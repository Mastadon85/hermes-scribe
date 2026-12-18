// Headless Node tests for desktop/plugin.js (run via `node --test`).
// Uses Node 22's built-in module.register() loader hook so the ACTUAL desktop/plugin.js
// is imported and exercised without npm packages or a browser.

import assert from 'node:assert/strict'
import fs from 'node:fs'
import { register } from 'node:module'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
register('./sdk_stub_loader.mjs', import.meta.url)

const PLUGIN_PATH = path.resolve(__dirname, '..', '..', 'desktop', 'plugin.js')
const pluginMod = await import('../../desktop/plugin.js')
const pluginDefault = pluginMod.default

function flattenText(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return ''
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(flattenText).join(' ')
  if (node && node.$$vnode) {
    if (typeof node.type === 'function') {
      return flattenText(node.type(node.props || {}))
    }
    return flattenText(node.props?.children)
  }
  return ''
}

test('desktop/plugin.js uses ONLY the 3 allowed Hermes Desktop SDK imports and plain ESM', () => {
  const source = fs.readFileSync(PLUGIN_PATH, 'utf8')
  const importMatches = [...source.matchAll(/^\s*import\s+.+?\s+from\s+['"]([^'"]+)['"]/gm)]
  const specifiers = importMatches.map(m => m[1]).sort()
  assert.deepEqual(specifiers, ['@hermes/plugin-sdk', 'react', 'react/jsx-runtime'])
  // Ensure no uncompiled JSX return statements slipped in
  assert.equal(/return\s*</m.test(source), false)
})

test('pure formatters handle tokens, sentinel timestamps, blank models, and Electron error unwrapping', () => {
  assert.equal(pluginMod.formatCompactTokens(0), '0')
  assert.equal(pluginMod.formatCompactTokens(599), '599')
  assert.equal(pluginMod.formatCompactTokens(39826), '39.8k')
  assert.equal(pluginMod.formatCompactTokens(2005), '2.0k')

  // Reject 2000-01-01 and 1970-01-01 sentinels
  assert.equal(pluginMod.formatShortTime('2000-01-01T00:00:00+00:00'), '')
  assert.equal(pluginMod.formatShortTime('1970-01-01T00:00:00+00:00'), '')
  assert.equal(pluginMod.formatShortTime(null), '')
  assert.notEqual(pluginMod.formatShortTime('2026-12-15T15:51:58.973227+00:00'), '')

  // Blank / whitespace model strings normalize to null (no blank badge rendered)
  assert.equal(pluginMod.normalizeModelBadge(null), null)
  assert.equal(pluginMod.normalizeModelBadge(''), null)
  assert.equal(pluginMod.normalizeModelBadge('   '), null)
  assert.equal(pluginMod.normalizeModelBadge(' gemini-2.5-flash-lite '), 'gemini-2.5-flash-lite')

  // Electron IPC wrapped FastAPI error unwrapping
  const wrapped = new Error(
    `Error invoking remote method 'hermes:api': Error: 409: {"detail":"Pinboard token budget exceeded"}`
  )
  assert.equal(pluginMod.unwrapApiError(wrapped), 'Pinboard token budget exceeded')

  // Budget meter math & tone thresholds
  assert.equal(pluginMod.computeBudgetPercent(0, 1500), 0)
  assert.equal(pluginMod.computeBudgetPercent(1200, 1500), 80)
  assert.equal(pluginMod.computeBudgetPercent(2000, 1500), 100)
  assert.equal(pluginMod.budgetTone(50), 'ok')
  assert.equal(pluginMod.budgetTone(82), 'warn')
  assert.equal(pluginMod.budgetTone(96), 'danger')
})

test('category and depth filters operate deterministically', () => {
  const pins = [
    { pin_id: 'p1', category: 'constraint' },
    { pin_id: 'p2', category: 'decision' },
    { pin_id: 'p3', category: 'note' }
  ]
  assert.equal(pluginMod.filterPinsByCategory(pins, 'all').length, 3)
  assert.deepEqual(
    pluginMod.filterPinsByCategory(pins, 'constraint').map(p => p.pin_id),
    ['p1']
  )

  const notes = [
    { node_id: 1, depth: 0 },
    { node_id: 2, depth: 0 },
    { node_id: 6, depth: 1 }
  ]
  assert.equal(pluginMod.filterNotesByDepth(notes, 'all').length, 3)
  assert.deepEqual(
    pluginMod.filterNotesByDepth(notes, 'leaf').map(n => n.node_id),
    [1, 2]
  )
  assert.deepEqual(
    pluginMod.filterNotesByDepth(notes, 'rollup').map(n => n.node_id),
    [6]
  )
})

test('createScribeApi calls exact /api/plugins/hermes-scribe/* routes and payloads', async () => {
  const calls = []
  const api = pluginMod.createScribeApi(async (reqPath, opts) => {
    calls.push({ reqPath, opts: opts || {} })
    return { ok: true }
  })

  await api.getPinboard('sess-1', 'constraint')
  await api.addPin({ session_id: 'sess-1', text: 'Pin A', snippet: 'Pin A', category: 'constraint', source: 'user' })
  await api.updatePin('pin_abc', { text: 'Pin A2', category: 'decision' })
  await api.deletePin('pin_abc')
  await api.getPinSource('pin_abc', 3)
  await api.getNotes('sess-1')
  await api.getNodeTurns(6, 50, 10)
  await api.setSyncMode('pull_tool_with_flag')

  assert.equal(calls[0].reqPath, '/pinboard?session_id=sess-1&category=constraint')
  assert.equal(calls[1].reqPath, '/pinboard/pin')
  assert.equal(calls[1].opts.method, 'POST')
  assert.equal(calls[1].opts.body.snippet, 'Pin A')
  assert.equal(calls[2].reqPath, '/pinboard/pin_abc')
  assert.equal(calls[2].opts.method, 'PATCH')
  assert.equal(calls[3].reqPath, '/pinboard/pin_abc')
  assert.equal(calls[3].opts.method, 'DELETE')
  assert.equal(calls[4].reqPath, '/pinboard/pin_abc/source?window=3')
  assert.equal(calls[5].reqPath, '/notes?session_id=sess-1')
  assert.equal(calls[6].reqPath, '/notes/6/turns?limit=50&offset=10')
  assert.equal(calls[7].reqPath, '/config/sync-mode')
  assert.deepEqual(calls[7].opts.body, { sync_mode: 'pull_tool_with_flag' })
})

test('default export register(ctx) registers right-hand pane, live events, non-tight poll, and clean dispose', () => {
  assert.equal(pluginDefault.id, 'hermes-scribe')
  const registered = []
  const events = []
  const intervals = []
  let disposeFn = null

  const fakeCtx = {
    rest: async () => ({ ok: true }),
    onEvent(name, fn) {
      events.push({ name, fn })
      return () => {}
    },
    setInterval(fn, ms) {
      intervals.push(ms)
      return () => {}
    },
    setTimeout() {
      return () => {}
    },
    addEventListener() {
      return () => {}
    },
    onDispose(fn) {
      disposeFn = fn
    },
    register(contrib) {
      registered.push(contrib)
      return () => {}
    }
  }

  pluginDefault.register(fakeCtx)

  assert.equal(registered.length, 2)
  assert.equal(registered[0].area, 'panes')
  assert.equal(registered[0].title.trim(), 'Scribe')
  assert.equal(registered[0].data.placement, 'right')
  assert.equal(registered[1].area, 'palette')
  assert.equal(registered[1].id, 'open-scribe')
  assert.equal(typeof registered[1].data.run, 'function')

  const eventNames = events.map(e => e.name).sort()
  assert.deepEqual(eventNames, [
    'plugin.hermes-scribe.config_updated',
    'plugin.hermes-scribe.notes_updated',
    'plugin.hermes-scribe.pinboard_updated'
  ])

  // Ensure no tight polling (fallback interval >= 30s)
  assert.equal(intervals.length, 1)
  assert.ok(intervals[0] >= 30000, `Expected gentle fallback poll >= 30000ms, got ${intervals[0]}`)

  // Render ScribePane headlessly to verify both tabs exist in the tree
  const rendered = registered[0].render()
  const text = flattenText(rendered)
  assert.match(text, /Pinboard/)
  assert.match(text, /Session Notes/)

  assert.equal(typeof disposeFn, 'function')
  disposeFn()
})

test('VerbatimTurnDrawer renders turns, pagination, and long-content expand controls', () => {
  const longText = 'A'.repeat(600)
  const vnode = pluginMod.VerbatimTurnDrawer({
    drawer: {
      title: 'Depth 1 · Arc-Level Outcomes',
      loading: false,
      error: '',
      total: 492,
      turns: [
        {
          store_id: 1,
          msg_id: 147573,
          role: 'user',
          content: longText,
          event_time_iso: '2026-12-15T15:51:58.973227+00:00',
          tool_calls: [{ function: { name: 'terminal' } }]
        }
      ]
    },
    onClose: () => {},
    onLoadMore: () => {},
    onQuickPin: () => {}
  })
  const text = flattenText(vnode)
  assert.match(text, /Arc-Level Outcomes/)
  assert.match(text, /1 of 492 turn/)
  assert.match(text, /tools: terminal/)
  assert.match(text, /Show full \(600 chars\)/)
  assert.match(text, /Load more turns \(491 remaining\)/)
})

test('computePillPosition anchors floating pill to mouse release coordinates and clamps to viewport', () => {
  const pos = pluginMod.computePillPosition(
    { x: 920, y: 400 },
    { left: 40, top: 380, right: 950 },
    { width: 1400, height: 900 },
    { width: 240, height: 34 }
  )
  // Centered around mouse release x=920 (NOT jumped back to wrapped line left=40!)
  assert.equal(pos.left, 800)
  assert.equal(pos.top, 400 - 34 - 12)

  // Near top edge flips cleanly below cursor release point
  const topEdge = pluginMod.computePillPosition(
    { x: 20, y: 12 },
    { left: 20, top: 12 },
    { width: 1200, height: 800 },
    { width: 240, height: 34 }
  )
  assert.equal(topEdge.left, 10)
  assert.equal(topEdge.top, 26)
})

test('MarkdownSummary, stripExpandHintParagraph, and formatTimeRange render cleanly', () => {
  const rawSummary = [
    '## Current State: #562 Fix',
    '- Updated `chat_view.dart` to fix **Jump to Latest**.',
    '- Verified `pytest` passes.',
    '',
    'Expand for details about: full diff and scrubber logs.'
  ].join('\n')

  const deduped = pluginMod.stripExpandHintParagraph(rawSummary, 'full diff and scrubber logs.')
  assert.equal(deduped.includes('Expand for details about'), false)
  assert.equal(deduped.includes('chat_view.dart'), true)

  // Keeps summary untouched when expand_hint is empty
  assert.equal(
    pluginMod.stripExpandHintParagraph('Plain summary.\nExpand for details about: x', ''),
    'Plain summary.\nExpand for details about: x'
  )

  const blocks = pluginMod.parseSummaryMarkdown(deduped)
  assert.equal(blocks[0].type, 'heading')
  assert.equal(blocks[1].type, 'list')
  assert.equal(blocks[1].items.length, 2)

  const vnode = pluginMod.MarkdownSummary({ text: deduped })
  const rendered = flattenText(vnode)
  assert.match(rendered, /#562 Fix/)
  assert.match(rendered, /chat_view\.dart/)
  assert.match(rendered, /Jump to Latest/)

  // Time range formatting: distinct start & end show range with en-dash; sentinels ignored
  const range = pluginMod.formatTimeRange(
    '2026-12-15T15:51:58.000Z',
    '2026-12-15T19:06:11.000Z'
  )
  assert.equal(range.includes('–'), true)
  const same = pluginMod.formatTimeRange(
    '2026-12-15T15:51:10.000Z',
    '2026-12-15T15:51:45.000Z'
  )
  assert.equal(same.includes('–'), false)
  assert.equal(pluginMod.formatTimeRange('2000-01-01T00:00:00Z', '1970-01-01T00:00:00Z'), '')
})

test('createPetCaller respects opt-in setting, pet.visible gate, missing pet, and rate-limit cooldown', () => {
  const spoken = []
  let visible = true
  let now = 100000
  let settings = { pet_callouts: false, pet_min_interval_s: 60 }

  const fakePet = {
    visible: { get: () => visible },
    say(text, opts) {
      spoken.push({ text, opts })
      return () => {}
    }
  }

  const caller = pluginMod.createPetCaller({
    pet: fakePet,
    getSettings: () => settings,
    nowFn: () => now
  })

  // Off by default -> silent no-op
  assert.equal(caller.say('Should stay quiet'), false)
  assert.equal(spoken.length, 0)

  // Enabled but pet hidden -> silent no-op
  settings = { pet_callouts: true, pet_min_interval_s: 60 }
  visible = false
  assert.equal(caller.say('Pet hidden'), false)
  assert.equal(spoken.length, 0)

  // Enabled and visible -> speaks once, then rate-limited for 60s
  visible = true
  assert.equal(caller.say('New session notes ready in Scribe.'), true)
  assert.equal(spoken.length, 1)
  assert.equal(spoken[0].opts.id, 'scribe')

  now += 15000 // Only 15s later -> suppressed by 60s cooldown
  assert.equal(caller.say('Second rapid edit'), false)
  assert.equal(spoken.length, 1)

  now += 50000 // Total 65s later -> allowed again
  assert.equal(caller.say('Cooldown elapsed'), true)
  assert.equal(spoken.length, 2)

  // Missing pet degrades cleanly without throwing
  const nullCaller = pluginMod.createPetCaller({
    pet: undefined,
    getSettings: () => ({ pet_callouts: true, pet_min_interval_s: 60 })
  })
  assert.equal(nullCaller.say('No pet installed'), false)
})

test('Keep check-off helpers, API routes, long-pin full expansion, and agent reason badge', () => {
  // 1. Verify new check/uncheck/clearChecked API routes
  const calls = []
  const api = pluginMod.createScribeApi((path, opts) => {
    calls.push({ path, opts })
    return Promise.resolve({ ok: true })
  })
  api.checkPin('pin_abc', 'Completed in PR #9')
  api.uncheckPin('pin_abc')
  api.clearChecked('sess-1')
  api.getPinboard('sess-1', null, 'checked', 'pkce')
  assert.equal(calls[0].path, '/pinboard/pin_abc/check')
  assert.equal(calls[0].opts.method, 'POST')
  assert.equal(calls[0].opts.body.reason, 'Completed in PR #9')
  assert.equal(calls[1].path, '/pinboard/pin_abc/uncheck')
  assert.equal(calls[2].path, '/pinboard/clear-checked')
  assert.equal(calls[2].opts.body.session_id, 'sess-1')
  assert.equal(calls[3].path, '/pinboard?session_id=sess-1&status=checked&query=pkce')

  // 2. Long-pin expansion must show 100% of stored text without trailing ellipsis
  const longText = `${'Detailed architectural constraint '.repeat(18)}FINAL_SENTINEL_WORD.`
  assert.equal(longText.length > 550, true)
  const collapsed = pluginMod.formatPinDisplayText(longText, false, 220)
  assert.equal(collapsed.isLongPin, true)
  assert.equal(collapsed.displayText.endsWith('…'), true)
  assert.equal(collapsed.displayText.includes('FINAL_SENTINEL_WORD'), false)
  const expanded = pluginMod.formatPinDisplayText(longText, true, 220)
  assert.equal(expanded.displayText, longText)
  assert.equal(expanded.displayText.includes('FINAL_SENTINEL_WORD.'), true)

  // 3. Checked attribution badge & PinboardTab Keep-style check-off rendering
  const agentChecked = {
    pin_id: 'pin_done1',
    text: 'Old migration task',
    category: 'spec',
    source: 'user',
    status: 'checked',
    checked_by: 'agent',
    checked_reason: 'Merged in v0.2',
    est_tokens: 12
  }
  assert.equal(
    pluginMod.formatCheckedAttribution(agentChecked),
    'Checked by Agent · Merged in v0.2'
  )
  assert.equal(
    pluginMod.formatCheckedAttribution({ ...agentChecked, checked_reason: '' }),
    'Checked by Agent'
  )

  const spData = {
    est_tokens: 18,
    max_tokens: 1500,
    active_count: 1,
    checked_count: 1,
    sync_mode: 'header_plus_tail_delta',
    items: [
      {
        pin_id: 'pin_active1',
        text: 'Keep lcm.db strictly read-only.',
        category: 'constraint',
        source: 'user',
        status: 'active',
        est_tokens: 18
      }
    ],
    checked_items: [agentChecked]
  }
  const part = pluginMod.partitionPinboardItems(spData, 'all')
  assert.equal(part.activeItems.length, 1)
  assert.equal(part.checkedItems.length, 1)

  const vnode = pluginMod.PinboardTab({
    sessionId: 'sess-1',
    data: spData,
    loading: false,
    error: '',
    api,
    onReload: async () => {},
    onOpenPinSource: () => {}
  })
  const text = flattenText(vnode)
  assert.match(text, /Keep lcm\.db strictly read-only\./)
  assert.match(text, /Checked \(1\)/)
  assert.match(text, /Clear checked/)
})

test('SessionNotesTab DAG Tree view hides condensed children under rollups and supports keyword search', () => {
  const notes = [
    {
      node_id: 1,
      depth: 0,
      headline: 'Workflow setup for acme/gateway',
      summary: 'Established Draft-then-HITL workflow.',
      token_count: 420,
      source_token_count: 18000,
      source_count: 120,
      source_type: 'messages',
      child_node_ids: [],
      model: null,
      expand_hint: ''
    },
    {
      node_id: 2,
      depth: 0,
      headline: 'Jump-to-latest scrollbar bugfix',
      summary: 'Fixed sticky scroll edge case in chat_view.dart.',
      token_count: 380,
      source_token_count: 15000,
      source_count: 110,
      source_type: 'messages',
      child_node_ids: [],
      model: null,
      expand_hint: ''
    },
    {
      node_id: 6,
      depth: 1,
      headline: 'Workflow & Jump-to-Latest Rollup',
      summary: 'Consolidated workflow standardization and #562 scroll fix.',
      token_count: 599,
      source_token_count: 33000,
      source_count: 230,
      source_type: 'nodes',
      child_node_ids: [1, 2],
      model: null,
      expand_hint: ''
    },
    {
      node_id: 5,
      depth: 0,
      headline: 'Issue #563 timeline scrubber redesign',
      summary: 'Turn timeline scrubber into the primary anchor control.',
      token_count: 510,
      source_token_count: 22000,
      source_count: 95,
      source_type: 'messages',
      child_node_ids: [],
      model: null,
      expand_hint: ''
    }
  ]

  // 1. DAG tree builds frontier [6, 5] and nests [1, 2] under 6
  const dag = pluginMod.buildNotesDagTree(notes)
  assert.deepEqual(
    dag.frontierNotes.map(n => n.node_id),
    [6, 5]
  )
  assert.deepEqual(
    (dag.childrenByParentId.get(6) || []).map(n => n.node_id),
    [1, 2]
  )
  assert.equal(dag.condensedIds.has(1), true)
  assert.equal(dag.condensedIds.has(2), true)
  assert.equal(dag.condensedIds.has(5), false)

  // 2. Keyword search matching a condensed child retains its parent rollup and flags auto-expand
  const searchRes = pluginMod.filterNotesTreeByQuery(
    dag.frontierNotes,
    dag.childrenByParentId,
    'chat_view.dart'
  )
  assert.deepEqual(
    searchRes.visibleFrontier.map(n => n.node_id),
    [6]
  )
  assert.equal(searchRes.autoExpandParentIds.has(6), true)

  // 3. Default Tree view renders frontier cards + "2 child notes" disclosure and hides condensed leaves at top level
  const vnode = pluginMod.SessionNotesTab({
    data: { available: true, notes },
    loading: false,
    error: '',
    onPromote: async () => {},
    onOpenNodeTurns: () => {}
  })
  const text = flattenText(vnode)
  assert.match(text, /Tree \(2\)/)
  assert.match(text, /Flat \(4\)/)
  assert.match(text, /Workflow & Jump-to-Latest Rollup/)
  assert.match(text, /2 child notes/)
  assert.match(text, /Issue #563 timeline scrubber redesign/)
  assert.equal(text.includes('Jump-to-latest scrollbar bugfix'), false)
})

function findElements(node, predicate, acc = []) {
  if (!node || typeof node !== 'object') return acc
  if (Array.isArray(node)) {
    for (const child of node) findElements(child, predicate, acc)
    return acc
  }
  if (predicate(node)) acc.push(node)
  if (node.props && node.props.children) {
    findElements(node.props.children, predicate, acc)
  }
  return acc
}

test('Impeccable audit fixes (#1-#6): pagination, labels, ARIA tabs, category badges, semantics, and cleanup', async () => {
  // #1: Promoted-pin drawer shows Load More when backed by an LCM node, hides when non-paginatable
  const promotedPinDrawer = pluginMod.VerbatimTurnDrawer({
    drawer: {
      kind: 'pin',
      nodeId: 30,
      canLoadMore: true,
      title: 'Promoted Note Source Turns',
      loading: false,
      error: '',
      total: 120,
      offset: 60,
      turns: [{ store_id: 1, role: 'user', content: 'Turn 1' }]
    },
    onClose: () => {},
    onLoadMore: () => {},
    onQuickPin: () => {}
  })
  assert.equal(promotedPinDrawer.props['aria-modal'], 'true')
  assert.match(flattenText(promotedPinDrawer), /Load more turns \(119 remaining\)/)

  const stateMsgPinDrawer = pluginMod.VerbatimTurnDrawer({
    drawer: {
      kind: 'pin',
      nodeId: null,
      canLoadMore: false,
      title: 'Source Message Context',
      loading: false,
      error: '',
      total: 5,
      offset: 1,
      turns: [{ store_id: 1, role: 'user', content: 'Turn 1' }]
    },
    onClose: () => {},
    onLoadMore: () => {},
    onQuickPin: () => {}
  })
  assert.equal(flattenText(stateMsgPinDrawer).includes('Load more turns'), false)

  // #1 API helper supports limit/offset on getPinSource
  const calls = []
  const api = pluginMod.createScribeApi(async (reqPath) => {
    calls.push(reqPath)
    return { ok: true }
  })
  await api.getPinSource('pin_1', 2, 60, 0)
  assert.equal(calls[0], '/pinboard/pin_1/source?window=2&limit=60&offset=0')

  // #2 & #6: Draft textarea has aria-label and card badges format category labels (parking_lot -> Parking Lot)
  assert.equal(pluginMod.formatCategoryLabel('parking_lot'), 'Parking Lot')
  assert.equal(pluginMod.formatCategoryLabel('constraint'), 'Constraint')

  const pinVnode = pluginMod.PinboardTab({
    sessionId: 'sess-1',
    data: {
      sync_mode: 'header_plus_tail_delta',
      est_tokens: 40,
      max_tokens: 1500,
      active_count: 1,
      checked_count: 0,
      items: [
        {
          pin_id: 'pin_pl',
          text: 'Revisit retry backoff later.',
          category: 'parking_lot',
          source: 'user',
          status: 'active',
          est_tokens: 10
        }
      ],
      checked_items: []
    },
    loading: false,
    error: '',
    api,
    onReload: async () => {},
    onOpenPinSource: () => {}
  })
  const textareas = findElements(pinVnode, el => el.type === 'textarea')
  assert.ok(textareas.length >= 1)
  assert.equal(textareas[0].props['aria-label'], 'New pin text')

  const pinText = flattenText(pinVnode)
  assert.match(pinText, /Parking Lot/)
  assert.equal(pinText.includes('parking_lot'), false)

  // #5: ScribePane wires complete ARIA tablist -> tab (id, aria-controls) -> tabpanel (id, aria-labelledby) + status region
  const paneVnode = pluginMod.ScribePane()
  const tabs = findElements(paneVnode, el => el.props?.role === 'tab')
  const panels = findElements(paneVnode, el => el.props?.role === 'tabpanel')
  const statuses = findElements(paneVnode, el => el.props?.role === 'status')
  assert.equal(tabs.length, 3)
  assert.equal(tabs[0].props.id, 'hs-tab-pinboard')
  assert.equal(tabs[0].props['aria-controls'], 'hs-panel-pinboard')
  assert.equal(tabs[1].props.id, 'hs-tab-notes')
  assert.equal(tabs[1].props['aria-controls'], 'hs-panel-notes')
  assert.equal(tabs[2].props.id, 'hs-tab-metrics')
  assert.equal(tabs[2].props['aria-controls'], 'hs-panel-metrics')
  assert.equal(panels.length, 1)
  assert.equal(panels[0].props.id, 'hs-panel-pinboard')
  assert.equal(panels[0].props['aria-labelledby'], 'hs-tab-pinboard')
  assert.equal(statuses.length, 1)

  // #6: Markdown headings render semantic <h4> elements instead of <div>
  const mdVnode = pluginMod.MarkdownSummary({ text: '### Migration Plan\n- Step 1' })
  const h4s = findElements(mdVnode, el => el.type === 'h4')
  assert.equal(h4s.length, 1)
  assert.match(flattenText(h4s[0]), /Migration Plan/)

  // #6: Palette keywords have no duplicates and ctx.setInterval disposer is called on dispose
  let intervalDisposed = false
  let disposeFn = null
  const registered = []
  pluginDefault.register({
    rest: async () => ({ ok: true }),
    onEvent: () => () => {},
    setInterval: () => () => {
      intervalDisposed = true
    },
    setTimeout: () => () => {},
    addEventListener: () => () => {},
    onDispose: fn => {
      disposeFn = fn
    },
    register: contrib => {
      registered.push(contrib)
      return () => {}
    }
  })
  const palette = registered.find(c => c.area === 'palette')
  assert.equal(new Set(palette.data.keywords).size, palette.data.keywords.length)
  disposeFn()
  assert.equal(intervalDisposed, true)
})

test('Tab 3 MetricsTab renders pure-SVG cockpit with LCM-X, degrades cleanly without LCM-X, and formats exports', async () => {
  const calls = []
  const api = pluginMod.createScribeApi(async (reqPath) => {
    calls.push(reqPath)
    return { ok: true }
  })
  await api.getTelemetry('sess-m1')
  assert.equal(calls[0], '/telemetry?session_id=sess-m1')

  const fullTelemetry = {
    session_id: 'sess-m1',
    lcm: {
      available: true,
      node_count: 15,
      frontier_count: 15,
      total_raw_tokens: 340500,
      frontier_summary_tokens: 17291,
      reclaimed_tokens: 323209,
      compression_ratio: 19.7,
      saved_pct: 94.9,
      total_messages: 1062,
      wall_duration_min: 173.0,
      cadence: { avg_min: 11.5, avg_msgs: 70.8 },
      depth_counts: { d0: 15, d1: 0, d2_plus: 0 },
      frontier_depth_counts: { d0: 15, d1: 0, d2_plus: 0 },
      avg_leaf_tokens: 1153,
      d0_rollup_warning: true,
      peak_burn: {
        node_id: 5,
        index: 5,
        tok_per_min: 5766.7,
        start_iso: '2026-12-16T22:18:00+00:00',
        headline: 'Tool output burst'
      },
      series: [
        {
          index: 1,
          node_id: 1,
          depth: 0,
          start_iso: '2026-12-16T21:39:00+00:00',
          end_iso: '2026-12-16T21:45:00+00:00',
          duration_min: 6.0,
          raw_tokens: 21900,
          summary_tokens: 1500,
          ratio: 14.6,
          tok_per_min: 3650.0,
          msg_count: 36,
          headline: 'Gateway cutover verified'
        },
        {
          index: 2,
          node_id: 5,
          depth: 0,
          start_iso: '2026-12-16T22:18:00+00:00',
          end_iso: '2026-12-16T22:21:00+00:00',
          duration_min: 3.0,
          raw_tokens: 17300,
          summary_tokens: 588,
          ratio: 29.4,
          tok_per_min: 5766.7,
          msg_count: 22,
          headline: 'Tool output burst'
        }
      ]
    },
    pinboard: {
      active_count: 7,
      checked_count: 2,
      est_tokens: 412,
      max_tokens: 1500,
      budget_pct: 27.5,
      version: 9,
      by_category: { constraint: { count: 3, est_tokens: 200 }, parking_lot: { count: 2, est_tokens: 100 } },
      by_source: {
        user: { count: 4, est_tokens: 260 },
        agent: { count: 2, est_tokens: 110 },
        auto: { count: 1, est_tokens: 42 }
      }
    },
    sync: {
      sync_mode: 'header_plus_tail_delta',
      turn_count: 25,
      cache_clean_turns: 21,
      cache_clean_pct: 84.0,
      total_injected_tokens: 1600,
      avg_injected_tokens_per_turn: 64.0,
      est_full_rewrite_tokens: 15800,
      est_tokens_saved: 14200
    }
  }

  // 1) Render with full LCM-X + Pinboard telemetry
  const fullVnode = pluginMod.MetricsTab({
    data: fullTelemetry,
    loading: false,
    error: '',
    api,
    onReload: async () => {},
    onJumpToNote: () => {}
  })
  const fullText = flattenText(fullVnode)
  assert.match(fullText, /19\.7×/)
  assert.match(fullText, /94\.9% saved/)
  assert.match(fullText, /323\.2k tok/)
  assert.match(fullText, /15 D0 · 0 rollups/)
  assert.match(fullText, /84%/)
  assert.match(fullText, /Compaction Ledger \(2\)/)
  assert.match(fullText, /Parking Lot 2/)
  assert.match(fullText, /Copy MD/)
  assert.match(fullText, /Copy JSON/)
  const svgs = findElements(fullVnode, el => el.type === 'svg')
  assert.ok(svgs.length >= 3, `Expected >= 3 inline SVGs (pulse, burn strip, radial arc), got ${svgs.length}`)

  // 2) Render standalone when lcm is null (no lcm.db)
  const soloVnode = pluginMod.MetricsTab({
    data: { ...fullTelemetry, lcm: null },
    loading: false,
    error: '',
    api,
    onReload: async () => {},
    onJumpToNote: () => {}
  })
  const soloText = flattenText(soloVnode)
  assert.match(soloText, /Pinboard & KV-Cache/)
  assert.match(soloText, /84%/)
  assert.equal(soloText.includes('Compaction Pulse'), false)

  // 3) Export formatters (Markdown + JSON) & burn velocity color
  const md = pluginMod.formatTelemetryMarkdown(fullTelemetry)
  assert.match(md, /# Hermes Scribe — Session Telemetry/)
  assert.match(md, /19\.7×/)
  assert.match(md, /## Compaction Ledger/)
  assert.match(md, /Gateway cutover verified/)
  const parsedJson = JSON.parse(pluginMod.formatTelemetryJson(fullTelemetry))
  assert.equal(parsedJson.lcm.compression_ratio, 19.7)
  assert.ok(pluginMod.burnVelocityColor(5766, 5766).includes('--hs-danger'))
  assert.equal(pluginMod.formatCompactTokens(1025500), '1.03M')
  assert.equal(pluginMod.formatCompactTokens(998800), '998.8k')
})
