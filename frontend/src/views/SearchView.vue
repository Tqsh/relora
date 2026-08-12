<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { useMutation, useQuery } from '@tanstack/vue-query'
import { ArrowRight, Bot, CalendarRange, Check, ChevronDown, CircleAlert, FileSearch, MessageSquareText, Radio, Search, Sparkles, X } from 'lucide-vue-next'
import { api, openEventStream } from '@/api/client'
import type { AskRun, Chat, EvidenceRef, SearchResult, SearchRun } from '@/api/types'
import AvatarBadge from '@/components/AvatarBadge.vue'
import CoverageStrip from '@/components/CoverageStrip.vue'
import EmptyState from '@/components/EmptyState.vue'
import { useAppStore } from '@/stores/app'

type Mode = 'search' | 'ask'
const mode = ref<Mode>('search')
const app = useAppStore()
const input = ref('')
const chatId = ref<string>('')
const from = ref('')
const to = ref('')
const attachmentType = ref('')
const activeSearch = ref<SearchRun | null>(null)
const activeAsk = ref<AskRun | null>(null)
const selectedEvidence = ref<EvidenceRef | null>(null)
const showFilters = ref(false)
let stream: { close: () => void } | null = null

const chatsQuery = useQuery({ queryKey: ['chats', 'search-filter'], queryFn: () => api.getChats(undefined, 100) })
const chats = computed<Chat[]>(() => chatsQuery.data.value?.items ?? [])
const hasFilters = computed(() => Boolean(chatId.value || from.value || to.value || attachmentType.value))
const startIso = () => from.value ? new Date(`${from.value}T00:00:00`).toISOString() : null
const endIso = () => to.value ? new Date(`${to.value}T23:59:59.999`).toISOString() : null

const searchMutation = useMutation({
  mutationFn: () => api.createSearchRun(input.value.trim(), {
    chat_id: chatId.value || null,
    start: startIso(),
    end: endIso(),
    attachment_type: attachmentType.value || null,
  }),
  onSuccess: (run) => {
    activeSearch.value = run
    subscribe(`/search/runs/${encodeURIComponent(run.id)}/events`, async () => {
      try { activeSearch.value = await api.getSearchRun(run.id) } catch { /* retain current results */ }
    })
  },
})

const askMutation = useMutation({
  mutationFn: () => api.createAskRun({
    question: input.value.trim(), chat_id: chatId.value || null, start: startIso(), end: endIso(),
  }),
  onSuccess: (run) => {
    activeAsk.value = run
    subscribe(`/ask/runs/${encodeURIComponent(run.id)}/events`, async () => {
      try { activeAsk.value = await api.getAskRun(run.id) } catch { /* retain progress */ }
    })
  },
})
const searchPending = computed(() => searchMutation.isPending.value)
const askPending = computed(() => askMutation.isPending.value)
const requestFailed = computed(() => mode.value === 'search' ? searchMutation.isError.value : askMutation.isError.value)
const requestError = computed(() => mode.value === 'search' ? searchMutation.error.value : askMutation.error.value)

function subscribe(path: string, callback: () => void | Promise<void>) {
  stream?.close()
  let stopped = false
  let timer: number | undefined
  let attempts = 0
  const terminal = () => {
    const status = path.includes('/search/') ? activeSearch.value?.status : activeAsk.value?.status
    return ['completed', 'partial', 'failed', 'offline'].includes(status || '')
  }
  const refresh = async (scheduleNext = false) => {
    if (stopped) return
    await callback()
    if (scheduleNext && !terminal() && attempts++ < 30) timer = window.setTimeout(() => refresh(true), 1000)
  }
  const eventStream = openEventStream(path, () => refresh(false), (connected) => { if (connected) refresh(false) })
  stream = {
    close: () => { stopped = true; eventStream.close(); if (timer) window.clearTimeout(timer) },
  }
  void refresh(true)
}
onBeforeUnmount(() => stream?.close())

function submit() {
  if (!input.value.trim()) return
  selectedEvidence.value = null
  if (mode.value === 'search') searchMutation.mutate()
  else askMutation.mutate()
}

async function continueAsk() {
  if (!activeAsk.value) return
  try {
    activeAsk.value = await api.continueAskRun(activeAsk.value.id)
    subscribe(`/ask/runs/${encodeURIComponent(activeAsk.value.id)}/events`, async () => {
      if (activeAsk.value) activeAsk.value = await api.getAskRun(activeAsk.value.id)
    })
  } catch { /* state remains actionable */ }
}

function clearAll() {
  input.value = ''; activeSearch.value = null; activeAsk.value = null; stream?.close()
}

const resultKey = (result: SearchResult) => `${result.message.chat_id}:${result.message.telegram_message_id ?? result.message.id}`
const dedupedResults = computed(() => {
  const seen = new Set<string>()
  return (activeSearch.value?.results ?? []).filter((result) => {
    const key = resultKey(result)
    if (seen.has(key)) return false
    seen.add(key); return true
  })
})

