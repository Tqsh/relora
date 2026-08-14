<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Archive, Bot, Check, ChevronDown, CircleAlert, LoaderCircle, MessageSquarePlus, Pencil, Plus, Trash2, Wrench } from 'lucide-vue-next'
import { api, ApiError, openEventStream } from '@/api/client'
import type { AgentRun, AgentSession, AskActivity, AskTraceEvent } from '@/api/types'
import CoverageStrip from '@/components/CoverageStrip.vue'

const route = useRoute()
const router = useRouter()
const sessions = ref<AgentSession[]>([])
const turns = ref<AgentRun[]>([])
const question = ref('')
const loading = ref(false)
const sending = ref(false)
const error = ref('')
const reconnecting = ref(false)
const scopeOpen = ref(false)
const scopeChat = ref('')
const scopeStart = ref('')
const scopeEnd = ref('')
let stream: ReturnType<typeof openEventStream> | null = null

const sessionId = computed(() => typeof route.params.sessionId === 'string' ? route.params.sessionId : '')
const currentSession = computed(() => sessions.value.find((item) => item.id === sessionId.value) ?? null)
const activeRun = computed(() => [...turns.value].reverse().find((item) => !isTerminal(item.status)) ?? null)

const isTerminal = (status: string) => ['completed', 'complete', 'partial', 'failed', 'stale'].includes(status)
const record = (value: unknown): Record<string, unknown> => value && typeof value === 'object' ? value as Record<string, unknown> : {}
const text = (...values: unknown[]) => String(values.find((value) => typeof value === 'string' && value) ?? '')
const list = (value: unknown) => Array.isArray(value) ? value.map(String) : []
const numberValue = (...values: unknown[]) => {
  const value = values.find((item) => typeof item === 'number' && Number.isFinite(item))
  return typeof value === 'number' ? value : null
}

async function loadSessions() {
  sessions.value = await api.getAgentSessions(true)
}

async function loadTurns(id: string) {
  stream?.close()
  turns.value = []
  reconnecting.value = false
  if (!id) return
  loading.value = true
  error.value = ''
  try {
    turns.value = await api.getAgentTurns(id, undefined, 20)
    const running = [...turns.value].reverse().find((item) => !isTerminal(item.status))
    if (running) subscribe(running)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '会话加载失败'
  } finally {
    loading.value = false
  }
}

async function newSession() {
  error.value = ''
  try {
    const created = await api.createAgentSession()
    sessions.value.unshift(created)
    await router.push(`/agent/${created.id}`)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : '新建会话失败'
  }
}

async function submit() {
  const value = question.value.trim()
  if (!value || sending.value) return
  let target = currentSession.value
  sending.value = true
  error.value = ''
  try {
    if (!target) {
      target = await api.createAgentSession()
      sessions.value.unshift(target)
      await router.push(`/agent/${target.id}`)
    }
    const payload: Record<string, unknown> = { question: value }
    if (scopeOpen.value) {
      payload.chat_id = scopeChat.value ? Number(scopeChat.value) : null
      payload.start = scopeStart.value ? new Date(scopeStart.value).toISOString() : null
      payload.end = scopeEnd.value ? new Date(scopeEnd.value).toISOString() : null
    }
    const run = await api.createAgentTurn(target.id, payload as Parameters<typeof api.createAgentTurn>[1])
    turns.value.push(run)
    question.value = ''
    subscribe(run)
    await loadSessions()
    await nextTick()
    window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'smooth' })
  } catch (exc) {
    if (exc instanceof ApiError && exc.status === 409) error.value = '当前会话正在执行，或 AI 尚未启用。'
    else if (exc instanceof ApiError && exc.status === 503) error.value = '当前模型不支持原生 Function Call。'
    else error.value = exc instanceof Error ? exc.message : '发送失败'
  } finally {
    sending.value = false
  }
}

function upsertActivity(run: AgentRun, activity: AskActivity) {
  const index = run.activities.findIndex((item) => item.id === activity.id)
  if (index >= 0) run.activities[index] = { ...run.activities[index], ...activity } as AskActivity
  else run.activities.push(activity)
}

