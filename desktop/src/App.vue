<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { listen, type UnlistenFn } from '@tauri-apps/api/event'
import {
  Activity,
  History,
  ChartNoAxesCombined,
  TriangleAlert,
  Cpu,
  SlidersHorizontal,
  ArrowUpRight,
  Radio,
  LoaderCircle,
  Menu,
  Link2,
  RotateCw,
} from 'lucide-vue-next'
import { api, configureApi, errorText } from './lib/api'
import {
  connectRuntime,
  disconnectRuntime,
  connection,
  runtime,
  applySnapshot,
} from './composables/useRuntime'
import type { BackendStatus, Snapshot } from './lib/types'
import RuntimeAlerts from './components/RuntimeAlerts.vue'
import RouteViewport from './components/RouteViewport.vue'
const route = useRoute()
const ready = ref(false)
const realtimeLayout = computed(() => ready.value && route.path === '/')
const overviewLayout = computed(() => route.path === '/overview')
const loading = ref(true)
const startupError = ref('')
const mobileMenu = ref(false)
const browserToken = ref('')
const backendStatus = ref<BackendStatus>({ phase: 'starting', message: '正在连接本地检测服务' })
const native = isTauri()
let unlisten: UnlistenFn | undefined
let disposed = false
let initializing = false
let connectionGeneration = 0
let initializationController: AbortController | null = null
const navigation = [
  { path: '/', label: '实时监测', icon: Activity },
  { path: '/history', label: '历史记录', icon: History },
  { path: '/overview', label: '数据总览', icon: ChartNoAxesCombined },
  { path: '/abnormal', label: '异常事件', icon: TriangleAlert },
  { path: '/machines', label: '机器管理', icon: Cpu },
  { path: '/configuration', label: '系统配置', icon: SlidersHorizontal },
]
const activeNavigationIndex = computed(() =>
  navigation.findIndex((item) => item.path === route.path),
)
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
  connectionGeneration++
  initializationController?.abort()
  initializationController = null
  unlisten?.()
  disconnectRuntime()
})
</script>
<template>
  <div class="app-shell" :class="{ 'overview-shell': overviewLayout }">
    <aside id="sidebar-navigation" class="sidebar" :class="{ 'mobile-open': mobileMenu }">
      <a href="#/" class="brand" @click="mobileMenu = false"
        ><span class="brand-mark"><span></span><span></span></span
        ><span>Belt<span class="brand-light">Vision</span><small>皮带视觉检测系统</small></span></a
      >
      <nav
        class="app-navigation"
        aria-label="主导航"
        :style="{ '--active-navigation-index': activeNavigationIndex }"
      >
        <span v-if="activeNavigationIndex >= 0" class="nav-selection" aria-hidden="true">
          <span class="nav-active-dot"></span>
        </span>
        <RouterLink
          v-for="item in navigation"
          :key="item.path"
          :to="item.path"
          class="nav-link"
          :class="{ active: route.path === item.path }"
          @click="mobileMenu = false"
          ><component :is="item.icon" :size="19" /><span>{{ item.label }}</span></RouterLink
        >
      </nav>
      <div class="sidebar-bottom">
        <div class="version-line"><span>BELT VISION</span><span>v0.2</span></div>
      </div>
    </aside>
    <Transition name="scrim">
      <button
        v-if="mobileMenu"
        class="sidebar-scrim"
        aria-label="关闭导航"
        @click="mobileMenu = false"
      ></button>
    </Transition>
    <div class="workspace" :class="{ 'realtime-workspace': realtimeLayout }">
      <main id="main-content" class="main-content">
        <header class="page-heading">
          <div class="page-heading-title">
            <button
              class="icon-button mobile-toggle"
              aria-label="打开导航"
              aria-controls="sidebar-navigation"
              :aria-expanded="mobileMenu"
              @click="mobileMenu = !mobileMenu"
            >
              <Menu :size="20" />
            </button>
            <h1>{{ route.meta.title }}</h1>
          </div>
          <div v-if="overviewLayout" class="page-heading-status">
            <span class="workspace-chip">第一阶段 · 静态演示</span>
          </div>
          <div v-else class="page-heading-status">
            <span class="workspace-chip"
              ><span class="status-dot" :class="{ online: runtime?.status === 'running' }"></span
              >{{ monitoringLabels[runtime?.status ?? 'stopped'] }}</span
            >
            <div class="connection-pill" :class="{ disconnected: connection !== 'connected' }">
              <Radio :size="14" /><span>{{ ready ? statusLabel : '等待本地服务' }}</span>
            </div>
          </div>
        </header>
        <RuntimeAlerts />
        <div
          v-if="!ready && !overviewLayout"
          class="startup-panel panel"
          :class="{ 'startup-failed': startupError }"
          :aria-busy="loading"
        >
          <span class="startup-icon"
            ><LoaderCircle v-if="loading" class="spin" :size="30" /><Link2 v-else :size="30"
          /></span>
          <h2>{{ loading ? '连接检测工作站' : '本地服务尚未连接' }}</h2>
          <p :role="startupError ? 'alert' : 'status'">
            {{ startupError || backendStatus.message }}
          </p>
          <form
            v-if="!native && !loading"
            class="connection-form"
            @submit.prevent="initializeConnection"
          >
            <label
              >本地服务访问令牌<input
                v-model="browserToken"
                type="password"
                autocomplete="off"
                placeholder="由后端启动命令生成" /></label
            ><button class="button primary" type="submit">
              连接本地服务<ArrowUpRight :size="16" /></button
            ><small>令牌仅保存在本次页面内存，不会存储到浏览器。</small>
          </form>
          <button
            v-else-if="!loading"
            class="button primary"
            :disabled="!backendStatus.retryAllowed"
            @click="retryBackend"
          >
            <RotateCw :size="16" />重新启动服务
          </button>
        </div>
        <RouterView v-else v-slot="{ Component }">
          <RouteViewport :route-key="route.path" :live="route.path === '/'">
            <KeepAlive><component :is="Component" /></KeepAlive>
          </RouteViewport>
        </RouterView>
      </main>
      <footer v-if="!overviewLayout" class="workspace-footer">
        <span>每一轮周期，都有迹可循。</span><span>本地处理 · 实时同步</span>
      </footer>
    </div>
    <Transition name="notice">
      <div v-if="backendStatus.phase === 'stopping'" class="shutdown-banner" role="status">
        <LoaderCircle class="spin" :size="18" />正在完成周期处理与设备清理，请保持窗口开启。{{
          backendStatus.message
        }}
      </div>
    </Transition>
  </div>
