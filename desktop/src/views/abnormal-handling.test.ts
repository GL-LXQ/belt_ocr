import { findSelect, updateFilter } from '../testControls'
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import { defineComponent, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { configureApi } from '../lib/api'
import { abnormalEventsHandlingChange } from '../composables/useAbnormalNotifications'
import { formatDate } from '../lib/format'
import {
  AbnormalHandlingStatus,
  RuntimeEventType,
  type AbnormalEvent,
  type Machine,
} from '../lib/types'
import AbnormalView from './AbnormalView.vue'

// 使用可控制完成时机的桌面命令替身。
const { invoke, isTauri } = vi.hoisted(() => ({ invoke: vi.fn(), isTauri: vi.fn() }))
vi.mock('@tauri-apps/api/core', () => ({ invoke, isTauri }))

// 保留详情内容与关闭事件，替换浮层挂载容器。
const DialogHarness = defineComponent({
  props: ['modelValue', 'title', 'beforeClose'],
  emits: ['update:modelValue'],
  template: `<section v-if="modelValue" role="dialog" :aria-label="title">
    <header><slot name="header" title-id="test-title" title-class="test-title"><h2>{{ title }}</h2></slot></header>
    <button aria-label="关闭对话框" @click="$emit('update:modelValue', false)">关闭</button>
    <slot /><slot name="footer" />
  </section>`,
})
const RoutedHarness = defineComponent({
  template: `<RouterView v-slot="{ Component }"><KeepAlive>
    <component :is="Component" />
  </KeepAlive></RouterView>`,
})
const wrappers: VueWrapper[] = []
const requests: { url: URL; options: RequestInit }[] = []
const machine: Machine = {
  di_channel: 0,
  capture_fps: 10,
  cold_start_duration_ms: 1500,
  cold_start_interval_ms: 50,
  frequency_roi_x: 0,
  frequency_roi_y: 0,
  frequency_roi_width: 640,
  frequency_roi_height: 480,
  frequency_exposure: -6,
  id: 1,
  machine_name: '一号皮带机',
  camera_serial: 'CAM-1',
  frequency_meter_serial: 'FM-1',
  roi_x: 0,
  roi_y: 436,
  roi_width: 1280,
  roi_height: 192,
  motion_roi_top: 465,
  motion_roi_bottom: 580,
  enabled: true,
  remark: '',
}
const pendingEvent: AbnormalEvent = {
  abnormal_event_id: 31,
  create_time: 1791021600,
  update_time: 1791021600,
  machine_id: '1',
  cycle_id: 'session-31',
  reason: '设备通信超时',
  event_type: RuntimeEventType.IO_INTERRUPTED,
  event_id: null,
  detail: '串口超时',
  frequency_meter_serial: null,
  frequency_value_hz: null,
  capacity: null,
  occupied: null,
  traceback_text: 'Traceback: 技术详情\nRuntimeError: 设备通信超时\n',
  handling_status: AbnormalHandlingStatus.PENDING,
}
const handledEvent: AbnormalEvent = {
  ...pendingEvent,
  handling_status: AbnormalHandlingStatus.HANDLED,
  update_time: 1791021900,
}
const otherEvent: AbnormalEvent = {
  ...pendingEvent,
  abnormal_event_id: 32,
  cycle_id: 'session-32',
  reason: '另一台设备断开',
  machine_id: '2',
}
let serverEvents: AbnormalEvent[]
let respond: (url: URL, options: RequestInit) => Response | Promise<Response>

/**
 * 创建统一成功响应。
 * Args:
 *   data: 本次接口返回的数据。
 * Returns:
 *   Response // { success: true, data: 业务数据, message: '' }
 */
function createResponse(data: unknown) {
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}

/**
 * 创建写入失败响应。
 * Args:
 *   message: 展示给用户的错误文字。
 * Returns:
 *   Response // { success: false, data: null, message: 错误文字 }
 */
function createFailure(message = '处理标记保存失败') {
  return new Response(JSON.stringify({ success: false, data: null, message }), { status: 503 })
}

/**
 * 创建异常记录分页响应。
 * Args:
 *   events: 当前页的异常记录。
 *   page: 当前页码。
 *   total: 当前条件下的记录数。
 * Returns:
 *   Response // 分页响应示例
 *     events // [pendingEvent]，当前页事件
 *     page // 1，当前页码
 *     page_size // 20，每页条数
 *     total // 1，记录总数
 *     total_pages // 1，总页数
 */
function createEventPage(events: AbnormalEvent[], page = 1, total = events.length) {
  return createResponse({
    events,
    page,
    page_size: 20,
    total,
    total_pages: Math.max(1, Math.ceil(total / 20)),
  })
}

/**
 * 创建由测试控制完成时间的请求。
 * Args:
 *   无外部参数。
 * Returns:
 *   object // 延迟响应示例
 *     promise // Promise<Response>，等待接口响应
 *     resolve // (response: Response) => void，提交响应
 */
function createDeferredResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((complete) => {
    resolve = complete
  })
  return { promise, resolve }
}

/**
 * 使用真实路由与缓存容器挂载异常页面。
 * Args:
 *   initialPath: 初始异常页面地址。
 * Returns:
 *   object // 页面测试对象示例
 *     wrapper // VueWrapper，已挂载的页面
 *     router // Router，可切换查询参数和页面
 */
