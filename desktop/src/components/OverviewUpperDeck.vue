<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { formatDate } from '../lib/format'
import {
  allocateShares,
  buildComparison,
  formatBucket,
  formatChange,
  formatFrequency,
  quantityFormat,
  slotStateLabels,
  type OverviewScope,
  type OverviewSlotMachine,
  type OverviewSummary,
} from '../lib/overview'
import {
  drawComparisonChart,
  drawOpticalTrendChart,
  drawQuantityDial,
  hitChartBucket,
  type ChartHover,
} from '../lib/overviewCharts'

const props = defineProps<{
  summary: OverviewSummary
  slots: OverviewSlotMachine[]
  focus: OverviewScope
  pulse: number
  paused: boolean
}>()
const emit = defineEmits<{
  selectMachine: [slot: number | null]
  hoverMachine: [slot: number | null]
}>()

const focused = computed(() => (props.focus === null ? null : props.slots[props.focus - 1]))
const counts = computed(() =>
  props.focus === null ? props.summary.line : props.summary.slots[props.focus - 1],
)
const labels = computed(() =>
  props.summary.current_buckets.map((key) => formatBucket(key, props.summary.period)),
)
const comparison = computed(() => buildComparison(props.summary, props.slots, props.focus))
const periodLabel = computed(
  () => ({ today: '今日', week: '本周', month: '本月' })[props.summary.period],
)
const scopeLabel = computed(() => focused.value?.name ?? '全产线')
const shareText = computed(() =>
  focused.value?.share == null ? '—' : focused.value.share.toFixed(1) + '%',
)
const digits = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
const metrics = computed(() => {
  const values = counts.value
  const hourly = props.summary.period === 'today'
  return [
    { key: 'cycles', label: '检测总量', value: values.total },
    { key: 'previous', label: '上期同期', value: values.previous_total },
    {
      key: 'recent',
      label: hourly ? '近 1 小时' : '日均检测',
      value: hourly ? values.recent_hour : values.total / props.summary.elapsed_days,
    },
  ].map((item) => ({ ...item, text: quantityFormat.format(item.value) }))
})

// 峰值、节拍和均值分别取已发生时段、滚动十分钟和已历经的桶数。
const peak = computed(() => {
  const values = counts.value.current_counts
  const highest = Math.max(0, ...values.map((value) => value ?? 0))
  return highest
    ? labels.value[values.indexOf(highest)] + ' · ' + quantityFormat.format(highest)
    : '—'
})
const leader = computed(() => {
  const slots = props.slots.filter((slot) => slot.configured && slot.counts!.total > 0)
  const max = Math.max(0, ...slots.map((slot) => slot.counts!.total))
  return (
    slots
      .filter((slot) => slot.counts!.total === max)
      .map((slot) => slot.name)
      .join('、') || '—'
  )
})
const online = computed(() => props.slots.filter((slot) => slot.slotState === 'running').length)
const configured = computed(() => props.slots.filter((slot) => slot.configured).length)
const ticker = computed(() => {
  const record = props.summary.line.latest_record
  if (!record) return []
  return [
    record.machine_name,
    formatDate(record.finish_time),
    formatFrequency(record.final_frequency_hz),
  ]
})

const dialCanvas = ref<HTMLCanvasElement | null>(null)
const trendCanvas = ref<HTMLCanvasElement | null>(null)
const comparisonCanvas = ref<HTMLCanvasElement | null>(null)
const trendHover = reactive<ChartHover>({ index: null, x: 0, y: 0 })
const compareHover = reactive<ChartHover>({ index: null, x: 0, y: 0 })

function updateHover(event: PointerEvent, hover: ChartHover, length: number) {
  const rect = (event.currentTarget as HTMLCanvasElement).getBoundingClientRect()
  const x = event.clientX - rect.left
  hover.index = hitChartBucket(x, rect.width, length)
  hover.x = Math.max(4, x + 165 > rect.width ? x - 160 : x + 8)
  hover.y = event.clientY - rect.top
}

