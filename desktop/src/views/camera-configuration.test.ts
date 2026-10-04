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

const fields = [
  ['camera_line_selector', 'Line2', '线路选择器'],
  ['camera_line_mode', 'Strobe', '线路模式'],
  ['camera_line_source', 'ExposureStartActive', '线路信号源'],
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

describe('相机线路选项', () => {
  it('只列出项目已有预设，并保留设备默认、自定义、数值输入和频闪三态', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()

    // 三个枚举字段提供预设和自定义入口，空值不会自动选中预设。
    for (const [key, preset] of fields) {
      const select = wrapper.get<HTMLSelectElement>(`select#${key}`)
      expect(select.element.value).toBe('')
      expect(select.findAll('option').map((option) => option.attributes('value'))).toEqual([
        '',
        preset,
        'custom',
      ])
      expect(select.text()).toContain(`${preset}（项目预设）`)
      expect(wrapper.find(`#${key}-custom`).exists()).toBe(false)
    }

    // 本次变更不把连续数值改成选项，也不合并频闪的空值与关闭状态。
    expect(wrapper.get('#camera_exposure_time_us').attributes('type')).toBe('number')
    expect(wrapper.get('#camera_gain').attributes('type')).toBe('number')
    expect(
      wrapper
        .get('#camera_strobe_enabled')
        .findAll('option')
        .map((item) => item.text()),
    ).toEqual(['沿用设备设置', '开启', '关闭'])
    expect(wrapper.text()).toContain('线路预设以现场 MVS 支持为准')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()
  })

  it.each(fields)(
    '%s 的项目预设正确回显，切换和清空按原有字符串与 null 提交',
    async (key, preset) => {
      settings[key] = preset
      wrapper = mount(ConfigurationView)
      await flushPromises()
      const select = wrapper.get<HTMLSelectElement>(`#${key}`)
      expect(select.element.value).toBe(preset)
      expect(getButton('保存配置').attributes('disabled')).toBeDefined()

      // 沿用设备设置提交 null，不提交显示文案或入口标识。
      await select.setValue('')
      await getButton('校验配置').trigger('click')
      await flushPromises()
      expect(
        JSON.parse(vi.mocked(api).mock.calls.at(-1)![1]!.body as string).settings[key],
      ).toBeNull()

      // 再次选择预设提交精确 SDK 字符串，恢复初始值后草稿不再脏。
      await select.setValue(preset)
      await getButton('校验配置').trigger('click')
      await flushPromises()
      expect(JSON.parse(vi.mocked(api).mock.calls.at(-1)![1]!.body as string).settings[key]).toBe(
        preset,
      )
      expect(getButton('保存配置').attributes('disabled')).toBeDefined()
    },
  )

  it.each(fields)(
    '%s 的已有自定义值可见且原样保存，前端不添加硬件白名单',
    async (key, preset, label) => {
      const customValue = `Site${preset}`
      settings[key] = customValue
      wrapper = mount(ConfigurationView)
      await flushPromises()
      expect(wrapper.get<HTMLSelectElement>(`#${key}`).element.value).toBe('custom')
      const input = wrapper.get<HTMLInputElement>(`#${key}-custom`)
      expect(input.element.value).toBe(customValue)
      expect(input.attributes('aria-label')).toBe(`${label}自定义值`)
      expect(input.attributes('aria-describedby')).toBe(`${key}-hint`)
      expect(getButton('保存配置').attributes('disabled')).toBeDefined()

      // 只改其他字段并保存，已有设备值不能被预设或空值替换。
      await wrapper.get('#modbus_serial_port').setValue('COM8')
      await wrapper.get('form').trigger('submit')
      await flushPromises()
      const save = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
      expect(JSON.parse(save[1]!.body as string).settings[key]).toBe(customValue)
      expect(wrapper.get<HTMLInputElement>(`#${key}-custom`).element.value).toBe(customValue)
      expect(wrapper.text()).toContain('已与配置同步')
    },
  )

  it('自定义入口不修改配置，输入恰好匹配预设时仍保持编辑，清空仍提交 null', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const select = wrapper.get<HTMLSelectElement>('#camera_line_selector')
    await select.setValue('custom')
    expect(getButton('保存配置').attributes('disabled')).toBeDefined()

    // 进入自定义只是展开输入，不把入口标识写入草稿。
    await getButton('校验配置').trigger('click')
    await flushPromises()
    expect(
      JSON.parse(vi.mocked(api).mock.calls.at(-1)![1]!.body as string).settings
        .camera_line_selector,
    ).toBeNull()

    // 输入经过预设值时保留输入框，允许继续键入其他实际设备值。
    const input = wrapper.get<HTMLInputElement>('#camera_line_selector-custom')
    await input.setValue('Line2')
    expect(select.element.value).toBe('custom')
    expect(wrapper.find('#camera_line_selector-custom').exists()).toBe(true)
    await input.setValue('Line20')
    await getButton('校验配置').trigger('click')
    await flushPromises()
    expect(
      JSON.parse(vi.mocked(api).mock.calls.at(-1)![1]!.body as string).settings
        .camera_line_selector,
    ).toBe('Line20')

    // 自定义输入的清空沿用原先 null 语义，选择预设后关闭自定义输入。
    await input.setValue('')
    await getButton('校验配置').trigger('click')
    await flushPromises()
    expect(
      JSON.parse(vi.mocked(api).mock.calls.at(-1)![1]!.body as string).settings
        .camera_line_selector,
    ).toBeNull()
    await select.setValue('Line2')
    expect(wrapper.find('#camera_line_selector-custom').exists()).toBe(false)
    await select.setValue('custom')
    expect(wrapper.get<HTMLInputElement>('#camera_line_selector-custom').element.value).toBe(
      'Line2',
    )
  })

  it.each(fields)('%s 读取的自定义值可连续编辑，并在保存和重新读取后保留', async (key, preset) => {
    settings[key] = `Site${preset}`
    wrapper = mount(ConfigurationView)
    await flushPromises()
    const input = wrapper.get<HTMLInputElement>(`#${key}-custom`)

    // 已有自定义值经过预设或空值时，保留同一输入节点供用户继续编辑。
    await input.setValue(preset)
    expect(wrapper.get<HTMLSelectElement>(`#${key}`).element.value).toBe('custom')
    expect(wrapper.get(`#${key}-custom`).element).toBe(input.element)
    await input.setValue('')
    expect(wrapper.get<HTMLSelectElement>(`#${key}`).element.value).toBe('custom')
    expect(wrapper.get(`#${key}-custom`).element).toBe(input.element)
    await getButton('校验配置').trigger('click')
    await flushPromises()
    expect(
      JSON.parse(vi.mocked(api).mock.calls.at(-1)![1]!.body as string).settings[key],
    ).toBeNull()

    // 新输入的设备值完成保存和重新读取后，仍以自定义值原样回显。
    const customValue = `Updated${preset}`
    await input.setValue(customValue)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    expect(JSON.parse(save[1]!.body as string).settings[key]).toBe(customValue)
    await getButton('重新读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLSelectElement>(`#${key}`).element.value).toBe('custom')
    expect(wrapper.get<HTMLInputElement>(`#${key}-custom`).element.value).toBe(customValue)
    expect(wrapper.text()).toContain('已与配置同步')
  })

  it('重新读取可取消并保留自定义草稿，确认读取后回显新配置', async () => {
    wrapper = mount(ConfigurationView, {
      global: {
        stubs: {
          AppDialog: {
            props: ['open'],
            template: '<section v-if="open"><slot /></section>',
          },
        },
      },
    })
    await flushPromises()
    await wrapper.get('#camera_line_mode').setValue('custom')
    await wrapper.get('#camera_line_mode-custom').setValue('SiteMode')
    await getButton('重新读取').trigger('click')
    await getButton('保留草稿').trigger('click')
    expect(wrapper.get<HTMLInputElement>('#camera_line_mode-custom').element.value).toBe('SiteMode')

    // 明确放弃草稿后清除自定义入口状态，使用重新读取到的值。
    settings.camera_line_mode = 'Strobe'
    await getButton('重新读取').trigger('click')
    await getButton('放弃草稿并读取').trigger('click')
    await flushPromises()
    expect(wrapper.get<HTMLSelectElement>('#camera_line_mode').element.value).toBe('Strobe')
    expect(wrapper.find('#camera_line_mode-custom').exists()).toBe(false)
    expect(wrapper.text()).toContain('已与配置同步')
  })

  it('后端线路校验失败时保留自定义值并标记对应控件', async () => {
    wrapper = mount(ConfigurationView)
    await flushPromises()
    await wrapper.get('#camera_line_source').setValue('custom')
    await wrapper.get('#camera_line_source-custom').setValue(' ')
    await wrapper.get('#camera_strobe_enabled').setValue('true')
    vi.mocked(api).mockRejectedValueOnce(
      new ApiError('启用相机频闪时必须配置 camera_line_source。', 400, 'camera_line_source'),
    )
    await getButton('校验配置').trigger('click')
    await flushPromises()

    // 校验结果不清空现场输入，选择器与自定义输入都标记服务端错误。
    expect(wrapper.get('#camera_line_source').attributes('aria-invalid')).toBe('true')
    const input = wrapper.get<HTMLInputElement>('#camera_line_source-custom')
    expect(input.attributes('aria-invalid')).toBe('true')
    expect(input.element.value).toBe(' ')
    expect(wrapper.text()).toContain('启用相机频闪时必须配置 camera_line_source。')
    expect(wrapper.text()).toContain('有未保存修改')
  })
})
