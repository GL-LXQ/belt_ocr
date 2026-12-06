import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { nextTick } from 'vue'
import { ElMessage } from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import App from './App.vue'
import HistoryView from './views/HistoryView.vue'
import AbnormalView from './views/AbnormalView.vue'
import MachinesView from './views/MachinesView.vue'
import CameraDebugView from './views/CameraDebugView.vue'
import ConfigurationView from './views/ConfigurationView.vue'
import OverviewView from './views/OverviewView.vue'
import { overviewFixture } from './testOverview'
import {
  applySnapshot,
  connectRuntime,
  connection,
  disconnectRuntime,
  lastUpdate,
  runtime,
  monitoringRequestPending,
  runtimeError,
  startModelReview,
} from './composables/useRuntime'
import type { BackendStatus, GpuMemoryUsage, RuntimeMachine, Snapshot } from './lib/types'

// 只替换原生进程和实时流边界，保留真实路由、页面和快照更新。
const native = vi.hoisted(() => ({
  isTauri: vi.fn(),
  invoke: vi.fn(),
  listen: vi.fn(),
  unlisten: vi.fn(),
}))
vi.mock('@tauri-apps/api/core', () => ({ isTauri: native.isTauri, invoke: native.invoke }))
vi.mock('@tauri-apps/api/event', () => ({ listen: native.listen }))
vi.mock('./composables/useRuntime', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./composables/useRuntime')>()
  return {
    ...actual,
    connectRuntime: vi.fn(async () => {
      actual.connection.value = 'connected'
    }),
    disconnectRuntime: vi.fn(actual.disconnectRuntime),
  }
})

const routes = [
  {
    path: '/overview',
    component: OverviewView,
    meta: { title: '数据总览', eyebrow: 'DETECTION OVERVIEW' },
  },
  {
    path: '/history',
    component: HistoryView,
    meta: { title: '历史记录', eyebrow: 'CYCLE ARCHIVE' },
  },
  {
    path: '/abnormal',
    component: AbnormalView,
    meta: { title: '异常事件', eyebrow: 'EVENT TRACEABILITY' },
  },
  {
    path: '/camera-debug',
    component: CameraDebugView,
    meta: { title: '调试相机', eyebrow: 'CAMERA DEBUG' },
  },
  {
    path: '/machines',
    component: MachinesView,
    meta: { title: '机器管理', eyebrow: 'CONNECTED EQUIPMENT' },
  },
  {
    path: '/configuration',
    component: ConfigurationView,
    meta: { title: '系统配置', eyebrow: 'SYSTEM PREFERENCES' },
  },
]
const mountedApps: VueWrapper[] = []
let backendStatus: BackendStatus
let publishBackendStatus: (event: { payload: BackendStatus }) => void
let snapshot: Snapshot
let gpuMemory: GpuMemoryUsage
let gpuMemoryFailure = false
let gpuMemoryRequestHandler: (() => Promise<Response>) | null = null
let gpuMemoryRequestSignal: AbortSignal | undefined
let fetchMock: ReturnType<typeof vi.fn>

/**
 * 挂载共享外壳与当前路由的真实页面。
 * Args:
 *   path: 首次进入的页面路径。
 * Returns:
 *   {
 *     wrapper: VueWrapper, // 可查询真实 DOM 的外壳
 *     router: Router, // 可操作前进和返回的内存路由
 *   }
 */