const trendRows = computed(() => {
  const index = trendHover.index
  if (index === null || counts.value.current_counts[index] == null) return []
  const count = counts.value.current_counts[index]!
  const rows = [{ label: scopeLabel.value, value: quantityFormat.format(count) + ' 条' }]
  if (focused.value) {
    const shares = allocateShares(props.summary.slots.map((slot) => slot.current_counts[index]!))
    const share = shares[focused.value.slotIndex - 1]
    rows.push({ label: '占全线', value: share === null ? '—' : share.toFixed(1) + '%' })
  } else {
    for (const slot of props.slots)
      rows.push({
        label: slot.configured ? slot.name : slot.slotCode + ' 未配置',
        value: quantityFormat.format(slot.counts!.current_counts[index]!) + ' 条',
      })
  }
  return rows
})
const comparisonRows = computed(() => {
  const index = compareHover.index
  if (index === null) return []
  return comparison.value.series.map((line) => {
    const value = line.values[index]
    const key = (line.dashed ? props.summary.previous_buckets : props.summary.current_buckets)[
      index
    ]
    const label = focused.value && key ? line.label + ' · ' + key.slice(5, 10) : line.label
    return {
      label,
      value: value == null ? '—' : quantityFormat.format(value) + ' 条',
      color: line.color,
    }
  })
})
watch(
  [() => props.focus, () => props.summary.period, () => props.summary.current_buckets[0]],
  () => {
    trendHover.index = compareHover.index = null
  },
)

// 光子抵达时重播三联屏细丝，离开或隐藏页面立即取消帧循环。
const deck = ref<HTMLElement | null>(null)
watch(
  () => props.pulse,
  () => {
    if (!deck.value || props.paused) return
    deck.value.classList.remove('pulse-commit')
    void deck.value.offsetWidth
    deck.value.classList.add('pulse-commit')
  },
)
let frame = 0
function drawFrame(now: number) {
  frame = 0
  if (props.paused || document.hidden) return
  drawQuantityDial(
    dialCanvas.value!,
    props.slots,
    props.summary.line.total,
    props.focus,
    now / 1000,
  )
  drawOpticalTrendChart(
    trendCanvas.value!,
    counts.value.current_counts,
    labels.value,
    props.summary.current_index,
    trendHover,
    now / 1000,
  )
  drawComparisonChart(
    comparisonCanvas.value!,
    comparison.value.series,
    comparison.value.labels,
    compareHover,
  )
  frame = requestAnimationFrame(drawFrame)
}
function syncLoop() {
  cancelAnimationFrame(frame)
  frame = props.paused || document.hidden ? 0 : requestAnimationFrame(drawFrame)
}
watch(() => props.paused, syncLoop, { flush: 'sync' })
onMounted(syncLoop)
onBeforeUnmount(() => cancelAnimationFrame(frame))
</script>

