<script setup lang="ts">
import { computed, onDeactivated, reactive, ref, watch } from 'vue'
import {
  ArrowLeft,
  ArrowRight,
  CircleCheckFilled,
  Clock,
  CopyDocument,
  DataLine,
  Document,
  EditPen,
  Loading,
  Minus,
  Plus,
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
import {
  buildDetailOcrGroups,
  buildRecordSummary,
  getMachineToneIndex,
} from '../lib/historySummary'
import { computeCycleDurationSec } from '../lib/ocrSlots'
import {
  textLengthOptions,
  type CycleRecord,
  type ReviewItem,
  type ReviewResult,
} from '../lib/types'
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
  selectReviewStatus,
  reset,
} = useRecords()

const selectedId = ref('')
const detail = useRequest<{ record: CycleRecord | null }>()
const record = computed(() => detail.data.value?.record)

/** 人工复核按位数分区保存的输入草稿。 */
interface ReviewDraft {
  longText: string
  eightTexts: string[]
  threeText: string
  twoText: string
  initialized: boolean
}

const drafts = reactive<Record<string, ReviewDraft>>({})
const saving = ref(false)
const refreshingReview = ref(false)
const saveError = ref('')
const saveMessage = ref('')
const cleanupError = ref('')
const cleanupRetrying = ref(false)
const confirmVisible = ref(false)
const confirmItems = ref<ReviewItem[]>([])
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
const reviewAttempted = ref(false)
const pending = computed(() => record.value && reviewStatus(record.value) === 'pending')
const retainedCount = computed(() => selectedEvidenceImageIds.value.length)

// 点击完成复核后再显示各输入项的错误。
const reviewErrors = computed(() =>
  draft.value && reviewAttempted.value
    ? getReviewFieldErrors(draft.value)
    : { longText: '', eightTexts: [] as string[], threeText: '', twoText: '' },
)

const reviewIsValid = computed(() => {
  const errors = reviewErrors.value
  return Boolean(
    draft.value &&
    !errors.longText &&
    !errors.threeText &&
    !errors.twoText &&
    errors.eightTexts.every((message) => !message) &&
    !reviewSummary.value,
  )
})

// 提交时检查最终非空条目的数量上限。
const reviewSummary = computed(() => {
  const current = draft.value
  if (!current || !reviewAttempted.value) return ''
  const filledCount = current.eightTexts.filter((text) => text.trim()).length
  return filledCount > 10 ? '8位文字最多允许10条' : ''
})

const evidenceReady = computed(
  () =>
    evidenceState.value === 'available' && evidenceCount.value != null && evidenceCount.value > 0,
)

const pageRecords = computed(() => data.value?.records ?? [])
const historyRowCount = computed(() => pageRecords.value.length)
const { resultsContainer } = usePagedTableRowHeight(historyRowCount, revision, '.history-table')

// 详情弹窗内计算当前页相邻记录与下一条待复核记录。
const selectedRecordIndex = computed(() =>
  pageRecords.value.findIndex((item) => item.cycle_id === selectedId.value),
)
const previousPageRecord = computed(() =>
  selectedRecordIndex.value > 0 ? pageRecords.value[selectedRecordIndex.value - 1] : null,
)
const nextPageRecord = computed(() =>
  selectedRecordIndex.value >= 0 && selectedRecordIndex.value < pageRecords.value.length - 1
    ? pageRecords.value[selectedRecordIndex.value + 1]
    : null,
)
const nextPendingPageRecord = computed(() => {
  if (!pageRecords.value.length) return null
  const startIndex = selectedRecordIndex.value >= 0 ? selectedRecordIndex.value + 1 : 0
  for (let offset = 0; offset < pageRecords.value.length; offset += 1) {
    const candidate = pageRecords.value[(startIndex + offset) % pageRecords.value.length]
    if (
      candidate &&
      candidate.cycle_id !== selectedId.value &&
      reviewStatus(candidate) === 'pending'
    ) {
      return candidate
    }
  }
  return null
})

// 为当前详情整理周期耗时与结构化分槽 OCR 对比数据。
const detailDurationText = computed(() => {
  if (!record.value) return ''
  const durationSec = computeCycleDurationSec(record.value.start_time, record.value.finish_time)
  return durationSec == null ? '' : `${durationSec.toFixed(1)}s`
})

const originalOcrGroups = computed(() => {
  if (!record.value) return []
  return buildDetailOcrGroups(record.value.recognized_lines, record.value.recognized_items, {
    includeMissing: true,
  })
})

const finalOcrGroups = computed(() => {
  if (!record.value || !record.value.reviewed_at) return []
  const items =
    record.value.reviewed_lines === null
      ? record.value.recognized_items
      : record.value.reviewed_items
  return buildDetailOcrGroups(effectiveLines(record.value), items, {
    includeMissing: false,
    baselineGroups: originalOcrGroups.value,
  })
})

function getTextLengthLabel(length: string) {
  return textLengthOptions.find((option) => option.value === length)?.label ?? `${length} 位`
}

