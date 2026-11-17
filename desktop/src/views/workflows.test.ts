import { ElOption } from 'element-plus'
import { getDescription } from '../testControls'
import { findSelect, updateFilter } from '../testControls'
import { getReviewField, setReviewField } from '../testControls'
import { AbnormalHandlingStatus } from '../lib/types'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, nextTick, ref, type Component } from 'vue'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import { configureApi } from '../lib/api'
import { formatDate } from '../lib/format'
import {
  connection,
  runtime,
  monitoringRequestPending,
  runtimeError,
} from '../composables/useRuntime'
import type { AbnormalEvent, Configuration, Machine, CycleRecord, Snapshot } from '../lib/types'
import HistoryView from './HistoryView.vue'
import MachinesView from './MachinesView.vue'
import ConfigurationView from './ConfigurationView.vue'
import AbnormalView from './AbnormalView.vue'
import RealtimeView from './RealtimeView.vue'
import DateRangeFilter from '../components/DateRangeFilter.vue'
import RecordFilters from '../components/RecordFilters.vue'

// 只替换浮层容器，保留页面表单和证据组件的真实逻辑。
const DialogHarness = defineComponent({
  props: ['modelValue', 'title', 'beforeClose'],
  emits: ['update:modelValue'],
  template: `<section v-if="modelValue" role="dialog" :aria-label="title">
    <header><slot name="header" title-id="test-title" title-class="test-title"><h2>{{ title }}</h2></slot></header>
    <button aria-label="关闭对话框" @click="$emit('update:modelValue', false)">关闭</button>
    <slot /><slot name="footer" />
  </section>`,
})
const mountedPages: VueWrapper[] = []
const requests: { url: URL; options: RequestInit }[] = []
let respond: (url: URL, options: RequestInit) => Response | Promise<Response>
let machineEditorRequests = false
const observeCallbacks: (() => void)[] = []

/**
 * 挂载真实页面并记录清理对象。
 * Args:
 *   component: 要测试的页面组件。
 *   router: 可选的测试路由。
 * Returns:
 *   VueWrapper // 可查询页面节点的测试包装器
 */
function mountPage(component: Component, router?: Router) {
  const wrapper = mount(component, {
    attachTo: document.body,
    global: {
      plugins: [
        router ??
          createRouter({
            history: createMemoryHistory(),
            routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
          }),
      ],
      stubs: { ElDialog: DialogHarness, RouterLink: true },
    },
  })
  mountedPages.push(wrapper)
  return wrapper
}

/**
 * 创建后端统一成功响应。
 * Args:
 *   data: 本次接口返回的数据。
 * Returns:
 *   Response // 包含 success、data 和 message 的 JSON 响应
 */
function createResponse(data: unknown) {
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}

/**
 * 创建后端字段错误响应。
 * Args:
 *   message: 显示给用户的错误。
 *   status: HTTP 状态码。
 *   field: 出错字段。
 * Returns:
 *   Response // 包含错误信息和字段的 JSON 响应
 */
function createFailure(message: string, status: number, field?: string) {
  return new Response(JSON.stringify({ success: false, message, data: { field } }), { status })
}

/**
 * 生成包含正式文字和复核状态的周期记录。
 * Args:
 *   cycleId: 周期编号。
 *   overrides: 覆盖默认记录的字段。
 * Returns:
 *   CycleRecord // 含周期、机器、文字、频率和复核字段的完整记录
 */
function createRecord(cycleId: string, overrides: Partial<CycleRecord> = {}): CycleRecord {
  return {
    cycle_id: cycleId,
    machine_id: '1',
    machine_name: '一号机',
    start_time: '2026-10-03T10:00:00Z',
    finish_time: '2026-10-03T10:00:05Z',
    recognized_lines: ['BATCH20261016G', '1234567A', '003', '45'],
    final_frequency_hz: 52.5,
    evidence_directory: '/evidence',
    needs_review: true,
    review_reason: '请核实文字',
    reviewed_at: null,
    reviewed_lines: null,
    ...overrides,
  }
}

/**
 * 生成服务端分页测量响应。
 * Args:
 *   records: 当前页记录。
 *   page: 当前页码。
 *   totalPages: 服务端总页数。
 * Returns:
 *   Response // 含 records、page、page_size、total 和 total_pages 的响应
 */
function createRecordPage(records: CycleRecord[], page = 1, totalPages = 1) {
  return createResponse({
    records,
    page,
    page_size: 20,
    total: totalPages === 1 ? records.length : totalPages * 20,
    total_pages: totalPages,
  })
}

/**
 * 按显示文字获取页面按钮。
 * Args:
 *   wrapper: 当前页面包装器。
 *   label: 按钮完整文字。
 * Returns:
 *   DOMWrapper // 对应的按钮节点
 */
function getButton(wrapper: VueWrapper, label: string) {
  const button = wrapper.findAll('button').find((candidate) => candidate.text() === label)
  if (!button) throw new Error(`找不到按钮：${label}`)
  return button
}
/** 点击二次确认弹窗的完成按钮。 */
async function confirmReview(wrapper: VueWrapper) {
  const dialogs = wrapper.findAll('[role="dialog"]')
  const confirmation = dialogs[dialogs.length - 1]!
  await confirmation
    .findAll('button')
    .find((button) => button.text().includes('确认完成'))!
    .trigger('click')
}

/**
 * 生成可手动完成的接口读取。
 * Args:
 *   无外部参数。
 * Returns:
 *   object // 可等待并手动结束的响应
 *     promise // 待完成的读取
 *     resolve // 提交本次响应
 */
function createDeferredResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((complete) => {
    resolve = complete
  })
  return { promise, resolve }
}

const machine: Machine = {
  schedule: [{ after_ms: 0, fps: 10 }],
  id: 1,
  machine_name: '一号机',
  camera_serial: 'CAM-1',
  frequency_meter_serial: 'FREQ-1',
  roi_x: 0,
  roi_y: 436,
  roi_width: 1280,
  roi_height: 192,
  enabled: true,
  remark: '生产线 A',
}
const settings: Configuration = {
  camera_exposure_time_us: 1200,
  camera_gain: null,
  camera_line_selector: null,
  camera_line_mode: null,
  camera_line_source: null,
  camera_strobe_enabled: null,
  modbus_serial_port: 'COM3',
  modbus_baudrate: 9600,
  modbus_unit_id: 1,
  minimum_frequency_hz: 10,
  maximum_frequency_hz: 100,
  ocr_result_timeout_ms: 5000,
  max_cycle_open_ms: 15000,
  io_machine_channels: { '1': 0 },
  database_path: '/private/measurements.db',
}

beforeEach(() => {
  // 重置每个测试的连接状态和请求记录。
  configureApi('http://127.0.0.1:8765', 'workflow-token')
  runtime.value = null
  monitoringRequestPending.value = false
  runtimeError.value = ''
  connection.value = 'connected'
  requests.length = 0
  machineEditorRequests = false
  observeCallbacks.length = 0

  // 为机器列表和证据查询提供默认响应，并记录实际请求。
  respond = (url) => {
    if (url.pathname === '/api/v1/records/machines') {
      return createResponse({ machines: [{ machine_id: '1', machine_name: '一号机' }] })
    }
    if (url.pathname.endsWith('/evidence'))
      return createResponse({
        images: [
          {
            image_id: 'evidence-1',
            filename: 'evidence-1.jpg',
            url: '/evidence-1',
            thumbnail_url: '/evidence-1-thumb',
          },
        ],
        state: 'available',
        count: 1,
        page: 1,
        page_size: 24,
        total_pages: 1,
      })
    throw new Error(`未配置接口：${url.pathname}${url.search}`)
  }
  vi.stubGlobal(
    'fetch',
    vi.fn((input: string, options: RequestInit = {}) => {
      const url = new URL(input)
      requests.push({ url, options })
      if (url.pathname === '/api/v1/machines/defaults')
        return Promise.resolve(
          createResponse({ roi_x: 0, roi_y: 436, roi_width: 1280, roi_height: 192 }),
        )
      if (machineEditorRequests && url.pathname === '/api/v1/configuration')
        return Promise.resolve(createResponse({ settings }))
      return Promise.resolve(respond(url, options))
    }),
  )

  // 手动控制可见区域，避免 jsdom 提前触发所有图片读取。
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(callback: IntersectionObserverCallback) {
        observeCallbacks.push(() =>
          callback(
            [{ isIntersecting: true } as IntersectionObserverEntry],
            this as unknown as IntersectionObserver,
          ),
        )
      }
      observe() {}
      disconnect() {}
      unobserve() {}
    },
  )
  vi.stubGlobal(
    'matchMedia',
    vi.fn(() => ({
      matches: true,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    })),
  )
})

