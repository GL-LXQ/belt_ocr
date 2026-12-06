<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { listen, type UnlistenFn } from '@tauri-apps/api/event'
import { TopRight, Loading, Link, RefreshRight, VideoPlay, VideoPause } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { api, configureApi, errorText } from './lib/api'
import {
  connectRuntime,
  disconnectRuntime,
  connection,
  runtime,
  applySnapshot,
  monitoringRequestPending,
  controlMonitoring,
  runtimeStopDialog,
  openRuntimeStop,
  dismissRuntimeStop,
  confirmRuntimeStop,
} from './composables/useRuntime'
import type {
  BackendStatus,
  DiskStatus as DiskStatusData,
  GpuMemoryUsage,
  Snapshot,
} from './lib/types'
import GpuMemoryStatus from './components/GpuMemoryStatus.vue'
import DiskStatus from './components/DiskStatus.vue'
import AbnormalNotifications from './components/AbnormalNotifications.vue'
import RouteViewport from './components/RouteViewport.vue'
import RuntimeAlertBanner from './components/RuntimeAlertBanner.vue'
const route = useRoute()
const router = useRouter()
const tablePageLayout = computed(() => ['/history', '/abnormal', '/machines'].includes(route.path))
const ready = ref(false)
const overviewLayout = computed(() => ready.value && route.path === '/overview')
const cameraDebugLayout = computed(() => ready.value && route.path === '/camera-debug')
const configurationLayout = computed(() => ready.value && route.path === '/configuration')
const fullViewportLayout = computed(() => overviewLayout.value || cameraDebugLayout.value)
const stopPending = computed(() => runtimeStopDialog.value?.phase === 'pending')
const stoppingMonitoring = computed(
  () =>
    (stopPending.value && runtimeStopDialog.value?.target === 'monitoring') ||
    runtime.value?.status === 'stopping',
)
const monitoringTransition = computed(
  () =>
    monitoringRequestPending.value ||
    runtime.value?.status === 'starting' ||
    stoppingMonitoring.value,
)
const startingMonitoring = computed(
  () =>
    !stoppingMonitoring.value &&
    (monitoringRequestPending.value || runtime.value?.status === 'starting'),
)
const showStopButton = computed(
  () => (Boolean(runtime.value?.running) && !startingMonitoring.value) || stoppingMonitoring.value,
)
const monitoringControlDisabled = computed(
  () =>
    !ready.value ||
    monitoringTransition.value ||
    connection.value !== 'connected' ||
    Boolean(runtime.value?.cleanup_failed),
)
function requestMonitoring() {
  if (!monitoringControlDisabled.value) void controlMonitoring('start')
}
const modelJob = computed(() => runtime.value?.model_review)
const modelJobPercent = computed(() => {
  const job = modelJob.value
  return job?.total ? Math.min(100, Math.floor((job.processed * 100) / job.total)) : 0
})
const stopTargetLabel = computed(() =>
  runtimeStopDialog.value?.target === 'monitoring' ? '监测' : '大模型复核',
)
const stopTitle = computed(() => {
  const dialog = runtimeStopDialog.value
  if (!dialog) return ''
  if (dialog.phase === 'pending') return `正在停止${stopTargetLabel.value}`
  if (dialog.phase === 'failed') return `${stopTargetLabel.value}状态`
  if (dialog.conflict) return `${stopTargetLabel.value}正在进行中，是否立即停止${stopTargetLabel.value}？`
  return dialog.target === 'monitoring' ? '停止现场监测？' : '停止大模型复核？'
})