async function mountApp(path = '/') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', redirect: '/overview' },
      { path: '/realtime', redirect: '/overview' },
      ...routes,
    ],
  })
  await router.push(path)
  await router.isReady()
  const wrapper = mount(App, { attachTo: document.body, global: { plugins: [router] } })
  mountedApps.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  // 重置每次挂载使用的原生服务状态和运行快照。
  vi.clearAllMocks()
  native.isTauri.mockReturnValue(true)
  backendStatus = { phase: 'ready', message: '本地服务已就绪', retryAllowed: false }
  snapshot = {
    status: 'stopped',
    running: false,
    failure: '',
    failure_summary: '',
    cleanup_failed: false,
    started_at: null,
    sequence: 1,
    machines: [],
    cycles: [],
  }
  gpuMemory = { available: true, used_gb: 4.8, total_gb: 8, peak_gb: 4.8 }
  gpuMemoryFailure = false
  gpuMemoryRequestHandler = null
  gpuMemoryRequestSignal = undefined
  runtime.value = null
  connection.value = 'closed'
  monitoringRequestPending.value = false
  runtimeError.value = ''

  // 记录原生状态订阅，并模拟已就绪服务的连接参数。
  native.listen.mockImplementation(async (_event, callback) => {
    publishBackendStatus = callback
    return native.unlisten
  })
  native.invoke.mockImplementation(async (command: string) => {
    if (command === 'get_backend_status') return backendStatus
    if (command === 'get_backend_connection')
      return { baseUrl: 'http://127.0.0.1:8765', token: 'shell-test-token' }
    if (command === 'retry_backend') {
      backendStatus = { phase: 'ready', message: '本地服务已就绪', retryAllowed: false }
      return
    }
    throw new Error(`未配置原生命令：${command}`)
  })

  // 给各页面的查询准备测试数据。
  fetchMock = vi.fn(async (input: string, options?: RequestInit) => {
    const url = new URL(input, 'http://127.0.0.1:8765')
    if (url.pathname === '/api/v1/system/gpu-memory') {
      gpuMemoryRequestSignal = options?.signal ?? undefined
      if (gpuMemoryRequestHandler) return gpuMemoryRequestHandler()
      if (gpuMemoryFailure) throw new Error('GPU 查询失败')
      return new Response(JSON.stringify({ success: true, data: gpuMemory, message: '' }))
    }
    const responses: Record<string, unknown> = {
      '/api/v1/state': snapshot,
      '/api/v1/overview': overviewFixture('today', true),
      '/api/v1/records/summary': { recognition_count: 0, pending_review_count: 0 },
      '/api/v1/records/machines': { machines: [] },
      '/api/v1/records': {
        records: [],
        page: 1,
        page_size: Number(url.searchParams.get('page_size')),
        total: 0,
        total_pages: 1,
      },
      '/api/v1/camera-debug/devices': {
        devices: [],
        configured_size: [640, 480],
        default_exposure: -6,
        directory: '/samples',
      },
      '/api/v1/machines': { machines: [] },
      '/api/v1/abnormal-events/machines': { machine_ids: [] },
      '/api/v1/abnormal-events': {
        events: [],
        latest_event_id: 0,
        has_new_pending_events: false,
        page: 1,
        page_size: 20,
        total: 0,
        total_pages: 1,
      },
      '/api/v1/configuration': { settings: {}, revision: 'shell-test' },
      '/api/v1/system/disk-status': {
        available: true,
        volume: 'D:',
        total_bytes: 100_000_000_000,
        used_bytes: 21_400_000_000,
        free_bytes: 78_600_000_000,
        status: 'normal',
      },
    }
    if (!(url.pathname in responses)) throw new Error(`未配置接口：${url.pathname}`)
    return new Response(
      JSON.stringify({ success: true, data: responses[url.pathname], message: '' }),
    )
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.useRealTimers()
  mountedApps.splice(0).forEach((wrapper) => wrapper.unmount())
  ElMessage.closeAll()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('共享页面标题和导航', () => {
  it('公共内容区保留统一间距，浅色单顶栏固定 48px，总览页占满下方视口', () => {
    const stylesheet = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
    const appSource = readFileSync(resolve(process.cwd(), 'src/App.vue'), 'utf8')
    expect(stylesheet).toContain('padding: 18px 24px 24px')
    expect(stylesheet).toContain('@media (max-width: 680px)')
    expect(stylesheet).toContain('.app-topbar')
    expect(stylesheet).toContain('height: 48px')
    expect(stylesheet).toContain('.page-heading')
    expect(appSource).toContain('<ElMain id="main-content"')
    expect(appSource).toContain('.overview-workspace .main-content')
  })

  it.each(routes)('$path 只显示一个页面主标题，不渲染路由中的 eyebrow 文字', async (route) => {
    const { wrapper } = await mountApp(route.path)

    // 验证真实页面已挂载，顶栏原样承载显存、磁盘、监测与连接状态。
    expect(wrapper.findComponent(route.component).exists()).toBe(true)
    expect(wrapper.findAll('h1')).toHaveLength(1)
    expect(wrapper.get('h1').text()).toBe(route.meta.title)
    expect(wrapper.get('.app-topbar .monitoring-status').text()).toBe('监测未运行')
    expect(wrapper.get('.app-topbar .connection-status').text()).toBe('实时连接')
    const gpuMemory = wrapper.find('.gpu-memory-status')
    expect(gpuMemory.exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)
    if (route.path === '/overview') {
      expect(gpuMemory.text()).toContain('4.8 / 8 GB')
      expect(wrapper.find('.gpu-memory-demo').exists()).toBe(false)
      expect(
        fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
      ).toHaveLength(1)
      expect(wrapper.get('.app-topbar .page-heading-status').element.firstElementChild).toBe(
        gpuMemory.element,
      )
    }

    // 路由 meta 中遗留的 eyebrow 英文文字不再渲染。
    expect(wrapper.find('.page-heading .eyebrow').exists()).toBe(false)
    expect(wrapper.text()).not.toContain(route.meta.eyebrow)
  })

  it('访问旧路径 /realtime 自动重定向到 /overview，导航共 6 项不含实时监测', async () => {
    const { wrapper, router } = await mountApp('/realtime')
    expect(router.currentRoute.value.path).toBe('/overview')
    expect(wrapper.findComponent(OverviewView).exists()).toBe(true)
    const navLabels = wrapper.findAll('.topbar-nav-btn').map((item) => item.text())
    expect(navLabels).toHaveLength(6)
    expect(navLabels).not.toContain('实时监测')
  })

  it('GPU 和磁盘状态组件在页面切换时保持显示', async () => {
    const { wrapper, router } = await mountApp('/overview')
    expect(wrapper.find('.gpu-memory-status').exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)

    await router.push('/history')
    await flushPromises()
    expect(wrapper.find('.gpu-memory-status').exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)
    expect(wrapper.find('.monitoring-status').exists()).toBe(true)
    expect(wrapper.find('.connection-status').exists()).toBe(true)

    await router.push('/machines')
    await flushPromises()
    expect(wrapper.find('.gpu-memory-status').exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)
    expect(wrapper.find('.monitoring-status').exists()).toBe(true)
    expect(wrapper.find('.connection-status').exists()).toBe(true)
  })

  it('通过顶栏切换所有页面，返回和前进同步主标题与选中项', async () => {
    const { wrapper, router } = await mountApp()
    expect(router.currentRoute.value.path).toBe('/overview')
    expect(wrapper.findComponent(OverviewView).exists()).toBe(true)
    expect(wrapper.get('.topbar-nav-btn.active').text()).toBe('数据总览')
    expect(wrapper.findAll('.topbar-nav-btn')).toHaveLength(routes.length)

    // 逐个点击真实顶栏导航按钮，不直接修改路由状态。
    for (const route of routes) {
      await wrapper.get(`.topbar-nav-btn[data-navigation-path="${route.path}"]`).trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.path).toBe(route.path)
      expect(wrapper.get('h1').text()).toBe(route.meta.title)
      expect(wrapper.findAll('.topbar-nav-btn.active')).toHaveLength(1)
      expect(wrapper.get('.topbar-nav-btn.active').text()).toBe(route.meta.title)
    }

    // 返回与前进不重复创建标题或重启实时连接。
    router.back()
    await flushPromises()
    expect(wrapper.get('h1').text()).toBe('机器管理')
    expect(wrapper.get('.topbar-nav-btn.active').text()).toBe('机器管理')
    router.forward()
    await flushPromises()
    expect(wrapper.get('h1').text()).toBe('系统配置')
    expect(wrapper.findAll('h1')).toHaveLength(1)
    expect(connectRuntime).toHaveBeenCalledTimes(1)
  })

  it('顶栏品牌入口可返回数据总览页', async () => {
    const { wrapper, router } = await mountApp('/machines')
    const brand = wrapper.get('a.topbar-brand')
    expect(brand.attributes('href')).toBe('/')
    await brand.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/overview')
    expect(wrapper.get('.topbar-nav-btn.active').text()).toBe('数据总览')
  })

  it('快速来回导航立即切换页面并保留筛选草稿，不等待退场', async () => {
    const { wrapper, router } = await mountApp('/history')
    const historyElement = wrapper.findComponent(HistoryView).element
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('未提交的筛选')

    // 连续切页仍使用缓存实例，页面和标题始终对应最后一次导航。
    for (const path of ['/abnormal', '/history', '/machines', '/history']) {
      await router.push(path)
      await flushPromises()
      expect(wrapper.get('h1').text()).toBe(router.currentRoute.value.meta.title)
    }
    expect(wrapper.findComponent(HistoryView).element).toBe(historyElement)
    expect(wrapper.get<HTMLInputElement>('input[aria-label="搜索识别文字"]').element.value).toBe(
      '未提交的筛选',
    )
    expect(connectRuntime).toHaveBeenCalledTimes(1)

    // 新页面立即替换旧页面，缓存页不保留在可点击的外壳内。
    expect(wrapper.get('.route-viewport').element.children).toHaveLength(1)
    expect(wrapper.findComponent(AbnormalView).exists()).toBe(false)
    expect(wrapper.findComponent(MachinesView).exists()).toBe(false)
    const source = readFileSync(resolve(process.cwd(), 'src/App.vue'), 'utf8')
    expect(source).toContain(
      '<RouteViewport :route-key="route.path" :live="route.path === \'/overview\'">',
    )
    expect(source).not.toContain('mode="out-in"')
    expect(source).not.toContain('.page-leave-active')
  })

  it('切页分别保存文档与缓存页内部滚动，返回时不覆盖筛选草稿', async () => {
    vi.stubGlobal('scrollY', 0)
    vi.stubGlobal('scrollX', 0)
    const scrollTo = vi.fn((position: ScrollToOptions) => {
      vi.stubGlobal('scrollY', position.top ?? 0)
      vi.stubGlobal('scrollX', position.left ?? 0)
    })
    vi.stubGlobal('scrollTo', scrollTo)
    const { wrapper, router } = await mountApp('/history')
    const history = wrapper.findComponent(HistoryView).element as HTMLElement
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('保持这个草稿')
    history.scrollTop = 72
    history.scrollLeft = 18
    vi.stubGlobal('scrollY', 340)

    // 首次进入其他页面显示起点，旧页面仍保存自身滚动位置。
    await router.push('/configuration')
    await flushPromises()
    expect(scrollTo).toHaveBeenLastCalledWith({ left: 0, top: 0, behavior: 'instant' })
    history.scrollTop = 0
    history.scrollLeft = 0
    vi.stubGlobal('scrollY', 120)

    // 浏览器返回复用原实例，并恢复不同页面各自的滚动位置。
    router.back()
    await flushPromises()
    expect(wrapper.findComponent(HistoryView).element).toBe(history)
    expect(history.scrollTop).toBe(72)
    expect(history.scrollLeft).toBe(18)
    expect(scrollTo).toHaveBeenLastCalledWith({ left: 0, top: 340, behavior: 'instant' })
    expect(wrapper.get<HTMLInputElement>('input[aria-label="搜索识别文字"]').element.value).toBe(
      '保持这个草稿',
    )
    router.forward()
    await flushPromises()
    expect(scrollTo).toHaveBeenLastCalledWith({ left: 0, top: 120, behavior: 'instant' })
  })

  it('顶栏保留监测启停与连接重连状态', async () => {
    const { wrapper } = await mountApp('/machines')
    const status = wrapper.get('.app-topbar')
    expect(status.get('.monitoring-status').text()).toBe('监测未运行')

    // 运行快照更新后，监测状态与指示点同步变化。
    applySnapshot({ ...snapshot, sequence: 2, running: true, status: 'running' })
    await nextTick()
    expect(status.get('.monitoring-status').text()).toBe('监测已启动')
    expect(status.get('.monitoring-status').classes()).toContain('is-active')

    // 重连期间继续显示上次监测状态和当前连接状态。
    connection.value = 'reconnecting'
    await nextTick()
    expect(status.get('.connection-status').text()).toBe('正在重连')
    expect(status.get('.connection-status').classes()).toContain('is-pending')
    expect(status.get('.monitoring-status').text()).toBe('监测已启动')

    // 新快照和连接恢复后，不保留过期的状态文字。
    applySnapshot({ ...snapshot, sequence: 3 })
    connection.value = 'connected'
    await nextTick()
    expect(status.get('.monitoring-status').text()).toBe('监测未运行')
    expect(status.get('.connection-status').text()).toBe('实时连接')
    expect(status.get('.connection-status').classes()).not.toContain('is-pending')
  })
})

describe('GPU 显存实时刷新', () => {
  it('进入总览页后立即读取真实显存数据', async () => {
    const { wrapper } = await mountApp('/overview')
    const gpuRequests = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith('/system/gpu-memory'),
    )

    expect(gpuRequests).toHaveLength(1)
    expect(wrapper.get('.gpu-memory-status').text()).toContain('4.8 / 8 GB')
    expect(wrapper.get('.gpu-memory-status').text()).toContain('60%')
    expect(wrapper.find('.gpu-memory-demo').exists()).toBe(false)
  })

  it('每次请求完成后约一秒刷新下一次显存数据', async () => {
    vi.useFakeTimers()
    const { wrapper } = await mountApp('/overview')
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(1)

    gpuMemory = { available: true, used_gb: 6, total_gb: 8, peak_gb: 6.4 }
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()

    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(2)
    expect(wrapper.get('.gpu-memory-status').text()).toContain('6 / 8 GB')
    expect(wrapper.get('.gpu-memory-status').text()).toContain('75%')
  })

  it('GPU 不可用或接口失败时清除显存数据且不影响监测状态', async () => {
    vi.useFakeTimers()
    const { wrapper, router } = await mountApp('/overview')
    expect(wrapper.get('.gpu-memory-status').text()).toContain('4.8 / 8 GB')

    gpuMemoryFailure = true
    await vi.advanceTimersByTimeAsync(1000)
    await flushPromises()
    expect(wrapper.get('.gpu-memory-status .status-value').text()).toBe('--')
    expect(wrapper.get('.monitoring-status').text()).toBe('监测未运行')
    expect(runtimeError.value).toBe('')

    await router.push('/history')
    gpuMemoryFailure = false
    gpuMemory = { available: false, used_gb: null, total_gb: null, peak_gb: null }
    await flushPromises()
    await router.push('/overview')
    await flushPromises()
    expect(wrapper.get('.gpu-memory-status .status-value').text()).toBe('--')
  })

  it('切换页面后继续轮询且不重复创建任务', async () => {
    vi.useFakeTimers()
    const { wrapper, router } = await mountApp('/overview')
    const initialCount = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith('/system/gpu-memory'),
    ).length

    await router.push('/history')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(2000)
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(initialCount + 2)
    expect(wrapper.find('.gpu-memory-status').exists()).toBe(true)

    await router.push('/overview')
    await flushPromises()
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(initialCount + 2)
  })

  it('连接断开时停止并清空，连接恢复后重新读取', async () => {
    vi.useFakeTimers()
    const { wrapper } = await mountApp('/overview')
    connection.value = 'reconnecting'
    await nextTick()
    expect(wrapper.get('.gpu-memory-status .status-value').text()).toBe('--')
    const disconnectedCount = fetchMock.mock.calls.filter(([url]) =>
      String(url).endsWith('/system/gpu-memory'),
    ).length
    await vi.advanceTimersByTimeAsync(2000)
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(disconnectedCount)

    connection.value = 'connected'
    await flushPromises()
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(disconnectedCount + 1)
  })

  it('未完成请求期间不发送重复请求，过期结果不覆盖清空状态', async () => {
    vi.useFakeTimers()
    let resolveGpuRequest!: (response: Response) => void
    gpuMemoryRequestHandler = () =>
      new Promise<Response>((resolve) => {
        resolveGpuRequest = resolve
      })
    const { wrapper } = await mountApp('/overview')
    await flushPromises()
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(3000)
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(1)

    connection.value = 'reconnecting'
    await nextTick()
    resolveGpuRequest(
      new Response(
        JSON.stringify({
          success: true,
          data: { available: true, used_gb: 7, total_gb: 8, peak_gb: 7 },
          message: '',
        }),
      ),
    )
    await flushPromises()
    expect(wrapper.get('.gpu-memory-status .status-value').text()).toBe('--')
  })

  it('组件卸载时取消未完成请求并清理定时任务', async () => {
    vi.useFakeTimers()
    gpuMemoryRequestHandler = () => new Promise<Response>(() => {})
    const { wrapper } = await mountApp('/overview')
    await flushPromises()
    expect(gpuMemoryRequestSignal?.aborted).toBe(false)

    wrapper.unmount()
    mountedApps.splice(mountedApps.indexOf(wrapper), 1)
    expect(gpuMemoryRequestSignal?.aborted).toBe(true)
    await vi.advanceTimersByTimeAsync(2000)
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(1)
  })
})

