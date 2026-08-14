<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { Download, Filter, RefreshCw } from 'lucide-vue-next'
import { api } from '@/api/client'
import type { AgentLogItem } from '@/api/types'

const rows = ref<AgentLogItem[]>([])
const selected = ref<Record<string, unknown> | null>(null)
const loading = ref(false)
const provider = ref('')
const model = ref('')
const tool = ref('')
const status = ref('')
const start = ref('')
const end = ref('')

async function load() {
  loading.value = true
  try {
    rows.value = await api.getAgentLogs({
      provider: provider.value || undefined,
      model: model.value || undefined,
      tool: tool.value || undefined,
      status: status.value || undefined,
      start: start.value ? new Date(start.value).toISOString() : undefined,
      end: end.value ? new Date(end.value).toISOString() : undefined,
    })
  } finally { loading.value = false }
}

async function inspect(runId: string) {
  selected.value = await api.getAgentLog(runId)
}

onMounted(load)
</script>

<template>
  <div class="page-content logs-page">
    <header class="page-header">
      <div><span class="eyebrow">Agent observability</span><h1>运行日志</h1><p>安全结构化轨迹；不保存原始 thinking、系统提示或完整 Telegram 响应。</p></div>
      <button class="button button--secondary" @click="load"><RefreshCw :size="16" /> 刷新</button>
    </header>

    <section class="logs-filters surface-card">
      <Filter :size="17" />
      <input v-model="provider" placeholder="Provider" />
      <input v-model="model" placeholder="Model" />
      <select v-model="tool"><option value="">全部工具</option><option value="get_entity">get_entity</option><option value="get_msg">get_msg</option></select>
      <select v-model="status"><option value="">全部状态</option><option value="complete">完成</option><option value="partial">部分</option><option value="failed">失败</option><option value="stale">失效</option></select>
      <input v-model="start" type="datetime-local" aria-label="开始时间" />
      <input v-model="end" type="datetime-local" aria-label="结束时间" />
      <button class="button button--primary" @click="load">筛选</button>
    </section>

    <div class="logs-layout">
      <section class="logs-list surface-card">
        <p v-if="loading">正在读取日志…</p>
        <button v-for="row in rows" :key="row.run_id" class="log-row" @click="inspect(row.run_id)">
          <span><strong>{{ row.question }}</strong><small>{{ row.provider }} / {{ row.model || '未记录' }} · 第 {{ row.turn_index }} 轮</small></span>
          <span class="log-metrics"><b>{{ row.status }}</b><small>{{ row.duration_ms ?? '—' }} ms · {{ row.tool_calls }} tools</small></span>
        </button>
      </section>

      <aside class="log-detail surface-card">
        <template v-if="selected">
          <div class="log-detail-head"><h2>运行详情</h2><a class="button button--secondary" :href="api.agentLogExportUrl(String((selected.run as Record<string, unknown>)?.id || ''))"><Download :size="15" /> 导出安全 JSON</a></div>
          <pre>{{ JSON.stringify(selected, null, 2) }}</pre>
        </template>
        <p v-else>选择一条运行记录，查看阶段、模型调用、工具调用、预算、覆盖和失败原因。</p>
      </aside>
    </div>
  </div>
</template>
