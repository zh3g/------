// Only these non-secret launcher preferences may cross the settings API boundary.
const FIELDS = ['provider_id', 'audit_mode']

function clean(settings) {
  const result = {}
  if (typeof settings?.provider_id === 'string' && settings.provider_id.length <= 128) result.provider_id = settings.provider_id
  if (settings?.audit_mode === 'auto' || settings?.audit_mode === 'manual') result.audit_mode = settings.audit_mode
  return result
}

async function jsonRequest(fetcher, method, settings) {
  const options = { method, headers: { Accept: 'application/json' } }
  if (method === 'PUT') {
    options.headers['Content-Type'] = 'application/json'
    options.body = JSON.stringify({ settings })
  }
  const response = await fetcher('/api/persistence/settings', options)
  let body = null
  try { body = await response.json() } catch { /* show a generic error */ }
  if (!response.ok) throw new Error(typeof body?.error === 'string' ? body.error : `HTTP ${response.status}`)
  if (!body || typeof body.settings !== 'object' || Array.isArray(body.settings) || body.settings === null) throw new Error('设置响应格式无效')
  return body.settings
}

/** Merge delayed reads per field and serialize full-replacement writes. */
export function createLauncherSettings({ initial, onChange, fetcher = fetch }) {
  let values = { provider_id: '', audit_mode: 'auto', ...clean(initial) }
  let ready = false
  let dirty = new Set()
  let activeRead = null
  let activeWrite = null
  let error = ''
  let disposed = false
  const notify = () => { if (!disposed) onChange({ values: { ...values }, error, ready }) }

  async function flush() {
    if (!ready || activeWrite || !dirty.size || disposed) return activeWrite
    const snapshot = { ...values }
    const written = new Set(dirty)
    dirty.clear()
    activeWrite = jsonRequest(fetcher, 'PUT', snapshot)
    try {
      await activeWrite
      error = ''
    } catch (e) {
      for (const key of written) dirty.add(key)
      error = `设置保存失败：${e.message || '网络不可用'}`
    } finally {
      activeWrite = null
      notify()
    }
    // On error, retain pending changes for explicit retry; avoid an infinite loop.
    if (!error && dirty.size) return flush()
  }

  async function load() {
    if (activeRead || disposed) return activeRead
    activeRead = jsonRequest(fetcher, 'GET')
    try {
      const saved = clean(await activeRead)
      for (const key of FIELDS) if (!dirty.has(key) && key in saved) values[key] = saved[key]
      ready = true
      error = ''
    } catch (e) {
      error = `设置读取失败：${e.message || '网络不可用'}；当前选择仅在本页生效。`
    } finally {
      activeRead = null
      notify()
    }
    if (ready) await flush()
  }

  function update(key, value) {
    const safe = clean({ [key]: value })
    if (!(key in safe)) return
    values[key] = safe[key]
    dirty.add(key)
    notify()
    void flush()
  }

  function retry() { return ready ? flush() : load() }
  function dispose() { disposed = true }
  return { load, update, retry, dispose }
}
