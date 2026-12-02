// The backend fits value = slope * pixel + intercept over all ticks.
function inverseAxis(ticks) {
  if (!Array.isArray(ticks) || ticks.length < 2) return null
  const pairs = ticks.map(t => [Number(t.pixel), Number(t.value)])
  if (pairs.some(p => !p.every(Number.isFinite))) return null
  const mx = pairs.reduce((s, p) => s + p[0], 0) / pairs.length
  const my = pairs.reduce((s, p) => s + p[1], 0) / pairs.length
  const variance = pairs.reduce((s, p) => s + (p[0] - mx) ** 2, 0)
  const slope = pairs.reduce((s, p) => s + (p[0] - mx) * (p[1] - my), 0) / variance
  if (!Number.isFinite(slope) || Math.abs(slope) < 1e-15) return null
  return value => (value - my) / slope + mx
}

export function sourceMarkers(rows, rule, size) {
  const x = inverseAxis(rule?.x_ticks), y = inverseAxis(rule?.y_ticks)
  const box = rule?.plot_box
  const validBox = Array.isArray(box) && box.length === 4 && box.every(Number.isFinite) && box[0] < box[2] && box[1] < box[3]
  const markers = [], unavailable = []
  for (const row of rows) {
    if (row.result === '存在位置候选') continue
    if (row.result !== '无候选，请检查' || !x || !y || !validBox || !Array.isArray(size) || !size.every(Number.isFinite) || row.x === '' || row.y === '' || !Number.isFinite(Number(row.x)) || !Number.isFinite(Number(row.y))) {
      unavailable.push(row); continue
    }
    const px = x(Number(row.x)), py = y(Number(row.y))
    if (!Number.isFinite(px) || !Number.isFinite(py) || px < box[0] || px >= box[2] || py < box[1] || py >= box[3] || px < 0 || py < 0 || px >= size[0] || py >= size[1]) {
      unavailable.push(row); continue
    }
    markers.push({ row, x: px, y: py })
  }
  return { markers, unavailable }
}

export function regionBox(row, size) {
  let box = row?.pixel_box
  try { if (typeof box === 'string') box = JSON.parse(box) } catch { return null }
  if (!Array.isArray(box) || box.length !== 4 || !box.every(Number.isFinite) || !Array.isArray(size) || !size.every(Number.isFinite)) return null
  const [x0, y0, x1, y1] = box
  if (x0 < 0 || y0 < 0 || x1 < x0 || y1 < y0 || x1 >= size[0] || y1 >= size[1]) return null
  return { row, x: x0, y: y0, width: x1 - x0 + 1, height: y1 - y0 + 1 }
}
