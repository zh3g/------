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

// 无核对结果时：印刷真值用红色，几何预测用橙色加以区分
const PRINTED_COLOR = '#e11d48'
const GEOMETRY_COLOR = '#ea580c'

// 画布四周留白，给外侧引线标签腾位置
const PAD_L = 110
const PAD_R = 70
const PAD_T = 24
const PAD_B = 24
const SMALL_DEG = 16 // 中心角小于该值的扇区改用外侧引线标签
const LABEL_GAP = 18 // 外侧标签最小垂直间距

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

function markerColor(point) {
  if (hasComparison.value) {
    const status = statusByLabel.value[String(point.category || '').trim().toLowerCase()]
    return STATUS_COLOR[status] || '#ca8a04'
  }
  return point.value_source === 'geometry' ? GEOMETRY_COLOR : PRINTED_COLOR
}

const W = computed(() => props.size?.[0] || 0)
const H = computed(() => props.size?.[1] || 0)
const viewBox = computed(() => `${-PAD_L} ${-PAD_T} ${W.value + PAD_L + PAD_R} ${H.value + PAD_T + PAD_B}`)

const outerCircle = computed(() => {
  const g = geometry.value
  return g ? { cx: g.center.x, cy: g.center.y, r: g.radius } : null
})

// 大扇区：编号与百分比直接标在扇区内部
const innerSlices = computed(() => {
  const g = geometry.value
  if (!g) return []
  const cx = g.center.x
  const cy = g.center.y
  const r = g.radius
  const out = []
  points.value.forEach((point, index) => {
    const a0 = point.slice?.start_angle
    const a1 = point.slice?.end_angle
    if (a0 == null || a1 == null) return
    const span = a1 - a0
    if (span < SMALL_DEG) return
    const mid = a0 + span / 2
    const color = markerColor(point)
    const value = point.value
    out.push({
      key: index,
      path: slicePath(cx, cy, r, a0, a1),
      fillPath: slicePath(cx, cy, r - Math.max(1.5, r * 0.012), a0, a1),
      color,
      number: index + 1,
      numberAt: polar(cx, cy, r * 0.48, mid),
      valueText: value == null ? '' : `${Number(value).toFixed(2)}%`,
      valueAt: polar(cx, cy, r * 0.7, mid),
      valueFont: span < 24 ? 12 : 14,
    })
  })
  return out
})

// 小扇区：引线把「编号 · 百分比」拉到画布外侧，垂直错开防重叠
const outerLabels = computed(() => {
  const g = geometry.value
  if (!g) return []
  const cx = g.center.x
  const cy = g.center.y
  const r = g.radius
  const items = []
  points.value.forEach((point, index) => {
    const a0 = point.slice?.start_angle
    const a1 = point.slice?.end_angle
    if (a0 == null || a1 == null) return
    const span = a1 - a0
    if (span >= SMALL_DEG) return
    const mid = a0 + span / 2
    const anchor = polar(cx, cy, r * 1.02, mid)
    const elbow = polar(cx, cy, r * 1.1, mid)
    items.push({
      key: index,
      path: slicePath(cx, cy, r, a0, a1),
      fillPath: slicePath(cx, cy, r - Math.max(1.5, r * 0.012), a0, a1),
      number: index + 1,
      color: markerColor(point),
      valueText: point.value == null ? '' : `${Number(point.value).toFixed(2)}%`,
      isRight: elbow.x >= cx,
      anchor,
      elbow,
      naturalY: elbow.y,
    })
  })
  for (const side of [false, true]) {
    const group = items.filter((it) => it.isRight === side).sort((a, b) => a.naturalY - b.naturalY)
    let prevY = null
    for (const it of group) {
      it.labelY = prevY == null ? it.naturalY : Math.max(it.naturalY, prevY + LABEL_GAP)
      prevY = it.labelY
    }
    for (const it of group) {
      it.tipX = side ? W.value + 8 : -8
      const line = [
        [it.anchor.x, it.anchor.y],
        [it.elbow.x, it.elbow.y],
        [it.tipX, it.labelY],
      ]
      it.linePath = line.map((p, i) => `${i === 0 ? 'M' : 'L'} ${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(' ')
      it.anchorType = side ? 'start' : 'end'
    }
  }
  return items
})
</script>

<template>
  <div v-if="image && W && H && geometry" class="pie-wrap">
    <svg :viewBox="viewBox" aria-label="饼图扇区识别标注">
      <image :href="image" x="0" y="0" :width="W" :height="H" />
      <g v-for="item in innerSlices" :key="item.key">
        <path :d="item.fillPath" :fill="hasComparison ? item.color : 'none'" :fill-opacity="hasComparison ? 0.24 : 0" stroke="none" />
        <path :d="item.path" fill="none" :stroke="item.color" stroke-width="1.3" stroke-linejoin="round" />
        <text :x="item.numberAt.x" :y="item.numberAt.y" :fill="item.color" font-size="15" font-weight="700" text-anchor="middle" dominant-baseline="central" class="label-stroke">{{ item.number }}</text>
        <text v-if="item.valueText" :x="item.valueAt.x" :y="item.valueAt.y" :fill="item.color" :font-size="item.valueFont" font-weight="700" text-anchor="middle" dominant-baseline="central" class="label-stroke">{{ item.valueText }}</text>
      </g>
      <g v-for="it in outerLabels" :key="it.key">
        <path :d="it.fillPath" :fill="hasComparison ? it.color : 'none'" :fill-opacity="hasComparison ? 0.24 : 0" stroke="none" />
        <path :d="it.path" fill="none" :stroke="it.color" stroke-width="1.1" stroke-linejoin="round" />
        <path :d="it.linePath" fill="none" :stroke="it.color" stroke-width="1.2" />
        <text :x="it.tipX" :y="it.labelY" :fill="it.color" font-size="11.5" font-weight="700" :text-anchor="it.anchorType" dominant-baseline="central" class="label-stroke">{{ it.number }} · {{ it.valueText }}</text>
      </g>
      <circle v-if="outerCircle" :cx="outerCircle.cx" :cy="outerCircle.cy" :r="outerCircle.r" fill="none" :stroke="hasComparison ? '#374151' : '#e11d48'" stroke-width="2" />
      <circle :cx="outerCircle.cx" :cy="outerCircle.cy" r="3.2" :fill="hasComparison ? '#374151' : '#e11d48'" />
    </svg>
  </div>
  <p v-else class="pie-note">缺少饼图几何信息或裁剪尺寸，无法绘制标注；请重新读图。</p>
</template>

<style scoped>
.pie-wrap { position: relative; max-width: 880px; margin: 12px 0; }
.pie-wrap svg { display: block; width: 100%; height: auto; }
.pie-note { color: var(--muted); font-size: 12px; }
.label-stroke { paint-order: stroke; stroke: rgba(255, 255, 255, 0.85); stroke-width: 3px; stroke-linejoin: round; }
</style>
