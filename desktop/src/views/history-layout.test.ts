import { getDescription, getReviewField, setReviewField, updateFilter } from '../testControls'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { configureApi } from '../lib/api'
import { formatDate } from '../lib/format'
import { runtime } from '../composables/useRuntime'
import type { CycleRecord, EvidenceImage, Snapshot } from '../lib/types'
import HistoryView from './HistoryView.vue'

// 仅替换浮层挂载位置，保留标题槽、真实表单和证据组件。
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
const requests: { url: URL; options: RequestInit }[] = []
const writeText = vi.fn()
const initialRecord: CycleRecord = {
  cycle_id: 'session/with spaces',
  machine_id: '1',
  machine_name: '一号皮带机',
  start_time: '2026-10-03T10:00:00Z',
  finish_time: '2026-10-03T10:00:05Z',
  recognized_lines: ['BATCH20261016G', '1234567A', '003', '45'],
  final_frequency_hz: 52.125,
  original_frequency_hz: 52.125,
  evidence_directory: '/test/evidence/<readonly>',
  needs_review: true,
  review_reason: '<请检查识别结果>',
  reviewed_at: null,
  reviewed_lines: null,
}
let record: CycleRecord
let frequencyImage: EvidenceImage | null
let respond: (url: URL, options: RequestInit) => Response | Promise<Response>
const recordPath = `/api/v1/records/${encodeURIComponent(initialRecord.cycle_id)}`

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
 * Args: records: 当前页的周期记录；unavailableMonths: 未能读取的月份。
 * Returns: Response // 每页 20 条的单页响应，total 为传入记录数量
 */
