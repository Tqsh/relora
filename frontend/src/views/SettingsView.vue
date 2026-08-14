<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useMutation, useQuery, useQueryClient } from '@tanstack/vue-query'
import { useRouter } from 'vue-router'
import { AlertTriangle, Bot, Brush, Check, ChevronRight, CircleHelp, CloudOff, Database, HardDrive, KeyRound, Link, LockKeyhole, LogOut, MessageCircle, RefreshCw, Save, ShieldCheck, Sparkles, Trash2, Wifi } from 'lucide-vue-next'
import { api } from '@/api/client'
import type { AiProvider, AppSettings, AppSettingsUpdate, Chat, DeepSeekModel, EmbeddingProvider, ThemeMode } from '@/api/types'
import { useAppStore } from '@/stores/app'
import ToggleRow from '@/components/ToggleRow.vue'

const app = useAppStore()
const router = useRouter()
const queryClient = useQueryClient()
const settingsQuery = useQuery({ queryKey: ['settings'], queryFn: api.getSettings })
const syncQuery = useQuery({ queryKey: ['sync-status'], queryFn: api.getSyncStatus, refetchInterval: 15_000 })
const telegramQuery = useQuery({ queryKey: ['telegram-status'], queryFn: api.telegramStatus })
const chatsQuery = useQuery({ queryKey: ['chats', 'settings-sources'], queryFn: () => api.getChats(undefined, 200) })
const telegramStatus = computed(() => telegramQuery.data.value)
const syncStatus = computed(() => syncQuery.data.value)
const sourceChats = computed<Chat[]>(() => (chatsQuery.data.value?.items ?? []).filter((chat) => chat.kind !== 'bot' && ['group', 'channel'].includes(chat.kind)))
const section = ref('connection')
const saved = ref(false)
const showClear = ref(false)
const showSources = ref(false)
const clearPhrase = ref('')
const clearAttachmentsOnly = ref(false)
const clearing = ref(false)
const clearResult = ref('')
const settingsValidationError = ref('')
const aiApiKey = ref('')
const clearAiApiKey = ref(false)
const aiConfigured = ref(false)
const aiApiKeyConfigured = ref(false)
const configuredAiProvider = ref<AiProvider>('disabled')
const configuredAiModel = ref('')
const deepSeekModels: Array<{ value: DeepSeekModel; label: string }> = [
  { value: 'deepseek-v4-flash', label: 'DeepSeek V4 Flash（默认）' },
  { value: 'deepseek-v4-pro', label: 'DeepSeek V4 Pro' },
]

interface SettingsForm {
  theme: ThemeMode
  today_include_muted: boolean
  today_include_archived: boolean
  today_sources: number[]
  remote_search_limit: number
  max_scan_messages: number
  llm_batch_messages: number
  cache_limit_bytes: number
  ai_enabled: boolean
  ai_provider: AiProvider
  ai_model: string
  embedding_provider: EmbeddingProvider
}

const form = reactive<SettingsForm>({
  theme: app.theme, today_include_muted: false, today_include_archived: false, today_sources: [], remote_search_limit: 200,
  max_scan_messages: 5000, llm_batch_messages: 100, cache_limit_bytes: 2 * 1024 ** 3, ai_enabled: false, ai_provider: 'disabled', ai_model: '', embedding_provider: 'fastembed',
})

function applySettings(value: AppSettings) {
  Object.assign(form, {
    theme: value.theme,
    today_include_muted: value.today_include_muted,
    today_include_archived: value.today_include_archived,
    today_sources: value.today_sources,
    remote_search_limit: value.remote_search_limit,
    max_scan_messages: value.max_scan_messages,
    llm_batch_messages: value.llm_batch_messages,
    cache_limit_bytes: value.cache_limit_bytes,
    ai_enabled: value.ai_enabled,
    ai_provider: value.ai_provider,
    ai_model: value.ai_model || '',
    embedding_provider: value.embedding_provider || 'fastembed',
  })
  aiConfigured.value = value.ai_configured
  aiApiKeyConfigured.value = value.ai_api_key_configured
  configuredAiProvider.value = value.ai_provider
  configuredAiModel.value = value.ai_model || ''
  if (!value.ai_configured) form.ai_enabled = false
}

