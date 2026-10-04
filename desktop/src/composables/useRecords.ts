import { onActivated, onMounted, ref } from 'vue'
import { api, query } from '../lib/api'
import { useRequest } from './useRequest'
import type { RecordFilters, RecordMachine, RecordPage } from '../lib/types'
export const emptyFilters = (): RecordFilters => ({
  review_status: '',
  machine_id: '',
  start_date: '',
  end_date: '',
  text_query: '',
  text_match_mode: 'contains',
  text_length: '',
})
/** 保留筛选草稿，仅在查询或翻页时读取服务器。Args: 每页数量。Returns: 筛选、分页、读取状态。 */
export function useRecords(pageSize = 20) {
  const filters = ref(emptyFilters())
  const applied = ref(emptyFilters())
  const machines = ref<RecordMachine[]>([])
  const page = ref(1)
  const request = useRequest<RecordPage>()
  let loadedQuery = ''
  /**
   * 读取目标页，仅在相同查询刷新时保留已确认结果。
   * Args: target: 要读取的页码。
   * Returns: Promise<void> // 更新当前查询结果，过期响应不能覆盖新查询
   */
  async function load(target = page.value) {
    const nextQuery = query({ ...applied.value, page: target, page_size: pageSize })
    page.value = target
    // 筛选或页码变化时同步移除旧结果，避免旧内容配上新标签。
    const result = await request.run(
      (signal) => api<RecordPage>(`/records${nextQuery}`, { signal }),
      nextQuery !== loadedQuery,
    )
    if (result) loadedQuery = nextQuery
    if (result && target > result.total_pages) await load(result.total_pages)
  }
  async function search() {
    applied.value = { ...filters.value }
    await load(1)
  }
  function reset() {
    filters.value = emptyFilters()
    void search()
  }
  let activated = false
  onActivated(() => {
    if (activated) void load()
    activated = true
  })
  onMounted(async () => {
    void load()
    try {
      machines.value = (await api<{ machines: RecordMachine[] }>('/records/machines')).machines
    } catch {
      /* 保留列表读取错误作为主要提示。 */
    }
  })
  return { ...request, filters, applied, machines, page, load, search, reset }
}
