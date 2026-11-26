<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { VideoPlay, VideoPause, RefreshRight } from '@element-plus/icons-vue'
import MachineMonitorCard from '../components/MachineMonitorCard.vue'
import type { FrequencyWavePoint } from '../components/FrequencyInstrumentCanvas.vue'
import StatePanel from '../components/StatePanel.vue'
import { api } from '../lib/api'
import { reviewStatus } from '../lib/format'
import { computeCycleDurationSec } from '../lib/ocrSlots'
import type { CycleRecord, RecordPage, RuntimeMachine, Snapshot } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import { getCurrentOrLatestCycle, animationState } from '../lib/runtimeView'
import {
  runtime,
  connection,
  runtimeError,
  monitoringRequestPending,
  archiveRequestPending,
  startArchive,
  controlMonitoring,
  lastUpdate,
  applySnapshot,
} from '../composables/useRuntime'

const router = useRouter()
const stopDialog = ref(false)
const archiveDialog = ref(false)
const archiving = computed(() => Boolean(runtime.value?.archiving || archiveRequestPending.value))
const monitoringAction = ref<'start' | 'stop' | null>(null)
const summaryRequest = useRequest<{ recognition_count: number; pending_review_count: number }>()
const summary = summaryRequest.data
const snapshotRequest = useRequest<Snapshot>()
const wavePointsByMachine = ref<Record<string, FrequencyWavePoint[]>>({})
const latestRecordByMachine = ref<Record<string, CycleRecord | undefined>>({})

let historyController: AbortController | null = null
let historyGeneration = 0
let activated = false

const machines = computed(() => runtime.value?.machines ?? [])
const enabledMachines = computed(() => machines.value.filter((machine) => machine.enabled))
const enabledCount = computed(() => enabledMachines.value.length)
const pendingReviewCount = computed(() => summary.value?.pending_review_count ?? 0)
const connectedCameraCount = computed(
  () => enabledMachines.value.filter((machine) => machine.camera_state === '相机已连接').length,
)
const faultCount = computed(
  () => enabledMachines.value.filter((machine) => hasMachineFailure(machine)).length,
)
const transition = computed(
  () =>
    monitoringRequestPending.value ||
    runtime.value?.status === 'starting' ||
    runtime.value?.status === 'stopping',
)
const starting = computed(
  () => monitoringAction.value === 'start' || runtime.value?.status === 'starting',
)
const stopping = computed(
  () => monitoringAction.value === 'stop' || runtime.value?.status === 'stopping',
)

// 提取启用机器与已提交周期标识，用于触发单机最近 18 次频率波形同步。
const enabledMachineIdsKey = computed(() => enabledMachines.value.map((machine) => machine.id).join(','))
const committedCycleIdsKey = computed(() =>
  (runtime.value?.cycles ?? [])
    .filter((runtimeCycle) => runtimeCycle.state === 'COMMITTED')
    .map((runtimeCycle) => runtimeCycle.cycle_id)
    .join(','),
)

/**
 * 立即发送监测指令，并在请求结束前保留对应的操作提示。
 * Args:
 *   action: start 启动监测，stop 停止监测。
 *   skipArchive: 仅本次跳过归档提示。
 * Returns:
 *   Promise<void> // 请求已结束，实际监测状态仍由运行快照决定
 */
async function requestMonitoring(action: 'start' | 'stop', skipArchive = false) {
  if (transition.value || connection.value !== 'connected') return
  archiveDialog.value = false
  monitoringAction.value = action
  try {
    await controlMonitoring(action, skipArchive, () => {
      archiveDialog.value = true
    })
  } finally {
    monitoringAction.value = null
  }
}

/** 进入系统配置的归档区域，直接提交本次归档。 */
async function openArchive() {
  archiveDialog.value = false
  const failure = await router.push({ path: '/configuration', hash: '#archive' })
  if (!failure) await startArchive()
}

/**
 * 查找机器当前或最近的周期结果。
 * Args:
 *   machine: 当前机器快照。
 * Returns:
 *   RuntimeCycle | undefined
 */
