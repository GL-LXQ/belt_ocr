import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { api } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Configuration, Machine, Snapshot } from '../lib/types'
import ConfigurationView from './ConfigurationView.vue'
import configurationSource from './ConfigurationView.vue?raw'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const settings: Configuration = {
  camera_exposure_time_us: 1200,
  camera_gain: null,
  camera_frame_rate_enabled: false,
  camera_frame_rate_fps: 100,
  capture_stop_mode: 'duration',
  capture_window_ms: 2000,
  capture_target_frame_count: 120,
  capture_timeout_ms: 3000,
  camera_line_selector: null,
  camera_line_mode: null,
  camera_line_source: null,
  camera_strobe_enabled: null,
  modbus_serial_port: 'COM3',
  modbus_baudrate: 9600,
  modbus_unit_id: 1,
  minimum_frequency_hz: 10,
  maximum_frequency_hz: 100,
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
  it('保留指定编辑项、原有分区与可访问标签，移除分区说明', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 参数按通栏卡片分组，所有卡片共用一个保存表单。
    const sections = wrapper.findAll('section.configuration-section')
    expect(wrapper.findAll('.panel')).toHaveLength(10)
    expect(wrapper.findAll('form')).toHaveLength(1)
    expect(wrapper.find('.parameter-card, .configuration-card-content').exists()).toBe(false)
    expect(wrapper.get('.configuration-channels h2').text()).toBe('机器与 DI 通道')
    expect(wrapper.get('form.configuration-panel').findAll('section')).toHaveLength(8)
    expect(sections.map((section) => section.get('h2').text())).toEqual([
      '图像识别区域',
      'IO 通信',
      '频率采集',
      '识别与周期',
      '数据备份',
      '相机采集',
      '机器与 DI 通道',
      '设备环境',
    ])
    expect(sections.slice(0, 4).map((section) => section.findAll('.el-form-item').length)).toEqual([
      5, 3, 2, 4,
    ])
    for (const section of sections) {
      expect(section.element.firstElementChild?.classList.contains('configuration-heading')).toBe(
        true,
      )
    }
    for (const label of wrapper.findAll(
      '.configuration-controls .el-form-item__label, .configuration-fields .el-form-item__label',
    )) {
      expect(label.text()).not.toBe('')
      expect(wrapper.find('[id="' + label.attributes('for') + '"]').exists()).toBe(true)
    }
    expect(wrapper.findAll('.config-icon')).toHaveLength(8)
    expect(wrapper.find('.config-icon button').exists()).toBe(false)
    expect(wrapper.get('[aria-label="设备环境"] h2').text()).toBe('设备环境')

    // 频率上下限相邻且保留各自的输入标签，增益不添加未经确认的单位。
    expect(sections[2]!.findAll('input').map((input) => input.attributes('id'))).toEqual([
      'minimum_frequency_hz',
      'maximum_frequency_hz',
    ])
    expect(
      wrapper
        .get('[aria-label="相机采集"] [for="camera_gain"]')
        .element.parentElement?.querySelector('.el-input__suffix'),
    ).toBeNull()

    // 字段单位保留，分区和只读参数的小标题下不再显示说明。
    expect(wrapper.get('[aria-label="相机采集"] .el-input__suffix').text()).toBe('μs')
    expect(wrapper.get('[aria-label="IO 通信"] .el-input__suffix').text()).toBe('bps')
    expect(wrapper.find('.configuration-heading p').exists()).toBe(false)
    expect(wrapper.find('.readonly-section > p').exists()).toBe(false)
    expect(wrapper.find('.page-description').exists()).toBe(false)

    // 部署参数始终保留为只读，主要编辑项不放入折叠区域。
    expect(wrapper.findAll('.readonly-section')).toHaveLength(1)
    expect(
      wrapper.get('.readonly-section .el-collapse-item__header').attributes('aria-expanded'),
    ).toBe('false')
    expect(wrapper.get('.readonly-section').find('input, select').exists()).toBe(false)
    expect(wrapper.get('.readonly-section').text()).toContain('/private/measurements.db')
    expect(wrapper.get('.readonly-section').text()).toContain('deployment_option')
    expect(wrapper.get('form.configuration-panel').find('.configuration-footer').exists()).toBe(
      true,
    )
  })

  it('数据备份卡片只显示固定值，点击不请求接口或改变草稿', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const cards = wrapper.findAll('.configuration-preview')
    expect(cards).toHaveLength(1)
    expect(
      cards[0]!.findAll<HTMLInputElement>('input').map((input) => input.element.value),
    ).toEqual(['D:\\BeltVision\\backups', '已开启', '2026-10-01 00:05', '成功'])

    // 示例控件不接受修改，操作按钮不触发表单提交或额外请求。
    vi.mocked(api).mockClear()
    for (const input of wrapper.findAll('.configuration-preview input')) {
      expect(input.attributes('readonly')).toBeDefined()
      await input.trigger('click')
    }
    expect(getButton('立即备份').attributes('type')).toBe('button')
    await getButton('立即备份').trigger('click')
    await getButton('立即备份').trigger('click')
    await flushPromises()
    expect(api).not.toHaveBeenCalled()
    expect(wrapper.get('.configuration-messages').text()).toBe('已保存')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('待接入')

    // 修改真实参数后只提交保存请求，并只发送可编辑配置字段。
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    const { database_path, deployment_option, ...editableSettings } = settings
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const request = vi.mocked(api).mock.calls.at(-1)!
    expect(request[1]?.method).toBe('PUT')
    expect(JSON.parse(request[1]!.body as string).settings).toEqual({
      ...editableSettings,
      modbus_serial_port: 'COM8',
    })
  })

  it('配置卡片统一通栏，模式开关置于首行并与下方参数按列对齐', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 识别区域开关放在首行，四个坐标在下方独立排列。
    const regionCard = wrapper.get('[aria-label="图像识别区域"]')
    expect(regionCard.element.firstElementChild?.className).toBe('configuration-heading')
    const regionControls = regionCard.get('.configuration-controls')
    const regionFields = regionCard.get('.configuration-fields')
    expect(
      regionControls.findAll('.el-form-item__label').map((field) => field.attributes('for')),
    ).toEqual(['roi.enabled'])
    expect(regionControls.element.nextElementSibling).toBe(regionFields.element)
    expect(
      regionFields.findAll('.el-form-item__label').map((field) => field.attributes('for')),
    ).toEqual(['roi.x', 'roi.y', 'roi.w', 'roi.h'])

    // 证据格式和诊断模式放在首行，处理期限保留在下方。
    const recognitionCard = wrapper.get('[aria-label="识别与周期"]')
    const recognitionControls = recognitionCard.get('.configuration-controls')
    const recognitionFields = recognitionCard.get('.configuration-fields')
    expect(
      recognitionControls.findAll('.el-form-item__label').map((field) => field.attributes('for')),
    ).toEqual(['evidence_image_format', 'diagnostics.enabled'])
    expect(recognitionControls.element.nextElementSibling).toBe(recognitionFields.element)
    expect(
      recognitionFields.findAll('.el-form-item__label').map((field) => field.attributes('for')),
    ).toEqual(['ocr_result_timeout_ms', 'max_cycle_open_ms'])

    // 相机控制项单独放在首行，其余参数在下方排列。
    const cameraCard = wrapper.get('[aria-label="相机采集"]')
    const cameraControls = cameraCard.get('.configuration-controls')
    const cameraFields = cameraCard.get('.configuration-fields')
    expect(
      cameraControls.findAll('.el-form-item__label').map((field) => field.attributes('for')),
    ).toEqual(['capture_stop_mode', 'camera_frame_rate_enabled'])
    expect(cameraControls.element.nextElementSibling).toBe(cameraFields.element)
    expect(cameraFields.findAll('.el-form-item')).toHaveLength(6)
    expect(cameraCard.findAll('.el-form-item')).toHaveLength(8)
    expect(cameraFields.get('[for="capture_timeout_ms"]').text()).toBe('采集超时时间')

    // 普通参数卡片直接排列字段，不增加空的控制行。
    for (const sectionName of ['IO 通信', '频率采集', '数据备份']) {
      const section = wrapper.get(`[aria-label="${sectionName}"]`)
      expect(section.find('.configuration-controls').exists()).toBe(false)
      expect(section.get('.configuration-fields').findAll('.el-form-item').length).toBeGreaterThan(
        0,
      )
    }

    // 卡片保持单列，控制项、参数和 DI 通道按宽度自动换列。
    const styles = configurationSource.split('<style scoped>')[1]!
    expect(styles).toContain('container-type: inline-size')
    expect(styles).toMatch(
      /\.configuration-sections \{[^}]*grid-template-columns: minmax\(0, 1fr\)/,
    )
    expect(styles.match(/\.configuration-sections/g)).toHaveLength(1)
    expect(styles).toMatch(
      /\.configuration-controls,\s*\.configuration-fields \{[^}]*grid-template-columns: minmax\(0, 1fr\)/,
    )
    expect(styles).toMatch(
      /@container \(min-width: 736px\)[\s\S]*?\.configuration-controls,[\s\S]*?\.configuration-fields,[\s\S]*?\.channel-list \{[^}]*repeat\(2, minmax\(0, 1fr\)\)/,
    )
    expect(styles).toMatch(
      /@container \(min-width: 960px\)[\s\S]*?\.configuration-controls,[\s\S]*?\.configuration-fields,[\s\S]*?\.channel-list \{[^}]*repeat\(3, minmax\(0, 1fr\)\)/,
    )
    expect(styles).toContain('.el-form-item__label')
  })

  it('保留键盘输入焦点与原生只读折叠入口，装饰图标不进入焦点顺序', async () => {
    wrapper = mount(ConfigurationView, { attachTo: document.body })
    await flushPromises()
    const input = wrapper.get<HTMLInputElement>('#camera_exposure_time_us')
    input.element.focus()
    expect(document.activeElement).toBe(input.element)
    expect(wrapper.get('.readonly-section .el-collapse-item__header').attributes('tabindex')).toBe(
      '0',
    )
    expect(wrapper.get('.readonly-section .el-collapse-item__header').text()).toBe('只读运行参数')
    expect(wrapper.find('.config-icon [tabindex], .config-icon button').exists()).toBe(false)
  })

  it('同步、草稿和保存反馈只集中在底部操作区', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const footer = wrapper.get('.configuration-footer')
    expect(wrapper.find('.page-description').exists()).toBe(false)
    expect(wrapper.findAll('.el-tag')).toHaveLength(1)
    expect(footer.get('.configuration-messages').text()).toBe('已保存')
    expect(footer.findAll('button').map((button) => button.text())).toEqual([
      '重新读取',
      '保存配置',
    ])

    // 保存时执行后端校验，成功后同步页面状态。
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    expect(footer.get('.configuration-messages').text()).toBe('有未保存的修改')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(footer.get('[role="status"]').text()).toBe('配置已保存，下次启动监测时生效。')
    expect(footer.get('.el-tag').text()).toBe('已保存')
  })

  it('机器通道保留长名称、新机器空绑定与已移除机器的原绑定', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.findAll('.channel-list .el-form-item')).toHaveLength(3)
    expect(wrapper.get('.channel-list .el-form-item__label').text()).toContain(
      machines[0]!.machine_name,
    )
    expect(wrapper.get('.channel-list .el-form-item').find('small').exists()).toBe(false)
    expect(wrapper.text()).toContain('保留绑定 · 机器 88')
    expect(wrapper.get<HTMLInputElement>('[aria-label="机器 1 DI 通道"]').element.value).toBe('0')
    expect(wrapper.get<HTMLInputElement>('[aria-label="机器 2 DI 通道"]').element.value).toBe('')
    expect(wrapper.get<HTMLInputElement>('[aria-label="机器 88 DI 通道"]').element.value).toBe('7')

    // 修改新增机器的绑定时保留其他通道，尤其是当前机器列表以外的绑定。
    await wrapper.get('[aria-label="机器 2 DI 通道"]').setValue('3')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(save[1]!.body as string).settings.io_machine_channels).toEqual({
      '1': 0,
      '2': 3,
      '88': 7,
    })
    expect(wrapper.text()).toContain('已保存')
  })

  it('读取到异常 DI 数值时保留原文并标记控件，修正后移除错误标记', async () => {
    vi.mocked(api).mockImplementation(async (path) => {
      if (path === '/machines') return { machines }
      return {
        settings: { ...settings, io_machine_channels: { '1': 'NaN' } },
        revision: 'revision-1',
        invalid_fields: [
          { field: 'io_machine_channels.1', raw_value: 'NaN', message: '必须为有限数值' },
        ],
      }
    })
    wrapper = mount(ConfigurationView, { attachTo: document.body })
    await flushPromises()
    const input = wrapper.get<HTMLInputElement>('[aria-label="机器 1 DI 通道"]')
    expect(input.attributes('type')).toBe('text')
    expect(input.attributes('aria-invalid')).toBe('true')
    expect(input.element.value).toBe('NaN')
    input.element.focus()
    await input.setValue('0')
    await flushPromises()
    const correctedInput = wrapper.get<HTMLInputElement>('[aria-label="机器 1 DI 通道"]')
    expect(correctedInput.attributes('type')).toBe('number')
    expect(correctedInput.attributes('aria-invalid')).toBe('false')
    expect(document.activeElement).toBe(correctedInput.element)
  })

  it('运行时保留草稿和保存锁，保存期间禁用整个表单且阻止重复提交', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    runtime.value = {
      status: 'running',
      running: true,
      failure: '',
      failure_summary: '',
      cleanup_failed: false,
      started_at: null,
      sequence: 1,
      machines: [],
      cycles: [],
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
    expect(wrapper.get('#modbus_serial_port').attributes('disabled')).toBeDefined()
    await wrapper.get('form').trigger('submit')
    expect(
      vi.mocked(api).mock.calls.filter(([, options]) => options?.method === 'PUT'),
    ).toHaveLength(1)

    // 保存完成后恢复输入与同步状态。
    completeSave({ settings: { ...settings, modbus_serial_port: 'COM8' }, revision: 'revision-2' })
    await flushPromises()
    expect(wrapper.get('#modbus_serial_port').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain('已保存')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
  })
})