// 为待复核表格行附加柔和的视觉提醒类名。
function getHistoryRowClass({ row }: { row: CycleRecord }) {
  return reviewStatus(row) === 'pending' ? 'history-row-pending' : ''
}

// 在列表非阻塞状态下打开指定周期详情。
function openRecordDetail(cycleId: string) {
  if (loading.value || stale.value) return
  selectedId.value = cycleId
}

// 弹窗内切换到本页上一条、下一条或下一条待复核记录。
function switchDetailRecord(cycleId: string) {
  if (saving.value || !cycleId) return
  selectedId.value = cycleId
}

// 单击整行快速打开周期详情。
function handleRowClick(row: CycleRecord) {
  openRecordDetail(row.cycle_id)
}

/**
 * 检查一条复核文字的位数。
 * Args:
 *   value: 输入内容；label: 位数标签；lengthHint: 位数要求说明；isCorrectLength: 位数是否合格。
 * Returns:
 *   '' // 内容合格，不需要提示
 *   '' // 空输入项不提交
 *   '2位文字需要最多 2 个字符' // 超过最大长度
 */
function getReviewTextError(
  value: string,
  label: string,
  lengthHint: string,
  isCorrectLength: (length: number) => boolean,
) {
  const text = value.replace(/\s/g, '').toUpperCase()
  if (!text) return ''
  return isCorrectLength(value.length) && isCorrectLength(text.length)
    ? ''
    : `${label}需要${lengthHint}`
}

/**
 * 按位数规则检查复核草稿的每个输入框。
 * Args: value: 当前周期的复核草稿。
 * Returns:
 *   { longText: '', eightTexts: ['', ''], threeText: '', twoText: '' } // 全部合格，没有提示
 */
function getReviewFieldErrors(value: ReviewDraft) {
  return {
    longText: getReviewTextError(value.longText, '>8位文字', '超过 8 位', (length) => length > 8),
    eightTexts: value.eightTexts.map((text) =>
      getReviewTextError(text, '8位文字', '最多 8 个字符', (length) => length <= 8),
    ),
    threeText: getReviewTextError(
      value.threeText,
      '3位文字',
      '最多 3 个字符',
      (length) => length <= 3,
    ),
    twoText: getReviewTextError(value.twoText, '2位文字', '最多 2 个字符', (length) => length <= 2),
  }
}

/**
 * 建立尚未填入识别文字的复核草稿。
 * Args: 无。
 * Returns:
 *   ReviewDraft // initialized 为 false，等待详情读取后填入文字
 */
function createEmptyReviewDraft(): ReviewDraft {
  return { longText: '', eightTexts: [''], threeText: '', twoText: '', initialized: false }
}

/**
 * 把已有文字按位数分到各输入区域。
 * Args: lines: 待复核周期的正式识别文字。
 * Returns:
 *   ReviewDraft // 每个位数区域已填充，8 位至少保留一条输入框
 */
function createReviewDraft(lines: string[]): ReviewDraft {
  const value: ReviewDraft = {
    longText: '',
    eightTexts: [],
    threeText: '',
    twoText: '',
    initialized: true,
  }
  lines.forEach((line) => {
    // 单条区域只接住第一条文字，其余文字落到 8 位区域等待人工修正。
    if (line.length > 8 && !value.longText) value.longText = line
    else if (line.length === 3 && !value.threeText) value.threeText = line
    else if (line.length === 2 && !value.twoText) value.twoText = line
    else if (value.eightTexts.length < 10) value.eightTexts.push(line)
  })
  if (!value.eightTexts.length) value.eightTexts.push('')
  return value
}

/**
 * 按输入区域为每条人工文字附上类别。
 * Args: value: 当前周期的复核草稿。
 * Returns: ReviewItem[] // 按 >8、8、3、2 位顺序提交类别和文字
 */
function buildReviewItems(value: ReviewDraft): ReviewItem[] {
  const items: ReviewItem[] = [
    { category: '>8', text: value.longText },
    ...value.eightTexts.map((text): ReviewItem => ({ category: '8', text })),
    { category: '3', text: value.threeText },
    { category: '2', text: value.twoText },
  ]
  return items.filter((item) => item.text.trim())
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
    tags.push({
      key: 'machine',
      label: `机器：${machine?.machine_name ?? applied.value.machine_id}`,
    })
  }
  if (applied.value.review_status) {
    tags.push({
      key: 'review-status',
      label: `复核：${reviewLabels[applied.value.review_status] ?? applied.value.review_status}`,
    })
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
  reviewAttempted.value = false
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
    drafts[id] ??= createEmptyReviewDraft()
    void readDetail()
  }
})

watch(record, (value) => {
  // 待复核记录只用原 OCR 初始化一次草稿。
  if (value && pending.value && drafts[value.cycle_id] && !drafts[value.cycle_id].initialized) {
    drafts[value.cycle_id] = createReviewDraft(value.recognized_lines)
  }
})

/** 在 8 位文字区域追加一条空白输入。 */
function addEightTextRow() {
  if (draft.value && draft.value.eightTexts.length < 10) draft.value.eightTexts.push('')
}

/**
 * 删除一条 8 位文字输入。
 * Args: index: 待删除的输入行序号。
 * Returns: 无
 */
