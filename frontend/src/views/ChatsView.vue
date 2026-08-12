<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowDown, ArrowLeft, CheckCheck, ChevronDown, CloudOff, Download, ExternalLink, File, Image, LoaderCircle, MessageSquareText, MoreHorizontal, Paperclip, RefreshCw, Search, Wifi } from 'lucide-vue-next'
import { api } from '@/api/client'
import type { Attachment, Chat, Coverage, Message } from '@/api/types'
import { emptyCoverage } from '@/api/types'
import AvatarBadge from '@/components/AvatarBadge.vue'
import CoverageStrip from '@/components/CoverageStrip.vue'
import EmptyState from '@/components/EmptyState.vue'
import { useAppStore } from '@/stores/app'

const route = useRoute()
const router = useRouter()
const app = useAppStore()
const chats = ref<Chat[]>([])
const messages = ref<Message[]>([])
const coverage = ref<Coverage>(emptyCoverage())
const nextCursor = ref<string | null>(null)
const chatSearch = ref('')
const loadingChats = ref(true)
const loadingMessages = ref(false)
const loadingOlder = ref(false)
const hydrating = ref(false)
const error = ref('')
const attachmentError = ref('')
const cachingAttachment = ref<string | null>(null)
const listPaneOpen = ref(!route.params.chatId)
const timeline = ref<HTMLElement | null>(null)
const olderSentinel = ref<HTMLElement | null>(null)
let observer: IntersectionObserver | null = null

const selectedId = computed(() => route.params.chatId ? String(route.params.chatId) : '')
const selectedChat = computed(() => chats.value.find((chat) => String(chat.id) === selectedId.value))
const filteredChats = computed(() => {
  const term = chatSearch.value.trim().toLocaleLowerCase()
  return term ? chats.value.filter((chat) => chat.title.toLocaleLowerCase().includes(term) || chat.username?.toLocaleLowerCase().includes(term)) : chats.value
})
const orderedMessages = computed(() => [...messages.value].sort((a, b) => new Date(a.sent_at).getTime() - new Date(b.sent_at).getTime()))

function mergeMessages(incoming: Message[]) {
  const map = new Map(messages.value.map((message) => [message.id, message]))
  incoming.forEach((message) => map.set(message.id, message))
  messages.value = [...map.values()]
}

async function loadChats() {
  loadingChats.value = true
  try {
    const response = await api.getChats(undefined, 100)
    chats.value = response.items
    if (!selectedId.value && chats.value[0] && window.innerWidth >= 760) selectChat(chats.value[0])
  } catch { error.value = '聊天列表暂时不可用。' }
  finally { loadingChats.value = false }
}

async function loadChat(id: string) {
  messages.value = []; nextCursor.value = null; error.value = ''; loadingMessages.value = true
  try {
    const cached = await api.getMessages(id, undefined, 50)
    mergeMessages(cached.items); nextCursor.value = cached.next_cursor; coverage.value = cached.coverage
    await nextTick(); scrollToBottom()
    if (app.connection !== 'offline') {
      hydrating.value = true
      try {
        const fresh = await api.hydrateChat(id, { direction: 'latest', limit: 50 })
        mergeMessages(fresh.items); coverage.value = fresh.coverage
        if (fresh.next_cursor) nextCursor.value = fresh.next_cursor
        await nextTick(); scrollToBottom()
      } finally { hydrating.value = false }
    }
    const target = typeof route.query.message === 'string' ? route.query.message : ''
    if (target && !messages.value.some((message) => message.id === target)) await loadContext(target)
  } catch { error.value = app.connection === 'offline' ? '这个聊天还没有本地缓存。连接 Telegram 后再试。' : '消息加载失败，请重试。' }
  finally { loadingMessages.value = false }
}

async function loadOlder() {
  if (!selectedId.value || !nextCursor.value || loadingOlder.value) return
  loadingOlder.value = true
  const oldHeight = timeline.value?.scrollHeight ?? 0
  try {
    const page = app.connection === 'offline'
      ? await api.getMessages(selectedId.value, nextCursor.value, 50)
      : await api.hydrateChat(selectedId.value, { direction: 'older', cursor: nextCursor.value, limit: 50 })
    mergeMessages(page.items); nextCursor.value = page.next_cursor; coverage.value = page.coverage
    await nextTick()
    if (timeline.value) timeline.value.scrollTop += timeline.value.scrollHeight - oldHeight
  } finally { loadingOlder.value = false }
}

