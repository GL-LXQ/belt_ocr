<script setup lang="ts">
import { computed, onActivated, onDeactivated, onMounted, onScopeDispose, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { DropdownInstance } from 'element-plus'
import {
  ArrowDown,
  Calendar,
  CopyDocument,
  Cpu,
  Document,
  Refresh,
  Search,
  View,
} from '@element-plus/icons-vue'
import { invoke } from '@tauri-apps/api/core'
import { api, query, errorText } from '../lib/api'
import { formatDate } from '../lib/format'
import { AbnormalHandlingStatus, type AbnormalEvent, type Machine } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import { abnormalEventsHandlingChange } from '../composables/useAbnormalNotifications'
import StatePanel from '../components/StatePanel.vue'
import DateRangeFilter from '../components/DateRangeFilter.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
import {
  resolveAdjustedPage,
  usePagedTableRowHeight,
} from '../composables/usePagedTableRowHeight'
const empty = () => ({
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
const filters = ref(empty())
const sourceSelectValue = computed({
  get: () =>
    filters.value.system_only ? SYSTEM_FILTER_OPTION : filters.value.machine_id || ALL_FILTER_OPTION,
  set: (value: string) => {
    filters.value.system_only = value === SYSTEM_FILTER_OPTION ? 'true' : ''
    filters.value.machine_id =
      value === ALL_FILTER_OPTION || value === SYSTEM_FILTER_OPTION ? '' : value
  },
})
const handlingSegments = [
  { value: '', label: '全部', tone: 'all' },
  { value: AbnormalHandlingStatus.PENDING, label: '待处理', tone: 'pending' },
  { value: AbnormalHandlingStatus.HANDLED, label: '已处理', tone: 'handled' },
] as const

const applied = ref(empty())
const machines = ref<string[]>([])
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
const machineRequest = useRequest<{ machines: Machine[] }>()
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
      ...(filters.value.machine_id ? [filters.value.machine_id] : []),
    ]),
  ]
})
const selected = ref<number | null>(null)
const events = computed(() => data.value?.events ?? [])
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
let listSequence = 0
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
      void load(targetPage)
    },
  },
)
/**
 * 读取异常事件的服务端分页。
 * Args: target: 要读取的页码。
 * Returns: Promise<void>；更新事件、总数和分页状态。
 */
