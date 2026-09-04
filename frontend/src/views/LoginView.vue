<script setup lang="ts">
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowRight, LockKeyhole, MoonStar, Sun } from 'lucide-vue-next'
import { api } from '@/api/client'
import { useAppStore } from '@/stores/app'

const password = ref('')
const busy = ref(false)
const error = ref('')
const router = useRouter()
const app = useAppStore()

async function submit() {
  busy.value = true
  error.value = ''
  try { await api.login(password.value); await app.bootstrap(); router.replace('/chats') }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '密码不正确。' }
  finally { busy.value = false }
}
</script>

<template>
  <main class="login-page">
    <button class="icon-button login-theme" aria-label="切换主题" @click="app.toggleTheme()"><Sun v-if="app.resolvedTheme === 'dark'" :size="19" /><MoonStar v-else :size="19" /></button>
    <section class="login-card">
      <div class="brand-mark brand-mark--large">R</div>
      <h1>欢迎回来</h1>
      <p>解锁你的 Relora 信息工作台</p>
      <form @submit.prevent="submit">
        <label class="field-label">管理员密码
          <div class="input-icon"><LockKeyhole :size="17" /><input v-model="password" type="password" autocomplete="current-password" autofocus placeholder="输入密码"></div>
        </label>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <button class="button button--primary button--wide" :disabled="busy || !password">{{ busy ? '正在解锁…' : '进入 Relora' }} <ArrowRight v-if="!busy" :size="17" /></button>
      </form>
      <small>仅在此设备上验证 · 不会连接第三方</small>
    </section>
  </main>
</template>
