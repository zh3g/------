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
function panel(t, fetch, browserWindow, componentProps = {}) {
  const history = []
  let onExit
  const scope = effectScope()
  const context = { computed, ref, watch, ...flow, fetch, window: browserWindow, crypto: globalThis.crypto, setTimeout, clearTimeout,
    DOMException, AbortController, FormData, Blob, defaultProviderId: ref('p'), providers: ref([{ id: 'p', model: 'm' }]),
    onMounted() {}, onBeforeUnmount(callback) { onExit = callback },
    saveHistoryRecord(record) { history.push(record); return Promise.resolve() },
    sessionStorage: { setItem() {} }, vCropWipe: {}, AppIcon: {}, ChartDiagnostics: {}, ScatterCoverageOverlay: {}, PieOverlay: {},
    sha256Hex() { throw Error('native hash expected') }, historyFile() {}, loadProviders() {} }
  const component = vm.runInNewContext(script.content.replace(/^import .*$/gm, '') + '\nComponent', context)
  const state = scope.run(() => component.setup(componentProps, { expose() {}, emit() {} }))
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
  assert.deepEqual(Array.from(state.barImagePanels.value, pane => [pane.kind, pane.src]),
    [['original', 'crop'], ['enhanced', 'enhanced']])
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
  assert.deepEqual(Array.from(state.barImagePanels.value, pane => [pane.kind, pane.src]), [['original', 'original']])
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
    app.directive('crop-wipe', {})
    for (const name of ['AppIcon', 'ChartDiagnostics', 'ScatterCoverageOverlay', 'PieOverlay']) {
      app.component(name, { render: () => null })
    }
    return renderToString(app)
  }
  const html = await markup({
    metric: { name: '一致率', display: '1/1', note: '一个来源点' },
    comparison: [{ category: 'SCoR2+/+', chart_value: 0, value: 0, relative_error: 0,
      comparison_status: 'matched', chart_position: { x: 0.5, y: 0.75 }, source_sheet: 'Sheet1', source_cell: 'D14' }],
    crop_preview_data_url: 'crop', enhanced_preview_data_url: 'enhanced', enhancement: { reader_input: 'enhanced' },
    standard_csv: 'source values', chart_csv: 'image values',
  })
  const order = ['1/1', '柱顶定位', '逐柱对照', 'Sheet1!D14', '读图与源表规则 JSON']
  const offsets = order.map(label => html.indexOf(label))
  assert.ok(offsets.every((n, i) => n >= 0 && (i === 0 || n > offsets[i - 1])))
  assert.match(html, /0\.00%/)
  assert.match(html, /查看第 1 项 SCoR2\+\/\+ 一致/)
  assert.equal(html.match(/class="[^"]*\bbar-wipe-canvas\b[^"]*"/g)?.length, 1)
  const imageTags = html.match(/<img\b[^>]*>/g)
  const originalLayer = imageTags.find(tag => tag.includes('src="crop"'))
  const enhancedLayer = imageTags.find(tag => tag.includes('src="enhanced"'))
  assert.ok(originalLayer && enhancedLayer)
  assert.doesNotMatch(originalLayer, /bar-wipe-enhanced/)
  assert.match(enhancedLayer, /bar-wipe-enhanced/)
  assert.doesNotMatch(originalLayer, /chart-ink-preview/)
  assert.match(enhancedLayer, /chart-ink-preview/)
  state.barDisplayClarity.value = false
  const exact = await markup(state.result.value)
  assert.doesNotMatch(exact.match(/<img\b[^>]*src="enhanced"[^>]*>/)[0], /chart-ink-preview/)
  assert.match(exact, /本次读图输入/)
  assert.deepEqual(exact.match(/<button\b[^>]*class="bar-mark[^>]*>/g), html.match(/<button\b[^>]*class="bar-mark[^>]*>/g))
  assert.match(html, /--bar-split:\s*50%/)
  assert.match(html, /role="separator"/)
  assert.match(html, /aria-valuemin="0"/)
  assert.match(html, /aria-valuemax="100"/)
  assert.match(html, /aria-valuenow="50"/)
  assert.equal(html.match(/left:50%;top:75%/g)?.length, 1, 'one marker shared by both images')
  assert.equal(html.match(/class="bar-mark\b/g)?.length, 1)
  assert.equal(html.split('下载标准 CSV').length, 2)
  const imageOnly = await markup({ status: 'image_only', chart_rows: [{ category: 'A', status: 'recognized', chart_value: 0 }] })
  assert.match(imageOnly, /图像读数/)
  assert.match(imageOnly, /本次未附源表/)
  assert.match(imageOnly, /添加源表并核对/)
  assert.match(imageOnly, /accept="\.xlsx,\.xlsm,\.csv"/)
  assert.match(imageOnly, /旧记录未保存图读快照/)
  assert.doesNotMatch(imageOnly, />源表值<|>相对误差<|查看第 1 项|下载标准 CSV/)
  const originalOnly = await markup({
    status: 'image_only', crop_preview_data_url: 'historicalCrop',
    chart_rows: [{ category: 'A', status: 'recognized', chart_value: 0, position: { x: 0.25, y: 0.75 } }],
  })
  assert.match(originalOnly, /<img\b[^>]*src="historicalCrop"/)
  assert.match(originalOnly, /left:25%;top:75%/)
  assert.doesNotMatch(originalOnly, /role="separator"/)

  const partial = await markup({ status: 'review', metric: { display: '已定位 1/2 根柱的源表值' },
    comparison: [{ category: '已定位', chart_value: 1, numeric_value: 1.25, source_sheet: 'Data', source_cell: 'H17', comparison_status: 'different' },
      { category: '仅图上有', chart_value: 6, value: 99999, comparison_status: 'unmatched_chart' }] })
  assert.match(partial, /1\.2500/)
  assert.match(partial, /Data!H17/)
  assert.match(partial, /未定位源表位置/)
  assert.match(partial, /更换源表并核对/)
  assert.doesNotMatch(partial, /99999|本次未附源表/)
  const alternatives = await markup({ status: 'review', comparison: [{ category: 'A', comparison_status: 'review',
    source_options: [{ source_sheet: '候选一', source_cell: 'A7', value: 3 }, { source_sheet: '候选二', source_cell: 'B8', value: 4 }] }] })
  for (const evidence of ['来源未唯一确定', '候选一!A7', '候选二!B8', '3.0000', '4.0000']) assert.ok(alternatives.includes(evidence))
  assert.match(alternatives, /更换源表并核对/)
  assert.doesNotMatch(html, /添加源表并核对|更换源表并核对/)
  const measured = await markup({ status: 'review', comparison: [{ comparison_status: 'different', value: 3, source_sheet: 'S', source_cell: 'A1' },
    { comparison_status: 'review', source_alternatives: [{ statistic: 'mean', value: 1, source_sheet: 'S', source_cell: 'D4' },
      { statistic: 'median', value: 3, source_sheet: 'S', source_cell: 'F4' }] }] })
  assert.doesNotMatch(measured, /添加源表并核对|更换源表并核对/)
  const unresolved = await markup({ status: 'source_unresolved', metric: { display: '未找到可验证的对应关系', note: '源表缺少分类列' } })
  assert.match(unresolved, /未找到可验证的对应关系/)
  assert.match(unresolved, /源表缺少分类列/)
  assert.match(unresolved, /更换源表并核对/)
  assert.doesNotMatch(unresolved, /本次未附源表/)
})