describe('共享外壳连接生命周期', () => {
  it('连接表单连续提交只发送一次请求，处理中状态不依赖动画', async () => {
    native.isTauri.mockReturnValue(false)
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ success: false, message: '访问令牌无效', data: {} }), {
        status: 401,
      }),
    )
    const { wrapper } = await mountApp('/history')
    let finishConnection!: (response: Response) => void
    fetchMock.mockImplementationOnce(
      () => new Promise<Response>((resolve) => (finishConnection = resolve)),
    )
    const form = wrapper.get('.connection-form').element

    // 在下一次 DOM 更新前重复提交，仍然只有一个正在进行的连接。
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await nextTick()
    expect(wrapper.get('.startup-panel').attributes('aria-busy')).toBe('true')
    expect(wrapper.find('.startup-panel [role="status"]').exists()).toBe(true)
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/state'))).toHaveLength(2)

    // 实际请求完成后立即进入页面，没有最低等待时间。
    finishConnection(new Response(JSON.stringify({ success: true, data: snapshot, message: '' })))
    await flushPromises()
    expect(wrapper.find('.startup-panel').exists()).toBe(false)
    expect(wrapper.findComponent(HistoryView).exists()).toBe(true)
    expect(connectRuntime).toHaveBeenCalledTimes(1)
  })

  it('卸载后到达的初始快照不会重新连接实时流', async () => {
    let finishConnection!: (response: Response) => void
    fetchMock.mockImplementationOnce(
      () => new Promise<Response>((resolve) => (finishConnection = resolve)),
    )
    const { wrapper } = await mountApp('/machines')
    expect(wrapper.get('.startup-panel').attributes('aria-busy')).toBe('true')
    wrapper.unmount()
    mountedApps.splice(mountedApps.indexOf(wrapper), 1)

    // 连接面板关闭后，迟到结果不更新已经释放的运行状态。
    finishConnection(new Response(JSON.stringify({ success: true, data: snapshot, message: '' })))
    await flushPromises()
    expect(runtime.value).toBeNull()
    expect(connectRuntime).not.toHaveBeenCalled()
  })

  it('总览页连接前后保留同一顶栏与公共内容容器', async () => {
    backendStatus = { phase: 'failed', message: '本地服务尚未启动', retryAllowed: true }
    const { wrapper } = await mountApp('/overview')
    const topbar = wrapper.get('.app-topbar').element
    const content = wrapper.get('main.main-content').element
    expect(wrapper.get('h1').text()).toBe('数据总览')
    expect(wrapper.find('.overview-workspace').exists()).toBe(false)

    // 连接成功开启总览全视口布局，保留单顶栏和公共内容容器。
    await wrapper.get('.startup-panel button').trigger('click')
    await flushPromises()
    expect(wrapper.findComponent(OverviewView).exists()).toBe(true)
    expect(wrapper.find('.overview-workspace').exists()).toBe(true)
    expect(wrapper.get('.app-topbar').element).toBe(topbar)
    expect(wrapper.get('main.main-content').element).toBe(content)
    expect(wrapper.get('h1').text()).toBe('数据总览')

    // 后端退出时恢复连接面板，顶栏和内容容器仍使用原有公共结构。
    publishBackendStatus({
      payload: { phase: 'failed', message: '后端已退出', retryAllowed: true },
    })
    await flushPromises()
    expect(wrapper.find('.overview-workspace').exists()).toBe(false)
    expect(wrapper.get('.app-topbar').element).toBe(topbar)
    expect(wrapper.get('main.main-content').element).toBe(content)
    expect(wrapper.findAll('h1')).toHaveLength(1)
  })

  it('浏览器连接失败后保留令牌表单，重试成功进入当前页面', async () => {
    native.isTauri.mockReturnValue(false)
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ success: false, message: '访问令牌无效', data: {} }), {
        status: 401,
      }),
    )
    const { wrapper } = await mountApp('/history')
    expect(wrapper.get('h1').text()).toBe('历史记录')
    expect(wrapper.get('.connection-status').text()).toBe('等待本地服务')
    expect(wrapper.get('.startup-panel').text()).toContain('访问令牌无效')
    expect(wrapper.findComponent(HistoryView).exists()).toBe(false)

    // 表单提交使用本次输入的测试令牌，成功后移除连接表单。
    await wrapper.get('input[type="password"]').setValue('browser-shell-test-token')
    await wrapper.get('.connection-form').trigger('submit')
    await flushPromises()
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/state',
      expect.objectContaining({ headers: { Authorization: 'Bearer browser-shell-test-token' } }),
    )
    expect(wrapper.find('.startup-panel').exists()).toBe(false)
    expect(wrapper.findComponent(HistoryView).exists()).toBe(true)
    expect(wrapper.get('.connection-status').text()).toBe('实时连接')
    expect(connectRuntime).toHaveBeenCalledTimes(1)
  })

  it('后端退出后可按允许状态重启，并重新初始化实时连接', async () => {
    backendStatus = { phase: 'failed', message: '后端已退出', retryAllowed: true }
    const { wrapper } = await mountApp('/machines')
    expect(wrapper.get('.monitoring-status').text()).toBe('监测状态未知')
    expect(wrapper.get('.startup-panel').text()).toContain('后端已退出')
    expect(wrapper.get('.startup-panel button').attributes('disabled')).toBeUndefined()
    expect(connectRuntime).not.toHaveBeenCalled()

    // 用户重试后重新获取服务参数，再挂载原页面。
    await wrapper.get('.startup-panel button').trigger('click')
    await flushPromises()
    expect(native.invoke).toHaveBeenCalledWith('retry_backend')
    expect(native.invoke).toHaveBeenCalledWith('get_backend_connection')
    expect(wrapper.findComponent(MachinesView).exists()).toBe(true)
    expect(connectRuntime).toHaveBeenCalledTimes(1)
  })

  it.each(['failed', 'stopped'] as const)('%s 结束会话并关闭停止确认弹窗', async (phase) => {
    snapshot = { ...snapshot, status: 'running', running: true }
    const { wrapper } = await mountApp('/machines')
    await wrapper.get('.monitoring-action-btn').trigger('click')
    await flushPromises()
    expect(document.querySelector('.el-dialog')).not.toBeNull()
    expect(lastUpdate.value).toBeInstanceOf(Date)
    runtimeError.value = '旧会话错误'

    publishBackendStatus({ payload: { phase, message: '后端会话结束' } })
    await flushPromises()
    expect(runtime.value).toBeNull()
    expect(lastUpdate.value).toBeNull()
    expect(runtimeError.value).toBe('')
    expect(document.querySelector('.el-dialog')).toBeNull()
    expect(wrapper.get('.monitoring-status').text()).toBe('监测状态未知')
    expect(wrapper.get('.monitoring-status').classes()).toContain('is-idle')
  })

  it('失败事件断开实时流，后端仍存活时禁止重试', async () => {
    const { wrapper } = await mountApp('/machines')

    // 原生失败事件让页面回到连接面板，并保留当前主标题。
    publishBackendStatus({
      payload: { phase: 'failed', message: '正在等待旧进程退出', retryAllowed: false },
    })
    await flushPromises()
    expect(disconnectRuntime).toHaveBeenCalledTimes(1)
    expect(wrapper.get('h1').text()).toBe('机器管理')
    expect(wrapper.get('.connection-status').text()).toBe('等待本地服务')
    expect(wrapper.get('.startup-panel').text()).toContain('正在等待旧进程退出')
    expect(wrapper.get('.startup-panel button').attributes('disabled')).toBeDefined()
    expect(wrapper.findComponent(MachinesView).exists()).toBe(false)
  })

  it('显示后端清理提示，并在卸载时解除订阅和实时连接', async () => {
    const { wrapper } = await mountApp('/machines')
    publishBackendStatus({ payload: { phase: 'stopping', message: '正在保存周期结果' } })
    await nextTick()
    expect(wrapper.get('.shutdown-banner[role="alert"]').text()).toContain('正在保存周期结果')
    expect(wrapper.get('.shutdown-banner').text()).toContain('请保持窗口开启')

    // 卸载页面时关闭本次订阅与实时读取。
    wrapper.unmount()
    mountedApps.splice(mountedApps.indexOf(wrapper), 1)
    expect(native.unlisten).toHaveBeenCalledTimes(1)
    expect(disconnectRuntime).toHaveBeenCalledTimes(1)
  })
})

