<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { defaultProviderId } from '../store'

const API = '/api/chart-upload'
const POST_TIMEOUT_MS = 200000

const file = ref(null)
const imgUrl = ref('')
const sourceFile = ref(null)
const busy = ref(false)
const error = ref('')
const result = ref(null)
const dragOver = ref(false)
const tried = ref(0)

const compareBusy = ref(false)
const compareError = ref('')
const compareRows = ref(null)
const compareMeta = ref(null)

const points = computed(() => result.value?.chart?.points || [])
const haveCount = computed(() => points.value.filter((p) => p.value != null).length)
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
  return t
}

function finiteNum(v) {
  return typeof v === 'number' && Number.isFinite(v)
}

function releaseImg() {
  if (imgUrl.value) {
    URL.revokeObjectURL(imgUrl.value)
    imgUrl.value = ''
  }
}

function pickFile(files) {
  const f = Array.from(files || []).find((x) => /image\/(png|jpe?g)/.test(x.type))
  if (!f) {
    error.value = '请选择 PNG 或 JPG 图片'
    return
  }
  releaseImg()
  file.value = f
  imgUrl.value = URL.createObjectURL(f)
  runRead()
}

function pickSource(files) {
  const f = Array.from(files || []).find((x) => /\.(xlsx|xlsm|csv)$/i.test(x.name))
  if (!f) {
    compareError.value = '请选择 XLSX、XLSM 或 CSV 源表'
    return
  }
  sourceFile.value = f
  compareError.value = ''
  compareRows.value = null
  compareMeta.value = null
}

function onDrop(e) {
  dragOver.value = false
  pickFile(e.dataTransfer.files)
}

function openFullImage() {
  if (imgUrl.value) window.open(imgUrl.value, '_blank')
}

function buildForm() {
  const form = new FormData()
  form.append('file', file.value)
  form.append('candidate', JSON.stringify({ id: 'one-piece', box: [0, 0, 1, 1], page: 1, sibling_boxes: [] }))
  form.append('provider_id', defaultProviderId.value || 'ecloud')
  return form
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

async function readOnce(endpoint) {
  return postOnce(endpoint, buildForm())
}

async function runRead() {
  if (!file.value) return
  busy.value = true
  error.value = ''
  result.value = null
  sourceFile.value = null
  compareRows.value = null
  compareMeta.value = null
  compareError.value = ''
  let lastErr = null
  try {
    for (let attempt = 0; attempt < 3; attempt++) {
      tried.value = attempt + 1
      try {
        let body = await readOnce('/general/read')
        if (isPie(body.chart?.chart_type)) body = await readOnce('/general/pie-read')
        result.value = body
        lastErr = null
        break
      } catch (e) {
        lastErr = e
      }
    }
    if (lastErr) throw lastErr
  } catch (e) {
    error.value = e.name === 'AbortError' ? '请求超时，请重试' : e.message || '读取失败'
  } finally {
    busy.value = false
  }
}

function normalizeCompareRows(rows) {
  return rows.map((r) => {
    const img = r.image_value
    const src = r.source_value
    let absError = null
    let relError = null
    if (finiteNum(img) && finiteNum(src)) {
      absError = img - src
      if (Math.abs(src) >= 1e-9) relError = Math.abs(img - src) / Math.abs(src)
    }
    return {
      category: r.category,
      series: r.series || '',
      imageValue: finiteNum(img) ? img : null,
      sourceValue: finiteNum(src) ? src : null,
      absError,
      relError,
      status: r.status,
    }
  })
}

async function runCompare() {
  if (!result.value) {
    compareError.value = '请先识别图片'
    return
  }
  if (!sourceFile.value) {
    compareError.value = '请先选择源表'
    return
  }
  compareBusy.value = true
  compareError.value = ''
  compareRows.value = null
  compareMeta.value = null
  try {
    const chart = result.value.chart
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
      compareMeta.value = {
        correct: out.score.correct,
        total: out.score.total,
        accuracy: out.score.accuracy,
        toleranceLabel: '相对误差容限 8%',
      }
      compareRows.value = normalizeCompareRows(out.rows)
    } else {
      const compareForm = new FormData()
      compareForm.append('source', sourceFile.value)
      compareForm.append('chart', JSON.stringify(chart))
      compareForm.append('tolerance', '0.05')
      const out = await postOnce('/general/auto-compare', compareForm)
      compareMeta.value = {
        correct: out.within,
        total: out.matched,
        accuracy: out.accuracy,
        toleranceLabel: '相对误差容限 5%',
      }
      compareRows.value = normalizeCompareRows(out.rows)
    }
  } catch (e) {
    compareError.value = e.name === 'AbortError' ? '请求超时，请重试' : e.message || '对比失败'
  } finally {
    compareBusy.value = false
  }
}

