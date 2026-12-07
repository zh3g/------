/**
 * ChartAudit 统一接口客户端。
 * 约定（与后端联调）：
 *   GET    /api/health
 *   GET    /api/providers                       -> {providers:[{id,name,base_url,model,has_key}], default_id}
 *   POST   /api/providers      X-Admin-Token     {name,base_url,model,api_key} -> {provider}
 *   DELETE /api/providers/<id> X-Admin-Token
 *   POST   /api/audits         multipart(pdf, source?, provider_id?, mode?)
 *   GET    /api/audits/<id>    -> {id,status,error,pdf_name,source_name,findings,events}
 *   GET    /api/audits/<id>/pdf           原始 PDF
 *   GET    /api/audits/<id>/source        -> {sheets:[{name,rows}]}
 *   POST   /api/audits/<id>/resolve       {finding_id, action:'ai'|'human', choice?}
 *   POST   /api/demo                      内置演示（可选挂载）-> {id,status}
 * 所有错误统一为 {error:string}。
 */

export class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.payload = payload
  }
}

async function parseBody(res) {
  const type = res.headers.get('content-type') || ''
  if (type.includes('application/json')) {
    try { return await res.json() } catch { return null }
  }
  try { return await res.text() } catch { return null }
}

function errorText(payload, fallback, status) {
  if (payload && typeof payload === 'object') {
    const msg = payload.error || payload.detail || payload.message
    if (msg && typeof msg === 'string') return msg
  }
  if (typeof payload === 'string') {
    const trimmed = payload.trim()
    // HTML 错误页或网关返回的整页内容不适合直接展示
    if (trimmed && !trimmed.startsWith('<')) {
      return trimmed.length > 300 ? trimmed.slice(0, 300) + '…' : trimmed
    }
  }
  return fallback || (status ? `请求失败（HTTP ${status}）` : '请求失败')
}

function httpFallback(status) {
  if (status === 401 || status === 403) return `没有权限（HTTP ${status}），请检查管理员令牌。`
  if (status === 404) return '接口不存在（HTTP 404），请确认后端已挂载该路由。'
  if (status >= 500) return `后端服务异常（HTTP ${status}），请稍后重试。`
  return `请求失败（HTTP ${status}）`
}

async function request(path, { method = 'GET', json, body, headers = {}, signal } = {}) {
  const init = { method, headers: { Accept: 'application/json', ...headers }, signal }
  if (json !== undefined) {
    init.body = JSON.stringify(json)
    init.headers['Content-Type'] = 'application/json'
  } else if (body !== undefined) {
    init.body = body
  }
  let res
  try {
    res = await fetch(path, init)
  } catch (err) {
    if (err && err.name === 'AbortError') throw err
    throw new ApiError('无法连接后端服务（' + path + '）。请确认服务已启动，或调整 VITE_API_PROXY / 同源部署。', 0)
  }
  const payload = await parseBody(res)
  if (!res.ok) {
    throw new ApiError(errorText(payload, httpFallback(res.status), res.status), res.status, payload)
  }
  return payload
}

export const api = {
  health: (opts) => request('/api/health', opts),

  listProviders: (opts) => request('/api/providers', opts),

  createProvider: ({ adminToken, name, baseUrl, model, apiKey }) =>
    request('/api/providers', {
      method: 'POST',
      headers: { 'X-Admin-Token': adminToken || '' },
      json: { name, base_url: baseUrl, model, api_key: apiKey }
    }),

  updateProvider: (id, { adminToken, name, baseUrl, model, apiKey }) =>
    request(`/api/providers/${encodeURIComponent(id)}`, {
      method: 'PUT',
      headers: { 'X-Admin-Token': adminToken || '' },
      json: { name, base_url: baseUrl, model, api_key: apiKey }
    }),

  deleteProvider: (id, adminToken) =>
    request(`/api/providers/${encodeURIComponent(id)}`, {
      method: 'DELETE',
      headers: { 'X-Admin-Token': adminToken || '' }
    }),

  createAudit: ({ pdf, source, providerId, mode, analysisPage, analysisFocus, onProgress }) =>
    uploadWithProgress('/api/audits', { pdf, source, providerId, mode, analysisPage, analysisFocus }, onProgress),

  exportBundle: (id) => request(`/api/audits/${encodeURIComponent(id)}/bundle`),
  importBundle: (file) => {
    const form = new FormData()
    form.append('bundle', file)
    return request('/api/audits/import', { method: 'POST', body: form })
  },

  startDemo: (demoCase) => request(
    demoCase && demoCase !== 'original' ? '/api/demo?case=' + encodeURIComponent(demoCase) : '/api/demo',
    { method: 'POST' }
  ),

  getAudit: (id, { signal } = {}) => request(`/api/audits/${encodeURIComponent(id)}`, { signal }),

  pdfUrl: (id) => `/api/audits/${encodeURIComponent(id)}/pdf`,

  source: (id, opts) => request(`/api/audits/${encodeURIComponent(id)}/source`, opts),

  resolve: (id, { findingId, action, choice }) =>
    request(`/api/audits/${encodeURIComponent(id)}/resolve`, {
      method: 'POST',
      json: { finding_id: findingId, action, choice }
    })
}

/** 用 XHR 上报 multipart，便于拿到真实上传进度（fetch 在多数浏览器尚无上传进度）。 */
function uploadWithProgress(url, { pdf, source, providerId, mode }, onProgress) {
  return new Promise((resolve, reject) => {
    const form = new FormData()
    form.append('pdf', pdf)
    if (source) form.append('source', source)
    if (providerId) form.append('provider_id', providerId)
    if (mode) {
      form.append('mode', mode)
    }

    const xhr = new XMLHttpRequest()
    xhr.open('POST', url, true)
    xhr.responseType = 'text'
    xhr.setRequestHeader('Accept', 'application/json')

    if (onProgress) {
      xhr.upload.onprogress = (e) => {
        if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100))
      }
    }
    xhr.onload = () => {
      let payload = null
      const raw = xhr.responseText || ''
      if (raw) {
        try { payload = JSON.parse(raw) } catch { payload = raw }
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(payload)
      } else {
        reject(new ApiError(errorText(payload, httpFallback(xhr.status), xhr.status), xhr.status, payload))
      }
    }
    xhr.onerror = () => reject(new ApiError('上传过程中网络中断，请检查后端服务是否可达。', 0))
    xhr.onabort = () => reject(new ApiError('上传已取消。', 0))
    xhr.ontimeout = () => reject(new ApiError('上传超时。', 0))
    xhr.send(form)
  })
}
