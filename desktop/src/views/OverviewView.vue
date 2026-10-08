<script setup lang="ts">
import { computed, onDeactivated, ref, watch } from 'vue'
import {
  ArrowDown,
  ArrowUp,
  CalendarDays,
  Check,
  ChevronRight,
  Clock3,
  Database,
  TriangleAlert,
} from 'lucide-vue-next'
import OverviewChart from '../components/OverviewChart.vue'
import AppDialog from '../components/AppDialog.vue'
import {
  buildOverviewDashboard,
  overviewDemoDate,
  overviewMachineOptions,
  type OverviewEvent,
  type OverviewEventInterval,
  type OverviewMachineMetric,
  type OverviewRange,
} from '../lib/overviewDemo'

// 初始化页面筛选与演示弹窗状态。
const selectedRange = ref<OverviewRange>('today')
const selectedMachine = ref('all')
const machineMetric = ref<OverviewMachineMetric>('cycleCount')
const eventInterval = ref<OverviewEventInterval>('hour')
const selectedEvent = ref<OverviewEvent | null>(null)
const eventListOpen = ref(false)
const dashboard = computed(() => buildOverviewDashboard(selectedRange.value, selectedMachine.value))
const rangeOptions: { value: OverviewRange; label: string }[] = [
  { value: 'today', label: '今天' },
  { value: 'week', label: '本周' },
  { value: 'month', label: '本月' },
]
const machineMetricLabels: Record<OverviewMachineMetric, string> = {
  cycleCount: '周期数',
  pendingReviewCount: '待复核',
  abnormalEventCount: '异常事件',
}
const countFormatter = new Intl.NumberFormat('en-US')
const circleLength = 2 * Math.PI * 76

// 时间范围切换后使用对应的默认事件粒度。
watch(selectedRange, (range) => {
  eventInterval.value = range === 'today' ? 'hour' : range === 'week' ? 'day' : 'week'
})
onDeactivated(() => {
  selectedEvent.value = null
  eventListOpen.value = false
})

// 从当前汇总生成卡片数量、占比和同期对比。
const metrics = computed(() => {
  const { summary, previous, comparisonLabel } = dashboard.value
  const growth = ((summary.cycleCount - previous.cycleCount) / previous.cycleCount) * 100
  return [
    {
      key: 'cycles',
      label: '检测周期数',
      count: summary.cycleCount,
      icon: Database,
      color: 'blue',
      detail: `${growth >= 0 ? '+' : ''}${growth.toFixed(1)}%`,
      comparison: `${comparisonLabel} ${countFormatter.format(previous.cycleCount)}`,
      direction: growth >= 0 ? 'up' : 'down',
    },
    {
      key: 'no-review',
      label: '无需复核',
      count: summary.noReviewCount,
      icon: Check,
      color: 'green',
      detail: `${((summary.noReviewCount / summary.cycleCount) * 100).toFixed(1)}%`,
      comparison: `${comparisonLabel} ${((previous.noReviewCount / previous.cycleCount) * 100).toFixed(1)}%`,
      direction:
        summary.noReviewCount / summary.cycleCount >= previous.noReviewCount / previous.cycleCount
          ? 'up'
          : 'down',
    },
    {
      key: 'pending',
      label: '待复核',
      count: summary.pendingReviewCount,
      icon: Clock3,
      color: 'orange',
      detail: `${((summary.pendingReviewCount / summary.cycleCount) * 100).toFixed(1)}%`,
      comparison: `${comparisonLabel} ${((previous.pendingReviewCount / previous.cycleCount) * 100).toFixed(1)}%`,
      direction:
        summary.pendingReviewCount / summary.cycleCount >=
        previous.pendingReviewCount / previous.cycleCount
          ? 'up'
          : 'down',
    },
    {
      key: 'events',
      label: '异常事件',
      count: summary.abnormalEventCount,
      icon: TriangleAlert,
      color: 'red',
      detail: `${((summary.abnormalEventCount / summary.cycleCount) * 100).toFixed(1)}%`,
      comparison: `${comparisonLabel} ${countFormatter.format(previous.abnormalEventCount)}`,
      direction: summary.abnormalEventCount >= previous.abnormalEventCount ? 'up' : 'down',
    },
  ]
})