function removeEightTextRow(index: number) {
  draft.value?.eightTexts.splice(index, 1)
}

/** 打开最终复核确认弹窗，并固定当前文字和图片选择。 */
function openReviewConfirmation() {
  if (!record.value || !draft.value || !pending.value || saving.value) return
  reviewAttempted.value = true
  // 位数校验未通过时不进入确认流程，提示已经逐项显示在输入框附近。
  if (!reviewIsValid.value) return
  if (!evidenceReady.value) {
    saveError.value = '证据图片列表尚未成功加载，无法完成复核。'
    return
  }
  if (!selectedEvidenceImageIds.value.length) {
    saveError.value = '请至少选择一张留存证据图片。'
    return
  }
  confirmItems.value = buildReviewItems(draft.value)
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
  // 提交前再完整校验一次位数，草稿不合格时不发送请求。
  if (!reviewIsValid.value) {
    confirmVisible.value = false
    return
  }
  const id = record.value.cycle_id
  const currentDetail = detailSequence
  const reviewedItems = confirmItems.value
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
      body: JSON.stringify({ reviewed_items: reviewedItems, selected_image_ids: selectedImageIds }),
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
        @quick-status="selectReviewStatus"
      >
        <template #footer>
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
            class="applied-filter-tags history-applied-tags"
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
        </template>
      </RecordFilters>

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
            :data="pageRecords"
            row-key="cycle_id"
            class="history-table"
            :row-class-name="getHistoryRowClass"
            aria-label="周期记录表"
            @row-click="handleRowClick"
          >
            <ElTableColumn label="序号" width="68" class-name="history-row-number">
              <template #default="{ $index }">{{
                ((data?.page ?? 1) - 1) * (data?.page_size ?? 20) + $index + 1
              }}</template>
            </ElTableColumn>

            <ElTableColumn
              prop="machine_name"
              label="机器"
              min-width="124"
              show-overflow-tooltip
              class-name="history-machine-name"
            >
              <template #default="{ row: item }">
                <span class="history-machine-cell">
                  <span
                    class="history-machine-dot"
                    :class="`tone-${getMachineToneIndex(item.machine_id)}`"
                    aria-hidden="true"
                  />
                  <span class="history-machine-label">{{ item.machine_name }}</span>
                </span>
              </template>
            </ElTableColumn>

            <ElTableColumn
              label="时间"
              min-width="156"
              show-overflow-tooltip
              class-name="history-time"
            >
              <template #default="{ row: item }">
                <time class="mono">{{ formatDate(item.finish_time) }}</time>
              </template>
            </ElTableColumn>

            <ElTableColumn
              label="OCR 结果摘要"
              min-width="340"
              class-name="history-record-summary"
            >
              <template #default="{ row: item }">
                <div
                  v-for="summary in [buildRecordSummary(item)]"
                  :key="item.cycle_id"
                  class="history-ocr-summary"
                  :title="summary.tooltip"
                >
                  <span v-if="summary.mode === 'empty'" class="history-ocr-empty">--</span>
                  <span v-else-if="summary.mode === 'plain'" class="history-ocr-plain">{{
                    summary.plainText
                  }}</span>
                  <template v-else>
                    <span v-if="summary.longText" class="ocr-chip-main mono">{{
                      summary.longText
                    }}</span>
                    <span v-if="summary.code3" class="ocr-chip-meta mono">
                      <small>3位</small>{{ summary.code3 }}
                    </span>
                    <span v-if="summary.code2" class="ocr-chip-meta mono">
                      <small>2位</small>{{ summary.code2 }}
                    </span>
                    <span v-if="summary.serials.length" class="ocr-chip-serial mono">
                      {{ summary.serials[0]
                      }}<small v-if="summary.serials.length > 1"
                        >×{{ summary.serials.length }}</small
                      >
                    </span>
                    <span
                      v-for="missing in summary.missingLabels"
                      :key="missing"
                      class="ocr-chip-missing"
                    >
                      {{ missing }}
                    </span>
                  </template>
                </div>
              </template>
            </ElTableColumn>

            <ElTableColumn
              label="最终频率"
              min-width="116"
              align="right"
              class-name="history-frequency"
            >
              <template #default="{ row: item }">
                <span :class="{ 'history-frequency-missing': item.final_frequency_hz == null }">{{
                  formatFrequency(item.final_frequency_hz)
                }}</span
                ><span v-if="item.final_frequency_hz != null" class="frequency-unit"> Hz</span>
              </template>
            </ElTableColumn>

            <ElTableColumn label="状态" min-width="104" align="center" class-name="history-status">
              <template #default="{ row: item }">
                <ElTag
                  disable-transitions
                  :type="
                    reviewStatus(item) === 'normal'
                      ? 'success'
                      : reviewStatus(item) === 'pending'
                        ? 'warning'
                        : 'primary'
                  "
                  effect="light"
                >
                  {{ reviewLabels[reviewStatus(item)] }}
                </ElTag>
              </template>
            </ElTableColumn>

            <ElTableColumn label="操作" width="108" fixed="right" align="center">
              <template #default="{ row: item }">
                <ElButton
                  v-if="reviewStatus(item) === 'pending'"
                  size="small"
                  type="warning"
                  plain
                  :icon="EditPen"
                  class="history-view-button history-review-cta"
                  :aria-label="`查看周期 ${item.cycle_id}`"
                  :disabled="loading || stale"
                  @click.stop="openRecordDetail(item.cycle_id)"
                >
                  去复核
                </ElButton>
                <ElButton
                  v-else
                  text
                  type="primary"
                  :icon="View"
                  class="history-view-button"
                  :aria-label="`查看周期 ${item.cycle_id}`"
                  :disabled="loading || stale"
                  @click.stop="openRecordDetail(item.cycle_id)"
                >
                  查看
                </ElButton>
              </template>
            </ElTableColumn>

            <template #empty>
              <StatePanel
                :loading="loading && !data"
                :error="data ? '' : error"
                :empty="Boolean(data && !data.records.length)"
                :title="stale ? '上次查询没有历史记录' : '当前条件下没有历史记录'"
                @retry="load()"
              />
            </template>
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
      <template #header="{ titleId, titleClass }">
        <div class="dialog-heading history-detail-heading">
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
          >
            {{ reviewLabels[reviewStatus(record)] }}
          </ElTag>

          <!-- 复核原因紧贴状态标签显示，过长时省略并保留悬停完整说明。 -->
          <p
            v-if="record && record.needs_review"
            class="history-detail-reason"
            :title="`复核原因：${record.review_reason || '--'}`"
          >
            <ElIcon :size="14"><WarningFilled /></ElIcon>
            <span>复核原因：{{ record.review_reason || '--' }}</span>
          </p>

          <!-- 弹窗内快速翻阅当前页的上一条、下一条或下一条待复核记录。 -->
          <div
            v-if="selectedRecordIndex >= 0 && pageRecords.length > 1"
            class="history-detail-pager"
            aria-label="切换周期记录"
          >
            <button
              type="button"
              class="history-pager-btn"
              aria-label="上一条记录"
              :disabled="saving || !previousPageRecord"
              @click="previousPageRecord && switchDetailRecord(previousPageRecord.cycle_id)"
            >
              <ElIcon :size="13"><ArrowLeft /></ElIcon>
              <span>上一条</span>
            </button>
            <span class="history-pager-index mono"
              >{{ selectedRecordIndex + 1 }} / {{ pageRecords.length }}</span
            >
            <button
              type="button"
              class="history-pager-btn"
              aria-label="下一条记录"
              :disabled="saving || !nextPageRecord"
              @click="nextPageRecord && switchDetailRecord(nextPageRecord.cycle_id)"
            >
              <span>下一条</span>
              <ElIcon :size="13"><ArrowRight /></ElIcon>
            </button>
            <button
              v-if="nextPendingPageRecord"
              type="button"
              class="history-pager-btn history-pager-pending"
              :disabled="saving"
              @click="switchDetailRecord(nextPendingPageRecord.cycle_id)"
            >
              下一条待复核
            </button>
          </div>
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
          <!-- 顶部紧凑检验单抬头：一行排开机台、时间、耗时与最终频率读数。 -->
          <section class="history-detail-summary" aria-label="周期概况">
            <div class="history-detail-metrics">
              <div class="history-detail-metric">
                <ElIcon class="history-detail-metric-icon" :size="15"><Postcard /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>机器编号</span>
                  <strong>{{ record.machine_name }}</strong>
                </div>
              </div>
              <div class="history-detail-metric">
                <ElIcon class="history-detail-metric-icon" :size="15"><Clock /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>开始时间</span>
                  <time class="mono">{{ formatDate(record.start_time) }}</time>
                </div>
              </div>
              <div class="history-detail-metric">
                <ElIcon class="history-detail-metric-icon" :size="15"><Clock /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>完成时间</span>
                  <div class="history-detail-time-row">
                    <time class="mono">{{ formatDate(record.finish_time) }}</time>
                    <em v-if="detailDurationText" class="history-detail-duration mono">{{
                      detailDurationText
                    }}</em>
                  </div>
                </div>
              </div>
              <div class="history-detail-metric history-detail-metric-freq">
                <ElIcon class="history-detail-metric-icon" :size="15"><DataLine /></ElIcon>
                <div class="history-detail-metric-text">
                  <span>最终频率</span>
                  <strong class="history-detail-frequency mono"
                    >{{ formatFrequency(record.final_frequency_hz)
                    }}<template v-if="record.final_frequency_hz != null"> Hz</template></strong
                  >
                </div>
              </div>
            </div>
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
              <!-- 分槽结构化展示 OCR 原文，缺失项以浅琥珀高亮标出。 -->
              <section class="history-result-panel history-original-result">
                <div class="history-result-heading">
                  <span class="history-result-title">
                    <ElIcon :size="15"><Document /></ElIcon>OCR 识别结果
                  </span>
                  <ElButton
                    text
                    type="primary"
                    size="small"
                    :loading="ocrCopying"
                    :disabled="ocrCopying"
                    @click="copyOcrText"
                  >
                    <ElIcon><CopyDocument /></ElIcon>复制
                  </ElButton>
                </div>
                <div class="history-slot-box history-result-text">
                  <div
                    v-for="group in originalOcrGroups"
                    :key="group.category"
                    class="history-slot-row"
                  >
                    <span v-if="group.badge" class="history-slot-badge mono">{{
                      group.badge
                    }}</span>
                    <div class="history-slot-values">
                      <span
                        v-for="(entry, entryIndex) in group.entries"
                        :key="`${group.category}-${entryIndex}`"
                        class="history-slot-value mono"
                        :class="{ 'is-missing': entry.missing }"
                      >
                        {{ entry.text }}
                      </span>
                    </div>
                  </div>
                </div>
                <p v-if="ocrCopyMessage" class="history-copy-feedback" role="status">
                  {{ ocrCopyMessage }}
                </p>
                <p v-if="ocrCopyError" class="history-copy-error" role="alert">
                  {{ ocrCopyError }}
                </p>
              </section>

              <!-- 已复核记录展示人工最终结果，并高亮相对 OCR 原文修改或补全的槽位。 -->
              <section v-if="record.reviewed_at" class="history-result-panel history-final-result">
                <div class="history-result-heading">
                  <span class="history-result-title">人工最终结果</span>
                  <ElTag disable-transitions type="success" size="small" effect="light">
                    已确认
                  </ElTag>
                </div>
                <div class="history-slot-box history-result-text">
                  <template v-if="finalOcrGroups.length">
                    <div
                      v-for="group in finalOcrGroups"
                      :key="group.category"
                      class="history-slot-row"
                    >
                      <span v-if="group.badge" class="history-slot-badge mono">{{
                        group.badge
                      }}</span>
                      <div class="history-slot-values">
                        <span
                          v-for="(entry, entryIndex) in group.entries"
                          :key="`${group.category}-${entryIndex}`"
                          class="history-slot-value mono"
                          :class="{ 'is-changed': entry.changed }"
                        >
                          {{ entry.text }}
                          <small v-if="entry.changed" class="history-slot-diff-tag">已改</small>
                        </span>
                      </div>
                    </div>
                  </template>
                  <span v-else class="history-ocr-empty">--</span>
                </div>
              </section>

              <!-- 待复核记录提供四段位等宽输入表单。 -->
              <section v-if="pending && draft" class="history-result-panel history-review-card">
                <div
                  class="history-review-editor"
                  role="group"
                  aria-labelledby="history-review-title"
                  :aria-busy="saving"
                >
                  <div class="history-result-heading">
                    <span class="history-result-title" id="history-review-title">
                      <ElIcon :size="15"><EditPen /></ElIcon>人工复核
                    </span>
                    <span class="history-review-hint">对照左侧原图校对后提交</span>
                  </div>

                  <div class="history-review-field">
                    <label class="history-review-label" for="history-review-long-text"
                      >&gt;8位文字</label
                    >
                    <div class="history-review-controls">
                      <ElInput
                        id="history-review-long-text"
                        v-model="draft.longText"
                        aria-label=">8位文字"
                        class="history-mono-input"
                        :class="reviewErrors.longText ? 'history-review-invalid' : ''"
                        :disabled="saving"
                        placeholder="请输入>8位文字"
                        spellcheck="false"
                      >
                        <template v-if="reviewErrors.longText" #suffix>
                          <ElIcon class="history-review-invalid-icon"><WarningFilled /></ElIcon>
                        </template>
                      </ElInput>
                      <p v-if="reviewErrors.longText" class="history-review-error" role="alert">
                        {{ reviewErrors.longText }}
                      </p>
                    </div>
                  </div>

                  <div class="history-review-field">
                    <span class="history-review-label">8位文字</span>
                    <div class="history-review-controls">
                      <template v-for="(eightText, index) in draft.eightTexts" :key="index">
                        <div class="history-review-line">
                          <ElInput
                            :model-value="draft.eightTexts[index]"
                            @update:model-value="draft.eightTexts[index] = $event.slice(0, 8)"
                            aria-label="8位文字"
                            maxlength="8"
                            class="history-mono-input"
                            :class="reviewErrors.eightTexts[index] ? 'history-review-invalid' : ''"
                            :disabled="saving"
                            placeholder="请输入8位文字"
                            spellcheck="false"
                          >
                            <template v-if="reviewErrors.eightTexts[index]" #suffix>
                              <ElIcon class="history-review-invalid-icon"><WarningFilled /></ElIcon>
                            </template>
                          </ElInput>
                          <button
                            v-if="draft.eightTexts.length > 1"
                            class="history-review-remove"
                            type="button"
                            aria-label="删除该条8位文字"
                            :disabled="saving"
                            @click="removeEightTextRow(index)"
                          >
                            <ElIcon :size="14"><Minus /></ElIcon>
                          </button>
                        </div>
                        <p
                          v-if="reviewErrors.eightTexts[index]"
                          class="history-review-error"
                          role="alert"
                        >
                          {{ reviewErrors.eightTexts[index] }}
                        </p>
                      </template>
                      <button
                        v-if="draft.eightTexts.length < 10"
                        class="history-review-add"
                        type="button"
                        aria-label="新增8位文字"
                        :disabled="saving"
                        @click="addEightTextRow"
                      >
                        <ElIcon :size="14"><Plus /></ElIcon>
                        <span>新增 8 位文字</span>
                      </button>
                    </div>
                  </div>

                  <div class="history-review-field">
                    <label class="history-review-label" for="history-review-three-text"
                      >3位文字</label
                    >
                    <div class="history-review-controls">
                      <ElInput
                        id="history-review-three-text"
                        :model-value="draft.threeText"
                        @update:model-value="draft.threeText = $event.slice(0, 3)"
                        aria-label="3位文字"
                        maxlength="3"
                        class="history-mono-input"
                        :class="reviewErrors.threeText ? 'history-review-invalid' : ''"
                        :disabled="saving"
                        placeholder="请输入3位文字"
                        spellcheck="false"
                      >
                        <template v-if="reviewErrors.threeText" #suffix>
                          <ElIcon class="history-review-invalid-icon"><WarningFilled /></ElIcon>
                        </template>
                      </ElInput>
                      <p v-if="reviewErrors.threeText" class="history-review-error" role="alert">
                        {{ reviewErrors.threeText }}
                      </p>
                    </div>
                  </div>

                  <div class="history-review-field">
                    <label class="history-review-label" for="history-review-two-text"
                      >2位文字</label
                    >
                    <div class="history-review-controls">
                      <ElInput
                        id="history-review-two-text"
                        :model-value="draft.twoText"
                        @update:model-value="draft.twoText = $event.slice(0, 2)"
                        aria-label="2位文字"
                        maxlength="2"
                        class="history-mono-input"
                        :class="reviewErrors.twoText ? 'history-review-invalid' : ''"
                        :disabled="saving"
                        placeholder="请输入2位文字"
                        spellcheck="false"
                      >
                        <template v-if="reviewErrors.twoText" #suffix>
                          <ElIcon class="history-review-invalid-icon"><WarningFilled /></ElIcon>
                        </template>
                      </ElInput>
                      <p v-if="reviewErrors.twoText" class="history-review-error" role="alert">
                        {{ reviewErrors.twoText }}
                      </p>
                    </div>
                  </div>

                  <ElAlert
                    v-if="reviewSummary"
                    class="history-review-summary"
                    type="info"
                    :closable="false"
                    show-icon
                    :title="reviewSummary"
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
                >
                  重新清理
                </ElButton>
              </ElAlert>

              <ElCollapse class="history-detail-identifiers" aria-label="更多信息">
                <ElCollapseItem title="更多信息" name="more">
                  <ElDescriptions :column="1" size="small" aria-label="记录信息">
                    <ElDescriptionsItem label="周期编号">
                      <div class="history-identifier-value">
                        <span class="mono">{{ record.cycle_id }}</span>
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
                        <span class="mono">{{ record.evidence_directory || '--' }}</span>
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
          <span
            v-if="record && pending && evidenceReady && !retainedCount"
            class="history-retain-reminder"
          >
            请先在左侧选择至少 1 张留存证据图片
          </span>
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
/* 雾灰实验室历史记录页样式，所有颜色均引用主题 CSS 变量。 */
.history-applied-tags {
  padding: 6px 0 0;
  border-top: 1px solid var(--mist-border-soft);
}

