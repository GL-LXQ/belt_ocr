<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  formatSlotFrequency,
  machineStageLabels,
  periodLabels,
  quantityFormat,
  type MachineStageKey,
  type OverviewPeriod,
  type OverviewSlotMachine,
} from '../lib/overview'
import type { StationAnchor, StationProjection } from '../lib/overviewTwinEngine'
const props = defineProps<{
  slot: OverviewSlotMachine
  stage: MachineStageKey
  period: OverviewPeriod
  elapsed: number | null
  fallback: boolean
  selected: boolean
  dimmed: boolean
  labels: boolean
}>()
const emit = defineEmits<{ select: []; abnormal: []; review: [] }>()
const frequency = ref<HTMLElement>(),
  quantity = ref<HTMLElement>(),
  wave = ref<SVGPathElement>()
const idle = computed(
  () => props.slot.slotState === 'disconnected' || props.slot.slotState === 'disabled',
)
const frequencyText = computed(() =>
  props.slot.frequencyStatus === 'value'
    ? String(props.slot.frequencyHz)
    : formatSlotFrequency(props.slot.frequencyStatus, props.slot.frequencyHz),
)
const total = computed(() =>
  props.elapsed && props.slot.counts ? quantityFormat.format(props.slot.counts.total) : '—',
)
const recent = computed(() =>
  props.elapsed && props.slot.counts
    ? quantityFormat.format(
        props.period === 'today'
          ? props.slot.counts.recent_hour
          : props.slot.counts.total / props.elapsed,
      )
    : '—',
)
let lastWave = 0
function place(el: HTMLElement, anchor: StationAnchor) {
  el.style.visibility = anchor.visible ? 'visible' : 'hidden'
  el.style.transform =
    'translate3d(' +
    anchor.x.toFixed(1) +
    'px,' +
    anchor.y.toFixed(1) +
    'px,0) scale(' +
    anchor.scale.toFixed(3) +
    ')'
}
function project(pair: StationProjection, now: number) {
  if (!frequency.value || !quantity.value || !props.labels) return
  place(frequency.value, pair.frequency)
  place(quantity.value, pair.quantity)
  if (!wave.value || !pair.frequency.visible || now - lastWave < 60) return
  lastWave = now
  const status = props.slot.frequencyStatus
  const amplitude =
    props.slot.slotState !== 'running' || status === 'empty' || status === 'missing'
      ? 0
      : status === 'measuring'
        ? 4
        : props.slot.scanning
          ? 6
          : 1.3
  let path = 'M0 8'
  if (amplitude) {
    for (let i = 1; i <= 24; i++) {
      const u = i / 24
      const y =
        8 +
        Math.sin(u * Math.PI * 5.2 - now * (status === 'measuring' ? 0.008 : 0.004)) *
          amplitude *
          Math.sin(u * Math.PI) ** 2
      path += ' L' + (136 * u).toFixed(1) + ' ' + y.toFixed(2)
    }
  } else path += ' L136 8'
  wave.value.setAttribute('d', path)
}
defineExpose({ project })
</script>

<template>
  <div
    :class="fallback ? 'fallback-card' : 'station-labels'"
    :data-fallback-slot="fallback ? slot.slotIndex : undefined"
    :data-station="slot.slotIndex"
    :data-slot-state="slot.slotState"
    :aria-pressed="selected"
    :style="{ '--station-color': slot.color }"
  >
    <button v-if="fallback" class="fallback-title" @click="emit('select')">
      <b>{{ slot.slotCode }} · {{ slot.name }}</b
      ><span>{{ machineStageLabels[stage] }}</span>
    </button>
    <div :class="fallback ? 'fallback-readout' : 'sr-only'" :aria-label="slot.name + ' 底座屏'">
      <span class="stage-label">{{ machineStageLabels[stage] }}</span>
      <span
        v-if="slot.configured"
        data-testid="machine-ocr-lines"
        :class="{ 'is-dimmed': slot.ocrDimmed }"
      >
        <strong data-ocr-slot="long">{{ slot.ocrSlots.longText || '—' }}</strong>
        <span data-ocr-slot="8">{{ slot.ocrSlots.serials[0] || '—' }}</span>
        <span v-if="slot.extraSerialCount" data-ocr-slot="8-extra"
          >+{{ slot.extraSerialCount }}</span
        >
        <span data-ocr-slot="3">{{ slot.ocrSlots.code3 || '—' }}</span>
        <span data-ocr-slot="2">{{ slot.ocrSlots.code2 || '—' }}</span>
      </span>
    </div>
    <template v-if="slot.configured && (labels || fallback)">
      <div
        ref="frequency"
        :class="['anchor', { 'is-dimmed': dimmed }]"
        :data-frequency-id="slot.slotIndex"
      >
        <div class="stack">
          <div
            class="frequency"
            :class="{ 'is-idle': idle, 'is-missing': slot.frequencyStatus === 'missing' }"
            :data-freq-status="slot.frequencyStatus"
          >
            <strong>{{ frequencyText }}</strong
            ><small v-if="slot.frequencyStatus === 'value'"> Hz</small>
            <svg v-if="!fallback" viewBox="0 0 136 16" aria-hidden="true">
              <path ref="wave" d="M0 8 L136 8" />
            </svg>
          </div>
          <i class="stem" />
        </div>
      </div>
      <div
        ref="quantity"
        :class="['anchor', { 'is-dimmed': dimmed }]"
        :data-side-id="slot.slotIndex"
      >
        <div class="stack">
          <div class="amounts">
            <button
              class="quantity"
              :aria-label="'查看' + slot.name + '诊断'"
              @click="emit('select')"
            >
              <span
                ><small>{{ periodLabels[period] }}检测</small><strong>{{ total }}</strong></span
              >
              <span
                ><small>{{ period === 'today' ? '近1小时' : '日均检测' }}</small
                ><strong>{{ recent }}</strong></span
              >
            </button>
            <button
              v-if="slot.slotState === 'fault'"
              class="action fault"
              data-testid="machine-fault-link"
              @click.stop="emit('abnormal')"
            >
              异常 →
            </button>
            <button
              v-else-if="slot.needsReview"
              class="action review"
              data-testid="machine-review-pill"
              @click.stop="emit('review')"
            >
              待复核 ›
            </button>
          </div>
          <i class="stem" />
        </div>
      </div>
    </template>
  </div>
