<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  createDialAnimState,
  createSpectrumAnimState,
  createTrendAnimState,
  drawOpticalSpectrumChart,
  drawOpticalTrendChart,
  drawOpticalYieldDial,
} from '../lib/overviewCharts'
import type { OverviewPeriod, OverviewScope, OverviewSummary } from '../lib/overviewDemo'

export interface UpperDeckPulseEvent {
  seq: number
  isFail: boolean
  hitBinIndex: number | null
}

const props = defineProps<{
  summary: OverviewSummary
  period: OverviewPeriod
  selectedMachineId: OverviewScope
  machineLiveHz: Record<number, number>
  latestFailText: string
  pulseEvent: UpperDeckPulseEvent | null
  paused: boolean
}>()

const emit = defineEmits<{
  selectMachine: [machineId: number | null]
  hoverMachine: [machineId: number | null]
}>()

const numberFormatter = new Intl.NumberFormat('zh-CN')
const digitsList = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]

// 三个 Canvas 容器与元素引用。
const dialCanvasRef = ref<HTMLCanvasElement | null>(null)
const trendWrapRef = ref<HTMLDivElement | null>(null)
const trendCanvasRef = ref<HTMLCanvasElement | null>(null)
const freqWrapRef = ref<HTMLDivElement | null>(null)
const freqCanvasRef = ref<HTMLCanvasElement | null>(null)

// 锁频脉冲扫光状态（分别控制左、中、右区 1px 光学细丝扫光）。
const kpiPulseClass = ref<'' | 'pulse-pass' | 'pulse-fail'>('')
const trendPulseClass = ref<'' | 'pulse-pass' | 'pulse-fail'>('')
const freqPulseClass = ref<'' | 'pulse-pass' | 'pulse-fail'>('')
let pulseTimer: ReturnType<typeof setTimeout> | undefined

// 悬停提示框状态。
const trendTip = ref<{
  visible: boolean
  left: number
  label: string
  cycleText: string
  passedText: string
  failedText: string
}>({
  visible: false,
  left: 0,
  label: '',
  cycleText: '',
  passedText: '',
  failedText: '',
})

const freqTip = ref<{
  visible: boolean
  left: number
  label: string
  tag: string
  isPass: boolean
  countText: string
}>({
  visible: false,
  left: 0,
  label: '',
  tag: '',
  isPass: true,
  countText: '',
})

// 三个光学仪表盘的平滑动画状态。
const dialState = createDialAnimState(props.summary.passRate)
const trendState = createTrendAnimState()
const spectrumState = createSpectrumAnimState()

// 将整数格式化为滚轮数字槽位列表（数字位走滚筒，逗号走分隔符）。
function buildOdometerTokens(value: number) {
  const formatted = numberFormatter.format(value)
  let digitOrder = 0
  return formatted.split('').map((char, index) => {
    if (char === ',') {
      return { key: `sep-${index}`, isSep: true, digit: 0, delayMs: 0 }
    }
    const order = digitOrder++
    return { key: `dig-${index}`, isSep: false, digit: Number(char) || 0, delayMs: order * 22 }
  })
}

const cycleTokens = computed(() => buildOdometerTokens(props.summary.cycleCount))
const passedTokens = computed(() => buildOdometerTokens(props.summary.passedBeltCount))
const failedTokens = computed(() => buildOdometerTokens(props.summary.failedBeltCount))

const formattedCycles = computed(() => numberFormatter.format(props.summary.cycleCount))
const formattedPassed = computed(() => numberFormatter.format(props.summary.passedBeltCount))
const formattedFailed = computed(() => numberFormatter.format(props.summary.failedBeltCount))
const formattedPassRate = computed(() =>
  props.summary.passRate === null ? '—' : `${props.summary.passRate.toFixed(1)}%`,
)
const formattedFailRate = computed(() =>
  props.summary.passRate === null
    ? '—'
    : `${Math.max(0, 100 - props.summary.passRate).toFixed(1)}%`,
)

const scopeBadgeLabel = computed(() => {
  if (props.selectedMachineId === null) return '全产线'
  const selectedSlot = props.summary.machines.find(
    (item) => item.slotIndex === props.selectedMachineId,
  )
  return selectedSlot ? selectedSlot.name : `${props.selectedMachineId}号工位`
})