.history-results {
  border-color: var(--mist-border);
  border-radius: 10px;
}

.history-results :deep(.history-row-number .cell),
.history-results :deep(.history-time .cell),
.history-results :deep(.history-frequency .cell) {
  font-variant-numeric: tabular-nums;
}

.history-results :deep(.history-row-number .cell) {
  color: var(--el-text-color-placeholder);
  font-size: 12px;
}

.history-results :deep(.el-table__body tr) {
  cursor: pointer;
}

/* 待复核记录在行首以 3px 琥珀色竖条与柔和暖底标记。 */
.history-results :deep(.el-table__body tr.history-row-pending > td.el-table__cell) {
  background: var(--mist-row-pending-bg);
}

.history-results :deep(.el-table__body tr.history-row-pending > td.el-table__cell:first-child) {
  box-shadow: inset 3px 0 0 var(--el-color-warning);
}

.history-results :deep(.el-table__body tr.history-row-pending:hover > td.el-table__cell) {
  background: var(--mist-row-pending-hover);
}

/* 机台名称配稳定圆点色标区分三台及以上设备。 */
.history-machine-cell {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  max-width: 100%;
}

.history-machine-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
  background: var(--mist-machine-tone-0);
}

.history-machine-dot.tone-1 {
  background: var(--mist-machine-tone-1);
}