function getDisplayedCycle(machine: RuntimeMachine) {
  return getCurrentOrLatestCycle(runtime.value, machine)
}

/**
 * 判断机器是否处于相机连接失败或存在故障原因状态。
 * Args:
 *   machine: 当前机器快照。
 * Returns:
 *   boolean
 */
function hasMachineFailure(machine: RuntimeMachine) {
  return Boolean(machine.failure_reason) || machine.camera_state === '连接失败'
}

/**
 * 读取当前活动周期对应的本地动画开关。
 * Args:
 *   machine: 当前机器快照。
 * Returns:
 *   { extended: boolean; capturing: boolean; frequencyListening: boolean }
 */
function motionFor(machine: RuntimeMachine) {
  return animationState(runtime.value, machine)
}

/**
 * 将周期记录转换为单机频率波形柱幕点位（按时间从旧到新排列）。
 * Args:
 *   records: 接口返回的最新在前周期记录数组。
 * Returns:
 *   FrequencyWavePoint[]
 */
function mapRecordsToWavePoints(records: CycleRecord[]): FrequencyWavePoint[] {
  const ordered = [...records].reverse()
  return ordered.map((record, index) => {
    const suffix = record.cycle_id ? record.cycle_id.slice(-4) : String(index + 1)
    return {
      cycleId: record.cycle_id || `cycle-${index + 1}`,
      label: `#${suffix}`,
      hz: record.final_frequency_hz,
      durationSec: computeCycleDurationSec(record.start_time, record.finish_time),
      needsReview: reviewStatus(record) === 'pending',
    }
  })
}

/**
 * 并行拉取所有启用机器最近 18 条周期记录，更新频率柱幕和最近入库记录。
 * Args: 无。
 * Returns: Promise<void>
 */
async function refreshMachineHistories() {
  const targets = enabledMachines.value
  historyController?.abort()
  const current = ++historyGeneration

  if (!targets.length) {
    wavePointsByMachine.value = {}
    latestRecordByMachine.value = {}
    return
  }

  const controller = new AbortController()
  historyController = controller

  const results = await Promise.allSettled(
    targets.map(async (machine) => {
      const query = new URLSearchParams({
        machine_id: machine.id,
        page: '1',
        page_size: '18',
      })
      const page = await api<RecordPage>(`/records?${query.toString()}`, {
        signal: controller.signal,
      })
      return { machineId: machine.id, records: page?.records ?? [] }
    }),
  )

  if (controller.signal.aborted || current !== historyGeneration) return

  const nextWaveMap: Record<string, FrequencyWavePoint[]> = {}
  const nextLatestMap: Record<string, CycleRecord | undefined> = {}

  for (const [index, outcome] of results.entries()) {
    const machineId = targets[index]!.id
    if (outcome.status === 'fulfilled') {
      nextWaveMap[machineId] = mapRecordsToWavePoints(outcome.value.records)
      nextLatestMap[machineId] = outcome.value.records[0]
    } else {
      nextWaveMap[machineId] = wavePointsByMachine.value[machineId] ?? []
      nextLatestMap[machineId] = latestRecordByMachine.value[machineId]
    }
  }

  wavePointsByMachine.value = nextWaveMap
  latestRecordByMachine.value = nextLatestMap
}

/**
 * 读取今日统计并取消过期结果。
 * Args: 无。
 * Returns: Promise<void>
 */
async function refreshSummary() {
  await summaryRequest.run((signal) => api('/records/summary', { signal }))
}

/**
 * 刷新机器快照、今日统计与各机台近期频率波形，保留较新的实时快照。
 * Args: 无。
 * Returns: Promise<void>
 */
async function refreshOverview() {
  const summaryRefresh = refreshSummary()
  const historyRefresh = refreshMachineHistories()
  const snapshot = await snapshotRequest.run((signal) => api<Snapshot>('/state', { signal }))
  if (snapshot) applySnapshot(snapshot)
  await Promise.allSettled([summaryRefresh, historyRefresh])
}

/**
 * 跳转到指定机器的异常事件列表。
 * Args:
 *   machineId: 目标机器编号。
 * Returns: void
 */