<template>
  <div ref="deck" class="overview-deck">
    <article class="deck-panel is-left">
      <div class="panel-head">
        <span class="panel-title"><i aria-hidden="true" />检测量与机台占比</span>
        <span class="meta-pill">{{ scopeLabel }}</span>
      </div>
      <div class="zone-rule" aria-hidden="true" />
      <div class="kpi-body">
        <div class="mini-dial-box" data-metric="dial">
          <canvas
            ref="dialCanvas"
            class="hud-canvas"
            :aria-label="focus === null ? '全产线检测总量及三机占比' : '单机检测量占全线比例'"
          />
          <span class="sr-only metric-value">{{
            focus === null ? quantityFormat.format(counts.total) : shareText
          }}</span>
        </div>
        <div class="kpi-right">
          <div class="odo-grid">
            <div
              v-for="metric in metrics"
              :key="metric.key"
              class="odo-tile"
              :data-metric="metric.key"
            >
              <span class="odo-accent-bar" aria-hidden="true" />
              <span class="odo-label">{{ metric.label }}</span>
              <div
                class="odometer"
                :style="{
                  fontSize: metric.text.length > 5 ? 'clamp(12px, 1.05vw, 18px)' : undefined,
                }"
              >
                <span class="sr-only metric-value">{{ metric.text }}</span>
                <template v-for="(char, index) in metric.text" :key="metric.text.length - index">
                  <span v-if="char === ',' || char === '.'" class="odo-sep" aria-hidden="true">{{
                    char
                  }}</span>
                  <span v-else class="odo-slot" aria-hidden="true"
                    ><span
                      class="odo-drum"
                      :style="{
                        transform: 'translateY(' + -Number(char) * 10 + '%)',
                        transitionDelay: index * 20 + 'ms',
                      }"
                    >
                      <span v-for="digit in digits" :key="digit">{{ digit }}</span>
                    </span></span
                  >
                </template>
              </div>
              <div class="odo-caption" v-if="metric.key === 'previous'">
                <span
                  class="delta-pill"
                  :class="{
                    'is-down': (counts.change_percent ?? 0) < 0,
                    'is-muted': counts.change_percent === null,
                  }"
                  >{{ formatChange(counts.change_percent) }}</span
                >
              </div>
            </div>
          </div>
          <div class="machine-bars">
            <button
              v-for="slot in slots"
              :key="slot.slotIndex"
              type="button"
              class="m-bar-btn"
              :class="[
                'is-' + (slot.slotState === 'disabled' ? 'standby' : slot.slotState),
                {
                  active: focus === slot.slotIndex,
                  'is-dimmed': focus !== null && focus !== slot.slotIndex,
                },
              ]"
              :data-machine-bar="slot.slotIndex"
              :data-slot-state="slot.slotState"
              :style="{ '--slot-color': slot.color }"
              :title="slot.name + ' · ' + slotStateLabels[slot.slotState]"
              @click="emit('selectMachine', focus === slot.slotIndex ? null : slot.slotIndex)"
              @pointerenter="emit('hoverMachine', slot.slotIndex)"
              @pointerleave="emit('hoverMachine', null)"
            >
              <span class="m-bar-name"
                ><i class="m-bar-dot" aria-hidden="true" /><span class="m-bar-label">{{
                  slot.configured ? slot.name : slot.slotCode + ' 未配置'
                }}</span></span
              >
              <span class="m-bar-track"
                ><span v-if="slot.share" class="m-bar-fill" :style="{ width: slot.share + '%' }"
              /></span>
              <span class="m-bar-count">{{ quantityFormat.format(slot.counts!.total) }} 条</span>
              <span class="m-bar-rate">{{
                slot.share === null ? '—' : slot.share.toFixed(1) + '%'
              }}</span>
            </button>
          </div>
        </div>
      </div>
    </article>

    <article class="deck-panel is-center">
      <div class="panel-head">
        <span class="panel-title"
          ><i class="is-cyan" aria-hidden="true" />{{ periodLabel }}检测量趋势</span
        >
        <div class="panel-meta">
          <span class="meta-inline"
            >峰值 <strong>{{ peak }}</strong></span
          >
          <span class="meta-inline"
            >节拍 <strong>{{ quantityFormat.format(counts.recent_ten / 10) }}/分</strong></span
          >
        </div>
      </div>
      <div class="zone-rule" aria-hidden="true" />
      <div class="chart-well">
        <canvas
          ref="trendCanvas"
          class="hud-canvas"
          aria-label="检测量趋势图"
          @pointermove="updateHover($event, trendHover, labels.length)"
          @pointerleave="trendHover.index = null"
        />
        <div
          v-if="trendRows.length"
          class="chart-tip visible"
          :style="{ left: trendHover.x + 'px' }"
        >
          <div class="tt-time">{{ labels[trendHover.index!] }}</div>
          <div v-for="(row, index) in trendRows" :key="index" class="tt-row">
            <span>{{ row.label }}</span
            ><strong>{{ row.value }}</strong>
          </div>
        </div>
      </div>
      <div class="trend-foot">
        <div class="trend-chips">
          <span
            >时段均值<strong
              >{{ quantityFormat.format(counts.total / (summary.current_index + 1))
              }}{{ summary.period === 'today' ? '/时' : '/日' }}</strong
            ></span
          >
          <span
            >当前时段<strong
              >{{ labels[summary.current_index] }} ·
              {{ quantityFormat.format(counts.current_counts[summary.current_index]!) }}</strong
            ></span
          >
        </div>
        <span class="trend-legend"
          ><span><i class="legend-bar" />检测量</span></span
        >
      </div>
    </article>

    <article class="deck-panel is-right">
      <div class="panel-head">
        <span class="panel-title"
          ><i class="is-amber" aria-hidden="true" />{{
            focused ? '本期与上期对比' : '各机检测量对比'
          }}</span
        >
        <div class="panel-meta" v-if="focus === null">
          <span class="meta-inline lead-machine" :title="leader"
            >主力 <strong>{{ leader }}</strong></span
          >
          <span class="meta-inline"
            >在线 <strong>{{ online }}/{{ configured }}</strong></span
          >
        </div>
        <span v-else class="meta-inline">{{ formatChange(counts.change_percent) }}</span>
      </div>
      <div class="zone-rule" aria-hidden="true" />
      <div class="chart-well">
        <canvas
          ref="comparisonCanvas"
          class="hud-canvas"
          aria-label="各机及两期检测量对比图"
          @pointermove="updateHover($event, compareHover, comparison.labels.length)"
          @pointerleave="compareHover.index = null"
        />
        <span v-if="!configured || focused?.configured === false" class="chart-empty"
          >暂无配置机台</span
        >
        <div
          v-if="comparisonRows.length"
          class="chart-tip visible"
          :style="{ left: compareHover.x + 'px' }"
        >
          <div class="tt-time">{{ comparison.labels[compareHover.index!] }}</div>
          <div v-for="(row, index) in comparisonRows" :key="index" class="tt-row">
            <span :style="{ color: row.color }">{{ row.label }}</span
            ><strong>{{ row.value }}</strong>
          </div>
        </div>
      </div>
      <div class="comparison-foot">
        <div class="series-legend">
          <span v-for="(line, index) in comparison.series" :key="index"
            ><i :class="{ dashed: line.dashed }" :style="{ borderColor: line.color }" /><b>{{
              line.label
            }}</b></span
          >
        </div>
        <span class="record-ticker" :title="ticker.join(' · ')">
          <i aria-hidden="true" /><span>全线最新入库</span>
          <span v-for="(part, index) in ticker" :key="index" class="ticker-detail">{{ part }}</span>
          <span v-if="!ticker.length">暂无入库记录</span>
        </span>
      </div>
    </article>
  </div>