.history-machine-dot.tone-2 {
  background: var(--mist-machine-tone-2);
}

.history-machine-dot.tone-3 {
  background: var(--mist-machine-tone-3);
}

.history-machine-label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--el-text-color-primary);
  font-weight: 500;
}

/* 结构化 OCR 单行摘要，对齐实时监控四段位视觉语言。 */
.history-results :deep(.history-record-summary .cell) {
  overflow: hidden;
}

.history-ocr-summary {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
}

.history-ocr-empty {
  color: var(--el-text-color-placeholder);
}

.history-ocr-plain {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--el-text-color-primary);
}

.ocr-chip-main {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  color: var(--el-text-color-primary);
  font-size: 12.5px;
  font-weight: 600;
}

.ocr-chip-meta,
.ocr-chip-serial,
.ocr-chip-missing {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex: none;
  height: 20px;
  padding: 0 6px;
  border-radius: 5px;
  font-size: 11.5px;
  line-height: 1;
}

.ocr-chip-meta {
  color: var(--mist-slot-tag-text);
  background: var(--mist-slot-tag-bg);
  border: 1px solid var(--mist-slot-tag-border);
}

.ocr-chip-meta small {
  color: var(--el-text-color-secondary);
  font-size: 10px;
}

.ocr-chip-serial {
  color: var(--el-text-color-regular);
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
}

