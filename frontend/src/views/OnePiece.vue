<script setup>
import { computed, ref } from 'vue'
import { defaultProviderId } from '../store'

const API = '/api/chart-upload'
const POST_TIMEOUT_MS = 200000

const file = ref(null)
const busy = ref(false)
const error = ref('')
const result = ref(null)
const dragOver = ref(false)
const tried = ref(0)

const points = computed(() => result.value?.chart?.points || [])
const haveCount = computed(() => points.value.filter((p) => p.value != null).length)

function isPie(type) {
  return String(type || '').toLowerCase().includes('pie')
}

function normalizeType(t) {
  const s = String(t || '').toLowerCase()
  if (s.includes('pie')) return '饼图'
  if (s.includes('scatter') || s.includes('bubble') || s.includes('散点')) return '散点/气泡图'
  if (s.includes('line') || s.includes('折线')) return '折线图'
  if (s.includes('bar') || s.includes('柱')) return '柱状图'
  return t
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

function onDrop(e) {
  dragOver.value = false
  pickFile(e.dataTransfer.files)
}

function buildForm() {
  const form = new FormData()
  form.append('file', file.value)
  form.append('candidate', JSON.stringify({ id: 'one-piece', box: [0, 0, 1, 1], page: 1, sibling_boxes: [] }))
  form.append('provider_id', defaultProviderId.value || 'ecloud')
  return form
}

async function readOnce(endpoint) {
  const ctrl = new AbortController()
  const timer = setTimeout(() => ctrl.abort(), POST_TIMEOUT_MS)
  try {
    const res = await fetch(API + endpoint, { method: 'POST', body: buildForm(), signal: ctrl.signal })
    const body = await res.json().catch(() => null)
    if (!res.ok) throw new Error(body?.error || `请求失败（HTTP ${res.status}）`)
    return body
  } finally {
    clearTimeout(timer)
  }
}

async function runRead() {
  if (!file.value) return
  busy.value = true
  error.value = ''
  result.value = null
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

function reset() {
  file.value = null
  result.value = null
  error.value = ''
  tried.value = 0
}

function downloadCsv() {
  const blob = new Blob(['﻿', result.value.chart_csv], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = 'one_piece_readings.csv'
  a.click()
  URL.revokeObjectURL(url)
}
</script>

<template>
  <div class="one-piece">
    <section class="card op-card">
      <div class="op-head">
        <h2>一键通用图识别</h2>
        <p>上传散点、折线、柱状或饼图，AI 直接识别整图并生成可下载 CSV，无需选择区域或图表类型。</p>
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
          <button class="ghost" @click="downloadCsv">下载 CSV</button>
          <button class="ghost" @click="runRead">重新识别</button>
          <button class="ghost" @click="reset">换一张图</button>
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
</style>
