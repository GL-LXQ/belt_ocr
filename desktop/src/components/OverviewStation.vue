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
const HOLO_HOLD_MS = 2200
const COUNT_BUMP_MS = 900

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
  badge = ref<HTMLElement>(),
  holo = ref<HTMLElement>(),
  wave = ref<SVGPathElement>(),
  echoWave = ref<SVGPathElement>()
const idle = computed(
  () => props.slot.slotState === 'disconnected' || props.slot.slotState === 'disabled',
)
const live = computed(() => props.slot.slotState === 'running')
const holoBurst = ref(false)
const holoPrimary = computed(
  () => props.slot.ocrSlots.longText || props.slot.ocrSlots.serials[0] || '',
)
const holoSecondary = computed(() =>
  props.slot.ocrSlots.longText ? props.slot.ocrSlots.serials[0] || '' : '',
)
const holoVisible = computed(
  () => props.slot.configured && (props.slot.scanning || (holoBurst.value && !!holoPrimary.value)),
)
const frequencyText = computed(() =>
  props.slot.frequencyStatus === 'value'
    ? String(props.slot.frequencyHz)
    : formatSlotFrequency(props.slot.frequencyStatus, props.slot.frequencyHz),
)
const rollingText = ref<string | null>(null)
const locked = ref(false)
const countBump = ref<number | null>(null)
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
const sharePercent = computed(() => props.elapsed === null ? null : props.slot.share)

let hasProjected = false
let lastWave = 0
let currentAmp = 0
let waveFlat = true
const placedCache = new WeakMap<HTMLElement, { visible: boolean; left: number; top: number }>()
let lastSettledHz: number | null =
  props.slot.frequencyStatus === 'value' ? props.slot.frequencyHz : null
let rollState: { from: number; to: number; decimals: number; start: number | null } | null = null
let lockTimer: ReturnType<typeof setTimeout> | undefined
let retriggerTimer: ReturnType<typeof setTimeout> | undefined
let holoTimer: ReturnType<typeof setTimeout> | undefined
let bumpTimer: ReturnType<typeof setTimeout> | undefined
let bumpRetriggerTimer: ReturnType<typeof setTimeout> | undefined

// 仅在同周期、同机台的真实检测计数递增时触发轻盈 +1 闭环高亮，切周期与首屏加载不误闪。
watch(
  () =>
    [
      props.slot.machineId,
      props.period,
      props.elapsed !== null ? (props.slot.counts?.total ?? null) : null,
    ] as const,
  ([machineId, period, total], [prevMachineId, prevPeriod, prevTotal]) => {
    if (
      machineId !== prevMachineId ||
      period !== prevPeriod ||
      prevTotal === null ||
      total === null ||
      total <= prevTotal ||
      !hasProjected ||
      props.fallback
    ) {
      if (machineId !== prevMachineId || period !== prevPeriod) {
        clearTimeout(bumpTimer)
        clearTimeout(bumpRetriggerTimer)
        countBump.value = null
      }
      return
    }
    const delta = total - prevTotal
    clearTimeout(bumpTimer)
    clearTimeout(bumpRetriggerTimer)
    const activate = () => {
      countBump.value = delta
      bumpTimer = setTimeout(() => {
        countBump.value = null
        bumpTimer = undefined
      }, COUNT_BUMP_MS)
    }
    if (countBump.value !== null) {
      countBump.value = null
      bumpRetriggerTimer = setTimeout(() => {
        bumpRetriggerTimer = undefined
        activate()
      }, 0)
    } else {
      activate()
    }
  },
)