function recordPage(records: CycleRecord[], unavailableMonths: string[] = []) {
  return success({
    records,
    page: 1,
    page_size: 20,
    total: records.length,
    total_pages: 1,
    unavailable_months: unavailableMonths,
  })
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
 * Args: useDialogHarness: 是否替换弹窗的挂载位置。
 * Returns: VueWrapper // 可操作 DOM 与真实页面逻辑的测试包装器
 */
function mountPage(useDialogHarness = true) {
  const wrapper = mount(HistoryView, {
    attachTo: document.body,
    global: { stubs: useDialogHarness ? { ElDialog: DialogHarness } : {} },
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
  await wrapper.get(`[aria-label="查看周期 ${initialRecord.cycle_id}"]`).trigger('click')
  await flushPromises()
  const checkbox = wrapper.find('.evidence-select-checkbox input')
  if (checkbox.exists()) await checkbox.setValue(true)
}
// 在页面提交文字查询并等待读取完成。
async function submitTextQuery(wrapper: VueWrapper, text: string) {
  await wrapper.get('input[aria-label="搜索识别文字"]').setValue(text)
  await wrapper.get('form').trigger('submit')
  await flushPromises()
}

function getButton(wrapper: Pick<DOMWrapper<Element>, 'findAll'>, label: string) {
  return wrapper.findAll('button').find((button) => button.text() === label)!
}

// 读取指定区域内依次标亮的原文。
function getMarkedText(region: Pick<DOMWrapper<Element>, 'findAll'>) {
  return region.findAll('mark').map((mark) => mark.text())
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
 * 按标签读取详情概况卡片中的数值。
 * Args:
 *   wrapper: 详情弹窗或滚动区包装器；label: 概况字段的显示标签。
 * Returns:
 *   DOMWrapper // 字段值节点
 */
function getMetric(wrapper: { findAll(selector: string): DOMWrapper<Element>[] }, label: string) {
  const card = wrapper
    .findAll('.history-detail-metric')
    .find((item) => item.get('span').text() === label)!
  return new DOMWrapper(card.element.querySelector('strong, time')!)
}

beforeEach(() => {
  configureApi('http://127.0.0.1:8765', 'history-test-token')
  record = { ...initialRecord }
  frequencyImage = null
  requests.length = 0
  writeText.mockReset().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  respond = (url) => {
    if (url.pathname === '/api/v1/configuration/frequency-range')
      return success({ minimum_frequency_hz: '0.01', maximum_frequency_hz: '200' })
    if (url.pathname === '/api/v1/records/machines')
      return success({ machines: [{ machine_id: '1', machine_name: record.machine_name }] })
    if (url.pathname === '/api/v1/records') return recordPage([record])
    if (url.pathname === recordPath) return success({ record })
    if (url.pathname.endsWith('/evidence'))
      return success({
        images:
          record.needs_review && !record.reviewed_at
            ? [
                {
                  image_id: 'evidence-1',
                  filename: 'evidence-1.jpg',
                  url: '/evidence-1',
                  thumbnail_url: '/evidence-1-thumb',
                },
              ]
            : [],
        frequency_image: frequencyImage,
        state: record.needs_review && !record.reviewed_at ? 'available' : 'no_images',
        count: record.needs_review && !record.reviewed_at ? 1 : 0,
        page: 1,
        page_size: 24,
        total_pages: 1,
      })
    if (frequencyImage && `${url.pathname}${url.search}` === frequencyImage.thumbnail_url) {
      return new Response(new Blob(['frequency-thumbnail'], { type: 'image/jpeg' }))
    }
    if (frequencyImage && url.pathname === frequencyImage.url) {
      return new Response(new Blob(['frequency-original'], { type: 'image/jpeg' }))
    }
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
  runtime.value = null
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
    expect(wrapper.get('tbody .history-row-number').text()).toBe('1')
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    expect(wrapper.get('tbody .history-row-number').text()).toBe('1')

    // 第二页响应返回后，序号从 21 继续递增。
    secondPage.resolve(
      success({
        records: [record, { ...record, cycle_id: 'second-record' }],
        page: 2,
        page_size: 20,
        total: 22,
        total_pages: 2,
      }),
    )
    await flushPromises()
    expect(wrapper.findAll('tbody .history-row-number').map((cell) => cell.text())).toEqual([
      '21',
      '22',
    ])
  })

  it('展示多选、序号、>8位、8位及基础列，待复核行突出显示并仅在底部显示总数', async () => {
    record = { ...record, final_frequency_hz: 52.1258, original_frequency_hz: 52.1258 }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.findAll('th').map((cell) => cell.text())).toEqual([
      '',
      '序号',
      '机器',
      '时间',
      '>8位',
      '8位',
      '最终频率',
      '状态',
      '操作',
    ])
    expect(wrapper.findAll('tbody td').map((cell) => cell.text())).toEqual([
      '',
      '1',
      record.machine_name,
      formatDate(record.finish_time),
      'BATCH20261016G',
      '1234567A',
      '52.1258 Hz',
      '待复核',
      '去复核',
    ])
    expect(wrapper.get('tbody tr').classes()).toContain('history-row-pending')
    expect(wrapper.get('tbody .history-model-text').text()).toBe('BATCH20261016G')
    expect(wrapper.get('tbody .history-record-model [title]').attributes('title')).toBe(
      record.recognized_lines.join('\n'),
    )
    expect(wrapper.find('.table-heading').exists()).toBe(false)
    expect(wrapper.findAll('.pagination')).toHaveLength(1)
    expect(wrapper.get('.pagination').text()).toContain('共 1 条')
    expect(wrapper.get('table').text()).not.toContain(record.cycle_id)
    expect(wrapper.get('table').text()).not.toContain('机器 1')
  })

  it('总数超过一万条封顶时显示 10000+ 与缩小筛选范围提示', async () => {
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname !== '/api/v1/records') return defaultRespond(url, options)
      return success({
        records: [record],
        page: 1,
        page_size: 20,
        total: 10000,
        total_capped: true,
        total_pages: 500,
      })
    }
    const wrapper = mountPage()
    await flushPromises()
    const paginationText = wrapper.get('.pagination').text()
    expect(paginationText).toContain('共 10000+ 条 · 第 1 / 500 页')
    expect(paginationText).toContain('最多展示前 10000 条，请缩小筛选范围')
  })

  it('部分月份未能读取时，列表和零命中空态都显示月份，完整查询后清除提示', async () => {
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname !== '/api/v1/records') return defaultRespond(url, options)
      const text = url.searchParams.get('text_query')
      if (text === 'FOUND') return recordPage([record])
      return recordPage(text ? [] : [record], ['2026-10', '2026-08'])
    }
    const wrapper = mountPage()
    await flushPromises()
    const results = wrapper.get('section[aria-label="历史记录"]')
    const message = '2026 年 10 月、2026 年 8 月未能查询'
    expect(results.get('[role="alert"]').text()).toContain(message)
    expect(results.find('[aria-label^="查看周期"]').exists()).toBe(true)

    await submitTextQuery(wrapper, 'MISSING')
    expect(results.get('[role="alert"]').text()).toContain(message)
    expect(results.get('[data-state="empty"]').text()).toContain('可读月份中没有匹配的历史记录')
    expect(results.get('.pagination').text()).toContain('共 0 条')

    await submitTextQuery(wrapper, 'FOUND')
    expect(results.text()).not.toContain('未能查询')
    expect(results.find('[aria-label^="查看周期"]').exists()).toBe(true)
  })

  it('查询范围内月库全部不可读时，结果区显示故障月份及重试入口', async () => {
    const defaultRespond = respond
    const message = '历史查询不完整，未能读取的月份为 2026-10、2026-08。'
    respond = (url, options) =>
      url.pathname === '/api/v1/records'
        ? Response.json({ success: false, message }, { status: 503 })
        : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    const results = wrapper.get('section[aria-label="历史记录"]')
    expect(results.get('[data-state="error"]').text()).toContain(message)
    expect(results.get('[data-state="error"] button').text()).toBe('重新读取')
    expect(results.find('[data-state="empty"]').exists()).toBe(false)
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
    expect(wrapper.get('tbody .history-record-model').text()).toBe('FINAL LINE；SECOND')
    expect(wrapper.get('tbody .history-record-serial').text()).toBe('--')
    expect(wrapper.get('tbody .history-frequency').text()).toBe('—')
    record = { ...record, reviewed_lines: [] }
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('tbody .history-record-model').text()).toBe('--')
    expect(wrapper.get('tbody .history-record-serial').text()).toBe('--')
  })

  it('待复核详情采用顶部暗房与下方卡片分区（概况、复核文字、最终频率、更多信息）', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('header').text()).toContain('周期详情')
    expect(dialog.find('[role="tablist"]').exists()).toBe(false)
    const body = dialog.get('.history-detail-scroll')
    expect(
      Array.from(body.element.children)
        .filter((element) => element.tagName !== 'TRANSITION-STUB')
        .map(
          (element) =>
            Array.from(element.classList).find(
              (name) => !name.startsWith('el-') && !name.startsWith('is-'),
            ) || element.className,
        ),
    ).toEqual(['evidence-preview', 'history-detail-body'])
    expect(
      Array.from(body.get('.history-detail-body').element.children).map(
        (element) =>
          Array.from(element.classList).find(
            (name) =>
              name !== 'history-detail-card' &&
              !name.startsWith('el-') &&
              !name.startsWith('is-'),
          ) || element.className,
      ),
    ).toEqual([
      'history-detail-summary',
      'history-review-card',
      'history-frequency-card',
      'history-detail-more-wrap',
    ])
    expect(body.findAll('.history-detail-metric')).toHaveLength(4)
    expect(getMetric(body, '机器编号').text()).toBe(record.machine_name)
    expect(getMetric(body, '完成时间').text()).toBe(formatDate(record.finish_time))
    expect(getMetric(body, '开始时间').text()).toBe(formatDate(record.start_time))
    expect(getReviewField(body, '人工复核频率')).toBe('52.125')
    expect(body.find('.history-detail-frequency').exists()).toBe(false)
    expect(body.find('.history-frequency-feedback').exists()).toBe(false)
    expect(body.find('.history-frequency-thumbnail').exists()).toBe(false)
    expect(body.get('.history-detail-duration').text()).toBe('5.0s')
    // 状态标签在仪器抬头条内，复核原因在通栏醒目警告条中独立强调。
    expect(dialog.get('.history-detail-status').text()).toBe('待复核')
    expect(body.get('.history-alert-strip').classes()).not.toContain('is-readonly')
    expect(body.get('.history-detail-reason').text()).toBe(record.review_reason)
    // 正式识别文字按左三右二填入对应输入框，缺失项与改动项即时提供行内提示。
    expect(getReviewField(body, '>8位文字')).toBe('BATCH20261016G')
    expect(getReviewField(body, '8位文字')).toBe('1234567A')
    expect(getReviewField(body, '3位文字')).toBe('003')
    expect(getReviewField(body, '2位文字')).toBe('45')
    await setReviewField(wrapper, '2位文字', '')
    expect(body.findAll('.history-inline-warn-badge').map((badge) => badge.text())).toEqual([
      '缺失',
    ])
    await setReviewField(wrapper, '2位文字', '46')
    expect(body.get('.history-inline-old').text()).toBe('45')
    await setReviewField(wrapper, '2位文字', '45')
    expect(body.findAll('.history-review-error')).toHaveLength(0)
    expect(body.find('.history-review-summary').exists()).toBe(false)
    expect(body.find('.evidence-select-checkbox input').exists()).toBe(true)
    expect(dialog.findAll('.history-review-actions button').map((button) => button.text())).toEqual(
      ['完成复核'],
    )
    expect(getDescription(body, '证据目录').text()).toBe(record.evidence_directory)
    expect(getDescription(body, '周期编号').text()).toBe(record.cycle_id)
    const metaLabels = body.findAll('.el-descriptions__label').map((item) => item.text())
    expect(metaLabels).not.toContain('复核时间')
    expect(dialog.get('.history-detail-actions').element.parentElement).toBe(dialog.element)
    expect(dialog.get('.history-detail-actions').text()).not.toContain(record.cycle_id)
    expect(requests.some((request) => request.url.pathname === `${recordPath}/evidence`)).toBe(true)
  })

  it('在最终频率旁显示缩略图，按需读取原图并独立关闭频率弹窗', async () => {
    // 准备单独的频率截图地址，并使用真实弹窗测试键盘操作。
    const original = `${recordPath}/images/frequency`
    frequencyImage = {
      image_id: 'frequency',
      filename: 'frequency.jpg',
      url: original,
      thumbnail_url: `${original}?thumbnail=true`,
    }
    let imageCount = 0
    vi.stubGlobal(
      'URL',
      class extends URL {
        static createObjectURL = () => `blob:history-${++imageCount}`
        static revokeObjectURL = vi.fn()
      },
    )
    const wrapper = mountPage(false)
    await flushPromises()
    await openRecord(wrapper)
    const body = new DOMWrapper(document.body)
    const thumbnail = body.get('.history-frequency-card .history-frequency-thumbnail')

    // 缩略图紧贴原位频率输入框，请求复用鉴权，皮带数量和选择独立。
    expect(thumbnail.get('img').attributes('alt')).toBe('频率截图缩略图')
    expect(body.get('.history-frequency-input').element.nextElementSibling).toBe(thumbnail.element)
    expect(requests.filter(({ url }) => url.pathname === `${recordPath}/evidence`)).toHaveLength(1)
    const screenshotRequests = () => requests.filter(({ url }) => url.pathname === original)
    expect(screenshotRequests().map(({ url }) => url.search)).toEqual(['?thumbnail=true'])
    expect(screenshotRequests()[0]!.options.headers).toEqual({
      Authorization: 'Bearer history-test-token',
    })
    expect(body.findAll('.evidence-detail-thumbnail')).toHaveLength(1)
    await body.get('.evidence-select-checkbox input').setValue(true)
    expect(body.get('.history-retain-reminder').text()).toBe('留存 1 / 1 张')

    // 点击才读取原图，关闭频率图后继续当前复核。
    await thumbnail.trigger('click')
    await flushPromises()
    expect(body.get('.history-frequency-preview img').attributes('alt')).toBe('频率截图原图')
    expect(screenshotRequests().map(({ url }) => url.search)).toEqual(['?thumbnail=true', ''])
    expect(body.findAll('.el-dialog')).toHaveLength(2)
    await body.get('.history-frequency-preview').trigger('keydown', { key: 'r' })
    expect(body.get('.evidence-detail-stage').classes()).not.toContain('is-rotated')
    await body.get('.history-frequency-preview').trigger('keydown', {
      key: 'Escape',
      code: 'Escape',
    })
    await flushPromises()
    expect(body.find('.history-frequency-preview').exists()).toBe(false)
    expect(body.find('.history-record-dialog').exists()).toBe(true)
    expect(body.get('.history-retain-reminder').text()).toBe('留存 1 / 1 张')

    // 关闭按钮走同一流程，不额外读取证据列表。
    await thumbnail.trigger('click')
    await flushPromises()
    await body.findAll('.el-dialog__headerbtn').at(-1)!.trigger('click')
    await flushPromises()
    expect(body.find('.history-frequency-preview').exists()).toBe(false)
    expect(body.find('.history-record-dialog').exists()).toBe(true)
    expect(requests.filter(({ url }) => url.pathname === `${recordPath}/evidence`)).toHaveLength(1)
  })

  it.each([null, ['人工结果'], []])(
    '已复核详情默认只读展示最终结果并提供统一编辑入口：%s',
    async (reviewedLines) => {
      record = { ...record, reviewed_at: '2026-10-03T11:00:00Z', reviewed_lines: reviewedLines }
      const wrapper = mountPage()
      await flushPromises()
      await openRecord(wrapper)
      expect(wrapper.find('.history-final-result').exists()).toBe(true)
      if (reviewedLines === null) {
        expect(wrapper.get('.history-final-result .history-read-main').text()).toBe(
          'BATCH20261016G',
        )
        expect(
          wrapper.findAll('.history-final-result .history-read-code').map((item) => item.text()),
        ).toEqual(['003', '45'])
        expect(
          wrapper
            .findAll('.history-final-result .history-read-serial-cell')
            .map((item) => item.text()),
        ).toEqual(['1234567A'])
        expect(wrapper.findAll('.history-final-result .is-changed')).toHaveLength(0)
      } else if (reviewedLines.length) {
        expect(wrapper.get('.history-final-result .history-readonly-plain').text()).toContain(
          '人工结果',
        )
      } else {
        // 全部文字被清空时，展示空位并保留原始 OCR 对照。
        expect(wrapper.get('.history-final-result .history-read-main').text()).toBe('—')
        expect(
          wrapper.findAll('.history-final-result .history-inline-old').map((item) => item.text()),
        ).toEqual(['BATCH20261016G', '003', '45', '1234567A'])
      }
      expect(wrapper.get('.history-alert-strip').classes()).toContain('is-readonly')
      expect(wrapper.get('.history-detail-reason').text()).toBe(record.review_reason)
      expect(wrapper.find('.history-review-card').exists()).toBe(false)
      expect(wrapper.find('.history-review-actions').exists()).toBe(false)
      expect(wrapper.get('.history-edit-actions button').text()).toBe('编辑')
      expect(getDescription(wrapper, '复核时间').text()).toBe(formatDate(record.reviewed_at))
    },
  )

  it('已复核详情按左三右二展示最终结果，并内联高亮改动与原 OCR 删除线', async () => {
    record = {
      ...record,
      recognized_items: [
        { category: 'long', text: 'BATCH20261016G' },
        { category: '8', text: '1234567A' },
        { category: '3', text: '003' },
        { category: '2', text: '45' },
      ],
      reviewed_at: '2026-10-03T11:00:00Z',
      reviewed_lines: ['BATCH20261016G', '292621', '12', '0'],
      reviewed_items: [
        { category: 'long', text: 'BATCH20261016G' },
        { category: '8', text: '292621' },
        { category: '3', text: '12' },
        { category: '2', text: '0' },
      ],
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    const leftLines = wrapper.findAll(
      '.history-final-result .history-codes-left .history-slot-line',
    )
    expect(
      leftLines.map((line) => [
        line.get('.history-slot-key').text(),
        line.get('.history-read-main, .history-read-code').text(),
        line.get('.history-read-main, .history-read-code').classes().includes('is-changed'),
        line.find('.history-inline-old').exists() ? line.get('.history-inline-old').text() : '',
      ]),
    ).toEqual([
      ['>8', 'BATCH20261016G', false, ''],
      ['3位', '12', true, '003'],
      ['2位', '0', true, '45'],
    ])
    const serialCell = wrapper.get('.history-final-result .history-read-serial-cell')
    expect(serialCell.get('span').text()).toBe('292621')
    expect(serialCell.get('span').classes()).toContain('is-changed')
    expect(serialCell.get('.history-inline-old').text()).toBe('1234567A')
  })

  it('只确认原 OCR 时，人工最终结果沿用 OCR 类别且不标记改动', async () => {
    record = {
      ...record,
      recognized_items: [{ category: '8', text: '1234567A' }],
      recognized_lines: ['1234567A'],
      reviewed_at: '2026-10-03T11:00:00Z',
      reviewed_lines: null,
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    const serialCell = wrapper.get('.history-final-result .history-read-serial-cell')
    expect(serialCell.get('span').text()).toBe('1234567A')
    expect(serialCell.get('span').classes()).not.toContain('is-changed')
    expect(serialCell.find('.history-inline-old').exists()).toBe(false)
  })

  it('OCR 缺少 2 位且人工仅保留 8 位时，只读矩阵准确标记改动与未改动的缺失位', async () => {
    record = {
      ...record,
      recognized_lines: ['BATCH20261016G', '1234567A', '003'],
      recognized_items: [
        { category: 'long', text: 'BATCH20261016G' },
        { category: '8', text: '1234567A' },
        { category: '3', text: '003' },
      ],
      reviewed_at: '2026-10-03T11:00:00Z',
      reviewed_lines: ['292621'],
      reviewed_items: [{ category: '8', text: '292621' }],
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    const leftLines = wrapper.findAll(
      '.history-final-result .history-codes-left .history-slot-line',
    )
    expect(
      leftLines.map((line) => [
        line.get('.history-slot-key').text(),
        line.get('.history-read-main, .history-read-code').text(),
        line.get('.history-read-main, .history-read-code').classes().includes('is-changed'),
        line.find('.history-inline-old').exists() ? line.get('.history-inline-old').text() : '',
      ]),
    ).toEqual([
      ['>8', '—', true, 'BATCH20261016G'],
      ['3位', '—', true, '003'],
      ['2位', '—', false, ''],
    ])
    const serialCell = wrapper.get('.history-final-result .history-read-serial-cell')
    expect(serialCell.get('span').text()).toBe('292621')
    expect(serialCell.get('span').classes()).toContain('is-changed')
    expect(serialCell.get('.history-inline-old').text()).toBe('1234567A')
  })

  it('正常记录默认展示原始结果，隐藏复核原因并提供统一编辑入口', async () => {
    record = { ...record, needs_review: false, recognized_lines: [], final_frequency_hz: null }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(wrapper.get('.history-detail-status').text()).toBe('正常')
    const leftLines = wrapper.findAll(
      '.history-original-result .history-codes-left .history-slot-line',
    )
    expect(
      leftLines.map((line) => [
        line.get('.history-slot-key').text(),
        line.get('.history-read-main, .history-read-code').text(),
      ]),
    ).toEqual([
      ['>8', '—'],
      ['3位', '—'],
      ['2位', '—'],
    ])
    expect(
      wrapper.get('.history-original-result .history-codes-right .history-read-code').text(),
    ).toBe('—')
    expect(getMetric(wrapper, '最终频率').text()).toBe('—')
    expect(wrapper.find('.history-final-result').exists()).toBe(false)
    expect(wrapper.find('.history-alert-strip').exists()).toBe(false)
    expect(wrapper.find('.history-detail-reason').exists()).toBe(false)
    expect(wrapper.find('.history-review-card').exists()).toBe(false)
    expect(wrapper.get('.history-edit-actions button').text()).toBe('编辑')
  })

  it('完成复核提交编辑过的文字草稿，并在成功后切为只读', async () => {
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === `${recordPath}/review`) {
        record = {
          ...record,
          reviewed_at: '2026-10-03T11:00:00Z',
          reviewed_lines: ['SERVER-NORMALIZED'],
        }
        return success({ record })
      }
      return defaultRespond(url, options)
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '3位文字', '007')
    await setReviewField(wrapper, '3位文字', '003')
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await confirmReview(wrapper)
    await flushPromises()
    expect(
      JSON.parse(
        requests.find((request) => request.url.pathname.endsWith('/review'))!.options
          .body as string,
      ),
    ).toEqual({
      reviewed_items: [
        { category: '>8', text: 'BATCH20261016G' },
        { category: '8', text: '1234567A' },
        { category: '3', text: '003' },
        { category: '2', text: '45' },
      ],
      selected_image_ids: ['evidence-1'],
    })
    expect(wrapper.find('.history-review-card').exists()).toBe(false)
    expect(wrapper.get('.history-final-result .history-read-main').text()).toBe('SERVER-NORMALIZED')
    expect(wrapper.get('.history-final-result .history-read-main').classes()).toContain(
      'is-changed',
    )
    expect(wrapper.get('.history-final-result .history-inline-old').text()).toBe('BATCH20261016G')

    // 重新读取另一条待复核状态，完成复核按钮继续提交当前草稿。
    record = { ...initialRecord }
    await wrapper.get('.history-detail-actions button').trigger('click')
    await openRecord(wrapper)
    await setReviewField(wrapper, '2位文字', '46')
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await confirmReview(wrapper)
    await flushPromises()
    expect(
      JSON.parse(
        requests.filter((request) => request.url.pathname.endsWith('/review')).at(-1)!.options
          .body as string,
      ),
    ).toEqual({
      reviewed_items: [
        { category: '>8', text: 'BATCH20261016G' },
        { category: '8', text: '1234567A' },
        { category: '3', text: '003' },
        { category: '2', text: '46' },
      ],
      selected_image_ids: ['evidence-1'],
    })
    expect(wrapper.get('.history-final-result').text()).toContain('SERVER-NORMALIZED')
  })

  it('取消最终确认不提交复核并保留图片选择', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    const confirmation = wrapper.findAll('[role="dialog"]')[1]!
    // 全部保留时按真实数量给出说明，确认按钮沿用主色。
    expect(confirmation.findAll('.review-confirm-counter').map((card) => card.text())).toEqual([
      '本周期图片1张',
      '保留图片1张',
      '删除图片0张',
    ])
    expect(confirmation.get('.review-confirm-note').text()).toBe(
      '本次将保留全部证据图片，不会删除图片。',
    )
    expect(
      confirmation
        .findAll('button')
        .find((button) => button.text() === '确认完成复核')!
        .classes(),
    ).toContain('el-button--primary')
    await confirmation
      .findAll('button')
      .find((button) => button.text() === '取消')!
      .trigger('click')
    expect(requests.filter((request) => request.url.pathname.endsWith('/review'))).toHaveLength(0)
    expect(wrapper.find('.history-review-card').exists()).toBe(true)
    expect(
      (wrapper.get('.evidence-select-checkbox input').element as HTMLInputElement).checked,
    ).toBe(true)
  })

  it('确认弹窗按真实数量提示删除范围并改用危险色按钮', async () => {
    const defaultRespond = respond
    respond = (url, options) => {
      if (!url.pathname.endsWith('/evidence')) return defaultRespond(url, options)
      return success({
        images: ['first', 'second', 'third'].map((imageId) => ({
          image_id: imageId,
          filename: `${imageId}.jpg`,
          url: `/${imageId}`,
          thumbnail_url: `/${imageId}-thumb`,
        })),
        state: 'available',
        count: 3,
        page: 1,
        page_size: 24,
        total_pages: 1,
      })
    }
    const wrapper = mountPage()
    await flushPromises()
    // 三条证据只勾选第一条，确认弹窗需要说明剩余两条会被删除。
    await openRecord(wrapper)
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    const confirmation = wrapper.findAll('[role="dialog"]').at(-1)!
    expect(confirmation.findAll('.review-confirm-counter').map((card) => card.text())).toEqual([
      '本周期图片3张',
      '保留图片1张',
      '删除图片2张',
    ])
    expect(confirmation.find('.review-confirm-note').exists()).toBe(false)
    const confirmButton = confirmation
      .findAll('button')
      .find((button) => button.text().includes('确认'))!
    expect(confirmButton.text()).toBe('确认完成并删除')
    expect(confirmButton.classes()).toContain('el-button--danger')
  })

  it('保存时禁用两个入口，失败保留草稿并允许重试', async () => {
    const pending = deferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname.endsWith('/review') ? pending.promise : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '8位文字', '8765432A')
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    expect(wrapper.findAll('[role="dialog"]')[1]!.text()).toContain('确认复核完成后')
    await confirmReview(wrapper)
    expect(requests.filter((request) => request.url.pathname.endsWith('/review'))).toHaveLength(1)
    pending.resolve(
      new Response(JSON.stringify({ success: false, message: '保存失败' }), { status: 503 }),
    )
    await flushPromises()
    expect(wrapper.get('.history-review-editor .el-alert--error').text()).toBe('保存失败')
    expect(getReviewField(wrapper, '8位文字')).toBe('8765432A')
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
    await confirmReview(wrapper)
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.get('[role="alert"]').text()).toContain('详情同步失败')
    expect(dialog.get('.el-alert--success').text()).toBe('复核结果已保存。')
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

  it('限定日期的文字查询落空后可用原文字重查全部月份', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records' ? recordPage([]) : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    const retryButton = () =>
      wrapper.findAll('button').find((button) => button.text() === '不限时间重新查询')
    expect(retryButton()).toBeUndefined()

    // 提交有效文字，只在返回零条后显示不限时间按钮。
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('BELT1')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(retryButton()).toBeDefined()
    await retryButton()!.trigger('click')
    await flushPromises()

    // 确认立即重查第一页，并同步日期按钮摘要。
    const retried = requests.filter(({ url }) => url.pathname === '/api/v1/records').at(-1)!.url
      .searchParams
    expect(retried.get('text_query')).toBe('BELT1')
    expect(retried.get('page')).toBe('1')
    expect(retried.has('start_date') || retried.has('end_date')).toBe(false)
    expect(wrapper.get('.date-range-trigger').text()).toBe('不限时间')
    expect(retryButton()).toBeUndefined()
  })

  it('变更查询保留只读旧行和总数，空结果与失败均保留表头', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const pending = deferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records' ? pending.promise : defaultRespond(url, options)
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('FILTER1')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.findAll('th')).toHaveLength(9)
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
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('FILTER2')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.findAll('th')).toHaveLength(9)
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
    expect(getMetric(wrapper, '机器编号').text()).toBe('新详情')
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
    await confirmReview(wrapper)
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
    expect(wrapper.find('.el-alert--success').exists()).toBe(false)
    expect(wrapper.find('.history-review-editor .el-alert--error').exists()).toBe(false)
    if (outcome === '成功') {
      expect(wrapper.find('.history-review-card').exists()).toBe(false)
      expect(wrapper.get('.history-detail-status').text()).toBe('已复核')
    } else expect(wrapper.find('.history-review-card').exists()).toBe(true)
  })

  it('复制完整周期编号并保留可恢复的复制错误', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.get('[aria-label="复制周期编号"]').trigger('click')
    await flushPromises()
    expect(writeText).toHaveBeenLastCalledWith(record.cycle_id)
    expect(wrapper.text()).toContain('周期编号已复制。')
    writeText.mockRejectedValueOnce(new Error('剪贴板拒绝'))
    await wrapper.get('[aria-label="复制周期编号"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.el-alert--error').text()).toContain('剪贴板拒绝')
    expect(getDescription(wrapper, '周期编号').text()).toBe(record.cycle_id)
  })

  it('不存在或读取失败的详情保留关闭和重试入口', async () => {
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === recordPath ? success({ record: null }) : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(wrapper.get('[role="dialog"]').text()).toContain('记录已不存在')
    expect(wrapper.find('.history-detail-identifiers').exists()).toBe(false)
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
    expect(wrapper.get('.history-detail-identifiers').text()).toContain(record.cycle_id)
  })

  it('表格使用组件库，详情保留独立滚动和业务筛选', () => {
    const source = readFileSync(resolve(process.cwd(), 'src/views/HistoryView.vue'), 'utf8')
    expect(source).toContain('<ElTable')
    expect(source).toContain('<ElPagination')
    expect(source).toMatch(/\.history-detail-scroll\s*\{[^}]*overflow-y: auto/)
    expect(source).toContain('<RecordFilters')
  })

  it('历史列表按结果区剩余高度自适应每页条数与行高并保留表头吸顶', () => {
    const rowHeightSource = readFileSync(
      resolve(process.cwd(), 'src/composables/usePagedTableRowHeight.ts'),
      'utf8',
    )
    const styleSource = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
    const viewSource = readFileSync(resolve(process.cwd(), 'src/views/HistoryView.vue'), 'utf8')
    const abnormalSource = readFileSync(
      resolve(process.cwd(), 'src/views/AbnormalView.vue'),
      'utf8',
    )
    expect(rowHeightSource).toContain('const DEFAULT_MINIMUM_ROW_HEIGHT = 42')
    expect(rowHeightSource).toContain('Math.floor(availableHeight / minimumRowHeight)')
    expect(rowHeightSource).toContain('resolveAdjustedPage')
    expect(viewSource).toContain('ref="resultsContainer"')
    expect(viewSource).toContain('onPageSizeChange')
    expect(abnormalSource).toContain('onPageSizeChange')
    expect(styleSource).toMatch(/\.table-results \.results-body\s*\{[^}]*overflow: auto/)
    expect(styleSource).toMatch(
      /\.history-table \.el-table__header-wrapper,\s*\.abnormal-events-table \.el-table__header-wrapper\s*\{[^}]*position: sticky/,
    )
    expect(styleSource).toMatch(
      /\.table-page-workspace\s*\{[^}]*height: calc\(100dvh - 48px\)[^}]*min-height: 0/,
    )
    expect(styleSource).toMatch(/\.table-page-main\s*\{[^}]*overflow-y: auto/)
  })

  it('支持单击整行打开详情并在弹窗内连续切换上一条、下一条与下一条待复核', async () => {
    const first = {
      ...initialRecord,
      cycle_id: 'cycle-a',
      machine_name: '一号机',
      needs_review: false,
      reviewed_at: null,
    }
    const second = {
      ...initialRecord,
      cycle_id: 'cycle-b',
      machine_name: '二号机',
      needs_review: true,
      reviewed_at: null,
    }
    const third = {
      ...initialRecord,
      cycle_id: 'cycle-c',
      machine_name: '三号机',
      needs_review: true,
      reviewed_at: null,
    }
    const recordsMap = new Map([
      [first.cycle_id, first],
      [second.cycle_id, second],
      [third.cycle_id, third],
    ])
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return recordPage([first, second, third])
      if (url.pathname.startsWith('/api/v1/records/cycle-')) {
        const id = url.pathname.replace('/api/v1/records/', '')
        if (!id.includes('/')) return success({ record: recordsMap.get(id) ?? null })
      }
      return defaultRespond(url, options)
    }

    const wrapper = mountPage()
    await flushPromises()
    await wrapper.findAll('tbody tr')[0]!.trigger('click')
    await flushPromises()
    expect(getMetric(wrapper, '机器编号').text()).toBe('一号机')
    expect(wrapper.get('.history-pager-index').text()).toBe('1 / 3')
    expect(wrapper.get('[aria-label="上一条记录"]').attributes('disabled')).toBeDefined()

    await wrapper.get('[aria-label="下一条记录"]').trigger('click')
    await flushPromises()
    expect(getMetric(wrapper, '机器编号').text()).toBe('二号机')
    expect(wrapper.get('.history-pager-index').text()).toBe('2 / 3')

    await wrapper.get('.history-pager-pending').trigger('click')
    await flushPromises()
    expect(getMetric(wrapper, '机器编号').text()).toBe('三号机')
    expect(wrapper.get('.history-pager-index').text()).toBe('3 / 3')
    expect(wrapper.get('[aria-label="下一条记录"]').attributes('disabled')).toBeDefined()

    await wrapper.get('[aria-label="上一条记录"]').trigger('click')
    await flushPromises()
    expect(getMetric(wrapper, '机器编号').text()).toBe('二号机')
  })

  it('详情内容使用描述列表和折叠区，样式只引用主题变量', () => {
    const source = readFileSync(resolve(process.cwd(), 'src/views/HistoryView.vue'), 'utf8')
    const searchText = readFileSync(
      resolve(process.cwd(), 'src/components/HistorySearchText.vue'),
      'utf8',
    )
    expect(source).toContain('<ElDescriptions')
    expect(source).toContain('<ElCollapse')
    for (const template of [source, searchText]) {
      expect(template).not.toMatch(/#[0-9a-fA-F]{6}\b/)
      expect(template).not.toContain('v-html')
    }
  })
})