function reset() {
  releaseImg()
  file.value = null
  sourceFile.value = null
  result.value = null
  error.value = ''
  compareRows.value = null
  compareMeta.value = null
  compareError.value = ''
  tried.value = 0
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

function downloadCsv() {
  triggerDownload('one_piece_readings.csv', result.value.chart_csv)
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
  triggerDownload('one_piece_comparison.csv', [header.join(','), ...lines].join('\n'))
}

function statusClass(status) {
  const s = String(status || '')
  if (s.includes('符合') || s === 'matched') return 'st-ok'
  if (s.includes('差异') || s === 'different') return 'st-bad'
  return 'st-warn'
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

onBeforeUnmount(releaseImg)
</script>

<template>
  <div class="one-piece">
    <section class="card op-card">
      <div class="op-head">
        <div>
          <h2>一键通用图识别</h2>
          <p>上传散点、折线、柱状或饼图，AI 直接识别整图；再选对应源表（XLSX/CSV），一键对比相对与绝对误差。</p>
        </div>
      </div>

      <!-- 图片：完整预览 -->
      <div
        class="img-shell"
        :class="{ over: dragOver, disabled: busy }"
        @dragover.prevent="dragOver = true"
        @dragleave.prevent="dragOver = false"
        @drop.prevent="onDrop">
        <template v-if="!imgUrl">
          <div class="img-empty" @click="!busy && $refs.fileInput.click()">
            <div class="img-empty-icon">＋</div>
            <strong>点击选择或拖入图片</strong>
            <span>支持 PNG / JPG，整图完整显示</span>
          </div>
        </template>
        <template v-else>
          <div class="img-frame">
            <img :src="imgUrl" alt="输入图片" class="op-img" @click="openFullImage" />
            <div class="img-bar">
              <span class="img-name" :title="file.name">{{ file.name }}</span>
              <span v-if="busy" class="img-state">识别中…（第 {{ tried }} 次）</span>
              <span v-else class="img-state ok">已识别</span>
              <button class="btn-mini" @click.stop="!busy && $refs.fileInput.click()">换图</button>
            </div>
          </div>
        </template>
        <input ref="fileInput" type="file" accept="image/png,image/jpeg" hidden @change="pickFile($event.target.files)" />
      </div>

      <div v-if="busy" class="op-state"><span class="spinner"></span> AI 正在识别整图，请稍候…</div>
      <div v-if="error" class="op-error">
        <span>{{ error }}</span>
        <button class="ghost" @click="runRead">重试</button>
      </div>

      <!-- 识图结果 -->
      <div v-if="result" class="op-result">
        <div class="result-head">
          <div class="chips">
            <span class="chip type">{{ normalizeType(result.chart.chart_type) }}</span>
            <span class="chip">共 {{ points.length }} 项</span>
            <span class="chip ok">读值 {{ haveCount }} 项</span>
          </div>
          <div class="head-actions">
            <button class="ghost sm" @click="downloadCsv">下载识图 CSV</button>
            <button class="ghost sm" @click="runRead">重新识别</button>
            <button class="ghost sm" @click="reset">清空</button>
          </div>
        </div>

        <div class="table-wrap excel">
          <table class="excel-table">
            <thead>
              <tr>
                <th class="c-idx">#</th>
                <th>类别</th>
                <th>系列</th>
                <th class="c-num">数值</th>
                <th>单位</th>
                <th>来源</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(p, i) in points" :key="i">
                <td class="c-idx">{{ i + 1 }}</td>
                <td>{{ p.category }}</td>
                <td class="c-dim">{{ p.series }}</td>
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
                    <td class="c-num mono">{{ fmtNumber(r.sourceValue) }}</td>
                    <td class="c-num mono" :class="r.absError ? 'delta' : ''">{{ fmtAbs(r.absError) }}</td>
                    <td class="c-num mono" :class="r.relError != null && r.relError > (isPieChart ? 0.08 : 0.05) ? 'bad' : ''">{{ fmtRel(r.relError) }}</td>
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
.img-shell.disabled { opacity: .85; }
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
.img-frame { padding: 10px; }
.op-img {
  display: block; width: 100%; height: auto; max-height: 460px; object-fit: contain;
  background: #fff; border: 1px solid var(--border); border-radius: 8px; cursor: zoom-in;
}
.img-bar {
  display: flex; align-items: center; gap: 10px; margin-top: 8px; padding: 0 2px;
  font-size: 12px; color: var(--text-2);
}
.img-name { max-width: 46%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); font-weight: 600; }
.img-state { color: var(--muted); }
.img-state.ok { color: var(--pass, #15803d); }
.btn-mini {
  margin-left: auto; height: 24px; padding: 0 10px; border-radius: 6px;
  border: 1px solid var(--border); background: var(--surface); color: var(--text-2);
  font-size: 12px; cursor: pointer;
}
.btn-mini:hover { border-color: var(--primary); color: var(--primary); }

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

.c-vis { width: 120px; }
.mbars { display: flex; flex-direction: column; gap: 3px; }
.mbars i, .mb-legend i { display: block; height: 5px; border-radius: 3px; }
.mb-img { background: linear-gradient(90deg, #3b6fb6, #6f9ad6); }
.mb-src { background: linear-gradient(90deg, #c9a227, #e0c062); }
.mb-legend { display: flex; align-items: center; gap: 6px; margin: 8px 2px 0; font-size: 11px; color: var(--muted); }
.mb-legend i { width: 14px; }

.ghost.sm, .primary.sm { height: 26px; padding: 0 10px; font-size: 12px; border-radius: 6px; }
</style>
