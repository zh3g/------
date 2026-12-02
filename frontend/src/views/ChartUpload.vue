<script setup>
import { computed, onMounted, ref } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import { providers, loadProviders } from '../store'
import { continueSingleImageCandidate } from './chartUploadRegionFlow.js'
import { historyFile, saveHistoryRecord } from '../historyStore.js'

const props = defineProps({ initialFiles: { type: Object, default: null }, historyRecord: { type: Object, default: null }, embedded: { type: Boolean, default: false } })
const emit = defineEmits(['exit', 'consumed', 'history-updated'])
const historyId = ref(props.historyRecord?.id || `image-${globalThis.crypto?.randomUUID?.() || Date.now().toString(36)}`)
const interruptedRequest = ref(false)
const recoveryNotice = ref('')
const pendingOperation = ref('')

function persistHistory() {
  if (!image.value) return Promise.resolve()
  const record = {
    id: historyId.value, type: 'image', title: image.value.name || '图表图片',
    stage: result.value ? 'result' : regionResult.value ? (selectedChartRegion.value ? 'selected' : 'candidates') : 'uploaded',
    imageName: image.value.name, imageType: image.value.type, imageBlob: image.value,
    sourceName: source.value?.name || '', sourceType: source.value?.type || '', sourceBlob: source.value || null,
    regionResult: regionResult.value ? JSON.parse(JSON.stringify(regionResult.value)) : null, selectedRegion: selectedRegion.value,
    selectedChartRegion: selectedChartRegion.value ? JSON.parse(JSON.stringify(selectedChartRegion.value)) : null, result: result.value ? JSON.parse(JSON.stringify(result.value)) : null,
    pendingOperation: pendingOperation.value, error: error.value || regionError.value || '',
  }
  return saveHistoryRecord(record).then(() => emit('history-updated')).catch((e) => {
    recoveryNotice.value = `历史记录保存失败：${e.message || '浏览器存储不可用'}`
  })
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
const cropPathCopyState = ref({})
const API = '/api/chart-upload'
const ecloud = computed(() => providers.value.find((p) => p.id === 'ecloud'))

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
  regionLoading.value = true; regionError.value = ''; regionResult.value = null
  selectedRegion.value = null; selectedChartRegion.value = null; cropPathCopyState.value = {}; result.value = null; error.value = ''
  pendingOperation.value = '定位候选'
  try {
    await persistHistory()
    const form = new FormData()
    form.append('file', regionFile.value)
    form.append('provider_id', 'ecloud')
    const detection = await postForm('/regions', form)
    regionResult.value = detection
    await continueSingleImageCandidate(detection, readRegion)
  } catch (e) {
    regionError.value = e.message || '候选区域生成失败'
  } finally {
    pendingOperation.value = ''
    regionLoading.value = false
    persistHistory()
  }
}

