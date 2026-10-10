import { describe, expect, it } from 'vitest'
import { ElProgress } from 'element-plus'
import { mount } from '@vue/test-utils'
import GpuMemoryStatus from './GpuMemoryStatus.vue'

describe('GpuMemoryStatus', () => {
  it('格式化显存值并计算占用百分比', () => {
    const wrapper = mount(GpuMemoryStatus, {
      props: { usedGb: 4.8, totalGb: 8, peakGb: 6.4, demo: true },
    })

    expect(wrapper.get('.gpu-memory-title').text()).toContain('GPU 显存')
    expect(wrapper.get('.gpu-memory-demo').text()).toBe('演示')
    expect(wrapper.get('.gpu-memory-value').text()).toBe('4.8 / 8 GB')
    expect(wrapper.get('.gpu-memory-percentage').text()).toBe('60%')
    expect(wrapper.get('.gpu-memory-peak').text()).toContain('6.4 GB')
    expect(wrapper.findComponent(ElProgress).props('percentage')).toBe(60)
  })

  it('零显存显示零进度', () => {
    const wrapper = mount(GpuMemoryStatus, {
      props: { usedGb: 0, totalGb: 8 },
    })

    expect(wrapper.get('.gpu-memory-value').text()).toBe('0 / 8 GB')
    expect(wrapper.get('.gpu-memory-percentage').text()).toBe('0%')
    expect(wrapper.findComponent(ElProgress).props('percentage')).toBe(0)
  })

  it.each([
    ['总容量为零', { usedGb: 4.8, totalGb: 0 }],
    ['总容量不是有限数值', { usedGb: 4.8, totalGb: Number.POSITIVE_INFINITY }],
    ['已用显存不是有限数值', { usedGb: Number.NaN, totalGb: 8 }],
    ['显存数据缺失', {}],
  ])('%s时显示无数据状态', (_label, props) => {
    const wrapper = mount(GpuMemoryStatus, { props })

    expect(wrapper.get('.gpu-memory-value').text()).toBe('--')
    expect(wrapper.get('.gpu-memory-percentage').text()).toBe('--')
    expect(wrapper.get('.gpu-memory-peak').text()).toContain('--')
    expect(wrapper.findComponent(ElProgress).exists()).toBe(false)
  })

  it('显存超过容量时将进度限制为百分之百', () => {
    const wrapper = mount(GpuMemoryStatus, {
      props: { usedGb: 9, totalGb: 8 },
    })

    expect(wrapper.get('.gpu-memory-percentage').text()).toBe('100%')
    expect(wrapper.findComponent(ElProgress).props('percentage')).toBe(100)
  })
})
