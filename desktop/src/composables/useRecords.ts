import {
  computed,
  inject,
  onActivated,
  onDeactivated,
  onMounted,
  onScopeDispose,
  ref,
  toValue,
  watch,
  type MaybeRefOrGetter,
} from 'vue'
import { routeLocationKey, routerKey } from 'vue-router'
import { api, query } from '../lib/api'
import { useRequest } from './useRequest'
import type { RecordFilters, RecordMachine, RecordPage } from '../lib/types'

const VALID_REVIEW_STATUSES = new Set(['normal', 'pending', 'reviewed'])
const ALPHANUMERIC_PATTERN = /^[A-Za-z0-9]+$/
export const DEFAULT_HISTORY_RANGE_DAYS = 7

/**
 * 按本地自然日生成包含今天在内的近期日期范围。
 * Args: days: 包含今天的天数，默认为近 7 天。
 * Returns: { start_date: string; end_date: string } // YYYY-MM-DD 格式的起止日期
 */
export function createRecentDateRange(days = DEFAULT_HISTORY_RANGE_DAYS): {
  start_date: string
  end_date: string
} {
  const end = new Date()
  const start = new Date(end)
  start.setDate(start.getDate() - Math.max(0, days - 1))
  const dateFormat = new Intl.DateTimeFormat('sv-SE')
  return {
    start_date: dateFormat.format(start),
    end_date: dateFormat.format(end),
  }
}

export const emptyFilters = (): RecordFilters => ({
  review_status: '',
  machine_id: '',
  start_date: '',
  end_date: '',
  text_query: '',
  text_match_mode: 'contains',
  include_backup_text: false,
  text_length: '',
  additional_text_conditions: [],
})

/** 生成历史记录页默认筛选条件，默认查询近 7 天。 */
export const defaultFilters = (): RecordFilters => ({
  ...emptyFilters(),
  ...createRecentDateRange(DEFAULT_HISTORY_RANGE_DAYS),
})

// 将追加条件序列化为 GET 查询参数。
function toRequestFilters(filters: RecordFilters) {
  const { additional_text_conditions, include_backup_text, ...requestFilters } = filters
  return {
    ...requestFilters,
    include_backup_text: include_backup_text ? 'true' : undefined,
    additional_text_conditions: additional_text_conditions.length
      ? JSON.stringify(additional_text_conditions)
      : undefined,
  }
}

export interface UseRecordsOptions {
  /** 挂载或缓存重新激活触发自动读取前的布局准备钩子。 */
  beforeAutoLoad?: () => void
}

/**
 * 管理筛选草稿、路由联动、动态分页及页面激活时的刷新。
 * Args:
 *   pageSize: 每页条数，支持静态数字或随容器高度变化的响应式引用。
 *   options: 自动读取前的可选准备回调。
 * Returns: 筛选、分页、读取状态与操作函数。
 */
