<script setup>
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import ChartDiagnostics from '../components/ChartDiagnostics.vue'
import ScatterCoverageOverlay from './ScatterCoverageOverlay.vue'
import { vCropWipe } from './cropWipe.js'
import PieOverlay from './PieOverlay.vue'
import { sha256Hex } from '../utils/sha256.js'
import { defaultProviderId, providers, loadProviders } from '../store'
import { barEvidenceImages, barNeedsSource, barResultMatchesPanel, barSourceSelection, chartReadStatus, comparisonReason, continueSingleImageCandidate, sourceCellLabel } from './chartUploadRegionFlow.js'
import { historyFile, saveHistoryRecord } from '../historyStore.js'

const props = defineProps({ initialFiles: { type: Object, default: null }, historyRecord: { type: Object, default: null }, embedded: { type: Boolean, default: false } })
const emit = defineEmits(['exit', 'consumed', 'history-updated', 'running-change'])
let disposed = false
let runController = null
const panelMode = ref('structured')
const panelCache = ref({})

function snapshotPanel() {
  if (!selectedRegion.value) return
  const key = selectedRegion.value
  const previous = panelCache.value[key] || {}
  const mode = panelMode.value
  let state = { result: result.value }
  if (mode === 'scatter') state = {
    scatterRules: scatterRules.value, scatterResult: scatterResult.value,
    scatterCropSize: scatterCropSize.value, scatterTab: scatterTab.value, scatterOnlyIssues: scatterOnlyIssues.value,
  }
  if (mode === 'general') state = {
    generalResult: generalResult.value, generalComparison: generalComparison.value, generalProposal: generalProposal.value,
    generalSheet: generalSheet.value, generalHeader: generalHeader.value, generalCategoryColumn: generalCategoryColumn.value,
    generalValueColumn: generalValueColumn.value, generalSeriesColumn: generalSeriesColumn.value, generalTolerance: generalTolerance.value, generalExpected: generalExpected.value,
    generalConfirmUnits: generalConfirmUnits.value, generalSourceRows: generalSourceRows.value, generalAllRows: generalAllRows.value, generalMappingConfirmed: generalMappingConfirmed.value,
    pieProposal: pieProposal.value, pieRuleText: pieRuleText.value, pieImageRuleText: pieImageRuleText.value,
    pieImageRuleError: pieImageRuleError.value, pieRulesConfirmed: pieRulesConfirmed.value,
    pieComparison: pieComparison.value, pieError: pieError.value,
    pieTolerance: pieTolerance.value,
  }
  if (mode === 'line') state = { lineResult: lineResult.value, lineRules: lineRules.value, lineConfirmed: lineConfirmed.value, rulesVersion: lineRulesVersion.value }
  panelCache.value = { ...panelCache.value, [key]: { ...previous, activeMode: mode, chartType: chartType.value, lineSheet: lineSheet.value, [mode]: state } }
}

function restorePanel(key, mode) {
  const record = panelCache.value[key] || {}
  mode = mode || record.activeMode || (record.lineResult && record.chartType === 'line' ? 'line'
    : record.result ? 'structured' : record.generalResult ? 'general'
    : record.scatterRules || record.scatterResult ? 'scatter' : record.lineResult ? 'line' : 'structured')
  panelMode.value = mode
  const saved = record[mode] || record
  const general = mode === 'general' ? saved : {}
  const scatter = mode === 'scatter' ? saved : {}
  const selection = selectedChartRegion.value
  const wrongPanel = mode === 'structured' && !barResultMatchesPanel(saved.result, selection?.candidate, selection?.page)
  result.value = mode === 'structured' && !wrongPanel ? saved.result || null : null
  if (wrongPanel) {
    panelCache.value = { ...panelCache.value, [key]: { ...record, result: null, structured: { result: null } } }
  }
  scatterRules.value = scatter.scatterRules || null
  scatterResult.value = scatter.scatterResult || null
  scatterCropSize.value = scatter.scatterCropSize || null
  const tab = saved.scatterTab
  scatterTab.value = Number.isInteger(tab) && tab >= 0 && tab < (scatterResult.value?.runs?.length || 0) ? tab : 0
  scatterOnlyIssues.value = Boolean(scatter.scatterOnlyIssues)
  generalResult.value = general.generalResult || null; generalComparison.value = general.generalComparison || null
  generalProposal.value = general.generalProposal || null; generalSheet.value = general.generalSheet || ''
  generalHeader.value = general.generalHeader ?? 2; generalCategoryColumn.value = general.generalCategoryColumn || ''
  generalValueColumn.value = general.generalValueColumn || ''; generalTolerance.value = general.generalTolerance ?? 0.1
  generalSeriesColumn.value = general.generalSeriesColumn || ''
  generalExpected.value = general.generalExpected || ''; generalConfirmUnits.value = Boolean(general.generalConfirmUnits)
  generalSourceRows.value = general.generalSourceRows || ''; generalAllRows.value = Boolean(general.generalAllRows)
  generalMappingConfirmed.value = Boolean(general.generalMappingConfirmed)
  pieProposal.value = general.pieProposal || null; pieRuleText.value = general.pieRuleText || ''
  pieImageRuleText.value = general.pieImageRuleText || ''; pieImageRuleError.value = general.pieImageRuleError || ''
  pieRulesConfirmed.value = Boolean(general.pieRulesConfirmed)
  pieComparison.value = general.pieComparison || null; pieError.value = general.pieError || ''
  pieTolerance.value = general.pieTolerance ?? 8
  lineResult.value = record.line ? record.line.lineResult : record.lineResult || null
  lineRules.value = record.line?.lineRules || null
  lineConfirmed.value = Boolean(record.line?.lineConfirmed)
  lineRulesVersion.value = record.line?.rulesVersion || 0
  lineSheet.value = record.lineSheet || ''
  const detectedTypes = selectedChartRegion.value?.candidate.chart_types || []
  chartType.value = record.chartType || (mode === 'line' ? 'line' :
    detectedTypes.map(type => ['grouped_bar', 'stacked_bar'].includes(type) ? 'bar' : type)
      .find(type => ['bar', 'line', 'pie', 'scatter'].includes(type)) || 'scatter')
  lineError.value = ''
  scatterPage.value = 0
  scatterRegionPage.value = 0
  generalError.value = ''
  scatterError.value = ''
  error.value = ''
  regionError.value = wrongPanel ? '已移除与当前子图不符的历史读数，请重新读取此图。' : ''
}

function stopRun() {
  if (runController) runController.abort()
}
function startChartRequest() {
  stopRun()
  const controller = new AbortController()
  runController = controller
  emit('running-change', true)
  return controller
}
function requireCurrentRequest(controller) {
  if (disposed || runController !== controller || controller.signal.aborted)
    throw new DOMException('已停止', 'AbortError')
}
function finishChartRequest(controller) {
  if (runController !== controller || disposed) return
  runController = null
  loading.value = false
  regionLoading.value = false
  pendingOperation.value = ''
  emit('running-change', false)
  return persistHistory()
}
function newHistoryId() {
  return `image-${globalThis.crypto?.randomUUID?.() || Date.now().toString(36)}`
}
const historyId = ref(props.historyRecord?.id || newHistoryId())
defineExpose({ stopRun, historyId })
const interruptedRequest = ref(false)
const recoveryNotice = ref('')
const pendingOperation = ref('')

function persistHistory(recordPendingOperation = pendingOperation.value) {
  if (!image.value || disposed) return Promise.resolve(false)
  const restored = props.historyRecord
  if (restored?.id === historyId.value && !source.value &&
      (restored.sourceName || restored.source_url || restored.result?.standard_file?.name || restored.result?.attached_source_name)) {
    // The history writer clears an absent source Blob. A metadata-only history must remain intact.
    return Promise.resolve(false)
  }
  try { sessionStorage.setItem('chartaudit.activeImage', historyId.value) } catch { /* storage unavailable */ }
  const record = {
    id: historyId.value, type: 'image', title: image.value.name || '图表图片',
    stage: result.value ? 'result' : regionResult.value ? (selectedChartRegion.value ? 'selected' : 'candidates') : 'uploaded',
    imageName: image.value.name, imageType: image.value.type, imageBlob: image.value,
    sourceName: source.value?.name || result.value?.standard_file?.name || result.value?.attached_source_name || '',
    sourceType: source.value?.type || '', sourceBlob: source.value || null,
    regionResult: regionResult.value ? JSON.parse(JSON.stringify(regionResult.value)) : null, selectedRegion: selectedRegion.value,
    selectedChartRegion: selectedChartRegion.value ? JSON.parse(JSON.stringify(selectedChartRegion.value)) : null, result: result.value ? JSON.parse(JSON.stringify(result.value)) : null,
    providerId: providerId.value,
    panelCache: JSON.parse(JSON.stringify(panelCache.value)),
    pendingOperation: recordPendingOperation, error: error.value || regionError.value || '',
  }
  return saveHistoryRecord(record).then(() => {
    if (recoveryNotice.value.startsWith('历史记录保存失败：')) recoveryNotice.value = ''
    emit('history-updated')
    return true
  }).catch((e) => {
    recoveryNotice.value = `历史记录保存失败：${e.message || '浏览器存储不可用'}`
    return false
  })
}


const image = ref(null)
const source = ref(null)
const result = ref(null)
const barTable = ref(null)
const barDetail = ref(null)
const barIssuesOnly = ref(false)
const showBarMarks = ref(true)
const barSourceInput = ref(null)
const barOriginalInput = ref(null)
const barSourceError = ref('')
const replaceBarOriginal = ref(false)
const pendingBarOriginal = ref(null)
const canAttachBarSource = computed(() => barNeedsSource(result.value))
watch(result, () => { barSourceError.value = ''; replaceBarOriginal.value = false; pendingBarOriginal.value = null }, { flush: 'sync' })
const hasComparison = computed(() => Boolean(result.value?.comparison?.length))
const scaleFinding = ref(null)
watch(result, async (data, previous, onCleanup) => {
  scaleFinding.value = null
  const rows = data?.comparison
  if (!Array.isArray(rows) || rows.length < 3 || !rows.every(row =>
    row.comparison_status === 'different' || row.both_summary_values_differ ||
    (row.chart_read_status === 'recognized' && row.comparison_status === 'review' && row.source_alternatives?.length === 2))) return
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  // Reuse the displayed data when reopening history. Never upload the workbook
  // or request a new model reading to calculate these ratios.
  const fields = ['category', 'series', 'source_category', 'source_series', 'source_sheet', 'source_cell',
    'value', 'unit', 'statistic', 'status', 'chart_value', 'chart_unit', 'chart_id', 'chart_category',
    'chart_series', 'chart_series_original', 'chart_axis', 'chart_read_status', 'chart_value_source',
    'series_match_basis', 'comparison_status', 'tolerance', 'both_summary_values_differ', 'source_alternatives']
  const comparison = rows.map(row => Object.fromEntries(fields.map(key => [key, row[key]])))
  try {
    const response = await fetch('/api/chart-upload/bar-scale-diagnostic', {
      method: 'POST', signal: controller.signal, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ comparison }),
    })
    if (!response.ok) return
    const { finding } = await response.json()
    if (!controller.signal.aborted && result.value === data) scaleFinding.value = finding
  } catch {
    // This optional explanation must not interrupt the displayed comparison.
  }
}, { flush: 'sync' })
const scaleStatistic = { mean: '均值', median: '中位数', value: '源表值' }
const scaleNumber = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })
function scaleEvidence(finding) {
  return finding.ranges.map(({ statistic, min, max }) => {
    const low = scaleNumber.format(min)
    const high = scaleNumber.format(max)
    const span = low === high ? low : `${low}–${high}`
    const name = scaleStatistic[statistic]
    return finding.direction === 'source_larger'
      ? `${name}约为图读值的 ${span} 倍` : `图读值约为${name}的 ${span} 倍`
  }).join('，')
}
const barRows = computed(() => {
  const rows = hasComparison.value ? result.value.comparison : result.value?.chart_rows || []
  return rows.map((row, i) => {
    const status = hasComparison.value ? row.comparison_status : row.status
    const anchor = row.chart_category_anchor ?? row.category_anchor
    const point = row.chart_position ?? row.position ?? anchor
    const positioned = status !== 'not_read' && [point?.x, point?.y].every(n => Number.isFinite(n) && n >= 0 && n <= 1)
    return { row, number: i + 1, status, point: positioned ? point : null, categoryOnly: Boolean(anchor && anchor === point),
      issue: status !== (hasComparison.value ? 'matched' : 'recognized') }
  })
})
const barIssues = computed(() => barRows.value.filter(entry => entry.issue))
const visibleBarRows = computed(() => barIssuesOnly.value ? barIssues.value : barRows.value)
const barMarks = computed(() => visibleBarRows.value.filter(entry => entry.point))
const failedImageSources = ref(new Set())
const loadedImageAspects = ref({})
const barImagePanels = computed(() => barEvidenceImages(result.value).flatMap(pane => {
  const src = pane.sources.find(source => !failedImageSources.value.has(source))
  if (!src) return []
  const [width, height] = Array.isArray(pane.size) ? pane.size : []
  const aspect = loadedImageAspects.value[pane.kind] ?? (width > 0 && height > 0 ? width / height : undefined)
  return [{ ...pane, src, aspect }]
}))
function barImageFailed(pane) {
  if (barImagePanels.value.some(image => image.kind === pane.kind && image.src === pane.src))
    failedImageSources.value = new Set([...failedImageSources.value, pane.src])
}
function barImageLoaded(pane, image) {
  if (image.naturalWidth && image.naturalHeight)
    loadedImageAspects.value[pane.kind] = image.naturalWidth / image.naturalHeight
}
const barImageGrid = ref(null)
const barSplit = ref(50)
const splitMin = 0, splitMax = 100
let splitDrag = null
function setBarSplit(value) {
  barSplit.value = Math.round(Math.max(splitMin, Math.min(splitMax, value)))
}
function startBarSplit(event) {
  if (!event.isPrimary || event.button !== 0 || !barImageGrid.value) return
  const handle = event.currentTarget
  const bounds = barImageGrid.value.getBoundingClientRect()
  splitDrag = { id: event.pointerId, offset: event.clientX - (bounds.left + bounds.width * barSplit.value / 100) }
  handle.setPointerCapture(event.pointerId)
}
function moveBarSplit(event) {
  if (splitDrag?.id !== event.pointerId || !barImageGrid.value) return
  const grid = barImageGrid.value.getBoundingClientRect()
  if (grid.width > 0) setBarSplit(100 * (event.clientX - grid.left - splitDrag.offset) / grid.width)
}
function endBarSplit(event) {
  if (splitDrag?.id !== event.pointerId) return
  splitDrag = null
  if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId)
}
function adjustBarSplit(event) {
  const values = { ArrowLeft: barSplit.value - 5, ArrowRight: barSplit.value + 5, Home: splitMin, End: splitMax }
  if (!Object.hasOwn(values, event.key)) return
  event.preventDefault()
  setBarSplit(values[event.key])
}
watch(result, () => { failedImageSources.value = new Set(); loadedImageAspects.value = {}; splitDrag = null }, { flush: 'sync' })
watch(() => barEvidenceImages(result.value).find(image => image.kind === 'original')?.sources[0],
  () => setBarSplit(50), { flush: 'sync' })
watch(result, () => { barDetail.value = null; barIssuesOnly.value = false; showBarMarks.value = true })
function inspectBarMark(number) {
  barDetail.value = number
  barTable.value?.querySelector(`[data-bar-number="${number}"]`)?.focus()
}
const intermediatePanels = computed(() => {
  const data = result.value
  if (!data) return []
  const intermediate = data.intermediate_json
  const candidates = intermediate?.source_rule_candidates ?? data.candidates?.map(item => item.candidate)
  const rule = intermediate?.source_rule ?? data.candidate
  return [
    { title: '读图中间层 JSON', filename: 'chart_intermediate.json',
      value: intermediate?.chart_reading ?? data.chart?.observation ?? { chart: data.chart, points: data.chart_rows } },
    { title: '源表提取规则 JSON', filename: 'source_rule.json',
      value: rule ?? (candidates?.length ? candidates : null), pending: !rule && candidates?.length > 0 },
  ]
})
const jsonCopyMessage = ref('')
watch(result, () => { jsonCopyMessage.value = '' })

