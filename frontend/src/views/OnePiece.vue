<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { defaultProviderId } from '../store'

const API = '/api/chart-upload'
const POST_TIMEOUT_MS = 240000

let seq = 0
let customSeq = 0
const images = ref([])
const activeId = ref(null)
const sourceFile = ref(null)
const dragOver = ref(false)
const notice = ref('')
let noticeTimer = null

const drawing = ref(false)
const draft = ref(null)
const drawStart = ref(null)

const WHOLE = 'whole'

const active = computed(() => images.value.find((i) => i.id === activeId.value) || null)
const activeIndex = computed(() => images.value.findIndex((i) => i.id === activeId.value))
const unit = computed(() => {
  const img = active.value
  return img ? img.units[img.panelKey] || null : null
})

const result = computed(() => unit.value?.result || null)
const busy = computed(() => unit.value?.status === 'reading')
const error = computed(() => unit.value?.error || '')
const compareBusy = computed(() => !!unit.value?.compareBusy)
const compareRows = computed(() => unit.value?.compareRows || null)
const compareMeta = computed(() => unit.value?.compareMeta || null)
const compareError = computed(() => unit.value?.compareError || '')

const currentPanel = computed(() => {
  const img = active.value
  if (!img || img.panelKey === WHOLE) return null
  return img.panels.find((p) => panelKeyOf(p) === img.panelKey) || null
})
const detecting = computed(() => active.value?.panelsStatus === 'detecting')

const naturalAspect = computed(() => {
  const n = active.value?.natural
  return n && n.w > 0 && n.h > 0 ? n.w / n.h : 4 / 3
})

function boxAspect(box) {
  if (!Array.isArray(box) || box.length !== 4) return naturalAspect.value
  const w = Math.max(box[2] - box[0], 0.02)
  const h = Math.max(box[3] - box[1], 0.02)
  return (w * naturalAspect.value) / h
}

const previewAspect = computed(() =>
  currentPanel.value ? boxAspect(currentPanel.value.box) : naturalAspect.value,
)

/** 用最大宽度控制高度上限，保证容器宽高比始终等于图片比例（框选坐标才准） */
const previewStyle = computed(() => {
  const aspect = previewAspect.value
  const width = Math.max(260, Math.round(520 * aspect))
  return {
    aspectRatio: String(aspect),
    maxWidth: `${Math.min(width, 900)}px`,
  }
})

const points = computed(() => result.value?.chart?.points || [])
const haveCount = computed(() => points.value.filter((p) => p.value != null).length)
const pieCount = computed(() => (result.value?.chart?.pies || []).length)
const doneCount = computed(
  () => images.value.filter((i) => Object.values(i.units).some((u) => u.status === 'done')).length,
)
const isPieChart = computed(() => isPie(result.value?.chart?.chart_type))
const maxAbs = computed(() => {
  const rows = compareRows.value || []
  const list = []
  rows.forEach((r) => {
    if (typeof r.imageValue === 'number') list.push(Math.abs(r.imageValue))
    if (typeof r.sourceValue === 'number') list.push(Math.abs(r.sourceValue))
  })
  const m = Math.max(...list, 0)
  return m > 0 ? m : 1
})

function isPie(type) {
  const s = String(type || '').toLowerCase()
  return s.includes('pie') || s.includes('饼')
}

function normalizeType(t) {
  const s = String(t || '').toLowerCase()
  if (s.includes('pie') || s.includes('饼')) return '饼图'
  if (s.includes('scatter') || s.includes('bubble') || s.includes('散点')) return '散点/气泡图'
  if (s.includes('line') || s.includes('折线')) return '折线图'
  if (s.includes('bar') || s.includes('柱')) return '柱状图'
  if (s.includes('heatmap') || s.includes('heat') || s.includes('热')) return '热图'
  if (s.includes('chord') || s.includes('弦')) return '弦图'
  if (s.includes('network') || s.includes('网络')) return '网络图'
  if (s.includes('violin') || s.includes('小提琴')) return '小提琴图'
  return t
}

function panelType(p) {
  const types = p.chart_types || []
  if (!types.length) return p.custom ? '手动框选' : '图表'
  return normalizeType(types[0])
}

function finiteNum(v) {
  return typeof v === 'number' && Number.isFinite(v)
}

function showNotice(msg) {
  notice.value = msg
  if (noticeTimer) clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => (notice.value = ''), 2600)
}

function newUnit() {
  return {
    status: 'idle',
    tried: 0,
    result: null,
    error: '',
    compareRows: null,
    compareMeta: null,
    compareError: '',
    compareBusy: false,
  }
}

function panelKeyOf(p) {
  return 'panel:' + p.id
}

function ensureUnit(img, key) {
  if (!img.units[key]) img.units[key] = newUnit()
  return img.units[key]
}

function panelStatus(img, p) {
  return img.units[panelKeyOf(p)]?.status || 'idle'
}

function imageStatus(img) {
  return img.units[img.panelKey]?.status || 'idle'
}

function isPanelOn(p) {
  return active.value?.panelKey === panelKeyOf(p)
}

/** 归一化框 -> 容器内绝对定位样式 */
function boxStyle(box) {
  if (!Array.isArray(box) || box.length !== 4) return { display: 'none' }
  const [x1, y1, x2, y2] = box
  return {
    left: `${x1 * 100}%`,
    top: `${y1 * 100}%`,
    width: `${(x2 - x1) * 100}%`,
    height: `${(y2 - y1) * 100}%`,
  }
}

