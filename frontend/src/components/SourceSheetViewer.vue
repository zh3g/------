<script setup>
import { computed, nextTick, onMounted, onBeforeUnmount, ref, watch } from 'vue'
import AppIcon from './AppIcon.vue'
import { columnLabel, parseRange, rangeText } from '../utils/format'

const props = defineProps({
  sheets: { type: Array, default: () => [] },
  activeSheet: { type: String, default: '' },
  activeRange: { type: String, default: '' },
  sourceName: { type: String, default: '' },
  /** 传 0 表示填满父容器（父级需有确定高度） */
  height: { type: Number, default: 0 }
})
const emit = defineEmits(['update:activeSheet', 'cell-click'])

const scrollEl = ref(null)
const flash = ref(false)
let flashTimer = null

const sheetNames = computed(() => (props.sheets || []).map((s) => s.name))

/** range 里若带 "工作表!" 前缀，则以它为准，实现"自动选择工作表" */
const rangeSheetName = computed(() => {
  const raw = props.activeRange || ''
  return raw.includes('!') ? raw.split('!')[0].trim() : ''
})

const manualSheet = ref('')
const effectiveSheetName = computed(() => {
  const names = sheetNames.value
  if (names.includes(manualSheet.value)) return manualSheet.value
  if (rangeSheetName.value && names.includes(rangeSheetName.value)) return rangeSheetName.value
  if (props.activeSheet && names.includes(props.activeSheet)) return props.activeSheet
  return names[0] || ''
})

const currentSheet = computed(() => {
  const list = props.sheets || []
  if (!list.length) return null
  return list.find((s) => s.name === effectiveSheetName.value) || list[0]
})

const sheetSwitched = ref(false)

const parsedRange = computed(() => rangeSheetName.value && rangeSheetName.value !== effectiveSheetName.value ? null : parseRange(props.activeRange))

const rowCount = computed(() => {
  const sheet = currentSheet.value
  if (!sheet) return 0
  const rows = Array.isArray(sheet.rows) ? sheet.rows.length : 0
  const r = parsedRange.value
  return Math.max(rows, r ? r.r1 + 1 : 0)
})

const colCount = computed(() => {
  const sheet = currentSheet.value
  if (!sheet) return 0
  let max = 0
  for (const row of sheet.rows || []) {
    if (Array.isArray(row) && row.length > max) max = row.length
  }
  const r = parsedRange.value
  if (r) max = Math.max(max, r.c1 + 1)
  return Math.max(max, 1)
})

const rangeLabel = computed(() => {
  const r = parsedRange.value
  if (!r) return ''
  const name = currentSheet.value?.name || ''
  return `${name}!${rangeText(props.activeRange).split('!').pop()}`
})

function cellValue(row, col) {
  const line = currentSheet.value?.rows?.[row]
  if (!Array.isArray(line)) return null
  const v = line[col]
  return v === undefined || v === '' ? null : v
}

function isInRange(r, c) {
  const range = parsedRange.value
  if (!range) return false
  return r >= range.r0 && r <= range.r1 && c >= range.c0 && c <= range.c1
}

function isRangeHead(r, c) {
  const range = parsedRange.value
  if (!range) return false
  return range.r0 === range.r1 && range.c0 === range.c1 && r === range.r0 && c === range.c0
}

function pickSheet(name) {
  manualSheet.value = name
  if (name === props.activeSheet) return
  emit('update:activeSheet', name)
}

function scrollToRange() {
  const range = parsedRange.value
  const host = scrollEl.value
  if (!range || !host) return
  nextTick(() => {
    const cell = host.querySelector(`[data-cell="${range.r0}-${range.c0}"]`)
    if (cell) {
      // 纵向：把起始单元格放到视口中部附近
      const cellRect = cell.getBoundingClientRect()
      const hostRect = host.getBoundingClientRect()
      const top = host.scrollTop + cellRect.top - hostRect.top - host.clientHeight / 2 + Math.min(cell.clientHeight, 40)
      // 横向：只在目标列不可见时才滚动，尽量保留行号列与前面的标识列
      const sticky = 46
      const cellLeft = host.scrollLeft + cellRect.left - hostRect.left
      const cellRight = cellLeft + cellRect.width
      const viewLeft = host.scrollLeft + sticky
      const viewRight = host.scrollLeft + host.clientWidth
      let left = host.scrollLeft
      if (cellRight > viewRight - 8) left = cellRight - host.clientWidth + 24
      if (cellLeft < viewLeft) left = cellLeft - sticky - 8
      host.scrollTo({ top: Math.max(0, top), left: Math.max(0, left), behavior: 'auto' })
    }
    flash.value = true
    if (flashTimer) clearTimeout(flashTimer)
    flashTimer = setTimeout(() => { flash.value = false }, 1300)
  })
}