async function mountPage(initialPath = '/abnormal') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/abnormal', component: AbnormalView },
      { path: '/other', component: { template: '<p>其他页面</p>' } },
    ],
  })
  await router.push(initialPath)
  await router.isReady()
  const wrapper = mount(RoutedHarness, {
    attachTo: document.body,
    global: { plugins: [router], stubs: { ElDialog: DialogHarness } },
  })
  wrappers.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}

/**
 * 从请求记录中取出异常列表查询。
 * Args:
 *   无外部参数。
 * Returns:
 *   Array // [{ url: URL, options: RequestInit }]，列表读取请求
 */
function listRequests() {
  return requests.filter(({ url }) => url.pathname === '/api/v1/abnormal-events')
}

/**
 * 从请求记录中取出处理标记写入。
 * Args:
 *   无外部参数。
 * Returns:
 *   Array // [{ url: URL, options: RequestInit }]，处理状态 PUT 请求
 */
function handlingRequests() {
  return requests.filter(({ options }) => options.method === 'PUT')
}

/**
 * 打开列表处理菜单并选择明确的状态操作。
 * Args:
 *   wrapper: 当前页面包装器。
 *   eventId: 异常事件编号。
 * Returns:
 *   Promise<void> // 完成菜单选择，写入仍由测试控制
 */
async function selectHandling(wrapper: VueWrapper, eventId = 31) {
  await wrapper.get(`[aria-label="更改异常事件 ${eventId} 的处理状态"]`).trigger('click')
  await flushPromises()
  await new Promise((resolve) => setTimeout(resolve, 0))
  await flushPromises()
  await new DOMWrapper(document.body).get('[role="menuitem"]').trigger('click')
}

beforeEach(() => {
  invoke.mockReset().mockResolvedValue(undefined)
  isTauri.mockReturnValue(true)
  configureApi('http://127.0.0.1:8765')
  requests.length = 0
  serverEvents = [{ ...pendingEvent }]
  respond = (url, options) => {
    // 返回机器选项与名称，允许切换到另一台机器。
    if (url.pathname === '/api/v1/machines') return createResponse({ machines: [machine] })
    if (url.pathname === '/api/v1/abnormal-events/machines')
      return createResponse({ machine_ids: ['1', '2'] })

    if (url.pathname.endsWith('/log-context')) return createResponse({ status: 'missing', message: '当日日志已过期或不存在。' })

    // 按服务端状态执行处理与取消处理。
    const handlingMatch = url.pathname.match(/\/abnormal-events\/(\d+)\/handling$/)
    if (handlingMatch && options.method === 'PUT') {
      const eventId = Number(handlingMatch[1])
      const body = JSON.parse(String(options.body))
      const event = serverEvents.find((candidate) => candidate.abnormal_event_id === eventId)!
      const updated = {
        ...event,
        handling_status: body.handling_status as AbnormalHandlingStatus,
        update_time: event.update_time + 300,
      }
      serverEvents = serverEvents.map((candidate) =>
        candidate.abnormal_event_id === eventId ? updated : candidate,
      )
      return createResponse({ event: updated })
    }

    // 模拟服务端组合筛选与分页，检查当前应用条件。
    if (url.pathname === '/api/v1/abnormal-events') {
      const status = url.searchParams.get('handling_status')
      const machineId = url.searchParams.get('machine_id')
      const page = Number(url.searchParams.get('page') || '1')
      const matching = serverEvents.filter(
        (event) =>
          (!machineId || event.machine_id === machineId) &&
          (!status || event.handling_status === status),
      )
      return createEventPage(matching.slice((page - 1) * 20, page * 20), page, matching.length)
    }
    const detailMatch = url.pathname.match(/\/abnormal-events\/(\d+)$/)
    if (detailMatch)
      return createResponse({
        event:
          serverEvents.find((event) => event.abnormal_event_id === Number(detailMatch[1])) ?? null,
      })
    throw new Error(`未配置接口：${options.method || 'GET'} ${url.pathname}`)
  }
  vi.stubGlobal(
    'fetch',
    vi.fn((input: string, options: RequestInit = {}) => {
      const url = new URL(input)
      requests.push({ url, options })
      return Promise.resolve(respond(url, options))
    }),
  )
})

afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

/** 点击异常筛选栏顶部的处理状态分段按钮。 */
async function clickStatusSegment(wrapper: VueWrapper, label: string) {
  await wrapper
    .findAll('.abnormal-filters .status-segment-btn')
    .find((button) => button.text() === label)!
    .trigger('click')
}

