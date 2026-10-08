import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, nextTick, ref } from 'vue'
import { mount, type VueWrapper } from '@vue/test-utils'
import { getInstanceByDom } from 'echarts/core'
import type { EChartsOption } from 'echarts'
import OverviewChart from './OverviewChart.vue'

let wrapper: VueWrapper | undefined
let containerWidth = 600
let containerHeight = 232
let resizeCallback: ResizeObserverCallback
const observeMock = vi.fn()
const disconnectMock = vi.fn()
const chartOption: EChartsOption = {
  xAxis: { type: 'category', data: ['08:00', '09:00'] },
  yAxis: { type: 'value' },
  series: [{ type: 'line', data: [10, 20] }],
}

beforeEach(() => {
  // 提供浏览器布局和文字测量接口，保留真实 ECharts 渲染。
  containerWidth = 600
  containerHeight = 232
  observeMock.mockClear()
  disconnectMock.mockClear()
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(() => containerWidth)
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockImplementation(() => containerHeight)
  vi.spyOn(window, 'matchMedia').mockReturnValue({ matches: false } as MediaQueryList)
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    measureText: (content: string) => ({ width: content.length * 7 }),
  } as CanvasRenderingContext2D)

  // 记录尺寸观察器，测试可直接触发容器变化。
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(callback: ResizeObserverCallback) {
        resizeCallback = callback
      }
      observe = observeMock
      disconnect = disconnectMock
      unobserve = vi.fn()
    },
  )
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  vi.unstubAllGlobals()
})

describe('数据总览图表生命周期', () => {
  it('真实 SVG 图表接收新配置，销毁后释放实例和观察器', async () => {
    wrapper = mount(OverviewChart, {
      attachTo: document.body,
      props: { option: chartOption, label: '检测量趋势' },
    })
    const element = wrapper.element as HTMLElement
    const chart = getInstanceByDom(element)!
    expect(chart).toBeDefined()
    expect(wrapper.find('svg').exists()).toBe(true)
    expect(wrapper.attributes('aria-label')).toContain('检测量趋势')
    expect(observeMock).toHaveBeenCalledWith(element)

    // 修改输入配置，确认真实图表读取新的检测轮数。
    const updatedOption: EChartsOption = {
      ...chartOption,
      series: [{ type: 'line', data: [30, 40] }],
    }
    await wrapper.setProps({ option: updatedOption })
    expect(chart.getOption().series).toMatchObject([{ data: [30, 40] }])
    wrapper.unmount()
    wrapper = undefined
    expect(chart.isDisposed()).toBe(true)
    expect(getInstanceByDom(element)).toBeUndefined()
    expect(disconnectMock).toHaveBeenCalled()
  })

  it('缓存页离开时停止观察，返回后保留实例并恢复尺寸监听', async () => {
    const visible = ref(true)
    const host = defineComponent({
      components: { OverviewChart },
      setup: () => ({ visible, chartOption }),
      template:
        '<KeepAlive><OverviewChart v-if="visible" :option="chartOption" label="检测量趋势" /></KeepAlive>',
    })
    wrapper = mount(host, { attachTo: document.body })
    const element = wrapper.getComponent(OverviewChart).element as HTMLElement
    const chart = getInstanceByDom(element)!

    // 离开缓存页面时保留图表数据并停止监听尺寸。
    visible.value = false
    await nextTick()
    expect(disconnectMock).toHaveBeenCalled()
    expect(chart.isDisposed()).toBeFalsy()
    const previousObservationCount = observeMock.mock.calls.length

    // 返回页面后重新监听容器，继续使用原图表实例。
    visible.value = true
    await nextTick()
    expect(getInstanceByDom(element)).toBe(chart)
    expect(observeMock.mock.calls.length).toBeGreaterThan(previousObservationCount)
    expect(chart.getOption().series).toMatchObject([{ data: [10, 20] }])
  })

  it('等待隐藏容器显示后创建图表，并遵循减少运动设置', () => {
    containerWidth = 0
    vi.spyOn(window, 'matchMedia').mockReturnValue({ matches: true } as MediaQueryList)
    wrapper = mount(OverviewChart, { props: { option: chartOption, label: '检测量趋势' } })
    const element = wrapper.element as HTMLElement
    expect(getInstanceByDom(element)).toBeUndefined()

    // 容器显示后触发观察器，图表读取配置并关闭动画。
    containerWidth = 600
    resizeCallback([], {} as ResizeObserver)
    const chart = getInstanceByDom(element)!
    expect(chart).toBeDefined()
    expect(chart.getOption().animation).toBe(false)
    expect(chart.getOption().series).toMatchObject([{ data: [10, 20] }])
  })
})
