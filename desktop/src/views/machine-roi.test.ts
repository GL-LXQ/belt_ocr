import { defineComponent, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { api, ApiError } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Machine, Snapshot } from '../lib/types'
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
    schedule: [{ after_ms: 0, fps: 10 }],
    id: 1,
    machine_name: '甲机',
    camera_serial: 'CAM1',
    frequency_meter_serial: 'FREQ1',
    enabled: true,
    remark: '',
    roi_x: 0,
    roi_y: 436,
    roi_width: 1280,
    roi_height: 192,
  },
  {
    schedule: [{ after_ms: 0, fps: 10 }],
    id: 2,
    machine_name: '乙机',
    camera_serial: 'CAM2',
    frequency_meter_serial: 'FREQ2',
    enabled: true,
    remark: '',
    roi_x: 160,
    roi_y: 200,
    roi_width: 640,
    roi_height: 400,
  },
]
let wrapper: VueWrapper | undefined
const defaults = { roi_x: 12, roi_y: 24, roi_width: 800, roi_height: 300 }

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
    if (path === '/configuration') return { settings: { capture_timeout_ms: 5000 } }
    return { machines: structuredClone(machines) }
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('单机识别区域', () => {
  it('列表显示各机区域，编辑保留独立草稿且不读取新建默认值', async () => {
    await openPage()
    expect(wrapper!.text()).toContain('1280 × 192 px')
    expect(wrapper!.text()).toContain('640 × 400 px')
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    await wrapper!.get('#machine-roi_width').setValue('1000')
    await clickButton('稍后继续')
    await wrapper!.get('[aria-label="编辑 乙机"]').trigger('click')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.value).toBe('640')
    await clickButton('稍后继续')
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.value).toBe('1000')
    expect(vi.mocked(api).mock.calls.some(([path]) => path === '/machines/defaults')).toBe(false)
  })

  it('新建从接口填充默认值，区域分组位于相机与频率仪之间', async () => {
    await openPage()
    await clickButton('添加机器')
    for (const [field, value] of Object.entries(defaults))
      expect(wrapper!.get<HTMLInputElement>(`#machine-${field}`).element.value).toBe(String(value))
    const labels = wrapper!
      .get('form')
      .findAll('.el-form-item__label')
      .map((label) => label.text())
    expect(labels.indexOf('X')).toBeGreaterThan(labels.indexOf('相机序列号'))
    expect(labels.indexOf('高度')).toBeLessThan(labels.indexOf('频率仪序列号'))
    await wrapper!.get('[aria-label="机器名称"]').setValue('丙机')
    await wrapper!.get('[aria-label="相机序列号"]').setValue('CAM3')
    await wrapper!.get('[aria-label="频率仪序列号"]').setValue('FREQ3')
    await wrapper!.get('[aria-label="第1档帧率"]').setValue('10')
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
    })
  })

  it('默认值读取失败可重试，不使用硬编码区域', async () => {
    let failed = true
    vi.mocked(api).mockImplementation(async (path) => {
      if (path === '/configuration') return { settings: { capture_timeout_ms: 5000 } }
      if (path === '/machines/defaults') {
        if (failed) throw new ApiError('默认配置不可读', 400)
        return { ...defaults }
      }
      return { machines: [] }
    })
    await openPage()
    await clickButton('添加机器')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_x').element.value).toBe('')
    expect(wrapper!.text()).toContain('默认配置不可读')
    failed = false
    await clickButton('重新读取默认区域')
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_y').element.value).toBe('24')
  })

  it('弹窗打开后进入监测状态，禁用区域且拒绝提交', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 甲机"]').trigger('click')
    runtime.value = { status: 'running', running: true } as Snapshot
    await nextTick()
    expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.disabled).toBe(true)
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
})
