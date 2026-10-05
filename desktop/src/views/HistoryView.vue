<script setup lang="ts">
import { computed, onDeactivated, reactive, ref, watch } from 'vue'
import { ChevronRight, Check, Copy, LoaderCircle } from 'lucide-vue-next'
import { api, errorText } from '../lib/api'
import {
  effectiveLines,
  formatDate,
  formatFrequency,
  reviewLabels,
  reviewStatus,
} from '../lib/format'
import type { Measurement } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import { useRecords } from '../composables/useRecords'
import RecordFilters from '../components/RecordFilters.vue'
import StatePanel from '../components/StatePanel.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
import AppDialog from '../components/AppDialog.vue'
import EvidenceViewer from '../components/EvidenceViewer.vue'
const { filters, machines, data, loading, error, stale, revision, load, search, reset } =
  useRecords()
const selectedId = ref('')
const detail = useRequest<{ record: Measurement | null }>()
const record = computed(() => detail.data.value?.record)
const drafts = reactive<Record<string, { text: string; initialized: boolean }>>({})
const saving = ref(false)
const refreshingReview = ref(false)
const saveError = ref('')
const saveMessage = ref('')
const copyError = ref('')
const copyMessage = ref('')
const copying = ref(false)
const draft = computed(() => drafts[selectedId.value])
const pending = computed(() => record.value && reviewStatus(record.value) === 'pending')
let detailSequence = 0
let copySequence = 0
onDeactivated(() => {
  selectedId.value = ''
})
/**
 * 将前两行最终文字整理为单行列表摘要。
 * Args: value: 当前测量记录。
 * Returns: 'ABC；DEF…' // 超过两行或 60 字时显示省略号，无文字显示 '--'
 */
function summarizeRecord(value: Measurement) {
  const lines = effectiveLines(value)
  const summary =
    lines
      .slice(0, 2)
      .map((line) => line.replace(/\n/g, ' '))
      .join('；') || '--'
  return lines.length > 2 || summary.length > 60 ? `${summary.slice(0, 59)}…` : summary
}
/**
 * 重新读取当前周期的完整测量记录。
 * Args: 无。
 * Returns: Promise<void>；仅当前周期的详情可更新。
 */
async function readDetail() {
  const id = selectedId.value
  if (!id) return
  await detail.run((signal) => api(`/records/${encodeURIComponent(id)}`, { signal }))
}
watch(selectedId, (id) => {
  // 切换或关闭详情时清除反馈并取消旧读取。
  detailSequence += 1
  copySequence += 1
  saveError.value = ''
  saveMessage.value = ''
  copyError.value = ''
  copyMessage.value = ''
  copying.value = false
  detail.cancel()
  detail.data.value = null
  if (id) {
    drafts[id] ??= { text: '', initialized: false }
    void readDetail()
  }
})
watch(record, (value) => {
  // 每条记录只初始化一次草稿，重新打开时保留用户编辑。
  if (value && drafts[value.session_id] && !drafts[value.session_id].initialized) {
    drafts[value.session_id].text = effectiveLines(value).join('\n')
    drafts[value.session_id].initialized = true
  }
})
/**
 * 保存修正文字或确认原始结果，由服务端完成一次性复核校验。
 * Args: useEditedText: true 保存编辑文字，false 确认原始结果。
 * Returns: Promise<void>；保存成功后刷新当前详情和历史列表，失败保留草稿。
 */