afterEach(() => {
  mountedPages.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.useRealTimers()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('日期范围接入', () => {
  it.each([
    ['历史记录', HistoryView, '/api/v1/records', '20'],
    ['异常事件', AbnormalView, '/api/v1/abnormal-events', '20'],
  ] as const)(
    '%s 确定不查询，查询与翻页保留日期参数，重置清空日期',
    async (_label, component, endpoint, pageSize) => {
      // 固定本地日期，并保留真实日历与浮层组件。
      vi.useFakeTimers({ toFake: ['Date'] })
      vi.setSystemTime(new Date(2026, 9, 4, 0, 30))
      respond = (url) => {
        if (url.pathname.endsWith('/machines'))
          return createResponse({ machines: [], machine_ids: [] })
        return createResponse({
          records: [],
          events: [],
          page: Number(url.searchParams.get('page')),
          page_size: Number(pageSize),
          total: 45,
          total_pages: 3,
        })
      }
      const wrapper = mountPage(component)
      const body = new DOMWrapper(document.body)
      await flushPromises()
      const initialCount = requests.length
      expect(
        wrapper
          .get('.filter-actions')
          .findAll('button')
          .slice(-2)
          .map((button) => button.text()),
      ).toEqual(['重置', '查询'])
      expect(wrapper.find('.filter-expanded').exists()).toBe(false)

      // 快捷选择与确定只更新页面条件，不读取服务器。
      await wrapper.get('.date-range-trigger').trigger('click')
      await flushPromises()
      await body
        .findAll('button')
        .find((button) => button.text() === '近 7 天')!
        .trigger('click')
      expect(requests).toHaveLength(initialCount)
      expect(body.find('.date-range-draft').exists()).toBe(true)
      await body
        .findAll('button')
        .find((button) => button.text() === '确定')!
        .trigger('click')
      await flushPromises()
      expect(requests).toHaveLength(initialCount)
      expect(wrapper.get('.date-range-trigger').text()).toBe('2026.09.28 至 10.04')
      await getButton(wrapper, '查询').trigger('click')
      await flushPromises()
      let latest = requests.filter((request) => request.url.pathname === endpoint).at(-1)!
      expect(Object.fromEntries(latest.url.searchParams)).toMatchObject({
        start_date: '2026-09-28',
        end_date: '2026-10-04',
        page: '1',
        page_size: pageSize,
      })

      // 新草稿未查询时，翻页继续沿用已应用日期。
      await wrapper.get('.date-range-trigger').trigger('click')
      await flushPromises()
      await body
        .findAll('button')
        .find((button) => button.text() === '今天')!
        .trigger('click')
      await body
        .findAll('button')
        .find((button) => button.text() === '确定')!
        .trigger('click')
      await wrapper.get('[aria-label="下一页"]').trigger('click')
      await flushPromises()
      latest = requests.filter((request) => request.url.pathname === endpoint).at(-1)!
      expect(Object.fromEntries(latest.url.searchParams)).toMatchObject({
        start_date: '2026-09-28',
        end_date: '2026-10-04',
        page: '2',
      })

      // 重置回到第一页并清除日期参数。
      await getButton(wrapper, '重置').trigger('click')
      await flushPromises()
      latest = requests.filter((request) => request.url.pathname === endpoint).at(-1)!
      expect(latest.url.searchParams.has('start_date')).toBe(false)
      expect(latest.url.searchParams.has('end_date')).toBe(false)
      expect(latest.url.searchParams.get('page')).toBe('1')
      expect(wrapper.get('.date-range-trigger').text()).toBe('不限时间')
    },
  )
})

describe('历史页面工作流', () => {
  it('组合标签只显示有效条件，删除标签使用剩余已应用条件查询', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? createRecordPage([createRecord('combined')], Number(url.searchParams.get('page')), 3)
        : defaultRespond(url, options)
    const wrapper = mountPage(HistoryView)
    await flushPromises()

    // 提交三条文字条件和一条空白追加条件。
    const filterPanel = wrapper.getComponent(RecordFilters)
    filterPanel.vm.$emit('update:modelValue', {
      ...filterPanel.props('modelValue'),
      text_query: '1234567A',
      text_length: '8',
      additional_text_conditions: [
        { length: '3', text: '832' },
        { length: 'long', text: 'BATCH2026' },
        { length: '2', text: ' \t' },
      ],
    })
    await nextTick()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const tags = wrapper.get('[aria-label="已应用筛选条件"]')
    expect(tags.text()).toContain('3 位文字：832')
    expect(tags.text()).toContain('>8 位文字：BATCH2026')
    expect(tags.text()).not.toContain('2 位文字')

    // 翻页后编辑未提交草稿，再删除已应用的追加标签。
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="搜索识别文字"]').setValue('未提交')
    await tags
      .findAll('.el-tag')
      .find((tag) => tag.text().includes('3 位文字'))!
      .get('.el-tag__close')
      .trigger('click')
    await flushPromises()
    const latest = requests.filter((request) => request.url.pathname === '/api/v1/records').at(-1)!
    expect(latest.url.searchParams.get('page')).toBe('1')
    expect(latest.url.searchParams.get('text_query')).toBe('1234567A')
    expect(JSON.parse(latest.url.searchParams.get('additional_text_conditions')!)).toEqual([
      { length: 'long', text: 'BATCH2026' },
    ])
    expect(tags.text()).not.toContain('3 位文字')
  })

  it('查询才应用筛选，翻页沿用已应用值，重置返回第一页', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? createRecordPage(
            [createRecord(`page-${url.searchParams.get('page')}`)],
            Number(url.searchParams.get('page')),
            3,
          )
        : defaultRespond(url, options)
    const wrapper = mountPage(HistoryView)
    await flushPromises()

    // 编辑筛选不立即请求服务器。
    const initialCount = requests.length
    await wrapper.get('[aria-label="搜索识别文字"]').setValue(' ab + c ')
    await updateFilter(wrapper, '[aria-label="复核状态"]', 'pending')
    await updateFilter(wrapper, '[aria-label="机器"]', '1')
    expect(requests).toHaveLength(initialCount)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    let latest = requests.filter((request) => request.url.pathname === '/api/v1/records').at(-1)!
    expect(Object.fromEntries(latest.url.searchParams)).toMatchObject({
      text_query: ' ab + c ',
      review_status: 'pending',
      machine_id: '1',
      page: '1',
      page_size: '20',
    })

    // 翻页使用已提交条件，不偷用仍在编辑的文字。
    await wrapper.get('[aria-label="搜索识别文字"]').setValue('尚未提交')
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    latest = requests.filter((request) => request.url.pathname === '/api/v1/records').at(-1)!
    expect(latest.url.searchParams.get('text_query')).toBe(' ab + c ')
    expect(latest.url.searchParams.get('page')).toBe('2')
    expect(wrapper.text()).toContain('第 2 / 3 页')

    await getButton(wrapper, '重置').trigger('click')
    await flushPromises()
    latest = requests.filter((request) => request.url.pathname === '/api/v1/records').at(-1)!
    expect(latest.url.searchParams.has('text_query')).toBe(false)
    expect(latest.url.searchParams.get('page')).toBe('1')
    expect((wrapper.get('[aria-label="搜索识别文字"]').element as HTMLInputElement).value).toBe('')
  })

  it('同时填写主文字和附加文字时发送组合查询', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? createRecordPage([createRecord('filter-1')])
        : defaultRespond(url, options)
    const wrapper = mountPage(HistoryView)
    const body = new DOMWrapper(document.body)
    await flushPromises()
    const initialRecordRequestCount = requests.filter(
      (request) => request.url.pathname === '/api/v1/records',
    ).length
    await wrapper.get('[aria-label="搜索识别文字"]').setValue('BATCH')
    await wrapper.get('.add-text-condition-button').trigger('click')
    await flushPromises()
    await body
      .findAll('.el-dropdown-menu li')
      .find((item) => item.text() === '追加 8 位文字')!
      .trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="8 位文字"]').setValue('1234567A')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(requests.filter((request) => request.url.pathname === '/api/v1/records')).toHaveLength(
      initialRecordRequestCount + 1,
    )
    const latest = requests.filter((request) => request.url.pathname === '/api/v1/records').at(-1)!
    expect(latest.url.searchParams.get('text_query')).toBe('BATCH')
    expect(JSON.parse(latest.url.searchParams.get('additional_text_conditions')!)).toEqual([
      { length: '8', text: '1234567A' },
    ])
  })

  it('追加长文本后显示统一的位数标签', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? createRecordPage([createRecord('filter-long')])
        : defaultRespond(url, options)
    const wrapper = mountPage(HistoryView)
    const body = new DOMWrapper(document.body)
    await flushPromises()
    await wrapper.get('.add-text-condition-button').trigger('click')
    await flushPromises()
    await body
      .findAll('.el-dropdown-menu li')
      .find((item) => item.text() === '追加 >8 位文字')!
      .trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label=">8 位文字"]').setValue('ABC123')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(wrapper.get('[aria-label="已应用筛选条件"]').text()).toContain('>8 位文字：ABC123')
  })

  it('主位数没有关键词时仍与附加文字组合查询', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? createRecordPage([createRecord('filter-length-combination')])
        : defaultRespond(url, options)
    const wrapper = mountPage(HistoryView)
    const body = new DOMWrapper(document.body)
    await flushPromises()
    const initialRecordRequestCount = requests.filter(
      (request) => request.url.pathname === '/api/v1/records',
    ).length
    await updateFilter(wrapper, '[aria-label="完整行位数"]', '8')
    await wrapper.get('.add-text-condition-button').trigger('click')
    await flushPromises()
    await body
      .findAll('.el-dropdown-menu li')
      .find((item) => item.text() === '追加 >8 位文字')!
      .trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label=">8 位文字"]').setValue('ABC123')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(requests.filter((request) => request.url.pathname === '/api/v1/records')).toHaveLength(
      initialRecordRequestCount + 1,
    )
    const latest = requests.filter((request) => request.url.pathname === '/api/v1/records').at(-1)!
    expect(latest.url.searchParams.has('text_query')).toBe(false)
    expect(latest.url.searchParams.get('text_length')).toBe('8')
    expect(JSON.parse(latest.url.searchParams.get('additional_text_conditions')!)).toEqual([
      { length: 'long', text: 'ABC123' },
    ])
  })

  it('只填写一个附加文字条件时保留追加参数和标签', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? createRecordPage([createRecord('filter-2')])
        : defaultRespond(url, options)
    const wrapper = mountPage(HistoryView)
    const body = new DOMWrapper(document.body)
    await flushPromises()
    await wrapper.get('.add-text-condition-button').trigger('click')
    await flushPromises()
    await body
      .findAll('.el-dropdown-menu li')
      .find((item) => item.text().includes('3 位文字'))!
      .trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="3 位文字"]').setValue('123')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const latest = requests.filter((request) => request.url.pathname === '/api/v1/records').at(-1)!
    expect(latest.url.searchParams.has('text_query')).toBe(false)
    expect(latest.url.searchParams.has('text_length')).toBe(false)
    expect(JSON.parse(latest.url.searchParams.get('additional_text_conditions')!)).toEqual([
      { length: '3', text: '123' },
    ])
    expect(wrapper.get('[aria-label="已应用筛选条件"]').text()).toContain('3 位文字：123')
  })

  it.each(['jpg', 'bmp'])('%s 证据复核失败后可原样重试并只刷新保存结果', async (imageFormat) => {
    let record = createRecord('review-1')
    let failSave = true
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return createRecordPage([record])
      if (url.pathname === '/api/v1/records/review-1') return createResponse({ record })
      if (url.pathname.endsWith('/evidence'))
        return createResponse({
          images: [
            {
              image_id: 'evidence-1',
              filename: `evidence-1.${imageFormat}`,
              url: '/evidence-1',
              thumbnail_url: '/evidence-1-thumb',
            },
          ],
          state: 'available',
          count: 1,
          page: 1,
          page_size: 6,
          total_pages: 1,
        })
      if (url.pathname === '/api/v1/records/review-1/review') {
        if (failSave) return createFailure('复核保存失败，请重试', 503)
        record = { ...record, reviewed_at: '2026-10-03T11:00:00Z', reviewed_lines: ['CORRECTED'] }
        return createResponse({ record })
      }
      return defaultRespond(url, options)
    }
    const wrapper = mountPage(HistoryView)
    await flushPromises()
    await wrapper.get('[aria-label="查看周期 review-1"]').trigger('click')
    await flushPromises()
    expect(requests.some((request) => request.url.pathname.endsWith('/evidence'))).toBe(true)
    await wrapper.get('.evidence-select-checkbox input').setValue(true)

    await setReviewField(wrapper, '8位文字', '1234567A')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看周期 review-1"]').trigger('click')
    await flushPromises()
    expect(getReviewField(wrapper, '8位文字')).toBe('1234567A')
    await wrapper.get('.evidence-select-checkbox input').setValue(true)
    await getButton(wrapper, '完成复核').trigger('click')
    await confirmReview(wrapper)
    await flushPromises()
    expect(wrapper.get('.history-review-editor .el-alert--error').text()).toContain('复核保存失败')
    expect(getReviewField(wrapper, '8位文字')).toBe('1234567A')

    // 提交时保留各输入区域的类别。
    failSave = false
    await getButton(wrapper, '完成复核').trigger('click')
    await confirmReview(wrapper)
    await flushPromises()
    const reviewRequests = requests.filter((request) => request.url.pathname.endsWith('/review'))
    expect(reviewRequests).toHaveLength(2)
    expect(JSON.parse(reviewRequests[1].options.body as string)).toEqual({
      reviewed_items: [
        { category: '>8', text: 'BATCH20261016G' },
        { category: '8', text: '1234567A' },
        { category: '3', text: '003' },
        { category: '2', text: '45' },
      ],
      selected_image_ids: ['evidence-1'],
    })
    expect(wrapper.text()).toContain('复核结果已保存。')
    expect(wrapper.text()).toContain('CORRECTED')
    expect(wrapper.find('.history-review-editor').exists()).toBe(false)
  })

  it('关闭并重开详情不覆盖用户主动清空的复核草稿', async () => {
    const record = createRecord('blank-draft')
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return createRecordPage([record])
      if (url.pathname === '/api/v1/records/blank-draft') return createResponse({ record })
      return defaultRespond(url, options)
    }
    const wrapper = mountPage(HistoryView)
    await flushPromises()
    await wrapper.get('[aria-label="查看周期 blank-draft"]').trigger('click')
    await flushPromises()
    await setReviewField(wrapper, '2位文字', '')
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await wrapper.get('[aria-label="查看周期 blank-draft"]').trigger('click')
    await flushPromises()
    expect(getReviewField(wrapper, '2位文字')).toBe('')
    await wrapper.get('.evidence-select-checkbox input').setValue(true)
    await getButton(wrapper, '完成复核').trigger('click')
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    expect(wrapper.findAll('[role="dialog"]')).toHaveLength(2)
  })
})