watch(() => settingsQuery.data.value, (value) => { if (value) applySettings(value) }, { immediate: true })
watch(() => form.theme, (value) => { app.theme = value })
watch(() => form.ai_provider, (provider) => {
  settingsValidationError.value = ''
  if (provider === 'deepseek' && !['deepseek-v4-flash', 'deepseek-v4-pro'].includes(form.ai_model)) {
    form.ai_model = 'deepseek-v4-flash'
  }
  if (provider === 'disabled') form.ai_enabled = false
})
watch(aiApiKey, (value) => {
  settingsValidationError.value = ''
  if (value.trim()) clearAiApiKey.value = false
})

const saveMutation = useMutation({
  mutationFn: (payload: AppSettingsUpdate) => api.updateSettings(payload),
  onSuccess: (value) => {
    queryClient.setQueryData(['settings'], value)
    applySettings(value)
    aiApiKey.value = ''
    clearAiApiKey.value = false
    saved.value = true
    window.setTimeout(() => saved.value = false, 1800)
  },
})
const saving = computed(() => saveMutation.isPending.value)
const hasDeepSeekKey = computed(() => Boolean(aiApiKey.value.trim()) || (aiApiKeyConfigured.value && !clearAiApiKey.value))
const canEnableAi = computed(() => (
  form.ai_provider !== 'disabled'
  && aiConfigured.value
  && form.ai_provider === configuredAiProvider.value
  && form.ai_model === configuredAiModel.value
  && !clearAiApiKey.value
  && !aiApiKey.value.trim()
))
const isRemoteProvider = computed(() => ['deepseek', 'openai-compatible'].includes(form.ai_provider))
const keyState = computed(() => {
  if (clearAiApiKey.value) return '保存后清除'
  if (aiApiKey.value.trim()) return aiApiKeyConfigured.value ? '保存后替换' : '保存后配置'
  return aiApiKeyConfigured.value ? '已配置' : '未配置'
})
const saveError = computed(() => {
  if (settingsValidationError.value) return settingsValidationError.value
  const error = saveMutation.error.value || settingsQuery.error.value
  return error instanceof Error ? error.message : error ? '设置保存失败，请稍后重试。' : ''
})
const restartRequired = computed(() => Boolean(settingsQuery.data.value?.restart_required))
const settingsNote = computed(() => settingsQuery.data.value?.settings_note)

watch([() => form.ai_provider, () => form.ai_model, aiApiKey, clearAiApiKey], () => {
  if (!canEnableAi.value) form.ai_enabled = false
})

function setAiEnabled(event: Event) {
  const enabled = (event.target as HTMLInputElement).checked
  if (enabled && !canEnableAi.value) {
    form.ai_enabled = false
    settingsValidationError.value = form.ai_provider === 'deepseek'
      ? '请先配置 DeepSeek API Key，再手动启用 AI。'
      : '请先选择并配置 Chat 模型供应商。'
    return
  }
  form.ai_enabled = enabled
}

function markApiKeyForClearing() {
  aiApiKey.value = ''
  clearAiApiKey.value = true
  form.ai_enabled = false
  settingsValidationError.value = ''
}

function buildSettingsUpdate(): AppSettingsUpdate {
  const payload: AppSettingsUpdate = {
    theme: form.theme,
    today_include_muted: form.today_include_muted,
    today_include_archived: form.today_include_archived,
    today_sources: form.today_sources,
    remote_search_limit: form.remote_search_limit,
    max_scan_messages: form.max_scan_messages,
    llm_batch_messages: form.llm_batch_messages,
    cache_limit_bytes: form.cache_limit_bytes,
    ai_enabled: canEnableAi.value ? form.ai_enabled : false,
    ai_provider: form.ai_provider,
    ai_model: form.ai_model || null,
    embedding_provider: form.embedding_provider,
  }
  const nextKey = aiApiKey.value.trim()
  if (nextKey) payload.ai_api_key = nextKey
  if (clearAiApiKey.value) payload.clear_ai_api_key = true
  return payload
}

