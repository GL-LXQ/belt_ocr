<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  Calendar,
  CircleCheckFilled,
  Coin,
  InfoFilled,
  PieChart,
  WarningFilled,
} from '@element-plus/icons-vue'
import type { EChartsOption } from 'echarts'
import OverviewChart from '../components/OverviewChart.vue'
import {
  createOverviewDemoSamples,
  summarizeOverviewDemo,
  type OverviewPeriod,
} from '../lib/overviewDemo'

// 固定本次演示快照，三个时间范围共用同一份记录。
const referenceTime = new Date()
const samples = createOverviewDemoSamples(referenceTime)
const selectedPeriod = ref<OverviewPeriod>('today')
const periodOptions = [
  { label: '今日', value: 'today' },
  { label: '本周', value: 'week' },
  { label: '本月', value: 'month' },
]
const summary = computed(() => summarizeOverviewDemo(samples, selectedPeriod.value, referenceTime))
const numberFormatter = new Intl.NumberFormat('zh-CN')
const snapshotLabel = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
}).format(referenceTime)

// 展示当前范围的自然日期和统计粒度。
const dateRangeLabel = computed(() => {
  const startDate = summary.value.startDate
  const endDate = summary.value.endDate
  const startLabel = `${startDate.getMonth() + 1}月${startDate.getDate()}日`
  const endLabel = `${endDate.getMonth() + 1}月${endDate.getDate()}日`
  if (selectedPeriod.value === 'today') return `${endDate.getFullYear()}年${endLabel}`
  if (startDate.getFullYear() !== endDate.getFullYear())
    return `${startDate.getFullYear()}年${startLabel} — ${endDate.getFullYear()}年${endLabel}`
  return `${endDate.getFullYear()}年 ${startLabel} — ${endLabel}`
})
const aggregationLabel = computed(() =>
  selectedPeriod.value === 'today' ? '按小时统计' : '按天统计',
)
const statusItems = computed(() => [
  { name: '频率合格', count: summary.value.passedBeltCount, color: '#35b889' },
  { name: '频率不合格', count: summary.value.failedBeltCount, color: '#fb9c46' },
])

/**
 * 将数量占比格式化为一位小数的百分数。
 * Args:
 *   count: 当前分类的皮带条数。
 *   total: 对应分布的皮带总条数。
 * Returns:
 *   '82.0%' // 当前分类占比，无数据时显示 '—'
 */
function formatShare(count: number, total: number) {
  return total === 0 ? '—' : `${((count / total) * 100).toFixed(1)}%`
}

// 统一图表文字、交互提示和更新动画。
const chartDefaults: EChartsOption = {
  textStyle: { fontFamily: 'Microsoft YaHei, sans-serif', color: '#64748b', fontSize: 11 },
  animationDuration: 450,
  animationDurationUpdate: 350,
  animationEasing: 'cubicOut',
  tooltip: {
    confine: true,
    backgroundColor: 'rgba(255, 255, 255, 0.97)',
    borderColor: '#e5edf8',
    padding: [10, 14],
    textStyle: { color: '#31445f', fontSize: 12 },
    extraCssText: 'border-radius:10px;box-shadow:0 8px 28px rgba(37,72,125,.12)',
  },
}

// 将小时或每日检测轮数绘制为蓝色平滑面积图。
const trendOption = computed<EChartsOption>(() => ({
  ...chartDefaults,
  aria: { enabled: true, description: `检测量趋势，总计 ${summary.value.cycleCount} 轮。` },
  grid: { left: 44, right: 14, top: 27, bottom: 30 },
  tooltip: { ...chartDefaults.tooltip, trigger: 'axis', valueFormatter: (value) => `${value} 轮` },
  xAxis: {
    type: 'category',
    boundaryGap: false,
    data: summary.value.trend.map((bucket) => bucket.label),
    axisTick: { show: false },
    axisLine: { lineStyle: { color: '#dfe8f3' } },
    axisLabel: { color: '#71829a', hideOverlap: true, margin: 13 },
  },
  yAxis: {
    type: 'value',
    name: '检测轮数',
    nameTextStyle: { color: '#8493a9', align: 'left', padding: [0, 0, 0, -30] },
    minInterval: 1,
    splitNumber: 4,
    axisLabel: { color: '#71829a' },
    splitLine: { lineStyle: { color: '#edf2f8', type: 'dashed' } },
  },
  series: [
    {
      name: '已入库检测周期',
      type: 'line',
      smooth: 0.3,
      symbol: 'circle',
      symbolSize: 6,
      showSymbol: selectedPeriod.value !== 'month',
      data: summary.value.trend.map((bucket) => bucket.cycleCount),
      lineStyle: { color: '#3283f5', width: 3 },
      itemStyle: { color: '#3283f5', borderColor: '#fff', borderWidth: 1.5 },
      areaStyle: {
        color: {
          type: 'linear',
          x: 0,
          y: 0,
          x2: 0,
          y2: 1,
          colorStops: [
            { offset: 0, color: 'rgba(50,131,245,.26)' },
            { offset: 1, color: 'rgba(50,131,245,.015)' },
          ],
        },
      },
      emphasis: { scale: 1.6 },
    },
  ],
}))

