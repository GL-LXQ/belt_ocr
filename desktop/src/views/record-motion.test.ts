import { AbnormalHandlingStatus } from '../lib/types'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import PaginationBar from '../components/PaginationBar.vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { configureApi } from '../lib/api'
import HistoryView from './HistoryView.vue'
import AbnormalView from './AbnormalView.vue'

const DialogHarness = defineComponent({
  props: ['open'],
  template: '<section v-if="open" role="dialog"><slot /></section>',
})
const record = {
  cycle_id: 'session-31',
  machine_id: '1',
  machine_name: '一号机器',
  start_time: '2026-10-03T10:00:00Z',
  finish_time: '2026-10-03T10:00:05Z',
  recognized_lines: ['原始记录'],
  final_frequency_hz: 50,
  evidence_directory: '',
  needs_review: true,
  review_reason: '请复核',
  reviewed_at: null,
  reviewed_lines: null,
}
const event = {
  abnormal_event_id: 31,
  machine_id: '1',
  cycle_id: 'session-31',
  create_time: 1791021600,
  update_time: 1791021600,
  handling_status: AbnormalHandlingStatus.PENDING,
  traceback_text: 'Traceback: 现场堆栈',
  reason: '原始记录',
  event_type: null,
  event_id: null,
  detail: '串口超时',
  frequency_meter_serial: null,
  frequency_value_hz: null,
  capacity: null,
  occupied: null,
}
const cases = [
  {
    name: '历史',
    view: HistoryView,
    path: '/records',
    field: 'records',
    item: record,
    filter: '[aria-label="搜索识别文字"]',
    value: '新的查询',
    panel: '.history-results',
    row: '.history-record-summary',
    open: '[aria-label="查看周期 session-31"]',
    copy: '[aria-label="复制周期编号"]',
  },
  {
    name: '异常',
    view: AbnormalView,
    path: '/abnormal-events',
    field: 'events',
    item: event,
    filter: 'select[aria-label="异常机器"]',
    value: '1',
    panel: '.abnormal-events-panel',
    row: '.abnormal-reason-cell',
    open: '[aria-label="查看异常事件 31"]',
    copy: '.abnormal-cycle-value button',
  },
] as const
const wrappers: VueWrapper[] = []
const requests: { url: URL; options: RequestInit }[] = []
const writeText = vi.fn()
let respond: (url: URL, options: RequestInit) => Response | Promise<Response>

/**
 * 构造真实接口使用的成功响应。
 * Args: data: 当前请求的业务数据。
 * Returns: Response // { success: true, data: 业务数据, message: '' }
 */
function success(data: unknown) {
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}
/**
 * 构造测试可控制完成时机的读取。
 * Args: 无。
 * Returns:
 *   object // 延迟响应
 *     promise // Promise<Response>，当前请求
 *     resolve // 提交指定响应
 */
function deferred() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((complete) => {
    resolve = complete
  })
  return { promise, resolve }
}
/**
 * 返回指定页面的单条记录。
 * Args: entry: 页面配置；text: 列表文字；page: 当前页码。
 * Returns: Response // { records 或 events: [记录], page: 页码, page_size: 20, total: 41, total_pages: 3 }
 */
function pageResponse(entry: (typeof cases)[number], text = '原始记录', page = 1) {
  return success({
    [entry.field]: [{ ...entry.item, reason: text, recognized_lines: [text] }],
    page,
    page_size: 20,
    total: 41,
    total_pages: 3,
  })
}
/**
 * 挂载页面并保留真实请求、表格、分页和筛选行为。
 * Args: entry: 被测试的页面配置。
 * Returns: VueWrapper // 可操作当前页的包装器
 */