const periodTrendTitle = computed(() => {
  const titleMap: Record<OverviewPeriod, string> = {
    today: '今日检测量趋势',
    week: '本周检测量趋势',
    month: '本月检测量趋势',
  }
  return titleMap[props.period]
})

const kpiDeltaValue = computed(() => {
  if (props.summary.passRate === null) return null
  if (props.selectedMachineId === 3) return -1.8
  if (props.period === 'week') return 0.9
  if (props.period === 'month') return 1.6
  return 1.4
})

const kpiDeltaLabel = computed(() => {
  if (kpiDeltaValue.value === null) return '暂无环比'
  return `较上期 ${kpiDeltaValue.value >= 0 ? '+' : ''}${kpiDeltaValue.value.toFixed(1)}%`
})

// 计算趋势区峰值、均值、当前时段和开启机台节拍。
const trendStats = computed(() => {
  let peakLabel = ''
  let peakCount = -1
  let validSum = 0
  let validBuckets = 0

  for (const bucket of props.summary.trend) {
    if (bucket.cycleCount === null) continue
    validSum += bucket.cycleCount
    validBuckets += 1
    if (bucket.cycleCount > peakCount) {
      peakCount = bucket.cycleCount
      peakLabel = bucket.label
    }
  }

  const avgVal = validBuckets > 0 ? Math.round(validSum / validBuckets) : 0
  const unitSuffix = props.period === 'today' ? '/时' : '/日'
  const nowBucket = props.summary.trend[props.summary.latestBucketIndex]
  const activeMachines =
    props.selectedMachineId === null
      ? props.summary.machines.filter((item) => item.slotState === 'running').length
      : props.summary.machines.some(
            (item) => item.slotIndex === props.selectedMachineId && item.slotState === 'running',
          )
        ? 1
        : 0

  return {
    peakText: peakCount >= 0 ? `${peakLabel} · ${numberFormatter.format(peakCount)}` : '—',
    avgText: `${numberFormatter.format(avgVal)}${unitSuffix}`,
    nowText:
      nowBucket && nowBucket.cycleCount !== null
        ? `${nowBucket.label} · ${numberFormatter.format(nowBucket.cycleCount)}`
        : '—',
    cadenceText: `${activeMachines > 0 ? activeMachines * 7 + 1 : 0}/分`,
  }
})

// 计算三工位良率光轨展示模型（区分运行、未连接、已停用与未配置空工位）。
const machineTrackRows = computed(() => {
  const validRates = props.summary.machines
    .filter((item) => item.configured)
    .map((item) => item.passRate)
    .filter((rate): rate is number => rate !== null)
  const minRate = validRates.length > 0 ? Math.min(...validRates) : 100

  return props.summary.machines.map((machine) => {
    const isUnconfigured = machine.slotState === 'unconfigured'
    const isDisabled = machine.slotState === 'disabled'
    const isDisconnected = machine.slotState === 'disconnected'
    const rate = machine.passRate
    const isWarn =
      machine.slotState === 'running' && rate !== null && rate <= minRate + 1.5 && rate < 85
    const isSelected = props.selectedMachineId === machine.slotIndex
    const isDimmed = props.selectedMachineId !== null && !isSelected
    const liveHz = props.machineLiveHz[machine.slotIndex] ?? machine.baseHz
    return {
      slotIndex: machine.slotIndex,
      name: isUnconfigured ? `${machine.slotCode} 未配置` : machine.name,
      isUnconfigured,
      isDisabled,
      isDisconnected,
      isWarn,
      isSelected,
      isDimmed,
      widthPct: isUnconfigured || rate === null ? 0 : Math.max(12, Math.min(100, rate)),
      rateText: isUnconfigured || rate === null ? '—' : `${rate.toFixed(1)}%`,
      hzText: isUnconfigured
        ? '待接入'
        : isDisabled
          ? '已停用'
          : isDisconnected
            ? '未连接'
            : `${liveHz.toFixed(1)}Hz`,
    }
  })
})