test('historical partial results can replace their workbook without overwriting the saved partial report', async t => {
  const browserWindow = { location: { hash: '' } }
  const { state, history } = panel(t, async () => json({ status: 'ready', standard_file: { name: 'complete.csv' },
    comparison: [{ category: 'Sage', chart_value: 33, value: 33, comparison_status: 'matched', source_sheet: 'S', source_cell: 'B5' }] }), browserWindow)
  state.selectPanel(candidate, page, 'structured')
  state.source.value = new File(['partial'], 'incomplete.csv')
  state.result.value = { status: 'review', chart_snapshot: 'signed', standard_file: { name: 'incomplete.csv' },
    comparison: [{ category: 'Sage', chart_value: 33, comparison_status: 'unmatched_chart' }] }
  const partialId = state.historyId.value
  browserWindow.location.hash = '#/chart-upload?history=' + encodeURIComponent(partialId)
  await state.attachBarSource(new File(['complete'], 'complete.csv'))
  assert.notEqual(partialId, state.historyId.value)
  assert.equal(browserWindow.location.hash, '#/chart-upload?history=' + encodeURIComponent(state.historyId.value))
  const former = history.filter(r => r.id === partialId).at(-1)
  assert.equal(former.pendingOperation, '')
  assert.equal(former.sourceName, 'incomplete.csv')
  assert.equal(former.result.comparison[0].comparison_status, 'unmatched_chart')
  assert.equal(history.at(-1).sourceName, 'complete.csv')
  assert.equal(state.canAttachBarSource.value, false)
  assert.equal(flow.barNeedsSource({ status: 'review', source_match_incomplete: true }), true)
  assert.equal(flow.barNeedsSource({ comparison: [{ status: 'review', source_sheet: 'S',source_cell: 'B5',category_cell: 'A5',
    value: null, reason: '公式没有缓存结果，未补值' }] }), true)
})

