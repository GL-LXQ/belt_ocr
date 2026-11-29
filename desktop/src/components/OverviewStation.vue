<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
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

const ROLL_DURATION_MS = 380
const LOCK_PULSE_MS = 720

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
  wave = ref<SVGPathElement>(),
  echoWave = ref<SVGPathElement>()
const idle = computed(
  () => props.slot.slotState === 'disconnected' || props.slot.slotState === 'disabled',
)
const live = computed(() => props.slot.slotState === 'running')
const frequencyText = computed(() =>
  props.slot.frequencyStatus === 'value'
    ? String(props.slot.frequencyHz)
    : formatSlotFrequency(props.slot.frequencyStatus, props.slot.frequencyHz),
)
const rollingText = ref<string | null>(null)
const locked = ref(false)
const displayedFrequency = computed(() =>
  rollingText.value !== null && props.slot.frequencyStatus === 'value'
    ? rollingText.value
    : frequencyText.value,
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

let hasProjected = false
let lastWave = 0
let currentAmp = 0
let lastSettledHz: number | null =
  props.slot.frequencyStatus === 'value' ? props.slot.frequencyHz : null
let rollState: { from: number; to: number; decimals: number; start: number | null } | null = null
let lockTimer: ReturnType<typeof setTimeout> | undefined
let retriggerTimer: ReturnType<typeof setTimeout> | undefined

function triggerLockPulse() {
  clearTimeout(lockTimer)
  clearTimeout(retriggerTimer)
  const activate = () => {
    locked.value = true
    lockTimer = setTimeout(() => {
      locked.value = false
      lockTimer = undefined
    }, LOCK_PULSE_MS)
  }
  if (locked.value) {
    locked.value = false
    retriggerTimer = setTimeout(() => {
      retriggerTimer = undefined
      activate()
    }, 0)
  } else {
    activate()
  }
}

// 仅在 3D 实时运行中对新结算频率做滚转与锁定脉冲，冷启动回填历史读数不误闪。
watch(
  () =>
    [
      props.slot.machineId,
      props.slot.frequencyStatus,
      props.slot.frequencyHz,
      props.slot.latest?.cycle_id,
    ] as const,
  ([machineId, status, hz, cycleId], [prevMachineId, prevStatus, prevHz, prevCycleId]) => {
    if (machineId !== prevMachineId) {
      rollState = null
      rollingText.value = null
      locked.value = false
      clearTimeout(lockTimer)
      clearTimeout(retriggerTimer)
      lastSettledHz = status === 'value' ? hz : null
      return
    }
    if (status !== 'value' || hz == null) {
      rollState = null
      rollingText.value = null
      locked.value = false
      clearTimeout(lockTimer)
      clearTimeout(retriggerTimer)
      return
    }
    const previousNumeric = lastSettledHz
    lastSettledHz = hz
    if (prevStatus === 'empty') return

    const isFreshReading =
      prevStatus !== 'value' ||
      hz !== prevHz ||
      (cycleId != null && cycleId !== prevCycleId && live.value)
    if (!isFreshReading || !hasProjected || props.fallback) return

    const decimals = (String(hz).split('.')[1] ?? '').length
    const from =
      previousNumeric !== null && previousNumeric !== hz
        ? previousNumeric
        : prevStatus === 'measuring' && previousNumeric === null
          ? Number((hz * 0.86).toFixed(decimals))
          : null
    if (from !== null) {
      rollState = { from, to: hz, decimals, start: null }
      rollingText.value = from.toFixed(decimals)
    } else {
      rollState = null
      rollingText.value = null
      triggerLockPulse()
    }
  },
)

onBeforeUnmount(() => {
  clearTimeout(lockTimer)
  clearTimeout(retriggerTimer)
})

function buildWave(phase: number, amplitude: number, cycles: number, jagged = false) {
  if (amplitude < 0.05) return 'M0 8 L136 8'
  let path = 'M0 8'
  for (let i = 1; i <= 24; i++) {
    const u = i / 24
    const env = Math.sin(u * Math.PI) ** 2
    const harmonic = jagged ? Math.sin(u * Math.PI * 13 + phase * 1.9) * 0.35 : 0
    const y = 8 + (Math.sin(u * Math.PI * cycles - phase) + harmonic) * amplitude * env
    path += ' L' + (136 * u).toFixed(1) + ' ' + y.toFixed(2)
  }
  return path
}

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
  hasProjected = true
  if (rollState) {
    if (rollState.start === null) rollState.start = now
    const progress = Math.min(1, (now - rollState.start) / ROLL_DURATION_MS)
    if (progress >= 1) {
      rollState = null
      rollingText.value = null
      triggerLockPulse()
    } else {
      const eased = 1 - (1 - progress) ** 3
      const current = rollState.from + (rollState.to - rollState.from) * eased
      rollingText.value = current.toFixed(rollState.decimals)
    }
  }
  if (!frequency.value || !quantity.value || !props.labels) return
  place(frequency.value, pair.frequency)
  place(quantity.value, pair.quantity)
  if (!wave.value || !pair.frequency.visible || now - lastWave < 32) return
  lastWave = now

  // 离线与停用保持平线静止，在线态按测频、扫描、待机与缺频分层呈现双轨声波。
  const status = props.slot.frequencyStatus
  const targetAmp =
    !live.value || status === 'empty'
      ? 0
      : status === 'missing'
        ? 2.2
        : status === 'measuring'
          ? 5.4
          : props.slot.scanning
            ? 5.8
            : 2.6 + (locked.value ? 2.2 : 0)
  currentAmp += (targetAmp - currentAmp) * (targetAmp === 0 ? 0.32 : 0.22)
  if (targetAmp === 0 && currentAmp < 0.08) currentAmp = 0

  const speed =
    status === 'measuring'
      ? 0.0085
      : props.slot.scanning
        ? 0.0072
        : status === 'missing'
          ? 0.0065
          : 0.0038
  const phase = now * speed
  const isMissing = status === 'missing'
  wave.value.setAttribute('d', buildWave(phase, currentAmp, isMissing ? 7.6 : 5.2, isMissing))
  echoWave.value?.setAttribute(
    'd',
    buildWave(phase - 1.25, currentAmp * 0.62, isMissing ? 6.2 : 4.2, false),
  )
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
            :class="{
              'is-idle': idle,
              'is-live': live,
              'is-locked': locked,
              'is-missing': slot.frequencyStatus === 'missing',
            }"
            :data-freq-status="slot.frequencyStatus"
          >
            <strong>{{ displayedFrequency }}</strong
            ><small v-if="slot.frequencyStatus === 'value'"> Hz</small>
            <svg v-if="!fallback" viewBox="0 0 136 16" aria-hidden="true">
              <defs>
                <linearGradient
                  :id="'wave-grad-' + slot.slotIndex"
                  x1="0%"
                  y1="0%"
                  x2="100%"
                  y2="0%"
                >
                  <stop offset="0%" stop-color="var(--wave-color)" stop-opacity="0.06" />
                  <stop offset="22%" stop-color="var(--wave-color)" stop-opacity="0.72" />
                  <stop offset="50%" stop-color="var(--wave-peak)" stop-opacity="1" />
                  <stop offset="78%" stop-color="var(--wave-color)" stop-opacity="0.72" />
                  <stop offset="100%" stop-color="var(--wave-color)" stop-opacity="0.06" />
                </linearGradient>
              </defs>
              <path
                ref="echoWave"
                class="wave-echo"
                d="M0 8 L136 8"
                :stroke="'url(#wave-grad-' + slot.slotIndex + ')'"
              />
              <path
                ref="wave"
                class="wave-main"
                d="M0 8 L136 8"
                :stroke="'url(#wave-grad-' + slot.slotIndex + ')'"
              />
            </svg>
          </div>
          <i class="stem" :class="{ 'is-live': live, 'is-locked': locked }" />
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
  --wave-color: #028bc5;
  --wave-peak: #27c8ff;
  width: 136px;
}
.frequency strong {
  display: inline-block;
  font: 800 31px/1.05 var(--ov-mono);
  letter-spacing: -0.045em;
  transition:
    color 0.25s ease,
    text-shadow 0.25s ease;
}
.frequency small {
  font-size: 13px;
  font-weight: 750;
  color: #027eb5;
}
.frequency.is-locked strong {
  animation: freq-lock-pop 0.68s cubic-bezier(0.22, 1, 0.36, 1);
}
.frequency[data-freq-status='measuring'] {
  --wave-color: #0098d8;
  --wave-peak: #5ae4ff;
}
.frequency[data-freq-status='measuring'] strong {
  color: #0369a1;
  animation: freq-measuring-breathe 1.5s ease-in-out infinite;
}
.frequency svg {
  display: block;
  width: 100%;
  height: 15px;
  filter: drop-shadow(0 0 3px white);
  fill: none;
  stroke-linecap: round;
}
.frequency .wave-main {
  stroke-width: 1.9;
}
.frequency .wave-echo {
  stroke-width: 1.25;
  opacity: 0.42;
}
.frequency.is-locked svg {
  filter: drop-shadow(0 0 5px #38d9ff99) drop-shadow(0 0 2px white);
}
.frequency[data-freq-status='empty'],
.frequency.is-idle,
.frequency.is-idle small {
  --wave-color: #8494a0;
  --wave-peak: #97a6b2;
  color: #687b8b;
}
.frequency.is-missing:not(.is-idle) {
  --wave-color: #b8741e;
  --wave-peak: #f5b44c;
  color: #946018;
}
.stem {
  height: 22px;
  width: 1px;
  background: linear-gradient(#158fc2ad, #3dbaff50);
  position: relative;
  transition: background 0.25s ease;
}
.stem:before,
.stem:after {
  content: '';
  position: absolute;
  bottom: 0;
  left: -2px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
}
.stem:before {
  border: 1.5px solid #22b8f0;
  box-sizing: border-box;
  opacity: 0;
  pointer-events: none;
}
.stem:after {
  background: #189ace;
  box-shadow: 0 0 0 2px #68dbf849;
}
.station-labels .stem.is-live:before {
  animation: stem-ping 2.4s cubic-bezier(0.18, 0.85, 0.32, 1) infinite;
}
.station-labels .stem.is-locked {
  background: linear-gradient(#18c8ff, #5ae8ff99);
}
.station-labels .stem.is-locked:before {
  border-color: #29d8ff;
  animation: stem-lock-ping 0.68s cubic-bezier(0.16, 0.84, 0.3, 1);
}
@keyframes freq-lock-pop {
  0% {
    transform: scale(1);
    color: #0077b6;
    text-shadow:
      0 0 14px #38d9ff,
      0 0 5px white;
  }
  32% {
    transform: scale(1.075);
    color: #0284c7;
    text-shadow:
      0 0 18px #38d9ff,
      0 0 6px white;
  }
  100% {
    transform: scale(1);
  }
}
@keyframes freq-measuring-breathe {
  0%,
  100% {
    opacity: 0.72;
    text-shadow:
      0 0 4px white,
      0 0 10px #8de6ff80;
  }
  50% {
    opacity: 1;
    text-shadow:
      0 0 6px white,
      0 0 14px #29cfffcc;
  }
}
@keyframes stem-ping {
  0% {
    transform: scale(1);
    opacity: 0.72;
  }
  75%,
  100% {
    transform: scale(3.4);
    opacity: 0;
  }
}
@keyframes stem-lock-ping {
  0% {
    transform: scale(1);
    opacity: 0.95;
  }
  100% {
    transform: scale(4.4);
    opacity: 0;
  }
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