describe('历史备用文字检索', () => {
  it('关闭已应用的包含备用字标签后，保留搜索词并重新查询', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const checkbox = wrapper.get('.backup-text-toggle .el-checkbox input')
    await checkbox.setValue(true)
    await submitTextQuery(wrapper, '432')

    // 点击已应用标签上的关闭按钮。
    const tags = wrapper.get('.history-applied-tags')
    const backupTag = tags.findAll('.el-tag').find((tag) => tag.text() === '包含备用字')!
    const previousCount = requests.length
    await backupTag.get('.el-tag__close').trigger('click')
    await flushPromises()

    // 核对筛选栏和这次实际发出的列表请求。
    expect((checkbox.element as HTMLInputElement).checked).toBe(false)
    const refresh = requests
      .slice(previousCount)
      .filter(({ url }) => url.pathname === '/api/v1/records')
    expect(refresh).toHaveLength(1)
    expect(refresh[0]!.url.searchParams.has('include_backup_text')).toBe(false)
    expect(refresh[0]!.url.searchParams.get('text_query')).toBe('432')

    // 等标签的退出动画结束后检查显示内容。
    await vi.waitFor(() => expect(tags.text()).not.toContain('包含备用字'))
  })

  it('备用字命中使用上次提交的查询，并只列出实际命中的文字', async () => {
    record = { ...record, backup_lines: ['BACKUPLONG01', '7654321B', '0000009C'] }
    const baseRespond = respond
    respond = (url, options) => {
      if (url.pathname !== '/api/v1/records') return baseRespond(url, options)
      const term = url.searchParams.get('text_query')
      if (term === '432' && !url.searchParams.has('include_backup_text')) return recordPage([])
      const matches = term === '432' ? ['7654321B'] : []
      return recordPage([{ ...record, matched_backup_lines: matches }])
    }
    const wrapper = mountPage()
    await flushPromises()
    await submitTextQuery(wrapper, '432')
    expect(wrapper.text()).toContain('勾选「包含备用字」后重试')
    expect(wrapper.find('.history-backup-hit').exists()).toBe(false)

    // 勾选草稿后须提交才更新结果。
    const toggle = wrapper.get('.backup-text-toggle .el-checkbox input')
    await toggle.setValue(true)
    await submitTextQuery(wrapper, '432')
    expect(wrapper.get('.history-backup-hit').text()).toBe('备用字命中：7654321B')
    await toggle.setValue(false)
    expect(wrapper.get('.history-backup-hit').text()).toContain('7654321B')

    // 开启开关但只命中正式文字时，列表不显示提示。
    await toggle.setValue(true)
    await submitTextQuery(wrapper, '003')
    expect(wrapper.find('.history-backup-hit').exists()).toBe(false)
  })

  it.each([
    ['正常', false, null, true],
    ['仅复核频率', true, null, true],
    ['人工改字', true, ['MANUAL'], false],
    ['人工清空', true, [], false],
  ] as const)('%s记录只读详情按人工文字状态展示备用字', async (_, reviewed, lines, visible) => {
    record = {
      ...record,
      needs_review: reviewed,
      reviewed_at: reviewed ? '2026-10-03T11:00:00Z' : null,
      reviewed_lines: lines ? [...lines] : null,
      backup_lines: ['BACKUPLONG01', '7654321B'],
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(wrapper.find('.history-backup-lines').exists()).toBe(visible)
    if (visible) {
      expect(wrapper.get('.history-backup-lines').text()).toContain('备用检索文字')
      expect(wrapper.get('.history-backup-lines').text()).toContain('7654321B')
    }
    await getButton(wrapper, '编辑').trigger('click')
    expect(wrapper.find('.history-backup-lines').exists()).toBe(false)
    expect(wrapper.get('.history-review-editor').text()).not.toContain('BACKUPLONG01')
  })

  it('待复核表单和确认弹窗均不展示备用文字', async () => {
    record = { ...record, backup_lines: ['BACKUPLONG01'] }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(wrapper.find('.history-backup-lines').exists()).toBe(false)
    await getButton(wrapper, '完成复核').trigger('click')
    expect(wrapper.get('[aria-label="确认完成复核？"]').text()).not.toContain('BACKUPLONG01')
  })
})