function applyEvent(run: AgentRun, event: AskTraceEvent) {
  if (event.seq <= run.trace_sequence) return
  run.trace_sequence = event.seq
  run.phase = event.phase || run.phase
  const data = record(event.data)
  const at = event.at || new Date().toISOString()
  if (event.type === 'ask.run.started' || event.type === 'ask.phase.changed') {
    const phase = text(data.phase, event.phase) || 'planning'
    upsertActivity(run, { kind: 'phase', id: `phase:${event.seq}`, seq: event.seq, at, phase, label: text(data.label) || phase })
  } else if (event.type === 'ask.reasoning.summary') {
    const summary = text(data.summary).slice(0, 200)
    if (summary) upsertActivity(run, { kind: 'reasoning', id: `reasoning:${event.seq}`, seq: event.seq, at, summary })
  } else if (event.type.startsWith('ask.tool.')) {
    const status = event.type.endsWith('.completed') ? 'completed' : event.type.endsWith('.failed') ? 'failed' : 'running'
    const callId = text(data.call_id) || String(event.seq)
    upsertActivity(run, {
      kind: 'tool', id: `tool:${callId}`, seq: event.seq, at, call_id: callId,
      tool_name: text(data.tool) || 'telegram', label: text(data.label, data.message) || '读取 Telegram 信息', status,
      safe_arguments: record(data.args_summary), result_count: numberValue(data.result_count), duration_ms: numberValue(data.duration_ms),
      truncated: Boolean(data.truncated), evidence_ids: list(data.evidence_ids), error: text(data.message) || null,
    })
  } else if (event.type === 'ask.answer.started') {
    run.status = 'answering'; run.phase = 'answering'; run.draft_answer = ''
  } else if (event.type === 'ask.answer.delta') {
    run.status = 'answering'; run.phase = 'answering'; run.draft_answer += text(data.text, data.delta)
  } else if (event.type === 'ask.answer.completed') {
    run.answer = text(data.answer) || run.draft_answer
    run.draft_answer = run.answer || run.draft_answer
    run.status = text(data.status) === 'partial' ? 'partial' : 'completed'
    run.phase = run.status
    void refreshRun(run.id)
  } else if (event.type === 'ask.run.failed' || event.type === 'ask.run.stale') {
    run.status = event.type.endsWith('stale') ? 'stale' : 'failed'
    run.phase = run.status
    run.error = text(data.message) || 'Agent 运行失败'
  }
}

async function refreshRun(runId: string) {
  try {
    const snapshot = await api.getAgentRun(runId)
    const index = turns.value.findIndex((item) => item.id === runId)
    if (index >= 0) turns.value[index] = snapshot
    if (isTerminal(snapshot.status)) { stream?.close(); reconnecting.value = false }
  } catch { /* durable trace remains visible */ }
}

function subscribe(run: AgentRun) {
  stream?.close()
  let connected = false
  stream = openEventStream(`/agent/runs/${encodeURIComponent(run.id)}/events`, (event) => {
    applyEvent(run, event as AskTraceEvent)
  }, (isConnected) => {
    reconnecting.value = !isConnected && connected
    connected ||= isConnected
  }, { after: run.trace_sequence })
}

async function continueRun(run: AgentRun) {
  const next = await api.continueAgentRun(run.id)
  const index = turns.value.findIndex((item) => item.id === run.id)
  if (index >= 0) turns.value[index] = next
  subscribe(next)
}

async function renameSession(item: AgentSession) {
  const title = window.prompt('会话名称', item.title)?.trim()
  if (!title) return
  const updated = await api.patchAgentSession(item.id, { title })
  sessions.value = sessions.value.map((value) => value.id === item.id ? updated : value)
}

async function archiveSession(item: AgentSession) {
  const updated = await api.patchAgentSession(item.id, { status: item.status === 'active' ? 'archived' : 'active' })
  sessions.value = sessions.value.map((value) => value.id === item.id ? updated : value)
}

async function removeSession(item: AgentSession) {
  if (!window.confirm(`删除“${item.title}”及其全部 Agent 记录？Telegram 缓存不会删除。`)) return
  await api.deleteAgentSession(item.id)
  sessions.value = sessions.value.filter((value) => value.id !== item.id)
  if (sessionId.value === item.id) await router.push('/agent')
}

watch(sessionId, (id) => { void loadTurns(id) }, { immediate: true })
onMounted(() => { void loadSessions() })
onBeforeUnmount(() => stream?.close())
</script>

