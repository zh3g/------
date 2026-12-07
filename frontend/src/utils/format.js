const STATUS_TEXT = {
  queued: '排队中',
  running: '核验中',
  awaiting_review: '等待复核',
  completed: '已完成',
  failed: '失败'
}

const FINDING_STATUS = {
  pass: { text: '核验通过', tone: 'pass', order: 0 },
  fail: { text: '存在差异', tone: 'fail', order: 1 },
  review: { text: '待复核', tone: 'review', order: 2 },
  no_source: { text: '仅 PDF', tone: 'nosrc', order: 3 }
}

const ACTOR = {
  program: { text: '程序', tone: 'program' },
  ocr: { text: 'OCR', tone: 'ocr' },
  ai: { text: 'AI', tone: 'ai' },
  human: { text: '人工', tone: 'human' }
}

const AUTH = {
  ai: 'AI 建议',
  human: '人工确认'
}

export function auditStatusText(status) {
  return STATUS_TEXT[status] || (status ? String(status) : '未知')
}

export function findingStatusMeta(status) {
  return FINDING_STATUS[status] || { text: status || '未知', tone: 'neutral', order: 9 }
}

export function findingStatusOrder(status) {
  return findingStatusMeta(status).order
}

export function actorMeta(actor) {
  return ACTOR[actor] || { text: actor || '未标注', tone: 'neutral' }
}

export function decisionText(value) {
  return AUTH[value] || value || ''
}

export function isTerminal(status) {
  return status === 'completed' || status === 'failed'
}

export function isBusy(status) {
  return status === 'queued' || status === 'running' || status === 'awaiting_review'
}

export function kindText(kind) {
  const map = {
    value: '数值一致性',
    unit: '单位换算',
    legend: '图例 / 系列',
    missing: '漏画检查',
    text: '图文结论',
    structure: '结构关系',
    coverage: '覆盖范围',
    // 后端实际使用的分类
    read_quality: '读图质量',
    missing_series: '漏画检查',
    text_chart: '图文结论',
    composite: '复合图拆分',
    axis: '坐标轴',
    source_missing: '缺少源表',
    unverified_claim: '正文说法未核对',
    caption_series: '图注与图例',
    axis_unit: '坐标轴单位',
    chart_source: '图与源表'
  }
  return map[kind] || kind || '核验项'
}

