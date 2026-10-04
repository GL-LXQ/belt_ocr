import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { api } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Configuration, Machine, Snapshot } from '../lib/types'
import ConfigurationView from './ConfigurationView.vue'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const settings: Configuration = {
  camera_exposure_time_us: 1200,
  camera_gain: null,
  camera_line_selector: null,
  camera_line_mode: null,
  camera_line_source: null,
  camera_strobe_enabled: null,
  modbus_serial_port: 'COM3',
  modbus_baudrate: 9600,
  modbus_unit_id: 1,
  minimum_frequency_hz: 10,
  maximum_frequency_hz: 100,
  ocr_lock_wait_timeout_ms: 1000,
  ocr_result_timeout_ms: 5000,
  max_cycle_open_ms: 15000,
  io_machine_channels: { '1': 0, '88': 7 },
  database_path: '/private/measurements.db',
  deployment_option: '由部署环境管理',
}
const machines: Machine[] = [
  {
    id: 1,
    machine_name: '一号机 · 连续生产线采集位置',
    camera_serial: 'CAM-1',
    frequency_meter_serial: 'FREQ-1',
    enabled: true,
    remark: '',
  },
  {
    id: 2,
    machine_name: '二号机',
    camera_serial: 'CAM-2',
    frequency_meter_serial: 'FREQ-2',
    enabled: true,
    remark: '',
  },
]
let wrapper: VueWrapper | undefined

/**
 * 按原页面按钮文字获取操作。
 * Args:
 *   label: 按钮的完整文字。
 * Returns:
 *   DOMWrapper // 对应按钮的测试包装器
 */
function getButton(label: string) {
  const button = wrapper!.findAll('button').find((candidate) => candidate.text() === label)
  if (!button) throw new Error(`找不到按钮：${label}`)
  return button
}

