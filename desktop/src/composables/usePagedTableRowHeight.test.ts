import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, nextTick, ref } from 'vue'
import { mount, type VueWrapper } from '@vue/test-utils'
import { resolveAdjustedPage, usePagedTableRowHeight } from './usePagedTableRowHeight'

type ResizeCallback = (entries: ResizeObserverEntry[], observer: ResizeObserver) => void

let observerCallback: ResizeCallback | null = null
const wrappers: VueWrapper[] = []

class FakeResizeObserver {
  constructor(callback: ResizeCallback) {
    observerCallback = callback
  }
  observe() {}
  unobserve() {}
  disconnect() {
    observerCallback = null
  }
}

/**
 * 为元素设置测试用布局尺寸属性。
 * Args:
 *   element: 目标 DOM 元素；metrics: clientHeight / offsetHeight 数值。
 * Returns: 无
 */
function setElementMetrics(
  element: HTMLElement,
  metrics: { clientHeight?: number; offsetHeight?: number },
) {
  if (metrics.clientHeight !== undefined) {
    Object.defineProperty(element, 'clientHeight', {
      value: metrics.clientHeight,
      configurable: true,
    })
  }
  if (metrics.offsetHeight !== undefined) {
    Object.defineProperty(element, 'offsetHeight', {
      value: metrics.offsetHeight,
      configurable: true,
    })
  }
}

beforeEach(() => {
  vi.useFakeTimers()
  observerCallback = null
  vi.stubGlobal('ResizeObserver', FakeResizeObserver)
})

afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('usePagedTableRowHeight 自适应分页与行高', () => {
  it('resolveAdjustedPage 在页大小变化后保持当前首行记录所在页码', () => {
    expect(resolveAdjustedPage(1, 15, 20)).toBe(1)
    expect(resolveAdjustedPage(2, 15, 20)).toBe(1)
    expect(resolveAdjustedPage(3, 15, 20)).toBe(2)
    expect(resolveAdjustedPage(2, 20, 15)).toBe(2)
    expect(resolveAdjustedPage(3, 20, 15)).toBe(3)
  })

  it('按可用高度换算刚好铺满一屏的条数，并把零头像素平摊给满页行高', async () => {
    const rowCount = ref(15)
    const revision = ref(0)
    const pageSize = ref(20)
    const onPageSizeChange = vi.fn()
    let syncLayout!: () => number

    const Host = defineComponent({
      setup() {
        const layout = usePagedTableRowHeight(rowCount, revision, '.demo-table', {
          pageSize,
          onPageSizeChange,
        })
        syncLayout = layout.syncTableLayout
        return { resultsContainer: layout.resultsContainer }
      },
      template: `<section ref="resultsContainer">
        <div class="results-main">
          <div class="results-body">
            <div class="demo-table"><div class="el-table__header-wrapper" /></div>
          </div>
        </div>
      </section>`,
    })

    const wrapper = mount(Host)
    wrappers.push(wrapper)
    const resultsMain = wrapper.get('.results-main').element as HTMLElement
    const resultsBody = wrapper.get('.results-body').element as HTMLElement
    const header = wrapper.get('.el-table__header-wrapper').element as HTMLElement
    const table = wrapper.get('.demo-table').element as HTMLElement

    // 高度为 0（如测试环境或隐藏标签页）时沿用默认 20 条，不改动行高。
    expect(syncLayout()).toBe(20)
    expect(table.style.getPropertyValue('--table-row-height')).toBe('')

    // 691px 可视区扣除 44px 表头和 2px 余量剩 645px，刚好容纳 15 行（每行 43px）。
    setElementMetrics(resultsMain, { clientHeight: 691 })
    setElementMetrics(resultsBody, { clientHeight: 691, offsetHeight: 691 })
    setElementMetrics(header, { offsetHeight: 44 })
    expect(syncLayout()).toBe(15)
    expect(pageSize.value).toBe(15)
    expect(table.style.getPropertyValue('--table-row-height')).toBe('43px')
    expect(onPageSizeChange).not.toHaveBeenCalled()

    // 末页不满 15 条时取消强制拉伸，恢复 CSS 默认 42px 舒适行高。
    rowCount.value = 6
    revision.value += 1
    await nextTick()
    expect(table.style.getPropertyValue('--table-row-height')).toBe('')
  })

  it('扣除横向滚动条高度，并在窗口拖拽缩放稳定后防抖触发单次重分页', async () => {
    const rowCount = ref(15)
    const revision = ref(0)
    const pageSize = ref(15)
    const onPageSizeChange = vi.fn()

    const Host = defineComponent({
      setup() {
        const layout = usePagedTableRowHeight(rowCount, revision, '.demo-table', {
          pageSize,
          onPageSizeChange,
        })
        return { resultsContainer: layout.resultsContainer }
      },
      template: `<section ref="resultsContainer">
        <div class="results-main">
          <div class="results-body">
            <div class="demo-table"><div class="el-table__header-wrapper" /></div>
          </div>
        </div>
      </section>`,
    })

    const wrapper = mount(Host)
    wrappers.push(wrapper)
    const resultsMain = wrapper.get('.results-main').element as HTMLElement
    const resultsBody = wrapper.get('.results-body').element as HTMLElement
    const header = wrapper.get('.el-table__header-wrapper').element as HTMLElement
    setElementMetrics(header, { offsetHeight: 44 })

    // 连续两次拖拽缩放，最终停在含 15px 横向滚动条的 610px 容器（可用 549px -> 13 条）。
    setElementMetrics(resultsMain, { clientHeight: 800 })
    setElementMetrics(resultsBody, { clientHeight: 800, offsetHeight: 800 })
    observerCallback?.([], {} as ResizeObserver)
    vi.advanceTimersByTime(60)

    setElementMetrics(resultsMain, { clientHeight: 610 })
    setElementMetrics(resultsBody, { clientHeight: 595, offsetHeight: 610 })
    observerCallback?.([], {} as ResizeObserver)
    expect(onPageSizeChange).not.toHaveBeenCalled()

    vi.advanceTimersByTime(120)
    expect(onPageSizeChange).toHaveBeenCalledTimes(1)
    expect(onPageSizeChange).toHaveBeenCalledWith(13, 15)
    expect(pageSize.value).toBe(13)
  })

  it('KeepAlive 离页时停止响应尺寸变化并取消挂起的缩放重查', async () => {
    const visible = ref(true)
    const rowCount = ref(15)
    const revision = ref(0)
    const pageSize = ref(15)
    const onPageSizeChange = vi.fn()

    const Child = defineComponent({
      setup() {
        const layout = usePagedTableRowHeight(rowCount, revision, '.demo-table', {
          pageSize,
          onPageSizeChange,
        })
        return { resultsContainer: layout.resultsContainer }
      },
      template: `<section ref="resultsContainer">
        <div class="results-main">
          <div class="results-body">
            <div class="demo-table"><div class="el-table__header-wrapper" /></div>
          </div>
        </div>
      </section>`,
    })

    const wrapper = mount(
      defineComponent({
        components: { Child },
        setup: () => ({ visible }),
        template: '<KeepAlive><Child v-if="visible" /></KeepAlive>',
      }),
    )
    wrappers.push(wrapper)
    const resultsMain = wrapper.get('.results-main').element as HTMLElement
    const resultsBody = wrapper.get('.results-body').element as HTMLElement
    const header = wrapper.get('.el-table__header-wrapper').element as HTMLElement
    setElementMetrics(resultsMain, { clientHeight: 890 })
    setElementMetrics(resultsBody, { clientHeight: 890, offsetHeight: 890 })
    setElementMetrics(header, { offsetHeight: 44 })

    observerCallback?.([], {} as ResizeObserver)
    visible.value = false
    await nextTick()
    vi.advanceTimersByTime(200)
    expect(onPageSizeChange).not.toHaveBeenCalled()
    expect(pageSize.value).toBe(15)
  })
})
