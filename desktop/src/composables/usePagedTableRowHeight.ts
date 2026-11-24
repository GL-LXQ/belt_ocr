import {
  nextTick,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  ref,
  watch,
  type Ref,
} from 'vue'

export interface PagedTableLayoutOptions {
  /** 容器尚未测量或高度为 0 时的默认每页条数。 */
  defaultPageSize?: number
  /** 单行最小舒适高度（px），用于换算一屏可展示的条数。 */
  minimumRowHeight?: number
  /** 行数较少时防止单行过度拉伸的高度上限（px）。 */
  maximumRowHeight?: number
  /** 外部传入的共享每页条数引用，未提供时在内部创建。 */
  pageSize?: Ref<number>
  /** 窗口或筛选栏高度变化导致每页条数改变时的回调。 */
  onPageSizeChange?: (nextPageSize: number, previousPageSize: number) => void
}

const DEFAULT_PAGE_SIZE = 20
const DEFAULT_MINIMUM_ROW_HEIGHT = 42
const DEFAULT_MAXIMUM_ROW_HEIGHT = 52
const DEFAULT_HEADER_HEIGHT = 44
const MAX_PAGE_SIZE = 200
const TABLE_HEIGHT_BUFFER = 2
const RESIZE_DEBOUNCE_MS = 120

/**
 * 每页条数变更时计算保持当前浏览位置的页码。
 * Args:
 *   currentPage: 变更前的页码（从 1 开始）。
 *   previousPageSize: 变更前的每页条数。
 *   nextPageSize: 变更后的每页条数。
 * Returns:
 *   number // 变更后包含原首行记录的页码
 */
export function resolveAdjustedPage(
  currentPage: number,
  previousPageSize: number,
  nextPageSize: number,
): number {
  if (currentPage <= 1 || previousPageSize <= 0 || nextPageSize <= 0) return 1
  return Math.floor(((currentPage - 1) * previousPageSize) / nextPageSize) + 1
}

/**
 * 按结果区实际高度自动计算每页条数并分配行高，使整页列表刚好铺满且不出现纵向滚动条。
 * Args:
 *   rowCount: 当前页记录数量。
 *   revision: 列表内容更新版本。
 *   tableSelector: 需要设置行高的表格选择器。
 *   options: 页大小引用、行高范围与页大小变更回调。
 * Returns:
 *   { resultsContainer, pageSize, syncTableLayout } // 容器引用、实时页大小和同步测量函数
 */
