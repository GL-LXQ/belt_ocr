<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { CopyDocument } from '@element-plus/icons-vue'
import { api } from '../lib/api'
import { formatDate, formatEventType } from '../lib/format'
import type { AbnormalEvent } from '../lib/types'
import { useRequest } from '../composables/useRequest'

interface LogContext {
  status: 'available' | 'missing' | 'unmatched' | 'too_large'
  file: string | null
  matched_by: string | null
  match_line?: number | null
  text: string
  message: string
}

const props = defineProps<{ event: AbnormalEvent; sourceLabel: string; copyingLabel: string }>()
const emit = defineEmits<{ copy: [text: string, label: string] }>()
const { data: logContext, error: logError, loading: logLoading, run: runLogRequest } = useRequest<LogContext>()
const logPanel = ref<HTMLPreElement | null>(null)
const matchedLine = ref<HTMLElement | null>(null)

// 仅展示现场实际提供的设备和队列数值，零值照常显示。
const detailRows = computed(() => {
  const event = props.event
  const count = event.occurrence_count ?? 1
  const fields: [string, string | number][] = [['累计次数', count]]
  if (count > 1) fields.push(['最近发生', formatDate(event.last_occurred_time ?? event.create_time)])
  if (event.event_type) fields.push(['事件类型', formatEventType(event.event_type)])
  if (event.frequency_meter_serial) fields.push(['频率仪序列号', event.frequency_meter_serial])
  if (event.frequency_value_hz != null) fields.push(['频率值', `${event.frequency_value_hz} Hz`])
  if (event.occupied != null) fields.push(['队列占用', event.occupied])
  if (event.capacity != null) fields.push(['队列容量', event.capacity])
  return fields
})

// 按后端选中的行拆分原文，保留每行的换行符。
const logParts = computed(() => {
  const log = logContext.value
  if (!log?.match_line) return { before: log?.text ?? '', line: '', after: '' }
  const lines = log.text.match(/[^\n]*\n|[^\n]+$/g) ?? []
  const index = log.match_line - 1
  return {
    before: lines.slice(0, index).join(''),
    line: lines[index],
    after: lines.slice(index + 1).join(''),
  }
})

// 只滚动日志框，在命中行上方保留三行上下文。
watch([matchedLine, logContext], () => {
  const panel = logPanel.value
  if (!panel || !matchedLine.value) return
  const lineHeight = Number.parseFloat(getComputedStyle(panel).lineHeight)
  panel.scrollTop = Math.max(0, matchedLine.value.offsetTop - 3 * lineHeight)
}, { flush: 'post' })

/** 读取当前异常最近一次发生时的日志。 */
function loadLogContext() {
  const eventId = props.event.abnormal_event_id
  return runLogRequest((signal) => api<LogContext>(`/abnormal-events/${eventId}/log-context`, { signal }), true)
}
watch(() => [props.event.abnormal_event_id, props.event.last_occurred_time], loadLogContext, {
  immediate: true,
})

/** 将定位字段、现场数值和原始日志整理成可直接转发的文本。 */
function copyDiagnostics() {
  const event = props.event
  const reportLines = [
    `异常编号：${event.abnormal_event_id}`,
    `异常来源：${props.sourceLabel}`,
    `原因：${event.reason}`,
    `处理状态：${event.handling_status === 'pending' ? '待处理' : '已处理'}`,
    `首次发生：${formatDate(event.create_time)}`,
    ...detailRows.value.map(([name, value]) => `${name}：${value}`),
  ]
  if (event.machine_id) reportLines.push(`机台号：${event.machine_id}`)
  if (event.cycle_id) reportLines.push(`周期编号：${event.cycle_id}`)
  if (event.event_id) reportLines.push(`来源事件 ID：${event.event_id}`)
  if (event.detail) reportLines.push(`详情：${event.detail}`)

  // 同一堆栈已包含在片段中时只复制一次。
  const logExcerpt = logContext.value
  if (event.traceback_text && !logExcerpt?.text?.includes(event.traceback_text.trimEnd())) {
    reportLines.push('', '技术详情', event.traceback_text.trimEnd())
  }
  reportLines.push('', logExcerpt?.file ? `关联日志（${logExcerpt.file}）` : '关联日志')
  const logFallback = logError.value ? `日志加载失败：${logError.value}` : '暂无关联日志片段。'
  reportLines.push(logExcerpt?.text?.trimEnd() || logExcerpt?.message || logFallback)
  emit('copy', reportLines.join('\n'), '排查信息')
}
</script>

<template>
  <section class="abnormal-diagnostics" aria-label="现场参数与关联日志">
    <ElDescriptions :column="2" border size="small">
      <ElDescriptionsItem v-for="[name, value] in detailRows" :key="name" :label="name">
        {{ value }}
      </ElDescriptionsItem>
    </ElDescriptions>
    <div class="log-heading">
      <strong
        >关联日志<span v-if="logContext?.file"> · {{ logContext.file }}</span></strong
      >
      <ElButton
        :icon="CopyDocument"
        :disabled="logLoading || Boolean(copyingLabel)"
        :loading="copyingLabel === '排查信息'"
        @click="copyDiagnostics"
        >一键复制排查信息</ElButton
      >
    </div>
    <p v-if="logLoading" role="status">正在读取日志片段…</p>
    <ElAlert v-else-if="logError" type="error" :closable="false" title="日志加载失败">
      {{ logError }} <ElButton link type="primary" @click="loadLogContext">重试</ElButton>
    </ElAlert>
    <pre v-else-if="logContext?.status === 'available'" ref="logPanel" tabindex="0" aria-label="关联日志片段">{{ logParts.before }}<mark
      v-if="logParts.line"
      ref="matchedLine"
    >{{ logParts.line }}</mark>{{ logParts.after }}</pre>
    <p v-else-if="logContext" class="muted">{{ logContext.message }}</p>
  </section>
</template>

<style scoped>
.abnormal-diagnostics {
  margin: 16px 0;
}
.log-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
}
.log-heading span {
  color: var(--el-text-color-secondary);
  font-weight: normal;
}
pre {
  position: relative;
  max-height: 260px;
  overflow: auto;
  padding: 12px;
  background: var(--el-fill-color-light);
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
mark {
  background: var(--el-color-warning-light-8);
  color: var(--el-text-color-primary);
  font-weight: 600;
}
</style>
