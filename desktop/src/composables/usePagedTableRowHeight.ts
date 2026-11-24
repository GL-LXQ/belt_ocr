import { nextTick, onActivated, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'

/**
 * 按结果区实际高度分配固定页大小表格的行高。
 * Args:
 *   rowCount: 当前页记录数量。
 *   revision: 列表内容更新版本。
 *   tableSelector: 需要设置行高的表格选择器。
 * Returns: 结果卡片容器引用和主动更新函数。
 */
export function usePagedTableRowHeight(
  rowCount: Ref<number>,
  revision: Ref<number>,
  tableSelector: string,
) {
  const resultsContainer = ref<HTMLElement>()
  let resultsObserver: ResizeObserver | null = null

  function updateTableRowHeight() {
    const container = resultsContainer.value
    const table = container?.querySelector<HTMLElement>(tableSelector)
    const header = table?.querySelector<HTMLElement>('.el-table__header-wrapper')
    const resultsMain = container?.querySelector<HTMLElement>('.results-main')
    if (!container || !table || !header || !resultsMain) return
    if (rowCount.value < 20) {
      table.style.removeProperty('--table-row-height')
      return
    }
    const availableHeight = resultsMain.clientHeight - header.offsetHeight
    if (availableHeight <= 0) return
    // 大屏上按 20 行平分剩余高度，小屏保底 42px 舒适行高并在表体内滚动。
    const minimumTableRowHeight = 42
    table.style.setProperty(
      '--table-row-height',
      `${Math.max(minimumTableRowHeight, Math.floor(availableHeight / 20))}px`,
    )
  }

  onMounted(() => {
    resultsObserver = new ResizeObserver(updateTableRowHeight)
    if (resultsContainer.value) resultsObserver.observe(resultsContainer.value)
    void nextTick(updateTableRowHeight)
  })
  onActivated(() => void nextTick(updateTableRowHeight))
  onBeforeUnmount(() => resultsObserver?.disconnect())
  watch([rowCount, revision], () => void nextTick(updateTableRowHeight))

  return { resultsContainer, updateTableRowHeight }
}
