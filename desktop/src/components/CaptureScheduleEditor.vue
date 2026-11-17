<script setup lang="ts">
import { computed } from 'vue'
import type { CaptureScheduleDraft } from '../lib/types'

const steps = defineModel<CaptureScheduleDraft[]>({ required: true })
const props = defineProps<{
  disabled: boolean
  captureTimeoutMs: number | null
  errorField: string
}>()
const hasUnreachableSteps = computed(() => {
  const timeoutMs = props.captureTimeoutMs
  return (
    timeoutMs !== null &&
    steps.value.some((step) => step.after_ms !== '' && step.after_ms >= timeoutMs)
  )
})

/** 添加待填写档位，第一档从零开始。 */
function addScheduleStep() {
  steps.value = [...steps.value, { after_ms: steps.value.length ? '' : 0, fps: '' }]
}
</script>

<template>
  <div class="schedule-editor">
    <table class="schedule-table" aria-label="分段拍摄时间表">
      <thead>
        <tr>
          <th class="schedule-order" aria-label="档位"></th>
          <th>生效时间（ms）</th>
          <th>帧率（FPS）</th>
          <th aria-label="操作"></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(step, index) in steps" :key="index">
          <td class="schedule-order">{{ index + 1 }}</td>
          <td>
            <input
              :id="`machine-schedule.${index}.after_ms`"
              v-model.number="step.after_ms"
              type="number"
              required
              min="0"
              step="1"
              :disabled="disabled"
              :aria-label="`第${index + 1}档生效时间（毫秒）`"
              :aria-invalid="errorField === `schedule.${index}.after_ms`"
            />
          </td>
          <td>
            <input
              :id="`machine-schedule.${index}.fps`"
              v-model.number="step.fps"
              type="number"
              required
              min="0"
              step="any"
              :disabled="disabled"
              :aria-label="`第${index + 1}档帧率`"
              :aria-invalid="errorField === `schedule.${index}.fps`"
            />
          </td>
          <td>
            <ElButton
              text
              type="danger"
              :disabled="disabled"
              :aria-label="`移除第${index + 1}档`"
              @click="steps = steps.filter((_, stepIndex) => stepIndex !== index)"
              >移除</ElButton
            >
          </td>
        </tr>
      </tbody>
    </table>
    <ElAlert
      v-if="hasUnreachableSteps"
      type="warning"
      :closable="false"
      :title="`部分档位达到或超过 ${captureTimeoutMs} ms 采集时限，不会执行。`"
    />
    <ElButton id="machine-schedule" :disabled="disabled" @click="addScheduleStep"
      >添加档位</ElButton
    >
  </div>
</template>

<style scoped>
.schedule-editor {
  display: grid;
  gap: 12px;
  justify-items: start;
}
.schedule-table {
  width: 100%;
  border-collapse: collapse;
  text-align: left;
}
.schedule-table th,
.schedule-table td {
  padding: 8px;
}
.schedule-order {
  width: 28px;
  color: var(--text-secondary);
  text-align: center;
}
.schedule-table input {
  width: 100%;
  min-width: 80px;
  padding: 8px 10px;
  box-sizing: border-box;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  background: var(--el-fill-color-blank);
  color: var(--el-text-color-primary);
  font: inherit;
}
.schedule-table input[aria-invalid='true'] {
  border-color: var(--el-color-danger);
}
</style>