async function copyIntermediate(panel) {
  try {
    await navigator.clipboard.writeText(JSON.stringify(panel.value, null, 2))
    jsonCopyMessage.value = '已复制' + panel.title
  } catch {
    jsonCopyMessage.value = '浏览器无法写入剪贴板，请选中 JSON 复制或下载文件。'
  }
}
const error = ref('')
const loading = ref(false)
const regionFile = ref(null)
const originalImageUrl = ref('')
watch(() => result.value?.provenance && regionFile.value, (file, _, cleanup) => {
  originalImageUrl.value = ''
  if (!file || !/^image\/(?:png|jpeg)$/.test(file.type) || typeof URL === 'undefined') return
  const url = URL.createObjectURL(file)
  originalImageUrl.value = url
  cleanup(() => URL.revokeObjectURL(url))
})
const cropOutline = computed(() => {
  const size = result.value?.provenance?.original_size
  const box = result.value?.chart_crop?.crop_pixel_box
  if (!Array.isArray(size) || !Array.isArray(box) || size.length !== 2 || box.length !== 4 ||
      !size.every(n => Number.isFinite(n) && n > 0) || !box.every(Number.isFinite)) return null
  const [width, height] = size
  const [left, top, right, bottom] = box
  if (left < 0 || top < 0 || right <= left || bottom <= top || right > width || bottom > height) return null
  return { left: left / width * 100 + '%', top: top / height * 100 + '%',
    width: (right - left) / width * 100 + '%', height: (bottom - top) / height * 100 + '%' }
})
const imageInput = ref(null)
const regionResult = ref(null)
const regionError = ref('')
const regionLoading = ref(false)
const selectedRegion = ref(null)
const selectedChartRegion = ref(null)
const lineResult = ref(null)
const lineRules = ref(null)
const lineConfirmed = ref(false)
const lineSharedSelection = ref([])
const lineRulesVersion = ref(0)
const lineBusy = ref(false)
const lineError = ref('')
const lineSheet = ref('')
const lineSheets = ref([])
const lineSheetError = ref('')
const recommendationBusy = ref(false)
const recommendationError = ref('')
let lineRequestId = 0
let sheetRequestId = 0
const cropPathCopyState = ref({})
const chartType = ref('scatter')
const selectedEvidence = computed(() => {
  const candidate = selectedChartRegion.value?.candidate
  if (!candidate) return null
  const evidence = chartType.value === 'line' ? lineResult.value || lineRules.value?.evidence
    : chartType.value === 'scatter' ? scatterResult.value || scatterRules.value?.evidence
    : chartType.value === 'pie' ? generalResult.value : result.value
  return evidence?.enhancement && (!candidate.crop_artifact?.crop_sha256 ||
    candidate.crop_artifact.crop_sha256 === (evidence.provenance?.crop_artifact || evidence.crop_artifact)?.crop_sha256)
    ? evidence : candidate
})
const selectedPreview = computed(() => {
  const candidate = selectedChartRegion.value?.candidate
  if (chartType.value === 'bar' && candidate && result.value?.provenance?.candidate_id === candidate.id) {
    return result.value.crop_preview_data_url || candidate.preview_data_url
  }
  return candidate?.preview_data_url
})
const scatterRules = ref(null)
const generalResult = ref(null)
const generalComparison = ref(null)
const generalSheet = ref('')
const generalHeader = ref(2)
const generalCategoryColumn = ref('')
const generalValueColumn = ref('')
const generalSeriesColumn = ref('')
const generalTolerance = ref(0.1)
const generalBusy = ref(false)
const generalError = ref('')
const generalProposal = ref(null)
const generalExpected = ref('')
const generalConfirmUnits = ref(false)
const generalSourceRows = ref('')
const generalAllRows = ref(false)
const generalMappingConfirmed = ref(false)
const pieProposal = ref(null)
const pieRuleText = ref('')
const pieImageRuleText = ref('')
const pieImageRuleError = ref('')
const pieRulesConfirmed = ref(false)
const pieComparison = ref(null)
const pieBusy = ref(false)
const pieError = ref('')
const pieTolerance = ref(8)
const scatterResult = ref(null)
const scatterBusy = ref(false)
let scatterRequestId = 0
const scatterError = ref('')
const scatterTab = ref(0)
const scatterCropSize = ref(null)
const scatterPage = ref(0)
const scatterOnlyIssues = ref(false)
let saveOptionsTimer
watch([lineResult, lineRules, lineConfirmed, lineSheet, chartType, result, scatterRules, scatterResult, scatterTab, scatterOnlyIssues, generalResult, generalComparison, generalProposal,
  generalSheet, generalHeader, generalCategoryColumn, generalValueColumn, generalSeriesColumn, generalTolerance, generalExpected, generalConfirmUnits, generalSourceRows, generalAllRows, generalMappingConfirmed, pieProposal, pieRuleText, pieComparison], () => {
  if (!selectedRegion.value || !image.value) return
  clearTimeout(saveOptionsTimer)
  saveOptionsTimer = setTimeout(() => { snapshotPanel(); persistHistory() }, 700)
}, { deep: true })
onBeforeUnmount(() => {
  clearTimeout(saveOptionsTimer)
  snapshotPanel()
  persistHistory()
  disposed = true
  stopRun()
  emit('running-change', false)
})
const scatterRegionPage = ref(0)
const scatterImageRule = computed(() => {
  try { return JSON.parse(scatterRules.value?.image || '{}') } catch { return {} }
})
const scatterAllSourceRows = computed(() => {
  const csv = scatterResult.value?.runs?.[scatterTab.value]?.source_comparison_csv || ''
  const rows = []; let row = []; let field = ''; let quoted = false
  for (let i = 0; i < csv.length; i++) {
    const char = csv[i]
    if (quoted && char === '"' && csv[i + 1] === '"') { field += '"'; i++ }
    else if (char === '"') quoted = !quoted
    else if (!quoted && char === ',') { row.push(field); field = '' }
    else if (!quoted && (char === '\n' || char === '\r')) {
      if (char === '\r' && csv[i + 1] === '\n') i++
      row.push(field); rows.push(row); row = []; field = ''
    } else field += char
  }
  if (field || row.length) { row.push(field); rows.push(row) }
  const headers = rows.shift() || []
  const mapped = rows.map(values => Object.fromEntries(headers.map((key, i) => [key, values[i] || ''])))
  return mapped
})
const scatterSourceRows = computed(() => scatterOnlyIssues.value ? scatterAllSourceRows.value.filter(item => item.result !== '存在位置候选') : scatterAllSourceRows.value)
const API = '/api/chart-upload'
const selectedProviderId = ref(props.initialFiles?.providerId || props.historyRecord?.providerId || '')
const providerId = computed(() => {
  const chosen = selectedProviderId.value
  return chosen && (!providers.value.length || providers.value.some(p => p.id === chosen)) ? chosen : defaultProviderId.value
})
const provider = computed(() => providers.value.find(p => p.id === providerId.value))
const workbookSelected = computed(() => /\.(xlsx|xlsm)$/i.test(source.value?.name || ''))
const busy = computed(() => loading.value || regionLoading.value || generalBusy.value || scatterBusy.value || lineBusy.value || pieBusy.value || recommendationBusy.value)
const validGeneralNumbers = computed(() => Number.isInteger(generalHeader.value) && generalHeader.value > 0
  && Number.isFinite(generalTolerance.value) && generalTolerance.value >= 0)

const recommendedMatches = computed(() => regionResult.value?.source_recommendation?.matches || [])
const selectedMatches = computed(() => recommendedMatches.value.filter(m => m.panel_id === selectedChartRegion.value?.candidate?.id))

watch(source, async (file) => {
  const id = ++sheetRequestId
  lineSheets.value = []; lineSheetError.value = ''
  if (!file || !/\.(xlsx|xlsm)$/i.test(file.name)) return
  try {
    const form = new FormData(); form.append('source', file)
    const data = await postForm('/line/sheets', form)
    if (id === sheetRequestId) lineSheets.value = data.sheets || []
  } catch (e) { if (id === sheetRequestId) lineSheetError.value = e.message || '工作表读取失败' }
})

function selectCandidate(candidate, page) {
  if (selectedRegion.value === regionKey(candidate, page)) {
    selectedChartRegion.value = { candidate, page }
    return
  }
  scatterRequestId++
  selectPanel(candidate, page)
  persistHistory()
}

function selectRecommended(detection) {
  const pages = detection?.pages || []
  const recommendedId = detection?.source_recommendation?.panel_id
  const recommendedPage = recommendedId && pages.find(p => p.candidates?.some(c => c.id === recommendedId))
  const page = recommendedPage || pages.find(p => p.candidates?.length)
  const candidate = page?.candidates?.find(c => c.id === recommendedId) || page?.candidates?.[0]
  if (candidate) selectCandidate(candidate, page)
}

onMounted(async () => {
  if (!providers.value.length) await loadProviders({ silent: true })
  if (disposed) return
  if (props.historyRecord?.type === 'image') {
    const saved = props.historyRecord
    image.value = historyFile(saved.imageBlob, saved.imageName, saved.imageType)
    regionFile.value = image.value
    source.value = historyFile(saved.sourceBlob, saved.sourceName, saved.sourceType)
    regionResult.value = saved.regionResult || null
    selectedRegion.value = saved.selectedRegion || null
    selectedChartRegion.value = saved.selectedChartRegion || null
    result.value = saved.result || null
    panelCache.value = saved.panelCache || {}
    // Migrate old single-result records without discarding their recognized data.
    if (selectedRegion.value) {
      const key = selectedRegion.value
      const cached = panelCache.value[key] || {}
      if (result.value && !cached.structured) {
        panelCache.value[key] = { ...cached, result: result.value, structured: { result: result.value } }
      }
      restorePanel(key)
    }
    if (!selectedChartRegion.value && regionResult.value) selectRecommended(regionResult.value)
    pendingOperation.value = ''
    if (saved.pendingOperation) {
      interruptedRequest.value = true
      recoveryNotice.value = `上次“${saved.pendingOperation}”请求中断，未确认是否完成；请检查当前结果后重新执行该步骤。`
    }
    persistHistory()
    return
  }
  if (props.initialFiles?.image) {
    image.value = props.initialFiles.image
    regionFile.value = props.initialFiles.image
    source.value = props.initialFiles.source || null
    if (props.embedded) run()
    else { emit('consumed'); persistHistory() }
  }
})

function pick(e, key) {
  const f = e.target.files && e.target.files[0]
  e.target.value = ''
  if (!f || busy.value) return
  clearTimeout(saveOptionsTimer)
  restorePanel(null)
  recoveryNotice.value = ''; interruptedRequest.value = false
  scatterRequestId++; scatterBusy.value = false
  lineRequestId++; lineBusy.value = false; lineResult.value = null; lineError.value = ''; lineSheet.value = ''
  scatterRules.value = null; scatterResult.value = null; scatterError.value = ''
  panelCache.value = {}
  if (key === 'image') {
    if (image.value) historyId.value = newHistoryId()
    image.value = f
    regionFile.value = f
    selectedChartRegion.value = null
    regionResult.value = null
    regionError.value = ''
    selectedRegion.value = null
    cropPathCopyState.value = {}
  } else {
    source.value = f
    selectedRegion.value = null
    selectedChartRegion.value = null
    regionResult.value = null
  }
  result.value = null
  error.value = ''
  persistHistory()
}

async function findRegions() {
  return run(true)
}

async function refreshRecommendations() {
  if (!regionFile.value || !workbookSelected.value || !regionResult.value) return
  recommendationBusy.value = true
  recommendationError.value = ''
  try {
    const candidates = (regionResult.value.pages || []).flatMap(page => (page.candidates || []).map(candidate => ({
      id: candidate.id, label: candidate.label, box: candidate.box, chart_types: candidate.chart_types || [],
    })))
    const form = new FormData()
    form.append('file', regionFile.value)
    form.append('source', source.value)
    form.append('candidates', JSON.stringify(candidates))
    const recommendation = await postForm('/recommendations', form)
    regionResult.value = { ...regionResult.value, source_recommendation: recommendation }
    await persistHistory()
  } catch (e) {
    recommendationError.value = e.message || 'AI 推荐失败，请检查模型设置后重试。'
  } finally {
    recommendationBusy.value = false
  }
}

const POST_TIMEOUT_MS = 200000  // 略大于后端 AI 调用 180s 上限，防止请求无限挂起

async function postForm(path, form, signal) {
  if (providerId.value) form.set('provider_id', providerId.value)
  let timeoutController = null
  let timer = null
  if (!signal) {
    timeoutController = new AbortController()
    signal = timeoutController.signal
    timer = setTimeout(() => timeoutController.abort(), POST_TIMEOUT_MS)
  }
  try {
    const res = await fetch(API + path, { method: 'POST', body: form, signal })
    const isJson = /\bjson\b/i.test(res.headers.get('content-type') || '')
    if (!isJson) throw new Error(`服务返回非 JSON 响应（HTTP ${res.status}）`)
    let body
    try { body = await res.json() } catch { throw new Error(`服务返回无效 JSON（HTTP ${res.status}）`) }
    if (body === null || typeof body !== 'object') throw new Error(`服务响应缺少结果（HTTP ${res.status}）`)
    if (!res.ok) throw new Error(body?.error || `分析失败（HTTP ${res.status}）`)
    if (disposed) throw new DOMException('已离开核验页面', 'AbortError')
    return body
  } catch (e) {
    if (timeoutController && signal.aborted) {
      throw new Error('请求超时（超过 200 秒未响应），请重试')
    }
    throw e
  } finally {
    if (timer) clearTimeout(timer)
  }
}

async function run(locating = false) {
  if (!image.value) {
    error.value = '请先选择图表图片（PNG/JPEG）'
    return
  }
  // Never send the unreviewed full image to the chart reader. First classify it;
  // only the explicit single-full-image case may auto-continue as a whole-image crop.
  regionFile.value = image.value
  restorePanel(null)
  recoveryNotice.value = ''; interruptedRequest.value = false
  panelCache.value = {}
  scatterRequestId++; scatterBusy.value = false
  lineRequestId++; lineBusy.value = false; lineResult.value = null; lineError.value = ''
  scatterRules.value = null; scatterResult.value = null; scatterError.value = ''
  loading.value = locating !== true; regionLoading.value = locating === true
  error.value = ''; regionError.value = ''; result.value = null
  regionResult.value = null; selectedRegion.value = null; selectedChartRegion.value = null
  cropPathCopyState.value = {}
  pendingOperation.value = locating === true ? '定位候选' : '识别图表结构'
  const controller = startChartRequest()
  try {
    await persistHistory()
    requireCurrentRequest(controller)
    const form = new FormData()
    form.append('file', image.value)
    if (source.value) form.append('source', source.value)
    const detection = await postForm('/regions', form, controller.signal)
    requireCurrentRequest(controller)
    regionResult.value = detection
    selectRecommended(detection)
    const continuation = continueSingleImageCandidate(detection, (candidate, page) => readRegion(candidate, page, controller))
    if (continuation) await continuation
  } catch (e) {
    if (runController === controller && !disposed) regionError.value = e.name === 'AbortError' ? '已停止图片核验。' : (e.message || '图像结构判断失败')
  } finally {
    finishChartRequest(controller)
  }
}

function selectPanel(candidate, page, mode) {
  clearTimeout(saveOptionsTimer)
  snapshotPanel()
  const key = regionKey(candidate, page)
  selectedRegion.value = key
  selectedChartRegion.value = { candidate, page }
  restorePanel(key, mode)
}

function onChartTypeChange() {
  if (!selectedRegion.value) return
  const type = chartType.value
  const modes = { bar: 'structured', scatter: 'scatter', line: 'line', pie: 'general' }
  snapshotPanel()
  restorePanel(selectedRegion.value, modes[type])
  chartType.value = type
  snapshotPanel()
  persistHistory()
}

function regionKey(candidate, page) {
  return `${page.page}:${candidate.id}`
}

async function copyCropAbsolutePath(path, key) {
  const updateState = (message, copied = false) => {
    cropPathCopyState.value = { ...cropPathCopyState.value, [key]: { message, copied } }
  }
  if (!path) {
    updateState('当前服务未返回绝对路径；请刷新页面并重新定位候选。')
    return
  }
  try {
    if (!navigator.clipboard?.writeText) throw new Error('浏览器剪贴板 API 不可用')
    await navigator.clipboard.writeText(path)
    updateState('已复制', true)
    return
  } catch {
    // Clipboard permission may be denied even on localhost; try legacy copy.
  }
  try {
    const field = document.createElement('textarea')
    field.value = path
    field.setAttribute('readonly', '')
    field.style.position = 'fixed'
    field.style.opacity = '0'
    document.body.appendChild(field)
    let copied = false
    try {
      field.focus()
      field.select()
      field.setSelectionRange(0, field.value.length)
      copied = document.execCommand('copy')
    } finally {
      field.remove()
    }
    if (copied) {
      updateState('已复制（兼容剪贴板）', true)
      return
    }
  } catch {
    // Show an explicit manual-copy path below.
  }
  updateState(`复制失败：浏览器阻止剪贴板操作。请手动选中并复制此路径：${path}`)
}

async function digest(blob) {
  const buffer = await blob.arrayBuffer()
  if (!globalThis.crypto?.subtle) return sha256Hex(buffer)
  const bytes = await globalThis.crypto.subtle.digest('SHA-256', buffer)
  return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, '0')).join('')
}
const barReaderVersion = 26
async function resultCacheKey(candidate, page) {
  const enhancement = candidate.enhancement
  const identity = JSON.stringify({
    readerVersion: barReaderVersion, imageName: regionFile.value.name, image: await digest(regionFile.value),
    source: source.value ? await digest(source.value) : null, sourceName: source.value?.name,
    enhancementEnabled: enhancement?.enabled, readerInputHash: enhancement?.output_sha256,
    providerId: providerId.value, model: provider.value?.model, page: page.page,
    id: candidate.id, label: candidate.label, box: candidate.box, types: candidate.chart_types, flags: candidate.review_flags, review: candidate.review_required,
    siblings: page.candidates.map(c => [c.id, c.box]),
  })
  return digest(new Blob([identity]))
}

async function updateCachedResult(cacheKey, value, signal) {
  try {
    const response = await fetch('/api/chart-result-cache/' + cacheKey, value ? {
      method: 'PUT', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ result: value }),
    } : { method: 'DELETE', signal })
    if (!response.ok) throw new Error('缓存保存失败')
  } catch (e) {
    if (!signal.aborted && !disposed) recoveryNotice.value = '子图缓存更新失败；本次结果可在历史记录中查看。'
  }
}