describe('历史列表与只读详情的文字搜索', () => {
  const serials = ['4226152E', '4226153E', '4226154E', '6726154e']

  beforeEach(() => {
    record = {
      ...record,
      needs_review: false,
      recognized_lines: ['BATCH2615X154E', ...serials, '154', '15'],
    }
  })

  it('提交后展示第三条命中编号，未提交的草稿和清除操作分别保留、移除高亮', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const row = wrapper.get('tbody tr')
    expect(row.get('.history-serial-text').text()).toBe('4226152E×4')
    expect(getMarkedText(row)).toEqual([])

    // 提交带空白的搜索词，再修改输入框草稿。
    await submitTextQuery(wrapper, '1 54e')
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('153E')
    expect(row.get('.history-serial-text').text()).toBe('4226154E×4')
    expect(getMarkedText(row.get('.history-serial-text'))).toEqual(['154E'])
    expect(row.get('.history-model-cell').attributes('title')).toBe(
      record.recognized_lines.join('\n'),
    )
    await openRecord(wrapper)
    expect(getMarkedText(wrapper.get('.history-read-serial-grid'))).toEqual(['154E', '154e'])
    await wrapper.get('.history-footer-close').trigger('click')

    // 移除已提交的文字标签，恢复第一条编号。
    await wrapper.get('.history-applied-tags .el-tag__close').trigger('click')
    await flushPromises()
    expect(row.get('.history-serial-text').text()).toBe('4226152E×4')
    expect(getMarkedText(row)).toEqual([])

    // 提交空白或重置筛选都会清除命中。
    await submitTextQuery(wrapper, '154E')
    await submitTextQuery(wrapper, '   ')
    expect(row.get('.history-serial-text').text()).toBe('4226152E×4')
    expect(getMarkedText(row)).toEqual([])
    await submitTextQuery(wrapper, '154E')
    await wrapper.get('.history-reset-btn').trigger('click')
    await flushPromises()
    expect(row.get('.history-serial-text').text()).toBe('4226152E×4')
    expect(getMarkedText(row)).toEqual([])
  })

  it('组合查询按 8 位专属条件选编号，列表与详情合并同一条内的重叠命中', async () => {
    const wrapper = mountPage()
    await flushPromises()

    // 追加 8 位文字，再提交不限位数的主条件。
    await wrapper.get('.add-text-condition-button').trigger('click')
    await flushPromises()
    await new DOMWrapper(document.body)
      .findAll('.el-dropdown-menu li')
      .find((item) => item.text() === '追加 8 位文字')!
      .trigger('click')
    await flushPromises()
    await wrapper.get('input[aria-label="8 位文字"]').setValue('154e')
    await submitTextQuery(wrapper, '2615')

    // 首条编号也命中主条件，8位编号列优先展示命中追加条件的第三条。
    const row = wrapper.get('tbody tr')
    expect(row.get('.history-serial-text').text()).toBe('4226154E×4')
    expect(getMarkedText(row)).toEqual(['2615', '26154E'])
    expect(row.find('small mark, mark mark').exists()).toBe(false)

    // 详情保留原顺序，每个编号单独标记自己的命中。
    await openRecord(wrapper)
    expect(wrapper.findAll('.history-read-serial-cell').map(getMarkedText)).toEqual([
      ['2615'],
      ['2615'],
      ['26154E'],
      ['26154e'],
    ])
    expect(getMarkedText(wrapper.get('.history-codes-left'))).toEqual(['2615'])
    await wrapper.get('.history-footer-close').trigger('click')

    // 移除主条件后继续按追加条件展示，移除最后一个词后恢复首条。
    const tags = wrapper.get('.history-applied-tags')
    async function removeTag(label: string) {
      const tag = tags.findAll('.el-tag').find((item) => item.text() === label)!
      await tag.get('.el-tag__close').trigger('click')
      await flushPromises()
    }
    await removeTag('文字：2615')
    expect(getMarkedText(row)).toEqual(['154E'])
    expect(row.get('.history-serial-text').text()).toBe('4226154E×4')
    await removeTag('8 位文字：154e')
    expect(getMarkedText(row)).toEqual([])
    expect(row.get('.history-serial-text').text()).toBe('4226152E×4')
  })

  it('不限位数搜索标出型号和 8 位编号，限定 3 位后详情只标出对应的生效文字', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await submitTextQuery(wrapper, '15')
    const row = wrapper.get('tbody tr')
    expect(getMarkedText(row.get('.history-record-model'))).toEqual(['15', '15'])
    expect(getMarkedText(row.get('.history-record-serial'))).toEqual(['15'])
    await openRecord(wrapper)
    expect(wrapper.findAll('.history-codes-left .history-slot-line').map(getMarkedText)).toEqual([
      ['15', '15'],
      ['15'],
      ['15'],
    ])
    expect(wrapper.find('.history-slot-key mark').exists()).toBe(false)
    await wrapper.get('.history-footer-close').trigger('click')

    // 将同一词限制到 3 位类别，列表型号与 8 位编号恢复普通文字，详情精确高亮 3 位。
    await updateFilter(wrapper, '[aria-label="完整行位数"]', '3')
    await submitTextQuery(wrapper, '15')
    expect(getMarkedText(row)).toEqual([])
    await openRecord(wrapper)
    expect(getMarkedText(wrapper.get('.history-original-result'))).toEqual(['15'])
    expect(wrapper.get('.history-read-code mark').text()).toBe('15')
  })

  it('不限位数搜索完整编号时，列表与详情同时高亮长文本中的编号', async () => {
    record.recognized_lines[0] = 'BATCH4226154E'
    const wrapper = mountPage()
    await flushPromises()
    await submitTextQuery(wrapper, '4226154e')
    const row = wrapper.get('tbody tr')
    expect(row.get('.history-serial-text').text()).toBe('4226154E×4')
    expect(getMarkedText(row)).toEqual(['4226154E', '4226154E'])
    await openRecord(wrapper)
    expect(getMarkedText(wrapper.get('.history-original-result'))).toEqual(['4226154E', '4226154E'])
  })

  it('纯文本摘要和详情按行高亮片段，并原样显示标签字符', async () => {
    record.recognized_lines = ['<b>Belt</b>', 'beLt', 'xxBELTxx']
    const wrapper = mountPage()
    await flushPromises()
    await submitTextQuery(wrapper, 'belt')

    // 列表高亮两条可见文字中各自的命中片段。
    const plain = wrapper.get('.history-ocr-plain')
    expect(plain.text()).toBe('<b>Belt</b>；beLt…')
    expect(getMarkedText(plain)).toEqual(['Belt', 'beLt'])
    expect(plain.find('b').exists()).toBe(false)

    // 详情显示所有原行，部分命中和标签字符都按普通文字渲染。
    await openRecord(wrapper)
    const detail = wrapper.get('.history-readonly-plain')
    expect(detail.findAll('.history-read-code').map(getMarkedText)).toEqual([
      ['Belt'],
      ['beLt'],
      ['BELT'],
    ])
    expect(detail.find('b').exists()).toBe(false)
  })

  it('待复核记录仅在实际文字中高亮，数量角标与复核区保持普通文字', async () => {
    record = {
      ...record,
      needs_review: true,
      recognized_lines: ['BATCH20261016G', ...serials.slice(0, 2)],
    }
    const wrapper = mountPage()
    await flushPromises()
    await submitTextQuery(wrapper, '2')
    const row = wrapper.get('tbody tr')
    expect(row.get('.history-model-text mark').text()).toBe('2')
    expect(row.get('.history-serial-count').text()).toBe('×2')
    expect(row.find('small mark').exists()).toBe(false)

    await openRecord(wrapper)
    expect(getReviewField(wrapper, '8位文字')).toBe(serials[0])
    expect(getMarkedText(wrapper.get('.history-review-card'))).toEqual([])
  })
})