async function load(target = page.value) {
  // 关闭处理菜单并清除上次列表操作的反馈。
  listSequence += 1
  handlingMenuId.value = null
  handlingError.value = ''
  handlingMessage.value = ''
  // 固定本次筛选条件和动态页大小，记录请求的页码和查询标识。
  const currentFilters = { ...applied.value }
  const currentPageSize = tablePageSize.value
  const nextQuery = query({ ...currentFilters, page: target, page_size: currentPageSize })
  page.value = target
  requestedQuery.value = nextQuery

  // 保留旧结果等待新页；目标页超过末页时继续读取新的末页。
  await request.run(async (signal) => {
    let currentPage = target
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
      ...applied.value,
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
function search() {
  applied.value = { ...filters.value }
  page.value = 1
  void load()
}
/**
 * 快捷切换处理状态并立即按当前筛选重新查询。
 * Args: status: 目标处理状态（空字符串代表全部）。
 * Returns: 无；更新状态筛选并发起第一页查询。
 */
function selectHandlingStatus(status: AbnormalHandlingStatus | '') {
  filters.value = {
    ...filters.value,
    handling_status: status,
  }
  search()
}

// 整理已生效的来源、状态与日期条件标签，支持单条快速清除。
const appliedFilterTags = computed(() => {
  const tags: { key: string; label: string }[] = []
  if (applied.value.system_only) {
    tags.push({ key: 'source', label: '来源：系统级异常' })
  } else if (applied.value.machine_id) {
    tags.push({ key: 'source', label: `来源：${formatEventSource(applied.value.machine_id)}` })
  }
  if (applied.value.handling_status) {
    const label =
      applied.value.handling_status === AbnormalHandlingStatus.PENDING ? '待处理' : '已处理'
    tags.push({ key: 'handling', label: `状态：${label}` })
  }
  if (applied.value.start_date || applied.value.end_date) {
    tags.push({
      key: 'date',
      label: `日期：${applied.value.start_date || '开始'} 至 ${applied.value.end_date || '结束'}`,
    })
  }
  return tags
})

// 移除单条已生效筛选条件并立即重新查询。
function removeAppliedFilter(key: string) {
  const nextFilters = { ...applied.value }
  if (key === 'source') {
    nextFilters.machine_id = ''
    nextFilters.system_only = ''
  } else if (key === 'handling') {
    nextFilters.handling_status = ''
  } else if (key === 'date') {
    nextFilters.start_date = ''
    nextFilters.end_date = ''
  }
  filters.value = nextFilters
  search()
}

/**
 * 清空异常筛选并重新查询。
 * Args: 无。
 * Returns: 无；草稿与已应用条件重置。
 */
function reset() {
  filters.value = empty()
  search()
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
  selected.value = id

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
  selected.value = null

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
  const currentDetail = detailSequence
  openingLog.value = true
  logError.value = ''

  // 将秒时间戳转换为本地年月日。
  const recordedDate = new Date(event.create_time * 1000)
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
  if (savingEventId.value !== null || loading.value || stale.value) return
  handlingMenuId.value = null
  const eventId = event.abnormal_event_id
  const currentList = listSequence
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
    if (selected.value === eventId) {
      detail.cancel()
      detail.error.value = ''
      detail.data.value = result
      if (currentDetail === detailSequence) detailHandlingMessage.value = '处理状态已保存。'
    }

    // 使用当前已应用条件和页码刷新，保留尚未提交的筛选草稿。
    const sameList = currentList === listSequence
    const refresh = load()
    if (sameList)
      handlingMessage.value = `异常事件 ${eventId} 已设为${result.event.handling_status === AbnormalHandlingStatus.PENDING ? '待处理' : '已处理'}。`
    await refresh
  } catch (failure) {
    if (!active) return
    const message = `异常事件 ${eventId} 的处理状态未保存：${errorText(failure)}`
    if (currentList === listSequence) handlingError.value = message
    if (selected.value === eventId && currentDetail === detailSequence)
      detailHandlingError.value = message
  } finally {
    savingEventId.value = null
    refreshingHandling.value = false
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
    filters.value = { ...empty(), machine_id: targetMachine }
    search()
  } else {
    void load()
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
  active = false
  handlingMenuId.value = null
  closeDetail()
})
onMounted(async () => {
  active = true
  syncTableLayout()
  loadRouteSelection()
  // 使用现有机器名称，读取失败时继续显示异常记录中的原始编号。
  void machineRequest.run((signal) => api('/machines', { signal }), true)
  try {
    machines.value = (await api<{ machine_ids: string[] }>('/abnormal-events/machines')).machine_ids
  } catch {
    /* 页面错误由列表请求展示。 */
  }
})
// 返回缓存页面时先同步窗口页大小，再恢复菜单入口和当前查询。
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
        @submit.prevent="search"
      >
        <div class="mist-filter-primary">
          <!-- 左侧快捷状态分段，点击一键按处理状态筛选。 -->
          <div class="status-segment" role="group" aria-label="处理状态">
            <button
              v-for="item in handlingSegments"
              :key="item.value || 'all'"
              type="button"
              class="status-segment-btn"
              :class="[`tone-${item.tone}`, { active: filters.handling_status === item.value }]"
              :aria-pressed="filters.handling_status === item.value"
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
              :class="{ 'filter-active': Boolean(filters.machine_id || filters.system_only) }"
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
              :class="{ 'filter-active': Boolean(filters.start_date || filters.end_date) }"
            >
              <template #label>
                <span class="filter-label">
                  <ElIcon><Calendar /></ElIcon>日期
                </span>
              </template>
              <DateRangeFilter
                :start-date="filters.start_date"
                :end-date="filters.end_date"
                @update:range="filters = { ...filters, ...$event }"
              />
            </ElFormItem>
          </div>

          <!-- 右侧重置与主查询按钮。 -->
          <div class="filter-actions mist-filter-actions">
            <ElButton class="mist-reset-btn" @click="reset">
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
            }}<ElButton text @click="load()">重新读取</ElButton>
          </ElAlert>
        </template>
        <ElTable
          :data="events"
          row-key="abnormal_event_id"
          class="abnormal-events-table"
          aria-label="异常事件列表"
        >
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
          <ElTableColumn label="记录时间" min-width="120" show-overflow-tooltip>
            <template #default="{ row: event }">{{ formatDate(event.create_time) }}</template>
          </ElTableColumn>
          <ElTableColumn
            prop="reason"
            label="异常原因"
            width="340"
            show-overflow-tooltip
            class-name="abnormal-reason-cell"
          />
          <ElTableColumn label="处理状态" min-width="120" align="center">
            <template #default="{ row: event }">
              <ElDropdown
                v-if="menusActive"
                trigger="click"
                :show-timeout="0"
                :hide-timeout="0"
                :disabled="savingEventId !== null || loading || stale"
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
                  :disabled="savingEventId !== null || loading || stale"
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
                      :disabled="savingEventId !== null || loading || stale"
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
                :disabled="loading || stale"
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
              description="所有异常均按原始记录展示。"
              @retry="load()"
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
              @current-change="load"
            />
          </div>
          <div v-else class="pagination">— 条事件</div>
        </template>
      </ResultsRegion>
    </section>
    </section>
    <ElDialog
      :model-value="selected !== null"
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
        @retry="selected !== null && showEvent(selected)"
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
          <ElDescriptionsItem label="更新时间">{{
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
          <ElDescriptionsItem v-if="detail.data.value.event.detail" label="补充信息">{{
            detail.data.value.event.detail
          }}</ElDescriptionsItem>
        </ElDescriptions>
        <ElAlert v-if="logError" type="error" :closable="false" :title="logError" />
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
          :disabled="savingEventId !== null || loading || stale"
          :loading="savingEventId !== null && savingEventId === selected"
          :aria-busy="savingEventId !== null && savingEventId === selected"
          @click="updateHandling(detail.data.value.event)"
        >
          {{
            savingEventId !== null && savingEventId === selected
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
