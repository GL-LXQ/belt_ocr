import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { api, ApiError } from '../lib/api'
import type { Machine } from '../lib/types'
import FrameRateScheduleEditor from './FrameRateScheduleEditor.vue'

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
let savedSchedule: { after_ms: number; fps: number }[]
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

describe('每机帧率时间表', () => {
  it('独立读取本机配置，保存完整时间表并提示下一轮生效', async () => {
    wrapper = mount(FrameRateScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('当前轮继续使用原时间表')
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
    expect(wrapper.emitted('saved')?.[0]).toEqual(['机器一的帧率时间表已保存，下一轮拍摄生效。'])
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

  it('缺少配置时提示启动要求，添加首档不猜测现场帧率', async () => {
    savedSchedule = []
    wrapper = mount(FrameRateScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('启用的机器必须有时间表才能启动监测')
    const addButton = wrapper.findAll('button').find((button) => button.text() === '添加档位')!
    await addButton.trigger('click')
    expect(
      wrapper.get<HTMLInputElement>('[aria-label="第1档生效时间（毫秒）"]').element.value,
    ).toBe('0')
    expect(wrapper.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('')
  })

  it('晚于安全时限的档位给出提示，允许原样保存', async () => {
    savedSchedule[1].after_ms = 6000
    wrapper = mount(FrameRateScheduleEditor, {
      props: { machine },
      global: { stubs: { teleport: true } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('将不会执行，仍可保存')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(savedSchedule[1].after_ms).toBe(6000)
    expect(wrapper.emitted('saved')).toHaveLength(1)
  })

  it('服务端拒绝非法时间表时保留草稿和原配置', async () => {
    wrapper = mount(FrameRateScheduleEditor, {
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
})