describe('人工频率', () => {
  // 按提交内容更新模拟服务端的记录，后续详情和列表均从该记录读取。
  function enableFrequencyWrites() {
    const read = respond
    respond = (url, options) => {
      const reviewing = url.pathname === `${recordPath}/review`
      const editing = url.pathname === recordPath && options.method === 'PUT'
      if (!reviewing && !editing && url.pathname !== `${recordPath}/frequency`)
        return read(url, options)
      const body = JSON.parse(options.body as string)
      if ('reviewed_frequency_hz' in body) {
        const value =
          body.reviewed_frequency_hz === null ? null : Number(body.reviewed_frequency_hz)
        record = {
          ...record,
          final_frequency_hz: value,
          reviewed_frequency_hz: value,
          frequency_reviewed: true,
        }
      }
      if ('reviewed_items' in body) {
        const normalizedItems = body.reviewed_items.map(
          (item: { category: string; text: string }) => ({
            category: item.category === '>8' ? 'long' : item.category,
            text: item.text.toUpperCase(),
          }),
        )
        record = {
          ...record,
          reviewed_items: normalizedItems,
          reviewed_lines: normalizedItems.map((item: { text: string }) => item.text),
        }
      }
      if (reviewing) {
        record.reviewed_at = '2026-10-03T11:00:00Z'
      }
      if (editing) return success({ record })
      return success({ final_frequency_hz: record.final_frequency_hz, cleanup_pending: false })
    }
  }

  it.each([
    [133.125, '已读取'],
    [52.12, '已读取'],
    [133, '读取中'],
    [133, '读取失败'],
  ] as const)('原读数 %s、范围%s时可单独复核文字', async (original, rangeState) => {
    record = { ...record, final_frequency_hz: original, original_frequency_hz: original }
    const delayedRange = deferredResponse()
    const limits = { minimum_frequency_hz: '120', maximum_frequency_hz: '150' }
    const read = respond
    respond = (url, options) =>
      url.pathname.endsWith('/frequency-range') ? delayedRange.promise : read(url, options)
    enableFrequencyWrites()
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)

    // 模拟收窄后的范围、尚未完成的读取或读取失败。
    if (rangeState === '已读取') delayedRange.resolve(success(limits))
    if (rangeState === '读取失败') {
      delayedRange.resolve(
        new Response(JSON.stringify({ success: false, message: '配置读取失败' }), { status: 400 }),
      )
    }
    await flushPromises()
    await setReviewField(wrapper, '3位文字', 'XYZ')
    expect(wrapper.find('#history-frequency-error').exists()).toBe(false)
    await getButton(wrapper, '完成复核').trigger('click')
    expect(wrapper.get('.review-confirm-frequency').text()).toContain(`${original} Hz`)
    await confirmReview(wrapper)
    await flushPromises()

    // 只提交文字和留存清单，保留原始采集读数。
    const request = requests.find(({ options }) => options.method === 'POST')!
    const payload = JSON.parse(request.options.body as string)
    expect(payload).not.toHaveProperty('reviewed_frequency_hz')
    expect(payload.reviewed_items).toContainEqual({ category: '3', text: 'XYZ' })
    expect(payload.selected_image_ids).toEqual(['evidence-1'])
    expect(getMetric(wrapper, '最终频率').text()).toBe(`${original} Hz`)
    if (rangeState === '读取中') delayedRange.resolve(success(limits))
  })

  it.each([true, false])(
    '范围读取中和失败时区分输入错误、清空及重试，待复核为 %s',
    async (pending) => {
      record = {
        ...record,
        needs_review: pending,
        final_frequency_hz: 133,
        original_frequency_hz: 133,
      }
      const delayedRange = deferredResponse()
      const read = respond
      let attempts = 0
      respond = (url, options) => {
        if (url.pathname.endsWith('/frequency-range') && ++attempts === 1)
          return delayedRange.promise
        return read(url, options)
      }
      enableFrequencyWrites()
      const wrapper = mountPage()
      await flushPromises()
      await openRecord(wrapper)
      if (!pending) await getButton(wrapper, '编辑').trigger('click')

      // 加载提示使用普通状态，非空修订等待读数范围。
      const editor = wrapper.get('.history-frequency-editor')
      expect(editor.get('[role="status"]').text()).toContain('正在读取有效频率范围')
      expect(editor.find('[role="alert"]').exists()).toBe(false)
      expect(editor.get('input').attributes('aria-invalid')).not.toBe('true')
      const save = getButton(wrapper, pending ? '完成复核' : '保存修改')
      await setReviewField(wrapper, '人工复核频率', '140.125')
      expect(editor.get('#history-frequency-error').text()).toContain('2 位小数')
      await setReviewField(wrapper, '人工复核频率', '140.25')
      await save.trigger('click')
      expect(wrapper.find('[aria-label="确认完成复核？"]').exists()).toBe(false)
      expect(editor.find('#history-frequency-error').exists()).toBe(false)

      // 失败时显示原因，留空仍可进入对应的二次确认。
      delayedRange.resolve(
        new Response(JSON.stringify({ success: false, message: '配置文件无法读取' }), {
          status: 400,
        }),
      )
      await flushPromises()
      await setReviewField(wrapper, '人工复核频率', '')
      expect(editor.get('[role="alert"]').text()).toContain('配置文件无法读取')
      await save.trigger('click')
      const confirmation = wrapper.get(
        pending ? '[aria-label="确认完成复核？"]' : '[aria-label="确认清空频率？"]',
      )
      await getButton(confirmation, '取消').trigger('click')

      // 范围缺失时阻止非空修订，重试成功后才接受保存。
      await setReviewField(wrapper, '人工复核频率', '140.25')
      await save.trigger('click')
      expect(wrapper.find('[aria-label="确认完成复核？"]').exists()).toBe(false)
      expect(requests.some(({ options }) => ['PUT', 'POST'].includes(options.method ?? ''))).toBe(
        false,
      )
      await getButton(editor, '重新读取频率范围').trigger('click')
      await flushPromises()
      expect(editor.find('[role="alert"]').exists()).toBe(false)
      await save.trigger('click')
      if (pending) await confirmReview(wrapper)
      await flushPromises()
      expect(getMetric(wrapper, '最终频率').text()).toBe('140.25 Hz')
    },
  )

  it.each([
    [null, '133.25'],
    [133, '144.5'],
    [133, '133'],
    [133, ''],
    [null, ''],
  ] as const)('待复核原值 %s，确认后保存 %s 并刷新两处读数', async (original, input) => {
    record = {
      ...record,
      original_frequency_hz: original,
      final_frequency_hz: original,
      review_reason: '缺少频率',
    }
    enableFrequencyWrites()
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get(`[aria-label="查看周期 ${record.cycle_id}"]`).trigger('click')
    await flushPromises()

    // 预填原值，所有待复核周期都须手工勾选皮带图。
    expect(getReviewField(wrapper, '人工复核频率')).toBe(String(original ?? ''))
    if (input === String(original)) await setReviewField(wrapper, '人工复核频率', '140')
    await setReviewField(wrapper, '人工复核频率', input)
    expect(getButton(wrapper, '完成复核').attributes('disabled')).toBeDefined()
    await wrapper.get('.evidence-select-checkbox input').setValue(true)
    await getButton(wrapper, '完成复核').trigger('click')
    const confirmation = wrapper.get('[aria-label="确认完成复核？"]')
    expect(confirmation.get('.review-confirm-frequency').text()).toContain(
      input ? `${input} Hz` : '频率为空',
    )
    expect(confirmation.text().includes('最终频率将留空')).toBe(input === '')
    expect(confirmation.text()).toContain('保留图片1张')

    // 取消保留草稿和选择，只有再次确认才写入。
    await getButton(confirmation, '取消').trigger('click')
    expect(requests.some(({ options }) => options.method === 'POST')).toBe(false)
    expect(getReviewField(wrapper, '人工复核频率')).toBe(input)
    await getButton(wrapper, '完成复核').trigger('click')
    await confirmReview(wrapper)
    await flushPromises()
    const submitted = requests.filter(({ options }) => options.method === 'POST')
    expect(submitted).toHaveLength(1)
    expect(JSON.parse(submitted[0]!.options.body as string)).toEqual({
      reviewed_frequency_hz: input || null,
      selected_image_ids: ['evidence-1'],
    })

    // 详情、历史行和再次打开的详情展示同一个结果。
    const displayed = input ? `${input} Hz` : '—'
    expect(wrapper.get('.history-detail-status').text()).toBe('已复核')
    expect(getMetric(wrapper, '最终频率').text()).toBe(displayed)
    expect(wrapper.get('tbody .history-frequency').text()).toBe(displayed)
    if (original !== record.final_frequency_hz) {
      expect(wrapper.get('.history-original-frequency').text()).toContain(
        original === null ? '原缺失' : '133 Hz',
      )
    }
    await wrapper.get('.history-footer-close').trigger('click')
    await openRecord(wrapper)
    expect(getMetric(wrapper, '最终频率').text()).toBe(displayed)
  })

  it.each(['正常', '已复核'])(
    '%s记录通过统一编辑多次改频率及清空，保持文字、状态和证据',
    async (status) => {
      const reviewed = status === '已复核'
      record = {
        ...record,
        original_frequency_hz: 133,
        final_frequency_hz: 133,
        needs_review: reviewed,
        reviewed_at: reviewed ? '2026-10-03T10:30:00Z' : null,
        reviewed_lines: reviewed ? ['FINAL'] : null,
      }
      enableFrequencyWrites()
      const wrapper = mountPage()
      await flushPromises()
      await openRecord(wrapper)
      const text = wrapper.get('.history-codes-section').text()
      const writes = () => requests.filter(({ options }) => options.method === 'PUT')
      const edit = async (input: string) => {
        await getButton(wrapper, '编辑').trigger('click')
        await flushPromises()
        await setReviewField(wrapper, '人工复核频率', input)
        await getButton(wrapper, '保存修改').trigger('click')
        await flushPromises()
      }

      // 两次非空保存直接生效。
      await edit('133.25')
      await edit('125')
      expect(writes()).toHaveLength(2)
      expect(getMetric(wrapper, '最终频率').text()).toBe('125 Hz')
      expect(wrapper.get('.history-original-frequency').text()).toContain('133 Hz')

      // 清空必须二次确认，取消保持编辑态与草稿。
      await edit('')
      const confirmation = wrapper.get('[aria-label="确认清空频率？"]')
      expect(confirmation.text()).toContain('最终频率将为空')
      expect(writes()).toHaveLength(2)
      await getButton(confirmation, '取消').trigger('click')
      expect(getReviewField(wrapper, '人工复核频率')).toBe('')
      await getButton(wrapper, '保存修改').trigger('click')
      await getButton(wrapper, '确认保存').trigger('click')
      await flushPromises()

      // 每次请求仅提交改动的频率，不改动文字且不重新加载证据目录。
      expect(writes().map(({ options }) => JSON.parse(options.body as string))).toEqual([
        { reviewed_frequency_hz: '133.25' },
        { reviewed_frequency_hz: '125' },
        { reviewed_frequency_hz: null },
      ])
      expect(requests.filter(({ url }) => url.pathname.endsWith('/evidence'))).toHaveLength(1)
      expect(requests.some(({ options }) => options.method === 'POST')).toBe(false)
      expect(wrapper.get('.history-detail-status').text()).toBe(status)
      expect(wrapper.get('.history-codes-section').text()).toBe(text)
      expect(getMetric(wrapper, '最终频率').text()).toBe('—')
      expect(wrapper.get('tbody .history-frequency').text()).toBe('—')
      expect(wrapper.get('.history-original-frequency').text()).toContain('133 Hz')

      // 再次打开后可补填，改回原始值时收起对照。
      await wrapper.get('.history-footer-close').trigger('click')
      await openRecord(wrapper)
      expect(getMetric(wrapper, '最终频率').text()).toBe('—')
      await edit('133')
      expect(getMetric(wrapper, '最终频率').text()).toBe('133 Hz')
      expect(wrapper.find('.history-original-frequency').exists()).toBe(false)
    },
  )

  it.each(['正常', '已复核'])(
    '%s记录保存改字后按新编号重选与高亮，保留原值对照',
    async (status) => {
      record = {
        ...record,
        needs_review: status === '已复核',
        reviewed_at: status === '已复核' ? '2026-10-03T10:30:00Z' : null,
        recognized_lines: ['BATCH154EXYZ', '4226152E', '4226154E'],
      }
      enableFrequencyWrites()
      const wrapper = mountPage()
      await flushPromises()
      await submitTextQuery(wrapper, '154e')
      expect(wrapper.get('.history-serial-text').text()).toBe('4226154E×2')
      await openRecord(wrapper)

      // 把命中从第二条移到第一条，编辑输入区只显示草稿。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '8位文字', '7722154E', 0)
      await setReviewField(wrapper, '8位文字', '4226150E', 1)
      expect(getMarkedText(wrapper.get('.history-review-card'))).toEqual([])
      await getButton(wrapper, '保存修改').trigger('click')
      await flushPromises()

      // 保存后列表与详情显示新命中，灰色原值保留完整文字。
      expect(wrapper.get('.history-serial-text').text()).toBe('7722154E×2')
      expect(getMarkedText(wrapper.get('.history-serial-text'))).toEqual(['154E'])
      const grid = wrapper.get('.history-read-serial-grid')
      expect(grid.get('.is-changed mark').text()).toBe('154E')
      expect(grid.findAll('.history-inline-old').map((item) => item.text())).toEqual([
        '4226152E',
        '4226154E',
      ])
      expect(grid.find('.history-inline-old mark').exists()).toBe(false)

      // 清空全部编号后，长槽仍命中，原编号只作对照。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '8位文字', '', 0)
      await setReviewField(wrapper, '8位文字', '', 1)
      await getButton(wrapper, '保存修改').trigger('click')
      await flushPromises()
      expect(wrapper.find('.history-serial-text').exists()).toBe(false)
      expect(wrapper.get('tbody .history-record-serial').text()).toBe('--')
      const cleared = wrapper.get('.history-codes-right')
      expect(cleared.findAll('.history-inline-old').map((item) => item.text())).toEqual([
        '4226152E',
        '4226154E',
      ])
      expect(getMarkedText(cleared)).toEqual([])
    },
  )

  it.each(['正常', '已复核'])(
    '%s记录统一编辑文字与频率，并支持全清空文字二次确认',
    async (status) => {
      const reviewed = status === '已复核'
      record = {
        ...record,
        needs_review: reviewed,
        reviewed_at: reviewed ? '2026-10-03T10:30:00Z' : null,
        reviewed_lines: null,
        original_frequency_hz: 52.125,
        final_frequency_hz: 52.125,
      }
      enableFrequencyWrites()
      const wrapper = mountPage()
      await flushPromises()
      await openRecord(wrapper)
      const writes = () => requests.filter(({ options }) => options.method === 'PUT')

      // 仅修改文字时，原 3 位小数频率 52.125 不阻断提交且不被发往后端。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '3位文字', '999')
      await getButton(wrapper, '保存修改').trigger('click')
      await flushPromises()
      expect(writes()).toHaveLength(1)
      expect(JSON.parse(writes()[0]!.options.body as string)).toEqual({
        reviewed_items: [
          { category: '>8', text: 'BATCH20261016G' },
          { category: '8', text: '1234567A' },
          { category: '3', text: '999' },
          { category: '2', text: '45' },
        ],
      })
      expect(wrapper.get('.history-detail-status').text()).toBe(status)
      expect(getMetric(wrapper, '最终频率').text()).toBe('52.125 Hz')
      expect(wrapper.get('.history-final-result').text()).toContain('999')
      expect(wrapper.get('.history-final-result .history-inline-old').text()).toBe('003')
      expect(wrapper.get('tbody .history-model-cell').attributes('title')).toContain('999')

      // 进入编辑后取消丢弃草稿；不作改动点保存不发请求。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '2位文字', '88')
      await getButton(wrapper, '取消').trigger('click')
      expect(wrapper.get('.history-final-result').text()).toContain('45')
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await getButton(wrapper, '保存修改').trigger('click')
      expect(writes()).toHaveLength(1)

      // 全部文字与频率同时清空时弹出合并提醒，确认后保存并保留原 OCR 与原频率对照。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '>8位文字', '')
      await setReviewField(wrapper, '8位文字', '')
      await setReviewField(wrapper, '3位文字', '')
      await setReviewField(wrapper, '2位文字', '')
      await setReviewField(wrapper, '人工复核频率', '')
      await getButton(wrapper, '保存修改').trigger('click')
      const confirmDialog = wrapper.get('[aria-label="确认保存留空内容？"]')
      expect(confirmDialog.text()).toContain('无法通过文字搜索此记录')
      expect(confirmDialog.text()).toContain('最终频率将为空')
      await getButton(confirmDialog, '确认保存').trigger('click')
      await flushPromises()
      expect(writes()).toHaveLength(2)
      expect(JSON.parse(writes()[1]!.options.body as string)).toEqual({
        reviewed_items: [],
        reviewed_frequency_hz: null,
      })
      expect(wrapper.get('.history-detail-status').text()).toBe(status)
      expect(wrapper.get('tbody .history-record-model').text()).toBe('--')
      expect(wrapper.get('tbody .history-record-serial').text()).toBe('--')
      expect(wrapper.get('.history-final-result .history-read-main').text()).toBe('—')
      expect(
        wrapper.findAll('.history-final-result .history-inline-old').map((item) => item.text()),
      ).toEqual(['BATCH20261016G', '003', '45', '1234567A'])
      expect(wrapper.get('.history-original-frequency').text()).toContain('52.125 Hz')

      // 已有字段本来为空时，不作改动直接退出，单改另一项不触发无关留空弹窗。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await getButton(wrapper, '保存修改').trigger('click')
      expect(wrapper.find('[aria-label="确认保存留空内容？"]').exists()).toBe(false)
      expect(wrapper.find('.history-review-card').exists()).toBe(false)
      expect(writes()).toHaveLength(2)

      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '3位文字', '777')
      await getButton(wrapper, '保存修改').trigger('click')
      await flushPromises()
      expect(wrapper.find('[aria-label="确认清空频率？"]').exists()).toBe(false)
      expect(writes()).toHaveLength(3)
      expect(JSON.parse(writes()[2]!.options.body as string)).toEqual({
        reviewed_items: [{ category: '3', text: '777' }],
      })

      // 单独清空文字时弹出独立确认，取消保留编辑态，再确认后只提交文字清空。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '3位文字', '')
      await getButton(wrapper, '保存修改').trigger('click')
      const emptyTextDialog = wrapper.get('[aria-label="确认清空全部文字？"]')
      expect(emptyTextDialog.text()).toContain('无法通过文字搜索此记录')
      expect(emptyTextDialog.text()).not.toContain('最终频率将为空')
      await getButton(emptyTextDialog, '取消').trigger('click')
      expect(wrapper.find('.history-review-card').exists()).toBe(true)
      await getButton(wrapper, '保存修改').trigger('click')
      await getButton(wrapper.get('[aria-label="确认清空全部文字？"]'), '确认保存').trigger('click')
      await flushPromises()
      expect(writes()).toHaveLength(4)
      expect(JSON.parse(writes()[3]!.options.body as string)).toEqual({ reviewed_items: [] })

      // 文字本就为空时单改频率不触发文字留空确认。
      await getButton(wrapper, '编辑').trigger('click')
      await flushPromises()
      await setReviewField(wrapper, '人工复核频率', '135.5')
      await getButton(wrapper, '保存修改').trigger('click')
      await flushPromises()
      expect(wrapper.find('[aria-label="确认清空全部文字？"]').exists()).toBe(false)
      expect(writes()).toHaveLength(5)
      expect(JSON.parse(writes()[4]!.options.body as string)).toEqual({
        reviewed_frequency_hz: '135.5',
      })
    },
  )

  it('待复核清空全部文字时在二次确认弹窗提示无法按文字搜索', async () => {
    enableFrequencyWrites()
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '>8位文字', '')
    await setReviewField(wrapper, '8位文字', '')
    await setReviewField(wrapper, '3位文字', '')
    await setReviewField(wrapper, '2位文字', '')
    await getButton(wrapper, '完成复核').trigger('click')
    const confirmation = wrapper.get('[aria-label="确认完成复核？"]')
    expect(confirmation.text()).toContain('无法通过文字搜索此记录')
  })

  it.each([true, false])('按当前范围和原文精度阻止非法输入，待复核为 %s', async (pending) => {
    record = { ...record, needs_review: pending }
    const read = respond
    respond = (url, options) =>
      url.pathname.endsWith('/frequency-range')
        ? success({ minimum_frequency_hz: '120.29', maximum_frequency_hz: '150.25' })
        : read(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    if (!pending) await getButton(wrapper, '编辑').trigger('click')
    await flushPromises()

    // 非空输入必须完全符合十进制格式和闭区间。
    for (const value of [
      ' 133',
      '133 ',
      ' ',
      '12a',
      '+133',
      '1e2',
      '133.125',
      '133.250',
      '120.28',
      '150.26',
    ]) {
      await setReviewField(wrapper, '人工复核频率', value)
      await getButton(wrapper, pending ? '完成复核' : '保存修改').trigger('click')
      expect(wrapper.get('#history-frequency-error').text()).toContain('频率')
      expect(wrapper.find('[aria-label="确认完成复核？"]').exists()).toBe(false)
    }
    expect(requests.some(({ options }) => ['POST', 'PUT'].includes(options.method ?? ''))).toBe(
      false,
    )
    for (const value of ['120.29', '150.25', '130', '133.2', '']) {
      await setReviewField(wrapper, '人工复核频率', value)
      expect(wrapper.find('#history-frequency-error').exists()).toBe(false)
    }
  })

  it('切换待复核周期时恢复各自的文字和频率草稿', async () => {
    const other = {
      ...record,
      cycle_id: 'other',
      original_frequency_hz: null,
      final_frequency_hz: null,
    }
    const read = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') return recordPage([record, other])
      if (url.pathname === '/api/v1/records/other') return success({ record: other })
      return read(url, options)
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '人工复核频率', '141.5')
    await setReviewField(wrapper, '3位文字', 'XYZ')
    await wrapper.get('[aria-label="下一条记录"]').trigger('click')
    await flushPromises()
    expect(getReviewField(wrapper, '人工复核频率')).toBe('')
    await setReviewField(wrapper, '人工复核频率', '128')
    await wrapper.get('[aria-label="上一条记录"]').trigger('click')
    await flushPromises()
    expect(getReviewField(wrapper, '人工复核频率')).toBe('141.5')
    expect(getReviewField(wrapper, '3位文字')).toBe('XYZ')
  })

  it('频率输入和清空确认期间保留键盘操作', async () => {
    record = { ...record, needs_review: false }
    const read = respond
    respond = (url, options) =>
      url.pathname.endsWith('/evidence')
        ? success({
            images: [
              {
                image_id: 'belt',
                filename: 'belt.jpg',
                url: '/belt',
                thumbnail_url: '/belt-thumb',
              },
            ],
            state: 'available',
            count: 1,
            page: 1,
            page_size: 24,
            total_pages: 1,
          })
        : read(url, options)
    const wrapper = mountPage(false)
    await flushPromises()
    await openRecord(wrapper)
    const body = new DOMWrapper(document.body)
    await getButton(body, '编辑').trigger('click')
    await flushPromises()

    // 即使快捷键事件送到窗口，聚焦中的输入框仍保留翻图前的状态。
    const input = body.get<HTMLInputElement>('input[aria-label="人工复核频率"]')
    input.element.focus()
    await flushPromises()
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'r' }))
    await flushPromises()
    expect(body.get('[aria-label="翻转 180 度"]').attributes('aria-pressed')).toBe('false')
    await input.setValue('')
    input.element.blur()
    await getButton(body, '保存修改').trigger('click')
    await flushPromises()
    const confirmation = body.get('[role="dialog"][aria-label="确认清空频率？"]')
    await confirmation.trigger('keydown', { key: 'r' })
    expect(body.get('[aria-label="翻转 180 度"]').attributes('aria-pressed')).toBe('false')

    // 取消确认后，证据查看器重新响应快捷键。
    await getButton(confirmation, '取消').trigger('click')
    await flushPromises()
    await body.get('.evidence-detail-viewer').trigger('keydown', { key: 'r' })
    expect(body.get('[aria-label="翻转 180 度"]').attributes('aria-pressed')).toBe('true')
  })
})

