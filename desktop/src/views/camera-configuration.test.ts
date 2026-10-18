import { defineComponent, ref, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { api, ApiError } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Configuration } from '../lib/types'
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
    camera_exposure_time_us: 80,
    camera_gain: 0,
    capture_start_delay_ms: 1800,
    capture_window_ms: 2000,
    'roi.enabled': true,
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
  it('显示曝光、增益、启动延迟和时长，不显示目标帧数和隐藏字段', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const camera = wrapper.get('[aria-label="相机采集"]')
    expect(camera.findAll('.el-form-item__label').map((field) => field.text())).toEqual([
      '曝光时间',
      '增益',
      '启动拍照延迟',
      '采集时长',
    ])
    expect(camera.findAll('input')).toHaveLength(4)
    expect(camera.find('select').exists()).toBe(false)
    expect(camera.text()).toContain('启动拍照延迟从 START 信号开始计算；采集时长不包含等待时间。')
    expect(wrapper.find('#capture_target_frame_count').exists()).toBe(false)
    expect(wrapper.get('.readonly-section').text()).not.toContain('capture_target_frame_count')
    expect(wrapper.get('#capture_start_delay_ms').attributes('step')).toBe('1')
    expect(wrapper.get('#capture_start_delay_ms').attributes('min')).toBe('0')
    expect(wrapper.get('#capture_start_delay_ms').attributes('max')).toBe('10000')
    expect(wrapper.get('#capture_window_ms').attributes('step')).toBe('1')
    expect(wrapper.get('#capture_window_ms').attributes('min')).toBe('1')
    expect(wrapper.get('#capture_window_ms').attributes('max')).toBe('5000')
    for (const key of hiddenFields) {
      expect(wrapper.find(`#${key}`).exists()).toBe(false)
      expect(wrapper.get('.readonly-section').text()).not.toContain(key)
    }
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
  })

  it('读取实际值，关闭 ROI 保留坐标，保存并重新读取新配置', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#capture_start_delay_ms').element.value).toBe('1800')
    expect(wrapper.get<HTMLInputElement>('#capture_window_ms').element.value).toBe('2000')
    expect(wrapper.get('[aria-label="OCR 诊断模式"]').attributes('aria-checked')).toBe('true')

    // 关闭识别区域后禁用坐标，诊断开关独立修改。
    await wrapper.get('[aria-label="启用识别区域"]').trigger('click')
    await wrapper.get('[aria-label="OCR 诊断模式"]').trigger('click')
    expect(wrapper.get('[id="roi.x"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get<HTMLInputElement>('[id="roi.x"]').element.value).toBe('12')
    await wrapper.get('#capture_start_delay_ms').setValue('2500')
    await wrapper.get('#capture_window_ms').setValue('3000')
    await wrapper.get('#mvs_development_directory').setValue('D:/相机 SDK/MVS/Development')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(settings).toMatchObject({
      capture_start_delay_ms: 2500,
      capture_window_ms: 3000,
      'roi.enabled': false,
      'roi.x': 12,
      'roi.w': 800,
      'diagnostics.enabled': false,
      mvs_development_directory: 'D:/相机 SDK/MVS/Development',
    })

    expect(wrapper.get('[role="status"]').text()).toBe(
      'SDK 路径已保存，请完全退出并重新打开软件后再启动监测。',
    )

    // 重新读取后显示已保存值，再开启 ROI 恢复输入。
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#capture_start_delay_ms').element.value).toBe('2500')
    expect(wrapper.get<HTMLInputElement>('#capture_window_ms').element.value).toBe('3000')
    expect(wrapper.get<HTMLTextAreaElement>('#mvs_development_directory').element.value).toBe(
      'D:/相机 SDK/MVS/Development',
    )
    await wrapper.get('[aria-label="启用识别区域"]').trigger('click')
    expect(wrapper.get('[id="roi.x"]').attributes('disabled')).toBeUndefined()
  })

  it.each([0, 1800, 3200, 10000])(
    '启动拍照延迟 %s 毫秒按整数提交且不提交目标帧数',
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
        capture_window_ms: 2500,
      })
      expect(savedConfiguration.settings).not.toHaveProperty('capture_target_frame_count')
      expect(savedConfiguration.revision).toBe('revision-1')
      expect(wrapper.get('[role="status"]').text()).toBe('配置已保存，下次启动监测时生效。')
    },
  )

  it.each([
    ['capture_start_delay_ms', '-1', '启动拍照延迟必须为非负整数。'],
    ['capture_start_delay_ms', '1.5', '启动拍照延迟必须为非负整数。'],
    ['capture_window_ms', '0', '采集时长必须为正整数。'],
  ])('相机配置 %s 校验失败时保留输入并标记字段', async (field, inputValue, errorMessage) => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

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
    await wrapper.get('[aria-label="启用识别区域"]').trigger('click')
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
    expect(wrapper.text()).toContain('有未保存修改')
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
    expect(wrapper.text()).toContain('已与配置同步')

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
    expect(wrapper.text()).toContain('有未保存修改')
    expect(wrapper.find('#camera_line_source').exists()).toBe(false)
  })
})
