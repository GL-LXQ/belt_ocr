<script setup lang="ts">
import {
  computed,
  onDeactivated,
  reactive,
  ref,
  watch,
} from 'vue'
import {
  CircleCheckFilled,
  Clock,
  CopyDocument,
  DataLine,
  Document,
  EditPen,
  Loading,
  Postcard,
  View,
  WarningFilled,
} from '@element-plus/icons-vue'
import { api, errorText } from '../lib/api'
import {
  effectiveLines,
  formatDate,
  formatFrequency,
  reviewLabels,
  reviewStatus,
} from '../lib/format'
import { textLengthOptions, type CycleRecord, type ReviewResult } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import { useRecords } from '../composables/useRecords'
import { usePagedTableRowHeight } from '../composables/usePagedTableRowHeight'
import RecordFilters from '../components/RecordFilters.vue'
import StatePanel from '../components/StatePanel.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
import EvidenceViewer from '../components/EvidenceViewer.vue'
const {
  filters,
  applied,
  machines,
  data,
  loading,
  error,
  stale,
  revision,
  filterNotice,
  load,
  search,
  reset,
} =
  useRecords()
const selectedId = ref('')
const detail = useRequest<{ record: CycleRecord | null }>()
const record = computed(() => detail.data.value?.record)
const drafts = reactive<Record<string, { text: string; initialized: boolean }>>({})
const saving = ref(false)
const refreshingReview = ref(false)
const saveError = ref('')
const saveMessage = ref('')
const cleanupError = ref('')
const cleanupRetrying = ref(false)
const confirmVisible = ref(false)
const confirmText = ref<string | null>(null)
const confirmSelectedImageIds = ref<string[]>([])
const evidenceCount = ref<number | null>(null)
const evidenceState = ref('')
const selectedEvidenceImageIds = ref<string[]>([])
const copyError = ref('')
const copyMessage = ref('')
const copying = ref(false)
const ocrCopyError = ref('')
const ocrCopyMessage = ref('')
const ocrCopying = ref(false)
const draft = computed(() => drafts[selectedId.value])
const pending = computed(() => record.value && reviewStatus(record.value) === 'pending')
const retainedCount = computed(() => selectedEvidenceImageIds.value.length)
const reviewLineCount = computed(() =>
  draft.value ? draft.value.text.split('\n').filter((line) => line.trim()).length : 0,
)
const evidenceReady = computed(
  () =>
    evidenceState.value === 'available' && evidenceCount.value != null && evidenceCount.value > 0,
)
const historyRowCount = computed(() => data.value?.records.length ?? 0)
const { resultsContainer } = usePagedTableRowHeight(historyRowCount, revision, '.history-table')

function getTextLengthLabel(length: string) {
  return textLengthOptions.find((option) => option.value === length)?.label ?? `${length} 位`
}

// 整理已提交的文字、机器、复核、日期和匹配条件标签。
const appliedFilterTags = computed(() => {
  const tags: { key: string; label: string }[] = []
  if (applied.value.text_query.trim()) {
    const lengthLabel = applied.value.text_length
      ? `（${applied.value.text_length === 'long' ? '>8' : applied.value.text_length} 位）`
      : ''
    tags.push({ key: 'main-text', label: `文字${lengthLabel}：${applied.value.text_query}` })
  } else if (applied.value.text_length) {
    const lengthLabel = applied.value.text_length === 'long' ? '>8' : applied.value.text_length
    tags.push({ key: 'main-length', label: `位数：${lengthLabel} 位` })
  }
  applied.value.additional_text_conditions.forEach((condition, index) => {
    if (condition.text.trim()) {
      tags.push({
        key: `additional-text-${index}`,
        label: `${getTextLengthLabel(condition.length)}文字：${condition.text}`,
      })
    }
  })
  if (applied.value.machine_id) {
    const machine = machines.value.find((item) => item.machine_id === applied.value.machine_id)
    tags.push({ key: 'machine', label: `机器：${machine?.machine_name ?? applied.value.machine_id}` })
  }
  if (applied.value.review_status) {
    tags.push({ key: 'review-status', label: `复核：${reviewLabels[applied.value.review_status] ?? applied.value.review_status}` })
  }
  if (applied.value.start_date || applied.value.end_date) {
    tags.push({
      key: 'date',
      label: `日期：${applied.value.start_date || '开始'} 至 ${applied.value.end_date || '结束'}`,
    })
  }
  if (applied.value.text_match_mode !== 'contains') {
    tags.push({ key: 'match-mode', label: '匹配：整行相等' })
  }
  return tags
})