// 生成复核状态图的圆弧长度与图例占比。
const reviewSegments = computed(() => {
  const { summary } = dashboard.value
  const statuses = [
    { label: '无需复核', count: summary.noReviewCount, color: '#19b784' },
    { label: '已复核', count: summary.reviewedCount, color: '#4292ff' },
    { label: '待复核', count: summary.pendingReviewCount, color: '#ff981f' },
  ]
  let offset = 0
  return statuses.map((status) => {
    const length = (status.count / summary.cycleCount) * circleLength
    const segment = {
      ...status,
      length,
      offset,
      percentage: ((status.count / summary.cycleCount) * 100).toFixed(1),
    }
    offset += length
    return segment
  })
})

// 组织周期趋势和机器检测量的图表序列。
const cycleSeries = computed(() => [
  {
    name: '周期数',
    color: '#3278f6',
    values: dashboard.value.trend.map((point) => point.cycleCount),
  },
  {
    name: '待复核',
    color: '#ff981f',
    values: dashboard.value.trend.map((point) => point.pendingReviewCount),
  },
])
const machineSeries = computed(() => [
  {
    name: machineMetricLabels[machineMetric.value],
    color: '#358af8',
    values: dashboard.value.machines.map((machine) => machine[machineMetric.value]),
  },
])

// 根据所选粒度合并当前范围的异常趋势。
const eventTrend = computed(() => {
  const groupSize =
    eventInterval.value === 'hour'
      ? 4
      : eventInterval.value === 'week'
        ? 7
        : selectedRange.value === 'today'
          ? 24
          : 1
  const trend: { label: string; count: number }[] = []
  for (let position = 0; position < dashboard.value.trend.length; position += groupSize) {
    const points = dashboard.value.trend.slice(position, position + groupSize)
    trend.push({
      label:
        selectedRange.value === 'today' && eventInterval.value === 'day'
          ? overviewDemoDate.slice(5)
          : groupSize === 1
            ? points[0].label
            : eventInterval.value === 'hour'
              ? `${points[0].label.slice(0, 2)}–${points.at(-1)!.label.slice(0, 2)}时`
              : `${points[0].label}–${points.at(-1)!.label}`,
      count: points.reduce((sum, point) => sum + point.abnormalEventCount, 0),
    })
  }
  return trend
})
const eventSeries = computed(() => [
  { name: '异常事件', color: '#f26469', values: eventTrend.value.map((point) => point.count) },
])
</script>