</template>

<style scoped>
.overview-deck {
  display: grid;
  grid-template-columns: minmax(360px, 1.16fr) minmax(380px, 1.3fr) minmax(310px, 1fr);
  gap: 0;
  padding: 2px 2px 0;
  pointer-events: none;
}

.deck-panel {
  position: relative;
  height: clamp(220px, 31vh, 304px);
  padding: 6px 22px 8px;
  display: flex;
  flex-direction: column;
  background: transparent;
  border: 0;
  overflow: visible;
  pointer-events: auto;
  -webkit-font-smoothing: antialiased;
}

.deck-panel.is-left {
  padding-left: 2px;
}

.deck-panel.is-right {
  padding-right: 2px;
}

/* 三联区之间的 1px 纵向渐隐光学细丝。 */
.deck-panel + .deck-panel::before {
  content: '';
  position: absolute;
  left: 0;
  top: 8%;
  bottom: 8%;
  width: 1px;
  background: linear-gradient(
    180deg,
    transparent 0%,
    rgba(114, 214, 255, 0.36) 28%,
    rgba(114, 214, 255, 0.14) 72%,
    transparent 100%
  );
  pointer-events: none;
}

.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding-bottom: 8px;
  flex: none;
}

.panel-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  font-weight: 700;
  color: var(--ov-ink-1);
  letter-spacing: 0.015em;
  white-space: nowrap;
}

.panel-title i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--ov-accent);
  box-shadow: 0 0 8px rgba(98, 198, 247, 0.65);
  flex: none;
}

.panel-title i.is-cyan {
  background: var(--ov-cyan);
  box-shadow: 0 0 8px rgba(138, 234, 255, 0.65);
}

.panel-title i.is-amber {
  background: var(--ov-amber);
  box-shadow: 0 0 8px rgba(244, 161, 60, 0.72);
}