// 删除已应用条件后使用剩余条件重新查询。
function removeAppliedFilter(key: string) {
  const nextFilters = {
    ...applied.value,
    additional_text_conditions: [...applied.value.additional_text_conditions],
  }
  if (key === 'main-text') {
    nextFilters.text_query = ''
    nextFilters.text_length = ''
  } else if (key === 'main-length') {
    nextFilters.text_length = ''
  } else if (key.startsWith('additional-text-')) {
    const conditionIndex = Number(key.replace('additional-text-', ''))
    nextFilters.additional_text_conditions = nextFilters.additional_text_conditions.filter(
      (_, index) => index !== conditionIndex,
    )
  } else if (key === 'machine') {
    nextFilters.machine_id = ''
  } else if (key === 'review-status') {
    nextFilters.review_status = ''
  } else if (key === 'date') {
    nextFilters.start_date = ''
    nextFilters.end_date = ''
  } else if (key === 'match-mode') {
    nextFilters.text_match_mode = 'contains'
  }
  filters.value = nextFilters
  void search()
}
/**
 * 生成未选中证据图片的清理失败提示。
 * Args: failedCount: 清理失败的图片数量。
 * Returns: 提示文字，说明复核结果已保存但仍需重新清理。
 */
function cleanupMessage(failedCount: number) {
  return `复核结果已保存，但有 ${failedCount} 张未选中图片清理失败，请重新清理。`
}
// 详情记录的失败数量提供默认提示，本次操作的错误优先显示。
const cleanupWarning = computed(
  () => cleanupError.value || cleanupMessage(record.value?.evidence_cleanup_failed_count ?? 0),
)
let detailSequence = 0
let copySequence = 0
onDeactivated(() => {
  selectedId.value = ''
})
/**
 * 将前两行最终文字整理为单行列表摘要。
 * Args: value: 当前周期记录。
 * Returns: 'ABC；DEF…' // 超过两行或 60 字时显示省略号，无文字显示 '--'
 */
function summarizeRecord(value: CycleRecord) {
  const lines = effectiveLines(value)
  const summary =
    lines
      .slice(0, 2)
      .map((line) => line.replace(/\n/g, ' '))
      .join('；') || '--'
  return lines.length > 2 || summary.length > 60 ? `${summary.slice(0, 59)}…` : summary
}
/**
 * 重新读取当前周期的完整周期记录。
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
  cleanupError.value = ''
  confirmVisible.value = false
  copyError.value = ''
  copyMessage.value = ''
  copying.value = false
  ocrCopyError.value = ''
  ocrCopyMessage.value = ''
  ocrCopying.value = false
  detail.cancel()
  detail.data.value = null
  if (id) {
    selectedEvidenceImageIds.value = []
    evidenceCount.value = null
    evidenceState.value = ''
    drafts[id] ??= { text: '', initialized: false }
    void readDetail()
  }
})
watch(record, (value) => {
  // 每条记录只初始化一次草稿，重新打开时保留用户编辑。
  if (value && drafts[value.cycle_id] && !drafts[value.cycle_id].initialized) {
    drafts[value.cycle_id].text = effectiveLines(value).join('\n')
    drafts[value.cycle_id].initialized = true
  }
})
/** 打开最终复核确认弹窗，并固定当前文字和图片选择。 */
function openReviewConfirmation() {
  if (!record.value || !draft.value || !pending.value || saving.value) return
  if (!evidenceReady.value) {
    saveError.value = '证据图片列表尚未成功加载，无法完成复核。'
    return
  }
  if (!selectedEvidenceImageIds.value.length) {
    saveError.value = '请至少选择一张留存证据图片。'
    return
  }
  confirmText.value = draft.value.text
  confirmSelectedImageIds.value = [...selectedEvidenceImageIds.value]
  confirmVisible.value = true
}
/**
 * 保存复核结论并在数据库提交后清理未选择的证据图片。
 * Args: 无，使用确认弹窗固定的文字和图片集合。
 * Returns: Promise<void>；保存后刷新详情、历史列表和证据状态。
 */
