<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useMutation, useQuery } from '@tanstack/vue-query'
import { useRouter } from 'vue-router'
import { AlertTriangle, Bot, Brush, Check, ChevronRight, CircleHelp, CloudOff, Database, HardDrive, KeyRound, Link, LockKeyhole, LogOut, MessageCircle, RefreshCw, Save, ShieldCheck, Sparkles, Trash2, Wifi } from 'lucide-vue-next'
import { api } from '@/api/client'
import type { AppSettings, Chat } from '@/api/types'
import { useAppStore } from '@/stores/app'
import ToggleRow from '@/components/ToggleRow.vue'

const app = useAppStore()
const router = useRouter()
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

const form = reactive<AppSettings>({
  theme: app.theme, today_include_muted: false, today_include_archived: false, today_sources: [], remote_search_limit: 200,
  max_scan_messages: 5000, llm_batch_messages: 100, cache_limit_bytes: 2 * 1024 ** 3, ai_enabled: false, ai_provider: 'disabled', ai_model: '', embedding_provider: 'fastembed',
})

watch(() => settingsQuery.data.value, (value) => { if (value) Object.assign(form, value) }, { immediate: true })
watch(() => form.theme, (value) => { app.theme = value })

const saveMutation = useMutation({
  mutationFn: () => api.updateSettings(form),
  onSuccess: (value) => { Object.assign(form, value); saved.value = true; window.setTimeout(() => saved.value = false, 1800) },
})
const saving = computed(() => saveMutation.isPending.value)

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
    <header class="page-heading settings-heading"><div><span class="eyebrow">PREFERENCES</span><h1>设置</h1><p>控制 Relora 如何连接、缓存和理解你的消息。</p></div><button class="button button--primary save-settings" :disabled="saving" @click="saveMutation.mutate()"><Check v-if="saved" :size="16" /><Save v-else :size="16" />{{ saved ? '已保存' : saving ? '保存中…' : '保存更改' }}</button></header>

    <div v-if="clearResult" class="inline-alert is-success"><Check :size="17" />{{ clearResult }}<button @click="clearResult = ''">关闭</button></div>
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
          <div class="ai-master" :class="{ enabled: form.ai_enabled }"><span><Sparkles :size="22" /></span><div><strong>启用 Ask 与智能摘要</strong><p>{{ form.ai_enabled ? 'AI 功能已启用，只有当前问题所需的上下文会被处理。' : '全文搜索、Today 规则和聊天浏览不依赖 AI。' }}</p></div><label class="toggle"><input v-model="form.ai_enabled" type="checkbox"><i /></label></div>
          <div class="settings-group" :class="{ disabled: !form.ai_enabled }">
            <label class="setting-field"><span><strong>Chat 模型供应商</strong><small>回答和摘要使用</small></span><select v-model="form.ai_provider" :disabled="!form.ai_enabled"><option value="disabled">不使用</option><option value="ollama">Ollama（本地）</option><option value="openai-compatible">OpenAI-compatible</option></select></label>
            <label class="setting-field"><span><strong>模型名称</strong><small>由服务端环境配置决定可用模型</small></span><input v-model="form.ai_model" :disabled="!form.ai_enabled" placeholder="例如 qwen3:8b"></label>
            <label class="setting-field"><span><strong>Embedding</strong><small>语义检索向量，推荐在本地运行</small></span><select v-model="form.embedding_provider" :disabled="!form.ai_enabled"><option value="fastembed">FastEmbed · 本地 384 维</option><option value="openai_compatible">OpenAI-compatible</option></select></label>
          </div>
          <div class="data-flow-card"><div class="flow-node"><Database :size="19" /><span>本地缓存</span></div><i /><div class="flow-node"><Bot :size="19" /><span>{{ form.ai_provider === 'ollama' ? '本地模型' : form.ai_provider === 'openai-compatible' ? '外部供应商' : 'AI 已关闭' }}</span></div><p>{{ form.ai_provider === 'openai-compatible' ? '提问时，候选消息片段会发送到你配置的外部端点。Telegram 会话和数据库绝不会发送。' : '消息内容不会离开此设备。' }}</p></div>
          <div class="inline-alert"><KeyRound :size="17" /><span>API Key 只从服务端 <code>.env</code> 读取，界面不会显示或保存密钥。</span></div>
          <div v-if="form.restart_required" class="inline-alert"><RefreshCw :size="17" /><span>{{ form.settings_note || 'AI 供应商或模型变更将在重启 Relora 后生效。' }}</span></div>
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
