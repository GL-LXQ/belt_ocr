import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { ElOption } from 'element-plus'
import { findSelect, getDescription, updateFilter } from '../testControls'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { configureApi } from '../lib/api'
import { formatDate } from '../lib/format'
import { AbnormalHandlingStatus, type AbnormalEvent, type Machine } from '../lib/types'
import AbnormalView from './AbnormalView.vue'
import DateRangeFilter from '../components/DateRangeFilter.vue'

// 保留详情内容和开关事件，仅替换浮层挂载容器。
const DialogHarness = defineComponent({
  props: ['modelValue', 'title', 'beforeClose'],
  emits: ['update:modelValue'],
  template: `<section v-if="modelValue" role="dialog" :aria-label="title">
    <header><slot name="header" title-id="test-title" title-class="test-title"><h2>{{ title }}</h2></slot></header>
    <button aria-label="关闭对话框" @click="$emit('update:modelValue', false)">关闭</button>
    <slot /><slot name="footer" />
  </section>`,
})
const wrappers: VueWrapper[] = []
const requests: URL[] = []
const writeText = vi.fn()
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
const event: AbnormalEvent = {
  abnormal_event_id: 31,
  create_time: 1791021600,
  update_time: 1791021600,
  handling_status: AbnormalHandlingStatus.PENDING,
  machine_id: '1',
  cycle_id: 'session/with spaces',
  reason: '<设备通信超时>',
  event_type: null,
  event_id: null,
  detail: '串口超时',
  frequency_meter_serial: null,
  frequency_value_hz: null,
  capacity: null,
  occupied: null,
  traceback_text: 'Traceback (most recent call last):\n  worker.py:12\nValueError: <真实错误>\n',
}
let respond: (url: URL) => Response | Promise<Response>

/**
 * 创建成功响应并保留传入数据。
 * Args:
 *   data: 当前请求返回的业务数据。
 * Returns:
 *   Response // 内容为 success、data 和 message 的 JSON 响应
 */
function success(data: unknown) {
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}

/**
 * 创建异常事件分页响应。
 * Args:
 *   events: 当前页异常记录。
 *   total: 当前筛选的总记录数。
 * Returns:
 *   Response // 服务端分页结果
 *     events // 当前页异常记录
 *     page // 当前页为 1
 *     page_size // 每页 20 条
 *     total // 筛选结果总数
 *     total_pages // 按每页 20 条计算的页数
 */
function eventPage(events: AbnormalEvent[], total = events.length) {
  return success({
    events,
    page: 1,
    page_size: 20,
    total,
    total_pages: Math.max(1, Math.ceil(total / 20)),
  })
}

/**
 * 创建由测试决定完成时机的请求。
 * Args:
 *   无外部参数。
 * Returns:
 *   object // 延迟响应
 *     promise // 等待接口返回
 *     resolve // 提交接口响应
 */
function deferredResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((complete) => {
    resolve = complete
  })
  return { promise, resolve }
}

/**
 * 挂载异常事件页并记录清理对象。
 * Args:
 *   无外部参数。
 * Returns:
 *   VueWrapper // 可查询和操作页面内容的包装器
 */
function mountPage() {
  const wrapper = mount(AbnormalView, {
    attachTo: document.body,
    global: {
      plugins: [
        createRouter({
          history: createMemoryHistory(),
          routes: [{ path: '/', component: AbnormalView }],
        }),
      ],
      stubs: { ElDialog: DialogHarness },
    },
  })
  wrappers.push(wrapper)
  return wrapper
}