describe('历史页模型预审', () => {
  const suggestion = {
    revision: 'preview-first',
    items: [{ category: 'long' as const, text: 'MOCK00001' }],
    retained_filenames: ['frame-7.jpg'],
    model_id: 'mock',
  }
  const snapshot: Snapshot = {
    status: 'stopped',
    running: false,
    failure: '',
    failure_summary: '',
    cleanup_failed: false,
    started_at: null,
    sequence: 1,
    machines: [],
    cycles: [],
    model_review_revision: 1,
  }

  it('只勾当前页未结案记录，换页或切换预审筛选时清空', async () => {
    const defaultRespond = respond
    const normal = { ...record, cycle_id: 'normal-record', needs_review: false }
    const reviewed = { ...record, cycle_id: 'reviewed-record', reviewed_at: record.finish_time }
    respond = (url, options) => {
      if (url.pathname !== '/api/v1/records') return defaultRespond(url, options)
      const page = Number(url.searchParams.get('page') ?? '1')
      return success({
        records:
          page === 1 ? [record, normal, reviewed] : [{ ...record, cycle_id: 'another-page' }],
        page,
        page_size: 20,
        total: 22,
        total_pages: 2,
        unavailable_months: [],
      })
    }
    const wrapper = mountPage()
    await flushPromises()
    expect(
      wrapper.get('[aria-label="勾选周期 normal-record"] input').attributes('disabled'),
    ).toBeDefined()
    expect(
      wrapper.get('[aria-label="勾选周期 reviewed-record"] input').attributes('disabled'),
    ).toBeDefined()
    await wrapper.get('[aria-label="全选当前页待复核记录"] input').setValue(true)
    expect(wrapper.get('.model-review-toolbar').text()).toContain('已选 1 条')
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    expect(getButton(wrapper, '大模型复核').attributes('disabled')).toBeDefined()
    await wrapper.get('[aria-label="勾选周期 another-page"] input').setValue(true)
    await getButton(wrapper, '模型已预审').trigger('click')
    await flushPromises()
    expect(
      requests
        .filter(({ url }) => url.pathname === '/api/v1/records')
        .at(-1)
        ?.url.searchParams.get('review_status'),
    ).toBe('model_reviewed')
    expect(getButton(wrapper, '转为已复核').attributes('disabled')).toBeDefined()
  })

  it('仅缺频项可手动发起，并用后端任务快照刷新记录', async () => {
    record = { ...record, review_reason: '缺少频率' }
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/model-review/start'
        ? success({
            ...snapshot,
            model_review_settings: { auto_enabled: true, start_time: '22:00', end_time: '06:00' },
          })
        : defaultRespond(url, options)
    const wrapper = mountPage()
    await flushPromises()
    await wrapper.get('[aria-label="全选当前页待复核记录"] input').setValue(true)
    await getButton(wrapper, '大模型复核').trigger('click')
    await flushPromises()
    const command = requests.find(({ url }) => url.pathname === '/api/v1/model-review/start')!
    expect(JSON.parse(String(command.options.body))).toEqual({ cycle_ids: [record.cycle_id] })
    expect(wrapper.get('.model-review-schedule').text()).toContain('开启 · 22:00–06:00')
  })

  it('按相同版本预勾推荐图，冻结留图缩略图并直接提交未改动的预填', async () => {
    record = { ...record, model_review_suggestion: suggestion }
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname.endsWith('/evidence')) {
        const images = ['7', '1'].map((id) => ({
          image_id: `image-${id}`,
          filename: `frame-${id}.jpg`,
          url: `/frame-${id}`,
          thumbnail_url: `/thumb-${id}`,
        }))
        return success({
          images,
          count: 8,
          page: 1,
          page_size: 6,
          total_pages: 2,
          state: 'available',
          suggestion_revision: suggestion.revision,
          recommended_image_ids: ['image-7'],
          frequency_image: null,
        })
      }
      if (url.pathname.endsWith('/review')) {
        record = {
          ...record,
          reviewed_at: record.finish_time,
          reviewed_lines: ['MOCK00001'],
          model_review_suggestion: null,
        }
        return success({ retained_count: 1, deleted_count: 7, cleanup_pending: false })
      }
      if (
        url.pathname.includes('/images/') ||
        url.pathname.startsWith('/api/v1/thumb-') ||
        url.pathname.startsWith('/api/v1/frame-')
      ) {
        return new Response(new Blob(['image'], { type: 'image/jpeg' }))
      }
      return defaultRespond(url, options)
    }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('tbody .history-record-model').text()).toBe('MOCK00001')
    expect(wrapper.get('tbody .history-record-serial').text()).toBe('--')
    expect(wrapper.get('tbody .history-model-cell').attributes('title')).toContain('模型预审')
    expect(wrapper.get('tbody .history-model-cell').attributes('title')).not.toContain('模拟预审')
    expect(wrapper.get('tbody .history-model-cell').attributes('title')).toContain('BATCH20261016G')
    expect(wrapper.get('tbody .history-status').text()).toBe('模型已预审')
    await wrapper.get(`[aria-label="查看周期 ${record.cycle_id}"]`).trigger('click')
    await flushPromises()
    const reviewCard = wrapper.get('.history-review-card.is-model-suggested')
    expect(reviewCard.get('.history-card-title').text()).toBe('模型预审结果')
    expect(reviewCard.text()).not.toContain('模拟预审')
    expect(getReviewField(wrapper, '>8位文字')).toBe('MOCK00001')
    expect(reviewCard.get('[aria-label="原 OCR 对照"]').text()).toContain('BATCH20261016G')
    expect(
      wrapper.findAll('.evidence-select-checkbox input').map(({ element }) =>
        (element as HTMLInputElement).checked,
      ),
    ).toEqual([true, false])
    expect(wrapper.findAll('.evidence-select-checkbox')[0]?.attributes('aria-label')).toContain('frame-7.jpg')
    expect(
      requests
        .find(({ url }) => url.pathname.endsWith('/evidence'))
        ?.url.searchParams.get('suggestion_revision'),
    ).toBe(suggestion.revision)

    await getButton(wrapper, '完成复核').trigger('click')
    await flushPromises()
    const confirmation = wrapper.get('[aria-label="确认完成复核？"]')
    expect(confirmation.text()).toContain('删除图片7张')
    expect(confirmation.text()).not.toContain('模拟预审')
    expect(
      requests.some(
        ({ url }) => url.pathname.endsWith('/images/image-7') && url.search === '?thumbnail=true',
      ),
    ).toBe(true)
    await getButton(confirmation, '取消').trigger('click')
    expect(requests.some(({ url }) => url.pathname.endsWith('/review'))).toBe(false)
    await getButton(wrapper, '完成复核').trigger('click')
    await confirmReview(wrapper)
    await flushPromises()
    expect(
      JSON.parse(
        String(requests.find(({ url }) => url.pathname.endsWith('/review'))!.options.body),
      ),
    ).toEqual({
      reviewed_items: [{ category: '>8', text: 'MOCK00001' }],
      selected_image_ids: ['image-7'],
    })
  })

  it('收到后台换版时保留已编辑的草稿', async () => {
    record = { ...record, model_review_suggestion: suggestion }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '>8位文字', 'HUMAN00001')
    record = {
      ...record,
      model_review_suggestion: {
        ...suggestion,
        revision: 'preview-next',
        items: [{ category: 'long', text: 'MOCK00002' }],
      },
    }
    runtime.value = snapshot
    await flushPromises()
    expect(getReviewField(wrapper, '>8位文字')).toBe('HUMAN00001')
    expect(wrapper.get('tbody .history-record-model').text()).toBe('MOCK00002')
  })

  it('模型已预审行平时单行展示建议，搜索命中原 OCR 时显示高亮提示且主列不高亮', async () => {
    record = {
      ...record,
      model_review_suggestion: {
        ...suggestion,
        items: [
          { category: 'long', text: 'ACCEPTSEVENTH' },
          { category: '8', text: '7000007B' },
        ],
      },
    }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('tbody .history-record-model').text()).toBe('ACCEPTSEVENTH')
    expect(wrapper.get('tbody .history-record-serial').text()).toBe('7000007B')
    expect(wrapper.find('tbody .history-original-hit').exists()).toBe(false)

    await submitTextQuery(wrapper, '2026')
    expect(wrapper.get('tbody .history-model-cell').find('mark').exists()).toBe(false)
    expect(wrapper.get('tbody .history-original-hit mark').text()).toBe('2026')
  })

  it('批量确认只提交预览版本，汇报混选跳过、换版、失败与待清理', async () => {
    record = { ...record, model_review_suggestion: suggestion }
    const entries = [record.cycle_id, 'stale', 'missing-image'].map((cycle_id) => ({
      cycle_id,
      revision: suggestion.revision,
    }))
    const defaultRespond = respond
    respond = (url, options) => {
      if (url.pathname === '/api/v1/records') {
        return recordPage([
          record,
          ...entries.slice(1).map(({ cycle_id }) => ({ ...record, cycle_id })),
          {
            ...record,
            cycle_id: 'no-suggestion',
            model_review_suggestion: null,
            model_review_error: '无可用皮带图',
          },
        ])
      }
      if (url.pathname.endsWith('/confirmation-preview'))
        return success({
          entries,
          skipped: [{ cycle_id: 'no-suggestion', reason: '没有成功的预审建议' }],
          retained_count: 3,
          delete_count: 9,
          missing_eight_count: 2,
          missing_frequency_count: 1,
        })
      if (url.pathname === '/api/v1/model-review/confirm')
        return success({
          entries: [
            {
              cycle_id: record.cycle_id,
              status: 'succeeded',
              deleted_count: 2,
              cleanup_pending: true,
              cleanup_failed_count: 1,
            },
            { cycle_id: 'stale', status: 'skipped', reason: '预审建议已变化' },
            { cycle_id: 'missing-image', status: 'failed', reason: '推荐图片不可读取' },
          ],
        })
      return defaultRespond(url, options)
    }
    const wrapper = mountPage()
    await flushPromises()
    const failedTag = wrapper.findAll('tbody .history-status .el-tag').at(-1)!
    expect(failedTag.text()).toBe('待复核')
    await wrapper.get('[aria-label="全选当前页待复核记录"] input').setValue(true)
    await getButton(wrapper, '转为已复核').trigger('click')
    await flushPromises()
    const preview = wrapper.get('[aria-label="确认批量转为已复核？"]')
    expect(preview.text()).toContain('预计永久删除9张')
    expect(preview.text()).toContain('缺少实际 8 位文字 2 条')
    expect(preview.text()).toContain('频率将留空 1 条')
    expect(preview.text()).toContain('没有成功的预审建议')
    await getButton(preview, '取消').trigger('click')
    expect(requests.some(({ url }) => url.pathname === '/api/v1/model-review/confirm')).toBe(false)
    await getButton(wrapper, '转为已复核').trigger('click')
    await flushPromises()
    await getButton(wrapper, '确认批量结案').trigger('click')
    await flushPromises()
    expect(
      JSON.parse(
        String(
          requests.find(({ url }) => url.pathname === '/api/v1/model-review/confirm')!.options.body,
        ),
      ),
    ).toEqual({ entries })
    const result = wrapper.get('[aria-label="批量复核结果"]')
    expect(result.text()).toContain('成功 1 条，跳过 2 条，失败 1 条，实际删除 2 张')
    expect(result.text()).toContain('已结案，清理待重试 1 条')
    expect(result.text()).toContain('预审建议已变化')
    expect(result.text()).toContain('推荐图片不可读取')
  })
})

