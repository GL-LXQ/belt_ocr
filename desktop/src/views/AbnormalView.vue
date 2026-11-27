<script setup lang="ts">
import { computed, onActivated, onDeactivated, onMounted, onScopeDispose, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { DropdownInstance, TableInstance } from 'element-plus'
import {
  ArrowDown,
  Calendar,
  Check,
  CopyDocument,
  Cpu,
  Document,
  Finished,
  Refresh,
  Search,
  View,
} from '@element-plus/icons-vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { api, query, errorText } from '../lib/api'
import { formatDate } from '../lib/format'
import { AbnormalHandlingStatus, type AbnormalEvent, type Machine } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import { abnormalEventsHandlingChange } from '../composables/useAbnormalNotifications'
import AbnormalDiagnostics from '../components/AbnormalDiagnostics.vue'
import StatePanel from '../components/StatePanel.vue'
import DateRangeFilter from '../components/DateRangeFilter.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
import {
  resolveAdjustedPage,
  usePagedTableRowHeight,
} from '../composables/usePagedTableRowHeight'
const createEmptyFilters = () => ({
  keyword: '',
  machine_id: '',
  system_only: '',
  start_date: '',
  end_date: '',
  handling_status: '' as AbnormalHandlingStatus | '',
})
const route = useRoute()
const router = useRouter()
// 将全部、系统级和机器选项转换为对应查询条件。
const ALL_FILTER_OPTION = '__all__'
const SYSTEM_FILTER_OPTION = '__system__'
const draftFilters = ref(createEmptyFilters())
const sourceSelectValue = computed({
  get: () =>
    draftFilters.value.system_only ? SYSTEM_FILTER_OPTION : draftFilters.value.machine_id || ALL_FILTER_OPTION,
  set: (value: string) => {
    draftFilters.value.system_only = value === SYSTEM_FILTER_OPTION ? 'true' : ''
    draftFilters.value.machine_id =
      value === ALL_FILTER_OPTION || value === SYSTEM_FILTER_OPTION ? '' : value
  },
})
const handlingSegments = [
  { value: '', label: '全部', tone: 'all' },
  { value: AbnormalHandlingStatus.PENDING, label: '待处理', tone: 'pending' },
  { value: AbnormalHandlingStatus.HANDLED, label: '已处理', tone: 'handled' },
] as const

const appliedFilters = ref(createEmptyFilters())
const page = ref(1)
const request = useRequest<{
  events: AbnormalEvent[]
  page: number
  page_size: number
  total: number
  total_pages: number
}>()
const { data, loading, error } = request
const detail = useRequest<{ event: AbnormalEvent | null }>()
// 更新时间与已展示的发生时间相同时省略。
const showUpdateTime = computed(() => {
  const event = detail.data.value?.event
  if (!event) return false
  const updated = formatDate(event.update_time)
  return updated !== formatDate(event.create_time) && updated !== formatDate(event.last_occurred_time ?? event.create_time)
})
const machineRequest = useRequest<{ machines: Machine[] }>()
const eventMachineRequest = useRequest<{ machine_ids: string[] }>()
const machines = computed(() => eventMachineRequest.data.value?.machine_ids ?? [])
const machineNames = computed(() =>
  Object.fromEntries(
    (machineRequest.data.value?.machines ?? []).map((machine) => [
      String(machine.id),
      machine.machine_name,
    ]),
  ),
)
/** 显示异常来源，机器名称缺失时保留原始编号。 */
function formatEventSource(machineId: string | null) {
  return machineId ? machineNames.value[machineId] || machineId : '系统级'
}
// 为路由目标和当前筛选补齐机器选项，保留接口原始列表。
const machineOptions = computed(() => {
  const targetMachine = route.query.machine_id
  return [
    ...new Set([
      ...machines.value,
      ...(typeof targetMachine === 'string' && targetMachine ? [targetMachine] : []),
      ...(draftFilters.value.machine_id ? [draftFilters.value.machine_id] : []),
    ]),
  ]
})
const detailEventId = ref<number | null>(null)
const events = computed(() => data.value?.events ?? [])
const eventTable = ref<TableInstance>()
const selectedEventIds = ref<number[]>([])
const batchConfirmation = ref<{ text: string; payload: object } | null>(null)
const batchSaving = ref(false)
const tracebackExpanded = ref(false)
const copyMessage = ref('')
const copyError = ref('')
const openingLog = ref(false)
const logError = ref('')
const copyingLabel = ref('')
const savingEventId = ref<number | null>(null)
const refreshingHandling = ref(false)
const handlingMenuId = ref<number | null>(null)
const menusActive = ref(true)
const handlingDropdowns = new Map<number, DropdownInstance>()

// 关闭当前操作之外的菜单，并在离页或查询时收起浮层。
watch(handlingMenuId, (eventId) => {
  for (const [dropdownEventId, dropdown] of handlingDropdowns) {
    if (dropdownEventId !== eventId) dropdown.handleClose()
  }
})
const handlingError = ref('')
const detailHandlingError = ref('')
const handlingMessage = ref('')
const detailHandlingMessage = ref('')
let copySequence = 0
let listVersion = 0
let detailSequence = 0
const loadedQuery = ref('')
const requestedQuery = ref('')
const revision = ref(0)
const stale = computed(() => Boolean(data.value && loadedQuery.value !== requestedQuery.value))
const abnormalRowCount = computed(() => data.value?.events.length ?? 0)
const tablePageSize = ref(20)
const { resultsContainer, syncTableLayout } = usePagedTableRowHeight(
  abnormalRowCount,
  revision,
  '.abnormal-events-table',
  {
    pageSize: tablePageSize,
    onPageSizeChange(nextPageSize, previousPageSize) {
      const current = data.value
      const allAlreadyVisible =
        Boolean(current) &&
        current!.page === 1 &&
        current!.total <= Math.min(previousPageSize, nextPageSize) &&
        abnormalRowCount.value === current!.total
      if (allAlreadyVisible) return
      const targetPage = resolveAdjustedPage(
        current?.page ?? page.value,
        previousPageSize,
        nextPageSize,
      )
      void loadEventPage(targetPage)
    },
  },
)
/**
 * 读取异常事件的服务端分页。
 * Args: targetPage: 要读取的页码。
 * Returns: Promise<void>；更新事件、总数和分页状态。
 */
async function loadEventPage(targetPage = page.value) {
  // 清除表格勾选，selection-change 同步批量处理的编号。
  eventTable.value?.clearSelection()

  // 关闭处理菜单并清除上次列表操作的反馈。
  listVersion += 1
  batchConfirmation.value = null
  handlingMenuId.value = null
  handlingError.value = ''
  handlingMessage.value = ''
  // 固定本次筛选条件和动态页大小，记录请求的页码和查询标识。
  const currentFilters = { ...appliedFilters.value }
  const currentPageSize = tablePageSize.value
  const nextQuery = query({ ...currentFilters, page: targetPage, page_size: currentPageSize })
  page.value = targetPage
  requestedQuery.value = nextQuery

  // 保留旧结果等待新页；目标页超过末页时继续读取新的末页。
  await request.run(async (signal) => {
    let currentPage = targetPage
    while (true) {
      const currentQuery = query({
        ...currentFilters,
        page: currentPage,
        page_size: currentPageSize,
      })
      const result = await api<NonNullable<typeof data.value>>(`/abnormal-events${currentQuery}`, {
        signal,
      })
      const lastPage = Math.max(1, result.total_pages)
      if (currentPage <= lastPage) return result
      currentPage = lastPage
    }
  })
}
// 同步更新结果对应的页码和过渡版本，保留提交前的可测量高度。
watch(
  data,
  (result) => {
    if (!result) return
    page.value = result.page
    loadedQuery.value = query({
      ...appliedFilters.value,
      page: result.page,
      page_size: result.page_size ?? tablePageSize.value,
    })
    requestedQuery.value = loadedQuery.value
    revision.value += 1
  },
  { flush: 'sync' },
)

/**
 * 将筛选草稿应用到异常事件第一页。
 * Args: 无。
 * Returns: 无；发起第一页读取。
 */
function applyFilters() {
  appliedFilters.value = { ...draftFilters.value, keyword: draftFilters.value.keyword.trim() }
  page.value = 1
  void loadEventPage()
}
/**
 * 快捷切换处理状态并立即按当前筛选重新查询。
 * Args: status: 目标处理状态（空字符串代表全部）。
 * Returns: 无；更新状态筛选并发起第一页查询。
 */
function selectHandlingStatus(status: AbnormalHandlingStatus | '') {
  draftFilters.value = {
    ...draftFilters.value,
    handling_status: status,
  }
  applyFilters()
}

// 整理已生效的来源、状态与日期条件标签，支持单条快速清除。
const appliedFilterTags = computed(() => {
  const tags: { key: string; label: string }[] = []
  if (appliedFilters.value.keyword) tags.push({ key: 'keyword', label: `关键词：${appliedFilters.value.keyword}` })
  if (appliedFilters.value.system_only) {
    tags.push({ key: 'source', label: '来源：系统级异常' })
  } else if (appliedFilters.value.machine_id) {
    tags.push({ key: 'source', label: `来源：${formatEventSource(appliedFilters.value.machine_id)}` })
  }
  if (appliedFilters.value.handling_status) {
    const label =
      appliedFilters.value.handling_status === AbnormalHandlingStatus.PENDING ? '待处理' : '已处理'
    tags.push({ key: 'handling', label: `状态：${label}` })
  }
  if (appliedFilters.value.start_date || appliedFilters.value.end_date) {
    tags.push({
      key: 'date',
      label: `日期：${appliedFilters.value.start_date || '开始'} 至 ${appliedFilters.value.end_date || '结束'}`,
    })
  }
  return tags
})

// 移除单条已生效筛选条件并立即重新查询。
function removeAppliedFilter(key: string) {
  const nextFilters = { ...appliedFilters.value }
  if (key === 'keyword') nextFilters.keyword = ''
  else if (key === 'source') {
    nextFilters.machine_id = ''
    nextFilters.system_only = ''
  } else if (key === 'handling') {
    nextFilters.handling_status = ''
  } else if (key === 'date') {
    nextFilters.start_date = ''
    nextFilters.end_date = ''
  }
  draftFilters.value = nextFilters
  applyFilters()
}

/**
 * 清空异常筛选并重新查询。
 * Args: 无。
 * Returns: 无；草稿与已应用条件重置。
 */
function resetFilters() {
  draftFilters.value = createEmptyFilters()
  applyFilters()
}
/**
 * 读取用户选中的完整异常事件。
 * Args: id: 异常事件主键。
 * Returns: Promise<void>；仅当前选择更新详情。
 */
async function showEvent(id: number) {
  detailSequence += 1
  openingLog.value = false
  logError.value = ''
  detailHandlingError.value = ''
  detailHandlingMessage.value = ''
  detailEventId.value = id

  // 重新折叠技术详情并清除上一条事件的复制状态。
  tracebackExpanded.value = false
  copySequence += 1
  copyMessage.value = ''
  copyError.value = ''
  copyingLabel.value = ''
  // 清空旧详情后读取当前选择的异常。
  await detail.run((signal) => api(`/abnormal-events/${id}`, { signal }), true)
}
/**
 * 关闭异常详情并取消未完成的读取。
 * Args: 无。
 * Returns:
 *   undefined // 弹窗关闭，旧请求不能重新显示详情
 */
function closeDetail() {
  detailSequence += 1
  openingLog.value = false
  logError.value = ''
  detailHandlingError.value = ''
  detailHandlingMessage.value = ''
  detailEventId.value = null

  // 清除技术详情展开状态和未完成的复制反馈。
  tracebackExpanded.value = false
  copyMessage.value = ''
  copyError.value = ''
  copySequence += 1
  copyingLabel.value = ''
  detail.cancel()

  // 关闭路由指定的详情后移除编号，允许再次打开同一条记录。
  if (active && route.path === '/abnormal' && route.query.event_id) {
    const { event_id, ...remainingQuery } = route.query
    void router.replace({ query: remainingQuery })
  }
}

/**
 * 按当前异常记录的本地日期打开正式日志。
 * Args:
 *   无外部参数，使用当前异常详情。
 * Returns:
 *   Promise<void> // 打开日志，或在当前详情显示错误
 */
async function openAbnormalEventLog() {
  const event = detail.data.value?.event
  if (!event || openingLog.value) return
  if (!isTauri()) {
    logError.value = '请在桌面应用中打开日志文件，浏览器内可查看或复制关联日志。'
    return
  }
  const currentDetail = detailSequence
  openingLog.value = true
  logError.value = ''

  // 将秒时间戳转换为本地年月日。
  const recordedDate = new Date(event.last_occurred_time ?? event.create_time * 1000)
  const year = String(recordedDate.getFullYear()).padStart(4, '0')
  const month = String(recordedDate.getMonth() + 1).padStart(2, '0')
  const day = String(recordedDate.getDate()).padStart(2, '0')
  const logDate = `${year}-${month}-${day}`

  // 请求桌面打开日志，仅更新本次详情的状态。
  try {
    await invoke('open_abnormal_event_log', { logDate })
  } catch (error) {
    if (currentDetail === detailSequence) logError.value = errorText(error)
  } finally {
    if (currentDetail === detailSequence) openingLog.value = false
  }
}
/**
 * 保存人工处理标记并刷新当前列表和对应详情。
 * Args:
 *   event: 用户正在操作的异常事件。
 * Returns:
 *   Promise<void> // 成功后显示服务端状态，失败时保留原状态并提示错误
 */
async function updateHandling(event: AbnormalEvent) {
  if (savingEventId.value !== null || batchSaving.value || loading.value || stale.value) return
  handlingMenuId.value = null
  const eventId = event.abnormal_event_id
  const submittedListVersion = listVersion
  const currentDetail = detailSequence

  // 保存期间禁用重复操作，保留列表和详情中的已确认状态。
  savingEventId.value = eventId
  handlingError.value = ''
  detailHandlingError.value = ''
  handlingMessage.value = ''
  detailHandlingMessage.value = ''
  try {
    // 切换当前异常的人工处理标记。
    const result = await api<{ event: AbnormalEvent }>(`/abnormal-events/${eventId}/handling`, {
      method: 'PUT',
      body: JSON.stringify({
        handling_status:
          event.handling_status === AbnormalHandlingStatus.PENDING
            ? AbnormalHandlingStatus.HANDLED
            : AbnormalHandlingStatus.PENDING,
      }),
    })
    // 保存确认后立即同步共享提醒，离页也保留这次通知。
    abnormalEventsHandlingChange.value += 1
    if (!active) return
    refreshingHandling.value = true

    // 取消同一事件的旧详情读取，再展示服务端确认的事件。
    if (detailEventId.value === eventId) {
      detail.cancel()
      detail.error.value = ''
      detail.data.value = result
      if (currentDetail === detailSequence) detailHandlingMessage.value = '处理状态已保存。'
    }

    // 使用当前已应用条件和页码刷新，保留尚未提交的筛选草稿。
    const listVersionMatches = submittedListVersion === listVersion
    const listReload = loadEventPage()
    if (listVersionMatches)
      handlingMessage.value = `异常事件 ${eventId} 已设为${result.event.handling_status === AbnormalHandlingStatus.PENDING ? '待处理' : '已处理'}。`
    await listReload
  } catch (failure) {
    if (!active) return
    const message = `异常事件 ${eventId} 的处理状态未保存：${errorText(failure)}`
    if (submittedListVersion === listVersion) handlingError.value = message
    if (detailEventId.value === eventId && currentDetail === detailSequence)
      detailHandlingError.value = message
  } finally {
    savingEventId.value = null
    refreshingHandling.value = false
  }
}
/** 固定勾选编号或已应用条件，显示本次批量处理的确认范围。 */
function openBatchConfirmation(batchScope: 'selected' | 'filtered') {
  if (loading.value || stale.value || batchSaving.value || savingEventId.value !== null) return
  if (batchScope === 'selected') {
    batchConfirmation.value = {
      text: `将勾选的 ${selectedEventIds.value.length} 条待处理事件标记为已处理？`,
      payload: { abnormal_event_ids: [...selectedEventIds.value] },
    }
  } else {
    const batchFilters = Object.fromEntries(Object.entries(appliedFilters.value).filter(([, value]) => value !== ''))
    batchConfirmation.value = {
      text: '将当前已应用筛选条件下所有待处理事件标记为已处理？范围包含全部分页。',
      payload: { filters: batchFilters },
    }
  }
}

/** 提交已确认的处理范围，刷新当前页和共享异常提醒。 */
async function markEventsHandled() {
  const confirmation = batchConfirmation.value
  if (!confirmation || batchSaving.value) return
  batchSaving.value = true
  batchConfirmation.value = null
  const submittedListVersion = listVersion
  try {
    const { updated_count: updatedCount } = await api<{ updated_count: number }>('/abnormal-events/handling', {
      method: 'PUT',
      body: JSON.stringify(confirmation.payload),
    })
    abnormalEventsHandlingChange.value += 1
    if (!active) return

    // 刷新当前筛选和分页，再展示本次实际处理的条数。
    const listVersionMatches = submittedListVersion === listVersion
    const listReload = loadEventPage()
    if (listVersionMatches) handlingMessage.value = `已将 ${updatedCount} 条异常标记为已处理。`
    await listReload
  } catch (failure) {
    if (active && submittedListVersion === listVersion) handlingError.value = `批量处理失败：${errorText(failure)}`
  } finally {
    batchSaving.value = false
  }
}

/**
 * 按用户点击复制原始字段并显示结果。
 * Args: value: 原始文本；label: 提示中的字段名称。
 * Returns: Promise<void>；更新复制成功或失败提示。
 */
async function copyValue(value: string, label: string) {
  if (copyingLabel.value) return
  const currentCopy = ++copySequence
  copyingLabel.value = label
  copyMessage.value = ''
  copyError.value = ''
  try {
    await navigator.clipboard.writeText(value)
    // 仅为当前详情中的最后一次复制显示反馈。
    if (currentCopy === copySequence) copyMessage.value = `${label}已复制。`
  } catch (failure) {
    if (currentCopy === copySequence) copyError.value = `无法复制：${errorText(failure)}`
  } finally {
    if (currentCopy === copySequence) copyingLabel.value = ''
  }
}
/**
 * 应用本次导航的机器筛选并读取列表。
 * Args:
 *   无外部参数。
 * Returns:
 *   undefined // 已发起当前条件的列表请求
 */
function loadRouteSelection() {
  const targetMachine = route.query.machine_id
  if (typeof targetMachine === 'string' && targetMachine) {
    // 显式机器入口重置日期、处理状态、已应用条件和页码。
    draftFilters.value = { ...createEmptyFilters(), machine_id: targetMachine }
    applyFilters()
  } else {
    void loadEventPage()
  }

  // 路由指定异常编号时直接打开详情，不依赖列表所在页。
  const eventId = Number(route.query.event_id)
  if (Number.isSafeInteger(eventId) && eventId > 0) void showEvent(eventId)
}
let active = false
let activated = false
onScopeDispose(() => {
  active = false
})
// 缓存离页时卸载菜单浮层并关闭异常详情。
onDeactivated(() => {
  menusActive.value = false
  batchConfirmation.value = null
  active = false
  handlingMenuId.value = null
  closeDetail()
})
onMounted(() => {
  active = true
  syncTableLayout()
  loadRouteSelection()
  // 读取机器名称和已有异常来源，失败时保留原选项并由列表请求展示页面错误。
  void machineRequest.run((signal) => api('/machines', { signal }), true)
  void eventMachineRequest.run((signal) => api('/abnormal-events/machines', { signal }))
})
// 返回缓存页面时先同步窗口页大小，再恢复菜单入口、来源选项和当前查询。
onActivated(() => {
  menusActive.value = true
  active = true
  if (activated) {
    const previousSize = tablePageSize.value
    const nextSize = syncTableLayout()
    if (nextSize !== previousSize && page.value > 1) {
      page.value = resolveAdjustedPage(page.value, previousSize, nextSize)
    }
    loadRouteSelection()
    void machineRequest.run((signal) => api('/machines', { signal }), true)
    void eventMachineRequest.run((signal) => api('/abnormal-events/machines', { signal }))
  }
  activated = true
})
// 仅在当前异常页响应机器切换，离页和普通数据更新保留用户筛选。
watch(
  () => route.query.machine_id,
  () => {
    if (active && route.path === '/abnormal') loadRouteSelection()
  },
)
// 已在异常页时直接读取新的目标详情，不依赖当前分页和筛选。
watch(
  () => route.query.event_id,
  (target) => {
    if (!active || route.path !== '/abnormal') return
    const eventId = Number(target)
    if (Number.isSafeInteger(eventId) && eventId > 0) {
      void showEvent(eventId)
    } else {
      closeDetail()
    }
  },
)
</script>
<template>
  <div class="page-stack table-page abnormal-page">
    <section class="table-page-shell">
      <ElForm
        class="filter-panel record-filters mist-filters-shell abnormal-filters"
        @submit.prevent="applyFilters"
      >
        <div class="mist-filter-primary">
          <!-- 左侧快捷状态分段，点击一键按处理状态筛选。 -->
          <div class="status-segment" role="group" aria-label="处理状态">
            <button
              v-for="item in handlingSegments"
              :key="item.value || 'all'"
              type="button"
              class="status-segment-btn"
              :class="[`tone-${item.tone}`, { active: draftFilters.handling_status === item.value }]"
              :aria-pressed="draftFilters.handling_status === item.value"
              :disabled="loading"
              @click="selectHandlingStatus(item.value)"
            >
              <span v-if="item.value" class="status-segment-dot" aria-hidden="true" />
              <span>{{ item.label }}</span>
            </button>
          </div>

          <!-- 中部核心筛选：异常来源与日期范围。 -->
          <div class="mist-core-filters">
            <ElFormItem
              class="mist-inline-item"
              :class="{ 'filter-active': Boolean(draftFilters.machine_id || draftFilters.system_only) }"
            >
              <template #label>
                <span class="filter-label">
                  <ElIcon><Cpu /></ElIcon>异常来源
                </span>
              </template>
              <ElSelect v-model="sourceSelectValue" aria-label="异常来源">
                <ElOption :value="ALL_FILTER_OPTION" label="全部异常" />
                <ElOption :value="SYSTEM_FILTER_OPTION" label="系统级异常" />
                <ElOption
                  v-for="machine in machineOptions"
                  :key="machine"
                  :value="machine"
                  :label="machineNames[machine] || machine"
                />
              </ElSelect>
            </ElFormItem>

            <ElFormItem
              class="mist-inline-item filter-date"
              :class="{ 'filter-active': Boolean(draftFilters.start_date || draftFilters.end_date) }"
            >
              <template #label>
                <span class="filter-label">
                  <ElIcon><Calendar /></ElIcon>日期
                </span>
              </template>
              <DateRangeFilter
                :start-date="draftFilters.start_date"
                :end-date="draftFilters.end_date"
                @update:range="draftFilters = { ...draftFilters, ...$event }"
              />
            </ElFormItem>
            <ElFormItem
              class="mist-inline-item"
              :class="{ 'filter-active': Boolean(draftFilters.keyword.trim()) }"
              label="关键词 / 周期号"
            >
              <ElInput v-model="draftFilters.keyword" aria-label="关键词 / 周期号" clearable maxlength="500"
                placeholder="原因、周期号、设备编号" />
            </ElFormItem>
          </div>

          <!-- 右侧重置与主查询按钮。 -->
          <div class="filter-actions mist-filter-actions">
            <ElButton class="mist-reset-btn" @click="resetFilters">
              <ElIcon aria-hidden="true"><Refresh /></ElIcon>
              重置
            </ElButton>
            <ElButton
              type="primary"
              native-type="submit"
              class="mist-search-btn"
              :icon="Search"
              :loading="loading"
              :aria-busy="loading"
              :aria-label="loading ? '正在查询' : '查询'"
            >
              查询
            </ElButton>
          </div>
        </div>

        <div
          v-if="appliedFilterTags.length"
          class="applied-filter-tags abnormal-applied-tags"
          aria-label="已应用筛选条件"
        >
          <span class="applied-filter-title">已应用</span>
          <ElTag
            v-for="tag in appliedFilterTags"
            :key="tag.key"
            size="small"
            closable
            effect="plain"
            @close="removeAppliedFilter(tag.key)"
          >
            {{ tag.label }}
          </ElTag>
        </div>
      </ElForm>
    <ElAlert
      v-if="handlingError"
      class="abnormal-handling-error"
      type="error"
      :closable="false"
      :title="handlingError"
    />
    <ElAlert
      v-if="handlingMessage"
      class="abnormal-handling-feedback"
      type="success"
      :closable="false"
      :title="handlingMessage"
    />
    <section
      ref="resultsContainer"
      class="panel table-panel table-results abnormal-events-panel"
      :aria-busy="loading"
    >
      <div class="abnormal-batch-toolbar">
        <div class="abnormal-batch-summary">
          <template v-if="selectedEventIds.length">
            <span class="batch-selection-dot" aria-hidden="true" />
            <span class="batch-selection-text">
              已勾选 <strong>{{ selectedEventIds.length }}</strong> 条待处理
            </span>
            <ElButton
              link
              type="primary"
              class="batch-clear-link"
              :disabled="batchSaving || loading || stale"
              @click="eventTable?.clearSelection()"
              >取消勾选</ElButton
            >
          </template>
          <span v-else class="batch-selection-hint">勾选待处理异常可批量标记已处理</span>
        </div>
        <div class="abnormal-batch-actions">
          <ElButton
            :type="selectedEventIds.length ? 'primary' : 'default'"
            :icon="Check"
            class="batch-action-btn batch-selected-btn"
            :disabled="!selectedEventIds.length || batchSaving || savingEventId !== null || loading || stale"
            @click="openBatchConfirmation('selected')"
            >勾选项标为已处理{{ selectedEventIds.length ? `（${selectedEventIds.length}）` : '' }}</ElButton
          >
          <span class="batch-action-divider" aria-hidden="true" />
          <ElButton
            text
            :icon="Finished"
            class="batch-action-btn batch-filtered-btn"
            title="将当前筛选下所有分页的待处理异常标记为已处理"
            :disabled="!data?.total || appliedFilters.handling_status === 'handled' || batchSaving || savingEventId !== null || loading || stale"
            @click="openBatchConfirmation('filtered')"
            >全部标为已处理</ElButton
          >
        </div>
      </div>
      <ResultsRegion
        :busy="loading && Boolean(data)"
        :blocked="Boolean(data) && (loading || stale)"
        :revision="revision"
      >
        <template #feedback>
          <ElAlert
            class="record-update-feedback"
            v-if="data && loading"
            type="info"
            :closable="false"
            title="正在更新，显示上次查询结果"
          />
          <ElAlert
            v-else-if="data && error"
            class="record-update-error"
            type="error"
            :closable="false"
          >
            更新失败，显示上次查询结果：{{ error
            }}<ElButton text @click="loadEventPage()">重新读取</ElButton>
          </ElAlert>
        </template>
        <ElTable
          ref="eventTable"
          :data="events"
          row-key="abnormal_event_id"
          class="abnormal-events-table"
          aria-label="异常事件列表"
          @selection-change="(rows: AbnormalEvent[]) => selectedEventIds = rows.map(row => row.abnormal_event_id)"
        >
          <ElTableColumn type="selection" width="48"
            :selectable="(event: AbnormalEvent) => event.handling_status === 'pending' && !batchSaving" />
          <!-- 序号 72px、异常原因 340px 固定，其余列用最小宽度均分剩余空间。 -->
          <ElTableColumn label="序号" width="72" class-name="abnormal-row-number">
            <template #default="{ $index }">{{
              ((data?.page ?? 1) - 1) * (data?.page_size ?? tablePageSize) + $index + 1
            }}</template>
          </ElTableColumn>
          <ElTableColumn label="异常来源" min-width="120" show-overflow-tooltip>
            <template #default="{ row: event }">{{
              formatEventSource(event.machine_id)
            }}</template>
          </ElTableColumn>
          <ElTableColumn label="记录时间" min-width="165">
            <template #default="{ row: event }">
              {{ formatDate(event.create_time) }}
              <small v-if="event.occurrence_count > 1" class="recent-occurrence">
                最近 {{ formatDate(event.last_occurred_time ?? event.create_time, 'short') }}
              </small>
            </template>
          </ElTableColumn>
          <ElTableColumn
            prop="reason"
            label="异常原因"
            width="340"
            show-overflow-tooltip
            class-name="abnormal-reason-cell"
          >
            <template #default="{ row: event }">
              <ElTag v-if="event.occurrence_count > 1" size="small" type="warning" class="occurrence-count">
                {{ event.occurrence_count }} 次
              </ElTag>{{ event.reason }}
            </template>
          </ElTableColumn>
          <ElTableColumn label="处理状态" min-width="120" align="center">
            <template #default="{ row: event }">
              <ElDropdown
                v-if="menusActive"
                trigger="click"
                :show-timeout="0"
                :hide-timeout="0"
                :disabled="savingEventId !== null || batchSaving || loading || stale"
                :persistent="false"
                :ref="
                  (instance: unknown) => {
                    if (instance)
                      handlingDropdowns.set(event.abnormal_event_id, instance as DropdownInstance)
                    else handlingDropdowns.delete(event.abnormal_event_id)
                  }
                "
                @command="updateHandling(event)"
                @visible-change="
                  (visible: boolean) => {
                    if (visible) handlingMenuId = event.abnormal_event_id
                    else if (handlingMenuId === event.abnormal_event_id) handlingMenuId = null
                  }
                "
              >
                <ElButton
                  size="small"
                  plain
                  class="abnormal-handling-trigger"
                  :type="
                    event.handling_status === AbnormalHandlingStatus.PENDING ? 'warning' : 'primary'
                  "
                  :disabled="savingEventId !== null || batchSaving || loading || stale"
                  :loading="savingEventId === event.abnormal_event_id"
                  :aria-busy="savingEventId === event.abnormal_event_id"
                  :aria-label="`更改异常事件 ${event.abnormal_event_id} 的处理状态`"
                >
                  {{ event.handling_status === AbnormalHandlingStatus.PENDING ? '待处理' : '已处理'
                  }}<ElIcon><ArrowDown /></ElIcon>
                </ElButton>
                <template #dropdown
                  ><ElDropdownMenu>
                    <ElDropdownItem
                      command="toggle"
                      :disabled="savingEventId !== null || batchSaving || loading || stale"
                      :aria-label="
                        event.handling_status === AbnormalHandlingStatus.PENDING
                          ? `标记异常事件 ${event.abnormal_event_id} 为已处理`
                          : `将异常事件 ${event.abnormal_event_id} 设为待处理`
                      "
                    >
                      {{
                        event.handling_status === AbnormalHandlingStatus.PENDING
                          ? '标记已处理'
                          : '设为待处理'
                      }}
                    </ElDropdownItem>
                  </ElDropdownMenu></template
                >
              </ElDropdown>
            </template>
          </ElTableColumn>
          <ElTableColumn label="操作" min-width="120" fixed="right" align="center">
            <template #default="{ row: event }">
              <ElButton
                text
                type="primary"
                :icon="View"
                class="abnormal-view-button"
                :disabled="batchSaving || loading || stale"
                :aria-label="`查看异常事件 ${event.abnormal_event_id}`"
                @click="showEvent(event.abnormal_event_id)"
                >查看</ElButton
              >
            </template>
          </ElTableColumn>
          <template #empty
            ><StatePanel
              :loading="loading && !data"
              :error="data ? '' : error"
              :empty="Boolean(data && !events.length)"
              :title="stale ? '上次查询没有异常事件' : '当前条件下没有异常事件'"
              @retry="loadEventPage()"
          /></template>
        </ElTable>
        <template #footer>
          <div v-if="data" class="pagination" :aria-busy="loading">
            <span aria-live="polite"
              >共 {{ data.total }} 条 · 第 {{ data.page }} /
              {{ Math.max(1, data.total_pages) }} 页</span
            >
            <ElPagination
              :current-page="data.page"
              :page-count="Math.max(1, data.total_pages)"
              layout="prev, pager, next"
              :disabled="loading || stale"
              @current-change="loadEventPage"
            />
          </div>
          <div v-else class="pagination">— 条事件</div>
        </template>
      </ResultsRegion>
    </section>
    </section>
    <ElDialog :model-value="batchConfirmation !== null" title="确认批量处理" width="440" align-center
      @update:model-value="!$event && (batchConfirmation = null)">
      <p>{{ batchConfirmation?.text }}</p>
      <template #footer>
        <ElButton @click="batchConfirmation = null">取消</ElButton>
        <ElButton type="primary" @click="markEventsHandled">确认标为已处理</ElButton>
      </template>
    </ElDialog>
    <ElDialog
      :model-value="detailEventId !== null"
      title="事件详情"
      class="abnormal-event-dialog"
      width="720"
      append-to-body
      destroy-on-close
      align-center
      @update:model-value="!$event && closeDetail()"
    >
      <StatePanel
        :loading="detail.loading.value"
        :error="detail.error.value"
        :empty="Boolean(detail.data.value && !detail.data.value.event)"
        title="该异常事件已不存在"
        description="关闭详情后重新查询异常列表。"
        @retry="detailEventId !== null && showEvent(detailEventId)"
      />
      <template v-if="detail.data.value?.event">
        <h3 class="abnormal-detail-reason">{{ detail.data.value.event.reason }}</h3>
        <ElDescriptions
          class="abnormal-detail-summary"
          :column="2"
          border
          size="small"
          aria-label="事件概况"
        >
          <ElDescriptionsItem label="异常来源">{{
            formatEventSource(detail.data.value.event.machine_id)
          }}</ElDescriptionsItem>
          <ElDescriptionsItem label="记录时间">{{
            formatDate(detail.data.value.event.create_time)
          }}</ElDescriptionsItem>
          <ElDescriptionsItem label="处理状态"
            ><ElTag
              disable-transitions
              :type="
                detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
                  ? 'warning'
                  : 'primary'
              "
              >{{
                detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
                  ? '待处理'
                  : '已处理'
              }}</ElTag
            ></ElDescriptionsItem
          >
          <ElDescriptionsItem v-if="showUpdateTime" label="更新时间">{{
            formatDate(detail.data.value.event.update_time)
          }}</ElDescriptionsItem>
        </ElDescriptions>
        <ElDescriptions
          class="abnormal-detail-identifiers"
          :column="1"
          border
          size="small"
          aria-label="事件定位信息"
        >
          <ElDescriptionsItem label="异常编号"
            ><div class="abnormal-event-value">
              <span>{{ detail.data.value.event.abnormal_event_id }}</span>
              <ElButton
                text
                type="primary"
                :icon="Document"
                :loading="openingLog"
                :disabled="openingLog"
                :aria-busy="openingLog"
                @click="openAbnormalEventLog"
                >{{ openingLog ? '正在打开' : '打开相关日志' }}</ElButton
              >
            </div></ElDescriptionsItem
          >
          <ElDescriptionsItem v-if="detail.data.value.event.event_id" label="来源事件 ID">{{
            detail.data.value.event.event_id
          }}</ElDescriptionsItem>
          <ElDescriptionsItem label="机器 ID">{{
            detail.data.value.event.machine_id || '--'
          }}</ElDescriptionsItem>
          <ElDescriptionsItem label="周期编号"
            ><div class="abnormal-cycle-value">
              <span>{{ detail.data.value.event.cycle_id || '--' }}</span>
              <ElButton
                v-if="detail.data.value.event.cycle_id"
                text
                type="primary"
                :icon="CopyDocument"
                :disabled="Boolean(copyingLabel)"
                :loading="copyingLabel === '周期编号'"
                :aria-busy="copyingLabel === '周期编号'"
                @click="copyValue(detail.data.value.event.cycle_id, '周期编号')"
                >{{ copyingLabel === '周期编号' ? '正在复制' : '复制周期编号' }}</ElButton
              >
            </div></ElDescriptionsItem
          >
          <ElDescriptionsItem v-if="detail.data.value.event.detail" label="补充信息">
            <span class="abnormal-detail-text">{{ detail.data.value.event.detail }}</span>
          </ElDescriptionsItem>
        </ElDescriptions>
        <AbnormalDiagnostics :event="detail.data.value.event" :source-label="formatEventSource(detail.data.value.event.machine_id)"
          :copying-label="copyingLabel" @copy="copyValue" />
        <ElAlert v-if="logError" :type="isTauri() ? 'error' : 'info'" :closable="false" :title="logError" />
        <ElAlert
          v-if="copyMessage"
          type="success"
          :closable="false"
          :title="copyMessage"
          role="status"
        />
        <ElAlert v-if="copyError" type="error" :closable="false" :title="copyError" />
        <!-- 仅有真实堆栈时显示技术详情入口。 -->
        <ElCollapse
          v-if="detail.data.value.event.traceback_text"
          :model-value="tracebackExpanded ? ['traceback'] : []"
          @update:model-value="tracebackExpanded = $event.includes('traceback')"
        >
          <ElCollapseItem title="技术详情" name="traceback">
            <pre class="abnormal-traceback-text" tabindex="0">{{
              detail.data.value.event.traceback_text
            }}</pre>
            <div class="abnormal-traceback-actions">
              <ElButton
                text
                type="primary"
                :icon="CopyDocument"
                :disabled="Boolean(copyingLabel)"
                :loading="copyingLabel === '技术详情'"
                :aria-busy="copyingLabel === '技术详情'"
                @click="copyValue(detail.data.value.event.traceback_text, '技术详情')"
                >{{ copyingLabel === '技术详情' ? '正在复制' : '复制技术详情' }}</ElButton
              >
            </div>
          </ElCollapseItem>
        </ElCollapse>
      </template>
      <ElAlert
        v-if="detailHandlingError"
        class="abnormal-handling-error"
        type="error"
        :closable="false"
        :title="detailHandlingError"
      />
      <ElAlert
        v-if="detailHandlingMessage"
        type="success"
        :closable="false"
        :title="detailHandlingMessage"
      />
      <template #footer>
        <ElButton @click="closeDetail">关闭</ElButton>
        <ElButton
          v-if="detail.data.value?.event"
          type="primary"
          :aria-label="
            detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
              ? `标记异常事件 ${detail.data.value.event.abnormal_event_id} 为已处理`
              : `将异常事件 ${detail.data.value.event.abnormal_event_id} 设为待处理`
          "
          :disabled="savingEventId !== null || batchSaving || loading || stale"
          :loading="savingEventId !== null && savingEventId === detailEventId"
          :aria-busy="savingEventId !== null && savingEventId === detailEventId"
          @click="updateHandling(detail.data.value.event)"
        >
          {{
            savingEventId !== null && savingEventId === detailEventId
              ? refreshingHandling
                ? '正在更新'
                : '正在保存'
              : detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
                ? '标记已处理'
                : '设为待处理'
          }}
        </ElButton>
      </template>
    </ElDialog>
  </div>
