const FULL_IMAGE_BOX = [0, 0, 1, 1]

/**
 * Continue a VLM-detected, single full-image candidate directly into the existing
 * Step 3 reader. PDF geometry and composite detections always stay user-selected.
 */
export function continueSingleImageCandidate(regionResult, readRegion) {
  if (regionResult?.kind !== 'image'
      || regionResult?.detection_method !== 'vlm'
      || regionResult?.is_composite !== false
      || !Array.isArray(regionResult.pages)
      || regionResult.pages.length !== 1) return null

  const page = regionResult.pages[0]
  const candidates = page?.candidates
  if (!Array.isArray(candidates) || candidates.length !== 1) return null

  const candidate = candidates[0]
  const types = candidate?.chart_types
  const bars = ['bar', 'grouped_bar', 'stacked_bar']
  if (!Array.isArray(types) || !types.some(type => bars.includes(type))
      || !types.every(type => bars.includes(type) || type === 'line')
      || (types.includes('line') && !candidate.shared_axes_group)) return null
  if (candidate?.review_required === true
      || !Array.isArray(candidate.box)
      || candidate.box.length !== FULL_IMAGE_BOX.length
      || !candidate.box.every((coordinate, index) => coordinate === FULL_IMAGE_BOX[index])) return null

  return readRegion(candidate, page)
}

export function sourceCellLabel(row) {
  const sheet = row?.source_sheet
  const cell = row?.source_cell
  if (!cell) return ''
  const address = !sheet || cell.startsWith(sheet + '!') ? cell : sheet + '!' + cell
  return address.replace(/(^|!)([A-Z]{1,3}[1-9]\d*):\2 \(mean, n=1\)$/, '$1$2')
}

export function chartReadStatus(row) {
  if (row.chart_read_status) return row.chart_read_status
  if (row.comparison_status === 'not_read') return 'not_read'
  return row.comparison_status === 'unmatched_chart' ? row.status : null
}

export function comparisonReason(row) {
  const read = row.chart_read_reason?.trim()
  const comparison = row.comparison_reason?.trim()
  if (read && comparison && read !== comparison) return '读图：' + read + '；对照：' + comparison
  return read || comparison || row.reason || '—'
}