.panel-meta {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  font-family: var(--ov-font-mono);
  font-size: 12px;
  font-weight: 600;
  color: var(--ov-ink-3);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.meta-pill {
  padding: 1.5px 8px;
  border-radius: 999px;
  background: rgba(98, 198, 247, 0.12);
  border: 1px solid rgba(114, 214, 255, 0.24);
  color: var(--ov-ink-2);
  font-family: var(--ov-font-mono);
  font-size: 11.5px;
  font-weight: 650;
}

.meta-inline {
  color: var(--ov-ink-3);
  font-size: 12px;
  font-weight: 600;
}

.meta-inline strong {
  color: var(--ov-ink-1);
  font-weight: 700;
}

.delta-pill {
  color: var(--ov-emerald-ink);
  font-family: var(--ov-font-mono);
  font-size: 12px;
  font-weight: 700;
}

.delta-pill.is-muted {
  color: var(--ov-ink-3);
}

/* 标题下方 1px 渐隐光学细丝，锁频时划过流光脉冲。 */
.zone-rule {
  position: relative;
  width: 100%;
  height: 1px;
  margin-bottom: 10px;
  background: linear-gradient(
    90deg,
    rgba(110, 214, 255, 0.42) 0%,
    rgba(110, 214, 255, 0.14) 70%,
    transparent 100%
  );
  overflow: hidden;
  flex: none;
}

.deck-panel.is-right .zone-rule {
  background: linear-gradient(
    90deg,
    rgba(244, 161, 60, 0.46) 0%,
    rgba(48, 224, 164, 0.2) 70%,
    transparent 100%
  );
}

.zone-rule::after {
  content: '';
  position: absolute;
  inset: 0;
  width: 36%;
  background: linear-gradient(
    90deg,
    transparent,
    var(--rule-pulse, #18d496) 55%,
    #ffffff 78%,
    transparent
  );
  transform: translateX(-130%);
  opacity: 0;
}

.pulse-commit .zone-rule::after {
  --rule-pulse: #18d496;
  animation: zoneRuleSweep 620ms var(--ov-ease-expo) forwards;
}

@keyframes zoneRuleSweep {
  0% {
    transform: translateX(-120%);
    opacity: 1;
  }
  100% {
    transform: translateX(320%);
    opacity: 0;
  }
}

.kpi-body {
  flex: 1;
  min-height: 0;
  display: flex;
  align-items: center;
  gap: 16px;
}

.mini-dial-box {
  position: relative;
  width: 156px;
  height: 156px;
  flex: none;
}

.hud-canvas {
  width: 100%;
  height: 100%;
  display: block;
}

.kpi-right {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  justify-content: center;
  gap: 14px;
}

.odo-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.04fr) minmax(0, 1.08fr) minmax(0, 0.88fr);
}

.odo-tile {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 0 9px 0 0;
}

.odo-tile + .odo-tile {
  padding-left: 11px;
}

.odo-tile + .odo-tile::before {
  content: '';
  position: absolute;
  left: 0;
  top: 10%;
  bottom: 10%;
  width: 1px;
  background: linear-gradient(180deg, transparent, rgba(124, 210, 255, 0.26), transparent);
}

.odo-accent-bar {
  display: block;
  width: 20px;
  height: 2.5px;
  border-radius: 99px;
  background: var(--ov-accent);
  margin-bottom: 2px;
  opacity: 0.88;
}

.odo-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 4px;
}

.odo-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ov-ink-2);
  white-space: nowrap;
}

.odo-pct {
  font-family: var(--ov-font-mono);
  font-size: 10.5px;
  font-weight: 650;
  color: var(--ov-ink-4);
  font-variant-numeric: tabular-nums;
}