watch(
  () => props.activeRange,
  () => {
    manualSheet.value = ''
    const target = rangeSheetName.value
    if (target && target !== props.activeSheet && sheetNames.value.includes(target)) {
      emit('update:activeSheet', target)
      sheetSwitched.value = true
    }
    scrollToRange()
  },
  { immediate: true }
)

watch(
  () => currentSheet.value?.name,
  () => {
    nextTick(() => {
      if (scrollEl.value) scrollEl.value.scrollTop = 0
      scrollToRange()
    })
  }
)

watch(
  () => [sheetNames.value.length, rowCount.value],
  () => { scrollToRange() }
)

onMounted(() => nextTick(scrollToRange))

onBeforeUnmount(() => clearTimeout(flashTimer))
defineExpose({ scrollToRange })
</script>

<template>
  <div class="sheet-viewer" :style="{ height: height ? height + 'px' : '100%' }">
    <div class="toolbar">
      <div class="row sheet-info">
        <AppIcon name="table" :size="15" class="tbl-ico" />
        <span class="truncate title" :title="sourceName">{{ sourceName || '源数据表' }}</span>
      </div>
      <div class="row tools">
        <span v-if="rangeLabel" class="range mono">{{ rangeLabel }}</span>
        <button class="btn btn-ghost btn-sm" :disabled="!parsedRange" @click="scrollToRange">
          <AppIcon name="scan" :size="13" />
          定位证据区域
        </button>
      </div>
    </div>

    <div v-if="!sheets || !sheets.length" class="empty">
      <span class="empty-icon"><AppIcon name="nosrc" :size="22" /></span>
      <strong>未提供源表</strong>
      <p>本次核验只使用论文 PDF 做文档内检查，与源数据相关的条目会标为「仅 PDF」。</p>
      <p class="hint">在新建核验时附加 CSV / XLSX，即可看到参与计算的原始单元格。</p>
    </div>

    <template v-else>
      <div class="tabs">
        <button
          v-for="name in sheetNames"
          :key="name"
          class="tab"
          :class="{ active: currentSheet && currentSheet.name === name }"
          :title="'切换到工作表 ' + name"
          @click="pickSheet(name)"
        >
          <AppIcon name="table" :size="12" />
          {{ name }}
        </button>
      </div>

      <div ref="scrollEl" class="grid-wrap">
        <table class="grid" :class="{ flash }">
          <thead>
            <tr>
              <th class="corner" />
              <th v-for="c in colCount" :key="'h' + c" class="col-head mono" :class="{ 'in-range': parsedRange && c - 1 >= parsedRange.c0 && c - 1 <= parsedRange.c1 }">
                {{ columnLabel(c - 1) }}
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="r in rowCount" :key="'r' + r" :class="{ 'row-in-range': parsedRange && r - 1 >= parsedRange.r0 && r - 1 <= parsedRange.r1 }">
              <th class="row-head mono" :class="{ 'in-range': parsedRange && r - 1 >= parsedRange.r0 && r - 1 <= parsedRange.r1 }">{{ r }}</th>
              <td
                v-for="c in colCount"
                :key="'c' + r + '-' + c"
                :data-cell="(r - 1) + '-' + (c - 1)"
                class="cell"
                :class="{
                  'in-range': isInRange(r - 1, c - 1),
                  'range-head': isRangeHead(r - 1, c - 1),
                  'is-null': cellValue(r - 1, c - 1) === null
                }"
                :title="columnLabel(c - 1) + r + ' · ' + (cellValue(r - 1, c - 1) === null ? '空单元格' : String(cellValue(r - 1, c - 1)))"
                @click="emit('cell-click', { sheet: currentSheet.name, row: r - 1, col: c - 1, value: cellValue(r - 1, c - 1) })"
              >
                <span v-if="cellValue(r - 1, c - 1) !== null">{{ cellValue(r - 1, c - 1) }}</span>
                <span v-else class="null-dot">·</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </div>
