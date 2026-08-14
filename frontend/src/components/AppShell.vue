<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import { useRoute } from 'vue-router'
import {
  CalendarDays,
  CircleHelp,
  CloudOff,
  Menu,
  MessageSquareText,
  MoonStar,
  Bot,
  ScrollText,
  Settings,
  Sun,
  X,
} from 'lucide-vue-next'
import { api, openEventStream } from '@/api/client'
import { useAppStore } from '@/stores/app'

const app = useAppStore()
const route = useRoute()
let stream: { close: () => void } | null = null

const items = [
  { to: '/today', label: '今天', caption: '把重要的事带回来', icon: CalendarDays },
  { to: '/agent', label: 'Agent', caption: '查询主体与消息', icon: Bot },
  { to: '/logs', label: '运行日志', caption: '复盘与优化执行', icon: ScrollText },
  { to: '/chats', label: '聊天', caption: '只读浏览消息', icon: MessageSquareText },
]

onMounted(() => {
  stream = openEventStream('/events', () => undefined, (connected) => {
    // This callback describes the local SSE transport, not Telegram itself.
    // Never turn an offline Telegram session into an apparent live connection.
    if (!connected && app.connection === 'online') app.connection = 'connecting'
    if (connected) {
      void api.telegramStatus()
        .then((status) => { app.connection = status.connected && status.authorized ? 'online' : 'offline' })
        .catch(() => { app.connection = 'offline' })
    }
  })
})
onBeforeUnmount(() => stream?.close())
</script>

<template>
  <div class="app-frame">
    <div v-if="app.sidebarOpen" class="sidebar-scrim" @click="app.sidebarOpen = false" />
    <aside class="sidebar" :class="{ 'sidebar--open': app.sidebarOpen }">
      <div class="sidebar-brand">
        <div class="brand-mark">R</div>
        <div>
          <div class="brand-name">Relora</div>
          <div class="brand-tagline">Telegram, remembered.</div>
        </div>
        <button class="icon-button sidebar-close" aria-label="关闭导航" @click="app.sidebarOpen = false"><X :size="19" /></button>
      </div>

      <nav class="main-nav" aria-label="主导航">
        <RouterLink
          v-for="item in items"
          :key="item.to"
          :to="item.to"
          class="nav-item"
          :class="{ 'is-active': route.path.startsWith(item.to) }"
          @click="app.sidebarOpen = false"
        >
          <component :is="item.icon" :size="19" :stroke-width="1.8" />
          <span><strong>{{ item.label }}</strong><small>{{ item.caption }}</small></span>
        </RouterLink>
      </nav>

      <div class="sidebar-note">
        <div class="privacy-pulse"><i /><span>只读模式</span></div>
        <p>Relora 不会发送消息，也不会改变 Telegram 的已读状态。</p>
      </div>

      <div class="sidebar-footer">
        <RouterLink to="/settings" class="footer-link" @click="app.sidebarOpen = false">
          <Settings :size="18" /> 设置
        </RouterLink>
        <span class="footer-link" title="部署、隐私与故障排查请查看项目 README"><CircleHelp :size="18" /> 帮助见 README</span>
      </div>
    </aside>

    <main class="app-main">
      <header class="mobile-bar">
        <button class="icon-button" aria-label="打开导航" @click="app.sidebarOpen = true"><Menu :size="20" /></button>
        <div class="mobile-logo"><span class="brand-mark brand-mark--mini">R</span>Relora</div>
        <button class="icon-button" aria-label="切换主题" @click="app.toggleTheme()">
          <Sun v-if="app.resolvedTheme === 'dark'" :size="19" /><MoonStar v-else :size="19" />
        </button>
      </header>

      <div v-if="app.connection === 'offline'" class="offline-banner" role="status">
        <CloudOff :size="17" />
        <span>Telegram 暂时离线。你仍可浏览已有缓存；Agent 查询可能受限。</span>
      </div>
      <div class="top-actions">
        <span class="connection-pill" :class="`is-${app.connection}`"><i />{{ app.connection === 'online' ? '实时连接' : app.connection === 'connecting' ? '正在连接' : '离线缓存' }}</span>
        <button class="icon-button" :title="app.resolvedTheme === 'dark' ? '切换为浅色' : '切换为深色'" @click="app.toggleTheme()">
          <Sun v-if="app.resolvedTheme === 'dark'" :size="18" /><MoonStar v-else :size="18" />
        </button>
        <RouterLink to="/settings" class="avatar avatar--me" aria-label="打开设置">我</RouterLink>
      </div>
      <slot />
    </main>
  </div>
</template>