async function loadContext(messageId: string) {
  if (!selectedId.value || app.connection === 'offline') return
  hydrating.value = true
  try {
    const page = await api.hydrateChat(selectedId.value, { direction: 'context', message_id: messageId, limit: 40 })
    mergeMessages(page.items); coverage.value = page.coverage
    await nextTick()
    document.querySelector(`[data-message-id="${CSS.escape(messageId)}"]`)?.scrollIntoView({ block: 'center' })
  } finally { hydrating.value = false }
}

function selectChat(chat: Chat) {
  listPaneOpen.value = false
  router.push({ name: 'chats', params: { chatId: String(chat.id) } })
}
function scrollToBottom() { if (timeline.value) timeline.value.scrollTop = timeline.value.scrollHeight }

async function downloadAttachment(attachment: Attachment) {
  if (!attachment.cache_id || cachingAttachment.value) return
  attachmentError.value = ''
  cachingAttachment.value = attachment.cache_id
  try {
    await api.cacheAttachment(attachment.cache_id)
    attachment.cached = true
    attachment.url = api.attachmentContentUrl(attachment.cache_id)
  } catch (cause) {
    attachmentError.value = cause instanceof Error ? cause.message : '附件下载失败，请检查 Telegram 连接。'
  } finally {
    cachingAttachment.value = null
  }
}

const dayLabel = (value: string) => new Intl.DateTimeFormat('zh-CN', { month: 'long', day: 'numeric' }).format(new Date(value))
const timeLabel = (value: string) => new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit' }).format(new Date(value))
const shouldShowDay = (index: number) => index === 0 || new Date(orderedMessages.value[index - 1]!.sent_at).toDateString() !== new Date(orderedMessages.value[index]!.sent_at).toDateString()
const shouldShowSender = (index: number) => index === 0 || orderedMessages.value[index - 1]!.sender_id !== orderedMessages.value[index]!.sender_id || orderedMessages.value[index - 1]!.outgoing !== orderedMessages.value[index]!.outgoing

watch(selectedId, (id) => { if (id) loadChat(id) }, { immediate: true })
watch(olderSentinel, (element) => {
  observer?.disconnect()
  if (!element) return
  observer = new IntersectionObserver(([entry]) => { if (entry?.isIntersecting) loadOlder() }, { root: timeline.value, rootMargin: '160px' })
  observer.observe(element)
}, { flush: 'post' })
onMounted(loadChats)
onBeforeUnmount(() => observer?.disconnect())
</script>

