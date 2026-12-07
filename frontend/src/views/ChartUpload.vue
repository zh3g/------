<script setup>
import { computed, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import ScatterCoverageOverlay from './ScatterCoverageOverlay.vue'
import { providers, loadProviders } from '../store'
import { continueSingleImageCandidate } from './chartUploadRegionFlow.js'
import { historyFile, saveHistoryRecord } from '../historyStore.js'

const props = defineProps({ initialFiles: { type: Object, default: null }, historyRecord: { type: Object, default: null }, embedded: { type: Boolean, default: false } })
const emit = defineEmits(['exit', 'consumed', 'history-updated', 'running-change'])
let runController = null
let historyWrites = Promise.resolve()
const panelCache = ref({})

function snapshotPanel() {
  if (!selectedRegion.value) return
  panelCache.value = { ...panelCache.value, [selectedRegion.value]: {
    result: result.value, scatterRules: scatterRules.value, scatterResult: scatterResult.value,
    scatterCropSize: scatterCropSize.value, scatterTab: scatterTab.value, scatterOnlyIssues: scatterOnlyIssues.value,
    lineResult: lineResult.value, lineSheet: lineSheet.value, chartType: chartType.value,
  } }
}

function restorePanel(key) {
  const saved = panelCache.value[key] || {}
  result.value = saved.result || null
  scatterRules.value = saved.scatterRules || null
  scatterResult.value = saved.scatterResult || null
  scatterCropSize.value = saved.scatterCropSize || null
  scatterTab.value = saved.scatterTab || 0
  scatterOnlyIssues.value = Boolean(saved.scatterOnlyIssues)
  lineResult.value = saved.lineResult || null
  lineSheet.value = saved.lineSheet || ''
  chartType.value = saved.chartType || (saved.lineResult ? 'line' : 'scatter')
  lineError.value = ''
  scatterPage.value = 0
  scatterError.value = ''
}

function stopRun() {
  if (runController) runController.abort()
}
defineExpose({ stopRun })
const historyId = ref(props.historyRecord?.id || `image-${globalThis.crypto?.randomUUID?.() || Date.now().toString(36)}`)
const interruptedRequest = ref(false)
const recoveryNotice = ref('')
const pendingOperation = ref('')

function persistHistory() {
  if (!image.value) return Promise.resolve()
  try { sessionStorage.setItem('chartaudit.activeImage', historyId.value) } catch { /* storage unavailable */ }
  const record = {
    id: historyId.value, type: 'image', title: image.value.name || '图表图片',
    stage: result.value ? 'result' : regionResult.value ? (selectedChartRegion.value ? 'selected' : 'candidates') : 'uploaded',
    imageName: image.value.name, imageType: image.value.type, imageBlob: image.value,
    sourceName: source.value?.name || '', sourceType: source.value?.type || '', sourceBlob: source.value || null,
    regionResult: regionResult.value ? JSON.parse(JSON.stringify(regionResult.value)) : null, selectedRegion: selectedRegion.value,
    selectedChartRegion: selectedChartRegion.value ? JSON.parse(JSON.stringify(selectedChartRegion.value)) : null, result: result.value ? JSON.parse(JSON.stringify(result.value)) : null,
    panelCache: JSON.parse(JSON.stringify(panelCache.value)),
    pendingOperation: pendingOperation.value, error: error.value || regionError.value || '',
  }
  // Serialize writes: opening IndexedDB connections can otherwise reorder snapshots.
  historyWrites = historyWrites.then(() => saveHistoryRecord(record)).then(() => {
    if (recoveryNotice.value.startsWith('历史记录保存失败：')) recoveryNotice.value = ''
    emit('history-updated')
  }).catch((e) => {
    recoveryNotice.value = `历史记录保存失败：${e.message || '浏览器存储不可用'}`
  })
  return historyWrites
}


const image = ref(null)
const source = ref(null)
const result = ref(null)
const error = ref('')
const loading = ref(false)
const regionFile = ref(null)
const imageInput = ref(null)
const regionResult = ref(null)
const regionError = ref('')
const regionLoading = ref(false)
const selectedRegion = ref(null)
const selectedChartRegion = ref(null)
const chartType = ref('scatter')
const lineResult = ref(null)
const lineBusy = ref(false)
const lineError = ref('')
const lineSheet = ref('')
const lineSheets = ref([])
const lineSheetError = ref('')
let lineRequestId = 0
let sheetRequestId = 0
const cropPathCopyState = ref({})
const scatterRules = ref(null)
const scatterResult = ref(null)
const scatterBusy = ref(false)
let scatterRequestId = 0
const scatterError = ref('')
const scatterTab = ref(0)
const scatterCropSize = ref(null)
const scatterPage = ref(0)
const scatterOnlyIssues = ref(false)
let saveOptionsTimer
watch([scatterRules, scatterResult, scatterTab, scatterOnlyIssues, lineResult, lineSheet, chartType], () => {
  if (!selectedRegion.value || !image.value) return
  clearTimeout(saveOptionsTimer)
  saveOptionsTimer = setTimeout(() => { snapshotPanel(); persistHistory() }, 700)
}, { deep: true })
onBeforeUnmount(() => { clearTimeout(saveOptionsTimer) })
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
const ecloud = computed(() => providers.value.find((p) => p.id === 'ecloud'))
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
  const key = regionKey(candidate, page)
  if (selectedRegion.value !== key) {
    snapshotPanel()
    scatterRequestId++
    selectedRegion.value = key
    selectedChartRegion.value = { candidate, page }
    restorePanel(key)
    persistHistory()
  } else {
    selectedChartRegion.value = { candidate, page }
  }
}