watch(
  () => [props.slot.machineId, props.slot.ocrFinalizedKey] as const,
  ([machineId, key], [prevMachineId, prevKey]) => {
    clearTimeout(holoTimer)
    if (machineId !== prevMachineId || !key || key === prevKey || !hasProjected || props.fallback) {
      holoBurst.value = false
      return
    }
    holoBurst.value = true
    holoTimer = setTimeout(() => {
      holoBurst.value = false
      holoTimer = undefined
    }, HOLO_HOLD_MS)
  },
)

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
      props.labels && !props.fallback,
    ] as const,
  ([machineId, status, hz, cycleId, projecting], [prevMachineId, prevStatus, prevHz, prevCycleId]) => {
    if (machineId !== prevMachineId || !projecting) {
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
    if (!isFreshReading || !hasProjected) return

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
  clearTimeout(holoTimer)
  clearTimeout(bumpTimer)
  clearTimeout(bumpRetriggerTimer)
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

// 以 1:1 整像素 left/top 定位，避开 will-change + scale 拉伸与奇数宽 -50% 半像素导致的字体发虚。
function place(el: HTMLElement, anchor: StationAnchor) {
  const stackWidth = (el.firstElementChild as HTMLElement | null)?.offsetWidth ?? 0
  const left = Math.round(anchor.x) - Math.floor(stackWidth / 2)
  const top = Math.round(anchor.y)
  const previous = placedCache.get(el)
  if (previous && previous.visible === anchor.visible && previous.left === left && previous.top === top) {
    return
  }
  if (!previous || previous.visible !== anchor.visible) {
    el.style.visibility = anchor.visible ? 'visible' : 'hidden'
  }
  if (!previous || previous.left !== left) {
    el.style.left = left + 'px'
  }
  if (!previous || previous.top !== top) {
    el.style.top = top + 'px'
  }
  placedCache.set(el, { visible: anchor.visible, left, top })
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
  if (!props.labels) return
  if (badge.value && pair.badge) place(badge.value, pair.badge)
  if (holo.value && pair.holo) place(holo.value, pair.holo)
  if (!frequency.value || !quantity.value) return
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
  const wasFlat = waveFlat && currentAmp === 0
  currentAmp += (targetAmp - currentAmp) * (targetAmp === 0 ? 0.32 : 0.22)
  if (targetAmp === 0 && currentAmp < 0.08) currentAmp = 0
  if (currentAmp === 0 && wasFlat) return
  waveFlat = currentAmp === 0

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
    :key="fallback ? 'static' : 'projected'"
    :class="fallback ? 'fallback-card' : 'station-labels'"
    :data-fallback-slot="fallback ? slot.slotIndex : undefined"
    :data-station="slot.slotIndex"
    :data-slot-state="slot.slotState"
    :aria-pressed="selected"
    :style="{ '--station-color': slot.color }"
  >
    <button
      v-if="fallback"
      class="fallback-title"
      :disabled="!slot.configured"
      @click="slot.configured && emit('select')"
    >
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
    <div
      v-if="!fallback && labels"
      ref="badge"
      :class="['anchor', { 'is-dimmed': dimmed }]"
      :data-badge-id="slot.slotIndex"
    >
      <div class="stack">
        <button
          class="station-badge"
          :class="{
            'is-unconfigured': !slot.configured,
            'is-selected': selected,
            'is-live': live,
            'is-scanning': slot.scanning,
            'is-fault': slot.slotState === 'fault',
            'is-review': slot.needsReview && slot.slotState !== 'fault',
          }"
          :disabled="!slot.configured"
          :aria-label="slot.configured ? '聚焦' + slot.name : slot.slotCode + ' 未配置工位'"
          @click="slot.configured && emit('select')"
        >
          <i class="badge-dot" />
          <span class="badge-code">{{ slot.slotCode }}</span>
          <span class="badge-name">{{ slot.configured ? slot.name : '未配置' }}</span>
        </button>
        <i class="badge-stem" :class="{ 'is-unconfigured': !slot.configured }" />
      </div>
    </div>
    <template v-if="slot.configured && (labels || fallback)">
      <div
        v-if="!fallback"
        ref="holo"
        :class="['anchor', 'holo-anchor', { 'is-dimmed': dimmed, 'is-active': holoVisible }]"
        :data-holo-id="slot.slotIndex"
      >
        <div class="stack">
          <div class="holo-plate">
            <span v-if="holoPrimary" class="holo-code">{{ holoPrimary }}</span>
            <span v-else class="holo-scanning">OCR 扫读中</span>
            <small v-if="holoSecondary">{{ holoSecondary }}</small>
          </div>
        </div>
      </div>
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
            <span class="freq-readout"
              ><strong>{{ displayedFrequency }}</strong
              ><small v-if="slot.frequencyStatus === 'value'"> Hz</small></span
            >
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
          <i
            class="stem is-freq"
            :class="{
              'is-live': live,
              'is-locked': locked,
              'is-idle': idle || slot.frequencyStatus === 'empty',
              'is-missing': slot.frequencyStatus === 'missing' && !idle,
            }"
          />
        </div>
      </div>
      <div
        ref="quantity"
        :class="['anchor', { 'is-dimmed': dimmed }]"
        :data-side-id="slot.slotIndex"
      >
        <div class="stack">
          <div class="amounts">
            <span v-if="countBump !== null && !fallback" class="count-delta" aria-hidden="true"
              >+{{ countBump }}</span
            >
            <button
              class="quantity"
              :class="{ 'is-bumped': countBump !== null }"
              :aria-label="'查看' + slot.name + '诊断'"
              @click="emit('select')"
            >
              <div class="quantity-metrics">
                <span
                  ><small>{{ periodLabels[period] }}检测</small><strong>{{ total }}</strong></span
                >
                <span
                  ><small>{{ period === 'today' ? '近1小时' : '日均检测' }}</small
                  ><strong>{{ recent }}</strong></span
                >
              </div>
              <div v-if="!fallback" class="quantity-share" aria-hidden="true">
                <span class="share-track"
                  ><i class="share-fill" :style="{ width: (sharePercent ?? 0) + '%' }"
                /></span>
                <em>{{ sharePercent == null ? '—' : Math.round(sharePercent) + '%' }}</em>
              </div>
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
  width: max-content;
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
  --wave-color: #ea580c;
  --wave-peak: #ff942e;
  --bracket-color: rgba(234, 88, 12, 0.58);
  color: #b84309;
  text-shadow:
    0 0 4px white,
    0 0 10px white,
    0 2px 10px #ffd5b0;
  width: 148px;
}
.station-labels .freq-readout {
  position: relative;
  display: inline-block;
  padding: 4px 11px 3px;
}
.station-labels .freq-readout::before {
  content: '';
  position: absolute;
  inset: 0;
  pointer-events: none;
  background:
    linear-gradient(var(--bracket-color), var(--bracket-color)) top left / 8px 1.5px no-repeat,
    linear-gradient(var(--bracket-color), var(--bracket-color)) top left / 1.5px 7px no-repeat,
    linear-gradient(var(--bracket-color), var(--bracket-color)) top right / 8px 1.5px no-repeat,
    linear-gradient(var(--bracket-color), var(--bracket-color)) top right / 1.5px 7px no-repeat,
    linear-gradient(var(--bracket-color), var(--bracket-color)) bottom left / 8px 1.5px no-repeat,
    linear-gradient(var(--bracket-color), var(--bracket-color)) bottom left / 1.5px 7px no-repeat,
    linear-gradient(var(--bracket-color), var(--bracket-color)) bottom right / 8px 1.5px no-repeat,
    linear-gradient(var(--bracket-color), var(--bracket-color)) bottom right / 1.5px 7px no-repeat;
  filter: drop-shadow(0 0 2px rgba(255, 255, 255, 0.85));
  transition: opacity 0.25s ease;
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
  color: #ea580c;
}
.frequency.is-locked strong {
  animation: freq-lock-pop 0.68s cubic-bezier(0.22, 1, 0.36, 1);
}
.station-labels .frequency.is-locked .freq-readout::before {
  --bracket-color: rgba(249, 115, 22, 0.94);
  animation: freq-bracket-lock 0.68s cubic-bezier(0.22, 1, 0.36, 1);
}
.frequency[data-freq-status='measuring'] {
  --wave-color: #ea580c;
  --wave-peak: #ffab40;
  --bracket-color: rgba(249, 115, 22, 0.72);
}
.frequency[data-freq-status='measuring'] strong {
  color: #c2410c;
  animation: freq-measuring-breathe 1.5s ease-in-out infinite;
}
.station-labels .frequency[data-freq-status='measuring'] .freq-readout::before {
  animation: freq-bracket-breathe 1.5s ease-in-out infinite;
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
  filter: drop-shadow(0 0 5px #ff8a2a99) drop-shadow(0 0 2px white);
}
.frequency[data-freq-status='empty'],
.frequency.is-idle,
.frequency.is-idle small {
  --wave-color: #8494a0;
  --wave-peak: #97a6b2;
  --bracket-color: rgba(120, 140, 158, 0.36);
  color: #687b8b;
  text-shadow:
    0 0 4px white,
    0 0 10px white,
    0 2px 10px #d4e4f2;
}
.frequency.is-missing:not(.is-idle) {
  --wave-color: #dc2626;
  --wave-peak: #f87171;
  --bracket-color: rgba(220, 38, 38, 0.64);
  color: #b91c1c;
  text-shadow:
    0 0 4px white,
    0 0 10px white,
    0 2px 10px #fecaca;
}
.stem {
  height: 16px;
  width: 1px;
  background: linear-gradient(#158fc2ad, #3dbaff50);
  position: relative;
  transition: background 0.25s ease;
}
.station-badge {
  pointer-events: auto;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 6px 14px;
  border-radius: 999px;
  border: 1px solid #60dcff73;
  background: linear-gradient(155deg, rgba(12, 26, 44, 0.82), rgba(7, 18, 32, 0.74));
  box-shadow:
    0 6px 18px #07142640,
    inset 0 1px 0 #ffffff29;
  color: #f0f8ff;
  font: 600 13px/1.25 var(--el-font-family);
  white-space: nowrap;
  cursor: pointer;
  transition:
    border-color 0.2s ease,
    box-shadow 0.2s ease;
}
.station-badge.is-selected {
  border-color: #66e4ff;
  box-shadow:
    0 0 0 1px #66e4ff66,
    0 8px 20px #07223d52;
}
.station-badge.is-review {
  border-color: #ffb84d94;
}
.station-badge.is-fault {
  border-color: #ff565ba6;
}
.station-badge.is-unconfigured {
  pointer-events: none;
  cursor: default;
  border: 1px dashed rgba(176, 198, 218, 0.54);
  background: linear-gradient(155deg, rgba(22, 34, 48, 0.56), rgba(14, 24, 36, 0.48));
  box-shadow:
    0 4px 12px rgba(7, 18, 32, 0.16),
    inset 0 1px 0 rgba(255, 255, 255, 0.14);
  color: #c2d2e0;
  font-weight: 550;
}
.badge-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #7c95aa;
  flex-shrink: 0;
}
.station-badge.is-unconfigured .badge-dot {
  background: transparent;
  border: 1.5px solid #8ea3b5;
  box-sizing: border-box;
}
.station-badge.is-live .badge-dot {
  background: #42e8ff;
  box-shadow: 0 0 8px #42e8ff;
}
.station-badge.is-scanning .badge-dot {
  animation: badge-dot-pulse 1.1s ease-in-out infinite;
}
.station-badge.is-review .badge-dot {
  background: #ffb84d;
  box-shadow: 0 0 8px #ffb84d;
}
.station-badge.is-fault .badge-dot {
  background: #ff5257;
  box-shadow: 0 0 8px #ff5257;
}
.badge-code {
  font: 700 14px var(--ov-mono);
  color: #7ee8ff;
}
.station-badge.is-unconfigured .badge-code {
  color: #9cb2c5;
  font-weight: 700;
}
.badge-name {
  max-width: 136px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.badge-stem {
  width: 1px;
  height: 12px;
  background: linear-gradient(#5cd8ff8c, transparent);
}
.badge-stem.is-unconfigured {
  background: linear-gradient(rgba(148, 172, 194, 0.55), transparent);
}
.holo-anchor {
  opacity: 0;
  transition: opacity 0.36s ease;
}
.holo-anchor.is-active {
  opacity: 1;
}
.holo-anchor.is-dimmed.is-active {
  opacity: 0.38;
}
.holo-plate {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
  padding: 4px 9px;
  background:
    repeating-linear-gradient(
      0deg,
      rgba(90, 224, 255, 0.07) 0px,
      rgba(90, 224, 255, 0.07) 1px,
      transparent 1px,
      transparent 4px
    ),
    linear-gradient(180deg, rgba(10, 24, 42, 0.76), rgba(6, 18, 34, 0.68));
  border-radius: 5px;
  box-shadow: 0 6px 16px rgba(6, 18, 34, 0.32);
  backdrop-filter: blur(8px);
  transform: perspective(420px) rotateX(6deg);
  white-space: nowrap;
}
.holo-plate:before,
.holo-plate:after {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  width: 6px;
  border-top: 1.5px solid #66e6ffdb;
  border-bottom: 1.5px solid #66e6ffdb;
}
.holo-plate:before {
  left: 0;
  border-left: 1.5px solid #66e6ffdb;
}
.holo-plate:after {
  right: 0;
  border-right: 1.5px solid #66e6ffdb;
}
.holo-code {
  max-width: 132px;
  overflow: hidden;
  text-overflow: ellipsis;
  font: 750 11px/1.2 var(--ov-mono);
  color: #f4fdff;
  letter-spacing: 0.015em;
  text-shadow:
    0 0 6px rgba(24, 200, 255, 0.72),
    0 1px 3px rgba(7, 24, 42, 0.85);
}
.holo-scanning {
  font: 700 11px/1.2 var(--el-font-family);
  color: #dff9ff;
  letter-spacing: 0.06em;
  text-shadow:
    0 0 6px rgba(36, 210, 255, 0.72),
    0 1px 3px rgba(7, 24, 42, 0.82);
}
.holo-plate small {
  font: 700 10px/1.15 var(--ov-mono);
  color: #92efff;
  text-shadow: 0 1px 2px rgba(7, 24, 42, 0.85);
}
@keyframes badge-dot-pulse {
  0%,
  100% {
    opacity: 0.65;
    transform: scale(0.9);
  }
  50% {
    opacity: 1;
    transform: scale(1.22);
  }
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
.stem.is-freq {
  background: linear-gradient(#ea580cb5, #ff942e52);
}
.stem.is-freq:before {
  border-color: #f97316;
}
.stem.is-freq:after {
  background: #ea580c;
  box-shadow: 0 0 0 2px #ff9a3c4d;
}
.stem.is-freq.is-idle {
  background: linear-gradient(#8494a099, #97a6b244);
}
.stem.is-freq.is-idle:after {
  background: #8494a0;
  box-shadow: 0 0 0 2px #97a6b23d;
}
.stem.is-freq.is-missing {
  background: linear-gradient(#dc2626b5, #f8717152);
}
.stem.is-freq.is-missing:before {
  border-color: #ef4444;
}
.stem.is-freq.is-missing:after {
  background: #dc2626;
  box-shadow: 0 0 0 2px #f871714d;
}
.station-labels .stem.is-live:before {
  animation: stem-ping 2.4s cubic-bezier(0.18, 0.85, 0.32, 1) infinite;
}
.station-labels .stem.is-locked {
  background: linear-gradient(#f97316, #ffab4099);
}
.station-labels .stem.is-locked:before {
  border-color: #ff7a1a;
  animation: stem-lock-ping 0.68s cubic-bezier(0.16, 0.84, 0.3, 1);
}
@keyframes freq-lock-pop {
  0% {
    transform: scale(1);
    color: #c2410c;
    text-shadow:
      0 0 14px #ff8c2e,
      0 0 5px white;
  }
  32% {
    transform: scale(1.075);
    color: #ea580c;
    text-shadow:
      0 0 18px #ff8c2e,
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
      0 0 10px #ffb86b88;
  }
  50% {
    opacity: 1;
    text-shadow:
      0 0 6px white,
      0 0 14px #ff8424cc;
  }
}
@keyframes freq-bracket-lock {
  0% {
    transform: scale(1.06);
    opacity: 0.95;
  }
  38% {
    transform: scale(0.95);
    opacity: 1;
  }
  100% {
    transform: scale(1);
    opacity: 0.88;
  }
}
@keyframes freq-bracket-breathe {
  0%,
  100% {
    transform: scale(1.03);
    opacity: 0.44;
  }
  50% {
    transform: scale(0.97);
    opacity: 0.9;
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
.count-delta {
  position: absolute;
  top: -14px;
  left: 20px;
  pointer-events: none;
  font: 800 13px/1 var(--ov-mono);
  color: #7df2ff;
  text-shadow:
    0 0 8px rgba(46, 214, 255, 0.9),
    0 1px 3px rgba(6, 18, 34, 0.85);
  animation: count-delta-rise 0.88s cubic-bezier(0.22, 1, 0.36, 1) forwards;
}
.station-labels .quantity.is-bumped {
  border-color: #7cecff;
  box-shadow:
    0 0 0 1px rgba(114, 232, 255, 0.45),
    0 0 18px rgba(56, 214, 255, 0.36),
    inset 0 1px 0 #ffffff38;
}
.station-labels .quantity.is-bumped .quantity-metrics span:first-child strong {
  animation: quantity-bump-pop 0.64s cubic-bezier(0.22, 1, 0.36, 1);
}
@keyframes count-delta-rise {
  0% {
    opacity: 0;
    transform: translateY(6px) scale(0.9);
  }
  20% {
    opacity: 1;
    transform: translateY(0) scale(1.04);
  }
  100% {
    opacity: 0;
    transform: translateY(-14px) scale(1);
  }
}
@keyframes quantity-bump-pop {
  0% {
    transform: scale(1);
    color: #9ff5ff;
  }
  35% {
    transform: scale(1.1);
    color: #ffffff;
    text-shadow: 0 0 12px rgba(72, 224, 255, 0.92);
  }
  100% {
    transform: scale(1);
  }
}
.quantity {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 5px;
  border: 0;
  background: transparent;
  cursor: pointer;
  pointer-events: auto;
  padding: 3px;
}
.quantity-metrics {
  display: flex;
  align-items: center;
  gap: 12px;
}
.station-labels .quantity {
  position: relative;
  padding: 6px 12px 6px 14px;
  border-radius: 10px;
  border: 1px solid #5cd8ff5c;
  background: linear-gradient(155deg, rgba(11, 24, 40, 0.7), rgba(7, 17, 30, 0.6));
  box-shadow:
    0 6px 18px rgba(7, 19, 34, 0.28),
    inset 0 1px 0 #ffffff24;
  color: #f4fbff;
  text-shadow: 0 1px 4px rgba(5, 16, 30, 0.55);
  overflow: hidden;
}
.station-labels .quantity:before {
  content: '';
  position: absolute;
  left: 0;
  top: 7px;
  bottom: 7px;
  width: 3px;
  border-radius: 0 3px 3px 0;
  background: var(--station-color);
  box-shadow: 0 0 8px var(--station-color);
}
.quantity-metrics span + span {
  padding-left: 12px;
  border-left: 1px solid #2e74995c;
  color: #007eb5;
}
.station-labels .quantity-metrics span + span {
  border-left-color: #7ee8ff3d;
  color: #66e6ff;
}
.quantity strong,
.quantity small {
  display: block;
}
.quantity small {
  font: 700 10.5px var(--el-font-family);
  color: #2c4e72;
}
.station-labels .quantity small {
  color: #a8cde6;
}
.quantity strong {
  font: 800 28px/1.05 var(--ov-mono);
}
.quantity-share {
  display: flex;
  align-items: center;
  gap: 6px;
}
.share-track {
  flex: 1;
  height: 3.5px;
  border-radius: 999px;
  background: rgba(148, 196, 232, 0.22);
  overflow: hidden;
}
.share-fill {
  display: block;
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--station-color), #a6f2ff);
  box-shadow: 0 0 6px var(--station-color);
  transition: width 0.5s cubic-bezier(0.22, 1, 0.36, 1);
}
.quantity-share em {
  font: 700 10px/1 var(--ov-mono);
  font-style: normal;
  color: #b7d8ee;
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
  bottom: calc(100% + 5px);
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
.fallback-title:disabled {
  cursor: default;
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
