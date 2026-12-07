<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import AppIcon from './AppIcon.vue'
import { addProvider, updateProvider, adminToken, defaultProviderId, providers, removeProvider } from '../store'

const props = defineProps({
  busy: { type: Boolean, default: false }
})
const emit = defineEmits(['close', 'saved'])

const form = ref({ name: '', baseUrl: '', model: '', apiKey: '' })
const editingId = ref('')
const submitting = ref(false)
const removingId = ref('')
const formError = ref('')
const tokenDraft = ref(adminToken.value)
const tokenSaved = ref(!!adminToken.value)
const firstField = ref(null)

const canSubmit = computed(() => {
  const f = form.value
  return !!(f.name.trim() && f.baseUrl.trim() && f.model.trim() && tokenDraft.value.trim())
})

const keyFilled = computed(() => form.value.apiKey.length > 0)

function saveToken() {
  if (!tokenDraft.value.trim()) {
    formError.value = '管理员令牌不能为空。'
    return
  }
  adminToken.value = tokenDraft.value.trim()
  tokenSaved.value = true
  formError.value = ''
}

async function submit() {
  formError.value = ''
  if (!canSubmit.value) {
    formError.value = '请填写供应商名称、接口地址、模型，并先保存管理员令牌。'
    return
  }
  if (!tokenSaved.value) {
    adminToken.value = tokenDraft.value.trim()
    tokenSaved.value = true
  }
  submitting.value = true
  try {
    const payload = {
      name: form.value.name.trim(),
      baseUrl: form.value.baseUrl.trim(),
      model: form.value.model.trim(),
      apiKey: form.value.apiKey
    }
    if (editingId.value) await updateProvider(editingId.value, payload)
    else await addProvider(payload)
    form.value = { name: '', baseUrl: '', model: '', apiKey: '' }
    editingId.value = ''
    emit('saved')
  } catch (err) {
    formError.value = err?.message || '保存供应商失败。'
  } finally {
    submitting.value = false
  }
}

function edit(p) {
  editingId.value = p.id
  form.value = { name: p.name, baseUrl: p.baseUrl, model: p.model, apiKey: '' }
  formError.value = ''
  nextTick(() => firstField.value?.focus())
}

function cancelEdit() {
  editingId.value = ''
  form.value = { name: '', baseUrl: '', model: '', apiKey: '' }
}

async function remove(id) {
  if (!adminToken.value) {
    formError.value = '请先在上方填写并保存管理员令牌，才能删除供应商。'
    return
  }
  removingId.value = id
  formError.value = ''
  try {
    await removeProvider(id)
  } catch (err) {
    formError.value = err?.message || '删除供应商失败。'
  } finally {
    removingId.value = ''
  }
}

function maskUrl(url) {
  if (!url) return '未填写接口地址'
  try {
    const u = new URL(url)
    return u.origin + (u.pathname === '/' ? '' : u.pathname)
  } catch {
    return url
  }
}

function onKeydown(e) {
  if (e.key === 'Escape' && !submitting.value) emit('close')
}

