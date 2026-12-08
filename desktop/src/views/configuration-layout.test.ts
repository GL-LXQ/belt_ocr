import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import { ElTimePicker } from 'element-plus'
import { api, ApiError } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Configuration, Snapshot } from '../lib/types'
import ConfigurationView from './ConfigurationView.vue'
import configurationSource from './ConfigurationView.vue?raw'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const settings: Configuration = {
  camera_exposure_time_us: 1200,
  camera_gain: null,
  capture_qualified_frame_count: 24,
  capture_timeout_ms: 3000,
  camera_line_selector: null,
  camera_line_mode: null,
  camera_line_source: null,
  camera_strobe_enabled: null,
  'displacement_filter.min_shift_px': 100,
  'displacement_filter.min_response': 0.45,
  modbus_serial_port: 'COM3',
  modbus_baudrate: 9600,
  modbus_unit_id: 1,
  di_debounce_ms: 150,
  minimum_frequency_hz: 10,
  maximum_frequency_hz: 100,
  start_ignore_ms: 0,
  close_tail_window_ms: 1200,
  camera_width: 640,
  camera_height: 480,
  camera_fps: 10,
  default_exposure: -6,
  default_roi: [0, 0, 640, 480],
  template_directory: './frequency_templates',
  'diagnostics.enabled': false,
  'diagnostics.max_cycles': 20,
  'scheduled_rescan.enabled': false,
  'scheduled_rescan.start_time': '02:00',
  'scheduled_rescan.end_time': '06:00',
  ocr_result_timeout_ms: 5000,
  'ocr.final_text_min_confidence': 0.9,
  'ocr.worker_count': 3,
  max_cycle_open_ms: 15000,
  'logging.log_level': 'INFO',
  database_path: '/private/measurements.db',
  deployment_option: '由部署环境管理',
}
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
  vi.mocked(api).mockResolvedValue({ settings: structuredClone(settings), revision: 'revision-1' })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('系统配置分区布局', () => {
  it('保留指定编辑项、分组目录与可访问标签，移除冗余分区说明', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 页面采用左侧目录加右侧限宽卡片流，所有配置卡片共用一个保存表单。
    const sections = wrapper.findAll('section.configuration-section')
    expect(wrapper.findAll('.panel')).toHaveLength(6)
    expect(wrapper.findAll('form')).toHaveLength(1)
    expect(wrapper.find('.parameter-card, .configuration-card-content').exists()).toBe(false)
    expect(wrapper.get('form.configuration-panel').findAll('section')).toHaveLength(6)
    expect(sections.map((section) => section.get('h2').text())).toEqual([
      '相机采集',
      '识别与周期',
      'IO 通信',
      '频率采集',
      '设备环境',
      '只读运行参数',
    ])
    expect(wrapper.findAll('.configuration-nav-item').map((item) => item.text())).toEqual([
      '相机采集',
      '识别与周期',
      'IO 通信',
      '频率采集',
      '设备环境',
      '只读运行参数',
    ])
    expect(sections.slice(0, 4).map((section) => section.findAll('.el-form-item').length)).toEqual([
      6, 10, 4, 13,
    ])
    for (const section of sections) {
      expect(section.element.firstElementChild?.classList.contains('configuration-heading')).toBe(
        true,
      )
    }
    for (const label of wrapper.findAll('.configuration-fields .el-form-item__label')) {
      expect(label.text()).not.toBe('')
      expect(wrapper.find('[id="' + label.attributes('for') + '"]').exists()).toBe(true)
    }
    expect(wrapper.findAll('.config-icon')).toHaveLength(6)
    expect(wrapper.find('.config-icon button').exists()).toBe(false)
    expect(wrapper.get('[aria-label="设备环境"] h2').text()).toBe('设备环境')

    // 频率上下限相邻且保留各自的输入标签，增益不添加未经确认的单位。
    expect(sections[3]!.findAll('input').map((input) => input.attributes('id'))).toEqual([
      'minimum_frequency_hz',
      'maximum_frequency_hz',
      'start_ignore_ms',
      'close_tail_window_ms',
      'camera_width',
      'camera_height',
      'camera_fps',
      'default_exposure',
      'default_roi.0',
      'default_roi.1',
      'default_roi.2',
      'default_roi.3',
      'template_directory',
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

    // 只读运行参数常驻展开为灰底只读输入框，显示中文名和英文键且不进入提交草稿。
    const readonlySection = wrapper.get('.readonly-section')
    expect(wrapper.findAll('.readonly-section')).toHaveLength(1)
    expect(readonlySection.find('.el-collapse').exists()).toBe(false)
    expect(readonlySection.text()).toContain('数据库路径')
    expect(readonlySection.text()).toContain('database_path')
    expect(readonlySection.text()).toContain('deployment_option')
    const databaseInput = readonlySection.get<HTMLInputElement>('#readonly-database_path')
    expect(databaseInput.element.readOnly).toBe(true)
    expect(databaseInput.element.value).toBe('/private/measurements.db')
    const deploymentInput = readonlySection.get<HTMLInputElement>('#readonly-deployment_option')
    expect(deploymentInput.element.readOnly).toBe(true)
    expect(deploymentInput.element.value).toBe('由部署环境管理')
    expect(wrapper.get('form.configuration-panel').find('.configuration-header').exists()).toBe(
      true,
    )
  })

  it('移除备份示例后只展示真实配置，并正常保存可编辑字段', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.find('[aria-label="数据备份"]').exists()).toBe(false)
    expect(wrapper.find('.configuration-preview, [id^="preview-backup-"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('立即备份')
    expect(wrapper.text()).not.toContain('最近备份')
    expect(wrapper.text()).not.toContain('自动备份')
    expect(wrapper.get('.configuration-header .el-tag').text()).toBe('已保存')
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

  it('方案 A 双栏布局：联动子面板聚合开关与从属参数，目录支持定位与修改标点', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 系统页不再包含单机识别区域卡片。
    expect(wrapper.find('[aria-label="图像识别区域"]').exists()).toBe(false)

    // 识别与周期将证据格式放在顶部双列跨行，周期调试报告和保留轮数聚合在同一子面板。
    const recognitionCard = wrapper.get('[aria-label="识别与周期"]')
    const recognitionFields = recognitionCard.get('.configuration-fields')
    expect(
      recognitionFields.findAll('.el-form-item__label').map((field) => field.attributes('for')),
    ).toEqual([
      'evidence_image_format',
      'ocr_result_timeout_ms',
      'max_cycle_open_ms',
      'ocr.final_text_min_confidence',
      'ocr.worker_count',
    ])
    const diagnosticsSubsection = recognitionCard.get('.configuration-subsection')
    expect(
      diagnosticsSubsection
        .get('.configuration-subsection-head .el-form-item__label')
        .attributes('for'),
    ).toBe('diagnostics.enabled')
    expect(
      diagnosticsSubsection
        .get('.configuration-subsection-body .configuration-fields')
        .findAll('.el-form-item__label')
        .map((field) => field.attributes('for')),
    ).toEqual(['diagnostics.max_cycles'])

    // 相机基础参数双列排列，两个位移门槛显示在独立分组内。
    const cameraCard = wrapper.get('[aria-label="相机采集"]')
    const cameraFields = cameraCard.get('.configuration-fields')
    expect(cameraFields.findAll('.el-form-item')).toHaveLength(4)
    expect(cameraFields.get('[for="capture_timeout_ms"]').text()).toBe('采集超时时间')
    const displacementSubsection = cameraCard.get('.configuration-subsection')
    expect(displacementSubsection.get('.configuration-subsection-head').text()).toBe('横向位移去重')
    expect(displacementSubsection.find('[role="switch"]').exists()).toBe(false)
    expect(
      displacementSubsection
        .get('.configuration-subsection-body .configuration-fields')
        .findAll('.el-form-item__label')
        .map((field) => field.attributes('for')),
    ).toEqual(['displacement_filter.min_shift_px', 'displacement_filter.min_response'])

    // 点击左侧目录切换选中项，修改对应分区字段后该目录项亮起修改标点。
    const ioNavItem = wrapper
      .findAll('.configuration-nav-item')
      .find((item) => item.text() === 'IO 通信')!
    expect(ioNavItem.classes()).not.toContain('has-dirty')
    await ioNavItem.trigger('click')
    expect(ioNavItem.classes()).toContain('active')
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    expect(ioNavItem.classes()).toContain('has-dirty')

    // 样式保持左侧粘性目录、右侧限宽、双列上置标签网格与只读灰底输入框。
    const styles = configurationSource.split('<style scoped>')[1]!
    expect(styles).toContain('container-type: inline-size')
    expect(styles).toMatch(
      /\.configuration-workspace \{[^}]*grid-template-columns: 196px minmax\(0, 1fr\)/,
    )
    expect(styles).toMatch(/\.configuration-sections \{[^}]*max-width: 848px/)
    expect(styles).toMatch(/\.configuration-fields \{[^}]*repeat\(2, minmax\(0, 1fr\)\)/)
    expect(styles).toContain('.is-readonly-input')
    expect(styles).toContain('.configuration-segment')
  })

  it('保留键盘输入焦点与只读输入框可选中复制，装饰图标不进入焦点顺序', async () => {
    wrapper = mount(ConfigurationView, { attachTo: document.body })
    await flushPromises()
    const input = wrapper.get<HTMLInputElement>('#camera_exposure_time_us')
    input.element.focus()
    expect(document.activeElement).toBe(input.element)
    const readonlyInput = wrapper.get<HTMLInputElement>('#readonly-database_path')
    expect(readonlyInput.element.readOnly).toBe(true)
    readonlyInput.element.focus()
    expect(document.activeElement).toBe(readonlyInput.element)
    expect(wrapper.find('.config-icon [tabindex], .config-icon button').exists()).toBe(false)
  })

  it('同步、草稿和保存反馈集中在吸顶页头操作栏', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const header = wrapper.get('.configuration-header')
    expect(wrapper.find('.page-description').exists()).toBe(false)
    expect(wrapper.findAll('.el-tag')).toHaveLength(1)
    expect(header.get('h1').text()).toBe('系统配置')
    expect(header.get('.el-tag').text()).toBe('已保存')
    expect(header.findAll('button').map((button) => button.text())).toEqual([
      '重新读取',
      '保存配置',
    ])

    // 保存时执行后端校验，成功后同步页面状态。
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    expect(header.get('.el-tag').text()).toBe('有未保存的修改（1）')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(header.get('[role="status"]').text()).toBe('配置已保存。')
    expect(header.get('.el-tag').text()).toBe('已保存')
  })

  it('定时重扫开关关闭时可弹出中文时分面板、键盘编辑并保存起止时间', async () => {
    wrapper = mount(ConfigurationView, { attachTo: document.body })
    await flushPromises()
    const recognition = wrapper.get('[aria-label="识别与周期"]')
    const toggle = recognition.get('[role="switch"][aria-label="定时离线重扫"]')
    const start = recognition.get<HTMLInputElement>('[id="scheduled_rescan.start_time"]')
    const end = recognition.get<HTMLInputElement>('[id="scheduled_rescan.end_time"]')
    expect(recognition.text()).toContain('近 48 小时')
    expect(recognition.text()).toContain('按次日计算')
    expect(toggle.attributes('aria-checked')).toBe('false')
    expect(start.element.value).toBe('02:00')
    expect(end.element.value).toBe('06:00')
    expect(start.element.disabled || end.element.disabled).toBe(false)
    const pickers = wrapper.findAllComponents(ElTimePicker)
    expect(pickers.map((picker) => picker.props('id'))).toEqual([
      'scheduled_rescan.start_time',
      'scheduled_rescan.end_time',
    ])
    for (const picker of pickers) {
      expect(picker.props()).toMatchObject({ format: 'HH:mm', valueFormat: 'HH:mm', clearable: false })
    }

    // 点击时钟图标打开真实面板，选择小时与分钟后按确定。
    await pickers[0]!.get('.el-input__prefix .el-input__icon').trigger('mousedown')
    await vi.waitFor(() => expect(document.querySelector('.el-time-panel')).not.toBeNull())
    const panel = document.querySelector<HTMLElement>('.el-time-panel')!
    const spinners = panel.querySelectorAll('.el-time-spinner__wrapper')
    expect(spinners).toHaveLength(2)
    spinners[0]!.querySelectorAll<HTMLElement>('.el-time-spinner__item')[23]!.click()
    await nextTick()
    spinners[1]!.querySelectorAll<HTMLElement>('.el-time-spinner__item')[30]!.click()
    await nextTick()
    const confirm = panel.querySelector<HTMLButtonElement>('button.confirm')!
    expect(confirm.textContent).toBe('确定')
    confirm.click()
    await nextTick()
    expect(start.element.value).toBe('23:30')
    expect(start.element.closest('.is-field-dirty')).not.toBeNull()

    // 直接输入时间并用 Enter 确认，保存继续使用扁平的 HH:MM 字符串字段。
    end.element.focus()
    await end.setValue('05:45')
    await end.trigger('keydown', { key: 'Enter', code: 'Enter' })
    expect(end.element.value).toBe('05:45')
    expect(end.element.closest('.is-field-dirty')).not.toBeNull()

    const schedule = {
      'scheduled_rescan.enabled': true,
      'scheduled_rescan.start_time': '23:30',
      'scheduled_rescan.end_time': '05:45',
    }
    await toggle.trigger('click')
    vi.mocked(api).mockResolvedValueOnce({
      settings: { ...settings, ...schedule },
      revision: 'revision-2',
      restart_required: false,
    })
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const [, saved] = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(saved!.body as string).settings).toMatchObject(schedule)
    expect(wrapper.get('[role="status"]').text()).toBe('配置已保存。')
    expect(toggle.attributes('aria-checked')).toBe('true')
    expect(start.element.value).toBe('23:30')
    expect(end.element.value).toBe('05:45')
  })

  it('定时重扫起止时间相同时显示后端字段错误并聚焦最晚停止时间', async () => {
    wrapper = mount(ConfigurationView, { attachTo: document.body })
    await flushPromises()
    const end = wrapper.get<HTMLInputElement>('[id="scheduled_rescan.end_time"]')
    end.element.focus()
    await end.setValue('02:00')
    await end.trigger('keydown', { key: 'Enter', code: 'Enter' })

    const detail = '最晚停止时间不能与开始时间相同。'
    vi.mocked(api).mockRejectedValueOnce(new ApiError(detail, 400, 'scheduled_rescan.end_time'))
    getButton('保存配置').element.focus()
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    const field = end.element.closest('.el-form-item')
    expect(field?.getAttribute('aria-invalid')).toBe('true')
    await vi.waitFor(() =>
      expect(field?.querySelector('.el-form-item__error')?.textContent).toBe(detail),
    )
    expect(document.activeElement).toBe(end.element)
    const [, rejected] = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(rejected!.body as string).settings).toMatchObject({
      'scheduled_rescan.enabled': false,
      'scheduled_rescan.start_time': '02:00',
      'scheduled_rescan.end_time': '02:00',
    })
  })

  it('读取和保存全部频率字段，ROI 按数组提交并保留模板相对路径', async () => {
    const nextFrequency = {
      minimum_frequency_hz: 12.5,
      maximum_frequency_hz: 180,
      start_ignore_ms: 80,
      close_tail_window_ms: 950,
      camera_width: 800,
      camera_height: 600,
      camera_fps: 12,
      default_exposure: -8,
      default_roi: [12, 16, 700, 500],
      template_directory: '../样机/数字模板',
    }
    vi.mocked(api).mockImplementation(async (_path, options) => {
      if (options?.method === 'PUT') {
        const submitted = JSON.parse(options.body as string)
        return { settings: { ...settings, ...submitted.settings }, revision: 'revision-2' }
      }
      return { settings: structuredClone(settings), revision: 'revision-1' }
    })

    // 用读到的设置填充频率分区，所有这些字段都退出只读分区。
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const frequencySection = wrapper.get('#section-frequency')
    const readonlySection = wrapper.get('#section-readonly')
    for (const key of Object.keys(nextFrequency)) {
      expect(readonlySection.find(`[id="readonly-${key}"]`).exists()).toBe(false)
    }
    const roiInputs = frequencySection.findAll<HTMLInputElement>('fieldset input')
    expect(roiInputs.map((input) => input.element.value)).toEqual(['0', '0', '640', '480'])
    expect(frequencySection.get<HTMLInputElement>('#default_exposure').element.value).toBe('-6')
    expect(frequencySection.get<HTMLInputElement>('#template_directory').element.value).toBe(
      './frequency_templates',
    )
    expect(frequencySection.get('fieldset legend').text()).toBe('新建机台默认 ROI')

    // 逐项修改并核对分区与坐标的草稿提示。
    for (const [key, value] of Object.entries(nextFrequency)) {
      if (Array.isArray(value)) {
        for (const [index, coordinate] of value.entries()) {
          await roiInputs[index]!.setValue(String(coordinate))
        }
      } else {
        await frequencySection.get(`[id="${key}"]`).setValue(String(value))
      }
    }
    expect(roiInputs[0]!.element.closest('.is-field-dirty')).not.toBeNull()
    expect(wrapper.get('.configuration-header .el-tag').text()).toBe('有未保存的修改（10）')
    expect(wrapper.findAll('.configuration-nav-item.has-dirty').map((item) => item.text())).toEqual(
      ['频率采集'],
    )

    // 提交完整草稿，保存成功后不再展示修改状态。
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const request = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    const submitted = JSON.parse(request[1]!.body as string)
    expect(submitted.settings).toMatchObject(nextFrequency)
    expect(Object.hasOwn(submitted.settings, 'default_roi.0')).toBe(false)
    expect(submitted.revision).toBe('revision-1')
    expect(wrapper.get('.configuration-header .el-tag').text()).toBe('已保存')
  })

  it('阻止非法默认 ROI 并聚焦坐标，服务端拒收时聚焦 ROI 且保留草稿', async () => {
    wrapper = mount(ConfigurationView, { attachTo: document.body })
    await flushPromises()
    const frequencySection = wrapper.get('#section-frequency')
    const originX = frequencySection.get<HTMLInputElement>('[id="default_roi.0"]')
    const width = frequencySection.get<HTMLInputElement>('[id="default_roi.2"]')

    // 非整数坐标不发送保存请求，错误定位到对应的框。
    await width.setValue('12.5')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(document.activeElement).toBe(width.element)
    expect(width.attributes('aria-invalid')).toBe('true')
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)

    // 后端检查全幅边界失败时显示默认 ROI 错误，并保留待修正的整数。
    await width.setValue('641')
    vi.mocked(api).mockRejectedValueOnce(
      new ApiError('默认 ROI 超出画面宽度。', 400, 'default_roi'),
    )
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(frequencySection.get('#frequency-roi-error').text()).toBe('默认 ROI 超出画面宽度。')
    expect(document.activeElement).toBe(originX.element)
    expect(width.element.value).toBe('641')
    expect(wrapper.get('.configuration-header .el-tag').text()).toContain('有未保存的修改')
  })

  it('IO 通信独立读取和保存，全程无需机器绑定', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(vi.mocked(api).mock.calls.map(([path]) => path)).toEqual(['/configuration'])
    expect(wrapper.get('#section-io').text()).not.toContain('DI 通道')

    await wrapper.get('#modbus_serial_port').setValue('COM8')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const [path, options] = vi.mocked(api).mock.calls.at(-1)!
    expect(path).toBe('/configuration')
    expect(options?.method).toBe('PUT')
    const submitted = JSON.parse(options!.body as string).settings
    expect(submitted.modbus_serial_port).toBe('COM8')
    expect(submitted).not.toHaveProperty('io_machine_channels')
  })

  it('运行时保留草稿和保存锁，保存期间禁用整个表单且阻止重复提交', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    const timeInputs = wrapper.findAll<HTMLInputElement>('.configuration-time-picker input')
    expect(timeInputs).toHaveLength(2)
    const snapshot = {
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
    runtime.value = snapshot
    await nextTick()
    expect(wrapper.text()).toContain('监测运行期间不能保存配置')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
    expect(wrapper.get<HTMLInputElement>('#modbus_serial_port').element.value).toBe('COM8')
    expect(timeInputs.every((input) => input.element.disabled)).toBe(true)

    runtime.value = {
      ...snapshot,
      status: 'stopped',
      running: false,
      rescan: {
        status: 'running',
        total: 2,
        processed: 0,
        updated: 0,
        unchanged: 0,
        skipped: 0,
        failed: 0,
        message: '正在重扫',
      },
    }
    await nextTick()
    expect(wrapper.text()).toContain('重扫尚未完全停止')
    expect(timeInputs.every((input) => input.element.disabled)).toBe(true)

    // 设备空闲后可保存，未完成的请求继续锁住表单和重复提交。
    runtime.value = null
    await nextTick()
    expect(timeInputs.every((input) => !input.element.disabled)).toBe(true)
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