/** 把原图放大平移，使裁剪框正好铺满容器（容器宽高比已与裁剪框一致） */
function cropInner(box) {
  if (!Array.isArray(box) || box.length !== 4) return {}
  const [x1, y1, x2, y2] = box
  const w = Math.max(x2 - x1, 0.02)
  const h = Math.max(y2 - y1, 0.02)
  return {
    position: 'absolute',
    width: `${100 / w}%`,
    height: `${100 / h}%`,
    left: `${(-x1 / w) * 100}%`,
    top: `${(-y1 / h) * 100}%`,
    maxWidth: 'none',
    maxHeight: 'none',
  }
}

function cardImgHeight(box) {
  const aspect = boxAspect(box)
  return Math.round(Math.min(118, Math.max(56, 108 / aspect)))
}

function openPicker() {
  document.getElementById('op-file-input')?.click()
}

function addFiles(fileList) {
  const list = Array.from(fileList || []).filter((f) => /image\/(png|jpe?g)/.test(f.type))
  if (!list.length) {
    showNotice('请选择 PNG 或 JPG 图片')
    return
  }
  let firstNew = null
  let skipped = 0
  for (const f of list) {
    const key = `${f.name}|${f.size}|${f.lastModified}`
    if (images.value.some((i) => i.key === key)) {
      skipped++
      continue
    }
    const item = {
      id: ++seq,
      key,
      file: f,
      name: f.name,
      url: URL.createObjectURL(f),
      natural: { w: 0, h: 0 },
      panels: [],
      panelsStatus: 'idle',
      panelsError: '',
      panelKey: WHOLE,
      units: { [WHOLE]: newUnit() },
    }
    images.value.push(item)
    if (!firstNew) firstNew = item
  }
  if (firstNew) activeId.value = firstNew.id
  if (skipped) showNotice(`已跳过 ${skipped} 张重复图片`)
}

function onInputChange(e) {
  addFiles(e.target.files)
  e.target.value = ''
}

function onDrop(e) {
  dragOver.value = false
  addFiles(e.dataTransfer.files)
}

function onImgLoad(e) {
  const img = active.value
  if (!img) return
  const el = e.target
  if (el.naturalWidth && el.naturalHeight) {
    img.natural = { w: el.naturalWidth, h: el.naturalHeight }
  }
}

function selectImage(id) {
  if (activeId.value === id) return
  activeId.value = id
  drawing.value = false
  draft.value = null
  notice.value = ''
}

function selectPanel(p) {
  const img = active.value
  if (!img) return
  const key = p ? panelKeyOf(p) : WHOLE
  if (img.panelKey === key) return
  img.panelKey = key
  ensureUnit(img, key)
  drawing.value = false
  draft.value = null
  notice.value = ''
}

function releaseImg(item) {
  if (item?.url) URL.revokeObjectURL(item.url)
}

function removeImage(id) {
  const idx = images.value.findIndex((i) => i.id === id)
  if (idx < 0) return
  releaseImg(images.value[idx])
  images.value.splice(idx, 1)
  if (activeId.value === id) {
    const next = images.value[idx] || images.value[idx - 1] || null
    activeId.value = next ? next.id : null
  }
}

function clearAll() {
  images.value.forEach(releaseImg)
  images.value = []
  activeId.value = null
  sourceFile.value = null
  notice.value = ''
  drawing.value = false
  draft.value = null
}

function openFullImage() {
  if (active.value?.url) window.open(active.value.url, '_blank')
}

function providerId() {
  return defaultProviderId.value || 'ecloud'
}

async function postOnce(endpoint, form) {
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), POST_TIMEOUT_MS)
  try {
    const res = await fetch(API + endpoint, { method: 'POST', body: form, signal: ctrl.signal })
    const body = await res.json().catch(() => null)
    if (!res.ok) throw new Error(body?.error || `请求失败（HTTP ${res.status}）`)
    return body
  } finally {
    clearTimeout(timer)
  }
}

/** 让视觉模型切分整图里的子图，结果以卡片列表呈现供挑选 */
async function detectPanels() {
  const img = active.value
  if (!img || img.panelsStatus === 'detecting') return
  img.panelsStatus = 'detecting'
  img.panelsError = ''
  try {
    const form = new FormData()
    form.append('file', img.file)
    form.append('provider_id', providerId())
    const body = await postOnce('/regions', form)
    const cands = Array.isArray(body.candidates) ? body.candidates : []
    const panels = cands
      .filter((c) => Array.isArray(c.box) && c.box.length === 4)
      .map((c, idx) => ({
        id: String(c.id || idx + 1),
        label: c.label || String(idx + 1),
        box: c.box,
        chart_types: c.chart_types || [],
        review_flags: c.review_flags || [],
        custom: false,
      }))
    // 旧的面板缓存已失效，清掉避免 id 错位
    Object.keys(img.units).forEach((key) => {
      if (key !== WHOLE) delete img.units[key]
    })
    img.panels = panels
    img.panelKey = WHOLE
    img.panelsStatus = 'done'
    showNotice(
      panels.length > 1
        ? `检测到 ${panels.length} 个子图，点卡片选择要识别的那一个`
        : '未检测到多个子图，按整图识别；也可用「手动框选」自己框一个区域',
    )
  } catch (e) {
    img.panelsStatus = 'error'
    img.panelsError = e.name === 'AbortError' ? '子图检测超时，请重试' : e.message || '子图检测失败'
  }
}

function startManualDraw() {
  const img = active.value
  if (!img) return
  img.panelKey = WHOLE
  drawing.value = true
  draft.value = null
  drawStart.value = null
  showNotice('在原图上按住拖出一个矩形，松开即生成一个自选子图')
}

function cancelDraw() {
  drawing.value = false
  draft.value = null
  drawStart.value = null
}

function clamp01(v) {
  return Math.min(1, Math.max(0, v))
}