async function completeReview() {
  if (!record.value || !pending.value || saving.value || !confirmVisible.value) return
  const id = record.value.cycle_id
  const currentDetail = detailSequence
  const editedText = confirmText.value
  const selectedImageIds = [...confirmSelectedImageIds.value]
  if (!selectedImageIds.length) {
    confirmVisible.value = false
    saveError.value = '请至少选择一张留存证据图片。'
    return
  }
  confirmVisible.value = false
  saving.value = true
  saveError.value = ''
  saveMessage.value = ''
  cleanupError.value = ''
  try {
    const result = await api<ReviewResult>(`/records/${encodeURIComponent(id)}/review`, {
      method: 'POST',
      body: JSON.stringify({ edited_text: editedText, selected_image_ids: selectedImageIds }),
    })
    const cleanupPending = result?.cleanup_pending === true
    const cleanupFailedCount = result?.cleanup_failed_count ?? 0
    const currentDetailIsOpen = selectedId.value === id && currentDetail === detailSequence
    if (currentDetailIsOpen) {
      cleanupError.value = cleanupPending ? cleanupMessage(cleanupFailedCount) : ''
      saveMessage.value = cleanupPending ? '' : '复核结果已保存。'
    }
    refreshingReview.value = true
    if (selectedId.value === id) {
      detail.data.value = null
      await readDetail()
    }
    await load()
  } catch (failure) {
    if (selectedId.value === id && currentDetail === detailSequence)
      saveError.value = errorText(failure)
  } finally {
    saving.value = false
    refreshingReview.value = false
  }
}
/** 重新执行服务端依据留存清单进行的证据图片清理。 */
async function retryCleanup() {
  if (!record.value || cleanupRetrying.value) return
  cleanupRetrying.value = true
  saveError.value = ''
  try {
    const result = await api<ReviewResult>(
      `/records/${encodeURIComponent(record.value.cycle_id)}/review/cleanup`,
      { method: 'POST' },
    )
    const cleanupPending = result?.cleanup_pending === true
    const cleanupFailedCount = result?.cleanup_failed_count ?? 0
    cleanupError.value = cleanupPending ? cleanupMessage(cleanupFailedCount) : ''
    if (!cleanupPending) saveMessage.value = '复核结果已保存，证据图片已清理。'
    await readDetail()
  } catch (failure) {
    cleanupError.value = errorText(failure)
  } finally {
    cleanupRetrying.value = false
  }
}
/** 接收证据查看器的目录状态和当前周期图片总数。 */
function updateEvidenceStatus(status: { count: number | null; state: string }) {
  evidenceCount.value = status.count
  evidenceState.value = status.state
}
/**
 * 复制当前记录的完整周期编号。
 * Args: 无。
 * Returns: Promise<void>；在当前详情显示复制成功或错误提示。
 */
