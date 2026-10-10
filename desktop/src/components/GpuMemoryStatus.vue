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

// 将有效显存数值格式为最多一位小数。
const usedGbLabel = computed(() =>
  hasValidMemory.value ? props.usedGb!.toFixed(1).replace(/\.0$/, '') : '--',
)
const totalGbLabel = computed(() =>
  hasValidMemory.value ? props.totalGb!.toFixed(1).replace(/\.0$/, '') : '--',
)
const memoryLabel = computed(() =>
  hasValidMemory.value ? `${usedGbLabel.value} / ${totalGbLabel.value} GB` : '--',
)
const percentageLabel = computed(() => (hasValidMemory.value ? `${percentage.value}%` : '--'))
const peakGbLabel = computed(() =>
  props.peakGb !== null && props.peakGb !== undefined && Number.isFinite(props.peakGb)
    ? `${props.peakGb.toFixed(1).replace(/\.0$/, '')} GB`
    : '--',
)
</script>

<template>
  <article class="gpu-memory-status" aria-label="GPU 显存状态">
    <div class="gpu-memory-icon" aria-hidden="true">
      <ElIcon :size="18"><Cpu /></ElIcon>
    </div>
    <div class="gpu-memory-content">
      <div class="gpu-memory-header">
        <span class="gpu-memory-title"
          >GPU 显存 <span v-if="demo" class="gpu-memory-demo">演示</span></span
        >
        <strong class="gpu-memory-value">{{ memoryLabel }}</strong>
      </div>
      <div class="gpu-memory-meter">
        <ElProgress
          v-if="hasValidMemory"
          class="gpu-memory-progress"
          :percentage="percentage"
          :stroke-width="6"
          :show-text="false"
          color="var(--el-color-primary)"
        />
        <span class="gpu-memory-percentage">{{ percentageLabel }}</span>
      </div>
      <div class="gpu-memory-divider" aria-hidden="true"></div>
      <div class="gpu-memory-peak">
        <span>本次监测峰值</span>
        <strong>{{ peakGbLabel }}</strong>
      </div>
    </div>
  </article>
</template>

<style scoped>
.gpu-memory-status {
  display: flex;
  flex: 0 1 240px;
  align-items: center;
  gap: 10px;
  min-width: 208px;
  max-width: 100%;
  padding: 8px 10px;
  overflow: hidden;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--el-bg-color, #fff);
  box-shadow: var(--shadow);
}
.gpu-memory-icon {
  display: grid;
  flex: none;
  width: 32px;
  height: 32px;
  place-items: center;
  border-radius: 9px;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}
.gpu-memory-content {
  min-width: 0;
  flex: 1;
}
.gpu-memory-header,
.gpu-memory-meter {
  display: flex;
  align-items: center;
  justify-content: space-between;
  min-width: 0;
}
.gpu-memory-header {
  gap: 8px;
  line-height: 1.3;
}
.gpu-memory-title {
  min-width: 0;
  overflow: hidden;
  color: var(--el-text-color-secondary);
  font-size: 11px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.gpu-memory-demo {
  display: inline-block;
  margin-left: 4px;
  padding: 1px 4px;
  border: 1px solid var(--el-color-primary-light-7);
  border-radius: 4px;
  color: var(--el-color-primary);
  font-size: 10px;
  line-height: 1.2;
}
.gpu-memory-value {
  flex: none;
  color: var(--el-text-color-primary);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  font-weight: 600;
  white-space: nowrap;
}
.gpu-memory-meter {
  gap: 8px;
  margin-top: 7px;
}
.gpu-memory-progress {
  min-width: 0;
  flex: 1;
}
.gpu-memory-progress :deep(.el-progress-bar__outer) {
  background: var(--el-color-primary-light-9);
}
.gpu-memory-percentage {
  flex: none;
  min-width: 30px;
  color: var(--el-color-primary-dark-2);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  text-align: right;
}
.gpu-memory-divider {
  height: 1px;
  margin: 7px 0 6px;
  background: var(--line);
}
.gpu-memory-peak {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  color: var(--el-text-color-secondary);
  font-size: 11px;
}
.gpu-memory-peak strong {
  color: var(--el-text-color-primary);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
@media (max-width: 680px) {
  .gpu-memory-status {
    flex-basis: 230px;
  }
}
</style>