// 用机器颜色对应横向柱状图和不合格分布图。
const machineVolumeOption = computed<EChartsOption>(() => ({
  ...chartDefaults,
  aria: { enabled: true, description: '六台演示机器的已入库检测轮数。' },
  grid: { left: 50, right: 48, top: 6, bottom: 29 },
  tooltip: {
    ...chartDefaults.tooltip,
    trigger: 'axis',
    valueFormatter: (value) => `${value} 轮`,
    axisPointer: { type: 'shadow' },
  },
  xAxis: {
    type: 'value',
    minInterval: 1,
    splitNumber: 4,
    axisLabel: { color: '#71829a' },
    splitLine: { lineStyle: { color: '#edf2f8', type: 'dashed' } },
  },
  yAxis: {
    type: 'category',
    inverse: true,
    data: summary.value.machines.map((machine) => machine.name),
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: '#536782', margin: 13 },
  },
  series: [
    {
      name: '已入库检测周期',
      type: 'bar',
      barWidth: 16,
      showBackground: true,
      backgroundStyle: { color: '#f5f8fc', borderRadius: 4 },
      label: { show: true, position: 'right', color: '#31445f', fontWeight: 600, distance: 9 },
      data: summary.value.machines.map((machine) => ({
        value: machine.cycleCount,
        itemStyle: {
          borderRadius: [0, 4, 4, 0],
          color: {
            type: 'linear',
            x: 0,
            y: 0,
            x2: 1,
            y2: 0,
            colorStops: [
              { offset: 0, color: `${machine.color}99` },
              { offset: 1, color: machine.color },
            ],
          },
        },
      })),
    },
  ],
}))

/**
 * 创建频率状态或机器不合格数量的环形图配置。
 * Args:
 *   items: 需要绘制的分类、数量和颜色。
 * Returns:
 *   {
 *     ...chartDefaults, // 共用文字、动画和交互提示
 *     tooltip: {
 *       ...chartDefaults.tooltip, // 共用提示样式
 *       trigger: 'item', // 鼠标悬停在分类上时显示
 *       formatter: '{b}<br/>{c} 条 · {d}%', // 展示名称、条数和占比
 *     },
 *     series: [
 *       {
 *         type: 'pie', // 环形图
 *         percentPrecision: 1, // 百分数显示一位小数
 *         radius: ['65%', '86%'], // 内外半径
 *         center: ['50%', '50%'], // 环形图中心
 *         label: {
 *           show: false, // 分类数据在图外列表展示
 *         },
 *         emphasis: {
 *           scaleSize: 4, // 悬停时扇区放大尺寸
 *         },
 *         data: [
 *           {
 *             name: '频率合格', // 分类名称
 *             value: 13, // 分类皮带条数
 *             itemStyle: {
 *               color: '#35b889', // 分类颜色
 *               borderColor: '#fff', // 扇区分隔线颜色
 *               borderWidth: 2, // 扇区分隔线宽度
 *             },
 *           },
 *         ],
 *       },
 *     ],
 *   }
 */
function createDistributionOption(
  items: { name: string; count: number; color: string }[],
): EChartsOption {
  return {
    ...chartDefaults,
    tooltip: { ...chartDefaults.tooltip, trigger: 'item', formatter: '{b}<br/>{c} 条 · {d}%' },
    series: [
      {
        type: 'pie',
        percentPrecision: 1,
        radius: ['65%', '86%'],
        center: ['50%', '50%'],
        label: { show: false },
        emphasis: { scaleSize: 4 },
        data: items.map((item) => ({
          name: item.name,
          value: item.count,
          itemStyle: { color: item.color, borderColor: '#fff', borderWidth: 2 },
        })),
      },
    ],
  }
}
const statusOption = computed(() => createDistributionOption(statusItems.value))
const machineFailureOption = computed(() =>
  createDistributionOption(
    summary.value.machines.map((machine) => ({
      name: machine.name,
      count: machine.failedBeltCount,
      color: machine.color,
    })),
  ),
)
</script>