.odometer {
  display: inline-flex;
  align-items: baseline;
  height: 38px;
  font-family: var(--ov-font-mono);
  font-size: 30px;
  font-weight: 800;
  line-height: 38px;
  letter-spacing: -0.025em;
  color: var(--ov-ink-1);
  font-variant-numeric: tabular-nums;
  overflow: hidden;
  mask-image: linear-gradient(180deg, transparent 0%, #000 12%, #000 88%, transparent 100%);
  -webkit-mask-image: linear-gradient(180deg, transparent 0%, #000 12%, #000 88%, transparent 100%);
}

.odo-slot {
  display: inline-block;
  height: 38px;
  overflow: hidden;
}

.odo-drum {
  display: flex;
  flex-direction: column;
  transition: transform 540ms cubic-bezier(0.18, 0.94, 0.24, 1);
  will-change: transform;
}

.odo-drum span {
  display: block;
  height: 38px;
  line-height: 38px;
  text-align: center;
}

.odo-sep {
  color: var(--ov-ink-4);
  font-weight: 500;
  padding: 0 0.5px;
}

.machine-bars {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.m-bar-btn {
  display: grid;
  grid-template-columns: minmax(60px, 82px) 1fr 48px 52px;
  align-items: center;
  gap: 8px;
  padding: 4px 7px;
  margin: 0 -7px;
  border-radius: 6px;
  border: 0;
  background: transparent;
  cursor: pointer;
  text-align: left;
  transition:
    background-color 160ms ease,
    opacity 180ms ease;
}

.m-bar-btn:hover {
  background: rgba(102, 204, 255, 0.1);
}

.m-bar-btn.active {
  background: rgba(102, 204, 255, 0.16);
}

.m-bar-btn.is-dimmed {
  opacity: 0.4;
}

.m-bar-btn.is-dimmed:hover {
  opacity: 0.95;
}

.m-bar-name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 12.5px;
  font-weight: 650;
  color: var(--ov-ink-1);
  white-space: nowrap;
}

.m-bar-label {
  overflow: hidden;
  text-overflow: ellipsis;
}

.m-bar-btn.is-unconfigured .m-bar-name {
  color: rgba(132, 198, 245, 0.72);
  font-weight: 500;
}

.m-bar-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ov-emerald);
  flex: none;
}

.m-bar-btn.is-disconnected .m-bar-dot {
  background: var(--ov-amber);
  box-shadow: 0 0 6px rgba(244, 161, 60, 0.72);
}

.m-bar-btn.is-fault .m-bar-dot,
.m-bar-btn.is-standby .m-bar-dot {
  background: var(--ov-danger);
  box-shadow: 0 0 6px rgba(255, 77, 94, 0.76);
}

.m-bar-btn.is-unconfigured .m-bar-dot {
  background: transparent;
  border: 1px dashed rgba(108, 198, 255, 0.72);
}

.m-bar-track {
  position: relative;
  height: 3px;
  border-radius: 99px;
  background: rgba(132, 204, 255, 0.14);
  overflow: visible;
}

.m-bar-btn.is-unconfigured .m-bar-track {
  height: 0;
  background: transparent;
  border-top: 1px dashed rgba(108, 198, 255, 0.34);
}

.m-bar-fill {
  position: relative;
  display: block;
  height: 100%;
  border-radius: 99px;
  background: var(--slot-color);
  transition: width 460ms var(--ov-ease-expo);
}

.m-bar-fill::after {
  content: '';
  position: absolute;
  right: -2px;
  top: 50%;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  transform: translateY(-50%);
  background: var(--slot-color);
  box-shadow: 0 0 6px var(--slot-color);
}

.m-bar-rate {
  font-family: var(--ov-font-mono);
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ov-ink-1);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.m-bar-count {
  font-family: var(--ov-font-mono);
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ov-ink-3);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.chart-well {
  position: relative;
  flex: 1;
  min-height: 0;
}

.trend-foot,
.comparison-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-top: 8px;
  font-size: 12px;
  color: var(--ov-ink-3);
  flex: none;
}

.trend-chips {
  display: inline-flex;
  align-items: center;
  gap: 12px;
  font-variant-numeric: tabular-nums;
}

.trend-chips strong {
  font-family: var(--ov-font-mono);
  font-weight: 700;
  color: var(--ov-ink-1);
  margin-left: 4px;
}

.trend-legend {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  font-size: 11.5px;
}