beforeEach(() => {
  configureApi('http://127.0.0.1:8765')
  requests.length = 0
  writeText.mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  respond = (url) => {
    if (url.pathname === '/api/v1/machines') return success({ machines: [machine] })
    if (url.pathname === '/api/v1/abnormal-events/machines')
      return success({ machine_ids: ['1', 'retired-7'] })
    if (url.pathname.endsWith('/log-context')) return success({ status: 'missing', message: '当日日志已过期或不存在。' })
    if (url.pathname === '/api/v1/abnormal-events/31') return success({ event })
    if (url.pathname === '/api/v1/abnormal-events') return eventPage([event])
    throw new Error(`未配置接口：${url.pathname}`)
  }
  vi.stubGlobal(
    'fetch',
    vi.fn((input: string) => {
      const url = new URL(input)
      requests.push(url)
      return Promise.resolve(respond(url))
    }),
  )
})

afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

/** 点击异常筛选栏顶部状态分段按钮。 */
async function clickStatusSegment(wrapper: VueWrapper, label: string) {
  await wrapper
    .findAll('.abnormal-filters .status-segment-btn')
    .find((button) => button.text() === label)!
    .trigger('click')
}

describe('异常页布局还原', () => {
  it('系统来源与日期状态共同查询，切换机器和重置时清除系统条件', async () => {
    const wrapper = mountPage()
    await flushPromises()

    // 系统选项只转换为查询条件，不作为机器编号发送。
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '__system__')
    wrapper.getComponent(DateRangeFilter).vm.$emit('update:range', {
      start_date: '2026-10-16',
      end_date: '2026-10-16',
    })
    await clickStatusSegment(wrapper, '待处理')
    await flushPromises()
    let parameters = requests
      .filter((request) => request.pathname === '/api/v1/abnormal-events')
      .at(-1)!.searchParams
    expect(parameters.get('system_only')).toBe('true')
    expect(parameters.has('machine_id')).toBe(false)
    expect(parameters.get('handling_status')).toBe('pending')
    expect(parameters.get('start_date')).toBe('2026-10-16')
    expect(parameters.get('end_date')).toBe('2026-10-16')
    expect(wrapper.get('.abnormal-applied-tags').text()).toContain('来源：系统级异常')
    expect(wrapper.get('.abnormal-applied-tags').text()).toContain('状态：待处理')

    // 选择具体机器后只提交真实机器编号。
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '1')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    parameters = requests
      .filter((request) => request.pathname === '/api/v1/abnormal-events')
      .at(-1)!.searchParams
    expect(parameters.get('machine_id')).toBe('1')
    expect(parameters.has('system_only')).toBe(false)

    // 重置系统筛选后恢复全部来源、日期和状态。
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '__system__')
    await wrapper
      .findAll('button')
      .find((button) => button.text() === '重置')!
      .trigger('click')
    await flushPromises()
    parameters = requests
      .filter((request) => request.pathname === '/api/v1/abnormal-events')
      .at(-1)!.searchParams
    for (const field of [
      'machine_id',
      'system_only',
      'start_date',
      'end_date',
      'handling_status',
    ]) {
      expect(parameters.has(field)).toBe(false)
    }
    expect(
      findSelect(wrapper, 'select[aria-label="异常来源"]').get('.el-select__placeholder').text(),
    ).toBe('全部异常')
    expect(wrapper.get('.abnormal-filters .status-segment-btn.active').text()).toBe('全部')
  })

  it.each([null, ''])('空归属 %s 在列表和详情均显示系统级并保留原始机器 ID', async (machineId) => {
    const defaultRespond = respond
    const systemEvent = { ...event, machine_id: machineId }
    respond = (url) => {
      if (url.pathname === '/api/v1/abnormal-events') return eventPage([systemEvent])
      if (url.pathname === '/api/v1/abnormal-events/31') return success({ event: systemEvent })
      return defaultRespond(url)
    }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('tbody tr').findAll('td')[2]!.text()).toBe('系统级')

    // 详情来源与列表一致，机器 ID 保留空值占位。
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    expect(getDescription(wrapper.get('[role="dialog"]'), '异常来源').text()).toBe('系统级')
    expect(getDescription(wrapper.get('[role="dialog"]'), '机器 ID').text()).toBe('--')
  })

  it('异常事件顶部展示快捷状态分段与核心筛选标签', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(
      wrapper.findAll('.abnormal-filters .status-segment-btn').map((button) => button.text()),
    ).toEqual(['全部', '待处理', '已处理'])
    expect(wrapper.get('.abnormal-filters .status-segment-btn.active').text()).toBe('全部')
    const labels = wrapper
      .findAll('.abnormal-filters .el-form-item__label')
      .map((label) => label.text())
    expect(labels).toEqual(['异常来源', '日期', '关键词 / 周期号'])
    const machineSelect = findSelect(wrapper, 'select[aria-label="异常来源"]')
    expect(machineSelect.props('modelValue')).toBe('__all__')
    expect(machineSelect.get('.el-select__placeholder').text()).toBe('全部异常')
    const listRequest = requests.find((request) => request.pathname === '/api/v1/abnormal-events')!
    expect(listRequest.searchParams.has('machine_id')).toBe(false)
    expect(listRequest.searchParams.has('handling_status')).toBe(false)
  })

  it('从具体筛选切回全部时显示正确文案，查询不带机器和状态条件', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '1')
    await clickStatusSegment(wrapper, '待处理')
    await flushPromises()
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '__all__')
    await clickStatusSegment(wrapper, '全部')
    await flushPromises()

    const listRequest = requests
      .filter((request) => request.pathname === '/api/v1/abnormal-events')
      .at(-1)!
    expect(listRequest.searchParams.has('machine_id')).toBe(false)
    expect(listRequest.searchParams.has('handling_status')).toBe(false)
    expect(
      findSelect(wrapper, 'select[aria-label="异常来源"]').get('.el-select__placeholder').text(),
    ).toBe('全部异常')
    expect(wrapper.get('.abnormal-filters .status-segment-btn.active').text()).toBe('全部')
  })

  it('翻页后序号连续，加载期间保留当前事件的序号', async () => {
    // 为两页事件提供分页响应，并延迟第二页返回。
    const secondPage = deferredResponse()
    const defaultRespond = respond
    respond = (url) => {
      if (url.pathname !== '/api/v1/abnormal-events') return defaultRespond(url)
      if (url.searchParams.get('page') === '2') return secondPage.promise
      return eventPage([event], 22)
    }
    const wrapper = mountPage()
    await flushPromises()

    // 翻页请求未完成时，旧事件仍显示第一页的序号。
    expect(wrapper.get('tbody .abnormal-row-number').text()).toBe('1')
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    expect(wrapper.get('tbody .abnormal-row-number').text()).toBe('1')

    // 第二页响应返回后，序号从 21 继续递增。
    secondPage.resolve(
      success({
        events: [event, { ...event, abnormal_event_id: 32 }],
        page: 2,
        page_size: 20,
        total: 22,
        total_pages: 2,
      }),
    )
    await flushPromises()
    expect(wrapper.findAll('tbody .abnormal-row-number').map((cell) => cell.text())).toEqual([
      '21',
      '22',
    ])
  })

  it('处理状态通过键盘打开菜单，关闭菜单不提交且浮层保留样式作用域', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const trigger = wrapper.get('[aria-label="更改异常事件 31 的处理状态"]')
    await trigger.trigger('keydown', { key: 'ArrowDown' })
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    const body = new DOMWrapper(document.body)
    const menu = body.get('[role="menu"]')
    expect(menu.get('[role="menuitem"]').text()).toBe('标记已处理')
    expect(trigger.attributes('aria-expanded')).toBe('true')
    expect(requests.some((url) => url.pathname.endsWith('/handling'))).toBe(false)

    // 核对浮层样式的作用域标记，并用 Escape 关闭而不保存。
    const scopeAttribute = Object.keys(trigger.attributes()).find((name) =>
      name.startsWith('data-v-'),
    )!
    expect(menu.element.hasAttribute(scopeAttribute)).toBe(true)
    await new Promise((resolve) => setTimeout(resolve, 50))
    ;(menu.get('[role="menuitem"]').element as HTMLElement).focus()
    await menu.get('[role="menuitem"]').trigger('keydown', { key: 'Escape' })
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    expect(trigger.attributes('aria-expanded')).toBe('false')
    expect(requests.some((url) => url.pathname.endsWith('/handling'))).toBe(false)
  })

  it('保留列表顺序、处理操作和单一底部计数，未知机器显示原始编号', async () => {
    const defaultRespond = respond
    respond = (url) =>
      url.pathname === '/api/v1/abnormal-events'
        ? eventPage([event, { ...event, abnormal_event_id: 32, machine_id: 'retired-7' }])
        : defaultRespond(url)
    const wrapper = mountPage()
    await flushPromises()

    expect(wrapper.findAll('th').map((cell) => cell.text())).toEqual([
      '',
      '序号',
      '异常来源',
      '记录时间',
      '异常原因',
      '处理状态',
      '操作',
    ])
    expect(wrapper.findAll('th')).toHaveLength(7)
    const rows = wrapper.findAll('tbody tr')
    expect(rows.map((row) => row.findAll('td').length)).toEqual([7, 7])
    expect(rows[0]!.findAll('td').map((cell) => cell.text())).toEqual([
      '',
      '1',
      '一号皮带机',
      formatDate(event.create_time),
      event.reason,
      '待处理',
      '查看',
    ])
    expect(rows[1]!.findAll('td')[2]!.text()).toBe('retired-7')
    expect(
      findSelect(wrapper, 'select[aria-label="异常来源"]')
        .findAllComponents(ElOption)
        .find((option) => option.props('value') === '1')!
        .props('label'),
    ).toBe('一号皮带机')
    expect(
      findSelect(wrapper, 'select[aria-label="异常来源"]')
        .findAllComponents(ElOption)
        .find((option) => option.props('value') === 'retired-7')!
        .props('label'),
    ).toBe('retired-7')
    expect(wrapper.find('.table-heading').exists()).toBe(false)
    expect(wrapper.find('.page-description').exists()).toBe(false)
    expect(wrapper.findAll('.pagination')).toHaveLength(1)
    expect(wrapper.get('.pagination').text()).toContain('共 2 条')
    expect(wrapper.get('table').text()).not.toContain(event.cycle_id)
    expect(wrapper.get('table').html()).not.toContain(event.detail)
  })

  it('机器名称接口失败时保留异常列表与原始机器编号', async () => {
    const defaultRespond = respond
    respond = (url) =>
      url.pathname === '/api/v1/machines'
        ? new Response(JSON.stringify({ success: false, message: '名称不可用' }), { status: 503 })
        : defaultRespond(url)
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('tbody td:nth-child(3)').text()).toBe('1')
    expect(
      findSelect(wrapper, 'select[aria-label="异常来源"]')
        .findAllComponents(ElOption)
        .find((option) => option.props('value') === '1')!
        .props('label'),
    ).toBe('1')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('变更筛选保留只读旧记录和总数，空结果与错误均保留表头', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const pending = deferredResponse()
    const defaultRespond = respond
    respond = (url) =>
      url.pathname === '/api/v1/abnormal-events' ? pending.promise : defaultRespond(url)
    await updateFilter(wrapper, 'select[aria-label="异常来源"]', '1')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.findAll('th')).toHaveLength(7)
    expect(wrapper.get('[aria-label="查看异常事件 31"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('.results-content').attributes('inert')).toBeDefined()
    expect(wrapper.get('.pagination').text()).toContain('共 1 条')
    expect(wrapper.get('.record-update-feedback').text()).toContain('显示上次查询结果')

    pending.resolve(eventPage([]))
    await flushPromises()
    expect(wrapper.findAll('th')).toHaveLength(7)
    expect(wrapper.get('.el-table__empty-block').text()).toContain('当前条件下没有异常事件')
    expect(wrapper.get('[role="status"]').text()).toContain('当前条件下没有异常事件')
    expect(wrapper.get('.pagination').text()).toContain('共 0 条')

    respond = (url) =>
      url.pathname === '/api/v1/abnormal-events'
        ? new Response(JSON.stringify({ success: false, message: '查询失败' }), { status: 503 })
        : defaultRespond(url)
    await clickStatusSegment(wrapper, '待处理')
    await flushPromises()
    expect(wrapper.findAll('th')).toHaveLength(7)
    expect(wrapper.find('.el-table__empty-block').exists()).toBe(true)
    expect(wrapper.get('[role="alert"]').text()).toContain('查询失败')
    expect(wrapper.get('.pagination').text()).toContain('共 0 条')
    expect(wrapper.get('.record-update-error').text()).toContain('显示上次查询结果')
  })

  it('详情按原因、机器时间卡片和编号分层，默认折叠并逐字复制技术详情', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('.abnormal-detail-reason').text()).toBe(event.reason)
    expect(
      dialog
        .findAll('.abnormal-detail-summary .el-descriptions__label')
        .map((label) => label.text()),
    ).toEqual(['异常来源', '记录时间', '处理状态'])
    expect(
      dialog
        .findAll('.abnormal-detail-summary .el-descriptions__content')
        .map((value) => value.text()),
    ).toEqual([
      '一号皮带机',
      formatDate(event.create_time),
      '待处理',
    ])
    expect(
      dialog
        .findAll('.abnormal-detail-identifiers .el-descriptions__label')
        .map((label) => label.text()),
    ).toEqual(['异常编号', '机器 ID', '周期编号', '补充信息'])
    expect(dialog.get('.abnormal-detail-identifiers').text()).toContain('31')
    expect(dialog.get('.abnormal-detail-identifiers').text()).toContain('1')
    expect(dialog.get('.el-collapse-item__header').attributes('aria-expanded')).toBe('false')
    expect(dialog.get('.el-collapse-item__wrap').isVisible()).toBe(false)

    await dialog.get('.abnormal-cycle-value button').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenLastCalledWith(event.cycle_id)
    await dialog.get('.el-collapse-item__header').trigger('click')
    expect(dialog.get('.el-collapse-item__wrap').isVisible()).toBe(true)
    expect(dialog.get('pre').element.textContent).toBe(event.traceback_text)
    expect(dialog.text()).not.toContain('原始数据 JSON')
    await dialog.get('.abnormal-traceback-actions button').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenLastCalledWith(event.traceback_text)

    await dialog.get('[aria-label="关闭对话框"]').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.el-collapse-item__wrap').isVisible()).toBe(false)
    expect(wrapper.find('.el-alert--success').exists()).toBe(false)
  })

  it.each([
    ['source-start-31', 'OCR 阶段：execution'],
    [null, null],
  ])('详情按已有字段显示来源事件和补充信息：%s', async (sourceEventId, additionalDetail) => {
    // 为当前详情提供明确的来源事件和补充文本。
    const defaultRespond = respond
    const structuredEvent = {
      ...event,
      event_id: sourceEventId,
      detail: additionalDetail,
    }
    respond = (url) =>
      url.pathname === '/api/v1/abnormal-events/31'
        ? success({ event: structuredEvent })
        : defaultRespond(url)

    // 打开详情并核对可选信息只在字段有值时显示。
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')
    const labels = dialog.findAll('.el-descriptions__label').map((label) => label.text())
    if (sourceEventId) {
      expect(labels).toContain('来源事件 ID')
      expect(dialog.text()).toContain(sourceEventId)
      expect(labels).toContain('补充信息')
      expect(dialog.text()).toContain(additionalDetail)
    } else {
      expect(labels).not.toContain('来源事件 ID')
      expect(labels).not.toContain('补充信息')
    }
    expect(labels).toContain('异常编号')
    expect(labels).not.toContain('更新时间')
  })

  it('系统级事件保留空 RuntimeCycle 提示，复制失败仍可查看技术详情', async () => {
    const defaultRespond = respond
    const machineEvent = {
      ...event,
      machine_id: '',
      cycle_id: null,
      event_type: null,
      event_id: null,
      detail: '串口超时',
      frequency_meter_serial: null,
      frequency_value_hz: null,
      capacity: null,
      occupied: null,
    }
    respond = (url) =>
      url.pathname === '/api/v1/abnormal-events/31'
        ? success({ event: machineEvent })
        : defaultRespond(url)
    writeText.mockRejectedValue(new Error('剪贴板被拒绝'))
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.abnormal-cycle-value').text()).toBe('--')
    expect(wrapper.find('.abnormal-cycle-value button').exists()).toBe(false)
    expect(wrapper.findAll('.abnormal-detail-summary .el-descriptions__content')[0]!.text()).toBe(
      '系统级',
    )
    await wrapper.get('.el-collapse-item__header').trigger('click')
    expect(wrapper.get('pre').element.textContent).toBe(machineEvent.traceback_text)
    await wrapper.get('.abnormal-traceback-actions button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('剪贴板被拒绝')
  })

  it('关闭加载中的详情后，迟到的响应不能覆盖再次打开的详情', async () => {
    const first = deferredResponse()
    const second = deferredResponse()
    const defaultRespond = respond
    let count = 0
    respond = (url) =>
      url.pathname === '/api/v1/abnormal-events/31'
        ? ++count === 1
          ? first.promise
          : second.promise
        : defaultRespond(url)
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    second.resolve(success({ event: { ...event, reason: '新的详情' } }))
    await flushPromises()
    first.resolve(success({ event: { ...event, reason: '迟到的旧详情' } }))
    await flushPromises()
    expect(wrapper.get('.abnormal-detail-reason').text()).toBe('新的详情')
    expect(wrapper.get('.el-collapse-item__wrap').isVisible()).toBe(false)
  })

  it.each(['成功', '失败'])('关闭并重新打开详情后忽略旧复制的%s反馈', async (outcome) => {
    let complete!: () => void
    const pending = new Promise<void>((resolve, reject) => {
      complete = outcome === '成功' ? resolve : () => reject(new Error('旧复制失败'))
    })
    writeText.mockReturnValueOnce(pending)
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    await wrapper.get('.abnormal-cycle-value button').trigger('click')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()

    complete()
    await flushPromises()
    expect(wrapper.find('.el-alert--success').exists()).toBe(false)
    expect(wrapper.find('.inline-error').exists()).toBe(false)
  })

  it.each([null, undefined, ''])(
    '没有真实堆栈时整个技术详情区域不存在：%s',
    async (tracebackText) => {
      const defaultRespond = respond
      respond = (url) =>
        url.pathname === '/api/v1/abnormal-events/31'
          ? success({ event: { ...event, traceback_text: tracebackText } })
          : defaultRespond(url)
      const wrapper = mountPage()
      await flushPromises()
      await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
      await flushPromises()
      expect(wrapper.find('.el-collapse-item__header').exists()).toBe(false)
      expect(wrapper.find('pre').exists()).toBe(false)
      expect(wrapper.text()).not.toContain('技术详情')
      expect(wrapper.text()).not.toContain('原始数据 JSON')
    },
  )

  it('切换到另一异常后重新折叠技术详情并清理复制状态', async () => {
    const defaultRespond = respond
    respond = (url) => {
      if (url.pathname === '/api/v1/abnormal-events')
        return eventPage([event, { ...event, abnormal_event_id: 32 }])
      if (url.pathname === '/api/v1/abnormal-events/32')
        return success({ event: { ...event, abnormal_event_id: 32, traceback_text: '第二条堆栈' } })
      return defaultRespond(url)
    }
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    await wrapper.get('.el-collapse-item__header').trigger('click')
    await wrapper.get('.abnormal-traceback-actions button').trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 32"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.el-collapse-item__header').attributes('aria-expanded')).toBe('false')
    expect(wrapper.get('pre').text()).toBe('第二条堆栈')
    expect(wrapper.find('.el-alert--success').exists()).toBe(false)
  })

  it('已不存在的详情显示真实空态并保留关闭操作', async () => {
    const defaultRespond = respond
    respond = (url) =>
      url.pathname === '/api/v1/abnormal-events/31' ? success({ event: null }) : defaultRespond(url)
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain('该异常事件已不存在')
    expect(wrapper.find('.abnormal-detail-identifiers').exists()).toBe(false)
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
  })
})

