<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { formatDate } from '../lib/format'
import {
  allocateShares,
  buildComparison,
  formatBucket,
  formatChange,
  formatFrequency,
  formatOverviewDate,
  periodLabels,
  quantityFormat,
  slotStateLabels,
  type OverviewPeriod,
  type OverviewScope,
  type OverviewSlotMachine,
  type OverviewSummary,
} from '../lib/overview'
import {
  drawComparisonChart,
  drawTrendChart,
  hitChartBucket,
  type ChartHover,
} from '../lib/overviewCharts'

const props = defineProps<{
  summary: OverviewSummary | null
  period: OverviewPeriod
  slots: OverviewSlotMachine[]
  focus: OverviewScope
  paused: boolean
  warRoom?: boolean
}>()
const emit = defineEmits<{
  selectMachine: [slot: OverviewScope]
  period: [period: OverviewPeriod]
  review: []
}>()
const focused = computed(() => (props.focus === null ? null : props.slots[props.focus - 1]))
const counts = computed(() =>
  props.focus === null ? props.summary?.line : props.summary?.slots[props.focus - 1],
)
const labels = computed(
  () => props.summary?.current_buckets.map((key) => formatBucket(key, props.period)) ?? [],
)
const comparison = computed(() =>
  props.summary
    ? buildComparison(props.summary, props.slots, props.focus)
    : { labels: [], series: [] },
)
const periodName = computed(() => periodLabels[props.period])
const latest = computed(() => props.summary?.line.latest_record)
const peak = computed(() => {
  const values = counts.value?.current_counts ?? []
  const max = Math.max(0, ...values.map((value) => value ?? 0))
  return max ? labels.value[values.indexOf(max)] + ' · ' + quantityFormat.format(max) : '—'
})
const metrics = computed(() => {
  const data = counts.value
  return [
    { key: 'previous', label: '上期同期', value: data?.previous_total },
    {
      key: 'recent',
      label: props.period === 'today' ? '近1小时' : '日均检测',
      value:
        data &&
        (props.period === 'today' ? data.recent_hour : data.total / props.summary!.elapsed_days),
    },
    { key: 'pace', label: '平均节拍', value: data && data.recent_ten / 10 },
  ]
})
const deck = ref<HTMLElement>(),
  trend = ref<HTMLCanvasElement>(),
  compare = ref<HTMLCanvasElement>()
const trendHover = reactive<ChartHover>({ index: null, x: 0, y: 0 })
const compareHover = reactive<ChartHover>({ index: null, x: 0, y: 0 })
let trendLeft: number | undefined
let compareLeft: number | undefined
function hover(event: PointerEvent, target: ChartHover, length: number, left?: number) {
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const x = event.clientX - rect.left
  target.index = hitChartBucket(x, rect.width, length, left)
  target.x = Math.max(0, Math.min(rect.width - 152, x + 12))
  target.y = Math.max(1, Math.min(rect.height - 70, event.clientY - rect.top))
}
const trendRows = computed(() => {
  const i = trendHover.index
  if (i == null || counts.value?.current_counts[i] == null || !props.summary) return []
  const rows = [
    { label: focused.value?.name ?? '全产线', text: counts.value.current_counts[i] + ' 条' },
  ]
  if (focused.value) {
    const share = allocateShares(props.summary.slots.map((slot) => slot.current_counts[i]!))[
      focused.value.slotIndex - 1
    ]
    rows.push({ label: '占全线', text: share == null ? '—' : share.toFixed(1) + '%' })
  } else
    for (const slot of props.slots.filter((slot) => slot.configured)) {
      rows.push({ label: slot.name, text: slot.counts!.current_counts[i] + ' 条' })
    }
  return rows
})
const compareRows = computed(() => {
  const i = compareHover.index
  if (i === null || !props.summary) return []
  return comparison.value.series.map((line) => {
    const bucket = (line.dashed ? props.summary!.previous_buckets : props.summary!.current_buckets)[
      i
    ]
    return {
      label: line.label + (focused.value && bucket ? ' · ' + bucket.slice(5, 10) : ''),
      text: line.values[i] == null ? '—' : line.values[i] + ' 条',
    }
  })
})

