<script setup lang="ts">
defineProps<{ modelValue: boolean; title: string; description: string }>()
defineEmits<{ 'update:modelValue': [value: boolean] }>()
</script>
<template>
  <div class="setting-row toggle-row">
    <div><strong>{{ title }}</strong><p>{{ description }}</p></div>
    <label class="toggle"><input type="checkbox" :checked="modelValue" @change="$emit('update:modelValue', ($event.target as HTMLInputElement).checked)"><i /></label>
  </div>
</template>