</template>
<style scoped>
.station-labels {
  pointer-events: none;
}
.station-labels .anchor {
  position: absolute;
  left: 0;
  top: 0;
  width: 0;
  height: 0;
  visibility: hidden;
  transform-origin: 0 0;
  will-change: transform;
  transition: opacity 0.32s ease;
  z-index: 2;
}
.anchor.is-dimmed {
  opacity: 0.38;
}
.station-labels .stack {
  position: absolute;
  bottom: 0;
  left: 0;
  transform: translateX(-50%);
  display: flex;
  align-items: center;
  flex-direction: column;
}
.frequency,
.quantity {
  text-shadow:
    0 0 4px white,
    0 0 10px white,
    0 2px 10px #ceeaff;
  color: #0b2647;
  text-align: center;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}
.frequency {
  width: 136px;
}
.frequency strong {
  font: 800 31px/1.05 var(--ov-mono);
  letter-spacing: -0.045em;
}
.frequency small {
  font-size: 13px;
  font-weight: 750;
  color: #027eb5;
}
.frequency svg {
  display: block;
  width: 100%;
  height: 14px;
  filter: drop-shadow(0 0 3px white);
  fill: none;
  stroke: #028bc5;
  stroke-width: 1.8;
}
.frequency[data-freq-status='empty'],
.frequency.is-idle,
.frequency.is-idle small {
  color: #687b8b;
}
.frequency.is-idle svg,
.frequency[data-freq-status='empty'] svg {
  stroke: #8494a0;
}
.frequency.is-missing:not(.is-idle) {
  color: #946018;
}
.frequency.is-missing svg {
  stroke: #ab814b;
}
.stem {
  height: 22px;
  width: 1px;
  background: linear-gradient(#158fc2ad, #3dbaff50);
  position: relative;
}
.stem:after {
  content: '';
  position: absolute;
  bottom: 0;
  left: -2px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #189ace;
  box-shadow: 0 0 0 2px #68dbf849;
}
.amounts {
  position: relative;
}
.quantity {
  display: flex;
  align-items: center;
  gap: 11px;
  border: 0;
  background: transparent;
  cursor: pointer;
  pointer-events: auto;
  padding: 3px;
}
.quantity span + span {
  padding-left: 11px;
  border-left: 1px solid #2e74995c;
  color: #007eb5;
}
.quantity strong,
.quantity small {
  display: block;
}
.quantity small {
  font: 700 10px var(--el-font-family);
  color: #2c4e72;
}
.quantity strong {
  font: 800 25px/1.1 var(--ov-mono);
}
.action {
  pointer-events: auto;
  border: 1px solid currentColor;
  border-radius: 20px;
  white-space: nowrap;
  padding: 2px 7px;
  font: 700 10px var(--el-font-family);
  cursor: pointer;
}
.station-labels .action {
  position: absolute;
  left: 50%;
  bottom: calc(100% + 3px);
  transform: translateX(-50%);
}
.fault {
  background: #fff0eb;
  color: #ae3435;
}
.review {
  background: #fff4d7;
  color: #8b5a0b;
}
.fallback-card {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 7px;
  background: #edf5fbef;
  padding: 14px;
  border: 1px solid #afc4d4;
  border-top: 3px solid var(--station-color);
  border-radius: 12px;
  min-width: 0;
  box-shadow: 0 6px 18px #30465c19;
}
.fallback-card[aria-pressed='true'] {
  outline: 2px solid #3198be;
}
.fallback-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  cursor: pointer;
  background: none;
  border: 0;
  padding: 0;
  color: #18364d;
}
.fallback-readout {
  background: #112234;
  color: #c9f2ff;
  border-radius: 6px;
  padding: 8px;
  font: 650 11px var(--ov-mono);
}
.fallback-readout .stage-label {
  display: none;
}
.fallback-readout strong {
  display: block;
  color: #fff;
}
.fallback-readout span span {
  margin-right: 6px;
}
.fallback-readout .is-dimmed {
  opacity: 0.48;
}
.fallback-card .frequency {
  width: auto;
  text-align: left;
}
.fallback-card .frequency strong {
  font-size: 18px;
}
.fallback-card .amounts {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.fallback-card .quantity strong {
  font-size: 17px;
}
</style>
