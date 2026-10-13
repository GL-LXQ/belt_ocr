import { afterEach, describe, expect, it } from 'vitest'
import { ElProgress } from 'element-plus'
import { mount, type VueWrapper } from '@vue/test-utils'
import GpuMemoryStatus from './GpuMemoryStatus.vue'

// 状态栏和详情浮层各有一条进度条，这里只取状态栏内的那条。
const statusBar = (wrapper: VueWrapper) =>
  wrapper.findAllComponents(ElProgress).find((bar) => bar.classes('status-bar'))!

describe('GpuMemoryStatus', () => {
  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('横向显示用量、进度条和使用率，悬停查看峰值', async () => {
    const wrapper = mount(GpuMemoryStatus, {
      props: { usedGb: 4.8, totalGb: 8, peakGb: 6.4, demo: true },
    })

    expect(wrapper.get('.gpu-memory-status').text()).toContain('GPU 显存')
    expect(wrapper.get('.status-value').text()).toBe('4.8 / 8 GB')
    expect(wrapper.get('.status-percent').text()).toBe('60%')
    expect(statusBar(wrapper).props('percentage')).toBe(60)
    expect(wrapper.get('.gpu-memory-demo').text()).toBe('演示')

    // 峰值不再占用状态栏位置，悬停详情仍然保留。
    await wrapper.get('.gpu-memory-status').trigger('mouseenter')
    expect(document.querySelector('.gpu-memory-details')?.textContent).toContain('6.4 GB')
  })

  it('零显存显示零进度', () => {
    const wrapper = mount(GpuMemoryStatus, { props: { usedGb: 0, totalGb: 8 } })

    expect(wrapper.get('.status-value').text()).toBe('0 / 8 GB')
    expect(statusBar(wrapper).props('percentage')).toBe(0)
  })

  it.each([
    ['总容量为零', { usedGb: 4.8, totalGb: 0 }],
    ['总容量不是有限数值', { usedGb: 4.8, totalGb: Number.POSITIVE_INFINITY }],
    ['已用显存不是有限数值', { usedGb: Number.NaN, totalGb: 8 }],
    ['显存数据缺失', {}],
  ])('%s时显示无数据状态和空进度条', (_label, props) => {
    const wrapper = mount(GpuMemoryStatus, { props })

    expect(wrapper.get('.status-value').text()).toBe('--')
    expect(wrapper.get('.status-percent').text()).toBe('--')
    expect(statusBar(wrapper).props('percentage')).toBe(0)
  })

  it('显存超过容量时将进度限制为百分之百', () => {
    const wrapper = mount(GpuMemoryStatus, { props: { usedGb: 9, totalGb: 8 } })

    expect(statusBar(wrapper).props('percentage')).toBe(100)
  })
})