// 静态图只在数据、尺寸或悬停变化后绘制一帧，隐藏或离页时取消待绘帧。
let frame = 0
let observer: ResizeObserver | undefined
function scheduleDraw() {
  cancelAnimationFrame(frame)
  if (props.paused || document.hidden || !trend.value || !compare.value) return
  frame = requestAnimationFrame(() => {
    trendLeft = drawTrendChart(
      trend.value!,
      counts.value?.current_counts ?? [],
      labels.value,
      props.summary?.current_index ?? 0,
      trendHover,
      Boolean(props.warRoom),
    )
    compareLeft = drawComparisonChart(
      compare.value!,
      comparison.value.series,
      comparison.value.labels,
      compareHover,
      Boolean(props.warRoom),
    )
  })
}
watch([() => props.summary?.current_buckets[0], () => props.period, () => props.focus], () => {
  trendHover.index = compareHover.index = null
})
watch(
  [
    () => props.summary,
    comparison,
    trendHover,
    compareHover,
    () => props.paused,
    () => props.warRoom,
  ],
  scheduleDraw,
  { flush: 'post' },
)
onMounted(() => {
  observer = new ResizeObserver(scheduleDraw)
  observer.observe(deck.value!)
  scheduleDraw()
})
onBeforeUnmount(() => {
  observer?.disconnect()
  cancelAnimationFrame(frame)
})
</script>