const freqStats = computed(() => {
  const dist = props.summary.frequencyDistribution
  const failTotal = Math.max(1, dist.lowCount + dist.highCount)
  return {
    meanText: dist.meanHz === null ? '—' : `${dist.meanHz.toFixed(1)} Hz`,
    lowText: numberFormatter.format(dist.lowCount),
    highText: numberFormatter.format(dist.highCount),
    lowPct: Math.round((dist.lowCount / failTotal) * 100),
    highPct: Math.round((dist.highCount / failTotal) * 100),
  }
})

// 同步统计汇总数据到三个 Canvas 动画状态。
function syncChartTargets(summary: OverviewSummary, withImpulse: boolean) {
  dialState.target = summary.passRate
  if (withImpulse && summary.passRate !== null) {
    const diff = summary.passRate - dialState.value
    dialState.velocity += (diff >= 0 ? 1 : -1) * Math.max(14, Math.min(32, Math.abs(diff) * 2))
    dialState.surge = 0.9
  }

  const nextTotal = summary.trend.map((bucket) =>
    bucket.cycleCount === null ? null : (bucket.passedCount ?? 0) + (bucket.failedCount ?? 0),
  )
  const nextFail = summary.trend.map((bucket) => bucket.failedCount)

  if (trendState.currTotal.length !== nextTotal.length) {
    trendState.prevTotal = nextTotal.map((val) => (val === null ? null : 0))
    trendState.prevFail = nextFail.map((val) => (val === null ? null : 0))
    trendState.progress = 0
  } else if (withImpulse) {
    trendState.prevTotal = trendState.currTotal.slice()
    trendState.prevFail = trendState.currFail.slice()
    trendState.progress = 0
  } else {
    trendState.prevTotal = nextTotal.slice()
    trendState.prevFail = nextFail.slice()
    trendState.progress = 1
  }
  trendState.currTotal = nextTotal
  trendState.currFail = nextFail

  spectrumState.meanHz = summary.frequencyDistribution.meanHz
  if (withImpulse) {
    spectrumState.prevBins = spectrumState.currBins.slice()
    spectrumState.progress = 0
  } else {
    spectrumState.prevBins = summary.frequencyDistribution.counts.slice()
    spectrumState.progress = 1
  }
  spectrumState.currBins = summary.frequencyDistribution.counts.slice()
}

syncChartTargets(props.summary, true)

watch(
  () => [props.period, props.selectedMachineId] as const,
  () => {
    syncChartTargets(props.summary, true)
  },
)

watch(
  () => props.summary,
  (nextSummary) => {
    syncChartTargets(nextSummary, false)
  },
)

// 响应下方 3D 机台锁频脉冲，驱动细丝扫光与频谱峰值跳跃。
watch(
  () => props.pulseEvent?.seq,
  () => {
    const evt = props.pulseEvent
    if (!evt) return
    const pulseCls = evt.isFail ? 'pulse-fail' : 'pulse-pass'
    dialState.surge = 0.95
    if (evt.hitBinIndex !== null) {
      spectrumState.surgeBin = evt.hitBinIndex
      spectrumState.surgeAmount = 1.0
    }

    kpiPulseClass.value = ''
    trendPulseClass.value = ''
    freqPulseClass.value = ''
    requestAnimationFrame(() => {
      kpiPulseClass.value = pulseCls
      if (evt.isFail) freqPulseClass.value = pulseCls
      else trendPulseClass.value = pulseCls
    })

    if (pulseTimer) clearTimeout(pulseTimer)
    pulseTimer = setTimeout(() => {
      kpiPulseClass.value = ''
      trendPulseClass.value = ''
      freqPulseClass.value = ''
    }, 660)
  },
)

// 中区趋势图指针悬停命中与提示框定位。
function handleTrendPointerMove(event: PointerEvent) {
  const canvas = trendCanvasRef.value
  const wrap = trendWrapRef.value
  if (!canvas || !wrap) return
  const rect = canvas.getBoundingClientRect()
  const localX = event.clientX - rect.left
  trendState.hoverX = localX
  const hit = trendState.regions.find((region) => localX >= region.left && localX <= region.right)
  if (!hit || hit.bucket.cycleCount === null) {
    trendState.hoverIndex = null
    trendTip.value.visible = false
    return
  }
  trendState.hoverIndex = hit.index
  const tipLeft = hit.centerX + 10 + 126 > wrap.clientWidth ? hit.centerX - 132 : hit.centerX + 10
  trendTip.value = {
    visible: true,
    left: Math.max(4, tipLeft),
    label: hit.bucket.label,
    cycleText: numberFormatter.format(hit.bucket.cycleCount),
    passedText: numberFormatter.format(hit.bucket.passedCount ?? 0),
    failedText: numberFormatter.format(hit.bucket.failedCount ?? 0),
  }
}

