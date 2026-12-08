<script setup>
import { computed } from 'vue'
import { sourceCellLabel } from '../views/chartUploadRegionFlow.js'

const props = defineProps({ result: { type: Object, required: true } })
const swap = computed(() => props.result.diagnostics.group_swap)
const axis = computed(() => props.result.diagnostics.axis_truncation)
const labels = {
  suspect: '疑似系列标反', no_issue: '未发现交换优势', review: '待复核',
  not_applicable: '不适用', confirmed_truncated: '纵轴截断', not_truncated: '未发现纵轴截断',
}
const display = n => typeof n === 'number' && Number.isFinite(n) ? Number(n.toPrecision(5)) : '—'
const marks = computed(() => (props.result.chart_rows || []).filter(row =>
  [row.position?.x, row.position?.y].every(n => Number.isFinite(n) && n >= 0 && n <= 1)))
const yTicks = computed(() => {
  const axisIds = new Set((props.result.chart_rows || []).map(row => row.axis?.axis_id || 'main'))
  const observedAxes = props.result.chart?.observation?.y_axes || {}
  if (axisIds.size > 1 || Object.keys(observedAxes).length > 1) return []
  const axis = props.result.chart_rows?.find(row => row.axis?.value_axis === 'y' && row.axis.ticks?.length)?.axis
  return (axis?.ticks || []).filter(tick => Number.isFinite(tick.coordinate) && tick.coordinate >= 0 && tick.coordinate <= 1)
})
const plots = computed(() => {
  const groups = new Map()
  for (const row of props.result.standard_rows || []) {
    const value = row.numeric_value ?? row.value
    if (row.status !== 'ready' || typeof value !== 'number' || !Number.isFinite(value)) continue
    const unit = row.unit || ''
    if (!groups.has(unit)) groups.set(unit, [])
    groups.get(unit).push({ label: [row.category, row.series].filter(v => v != null && v !== '').join(' · '),
      value, cell: sourceCellLabel(row) })
  }
  return Array.from(groups, ([unit, rows]) => {
    const min = rows.reduce((v, r) => Math.min(v, r.value), 0)
    const max = rows.reduce((v, r) => Math.max(v, r.value), 0)
    const y = value => 160 - 140 * (value - min) / (max - min || 1)
    return { unit, zero: y(0), width: Math.max(260, 110 * rows.length + 36),
      bars: rows.map((r, i) => ({ ...r, x: 54 + 110 * i, y: y(r.value) })) }
  })
})
</script>