function saveSettings() {
  settingsValidationError.value = ''
  saved.value = false
  if (form.ai_provider === 'deepseek' && !hasDeepSeekKey.value && !clearAiApiKey.value) {
    settingsValidationError.value = '请输入 DeepSeek API Key；留空只会保留已配置的 Key。'
    section.value = 'ai'
    return
  }
  if (form.ai_provider === 'deepseek' && !['deepseek-v4-flash', 'deepseek-v4-pro'].includes(form.ai_model)) {
    settingsValidationError.value = '请选择受支持的 DeepSeek 模型。'
    section.value = 'ai'
    return
  }
  if (form.ai_enabled && !canEnableAi.value) {
    settingsValidationError.value = 'AI 尚未配置完成，无法启用。'
    section.value = 'ai'
    return
  }
  saveMutation.mutate(buildSettingsUpdate())
}

const cacheSize = computed(() => formatBytes(syncQuery.data.value?.cache_size_bytes ?? 0))
const cachePercent = computed(() => Math.min(100, Math.round(((syncQuery.data.value?.cache_size_bytes ?? 0) / form.cache_limit_bytes) * 100)))
function formatBytes(bytes: number) { if (!bytes) return '0 MB'; return bytes >= 1024 ** 3 ? `${(bytes / 1024 ** 3).toFixed(1)} GB` : `${Math.max(1, Math.round(bytes / 1024 ** 2))} MB` }
const datetime = (value?: string | null) => value ? new Intl.DateTimeFormat('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(new Date(value)) : '尚未同步'

async function clearCache() {
  if (clearPhrase.value !== '清除') return
  clearing.value = true
  try {
    const result = await api.clearCache({ attachments_only: clearAttachmentsOnly.value })
    clearResult.value = `已清除 ${result.deleted_messages ?? 0} 条缓存记录${result.reclaimed_bytes ? `，释放 ${formatBytes(result.reclaimed_bytes)}` : ''}。`
    showClear.value = false; clearPhrase.value = ''; await syncQuery.refetch()
  } finally { clearing.value = false }
}

async function logout() { await api.logout(); router.replace('/login') }

const nav = [
  { id: 'connection', label: '连接', icon: MessageCircle },
  { id: 'ai', label: 'AI 与数据', icon: Sparkles },
  { id: 'cache', label: '缓存与同步', icon: HardDrive },
  { id: 'appearance', label: '外观', icon: Brush },
  { id: 'security', label: '安全', icon: ShieldCheck },
]
</script>

<template>
  <div class="settings-page page">
    <header class="page-heading settings-heading"><div><span class="eyebrow">PREFERENCES</span><h1>设置</h1><p>控制 Relora 如何连接、缓存和理解你的消息。</p></div><button class="button button--primary save-settings" :disabled="saving" @click="saveSettings"><Check v-if="saved" :size="16" /><Save v-else :size="16" />{{ saved ? '已保存' : saving ? '保存并验证中…' : '保存更改' }}</button></header>

    <div v-if="clearResult" class="inline-alert is-success"><Check :size="17" />{{ clearResult }}<button @click="clearResult = ''">关闭</button></div>
    <div v-if="saveError" class="inline-alert is-error" role="alert"><AlertTriangle :size="17" /><span>{{ saveError }}</span></div>
    <div class="settings-layout">
      <nav class="settings-nav" aria-label="设置分类"><button v-for="item in nav" :key="item.id" :class="{ active: section === item.id }" @click="section = item.id"><component :is="item.icon" :size="17" />{{ item.label }}<ChevronRight :size="15" /></button></nav>

      <div class="settings-content">
        <section v-if="section === 'connection'" class="settings-section">
          <div class="settings-title"><div><h2>Telegram 连接</h2><p>一个账号，一份保存在当前设备上的登录会话。</p></div></div>
          <div class="connection-card" :class="{ connected: telegramStatus?.connected }">
            <span class="telegram-logo"><MessageCircle :size="24" /></span>
            <div><strong>{{ telegramStatus?.display_name || (telegramStatus?.authorized ? 'Telegram 账号' : '尚未连接') }}</strong><span v-if="telegramStatus?.username">@{{ telegramStatus.username }}</span><span v-else>{{ telegramStatus?.connected ? '实时更新已连接' : '现有缓存仍可使用' }}</span></div>
            <span class="status-badge" :class="telegramStatus?.connected ? 'is-connected' : 'is-offline'"><i />{{ telegramStatus?.connected ? '已连接' : '离线' }}</span>
          </div>
          <div class="settings-group">
            <div class="setting-row"><div class="setting-icon"><RefreshCw :size="18" /></div><div><strong>同步状态</strong><p>只接收新消息及按需载入的历史，不进行全量回填。</p><small>上次同步：{{ datetime(syncStatus?.last_synced_at) }}</small></div><button class="button button--secondary" :disabled="syncStatus?.state === 'syncing'" @click="api.retrySync().then(() => syncQuery.refetch())">{{ syncStatus?.state === 'syncing' ? '同步中…' : '立即重试' }}</button></div>
            <div class="setting-row"><div class="setting-icon"><Link :size="18" /></div><div><strong>Today 关注源</strong><p>首次默认包括未静音的置顶群组与频道。</p></div><button class="button button--text" type="button" @click="showSources = !showSources">管理 {{ form.today_sources.length }} 个来源 <ChevronRight :size="15" /></button></div>
            <div v-if="showSources" class="source-picker">
              <label v-for="chat in sourceChats" :key="chat.id"><input v-model="form.today_sources" type="checkbox" :value="Number(chat.id)"><span><strong>{{ chat.title }}</strong><small>{{ chat.kind === 'channel' ? '频道' : '群组' }}{{ chat.muted ? ' · 已静音' : '' }}{{ chat.archived ? ' · 已归档' : '' }}</small></span></label>
              <p v-if="!sourceChats.length">还没有可选择的群组或频道；连接 Telegram 后刷新此页。</p>
            </div>
            <ToggleRow v-model="form.today_include_muted" title="在 Today 中包含静音聊天" description="静音聊天仍会缓存实时消息；此选项只改变 Today 的展示。" />
            <ToggleRow v-model="form.today_include_archived" title="在 Today 中包含归档聊天" description="默认隐藏归档聊天中的更新。" />
          </div>
          <div class="readonly-notice"><LockKeyhole :size="19" /><div><strong>只读边界已启用</strong><p>Relora 没有发送、转发或标记已读的接口。浏览和同步不会修改 Telegram 状态。</p></div></div>
        </section>

        <section v-else-if="section === 'ai'" class="settings-section">
          <div class="settings-title"><div><h2>AI 与数据范围</h2><p>AI 默认关闭。启用前请确认消息将流向哪里。</p></div></div>
          <div class="ai-master" :class="{ enabled: form.ai_enabled }"><span><Sparkles :size="22" /></span><div><strong>启用 Agent 与智能摘要</strong><p>{{ form.ai_enabled ? 'AI 功能已启用，只有当前问题所需的上下文会被处理。' : canEnableAi ? '配置已就绪；保存前由你手动开启 AI。' : 'Today 规则和聊天浏览不依赖 AI；Agent 需要启用 AI。' }}</p></div><label class="toggle" :title="canEnableAi ? '手动启用或关闭 AI' : '请先完成供应商配置'"><input :checked="form.ai_enabled" :disabled="!canEnableAi" type="checkbox" aria-label="启用 Agent 与智能摘要" @change="setAiEnabled"><i /></label></div>
          <div v-if="form.ai_provider === 'deepseek' && !canEnableAi" class="inline-alert"><KeyRound :size="17" /><span>{{ aiApiKey.trim() ? '请先保存并通过 DeepSeek 验证；验证成功后才能手动启用 AI。' : '配置有效的 DeepSeek API Key 后，才能手动启用 AI。' }}</span></div>
          <div class="settings-group">
            <label class="setting-field"><span><strong>Chat 模型供应商</strong><small>回答和摘要使用；选择远程供应商会把必要消息片段发往该服务</small></span><select v-model="form.ai_provider"><option value="disabled">不使用</option><option value="deepseek">DeepSeek API</option><option value="ollama">Ollama（本地）</option><option value="openai-compatible">OpenAI-compatible</option></select></label>
            <label v-if="form.ai_provider === 'deepseek'" class="setting-field"><span><strong>DeepSeek 模型</strong><small>Flash 响应更快且为默认；Pro 适合更复杂的归纳</small></span><select v-model="form.ai_model" aria-label="DeepSeek 模型"><option v-for="model in deepSeekModels" :key="model.value" :value="model.value">{{ model.label }}</option></select></label>
            <label v-else class="setting-field"><span><strong>模型名称</strong><small>由对应服务端决定可用模型</small></span><input v-model="form.ai_model" placeholder="例如 qwen3:8b"></label>
            <div v-if="form.ai_provider === 'deepseek'" class="setting-field setting-field--secret"><span><strong>DeepSeek API Key</strong><small>{{ aiApiKeyConfigured ? '留空会保留现有 Key；输入新值会在保存时验证并替换' : '保存时会先向 DeepSeek 验证，验证失败不会替换当前设置' }}</small></span><div class="api-key-control"><input v-model="aiApiKey" type="password" aria-label="DeepSeek API Key" autocomplete="new-password" :placeholder="aiApiKeyConfigured ? '留空则保留已配置的 Key' : 'sk-…'"><span class="key-state" :class="{ configured: aiApiKeyConfigured && !clearAiApiKey }">{{ keyState }}</span><button v-if="aiApiKeyConfigured && !clearAiApiKey" type="button" class="button button--text" @click="markApiKeyForClearing">清除 Key</button><button v-else-if="clearAiApiKey" type="button" class="button button--text" @click="clearAiApiKey = false">撤销清除</button></div></div>
            <label class="setting-field"><span><strong>Embedding</strong><small>语义检索向量，推荐在本地运行</small></span><select v-model="form.embedding_provider"><option value="fastembed">FastEmbed · 本地 384 维</option><option value="disabled">关闭语义检索</option><option value="ollama">Ollama（本地）</option><option value="openai-compatible">OpenAI-compatible</option></select></label>
          </div>
          <div class="data-flow-card"><div class="flow-node"><Database :size="19" /><span>本地缓存</span></div><i /><div class="flow-node"><Bot :size="19" /><span>{{ form.ai_provider === 'deepseek' ? 'DeepSeek 云端' : form.ai_provider === 'ollama' ? '本地模型' : form.ai_provider === 'openai-compatible' ? '外部供应商' : 'AI 已关闭' }}</span></div><p>{{ isRemoteProvider ? 'Agent 或智能摘要运行时，当前问题所需的候选消息片段、问题文本和证据会发送给所选远程供应商；Telegram Session 与整个数据库不会发送。' : form.ai_provider === 'ollama' ? 'Agent 内容由本机 Ollama 处理，不会发送给云端模型。' : 'AI 已关闭，消息不会发送给模型供应商。' }}</p></div>
          <div v-if="form.ai_provider === 'deepseek'" class="inline-alert is-warning"><KeyRound :size="17" /><span>DeepSeek API Key 会以明文保存在本机 Relora SQLite 数据库中，不会回显到界面或写入日志。请仅在你信任并启用了磁盘加密的设备上使用。</span></div>
          <div v-if="restartRequired" class="inline-alert"><RefreshCw :size="17" /><span>{{ settingsNote || '部分运行时配置将在重启 Relora 后生效。' }}</span></div>
          <div class="settings-group">
            <label class="range-setting"><div><strong>单次最大扫描消息数</strong><p>达到上限时返回部分回答，可继续扫描。</p></div><output>{{ form.max_scan_messages.toLocaleString() }}</output><input v-model.number="form.max_scan_messages" type="range" min="500" max="20000" step="500"></label>
            <label class="range-setting"><div><strong>每批最多交给模型</strong><p>硬上限为 100 条，并同时遵守 token 上限。</p></div><output>{{ form.llm_batch_messages }} 条</output><input v-model.number="form.llm_batch_messages" type="range" min="20" max="100" step="10"></label>
          </div>
        </section>

        <section v-else-if="section === 'cache'" class="settings-section">
          <div class="settings-title"><div><h2>缓存与同步</h2><p>消息文本持久保留；附件在打开时下载并按空间上限清理。</p></div></div>
          <div class="storage-card"><div class="storage-top"><span class="setting-icon setting-icon--large"><HardDrive :size="22" /></span><div><strong>本地缓存</strong><p>{{ cacheSize }} / {{ formatBytes(form.cache_limit_bytes) }}</p></div><span>{{ cachePercent }}%</span></div><div class="storage-track"><i :style="{ width: `${cachePercent}%` }" /></div><div class="storage-legend"><span><i class="is-message" />消息与索引</span><span><i class="is-attachment" />附件</span><small>附件按 LRU 自动清理</small></div></div>
          <div class="settings-group">
            <label class="setting-field"><span><strong>附件缓存上限</strong><small>达到上限后优先移除最久未访问的附件</small></span><select v-model.number="form.cache_limit_bytes"><option :value="1 * 1024 ** 3">1 GB</option><option :value="2 * 1024 ** 3">2 GB</option><option :value="5 * 1024 ** 3">5 GB</option><option :value="10 * 1024 ** 3">10 GB</option></select></label>
            <label class="setting-field"><span><strong>远程搜索上限</strong><small>每次关键词搜索最多从 Telegram 获取</small></span><select v-model.number="form.remote_search_limit"><option :value="50">50 条</option><option :value="100">100 条</option><option :value="200">200 条（推荐）</option><option :value="500">500 条</option></select></label>
            <div class="setting-row"><div class="setting-icon"><Database :size="18" /></div><div><strong>重建搜索索引</strong><p>本地搜索异常时可重建 FTS 与语义索引，不会重新下载消息。</p></div><button class="button button--secondary" disabled title="MVP 后续版本">后续版本</button></div>
          </div>
          <div class="danger-row"><div><strong>清除本地缓存</strong><p>Telegram 中的消息不会受到影响。清除后可再次按需载入。</p></div><button class="button button--danger" @click="showClear = true"><Trash2 :size="16" />清除缓存</button></div>
        </section>

        <section v-else-if="section === 'appearance'" class="settings-section">
          <div class="settings-title"><div><h2>外观</h2><p>选择适合你阅读长消息的界面主题。</p></div></div>
          <div class="theme-options"><label v-for="option in [{ id: 'light', label: '浅色' }, { id: 'dark', label: '深色' }, { id: 'system', label: '跟随系统' }]" :key="option.id" :class="{ active: form.theme === option.id }"><input v-model="form.theme" type="radio" :value="option.id"><span class="theme-preview" :class="`theme-preview--${option.id}`"><i /><i /><i /></span><strong>{{ option.label }}</strong><Check v-if="form.theme === option.id" :size="16" /></label></div>
          <div class="reading-sample"><span class="eyebrow">阅读预览</span><h3>一段安静、清晰的信息</h3><p>Relora 使用温和的对比度和更舒展的行距，让长时间阅读聊天记录也保持轻松。</p></div>
        </section>

        <section v-else class="settings-section">
          <div class="settings-title"><div><h2>安全与会话</h2><p>查看本机安全边界并管理登录状态。</p></div></div>
          <div class="security-score"><span><ShieldCheck :size="28" /></span><div><strong>本地保护已启用</strong><p>服务仅绑定回环地址，凭据和消息正文不会进入日志。</p></div></div>
          <div class="settings-group">
            <div class="setting-row"><div class="setting-icon"><LockKeyhole :size="18" /></div><div><strong>管理员密码</strong><p>使用 Argon2id 哈希保存在本机。</p></div><button class="button button--secondary" disabled title="MVP 后续版本">后续版本</button></div>
            <div class="setting-row"><div class="setting-icon"><Wifi :size="18" /></div><div><strong>网络边界</strong><p>开发服务仅允许从 127.0.0.1 访问，不应直接暴露公网。</p></div><span class="status-badge is-connected"><i />仅本机</span></div>
            <div class="setting-row"><div class="setting-icon"><CircleHelp :size="18" /></div><div><strong>诊断信息</strong><p>日志默认脱敏，不包含 Session、密码、验证码或消息正文。</p></div><button class="button button--text" disabled title="MVP 后续版本">后续版本</button></div>
          </div>
          <button class="button button--secondary logout-button" @click="logout"><LogOut :size="16" />退出 Relora</button>
        </section>
      </div>
    </div>

    <div v-if="showClear" class="modal-backdrop" @click.self="showClear = false"><div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="clear-title"><span class="modal-warning"><AlertTriangle :size="22" /></span><h2 id="clear-title">清除本地缓存？</h2><p>这会移除已缓存消息、搜索索引和覆盖区间。Telegram 原始消息不受影响，但离线时将无法查看已清除内容。</p><label class="checkbox-row"><input v-model="clearAttachmentsOnly" type="checkbox">只清除附件文件，保留消息与索引</label><label class="field-label">输入“清除”以确认<input v-model="clearPhrase" placeholder="清除" autofocus></label><div class="modal-actions"><button class="button button--secondary" @click="showClear = false">取消</button><button class="button button--danger" :disabled="clearPhrase !== '清除' || clearing" @click="clearCache">{{ clearing ? '正在清除…' : '确认清除' }}</button></div></div></div>
  </div>
</template>