async function completeReview(useEditedText: boolean) {
  // 检查记录是否可复核，并保存本次详情编号和提交文字。
  if (!record.value || !draft.value || !pending.value || saving.value) return
  const id = record.value.session_id
  const currentDetail = detailSequence
  const editedText = useEditedText ? draft.value.text : null
  // 禁用重复提交并清除上次保存提示。
  saving.value = true
  saveError.value = ''
  saveMessage.value = ''
  try {
    // 提交人工文字；文字为 null 时确认原识别结果。
    await api(`/records/${encodeURIComponent(id)}/review`, {
      method: 'POST',
      body: JSON.stringify({ edited_text: editedText }),
    })
    refreshingReview.value = true
    // 同一记录再次打开时同步已保存状态，只保留当前操作的反馈。
    if (selectedId.value === id) {
      if (currentDetail === detailSequence) saveMessage.value = '复核结果已保存。'
      // 移除旧待复核详情，刷新失败时也不能重复提交。
      detail.data.value = null
      await readDetail()
    }
    // 按当前筛选刷新历史列表。
    await load()
  } catch (failure) {
    if (selectedId.value === id && currentDetail === detailSequence)
      saveError.value = errorText(failure)
  } finally {
    saving.value = false
    refreshingReview.value = false
  }
}
/**
 * 复制当前记录的完整周期编号。
 * Args: 无。
 * Returns: Promise<void>；在当前详情显示复制成功或错误提示。
 */
