import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, nextTick } from 'vue'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { configureApi } from '../lib/api'
import type { Measurement, RecordPage } from '../lib/types'
import ImagesView from '../views/ImagesView.vue'
import RecordFilters from './RecordFilters.vue'
import PaginationBar from './PaginationBar.vue'
import imageSource from './AuthenticatedImage.vue?raw'
import cardSource from './EvidenceCard.vue?raw'
import viewerSource from './EvidenceViewer.vue?raw'

const wrappers: VueWrapper[] = []
const requests: { url: URL; options: RequestInit }[] = []
let respond: (url: URL) => Response | Promise<Response>
const FiltersHarness = defineComponent({
  name: 'RecordFilters',
  props: ['modelValue'],
  emits: ['update:modelValue', 'search', 'reset'],
  template: '<div />',
})
const CardHarness = defineComponent({
  props: ['record'],
  template: '<button class="evidence-card">{{ record.session_id }}</button>',
})
const DialogHarness = defineComponent({
  props: ['open'],
  template: '<section v-if="open"><slot /></section>',
})

/**
 * 构造保留真实分页字段的测量记录响应。
 * Args: sessionId: 当前记录的周期标识；page: 当前页码。
 * Returns: Response // 包含 success、data、message 的成功响应
 */
function recordsResponse(sessionId: string, page = 1) {
  const record: Measurement = {
    session_id: sessionId,
    machine_id: 'machine-1',
    machine_name: '一号机',
    finish_time: '2026-10-04T10:00:00Z',
    recognized_lines: [],
    final_frequency_hz: 50,
    evidence_directory: '/evidence',
    needs_review: false,
    reviewed_at: null,
    reviewed_lines: null,
  }
  const data: RecordPage = { records: [record], page, page_size: 12, total: 24, total_pages: 2 }
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}

/**
 * 挂载真实图片查询流程，仅替换卡片内部读取和筛选器显示。
 * Args: 无。
 * Returns: VueWrapper // 可操作查询及分页事件的页面包装器
 */
function mountImages() {
  const wrapper = mount(ImagesView, {
    global: {
      stubs: { RecordFilters: FiltersHarness, EvidenceCard: CardHarness, AppDialog: DialogHarness },
    },
  })
  wrappers.push(wrapper)
  return wrapper
}

beforeEach(() => {
  configureApi('http://127.0.0.1:8765', 'image-motion-token')
  requests.length = 0
  respond = () => recordsResponse('current-record')
  vi.stubGlobal(
    'fetch',
    vi.fn((input: string, options: RequestInit) => {
      const url = new URL(input)
      requests.push({ url, options })
      if (url.pathname.endsWith('/machines')) {
        return Promise.resolve(
          new Response(JSON.stringify({ success: true, data: { machines: [] } })),
        )
      }
      return Promise.resolve(respond(url))
    }),
  )
})

afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.unstubAllGlobals()
})

describe('图片结果的稳定刷新与动效契约', () => {
  it('相同查询刷新保留原卡片节点并立即显示真实更新状态', async () => {
    const wrapper = mountImages()
    await flushPromises()
    const card = wrapper.get('.evidence-card').element
    let finish!: (response: Response) => void
    respond = () =>
      new Promise<Response>((resolve) => {
        finish = resolve
      })
    wrapper.findComponent(RecordFilters).vm.$emit('search')
    await nextTick()
    expect(wrapper.get('.evidence-card').element).toBe(card)
    expect(wrapper.get('.evidence-results').attributes('aria-busy')).toBe('true')
    expect(wrapper.get('.evidence-refresh').text()).toContain('正在更新')
    expect(wrapper.find('.state-panel').exists()).toBe(false)
    finish(recordsResponse('current-record'))
    await flushPromises()
    expect(wrapper.get('.evidence-card').element).toBe(card)
    expect(wrapper.get('.evidence-results').attributes('aria-busy')).toBe('false')
    expect(wrapper.find('.evidence-refresh').exists()).toBe(false)
  })

  it('新筛选保留只读旧证据，新查询完成后才更新卡片与计数', async () => {
    const wrapper = mountImages()
    await flushPromises()
    let finish!: (response: Response) => void
    respond = () =>
      new Promise<Response>((resolve) => {
        finish = resolve
      })
    const filters = wrapper.findComponent(RecordFilters)
    filters.vm.$emit('update:modelValue', {
      ...filters.props('modelValue'),
      text_query: 'new query',
    })
    await nextTick()
    filters.vm.$emit('search')
    await nextTick()
    expect(wrapper.get('.evidence-card').text()).toBe('current-record')
    expect(wrapper.get('.evidence-card').attributes('disabled')).toBeDefined()
    expect(wrapper.get('.results-content').attributes('inert')).toBeDefined()
    expect(wrapper.get('.evidence-refresh').text()).toContain('显示上次查询结果')
    expect(wrapper.find('.state-panel').exists()).toBe(false)
    expect(wrapper.get('.evidence-results-heading').text()).toContain('24 组测量')
    expect(requests.at(-1)!.url.searchParams.get('text_query')).toBe('new query')
    finish(recordsResponse('new-record'))
    await flushPromises()
    expect(wrapper.get('.evidence-card').text()).toBe('new-record')
    expect(wrapper.text()).not.toContain('current-record')
  })

  it('翻页取消旧刷新并保留只读旧页，迟到响应不能重新配上新页码', async () => {
    const wrapper = mountImages()
    await flushPromises()
    let finishOld!: (response: Response) => void
    let finishNext!: (response: Response) => void
    respond = (url) =>
      new Promise<Response>((resolve) => {
        if (url.searchParams.get('page') === '2') finishNext = resolve
        else finishOld = resolve
      })
    wrapper.findComponent(RecordFilters).vm.$emit('search')
    await nextTick()
    const oldRequest = requests.at(-1)!
    wrapper.findComponent(PaginationBar).vm.$emit('change', 2)
    await nextTick()
    expect(oldRequest.options.signal?.aborted).toBe(true)
    expect(wrapper.get('.evidence-card').text()).toBe('current-record')
    expect(wrapper.get('.results-content').attributes('inert')).toBeDefined()
    expect(wrapper.get('.pagination').text()).toContain('第 1 / 2 页')
    finishNext(recordsResponse('second-page', 2))
    finishOld(recordsResponse('stale-first-page'))
    await flushPromises()
    expect(wrapper.get('.evidence-card').text()).toBe('second-page')
    expect(wrapper.text()).not.toContain('stale-first-page')
    expect(wrapper.get('.pagination').text()).toContain('第 2 / 2 页')
  })

  it('图片淡入和交互统一使用共享时长与缓动，并为减少动态保留静态反馈', () => {
    expect(imageSource).toContain(
      'animation: image-reveal var(--motion-state, 160ms) var(--motion-ease, ease-out)',
    )
    expect(imageSource).toMatch(/@media \(prefers-reduced-motion: reduce\)[\s\S]*animation: none/)
    for (const source of [cardSource, viewerSource]) {
      expect(source).toContain('transform var(--motion-press, 100ms) var(--motion-ease, ease-out)')
      expect(source).toMatch(/@media \(prefers-reduced-motion: reduce\)[\s\S]*transition: none/)
      expect(source).not.toMatch(/transition:\s*all/)
    }
    expect(viewerSource).toContain(':aria-pressed="selected === index"')
    expect(viewerSource).not.toContain('v-if="!compact || expanded"')
  })
})
