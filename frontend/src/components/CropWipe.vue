<script setup>
import { computed, ref } from 'vue'
import { barEvidenceImages } from '../views/chartUploadRegionFlow.js'

const props = defineProps({ evidence: Object, bounds: Object })
const split = ref(50), failed = ref(new Set()), layer = ref(null)
const clarity = ref(true)
const panes = computed(() => barEvidenceImages(props.evidence).map(p => ({
  ...p, src: p.sources.find(url => !failed.value.has(url)),
})).filter(p => p.src))
const ready = ref({})
const both = computed(() => panes.value.length === 2 && panes.value.every(p => ready.value[p.src]))
function setSplit(n) { split.value = Math.max(0, Math.min(100, n)) }
function move(e) {
  const rect = layer.value.getBoundingClientRect()
  if (rect.width) setSplit((e.clientX - rect.left) * 100 / rect.width)
}
function down(e) {
  if (!e.isPrimary || e.button !== 0) return
  e.preventDefault()
  e.currentTarget.focus({ preventScroll: true })
  e.currentTarget.setPointerCapture(e.pointerId)
  move(e)
}
function key(e) {
  const values = { ArrowLeft: split.value - 5, ArrowRight: split.value + 5, Home: 0, End: 100 }
  if (e.key in values) { e.preventDefault(); setSplit(values[e.key]) }
}
</script>
<template>
  <div ref="layer" class="crop-layers" :style="bounds" aria-hidden="true">
    <img v-for="p in panes" :key="p.src" :src="p.src" alt="" draggable="false" :data-image-kind="p.kind"
      :class="{ 'chart-ink-preview': both && clarity && p.kind === 'enhanced' }"
      :style="p.kind === 'enhanced' && both ? {clipPath: 'inset(0 0 0 ' + split + '%)'} : {}"
      @load="ready[p.src] = true" @error="failed.add(p.src)" />
  </div>
  <div v-if="both" class="crop-controls" :style="bounds">
    <span v-if="split > 12" class="left">原图</span>
    <label v-if="split < 88" class="right" title="仅加深显示细节。关闭可查看未经显示处理的增强图。">
      增强图 <input v-model="clarity" type="checkbox" aria-label="增强图清晰显示" /> 清晰显示
    </label>
    <button type="button" role="separator" aria-label="移动原图与增强图的分界线" aria-orientation="vertical"
      aria-valuemin="0" aria-valuemax="100" :aria-valuenow="Math.round(split)" :style="{left: split + '%'}"
      @pointerdown="down" @pointermove="e => e.currentTarget.hasPointerCapture(e.pointerId) && move(e)"
      @keydown="key" @dblclick="setSplit(50)"><b>↔</b></button>
  </div>
</template>
<style scoped>
.crop-layers,.crop-controls { position:absolute; pointer-events:none; overflow:hidden; }
.crop-layers img { position:absolute; inset:0; display:block; width:100%; height:100%; max-width:none; max-height:none; }
.crop-controls { z-index:4; user-select:none; }
.crop-controls span,.crop-controls b,.crop-controls label { position:absolute; color:#193659; background:#fffffff0; border:1px solid #b8c9dd; border-radius:4px; font:12px/1.5 sans-serif; padding:0 4px; }
.crop-controls label { display:flex; align-items:center; gap:3px; cursor:pointer; pointer-events:auto; }
.crop-controls input { margin:0; }
.left { top:2px; left:2px; } .right { top:2px; right:2px; }
.crop-controls button { position:absolute; top:0; bottom:0; width:18px; transform:translateX(-50%); border:0; border-radius:0; padding:0; background:transparent; pointer-events:auto; touch-action:none; cursor:ew-resize; }
.crop-controls button::before { content:''; position:absolute; top:0; bottom:0; left:50%; border-left:2px solid #3566a2; }
.crop-controls button:focus-visible { outline:none; }
.crop-controls button:focus-visible b { outline:2px solid #3566a2; outline-offset:1px; }
.crop-controls b { top:50%; left:50%; transform:translate(-50%,-50%); pointer-events:none; }
</style>
