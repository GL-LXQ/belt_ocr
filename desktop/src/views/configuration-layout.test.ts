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
  it('保留指定编辑项、原有分区与可访问标签，移除分区说明', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 参数按卡片分组，DI 通道独立通栏，所有卡片共用一个保存表单。
    const sections = wrapper.findAll('section.configuration-section')
    expect(wrapper.findAll('.panel')).toHaveLength(8)
    expect(wrapper.findAll('form')).toHaveLength(1)
    expect(wrapper.findAll('.parameter-card')).toHaveLength(6)
    expect(wrapper.get('.configuration-channels h2').text()).toBe('机器与 DI 通道')
    expect(wrapper.get('form.configuration-panel').findAll('section')).toHaveLength(7)
    expect(sections.map((section) => section.get('h2').text())).toEqual([
      '相机采集',
      'IO 通信',
      '频率采集',
      '识别与周期',
      '数据分表',
      '数据备份',
      '机器与 DI 通道',
    ])
    expect(sections.slice(0, 4).map((section) => section.findAll('.field-label').length)).toEqual([
      2, 3, 2, 3,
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
    expect(wrapper.findAll('.config-icon')).toHaveLength(7)
    for (const icon of wrapper.findAll('.config-icon')) {
      expect(icon.attributes('aria-hidden')).toBe('true')
    }

    // 频率上下限相邻且保留各自的输入标签，增益不添加未经确认的单位。
    expect(sections[2]!.findAll('input').map((input) => input.attributes('id'))).toEqual([
      'minimum_frequency_hz',
      'maximum_frequency_hz',
    ])
    expect(wrapper.get('label[for="camera_gain"]').find('.has-unit').exists()).toBe(false)

    // 字段单位保留，分区和只读参数的小标题下不再显示说明。
    expect(wrapper.get('label[for="camera_exposure_time_us"] .has-unit').text()).toBe('μs')
    expect(wrapper.get('label[for="modbus_baudrate"] .has-unit').text()).toBe('bps')
    expect(wrapper.find('.configuration-heading p').exists()).toBe(false)
    expect(wrapper.find('.readonly-section > p').exists()).toBe(false)
    expect(wrapper.get('.page-intro .page-description').text()).toContain('统一管理现场采集参数')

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

  it('数据管理卡片只显示固定值，点击不请求接口或改变草稿', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const cards = wrapper.findAll('.configuration-preview')
    expect(cards).toHaveLength(2)
    expect(
      cards[0]!.findAll<HTMLInputElement>('input').map((input) => input.element.value),
    ).toEqual(['每 1 个月', '2026-10-01', '2026-11-01'])
    expect(
      cards[1]!.findAll<HTMLInputElement>('input').map((input) => input.element.value),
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
    expect(wrapper.get('.configuration-messages').text()).toBe('已与配置同步')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('待接入')

    // 修改真实参数后，校验与保存仍只提交原有配置字段。
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    const { database_path, deployment_option, ...editableSettings } = settings
    for (const label of ['校验配置', '保存配置']) {
      await getButton(label).trigger('click')
      await flushPromises()
      const request = vi.mocked(api).mock.calls.at(-1)!
      expect(JSON.parse(request[1]!.body as string).settings).toEqual({
        ...editableSettings,
        modbus_serial_port: 'COM8',
      })
    }
  })

  it('按内容容器切换三、二、一列，短输入与左侧标签在窄屏仍保持横排', () => {
    const styles = configurationSource.split('<style scoped>')[1]!

    // 列数由内容区决定，页面不设最大宽度，卡片间留出固定间距。
    expect(styles).toContain('container-type: inline-size')
    expect(styles).not.toMatch(/max-width:\s*\d+px;/)
    expect(styles).toMatch(
      /\.configuration-sections\s*\{[^}]*grid-template-columns: minmax\(0, 1fr\)/,
    )
    expect(styles).toMatch(/@container \(min-width: 736px\)[\s\S]*?repeat\(2, minmax\(0, 1fr\)\)/)
    expect(styles).toMatch(/@container \(min-width: 1112px\)[\s\S]*?repeat\(3, minmax\(0, 1fr\)\)/)
    expect(styles).toContain('grid-template-columns: 112px minmax(0, 200px)')
    expect(styles).toContain('gap: 0 8px')
    expect(styles).toContain('text-align: right')

    // 极窄容器仅压缩控件宽度，不把标签移到上方；折叠动效尊重减弱动态效果。
    expect(styles).toContain('grid-template-columns: 104px minmax(0, 200px)')
    expect(styles).not.toMatch(/\.channel-row\s*\{[^}]*grid-template-columns: minmax\(0, 1fr\)/)
    expect(styles).toContain('@media (prefers-reduced-motion: reduce)')
    expect(styles).toContain('transition: none')
  })

  it('保留键盘输入焦点与原生只读折叠入口，装饰图标不进入焦点顺序', async () => {
    wrapper = mount(ConfigurationView, { attachTo: document.body })
    await flushPromises()
    const input = wrapper.get<HTMLInputElement>('#camera_exposure_time_us')
    input.element.focus()
    expect(document.activeElement).toBe(input.element)
    expect(wrapper.get('details').element.firstElementChild?.tagName).toBe('SUMMARY')
    expect(wrapper.get('summary').text()).toBe('只读运行参数')
    expect(wrapper.find('.config-icon [tabindex], .config-icon button').exists()).toBe(false)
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

  it('校验只提交原有配置字段，不提交部署参数或版本号', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await getButton('校验配置').trigger('click')
    await flushPromises()
    const validation = vi.mocked(api).mock.calls.at(-1)!
    expect(validation[0]).toBe('/configuration/validate')
    const body = JSON.parse(validation[1]!.body as string)
    expect(body.settings.camera_strobe_enabled).toBeNull()
    expect(body.settings).not.toHaveProperty('database_path')
    expect(body.settings).not.toHaveProperty('deployment_option')
    expect(body).not.toHaveProperty('revision')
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
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const input = wrapper.get<HTMLInputElement>('[aria-label="机器 1 DI 通道"]')
    expect(input.attributes('type')).toBe('text')
    expect(input.attributes('aria-invalid')).toBe('true')
    expect(input.element.value).toBe('NaN')
    await input.setValue('0')
    expect(input.attributes('type')).toBe('number')
    expect(input.attributes('aria-invalid')).toBe('false')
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