function mountPage(entry: (typeof cases)[number]) {
  const wrapper = mount(entry.view, {
    attachTo: document.body,
    global: {
      plugins: [
        createRouter({
          history: createMemoryHistory(),
          routes: [{ path: '/', component: entry.view }],
        }),
      ],
      stubs: { AppDialog: DialogHarness },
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
    const entry = cases.find((candidate) => url.pathname === `/api/v1${candidate.path}`)
    if (entry) return pageResponse(entry)
    if (url.pathname === '/api/v1/records/session-31') return success({ record })
    if (url.pathname === '/api/v1/abnormal-events/31') return success({ event })
    if (url.pathname === '/api/v1/abnormal-events/machines') return success({ machine_ids: ['1'] })
    if (url.pathname.endsWith('/machines')) return success({ machines: [] })
    if (url.pathname.endsWith('/evidence'))
      return success({
        images: [],
        state: 'no_jpg',
        count: 0,
        page: 1,
        page_size: 24,
        total_pages: 1,
      })
    throw new Error(`未配置接口：${url.pathname}`)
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

describe.each(cases)('$name列表反馈', (entry) => {
  it('初始请求立即显示真实读取状态，完成后无最短等待', async () => {
    const pending = deferred()
    const original = respond
    respond = (url, options) =>
      url.pathname === `/api/v1${entry.path}` ? pending.promise : original(url, options)
    const wrapper = mountPage(entry)
    await flushPromises()
    expect(wrapper.get(entry.panel).attributes('aria-busy')).toBe('true')
    expect(wrapper.get('.state-panel').text()).toContain('正在读取')
    expect(wrapper.find(entry.row).exists()).toBe(false)
    pending.resolve(pageResponse(entry))
    await flushPromises()
    expect(wrapper.get(entry.panel).attributes('aria-busy')).toBe('false')
    expect(wrapper.get(entry.row).text()).toBe('原始记录')
    expect(wrapper.find('.state-panel').exists()).toBe(false)
  })

  it('相同查询刷新保留原行和页码，完成后立即替换数据', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    const row = wrapper.get(entry.row).element
    const pending = deferred()
    const original = respond
    respond = (url, options) =>
      url.pathname === `/api/v1${entry.path}` ? pending.promise : original(url, options)
    await wrapper.get('form').trigger('submit')
    expect(wrapper.get(entry.row).element).toBe(row)
    expect(wrapper.get('.record-update-feedback').text()).toContain('显示上次查询结果')
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 3 页')
    expect(wrapper.get('[aria-label="下一页"]').attributes('disabled')).toBeDefined()
    pending.resolve(pageResponse(entry, '更新结果'))
    await flushPromises()
    expect(wrapper.get(entry.row).text()).toBe('更新结果')
    expect(wrapper.find('.record-update-feedback').exists()).toBe(false)
    expect(wrapper.get('[aria-label="下一页"]').attributes('disabled')).toBeUndefined()
  })

  it('刷新错误立即可读，保留上次结果并可重试', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    const original = respond
    respond = (url, options) =>
      url.pathname === `/api/v1${entry.path}`
        ? new Response(JSON.stringify({ success: false, message: '连接中断' }), { status: 503 })
        : original(url, options)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get(entry.row).text()).toBe('原始记录')
    expect(wrapper.get('.record-update-error[role="alert"]').text()).toContain(
      '显示上次查询结果：连接中断',
    )
    expect(wrapper.find('.record-update-feedback').exists()).toBe(false)
    respond = original
    await wrapper.get('.record-update-error button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('切换查询保留标注为只读的旧行，重置打断请求后丢弃迟到结果', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    const oldQuery = deferred()
    const resetQuery = deferred()
    const original = respond
    let count = 0
    respond = (url, options) =>
      url.pathname === `/api/v1${entry.path}`
        ? ++count === 1
          ? oldQuery.promise
          : resetQuery.promise
        : original(url, options)
    await wrapper.get(entry.filter).setValue(entry.value)
    await wrapper.get('form').trigger('submit')
    expect(wrapper.get(entry.row).text()).toBe('原始记录')
    expect(wrapper.get('.results-content').attributes('inert')).toBeDefined()
    expect(wrapper.get('.record-update-feedback').text()).toContain('显示上次查询结果')
    expect(wrapper.get(entry.open).attributes('disabled')).toBeDefined()
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 3 页')
    await wrapper
      .findAll('button')
      .find((button) => button.text() === '重置')!
      .trigger('click')
    const reads = requests.filter(({ url }) => url.pathname === `/api/v1${entry.path}`)
    expect(reads.at(-2)!.options.signal?.aborted).toBe(true)
    resetQuery.resolve(pageResponse(entry, '当前查询'))
    await flushPromises()
    oldQuery.resolve(pageResponse(entry, '过期查询'))
    await flushPromises()
    expect(wrapper.get(entry.row).text()).toBe('当前查询')
    expect(wrapper.get(entry.panel).attributes('aria-busy')).toBe('false')
  })

  it('翻页期间不会在新页码下保留上一页记录', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    const pending = deferred()
    const original = respond
    respond = (url, options) =>
      url.pathname === `/api/v1${entry.path}` ? pending.promise : original(url, options)
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    expect(wrapper.get(entry.row).text()).toBe('原始记录')
    expect(wrapper.get('.results-content').attributes('inert')).toBeDefined()
    expect(wrapper.find('.state-panel').exists()).toBe(false)
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 3 页')
    expect(wrapper.get('.pagination').text()).not.toContain('第 2 / 3 页')
    pending.resolve(pageResponse(entry, '第二页记录', 2))
    await flushPromises()
    expect(wrapper.get(entry.row).text()).toBe('第二页记录')
    expect(wrapper.get('.pagination').text()).toContain('第 2 / 3 页')
  })

  it('翻页失败保留旧页码并锁住过期操作，重试后恢复', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    const original = respond
    respond = (url, options) =>
      url.pathname === `/api/v1${entry.path}`
        ? new Response(JSON.stringify({ success: false, message: '网络断开' }), { status: 503 })
        : original(url, options)
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    expect(wrapper.get(entry.row).text()).toBe('原始记录')
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 3 页')
    expect(wrapper.get('.pagination').attributes('aria-busy')).toBe('false')
    expect(wrapper.get(entry.open).attributes('disabled')).toBeDefined()
    expect(wrapper.get('.results-content').attributes('inert')).toBeDefined()
    expect(wrapper.get('.record-update-error').text()).toContain('网络断开')
    await wrapper.get(entry.open).trigger('click')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    respond = (url, options) =>
      url.pathname === `/api/v1${entry.path}`
        ? pageResponse(entry, '第二页记录', 2)
        : original(url, options)
    await wrapper.get('.record-update-error button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.pagination').text()).toContain('第 2 / 3 页')
    expect(wrapper.get(entry.open).attributes('disabled')).toBeUndefined()
    expect(wrapper.get('.results-content').attributes('inert')).toBeUndefined()
  })

  it('快速翻页后返回只接收最新目标，不让迟到页覆盖当前内容', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    const next = deferred()
    const back = deferred()
    const original = respond
    respond = (url, options) => {
      if (url.pathname !== `/api/v1${entry.path}`) return original(url, options)
      return url.searchParams.get('page') === '2' ? next.promise : back.promise
    }
    wrapper.findComponent(PaginationBar).vm.$emit('change', 2)
    await flushPromises()
    const nextRequest = requests.at(-1)!
    wrapper.findComponent(PaginationBar).vm.$emit('change', 1)
    await flushPromises()
    expect(nextRequest.options.signal?.aborted).toBe(true)
    back.resolve(pageResponse(entry, '最新第一页'))
    await flushPromises()
    next.resolve(pageResponse(entry, '迟到第二页', 2))
    await flushPromises()
    expect(wrapper.get(entry.row).text()).toBe('最新第一页')
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 3 页')
  })

  it('末页连续删除时保持旧结果，直到校正到仍有效的末页', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    const corrected = deferred()
    const original = respond
    respond = (url, options) => {
      if (url.pathname !== `/api/v1${entry.path}`) return original(url, options)
      if (url.searchParams.get('page') === '3')
        return success({ [entry.field]: [], page: 3, page_size: 20, total: 21, total_pages: 2 })
      if (url.searchParams.get('page') === '2')
        return success({ [entry.field]: [], page: 2, page_size: 20, total: 1, total_pages: 1 })
      return corrected.promise
    }
    wrapper.findComponent(PaginationBar).vm.$emit('change', 3)
    await flushPromises()
    expect(requests.at(-1)!.url.searchParams.get('page')).toBe('1')
    expect(wrapper.get(entry.row).text()).toBe('原始记录')
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 3 页')
    expect(wrapper.get(entry.panel).attributes('aria-busy')).toBe('true')
    corrected.resolve(
      success({
        [entry.field]: [{ ...entry.item, reason: '校正后末页', recognized_lines: ['校正后末页'] }],
        page: 1,
        page_size: 20,
        total: 1,
        total_pages: 1,
      }),
    )
    await flushPromises()
    expect(wrapper.get(entry.row).text()).toBe('校正后末页')
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 1 页')
  })

  it('复制操作只在剪贴板完成后显示成功，等待中阻止重复提交', async () => {
    const wrapper = mountPage(entry)
    await flushPromises()
    await wrapper.get(entry.open).trigger('click')
    await flushPromises()
    let complete!: () => void
    writeText.mockReturnValueOnce(
      new Promise<void>((resolve) => {
        complete = resolve
      }),
    )
    await wrapper.get(entry.copy).trigger('click')
    expect(wrapper.get(entry.copy).attributes('aria-busy')).toBe('true')
    expect(wrapper.get(entry.copy).find('.spin').exists()).toBe(true)
    await wrapper.get(entry.copy).trigger('click')
    expect(writeText).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.notice.success').exists()).toBe(false)
    complete()
    await flushPromises()
    expect(wrapper.get(entry.copy).attributes('aria-busy')).toBe('false')
    expect(wrapper.get('.notice.success').text()).toContain('已复制')
  })
})