function handleTrendPointerLeave() {
  trendState.hoverX = null
  trendState.hoverIndex = null
  trendTip.value.visible = false
}

// 右区频谱图指针悬停命中与提示框定位。
function handleFreqPointerMove(event: PointerEvent) {
  const canvas = freqCanvasRef.value
  const wrap = freqWrapRef.value
  if (!canvas || !wrap) return
  const rect = canvas.getBoundingClientRect()
  const localX = event.clientX - rect.left
  const hit = spectrumState.regions.find(
    (region) => localX >= region.left && localX <= region.right,
  )
  if (!hit) {
    spectrumState.hoverIndex = null
    freqTip.value.visible = false
    return
  }
  spectrumState.hoverIndex = hit.index
  const tag =
    hit.bin.side === 'pass' ? '达标频段' : hit.bin.side === 'low' ? '频率偏低' : '频率偏高'
  const tipLeft = hit.centerX + 10 + 126 > wrap.clientWidth ? hit.centerX - 132 : hit.centerX + 10
  freqTip.value = {
    visible: true,
    left: Math.max(4, tipLeft),
    label: hit.bin.label,
    tag,
    isPass: hit.bin.isPass,
    countText: numberFormatter.format(hit.count),
  }
}

function handleFreqPointerLeave() {
  spectrumState.hoverIndex = null
  freqTip.value.visible = false
}

function handleMachineBarClick(machineId: number) {
  emit('selectMachine', props.selectedMachineId === machineId ? null : machineId)
}

// 驱动 2D 光学 Canvas 60fps 渲染循环，并在页面失活或隐藏时暂停。
let rafId = 0
let lastMs = performance.now()

function drawFrame(nowMs: number) {
  if (props.paused || document.hidden) {
    rafId = 0
    return
  }
  const deltaSec = Math.min(0.05, Math.max(0.001, (nowMs - lastMs) / 1000))
  lastMs = nowMs
  const elapsedSec = nowMs / 1000

  if (dialCanvasRef.value)
    drawOpticalYieldDial(dialCanvasRef.value, dialState, elapsedSec, deltaSec)
  if (trendCanvasRef.value) {
    drawOpticalTrendChart(trendCanvasRef.value, trendState, props.summary, elapsedSec, deltaSec)
  }
  if (freqCanvasRef.value) {
    drawOpticalSpectrumChart(
      freqCanvasRef.value,
      spectrumState,
      props.summary,
      elapsedSec,
      deltaSec,
    )
  }

  rafId = requestAnimationFrame(drawFrame)
}

function startLoop() {
  if (props.paused || document.hidden || rafId) return
  lastMs = performance.now()
  rafId = requestAnimationFrame(drawFrame)
}

function stopLoop() {
  if (!rafId) return
  cancelAnimationFrame(rafId)
  rafId = 0
}

const handleVisibilityChange = () => {
  if (document.hidden) stopLoop()
  else startLoop()
}

watch(
  () => props.paused,
  (isPaused) => {
    if (isPaused) stopLoop()
    else startLoop()
  },
)

onMounted(() => {
  document.addEventListener('visibilitychange', handleVisibilityChange)
  startLoop()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  stopLoop()
  if (pulseTimer) clearTimeout(pulseTimer)
})
</script>