describe('异常事件人工处理', () => {
  it('路由编号直接打开不在筛选结果中的详情，关闭后可再次打开，离页后不接收旧详情', async () => {
    serverEvents = [{ ...pendingEvent }, { ...otherEvent }]
    const { wrapper, router } = await mountPage('/abnormal?machine_id=missing&event_id=31')
    expect(wrapper.get('.abnormal-detail-reason').text()).toBe(pendingEvent.reason)
    expect(wrapper.find('[aria-label="查看异常事件 31"]').exists()).toBe(false)
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.event_id).toBeUndefined()
    expect(router.currentRoute.value.query.machine_id).toBe('missing')
    await router.push('/abnormal?machine_id=missing&event_id=31')
    await flushPromises()
    expect(wrapper.get('.abnormal-detail-reason').text()).toBe(pendingEvent.reason)

    // 新目标读取未完成时离页，迟到结果不能重新打开详情。
    const delayed = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/abnormal-events/32' ? delayed.promise : defaultRespond(url, options)
    await router.push('/abnormal?event_id=32')
    await flushPromises()
    await router.push('/other')
    delayed.resolve(createResponse({ event: otherEvent }))
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(handlingRequests()).toHaveLength(0)
  })

  it('按历史记录的本地日期打开日志，并阻止重复点击', async () => {
    // 使用本地午夜后的历史时间，确认没有按 UTC 或今天定位。
    const recordedDate = new Date(2020, 0, 2, 0, 30)
    serverEvents = [{ ...pendingEvent, create_time: recordedDate.getTime() / 1000 }]
    let complete!: () => void
    invoke.mockReturnValue(
      new Promise<void>((resolve) => {
        complete = resolve
      }),
    )
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()

    // 在请求完成前连续点击，桌面命令只收到一次调用。
    const button = wrapper
      .get('[role="dialog"]')
      .findAll('button')
      .find((candidate) => candidate.text() === '打开相关日志')!
    await button.trigger('click')
    await button.trigger('click')
    expect(invoke).toHaveBeenCalledExactlyOnceWith('open_abnormal_event_log', {
      logDate: '2020-01-02',
    })
    expect(button.attributes('disabled')).toBeDefined()
    complete()
    await flushPromises()
    expect(button.attributes('disabled')).toBeUndefined()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
  })

  it('日志打开失败在详情内提示，下一次打开会清除错误', async () => {
    invoke.mockRejectedValueOnce('该异常事件对应的日志文件不存在。')
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const button = wrapper
      .get('[role="dialog"]')
      .findAll('button')
      .find((candidate) => candidate.text() === '打开相关日志')!
    await button.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain('该异常事件对应的日志文件不存在。')
    expect(button.attributes('disabled')).toBeUndefined()

    // 第二次成功后保留详情并移除原错误。
    await button.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).not.toContain('该异常事件对应的日志文件不存在。')
  })

  it('切换详情后旧日志请求失败不会污染新事件', async () => {
    serverEvents = [pendingEvent, otherEvent]
    let rejectOpening!: (error: string) => void
    invoke.mockReturnValueOnce(
      new Promise<void>((_resolve, reject) => {
        rejectOpening = reject
      }),
    )
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    await wrapper
      .get('[role="dialog"]')
      .findAll('button')
      .find((candidate) => candidate.text() === '打开相关日志')!
      .trigger('click')

    // 关闭旧详情并打开另一事件后再提交旧请求错误。
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看异常事件 32"]').trigger('click')
    await flushPromises()
    rejectOpening('旧事件日志打开失败')
    await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain(otherEvent.reason)
    expect(wrapper.get('[role="dialog"]').text()).not.toContain('旧事件日志打开失败')
    expect(
      wrapper
        .get('[role="dialog"]')
        .findAll('button')
        .find((candidate) => candidate.text() === '打开相关日志')!
        .attributes('disabled'),
    ).toBeUndefined()
  })

  it('默认查询全部状态并展示待处理、已处理与详情更新时间', async () => {
    serverEvents = [
      pendingEvent,
      {
        ...otherEvent,
        handling_status: AbnormalHandlingStatus.HANDLED,
        update_time: handledEvent.update_time,
      },
    ]
    const { wrapper } = await mountPage()
    expect(
      wrapper.findAll('.abnormal-filters .status-segment-btn').map((button) => button.text()),
    ).toEqual(['全部', '待处理', '已处理'])
    expect(wrapper.get('.abnormal-filters .status-segment-btn.active').text()).toBe('全部')
    expect(listRequests().at(-1)!.url.searchParams.has('handling_status')).toBe(false)
    expect(
      wrapper.findAll('tbody .abnormal-handling-trigger').map((badge) => badge.text()),
    ).toEqual(['待处理', '已处理'])
    expect(wrapper.get('[aria-label="更改异常事件 31 的处理状态"]').text()).toContain('待处理')
    expect(wrapper.get('[aria-label="更改异常事件 32 的处理状态"]').text()).toContain('已处理')

    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const singleLabels = wrapper
      .get('[role="dialog"]')
      .findAll('.el-descriptions__label')
      .map((label) => label.text())
    expect(singleLabels).toContain('记录时间')
    expect(singleLabels).not.toContain('更新时间')
    expect(singleLabels).not.toContain('最近发生')
    expect(wrapper.find('tbody .recent-occurrence').exists()).toBe(false)
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看异常事件 32"]').trigger('click')
    await flushPromises()
    const timeLabel = wrapper
      .get('[role="dialog"]')
      .findAll('.el-descriptions__label')
      .find((label) => label.text() === '更新时间')!
    expect(timeLabel.element.nextElementSibling?.textContent?.trim()).toBe(
      formatDate(handledEvent.update_time),
    )
  })

  it('处理状态只读取明确状态，不通过更新时间推断', async () => {
    serverEvents = [
      { ...handledEvent, update_time: 0 },
      { ...otherEvent, update_time: handledEvent.update_time },
    ]
    const { wrapper } = await mountPage()
    expect(
      wrapper.findAll('tbody .abnormal-handling-trigger').map((badge) => badge.text()),
    ).toEqual(['已处理', '待处理'])
    expect(wrapper.get('[aria-label="更改异常事件 31 的处理状态"]').text()).toBe('已处理')
    expect(wrapper.get('[aria-label="更改异常事件 32 的处理状态"]').text()).toBe('待处理')
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"] .el-tag').text()).toBe('已处理')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看异常事件 32"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"] .el-tag').text()).toBe('待处理')
  })

  it('快捷点击状态分段立即筛选，重置后恢复全部并省略 handling_status 参数', async () => {
    serverEvents = [
      pendingEvent,
      {
        ...otherEvent,
        handling_status: AbnormalHandlingStatus.HANDLED,
        update_time: handledEvent.update_time,
      },
    ]
    const { wrapper } = await mountPage()
    const initialReads = listRequests().length
    // 切换异常来源仅更新草稿，不主动提交请求。
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '1')
    expect(listRequests()).toHaveLength(initialReads)
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '__all__')

    await clickStatusSegment(wrapper, '待处理')
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('handling_status')).toBe('pending')
    expect(
      wrapper.findAll('tbody .abnormal-handling-trigger').map((badge) => badge.text()),
    ).toEqual(['待处理'])
    await clickStatusSegment(wrapper, '已处理')
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('handling_status')).toBe('handled')
    expect(
      wrapper.findAll('tbody .abnormal-handling-trigger').map((badge) => badge.text()),
    ).toEqual(['已处理'])
    await wrapper
      .findAll('button')
      .find((button) => button.text() === '重置')!
      .trigger('click')
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.has('handling_status')).toBe(false)
    expect(wrapper.get('.abnormal-filters .status-segment-btn.active').text()).toBe('全部')
    expect(wrapper.findAll('tbody tr')).toHaveLength(2)
  })

  it('等待服务端确认并拦截重复点击，同时禁用列表和详情全部写入按钮', async () => {
    serverEvents = [pendingEvent, otherEvent]
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    const action = wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]')
    ;(action.element as HTMLButtonElement).click()
    ;(action.element as HTMLButtonElement).click()
    await nextTick()
    expect(handlingRequests()).toHaveLength(1)
    expect(handlingRequests()[0]!.url.pathname).toBe('/api/v1/abnormal-events/31/handling')
    expect(JSON.parse(String(handlingRequests()[0]!.options.body))).toEqual({
      handling_status: 'handled',
    })
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('待处理')
    const actions = wrapper.findAll(
      'button[aria-label^="标记异常事件"], button[aria-label^="更改异常事件"]',
    )
    expect(actions).toHaveLength(3)
    expect(actions.every((button) => button.attributes('disabled') !== undefined)).toBe(true)

    serverEvents = [handledEvent, otherEvent]
    pending.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('已处理')
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('.el-collapse-item__header').text()).toBe('技术详情')
    await dialog.get('.el-collapse-item__header').trigger('click')
    expect(dialog.get('pre').element.textContent).toBe(pendingEvent.traceback_text)
    expect(
      dialog.get('[aria-label="将异常事件 31 设为待处理"]').attributes('disabled'),
    ).toBeUndefined()
    const timeLabel = dialog
      .findAll('.el-descriptions__label')
      .find((label) => label.text() === '更新时间')!
    expect(timeLabel.element.nextElementSibling?.textContent?.trim()).toBe(
      formatDate(handledEvent.update_time),
    )
    expect(
      requests
        .filter(({ options }) => options.method && options.method !== 'GET')
        .map(({ url }) => url.pathname),
    ).toEqual(['/api/v1/abnormal-events/31/handling'])
  })

  it('写入确认后立即显示成功，列表刷新未完成时保持真实更新提示', async () => {
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const write = createDeferredResponse()
    const refresh = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) => {
      if (options.method === 'PUT') return write.promise
      if (url.pathname === '/api/v1/abnormal-events') return refresh.promise
      return defaultRespond(url, options)
    }
    const action = wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]')
    await action.trigger('click')
    expect(action.text()).toBe('正在保存')
    expect(action.attributes('aria-busy')).toBe('true')
    expect(wrapper.find('.abnormal-handling-feedback').exists()).toBe(false)
    expect(wrapper.get('tbody .abnormal-handling-trigger').find('.is-loading').exists()).toBe(true)

    write.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(wrapper.get('.abnormal-handling-feedback').text()).toContain('已设为已处理')
    expect(wrapper.get('[role="dialog"] .el-tag').text()).toBe('已处理')
    expect(wrapper.get('[role="dialog"] [aria-label="将异常事件 31 设为待处理"]').text()).toBe(
      '正在更新',
    )
    expect(wrapper.get('.record-update-feedback').text()).toContain('显示上次查询结果')
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('待处理')

    refresh.resolve(createEventPage([handledEvent]))
    await flushPromises()
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('已处理')
    expect(wrapper.get('[role="dialog"] .el-button--primary').attributes('aria-busy')).toBe('false')
    expect(wrapper.find('.record-update-feedback').exists()).toBe(false)
  })

  it('详情设为待处理后恢复待处理状态并显示新更新时间', async () => {
    serverEvents = [handledEvent]
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    await wrapper.get('[role="dialog"] [aria-label="将异常事件 31 设为待处理"]').trigger('click')
    await flushPromises()
    expect(JSON.parse(String(handlingRequests()[0]!.options.body))).toEqual({
      handling_status: 'pending',
    })
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('待处理')
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('.el-collapse-item__header').text()).toBe('技术详情')
    await dialog.get('.el-collapse-item__header').trigger('click')
    expect(dialog.get('pre').element.textContent).toBe(pendingEvent.traceback_text)
    expect(dialog.find('[aria-label="标记异常事件 31 为已处理"]').exists()).toBe(true)
    const timeLabel = dialog
      .findAll('.el-descriptions__label')
      .find((label) => label.text() === '更新时间')!
    expect(timeLabel.element.nextElementSibling?.textContent?.trim()).toBe(
      formatDate(handledEvent.update_time + 300),
    )
  })

  it('写入失败保留列表和详情状态并允许重试', async () => {
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? createFailure() : defaultRespond(url, options)
    const readsBeforeFailure = listRequests().length
    await wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]').trigger('click')
    await flushPromises()
    expect(listRequests()).toHaveLength(readsBeforeFailure)
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('待处理')
    const errors = wrapper.findAll('.abnormal-handling-error[role="alert"]')
    expect(errors).toHaveLength(2)
    expect(errors.every((error) => error.text().includes('处理标记保存失败'))).toBe(true)
    expect(
      wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]').attributes('disabled'),
    ).toBeUndefined()
    const labels = wrapper
      .get('[role="dialog"]')
      .findAll('.el-descriptions__label')
      .map((label) => label.text())
    expect(labels).not.toContain('更新时间')
    respond = defaultRespond
    await wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('.abnormal-handling-error').exists()).toBe(false)
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('已处理')
  })

  it('标记后按已应用筛选退回上一页并保留未提交草稿', async () => {
    serverEvents = Array.from({ length: 21 }, (_, index) => ({
      ...pendingEvent,
      abnormal_event_id: index === 20 ? 31 : index + 100,
    }))
    const { wrapper } = await mountPage()
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '1')
    await clickStatusSegment(wrapper, '待处理')
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.pagination').text()).toContain('第 2 / 2 页')
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '2')
    const readsBeforeWrite = listRequests().length
    await selectHandling(wrapper)
    await flushPromises()
    const refreshes = listRequests().slice(readsBeforeWrite)
    expect(refreshes.map(({ url }) => url.searchParams.get('page'))).toEqual(['2', '1'])
    expect(
      refreshes.every(
        ({ url }) =>
          url.searchParams.get('handling_status') === 'pending' &&
          url.searchParams.get('machine_id') === '1',
      ),
    ).toBe(true)
    expect(wrapper.get('.pagination').text()).toContain('共 20 条 · 第 1 / 1 页')
    expect(wrapper.find('[aria-label="查看异常事件 31"]').exists()).toBe(false)
    expect(findSelect(wrapper, 'select[aria-label="异常来源"]').props('modelValue')).toBe('2')
  })

  it('已处理筛选将最后一条设为待处理时刷新为空结果', async () => {
    serverEvents = [handledEvent]
    const { wrapper } = await mountPage()
    await clickStatusSegment(wrapper, '已处理')
    await flushPromises()
    await selectHandling(wrapper)
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('handling_status')).toBe('handled')
    expect(wrapper.get('.state-panel[role="status"]').text()).toContain('当前条件下没有异常事件')
    expect(wrapper.get('.pagination').text()).toContain('共 0 条')
  })

  it('写入过程中更换已应用筛选后刷新当前筛选，不覆盖新的草稿', async () => {
    serverEvents = [pendingEvent, otherEvent]
    const { wrapper } = await mountPage()
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    await selectHandling(wrapper)
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '2')
    await clickStatusSegment(wrapper, '待处理')
    await flushPromises()
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '1')
    serverEvents = [handledEvent, otherEvent]
    pending.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    const latest = listRequests().at(-1)!.url.searchParams
    expect(latest.get('machine_id')).toBe('2')
    expect(latest.get('handling_status')).toBe('pending')
    expect(wrapper.get('tbody').text()).toContain(otherEvent.reason)
    expect(wrapper.get('tbody').text()).not.toContain(pendingEvent.reason)
    expect(findSelect(wrapper, 'select[aria-label="异常来源"]').props('modelValue')).toBe('1')
  })

  it('成功写入取消同事件旧详情读取，迟到 GET 不会覆盖处理结果', async () => {
    const { wrapper } = await mountPage()
    const write = createDeferredResponse()
    const detail = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) => {
      if (options.method === 'PUT') return write.promise
      if (url.pathname === '/api/v1/abnormal-events/31') return detail.promise
      return defaultRespond(url, options)
    }
    await selectHandling(wrapper)
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    const detailRead = requests.find(({ url }) => url.pathname === '/api/v1/abnormal-events/31')!
    expect(wrapper.get('[role="dialog"]').text()).toContain('正在读取')
    serverEvents = [handledEvent]
    write.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(detailRead.options.signal?.aborted).toBe(true)
    expect(wrapper.find('[role="dialog"] [aria-label="将异常事件 31 设为待处理"]').exists()).toBe(
      true,
    )
    detail.resolve(createResponse({ event: pendingEvent }))
    await flushPromises()
    expect(wrapper.find('[role="dialog"] [aria-label="将异常事件 31 设为待处理"]').exists()).toBe(
      true,
    )
    expect(wrapper.get('[role="dialog"]').text()).toContain(formatDate(handledEvent.update_time))
  })

  it('关闭详情后写入完成不会重新打开弹窗', async () => {
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    await wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]').trigger('click')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    serverEvents = [handledEvent]
    pending.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('已处理')
  })

  it('切到其他详情后旧写入不会覆盖或取消新事件读取', async () => {
    serverEvents = [pendingEvent, otherEvent]
    const { wrapper } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const write = createDeferredResponse()
    const detail = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) => {
      if (options.method === 'PUT') return write.promise
      if (url.pathname === '/api/v1/abnormal-events/32') return detail.promise
      return defaultRespond(url, options)
    }
    await wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]').trigger('click')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看异常事件 32"]').trigger('click')
    const newDetailRead = requests.find(({ url }) => url.pathname === '/api/v1/abnormal-events/32')!
    serverEvents = [handledEvent, otherEvent]
    write.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(newDetailRead.options.signal?.aborted).toBe(false)
    expect(wrapper.get('[role="dialog"]').text()).not.toContain(pendingEvent.reason)
    detail.resolve(createResponse({ event: otherEvent }))
    await flushPromises()
    expect(wrapper.get('[role="dialog"] .abnormal-detail-reason').text()).toBe(otherEvent.reason)
    expect(wrapper.find('[role="dialog"] [aria-label="标记异常事件 32 为已处理"]').exists()).toBe(
      true,
    )
  })

  it('查询条件改变后旧写入错误不会泄漏到新列表', async () => {
    serverEvents = [pendingEvent, otherEvent]
    const { wrapper } = await mountPage()
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    await selectHandling(wrapper)
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '2')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    pending.resolve(createFailure('上一筛选的写入失败'))
    await flushPromises()
    expect(wrapper.find('.abnormal-handling-error').exists()).toBe(false)
    expect(wrapper.get('tbody').text()).toContain(otherEvent.reason)
    expect(
      wrapper.get('[aria-label="更改异常事件 32 的处理状态"]').attributes('disabled'),
    ).toBeUndefined()
  })

  it('路由机器改变后成功写入刷新新机器，失败不显示到新上下文', async () => {
    serverEvents = [pendingEvent, otherEvent]
    const { wrapper, router } = await mountPage('/abnormal?machine_id=1')
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    await selectHandling(wrapper)
    await router.push('/abnormal?machine_id=2')
    await flushPromises()
    serverEvents = [handledEvent, otherEvent]
    pending.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('machine_id')).toBe('2')
    expect(wrapper.get('tbody').text()).toContain(otherEvent.reason)
    expect(findSelect(wrapper, 'select[aria-label="异常来源"]').props('modelValue')).toBe('2')
    const failure = createDeferredResponse()
    respond = (url, options) =>
      options.method === 'PUT' ? failure.promise : defaultRespond(url, options)
    await selectHandling(wrapper, 32)
    await router.push('/abnormal?machine_id=1')
    await flushPromises()
    failure.resolve(createFailure('旧机器写入失败'))
    await flushPromises()
    expect(wrapper.find('.abnormal-handling-error').exists()).toBe(false)
    expect(wrapper.get('tbody').text()).toContain(pendingEvent.reason)
  })

  it('缓存页面离开后写入可完成，返回重新读取服务端状态且不恢复详情', async () => {
    const { wrapper, router } = await mountPage()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    await wrapper.get('[role="dialog"] [aria-label="标记异常事件 31 为已处理"]').trigger('click')
    await router.push('/other')
    await flushPromises()
    const readsOffPage = listRequests().length
    expect(handlingRequests()[0]!.options.signal?.aborted ?? false).toBe(false)
    serverEvents = [handledEvent]
    pending.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(wrapper.text()).toContain('其他页面')
    expect(listRequests()).toHaveLength(readsOffPage)
    await router.push('/abnormal')
    await flushPromises()
    expect(listRequests().length).toBeGreaterThan(readsOffPage)
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('已处理')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.find('.abnormal-handling-error').exists()).toBe(false)
  })

  it('返回缓存页面后写入仍锁定按钮，完成时刷新最新路由筛选', async () => {
    serverEvents = [pendingEvent, otherEvent]
    const { wrapper, router } = await mountPage('/abnormal?machine_id=1')
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    await selectHandling(wrapper)
    await router.push('/other')
    await router.push('/abnormal?machine_id=2')
    await flushPromises()
    expect(
      wrapper.get('[aria-label="更改异常事件 32 的处理状态"]').attributes('disabled'),
    ).toBeDefined()
    const readsBeforeWrite = listRequests().length
    serverEvents = [handledEvent, otherEvent]
    pending.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    expect(listRequests().length).toBeGreaterThan(readsBeforeWrite)
    expect(listRequests().at(-1)!.url.searchParams.get('machine_id')).toBe('2')
    expect(wrapper.get('tbody').text()).toContain(otherEvent.reason)
    expect(
      wrapper.get('[aria-label="更改异常事件 32 的处理状态"]').attributes('disabled'),
    ).toBeUndefined()
  })

  it.each(['before', 'after'])('离页写入错误在返回%s完成都不会泄漏', async (completion) => {
    const { wrapper, router } = await mountPage()
    const pending = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      options.method === 'PUT' ? pending.promise : defaultRespond(url, options)
    await selectHandling(wrapper)
    await router.push('/other')
    await flushPromises()
    if (completion === 'before') {
      pending.resolve(createFailure('离页请求失败'))
      await flushPromises()
    }
    await router.push('/abnormal')
    await flushPromises()
    if (completion === 'after') {
      pending.resolve(createFailure('离页请求失败'))
      await flushPromises()
    }
    expect(wrapper.find('.abnormal-handling-error').exists()).toBe(false)
    expect(wrapper.get('tbody .abnormal-handling-trigger').text()).toBe('待处理')
    expect(
      wrapper.get('[aria-label="更改异常事件 31 的处理状态"]').attributes('disabled'),
    ).toBeUndefined()
  })
})

