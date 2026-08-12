import { computed, ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { api, ApiError } from '@/api/client'
import type { ConnectionState, SetupStatus, ThemeMode } from '@/api/types'

const getInitialTheme = (): ThemeMode => {
  const stored = localStorage.getItem('relora-theme')
  return stored === 'light' || stored === 'dark' || stored === 'system' ? stored : 'system'
}

export const useAppStore = defineStore('app', () => {
  const theme = ref<ThemeMode>(getInitialTheme())
  const sidebarOpen = ref(false)
  const connection = ref<ConnectionState>('connecting')
  const booted = ref(false)
  const setup = ref<SetupStatus | null>(null)
  const banner = ref<string | null>(null)

  const resolvedTheme = computed<'light' | 'dark'>(() => {
    if (theme.value !== 'system') return theme.value
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
  })

  const applyTheme = () => {
    document.documentElement.dataset.theme = resolvedTheme.value
    document.documentElement.style.colorScheme = resolvedTheme.value
    localStorage.setItem('relora-theme', theme.value)
  }
  watch(theme, applyTheme, { immediate: true, flush: 'sync' })

  async function bootstrap() {
    try {
      const [setupResult, sessionResult, telegramResult] = await Promise.allSettled([
        api.setupStatus(), api.sessionStatus(), api.telegramStatus(),
      ])
      if (setupResult.status === 'rejected') throw setupResult.reason
      const base = setupResult.value
      const session = sessionResult.status === 'fulfilled' ? sessionResult.value : null
      const telegram = telegramResult.status === 'fulfilled' ? telegramResult.value : null
      setup.value = {
        ...base,
        authenticated: session?.authenticated ?? base.authenticated,
        telegram_configured: telegram?.configured ?? base.telegram_configured,
        telegram_authorized: telegram?.authorized ?? base.telegram_authorized,
      }
      // HTTP/SSE availability is not the same thing as a live Telegram session.
      // Keep the UI honest when the local API is healthy but Telegram is not.
      connection.value = telegram?.connected && telegram.authorized ? 'online' : 'offline'
    } catch (error) {
      connection.value = 'offline'
      if (!(error instanceof ApiError && (error.status === 401 || error.status === 403))) {
        banner.value = '服务暂时不可用，正在以本地缓存模式运行。'
      }
    } finally {
      booted.value = true
    }
  }

  function toggleTheme() {
    theme.value = resolvedTheme.value === 'dark' ? 'light' : 'dark'
  }

  return { theme, resolvedTheme, sidebarOpen, connection, booted, setup, banner, bootstrap, toggleTheme }
})