/** 停止完成后反馈已经释放资源。 */
async function confirmStop() {
  const label = stopTargetLabel.value
  if (await confirmRuntimeStop()) ElMessage.success(`${label}已停止。`)
}
const gpuMemoryEnabled = computed(() => ready.value && connection.value === 'connected')
const loading = ref(true)
const startupError = ref('')
const browserToken = ref('')
const backendStatus = ref<BackendStatus>({ phase: 'starting', message: '正在连接本地检测服务' })
const native = isTauri()
let unlisten: UnlistenFn | undefined
let disposed = false
let initializing = false
let connectionGeneration = 0
let initializationController: AbortController | null = null
const gpuMemory = ref<{ usedGb: number | null; totalGb: number | null; peakGb: number | null }>({
  usedGb: null,
  totalGb: null,
  peakGb: null,
})
let gpuMemoryTimer: ReturnType<typeof setTimeout> | undefined
let gpuMemoryController: AbortController | null = null
let gpuMemoryGeneration = 0
let gpuMemoryRequestPending = false
const diskStatus = ref<DiskStatusData | null>(null)
const diskStatusEnabled = computed(() => ready.value && connection.value === 'connected')
let diskStatusTimer: ReturnType<typeof setTimeout> | undefined
let diskStatusController: AbortController | null = null
let diskStatusGeneration = 0
let diskStatusRequestPending = false
const navigation = [
  { path: '/overview', label: '数据总览' },
  { path: '/history', label: '历史记录' },
  { path: '/abnormal', label: '异常事件' },
  { path: '/camera-debug', label: '调试相机' },
  { path: '/machines', label: '机器管理' },
  { path: '/configuration', label: '系统配置' },
]
const statusLabel = computed(() =>
  connection.value === 'connected'
    ? '实时连接'
    : connection.value === 'reconnecting'
      ? '正在重连'
      : '正在连接',
)
const monitoringLabels = {
  stopped: '监测未运行',
  starting: '正在启动',
  running: '监测已启动',
  stopping: '正在停止',
  failed: '监测故障',
}
// 监测圆点沿用现有快照状态：运行绿色、故障红色、其余灰色。
const monitoringState = computed(() =>
  runtime.value?.status === 'running'
    ? 'active'
    : runtime.value?.status === 'failed'
      ? 'fault'
      : 'idle',
)
// 连接圆点沿用现有连接阶段：已连接绿色、连接或重连中橙色、已断开红色。
const connectionState = computed(() =>
  connection.value === 'connected' ? 'active' : connection.value === 'closed' ? 'fault' : 'pending',
)
/** 清空 GPU 显存显示数据。Args: 无。Returns: 无；显存卡片显示无数据状态。 */
function clearGpuMemory() {
  gpuMemory.value = { usedGb: null, totalGb: null, peakGb: null }
}
/** 停止 GPU 显存轮询并取消未完成请求。Args: 无。Returns: 无；轮询资源已释放。 */
function stopGpuMemoryPolling() {
  gpuMemoryGeneration++
  if (gpuMemoryTimer) {
    clearTimeout(gpuMemoryTimer)
    gpuMemoryTimer = undefined
  }
  gpuMemoryController?.abort()
  gpuMemoryController = null
  gpuMemoryRequestPending = false
  clearGpuMemory()
}
/** 请求一次 GPU 显存并安排下一次读取。Args: generation: 当前轮询编号。Returns: Promise<void>；本次读取完成。 */
async function requestGpuMemory(generation: number) {
  if (!gpuMemoryEnabled.value || generation !== gpuMemoryGeneration || gpuMemoryRequestPending)
    return
  gpuMemoryRequestPending = true
  const controller = new AbortController()
  gpuMemoryController = controller
  try {
    const memory = await api<GpuMemoryUsage>('/system/gpu-memory', { signal: controller.signal })
    if (controller.signal.aborted || generation !== gpuMemoryGeneration || !gpuMemoryEnabled.value)
      return
    gpuMemory.value = memory.available
      ? { usedGb: memory.used_gb, totalGb: memory.total_gb, peakGb: memory.peak_gb }
      : { usedGb: null, totalGb: null, peakGb: memory.peak_gb }
  } catch {
    if (controller.signal.aborted || generation !== gpuMemoryGeneration) return
    clearGpuMemory()
  } finally {
    const isCurrentRequest = gpuMemoryController === controller
    if (isCurrentRequest) {
      gpuMemoryController = null
      gpuMemoryRequestPending = false
    }
    if (isCurrentRequest && generation === gpuMemoryGeneration && gpuMemoryEnabled.value) {
      gpuMemoryTimer = setTimeout(() => {
        gpuMemoryTimer = undefined
        void requestGpuMemory(generation)
      }, 1000)
    }
  }
}
/** 根据页面和连接状态启停 GPU 显存轮询。Args: enabled: 是否满足轮询条件。Returns: 无。 */
function updateGpuMemoryPolling(enabled: boolean) {
  if (enabled) {
    if (gpuMemoryRequestPending || gpuMemoryTimer) return
    gpuMemoryGeneration++
    void requestGpuMemory(gpuMemoryGeneration)
    return
  }
  stopGpuMemoryPolling()
}
watch(gpuMemoryEnabled, updateGpuMemoryPolling, { immediate: true, flush: 'sync' })
function clearDiskStatus() {
  diskStatus.value = null
}
function stopDiskStatusPolling() {
  diskStatusGeneration++
  if (diskStatusTimer) clearTimeout(diskStatusTimer)
  diskStatusTimer = undefined
  diskStatusController?.abort()
  diskStatusController = null
  diskStatusRequestPending = false
  clearDiskStatus()
}
async function requestDiskStatus(generation: number) {
  if (!diskStatusEnabled.value || generation !== diskStatusGeneration || diskStatusRequestPending)
    return
  diskStatusRequestPending = true
  const controller = new AbortController()
  diskStatusController = controller
  try {
    const result = await api<DiskStatusData>('/system/disk-status', { signal: controller.signal })
    if (
      !controller.signal.aborted &&
      generation === diskStatusGeneration &&
      diskStatusEnabled.value
    ) {
      diskStatus.value = result
    }
  } catch {
    if (!controller.signal.aborted && generation === diskStatusGeneration) clearDiskStatus()
  } finally {
    if (diskStatusController === controller) {
      diskStatusController = null
      diskStatusRequestPending = false
      if (generation === diskStatusGeneration && diskStatusEnabled.value) {
        diskStatusTimer = setTimeout(() => {
          diskStatusTimer = undefined
          void requestDiskStatus(generation)
        }, 60000)
      }
    }
  }
}
function updateDiskStatusPolling(enabled: boolean) {
  if (!enabled) {
    stopDiskStatusPolling()
    return
  }
  if (diskStatusRequestPending || diskStatusTimer) return
  diskStatusGeneration++
  void requestDiskStatus(diskStatusGeneration)
}
watch(diskStatusEnabled, updateDiskStatusPolling, { immediate: true, flush: 'sync' })
/** 初始化本地服务连接，令牌仅保存在内存。Args: 无。Returns: 无。 */
async function initializeConnection() {
  // 避免重复初始化，并清除上次连接错误。
  if (initializing || disposed) return
  const current = ++connectionGeneration
  const controller = new AbortController()
  initializationController = controller
  initializing = true
  loading.value = true
  startupError.value = ''
  try {
    if (native) {
      // 等待桌面后端完成启动，失败时显示后端提示。
      let status = await invoke<BackendStatus>('get_backend_status')
      if (disposed || current !== connectionGeneration) return
      backendStatus.value = status
      while (status.phase === 'starting') {
        await new Promise((resolve) => setTimeout(resolve, 500))
        if (disposed || current !== connectionGeneration) return
        status = await invoke<BackendStatus>('get_backend_status')
        if (disposed || current !== connectionGeneration) return
        backendStatus.value = status
      }
      if (backendStatus.value.phase !== 'ready')
        throw new Error(backendStatus.value.message || '本地服务尚未就绪。')
      // 读取本次后端地址和临时令牌。
      const settings = await invoke<{ baseUrl: string; token: string }>('get_backend_connection')
      if (disposed || current !== connectionGeneration) return
      configureApi(settings.baseUrl, settings.token)
    } else configureApi(import.meta.env.VITE_API_BASE_URL || '', browserToken.value)
    // 读取完整状态，页面销毁后不再应用返回结果。
    const state = await api<Snapshot>('/state', { signal: controller.signal })
    if (disposed || current !== connectionGeneration) return
    applySnapshot(state, true)

    // 显示主页面并启动实时状态订阅。
    ready.value = true
    browserToken.value = ''
    void connectRuntime({ baselineApplied: true })
  } catch (error) {
    if (current === connectionGeneration) startupError.value = errorText(error)
  } finally {
    // 只结束当前初始化，保留后续重试的状态。
    if (current === connectionGeneration) {
      initializationController = null
      initializing = false
      loading.value = false
    }
  }
}
/**
 * 请求桌面重启已退出的后端并重新连接。
 * Args: 无。
 * Returns: Promise<void>；成功后启动实时状态读取。
 */