function openAbnormalForMachine(machineId: string) {
  void router.push({ path: '/abnormal', query: { machine_id: machineId } })
}

/**
 * 跳转到历史记录待复核列表。
 * Args: 无。
 * Returns: void
 */
function openReviewHistory() {
  void router.push({ path: '/history', query: { review_status: 'pending' } })
}

// 连接更换时取消手动快照和历史频率读取，避免旧服务结果覆盖重连状态。
watch(
  connection,
  (state) => {
    if (state !== 'connected') {
      snapshotRequest.cancel()
      historyGeneration++
      historyController?.abort()
      historyController = null
    }
  },
  { flush: 'sync' },
)

// 已提交周期列表变化时刷新今日统计与最近 18 次频率记录。
watch(committedCycleIdsKey, () => {
  void refreshSummary()
  void refreshMachineHistories()
})

// 启用机器集合变化时同步最近 18 次频率记录。
watch(enabledMachineIdsKey, () => {
  void refreshMachineHistories()
})

onActivated(() => {
  if (activated) {
    void refreshSummary()
    void refreshMachineHistories()
  }
  activated = true
})

onMounted(() => {
  void refreshSummary()
  void refreshMachineHistories()
})

onBeforeUnmount(() => {
  historyGeneration++
  historyController?.abort()
  historyController = null
})
</script>

