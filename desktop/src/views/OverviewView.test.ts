import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import type { BarSeriesOption, LineSeriesOption, PieSeriesOption } from 'echarts/charts'
import OverviewView from './OverviewView.vue'
import OverviewChart from '../components/OverviewChart.vue'
import {
  createOverviewDemoSamples,
  summarizeOverviewDemo,
  type OverviewPeriod,
} from '../lib/overviewDemo'

const referenceTime = new Date(2026, 9, 8, 18, 30)
let wrapper: VueWrapper | undefined

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(referenceTime)
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.useRealTimers()
})

describe('数据总览页面交互', () => {
  it('通过真实时间切换控件同步更新四张卡片与四个图表', async () => {
    wrapper = mount(OverviewView, { global: { stubs: { OverviewChart: true } } })
    const samples = createOverviewDemoSamples(referenceTime)
    const numberFormatter = new Intl.NumberFormat('zh-CN')
    expect(wrapper.findAll('.overview-metric h2').map((heading) => heading.text())).toEqual([
      '检测总数',
      '频率合格',
      '频率不合格',
      '频率合格率',
    ])

    // 用真实控件依次切换时间范围，再返回今日。
    for (const period of ['today', 'week', 'month', 'today'] as OverviewPeriod[]) {
      const periodLabel = { today: '今日', week: '本周', month: '本月' }[period]
      const periodControl = wrapper
        .findAll('.el-segmented__item')
        .find((control) => control.text() === periodLabel)!
      await periodControl.get('input').setValue()
      const summary = summarizeOverviewDemo(samples, period, referenceTime)
      expect(wrapper.get('[data-metric="cycles"] .metric-number').text()).toBe(
        numberFormatter.format(summary.cycleCount),
      )
      expect(wrapper.get('[data-metric="passed"] .metric-number').text()).toBe(
        numberFormatter.format(summary.passedBeltCount),
      )
      expect(wrapper.get('[data-metric="failed"] .metric-number').text()).toBe(
        numberFormatter.format(summary.failedBeltCount),
      )
      expect(wrapper.get('[data-metric="rate"] .metric-number').text()).toBe(
        `${summary.passRate!.toFixed(1)}%`,
      )
      expect(wrapper.get('.chart-badge').text()).toBe(
        period === 'today' ? '按小时统计' : '按天统计',
      )

      // 四张图表接收与卡片相同的统计数据。
      const charts = wrapper.findAllComponents(OverviewChart)
      expect(charts).toHaveLength(4)
      const trendSeries = charts[0].props('option').series as LineSeriesOption[]
      const statusSeries = charts[1].props('option').series as PieSeriesOption[]
      const volumeSeries = charts[2].props('option').series as BarSeriesOption[]
      const failureSeries = charts[3].props('option').series as BarSeriesOption[]
      expect(trendSeries[0].data).toEqual(summary.trend.map((bucket) => bucket.cycleCount))
      expect(statusSeries[0].data).toMatchObject([
        { value: summary.passedBeltCount },
        { value: summary.failedBeltCount },
      ])
      const statusTooltip = charts[1].props('option').tooltip as {
        valueFormatter: (value: number) => string
      }
      for (const count of [summary.passedBeltCount, summary.failedBeltCount]) {
        expect(statusTooltip.valueFormatter(count)).toBe(
          `${numberFormatter.format(count)} · ${((count / summary.judgedBeltCount) * 100).toFixed(1)}%`,
        )
      }
      expect(volumeSeries[0].data).toMatchObject(
        summary.machines.map((machine) => ({ value: machine.cycleCount })),
      )
      expect(failureSeries[0].type).toBe('bar')
      expect(failureSeries[0].data).toEqual(
        summary.machines.map((machine) => machine.failedBeltCount),
      )
      expect(charts[3].props('option').xAxis).toMatchObject({
        data: summary.machines.map((machine) => machine.name),
      })

      // 图例对应环形图的数量和已判定总数。
      expect(wrapper.findAll('.donut-center strong').map((element) => element.text())).toEqual([
        numberFormatter.format(summary.judgedBeltCount),
      ])
      expect(wrapper.get('.distribution-note').text()).toContain(
        numberFormatter.format(summary.unjudgedBeltCount),
      )

      // 卡片、图表名称与提示不追加单位或内部术语。
      expect(wrapper.text()).not.toMatch(/周期|轮|条|单位/)
      for (const chart of charts) {
        expect(chart.props('label')).not.toMatch(/周期|轮|条/)
        expect(JSON.stringify(chart.props('option'))).not.toMatch(/周期|轮|条/)
      }
    }
    expect(wrapper.get('.overview-date').text()).toBe('2026年10月8日')
  })

  it('明确显示演示来源，页面本身不请求服务或真实检测数据', () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    wrapper = mount(OverviewView, { global: { stubs: { OverviewChart: true } } })
    expect(wrapper.get('.demo-tag').text()).toBe('演示数据')
    expect(wrapper.text().match(/演示数据/g)).toHaveLength(1)
    expect(wrapper.find('.overview-footnote').exists()).toBe(false)
    expect(fetchSpy).not.toHaveBeenCalled()
  })

  it('跨年本周日期分别展示起止年份', async () => {
    vi.setSystemTime(new Date(2027, 0, 1, 18))
    wrapper = mount(OverviewView, { global: { stubs: { OverviewChart: true } } })
    const weekControl = wrapper
      .findAll('.el-segmented__item')
      .find((control) => control.text() === '本周')!
    await weekControl.get('input').setValue()
    expect(wrapper.get('.overview-date').text()).toBe('2026年12月28日 — 2027年1月1日')
  })

  it('当日尚无检测时展示空分布，合格率不伪造为零或百分之百', () => {
    vi.setSystemTime(new Date(2026, 9, 8))
    wrapper = mount(OverviewView, { global: { stubs: { OverviewChart: true } } })
    expect(wrapper.get('[data-metric="cycles"] .metric-number').text()).toBe('0')
    expect(wrapper.get('[data-metric="passed"] .metric-number').text()).toBe('0')
    expect(wrapper.get('[data-metric="failed"] .metric-number').text()).toBe('0')
    expect(wrapper.get('[data-metric="rate"] .metric-number').text()).toBe('—')
    expect(wrapper.findAll('.empty-donut')).toHaveLength(1)
    const charts = wrapper.findAllComponents(OverviewChart)
    expect(charts).toHaveLength(3)
    expect(charts[2].props('option').series).toMatchObject([
      { type: 'bar', data: [0, 0, 0, 0, 0, 0] },
    ])
    expect(
      wrapper
        .findAll('.distribution-legend li > span:last-child')
        .every((element) => element.text() === '—'),
    ).toBe(true)
    expect(wrapper.text()).not.toContain('NaN')
  })
})
