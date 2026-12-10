import test from 'node:test'
import assert from 'node:assert/strict'
import { continueSingleImageCandidate } from './chartUploadRegionFlow.js'

function candidate(overrides = {}) {
  return { id: 'P1', box: [0, 0, 1, 1], review_required: false, ...overrides }
}

function response({ kind = 'image', detection_method = 'vlm', is_composite = false, item = candidate() } = {}) {
  return { kind, detection_method, is_composite, pages: [{ page: 1, candidates: [item] }] }
}

test('single full-image VLM candidate immediately invokes existing Step 3 reader', async () => {
  const payload = response({
    item: candidate({ chart_types: ['bar', 'line'], shared_axes_group: 'axes-1' }),
  })
  let call
  const readResult = { status: 'image_only' }

  const result = await continueSingleImageCandidate(payload, (selected, page) => {
    call = { selected, page }
    return Promise.resolve(readResult)
  })

  assert.deepEqual(call, { selected: payload.pages[0].candidates[0], page: payload.pages[0] })
  assert.equal(result, readResult)
})

test('composite, PDF, uncertain-boundary, and non-full-image candidates remain manual', () => {
  const cases = [
    response({ is_composite: true }),
    response({ kind: 'pdf', detection_method: 'geometry' }),
    response({ item: candidate({ review_required: true }) }),
    response({ item: candidate({ box: [0.01, 0, 1, 1] }) }),
  ]
  let calls = 0

  for (const payload of cases) {
    assert.equal(continueSingleImageCandidate(payload, () => { calls += 1 }), null)
  }
  assert.equal(calls, 0)
})

test('only one page with exactly one candidate can auto-continue', () => {
  const multipleCandidates = response()
  multipleCandidates.pages[0].candidates.push(candidate({ id: 'P2' }))
  const multiplePages = response()
  multiplePages.pages.push({ page: 2, candidates: [candidate()] })

  assert.equal(continueSingleImageCandidate(multipleCandidates, () => assert.fail('must remain manual')), null)
  assert.equal(continueSingleImageCandidate(multiplePages, () => assert.fail('must remain manual')), null)
})
import { barEvidenceImages } from './chartUploadRegionFlow.js'

test('subplot preview and pie overlays retain the same original and enhanced images as the reader', () => {
  const candidate = { preview_data_url: 'original-preview', enhanced_preview_data_url: 'enhanced-preview',
    enhancement: { status: 'enhanced', reader_input: 'enhanced' } }
  assert.deepEqual(barEvidenceImages(candidate).map(p => p.sources), [['original-preview'], ['enhanced-preview']])
  const result = { ...candidate, reader_image_data_url: 'reader-png' }
  assert.deepEqual(barEvidenceImages(result)[1].sources, ['reader-png', 'enhanced-preview'])
  assert.equal(barEvidenceImages({ ...result, enhancement: { status: 'legacy_rule', reader_input: 'original' } }).length, 1)
})