describe('历史页面延迟读取与缓存', () => {
  it('打开详情才读取内嵌证据，关闭详情取消进行中的读取', async () => {
    const record = createRecord('tab-evidence')
    const evidenceResponse = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return createRecordPage([record])
      if (url.pathname === '/api/v1/records/tab-evidence') return createResponse({ record })
      if (url.pathname.endsWith('/evidence')) return evidenceResponse.promise
      return defaultRespond(url, options)
    }
    const wrapper = mountPage(HistoryView)
    await flushPromises()
    expect(requests.some((request) => request.url.pathname.endsWith('/evidence'))).toBe(false)
    await wrapper.get('[aria-label="查看周期 tab-evidence"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('OCR 识别结果')

    const evidenceRequest = requests.find((request) => request.url.pathname.endsWith('/evidence'))!
    expect(evidenceRequest.url.searchParams.get('page_size')).toBe('6')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await flushPromises()
    expect(evidenceRequest.options.signal?.aborted).toBe(true)
    evidenceResponse.resolve(
      createResponse({
        images: [],
        state: 'no_images',
        count: 0,
        page: 1,
        page_size: 24,
        total_pages: 1,
      }),
    )
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.find('[aria-label="证据图片"]').exists()).toBe(false)
  })

  it('缓存离页关闭详情，返回刷新列表后仍保留未提交复核草稿', async () => {
    const record = createRecord('cached-review')
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return createRecordPage([record])
      if (url.pathname === '/api/v1/records/cached-review') return createResponse({ record })
      return defaultRespond(url, options)
    }
    const showHistory = ref(true)
    const navigation = defineComponent({
      components: { HistoryView },
      setup: () => ({ showHistory }),
      template: '<KeepAlive><HistoryView v-if="showHistory" /><div v-else>另一页</div></KeepAlive>',
    })
    const wrapper = mountPage(navigation)
    await flushPromises()
    await wrapper.get('[aria-label="查看周期 cached-review"]').trigger('click')
    await flushPromises()
    await setReviewField(wrapper, '>8位文字', 'DRAFT20261016X')
    showHistory.value = false
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    showHistory.value = true
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(requests.filter((request) => request.url.pathname === '/api/v1/records')).toHaveLength(2)
    await wrapper.get('[aria-label="查看周期 cached-review"]').trigger('click')
    await flushPromises()
    expect(getReviewField(wrapper, '>8位文字')).toBe('DRAFT20261016X')
    expect(
      requests.filter((request) => request.url.pathname === '/api/v1/records/cached-review'),
    ).toHaveLength(2)
  })
})