<template>
  <div class="overview-page">
    <div class="overview-toolbar">
      <div class="overview-subtitle">
        <p>生产检测数据统计与分析</p>
        <span class="demo-label">演示数据</span>
      </div>
      <div class="overview-filters">
        <div class="range-switch" role="group" aria-label="统计时间范围">
          <button
            v-for="option in rangeOptions"
            :key="option.value"
            :aria-pressed="selectedRange === option.value"
            :class="{ selected: selectedRange === option.value }"
            @click="selectedRange = option.value"
          >
            {{ option.label }}
          </button>
        </div>
        <label class="machine-select"
          ><span class="sr-only">统计机器</span
          ><select v-model="selectedMachine" aria-label="统计机器">
            <option value="all">全部机器</option>
            <option
              v-for="machine in overviewMachineOptions"
              :key="machine.machineId"
              :value="machine.machineId"
            >
              {{ machine.machineName }}
            </option>
          </select></label
        >
        <span class="demo-date" :title="`固定演示日期：${overviewDemoDate}`"
          ><CalendarDays :size="15" />{{ overviewDemoDate }}</span
        >
      </div>
    </div>

    <!-- 四张指标卡使用当前范围的统一汇总。 -->
    <section class="overview-metrics" aria-label="检测统计概况" aria-live="polite">
      <article
        v-for="metric in metrics"
        :key="metric.key"
        class="overview-card metric-card"
        :class="`metric-${metric.color}`"
        :data-metric="metric.key"
      >
        <span class="metric-icon"
          ><component :is="metric.icon" :size="29" :stroke-width="2"
        /></span>
        <div class="metric-content">
          <h2>{{ metric.label }}</h2>
          <div class="metric-value">
            <strong>{{ countFormatter.format(metric.count) }}</strong
            ><span class="metric-detail">{{ metric.detail }}</span>
          </div>
          <p>
            {{ metric.comparison
            }}<component
              :is="metric.direction === 'up' ? ArrowUp : ArrowDown"
              :size="13"
              :class="metric.direction"
            />
          </p>
        </div>
      </article>
    </section>

    <!-- 主图展示周期趋势与三种复核状态。 -->
    <div class="overview-primary-grid">
      <section class="overview-card cycle-trend-card" aria-labelledby="cycle-trend-title">
        <div class="overview-card-heading">
          <h2 id="cycle-trend-title">检测周期趋势</h2>
          <div class="chart-legend">
            <span><i class="legend-blue"></i>周期数</span
            ><span><i class="legend-orange"></i>待复核</span>
          </div>
        </div>
        <OverviewChart
          title="检测周期趋势"
          kind="line"
          :labels="dashboard.trend.map((point) => point.label)"
          :series="cycleSeries"
        />
      </section>
      <section class="overview-card review-card" aria-labelledby="review-title">
        <div class="overview-card-heading">
          <h2 id="review-title">复核状态分布</h2>
          <span class="card-caption"
            >共 {{ countFormatter.format(dashboard.summary.cycleCount) }} 个周期</span
          >
        </div>
        <div class="review-content">
          <svg
            viewBox="0 0 200 200"
            class="review-donut"
            role="img"
            :aria-label="`复核状态分布：${reviewSegments.map((segment) => `${segment.label} ${segment.count}，占 ${segment.percentage}%`).join('；')}`"
          >
            <circle cx="100" cy="100" r="76" fill="none" stroke="#edf4fc" stroke-width="28" />
            <circle
              v-for="segment in reviewSegments"
              :key="segment.label"
              cx="100"
              cy="100"
              r="76"
              fill="none"
              :stroke="segment.color"
              stroke-width="28"
              :stroke-dasharray="`${segment.length} ${circleLength - segment.length}`"
              :stroke-dashoffset="-segment.offset"
              transform="rotate(-90 100 100)"
            >
              <title>{{ segment.label }}：{{ segment.count }}（{{ segment.percentage }}%）</title>
            </circle>
            <text x="100" y="98" text-anchor="middle" class="donut-total">
              {{ countFormatter.format(dashboard.summary.cycleCount) }}
            </text>
            <text x="100" y="119" text-anchor="middle" class="donut-caption">总周期数</text>
          </svg>
          <ul class="review-legend">
            <li v-for="segment in reviewSegments" :key="segment.label">
              <span><i :style="{ background: segment.color }"></i>{{ segment.label }}</span
              ><strong>{{ countFormatter.format(segment.count) }}</strong
              ><span>{{ segment.percentage }}%</span>
            </li>
          </ul>
        </div>
      </section>
    </div>

    <!-- 次级图表展示机器检测量、事件趋势和原因排名。 -->
    <div class="overview-secondary-grid">
      <section class="overview-card" aria-labelledby="machine-volume-title">
        <div class="overview-card-heading">
          <h2 id="machine-volume-title">各机器检测量</h2>
          <select v-model="machineMetric" aria-label="机器检测量指标" class="chart-select">
            <option value="cycleCount">周期数</option>
            <option value="pendingReviewCount">待复核</option>
            <option value="abnormalEventCount">异常事件</option>
          </select>
        </div>
        <OverviewChart
          title="各机器检测量"
          kind="bar"
          :labels="dashboard.machines.map((machine) => machine.machineName)"
          :series="machineSeries"
        />
      </section>
      <section class="overview-card" aria-labelledby="event-trend-title">
        <div class="overview-card-heading">
          <h2 id="event-trend-title">异常事件趋势</h2>
          <select v-model="eventInterval" aria-label="异常趋势统计粒度" class="chart-select">
            <option v-if="selectedRange === 'today'" value="hour">每4小时</option>
            <option value="day">{{ selectedRange === 'today' ? '全天合计' : '按天' }}</option>
            <option v-if="selectedRange !== 'today'" value="week">
              {{ selectedRange === 'month' ? '每7天' : '范围合计' }}
            </option>
          </select>
        </div>
        <OverviewChart
          title="异常事件趋势"
          kind="bar"
          :labels="eventTrend.map((point) => point.label)"
          :series="eventSeries"
        />
      </section>
      <section class="overview-card reason-card" aria-labelledby="reason-title">
        <div class="overview-card-heading">
          <h2 id="reason-title">异常原因排行</h2>
          <span class="card-caption">{{ dashboard.label }}</span>
        </div>
        <ol class="reason-ranking">
          <li v-for="reason in dashboard.reasons" :key="reason.label">
            <span class="reason-name">{{ reason.label }}</span>
            <div class="reason-track">
              <span
                :style="{
                  width: `${(reason.count / dashboard.reasons[0].count) * 100}%`,
                  background: reason.color,
                }"
              ></span>
            </div>
            <strong>{{ reason.count }}</strong>
          </li>
        </ol>
      </section>
    </div>

    <!-- 底部表格与图表共用当前时间和机器筛选。 -->
    <div class="overview-bottom-grid">
      <section class="overview-card recent-events-card" aria-labelledby="recent-events-title">
        <div class="overview-card-heading">
          <h2 id="recent-events-title">近期异常事件</h2>
          <button class="overview-link" @click="eventListOpen = true">
            查看全部样例<ChevronRight :size="14" />
          </button>
        </div>
        <div class="overview-table-scroll">
          <table class="overview-table event-table">
            <thead>
              <tr>
                <th>发生时间</th>
                <th>机器</th>
                <th>异常类型</th>
                <th>描述</th>
                <th>处理状态</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="event in dashboard.events.slice(0, 5)" :key="event.eventId">
                <td class="event-time">{{ event.occurredAt }}</td>
                <td>{{ event.machineName }}</td>
                <td>{{ event.reason }}</td>
                <td class="event-description" :title="event.description">
                  {{ event.description }}
                </td>
                <td>
                  <span
                    class="demo-event-status"
                    :class="{ handled: event.handlingStatus === '已处理' }"
                    >{{ event.handlingStatus }}</span
                  >
                </td>
                <td>
                  <button
                    class="overview-link"
                    :aria-label="`查看演示异常 ${event.eventId}`"
                    @click="selectedEvent = event"
                  >
                    查看
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p class="table-note">
          展示 {{ Math.min(5, dashboard.events.length) }} 条演示样例 · 当前范围
          {{ dashboard.startDate }} 至 {{ dashboard.endDate }}
        </p>
      </section>
      <section class="overview-card machine-status-card" aria-labelledby="machine-status-title">
        <div class="overview-card-heading">
          <h2 id="machine-status-title">机器运行状态</h2>
          <span class="demo-running"><i></i>演示 · 全部正常</span>
        </div>
        <div class="overview-table-scroll">
          <table class="overview-table machine-table">
            <thead>
              <tr>
                <th>机器</th>
                <th>{{ selectedRange === 'today' ? '今日' : dashboard.label }}周期数</th>
                <th>待复核</th>
                <th>异常事件</th>
                <th>运行状态</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="machine in dashboard.machines" :key="machine.machineId">
                <td>{{ machine.machineName }}</td>
                <td>{{ countFormatter.format(machine.cycleCount) }}</td>
                <td class="attention-count">{{ machine.pendingReviewCount }}</td>
                <td class="attention-count">{{ machine.abnormalEventCount }}</td>
                <td>
                  <span class="machine-running"><i></i>运行中</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </div>

    <!-- 异常详情只显示集中保存的演示记录。 -->
    <AppDialog
      :open="selectedEvent !== null"
      title="演示异常详情"
      description="此记录为固定演示样例。"
      @update:open="selectedEvent = null"
    >
      <dl v-if="selectedEvent" class="demo-event-detail">
        <div>
          <dt>异常编号</dt>
          <dd>{{ selectedEvent.eventId }}</dd>
        </div>
        <div>
          <dt>发生时间</dt>
          <dd>{{ selectedEvent.occurredAt }}</dd>
        </div>
        <div>
          <dt>机器</dt>
          <dd>{{ selectedEvent.machineName }}</dd>
        </div>
        <div>
          <dt>异常类型</dt>
          <dd>{{ selectedEvent.reason }}</dd>
        </div>
        <div>
          <dt>处理状态</dt>
          <dd>{{ selectedEvent.handlingStatus }}</dd>
        </div>
        <div>
          <dt>描述</dt>
          <dd>{{ selectedEvent.description }}</dd>
        </div>
      </dl>
    </AppDialog>
    <AppDialog
      v-model:open="eventListOpen"
      title="异常事件演示列表"
      :description="`${dashboard.label} · ${selectedMachine === 'all' ? '全部机器' : dashboard.machines[0].machineName} · 共 ${dashboard.events.length} 条演示样例`"
      wide
    >
      <div class="overview-table-scroll">
        <table class="overview-table demo-events-list">
          <thead>
            <tr>
              <th>发生时间</th>
              <th>机器</th>
              <th>异常类型</th>
              <th>描述</th>
              <th>处理状态</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="event in dashboard.events" :key="event.eventId">
              <td>{{ event.occurredAt }}</td>
              <td>{{ event.machineName }}</td>
              <td>{{ event.reason }}</td>
              <td>{{ event.description }}</td>
              <td>
                <span
                  class="demo-event-status"
                  :class="{ handled: event.handlingStatus === '已处理' }"
                  >{{ event.handlingStatus }}</span
                >
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </AppDialog>
  </div>