function selectRecommended(detection) {
  const pages = detection?.pages || []
  const recommendedId = detection?.source_recommendation?.panel_id
  const recommendedPage = recommendedId && pages.find(p => p.candidates?.some(c => c.id === recommendedId))
  const page = recommendedPage || pages.find(p => p.candidates?.length)
  const candidate = page?.candidates?.find(c => c.id === recommendedId) || page?.candidates?.[0]
  if (candidate) selectCandidate(candidate, page)
}

onMounted(() => {
  if (!providers.value.length) loadProviders({ silent: true })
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
    if (selectedRegion.value && !panelCache.value[selectedRegion.value] && result.value) snapshotPanel()
    if (selectedRegion.value) restorePanel(selectedRegion.value)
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
  if (!f) return
  scatterRequestId++; scatterBusy.value = false
  lineRequestId++; lineBusy.value = false; lineResult.value = null; lineError.value = ''; lineSheet.value = ''
  scatterRules.value = null; scatterResult.value = null; scatterError.value = ''
  panelCache.value = {}
  if (key === 'image') {
    image.value = f
    regionFile.value = f
    selectedChartRegion.value = null
    regionResult.value = null
    regionError.value = ''
    selectedRegion.value = null
    cropPathCopyState.value = {}
  } else source.value = f
  result.value = null
  error.value = ''
  persistHistory()
}

async function findRegions() {
  if (!regionFile.value) {
    regionError.value = '请先在上方选择 PNG/JPEG 图片'
    return
  }
  panelCache.value = {}
  lineRequestId++; lineBusy.value = false; lineResult.value = null; lineError.value = ''
  regionLoading.value = true; regionError.value = ''; regionResult.value = null
  scatterRequestId++; scatterBusy.value = false
  scatterRules.value = null; scatterResult.value = null; scatterError.value = ''
  selectedRegion.value = null; selectedChartRegion.value = null; cropPathCopyState.value = {}; result.value = null; error.value = ''
  pendingOperation.value = '定位候选'
  try {
    await persistHistory()
    const form = new FormData()
    form.append('file', regionFile.value)
    if (source.value) form.append('source', source.value)
    form.append('provider_id', 'ecloud')
    const detection = await postForm('/regions', form)
    regionResult.value = detection
    selectRecommended(detection)
    await continueSingleImageCandidate(detection, readRegion)
  } catch (e) {
    regionError.value = e.message || '候选区域生成失败'
  } finally {
    pendingOperation.value = ''
    regionLoading.value = false
    persistHistory()
  }
}

async function postForm(path, form, signal) {
  const res = await fetch(API + path, { method: 'POST', body: form, signal })
  const body = await res.json()
  if (!res.ok) throw new Error(body.error || '分析失败')
  return body
}

async function run() {
  if (!image.value) {
    error.value = '请先选择图表图片（PNG/JPEG）'
    return
  }
  // Never send the unreviewed full image to the chart reader. First classify it;
  // only the explicit single-full-image case may auto-continue as a whole-image crop.
  regionFile.value = image.value
  panelCache.value = {}
  scatterRequestId++; scatterBusy.value = false
  lineRequestId++; lineBusy.value = false; lineResult.value = null; lineError.value = ''
  scatterRules.value = null; scatterResult.value = null; scatterError.value = ''
  loading.value = true; error.value = ''; regionError.value = ''; result.value = null
  regionResult.value = null; selectedRegion.value = null; selectedChartRegion.value = null
  pendingOperation.value = '识别图表结构'
  const controller = new AbortController()
  runController = controller
  emit('running-change', true)
  try {
    await persistHistory()
    if (controller.signal.aborted) throw new DOMException('已停止', 'AbortError')
    const form = new FormData()
    form.append('file', image.value)
    if (source.value) form.append('source', source.value)
    form.append('provider_id', 'ecloud')
    const detection = await postForm('/regions', form, controller.signal)
    regionResult.value = detection
    selectRecommended(detection)
    const continuation = continueSingleImageCandidate(detection, (candidate, page) => readRegion(candidate, page, controller.signal))
    if (continuation) await continuation
  } catch (e) {
    regionError.value = e.name === 'AbortError' ? '已停止图片核验。' : (e.message || '图像结构判断失败')
  } finally {
    if (runController === controller) runController = null
    emit('running-change', false)
    pendingOperation.value = ''
    loading.value = false
    persistHistory()
  }
}

async function confirmCandidate(candidate) {
  loading.value = true; error.value = ''
  pendingOperation.value = '读取已选标准表候选'
  try {
    await persistHistory()
    const coordinates = Object.fromEntries(['sheet', 'header_row', 'data_start_row', 'data_end_row', 'category_col', 'series_col', 'value_col', 'value_cols', 'unit', 'reason'].map((key) => [key, candidate[key]]))
    const selected = selectedChartRegion.value
    if (!selected || !regionFile.value) {
      throw new Error('缺少已选择的图表裁剪上下文，请重新生成候选并选择图表区域')
    }
    const form = new FormData()
    form.append('file', regionFile.value)
    if (source.value) form.append('source', source.value)
    const sibling_boxes = selected.page.candidates.filter((item) => item.id !== selected.candidate.id).map(({ id, box }) => ({ id, box }))
    form.append('candidate', JSON.stringify({
      id: selected.candidate.id,
      box: selected.candidate.box,
      page: selected.candidate.page ?? selected.page.page,
      review_flags: selected.candidate.review_flags || [],
      review_required: Boolean(selected.candidate.review_required),
      sibling_boxes,
    }))
    form.append('source_candidate', JSON.stringify(coordinates))
    result.value = await postForm('/regions/analyze', form)
    const cacheKey = await resultCacheKey(selected.candidate, selected.page)
    const saved = await fetch('/api/chart-result-cache/' + cacheKey, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ result: result.value }) })
    if (!saved.ok) recoveryNotice.value = '核验已完成，但结果未能保存到缓存。'
  } catch (e) {
    error.value = e.message || '候选确认失败'
  } finally {
    pendingOperation.value = ''
    loading.value = false
    persistHistory()
  }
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
  const bytes = await crypto.subtle.digest('SHA-256', await blob.arrayBuffer())
  return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, '0')).join('')
}
async function resultCacheKey(candidate, page) {
  const identity = JSON.stringify({ image: await digest(regionFile.value), source: source.value ? await digest(source.value) : null, page: page.page, id: candidate.id, box: candidate.box })
  return digest(new Blob([identity]))
}

