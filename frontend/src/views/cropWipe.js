import { h, render } from 'vue'
import CropWipe from '../components/CropWipe.vue'

// Keep each reader's SVG/canvas and hit testing intact. The wipe occupies the
// existing image's layout box, below its annotations, including on resize.
const attached = new WeakMap()
function remove(el) {
  const old = attached.get(el)
  if (!old) return
  old.observer.disconnect()
  render(null, old.host)
  old.host.remove()
  if (old.positioned) old.parent.style.position = old.position
  attached.delete(el)
}
function update(el, { value }) {
  const img = el.querySelector('img')
  let state = attached.get(el)
  if (!img || !value || value.enhancement?.status !== 'enhanced' || state?.img !== img) {
    remove(el)
    if (!img || !value || value.enhancement?.status !== 'enhanced') return
    state = null
  }
  if (!state) {
    const parent = img.parentElement, host = document.createElement('div')
    const position = parent.style.position, positioned = getComputedStyle(parent).position === 'static'
    if (positioned) parent.style.position = 'relative'
    host.style.display = 'contents'
    img.after(host)
    state = { parent, host, img, positioned, position, evidence: value }
    state.draw = () => {
      const bounds = { left: img.offsetLeft + 'px', top: img.offsetTop + 'px',
        width: img.offsetWidth + 'px', height: img.offsetHeight + 'px' }
      render(h(CropWipe, { key: state.evidence.enhancement.output_sha256,
        evidence: state.evidence, bounds }), host)
    }
    state.observer = new ResizeObserver(state.draw)
    state.observer.observe(parent)
    state.observer.observe(img)
    attached.set(el, state)
  }
  state.evidence = value
  state.draw()
}
export const vCropWipe = { mounted: update, updated: update, beforeUnmount: remove }
