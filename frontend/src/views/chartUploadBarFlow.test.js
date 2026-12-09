import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import { compileScript, parse } from '@vue/compiler-sfc'
import { computed, effectScope, nextTick, ref, watch } from 'vue'
import * as flow from './chartUploadRegionFlow.js'

const candidate = { id: 'P1', box: [0, 0, 1, 1], chart_types: ['bar'] }
const page = { page: 1, candidates: [candidate] }
const json = body => Response.json(body)
const imageFile = name => new File(['pixels'], name, { type: 'image/png' })
const ready = { status: 'ready', marker: 'auto' }
const pending = { status: 'awaiting_selection', chart_snapshot: 'snapshot' }

function detection(types) {
  return { kind: 'image', detection_method: 'vlm', is_composite: false,
    pages: [{ page: 1, candidates: [{ ...candidate, chart_types: types }] }] }
}

test('single full-image continuation requires an applicable bar type', () => {
  for (const type of ['pie', 'scatter', 'line', 'unknown']) {
    assert.equal(flow.continueSingleImageCandidate(detection([type]), () => assert.fail(type)), null)
  }
  assert.equal(flow.continueSingleImageCandidate(detection(['bar', 'pie']), () => assert.fail()), null)
  assert.equal(flow.continueSingleImageCandidate(detection(['grouped_bar']), () => 'read'), 'read')
})

test('chart status, distinct explanations and cell references retain their meanings', () => {
  assert.equal(flow.chartReadStatus({ status: 'ready', comparison_status: 'not_read' }), 'not_read')
  assert.equal(flow.chartReadStatus({ status: 'ready', comparison_status: 'review' }), null)
  assert.equal(flow.chartReadStatus({ status: 'recognized', comparison_status: 'unmatched_chart' }), 'recognized')
  assert.equal(flow.comparisonReason({ chart_read_reason: '模糊', comparison_reason: '模糊' }), '模糊')
  assert.equal(flow.comparisonReason({ chart_read_reason: '可读', comparison_reason: '差异' }), '读图：可读；对照：差异')
  for (const cell of ['D2', 'Sheet1!D2']) assert.equal(flow.sourceCellLabel({source_sheet: 'Sheet1', source_cell: cell}), 'Sheet1!D2')
})

// Compile the actual component setup. Replace browser I/O while using Vue's real refs and watchers.
const source = readFileSync(new URL('./ChartUpload.vue', import.meta.url), 'utf8')
const script = compileScript(parse(source).descriptor, { id: 'bar-flow-test', genDefaultAs: 'Component' })
function panel(t, fetch) {
  const history = []
  let onExit
  const scope = effectScope()
  const context = { computed, ref, watch, ...flow, fetch, crypto: globalThis.crypto, setTimeout, clearTimeout,
    DOMException, AbortController, FormData, Blob, defaultProviderId: ref('p'), providers: ref([{ id: 'p', model: 'm' }]),
    onMounted() {}, onBeforeUnmount(callback) { onExit = callback },
    saveHistoryRecord(record) { history.push(record); return Promise.resolve() },
    sessionStorage: { setItem() {} }, AppIcon: {}, ChartDiagnostics: {}, ScatterCoverageOverlay: {}, PieOverlay: {},
    sha256Hex() { throw Error('native hash expected') }, historyFile() {}, loadProviders() {} }
  const component = vm.runInNewContext(script.content.replace(/^import .*$/gm, '') + '\nComponent', context)
  const state = scope.run(() => component.setup({}, { expose() {}, emit() {} }))
  state.image.value = state.regionFile.value = imageFile('plot.png')
  t.after(() => { onExit(); scope.stop() })
  return { state, history }
}

