import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import { api } from '../api'
import { detailEntries, isTerminal, textValue } from '../utils/format'

const FINDING_STATUSES = new Set(['pass', 'fail', 'review', 'no_source'])
const ACTORS = new Set(['program', 'ocr', 'ai', 'human'])

function normalizeRect(rect) {
  if (!rect) return null
  const arr = Array.isArray(rect)
    ? rect
    : [rect.x0 ?? rect.x, rect.y0 ?? rect.y, rect.x1 ?? rect.right ?? (Number(rect.x) + Number(rect.width ?? rect.w)), rect.y1 ?? rect.bottom ?? (Number(rect.y) + Number(rect.height ?? rect.h))]
  if (arr.length < 4) return null
  const nums = arr.slice(0, 4).map((n) => Number(n))
  if (nums.some((n) => !Number.isFinite(n))) return null
  return nums.map((n) => Math.min(1, Math.max(0, n)))
}

function normalizePdfEvidence(item, index) {
  if (!item || typeof item !== 'object') return null
  const page = Number(item.page)
  return {
    kind: 'pdf',
    key: 'pdf-' + index,
    index,
    page: Number.isFinite(page) && page > 0 ? Math.floor(page) : 1,
    rect: normalizeRect(item.rect),
    label: item.label ? String(item.label) : '图中区域',
    line: item.line != null && item.line !== '' ? item.line : null
  }
}

function normalizeSourceEvidence(item, index) {
  if (!item || typeof item !== 'object') return null
  return {
    kind: 'source',
    key: 'src-' + index,
    sheet: item.sheet ? String(item.sheet) : '',
    range: item.range ? String(item.range) : '',
    label: item.label ? String(item.label) : '源表区域'
  }
}

function normalizeOptions(options) {
  if (!Array.isArray(options)) return []
  return options
    .map((o, i) => {
      if (o == null) return null
      if (typeof o === 'string') return { id: o, label: o }
      if (typeof o === 'object') {
        const id = o.id != null ? String(o.id) : String(i)
        return { id, label: o.label != null ? String(o.label) : id }
      }
      return { id: String(o), label: String(o) }
    })
    .filter(Boolean)
}

export function normalizeFinding(raw, index) {
  const f = raw && typeof raw === 'object' ? raw : {}
  const status = FINDING_STATUSES.has(f.status) ? f.status : 'review'
  const pdf = (Array.isArray(f.pdf) ? f.pdf : []).map(normalizePdfEvidence).filter(Boolean)
  const source = (Array.isArray(f.source) ? f.source : []).map(normalizeSourceEvidence).filter(Boolean)
  const options = normalizeOptions(f.options)
  const rawSuggestion = f.ai_suggestion
  const aiSuggestion = rawSuggestion && typeof rawSuggestion === 'object'
    ? {
        label: options.find((option) => option.id === rawSuggestion.choice)?.label || '',
        reason: textValue(rawSuggestion.reason),
        evidence: textValue(rawSuggestion.evidence)
      }
    : null
  const rawRes = f.resolution || f.resolved || null
  const resolution = rawRes && typeof rawRes === 'object'
    ? {
        action: rawRes.action === 'ai' ? 'ai' : 'human',
        choice: rawRes.choice != null ? String(rawRes.choice) : '',
        at: rawRes.at || rawRes.time || null,
        label: options.find((o) => o.id === String(rawRes.choice))?.label
          || (rawRes.label != null ? String(rawRes.label) : '')
      }
    : rawRes
      ? { action: 'human', choice: '', at: null, label: '' }
      : null
  return {
    id: f.id != null ? String(f.id) : 'finding-' + index,
    title: f.title ? String(f.title) : '未命名核验项',
    kind: f.kind ? String(f.kind) : '',
    status,
    summary: textValue(f.summary),
    details: f.details == null ? '' : f.details,
    detailsEntries: detailEntries(f.details),
    checks: (Array.isArray(f.checks) ? f.checks : [])
      .map((c) => textValue(c).trim())
      .filter(Boolean),
    pdf,
    source,
    options,
    aiSuggestion,
    resolution,
    evidence: [...pdf, ...source]
  }
}

export function normalizeEvent(raw, index) {
  const e = raw && typeof raw === 'object' ? raw : {}
  const actor = ACTORS.has(e.actor) ? e.actor : 'program'
  return {
    id: e.id != null ? String(e.id) : 'event-' + index,
    actor,
    state: e.state != null ? String(e.state) : '',
    title: e.title ? String(e.title) : '进行中',
    detail: e.detail == null ? '' : e.detail,
    detailEntries: detailEntries(e.detail),
    detailText: textValue(e.detail),
    findingId: e.finding_id != null ? String(e.finding_id) : '',
    ts: e.at || e.ts || e.time || e.timestamp || null
  }
}