test('adding a workbook posts the image snapshot and same crop in one analysis, preserving the result until success', async t => {
  let reply, started
  const sent = new Promise(resolve => { started = resolve })
  const requests = []
  const { state, history } = panel(t, async (url, options) => {
    if (url.endsWith('/line/sheets')) return json({ sheets: [] })
    requests.push(url)
    started(options.body)
    return new Promise(resolve => { reply = resolve })
  })
  const sibling = { id: 'P2', box: [0.7, 0.4, 1, 1] }
  state.selectPanel(candidate, { page: 1, candidates: [candidate, sibling] }, 'structured')
  state.result.value = { status: 'image_only', chart_snapshot: 'signed', chart_rows: [{ category: 'X', chart_value: 2.3 }],
    provenance: { candidate_id: candidate.id, original_box: candidate.box } }
  const original = state.result.value
  const sheet = new File(['source'], 'matches.xlsx')
  const operation = state.attachBarSource(sheet)
  const posted = await sent
  assert.equal(posted.get('file').name, 'plot.png')
  assert.equal(posted.get('source').name, 'matches.xlsx')
  assert.equal(posted.get('source_match'), 'auto')
  assert.equal(posted.get('chart_snapshot'), 'signed')
  assert.equal(posted.has('source_candidate'), false)
  assert.deepEqual(JSON.parse(posted.get('candidate')).sibling_boxes, [sibling])
  assert.equal(state.result.value, original)
  assert.equal(state.source.value, null)
  reply(json({ status: 'ready', comparison: [{ chart_value: 2.3, value: 2.25, source_sheet: 'S', source_cell: 'A7' }] }))
  await operation
  assert.deepEqual(requests, ['/api/chart-upload/regions/analyze'])
  assert.equal(state.result.value.attached_source_name, 'matches.xlsx')
  assert.equal(state.sourceLocation(state.result.value.comparison[0]), 'S!A7')
  assert.equal(state.source.value, sheet)
  assert.equal(history.at(-1).sourceBlob, sheet)
})

test('restored image-only readings can reuse a saved source or rebind the verified original; legacy requests omit the snapshot', async t => {
  const forms = []
  const { state } = panel(t, async (_, { body }) => { forms.push(body); return json({ status: 'source_unresolved' }) })
  const original = state.image.value
  const sourceFile = new File(['k,v\na,3'], 'table.csv')
  state.source.value = sourceFile
  state.result.value = { status: 'image_only', provenance: { source_sha256: await state.digest(original), candidate_id: 'B',
    original_box: [0.1, 0.2, 0.8, 0.9], pdf_page: 4 } }
  state.image.value = state.regionFile.value = null
  await state.bindBarOriginal(new File(['wrong'], 'plot.png'))
  assert.equal(state.regionFile.value, null)
  assert.match(state.barSourceError.value, /与此结果的原始图片或 PDF 不同/)
  await state.bindBarOriginal(original)
  await state.attachBarSource(state.source.value)
  assert.equal(forms.length, 1)
  assert.equal(forms[0].has('chart_snapshot'), false)
  assert.equal(forms[0].get('source').name, 'table.csv')
  const selected = JSON.parse(forms[0].get('candidate'))
  assert.equal(selected.page, 4)
  assert.deepEqual(selected.box, [0.1, 0.2, 0.8, 0.9])
  assert.equal(state.selectedRegion.value, '4:B')
})

