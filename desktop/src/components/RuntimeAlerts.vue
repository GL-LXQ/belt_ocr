<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { runtime } from '../composables/useRuntime'
import AppDialog from './AppDialog.vue'

const router = useRouter()
const warningRun = ref<string | null>(null)
const machineWarnings = ref<
  Record<
    string,
    {
      version: number
      machineName: string
      acknowledged: boolean
      suppressed: boolean
    }
  >
>({})
const systemFailure = ref<{
  run: string | null
  failure: string
  reason: string
  cleanupFailed: boolean
  stopping: boolean
  acknowledged: boolean
} | null>(null)
const dialogOpen = ref(false)

// 根据运行快照更新系统故障和机器未采集提醒。
watch(
  runtime,
  (snapshot) => {
    if (!snapshot) return
    // 开始新一轮监测时清除上轮机器提醒。
    if (snapshot.started_at !== warningRun.value) {
      warningRun.value = snapshot.started_at
      machineWarnings.value = {}
      if (!systemFailure.value) dialogOpen.value = false
    }

    // 后续运行真正启动后移除此前系统故障。
    if (
      systemFailure.value &&
      snapshot.status === 'running' &&
      !snapshot.failure &&
      systemFailure.value.run !== snapshot.started_at
    ) {
      systemFailure.value = null
      dialogOpen.value = false
    }

    // 首个系统故障打开唯一弹窗，清理变化只更新同一事件。
    if (snapshot.failure) {
      const previousFailure = systemFailure.value
      const newFailure =
        !previousFailure ||
        previousFailure.run !== snapshot.started_at ||
        previousFailure.failure !== snapshot.failure
      systemFailure.value = {
        run: snapshot.started_at,
        failure: snapshot.failure,
        reason: snapshot.failure_summary || snapshot.failure,
        cleanupFailed: snapshot.cleanup_failed,
        stopping: snapshot.status === 'stopping',
        acknowledged: newFailure ? false : previousFailure.acknowledged,
      }
      if (newFailure) dialogOpen.value = true
      for (const warning of Object.values(machineWarnings.value)) warning.suppressed = true
    }

    // 按版本保存新的机器提醒；系统故障期间不再弹出机器提醒。
    for (const machine of snapshot.machines) {
      if (!machine.warning || machine.warning_version <= 0) continue
      const previousWarning = machineWarnings.value[machine.id]
      if (previousWarning && machine.warning_version <= previousWarning.version) continue
      machineWarnings.value[machine.id] = {
        version: machine.warning_version,
        machineName: machine.machine_name,
        acknowledged: false,
        suppressed: Boolean(systemFailure.value),
      }
      if (!systemFailure.value) dialogOpen.value = true
    }
  },
  { immediate: true },
)

const pendingWarnings = computed(() =>
  Object.values(machineWarnings.value).filter(
    (warning) => !warning.acknowledged && !warning.suppressed,
  ),
)
const hasAlerts = computed(
  () => Boolean(systemFailure.value) || Object.keys(machineWarnings.value).length > 0,
)
const acknowledged = computed(() =>
  systemFailure.value ? systemFailure.value.acknowledged : !pendingWarnings.value.length,
)
const alertMessage = computed(() => {
  const failure = systemFailure.value
  if (failure) {
    if (failure.cleanupFailed)
      return `${failure.reason}且资源释放失败，暂不可重启，请暂停换带并查看异常。`
    return failure.stopping
      ? `${failure.reason}，请暂停换带，待资源释放完成后重新启动监测。`
      : `${failure.reason}，请暂停换带，排查后重新启动监测。`
  }
  if (!pendingWarnings.value.length) return '本次监测有未采集记录'
  const machineNames = pendingWarnings.value.map((warning) => warning.machineName).join('、')
  return `${machineNames}后台处理未完成，本次未采集，请暂停换带，待处理完成后按现场停止、启动按钮重测这根皮带。`
})

/**
 * 确认当前提示并关闭告警弹窗。
 * Args:
 *   无外部参数。
 * Returns:
 *   undefined // 仅更新提示确认状态，告警条保留
 */
function acknowledgeAlerts() {
  if (systemFailure.value) {
    systemFailure.value.acknowledged = true
  } else {
    for (const warning of pendingWarnings.value) warning.acknowledged = true
  }
  dialogOpen.value = false
}

/**
 * 确认提示并进入现有异常列表。
 * Args:
 *   无外部参数。
 * Returns:
 *   undefined // 异常页导航已发起，不发送设备命令
 */
function viewAbnormalRecords() {
  acknowledgeAlerts()
  void router.push('/abnormal')
}
</script>

<template>
  <div
    v-if="hasAlerts"
    class="notice runtime-alert"
    :class="systemFailure ? 'error' : 'warning'"
    :role="systemFailure ? 'alert' : 'status'"
  >
    <span>{{ alertMessage }}</span>
    <div class="inline-actions">
      <button class="button secondary small" @click="viewAbnormalRecords">查看异常</button>
      <button v-if="!acknowledged" class="button secondary small" @click="acknowledgeAlerts">
        知道了
      </button>
    </div>
  </div>
  <AppDialog
    :open="dialogOpen"
    :immediate="Boolean(systemFailure)"
    :title="systemFailure ? '监测故障' : '检测提醒'"
    :description="alertMessage"
    @update:open="!$event && acknowledgeAlerts()"
  >
    <div class="dialog-actions">
      <button class="button secondary" @click="viewAbnormalRecords">查看异常</button>
      <button class="button primary" @click="acknowledgeAlerts">知道了</button>
    </div>
  </AppDialog>
</template>

<style scoped>
.runtime-alert {
  flex: none;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
}
.runtime-alert.warning {
  animation: fade-in var(--motion-state) var(--motion-ease);
}
</style>