<template>
  <div class="overview-deck">
    <!-- 左区：精密光学良率主仪 + 无边框大号滚轮指标 + 三机纤细悬浮光轨。 -->
    <article class="deck-panel is-left" :class="kpiPulseClass">
      <div class="panel-head">
        <span class="panel-title"><i aria-hidden="true" />产线良率总览</span>
        <div class="panel-meta">
          <span
            class="delta-pill"
            :class="{
              'is-warn': kpiDeltaValue !== null && kpiDeltaValue < 0,
              'is-muted': kpiDeltaValue === null,
            }"
            >{{ kpiDeltaLabel }}</span
          >
          <span class="meta-pill">{{ scopeBadgeLabel }}</span>
        </div>
      </div>
      <div class="zone-rule" aria-hidden="true" />

      <div class="kpi-body">
        <div class="mini-dial-box" data-metric="rate">
          <canvas ref="dialCanvasRef" class="hud-canvas" aria-label="综合合格率表盘" />
          <span class="sr-only metric-value">{{ formattedPassRate }}</span>
        </div>

        <div class="kpi-right">
          <div class="odo-grid">
            <div class="odo-tile" data-metric="cycles">
              <span class="odo-accent-bar" aria-hidden="true" />
              <div class="odo-head">
                <span class="odo-label">检测总数</span>
                <span class="odo-pct">100%</span>
              </div>
              <div class="odometer">
                <span class="sr-only metric-value">{{ formattedCycles }}</span>
                <template v-for="token in cycleTokens" :key="token.key">
                  <span v-if="token.isSep" class="odo-sep" aria-hidden="true">,</span>
                  <span v-else class="odo-slot" aria-hidden="true">
                    <span
                      class="odo-drum"
                      :style="{
                        transform: `translateY(${-token.digit * 10}%)`,
                        transitionDelay: `${token.delayMs}ms`,
                      }"
                    >
                      <span v-for="digit in digitsList" :key="digit">{{ digit }}</span>
                    </span>
                  </span>
                </template>
              </div>
            </div>

            <div class="odo-tile" data-metric="passed">
              <span class="odo-accent-bar is-pass" aria-hidden="true" />
              <div class="odo-head">
                <span class="odo-label">频率合格</span>
                <span class="odo-pct is-pass">{{ formattedPassRate }}</span>
              </div>
              <div class="odometer is-pass">
                <span class="sr-only metric-value">{{ formattedPassed }}</span>
                <template v-for="token in passedTokens" :key="token.key">
                  <span v-if="token.isSep" class="odo-sep" aria-hidden="true">,</span>
                  <span v-else class="odo-slot" aria-hidden="true">
                    <span
                      class="odo-drum"
                      :style="{
                        transform: `translateY(${-token.digit * 10}%)`,
                        transitionDelay: `${token.delayMs}ms`,
                      }"
                    >
                      <span v-for="digit in digitsList" :key="digit">{{ digit }}</span>
                    </span>
                  </span>
                </template>
              </div>
            </div>

            <div class="odo-tile" data-metric="failed">
              <span class="odo-accent-bar is-fail" aria-hidden="true" />
              <div class="odo-head">
                <span class="odo-label">不合格</span>
                <span class="odo-pct is-fail">{{ formattedFailRate }}</span>
              </div>
              <div class="odometer is-fail">
                <span class="sr-only metric-value">{{ formattedFailed }}</span>
                <template v-for="token in failedTokens" :key="token.key">
                  <span v-if="token.isSep" class="odo-sep" aria-hidden="true">,</span>
                  <span v-else class="odo-slot" aria-hidden="true">
                    <span
                      class="odo-drum"
                      :style="{
                        transform: `translateY(${-token.digit * 10}%)`,
                        transitionDelay: `${token.delayMs}ms`,
                      }"
                    >
                      <span v-for="digit in digitsList" :key="digit">{{ digit }}</span>
                    </span>
                  </span>
                </template>
              </div>
            </div>
          </div>

          <div class="machine-bars">
            <button
              v-for="row in machineTrackRows"
              :key="row.slotIndex"
              type="button"
              class="m-bar-btn"
              :class="{
                'is-warn': row.isWarn,
                'is-disconnected': row.isDisconnected,
                'is-standby': row.isDisabled,
                'is-unconfigured': row.isUnconfigured,
                active: row.isSelected,
                'is-dimmed': row.isDimmed,
              }"
              :data-machine-bar="row.slotIndex"
              @click="handleMachineBarClick(row.slotIndex)"
              @pointerenter="emit('hoverMachine', row.slotIndex)"
              @pointerleave="emit('hoverMachine', null)"
            >
              <span class="m-bar-name" :title="row.name"
                ><i class="m-bar-dot" aria-hidden="true" /><span class="m-bar-label">{{
                  row.name
                }}</span></span
              >
              <span class="m-bar-track">
                <span
                  v-if="!row.isUnconfigured"
                  class="m-bar-fill"
                  :style="{ width: `${row.widthPct.toFixed(1)}%` }"
                />
              </span>
              <span class="m-bar-rate">{{ row.rateText }}</span>
              <span class="m-bar-hz">{{ row.hzText }}</span>
            </button>
          </div>
        </div>
      </div>
    </article>

    <!-- 中区：光学玻璃棱柱 + 流动光子趋势光带 + 示波器十字准星。 -->
    <article class="deck-panel is-center" :class="trendPulseClass">
      <div class="panel-head">
        <span class="panel-title">
          <i class="is-cyan" aria-hidden="true" />
          <span>{{ periodTrendTitle }}</span>
        </span>
        <div class="panel-meta">
          <span class="meta-inline"
            >峰值 <strong>{{ trendStats.peakText }}</strong></span
          >
          <span class="meta-inline"
            >节拍 <strong>{{ trendStats.cadenceText }}</strong></span
          >
        </div>
      </div>
      <div class="zone-rule" aria-hidden="true" />

      <div ref="trendWrapRef" class="chart-well">
        <canvas
          ref="trendCanvasRef"
          class="hud-canvas"
          aria-label="检测量趋势图"
          @pointermove="handleTrendPointerMove"
          @pointerleave="handleTrendPointerLeave"
        />
        <div
          class="chart-tip"
          :class="{ visible: trendTip.visible }"
          :style="{ left: `${trendTip.left}px` }"
        >
          <div class="tt-time">{{ trendTip.label }}</div>
          <div class="tt-row">
            <span>检测</span><strong>{{ trendTip.cycleText }}</strong>
          </div>
          <div class="tt-row">
            <span class="tt-pass">合格</span><strong>{{ trendTip.passedText }}</strong>
          </div>
          <div class="tt-row">
            <span class="tt-fail">不合格</span><strong>{{ trendTip.failedText }}</strong>
          </div>
        </div>
      </div>

      <div class="trend-foot">
        <div class="trend-chips">
          <span
            >时段均值<strong>{{ trendStats.avgText }}</strong></span
          >
          <span
            >当前时段<strong>{{ trendStats.nowText }}</strong></span
          >
        </div>
        <div class="trend-legend">
          <span><i class="legend-bar" aria-hidden="true" />检测量</span>
          <span><i class="legend-line" aria-hidden="true" />趋势光带</span>
          <span><i class="legend-dot" aria-hidden="true" />不合格</span>
        </div>
      </div>
    </article>

    <!-- 右区：精密光学频谱分析仪 + Peak Hold 光珠 + 阻尼均值准线。 -->
    <article class="deck-panel is-right" :class="freqPulseClass">
      <div class="panel-head">
        <span class="panel-title">
          <i class="is-amber" aria-hidden="true" />
          <span>频率分布与不合格</span>
        </span>
        <div class="panel-meta">
          <span class="meta-inline"
            >均值 <strong>{{ freqStats.meanText }}</strong></span
          >
          <span class="meta-inline">达标 <strong>64–70</strong></span>
        </div>
      </div>
      <div class="zone-rule" aria-hidden="true" />

      <div ref="freqWrapRef" class="chart-well">
        <canvas
          ref="freqCanvasRef"
          class="hud-canvas"
          aria-label="频率分布与不合格频谱图"
          @pointermove="handleFreqPointerMove"
          @pointerleave="handleFreqPointerLeave"
        />
        <div
          class="chart-tip"
          :class="{ visible: freqTip.visible }"
          :style="{ left: `${freqTip.left}px` }"
        >
          <div class="tt-time">{{ freqTip.label }}</div>
          <div class="tt-row">
            <span :class="freqTip.isPass ? 'tt-pass' : 'tt-fail'">{{ freqTip.tag }}</span>
            <strong>{{ freqTip.countText }}</strong>
          </div>
        </div>
      </div>

      <div class="freq-foot">
        <div class="freq-split-box">
          <span
            >偏低<strong>{{ freqStats.lowText }}</strong></span
          >
          <span class="split-bar" aria-hidden="true">
            <span class="split-low" :style="{ width: `${freqStats.lowPct}%` }" />
            <span class="split-high" :style="{ width: `${freqStats.highPct}%` }" />
          </span>
          <span
            >偏高<strong>{{ freqStats.highText }}</strong></span
          >
        </div>
        <span class="freq-alert-ticker"><i aria-hidden="true" />{{ latestFailText }}</span>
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