<template>
  <section class="overview-page" aria-label="检测数据总览">
    <div class="overview-toolbar">
      <div class="overview-description">
        <p>统计已入库检测周期，掌握检测工作量与频率判定结果</p>
        <ElTag class="demo-tag" size="small" effect="light" disable-transitions>演示数据</ElTag>
      </div>
      <div class="overview-period-controls">
        <ElSegmented v-model="selectedPeriod" :options="periodOptions" aria-label="统计时间范围" />
        <span class="overview-date"
          ><ElIcon><Calendar /></ElIcon>{{ dateRangeLabel }}</span
        >
      </div>
    </div>

    <!-- 四项指标分别展示周期轮数、判定条数和判定合格率。 -->
    <div class="overview-metrics" aria-live="polite" aria-atomic="true">
      <article class="overview-metric metric-cycles" data-metric="cycles">
        <div class="metric-main">
          <span class="metric-icon"
            ><ElIcon><Coin /></ElIcon
          ></span>
          <div>
            <h2>已入库检测周期</h2>
            <p class="metric-number">
              {{ numberFormatter.format(summary.cycleCount) }}<span>轮</span>
            </p>
          </div>
        </div>
        <p class="metric-caption"><span class="metric-dot" />已完成并保存的检测周期</p>
        <svg class="metric-wave" viewBox="0 0 160 64" aria-hidden="true">
          <path d="M0 55 C24 57 24 33 50 36 S87 50 108 26 S138 9 160 12 V64 H0Z" />
        </svg>
      </article>
      <article class="overview-metric metric-passed" data-metric="passed">
        <div class="metric-main">
          <span class="metric-icon"
            ><ElIcon><CircleCheckFilled /></ElIcon
          ></span>
          <div>
            <h2>频率合格皮带</h2>
            <p class="metric-number">
              {{ numberFormatter.format(summary.passedBeltCount) }}<span>条</span>
            </p>
          </div>
        </div>
        <p class="metric-caption">
          已判定中占比
          <strong>{{ formatShare(summary.passedBeltCount, summary.judgedBeltCount) }}</strong>
        </p>
        <svg class="metric-wave" viewBox="0 0 160 64" aria-hidden="true">
          <path d="M0 55 C24 57 24 33 50 36 S87 50 108 26 S138 9 160 12 V64 H0Z" />
        </svg>
      </article>
      <article class="overview-metric metric-failed" data-metric="failed">
        <div class="metric-main">
          <span class="metric-icon"
            ><ElIcon><WarningFilled /></ElIcon
          ></span>
          <div>
            <h2>频率不合格皮带</h2>
            <p class="metric-number">
              {{ numberFormatter.format(summary.failedBeltCount) }}<span>条</span>
            </p>
          </div>
        </div>
        <p class="metric-caption">
          已判定中占比
          <strong>{{ formatShare(summary.failedBeltCount, summary.judgedBeltCount) }}</strong>
        </p>
        <svg class="metric-wave" viewBox="0 0 160 64" aria-hidden="true">
          <path d="M0 55 C24 57 24 33 50 36 S87 50 108 26 S138 9 160 12 V64 H0Z" />
        </svg>
      </article>
      <article class="overview-metric metric-rate" data-metric="rate">
        <div class="metric-main">
          <span class="metric-icon"
            ><ElIcon><PieChart /></ElIcon
          ></span>
          <div>
            <h2>频率合格率</h2>
            <p class="metric-number">
              {{ summary.passRate === null ? '—' : summary.passRate.toFixed(1)
              }}<span v-if="summary.passRate !== null">%</span>
            </p>
          </div>
        </div>
        <p class="metric-caption">仅统计已获得频率判定的皮带</p>
        <svg class="metric-wave" viewBox="0 0 160 64" aria-hidden="true">
          <path d="M0 55 C24 57 24 33 50 36 S87 50 108 26 S138 9 160 12 V64 H0Z" />
        </svg>
      </article>
    </div>

    <!-- 趋势和状态分布共用当前时间范围的汇总结果。 -->
    <div class="overview-charts">
      <article class="overview-panel">
        <header class="overview-panel-heading">
          <div>
            <h2>检测量趋势</h2>
            <p>已入库检测周期的时间分布</p>
          </div>
          <span class="chart-badge">{{ aggregationLabel }}</span>
        </header>
        <OverviewChart
          :option="trendOption"
          :label="`检测量趋势，总计 ${summary.cycleCount} 轮，${aggregationLabel}`"
        />
      </article>
      <article class="overview-panel">
        <header class="overview-panel-heading">
          <div>
            <h2>频率状态分布</h2>
            <p>仅包含已获得频率判定的皮带</p>
          </div>
          <span class="chart-unit">单位：条</span>
        </header>
        <div class="distribution-layout">
          <div class="distribution-donut">
            <OverviewChart
              v-if="summary.judgedBeltCount"
              :option="statusOption"
              label="频率合格与不合格皮带数量及占比"
            />
            <div v-else class="empty-donut" />
            <div class="donut-center">
              <strong>{{ numberFormatter.format(summary.judgedBeltCount) }}</strong
              ><span>已判定（条）</span>
            </div>
          </div>
          <ul class="distribution-legend" aria-label="频率状态数量和占比">
            <li v-for="item in statusItems" :key="item.name">
              <span class="legend-label"
                ><i :style="{ background: item.color }" />{{ item.name }}</span
              ><strong>{{ numberFormatter.format(item.count) }}</strong
              ><span>{{ formatShare(item.count, summary.judgedBeltCount) }}</span>
            </li>
          </ul>
        </div>
        <p class="distribution-note">
          未判定
          <strong>{{ numberFormatter.format(summary.unjudgedBeltCount) }}</strong> 条，不计入合格率
        </p>
      </article>

      <!-- 机器图表分别展示检测轮数和不合格皮带的构成。 -->
      <article class="overview-panel">
        <header class="overview-panel-heading">
          <div>
            <h2>各机器检测量对比</h2>
            <p>六台演示机器的检测工作量</p>
          </div>
          <span class="chart-unit">单位：轮</span>
        </header>
        <OverviewChart :option="machineVolumeOption" label="各机器已入库检测轮数对比" />
      </article>
      <article class="overview-panel">
        <header class="overview-panel-heading">
          <div>
            <h2>各机器频率不合格分布</h2>
            <p>各机器占全部不合格皮带的比例</p>
          </div>
          <span class="chart-unit">单位：条</span>
        </header>
        <div class="distribution-layout">
          <div class="distribution-donut">
            <OverviewChart
              v-if="summary.failedBeltCount"
              :option="machineFailureOption"
              label="各机器频率不合格皮带数量及占比"
            />
            <div v-else class="empty-donut" />
            <div class="donut-center">
              <strong>{{ numberFormatter.format(summary.failedBeltCount) }}</strong
              ><span>不合格（条）</span>
            </div>
          </div>
          <ul class="distribution-legend machine-legend" aria-label="各机器不合格数量和占比">
            <li v-for="machine in summary.machines" :key="machine.machineId">
              <span class="legend-label"
                ><i :style="{ background: machine.color }" />{{ machine.name }}</span
              ><strong>{{ numberFormatter.format(machine.failedBeltCount) }}</strong
              ><span>{{ formatShare(machine.failedBeltCount, summary.failedBeltCount) }}</span>
            </li>
          </ul>
        </div>
      </article>
    </div>

    <footer class="overview-footnote">
      <p>
        <ElIcon><InfoFilled /></ElIcon
        >本页为本地模拟数据，非现场实测；检测周期以“轮”计，皮带以“条”计。
      </p>
      <span>演示快照：{{ snapshotLabel }}</span>
    </footer>
  </section>