async function postForm(path, form) {
  const res = await fetch(API + path, { method: 'POST', body: form })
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
  loading.value = true; error.value = ''; regionError.value = ''; result.value = null
  regionResult.value = null; selectedRegion.value = null; selectedChartRegion.value = null
  pendingOperation.value = '识别图表结构'
  try {
    await persistHistory()
    const form = new FormData()
    form.append('file', image.value)
    form.append('provider_id', 'ecloud')
    const detection = await postForm('/regions', form)
    regionResult.value = detection
    const continuation = continueSingleImageCandidate(detection, readRegion)
    if (continuation) await continuation
  } catch (e) {
    regionError.value = e.message || '图像结构判断失败'
  } finally {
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

async function readRegion(candidate, page) {
  if (!regionFile.value) {
    regionError.value = '请重新选择原始图片后读取子图'
    return
  }
  const key = regionKey(candidate, page)
  selectedRegion.value = key
  selectedChartRegion.value = { candidate, page }
  loading.value = true; error.value = ''; result.value = null; regionError.value = ''
  pendingOperation.value = '读取所选图表'
  try {
    await persistHistory()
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
    result.value = await postForm('/regions/analyze', form)
  } catch (e) {
    error.value = e.message || '子图读取失败'
  } finally {
    pendingOperation.value = ''
    loading.value = false
    persistHistory()
  }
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
      <p v-if="selectedRegion" class="selected-note">当前选中框：{{ selectedRegion }}。裁剪预览显示在对应候选卡片中。</p>
      <p v-if="regionResult.truncated" class="sub">文档共 {{ regionResult.page_count }} 页，本次仅处理前 {{ regionResult.processed_page_count }} 页。</p>
      <article v-for="page in regionResult.pages" :key="page.page" class="region-page">
        <h3>{{ regionResult.kind === 'pdf' ? `PDF 第 ${page.page} 页` : '图片' }} · {{ page.candidates.length }} 个候选</h3>
        <div class="region-grid">
          <div v-for="candidate in page.candidates" :key="candidate.id" class="region-candidate" :class="{ selected: selectedRegion === regionKey(candidate, page) }">
            <strong>{{ candidate.id }}<template v-if="candidate.label"> · 标签 {{ candidate.label }}</template><template v-if="candidate.confidence !== undefined"> · 置信度 {{ candidate.confidence }}</template></strong>
            <div class="enhancement-preview-pair">
              <figure><img v-if="candidate.preview_data_url" :src="candidate.preview_data_url" :alt="`${candidate.id} 原始裁剪图`" /><figcaption>原始裁剪（保留）</figcaption></figure>
              <figure v-if="candidate.enhancement?.status === 'enhanced'"><img :src="candidate.enhanced_preview_data_url" :alt="`${candidate.id} 增强裁剪图`" /><figcaption>算法增强图 · {{ candidate.enhancement.output_size?.join(' × ') }}</figcaption></figure>
              <figure v-else><figcaption>增强{{ candidate.enhancement?.status === 'disabled' ? '已关闭' : '失败，已回退' }}；后续读图使用原始裁剪</figcaption></figure>
            </div>
            <code>整图归一化框: {{ candidate.box.join(', ') }}</code>
            <small v-if="regionResult.detection_method === 'vlm'">{{ candidate.shared_axes_group ? `共用坐标轴组：${candidate.shared_axes_group}` : '未标记共用坐标轴' }}</small>
            <small v-if="candidate.chart_types?.length">图表类型：{{ candidate.chart_types.join(' + ') }}</small>
            <small>{{ candidate.source }}<template v-if="candidate.review_required"> · 边界待确认</template><template v-if="candidate.review_flags?.length"> · 模型标记：{{ candidate.review_flags.join('、') }}</template><template v-else-if="regionResult.detection_method === 'vlm'"> · 无模型复核标记</template></small>
            <small v-if="candidate.box[0] === 0 && candidate.box[1] === 0 && candidate.box[2] === 1 && candidate.box[3] === 1" class="whole-warning">{{ regionResult.is_composite ? '全图候选：后续按此框裁剪；当前框仍需用户选取。' : '单图完整框：已保留原始裁剪并生成增强图，供后续读图。' }}</small>
             <small v-if="candidate.crop_margin_clamped">留白超出原图边界，裁剪已安全夹紧；这是留白说明，不代表子图内容被截断。</small>
             <small v-if="candidate.crop_review_flags?.length">裁剪检查标记：{{ candidate.crop_review_flags.join('、') }}</small>
            <small v-if="candidate.crop_artifact">子图裁剪和预览已保存。</small>
             <button v-if="candidate.crop_artifact" class="ghost path-copy" @click.stop="copyCropAbsolutePath(candidate.crop_artifact.crop_absolute_path, `candidate:${regionKey(candidate, page)}`)">{{ cropPathCopyState[`candidate:${regionKey(candidate, page)}`]?.copied ? '已复制绝对路径' : '复制子图绝对路径' }}</button>
             <small v-if="cropPathCopyState[`candidate:${regionKey(candidate, page)}`]?.message" role="status">{{ cropPathCopyState[`candidate:${regionKey(candidate, page)}`].message }}</small>
             <button class="ghost read-region" :disabled="loading" @click="readRegion(candidate, page)">{{ loading && selectedRegion === regionKey(candidate, page) ? '读取中…' : (candidate.review_required ? '确认候选并读取' : '读取此候选') }}</button>
          </div>
        </div>
      </article>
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
