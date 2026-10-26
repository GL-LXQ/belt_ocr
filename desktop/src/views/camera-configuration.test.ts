import { defineComponent, ref, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { api, ApiError } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Configuration, Snapshot } from '../lib/types'
import ConfigurationView from './ConfigurationView.vue'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const hiddenFields = [
  'camera_line_selector',
  'camera_line_mode',
  'camera_line_source',
  'camera_strobe_enabled',
] as const
let settings: Configuration
let wrapper: VueWrapper | undefined

/**
 * 根据完整按钮文字获取配置操作。
 * Args:
 *   label: 配置按钮的完整文字。
 * Returns:
 *   DOMWrapper // 匹配按钮的测试包装器
 */
function getButton(label: string) {
  const button = wrapper!.findAll('button').find((candidate) => candidate.text() === label)
  if (!button) throw new Error(`找不到按钮：${label}`)
  return button
}

beforeEach(() => {
  runtime.value = null
  settings = {
    evidence_image_format: 'jpg',
    camera_exposure_time_us: 80,
    camera_gain: 0,
    camera_frame_rate_enabled: false,
    camera_frame_rate_fps: 100,
    capture_start_delay_ms: 1800,
    capture_stop_mode: 'duration',
    capture_target_frame_count: 120,
    capture_window_ms: 2000,
    capture_timeout_ms: 3000,
    'roi.x': 12,
    'roi.y': 24,
    'roi.w': 800,
    'roi.h': 300,
    'diagnostics.enabled': true,
    mvs_development_directory: '../MVS/Development',
    camera_line_selector: null,
    camera_line_mode: null,
    camera_line_source: null,
    camera_strobe_enabled: null,
    modbus_serial_port: 'COM3',
  }
  vi.mocked(api).mockReset()
  let restartRequired = false
  vi.mocked(api).mockImplementation(async (path, options) => {
    if (path === '/machines') return { machines: [] }
    if (options?.method === 'PUT') {
      restartRequired =
        restartRequired ||
        JSON.parse(options.body as string).settings.mvs_development_directory !==
          settings.mvs_development_directory
      settings = { ...settings, ...JSON.parse(options.body as string).settings }
    }
    return {
      settings: structuredClone(settings),
      revision: 'revision-1',
      restart_required: restartRequired,
    }
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('相机采集配置', () => {
  it('ROI 四项不能留空，坐标允许零，尺寸必须大于零', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 校验实际输入控件的必填和数值范围。
    for (const field of ['roi.x', 'roi.y', 'roi.w', 'roi.h']) {
      const input = wrapper.get<HTMLInputElement>(`[id="${field}"]`)
      await input.setValue('')
      expect(input.element.checkValidity()).toBe(false)
      await input.setValue('0')
      expect(input.element.checkValidity()).toBe(field === 'roi.x' || field === 'roi.y')
      await input.setValue('1')
      expect(input.element.checkValidity()).toBe(true)
    }
  })

  it('证据格式默认 JPG，切换 BMP 后按原流程保存和重新读取', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 读取单选项并核对默认保存格式。
    const formatControl = wrapper.get('[aria-label="证据图片格式"]')
    const optionLabels = formatControl.findAll('.el-radio__label').map((option) => option.text())
    expect(optionLabels).toEqual(['JPG（生产）', 'BMP（调试）'])
    expect(formatControl.get<HTMLInputElement>('input[value="jpg"]').element.checked).toBe(true)
    expect(wrapper.get('.readonly-section').text()).not.toContain('evidence_image_format')

    // 保存 BMP 草稿并显示下一次启动生效的反馈。
    await formatControl.get('input[value="bmp"]').setValue(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const saveRequest = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    expect(JSON.parse(saveRequest[1]!.body as string).settings.evidence_image_format).toBe('bmp')
    expect(wrapper.get('[role="status"]').text()).toBe('配置已保存，下次启动监测时生效。')

    // 重新读取后保持已保存的 BMP 选项。
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('input[value="bmp"]').element.checked).toBe(true)
    expect(wrapper.get<HTMLInputElement>('input[value="jpg"]').element.checked).toBe(false)
  })

  it('监测运行期间禁止切换证据图片格式', async () => {
    runtime.value = { running: true } as Snapshot
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 运行期间保持原选择，并禁用保存格式和配置提交。
    const formatControl = wrapper.get('[aria-label="证据图片格式"]')
    for (const input of formatControl.findAll('input')) {
      expect(input.attributes('disabled')).toBeDefined()
    }
    expect(formatControl.get<HTMLInputElement>('input[value="jpg"]').element.checked).toBe(true)
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
  })

  it('按时间采集显示采集时长和独立超时，目标帧数保留在草稿中', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const camera = wrapper.get('[aria-label="相机采集"]')
    expect(camera.findAll('.el-form-item__label').map((field) => field.text())).toEqual([
      '采集停止模式',
      '限制相机帧率',
      '曝光时间',
      '增益',
      '帧率',
      '启动拍照延迟',
      '采集时长',
      '采集超时时间',
    ])
    expect(camera.findAll('.el-input input')).toHaveLength(6)
    expect(camera.find('select').exists()).toBe(false)
    expect(camera.get<HTMLInputElement>('input[value="duration"]').element.checked).toBe(true)
    expect(camera.get<HTMLInputElement>('input[value="frames"]').element.checked).toBe(false)
    expect(camera.text()).not.toContain(
      '启动拍照延迟从 START 信号开始计算；采集时长不包含等待时间。',
    )
    expect(wrapper.find('#capture_target_frame_count').exists()).toBe(false)
    expect(wrapper.get('.readonly-section').text()).not.toContain('capture_target_frame_count')
    expect(wrapper.get('#capture_start_delay_ms').attributes('step')).toBe('1')
    expect(wrapper.get('#capture_start_delay_ms').attributes('min')).toBe('0')
    expect(wrapper.get('#capture_start_delay_ms').attributes('max')).toBe('10000')
    expect(wrapper.get('#capture_window_ms').attributes('step')).toBe('1')
    expect(wrapper.get('#capture_window_ms').attributes('min')).toBe('1')
    expect(wrapper.get('#capture_window_ms').attributes('max')).toBe('5000')

    // 采集超时使用独立正整数输入，不限制固定最大值。
    const captureTimeoutInput = wrapper.get<HTMLInputElement>('#capture_timeout_ms')
    expect(captureTimeoutInput.element.value).toBe('3000')
    expect(captureTimeoutInput.attributes('step')).toBe('1')
    expect(captureTimeoutInput.attributes('min')).toBe('1')
    expect(captureTimeoutInput.attributes('max')).toBeUndefined()
    expect(captureTimeoutInput.attributes('disabled')).toBeUndefined()
    expect(wrapper.get('.readonly-section').text()).not.toContain('capture_timeout_ms')

    // SDK 路径及重启说明保留在独立设备环境卡片中。
    const environment = wrapper.get('[aria-label="设备环境"]')
    expect(camera.find('#mvs_development_directory').exists()).toBe(false)
    expect(wrapper.findAll('#mvs_development_directory')).toHaveLength(1)
    expect(environment.get<HTMLTextAreaElement>('#mvs_development_directory').element.value).toBe(
      '../MVS/Development',
    )
    expect(environment.text()).toContain('修改 SDK 路径后，请完全退出并重新打开软件再启动监测。')

    // 隐藏的相机字段仍不单独展示。
    for (const key of hiddenFields) {
      expect(wrapper.find(`#${key}`).exists()).toBe(false)
      expect(wrapper.get('.readonly-section').text()).not.toContain(key)
    }
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
  })

  it('按帧数采集显示目标帧数和独立超时，隐藏采集时长', async () => {
    settings.capture_stop_mode = 'frames'
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 按帧数模式显示目标帧数和共用超时，不显示正常采集时长。
    const camera = wrapper.get('[aria-label="相机采集"]')
    expect(camera.get<HTMLInputElement>('input[value="frames"]').element.checked).toBe(true)
    expect(camera.findAll('.el-form-item__label').map((field) => field.text())).toEqual([
      '采集停止模式',
      '限制相机帧率',
      '曝光时间',
      '增益',
      '帧率',
      '启动拍照延迟',
      '目标帧数',
      '采集超时时间',
    ])
    expect(camera.find('#capture_window_ms').exists()).toBe(false)
    expect(camera.text()).not.toContain('最长采集时长')

    // 目标帧数和采集超时均使用正整数输入。
    const targetFrameInput = wrapper.get<HTMLInputElement>('#capture_target_frame_count')
    expect(targetFrameInput.element.value).toBe('120')
    expect(targetFrameInput.attributes('min')).toBe('1')
    expect(targetFrameInput.attributes('step')).toBe('1')
    expect(targetFrameInput.attributes('max')).toBeUndefined()
    const captureTimeoutInput = wrapper.get<HTMLInputElement>('#capture_timeout_ms')
    expect(captureTimeoutInput.element.value).toBe('3000')
    expect(captureTimeoutInput.attributes('min')).toBe('1')
    expect(captureTimeoutInput.attributes('step')).toBe('1')
    expect(captureTimeoutInput.attributes('max')).toBeUndefined()
    expect(captureTimeoutInput.attributes('disabled')).toBeUndefined()
    expect(wrapper.get('.readonly-section').text()).not.toContain('capture_stop_mode')
    expect(wrapper.get('.readonly-section').text()).not.toContain('capture_target_frame_count')
    expect(wrapper.get('.readonly-section').text()).not.toContain('capture_window_ms')
  })

  it('关闭限制时划掉帧率并提示最大帧率，切换和保存保留目标值', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 关闭限制时保留帧率数字，禁用输入并显示划线和最大帧率提示。
    const frameRateSwitch = wrapper.get('[aria-label="限制相机帧率"]')
    const frameRateInput = wrapper.get<HTMLInputElement>('#camera_frame_rate_fps')
    const frameRateControl = wrapper.get('.frame-rate-unlimited')
    expect(frameRateSwitch.attributes('aria-checked')).toBe('false')
    expect(frameRateInput.element.value).toBe('100')
    expect(frameRateInput.attributes('disabled')).toBeDefined()
    expect(frameRateInput.attributes('step')).toBe('any')
    expect(frameRateInput.attributes('max')).toBeUndefined()
    expect(wrapper.get('.readonly-section').text()).not.toContain('camera_frame_rate')
    expect(wrapper.get('[aria-label="相机采集"]').text()).toContain('FPS')
    expect(wrapper.findAll('.frame-rate-unlimited')).toHaveLength(1)
    expect(wrapper.find('.frame-rate-unlimited #camera_frame_rate_fps').exists()).toBe(true)
    expect(frameRateControl.get('.el-input__prefix-inner .frame-rate-unlimited-value').text()).toBe(
      '100',
    )
    expect(
      frameRateControl
        .get('.el-input__prefix-inner .frame-rate-unlimited-value + .frame-rate-unlimited-label')
        .text(),
    ).toBe('最大帧率')
    expect(frameRateControl.get('.el-input__suffix-inner').text()).toBe('FPS')

    // 开启限制后恢复普通输入，隐藏最大帧率提示。
    await frameRateSwitch.trigger('click')
    expect(frameRateInput.attributes('disabled')).toBeUndefined()
    expect(wrapper.find('.frame-rate-unlimited').exists()).toBe(false)
    expect(wrapper.find('.frame-rate-unlimited-label').exists()).toBe(false)
    expect(frameRateControl.find('.el-input__prefix').exists()).toBe(false)
    expect(frameRateControl.get('.el-input__suffix-inner').text()).toBe('FPS')
    await frameRateInput.setValue('125.5')

    // 多次切换保留小数帧率，并同步切换划线和提示。
    await frameRateSwitch.trigger('click')
    expect(frameRateInput.attributes('disabled')).toBeDefined()
    expect(frameRateInput.element.value).toBe('125.5')
    expect(wrapper.find('.frame-rate-unlimited').exists()).toBe(true)
    expect(frameRateControl.get('.el-input__prefix-inner .frame-rate-unlimited-value').text()).toBe(
      '125.5',
    )
    expect(
      frameRateControl
        .get('.el-input__prefix-inner .frame-rate-unlimited-value + .frame-rate-unlimited-label')
        .text(),
    ).toBe('最大帧率')
    expect(frameRateControl.get('.el-input__suffix-inner').text()).toBe('FPS')
    await frameRateSwitch.trigger('click')
    expect(frameRateInput.element.value).toBe('125.5')
    expect(wrapper.find('.frame-rate-unlimited').exists()).toBe(false)
    expect(wrapper.find('.frame-rate-unlimited-label').exists()).toBe(false)
    expect(frameRateControl.find('.el-input__prefix').exists()).toBe(false)
    expect(frameRateControl.get('.el-input__suffix-inner').text()).toBe('FPS')

    // 保存并重新读取后显示已启用的目标帧率。
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(settings).toMatchObject({
      camera_frame_rate_enabled: true,
      camera_frame_rate_fps: 125.5,
    })
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get('[aria-label="限制相机帧率"]').attributes('aria-checked')).toBe('true')
    expect(wrapper.get<HTMLInputElement>('#camera_frame_rate_fps').element.value).toBe('125.5')
    expect(wrapper.get('#camera_frame_rate_fps').attributes('disabled')).toBeUndefined()
    expect(wrapper.find('.frame-rate-unlimited').exists()).toBe(false)
    expect(wrapper.find('.frame-rate-unlimited-label').exists()).toBe(false)
    expect(wrapper.find('.frame-rate-unlimited-value').exists()).toBe(false)

    // 关闭后仍提交目标值，重新读取后保留数字、划线和最大帧率提示。
    await wrapper.get('[aria-label="限制相机帧率"]').trigger('click')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const saveRequest = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(saveRequest[1]!.body as string).settings).toMatchObject({
      camera_frame_rate_enabled: false,
      camera_frame_rate_fps: 125.5,
    })
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#camera_frame_rate_fps').element.value).toBe('125.5')
    expect(wrapper.get('#camera_frame_rate_fps').attributes('disabled')).toBeDefined()
    expect(wrapper.find('.frame-rate-unlimited').exists()).toBe(true)
    const reloadedFrameRateControl = wrapper.get('.frame-rate-unlimited')
    expect(
      reloadedFrameRateControl.get('.el-input__prefix-inner .frame-rate-unlimited-value').text(),
    ).toBe('125.5')
    expect(
      reloadedFrameRateControl
        .get('.el-input__prefix-inner .frame-rate-unlimited-value + .frame-rate-unlimited-label')
        .text(),
    ).toBe('最大帧率')
    expect(reloadedFrameRateControl.get('.el-input__suffix-inner').text()).toBe('FPS')
    expect(wrapper.text()).toContain('已保存')
  })

  it.each(['0', '-1', ''])('目标帧率 %s 保存失败时保留输入并显示字段错误', async (inputValue) => {
    settings.camera_frame_rate_enabled = true
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 提交输入值，并沿用后端校验错误提示。
    await wrapper.get('#camera_frame_rate_fps').setValue(inputValue)
    const errorMessage = '目标帧率必须为有限正数。'
    vi.mocked(api).mockRejectedValueOnce(new ApiError(errorMessage, 400, 'camera_frame_rate_fps'))
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('#camera_frame_rate_fps').attributes('aria-invalid')).toBe('true')
    expect(wrapper.get<HTMLInputElement>('#camera_frame_rate_fps').element.value).toBe(inputValue)
    expect(wrapper.get('.configuration-footer [role="alert"]').text()).toContain(errorMessage)
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
  })

  it('非有限目标帧率保留原文，修正后恢复数字输入并清除字段错误', async () => {
    settings.camera_frame_rate_enabled = true
    settings.camera_frame_rate_fps = 'Infinity'
    vi.mocked(api).mockResolvedValueOnce({
      settings: structuredClone(settings),
      revision: 'revision-1',
      restart_required: false,
      invalid_fields: [
        {
          field: 'camera_frame_rate_fps',
          raw_value: 'Infinity',
          message: '配置包含非有限数值，请输入有效数字。',
        },
      ],
    })

    // 原样显示配置中的非有限数值和字段错误。
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#camera_frame_rate_fps').element.value).toBe('Infinity')
    expect(wrapper.get('#camera_frame_rate_fps').attributes('type')).toBe('text')
    expect(wrapper.get('#camera_frame_rate_fps').attributes('aria-invalid')).toBe('true')

    // 修正后恢复数字输入，保存有限正数。
    await wrapper.get('#camera_frame_rate_fps').setValue('0.5')
    expect(wrapper.get('#camera_frame_rate_fps').attributes('type')).toBe('number')
    expect(wrapper.get('#camera_frame_rate_fps').attributes('aria-invalid')).toBe('false')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(settings.camera_frame_rate_fps).toBe(0.5)
    expect(wrapper.text()).not.toContain('camera_frame_rate_fps = Infinity')
  })

  it('非有限数值的停止模式修正为单选值后清除字段错误', async () => {
    settings.capture_stop_mode = 'NaN'
    vi.mocked(api).mockResolvedValueOnce({
      settings: structuredClone(settings),
      revision: 'revision-1',
      restart_required: false,
      invalid_fields: [
        {
          field: 'capture_stop_mode',
          raw_value: 'NaN',
          message: '配置包含非有限数值，请输入有效数字。',
        },
      ],
    })

    // 读取后端保留的非法模式，并显示对应字段错误。
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.get('#capture_stop_mode').attributes('aria-invalid')).toBe('true')
    expect(wrapper.text()).toContain('capture_stop_mode = NaN')

    // 选择合法模式后清除读取错误，并保留当前选中的模式。
    await wrapper.get('input[value="frames"]').setValue()
    expect(wrapper.get('#capture_stop_mode').attributes('aria-invalid')).toBe('false')
    expect(wrapper.text()).not.toContain('capture_stop_mode = NaN')
    expect(wrapper.get<HTMLInputElement>('input[value="frames"]').element.checked).toBe(true)
  })

  it('切换模式保留目标帧数、时长和共用超时，保存后重新读取', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 在时间模式修改采集时长和独立超时。
    await wrapper.get('#capture_window_ms').setValue('3500')
    await wrapper.get('#capture_timeout_ms').setValue('5000')

    // 切到帧数模式时隐藏时长，继续编辑目标帧数和超时。
    await wrapper.get('input[value="frames"]').setValue()
    expect(wrapper.find('#capture_window_ms').exists()).toBe(false)
    await wrapper.get('#capture_target_frame_count').setValue('240')
    expect(wrapper.get<HTMLInputElement>('#capture_timeout_ms').element.value).toBe('5000')
    await wrapper.get('#capture_timeout_ms').setValue('6000')

    // 切回时间模式后保留隐藏的帧数与共用超时。
    await wrapper.get('input[value="duration"]').setValue()
    expect(wrapper.find('#capture_target_frame_count').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('#capture_window_ms').element.value).toBe('3500')
    expect(wrapper.get<HTMLInputElement>('#capture_timeout_ms').element.value).toBe('6000')

    // 再次切换后保留目标帧数，采集时长仍随草稿提交。
    await wrapper.get('#capture_window_ms').setValue('4000')
    await wrapper.get('input[value="frames"]').setValue()
    expect(wrapper.get<HTMLInputElement>('#capture_target_frame_count').element.value).toBe('240')
    expect(wrapper.find('#capture_window_ms').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('#capture_timeout_ms').element.value).toBe('6000')

    // 保存完整相机草稿，并通过原有读取操作恢复相同模式。
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(settings).toMatchObject({
      capture_stop_mode: 'frames',
      capture_target_frame_count: 240,
      capture_window_ms: 4000,
      capture_timeout_ms: 6000,
    })
    expect(wrapper.get('[role="status"]').text()).toBe('配置已保存，下次启动监测时生效。')
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('input[value="frames"]').element.checked).toBe(true)
    expect(wrapper.get<HTMLInputElement>('#capture_target_frame_count').element.value).toBe('240')
    expect(wrapper.get<HTMLInputElement>('#capture_timeout_ms').element.value).toBe('6000')
    await wrapper.get('input[value="duration"]').setValue()
    expect(wrapper.get<HTMLInputElement>('#capture_window_ms').element.value).toBe('4000')
  })

  it('ROI 始终可编辑，保存并重新读取四个必填参数', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#capture_start_delay_ms').element.value).toBe('1800')
    expect(wrapper.get<HTMLInputElement>('#capture_window_ms').element.value).toBe('2000')
    expect(wrapper.get('[aria-label="OCR 诊断模式"]').attributes('aria-checked')).toBe('true')

    // 识别区域没有开关，四个参数始终必填。
    expect(wrapper.find('[aria-label="启用识别区域"]').exists()).toBe(false)
    for (const field of ['roi.x', 'roi.y', 'roi.w', 'roi.h']) {
      const input = wrapper.get<HTMLInputElement>(`[id="${field}"]`)
      expect(input.element.required).toBe(true)
      expect(input.element.disabled).toBe(false)
    }
    await wrapper.get('[aria-label="OCR 诊断模式"]').trigger('click')
    expect(wrapper.get('[id="roi.x"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get<HTMLInputElement>('[id="roi.x"]').element.value).toBe('12')
    await wrapper.get('#capture_start_delay_ms').setValue('2500')
    await wrapper.get('#capture_window_ms').setValue('3000')
    await wrapper.get('#capture_timeout_ms').setValue('4000')
    await wrapper.get('#mvs_development_directory').setValue('D:/相机 SDK/MVS/Development')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(settings).toMatchObject({
      capture_start_delay_ms: 2500,
      capture_window_ms: 3000,
      capture_timeout_ms: 4000,
      'roi.x': 12,
      'roi.w': 800,
      'diagnostics.enabled': false,
      mvs_development_directory: 'D:/相机 SDK/MVS/Development',
    })

    expect(wrapper.get('[role="status"]').text()).toBe(
      'SDK 路径已保存，请完全退出并重新打开软件后再启动监测。',
    )

    // 重新读取后显示已保存值，坐标仍可编辑。
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#capture_start_delay_ms').element.value).toBe('2500')
    expect(wrapper.get<HTMLInputElement>('#capture_window_ms').element.value).toBe('3000')
    expect(wrapper.get<HTMLInputElement>('#capture_timeout_ms').element.value).toBe('4000')
    expect(wrapper.get<HTMLTextAreaElement>('#mvs_development_directory').element.value).toBe(
      'D:/相机 SDK/MVS/Development',
    )
    expect(wrapper.get('[id="roi.x"]').attributes('disabled')).toBeUndefined()
  })

  it.each([0, 1800, 3200, 10000])(
    '启动拍照延迟 %s 毫秒按整数提交且保留隐藏的目标帧数',
    async (startDelay) => {
      wrapper = mount(ConfigurationView)
      await flushPromises()

      // 提交当前延迟和采集时长，保留原有配置保存协议。
      await wrapper.get('#capture_start_delay_ms').setValue(String(startDelay))
      await wrapper.get('#capture_window_ms').setValue('2500')
      await wrapper.get('form').trigger('submit')
      await flushPromises()
      const saveRequest = vi
        .mocked(api)
        .mock.calls.find(([, options]) => options?.method === 'PUT')!
      const savedConfiguration = JSON.parse(saveRequest[1]!.body as string)
      expect(savedConfiguration.settings).toMatchObject({
        capture_start_delay_ms: startDelay,
        capture_stop_mode: 'duration',
        capture_target_frame_count: 120,
        capture_window_ms: 2500,
        capture_timeout_ms: 3000,
      })
      expect(savedConfiguration.revision).toBe('revision-1')
      expect(wrapper.get('[role="status"]').text()).toBe('配置已保存，下次启动监测时生效。')
    },
  )

  it.each([
    ['capture_start_delay_ms', '-1', '启动拍照延迟必须为非负整数。'],
    ['capture_start_delay_ms', '1.5', '启动拍照延迟必须为非负整数。'],
    ['capture_window_ms', '0', '采集时长必须为正整数。'],
    ['capture_timeout_ms', '0', '采集超时时间必须为正整数。'],
    ['capture_timeout_ms', '1.5', '采集超时时间必须为正整数。'],
    ['capture_timeout_ms', '2000', '采集超时时间必须大于采集时长。'],
    ['capture_target_frame_count', '0', '目标帧数必须为正整数。'],
    ['capture_target_frame_count', '1.5', '目标帧数必须为正整数。'],
  ])('相机配置 %s 校验失败时保留输入并标记字段', async (field, inputValue, errorMessage) => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 目标帧数校验在对应的按帧数模式展示。
    if (field === 'capture_target_frame_count') {
      await wrapper.get('input[value="frames"]').setValue()
    }

    // 提交原始输入，并在对应配置项展示后端校验错误。
    await wrapper.get(`#${field}`).setValue(inputValue)
    vi.mocked(api).mockRejectedValueOnce(new ApiError(errorMessage, 400, field))
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get(`#${field}`).attributes('aria-invalid')).toBe('true')
    expect(wrapper.get<HTMLInputElement>(`#${field}`).element.value).toBe(inputValue)
    expect(wrapper.get('.configuration-footer [role="alert"]').text()).toContain(errorMessage)
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
  })

  it('帧数模式采集超时保存失败时保留输入并显示字段错误', async () => {
    settings.capture_stop_mode = 'frames'
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 帧数模式提交独立超时输入，并显示后端字段错误。
    await wrapper.get('#capture_timeout_ms').setValue('0')
    const errorMessage = '采集超时时间必须为正整数。'
    vi.mocked(api).mockRejectedValueOnce(new ApiError(errorMessage, 400, 'capture_timeout_ms'))
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('#capture_timeout_ms').attributes('aria-invalid')).toBe('true')
    expect(wrapper.get<HTMLInputElement>('#capture_timeout_ms').element.value).toBe('0')
    expect(wrapper.get('.configuration-footer [role="alert"]').text()).toContain(errorMessage)
    expect(wrapper.get<HTMLInputElement>('input[value="frames"]').element.checked).toBe(true)
  })

  it('SDK 路径保存后，保存普通参数、重新读取和重进页面仍提示重启', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#mvs_development_directory').setValue('D:/new-sdk')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const restartMessage = 'SDK 路径已保存，请完全退出并重新打开软件后再启动监测。'
    expect(wrapper.get('[role="status"]').text()).toBe(restartMessage)

    // 后续普通参数保存继续展示后端保留的重启要求。
    await wrapper.get('#camera_exposure_time_us').setValue('160')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toBe(restartMessage)
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toBe(restartMessage)

    // 重建页面后从读取接口恢复提示。
    wrapper.unmount()
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toBe(restartMessage)
  })

  it('未保存草稿经过 KeepAlive 切页和保存失败后仍提醒重启', async () => {
    const showConfiguration = ref(true)
    const host = defineComponent({
      components: { ConfigurationView },
      setup: () => ({ showConfiguration }),
      template:
        '<KeepAlive><ConfigurationView v-if="showConfiguration" /><div v-else>另一页</div></KeepAlive>',
    })
    wrapper = mount(host)
    await flushPromises()
    await wrapper.get('#mvs_development_directory').setValue('D:/new-sdk')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('.configuration-restart-reminder').text()).toContain(
      '请完全退出并重新打开软件',
    )

    // 修改数值和开关后保留重启提醒，不提交草稿。
    await wrapper.get('#camera_exposure_time_us').setValue('160')
    await wrapper.get('[aria-label="OCR 诊断模式"]').trigger('click')
    expect(wrapper.find('.configuration-restart-reminder').exists()).toBe(true)
    vi.mocked(api).mockClear()
    showConfiguration.value = false
    await nextTick()
    showConfiguration.value = true
    await nextTick()
    await flushPromises()

    // 缓存返回不重新读取，草稿和重启提醒仍保留。
    expect(api).not.toHaveBeenCalled()
    expect(wrapper.get<HTMLInputElement>('#camera_exposure_time_us').element.value).toBe('160')
    expect(wrapper.text()).toContain('有未保存的修改')
    expect(wrapper.find('.configuration-restart-reminder').exists()).toBe(true)

    // 保存失败时同时显示字段错误与重启提醒。
    vi.mocked(api).mockRejectedValueOnce(
      new ApiError('曝光时间校验失败', 400, 'camera_exposure_time_us'),
    )
    await wrapper.get('form').trigger('submit')
    expect(wrapper.find('.configuration-restart-reminder').exists()).toBe(true)
    await flushPromises()
    expect(wrapper.get('.configuration-footer [role="alert"]').text()).toContain('曝光时间校验失败')
    expect(wrapper.find('.configuration-restart-reminder').exists()).toBe(true)
    expect(wrapper.get<HTMLInputElement>('#camera_exposure_time_us').element.value).toBe('160')
  })

  it('读取失败保留重启提醒，成功读取已清除的后端状态后移除提醒', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#mvs_development_directory').setValue('D:/new-sdk')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    // 配置读取失败不清除已知的重启要求。
    vi.mocked(api).mockRejectedValueOnce(new ApiError('读取失败', 500))
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.find('.configuration-restart-reminder').exists()).toBe(true)

    // 后端成功返回无需重启时，页面同步清除提醒。
    vi.mocked(api).mockResolvedValueOnce({
      settings: structuredClone(settings),
      revision: 'revision-2',
      restart_required: false,
    })
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.find('.configuration-restart-reminder').exists()).toBe(false)
  })

  it('SDK 路径被拒绝时保留草稿并标记路径输入框', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#mvs_development_directory').setValue('D:/missing-sdk')
    vi.mocked(api).mockRejectedValueOnce(
      new ApiError(
        '未找到官方 Python 绑定文件：D:/missing-sdk/Samples/Python/MvImport/MvCameraControl_class.py',
        400,
        'mvs_development_directory',
      ),
    )
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    // 保存失败后保留用户输入，不显示成功提示。
    expect(wrapper.get<HTMLTextAreaElement>('#mvs_development_directory').element.value).toBe(
      'D:/missing-sdk',
    )
    expect(wrapper.get('#mvs_development_directory').attributes('aria-invalid')).toBe('true')
    expect(wrapper.get('.configuration-footer [role="alert"]').text()).toContain(
      '未找到官方 Python 绑定文件',
    )
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
    expect(settings.mvs_development_directory).toBe('../MVS/Development')
  })

  it.each([
    [null, null, null, null],
    ['Line2', 'Strobe', 'ExposureStartActive', true],
    ['SiteLine', 'SiteMode', 'SiteSource', false],
  ])('隐藏相机配置 %s / %s / %s / %s 在保存前后保持原值', async (...values) => {
    const hidden = Object.fromEntries(hiddenFields.map((key, index) => [key, values[index]]))
    Object.assign(settings, hidden)
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 可见字段可以修改，隐藏字段保留原有类型和值。
    await wrapper.get('#camera_exposure_time_us').setValue('160')
    await wrapper.get('#camera_gain').setValue('1.5')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    expect(JSON.parse(save[1]!.body as string)).toMatchObject({
      settings: { ...hidden, camera_exposure_time_us: 160, camera_gain: 1.5 },
      revision: 'revision-1',
    })
    expect(settings).toMatchObject(hidden)
    expect(wrapper.get('[role="status"]').text()).toBe('配置已保存，下次启动监测时生效。')
    expect(wrapper.text()).toContain('已保存')

    // 重新读取后继续保留已保存的隐藏值。
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#camera_exposure_time_us').element.value).toBe('160')
  })

  it('清空曝光和增益仍提交 null，可见字段错误保留输入和标记', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#camera_exposure_time_us').setValue('')
    await wrapper.get('#camera_gain').setValue('')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(save[1]!.body as string).settings).toMatchObject({
      camera_exposure_time_us: null,
      camera_gain: null,
    })
    await wrapper.get('#camera_gain').setValue('-1')
    vi.mocked(api).mockRejectedValueOnce(new ApiError('增益不能为负数。', 400, 'camera_gain'))
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('#camera_gain').attributes('aria-invalid')).toBe('true')
    expect(wrapper.get<HTMLInputElement>('#camera_gain').element.value).toBe('-1')
    expect(wrapper.get('[role="alert"]').text()).toContain('增益不能为负数。')
  })

  it('隐藏字段的后端错误仍显示在全局反馈区，并保留当前草稿', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#camera_gain').setValue('2')
    vi.mocked(api).mockRejectedValueOnce(
      new ApiError('启用相机频闪时必须配置 camera_line_source。', 400, 'camera_line_source'),
    )
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('.configuration-footer [role="alert"]').text()).toContain(
      '启用相机频闪时必须配置 camera_line_source。',
    )
    expect(wrapper.get<HTMLInputElement>('#camera_gain').element.value).toBe('2')
    expect(wrapper.text()).toContain('有未保存的修改')
    expect(wrapper.find('#camera_line_source').exists()).toBe(false)
  })
})