</template>

<style scoped>
/* 总览页面使用浅蓝背景上的白色卡片与紧凑网格。 */
.overview-page {
  --overview-ink: #18325b;
  --overview-muted: #60769b;
  display: grid;
  gap: 16px;
  color: var(--overview-ink);
  font-variant-numeric: tabular-nums;
}
.overview-toolbar,
.overview-subtitle,
.overview-filters {
  display: flex;
  align-items: center;
}
.overview-toolbar {
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 2px;
}
.overview-subtitle {
  gap: 12px;
  flex-wrap: wrap;
}
.overview-subtitle p {
  font-size: 13px;
  color: var(--overview-muted);
}
.demo-label {
  font-size: 10px;
  color: #5875a8;
  background: #e7effc;
  border: 1px solid #d6e4f8;
  padding: 3px 7px;
  border-radius: 5px;
}
.overview-filters {
  gap: 12px;
  flex-wrap: wrap;
}
.range-switch {
  display: flex;
  overflow: hidden;
  border: 1px solid #d9e4f5;
  border-radius: 7px;
  background: #fff;
}
.range-switch button {
  min-height: 34px;
  min-width: 58px;
  padding: 7px 16px;
  border: 0;
  background: transparent;
  font-size: 12px;
  color: #405b87;
}
.range-switch button + button {
  border-left: 1px solid #e2eaf7;
}
.range-switch button.selected {
  background: linear-gradient(120deg, #4d8cff, #2873f4);
  color: #fff;
}
.range-switch button:hover:not(.selected) {
  background: #edf4ff;
}
.machine-select {
  width: 122px;
}
.machine-select select {
  min-height: 36px;
  font-size: 12px;
  color: #405b87;
  border-color: #d9e4f5;
  border-radius: 7px;
}
.demo-date {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  padding: 8px 12px;
  min-height: 36px;
  border: 1px solid #d9e4f5;
  border-radius: 7px;
  font-size: 12px;
  background: #f9fbff;
  color: #405b87;
}
.overview-card {
  min-width: 0;
  background: #fff;
  border: 1px solid #edf3fc;
  border-radius: 12px;
  padding: 16px;
  box-shadow: 0 3px 16px #395a8d03;
}
.overview-card-heading {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
  min-height: 24px;
}
.overview-card h2 {
  font-size: 16px;
  font-weight: 650;
  letter-spacing: -0.02em;
}
.card-caption {
  font-size: 11px;
  color: var(--overview-muted);
  white-space: nowrap;
}

/* 指标卡按数量、占比和同期变化排列。 */
.overview-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 16px;
}
.metric-card {
  display: flex;
  align-items: flex-start;
  gap: 18px;
  padding: 16px 18px;
}
.metric-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 56px;
  height: 56px;
  border-radius: 22px;
  flex: none;
}
.metric-blue .metric-icon {
  background: #e6efff;
  color: #2c78f7;
}
.metric-green .metric-icon {
  background: #e1f6ec;
  color: #17af7f;
}
.metric-orange .metric-icon {
  background: #fff2e2;
  color: #ff8a13;
}
.metric-red .metric-icon {
  background: #ffecef;
  color: #ee4e5a;
}
.metric-content {
  flex: 1;
  min-width: 0;
}
.metric-card h2 {
  font-size: 13px;
  font-weight: 500;
  margin: 1px 0 8px;
  color: #405780;
}
.metric-value {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
}
.metric-value strong {
  font-size: 28px;
  font-weight: 700;
  line-height: 1.2;
  letter-spacing: 0.01em;
}
.metric-detail {
  color: #139966;
  font-size: 12px;
  white-space: nowrap;
}
.metric-orange .metric-detail {
  color: #cf750b;
}
.metric-red .metric-detail {
  color: #df424f;
}
.metric-content p {
  display: flex;
  align-items: center;
  gap: 7px;
  margin-top: 9px;
  font-size: 11px;
  color: var(--overview-muted);
  white-space: nowrap;
}
.metric-content .up {
  color: #13a976;
}
.metric-content .down {
  color: #ed6269;
}