function barAnalysisForm(file, sheet, candidate, page, snapshot) {
  const form = new FormData()
  form.append('file', file)
  if (sheet) form.append('source', sheet)
  if (snapshot) form.append('chart_snapshot', snapshot)
  const sibling_boxes = (page.candidates || []).filter(item => item.id !== candidate.id).map(({ id, box }) => ({ id, box }))
  form.append('source_match', 'auto')
  form.append('candidate', JSON.stringify({ id: candidate.id, label: candidate.label, chart_types: candidate.chart_types,
    box: candidate.box, page: candidate.page ?? page.page, review_flags: candidate.review_flags || [],
    review_required: Boolean(candidate.review_required), sibling_boxes }))
  return form
}

function selectedInputFile(event) {
  const file = event.target.files?.[0]
  event.target.value = ''
  return file
}

async function bindBarOriginal(file) {
  if (!file || busy.value) return
  const previous = result.value
  const expected = previous?.provenance?.source_sha256
  barSourceError.value = ''
  try {
    if (!expected && !previous?.chart_snapshot) throw Error('这份旧记录没有可核验的原图标识，请用原图重新开始核验。')
    if (expected && await digest(file) !== expected) throw Error('所选文件与此结果的原始图片或 PDF 不同，请选择原文件。')
    if (result.value !== previous || disposed) return
    replaceBarOriginal.value = false
    // Old snapshots can authenticate the input on the server. Don't replace the saved original before that check.
    if (!expected) pendingBarOriginal.value = file
    else { image.value = regionFile.value = file; await persistHistory() }
  } catch (e) {
    if (result.value === previous) barSourceError.value = e.message
  }
}

async function attachBarSource(file) {
  if (!file || busy.value || !canAttachBarSource.value) return
  const previous = result.value
  const boundOriginal = () => pendingBarOriginal.value || regionFile.value
  const original = boundOriginal()
  const selection = barSourceSelection(previous, selectedChartRegion.value, regionResult.value)
  barSourceError.value = ''
  if (!/\.(xlsx|xlsm|csv)$/i.test(file.name) || !file.size) {
    barSourceError.value = file.size ? '请选择 XLSX、XLSM 或 CSV 源表。' : '源表文件为空。'
    return
  }
  if (!original || !selection) {
    barSourceError.value = !original ? '请先重新关联此记录使用的原始图片或 PDF。' : '无法确认这份记录对应的子图，请重新选择原图中的子图。'
    return
  }
  const { candidate, page } = selection
  const controller = startChartRequest()
  let replacedHistory = null
  loading.value = true
  pendingOperation.value = '自动核对源表'
  try {
    if (previous.provenance?.source_sha256 && await digest(original) !== previous.provenance.source_sha256) {
      if (result.value === previous) replaceBarOriginal.value = true
      throw Error('当前原图与这份读数不符，请重新关联原文件。')
    }
    requireCurrentRequest(controller)
    const response = await postForm('/regions/analyze', barAnalysisForm(original, file, candidate, page, previous.chart_snapshot), controller.signal)
    requireCurrentRequest(controller)
    if (result.value !== previous || boundOriginal() !== original) return
    const expectedCrop = previous.provenance?.crop_artifact?.crop_sha256
    if (!barResultMatchesPanel(response, candidate, page) ||
        (expectedCrop && response.provenance?.crop_artifact?.crop_sha256 !== expectedCrop))
      throw Error('返回结果的子图与原读数不符，已保留原读数。')
    if (!response.status || response.status === 'image_only') throw Error('服务未返回源表匹配结果，已保留原读数。')
    if (response.standard_file?.sha256 && await digest(file) !== response.standard_file.sha256)
      throw Error('返回结果使用的源表与所选文件不符，已保留原读数。')
    requireCurrentRequest(controller)
    if (result.value !== previous || boundOriginal() !== original) return
    if (source.value !== file) {
      // Other panels may keep their image-only evidence. Source-dependent results belong to the old workbook.
      if (source.value || previous.status !== 'image_only') {
        if (props.historyRecord?.id !== historyId.value) await persistHistory('')
        requireCurrentRequest(controller)
        if (result.value !== previous || boundOriginal() !== original) return
        replacedHistory = historyId.value
        historyId.value = newHistoryId()
      }
      const retained = {}
      for (const [key, record] of Object.entries(panelCache.value)) {
        const imageOnly = record.structured?.result ?? record.result
        if (imageOnly?.status === 'image_only') retained[key] = { activeMode: 'structured', chartType: 'bar', structured: { result: imageOnly } }
      }
      panelCache.value = retained
      if (regionResult.value?.source_recommendation) regionResult.value = { ...regionResult.value, source_recommendation: null }
      source.value = file
    }
    if (pendingBarOriginal.value) image.value = regionFile.value = original
    selectedRegion.value = regionKey(candidate, page)
    selectedChartRegion.value = selection
    panelMode.value = 'structured'
    chartType.value = 'bar'
    result.value = { ...response, readerVersion: barReaderVersion, attached_source_name: file.name }
    snapshotPanel()
  } catch (e) {
    if (runController === controller && !disposed && result.value === previous) {
      if (pendingBarOriginal.value && e.name !== 'AbortError') replaceBarOriginal.value = true
      barSourceError.value = e.name === 'AbortError' ? '已停止核对，原图读数已保留。' : e.message || '源表核对失败。'
    }
  } finally {
    const saved = await finishChartRequest(controller)
    if (saved && replacedHistory && !disposed && typeof window !== 'undefined' &&
        window.location.hash === '#/chart-upload?history=' + encodeURIComponent(replacedHistory))
      window.location.hash = '#/chart-upload?history=' + encodeURIComponent(historyId.value)
  }
}

async function readRegion(candidate, page, parentController, force = false) {
  if (!regionFile.value) {
    regionError.value = '请重新选择原始图片后读取子图'
    return
  }
  selectPanel(candidate, page, 'structured')
  const awaitingSelection = ['awaiting_selection', 'source_unresolved'].includes(result.value?.status)
  if (!force && result.value?.readerVersion === barReaderVersion && result.value.status && !awaitingSelection &&
      !(source.value && result.value.status === 'image_only')) {
    snapshotPanel(); await persistHistory(); return
  }
  const controller = parentController || startChartRequest()
  const signal = controller.signal
  loading.value = true; error.value = ''; regionError.value = ''
  pendingOperation.value = '读取所选图表'
  try {
    await persistHistory()
    const cacheKey = await resultCacheKey(candidate, page)
    requireCurrentRequest(controller)
    if (!force && !awaitingSelection) {
      let cached
      try {
        const response = await fetch('/api/chart-result-cache/' + cacheKey, { signal })
        if (response.ok) cached = await response.json()
      } catch (e) {
        if (signal.aborted) throw e
      }
      requireCurrentRequest(controller)
      if (cached?.found && cached.result?.status && barResultMatchesPanel(cached.result, candidate, page)
          && !['awaiting_selection', 'source_unresolved'].includes(cached.result.status)) {
        result.value = cached.result; snapshotPanel(); return
      }
    }
    const form = barAnalysisForm(regionFile.value, source.value, candidate, page)
    const response = await postForm('/regions/analyze', form, signal)
    requireCurrentRequest(controller)
    if (!barResultMatchesPanel(response, candidate, page)) {
      throw new Error('本次读数与所选子图标识不符，请重新读取此图。')
    }
    response.readerVersion = barReaderVersion
    result.value = response
    snapshotPanel()
    if (['awaiting_selection', 'source_unresolved'].includes(response.status)) {
      if (force) await updateCachedResult(cacheKey, null, signal)
    } else if (response.status) await updateCachedResult(cacheKey, response, signal)
  } catch (e) {
    if (runController === controller && !disposed) error.value = e.name === 'AbortError' ? '已停止图片核验。' : (e.message || '子图读取失败')
  } finally {
    if (!parentController) finishChartRequest(controller)
  }
}

function scatterForm() {
  const selection = selectedChartRegion.value
  if (!selection || !regionFile.value || !source.value) throw new Error('请先上传图片和 Excel，并选择子图')
  const { candidate, page } = selection
  const form = new FormData()
  form.append('file', regionFile.value)
  form.append('source', source.value)
  form.append('candidate', JSON.stringify({
    id: candidate.id, label: candidate.label, box: candidate.box, chart_types: candidate.chart_types, page: candidate.page ?? page.page,
    review_flags: candidate.review_flags || [], review_required: Boolean(candidate.review_required),
    sibling_boxes: page.candidates.filter(item => item.id !== candidate.id).map(({ id, box }) => ({ id, box })),
  }))
  return form
}

async function readGeneral(candidate, page, force = false) {
  selectPanel(candidate, page, 'general')
  if (!force && generalResult.value) { snapshotPanel(); await persistHistory(); return }
  generalBusy.value = true; generalError.value = ''; generalResult.value = null; generalComparison.value = null; generalProposal.value = null; generalSourceRows.value = ''; generalAllRows.value = false; generalMappingConfirmed.value = false
  try {
    const form = new FormData()
    form.append('file', regionFile.value)
    form.append('candidate', JSON.stringify({ id: candidate.id, box: candidate.box, chart_types: candidate.chart_types, page: candidate.page ?? page.page,
      sibling_boxes: page.candidates.filter(item => item.id !== candidate.id).map(({ id, box }) => ({ id, box })) }))
    generalResult.value = await postForm('/general/read', form)
  } catch (e) { generalError.value = e.message || '读图失败' }
  finally { generalBusy.value = false }
}

async function readPie(candidate, page, force = false) {
  selectPanel(candidate, page, 'general')
  if (!force && generalResult.value) { snapshotPanel(); await persistHistory(); return }
  generalBusy.value = true; generalError.value = ''; generalResult.value = null; generalComparison.value = null
  pieProposal.value = null; pieRuleText.value = ''; pieImageRuleText.value = ''; pieImageRuleError.value = ''
  pieRulesConfirmed.value = false; pieComparison.value = null; pieError.value = ''
  try {
    const form = new FormData()
    form.append('file', regionFile.value)
    form.append('candidate', JSON.stringify({ id: candidate.id, box: candidate.box, chart_types: candidate.chart_types, page: candidate.page ?? page.page,
      sibling_boxes: page.candidates.filter(item => item.id !== candidate.id).map(({ id, box }) => ({ id, box })) }))
    generalResult.value = await postForm('/general/pie-read', form)
    pieImageRuleText.value = buildPieImageRuleText(generalResult.value.chart)
  } catch (e) { generalError.value = e.message || '饼图读图失败' }
  finally { generalBusy.value = false }
}

function buildPieImageRuleText(chart) {
  const rule = {
    geometry: chart.geometry,
    slices: (chart.points || []).map(p => ({
      label: p.category,
      start_angle: p.slice?.start_angle,
      end_angle: p.slice?.end_angle,
    })),
  }
  return JSON.stringify(rule, null, 2)
}

function applyPieImageRule() {
  pieImageRuleError.value = ''
  let rule
  try { rule = JSON.parse(pieImageRuleText.value) }
  catch { pieImageRuleError.value = '图片规则不是有效 JSON，请检查后再应用'; return }
  const chart = generalResult.value?.chart
  const g = rule.geometry
  if (!chart || !g || !g.center || !g.radius || g.direction !== 'clockwise') {
    pieImageRuleError.value = '图片规则缺少有效的 geometry（圆心/半径/顺时针）'; return
  }
  const angleByLabel = {}
  for (const s of rule.slices || []) angleByLabel[String(s.label || '').toLowerCase()] = s
  let matched = 0
  const newPoints = chart.points.map(p => {
    const s = angleByLabel[String(p.category).toLowerCase()]
    if (!s || !isFinite(s.start_angle) || !isFinite(s.end_angle)) return p
    matched += 1
    return { ...p, slice: { start_angle: Number(s.start_angle), end_angle: Number(s.end_angle) } }
  })
  if (!matched) { pieImageRuleError.value = '图片规则的 slices 标签与读图扇区对不上'; return }
  generalResult.value = { ...generalResult.value, chart: { ...chart, geometry: g, points: newPoints } }
  pieComparison.value = null; pieRulesConfirmed.value = false
}

async function suggestGeneralSource() {
  generalBusy.value = true; generalError.value = ''; generalProposal.value = null; generalComparison.value = null; generalSourceRows.value = ''; generalAllRows.value = false; generalMappingConfirmed.value = false
  try {
    const form = new FormData()
    form.append('source', source.value); form.append('chart', JSON.stringify(generalResult.value.chart))
    const p = await postForm('/general/source-proposal', form)
    generalProposal.value = p
    generalSheet.value = p.sheet; generalHeader.value = p.header_row
    generalCategoryColumn.value = p.category_column; generalValueColumn.value = p.value_column
    generalSeriesColumn.value = p.series_column || ''
    generalSourceRows.value = (p.selected_rows || []).join(', '); generalAllRows.value = false
  } catch (e) { generalError.value = e.message || '源表推荐失败' }
  finally { generalBusy.value = false }
}

async function compareGeneral() {
  generalBusy.value = true; generalError.value = ''; generalComparison.value = null
  try {
    if (!workbookSelected.value) throw new Error('通用源表比较需要 XLSX 或 XLSM 工作簿')
    if (!validGeneralNumbers.value) throw new Error('表头行必须是正整数，允许误差必须是非负有限数值')
    let sourceRows = null
    if (!generalAllRows.value) {
      const parts = generalSourceRows.value.split(/[，,\s]+/).filter(Boolean)
      if (!parts.length || parts.some(part => !/^[1-9]\d*$/.test(part))) throw new Error('请填写要提取的 Excel 行号，使用逗号分隔')
      sourceRows = parts.map(Number)
      if (new Set(sourceRows).size !== sourceRows.length) throw new Error('源表行号不能重复')
    }
    const form = new FormData()
    form.append('source', source.value); form.append('chart', JSON.stringify(generalResult.value.chart))
    form.append('sheet', generalSheet.value); form.append('header_row', String(generalHeader.value))
    form.append('category_column', generalCategoryColumn.value); form.append('value_column', generalValueColumn.value)
    form.append('series_column', generalSeriesColumn.value)
    if (sourceRows) form.append('source_rows', JSON.stringify(sourceRows))
    form.append('tolerance', String(generalTolerance.value))
    form.append('expected_categories', generalExpected.value)
    form.append('confirm_single_series_units', generalConfirmUnits.value ? '1' : '0')
    generalComparison.value = await postForm('/general/compare', form)
  } catch (e) { generalError.value = e.message || '源表比较失败' }
  finally { generalBusy.value = false }
}

function clearGeneralSourceRows() {
  generalSourceRows.value = ''; generalAllRows.value = false; generalMappingConfirmed.value = false; generalComparison.value = null
}

async function proposePieSource() {
  pieBusy.value = true; pieError.value = ''; pieProposal.value = null; pieComparison.value = null
  try {
    const form = new FormData()
    form.append('source', source.value); form.append('chart', JSON.stringify(generalResult.value.chart))
    const proposal = await postForm('/general/pie-proposal', form)
    pieProposal.value = proposal
    const rule = { ...proposal }
    delete rule.reason; delete rule.uncertain
    pieRuleText.value = JSON.stringify(rule, null, 2)
  } catch (e) { pieError.value = e.message || '聚合规则推荐失败' }
  finally { pieBusy.value = false }
}

async function comparePieChart() {
  pieBusy.value = true; pieError.value = ''; pieComparison.value = null
  try {
    let rule
    try { rule = JSON.parse(pieRuleText.value) }
    catch { throw new Error('聚合规则不是有效 JSON，请检查后再比较') }
    const form = new FormData()
    form.append('source', source.value); form.append('chart', JSON.stringify(generalResult.value.chart))
    form.append('rule', JSON.stringify(rule)); form.append('tolerance', String(Number(pieTolerance.value) / 100))
    pieComparison.value = await postForm('/general/pie-compare', form)
    pieRulesConfirmed.value = true
  } catch (e) { pieError.value = e.message || '聚合比较失败' }
  finally { pieBusy.value = false }
}

const currentSourceMapping = computed(() => {
  if (!generalSheet.value || !generalCategoryColumn.value || !generalValueColumn.value) return null
  const parts = generalSourceRows.value.split(/[，,\s]+/).filter(Boolean)
  if (!generalAllRows.value && (!parts.length || parts.some(part => !/^[1-9]\d*$/.test(part)))) return null
  return { sheet: generalSheet.value, header_row: generalHeader.value,
    category_column: generalCategoryColumn.value, value_column: generalValueColumn.value,
    series_column: generalSeriesColumn.value || null,
    source_rows: generalAllRows.value ? null : parts.map(Number),
    selection: generalAllRows.value ? 'all' : 'selected',
    note: '当前填写的源表位置；请核对图片和源表的对应关系。' }
})

function downloadCurrentSourceMapping() {
  if (!currentSourceMapping.value) {
    generalError.value = '请先填写有效的源表行号'; return
  }
  downloadJson(currentSourceMapping.value, 'source_mapping.json')
}

async function runLine() {
  const { candidate, page } = selectedChartRegion.value
  selectPanel(candidate, page, 'line')
  const requestId = ++lineRequestId
  lineBusy.value = true; lineError.value = ''; lineResult.value = null; lineRules.value = null; lineConfirmed.value = false
  pendingOperation.value = 'AI 生成折线图与源表规则'
  const controller = new AbortController()
  runController = controller
  emit('running-change', true)
  try {
    await persistHistory()
    const form = scatterForm()
    if (lineSheet.value) form.append('sheet', lineSheet.value)
    const response = await postForm('/line/rules', form, controller.signal)
    if (requestId !== lineRequestId) return
    const { image_rule, source_rule, ...evidence } = response
    lineRules.value = { evidence, image: JSON.stringify(image_rule, null, 2), source: JSON.stringify(source_rule, null, 2) }
    lineRulesVersion.value = 2
    snapshotPanel()
  } catch (e) {
    if (requestId === lineRequestId) lineError.value = e.name === 'AbortError' ? '已停止折线图核验。' : (e.message || '折线图核验失败')
  } finally {
    if (runController === controller) runController = null
    if (requestId === lineRequestId) { lineBusy.value = false; pendingOperation.value = ''; persistHistory() }
    emit('running-change', false)
  }
}

