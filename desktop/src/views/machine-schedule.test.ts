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
  props: ['modelValue', 'title', 'showClose', 'beforeClose'],
  emits: ['update:modelValue'],
  template: `<section v-if="modelValue" role="dialog" :aria-label="title">
    <button v-if="showClose" aria-label="关闭编辑" @click="$emit('update:modelValue', false)">关闭</button>
    <slot />
  </section>`,
})
const machines: Machine[] = [1, 2].map((id) => ({
  schedule: [{ after_ms: 0, fps: id === 2 ? 20 : 5 }],
  id,
  machine_name: `${id}号机`,
  camera_serial: `CAM${id}`,
  frequency_meter_serial: `FREQ${id}`,
  enabled: true,
  remark: '',
  roi_x: 0,
  roi_y: 436,
  roi_width: 1280,
  roi_height: 192,
}))
let wrapper: VueWrapper | undefined

/** 挂载真实机器编辑页，替换弹窗外壳。 */
async function openPage() {
  wrapper = mount(MachinesView, {
    attachTo: document.body,
    global: { stubs: { ElDialog: DialogHarness } },
  })
  await flushPromises()
}

beforeEach(() => {
  runtime.value = null
  vi.mocked(api).mockReset()
  vi.mocked(api).mockImplementation(async (path, options) => {
    if (options?.method) return {}
    if (path === '/machines') return { machines: structuredClone(machines) }
    if (path === '/configuration') return { settings: { capture_timeout_ms: 5000 } }
    if (path === '/machines/defaults')
      return { roi_x: 0, roi_y: 436, roi_width: 1280, roi_height: 192 }
    return {
      schedule: [{ after_ms: 0, fps: path.includes('/2/') ? 20 : 5, exposure_time_us: 1000 }],
    }
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('机器信息和拍摄时间表统一保存', () => {
  it('列表显示多档时间表和未配置摘要，编辑不调用独立时间表接口', async () => {
    const readApi = vi.mocked(api).getMockImplementation()!
    vi.mocked(api).mockImplementation((path, options) => {
      if (path === '/machines')
        return Promise.resolve({
          machines: [
            {
              ...machines[0],
              schedule: [
                { after_ms: 0, fps: 20 },
                { after_ms: 1000, fps: 30 },
              ],
            },
            { ...machines[1], schedule: [] },
          ],
        })
      return readApi(path, options)
    })
    await openPage()
    expect(wrapper!.text()).toContain('0ms: 20 → 1000ms: 30 FPS')
    expect(wrapper!.text()).toContain('未配置')
    const columns = wrapper!.findAll('th').map((column) => column.text())
    expect(columns[columns.indexOf('识别区域') + 1]).toBe('拍摄时间表')
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="第2档帧率"]').element.value).toBe('30')
    expect(vi.mocked(api).mock.calls.some(([path]) => path.includes('/frame-rate-schedule'))).toBe(
      false,
    )
    await wrapper!.get('[aria-label="第1档帧率"]').setValue('25')
    expect(wrapper!.get('.machine-table').text()).toContain('0ms: 20 → 1000ms: 30 FPS')
  })

  it('使用一个弹窗和表单，直接显示时间表及一个保存按钮', async () => {
    await openPage()
    expect(wrapper!.find('[aria-label^="配置 "]').exists()).toBe(false)
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.findAll('[role="dialog"]')).toHaveLength(1)
    expect(wrapper!.find('[role="tab"]').exists()).toBe(false)
    expect(wrapper!.findAll('form')).toHaveLength(1)
    expect(wrapper!.findAll('button[type="submit"]')).toHaveLength(1)
    expect(wrapper!.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('5')
    expect(wrapper!.get('form').text()).not.toContain('下轮生效')
  })

  it('一次提交机器信息、ROI 和时间表，清除旧曝光字段', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    await wrapper!.get('[aria-label="机器名称"]').setValue('新名称')
    await wrapper!.get('#machine-roi_width').setValue('640')
    await wrapper!.get('[aria-label="第1档帧率"]').setValue('15')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    const writes = vi.mocked(api).mock.calls.filter(([, options]) => options?.method)
    expect(writes).toHaveLength(1)
    expect(writes[0]![0]).toBe('/machines/1')
    expect(JSON.parse(writes[0]![1]!.body as string)).toMatchObject({
      machine_name: '新名称',
      roi_width: 640,
      schedule: [{ after_ms: 0, fps: 15 }],
    })
    expect(wrapper!.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper!.text()).toContain('下次启动监测时生效')
  })

  it.each(['starting', 'running', 'stopping'] as const)(
    '%s 时机器信息和时间表一起锁定',
    async (status) => {
      await openPage()
      await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
      await flushPromises()
      runtime.value = { status, running: true } as Snapshot
      await nextTick()
      expect(wrapper!.get('[aria-label="编辑 1号机"]').attributes('disabled')).toBeDefined()
      expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.disabled).toBe(true)
      expect(wrapper!.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.disabled).toBe(true)
      await wrapper!.get('form').trigger('submit')
      expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
    },
  )

  it('新建机器直接填写时间表，不需要先保存一次取得编号', async () => {
    await openPage()
    await wrapper!
      .findAll('button')
      .find((button) => button.text() === '添加机器')!
      .trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('')
    await wrapper!.get('[aria-label="机器名称"]').setValue('新机器')
    await wrapper!.get('[aria-label="相机序列号"]').setValue('NEWCAM')
    await wrapper!.get('[aria-label="频率仪序列号"]').setValue('NEWFREQ')
    await wrapper!.get('[aria-label="第1档帧率"]').setValue('10')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    const writes = vi.mocked(api).mock.calls.filter(([, options]) => options?.method)
    expect(writes).toHaveLength(1)
    expect(writes[0]![0]).toBe('/machines')
    expect(JSON.parse(writes[0]![1]!.body as string).schedule).toEqual([{ after_ms: 0, fps: 10 }])
  })

  it('关闭后保留所有草稿，切换机器不会串用时间表', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    await wrapper!.get('[aria-label="机器名称"]').setValue('待保存名称')
    await wrapper!.get('[aria-label="第1档帧率"]').setValue('30')
    await wrapper!.get('[aria-label="关闭编辑"]').trigger('click')
    await wrapper!.get('[aria-label="编辑 2号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('20')
    await wrapper!.get('[aria-label="关闭编辑"]').trigger('click')
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('30')
    expect(wrapper!.get<HTMLInputElement>('[aria-label="机器名称"]').element.value).toBe(
      '待保存名称',
    )
  })

  it('保存期间禁止关闭和重复提交，失败后保留整份草稿', async () => {
    let rejectSave!: (error: Error) => void
    const pending = new Promise((_, reject) => {
      rejectSave = reject
    })
    const readApi = vi.mocked(api).getMockImplementation()!
    vi.mocked(api).mockImplementation((path, options) =>
      options?.method ? pending : readApi(path, options),
    )
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    await wrapper!.get('[aria-label="机器名称"]').setValue('待保存名称')
    await wrapper!.get('[aria-label="第1档帧率"]').setValue('15')
    await wrapper!.get('form').trigger('submit')
    await nextTick()
    expect(wrapper!.find('[aria-label="关闭编辑"]').exists()).toBe(false)
    await wrapper!.get('form').trigger('submit')
    expect(vi.mocked(api).mock.calls.filter(([, options]) => options?.method)).toHaveLength(1)
    rejectSave(new ApiError('保存失败', 409))
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('15')
    expect(wrapper!.get<HTMLInputElement>('[aria-label="机器名称"]').element.value).toBe(
      '待保存名称',
    )
    expect(wrapper!.text()).toContain('保存失败')
    expect(wrapper!.find('[aria-label="关闭编辑"]').exists()).toBe(true)
  })

  it('采集时限读取失败时保留时间表草稿，重试后可继续保存', async () => {
    const readApi = vi.mocked(api).getMockImplementation()!
    let failed = true
    vi.mocked(api).mockImplementation((path, options) =>
      failed && path === '/configuration'
        ? Promise.reject(new ApiError('读取采集时限失败', 500))
        : readApi(path, options),
    )
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    await wrapper!.get('[aria-label="机器名称"]').setValue('待保存名称')
    await wrapper!.get('form').trigger('submit')
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
    failed = false
    await wrapper!
      .findAll('button')
      .find((button) => button.text() === '重新读取采集时限')!
      .trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('5')
    expect(wrapper!.get<HTMLInputElement>('[aria-label="机器名称"]').element.value).toBe(
      '待保存名称',
    )
  })

  it.each([
    ['第1档生效时间（毫秒）', '1', '第一档生效时间必须是 0'],
    ['第1档帧率', '0', '帧率必须是大于零'],
  ])('非法%s阻止整份保存并定位错误输入', async (field, value, message) => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    await wrapper!.get(`[aria-label="${field}"]`).setValue(value)
    await wrapper!.get('form').trigger('submit')
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
    expect(wrapper!.text()).toContain(message)
    expect(document.activeElement).toBe(wrapper!.get(`[aria-label="${field}"]`).element)
  })
})
