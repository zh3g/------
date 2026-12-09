import test from 'node:test'
import assert from 'node:assert/strict'
import { deleteHistoryRecord, listHistoryRecords, saveHistoryRecord } from '../historyStore.js'

test('a migration conflict preserves its local copy and leaves other history operations available', async t => {
  const legacy = new Map(['existing', 'new'].map(id => [id, { id }]))
  const db = {
    close() {},
    transaction() {
      const tx = {
        objectStore: () => ({
          getAll: () => ({ result: [...legacy.values()] }),
          delete: id => { legacy.delete(id) },
        }),
      }
      queueMicrotask(() => tx.oncomplete())
      return tx
    },
  }
  const original = Object.getOwnPropertyDescriptor(globalThis, 'indexedDB')
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'indexedDB', original)
    else delete globalThis.indexedDB
  })
  globalThis.indexedDB = { open() {
    const request = { result: db }
    queueMicrotask(() => request.onsuccess())
    return request
  } }
  const warnings = t.mock.method(console, 'warn', () => {})
  const uploads = []
  const listUrls = []
  const saveUrls = []
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url.endsWith('existing?create_only=1')) return Response.json({ error: 'conflict' }, { status: 409 })
    if (options?.method === 'PUT') uploads.push(options.body.has('imageBlob'))
    if (!options) listUrls.push(url)
    if (url.includes('/sample') && options?.method === 'PUT') saveUrls.push(url)
    return Response.json({ items: [{ id: 'new' }], record: {} })
  })
  assert.deepEqual(await listHistoryRecords(), [{ id: 'new' }])
  assert.deepEqual([...legacy.keys()], ['existing'])
  assert.equal(warnings.mock.callCount(), 1)
  const record = { id: 'sample', imageBlob: new Blob(['photo']) }
  await saveHistoryRecord(record)
  await saveHistoryRecord(record)
  await deleteHistoryRecord(record.id)
  await saveHistoryRecord(record)
  assert.deepEqual(uploads, [false, true, false, true])
  assert.deepEqual(listUrls, ['/api/persistence/history?summary=1'])
  assert.deepEqual(saveUrls, Array(3).fill('/api/persistence/history/sample?ack=1'))
})