<template>
  <section class="card diagnosis">
    <h2>图表表达诊断（进阶复核线索）</h2>
    <h3>系列与图例对应 · {{ labels[swap.status] }}</h3>
    <p>{{ swap.reason }}</p>
    <article v-for="pair in swap.pairs" :key="JSON.stringify(pair.series)">
      <strong>{{ pair.series.join(' / ') }} · {{ labels[pair.status] }}</strong>
      <p>{{ pair.reason }}</p>
      <p>原图例命中 {{ pair.original.hits }}/{{ pair.original.denominator }}，交换后命中 {{ pair.swapped.hits }}/{{ pair.swapped.denominator }}。</p>
      <p v-if="pair.support_categories?.length">支持类别：{{ pair.support_categories.join('、') }}</p>
      <details v-if="pair.evidence?.length">
        <summary>逐点对照证据</summary>
        <div class="scroll"><table><thead><tr><th>类别 / 源表系列</th><th>标准值 / 来源单元格</th><th>原图例读数</th><th>交换后读数</th></tr></thead>
          <tbody><tr v-for="(point, i) in pair.evidence" :key="i">
            <td>{{ point.category }} / {{ point.original.excel_series }}</td><td>{{ display(point.original.expected) }} {{ point.original.unit }} {{ sourceCellLabel(point) }}</td>
            <td>{{ point.original.chart_series }} · {{ display(point.original.actual) }} · {{ point.original.finding }}</td>
            <td>{{ point.swapped.chart_series }} · {{ display(point.swapped.actual) }} · {{ point.swapped.finding }}</td>
          </tr></tbody></table></div>
      </details>
    </article>
    <h3>纵轴与柱高差距 · {{ labels[axis.status] }}</h3>
    <p v-if="axis.axis_start != null">纵轴起点 {{ display(axis.axis_start) }} {{ axis.unit }}，柱形基线 {{ display(axis.baseline_value) }} {{ axis.unit }}。</p>
    <p v-for="message in [...(axis.review_reasons || []), ...(axis.limitations || [])]" :key="message">{{ message }}</p>
    <ul v-if="axis.visual_amplification?.length">
      <li v-for="(pair, i) in axis.visual_amplification" :key="i">{{ pair.bars.join(' / ') }} ·
        <template v-if="pair.computable">实际差距 {{ display(pair.data_gap_percent) }}%，可见柱高差距 {{ display(pair.visible_gap_percent) }}%，可见差距为实际差距的 {{ display(pair.amplification_factor) }} 倍。</template>
        <template v-else>{{ pair.reason }}</template>
      </li>
    </ul>
    <details class="reference">
      <summary>并排查看原始裁剪与零基线参考柱图</summary>
      <p>参考重画图，原图与原始识别结果未修改。</p>
      <div class="comparison">
        <figure><figcaption>原始裁剪{{ marks.length ? ' · 圆点标识已定位的读数位置' : '' }}{{ yTicks.length ? ' · 虚线标识纵轴刻度' : '' }}</figcaption>
          <div v-if="result.crop_preview_data_url" class="overlay"><img :src="result.crop_preview_data_url" alt="原始裁剪图" />
            <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-label="已定位的读数">
              <line v-for="tick in yTicks" :key="tick.coordinate" x1="0" x2="100" :y1="tick.coordinate * 100" :y2="tick.coordinate * 100"
                stroke="#267282" stroke-dasharray="1 1" stroke-width=".3"><title>纵轴刻度 {{ tick.value }}</title></line>
              <circle v-for="(row, i) in marks" :key="i" :cx="row.position.x * 100" :cy="row.position.y * 100" r="0.9" fill="none" stroke="#994700" stroke-width=".45">
                <title>{{ row.category }} · {{ row.series }} · {{ row.chart_value }}</title>
              </circle>
            </svg>
          </div>
          <p v-else>此记录缺少裁剪预览。</p>
        </figure>
        <figure><figcaption>源表数值 · 零基线参考柱图</figcaption>
          <p v-if="!plots.length">当前源表区域没有可用于重画的确定数值。</p>
          <div v-for="plot in plots" :key="plot.unit" class="scroll">
            <svg :viewBox="`0 0 ${plot.width} 215`" :width="plot.width" height="215" role="img" :aria-label="`零基线参考柱图 ${plot.unit}`">
              <line x1="22" :x2="plot.width" :y1="plot.zero" :y2="plot.zero" stroke="currentColor" /><text x="2" :y="plot.zero">0</text>
              <g v-for="(bar, i) in plot.bars" :key="i"><rect :x="bar.x - 16" :y="Math.min(bar.y, plot.zero)" width="32" :height="Math.abs(bar.y - plot.zero)" fill="#267282" />
                <text :x="bar.x" y="180" text-anchor="middle">{{ display(bar.value) }} {{ plot.unit }}</text>
                <text :x="bar.x" y="198" text-anchor="middle">{{ bar.label }}<title>{{ bar.label }} {{ bar.cell }}</title></text>
              </g>
            </svg>
          </div>
        </figure>
      </div>
    </details>
  </section>
</template>

<style scoped>
.diagnosis { padding: 18px; }
h2 { font-size: 17px; } h3 { margin-top: 14px; font-size: 15px; }
p, li, td, summary { font-size: 13px; }
summary { cursor: pointer; } article, .reference { margin: 10px 0; }
.comparison { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(250px,100%),1fr)); gap: 14px; }
figure { margin: 0; min-width: 0; } figcaption { margin-bottom: 6px; }
.overlay { position: relative; } .overlay img { display: block; width: 100%; }
.overlay svg { position: absolute; inset: 0; width: 100%; height: 100%; }
.scroll { overflow-x: auto; } text { font: 11px sans-serif; fill: currentColor; }
td, th { padding: 4px 8px; text-align: left; }
</style>
