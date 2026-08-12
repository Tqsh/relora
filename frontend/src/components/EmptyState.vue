<script setup lang="ts">
import { computed, type Component } from 'vue'
import { Inbox } from 'lucide-vue-next'

const props = defineProps<{ title: string; description: string; icon?: Component }>()
const resolvedIcon = computed<Component>(() => props.icon ?? Inbox)
</script>

<template>
  <div class="empty-state">
    <span class="empty-icon"><component :is="resolvedIcon" :size="23" /></span>
    <strong>{{ title }}</strong>
    <p>{{ description }}</p>
    <slot />
  </div>
</template>
