<script setup lang="ts">
import { computed, ref, useId, watch } from 'vue'

const props = defineProps<{
  title: string
  kind: 'line' | 'bar'
  labels: string[]
  series: { name: string; color: string; values: number[] }[]
}>()
const chartId = useId()
const activePosition = ref<number | null>(null)
const chart = computed(() => drawOverviewChart())
const activeLabel = computed(() =>
  activePosition.value === null ? '' : props.labels[activePosition.value],
)

// 数据切换后清除旧时间点的提示。
watch(
  () => [props.labels, props.series],
  () => {
    activePosition.value = null
  },
)

/**
 * 计算坐标轴、折线路径和柱状图位置。
 * Args: 无；读取当前图表的 labels、series 和 kind。
 * Returns:
 *   {
 *     width: 760, // 图表坐标宽度
 *     height: 180, // 图表坐标高度
 *     baseline: 146, // 零值基线
 *     plotWidth: 696, // 绘图区宽度
 *     ticks: [{ // 纵轴刻度
 *       value: 200, // 刻度数量
 *       vertical: 18, // 刻度纵坐标
 *     }],
 *     positions: [{ // 横轴位置
 *       label: '00:00', // 时间或机器名称
 *       horizontal: 46, // 横坐标
 *     }],
 *     series: [{ // 绘制序列
 *       name: '周期数', // 序列名称
 *       color: '#3278f6', // 序列颜色
 *       points: [{ // 数据点位置
 *         horizontal: 46, // 横坐标
 *         vertical: 130, // 纵坐标
 *         value: 20, // 数量
 *       }],
 *       path: 'M 46 130 L 76 120', // 折线路径
 *       area: 'M 46 130 L 76 120 L 76 146 L 46 146 Z', // 填充路径
 *     }],
 *     barWidth: 36, // 柱体宽度
 *     labelStep: 2, // 横轴标签间隔
 *   }
 */
function drawOverviewChart() {
  // 设置绘图区尺寸。
  const width = props.kind === 'line' ? 760 : 400
  const height = 180
  const baseline = 146
  const plotWidth = width - 64

  // 计算可容纳最大数量的整数刻度。
  const maximumValue = Math.max(1, ...props.series.flatMap((series) => series.values))
  const rawStep = maximumValue / 4
  const magnitude = 10 ** Math.floor(Math.log10(rawStep))
  const normalizedStep = rawStep / magnitude
  const roundedStep = [1, 1.25, 1.5, 2, 2.5, 3, 5, 10].find((step) => step >= normalizedStep)!
  const step = Math.max(1, Math.ceil(roundedStep * magnitude))
  const maximumTick = step * 4

  // 计算横轴数据点位置。
  const positions = props.labels.map((label, position) => ({
    label,
    horizontal:
      props.kind === 'bar'
        ? 46 + ((position + 0.5) * plotWidth) / props.labels.length
        : 46 + (position * plotWidth) / Math.max(1, props.labels.length - 1),
  }))
  // 计算纵轴网格位置。
  const ticks = Array.from({ length: 5 }, (_tickValue, tickIndex) => ({
    value: tickIndex * step,
    vertical: baseline - (tickIndex * 128) / 4,
  }))

  // 将各序列数量转换为绘制坐标。
  const series = props.series.map((series) => {
    const points = series.values.map((value, position) => ({
      horizontal: positions[position].horizontal,
      vertical: baseline - (value / maximumTick) * 128,
      value,
    }))
    // 生成折线路径。
    const path = points
      .map(
        (point, position) => `${position === 0 ? 'M' : 'L'} ${point.horizontal} ${point.vertical}`,
      )
      .join(' ')
    // 将折线闭合为填充区域。
    const area = `${path} L ${points.at(-1)?.horizontal ?? 46} ${baseline} L ${points[0]?.horizontal ?? 46} ${baseline} Z`
    return { name: series.name, color: series.color, points, path, area }
  })

  // 返回绘制坐标和横轴标签密度。
  return {
    width,
    height,
    baseline,
    plotWidth,
    ticks,
    positions,
    series,
    barWidth: Math.min(40, (plotWidth / props.labels.length) * 0.58),
    labelStep: Math.max(1, Math.ceil(props.labels.length / (props.kind === 'line' ? 12 : 7))),
  }
}
</script>

