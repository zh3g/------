import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { sha256Hex } from '../utils/sha256.js'

test('HTTP fallback agrees with SHA-256 across padding and block boundaries', () => {
  for (const length of [0, 1, 55, 56, 63, 64, 65, 513]) {
    const data = Uint8Array.from({ length }, (_, i) => i & 255)
    assert.equal(sha256Hex(data.buffer), createHash('sha256').update(data).digest('hex'))
  }
})
