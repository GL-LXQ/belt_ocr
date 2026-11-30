<script setup lang="ts">
import { computed } from 'vue'
import { runtime } from '../composables/useRuntime'
import { formatDate } from '../lib/format'
import {
  formatFrequency,
  formatSlotFrequency,
  machineStageLabels,
  periodLabels,
  quantityFormat,
  slotsFromRecord,
  type MachineStageKey,
  type OverviewPeriod,
  type OverviewSlotMachine,
} from '../lib/overview'
const props = defineProps<{
  slot: OverviewSlotMachine
  stage: MachineStageKey
  period: OverviewPeriod
  ready: boolean
}>()
const emit = defineEmits<{ close: []; history: [pending: boolean]; abnormal: [] }>()
const records = computed(() => {
  const latest = props.slot.latest
  const recent = (runtime.value?.cycles ?? [])
    .filter(
      (cycle) => cycle.machine_id === String(props.slot.machineId) && cycle.state === 'COMMITTED',
    )
    .sort(
      (a, b) =>
        (b.finish_time ?? '').localeCompare(a.finish_time ?? '') ||
        b.cycle_id.localeCompare(a.cycle_id),
    )
    .slice(0, 4)
    .map((cycle) => (latest?.cycle_id === cycle.cycle_id ? latest : cycle))
  return (recent.length ? recent : latest ? [latest] : []).map((record) => {
    const ocr = slotsFromRecord(record)
    return { ...record, ocrSummary: ocr.longText || ocr.serials[0] || '—' }
  })
})
const statistics = computed(() => [
  [periodLabels[props.period] + '检测', props.slot.counts?.total],
  ['上期同期', props.slot.counts?.previous_total],
  ['近1小时', props.slot.counts?.recent_hour],
  ['占全线', props.slot.share == null ? null : props.slot.share.toFixed(1) + '%'],
])
</script>
<template>
  <aside class="diagnostic" aria-label="单机透视诊断">
    <header>
      <div>
        <small>单机透视诊断 · {{ slot.slotCode }}</small>
        <h2>{{ slot.name }}</h2>
      </div>
      <button aria-label="关闭单机诊断" @click="emit('close')">×</button>
    </header>
    <template v-if="slot.configured">
      <div class="vitals">
        <strong>{{ machineStageLabels[stage] }}</strong
        ><span>{{ formatSlotFrequency(slot.frequencyStatus, slot.frequencyHz) }}</span>
      </div>
      <div class="stats">
        <div v-for="[label, value] in statistics" :key="String(label)">
          <small>{{ label }}</small
          ><b>{{
            ready && value != null
              ? typeof value === 'number'
                ? quantityFormat.format(value)
                : value
              : '—'
          }}</b>
        </div>
      </div>
      <h3>本轮识别</h3>
      <dl :class="{ dimmed: slot.ocrDimmed }">
        <dt>&gt;8位</dt>
        <dd>{{ slot.ocrSlots.longText || '—' }}</dd>
        <dt>8位</dt>
        <dd class="serials">
          <span v-for="(code, i) in slot.ocrSlots.serials" :key="i">{{ code }}</span
          >{{ slot.ocrSlots.serials.length ? '' : '—' }}
        </dd>
        <dt>3位 / 2位</dt>
        <dd>{{ slot.ocrSlots.code3 || '—' }} / {{ slot.ocrSlots.code2 || '—' }}</dd>
      </dl>
      <h3>近期入库</h3>
      <ul v-if="records.length">
        <li v-for="record in records" :key="record.cycle_id" :title="record.cycle_id">
          <time>{{ record.finish_time ? formatDate(record.finish_time, 'full') : '—' }}</time>
          <span class="record-ocr" :title="record.ocrSummary">{{ record.ocrSummary }}</span>
          <b>{{ formatFrequency(record.final_frequency_hz) }}</b>
        </li>
      </ul>
      <p v-else>暂无入库记录</p>
      <p v-if="slot.slotState === 'fault'" class="fault">{{ slot.failureReason || '机台故障' }}</p>
      <p v-if="slot.needsReview" class="review">
        该轮待复核{{ slot.frequencyStatus === 'missing' ? ' · 缺频' : '' }}
        <button @click="emit('history', true)">查看复核 ›</button>
      </p>
      <footer>
        <button @click="emit('history', false)">查看历史</button
        ><button @click="emit('abnormal')">排查异常</button>
      </footer>
    </template>
    <p v-else>未配置</p>
  </aside>
