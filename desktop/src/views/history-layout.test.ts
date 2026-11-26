import { getDescription } from '../testControls'
import { getReviewField, setReviewField } from '../testControls'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { configureApi } from '../lib/api'
import { formatDate } from '../lib/format'
import type { CycleRecord, EvidenceImage } from '../lib/types'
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
 * Args: records: 当前页的周期记录。
 * Returns: Response // 每页 20 条的单页响应，total 为传入记录数量
 */
function recordPage(records: CycleRecord[]) {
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

  it('展示序号及原有六列与结构化摘要，待复核行突出显示并仅在底部显示总数', async () => {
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
      'BATCH20261016G3位0032位451234567A',
      '52.125 Hz',
      '待复核',
      '去复核',
    ])
    expect(wrapper.get('tbody tr').classes()).toContain('history-row-pending')
    expect(wrapper.get('tbody .ocr-chip-main').text()).toBe('BATCH20261016G')
    expect(wrapper.get('tbody .history-record-summary [title]').attributes('title')).toBe(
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

  it('已复核摘要采用最终文字，保留空结果与缺失频率提示', async () => {
    record = {
      ...record,
      reviewed_at: '2026-10-03T11:00:00Z',
      reviewed_lines: ['FINAL\nLINE', 'SECOND'],
      final_frequency_hz: null,
    }
    const wrapper = mountPage()
    await flushPromises()
    expect(wrapper.get('tbody .history-record-summary').text()).toBe('FINAL LINE；SECOND')
    expect(wrapper.get('tbody .history-frequency').text()).toBe('—')
    record = { ...record, reviewed_lines: [] }
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('tbody .history-record-summary').text()).toBe('--')
  })

  it('待复核详情采用顶部暗房、通栏抬头、醒目警告条与左三右二复核矩阵', async () => {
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
    ).toEqual([
      'evidence-preview',
      'history-detail-summary',
      'history-alert-strip',
      'history-review-card',
      'history-detail-more-wrap',
    ])
    expect(body.findAll('.history-detail-metric')).toHaveLength(4)
    expect(getMetric(body, '机器编号').text()).toBe(record.machine_name)
    expect(getMetric(body, '完成时间').text()).toBe(formatDate(record.finish_time))
    expect(getMetric(body, '开始时间').text()).toBe(formatDate(record.start_time))
    expect(getMetric(body, '最终频率').text()).toBe('52.125 Hz')
    expect(body.find('.history-frequency-thumbnail').exists()).toBe(false)
    expect(body.get('.history-detail-duration').text()).toBe('5.0s')
    // 状态标签在仪器抬头条内，复核原因在通栏醒目警告条中独立强调。
    expect(dialog.get('.history-detail-status').text()).toBe('待复核')
    expect(body.get('.history-alert-strip').classes()).not.toContain('is-archived')
    expect(body.get('.history-detail-reason').text()).toBe(record.review_reason)
    // 正式识别文字按左三右二填入对应输入框，缺失项与改动项即时提供行内提示。
    expect(getReviewField(body, '>8位文字')).toBe('BATCH20261016G')
    expect(getReviewField(body, '8位文字')).toBe('1234567A')
    expect(getReviewField(body, '3位文字')).toBe('003')
    expect(getReviewField(body, '2位文字')).toBe('45')
    await setReviewField(wrapper, '2位文字', '')
    expect(body.findAll('.history-inline-warn-badge').map((badge) => badge.text())).toEqual(['缺失'])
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
    const thumbnail = body.get('.history-telemetry-right .history-frequency-thumbnail')

    // 缩略图请求复用鉴权，皮带数量和选择独立。
    expect(thumbnail.get('img').attributes('alt')).toBe('频率截图缩略图')
    expect(body.get('.history-detail-frequency').element.nextElementSibling).toBe(thumbnail.element)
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
    '已复核详情展示只读最终结果并禁止再次编辑：%s',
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
        expect(wrapper.get('.history-final-result .history-readonly-empty').text()).toBe('--')
      }
      expect(wrapper.get('.history-alert-strip').classes()).toContain('is-archived')
      expect(wrapper.get('.history-detail-reason').text()).toBe(record.review_reason)
      expect(wrapper.find('.history-review-card').exists()).toBe(false)
      expect(wrapper.find('.history-review-actions').exists()).toBe(false)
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
    const leftLines = wrapper.findAll('.history-final-result .history-codes-left .history-slot-line')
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
    const leftLines = wrapper.findAll('.history-final-result .history-codes-left .history-slot-line')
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

  it('正常记录只有原始结果，隐藏复核原因、最终结果和编辑操作', async () => {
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
    expect(wrapper.get('.history-original-result .history-codes-right .history-read-code').text()).toBe(
      '—',
    )
    expect(getMetric(wrapper, '最终频率').text()).toBe('—')
    expect(wrapper.find('.history-final-result').exists()).toBe(false)
    expect(wrapper.find('.history-alert-strip').exists()).toBe(false)
    expect(wrapper.find('.history-detail-reason').exists()).toBe(false)
    expect(wrapper.find('.history-review-card').exists()).toBe(false)
  })

  it('完成复核始终提交当前草稿，并在成功后切为只读', async () => {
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

  it('变更查询保留只读旧行和总数，空结果与失败均保留七列表头', async () => {
    const wrapper = mountPage()
    await flushPromises()
    const pending = deferredResponse()
    const defaultRespond = respond
    respond = (url, options) =>
      url.pathname === '/api/v1/records' ? pending.promise : defaultRespond(url, options)
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('FILTER1')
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
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('FILTER2')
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
    const abnormalSource = readFileSync(resolve(process.cwd(), 'src/views/AbnormalView.vue'), 'utf8')
    expect(rowHeightSource).toContain('const DEFAULT_MINIMUM_ROW_HEIGHT = 42')
    expect(rowHeightSource).toContain('Math.floor(availableHeight / minimumRowHeight)')
    expect(rowHeightSource).toContain('resolveAdjustedPage')
    expect(viewSource).toContain('ref="resultsContainer"')
    expect(viewSource).toContain('onPageSizeChange')
    expect(abnormalSource).toContain('onPageSizeChange')
    expect(styleSource).toMatch(/\.table-results \.results-body\s*\{[^}]*overflow: auto/)
    expect(styleSource).toMatch(/\.history-table \.el-table__header-wrapper,\s*\.abnormal-events-table \.el-table__header-wrapper\s*\{[^}]*position: sticky/)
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
    expect(source).toContain('<ElDescriptions')
    expect(source).toContain('<ElCollapse')
    expect(source).not.toMatch(/#[0-9a-fA-F]{6}\b/)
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
      .reviewed_items.map((item: { text: string }) => item.text)
      .join('\n') as string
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
    expect(await submitReview(wrapper)).toBe('BATCHPROD20261016G\n2926215C\n2926216C\n2926217C\n003')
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
    expect(await submitReview(wrapper)).toBe('BATCH20261016G\n1234567A\n003\n45')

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
    expect(await submitReview(wrapper)).toBe('BATCH20261016G\n1234567A\n003\n45')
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
    expect((await submitReview(wrapper)).split('\n')).toHaveLength(13)
  })

  it.each(['>8位文字', '8位文字', '3位文字', '2位文字'])('%s 留空时忽略该项', async (label) => {
    const wrapper = mountPage()
    await flushPromises()
    await openRecord(wrapper)
    await setReviewField(wrapper, label, '')
    expect(wrapper.findAll('.history-review-error')).toHaveLength(0)
    expect((await submitReview(wrapper)).split('\n')).toHaveLength(3)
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
