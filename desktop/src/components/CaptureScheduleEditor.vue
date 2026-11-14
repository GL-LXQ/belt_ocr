<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, errorText } from '../lib/api'
import type { Configuration, Machine } from '../lib/types'
import { useRequest } from '../composables/useRequest'

interface ScheduleStep {
  after_ms: number
  fps: number
}
interface ScheduleDraft {
  after_ms: number | ''
  fps: number | ''
}
const props = defineProps<{ machine: Machine }>()
const emit = defineEmits<{ close: []; saved: [message: string] }>()
const scheduleRequest = useRequest<{ schedule: ScheduleStep[]; captureTimeoutMs: number }>()
const draftSteps = ref<ScheduleDraft[]>([])
const saving = ref(false)
const saveError = ref('')
const captureTimeoutMs = ref(0)
const hasUnreachableSteps = computed(() =>
  draftSteps.value.some((step) => step.after_ms !== '' && step.after_ms >= captureTimeoutMs.value),
)

/** 读取本机时间表和采集安全时限。 */
async function loadSchedule() {
  const loadedSchedule = await scheduleRequest.run(async (signal) => {
    const [schedule, configuration] = await Promise.all([
      api<{ schedule: ScheduleStep[] }>(`/machines/${props.machine.id}/frame-rate-schedule`, {
        signal,
      }),
      api<{ settings: Configuration }>('/configuration', { signal }),
    ])
    return {
      schedule: schedule.schedule,
      captureTimeoutMs: Number(configuration.settings.capture_timeout_ms),
    }
  })

  // 将读取结果填入编辑表格。
  if (loadedSchedule) {
    draftSteps.value = loadedSchedule.schedule.map((step) => ({
      after_ms: step.after_ms,
      fps: step.fps,
    }))
    captureTimeoutMs.value = loadedSchedule.captureTimeoutMs
  }
}

/** 添加待填写档位，第一档从零开始。 */
function addScheduleStep() {
  draftSteps.value.push({
    after_ms: draftSteps.value.length ? '' : 0,
    fps: '',
  })
  saveError.value = ''
}

/** 保存整张时间表，失败时保留输入。 */
async function saveSchedule() {
  if (saving.value) return
  saving.value = true
  saveError.value = ''
  try {
    await api(`/machines/${props.machine.id}/frame-rate-schedule`, {
      method: 'PUT',
      body: JSON.stringify({ schedule: draftSteps.value }),
    })
    emit('saved', `${props.machine.machine_name}的拍摄时间表已保存。`)
    emit('close')
  } catch (failure) {
    saveError.value = errorText(failure)
  } finally {
    saving.value = false
  }
}

onMounted(loadSchedule)
</script>

<template>
  <ElDialog
    :model-value="true"
    :title="`${machine.machine_name} · 拍摄时间表`"
    width="560"
    append-to-body
    align-center
    :show-close="!saving"
    :close-on-click-modal="!saving"
    :close-on-press-escape="!saving"
    @update:model-value="!saving && $emit('close')"
  >
    <p v-if="scheduleRequest.loading.value" role="status">正在读取时间表…</p>
    <ElAlert
      v-if="scheduleRequest.error.value"
      type="error"
      :closable="false"
      :title="scheduleRequest.error.value"
    />
    <form
      v-if="scheduleRequest.data.value"
      class="schedule-form"
      :aria-busy="saving"
      @submit.prevent="saveSchedule"
    >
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
          <tr v-for="(step, index) in draftSteps" :key="index">
            <td class="schedule-order">{{ index + 1 }}</td>
            <td>
              <input
                v-model.number="step.after_ms"
                type="number"
                required
                min="0"
                step="1"
                :disabled="saving"
                :aria-label="`第${index + 1}档生效时间（毫秒）`"
              />
            </td>
            <td>
              <input
                v-model.number="step.fps"
                type="number"
                required
                min="0"
                step="any"
                :disabled="saving"
                :aria-label="`第${index + 1}档帧率`"
              />
            </td>
            <td>
              <ElButton text type="danger" :disabled="saving" @click="draftSteps.splice(index, 1)"
                >移除</ElButton
              >
            </td>
          </tr>
        </tbody>
      </table>
      <ElAlert
        v-if="hasUnreachableSteps && draftSteps.length"
        type="warning"
        :closable="false"
        :title="`部分档位达到或超过 ${captureTimeoutMs} ms 采集时限，不会执行。`"
      />
      <ElAlert v-if="saveError" role="alert" type="error" :closable="false" :title="saveError" />
      <div class="schedule-footer">
        <ElButton :disabled="saving" @click="addScheduleStep">添加档位</ElButton>
        <div class="schedule-actions">
          <ElButton :disabled="saving" @click="$emit('close')">取消</ElButton>
          <ElButton type="primary" native-type="submit" :loading="saving">保存，下轮生效</ElButton>
        </div>
      </div>
    </form>
  </ElDialog>
</template>

<style scoped>
.schedule-form {
  display: grid;
  gap: 16px;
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
.schedule-footer,
.schedule-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.schedule-footer {
  justify-content: space-between;
}
.schedule-actions {
  justify-content: flex-end;
}
</style>
