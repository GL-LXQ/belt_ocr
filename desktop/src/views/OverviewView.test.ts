import { defineComponent, h, KeepAlive, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import OverviewView from './OverviewView.vue'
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

describe('暗棚 3D 空间数据总览页面交互', () => {
  it('通过时间周期和机台范围控件同步更新三联光学总览指标', async () => {
    wrapper = mount(OverviewView)
    const samples = createOverviewDemoSamples(referenceTime)
    const numberFormatter = new Intl.NumberFormat('zh-CN')

    // 确认顶部固定三台机入口与精简控制项（仅保留巡屏和大屏，不含暗棚/暂停切换）。
    expect(wrapper.findAll('.scope-btn').map((btn) => btn.text())).toEqual([
      '全产线',
      '1号机',
      '2号机',
      '3号机',
    ])
    expect(wrapper.findAll('.ctrl-btn').map((btn) => btn.text())).toEqual(['巡屏', '大屏'])
    expect(wrapper.text()).not.toContain('日光棚')
    expect(wrapper.text()).not.toContain('暗棚')

    // 依次切换今日、本周、本月并核对核心汇总数值与趋势标题。
    for (const period of ['today', 'week', 'month', 'today'] as OverviewPeriod[]) {
      await wrapper.get(`[data-period="${period}"]`).trigger('click')
      const summary = summarizeOverviewDemo(samples, period, referenceTime)
      expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe(
        numberFormatter.format(summary.cycleCount),
      )
      expect(wrapper.get('[data-metric="passed"] .metric-value').text()).toBe(
        numberFormatter.format(summary.passedBeltCount),
      )
      expect(wrapper.get('[data-metric="failed"] .metric-value').text()).toBe(
        numberFormatter.format(summary.failedBeltCount),
      )
      expect(wrapper.get('[data-metric="rate"] .metric-value').text()).toBe(
        `${summary.passRate!.toFixed(1)}%`,
      )
    }
    expect(wrapper.get('.hud-date').text()).toBe('2026年10月8日')

    // 点击单台机台按钮切换聚焦范围，指标同步缩小到单机统计。
    await wrapper.get('[data-focus="2"]').trigger('click')
    const machine2Summary = summarizeOverviewDemo(samples, 'today', referenceTime, 2)
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe(
      numberFormatter.format(machine2Summary.cycleCount),
    )
    expect(wrapper.get('.meta-pill').text()).toBe('2号机')
  })

  it('明确显示演示来源，页面本身不请求服务或真实检测数据', () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch')
    wrapper = mount(OverviewView)
    expect(wrapper.get('.demo-tag').text()).toBe('演示数据')
    expect(wrapper.text().match(/演示数据/g)).toHaveLength(1)
    expect(fetchSpy).not.toHaveBeenCalled()
  })

  it('巡屏与大屏控制按钮可正常切换状态，大屏模式下展开覆盖视口', async () => {
    wrapper = mount(OverviewView)
    const tourBtn = wrapper.get('[data-control="tour"]')
    const warRoomBtn = wrapper.get('[data-control="warroom"]')

    expect(tourBtn.attributes('aria-pressed')).toBe('false')
    await tourBtn.trigger('click')
    expect(tourBtn.attributes('aria-pressed')).toBe('true')
    expect(tourBtn.text()).toBe('巡屏中')
    expect(wrapper.get('.overview-stage').classes()).toContain('is-touring')

    await warRoomBtn.trigger('click')
    expect(warRoomBtn.attributes('aria-pressed')).toBe('true')
    expect(warRoomBtn.text()).toBe('退出大屏')
    expect(wrapper.get('.overview-stage').classes()).toContain('is-war-room')
  })

  it('跨年本周日期分别展示起止年份', async () => {
    vi.setSystemTime(new Date(2027, 0, 1, 18))
    wrapper = mount(OverviewView)
    await wrapper.get('[data-period="week"]').trigger('click')
    expect(wrapper.get('.hud-date').text()).toBe('2026年12月28日 — 2027年1月1日')
  })

  it('当日尚无检测时合格率展示短横线，不伪造为零或 NaN', () => {
    vi.setSystemTime(new Date(2026, 9, 8, 0, 0, 0))
    wrapper = mount(OverviewView)
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="passed"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="failed"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="rate"] .metric-value').text()).toBe('—')
    expect(wrapper.text()).not.toContain('NaN')
  })

  it('在 KeepAlive 缓存切走与切回时稳定暂停与恢复且不抛错', async () => {
    const visible = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (visible.value ? h(OverviewView) : null) })
      },
    })
    wrapper = mount(Host)
    expect(wrapper.findComponent(OverviewView).exists()).toBe(true)

    visible.value = false
    await wrapper.vm.$nextTick()
    visible.value = true
    await wrapper.vm.$nextTick()
    expect(wrapper.findComponent(OverviewView).exists()).toBe(true)
  })
})