async function copySessionId() {
  if (!record.value || copying.value) return
  const currentCopy = ++copySequence
  copying.value = true
  copyMessage.value = ''
  copyError.value = ''
  try {
    await navigator.clipboard.writeText(record.value.session_id)
    if (currentCopy === copySequence) copyMessage.value = 'Session ID 已复制。'
  } catch (failure) {
    if (currentCopy === copySequence) copyError.value = `无法复制：${errorText(failure)}`
  } finally {
    if (currentCopy === copySequence) copying.value = false
  }
}
</script>
<template>
  <div class="page-stack">
    <p class="page-description">从皮带文字，找到每一次测量</p>
    <RecordFilters
      v-model="filters"
      :machines="machines"
      :loading="loading"
      @search="search"
      @reset="reset"
    />
    <section class="panel table-panel history-results" aria-label="历史记录" :aria-busy="loading">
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
        <div class="table-scroll" tabindex="0" aria-label="测量记录表，可横向滚动">
          <table class="history-table">
            <caption class="sr-only">
              序号、机器、时间、OCR 结果摘要、最终频率、状态与操作
            </caption>
            <colgroup>
              <col class="history-column-number" />
              <col span="2" />
              <col class="history-column-summary" />
              <col span="3" />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">序号</th>
                <th scope="col">机器</th>
                <th scope="col">时间</th>
                <th scope="col">OCR 结果摘要</th>
                <th scope="col">最终频率</th>
                <th scope="col">状态</th>
                <th scope="col">操作</th>
              </tr>
            </thead>
            <tbody v-if="data?.records.length">
              <tr v-for="(item, recordIndex) in data.records" :key="item.session_id">
                <!-- 按当前显示结果的分页信息计算连续序号。 -->
                <td class="history-row-number">
                  {{ (data.page - 1) * data.page_size + recordIndex + 1 }}
                </td>
                <td class="history-machine-name" :title="item.machine_name">
                  {{ item.machine_name }}
                </td>
                <td :title="formatDate(item.finish_time)">
                  <time>{{ formatDate(item.finish_time) }}</time>
                </td>
                <td class="history-record-summary" :title="effectiveLines(item).join('\n')">
                  {{ summarizeRecord(item) }}
                </td>
                <td class="history-frequency">
                  {{ formatFrequency(item.final_frequency_hz)
                  }}<template v-if="item.final_frequency_hz != null"> Hz</template>
                </td>
                <td class="history-status">
                  <span class="badge" :class="reviewStatus(item)">{{
                    reviewLabels[reviewStatus(item)]
                  }}</span>
                </td>
                <td>
                  <button
                    class="button ghost small history-view-button"
                    :aria-label="`查看测量 ${item.session_id}`"
                    :disabled="loading || stale"
                    @click="selectedId = item.session_id"
                  >
                    查看 <ChevronRight :size="14" />
                  </button>
                </td>
              </tr>
            </tbody>
            <tbody v-else>
              <tr>
                <td colspan="7" class="history-status-cell">
                  <StatePanel
                    :loading="loading && !data"
                    :error="data ? '' : error"
                    :empty="Boolean(data && !data.records.length)"
                    :title="stale ? '上次查询没有历史记录' : '当前条件下没有历史记录'"
                    @retry="load()"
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
          <div v-else class="pagination history-record-count">— 条记录</div>
        </template>
      </ResultsRegion>
    </section>
    <AppDialog
      :open="Boolean(selectedId)"
      title="记录详情"
      content-class="history-record-dialog"
      @update:open="!$event && (selectedId = '')"
    >
      <template #heading-actions>
        <span v-if="record" class="badge history-detail-status" :class="reviewStatus(record)">{{
          reviewLabels[reviewStatus(record)]
        }}</span>
      </template>
      <div class="history-detail-scroll" :aria-busy="detail.loading.value">
        <StatePanel
          v-if="!record"
          :loading="detail.loading.value"
          :error="detail.error.value"
          :empty="Boolean(detail.data.value && !record)"
          title="记录已不存在"
          @retry="readDetail"
        />
        <Transition name="record-feedback">
          <p v-if="record && detail.loading.value" class="record-update-feedback" role="status">
            <LoaderCircle class="spin" :size="14" aria-hidden="true" />正在更新记录详情
          </p>
        </Transition>
        <p v-if="record && detail.error.value" class="inline-error" role="alert">
          详情更新失败，显示上次读取结果：{{ detail.error.value }}
          <button class="button ghost small" @click="readDetail">重新读取</button>
        </p>
        <Transition name="record-feedback">
          <p v-if="saveMessage" class="notice success" role="status">
            <Check :size="16" />{{ saveMessage }}
          </p>
        </Transition>
        <template v-if="record">
          <section class="history-summary-card" aria-label="测量摘要">
            <div class="history-summary-machine">
              <h3>{{ record.machine_name }}</h3>
              <time>{{ formatDate(record.finish_time) }}</time>
            </div>
            <div class="history-summary-frequency">
              <span>最终频率</span>
              <strong
                >{{ formatFrequency(record.final_frequency_hz)
                }}<small v-if="record.final_frequency_hz != null"> Hz</small></strong
              >
            </div>
          </section>
          <div class="history-result-cards">
            <section class="history-result-card history-original-result">
              <h3>OCR 识别结果</h3>
              <p class="history-result-text">{{ record.recognized_lines.join('\n') || '--' }}</p>
            </section>
            <section v-if="record.reviewed_at" class="history-result-card history-final-result">
              <div class="history-result-heading">
                <h3>人工最终结果</h3>
                <span><Check :size="14" />已确认</span>
              </div>
              <p class="history-result-text">{{ effectiveLines(record).join('\n') || '--' }}</p>
            </section>
          </div>
          <section v-if="record.needs_review" class="history-review-reason">
            <h3>复核原因</h3>
            <p>{{ record.review_reason || '--' }}</p>
          </section>
          <section
            v-if="pending && draft"
            class="history-review-editor"
            aria-labelledby="history-review-title"
            :aria-busy="saving"
          >
            <h3 id="history-review-title">人工复核</h3>
            <label for="history-review-text">可修正 OCR 结果，每行一条</label>
            <textarea
              id="history-review-text"
              v-model="draft.text"
              :disabled="saving"
              spellcheck="false"
              placeholder="输入已核实的文字"
            />
            <p v-if="saveError" class="inline-error" role="alert">{{ saveError }}</p>
            <div class="history-review-actions">
              <button class="button secondary" :disabled="saving" @click="completeReview(false)">
                确认无误
              </button>
              <button class="button primary" :disabled="saving" @click="completeReview(true)">
                <LoaderCircle v-if="saving" class="spin" :size="15" aria-hidden="true" />
                {{ saving ? (refreshingReview ? '正在更新' : '正在保存') : '保存并完成复核' }}
              </button>
            </div>
          </section>
          <EvidenceViewer :key="record.session_id" :session-id="record.session_id" compact />
          <dl class="history-record-meta" aria-label="记录信息">
            <div class="history-session-meta">
              <dt>Session ID</dt>
              <dd>
                <span>{{ record.session_id }}</span
                ><button
                  class="icon-button"
                  aria-label="复制 Session ID"
                  :disabled="copying"
                  :aria-busy="copying"
                  @click="copySessionId"
                >
                  <LoaderCircle v-if="copying" class="spin" :size="14" aria-hidden="true" />
                  <Check v-else-if="copyMessage" :size="14" aria-hidden="true" />
                  <Copy v-else :size="14" aria-hidden="true" />
                </button>
              </dd>
            </div>
            <div v-if="record.reviewed_at" class="history-reviewed-meta">
              <dt>复核时间</dt>
              <dd>{{ formatDate(record.reviewed_at) }}</dd>
            </div>
            <div class="history-start-meta">
              <dt>开始时间</dt>
              <dd>{{ formatDate(record.start_time) }}</dd>
            </div>
            <div class="history-finish-meta">
              <dt>结束时间</dt>
              <dd>{{ formatDate(record.finish_time) }}</dd>
            </div>
            <div class="history-directory-meta">
              <dt>证据目录</dt>
              <dd>{{ record.evidence_directory || '--' }}</dd>
            </div>
          </dl>
          <Transition name="record-feedback">
            <p v-if="copyMessage" class="notice success" role="status">
              <Check :size="15" />{{ copyMessage }}
            </p>
          </Transition>
          <p v-if="copyError" class="inline-error" role="alert">{{ copyError }}</p>
        </template>
      </div>
      <div class="dialog-actions history-detail-actions">
        <button class="button secondary" @click="selectedId = ''">关闭</button>
      </div>
    </AppDialog>
  </div>
