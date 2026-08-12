<script setup lang="ts">
import { computed } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import { ArrowUpRight, AtSign, CalendarDays, FileText, Link2, MessageSquareReply, RefreshCw, Sparkles } from 'lucide-vue-next'
import { api } from '@/api/client'
import type { TodayItem, TodaySection } from '@/api/types'
import AvatarBadge from '@/components/AvatarBadge.vue'
import CoverageStrip from '@/components/CoverageStrip.vue'
import EmptyState from '@/components/EmptyState.vue'
import LoadingState from '@/components/LoadingState.vue'
import { useAppStore } from '@/stores/app'

const app = useAppStore()
const query = useQuery({ queryKey: ['today'], queryFn: api.getToday })
const todayData = computed(() => query.data.value)
const todayPending = computed(() => query.isPending.value)
const todayFetching = computed(() => query.isFetching.value)
const todayError = computed(() => query.isError.value)

const hour = new Date().getHours()
const greeting = hour < 11 ? '早上好' : hour < 18 ? '下午好' : '晚上好'
const todayLabel = new Intl.DateTimeFormat('zh-CN', { month: 'long', day: 'numeric', weekday: 'long' }).format(new Date())
const sections = computed(() => query.data.value?.sections ?? [])
const byKey = (key: string): TodaySection | undefined => sections.value.find((section) => section.key === key)
const needsReply = computed(() => byKey('needs_reply')?.items ?? [])
const important = computed(() => byKey('important_updates')?.items ?? [])
const files = computed(() => byKey('files_links')?.items ?? [])
const topics = computed(() => byKey('topics')?.items ?? [])
const total = computed(() => sections.value.reduce((sum, section) => sum + section.items.length, 0))

const relative = (value: string) => {
  const diff = Date.now() - new Date(value).getTime()
  if (diff < 60_000) return '刚刚'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  return new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit' }).format(new Date(value))
}

const openItem = (item: TodayItem) => `/chats/${encodeURIComponent(item.chat_id)}${item.message_id ? `?message=${encodeURIComponent(item.message_id)}` : ''}`
</script>

<template>
  <div class="page page--today">
    <header class="page-heading today-heading">
      <div>
        <div class="date-kicker"><CalendarDays :size="15" /> {{ todayLabel }}</div>
        <h1>{{ greeting }}<span class="heading-dot">。</span></h1>
        <p v-if="!todayPending && total">这里有 {{ total }} 件值得你留意的事。</p>
        <p v-else>让重要消息浮上来，其余的留在安静处。</p>
      </div>
      <button class="button button--ghost" :disabled="todayFetching" @click="query.refetch()"><RefreshCw :size="16" :class="{ spin: todayFetching }" /> 刷新</button>
    </header>

    <LoadingState v-if="todayPending" />
    <div v-else-if="todayError" class="error-panel">
      <strong>暂时无法整理今天</strong><p>Telegram 可能尚未连接。你可以稍后重试，已有缓存不会受影响。</p>
      <button class="button button--secondary" @click="query.refetch()">重新加载</button>
    </div>
    <template v-else>
      <CoverageStrip v-if="todayData" :coverage="todayData.coverage" compact label="今日扫描范围" />

      <EmptyState v-if="total === 0" title="今天很安静" :description="app.connection === 'offline' ? '当前仅查看本地缓存；连接 Telegram 后会补取今天的活动窗口。' : '没有待回复、重要更新或新文件。Relora 会继续留意新消息。'" :icon="Sparkles" />

      <section v-if="needsReply.length" class="today-section today-section--reply">
        <div class="section-heading">
          <div><span class="section-icon coral"><MessageSquareReply :size="18" /></span><h2>等待你的回复</h2><span class="section-count">{{ needsReply.length }}</span></div>
          <p>今天仍等待你回应的对话</p>
        </div>
        <div class="reply-grid">
          <RouterLink v-for="item in needsReply" :key="item.id" :to="openItem(item)" class="reply-card">
            <AvatarBadge :name="item.sender_name || item.chat_title" size="lg" />
            <div class="reply-content"><div><strong>{{ item.sender_name || item.chat_title }}</strong><span>{{ relative(item.sent_at) }}</span></div><p>{{ item.summary || item.title }}</p><small>{{ item.chat_title }}</small></div>
            <ArrowUpRight :size="17" class="card-arrow" />
          </RouterLink>
        </div>
      </section>

      <div class="today-columns">
        <section v-if="important.length" class="today-section surface-card">
          <div class="section-heading">
            <div><span class="section-icon amber"><AtSign :size="18" /></span><h2>重要动态</h2><span class="section-count">{{ important.length }}</span></div>
            <p>来自你关注的群组与频道</p>
          </div>
          <div class="feed-list">
            <RouterLink v-for="item in important" :key="item.id" :to="openItem(item)" class="feed-item">
              <span class="feed-marker" /><div><div class="feed-meta"><strong>{{ item.chat_title }}</strong><span>{{ relative(item.sent_at) }}</span></div><h3>{{ item.title }}</h3><p v-if="item.summary">{{ item.summary }}</p></div>
            </RouterLink>
          </div>
        </section>

        <section v-if="topics.length" class="today-section surface-card topic-card">
          <div class="section-heading"><div><span class="section-icon violet"><Sparkles :size="18" /></span><h2>今日话题</h2></div><p>从已缓存消息中提炼</p></div>
          <div class="topic-list">
            <RouterLink v-for="(item, index) in topics" :key="item.id" :to="openItem(item)" class="topic-item"><span>{{ String(index + 1).padStart(2, '0') }}</span><div><strong>{{ item.title }}</strong><p v-if="item.summary">{{ item.summary }}</p></div></RouterLink>
          </div>
        </section>
      </div>

      <section v-if="files.length" class="today-section files-section">
        <div class="section-heading"><div><span class="section-icon blue"><FileText :size="18" /></span><h2>文件与链接</h2><span class="section-count">{{ files.length }}</span></div><p>今天出现的可回看资料</p></div>
        <div class="file-row">
          <RouterLink v-for="item in files" :key="item.id" :to="openItem(item)" class="file-card">
            <span class="file-icon"><Link2 v-if="item.attachment?.kind === 'link'" :size="20" /><FileText v-else :size="20" /></span>
            <div><strong>{{ item.attachment?.name || item.title }}</strong><small>{{ item.chat_title }} · {{ relative(item.sent_at) }}</small></div><ArrowUpRight :size="16" />
          </RouterLink>
        </div>
      </section>
    </template>
  </div>
</template>