async function copyCycleId() {
  if (!record.value || copying.value) return
  const currentCopy = ++copySequence
  copying.value = true
  copyMessage.value = ''
  copyError.value = ''
  try {
    await navigator.clipboard.writeText(record.value.cycle_id)
    if (currentCopy === copySequence) copyMessage.value = '周期编号已复制。'
  } catch (failure) {
    if (currentCopy === copySequence) copyError.value = `无法复制：${errorText(failure)}`
  } finally {
    if (currentCopy === copySequence) copying.value = false
  }
}
/** 复制当前周期的原始 OCR 文字。 */
async function copyOcrText() {
  if (!record.value || ocrCopying.value) return
  ocrCopying.value = true
  ocrCopyMessage.value = ''
  ocrCopyError.value = ''
  try {
    await navigator.clipboard.writeText(record.value.recognized_lines.join('\n'))
    ocrCopyMessage.value = 'OCR 原文已复制。'
  } catch (failure) {
    ocrCopyError.value = `无法复制：${errorText(failure)}`
  } finally {
    ocrCopying.value = false
  }
}
</script>
<template>
  <div class="page-stack table-page history-page">
    <section class="table-page-shell">
      <RecordFilters
        v-model="filters"
        :machines="machines"
        :loading="loading"
        @search="search"
        @reset="reset"
      />
      <ElAlert
        v-if="filterNotice"
        class="record-filter-notice"
        type="info"
        :closable="false"
        role="status"
      >
        {{ filterNotice }}
      </ElAlert>
      <div
        v-if="appliedFilterTags.length"
        class="applied-filter-tags"
        aria-label="已应用筛选条件"
      >
        <span class="applied-filter-title">已应用</span>
        <ElTag
          v-for="tag in appliedFilterTags"
          :key="tag.key"
          closable
          effect="plain"
          @close="removeAppliedFilter(tag.key)"
        >
          {{ tag.label }}
        </ElTag>
      </div>
      <section
        ref="resultsContainer"
        class="panel table-panel table-results history-results"
        aria-label="历史记录"
        :aria-busy="loading"
      >
      <ResultsRegion
        :busy="loading && Boolean(data)"
        :blocked="Boolean(data) && (loading || stale)"
        :revision="revision"
      >
        <template #feedback>
          <p v-if="data && loading" class="record-update-feedback" role="status">
            <ElIcon class="is-loading" :size="14" aria-hidden="true"><Loading /></ElIcon
            >正在更新，显示上次查询结果
          </p>
          <ElAlert
            type="error"
            :closable="false"
            v-else-if="data && error"
            class="record-update-error"
            role="alert"
          >
            更新失败，显示上次查询结果：{{ error }}
            <ElButton text size="small" @click="load()">重新读取</ElButton>
          </ElAlert>
        </template>
        <ElTable
          :data="data?.records ?? []"
          row-key="cycle_id"
          class="history-table"
          aria-label="周期记录表"
        >
          <!-- 序号 72px、摘要 340px 固定，其余列用最小宽度均分剩余空间。 -->
          <ElTableColumn label="序号" width="72" class-name="history-row-number">
            <template #default="{ $index }">{{
              ((data?.page ?? 1) - 1) * (data?.page_size ?? 20) + $index + 1
            }}</template>
          </ElTableColumn>
          <ElTableColumn
            prop="machine_name"
            label="机器"
            min-width="120"
            show-overflow-tooltip
            class-name="history-machine-name"
          />
          <ElTableColumn label="时间" min-width="120" show-overflow-tooltip>
            <template #default="{ row: item }"
              ><time>{{ formatDate(item.finish_time) }}</time></template
            >
          </ElTableColumn>
          <ElTableColumn
            label="OCR 结果摘要"
            width="340"
            show-overflow-tooltip
            class-name="history-record-summary"
          >
            <template #default="{ row: item }"
              ><span :title="effectiveLines(item).join('\n')">{{
                summarizeRecord(item)
              }}</span></template
            >
          </ElTableColumn>
          <ElTableColumn
            label="最终频率"
            min-width="120"
            align="right"
            class-name="history-frequency"
          >
            <template #default="{ row: item }"
              ><span>{{ formatFrequency(item.final_frequency_hz) }}</span
              ><span v-if="item.final_frequency_hz != null" class="frequency-unit"> Hz</span></template
            >
          </ElTableColumn>
          <ElTableColumn label="状态" min-width="120" align="center" class-name="history-status">
            <template #default="{ row: item }"
              ><ElTag
                disable-transitions
                :type="
                  reviewStatus(item) === 'normal'
                    ? 'success'
                    : reviewStatus(item) === 'pending'
                      ? 'warning'
                      : 'primary'
                "
                effect="light"
                >{{ reviewLabels[reviewStatus(item)] }}</ElTag
              ></template
            >
          </ElTableColumn>
          <ElTableColumn label="操作" min-width="120" fixed="right" align="center">
            <template #default="{ row: item }"
              ><ElButton
                text
                type="primary"
                :icon="View"
                class="history-view-button"
                :aria-label="`查看周期 ${item.cycle_id}`"
                :disabled="loading || stale"
                @click="selectedId = item.cycle_id"
                >查看</ElButton
            ></template>
          </ElTableColumn>
          <template #empty
            ><StatePanel
              :loading="loading && !data"
              :error="data ? '' : error"
              :empty="Boolean(data && !data.records.length)"
              :title="stale ? '上次查询没有历史记录' : '当前条件下没有历史记录'"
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
          <div v-else class="pagination history-record-count">— 条记录</div>
        </template>
      </ResultsRegion>
      </section>
    </section>
    <ElDialog
      append-to-body
      destroy-on-close
      align-center
      :model-value="Boolean(selectedId)"
      title="周期详情"
      class="history-record-dialog"
      @update:model-value="!$event && (selectedId = '')"
    >
      <template #header="{ titleId, titleClass }"
        ><div class="dialog-heading">
          <h2 :id="titleId" :class="titleClass">周期详情</h2>
          <ElTag
            disable-transitions
            class="history-detail-status"
            v-if="record"
            :type="
              reviewStatus(record) === 'normal'
                ? 'success'
                : reviewStatus(record) === 'pending'
                  ? 'warning'
                  : 'primary'
            "
            >{{ reviewLabels[reviewStatus(record)] }}</ElTag
          >
        </div>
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
        <p v-if="record && detail.loading.value" class="record-update-feedback" role="status">
          <ElIcon class="is-loading" :size="14" aria-hidden="true"><Loading /></ElIcon
          >正在更新记录详情
        </p>
        <ElAlert
          type="error"
          :closable="false"
          v-if="record && detail.error.value"
          role="alert"
          :title="`详情更新失败，显示上次读取结果：${detail.error.value}`"
        >
          <ElButton text size="small" @click="readDetail">重新读取</ElButton>
        </ElAlert>
        <ElAlert
          type="success"
          :closable="false"
          show-icon
          v-if="saveMessage"
          role="status"
          :title="saveMessage"
        />
        <template v-if="record">
          <section class="history-detail-summary" aria-label="周期概况">
            <div class="history-detail-metrics">
              <div class="history-detail-metric">
                <ElIcon class="history-detail-metric-icon" :size="17"><Postcard /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>机器编号</span>
                  <strong>{{ record.machine_name }}</strong>
                </div>
              </div>
              <div class="history-detail-metric">
                <ElIcon class="history-detail-metric-icon" :size="17"><Clock /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>开始时间</span>
                  <time>{{ formatDate(record.start_time) }}</time>
                </div>
              </div>
              <div class="history-detail-metric">
                <ElIcon class="history-detail-metric-icon" :size="17"><Clock /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>完成时间</span>
                  <time>{{ formatDate(record.finish_time) }}</time>
                </div>
              </div>
              <div class="history-detail-metric">
                <ElIcon class="history-detail-metric-icon" :size="17"><DataLine /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>最终频率</span>
                  <strong class="history-detail-frequency"
                    >{{ formatFrequency(record.final_frequency_hz)
                    }}<template v-if="record.final_frequency_hz != null"> Hz</template></strong
                  >
                </div>
              </div>
            </div>
            <ElAlert
              v-if="record.needs_review"
              type="warning"
              :closable="false"
              show-icon
              class="history-reason-alert"
              :title="`复核原因：${record.review_reason || '--'}`"
            />
          </section>
          <div class="history-detail-columns">
            <EvidenceViewer
              :key="`${record.cycle_id}-${record.reviewed_at || 'pending'}-${record.evidence_cleanup_pending || false}-${record.evidence_cleanup_failed_count || 0}`"
              :cycle-id="record.cycle_id"
              :selectable="Boolean(pending) && !saving"
              v-model:selected-image-ids="selectedEvidenceImageIds"
              @status="updateEvidenceStatus"
              compact
              detail
            />
            <div class="history-detail-side">
              <section class="history-result-panel history-original-result">
                <div class="history-result-heading">
                  <span class="history-result-title"
                    ><ElIcon :size="15"><Document /></ElIcon>OCR 识别结果</span
                  >
                  <ElButton
                    text
                    type="primary"
                    size="small"
                    :loading="ocrCopying"
                    :disabled="ocrCopying"
                    @click="copyOcrText"
                    ><ElIcon><CopyDocument /></ElIcon>复制</ElButton
                  >
                </div>
                <p class="history-result-text">
                  {{ record.recognized_lines.join('\n') || '--' }}
                </p>
                <p v-if="ocrCopyMessage" class="history-copy-feedback" role="status">
                  {{ ocrCopyMessage }}
                </p>
                <p v-if="ocrCopyError" class="history-copy-error" role="alert">
                  {{ ocrCopyError }}
                </p>
              </section>
              <section v-if="record.reviewed_at" class="history-result-panel history-final-result">
                <div class="history-result-heading">
                  <span class="history-result-title">人工最终结果</span>
                  <ElTag disable-transitions type="success" size="small" effect="light"
                    >已确认</ElTag
                  >
                </div>
                <p class="history-result-text">{{ effectiveLines(record).join('\n') || '--' }}</p>
              </section>
              <section v-if="pending && draft" class="history-result-panel history-review-card">
                <div
                  class="history-review-editor"
                  role="group"
                  aria-labelledby="history-review-title"
                  :aria-busy="saving"
                >
                  <div class="history-result-heading">
                    <span class="history-result-title" id="history-review-title"
                      ><ElIcon :size="15"><EditPen /></ElIcon>人工复核</span
                    >
                    <span class="history-review-hint">可修改</span>
                  </div>
                  <ElInput
                    type="textarea"
                    :rows="6"
                    id="history-review-text"
                    v-model="draft.text"
                    :disabled="saving"
                    spellcheck="false"
                    placeholder="输入已核实的文字"
                  />
                  <div class="history-review-counter">
                    <span>每行一条，可根据证据图片修正。</span>
                    <span>{{ reviewLineCount }} 行</span>
                  </div>
                  <ElAlert
                    type="info"
                    :closable="false"
                    show-icon
                    title="完成复核时，必须至少选择一张证据图片。未选中的图片将在确认后删除。"
                  />
                  <ElAlert
                    type="error"
                    :closable="false"
                    v-if="saveError"
                    role="alert"
                    :title="saveError"
                  />
                  <p v-if="!evidenceReady" class="muted">
                    证据图片列表尚未成功加载或没有可选择的图片，无法完成复核。
                  </p>
                </div>
              </section>
              <ElAlert
                v-if="cleanupError || record.evidence_cleanup_pending"
                type="warning"
                :closable="false"
                show-icon
                class="history-cleanup-warning"
                role="alert"
                :title="cleanupWarning"
              >
                <ElButton
                  text
                  :loading="cleanupRetrying"
                  :disabled="cleanupRetrying"
                  @click="retryCleanup"
                  >重新清理</ElButton
                >
              </ElAlert>
              <ElCollapse class="history-detail-identifiers" aria-label="更多信息">
                <ElCollapseItem title="更多信息" name="more">
                  <ElDescriptions :column="1" size="small" aria-label="记录信息">
                    <ElDescriptionsItem label="周期编号">
                      <div class="history-identifier-value">
                        <span>{{ record.cycle_id }}</span>
                        <ElButton
                          text
                          circle
                          :icon="CopyDocument"
                          aria-label="复制周期编号"
                          :loading="copying"
                          :disabled="copying"
                          :aria-busy="copying"
                          @click="copyCycleId"
                        />
                      </div>
                    </ElDescriptionsItem>
                    <ElDescriptionsItem v-if="record.reviewed_at" label="复核时间">{{
                      formatDate(record.reviewed_at)
                    }}</ElDescriptionsItem>
                    <ElDescriptionsItem label="证据目录">
                      <div class="history-identifier-value">
                        <span>{{ record.evidence_directory || '--' }}</span>
                      </div>
                    </ElDescriptionsItem>
                  </ElDescriptions>
                  <ElAlert
                    type="success"
                    :closable="false"
                    show-icon
                    v-if="copyMessage"
                    role="status"
                    :title="copyMessage"
                  />
                  <ElAlert
                    type="error"
                    :closable="false"
                    v-if="copyError"
                    role="alert"
                    :title="copyError"
                  />
                </ElCollapseItem>
              </ElCollapse>
            </div>
          </div>
        </template>
      </div>
      <template #footer>
        <div class="dialog-actions history-detail-actions">
          <ElButton @click="selectedId = ''">关闭</ElButton>
          <div v-if="record && pending && draft" class="history-review-actions">
            <ElButton
              type="primary"
              :loading="saving"
              :aria-busy="saving"
              :disabled="saving || !evidenceReady || !retainedCount"
              @click="openReviewConfirmation"
            >
              {{ saving ? (refreshingReview ? '正在更新' : '正在保存') : '完成复核' }}
            </ElButton>
          </div>
        </div>
      </template>
    </ElDialog>
    <ElDialog
      v-model="confirmVisible"
      title="确认完成复核？"
      width="min(520px, calc(100vw - 40px))"
      append-to-body
      align-center
      class="history-review-confirmation"
    >
      <div class="review-confirm-warning">
        <ElIcon :size="20"><WarningFilled /></ElIcon>
        <span
          >确认复核完成后，系统将保留已选中的证据图片，未选中的图片将被永久删除，且无法恢复。</span
        >
      </div>
      <div class="review-confirm-counters">
        <div class="review-confirm-counter">
          <span>本周期图片</span>
          <strong>{{ evidenceCount ?? 0 }}<small>张</small></strong>
        </div>
        <div class="review-confirm-counter keep">
          <span>保留图片</span>
          <strong>{{ confirmSelectedImageIds.length }}<small>张</small></strong>
        </div>
        <div class="review-confirm-counter drop">
          <span>删除图片</span>
          <strong
            >{{ Math.max(0, (evidenceCount || 0) - confirmSelectedImageIds.length)
            }}<small>张</small></strong
          >
        </div>
      </div>
      <p v-if="evidenceCount === confirmSelectedImageIds.length" class="review-confirm-note">
        <ElIcon :size="15"><CircleCheckFilled /></ElIcon>
        <span>本次将保留全部证据图片，不会删除图片。</span>
      </p>
      <template #footer>
        <ElButton @click="confirmVisible = false">取消</ElButton>
        <ElButton
          :type="evidenceCount === confirmSelectedImageIds.length ? 'primary' : 'danger'"
          :disabled="saving || !confirmSelectedImageIds.length"
          @click="completeReview"
        >
          {{ evidenceCount === confirmSelectedImageIds.length ? '确认完成复核' : '确认完成并删除' }}
        </ElButton>
      </template>
    </ElDialog>
  </div>
