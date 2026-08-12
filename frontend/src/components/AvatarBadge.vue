<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(defineProps<{ name: string; size?: 'sm' | 'md' | 'lg'; muted?: boolean }>(), { size: 'md' })
const initials = computed(() => props.name.trim().slice(0, 2).toUpperCase() || '·')
const hue = computed(() => {
  let value = 0
  for (const character of props.name) value = (value * 31 + character.charCodeAt(0)) % 360
  return value
})
</script>

<template>
  <span class="avatar" :class="[`avatar--${size}`, { 'avatar--muted': muted }]" :style="{ '--avatar-hue': hue }">{{ initials }}</span>
</template>