test('invalid source, different panel, mismatched crop and stopped attachment preserve previous chart values', async t => {
  let respond, sent
  const calls = []
  const { state } = panel(t, (url) => {
    calls.push(url)
    if (sent) { sent(); return new Promise(resolve => { respond = resolve }) }
    return Promise.resolve(json({ status: 'ready', provenance: { crop_artifact: { crop_sha256: 'wrong' } } }))
  })
  const file = new File(['text'], 'data.csv')
  state.result.value = { status: 'image_only', chart_snapshot: 'snapshot', chart_rows: [{ category: 'a', chart_value: 3 }],
    provenance: { candidate_id: candidate.id, original_box: candidate.box, crop_artifact: { crop_sha256: 'abc' } } }
  const prior = state.result.value
  await state.attachBarSource(new File([], 'empty.xlsx'))
  assert.match(state.barSourceError.value, /源表文件为空/)
  state.selectedChartRegion.value = { candidate: { ...candidate, id: 'wrong' }, page }
  await state.attachBarSource(file)
  assert.match(state.barSourceError.value, /无法确认/)
  assert.equal(calls.length, 0)
  state.selectedChartRegion.value = { candidate, page }
  await state.attachBarSource(file)
  assert.match(state.barSourceError.value, /子图与原读数不符/)
  assert.equal(state.result.value, prior)
  const started = new Promise(resolve => { sent = resolve })
  const delayed = state.attachBarSource(file)
  await started
  state.stopRun()
  respond(json({ status: 'ready' }))
  await delayed
  assert.equal(state.result.value, prior)
  assert.equal(state.source.value, null)
})

test('an import without the original hash never saves a rebound file before the server authenticates it', async t => {
  let verified = false
  const { state } = panel(t, async () => verified ? json({ status: 'source_unresolved' })
    : Response.json({ error: '图读快照与此图不符' }, { status: 422 }))
  state.image.value = state.regionFile.value = null
  state.result.value = { status: 'image_only', chart_snapshot: 'saved', provenance: {
    candidate_id: candidate.id, original_box: candidate.box } }
  const csv = new File(['key,value'], 'old.csv')
  await state.bindBarOriginal(imageFile('wrong.png'))
  assert.equal(state.image.value, null)
  await state.attachBarSource(csv)
  assert.equal(state.image.value, null)
  assert.equal(state.replaceBarOriginal.value, true)
  verified = true
  const original = imageFile('original.png')
  await state.bindBarOriginal(original)
  await state.attachBarSource(csv)
  assert.equal(state.image.value, original)
})

test('rebinding an original and replacing a missing source Blob leaves the restored partial record untouched', async t => {
  const saved = { id: 'image-old', sourceName: 'partial.xlsx', source_url: '/old-source',
    result: { status: 'review', source_match_incomplete: true, standard_file: { name: 'partial.xlsx' },
      provenance: { candidate_id: 'P1', original_box: candidate.box } } }
  const { state, history } = panel(t, async () => json({ status: 'ready' }), undefined, { historyRecord: saved })
  const original = state.image.value
  state.image.value = state.regionFile.value = null
  state.result.value = { ...saved.result, provenance: { ...saved.result.provenance, source_sha256: await state.digest(original) } }
  await state.bindBarOriginal(original)
  assert.equal(state.regionFile.value, original)
  assert.equal(history.length, 0)
  await state.attachBarSource(new File(['v'], 'replacement.csv'))
  assert.ok(history.length)
  assert.ok(history.every(r => r.id !== saved.id && r.sourceName === 'replacement.csv'))
  assert.equal(saved.source_url, '/old-source')
})

test('the wipe clips the full-size enhanced image and cannot resize the canvas during drag', () => {
  const css = parse(source).descriptor.styles.map(style => style.content).join('\n')
  const overlay = css.match(/\.bar-wipe-canvas img\.bar-wipe-enhanced\s*\{([^}]+)/)?.[1]
  assert.ok(overlay)
  for (const declaration of [/position:\s*absolute/, /inset:\s*0\s*;/, /width:\s*100%/, /height:\s*100%/,
    /clip-path:\s*inset\(0 0 0 var\(--bar-split\)\)/]) assert.match(overlay, declaration)
  assert.doesNotMatch(css, /(?:width|height|aspect-ratio|grid-template-columns)\s*:[^;}]*var\(--bar-split\)/)
})

