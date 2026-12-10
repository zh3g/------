const FULL_IMAGE_BOX = [0, 0, 1, 1]

export function barResultMatchesPanel(result, candidate, page) {
  if (!result || !candidate) return true
  const provenance = result.provenance || {}
  if (provenance.candidate_id && provenance.candidate_id !== candidate.id) return false
  if (provenance.pdf_page != null && provenance.pdf_page !== page?.page) return false
  const expectedHash = candidate.crop_artifact?.crop_sha256
  const recordedHash = provenance.crop_artifact?.crop_sha256
  if (expectedHash && recordedHash && expectedHash !== recordedHash) return false
  // Compare printed letters only. A detector's sequence number is not a panel label.
  const letter = text => String(text || '').trim().match(/^\(?([a-z])\)?$/i)?.[1].toUpperCase()
  const expected = letter(candidate.label)
  const observed = letter(result.chart?.observation?.panel_label)
  return !expected || !observed || expected === observed
}

export function barSourceSelection(result, selection, detection) {
  if (!result) return null
  const provenance = result.provenance || {}
  const valid = c => c?.id && Array.isArray(c.box) && c.box.length === 4 &&
    c.box.every(n => Number.isFinite(n) && n >= 0 && n <= 1) && c.box[0] < c.box[2] && c.box[1] < c.box[3]
  const matches = (candidate, page) => valid(candidate) && barResultMatchesPanel(result, candidate, page) &&
    (!provenance.original_box || (Array.isArray(provenance.original_box) && provenance.original_box.length === 4 &&
      candidate.box.every((n, i) => Math.abs(n - provenance.original_box[i]) < 1e-7)))
  if (selection) return matches(selection.candidate, selection.page)
    ? selection : null
  if (!provenance.candidate_id) return null
  for (const page of detection?.pages || []) {
    const candidate = page.candidates?.find(c => c.id === provenance.candidate_id && valid(c))
    if (candidate && matches(candidate, page)) return { candidate, page }
  }
  const candidate = { id: provenance.candidate_id, label: provenance.candidate_label, box: provenance.original_box,
    chart_types: ['bar'], review_flags: provenance.review_flags || [], review_required: Boolean(provenance.review_required) }
  return valid(candidate) ? { candidate, page: { page: provenance.pdf_page ?? 1, candidates: [candidate] } } : null
}

export function barNeedsSource(result) {
  if (!result) return false
  if (result.source_match_incomplete === true || ['image_only', 'source_unresolved', 'awaiting_selection'].includes(result.status)) return true
  // Historical reports predate the server flag. Limit retries to missing source evidence;
  // a measured disagreement or two possible summary statistics still have verified cells.
  return (result.comparison || []).some(row => ['unmatched_chart', 'missing_survey_source'].includes(row.comparison_status) ||
    row.source_options?.length || (row.status === 'review' && row.value == null && row.source_sheet && row.source_cell &&
    row.category_cell && ['数值为空', '公式没有缓存结果，未补值', '数值单元格不是可读数字（可能为标题/注释）'].includes(row.reason)))
}

function barEvidenceUrl(path, kind) {
  const match = typeof path === 'string' && path.match(/^chart_region_crops\/([a-f0-9]{24}\/[a-f0-9]{16}\/[a-f0-9]{24})\/(crop\.png|enhanced-cwh-[a-f0-9]{24}\.png)$/)
  if (!match || (match[2] === 'crop.png') !== (kind === 'original')) return null
  return `/api/chart-upload/bar-image/${match[1]}/${match[2]}`
}

export function barEvidenceImages(data) {
  if (!data) return []
  const crop = data.provenance?.crop_artifact ?? data.crop_artifact
  const enhancement = data.enhancement ?? data.provenance?.enhancement ?? {}
  const original = {
    kind: 'original', label: '原图', size: enhancement.source_size ?? data.crop_size,
    sources: [barEvidenceUrl(crop?.crop_path, 'original'), data.crop_preview_data_url || data.preview_data_url].filter(Boolean),
  }
  const enhanced = {
    kind: 'enhanced', label: '识别输入图', size: enhancement.output_size,
    // JPEG thumbnails are for browsing; only the saved reader PNG or its inline copy belongs here.
    sources: [barEvidenceUrl(enhancement.reader_input_path || enhancement.output_path, 'enhanced'), data.reader_image_data_url].filter(Boolean),
  }
  if (enhancement.reader_input === 'original' || (enhancement.status && enhancement.status !== 'enhanced')) {
    return original.sources.length ? [original] : []
  }
  const sourceHash = enhancement.source_crop_sha256 ?? enhancement.source_sha256
  if (sourceHash && crop?.crop_sha256 && sourceHash !== crop.crop_sha256) {
    return enhancement.reader_input === 'enhanced' && enhanced.sources.length ? [enhanced] : []
  }
  return [original, enhanced].filter(pane => pane.sources.length)
}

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
