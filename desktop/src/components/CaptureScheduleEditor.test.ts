import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { api, ApiError } from '../lib/api'
import type { Machine } from '../lib/types'
import CaptureScheduleEditor from './CaptureScheduleEditor.vue'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const machine: Machine = {
  id: 1,
  machine_name: '机器一',
  camera_serial: 'CAM1',
  frequency_meter_serial: 'FREQ1',
  enabled: true,
  remark: '',
}
let wrapper: VueWrapper | undefined
let savedSchedule: { after_ms: number; fps: number; exposure_time_us?: number }[]
let saveFailure = ''

beforeEach(() => {
  savedSchedule = [
    { after_ms: 0, fps: 5 },
    { after_ms: 2000, fps: 10 },
  ]
  saveFailure = ''
  vi.mocked(api).mockReset()
  vi.mocked(api).mockImplementation(async (path, options) => {
    if (path === '/configuration') return { settings: { capture_timeout_ms: 5000 } }
    if (options?.method === 'PUT') {
      if (saveFailure) throw new ApiError(saveFailure, 400)
      savedSchedule = JSON.parse(options.body as string).schedule
    }
    return { machine_id: 1, schedule: structuredClone(savedSchedule) }
  })
})

afterEach(() => wrapper?.unmount())

describe('每机拍摄时间表', () => {
  it('独立读取本机配置，保存完整时间表并提示下一轮生效', async () => {
    wrapper = mount(CaptureScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    expect(wrapper.get('button[type="submit"]').text()).toBe('保存，下轮生效')
    expect(
      wrapper.get<HTMLInputElement>('[aria-label="第2档生效时间（毫秒）"]').element.value,
    ).toBe('2000')

    // 修改某一档后，仍提交包含首档的完整时间表。
    await wrapper.get('[aria-label="第2档帧率"]').setValue('15')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(savedSchedule).toEqual([
      { after_ms: 0, fps: 5 },
      { after_ms: 2000, fps: 15 },
    ])
    expect(wrapper.emitted('saved')?.[0]).toEqual(['机器一的拍摄时间表已保存。'])
    expect(wrapper.emitted('close')).toHaveLength(1)
    expect(
      vi
        .mocked(api)
        .mock.calls.some(
          ([path, options]) =>
            path === '/machines/1/frame-rate-schedule' && options?.method === 'PUT',
        ),
    ).toBe(true)
  })

  it('空表保留列名和添加入口，首档不猜测现场参数', async () => {
    savedSchedule = []
    wrapper = mount(CaptureScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    expect(wrapper.get('table').text()).toContain('生效时间（ms）')
    expect(wrapper.get('table').text()).toContain('帧率（FPS）')
    expect(wrapper.get('table').text()).not.toContain('曝光')
    const addButton = wrapper.findAll('button').find((button) => button.text() === '添加档位')!
    await addButton.trigger('click')
    expect(
      wrapper.get<HTMLInputElement>('[aria-label="第1档生效时间（毫秒）"]').element.value,
    ).toBe('0')
    expect(wrapper.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('')
    expect(wrapper.findAll('input')).toHaveLength(2)
  })

  it('晚于安全时限的档位给出提示，允许原样保存', async () => {
    savedSchedule[1].after_ms = 6000
    wrapper = mount(CaptureScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('5000 ms 采集时限，不会执行')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(savedSchedule[1].after_ms).toBe(6000)
    expect(wrapper.emitted('saved')).toHaveLength(1)
  })

  it('服务端拒绝非法时间表时保留草稿和原配置', async () => {
    wrapper = mount(CaptureScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    saveFailure = '第 2 档帧率不能低于上一档。'
    await wrapper.get('[aria-label="第2档帧率"]').setValue('4')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.text()).toContain(saveFailure)
    expect(wrapper.get<HTMLInputElement>('[aria-label="第2档帧率"]').element.value).toBe('4')
    expect(savedSchedule[1].fps).toBe(10)
    expect(wrapper.emitted('close')).toBeUndefined()
  })

  it('读取含旧曝光字段的时间表时，仅编辑和保存时间及帧率', async () => {
    savedSchedule = [
      { after_ms: 0, fps: 5, exposure_time_us: 160 },
      { after_ms: 2000, fps: 10, exposure_time_us: 80 },
    ]
    wrapper = mount(CaptureScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    expect(
      wrapper.get<HTMLInputElement>('[aria-label="第2档生效时间（毫秒）"]').element.value,
    ).toBe('2000')
    expect(wrapper.get<HTMLInputElement>('[aria-label="第2档帧率"]').element.value).toBe('10')
    expect(wrapper.findAll('input')).toHaveLength(4)
    expect(wrapper.get('table').text()).not.toContain('曝光')

    // 不要求补齐曝光，提交时移除旧曝光字段。
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(savedSchedule).toEqual([
      { after_ms: 0, fps: 5 },
      { after_ms: 2000, fps: 10 },
    ])
  })

  it('新添加的档位只包含生效时间和帧率', async () => {
    wrapper = mount(CaptureScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    const addButton = wrapper.findAll('button').find((button) => button.text() === '添加档位')!
    await addButton.trigger('click')
    await wrapper.get('[aria-label="第3档生效时间（毫秒）"]').setValue('3000')
    await wrapper.get('[aria-label="第3档帧率"]').setValue('20')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(savedSchedule[2]).toEqual({ after_ms: 3000, fps: 20 })
    expect(wrapper.emitted('saved')).toHaveLength(1)
  })
})