</template>

<style scoped>
/* 列表使用单行摘要和紧凑行高。 */
.history-results {
  padding: 12px 16px 0;
}
.history-table {
  table-layout: fixed;
  min-width: 880px;
}
.history-column-summary {
  width: 30%;
}
/* 序号列固定窄宽度，并使用等宽数字。 */
.history-column-number {
  width: 56px;
}
.history-row-number {
  font-variant-numeric: tabular-nums;
}
.history-table th {
  height: 44px;
  padding: 10px 8px;
  font-size: 12px;
}
.history-table td {
  height: 58px;
  padding: 10px 8px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.history-machine-name,
.history-record-summary {
  font-weight: 500;
  color: #25313f;
}
.history-frequency,
.history-table time {
  font-variant-numeric: tabular-nums;
}
.history-table th,
.history-table td {
  text-align: center;
}
.history-view-button {
  padding: 6px 8px;
  gap: 2px;
  color: #4f7fc8;
}
.history-table .history-status-cell {
  padding: 0;
  white-space: normal;
}
.history-results :deep(.pagination) {
  padding: 12px 8px;
}
.history-record-count {
  min-height: 54px;
}
/* 详情标题和底部关闭固定，卡片正文在同一区域滚动。 */
:global(.dialog-panel.history-record-dialog) {
  width: min(800px, calc(100vw - 40px));
  height: min(740px, calc(100dvh - 80px));
  max-height: calc(100dvh - 40px);
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 24px;
  overflow: hidden;
}
:global(.history-record-dialog .dialog-heading) {
  align-items: center;
  gap: 12px;
  margin-bottom: 0;
  flex: none;
}
:global(.history-record-dialog .dialog-heading > div:first-child) {
  margin-right: auto;
}
.history-detail-status {
  flex: none;
}
.history-detail-scroll {
  min-height: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 16px;
  overflow-y: auto;
  padding-right: 8px;
}
.history-detail-scroll > * {
  flex-shrink: 0;
}
.history-detail-actions {
  flex: none;
  margin: 0;
  padding: 0;
  border: 0;
}
/* 摘要卡左侧显示机器和完成时间，右侧突出最终频率。 */
.history-summary-card,
.history-record-meta {
  padding: 16px 18px;
  border: 1px solid #eef1f5;
  border-radius: 12px;
  background: #f7f9fc;
}
.history-summary-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 24px;
}
.history-summary-machine {
  min-width: 0;
}
.history-summary-machine h3 {
  margin: 0 0 4px;
  font-size: 20px;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.history-summary-machine time,
.history-summary-frequency > span {
  font-size: 12px;
  color: var(--muted);
}
.history-summary-frequency {
  flex: none;
  text-align: right;
}
.history-summary-frequency strong {
  display: block;
  margin-top: 4px;
  font-size: 28px;
  font-weight: 600;
}
.history-summary-frequency small {
  font-size: inherit;
}
/* 原始结果与已确认人工结果并排展示，长文本在卡片内换行。 */
.history-result-cards {
  display: flex;
  gap: 12px;
}
.history-result-card {
  flex: 1;
  min-width: 0;
  padding: 16px 18px;
  border: 1px solid #eceef2;
  border-radius: 12px;
  background: #f7f8fa;
}
.history-final-result {
  border-color: #dce8fa;
  background: #f4f8ff;
}
.history-result-card h3,
.history-review-reason h3 {
  margin: 0;
  font-size: 13px;
  font-weight: 500;
}
.history-result-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.history-result-heading > span {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 12px;
  color: #2462a8;
}
.history-result-text {
  margin: 12px 0 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font-size: 13px;
}
.history-review-reason {
  padding: 16px 18px;
  border: 1px solid #f3e4b8;
  border-radius: 12px;
  background: #fff9eb;
}
.history-review-reason h3 {
  color: #a15c00;
  font-weight: 600;
}
.history-review-reason p {
  margin: 10px 0 0;
  color: #6f5215;
  font-size: 12px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
/* 待复核记录直接显示编辑框与两种独立提交操作。 */
.history-review-editor {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.history-review-editor h3 {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
}
.history-review-editor label {
  color: var(--muted);
  font-size: 12px;
}
.history-review-editor textarea {
  height: 125px;
  min-height: 125px;
  resize: vertical;
}
.history-review-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  flex-wrap: wrap;
}
/* 底部记录信息保持两列，证据目录占满一行。 */
.history-record-meta {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin: 0;
  font-size: 12px;
}
.history-record-meta > div {
  min-width: 0;
  display: grid;
  grid-template-columns: 72px minmax(0, 1fr);
  align-items: center;
  gap: 12px;
}
.history-record-meta dt {
  color: var(--muted);
}
.history-record-meta dd {
  margin: 0;
  color: #344054;
  overflow-wrap: anywhere;
}
.history-session-meta dd {
  display: flex;
  align-items: center;
  gap: 4px;
}
.history-session-meta dd > span {
  min-width: 0;
}
.history-session-meta button {
  flex: none;
  width: 26px;
  height: 26px;
}
.history-reviewed-meta {
  grid-column: 2;
  grid-row: 1;
}
.history-start-meta {
  grid-column: 1;
  grid-row: 2;
}
.history-finish-meta {
  grid-column: 2;
  grid-row: 2;
}
.history-record-meta .history-directory-meta {
  grid-column: 1 / -1;
}
@media (max-width: 600px) {
  :global(.dialog-panel.history-record-dialog) {
    padding: 18px;
    height: calc(100dvh - 40px);
  }
  .history-summary-card {
    gap: 12px;
  }
  .history-summary-machine h3 {
    font-size: 18px;
  }
  .history-summary-frequency strong {
    font-size: 23px;
  }
  .history-result-cards {
    flex-direction: column;
  }
  .history-record-meta {
    grid-template-columns: minmax(0, 1fr);
  }
  .history-record-meta > div {
    grid-column: 1;
    grid-row: auto;
  }
}
</style>