async function readRegion(candidate, page, signal, force = false) {
  if (!regionFile.value) {
    regionError.value = '请重新选择原始图片后读取子图'
    return
  }
  const key = regionKey(candidate, page)
  scatterRequestId++; scatterBusy.value = false
  scatterRules.value = null; scatterResult.value = null; scatterError.value = ''
  selectedRegion.value = key
  selectedChartRegion.value = { candidate, page }
  loading.value = true; error.value = ''; result.value = null; regionError.value = ''
  pendingOperation.value = '读取所选图表'
  try {
    await persistHistory()
    const cacheKey = await resultCacheKey(candidate, page)
    if (!force) {
      const cachedResponse = await fetch('/api/chart-result-cache/' + cacheKey, { signal })
      if (!cachedResponse.ok) throw new Error('读取子图缓存失败，请检查服务是否已更新')
      const cached = await cachedResponse.json()
      if (cached.found) { result.value = cached.result; return }
    }
    const form = new FormData()
    form.append('file', regionFile.value)
    if (source.value) form.append('source', source.value)
    const sibling_boxes = page.candidates.filter((item) => item.id !== candidate.id).map(({ id, box }) => ({ id, box }))
    form.append('candidate', JSON.stringify({
      id: candidate.id,
      box: candidate.box,
      page: candidate.page ?? page.page,
      review_flags: candidate.review_flags || [],
      review_required: Boolean(candidate.review_required),
      sibling_boxes,
    }))
    result.value = await postForm('/regions/analyze', form, signal)
    const saved = await fetch('/api/chart-result-cache/' + cacheKey, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ result: result.value }) })
    if (!saved.ok) recoveryNotice.value = '识图已完成，但结果未能保存到缓存。'
  } catch (e) {
    error.value = e.name === 'AbortError' ? '已停止图片核验。' : (e.message || '子图读取失败')
  } finally {
    pendingOperation.value = ''
    loading.value = false
    persistHistory()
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
    id: candidate.id, box: candidate.box, page: candidate.page ?? page.page,
    review_flags: candidate.review_flags || [], review_required: Boolean(candidate.review_required),
    sibling_boxes: page.candidates.filter(item => item.id !== candidate.id).map(({ id, box }) => ({ id, box })),
  }))
  return form
}

async function runLine() {
  const requestId = ++lineRequestId
  lineBusy.value = true; lineError.value = ''; lineResult.value = null
  pendingOperation.value = '折线图自动识图和核验'
  const controller = new AbortController()
  runController = controller
  emit('running-change', true)
  try {
    await persistHistory()
    const form = scatterForm()
    if (lineSheet.value) form.append('sheet', lineSheet.value)
    const response = await postForm('/line/run', form, controller.signal)
    if (requestId !== lineRequestId) return
    lineResult.value = response
    snapshotPanel()
  } catch (e) {
    if (requestId === lineRequestId) lineError.value = e.name === 'AbortError' ? '已停止折线图核验。' : (e.message || '折线图核验失败')
  } finally {
    if (runController === controller) runController = null
    if (requestId === lineRequestId) { lineBusy.value = false; pendingOperation.value = ''; persistHistory() }
    emit('running-change', false)
  }
}

async function proposeScatterRules(candidate, page) {
  const requestId = ++scatterRequestId
  selectedRegion.value = regionKey(candidate, page)
  selectedChartRegion.value = { candidate, page }
  scatterBusy.value = true; scatterError.value = ''; scatterRules.value = null; scatterResult.value = null
  try {
    const rules = await postForm('/scatter/rules', scatterForm())
    if (requestId !== scatterRequestId) return
    scatterCropSize.value = rules.crop_size
    scatterRules.value = { image: JSON.stringify(rules.image_rule, null, 2), source: JSON.stringify(rules.source_rule, null, 2) }
  } catch (e) { if (requestId === scatterRequestId) scatterError.value = e.message || '规则生成失败' }
  finally { if (requestId === scatterRequestId) scatterBusy.value = false }
}

async function compareScatter() {
  const requestId = ++scatterRequestId
  scatterBusy.value = true; scatterError.value = ''; scatterResult.value = null
  try {
    const form = scatterForm()
    form.append('image_rule', JSON.stringify(JSON.parse(scatterRules.value.image)))
    form.append('source_rule', JSON.stringify(JSON.parse(scatterRules.value.source)))
    const result = await postForm('/scatter/compare', form)
    if (requestId !== scatterRequestId) return
    scatterResult.value = result
    scatterTab.value = 0
    scatterPage.value = 0
  } catch (e) { if (requestId === scatterRequestId) scatterError.value = e.message || '比较失败，请检查规则' }
  finally { if (requestId === scatterRequestId) scatterBusy.value = false }
}

function percent(value) {
  return value == null ? '无法计算' : `${(value * 100).toFixed(2)}%`
}

