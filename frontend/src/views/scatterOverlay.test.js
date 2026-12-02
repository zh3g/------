import { test } from 'node:test'
import assert from 'node:assert/strict'
import { sourceMarkers, regionBox } from './scatterOverlay.js'
const rule = { plot_box: [0, 0, 100, 100], x_ticks: [{pixel: 0, value: 0}, {pixel: 50, value: 5}, {pixel: 100, value: 10}], y_ticks: [{pixel: 0, value: 10}, {pixel: 100, value: 0}] }
const row = { x: '5', y: '2', result: '无候选，请检查' }
test('multi-tick least squares and reversed axis', () => {
  const { markers } = sourceMarkers([row], rule, [101, 101])
  assert.equal(markers.length, 1)
  assert.ok(Math.abs(markers[0].x - 50) < 1e-8)
  assert.ok(Math.abs(markers[0].y - 80) < 1e-8)
})
test('out of bounds, invalid and matched are not drawn', () => {
  const rows = [row, {...row, x: '999'}, {...row, x: ''}, {...row, result: '不可比较'}, {...row, result: '存在位置候选'}]
  const result = sourceMarkers(rows, rule, [101, 101])
  assert.equal(result.markers.length, 1); assert.equal(result.unavailable.length, 3)
  assert.equal(sourceMarkers([row], {...rule, x_ticks: []}, [101, 101]).unavailable.length, 1)
})
test('inclusive crop region coordinates and JSON validation', () => {
  assert.deepEqual(regionBox({pixel_box: '[1,2,1,2]'}, [100,100]).width, 1)
  assert.equal(regionBox({pixel_box: '[0,0,100,1]'}, [100,100]), null)
  assert.equal(regionBox({pixel_box: 'bad'}, [100,100]), null)
})
