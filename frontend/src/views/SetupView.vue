<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ArrowLeft, ArrowRight, Check, KeyRound, LockKeyhole, MessageCircle, ShieldCheck, Sparkles } from 'lucide-vue-next'
import { api } from '@/api/client'
import { useAppStore } from '@/stores/app'

type Step = 'welcome' | 'admin' | 'telegram' | 'code' | 'password' | 'ready'
const app = useAppStore()
const router = useRouter()
const step = ref<Step>('welcome')
const adminPassword = ref('')
const confirmPassword = ref('')
const phone = ref('')
const code = ref('')
const telegramPassword = ref('')
const phoneCodeHash = ref<string>()
const busy = ref(false)
const error = ref('')
const reveal = ref(false)

const stepNumber = computed(() => ({ welcome: 0, admin: 1, telegram: 2, code: 2, password: 2, ready: 3 }[step.value]))

async function createAdmin() {
  error.value = ''
  if (adminPassword.value.length < 10) return void (error.value = '管理员密码至少需要 10 个字符。')
  if (adminPassword.value !== confirmPassword.value) return void (error.value = '两次输入的密码不一致。')
  busy.value = true
  try { await api.createAdmin(adminPassword.value); step.value = 'telegram' }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '管理员创建失败。' }
  finally { busy.value = false }
}

async function sendCode() {
  error.value = ''
  if (!/^\+?[\d\s-]{7,}$/.test(phone.value)) return void (error.value = '请输入包含国家区号的有效手机号。')
  busy.value = true
  try {
    const response = await api.sendTelegramCode(phone.value.replace(/[\s-]/g, ''))
    phoneCodeHash.value = response.phone_code_hash
    step.value = 'code'
  } catch (cause) { error.value = cause instanceof Error ? cause.message : '验证码发送失败。' }
  finally { busy.value = false }
}

async function verifyCode() {
  error.value = ''
  busy.value = true
  try {
    const status = await api.verifyTelegramCode(phone.value.replace(/[\s-]/g, ''), code.value, phoneCodeHash.value)
    step.value = status.needs_password ? 'password' : 'ready'
  } catch (cause) { error.value = cause instanceof Error ? cause.message : '验证码无效，请重新检查。' }
  finally { busy.value = false }
}

async function verifyPassword() {
  error.value = ''
  busy.value = true
  try { await api.verifyTelegramPassword(telegramPassword.value); step.value = 'ready' }
  catch (cause) { error.value = cause instanceof Error ? cause.message : '两步验证密码不正确。' }
  finally { busy.value = false }
}

async function finish() {
  await app.bootstrap()
  router.replace('/chats')
}
</script>