describe('机器页面工作流', () => {
  beforeEach(() => {
    machineEditorRequests = true
  })
  it('快捷切换启用状态仅提交已保存配置，并同步草稿中的启用字段', async () => {
    let savedMachine = { ...machine }
    respond = (url, options) => {
      if (options.method === 'PUT') {
        savedMachine = { ...savedMachine, ...JSON.parse(options.body as string) }
        return createResponse({ machine_id: machine.id })
      }
      return createResponse({ machines: [savedMachine] })
    }
    const wrapper = mountPage(MachinesView)
    await flushPromises()

    // 保留尚未提交的机器名称草稿。
    await getButton(wrapper, '编辑').trigger('click')
    await wrapper.get('input:not([type="checkbox"])').setValue('尚未保存的名称')
    await getButton(wrapper, '稍后继续').trigger('click')

    // Esc 关闭菜单后恢复焦点，不发送保存请求。
    const trigger = wrapper.get('.machine-enabled-trigger')
    ;(trigger.element as HTMLButtonElement).focus()
    await trigger.trigger('keydown', { key: 'ArrowDown' })
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    await new DOMWrapper(document.body)
      .get('[role="menuitem"]')
      .trigger('keydown', { key: 'Escape' })
    await flushPromises()
    // 等待菜单组件当前轮次的焦点回调。
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(document.activeElement).toBe(trigger.element)
    expect(requests.some((request) => request.options.method)).toBe(false)

    // 键盘打开菜单并停用机器，提交内容使用已保存的名称。
    await wrapper.get('.machine-enabled-trigger').trigger('keydown', { key: 'ArrowDown' })
    await flushPromises()
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    const menuItem = new DOMWrapper(document.body).get('[role="menuitem"]')
    expect(menuItem.text()).toBe('停用机器')
    await menuItem.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    const update = requests.find((request) => request.options.method === 'PUT')!
    expect(JSON.parse(update.options.body as string)).toEqual({
      machine_name: machine.machine_name,
      camera_serial: machine.camera_serial,
      frequency_meter_serial: machine.frequency_meter_serial,
      enabled: false,
      remark: machine.remark,
    })
    expect(wrapper.get('.machine-enabled-trigger').text()).toBe('未启用')

    // 再次编辑保留其他草稿内容，启用字段跟随已保存状态。
    await getButton(wrapper, '编辑').trigger('click')
    expect((wrapper.get('input:not([type="checkbox"])').element as HTMLInputElement).value).toBe(
      '尚未保存的名称',
    )
    expect((wrapper.get('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(false)
    await getButton(wrapper, '稍后继续').trigger('click')
    await wrapper.get('.machine-enabled-trigger').trigger('keydown', { key: 'ArrowDown' })
    await flushPromises()
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    await new DOMWrapper(document.body).get('[role="menuitem"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.machine-enabled-trigger').text()).toBe('已启用')
    expect(requests.filter((request) => request.options.method === 'PUT')).toHaveLength(2)
    expect(
      requests
        .filter((request) => request.options.method)
        .every((request) => request.url.pathname.startsWith('/api/v1/machines')),
    ).toBe(true)
  })

  it('启用状态保存期间禁止重复操作，失败保留原状态并可重试', async () => {
    const updateResponse = createDeferredResponse()
    respond = (url, options) =>
      options.method === 'PUT' ? updateResponse.promise : createResponse({ machines: [machine] })
    const wrapper = mountPage(MachinesView)
    await flushPromises()
    await wrapper.get('.machine-enabled-trigger').trigger('keydown', { key: 'ArrowDown' })
    await flushPromises()
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    await new DOMWrapper(document.body).get('[role="menuitem"]').trigger('click')
    await flushPromises()

    // 请求完成前保留原状态并锁定配置操作。
    expect(wrapper.get('.machine-enabled-trigger').text()).toBe('已启用')
    expect(wrapper.get('.machine-enabled-trigger').attributes('disabled')).toBeDefined()
    expect(getButton(wrapper, '编辑').attributes('disabled')).toBeDefined()
    expect(getButton(wrapper, '添加机器').attributes('disabled')).toBeDefined()
    updateResponse.resolve(createFailure('机器正在使用', 409))
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('机器正在使用')
    expect(wrapper.get('.machine-enabled-trigger').text()).toBe('已启用')
    expect(wrapper.get('.machine-enabled-trigger').attributes('disabled')).toBeUndefined()
    expect(requests.filter((request) => request.options.method === 'PUT')).toHaveLength(1)

    // 重试成功后更新状态并清除错误。
    respond = (url, options) =>
      options.method === 'PUT'
        ? createResponse({ machine_id: machine.id })
        : createResponse({ machines: [{ ...machine, enabled: false }] })
    await wrapper.get('.machine-enabled-trigger').trigger('keydown', { key: 'ArrowDown' })
    await flushPromises()
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    await new DOMWrapper(document.body).get('[role="menuitem"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.machine-enabled-trigger').text()).toBe('未启用')
    expect(wrapper.find('.el-alert--error').exists()).toBe(false)
  })

  it('六台机器在同一表格按固定字段展示，长字段可查看完整内容', async () => {
    const machines = Array.from({ length: 6 }, (_, index) => ({
      ...machine,
      id: index + 1,
      machine_name: index === 0 ? '长机器名称'.repeat(12) : `${index + 1} 号机`,
      camera_serial: `CAM-${index + 1}-${'A'.repeat(40)}`,
      frequency_meter_serial: `FREQ-${index + 1}`,
      enabled: index !== 5,
      created_at: '2026-10-01 08:00:00',
      updated_at: '2026-10-04 02:00:00',
    }))
    respond = () => createResponse({ machines })
    const wrapper = mountPage(MachinesView)
    await flushPromises()

    // 列表按业务字段对齐，不展示卡片占位和虚构在线状态。
    expect(wrapper.get('.table-heading').text()).toContain('6 台机器')
    expect(wrapper.findAll('th').map((column) => column.text())).toEqual([
      'ID',
      '机器名称',
      '相机序列号',
      '频率仪序列号',
      '识别区域',
      '拍摄时间表',
      '更新时间',
      '启用状态',
      '操作',
    ])
    const rows = wrapper.findAll('.machine-table .el-table__row')
    expect(rows).toHaveLength(6)
    expect(rows[0].findAll('td')[1].text()).toBe(machines[0].machine_name)
    expect(rows[0].findAll('td')[2].text()).toBe(machines[0].camera_serial)
    expect(rows[0].get('tbody .machine-updated').text()).toBe(formatDate('2026-10-04T02:00:00Z'))
    expect(rows[5].get('.machine-enabled-trigger').text()).toBe('未启用')
    expect(wrapper.find('.equipment-grid').exists()).toBe(false)
    expect(wrapper.findComponent({ name: 'ElTable' }).exists()).toBe(true)

    // 编辑窗口保留创建时间、备注和三个必填字段的输入边界。
    await rows[0].get('[aria-label^="编辑 "]').trigger('click')
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('.machine-metadata').text()).toContain(formatDate('2026-10-01T08:00:00Z'))
    expect(
      dialog
        .findAll('input[maxlength="200"]')
        .every(
          (input) =>
            input.attributes('maxlength') === '200' && input.attributes('required') !== undefined,
        ),
    ).toBe(true)
    expect(dialog.get('textarea').attributes('maxlength')).toBe('2000')
    expect((dialog.get('textarea').element as HTMLTextAreaElement).value).toBe('生产线 A')
    expect(
      dialog
        .get('.dialog-actions')
        .findAll('button')
        .map((button) => button.text()),
    ).toEqual(['稍后继续', '保存机器'])
  })

  it('监测占用时统一禁止编辑机器信息、时间表、新增和移除', async () => {
    respond = () => createResponse({ machines: [machine] })
    const wrapper = mountPage(MachinesView)
    await flushPromises()
    expect(wrapper.get('tbody .machine-updated').text()).toBe('—')

    // 已打开的草稿在监测状态改变后仍保留，但不允许保存。
    await getButton(wrapper, '编辑').trigger('click')
    await wrapper.get('input:not([type="checkbox"])').setValue('保留中的修改')
    runtime.value = {
      status: 'starting',
      running: true,
      failure: '',
      failure_summary: '',
      cleanup_failed: false,
      started_at: null,
      sequence: 1,
      machines: [],
      cycles: [],
    }
    await nextTick()
    expect(getButton(wrapper, '保存机器').attributes('disabled')).toBeDefined()
    await getButton(wrapper, '稍后继续').trigger('click')

    // 启动、运行和停止清理阶段使用同一个真实占用标志。
    for (const status of ['starting', 'running', 'stopping'] as const) {
      runtime.value = { ...runtime.value!, status, running: true }
      await nextTick()
      expect(getButton(wrapper, '添加机器').attributes('disabled')).toBeDefined()
      expect(getButton(wrapper, '编辑').attributes('disabled')).toBeDefined()
      expect(wrapper.get('.machine-enabled-trigger').attributes('disabled')).toBeDefined()
      expect(wrapper.get('[aria-label="移除 一号机"]').attributes('disabled')).toBeDefined()
      expect(wrapper.get('.el-alert').text()).toContain('尚未完全停止')
    }
    expect(requests.every((request) => !request.options.method)).toBe(true)

    // 完全停止后恢复操作并继续原草稿。
    runtime.value = { ...runtime.value!, status: 'stopped', running: false }
    await nextTick()
    await getButton(wrapper, '编辑').trigger('click')
    await flushPromises()
    expect((wrapper.get('input:not([type="checkbox"])').element as HTMLInputElement).value).toBe(
      '保留中的修改',
    )
    expect(getButton(wrapper, '保存机器').attributes('disabled')).toBeUndefined()
  })

  it('新建草稿可关闭后继续，创建成功后清空新建表单', async () => {
    const machines = [machine]
    respond = (url, options) => {
      if (url.pathname === '/api/v1/machines' && options.method === 'POST') {
        machines.push({ id: 2, ...JSON.parse(options.body as string) })
        return createResponse({ machine: machines[1] })
      }
      if (url.pathname === '/api/v1/machines') return createResponse({ machines })
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const wrapper = mountPage(MachinesView)
    await flushPromises()
    await getButton(wrapper, '添加机器').trigger('click')
    await flushPromises()
    const fields = wrapper.findAll('[role="dialog"] input[maxlength="200"]')
    await fields[0].setValue('二号机')
    await fields[1].setValue('CAM-2')
    await fields[2].setValue('FREQ-2')
    await wrapper.get('textarea').setValue('新生产线')
    await wrapper.get('[aria-label="第1档帧率"]').setValue('10')
    await getButton(wrapper, '稍后继续').trigger('click')
    await getButton(wrapper, '添加机器').trigger('click')
    await flushPromises()
    expect((wrapper.get('[role="dialog"] input').element as HTMLInputElement).value).toBe('二号机')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const create = requests.find((request) => request.options.method === 'POST')!
    expect(JSON.parse(create.options.body as string)).toEqual({
      machine_name: '二号机',
      camera_serial: 'CAM-2',
      frequency_meter_serial: 'FREQ-2',
      enabled: true,
      remark: '新生产线',
      roi_x: 0,
      roi_y: 436,
      roi_width: 1280,
      roi_height: 192,
      schedule: [{ after_ms: 0, fps: 10 }],
    })
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('机器已添加')
    expect(wrapper.findAll('.machine-table .el-table__row')).toHaveLength(2)
    await getButton(wrapper, '添加机器').trigger('click')
    expect((wrapper.get('[role="dialog"] input').element as HTMLInputElement).value).toBe('')
  })

  it('删除等待期间禁止新编辑，缓存离页后完成删除并在返回时刷新列表', async () => {
    const deleteResponse = createDeferredResponse()
    let removed = false
    respond = (url, options) => {
      if (url.pathname === '/api/v1/machines/1' && options.method === 'DELETE')
        return deleteResponse.promise
      if (url.pathname === '/api/v1/machines')
        return createResponse({ machines: removed ? [] : [machine] })
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const showMachines = ref(true)
    const navigation = defineComponent({
      components: { MachinesView },
      setup: () => ({ showMachines }),
      template:
        '<KeepAlive><MachinesView v-if="showMachines" /><div v-else>另一页</div></KeepAlive>',
    })
    const wrapper = mountPage(navigation)
    await flushPromises()
    await wrapper.get('[aria-label="移除 一号机"]').trigger('click')
    await getButton(wrapper, '确认移除').trigger('click')
    expect(getButton(wrapper, '添加机器').attributes('disabled')).toBeDefined()
    expect(getButton(wrapper, '编辑').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[aria-label="移除 一号机"]').attributes('disabled')).toBeDefined()
    await getButton(wrapper, '添加机器').trigger('click')
    expect(wrapper.findAll('[role="dialog"]')).toHaveLength(1)
    expect(wrapper.get('[role="dialog"]').attributes('aria-label')).toBe('移除机器？')
    expect(wrapper.find('form').exists()).toBe(false)

    // 离页清空确认对象后，已提交请求仍按原机器编号完成。
    showMachines.value = false
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    removed = true
    deleteResponse.resolve(createResponse({}))
    await flushPromises()
    const readsBeforeReturn = requests.filter(
      (request) => request.url.pathname === '/api/v1/machines',
    ).length
    showMachines.value = true
    await flushPromises()
    expect(requests.filter((request) => request.url.pathname === '/api/v1/machines')).toHaveLength(
      readsBeforeReturn + 1,
    )
    expect(requests.filter((request) => request.options.method === 'DELETE')).toHaveLength(1)
    expect(wrapper.text()).toContain('机器已移除，已保存的周期记录仍可查询。')
    expect(wrapper.find('.machine-table .el-table__row').exists()).toBe(false)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(getButton(wrapper, '添加机器').attributes('disabled')).toBeUndefined()
    await getButton(wrapper, '添加机器').trigger('click')
    expect(wrapper.get('[role="dialog"]').attributes('aria-label')).toBe('添加机器')
  })

  it('编辑字段错误保留草稿，删除必须经过页面确认且失败可重试', async () => {
    let removed = false
    let rejectDelete = true
    respond = (url, options) => {
      if (options.method === 'PUT') return createFailure('相机序列号重复', 400, 'camera_serial')
      if (options.method === 'DELETE') {
        if (rejectDelete) return createFailure('机器正在使用', 409)
        removed = true
        return createResponse({})
      }
      if (url.pathname === '/api/v1/machines')
        return createResponse({ machines: removed ? [] : [machine] })
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const wrapper = mountPage(MachinesView)
    await flushPromises()
    await getButton(wrapper, '编辑').trigger('click')
    await flushPromises()
    await wrapper.findAll('[role="dialog"] input')[1].setValue('DUPLICATE')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toBe('相机序列号重复')
    expect((wrapper.get('[aria-invalid="true"]').element as HTMLInputElement).value).toBe(
      'DUPLICATE',
    )
    await getButton(wrapper, '稍后继续').trigger('click')
    await getButton(wrapper, '编辑').trigger('click')
    expect((wrapper.findAll('[role="dialog"] input')[1].element as HTMLInputElement).value).toBe(
      'DUPLICATE',
    )
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')

    await wrapper.get('[aria-label="移除 一号机"]').trigger('click')
    expect(requests.some((request) => request.options.method === 'DELETE')).toBe(false)
    await getButton(wrapper, '保留机器').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    await wrapper.get('[aria-label="移除 一号机"]').trigger('click')
    await getButton(wrapper, '确认移除').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toBe('机器正在使用')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(true)
    rejectDelete = false
    await getButton(wrapper, '确认移除').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('已保存的周期记录仍可查询')
    expect(wrapper.find('.machine-table .el-table__row').exists()).toBe(false)
  })
})

describe('配置页面工作流', () => {
  it('非有限配置显示原始文字，未修正时原样提交，修正后保存真实数值', async () => {
    respond = (url, options) => {
      if (url.pathname === '/api/v1/machines') return createResponse({ machines: [machine] })
      if (options.method === 'PUT') {
        const submitted = JSON.parse(options.body as string)
        if (submitted.settings.camera_gain === 'NaN')
          return createFailure('增益必须为有限数值', 400, 'camera_gain')
        return createResponse({
          settings: { ...settings, ...submitted.settings },
          revision: 'revision-2',
        })
      }
      return createResponse({
        settings: { ...settings, camera_gain: 'NaN' },
        revision: 'revision-1',
        invalid_fields: [{ field: 'camera_gain', raw_value: 'NaN', message: '增益必须为有限数值' }],
      })
    }
    const wrapper = mountPage(ConfigurationView)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('camera_gain = NaN')
    expect(wrapper.get('#camera_gain').attributes('type')).toBe('text')
    expect(wrapper.get('#camera_gain').attributes('aria-invalid')).toBe('true')
    expect((wrapper.get('#camera_gain').element as HTMLInputElement).value).toBe('NaN')

    // 修改其他字段后提交，错误值必须保持原始字符串。
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const invalidSave = requests.find((request) => request.options.method === 'PUT')!
    expect(JSON.parse(invalidSave.options.body as string).settings.camera_gain).toBe('NaN')
    expect((wrapper.get('#camera_gain').element as HTMLInputElement).value).toBe('NaN')
    expect(wrapper.text()).toContain('增益必须为有限数值')

    // 修正后恢复数值输入，保存载荷不再包含特殊字符串。
    ;(wrapper.get('#camera_gain').element as HTMLInputElement).focus()
    await wrapper.get('#camera_gain').setValue('2.5')
    await flushPromises()
    expect(wrapper.get('#camera_gain').attributes('type')).toBe('number')
    expect(document.activeElement).toBe(wrapper.get('#camera_gain').element)
    expect(wrapper.text()).not.toContain('camera_gain = NaN')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const validSave = requests.filter((request) => request.options.method === 'PUT').at(-1)!
    expect(JSON.parse(validSave.options.body as string).settings.camera_gain).toBe(2.5)
    expect(wrapper.get('#camera_gain').attributes('aria-invalid')).toBe('false')
    expect(wrapper.text()).toContain('配置已保存')
    expect(wrapper.get('.configuration-footer .el-tag').text()).toBe('已保存')
    expect(getButton(wrapper, '保存配置').attributes('disabled')).toBeDefined()
  })

  it('版本冲突保留草稿并阻止覆盖，确认重新读取后使用最新版本保存', async () => {
    let revision = 'revision-1'
    let conflict = true
    let savedSettings = { ...settings }
    respond = (url, options) => {
      if (url.pathname === '/api/v1/machines') return createResponse({ machines: [machine] })
      if (options.method === 'PUT') {
        if (conflict) return createFailure('配置已被其他进程修改', 409)
        savedSettings = { ...settings, ...JSON.parse(options.body as string).settings }
        return createResponse({ settings: savedSettings, revision: 'revision-3' })
      }
      return createResponse({ settings: savedSettings, revision })
    }
    const wrapper = mountPage(ConfigurationView)
    await flushPromises()
    await wrapper.get('#modbus_serial_port').setValue('COM9')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const firstSave = requests.find((request) => request.options.method === 'PUT')!
    expect(JSON.parse(firstSave.options.body as string).revision).toBe('revision-1')
    expect((wrapper.get('#modbus_serial_port').element as HTMLInputElement).value).toBe('COM9')
    expect(wrapper.text()).toContain('草稿仍保留')
    expect(getButton(wrapper, '保存配置').attributes('disabled')).toBeDefined()

    // 取消重新读取不丢弃本地草稿，也不发送读取请求。
    const readCount = requests.length
    await getButton(wrapper, '重新读取').trigger('click')
    await getButton(wrapper, '保留草稿').trigger('click')
    expect(requests).toHaveLength(readCount)
    expect((wrapper.get('#modbus_serial_port').element as HTMLInputElement).value).toBe('COM9')
    revision = 'revision-2'
    savedSettings.modbus_serial_port = 'COM4'
    await getButton(wrapper, '重新读取').trigger('click')
    await getButton(wrapper, '放弃草稿并读取').trigger('click')
    await flushPromises()
    expect((wrapper.get('#modbus_serial_port').element as HTMLInputElement).value).toBe('COM4')
    expect(wrapper.get('.configuration-footer .el-tag').text()).toBe('已保存')

    conflict = false
    await wrapper.get('#modbus_serial_port').setValue('COM7')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const lastSave = requests.filter((request) => request.options.method === 'PUT').at(-1)!
    expect(JSON.parse(lastSave.options.body as string).revision).toBe('revision-2')
    expect(wrapper.text()).toContain('配置已保存')
    expect(getButton(wrapper, '保存配置').attributes('disabled')).toBeDefined()
  })
})

/**
 * 创建保留实时页和异常页的真实路由测试宿主。
 * Args:
 *   location: 首次打开的地址。
 * Returns:
 *   object // 已完成首次加载的测试宿主
 *     wrapper // 页面节点和交互入口
 *     router // 导航及路由状态
 */
async function mountMonitoringRouter(location: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: RealtimeView },
      { path: '/abnormal', component: AbnormalView },
    ],
  })
  await router.push(location)
  await router.isReady()
  const host = defineComponent({
    template:
      '<RouterView v-slot="{ Component }"><KeepAlive><component :is="Component" /></KeepAlive></RouterView>',
  })
  const wrapper = mountPage(host, router)
  await flushPromises()
  return { wrapper, router }
}