/* 主图和复核圆环使用七比五的内容宽度。 */
.overview-primary-grid,
.overview-bottom-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.5fr) minmax(0, 1fr);
  gap: 16px;
}
.chart-legend {
  display: flex;
  gap: 22px;
  font-size: 11px;
  color: var(--overview-muted);
}
.chart-legend span {
  display: flex;
  align-items: center;
  gap: 7px;
}
.chart-legend i {
  width: 10px;
  height: 5px;
  border-radius: 3px;
}
.legend-blue {
  background: #3278f6;
}
.legend-orange {
  background: #ff981f;
}
.review-content {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  min-height: 172px;
}
.review-donut {
  width: 172px;
  max-width: 48%;
  flex: none;
}
.donut-total {
  font-size: 22px;
  font-weight: 700;
  fill: var(--overview-ink);
}
.donut-caption {
  font-size: 12px;
  fill: var(--overview-muted);
}
.review-legend {
  display: grid;
  gap: 19px;
  list-style: none;
  margin: 0;
  padding: 0;
  flex: 1;
  font-size: 12px;
}
.review-legend li {
  display: grid;
  grid-template-columns: minmax(80px, 1fr) auto 48px;
  align-items: center;
  gap: 13px;
}
.review-legend li > span:first-child {
  display: flex;
  align-items: center;
  gap: 8px;
  color: #49638e;
  white-space: nowrap;
}
.review-legend li > span:last-child {
  text-align: right;
  color: #49638e;
}
.review-legend i {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex: none;
}
.review-legend strong {
  font-weight: 500;
}