async function retryBackend() {
  if (loading.value) return
  loading.value = true
  try {
    await invoke('retry_backend')
    await initializeConnection()
  } catch (error) {
    startupError.value = errorText(error)
    loading.value = false
  }
}
onMounted(async () => {
  // 监听桌面后端退出，及时断开实时连接并显示启动页。
  if (native) {
    const stopListening = await listen<BackendStatus>('backend-status', (event) => {
      if (disposed) return
      backendStatus.value = event.payload
      if (event.payload.phase === 'failed' || event.payload.phase === 'stopped') {
        // 使退出前的初始化失效，并取消尚未完成的状态读取。
        connectionGeneration++
        initializationController?.abort()
        initializationController = null
        initializing = false
        loading.value = false
        if (runtimeStopDialog.value?.phase === 'confirm') dismissRuntimeStop()
        disconnectRuntime({ clearSnapshot: true })
        stopDiskStatusPolling()
        ready.value = false
        startupError.value = event.payload.message
      }
    })
    // 释放在页面销毁后才完成注册的监听。
    if (disposed) {
      stopListening()
      return
    }
    unlisten = stopListening
  }
  await initializeConnection()
})
onBeforeUnmount(() => {
  disposed = true
  stopGpuMemoryPolling()
  stopDiskStatusPolling()
  connectionGeneration++
  initializationController?.abort()
  initializationController = null
  unlisten?.()
  disconnectRuntime()
  dismissRuntimeStop()
})
</script>
<template>
  <ElContainer direction="vertical" class="app-shell">
    <header class="app-topbar">
      <div class="topbar-left">
        <RouterLink to="/" class="topbar-brand">
          <span class="topbar-brand-mark" aria-hidden="true"><span></span><span></span></span>
          <span class="topbar-brand-text">BELTVISION</span>
        </RouterLink>
        <!-- 点击顶部菜单可以切换到调试相机等页面。 -->
        <nav class="topbar-nav" aria-label="主导航">
          <button
            v-for="item in navigation"
            :key="item.path"
            type="button"
            class="topbar-nav-btn"
            :class="{ active: route.path === item.path }"
            :data-navigation-path="item.path"
            :aria-current="route.path === item.path ? 'page' : undefined"
            @click="router.push(item.path)"
          >
            {{ item.label }}
          </button>
        </nav>
      </div>

      <!-- 在顶栏右侧显示设备状态。 -->
      <div class="page-heading-status topbar-status">
        <GpuMemoryStatus
          :used-gb="gpuMemory.usedGb"
          :total-gb="gpuMemory.totalGb"
          :peak-gb="gpuMemory.peakGb"
        />
        <DiskStatus :status="diskStatus" />
        <span class="monitoring-control">
          <span class="monitoring-status" :class="`is-${monitoringState}`"
            ><span class="status-dot" aria-hidden="true" />{{
              runtime ? monitoringLabels[runtime.status] : '监测状态未知'
            }}</span
          >
          <ElButton
            v-if="ready && showStopButton"
            size="small"
            class="monitoring-action-btn"
            :loading="stoppingMonitoring"
            :aria-busy="stoppingMonitoring"
            :disabled="monitoringControlDisabled"
            @click="openRuntimeStop('monitoring')"
          >
            <ElIcon :size="13"><VideoPause /></ElIcon
            >{{ stoppingMonitoring ? '正在停止' : '停止监测' }}
          </ElButton>
          <ElButton
            v-else-if="ready"
            type="primary"
            size="small"
            class="monitoring-action-btn"
            :loading="startingMonitoring"
            :aria-busy="startingMonitoring"
            :disabled="monitoringControlDisabled"
            @click="requestMonitoring"
          >
            <ElIcon :size="13"><VideoPlay /></ElIcon
            >{{ startingMonitoring ? '正在启动' : '启动监测' }}
          </ElButton>
        </span>
        <div v-if="ready && modelJob && modelJob.status !== 'idle'" class="model-review-control">
          <span class="model-review-count" aria-live="polite">
            {{
              modelJob.status === 'cleanup_failed'
                ? '大模型复核清理失败'
                : `大模型复核 ${modelJob.processed} / ${modelJob.total}`
            }}
          </span>
          <ElProgress
            v-if="modelJob.status !== 'cleanup_failed'"
            :percentage="modelJob.status === 'stopping' ? 100 : modelJobPercent"
            :indeterminate="modelJob.status === 'stopping'"
            :show-text="false"
            :stroke-width="4"
            aria-label="大模型复核进度"
          />
          <ElButton
            v-if="modelJob.status !== 'cleanup_failed'"
            size="small"
            class="model-review-stop-btn"
            :loading="modelJob.status === 'stopping'"
            :disabled="modelJob.status === 'stopping' || stopPending || connection !== 'connected'"
            @click="openRuntimeStop('model_review')"
            >{{ modelJob.status === 'stopping' ? '正在停止' : '停止' }}</ElButton
          >
        </div>
        <AbnormalNotifications />
        <span class="connection-status" :class="`is-${connectionState}`"
          ><span class="status-dot" aria-hidden="true" />{{
            ready ? statusLabel : '等待本地服务'
          }}</span
        >
      </div>
    </header>

    <ElContainer
      direction="vertical"
      class="workspace"
      :class="{
        'overview-workspace': overviewLayout,
        'camera-debug-workspace': cameraDebugLayout,
        'table-page-workspace': tablePageLayout,
      }"
    >
      <ElMain id="main-content" class="main-content" :class="{ 'table-page-main': tablePageLayout }">
        <header v-if="!fullViewportLayout && !configurationLayout" class="page-heading">
          <div class="page-heading-title">
            <h1>{{ route.meta.title }}</h1>
          </div>
        </header>
        <h1 v-else-if="fullViewportLayout" class="sr-only">{{ route.meta.title }}</h1>
        <RuntimeAlertBanner v-if="ready && !overviewLayout" />
        <section
          v-if="!ready"
          class="startup-panel panel"
          :class="{ 'startup-failed': startupError }"
          :aria-busy="loading"
        >
          <ElIcon class="startup-icon" :size="30"
            ><Loading v-if="loading" class="is-loading" /><Link v-else
          /></ElIcon>
          <h2>{{ loading ? '连接检测工作站' : '本地服务尚未连接' }}</h2>
          <ElAlert v-if="startupError" type="error" :closable="false" :title="startupError" />
          <p v-else role="status">{{ backendStatus.message }}</p>
          <ElForm
            v-if="!native && !loading"
            class="connection-form"
            label-position="top"
            @submit.prevent="initializeConnection"
          >
            <ElFormItem label="本地服务访问令牌"
              ><ElInput
                v-model="browserToken"
                type="password"
                autocomplete="off"
                placeholder="由后端启动命令生成"
                aria-label="本地服务访问令牌"
            /></ElFormItem>
            <ElButton type="primary" native-type="submit"
              >连接本地服务<ElIcon><TopRight /></ElIcon
            ></ElButton>
            <small>令牌仅保存在本次页面内存，不会存储到浏览器。</small>
          </ElForm>
          <ElButton
            v-else-if="!loading"
            type="primary"
            :icon="RefreshRight"
            :disabled="!backendStatus.retryAllowed"
            @click="retryBackend"
            >重新启动服务</ElButton
          >
        </section>
        <RouterView v-else v-slot="{ Component }">
          <RouteViewport :route-key="route.path" :live="route.path === '/overview'">
            <!-- 切走时保留页面，调试页会在离开回调里关闭相机。 -->
            <KeepAlive><component :is="Component" /></KeepAlive>
          </RouteViewport>
        </RouterView>
      </ElMain>
    </ElContainer>
    <ElDialog
      append-to-body
      destroy-on-close
      align-center
      :model-value="runtimeStopDialog !== null"
      :title="stopTitle"
      :close-on-click-modal="!stopPending"
      :close-on-press-escape="!stopPending"
      :show-close="!stopPending"
      @update:model-value="!$event && dismissRuntimeStop()"
    >
      <template v-if="runtimeStopDialog?.phase === 'pending'">
        <p class="dialog-description" role="status">
          正在等待{{ stopTargetLabel }}退出并释放资源。
        </p>
        <ElProgress :percentage="100" :indeterminate="true" :show-text="false" />
      </template>
      <template v-else-if="runtimeStopDialog?.phase === 'failed'">
        <ElAlert type="warning" :closable="false" :title="runtimeStopDialog.message" />
        <div class="dialog-actions"><ElButton @click="dismissRuntimeStop">关闭</ElButton></div>
      </template>
      <template v-else-if="runtimeStopDialog">
        <p class="dialog-description">
          {{
            runtimeStopDialog.target === 'monitoring'
              ? '系统将先完成周期收尾并释放相机、频率仪与 IO 连接。'
              : '系统将取消当前预审并等待资源释放。'
          }}
          <template v-if="runtimeStopDialog.conflict">停止后请再次发起原操作。</template>
        </p>
        <div class="dialog-actions">
          <ElButton @click="dismissRuntimeStop">继续{{ stopTargetLabel }}</ElButton>
          <ElButton type="danger" @click="confirmStop">停止{{ stopTargetLabel }}</ElButton>
        </div>
      </template>
    </ElDialog>
    <ElAlert
      v-if="backendStatus.phase === 'stopping'"
      class="shutdown-banner"
      type="warning"
      :closable="false"
      show-icon
    >
      正在完成周期处理与设备清理，请保持窗口开启。{{ backendStatus.message }}
    </ElAlert>
  </ElContainer>
