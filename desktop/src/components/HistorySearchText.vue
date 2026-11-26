<script setup lang="ts">
import type { TextSegment } from '../lib/historySearch'

defineProps<{ segments: TextSegment[] }>()
</script>

<template>
  <span>
    <template v-for="(segment, index) in segments" :key="index">
      <mark v-if="segment.matched">{{ segment.text }}</mark>
      <template v-else>{{ segment.text }}</template>
    </template>
  </span>
</template>

<style scoped>
mark {
  background-color: var(--mist-amber-alert-bg);
  box-shadow: inset 0 -2px var(--mist-amber-alert-border);
  color: inherit;
  font: inherit;
  border-radius: 2px;
}
</style>
