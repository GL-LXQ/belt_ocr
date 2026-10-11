<script setup lang="ts">
import { computed } from 'vue'
import { DataBoard } from '@element-plus/icons-vue'
import type { DiskStatus as DiskStatusData } from '../lib/types'

const props = defineProps<{ status: DiskStatusData | null }>()
const hasValidCapacity = computed(() => {
  const data = props.status
  return Boolean(
    data?.available &&
      Number.isFinite(data.total_bytes) &&
      Number.isFinite(data.used_bytes) &&
      Number.isFinite(data.free_bytes) &&
      data.total_bytes! > 0 &&
      data.used_bytes! >= 0 &&
      data.free_bytes! >= 0,
  )
})
const percentage = computed(() => {
  if (!hasValidCapacity.value) return 0
  return Math.min(100, Math.max(0, Math.round((props.status!.used_bytes! / props.status!.total_bytes!) * 100)))
})
const statusLabel = computed(() => {
  if (!hasValidCapacity.value) return '状态未知'
  return { normal: '正常', warning: '预警', critical: '空间不足', unavailable: '状态未知' }[
    props.status!.status
  ]
})
const statusClass = computed(() => `disk-status-${hasValidCapacity.value ? props.status!.status : 'unavailable'}`)
const freeLabel = computed(() =>
  hasValidCapacity.value ? `${(props.status!.free_bytes! / 1e9).toFixed(1)} GB` : '--',
)
const formatBytes = (value: number | null) =>
  value === null || !Number.isFinite(value) ? '--' : `${(value / 1e9).toFixed(1)} GB`
</script>

<template>
  <ElPopover placement="bottom-end" trigger="click" :width="270">
    <template #reference>
      <button class="disk-status" :class="statusClass" type="button" aria-label="磁盘状态">
        <ElIcon :size="17" aria-hidden="true"><DataBoard /></ElIcon>
        <span>{{ hasValidCapacity ? '磁盘剩余' : '磁盘状态未知' }}</span>
        <strong v-if="hasValidCapacity">{{ freeLabel }}</strong>
      </button>
    </template>
    <div class="disk-details" aria-label="磁盘详细信息">
      <div><span>磁盘</span><strong>{{ props.status?.volume || '--' }}</strong></div>
      <div><span>状态</span><strong>{{ statusLabel }}</strong></div>
      <div><span>总容量</span><strong>{{ formatBytes(props.status?.total_bytes ?? null) }}</strong></div>
      <div><span>已使用</span><strong>{{ formatBytes(props.status?.used_bytes ?? null) }}</strong></div>
      <div><span>剩余空间</span><strong>{{ freeLabel }}</strong></div>
      <ElProgress v-if="hasValidCapacity" :percentage="percentage" :show-text="true" :stroke-width="7" />
      <p v-if="props.status?.status === 'critical'">磁盘剩余空间不足，证据图片保存可能失败。</p>
    </div>
  </ElPopover>
</template>

<style scoped>
.disk-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  padding: 7px 9px;
  border: 1px solid var(--line);
  border-radius: 9px;
  color: var(--el-text-color-secondary);
  background: var(--el-bg-color, #fff);
  box-shadow: var(--shadow);
  cursor: pointer;
  font: inherit;
  font-size: 12px;
}
.disk-status strong { color: var(--el-text-color-primary); font-variant-numeric: tabular-nums; white-space: nowrap; }
.disk-status-warning { border-color: var(--el-color-warning-light-5); color: var(--el-color-warning-dark-2); }
.disk-status-critical { border-color: var(--el-color-danger-light-5); color: var(--el-color-danger); }
.disk-status-unavailable { color: var(--el-text-color-placeholder); }
.disk-details { display: grid; gap: 8px; color: var(--el-text-color-secondary); font-size: 12px; }
.disk-details > div { display: flex; justify-content: space-between; gap: 12px; }
.disk-details strong { color: var(--el-text-color-primary); font-variant-numeric: tabular-nums; }
.disk-details p { margin: 2px 0 0; color: var(--el-color-danger); line-height: 1.4; }
</style>