/**
 * 创建带真实拒收版本的机器快照。
 * Args:
 *   machineId: 机器编号。
 *   machineName: 实际配置名称。
 *   version: 本次运行拒收版本。
 * Returns:
 *   RuntimeMachine // 包含身份、相机、拒收版本和周期占用的机器快照
 */
function createWarningMachine(
  machineId: string,
  machineName: string,
  version: number,
): RuntimeMachine {
  return {
    id: machineId,
    machine_name: machineName,
    camera_serial: 'CAM-1',
    frequency_meter_serial: 'FREQ-1',
    enabled: true,
    camera_state: '相机已连接',
    camera_error: '',
    failure_reason: '',
    status: 'online',
    warning: '后台处理积压，本次启动未采集，请暂停换带',
    warning_version: version,
    active_cycle_id: null,
    waiting_cycle_reset: true,
    inflight_count: 2,
  }
}

describe('统一异常提醒与运行状态', () => {
  it('新增记录自动展开同一气泡，关闭后新记录再提醒，同步失败保留数量并显示错误', async () => {
    let events: {
      abnormal_event_id: number
      reason: string
      machine_id: string
      create_time: number
    }[] = []
    let failRead = false
    const defaultFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input: string, options?: RequestInit) => {
      const url = new URL(input)
      if (url.pathname !== '/api/v1/abnormal-events') return defaultFetch(input, options)
      if (failRead) throw new Error('异常查询超时')
      return new Response(
        JSON.stringify({
          success: true,
          data: {
            events,
            total: events.length,
            latest_event_id: Math.max(0, ...events.map((event) => event.abnormal_event_id)),
            has_new_pending_events: events.some(
              (event) => event.abnormal_event_id > Number(url.searchParams.get('after_event_id')),
            ),
          },
        }),
      )
    })
    snapshot = { ...snapshot, abnormal_events_revision: 0, abnormal_events_latest_id: 0 }
    const { wrapper } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    const trigger = wrapper.get('.abnormal-notifications-trigger')
    expect(wrapper.find('.abnormal-notifications-badge sup').exists()).toBe(false)

    // 新记录展开浮层，连续新增只更新同一个浮层节点。
    events = [{ abnormal_event_id: 1, reason: '同一原因', machine_id: '', create_time: 1791021600 }]
    applySnapshot({
      ...snapshot,
      sequence: 2,
      abnormal_events_revision: 1,
      abnormal_events_latest_id: 1,
    })
    await flushPromises()
    const popover = body.get('.abnormal-notifications-popover').element
    events = [{ ...events[0]!, abnormal_event_id: 2 }, ...events]
    applySnapshot({
      ...snapshot,
      sequence: 3,
      abnormal_events_revision: 2,
      abnormal_events_latest_id: 2,
    })
    await flushPromises()
    expect(body.get('.abnormal-notifications-popover').element).toBe(popover)
    expect(body.findAll('.notification-event')).toHaveLength(2)
    await body.get('[aria-label="关闭异常提醒"]').trigger('click')
    await flushPromises()
    expect(trigger.attributes('aria-expanded')).toBe('false')

    // 关闭后新编号可以重新展开，查询失败仍展示最后有效结果。
    events = [{ ...events[0]!, abnormal_event_id: 3 }, ...events]
    applySnapshot({
      ...snapshot,
      sequence: 4,
      abnormal_events_revision: 3,
      abnormal_events_latest_id: 3,
    })
    await flushPromises()
    expect(trigger.attributes('aria-expanded')).toBe('true')
    failRead = true
    applySnapshot({
      ...snapshot,
      sequence: 5,
      abnormal_events_revision: 4,
      abnormal_events_latest_id: 4,
    })
    await flushPromises()
    expect(trigger.attributes('aria-label')).toContain('3 条待处理，同步失败')
    expect(body.get('.abnormal-notifications-popover').text()).toContain('异常查询超时')
    expect(body.findAll('.notification-event')).toHaveLength(3)
  })

  it('运行故障和机器警告不生成重复事件，资源清理失败仍明确提示', async () => {
    snapshot = {
      ...snapshot,
      started_at: 'run-1',
      status: 'stopping',
      running: true,
      failure: '原始系统故障',
      failure_summary: 'OCR 识别超时',
      machines: [createWarningMachine('1', '一号机', 1)],
    }
    const { wrapper } = await mountApp('/machines')
    expect(wrapper.get('.monitoring-status').text()).toBe('正在停止')
    expect(wrapper.find('.runtime-alert').exists()).toBe(false)
    expect(document.querySelector('.el-dialog')).toBeNull()
    expect(wrapper.get('.abnormal-notifications-trigger').attributes('aria-label')).toContain(
      '0 条待处理',
    )

    // 清理成功后显示监测故障，实时连接和现有页面继续保留。
    applySnapshot({ ...snapshot, sequence: 2, status: 'failed', running: false })
    await flushPromises()
    expect(wrapper.get('.monitoring-status').text()).toBe('监测故障')
    expect(wrapper.get('.monitoring-status').classes()).toContain('is-fault')
    expect(wrapper.get('.connection-status').text()).toBe('实时连接')

    // 系统清理提示保留，不计入异常徽标。
    applySnapshot({
      ...snapshot,
      sequence: 3,
      status: 'failed',
      running: false,
      cleanup_failed: true,
    })
    await flushPromises()
    expect(wrapper.text()).toContain('资源释放失败，暂不可重新启动监测')
    expect(wrapper.get('.abnormal-notifications-trigger').attributes('aria-label')).toContain(
      '0 条待处理',
    )
  })

  it('历史记录静默显示总数，最多五条，按编号打开详情，处理成功立即同步', async () => {
    const history = Array.from({ length: 7 }, (_, index) => ({
      abnormal_event_id: 31 + index,
      machine_id: '1',
      reason: `异常原因 ${31 + index}`,
      create_time: 1791021600,
      update_time: 1791021600,
      handling_status: 'pending',
      cycle_id: null,
      event_type: null,
      event_id: null,
      detail: null,
      frequency_meter_serial: null,
      frequency_value_hz: null,
      capacity: null,
      occupied: null,
    }))
    const defaultFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input: string, options?: RequestInit) => {
      const url = new URL(input)
      if (!url.pathname.startsWith('/api/v1/abnormal-events')) return defaultFetch(input, options)
      const eventId = Number(url.pathname.split('/')[4])
      const event = history.find((entry) => entry.abnormal_event_id === eventId)
      if (options?.method === 'PUT' && event)
        event.handling_status = JSON.parse(String(options.body)).handling_status
      const pending = url.searchParams.get('handling_status') === 'pending'
      const events = pending
        ? history.filter((entry) => entry.handling_status === 'pending')
        : history
      const data = event
        ? { event }
        : url.pathname.endsWith('/machines')
          ? { machine_ids: ['1'] }
          : {
              events: events.slice(0, Number(url.searchParams.get('page_size')) || 20),
              total: events.length,
              latest_event_id: 37,
              has_new_pending_events: events.some(
                (entry) =>
                  entry.handling_status === 'pending' &&
                  entry.abnormal_event_id > Number(url.searchParams.get('after_event_id')),
              ),
              page: 1,
              page_size: 20,
              total_pages: 1,
            }
      return new Response(JSON.stringify({ success: true, data, message: '' }))
    })
    snapshot = { ...snapshot, machines: [createWarningMachine('1', '一号皮带机', 0)] }
    const { wrapper, router } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    const trigger = wrapper.get('.abnormal-notifications-trigger')
    expect(trigger.attributes('aria-label')).toContain('7 条待处理')
    expect(trigger.attributes('aria-expanded')).toBe('false')
    await trigger.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(body.findAll('.notification-event')).toHaveLength(5))
    expect(body.get('.notification-event').text()).toContain('一号皮带机')
    await body.get('.notification-event').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.event_id).toBe('31')
    expect(body.get('.abnormal-detail-reason').text()).toBe('异常原因 31')

    // 处理成功无需等待 SSE，真实机器警告保持原状态。
    const handlingButton = body
      .findAll('.abnormal-event-dialog button')
      .find((button) => button.text().includes('标记已处理'))!
    await handlingButton.trigger('click')
    await flushPromises()
    expect(trigger.attributes('aria-label')).toContain('6 条待处理')
    expect(runtime.value!.machines[0]!.warning).toContain('本次启动未采集')
    expect(body.get('.abnormal-detail-reason').text()).toBe('异常原因 31')
    await body.get('.abnormal-event-dialog .el-dialog__headerbtn').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.event_id).toBeUndefined()

    // 同一页面从气泡打开另一条记录，查看和关闭不提交处理状态。
    await trigger.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(body.findAll('.notification-event')).toHaveLength(5))
    expect(body.get('.notification-event').text()).toContain('异常原因 32')
    await body.get('.notification-event').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.event_id).toBe('32')
    expect(body.get('.abnormal-detail-reason').text()).toBe('异常原因 32')
    expect(fetchMock.mock.calls.filter(([, options]) => options?.method === 'PUT')).toHaveLength(1)
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/monitoring/'))).toBe(false)
  })

  it.each([
    ['starting', '正在启动'],
    ['running', '监测已启动'],
    ['stopping', '正在停止'],
    ['failed', '监测故障'],
    ['stopped', '监测未运行'],
  ] as const)('顶部 %s 按 status 独立显示', async (status, label) => {
    snapshot = { ...snapshot, status, running: true, started_at: 'run-1' }
    const { wrapper } = await mountApp('/machines')
    expect(wrapper.get('.monitoring-status').text()).toBe(label)
    expect(wrapper.find('.runtime-alert').exists()).toBe(false)
    expect(document.querySelector('.el-dialog')).toBeNull()
  })
})

