import { findSelect, updateFilter } from '../testControls'
import { ElOption } from 'element-plus'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { configureApi } from '../lib/api'
import { formatDate } from '../lib/format'
import {
  AbnormalHandlingStatus,
  RuntimeEventType,
  type AbnormalEvent,
  type Machine,
} from '../lib/types'
import AbnormalView from './AbnormalView.vue'

// 使用可控制完成时机的桌面命令替身。
const { invoke } = vi.hoisted(() => ({ invoke: vi.fn() }))
vi.mock('@tauri-apps/api/core', () => ({ invoke }))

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
  schedule: [{ after_ms: 0, fps: 10 }],
  id: 1,
  machine_name: '一号皮带机',
  camera_serial: 'CAM-1',
  frequency_meter_serial: 'FM-1',
  roi_x: 0,
  roi_y: 436,
  roi_width: 1280,
  roi_height: 192,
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
  configureApi('http://127.0.0.1:8765')
  requests.length = 0
  serverEvents = [{ ...pendingEvent }]
  respond = (url, options) => {
    // 返回机器选项与名称，允许切换到另一台机器。
    if (url.pathname === '/api/v1/machines') return createResponse({ machines: [machine] })
    if (url.pathname === '/api/v1/abnormal-events/machines')
      return createResponse({ machine_ids: ['1', '2'] })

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
    const status = findSelect(wrapper, 'select[aria-label="处理状态"]')
    expect(
      status
        .findAllComponents(ElOption)
        .map((option) => [option.props('value'), option.props('label')]),
    ).toEqual([
      ['__all__', '全部状态'],
      ['pending', '待处理'],
      ['handled', '已处理'],
    ])
    expect(listRequests().at(-1)!.url.searchParams.has('handling_status')).toBe(false)
    expect(
      wrapper.findAll('tbody .abnormal-handling-trigger').map((badge) => badge.text()),
    ).toEqual(['待处理', '已处理'])
    expect(wrapper.get('[aria-label="更改异常事件 31 的处理状态"]').text()).toContain('待处理')
    expect(wrapper.get('[aria-label="更改异常事件 32 的处理状态"]').text()).toContain('已处理')

    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    let timeLabel = wrapper
      .get('[role="dialog"]')
      .findAll('.el-descriptions__label')
      .find((label) => label.text() === '更新时间')!
    expect(timeLabel.element.nextElementSibling?.textContent?.trim()).toBe(
      formatDate(pendingEvent.update_time),
    )
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看异常事件 32"]').trigger('click')
    await flushPromises()
    timeLabel = wrapper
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

  it('仅提交时应用处理筛选，重置后省略 handling_status 参数', async () => {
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
    await updateFilter(wrapper, 'select[aria-label="处理状态"]', 'pending')
    expect(listRequests()).toHaveLength(initialReads)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('handling_status')).toBe('pending')
    expect(
      wrapper.findAll('tbody .abnormal-handling-trigger').map((badge) => badge.text()),
    ).toEqual(['待处理'])
    await updateFilter(wrapper, 'select[aria-label="处理状态"]', 'handled')
    await wrapper.get('form').trigger('submit')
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
    expect(findSelect(wrapper, 'select[aria-label="处理状态"]').props('modelValue')).toBe('__all__')
    expect(
      findSelect(wrapper, 'select[aria-label="处理状态"]').get('.el-select__placeholder').text(),
    ).toBe('全部状态')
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
    const timeLabel = wrapper
      .get('[role="dialog"]')
      .findAll('.el-descriptions__label')
      .find((label) => label.text() === '更新时间')!
    expect(timeLabel.element.nextElementSibling?.textContent?.trim()).toBe(
      formatDate(pendingEvent.update_time),
    )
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
    await updateFilter(wrapper, 'select[aria-label="处理状态"]', 'pending')
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '1')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.pagination').text()).toContain('第 2 / 2 页')
    await updateFilter(wrapper, 'select[aria-label="处理状态"]', 'handled')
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
    expect(findSelect(wrapper, 'select[aria-label="处理状态"]').props('modelValue')).toBe('handled')
    expect(findSelect(wrapper, 'select[aria-label="异常来源"]').props('modelValue')).toBe('2')
  })

  it('已处理筛选将最后一条设为待处理时刷新为空结果', async () => {
    serverEvents = [handledEvent]
    const { wrapper } = await mountPage()
    await updateFilter(wrapper, 'select[aria-label="处理状态"]', 'handled')
    await wrapper.get('form').trigger('submit')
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
    await updateFilter(wrapper, 'select[aria-label="处理状态"]', 'pending')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await updateFilter(wrapper, 'select[aria-label="处理状态"]', 'handled')
    serverEvents = [handledEvent, otherEvent]
    pending.resolve(createResponse({ event: handledEvent }))
    await flushPromises()
    const latest = listRequests().at(-1)!.url.searchParams
    expect(latest.get('machine_id')).toBe('2')
    expect(latest.get('handling_status')).toBe('pending')
    expect(wrapper.get('tbody').text()).toContain(otherEvent.reason)
    expect(wrapper.get('tbody').text()).not.toContain(pendingEvent.reason)
    expect(findSelect(wrapper, 'select[aria-label="处理状态"]').props('modelValue')).toBe('handled')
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
