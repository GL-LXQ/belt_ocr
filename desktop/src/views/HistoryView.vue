<script setup lang="ts">
import { computed, onDeactivated, reactive, ref, watch } from 'vue'
import { ArrowRight, CopyDocument, Loading } from '@element-plus/icons-vue'
import { api, errorText } from '../lib/api'
import {
  effectiveLines,
  formatDate,
  formatFrequency,
  reviewLabels,
  reviewStatus,
} from '../lib/format'
import type { CycleRecord, ReviewResult } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import { useRecords } from '../composables/useRecords'
import RecordFilters from '../components/RecordFilters.vue'
import StatePanel from '../components/StatePanel.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
import EvidenceViewer from '../components/EvidenceViewer.vue'
const { filters, machines, data, loading, error, stale, revision, load, search, reset } =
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
const draft = computed(() => drafts[selectedId.value])
const pending = computed(() => record.value && reviewStatus(record.value) === 'pending')
const retainedCount = computed(() => selectedEvidenceImageIds.value.length)
const deleteCount = computed(() =>
  evidenceCount.value == null ? null : Math.max(0, evidenceCount.value - retainedCount.value),
)
const evidenceReady = computed(
  () =>
    evidenceState.value === 'available' && evidenceCount.value != null && evidenceCount.value > 0,
)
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
function openReviewConfirmation(useEditedText: boolean) {
  if (!record.value || !draft.value || !pending.value || saving.value) return
  if (!evidenceReady.value) {
    saveError.value = '证据图片列表尚未成功加载，无法完成复核。'
    return
  }
  if (!selectedEvidenceImageIds.value.length) {
    saveError.value = '请至少选择一张留存证据图片。'
    return
  }
  confirmText.value = useEditedText ? draft.value.text : null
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
</script>
<template>
  <div class="page-stack">
    <p class="page-description">从皮带文字，找到每一次周期</p>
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
          <ElTableColumn label="序号" width="64" align="center" class-name="history-row-number">
            <template #default="{ $index }">{{
              ((data?.page ?? 1) - 1) * (data?.page_size ?? 20) + $index + 1
            }}</template>
          </ElTableColumn>
          <ElTableColumn
            prop="machine_name"
            label="机器"
            min-width="130"
            show-overflow-tooltip
            class-name="history-machine-name"
          />
          <ElTableColumn label="时间" min-width="180">
            <template #default="{ row: item }"
              ><time>{{ formatDate(item.finish_time) }}</time></template
            >
          </ElTableColumn>
          <ElTableColumn
            label="OCR 结果摘要"
            min-width="220"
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
            min-width="125"
            align="right"
            class-name="history-frequency"
          >
            <template #default="{ row: item }"
              >{{ formatFrequency(item.final_frequency_hz)
              }}<template v-if="item.final_frequency_hz != null"> Hz</template></template
            >
          </ElTableColumn>
          <ElTableColumn label="状态" width="110" align="center" class-name="history-status">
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
          <ElTableColumn label="操作" width="90" fixed="right" align="center">
            <template #default="{ row: item }"
              ><ElButton
                text
                type="primary"
                class="history-view-button"
                :aria-label="`查看周期 ${item.cycle_id}`"
                :disabled="loading || stale"
                @click="selectedId = item.cycle_id"
                >查看<ElIcon><ArrowRight /></ElIcon></ElButton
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
          <ElDescriptions
            class="history-detail-summary"
            :column="2"
            border
            size="small"
            aria-label="周期概况"
          >
            <ElDescriptionsItem label="机器">{{ record.machine_name }}</ElDescriptionsItem>
            <ElDescriptionsItem label="完成时间">
              <time>{{ formatDate(record.finish_time) }}</time>
            </ElDescriptionsItem>
            <ElDescriptionsItem label="开始时间">{{
              formatDate(record.start_time)
            }}</ElDescriptionsItem>
            <ElDescriptionsItem label="最终频率">
              <strong class="history-detail-frequency"
                >{{ formatFrequency(record.final_frequency_hz)
                }}<template v-if="record.final_frequency_hz != null"> Hz</template></strong
              >
            </ElDescriptionsItem>
            <ElDescriptionsItem v-if="record.needs_review" label="复核原因" :span="2">
              <p class="history-reason-text">{{ record.review_reason || '--' }}</p>
            </ElDescriptionsItem>
          </ElDescriptions>
          <ElRow class="history-result-row" :gutter="12">
            <ElCol :xs="24" :sm="record.reviewed_at ? 12 : 24">
              <ElCard class="history-result-card history-original-result" shadow="never">
                <template #header>
                  <span class="history-result-title">OCR 识别结果</span>
                </template>
                <p class="history-result-text">{{ record.recognized_lines.join('\n') || '--' }}</p>
              </ElCard>
            </ElCol>
            <ElCol v-if="record.reviewed_at" :xs="24" :sm="12">
              <ElCard class="history-result-card history-final-result" shadow="never">
                <template #header>
                  <div class="history-result-heading">
                    <span class="history-result-title">人工最终结果</span>
                    <ElTag disable-transitions type="success" size="small" effect="light"
                      >已确认</ElTag
                    >
                  </div>
                </template>
                <p class="history-result-text">{{ effectiveLines(record).join('\n') || '--' }}</p>
              </ElCard>
            </ElCol>
          </ElRow>
          <ElCard v-if="pending && draft" class="history-review-card" shadow="never">
            <template #header>
              <span id="history-review-title" class="history-result-title">人工复核</span>
            </template>
            <div
              class="history-review-editor"
              role="group"
              aria-labelledby="history-review-title"
              :aria-busy="saving"
            >
              <label for="history-review-text">可修正 OCR 结果，每行一条</label>
              <ElInput
                type="textarea"
                :rows="5"
                id="history-review-text"
                v-model="draft.text"
                :disabled="saving"
                spellcheck="false"
                placeholder="输入已核实的文字"
              />
              <ElAlert
                type="error"
                :closable="false"
                v-if="saveError"
                role="alert"
                :title="saveError"
              />
              <p class="history-evidence-statistics">
                本周期证据图片：{{ evidenceCount == null ? '未确认' : `${evidenceCount} 张` }} ·
                已选择保留：{{ retainedCount }} 张 · 确认后将删除：{{
                  deleteCount == null ? '未确认' : `${deleteCount} 张`
                }}
              </p>
              <p v-if="!evidenceReady" class="muted">
                证据图片列表尚未成功加载或没有可选择的图片，无法完成复核。
              </p>
              <p v-else-if="!retainedCount" class="muted">请至少选择一张留存证据图片。</p>
            </div>
          </ElCard>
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
          <EvidenceViewer
            :key="`${record.cycle_id}-${record.reviewed_at || 'pending'}-${record.evidence_cleanup_pending || false}-${record.evidence_cleanup_failed_count || 0}`"
            :cycle-id="record.cycle_id"
            :selectable="Boolean(pending) && !saving"
            v-model:selected-image-ids="selectedEvidenceImageIds"
            @status="updateEvidenceStatus"
            compact
          />
          <ElDescriptions
            class="history-detail-identifiers"
            :column="2"
            border
            size="small"
            aria-label="记录信息"
          >
            <ElDescriptionsItem label="周期编号">
              <span>{{ record.cycle_id }}</span
              ><ElButton
                text
                circle
                :icon="CopyDocument"
                aria-label="复制周期编号"
                :loading="copying"
                :disabled="copying"
                :aria-busy="copying"
                @click="copyCycleId"
              />
            </ElDescriptionsItem>
            <ElDescriptionsItem v-if="record.reviewed_at" label="复核时间">{{
              formatDate(record.reviewed_at)
            }}</ElDescriptionsItem>
            <ElDescriptionsItem label="证据目录" :span="2">{{
              record.evidence_directory || '--'
            }}</ElDescriptionsItem>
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
        </template>
      </div>
      <template #footer>
        <div class="dialog-actions history-detail-actions">
          <ElButton @click="selectedId = ''">关闭</ElButton>
          <div v-if="record && pending && draft" class="history-review-actions">
            <ElButton
              :disabled="saving || !evidenceReady || !retainedCount"
              @click="openReviewConfirmation(false)"
            >
              确认无误
            </ElButton>
            <ElButton
              type="primary"
              :loading="saving"
              :aria-busy="saving"
              :disabled="saving || !evidenceReady || !retainedCount"
              @click="openReviewConfirmation(true)"
            >
              {{ saving ? (refreshingReview ? '正在更新' : '正在保存') : '保存并完成复核' }}
            </ElButton>
          </div>
        </div>
      </template>
    </ElDialog>
    <ElDialog
      v-model="confirmVisible"
      title="确认完成复核？"
      width="500px"
      append-to-body
      align-center
      class="history-review-confirmation"
    >
      <p>确认复核完成后，系统将保留已选中的证据图片，未选中的图片将被永久删除，且无法恢复。</p>
      <p>本周期图片：{{ evidenceCount }} 张</p>
      <p>保留图片：{{ confirmSelectedImageIds.length }} 张</p>
      <p>删除图片：{{ Math.max(0, (evidenceCount || 0) - confirmSelectedImageIds.length) }} 张</p>
      <p v-if="evidenceCount === confirmSelectedImageIds.length">
        本次将保留全部证据图片，不会删除图片。
      </p>
      <template #footer>
        <ElButton @click="confirmVisible = false">取消</ElButton>
        <ElButton
          type="primary"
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
/* 详情标题和底部操作固定，卡片正文在同一区域滚动。 */
:global(.el-dialog.history-record-dialog) {
  width: min(800px, calc(100vw - 40px));
  height: min(740px, calc(100dvh - 80px));
  max-height: calc(100dvh - 40px);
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
/* 概况表只用主色突出最终频率，其他字段保持描述列表默认样式。 */
.history-detail-frequency {
  color: var(--el-color-primary);
  font-size: 15px;
  font-weight: 600;
}
.history-reason-text {
  margin: 0;
  line-height: 1.7;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
/* 原始结果与人工最终结果并排展示，同一行的两张卡片等高。 */
.history-result-row :deep(.el-col) {
  display: flex;
}
.history-result-card,
.history-review-card {
  --el-card-border-radius: 12px;
  --el-card-padding: 16px;
}
.history-result-card {
  flex: 1;
  min-width: 0;
}
.history-original-result {
  --el-card-border-color: var(--el-border-color-light);
  --el-card-bg-color: var(--el-fill-color-light);
}
.history-final-result {
  --el-card-border-color: var(--el-color-primary-light-7);
  --el-card-bg-color: var(--el-color-primary-light-9);
}
.history-result-card :deep(.el-card__header) {
  padding: 10px 16px;
}
.history-result-title {
  color: var(--el-text-color-primary);
  font-size: 13px;
  font-weight: 600;
}
.history-result-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.history-result-text {
  margin: 0;
  color: var(--el-text-color-regular);
  font-size: 13px;
  line-height: 1.7;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
/* 待复核记录使用警告色卡片，提交操作移到弹窗底部。 */
.history-review-card {
  --el-card-border-color: var(--el-color-warning-light-7);
}
.history-review-card :deep(.el-card__header) {
  padding: 10px 16px;
}
.history-review-editor {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.history-review-editor label {
  color: var(--muted);
  font-size: 12px;
}
.history-review-editor :deep(textarea) {
  min-height: 125px;
}
.history-evidence-statistics {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
}
@media (max-width: 600px) {
  :global(.el-dialog.history-record-dialog) {
    padding: 18px;
    height: calc(100dvh - 40px);
  }
}
</style>
