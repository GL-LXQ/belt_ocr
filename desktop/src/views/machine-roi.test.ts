import { defineComponent, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { api, ApiError } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Machine, MachineDefaults, Snapshot } from '../lib/types'
import { findSelect } from '../testControls'
import MachinesView from './MachinesView.vue'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const DialogHarness = defineComponent({
  props: ['modelValue', 'title'],
  template: '<section v-if="modelValue" role="dialog" :aria-label="title"><slot /></section>',
})
const machines: Machine[] = [
  {
    capture_fps: 10,
    cold_start_duration_ms: 1500,
    cold_start_interval_ms: 50,
    id: 1,
    machine_name: '甲机',
    camera_serial: 'CAM1',
    frequency_meter_serial: 'FREQ1',
    di_channel: 0,
    enabled: true,
    remark: '',
    roi_x: 0,
    roi_y: 436,
    roi_width: 1280,
    roi_height: 192,
    motion_roi_top: 465,
    motion_roi_bottom: 580,
    frequency_roi_x: 0,
    frequency_roi_y: 15,
    frequency_roi_width: 430,
    frequency_roi_height: 320,
    frequency_exposure: -6,
  },
  {
    capture_fps: 10,
    cold_start_duration_ms: 1500,
    cold_start_interval_ms: 50,
    id: 2,
    machine_name: '乙机',
    camera_serial: 'CAM2',
    frequency_meter_serial: 'FREQ2',
    di_channel: 1,
    enabled: true,
    remark: '',
    roi_x: 160,
    roi_y: 200,
    roi_width: 640,
    roi_height: 400,
    motion_roi_top: 230,
    motion_roi_bottom: 360,
    frequency_roi_x: 20,
    frequency_roi_y: 0,
    frequency_roi_width: 500,
    frequency_roi_height: 340,
    frequency_exposure: -8,
  },
]
let wrapper: VueWrapper | undefined
const defaults: MachineDefaults = {
  cold_start_duration_ms: 1500,
  cold_start_interval_ms: 50,
  roi_x: 12,
  roi_y: 24,
  roi_width: 800,
  roi_height: 300,
  motion_roi_top: 42,
  motion_roi_bottom: 200,
  frequency_roi_x: 6,
  frequency_roi_y: 8,
  frequency_roi_width: 320,
  frequency_roi_height: 200,
  frequency_exposure: -11,
}

/** 挂载保留真实区域表单的机器页面。 */
async function openPage() {
  wrapper = mount(MachinesView, {
    attachTo: document.body,
    global: { stubs: { ElDialog: DialogHarness } },
  })
  await flushPromises()
}

/** 根据按钮文字执行页面操作。 */
async function clickButton(label: string) {
  const button = wrapper!.findAll('button').find((candidate) => candidate.text() === label)!
  await button.trigger('click')
  await flushPromises()
}

