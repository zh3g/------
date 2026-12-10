<script setup>
import { computed, ref } from 'vue'
import { defaultProviderId } from '../store'

const API = '/api/chart-upload'
const POST_TIMEOUT_MS = 200000

const file = ref(null)
const sourceFile = ref(null)
const busy = ref(false)
const error = ref('')
const result = ref(null)
const dragOver = ref(false)
const sourceDragOver = ref(false)
const tried = ref(0)

const compareBusy = ref(false)
const compareError = ref('')
const compareRows = ref(null)
const compareMeta = ref(null)

const points = computed(() => result.value?.chart?.points || [])
const haveCount = computed(() => points.value.filter((p) => p.value != null).length)
const isPieChart = computed(() => isPie(result.value?.chart?.chart_type))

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

function pickFile(files) {
  const f = Array.from(files || []).find((x) => /image\/(png|jpe?g)/.test(x.type))
  if (!f) {
    error.value = '请选择 PNG 或 JPG 图片'
    return
  }
  file.value = f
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

function onSourceDrop(e) {
  sourceDragOver.value = false
  pickSource(e.dataTransfer.files)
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
        // 饼图改走带量角器几何预测的接口，确保无印刷值也能拿到占比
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
      sourceCell: r.source_cell || '',
    }
  })
}