export function usePagedTableRowHeight(
  rowCount: Ref<number>,
  revision: Ref<number>,
  tableSelector: string,
  options: PagedTableLayoutOptions = {},
) {
  const defaultPageSize = options.defaultPageSize ?? DEFAULT_PAGE_SIZE
  const minimumRowHeight = options.minimumRowHeight ?? DEFAULT_MINIMUM_ROW_HEIGHT
  const maximumRowHeight = options.maximumRowHeight ?? DEFAULT_MAXIMUM_ROW_HEIGHT
  const pageSize = options.pageSize ?? ref(defaultPageSize)
  const resultsContainer = ref<HTMLElement>()

  let resultsObserver: ResizeObserver | null = null
  let resizeTimer: ReturnType<typeof setTimeout> | null = null
  let active = false

  // 清除待执行的缩放防抖计时器。
  function clearResizeTimer() {
    if (resizeTimer !== null) {
      clearTimeout(resizeTimer)
      resizeTimer = null
    }
  }

  // 测量表体可用高度并换算出刚好铺满屏幕的每页条数。
  function measureAvailableLayout() {
    const container = resultsContainer.value
    const table = container?.querySelector<HTMLElement>(tableSelector)
    const header = table?.querySelector<HTMLElement>('.el-table__header-wrapper')
    const resultsMain = container?.querySelector<HTMLElement>('.results-main')
    const resultsBody = container?.querySelector<HTMLElement>('.results-body')
    if (!container || !table || !header || !resultsMain || resultsMain.clientHeight <= 0) {
      return null
    }

    // 扣除表头高度、横向滚动条高度以及 2px 亚像素余量。
    const headerHeight = header.offsetHeight || DEFAULT_HEADER_HEIGHT
    const horizontalScrollbarHeight = resultsBody
      ? Math.max(0, resultsBody.offsetHeight - resultsBody.clientHeight)
      : 0
    const availableHeight =
      resultsMain.clientHeight - horizontalScrollbarHeight - headerHeight - TABLE_HEIGHT_BUFFER
    if (availableHeight <= 0) return null

    const fittedPageSize = Math.max(
      1,
      Math.min(MAX_PAGE_SIZE, Math.floor(availableHeight / minimumRowHeight)),
    )
    return {
      table,
      availableHeight,
      fittedPageSize,
    }
  }

  // 满页时将剩余像素均匀分摊给每一行，不满一页时恢复默认舒适行高。
  function applyRowHeight(
    layout: { table: HTMLElement; availableHeight: number; fittedPageSize: number } | null,
  ) {
    if (!layout) return
    const { table, availableHeight, fittedPageSize } = layout
    const targetRows = pageSize.value
    if (rowCount.value < targetRows || targetRows <= 0) {
      table.style.removeProperty('--table-row-height')
      return
    }

    const rowCountForHeight = Math.max(fittedPageSize, targetRows)
    const computedRowHeight = Math.min(
      maximumRowHeight,
      Math.max(minimumRowHeight, Math.floor(availableHeight / rowCountForHeight)),
    )
    table.style.setProperty('--table-row-height', `${computedRowHeight}px`)
  }

  // 同步测量当前可用高度并更新每页条数与行高，不主动触发二次查询。
  function syncTableLayout() {
    clearResizeTimer()
    const layout = measureAvailableLayout()
    if (!layout) return pageSize.value
    if (layout.fittedPageSize !== pageSize.value) {
      pageSize.value = layout.fittedPageSize
    }
    applyRowHeight(layout)
    return pageSize.value
  }

  // 响应容器尺寸变化：实时刷新行高，并在缩放稳定后通知重新分页。
  function handleResize() {
    if (!active) return
    const layout = measureAvailableLayout()
    if (!layout) return
    applyRowHeight(layout)
    if (layout.fittedPageSize === pageSize.value) {
      clearResizeTimer()
      return
    }

    clearResizeTimer()
    resizeTimer = setTimeout(() => {
      resizeTimer = null
      if (!active) return
      const settled = measureAvailableLayout()
      if (!settled) return
      if (settled.fittedPageSize !== pageSize.value) {
        const previousPageSize = pageSize.value
        pageSize.value = settled.fittedPageSize
        applyRowHeight(settled)
        options.onPageSizeChange?.(settled.fittedPageSize, previousPageSize)
      } else {
        applyRowHeight(settled)
      }
    }, RESIZE_DEBOUNCE_MS)
  }

  // 绑定结果卡片与表体区域的尺寸观察器。
  function connectObserver() {
    if (resultsObserver || typeof ResizeObserver === 'undefined') return
    const container = resultsContainer.value
    if (!container) return
    resultsObserver = new ResizeObserver(handleResize)
    resultsObserver.observe(container)
    const resultsMain = container.querySelector<HTMLElement>('.results-main')
    if (resultsMain) resultsObserver.observe(resultsMain)
  }

  // 释放尺寸观察器与防抖计时器。
  function disconnectObserver() {
    clearResizeTimer()
    resultsObserver?.disconnect()
    resultsObserver = null
  }

  onMounted(() => {
    active = true
    syncTableLayout()
    connectObserver()
    void nextTick(() => applyRowHeight(measureAvailableLayout()))
  })

  onActivated(() => {
    active = true
    syncTableLayout()
    connectObserver()
    void nextTick(() => applyRowHeight(measureAvailableLayout()))
  })

  onDeactivated(() => {
    active = false
    disconnectObserver()
  })

  onBeforeUnmount(() => {
    active = false
    disconnectObserver()
  })

  watch([rowCount, revision], () => {
    void nextTick(() => applyRowHeight(measureAvailableLayout()))
  })

  return {
    resultsContainer,
    pageSize,
    syncTableLayout,
  }
}