<template>
  <section class="realtime-layout" aria-label="实时监测工作区">
    <ElAlert
      v-if="runtimeError || snapshotRequest.error.value || summaryRequest.error.value"
      type="error"
      :closable="false"
      show-icon
      role="alert"
    >
      <span>{{
        runtimeError || snapshotRequest.error.value || summaryRequest.error.value
      }}</span>
    </ElAlert>
    <ElAlert
      v-if="connection !== 'connected'"
      type="warning"
      :closable="false"
      show-icon
      role="status"
    >
      实时连接中断，当前为最后一次同步状态。重新连接后将自动读取完整快照。
    </ElAlert>
    <!-- 持续显示已确认的 IO 断线提示。 -->
    <ElAlert
      v-if="runtime?.io_status === 'disconnected'"
      type="error"
      :closable="false"
      show-icon
      role="alert"
    >
      <span>IO 通信中断，正在重连</span>
    </ElAlert>

    <!-- 极简雾灰控制微条：左侧今日计数、待复核与设备概要，右侧同步时间与监测启停。 -->
    <div class="realtime-toolbar" aria-label="实时监测控制栏">
      <div class="toolbar-metrics">
        <span class="toolbar-stat" data-testid="today-count">
          今日 <strong class="tnum">{{ summary?.recognition_count ?? '—' }}</strong>
        </span>
        <button
          v-if="pendingReviewCount > 0"
          type="button"
          class="toolbar-review-pill"
          data-testid="pending-review-btn"
          @click="openReviewHistory"
        >
          <span>待复核</span>
          <strong class="tnum">{{ pendingReviewCount }}</strong>
          <span aria-hidden="true">›</span>
        </button>
        <RouterLink
          v-else
          to="/history"
          class="toolbar-stat toolbar-link"
          data-testid="pending-review-muted"
        >
          待复核 <strong class="tnum">{{ summary ? 0 : '—' }}</strong>
        </RouterLink>
        <span class="toolbar-sep" aria-hidden="true" />
        <span class="toolbar-stat" data-testid="device-count">
          启用 <strong class="tnum">{{ enabledCount }}</strong> · 相机
          <strong class="tnum">{{ connectedCameraCount }}</strong>
        </span>
        <span v-if="faultCount > 0" class="toolbar-fault-pill" data-testid="fault-count">
          故障 <strong class="tnum">{{ faultCount }}</strong>
        </span>
        <span v-if="runtime?.io_status === 'connected'" class="toolbar-io-ok">
          <span class="io-dot" aria-hidden="true" />IO 正常
        </span>
      </div>

      <div class="toolbar-actions">
        <span class="live-caption">
          <span class="status-dot" :class="{ online: connection === 'connected' }" />
          {{
            lastUpdate
              ? `更新于 ${lastUpdate.toLocaleTimeString('zh-CN', { hour12: false })}`
              : '等待同步'
          }}
        </span>
        <div class="inline-actions">
          <ElButton
            size="small"
            :loading="snapshotRequest.loading.value || summaryRequest.loading.value"
            :aria-busy="snapshotRequest.loading.value || summaryRequest.loading.value"
            :disabled="
              snapshotRequest.loading.value ||
              summaryRequest.loading.value ||
              connection !== 'connected'
            "
            @click="refreshOverview"
          >
            <ElIcon :size="14"><RefreshRight /></ElIcon>刷新
          </ElButton>
          <ElButton
            size="small"
            :loading="stopping"
            :aria-busy="stopping"
            :disabled="!runtime?.running || transition || connection !== 'connected'"
            @click="stopDialog = true"
          >
            <ElIcon :size="14"><VideoPause /></ElIcon>{{ stopping ? '正在停止' : '停止监测' }}
          </ElButton>
          <ElButton
            type="primary"
            size="small"
            :loading="starting"
            :aria-busy="starting"
            :disabled="runtime?.running || archiving || transition || connection !== 'connected'"
            @click="requestMonitoring('start')"
          >
            <ElIcon :size="14"><VideoPlay /></ElIcon
            >{{ archiving ? '正在归档，请稍候' : starting ? '正在启动' : '启动监测' }}
          </ElButton>
        </div>
      </div>
    </div>

    <!-- 全宽 3 列雾灰光学监测卡片主区域，全屏单排铺满不溢出。 -->
    <div class="machine-scroll" role="region" aria-label="启用机器实时卡片" tabindex="0">
      <div v-if="!machines.length" class="realtime-empty-wrap">
        <StatePanel
          empty
          title="尚未配置机器"
          description="添加机器与设备序列号后，即可开始现场监测。"
        />
      </div>
      <div v-else-if="!enabledMachines.length" class="realtime-empty-wrap">
        <StatePanel empty title="暂无启用机器" description="请到机器管理启用需要监测的机器。" />
        <RouterLink class="realtime-empty-link" to="/machines">前往机器管理</RouterLink>
      </div>
      <div
        v-else
        class="realtime-pod-grid"
        :class="{ 'single-row': enabledMachines.length <= 3 }"
      >
        <MachineMonitorCard
          v-for="(machine, index) in enabledMachines"
          :key="machine.id"
          :machine="machine"
          :index-label="String(index + 1).padStart(2, '0')"
          :cycle="getDisplayedCycle(machine)"
          :latest-record="latestRecordByMachine[machine.id]"
          :wave-points="wavePointsByMachine[machine.id] ?? []"
          :monitoring-running="Boolean(runtime?.running) && connection === 'connected'"
          :capturing="motionFor(machine).capturing && connection === 'connected'"
          :frequency-listening="motionFor(machine).frequencyListening && connection === 'connected'"
          @view-abnormal="openAbnormalForMachine"
          @open-review="openReviewHistory"
        />
      </div>
    </div>

    <ElDialog
      v-model="archiveDialog"
      title="检测到待归档的整月记录"
      append-to-body
      destroy-on-close
      align-center
    >
      <p class="dialog-description">存在待归档的历史整月数据。归档完成后可自行启动监测。</p>
      <div class="dialog-actions">
        <ElButton :disabled="archiving" @click="requestMonitoring('start', true)">跳过</ElButton>
        <ElButton type="primary" :disabled="archiving" @click="openArchive">立即归档</ElButton>
      </div>
    </ElDialog>
    <ElDialog
      append-to-body
      destroy-on-close
      align-center
      :model-value="stopDialog"
      title="停止现场监测？"
      @update:model-value="stopDialog = $event"
    >
      <p class="dialog-description">
        系统将先完成周期收尾并释放相机、频率仪与 IO 连接。请等待停止状态确认。
      </p>
      <div class="dialog-actions">
        <ElButton @click="stopDialog = false">继续监测</ElButton>
        <ElButton
          type="danger"
          @click="
            () => {
              stopDialog = false
              requestMonitoring('stop')
            }
          "
        >
          停止监测
        </ElButton>
      </div>
    </ElDialog>
  </section>
