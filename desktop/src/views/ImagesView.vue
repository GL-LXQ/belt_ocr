<script setup lang="ts">
import { computed, onDeactivated, ref } from 'vue'
import { LoaderCircle } from 'lucide-vue-next'
import { api } from '../lib/api'
import { useRequest } from '../composables/useRequest'
import type { Measurement } from '../lib/types'
import { formatDate } from '../lib/format'
import { useRecords } from '../composables/useRecords'
import RecordFilters from '../components/RecordFilters.vue'
import StatePanel from '../components/StatePanel.vue'
import PaginationBar from '../components/PaginationBar.vue'
import ResultsRegion from '../components/ResultsRegion.vue'
import EvidenceCard from '../components/EvidenceCard.vue'
import EvidenceViewer from '../components/EvidenceViewer.vue'
import AppDialog from '../components/AppDialog.vue'
const { filters, machines, data, loading, error, stale, revision, load, search, reset } =
  useRecords(12)
const selectedId = ref('')
const detail = useRequest<{ record: Measurement | null }>()
const selected = computed(() => detail.data.value?.record)
/**
 * 读取最新测量详情后显示证据。
 * Args: record: 用户选中的测量记录。
 * Returns: Promise<void>；仅当前选择更新详情。
 */
async function openRecord(record: Measurement) {
  if (loading.value || stale.value) return
  selectedId.value = record.session_id
  await detail.run(
    (signal) => api(`/records/${encodeURIComponent(record.session_id)}`, { signal }),
    true,
  )
}
/**
 * 关闭证据详情并取消待完成请求。
 * Args: 无。
 * Returns: 无；选中标识和详情清空。
 */
function closeRecord() {
  selectedId.value = ''
  detail.cancel()
  detail.data.value = null
}
onDeactivated(closeRecord)
</script>
<template>
  <div class="page-stack">
    <p class="page-description">
      按测量整理视觉证据。图片在需要时读取，保留每一张的原始比例与完整信息。
    </p>
    <RecordFilters
      v-model="filters"
      :machines="machines"
      :loading="loading"
      @search="search"
      @reset="reset"
    />
    <section class="evidence-results" aria-labelledby="evidence-results-title" :aria-busy="loading">
      <div class="section-heading evidence-results-heading">
        <h2 id="evidence-results-title">测量证据</h2>
        <span>{{ data?.total ?? '—' }} 组测量</span>
      </div>
      <ResultsRegion
        :busy="loading && Boolean(data)"
        :blocked="Boolean(data) && (loading || stale)"
        :revision="revision"
      >
        <template #feedback>
          <p v-if="data && loading" class="record-update-feedback evidence-refresh" role="status">
            <LoaderCircle class="spin" :size="14" aria-hidden="true" />正在更新，显示上次查询结果
          </p>
          <p v-else-if="data && error" class="inline-error record-update-error" role="alert">
            更新失败，显示上次查询结果：{{ error }}
            <button class="button ghost small" @click="load()">重新读取</button>
          </p>
        </template>
        <StatePanel
          :loading="loading && !data"
          :error="data ? '' : error"
          :empty="Boolean(data && !data.records.length)"
          :title="stale ? '上次查询没有测量证据' : '暂无测量证据'"
          @retry="load()"
        />
        <div v-if="data?.records.length" class="evidence-grid">
          <EvidenceCard
            v-for="record in data.records"
            :key="record.session_id"
            :record="record"
            :disabled="loading || stale"
            @open="openRecord(record)"
          />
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
        </template>
      </ResultsRegion>
    </section>
    <AppDialog
      :open="Boolean(selectedId)"
      title="测量证据"
      :description="
        selected ? `${selected.machine_name} · ${formatDate(selected.finish_time)}` : ''
      "
      wide
      @update:open="
        ($event) => {
          if (!$event) closeRecord()
        }
      "
      ><StatePanel
        :loading="detail.loading.value"
        :error="detail.error.value"
        :empty="Boolean(detail.data.value && !selected)"
        title="测量记录不存在"
        @retry="openRecord({ session_id: selectedId } as Measurement)" /><template v-if="selected"
        ><p class="session-caption mono">{{ selected.session_id }}</p>
        <EvidenceViewer :session-id="selected.session_id" /></template
    ></AppDialog>
  </div>
</template>

<style scoped>
/* 图片结果以标题、卡片和分页组成同一组，统一内部间距。 */
.evidence-results {
  display: flex;
  flex-direction: column;
  gap: 16px;
  min-width: 0;
}
.evidence-results-heading {
  margin: 0;
}
.evidence-results-heading > span {
  flex: none;
  font-size: 11px;
}
.evidence-refresh {
  margin-right: 10px;
  color: #60728a;
}
.evidence-grid {
  gap: 16px;
}
.evidence-results :deep(.pagination) {
  margin-top: 16px;
  padding: 0;
  border-top: 0;
}
/* 长机器名称独立换行，状态和卡片底部信息保持对齐。 */
.evidence-grid :deep(.evidence-card) {
  display: flex;
  flex-direction: column;
}
.evidence-grid :deep(.evidence-card-preview) {
  flex: none;
}
.evidence-grid :deep(.evidence-card-body) {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  padding: 16px;
}
.evidence-grid :deep(.evidence-card-title) {
  align-items: flex-start;
}
.evidence-grid :deep(.evidence-card-title h3) {
  min-width: 0;
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.evidence-grid :deep(.evidence-card-title .badge) {
  flex: none;
}
.evidence-grid :deep(.evidence-card-meta) {
  margin-top: auto;
}
.evidence-grid :deep(.evidence-card-body > time) {
  line-height: 1.6;
  font-variant-numeric: tabular-nums;
}
</style>
