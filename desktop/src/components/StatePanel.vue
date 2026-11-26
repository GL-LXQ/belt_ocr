<script setup lang="ts">
import { Loading, RefreshRight } from '@element-plus/icons-vue'
defineProps<{
  loading?: boolean
  error?: string
  empty?: boolean
  title?: string
  description?: string
}>()
defineEmits<{ retry: [] }>()
</script>
<template>
  <div
    v-if="loading || error || empty"
    class="state-panel"
    :data-state="error ? 'error' : loading ? 'loading' : 'empty'"
    :role="error ? 'alert' : 'status'"
    :aria-busy="Boolean(loading && !error)"
  >
    <ElResult v-if="error" icon="error" title="暂时无法读取" :sub-title="error">
      <template #extra
        ><ElButton :icon="RefreshRight" @click="$emit('retry')">重新读取</ElButton></template
      >
    </ElResult>
    <template v-else-if="loading">
      <ElIcon class="is-loading" :size="26"><Loading /></ElIcon>
      <strong>正在读取</strong>
      <p>{{ description || '正在从本地服务同步数据…' }}</p>
    </template>
    <ElEmpty v-else :image-size="64" :description="title || '暂无记录'">
      <p>{{ description || '尝试调整筛选条件，或等待新的周期完成。' }}</p>
      <slot />
    </ElEmpty>
  </div>
</template>
