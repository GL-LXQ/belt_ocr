<script setup lang="ts">
import { computed } from 'vue'
import { Monitor } from '@element-plus/icons-vue'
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
// 进度条颜色跟随现有磁盘状态，缺失数据时留空灰色条。
const barColor = computed(() => {
  if (!hasValidCapacity.value) return 'var(--el-fill-color)'
  return {
    normal: 'var(--el-color-success)',
    warning: 'var(--el-color-warning)',
    critical: 'var(--el-color-danger)',
    unavailable: 'var(--el-fill-color)',
  }[props.status!.status]
})
const formatBytes = (value: number | null) =>
  value === null || !Number.isFinite(value) ? '--' : `${(value / 1e9).toFixed(1)} GB`
</script>

<template>
  <ElPopover placement="bottom-end" trigger="hover" :width="270">
    <template #reference>
      <button class="disk-status" :class="statusClass" type="button" aria-label="磁盘状态">
        <ElIcon :size="16" aria-hidden="true"><Monitor /></ElIcon>
        <span class="status-name">磁盘</span>
        <span class="status-name">剩余</span>
        <strong class="status-value">{{ freeLabel }}</strong>
        <ElProgress
          class="status-bar"
          :percentage="percentage"
          :stroke-width="4"
          :show-text="false"
          :color="barColor"
        />
        <span class="status-percent">{{ hasValidCapacity ? `${percentage}%` : '--' }}</span>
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
  flex: 0 1 auto;
  align-items: center;
  gap: 7px;
  min-width: 0;
  padding: 0;
  border: 0;
  color: var(--el-text-color-secondary);
  background: transparent;
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  white-space: nowrap;
}
.disk-status-warning .status-percent { color: var(--el-color-warning); }
.disk-status-critical .status-percent { color: var(--el-color-danger); }
.disk-details { display: grid; gap: 8px; color: var(--el-text-color-secondary); font-size: 12px; }
.disk-details > div { display: flex; justify-content: space-between; gap: 12px; }
.disk-details strong { color: var(--el-text-color-primary); font-variant-numeric: tabular-nums; }
.disk-details p { margin: 2px 0 0; color: var(--el-color-danger); line-height: 1.4; }
</style>
