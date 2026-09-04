<script setup lang="ts">
import { onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppShell from '@/components/AppShell.vue'
import { useAppStore } from '@/stores/app'

const app = useAppStore()
const route = useRoute()
const router = useRouter()

onMounted(() => app.bootstrap())

watch(
  () => [app.booted, app.setup, route.meta.public],
  () => {
    if (!app.booted || !app.setup) return
    if (app.setup.setup_required && route.name !== 'setup') router.replace('/setup')
    else if (!app.setup.setup_required && route.name === 'setup') router.replace(app.setup.authenticated ? '/chats' : '/login')
    else if (!app.setup.authenticated && !route.meta.public) router.replace('/login')
    else if (app.setup.authenticated && route.name === 'login') router.replace('/chats')
  },
  { deep: true },
)
</script>

<template>
  <div v-if="!app.booted" class="boot-screen">
    <div class="brand-mark brand-mark--large">R</div>
    <div class="boot-copy">
      <strong>Relora</strong>
      <span>正在打开你的信息工作台…</span>
    </div>
    <div class="boot-bar"><i /></div>
  </div>
  <AppShell v-else-if="route.meta.shell">
    <RouterView />
  </AppShell>
  <RouterView v-else />
</template>