function downloadCsv(text, name) {
  if (!text) return
  const blob = new Blob(['\ufeff', text], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url; a.download = name; a.click()
  URL.revokeObjectURL(url)
}

function fmt(v, d = 4) {
  return v === null || v === undefined || Number.isNaN(Number(v)) ? '—' : Number(v).toFixed(d)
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
function sourceFileType(name = source.value?.name || '') {
  return String(name).toLowerCase().endsWith('.csv') ? 'csv' : 'xlsx'
}
function sourceStructureName(candidate) {
  if (candidate?.sheet) return `工作表 ${candidate.sheet}`
  return `CSV ${source.value?.name || candidate?.source_file || '标准源文件'}`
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
  if (row?.source_location_type === 'csv_record' || row?.source_row !== undefined) {
    const filename = row.source_file || source.value?.name || 'CSV'
    return `${filename} / 第 ${row.source_row} 条记录 · 第 ${row.source_column} 列（${row.source_column_name || ''}）`
  }
  return row?.source_sheet && row?.source_cell ? `${row.source_sheet} / ${row.source_cell}` : '—'
}
function geometryText(position, axis) {
  const parts = []
  if (position && Number.isFinite(Number(position.x)) && Number.isFinite(Number(position.y))) {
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
      <button class="back" @click="$emit('exit')"><AppIcon name="chevron" :size="14" /> 返回首页</button>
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
        <p>视觉模型只读取图片，不接收标准表数值。Python 从 XLSX 单元格或 CSV 原记录提取标准值，再按类别、系列和误差规则比较。读不清的数据会标出，不会猜数；没有对应标准表时只导出图读 CSV，不计算准确率。</p>
      </details>
    </div>

    <section v-if="!embedded" class="card form">
      <label>图表图片（PNG/JPEG）<input ref="imageInput" type="file" accept="image/png,image/jpeg" @change="pick($event, 'image')" /></label>
      <label>标准源表（可选；核对需要，XLSX/XLSM/CSV）<input type="file" accept=".xlsx,.xlsm,.csv,text/csv" @change="pick($event, 'source')" /></label>
      <span class="provider">AI 定位：ecloud · {{ ecloud?.model || 'deepseek-v4.1-flash' }}</span>
      <button class="primary" :disabled="loading || regionLoading" @click="run">{{ loading ? '处理中…' : (source ? '开始读图并核对 Excel' : '开始读图并导出 CSV') }}</button>
      <button v-if="result?.status === 'ready' || result?.status === 'review'" class="ghost" @click="downloadCsv(result.standard_csv, 'standard_source.csv')">下载标准 CSV</button>
      <button v-if="result?.chart_csv" class="ghost" @click="downloadCsv(result.chart_csv, 'chart_readings.csv')">下载图读 CSV（仅图像读数）</button>
      <span v-if="image" class="file">图：{{ image.name }}</span>
      <span v-if="source" class="file">表：{{ source.name }}</span>
    </section>

    <section class="card region-form">
      <div class="region-copy">
        <h2>先看候选框和裁剪图</h2>
        <p class="sub">{{ embedded ? '正在处理主页选择的图片。单图自动读数，复合图请在下方选择子图。' : '请在上方选择 PNG/JPEG 图片。点上方按钮开始读取和核对；想先检查候选框时点下方按钮。单图会自动继续读图，复合图会显示候选供你选择。' }}</p>
      </div>
      <button class="ghost" :disabled="regionLoading || loading" @click="findRegions">{{ regionLoading ? '定位中…' : '定位候选（单图继续读数）' }}</button>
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
              :disabled="scatterBusy || lineBusy || loading" :aria-pressed="selectedRegion === regionKey(candidate, page)"
              @click="selectCandidate(candidate, page)">
              <img v-if="candidate.preview_data_url" :src="candidate.preview_data_url" :alt="`${candidate.id} 子图`" />
              <span><strong>{{ candidate.label ? `子图 ${candidate.label}` : candidate.id }}</strong>
                <small>{{ candidate.id }}<template v-if="regionResult.source_recommendation?.panel_id === candidate.id || recommendedMatches.some(m => m.panel_id === candidate.id)"> · AI 推荐</template></small>
              </span>
            </button>
          </template>
        </aside>
        <div class="candidate-detail">
          <div class="recommendation">
            <strong>AI 推荐结果</strong>
            <p v-if="regionResult.source_recommendation?.panel_id">推荐关联源表的子图：{{ regionResult.source_recommendation.panel_id }}。{{ regionResult.source_recommendation.reason }}</p>
            <p v-else>{{ regionResult.source_recommendation?.reason || '暂无关联源表的推荐，请从左侧选择子图。' }}</p>
            <div v-if="recommendedMatches.length && selectedChartRegion" class="match-list">
              <p v-if="!selectedMatches.length">当前子图没有找到明确的表格推荐，可以手动选择工作表。</p>
              <div v-for="(match, i) in selectedMatches" :key="i" class="match-item">
                <span><strong>{{ match.sheet }}</strong><template v-if="match.range"> · {{ match.range }}</template> · 模型自评 {{ match.confidence }}<br>{{ match.reason }}</span>
                <button v-if="chartType === 'line' && lineSheets.includes(match.sheet)" class="btn btn-sm" @click="lineSheet = match.sheet">选择此表</button>
              </div>
            </div>
          </div>
          <template v-if="selectedChartRegion">
            <div class="detail-head"><div><h3>当前选择：{{ selectedChartRegion.candidate.label ? `子图 ${selectedChartRegion.candidate.label}` : selectedChartRegion.candidate.id }}</h3><p class="sub">{{ selectedChartRegion.candidate.id }}<template v-if="selectedChartRegion.candidate.chart_types?.length"> · AI 识别类型：{{ selectedChartRegion.candidate.chart_types.join('、') }}</template></p></div></div>
            <div class="detail-preview"><img v-if="selectedChartRegion.candidate.preview_data_url" :src="selectedChartRegion.candidate.preview_data_url" alt="所选子图原始裁剪" /></div>
            <label class="chart-type">图表类型
              <select v-model="chartType" :disabled="scatterBusy || lineBusy"><option value="scatter">散点图</option><option value="line">折线图</option><option value="bar">柱状图</option><option value="pie">饼状图</option></select>
            </label>
            <label v-if="chartType === 'line'" class="chart-type">对应 Excel 工作表
              <select v-model="lineSheet" :disabled="lineBusy"><option value="">由 AI 推荐</option><option v-for="sheet in lineSheets" :key="sheet" :value="sheet">{{ sheet }}</option></select>
            </label>
            <p v-if="chartType === 'line' && lineSheetError" class="err">{{ lineSheetError }}</p>
            <p v-if="chartType === 'bar' || chartType === 'pie'" class="sub">此入口暂支持散点图和折线图。</p>
            <p v-else-if="!source" class="sub">请先上传 XLSX 源表。</p>
            <p v-else-if="chartType === 'line' && !/\.(xlsx|xlsm)$/i.test(source.name)" class="sub">折线图核验目前需要 XLSX 源表。</p>
            <button class="primary start-view" :disabled="scatterBusy || lineBusy || loading || !source || !['scatter', 'line'].includes(chartType) || (chartType === 'line' && !/\.(xlsx|xlsm)$/i.test(source?.name || ''))" @click="chartType === 'line' ? runLine() : proposeScatterRules(selectedChartRegion.candidate, selectedChartRegion.page)">{{ scatterBusy || lineBusy ? '识图中…' : ((chartType === 'line' ? lineResult : (scatterRules || scatterResult)) ? '重新识图' : '开始识图') }}</button>
            <details class="candidate-more"><summary>更多子图操作与信息</summary>
              <p class="sub">{{ selectedChartRegion.candidate.source }}<template v-if="selectedChartRegion.candidate.chart_types?.length"> · 图表类型：{{ selectedChartRegion.candidate.chart_types.join('、') }}</template><template v-if="selectedChartRegion.candidate.review_required"> · 边界待确认</template></p>
              <p v-if="selectedChartRegion.candidate.crop_review_flags?.length" class="sub">裁剪检查：{{ selectedChartRegion.candidate.crop_review_flags.join('、') }}</p>
              <div class="candidate-actions"><button class="ghost" :disabled="loading || scatterBusy" @click="readRegion(selectedChartRegion.candidate, selectedChartRegion.page)">读取此候选</button><button class="ghost" :disabled="loading || scatterBusy" @click="readRegion(selectedChartRegion.candidate, selectedChartRegion.page, undefined, true)">重新读取候选</button><button v-if="selectedChartRegion.candidate.crop_artifact" class="ghost" @click="copyCropAbsolutePath(selectedChartRegion.candidate.crop_artifact.crop_absolute_path, `candidate:${selectedRegion}`)">复制子图路径</button></div>
              <p v-if="cropPathCopyState[`candidate:${selectedRegion}`]?.message" class="sub">{{ cropPathCopyState[`candidate:${selectedRegion}`].message }}</p>
            </details>
          </template>
          <p v-else class="sub">尚未发现可选子图。</p>
        </div>
      </div>
    </section>

    <div v-if="lineError && chartType === 'line'" class="err" role="alert">{{ lineError }}</div>
    <section v-if="lineResult && chartType === 'line'" class="card line-result">
      <h3>折线图自动核验结果</h3>
      <p class="sub">Python 在所选子图中按像素寻找圆形标记；图像找点与源表数值分开处理。结果表示本次读数一致情况，不是独立盲测准确率。</p>
      <p><strong>{{ lineResult.metric?.name }}：{{ lineResult.metric?.display }}</strong></p>
      <p class="sub">{{ lineResult.metric?.note }}</p>
      <div v-if="lineResult.crop_preview_data_url && lineResult.crop_size" class="scatter-overlay line-overlay">
        <img :src="lineResult.crop_preview_data_url" alt="折线图裁剪及自动识别点" />
        <svg :viewBox="`0 0 ${lineResult.crop_size[0]} ${lineResult.crop_size[1]}`" preserveAspectRatio="none" aria-label="Python 自动找到的数据点">
          <g v-for="(point, i) in lineResult.markings" :key="i"><circle :cx="point.x" :cy="point.y" r="7" fill="none" stroke="#e11d48" stroke-width="2.5" /><text :x="point.x + 8" :y="point.y - 6" fill="#b91c1c" font-size="11">{{ i + 1 }}</text></g>
        </svg>
      </div>
      <p class="sub">红圈标出 Python 自动找到的点；没有找到或存在多个候选的点不会被猜测。</p>
      <div class="candidate-actions"><button class="ghost" @click="downloadCsv(lineResult.chart_csv, 'line_chart_readings.csv')">下载图像读数 CSV</button><button class="ghost" @click="downloadCsv(lineResult.standard_csv, 'line_source_data.csv')">下载源表数据 CSV</button></div>
      <p class="sub">源表：{{ lineResult.source_rule?.sheet }}；{{ lineResult.source_rule?.reason }}</p>
      <div class="table-wrap"><table><thead><tr><th>横轴</th><th>系列</th><th>图像读数</th><th>源表均值</th><th>相对误差</th><th>结果</th><th>源表单元格</th></tr></thead><tbody>
        <tr v-for="(row, i) in lineResult.comparison" :key="i" :class="{ 'line-difference': row.comparison_status !== 'matched' }"><td>{{ row.category }}</td><td>{{ row.series }}</td><td>{{ fmt(row.chart_value) }}</td><td>{{ fmt(row.value) }}</td><td>{{ row.relative_error == null ? '—' : percent(row.relative_error) }}</td><td :title="row.comparison_reason">{{ row.comparison_status === 'matched' ? '一致' : (row.comparison_status === 'different' ? '超出容差' : '未能确定') }}</td><td>{{ row.source_sheet }} {{ row.source_cell }}</td></tr>
      </tbody></table></div>
      <details><summary>查看识别规则</summary><pre class="line-rule">{{ JSON.stringify({ 图片规则: lineResult.image_rule, 源表规则: lineResult.source_rule }, null, 2) }}</pre></details>
    </section>

    <div v-if="scatterError && chartType === 'scatter'" class="err">{{ scatterError }}</div>
    <section v-if="scatterRules && chartType === 'scatter'" class="card">
      <h3>散点图识别规则</h3>
      <p class="sub">请检查模型给出的绘图区、刻度和源表列。像素坐标以所选裁剪图左上角为原点，可直接修改后比较。</p>
      <p class="sub">红框应覆盖绘图区，红线应落在对应刻度上。模型的坐标可能偏移，请先核对。</p>
      <div v-if="selectedChartRegion?.candidate?.preview_data_url && scatterCropSize && scatterImageRule.plot_box?.length === 4" class="scatter-overlay">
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
      <button class="ghost" :disabled="scatterBusy" @click="compareScatter">{{ scatterBusy ? '比较中…' : '确认规则并比较' }}</button>
    </section>
    <section v-if="scatterResult && chartType === 'scatter'" class="card">
      <h3>散点图三尺寸比较</h3>
      <p>加权源表位置覆盖率 {{ percent(scatterResult.weighted.source_coverage) }} · 加权图表区域候选匹配率 {{ percent(scatterResult.weighted.region_match_rate) }}</p>
      <p class="sub">当前按红色和蓝色色块提取，基准 6/4/2 按绘图区缩放为实际像素大小，按大、中、小框以 4:3:3 加权。位置候选表示坐标接近，密集色块分块不代表独立点，不能作为逐点准确率。</p>
      <div class="scatter-size-picker">
        <strong>选择方框大小：</strong>
        <button v-for="(run, index) in scatterResult.runs" :key="index" class="ghost" :aria-pressed="scatterTab === index" @click="scatterTab = index; scatterPage = 0; scatterRegionPage = 0">{{ run.box_size }} 像素{{ scatterTab === index ? '（当前）' : '' }}</button>
      </div>
      <ScatterCoverageOverlay :image="selectedChartRegion?.candidate?.preview_data_url" :size="scatterResult.crop_size || scatterCropSize" :rule="scatterResult.image_rule" :run="scatterResult.runs[scatterTab]" :sources="scatterAllSourceRows" />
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

    <div v-if="embedded && result" class="card form">
      <button v-if="result.standard_csv" class="ghost" @click="downloadCsv(result.standard_csv, 'standard_source.csv')">下载标准 CSV</button>
      <button v-if="result.chart_csv" class="ghost" @click="downloadCsv(result.chart_csv, 'chart_readings.csv')">下载图读 CSV</button>
    </div>

    <template v-if="result">
      <section v-if="result.chart" class="card candidate-summary">
        <strong>图表标题：{{ result.chart.chart_title || '未知' }}</strong>
        <span>图表类型：{{ result.chart.chart_types?.join(' + ') || '未知' }} · 图例系列：{{ result.chart.chart_series?.join('、') || '未知' }} · 图表单位：{{ result.chart.image_unit || '未识别' }}</span>
      </section>
      <section v-if="result.provenance" class="card candidate-summary">
        <strong>子图来源：{{ result.provenance.source_filename }} · {{ result.provenance.candidate_id }}</strong>
        <span v-if="result.provenance.pdf_page">PDF 第 {{ result.provenance.pdf_page }} 页</span>
        <span>原图归一化坐标 [x0, y0, x1, y1]：{{ result.provenance.original_box.join(', ') }}</span>
        <span>候选像素框 {{ result.provenance.original_pixel_box.join(', ') }} · 留边裁剪框 {{ result.chart_crop.crop_pixel_box.join(', ') }} · {{ result.chart_crop.width }}×{{ result.chart_crop.height }} PNG</span>
        <small>{{ result.chart_crop.note }}</small>
        <small v-if="result.chart_crop.margin_clamped">留白超出原图边界，已安全夹紧；夹紧仅说明未能增加边缘留白，不单独触发待确认。</small>
        <small v-if="result.provenance.review_required">待确认：{{ result.provenance.review_flags.join('、') }}</small>
        <small>读图输入：{{ result.enhancement?.reader_input === 'enhanced' ? '算法增强裁剪图' : '原始裁剪图' }} · {{ result.chart_crop.reader_input_size?.join(' × ') }}</small>
        <small v-if="result.enhancement?.steps?.length">增强步骤：{{ result.enhancement.steps.map((step) => step.name).join(' → ') }}</small>
        <small v-if="result.enhancement?.fallback_reason">增强未应用：{{ result.enhancement.fallback_reason }}；原始裁剪仍作为读图输入。</small>
        <small v-if="result.provenance.crop_artifact">原始子图和预览已保存。</small>
         <button v-if="result.provenance.crop_artifact?.crop_absolute_path" class="ghost path-copy" @click="copyCropAbsolutePath(result.provenance.crop_artifact.crop_absolute_path, `result:${result.provenance.candidate_id}`)">{{ cropPathCopyState[`result:${result.provenance.candidate_id}`]?.copied ? '已复制' : '复制原始子图绝对路径' }}</button>
         <small v-if="cropPathCopyState[`result:${result.provenance.candidate_id}`]?.message" role="status">{{ cropPathCopyState[`result:${result.provenance.candidate_id}`].message }}</small>
        <div class="enhancement-preview-pair">
          <figure><img v-if="result.crop_preview_data_url" :src="result.crop_preview_data_url" alt="原始裁剪图" /><figcaption>原始裁剪（保留不覆盖）</figcaption></figure>
          <figure v-if="result.enhancement?.status === 'enhanced'"><img :src="result.enhanced_preview_data_url" alt="增强裁剪图" /><figcaption>算法增强图（本次读图输入）</figcaption></figure>
          <figure v-else><figcaption>增强{{ result.enhancement?.status === 'disabled' ? '已关闭' : '失败，已回退' }}；本次读图使用原始裁剪</figcaption></figure>
        </div>
      </section>
      <section v-if="result.image_asset" class="card asset-card">
        <strong>原图已保存：{{ result.image_asset.safe_filename }}</strong>
        <span>{{ result.image_asset.width }}×{{ result.image_asset.height }} · {{ result.image_asset.byte_size }} bytes</span>
        <code :title="result.image_asset.sha256">SHA-256 {{ result.image_asset.sha256?.slice(0, 12) }}</code>
      </section>
      <section class="card metric">
        <div>
          <span class="m-label">{{ result.metric.name }}</span>
          <strong class="m-value">{{ result.metric.display }}</strong>
        </div>
        <p>{{ result.metric.note }}</p>
      </section>

      <section v-if="result.status === 'awaiting_selection'" class="card">
        <h2>结构候选 · 请人工选择</h2>
        <p class="sub">候选标准值由 Python 原单元格读取，仅用于预览；选择前不生成最终对照结果。</p>
        <p v-if="result.review_reason" class="sub">结构疑点：{{ result.review_reason }}</p>
        <article v-for="(item, idx) in result.candidates" :key="idx" class="candidate">
          <div class="candidate-head">
          <strong>{{ idx + 1 }}. {{ sourceStructureName(item.candidate) }} · 表头第 {{ item.candidate.header_row }} 行</strong>
            <button class="ghost" :disabled="loading" @click="confirmCandidate(item.candidate)">确认此区域</button>
          </div>
          <p>数据行 {{ item.candidate.data_start_row }}–{{ item.candidate.data_end_row }} · 类别 {{ candidateColumn(item.candidate, 'category_col') }}（{{ item.candidate.headers.category }}） · 系列 {{ item.candidate.series_col ? candidateColumn(item.candidate, 'series_col') : (item.candidate.value_cols?.length ? '数值列标题' : '无') }} · 数值 {{ candidateValueColumns(item.candidate) }} · 单位 {{ item.candidate.unit || '未标注' }}</p>
          <p v-if="item.candidate.reason" class="sub">AI 说明：{{ item.candidate.reason }}</p>
          <div class="table-wrap">
            <table><thead><tr><th>类别</th><th>系列</th><th>源值</th><th>来源</th><th>状态</th><th>原因</th></tr></thead>
              <tbody><tr v-for="(r, ri) in item.preview_rows" :key="ri" :class="r.status"><td>{{ r.category || '—' }}</td><td>{{ r.series || '—' }}</td><td class="mono">{{ fmt(r.value) }}</td><td class="mono">{{ sourceLocation(r) }}</td><td>{{ statusText(r.status) }}</td><td>{{ r.reason || '—' }}</td></tr></tbody>
            </table>
          </div>
          <small>{{ item.range_note }}；{{ item.range_complete ? '预览范围暂未发现缺失' : '范围中存在待复核单元格' }}</small>
        </article>
      </section>

      <template v-if="result.candidate">
        <section class="card candidate-summary">
          <strong>当前结构：{{ sourceStructureName(result.candidate) }} · 数据行 {{ result.candidate.data_start_row }}–{{ result.candidate.data_end_row }}</strong>
          <span>表头第 {{ result.candidate.header_row }} 行；类别列 {{ candidateColumn(result.candidate, 'category_col') }}，系列列 {{ result.candidate.series_col ? candidateColumn(result.candidate, 'series_col') : (result.candidate.value_cols?.length ? '数值列标题' : '未单列') }}，数值列 {{ candidateValueColumns(result.candidate) }}；{{ result.selection_source }}</span>
          <span>单位：图 {{ result.chart.image_unit || '未识别' }} / 表 {{ result.candidate.unit || '未标注' }}</span>
        </section>

        <section class="card">
          <h2>标准数据（Python 从原始文件提取）</h2>
          <div class="table-wrap"><table>
            <thead><tr><th>类别</th><th>系列</th><th>标准值</th><th>单位</th><th>来源文件 / 位置</th><th>状态</th><th>原因</th></tr></thead>
            <tbody><tr v-for="(r, i) in result.standard_rows" :key="i" :class="r.status">
              <td>{{ r.category || '—' }}</td><td>{{ r.series || '—' }}</td><td class="mono">{{ fmt(r.value) }}</td><td>{{ r.unit || '—' }}</td>
              <td class="mono">{{ sourceLocation(r) }}</td><td>{{ statusText(r.status) }}</td><td class="reason">{{ r.reason || '—' }}</td>
            </tr></tbody>
          </table></div>
        </section>

        <section class="card">
          <h2>图表与标准点逐项对照</h2>
          <p class="sub">来源文件与位置均可追溯；漏读标准点仍显示在分母中，待复核不按通过处理。</p>
          <div class="table-wrap"><table>
            <thead><tr><th>图表</th><th>类别</th><th>系列</th><th>图读值</th><th>单位</th><th>位置 / 轴刻度</th><th>读取方式</th><th>置信度</th><th>读图状态</th><th>标准值</th><th>标准来源</th><th>绝对误差</th><th>相对误差</th><th>状态</th><th>原因</th></tr></thead>
            <tbody><tr v-for="(r, i) in result.comparison" :key="i" :class="r.comparison_status">
              <td>{{ r.chart_id || '—' }}</td><td>{{ r.category || '—' }}</td><td>{{ r.chart_series || r.series || '—' }}</td><td class="mono">{{ fmt(r.chart_value) }}</td>
              <td>{{ r.chart_unit || r.unit || '—' }}</td><td>{{ geometryText(r.chart_position ?? r.position, r.chart_axis ?? r.axis) }}</td><td>{{ readingMethodText(r.chart_value_source || r.value_source) }}</td><td>{{ confidenceText(r.chart_confidence ?? r.confidence) }}</td><td>{{ statusText(r.chart_read_status || r.status) }}</td>
              <td class="mono">{{ fmt(r.value ?? r.source_value) }}</td><td class="mono">{{ sourceLocation(r) }}</td><td class="mono">{{ fmt(r.absolute_error) }}</td>
              <td class="mono">{{ r.relative_error === null ? '—' : (r.relative_error * 100).toFixed(2) + '%' }}</td><td>{{ statusText(r.comparison_status) }}</td><td class="reason"><span v-if="r.chart_read_reason">读图：{{ r.chart_read_reason }}</span><span v-if="r.comparison_reason">{{ r.chart_read_reason ? '；' : '' }}对照：{{ r.comparison_reason }}</span><span v-if="!r.chart_read_reason && !r.comparison_reason">{{ r.reason || '—' }}</span></td>
            </tr></tbody>
          </table></div>
        </section>
      </template>

      <section class="card" v-else-if="result.chart_rows?.length">
        <h2>{{ result.status === 'image_only' ? '图读结果（无标准源表；不进行准确率比较）' : '图读结果（尚未确认源表区域）' }}</h2>
        <div class="table-wrap"><table><thead><tr><th>图表</th><th>类别</th><th>系列</th><th>图读值</th><th>单位</th><th>位置 / 轴刻度</th><th>读取方式</th><th>置信度</th><th>状态</th><th>说明</th></tr></thead>
          <tbody><tr v-for="r in result.chart_rows" :key="r.index"><td>{{ r.chart_id || '—' }}</td><td>{{ r.category || '—' }}</td><td>{{ r.chart_series || r.series || '—' }}</td><td class="mono">{{ fmt(r.chart_value) }}</td><td>{{ r.unit || '—' }}</td><td>{{ geometryText(r.position, r.axis) }}</td><td>{{ readingMethodText(r.value_source) }}</td><td>{{ confidenceText(r.confidence) }}</td><td>{{ statusText(r.status) }}</td><td>{{ r.reason || '—' }}</td></tr></tbody>
        </table></div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.upload-page { box-sizing: border-box; max-width: 1240px; width: 100%; min-width: 0; margin: 0 auto; padding: 24px 24px 40px; overflow-x: hidden; overflow-y: auto; }
.upload-page.embedded { flex: none; overflow: visible; }
.upload-page *, .upload-page *::before, .upload-page *::after { box-sizing: border-box; }
.head { display: flex; gap: 16px; align-items: center; margin-bottom: 14px; }
.head h1 { font-size: 20px; margin: 0 0 4px; }
.head p { font-size: 12px; color: var(--muted); margin: 0; }
.back { display: flex; align-items: center; gap: 4px; border: 1px solid var(--border); background: var(--surface); border-radius: 7px; padding: 6px 10px; font-size: 12px; cursor: pointer; color: var(--text-2); transform: rotate(180deg); white-space: nowrap; }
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
.metric { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
.metric div { display: flex; flex-direction: column; min-width: 200px; }
.m-label { font-size: 12px; color: var(--muted); }
.m-value { font-size: 22px; color: var(--primary); }
.metric p { font-size: 11px; color: var(--muted); max-width: 720px; margin: 0; line-height: 1.5; }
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
.region-form { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; min-width: 0; }
.region-form > label { min-width: 0; max-width: 100%; }
.region-form input { max-width: 100%; min-width: 0; }
.region-copy { flex: 1 1 100%; min-width: 0; }
.region-copy h2,.region-page h3 { margin: 0 0 4px; font-size: 13px; }
.region-copy p,.region-results > .sub { margin: 0 0 8px; }
.region-page { border-top: 1px solid var(--border); padding: 12px 0; }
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
.recommendation p { margin: 6px 0 0; line-height: 1.5; overflow-wrap: anywhere; }
.match-list { display:flex; flex-direction:column; gap:8px; margin-top:10px; }
.match-item { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:8px; background:white; border-radius:7px; font-size:12px; }
.detail-head h3 { margin: 0 0 4px; }
.detail-preview { display: flex; justify-content: center; background: #f8fafc; border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
.detail-preview img { max-width: 100%; max-height: 360px; object-fit: contain; }
.chart-type { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; font-weight: 600; }
.chart-type select { min-width: 180px; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; background: white; color: var(--text); }
.start-view { align-self: flex-start; min-width: 140px; }
.candidate-more summary { cursor: pointer; color: var(--primary); }
.candidate-actions { display: flex; flex-wrap: wrap; gap: 8px; }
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
  .candidate-layout { grid-template-columns: minmax(0, 1fr); }
  .candidate-sidebar { max-height: 260px; }
  .metric { align-items:flex-start; flex-direction:column; }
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
</style>
