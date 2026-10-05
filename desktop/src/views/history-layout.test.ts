import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { configureApi } from '../lib/api'
import { formatDate } from '../lib/format'
import type { Measurement } from '../lib/types'
import HistoryView from './HistoryView.vue'

// 仅替换浮层挂载位置，保留标题槽、真实表单和证据组件。
const DialogHarness = defineComponent({
  props: ['open', 'title', 'contentClass'],
  emits: ['update:open'],
  template: `<section v-if="open" role="dialog" :aria-label="title" :class="contentClass">
    <header><h2>{{ title }}</h2><slot name="heading-actions" /></header>
    <button aria-label="关闭对话框" @click="$emit('update:open', false)">×</button>
    <slot />
  </section>`,
})
const wrappers: VueWrapper[] = []
const requests: { url: URL; options: RequestInit }[] = []
const writeText = vi.fn()
const initialRecord: Measurement = {
  session_id: 'session/with spaces',
  machine_id: '1',
  machine_name: '一号皮带机',
  start_time: '2026-10-03T10:00:00Z',
  finish_time: '2026-10-03T10:00:05Z',
  recognized_lines: ['ORIGINAL-1', 'ORIGINAL-2', 'ORIGINAL-3'],
  final_frequency_hz: 52.125,
  evidence_directory: '/test/evidence/<readonly>',
  needs_review: true,
  review_reason: '<请检查识别结果>',
  reviewed_at: null,
  reviewed_lines: null,
}
let record: Measurement
let respond: (url: URL, options: RequestInit) => Response | Promise<Response>
const recordPath = `/api/v1/records/${encodeURIComponent(initialRecord.session_id)}`

/**
 * 创建统一成功响应。
 * Args: data: 当前请求的业务数据。
 * Returns: Response // 包含 success、data 和 message 的 JSON 响应
 */
function success(data: unknown) {
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}
/**
 * 创建历史分页响应。
 * Args: records: 当前页的测量记录。
 * Returns: Response // 每页 20 条的单页响应，total 为传入记录数量
 */
function recordPage(records: Measurement[]) {
  return success({ records, page: 1, page_size: 20, total: records.length, total_pages: 1 })
}
/**
 * 创建可手动完成的响应。
 * Args: 无。
 * Returns:
 *   object // 延迟响应
 *     promise // 等待服务端返回
 *     resolve // 提交响应内容
 */
function deferredResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((complete) => {
    resolve = complete
  })
  return { promise, resolve }
}
/**
 * 挂载页面并记录清理对象。
 * Args: 无。
 * Returns: VueWrapper // 可操作 DOM 与真实页面逻辑的测试包装器
 */
function mountPage() {
  const wrapper = mount(HistoryView, {
    attachTo: document.body,
    global: { stubs: { AppDialog: DialogHarness } },
  })
  wrappers.push(wrapper)
  return wrapper
}
/**
 * 打开当前测试记录。
 * Args: wrapper: 已挂载的历史页面。
 * Returns: Promise<void> // 等待当前详情和证据读取完成
 */
async function openRecord(wrapper: VueWrapper) {
  await wrapper.get(`[aria-label="查看测量 ${initialRecord.session_id}"]`).trigger('click')
  await flushPromises()
}

