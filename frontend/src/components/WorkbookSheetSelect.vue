<script setup>
defineProps({ modelValue: String, sheets: Array, disabled: Boolean })
defineEmits(['update:modelValue', 'change'])
</script>

<template>
  <label class="workbook-sheet">对应 Excel 工作表
    <select :value="modelValue" :disabled="disabled" @change="$emit('update:modelValue', $event.target.value); $emit('change')">
      <option value="">由 AI 推荐</option>
      <option v-for="sheet in sheets" :key="sheet" :value="sheet">{{ sheet }}</option>
    </select>
  </label>
</template>

<style scoped>
.workbook-sheet { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; font-weight: 600; }
.workbook-sheet select { min-width: 180px; padding: 9px 12px; border: 1px solid var(--border); border-radius: 8px; background: white; color: var(--text); }
</style>