function startDraw(e) {
  if (!drawing.value) return
  const rect = e.currentTarget.getBoundingClientRect()
  drawStart.value = {
    x: clamp01((e.clientX - rect.left) / rect.width),
    y: clamp01((e.clientY - rect.top) / rect.height),
  }
  draft.value = [drawStart.value.x, drawStart.value.y, drawStart.value.x, drawStart.value.y]
  e.preventDefault()
}

function moveDraw(e) {
  if (!drawing.value || !drawStart.value) return
  const rect = e.currentTarget.getBoundingClientRect()
  const x = clamp01((e.clientX - rect.left) / rect.width)
  const y = clamp01((e.clientY - rect.top) / rect.height)
  const s = drawStart.value
  draft.value = [Math.min(s.x, x), Math.min(s.y, y), Math.max(s.x, x), Math.max(s.y, y)]
}

function endDraw() {
  const img = active.value
  drawStart.value = null
  if (!img || !draft.value) return
  const [x1, y1, x2, y2] = draft.value
  if (x2 - x1 < 0.02 || y2 - y1 < 0.02) {
    draft.value = null
    return
  }
  customSeq++
  const panel = {
    id: `custom-${customSeq}`,
    label: `自选${customSeq}`,
    box: draft.value.map((v) => Math.round(v * 10000) / 10000),
    chart_types: [],
    review_flags: [],
    custom: true,
  }
  img.panels = [...img.panels, panel]
  img.panelKey = panelKeyOf(panel)
  ensureUnit(img, img.panelKey)
  drawing.value = false
  draft.value = null
  showNotice(`已生成${panel.label}，点「识别此图」开始识别`)
}

function buildCandidate(img) {
  const panel = currentPanel.value
  if (!panel) {
    return { id: String(img.id), box: [0, 0, 1, 1], page: 1, sibling_boxes: [] }
  }
  return {
    id: `panel-${panel.id}`,
    box: panel.box,
    page: 1,
    chart_types: panel.chart_types || [],
    review_flags: panel.review_flags || [],
    sibling_boxes: img.panels.filter((p) => p.id !== panel.id).map((p) => ({ id: p.id, box: p.box })),
  }
}

function buildForm(img, candidate) {
  const form = new FormData()
  form.append('file', img.file)
  form.append('candidate', JSON.stringify(candidate))
  form.append('provider_id', providerId())
  return form
}

async function readOnce(endpoint, img, candidate) {
  return postOnce(endpoint, buildForm(img, candidate))
}

async function runRead() {
  const img = active.value
  const u = unit.value
  if (!img || !u || u.status === 'reading') return
  drawing.value = false
  const candidate = buildCandidate(img)
  u.status = 'reading'
  u.error = ''
  u.result = null
  u.tried = 0
  u.compareRows = null
  u.compareMeta = null
  u.compareError = ''
  let lastErr = null
  try {
    for (let attempt = 0; attempt < 3; attempt++) {
      u.tried = attempt + 1
      try {
        let body = await readOnce('/general/read', img, candidate)
        // 饼图走多饼图端点：一格里并排两张饼图时两都会读出来
        if (isPie(body.chart?.chart_type)) body = await readOnce('/general/pie-multi-read', img, candidate)
        u.result = body
        lastErr = null
        if (Array.isArray(body.chart?.warnings) && body.chart.warnings.length) {
          showNotice(body.chart.warnings.join('；'))
        }
        break
      } catch (e) {
        lastErr = e
      }
    }
    if (lastErr) throw lastErr
    u.status = 'done'
  } catch (e) {
    u.status = 'error'
    u.error = e.name === 'AbortError' ? '请求超时，请重试' : e.message || '读取失败'
  }
}

function normalizeCompareRows(rows) {
  return rows.map((r) => {
    const imgVal = r.image_value
    const src = r.source_value
    let absError = null
    let relError = null
    if (finiteNum(imgVal) && finiteNum(src)) {
      absError = imgVal - src
      if (Math.abs(src) >= 1e-9) relError = Math.abs(imgVal - src) / Math.abs(src)
    }
    return {
      category: r.category,
      series: r.series || '',
      imageValue: finiteNum(imgVal) ? imgVal : null,
      sourceValue: finiteNum(src) ? src : null,
      sourceCategory: r.source_category ?? null,
      absError,
      relError,
      status: r.status,
    }
  })
}

async function runCompare() {
  const u = unit.value
  if (!u || !u.result) {
    showNotice('请先识别当前图')
    return
  }
  if (!sourceFile.value) {
    showNotice('请先选择源表')
    return
  }
  u.compareBusy = true
  u.compareError = ''
  u.compareRows = null
  u.compareMeta = null
  try {
    const chart = u.result.chart
    if (isPie(chart.chart_type)) {
      const proposalForm = new FormData()
      proposalForm.append('source', sourceFile.value)
      proposalForm.append('chart', JSON.stringify(chart))
      const proposal = await postOnce('/general/pie-proposal', proposalForm)
      const rule = { ...proposal }
      delete rule.reason
      delete rule.uncertain

      const compareForm = new FormData()
      compareForm.append('source', sourceFile.value)
      compareForm.append('chart', JSON.stringify(chart))
      compareForm.append('rule', JSON.stringify(rule))
      compareForm.append('tolerance', '0.08')
      const out = await postOnce('/general/pie-compare', compareForm)
      u.compareMeta = {
        correct: out.score.correct,
        total: out.score.total,
        accuracy: out.score.accuracy,
        toleranceLabel: '相对误差容限 8%',
      }
      u.compareRows = normalizeCompareRows(out.rows)
    } else {
      const compareForm = new FormData()
      compareForm.append('source', sourceFile.value)
      compareForm.append('chart', JSON.stringify(chart))
      compareForm.append('tolerance', '0.08')
      const panel = currentPanel.value
      compareForm.append('panel_label', panel ? panel.label || '' : '')
      const out = await postOnce('/general/auto-compare', compareForm)
      u.compareMeta = {
        correct: out.within,
        total: out.matched,
        accuracy: out.accuracy,
        unread: out.unread || 0,
        unpaired: out.unpaired || 0,
        toleranceLabel: `相对误差容限 8%，量程 5% 以内按绝对误差判定${out.abs_floor ? `（±${out.abs_floor}）` : ''}`,
      }
      u.compareRows = normalizeCompareRows(out.rows)
    }
  } catch (e) {
    u.compareError = e.name === 'AbortError' ? '请求超时，请重试' : e.message || '对比失败'
  } finally {
    u.compareBusy = false
  }
}