const evidenceById = computed(() => new Map((activeAsk.value?.evidence ?? []).map((item) => [item.id, item])))
const dateTime = (value: string) => new Intl.DateTimeFormat('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(new Date(value))

watch(mode, async () => { selectedEvidence.value = null; await nextTick() })
</script>

<template>
  <div class="page search-page">
    <header class="page-heading search-heading">
      <div><span class="eyebrow">SEARCH · UNDERSTAND</span><h1>找到，或直接问。</h1><p>在本地缓存与 Telegram 中检索，每个答案都回到原始消息。</p></div>
    </header>

    <section class="search-composer">
      <div class="mode-switch" aria-label="模式">
        <button :class="{ active: mode === 'search' }" @click="mode = 'search'"><Search :size="16" /> 搜索</button>
        <button :class="{ active: mode === 'ask' }" @click="mode = 'ask'"><Sparkles :size="16" /> Ask</button>
      </div>
      <form class="search-box" @submit.prevent="submit">
        <component :is="mode === 'search' ? Search : Sparkles" :size="22" />
        <input v-model="input" :placeholder="mode === 'search' ? '搜索人物、话题、文件或一段记忆…' : '问一个关于消息的问题…'" autofocus>
        <button v-if="input" type="button" class="input-clear" aria-label="清除" @click="clearAll"><X :size="17" /></button>
        <button class="search-submit" :disabled="!input.trim() || searchPending || askPending" :aria-label="mode === 'search' ? '搜索' : '提问'"><ArrowRight :size="20" /></button>
      </form>
      <div class="filter-bar">
        <button class="filter-trigger" :class="{ active: showFilters || hasFilters }" @click="showFilters = !showFilters"><CalendarRange :size="15" /> 筛选范围 <span v-if="hasFilters" class="filter-dot" /><ChevronDown :size="14" /></button>
        <span v-if="chatId" class="active-filter">{{ chats.find((chat) => chat.id === chatId)?.title || '指定聊天' }} <button @click="chatId = ''"><X :size="12" /></button></span>
        <span v-if="from || to" class="active-filter">{{ from || '不限' }} – {{ to || '现在' }} <button @click="from = ''; to = ''"><X :size="12" /></button></span>
        <span class="search-scope"><Radio :size="14" /> {{ app.connection === 'online' ? '本地 + Telegram' : '仅本地缓存' }}</span>
      </div>
      <div v-if="showFilters" class="filter-panel">
        <label>聊天范围<select v-model="chatId"><option value="">全部聊天</option><option v-for="chat in chats" :key="chat.id" :value="chat.id">{{ chat.title }}</option></select></label>
        <label>开始日期<input v-model="from" type="date"></label>
        <label>结束日期<input v-model="to" type="date"></label>
        <label v-if="mode === 'search'">附件类型<select v-model="attachmentType"><option value="">全部内容</option><option value="file">文件</option><option value="image">图片</option><option value="link">链接</option></select></label>
        <button class="button button--secondary" @click="showFilters = false">应用筛选</button>
      </div>
    </section>

    <div v-if="requestFailed" class="inline-alert is-error"><CircleAlert :size="17" /><span>{{ requestError?.message || '请求失败，请稍后重试。' }}</span></div>

    <section v-if="mode === 'search' && activeSearch" class="results-area">
      <div class="results-header"><div><h2>{{ activeSearch.status === 'completed' || activeSearch.status === 'offline' ? `${dedupedResults.length} 条结果` : '正在扩展搜索范围…' }}</h2><p>{{ activeSearch.status === 'offline' ? 'Telegram 当前不可用，以下仅为本地缓存结果。' : '先展示本地结果，Telegram 命中会自动加入。' }}</p></div><span class="run-status" :class="`is-${activeSearch.status}`"><i />{{ activeSearch.status === 'completed' ? '搜索完成' : activeSearch.status === 'offline' ? '仅本地' : activeSearch.status === 'failed' ? '搜索失败' : '正在检索' }}</span></div>
      <CoverageStrip :coverage="activeSearch.coverage" />
      <div v-if="dedupedResults.length" class="search-result-list">
        <RouterLink v-for="result in dedupedResults" :key="resultKey(result)" :to="`/chats/${encodeURIComponent(result.message.chat_id)}?message=${encodeURIComponent(result.message.id)}`" class="search-result">
          <AvatarBadge :name="result.message.chat_title || result.message.sender_name" />
          <div class="result-copy"><div class="result-meta"><strong>{{ result.message.chat_title || '聊天' }}</strong><span>{{ result.message.sender_name }} · {{ dateTime(result.message.sent_at) }}</span><span class="origin-badge" :class="result.origin"><Radio v-if="result.origin === 'telegram' || result.origin === 'both'" :size="11" /><Check v-else :size="11" />{{ result.origin === 'telegram' ? 'Telegram' : result.origin === 'both' ? '本地 + Telegram' : '本地' }}</span></div><p>{{ result.message.text || '此消息没有文字内容' }}</p><div v-if="result.message.attachments.length" class="attachment-chip"><FileSearch :size="13" />{{ result.message.attachments[0]?.name || '附件' }}</div></div><ArrowRight :size="16" class="card-arrow" />
        </RouterLink>
      </div>
      <EmptyState v-else-if="['completed', 'offline', 'failed'].includes(activeSearch.status)" title="没有找到相关消息" :description="activeSearch.status === 'offline' ? 'Telegram 当前不可用；本地缓存中没有匹配内容。' : '试试更短的关键词，或放宽聊天和日期范围。'" :icon="Search" />
      <div v-else class="searching-row"><span class="mini-loader" /><div><strong>正在询问 Telegram</strong><p>本地缓存暂时没有结果，远程结果会陆续出现。</p></div></div>
    </section>

    <section v-else-if="mode === 'ask' && activeAsk" class="ask-layout" :class="{ 'has-evidence-panel': selectedEvidence }">
      <article class="answer-card">
        <div class="answer-topline"><span class="ai-mark"><Sparkles :size="17" /></span><div><strong>Relora Answer</strong><span>{{ activeAsk.status === 'completed' ? '已完成' : activeAsk.status === 'partial' ? '部分回答' : '正在整理证据' }}</span></div></div>
        <div v-if="!activeAsk.answer" class="ask-progress">
          <div class="ask-progress-ring" :style="{ '--progress': `${activeAsk.progress || 12}%` }"><Sparkles :size="20" /></div>
          <div><strong>{{ activeAsk.progress_label || '正在扫描相关消息…' }}</strong><p>Relora 会先找到证据，再组织回答。</p></div>
        </div>
        <template v-else>
          <p class="answer-lead">{{ activeAsk.answer }}</p>
          <div v-if="activeAsk.claims.length" class="claim-list">
            <div v-for="(claim, index) in activeAsk.claims" :key="claim.id" class="claim-item">
              <span class="claim-number">{{ index + 1 }}</span>
              <div><p>{{ claim.text }}</p><div class="citation-row"><button v-for="evidenceId in claim.evidence_ids" :key="evidenceId" @click="selectedEvidence = evidenceById.get(evidenceId) || null">{{ evidenceById.get(evidenceId)?.chat_title || '证据' }} · {{ evidenceById.get(evidenceId) ? dateTime(evidenceById.get(evidenceId)!.sent_at) : evidenceId }}</button></div></div>
            </div>
          </div>
        </template>
        <CoverageStrip :coverage="activeAsk.coverage" />
        <div v-if="!activeAsk.coverage.complete && activeAsk.coverage.remaining_cursor" class="continue-box"><div><strong>还有更早的消息未扫描</strong><p>当前回答基于已检查的 {{ activeAsk.coverage.scanned_messages.toLocaleString() }} 条消息。继续时会从上次位置恢复。</p></div><button class="button button--primary" @click="continueAsk">继续扫描 <ArrowRight :size="16" /></button></div>
      </article>

      <aside v-if="selectedEvidence" class="evidence-panel">
        <div class="evidence-header"><div><span class="eyebrow">EVIDENCE</span><h3>原始证据</h3></div><button class="icon-button" aria-label="关闭证据" @click="selectedEvidence = null"><X :size="18" /></button></div>
        <div v-if="selectedEvidence.deleted" class="deleted-evidence"><CircleAlert :size="18" /><span>来源消息已被删除，旧正文不再可用。</span></div>
        <template v-else><div class="evidence-source"><AvatarBadge :name="selectedEvidence.chat_title" /><div><strong>{{ selectedEvidence.chat_title }}</strong><span>{{ selectedEvidence.sender_name }} · {{ dateTime(selectedEvidence.sent_at) }}</span></div></div><blockquote>{{ selectedEvidence.excerpt }}</blockquote><RouterLink :to="`/chats/${encodeURIComponent(selectedEvidence.chat_id)}?message=${encodeURIComponent(selectedEvidence.message_id)}`" class="button button--secondary button--wide"><MessageSquareText :size="16" /> 在上下文中查看</RouterLink></template>
      </aside>
    </section>

    <section v-else class="search-empty-hero">
      <span class="search-empty-orbit"><component :is="mode === 'search' ? Search : Bot" :size="28" /></span>
      <h2>{{ mode === 'search' ? '从你记得的任何片段开始' : '让消息为你回答' }}</h2>
      <p>{{ mode === 'search' ? '人名、关键词、一个文件标题，或一句模糊的话都可以。' : '指定聊天和时间范围可以得到更完整、更可验证的回答。' }}</p>
      <div class="prompt-suggestions">
        <button v-for="suggestion in (mode === 'search' ? ['上周的项目排期', '报销表格', '提到发布窗口的消息'] : ['最近十天项目有哪些重要决定？', '谁在等我的回复？', '总结这个月分享过的资料'])" :key="suggestion" @click="input = suggestion">{{ suggestion }}</button>
      </div>
    </section>
  </div>
</template>