async function previewLine(confirmShared = false) {
  if (lineRulesVersion.value !== 2) { lineError.value = '历史规则需要重新生成后才能预演。'; return }
  const requestId = ++lineRequestId
  lineBusy.value = true; lineError.value = ''; lineResult.value = null; lineConfirmed.value = false
  pendingOperation.value = 'Python 读取图片与源表'
  try {
    const form = scatterForm()
    form.append('image_rule', pixelRuleJson(lineRules.value))
    form.append('source_rule', JSON.stringify(JSON.parse(lineRules.value.source)))
    if (confirmShared) form.append('shared_confirmations', JSON.stringify(lineSharedSelection.value.map(key => { const [category, series] = JSON.parse(key); return { category, series } })))
    else lineSharedSelection.value = []
    const response = await postForm('/line/compare', form)
    if (requestId !== lineRequestId) return
    lineResult.value = response
    snapshotPanel()
  } catch (e) { if (requestId === lineRequestId) lineError.value = e.message || '预演失败，请检查规则' }
  finally { if (requestId === lineRequestId) { lineBusy.value = false; pendingOperation.value = ''; persistHistory() } }
}

async function proposeScatterRules(candidate, page) {
  const refresh = panelMode.value === 'scatter' && Boolean(scatterRules.value || scatterResult.value)
  const requestId = ++scatterRequestId
  selectPanel(candidate, page, 'scatter')
  if (scatterRules.value && !refresh) {
    snapshotPanel()
    await persistHistory()
    return
  }
  scatterBusy.value = true; scatterError.value = ''; scatterRules.value = null; scatterResult.value = null
  try {
    const rules = await postForm('/scatter/rules', scatterForm())
    if (requestId !== scatterRequestId) return
    scatterCropSize.value = rules.crop_size
    const { image_rule, source_rule, ...evidence } = rules
    scatterRules.value = { evidence, image: JSON.stringify(image_rule, null, 2), source: JSON.stringify(source_rule, null, 2) }
  } catch (e) { if (requestId === scatterRequestId) scatterError.value = e.message || '规则生成失败' }
  finally { if (requestId === scatterRequestId) scatterBusy.value = false }
}

async function compareScatter() {
  const requestId = ++scatterRequestId
  scatterBusy.value = true; scatterError.value = ''; scatterResult.value = null
  try {
    const form = scatterForm()
    form.append('image_rule', pixelRuleJson(scatterRules.value))
    form.append('source_rule', JSON.stringify(JSON.parse(scatterRules.value.source)))
    const result = await postForm('/scatter/compare', form)
    if (requestId !== scatterRequestId) return
    scatterResult.value = result
    scatterTab.value = 0
    scatterPage.value = 0
  } catch (e) { if (requestId === scatterRequestId) scatterError.value = e.message || '比较失败，请检查规则' }
  finally { if (requestId === scatterRequestId) scatterBusy.value = false }
}

function pixelRuleJson(rules) {
  const parsed = JSON.parse(rules.image)
  const digest = rules.evidence?.enhancement?.output_sha256
  return JSON.stringify(digest ? { ...parsed, reader_input_sha256: digest } : parsed)
}

function percent(value) {
  return value == null ? '无法计算' : `${(value * 100).toFixed(2)}%`
}

function csvCell(value) {
  const s = String(value ?? '')
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
}

// 把饼图几何预测的 points 组装成可直接下载的 CSV
function buildPredictedCsv(chart) {
  const header = ['扇区编号', '类别', '预测占比(%)', '单位', '数据来源', '起始角度', '结束角度']
  const lines = [header.map(csvCell).join(',')]
  for (const [i, p] of (chart?.points || []).entries()) {
    const a0 = p.slice?.start_angle
    const a1 = p.slice?.end_angle
    const row = [
      i + 1,
      p.category ?? '',
      p.value == null ? '' : Number(p.value).toFixed(2),
      p.unit ?? '',
      p.value_source ?? '',
      a0 == null ? '' : Number(a0).toFixed(2),
      a1 == null ? '' : Number(a1).toFixed(2),
    ]
    lines.push(row.map(csvCell).join(','))
  }
  return lines.join('\r\n')
}

function downloadPredictedCsv() {
  downloadCsv(buildPredictedCsv(generalResult.value?.chart), 'pie_geometry_predicted.csv')
}

