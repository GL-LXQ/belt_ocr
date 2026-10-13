import { afterEach, describe, expect, it } from 'vitest'
import { ElProgress } from 'element-plus'
import { mount, type VueWrapper } from '@vue/test-utils'
import DiskStatus from './DiskStatus.vue'

// 状态栏和详情浮层各有一条进度条，这里只取状态栏内的那条。
const statusBar = (wrapper: VueWrapper) =>
  wrapper.findAllComponents(ElProgress).find((bar) => bar.classes('status-bar'))!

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

  it('横向显示剩余容量、进度条和使用百分比', async () => {
    const wrapper = mount(DiskStatus, { props: { status } })

    expect(wrapper.get('.disk-status').text()).toContain('磁盘')
    expect(wrapper.get('.status-value').text()).toBe('78.6 GB')
    expect(wrapper.get('.status-percent').text()).toBe('21%')
    expect(statusBar(wrapper).props('percentage')).toBe(21)

    await wrapper.get('.disk-status').trigger('mouseenter')
    expect(document.querySelector('.disk-details')?.textContent).toContain('D:')
    expect(document.querySelector('.disk-details .el-progress')).not.toBeNull()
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
    // 进度条颜色跟随状态，缺失数据时留空。
    const barColor = String(statusBar(wrapper).props('color'))
    if (value === 'normal') expect(barColor).toContain('success')
    if (value === 'warning') expect(barColor).toContain('warning')
    if (value === 'critical') expect(barColor).toContain('danger')
    if (value === 'unavailable') expect(wrapper.get('.status-value').text()).toBe('--')
  })

  it('无效容量不显示异常进度值', async () => {
    const wrapper = mount(DiskStatus, { props: { status: { ...status, total_bytes: 0 } } })

    expect(wrapper.get('.status-value').text()).toBe('--')
    expect(wrapper.get('.status-percent').text()).toBe('--')
    expect(statusBar(wrapper).props('percentage')).toBe(0)

    await wrapper.get('.disk-status').trigger('mouseenter')
    expect(document.querySelector('.disk-details .el-progress')).toBeNull()
  })
})
