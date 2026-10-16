import { computed, onActivated, onMounted, ref, watch } from 'vue'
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
  additional_text_conditions: [],
})
// 按后端规则去除空白并转大写，用于检查有效文字及位数。
function normalizeQueryText(text: string) {
  return text.replace(/[\p{White_Space}\u001c-\u001f]/gu, '').toUpperCase()
}
// 将追加条件序列化为 GET 查询参数。
function toRequestFilters(filters: RecordFilters) {
  const { additional_text_conditions, ...requestFilters } = filters
  return {
    ...requestFilters,
    additional_text_conditions: additional_text_conditions.length
      ? JSON.stringify(additional_text_conditions)
      : undefined,
  }
}
/** 管理筛选草稿、分页及页面激活时的刷新。Args: 每页数量。Returns: 筛选、分页、读取状态。 */
export function useRecords(pageSize = 20) {
  const filters = ref(emptyFilters())
  const applied = ref(emptyFilters())
  const machines = ref<RecordMachine[]>([])
  const page = ref(1)
  const request = useRequest<RecordPage>()
  const loadedQuery = ref('')
  const requestedQuery = ref('')
  const revision = ref(0)
  const machineRequestVersion = ref(0)
  const filterNotice = ref('')
  const stale = computed(() =>
    Boolean(request.data.value && loadedQuery.value !== requestedQuery.value),
  )
  /**
   * 读取目标页，保留只读的已确认结果直到新查询完成。
   * Args: target: 要读取的页码。
   * Returns: Promise<void> // 更新当前查询结果，过期响应不能覆盖新查询
   */
  async function load(target = page.value) {
    // 保存本次查询使用的筛选条件和目标页码。
    const currentFilters = toRequestFilters(applied.value)
    const nextQuery = query({ ...currentFilters, page: target, page_size: pageSize })
    page.value = target
    requestedQuery.value = nextQuery
    // 读取目标页；记录减少导致越过末页时，改读新的末页。
    await request.run(async (signal) => {
      let currentPage = target
      while (true) {
        const currentQuery = query({ ...currentFilters, page: currentPage, page_size: pageSize })
        const result = await api<RecordPage>(`/records${currentQuery}`, { signal })
        const lastPage = Math.max(1, result.total_pages)
        if (currentPage <= lastPage) return result
        currentPage = lastPage
      }
    })
  }
  /**
   * 读取历史记录中的机器筛选选项。
   * Returns: Promise<void> // 读取成功后更新机器列表，失败时保留已有列表
   */
  async function loadRecordMachines() {
    const requestVersion = machineRequestVersion.value + 1
    machineRequestVersion.value = requestVersion
    try {
      const result = await api<{ machines: RecordMachine[] }>('/records/machines')
      if (requestVersion === machineRequestVersion.value) machines.value = result.machines
    } catch {
      // 读取失败时保留已有机器列表。
    }
  }
  // 同步提交显示页码、查询标识和过渡版本，避免先渲染新行再测量旧高度。
  watch(
    request.data,
    (result) => {
      if (!result) return
      page.value = result.page
      loadedQuery.value = query({
        ...toRequestFilters(applied.value),
        page: result.page,
        page_size: pageSize,
      })
      requestedQuery.value = loadedQuery.value
      revision.value += 1
    },
    { flush: 'sync' },
  )
  async function search() {
    // 过滤空白追加条件，并复制当前草稿。
    const filledAdditionalConditions = filters.value.additional_text_conditions
      .filter((condition) => normalizeQueryText(condition.text))
      .map((condition) => ({ ...condition }))
    const textConditions = [
      { length: filters.value.text_length, text: filters.value.text_query },
      ...filledAdditionalConditions,
    ]

    // 检查主条件和追加条件的文字位数。
    const exactMatch = filters.value.text_match_mode === 'exact'
    for (const condition of textConditions) {
      const textLength = Array.from(normalizeQueryText(condition.text)).length
      if (!textLength || !condition.length) continue
      if (condition.length === 'long') {
        if (!exactMatch || textLength > 8) continue
        filterNotice.value = '>8 位文字整行相等时，去除空白后的文字长度必须大于 8 位。'
      } else {
        const requiredLength = Number(condition.length)
        if (exactMatch ? textLength === requiredLength : textLength <= requiredLength) continue
        filterNotice.value = `${condition.length} 位文字${exactMatch ? '整行相等' : '包含查询'}时，去除空白后的文字长度${exactMatch ? '必须等于' : '不能超过'} ${condition.length} 位。`
      }
      return
    }

    // 应用有效条件，并从第一页读取查询结果。
    filterNotice.value = ''
    applied.value = {
      ...filters.value,
      text_query: normalizeQueryText(filters.value.text_query) ? filters.value.text_query : '',
      additional_text_conditions: filledAdditionalConditions,
    }
    await load(1)
  }
  function reset() {
    filterNotice.value = ''
    filters.value = emptyFilters()
    void search()
  }
  let activated = false
  // 返回已打开过的页面时刷新记录和机器筛选选项。
  onActivated(() => {
    if (activated) {
      void Promise.all([load(), loadRecordMachines()])
    }
    activated = true
  })
  onMounted(() => {
    // 首次打开时读取记录和机器筛选选项。
    void Promise.all([load(), loadRecordMachines()])
  })
  return {
    ...request,
    filters,
    applied,
    filterNotice,
    machines,
    page,
    stale,
    revision,
    load,
    search,
    reset,
  }
}