describe('异常事件排查和清场', () => {
  it('展示合并次数和零值，复制完整排查信息，桌面打开最近一次发生日期的日志', async () => {
    const latestDate = new Date(2026, 10, 4, 9, 15)
    serverEvents[0] = {
      ...pendingEvent,
      event_id: 'source-31',
      occurrence_count: 3,
      last_occurred_time: latestDate.toISOString(),
      update_time: latestDate.getTime() / 1000,
      frequency_meter_serial: 'FREQ-9',
      frequency_value_hz: 0,
      capacity: 8,
      occupied: 0,
    }
    const logText = '2026-11-04 09:15:00 ERROR abnormal_event_id=31\n' + pendingEvent.traceback_text
    const defaultResponder = respond
    respond = (url, options) => url.pathname.endsWith('/log-context')
      ? createResponse({ status: 'available', file: 'debug/2026-11-04.log', text: logText, matched_by: 'abnormal_event_id' })
      : defaultResponder(url, options)
    const writeText = vi.fn().mockResolvedValue(undefined)
    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    onTestFinished(() => {
      if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard)
      else Reflect.deleteProperty(navigator, 'clipboard')
    })

    const { wrapper } = await mountPage()
    expect(wrapper.get('.occurrence-count').text()).toBe('3 次')
    expect(wrapper.get('tbody .recent-occurrence').text()).toBe('最近 11/04 09:15')
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.text()).toContain('FREQ-9')
    expect(dialog.text()).toContain('0 Hz')
    expect(dialog.text()).toContain(formatDate(latestDate.toISOString()))
    expect(dialog.text()).toContain('IO 通信中断 (IOInterrupted)')
    expect(dialog.text()).not.toContain('更新时间')
    expect(dialog.find('mark').exists()).toBe(false)
    expect(dialog.get('pre[tabindex]').element.textContent).toBe(logText)

    // 整份文本包含定位字段、现场读数和一份原始堆栈。
    await dialog.findAll('button').find((button) => button.text() === '一键复制排查信息')!.trigger('click')
    await flushPromises()
    const copiedText = writeText.mock.calls[0][0]
    for (const field of ['异常编号：31', 'session-31', 'source-31', '累计次数：3', '队列占用：0', '队列容量：8',
      '频率值：0 Hz', 'FREQ-9', RuntimeEventType.IO_INTERRUPTED, logText.trimEnd()]) {
      expect(copiedText).toContain(field)
    }
    expect(copiedText.match(/Traceback:/g)).toHaveLength(1)
    expect(copiedText).toContain('事件类型：IO 通信中断 (IOInterrupted)')

    // 浏览器保留片段和复制操作，桌面命令只在桌面环境执行。
    const openLogButton = dialog.findAll('button').find((button) => button.text() === '打开相关日志')!
    await openLogButton.trigger('click')
    await flushPromises()
    expect(invoke).toHaveBeenCalledExactlyOnceWith('open_abnormal_event_log', { logDate: '2026-11-04' })
    isTauri.mockReturnValue(false)
    await openLogButton.trigger('click')
    expect(invoke).toHaveBeenCalledTimes(1)
    expect(dialog.text()).toContain('浏览器内可查看或复制关联日志')
  })

  it('日志加载后只高亮服务端命中的那一次，并在日志框内留出三行上文', async () => {
    const previous = '07:59 设备离线 abnormal_event_id=31'
    const anchor = '08:00 设备仍离线 abnormal_event_id=31'
    const context = [previous, ...Array(39).fill('等待复位'), anchor, 'RuntimeError: <设备离线>', ''].join('\r\n')
    const pending = createDeferredResponse()
    const defaultResponder = respond
    respond = (url, options) => url.pathname.endsWith('/log-context') ? pending.promise : defaultResponder(url, options)

    // 为测试页面提供行高和命中行的纵向位置。
    const style = document.createElement('style')
    style.textContent = 'pre[aria-label="关联日志片段"] { line-height: 20px }'
    document.head.appendChild(style)
    const offset = vi.spyOn(HTMLElement.prototype, 'offsetTop', 'get').mockReturnValue(820)
    onTestFinished(() => {
      offset.mockRestore()
      style.remove()
    })

    const { wrapper } = await mountPage('/abnormal?event_id=31')
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.text()).toContain('正在读取日志片段')
    pending.resolve(createResponse({ status: 'available', matched_by: 'abnormal_event_id', match_line: 41, text: context }))
    await flushPromises()

    const panel = dialog.get('pre[aria-label="关联日志片段"]')
    expect(panel.get('mark').element.textContent).toBe(anchor + '\r\n')
    expect(panel.element.textContent).toBe(context)
    expect(panel.element.scrollTop).toBe(760)
    expect(dialog.element.scrollTop).toBe(0)
  })

  it('日志读取失败可以重试，日志缺失时展示过期提示', async () => {
    const defaultResponder = respond
    let firstRequestFailed = false
    respond = (url, options) => {
      if (url.pathname.endsWith('/log-context') && !firstRequestFailed) {
        firstRequestFailed = true
        return createFailure('磁盘读取错误')
      }
      return defaultResponder(url, options)
    }
    const { wrapper } = await mountPage('/abnormal?event_id=31')
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.text()).toContain('日志加载失败')
    expect(dialog.text()).toContain('磁盘读取错误')
    await dialog.findAll('button').find((button) => button.text() === '重试')!.trigger('click')
    await flushPromises()
    expect(dialog.text()).toContain('当日日志已过期或不存在')
    expect(dialog.text()).not.toContain('日志加载失败')
  })

  it('勾选待处理记录并二次确认，按实际更新数反馈并刷新铃铛', async () => {
    serverEvents.push({ ...otherEvent, handling_status: AbnormalHandlingStatus.HANDLED })
    const defaultResponder = respond
    respond = (url, options) => {
      if (url.pathname.endsWith('/abnormal-events/handling')) {
        serverEvents[0] = { ...handledEvent }
        return createResponse({ updated_count: 1 })
      }
      return defaultResponder(url, options)
    }
    const originalRevision = abnormalEventsHandlingChange.value
    const { wrapper } = await mountPage()
    const checkboxes = wrapper.findAll('tbody input[type="checkbox"]')
    expect(checkboxes[1].attributes('disabled')).toBeDefined()
    await checkboxes[0].setValue(true)
    const batchButton = wrapper.findAll('button').find((button) => button.text().startsWith('勾选项标为已处理'))!
    await batchButton.trigger('click')
    expect(wrapper.get('[role="dialog"]').text()).toContain('勾选的 1 条待处理事件')
    await wrapper.get('[role="dialog"]').findAll('button').find((button) => button.text() === '取消')!.trigger('click')
    expect(handlingRequests()).toHaveLength(0)

    await batchButton.trigger('click')
    await wrapper.get('[role="dialog"]').findAll('button').find((button) => button.text() === '确认标为已处理')!.trigger('click')
    await flushPromises()
    expect(JSON.parse(String(handlingRequests()[0].options.body))).toEqual({ abnormal_event_ids: [31] })
    expect(wrapper.text()).toContain('已将 1 条异常标记为已处理')
    expect(abnormalEventsHandlingChange.value).toBe(originalRevision + 1)
    expect(wrapper.get('tbody input[type="checkbox"]').attributes('disabled')).toBeDefined()
  })

  it('关键词查询后按已应用条件处理全部分页，未提交的输入不参与清场', async () => {
    const defaultResponder = respond
    respond = (url, options) => url.pathname.endsWith('/abnormal-events/handling')
      ? createResponse({ updated_count: 25 })
      : defaultResponder(url, options)
    const { wrapper } = await mountPage()
    const keywordInput = wrapper.get('input[aria-label="关键词 / 周期号"]')
    await keywordInput.setValue(' session-31 ')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('keyword')).toBe('session-31')
    await keywordInput.setValue('未应用的机台')
    await wrapper.findAll('button').find((button) => button.text() === '全部标为已处理')!.trigger('click')
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.text()).toContain('范围包含全部分页')
    expect(handlingRequests()).toHaveLength(0)
    await dialog.findAll('button').find((button) => button.text() === '确认标为已处理')!.trigger('click')
    await flushPromises()
    expect(JSON.parse(String(handlingRequests()[0].options.body))).toEqual({ filters: { keyword: 'session-31' } })
    expect(wrapper.text()).toContain('已将 25 条异常标记为已处理')
    expect(listRequests().at(-1)!.url.searchParams.get('keyword')).toBe('session-31')
  })
})