describe('异常页面工作流', () => {
  beforeEach(() => {
    respond = (url) => {
      if (url.pathname === '/api/v1/machines')
        return createResponse({
          machines: [machine, { ...machine, id: 2, machine_name: '二号机' }],
        })
      if (url.pathname === '/api/v1/abnormal-events/machines')
        return createResponse({ machine_ids: ['1'] })
      if (url.pathname === '/api/v1/records/summary')
        return createResponse({ recognition_count: 0, pending_review_count: 0 })
      return createResponse({
        events: [],
        page: Number(url.searchParams.get('page')),
        page_size: 20,
        total: 45,
        total_pages: 3,
      })
    }
  })

  it('缓存页每次从机器入口进入都重置旧日期和分页，并补齐未缓存机器选项', async () => {
    runtime.value = createLayoutSnapshot()
    const { wrapper, router } = await mountMonitoringRouter('/abnormal?machine_id=1')
    const listRequests = () =>
      requests.filter((request) => request.url.pathname === '/api/v1/abnormal-events')
    expect(listRequests()).toHaveLength(1)

    // 先保存旧机器日期和第三页，再离开缓存页面。
    wrapper
      .findComponent(DateRangeFilter)
      .vm.$emit('update:range', { start_date: '2026-09-01', end_date: '2026-09-30' })
    await nextTick()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('page')).toBe('3')
    expect(listRequests().at(-1)!.url.searchParams.get('start_date')).toBeTruthy()
    const beforeLeave = listRequests().length
    await router.push('/')
    await flushPromises()
    expect(listRequests()).toHaveLength(beforeLeave)

    // 从故障入口进入未缓存选项中的机器，只执行一次查询。
    await wrapper.get('.machine-failure-overlay button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query.machine_id).toBe('2')
    expect(listRequests()).toHaveLength(beforeLeave + 1)
    expect(Object.fromEntries(listRequests().at(-1)!.url.searchParams)).toEqual({
      machine_id: '2',
      page: '1',
      page_size: '20',
    })
    expect(
      findSelect(wrapper, 'select[aria-label="异常来源"]')
        .findAllComponents(ElOption)
        .find((option) => option.props('value') === '2')!
        .props('label'),
    ).toBe('二号机')
    expect(findSelect(wrapper, 'select[aria-label="异常来源"]').props('modelValue')).toBe('2')
    expect(wrapper.findComponent(DateRangeFilter).props()).toMatchObject({
      startDate: '',
      endDate: '',
    })

    // 手动筛选不会被普通数据更新或无关路由字段覆盖。
    await updateFilter(wrapper, '[aria-label="异常来源"]', '1')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    runtime.value = { ...runtime.value!, sequence: 99 }
    await router.replace('/abnormal?machine_id=2&view=list')
    await flushPromises()
    expect(listRequests().at(-1)!.url.searchParams.get('machine_id')).toBe('1')
    const beforeReturn = listRequests().length
    await router.push('/')
    await flushPromises()
    await wrapper.get('.machine-failure-overlay button').trigger('click')
    await flushPromises()
    expect(listRequests()).toHaveLength(beforeReturn + 1)
    expect(listRequests().at(-1)!.url.searchParams.get('machine_id')).toBe('2')
    expect(findSelect(wrapper, 'select[aria-label="异常来源"]').props('modelValue')).toBe('2')
  })

  it('当前页切换机器取消旧读取，未知目标显示 ID，迟到响应不能覆盖新列表', async () => {
    const oldResponse = createDeferredResponse()
    const latestResponse = createDeferredResponse()
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/abnormal-events')
        return url.searchParams.get('machine_id') === '1'
          ? oldResponse.promise
          : latestResponse.promise
      return defaultRespond(url, options)
    }
    const { wrapper, router } = await mountMonitoringRouter('/abnormal?machine_id=1')
    const oldRequest = requests.find(
      (request) => request.url.pathname === '/api/v1/abnormal-events',
    )!
    await router.push('/abnormal?machine_id=retired-7')
    await flushPromises()
    expect((oldRequest.options.signal as AbortSignal).aborted).toBe(true)
    expect(
      findSelect(wrapper, 'select[aria-label="异常来源"]')
        .findAllComponents(ElOption)
        .find((option) => option.props('value') === 'retired-7')!
        .props('label'),
    ).toBe('retired-7')
    expect(
      requests.filter((request) => request.url.pathname === '/api/v1/abnormal-events'),
    ).toHaveLength(2)

    // 新机器响应先完成，旧响应随后返回也不能改变页码和总数。
    latestResponse.resolve(
      createResponse({ events: [], page: 1, page_size: 20, total: 0, total_pages: 1 }),
    )
    await flushPromises()
    oldResponse.resolve(
      createResponse({ events: [], page: 1, page_size: 20, total: 999, total_pages: 50 }),
    )
    await flushPromises()
    expect(wrapper.get('.pagination').text()).toContain('共 0 条')
    expect(wrapper.text()).toContain('当前条件下没有异常事件')
    expect(findSelect(wrapper, 'select[aria-label="异常来源"]').props('modelValue')).toBe(
      'retired-7',
    )
  })

  it('无 query 的首次进入和缓存返回保留手动筛选及页码，离页不重置日期', async () => {
    const { wrapper, router } = await mountMonitoringRouter('/abnormal')
    const listRequests = () =>
      requests.filter((request) => request.url.pathname === '/api/v1/abnormal-events')
    expect(listRequests()).toHaveLength(1)
    expect(listRequests()[0]!.url.searchParams.has('machine_id')).toBe(false)
    await updateFilter(wrapper, '[aria-label="异常来源"]', '1')
    wrapper
      .findComponent(DateRangeFilter)
      .vm.$emit('update:range', { start_date: '2026-09-01', end_date: '2026-09-30' })
    await nextTick()
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    const previousQuery = listRequests().at(-1)!.url.search
    const previousCount = listRequests().length
    await router.push('/')
    await flushPromises()
    expect(listRequests()).toHaveLength(previousCount)
    await router.push('/abnormal')
    await flushPromises()
    expect(listRequests()).toHaveLength(previousCount + 1)
    expect(listRequests().at(-1)!.url.search).toBe(previousQuery)
    expect(wrapper.findComponent(DateRangeFilter).props()).toMatchObject({
      startDate: '2026-09-01',
      endDate: '2026-09-30',
    })
  })

  it('仅按机器筛选并分页，不发送 周期编号，详情仍可复制技术堆栈', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    const event: AbnormalEvent = {
      abnormal_event_id: 31,
      create_time: 1791021600,
      update_time: 1791021600,
      handling_status: AbnormalHandlingStatus.PENDING,
      traceback_text: 'Traceback: 完整现场\nValueError: 失败\n',
      machine_id: '1',
      cycle_id: 'session/with spaces',
      reason: '设备通信超时',
      event_type: null,
      event_id: null,
      detail: '串口超时',
      frequency_meter_serial: null,
      frequency_value_hz: null,
      capacity: null,
      occupied: null,
    }
    respond = (url) => {
      if (url.pathname === '/api/v1/abnormal-events/machines')
        return createResponse({ machine_ids: ['1'] })
      if (url.pathname === '/api/v1/abnormal-events/31') return createResponse({ event })
      return createResponse({
        events: [event],
        page: Number(url.searchParams.get('page')),
        page_size: 20,
        total: 45,
        total_pages: 3,
      })
    }
    const wrapper = mountPage(AbnormalView)
    await flushPromises()
    expect(wrapper.find('[aria-label="完整 周期编号"]').exists()).toBe(false)
    await updateFilter(wrapper, '[aria-label="异常来源"]', '1')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    const latest = requests
      .filter((request) => request.url.pathname === '/api/v1/abnormal-events')
      .at(-1)!
    expect(Object.fromEntries(latest.url.searchParams)).toMatchObject({
      page: '2',
      page_size: '20',
      machine_id: '1',
    })
    expect(
      requests
        .filter((request) => request.url.pathname === '/api/v1/abnormal-events')
        .every((request) => !request.url.searchParams.has('cycle_id')),
    ).toBe(true)
    expect(wrapper.text()).toContain('第 2 / 3 页')
    await wrapper.get('[aria-label="查看异常事件 31"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('pre').element.textContent).toBe(event.traceback_text)
    await wrapper.get('.el-collapse-item__header').trigger('click')
    await getButton(wrapper, '复制技术详情').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenLastCalledWith(event.traceback_text)
    expect(wrapper.text()).toContain('技术详情已复制')
    await getButton(wrapper, '复制周期编号').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenLastCalledWith(event.cycle_id)
  })
})