beforeEach(() => {
  runtime.value = null
  vi.mocked(api).mockReset()
  vi.mocked(api).mockImplementation(async (path) => {
    if (path === '/machines') return { machines }
    return { settings: structuredClone(settings), revision: 'revision-1' }
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('系统配置分区布局', () => {
  it('保留全部编辑项、原有分区与可访问标签，只折叠只读参数', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 所有分区共用一个设置面板，标题在字段之前，字段顺序与名称不变。
    const sections = wrapper.findAll('section.configuration-section')
    expect(wrapper.findAll('.panel')).toHaveLength(1)
    expect(wrapper.get('form.configuration-panel').findAll('section')).toHaveLength(5)
    expect(sections.map((section) => section.get('h2').text())).toEqual([
      '相机采集',
      'IO 通信',
      '频率采集',
      '识别与周期',
      '机器与 DI 通道',
    ])
    expect(sections.slice(0, 4).map((section) => section.findAll('.field-label').length)).toEqual([
      6, 3, 2, 3,
    ])
    for (const section of sections) {
      expect(section.element.firstElementChild?.classList.contains('configuration-heading')).toBe(
        true,
      )
    }
    for (const label of wrapper.findAll('.field-label')) {
      expect(label.attributes('for')).toBe(label.get('input, select').attributes('id'))
      expect(label.get('.field-name').text()).not.toBe('')
      expect(label.element.firstElementChild?.classList.contains('field-name')).toBe(true)
    }
    expect(wrapper.findAll('.config-icon')).toHaveLength(0)

    // 频率上下限相邻且保留各自的输入标签，增益不添加未经确认的单位。
    expect(sections[2]!.findAll('input').map((input) => input.attributes('id'))).toEqual([
      'minimum_frequency_hz',
      'maximum_frequency_hz',
    ])
    expect(wrapper.get('label[for="camera_gain"]').find('.has-unit').exists()).toBe(false)

    // 单位与设备说明留在对应输入旁，说明可由输入读取。
    expect(wrapper.get('label[for="camera_exposure_time_us"] .has-unit').text()).toBe('μs')
    expect(wrapper.get('label[for="modbus_baudrate"] .has-unit').text()).toBe('bps')
    expect(wrapper.get('#camera_line_selector').attributes('aria-describedby')).toBe(
      'camera_line_selector-hint',
    )
    expect(wrapper.get('#camera_line_selector-hint').text()).toContain('以设备实际可用值为准')
    expect(wrapper.get('#camera_line_selector').attributes('title')).toBe('沿用设备设置')

    // 部署参数始终保留为只读，主要编辑项不放入折叠区域。
    expect(wrapper.findAll('details')).toHaveLength(1)
    expect(wrapper.get('details').attributes('open')).toBeUndefined()
    expect(wrapper.get('details').find('input, select').exists()).toBe(false)
    expect(wrapper.get('details').text()).toContain('/private/measurements.db')
    expect(wrapper.get('details').text()).toContain('deployment_option')
    expect(wrapper.get('form.configuration-panel').find('.configuration-footer').exists()).toBe(
      true,
    )
  })

  it('同步、草稿和校验反馈只集中在底部操作区，原有按钮保持完整', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const footer = wrapper.get('.configuration-footer')
    expect(wrapper.get('.page-intro').find('.badge').exists()).toBe(false)
    expect(wrapper.findAll('.badge')).toHaveLength(1)
    expect(footer.get('.configuration-messages').text()).toBe('已与配置同步')
    expect(footer.findAll('button').map((button) => button.text())).toEqual([
      '重新读取',
      '校验配置',
      '保存配置',
    ])

    // 校验不会保存草稿，结果与未保存状态保留在同一个操作区。
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    expect(footer.get('.configuration-messages').text()).toBe('有未保存修改')
    await getButton('校验配置').trigger('click')
    await flushPromises()
    expect(footer.get('.badge').text()).toBe('有未保存修改')
    expect(footer.get('[role="status"]').text()).toBe('配置校验通过，尚未写入文件。')
    expect(getButton('保存配置').attributes('disabled')).toBeUndefined()
  })

  it('频闪保持三态，校验仍只提交原有可编辑字段', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const strobe = wrapper.get<HTMLSelectElement>('#camera_strobe_enabled')
    expect(strobe.element.value).toBe('')
    expect(strobe.findAll('option').map((option) => option.text())).toEqual([
      '沿用设备设置',
      '开启',
      '关闭',
    ])

    // 三种选项分别保留布尔值和空值，不改变配置契约。
    for (const [option, expected] of [
      ['true', true],
      ['false', false],
      ['', null],
    ] as const) {
      await strobe.setValue(option)
      await getButton('校验配置').trigger('click')
      await flushPromises()
      const validation = vi.mocked(api).mock.calls.at(-1)!
      expect(validation[0]).toBe('/configuration/validate')
      const body = JSON.parse(validation[1]!.body as string)
      expect(body.settings.camera_strobe_enabled).toBe(expected)
      expect(body.settings).not.toHaveProperty('database_path')
      expect(body.settings).not.toHaveProperty('deployment_option')
      expect(body).not.toHaveProperty('revision')
    }
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
  })

  it('机器通道保留长名称、新机器空绑定与已移除机器的原绑定', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.findAll('.channel-row')).toHaveLength(3)
    expect(wrapper.get('.channel-identity').text()).toContain(machines[0]!.machine_name)
    expect(wrapper.get('.channel-identity').attributes('title')).toBe('机器 1')
    expect(wrapper.get('.channel-row').find('small').exists()).toBe(false)
    expect(wrapper.text()).toContain('保留绑定 · 机器 88')
    expect(wrapper.get<HTMLInputElement>('[aria-label="机器 1 DI 通道"]').element.value).toBe('0')
    expect(wrapper.get<HTMLInputElement>('[aria-label="机器 2 DI 通道"]').element.value).toBe('')
    expect(wrapper.get<HTMLInputElement>('[aria-label="机器 88 DI 通道"]').element.value).toBe('7')

    // 修改新增机器的绑定时保留其他通道，尤其是当前机器列表以外的绑定。
    await wrapper.get('[aria-label="机器 2 DI 通道"]').setValue('3')
    await getButton('校验配置').trigger('click')
    await flushPromises()
    const validation = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(validation[1]!.body as string).settings.io_machine_channels).toEqual({
      '1': 0,
      '2': 3,
      '88': 7,
    })
    expect(wrapper.text()).toContain('有未保存修改')
  })

  it('运行时保留草稿和保存锁，保存期间禁用整个表单且阻止重复提交', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    runtime.value = {
      status: 'running',
      running: true,
      failure: '',
      started_at: null,
      sequence: 1,
      machines: [],
      sessions: [],
    } satisfies Snapshot
    await nextTick()
    expect(wrapper.text()).toContain('监测运行期间不能保存配置')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
    expect(wrapper.get<HTMLInputElement>('#modbus_serial_port').element.value).toBe('COM8')

    // 监测停止后可保存，未完成的请求继续锁住表单和重复提交。
    runtime.value = null
    await nextTick()
    expect(getButton('保存配置').attributes('disabled')).toBeUndefined()
    let completeSave!: (value: unknown) => void
    vi.mocked(api).mockImplementationOnce(() => new Promise((resolve) => (completeSave = resolve)))
    await wrapper.get('form').trigger('submit')
    expect(wrapper.get('fieldset').attributes('disabled')).toBeDefined()
    await wrapper.get('form').trigger('submit')
    expect(
      vi.mocked(api).mock.calls.filter(([, options]) => options?.method === 'PUT'),
    ).toHaveLength(1)

    // 保存完成后恢复输入与同步状态。
    completeSave({ settings: { ...settings, modbus_serial_port: 'COM8' }, revision: 'revision-2' })
    await flushPromises()
    expect(wrapper.get('fieldset').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain('已与配置同步')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
  })
})