onMounted(async () => {
  document.addEventListener('keydown', onKeydown)
  await nextTick()
  firstField.value?.focus()
})
onBeforeUnmount(() => document.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="backdrop" @mousedown.self="emit('close')">
    <div class="dialog card" role="dialog" aria-modal="true" aria-labelledby="provider-title">
      <header class="dialog-head">
        <div class="row">
          <span class="head-icon"><AppIcon name="settings" :size="17" /></span>
          <div>
            <h2 id="provider-title">供应商设置</h2>
            <p class="hint">配置用于看图与判断的模型服务；密钥仅随本次请求提交，不在浏览器留存。</p>
          </div>
        </div>
        <button class="btn btn-ghost btn-sm" aria-label="关闭" @click="emit('close')">
          <AppIcon name="close" :size="16" />
        </button>
      </header>

      <div class="dialog-body">
        <section class="block">
          <div class="block-head">
            <h3>已配置的供应商</h3>
            <span class="chip">{{ providers.length }} 个</span>
          </div>
          <p v-if="!providers.length" class="empty-line">
            还没有可用的供应商。填写下方表单后，AI 辅助判断才会生效；不配置也可以使用程序规则与 OCR 完成核验。
          </p>
          <ul v-else class="provider-list">
            <li v-for="p in providers" :key="p.id" class="provider-item">
              <div class="provider-main">
                <div class="row provider-name">
                  <strong>{{ p.name }}</strong>
                  <span v-if="String(p.id) === defaultProviderId" class="chip chip-primary">默认</span>
                  <span v-if="p.hasKey" class="chip chip-ok">密钥已配置</span>
                  <span v-else class="chip">未配置密钥</span>
                </div>
                <div class="provider-meta mono">{{ p.model || '未填模型' }} · {{ maskUrl(p.baseUrl) }}</div>
              </div>
              <button class="btn btn-sm" @click="edit(p)">编辑</button>
              <button v-if="!p.builtin"
                class="btn btn-sm btn-danger"
                :disabled="removingId === p.id"
                @click="remove(p.id)"
              >
                <span v-if="removingId === p.id" class="spin" />
                <span v-else>删除</span>
              </button>
            </li>
          </ul>
        </section>

        <section class="block">
          <div class="block-head">
            <h3>{{ editingId ? '编辑供应商' : '新增供应商' }}</h3>
            <button v-if="editingId" class="btn btn-sm" @click="cancelEdit">取消编辑</button>
          </div>

          <div class="grid2">
            <div class="field">
              <label class="label" for="pv-name">名称</label>
              <input id="pv-name" ref="firstField" v-model="form.name" class="input" placeholder="例如：视觉模型 A" autocomplete="off" />
            </div>
            <div class="field">
              <label class="label" for="pv-model">模型</label>
              <input id="pv-model" v-model="form.model" class="input" placeholder="例如：qwen-vl-max" autocomplete="off" />
            </div>
          </div>

          <div class="field">
            <label class="label" for="pv-url">接口地址（base_url）</label>
            <input id="pv-url" v-model="form.baseUrl" class="input mono" placeholder="https://example.com/v1" spellcheck="false" autocomplete="off" />
            <p class="hint">填写兼容 OpenAI 协议的地址即可，后端会按自己的方式调用。</p>
          </div>

          <div class="field">
            <label class="label" for="pv-key">API 密钥</label>
            <div class="key-row">
              <input
                id="pv-key"
                v-model="form.apiKey"
                class="input mono"
                type="password"
                :placeholder="editingId ? '留空保留已有密钥；首次配置请填写' : '粘贴密钥（不会回显、不写入本地存储）'"
                autocomplete="new-password"
                spellcheck="false"
              />
              <span v-if="keyFilled" class="chip chip-ok">已输入 {{ form.apiKey.length }} 位</span>
              <span v-else class="chip">未填写</span>
            </div>
            <p class="hint">仅保存在当前页面的内存中，提交后由后端负责保管。</p>
          </div>

          <div class="field">
            <label class="label" for="pv-token">管理员令牌（X-Admin-Token）</label>
            <div class="key-row">
              <input
                id="pv-token"
                v-model="tokenDraft"
                class="input mono"
                type="password"
                placeholder="后端配置的管理员令牌"
                autocomplete="off"
                spellcheck="false"
                @keyup.enter="saveToken"
              />
              <button class="btn btn-sm" :disabled="!tokenDraft.trim()" @click="saveToken">
                {{ tokenSaved ? '更新' : '保存到内存' }}
              </button>
              <span v-if="tokenSaved" class="chip chip-ok">本次会话已保存</span>
            </div>
            <p class="hint">令牌只在此页面内存中保留，刷新即清除，也不会出现在任何界面上。</p>
          </div>

          <p v-if="formError" class="alert-line">
            <AppIcon name="alert" :size="14" />
            {{ formError }}
          </p>

          <div class="dialog-actions">
            <span class="hint">密钥与管理令牌既不会写入 localStorage，也不会显示在页面任何位置。</span>
            <div class="row">
              <button class="btn" @click="emit('close')">取消</button>
              <button class="btn btn-primary" :disabled="submitting || !canSubmit" @click="submit">
                <span v-if="submitting" class="spin" />
                <AppIcon v-else name="check" :size="14" />
                {{ submitting ? '保存中…' : '保存供应商' }}
              </button>
            </div>
          </div>
        </section>
      </div>
    </div>
  </div>
</template>

<style scoped>
.backdrop {
  position: fixed;
  inset: 0;
  background: rgba(15, 26, 47, .42);
  backdrop-filter: blur(2px);
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding: 8vh 20px 40px;
  z-index: 90;
  overflow: auto;
}
.dialog {
  width: min(720px, 100%);
  box-shadow: var(--shadow-lg);
  animation: rise .18s ease-out;
  overflow: hidden;
}
.dialog-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 16px 20px;
  border-bottom: 1px solid var(--border);
  background: linear-gradient(180deg, #fbfcfe, var(--surface));
}
.dialog-head h2 { font-size: 16px; font-weight: 650; letter-spacing: .2px; }
.dialog-head .hint { margin-top: 2px; }
.head-icon {
  display: grid;
  place-items: center;
  width: 34px; height: 34px;
  border-radius: 9px;
  background: var(--primary-soft);
  color: var(--primary);
  border: 1px solid var(--primary-line);
  flex: none;
}
.dialog-body { padding: 18px 20px 20px; display: flex; flex-direction: column; gap: 20px; max-height: 72vh; overflow: auto; }
.block { display: flex; flex-direction: column; gap: 12px; }
.block-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.block-head h3 { font-size: 13px; font-weight: 650; color: var(--text-2); letter-spacing: .3px; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.provider-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.provider-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius);
  background: var(--surface-2);
}
.provider-main { min-width: 0; }
.provider-name { gap: 6px; flex-wrap: wrap; font-size: 13px; }
.provider-meta { font-size: 11.5px; color: var(--muted); margin-top: 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chip-primary { color: var(--primary); background: var(--primary-soft); border-color: var(--primary-line); }
.chip-ok { color: var(--pass); background: var(--pass-soft); border-color: var(--pass-line); }
.empty-line { font-size: 12.5px; color: var(--muted); background: var(--surface-2); border: 1px dashed var(--border-strong); border-radius: var(--radius); padding: 12px; }
.key-row { display: flex; align-items: center; gap: 8px; }
.key-row .input { flex: 1; }
.alert-line {
  display: flex; align-items: center; gap: 6px;
  color: var(--fail); background: var(--fail-soft);
  border: 1px solid var(--fail-line); border-radius: var(--radius-sm);
  padding: 7px 10px; font-size: 12.5px;
}
.dialog-actions {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding-top: 12px; border-top: 1px solid var(--border);
}
.dialog-actions .hint { max-width: 60%; font-size: 11.5px; }
@media (max-width: 620px) {
  .grid2 { grid-template-columns: 1fr; }
  .dialog-actions { flex-direction: column; align-items: stretch; }
  .dialog-actions .hint { max-width: none; }
}
</style>