<template>
  <div class="chat-workspace" :class="{ 'show-list': listPaneOpen }">
    <aside class="chat-list-pane">
      <div class="chat-list-header"><div><span class="eyebrow">CHATS</span><h1>聊天</h1></div><button class="icon-button" title="刷新列表" @click="loadChats"><RefreshCw :size="17" /></button></div>
      <label class="chat-search"><Search :size="16" /><input v-model="chatSearch" placeholder="筛选聊天"><kbd>⌘ K</kbd></label>
      <div class="chat-list">
        <div v-if="loadingChats" class="chat-list-loading"><span v-for="n in 5" :key="n" /></div>
        <button v-for="chat in filteredChats" v-else :key="chat.id" class="chat-list-item" :class="{ active: String(chat.id) === selectedId }" @click="selectChat(chat)">
          <AvatarBadge :name="chat.title" :muted="chat.muted" />
          <div><div><strong>{{ chat.title }}</strong><time>{{ chat.updated_at ? timeLabel(chat.updated_at) : '' }}</time></div><p>{{ chat.last_message?.text || (chat.kind === 'channel' ? '频道' : chat.kind === 'group' ? '群组' : '打开查看消息') }}</p></div>
          <span v-if="chat.unread_count" class="unread-badge">{{ chat.unread_count > 99 ? '99+' : chat.unread_count }}</span>
        </button>
        <EmptyState v-if="!loadingChats && !filteredChats.length" :title="chatSearch.trim() ? '没有匹配的聊天' : '还没有缓存聊天'" :description="chatSearch.trim() ? '换一个名称试试。' : app.connection === 'offline' ? '连接 Telegram 后会同步聊天列表；现有缓存仍可离线浏览。' : '正在等待 Telegram 聊天列表。'" />
      </div>
      <div class="chat-list-foot"><span><CheckCheck :size="14" />只读浏览</span><span>{{ chats.length }} 个聊天</span></div>
    </aside>

    <section v-if="selectedChat" class="conversation-pane">
      <header class="conversation-header">
        <button class="icon-button mobile-back" aria-label="返回聊天列表" @click="listPaneOpen = true"><ArrowLeft :size="20" /></button>
        <AvatarBadge :name="selectedChat.title" />
        <div><strong>{{ selectedChat.title }}</strong><span v-if="app.connection === 'online'"><i class="online-dot" />{{ hydrating ? '正在刷新最新消息' : 'Telegram 已连接' }}</span><span v-else><CloudOff :size="12" />离线缓存</span></div>
        <button class="icon-button" title="在聊天中搜索"><Search :size="18" /></button><button class="icon-button" title="更多信息"><MoreHorizontal :size="19" /></button>
      </header>
      <CoverageStrip :coverage="coverage" compact :label="coverage.complete ? '已缓存完整历史' : '按需缓存'" />

      <div ref="timeline" class="message-timeline">
        <div v-if="attachmentError" class="inline-alert is-error"><CloudOff :size="16" /><span>{{ attachmentError }}</span><button @click="attachmentError = ''">关闭</button></div>
        <div ref="olderSentinel" class="older-sentinel">
          <button v-if="nextCursor && !loadingOlder" class="load-older" @click="loadOlder"><ChevronDown :size="15" />加载更早消息</button>
          <span v-else-if="loadingOlder"><LoaderCircle :size="17" class="spin" />正在从 {{ app.connection === 'offline' ? '缓存' : 'Telegram' }} 加载…</span>
          <span v-else-if="orderedMessages.length">已到达当前缓存起点</span>
        </div>
        <div v-if="loadingMessages" class="timeline-loading"><LoaderCircle :size="22" class="spin" />正在打开缓存…</div>
        <EmptyState v-else-if="error && !orderedMessages.length" title="没有可显示的消息" :description="error" :icon="app.connection === 'offline' ? CloudOff : MessageSquareText" />
        <template v-for="(message, index) in orderedMessages" :key="message.id">
          <div v-if="shouldShowDay(index)" class="day-divider"><span>{{ dayLabel(message.sent_at) }}</span></div>
          <article :data-message-id="message.id" class="message-row" :class="{ outgoing: message.outgoing, compact: !shouldShowSender(index), deleted: message.deleted }">
            <AvatarBadge v-if="!message.outgoing && shouldShowSender(index)" :name="message.sender_name" size="sm" />
            <span v-else-if="!message.outgoing" class="avatar-spacer" />
            <div class="message-stack">
              <strong v-if="!message.outgoing && shouldShowSender(index)" class="message-sender">{{ message.sender_name }}</strong>
              <div class="message-bubble">
                <p v-if="message.deleted" class="deleted-copy">此消息已从 Telegram 删除</p><p v-else-if="message.text">{{ message.text }}</p>
                <div v-for="attachment in message.attachments" :key="attachment.id" class="message-attachment"><span><Image v-if="attachment.kind === 'image'" :size="19" /><File v-else :size="19" /></span><div><strong>{{ attachment.name || 'Telegram 附件' }}</strong><small>{{ attachment.cached ? '已缓存，可在新窗口打开' : attachment.cache_id ? '按需下载' : '等待同步附件元数据' }}</small></div><a v-if="attachment.cached && attachment.cache_id" class="icon-button" :href="attachment.url || api.attachmentContentUrl(attachment.cache_id)" target="_blank" rel="noopener noreferrer" title="打开附件"><ExternalLink :size="16" /></a><button v-else-if="attachment.cache_id" class="icon-button" :disabled="cachingAttachment === attachment.cache_id" title="下载并缓存附件" @click="downloadAttachment(attachment)"><LoaderCircle v-if="cachingAttachment === attachment.cache_id" :size="16" class="spin" /><Download v-else :size="16" /></button></div>
                <span class="message-time">{{ message.edited ? '已编辑 · ' : '' }}{{ timeLabel(message.sent_at) }}<CheckCheck v-if="message.outgoing" :size="13" /></span>
              </div>
            </div>
          </article>
        </template>
      </div>
      <div class="readonly-composer"><span><Paperclip :size="18" /></span><div><CheckCheck :size="16" /><strong>只读模式</strong><small>Relora 不会发送消息或标记已读</small></div><button title="跳到最新消息" @click="scrollToBottom"><ArrowDown :size="18" /></button></div>
    </section>
    <section v-else class="conversation-empty"><span class="conversation-graphic"><MessageSquareText :size="32" /><i /><i /></span><h2>选择一个聊天</h2><p>浏览缓存消息，或在连接 Telegram 时按需载入历史。</p><div><Wifi :size="15" /> 阅读不会改变未读状态</div></section>
  </div>
</template>