/* 三个分析卡片并排展示，原因横条共享最长数量刻度。 */
.overview-secondary-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 16px;
}
.chart-select {
  width: auto;
  min-width: 76px;
  min-height: 30px;
  padding: 4px 8px;
  font-size: 11px;
  border-radius: 6px;
  border-color: #dce6f6;
  color: #405b87;
}
.reason-ranking {
  display: grid;
  gap: 17px;
  list-style: none;
  margin: 18px 0 5px;
  padding: 0;
}
.reason-ranking li {
  display: grid;
  grid-template-columns: 90px minmax(0, 1fr) 26px;
  align-items: center;
  gap: 10px;
  font-size: 12px;
}
.reason-name {
  color: #49638e;
}
.reason-track {
  height: 13px;
  border-radius: 4px;
  background: #f4f7fc;
  overflow: hidden;
}
.reason-track span {
  display: block;
  height: 100%;
  border-radius: 4px;
}
.reason-ranking strong {
  font-size: 11px;
  font-weight: 500;
}

/* 表格保留横向滚动，状态与异常数量分别着色。 */
.overview-link {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  border: 0;
  background: transparent;
  color: #276cf0;
  font-size: 11px;
  padding: 0;
  white-space: nowrap;
}
.overview-link:hover {
  color: #184dba;
  text-decoration: underline;
}
.overview-table-scroll {
  overflow-x: auto;
}
.overview-table {
  width: 100%;
  border-collapse: collapse;
  text-align: left;
  font-size: 11px;
  white-space: nowrap;
}
.overview-table th {
  padding: 10px 9px;
  font-weight: 500;
  background: #eff5ff;
  color: #3f5881;
}
.overview-table th:first-child {
  border-radius: 7px 0 0 0;
}
.overview-table th:last-child {
  border-radius: 0 7px 0 0;
}
.overview-table td {
  padding: 5px 9px;
  border-bottom: 1px solid #edf2fa;
  color: #3f5881;
}
.overview-table tbody tr:last-child td {
  border-bottom: 0;
}
.overview-table tbody tr:hover {
  background: #f9fbff;
}
.event-table {
  table-layout: fixed;
  min-width: 660px;
}
.event-table th:nth-child(1) {
  width: 145px;
}
.event-table th:nth-child(2) {
  width: 80px;
}
.event-table th:nth-child(3) {
  width: 105px;
}
.event-table th:nth-child(5) {
  width: 75px;
}
.event-table th:nth-child(6) {
  width: 48px;
}
.event-description {
  overflow: hidden;
  text-overflow: ellipsis;
}
.demo-event-status {
  display: inline-block;
  padding: 2px 8px;
  font-size: 10px;
  border-radius: 4px;
  background: #ffecef;
  color: #c43a49;
}
.demo-event-status.handled {
  background: #def5ec;
  color: #17815c;
}
.table-note {
  margin-top: 10px;
  font-size: 10px;
  color: var(--overview-muted);
}
.machine-table {
  min-width: 400px;
}
.machine-table td {
  padding-top: 8px;
  padding-bottom: 8px;
}
.machine-table .attention-count {
  color: #d94451;
}
.demo-running,
.machine-running {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 11px;
  white-space: nowrap;
}
.demo-running {
  color: #4b668b;
}
.demo-running i,
.machine-running i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #19b784;
}
.demo-running i {
  box-shadow: 0 0 0 4px #eaf9ef;
}
.demo-event-detail {
  display: grid;
  gap: 15px;
  margin: 20px 0 0;
}
.demo-event-detail div {
  display: grid;
  grid-template-columns: 80px 1fr;
  gap: 15px;
  font-size: 13px;
}
.demo-event-detail dt {
  color: #60769b;
}
.demo-event-detail dd {
  margin: 0;
  color: #18325b;
}
.demo-events-list {
  min-width: 750px;
  margin-top: 18px;
}