export function useRecords(
  pageSize: MaybeRefOrGetter<number> = 20,
  options: UseRecordsOptions = {},
) {
  const route = inject(routeLocationKey, null)
  const router = inject(routerKey, null)
  const filters = ref(defaultFilters())
  const applied = ref(defaultFilters())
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

  // 读取当前路由携带的历史筛选参数。
  function readRouteFilterParams() {
    if (!route) return null
    const rawStatus = route.query.review_status
    const rawMachineId = route.query.machine_id
    const reviewStatus =
      typeof rawStatus === 'string' && VALID_REVIEW_STATUSES.has(rawStatus) ? rawStatus : ''
    const machineId =
      typeof rawMachineId === 'string' && rawMachineId.trim() ? rawMachineId.trim() : ''
    if (!reviewStatus && !machineId) return null
    return {
      review_status: reviewStatus,
      machine_id: machineId,
    }
  }

  // 用户手动重置或切换状态后清理地址栏残留的跳转筛选参数。
  function clearRouteFilterQuery() {
    if (!route || !router || route.path !== '/history') return
    if (!route.query.review_status && !route.query.machine_id) return
    const { review_status: _status, machine_id: _machine, ...remainingQuery } = route.query
    void router.replace({ query: remainingQuery })
  }

  /**
   * 读取目标页，保留只读的已确认结果直到新查询完成。
   * Args: target: 要读取的页码。
   * Returns: Promise<void> // 更新当前查询结果，过期响应不能覆盖新查询
   */
  async function load(target = page.value) {
    // 保存本次查询使用的筛选条件、动态页大小和目标页码。
    const currentFilters = toRequestFilters(applied.value)
    const currentPageSize = toValue(pageSize)
    const nextQuery = query({ ...currentFilters, page: target, page_size: currentPageSize })
    page.value = target
    requestedQuery.value = nextQuery

    // 读取目标页；记录减少导致越过末页时，改读新的末页。
    await request.run(async (signal) => {
      let currentPage = target
      while (true) {
        const currentQuery = query({
          ...currentFilters,
          page: currentPage,
          page_size: currentPageSize,
        })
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
        page_size: result.page_size ?? toValue(pageSize),
      })
      requestedQuery.value = loadedQuery.value
      revision.value += 1
    },
    { flush: 'sync' },
  )

  async function search() {
    // 去除主搜索框和附加条件中的全部空白，纯空白视作未填条件。
    const normalizedTextQuery = filters.value.text_query.replace(/\s+/g, '')
    const filledAdditionalConditions = filters.value.additional_text_conditions
      .map((condition) => ({
        ...condition,
        text: condition.text.replace(/\s+/g, ''),
      }))
      .filter((condition) => condition.text !== '')

    // 校验主查询文字和追加文字仅包含英文字母和数字。
    if (normalizedTextQuery !== '' && !ALPHANUMERIC_PATTERN.test(normalizedTextQuery)) {
      filterNotice.value = '搜索文字仅支持英文字母和数字。'
      return
    }
    for (const condition of filledAdditionalConditions) {
      if (!ALPHANUMERIC_PATTERN.test(condition.text)) {
        const label = condition.length === 'long' ? '>8 位' : `${condition.length} 位`
        filterNotice.value = `${label}文字仅支持英文字母和数字。`
        return
      }
    }

    const textConditions = [
      { length: filters.value.text_length, text: normalizedTextQuery },
      ...filledAdditionalConditions,
    ]

    // 检查主条件和追加条件的文字位数。
    const exactMatch = filters.value.text_match_mode === 'exact'
    for (const condition of textConditions) {
      const textLength = condition.text.length
      if (!textLength || !condition.length) continue
      if (condition.length === 'long') {
        if (!exactMatch || textLength > 8) continue
        filterNotice.value = '>8 位文字精确匹配时，文字长度必须大于 8 位。'
      } else {
        const requiredLength = Number(condition.length)
        if (textLength <= requiredLength) continue
        filterNotice.value = `${condition.length} 位类别的查询文字不能超过 ${condition.length} 个字符。`
      }
      return
    }

    // 应用有效条件，并从第一页读取查询结果。
    filterNotice.value = ''
    applied.value = {
      ...filters.value,
      text_query: normalizedTextQuery,
      additional_text_conditions: filledAdditionalConditions,
    }
    await load(1)
  }

  // 仅对已经完成且确实零命中的文字查询开放跨月重查。
  const canSearchAllDates = computed(() => {
    const current = applied.value
    return (
      !request.loading.value &&
      !request.error.value &&
      !stale.value &&
      request.data.value?.total === 0 &&
      Boolean(current.start_date || current.end_date) &&
      Boolean(
        current.text_query ||
        current.additional_text_conditions.some((condition) => condition.text),
      )
    )
  })

  async function searchAllDates() {
    // 用产生空结果的原文字、机台与状态重新查询。
    const dates = { start_date: '', end_date: '' }
    filters.value = { ...filters.value, ...dates }
    applied.value = { ...applied.value, ...dates }
    filterNotice.value = ''
    await load(1)
  }

  /**
   * 通过顶部状态分段快捷切换复核状态并立即查询。
   * Args: status: 目标复核状态（空字符串代表全部）。
   * Returns: Promise<void>
   */
  async function selectReviewStatus(status: string) {
    filters.value = {
      ...filters.value,
      review_status: status,
    }
    clearRouteFilterQuery()
    await search()
  }

  function reset() {
    filterNotice.value = ''
    filters.value = defaultFilters()
    clearRouteFilterQuery()
    void search()
  }

  // 路由携带显式筛选参数时覆盖当前草稿并立刻查询。
  function applyRouteSelection() {
    const routeParams = readRouteFilterParams()
    if (!routeParams) return false
    filters.value = {
      ...emptyFilters(),
      ...routeParams,
    }
    void search()
    return true
  }

  let active = false
  let activated = false

  onScopeDispose(() => {
    active = false
  })

  onDeactivated(() => {
    active = false
  })

  // 返回已打开过的页面时先同步窗口页大小，再刷新当前查询与机器选项。
  onActivated(() => {
    active = true
    if (activated) {
      options.beforeAutoLoad?.()
      if (!applyRouteSelection()) {
        void load()
      }
      void loadRecordMachines()
    }
    activated = true
  })

  onMounted(() => {
    // 首次打开时先测量窗口可用高度确定页大小，再读取列表。
    active = true
    options.beforeAutoLoad?.()
    if (!applyRouteSelection()) {
      void load()
    }
    void loadRecordMachines()
  })

  if (route) {
    watch(
      () => [route.query.review_status, route.query.machine_id],
      () => {
        if (active && route.path === '/history') {
          applyRouteSelection()
        }
      },
    )
  }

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
    canSearchAllDates,
    searchAllDates,
    selectReviewStatus,
    reset,
  }
}