describe('详情开合与减弱动态效果', () => {
  it('技术详情连续开关即时反映目标状态，关闭时禁用隐藏控件', async () => {
    const wrapper = mountPage(cases[1])
    await flushPromises()
    await wrapper.get(cases[1].open).trigger('click')
    await flushPromises()
    const toggle = wrapper.get('.abnormal-traceback-toggle')
    const tracebackContent = wrapper.get('#abnormal-event-traceback')
    for (const expanded of [true, false, true, false]) {
      await toggle.trigger('click')
      expect(toggle.attributes('aria-expanded')).toBe(String(expanded))
      expect(tracebackContent.attributes('aria-hidden')).toBe(String(!expanded))
      expect(tracebackContent.attributes('data-state')).toBe(expanded ? 'open' : 'closed')
      expect(tracebackContent.attributes('inert') !== undefined).toBe(!expanded)
      expect(toggle.find('.abnormal-traceback-expanded').exists()).toBe(expanded)
    }
  })

  it('运动只使用统一时长，加载结束无退出等待，减弱动态保留静态内容', () => {
    for (const view of ['HistoryView', 'AbnormalView']) {
      const source = readFileSync(resolve(process.cwd(), `src/views/${view}.vue`), 'utf8')
      expect(source).not.toMatch(/setTimeout|transition-delay|animation-delay|mode="out-in"/)
      expect(source).not.toContain('TransitionGroup')
    }
    const styles = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
    expect(styles).toContain('opacity var(--motion-state) var(--motion-ease)')
    expect(styles).toMatch(
      /\.record-update-feedback\.record-feedback-leave-active\s*\{\s*transition: none;/,
    )
    expect(styles).toContain('@media (prefers-reduced-motion: reduce)')
    const abnormal = readFileSync(resolve(process.cwd(), 'src/views/AbnormalView.vue'), 'utf8')
    expect(abnormal).toMatch(/\.abnormal-traceback-content\s*\{[^}]*grid-template-rows: 0fr;/)
    expect(abnormal).toMatch(
      /\.abnormal-traceback-content\[data-state='open'\]\s*\{[^}]*grid-template-rows: 1fr;/,
    )
    expect(abnormal).toMatch(
      /\.abnormal-handling-chevron,\s*\.abnormal-traceback-chevron\s*\{\s*transition: transform var\(--motion-state\)/,
    )
  })
})