/* 窄窗口先合并分析卡片，再将主图与表格改为单列。 */
@media (max-width: 1280px) {
  .metric-card {
    gap: 12px;
    padding: 18px 14px;
  }
  .metric-icon {
    width: 44px;
    height: 44px;
    border-radius: 17px;
  }
  .metric-value {
    flex-wrap: wrap;
    gap: 3px 8px;
  }
  .metric-value strong {
    font-size: 25px;
  }
  .review-content {
    gap: 10px;
  }
  .review-legend li {
    gap: 8px;
    grid-template-columns: minmax(75px, 1fr) auto 42px;
  }
  .overview-secondary-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .reason-card {
    grid-column: 1 / -1;
  }
  .reason-ranking {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 17px 30px;
    margin-bottom: 8px;
  }
}
@media (max-width: 1050px) {
  .overview-toolbar {
    align-items: flex-start;
    flex-direction: column;
    gap: 12px;
  }
  .overview-primary-grid,
  .overview-bottom-grid {
    grid-template-columns: minmax(0, 1fr);
  }
  .overview-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .review-content {
    justify-content: center;
    gap: 35px;
  }
  .review-legend {
    max-width: 290px;
  }
  .metric-value {
    flex-wrap: nowrap;
  }
}
@media (max-width: 680px) {
  .overview-page {
    gap: 12px;
  }
  .overview-filters {
    gap: 8px;
  }
  .demo-date {
    font-size: 11px;
  }
  .overview-metrics {
    gap: 10px;
  }
  .metric-card {
    flex-direction: column;
    gap: 10px;
    padding: 14px;
  }
  .metric-content {
    width: 100%;
  }
  .metric-value {
    flex-wrap: wrap;
  }
  .metric-content p {
    font-size: 10px;
    white-space: normal;
  }
  .overview-secondary-grid {
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
  }
  .reason-ranking {
    grid-template-columns: minmax(0, 1fr);
  }
  .overview-card {
    padding: 14px;
  }
  .overview-card h2 {
    font-size: 15px;
  }
  .review-content {
    gap: 12px;
  }
  .review-legend {
    font-size: 11px;
  }
  .review-legend li {
    gap: 6px;
    grid-template-columns: minmax(68px, 1fr) auto 40px;
  }
  .card-caption {
    font-size: 10px;
  }
  .range-switch button,
  .chart-select,
  .overview-link {
    min-height: 36px;
  }
}
</style>

<style>
/* 数据总览沿用共享外壳，并应用设计图的浅蓝配色。 */
.overview-shell {
  background: #f2f7ff;
}
.overview-shell .sidebar {
  background: #f6f9ff;
  border-color: #e8f0fc;
}
.overview-shell .brand,
.overview-shell .brand-light,
.overview-shell .page-heading h1 {
  color: #16315d;
}
.overview-shell .nav-selection {
  background: #3278f6;
  box-shadow: 0 3px 10px #3278f624;
}
.overview-shell .nav-link.active {
  color: #fff;
}
.overview-shell .nav-active-dot {
  background: #fff;
}
.overview-shell .workspace-chip {
  background: #eaf2ff;
  border-color: #dae7fa;
  color: #5272a1;
}
</style>
