<script setup lang="ts">
import { computed, onActivated, onDeactivated, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ChevronRight, Copy, Check } from 'lucide-vue-next'
import { api, query, errorText } from '../lib/api'
import { formatDate } from '../lib/format'
import type { AbnormalEvent, Machine } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import StatePanel from '../components/StatePanel.vue'
import DateRangeFilter from '../components/DateRangeFilter.vue'
import AppDialog from '../components/AppDialog.vue'
import PaginationBar from '../components/PaginationBar.vue'
const empty = () => ({ machine_id: '', start_date: '', end_date: '' })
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
const payloadExpanded = ref(false)
const copyMessage = ref('')
const copyError = ref('')
let copySequence = 0
const raw = computed(() => {
  const value = detail.data.value?.event?.payload_json || ''
  try {
    return JSON.stringify(JSON.parse(value), null, 2)
  } catch {
    return value
  }
})
/**
 * 读取异常事件的服务端分页。
 * Args: target: 要读取的页码。
 * Returns: Promise<void>；更新事件、总数和分页状态。
 */
async function load(target = page.value) {
  page.value = target
  const result = await request.run(
    (signal) =>
      api(`/abnormal-events${query({ ...applied.value, page: target, page_size: 20 })}`, {
        signal,
      }),
    true,
  )
  if (result && target > result.total_pages) await load(result.total_pages)
}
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
  selected.value = id
  payloadExpanded.value = false
  copySequence += 1
  copyMessage.value = ''
  copyError.value = ''
  await detail.run((signal) => api(`/abnormal-events/${id}`, { signal }), true)
}
/**
 * 关闭异常详情并取消未完成的读取。
 * Args: 无。
 * Returns:
 *   undefined // 弹窗关闭，旧请求不能重新显示详情
 */
function closeDetail() {
  selected.value = null
  copySequence += 1
  detail.cancel()
}
/**
 * 按用户点击复制原始字段并显示结果。
 * Args: value: 原始文本；label: 提示中的字段名称。
 * Returns: Promise<void>；更新复制成功或失败提示。
 */