describe('异常页筛选与详情排版', () => {
  const pageStyles = document.createElement('style')
  beforeAll(() => {
    pageStyles.textContent = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
    document.head.append(pageStyles)
  })
  afterAll(() => pageStyles.remove())

  it('关键词控件保持 30px 透明内框并随有效输入高亮', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const keywordInput = wrapper.get<HTMLInputElement>('input[aria-label="关键词 / 周期号"]')
    const filterItem = keywordInput.element.closest('.mist-inline-item')!
    const inputWrapper = filterItem.querySelector('.el-input__wrapper')!
    expect(getComputedStyle(filterItem).height).toBe('32px')
    expect(getComputedStyle(inputWrapper).height).toBe('30px')
    expect(getComputedStyle(inputWrapper).minHeight).toBe('30px')
    expect(getComputedStyle(inputWrapper).backgroundColor).toBe('rgba(0, 0, 0, 0)')
    expect(filterItem.classList.contains('filter-active')).toBe(false)

    // 获得焦点后仍然只有外框，空白输入和清空都不高亮。
    keywordInput.element.focus()
    await flushPromises()
    expect(getComputedStyle(inputWrapper).boxShadow).toBe('none')
    expect(parseFloat(getComputedStyle(inputWrapper).borderTopWidth) || 0).toBe(0)
    await keywordInput.setValue('  ')
    expect(filterItem.classList.contains('filter-active')).toBe(false)
    await keywordInput.setValue('CAM-31')
    expect(filterItem.classList.contains('filter-active')).toBe(true)
    await keywordInput.setValue('')
    expect(filterItem.classList.contains('filter-active')).toBe(false)
  })

  it('补充信息保留每台相机的换行，长错误可以折行', async () => {
    const cameraDetails = '机台 1 · CAM-1：连接超时\n机台 2 · CAM-2：SDK 返回错误'
    const defaultResponder = respond
    respond = (url) => url.pathname.endsWith('/abnormal-events/31')
      ? success({ event: { ...event, detail: cameraDetails } })
      : defaultResponder(url)
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    const detailCell = getDescription(wrapper.get('[role="dialog"]'), '补充信息')
    const detailText = detailCell.get('.abnormal-detail-text').element
    expect(detailText.textContent).toBe(cameraDetails)
    expect(getComputedStyle(detailText).whiteSpace).toBe('pre-wrap')
    expect(getComputedStyle(detailText).overflowWrap).toBe('anywhere')
  })
})

it.each([
  ['无正文也无提示', '', '暂无关联日志片段。'],
  ['日志过期', '当日日志已过期或不存在。', '当日日志已过期或不存在。'],
  ['请求失败', '磁盘读取失败', '日志加载失败：磁盘读取失败'],
])('复制排查信息时区分%s', async (scenario, message, expectedText) => {
  const defaultResponder = respond
  respond = (url) => {
    if (!url.pathname.endsWith('/log-context')) return defaultResponder(url)
    if (scenario === '请求失败') {
      return new Response(JSON.stringify({ success: false, message, data: null }), { status: 503 })
    }
    return success({ status: 'unmatched', text: '', message })
  }
  const wrapper = mountPage()
  await flushPromises()
  await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
  await flushPromises()
  const copyButton = wrapper.get('[role="dialog"]').findAll('button').find((button) => button.text() === '一键复制排查信息')!
  await copyButton.trigger('click')
  await flushPromises()
  expect(writeText).toHaveBeenCalledTimes(1)
  expect(writeText.mock.calls[0][0].split('\n').at(-1)).toBe(expectedText)
})
