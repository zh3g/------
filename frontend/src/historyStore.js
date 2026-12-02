const DB_NAME = 'chartaudit-history'
const STORE_NAME = 'records'
const DB_VERSION = 1

function openDb() {
  if (typeof indexedDB === 'undefined') return Promise.reject(new Error('当前浏览器不支持 IndexedDB'))
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, DB_VERSION)
    request.onupgradeneeded = () => {
      const db = request.result
      if (!db.objectStoreNames.contains(STORE_NAME)) db.createObjectStore(STORE_NAME, { keyPath: 'id' })
    }
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error || new Error('历史数据库打开失败'))
  })
}

async function withStore(mode, action) {
  const db = await openDb()
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, mode)
    const store = tx.objectStore(STORE_NAME)
    let value
    try { value = action(store) } catch (error) { db.close(); reject(error); return }
    tx.oncomplete = () => { db.close(); resolve(value?.result) }
    tx.onerror = tx.onabort = () => { db.close(); reject(tx.error || new Error('历史记录保存失败')) }
  })
}

/** Persists workflow state and uploaded File/Blob objects locally; credentials are never included. */
export function saveHistoryRecord(record) {
  const now = Date.now()
  return withStore('readwrite', (store) => store.put({ ...record, updatedAt: now }))
}

export async function listHistoryRecords() {
  const db = await openDb()
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, 'readonly')
    const request = tx.objectStore(STORE_NAME).getAll()
    request.onsuccess = () => resolve((request.result || []).sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0)))
    request.onerror = () => reject(request.error || new Error('历史记录读取失败'))
    tx.oncomplete = () => db.close()
    tx.onerror = tx.onabort = () => { db.close(); reject(tx.error || new Error('历史记录读取失败')) }
  })
}

export async function getHistoryRecord(id) {
  const db = await openDb()
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, 'readonly')
    const request = tx.objectStore(STORE_NAME).get(id)
    request.onsuccess = () => resolve(request.result || null)
    request.onerror = () => reject(request.error || new Error('历史记录读取失败'))
    tx.oncomplete = () => db.close()
    tx.onerror = tx.onabort = () => { db.close(); reject(tx.error || new Error('历史记录读取失败')) }
  })
}

export async function deleteHistoryRecord(id) {
  return withStore('readwrite', (store) => store.delete(id))
}

export function historyFile(blob, filename, type = blob?.type || 'application/octet-stream') {
  return blob ? new File([blob], filename || 'restored-file', { type }) : null
}