beforeEach(() => {
  configureApi('http://127.0.0.1:8765', 'history-test-token')
  record = { ...initialRecord }
  requests.length = 0
  writeText.mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  respond = (url) => {
    if (url.pathname === '/api/v1/records/machines')
      return success({ machines: [{ machine_id: '1', machine_name: record.machine_name }] })
    if (url.pathname === '/api/v1/records') return recordPage([record])
    if (url.pathname === recordPath) return success({ record })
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

describe('历史页布局还原', () => {
  it('翻页后序号连续，加载期间保留当前记录的序号', async () => {
    // 为两页记录提供分页响应，并延迟第二页返回。
    const secondPage = deferredResponse()
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname !== '/api/v1/records') return defaultRespond(url, options)
      if (url.searchParams.get('page') === '2') return secondPage.promise
      return success({
        records: [record],
        page: 1,
        page_size: 20,
        total: 22,
        total_pages: 2,
      })
    }
    const wrapper = mountPage()
    await flushPromises()

    // 翻页请求未完成时，旧记录仍显示第一页的序号。
    expect(wrapper.get('.history-row-number').text()).toBe('1')
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    expect(wrapper.get('.history-row-number').text()).toBe('1')

    // 第二页响应返回后，序号从 21 继续递增。
    secondPage.resolve(
      success({
        records: [record, { ...record, session_id: 'second-record' }],
        page: 2,
        page_size: 20,
        total: 22,
        total_pages: 2,
      }),
    )
    await flushPromises()
    expect(wrapper.findAll('.history-row-number').map((cell) => cell.text())).toEqual(['21', '22'])
  })

  it('展示序号及原有六列与单行摘要，仅在底部显示总数', async () => {
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.findAll('th').map((cell) => cell.text())).toEqual([
      '序号',
      '机器',
      '时间',
      'OCR 结果摘要',
      '最终频率',
      '状态',
      '操作',
    ])
    expect(wrapper.findAll('tbody td').map((cell) => cell.text())).toEqual([
      '1',
      record.machine_name,
      formatDate(record.finish_time),
      'ORIGINAL-1；ORIGINAL-2…',
      '52.125 Hz',
      '待复核',
      '查看',
    ])
    expect(wrapper.get('.history-record-summary').attributes('title')).toBe(
      record.recognized_lines.join('\n'),
    )
    expect(wrapper.find('.table-heading').exists()).toBe(false)
    expect(wrapper.findAll('.pagination')).toHaveLength(1)
    expect(wrapper.get('.pagination').text()).toContain('共 1 条')
    expect(wrapper.get('table').text()).not.toContain(record.session_id)
    expect(wrapper.get('table').text()).not.toContain('机器 1')
  })

  it('已复核摘要采用最终文字，保留空结果与缺失频率提示', async () => {
    record = {
      ...record,
      reviewed_at: '2026-10-03T11:00:00Z',
      reviewed_lines: ['FINAL\nLINE', 'SECOND'],
      final_frequency_hz: null,
    }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('.history-record-summary').text()).toBe('FINAL LINE；SECOND')
    expect(wrapper.get('.history-frequency').text()).toBe('—')
    record = { ...record, reviewed_lines: [] }
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('.history-record-summary').text()).toBe('--')
  })

  it('待复核详情在同一滚动区按摘要、结果、原因、编辑、证据、元数据排列', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('header').text()).toBe('记录详情待复核')
    expect(dialog.find('[role="tablist"]').exists()).toBe(false)
    const body = dialog.get('.history-detail-scroll')
    expect(
      Array.from(body.element.children)
        .filter((element) => element.tagName !== 'TRANSITION-STUB')
        .map((element) => element.className),
    ).toEqual([
      'history-summary-card',
      'history-result-cards',
      'history-review-reason',
      'history-review-editor',
      'evidence-preview',
      'history-record-meta',
    ])
    expect(body.get('.history-summary-machine h3').text()).toBe(record.machine_name)
    expect(body.get('.history-summary-machine time').text()).toBe(formatDate(record.finish_time))
    expect(body.get('.history-summary-frequency').text()).toContain('52.125 Hz')
    expect(body.get('.history-original-result').text()).toContain(
      record.recognized_lines.join('\n'),
    )
    expect(body.get('.history-review-reason p').text()).toBe(record.review_reason)
    expect((body.get('textarea').element as HTMLTextAreaElement).value).toBe(
      record.recognized_lines.join('\n'),
    )
    expect(body.find('input[type="checkbox"]').exists()).toBe(false)
    expect(body.findAll('.history-review-actions button').map((button) => button.text())).toEqual([
      '确认无误',
      '保存并完成复核',
    ])
    expect(body.get('.history-directory-meta dd').text()).toBe(record.evidence_directory)
    expect(body.get('.history-session-meta dd').text()).toBe(record.session_id)
    expect(body.find('.history-reviewed-meta').exists()).toBe(false)
    expect(dialog.get('.history-detail-actions').element.parentElement).toBe(dialog.element)
    expect(requests.some((request) => request.url.pathname === `${recordPath}/evidence`)).toBe(true)
  })

  it.each([null, ['人工结果'], []])(
    '已复核详情保留原文与人工结果并排，禁止再次编辑：%s',
    async (reviewedLines) => {
      record = { ...record, reviewed_at: '2026-10-03T11:00:00Z', reviewed_lines: reviewedLines }
      const wrapper = mountPage()
      await flushPromises()
      await openRecord(wrapper)
      expect(wrapper.findAll('.history-result-card')).toHaveLength(2)
      expect(wrapper.get('.history-original-result .history-result-text').text()).toBe(
        record.recognized_lines.join('\n'),
      )
      expect(wrapper.get('.history-final-result .history-result-text').text()).toBe(
        (reviewedLines ?? record.recognized_lines).join('\n') || '--',
      )
      expect(wrapper.get('.history-final-result').text()).toContain('已确认')
      expect(wrapper.find('.history-review-reason').exists()).toBe(true)
      expect(wrapper.find('textarea').exists()).toBe(false)
      expect(wrapper.find('.history-review-actions').exists()).toBe(false)
      expect(wrapper.get('.history-reviewed-meta dd').text()).toBe(formatDate(record.reviewed_at))
    },
  )

  it('正常记录只有原始结果，隐藏复核原因、最终结果和编辑操作', async () => {
    record = { ...record, needs_review: false, recognized_lines: [], final_frequency_hz: null }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(wrapper.get('.history-detail-status').text()).toBe('正常')
    expect(wrapper.get('.history-original-result .history-result-text').text()).toBe('--')
    expect(wrapper.get('.history-summary-frequency strong').text()).toBe('—')
    expect(wrapper.find('.history-final-result').exists()).toBe(false)
    expect(wrapper.find('.history-review-reason').exists()).toBe(false)
    expect(wrapper.find('.history-review-editor').exists()).toBe(false)
  })

  it('确认无误提交 null，保存文字提交原始草稿，并在成功后切为只读', async () => {
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === `${recordPath}/review`) {
        const submitted = JSON.parse(options.body as string).edited_text
        record = {
          ...record,
          reviewed_at: '2026-10-03T11:00:00Z',
          reviewed_lines: submitted == null ? null : ['SERVER-NORMALIZED'],
        }
        return success({ record })
      }
      return defaultRespond(url, options)
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.get('textarea').setValue('这个草稿不应提交')
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await flushPromises()
    expect(
      JSON.parse(
        requests.find((request) => request.url.pathname.endsWith('/review'))!.options
          .body as string,
      ),
    ).toEqual({ edited_text: null })
    expect(wrapper.find('textarea').exists()).toBe(false)
    expect(wrapper.get('.history-final-result .history-result-text').text()).toBe(
      record.recognized_lines.join('\n'),
    )

    // 重新读取另一条待复核状态，保存按钮使用用户的原始草稿。
    record = { ...initialRecord }
    await wrapper.get('.history-detail-actions button').trigger('click')
    await openRecord(wrapper)
    await wrapper.get('textarea').setValue(' raw \n edited ')
    await wrapper.findAll('.history-review-actions button')[1]!.trigger('click')
    await flushPromises()
    expect(
      JSON.parse(
        requests.filter((request) => request.url.pathname.endsWith('/review')).at(-1)!.options
          .body as string,
      ),
    ).toEqual({ edited_text: ' raw \n edited ' })
    expect(wrapper.get('.history-final-result').text()).toContain('SERVER-NORMALIZED')
  })

  it('保存时禁用两个入口，失败保留草稿并允许重试', async () => {
    const pending = deferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname.endsWith('/review') ? pending.promise : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.get('textarea').setValue('未保存的文字')
    await wrapper.findAll('.history-review-actions button')[1]!.trigger('click')
    for (const button of wrapper.findAll('.history-review-actions button'))
      expect(button.attributes('disabled')).toBeDefined()
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    expect(requests.filter((request) => request.url.pathname.endsWith('/review'))).toHaveLength(1)
    pending.resolve(
      new Response(JSON.stringify({ success: false, message: '保存失败' }), { status: 503 }),
    )
    await flushPromises()
    expect(wrapper.get('.history-review-editor [role="alert"]').text()).toBe('保存失败')
    expect((wrapper.get('textarea').element as HTMLTextAreaElement).value).toBe('未保存的文字')
    expect(
      wrapper
        .findAll('.history-review-actions button')
        .every((button) => button.attributes('disabled') === undefined),
    ).toBe(true)
  })

  it('复核保存成功而详情刷新失败时移除旧编辑入口，并保留成功事实和重试', async () => {
    const defaultRespond = respond
    let saved = false
    respond = (url, options) => {
      if (url.pathname.endsWith('/review')) {
        saved = true
        record = { ...record, reviewed_at: '2026-10-03T11:00:00Z', reviewed_lines: ['已保存文字'] }
        return success(null)
      }
      if (url.pathname === recordPath && saved)
        return new Response(JSON.stringify({ success: false, message: '详情同步失败' }), {
          status: 503,
        })
      return defaultRespond(url, options)
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('[role="alert"]').text()).toContain('详情同步失败')
    expect(dialog.get('.notice.success').text()).toBe('复核结果已保存。')
    expect(dialog.find('.history-review-editor').exists()).toBe(false)
    expect(dialog.find('.history-detail-status').exists()).toBe(false)
    expect(requests.filter((request) => request.url.pathname.endsWith('/review'))).toHaveLength(1)

    respond = defaultRespond
    await dialog.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.history-detail-status').text()).toBe('已复核')
    expect(wrapper.get('.history-final-result').text()).toContain('已保存文字')
    expect(wrapper.find('.history-review-editor').exists()).toBe(false)
  })

  it('变更查询保留只读旧行和总数，空结果与失败均保留七列表头', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const pending = deferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records' ? pending.promise : defaultRespond(url, options)
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('新的筛选')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.findAll('th')).toHaveLength(7)
    expect(wrapper.get('.history-view-button').attributes('disabled')).toBeDefined()
    expect(wrapper.get('.results-content').attributes('inert')).toBeDefined()
    expect(wrapper.get('.pagination').text()).toContain('共 1 条')
    pending.resolve(recordPage([]))
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain('当前条件下没有历史记录')
    expect(wrapper.get('.pagination').text()).toContain('共 0 条')
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? new Response(JSON.stringify({ success: false, message: '查询失败' }), { status: 503 })
        : defaultRespond(url, options)
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('另一筛选')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.findAll('th')).toHaveLength(7)
    expect(wrapper.get('[role="alert"]').text()).toContain('查询失败')
    expect(wrapper.get('.pagination').text()).toContain('共 0 条')
    expect(wrapper.get('.record-update-error').text()).toContain('显示上次查询结果')
  })

  it('关闭再打开时丢弃迟到的详情读取', async () => {
    const first = deferredResponse()
    const second = deferredResponse()
    const defaultRespond = respond
    let count = 0
    respond = (url, options) =>
      url.pathname === recordPath
        ? ++count === 1
          ? first.promise
          : second.promise
        : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.get('.history-detail-actions button').trigger('click')
    await openRecord(wrapper)
    second.resolve(success({ record: { ...record, machine_name: '新详情' } }))
    await flushPromises()
    first.resolve(success({ record: { ...record, machine_name: '旧详情' } }))
    await flushPromises()
    expect(wrapper.get('.history-summary-machine h3').text()).toBe('新详情')
  })

  it.each(['成功', '失败'])('关闭再打开同一记录后忽略旧保存的%s反馈', async (outcome) => {
    const pending = deferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname.endsWith('/review') ? pending.promise : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await wrapper.get('.history-detail-actions button').trigger('click')
    await openRecord(wrapper)
    if (outcome === '成功')
      record = { ...record, reviewed_at: '2026-10-03T11:00:00Z', reviewed_lines: null }
    pending.resolve(
      outcome === '成功'
        ? success({ record })
        : new Response(JSON.stringify({ success: false, message: '旧保存错误' }), { status: 503 }),
    )
    await flushPromises()
    expect(wrapper.find('.notice.success').exists()).toBe(false)
    expect(wrapper.find('.history-review-editor .inline-error').exists()).toBe(false)
    if (outcome === '成功') {
      expect(wrapper.find('textarea').exists()).toBe(false)
      expect(wrapper.get('.history-detail-status').text()).toBe('已复核')
    } else expect(wrapper.find('textarea').exists()).toBe(true)
  })

  it('复制完整 Session ID 并保留可恢复的复制错误', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.get('[aria-label="复制 Session ID"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenLastCalledWith(record.session_id)
    expect(wrapper.text()).toContain('Session ID 已复制。')
    writeText.mockRejectedValueOnce(new Error('剪贴板拒绝'))
    await wrapper.get('[aria-label="复制 Session ID"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.inline-error').text()).toContain('剪贴板拒绝')
    expect(wrapper.get('.history-session-meta dd').text()).toBe(record.session_id)
  })

  it('不存在或读取失败的详情保留关闭和重试入口', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === recordPath ? success({ record: null }) : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(wrapper.get('[role="dialog"]').text()).toContain('记录已不存在')
    expect(wrapper.find('.history-record-meta').exists()).toBe(false)
    await wrapper.get('.history-detail-actions button').trigger('click')
    respond = (url, options) =>
      url.pathname === recordPath
        ? new Response(JSON.stringify({ success: false, message: '详情失败' }), { status: 503 })
        : defaultRespond(url, options)
    await openRecord(wrapper)
    expect(wrapper.get('[role="dialog"] [role="alert"]').text()).toContain('详情失败')
    respond = defaultRespond
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.history-record-meta').text()).toContain(record.session_id)
  })

  it('源码锁定原版表格尺寸与统一滚动结构，不改共享标题或筛选组件', () => {
    const source = readFileSync(resolve(process.cwd(), 'src/views/HistoryView.vue'), 'utf8')
    expect(source).toMatch(/\.history-table th\s*\{[^}]*height: 44px/)
    expect(source).toMatch(/\.history-table td\s*\{[^}]*height: 58px/)
    expect(source).toMatch(/\.history-detail-scroll\s*\{[^}]*overflow-y: auto/)
    expect(source).toMatch(/\.history-review-editor textarea\s*\{[^}]*height: 125px/)
    expect(source).toContain('<RecordFilters')
    expect(source).not.toContain('TabsRoot')
    expect(source).not.toContain('page-heading')
  })
})
