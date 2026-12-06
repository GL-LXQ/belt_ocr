<script setup lang="ts">
import { computed, inject, onActivated, onDeactivated, reactive, ref, watch } from 'vue'
import { routerKey } from 'vue-router'
import Decimal from 'decimal.js'
import {
  ArrowLeft,
  ArrowRight,
  CircleCheckFilled,
  Close,
  CopyDocument,
  EditPen,
  Loading,
  Plus,
  View,
  WarningFilled,
} from '@element-plus/icons-vue'
import { api, errorText } from '../lib/api'
import {
  effectiveLines,
  formatCategorizedLines,
  formatDate,
  formatFrequency,
  reviewLabels,
  reviewStatus,
} from '../lib/format'
import { createHistorySearch } from '../lib/historySearch'
import {
  buildRecordSummary,
  getMachineToneIndex,
  type RecordSummaryView,
} from '../lib/historySummary'
import { computeCycleDurationSec, splitOcrSlots } from '../lib/ocrSlots'
import {
  textLengthOptions,
  type CycleRecord,
  type EvidenceImage,
  type FrequencyRange,
  type ModelReviewConfirmResult,
  type ModelReviewPreview,
  type ReviewItem,
  type ReviewResult,
} from '../lib/types'
import { useRequest } from '../composables/useRequest'
import { useRecords } from '../composables/useRecords'
import { runtime, startModelReview } from '../composables/useRuntime'
import { resolveAdjustedPage, usePagedTableRowHeight } from '../composables/usePagedTableRowHeight'
import RecordFilters from '../components/RecordFilters.vue'
import StatePanel from '../components/StatePanel.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
import EvidenceViewer from '../components/EvidenceViewer.vue'
import AuthenticatedImage from '../components/AuthenticatedImage.vue'
import HistorySearchText from '../components/HistorySearchText.vue'

const tablePageSize = ref(20)
const router = inject(routerKey, null)
let syncTableLayout: (() => number) | null = null

const {
  filters,
  applied,
  machines,
  data,
  page,
  loading,
  error,
  stale,
  revision,
  filterNotice,
  load,
  search,
  canSearchAllDates,
  searchAllDates,
  selectReviewStatus,
  reset,
} = useRecords(tablePageSize, {
  beforeAutoLoad() {
    const previousSize = tablePageSize.value
    const nextSize = syncTableLayout?.() ?? previousSize
    if (nextSize !== previousSize && page.value > 1) {
      page.value = resolveAdjustedPage(page.value, previousSize, nextSize)
    }
  },
})

// 列表和只读详情共用已提交的文字条件。
const textSearch = computed(() => createHistorySearch(applied.value))

const selectedId = ref('')
const detail = useRequest<{ record: CycleRecord | null }>()
const record = computed(() => detail.data.value?.record)