</template>

<style scoped>
/* 总览沿用工作站浅色主题，使用蓝色光晕衔接卡片区域。 */
.overview-page {
  --overview-blue: #3283f5;
  --overview-ink: #203555;
  display: flex;
  flex-direction: column;
  gap: 18px;
  min-width: 0;
  background: radial-gradient(ellipse at 60% 0, #e8f1ff80, transparent 60%);
}
.overview-toolbar,
.overview-description,
.overview-period-controls {
  display: flex;
  align-items: center;
  gap: 12px;
}
.overview-toolbar {
  justify-content: space-between;
  flex-wrap: wrap;
  margin-bottom: 2px;
}
.overview-description {
  flex-wrap: wrap;
  gap: 8px;
}
.overview-description p {
  font-size: 12px;
  color: #6a7d98;
  line-height: 1.8;
}
.demo-tag {
  --el-tag-text-color: #5479b2;
  --el-tag-bg-color: #edf4ff;
  --el-tag-border-color: #dbe8fc;
  font-size: 10px;
}
.overview-period-controls {
  flex-wrap: wrap;
  gap: 10px;
}
.overview-period-controls :deep(.el-segmented) {
  --el-segmented-bg-color: #fff;
  --el-segmented-item-selected-bg-color: var(--overview-blue);
  --el-segmented-padding: 4px;
  border: 1px solid #e5edf8;
  border-radius: 10px;
  box-shadow: 0 3px 10px #2a59800a;
}
.overview-period-controls :deep(.el-segmented__item) {
  min-width: 64px;
  min-height: 30px;
  font-size: 12px;
}
.overview-date {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 11px 14px;
  border: 1px solid #e5edf8;
  border-radius: 10px;
  background: #fff;
  font-size: 12px;
  color: #496185;
  white-space: nowrap;
}
.overview-date .el-icon {
  font-size: 16px;
  color: #7290bc;
}

/* 指标使用统一数字比例、语义颜色和低对比度装饰曲线。 */
.overview-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 14px;
}
.overview-metric {
  --metric-color: #3283f5;
  --metric-background: #edf4ff;
  position: relative;
  overflow: hidden;
  min-width: 0;
  padding: 25px 20px 21px;
  border: 1px solid #e6edf7;
  border-radius: 13px;
  background: linear-gradient(135deg, #fff 65%, var(--metric-background));
  box-shadow: 0 5px 20px #335b9210;
  transition:
    transform 180ms ease,
    box-shadow 180ms ease;
}
.overview-metric:hover {
  transform: translateY(-2px);
  box-shadow: 0 8px 24px #335b9218;
}
.metric-passed {
  --metric-color: #35b889;
  --metric-background: #edfaf4;
}
.metric-failed {
  --metric-color: #f5a13f;
  --metric-background: #fff6eb;
}
.metric-rate {
  --metric-color: #9475ee;
  --metric-background: #f3efff;
}
.metric-main {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 15px;
}
.metric-icon {
  display: grid;
  flex: none;
  width: 56px;
  height: 56px;
  place-items: center;
  border-radius: 50%;
  background: var(--metric-background);
  color: var(--metric-color);
  font-size: 30px;
  box-shadow: inset 0 0 0 5px #ffffff55;
}
.metric-main h2 {
  color: #506580;
  font-size: 12px;
  font-weight: 500;
  margin-bottom: 8px;
}
.metric-number {
  font-family: 'Segoe UI', 'Microsoft YaHei', sans-serif;
  font-size: clamp(25px, 2.45vw, 38px);
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  letter-spacing: -1px;
  color: var(--overview-ink);
  line-height: 1.1;
  white-space: nowrap;
}
.metric-number span {
  margin-left: 7px;
  font-size: 13px;
  font-weight: 400;
  letter-spacing: 0;
}
.metric-rate .metric-number span {
  font-size: 23px;
  font-weight: 600;
  margin-left: 3px;
}
.metric-caption {
  position: relative;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 6px;
  color: #8290a7;
  font-size: 10px;
  margin-top: 22px;
}
.metric-caption strong {
  color: #536681;
  font-weight: 600;
}
.metric-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--metric-color);
}
.metric-wave {
  position: absolute;
  width: 140px;
  height: 56px;
  right: -1px;
  bottom: 0;
  color: var(--metric-color);
  opacity: 0.075;
  pointer-events: none;
}
.metric-wave path {
  fill: currentColor;
  stroke: currentColor;
  stroke-width: 1.5px;
}

