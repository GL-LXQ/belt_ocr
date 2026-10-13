<script setup lang="ts">
import { computed } from 'vue'
import { Cpu } from '@element-plus/icons-vue'

interface Props {
  usedGb?: number | null
  totalGb?: number | null
  peakGb?: number | null
  demo?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  usedGb: null,
  totalGb: null,
  peakGb: null,
  demo: false,
})

// 只有有限的非负数值和正容量才显示显存进度。
const hasValidMemory = computed(() => {
  const usedGb = props.usedGb
  const totalGb = props.totalGb
  return (
    usedGb !== null &&
    totalGb !== null &&
    Number.isFinite(usedGb) &&
    Number.isFinite(totalGb) &&
    usedGb >= 0 &&
    totalGb > 0
  )
})

// 按显存比例取整，并将结果限制在进度条范围内。
const percentage = computed(() => {
  if (!hasValidMemory.value) return 0
  const rawPercentage = (props.usedGb! / props.totalGb!) * 100
  return Math.min(100, Math.max(0, Math.round(rawPercentage)))
})

const usedGbLabel = computed(() =>
  hasValidMemory.value ? props.usedGb!.toFixed(1).replace(/\.0$/, '') : '--',
)
const totalGbLabel = computed(() =>
  hasValidMemory.value ? props.totalGb!.toFixed(1).replace(/\.0$/, '') : '--',
)
const memoryLabel = computed(() =>
  hasValidMemory.value ? `${usedGbLabel.value} / ${totalGbLabel.value} GB` : '--',
)
const peakGbLabel = computed(() =>
  props.peakGb !== null && props.peakGb !== undefined && Number.isFinite(props.peakGb)
    ? `${props.peakGb.toFixed(1).replace(/\.0$/, '')} GB`
    : '--',
)
</script>

<template>
  <ElPopover placement="bottom-end" trigger="hover" :width="250">
    <template #reference>
      <button class="gpu-memory-status" type="button" aria-label="GPU 显存状态">
        <ElIcon :size="16" aria-hidden="true"><Cpu /></ElIcon>
        <span class="status-name">GPU 显存</span>
        <strong class="status-value">{{ memoryLabel }}</strong>
        <ElProgress
          class="status-bar"
          :percentage="percentage"
          :stroke-width="4"
          :show-text="false"
          color="var(--el-color-primary)"
        />
        <span class="status-percent">{{ hasValidMemory ? `${percentage}%` : '--' }}</span>
        <span v-if="demo" class="gpu-memory-demo">演示</span>
      </button>
    </template>
    <div class="gpu-memory-details" aria-label="GPU 显存详细信息">
      <div><span>显存使用量</span><strong>{{ usedGbLabel }} GB</strong></div>
      <div><span>显存总容量</span><strong>{{ totalGbLabel }} GB</strong></div>
      <div><span>使用比例</span><strong>{{ hasValidMemory ? `${percentage}%` : '--' }}</strong></div>
      <ElProgress
        v-if="hasValidMemory"
        :percentage="percentage"
        :stroke-width="7"
        :show-text="true"
        color="var(--el-color-primary)"
      />
      <div><span>本次监测峰值</span><strong>{{ peakGbLabel }}</strong></div>
    </div>
  </ElPopover>
</template>

<style scoped>
.gpu-memory-status {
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
.gpu-memory-demo {
  padding: 1px 4px;
  border: 1px solid var(--el-color-primary-light-7);
  border-radius: 4px;
  color: var(--el-color-primary);
  font-size: 10px;
  line-height: 1.2;
}
.gpu-memory-details { display: grid; gap: 8px; color: var(--el-text-color-secondary); font-size: 12px; }
.gpu-memory-details > div { display: flex; justify-content: space-between; gap: 12px; }
.gpu-memory-details strong { color: var(--el-text-color-primary); font-variant-numeric: tabular-nums; }
</style>