/** 人工复核与事后编辑共用的文字和频率草稿。 */
interface ReviewDraft {
  longText: string
  eightTexts: string[]
  threeText: string
  twoText: string
  frequencyText: string
  frequencyEdited: boolean
  textEdited: boolean
  modelRevision: string | null
  modelId: string | null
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
const confirmWritesText = ref(false)
const confirmMock = ref(false)
const confirmCycleId = ref('')
const confirmSelectedImageIds = ref<string[]>([])
const confirmEvidenceCount = ref(0)
const confirmFrequencyText = ref('')
const confirmWritesFrequency = ref(false)
const confirmDeleteCount = computed(() =>
  Math.max(0, confirmEvidenceCount.value - confirmSelectedImageIds.value.length),
)
const editingRecord = ref(false)
const frequencyFocused = ref(false)
const editConfirmVisible = ref(false)
const editConfirmEmptyText = ref(false)
const editConfirmEmptyFrequency = ref(false)
const editConfirmItems = ref<ReviewItem[]>([])
const editConfirmFrequencyText = ref('')
const frequencyRange = useRequest<FrequencyRange>()
const evidenceCount = ref<number | null>(null)
const evidenceState = ref('')
const selectedEvidenceImageIds = ref<string[]>([])
const evidenceSelectionEdited = ref(false)
const frequencyImage = ref<EvidenceImage | null>(null)
const frequencyPreviewVisible = ref(false)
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

// 最终频率有变化时，显示采集读数或原缺失标记。
const originalFrequencyLabel = computed(() => {
  const original = record.value?.original_frequency_hz
  if (pending.value || original === undefined || original === record.value?.final_frequency_hz)
    return ''
  return original === null ? '原缺失' : `原 ${formatFrequency(original)} Hz`
})

// 对比当前编辑草稿与原始采集频率，用于高亮已改动项并展示原值对照。
const frequencyDraftChanged = computed(() => {
  const current = draft.value
  const item = record.value
  if (!current || !item) return false
  const baseline = item.original_frequency_hz
  const text = current.frequencyText.trim()
  if (baseline == null) return text !== ''
  if (text === '') return true
  if (text === String(baseline)) return false
  if (!/^[0-9]+(?:\.[0-9]+)?$/.test(text)) return true
  return !new Decimal(text).eq(baseline)
})

const editingOriginalFrequencyLabel = computed(() => {
  if (!(pending.value || editingRecord.value) || !frequencyDraftChanged.value || !record.value)
    return ''
  const original = record.value.original_frequency_hz
  return original == null ? '原缺失' : `原 ${formatFrequency(original)} Hz`
})

// 只有本次准备保存的人工非空读数需要校验范围，未改动的原读数不阻断单独改字。
const needsFrequencyRange = computed(() => {
  const current = draft.value
  return Boolean(
    current?.frequencyText && (pending.value || editingRecord.value) && current.frequencyEdited,
  )
})

// 用输入原文检查位数，再按十进制比较已读取的边界。
const frequencyError = computed(() => {
  if (!needsFrequencyRange.value) return ''
  const text = draft.value.frequencyText
  if (!/^[0-9]+(?:\.[0-9]{1,2})?$/.test(text)) {
    return '频率只能填写整数或最多 2 位小数，不能包含空格或其他符号。'
  }
  const range = frequencyRange.data.value
  if (!range) return ''
  const frequency = new Decimal(text)
  if (frequency.lt(range.minimum_frequency_hz) || frequency.gt(range.maximum_frequency_hz)) {
    return `频率必须在 ${range.minimum_frequency_hz} 至 ${range.maximum_frequency_hz} Hz 之间（含边界）。`
  }
  return ''
})

const frequencyIsValid = computed(
  () => !frequencyError.value && (!needsFrequencyRange.value || frequencyRange.data.value !== null),
)

// 仅在存在校验报错或范围读取状态时展开抬头底部提示条。
const hasFrequencyFeedback = computed(() =>
  Boolean(frequencyError.value || frequencyRange.loading.value || frequencyRange.error.value),
)

// 根据留空项生成事后编辑二次确认弹窗标题。
const editConfirmTitle = computed(() => {
  if (editConfirmEmptyText.value && editConfirmEmptyFrequency.value) return '确认保存留空内容？'
  if (editConfirmEmptyText.value) return '确认清空全部文字？'
  return '确认清空频率？'
})

// 非法字符即时标红提示，位数要求在点击完成复核后统一校验。
const reviewErrors = computed(() =>
  draft.value
    ? getReviewFieldErrors(draft.value, reviewAttempted.value)
    : { longText: '', eightTexts: [] as string[], threeText: '', twoText: '' },
)

const reviewIsValid = computed(() => {
  const errors = reviewErrors.value
  return Boolean(
    draft.value &&
    !errors.longText &&
    !errors.threeText &&
    !errors.twoText &&
    frequencyIsValid.value &&
    errors.eightTexts.every((message) => !message) &&
    !reviewSummary.value,
  )
})

// 提交时检查最终非空条目的数量上限。
const reviewSummary = computed(() => {
  const current = draft.value
  if (!current || !reviewAttempted.value) return ''
  const filledCount = current.eightTexts.filter((text) => text !== '').length
  return filledCount > 10 ? '8位文字最多允许10条' : ''
})

const evidenceReady = computed(
  () =>
    evidenceState.value === 'available' && evidenceCount.value != null && evidenceCount.value > 0,
)

const pageRecords = computed(() => data.value?.records ?? [])

// 缓存当前页各周期的摘要结果，供型号列与 8 位编号列共用。
const pageSummaries = computed(() => {
  const summaries = new Map<string, RecordSummaryView>()
  for (const item of pageRecords.value) {
    summaries.set(item.cycle_id, buildRecordSummary(item, textSearch.value))
  }
  return summaries
})

function getRecordSummary(item: CycleRecord): RecordSummaryView {
  return pageSummaries.value.get(item.cycle_id) ?? buildRecordSummary(item, textSearch.value)
}

// 模型预审建议尚未人工确认，不在型号和 8 位编号列做原 OCR 搜索词高亮。
function getCellSegments(text: string, category: 'long' | '8', highlightSearch: boolean) {
  return highlightSearch ? textSearch.value.splitText(text, category) : [{ text, matched: false }]
}

// 统一收口列表状态标签的文案、配色与悬停说明。
function getStatusTag(item: CycleRecord): {
  label: string
  type: 'primary' | 'success' | 'warning' | 'danger'
  title?: string
} {
  const status = reviewStatus(item)
  if (status === 'pending' && item.model_review_suggestion) {
    return {
      label: reviewLabels.model_reviewed,
      type: 'primary',
      title:
        item.model_review_suggestion.model_id === 'mock'
          ? '模拟预审建议，待人工确认'
          : '模型预审建议，待人工确认',
    }
  }
  if (status === 'pending' && item.model_review_error) {
    return {
      label: '预审失败',
      type: 'danger',
      title: `预审失败：${item.model_review_error}`,
    }
  }
  if (status === 'normal') return { label: reviewLabels.normal, type: 'success' }
  if (status === 'pending') {
    return {
      label: reviewLabels.pending,
      type: 'warning',
      title: item.review_reason || undefined,
    }
  }
  return { label: reviewLabels.reviewed, type: 'primary' }
}
const selectedPageIds = ref<string[]>([])
const selectableRecords = computed(() =>
  pageRecords.value.filter((item) => reviewStatus(item) === 'pending'),
)
const checkedRecords = computed(() =>
  selectableRecords.value.filter((item) => selectedPageIds.value.includes(item.cycle_id)),
)
const startPending = ref(false)
const startError = ref('')
const batchVisible = ref(false)
const batchPreview = useRequest<ModelReviewPreview>()
const batchResult = ref<ModelReviewConfirmResult | null>(null)
const batchSaving = ref(false)
const batchError = ref('')
const batchMock = ref(false)
const reviewScheduleLabel = computed(() => {
  const settings = runtime.value?.model_review_settings
  if (!settings) return '自动预审 · 未读取'
  const status = settings.auto_enabled ? '开启' : '关闭'
  return `自动预审 · ${status} · ${settings.start_time}–${settings.end_time}`
})
const pageSelectionLocked = computed(() =>
  Boolean(
    loading.value ||
    stale.value ||
    startPending.value ||
    batchPreview.loading.value ||
    batchSaving.value,
  ),
)

// 翻页和筛选改变选择范围，同页刷新只移除不再可复核的记录。
watch(
  () => [applied.value, page.value, tablePageSize.value],
  () => {
    selectedPageIds.value = []
  },
  { flush: 'sync' },
)
watch(selectableRecords, (rows) => {
  const ids = new Set(rows.map((row) => row.cycle_id))
  selectedPageIds.value = selectedPageIds.value.filter((id) => ids.has(id))
})

const batchSummary = computed(() => {
  const entries = batchResult.value?.entries ?? []
  const succeeded = entries.filter((entry) => entry.status === 'succeeded')
  const skipped = entries.filter((entry) => entry.status === 'skipped')
  const failed = entries.filter((entry) => entry.status === 'failed')
  const waiting = succeeded.filter((entry) => entry.cleanup_pending)
  return {
    succeeded: succeeded.length,
    skipped: [...(batchPreview.data.value?.skipped ?? []), ...skipped],
    failed,
    waiting,
    deleted: succeeded.reduce((total, entry) => total + (entry.deleted_count ?? 0), 0),
  }
})

const unavailableMonths = computed(() =>
  (data.value?.unavailable_months ?? [])
    .map((month) => `${month.slice(0, 4)} 年 ${Number(month.slice(5))} 月`)
    .join('、'),
)
const historyRowCount = computed(() => pageRecords.value.length)
const pagedTableLayout = usePagedTableRowHeight(historyRowCount, revision, '.history-table', {
  pageSize: tablePageSize,
  onPageSizeChange(nextPageSize, previousPageSize) {
    const current = data.value
    const allAlreadyVisible =
      Boolean(current) &&
      !current!.total_capped &&
      current!.page === 1 &&
      current!.total <= Math.min(previousPageSize, nextPageSize) &&
      historyRowCount.value === current!.total
    if (allAlreadyVisible) return
    const targetPage = resolveAdjustedPage(
      current?.page ?? page.value,
      previousPageSize,
      nextPageSize,
    )
    void load(targetPage)
  },
})
const { resultsContainer } = pagedTableLayout
syncTableLayout = pagedTableLayout.syncTableLayout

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

// 为当前详情整理周期耗时、起止范围以及左三右二对照槽位。
const detailDurationText = computed(() => {
  if (!record.value) return ''
  const durationSec = computeCycleDurationSec(record.value.start_time, record.value.finish_time)
  return durationSec == null ? '' : `${durationSec.toFixed(1)}s`
})

const detailOriginalSlots = computed(() => {
  if (!record.value) return { longText: '', code3: '', code2: '', serials: [] as string[] }
  return splitOcrSlots(record.value.recognized_lines, record.value.recognized_items)
})

// 判断单行文字是否属于标准四段位（>8、8、3、2 位），避免把自由文本强行归槽。
function isStandardBeltSlotLine(line: string) {
  const trimmed = line.trim()
  if (!trimmed || trimmed.includes('\n')) return false
  return trimmed.length > 8 || trimmed.length === 8 || trimmed.length === 3 || trimmed.length === 2
}

// 将只读详情（已复核或正常记录）整理为左三单值 + 右双列 8 位展示结构。
const detailReadonlyView = computed(() => {
  if (!record.value) {
    return {
      isReviewed: false,
      plainOnly: false,
      plainLines: [] as string[],
      hasOriginalText: false,
      longText: '',
      longOld: '',
      longChanged: false,
      code3: '',
      code3Old: '',
      code3Changed: false,
      code2: '',
      code2Old: '',
      code2Changed: false,
      serials: [] as { text: string; oldText: string; changed: boolean }[],
      clearedSerials: [] as string[],
    }
  }

  // 正常记录事后修改文字后同样展示人工生效结果和原 OCR 对照。
  const hasManualText = record.value.reviewed_lines !== null
  const isReviewed = Boolean(record.value.reviewed_at) || hasManualText
  const activeLines = isReviewed ? effectiveLines(record.value) : record.value.recognized_lines
  const activeItems = hasManualText ? record.value.reviewed_items : record.value.recognized_items

  // 无结构化类别且存在非标准长度文本时，按原行顺序展示纯文本，不伪造槽位。
  const hasCategorizedItems = Boolean(
    activeItems && activeItems.some((item) => item.category && item.text.trim()),
  )
  const plainOnly =
    activeLines.length > 0 &&
    !hasCategorizedItems &&
    !activeLines.every((line) => isStandardBeltSlotLine(line))
  if (plainOnly) {
    return {
      isReviewed,
      plainOnly: true,
      plainLines: activeLines,
      hasOriginalText: record.value.recognized_lines.length > 0,
      longText: '',
      longOld: '',
      longChanged: false,
      code3: '',
      code3Old: '',
      code3Changed: false,
      code2: '',
      code2Old: '',
      code2Changed: false,
      serials: [],
      clearedSerials: [],
    }
  }

  // 提取标准四段位与原始 OCR 对比，高亮人工改动项。
  const orig = detailOriginalSlots.value
  const curr = splitOcrSlots(activeLines, activeItems)
  const hasOriginalText = Boolean(orig.longText || orig.code3 || orig.code2 || orig.serials.length)
  const serials = curr.serials.map((text, index) => {
    const oldText = orig.serials[index] ?? ''
    return {
      text,
      oldText,
      changed: isReviewed && text !== oldText,
    }
  })

  return {
    isReviewed,
    plainOnly: false,
    plainLines: [],
    hasOriginalText,
    longText: curr.longText,
    longOld: orig.longText,
    longChanged: isReviewed && curr.longText !== orig.longText,
    code3: curr.code3,
    code3Old: orig.code3,
    code3Changed: isReviewed && curr.code3 !== orig.code3,
    code2: curr.code2,
    code2Old: orig.code2,
    code2Changed: isReviewed && curr.code2 !== orig.code2,
    serials,
    clearedSerials: isReviewed && !curr.serials.length ? orig.serials : [],
  }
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

// 多选仅作用于当前页的待复核记录。
function selectPageRecord(cycleId: string, checked: boolean) {
  if (pageSelectionLocked.value) return
  if (checked) selectedPageIds.value = [...selectedPageIds.value, cycleId]
  else selectedPageIds.value = selectedPageIds.value.filter((id) => id !== cycleId)
}

function selectPageRecords(checked: boolean) {
  if (pageSelectionLocked.value) return
  selectedPageIds.value = checked ? selectableRecords.value.map((row) => row.cycle_id) : []
}

/** 对当前选择发起模型预审，互斥交互由共享运行控制处理。 */
async function startSelectedReview() {
  if (pageSelectionLocked.value || !checkedRecords.value.length) return
  startError.value = ''
  startPending.value = true
  try {
    await startModelReview(checkedRecords.value.map((row) => row.cycle_id))
  } catch (failure) {
    startError.value = errorText(failure)
  } finally {
    startPending.value = false
  }
}

/** 读取所选周期的留图和删除预览，交由操作员确认。 */
async function requestBatchPreview() {
  if (pageSelectionLocked.value || !checkedRecords.value.length) return
  const rows = checkedRecords.value
  batchError.value = ''
  batchResult.value = null
  batchMock.value = rows.some((row) => row.model_review_suggestion?.model_id === 'mock')
  batchVisible.value = true
  await batchPreview.run(
    (signal) =>
      api('/model-review/confirmation-preview', {
        method: 'POST',
        body: JSON.stringify({ cycle_ids: rows.map((row) => row.cycle_id) }),
        signal,
      }),
    true,
  )
}

/** 提交确认窗显示的建议版本，并展示本批实际处理结果。 */
async function confirmBatchReview() {
  const preview = batchPreview.data.value
  if (!batchVisible.value || !preview?.entries.length || batchSaving.value || batchResult.value)
    return
  batchError.value = ''
  batchSaving.value = true
  try {
    batchResult.value = await api<ModelReviewConfirmResult>('/model-review/confirm', {
      method: 'POST',
      body: JSON.stringify({ entries: preview.entries }),
    })
    if (selectedId.value) await readDetail()
    await load()
  } catch (failure) {
    batchError.value = errorText(failure)
  } finally {
    batchSaving.value = false
  }
}

const ALPHANUMERIC_PATTERN = /^[A-Za-z0-9]+$/

/**
 * 检查一条复核文字的字符范围与位数。
 * Args:
 *   value: 输入内容；label: 位数标签；lengthHint: 位数要求说明；isCorrectLength: 位数是否合格。
 * Returns:
 *   '' // 内容合格或空输入项，不需要提示
 *   '2位文字仅支持英文字母和数字' // 含空格、符号或中文
 *   '2位文字需要最多 2 个字符' // 超过最大长度
 */
function getReviewTextError(
  value: string,
  label: string,
  lengthHint: string,
  isCorrectLength: (length: number) => boolean,
  includeLengthError: boolean,
) {
  if (value === '') return ''
  if (!ALPHANUMERIC_PATTERN.test(value)) return `${label}仅支持英文字母和数字`
  if (!includeLengthError) return ''
  return isCorrectLength(value.length) ? '' : `${label}需要${lengthHint}`
}

/**
 * 按字符范围和位数规则检查复核草稿的每个输入框。
 * Args: value: 当前周期的复核草稿；includeLengthError: 是否检查位数错误。
 * Returns:
 *   { longText: '', eightTexts: ['', ''], threeText: '', twoText: '' } // 全部合格，没有提示
 */
function getReviewFieldErrors(value: ReviewDraft, includeLengthError: boolean) {
  return {
    longText: getReviewTextError(
      value.longText,
      '>8位文字',
      '超过 8 位',
      (length) => length > 8,
      includeLengthError,
    ),
    eightTexts: value.eightTexts.map((text) =>
      getReviewTextError(
        text,
        '8位文字',
        '最多 8 个字符',
        (length) => length <= 8,
        includeLengthError,
      ),
    ),
    threeText: getReviewTextError(
      value.threeText,
      '3位文字',
      '最多 3 个字符',
      (length) => length <= 3,
      includeLengthError,
    ),
    twoText: getReviewTextError(
      value.twoText,
      '2位文字',
      '最多 2 个字符',
      (length) => length <= 2,
      includeLengthError,
    ),
  }
}

/**
 * 用记录当前生效的文字和频率初始化编辑草稿。
 * Args: record: 当前周期的详情。
 * Returns:
 *   ReviewDraft // 每个位数区域已填充，8 位至少保留一条输入框
 */
function createReviewDraft(record: CycleRecord): ReviewDraft {
  const suggestion = reviewStatus(record) === 'pending' ? record.model_review_suggestion : null
  const value: ReviewDraft = {
    longText: '',
    eightTexts: [],
    threeText: '',
    twoText: '',
    frequencyText: String(record.final_frequency_hz ?? ''),
    frequencyEdited: false,
    textEdited: false,
    modelRevision: suggestion?.revision ?? null,
    modelId: suggestion?.model_id ?? null,
  }
  const activeItems =
    suggestion?.items ??
    (record.reviewed_lines !== null ? record.reviewed_items : record.recognized_items)
  if (activeItems && activeItems.length > 0) {
    // 优先按已保存的类别精准回填，避免短文本串槽。
    for (const item of activeItems) {
      const category = item.category === '>8' ? 'long' : item.category
      if (category === 'long' && !value.longText) value.longText = item.text
      else if (category === '3' && !value.threeText) value.threeText = item.text
      else if (category === '2' && !value.twoText) value.twoText = item.text
      else if (category === '8' && value.eightTexts.length < 10) value.eightTexts.push(item.text)
      else if (item.text.length > 8 && !value.longText) value.longText = item.text
      else if (item.text.length === 3 && !value.threeText) value.threeText = item.text
      else if (item.text.length === 2 && !value.twoText) value.twoText = item.text
      else if (value.eightTexts.length < 10) value.eightTexts.push(item.text)
    }
  } else {
    effectiveLines(record).forEach((line) => {
      // 单条区域只接住第一条文字，其余文字落到 8 位区域等待人工修正。
      if (line.length > 8 && !value.longText) value.longText = line
      else if (line.length === 3 && !value.threeText) value.threeText = line
      else if (line.length === 2 && !value.twoText) value.twoText = line
      else if (value.eightTexts.length < 10) value.eightTexts.push(line)
    })
  }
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
  return items.filter((item) => item.text !== '')
}

// 整理已提交的文字、机器、复核和日期筛选标签。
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
  if (applied.value.include_backup_text) tags.push({ key: 'backup-text', label: '包含备用字' })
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
  } else if (key === 'backup-text') {
    nextFilters.include_backup_text = false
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
let historyActive = true

onActivated(() => {
  historyActive = true
})
onDeactivated(() => {
  historyActive = false
  selectedId.value = ''
  selectedPageIds.value = []
  batchVisible.value = false
})
watch(batchVisible, (visible) => {
  if (!visible) batchPreview.cancel()
})

// 只响应预审数据变更，其他运行进度不重读历史页。
watch(
  () => runtime.value?.model_review_revision,
  (version, previous) => {
    if (
      version == null ||
      version === previous ||
      !historyActive ||
      batchSaving.value ||
      saving.value
    )
      return
    void load()
    if (selectedId.value) void readDetail()
  },
)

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
  editConfirmVisible.value = false
  editingRecord.value = false
  frequencyFocused.value = false
  frequencyRange.cancel()
  copyError.value = ''
  copyMessage.value = ''
  copying.value = false
  ocrCopyError.value = ''
  ocrCopyMessage.value = ''
  ocrCopying.value = false
  detail.cancel()
  detail.data.value = null
  updateFrequencyImage(null)
  if (id) {
    selectedEvidenceImageIds.value = []
    evidenceSelectionEdited.value = false
    evidenceCount.value = null
    evidenceState.value = ''
    void readDetail()
  }
})

watch(record, (value, previous) => {
  // 新建议只刷新尚未修改或打开确认窗的草稿。
  if (!value) return
  const current = drafts[value.cycle_id]
  const nextRevision = value.model_review_suggestion?.revision ?? null
  if (
    !current ||
    (pending.value &&
      current.modelRevision !== nextRevision &&
      !current.textEdited &&
      !current.frequencyEdited &&
      !evidenceSelectionEdited.value &&
      !confirmVisible.value)
  ) {
    drafts[value.cycle_id] = createReviewDraft(value)
    selectedEvidenceImageIds.value = []
  }
  if (pending.value && previous?.cycle_id !== value.cycle_id) void readFrequencyRange()
})

/** 读取本次编辑使用的频率闭区间。 */
function readFrequencyRange() {
  return frequencyRange.run((signal) => api('/configuration/frequency-range', { signal }), true)
}

/** 正常或已复核记录切入统一编辑态，从当前生效文字和频率开始编辑。 */
function startRecordEdit() {
  if (!record.value || pending.value || saving.value) return
  drafts[record.value.cycle_id] = createReviewDraft(record.value)
  editingRecord.value = true
  reviewAttempted.value = false
  saveError.value = ''
  saveMessage.value = ''
  void readFrequencyRange()
}

/** 取消事后编辑，丢弃未保存草稿并回到只读态。 */
function cancelRecordEdit() {
  editingRecord.value = false
  editConfirmVisible.value = false
  frequencyFocused.value = false
  reviewAttempted.value = false
  saveError.value = ''
  if (record.value) drafts[record.value.cycle_id] = createReviewDraft(record.value)
}

/** 校验并准备提交正常或已复核记录的事后修改，文字全空或频率为空时先弹窗确认。 */
async function requestRecordEditSave() {
  if (!record.value || !draft.value || !editingRecord.value || saving.value) return
  reviewAttempted.value = true
  if (!reviewIsValid.value) return

  // 未改动任何字段时直接退出编辑态，不弹窗也不发起写入。
  const submitText = draft.value.textEdited
  const submitFrequency = draft.value.frequencyEdited
  if (!submitText && !submitFrequency) {
    editingRecord.value = false
    frequencyFocused.value = false
    reviewAttempted.value = false
    return
  }

  const nextItems = buildReviewItems(draft.value)
  const nextFrequency = draft.value.frequencyText
  const emptyText = submitText && nextItems.length === 0
  const emptyFrequency = submitFrequency && nextFrequency === ''
  if (emptyText || emptyFrequency) {
    editConfirmItems.value = nextItems
    editConfirmFrequencyText.value = nextFrequency
    editConfirmEmptyText.value = emptyText
    editConfirmEmptyFrequency.value = emptyFrequency
    editConfirmVisible.value = true
    return
  }

  await submitRecordEdit(nextItems, nextFrequency)
}

/** 在留空二次确认后执行事后修改提交。 */
async function confirmRecordEditSave() {
  if (
    !record.value ||
    !draft.value ||
    !editingRecord.value ||
    saving.value ||
    !editConfirmVisible.value
  )
    return
  editConfirmVisible.value = false
  await submitRecordEdit(editConfirmItems.value, editConfirmFrequencyText.value)
}

/**
 * 一次提交正常或已复核记录的文字和频率修改，成功后刷新详情和列表。
 * Args:
 *   reviewedItems: 整理后的分类文字列表。
 *   frequency: 频率输入原文，空字符串表示清空。
 * Returns: Promise<void>
 */
async function submitRecordEdit(reviewedItems: ReviewItem[], frequency: string) {
  if (!record.value || !draft.value || !editingRecord.value || saving.value) return

  // 未改动任何字段时直接退出编辑态，不产生无意义写入。
  const submitText = draft.value.textEdited
  const submitFrequency = draft.value.frequencyEdited
  if (!submitText && !submitFrequency) {
    editingRecord.value = false
    frequencyFocused.value = false
    reviewAttempted.value = false
    return
  }

  // 仅提交实际改动的文字或频率字段，保护未改动原值。
  const payload: {
    reviewed_items?: ReviewItem[]
    reviewed_frequency_hz?: string | null
  } = {}
  if (submitText) payload.reviewed_items = reviewedItems
  if (submitFrequency) payload.reviewed_frequency_hz = frequency || null

  const id = record.value.cycle_id
  const currentDetail = detailSequence
  saving.value = true
  saveError.value = ''
  try {
    const result = await api<{ record?: CycleRecord }>(`/records/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    })

    // 立即应用服务端返回的最新记录，并退出编辑态。
    if (currentDetail === detailSequence) {
      if (result?.record) detail.data.value = { record: result.record }
      editingRecord.value = false
      frequencyFocused.value = false
      reviewAttempted.value = false
      saveMessage.value = '修改已保存。'
    }

    // 同时刷新当前详情和历史列表。
    await Promise.all([currentDetail === detailSequence && readDetail(), load()])
  } catch (failure) {
    if (currentDetail === detailSequence) saveError.value = errorText(failure)
  } finally {
    saving.value = false
  }
}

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
  if (!draft.value) return
  const [removed] = draft.value.eightTexts.splice(index, 1)
  if (removed !== '') draft.value.textEdited = true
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
  confirmWritesText.value = draft.value.textEdited || Boolean(draft.value.modelRevision)
  confirmMock.value = draft.value.modelId === 'mock'
  confirmCycleId.value = record.value.cycle_id
  confirmSelectedImageIds.value = [...selectedEvidenceImageIds.value]
  confirmEvidenceCount.value = evidenceCount.value ?? 0
  confirmFrequencyText.value = draft.value.frequencyText
  confirmWritesFrequency.value = confirmFrequencyText.value === '' || needsFrequencyRange.value
  confirmVisible.value = true
}

/**
 * 保存复核结论并在数据库提交后清理未选择的证据图片。
 * Args: 无，使用确认弹窗固定的文字和图片集合。
 * Returns: Promise<void>；保存后刷新详情、历史列表和证据状态。
 */
async function completeReview() {
  if (!record.value || !pending.value || saving.value || !confirmVisible.value) return
  const id = confirmCycleId.value
  const currentDetail = detailSequence
  const reviewedItems = confirmItems.value
  const selectedImageIds = [...confirmSelectedImageIds.value]
  const frequency = confirmFrequencyText.value
  confirmVisible.value = false
  saving.value = true
  saveError.value = ''
  saveMessage.value = ''
  cleanupError.value = ''
  try {
    const result = await api<ReviewResult>(`/records/${encodeURIComponent(id)}/review`, {
      method: 'POST',
      body: JSON.stringify({
        reviewed_items: confirmWritesText.value ? reviewedItems : undefined,
        selected_image_ids: selectedImageIds,
        reviewed_frequency_hz: confirmWritesFrequency.value ? frequency || null : undefined,
      }),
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

// 人工选图优先，同一建议版的目录结果才可自动预勾选。
function updateEvidenceSelection(imageIds: string[]) {
  evidenceSelectionEdited.value = true
  selectedEvidenceImageIds.value = imageIds
}

function updateRecommendedSelection({
  revision,
  imageIds,
}: {
  revision: string
  imageIds: string[]
}) {
  if (
    !evidenceSelectionEdited.value &&
    !confirmVisible.value &&
    revision === draft.value?.modelRevision
  ) {
    selectedEvidenceImageIds.value = imageIds
  }
}

/** 更新当前周期的频率截图，截图清空时关闭原图弹窗。 */
function updateFrequencyImage(image: EvidenceImage | null) {
  frequencyImage.value = image
  if (!image) frequencyPreviewVisible.value = false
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
            type="error"
            :closable="false"
            role="alert"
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
          <div class="model-review-toolbar">
            <ElButton
              size="small"
              type="primary"
              :loading="startPending"
              :disabled="pageSelectionLocked || !checkedRecords.length"
              @click="startSelectedReview"
              >大模型复核</ElButton
            >
            <ElButton
              size="small"
              :disabled="pageSelectionLocked || !checkedRecords.length"
              @click="requestBatchPreview"
              >转为已复核</ElButton
            >
            <span v-if="checkedRecords.length" aria-live="polite"
              >已选 {{ checkedRecords.length }} 条</span
            >
            <ElButton
              text
              size="small"
              class="model-review-schedule"
              @click="router?.push('/configuration')"
            >
              {{ reviewScheduleLabel }}
            </ElButton>
          </div>
          <ElAlert
            v-if="startError"
            :title="startError"
            type="error"
            :closable="false"
            role="alert"
          />
        </template>
      </RecordFilters>

      <section
        ref="resultsContainer"
        class="panel table-panel table-results history-results"
        aria-label="历史记录"
        :aria-busy="loading"
      >
        <ElAlert
          v-if="unavailableMonths"
          type="warning"
          :closable="false"
          show-icon
          role="alert"
          :title="`${unavailableMonths}未能查询。下表仅统计可读月份。`"
        />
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
            <ElTableColumn width="46" align="center" class-name="history-page-selection">
              <template #header>
                <ElCheckbox
                  aria-label="全选当前页待复核记录"
                  :model-value="
                    selectableRecords.length > 0 &&
                    checkedRecords.length === selectableRecords.length
                  "
                  :indeterminate="
                    checkedRecords.length > 0 && checkedRecords.length < selectableRecords.length
                  "
                  :disabled="pageSelectionLocked || !selectableRecords.length"
                  @change="selectPageRecords(Boolean($event))"
                />
              </template>
              <template #default="{ row: item }">
                <ElCheckbox
                  :aria-label="`勾选周期 ${item.cycle_id}`"
                  :model-value="selectedPageIds.includes(item.cycle_id)"
                  :disabled="pageSelectionLocked || reviewStatus(item) !== 'pending'"
                  @click.stop
                  @change="selectPageRecord(item.cycle_id, Boolean($event))"
                />
              </template>
            </ElTableColumn>
            <ElTableColumn label="序号" width="68" class-name="history-row-number">
              <template #default="{ $index }">{{
                ((data?.page ?? 1) - 1) * (data?.page_size ?? tablePageSize) + $index + 1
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
              min-width="180"
              show-overflow-tooltip
              class-name="history-time"
            >
              <template #default="{ row: item }">
                <time class="mono">{{ formatDate(item.finish_time) }}</time>
              </template>
            </ElTableColumn>

            <ElTableColumn label=">8位" min-width="200" class-name="history-record-model">
              <template #default="{ row: item }">
                <template v-for="summary in [getRecordSummary(item)]" :key="item.cycle_id">
                  <div class="history-model-cell" :title="summary.tooltip">
                    <span v-if="summary.mode === 'empty'" class="history-ocr-empty">--</span>
                    <HistorySearchText
                      v-else-if="summary.mode === 'plain'"
                      class="history-ocr-plain"
                      :segments="summary.plainSegments"
                    />
                    <HistorySearchText
                      v-else-if="summary.longText"
                      class="history-model-text mono"
                      :segments="getCellSegments(summary.longText, 'long', summary.highlightSearch)"
                    />
                    <span v-else class="history-ocr-empty">--</span>
                  </div>
                  <div
                    v-if="summary.originalSearchHit"
                    class="history-original-hit"
                    :title="summary.originalSearchHit.tooltip"
                  >
                    原 OCR 命中：<HistorySearchText
                      class="mono"
                      :segments="summary.originalSearchHit.segments"
                    />
                  </div>
                </template>
                <div
                  v-if="applied.include_backup_text && !stale && item.matched_backup_lines?.length"
                  class="history-backup-hit"
                  :title="item.matched_backup_lines.join('、')"
                >
                  备用字命中：{{ item.matched_backup_lines.join('、') }}
                </div>
              </template>
            </ElTableColumn>

            <ElTableColumn label="8位" min-width="136" class-name="history-record-serial">
              <template #default="{ row: item }">
                <template v-for="summary in [getRecordSummary(item)]" :key="item.cycle_id">
                  <span
                    v-if="summary.mode === 'slots' && summary.serials.length"
                    class="history-serial-text mono"
                    :title="summary.serials.join('\n')"
                  >
                    <HistorySearchText
                      :segments="getCellSegments(summary.displaySerial, '8', summary.highlightSearch)"
                    />
                    <small v-if="summary.serials.length > 1" class="history-serial-count"
                      >×{{ summary.serials.length }}</small
                    >
                  </span>
                  <span v-else class="history-ocr-empty">--</span>
                </template>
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

            <ElTableColumn label="状态" min-width="108" align="center" class-name="history-status">
              <template #default="{ row: item }">
                <ElTag
                  v-for="statusTag in [getStatusTag(item)]"
                  :key="item.cycle_id"
                  disable-transitions
                  :type="statusTag.type"
                  effect="light"
                  :title="statusTag.title"
                >
                  {{ statusTag.label }}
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
                :title="
                  stale
                    ? '上次查询没有历史记录'
                    : unavailableMonths
                      ? '可读月份中没有匹配的历史记录'
                      : '当前条件下没有历史记录'
                "
                :description="
                  !loading &&
                  !error &&
                  !stale &&
                  !applied.include_backup_text &&
                  (applied.text_query || applied.additional_text_conditions.length)
                    ? '可勾选「包含备用字」后重试。'
                    : undefined
                "
                @retry="load()"
              >
                <ElButton v-if="canSearchAllDates" type="primary" plain @click="searchAllDates">
                  不限时间重新查询
                </ElButton>
              </StatePanel>
            </template>
          </ElTable>

          <template #footer>
            <div v-if="data" class="pagination" :aria-busy="loading">
              <span aria-live="polite"
                >共 {{ data.total_capped ? `${data.total}+` : data.total }} 条 · 第
                {{ data.page }} / {{ Math.max(1, data.total_pages) }} 页<template
                  v-if="data.total_capped"
                  >（最多展示前 {{ data.total }} 条，请缩小筛选范围）</template
                ></span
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
      :show-close="false"
      :model-value="Boolean(selectedId)"
      title="周期详情"
      class="history-record-dialog"
      @update:model-value="!$event && (selectedId = '')"
    >
      <template #header="{ titleId, titleClass }">
        <div class="sr-only">
          <h2 :id="titleId" :class="titleClass">周期详情</h2>
        </div>
      </template>

      <div class="history-detail-scroll" :aria-busy="detail.loading.value">
        <div v-if="!record" class="history-detail-empty-shell">
          <button
            type="button"
            class="history-empty-close"
            aria-label="关闭弹窗"
            @click="selectedId = ''"
          >
            <ElIcon :size="16"><Close /></ElIcon>
          </button>
          <StatePanel
            :loading="detail.loading.value"
            :error="detail.error.value"
            :empty="Boolean(detail.data.value && !record)"
            title="记录已不存在"
            @retry="readDetail"
          />
          <ElAlert
            type="success"
            :closable="false"
            show-icon
            v-if="saveMessage"
            role="status"
            :title="saveMessage"
          />
        </div>

        <template v-else>
          <!-- 1. 顶部通栏纯黑无缝光学暗房（放大镜 + 180° 翻正 + 胶片带选图）。 -->
          <EvidenceViewer
            :key="`${record.cycle_id}-${record.reviewed_at || 'pending'}-${record.evidence_cleanup_pending || false}-${record.evidence_cleanup_failed_count || 0}`"
            :cycle-id="record.cycle_id"
            :selectable="Boolean(pending) && !saving"
            :suggestion-revision="pending ? draft?.modelRevision : null"
            :shortcuts-active="
              !frequencyPreviewVisible &&
              !frequencyFocused &&
              !confirmVisible &&
              !editConfirmVisible
            "
            :selected-image-ids="selectedEvidenceImageIds"
            @update:selected-image-ids="updateEvidenceSelection"
            @recommended="updateRecommendedSelection"
            @status="updateEvidenceStatus"
            @frequency-image="updateFrequencyImage"
            compact
            detail
          >
            <template #top-extra>
              <button
                type="button"
                class="history-darkroom-close"
                aria-label="关闭弹窗"
                title="关闭"
                @click="selectedId = ''"
              >
                <ElIcon :size="16"><Close /></ElIcon>
              </button>
            </template>
          </EvidenceViewer>

          <!-- 2. 中段通栏仪器抬头：机台、状态、时间/耗时、复制原文与原位频率区。 -->
          <section
            class="history-detail-summary history-telemetry-strip"
            :class="{ 'history-frequency-editor': Boolean(draft && (pending || editingRecord)) }"
            aria-label="周期概况"
          >
            <div class="history-telemetry-row">
              <div class="history-telemetry-left">
                <div class="history-telemetry-title">
                  <div class="history-detail-metric">
                    <span class="sr-only">机器编号</span>
                    <strong class="history-telemetry-machine">{{ record.machine_name }}</strong>
                  </div>
                  <ElTag
                    v-for="statusTag in [getStatusTag(record)]"
                    :key="record.cycle_id"
                    disable-transitions
                    class="history-detail-status"
                    :type="statusTag.type"
                    effect="light"
                    :title="statusTag.title"
                  >
                    {{ statusTag.label }}
                  </ElTag>
                </div>
                <div class="history-telemetry-times mono">
                  <div class="history-detail-metric">
                    <span class="sr-only">开始时间</span>
                    <time>{{ formatDate(record.start_time) }}</time>
                  </div>
                  <span class="history-time-dash" aria-hidden="true">—</span>
                  <div class="history-detail-metric">
                    <span class="sr-only">完成时间</span>
                    <time>{{ formatDate(record.finish_time) }}</time>
                  </div>
                  <template v-if="detailDurationText">
                    <span class="history-time-dash" aria-hidden="true">·</span>
                    <em class="history-detail-duration">{{ detailDurationText }}</em>
                  </template>
                </div>
              </div>

              <div class="history-telemetry-right">
                <button
                  type="button"
                  class="history-copy-ocr-btn"
                  :disabled="ocrCopying"
                  @click="copyOcrText"
                >
                  {{ ocrCopyMessage ? '已复制原文' : '复制原文' }}
                </button>
                <span class="history-strip-sep" aria-hidden="true" />
                <div class="history-detail-metric history-detail-metric-freq">
                  <span class="sr-only">最终频率</span>

                  <!-- 编辑态（待复核 / 事后编辑）：原位等宽输入框紧贴表屏缩略图。 -->
                  <template v-if="draft && (pending || editingRecord)">
                    <div class="history-frequency-inline">
                      <label class="sr-only" for="history-frequency-input">人工复核频率</label>
                      <ElInput
                        id="history-frequency-input"
                        v-model="draft.frequencyText"
                        @update:model-value="draft.frequencyEdited = true"
                        aria-label="人工复核频率"
                        inputmode="decimal"
                        :placeholder="pending ? '缺失' : '留空'"
                        class="history-mono-input history-frequency-input"
                        :class="{
                          'history-review-invalid': Boolean(frequencyError),
                          'is-missing': !draft.frequencyText.trim(),
                          'is-edited': Boolean(draft.frequencyText.trim()) && frequencyDraftChanged,
                        }"
                        :aria-invalid="Boolean(frequencyError)"
                        :aria-describedby="frequencyError ? 'history-frequency-error' : undefined"
                        :disabled="saving || confirmVisible || editConfirmVisible"
                        @focus="frequencyFocused = true"
                        @blur="frequencyFocused = false"
                      >
                        <template #suffix>
                          <span class="history-frequency-unit">Hz</span>
                        </template>
                      </ElInput>
                      <button
                        v-if="frequencyImage"
                        type="button"
                        class="history-frequency-thumbnail"
                        aria-label="查看频率截图"
                        aria-haspopup="dialog"
                        title="查看频率截图"
                        @click="frequencyPreviewVisible = true"
                      >
                        <AuthenticatedImage
                          :path="frequencyImage.thumbnail_url"
                          alt="频率截图缩略图"
                          :retryable="false"
                        />
                      </button>
                      <span
                        v-if="editingOriginalFrequencyLabel"
                        class="history-original-frequency mono"
                      >
                        {{ editingOriginalFrequencyLabel }}
                      </span>
                    </div>
                  </template>

                  <!-- 只读态（正常 / 已复核）：纯读数、表屏缩略图与原值对照胶囊。 -->
                  <template v-else>
                    <strong
                      class="history-detail-frequency mono"
                      :class="{ 'is-empty': record.final_frequency_hz == null }"
                      >{{ formatFrequency(record.final_frequency_hz)
                      }}<small
                        v-if="record.final_frequency_hz != null"
                        class="history-detail-frequency-unit"
                        >{{ ' Hz' }}</small
                      ></strong
                    >
                    <button
                      v-if="frequencyImage"
                      type="button"
                      class="history-frequency-thumbnail"
                      aria-label="查看频率截图"
                      aria-haspopup="dialog"
                      title="查看频率截图"
                      @click="frequencyPreviewVisible = true"
                    >
                      <AuthenticatedImage
                        :path="frequencyImage.thumbnail_url"
                        alt="频率截图缩略图"
                        :retryable="false"
                      />
                    </button>
                    <span
                      v-if="originalFrequencyLabel"
                      class="history-original-frequency mono"
                      :title="`原始采集频率：${originalFrequencyLabel}`"
                    >
                      {{ originalFrequencyLabel }}
                    </span>
                  </template>
                </div>
              </div>
            </div>

            <!-- 仅在校验报错或范围读取状态变化时展开的极细状态行。 -->
            <div
              v-if="draft && (pending || editingRecord) && hasFrequencyFeedback"
              class="history-frequency-feedback"
            >
              <span
                v-if="frequencyError"
                id="history-frequency-error"
                class="history-review-error"
                role="alert"
              >
                <ElIcon :size="13" aria-hidden="true"><WarningFilled /></ElIcon>
                <span>{{ frequencyError }}</span>
              </span>
              <span
                v-if="frequencyRange.loading.value"
                class="history-frequency-status"
                role="status"
              >
                <ElIcon class="is-loading" :size="12" aria-hidden="true"><Loading /></ElIcon>
                <span>正在读取有效频率范围…</span>
              </span>
              <template v-else-if="frequencyRange.error.value">
                <span class="history-review-error" role="alert">
                  <ElIcon :size="13" aria-hidden="true"><WarningFilled /></ElIcon>
                  <span>频率范围读取失败：{{ frequencyRange.error.value }}</span>
                </span>
                <ElButton
                  text
                  type="primary"
                  size="small"
                  class="history-frequency-retry-btn"
                  @click="readFrequencyRange"
                >
                  重新读取频率范围
                </ElButton>
              </template>
            </div>
          </section>

          <section
            v-if="pending && draft?.modelRevision"
            class="history-original-ocr"
            aria-label="原 OCR 对照"
            :title="formatCategorizedLines(record.recognized_lines, record.recognized_items)"
          >
            <span class="history-original-ocr-badge">{{
              draft.modelId === 'mock' ? '模拟预审' : '模型预审'
            }}</span>
            <span class="history-original-ocr-label">原 OCR</span>
            <span class="history-original-ocr-value mono">{{
              formatCategorizedLines(record.recognized_lines, record.recognized_items).replace(
                /\n+/g,
                ' · ',
              )
            }}</span>
          </section>
          <section
            v-if="pending && record.model_review_error"
            class="history-model-error-strip"
            role="alert"
            :title="`预审失败：${record.model_review_error}`"
          >
            <ElIcon :size="15" aria-hidden="true"><WarningFilled /></ElIcon>
            <span>预审失败：{{ record.model_review_error }}</span>
          </section>

          <!-- 3. 醒目警告通栏：待复核时高辨识度呈现复核原因。 -->
          <section
            v-if="record.needs_review"
            class="history-alert-strip"
            :class="{ 'is-readonly': !pending }"
          >
            <span class="history-alert-badge" aria-hidden="true">!</span>
            <p class="history-detail-reason" :title="`复核原因：${record.review_reason || '--'}`">
              <span>{{ record.review_reason || '--' }}</span>
            </p>
          </section>

          <!-- 状态与保存反馈提示。 -->
          <div
            v-if="
              detail.loading.value ||
              detail.error.value ||
              saveMessage ||
              copyError ||
              ocrCopyError ||
              cleanupError ||
              record.evidence_cleanup_pending
            "
            class="history-detail-notices"
          >
            <p v-if="detail.loading.value" class="record-update-feedback" role="status">
              <ElIcon class="is-loading" :size="14" aria-hidden="true"><Loading /></ElIcon
              >正在更新记录详情
            </p>
            <ElAlert
              type="error"
              :closable="false"
              v-if="detail.error.value"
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
            <ElAlert
              type="error"
              :closable="false"
              v-if="copyError"
              role="alert"
              :title="copyError"
            />
            <p v-if="ocrCopyError" class="history-copy-error" role="alert">
              {{ ocrCopyError }}
            </p>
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
          </div>

          <!-- 4. 下方对称「左三单值 · 右双列 8 位」字符矩阵。 -->
          <section
            v-if="(pending || editingRecord) && draft"
            class="history-review-card history-codes-section"
          >
            <div
              class="history-review-editor"
              role="group"
              :aria-label="pending ? '人工复核' : '编辑记录'"
              :aria-busy="saving"
            >
              <div class="history-codes-grid">
                <div class="history-codes-left">
                  <div class="history-slot-line">
                    <label
                      class="history-slot-key mono"
                      :class="{ 'is-warn': !draft.longText.trim() }"
                      for="history-review-long-text"
                      >&gt;8</label
                    >
                    <div class="history-slot-control-col">
                      <div class="history-slot-control-row">
                        <ElInput
                          id="history-review-long-text"
                          v-model="draft.longText"
                          @update:model-value="draft.textEdited = true"
                          aria-label=">8位文字"
                          class="history-mono-input history-input-full"
                          :class="{
                            'history-review-invalid': Boolean(reviewErrors.longText),
                            'is-missing': !draft.longText.trim(),
                            'is-edited':
                              Boolean(draft.longText.trim()) &&
                              draft.longText !== detailOriginalSlots.longText,
                          }"
                          :disabled="saving"
                          placeholder="缺失"
                          spellcheck="false"
                        >
                          <template v-if="reviewErrors.longText" #suffix>
                            <ElIcon class="history-review-invalid-icon"><WarningFilled /></ElIcon>
                          </template>
                        </ElInput>
                        <span v-if="!draft.longText.trim()" class="history-inline-warn-badge"
                          >缺失</span
                        >
                        <span
                          v-else-if="draft.longText !== detailOriginalSlots.longText"
                          class="history-inline-old mono"
                          >{{ detailOriginalSlots.longText || '原缺失' }}</span
                        >
                      </div>
                      <p v-if="reviewErrors.longText" class="history-review-error" role="alert">
                        {{ reviewErrors.longText }}
                      </p>
                    </div>
                  </div>

                  <div class="history-slot-line">
                    <label
                      class="history-slot-key mono"
                      :class="{ 'is-warn': !draft.threeText.trim() }"
                      for="history-review-three-text"
                      >3位</label
                    >
                    <div class="history-slot-control-col">
                      <div class="history-slot-control-row">
                        <ElInput
                          id="history-review-three-text"
                          :model-value="draft.threeText"
                          @update:model-value="
                            ((draft.threeText = $event.slice(0, 3)), (draft.textEdited = true))
                          "
                          aria-label="3位文字"
                          maxlength="3"
                          class="history-mono-input history-input-short"
                          :class="{
                            'history-review-invalid': Boolean(reviewErrors.threeText),
                            'is-missing': !draft.threeText.trim(),
                            'is-edited':
                              Boolean(draft.threeText.trim()) &&
                              draft.threeText !== detailOriginalSlots.code3,
                          }"
                          :disabled="saving"
                          placeholder="缺失"
                          spellcheck="false"
                        >
                          <template v-if="reviewErrors.threeText" #suffix>
                            <ElIcon class="history-review-invalid-icon"><WarningFilled /></ElIcon>
                          </template>
                        </ElInput>
                        <span v-if="!draft.threeText.trim()" class="history-inline-warn-badge"
                          >缺失</span
                        >
                        <span
                          v-else-if="draft.threeText !== detailOriginalSlots.code3"
                          class="history-inline-old mono"
                          >{{ detailOriginalSlots.code3 || '原缺失' }}</span
                        >
                      </div>
                      <p v-if="reviewErrors.threeText" class="history-review-error" role="alert">
                        {{ reviewErrors.threeText }}
                      </p>
                    </div>
                  </div>

                  <div class="history-slot-line">
                    <label
                      class="history-slot-key mono"
                      :class="{ 'is-warn': !draft.twoText.trim() }"
                      for="history-review-two-text"
                      >2位</label
                    >
                    <div class="history-slot-control-col">
                      <div class="history-slot-control-row">
                        <ElInput
                          id="history-review-two-text"
                          :model-value="draft.twoText"
                          @update:model-value="
                            ((draft.twoText = $event.slice(0, 2)), (draft.textEdited = true))
                          "
                          aria-label="2位文字"
                          maxlength="2"
                          class="history-mono-input history-input-short"
                          :class="{
                            'history-review-invalid': Boolean(reviewErrors.twoText),
                            'is-missing': !draft.twoText.trim(),
                            'is-edited':
                              Boolean(draft.twoText.trim()) &&
                              draft.twoText !== detailOriginalSlots.code2,
                          }"
                          :disabled="saving"
                          placeholder="缺失"
                          spellcheck="false"
                        >
                          <template v-if="reviewErrors.twoText" #suffix>
                            <ElIcon class="history-review-invalid-icon"><WarningFilled /></ElIcon>
                          </template>
                        </ElInput>
                        <span v-if="!draft.twoText.trim()" class="history-inline-warn-badge"
                          >缺失</span
                        >
                        <span
                          v-else-if="draft.twoText !== detailOriginalSlots.code2"
                          class="history-inline-old mono"
                          >{{ detailOriginalSlots.code2 || '原缺失' }}</span
                        >
                      </div>
                      <p v-if="reviewErrors.twoText" class="history-review-error" role="alert">
                        {{ reviewErrors.twoText }}
                      </p>
                    </div>
                  </div>
                </div>

                <div class="history-codes-right">
                  <div class="history-serial-layout">
                    <span
                      class="history-slot-key mono"
                      :class="{ 'is-warn': draft.eightTexts.every((item) => !item.trim()) }"
                      >8位</span
                    >
                    <div class="history-serial-grid">
                      <div
                        v-for="(eightText, index) in draft.eightTexts"
                        :key="index"
                        class="history-serial-cell-wrap"
                      >
                        <div class="history-serial-cell">
                          <ElInput
                            :model-value="draft.eightTexts[index]"
                            @update:model-value="
                              ((draft.eightTexts[index] = $event.slice(0, 8)),
                              (draft.textEdited = true))
                            "
                            aria-label="8位文字"
                            maxlength="8"
                            class="history-mono-input"
                            :class="{
                              'history-review-invalid': Boolean(reviewErrors.eightTexts[index]),
                              'is-missing':
                                draft.eightTexts.every((item) => !item.trim()) && index === 0,
                              'is-edited':
                                Boolean(eightText.trim()) &&
                                eightText !== (detailOriginalSlots.serials[index] ?? ''),
                            }"
                            :disabled="saving"
                            placeholder="8位"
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
                            <ElIcon :size="12"><Close /></ElIcon>
                          </button>
                        </div>
                        <p
                          v-if="reviewErrors.eightTexts[index]"
                          class="history-review-error"
                          role="alert"
                        >
                          {{ reviewErrors.eightTexts[index] }}
                        </p>
                      </div>

                      <button
                        v-if="draft.eightTexts.length < 10"
                        class="history-review-add"
                        type="button"
                        aria-label="新增8位文字"
                        title="新增 8 位"
                        :disabled="saving"
                        @click="addEightTextRow"
                      >
                        <ElIcon :size="15"><Plus /></ElIcon>
                      </button>
                    </div>
                  </div>
                </div>
              </div>

              <div
                v-if="reviewSummary || saveError || (pending && !evidenceReady)"
                class="history-review-alerts"
              >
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
                <p v-if="pending && !evidenceReady" class="muted">
                  证据图片列表尚未成功加载或没有可选择的图片，无法完成复核。
                </p>
              </div>
            </div>
          </section>

          <!-- 只读态（已复核 / 正常）：同款左三右二对称排版，存在人工修订时行内呈现修改前后差异。 -->
          <section
            v-else
            class="history-codes-section"
            :class="
              detailReadonlyView.isReviewed ? 'history-final-result' : 'history-original-result'
            "
            :aria-label="detailReadonlyView.isReviewed ? '人工最终结果' : 'OCR 识别结果'"
          >
            <div v-if="detailReadonlyView.plainOnly" class="history-readonly-plain">
              <HistorySearchText
                v-for="(line, lineIndex) in detailReadonlyView.plainLines"
                :key="lineIndex"
                class="history-read-code mono"
                :class="{ 'is-changed': detailReadonlyView.isReviewed }"
                :segments="textSearch.splitText(line, 'plain')"
              />
            </div>

            <div
              v-else-if="
                detailReadonlyView.isReviewed &&
                !detailReadonlyView.hasOriginalText &&
                !detailReadonlyView.longText &&
                !detailReadonlyView.code3 &&
                !detailReadonlyView.code2 &&
                !detailReadonlyView.serials.length
              "
              class="history-readonly-empty"
            >
              --
            </div>

            <div v-else class="history-codes-grid">
              <div class="history-codes-left">
                <div class="history-slot-line">
                  <span class="history-slot-key mono">&gt;8</span>
                  <div class="history-read-line">
                    <HistorySearchText
                      class="history-read-main mono"
                      :class="{
                        'is-changed': detailReadonlyView.longChanged,
                        'is-empty': !detailReadonlyView.longText,
                      }"
                      :segments="textSearch.splitText(detailReadonlyView.longText || '—', 'long')"
                    />
                    <span v-if="detailReadonlyView.longChanged" class="history-inline-old mono">
                      {{ detailReadonlyView.longOld || '原缺失' }}
                    </span>
                  </div>
                </div>

                <div class="history-slot-line">
                  <span class="history-slot-key mono">3位</span>
                  <div class="history-read-line">
                    <HistorySearchText
                      class="history-read-code mono"
                      :class="{
                        'is-changed': detailReadonlyView.code3Changed,
                        'is-empty': !detailReadonlyView.code3,
                      }"
                      :segments="textSearch.splitText(detailReadonlyView.code3 || '—', '3')"
                    />
                    <span v-if="detailReadonlyView.code3Changed" class="history-inline-old mono">
                      {{ detailReadonlyView.code3Old || '原缺失' }}
                    </span>
                  </div>
                </div>

                <div class="history-slot-line">
                  <span class="history-slot-key mono">2位</span>
                  <div class="history-read-line">
                    <HistorySearchText
                      class="history-read-code mono"
                      :class="{
                        'is-changed': detailReadonlyView.code2Changed,
                        'is-empty': !detailReadonlyView.code2,
                      }"
                      :segments="textSearch.splitText(detailReadonlyView.code2 || '—', '2')"
                    />
                    <span v-if="detailReadonlyView.code2Changed" class="history-inline-old mono">
                      {{ detailReadonlyView.code2Old || '原缺失' }}
                    </span>
                  </div>
                </div>
              </div>

              <div class="history-codes-right">
                <div class="history-serial-layout">
                  <span class="history-slot-key mono">8位</span>
                  <div v-if="detailReadonlyView.serials.length" class="history-read-serial-grid">
                    <div
                      v-for="(entry, index) in detailReadonlyView.serials"
                      :key="index"
                      class="history-read-serial-cell mono"
                    >
                      <HistorySearchText
                        :class="{ 'is-changed': entry.changed }"
                        :segments="textSearch.splitText(entry.text, '8')"
                      />
                      <span v-if="entry.changed" class="history-inline-old">{{
                        entry.oldText || '原缺失'
                      }}</span>
                    </div>
                  </div>
                  <div v-else class="history-read-line">
                    <span class="history-read-code is-empty mono">—</span>
                    <span
                      v-for="(oldSerial, index) in detailReadonlyView.clearedSerials"
                      :key="index"
                      class="history-inline-old mono"
                    >
                      {{ oldSerial }}
                    </span>
                  </div>
                </div>
              </div>
            </div>

            <div
              v-if="record.reviewed_lines === null && record.backup_lines?.length"
              class="history-backup-lines"
            >
              <span>备用检索文字</span>
              <span v-for="line in record.backup_lines" :key="line" class="mono">{{ line }}</span>
            </div>
          </section>

          <!-- 底部低存在感折叠档案：完整周期编号、复核时间与证据目录。 -->
          <div class="history-detail-more-wrap">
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
              </ElCollapseItem>
            </ElCollapse>
          </div>
        </template>
      </div>

      <template #footer>
        <div class="dialog-actions history-detail-actions">
          <ElButton v-if="!editingRecord" class="history-footer-close" @click="selectedId = ''">
            关闭
          </ElButton>
          <div v-if="record && pending && draft" class="history-review-actions">
            <ElButton
              type="primary"
              :loading="saving"
              :aria-busy="saving"
              :disabled="saving || !evidenceReady || !retainedCount || !frequencyIsValid"
              @click="openReviewConfirmation"
            >
              {{ saving ? (refreshingReview ? '正在更新' : '正在保存') : '完成复核' }}
            </ElButton>
          </div>
          <div v-else-if="record && !pending" class="history-edit-actions">
            <template v-if="editingRecord">
              <ElButton :disabled="saving" @click="cancelRecordEdit">取消</ElButton>
              <ElButton
                type="primary"
                :loading="saving"
                :aria-busy="saving"
                :disabled="saving || !frequencyIsValid"
                @click="requestRecordEditSave"
              >
                {{ saving ? '正在保存' : '保存修改' }}
              </ElButton>
            </template>
            <ElButton
              v-else
              type="primary"
              plain
              :icon="EditPen"
              :disabled="saving"
              @click="startRecordEdit"
            >
              编辑
            </ElButton>
          </div>

          <div
            v-if="record && selectedRecordIndex >= 0 && pageRecords.length > 1"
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

          <span
            v-if="record && pending && evidenceReady"
            class="history-retain-reminder"
            :class="{ 'is-empty': !retainedCount }"
          >
            {{
              retainedCount
                ? `留存 ${retainedCount} / ${evidenceCount ?? 0} 张`
                : '请至少保留 1 张图'
            }}
          </span>
        </div>
      </template>
    </ElDialog>

    <ElDialog
      v-model="frequencyPreviewVisible"
      title="频率截图"
      width="min(1000px, calc(100vw - 40px))"
      append-to-body
      destroy-on-close
      align-center
    >
      <div v-if="frequencyPreviewVisible && frequencyImage" class="history-frequency-preview">
        <AuthenticatedImage :path="frequencyImage.url" alt="频率截图原图" />
      </div>
    </ElDialog>

    <ElDialog
      :model-value="editConfirmVisible"
      :title="editConfirmTitle"
      width="min(460px, calc(100vw - 40px))"
      append-to-body
      align-center
      class="history-review-confirmation"
      @update:model-value="!$event && (editConfirmVisible = false)"
    >
      <div class="edit-confirm-warnings">
        <div v-if="editConfirmEmptyText" class="review-confirm-warning">
          <ElIcon :size="20"><WarningFilled /></ElIcon>
          <span>全部文字为空，保存后将无法通过文字搜索此记录；原始识别文字仍会保留对照。</span>
        </div>
        <div v-if="editConfirmEmptyFrequency" class="review-confirm-warning">
          <ElIcon :size="20"><WarningFilled /></ElIcon>
          <span>确认后，此记录的最终频率将为空；原始采集频率仍会保留对照。</span>
        </div>
      </div>
      <template #footer>
        <ElButton @click="editConfirmVisible = false">取消</ElButton>
        <ElButton type="danger" :disabled="saving" @click="confirmRecordEditSave"
          >确认保存</ElButton
        >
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
          <strong>{{ confirmEvidenceCount }}<small>张</small></strong>
        </div>
        <div class="review-confirm-counter keep">
          <span>保留图片</span>
          <strong>{{ confirmSelectedImageIds.length }}<small>张</small></strong>
        </div>
        <div class="review-confirm-counter drop">
          <span>删除图片</span>
          <strong>{{ confirmDeleteCount }}<small>张</small></strong>
        </div>
      </div>
      <div v-if="confirmVisible" class="review-confirm-thumbnails" aria-label="即将保留的证据图片">
        <AuthenticatedImage
          v-for="(imageId, index) in confirmSelectedImageIds"
          :key="imageId"
          :path="`/records/${encodeURIComponent(confirmCycleId)}/images/${encodeURIComponent(imageId)}?thumbnail=true`"
          :alt="`留存证据图 ${index + 1}`"
        />
      </div>
      <p v-if="confirmMock" class="review-confirm-empty-text">
        模拟预审文字确认后将写入正式复核结果。
      </p>
      <div class="review-confirm-frequency" :class="{ 'is-empty': confirmFrequencyText === '' }">
        <div class="review-confirm-frequency-row">
          <span class="review-confirm-frequency-label">本次最终频率</span>
          <strong class="review-confirm-frequency-value mono">
            {{ confirmFrequencyText ? `${confirmFrequencyText} Hz` : '频率为空' }}
          </strong>
        </div>
        <p v-if="confirmFrequencyText === ''" class="review-confirm-frequency-hint">
          <ElIcon :size="14" aria-hidden="true"><WarningFilled /></ElIcon>
          <span>确认后，此记录的最终频率将留空。</span>
        </p>
      </div>
      <div
        v-if="confirmItems.length === 0"
        class="review-confirm-warning review-confirm-empty-text"
      >
        <ElIcon :size="18"><WarningFilled /></ElIcon>
        <span>全部文字为空，确认后将无法通过文字搜索此记录。</span>
      </div>
      <p v-if="!confirmDeleteCount" class="review-confirm-note">
        <ElIcon :size="15"><CircleCheckFilled /></ElIcon>
        <span>本次将保留全部证据图片，不会删除图片。</span>
      </p>
      <template #footer>
        <ElButton @click="confirmVisible = false">取消</ElButton>
        <ElButton
          :type="confirmDeleteCount ? 'danger' : 'primary'"
          :disabled="saving || !confirmSelectedImageIds.length"
          @click="completeReview"
        >
          {{ confirmDeleteCount ? '确认完成并删除' : '确认完成复核' }}
        </ElButton>
      </template>
    </ElDialog>

    <ElDialog
      v-model="batchVisible"
      :title="batchResult ? '批量复核结果' : '确认批量转为已复核？'"
      width="min(500px, calc(100vw - 40px))"
      append-to-body
      align-center
      :close-on-click-modal="!batchSaving"
      :close-on-press-escape="!batchSaving"
      :show-close="!batchSaving"
      class="history-review-confirmation"
    >
      <p v-if="batchPreview.loading.value" class="batch-review-status" role="status">
        正在核对预审建议和证据图…
      </p>
      <ElAlert
        v-else-if="batchPreview.error.value"
        type="error"
        :closable="false"
        show-icon
        :title="batchPreview.error.value"
        role="alert"
      />
      <ElAlert
        v-if="batchError"
        type="error"
        :closable="false"
        show-icon
        class="batch-review-alert"
        :title="batchError"
        role="alert"
      />
      <template v-if="batchResult">
        <div class="batch-review-summary" role="status">
          成功 {{ batchSummary.succeeded }} 条，跳过 {{ batchSummary.skipped.length }} 条，失败
          {{ batchSummary.failed.length }} 条，实际删除 {{ batchSummary.deleted }} 张。
        </div>
        <p v-if="batchSummary.waiting.length" class="batch-review-subnote">
          已结案，清理待重试 {{ batchSummary.waiting.length }} 条。
        </p>
        <ul
          v-if="
            batchSummary.skipped.length ||
            batchSummary.failed.length ||
            batchSummary.waiting.length
          "
          class="batch-review-issues"
        >
          <li v-for="entry in batchSummary.skipped" :key="entry.cycle_id">
            <span class="mono">{{ entry.cycle_id }}</span>
            <span>跳过：{{ entry.reason }}</span>
          </li>
          <li v-for="entry in batchSummary.failed" :key="entry.cycle_id">
            <span class="mono">{{ entry.cycle_id }}</span>
            <span>失败：{{ entry.reason }}</span>
          </li>
          <li v-for="entry in batchSummary.waiting" :key="entry.cycle_id">
            <span class="mono">{{ entry.cycle_id }}</span>
            <span>已结案，清理待重试（{{ entry.cleanup_failed_count ?? 0 }} 张）</span>
          </li>
        </ul>
      </template>
      <template v-else-if="batchPreview.data.value">
        <div v-if="batchPreview.data.value.entries.length" class="review-confirm-warning">
          <ElIcon :size="20"><WarningFilled /></ElIcon>
          <span>确认后将按预审建议保存文字和留存图片，未选中的皮带图将永久删除。</span>
        </div>
        <div class="review-confirm-counters">
          <div class="review-confirm-counter">
            <span>待转换</span
            ><strong>{{ batchPreview.data.value.entries.length }}<small>条</small></strong>
          </div>
          <div class="review-confirm-counter keep">
            <span>保留皮带图</span
            ><strong>{{ batchPreview.data.value.retained_count }}<small>张</small></strong>
          </div>
          <div class="review-confirm-counter drop">
            <span>预计永久删除</span
            ><strong>{{ batchPreview.data.value.delete_count }}<small>张</small></strong>
          </div>
        </div>
        <div class="batch-review-summary">
          缺少实际 8 位文字 {{ batchPreview.data.value.missing_eight_count }} 条，频率将留空
          {{ batchPreview.data.value.missing_frequency_count }} 条。
        </div>
        <p v-if="batchMock" class="batch-review-note">
          模拟预审文字确认后将写入正式复核结果。
        </p>
        <template v-if="batchPreview.data.value.skipped.length">
          <p class="batch-review-section-title">
            跳过 {{ batchPreview.data.value.skipped.length }} 条
          </p>
          <ul class="batch-review-issues">
            <li v-for="entry in batchPreview.data.value.skipped" :key="entry.cycle_id">
              <span class="mono">{{ entry.cycle_id }}</span>
              <span>{{ entry.reason }}</span>
            </li>
          </ul>
        </template>
      </template>
      <template #footer>
        <ElButton :disabled="batchSaving" @click="batchVisible = false">{{
          batchResult ? '关闭' : '取消'
        }}</ElButton>
        <ElButton
          v-if="!batchResult"
          type="danger"
          :loading="batchSaving"
          :disabled="!batchPreview.data.value?.entries.length || batchPreview.loading.value"
          @click="confirmBatchReview"
          >确认批量结案</ElButton
        >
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

.model-review-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 6px 0 0;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.model-review-toolbar .el-button + .el-button {
  margin-left: 0;
}

.model-review-toolbar .model-review-schedule {
  margin-left: auto;
}

.history-results {
  border-color: var(--mist-border);
  border-radius: 10px;
}

.history-results :deep(.history-row-number .cell),
.history-results :deep(.history-time .cell),
.history-results :deep(.history-record-serial .cell),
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

/* 型号与 8 位编号拆列单行展示，保持全表齐平。 */
.history-results :deep(.history-record-model .cell),
.history-results :deep(.history-record-serial .cell) {
  overflow: hidden;
}

.history-model-cell {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-model-text {
  color: var(--el-text-color-primary);
  font-size: 13px;
  font-weight: 500;
}

.history-serial-text {
  display: inline-flex;
  align-items: baseline;
  max-width: 100%;
  overflow: hidden;
  white-space: nowrap;
  color: var(--el-text-color-regular);
  font-size: 13px;
}

.history-serial-count {
  margin-left: 4px;
  color: var(--el-text-color-secondary);
  font-size: 11px;
  flex: none;
}

.history-original-hit {
  overflow: hidden;
  color: var(--el-text-color-secondary);
  font-size: 11.5px;
  line-height: 16px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 模型预审原 OCR 对照与失败提示条，与弹窗其余通栏保持 24px 统一边距。 */
.history-original-ocr {
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
  padding: 8px 24px;
  background: var(--el-color-primary-light-9);
  border-bottom: 1px solid var(--el-color-primary-light-8);
  box-shadow: inset 3px 0 0 var(--el-color-primary);
  font-size: 12px;
  line-height: 1.5;
}

.history-original-ocr-badge {
  flex: none;
  color: var(--el-color-primary-dark-2);
  font-weight: 600;
}

.history-original-ocr-label {
  flex: none;
  color: var(--el-text-color-secondary);
}

.history-original-ocr-value {
  min-width: 0;
  color: var(--el-text-color-regular);
  overflow-wrap: anywhere;
}

.history-model-error-strip {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 24px;
  background: var(--el-color-danger-light-9);
  border-bottom: 1px solid var(--el-color-danger-light-7);
  box-shadow: inset 3px 0 0 var(--el-color-danger);
  color: var(--el-color-danger-dark-2);
  font-size: 12.5px;
  line-height: 1.5;
}

.history-model-error-strip .el-icon {
  flex: none;
  color: var(--el-color-danger);
}

.history-backup-hit {
  overflow: hidden;
  color: var(--el-color-primary);
  font-size: 12px;
  line-height: 16px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.history-backup-lines {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin-top: 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  overflow-wrap: anywhere;
}

.history-ocr-empty {
  color: var(--el-text-color-placeholder);
}

.history-ocr-plain {
  color: var(--el-text-color-primary);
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

/* 周期详情弹窗：880px 紧凑宽度、自适应高度，顶部暗房与下方矩阵尽量一屏看全。 */
:global(.el-dialog.history-record-dialog) {
  width: min(880px, calc(100vw - 40px));
  height: auto;
  max-height: min(820px, 90dvh);
  display: flex;
  flex-direction: column;
  gap: 0;
  padding: 0;
  border-radius: 14px;
  overflow: hidden;
}

:global(.history-record-dialog .el-dialog__header) {
  height: 0;
  padding: 0;
  margin: 0;
  overflow: hidden;
  border: 0;
  flex: none;
}

:global(.history-record-dialog .el-dialog__body) {
  display: flex;
  flex-direction: column;
  min-height: 0;
  flex: 1;
  padding: 0;
  overflow: hidden;
}

:global(.history-record-dialog .el-dialog__footer) {
  padding: 0;
  flex: none;
}

.history-detail-scroll {
  min-height: 0;
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 0;
  overflow-y: auto;
}

.history-detail-scroll :deep(.evidence-darkroom-stage) {
  min-height: 248px;
}

.history-detail-scroll :deep(.evidence-detail-viewer .evidence-detail-canvas) {
  height: 264px;
}

.history-detail-scroll > * {
  flex-shrink: 0;
}

.history-detail-empty-shell {
  position: relative;
  flex: 1;
  min-height: 360px;
  padding: 28px 24px;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 14px;
}

.history-empty-close {
  position: absolute;
  top: 14px;
  right: 14px;
  width: 30px;
  height: 30px;
  border-radius: 8px;
  border: 1px solid var(--mist-border);
  background: var(--mist-surface);
  color: var(--el-text-color-secondary);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}

.history-empty-close:hover {
  background: var(--mist-surface-muted);
  color: var(--el-text-color-primary);
}

.history-darkroom-close {
  width: 31px;
  height: 31px;
  border-radius: 9px;
  border: 1px solid rgb(255 255 255 / 12%);
  background: rgb(14 18 26 / 78%);
  color: rgb(226 232 240 / 85%);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition:
    background-color var(--motion-state) ease,
    color var(--motion-state) ease;
}

.history-darkroom-close:hover {
  background: rgb(255 255 255 / 18%);
  color: var(--el-color-white);
}

/* 中段通栏仪器抬头条：左侧上下主次排列避免折行，右侧居中对齐频率区。 */
.history-telemetry-strip {
  display: flex;
  flex-direction: column;
  padding: 10px 24px;
  background: var(--mist-surface-subtle);
  border-bottom: 1px solid var(--mist-border-soft);
}

.history-telemetry-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  flex-wrap: wrap;
}

.history-telemetry-left {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.history-telemetry-title {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.history-telemetry-right {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  margin-left: auto;
  flex-wrap: wrap;
}

.history-telemetry-machine {
  font-size: 15px;
  font-weight: 650;
  color: var(--el-text-color-primary);
  white-space: nowrap;
}

.history-detail-status {
  flex: none;
  border: 0;
  border-radius: 999px;
}

.history-strip-sep {
  width: 1px;
  height: 14px;
  background: var(--mist-border);
  flex: none;
}

.history-telemetry-times {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.3;
  flex-wrap: wrap;
}

.history-time-dash,
.history-detail-duration {
  color: var(--el-text-color-placeholder);
  font-style: normal;
}

.history-copy-ocr-btn {
  border: 0;
  background: transparent;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  padding: 4px 8px;
  border-radius: 6px;
  cursor: pointer;
  transition:
    background-color var(--motion-state) ease,
    color var(--motion-state) ease;
}

.history-copy-ocr-btn:hover:not(:disabled) {
  background: var(--mist-surface-muted);
  color: var(--el-color-primary);
}

.history-detail-frequency {
  color: var(--el-text-color-primary);
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.02em;
  line-height: 1.1;
}

.history-detail-frequency.is-empty {
  color: var(--el-text-color-placeholder);
  font-weight: 500;
}

.history-detail-frequency-unit {
  color: var(--el-text-color-secondary);
  font-size: 12.5px;
  font-weight: 500;
  letter-spacing: 0;
}

.history-detail-metric-freq {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.history-frequency-inline {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.history-frequency-input {
  width: 124px;
  flex: none;
}

.history-frequency-unit {
  color: var(--el-text-color-secondary);
  font-size: 11.5px;
  font-weight: 500;
}

.history-original-frequency {
  display: inline-flex;
  align-items: center;
  height: 22px;
  padding: 0 7px;
  border-radius: 5px;
  background: var(--mist-surface-muted);
  border: 1px solid var(--mist-border-soft);
  color: var(--el-text-color-secondary);
  font-size: 11.5px;
  line-height: 1;
  white-space: nowrap;
}

/* 仅在有校验或范围加载反馈时展开的极细状态栏。 */
.history-frequency-feedback {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 6px 10px;
  margin-top: 8px;
  padding-top: 7px;
  border-top: 1px dashed var(--mist-border-soft);
  font-size: 12px;
}

.history-frequency-feedback .history-review-error {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin: 0;
}

.history-frequency-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.history-frequency-retry-btn {
  height: 22px;
  min-height: 22px;
  padding: 0 6px;
  font-size: 12px;
}

/* 将频率缩略图紧贴读数，并保留键盘聚焦提示。 */
.history-frequency-thumbnail {
  flex: none;
  width: 56px;
  height: 36px;
  padding: 0;
  overflow: hidden;
  border: 1px solid var(--mist-border);
  border-radius: 6px;
  background: var(--mist-darkroom-bg);
  cursor: zoom-in;
}

.history-frequency-thumbnail:focus-visible {
  outline: 2px solid var(--el-color-primary);
  outline-offset: 2px;
}

.history-frequency-thumbnail :deep(.authenticated-image),
.history-frequency-thumbnail :deep(.image-placeholder) {
  min-height: 0;
  padding: 0;
}

.history-frequency-thumbnail :deep(.image-placeholder span) {
  display: none;
}

.history-frequency-preview {
  height: min(70vh, 680px);
  background: var(--mist-darkroom-bg);
}

/* 醒目警告通栏：待复核时高辨识度呈现复核原因。 */
.history-alert-strip {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 24px;
  background: var(--mist-amber-alert-bg);
  border-bottom: 1px solid var(--mist-amber-alert-border);
  box-shadow: inset 4px 0 0 var(--mist-amber-solid);
}

.history-alert-strip.is-readonly {
  background: var(--mist-amber-muted-bg);
  border-bottom-color: var(--mist-border-soft);
  box-shadow: inset 3px 0 0 var(--mist-amber-alert-border);
}

.history-alert-badge {
  flex: none;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: var(--mist-amber-solid);
  color: var(--el-color-white);
  font-size: 11px;
  font-weight: 800;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.history-alert-strip.is-readonly .history-alert-badge {
  width: 16px;
  height: 16px;
  background: var(--mist-amber-alert-border);
  color: var(--mist-amber-strong);
}

.history-detail-reason {
  margin: 0;
  min-width: 0;
  color: var(--mist-amber-strong);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.45;
}

.history-alert-strip.is-readonly .history-detail-reason {
  color: var(--el-text-color-regular);
  font-size: 12px;
  font-weight: 500;
}

.history-detail-notices {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 24px 0;
}

.history-copy-error {
  margin: 0;
  color: var(--el-color-danger);
  font-size: 12px;
}

/* 下方对称「左三单值 · 右双列 8 位」字符矩阵。 */
.history-codes-section {
  padding: 16px 24px 12px;
  background: var(--mist-surface);
}

.history-review-editor {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.history-codes-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  align-items: start;
}

.history-codes-left {
  padding-right: 20px;
  border-right: 1px solid var(--mist-border-soft);
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.history-codes-right {
  padding-left: 20px;
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.history-slot-line {
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr);
  align-items: start;
  gap: 10px;
}

.history-slot-key {
  font-size: 11.5px;
  font-weight: 600;
  line-height: 36px;
  color: var(--el-text-color-placeholder);
  text-align: right;
}

.history-slot-key.is-warn {
  color: var(--mist-amber-strong);
  font-weight: 700;
}

.history-slot-control-col {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.history-slot-control-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.history-input-full {
  flex: 1;
  min-width: 0;
}

.history-input-short {
  width: 136px;
  flex: none;
}

.history-mono-input :deep(.el-input__wrapper) {
  min-height: 36px;
  height: 36px;
  border-radius: 7px;
  background: var(--mist-surface-subtle);
  box-shadow: 0 0 0 1px var(--mist-border) inset;
}

.history-mono-input :deep(.el-input__wrapper:hover) {
  background: var(--mist-surface);
}

.history-mono-input :deep(.el-input__wrapper.is-focus) {
  background: var(--mist-surface);
  box-shadow:
    0 0 0 1px var(--el-color-primary) inset,
    0 0 0 3px var(--el-color-primary-light-9);
}

.history-mono-input :deep(.el-input__inner) {
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  font-variant-numeric: tabular-nums;
  font-size: 13.5px;
  font-weight: 500;
  color: var(--el-text-color-primary);
}

.history-input-full :deep(.el-input__inner) {
  font-size: 14px;
  font-weight: 600;
}

.history-input-short :deep(.el-input__inner) {
  letter-spacing: 0.05em;
}

.history-mono-input.history-frequency-input :deep(.el-input__wrapper) {
  min-height: 32px;
  height: 32px;
  padding: 0 9px;
  background: var(--mist-surface);
}

.history-mono-input.history-frequency-input :deep(.el-input__inner) {
  font-size: 14.5px;
  font-weight: 700;
  letter-spacing: -0.01em;
}

.history-mono-input.is-edited :deep(.el-input__wrapper) {
  background: var(--mist-surface);
  box-shadow:
    inset 3px 0 0 var(--el-color-primary),
    0 0 0 1px var(--el-color-primary-light-5) inset;
}

.history-mono-input.is-missing :deep(.el-input__wrapper) {
  background: var(--mist-amber-alert-bg);
  box-shadow:
    0 0 0 1.5px var(--mist-amber-solid) inset,
    0 0 0 3px rgb(217 119 6 / 12%);
}

.history-mono-input.history-review-invalid :deep(.el-input__wrapper),
.history-review-invalid :deep(.el-input__wrapper) {
  box-shadow: 0 0 0 1.5px var(--el-color-danger) inset;
}

.history-review-invalid-icon {
  color: var(--el-color-danger);
}

.history-inline-warn-badge {
  flex: none;
  height: 20px;
  padding: 0 7px;
  border-radius: 4px;
  background: var(--mist-amber-solid);
  color: var(--el-color-white);
  font-size: 11px;
  font-weight: 600;
  display: inline-flex;
  align-items: center;
}

.history-inline-old {
  font-size: 11.5px;
  color: var(--el-text-color-placeholder);
  text-decoration: line-through;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.history-serial-layout {
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr);
  align-items: start;
  gap: 10px;
}

.history-serial-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 11px 10px;
}

.history-serial-cell-wrap {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.history-serial-cell {
  position: relative;
  display: flex;
  align-items: center;
}

.history-serial-cell .el-input {
  width: 100%;
}

.history-serial-cell :deep(.el-input__wrapper) {
  padding-right: 28px;
}

.history-review-remove {
  position: absolute;
  right: 5px;
  z-index: 2;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--el-text-color-placeholder);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  opacity: 0;
  transition:
    opacity var(--motion-state) ease,
    background-color var(--motion-state) ease,
    color var(--motion-state) ease;
}

.history-serial-cell:hover .history-review-remove,
.history-serial-cell:focus-within .history-review-remove {
  opacity: 1;
}

.history-review-remove:hover {
  color: var(--el-color-danger);
  background: var(--el-color-danger-light-9);
}

.history-review-add {
  height: 36px;
  border-radius: 7px;
  border: 1px dashed var(--mist-border);
  background: transparent;
  color: var(--el-text-color-placeholder);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition:
    border-color var(--motion-state) ease,
    background-color var(--motion-state) ease,
    color var(--motion-state) ease;
}

.history-review-add:hover {
  border-color: var(--el-color-primary-light-5);
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}

.history-review-error {
  margin: 0;
  color: var(--el-color-danger);
  font-size: 12px;
}

.history-review-alerts {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* 只读态（已复核 / 正常）：同款左三右二纯净排版。 */
.history-readonly-plain {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
}

.history-readonly-empty {
  color: var(--el-text-color-placeholder);
  font-size: 13px;
}

.history-read-line {
  min-height: 36px;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 4px 2px;
  border-bottom: 1px solid var(--mist-border-soft);
  flex-wrap: wrap;
}

.history-read-main {
  font-size: 15px;
  font-weight: 650;
  color: var(--el-text-color-primary);
  overflow-wrap: anywhere;
}

.history-read-code {
  font-size: 14px;
  font-weight: 550;
  color: var(--el-text-color-primary);
  letter-spacing: 0.03em;
}

.history-read-main.is-changed,
.history-read-code.is-changed,
.history-read-serial-cell .is-changed {
  color: var(--el-color-primary);
  font-weight: 700;
}

.history-read-main.is-empty,
.history-read-code.is-empty {
  color: var(--el-text-color-placeholder);
  font-weight: 400;
}

.history-read-serial-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 14px;
}

.history-read-serial-cell {
  min-height: 36px;
  display: flex;
  align-items: center;
  gap: 8px;
  border-bottom: 1px solid var(--mist-border-soft);
  font-size: 13.5px;
  color: var(--el-text-color-regular);
  flex-wrap: wrap;
}

/* 低存在感更多信息折叠区。 */
.history-detail-more-wrap {
  padding: 0 24px 12px;
}

.history-detail-identifiers {
  border-top: 1px solid var(--mist-border-soft);
  border-bottom: 0;
}

.history-detail-identifiers :deep(.el-collapse-item__header) {
  height: 36px;
  border-bottom: 0;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  font-weight: 500;
}

.history-detail-identifiers :deep(.el-collapse-item__wrap) {
  border-bottom: 0;
}

.history-detail-identifiers :deep(.el-collapse-item__content) {
  padding-bottom: 8px;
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

/* 统一底栏：视觉左侧为翻条器，视觉右侧为留存统计与主操作。 */
.history-detail-actions {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 10px;
  margin: 0;
  padding: 10px 24px;
  background: var(--mist-surface-subtle);
  border-top: 1px solid var(--mist-border-soft);
}

.history-detail-pager {
  order: 1;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.history-pager-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  height: 28px;
  padding: 0 9px;
  border-radius: 6px;
  border: 1px solid var(--mist-border);
  background: var(--mist-surface);
  color: var(--el-text-color-regular);
  font-size: 12px;
  cursor: pointer;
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
  color: var(--mist-amber-strong);
  background: var(--mist-amber-alert-bg);
  border-color: var(--mist-amber-alert-border);
  font-weight: 500;
}

.history-pager-index {
  min-width: 42px;
  text-align: center;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.history-retain-reminder {
  order: 3;
  margin-left: auto;
  color: var(--el-color-success);
  font-size: 12px;
  font-weight: 500;
}

.history-retain-reminder.is-empty {
  color: var(--mist-amber-strong);
  font-weight: 600;
}

.history-footer-close {
  order: 4;
}

.history-detail-actions:not(:has(.history-retain-reminder)) .history-footer-close {
  margin-left: auto;
}

.history-detail-actions .history-review-actions,
.history-detail-actions .history-edit-actions {
  order: 5;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.history-detail-actions:not(:has(.history-footer-close)) .history-edit-actions {
  margin-left: auto;
}

.history-detail-actions .history-review-actions .el-button + .el-button,
.history-detail-actions .history-edit-actions .el-button + .el-button {
  margin-left: 0;
}

.edit-confirm-warnings {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.review-confirm-empty-text {
  margin-top: 12px;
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

.review-confirm-thumbnails {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  max-height: 140px;
  margin-top: 10px;
  overflow: auto;
}

.review-confirm-thumbnails :deep(.authenticated-image) {
  width: 88px;
  height: 58px;
  overflow: hidden;
  border-radius: 4px;
  background: var(--el-fill-color-light);
}

.review-confirm-thumbnails :deep(img) {
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.batch-review-status {
  margin: 0;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.batch-review-alert {
  margin-top: 10px;
}

.batch-review-summary {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--el-fill-color-light);
  border: 1px solid var(--mist-border-soft);
  color: var(--el-text-color-regular);
  font-size: 12.5px;
  line-height: 1.6;
}

.batch-review-note {
  margin: 10px 0 0;
  padding: 8px 12px;
  border-radius: 8px;
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary-dark-2);
  font-size: 12px;
  line-height: 1.5;
}

.batch-review-subnote,
.batch-review-section-title {
  margin: 12px 0 6px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  font-weight: 500;
}

.batch-review-issues {
  margin: 6px 0 0;
  padding: 4px 12px;
  max-height: 160px;
  list-style: none;
  overflow: auto;
  border-radius: 8px;
  border: 1px solid var(--mist-border-soft);
  background: var(--mist-surface-subtle);
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.batch-review-issues li {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  padding: 6px 0;
  color: var(--el-text-color-regular);
}

.batch-review-issues li + li {
  border-top: 1px solid var(--mist-border-soft);
}

.batch-review-issues .mono {
  color: var(--el-text-color-secondary);
  flex: none;
}

.review-confirm-frequency {
  margin-top: 12px;
  padding: 11px 14px;
  border-radius: 10px;
  background: var(--el-fill-color-light);
  border: 1px solid var(--mist-border-soft);
}

.review-confirm-frequency.is-empty {
  background: var(--mist-amber-alert-bg);
  border-color: var(--mist-amber-alert-border);
}

.review-confirm-frequency-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
}

.review-confirm-frequency-label {
  color: var(--muted);
  font-size: 12.5px;
}

.review-confirm-frequency-value {
  color: var(--el-text-color-primary);
  font-size: 18px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.review-confirm-frequency.is-empty .review-confirm-frequency-value {
  color: var(--mist-amber-strong);
  font-size: 14px;
  font-weight: 600;
}

.review-confirm-frequency-hint {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 6px 0 0;
  color: var(--mist-amber-strong);
  font-size: 12px;
  line-height: 1.5;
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

/* 窄窗口下左三右二矩阵自然收拢为单列。 */
@media (max-width: 780px) {
  .history-codes-grid {
    grid-template-columns: minmax(0, 1fr);
    gap: 16px;
  }
  .history-codes-left {
    padding-right: 0;
    border-right: 0;
    padding-bottom: 14px;
    border-bottom: 1px solid var(--mist-border-soft);
  }
  .history-codes-right {
    padding-left: 0;
  }
}

@media (max-width: 600px) {
  :global(.el-dialog.history-record-dialog) {
    height: calc(100dvh - 32px);
  }
  .history-serial-grid,
  .history-read-serial-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
