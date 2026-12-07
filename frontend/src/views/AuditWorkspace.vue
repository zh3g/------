<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AppIcon from '../components/AppIcon.vue'
import PdfEvidenceViewer from '../components/PdfEvidenceViewer.vue'
import SourceSheetViewer from '../components/SourceSheetViewer.vue'
import FindingCard from '../components/FindingCard.vue'
import EventTimeline from '../components/EventTimeline.vue'
import { api } from '../api'
import { useAudit } from '../composables/useAudit'
import { toast } from '../store'
import { auditStatusText, findingStatusMeta, kindText, timeText } from '../utils/format'

const props = defineProps({
  auditId: { type: String, required: true },
  initialStatus: { type: String, default: 'queued' }
})
const emit = defineEmits(['exit', 'settings'])

const audit = useAudit()
const selectedId = ref('')
const filterStatus = ref('all')
const search = ref('')
const activePdfRect = ref(0)
const activeSourceKey = ref('')
const activeSheet = ref('')
const resolving = ref(false)
const detailOpen = ref(false)
const resolveError = ref('')
const resolveNotice = ref('')
const choiceDraft = ref('')
const layout = ref('split')
const timelineCollapsed = ref(false)
const timelineVisible = ref(true)
const exporting = ref(false)
let restoredViewFor = ''

const selected = computed(() => audit.findings.value.find((f) => f.id === selectedId.value) || null)
const statusMeta = computed(() => findingStatusMeta(selected.value?.status))
const statusText = computed(() => auditStatusText(audit.status.value))

const filteredFindings = computed(() => {
  const q = search.value.trim().toLowerCase()
  return audit.findings.value.filter((f) => {
    if (filterStatus.value !== 'all' && f.status !== filterStatus.value) return false
    if (!q) return true
    const hay = [f.title, f.summary, ...(f.detailsEntries || []).flatMap(d => [d.label, d.text]), kindText(f.kind), ...(f.checks || [])].join(' ').toLowerCase()
    return hay.includes(q)
  })
})

const filterTabs = computed(() => [
  { key: 'all', label: '全部', count: audit.findings.value.length },
  { key: 'fail', label: '差异', count: audit.counts.value.fail },
  { key: 'review', label: '待复核', count: audit.counts.value.review },
  { key: 'pass', label: '通过', count: audit.counts.value.pass },
  { key: 'no_source', label: '仅PDF', count: audit.counts.value.no_source }
])

const sheetNames = computed(() => audit.sheets.value.map((s) => s.name))
const hasSource = computed(() => !!audit.sourceName.value)
const hasSheets = computed(() => audit.sheets.value.length > 0)

const currentSourceEvidence = computed(() => {
  const f = selected.value
  if (!f || !f.source.length) return null
  return f.source.find((s) => s.key === activeSourceKey.value) || f.source[0]
})

const statusTone = computed(() => {
  const s = selected.value?.status
  return s === 'fail' ? 'fail' : s === 'review' ? 'review' : s === 'no_source' ? 'nosrc' : 'pass'
})

const pdfRects = computed(() => {
  const f = selected.value
  if (!f) return []
  return f.pdf.map((p) => ({ ...p, tone: statusTone.value }))
})

/** 正文行号引用：{page, line, rect}；同页同行的多条合并，保留区域用于对齐 */
const evidenceLines = computed(() => {
  const f = selected.value
  if (!f) return []
  const map = new Map()
  f.pdf.forEach((p) => {
    if (!/(正文|原句|图注|表注)/u.test(p.label || '')) return
    const line = Number(p.line)
    if (!Number.isFinite(line) || line < 1) return
    const page = Number(p.page) || 1
    const key = page + '-' + line
    if (!map.has(key)) map.set(key, { page, line, rect: p.rect })
  })
  return [...map.values()].sort((a, b) => a.page - b.page || a.line - b.line)
})

const pdfPage = computed(() => {
  const rect = pdfRects.value.find((r) => r.index === activePdfRect.value) || pdfRects.value[0]
  return rect?.page || evidenceLines.value[0]?.page || selected.value?.pdf?.[0]?.page || 1
})

const activeSourceLabel = computed(() => {
  const s = currentSourceEvidence.value
  if (!s) return ''
  return `${s.sheet || '工作表'}${s.range ? ' · ' + s.range : ''}`
})

const summaryLabel = computed(() => ({
  fail: '差异摘要',
  pass: '核验摘要',
  review: '待复核原因',
  no_source: '未执行原因'
}[selected.value?.status] || '摘要'))

const detailCount = computed(() => (selected.value?.detailsEntries?.length || 0) + (selected.value?.checks?.length || 0))
const hasMoreDetail = computed(() => detailCount.value > 0)

const selectionResolved = computed(() => !!selected.value?.resolution)

const completedCount = computed(() => audit.findings.value.filter((f) => f.status !== 'review').length)
const progressPct = computed(() => {
  const total = audit.findings.value.length || 1
  return Math.round((completedCount.value / total) * 100)
})

const eventCount = computed(() => audit.events.value.length)

const statusTip = computed(() => {
  switch (audit.status.value) {
    case 'queued': return '任务已进入队列，后台会按顺序处理。'
    case 'running': return '正在读取 PDF、定位图表并与源表比对，流程会实时更新。'
    case 'awaiting_review': return '有需要确认的项目，处理完后任务会继续。'
    case 'completed': return '本轮核验已完成，可以逐项查看证据。'
    case 'failed': return '任务失败，请查看错误信息后重试。'
    default: return ''
  }
})

const modeLabel = computed(() => {
  return audit.audit.value?.mode === 'manual' ? '人工优先' : 'AI 自动兜底'
})
const demoScope = computed(() => {
  const scope = audit.audit.value?.demo_scope
  return scope ? `演示范围：图 ${scope.figure}B 的 T60 目标柱（第 ${scope.page} 页）` : ''
})