test('manual source confirmation is isolated and forced pending responses invalidate the automatic key', async t => {
  const requests = []
  const analyses = [pending, { ...ready, marker: 'manual' }, pending]
  const { state } = panel(t, async (url, options) => {
    requests.push({ url, method: options?.method || 'GET', signal: options?.signal })
    if (url.endsWith('/regions/analyze')) return json(analyses.shift())
    return json({ found: false })
  })
  const key = await state.resultCacheKey(candidate, page)
  const disabled = { ...candidate, enhancement: { enabled: false } }
  assert.notEqual(await state.resultCacheKey(disabled, page), key)
  state.regionFile.value = imageFile('renamed.png')
  assert.notEqual(await state.resultCacheKey(candidate, page), key)
  await state.readRegion(candidate, page)
  await state.confirmCandidate({ sheet: 'Manual' })
  assert.equal(state.result.value.marker, 'manual')
  await state.readRegion(candidate, page, undefined, true)
  assert.equal(state.result.value.status, 'awaiting_selection')
  assert.deepEqual(requests.map(r => r.method), ['GET', 'POST', 'POST', 'POST', 'DELETE'])
  assert.equal(requests[0].url, requests.at(-1).url)
  assert.ok(requests.every(r => r.signal instanceof AbortSignal))
})

test('cache failure falls back to recognition and an aborted late result cannot overwrite the next result', async t => {
  let resolveOld
  let oldRequest
  const started = new Promise(resolve => { oldRequest = resolve })
  let runs = 0
  const { state } = panel(t, async (url, options) => {
    if (!options?.method) throw Error('offline cache')
    if (options.method === 'PUT') return json({})
    if (++runs === 1) {
      oldRequest(options.signal)
      return new Promise(resolve => { resolveOld = resolve })
    }
    return json(ready)
  })
  const first = state.readRegion(candidate, page)
  const oldSignal = await started
  const second = state.readRegion(candidate, page, undefined, true)
  assert.equal(oldSignal.aborted, true)
  await second
  resolveOld(json({ ...ready, marker: 'late' }))
  await first
  assert.equal(state.result.value.marker, 'auto')
  assert.equal(state.error.value, '')
})

test('locate can be stopped and pie settings participate in busy state and saved panel history', async t => {
  let started
  const requested = new Promise(resolve => { started = resolve })
  let respond
  const { state, history } = panel(t, async (_, options) => {
    started(options.signal)
    return new Promise(resolve => { respond = resolve })
  })
  const locating = state.findRegions()
  const signal = await requested
  state.stopRun()
  respond(json(detection(['pie'])))
  await locating
  assert.equal(signal.aborted, true)
  assert.equal(state.regionResult.value, null)
  state.selectPanel(candidate, page, 'general')
  state.pieBusy.value = true
  assert.equal(state.busy.value, true)
  await nextTick()
  state.pieRuleText.value = 'saved rule'
  state.pieProposal.value = { sheet: 'Sheet1' }
  state.pieComparison.value = { score: 1 }
  await nextTick()
  await new Promise(resolve => setTimeout(resolve, 750))
  const saved = history.at(-1).panelCache['1:P1'].general
  assert.equal(saved.pieRuleText, 'saved rule')
  assert.equal(saved.pieProposal.sheet, 'Sheet1')
  assert.equal(saved.pieComparison.score, 1)
})

test('diagnostic tick overlay requires one physical vertical axis', () => {
  const source = readFileSync(new URL('../components/ChartDiagnostics.vue', import.meta.url), 'utf8')
  const script = compileScript(parse(source).descriptor, { id: 'diagnostic-test', genDefaultAs: 'Component' })
  const component = vm.runInNewContext(script.content.replace(/^import .*$/gm, '') + '\nComponent',
    { computed, sourceCellLabel: flow.sourceCellLabel })
  const ticks = [{ value: 10, coordinate: 0.5 }]
  const row = axis_id => ({ axis: { axis_id, value_axis: 'y', ticks } })
  function visibleTicks(rows, observation = {}) {
    const result = { chart_rows: rows, chart: { observation } }
    return component.setup({ result }, { expose() {} }).yTicks.value.length
  }
  assert.equal(visibleTicks([row('a')]), 1)
  assert.equal(visibleTicks([row('a'), row('b')]), 0)
  assert.equal(visibleTicks([row('a')], { y_axes: { a: {}, b: {} } }), 0)
})
