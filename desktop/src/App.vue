<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { listen, type UnlistenFn } from '@tauri-apps/api/event'
import {
  Activity,
  History,
  Images,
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
import { writeRuntimeDiagnostic } from './lib/runtimeDiagnostics'
import {
  connectRuntime,
  disconnectRuntime,
  connection,
  runtime,
  applySnapshot,
} from './composables/useRuntime'
import type { BackendStatus, Snapshot } from './lib/types'
import RuntimeAlerts from './components/RuntimeAlerts.vue'
const route = useRoute()
const ready = ref(false)
const realtimeLayout = computed(() => ready.value && route.path === '/')
const loading = ref(true)
const startupError = ref('')
const mobileMenu = ref(false)
const browserToken = ref('')
const backendStatus = ref<BackendStatus>({ phase: 'starting', message: '正在连接本地检测服务' })
const native = isTauri()
let unlisten: UnlistenFn | undefined
let disposed = false
let initializing = false
const navigation = [
  { path: '/', label: '实时监测', icon: Activity },
  { path: '/history', label: '历史记录', icon: History },
  { path: '/images', label: '图片管理', icon: Images },
  { path: '/abnormal', label: '异常事件', icon: TriangleAlert },
  { path: '/machines', label: '机器管理', icon: Cpu },
  { path: '/configuration', label: '系统配置', icon: SlidersHorizontal },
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
/** 初始化本地服务连接，令牌仅保存在内存。Args: 无。Returns: 无。 */
async function initializeConnection() {
  if (initializing || disposed) return
  initializing = true
  loading.value = true
  startupError.value = ''
  try {
    if (native) {
      backendStatus.value = await invoke<BackendStatus>('get_backend_status')
      while (backendStatus.value.phase === 'starting' && !disposed) {
        await new Promise((resolve) => setTimeout(resolve, 500))
        backendStatus.value = await invoke<BackendStatus>('get_backend_status')
      }
      if (disposed) return
      if (backendStatus.value.phase !== 'ready')
        throw new Error(backendStatus.value.message || '本地服务尚未就绪。')
      const settings = await invoke<{ baseUrl: string; token: string }>('get_backend_connection')
      configureApi(settings.baseUrl, settings.token)
    } else configureApi(import.meta.env.VITE_API_BASE_URL || '', browserToken.value)
    const state = await api<Snapshot>('/state')
    if (disposed) return
    applySnapshot(state, true)

    // 记录前端已连接后端并收到初始运行状态。
    writeRuntimeDiagnostic('FRONTEND_CONNECTED', {
      sequence: state.sequence,
      status: state.status,
      machine_count: state.machines.length,
    })

    ready.value = true
    browserToken.value = ''
    void connectRuntime()
  } catch (error) {
    startupError.value = errorText(error)
  } finally {
    initializing = false
    loading.value = false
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
  if (native)
    unlisten = await listen<BackendStatus>('backend-status', (event) => {
      backendStatus.value = event.payload
      if (event.payload.phase === 'failed' || event.payload.phase === 'stopped') {
        disconnectRuntime()
        ready.value = false
        startupError.value = event.payload.message
      }
    })
  await initializeConnection()
})
onBeforeUnmount(() => {
  disposed = true
  unlisten?.()
  disconnectRuntime()
})
</script>
<template>
  <div class="app-shell">
    <aside id="sidebar-navigation" class="sidebar" :class="{ 'mobile-open': mobileMenu }">
      <a href="#/" class="brand" @click="mobileMenu = false"
        ><span class="brand-mark"><span></span><span></span></span
        ><span>Belt<span class="brand-light">Vision</span><small>皮带视觉检测系统</small></span></a
      >
      <div class="nav-section-label">工作空间</div>
      <nav aria-label="主导航">
        <RouterLink
          v-for="item in navigation"
          :key="item.path"
          :to="item.path"
          class="nav-link"
          :class="{ active: route.path === item.path }"
          @click="mobileMenu = false"
          ><component :is="item.icon" :size="19" /><span>{{ item.label }}</span
          ><span v-if="route.path === item.path" class="nav-active-dot"></span
        ></RouterLink>
      </nav>
      <div class="sidebar-bottom">
        <div class="system-signature">
          <span class="status-dot" :class="{ online: connection === 'connected' }"></span
          ><span
            >本地检测工作站<small>{{ native ? '桌面运行环境' : '浏览器调试环境' }}</small></span
          >
        </div>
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
          <div class="page-heading-status">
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
          v-if="!ready"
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
          <Transition name="page" :css="route.path !== '/'">
            <KeepAlive><component :is="Component" /></KeepAlive>
          </Transition>
        </RouterView>
      </main>
      <footer class="workspace-footer">
        <span>每一轮测量，都有迹可循。</span><span>本地处理 · 实时同步</span>
      </footer>
    </div>
    <Transition name="notice">
      <div v-if="backendStatus.phase === 'stopping'" class="shutdown-banner" role="status">
        <LoaderCircle class="spin" :size="18" />正在完成测量与设备清理，请保持窗口开启。{{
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

/* 页面立即挂载，只轻淡入新内容，不等待旧页面退场。 */
.page-enter-active {
  transition: opacity var(--motion-press) var(--motion-ease);
}
.page-enter-from {
  opacity: 0.85;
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