describe('历史记录证据图片工作流', () => {
  it('历史列表不读取图片，打开详情后读取证据并展示目录空态', async () => {
    const record = createRecord('lazy-record')
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return createRecordPage([record])
      if (url.pathname === '/api/v1/records/lazy-record') return createResponse({ record })
      if (url.pathname.endsWith('/evidence'))
        return createResponse({
          images: [],
          state: 'missing_directory',
          count: null,
          page: 1,
          page_size: 24,
          total_pages: 1,
        })
      return defaultRespond(url, options)
    }
    const wrapper = mountPage(HistoryView)
    await flushPromises()
    expect(requests.some((request) => request.url.pathname.endsWith('/evidence'))).toBe(false)

    // 打开历史记录详情后读取完整证据列表。
    await wrapper.get('.history-view-button').trigger('click')
    await flushPromises()
    const evidenceRequests = requests.filter((request) =>
      request.url.pathname.endsWith('/evidence'),
    )
    expect(evidenceRequests).toHaveLength(1)
    expect(evidenceRequests[0].url.searchParams.get('page_size')).toBe('6')
    expect(wrapper.get('[role="dialog"]').text()).toContain('证据目录不存在')
    expect(wrapper.find('.evidence-detail-thumbnail').exists()).toBe(false)
  })

  it('完整图片按选择鉴权读取，切图和关闭详情释放对象地址', async () => {
    const createObjectURL = vi.fn(() => `blob:image-${createObjectURL.mock.calls.length}`)
    const revokeObjectURL = vi.fn()
    const NativeURL = URL
    vi.stubGlobal(
      'URL',
      class extends NativeURL {
        static createObjectURL = createObjectURL
        static revokeObjectURL = revokeObjectURL
      },
    )
    const record = createRecord('image-record')
    const images = [
      {
        image_id: 'first',
        filename: 'first.jpg',
        url: '/api/v1/records/image-record/images/first',
        thumbnail_url: '/api/v1/records/image-record/images/first/thumbnail',
      },
      {
        image_id: 'second',
        filename: 'second.bmp',
        url: '/api/v1/records/image-record/images/second',
        thumbnail_url: '/api/v1/records/image-record/images/second/thumbnail',
      },
    ]
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return createRecordPage([record])
      if (url.pathname === '/api/v1/records/image-record') return createResponse({ record })
      if (url.pathname.endsWith('/evidence'))
        return createResponse({
          images,
          state: 'available',
          count: 2,
          page: 1,
          page_size: 6,
          total_pages: 1,
        })
      if (url.pathname.includes('/images/'))
        return new Response(
          new Blob(['image bytes'], {
            type: url.pathname.endsWith('/second') ? 'image/bmp' : 'image/jpeg',
          }),
        )
      return defaultRespond(url, options)
    }
    const wrapper = mountPage(HistoryView)
    await flushPromises()
    await wrapper.get('.history-view-button').trigger('click')
    await flushPromises()

    // 详情打开后缩略图与当前原图一起读取，其余原图等到切换时才读取。
    const firstSource = wrapper.get('.evidence-canvas img').attributes('src')
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('first.jpg')
    const firstRead = requests.find((request) => request.url.pathname.endsWith('/images/first'))!
    expect(firstRead.options.headers).toMatchObject({ Authorization: 'Bearer workflow-token' })
    expect(firstRead.url.search).toBe('')
    expect(requests.some((request) => request.url.pathname.endsWith('/images/second'))).toBe(false)

    // 切换原图后释放旧地址，关闭详情后释放最后一张原图。
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    await flushPromises()
    expect(revokeObjectURL).toHaveBeenCalledWith(firstSource)
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('second.bmp')
    expect(wrapper.get('[aria-label="下一张图片"]').attributes('disabled')).toBeDefined()
    const secondSource = wrapper.get('.evidence-canvas img').attributes('src')
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    await flushPromises()
    expect(revokeObjectURL).toHaveBeenCalledWith(secondSource)
    expect(createObjectURL).toHaveBeenCalledTimes(4)
  })

  it('关闭详情取消请求，迟到旧记录不能覆盖新选中的周期', async () => {
    const oldResponse = createDeferredResponse()
    const records = [createRecord('old-record'), createRecord('new-record')]
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return createRecordPage(records)
      if (url.pathname === '/api/v1/records/old-record') return oldResponse.promise
      if (url.pathname === '/api/v1/records/new-record')
        return createResponse({ record: records[1] })
      if (url.pathname.endsWith('/evidence'))
        return createResponse({
          images: [],
          state: 'no_images',
          count: 0,
          page: 1,
          page_size: 24,
          total_pages: 1,
        })
      return defaultRespond(url, options)
    }
    const wrapper = mountPage(HistoryView)
    await flushPromises()
    await wrapper.findAll('.history-view-button')[0].trigger('click')
    const pendingRequest = requests.find((request) => request.url.pathname.endsWith('/old-record'))!
    await wrapper.get('[aria-label="关闭对话框"]').trigger('click')
    expect(pendingRequest.options.signal?.aborted).toBe(true)
    await wrapper.findAll('.history-view-button')[1].trigger('click')
    await flushPromises()
    oldResponse.resolve(createResponse({ record: records[0] }))
    await flushPromises()
    expect(getDescription(wrapper, '周期编号').text()).toBe('new-record')
    expect(
      requests.some((request) => request.url.pathname === '/api/v1/records/old-record/evidence'),
    ).toBe(false)
    expect(
      requests.some((request) => request.url.pathname === '/api/v1/records/new-record/evidence'),
    ).toBe(true)
  })
})

/**
 * 创建用于实时排版和选择测试的机器快照。
 * Args:
 *   无外部参数。
 * Returns:
 *   Snapshot // 包含两台启用机器、一台停用机器和独立周期结果
 */
function createLayoutSnapshot(): Snapshot {
  return {
    status: 'stopped',
    running: false,
    failure: '',
    failure_summary: '',
    cleanup_failed: false,
    started_at: null,
    sequence: 10,
    machines: [
      {
        ...machine,
        id: '1',
        camera_state: '相机已连接',
        camera_error: '',
        failure_reason: '',
        status: 'online',
        warning: '',
        warning_version: 0,
        active_cycle_id: null,
        waiting_cycle_reset: false,
        inflight_count: 0,
      },
      {
        ...machine,
        id: '2',
        machine_name: '二号机',
        camera_serial: 'CAM-2',
        frequency_meter_serial: 'FREQ-2',
        camera_state: '连接失败',
        camera_error: '相机连接中断',
        failure_reason: '相机设备故障',
        status: 'fault',
        warning: '',
        warning_version: 0,
        active_cycle_id: null,
        waiting_cycle_reset: false,
        inflight_count: 0,
      },
      {
        ...machine,
        id: '3',
        machine_name: '停用机器',
        enabled: false,
        camera_state: '未连接',
        camera_error: '',
        failure_reason: '',
        status: 'online',
        warning: '',
        warning_version: 0,
        active_cycle_id: null,
        waiting_cycle_reset: false,
        inflight_count: 0,
      },
    ],
    cycles: [
      {
        machine_id: '1',
        cycle_id: 'first-cycle',
        state: 'COMMITTED',
        onsite_phase_closed: true,
        stages: {
          cycle_start: 'success',
          image_capture: 'success',
          frequency_collection: 'success',
          character_recognition: 'success',
          evidence_storage: 'success',
        },
        recognized_lines: ['ABCDEFGHIJKLMNOPQRST', '1234567A', '1234568A', '123', '45'],
        final_frequency_hz: 52.5,
        start_time: null,
        finish_time: null,
        errors: [],
      },
      {
        machine_id: '2',
        cycle_id: 'second-cycle',
        state: 'FAILED',
        onsite_phase_closed: true,
        stages: { cycle_start: 'success', image_capture: 'failed' },
        recognized_lines: ['9876543B'],
        final_frequency_hz: null,
        start_time: null,
        finish_time: null,
        errors: ['采集失败'],
      },
    ],
  }
}

