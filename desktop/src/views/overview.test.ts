import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import OverviewView from './OverviewView.vue'
import OverviewChart from '../components/OverviewChart.vue'

let wrapper: VueWrapper
const fetchMock = vi.fn()

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock)
  fetchMock.mockClear()
  wrapper = mount(OverviewView, { attachTo: document.body })
})
afterEach(() => {
  wrapper.unmount()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('数据总览静态页面', () => {
  it('渲染真实 SVG 图表、统一演示日期和核心指标', () => {
    expect(wrapper.get('.demo-date').text()).toBe('2024-12-25')
    expect(wrapper.get('[data-metric="cycles"] strong').text()).toBe('1,284')
    expect(wrapper.get('[data-metric="no-review"] strong').text()).toBe('1,236')
    expect(wrapper.get('[data-metric="pending"] strong').text()).toBe('32')
    expect(wrapper.get('[data-metric="events"] strong').text()).toBe('18')
    expect(wrapper.findAllComponents(OverviewChart)).toHaveLength(3)
    expect(wrapper.get('.cycle-trend-card svg path[fill="none"]').attributes('d')).toContain('L')
    expect(wrapper.findAll('.review-donut circle[stroke-dasharray]')).toHaveLength(3)
    expect(wrapper.findAll('.machine-table tbody tr')).toHaveLength(4)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('切换本周与本月时同步更新卡片、趋势、原因和异常样例', async () => {
    await wrapper.get('.range-switch button:nth-child(2)').trigger('click')
    expect(wrapper.get('[data-metric="cycles"] strong').text()).toBe('3,512')
    expect(wrapper.get('.range-switch button:nth-child(2)').attributes('aria-pressed')).toBe('true')
    expect(wrapper.findAllComponents(OverviewChart)[0].props('labels')).toEqual([
      '12-23',
      '12-24',
      '12-25',
    ])
    expect(wrapper.get('.table-note').text()).toContain('2024-12-23 至 2024-12-25')
    expect(wrapper.get('[aria-label="异常趋势统计粒度"]').element).toHaveProperty('value', 'day')

    // 本月使用七天粒度，原因与汇总同步变化。
    await wrapper.get('.range-switch button:nth-child(3)').trigger('click')
    expect(wrapper.get('[data-metric="cycles"] strong').text()).toBe('25,756')
    expect(wrapper.get('[data-metric="events"] strong').text()).toBe('106')
    expect(wrapper.get('.reason-ranking li strong').text()).toBe('42')
    expect(wrapper.get('[aria-label="异常趋势统计粒度"]').element).toHaveProperty('value', 'week')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('机器筛选同步应用到卡片、圆环、各图表和两张表格', async () => {
    await wrapper.get('[aria-label="统计机器"]').setValue('machine-3')
    expect(wrapper.get('[data-metric="cycles"] strong').text()).toBe('412')
    expect(wrapper.get('[data-metric="pending"] strong').text()).toBe('12')
    expect(wrapper.get('.donut-total').text()).toBe('412')
    expect(wrapper.findAll('.machine-table tbody tr')).toHaveLength(1)
    expect(wrapper.findAll('.event-table tbody tr')).toHaveLength(2)
    expect(wrapper.findAllComponents(OverviewChart)[1].props('series')[0].values).toEqual([412])

    // 图表局部指标沿用机器筛选。
    await wrapper.get('[aria-label="机器检测量指标"]').setValue('pendingReviewCount')
    expect(wrapper.findAllComponents(OverviewChart)[1].props('series')[0].values).toEqual([12])
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('月度事件粒度切换保留异常总数，回到今天恢复可用粒度', async () => {
    await wrapper.get('.range-switch button:nth-child(3)').trigger('click')
    const eventChart = wrapper.findAllComponents(OverviewChart)[2]
    expect(eventChart.props('labels')).toHaveLength(4)
    await wrapper.get('[aria-label="异常趋势统计粒度"]').setValue('day')
    expect(eventChart.props('labels')).toHaveLength(25)
    expect(
      eventChart.props('series')[0].values.reduce((sum: number, count: number) => sum + count, 0),
    ).toBe(106)

    // 日范围显示六个四小时时段。
    await wrapper.get('.range-switch button:nth-child(1)').trigger('click')
    expect(eventChart.props('labels')).toHaveLength(6)
    expect(wrapper.get('[aria-label="异常趋势统计粒度"]').element).toHaveProperty('value', 'hour')

    // 日范围也可合并为全天数量。
    await wrapper.get('[aria-label="异常趋势统计粒度"]').setValue('day')
    expect(eventChart.props('labels')).toEqual(['12-25'])
    expect(eventChart.props('series')[0].values).toEqual([18])
  })

  it('异常详情和全部样例只读取固定演示记录', async () => {
    await wrapper.get('[aria-label="查看演示异常 DEMO-018"]').trigger('click')
    await flushPromises()
    let dialog = new DOMWrapper(document.body).get('[role="dialog"]')
    expect(dialog.text()).toContain('演示异常详情')
    expect(dialog.text()).toContain('DEMO-018')
    expect(dialog.text()).toContain('号码识别失败，图像模糊')
    await dialog.get('[aria-label="关闭对话框"]').trigger('click')
    await flushPromises()

    // 本月样例列表保留当前机器筛选。
    await wrapper.get('.range-switch button:nth-child(3)').trigger('click')
    await wrapper.get('[aria-label="统计机器"]').setValue('machine-3')
    await wrapper.get('.recent-events-card .overview-card-heading button').trigger('click')
    await flushPromises()
    dialog = new DOMWrapper(document.body).get('[role="dialog"][data-state="open"]')
    expect(dialog.text()).toContain('本月 · 3号皮带机 · 共 3 条演示样例')
    expect(dialog.findAll('tbody tr')).toHaveLength(3)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('图表支持键盘查看数量，筛选变化后清除旧提示', async () => {
    const chart = wrapper.findAllComponents(OverviewChart)[0]
    await chart.get('rect[tabindex="0"]').trigger('focus')
    expect(chart.get('[role="status"]').text()).toContain('00:00')
    expect(chart.get('[role="status"]').text()).toContain('周期数')
    await wrapper.get('.range-switch button:nth-child(2)').trigger('click')
    expect(chart.find('[role="status"]').exists()).toBe(false)
  })
})
