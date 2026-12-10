import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import vm from 'node:vm'
import { compileScript, parse } from '@vue/compiler-sfc'
import { computed, effectScope, nextTick, ref, watch } from 'vue'
import { compile, createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import * as flow from './chartUploadRegionFlow.js'

const candidate = { id: 'P1', box: [0, 0, 1, 1], chart_types: ['bar'] }
const page = { page: 1, candidates: [candidate] }
const json = body => Response.json(body)
const imageFile = name => new File(['pixels'], name, { type: 'image/png' })
const ready = { status: 'ready', marker: 'auto' }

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
  assert.equal(flow.sourceCellLabel({source_sheet:'Sheet1',source_cell:'D3:D3 (mean, n=1)'}),'Sheet1!D3')
  assert.equal(flow.sourceCellLabel({source_sheet:'Sheet1',source_cell:'D3:D5 (mean, n=3)'}),'Sheet1!D3:D5 (mean, n=3)')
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

test('count rows show the exact contributing addresses and measured agreement', t => {
  const { state } = panel(t)
  state.result.value = { candidate: { mode: 'count_distinct', id_col: 'AB' } }
  const row = { source_sheet: 'Table S5', source_rows: [7, 25, 102], chart_read_status: 'recognized' }
  assert.equal(state.sourceLocation(row), 'Table S5!AB7、AB25、AB102')
  assert.equal(state.sourceLocation({ ...row, source_rows: [] }), '—')
  assert.equal(state.barResultLabel(row, 'matched'), '一致')
  assert.equal(state.barResultLabel(row, 'different'), '差异')
})

test('numbered bar markers link to the same evidence row after filtering and reset with the panel', async t => {
  const { state } = panel(t)
  state.result.value = {
    metric: { display: '1/3' }, crop_preview_data_url: 'crop', enhanced_preview_data_url: 'enhanced',
    enhancement: { reader_input: 'enhanced' },
    comparison: [
      { comparison_status: 'matched', chart_value: 0, chart_position: { x: 0, y: 1 } },
      { comparison_status: 'different', chart_position: { x: 0.8, y: 0.25 }, source_cell: 'D14' },
      { comparison_status: 'not_read', position: { x: 0.5, y: 0.5 } },
      { comparison_status: 'unmatched_chart', position: { x: 1.1, y: null } },
    ],
  }
  await nextTick()
  const numbers = entries => Array.from(entries.value, entry => entry.number)
  assert.deepEqual(numbers(state.barMarks), [1, 2])
  assert.equal(state.barPreview.value, 'enhanced')
  state.barIssuesOnly.value = true
  assert.deepEqual(numbers(state.visibleBarRows), [2, 3, 4])
  assert.deepEqual(numbers(state.barMarks), [2])
  let focused
  state.barTable.value = { querySelector: selector => ({ focus() { focused = selector } }) }
  state.inspectBarMark(2)
  assert.equal(focused, '[data-bar-number="2"]')
  assert.equal(state.barDetail.value, 2)
  assert.equal(state.visibleBarRows.value[0].row.source_cell, 'D14')
  assert.equal(state.result.value.metric.display, '1/3')
  state.showBarMarks.value = false
  state.result.value = { status: 'image_only', crop_preview_data_url: 'original', chart_rows: [
    { status: 'recognized', position: { x: 0.5, y: 0 } }, { status: 'review', position: { x: null, y: 0 } },
  ] }
  await nextTick()
  assert.equal(state.barDetail.value, null)
  assert.equal(state.barIssuesOnly.value, false)
  assert.equal(state.showBarMarks.value, true)
  assert.equal(state.hasComparison.value, false)
  assert.equal(state.barPreview.value, 'original')
  assert.deepEqual(numbers(state.barMarks), [1])
  assert.deepEqual(numbers(state.barIssues), [2])
  assert.equal(state.geometryText({ x: null, y: 0 }, null), '—')
})

test('bar results render the score and evidence before source details for compared and image-only readings', async t => {
  const { state } = panel(t)
  const render = compile(parse(source).descriptor.template.content)
  async function markup(result) {
    state.result.value = result
    await nextTick()
    const app = createSSRApp({ render, setup: () => ({ ...state, embedded: true }) })
    for (const name of ['AppIcon', 'ChartDiagnostics', 'ScatterCoverageOverlay', 'PieOverlay']) {
      app.component(name, { render: () => null })
    }
    return renderToString(app)
  }
  const html = await markup({
    metric: { name: '一致率', display: '1/1', note: '一个来源点' },
    comparison: [{ category: 'SCoR2+/+', chart_value: 0, value: 0, relative_error: 0,
      comparison_status: 'matched', chart_position: { x: 0.5, y: 0.75 }, source_sheet: 'Sheet1', source_cell: 'D14' }],
    crop_preview_data_url: 'crop', standard_csv: 'source values', chart_csv: 'image values',
  })
  const order = ['1/1', '柱顶定位', '逐柱对照', 'Sheet1!D14', '读图与源表规则 JSON']
  const offsets = order.map(label => html.indexOf(label))
  assert.ok(offsets.every((n, i) => n >= 0 && (i === 0 || n > offsets[i - 1])))
  assert.match(html, /0\.00%/)
  assert.match(html, /查看第 1 项 SCoR2\+\/\+ 一致/)
  assert.equal(html.split('下载标准 CSV').length, 2)
  const imageOnly = await markup({ status: 'image_only', chart_rows: [{ category: 'A', status: 'recognized', chart_value: 0 }] })
  assert.match(imageOnly, /图像读数/)
  assert.doesNotMatch(imageOnly, />源表值<|>相对误差<|查看第 1 项|下载标准 CSV/)
})

test('automatic source matching requests do not cache unresolved results', async t => {
  const requests = []
  const analyses = [ready, { status: 'source_unresolved' }]
  const { state } = panel(t, async (url, options) => {
    requests.push({ url, method: options?.method || 'GET', signal: options?.signal })
    if (url.endsWith('/regions/analyze')) {
      assert.equal(options.body.get('source_match'), 'auto')
      assert.equal(options.body.has('source_candidate'), false)
      return json(analyses.shift())
    }
    return json({ found: false })
  })
  const key = await state.resultCacheKey(candidate, page)
  const disabled = { ...candidate, enhancement: { enabled: false } }
  assert.notEqual(await state.resultCacheKey(disabled, page), key)
  state.regionFile.value = imageFile('renamed.png')
  assert.notEqual(await state.resultCacheKey(candidate, page), key)
  await state.readRegion(candidate, page)
  assert.equal(state.result.value.marker, 'auto')
  await state.readRegion(candidate, page, undefined, true)
  assert.equal(state.result.value.status, 'source_unresolved')
  assert.deepEqual(requests.map(r => r.method), ['GET', 'POST', 'PUT', 'POST', 'DELETE'])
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