describe('原生监听注册生命周期', () => {
  it('卸载后才完成注册的监听立即释放，且不再初始化连接', async () => {
    let finishListening!: (cleanup: () => void) => void
    native.listen.mockImplementationOnce(
      () =>
        new Promise<() => void>((resolve) => {
          finishListening = resolve
        }),
    )
    const { wrapper } = await mountApp('/machines')
    wrapper.unmount()
    mountedApps.splice(mountedApps.indexOf(wrapper), 1)

    // 监听注册迟到后立即释放，不留下原生命令或第二份订阅。
    finishListening(native.unlisten)
    await flushPromises()
    expect(native.unlisten).toHaveBeenCalledTimes(1)
    expect(native.listen).toHaveBeenCalledTimes(1)
    expect(native.invoke).not.toHaveBeenCalled()
    expect(connectRuntime).not.toHaveBeenCalled()
  })
})

describe('初始化请求生命周期', () => {
  it.each(['success', 'failure'])('后端退出后忽略迟到的 %s 初始快照', async (result) => {
    let finishState!: (response: Response) => void
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishState = resolve
        }),
    )
    const { wrapper } = await mountApp('/machines')
    const options = fetchMock.mock.calls[0]![1] as RequestInit
    publishBackendStatus({
      payload: { phase: 'failed', message: '后端已退出', retryAllowed: true },
    })
    await flushPromises()
    expect(options.signal?.aborted).toBe(true)
    expect(wrapper.get('.startup-panel').attributes('aria-busy')).toBe('false')

    // 迟到的成功或错误不能隐藏退出提示或恢复实时连接。
    finishState(
      result === 'success'
        ? new Response(JSON.stringify({ success: true, data: snapshot, message: '' }))
        : new Response('旧请求失败', { status: 503 }),
    )
    await flushPromises()
    expect(wrapper.find('.startup-panel').exists()).toBe(true)
    expect(wrapper.get('.startup-panel').text()).toContain('后端已退出')
    expect(connectRuntime).not.toHaveBeenCalled()
    expect(runtime.value).toBeNull()

    // 原请求结束后仍可通过现有入口重启服务。
    await wrapper.get('.startup-panel button').trigger('click')
    await flushPromises()
    expect(wrapper.find('.startup-panel').exists()).toBe(false)
    expect(connectRuntime).toHaveBeenCalledTimes(1)
  })

  it('后端退出后忽略迟到的原生就绪结果', async () => {
    let finishStatus!: (status: BackendStatus) => void
    native.invoke.mockImplementationOnce(
      () =>
        new Promise<BackendStatus>((resolve) => {
          finishStatus = resolve
        }),
    )
    const { wrapper } = await mountApp('/machines')
    publishBackendStatus({
      payload: { phase: 'failed', message: '后端已退出', retryAllowed: true },
    })

    // 旧状态返回就绪，也不能覆盖退出事件或开始读取连接参数。
    finishStatus({ phase: 'ready', message: '旧后端已就绪', retryAllowed: false })
    await flushPromises()
    expect(wrapper.get('.startup-panel').text()).toContain('后端已退出')
    expect(native.invoke).not.toHaveBeenCalledWith('get_backend_connection')
    expect(fetchMock).not.toHaveBeenCalled()
    expect(connectRuntime).not.toHaveBeenCalled()
  })

  it('卸载时取消仍在读取的初始快照', async () => {
    let finishState!: (response: Response) => void
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishState = resolve
        }),
    )
    const { wrapper } = await mountApp('/machines')
    const options = fetchMock.mock.calls[0]![1] as RequestInit
    wrapper.unmount()
    mountedApps.splice(mountedApps.indexOf(wrapper), 1)
    expect(options.signal?.aborted).toBe(true)

    // 模拟请求在取消后仍返回，不能重新应用旧快照。
    finishState(new Response(JSON.stringify({ success: true, data: snapshot, message: '' })))
    await flushPromises()
    expect(runtime.value).toBeNull()
    expect(connectRuntime).not.toHaveBeenCalled()
  })
})