<template>
  <main class="auth-layout setup-layout">
    <section class="auth-aside setup-aside">
      <div class="setup-brand"><span class="brand-mark">R</span><strong>Relora</strong></div>
      <div class="setup-promise">
        <span class="eyebrow eyebrow--light">你的私人信息层</span>
        <h1>让散落的消息，<br><em>重新变得有用。</em></h1>
        <p>Relora 把 Telegram 中真正重要的内容带回眼前，同时让数据留在你的设备里。</p>
      </div>
      <div class="trust-points">
        <span><ShieldCheck :size="18" /> 仅读取，不改变消息状态</span>
        <span><LockKeyhole :size="18" /> 本地缓存，由你掌控</span>
        <span><Sparkles :size="18" /> AI 默认关闭，随时可配置</span>
      </div>
      <div class="setup-orbit"><i /><i /><i /></div>
    </section>

    <section class="auth-panel setup-panel">
      <div class="step-track" aria-label="设置进度">
        <template v-for="n in 3" :key="n">
          <span :class="{ done: stepNumber > n, active: stepNumber === n }">{{ stepNumber > n ? '✓' : n }}</span>
          <i v-if="n < 3" :class="{ done: stepNumber > n }" />
        </template>
      </div>

      <div v-if="step === 'welcome'" class="auth-card auth-card--intro">
        <span class="auth-icon"><MessageCircle :size="25" /></span>
        <p class="step-label">欢迎使用</p>
        <h2>三分钟，准备好 Relora</h2>
        <p class="auth-description">接下来会创建本机管理员，并通过 Telegram 官方登录流程连接你的账号。不会进行全量历史下载。</p>
        <div class="setup-facts">
          <div><strong>按需缓存</strong><span>只有看过、搜过或需要分析的消息才会留在本地</span></div>
          <div><strong>不会标记已读</strong><span>浏览 Relora 不影响 Telegram 中的未读状态</span></div>
        </div>
        <button class="button button--primary button--wide" @click="step = 'admin'">开始设置 <ArrowRight :size="17" /></button>
      </div>

      <form v-else-if="step === 'admin'" class="auth-card" @submit.prevent="createAdmin">
        <button type="button" class="back-button" @click="step = 'welcome'"><ArrowLeft :size="16" /> 返回</button>
        <span class="auth-icon"><KeyRound :size="24" /></span>
        <p class="step-label">第 1 步，共 3 步</p>
        <h2>保护你的工作台</h2>
        <p class="auth-description">这个密码只用于登录当前设备上的 Relora。我们不会把它发送到任何服务。</p>
        <label class="field-label">管理员密码
          <div class="input-wrap"><input v-model="adminPassword" :type="reveal ? 'text' : 'password'" autocomplete="new-password" placeholder="至少 10 个字符" autofocus><button type="button" @click="reveal = !reveal">{{ reveal ? '隐藏' : '显示' }}</button></div>
        </label>
        <label class="field-label">再次输入
          <input v-model="confirmPassword" type="password" autocomplete="new-password" placeholder="确认管理员密码">
        </label>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <button class="button button--primary button--wide" :disabled="busy">{{ busy ? '正在创建…' : '继续连接 Telegram' }} <ArrowRight v-if="!busy" :size="17" /></button>
      </form>

      <form v-else-if="step === 'telegram'" class="auth-card" @submit.prevent="sendCode">
        <button type="button" class="back-button" disabled title="管理员已创建；可继续连接或进入离线工作台"><ArrowLeft :size="16" /> 管理员已创建</button>
        <span class="auth-icon auth-icon--telegram"><MessageCircle :size="24" /></span>
        <p class="step-label">第 2 步，共 3 步</p>
        <h2>连接 Telegram</h2>
        <p class="auth-description">请输入账号手机号。Telegram 会在已登录的客户端内发送验证码。</p>
        <div v-if="app.setup && !app.setup.telegram_configured" class="inline-alert"><KeyRound :size="16" /><span>服务端还未配置 Telegram API 凭据。请在 <code>.env</code> 中设置后重启，或先进入离线工作台。</span></div>
        <label class="field-label">手机号
          <input v-model="phone" inputmode="tel" autocomplete="tel" placeholder="+86 138 0000 0000" autofocus>
        </label>
        <p class="field-help"><LockKeyhole :size="14" /> 登录会话保存在本机，不会写入日志。</p>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <button class="button button--primary button--wide" :disabled="busy || app.setup?.telegram_configured === false">{{ busy ? '正在发送…' : '发送验证码' }} <ArrowRight v-if="!busy" :size="17" /></button>
        <button type="button" class="button button--text button--wide setup-skip" @click="step = 'ready'">暂时跳过，进入离线工作台</button>
      </form>

      <form v-else-if="step === 'code'" class="auth-card" @submit.prevent="verifyCode">
        <button type="button" class="back-button" @click="step = 'telegram'"><ArrowLeft :size="16" /> 更换手机号</button>
        <span class="auth-icon auth-icon--telegram"><MessageCircle :size="24" /></span>
        <p class="step-label">验证 Telegram</p>
        <h2>输入收到的验证码</h2>
        <p class="auth-description">验证码已发送至 {{ phone }}。请查看 Telegram 官方会话，而不是短信收件箱。</p>
        <label class="field-label">验证码
          <input v-model="code" class="code-input" inputmode="numeric" autocomplete="one-time-code" placeholder="— — — — —" maxlength="8" autofocus>
        </label>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <button class="button button--primary button--wide" :disabled="busy || code.length < 4">{{ busy ? '正在验证…' : '验证并连接' }}</button>
      </form>

      <form v-else-if="step === 'password'" class="auth-card" @submit.prevent="verifyPassword">
        <span class="auth-icon"><LockKeyhole :size="24" /></span>
        <p class="step-label">Telegram 两步验证</p>
        <h2>还需要你的云密码</h2>
        <p class="auth-description">此账号启用了两步验证。密码仅会发送给 Telegram 完成认证。</p>
        <label class="field-label">两步验证密码
          <input v-model="telegramPassword" type="password" autocomplete="current-password" autofocus>
        </label>
        <p v-if="error" class="form-error" role="alert">{{ error }}</p>
        <button class="button button--primary button--wide" :disabled="busy">{{ busy ? '正在连接…' : '完成连接' }}</button>
      </form>

      <div v-else class="auth-card auth-card--intro">
        <span class="success-ring"><Check :size="30" /></span>
        <p class="step-label">设置完成</p>
        <h2>你的工作台已准备好</h2>
        <p class="auth-description">Relora 将从现在开始保存新消息。历史内容会在你浏览、搜索或提问时按需载入。</p>
        <button class="button button--primary button--wide" @click="finish">进入聊天 <ArrowRight :size="17" /></button>
      </div>
    </section>
  </main>
</template>