it.each(['刷新', '筛选', '翻页'])('%s失败且保留旧记录时，复选框和勾选数量同步清空', async (operation) => {
  const pendingPage = createDeferredResponse()
  const defaultResponder = respond
  let delayQuery = false
  respond = (url, options) => {
    if (url.pathname !== '/api/v1/abnormal-events') return defaultResponder(url, options)
    return delayQuery ? pendingPage.promise : createEventPage([pendingEvent], 1, 25)
  }
  const { wrapper } = await mountPage()
  const rowCheckbox = wrapper.get<HTMLInputElement>('tbody input[type="checkbox"]')
  const batchButton = wrapper.findAll('button').find((button) => button.text().startsWith('勾选项标为已处理'))!
  await rowCheckbox.setValue(true)
  expect(rowCheckbox.element.checked).toBe(true)
  expect(batchButton.text()).toContain('（1）')

  // 在新请求尚未返回时清除勾选，失败后仍显示原列表。
  delayQuery = true
  if (operation === '翻页') {
    await wrapper.get('[aria-label="下一页"]').trigger('click')
  } else {
    if (operation === '筛选') await wrapper.get('input[aria-label="关键词 / 周期号"]').setValue('新条件')
    await wrapper.get('form').trigger('submit')
  }
  expect(rowCheckbox.element.checked).toBe(false)
  expect(batchButton.text()).toBe('勾选项标为已处理')
  pendingPage.resolve(createFailure('列表读取失败'))
  await flushPromises()
  expect(wrapper.get('.record-update-error').text()).toContain('列表读取失败')
  expect(wrapper.get('tbody').text()).toContain(pendingEvent.reason)
  expect(wrapper.get<HTMLInputElement>('tbody input[type="checkbox"]').element.checked).toBe(false)
  expect(wrapper.get<HTMLInputElement>('thead input[type="checkbox"]').element.checked).toBe(false)
  expect(batchButton.attributes('disabled')).toBeDefined()
})