</template>

<style scoped>
/* 表格通用样式见 style.css 的列表页表格规则，这里只保留历史记录专有样式。 */
.history-results :deep(.history-row-number .cell),
.history-results :deep(.history-machine-name .cell),
.history-results :deep(.history-frequency .cell) {
  font-variant-numeric: tabular-nums;
}
.history-results :deep(.history-record-summary .cell) {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.history-results :deep(.history-frequency .cell) {
  color: var(--el-text-color-primary);
  font-weight: 600;
}
.history-results :deep(.history-frequency .frequency-unit) {
  color: var(--el-text-color-secondary);
  font-size: 11px;
  font-weight: 400;
}
.history-results :deep(.history-status .el-tag) {
  border: 0;
  border-radius: 999px;
  height: 22px;
  line-height: 20px;
  font-size: 12px;
}
.history-results :deep(.history-status .el-tag::before) {
  width: 5px;
  height: 5px;
  margin-right: 5px;
  border-radius: 50%;
  background: currentcolor;
  content: '';
}
.history-results :deep(.history-view-button) {
  height: 22px;
  min-height: 22px;
  padding: 1px 8px;
}
/* 详情标题和底部操作固定，卡片正文在同一区域滚动。 */
:global(.el-dialog.history-record-dialog) {
  width: min(1180px, calc(100vw - 40px));
  height: min(880px, 90dvh);
  max-height: 90dvh;
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 24px;
  overflow: hidden;
}
:global(.history-record-dialog .el-dialog__header) {
  align-items: center;
  gap: 12px;
  margin-bottom: 0;
  flex: none;
}
:global(.history-record-dialog .el-dialog__header > div:first-child) {
  margin-right: auto;
}
:global(.history-record-dialog .el-dialog__body) {
  display: flex;
  flex-direction: column;
  min-height: 0;
  flex: 1;
  overflow: hidden;
}
.history-detail-status {
  flex: none;
}
/* 整个详情只有一个滚动区域，左右两栏在同一行内顶部对齐。 */
.history-detail-scroll {
  min-height: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 14px;
  overflow-y: auto;
  padding-right: 8px;
}
.history-detail-scroll > * {
  flex-shrink: 0;
}
.history-detail-columns {
  display: grid;
  grid-template-columns: minmax(0, 1.05fr) minmax(0, 1fr);
  align-items: start;
  gap: 20px;
}
.history-detail-side {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
/* 概况卡片用图标区分字段，频率使用主题色突出。 */
.history-detail-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  grid-auto-rows: 1fr;
  gap: 12px;
}
.history-detail-metric {
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 14px 16px;
  border-radius: 10px;
  background: var(--el-fill-color-light);
}
.history-detail-metric-icon {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 8px;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}
.history-detail-metric-text {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.history-detail-metric span {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.history-detail-metric strong,
.history-detail-metric time {
  color: var(--el-text-color-primary);
  font-size: 15px;
  font-weight: 600;
  overflow-wrap: anywhere;
  white-space: normal;
}
.history-reason-alert {
  margin-top: 12px;
}
.history-reason-alert :deep(.el-alert__title) {
  font-size: 13px;
  font-weight: 500;
}
.history-detail-metric .history-detail-frequency {
  color: var(--el-color-primary);
}
/* 结果区域只保留标题和内容底色，避免卡片层层嵌套。 */
.history-result-panel {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.history-result-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.history-result-title {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--el-text-color-primary);
  font-size: 13px;
  font-weight: 600;
}
.history-result-text {
  margin: 0;
  padding: 12px 14px;
  border-radius: 8px;
  color: var(--el-text-color-regular);
  background: var(--el-fill-color-light);
  font-size: 13px;
  line-height: 1.7;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.history-final-result .history-result-text {
  color: var(--el-text-color-primary);
  background: var(--el-color-primary-light-9);
}
.history-copy-feedback,
.history-copy-error {
  margin: 0;
  font-size: 12px;
}
.history-copy-feedback {
  color: var(--el-color-success);
}
.history-copy-error {
  color: var(--el-color-danger);
}
.history-review-hint {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.history-review-editor {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.history-review-editor :deep(textarea) {
  min-height: 132px;
  line-height: 1.8;
}
.history-review-counter {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
/* 更多信息折叠行把复制按钮贴到行尾。 */
.history-detail-identifiers :deep(.el-collapse-item__header) {
  height: 42px;
  color: var(--el-text-color-primary);
  font-size: 14px;
  font-weight: 600;
}
.history-detail-identifiers :deep(.el-collapse-item__content) {
  padding-bottom: 6px;
}
.history-detail-identifiers :deep(.el-descriptions__body) {
  background: transparent;
}
.history-detail-identifiers :deep(.el-descriptions__cell) {
  vertical-align: middle;
}
.history-identifier-value {
  display: flex;
  align-items: center;
  gap: 6px;
  overflow-wrap: anywhere;
}
.history-identifier-value > span {
  min-width: 0;
}
.history-identifier-value .el-button {
  margin-left: auto;
  flex: none;
}
/* 底部操作区分隔线对齐内容区，按钮间距沿用组件库设置。 */
.history-detail-actions {
  flex: none;
  margin: 0;
  padding: 14px 0 0;
  border-top: 1px solid var(--line);
}
.history-detail-actions .history-review-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.history-detail-actions .history-review-actions .el-button + .el-button {
  margin-left: 0;
}
/* 二次确认弹窗用警告条和数量卡片说明删除范围。 */
.review-confirm-warning {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--el-color-warning-light-9);
  color: var(--el-color-warning-dark-2);
  font-size: 13px;
  line-height: 1.7;
}
.review-confirm-warning .el-icon {
  flex: none;
  margin-top: 3px;
  color: var(--el-color-warning);
}
.review-confirm-counters {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin-top: 14px;
}
.review-confirm-counter {
  min-width: 0;
  padding: 12px 8px;
  border-radius: 10px;
  background: var(--el-fill-color-light);
  text-align: center;
}
.review-confirm-counter span {
  display: block;
  margin-bottom: 4px;
  color: var(--muted);
  font-size: 12px;
}
.review-confirm-counter strong {
  color: var(--el-text-color-primary);
  font-size: 22px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.review-confirm-counter small {
  margin-left: 3px;
  color: var(--muted);
  font-size: 12px;
  font-weight: 400;
}
.review-confirm-counter.keep strong {
  color: var(--el-color-success);
}
.review-confirm-counter.drop strong {
  color: var(--el-color-danger);
}
.review-confirm-note {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 12px 0 0;
  color: var(--el-color-success);
  font-size: 12px;
}
:global(.history-review-confirmation .el-dialog__footer) {
  padding-top: 14px;
  border-top: 1px solid var(--line);
}
/* 概况卡片随窗口缩窄切换列数。 */
@media (max-width: 1200px) {
  .history-detail-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@media (max-width: 900px) {
  .history-detail-columns {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media (max-width: 600px) {
  :global(.el-dialog.history-record-dialog) {
    padding: 18px;
    height: calc(100dvh - 40px);
  }
  .history-detail-metrics {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
