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

    // 用真实控件依次切换时间范围，再返回今日。
    for (const period of ['today', 'week', 'month', 'today'] as OverviewPeriod[]) {
      const periodLabel = { today: '今日', week: '本周', month: '本月' }[period]
      const periodControl = wrapper
        .findAll('.el-segmented__item')
        .find((control) => control.text() === periodLabel)!
      await periodControl.get('input').setValue()
      const summary = summarizeOverviewDemo(samples, period, referenceTime)
      expect(wrapper.get('[data-metric="cycles"] .metric-number').text()).toBe(
        `${numberFormatter.format(summary.cycleCount)}轮`,
      )
      expect(wrapper.get('[data-metric="passed"] .metric-number').text()).toBe(
        `${numberFormatter.format(summary.passedBeltCount)}条`,
      )
      expect(wrapper.get('[data-metric="failed"] .metric-number').text()).toBe(
        `${numberFormatter.format(summary.failedBeltCount)}条`,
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
      const failureSeries = charts[3].props('option').series as PieSeriesOption[]
      expect(trendSeries[0].data).toEqual(summary.trend.map((bucket) => bucket.cycleCount))
      expect(statusSeries[0].data).toMatchObject([
        { value: summary.passedBeltCount },
        { value: summary.failedBeltCount },
      ])
      expect(volumeSeries[0].data).toMatchObject(
        summary.machines.map((machine) => ({ value: machine.cycleCount })),
      )
      expect(failureSeries[0].data).toMatchObject(
        summary.machines.map((machine) => ({ name: machine.name, value: machine.failedBeltCount })),
      )

      // 图例对应环形图的数量和已判定总数。
      expect(wrapper.findAll('.donut-center strong').map((element) => element.text())).toEqual([
        numberFormatter.format(summary.judgedBeltCount),
        numberFormatter.format(summary.failedBeltCount),
      ])
      expect(wrapper.get('.distribution-note').text()).toContain(
        numberFormatter.format(summary.unjudgedBeltCount),
      )
      expect(wrapper.findAll('.machine-legend li')).toHaveLength(6)
    }
    expect(wrapper.get('.overview-date').text()).toBe('2026年10月8日')
  })

  it('明确显示演示来源，页面本身不请求服务或真实检测数据', () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    wrapper = mount(OverviewView, { global: { stubs: { OverviewChart: true } } })
    expect(wrapper.get('.demo-tag').text()).toBe('演示数据')
    expect(wrapper.get('.overview-footnote').text()).toContain('非现场实测')
    expect(wrapper.get('.overview-footnote').text()).toContain('演示快照')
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
    expect(wrapper.get('[data-metric="cycles"] .metric-number').text()).toBe('0轮')
    expect(wrapper.get('[data-metric="rate"] .metric-number').text()).toBe('—')
    expect(wrapper.findAll('.empty-donut')).toHaveLength(2)
    expect(
      wrapper
        .findAll('.distribution-legend li > span:last-child')
        .every((element) => element.text() === '—'),
    ).toBe(true)
    expect(wrapper.text()).not.toContain('NaN')
  })
})
