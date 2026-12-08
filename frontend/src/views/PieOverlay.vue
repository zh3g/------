<script setup>
import { computed } from 'vue'

const props = defineProps({
  image: String,
  size: Array,
  chart: Object,
  comparison: Object,
})

const STATUS_COLOR = {
  符合: '#16a34a',
  差异: '#dc2626',
  多读: '#ea580c',
  漏读: '#6b7280',
  待确认: '#ca8a04',
}

const geometry = computed(() => props.chart?.geometry)
const points = computed(() => props.chart?.points || [])
const hasComparison = computed(() => Boolean(props.comparison?.rows?.length))

const statusByLabel = computed(() => {
  const map = {}
  for (const row of props.comparison?.rows || []) {
    map[String(row.category || '').trim().toLowerCase()] = row.status
  }
  return map
})

function polar(cx, cy, r, angleDeg) {
  // 饼图角度：12 点钟为 0°，顺时针；SVG 0° 在 3 点钟方向，故减去 90。
  const theta = ((angleDeg - 90) * Math.PI) / 180
  return { x: cx + r * Math.cos(theta), y: cy + r * Math.sin(theta) }
}

function slicePath(cx, cy, r, a0, a1) {
  const start = polar(cx, cy, r, a0)
  const end = polar(cx, cy, r, a1)
  const largeArc = a1 - a0 > 180 ? 1 : 0
  return `M ${cx} ${cy} L ${start.x.toFixed(2)} ${start.y.toFixed(2)} A ${r} ${r} 0 ${largeArc} 1 ${end.x.toFixed(2)} ${end.y.toFixed(2)} Z`
}

const slices = computed(() => {
  const g = geometry.value
  if (!g) return []
  const cx = g.center.x
  const cy = g.center.y
  const r = g.radius
  return points.value.map((point, index) => {
    const a0 = point.slice?.start_angle
    const a1 = point.slice?.end_angle
    if (a0 == null || a1 == null) return null
    const status = statusByLabel.value[String(point.category || '').trim().toLowerCase()]
    const color = hasComparison.value ? STATUS_COLOR[status] || '#ca8a04' : '#e11d48'
    const mid = (a0 + a1) / 2
    const numberAt = polar(cx, cy, r * 0.6, mid)
    return {
      key: index,
      path: slicePath(cx, cy, r, a0, a1),
      color,
      number: index + 1,
      numberX: numberAt.x,
      numberY: numberAt.y,
      edge: polar(cx, cy, r, a0),
    }
  }).filter(Boolean)
})

const outerCircle = computed(() => {
  const g = geometry.value
  return g ? { cx: g.center.x, cy: g.center.y, r: g.radius } : null
})
</script>

<template>
  <div v-if="image && size?.[0] && size?.[1] && geometry" class="pie-wrap">
    <img :src="image" alt="饼图裁剪图及识别标注" />
    <svg :viewBox="`0 0 ${size[0]} ${size[1]}`" aria-label="饼图扇区识别标注">
      <g v-for="item in slices" :key="item.key">
        <path :d="item.path" :fill="hasComparison ? item.color : 'none'" :fill-opacity="hasComparison ? 0.28 : 0" :stroke="item.color" stroke-width="2.2" />
        <text :x="item.numberX" :y="item.numberY" :fill="item.color" font-size="15" font-weight="700" text-anchor="middle" dominant-baseline="central">{{ item.number }}</text>
      </g>
      <circle v-if="outerCircle" :cx="outerCircle.cx" :cy="outerCircle.cy" :r="outerCircle.r" fill="none" :stroke="hasComparison ? '#374151' : '#e11d48'" stroke-width="2" />
      <circle :cx="outerCircle.cx" :cy="outerCircle.cy" r="3.2" :fill="hasComparison ? '#374151' : '#e11d48'" />
    </svg>
  </div>
  <p v-else class="pie-note">缺少饼图几何信息或裁剪尺寸，无法绘制标注；请重新读图。</p>
</template>

<style scoped>
.pie-wrap { position: relative; max-width: 760px; margin: 12px 0; }
.pie-wrap img { display: block; width: 100%; }
.pie-wrap svg { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; }
.pie-note { color: var(--muted); font-size: 12px; }
</style>