<template>
  <div ref="deck" :class="['overview-deck', { 'is-war-room': warRoom }]">
    <article class="hud-card is-left">
      <header class="card-head">
        <h2>产能与机台分布</h2>
        <button
          v-if="focused"
          class="scope-return"
          data-focus="all"
          :title="focused.name + ' · 返回全产线'"
          @click="emit('selectMachine', null)"
        >
          <b>{{ focused.name }}</b> <span>↩ 全产线</span>
        </button>
        <div class="period-switch" role="tablist" aria-label="统计周期">
          <button
            v-for="(name, key) in periodLabels"
            :key="key"
            role="tab"
            :aria-selected="key === period"
            :data-period="key"
            @click="emit('period', key)"
          >
            {{ name }}
          </button>
        </div>
      </header>
      <div class="output-row">
        <div class="output" data-metric="cycles">
          <strong class="metric-value">{{
            counts ? quantityFormat.format(counts.total) : '—'
          }}</strong
          ><small>条</small>
          <span class="delta-pill" :class="{ down: (counts?.change_percent ?? 0) < 0 }">{{
            counts ? formatChange(counts.change_percent) : '—'
          }}</span>
        </div>
        <div class="secondary">
          <div v-for="metric in metrics" :key="metric.key" :data-metric="metric.key">
            <small>{{ metric.label }}</small
            ><strong class="metric-value">{{
              metric.value == null ? '—' : quantityFormat.format(metric.value)
            }}</strong
            ><small v-if="metric.key === 'pace'">/分</small>
          </div>
        </div>
      </div>
      <div class="distribution">
        <span class="hud-date">{{ summary && formatOverviewDate(summary) }}</span>
        <span>{{
          focused
            ? '占全线 ' + (focused.share == null || !summary ? '—' : focused.share.toFixed(1) + '%')
            : '全线占比'
        }}</span>
      </div>
      <div class="share-track">
        <i
          v-for="slot in slots.filter((s) => !focused || s.slotIndex === focus)"
          :key="slot.slotIndex"
          :style="{ background: slot.color, width: (summary ? (slot.share ?? 0) : 0) + '%' }"
        />
      </div>
      <div class="machine-bars">
        <button
          v-for="slot in slots"
          :key="slot.slotIndex"
          :data-machine-bar="slot.slotIndex"
          :data-focus="slot.slotIndex"
          :data-slot-state="slot.slotState"
          :disabled="!slot.configured"
          :aria-pressed="focus === slot.slotIndex"
          :style="{ '--series': slot.color }"
          :title="slot.name + ' · ' + slotStateLabels[slot.slotState]"
          @click="
            slot.configured &&
            emit('selectMachine', focus === slot.slotIndex ? null : slot.slotIndex)
          "
        >
          <span class="machine-name"><i class="state-dot" />{{ slot.name }}</span>
          <span class="bar-track"
            ><i :style="{ width: (summary ? (slot.share ?? 0) : 0) + '%' }"
          /></span>
          <strong class="m-bar-count">{{
            summary ? quantityFormat.format(slot.counts!.total) + ' 条' : '—'
          }}</strong>
          <span class="share">{{
            !summary || slot.share === null ? '—' : slot.share.toFixed(1) + '%'
          }}</span>
        </button>
      </div>
    </article>
    <article class="hud-card is-center">
      <header class="card-head">
        <h2 class="panel-title">{{ period === 'today' ? '分时' : '分日' }}检测趋势</h2>
        <div class="chart-meta">
          <span
            >峰值 <b>{{ peak }}</b></span
          ><span
            >时段均值
            <b>{{
              counts ? quantityFormat.format(counts.total / (summary!.current_index + 1)) : '—'
            }}</b></span
          >
        </div>
      </header>
      <div class="chart-well">
        <canvas
          ref="trend"
          :data-current-bucket="summary ? labels[summary.current_index] : undefined"
          aria-label="检测量趋势图"
          @pointermove="hover($event, trendHover, labels.length, trendLeft)"
          @pointerleave="trendHover.index = null"
        />
        <div
          v-if="trendRows.length"
          class="chart-tip"
          :style="{ left: trendHover.x + 'px', top: trendHover.y + 'px' }"
        >
          <b>{{ labels[trendHover.index!] }}</b>
          <div v-for="row in trendRows" :key="row.label" class="tt-row">
            <span>{{ row.label }}</span
            ><strong>{{ row.text }}</strong>
          </div>
        </div>
      </div>
      <footer class="chart-foot">
        <span>{{ periodName }} · {{ focused?.name ?? '全产线' }}</span
        ><span>{{ period === 'today' ? '按小时' : '按自然日' }} · 条</span>
      </footer>
    </article>
    <article class="hud-card is-right">
      <header class="card-head">
        <h2>{{ focused ? '两期检测对比' : '各机检测对比' }}</h2>
        <div class="series-legend">
          <span v-for="series in comparison.series" :key="series.label" :title="series.label">
            <i :class="{ dashed: series.dashed }" :style="{ color: series.color }" />{{
              series.label
            }}</span
          >
        </div>
      </header>
      <div class="chart-well">
        <canvas
          ref="compare"
          aria-label="检测量对比图"
          @pointermove="hover($event, compareHover, comparison.labels.length, compareLeft)"
          @pointerleave="compareHover.index = null"
        />
        <div
          v-if="compareRows.length"
          class="chart-tip"
          :style="{ left: compareHover.x + 'px', top: compareHover.y + 'px' }"
        >
          <b>{{ comparison.labels[compareHover.index!] }}</b>
          <div v-for="row in compareRows" :key="row.label" class="tt-row">
            <span>{{ row.label }}</span
            ><strong>{{ row.text }}</strong>
          </div>
        </div>
      </div>
      <footer class="chart-foot">
        <span class="record-ticker" :title="latest ? formatDate(latest.finish_time) : undefined">
          全线最新入库 ·
          {{
            latest
              ? [
                  latest.machine_name,
                  formatDate(latest.finish_time, 'full'),
                  formatFrequency(latest.final_frequency_hz),
                ].join(' · ')
              : summary
                ? '暂无入库记录'
                : '—'
          }} </span
        ><button
          data-testid="overview-pending-review"
          class="review-link"
          :class="{ 'has-pending': (summary?.today_pending_review_count ?? 0) > 0 }"
          @click="emit('review')"
        >
          今日待复核 {{ summary?.today_pending_review_count ?? '—' }} 条 ›
        </button>
      </footer>
    </article>
  </div>
</template>

