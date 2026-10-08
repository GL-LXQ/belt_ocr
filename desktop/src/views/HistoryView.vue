<script setup lang="ts">
import { computed, onDeactivated, reactive, ref, watch } from 'vue'
import { ArrowRight, Check, CopyDocument, Loading } from '@element-plus/icons-vue'
import { api, errorText } from '../lib/api'
import {
  effectiveLines,
  formatDate,
  formatFrequency,
  reviewLabels,
  reviewStatus,
} from '../lib/format'
import type { CycleRecord } from '../lib/types'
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
  if (value && drafts[value.cycle_id] && !drafts[value.cycle_id].initialized) {
    drafts[value.cycle_id].text = effectiveLines(value).join('\n')
    drafts[value.cycle_id].initialized = true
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
  const id = record.value.cycle_id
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
        <ElAlert type="error" :closable="false" v-if="record && detail.error.value" role="alert">
          详情更新失败，显示上次读取结果：{{ detail.error.value }}
          <ElButton text size="small" @click="readDetail">重新读取</ElButton>
        </ElAlert>
        <ElAlert type="success" :closable="false" show-icon v-if="saveMessage" role="status">
          {{ saveMessage }}
        </ElAlert>
        <template v-if="record">
          <section class="history-summary-card" aria-label="周期摘要">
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
                <span
                  ><ElIcon :size="14"><Check /></ElIcon>已确认</span
                >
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
            <ElInput
              type="textarea"
              :rows="5"
              id="history-review-text"
              v-model="draft.text"
              :disabled="saving"
              spellcheck="false"
              placeholder="输入已核实的文字"
            />
            <ElAlert type="error" :closable="false" v-if="saveError" role="alert">{{
              saveError
            }}</ElAlert>
            <div class="history-review-actions">
              <ElButton :disabled="saving" @click="completeReview(false)"> 确认无误 </ElButton>
              <ElButton
                type="primary"
                :loading="saving"
                :aria-busy="saving"
                :disabled="saving"
                @click="completeReview(true)"
              >
                {{ saving ? (refreshingReview ? '正在更新' : '正在保存') : '保存并完成复核' }}
              </ElButton>
            </div>
          </section>
          <EvidenceViewer :key="record.cycle_id" :cycle-id="record.cycle_id" compact />
          <ElDescriptions
            class="history-record-meta"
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
            <ElDescriptionsItem label="开始时间">{{
              formatDate(record.start_time)
            }}</ElDescriptionsItem>
            <ElDescriptionsItem label="结束时间">{{
              formatDate(record.finish_time)
            }}</ElDescriptionsItem>
            <ElDescriptionsItem label="证据目录" :span="2">{{
              record.evidence_directory || '--'
            }}</ElDescriptionsItem>
          </ElDescriptions>
          <ElAlert type="success" :closable="false" show-icon v-if="copyMessage" role="status">
            {{ copyMessage }}
          </ElAlert>
          <ElAlert type="error" :closable="false" v-if="copyError" role="alert">{{
            copyError
          }}</ElAlert>
        </template>
      </div>
      <div class="dialog-actions history-detail-actions">
        <ElButton @click="selectedId = ''">关闭</ElButton>
      </div>
    </ElDialog>
  </div>
</template>

<style scoped>
/* 详情标题和底部关闭固定，卡片正文在同一区域滚动。 */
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
.history-review-editor :deep(textarea) {
  min-height: 125px;
}
.history-review-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  flex-wrap: wrap;
}
@media (max-width: 600px) {
  :global(.el-dialog.history-record-dialog) {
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
}
</style>