</template>

<style scoped>
/* 雾灰实验室实时工作区：极简控制条下方全部高度交给 3 列光学监测卡片。 */
.realtime-layout {
  display: flex;
  flex-direction: column;
  gap: 10px;
  flex: 1;
  min-height: 0;
}

.realtime-layout > .el-alert {
  margin: 0;
  flex: none;
  border-radius: 10px;
}

.tnum {
  font-family: 'JetBrains Mono', 'SFMono-Regular', Consolas, monospace;
  font-variant-numeric: tabular-nums;
}

/* 极简单行控制微条（无大卡片占位，融入雾灰画布）。 */
.realtime-toolbar {
  flex: none;
  min-height: 34px;
  padding: 0 2px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  flex-wrap: wrap;
}

.toolbar-metrics,
.toolbar-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.toolbar-stat {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12.5px;
  color: #556780;
  white-space: nowrap;
}

.toolbar-stat strong {
  color: #1b283b;
  font-weight: 650;
}

.toolbar-link:hover {
  color: #2f63be;
}

.toolbar-sep {
  width: 1px;
  height: 13px;
  background: #c7d3e3;
}

.toolbar-review-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 9px;
  border-radius: 6px;
  border: 1px solid #efd3a1;
  background: #fdf5e7;
  color: #a66910;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition:
    background-color 140ms ease,
    border-color 140ms ease;
}

.toolbar-review-pill:hover {
  background: #f9e9cc;
  border-color: #dfae58;
}

.toolbar-fault-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid #f0b8bd;
  background: #fdf0f1;
  color: #b93841;
  font-size: 12px;
  font-weight: 600;
}

.toolbar-io-ok {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: #248a68;
  font-weight: 500;
}

.io-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #249c74;
}

.toolbar-actions .inline-actions {
  gap: 8px;
  flex-wrap: wrap;
}

.live-caption {
  font-size: 11.5px;
  color: #62748d;
}

.machine-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding: 2px 2px 4px;
  scrollbar-width: thin;
  scrollbar-color: rgb(45 68 102 / 22%) transparent;
}

/* 3 列卡片网格：1~3 台单排铺满全屏剩余高度且不溢出；4 台以上自动换行滚动。 */
.realtime-pod-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  grid-auto-rows: clamp(500px, 64dvh, 640px);
  gap: 14px;
  align-items: stretch;
}

.realtime-pod-grid.single-row {
  height: 100%;
  max-height: 820px;
  grid-template-rows: minmax(0, 1fr);
  grid-auto-rows: auto;
}

.realtime-empty-wrap {
  height: 100%;
  min-height: 360px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  border: 1px solid #cfd9e6;
  border-radius: 12px;
  background: linear-gradient(180deg, #f8fafc 0%, #f1f5fa 100%);
  box-shadow:
    0 4px 16px rgb(28 46 74 / 6%),
    inset 0 1px 0 rgb(255 255 255 / 85%);
}

.realtime-empty-link {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 32px;
  padding: 0 14px;
  border: 1px solid #c5d7f5;
  border-radius: 6px;
  background: #ebf1fc;
  color: #2c5cb2;
  font-size: 12.5px;
  font-weight: 500;
  transition:
    background-color 140ms ease,
    border-color 140ms ease,
    color 140ms ease;
}

.realtime-empty-link:hover {
  border-color: #96b8ee;
  background: #dfeafc;
  color: #1e4794;
}

@media (max-width: 1180px) {
  .realtime-pod-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .realtime-pod-grid.single-row {
    height: auto;
    max-height: none;
    grid-template-rows: none;
    grid-auto-rows: clamp(500px, 64dvh, 640px);
  }
}

@media (max-width: 1050px) {
  .machine-scroll {
    overflow: visible;
  }
}

@media (max-width: 760px) {
  .realtime-pod-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