</template>

<style scoped>
/* 将页面标题、移动导航和运行状态收在同一行。 */
.page-heading {
  flex-wrap: wrap;
  gap: 12px 20px;
}
.page-heading-title,
.page-heading-status {
  display: flex;
  align-items: center;
  gap: 12px;
}
.page-heading-status {
  flex-wrap: wrap;
}

.startup-panel:not(.startup-failed) {
  animation: startup-in var(--motion-state) var(--motion-ease);
}
@keyframes startup-in {
  from {
    opacity: 0.85;
  }
  to {
    opacity: 1;
  }
}

/* 遮罩从当前位置反向过渡，关闭后立即让出点击。 */
.scrim-enter-active,
.scrim-leave-active,
.notice-enter-active,
.notice-leave-active {
  transition: opacity var(--motion-state) var(--motion-ease);
}
.scrim-leave-active,
.notice-leave-active {
  transition-duration: var(--motion-exit);
  pointer-events: none;
}
.scrim-enter-from,
.scrim-leave-to {
  opacity: 0;
}
.notice-enter-from,
.notice-leave-to {
  opacity: 0.85;
}

/* 实时页将窗口剩余高度交给内部滚动区。 */
.realtime-workspace {
  height: 100dvh;
  min-height: 0;
}
.realtime-workspace .main-content {
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.realtime-workspace .workspace-footer {
  display: none;
}
@media (max-width: 1050px) {
  .realtime-workspace {
    height: auto;
    min-height: 100dvh;
  }
}
</style>
