<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { regionBox, sourceMarkers } from './scatterOverlay.js'
const props = defineProps({ image: String, size: Array, rule: Object, run: Object, sources: Array })
const canvas = ref(null)
const selected = ref(null)
const unavailablePage = ref(0)
const regions = computed(() => (props.run?.region_rows || []).map(row => regionBox(row, props.size)).filter(Boolean))
const sourceResult = computed(() => sourceMarkers(props.sources || [], props.rule, props.size))
const invalidRegions = computed(() => (props.run?.region_rows?.length || 0) - regions.value.length)
const selectedSources = computed(() => selected.value?.kind === 'region' ? (props.sources || []).filter(row => (row.region_ids || '').split(',').includes(String(selected.value.item.row.id))) : [])
function draw() {
  const c = canvas.value
  if (!c || !props.size?.[0] || !props.size?.[1]) return
  const [w, h] = props.size
  const scale = Math.min(1, 2048 / Math.max(w, h))
  c.width = Math.max(1, Math.round(w * scale)); c.height = Math.max(1, Math.round(h * scale))
  const ctx = c.getContext('2d')
  if (!ctx) return
  ctx.scale(c.width / w, c.height / h)
  ctx.lineWidth = Math.max(1, 1 / scale)
  for (const item of regions.value) {
    ctx.strokeStyle = Number(item.row.candidate_count) > 0 ? '#00852f' : '#006be6'
    ctx.strokeRect(item.x, item.y, item.width, item.height)
  }
  ctx.strokeStyle = '#e00000'; ctx.setLineDash([4 / scale, 3 / scale])
  const radius = Math.max(3, 4 / scale)
  for (const item of sourceResult.value.markers) ctx.strokeRect(item.x - radius, item.y - radius, radius * 2, radius * 2)
}
watch(() => [props.image, props.size, props.rule, props.run, props.sources], async () => { selected.value = null; unavailablePage.value = 0; await nextTick(); draw() }, { immediate: true })
function selectAt(event) {
  const rect = canvas.value.getBoundingClientRect()
  const x = (event.clientX - rect.left) * props.size[0] / rect.width
  const y = (event.clientY - rect.top) * props.size[1] / rect.height
  const tolerance = Math.max(4, 6 * props.size[0] / rect.width)
  // Prefer source markers on overlaps; no assumption that locations are unique.
  const source = sourceResult.value.markers.find(item => Math.abs(item.x - x) <= tolerance && Math.abs(item.y - y) <= tolerance)
  if (source) { selected.value = { kind: 'source', item: source }; return }
  const region = regions.value.find(item => x >= item.x - tolerance && x <= item.x + item.width + tolerance && y >= item.y - tolerance && y <= item.y + item.height + tolerance)
  selected.value = region ? { kind: 'region', item: region } : null
}
</script>
<template>
  <div>
    <h3>选中子图原始裁剪 · 覆盖位置</h3>
    <p class="note">绿色：图像区域存在源表位置候选；蓝色：图像区域无候选；红色虚线：源表无候选的预计位置。候选是多对多的位置接近，不代表独立点或一一匹配。</p>
    <div v-if="image && size?.[0] && size?.[1]" class="image-wrap">
      <img :src="image" alt="所选子图原始裁剪预览" />
      <canvas ref="canvas" aria-label="散点覆盖框，点击查看详情" @click="selectAt" />
    </div>
    <p v-else class="note">缺少原始裁剪预览或裁剪尺寸，无法显示覆盖图。</p>
  </div>
</template>
<style scoped>
.image-wrap { position: relative; max-width: 850px; margin: 12px 0; }
.image-wrap img { display: block; width: 100%; }
.image-wrap canvas { position: absolute; inset: 0; width: 100%; height: 100%; cursor: crosshair; }
.note { color: var(--muted); font-size: 12px; line-height: 1.5; }
.details { border: 1px solid var(--border); padding: 10px; font-size: 12px; overflow-wrap: anywhere; }
.details p { margin: 4px 0; }
</style>