describe('人工复核位数输入', () => {
  /**
   * 读取某一位数标签下全部输入框的内容。
   * Args: wrapper: 已打开详情的页面；label: 位数标签。
   * Returns: string[] // 按输入框顺序排列的文字
   */
  function getReviewFields(wrapper: VueWrapper, label: string) {
    return wrapper
      .findAll(`input[aria-label="${label}"]`)
      .map((input) => (input.element as HTMLInputElement).value)
  }
  /** 点击完成复核并确认，返回服务端收到的人工文字。 */
  async function submitReview(wrapper: VueWrapper) {
    const defaultRespond = respond
    respond = (url) =>
      url.pathname.endsWith('/review')
        ? success({
            retained_count: 1,
            deleted_count: 0,
            cleanup_failed_count: 0,
            cleanup_pending: false,
          })
        : defaultRespond(url, {})
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await confirmReview(wrapper)
    await flushPromises()
    return JSON.parse(
      requests.filter((request) => request.url.pathname.endsWith('/review')).at(-1)!.options
        .body as string,
    )
      .reviewed_items?.map((item: { text: string }) => item.text)
      .join('\n') as string | undefined
  }

  it('OCR 文字填入输入框作参考，缺失类别不阻止提交', async () => {
    record = {
      ...record,
      recognized_lines: ['BATCHPROD20261016G', '2926215C', '2926216C', '2926217C', '003'],
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(getReviewField(wrapper, '>8位文字')).toBe('BATCHPROD20261016G')
    expect(getReviewFields(wrapper, '8位文字')).toEqual(['2926215C', '2926216C', '2926217C'])
    expect(getReviewField(wrapper, '3位文字')).toBe('003')
    expect(getReviewField(wrapper, '2位文字')).toBe('')
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    expect(await submitReview(wrapper)).toBeUndefined()
  })

  it('>8 位非空内容不足 9 字符时拒绝提交', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '>8位文字', 'SHORT')
    await setReviewField(wrapper, '3位文字', '0034')
    await setReviewField(wrapper, '2位文字', '4')
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('>8位文字需要超过 8 位')
    expect(getReviewField(wrapper, '3位文字')).toBe('003')
    expect(wrapper.text()).not.toContain('2位文字需要')
    expect(requests.filter((request) => request.url.pathname.endsWith('/review'))).toHaveLength(0)
    expect(wrapper.findAll('[role="dialog"]')).toHaveLength(1)
  })

  it('人工复核输入空格、符号或中文时立即标红提示并阻止提交', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '>8位文字', 'BATCH 2026')
    await setReviewField(wrapper, '8位文字', '4226152-')
    await setReviewField(wrapper, '2位文字', '字')
    await flushPromises()
    expect(wrapper.text()).toContain('>8位文字仅支持英文字母和数字')
    expect(wrapper.text()).toContain('8位文字仅支持英文字母和数字')
    expect(wrapper.text()).toContain('2位文字仅支持英文字母和数字')
    await wrapper.findAll('.history-review-actions button')[0]!.trigger('click')
    await flushPromises()
    expect(requests.filter((request) => request.url.pathname.endsWith('/review'))).toHaveLength(0)
    expect(wrapper.findAll('[role="dialog"]')).toHaveLength(1)
  })

  it('8 位新增空行在提交时忽略，填写后可再次提交', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.get('[aria-label="新增8位文字"]').trigger('click')
    expect(getReviewFields(wrapper, '8位文字')).toEqual(['1234567A', ''])
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    expect(await submitReview(wrapper)).toBeUndefined()

    await setReviewField(wrapper, '8位文字', '7654321B', 1)
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    expect(wrapper.text()).not.toContain('未填写')
    expect(await submitReview(wrapper)).toBe('BATCH20261016G\n1234567A\n7654321B\n003\n45')
  })

  it('新增的 8 位文字可以删除，只剩一条时不再显示删除入口', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.get('[aria-label="新增8位文字"]').trigger('click')
    expect(wrapper.findAll('[aria-label="删除该条8位文字"]')).toHaveLength(2)
    await wrapper.findAll('[aria-label="删除该条8位文字"]')[1]!.trigger('click')
    expect(getReviewFields(wrapper, '8位文字')).toEqual(['1234567A'])
    expect(wrapper.findAll('[aria-label="删除该条8位文字"]')).toHaveLength(0)
    expect(await submitReview(wrapper)).toBeUndefined()
  })

  it('补齐 OCR 缺失的 2 位文字后可以完成复核', async () => {
    record = { ...record, recognized_lines: ['BATCH20261016G', '1234567A', '003'] }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    await setReviewField(wrapper, '2位文字', '45')
    expect(wrapper.text()).not.toContain('2位文字还有1条未填写')
    expect(await submitReview(wrapper)).toBe('BATCH20261016G\n1234567A\n003\n45')
  })

  it('8、3、2 位输入框设置最大长度，>8 位没有上限', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    for (const length of [8, 3, 2]) {
      expect(wrapper.get(`input[aria-label="${length}位文字"]`).attributes('maxlength')).toBe(
        String(length),
      )
    }
    expect(wrapper.get('input[aria-label=">8位文字"]').attributes('maxlength')).toBeUndefined()
  })

  it.each([
    ['292621', '12', '0'],
    ['A2B3', 'Z3', 'A'],
    ['123', '12', '0'],
  ])('短字母数字按原输入区域提交：%s / %s / %s', async (eightText, threeText, twoText) => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, '8位文字', eightText)
    await setReviewField(wrapper, '3位文字', threeText)
    await setReviewField(wrapper, '2位文字', twoText)
    await submitReview(wrapper)
    expect(
      JSON.parse(
        requests.filter((request) => request.url.pathname.endsWith('/review')).at(-1)!.options
          .body as string,
      ),
    ).toEqual({
      reviewed_items: [
        { category: '>8', text: 'BATCH20261016G' },
        { category: '8', text: eightText },
        { category: '3', text: threeText },
        { category: '2', text: twoText },
      ],
      selected_image_ids: ['evidence-1'],
    })
  })

  it.each([
    ['8位文字', '123456789'],
    ['3位文字', '1234'],
    ['2位文字', '123'],
  ])('%s 输入或粘贴超长内容时截断至最大长度', async (label, text) => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, label, text)
    expect(getReviewField(wrapper, label)).toBe(text.slice(0, -1))
    expect(await submitReview(wrapper)).toContain(text.slice(0, -1))
  })

  it('8 位最多新增到 10 条，删除后可继续新增', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    for (let count = 1; count < 10; count += 1) {
      await wrapper.get('[aria-label="新增8位文字"]').trigger('click')
    }
    expect(getReviewFields(wrapper, '8位文字')).toHaveLength(10)
    expect(wrapper.find('[aria-label="新增8位文字"]').exists()).toBe(false)
    await wrapper.findAll('[aria-label="删除该条8位文字"]')[9]!.trigger('click')
    await wrapper.get('[aria-label="新增8位文字"]').trigger('click')
    expect(getReviewFields(wrapper, '8位文字')).toHaveLength(10)
    for (let index = 0; index < 10; index += 1) {
      await setReviewField(wrapper, '8位文字', String(index), index)
    }
    expect((await submitReview(wrapper))?.split('\n')).toHaveLength(13)
  })

  it.each(['>8位文字', '8位文字', '3位文字', '2位文字'])('%s 留空时忽略该项', async (label) => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, label, '')
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    expect((await submitReview(wrapper))?.split('\n')).toHaveLength(3)
    expect(wrapper.text()).not.toContain('未填写')
  })

  it('OCR 有三条 8 位文字，删除至一条仍可提交', async () => {
    record = {
      ...record,
      recognized_lines: ['BATCH20261016G', '1234567A', '1234567B', '1234567C', '003', '45'],
    }
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await wrapper.findAll('[aria-label="删除该条8位文字"]')[2]!.trigger('click')
    await wrapper.findAll('[aria-label="删除该条8位文字"]')[1]!.trigger('click')
    expect(await submitReview(wrapper)).toBe('BATCH20261016G\n1234567A\n003\n45')
  })

  it('全部留空时提交空结果，仍保留证据图片选择', async () => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    for (const label of ['>8位文字', '8位文字', '3位文字', '2位文字']) {
      await setReviewField(wrapper, label, '')
    }
    expect(await submitReview(wrapper)).toBe('')
    const request = requests.filter((request) => request.url.pathname.endsWith('/review')).at(-1)!
    expect(JSON.parse(request.options.body as string)).toEqual({
      reviewed_items: [],
      selected_image_ids: ['evidence-1'],
    })
  })
})