</template>

<style scoped>
.model-review-control {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
}
.model-review-control .el-progress {
  width: 36px;
}
.model-review-count {
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
/* 数据总览页占满全站浅色顶栏下方阳光车间 3D 视口。 */
.overview-workspace {
  height: calc(100dvh - 48px);
  min-height: 0;
  background: #dce6f0;
}
.overview-workspace .main-content {
  position: relative;
  display: flex;
  flex-direction: column;
  min-height: 0;
  padding: 0;
  overflow: hidden;
  background: transparent;
}
.overview-workspace :deep(.route-viewport) {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
/* 相机调试页占满顶栏下方全屏光学工作台视口。 */
.camera-debug-workspace {
  height: calc(100dvh - 48px);
  min-height: 0;
  background:
    radial-gradient(ellipse 72% 40% at 50% 0%, rgb(45 92 175 / 7%), transparent 65%), #e2e8f1;
}
.camera-debug-workspace .main-content {
  display: flex;
  flex-direction: column;
  min-height: 0;
  padding: 12px 16px 14px;
  overflow: hidden;
  background: transparent;
}
.camera-debug-workspace :deep(.route-viewport) {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
@media (max-width: 1050px) {
  .camera-debug-workspace {
    height: auto;
    min-height: calc(100dvh - 48px);
  }
  .camera-debug-workspace .main-content {
    overflow: visible;
  }
}
</style>