test('bar image panes use scoped lossless files with per-image historical preview fallback', t => {
  const { state } = panel(t)
  const folder = ['a'.repeat(24), 'b'.repeat(16), 'c'.repeat(24)].join('/')
  const saved = 'chart_region_crops/' + folder + '/'
  const route = '/api/chart-upload/bar-image/' + folder + '/'
  const enhancedName = 'enhanced-cwh-' + 'f'.repeat(24) + '.png'
  const result = {
    provenance: { crop_artifact: { crop_path: saved + 'crop.png', crop_sha256: 'same' } },
    enhancement: { status: 'enhanced', reader_input: 'enhanced', output_path: saved + enhancedName, source_crop_sha256: 'same' },
    crop_preview_data_url: 'originalJPEG', enhanced_preview_data_url: 'enhancedJPEG',
  }
  const sources = () => Array.from(state.barImagePanels.value, pane => [pane.kind, pane.src])
  state.result.value = result
  assert.deepEqual(sources(), [['original', route + 'crop.png'], ['enhanced', route + enhancedName]])
  state.barImageFailed(state.barImagePanels.value[1])
  assert.deepEqual(sources(), [['original', route + 'crop.png'], ['enhanced', 'enhancedJPEG']])
  state.barImageFailed(state.barImagePanels.value[1])
  assert.deepEqual(sources(), [['original', route + 'crop.png']])
  state.barImageFailed(state.barImagePanels.value[0])
  assert.deepEqual(sources(), [['original', 'originalJPEG']])
  state.result.value = { ...result, enhancement: { ...result.enhancement, reader_input: 'original', status: 'fallback' } }
  assert.deepEqual(sources(), [['original', route + 'crop.png']])
  state.result.value = { ...result, enhancement: { ...result.enhancement, source_crop_sha256: 'different' } }
  assert.deepEqual(sources(), [['enhanced', route + enhancedName]])
  for (const badPath of [saved + '../crop.png', 'https://e.invalid/crop.png', saved + enhancedName]) {
    state.result.value = { provenance: { crop_artifact: { crop_path: badPath } }, crop_preview_data_url: 'historical' }
    assert.deepEqual(sources(), [['original', 'historical']])
  }
})

