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
  capture_fps: id === 2 ? 20 : 5,
  id,
  machine_name: `${id}号机`,
  camera_serial: `CAM${id}`,
  frequency_meter_serial: `FREQ${id}`,
  frequency_roi_x: 0,
  frequency_roi_y: 0,
  frequency_roi_width: 640,
  frequency_roi_height: 480,
  frequency_exposure: -6,
  enabled: true,
  remark: '',
  roi_x: 0,
  roi_y: 436,
  roi_width: 1280,
  roi_height: 192,
  motion_roi_top: 465,
  motion_roi_bottom: 580,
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
    if (path === '/machines/defaults')
      return {
        roi_x: 0,
        roi_y: 436,
        roi_width: 1280,
        roi_height: 192,
        motion_roi_top: 465,
        motion_roi_bottom: 580,
        frequency_roi_x: 0,
        frequency_roi_y: 0,
        frequency_roi_width: 640,
        frequency_roi_height: 480,
        frequency_exposure: -6,
      }
    throw new Error(`未配置接口：${path}`)
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
})

describe('机器固定帧率', () => {
  it('列表显示固定帧率和未配置状态，编辑只使用机器数据', async () => {
    const readApi = vi.mocked(api).getMockImplementation()!
    vi.mocked(api).mockImplementation((path, options) => {
      if (path === '/machines')
        return Promise.resolve({
          machines: [
            { ...machines[0], capture_fps: 20.5 },
            { ...machines[1], capture_fps: null },
          ],
        })
      return readApi(path, options)
    })
    await openPage()
    expect(wrapper!.text()).toContain('20.5 FPS')
    expect(wrapper!.text()).toContain('未配置')
    const columns = wrapper!.findAll('th').map((column) => column.text())
    expect(columns[columns.indexOf('皮带相机 ROI') + 1]).toBe('固定帧率')
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="固定帧率"]').element.value).toBe('20.5')
    expect(vi.mocked(api).mock.calls.map(([path]) => path)).toEqual(['/machines'])
    await wrapper!.get('[aria-label="固定帧率"]').setValue('25')
    expect(wrapper!.get('.machine-table').text()).toContain('20.5 FPS')
  })

  it('使用一个弹窗和表单，直接显示固定帧率和保存按钮', async () => {
    await openPage()
    expect(wrapper!.find('[aria-label^="配置 "]').exists()).toBe(false)
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.findAll('[role="dialog"]')).toHaveLength(1)
    expect(wrapper!.find('[role="tab"]').exists()).toBe(false)
    expect(wrapper!.findAll('form')).toHaveLength(1)
    expect(wrapper!.findAll('button[type="submit"]')).toHaveLength(1)
    expect(wrapper!.findAll('[aria-label="固定帧率"]')).toHaveLength(1)
    expect(wrapper!.get<HTMLInputElement>('[aria-label="固定帧率"]').element.value).toBe('5')
    expect(wrapper!.get('form').text()).not.toContain('拍摄时间表')
  })

  it('一次提交机器信息、ROI 和小数帧率', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    await wrapper!.get('[aria-label="机器名称"]').setValue('新名称')
    await wrapper!.get('#machine-roi_width').setValue('640')
    await wrapper!.get('[aria-label="固定帧率"]').setValue('15.5')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    const writes = vi.mocked(api).mock.calls.filter(([, options]) => options?.method)
    expect(writes).toHaveLength(1)
    expect(writes[0]![0]).toBe('/machines/1')
    const payload = JSON.parse(writes[0]![1]!.body as string)
    expect(payload).toMatchObject({
      machine_name: '新名称',
      roi_width: 640,
      capture_fps: 15.5,
    })
    expect(payload).not.toHaveProperty('schedule')
    expect(wrapper!.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper!.text()).toContain('下次启动监测时生效')
  })

  it.each(['starting', 'running', 'stopping'] as const)(
    '%s 时机器信息和固定帧率一起锁定',
    async (status) => {
      await openPage()
      await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
      await flushPromises()
      runtime.value = { status, running: true } as Snapshot
      await nextTick()
      expect(wrapper!.get('[aria-label="编辑 1号机"]').attributes('disabled')).toBeDefined()
      expect(wrapper!.get<HTMLInputElement>('#machine-roi_width').element.disabled).toBe(true)
      expect(wrapper!.get<HTMLInputElement>('[aria-label="固定帧率"]').element.disabled).toBe(true)
      await wrapper!.get('form').trigger('submit')
      expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
    },
  )

  it('新建机器填写固定帧率后一次保存', async () => {
    await openPage()
    await wrapper!
      .findAll('button')
      .find((button) => button.text() === '添加机器')!
      .trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="固定帧率"]').element.value).toBe('')
    await wrapper!.get('[aria-label="机器名称"]').setValue('新机器')
    await wrapper!.get('[aria-label="皮带相机序列号"]').setValue('NEWCAM')
    await wrapper!.get('[aria-label="频率相机"]').setValue('NEWFREQ')
    await wrapper!.get('[aria-label="固定帧率"]').setValue('10')
    await wrapper!.get('form').trigger('submit')
    await flushPromises()
    const writes = vi.mocked(api).mock.calls.filter(([, options]) => options?.method)
    expect(writes).toHaveLength(1)
    expect(writes[0]![0]).toBe('/machines')
    expect(JSON.parse(writes[0]![1]!.body as string).capture_fps).toBe(10)
  })

  it('关闭后保留所有草稿，切换机器保留各自的固定帧率', async () => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    await wrapper!.get('[aria-label="机器名称"]').setValue('待保存名称')
    await wrapper!.get('[aria-label="固定帧率"]').setValue('30')
    await wrapper!.get('[aria-label="关闭编辑"]').trigger('click')
    await wrapper!.get('[aria-label="编辑 2号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="固定帧率"]').element.value).toBe('20')
    await wrapper!.get('[aria-label="关闭编辑"]').trigger('click')
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="固定帧率"]').element.value).toBe('30')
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
    await wrapper!.get('[aria-label="固定帧率"]').setValue('15')
    await wrapper!.get('form').trigger('submit')
    await nextTick()
    expect(wrapper!.find('[aria-label="关闭编辑"]').exists()).toBe(false)
    await wrapper!.get('form').trigger('submit')
    expect(vi.mocked(api).mock.calls.filter(([, options]) => options?.method)).toHaveLength(1)
    rejectSave(new ApiError('保存失败', 409))
    await flushPromises()
    expect(wrapper!.get<HTMLInputElement>('[aria-label="固定帧率"]').element.value).toBe('15')
    expect(wrapper!.get<HTMLInputElement>('[aria-label="机器名称"]').element.value).toBe(
      '待保存名称',
    )
    expect(wrapper!.text()).toContain('保存失败')
    expect(wrapper!.find('[aria-label="关闭编辑"]').exists()).toBe(true)
  })

  it.each(['', '0', '-1'])('非法固定帧率 %j 阻止整份保存并定位输入', async (value) => {
    await openPage()
    await wrapper!.get('[aria-label="编辑 1号机"]').trigger('click')
    await flushPromises()
    const input = wrapper!.get('[aria-label="固定帧率"]')
    await input.setValue(value)
    await wrapper!.get('form').trigger('submit')
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method)).toBe(false)
    expect(wrapper!.text()).toContain('固定帧率必须是大于零的有限数值')
    expect(document.activeElement).toBe(input.element)
  })
})
