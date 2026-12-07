import { reactive, ref } from 'vue'
import { api } from './api'

/** 供应商列表（服务端为准） */
export const providers = ref([])
export const defaultProviderId = ref('')
export const providersState = reactive({ loaded: false, loading: false, error: '' })

/**
 * 管理员令牌：只保存在内存，绝不写入 localStorage / sessionStorage，
 * 也绝不在界面上回显。刷新页面即失效，需要重新输入。
 */
export const adminToken = ref('')

export const health = reactive({ checked: false, checking: false, ok: false, detail: '' })

export const toasts = ref([])
let toastSeq = 0

export function toast(message, tone = 'info', ttl = 4200) {
  const id = ++toastSeq
  toasts.value.push({ id, message, tone })
  window.setTimeout(() => {
    toasts.value = toasts.value.filter((t) => t.id !== id)
  }, ttl)
}

export function dismissToast(id) {
  toasts.value = toasts.value.filter((t) => t.id !== id)
}

export async function checkHealth() {
  health.checking = true
  try {
    await api.health()
    health.ok = true
    health.detail = '接口可用'
  } catch (err) {
    health.ok = false
    health.detail = err.message || '接口不可达'
  } finally {
    health.checked = true
    health.checking = false
  }
  return health.ok
}

export async function loadProviders({ silent = false } = {}) {
  providersState.loading = true
  try {
    const data = await api.listProviders()
    const list = Array.isArray(data?.providers) ? data.providers : []
    providers.value = list.map((p) => ({
      id: String(p.id),
      name: p.name || '未命名供应商',
      baseUrl: p.base_url || '',
      model: p.model || '',
      hasKey: !!p.has_key,
      builtin: !!p.builtin
    }))
    defaultProviderId.value = data?.default_id != null ? String(data.default_id) : ''
    providersState.error = ''
    providersState.loaded = true
  } catch (err) {
    providersState.error = err.message || '读取供应商列表失败'
    if (!silent) toast(providersState.error, 'error')
  } finally {
    providersState.loading = false
  }
}

export async function addProvider(payload) {
  const data = await api.createProvider({ ...payload, adminToken: adminToken.value })
  await loadProviders({ silent: true })
  return data?.provider || null
}

export async function updateProvider(id, payload) {
  const data = await api.updateProvider(id, { ...payload, adminToken: adminToken.value })
  await loadProviders({ silent: true })
  return data?.provider || null
}

export async function removeProvider(id) {
  await api.deleteProvider(id, adminToken.value)
  if (defaultProviderId.value === String(id)) defaultProviderId.value = ''
  await loadProviders({ silent: true })
}
