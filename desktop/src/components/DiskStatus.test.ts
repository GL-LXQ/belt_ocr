import { afterEach, describe, expect, it } from 'vitest'
import { ElProgress } from 'element-plus'
import { mount } from '@vue/test-utils'
import DiskStatus from './DiskStatus.vue'

const status = {
  available: true,
  volume: 'D:',
  total_bytes: 100_000_000_000,
  used_bytes: 21_400_000_000,
  free_bytes: 78_600_000_000,
  status: 'normal' as const,
}

describe('DiskStatus', () => {
  afterEach(() => {
    document.body.innerHTML = ''
  })

  it('显示剩余容量并在详情中计算使用百分比', async () => {
    const wrapper = mount(DiskStatus, { props: { status } })

    expect(wrapper.get('.disk-status').text()).toContain('78.6 GB')
    await wrapper.get('.disk-status').trigger('click')
    expect(document.querySelector('.disk-details')?.textContent).toContain('D:')
    expect(document.querySelector('.disk-details .el-progress')).not.toBeNull()
    expect(wrapper.findComponent(ElProgress).props('percentage')).toBe(21)
  })

  it.each(['normal', 'warning', 'critical', 'unavailable'] as const)('显示 %s 状态', (value) => {
    const wrapper = mount(DiskStatus, {
      props: {
        status:
          value === 'unavailable'
            ? { ...status, available: false, status: value }
            : { ...status, status: value },
      },
    })
    expect(wrapper.get('.disk-status').element).toBeTruthy()
    if (value === 'unavailable') expect(wrapper.get('.disk-status').text()).toContain('磁盘状态未知')
  })

  it('无效容量不显示异常进度值', async () => {
    const wrapper = mount(DiskStatus, { props: { status: { ...status, total_bytes: 0 } } })
    expect(wrapper.get('.disk-status').text()).toContain('磁盘状态未知')
    await wrapper.get('.disk-status').trigger('click')
    expect(document.querySelector('.disk-details .el-progress')).toBeNull()
  })
})
