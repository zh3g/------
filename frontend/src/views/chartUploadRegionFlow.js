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
  if (candidate?.review_required === true
      || !Array.isArray(candidate.box)
      || candidate.box.length !== FULL_IMAGE_BOX.length
      || !candidate.box.every((coordinate, index) => coordinate === FULL_IMAGE_BOX[index])) return null

  return readRegion(candidate, page)
}