beforeEach(() => {
  runtime.value = null
  vi.mocked(api).mockReset()
  vi.mocked(api).mockImplementation(async (path, options) => {
    if (path === '/machines/defaults') return { ...defaults }
    if (options?.method) return { machine_id: 1 }
    return { machines: structuredClone(machines) }
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('单机识别区域', () => {
  it('列表隐藏皮带相机 ROI 列，编辑保留各机独立草稿且不读取新建默认值', async () => {
    await openPage()
    expect(wrapper!.findAll('th').map((column) => column.text())).not.toContain('皮带相机 ROI')
    expect(wrapper!.text()).not.toContain('1280 × 192 px')
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    await wrapper!.get('#machine-roi_width').setValue('1000')
    await wrapper!.get('#machine-motion_roi_top').setValue('500')
    await wrapper!.get('#machine-frequency_roi_width').setValue('400')
    await wrapper!.get('#machine-frequency_exposure').setValue('-5')
    await clickButton('稍后继续')
    await wrapper!.get('[aria-label="编辑 乙机"]').trigger('click')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.value).toBe('640')
    expect(wrapper!.get<HTMLInputElement>('#machine-motion_roi_top').element.value).toBe('230')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_roi_width').element.value).toBe('500')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_exposure').element.value).toBe('-8')
    await clickButton('稍后继续')
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.value).toBe('1000')
    expect(wrapper!.get<HTMLInputElement>('#machine-motion_roi_top').element.value).toBe('500')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_roi_width').element.value).toBe('400')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_exposure').element.value).toBe('-5')
    expect(vi.mocked(api).mock.calls.some(([path]) => path === '/machines/defaults')).toBe(false)
  })

  it('新建从接口填充两台相机的默认值并一次提交', async () => {
    await openPage()
    await clickButton('添加机器')
    const { cold_start_interval_ms, ...numericDefaults } = defaults
    for (const [field, value] of Object.entries(numericDefaults))
      expect(wrapper!.get<HTMLInputElement>(`#machine-${field}`).element.value).toBe(String(value))
    expect(findSelect(wrapper!, '[aria-label="冷启动抽帧间隔"]').props('modelValue')).toBe(
      cold_start_interval_ms,
    )
    const labels = wrapper!
      .get('form')
      .findAll('.el-form-item__label')
      .map((label) => label.text())
    expect(labels.indexOf('X')).toBeGreaterThan(labels.indexOf('皮带相机序列号'))
    expect(labels.indexOf('高度')).toBeLessThan(labels.indexOf('频率相机'))
    expect(labels.lastIndexOf('X')).toBeGreaterThan(labels.indexOf('频率相机'))
    expect(labels.indexOf('频率手动曝光')).toBeGreaterThan(labels.lastIndexOf('高度'))
    expect(
      wrapper!.get('fieldset[aria-label="频率相机 ROI"]').findAll('.el-input__suffix'),
    ).toHaveLength(4)
    const motionBand = wrapper!.get('fieldset[aria-label="位移条带"]')
    expect(motionBand.get('legend').text()).toBe('位移条带')
    expect(motionBand.findAll('.el-input__suffix').map((suffix) => suffix.text())).toEqual([
      'px',
      'px',
    ])
    await wrapper!.get('[aria-label="机器名称"]').setValue('丙机')
    await wrapper!.get('[aria-label="皮带相机序列号"]').setValue('CAM3')
    await wrapper!.get('[aria-label="频率相机"]').setValue('FREQ3')
    await wrapper!.get('[aria-label="DI 通道"]').setValue('2')
    await wrapper!.get('[aria-label="固定帧率"]').setValue('10')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'POST')!
    expect(JSON.parse(save[1]!.body as string)).toMatchObject(defaults)
    expect(wrapper!.text()).toContain('机器已添加')
  })

  it.each([
    ['roi_x', '-1'],
    ['roi_y', ''],
    ['roi_width', '0'],
    ['roi_height', '1.5'],
  ])('拒绝非法区域 %s=%s，并保留机器草稿', async (field, value) => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    await flushPromises()
    await wrapper!.get(`#machine-${field}`).setValue(value)
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)
    expect(wrapper!.get(`#machine-${field}`).attributes('aria-invalid')).toBe('true')
    expect(wrapper!.find('[role="dialog"]').exists()).toBe(true)
  })

  it('零坐标合法，宽高必须为正，保存完整单机值', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 乙机"]').trigger('click')
    await flushPromises()
    for (const field of ['roi_x', 'roi_y']) await wrapper!.get(`#machine-${field}`).setValue('0')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    expect(save[0]).toBe('/machines/2')
    expect(JSON.parse(save[1]!.body as string)).toMatchObject({
      roi_x: 0,
      roi_y: 0,
      roi_width: 640,
      roi_height: 400,
      motion_roi_top: 230,
      motion_roi_bottom: 360,
    })
  })

  it.each([
    ['roi_y', '466', 'motion_roi_top', '466 到 626 px'],
    ['roi_height', '143', 'motion_roi_bottom', '497 到 579 px'],
    ['roi_height', '31', 'roi_height', '至少为 32 px'],
    ['motion_roi_top', '', 'motion_roi_top', '436 到 596 px'],
    ['motion_roi_top', '480.5', 'motion_roi_top', '436 到 596 px'],
    ['motion_roi_top', '435', 'motion_roi_top', '436 到 596 px'],
    ['motion_roi_bottom', '629', 'motion_roi_bottom', '497 到 628 px'],
    ['motion_roi_bottom', '550.5', 'motion_roi_bottom', '497 到 628 px'],
    ['motion_roi_bottom', '465', 'motion_roi_bottom', '至少 32 px'],
    ['motion_roi_bottom', '496', 'motion_roi_bottom', '至少 32 px'],
  ])('编辑 %s 为 %s 时定位到 %s，保留原草稿', async (field, value, target, hint) => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    const input = wrapper!.get<HTMLInputElement>(`#machine-${field}`)
    await input.setValue(value)
    await wrapper!.get('form').trigger('submit')
    await flushPromises()

    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
    const invalidInput = wrapper!.get(`#machine-${target}`)
    expect(invalidInput.attributes('aria-invalid')).toBe('true')
    expect(document.activeElement).toBe(invalidInput.element)
    expect(wrapper!.text()).toContain(hint)
    expect(input.element.value).toBe(value)
    expect(wrapper!.get<HTMLInputElement>('#machine-motion_roi_top').element.value).toBe(
      field === 'motion_roi_top' ? value : '465',
    )
    expect(wrapper!.get<HTMLInputElement>('#machine-motion_roi_bottom').element.value).toBe(
      field === 'motion_roi_bottom' ? value : '580',
    )
  })

  it('允许恰好覆盖 32 px 高 ROI 的条带，一次提交新的 ROI 与条带', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 乙机"]').trigger('click')
    await wrapper!.get('#machine-roi_height').setValue('32')
    await wrapper!.get('#machine-motion_roi_top').setValue('200')
    await wrapper!.get('#machine-motion_roi_bottom').setValue('232')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    const save = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    expect(save[0]).toBe('/machines/2')
    expect(JSON.parse(save[1]!.body as string)).toMatchObject({
      roi_height: 32,
      motion_roi_top: 200,
      motion_roi_bottom: 232,
    })
  })

  it('默认值读取失败可重试，不使用硬编码区域', async () => {
    let failed = true
    vi.mocked(api).mockImplementation(async (path) => {
      if (path === '/machines/defaults') {
        if (failed) throw new ApiError('默认配置不可读', 400)
        return { ...defaults }
      }
      return { machines: [] }
    })
    await openPage()
    await clickButton('添加机器')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_x').element.value).toBe('')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_exposure').element.value).toBe('')
    expect(wrapper!.text()).toContain('默认配置不可读')
    await wrapper!.get('#machine-frequency_roi_width').setValue('212')
    failed = false
    await clickButton('重新读取默认配置')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_y').element.value).toBe('24')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_exposure').element.value).toBe('-11')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_roi_width').element.value).toBe('212')
  })

  it('关闭后保留主动清空的频率字段，重新打开不覆盖草稿', async () => {
    await openPage()
    await clickButton('添加机器')
    await wrapper!.get('#machine-frequency_exposure').setValue('')
    await clickButton('稍后继续')
    await clickButton('添加机器')
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_exposure').element.value).toBe('')
    expect(
      vi.mocked(api).mock.calls.filter(([path]) => path === '/machines/defaults'),
    ).toHaveLength(1)
  })

  it('弹窗打开后进入监测状态，禁用区域且拒绝提交', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    runtime.value = { status: 'running', running: true } as Snapshot
    await nextTick()
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.disabled).toBe(true)
    expect(wrapper!.get<HTMLInputElement>('#machine-motion_roi_top').element.disabled).toBe(true)
    expect(wrapper!.get<HTMLInputElement>('#machine-motion_roi_bottom').element.disabled).toBe(true)
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_roi_width').element.disabled).toBe(
      true,
    )
    expect(wrapper!.get<HTMLInputElement>('#machine-frequency_exposure').element.disabled).toBe(
      true,
    )
    await wrapper!.get('form').trigger('submit')
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
  })

  it('服务端字段错误定位到区域输入且保留修改值', async () => {
    const readApi = vi.mocked(api).getMockImplementation()!
    vi.mocked(api).mockImplementation(async (path, options) => {
      if (options?.method === 'PUT') throw new ApiError('区域高度无效', 400, 'roi_height')
      return readApi(path, options)
    })
    await openPage()
    await wrapper!.get('[aria-label="编辑 乙机"]').trigger('click')
    await flushPromises()
    await wrapper!.get('#machine-roi_height').setValue('404')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper!.get('#machine-roi_height').attributes('aria-invalid')).toBe('true')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_height').element.value).toBe('404')
  })

  it.each([
    ['frequency_roi_x', '-1'],
    ['frequency_roi_y', '0.2'],
    ['frequency_roi_width', '0'],
    ['frequency_roi_height', '2147483648'],
    ['frequency_exposure', ''],
    ['frequency_exposure', '-6.5'],
    ['frequency_exposure', '-2147483649'],
  ])('拒绝非法频率配置 %s=%s 并定位输入', async (field, value) => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    await flushPromises()
    const input = wrapper!.get(`#machine-${field}`)
    await input.setValue(value)
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
    expect(input.attributes('aria-invalid')).toBe('true')
    expect(document.activeElement).toBe(input.element)
  })

  it.each([
    ['frequency_meter_serial', 'USB-2'],
    ['frequency_roi_width', '641'],
    ['frequency_exposure', '-10'],
  ])('服务端字段错误 %s 高亮并聚焦，保留频率草稿', async (field, value) => {
    const readApi = vi.mocked(api).getMockImplementation()!
    vi.mocked(api).mockImplementation(async (path, options) => {
      if (options?.method === 'PUT') throw new ApiError('频率配置无效', 400, field)
      return readApi(path, options)
    })
    await openPage()
    await wrapper!.get('[aria-label="编辑 乙机"]').trigger('click')
    await flushPromises()
    const input = wrapper!.get<HTMLInputElement>(`#machine-${field}`)
    await input.setValue(value)
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    expect(input.attributes('aria-invalid')).toBe('true')
    expect(input.element.value).toBe(value)
    expect(document.activeElement).toBe(input.element)
    expect(wrapper!.text()).toContain('频率配置无效')
  })
})