.delta-pill.is-warn {
  color: var(--ov-amber-ink);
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

.deck-panel.pulse-pass .zone-rule::after {
  --rule-pulse: #18d496;
  animation: zoneRuleSweep 620ms var(--ov-ease-expo) forwards;
}

.deck-panel.pulse-fail .zone-rule::after {
  --rule-pulse: #f4a13c;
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

.odo-accent-bar.is-pass {
  background: var(--ov-emerald);
}

.odo-accent-bar.is-fail {
  background: var(--ov-amber);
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

.odo-pct.is-pass {
  color: var(--ov-emerald-ink);
}

.odo-pct.is-fail {
  color: var(--ov-amber-ink);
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

.odometer.is-pass {
  color: var(--ov-emerald-ink);
}

.odometer.is-fail {
  color: var(--ov-amber-ink);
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

.m-bar-btn.is-warn .m-bar-dot {
  background: var(--ov-amber);
}

.m-bar-btn.is-disconnected .m-bar-dot {
  background: var(--ov-amber);
  box-shadow: 0 0 6px rgba(244, 161, 60, 0.72);
}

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
  background: linear-gradient(90deg, var(--ov-accent), var(--ov-emerald));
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
  background: var(--ov-emerald);
  box-shadow: 0 0 6px rgba(48, 224, 164, 0.85);
}

.m-bar-btn.is-warn .m-bar-fill {
  background: linear-gradient(90deg, #e89b2d, var(--ov-amber));
}

.m-bar-btn.is-warn .m-bar-fill::after {
  background: var(--ov-amber);
  box-shadow: 0 0 6px rgba(244, 161, 60, 0.88);
}

.m-bar-btn.is-disconnected .m-bar-fill,
.m-bar-btn.is-standby .m-bar-fill {
  background: #5b708b;
}

.m-bar-btn.is-disconnected .m-bar-fill::after,
.m-bar-btn.is-standby .m-bar-fill::after {
  background: #7c93b2;
  box-shadow: none;
}

.m-bar-rate {
  font-family: var(--ov-font-mono);
  font-size: 12.5px;
  font-weight: 700;
  color: var(--ov-ink-1);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.m-bar-btn.is-warn .m-bar-rate {
  color: var(--ov-amber-ink);
}

.m-bar-hz {
  font-family: var(--ov-font-mono);
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ov-ink-3);
  text-align: right;
  font-variant-numeric: tabular-nums;
}

.m-bar-btn.is-disconnected .m-bar-hz {
  color: var(--ov-amber-ink);
  font-weight: 700;
}

.m-bar-btn.is-standby .m-bar-hz {
  color: var(--ov-danger-ink);
  font-weight: 700;
}

.chart-well {
  position: relative;
  flex: 1;
  min-height: 0;
}

.trend-foot,
.freq-foot {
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

.legend-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ov-amber);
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

.tt-pass {
  color: #64f4c4;
}

.tt-fail {
  color: #ffc470;
}

.freq-split-box {
  display: flex;
  align-items: center;
  gap: 7px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.freq-split-box strong {
  font-family: var(--ov-font-mono);
  font-weight: 700;
  color: var(--ov-amber-ink);
  margin-left: 2px;
}

.split-bar {
  display: flex;
  width: 50px;
  height: 4px;
  border-radius: 99px;
  overflow: hidden;
  background: rgba(132, 204, 255, 0.14);
  gap: 2px;
}

.split-low {
  background: #e88e20;
  height: 100%;
  transition: width 400ms var(--ov-ease-expo);
}

.split-high {
  background: #f4ba54;
  height: 100%;
  transition: width 400ms var(--ov-ease-expo);
}

.freq-alert-ticker {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  color: var(--ov-amber-ink);
  font-family: var(--ov-font-mono);
  font-size: 11.5px;
  font-weight: 650;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.freq-alert-ticker i {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--ov-amber);
  box-shadow: 0 0 6px rgba(244, 161, 60, 0.82);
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
  .m-bar-hz {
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
</style>