.trend-legend span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.legend-bar {
  width: 6px;
  height: 9px;
  border-radius: 2px;
  background: linear-gradient(180deg, #4ec8ff, #30e0a4);
  display: inline-block;
}

.legend-line {
  width: 10px;
  height: 2px;
  border-radius: 99px;
  background: var(--ov-cyan);
  display: inline-block;
}

.chart-tip {
  position: absolute;
  top: 4px;
  left: 0;
  z-index: 20;
  min-width: 126px;
  padding: 6px 9px;
  border-radius: 8px;
  background: rgba(12, 20, 35, 0.9);
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
  border: 1px solid rgba(114, 198, 255, 0.26);
  color: #eef6ff;
  font-size: 11px;
  pointer-events: none;
  opacity: 0;
  transition: opacity 110ms ease;
}

.chart-tip.visible {
  opacity: 1;
}

.tt-time {
  font-family: var(--ov-font-mono);
  font-size: 10.5px;
  color: #92eeff;
  margin-bottom: 3px;
}

.tt-row {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  line-height: 1.5;
  font-variant-numeric: tabular-nums;
}

.record-ticker {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 1px 4px;
  max-width: 100%;
  color: var(--ov-ink-2);
  font-family: var(--ov-font-mono);
  font-size: 11px;
  font-weight: 650;
}
.record-ticker span {
  max-width: 100%;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ticker-detail::before {
  content: '· ';
}

.record-ticker i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--ov-cyan);
  box-shadow: 0 0 6px var(--ov-cyan);
  flex: none;
}

@media (max-width: 1440px), (max-height: 820px) {
  .mini-dial-box {
    width: 132px;
    height: 132px;
  }
  .kpi-body {
    gap: 12px;
  }
  .kpi-right {
    gap: 10px;
  }
  .odo-tile {
    padding-right: 7px;
  }
  .odo-tile + .odo-tile {
    padding-left: 9px;
  }
  .odometer {
    font-size: 25px;
    height: 32px;
    line-height: 32px;
  }
  .odo-slot,
  .odo-drum span {
    height: 32px;
    line-height: 32px;
  }
  .odo-label {
    font-size: 11px;
  }
  .odo-pct {
    font-size: 10px;
  }
  .machine-bars {
    gap: 5px;
  }
  .m-bar-btn {
    padding: 3px 6px;
  }
  .m-bar-name,
  .m-bar-rate {
    font-size: 11.5px;
  }
  .m-bar-count {
    font-size: 10.5px;
  }
  .deck-panel {
    padding: 5px 15px 6px;
  }
}

@media (max-width: 1280px) {
  .overview-deck {
    grid-template-columns: 1.08fr 1.24fr 1fr;
  }
  .mini-dial-box {
    width: 110px;
    height: 110px;
  }
  .kpi-body {
    gap: 10px;
  }
  .odo-tile {
    padding-right: 8px;
  }
  .odo-tile + .odo-tile {
    padding-left: 9px;
  }
  .odo-label {
    font-size: 10.5px;
  }
  .odo-pct {
    font-size: 9.5px;
  }
  .odometer {
    font-size: 19px;
    height: 25px;
    line-height: 25px;
  }
  .odo-slot,
  .odo-drum span {
    height: 25px;
    line-height: 25px;
  }
  .m-bar-btn {
    grid-template-columns: minmax(52px, 66px) 1fr 40px 42px;
    gap: 6px;
  }
}

.comparison-foot {
  flex-direction: column;
  align-items: flex-start;
  gap: 3px;
}
.series-legend {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 15px;
  max-width: 100%;
}
.series-legend span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}
.series-legend b {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  font-weight: 500;
}
.series-legend i {
  width: 13px;
  border-top: 2px solid;
  flex: none;
}
.series-legend i.dashed {
  border-top-style: dashed;
}
.delta-pill {
  font-size: 10px;
  white-space: nowrap;
}
.delta-pill.is-down {
  color: var(--ov-amber-ink);
}
.odo-caption {
  min-height: 13px;
}
.chart-tip {
  max-width: 80%;
}
.tt-row span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.chart-empty {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  color: var(--ov-ink-3);
  pointer-events: none;
}
.lead-machine {
  max-width: 12em;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