export function timeText(value) {
  if (!value) return ''
  const d = value instanceof Date ? value : new Date(value)
  if (Number.isNaN(d.getTime())) return String(value)
  const pad = (n) => String(n).padStart(2, '0')
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

export function dateTimeText(value) {
  if (!value) return ''
  const d = value instanceof Date ? value : new Date(value)
  if (Number.isNaN(d.getTime())) return String(value)
  const pad = (n) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export function secondsText(ms) {
  if (ms == null || Number.isNaN(ms)) return ''
  if (ms < 1000) return `${Math.max(0, Math.round(ms))} 毫秒`
  const s = ms / 1000
  if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)} 秒`
  const m = Math.floor(s / 60)
  return `${m} 分 ${Math.round(s % 60)} 秒`
}

export function fileSizeText(bytes) {
  if (!bytes && bytes !== 0) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export function clamp01(n) {
  const v = Number(n)
  if (!Number.isFinite(v)) return 0
  return Math.min(1, Math.max(0, v))
}

/** 把 "D2:D7" / "B2" / "Sheet1!A1:C9" 解析成 0 基的行列区间 */
export function parseRange(range) {
  if (!range || typeof range !== 'string') return null
  const text = range.includes('!') ? range.split('!').pop() : range
  const parts = text.replace(/\$/g, '').trim().split(':')
  const a = parseCell(parts[0])
  const b = parseCell(parts[1] || parts[0])
  if (!a || !b) return null
  return {
    r0: Math.min(a.row, b.row),
    r1: Math.max(a.row, b.row),
    c0: Math.min(a.col, b.col),
    c1: Math.max(a.col, b.col)
  }
}

export function parseCell(ref) {
  if (!ref) return null
  const m = /^([A-Za-z]+)(\d+)$/.exec(String(ref).trim())
  if (!m) return null
  let col = 0
  const letters = m[1].toUpperCase()
  for (let i = 0; i < letters.length; i += 1) col = col * 26 + (letters.charCodeAt(i) - 64)
  return { row: Number(m[2]) - 1, col: col - 1 }
}

export function columnLabel(index) {
  let n = index + 1
  let s = ''
  while (n > 0) {
    const r = (n - 1) % 26
    s = String.fromCharCode(65 + r) + s
    n = Math.floor((n - 1) / 26)
  }
  return s
}

export function rangeText(range) {
  if (!range || typeof range !== 'string') return ''
  return range.replace(/\$/g, '')
}

/** 把任意后端的 details 值转成可读文本（字符串 / 数字 / 数组 / 对象） */
export function toText(v) {
  if (v == null) return ''
  if (typeof v === 'string') return v
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  return ''
}

const KEY_LABEL = {
  reason: '原因',
  cause: '可能原因',
  expected: '期望值',
  actual: '实际值',
  observed: '实际值',
  method: '核对方式',
  rule: '判定规则',
  metric: '指标',
  unit: '单位',
  file: '文件',
  page: '页码',
  sheet: '工作表',
  range: '区域',
  line: '行号',
  evidence: '证据',
  note: '备注',
  suggestion: '建议',
  missing: '缺失信息',
  confidence: '置信度',
  model: '模型',
  computed: '复算结果',
  source: '来自源表',
  text: '正文说法',
  diff: '差异',
  threshold: '允许误差',
  // 后端 details 常用字段
  reasons: '原因',
  reliability: '可靠性',
  caption: '图注原文',
  claim: '正文说法',
  bar_rect_normalized: '柱形区域（归一化）',
  bar_rect: '柱形区域（点）',
  axis_major_ticks: '主刻度位置',
  axis_fit_residual: '刻度拟合残差',
  pixel_value: '像素读数',
  vector_value: '矢量读数',
  source_cells: '参与计算的单元格',
  source_n: '样本数 n',
  source_range: '源表区域',
  source_value: '源表数值',
  profile_id: '配置编号',
  subfigure: '子图',
  subfigures: '子图',
  index: '序号',
  items: '条目',
  failure: '失败原因',
  figure: '图号'
}

export function keyLabel(key) {
  const k = String(key)
  return KEY_LABEL[k] || k
}

function isPrimitive(v) {
  return v == null || typeof v === 'string' || typeof v === 'number' || typeof v === 'boolean'
}

/** 长数组只保留首尾，避免把 100 多个单元格铺满页面 */
function compactArray(list) {
  const items = list.filter((x) => x != null && x !== '')
  if (!items.length) return ''
  const allPrimitive = items.every(isPrimitive)
  const limit = allPrimitive ? 6 : 3
  if (items.length > limit) {
    const head = items.slice(0, limit).map((x) => compactValue(x)).join(allPrimitive ? '、' : '；')
    const tail = allPrimitive ? items[items.length - 1] : null
    return head + (tail != null ? ' … ' + compactValue(tail) : '') + `（共 ${items.length} 项）`
  }
  return items.map((x) => compactValue(x)).filter(Boolean).join(allPrimitive ? '、' : '；')
}

function compactValue(v) {
  if (v == null) return ''
  if (typeof v === 'string') return v
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  if (Array.isArray(v)) {
    const primitives = v.filter((x) => x != null && x !== '')
    if (primitives.every(isPrimitive)) {
      const nums = primitives.every((x) => typeof x === 'number')
      return compactArray(primitives) .replace(/、/g, nums ? ', ' : '、')
    }
    return compactArray(v)
  }
  if (typeof v === 'object') {
    return Object.entries(v)
      .filter(([, x]) => x != null && x !== '')
      .map(([k, x]) => keyLabel(k) + '：' + compactValue(x))
      .join(' · ')
  }
  return String(v)
}

/**
 * details 统一成 [{label, text}]：
 * - 字符串 / 数字 → 单条无标签正文
 * - 对象 → 每个字段一条
 * - 数组 → 每项一条（对象项压平成一行）
 */
export function detailEntries(value) {
  if (value == null || value === '') return []
  if (typeof value === 'string') return value.trim() ? [{ label: '', text: value }] : []
  if (typeof value === 'number' || typeof value === 'boolean') return [{ label: '', text: String(value) }]
  if (Array.isArray(value)) {
    const rows = []
    value.forEach((item, i) => {
      if (item == null || item === '') return
      if (typeof item === 'object') {
        const text = compactValue(item)
        if (!text) return
        const name = item.letter || item.name || item.title || item.label || item.id
        rows.push({ label: name ? String(name) : '第 ' + (i + 1) + ' 项', text })
      } else {
        rows.push({ label: '', text: compactValue(item) })
      }
    })
    return rows
  }
  if (typeof value === 'object') {
    return Object.entries(value)
      .filter(([, v]) => v != null && v !== '')
      .map(([k, v]) => ({ label: keyLabel(k), text: compactValue(v) }))
  }
  return [{ label: '', text: String(value) }]
}

export function textValue(value) {
  if (typeof value === 'string') return value
  const entries = detailEntries(value)
  return entries.map((e) => (e.label ? e.label + '：' + e.text : e.text)).join('；')
}
