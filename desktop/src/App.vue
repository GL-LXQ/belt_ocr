<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { listen, type UnlistenFn } from '@tauri-apps/api/event'
import { TopRight, Loading, Link, RefreshRight } from '@element-plus/icons-vue'
import { api, configureApi, errorText } from './lib/api'
import {
  connectRuntime,
  disconnectRuntime,
  connection,
  runtime,
  archiveRequestPending,
  applySnapshot,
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
const route = useRoute()
const router = useRouter()
const tablePageLayout = computed(() => ['/history', '/abnormal', '/machines'].includes(route.path))
const ready = ref(false)
const realtimeLayout = computed(() => ready.value && route.path === '/realtime')
const overviewLayout = computed(() => ready.value && route.path === '/overview')
const configurationLayout = computed(() => ready.value && route.path === '/configuration')
const fullViewportLayout = computed(() => realtimeLayout.value || overviewLayout.value)
const gpuMemoryEnabled = computed(() => ready.value && connection.value === 'connected')
const archiving = computed(
  () => ready.value && Boolean(archiveRequestPending.value || runtime.value?.archiving),
)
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
  { path: '/realtime', label: '实时监测' },
  { path: '/history', label: '历史记录' },
  { path: '/abnormal', label: '异常事件' },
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
    void connectRuntime()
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
        disconnectRuntime()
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
})
</script>
<template>
  <ElContainer direction="vertical" class="app-shell">
    <!-- 全站 48px 浅色单顶栏：左侧品牌与 6 页横向导航，右侧原样保留硬件与运行状态。 -->
    <header class="app-topbar" :inert="archiving || undefined">
      <div class="topbar-left">
        <RouterLink to="/" class="topbar-brand">
          <span class="topbar-brand-mark" aria-hidden="true"><span></span><span></span></span>
          <span class="topbar-brand-text">BELTVISION</span>
        </RouterLink>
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

      <div class="page-heading-status topbar-status">
        <GpuMemoryStatus
          :used-gb="gpuMemory.usedGb"
          :total-gb="gpuMemory.totalGb"
          :peak-gb="gpuMemory.peakGb"
        />
        <DiskStatus :status="diskStatus" />
        <span class="monitoring-status" :class="`is-${monitoringState}`"
          ><span class="status-dot" aria-hidden="true" />{{
            monitoringLabels[runtime?.status ?? 'stopped']
          }}</span
        >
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
      :inert="archiving || undefined"
      :class="{
        'realtime-workspace': realtimeLayout,
        'overview-workspace': overviewLayout,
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
        <ElAlert
          v-if="runtime?.cleanup_failed"
          type="error"
          :closable="false"
          title="资源释放失败，暂不可重新启动监测，请查看日志并完成资源清理。"
        />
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
          <RouteViewport :route-key="route.path" :live="route.path === '/realtime'">
            <KeepAlive><component :is="Component" /></KeepAlive>
          </RouteViewport>
        </RouterView>
      </ElMain>
    </ElContainer>
    <ElAlert
      v-if="backendStatus.phase === 'stopping'"
      class="shutdown-banner"
      type="warning"
      :closable="false"
      show-icon
    >
      正在完成周期处理与设备清理，请保持窗口开启。{{ backendStatus.message }}
    </ElAlert>
    <div
      v-if="archiving"
      class="archive-blocking-overlay"
      role="alertdialog"
      aria-modal="true"
      aria-live="assertive"
      aria-label="正在归档历史数据"
    >
      <div class="archive-blocking-card">
        <ElIcon class="archive-blocking-spinner" :size="36">
          <Loading class="is-loading" />
        </ElIcon>
        <h2>正在归档历史记录与证据图片</h2>
        <p>归档完成后自动解除锁定，请稍候并保持软件开启。</p>
      </div>
    </div>
  </ElContainer>
</template>

<style scoped>
/* 数据总览页占满全站浅色顶栏下方整个暗棚 3D 视口。 */
.overview-workspace {
  height: calc(100dvh - 48px);
  min-height: 0;
  background: #070b13;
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
/* 实时页占满顶栏下方全宽雾灰实验室视口。 */
.realtime-workspace {
  height: calc(100dvh - 48px);
  min-height: 0;
  background:
    radial-gradient(ellipse 72% 40% at 50% 0%, rgb(45 92 175 / 7%), transparent 65%), #e2e8f1;
}
.realtime-workspace .main-content {
  display: flex;
  flex-direction: column;
  min-height: 0;
  padding: 12px 16px 14px;
  overflow: hidden;
  background: transparent;
}
@media (max-width: 1050px) {
  .realtime-workspace {
    height: auto;
    min-height: calc(100dvh - 48px);
  }
  .realtime-workspace .main-content {
    overflow: visible;
  }
}
/* 归档期间全屏遮罩，阻止点击与键盘操作，完成后自动解除。 */
.archive-blocking-overlay {
  position: fixed;
  inset: 0;
  z-index: 3000;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: rgb(15 23 42 / 48%);
  backdrop-filter: blur(3px);
}
.archive-blocking-card {
  display: grid;
  justify-items: center;
  gap: 12px;
  width: min(400px, 100%);
  padding: 28px 32px;
  border-radius: 14px;
  background: #fff;
  box-shadow: 0 20px 50px rgb(15 23 42 / 24%);
  text-align: center;
}
.archive-blocking-spinner {
  color: var(--el-color-primary, #2563eb);
}
.archive-blocking-card h2 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
  color: #0f172a;
}
.archive-blocking-card p {
  margin: 0;
  font-size: 13px;
  line-height: 1.5;
  color: #475569;
}
</style>