</template>
<style scoped>
.diagnostic {
  position: absolute;
  z-index: 6;
  bottom: 16px;
  left: clamp(10px, 1.4vw, 22px);
  width: min(296px, 34vw);
  max-height: calc(100% - var(--cards-height, 235px) - 38px);
  overflow: auto;
  padding: 14px 16px;
  border: 1px solid rgba(255, 255, 255, 0.24);
  border-radius: 16px;
  background: linear-gradient(158deg, rgba(14, 24, 38, 0.84), rgba(9, 17, 29, 0.78));
  color: #edf6ff;
  backdrop-filter: blur(18px);
  box-shadow:
    0 16px 38px rgba(6, 14, 26, 0.42),
    inset 0 1px 0 rgba(255, 255, 255, 0.16);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
header,
footer,
.vitals,
.stats,
li,
.review {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
}
header small,
h3,
dt,
.stats small {
  font-size: 10px;
  color: #93b0c9;
  font-weight: 700;
}
h2 {
  font-size: 17px;
  margin: 2px 0;
  color: #f6fbff;
  overflow-wrap: anywhere;
}
.diagnostic button {
  border: 1px solid rgba(126, 220, 255, 0.32);
  background: rgba(24, 48, 72, 0.56);
  color: #e4f6ff;
  border-radius: 7px;
  padding: 4px 9px;
  font: inherit;
  cursor: pointer;
  transition:
    background 0.18s ease,
    border-color 0.18s ease;
}
.diagnostic button:hover {
  background: rgba(34, 72, 106, 0.72);
  border-color: rgba(126, 220, 255, 0.56);
}
header button {
  border: 0;
  font-size: 19px;
  background: none;
  color: #9ab5cc;
  padding: 2px 6px;
}
header button:hover {
  background: rgba(255, 255, 255, 0.1);
  color: #ffffff;
}
.vitals {
  background: rgba(255, 255, 255, 0.065);
  border: 1px solid rgba(164, 214, 244, 0.14);
  border-radius: 8px;
  padding: 6px 9px;
  margin: 7px 0;
}
.vitals strong {
  color: #7ee8ff;
}
.vitals span {
  color: #ffb067;
}
.vitals span,
dd,
li b {
  font: 650 12px var(--ov-mono);
}
.stats {
  margin: 8px 0;
}
.stats b,
.stats small {
  display: block;
}
.stats b {
  font: 750 14px var(--ov-mono);
  color: #f6fbff;
}
h3 {
  margin: 9px 0 4px;
}
dl {
  margin: 0;
  display: grid;
  grid-template-columns: 53px 1fr;
  gap: 4px;
  background: rgba(255, 255, 255, 0.055);
  border: 1px solid rgba(164, 214, 244, 0.12);
  padding: 7px 8px;
  border-radius: 8px;
}
dd {
  margin: 0;
  color: #eef7ff;
  overflow-wrap: anywhere;
}
.serials {
  display: flex;
  flex-wrap: wrap;
  gap: 3px 9px;
}
.dimmed {
  opacity: 0.5;
}
ul,
p {
  margin: 4px 0;
  padding: 0;
}
li {
  font-size: 11px;
  line-height: 1.7;
  white-space: nowrap;
  border-bottom: 1px solid rgba(176, 206, 232, 0.14);
}
li time {
  color: #93b0c9;
}
li b {
  color: #8eeeff;
}
.record-ocr {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  color: #e4f1fc;
}
footer {
  margin-top: 10px;
  justify-content: flex-start;
}
.review {
  color: #ffd07a;
}
.review button {
  font-size: 11px;
  border-color: rgba(255, 208, 122, 0.44);
  background: rgba(128, 86, 20, 0.38);
  color: #ffe2a8;
}
.fault {
  color: #ff8e92;
}
</style>