.ocr-chip-serial small {
  margin-left: 2px;
  color: var(--el-color-primary);
  font-size: 10.5px;
  font-weight: 600;
}

.ocr-chip-missing {
  color: var(--el-color-warning-dark-2);
  background: var(--el-color-warning-light-9);
  border: 1px solid var(--el-color-warning-light-7);
  font-weight: 500;
}

.history-results :deep(.history-frequency .cell) {
  color: var(--el-text-color-primary);
  font-weight: 600;
}

.history-frequency-missing {
  color: var(--el-text-color-placeholder);
  font-weight: 400;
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
  height: 24px;
  min-height: 24px;
  padding: 0 8px;
}

.history-results :deep(.history-review-cta) {
  border-radius: 6px;
  font-weight: 500;
}

/* 详情弹窗布局：固定抬头和底部操作，内容区单栏流畅滚动。 */
:global(.el-dialog.history-record-dialog) {
  width: min(1200px, calc(100vw - 40px));
  height: min(880px, 90dvh);
  max-height: 90dvh;
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 20px 24px;
  overflow: hidden;
}

:global(.history-record-dialog .el-dialog__header) {
  align-items: center;
  gap: 12px;
  margin-bottom: 0;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--mist-border-soft);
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

.history-detail-heading {
  flex: 1;
  min-width: 0;
  flex-wrap: wrap;
}