async function copyValue(value: string, label: string) {
  const currentCopy = ++copySequence
  copyMessage.value = ''
  copyError.value = ''
  try {
    await navigator.clipboard.writeText(value)
    // 仅为当前详情中的最后一次复制显示反馈。
    if (currentCopy === copySequence) copyMessage.value = `${label}已复制。`
  } catch (failure) {
    if (currentCopy === copySequence) copyError.value = `无法复制：${errorText(failure)}`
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
    // 显式机器入口重置日期、已应用条件和页码。
    filters.value = { ...empty(), machine_id: targetMachine }
    search()
  } else {
    void load()
  }
}
let active = false
let activated = false
onDeactivated(() => {
  active = false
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
        </div>
        <div class="filter-actions">
          <button class="button ghost" type="button" @click="reset">重置</button>
          <button class="button primary" type="submit" :disabled="loading">查询</button>
        </div>
      </div>
    </form>
    <div class="panel table-panel abnormal-events-panel">
      <div class="table-scroll">
        <table class="abnormal-events-table" aria-label="异常事件列表">
          <colgroup>
            <col class="abnormal-machine-column" />
            <col class="abnormal-time-column" />
            <col class="abnormal-reason-column" />
            <col />
            <col class="abnormal-detail-column" />
          </colgroup>
          <thead>
            <tr>
              <th scope="col">机器</th>
              <th scope="col">记录时间</th>
              <th scope="col">异常原因</th>
              <th scope="col">摘要</th>
              <th scope="col">详情</th>
            </tr>
          </thead>
          <tbody v-if="events.length && !loading && !error">
            <tr v-for="event in events" :key="event.abnormal_event_id">
              <td :title="machineNames[event.machine_id] || event.machine_id || '--'">
                {{ machineNames[event.machine_id] || event.machine_id || '--' }}
              </td>
              <td :title="formatDate(event.created_at)">{{ formatDate(event.created_at) }}</td>
              <td class="abnormal-reason-cell" :title="event.reason">{{ event.reason }}</td>
              <td :title="event.payload_summary">{{ event.payload_summary }}</td>
              <td>
                <button
                  class="button ghost small abnormal-view-button"
                  :aria-label="`查看异常事件 ${event.abnormal_event_id}`"
                  @click="showEvent(event.abnormal_event_id)"
                >
                  查看
                </button>
              </td>
            </tr>
          </tbody>
          <tbody v-else>
            <tr>
              <td colspan="5" class="abnormal-status-cell">
                <StatePanel
                  :loading="loading"
                  :error="error"
                  :empty="Boolean(data && !events.length)"
                  title="当前条件下没有异常事件"
                  description="所有异常均按原始记录展示。"
                  @retry="load"
                />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <PaginationBar
        v-if="data && !loading && !error"
        :page="page"
        :pages="data.total_pages"
        :total="data.total"
        :loading="loading"
        @change="load"
      />
      <div v-else class="pagination abnormal-event-count">— 条事件</div>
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
            <dd>{{ formatDate(detail.data.value.event.created_at) }}</dd>
          </div>
        </dl>
        <dl class="abnormal-detail-identifiers" aria-label="事件定位信息">
          <div>
            <dt>事件 ID</dt>
            <dd class="mono">{{ detail.data.value.event.abnormal_event_id }}</dd>
          </div>
          <div>
            <dt>机器 ID</dt>
            <dd class="mono">{{ detail.data.value.event.machine_id || '--' }}</dd>
          </div>
          <div>
            <dt>Session ID</dt>
            <dd class="abnormal-session-value">
              <span class="mono">{{ detail.data.value.event.session_id || '--' }}</span>
              <button
                v-if="detail.data.value.event.session_id"
                class="button ghost small"
                @click="copyValue(detail.data.value.event.session_id, 'Session ID')"
              >
                <Copy :size="14" />复制 Session ID
              </button>
            </dd>
          </div>
        </dl>
        <p v-if="copyMessage" class="notice success" role="status">
          <Check :size="15" />{{ copyMessage }}
        </p>
        <p v-if="copyError" class="inline-error" role="alert">{{ copyError }}</p>
        <button
          class="button ghost small abnormal-payload-toggle"
          :aria-expanded="payloadExpanded"
          aria-controls="abnormal-event-payload"
          @click="payloadExpanded = !payloadExpanded"
        >
          <ChevronRight
            :size="16"
            :class="{ 'abnormal-payload-expanded': payloadExpanded }"
          />原始数据 JSON
        </button>
        <div v-show="payloadExpanded" id="abnormal-event-payload" class="abnormal-payload-content">
          <pre class="json-view" tabindex="0">{{ raw }}</pre>
          <div class="abnormal-payload-actions">
            <button
              class="button ghost small"
              @click="copyValue(detail.data.value.event.payload_json, '原始 JSON')"
            >
              <Copy :size="14" />复制原始 JSON
            </button>
          </div>
        </div>
      </template>
      <div class="dialog-actions abnormal-detail-actions">
        <button class="button secondary" @click="closeDetail">关闭</button>
      </div>
    </AppDialog>
  </div>
</template>
<style scoped>
.abnormal-events-panel {
  padding: 12px 16px 0;
}
.abnormal-events-table {
  table-layout: fixed;
  min-width: 900px;
}
.abnormal-machine-column {
  width: 160px;
}
.abnormal-time-column {
  width: 180px;
}
.abnormal-reason-column {
  width: 240px;
}
.abnormal-detail-column {
  width: 80px;
}
.abnormal-events-table th,
.abnormal-events-table td {
  padding-left: 12px;
  padding-right: 12px;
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
.abnormal-session-value {
  display: flex;
  align-items: center;
  gap: 12px;
}
.abnormal-session-value > span {
  min-width: 0;
  flex: 1;
}
.abnormal-session-value > button {
  flex: none;
}
.abnormal-payload-toggle {
  margin-bottom: 8px;
}
.abnormal-payload-expanded {
  transform: rotate(90deg);
}
.abnormal-payload-content .json-view {
  max-height: 240px;
  margin: 0;
}
.abnormal-payload-actions {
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
  .abnormal-session-value {
    flex-wrap: wrap;
  }
}
</style>