/* 四个图表按检测规模和结果分布形成两列布局。 */
.overview-charts {
  display: grid;
  grid-template-columns: minmax(0, 1.5fr) minmax(0, 1fr);
  gap: 16px;
}
.overview-panel {
  min-width: 0;
  padding: 20px 21px 14px;
  border: 1px solid #e6edf7;
  border-radius: 13px;
  background: #fff;
  box-shadow: 0 5px 20px #335b920a;
}
.overview-panel-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}
.overview-panel-heading h2 {
  font-size: 16px;
  font-weight: 650;
  color: var(--overview-ink);
  line-height: 1.4;
}
.overview-panel-heading p {
  margin-top: 5px;
  font-size: 10px;
  color: #8a98ad;
  line-height: 1.5;
}
.chart-badge {
  padding: 5px 9px;
  border-radius: 6px;
  background: #edf4ff;
  color: #5685c9;
  font-size: 10px;
  white-space: nowrap;
}
.chart-unit {
  color: #8a98ad;
  font-size: 10px;
  padding-top: 4px;
  white-space: nowrap;
}

/* 环形图中心与分类列表直接展示数量和占比。 */
.distribution-layout {
  display: grid;
  grid-template-columns: minmax(135px, 1fr) minmax(150px, 1fr);
  align-items: center;
  gap: 14px;
  min-height: 213px;
}
.distribution-donut {
  position: relative;
  min-width: 0;
}
.distribution-donut :deep(.overview-chart) {
  height: 200px;
}
.donut-center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 6px;
  pointer-events: none;
}
.donut-center strong {
  font-size: clamp(21px, 2vw, 29px);
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  color: var(--overview-ink);
}
.donut-center span {
  font-size: 10px;
  color: #8694aa;
}
.distribution-legend {
  display: flex;
  flex-direction: column;
  gap: 24px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.distribution-legend li {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto 48px;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  color: #647898;
  font-variant-numeric: tabular-nums;
}
.distribution-legend li > span:last-child {
  text-align: right;
}
.distribution-legend strong {
  color: #31445f;
  font-weight: 600;
}
.legend-label {
  display: flex;
  align-items: center;
  gap: 7px;
  white-space: nowrap;
}
.legend-label i {
  flex: none;
  width: 8px;
  height: 8px;
  border-radius: 50%;
}
.machine-legend {
  gap: 17px;
}
.distribution-note {
  text-align: center;
  color: #91a0b5;
  font-size: 10px;
  line-height: 1.8;
}
.distribution-note strong {
  font-weight: 500;
}
.empty-donut {
  width: 145px;
  max-width: 100%;
  aspect-ratio: 1;
  margin: 27px auto;
  border: 20px solid #edf2f8;
  border-radius: 50%;
}

/* 页脚持续标注数据来源和本次演示快照时间。 */
.overview-footnote {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  color: #8295b2;
  font-size: 10px;
  line-height: 1.8;
}
.overview-footnote p {
  display: flex;
  align-items: center;
  gap: 7px;
}
.overview-footnote .el-icon {
  flex: none;
  color: #74a7ef;
  font-size: 14px;
}

/* 常用小屏桌面缩小卡片间距，并保持图表标签完整。 */
@media (max-width: 1380px) {
  .overview-metric {
    padding: 21px 16px 18px;
  }
  .metric-main {
    gap: 10px;
  }
  .metric-icon {
    width: 43px;
    height: 43px;
    font-size: 25px;
  }
  .overview-panel {
    padding: 18px 16px 12px;
  }
  .distribution-layout {
    gap: 8px;
  }
}
@media (max-width: 1180px) {
  .overview-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .overview-charts {
    grid-template-columns: minmax(0, 1fr);
  }
  .distribution-layout {
    grid-template-columns: minmax(150px, 0.8fr) minmax(180px, 1fr);
    max-width: 580px;
    margin: 0 auto;
  }
}
@media (max-width: 520px) {
  .overview-metrics {
    gap: 10px;
  }
  .overview-metric {
    padding: 18px 12px;
  }
  .metric-main {
    align-items: flex-start;
    flex-direction: column;
  }
  .metric-caption {
    line-height: 1.6;
    min-height: 32px;
  }
  .distribution-layout {
    grid-template-columns: minmax(120px, 1fr) minmax(130px, 1fr);
    gap: 7px;
  }
  .distribution-legend li {
    font-size: 10px;
    gap: 4px;
    grid-template-columns: minmax(0, 1fr) auto 39px;
  }
  .legend-label {
    gap: 4px;
  }
  .overview-panel {
    padding: 18px 12px 12px;
  }
}
@media (prefers-reduced-motion: reduce) {
  .overview-metric {
    transition: none;
  }
  .overview-metric:hover {
    transform: none;
  }
}
</style>