function pickSource(files) {
  const f = Array.from(files || []).find((x) => /\.(xlsx|xlsm|csv)$/i.test(x.name))
  if (!f) {
    showNotice('请选择 XLSX、XLSM 或 CSV 源表')
    return
  }
  sourceFile.value = f
  const u = unit.value
  if (u) {
    u.compareRows = null
    u.compareMeta = null
    u.compareError = ''
  }
}

function reset() {
  clearAll()
}

function triggerDownload(filename, text) {
  const blob = new Blob(['﻿', text], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
}

function csvCell(v) {
  const s = String(v)
  return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s
}

function baseName() {
  const n = active.value?.name || 'image'
  const stem = n.replace(/\.[^.]+$/, '').replace(/[\\/:*?"<>|]/g, '_')
  const panel = currentPanel.value
  return panel ? `${stem}_${String(panel.label || panel.id).replace(/[\\/:*?"<>|]/g, '_')}` : stem
}

function downloadCsv() {
  triggerDownload(`one_piece_${baseName()}_readings.csv`, result.value.chart_csv)
}

function downloadCompareCsv() {
  const header = ['类别', '系列', '图读值', '源表值', '绝对误差(图-源)', '相对误差', '状态']
  const lines = compareRows.value.map((r) =>
    [
      r.category,
      r.series,
      r.imageValue ?? '',
      r.sourceValue ?? '',
      r.absError ?? '',
      r.relError == null ? '' : r.relError.toFixed(6),
      r.status,
    ].map(csvCell).join(','))
  triggerDownload(`one_piece_${baseName()}_comparison.csv`, [header.join(','), ...lines].join('\n'))
}

function statusClass(status) {
  const s = String(status || '')
  if (s.includes('符合') || s === 'matched') return 'st-ok'
  if (s.includes('差异') || s === 'different') return 'st-bad'
  if (s.includes('未读出') || s.includes('无该类')) return 'st-mute'
  return 'st-warn'
}

function statusText(st, tried) {
  if (st === 'reading') return `识别中…（第 ${tried} 次）`
  if (st === 'done') return '已识别'
  if (st === 'error') return '识别失败'
  return '待识别'
}

function fmtNumber(v, digits = 4) {
  if (v == null) return '—'
  const abs = Math.abs(v)
  if (abs >= 1000) return v.toLocaleString('en-US', { maximumFractionDigits: 2 })
  if (abs >= 1) return v.toFixed(Math.min(2, digits))
  return v.toFixed(digits)
}

function fmtAbs(v) {
  if (v == null) return '—'
  const sign = v > 0 ? '+' : ''
  return sign + fmtNumber(v)
}

function fmtRel(v) {
  return v == null ? '—' : (v * 100).toFixed(2) + '%'
}

function barWidth(v) {
  if (typeof v !== 'number') return '0%'
  return Math.min(100, (Math.abs(v) / maxAbs.value) * 100) + '%'
}

onBeforeUnmount(() => {
  images.value.forEach(releaseImg)
  if (noticeTimer) clearTimeout(noticeTimer)
})
</script>

<template>
  <div class="one-piece">
    <section class="card op-card">
      <div class="op-head">
        <div>
          <h2>一键通用图识别</h2>
          <p>一次可拖入多张图，点缩略图切换；一张图里含多个子图时先「检测子图」，再在子图卡片里挑一个识别（卡片就是实际送入识别的裁剪结果）。框不准可「手动框选」自己画一个区域。</p>
        </div>
      </div>

      <!-- 图片区 -->
      <div
        class="img-shell"
        :class="{ over: dragOver }"
        @dragover.prevent="dragOver = true"
        @dragleave.prevent="dragOver = false"
        @drop.prevent="onDrop">
        <div v-if="!images.length" class="img-empty" @click="openPicker">
          <div class="img-empty-icon">＋</div>
          <strong>点击选择或拖入图片（可多选）</strong>
          <span>支持 PNG / JPG，单图含多子图也能拆开识别</span>
        </div>

        <div v-else class="multi">
          <!-- 图片缩略图 -->
          <div class="thumb-strip">
            <button
              v-for="(im, idx) in images"
              :key="im.id"
              class="thumb"
              :class="['s-' + imageStatus(im), { active: im.id === activeId }]"
              :title="im.name"
              @click="selectImage(im.id)">
              <img :src="im.url" :alt="im.name" />
              <span class="thumb-idx">{{ idx + 1 }}</span>
              <i class="dot" :class="imageStatus(im)"></i>
            </button>
            <button class="thumb add" title="添加图片" @click="openPicker">＋</button>
          </div>

          <!-- 子图卡片列表 -->
          <div class="panel-block">
            <div class="panel-head">
              <span class="panel-title">子图列表</span>
              <span class="panel-sub">共 {{ active.panels.length }} 个{{ active.panels.length ? '，点卡片切换' : '' }}</span>
              <button class="btn-mini" :disabled="busy || detecting" @click="detectPanels">
                {{ detecting ? '检测中…' : active.panels.length ? '重新检测' : '检测子图' }}
              </button>
              <button class="btn-mini" :class="{ 'on-mini': drawing }" :disabled="busy" @click="drawing ? cancelDraw() : startManualDraw()">
                {{ drawing ? '取消框选' : '手动框选' }}
              </button>
            </div>

            <div class="card-strip">
              <button class="panel-card" :class="{ on: active.panelKey === WHOLE }" @click="selectPanel(null)">
                <div class="card-img" :style="{ height: '72px' }">
                  <img :src="active.url" alt="整图" />
                </div>
                <div class="card-meta">
                  <b>整图</b>
                  <i class="dot" :class="active.units[WHOLE]?.status || 'idle'"></i>
                </div>
              </button>

              <button
                v-for="(p, j) in active.panels"
                :key="p.id"
                class="panel-card"
                :class="{ on: isPanelOn(p) }"
                :title="`${p.label || j + 1} · ${panelType(p)}`"
                @click="selectPanel(p)">
                <div class="card-img" :style="{ height: cardImgHeight(p.box) + 'px' }">
                  <div class="card-crop">
                    <img :src="active.url" :style="cropInner(p.box)" alt="" />
                  </div>
                </div>
                <div class="card-meta">
                  <b>{{ p.label || j + 1 }}</b>
                  <span class="card-type">{{ panelType(p) }}</span>
                  <i class="dot" :class="panelStatus(active, p)"></i>
                </div>
              </button>

              <div v-if="!active.panels.length" class="card-empty">
                还没有子图。点「检测子图」让 AI 切分，或用「手动框选」自己框一块区域。
              </div>
            </div>
          </div>

          <!-- 当前预览：子图裁剪或整图 -->
          <div class="preview-wrap">
            <div class="preview" :style="previewStyle">
              <img
                v-if="!currentPanel"
                :src="active.url"
                class="pv-img"
                alt="输入图片"
                @load="onImgLoad"
                @click="drawing ? null : openFullImage()" />
              <div v-else class="pv-crop">
                <img :src="active.url" :style="cropInner(currentPanel.box)" alt="子图裁剪" @load="onImgLoad" />
              </div>

              <div
                v-if="drawing"
                class="draw-layer"
                @pointerdown="startDraw"
                @pointermove="moveDraw"
                @pointerup="endDraw"
                @pointercancel="cancelDraw"
                @pointerleave="endDraw">
                <div v-if="draft" class="draw-box" :style="boxStyle(draft)"></div>
                <span v-if="!draft" class="draw-tip">按住鼠标拖出一个矩形，框住要识别的区域</span>
              </div>
            </div>

            <div class="img-bar">
              <span class="img-name" :title="active.name">{{ active.name }}</span>
              <span class="img-state" :class="{ ok: unit?.status === 'done', err: unit?.status === 'error' }">
                {{ currentPanel ? `${currentPanel.label || currentPanel.id} 子图：` : '整图：' }}{{ statusText(unit?.status, unit?.tried) }}
              </span>
              <span class="img-count">第 {{ activeIndex + 1 }} / {{ images.length }} 张</span>
              <button class="btn-mini" @click="openFullImage">查看原图</button>
              <button class="btn-mini primary-mini" :disabled="busy || detecting || drawing" @click="runRead">
                {{ result ? '重新识别' : '识别此图' }}
              </button>
              <button class="btn-mini" :disabled="busy" @click="removeImage(active.id)">移除</button>
            </div>
          </div>
        </div>

        <input
          id="op-file-input"
          type="file"
          accept="image/png,image/jpeg"
          multiple
          hidden
          @change="onInputChange" />
      </div>

      <div v-if="images.length" class="strip-hint">
        <span class="dot-key"><i class="dot idle"></i>待识别</span>
        <span class="dot-key"><i class="dot reading"></i>识别中</span>
        <span class="dot-key"><i class="dot done"></i>已识别</span>
        <span class="dot-key"><i class="dot error"></i>失败</span>
        <span class="strip-note">已识别 {{ doneCount }} / {{ images.length }} 张</span>
      </div>

      <div v-if="active?.panelsError" class="op-error"><span>{{ active.panelsError }}</span></div>
      <div v-if="notice" class="op-error"><span>{{ notice }}</span></div>
      <div v-if="detecting" class="op-state"><span class="spinner"></span> AI 正在切分 {{ active.name }} 的子图，请稍候…</div>
      <div v-else-if="busy" class="op-state">
        <span class="spinner"></span> AI 正在识别{{ currentPanel ? `子图 ${currentPanel.label || currentPanel.id}` : '整图' }}，请稍候…
      </div>
      <div v-if="error" class="op-error">
        <span>{{ error }}</span>
        <button class="ghost" @click="runRead">重试</button>
      </div>

      <div v-if="active && !result && !busy && !error && !detecting" class="op-hint">
        {{ currentPanel ? `已选中子图「${currentPanel.label || currentPanel.id}」，` : '' }}点上方「识别此图」开始识别并生成数据。
      </div>

      <!-- 识图结果 -->
      <div v-if="result" class="op-result">
        <div class="result-head">
          <div class="chips">
            <span v-if="currentPanel" class="chip panel">子图 {{ currentPanel.label || currentPanel.id }}</span>
            <span class="chip type">{{ normalizeType(result.chart.chart_type) }}</span>
            <span v-if="pieCount > 1" class="chip pies">含 {{ pieCount }} 张饼图</span>
            <span class="chip">共 {{ points.length }} 项</span>
            <span class="chip ok">读值 {{ haveCount }} 项</span>
          </div>
          <div class="head-actions">
            <button class="ghost sm" @click="downloadCsv">下载识图 CSV</button>
            <button class="ghost sm" @click="runRead">重新识别</button>
            <button class="ghost sm" @click="reset">清空全部</button>
          </div>
        </div>

        <div class="table-wrap excel">
          <table class="excel-table">
            <thead>
              <tr>
                <th class="c-idx">#</th>
                <th>类别</th>
                <th>所属</th>
                <th class="c-num">数值</th>
                <th>单位</th>
                <th>来源</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(p, i) in points" :key="i">
                <td class="c-idx">{{ i + 1 }}</td>
                <td>{{ p.category }}</td>
                <td class="c-dim">{{ p.series || (currentPanel ? currentPanel.label || currentPanel.id : '整图') }}</td>
                <td class="c-num mono">{{ p.value == null ? '未知' : fmtNumber(p.value) }}</td>
                <td class="c-dim">{{ p.unit }}</td>
                <td><span class="tag" :class="p.value_source === 'printed' ? 'tag-solid' : 'tag-line'">{{ p.value_source }}</span></td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- 源表对比 -->
        <div class="cmp-block">
          <div class="cmp-head">
            <h3>源表对比</h3>
            <div class="src-line">
              <button class="ghost sm" :disabled="compareBusy" @click="$refs.sourceInput.click()">
                {{ sourceFile ? '更换源表' : '选择源表' }}
              </button>
              <span class="src-name" :title="sourceFile?.name">{{ sourceFile ? sourceFile.name : '未选择（XLSX / XLSM / CSV）' }}</span>
              <button class="primary sm" :disabled="compareBusy || !sourceFile" @click="runCompare">
                {{ compareBusy ? '对比中…' : '开始对比' }}
              </button>
              <button v-if="compareRows" class="ghost sm" @click="downloadCompareCsv">下载对比 CSV</button>
              <input ref="sourceInput" type="file" accept=".xlsx,.xlsm,.csv" hidden @change="pickSource($event.target.files)" />
            </div>
          </div>

          <div v-if="compareError" class="op-error cmp-error"><span>{{ compareError }}</span></div>

          <div v-if="compareRows" class="compare-result">
            <div v-if="compareMeta" class="cmp-meta">
              <span class="score" :class="compareMeta.matched && compareMeta.correct === compareMeta.matched ? 'ok' : ''">
                符合 {{ compareMeta.correct }} / {{ compareMeta.total }} 项
                <em v-if="compareMeta.accuracy != null">（一致率 {{ (compareMeta.accuracy * 100).toFixed(1) }}%）</em>
              </span>
              <span v-if="compareMeta.unread || compareMeta.unpaired" class="skipped">
                未计入：图未读出 {{ compareMeta.unread || 0 }} 项、源表无对应 {{ compareMeta.unpaired || 0 }} 项
              </span>
              <span class="tol">{{ compareMeta.toleranceLabel }}</span>
            </div>

            <div class="table-wrap excel">
              <table class="excel-table">
                <thead>
                  <tr>
                    <th class="c-idx">#</th>
                    <th>类别</th>
                    <th>系列</th>
                    <th class="c-num">图读值</th>
                    <th class="c-num">源表值</th>
                    <th class="c-num">绝对误差</th>
                    <th class="c-num">相对误差</th>
                    <th class="c-vis">对比</th>
                    <th>状态</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(r, i) in compareRows" :key="i">
                    <td class="c-idx">{{ i + 1 }}</td>
                    <td>{{ r.category }}</td>
                    <td class="c-dim">{{ r.series }}</td>
                    <td class="c-num mono">{{ fmtNumber(r.imageValue) }}</td>
                    <td class="c-num mono">
                      {{ fmtNumber(r.sourceValue) }}
                      <em v-if="r.sourceCategory != null" class="snap-hint">取自 {{ fmtNumber(r.sourceCategory) }}</em>
                    </td>
                    <td class="c-num mono" :class="r.absError ? 'delta' : ''">{{ fmtAbs(r.absError) }}</td>
                    <td class="c-num mono" :class="r.relError != null && r.relError > 0.08 ? 'bad' : ''">{{ fmtRel(r.relError) }}</td>
                    <td class="c-vis">
                      <div class="mbars">
                        <i class="mb-img" :style="{ width: barWidth(r.imageValue) }"></i>
                        <i class="mb-src" :style="{ width: barWidth(r.sourceValue) }"></i>
                      </div>
                    </td>
                    <td><span class="badge" :class="statusClass(r.status)">{{ r.status }}</span></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p class="mb-legend"><i class="mb-img"></i>图读值 <i class="mb-src"></i>源表值</p>
          </div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.one-piece { width: 100%; max-width: 980px; margin: 0 auto; box-sizing: border-box; }
.op-card { padding: 22px 24px 24px; }
.op-head h2 { margin: 0 0 6px; font-size: 18px; }
.op-head p { margin: 0 0 16px; font-size: 12.5px; color: var(--muted); line-height: 1.6; }

/* 图片区 */
.img-shell {
  border: 1.5px dashed var(--border); border-radius: 12px;
  background: var(--surface-2); transition: border-color .15s, background .15s;
}
.img-shell.over { border-color: var(--primary); background: var(--primary-soft); }
.img-empty {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px;
  padding: 40px 16px; cursor: pointer;
}
.img-empty-icon {
  width: 34px; height: 34px; border-radius: 50%; display: grid; place-items: center;
  background: var(--surface); border: 1px solid var(--border); color: var(--primary);
  font-size: 18px; margin-bottom: 2px;
}
.img-empty strong { font-size: 14px; }
.img-empty span { font-size: 12px; color: var(--muted); }

.multi { padding: 10px; }

/* 图片缩略图条 */
.thumb-strip { display: flex; align-items: center; gap: 8px; padding: 2px 2px 10px; overflow-x: auto; }
.thumb {
  position: relative; flex: 0 0 auto; width: 76px; height: 58px; padding: 0;
  border: 2px solid transparent; border-radius: 8px; background: #fff;
  cursor: pointer; overflow: hidden; box-shadow: 0 1px 2px rgba(16,24,40,.06);
}
.thumb img { display: block; width: 100%; height: 100%; object-fit: cover; }
.thumb:hover { border-color: var(--primary-line, #cddff5); }
.thumb.active { border-color: var(--primary); box-shadow: 0 0 0 3px var(--primary-soft); }
.thumb.s-reading { opacity: .75; }
.thumb.s-error { border-color: rgba(239,68,68,.55); }
.thumb-idx {
  position: absolute; left: 3px; top: 3px; min-width: 15px; height: 15px; padding: 0 4px;
  border-radius: 8px; background: rgba(17,24,39,.62); color: #fff;
  font-size: 10px; line-height: 15px; text-align: center;
}
.dot {
  position: absolute; right: 4px; bottom: 4px; width: 8px; height: 8px; border-radius: 50%;
  background: #98a2b3; border: 1.5px solid #fff; box-sizing: content-box; flex: 0 0 auto;
}
.dot.reading { background: var(--primary); animation: pulse 1s ease-in-out infinite; }
.dot.done { background: #22c55e; }
.dot.error { background: #ef4444; }
@keyframes pulse { 50% { opacity: .35; } }
.thumb.add {
  display: grid; place-items: center; width: 58px; height: 58px;
  border: 1.5px dashed var(--border); background: var(--surface);
  color: var(--primary); font-size: 18px;
}
.thumb.add:hover { border-color: var(--primary); background: var(--primary-soft); }

/* 子图卡片列表 */
.panel-block { border-top: 1px solid var(--border); padding-top: 10px; }
.panel-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; padding: 0 2px 8px; }
.panel-title { font-size: 12.5px; font-weight: 700; color: var(--text); }
.panel-sub { font-size: 11.5px; color: var(--muted); margin-right: auto; }

.card-strip {
  display: flex; align-items: flex-end; gap: 10px;
  padding: 2px 2px 10px; overflow-x: auto;
}
.panel-card {
  flex: 0 0 auto; display: flex; flex-direction: column; gap: 0;
  padding: 0; border: 1.5px solid var(--border); border-radius: 10px;
  background: #fff; cursor: pointer; overflow: hidden;
  transition: border-color .15s, box-shadow .15s;
  box-shadow: 0 1px 2px rgba(16,24,40,.05);
}
.panel-card:hover { border-color: var(--primary-line, #cddff5); }
.panel-card.on { border-color: var(--primary); box-shadow: 0 0 0 3px var(--primary-soft); }
.card-img {
  width: 112px; overflow: hidden; background: #fff;
  display: flex; align-items: center; justify-content: center;
}
.card-img > img { display: block; width: 100%; height: 100%; object-fit: cover; }
.card-crop { position: relative; width: 100%; height: 100%; overflow: hidden; }
.card-crop > img { min-width: 100%; }
.card-meta {
  display: flex; align-items: center; gap: 5px;
  padding: 4px 7px 5px; border-top: 1px solid var(--border); background: var(--surface);
  max-width: 112px;
}
.card-meta b { font-size: 12px; color: var(--text); }
.card-meta .dot { position: static; width: 7px; height: 7px; border: none; margin-left: auto; box-sizing: border-box; }
.card-type {
  font-size: 10.5px; color: var(--muted);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.card-empty {
  flex: 0 0 auto; align-self: center; max-width: 320px;
  font-size: 11.5px; color: var(--muted); line-height: 1.6;
  padding: 10px 12px; border: 1px dashed var(--border); border-radius: 8px;
}

/* 预览 */
.preview-wrap { border-top: 1px solid var(--border); padding-top: 10px; }
.preview {
  position: relative; width: 100%; margin: 0 auto;
  overflow: hidden; background: #fff;
  border: 1px solid var(--border); border-radius: 8px;
}
.pv-img { display: block; width: 100%; height: 100%; object-fit: contain; cursor: zoom-in; }
.pv-crop { position: absolute; inset: 0; overflow: hidden; }
.pv-crop > img { display: block; }

.draw-layer { position: absolute; inset: 0; cursor: crosshair; background: rgba(17,24,39,.04); }
.draw-box { position: absolute; border: 2px solid var(--primary); background: rgba(59,111,182,.18); }
.draw-tip {
  position: absolute; left: 50%; top: 10px; transform: translateX(-50%);
  padding: 4px 10px; border-radius: 999px; background: rgba(17,24,39,.72); color: #fff;
  font-size: 11.5px; white-space: nowrap;
}

.img-bar {
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-top: 8px; padding: 0 2px;
  font-size: 12px; color: var(--text-2);
}
.img-name { max-width: 26%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); font-weight: 600; }
.img-state { color: var(--muted); }
.img-state.ok { color: var(--pass, #15803d); }
.img-state.err { color: var(--fail, #dc2626); }
.img-count { color: var(--faint, #98a2b3); }
.btn-mini {
  height: 24px; padding: 0 10px; border-radius: 6px;
  border: 1px solid var(--border); background: var(--surface); color: var(--text-2);
  font-size: 12px; cursor: pointer;
}
.btn-mini:hover { border-color: var(--primary); color: var(--primary); }
.btn-mini:disabled { opacity: .55; cursor: not-allowed; }
.btn-mini.on-mini { border-color: var(--primary); background: var(--primary-soft); color: var(--primary); }
.btn-mini.primary-mini {
  margin-left: auto; border-color: var(--primary); background: var(--primary); color: #fff;
}
.btn-mini.primary-mini:hover { opacity: .9; color: #fff; }

.strip-hint {
  display: flex; flex-wrap: wrap; align-items: center; gap: 14px;
  margin: 8px 2px 0; font-size: 11.5px; color: var(--muted);
}
.dot-key { display: inline-flex; align-items: center; gap: 5px; }
.dot-key .dot { position: static; border: none; box-sizing: border-box; }
.strip-note { margin-left: auto; color: var(--faint, #98a2b3); }

.op-hint {
  margin-top: 14px; padding: 10px 12px; border-radius: 8px;
  background: var(--surface-2); border: 1px dashed var(--border);
  font-size: 12.5px; color: var(--muted);
}

.op-state { display: flex; align-items: center; gap: 8px; margin-top: 14px; font-size: 12.5px; color: var(--primary); }
.spinner {
  width: 12px; height: 12px; border-radius: 50%;
  border: 2px solid var(--primary-soft); border-top-color: var(--primary);
  animation: spin .8s linear infinite;
}
@keyframes spin { to { transform: rotate(360deg); } }
.op-error { display: flex; align-items: center; gap: 12px; margin-top: 14px; font-size: 12.5px; color: var(--fail); }

.op-result { margin-top: 18px; }
.result-head { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-bottom: 10px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; }
.chip {
  font-size: 11.5px; padding: 2px 9px; border-radius: 999px;
  background: var(--surface-2); border: 1px solid var(--border); color: var(--text-2);
}
.chip.type { background: var(--primary-soft); border-color: var(--primary-line); color: var(--primary); font-weight: 600; }
.chip.panel { background: rgba(17,24,39,.06); color: var(--text); font-weight: 600; }
.chip.pies { background: rgba(245,158,11,.14); border-color: rgba(245,158,11,.4); color: #b45309; font-weight: 600; }
.chip.ok { color: var(--pass, #15803d); border-color: rgba(34,197,94,.35); background: rgba(34,197,94,.1); }
.head-actions { margin-left: auto; display: flex; flex-wrap: wrap; gap: 6px; }

/* Excel 表 */
.table-wrap.excel {
  overflow: auto; max-height: 520px; border: 1px solid var(--border); border-radius: 10px;
  background: #fff;
}
.excel-table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 12.5px; }
.excel-table thead th {
  position: sticky; top: 0; z-index: 2;
  background: #f3f5f9; color: var(--text-2); font-weight: 600;
  padding: 8px 10px; text-align: left; white-space: nowrap;
  border-bottom: 1px solid var(--border);
  box-shadow: inset 0 -1px 0 var(--border);
}
.excel-table td { padding: 7px 10px; border-bottom: 1px solid #eef1f5; vertical-align: middle; }
.excel-table tbody tr:nth-child(even) td { background: #fafbfd; }
.excel-table tbody tr:hover td { background: var(--primary-soft); }
.excel-table th.c-num, .excel-table td.c-num { text-align: right; }
.excel-table .c-idx { width: 42px; text-align: right; color: var(--faint, #98a2b3); font-size: 11.5px; }
.excel-table .c-dim { color: var(--muted); }
.excel-table .mono { font-variant-numeric: tabular-nums; font-feature-settings: "tnum"; }
.excel-table td.delta { color: var(--text-2); }
.excel-table td.bad { color: #dc2626; font-weight: 600; }

.tag { font-size: 11px; padding: 1px 7px; border-radius: 5px; white-space: nowrap; }
.tag-solid { background: rgba(59,111,182,.12); color: #2b5aa0; }
.tag-line { border: 1px solid var(--border); color: var(--muted); }

.badge {
  display: inline-block; padding: 2px 9px; border-radius: 999px;
  font-size: 11.5px; font-weight: 600; white-space: nowrap;
}
.st-ok { color: #15803d; background: rgba(34,197,94,.14); }
.st-bad { color: #dc2626; background: rgba(239,68,68,.13); }
.st-warn { color: #b45309; background: rgba(245,158,11,.16); }
.st-mute { color: #6b7280; background: rgba(107,114,128,.12); }

/* 对比区 */
.cmp-block { margin-top: 22px; padding-top: 18px; border-top: 1px solid var(--border); }
.cmp-head { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.cmp-head h3 { margin: 0; font-size: 15px; }
.src-line { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-left: auto; }
.src-name {
  max-width: 240px; font-size: 12px; color: var(--muted);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.cmp-error { margin-top: 12px; }
.compare-result { margin-top: 14px; }
.cmp-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 22px; margin-bottom: 10px; font-size: 12.5px; color: var(--text-2); }
.cmp-meta .score { font-weight: 600; }
.cmp-meta .score.ok { color: #15803d; }
.cmp-meta em { font-style: normal; color: var(--muted); font-weight: 400; }
.cmp-meta .tol { color: var(--muted); }
.cmp-meta .skipped { color: #6b7280; }
.snap-hint { display: block; font-style: normal; font-size: 10.5px; color: #6b7280; }

.c-vis { width: 120px; }
.mbars { display: flex; flex-direction: column; gap: 3px; }
.mbars i, .mb-legend i { display: block; height: 5px; border-radius: 3px; }
.mb-img { background: linear-gradient(90deg, #3b6fb6, #6f9ad6); }
.mb-src { background: linear-gradient(90deg, #c9a227, #e0c062); }
.mb-legend { display: flex; align-items: center; gap: 6px; margin: 8px 2px 0; font-size: 11px; color: var(--muted); }
.mb-legend i { width: 14px; }

.ghost.sm, .primary.sm { height: 26px; padding: 0 10px; font-size: 12px; border-radius: 6px; }
</style>