</template>

<style scoped>
.sheet-viewer {
  display: flex; flex-direction: column;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  overflow: hidden;
  min-height: 300px;
}
.toolbar {
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
  flex: none;
}
.sheet-info { min-width: 0; gap: 7px; flex: 1; color: var(--text-2); }
.tbl-ico { color: var(--pass); }
.title { font-size: 12.5px; font-weight: 600; }
.tools { gap: 6px; flex: none; }
.range {
  font-size: 11px; color: var(--fail);
  background: var(--fail-soft); border: 1px solid var(--fail-line);
  padding: 1px 6px; border-radius: 4px;
}
.tabs {
  display: flex; gap: 2px; overflow-x: auto;
  padding: 5px 8px 0;
  border-bottom: 1px solid var(--border);
  background: var(--surface-2);
  flex: none;
}
.tab {
  display: inline-flex; align-items: center; gap: 4px;
  padding: 4px 10px 5px;
  border: 1px solid transparent;
  border-bottom: none;
  border-radius: 6px 6px 0 0;
  background: transparent;
  color: var(--muted);
  font-size: 12px; cursor: pointer;
  max-width: 180px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.tab:hover { color: var(--text); background: var(--surface-3); }
.tab-hint {
  display: inline-flex; align-items: center;
  margin-left: auto; margin-bottom: 2px; padding: 0 6px;
  font-size: 9.5px; line-height: 16px;
  color: var(--fail); background: var(--fail-soft);
  border: 1px solid var(--fail-line); border-radius: 3px;
  flex: none;
}
.tab.active {
  background: var(--surface);
  border-color: var(--border);
  color: var(--primary);
  font-weight: 600;
  margin-bottom: -1px;
  padding-bottom: 6px;
}
.grid-wrap { flex: 1; min-height: 0; overflow: auto; }
.grid { border-collapse: separate; border-spacing: 0; font-size: 12px; width: max-content; min-width: 100%; }
.grid th, .grid td { border-right: 1px solid #eef1f6; border-bottom: 1px solid #eef1f6; padding: 0; }
.corner { position: sticky; left: 0; top: 0; z-index: 4; background: var(--surface-3); width: 42px; min-width: 42px; }
.col-head {
  position: sticky; top: 0; z-index: 3;
  background: var(--surface-3);
  color: var(--muted);
  font-size: 10px; font-weight: 600;
  height: 22px; min-width: 74px; max-width: 220px;
  padding: 0 6px;
  text-align: center;
}
.col-head.in-range { background: #fdecea; color: var(--fail); }
.row-head {
  position: sticky; left: 0; z-index: 2;
  background: var(--surface-3);
  color: var(--muted);
  font-size: 10px; font-weight: 500;
  width: 42px; min-width: 42px;
  text-align: right; padding: 0 6px;
  height: 26px;
}
.row-head.in-range { background: #fdecea; color: var(--fail); font-weight: 700; }
.cell {
  min-width: 74px; max-width: 240px;
  height: 26px;
  padding: 0 7px;
  background: var(--surface);
  color: var(--text-2);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  cursor: default;
}
.cell:hover { background: #f5f8fd; }
.row-in-range .cell { background: #fdf7f6; }
.cell.in-range {
  background: #fbe4e1 !important;
  color: #7f1d14;
  font-weight: 600;
  box-shadow: inset 0 0 0 1px rgba(180, 35, 24, .18);
}
.cell.range-head {
  background: var(--fail) !important;
  color: #fff;
  box-shadow: 0 0 0 2px rgba(180, 35, 24, .28);
}
.cell.is-null { color: var(--faint); }
.null-dot { opacity: .5; }
.flash .cell.in-range { animation: flash-evidence 1.2s ease-out 1; }
.empty {
  flex: 1;
  display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 6px; padding: 24px; text-align: center;
  color: var(--text-2);
}
.empty strong { font-size: 13.5px; }
.empty p { font-size: 12.5px; color: var(--muted); max-width: 340px; line-height: 1.6; }
.empty-icon {
  display: grid; place-items: center;
  width: 42px; height: 42px; border-radius: 12px;
  background: var(--nosrc-soft); color: var(--nosrc);
  border: 1px solid var(--nosrc-line);
  margin-bottom: 2px;
}
</style>