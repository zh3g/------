const DB_NAME = 'chartaudit-history'
const STORE_NAME = 'records'
const DB_VERSION = 1
const BASE = '/api/persistence/history'
let migration
const queues = new Map()
const deleted = new Set()
const uploadedFiles = new Map()

function openDb() {
  if (typeof indexedDB === 'undefined') return Promise.resolve(null)
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, DB_VERSION)
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(STORE_NAME)) request.result.createObjectStore(STORE_NAME, { keyPath: 'id' })
    }
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error || new Error('历史数据库打开失败'))
  })
}

async function legacyAction(mode, action) {
  const db = await openDb()
  if (!db) return mode === 'readonly' ? [] : undefined
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, mode)
    let request
    try { request = action(tx.objectStore(STORE_NAME)) } catch (error) { db.close(); reject(error); return }
    tx.oncomplete = () => { db.close(); resolve(request?.result) }
    tx.onerror = tx.onabort = () => { db.close(); reject(tx.error || new Error('历史数据库操作失败')) }
  })
}

async function checkedFetch(url, options) {
  const response = await fetch(url, options)
  if (!response.ok) {
    let message = ''
    try { const body = await response.json(); message = body.error || body.detail || '' } catch { /* non-JSON error */ }
    const error = new Error(message || `持久化服务请求失败（HTTP ${response.status}）`)
    error.status = response.status
    throw error
  }
  return response
}

function endpoint(id) { return `${BASE}/${encodeURIComponent(id)}` }

function serialize(record) {
  const { imageBlob, sourceBlob, image_url, source_url, ...data } = record
  const form = new FormData()
  form.append('record', JSON.stringify(data))
  const previous = uploadedFiles.get(record.id) || {}
  if (imageBlob && imageBlob !== previous.imageBlob) form.append('imageBlob', imageBlob, record.imageName || 'image')
  if (sourceBlob && sourceBlob !== previous.sourceBlob) form.append('sourceBlob', sourceBlob, record.sourceName || 'source')
  if (!sourceBlob) form.append('clearSource', '1')
  return form
}

async function writeRemote(record, createOnly = false) {
  const response = await checkedFetch(endpoint(record.id) + (createOnly ? '?create_only=1' : '?ack=1'), {
    method: 'PUT', body: serialize(record),
  })
  uploadedFiles.set(record.id, { imageBlob: record.imageBlob, sourceBlob: record.sourceBlob })
  return (await response.json()).record
}

// Only remove an IndexedDB record after the server acknowledges the complete
// record and both file uploads. Conflicts remain untouched for manual recovery.
async function migrateLegacy() {
  const records = await legacyAction('readonly', (store) => store.getAll())
  for (const record of records || []) {
    try {
      await writeRemote(record, true)
    } catch (error) {
      if (error.status === 409) {
        console.warn('旧历史与服务端记录冲突，已保留浏览器副本', record.id)
        continue
      }
      throw error
    }
    await legacyAction('readwrite', (store) => store.delete(record.id))
  }
}

function ensureMigration() {
  if (!migration) migration = migrateLegacy().catch((error) => { migration = null; throw error })
  return migration
}

function enqueue(id, action) {
  const previous = queues.get(id) || Promise.resolve()
  const next = previous.catch(() => {}).then(action)
  queues.set(id, next)
  next.finally(() => { if (queues.get(id) === next) queues.delete(id) }).catch(() => {})
  return next
}

export function saveHistoryRecord(record) {
  if (deleted.has(record.id)) return Promise.resolve()
  return enqueue(record.id, async () => {
    await ensureMigration()
    if (deleted.has(record.id)) return
    await writeRemote({ ...record, updatedAt: Date.now() })
  })
}

export async function listHistoryRecords() {
  await ensureMigration()
  const response = await checkedFetch(BASE + '?summary=1')
  const body = await response.json()
  return (body.items || []).sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
}

export async function getHistoryRecord(id) {
  await ensureMigration()
  const response = await checkedFetch(endpoint(id))
  const record = (await response.json()).record
  if (!record) return null
  for (const key of ['image', 'source']) {
    if (record[`${key}_url`]) {
      const fileResponse = await checkedFetch(record[`${key}_url`])
      record[`${key}Blob`] = await fileResponse.blob()
    }
  }
  return record
}

export function deleteHistoryRecord(id) {
  deleted.add(id)
  return enqueue(id, async () => {
    try {
      await ensureMigration()
      await checkedFetch(endpoint(id), { method: 'DELETE' })
      uploadedFiles.delete(id)
    } finally {
      deleted.delete(id)
    }
  })
}

export function historyFile(blob, filename, type = blob?.type || 'application/octet-stream') {
  return blob ? new File([blob], filename || 'restored-file', { type }) : null
}