export function useAudit() {
  const audit = ref(null)
  const status = ref('queued')
  const findings = ref([])
  const events = ref([])
  const sheets = ref([])
  let sourceRequest = null
  const sourceLoaded = ref(false)
  const sourceError = ref('')
  const loading = ref(false)
  const error = ref('')
  const pollError = ref('')
  const lastUpdated = ref(null)
  const currentId = ref('')

  const timers = { poll: null, retry: 0 }
  let disposed = false
  let eventSeq = 0
  const seenEvents = new Set()
  const seenRaw = new Map()

  const pdfName = computed(() => audit.value?.pdf_name || '')
  const sourceName = computed(() => audit.value?.source_name || '')
  const isDone = computed(() => isTerminal(status.value))
  const counts = computed(() => {
    const c = { pass: 0, fail: 0, review: 0, no_source: 0 }
    findings.value.forEach((f) => { if (c[f.status] != null) c[f.status] += 1 })
    return c
  })
  const runnable = computed(() => status.value === 'queued' || status.value === 'running' || status.value === 'awaiting_review')

  function schedulePoll(delay) {
    if (disposed) return
    clearTimeout(timers.poll)
    timers.poll = setTimeout(() => { void load({ silent: true }) }, delay)
  }

  function ingestEvents(rawEvents) {
    if (!Array.isArray(rawEvents)) return
    const next = []
    // 无 id 的事件：按内容计数，既允许"同内容的两条"存在，也不会因重复轮询而叠加
    const counts = new Map()
    rawEvents.forEach((raw) => {
      const e = normalizeEvent(raw, 0)
      const key = JSON.stringify([e.actor, e.state, e.title, e.detailText, e.findingId])
      counts.set(key, (counts.get(key) || 0) + 1)
    })
    const emitted = new Map()
    rawEvents.forEach((raw, i) => {
      const e = normalizeEvent(raw, i)
      const key = JSON.stringify([e.actor, e.state, e.title, e.detailText, e.findingId])
      const hasOwnId = e.id && e.id !== 'event-' + i
      if (hasOwnId) {
        if (seenEvents.has(e.id)) return
        seenEvents.add(e.id)
      } else {
        const already = emitted.get(key) || 0
        const total = counts.get(key) || 1
        if (already >= total) return
        const seen = seenRaw.get(key) || 0
        // 已经追加过的同内容事件数达到本次总数（后端返回累计列表）时不再追加
        if (seen >= total) return
        seenRaw.set(key, seen + 1)
        emitted.set(key, already + 1)
      }
      next.push({ ...e, receivedAt: new Date().toISOString(), seq: ++eventSeq })
    })
    if (next.length) events.value = [...events.value, ...next]
  }

  function reset() {
    clearTimeout(timers.poll)
    disposed = false
    audit.value = null
    findings.value = []
    events.value = []
    sheets.value = []
    sourceRequest = null
    sourceLoaded.value = false
    sourceError.value = ''
    error.value = ''
    pollError.value = ''
    status.value = 'queued'
    lastUpdated.value = null
    seenEvents.clear()
    seenRaw.clear()
    eventSeq = 0
    timers.retry = 0
  }

  async function loadSource() {
    if (!currentId.value || sourceLoaded.value || sourceRequest) return
    const request = api.source(currentId.value)
    sourceRequest = request
    try {
      const data = await request
      if (sourceRequest !== request || disposed) return
      const list = Array.isArray(data?.sheets) ? data.sheets : []
      sheets.value = list.map((s) => ({
        name: s?.name ? String(s.name) : 'Sheet1',
        rows: Array.isArray(s?.rows) ? s.rows.map((r) => (Array.isArray(r) ? r : [])) : []
      }))
      sourceError.value = ''
      sourceLoaded.value = true
    } catch (err) {
      if (sourceRequest !== request || disposed) return
      sourceError.value = err?.message || '源表读取失败'
      sheets.value = []
    } finally {
      if (sourceRequest === request) sourceRequest = null
    }
  }

  async function load({ silent = false } = {}) {
    if (!currentId.value) return
    if (!silent) { loading.value = true; error.value = '' }
    try {
      const data = await api.getAudit(currentId.value)
      if (disposed) return
      audit.value = data
      status.value = data?.status || 'running'
      const nextFindings = (Array.isArray(data?.findings) ? data.findings : []).map(normalizeFinding)
      findings.value = nextFindings
      ingestEvents(data?.events)
      pollError.value = ''
      lastUpdated.value = new Date()
      if (data?.source_name) loadSource()
      if (!isTerminal(status.value)) schedulePoll(timers.retry ? Math.min(8000, 1200 + timers.retry * 1200) : 1200)
    } catch (err) {
      if (disposed) return
      if (!audit.value) {
        error.value = err?.message || '任务读取失败'
      } else {
        pollError.value = err?.message || '刷新失败，正在重试'
        timers.retry = Math.min(6, timers.retry + 1)
        if (!isTerminal(status.value)) schedulePoll(1500 + timers.retry * 1500)
      }
    } finally {
      if (!silent) loading.value = false
    }
  }

  async function start(id, initialStatus) {
    reset()
    currentId.value = String(id)
    status.value = initialStatus || 'queued'
    await load()
  }

  function refresh() {
    timers.retry = 0
    return load()
  }

  function stop() {
    clearTimeout(timers.poll)
    timers.poll = null
  }

  onBeforeUnmount(() => {
    disposed = true
    clearTimeout(timers.poll)
  })

  return {
    audit, status, findings, events, sheets, sourceLoaded, sourceError,
    loading, error, pollError, lastUpdated, currentId,
    pdfName, sourceName, isDone, counts, runnable,
    start, load, loadSource, refresh, stop, reset
  }
}