function downloadCsv(text, name) {
  if (!text) return
  const blob = new Blob(['\ufeff', text], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url; a.download = name; a.click()
  URL.revokeObjectURL(url)
}

function downloadJson(value, name) {
  const blob = new Blob([JSON.stringify(value, null, 2)], { type: 'application/json;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url; a.download = name; a.click()
  URL.revokeObjectURL(url)
}

function fmt(v, d = 4) {
  return v === null || v === undefined || Number.isNaN(Number(v)) ? '—' : Number(v).toFixed(d)
}
function barValue(v) {
  const n = Math.abs(Number(v))
  return n > 0 && n < 0.01 ? Number(v).toPrecision(4) : fmt(v)
}
function statusText(status) {
  return ({ ready: '可用', recognized: '已识别', review: '待复核', matched: '一致', different: '差异', not_read: '图上漏读', unmatched_chart: '图读点未映射' })[status] || status || '—'
}
function readingMethodText(source) {
  return ({ printed: '图上直接标注', estimated: 'Python 几何估算', unknown: '未知（未猜测）' })[source] || '未知（未猜测）'
}
function confidenceText(value) {
  return value === null || value === undefined ? '—' : `${(Number(value) * 100).toFixed(0)}%`
}
function sourceFileType(name = result.value?.standard_file?.name || result.value?.attached_source_name || source.value?.name || '') {
  return String(name).toLowerCase().endsWith('.csv') ? 'csv' : 'xlsx'
}
function sourceStructureName(candidate) {
  if (candidate?.sheet) return `工作表 ${candidate.sheet}`
  return `CSV ${result.value?.standard_file?.name || result.value?.attached_source_name || candidate?.source_file || source.value?.name || '标准源文件'}`
}
function candidateColumn(candidate, key) {
  const value = candidate?.[key]
  if (value === null || value === undefined || value === '') return '无'
  return sourceFileType() === 'csv' ? `第 ${value} 列` : String(value)
}
function candidateValueColumns(candidate) {
  if (candidate?.value_cols?.length) {
    return candidate.value_cols.map((col) => `${sourceFileType() === 'csv' ? `第 ${col} 列` : col}（${candidate.headers?.value_columns?.[col] || ''}）`).join('、')
  }
  return `${candidateColumn(candidate, 'value_col')}（${candidate?.headers?.value || '数值'}）`
}
function sourceLocation(row) {
  if (Array.isArray(row?.source_rows) && result.value?.candidate?.id_col) {
    const addresses = row.source_rows.map(n => result.value.candidate.id_col + n)
    return addresses.length ? `${row.source_sheet}!${addresses.join('、')}` : '—'
  }
  if (row?.source_cell) return sourceCellLabel(row)
  if (row?.source_row != null && row?.source_column != null) {
    const filename = row.source_file || result.value?.standard_file?.name || result.value?.attached_source_name || source.value?.name || 'CSV'
    return `${filename} / 第 ${row.source_row} 条记录 · 第 ${row.source_column} 列${row.source_column_name ? '（' + row.source_column_name + '）' : ''}`
  }
  return '—'
}
function barResultLabel(row, status) {
  if (status === 'unmatched_chart') return '未定位源表位置'
  if (status === 'missing_survey_source') return '缺少该系列源表'
  if (status === 'review' && row.source_observations?.length) return '已定位原始观测'
  if (status === 'review' && row.source_options?.length) return row.source_options.length > 1 ? '来源未唯一确定' : '已定位候选源值'
  if (status === 'review' && row.source_alternatives?.length) {
    if (row.chart_read_status !== 'recognized') return statusText(row.chart_read_status || status)
    if (row.both_summary_values_differ) return '两列数值均超容差'
    return '已读 · 统计量未注明'
  }
  return statusText(status)
}
function geometryText(position, axis) {
  const parts = []
  if (position && [position.x, position.y].every(Number.isFinite)) {
    parts.push(`位置 x=${Number(position.x).toFixed(3)}, y=${Number(position.y).toFixed(3)}`)
  }
  if (axis) {
    const ticks = Array.isArray(axis.ticks)
      ? axis.ticks.map((tick) => `${tick.value}@${tick.coordinate}`).join(', ')
      : ''
    parts.push(`${axis.value_axis || '未知'}轴/${axis.scale || '未知'}${ticks ? `；刻度 ${ticks}` : ''}`)
  }
  return parts.join(' · ') || '—'
}
</script>

<template>
  <div class="upload-page" :class="{ embedded }">
    <div v-if="!embedded" class="head">
      <button class="back" @click="$emit('exit')"><AppIcon name="back" :size="14" /> 返回首页</button>
      <div>
        <h1>图表读数 · 标准数据核验</h1>
        <p>视觉模型只读取图像；Python 从 XLSX 单元格或 CSV 记录读取标准值，再负责几何换算、匹配和指标计算，图读与标准值分开留痕。</p>
      </div>
    </div>
    <div v-if="recoveryNotice" class="recovery-note" role="status">{{ recoveryNotice }}<button class="ghost" @click="recoveryNotice = ''; interruptedRequest = false">知道了</button></div>
    <div v-if="interruptedRequest" class="err" role="alert">上一次请求的服务端完成状态未知。已有已保存内容仍可查看；请检查后重新执行未完成步骤，系统不会将其标记为成功。</div>

    <div v-if="!embedded" class="notice">
      <strong>怎么操作：</strong>上方选择 PNG/JPEG 图片，下方候选流程会共用这张图。上传对应标准源表后可计算读数一致率。原图会保留，图像处理只使用副本。
      <details class="process-details">
        <summary>查看读图和评分说明</summary>
        <p>视觉模型只读取图片，不接收标准表数值。Python 从 XLSX 单元格或 CSV 原记录提取标准值，再按类别、系列和误差规则比较。读不清的数据会标出。没有对应标准表时，可导出读图中间层 JSON 和图读 CSV。</p>
      </details>
    </div>

    <section v-if="!embedded" class="card form">
      <label>图表图片（PNG/JPEG）<input ref="imageInput" type="file" :disabled="busy" accept="image/png,image/jpeg" @change="pick($event, 'image')" /></label>
      <label>标准源表（可选；核对需要，XLSX/XLSM/CSV）<input type="file" :disabled="busy" accept=".xlsx,.xlsm,.csv,text/csv" @change="pick($event, 'source')" /></label>
      <button class="primary" :disabled="busy" @click="run">{{ loading ? '处理中…' : (source ? '开始读图并核对 Excel' : '开始读图并导出 CSV') }}</button>
      <span v-if="image" class="file">图：{{ image.name }}</span>
      <span v-if="source" class="file">表：{{ source.name }}</span>
    </section>

    <section class="card region-form">
      <div class="region-copy">
        <h2>先看候选框和裁剪图</h2>
        <span class="provider">供应商 {{ provider?.name || providerId || '未配置' }} · 模型 {{ provider?.model || '未配置' }}</span>
        <p class="sub">{{ embedded ? '正在处理主页选择的图片。单图自动读数，复合图请在下方选择子图。' : '请在上方选择 PNG/JPEG 图片。点上方按钮开始读取和核对；想先检查候选框时点下方按钮。单图会自动继续读图，复合图会显示候选供你选择。' }}</p>
      </div>
      <button class="ghost" :disabled="busy" @click="findRegions">{{ regionLoading ? '定位中…' : '定位候选（单图继续读数）' }}</button>
      <span v-if="source && !workbookSelected" class="file">CSV 可用于结构化核验；散点三尺寸比较需要 XLSX 或 XLSM。</span>
      <span v-if="regionFile" class="file">{{ regionFile.name }}</span>
      <span v-if="embedded && loading" class="file">正在定位和读取，请稍候…</span>
      <p v-if="regionResult?.image_asset" class="asset-meta">
        原图：{{ regionResult.image_asset.safe_filename }} · {{ regionResult.image_asset.width }}×{{ regionResult.image_asset.height }} · {{ regionResult.image_asset.byte_size }} bytes · SHA-256 {{ regionResult.image_asset.sha256?.slice(0, 12) }}
      </p>
    </section>
    <div v-if="regionError" class="err">{{ regionError }}</div>
    <section v-if="regionResult" class="card region-results">
      <h2>{{ regionResult.detection_method === 'vlm' ? '视觉大模型整图判断与候选框' : '几何候选框（非视觉大模型）' }}</h2>
      <p v-if="regionResult.detection_method === 'vlm'" class="sub">AI 判断：{{ regionResult.kind === 'pdf' ? (regionResult.is_composite ? 'PDF 页面中包含复合图子图' : 'PDF 页面按页检查') : (regionResult.is_composite ? '复合图（多个子图）' : '单图（一个完整图表）') }}。{{ regionResult.reason }}<template v-if="regionResult.is_composite">候选框坐标为相对整页/整图比例 [x0, y0, x1, y1]；预览供用户选取。</template><template v-else>完整页面/图像框将保留原始裁剪、生成增强图并供后续读图。</template></p>
      <p v-else class="sub">{{ regionResult.reason }} 坐标为相对于 PDF 原页的归一化 [x0, y0, x1, y1]。这些是几何启发式候选，不是 AI 判断。</p>
      <div class="candidate-layout">
        <aside class="candidate-sidebar" aria-label="子图列表">
          <h3>子图列表</h3>
          <template v-for="page in regionResult.pages" :key="page.page">
            <p v-if="regionResult.kind === 'pdf'" class="sub">第 {{ page.page }} 页</p>
            <button v-for="candidate in page.candidates" :key="candidate.id" type="button"
              class="candidate-choice" :class="{ selected: selectedRegion === regionKey(candidate, page) }"
              :disabled="busy" :aria-pressed="selectedRegion === regionKey(candidate, page)"
              @click="selectCandidate(candidate, page)">
              <img v-if="candidate.preview_data_url" :src="candidate.preview_data_url" :alt="`${candidate.id} 子图`" />
              <span><strong>{{ candidate.label ? `子图 ${candidate.label}` : candidate.id }}</strong>
                <small>{{ candidate.id }}<template v-if="regionResult.source_recommendation?.panel_id === candidate.id || recommendedMatches.some(m => m.panel_id === candidate.id)"> · AI 推荐</template></small>
              </span>
            </button>
          </template>
        </aside>
        <div class="candidate-detail">
          <div v-if="chartType === 'bar' && result?.comparison?.length && selectedChartRegion" class="recommendation">
            <strong>当前子图的源表匹配</strong>
            <p>{{ result.metric?.display }}<template v-if="result.candidate?.sheet"> · {{ result.candidate.sheet }}</template></p>
            <p v-if="result.review_reason">{{ result.review_reason }}</p>
          </div>
          <div v-else class="recommendation">
            <strong>AI 推荐结果</strong>
            <button v-if="workbookSelected" type="button" class="recommendation-refresh" :class="{ 'is-loading': recommendationBusy }" :disabled="busy" :aria-label="recommendationBusy ? '正在重新推荐' : '重新推荐'" :title="recommendationBusy ? '正在重新推荐' : '重新推荐'" @click="refreshRecommendations"><AppIcon name="refresh" :size="17" /></button>
            <p v-if="recommendationError" class="err" role="alert">{{ recommendationError }}</p>
            <p v-if="regionResult.source_recommendation?.panel_id">整图初筛推荐：{{ regionResult.source_recommendation.panel_id }}。{{ regionResult.source_recommendation.reason }}</p>
            <p v-else>{{ regionResult.source_recommendation?.reason || '暂无关联源表的推荐，请从左侧选择子图。' }}</p>
            <div v-if="recommendedMatches.length && selectedChartRegion" class="match-list">
              <p v-if="!selectedMatches.length">{{ chartType === 'bar' ? '读取当前子图后，AI 将按图中标签自动匹配源表。' : '当前子图没有找到明确的表格推荐。' }}</p>
              <div v-for="(match, i) in selectedMatches" :key="i" class="match-item">
                <span><strong>{{ match.sheet }}</strong><template v-if="match.range"> · AI 估计区域 {{ match.range }}</template> · 模型自评 {{ match.confidence }}<br>{{ match.reason }}</span>
                <button v-if="chartType === 'line' && lineSheets.includes(match.sheet)" class="btn btn-sm" @click="lineSheet = match.sheet; lineRules = null; lineResult = null; lineConfirmed = false">选择此表</button>
              </div>
            </div>
          </div>
          <template v-if="selectedChartRegion">
            <div class="detail-head"><div><h3>当前选择：{{ selectedChartRegion.candidate.label ? `子图 ${selectedChartRegion.candidate.label}` : selectedChartRegion.candidate.id }}</h3><p class="sub">{{ selectedChartRegion.candidate.id }}<template v-if="selectedChartRegion.candidate.chart_types?.length"> · AI 识别类型：{{ selectedChartRegion.candidate.chart_types.join('、') }}</template></p></div></div>
            <div v-crop-wipe="selectedEvidence" class="detail-preview"><img v-if="selectedPreview" :src="selectedPreview" alt="所选子图原始裁剪" /></div>
            <label class="chart-type">图表类型
              <select v-model="chartType" :disabled="busy" @change="onChartTypeChange"><option value="scatter">散点图</option><option value="line">折线图</option><option value="bar">柱状图</option><option value="pie">饼状图</option></select>
            </label>
            <label v-if="chartType === 'line'" class="chart-type">对应 Excel 工作表
              <select v-model="lineSheet" :disabled="lineBusy" @change="lineRules = null; lineResult = null; lineConfirmed = false"><option value="">由 AI 推荐</option><option v-for="sheet in lineSheets" :key="sheet" :value="sheet">{{ sheet }}</option></select>
            </label>
            <p v-if="chartType === 'line' && lineSheetError" class="err">{{ lineSheetError }}</p>
            <p v-if="chartType === 'bar'" class="sub">按柱顶和坐标轴读图；附上工作簿可逐柱核对。</p>
            <p v-else-if="chartType === 'pie'" class="sub">饼图可使用通用读图。</p>
            <p v-else-if="!workbookSelected" class="sub">请先上传 XLSX 或 XLSM 源表。</p>
            <button v-if="chartType === 'bar'" class="primary start-view" :disabled="busy" @click="readRegion(selectedChartRegion.candidate, selectedChartRegion.page, undefined, Boolean(result))">{{ result ? '重新读取柱状图' : '读取柱状图' }}</button>
            <button v-else-if="chartType === 'line'" class="primary start-view" :disabled="busy || !workbookSelected" @click="runLine">{{ lineBusy ? '处理中…' : (lineRules ? '重新生成规则' : '开始识图') }}</button>
            <button v-else-if="chartType === 'pie'" class="primary start-view" :disabled="busy" @click="readPie(selectedChartRegion.candidate, selectedChartRegion.page)">{{ generalBusy ? '读图中…' : (generalResult ? '重新读取饼图' : '开始读图') }}</button>
            <button v-else class="primary start-view" :disabled="busy || !workbookSelected || chartType !== 'scatter'" @click="proposeScatterRules(selectedChartRegion.candidate, selectedChartRegion.page)">{{ scatterBusy ? '识图中…' : (scatterRules || scatterResult ? '重新识图' : '开始识图') }}</button>
            <details class="candidate-more"><summary>更多子图操作与信息</summary>
            <strong>{{ selectedChartRegion.candidate.id }}<template v-if="selectedChartRegion.candidate.label"> · 标签 {{ selectedChartRegion.candidate.label }}</template><template v-if="selectedChartRegion.candidate.confidence != null"> · 置信度 {{ selectedChartRegion.candidate.confidence }}</template><template v-if="regionResult.source_recommendation?.panel_id === selectedChartRegion.candidate.id"> · AI 推荐关联源表</template></strong>
            <code>整图归一化框: {{ selectedChartRegion.candidate.box.join(', ') }}</code>
            <small v-if="regionResult.detection_method === 'vlm'">{{ selectedChartRegion.candidate.shared_axes_group ? `共用坐标轴组：${selectedChartRegion.candidate.shared_axes_group}` : '未标记共用坐标轴' }}</small>
            <small v-if="selectedChartRegion.candidate.chart_types?.length">图表类型：{{ selectedChartRegion.candidate.chart_types.join(' + ') }}</small>
            <small>{{ selectedChartRegion.candidate.source }}<template v-if="selectedChartRegion.candidate.review_required"> · 边界待确认</template><template v-if="selectedChartRegion.candidate.review_flags?.length"> · 模型标记：{{ selectedChartRegion.candidate.review_flags.join('、') }}</template><template v-else-if="regionResult.detection_method === 'vlm'"> · 无模型复核标记</template></small>
            <small v-if="selectedChartRegion.candidate.box[0] === 0 && selectedChartRegion.candidate.box[1] === 0 && selectedChartRegion.candidate.box[2] === 1 && selectedChartRegion.candidate.box[3] === 1" class="whole-warning">{{ regionResult.is_composite ? '全图候选：后续按此框裁剪；当前框仍需用户选取。' : '单图完整框：已保留原始裁剪并生成增强图，供后续读图。' }}</small>
             <small v-if="selectedChartRegion.candidate.crop_margin_clamped">留白超出原图边界，裁剪已安全夹紧；这是留白说明，不代表子图内容被截断。</small>
             <small v-if="selectedChartRegion.candidate.crop_review_flags?.length">裁剪检查标记：{{ selectedChartRegion.candidate.crop_review_flags.join('、') }}</small>
            <small v-if="selectedChartRegion.candidate.crop_artifact">子图裁剪和预览已保存。</small>
             <button v-if="selectedChartRegion.candidate.crop_artifact" class="ghost path-copy" @click.stop="copyCropAbsolutePath(selectedChartRegion.candidate.crop_artifact.crop_absolute_path, `candidate:${selectedRegion}`)">{{ cropPathCopyState[`candidate:${selectedRegion}`]?.copied ? '已复制绝对路径' : '复制子图绝对路径' }}</button>
             <small v-if="cropPathCopyState[`candidate:${selectedRegion}`]?.message" role="status">{{ cropPathCopyState[`candidate:${selectedRegion}`].message }}</small>
              <div class="candidate-actions">
                <button class="ghost" :disabled="busy" @click="readGeneral(selectedChartRegion.candidate, selectedChartRegion.page)">通用读图 CSV</button>
                <button class="ghost" :disabled="busy" @click="readGeneral(selectedChartRegion.candidate, selectedChartRegion.page, true)">重新通用读图</button>
                <button v-if="chartType === 'bar'" class="ghost" :disabled="busy" @click="readRegion(selectedChartRegion.candidate, selectedChartRegion.page)">读取此候选</button>
                <button v-if="chartType === 'bar'" class="ghost" :disabled="busy" @click="readRegion(selectedChartRegion.candidate, selectedChartRegion.page, undefined, true)">重新读取候选</button>
              </div>
            </details>
          </template>
          <p v-else class="sub">尚未发现可选子图。</p>
        </div>
      </div>
    </section>

    <div v-if="generalError" class="err">{{ generalError }}</div>
    <section v-if="generalResult" class="card">
      <h3>AI 通用读图结果</h3>
      <p>图上标注由模型读取；估计值由 Python 根据点位和轴刻度换算。</p>
      <button class="ghost" @click="downloadCsv(generalResult.chart_csv, 'chart_readings.csv')">下载图表 CSV</button>
      <button class="ghost" @click="downloadJson(generalResult.chart, 'chart_readings.json')">下载 AI 读图 JSON</button>
      <details class="json-preview">
        <summary>查看中间层 JSON</summary>
        <div class="json-columns">
          <div><h3>读图中间层 JSON</h3><pre tabindex="0">{{ JSON.stringify(generalResult.chart, null, 2) }}</pre></div>
          <div><h3>当前源表映射 JSON</h3><pre v-if="currentSourceMapping" tabindex="0">{{ JSON.stringify(currentSourceMapping, null, 2) }}</pre><p v-else class="sub">选择工作表、列和数据行后显示映射规则。</p></div>
        </div>
      </details>
      <div class="table-wrap"><table><thead><tr><th>类别</th><th>系列</th><th>数值</th><th>单位</th><th>来源</th></tr></thead><tbody><tr v-for="(p, i) in generalResult.chart.points" :key="i"><td>{{ p.category }}</td><td>{{ p.series }}</td><td>{{ p.value ?? '未知' }}</td><td>{{ p.unit }}</td><td>{{ p.value_source }}</td></tr></tbody></table></div>

      <div v-if="generalResult.chart.chart_type === 'pie'" class="pie-flow pie-geometry-standalone">
        <h4>饼图几何识别与预测占比</h4>
        <p class="sub">红圈为定位的圆心和外半径，编号按顺时针从 12 点钟方向开始。<strong class="geom-hint">橙色百分比是量角器几何预测值</strong>，红色为图上印刷真值；请核对红圈与扇区分界线是否对齐。</p>
        <div v-crop-wipe="generalResult"><PieOverlay
          :image="generalResult.reader_image_data_url"
          :size="generalResult.crop_size"
          :chart="generalResult.chart"
          :comparison="null" /></div>
        <ul class="pie-legend">
          <li><span class="pie-dot" style="background:#e11d48"></span>印刷真值</li>
          <li><span class="pie-dot" style="background:#ea580c"></span>几何预测值</li>
        </ul>
        <button class="ghost predicted-csv-btn" @click="downloadPredictedCsv">下载预测 CSV（含全部扇区预测占比）</button>
      </div>

      <p v-if="source && !workbookSelected">通用源表比较需要 XLSX 或 XLSM 工作簿。</p>
      <div v-if="workbookSelected">
        <template v-if="generalResult.chart.chart_type === 'pie'">
          <div class="pie-flow">
            <h4>① 规则确认</h4>
            <p class="sub">左为图片规则（圆心/半径/扇区角度），右为源表聚合规则，均可修改。图片规则改动后点「应用图片规则」重画。</p>
            <div class="scatter-rules">
              <label>图片规则 JSON
                <textarea v-model="pieImageRuleText" rows="14" @input="pieImageRuleError = ''" />
                <button type="button" class="ghost" :disabled="pieBusy" @click="applyPieImageRule">应用图片规则</button>
                <small v-if="pieImageRuleError" class="general-review">{{ pieImageRuleError }}</small>
              </label>
              <label>源表规则 JSON（聚合规则）
                <button type="button" class="ghost" :disabled="pieBusy" @click="proposePieSource">AI 推荐聚合规则</button>
                <p v-if="pieProposal" class="sub"><strong>AI 建议：</strong>{{ pieProposal.reason }}{{ pieProposal.uncertain ? '（需确认，请核对分组列与分桶）' : '' }}</p>
                <textarea v-model="pieRuleText" rows="14" @input="pieComparison = null; pieRulesConfirmed = false" placeholder="点击上方按钮由 AI 生成，或手动填写" />
              </label>
            </div>

            <label class="pie-tolerance">允许相对误差（%）
              <input v-model.number="pieTolerance" type="number" min="0" step="any" @input="pieComparison = null; pieRulesConfirmed = false" />
            </label>
            <p v-if="pieError" class="err">{{ pieError }}</p>
            <button class="primary" :disabled="pieBusy || !pieRuleText.trim()" @click="comparePieChart">{{ pieBusy ? '比较中…' : '确认规则并比较' }}</button>

            <div v-if="pieComparison" class="general-comparison">
              <h4>② 扇区覆盖与逐扇区对照</h4>
              <p>{{ pieComparison.message }}</p>
              <div v-if="pieComparison.score" class="general-score">
                <strong>{{ percent(pieComparison.score.accuracy) }}</strong>
                <span>符合 {{ pieComparison.score.correct }} / {{ pieComparison.score.total }} 桶 · 漏读 {{ pieComparison.score.missing }} · 多读 {{ pieComparison.score.extra_count }}</span>
                <small>{{ pieComparison.score.note }}</small>
              </div>
              <div v-crop-wipe="generalResult"><PieOverlay
                :image="generalResult.reader_image_data_url"
                :size="generalResult.crop_size"
                :chart="generalResult.chart"
                :comparison="pieComparison" /></div>
              <ul class="pie-legend">
                <li><span class="pie-dot" style="background:#16a34a"></span>符合</li>
                <li><span class="pie-dot" style="background:#dc2626"></span>差异</li>
                <li><span class="pie-dot" style="background:#ea580c"></span>多读</li>
                <li><span class="pie-dot" style="background:#ca8a04"></span>待确认</li>
              </ul>
              <div class="candidate-actions">
                <button class="ghost" @click="downloadCsv(pieComparison.source_csv, 'pie_source.csv')">下载标准聚合 CSV</button>
                <button class="ghost" @click="downloadCsv(pieComparison.comparison_csv, 'pie_comparison.csv')">下载比较明细 CSV</button>
              </div>
              <div class="table-wrap"><table><thead><tr><th>扇区编号</th><th>类别</th><th>图读值</th><th>源表值</th><th>源表桶计数</th><th>工作表</th><th>相对误差</th><th>绝对差</th><th>结果</th></tr></thead>
                <tbody><tr v-for="(r, i) in pieComparison.rows" :key="i"><td>{{ i + 1 }}</td><td>{{ r.category }}</td><td>{{ r.image_value ?? '未知' }}</td><td>{{ r.source_value ?? '未知' }}</td><td>{{ r.source_count ?? '—' }}</td><td>{{ r.sheet ?? '—' }}</td><td>{{ r.relative_error == null ? '—' : percent(r.relative_error) }}</td><td>{{ r.absolute_error == null ? '—' : fmt(r.absolute_error, 2) }}</td><td :class="r.status === '符合' ? 'general-ok' : 'general-review'">{{ r.status }}</td></tr></tbody>
              </table></div>
            </div>
          </div>
        </template>
        <template v-else><p>让 AI 推荐源表位置，或手动填写：</p>
        <button class="ghost" :disabled="busy" @click="suggestGeneralSource">AI 推荐源表位置</button>
        <p v-if="generalProposal"><strong>AI 初步建议：</strong>{{ generalProposal.reason }}{{ generalProposal.uncertain ? '（需要确认；相似工作表：' + (generalProposal.similar_sheets?.join('、') || '请查看源表') + '）' : '' }}</p>
        <p v-if="generalSheet && generalCategoryColumn && generalValueColumn" class="general-source-current">当前实际取数位置：{{ generalSheet }}，表头第 {{ generalHeader }} 行，类别 {{ generalCategoryColumn.toUpperCase() }} 列，数值 {{ generalValueColumn.toUpperCase() }} 列，{{ generalSeriesColumn ? '系列 ' + generalSeriesColumn.toUpperCase() + ' 列' : '单系列（无系列列）' }}。</p>
        <label>工作表 <input v-model="generalSheet" @input="clearGeneralSourceRows" /></label>
        <label>表头行 <input v-model.number="generalHeader" type="number" min="1" @input="clearGeneralSourceRows" /></label>
        <label>类别列 <input v-model="generalCategoryColumn" placeholder="例如 B" @input="clearGeneralSourceRows" /></label>
        <label>数值列 <input v-model="generalValueColumn" placeholder="例如 F" @input="clearGeneralSourceRows" /></label>
        <label>系列列（可选） <input v-model="generalSeriesColumn" placeholder="例如 C" @input="clearGeneralSourceRows" /></label>
        <div class="general-row-selection"><strong>从源表提取哪些行？</strong><p>AI 建议工作表和列后，程序按图中类别找出对应行；请核对，漏掉的行可手动补上。</p>
          <label><input v-model="generalAllRows" type="checkbox" @change="generalComparison = null; generalMappingConfirmed = false" /> 表中数据全部对应图片，提取表头后的全部行</label>
          <label v-if="!generalAllRows">指定行号 <input v-model="generalSourceRows" placeholder="例如 3, 4, 186, 191" @input="generalComparison = null; generalMappingConfirmed = false" /></label>
          <p v-if="generalProposal?.unresolved_categories?.length" class="general-review">未能唯一匹配：{{ generalProposal.unresolved_categories.map(x => x.category + '（' + x.reason + '）').join('、') }}。请检查工作表或补充行号。</p>
          <button class="ghost" :disabled="!generalSheet || !generalCategoryColumn || !generalValueColumn || (!generalAllRows && !generalSourceRows.trim())" @click="downloadCurrentSourceMapping">下载当前源表位置 JSON</button>
          <label><input v-model="generalMappingConfirmed" type="checkbox" @change="generalComparison = null" /> 已核对工作表、列和提取行与图片对应</label>
        </div>
        <label>允许误差 <input v-model.number="generalTolerance" type="number" min="0" step="any" @input="generalComparison = null" /></label>
        <details><summary>计算准确率（可选）</summary><p>人工填写图中全部应读数据，每行一项。单系列填写类别；多系列填写“类别 | 系列”。漏读计入分母。</p><textarea v-model="generalExpected" rows="5" placeholder="每行一个完整类别" @input="generalComparison = null" /><label><input v-model="generalConfirmUnits" type="checkbox" @change="generalComparison = null" /> 已确认清单完整、系列对应且两边单位一致</label></details>
        <button class="ghost" :disabled="busy || !validGeneralNumbers || !workbookSelected || !generalMappingConfirmed || !generalSheet || !generalCategoryColumn || !generalValueColumn || (!generalAllRows && !generalSourceRows.trim())" @click="compareGeneral">提取源表并比较</button>
        </template>
      </div>
      <div v-if="generalComparison" class="general-comparison"><h4>图表与源表比较</h4><p>{{ generalComparison.message }}</p><div v-if="generalComparison.score" class="general-score"><strong>{{ percent(generalComparison.score.accuracy) }}</strong><span>符合 {{ generalComparison.score.correct }} / {{ generalComparison.score.total }} 项 · 漏读 {{ generalComparison.score.missing }} · 多读 {{ generalComparison.score.extra_count }}</span><small>{{ generalComparison.score.note }}</small></div><button class="ghost" @click="downloadCsv(generalComparison.source_csv, 'source.csv')">下载标准 CSV</button><button v-if="generalComparison.comparison_csv" class="ghost" @click="downloadCsv(generalComparison.comparison_csv, 'comparison.csv')">下载比较明细 CSV</button>
        <div class="table-wrap"><table><thead><tr><th>类别</th><th>系列</th><th>图读值</th><th>源表值</th><th>单元格</th><th>差值</th><th>结果</th></tr></thead><tbody><tr v-for="(r, i) in generalComparison.rows" :key="i"><td>{{ r.category }}</td><td>{{ r.series || '—' }}</td><td>{{ r.image_value ?? '未知' }}</td><td>{{ r.source_value ?? '未知' }}</td><td>{{ r.source_cell || '—' }}</td><td>{{ fmt(r.difference) }}</td><td :class="r.status === '符合' ? 'general-ok' : 'general-review'">{{ r.status }}</td></tr></tbody></table></div></div>
    </section>

    <div v-if="lineError && chartType === 'line'" class="err" role="alert">{{ lineError }}</div>
    <section v-if="lineRules && chartType === 'line'" class="card">
      <h3>折线图识别规则</h3>
      <p v-if="lineRulesVersion !== 2" class="err" role="alert">这是旧版历史规则，请点击上方“重新生成规则”以检查图号和单位。</p>
      <p class="sub">AI 分别生成图片与源表规则。可修改后预演，Python 根据规则找点并读取源表。</p>
      <div class="scatter-rules"><label>图片规则 JSON<textarea v-model="lineRules.image" rows="12" @input="lineResult = null; lineConfirmed = false" /></label><label>源表规则 JSON<textarea v-model="lineRules.source" rows="12" @input="lineResult = null; lineConfirmed = false" /></label></div>
      <button class="ghost" :disabled="busy || lineRulesVersion !== 2" @click="previewLine()">{{ lineBusy ? '预演中…' : '预演找点和源表' }}</button>
    </section>
    <section v-if="lineResult && chartType === 'line' && lineRulesVersion === 2" class="card line-result">
      <h3>折线图自动核验结果</h3>
      <p class="sub">Python 在所选子图中按颜色、形状和位置寻找标记；图像找点与源表数值分开处理。容差为 8% 相对误差与 0.05 近零下限，不随结果调整。结果不是独立盲测准确率。</p>
      <p><strong>{{ lineResult.metric?.name }}：{{ lineResult.metric?.display }}</strong></p>
      <p class="sub">{{ lineResult.metric?.note }}</p>
      <div v-if="lineResult.crop_preview_data_url && lineResult.crop_size" v-crop-wipe="lineResult" class="scatter-overlay line-overlay">
        <img :src="lineResult.crop_preview_data_url" alt="折线图裁剪及自动识别点" />
        <svg :viewBox="`0 0 ${lineResult.crop_size[0]} ${lineResult.crop_size[1]}`" preserveAspectRatio="none" aria-label="Python 自动找到的数据点">
          <g v-for="(point, i) in lineResult.markings" :key="i"><circle :cx="point.x" :cy="point.y" r="7" fill="none" stroke="#e11d48" stroke-width="2.5" /><text :x="point.x + 8" :y="point.y - 6" fill="#b91c1c" font-size="11">{{ point.shared ? `${point.series_count} 条线共用` : i + 1 }}</text></g>
        </svg>
      </div>
      <p class="sub">红圈标出 Python 找到的点。标注“共用”的系列使用同一图像位置；靠近坐标轴的点可能存在较大的相对误差。</p>
      <div v-if="lineResult.chart_rows?.some(row => row.shared_visible_point && row.status === 'review')" class="card">
        <strong>疑似共用起点，请确认</strong>
        <p class="sub">AI 判断线条可能汇聚，Python 找到同一处可见标记。确认后才会用该位置分别计算，结果仍按原容差比较。</p>
        <label v-for="row in lineResult.chart_rows.filter(r => r.shared_visible_point && r.status === 'review')" :key="row.series + ':' + row.category" style="display:block">
          <input v-model="lineSharedSelection" type="checkbox" :value="JSON.stringify([row.category, row.series])" />
          {{ row.category }}：{{ row.series }} 与 {{ row.shared_visible_point.series }} 共用此位置
        </label>
        <button class="ghost" :disabled="!lineSharedSelection.length || lineBusy" @click="previewLine(true)">确认所选共用点并重新比较</button>
      </div>
      <button v-if="!lineConfirmed" class="primary" @click="lineConfirmed = true; snapshotPanel()">确认预演并生成 CSV</button>
      <div v-if="lineConfirmed" class="candidate-actions"><button class="ghost" @click="downloadCsv(lineResult.chart_csv, 'line_chart_readings.csv')">下载图像读数 CSV</button><button class="ghost" @click="downloadCsv(lineResult.standard_csv, 'line_source_data.csv')">下载源表数据 CSV</button></div>
      <p class="sub">源表：{{ lineResult.source_rule?.sheet }}；{{ lineResult.source_rule?.reason }}</p>
      <div class="table-wrap"><table><thead><tr><th>横轴</th><th>系列</th><th>图像读数</th><th>源表均值</th><th>相对误差</th><th>结果</th><th>源表单元格</th></tr></thead><tbody>
        <tr v-for="(row, i) in lineResult.comparison" :key="i" :class="{ 'line-difference': row.comparison_status !== 'matched' }"><td>{{ row.category }}</td><td>{{ row.series }}</td><td>{{ fmt(row.chart_value) }}</td><td>{{ fmt(row.value) }}</td><td>{{ row.relative_error == null ? '—' : percent(row.relative_error) }}</td><td :title="row.comparison_reason">{{ row.comparison_status === 'matched' ? '一致' : (row.comparison_status === 'different' ? '超出容差' : '未能确定') }}<span v-if="lineResult.chart_rows?.some(r => r.category === row.category && r.series === row.series && r.shared_visible_point && r.status === 'recognized')">（共用点）</span></td><td>{{ row.source_sheet }} {{ row.source_cell }}</td></tr>
      </tbody></table></div>
      <details v-if="lineResult.rejected_image_proposals?.length">
        <summary>{{ lineResult.rejected_image_proposals.length }} 个未纳入比对的识图候选</summary>
        <p class="sub">程序没有确认这些候选的像素读数，源表也没有对应数据。</p>
        <ul><li v-for="row in lineResult.rejected_image_proposals" :key="`${row.series}:${row.category}`">{{ row.category }} · {{ row.series }} · {{ row.reason }}</li></ul>
      </details>
      <details><summary>查看识别规则</summary><pre class="line-rule">{{ JSON.stringify({ 图片规则: lineResult.image_rule, 源表规则: lineResult.source_rule }, null, 2) }}</pre></details>
    </section>

    <div v-if="scatterError && chartType === 'scatter'" class="err">{{ scatterError }}</div>
    <section v-if="scatterRules && chartType === 'scatter'" class="card">
      <h3>散点图识别规则</h3>
      <p class="sub">请检查模型给出的绘图区、刻度和源表列。像素坐标以所选裁剪图左上角为原点，可直接修改后比较。</p>
      <p class="sub">红框应覆盖绘图区，红线应落在对应刻度上。模型的坐标可能偏移，请先核对。</p>
      <div v-if="selectedChartRegion?.candidate?.preview_data_url && scatterCropSize && scatterImageRule.plot_box?.length === 4" v-crop-wipe="scatterRules.evidence" class="scatter-overlay">
        <img :src="selectedChartRegion.candidate.preview_data_url" alt="所选裁剪图及坐标预览" />
        <svg :viewBox="`0 0 ${scatterCropSize[0]} ${scatterCropSize[1]}`" preserveAspectRatio="none" aria-label="模型定位的绘图区与刻度">
          <rect :x="scatterImageRule.plot_box[0]" :y="scatterImageRule.plot_box[1]" :width="scatterImageRule.plot_box[2]-scatterImageRule.plot_box[0]" :height="scatterImageRule.plot_box[3]-scatterImageRule.plot_box[1]" fill="none" stroke="red" stroke-width="2" />
          <g v-for="(tick, i) in scatterImageRule.x_ticks || []" :key="`x${i}`"><line :x1="tick.pixel" :x2="tick.pixel" :y1="scatterImageRule.plot_box[3]-10" :y2="scatterImageRule.plot_box[3]+10" stroke="red" stroke-width="2" /><text :x="tick.pixel" :y="scatterImageRule.plot_box[3]-12" fill="red" font-size="12">{{ tick.value }}</text></g>
          <g v-for="(tick, i) in scatterImageRule.y_ticks || []" :key="`y${i}`"><line :x1="scatterImageRule.plot_box[0]-10" :x2="scatterImageRule.plot_box[0]+10" :y1="tick.pixel" :y2="tick.pixel" stroke="red" stroke-width="2" /><text :x="scatterImageRule.plot_box[0]+12" :y="tick.pixel" fill="red" font-size="12">{{ tick.value }}</text></g>
        </svg>
      </div>
      <div class="scatter-rules">
        <label>图片规则<textarea v-model="scatterRules.image" rows="12" /></label>
        <label>源表规则<textarea v-model="scatterRules.source" rows="12" /></label>
      </div>
      <button class="ghost" :disabled="busy || !workbookSelected" @click="compareScatter">{{ scatterBusy ? '比较中…' : '确认规则并比较' }}</button>
    </section>
    <section v-if="scatterResult && chartType === 'scatter'" class="card">
      <h3>散点图三尺寸比较</h3>
      <p>加权源表位置覆盖率 {{ percent(scatterResult.weighted.source_coverage) }} · 加权图表区域候选匹配率 {{ percent(scatterResult.weighted.region_match_rate) }}</p>
      <p class="sub">当前按绘图区内的前景色块提取，基准 6/4/2 按绘图区缩放为实际像素大小，按大、中、小框以 4:3:3 加权。位置候选表示坐标接近，密集色块分块不代表独立点，不能作为逐点准确率。</p>
      <div class="scatter-size-picker">
        <strong>选择方框大小：</strong>
        <button v-for="(run, index) in scatterResult.runs" :key="index" class="ghost" :aria-pressed="scatterTab === index" @click="scatterTab = index; scatterPage = 0; scatterRegionPage = 0">{{ run.box_size }} 像素{{ scatterTab === index ? '（当前）' : '' }}</button>
      </div>
      <div v-crop-wipe="scatterResult"><ScatterCoverageOverlay :image="selectedChartRegion?.candidate?.preview_data_url" :size="scatterResult.crop_size || scatterCropSize" :rule="scatterResult.image_rule" :run="scatterResult.runs[scatterTab]" :sources="scatterAllSourceRows" /></div>
      <button class="ghost" @click="downloadCsv(scatterResult.source_csv, 'scatter_source.csv')">下载源表 CSV</button>
      <div class="table-wrap"><table><thead><tr><th>最大边长</th><th>图表框数</th><th>无候选框</th><th>源表位置覆盖率</th><th>区域候选匹配率</th><th>操作</th></tr></thead>
        <tbody><tr v-for="(run, index) in scatterResult.runs" :key="index"><td>{{ run.box_size }} 像素</td><td>{{ run.region_count }}</td><td>{{ run.unmatched_region_count }}</td><td>{{ percent(run.source_coverage) }}</td><td>{{ percent(run.region_match_rate) }}</td><td><button class="ghost" @click="scatterTab = index; scatterPage = 0; scatterRegionPage = 0">查看</button> <button class="ghost" @click="downloadCsv(run.chart_csv, `chart_regions_${run.box_size}.csv`)">图表 CSV</button> <button class="ghost" @click="downloadCsv(run.source_comparison_csv, `source_compare_${run.box_size}.csv`)">源表对照 CSV</button></td></tr></tbody></table></div>
      <h3>源表逐行对照</h3>
      <label><input v-model="scatterOnlyIssues" type="checkbox" @change="scatterPage = 0" /> 只看无候选或不可比较的行</label>
      <div class="table-wrap"><table><thead><tr><th>名称</th><th>源横轴</th><th>源纵轴</th><th>来源</th><th>对应框编号</th><th>结果</th></tr></thead><tbody>
        <tr v-for="(row, index) in scatterSourceRows.slice(scatterPage * 100, (scatterPage + 1) * 100)" :key="index" :class="{ 'scatter-review': row.result !== '存在位置候选' }"><td>{{ row.name || '未知' }}</td><td>{{ row.x }}</td><td>{{ row.y }}</td><td>{{ row.sheet }} / {{ row.x_cell }}、{{ row.y_cell }}</td><td>{{ row.region_ids || '—' }}</td><td>{{ row.result }}</td></tr>
      </tbody></table></div>
      <div><button class="ghost" :disabled="scatterPage === 0" @click="scatterPage--">上一页</button> 第 {{ scatterPage + 1 }} 页，共 {{ scatterSourceRows.length }} 行 <button class="ghost" :disabled="(scatterPage + 1) * 100 >= scatterSourceRows.length" @click="scatterPage++">下一页</button></div>
      <p class="sub">以下是 {{ scatterResult.runs[scatterTab].box_size }} 像素区域；表格底色表示未找到源表位置候选，覆盖图中对应蓝框。</p>
      <div class="table-wrap"><table><thead><tr><th>框编号</th><th>颜色</th><th>横轴范围</th><th>纵轴范围</th><th>源表候选数</th><th>结果</th></tr></thead><tbody>
        <tr v-for="row in scatterResult.runs[scatterTab].region_rows.slice(scatterRegionPage * 100, (scatterRegionPage + 1) * 100)" :key="row.id" :class="{ 'scatter-review': !row.candidate_count }"><td>{{ row.id }}</td><td>{{ row.color }}</td><td>{{ row.xmin.toFixed(4) }} 至 {{ row.xmax.toFixed(4) }}</td><td>{{ row.ymin.toFixed(4) }} 至 {{ row.ymax.toFixed(4) }}</td><td>{{ row.candidate_count }}</td><td>{{ row.status }}</td></tr>
      </tbody></table></div>
      <div><button class="ghost" :disabled="scatterRegionPage === 0" @click="scatterRegionPage--">上一页</button> 第 {{ scatterRegionPage + 1 }} 页，共 {{ scatterResult.runs[scatterTab].region_rows.length }} 个框 <button class="ghost" :disabled="(scatterRegionPage + 1) * 100 >= scatterResult.runs[scatterTab].region_rows.length" @click="scatterRegionPage++">下一页</button></div>
    </section>
    <div v-if="error" class="err">{{ error }}</div>

    <template v-if="result">
      <section class="card bar-result">
        <header class="bar-heading">
          <div>
            <h2>柱状图核验结果</h2>
            <p v-if="result.provenance || result.chart" class="sub">
              {{ [result.provenance?.source_filename, result.provenance?.candidate_id, result.chart?.value_axis_title].filter(v => v && v !== '未知').join(' · ') }}
            </p>
          </div>
          <div class="candidate-actions" aria-label="导出柱状图结果">
            <button v-if="result.chart_csv" class="ghost" @click="downloadCsv(result.chart_csv, 'chart_readings.csv')">下载图读 CSV</button>
            <button v-if="result.standard_csv" class="ghost" @click="downloadCsv(result.standard_csv, 'standard_source.csv')">下载标准 CSV</button>
          </div>
        </header>
        <div v-if="result.status === 'image_only'" class="bar-metric">
          <span>源表核对</span>
          <strong>{{ source ? '当前读数尚未核对已附源表' : '本次未附源表' }}</strong>
          <p>{{ source ? source.name : '添加对应的 Excel 或 CSV 后，可查看逐柱源值和具体位置。' }}</p>
        </div>
        <div v-else-if="result.metric" class="bar-metric">
          <span>{{ result.metric.name }}</span>
          <strong>{{ result.metric.display }}</strong>
          <p>{{ result.metric.note }}</p>
        </div>
        <div v-if="canAttachBarSource" class="bar-attach">
          <input type="file" hidden ref="barSourceInput" accept=".xlsx,.xlsm,.csv" @change="attachBarSource(selectedInputFile($event))" />
          <input type="file" hidden ref="barOriginalInput" accept="image/*,.pdf" @change="bindBarOriginal(selectedInputFile($event))" />
          <template v-if="(!regionFile && !pendingBarOriginal) || replaceBarOriginal">
            <button type="button" class="ghost" :disabled="busy" @click="barOriginalInput?.click()">重新关联原图或 PDF</button>
            <span class="sub">请选择生成这份读数的原文件。</span>
          </template>
          <template v-else>
            <button v-if="source" type="button" class="ghost" :disabled="busy" @click="attachBarSource(source)">用已附源表核对</button>
            <button type="button" class="ghost" :disabled="busy" @click="barSourceInput?.click()">{{ result.status === 'image_only' ? '添加源表并核对' : '更换源表并核对' }}</button>
            <span class="sub" role="status">{{ pendingOperation === '自动核对源表' ? '正在自动匹配源表…' : (result.chart_snapshot ? '沿用本次图读数。' : '旧记录未保存图读快照，核对时会重新读取此子图。') }}</span>
          </template>
          <p v-if="barSourceError" role="alert" class="err">{{ barSourceError }}</p>
        </div>
        <p v-if="(result.standard_file?.name || result.attached_source_name) && result.status !== 'image_only'" class="sub">本次核对源表 · {{ result.standard_file?.name || result.attached_source_name }}</p>
        <aside v-if="scaleFinding" class="bar-scale-note" aria-label="量级差异的可能原因">
          <strong>量级差异的可能原因</strong>
          <p>{{ scaleFinding.groups }} 组按原值对照，{{ scaleEvidence(scaleFinding) }}。</p>
          <p><template v-if="scaleFinding.reference">对照组 {{ scaleFinding.reference.label }} 的源表均值为 1（{{ scaleFinding.reference.cell }}），源表可能以该组为基准做了归一化。</template>图与表采用不同单位或换算系数也可能产生这种差异，需查阅图注或原始计算记录确认。</p>
        </aside>
        <p v-if="result.status === 'awaiting_selection'" class="sub">这是旧版待选结果。重新读取当前柱状图即可自动匹配源表。</p>
        <p v-if="result.candidate" class="bar-source">
          <strong>{{ sourceStructureName(result.candidate) }}</strong>
          <span v-if="result.candidate.data_start_row && result.candidate.data_end_row"> · 数据行 {{ result.candidate.data_start_row }}–{{ result.candidate.data_end_row }}</span>
          <span v-if="result.selection_source"> · {{ result.selection_source }}</span>
          <span v-if="result.chart?.observation?.bar_statistic_evidence === 'scatter_mean_and_symmetric_caps' && result.candidate.headers?.value === 'Mean'"> · 图上散点与误差棒共同支持按均值列对照</span>
          <span v-if="result.candidate.mode === 'count_distinct'"> · 按 {{ result.candidate.headers?.value }} 去重计数{{ result.candidate.filter_col ? ' · ' + result.candidate.headers?.filter + ' = ' + result.candidate.filter_equals : '' }}</span>
          <span v-if="result.candidate.mode === 'response_percent'"> · 选项人数 ÷ 同题总人数 × 100%</span>
        </p>
        <figure v-if="barImagePanels.length" class="bar-figure">
          <figcaption>
            <strong>{{ result.chart?.observation?.bar_orientation === 'horizontal' ? '条形末端定位' : '柱顶定位' }}</strong>
            <label v-if="barMarks.length"><input v-model="showBarMarks" type="checkbox" /> 显示编号</label>
          </figcaption>
          <div class="bar-stage">
            <div class="bar-wipe-frame" :class="{ 'dense-bars': barMarks.length > 40 }"
              :style="{ '--bar-aspect': barImagePanels[0].aspect }">
              <div class="bar-wipe-labels">
                <span v-for="pane in barImagePanels" :key="pane.kind">{{ pane.label }}
                  <small v-if="pane.kind === 'original' && result.enhancement?.reader_input === 'original' && pane.src.startsWith('/api/chart-upload/bar-image/')">本次读图输入</small>
                </span>
              </div>
              <div ref="barImageGrid" :id="'bar-wipe-' + historyId" class="bar-canvas bar-wipe-canvas"
                :style="{ '--bar-split': barSplit + '%' }">
                <img v-for="(pane, index) in barImagePanels" :key="pane.kind + ':' + pane.src" :src="pane.src" :data-image-kind="pane.kind"
                  :class="{ 'bar-wipe-enhanced': index === 1 }" :alt="pane.kind === 'original' ? '子图原始裁剪图' : '识别输入图'"
                  draggable="false" @error="barImageFailed(pane)" @load="barImageLoaded(pane, $event.target)" />
                <button v-for="entry in (showBarMarks ? barMarks : [])" :key="entry.number" type="button"
                  class="bar-mark" :class="{ active: barDetail === entry.number, issue: entry.issue, 'category-only': entry.categoryOnly }"
                  :style="{ left: entry.point.x * 100 + '%', top: entry.point.y * 100 + '%' }"
                  :aria-label="'查看第 ' + entry.number + ' 项 ' + (entry.row.category || '') + ' ' + statusText(entry.status)"
                  :title="(entry.row.category || '') + ' · ' + statusText(entry.status)" @click="inspectBarMark(entry.number)">
                  <span>{{ entry.number }}{{ entry.categoryOnly ? '?' : '' }}</span>
                </button>
                <button v-if="barImagePanels.length === 2" type="button" role="separator" class="bar-split-handle"
                  aria-label="移动原图与增强图的分界线" aria-orientation="vertical" :aria-controls="'bar-wipe-' + historyId"
                  :aria-valuemin="splitMin" :aria-valuemax="splitMax" :aria-valuenow="barSplit"
                  :aria-valuetext="'左侧原图 ' + barSplit + '%，右侧增强图 ' + (100 - barSplit) + '%'"
                  title="拖动查看原图与增强图，双击回到中间"
                  @pointerdown="startBarSplit" @pointermove="moveBarSplit" @pointerup="endBarSplit"
                  @pointercancel="endBarSplit" @lostpointercapture="endBarSplit" @keydown="adjustBarSplit" @dblclick="setBarSplit(50)">
                  <span aria-hidden="true">↔</span>
                </button>
              </div>
            </div>
          </div>
          <p v-if="barMarks.length" class="sub">{{ hasComparison ? '点击编号查看读数与源表依据。' : '点击编号查看图读依据。' }}<template v-if="barMarks.some(entry => entry.categoryOnly)">带问号的编号标在该类别的零刻度，柱端在图上无法分辨。</template></p>
          <p v-else class="sub">当前显示的读数没有可标注的图上坐标。</p>
        </figure>
        <div v-if="barRows.length" class="bar-readings">
          <div class="bar-table-head">
            <h3>{{ hasComparison ? '逐柱对照' : '图像读数' }}</h3>
            <label><input v-model="barIssuesOnly" type="checkbox" /> 只看差异及待确认项（{{ barIssues.length }}）</label>
          </div>
          <p class="sub">选择表中编号可展开读取依据{{ hasComparison ? '和绝对误差' : '' }}。</p>
          <div ref="barTable" class="table-wrap"><table class="bar-table">
            <thead><tr><th scope="col">编号</th><th scope="col">类别 / 系列</th><th scope="col">图读值</th>
              <th v-if="hasComparison" scope="col">源表值</th><th v-if="hasComparison" scope="col">相对误差</th>
              <th scope="col">结果</th><th v-if="hasComparison" scope="col">源表位置</th>
            </tr></thead>
            <tbody>
              <template v-for="{ row, number, status } in visibleBarRows" :key="number">
                <tr :class="[status, { 'bar-selected': barDetail === number }]">
                  <td><button class="bar-row-number" type="button" :data-bar-number="number" :aria-expanded="barDetail === number"
                    :aria-label="`第 ${number} 项读数明细`" @click="barDetail = barDetail === number ? null : number">{{ number }}</button></td>
                  <td class="bar-label">{{ row.category || '—' }}<small v-if="(row.chart_series || row.series) && (row.chart_series || row.series) !== '单系列'">{{ row.chart_series || row.series }}</small></td>
                  <td class="mono">{{ barValue(row.chart_value) }} <small v-if="row.chart_value != null">{{ row.chart_unit || row.image_unit || (!hasComparison ? row.unit : '') }}</small><small v-if="row.tick_extrapolated"> 刻度外推</small></td>
                  <td v-if="hasComparison" class="mono">
                    <template v-if="row.source_observations?.length"><strong v-if="row.source_treatment_mean != null">原表组均值 {{ fmt(row.source_treatment_mean) }}</strong><div v-for="a in row.source_observations" :key="sourceLocation(a)">{{ fmt(a.value) }}</div></template>
                    <template v-else-if="row.source_options?.length"><div v-for="a in row.source_options" :key="sourceLocation(a)">{{ barValue(a.value) }} {{ a.unit }}</div></template>
                    <template v-else-if="row.source_alternatives?.length"><div v-for="a in row.source_alternatives" :key="a.statistic">{{ a.statistic === 'mean' ? '均值' : '中位数' }} {{ barValue(a.value) }}</div></template>
                    <template v-else-if="status === 'unmatched_chart'">—</template>
                    <template v-else>{{ barValue(row.numeric_value ?? row.value ?? row.source_value) }} <small v-if="(row.numeric_value ?? row.value ?? row.source_value) != null">{{ row.unit }}</small></template>
                  </td>
                  <td v-if="hasComparison" class="mono">{{ row.relative_error == null ? '—' : percent(row.relative_error) }}</td>
                  <td><strong class="bar-status" :class="status">{{ barResultLabel(row, status) }}</strong></td>
                  <td v-if="hasComparison" class="bar-cell">
                    <template v-if="row.source_observations?.length"><div v-for="a in row.source_observations" :key="sourceLocation(a)">{{ sourceLocation(a) }}</div></template>
                    <template v-else-if="row.source_options?.length"><div v-for="a in row.source_options" :key="sourceLocation(a)">{{ a.dataset ? a.dataset + ' · ' : '' }}{{ sourceLocation(a) }}</div></template>
                    <template v-else-if="row.source_alternatives?.length"><div v-for="a in row.source_alternatives" :key="a.statistic">{{ sourceLocation(a) }}</div></template>
                    <div v-else-if="row.source_rows?.length || result.candidate?.mode === 'gene_histogram'" class="count-addresses" tabindex="0" aria-label="参与计数的单元格">{{ sourceLocation(row) }}</div>
                    <template v-else>{{ sourceLocation(row) }}</template>
                  </td>
                </tr>
                <tr v-if="barDetail === number" class="bar-detail"><td :colspan="hasComparison ? 7 : 4">
                  <dl>
                    <div v-if="row.chart_id"><dt>图表</dt><dd>{{ row.chart_id }}</dd></div>
                    <div v-if="row.chart_category && row.chart_category !== row.category"><dt>图上类别</dt><dd>{{ row.chart_category }}</dd></div>
                    <div><dt>读图状态</dt><dd>{{ statusText(hasComparison ? chartReadStatus(row) : row.status) }}</dd></div>
                    <div><dt>读取方式</dt><dd>{{ row.tick_extrapolated ? '按同一线性轴的已标注刻度外推' : readingMethodText(row.chart_value_source || row.value_source) }}</dd></div>
                    <div><dt>置信度</dt><dd>{{ row.confidence_level || confidenceText(row.chart_confidence ?? row.confidence) }}</dd></div>
                    <div v-if="hasComparison"><dt>绝对误差</dt><dd>{{ fmt(row.absolute_error) }}</dd></div>
                    <div class="wide"><dt>位置 / 轴刻度</dt><dd>{{ geometryText(row.chart_position ?? row.position, row.chart_axis ?? row.axis) }}</dd></div>
                    <div class="wide"><dt>说明</dt><dd>{{ comparisonReason(row) }}</dd></div>
                  </dl>
                </td></tr>
              </template>
            </tbody>
          </table></div>
          <p v-if="!visibleBarRows.length" class="sub" role="status">当前结果没有异常行。</p>
        </div>
      </section>
      <details v-if="result.candidate" class="card bar-extra">
        <summary>源表提取规则与标准数据</summary>
        <section class="card candidate-summary">
          <strong v-if="result.candidate.groups">{{ sourceStructureName(result.candidate) }} · {{ result.candidate.groups.length }} 组重复观测</strong>
          <strong v-else-if="result.candidate.mode === 'stated_counts'">{{ result.candidate.sheet }}!{{ result.candidate.cell }}</strong>
          <strong v-else>当前结构：{{ sourceStructureName(result.candidate) }} · 数据行 {{ result.candidate.data_start_row }}–{{ result.candidate.data_end_row }}</strong>
          <span v-if="result.candidate.mode === 'count_distinct'">{{ result.selection_source }} · 按 {{ result.candidate.headers.category }} 拆分类别，按 {{ result.candidate.headers.value }} 去重计数 · {{ result.candidate.filter_col ? result.candidate.headers.filter + ' = ' + result.candidate.filter_equals : '全部记录' }}</span>
          <span v-else-if="result.candidate.mode === 'stated_counts'">按源表说明中明确写出的类别和计数逐项取数</span>
          <span v-else-if="!result.candidate.groups">表头第 {{ result.candidate.header_row }} 行；类别列 {{ candidateColumn(result.candidate, 'category_col') }}，系列列 {{ result.candidate.series_col ? candidateColumn(result.candidate, 'series_col') : (result.candidate.value_cols?.length ? '数值列标题' : '未单列') }}，数值列 {{ candidateValueColumns(result.candidate) }}；{{ result.selection_source }}</span>
          <span>单位：图 {{ result.chart?.image_unit || '未识别' }} / 表 {{ result.candidate.unit || '未标注' }}</span>
        </section>

        <section class="card">
          <h2>标准数据（Python 从原始文件提取）</h2>
          <div class="table-wrap"><table>
            <thead><tr><th>类别</th><th>系列</th><th>标准值</th><th>单位</th><th>来源文件 / 位置</th><th>状态</th><th>原因</th></tr></thead>
            <tbody><tr v-for="(r, i) in result.standard_rows" :key="i" :class="r.status">
              <td>{{ r.category || '—' }}</td><td>{{ r.series || '—' }}</td><td class="mono">{{ fmt(r.numeric_value ?? r.value) }}</td><td>{{ r.unit || '—' }}</td>
              <td class="mono">{{ sourceLocation(r) }}</td><td>{{ statusText(r.status) }}</td><td class="reason">{{ r.reason || '—' }}</td>
            </tr></tbody>
          </table></div>
        </section>

      </details>
      <details v-if="result.diagnostics?.group_swap && result.diagnostics?.axis_truncation" class="card bar-extra">
        <summary>系列与纵轴诊断</summary>
        <ChartDiagnostics :result="result" />
      </details>
      <details v-if="result.chart || result.provenance || result.image_asset" class="card bar-extra">
        <summary>子图来源与裁剪记录</summary>
        <figure v-if="originalImageUrl" class="bar-figure">
          <figcaption>上传原图{{ cropOutline ? ' · 蓝框为本次裁剪范围' : '' }}</figcaption>
          <div class="bar-stage"><div class="bar-canvas">
            <img :src="originalImageUrl" alt="上传原图及所选子图范围" loading="lazy" />
            <span v-if="cropOutline" class="bar-crop-outline" :style="cropOutline"></span>
          </div></div>
        </figure>
      <section v-if="result.chart" class="card candidate-summary">
        <strong>图表标题：{{ result.chart.chart_title || '未知' }}</strong>
        <span>图表类型：{{ result.chart.chart_types?.join(' + ') || '未知' }} · 图例系列：{{ result.chart.chart_series?.join('、') || '未知' }} · 图表单位：{{ result.chart.image_unit || '未识别' }}</span>
      </section>
      <section v-if="result.provenance" class="card candidate-summary">
        <strong>子图来源：{{ result.provenance.source_filename }} · {{ result.provenance.candidate_id }}</strong>
        <span v-if="result.provenance.pdf_page">PDF 第 {{ result.provenance.pdf_page }} 页</span>
        <span v-if="result.provenance.original_box">原图归一化坐标 [x0, y0, x1, y1]：{{ result.provenance.original_box.join(', ') }}</span>
        <span v-if="result.chart_crop?.crop_pixel_box">候选像素框 {{ result.provenance.original_pixel_box?.join(', ') || '—' }} · 留边裁剪框 {{ result.chart_crop.crop_pixel_box.join(', ') }} · {{ result.chart_crop.width }}×{{ result.chart_crop.height }} PNG</span>
        <small v-if="result.chart_crop?.note">{{ result.chart_crop.note }}</small>
        <small v-if="result.chart_crop?.margin_clamped">留白超出原图边界，已安全夹紧；夹紧仅说明未能增加边缘留白，不单独触发待确认。</small>
        <small v-if="result.provenance.review_required">待确认：{{ result.provenance.review_flags?.join('、') }}</small>
        <small>读图输入：{{ result.enhancement?.reader_input === 'enhanced' ? '算法增强裁剪图' : '原始裁剪图' }} · {{ result.chart_crop?.reader_input_size?.join(' × ') }}</small>
        <small v-if="result.enhancement?.steps?.length">增强步骤：{{ result.enhancement.steps.map((step) => step.name).join(' → ') }}</small>
        <small v-if="result.enhancement?.fallback_reason">增强未应用：{{ result.enhancement.fallback_reason }}；原始裁剪仍作为读图输入。</small>
        <small v-if="result.provenance.crop_artifact">原始子图和预览已保存。</small>
         <button v-if="result.provenance.crop_artifact?.crop_absolute_path" class="ghost path-copy" @click="copyCropAbsolutePath(result.provenance.crop_artifact.crop_absolute_path, `result:${result.provenance.candidate_id}`)">{{ cropPathCopyState[`result:${result.provenance.candidate_id}`]?.copied ? '已复制' : '复制原始子图绝对路径' }}</button>
         <small v-if="cropPathCopyState[`result:${result.provenance.candidate_id}`]?.message" role="status">{{ cropPathCopyState[`result:${result.provenance.candidate_id}`].message }}</small>
      </section>
      <section v-if="result.image_asset" class="card asset-card">
        <strong>原图已保存：{{ result.image_asset.safe_filename }}</strong>
        <span>{{ result.image_asset.width }}×{{ result.image_asset.height }} · {{ result.image_asset.byte_size }} bytes</span>
        <code :title="result.image_asset.sha256">SHA-256 {{ result.image_asset.sha256?.slice(0, 12) }}</code>
      </section>
      </details>
      <details class="card bar-extra json-preview">
        <summary>读图与源表规则 JSON</summary>
        <div class="json-columns">
          <div v-for="panel in intermediatePanels" :key="panel.filename">
            <h3>{{ panel.title }}</h3>
            <template v-if="panel.value != null">
              <p v-if="panel.pending" class="sub">以下为待选择的候选规则。</p>
              <button class="ghost" @click="copyIntermediate(panel)">复制</button>
              <button class="ghost" @click="downloadJson(panel.value, panel.filename)">下载</button>
              <pre tabindex="0" :aria-label="panel.title">{{ JSON.stringify(panel.value, null, 2) }}</pre>
            </template>
            <p v-else class="sub">{{ result.status === 'image_only' ? '本次仅读取图片，未上传源表。' : '本次未生成可验证的源表规则。' }}</p>
          </div>
        </div>
        <small role="status">{{ jsonCopyMessage }}</small>
      </details>
    </template>
  </div>
</template>

<style scoped>
.json-columns { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.json-preview pre { max-height: 20rem; overflow: auto; padding: 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--surface-2); color: var(--text-2); font: 12px/1.5 var(--mono); }
.json-preview summary { cursor: pointer; color: var(--primary); }
@media (max-width: 700px) { .json-columns { grid-template-columns: minmax(0, 1fr); } }
.upload-page { box-sizing: border-box; max-width: 1240px; width: 100%; min-width: 0; margin: 0 auto; padding: 24px 24px 40px; overflow-x: hidden; overflow-y: auto; }
.upload-page.embedded { flex: none; overflow: visible; }
.upload-page *, .upload-page *::before, .upload-page *::after { box-sizing: border-box; }
.head { display: flex; gap: 16px; align-items: center; margin-bottom: 14px; }
.head h1 { font-size: 20px; margin: 0 0 4px; }
.head p { font-size: 12px; color: var(--muted); margin: 0; }
.back { display: flex; align-items: center; gap: 4px; border: 1px solid var(--border); background: var(--surface); border-radius: 7px; padding: 6px 10px; font-size: 12px; cursor: pointer; color: var(--text-2); white-space: nowrap; }
.notice { min-width: 0; overflow-wrap: anywhere; background: var(--nosrc-soft); border: 1px solid var(--nosrc-line); border-radius: 8px; padding: 9px 12px; font-size: 11.5px; color: var(--nosrc); line-height: 1.6; margin-bottom: 12px; }
.process-details { margin-top: 5px; color: var(--text-2); }
.process-details summary { cursor: pointer; font-weight: 600; }
.process-details p { margin-top: 5px; color: var(--muted); }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-lg); padding: 14px 16px; margin-bottom: 12px; box-shadow: var(--shadow-sm); }
.card h2 { margin: 0 0 10px; font-size: 14px; }
.form { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; min-width: 0; }
.form label { flex: 1 1 240px; min-width: 0; font-size: 12px; display: flex; flex-direction: column; gap: 4px; color: var(--muted); }
.form input { max-width: 100%; min-width: 0; font-size: 11px; }
.provider,.file { min-width: 0; max-width: 100%; font-size: 11px; color: var(--faint); overflow-wrap: anywhere; }
button.primary,.ghost { border-radius: 7px; padding: 8px 14px; font-size: 12px; cursor: pointer; }
button.primary { border: none; background: var(--primary); color: #fff; }
button.primary:disabled,.ghost:disabled { opacity: .6; cursor: wait; }
button.ghost { border: 1px solid var(--border); background: var(--surface); color: var(--text-2); }
.err { color: var(--fail); background: var(--fail-soft); border: 1px solid var(--fail-line); padding: 8px 12px; border-radius: 8px; font-size: 12px; margin-bottom: 12px; }
.bar-result { display: grid; gap: 16px; }
.bar-attach { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; }
.bar-attach .err { flex-basis: 100%; margin: 0; }
.bar-heading, .bar-table-head, .bar-figure figcaption { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px; }
.bar-heading h2 { margin: 0; font-size: 18px; }
.bar-heading .sub { margin: 3px 0 0; }
.bar-metric { padding: 12px 15px; border-left: 3px solid var(--primary); background: var(--primary-soft); border-radius: 4px; }
.bar-metric span { display: block; font-size: 12px; color: var(--text-2); }
.bar-metric strong { display: block; font-size: 22px; color: var(--primary-strong); }
.bar-scale-note { margin: 10px 0; padding: 10px 14px; border-left: 3px solid #b77a26; background: #fbf6eb; }
.bar-scale-note p { margin: 4px 0 0; font-size: 13px; line-height: 1.55; }
.bar-metric p, .bar-source { margin: 4px 0 0; font-size: 12px; line-height: 1.5; color: var(--text-2); }
.bar-figure { margin: 0; }
.bar-figure .sub { margin: 5px 0 0; }
.bar-stage { margin-top: 7px; padding: 12px; text-align: center; background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px; }
.bar-canvas { display: inline-block; position: relative; max-width: 100%; vertical-align: middle; }
.bar-canvas img { display: block; max-width: 100%; max-height: 460px; width: auto; height: auto; }
.bar-wipe-frame { --bar-max-height: 550px; width: min(100%, calc(var(--bar-aspect, 2) * var(--bar-max-height))); margin: 0 auto; }
.bar-wipe-frame.dense-bars { --bar-max-height: 1450px; }
.bar-wipe-labels { display: flex; justify-content: space-between; gap: 8px; margin-bottom: 6px; text-align: start; font-size: 12px; font-weight: 600; color: var(--text-2); }
.bar-wipe-labels small { margin-inline-start: 6px; font-size: 11px; font-weight: 400; color: var(--muted); }
.bar-wipe-canvas { display: block; width: 100%; isolation: isolate; }
.bar-wipe-canvas img { display: block; width: 100%; height: auto; max-height: none; pointer-events: none; user-select: none; }
.bar-wipe-canvas img.bar-wipe-enhanced { position: absolute; inset: 0; width: 100%; height: 100%; clip-path: inset(0 0 0 var(--bar-split)); }
.bar-wipe-canvas .bar-mark { z-index: 2; }
.bar-split-handle { position: absolute; z-index: 1; top: 0; bottom: 0; left: var(--bar-split); transform: translateX(-50%); display: grid; place-items: center; width: 24px; padding: 0; border: 0; background: transparent; color: var(--primary); cursor: ew-resize; touch-action: none; user-select: none; }
.bar-split-handle::before { content: ''; position: absolute; inset: 0 auto; width: 2px; background: currentColor; box-shadow: 0 0 0 1px rgb(255 255 255 / 70%); }
.bar-split-handle span { position: relative; display: grid; place-items: center; width: 24px; height: 30px; border: 1px solid currentColor; border-radius: 6px; background: var(--surface); font-size: 14px; }
.bar-split-handle:focus-visible span { outline: 2px solid currentColor; outline-offset: 2px; }
.bar-crop-outline { position: absolute; border: 2px solid var(--primary); }
.bar-mark { position: absolute; transform: translate(-50%, -50%); width: 20px; height: 20px; padding: 0; background: transparent; border: 0; color: var(--primary-strong); cursor: pointer; }
.bar-mark::before { content: ''; display: block; width: 10px; height: 10px; margin: auto; border: 2px solid currentColor; border-radius: 50%; box-shadow: 0 0 0 1px white; }
.bar-mark span { position: absolute; bottom: 68%; left: 65%; padding: 0 2px; border-radius: 3px; font: 600 10px/1.2 var(--mono); color: white; background: var(--primary-strong); }
.bar-mark.issue { color: #984d00; }
.dense-bars .bar-mark { width: 10px; height: 10px; }
.bar-canvas.dense-bars img { max-height: 1450px; }
.dense-bars .bar-mark::before { width: 5px; height: 5px; border-width: 1px; }
.dense-bars .bar-mark:not(:hover):not(:focus-visible):not(.active):not(:first-of-type):not(:nth-of-type(5n)) span { visibility: hidden; }
.dense-bars .bar-mark:hover, .dense-bars .bar-mark:focus-visible { z-index: 3; }
.bar-mark.category-only::before { border-style: dashed; }
.bar-mark.issue span { background: #984d00; }
.bar-mark.active, .bar-mark:focus-visible { z-index: 1; outline: 2px solid currentColor; border-radius: 50%; }
.bar-readings { min-width: 0; }
.bar-table-head h3 { margin: 0; font-size: 15px; }
.bar-table-head, .bar-figure figcaption { font-size: 13px; }
.bar-table-head { margin-bottom: 7px; }
.bar-table-head label, .bar-figure label { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; color: var(--text-2); cursor: pointer; }
.bar-label, .bar-cell { white-space: normal; overflow-wrap: anywhere; }
.count-addresses { min-width: 10em; max-width: 23em; max-height: 4.5em; overflow-y: auto; line-height: 1.5; }
.bar-label { min-width: 7rem; }
.bar-label small { display: block; }
.bar-row-number { min-width: 28px; padding: 4px 6px; font: 600 12px var(--mono); border: 1px solid var(--border-strong); color: var(--primary); background: var(--surface); border-radius: 5px; cursor: pointer; }
.bar-selected .bar-row-number { background: var(--primary); color: white; }
.bar-status.matched, .bar-status.recognized { color: var(--pass); }
.bar-status.different { color: var(--fail); }
.bar-detail td { white-space: normal; background: var(--surface-2); }
.bar-detail dl { display: flex; flex-wrap: wrap; gap: 6px 22px; margin: 5px; }
.bar-detail dl div { display: flex; gap: 6px; }
.bar-detail .wide { flex-basis: 100%; }
.bar-detail dt { flex: none; color: var(--muted); }
.bar-detail dd { margin: 0; overflow-wrap: anywhere; }
.bar-extra summary { cursor: pointer; color: var(--text-2); font-size: 13px; font-weight: 600; }
.bar-extra[open] > summary { margin-bottom: 12px; }
.bar-extra > .card { padding: 8px 0; margin: 0; border: 0; box-shadow: none; }
.candidate { border-top: 1px solid var(--border); padding: 14px 0; }
.scatter-rules { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; margin: 12px 0; }
.scatter-rules label { display: grid; gap: 6px; }
.scatter-rules textarea { width: 100%; font-family: monospace; padding: 8px; border: 1px solid var(--border); border-radius: 6px; }
.scatter-overlay { position: relative; max-width: 850px; margin: 12px 0; }
.scatter-size-picker { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin: 10px 0; }
.scatter-size-picker button[aria-pressed="true"] { border-color: var(--primary); color: var(--primary); }
.scatter-overlay img { display: block; width: 100%; }
.scatter-overlay svg { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; }
.scatter-review { background: #ffe3e3; color: #a40000; }
.candidate-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
.candidate p,.sub,small { color: var(--muted); font-size: 11px; line-height: 1.5; }
.candidate-summary { display: flex; flex-direction: column; gap: 5px; font-size: 11px; color: var(--muted); }
.general-source-current { margin: 6px 0 10px; padding: 8px 10px; border-left: 3px solid var(--primary); border-radius: 4px; background: var(--surface-2); color: var(--text-2); font-size: 11px; line-height: 1.5; }
.general-row-selection { margin: 12px 0; padding: 12px; border: 1px solid var(--border); border-radius: 8px; }
.general-row-selection label { display: block; margin: 6px 0; }
.general-comparison { margin-top: 18px; padding-top: 12px; border-top: 1px solid var(--border); }
.general-score { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px 16px; padding: 12px; margin: 12px 0; background: var(--surface-2); border-radius: 8px; }
.general-score strong { font-size: 24px; color: var(--primary); }
.general-score small { flex-basis: 100%; }
.general-ok { color: #168047; font-weight: 600; }
.general-review { color: #bd3c2c; font-weight: 600; }
.pie-flow h4 { margin: 16px 0 6px; font-size: 13px; }
.pie-tolerance { max-width: 260px; font-size: 12px; color: var(--muted); display: flex; flex-direction: column; gap: 4px; margin: 10px 0; }
.pie-legend { display: flex; flex-wrap: wrap; gap: 14px; list-style: none; padding: 0; margin: 10px 0; font-size: 12px; color: var(--text-2); }
.pie-legend li { display: flex; align-items: center; gap: 6px; }
.pie-dot { width: 12px; height: 12px; border-radius: 3px; display: inline-block; }
.geom-hint { color: #ea580c; }
.region-form { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; min-width: 0; }
.region-form > label { min-width: 0; max-width: 100%; }
.region-form input { max-width: 100%; min-width: 0; }
.region-copy { flex: 1 1 100%; min-width: 0; }
.region-copy h2,.region-page h3 { margin: 0 0 4px; font-size: 13px; }
.region-copy p,.region-results > .sub { margin: 0 0 8px; }
.region-page { border-top: 1px solid var(--border); padding: 12px 0; }
.match-list { display:flex; flex-direction:column; gap:8px; margin-top:10px; }
.match-item { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:8px; background:white; border-radius:7px; font-size:12px; }
.line-result { display: flex; flex-direction: column; gap: 12px; }
.line-result .line-overlay { max-width: 720px; }
.line-difference { background: #fff1f0; color: #aa2821; }
.line-rule { overflow: auto; max-height: 300px; white-space: pre-wrap; font-size: 12px; }
.region-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 10px; }
.region-candidate { display: flex; flex-direction: column; gap: 6px; padding: 9px; border: 1px solid var(--border); border-radius: 8px; font-size: 11px; color: var(--muted); min-width: 0; }
.region-candidate.selected { border: 2px solid var(--primary); background: var(--surface-2); box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 16%, transparent); }
.region-candidate.selected strong,.selected-note { color: var(--primary); }
.read-region,.path-copy { align-self: flex-start; }
.path-copy { font-size: 10px; padding: 5px 9px; }
.whole-warning { color: var(--fail); font-weight: 600; }
.region-candidate img { width: 100%; max-height: 260px; object-fit: contain; background: #fff; border: 1px solid var(--border); }
.enhancement-preview-pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; width: 100%; margin-top: 6px; }
.enhancement-preview-pair figure { margin: 0; min-width: 0; display: flex; flex-direction: column; gap: 4px; }
.enhancement-preview-pair img { width: 100%; max-height: 300px; object-fit: contain; background: #fff; border: 1px solid var(--border); }
.enhancement-preview-pair figcaption { color: var(--muted); font-size: 10px; line-height: 1.4; }
.crop-result-preview { display: block; max-width: min(100%, 720px); max-height: 480px; object-fit: contain; background: #fff; border: 1px solid var(--border); margin-top: 8px; }
.region-candidate code { overflow-wrap: anywhere; font-size: 10px; }
.region-candidate small { overflow-wrap: anywhere; }
.table-wrap { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 11.5px; }
th,td { border-bottom: 1px solid var(--border); padding: 7px 8px; text-align: left; white-space: nowrap; }
th { color: var(--muted); font-weight: 600; background: var(--surface-2); }
tr.review,tr.not_read,tr.unmatched_chart { background: var(--nosrc-soft); }
tr.different { background: var(--fail-soft); }
.mono { font-family: var(--mono); }
.reason { white-space: normal; min-width: 220px; color: var(--muted); }
@media(max-width:700px) {
  .bar-stage { padding: 6px; }
  .upload-page { padding:16px 12px 30px; }
  .head { align-items:flex-start; }
  .head p { line-height:1.5; }
  .form { align-items:stretch; }
  .form label,.form > button,.form > .provider,.form > .file { flex-basis:100%; }
  .region-form { align-items:stretch; }
  .region-form > label,.region-form > button,.region-form > .file { flex-basis:100%; }
  .region-grid { grid-template-columns:minmax(0,1fr); }
  .enhancement-preview-pair { grid-template-columns:minmax(0,1fr); }
  .candidate-head { align-items:flex-start; flex-direction:column; }
}
.candidate-layout { display: grid; grid-template-columns: minmax(190px, 260px) minmax(0, 1fr); gap: 20px; margin-top: 18px; align-items: start; }
.candidate-sidebar { display: flex; flex-direction: column; gap: 8px; max-height: 660px; overflow: auto; padding-right: 4px; }
.candidate-sidebar h3 { margin: 0 0 4px; font-size: 14px; }
.candidate-choice { display: flex; align-items: center; text-align: left; gap: 10px; width: 100%; padding: 8px; background: white; border: 1px solid var(--border); border-radius: 9px; color: var(--text); cursor: pointer; }
.candidate-choice.selected { border-color: var(--primary); background: var(--surface-2); box-shadow: 0 0 0 1px var(--primary); }
.candidate-choice img { width: 72px; height: 62px; object-fit: contain; border: 1px solid var(--border); background: white; flex: none; }
.candidate-choice span { min-width: 0; display: flex; flex-direction: column; gap: 4px; overflow-wrap: anywhere; }
.candidate-choice small { color: var(--muted); }
.candidate-detail { min-width: 0; display: flex; flex-direction: column; gap: 14px; }
.recommendation { background: #eef5ff; border: 1px solid #d0e0fa; border-radius: 10px; padding: 13px 15px; color: #244a81; }
.recommendation-refresh { display: inline-flex; align-items: center; justify-content: center; width: 32px; height: 32px; margin-left: 6px; padding: 0; vertical-align: middle; border: 0; border-radius: 50%; background: transparent; color: currentColor; opacity: .55; cursor: pointer; transition: opacity .2s; }
.recommendation-refresh:hover, .recommendation-refresh:focus-visible { opacity: 1; }
.recommendation-refresh:focus-visible { outline: 2px solid currentColor; outline-offset: 2px; }
.recommendation-refresh:disabled { cursor: default; opacity: .35; }
.recommendation-refresh.is-loading :deep(svg) { animation: recommendation-spin 1s linear infinite; }
@keyframes recommendation-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .recommendation-refresh.is-loading :deep(svg) { animation: none; } }
.recommendation p { margin: 6px 0 0; line-height: 1.5; overflow-wrap: anywhere; }
.detail-head h3 { margin: 0 0 4px; }
.detail-preview { display: flex; justify-content: center; background: #f8fafc; border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
.detail-preview img { max-width: 100%; max-height: 360px; object-fit: contain; }
.chart-type { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; font-weight: 600; }
.chart-type select { min-width: 180px; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; background: white; color: var(--text); }
.start-view { align-self: flex-start; min-width: 140px; }
.candidate-more summary { cursor: pointer; color: var(--primary); }
.candidate-actions { display: flex; flex-wrap: wrap; gap: 8px; }
@media(max-width:700px) { .candidate-layout { grid-template-columns: minmax(0, 1fr); } .candidate-sidebar { max-height: 280px; overflow-y: auto; } }
</style>
