<script setup lang="ts">
import { computed } from 'vue'
import { CheckCircle2, CircleAlert, Database, Radio } from 'lucide-vue-next'
import type { Coverage } from '@/api/types'

const props = withDefaults(defineProps<{ coverage: Coverage; compact?: boolean; label?: string }>(), { compact: false })
const rangeText = computed(() => {
  const range = props.coverage.actual_time_range
  if (!range?.start && !range?.end) return null
  const fmt = (value: string | null) => value ? new Intl.DateTimeFormat('zh-CN', { month: 'short', day: 'numeric' }).format(new Date(value)) : '更早'
  return `${fmt(range.start)} – ${fmt(range.end)}`
})
</script>

<template>
  <div class="coverage-strip" :class="{ 'coverage-strip--compact': compact, 'is-complete': coverage.complete }">
    <component :is="coverage.complete ? CheckCircle2 : CircleAlert" :size="compact ? 15 : 18" />
    <div class="coverage-main">
      <strong>{{ label || (coverage.complete ? '范围已完整覆盖' : '当前为部分结果') }}</strong>
      <span v-if="!compact">
        已检查 {{ coverage.scanned_messages.toLocaleString() }} 条 ·
        <Database :size="13" /> {{ coverage.cached_messages.toLocaleString() }} 条缓存 ·
        <Radio :size="13" /> {{ coverage.remote_messages.toLocaleString() }} 条来自 Telegram
        <template v-if="rangeText"> · {{ rangeText }}</template>
      </span>
    </div>
    <span v-if="compact" class="coverage-count">{{ coverage.scanned_messages.toLocaleString() }} 条</span>
  </div>
  <p v-if="!compact && coverage.limitations.length" class="coverage-limit">{{ coverage.limitations.join('；') }}</p>
</template>