describe('实时页面排版与刷新', () => {
  it('相机明确连接失败时显示相机故障遮罩并沿用机器筛选', async () => {
    const snapshot = createLayoutSnapshot()
    snapshot.machines[0]!.camera_state = '连接中'
    snapshot.machines[1]!.camera_state = '连接失败'
    snapshot.machines[1]!.failure_reason = ''
    runtime.value = snapshot
    respond = () => createResponse({ recognition_count: 0, pending_review_count: 0 })
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push('/')
    const wrapper = mountPage(RealtimeView, router)
    await flushPromises()

    const cards = wrapper.findAll('.machine-card-container')
    expect(cards[0]!.find('.machine-failure-overlay').exists()).toBe(false)
    expect(cards[1]!.get('.machine-card').classes()).toContain('has-failure')
    expect(cards[1]!.get('.machine-failure-overlay strong').text()).toBe('相机连接失败')
    expect(
      wrapper
        .findAll('.summary-metrics')[0]!
        .findAll('dd')
        .map((value) => value.text()),
    ).toEqual(['2', '0', '1'])

    await cards[1]!.get('.machine-failure-overlay button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/abnormal')
    expect(router.currentRoute.value.query).toEqual({ machine_id: '2' })

    // 新快照中的相机恢复连接后清除卡片故障提示。
    runtime.value = {
      ...snapshot,
      machines: snapshot.machines.map((machine) => ({
        ...machine,
        camera_state: '相机已连接',
        failure_reason: '',
      })),
    }
    await nextTick()
    expect(wrapper.find('.machine-failure-overlay').exists()).toBe(false)
    expect(wrapper.find('.machine-card.has-failure').exists()).toBe(false)
    expect(
      wrapper
        .findAll('.summary-metrics')[0]!
        .findAll('dd')
        .map((value) => value.text()),
    ).toEqual(['2', '2', '0'])
  })

  it.each([
    ['连接中', 'starting'],
    ['未检测', 'stopped'],
    ['未连接', 'stopped'],
  ] as const)('相机状态为%s时不显示故障遮罩', async (cameraState, runtimeStatus) => {
    const snapshot = createLayoutSnapshot()
    runtime.value = {
      ...snapshot,
      status: runtimeStatus,
      machines: snapshot.machines.map((machine) => ({
        ...machine,
        camera_state: cameraState,
        failure_reason: '',
      })),
    }
    respond = () => createResponse({ recognition_count: 0, pending_review_count: 0 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()

    expect(wrapper.find('.machine-failure-overlay').exists()).toBe(false)
    expect(wrapper.find('.machine-card.has-failure').exists()).toBe(false)
  })

  it('机器标题仅显示相机状态，非连接失败相机状态不显示遮罩，启用机器统计允许重叠', async () => {
    const snapshot = createLayoutSnapshot()
    snapshot.machines[0]!.status = 'offline'
    snapshot.machines[0]!.failure_reason = '机器故障原始信息'
    snapshot.machines[1]!.camera_state = '相机故障'
    snapshot.machines[1]!.failure_reason = ''
    snapshot.machines[2]!.camera_state = '相机已连接'
    snapshot.machines[2]!.failure_reason = '停用机器故障'
    runtime.value = snapshot
    respond = () => createResponse({ recognition_count: 0, pending_review_count: 0 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    const cards = wrapper.findAll('.machine-card-container')
    expect(cards).toHaveLength(2)
    expect(wrapper.get('.machine-scroll').text()).not.toContain('停用机器')
    expect(runtime.value.machines).toHaveLength(3)
    expect(
      wrapper.findAll('.machine-card-heading .badge, .cycle-detail .section-heading .badge'),
    ).toHaveLength(0)
    expect(cards[0]!.get('.machine-card-heading .camera-status').text()).toBe('相机已连接')
    expect(cards[1]!.get('.machine-card-heading .camera-status').text()).toBe('相机故障')
    expect(cards[0]!.findAll('.camera-status')).toHaveLength(1)
    expect(cards[0]!.get('.machine-failure-overlay strong').text()).toBe('故障')
    expect(cards[0]!.get('.machine-failure-overlay button').text()).toBe('查看异常记录')
    expect(cards[0]!.get('.machine-failure-overlay').text()).not.toContain('机器故障原始信息')
    expect(cards[1]!.find('.machine-failure-overlay').exists()).toBe(false)
    expect(
      wrapper
        .findAll('.summary-metrics')[0]!
        .findAll('dd')
        .map((value) => value.text()),
    ).toEqual(['2', '1', '1'])

    // 系统故障交给共享提醒，实时页保留原有控制限制。
    runtime.value = {
      ...snapshot,
      status: 'failed',
      failure: 'OCR 整轮硬超时',
      running: true,
      machines: snapshot.machines.map((item) => ({ ...item, failure_reason: '' })),
    }
    await nextTick()
    expect(wrapper.find('.machine-failure-overlay').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('OCR 整轮硬超时')
    expect(getButton(wrapper, '启动监测').attributes('disabled')).toBeDefined()
  })

  it.each(['click', 'Enter', ' '])(
    '保留原生按钮选择和焦点，%s 激活异常入口不改变选中机器',
    async (activation) => {
      runtime.value = createLayoutSnapshot()
      const router = createRouter({
        history: createMemoryHistory(),
        routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
      })
      await router.push('/')
      respond = () => createResponse({ recognition_count: 0, pending_review_count: 0 })
      const wrapper = mountPage(RealtimeView, router)
      await flushPromises()
      const cards = wrapper.findAll<HTMLButtonElement>('.machine-card')
      expect(cards[1]!.element.tagName).toBe('BUTTON')
      cards[1]!.element.focus()
      expect(document.activeElement).toBe(cards[1]!.element)
      cards[1]!.element.dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 0 }))
      await nextTick()
      expect(cards[1]!.attributes('aria-pressed')).toBe('true')
      await cards[0]!.trigger('click')

      // 模拟原生按钮的键盘事件及 detail=0 激活点击。
      const entry = wrapper.get<HTMLButtonElement>('.machine-failure-overlay button')
      expect(entry.element.closest('.machine-card')).toBeNull()
      expect(wrapper.find('button button, button a').exists()).toBe(false)
      entry.element.focus()
      expect(document.activeElement).toBe(entry.element)
      if (activation !== 'click') {
        await entry.trigger('keydown', { key: activation })
        await entry.trigger('keyup', { key: activation })
      }
      entry.element.dispatchEvent(
        new MouseEvent('click', {
          bubbles: true,
          detail: activation === 'click' ? 1 : 0,
        }),
      )
      await flushPromises()
      expect(router.currentRoute.value.path).toBe('/abnormal')
      expect(router.currentRoute.value.query).toEqual({ machine_id: '2' })
      expect(cards[0]!.attributes('aria-pressed')).toBe('true')
      expect(wrapper.get('.cycle-detail h2').text()).toBe('一号机')
      expect(
        requests.some((request) => request.url.pathname.startsWith('/api/v1/abnormal-events')),
      ).toBe(false)
    },
  )

  it('按原分组组织两张总览、机器卡片和右侧详情，选择时整组更新', async () => {
    runtime.value = createLayoutSnapshot()
    respond = () => createResponse({ recognition_count: 24, pending_review_count: 3 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()

    // 总览保留三项设备指标和两项今日指标。
    const summaries = wrapper.findAll('.metrics-grid > article')
    expect(summaries).toHaveLength(2)
    expect(summaries.map((summary) => summary.get('h2').text())).toEqual(['设备总览', '今日检测'])
    expect(summaries[0].findAll('dt').map((item) => item.text())).toEqual([
      '总机器',
      '相机已连接',
      '故障机器',
    ])
    expect(summaries[0].findAll('dd').map((item) => item.text())).toEqual(['2', '1', '1'])
    expect(summaries[1].findAll('dd').map((item) => item.text())).toEqual(['24', '3'])
    expect(wrapper.find('.operation-bar').exists()).toBe(false)

    // 操作栏、机器列表和详情是同一工作区内的独立区域。
    expect(wrapper.findAll('.machine-section-heading button').map((item) => item.text())).toEqual([
      '刷新',
      '停止监测',
      '启动监测',
    ])
    expect(wrapper.find('.machine-workspace > .machine-scroll > .machine-grid').exists()).toBe(true)
    expect(wrapper.find('.machine-workspace > .detail-scroll > .cycle-detail').exists()).toBe(true)
    const cards = wrapper.findAll('.machine-card')
    expect(cards).toHaveLength(2)
    expect(cards[0].get('.camera-status').text()).toBe('相机已连接')
    expect(cards[0].get('.machine-metrics').text()).toContain('52.5 Hz')
    expect(cards[0].get('.machine-ocr-summary code').text()).toBe('ABCDEFGHIJKLMNOPQRST')

    // 详情按元数据、频率、分类识别和五步进度排列。
    const detail = wrapper.get('.cycle-detail')
    expect(detail.get('.detail-frequency h3').text()).toBe('实时频率')
    expect(detail.get('.frequency-value').text()).toBe('52.5Hz')
    const sectionOrder = Array.from(detail.element.children).map((child) =>
      Array.from(child.classList)
        .filter((name) => !name.startsWith('el-'))
        .join(' '),
    )
    expect(sectionOrder.slice(0, 6)).toEqual([
      'section-heading compact',
      'machine-attributes',
      'detail-frequency',
      'detail-ocr',
      'detail-progress',
      'detail-stats',
    ])
    expect(
      detail.findAll('.machine-attributes .el-descriptions__label').map((item) => item.text()),
    ).toEqual(['相机序列号', '频率仪序列号', '本轮流程', '相机状态'])
    expect(detail.get('.ocr-result').text()).toBe(
      'ABCDEFGHIJKLMNOPQRST\n1234567A\n1234568A\n123\n45',
    )
    expect(detail.findAll('.cycle-steps .el-step')).toHaveLength(5)
    expect(detail.get('.cycle-steps .el-step').attributes('aria-label')).toBe('本轮启动：已完成')
    expect(detail.findAll('.detail-stats dd').map((item) => item.text())).toEqual(['—', '—', '—'])

    // 切换机器后不保留上一台机器的结果或状态。
    await cards[1].trigger('click')
    expect(cards[1].attributes('aria-pressed')).toBe('true')
    expect(detail.get('h2').text()).toBe('二号机')
    expect(detail.text()).toContain('CAM-2')
    expect(detail.text()).toContain('FREQ-2')
    expect(detail.get('.ocr-result').text()).toBe('9876543B')
    expect(detail.text()).not.toContain('ABCDEFGHIJKLMNOPQRST')
    expect(detail.get('.el-alert').text()).toContain('相机连接中断')
    expect(detail.findAll('.cycle-steps .el-step')[1].attributes('aria-label')).toBe(
      '图像采集：失败',
    )
  })

  it('刷新并行读取快照与统计，迟到的旧快照不能覆盖 SSE 新状态', async () => {
    runtime.value = createLayoutSnapshot()
    const delayedState = createDeferredResponse()
    let summaryCount = 0
    respond = (url) => {
      if (url.pathname === '/api/v1/state') return delayedState.promise
      if (url.pathname === '/api/v1/records/summary')
        return createResponse({ recognition_count: ++summaryCount, pending_review_count: 0 })
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    await getButton(wrapper, '刷新').trigger('click')
    expect(getButton(wrapper, '刷新').attributes('disabled')).toBeDefined()
    await flushPromises()
    expect(summaryCount).toBe(2)
    runtime.value = {
      ...runtime.value,
      sequence: 12,
      machines: runtime.value.machines.map((item) => ({ ...item, machine_name: '实时新名称' })),
    }
    delayedState.resolve(createResponse({ ...createLayoutSnapshot(), sequence: 11 }))
    await flushPromises()
    expect(runtime.value.sequence).toBe(12)
    expect(wrapper.get('.cycle-detail h2').text()).toBe('实时新名称')
    expect(getButton(wrapper, '刷新').attributes('disabled')).toBeUndefined()
  })

  it('快照立即应用，统计仍在读取时禁用刷新，离页后不写入保留的旧结果', async () => {
    runtime.value = createLayoutSnapshot()
    const delayedState = createDeferredResponse()
    const delayedSummary = createDeferredResponse()
    let summaryCount = 0
    respond = (url) => {
      if (url.pathname === '/api/v1/state') return delayedState.promise
      if (url.pathname === '/api/v1/records/summary') {
        summaryCount++
        return summaryCount === 1
          ? createResponse({ recognition_count: 1, pending_review_count: 0 })
          : delayedSummary.promise
      }
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const showRealtime = ref(true)
    const host = defineComponent({
      components: { RealtimeView },
      setup: () => ({ showRealtime }),
      template: '<KeepAlive><RealtimeView v-if="showRealtime" /></KeepAlive>',
    })
    const wrapper = mountPage(host)
    await flushPromises()
    await getButton(wrapper, '刷新').trigger('click')

    // 快照完成时立即更新机器，不等待较慢的统计接口。
    delayedState.resolve(createResponse({ ...createLayoutSnapshot(), sequence: 11 }))
    await flushPromises()
    expect(runtime.value.sequence).toBe(11)
    expect(getButton(wrapper, '刷新').attributes('disabled')).toBeDefined()

    // 页面离开后，旧读取不能覆盖其他连接重建的低序号快照。
    showRealtime.value = false
    await nextTick()
    runtime.value = { ...createLayoutSnapshot(), sequence: 1 }
    delayedSummary.resolve(createResponse({ recognition_count: 999, pending_review_count: 999 }))
    await flushPromises()
    expect(runtime.value.sequence).toBe(1)
  })

  it('刷新途中断线再重连时丢弃旧服务返回的高序号快照', async () => {
    runtime.value = createLayoutSnapshot()
    const delayedState = createDeferredResponse()
    respond = (url) =>
      url.pathname === '/api/v1/state'
        ? delayedState.promise
        : createResponse({ recognition_count: 1, pending_review_count: 0 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    await getButton(wrapper, '刷新').trigger('click')
    connection.value = 'reconnecting'
    connection.value = 'connected'
    runtime.value = { ...createLayoutSnapshot(), sequence: 1 }
    delayedState.resolve(createResponse({ ...createLayoutSnapshot(), sequence: 100 }))
    await flushPromises()
    expect(runtime.value.sequence).toBe(1)
    expect(getButton(wrapper, '刷新').attributes('disabled')).toBeUndefined()
  })

  it('统计刷新失败时明确提示，不把旧数字当成本次成功读取', async () => {
    runtime.value = createLayoutSnapshot()
    let summaryCount = 0
    respond = (url) => {
      if (url.pathname === '/api/v1/state') return createResponse(createLayoutSnapshot())
      if (url.pathname === '/api/v1/records/summary') {
        summaryCount++
        return summaryCount === 1
          ? createResponse({ recognition_count: 24, pending_review_count: 3 })
          : createFailure('今日统计读取失败', 503)
      }
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    await getButton(wrapper, '刷新').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('今日统计读取失败')
    expect(
      wrapper
        .findAll('.metrics-grid > article')[1]
        .findAll('dd')
        .map((item) => item.text()),
    ).toEqual(['24', '3'])
    expect(getButton(wrapper, '刷新').attributes('disabled')).toBeUndefined()
  })

  it('刷新失败保留当前展示并报告错误，断线时禁用刷新', async () => {
    runtime.value = createLayoutSnapshot()
    respond = (url) =>
      url.pathname === '/api/v1/state'
        ? createFailure('快照读取失败', 503)
        : createResponse({ recognition_count: 1, pending_review_count: 0 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    await getButton(wrapper, '刷新').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('快照读取失败')
    expect(wrapper.get('.cycle-detail h2').text()).toBe('一号机')
    connection.value = 'reconnecting'
    await nextTick()
    expect(getButton(wrapper, '刷新').attributes('disabled')).toBeDefined()
  })

  it('首台停用时选择第一台启用机器，保留原始机器和周期数据', async () => {
    const snapshot = createLayoutSnapshot()
    snapshot.machines[0]!.enabled = false
    runtime.value = snapshot
    respond = () => createResponse({ recognition_count: 24, pending_review_count: 3 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()

    // 首次选择跳过停用机器，只展示启用机器的周期结果。
    expect(wrapper.findAll('.machine-card')).toHaveLength(1)
    expect(wrapper.get('.machine-card').attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('.cycle-detail h2').text()).toBe('二号机')
    expect(wrapper.get('.ocr-result').text()).toBe('9876543B')
    expect(runtime.value.machines).toHaveLength(3)
    expect(runtime.value.cycles).toHaveLength(2)
  })

  it.each(['停用', '移除'])('选中机器%s后同步切换，恢复旧机器不会抢回选择', async (change) => {
    const snapshot = createLayoutSnapshot()
    runtime.value = snapshot
    respond = () => createResponse({ recognition_count: 24, pending_review_count: 3 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()

    // 普通快照更新保留用户选中的第二台机器。
    await wrapper.findAll('.machine-card')[1]!.trigger('click')
    runtime.value = { ...snapshot, sequence: 11 }
    await nextTick()
    expect(wrapper.get('.cycle-detail h2').text()).toBe('二号机')

    // 选中机器退出展示范围后切到第一台，恢复后保持新选择。
    runtime.value = {
      ...snapshot,
      machines:
        change === '移除'
          ? snapshot.machines.filter((machine) => machine.id !== '2')
          : snapshot.machines.map((machine) =>
              machine.id === '2' ? { ...machine, enabled: false } : machine,
            ),
    }
    await nextTick()
    expect(wrapper.get('.cycle-detail h2').text()).toBe('一号机')
    expect(wrapper.get('.machine-card').attributes('aria-pressed')).toBe('true')
    runtime.value = {
      ...snapshot,
      machines: [snapshot.machines[1]!, snapshot.machines[0]!, snapshot.machines[2]!],
    }
    await nextTick()
    expect(wrapper.get('.cycle-detail h2').text()).toBe('一号机')
    expect(wrapper.findAll('.machine-card')[1]!.attributes('aria-pressed')).toBe('true')

    // 全部停用后清空详情，再次启用时按列表顺序重新选择。
    await wrapper.findAll('.machine-card')[0]!.trigger('click')
    runtime.value = {
      ...snapshot,
      machines: snapshot.machines.map((machine) => ({ ...machine, enabled: false })),
    }
    await nextTick()
    expect(wrapper.find('.machine-card').exists()).toBe(false)
    expect(wrapper.get('.cycle-detail h2').text()).toBe('未选择机器')
    expect(wrapper.get('.ocr-result').text()).toBe('暂无识别结果')
    expect(wrapper.find('.frequency-value').exists()).toBe(false)
    runtime.value = { ...snapshot }
    await nextTick()
    expect(wrapper.get('.cycle-detail h2').text()).toBe('一号机')
    expect(wrapper.findAll('.machine-card')[0]!.attributes('aria-pressed')).toBe('true')
  })

  it('全部停用时显示管理入口和零设备统计，今日统计仍使用接口原值', async () => {
    const snapshot = createLayoutSnapshot()
    runtime.value = {
      ...snapshot,
      machines: snapshot.machines.map((machine) => ({ ...machine, enabled: false })),
    }
    respond = () => createResponse({ recognition_count: 24, pending_review_count: 3 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()

    // 全部停用的空态提供机器管理入口。
    const machineList = wrapper.get('.machine-scroll')
    expect(machineList.text()).toContain('暂无启用机器')
    expect(machineList.text()).toContain('请到机器管理启用需要监测的机器。')
    expect(machineList.text()).not.toContain('尚未配置机器')
    expect(machineList.get('router-link-stub').attributes('to')).toBe('/machines')
    expect(wrapper.find('.machine-card').exists()).toBe(false)
    expect(wrapper.find('.machine-failure-overlay').exists()).toBe(false)

    // 设备统计归零，历史统计和原有监测操作保持可用。
    const summaries = wrapper.findAll('.summary-metrics')
    expect(summaries[0]!.findAll('dd').map((value) => value.text())).toEqual(['0', '0', '0'])
    expect(summaries[1]!.findAll('dd').map((value) => value.text())).toEqual(['24', '3'])
    expect(wrapper.findAll('.machine-section-heading button')).toHaveLength(3)
    expect(getButton(wrapper, '启动监测').attributes('disabled')).toBeUndefined()
    expect(getButton(wrapper, '停止监测').attributes('disabled')).toBeDefined()
    expect(wrapper.get('.cycle-detail h2').text()).toBe('未选择机器')
    expect(wrapper.get('.ocr-result').text()).toBe('暂无识别结果')
  })

  it('无机器时保留总览、操作栏和详情占位', async () => {
    runtime.value = { ...createLayoutSnapshot(), machines: [], cycles: [] }
    respond = () => createResponse({ recognition_count: 0, pending_review_count: 0 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    expect(wrapper.findAll('.metrics-grid > article')).toHaveLength(2)
    expect(wrapper.findAll('.machine-section-heading button')).toHaveLength(3)
    expect(wrapper.get('.machine-scroll').text()).toContain('尚未配置机器')
    expect(wrapper.get('.machine-scroll').text()).not.toContain('暂无启用机器')
    expect(wrapper.get('.machine-scroll').find('router-link-stub').exists()).toBe(false)
    expect(wrapper.get('.cycle-detail h2').text()).toBe('未选择机器')
    expect(wrapper.get('.ocr-result').text()).toBe('暂无识别结果')
    expect(wrapper.find('.cycle-id').exists()).toBe(false)
  })
})

describe('实时页面工作流', () => {
  it('IO 确认断线时持续显示告警，恢复后显示正常状态', async () => {
    // 使用没有活动周期的完整运行快照挂载监测页面。
    runtime.value = {
      status: 'running',
      running: true,
      io_status: 'connected',
      failure: '',
      failure_summary: '',
      cleanup_failed: false,
      started_at: null,
      sequence: 1,
      machines: [],
      cycles: [],
    }
    respond = () => createResponse({ today_total: 0, pending_review: 0 })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    expect(wrapper.text()).toContain('IO 正常')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)

    // 实时连接正常时，确认的 IO 断线仍显示独立提示。
    runtime.value = { ...runtime.value, sequence: 2, io_status: 'disconnected' }
    await nextTick()
    expect(connection.value).toBe('connected')
    expect(wrapper.get('[role="alert"]').text()).toContain('IO 通信中断，正在重连')
    expect(wrapper.text()).not.toContain('IO 正常')

    // 完整恢复快照清除当前告警并显示 IO 正常。
    runtime.value = { ...runtime.value, sequence: 3, io_status: 'connected' }
    await nextTick()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('IO 正常')
  })

  it('新周期不泄露旧结果，断线阻止控制并暂停本地动画', async () => {
    const snapshot: Snapshot = {
      status: 'running',
      running: true,
      failure: '',
      failure_summary: '',
      cleanup_failed: false,
      started_at: null,
      sequence: 4,
      machines: [
        {
          id: '1',
          machine_name: '一号机',
          camera_serial: 'CAM-1',
          frequency_meter_serial: 'FREQ-1',
          enabled: true,
          camera_state: 'capturing',
          camera_error: '',
          failure_reason: '',
          status: 'online',
          warning: '',
          warning_version: 0,
          active_cycle_id: 'new-cycle',
          waiting_cycle_reset: false,
          inflight_count: 1,
        },
      ],
      cycles: [
        {
          machine_id: '1',
          cycle_id: 'old-cycle',
          state: 'COMMITTED',
          onsite_phase_closed: true,
          stages: { image_capture: 'success' },
          recognized_lines: ['OLD-RESULT'],
          final_frequency_hz: 99,
          start_time: null,
          finish_time: null,
          errors: [],
        },
        {
          machine_id: '1',
          cycle_id: 'new-cycle',
          state: 'RUNNING',
          onsite_phase_closed: false,
          stages: { image_capture: 'running', frequency_collection: 'running' },
          recognized_lines: [],
          final_frequency_hz: null,
          start_time: null,
          finish_time: null,
          errors: [],
        },
      ],
    }
    runtime.value = snapshot
    respond = (url) => {
      if (url.pathname === '/api/v1/records/summary')
        return createResponse({ recognition_count: 24, pending_review_count: 3 })
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    expect(wrapper.get('.cycle-detail').text()).not.toContain('OLD-RESULT')
    expect(wrapper.find('.frequency-value').exists()).toBe(false)
    expect(wrapper.get('.frequency-empty').text()).toBe('暂无频率数据')
    expect(wrapper.get('.belt-animation').attributes('aria-label')).toContain('相机采集中')
    connection.value = 'reconnecting'
    await nextTick()
    expect(getButton(wrapper, '停止监测').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('当前为最后一次同步状态')
    expect(wrapper.findComponent({ name: 'BeltAnimation' }).props('paused')).toBe(true)
  })

  it('停止监测需要确认，并以服务端快照显示最终状态', async () => {
    runtime.value = {
      status: 'running',
      running: true,
      failure: '',
      failure_summary: '',
      cleanup_failed: false,
      started_at: null,
      sequence: 5,
      machines: [],
      cycles: [],
    }
    const stopResponse = createDeferredResponse()
    respond = (url) => {
      if (url.pathname === '/api/v1/records/summary')
        return createResponse({ recognition_count: 0, pending_review_count: 0 })
      if (url.pathname === '/api/v1/monitoring/stop') return stopResponse.promise
      throw new Error(`未配置接口：${url.pathname}`)
    }
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    await getButton(wrapper, '停止监测').trigger('click')
    expect(requests.some((request) => request.url.pathname.endsWith('/stop'))).toBe(false)
    await getButton(wrapper, '继续监测').trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    await getButton(wrapper, '停止监测').trigger('click')
    await wrapper.get('[role="dialog"] .el-button--danger').trigger('click')
    expect(runtime.value.running).toBe(true)
    expect(getButton(wrapper, '正在停止').attributes('disabled')).toBeDefined()
    stopResponse.resolve(
      createResponse({ ...runtime.value, status: 'stopped', running: false, sequence: 6 }),
    )
    await flushPromises()
    expect(runtime.value.running).toBe(false)
    expect(getButton(wrapper, '启动监测').attributes('disabled')).toBeUndefined()
    expect(requests.filter((request) => request.url.pathname.endsWith('/stop'))).toHaveLength(1)
  })
})