<template>
  <div class="overview-chart" @mouseleave="activePosition = null">
    <svg
      :viewBox="`0 0 ${chart.width} ${chart.height}`"
      :class="`chart-${kind}`"
      role="group"
      :aria-label="title"
    >
      <title>{{ title }}</title>
      <defs>
        <linearGradient
          v-for="(series, seriesIndex) in chart.series"
          :id="`${chartId}-${seriesIndex}`"
          :key="series.name"
          x1="0"
          y1="0"
          x2="0"
          y2="1"
        >
          <stop
            offset="0%"
            :stop-color="series.color"
            :stop-opacity="kind === 'line' ? 0.23 : 0.85"
          />
          <stop
            offset="100%"
            :stop-color="series.color"
            :stop-opacity="kind === 'line' ? 0.02 : 1"
          />
        </linearGradient>
      </defs>

      <!-- 绘制数量刻度和横向网格。 -->
      <g v-for="tick in chart.ticks" :key="tick.value" class="chart-grid">
        <line x1="46" :x2="chart.width - 18" :y1="tick.vertical" :y2="tick.vertical" />
        <text x="32" :y="tick.vertical + 4" text-anchor="end">
          {{ tick.value.toLocaleString('en-US') }}
        </text>
      </g>

      <!-- 折线同时显示数据点与半透明面积。 -->
      <template v-if="kind === 'line'">
        <line
          v-for="(position, positionIndex) in chart.positions"
          :key="position.label"
          v-show="positionIndex % chart.labelStep === 0"
          :x1="position.horizontal"
          :x2="position.horizontal"
          y1="18"
          :y2="chart.baseline"
          class="chart-vertical-grid"
        />
        <g v-for="(series, seriesIndex) in chart.series" :key="series.name">
          <path
            v-if="seriesIndex === 0"
            :d="series.area"
            :fill="`url(#${chartId}-${seriesIndex})`"
          />
          <path
            :d="series.path"
            fill="none"
            :stroke="series.color"
            stroke-width="2"
            stroke-linejoin="round"
          />
          <circle
            v-for="(point, pointIndex) in series.points"
            :key="pointIndex"
            :cx="point.horizontal"
            :cy="point.vertical"
            :r="activePosition === pointIndex ? 4.5 : 3"
            :fill="series.color"
          />
        </g>
      </template>

      <!-- 柱状图显示数量标签与渐变柱体。 -->
      <g v-else v-for="(point, pointIndex) in chart.series[0]?.points" :key="pointIndex">
        <rect
          :x="point.horizontal - chart.barWidth / 2"
          :y="point.vertical"
          :width="chart.barWidth"
          :height="chart.baseline - point.vertical"
          rx="3"
          :fill="`url(#${chartId}-0)`"
        />
        <text
          :x="point.horizontal"
          :y="point.vertical - 8"
          text-anchor="middle"
          class="chart-value"
        >
          {{ point.value.toLocaleString('en-US') }}
        </text>
      </g>

      <!-- 各时间点支持鼠标提示与键盘聚焦。 -->
      <g v-for="(position, positionIndex) in chart.positions" :key="position.label">
        <text
          v-if="
            positionIndex % chart.labelStep === 0 || positionIndex === chart.positions.length - 1
          "
          :x="position.horizontal"
          y="169"
          text-anchor="middle"
          class="chart-label"
          :class="{
            'chart-label-secondary':
              kind === 'line' &&
              chart.positions.length > 8 &&
              positionIndex % (chart.labelStep * 2) !== 0 &&
              positionIndex !== chart.positions.length - 1,
          }"
        >
          {{ position.label }}
        </text>
        <rect
          :x="position.horizontal - chart.plotWidth / chart.positions.length / 2"
          y="8"
          :width="chart.plotWidth / chart.positions.length"
          :height="chart.baseline - 8"
          fill="transparent"
          tabindex="0"
          role="img"
          :aria-label="`${position.label}，${series.map((item) => `${item.name} ${item.values[positionIndex]}`).join('，')}`"
          @mouseenter="activePosition = positionIndex"
          @focus="activePosition = positionIndex"
          @blur="activePosition = null"
        >
          <title>
            {{ position.label }} ·
            {{ series.map((item) => `${item.name}：${item.values[positionIndex]}`).join(' / ') }}
          </title>
        </rect>
      </g>
    </svg>
    <div
      v-if="activePosition !== null"
      class="chart-tooltip"
      role="status"
      :style="{
        left: `${Math.min(80, Math.max(20, (chart.positions[activePosition].horizontal / chart.width) * 100))}%`,
      }"
    >
      <strong>{{ activeLabel }}</strong>
      <span v-for="series in props.series" :key="series.name"
        ><i :style="{ background: series.color }"></i>{{ series.name
        }}<b>{{ series.values[activePosition].toLocaleString('en-US') }}</b></span
      >
    </div>
  </div>
</template>

<style scoped>
/* 图表按容器宽度缩放，提示框覆盖绘图区。 */
.overview-chart {
  position: relative;
  min-width: 0;
}
svg {
  display: block;
  width: 100%;
  overflow: visible;
}
.chart-grid line,
.chart-vertical-grid {
  stroke: #eaf0fa;
  stroke-width: 1;
}
text {
  font-family: inherit;
  font-size: 11px;
  fill: #546b94;
}
.chart-value {
  fill: #172f59;
  font-size: 12px;
}
rect[tabindex]:focus-visible {
  outline: none;
  stroke: #91b8ff;
  stroke-width: 2;
}
.chart-tooltip {
  position: absolute;
  top: 14px;
  transform: translateX(-50%);
  min-width: 132px;
  padding: 10px 12px;
  background: #ffffffed;
  border: 1px solid #dce6f6;
  border-radius: 9px;
  box-shadow: 0 6px 24px #233c6817;
  pointer-events: none;
  font-size: 12px;
  z-index: 2;
}
.chart-tooltip strong {
  display: block;
  margin-bottom: 5px;
  color: #172f59;
}
.chart-tooltip span {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
  color: #546b94;
}
.chart-tooltip i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
}
.chart-tooltip b {
  margin-left: auto;
  padding-left: 12px;
  color: #172f59;
  font-variant-numeric: tabular-nums;
}

/* 手机窗口放大折线刻度并减少横轴标签。 */
@media (max-width: 680px) {
  .chart-line text {
    font-size: 20px;
  }
  .chart-line .chart-label-secondary {
    display: none;
  }
}
</style>