</template>

<style scoped>
/* 表格顶部批量处理工具栏，与上方雾灰筛选栏保持同一紧凑比例。 */
.abnormal-batch-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 16px;
  min-height: 44px;
  padding: 6px 14px;
  background: var(--mist-surface-subtle);
  border-bottom: 1px solid var(--mist-border-soft);
}
.abnormal-batch-summary {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.batch-selection-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--el-color-primary);
  flex: none;
}
.batch-selection-text {
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
}
.batch-selection-text strong {
  color: var(--el-color-primary);
  font-weight: 600;
}
.batch-selection-hint {
  color: var(--el-text-color-secondary);
}
.batch-clear-link {
  height: auto;
  padding: 0 2px;
  font-size: 12px;
}
.abnormal-batch-actions {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.abnormal-batch-actions :deep(.el-button + .el-button) {
  margin-left: 0;
}
.abnormal-batch-actions :deep(.batch-action-btn) {
  height: 30px;
  padding: 0 12px;
  border-radius: 7px;
  font-size: 12px;
  font-weight: 500;
}
.batch-action-divider {
  width: 1px;
  height: 14px;
  margin: 0 2px;
  background: var(--mist-border);
  flex: none;
}
.abnormal-batch-actions :deep(.batch-filtered-btn) {
  padding: 0 8px;
  border-color: transparent;
  background: transparent;
}
.abnormal-batch-actions :deep(.batch-filtered-btn:not(.is-disabled)) {
  color: var(--el-text-color-secondary);
}
.abnormal-batch-actions :deep(.batch-filtered-btn:not(.is-disabled):hover),
.abnormal-batch-actions :deep(.batch-filtered-btn:not(.is-disabled):focus-visible) {
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}
.occurrence-count { margin-right: 6px; }
.recent-occurrence {
  display: block;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.4;
}

/* 与历史记录页统一的雾灰实验室卡片边框与圆角。 */
.abnormal-events-panel {
  border-color: var(--mist-border);
  border-radius: 10px;
}
/* 详情正文保留长标识和原始堆栈。 */
.abnormal-detail-reason {
  margin-bottom: 18px;
  font-size: 19px;
  overflow-wrap: anywhere;
}
.abnormal-detail-summary,
.abnormal-detail-identifiers {
  margin-bottom: 18px;
}
.abnormal-event-value,
.abnormal-cycle-value {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.abnormal-traceback-text {
  max-height: 240px;
  margin: 0;
  padding: 12px;
  overflow: auto;
  white-space: pre;
  background: var(--el-fill-color-light);
  border-radius: 8px;
}
.abnormal-traceback-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 8px;
}
</style>
