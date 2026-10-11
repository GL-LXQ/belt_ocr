import { afterEach, describe, expect, it } from 'vitest'
import { ElProgress } from 'element-plus'
import { mount } from '@vue/test-utils'
import GpuMemoryStatus from './GpuMemoryStatus.vue'

describe('GpuMemoryStatus', () => {
  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('显示紧凑状态并点击查看显存详情', async () => {
    const wrapper = mount(GpuMemoryStatus, {
      props: { usedGb: 4.8, totalGb: 8, peakGb: 6.4, demo: true },
    })

    expect(wrapper.get('.gpu-memory-status').text()).toContain('GPU 4.8 / 8 GB')
    expect(wrapper.get('.gpu-memory-status').text()).toContain('峰值 6.4 GB')
    expect(wrapper.get('.gpu-memory-demo').text()).toBe('演示')
    await wrapper.get('.gpu-memory-status').trigger('click')
    expect(document.querySelector('.gpu-memory-details')?.textContent).toContain('60%')
    expect(wrapper.findComponent(ElProgress).props('percentage')).toBe(60)
  })

  it('零显存显示零进度', () => {
    const wrapper = mount(GpuMemoryStatus, { props: { usedGb: 0, totalGb: 8 } })

    expect(wrapper.get('.gpu-memory-status').text()).toContain('GPU 0 / 8 GB')
    expect(wrapper.findComponent(ElProgress).props('percentage')).toBe(0)
  })

  it.each([
    ['总容量为零', { usedGb: 4.8, totalGb: 0 }],
    ['总容量不是有限数值', { usedGb: 4.8, totalGb: Number.POSITIVE_INFINITY }],
    ['已用显存不是有限数值', { usedGb: Number.NaN, totalGb: 8 }],
    ['显存数据缺失', {}],
  ])('%s时显示无数据状态', (_label, props) => {
    const wrapper = mount(GpuMemoryStatus, { props })

    expect(wrapper.get('.gpu-memory-status').text()).toContain('GPU --')
    expect(wrapper.findComponent(ElProgress).exists()).toBe(false)
  })

  it('显存超过容量时将进度限制为百分之百', () => {
    const wrapper = mount(GpuMemoryStatus, { props: { usedGb: 9, totalGb: 8 } })

    expect(wrapper.findComponent(ElProgress).props('percentage')).toBe(100)
  })
})
