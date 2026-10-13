import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import App from './App.vue'
import RealtimeView from './views/RealtimeView.vue'
import HistoryView from './views/HistoryView.vue'
import AbnormalView from './views/AbnormalView.vue'
import MachinesView from './views/MachinesView.vue'
import ConfigurationView from './views/ConfigurationView.vue'
import OverviewView from './views/OverviewView.vue'
import {
  applySnapshot,
  connectRuntime,
  connection,
  disconnectRuntime,
  runtime,
  monitoringRequestPending,
  runtimeError,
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
    path: '/realtime',
    component: RealtimeView,
    meta: { title: '实时监测', eyebrow: 'LIVE OPERATIONS' },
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
    routes: [{ path: '/', redirect: '/overview' }, ...routes],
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

  // 为六个真实页面提供空列表，不访问硬件或业务数据。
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
      '/api/v1/records/summary': { recognition_count: 0, pending_review_count: 0 },
      '/api/v1/records/machines': { machines: [] },
      '/api/v1/records': {
        records: [],
        page: 1,
        page_size: Number(url.searchParams.get('page_size')),
        total: 0,
        total_pages: 1,
      },
      '/api/v1/machines': { machines: [] },
      '/api/v1/abnormal-events/machines': { machine_ids: [] },
      '/api/v1/abnormal-events': {
        events: [],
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
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('共享页面标题和导航', () => {
  it('公共内容区保留统一间距，实时页将剩余高度交给内部滚动', () => {
    const stylesheet = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
    const appSource = readFileSync(resolve(process.cwd(), 'src/App.vue'), 'utf8')
    expect(stylesheet).toContain('padding: 18px 24px 24px')
    expect(stylesheet).toContain('@media (max-width: 680px)')
    expect(stylesheet).toContain('.page-heading')
    expect(appSource).toContain('<ElMain id="main-content"')
    expect(appSource).toContain('.realtime-workspace .main-content')
  })

  it.each(routes)('$path 只显示一个页面主标题，不渲染路由中的 eyebrow 文字', async (route) => {
    const { wrapper } = await mountApp(route.path)

    // 验证真实页面已挂载，标题和必要状态集中在一个标题行。
    expect(wrapper.findComponent(route.component).exists()).toBe(true)
    expect(wrapper.findAll('h1')).toHaveLength(1)
    expect(wrapper.get('main > header h1').text()).toBe(route.meta.title)
    expect(wrapper.get('.page-heading .monitoring-status').text()).toBe('监测未运行')
    expect(wrapper.get('.page-heading .connection-status').text()).toBe('实时连接')
    const gpuMemory = wrapper.find('.gpu-memory-status')
    expect(gpuMemory.exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)
    if (route.path === '/realtime') {
      expect(gpuMemory.text()).toContain('4.8 / 8 GB')
      expect(gpuMemory.text()).toContain('4.8 / 8 GB')
      expect(wrapper.find('.gpu-memory-demo').exists()).toBe(false)
      expect(
        fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
      ).toHaveLength(1)
      expect(wrapper.get('.page-heading-status').element.firstElementChild).toBe(gpuMemory.element)
    }

    // 路由 meta 中遗留的 eyebrow 英文文字不再渲染。
    expect(wrapper.find('.page-heading .eyebrow').exists()).toBe(false)
    expect(wrapper.text()).not.toContain(route.meta.eyebrow)
  })

  it('GPU 和磁盘状态组件在页面切换时保持显示', async () => {
    const { wrapper, router } = await mountApp('/overview')
    expect(wrapper.find('.gpu-memory-status').exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)

    await router.push('/realtime')
    await flushPromises()
    expect(wrapper.find('.gpu-memory-status').exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)
    expect(wrapper.find('.monitoring-status').exists()).toBe(true)
    expect(wrapper.find('.connection-status').exists()).toBe(true)

    await router.push('/history')
    await flushPromises()
    expect(wrapper.find('.gpu-memory-status').exists()).toBe(true)
    expect(wrapper.find('.disk-status').exists()).toBe(true)
    expect(wrapper.find('.monitoring-status').exists()).toBe(true)
    expect(wrapper.find('.connection-status').exists()).toBe(true)
  })

  it('通过侧栏切换所有页面，返回和前进同步主标题与选中项', async () => {
    const { wrapper, router } = await mountApp()
    expect(router.currentRoute.value.path).toBe('/overview')
    expect(wrapper.findComponent(OverviewView).exists()).toBe(true)
    expect(wrapper.get('.el-menu-item.is-active').text()).toBe('数据总览')
    expect(wrapper.get('.el-menu').findAll('.el-menu-item')).toHaveLength(routes.length)

    // 逐个点击真实导航链接，不直接修改路由状态。
    for (const route of routes) {
      await wrapper.get(`.el-menu-item[data-navigation-path="${route.path}"]`).trigger('click')
      await flushPromises()
      expect(router.currentRoute.value.path).toBe(route.path)
      expect(wrapper.get('h1').text()).toBe(route.meta.title)
      expect(wrapper.findAll('.el-menu-item.is-active')).toHaveLength(1)
      expect(wrapper.get('.el-menu-item.is-active').text()).toBe(route.meta.title)
    }

    // 返回与前进不重复创建标题或重启实时连接。
    router.back()
    await flushPromises()
    expect(wrapper.get('h1').text()).toBe('机器管理')
    expect(wrapper.get('.el-menu-item.is-active').text()).toBe('机器管理')
    router.forward()
    await flushPromises()
    expect(wrapper.get('h1').text()).toBe('系统配置')
    expect(wrapper.findAll('h1')).toHaveLength(1)
    expect(connectRuntime).toHaveBeenCalledTimes(1)
  })

  it('移动导航可反复开关，并在遮罩、页面链接和品牌点击后收起', async () => {
    const { wrapper, router } = await mountApp()
    const toggle = wrapper.get('button[aria-label="打开导航"]')
    const sidebar = wrapper.get('#sidebar-navigation')
    expect(toggle.attributes('aria-controls')).toBe(sidebar.attributes('id'))
    expect(toggle.attributes('aria-expanded')).toBe('false')

    // 同一按钮重复点击可以展开和收起菜单。
    await toggle.trigger('click')
    expect(sidebar.classes()).toContain('mobile-open')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    await toggle.trigger('click')
    expect(sidebar.classes()).not.toContain('mobile-open')
    expect(wrapper.find('.sidebar-scrim').exists()).toBe(false)

    // 遮罩关闭后仍可重新打开并完成页面导航。
    await toggle.trigger('click')
    const overlay = wrapper.get('[aria-label="关闭导航"]')
    await overlay.trigger('mousedown')
    await overlay.trigger('mouseup')
    await overlay.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    await toggle.trigger('click')
    await wrapper.get('.el-menu-item[data-navigation-path="/machines"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/machines')
    expect(sidebar.classes()).not.toContain('mobile-open')
    expect(toggle.attributes('aria-expanded')).toBe('false')

    // 品牌入口保留首页链接，并在点击时收起菜单。
    await toggle.trigger('click')
    const brand = wrapper.get('a.brand')
    expect(brand.attributes('href')).toBe('/')
    await brand.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/overview')
    expect(sidebar.classes()).not.toContain('mobile-open')
    expect(wrapper.find('.sidebar-scrim').exists()).toBe(false)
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
      '<RouteViewport :route-key="route.path" :live="route.path === \'/realtime\'">',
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

  it('标题行保留监测启停与连接重连状态', async () => {
    const { wrapper } = await mountApp('/machines')
    const status = wrapper.get('.page-heading')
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
  it('进入实时页后立即读取真实显存数据', async () => {
    const { wrapper } = await mountApp('/realtime')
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
    const { wrapper } = await mountApp('/realtime')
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
    const { wrapper, router } = await mountApp('/realtime')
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
    await router.push('/realtime')
    await flushPromises()
    expect(wrapper.get('.gpu-memory-status .status-value').text()).toBe('--')
  })

  it('切换页面后继续轮询且不重复创建任务', async () => {
    vi.useFakeTimers()
    const { wrapper, router } = await mountApp('/realtime')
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

    await router.push('/realtime')
    await flushPromises()
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url).endsWith('/system/gpu-memory')),
    ).toHaveLength(initialCount + 2)
  })

  it('连接断开时停止并清空，连接恢复后重新读取', async () => {
    vi.useFakeTimers()
    const { wrapper } = await mountApp('/realtime')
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
    const { wrapper } = await mountApp('/realtime')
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
    const { wrapper } = await mountApp('/realtime')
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

  it('实时页连接前后保留同一标题与公共内容容器', async () => {
    backendStatus = { phase: 'failed', message: '本地服务尚未启动', retryAllowed: true }
    const { wrapper } = await mountApp('/realtime')
    const heading = wrapper.get('.page-heading').element
    const content = wrapper.get('main.main-content').element
    expect(wrapper.get('h1').text()).toBe('实时监测')
    expect(wrapper.find('.realtime-workspace').exists()).toBe(false)

    // 连接成功只开启实时高度布局，保留标题节点和公共内容容器。
    await wrapper.get('.startup-panel button').trigger('click')
    await flushPromises()
    expect(wrapper.findComponent(RealtimeView).exists()).toBe(true)
    expect(wrapper.find('.realtime-workspace').exists()).toBe(true)
    expect(wrapper.get('.page-heading').element).toBe(heading)
    expect(wrapper.get('main.main-content').element).toBe(content)

    // 后端退出时恢复连接面板，标题仍使用原有公共结构。
    publishBackendStatus({
      payload: { phase: 'failed', message: '后端已退出', retryAllowed: true },
    })
    await flushPromises()
    expect(wrapper.find('.realtime-workspace').exists()).toBe(false)
    expect(wrapper.get('.page-heading').element).toBe(heading)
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

describe('跨页面运行告警', () => {
  it('同一红色首因的短原因和清理诊断变化不生成新事件', async () => {
    snapshot = {
      ...snapshot,
      started_at: 'run-1',
      status: 'stopping',
      failure: '原始诊断',
      failure_summary: 'OCR 识别超时',
    }
    const { wrapper } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    await body.get('.dialog-actions .el-button--primary').trigger('click')
    await flushPromises()

    // 只更新简短原因和清理状态，核对同一故障不会再次弹窗。
    applySnapshot({
      ...snapshot,
      sequence: 2,
      cleanup_failed: true,
      failure_summary: 'OCR 初始化超时',
    })
    await flushPromises()
    expect(body.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.get('.runtime-alert').text()).toContain('OCR 初始化超时且资源释放失败')
  })

  it('多机合并并跨页保留，同事件重复快照和重连不重弹，成功周期不清除漏采历史', async () => {
    snapshot = {
      ...snapshot,
      started_at: 'run-1',
      status: 'running',
      running: true,
      machines: [
        createWarningMachine('1', '一号皮带机', 1),
        createWarningMachine('2', '二号皮带机', 1),
      ],
    }
    const { wrapper, router } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    expect(body.findAll('.el-dialog')).toHaveLength(1)
    expect(body.get('.el-dialog__title').text()).toBe('检测提醒')
    expect(body.get('.el-dialog').text()).toContain('一号皮带机、二号皮带机后台处理未完成')
    expect(body.get('.el-dialog').text()).not.toContain('OCR 忙')
    await body.get('.dialog-actions .el-button--primary').trigger('click')
    await flushPromises()

    // 确认后切页及重连保留漏采历史，不重复弹窗。
    await router.push('/history')
    await flushPromises()
    expect(wrapper.get('.runtime-alert').text()).toContain('本次监测有未采集记录')
    connection.value = 'reconnecting'
    applySnapshot({ ...snapshot, sequence: 20 })
    await nextTick()
    connection.value = 'connected'
    applySnapshot({ ...snapshot, sequence: 1 }, true)
    await flushPromises()
    expect(body.find('.el-dialog').exists()).toBe(false)

    // 容量释放和新周期成功均不表示原皮带已经补测。
    applySnapshot({
      ...snapshot,
      sequence: 2,
      machines: snapshot.machines.map((machine) => ({
        ...machine,
        warning: '',
        inflight_count: 0,
        waiting_cycle_reset: false,
      })),
      cycles: [
        {
          machine_id: '1',
          cycle_id: 'later-success',
          state: 'COMMITTED',
          onsite_phase_closed: true,
          stages: {},
          recognized_lines: [],
          final_frequency_hz: 50,
          start_time: null,
          finish_time: null,
          errors: [],
        },
      ],
    })
    await flushPromises()
    expect(wrapper.get('.runtime-alert').text()).toContain('本次监测有未采集记录')
    expect(body.find('.el-dialog').exists()).toBe(false)
    applySnapshot({
      ...snapshot,
      sequence: 3,
      status: 'starting',
      started_at: 'run-2',
      machines: [],
    })
    await flushPromises()
    expect(wrapper.find('.runtime-alert').exists()).toBe(false)
  })

  it('弹窗打开时合并新事件，确认后同文案的新版本再次提醒', async () => {
    snapshot = {
      ...snapshot,
      started_at: 'run-1',
      machines: [createWarningMachine('1', '一号机', 1)],
    }
    const { wrapper } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    applySnapshot({
      ...snapshot,
      sequence: 2,
      machines: [createWarningMachine('1', '一号机', 2), createWarningMachine('2', '二号机', 1)],
    })
    await flushPromises()
    expect(body.findAll('.el-dialog')).toHaveLength(1)
    expect(body.get('.el-dialog').text()).toContain('一号机、二号机后台处理未完成')
    await body.get('.dialog-actions .el-button--primary').trigger('click')
    await flushPromises()
    expect(wrapper.get('.runtime-alert').text()).toContain('本次监测有未采集记录')

    // 新版本只重新提醒有新拒收的机器。
    applySnapshot({
      ...snapshot,
      sequence: 3,
      machines: [createWarningMachine('1', '一号机', 2), createWarningMachine('2', '二号机', 2)],
    })
    await flushPromises()
    expect(body.findAll('.el-dialog')).toHaveLength(1)
    expect(body.get('.el-dialog').text()).toContain('二号机后台处理未完成')
    expect(body.get('.el-dialog').text()).not.toContain('一号机')
  })

  it('红色替换橙色，清理失败不重弹，starting 保留旧故障，新启动失败再次提醒', async () => {
    snapshot = {
      ...snapshot,
      started_at: 'run-1',
      machines: [createWarningMachine('1', '一号机', 1)],
    }
    const { wrapper, router } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    const failure = {
      ...snapshot,
      status: 'stopping' as const,
      running: true,
      failure: 'OCR execution 原始诊断 machine=1',
      failure_summary: 'OCR 识别超时',
    }
    applySnapshot({ ...failure, sequence: 2 })
    await flushPromises()
    expect(body.findAll('.el-dialog')).toHaveLength(1)
    expect(body.get('.el-dialog__title').text()).toBe('监测故障')
    expect(body.get('.el-dialog').text()).toContain(
      'OCR 识别超时，请暂停换带，待资源释放完成后重新启动监测。',
    )
    expect(body.get('.el-dialog').text()).not.toContain('后台处理未完成')
    expect(wrapper.get('.monitoring-status').text()).toBe('正在停止')
    await body.get('.dialog-actions .el-button--primary').trigger('click')
    await flushPromises()

    // 同一故障只更新红色提示，不再弹窗，也不补弹期间收到的机器提醒。
    applySnapshot({
      ...failure,
      sequence: 3,
      status: 'failed',
      cleanup_failed: true,
      machines: [createWarningMachine('1', '一号机', 2)],
    })
    await flushPromises()
    expect(body.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.get('.runtime-alert.error').text()).toContain(
      'OCR 识别超时且资源释放失败，暂不可重启，请暂停换带并查看异常。',
    )
    await router.push('/abnormal')
    await flushPromises()
    expect(wrapper.find('.runtime-alert.error').exists()).toBe(true)

    // 启动时保留旧故障提示，新一轮发生相同故障时仍需再次提醒。
    applySnapshot({
      ...snapshot,
      sequence: 4,
      started_at: 'run-2',
      status: 'starting',
      machines: [],
    })
    await flushPromises()
    expect(wrapper.find('.runtime-alert.error').exists()).toBe(true)
    expect(body.find('.el-dialog').exists()).toBe(false)
    applySnapshot({ ...failure, sequence: 5, started_at: 'run-2', status: 'failed', machines: [] })
    await flushPromises()
    expect(body.findAll('.el-dialog')).toHaveLength(1)
    await body.get('.dialog-actions .el-button--primary').trigger('click')
    await flushPromises()

    // 只有后续运行真正 running 才移除旧红条。
    applySnapshot({
      ...snapshot,
      sequence: 6,
      started_at: 'run-3',
      status: 'starting',
      machines: [],
    })
    await flushPromises()
    expect(wrapper.find('.runtime-alert.error').exists()).toBe(true)
    applySnapshot({
      ...snapshot,
      sequence: 7,
      started_at: 'run-3',
      status: 'running',
      running: true,
      machines: [],
    })
    await flushPromises()
    expect(wrapper.find('.runtime-alert').exists()).toBe(false)
    expect(body.find('.el-dialog').exists()).toBe(false)
  })

  it.each(['知道了', '关闭', 'Escape'])(
    '%s 只确认提示，保留键盘焦点恢复且不发送控制命令',
    async (action) => {
      const { wrapper } = await mountApp('/machines')
      const body = new DOMWrapper(document.body)
      const previousFocus = wrapper.get<HTMLAnchorElement>(
        '.el-menu-item[data-navigation-path="/machines"]',
      )
      previousFocus.element.focus()
      applySnapshot({
        ...snapshot,
        sequence: 2,
        started_at: 'run-1',
        machines: [createWarningMachine('1', '一号机', 1)],
      })
      await flushPromises()
      const dialog = body.get('.el-dialog')
      expect(dialog.element.contains(document.activeElement)).toBe(true)

      // 原 ElDialog 保留 Tab 焦点限制及统一关闭入口。
      const acknowledgeButton = dialog.get<HTMLButtonElement>('.dialog-actions .el-button--primary')
      acknowledgeButton.element.focus()
      await acknowledgeButton.trigger('keydown', { key: 'Tab' })
      expect(dialog.element.contains(document.activeElement)).toBe(true)
      if (action === 'Escape') await dialog.trigger('keydown', { key: 'Escape' })
      else if (action === '关闭') await dialog.get('.el-dialog__headerbtn').trigger('click')
      else await acknowledgeButton.trigger('click')
      await flushPromises()
      await new Promise((resolve) => setTimeout(resolve, 0))
      expect(body.find('.el-dialog').exists()).toBe(false)
      expect(document.activeElement).toBe(previousFocus.element)
      expect(wrapper.get('.runtime-alert').text()).toContain('本次监测有未采集记录')
      expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/monitoring/'))).toBe(false)
      expect(
        native.invoke.mock.calls.every(([command]) =>
          ['get_backend_status', 'get_backend_connection'].includes(command),
        ),
      ).toBe(true)
    },
  )

  it('查看异常先关闭弹窗再导航，未知系统故障保留实际原因', async () => {
    snapshot = {
      ...snapshot,
      started_at: 'run-1',
      status: 'stopping',
      running: true,
      failure: '证据图片写入失败：磁盘空间不足',
    }
    const { wrapper, router } = await mountApp('/machines')
    const body = new DOMWrapper(document.body)
    expect(body.get('.el-dialog').text()).toContain('证据图片写入失败：磁盘空间不足')
    await body.get('.dialog-actions .el-button:not(.el-button--primary)').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/abnormal')
    expect(body.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.find('.runtime-alert.error').exists()).toBe(true)
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('/monitoring/'))).toBe(false)
  })

  it.each([
    ['starting', '正在启动'],
    ['running', '监测已启动'],
    ['stopping', '正在停止'],
    ['failed', '监测故障'],
    ['stopped', '监测未运行'],
  ] as const)('顶部 %s 按 status 显示，资源占用布尔值不产生红色事件', async (status, label) => {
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
