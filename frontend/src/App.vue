<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import AppIcon from './components/AppIcon.vue'
import AuditLauncher from './components/AuditLauncher.vue'
import AuditWorkspace from './views/AuditWorkspace.vue'
import ChartUpload from './views/ChartUpload.vue'
import ProviderDialog from './components/ProviderDialog.vue'
import {
  checkHealth, defaultProviderId, health, loadProviders,
  providers, providersState, toasts, dismissToast
} from './store'
import { auditStatusText, dateTimeText } from './utils/format'
import { deleteHistoryRecord, getHistoryRecord, listHistoryRecords, saveHistoryRecord } from './historyStore.js'

const route = reactive({ name: 'home', id: '', historyId: '', initialStatus: 'queued' })
const historyOpen = ref(false)
const historyRecords = ref([])
const historyRecord = ref(null)
const historyError = ref('')
const settingsOpen = ref(false)
const recent = ref([])
const imageUpload = ref(null)
const imageRunning = ref(false)
const imageWorkflow = ref(null)
const imageRunId = ref  (0)

const isHome = computed(() => route.name === 'home' || route.name === 'chart-upload')
const providerLabel = computed(() => {
  if (providersState.loading) return '读取供应商…'
  if (!providers.value.length) return '未配置供应商'
  const def = providers.value.find((p) => p.id === defaultProviderId.value)
  return def ? '供应商：' + def.name : providers.value.length + ' 个供应商'
})

function decodeRoutePart(value) {
  try { return decodeURIComponent(value) } catch { return '' }
}