<template>
  <div class="agent-layout">
    <aside class="agent-sessions" aria-label="Agent 会话">
      <button class="button button--primary agent-new" @click="newSession"><Plus :size="17" /> 新对话</button>
      <div v-for="item in sessions" :key="item.id" class="agent-session-row" :class="{ 'is-active': item.id === sessionId }">
        <RouterLink :to="`/agent/${item.id}`" class="agent-session-link">
          <span>{{ item.title }}</span><small>{{ item.turn_count }} 轮 · {{ item.status === 'archived' ? '已归档' : '活跃' }}</small>
        </RouterLink>
        <div class="agent-session-actions">
          <button class="icon-button" aria-label="重命名" @click="renameSession(item)"><Pencil :size="14" /></button>
          <button class="icon-button" :aria-label="item.status === 'active' ? '归档' : '恢复'" @click="archiveSession(item)"><Archive :size="14" /></button>
          <button class="icon-button" aria-label="删除" @click="removeSession(item)"><Trash2 :size="14" /></button>
        </div>
      </div>
    </aside>

    <main class="agent-main">
      <header class="page-header agent-header">
        <div><span class="eyebrow">Telegram Agent</span><h1>{{ currentSession?.title || '开始一个新对话' }}</h1><p>主体发现与消息查询统一由只读 Agent 完成。</p></div>
        <span v-if="reconnecting" class="connection-pill">正在重连</span>
      </header>

      <div v-if="loading" class="agent-loading"><LoaderCircle class="spin" :size="22" /> 正在恢复会话…</div>
      <section v-else class="agent-turns">
        <article v-for="run in turns" :key="run.id" class="agent-turn">
          <div class="agent-question"><strong>你</strong><p>{{ run.question }}</p></div>
          <div class="agent-answer">
            <div class="agent-avatar"><Bot :size="18" /></div>
            <div class="agent-answer-body">
              <details class="agent-trace" :open="!isTerminal(run.status)">
                <summary><span>思考过程</span><small>判断摘要与可验证工具轨迹，不是模型原始内部推理</small><ChevronDown :size="16" /></summary>
                <div class="agent-timeline">
                  <div v-for="activity in run.activities" :key="activity.id" class="agent-activity" :class="`is-${activity.kind}`">
                    <Check v-if="activity.kind === 'tool' && activity.status === 'completed'" :size="15" />
                    <CircleAlert v-else-if="activity.kind === 'notice' || (activity.kind === 'tool' && activity.status === 'failed')" :size="15" />
                    <Wrench v-else-if="activity.kind === 'tool'" :size="15" />
                    <span v-else class="activity-dot" />
                    <div>
                      <strong v-if="activity.kind === 'phase'">{{ activity.label }}</strong>
                      <span v-else-if="activity.kind === 'reasoning'">{{ activity.summary }}</span>
                      <template v-else-if="activity.kind === 'tool'">
                        <strong>{{ activity.label }}</strong>
                        <small>{{ activity.tool_name }}<template v-if="activity.result_count != null"> · {{ activity.result_count }} 项</template><template v-if="activity.duration_ms != null"> · {{ activity.duration_ms }} ms</template></small>
                      </template>
                      <span v-else>{{ activity.message }}</span>
                    </div>
                  </div>
                </div>
              </details>

              <div v-if="run.draft_answer || run.answer" class="agent-answer-text" :class="{ 'is-draft': !isTerminal(run.status) }">
                <span v-if="!isTerminal(run.status)" class="draft-label">草稿，正在核验证据</span>
                <p>{{ run.answer || run.draft_answer }}</p><i v-if="!isTerminal(run.status)" class="stream-caret" />
              </div>
              <div v-else-if="run.error" class="inline-error">{{ run.error }}</div>
              <div v-else class="agent-pending"><LoaderCircle class="spin" :size="17" /> Agent 正在工作…</div>

              <div v-if="run.artifacts.length" class="artifact-grid">
                <article v-for="artifact in run.artifacts" :key="artifact.evidence_ref" class="artifact-card">
                  <strong>{{ artifact.kind === 'entity' ? (artifact.title || 'Telegram 主体') : (artifact.sender_name || '消息') }}</strong>
                  <small v-if="artifact.username">@{{ artifact.username }}</small>
                  <p v-if="artifact.text">{{ artifact.text }}</p>
                  <RouterLink v-if="artifact.chat_id" :to="`/chats/${artifact.chat_id}`">打开来源</RouterLink>
                </article>
              </div>
              <CoverageStrip v-if="isTerminal(run.status)" :coverage="run.coverage" />
              <button v-if="run.status === 'partial' && run.coverage.remaining_cursor" class="button button--secondary" @click="continueRun(run)">继续查找</button>
            </div>
          </div>
        </article>
      </section>

      <form class="agent-composer" @submit.prevent="submit">
        <textarea v-model="question" rows="3" placeholder="例如：帮我找找合肥的群" :disabled="sending || Boolean(activeRun)" @keydown.ctrl.enter.prevent="submit" />
        <div class="agent-composer-actions">
          <button type="button" class="button button--text" @click="scopeOpen = !scopeOpen">限定本轮范围 <ChevronDown :size="15" /></button>
          <button class="button button--primary" :disabled="!question.trim() || sending || Boolean(activeRun)"><MessageSquarePlus :size="17" />{{ sending ? '发送中' : '发送' }}</button>
        </div>
        <div v-if="scopeOpen" class="agent-scope">
          <label>本地 chat ID<input v-model="scopeChat" inputmode="numeric" placeholder="留空表示全部会话" /></label>
          <label>开始时间<input v-model="scopeStart" type="datetime-local" /></label>
          <label>结束时间<input v-model="scopeEnd" type="datetime-local" /></label>
        </div>
        <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
      </form>
    </main>
  </div>
</template>