function selectFinding(id) {
  if (!id) return
  selectedId.value = id
  resolveNotice.value = ''
  activePdfRect.value = 0
  resolveError.value = ''
  detailOpen.value = false
  const f = audit.findings.value.find((x) => x.id === id)
  if (f) {
    const firstSource = f.source[0]
    activeSourceKey.value = firstSource?.key || ''
    if (firstSource?.sheet) activeSheet.value = firstSource.sheet
    choiceDraft.value = f.options?.[0]?.id || ''
  }
}

function selectNext(step) {
  const list = filteredFindings.value
  if (!list.length) return
  const idx = list.findIndex((f) => f.id === selectedId.value)
  const next = list[Math.min(list.length - 1, Math.max(0, idx + step))]
  if (next) selectFinding(next.id)
}

function pickSource(key) {
  activeSourceKey.value = key
  const s = selected.value?.source.find((x) => x.key === key)
  if (s?.sheet) activeSheet.value = s.sheet
}

function pickRect(index) {
  activePdfRect.value = index
}

function onPdfReady() { /* PDF 行号就绪 */ }

async function exportReport() {
  const id = audit.currentId.value
  if (!id || exporting.value) return
  const viewState = {
    finding_id: selectedId.value, pdf_rect: activePdfRect.value, source_key: activeSourceKey.value,
    sheet: activeSheet.value, layout: layout.value, detail_open: detailOpen.value,
    timeline_visible: timelineVisible.value, timeline_collapsed: timelineCollapsed.value,
    filter_status: filterStatus.value, search: search.value
  }
  exporting.value = true
  try {
    const bundle = await api.exportBundle(id)
    bundle.view_state = viewState
    const url = URL.createObjectURL(new Blob([JSON.stringify(bundle)], { type: 'application/json' }))
    const link = document.createElement('a')
    link.href = url
    link.download = 'ChartAudit-' + id + '.json'
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (err) {
    toast(err?.message || '报告导出失败', 'error')
  } finally {
    exporting.value = false
  }
}

async function resolve(action, choice) {
  const f = selected.value
  if (!f || resolving.value) return
  resolving.value = true
  resolveError.value = ''
  resolveNotice.value = ''
  try {
    const result = await api.resolve(audit.currentId.value, {
      findingId: f.id,
      action,
      choice: choice || undefined
    })
    // 后端可能返回 { ai: { ok:false, error } }：AI 尝试失败但请求成功，
    // 这里如实展示，不假装成功。
    const ai = result && typeof result === 'object' ? result.ai : null
    if (action === 'ai' && ai && ai.ok === false) {
      const reason = ai.error || result?.error || 'AI 未能给出可用判断'
      resolveNotice.value = 'AI 已尝试但未产生可用结论：' + reason + '。已保留原有证据，你可以改为人工确认。'
      toast('AI 未能给出结论，已保留证据', 'error', 5200)
    } else if (action === 'ai') {
      toast('AI 已给出判断，结果已更新', 'success')
    } else {
      toast('已记录人工确认', 'success')
    }
    await audit.refresh()
  } catch (err) {
    if (err?.status === 409) {
      resolveError.value = '这一项已经处理过，刷新后可查看最新状态。'
    } else {
      resolveError.value = err?.message || '提交失败，请重试。'
    }
  } finally {
    resolving.value = false
  }
}

function chooseOption(opt) {
  resolve('human', opt.id)
}

function viewEventsForFinding(id) {
  selectFinding(id)
  timelineCollapsed.value = false
  timelineVisible.value = true
}

function toggleLayout() {
  layout.value = layout.value === 'split' ? 'focus' : 'split'
}

function exitToHome() {
  emit('exit')
}


watch(selectedId, async (id) => {
  if (!id) return
  await nextTick()
  const f = audit.findings.value.find((x) => x.id === id)
  if (f?.source[0]?.sheet && !activeSheet.value) activeSheet.value = f.source[0].sheet
})

watch(
  () => audit.findings.value.length,
  (n, prev) => {
    if (!selectedId.value && n) {
      const preferred = audit.findings.value.find((f) => f.status === 'fail')
        || audit.findings.value.find((f) => f.status === 'pass' && f.source.length && f.pdf.length)
        || audit.findings.value.find((f) => f.status === 'review')
        || audit.findings.value[0]
      if (preferred) selectFinding(preferred.id)
    }
  },
  { immediate: true }
)

watch(() => [audit.audit.value, audit.findings.value, sheetNames.value], ([report, findings, names]) => {
  const view = report?.view_state
  if (!view || restoredViewFor === report.id || !findings.length || (report.source_name && !names.length)) return
  restoredViewFor = report.id
  const finding = findings.find((item) => item.id === view.finding_id)
  if (finding) {
    selectFinding(finding.id)
    if (finding.pdf.some((ref) => ref.index === view.pdf_rect)) pickRect(view.pdf_rect)
    if (finding.source.some((ref) => ref.key === view.source_key)) pickSource(view.source_key)
  }
  if (names.includes(view.sheet)) activeSheet.value = view.sheet
  if (['split', 'focus'].includes(view.layout)) layout.value = view.layout
  if (filterTabs.value.some((tab) => tab.key === view.filter_status)) filterStatus.value = view.filter_status
  if (typeof view.search === 'string') search.value = view.search
  if (typeof view.detail_open === 'boolean') detailOpen.value = view.detail_open
  if (typeof view.timeline_visible === 'boolean') timelineVisible.value = view.timeline_visible
  if (typeof view.timeline_collapsed === 'boolean') timelineCollapsed.value = view.timeline_collapsed
}, { immediate: true, flush: 'post' })

watch(
  () => sheetNames.value,
  (names) => {
    if (!names.length) { activeSheet.value = ''; return }
    if (!names.includes(activeSheet.value)) {
      const s = currentSourceEvidence.value
      activeSheet.value = s?.sheet && names.includes(s.sheet) ? s.sheet : names[0]
    }
  },
  { immediate: true }
)

const showReview = computed(() => selected.value?.status === 'review')

/** 任务整体在等待复核，但当前项不是待复核时，给一个跳转提示 */
const showReviewHint = computed(() => audit.status.value === 'awaiting_review' && !showReview.value)
const reviewCount = computed(() => audit.counts.value.review)

function jumpToReview() {
  const first = audit.findings.value.find((f) => f.status === 'review')
  if (first) selectFinding(first.id)
}

/** 窄屏时切换为堆叠布局，PDF 用固定高度以免无限拉伸 */
const stacked = ref(false)
let watchWidth = null
function onResize() {
  stacked.value = window.innerWidth <= 1120
}

watch(
  () => audit.pdfName.value,
  () => { activePdfRect.value = 0 }
)

onMounted(async () => {
  onResize()
  if (window.matchMedia && window.matchMedia('(max-width: 1300px)').matches) {
    timelineVisible.value = false
  }
  window.addEventListener('resize', onResize)
  if (window.ResizeObserver) {
    if (watchWidth) watchWidth.disconnect()
    watchWidth = new ResizeObserver(onResize)
    watchWidth.observe(document.documentElement)
  }

  const ok = await audit.start(props.auditId, props.initialStatus)
  void ok
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  if (watchWidth) { watchWidth.disconnect(); watchWidth = null }
  audit.stop()
})
</script>

<template>
  <div class="workspace">
    <div class="ws-head">
      <div class="head-left">
        <button class="btn btn-ghost btn-sm back" title="返回首页" @click="exitToHome">
          <AppIcon name="back" :size="15" />
          全部任务
        </button>
        <span class="sep" />
        <div class="task-title">
          <div class="row title-row">
            <AppIcon name="chart" :size="16" class="title-ico" />
            <h1 class="truncate" :title="audit.pdfName.value || '核验任务'">
              {{ audit.pdfName.value || '核验任务' }}
            </h1>
            <span class="status-chip" :class="'st-' + audit.status.value">
              <span v-if="audit.runnable.value" class="spin" />
              <span v-else class="dot" />
              {{ statusText }}
            </span>
          </div>
          <p class="sub">
            <span class="mono">#{{ audit.currentId.value }}</span>
            <span class="sep-dot">·</span>
            {{ modeLabel }}
            <template v-if="demoScope">
              <span class="sep-dot">·</span>
              <span>{{ demoScope }}</span>
            </template>
            <template v-if="audit.sourceName.value">
              <span class="sep-dot">·</span>
              源表 {{ audit.sourceName.value }}
            </template>
            <template v-else>
              <span class="sep-dot">·</span>
              <span class="nosrc-note">未提供源表</span>
            </template>
          </p>
        </div>
      </div>

      <div class="head-right">
        <div class="progress-mini" v-if="audit.findings.value.length">
          <span class="pm-label">逐项处理</span>
          <div class="pm-bar"><span :style="{ width: progressPct + '%' }" /></div>
          <span class="pm-num mono">{{ completedCount }}/{{ audit.findings.value.length }}</span>
        </div>
        <button class="btn btn-sm" :disabled="audit.loading.value" title="刷新任务" @click="audit.refresh()">
          <span v-if="audit.loading.value" class="spin" />
          <AppIcon v-else name="refresh" :size="14" />
          刷新
        </button>
        <button class="btn btn-sm" :disabled="exporting || ['queued', 'running'].includes(audit.status.value)" @click="exportReport">
          {{ exporting ? '正在导出…' : '导出 JSON' }}
        </button>
        <button class="btn btn-sm" title="供应商设置" @click="emit('settings')">
          <AppIcon name="settings" :size="14" />
        </button>
        <button class="btn btn-sm" :class="{ 'is-on': timelineVisible }" :title="timelineVisible ? '隐藏流程栏' : '显示流程栏'" @click="timelineVisible = !timelineVisible">
          <AppIcon name="scan" :size="14" />
          流程
        </button>
        <button class="btn btn-sm" :title="layout === 'split' ? '只看证据' : '恢复双栏'" @click="toggleLayout">
          <AppIcon :name="layout === 'split' ? 'scan' : 'chart'" :size="14" />
          {{ layout === 'split' ? '专注证据' : '双栏视图' }}
        </button>
      </div>
    </div>

    <div class="meta-strip">
      <span class="meta-item">
        <span class="meta-key">状态</span>
        <span class="meta-val">{{ statusTip }}</span>
      </span>
      <span v-if="audit.pollError.value" class="meta-item warn">
        <AppIcon name="alert" :size="13" />
        {{ audit.pollError.value }}
      </span>
      <span v-if="audit.sourceError.value" class="meta-item warn">
        <AppIcon name="alert" :size="13" />
        {{ audit.sourceError.value }}
      </span>
      <span class="meta-item right mono" v-if="audit.lastUpdated.value">
        最近更新 {{ audit.lastUpdated.value.toLocaleTimeString('zh-CN') }}
      </span>
    </div>

    <div v-if="audit.error.value && !audit.audit.value" class="fatal">
      <AppIcon name="alert" :size="26" />
      <h2>无法读取这个核验任务</h2>
      <p>{{ audit.error.value }}</p>
      <div class="row">
        <button class="btn" @click="exitToHome">返回首页</button>
        <button class="btn btn-primary" @click="audit.refresh()">重试</button>
      </div>
    </div>

    <div v-else-if="audit.status.value === 'failed'" class="fatal warn-only">
      <AppIcon name="alert" :size="26" />
      <h2>后台任务失败</h2>
      <p>{{ audit.audit.value?.error || '后端未提供失败原因。' }}</p>
      <div class="row">
        <button class="btn" @click="exitToHome">返回首页</button>
        <button class="btn btn-primary" @click="audit.refresh()">重新查询状态</button>
      </div>
    </div>

    <div v-else class="ws-body" :class="{ focus: layout === 'focus', 'no-timeline': !timelineVisible, 'show-timeline': timelineVisible }">
      <!-- 左：结果列表 -->
      <section class="list-pane" v-show="layout === 'split'">
        <div class="list-toolbar">
          <div class="search-wrap">
            <AppIcon name="search" :size="14" class="search-ico" />
            <input v-model="search" class="search-input" placeholder="搜索标题、摘要或检查项" />
            <button v-if="search" class="clear-btn" @click="search = ''"><AppIcon name="close" :size="13" /></button>
          </div>
        </div>

        <div class="filters">
          <button
            v-for="t in filterTabs"
            :key="t.key"
            class="filter-pill"
            :class="[{ active: filterStatus === t.key }, 'f-' + t.key]"
            @click="filterStatus = t.key"
          >
            {{ t.label }}
            <span class="pill-count">{{ t.count }}</span>
          </button>
        </div>

        <div class="list-scroll">
          <div v-if="!audit.findings.value.length" class="list-empty">
            <template v-if="audit.runnable.value">
              <span class="spin" />
              <strong>正在生成核验结果</strong>
              <p>后台读取材料后，每一列核验项会逐条出现在这里。</p>
            </template>
            <template v-else>
              <AppIcon name="check" :size="24" />
              <strong>本次没有产生核验项</strong>
              <p>可能是 PDF 中没有可识别的统计图或数值结论。可以换一份材料再试。</p>
            </template>
          </div>

          <div v-else-if="!filteredFindings.length" class="list-empty">
            <AppIcon name="search" :size="22" />
            <strong>没有符合筛选的记录</strong>
            <p>试试切换状态，或清空搜索关键词。</p>
            <button class="btn btn-sm" @click="filterStatus = 'all'; search = ''">重置筛选</button>
          </div>

          <FindingCard
            v-for="f in filteredFindings"
            :key="f.id"
            :finding="f"
            :active="f.id === selectedId"
            @select="selectFinding($event)"
          />

          <button v-if="filteredFindings.length && layout === 'split'" class="list-foot" @click="exitToHome">
            <AppIcon name="upload" :size="13" />
            再核验一篇论文
          </button>
        </div>
      </section>

      <!-- 中：差异摘要 + 证据 -->
      <section class="evidence-pane" v-show="layout !== 'focus' || selected">

        <div class="evidence-head">
          <div class="row head-top">
            <div class="ev-title-wrap">
              <span class="mini-status" :class="'tone-' + statusMeta.tone">
                <AppIcon :name="{ pass: 'check', fail: 'alert', review: 'question', no_source: 'nosrc' }[selected?.status] || 'question'" :size="12" />
                {{ statusMeta.text }}
              </span>
              <h2 class="truncate" :title="selected?.title">{{ selected?.title || '选择一个核验项' }}</h2>
            </div>
            <div class="row head-nav">
              <button class="btn btn-ghost btn-sm" title="上一项" @click="selectNext(-1)"><AppIcon name="chevron" :size="14" style="transform: rotate(90deg)" /></button>
              <button class="btn btn-ghost btn-sm" title="下一项" @click="selectNext(1)"><AppIcon name="chevron" :size="14" style="transform: rotate(-90deg)" /></button>

            </div>
          </div>

          <div v-if="selected" class="diff-card" :class="'tone-' + statusMeta.tone">
            <div class="diff-row">
              <span class="diff-label">{{ summaryLabel }}</span>
              <p class="diff-text">{{ selected.summary || '暂无摘要' }}</p>
            </div>
            <div v-if="hasMoreDetail" class="diff-row more-row">
              <span class="diff-label" />
              <button class="more-btn" @click="detailOpen = !detailOpen">
                <AppIcon name="chevron" :size="12" :style="{ transform: detailOpen ? 'rotate(180deg)' : 'none' }" />
                {{ detailOpen ? '收起说明' : '展开说明与已核对项' }}
                <span class="more-count mono">{{ detailCount }}</span>
              </button>
            </div>
            <template v-if="detailOpen">
              <div v-if="selected.detailsEntries?.length" class="diff-row">
                <span class="diff-label">说明</span>
                <dl class="detail-list">
                  <div v-for="(d, i) in selected.detailsEntries" :key="i" class="detail-item">
                    <dt v-if="d.label" class="detail-key">{{ d.label }}</dt>
                    <dd class="detail-val">{{ d.text }}</dd>
                  </div>
                </dl>
              </div>
              <div v-if="selected.checks?.length" class="diff-row">
                <span class="diff-label">已核对</span>
                <ul class="check-list">
                  <li v-for="(c, i) in selected.checks" :key="i">{{ c }}</li>
                </ul>
              </div>
            </template>
            <div class="diff-foot">
              <span v-if="selected.kind" class="chip">{{ kindText(selected.kind) }}</span>
              <span class="chip">图 {{ selected.pdf.length }} 处</span>
              <span class="chip">表 {{ selected.source.length }} 处</span>
              <span v-if="selectionResolved" class="chip chip-done">已处理</span>
            </div>
          </div>

          <div v-if="selected && (selected.pdf.length || selected.source.length)" class="evidence-switch">
            <span class="switch-label">同项证据</span>
            <div class="chip-tabs">
              <button
                v-for="(r, i) in selected.pdf"
                :key="r.key"
                class="ev-chip"
                :class="{ active: i === activePdfRect }"
                @click="pickRect(i)"
              >
                <AppIcon name="pdf" :size="11" />
                P{{ r.page }} · {{ r.label }}
                <span v-if="r.line != null" class="ln mono">L{{ r.line }}</span>
              </button>
              <button
                v-for="s in selected.source"
                :key="s.key"
                class="ev-chip src"
                :class="{ active: activeSourceKey === s.key }"
                @click="pickSource(s.key)"
              >
                <AppIcon name="table" :size="11" />
                {{ s.sheet || '源表' }}{{ s.range ? ' ' + s.range : '' }}
              </button>
            </div>
          </div>
        </div>

        <div class="evidence-body">
          <div class="evidence-grid" :class="{ 'focus-mode': layout === 'focus' }">
            <div class="pane pdf-pane">
              <div class="pane-label">
                <AppIcon name="pdf" :size="12" />
                论文 PDF
                <span v-if="pdfRects.length" class="pane-meta">{{ pdfRects.length }} 处高亮</span>
                <span v-if="evidenceLines.length" class="pane-meta">正文行 {{ evidenceLines.map((l) => 'P' + l.page + ' L' + l.line).join(' · ') }}</span>
              </div>
              <PdfEvidenceViewer
                :src="audit.currentId.value ? api.pdfUrl(audit.currentId.value) : ''"
                :title="audit.pdfName.value"
                :page="pdfPage"
                :rects="pdfRects"
                :line-refs="evidenceLines"
                :active-rect="activePdfRect"
                :height="stacked ? 460 : 0"
                @rect-click="pickRect"
                @ready="onPdfReady"
              />
            </div>

            <div class="pane source-pane">
              <div class="pane-label">
                <AppIcon name="table" :size="12" />
                {{ hasSource ? '源数据表' : '源表（未提供）' }}
                <span v-if="activeSourceLabel" class="pane-meta">{{ activeSourceLabel }}</span>
              </div>
              <SourceSheetViewer
                v-if="hasSheets"
                :sheets="audit.sheets.value"
                :active-sheet="activeSheet"
                :active-range="currentSourceEvidence?.range || ''"
                :source-name="audit.sourceName.value"
                :height="stacked ? 460 : 0"
                @update:active-sheet="activeSheet = $event"
              />
              <div v-else-if="audit.sourceError.value" class="no-source-panel"><strong>源表读取失败</strong><p>{{ audit.sourceError.value }}</p><button class="btn" @click="audit.loadSource()">重试</button></div>
              <div v-else-if="!audit.sourceLoaded.value && audit.sourceName.value" class="sheet-loading">
                <span class="spin" />
                <span>正在读取工作表…</span>
              </div>
              <div v-else class="no-source-panel">
                <span class="ns-icon"><AppIcon name="nosrc" :size="22" /></span>
                <strong>{{ hasSource ? '源表中没有可显示的工作表' : '本次未提供源表' }}</strong>
                <p>与源数据相关的检查没有执行，因此只能基于 PDF 内部证据判断。</p>
                <ul class="ns-list">
                  <li v-for="(s, i) in selected?.source || []" :key="i">
                    期望位置：<span class="mono">{{ s.sheet }}{{ s.range ? '!' + s.range : '' }}</span>
                    <br />
                    <span class="ns-label">{{ s.label }}</span>
                  </li>
                </ul>
                <p class="hint">重新上传 PDF 时附加 CSV / XLSX，即可看到单元格级证据。</p>
              </div>
            </div>
          </div>

        </div>
          <div v-if="showReview" class="review-bar">
            <div class="review-info">
              <span class="review-badge">待复核</span>
              <p v-if="audit.status.value === 'awaiting_review'">系统对这个项目的判断存在歧义，需要你确认对应关系，或交给 AI 继续判断。</p>
              <p v-else>这一项证据不足。你可以直接确认对应关系，或让 AI 回看原句与候选图后给出判断；任务重新核对后结果会刷新。</p>
            </div>
            <div class="review-actions">
              <select v-if="selected.options?.length" v-model="choiceDraft" class="select review-select">
                <option value="">选择一项候选…</option>
                <option v-for="o in selected.options || []" :key="o.id" :value="o.id">{{ o.label }}</option>
              </select>
              <button class="btn" :disabled="resolving || (selected.options?.length > 0 && !choiceDraft)" @click="chooseOption({ id: choiceDraft })">
                <AppIcon name="user" :size="13" />
                人工确认
              </button>
              <button class="btn btn-primary" :disabled="resolving" @click="resolve('ai')">
                <span v-if="resolving" class="spin" />
                <AppIcon v-else name="sparkles" :size="13" />
                让 AI 判断
              </button>
            </div>
            <p v-if="selectionResolved" class="review-resolved">
              <AppIcon name="check" :size="13" />
              已记录 {{ selected.resolution.action === 'ai' ? 'AI 判断' : '人工确认' }}
              <template v-if="selected.resolution.label">· {{ selected.resolution.label }}</template>
              <template v-else-if="selected.resolution.choice">· {{ selected.resolution.choice }}</template>
              <template v-if="selected.resolution.at">· {{ timeText(selected.resolution.at) }}</template>
            </p>
            <div v-if="selected.aiSuggestion" class="review-notice">
              <AppIcon name="sparkles" :size="13" />
              <div>
                <strong>AI 复核建议</strong> · {{ selected.aiSuggestion.label || '未选出可用候选' }}
                <p v-if="selected.aiSuggestion.reason">{{ selected.aiSuggestion.reason }}</p>
                <p v-if="selected.aiSuggestion.evidence">参考证据 · {{ selected.aiSuggestion.evidence }}</p>
              </div>
            </div>
            <p v-if="resolveNotice" class="review-notice">
              <AppIcon name="alert" :size="13" />
              {{ resolveNotice }}
            </p>
            <p v-if="resolveError" class="review-error">
              <AppIcon name="alert" :size="13" />
              {{ resolveError }}
            </p>
          </div>
        <div v-if="showReviewHint" class="review-hint">
          <span class="hint-dot" />
          <p>任务整体在等待复核：还有 <strong>{{ reviewCount }}</strong> 项需要确认。当前项目已处理完，可继续查看证据。</p>
          <button class="btn btn-sm" @click="jumpToReview">
            <AppIcon name="question" :size="13" />
            跳到下一个待复核
          </button>
        </div>
      </section>

      <!-- 右：实时流程 -->
      <section v-show="timelineVisible" class="timeline-pane">
        <EventTimeline
          :events="audit.events.value"
          :findings="audit.findings.value"
          :active-finding-id="selectedId"
          :status="audit.status.value"
          @select-finding="viewEventsForFinding"
        />
      </section>
    </div>
  </div>
</template>

<style scoped>
.workspace { display: flex; flex-direction: column; gap: 0; min-height: 0; flex: 1; overflow: hidden; }
.workspace .ws-head, .workspace .meta-strip, .workspace .fatal { flex: none; }
.ws-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 16px;
  padding: 12px 20px 10px;
  border-bottom: 1px solid var(--border);
  background: rgba(255, 255, 255, .72);
  backdrop-filter: blur(6px);
}
.head-left { display: flex; align-items: flex-start; gap: 10px; min-width: 0; }
.back { margin-top: 2px; }
.sep { width: 1px; height: 26px; background: var(--border); margin-top: 6px; }
.task-title { min-width: 0; }
.title-row { gap: 7px; }
.title-ico { color: var(--primary); }
.task-title h1 { font-size: 16px; font-weight: 650; letter-spacing: .2px; max-width: 46vw; }
.status-chip {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 1px 8px; border-radius: 999px;
  font-size: 11.5px; line-height: 19px;
  border: 1px solid var(--border); background: var(--surface-2); color: var(--muted);
  flex: none;
}
.status-chip .dot { width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.st-running, .st-queued { color: var(--primary); background: var(--primary-soft); border-color: var(--primary-line); }
.st-awaiting_review { color: var(--review); background: var(--review-soft); border-color: var(--review-line); }
.st-completed { color: var(--pass); background: var(--pass-soft); border-color: var(--pass-line); }
.st-failed { color: var(--fail); background: var(--fail-soft); border-color: var(--fail-line); }
.sub { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; font-size: 11.5px; color: var(--muted); margin-top: 1px; }
.sep-dot { opacity: .5; }
.nosrc-note { color: var(--nosrc); }
.head-right { display: flex; align-items: center; gap: 8px; flex: none; padding-top: 4px; }
.progress-mini { display: flex; align-items: center; gap: 7px; }
.pm-label { font-size: 10.5px; color: var(--faint); }
.pm-bar { width: 78px; height: 5px; border-radius: 3px; background: var(--surface-3); overflow: hidden; }
.pm-bar span { display: block; height: 100%; background: var(--primary); transition: width .3s ease; }
.pm-num { font-size: 10.5px; color: var(--muted); }

.meta-strip {
  display: flex; align-items: center; gap: 14px;
  padding: 5px 20px;
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
  font-size: 11.5px; color: var(--muted);
  flex-wrap: wrap;
}
.meta-item { display: flex; align-items: center; gap: 5px; }
.meta-key { color: var(--faint); }
.meta-item.warn { color: var(--nosrc); }
.meta-item.right { margin-left: auto; color: var(--faint); }

.fatal {
  flex: 1;
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 8px; padding: 48px 24px; text-align: center;
  color: var(--fail);
}
.fatal h2 { font-size: 16px; color: var(--text); }
.fatal p { font-size: 13px; color: var(--muted); max-width: 460px; line-height: 1.7; }
.fatal .row { margin-top: 6px; }

.ws-body {
  flex: 1; min-height: 0; overflow: hidden;
  display: grid;
  grid-template-columns: 296px minmax(0, 1fr) 262px;
  grid-template-rows: minmax(0, 1fr);
  gap: 12px;
  padding: 12px 16px 16px;
  align-items: stretch;
}
.ws-body > section { min-height: 0; max-height: 100%; }
.ws-body.focus { grid-template-columns: minmax(0, 1fr) 262px; }
.ws-body.no-timeline { grid-template-columns: 296px minmax(0, 1fr); }
.ws-body.no-timeline.focus { grid-template-columns: minmax(0, 1fr); }

.list-pane {
  display: flex; flex-direction: column;
  min-height: 0; max-height: 100%;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
}
.list-toolbar { padding: 8px 8px 0; flex: none; }
.search-wrap { position: relative; display: flex; align-items: center; }
.search-ico { position: absolute; left: 8px; color: var(--faint); pointer-events: none; }
.search-input {
  width: 100%; height: 30px;
  padding: 0 26px 0 27px;
  border: 1px solid var(--border); border-radius: 6px;
  background: var(--surface-2); font-size: 12px; color: var(--text);
  transition: border-color .15s ease, background .15s ease;
}
.search-input:focus { outline: none; border-color: var(--primary); background: #fff; box-shadow: 0 0 0 3px var(--primary-soft); }
.clear-btn { position: absolute; right: 5px; border: none; background: none; color: var(--faint); cursor: pointer; padding: 2px; }
.filters { display: flex; flex-wrap: wrap; gap: 4px; padding: 7px 8px 8px; flex: none; border-bottom: 1px solid var(--border); }
.filter-pill {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 1px 8px; border-radius: 999px;
  border: 1px solid var(--border); background: var(--surface-2);
  color: var(--muted); font-size: 11px; line-height: 19px; cursor: pointer;
}
.filter-pill:hover { border-color: var(--border-strong); color: var(--text); }
.pill-count { font-size: 10px; opacity: .75; font-variant-numeric: tabular-nums; }
.filter-pill.active { background: var(--primary-soft); border-color: var(--primary-line); color: var(--primary); font-weight: 600; }
.filter-pill.f-fail.active { background: var(--fail-soft); border-color: var(--fail-line); color: var(--fail); }
.filter-pill.f-review.active { background: var(--review-soft); border-color: var(--review-line); color: var(--review); }
.filter-pill.f-pass.active { background: var(--pass-soft); border-color: var(--pass-line); color: var(--pass); }
.filter-pill.f-no_source.active { background: var(--nosrc-soft); border-color: var(--nosrc-line); color: var(--nosrc); }
.list-scroll { flex: 1; min-height: 0; overflow: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
.list-empty {
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 6px; padding: 34px 14px; text-align: center; color: var(--muted);
}
.list-empty strong { font-size: 12.5px; color: var(--text-2); }
.list-empty p { font-size: 11.5px; line-height: 1.6; max-width: 220px; }
.list-foot {
  display: flex; align-items: center; justify-content: center; gap: 5px;
  margin-top: 4px; padding: 7px;
  border: 1px dashed var(--border-strong); border-radius: 6px;
  background: transparent; color: var(--muted); font-size: 11.5px; cursor: pointer;
}
.list-foot:hover { color: var(--primary); border-color: var(--primary-line); background: var(--primary-soft); }

.evidence-pane {
  display: flex; flex-direction: column;
  min-width: 0; min-height: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
}
.evidence-head { padding: 10px 12px 0; flex: none; border-bottom: 1px solid var(--border); }
.head-top { justify-content: space-between; gap: 10px; }
.ev-title-wrap { display: flex; align-items: center; gap: 7px; min-width: 0; }
.mini-status {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: 10.5px; line-height: 18px; padding: 0 6px; border-radius: 4px;
  border: 1px solid var(--border); background: var(--surface-2); color: var(--muted);
  flex: none;
}
.mini-status.tone-pass { color: var(--pass); background: var(--pass-soft); border-color: var(--pass-line); }
.mini-status.tone-fail { color: var(--fail); background: var(--fail-soft); border-color: var(--fail-line); }
.mini-status.tone-review { color: var(--review); background: var(--review-soft); border-color: var(--review-line); }
.mini-status.tone-nosrc { color: var(--nosrc); background: var(--nosrc-soft); border-color: var(--nosrc-line); }
.ev-title-wrap h2 { font-size: 13.5px; font-weight: 650; min-width: 0; }
.head-nav { flex: none; }
.diff-card {
  margin: 8px 0 10px;
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-left: 3px solid var(--border-strong);
  border-radius: 7px;
  background: var(--surface-2);
  display: flex; flex-direction: column; gap: 6px;
}
.diff-card.tone-fail { border-left-color: var(--fail); background: #fefaf9; }
.diff-card.tone-review { border-left-color: var(--review); background: #fbf9fe; }
.diff-card.tone-pass { border-left-color: var(--pass); background: #f8fcf9; }
.diff-card.tone-nosrc { border-left-color: var(--nosrc); background: #fdfaf3; }
.diff-row { display: flex; gap: 8px; align-items: flex-start; }
.diff-label { flex: none; width: 56px; font-size: 10.5px; color: var(--faint); padding-top: 1px; letter-spacing: .3px; }
.diff-text { font-size: 12.5px; font-weight: 600; line-height: 1.6; color: var(--text); }
.diff-detail { font-size: 12px; line-height: 1.65; color: var(--text-2); white-space: pre-wrap; }
.detail-list { margin: 0; display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.detail-item { display: flex; gap: 6px; align-items: flex-start; }
.detail-key {
  flex: none; font-size: 10.5px; line-height: 17px; color: var(--muted);
  background: var(--surface-3); border: 1px solid var(--border);
  border-radius: 3px; padding: 0 5px;
}
.detail-val { margin: 0; font-size: 12px; line-height: 1.65; color: var(--text-2); white-space: pre-wrap; word-break: break-word; }
.check-list { margin: 0; padding-left: 14px; font-size: 11.5px; color: var(--text-2); line-height: 1.7; }
.more-btn {
  display: inline-flex; align-items: center; gap: 4px;
  border: none; background: none; padding: 0;
  color: var(--primary); font-size: 11.5px; cursor: pointer;
}
.more-btn:hover { text-decoration: underline; }
.more-count {
  font-size: 9.5px; color: var(--muted); background: var(--surface-3);
  border: 1px solid var(--border); border-radius: 999px; padding: 0 5px; line-height: 14px;
}
.diff-foot { display: flex; gap: 5px; flex-wrap: wrap; }
.evidence-switch { display: flex; align-items: flex-start; gap: 8px; margin: 0 0 10px; }
.switch-label { flex: none; font-size: 10.5px; color: var(--faint); padding-top: 4px; }
.chip-tabs { display: flex; flex-wrap: wrap; gap: 4px; min-width: 0; }
.ev-chip {
  display: inline-flex; align-items: center; gap: 4px;
  max-width: 240px;
  padding: 2px 7px;
  border: 1px solid var(--border); border-radius: 999px;
  background: var(--surface); color: var(--muted);
  font-size: 10.5px; line-height: 18px; cursor: pointer;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.ev-chip:hover { border-color: var(--primary-line); color: var(--primary); }
.ev-chip.active { background: var(--primary-soft); border-color: var(--primary-line); color: var(--primary); font-weight: 600; }
.ev-chip.src.active { background: var(--fail-soft); border-color: var(--fail-line); color: var(--fail); }
.ln { font-size: 9px; opacity: .8; }
.evidence-body { flex: 1; min-height: 0; overflow: hidden; padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 10px; }
.review-bar {
  flex: none;
  margin: 0 12px 12px;
  border: 1px solid var(--review-line);
  background: var(--review-soft);
  border-radius: var(--radius);
  padding: 9px 11px;
  display: flex; flex-direction: column; gap: 7px;
  box-shadow: 0 -2px 10px -8px rgba(16, 32, 58, .3);
}
.evidence-grid { flex: 1; min-height: 0; height: 100%; display: grid; grid-template-columns: minmax(0, 1.12fr) minmax(0, 1fr); grid-template-rows: minmax(0, 1fr); gap: 12px; align-items: stretch; }
.pane { min-height: 0; height: 100%; }
.pane-label { flex: none; }
.pane > .pdf-viewer, .pane > .sheet-viewer, .pane > .no-source-panel, .pane > .sheet-loading { flex: 1; min-height: 0; }
.evidence-grid.focus-mode { grid-template-columns: minmax(0, 1fr); }
.pane { display: flex; flex-direction: column; gap: 5px; min-width: 0; }
.pane-label {
  display: flex; align-items: center; gap: 5px;
  font-size: 10.5px; color: var(--muted); letter-spacing: .3px;
  padding-left: 2px;
}
.pane-meta { margin-left: auto; color: var(--faint); font-size: 10px; }
.sheet-loading {
  display: flex; align-items: center; justify-content: center; gap: 8px;
  min-height: 300px; border: 1px dashed var(--border-strong); border-radius: var(--radius);
  color: var(--muted); font-size: 12px; background: var(--surface-2);
}
.no-source-panel {
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 6px; padding: 26px 18px; min-height: 300px;
  border: 1px dashed var(--border-strong); border-radius: var(--radius);
  background: var(--surface-2); text-align: center;
}
.ns-icon {
  display: grid; place-items: center; width: 44px; height: 44px;
  border-radius: 12px; background: var(--nosrc-soft); color: var(--nosrc);
  border: 1px solid var(--nosrc-line); margin-bottom: 2px;
}
.no-source-panel strong { font-size: 13px; color: var(--text-2); }
.no-source-panel p { font-size: 12px; color: var(--muted); max-width: 300px; line-height: 1.6; }
.ns-list { list-style: none; margin: 6px 0 0; padding: 0; width: 100%; display: flex; flex-direction: column; gap: 5px; text-align: left; }
.ns-list li {
  font-size: 11px; color: var(--text-2);
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 5px; padding: 5px 8px; line-height: 1.55;
}
.ns-label { color: var(--muted); }
.review-info { display: flex; align-items: flex-start; gap: 8px; }
.review-badge {
  flex: none; font-size: 10.5px; font-weight: 700;
  background: var(--review); color: #fff;
  padding: 1px 7px; border-radius: 4px; line-height: 17px;
}
.review-info p { font-size: 12px; color: var(--text-2); line-height: 1.6; }
.review-actions { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
.review-select { max-width: 280px; min-height: 32px; }
.review-hint {
  flex: none;
  display: flex; align-items: center; gap: 8px;
  margin: 0 12px 12px;
  padding: 8px 11px;
  border: 1px solid var(--review-line);
  background: var(--review-soft);
  border-radius: var(--radius);
  font-size: 11.5px; color: var(--text-2);
}
.review-hint p { flex: 1; min-width: 0; }
.review-hint strong { color: var(--review); }
.hint-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--review); flex: none; }
.review-error { display: flex; align-items: center; gap: 5px; font-size: 11.5px; color: var(--fail); }
.review-notice {
  display: flex; align-items: flex-start; gap: 5px;
  font-size: 11px; line-height: 1.55; color: var(--nosrc);
  background: #fff; border: 1px solid var(--nosrc-line);
  border-radius: 4px; padding: 4px 7px;
}
.review-resolved {
  display: flex; align-items: center; gap: 5px; flex-wrap: wrap;
  font-size: 11px; color: var(--pass);
  background: var(--pass-soft); border: 1px solid var(--pass-line);
  border-radius: 4px; padding: 2px 7px; align-self: flex-start;
}

.timeline-pane { min-height: 0; display: flex; }
@media (max-width: 1480px) {
  .ws-body { grid-template-columns: 276px minmax(0, 1fr) 244px; }
  .ws-body.no-timeline { grid-template-columns: 276px minmax(0, 1fr); }
}
@media (max-width: 1300px) {
  .ws-body, .ws-body.no-timeline { grid-template-columns: 262px minmax(0, 1fr); }
  .ws-body.focus { grid-template-columns: minmax(0, 1fr); }
  .timeline-pane { display: none; }
  .ws-body.show-timeline {
    overflow: auto;
    grid-template-rows: minmax(540px, 1fr) 300px;
    align-content: start;
  }
  .ws-body.show-timeline .timeline-pane {
    display: flex; grid-column: 1 / -1; min-height: 0;
  }
  .task-title h1 { max-width: 34vw; }
}
@media (max-width: 1120px) {
  /* 窄屏：改为单列文档流，整页滚动由工作台本身承载 */
  .workspace { overflow-y: auto; }
  .ws-body {
    flex: none;
    display: flex;
    flex-direction: column;
    height: auto;
    min-height: 0;
    overflow: visible;
    align-content: start;
  }
  .ws-body > section { max-height: none; height: auto; flex: none; }
  .evidence-pane { height: auto; min-height: 0; }
  .evidence-body { flex: none; overflow: visible; }
  .evidence-grid { display: flex; flex-direction: column; height: auto; flex: none; }
  .evidence-grid.focus-mode { display: flex; }
  .pane { height: auto; flex: none; }
  .pane > .pdf-viewer, .pane > .sheet-viewer { flex: none; }
  /* 窄屏卡片列表交给整页滚动，不再嵌套第二层滚动 */
  .list-pane { height: auto; max-height: none; overflow: visible; }
  .list-scroll { flex: none; overflow: visible; max-height: none; }
  .filters { border-bottom: 1px solid var(--border); }
}
@media (max-width: 900px) {
  .ws-body, .ws-body.no-timeline { grid-template-columns: minmax(0, 1fr); }
  .ws-head { flex-wrap: wrap; row-gap: 8px; }
  .head-right { flex-wrap: wrap; }
  .task-title h1 { max-width: 62vw; }
  .progress-mini { display: none; }
}
</style>