function parseHash() {
  const raw = (window.location.hash || '').replace(/^#/, '')
  const m = /^\/audit\/([^/?#]+)(?:\?status=([a-z_]+))?/.exec(raw)
  const upload = /^\/chart-upload(?:\?history=([^&]+))?/.exec(raw)
  if (m) {
    route.name = 'audit'
    route.id = decodeRoutePart(m[1])
    route.historyId = ''
    route.initialStatus = m[2] || 'queued'
  } else if (upload) {
    route.name = 'chart-upload'
    route.id = ''
    route.historyId = upload[1] ? decodeRoutePart(upload[1]) : ''
  } else {
    route.name = 'home'
    route.id = ''
    route.historyId = ''
  }
}

function navigate(hash) {
  if (window.location.hash === hash) {
    parseHash()
    return
  }
  window.location.hash = hash
}

function openAudit({ id, status }) {
  remember({ id, status, at: Date.now(), name: '' })
  saveHistoryRecord({ id: `pdf-${id}`, auditId: id, type: 'pdf', title: `PDF 核验 #${id}`, status, stage: status || 'queued', updatedAt: Date.now() })
    .then(refreshHistory).catch((e) => { historyError.value = `PDF 历史索引保存失败：${e.message || '存储不可用'}` })
  navigate('#/audit/' + encodeURIComponent(id) + (status ? '?status=' + status : ''))
}

function openImageUpload(files) {
  historyRecord.value = null
  if (route.name !== 'home') navigate('#/')
  imageUpload.value = files
  imageRunId.value++
}

function goHome() {
  imageUpload.value = null
  historyRecord.value = null
  try { sessionStorage.removeItem('chartaudit.activeImage') } catch { /* storage unavailable */ }
  navigate('#/')
}

function remember(task) {
  const list = recent.value.filter((t) => t.id !== task.id)
  list.unshift({ ...task, at: task.at || Date.now() })
  recent.value = list.slice(0, 6)
  try {
    sessionStorage.setItem('chartaudit.recent', JSON.stringify(recent.value))
  } catch { /* 忽略存储失败 */ }
}

function restoreRecent() {
  try {
    const raw = sessionStorage.getItem('chartaudit.recent')
    if (raw) {
      const list = JSON.parse(raw)
      if (Array.isArray(list)) recent.value = list.slice(0, 6)
    }
  } catch { /* 忽略 */ }
}

function openSettings() { settingsOpen.value = true }
function closeSettings() { settingsOpen.value = false }

async function onProviderSaved() {
  settingsOpen.value = false
  await loadProviders({ silent: true })
}

function removeRecent(id) {
  recent.value = recent.value.filter((t) => t.id !== id)
  try { sessionStorage.setItem('chartaudit.recent', JSON.stringify(recent.value)) } catch { /* 忽略 */ }
}

async function refreshHistory() {
  if (!historyOpen.value) return
  try {
    historyRecords.value = await listHistoryRecords()
    historyError.value = ''
  } catch (e) {
    historyError.value = `无法读取历史记录：${e.message || '浏览器存储不可用'}`
  }
}

async function openHistoryRecord(record) {
  historyOpen.value = false
  if (record.type === 'pdf') {
    navigate('#/audit/' + encodeURIComponent(record.auditId || record.id.replace(/^pdf-/, '')))
    return
  }
  try {
    historyRecord.value = await getHistoryRecord(record.id)
    if (!historyRecord.value?.imageBlob) throw new Error('原图文件缺失或浏览器已清理此记录')
    navigate('#/chart-upload?history=' + encodeURIComponent(record.id))
  } catch (e) {
    historyError.value = `无法恢复图片记录：${e.message || '历史数据不可用'}`
  }
}

async function removeHistory(id) {
  try {
    await deleteHistoryRecord(id)
    if (id === historyRecord.value?.id || id === route.historyId || id === 'pdf-' + route.id ||
        id === imageWorkflow.value?.historyId || id === sessionStorage.getItem('chartaudit.activeImage')) goHome()
    await refreshHistory()
  } catch (e) { historyError.value = `删除历史记录失败：${e.message || '存储不可用'}` }
}


onMounted(() => {
  parseHash()
  restoreRecent()
  refreshHistory()
  window.addEventListener('hashchange', parseHash)
  checkHealth()
  loadProviders({ silent: true })
})

onBeforeUnmount(() => window.removeEventListener('hashchange', parseHash))

watch(
  () => route.id,
  (id) => { if (id) remember({ id, status: route.initialStatus }) }
)

watch(() => route.historyId, async (id) => {
  if (!id) {
    if (route.name === 'chart-upload') historyRecord.value = null
    return
  }
  historyRecord.value = null
  try {
    const record = await getHistoryRecord(id)
    if (route.historyId !== id) return
    historyRecord.value = record
    if (!record?.imageBlob) historyError.value = '此图片历史记录已被浏览器清理或无法读取。'
    else historyError.value = ''
  } catch (e) { historyError.value = `无法恢复图片记录：${e.message || '历史数据不可用'}` }
}, { immediate: true })
</script>

<template>
  <div class="app-shell">
    <header class="topbar">
      <div class="brand" @click="goHome">
        <span class="logo">
          <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">
            <path d="M4 20V10" /><path d="M10 20V4.5" /><path d="M16 20v-7" /><path d="M22 20H2" />
          </svg>
        </span>
        <div class="brand-text">
          <strong>ChartAudit</strong>
          <span>图表一致性核验工作台</span>
        </div>
      </div>

      <nav class="topnav">
        <button class="nav-item" :class="{ active: isHome }" @click="goHome">
          <AppIcon name="upload" :size="14" />
          新建核验
        </button>
        <button class="nav-item" @click="openSettings">
          <AppIcon name="settings" :size="14" />
          供应商设置
        </button>
      </nav>

      <div class="top-right">
        <div class="history-wrap">
          <button class="provider-pill" @click="historyOpen = !historyOpen; if (historyOpen) refreshHistory()">历史记录</button>
          <div v-if="historyOpen" class="history-panel">
            <strong>历史记录</strong>
            <p v-if="!historyRecords.length">暂无记录</p>
            <div v-for="record in historyRecords" :key="record.id" class="history-row">
              <button class="history-item" @click="openHistoryRecord(record)">
                <img v-if="record.image_url && record.type === 'image'" class="history-thumb" :src="record.image_url" alt="" loading="lazy" @error="$event.target.style.display = 'none'" />
                <span v-else class="history-thumb history-placeholder"><AppIcon :name="record.type === 'pdf' ? 'pdf' : 'file'" :size="22" /></span>
                <span class="history-text"><strong>{{ record.imageName || record.title }}</strong><small>{{ new Date(record.updatedAt).toLocaleString() }}</small></span>
              </button>
              <button class="history-delete" @click="removeHistory(record.id)" :aria-label="`删除 ${record.title} 的历史记录`">删除</button>
            </div>
            <p v-if="historyError">{{ historyError }}</p>
          </div>
        </div>
        <span class="health" :class="health.ok ? 'ok' : health.checked ? 'bad' : ''" :title="health.detail || '正在检查接口'">
          <span class="h-dot" />
          <template v-if="health.checking">检查接口…</template>
          <template v-else-if="health.ok">接口已连接</template>
          <template v-else-if="health.checked">接口未连接</template>
          <template v-else>检查接口…</template>
        </span>
        <button class="provider-pill" :title="'打开供应商设置'" @click="openSettings">
          <AppIcon name="bot" :size="13" />
          <span class="truncate">{{ providerLabel }}</span>
        </button>
      </div>
    </header>

    <main class="app-main">
      <!-- 首页 -->
      <div v-if="isHome" class="home">
        <section class="hero">
          <div class="hero-copy">
            <span class="eyebrow">
              <AppIcon name="scan" :size="12" />
              论文 · 图表 · 源表 · 正文
            </span>
            <h1>同一个数字，三处对照。</h1>
            <p class="lead">
              ChartAudit 把论文里的统计图、作者提供的源数据和正文结论放到一起逐项核对。
              即使图和正文沿用了同一个错误数字，独立源表也能发现差异——并告诉你该看哪根柱子、哪一行数据、哪句话。
            </p>
            <ul class="points">
              <li>
                <span class="pt-ico"><AppIcon name="scan" :size="13" /></span>
                <div><strong>定位到证据</strong><span>点击任意结果，PDF 自动跳页高亮，源表同时定位到具体单元格。</span></div>
              </li>
              <li>
                <span class="pt-ico"><AppIcon name="code" :size="13" /></span>
                <div><strong>程序 + OCR + AI + 人工</strong><span>每一步由谁完成、依据在哪、是否被采用，流程里都留痕。</span></div>
              </li>
              <li>
                <span class="pt-ico"><AppIcon name="nosrc" :size="13" /></span>
                <div><strong>缺材料也照常工作</strong><span>只有 PDF 时先做文档内核验，并明确标出哪些检查没有执行。</span></div>
              </li>
            </ul>
            <div class="hero-meta">
              <span class="meta-chip"><AppIcon name="check" :size="11" /> 结论分四类：通过 / 差异 / 待复核 / 仅 PDF</span>
            </div>
          </div>

          <div class="hero-card card">
            <div class="card-head">
              <div>
                <h2>新建核验</h2>
                <p>上传 PDF 或图表图片，可附源表</p>
              </div>
              <span class="step-chip">第 1 步</span>
            </div>
            <AuditLauncher :open-settings="openSettings" :image-running="imageRunning" :history-record="route.historyId ? historyRecord : null" @started="openAudit" @image-selected="openImageUpload" @stop-image="imageWorkflow?.stopRun()" />
          </div>
        </section>

        <ChartUpload v-if="route.historyId && historyRecord" :key="route.historyId" ref="imageWorkflow" :history-record="historyRecord" embedded @running-change="imageRunning = $event" @history-updated="refreshHistory" />
        <p v-else-if="route.historyId" class="home">{{ historyError || '正在恢复历史记录…' }}</p>
        <ChartUpload v-else-if="imageUpload" :key="imageRunId" ref="imageWorkflow" :initial-files="imageUpload" embedded @running-change="imageRunning = $event" @history-updated="refreshHistory" />


        <section v-if="recent.length" class="recent">
          <div class="recent-head">
            <h2>本次会话的任务</h2>
            <p class="hint">任务编号由后端生成，刷新页面后仍可通过任务页继续查看。</p>
          </div>
          <ul class="recent-list">
            <li v-for="t in recent" :key="t.id" class="recent-item">
              <button class="recent-main" @click="navigate('#/audit/' + encodeURIComponent(t.id))">
                <span class="recent-id mono">#{{ t.id }}</span>
                <span class="recent-time">{{ dateTimeText(t.at) }}</span>
                <span class="recent-status">{{ auditStatusText(t.status) }}</span>
                <AppIcon name="chevron" :size="13" class="recent-arrow" />
              </button>
              <button class="btn btn-ghost btn-sm" title="从列表移除" @click="removeRecent(t.id)">
                <AppIcon name="close" :size="12" />
              </button>
            </li>
          </ul>
        </section>

      </div>

      <!-- 任务页 -->
      <AuditWorkspace
        v-else
        :key="route.id"
        :audit-id="route.id"
        :initial-status="route.initialStatus"
        @exit="goHome"
        @settings="openSettings"
      />
      <footer v-if="isHome" class="home-foot">
        <span>ChartAudit · 本地演示</span>
        <span class="dot-sep">·</span>
        <span>核验结论仅说明提交材料在已检查项目上的吻合情况，不判断科学结论是否成立。</span>
      </footer>
    </main>

    <ProviderDialog v-if="settingsOpen" @close="closeSettings" @saved="onProviderSaved" />

    <div class="toasts">
      <div v-for="t in toasts" :key="t.id" class="toast" :class="'tone-' + t.tone">
        <AppIcon :name="t.tone === 'error' ? 'alert' : t.tone === 'success' ? 'check' : 'scan'" :size="14" />
        <span>{{ t.message }}</span>
        <button class="toast-close" @click="dismissToast(t.id)"><AppIcon name="close" :size="12" /></button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.app-shell { display: flex; flex-direction: column; height: 100vh; height: 100dvh; overflow: hidden; }
.topbar {
  position: sticky; top: 0; z-index: 40;
  display: flex; align-items: center; gap: 20px;
  height: var(--header-h);
  padding: 0 20px;
  background: rgba(255, 255, 255, .88);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--border);
  flex: none;
}
.brand { display: flex; align-items: center; gap: 9px; cursor: pointer; flex: none; }
.logo {
  display: grid; place-items: center;
  width: 32px; height: 32px;
  border-radius: 8px;
  background: linear-gradient(150deg, #2b62bf, #163d80);
  color: #fff;
  box-shadow: 0 2px 6px rgba(30, 79, 163, .28);
}
.brand-text { display: flex; flex-direction: column; line-height: 1.25; }
.brand-text strong { font-size: 14px; font-weight: 700; letter-spacing: .3px; }
.brand-text span { font-size: 10.5px; color: var(--muted); letter-spacing: .5px; }
.topnav { display: flex; gap: 2px; margin-left: 8px; }
.nav-item {
  display: inline-flex; align-items: center; gap: 5px;
  height: 30px; padding: 0 10px;
  border: 1px solid transparent; border-radius: 6px;
  background: transparent; color: var(--muted);
  font-size: 12.5px; cursor: pointer;
}
.nav-item:hover { background: var(--surface-3); color: var(--text); }
.nav-item.active { background: var(--primary-soft); color: var(--primary); border-color: var(--primary-line); font-weight: 600; }
.top-right { margin-left: auto; display: flex; align-items: center; gap: 10px; }
.history-wrap { position: relative; }
.history-panel { position: absolute; right: 0; top: 36px; z-index: 100; width: min(360px, 85vw); max-height: 60vh; overflow-y: auto; padding: 12px; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; box-shadow: var(--shadow-sm); }
.history-row { display: flex; align-items: center; gap: 10px; border-top: 1px solid var(--border); padding: 10px 0; }
.history-item { display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1; border: 0; background: transparent; padding: 0; text-align: left; color: var(--text); cursor: pointer; }
.history-thumb { width: 54px; height: 54px; flex: none; object-fit: contain; background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; }
.history-placeholder { display: grid; place-items: center; color: var(--text-2); }
.history-text { min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.history-text strong { overflow-wrap: anywhere; font-size: 13px; }
.history-text small { color: var(--text-2); font-size: 12px; }
.history-delete { flex: none; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; background: white; color: var(--text); cursor: pointer; }
.health {
  display: inline-flex; align-items: center; gap: 5px;
  font-size: 11px; color: var(--muted);
  padding: 2px 8px; border-radius: 999px;
  border: 1px solid var(--border); background: var(--surface-2);
  white-space: nowrap;
}
.h-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--faint); }
.health.ok { color: var(--pass); background: var(--pass-soft); border-color: var(--pass-line); }
.health.ok .h-dot { background: var(--pass); }
.health.bad { color: var(--fail); background: var(--fail-soft); border-color: var(--fail-line); }
.health.bad .h-dot { background: var(--fail); }
.provider-pill {
  display: inline-flex; align-items: center; gap: 5px;
  max-width: 200px; height: 28px; padding: 0 9px;
  border: 1px solid var(--border); border-radius: 999px;
  background: var(--surface); color: var(--text-2);
  font-size: 11px; cursor: pointer;
}
.provider-pill:hover { border-color: var(--primary-line); color: var(--primary); }
.app-main { flex: 1; min-height: 0; display: flex; flex-direction: column; overflow: hidden; }

.home {
  width: 100%; margin: 0 auto; box-sizing: border-box;
  padding: 34px 24px 40px;
  display: flex; flex-direction: column; gap: 30px;
  flex: 1; min-height: 0; overflow-y: auto;
}
.home > * { width: 100%; max-width: 1180px; margin-left: auto; margin-right: auto; box-sizing: border-box; flex-shrink: 0; }
.hero { display: grid; grid-template-columns: minmax(0, 1.08fr) minmax(360px, .92fr); gap: 36px; align-items: start; }
.eyebrow {
  display: inline-flex; align-items: center; gap: 5px;
  font-size: 11px; letter-spacing: 1.1px; color: var(--primary);
  background: var(--primary-soft); border: 1px solid var(--primary-line);
  padding: 2px 9px; border-radius: 999px;
}
.hero-copy h1 {
  margin: 14px 0 10px;
  font-size: 34px; font-weight: 720; letter-spacing: -.6px;
  line-height: 1.28; color: var(--text);
}
.lead { font-size: 14px; line-height: 1.85; color: var(--text-2); max-width: 560px; }
.points { list-style: none; margin: 20px 0 0; padding: 0; display: flex; flex-direction: column; gap: 12px; }
.points li { display: flex; gap: 10px; align-items: flex-start; }
.points .pt-ico {
  display: grid; place-items: center;
  width: 26px; height: 26px; flex: none;
  border-radius: 7px; background: var(--surface); color: var(--primary);
  border: 1px solid var(--border); box-shadow: var(--shadow-sm);
}
.points strong { display: block; font-size: 12.5px; font-weight: 650; }
.points span { display: block; font-size: 12px; color: var(--muted); line-height: 1.6; }
.hero-meta { margin-top: 18px; }
.meta-chip {
  display: inline-flex; align-items: center; gap: 5px;
  font-size: 11px; color: var(--muted);
  background: var(--surface); border: 1px solid var(--border);
  padding: 3px 9px; border-radius: 6px;
}
.hero-card { padding: 16px 16px 13px; display: flex; flex-direction: column; gap: 12px; }
.card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
.card-head h2 { font-size: 15px; font-weight: 680; }
.card-head p { font-size: 11.5px; color: var(--muted); margin-top: 1px; }
.step-chip {
  font-size: 10px; color: var(--primary); background: var(--primary-soft);
  border: 1px solid var(--primary-line); border-radius: 999px; padding: 1px 7px;
}
.card-foot {
  display: flex; align-items: center; gap: 4px;
  font-size: 10.5px; color: var(--faint);
  border-top: 1px dashed var(--border); padding-top: 9px;
}
.card-foot code { font-size: 10.5px; }
.demo-entry {
  display: flex; align-items: center; gap: 14px;
  background: linear-gradient(100deg, var(--primary-soft), var(--surface) 55%);
  border: 1px solid var(--primary-line); border-radius: var(--radius-lg);
  padding: 13px 16px; cursor: pointer; box-shadow: var(--shadow-sm);
}
.demo-entry:hover { border-color: var(--primary); transform: translateY(-1px); }
.demo-badge { font-size: 10px; color: var(--primary); border: 1px solid var(--primary-line); background: var(--surface); border-radius: 999px; padding: 3px 8px; white-space: nowrap; }
.demo-copy { display: flex; flex-direction: column; gap: 3px; }
.demo-copy strong { font-size: 13px; font-weight: 680; }
.demo-copy span { font-size: 11.5px; color: var(--muted); line-height: 1.5; }
.demo-arrow { margin-left: auto; font-size: 12px; color: var(--primary); white-space: nowrap; }
.how { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.how-card {
  position: relative;
  padding: 16px 16px 15px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-sm);
  overflow: hidden;
}
.how-num {
  position: absolute; right: 12px; top: 8px;
  font-size: 26px; font-weight: 800; color: var(--surface-3);
  letter-spacing: -1px;
}
.how-card h3 { font-size: 13px; font-weight: 650; margin-bottom: 5px; }
.how-card p { font-size: 12px; line-height: 1.72; color: var(--muted); position: relative; }
.recent { display: flex; flex-direction: column; gap: 8px; }
.recent-head { display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
.recent-head h2 { font-size: 13px; font-weight: 650; }
.recent-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 5px; }
.recent-item {
  display: flex; align-items: center; gap: 4px;
  background: var(--surface); border: 1px solid var(--border); border-radius: 8px;
  padding: 2px 6px 2px 0;
}
.recent-main {
  flex: 1; min-width: 0;
  display: flex; align-items: center; gap: 12px;
  padding: 8px 12px;
  border: none; background: none; cursor: pointer; text-align: left;
  color: var(--text-2); font-size: 12px;
}
.recent-main:hover { color: var(--primary); }
.recent-id { font-size: 12px; color: var(--text); font-weight: 600; }
.recent-time { font-size: 11px; color: var(--faint); }
.recent-status { font-size: 11px; color: var(--muted); margin-left: auto; }
.recent-arrow { color: var(--faint); }
.home-foot {
  display: flex; align-items: center; justify-content: center; text-align: center; gap: 6px; flex-wrap: wrap;
  flex: none; width: 100%; box-sizing: border-box;
  font-size: 11px; color: var(--faint);
  border-top: 1px solid var(--border); padding: 14px 24px;
}
.dot-sep { opacity: .5; }
.token-note {
  margin-left: auto; border: none; background: none; cursor: pointer;
  color: var(--nosrc); font-size: 11px; text-decoration: underline dotted;
}

.toasts { position: fixed; right: 18px; bottom: 18px; z-index: 120; display: flex; flex-direction: column; gap: 8px; }
.toast {
  display: flex; align-items: center; gap: 7px;
  min-width: 200px; max-width: 380px;
  padding: 8px 10px;
  border-radius: 8px;
  background: #1f2b40; color: #fff;
  font-size: 12px;
  box-shadow: 0 10px 30px -12px rgba(16, 32, 58, .5);
  animation: rise .18s ease-out;
}
.toast.tone-error { background: #8f1d14; }
.toast.tone-success { background: #14532d; }
.toast-close { margin-left: auto; border: none; background: none; color: rgba(255, 255, 255, .7); cursor: pointer; padding: 2px; }
.toast-close:hover { color: #fff; }

@media (max-width: 980px) {
  .hero { grid-template-columns: 1fr; gap: 22px; }
  .hero-copy h1 { font-size: 27px; }
  .how { grid-template-columns: 1fr; }
  .topnav { display: none; }
  .health { display: none; }
}
@media (max-width: 640px) {
  .topbar { padding: 0 12px; gap: 10px; }
  .home { padding: 20px 14px 30px; }
  .provider-pill { max-width: 130px; }
}
</style>
