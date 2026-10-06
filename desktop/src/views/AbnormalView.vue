<script setup lang="ts">
import { computed, onActivated, onDeactivated, onMounted, onScopeDispose, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ChevronDown, ChevronRight, Copy, Check, FileText, LoaderCircle } from 'lucide-vue-next'
import { invoke } from '@tauri-apps/api/core'
import {
  DropdownMenuRoot,
  DropdownMenuTrigger,
  DropdownMenuPortal,
  DropdownMenuContent,
  DropdownMenuItem,
} from 'reka-ui'
import { api, query, errorText } from '../lib/api'
import { formatDate } from '../lib/format'
import { syncDropdownMotionFocus, finishDropdownMotionFocus } from '../lib/menuMotion'
import { AbnormalHandlingStatus, type AbnormalEvent, type Machine } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import StatePanel from '../components/StatePanel.vue'
import DateRangeFilter from '../components/DateRangeFilter.vue'
import AppDialog from '../components/AppDialog.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
const empty = () => ({
  machine_id: '',
  start_date: '',
  end_date: '',
  handling_status: '' as AbnormalHandlingStatus | '',
})
const route = useRoute()
const filters = ref(empty())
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
  // 固定本次筛选条件，记录请求的页码和查询标识。
  const currentFilters = { ...applied.value }
  const nextQuery = query({ ...currentFilters, page: target, page_size: 20 })
  page.value = target
  requestedQuery.value = nextQuery

  // 保留旧结果等待新页；目标页超过末页时继续读取新的末页。
  await request.run(async (signal) => {
    let currentPage = target
    while (true) {
      const currentQuery = query({ ...currentFilters, page: currentPage, page_size: 20 })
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
    loadedQuery.value = query({ ...applied.value, page: result.page, page_size: 20 })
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
  if (loading.value || stale.value) return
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
}
let active = false
let activated = false
onScopeDispose(() => {
  active = false
})
onDeactivated(() => {
  active = false
  handlingMenuId.value = null
  closeDetail()
})
onMounted(async () => {
  active = true
  loadRouteSelection()
  // 使用现有机器名称，读取失败时继续显示异常记录中的原始编号。
  void machineRequest.run((signal) => api('/machines', { signal }), true)
  try {
    machines.value = (await api<{ machine_ids: string[] }>('/abnormal-events/machines')).machine_ids
  } catch {
    /* 页面错误由列表请求展示。 */
  }
})
onActivated(() => {
  active = true
  if (activated) {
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
</script>
<template>
  <div class="page-stack">
    <form class="filter-panel abnormal-filters" @submit.prevent="search">
      <div class="filter-primary">
        <div class="filter-conditions">
          <select v-model="filters.machine_id" aria-label="异常机器">
            <option value="">全部机器</option>
            <option v-for="machine in machineOptions" :key="machine" :value="machine">
              {{ machineNames[machine] || machine }}
            </option>
          </select>
          <DateRangeFilter
            :start-date="filters.start_date"
            :end-date="filters.end_date"
            @update:range="filters = { ...filters, ...$event }"
          />
          <select v-model="filters.handling_status" aria-label="处理状态">
            <option value="">全部</option>
            <option :value="AbnormalHandlingStatus.PENDING">待处理</option>
            <option :value="AbnormalHandlingStatus.HANDLED">已处理</option>
          </select>
        </div>
        <div class="filter-actions">
          <button class="button ghost" type="button" @click="reset">重置</button>
          <button
            class="button primary"
            type="submit"
            :disabled="loading"
            :aria-busy="loading"
            :aria-label="loading ? '正在查询' : '查询'"
          >
            <LoaderCircle v-if="loading" class="spin" :size="14" aria-hidden="true" />查询
          </button>
        </div>
      </div>
    </form>
    <p v-if="handlingError" class="inline-error abnormal-handling-error" role="alert">
      {{ handlingError }}
    </p>
    <Transition name="record-feedback">
      <p v-if="handlingMessage" class="notice success abnormal-handling-feedback" role="status">
        <Check :size="15" aria-hidden="true" />{{ handlingMessage }}
      </p>
    </Transition>
    <div class="panel table-panel abnormal-events-panel" :aria-busy="loading">
      <ResultsRegion
        :busy="loading && Boolean(data)"
        :blocked="Boolean(data) && (loading || stale)"
        :revision="revision"
      >
        <template #feedback>
          <p v-if="data && loading" class="record-update-feedback" role="status">
            <LoaderCircle class="spin" :size="14" aria-hidden="true" />正在更新，显示上次查询结果
          </p>
          <p v-else-if="data && error" class="inline-error record-update-error" role="alert">
            更新失败，显示上次查询结果：{{ error }}
            <button class="button ghost small" @click="load()">重新读取</button>
          </p>
        </template>
        <div class="table-scroll">
          <table class="abnormal-events-table" aria-label="异常事件列表">
            <colgroup>
              <col class="abnormal-column-number" />
              <col span="5" />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">序号</th>
                <th scope="col">机器</th>
                <th scope="col">记录时间</th>
                <th scope="col">异常原因</th>
                <th scope="col">处理状态</th>
                <th scope="col">操作</th>
              </tr>
            </thead>
            <tbody v-if="data && events.length">
              <tr v-for="(event, eventIndex) in events" :key="event.abnormal_event_id">
                <!-- 按当前显示结果的分页信息计算连续序号。 -->
                <td class="abnormal-row-number">
                  {{ (data.page - 1) * data.page_size + eventIndex + 1 }}
                </td>
                <td :title="machineNames[event.machine_id] || event.machine_id || '--'">
                  {{ machineNames[event.machine_id] || event.machine_id || '--' }}
                </td>
                <td :title="formatDate(event.create_time)">{{ formatDate(event.create_time) }}</td>
                <td class="abnormal-reason-cell" :title="event.reason">{{ event.reason }}</td>
                <td>
                  <DropdownMenuRoot
                    :open="handlingMenuId === event.abnormal_event_id"
                    :modal="false"
                    @update:open="handlingMenuId = $event ? event.abnormal_event_id : null"
                  >
                    <DropdownMenuTrigger
                      class="badge abnormal-handling-status abnormal-handling-trigger"
                      @click="syncDropdownMotionFocus"
                      @keydown="syncDropdownMotionFocus"
                      :class="
                        event.handling_status === AbnormalHandlingStatus.PENDING
                          ? 'pending'
                          : 'reviewed'
                      "
                      :aria-label="`更改异常事件 ${event.abnormal_event_id} 的处理状态`"
                      :disabled="savingEventId !== null || loading || stale"
                      :aria-busy="savingEventId === event.abnormal_event_id"
                    >
                      {{
                        event.handling_status === AbnormalHandlingStatus.PENDING
                          ? '待处理'
                          : '已处理'
                      }}
                      <LoaderCircle
                        v-if="savingEventId === event.abnormal_event_id"
                        class="spin"
                        :size="12"
                        aria-hidden="true"
                      />
                      <ChevronDown
                        v-else
                        class="abnormal-handling-chevron"
                        :size="12"
                        aria-hidden="true"
                      />
                    </DropdownMenuTrigger>
                    <DropdownMenuPortal>
                      <DropdownMenuContent
                        as-child
                        align="start"
                        :side-offset="4"
                        @escape-key-down="syncDropdownMotionFocus"
                        @close-auto-focus="finishDropdownMotionFocus"
                      >
                        <div
                          class="abnormal-handling-menu"
                          :inert="handlingMenuId === event.abnormal_event_id ? undefined : true"
                          :aria-hidden="handlingMenuId !== event.abnormal_event_id"
                        >
                          <DropdownMenuItem
                            as-child
                            :disabled="savingEventId !== null || loading || stale"
                            @select="updateHandling(event)"
                          >
                            <div
                              class="abnormal-handling-menu-item"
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
                            </div>
                          </DropdownMenuItem>
                        </div>
                      </DropdownMenuContent>
                    </DropdownMenuPortal>
                  </DropdownMenuRoot>
                </td>
                <td>
                  <button
                    class="button ghost small abnormal-view-button"
                    :aria-label="`查看异常事件 ${event.abnormal_event_id}`"
                    :disabled="loading || stale"
                    @click="showEvent(event.abnormal_event_id)"
                  >
                    查看
                  </button>
                </td>
              </tr>
            </tbody>
            <tbody v-else>
              <tr>
                <td colspan="6" class="abnormal-status-cell">
                  <StatePanel
                    :loading="loading && !data"
                    :error="data ? '' : error"
                    :empty="Boolean(data && !events.length)"
                    :title="stale ? '上次查询没有异常事件' : '当前条件下没有异常事件'"
                    description="所有异常均按原始记录展示。"
                    @retry="load"
                  />
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <template #footer>
          <PaginationBar
            v-if="data"
            :page="data.page"
            :disabled="stale"
            :pages="data.total_pages"
            :total="data.total"
            :loading="loading"
            @change="load"
          />
          <div v-else class="pagination abnormal-event-count">— 条事件</div>
        </template>
      </ResultsRegion>
    </div>
    <AppDialog
      :open="selected !== null"
      title="事件详情"
      content-class="abnormal-event-dialog"
      @update:open="!$event && closeDetail()"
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
        <dl class="abnormal-detail-summary" aria-label="事件概况">
          <div>
            <dt>机器</dt>
            <dd>
              {{
                machineNames[detail.data.value.event.machine_id] ||
                detail.data.value.event.machine_id ||
                '--'
              }}
            </dd>
          </div>
          <div>
            <dt>记录时间</dt>
            <dd>{{ formatDate(detail.data.value.event.create_time) }}</dd>
          </div>
          <div>
            <dt>处理状态</dt>
            <dd>
              <span
                class="badge abnormal-handling-status"
                :class="
                  detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
                    ? 'pending'
                    : 'reviewed'
                "
                >{{
                  detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
                    ? '待处理'
                    : '已处理'
                }}</span
              >
            </dd>
          </div>
          <div>
            <dt>更新时间</dt>
            <dd>{{ formatDate(detail.data.value.event.update_time) }}</dd>
          </div>
        </dl>
        <dl class="abnormal-detail-identifiers" aria-label="事件定位信息">
          <div>
            <dt>异常编号</dt>
            <dd class="abnormal-event-value">
              <span class="mono">{{ detail.data.value.event.abnormal_event_id }}</span>
              <button
                class="button ghost small"
                :disabled="openingLog"
                :aria-busy="openingLog"
                @click="openAbnormalEventLog"
              >
                <LoaderCircle v-if="openingLog" class="spin" :size="14" aria-hidden="true" />
                <FileText v-else :size="14" aria-hidden="true" />
                {{ openingLog ? '正在打开' : '打开相关日志' }}
              </button>
            </dd>
          </div>
          <div v-if="detail.data.value.event.event_id">
            <dt>来源事件 ID</dt>
            <dd class="mono">{{ detail.data.value.event.event_id }}</dd>
          </div>
          <div>
            <dt>机器 ID</dt>
            <dd class="mono">{{ detail.data.value.event.machine_id || '--' }}</dd>
          </div>
          <div>
            <dt>周期编号</dt>
            <dd class="abnormal-cycle-value">
              <span class="mono">{{ detail.data.value.event.cycle_id || '--' }}</span>
              <button
                v-if="detail.data.value.event.cycle_id"
                class="button ghost small"
                :disabled="Boolean(copyingLabel)"
                :aria-busy="copyingLabel === '周期编号'"
                @click="copyValue(detail.data.value.event.cycle_id, '周期编号')"
              >
                <LoaderCircle
                  v-if="copyingLabel === '周期编号'"
                  class="spin"
                  :size="14"
                  aria-hidden="true"
                />
                <Copy v-else :size="14" aria-hidden="true" />{{
                  copyingLabel === '周期编号' ? '正在复制' : '复制周期编号'
                }}
              </button>
            </dd>
          </div>
        </dl>
        <dl v-if="detail.data.value.event.detail" class="abnormal-detail-identifiers">
          <div>
            <dt>补充信息</dt>
            <dd>{{ detail.data.value.event.detail }}</dd>
          </div>
        </dl>
        <p v-if="logError" class="inline-error" role="alert">{{ logError }}</p>
        <Transition name="record-feedback">
          <p v-if="copyMessage" class="notice success" role="status">
            <Check :size="15" />{{ copyMessage }}
          </p>
        </Transition>
        <p v-if="copyError" class="inline-error" role="alert">{{ copyError }}</p>
        <!-- 仅有真实堆栈时显示技术详情入口。 -->
        <template v-if="detail.data.value.event.traceback_text">
          <button
            class="button ghost small abnormal-traceback-toggle"
            :aria-expanded="tracebackExpanded"
            aria-controls="abnormal-event-traceback"
            @click="tracebackExpanded = !tracebackExpanded"
          >
            <ChevronRight
              :size="16"
              class="abnormal-traceback-chevron"
              :class="{ 'abnormal-traceback-expanded': tracebackExpanded }"
            />技术详情
          </button>
          <div
            :data-state="tracebackExpanded ? 'open' : 'closed'"
            id="abnormal-event-traceback"
            class="abnormal-traceback-content"
            :inert="tracebackExpanded ? undefined : true"
            :aria-hidden="!tracebackExpanded"
          >
            <div class="abnormal-traceback-inner">
              <pre class="abnormal-traceback-text" tabindex="0">{{
                detail.data.value.event.traceback_text
              }}</pre>
              <div class="abnormal-traceback-actions">
                <button
                  class="button ghost small"
                  :disabled="Boolean(copyingLabel)"
                  :aria-busy="copyingLabel === '技术详情'"
                  @click="copyValue(detail.data.value.event.traceback_text, '技术详情')"
                >
                  <LoaderCircle
                    v-if="copyingLabel === '技术详情'"
                    class="spin"
                    :size="14"
                    aria-hidden="true"
                  />
                  <Copy v-else :size="14" aria-hidden="true" />{{
                    copyingLabel === '技术详情' ? '正在复制' : '复制技术详情'
                  }}
                </button>
              </div>
            </div>
          </div>
        </template>
      </template>
      <p v-if="detailHandlingError" class="inline-error abnormal-handling-error" role="alert">
        {{ detailHandlingError }}
      </p>
      <Transition name="record-feedback">
        <p v-if="detailHandlingMessage" class="notice success" role="status">
          <Check :size="15" aria-hidden="true" />{{ detailHandlingMessage }}
        </p>
      </Transition>
      <div class="dialog-actions abnormal-detail-actions">
        <button class="button secondary" @click="closeDetail">关闭</button>
        <button
          v-if="detail.data.value?.event"
          class="button primary"
          :aria-label="
            detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
              ? `标记异常事件 ${detail.data.value.event.abnormal_event_id} 为已处理`
              : `将异常事件 ${detail.data.value.event.abnormal_event_id} 设为待处理`
          "
          :disabled="savingEventId !== null || loading || stale"
          :aria-busy="savingEventId !== null && savingEventId === selected"
          @click="updateHandling(detail.data.value.event)"
        >
          <LoaderCircle
            v-if="savingEventId !== null && savingEventId === selected"
            class="spin"
            :size="15"
            aria-hidden="true"
          />
          {{
            savingEventId !== null && savingEventId === selected
              ? refreshingHandling
                ? '正在更新'
                : '正在保存'
              : detail.data.value.event.handling_status === AbnormalHandlingStatus.PENDING
                ? '标记已处理'
                : '设为待处理'
          }}
        </button>
      </div>
    </AppDialog>
  </div>
</template>
<style scoped>
/* 方向箭头随当前开合状态直接反转，不等待前一段动画。 */
.abnormal-handling-chevron,
.abnormal-traceback-chevron {
  transition: transform var(--motion-state) var(--motion-ease);
}
.abnormal-handling-trigger[data-state='open'] .abnormal-handling-chevron {
  transform: rotate(180deg);
}
/* 同一节点从当前高度反向折叠，隐藏内容立即退出交互。 */
.abnormal-traceback-content {
  display: grid;
  grid-template-rows: 0fr;
  opacity: 0;
  transition:
    grid-template-rows var(--motion-exit) var(--motion-ease),
    opacity var(--motion-exit) var(--motion-ease);
}
.abnormal-traceback-content[data-state='open'] {
  grid-template-rows: 1fr;
  opacity: 1;
  transition-duration: var(--motion-state);
}
.abnormal-traceback-inner {
  min-height: 0;
  overflow: hidden;
}
@media (prefers-reduced-motion: reduce) {
  .abnormal-handling-chevron,
  .abnormal-traceback-chevron,
  .abnormal-traceback-content {
    transition: none;
  }
}
.abnormal-events-panel {
  padding: 12px 16px 0;
}
.abnormal-events-table {
  table-layout: fixed;
  min-width: 1000px;
}
/* 序号列固定窄宽度，并使用等宽数字。 */
.abnormal-column-number {
  width: 56px;
}
.abnormal-row-number {
  font-variant-numeric: tabular-nums;
}
.abnormal-handling-trigger {
  border: 0;
}
.abnormal-handling-menu {
  z-index: 60;
  min-width: 130px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: #fff;
  box-shadow: var(--shadow);
}
.abnormal-handling-menu-item {
  padding: 8px 10px;
  border-radius: 4px;
  cursor: pointer;
  font-size: 12px;
}
.abnormal-handling-menu-item[data-highlighted] {
  background: #f1f5f9;
}
.abnormal-handling-menu-item[data-disabled] {
  cursor: not-allowed;
  opacity: 0.45;
}
.abnormal-events-table th,
.abnormal-events-table td {
  text-align: center;
  padding-left: 12px;
  padding-right: 12px;
}
.abnormal-events-table th {
  font-size: 12px;
}
.abnormal-events-table td {
  height: 58px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.abnormal-reason-cell {
  font-weight: 600;
}
.abnormal-view-button {
  padding: 6px 8px;
}
.abnormal-events-table .abnormal-status-cell {
  padding: 0;
  white-space: normal;
}
.abnormal-event-count {
  min-height: 60px;
}
/* 将弹窗宽度限定在异常详情，保留共用弹窗的外观。 */
:global(.dialog-panel.abnormal-event-dialog) {
  width: min(720px, calc(100vw - 40px));
}
.abnormal-detail-reason {
  margin: 0 0 18px;
  font-size: 19px;
  font-weight: 600;
  color: var(--text);
  overflow-wrap: anywhere;
}
.abnormal-detail-summary {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 24px;
  margin: 0 0 18px;
  padding: 16px;
  background: #f8fafc;
  border-radius: 10px;
}
.abnormal-detail-summary dt,
.abnormal-detail-identifiers dt {
  color: #667285;
  font-size: 12px;
}
.abnormal-detail-summary dd {
  margin: 6px 0 0;
  font-size: 14px;
  font-weight: 500;
  overflow-wrap: anywhere;
}
.abnormal-detail-identifiers {
  display: grid;
  gap: 12px;
  margin: 0 0 18px;
}
.abnormal-detail-identifiers > div {
  display: grid;
  grid-template-columns: 90px minmax(0, 1fr);
  align-items: center;
  gap: 14px;
}
.abnormal-detail-identifiers dd {
  margin: 0;
  color: #5e738b;
  font-size: 12px;
  overflow-wrap: anywhere;
}
.abnormal-event-value,
.abnormal-cycle-value {
  display: flex;
  align-items: center;
  gap: 12px;
}
.abnormal-event-value > span,
.abnormal-cycle-value > span {
  min-width: 0;
  flex: 1;
}
.abnormal-event-value > button,
.abnormal-cycle-value > button {
  flex: none;
}
.abnormal-traceback-toggle {
  margin-bottom: 8px;
}
.abnormal-traceback-expanded {
  transform: rotate(90deg);
}
.abnormal-traceback-text {
  max-height: 240px;
  margin: 0;
  padding: 12px;
  overflow: auto;
  white-space: pre;
  font-family: monospace;
  font-size: 12px;
  background: #f8fafc;
  border-radius: 8px;
}
.abnormal-traceback-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 8px;
}
.abnormal-detail-actions {
  margin-top: 20px;
}
@media (max-width: 480px) {
  .abnormal-detail-summary {
    grid-template-columns: minmax(0, 1fr);
    gap: 14px;
  }
  .abnormal-event-value,
  .abnormal-cycle-value {
    flex-wrap: wrap;
  }
}
</style>