it('旧初始化尚未结束时允许重试，新连接不被旧错误覆盖', async () => {
  let finishState!: (response: Response) => void
  fetchMock.mockImplementationOnce(
    () =>
      new Promise<Response>((resolve) => {
        finishState = resolve
      }),
  )
  const { wrapper } = await mountApp('/machines')
  publishBackendStatus({
    payload: { phase: 'failed', message: '后端已退出', retryAllowed: true },
  })
  await flushPromises()

  // 旧读取尚未完成时使用已有重试入口恢复连接。
  await wrapper.get('.startup-panel button').trigger('click')
  await flushPromises()
  expect(wrapper.find('.startup-panel').exists()).toBe(false)
  expect(connectRuntime).toHaveBeenCalledTimes(1)

  // 旧读取随后报错也不能覆盖新连接的页面或加载状态。
  finishState(new Response('旧请求失败', { status: 503 }))
  await flushPromises()
  expect(wrapper.find('.startup-panel').exists()).toBe(false)
  expect(wrapper.findComponent(MachinesView).exists()).toBe(true)
  expect(connectRuntime).toHaveBeenCalledTimes(1)
})

describe('全站顶栏启停监测与统一告警条', () => {
  it('顶栏支持直接启动与二次确认停止监测，请求期间防重且不覆盖较新快照', async () => {
    let finishStart!: (response: Response) => void
    let finishStop!: (response: Response) => void
    const defaultFetch = fetchMock.getMockImplementation()!
    fetchMock.mockImplementation(async (input: string, options?: RequestInit) => {
      const url = new URL(input, 'http://127.0.0.1:8765')
      if (url.pathname === '/api/v1/monitoring/start') {
        return new Promise<Response>((resolve) => {
          finishStart = resolve
        })
      }
      if (url.pathname === '/api/v1/monitoring/stop') {
        return new Promise<Response>((resolve) => {
          finishStop = resolve
        })
      }
      return defaultFetch(input, options)
    })

    const { wrapper } = await mountApp('/machines')
    const startBtn = () => wrapper.get('.monitoring-action-btn')
    expect(startBtn().text()).toContain('启动监测')

    // 连续点击只发一次启动请求，按钮切换为正在启动。
    await startBtn().trigger('click')
    await startBtn().trigger('click')
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/monitoring/start')),
    ).toHaveLength(1)
    expect(startBtn().text()).toContain('正在启动')
    expect(startBtn().attributes('aria-busy')).toBe('true')

    // SSE 推送更高序号快照后，旧接口响应不得倒退覆盖。
    applySnapshot({ ...snapshot, sequence: 5, status: 'running', running: true })
    await nextTick()
    finishStart(
      new Response(
        JSON.stringify({
          success: true,
          data: { ...snapshot, sequence: 2, status: 'starting', running: true },
          message: '',
        }),
      ),
    )
    await flushPromises()
    expect(runtime.value?.sequence).toBe(5)
    expect(startBtn().text()).toContain('停止监测')

    // 点击停止先弹二次确认，点继续监测不发请求；确认后才提交停止。
    await startBtn().trigger('click')
    await nextTick()
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/monitoring/stop')),
    ).toHaveLength(0)
    const body = new DOMWrapper(document.body)
    const cancelBtn = body
      .findAll('.el-dialog button')
      .find((button) => button.text() === '继续监测')!
    await cancelBtn.trigger('click')
    await flushPromises()
    expect(document.querySelector('.el-dialog')).toBeNull()

    await startBtn().trigger('click')
    await nextTick()
    const confirmBtn = body
      .findAll('.el-dialog button')
      .find((button) => button.text() === '停止监测')!
    await confirmBtn.trigger('click')
    await nextTick()
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/monitoring/stop')),
    ).toHaveLength(1)
    expect(startBtn().text()).toContain('正在停止')

    finishStop(
      new Response(
        JSON.stringify({
          success: true,
          data: { ...snapshot, sequence: 6, status: 'stopped', running: false },
          message: '',
        }),
      ),
    )
    await flushPromises()
    expect(startBtn().text()).toContain('启动监测')
  })

  it('监测冲突时停止预审，等待对应任务退出后由用户重新启动监测', async () => {
    const job = {
      job_id: 'model-job',
      status: 'running',
      source: 'automatic',
      total: 10,
      processed: 3,
      succeeded: 3,
      failed: 0,
      skipped: 0,
      error: '',
    } as const
    const defaultFetch = fetchMock.getMockImplementation()!
    snapshot = { ...snapshot, model_review: job }
    fetchMock.mockImplementation(async (input: string, options?: RequestInit) => {
      if (input.endsWith('/monitoring/start')) {
        return Response.json(
          {
            success: false,
            data: { blocker: 'model_review_active', snapshot },
            message: '大模型复核正在进行中。',
          },
          { status: 409 },
        )
      }
      if (input.endsWith('/model-review/stop')) {
        expect(JSON.parse(String(options?.body))).toEqual({ job_id: 'model-job' })
        return Response.json({
          success: true,
          data: { ...snapshot, sequence: 2, model_review: { ...job, status: 'stopping' } },
          message: '',
        })
      }
      return defaultFetch(input, options)
    })

    const { wrapper } = await mountApp('/machines')
    expect(wrapper.get('.model-review-control').text()).toContain('3 / 10')
    await wrapper.get('.monitoring-action-btn').trigger('click')
    await flushPromises()
    const body = new DOMWrapper(document.body)
    expect(body.get('.el-dialog__title').text()).toContain('大模型复核正在进行中')
    await body
      .findAll('.el-dialog button')
      .find((button) => button.text() === '停止大模型复核')!
      .trigger('click')
    await flushPromises()
    expect(body.get('.el-dialog__title').text()).toBe('正在停止大模型复核')
    expect(body.find('.el-dialog .el-dialog__headerbtn').exists()).toBe(false)
    expect(body.find('.el-dialog .el-progress').exists()).toBe(true)

    applySnapshot({ ...snapshot, sequence: 3, model_review: { ...job, status: 'idle' } })
    await flushPromises()
    expect(body.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.find('.model-review-control').exists()).toBe(false)
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/monitoring/start')),
    ).toHaveLength(1)
  })

  it('手动预审冲突时可以从弹窗停止正在启动的监测', async () => {
    const defaultFetch = fetchMock.getMockImplementation()!
    snapshot = {
      ...snapshot,
      status: 'starting',
      running: true,
      started_at: '2026-08-01T02:30:00Z',
    }
    fetchMock.mockImplementation(async (input: string, options?: RequestInit) => {
      if (input.endsWith('/model-review/start')) {
        return Response.json(
          {
            success: false,
            data: { blocker: 'monitoring_active', snapshot },
            message: '监测正在启动。',
          },
          { status: 409 },
        )
      }
      if (input.endsWith('/monitoring/stop')) {
        return Response.json({
          success: true,
          data: { ...snapshot, sequence: 2, status: 'stopping' },
          message: '',
        })
      }
      return defaultFetch(input, options)
    })

    const { wrapper } = await mountApp('/machines')
    expect(wrapper.get('.monitoring-action-btn').attributes('disabled')).toBeDefined()
    expect(await startModelReview(['cycle-1'])).toBe(false)
    await nextTick()
    const body = new DOMWrapper(document.body)
    expect(body.get('.el-dialog__title').text()).toContain('监测正在进行中')
    await body
      .findAll('.el-dialog button')
      .find((button) => button.text() === '停止监测')!
      .trigger('click')
    await flushPromises()
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/monitoring/stop')),
    ).toHaveLength(1)
    applySnapshot({ ...snapshot, sequence: 3, status: 'stopped', running: false })
    await flushPromises()
    expect(body.find('.el-dialog').exists()).toBe(false)
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/model-review/start')),
    ).toHaveLength(1)
  })

  it.each(['断开', '超时', '释放失败'])('停止途中发生%s时解除弹窗锁并保留原因', async (failure) => {
    vi.useFakeTimers()
    const job = {
      job_id: 'model-job',
      status: 'running',
      source: 'manual',
      total: 2,
      processed: 1,
      succeeded: 1,
      failed: 0,
      skipped: 0,
      error: '',
    } as const
    const defaultFetch = fetchMock.getMockImplementation()!
    snapshot = { ...snapshot, model_review: job }
    fetchMock.mockImplementation(async (input: string, options?: RequestInit) => {
      if (input.endsWith('/model-review/stop')) {
        return Response.json({
          success: true,
          data: { ...snapshot, sequence: 2, model_review: { ...job, status: 'stopping' } },
          message: '',
        })
      }
      return defaultFetch(input, options)
    })

    const { wrapper } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    await wrapper.get('.model-review-stop-btn').trigger('click')
    await body
      .findAll('.el-dialog button')
      .find((button) => button.text() === '停止大模型复核')!
      .trigger('click')
    await flushPromises()
    expect(body.find('.el-dialog .el-dialog__headerbtn').exists()).toBe(false)
    if (failure === '断开') connection.value = 'reconnecting'
    else if (failure === '超时') await vi.advanceTimersByTimeAsync(60_000)
    else {
      applySnapshot({
        ...snapshot,
        sequence: 3,
        model_review: { ...job, status: 'cleanup_failed', error: '显存释放失败' },
      })
    }
    await flushPromises()
    expect(body.get('.el-dialog .el-alert').text()).toContain(failure)
    expect(body.find('.el-dialog .el-dialog__headerbtn').exists()).toBe(true)
    await body
      .findAll('.el-dialog button')
      .find((button) => button.text() === '关闭')!
      .trigger('click')
    await flushPromises()
    expect(body.find('.el-dialog').exists()).toBe(false)
  })

  it('普通页与总览页统一展示 IO 断线、实时断连、监测故障与单机运行警告且不重复渲染', async () => {
    snapshot = {
      ...snapshot,
      status: 'failed',
      running: false,
      io_status: 'disconnected',
      failure: 'OCR 引擎异常',
      failure_summary: 'OCR 识别超时',
      machines: [createWarningMachine('1', '一号机', 1)],
    }
    const { wrapper, router } = await mountApp('/machines')
    expect(wrapper.findAll('.system-alert-stack')).toHaveLength(1)
    expect(wrapper.text()).toContain('IO 通信中断，正在重连')
    expect(wrapper.text()).toContain('监测故障：OCR 识别超时')
    expect(wrapper.text()).toContain('一号机：后台处理积压，本次启动未采集，请暂停换带')

    // 切到总览页后只由总览暗棚顶部渲染一份告警（保障原生全屏与 warRoom 可见）。
    connection.value = 'reconnecting'
    await router.push('/overview')
    await flushPromises()
    expect(wrapper.findAll('.system-alert-stack')).toHaveLength(1)
    expect(wrapper.get('.overview-stage .system-alert-stack').text()).toContain(
      'IO 通信中断，正在重连',
    )
    expect(wrapper.get('.overview-stage .system-alert-stack').text()).toContain(
      '实时连接中断，当前为最后一次同步状态',
    )
    expect(wrapper.get('.overview-stage .system-alert-stack').text()).toContain(
      '一号机：后台处理积压，本次启动未采集，请暂停换带',
    )
  })
})