test('bar wipe divider moves on the full canvas, supports both endpoints and resets for a new original', async t => {
  const { state } = panel(t)
  state.result.value = { crop_preview_data_url: 'crop-A', enhanced_preview_data_url: 'enhanced-A' }
  await nextTick()
  state.barImageGrid.value = { getBoundingClientRect: () => ({ left: 100, width: 1000 }) }
  const captures = new Set()
  const handle = { getBoundingClientRect: () => ({ left: 587, width: 26 }),
    setPointerCapture: id => captures.add(id), hasPointerCapture: id => captures.has(id), releasePointerCapture: id => captures.delete(id) }
  // The divider centre is x=600, and the pointer grabs it 3px to the right.
  const event = { pointerType: 'mouse', isPrimary: true, button: 0, pointerId: 7, clientX: 603, currentTarget: handle,
    preventDefault() {} }
  state.startBarSplit({ ...event, isPrimary: false })
  assert.equal(captures.size, 0)
  state.startBarSplit(event)
  assert.ok(captures.has(7))
  state.moveBarSplit({ ...event, pointerId: 9, clientX: 0 })
  assert.equal(state.barSplit.value, 50)
  state.moveBarSplit(event)
  assert.equal(state.barSplit.value, 50)
  state.moveBarSplit({ ...event, clientX: 823 })
  assert.equal(state.barSplit.value, 72)
  state.moveBarSplit({ ...event, clientX: 0 })
  assert.equal(state.barSplit.value, 0)
  state.moveBarSplit({ ...event, clientX: 2000 })
  assert.equal(state.barSplit.value, 100)
  state.endBarSplit(event)
  assert.equal(captures.size, 0)
  state.moveBarSplit(event)
  assert.equal(state.barSplit.value, 100)
  const key = key => state.adjustBarSplit({ key, preventDefault() {} })
  key('Home')
  assert.equal(state.barSplit.value, 0)
  key('ArrowRight')
  assert.equal(state.barSplit.value, 5)
  key('End')
  assert.equal(state.barSplit.value, 100)
  key('ArrowLeft')
  assert.equal(state.barSplit.value, 95)

  // Invoke the double-click expression bound to the actual component's divider.
  const divider = source.match(/<button\b[^>]*role="separator"[^>]*>/)?.[0]
  const dblclick = divider?.match(/@dblclick="([^"]+)"/)?.[1]
  assert.ok(dblclick)
  const vnode = compile('<button @dblclick="' + dblclick + '"/>')(state, [])
  vnode.props.onDblclick(event)
  assert.equal(state.barSplit.value, 50)

  const touch = { ...event, pointerType: 'touch', pointerId: 8 }
  state.startBarSplit(touch)
  assert.ok(captures.has(8))
  state.moveBarSplit({ ...touch, clientX: 323 })
  assert.equal(state.barSplit.value, 22)
  state.endBarSplit(touch)
  state.result.value = { crop_preview_data_url: 'crop-B', enhanced_preview_data_url: 'enhanced-B' }
  await nextTick()
  assert.equal(state.barSplit.value, 50)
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

test('panel F discards E readings from history, server cache and fresh responses', async t => {
  const f = { ...candidate, id: 'panel-6', label: 'F', crop_artifact: { crop_sha256: 'F-image' } }
  const e = { ...candidate, id: 'panel-5', label: 'E' }
  const page = { page: 1, candidates: [e, f] }
  const result = label => ({ status: 'ready', chart: { observation: { panel_label: label } },
    provenance: { candidate_id: f.id, crop_artifact: { crop_sha256: 'F-image' } } })
  let answer = 'E'
  const requests = []
  const { state } = panel(t, async (url, options) => {
    requests.push(options.method || 'GET')
    if (url.endsWith('/regions/analyze')) {
      assert.equal(JSON.parse(options.body.get('candidate')).label, 'F')
      return json(result(answer))
    }
    return json({ found: true, result: result('E') })
  })
  state.panelCache.value = { '1:panel-6': { structured: { result: result('E') } } }
  state.selectPanel(f, page, 'structured')
  assert.equal(state.result.value, null)
  assert.match(state.regionError.value, /历史读数/)
  await state.readRegion(f, page)
  assert.equal(state.result.value, null)
  assert.match(state.error.value, /子图标识不符/)
  assert.deepEqual(requests, ['GET', 'POST'])
  answer = 'F'
  await state.readRegion(f, page)
  assert.equal(state.result.value.chart.observation.panel_label, 'F')
  state.selectPanel(e, page, 'structured')
  assert.equal(state.result.value, null)
  state.selectPanel(f, page, 'structured')
  assert.equal(state.result.value.chart.observation.panel_label, 'F')
  assert.equal(flow.barResultMatchesPanel(result('F'), { ...f, crop_artifact: { crop_sha256: 'other' } }, page), false)
})

test('scale explanation follows the displayed panel and names each ratio direction', async t => {
  const pending = []
  const { state } = panel(t, (url, options) => {
    assert.equal(url, '/api/chart-upload/bar-scale-diagnostic')
    return new Promise(resolve => pending.push({ resolve, signal: options.signal }))
  })
  const f = { comparison: Array.from({ length: 4 }, (_, i) => ({
    category: String(i), comparison_status: 'review', both_summary_values_differ: true,
  })) }
  const e = { comparison: Array.from({ length: 4 }, () => ({ comparison_status: 'matched' })) }
  const finding = { groups: 4, direction: 'source_larger',
    ranges: [{ statistic: 'mean', min: 10.33, max: 11.61 }, { statistic: 'median', min: 8.74, max: 11.05 }] }
  state.result.value = f
  state.result.value = e
  assert.ok(pending[0].signal.aborted)
  pending[0].resolve(json({ finding }))
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(state.scaleFinding.value, null)
  state.result.value = f
  pending[1].resolve(json({ finding }))
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(state.scaleFinding.value.groups, 4)
  assert.match(state.scaleEvidence(finding), /均值约为图读值的 10\.33–11\.61 倍/)
  assert.match(state.scaleEvidence({ ...finding, direction: 'chart_larger' }), /图读值约为均值的/)
  state.result.value = e
  assert.equal(state.scaleFinding.value, null)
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