async function runCompare() {
  if (!result.value) {
    compareError.value = '请先识别图片'
    return
  }
  if (!sourceFile.value) {
    compareError.value = '请先上传源表'
    return
  }
  compareBusy.value = true
  compareError.value = ''
  compareRows.value = null
  compareMeta.value = null
  try {
    const chart = result.value.chart
    if (isPie(chart.chart_type)) {
      // 饼图：先让后端给出聚合规则，再按规则聚合并对比（相对误差 8%）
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
      // 非饼图：确定性按标签对齐整表，直接给出图读值/源表值/绝对与相对误差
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

function fmtAbs(v) {
  return v == null ? '—' : v.toFixed(4)
}

function fmtRel(v) {
  return v == null ? '—' : (v * 100).toFixed(2) + '%'
}
</script>

<template>
  <div class="one-piece">
    <section class="card op-card">
      <div class="op-head">
        <h2>一键通用图识别</h2>
        <p>上传散点、折线、柱状或饼图，AI 直接识别整图；再上传对应源表（XLSX/CSV），一键对比相对与绝对误差。</p>
      </div>

      <div
        class="dropzone"
        :class="{ over: dragOver, disabled: busy }"
        @click="!busy && $refs.fileInput.click()"
        @dragover.prevent="dragOver = true"
        @dragleave.prevent="dragOver = false"
        @drop.prevent="onDrop">
        <template v-if="!file">
          <strong>点击选择或拖入图片</strong>
          <span>支持 PNG / JPG</span>
        </template>
        <template v-else>
          <strong>{{ file.name }}</strong>
          <span>{{ busy ? `识别中…（第 ${tried} 次尝试）` : '已选择' }}</span>
        </template>
        <input ref="fileInput" type="file" accept="image/png,image/jpeg" hidden @change="pickFile($event.target.files)" />
      </div>

      <div v-if="busy" class="op-state">AI 正在识别整图，请稍候…</div>
      <div v-if="error" class="op-error">
        <span>{{ error }}</span>
        <button class="ghost" @click="runRead">重试</button>
      </div>

      <div v-if="result" class="op-result">
        <div class="op-meta">
          <span>识别类型：<strong>{{ normalizeType(result.chart.chart_type) }}</strong>（原始：{{ result.chart.chart_type }}）</span>
          <span>共 {{ points.length }} 项，成功读值 {{ haveCount }} 项</span>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>类别</th><th>系列</th><th>数值</th><th>单位</th><th>来源</th></tr>
            </thead>
            <tbody>
              <tr v-for="(p, i) in points" :key="i">
                <td>{{ p.category }}</td>
                <td>{{ p.series }}</td>
                <td>{{ p.value ?? '未知' }}</td>
                <td>{{ p.unit }}</td>
                <td>{{ p.value_source }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="op-actions">
          <button class="ghost" @click="downloadCsv">下载识图 CSV</button>
          <button class="ghost" @click="runRead">重新识别</button>
          <button class="ghost" @click="reset">换一张图</button>
        </div>

        <div class="source-block">
          <h3>源表对比</h3>
          <div
            class="source-zone"
            :class="{ over: sourceDragOver, disabled: compareBusy }"
            @click="!compareBusy && $refs.sourceInput.click()"
            @dragover.prevent="sourceDragOver = true"
            @dragleave.prevent="sourceDragOver = false"
            @drop.prevent="onSourceDrop">
            <template v-if="!sourceFile">
              <strong>点击选择或拖入源表</strong>
              <span>支持 XLSX / XLSM / CSV</span>
            </template>
            <template v-else>
              <strong>{{ sourceFile.name }}</strong>
              <span>已选择，可重新替换</span>
            </template>
            <input ref="sourceInput" type="file" accept=".xlsx,.xlsm,.csv" hidden @change="pickSource($event.target.files)" />
          </div>

          <div class="compare-actions">
            <button class="primary" :disabled="compareBusy || !sourceFile" @click="runCompare">
              {{ compareBusy ? '对比中…' : '开始对比' }}
            </button>
            <button v-if="compareRows" class="ghost" @click="downloadCompareCsv">下载对比 CSV</button>
            <span v-if="isPieChart" class="hint">饼图按聚合规则自动分桶后对比</span>
          </div>
          <div v-if="compareError" class="op-error cmp-error"><span>{{ compareError }}</span></div>

          <div v-if="compareRows" class="compare-result">
            <div v-if="compareMeta" class="cmp-meta">
              <span v-if="compareMeta.total != null">
                符合 <strong>{{ compareMeta.correct }}</strong> / {{ compareMeta.total }} 项
                <em v-if="compareMeta.accuracy != null">（一致率 {{ (compareMeta.accuracy * 100).toFixed(1) }}%）</em>
              </span>
              <span>{{ compareMeta.toleranceLabel }}</span>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>类别</th><th>系列</th><th>图读值</th><th>源表值</th>
                    <th>绝对误差<br />(图-源)</th><th>相对误差</th><th>状态</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(r, i) in compareRows" :key="i">
                    <td>{{ r.category }}</td>
                    <td>{{ r.series }}</td>
                    <td>{{ r.imageValue ?? '—' }}</td>
                    <td>{{ r.sourceValue ?? '—' }}</td>
                    <td>{{ fmtAbs(r.absError) }}</td>
                    <td>{{ fmtRel(r.relError) }}</td>
                    <td><span class="badge" :class="statusClass(r.status)">{{ r.status }}</span></td>
                  </tr>
                </tbody>
              </table>
            </div>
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
.dropzone {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px;
  padding: 34px 16px; border: 1.5px dashed var(--border); border-radius: 12px;
  background: var(--surface-2); cursor: pointer; transition: border-color .15s, background .15s;
}
.dropzone:hover, .dropzone.over { border-color: var(--primary); background: var(--primary-soft); }
.dropzone.disabled { cursor: default; opacity: .8; }
.dropzone strong { font-size: 14px; }
.dropzone span { font-size: 12px; color: var(--muted); }
.op-state { margin-top: 14px; font-size: 12.5px; color: var(--primary); }
.op-error {
  display: flex; align-items: center; gap: 12px; margin-top: 14px;
  font-size: 12.5px; color: var(--fail);
}
.op-result { margin-top: 18px; }
.op-meta {
  display: flex; flex-wrap: wrap; gap: 8px 22px; margin-bottom: 12px;
  font-size: 12.5px; color: var(--text-2);
}
.op-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }

.source-block {
  margin-top: 22px; padding-top: 18px; border-top: 1px solid var(--border);
}
.source-block h3 { margin: 0 0 12px; font-size: 15px; }
.source-zone {
  display: flex; flex-direction: column; align-items: center; gap: 5px;
  padding: 22px 16px; border: 1.5px dashed var(--border); border-radius: 10px;
  background: var(--surface-2); cursor: pointer; transition: border-color .15s, background .15s;
}
.source-zone:hover, .source-zone.over { border-color: var(--primary); background: var(--primary-soft); }
.source-zone.disabled { cursor: default; opacity: .8; }
.source-zone strong { font-size: 13.5px; }
.source-zone span { font-size: 12px; color: var(--muted); }
.compare-actions {
  display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 14px;
}
.compare-actions .hint { font-size: 12px; color: var(--muted); }
.cmp-error { margin-top: 12px; }
.compare-result { margin-top: 16px; }
.cmp-meta {
  display: flex; flex-wrap: wrap; gap: 8px 22px; margin-bottom: 10px;
  font-size: 12.5px; color: var(--text-2);
}
.cmp-meta em { font-style: normal; color: var(--muted); }
.badge {
  display: inline-block; padding: 2px 9px; border-radius: 999px;
  font-size: 12px; font-weight: 600; white-space: nowrap;
}
.st-ok { color: #15803d; background: rgba(34, 197, 94, .14); }
.st-bad { color: #dc2626; background: rgba(239, 68, 68, .13); }
.st-warn { color: #b45309; background: rgba(245, 158, 11, .16); }
</style>
