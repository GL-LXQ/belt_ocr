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
    camera_line_selector: null,
    camera_line_mode: null,
    camera_line_source: null,
    camera_strobe_enabled: null,
    modbus_serial_port: 'COM3',
  }
  vi.mocked(api).mockReset()
  vi.mocked(api).mockImplementation(async (path, options) => {
    if (path === '/machines') return { machines: [] }
    if (options?.method === 'PUT') {
      settings = { ...settings, ...JSON.parse(options.body as string).settings }
    }
    return { settings: structuredClone(settings), revision: 'revision-1' }
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('相机采集精简', () => {
  it('只显示曝光时间和增益，不在只读参数中重新显示隐藏字段', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const camera = wrapper.get('[aria-label="相机采集"]')
    expect(camera.findAll('.el-form-item__label').map((field) => field.text())).toEqual([
      '曝光时间',
      '增益',
    ])
    expect(camera.findAll('input')).toHaveLength(2)
    expect(camera.find('select').exists()).toBe(false)
    for (const key of hiddenFields) {
      expect(wrapper.find(`#${key}`).exists()).toBe(false)
      expect(wrapper.get('.readonly-section').text()).not.toContain(key)
    }
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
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
    await getButton('校验配置').trigger('click')
    await flushPromises()
    const validation = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(validation[1]!.body as string).settings).toMatchObject(hidden)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    expect(JSON.parse(save[1]!.body as string)).toMatchObject({
      settings: { ...hidden, camera_exposure_time_us: 160, camera_gain: 1.5 },
      revision: 'revision-1',
    })
    expect(settings).toMatchObject(hidden)
    expect(wrapper.text()).toContain('已与配置同步')

    // 重新读取和再次校验继续保留隐藏值。
    await getButton('重新读取').trigger('click')
    await flushPromises()
    await getButton('校验配置').trigger('click')
    await flushPromises()
    const revalidation = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(revalidation[1]!.body as string).settings).toMatchObject(hidden)
    expect(wrapper.get<HTMLInputElement>('#camera_exposure_time_us').element.value).toBe('160')
  })

  it('清空曝光和增益仍提交 null，可见字段错误保留输入和标记', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#camera_exposure_time_us').setValue('')
    await wrapper.get('#camera_gain').setValue('')
    await getButton('校验配置').trigger('click')
    await flushPromises()
    const validation = vi.mocked(api).mock.calls.at(-1)!
    expect(JSON.parse(validation[1]!.body as string).settings).toMatchObject({
      camera_exposure_time_us: null,
      camera_gain: null,
    })
    await wrapper.get('#camera_gain').setValue('-1')
    vi.mocked(api).mockRejectedValueOnce(new ApiError('增益不能为负数。', 400, 'camera_gain'))
    await getButton('校验配置').trigger('click')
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
    await getButton('校验配置').trigger('click')
    await flushPromises()
    expect(wrapper.get('.configuration-footer [role="alert"]').text()).toContain(
      '启用相机频闪时必须配置 camera_line_source。',
    )
    expect(wrapper.get<HTMLInputElement>('#camera_gain').element.value).toBe('2')
    expect(wrapper.text()).toContain('有未保存修改')
    expect(wrapper.find('#camera_line_source').exists()).toBe(false)
  })
})