<style scoped>
.overview-deck {
  width: 100%;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: clamp(8px, 1vw, 16px);
}
.hud-card {
  min-width: 0;
  height: var(--cards-height, clamp(204px, 23vh, 246px));
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 12px clamp(10px, 1vw, 17px);
  border-radius: 18px;
  color: #f2f8ff;
  background: linear-gradient(158deg, rgba(16, 26, 40, 0.65), rgba(11, 20, 32, 0.53));
  border: 1px solid #ffffff40;
  box-shadow:
    0 12px 30px #08122038,
    inset 0 1px 0 #ffffff26;
  backdrop-filter: blur(14px);
  pointer-events: auto;
  font-variant-numeric: tabular-nums;
}
.card-head,
.output-row,
.output,
.secondary,
.distribution,
.chart-foot,
.series-legend,
.chart-meta {
  display: flex;
  align-items: center;
}
.card-head {
  gap: 8px;
  min-height: 22px;
}
.card-head h2 {
  font-size: clamp(12px, 1vw, 15px);
  color: #fff;
  line-height: 1.25;
  margin: 0;
  white-space: nowrap;
  display: flex;
  gap: 7px;
  align-items: center;
}
.card-head h2:before {
  content: '';
  width: 4px;
  height: 13px;
  border-radius: 3px;
  background: linear-gradient(#9cfaff, #38bcf3);
}
.period-switch {
  display: flex;
  margin-left: auto;
  flex: none;
  background: #14283b55;
  border: 1px solid #e6f6ff33;
  border-radius: 20px;
  padding: 2px;
}
.period-switch button,
.scope-return,
.review-link,
.machine-bars button {
  font: inherit;
  cursor: pointer;
  color: inherit;
  border: 0;
  background: transparent;
}
.period-switch button {
  padding: 2px 7px;
  font-size: 10.5px;
  border-radius: 14px;
  color: #d6e7f3;
  line-height: 15px;
}
.period-switch button[aria-selected='true'] {
  background: #c0f5ff;
  color: #183a50;
  font-weight: 750;
}
.scope-return {
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 10px;
  color: #b2f3fc;
  padding: 0;
}
.scope-return b,
.machine-name,
.series-legend span,
.record-ticker {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.scope-return span {
  white-space: nowrap;
}
.output-row {
  flex: 1;
  justify-content: space-between;
  gap: 6px;
}
.output {
  position: relative;
  gap: 4px;
  align-items: baseline;
  flex-wrap: wrap;
}
.output strong {
  color: #f4fcff;
  font: 750 clamp(26px, 2.35vw, 42px)/1 var(--ov-mono);
  letter-spacing: -0.06em;
}
.output small,
.secondary small {
  color: #daebf6;
  font-size: 10px;
}
.delta-pill {
  color: #99f7cf;
  background: #184f435e;
  border: 1px solid #86ffc84d;
  border-radius: 5px;
  font: 600 9.5px/1.6 var(--ov-mono);
  padding: 0 4px;
  white-space: nowrap;
}
.delta-pill.down {
  color: #ffca9b;
  background: #83532350;
}
.secondary {
  gap: clamp(6px, 1vw, 17px);
  text-align: right;
  flex-shrink: 0;
}
.secondary small:first-child {
  display: block;
}
.secondary strong {
  font: 750 16px/1.4 var(--ov-mono);
  color: #d4f7ff;
}
.secondary [data-metric='previous'] strong {
  color: #9ff3cf;
}
.distribution,
.chart-foot {
  justify-content: space-between;
  font-size: 10px;
  color: #d0e1ee;
  gap: 5px;
}
.share-track,
.bar-track {
  display: flex;
  overflow: hidden;
  border-radius: 10px;
  background: #e2f2ff32;
  height: 5px;
}
.share-track i,
.bar-track i {
  height: 100%;
  display: block;
}
.machine-bars {
  display: grid;
  gap: 1px;
}
.machine-bars button {
  display: grid;
  grid-template-columns: minmax(50px, 1fr) minmax(32px, 1.4fr) auto 43px;
  align-items: center;
  gap: 8px;
  text-align: left;
  padding: 3px 5px;
  border-radius: 7px;
  font-size: 11px;
  line-height: 1.2;
}
.machine-bars button:not(:disabled):hover,
.machine-bars button[aria-pressed='true'] {
  background: #ffffff26;
}
.machine-bars button:disabled {
  cursor: default;
  opacity: 0.72;
}
.machine-name {
  font-weight: 650;
}
.state-dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #65e9b6;
  margin-right: 5px;
  vertical-align: middle;
}
[data-slot-state='fault'] .state-dot {
  background: #ff686b;
}
[data-slot-state='disconnected'] .state-dot {
  background: #efbe7c;
}
[data-slot-state='disabled'] .state-dot,
[data-slot-state='unconfigured'] .state-dot {
  background: #a2b0ba;
}
.bar-track i {
  background: var(--series);
  border-radius: 8px;
}
.share {
  font: 10px var(--ov-mono);
  color: #deecf6;
  text-align: right;
}
.chart-meta,
.series-legend {
  margin-left: auto;
  gap: 9px;
  min-width: 0;
  font-size: 10px;
  color: #d9ebf8;
}
.chart-meta span {
  white-space: nowrap;
}
.chart-meta b {
  color: #bcfaff;
}
.series-legend span {
  min-width: 0;
  max-width: 9em;
}
.series-legend i {
  width: 12px;
  display: inline-block;
  border-bottom: 2px solid;
  vertical-align: middle;
  margin: 0 4px 2px 0;
}
.series-legend .dashed {
  border-bottom-style: dashed;
}
.chart-well {
  position: relative;
  flex: 1;
  min-height: 0;
}
.chart-well canvas {
  width: 100%;
  height: 100%;
  display: block;
}
.chart-tip {
  position: absolute;
  pointer-events: none;
  z-index: 2;
  min-width: 120px;
  max-width: 165px;
  padding: 7px 10px;
  border-radius: 8px;
  background: #122336f2;
  box-shadow: 0 5px 15px #10202d40;
  font-size: 11px;
}
.chart-tip > b {
  color: #9cecf4;
}
.tt-row {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  margin-top: 3px;
}
.chart-foot {
  min-height: 20px;
  border-top: 1px solid #d4efff35;
  padding-top: 4px;
}
.review-link {
  white-space: nowrap;
  font-size: 10px;
  font-weight: 700;
  padding: 2px 5px;
  border-radius: 5px;
}
.review-link.has-pending {
  background: #77501caa;
  color: #ffda96;
}
.record-ticker {
  min-width: 0;
  flex: 1;
}
.overview-deck.is-war-room {
  gap: clamp(12px, 1.25vw, 22px);
}
.overview-deck.is-war-room .hud-card {
  height: var(--cards-height);
  padding: clamp(14px, 1.5vh, 20px) clamp(14px, 1.3vw, 24px);
  gap: 8px;
  border-radius: 20px;
}
.overview-deck.is-war-room .card-head h2 {
  font-size: clamp(15px, 1.15vw, 20px);
}
.overview-deck.is-war-room .card-head h2:before {
  height: 16px;
}
.overview-deck.is-war-room .period-switch button {
  padding: 3px 10px;
  font-size: 12.5px;
  line-height: 18px;
}
.overview-deck.is-war-room .scope-return {
  font-size: 12px;
}
.overview-deck.is-war-room .output strong {
  font-size: clamp(34px, 2.9vw, 54px);
}
.overview-deck.is-war-room .output small,
.overview-deck.is-war-room .secondary small {
  font-size: 12px;
}
.overview-deck.is-war-room .delta-pill {
  font-size: 11.5px;
  padding: 1px 6px;
}
.overview-deck.is-war-room .secondary strong {
  font-size: clamp(19px, 1.45vw, 26px);
}
.overview-deck.is-war-room .distribution,
.overview-deck.is-war-room .chart-foot,
.overview-deck.is-war-room .chart-meta,
.overview-deck.is-war-room .series-legend {
  font-size: 12px;
}
.overview-deck.is-war-room .machine-bars {
  gap: 3px;
}
.overview-deck.is-war-room .machine-bars button {
  font-size: clamp(12.5px, 0.95vw, 15px);
  padding: 4px 6px;
  grid-template-columns: minmax(64px, 1fr) minmax(42px, 1.5fr) auto 54px;
}
.overview-deck.is-war-room .share {
  font-size: 12px;
}
.overview-deck.is-war-room .share-track,
.overview-deck.is-war-room .bar-track {
  height: 6px;
}
.overview-deck.is-war-room .review-link {
  font-size: 12px;
  padding: 2px 9px;
}
@media (max-width: 1250px) {
  .overview-deck:not(.is-war-room) .hud-card {
    padding: 9px;
    height: 198px;
  }
  .overview-deck:not(.is-war-room) .output {
    max-width: 112px;
  }
  .overview-deck:not(.is-war-room) .card-head {
    gap: 4px;
  }
  .overview-deck:not(.is-war-room) .scope-return {
    flex-direction: column;
    gap: 0;
  }
  .overview-deck:not(.is-war-room) .chart-meta {
    gap: 4px;
    font-size: 9px;
  }
  .overview-deck:not(.is-war-room) .period-switch button {
    padding: 1px 4px;
  }
  .overview-deck:not(.is-war-room) .series-legend {
    gap: 4px;
  }
}
@media (max-width: 850px) {
  .overview-deck {
    grid-template-columns: 1fr 1fr;
  }
  .is-right {
    grid-column: span 2;
    height: 140px;
  }
  .hud-card {
    border-radius: 12px;
  }
}
</style>