.history-detail-reason {
  min-width: 0;
  max-width: 340px;
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 0;
  padding: 4px 10px;
  border-radius: 999px;
  color: var(--el-color-warning-dark-2);
  background: var(--el-color-warning-light-9);
  border: 1px solid var(--el-color-warning-light-8);
  font-size: 12px;
  font-weight: 400;
}

.history-detail-reason .el-icon {
  flex: none;
}

.history-detail-reason span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 弹窗顶部上一条 / 下一条连续翻阅器。 */
.history-detail-pager {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-left: auto;
  margin-right: 14px;
}

.history-pager-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid var(--mist-border);
  background: var(--mist-surface);
  color: var(--el-text-color-regular);
  font-size: 12px;
  cursor: pointer;
  transition:
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease,
    color var(--motion-state) ease;
}

.history-pager-btn:hover:not(:disabled) {
  color: var(--el-color-primary);
  border-color: var(--el-color-primary-light-5);
  background: var(--el-color-primary-light-9);
}

.history-pager-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.history-pager-pending {
  margin-left: 4px;
  color: var(--el-color-warning-dark-2);
  background: var(--el-color-warning-light-9);
  border-color: var(--el-color-warning-light-7);
}

.history-pager-pending:hover:not(:disabled) {
  color: var(--el-color-warning-dark-2);
  border-color: var(--el-color-warning);
  background: var(--el-color-warning-light-8);
}

.history-pager-index {
  min-width: 44px;
  text-align: center;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

/* 详情正文滚动区与左右分栏。 */
.history-detail-scroll {
  min-height: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 14px;
  overflow-y: auto;
  padding-right: 6px;
}

.history-detail-scroll > * {
  flex-shrink: 0;
}

.history-detail-columns {
  display: grid;
  grid-template-columns: minmax(0, 1.1fr) minmax(0, 0.95fr);
  align-items: start;
  gap: 20px;
}

.history-detail-side {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* 顶部紧凑检验单抬头：四项指标单行排列并由极淡竖线分隔。 */
.history-detail-summary {
  border-radius: 10px;
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
}

.history-detail-metrics {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.15fr) minmax(0, 1.3fr) minmax(0, 0.9fr);
}

.history-detail-metric {
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
}

.history-detail-metric + .history-detail-metric {
  border-left: 1px solid var(--mist-border-soft);
}

.history-detail-metric-icon {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 7px;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}

.history-detail-metric-text {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.history-detail-metric span {
  color: var(--el-text-color-secondary);
  font-size: 11px;
  line-height: 1.3;
}

.history-detail-metric strong,
.history-detail-metric time {
  color: var(--el-text-color-primary);
  font-size: 13.5px;
  font-weight: 600;
  overflow-wrap: anywhere;
  white-space: normal;
}

.history-detail-time-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.history-detail-duration {
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--mist-slot-tag-bg);
  color: var(--el-text-color-secondary);
  font-size: 11px;
  font-style: normal;
  font-weight: 500;
}

.history-detail-metric .history-detail-frequency {
  color: var(--el-color-primary);
  font-size: 16px;
}

/* 右侧分槽 OCR 展示卡片与人工最终结果差异对比。 */
.history-result-panel {
  display: flex;
  flex-direction: column;
  gap: 8px;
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

.history-slot-box {
  display: flex;
  flex-direction: column;
  gap: 7px;
  padding: 11px 12px;
  border-radius: 9px;
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
}

.history-final-result .history-slot-box {
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary-light-7);
}

.history-slot-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
}

.history-slot-badge {
  flex: none;
  min-width: 34px;
  height: 22px;
  padding: 0 5px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 5px;
  background: var(--mist-slot-tag-bg);
  border: 1px solid var(--mist-slot-tag-border);
  color: var(--mist-slot-tag-text);
  font-size: 11px;
  font-weight: 600;
}

.history-slot-values {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  flex: 1;
  min-width: 0;
}

.history-slot-value {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-height: 22px;
  padding: 2px 8px;
  border-radius: 5px;
  background: var(--mist-surface);
  border: 1px solid var(--mist-border-soft);
  color: var(--el-text-color-primary);
  font-size: 12.5px;
  line-height: 1.4;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.history-slot-value.is-missing {
  color: var(--el-color-warning-dark-2);
  background: var(--el-color-warning-light-9);
  border: 1px dashed var(--el-color-warning-light-5);
}

.history-slot-value.is-changed {
  color: var(--el-color-primary-dark-2);
  background: var(--mist-changed-bg);
  border-color: var(--mist-changed-border);
  font-weight: 600;
}

.history-slot-diff-tag {
  padding: 0 4px;
  border-radius: 3px;
  background: var(--el-color-primary);
  color: var(--el-color-white);
  font-size: 10px;
  font-weight: 500;
  line-height: 1.5;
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

/* 待复核输入卡片突出编辑边界，所有文本输入框使用等宽字体。 */
.history-review-card {
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--mist-surface);
  border: 1px solid var(--el-color-primary-light-7);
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

.history-review-field {
  display: grid;
  grid-template-columns: 62px minmax(0, 1fr);
  column-gap: 10px;
}

.history-review-label {
  color: var(--el-text-color-regular);
  font-size: 12.5px;
  line-height: 32px;
}

.history-review-controls {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.history-mono-input :deep(.el-input__inner) {
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  font-variant-numeric: tabular-nums;
}

.history-review-line {
  display: flex;
  align-items: center;
  gap: 6px;
}

.history-review-line .el-input {
  flex: 1;
  min-width: 0;
}

.history-review-add,
.history-review-remove {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  color: var(--el-color-primary);
  background: transparent;
  cursor: pointer;
}

.history-review-add {
  align-self: flex-start;
  height: 26px;
  padding: 0 8px;
  font-size: 12px;
  border: 1px dashed var(--el-color-primary-light-5);
  background: var(--el-color-primary-light-9);
}

.history-review-remove {
  flex: none;
  width: 24px;
  height: 24px;
  color: var(--el-text-color-secondary);
}

.history-review-add:hover,
.history-review-remove:hover {
  background: var(--el-color-primary-light-8);
}

.history-review-remove:hover {
  color: var(--el-color-danger);
  background: var(--el-color-danger-light-9);
}

.history-review-add:focus-visible,
.history-review-remove:focus-visible {
  outline: 2px solid var(--el-color-primary);
  outline-offset: 1px;
}

.history-review-invalid :deep(.el-input__wrapper) {
  box-shadow: 0 0 0 1px var(--el-color-danger) inset;
}

.history-review-invalid-icon {
  color: var(--el-color-danger);
}

.history-review-error {
  margin: -4px 0 0;
  color: var(--el-color-danger);
  font-size: 12px;
}

/* 更多信息折叠行把复制按钮贴到行尾。 */
.history-detail-identifiers :deep(.el-collapse-item__header) {
  height: 40px;
  color: var(--el-text-color-primary);
  font-size: 13px;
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

/* 底部操作区分隔线对齐内容区。 */
.history-detail-actions {
  flex: none;
  align-items: center;
  margin: 0;
  padding: 12px 0 0;
  border-top: 1px solid var(--mist-border-soft);
}

.history-retain-reminder {
  margin-right: auto;
  color: var(--el-color-warning-dark-2);
  font-size: 12px;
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

/* 抬头指标和左右分栏随窗口缩窄自适应。 */
@media (max-width: 1120px) {
  .history-detail-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .history-detail-metric:nth-child(odd) {
    border-left: 0;
  }
  .history-detail-metric:nth-child(n + 3) {
    border-top: 1px solid var(--mist-border-soft);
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
  .history-detail-metric + .history-detail-metric {
    border-left: 0;
    border-top: 1px solid var(--mist-border-soft);
  }
}
</style>
