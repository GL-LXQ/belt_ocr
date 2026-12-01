import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, ref } from 'vue'
import { api, ApiError } from '../lib/api'
import { runtime } from '../composables/useRuntime'
import type { Machine } from '../lib/types'
import MachinesView from './MachinesView.vue'
import RecordFilters from '../components/RecordFilters.vue'
import { emptyFilters } from '../composables/useRecords'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const machines: Machine[] = [1, 2].map((machineId) => ({
  di_channel: machineId - 1,
  capture_fps: 10,
  cold_start_duration_ms: 1500,
  cold_start_interval_ms: 50,
  id: machineId,
  machine_name: `${machineId} 号机器`,
  camera_serial: `CAM-${machineId}`,
  frequency_meter_serial: `FREQ-${machineId}`,
  frequency_roi_x: 0,
  frequency_roi_y: 0,
  frequency_roi_width: 640,
  frequency_roi_height: 480,
  frequency_exposure: -6,
  roi_x: 0,
  roi_y: 436,
  roi_width: 1280,
  roi_height: 192,
  motion_roi_top: 465,
  motion_roi_bottom: 580,
  enabled: true,
  remark: '',
}))
let wrapper: VueWrapper

beforeEach(() => {
  runtime.value = null
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path) => {
      if (path === '/configuration') return { settings: { capture_timeout_ms: 5000 } }
      return { machines }
    })
})
afterEach(() => {
  wrapper.unmount()
  document.body.innerHTML = ''
  document.body.className = ''
})

describe('真实 Element Plus 弹窗和菜单', () => {
  it('机器保存期间拒绝 Esc 和遮罩关闭，失败后保留草稿并恢复关闭焦点', async () => {
    wrapper = mount(MachinesView, { attachTo: document.body })
    await flushPromises()
    const trigger = wrapper.get<HTMLButtonElement>('[aria-label="编辑 1 号机器"]')
    trigger.element.focus()
    await trigger.trigger('click')
    await flushPromises()
    const body = new DOMWrapper(document.body)
    const dialog = body.get('.machine-editor-dialog')
    expect(document.body.classList.contains('el-popup-parent--hidden')).toBe(true)
    expect(dialog.element.contains(document.activeElement)).toBe(true)
    await dialog.get('[aria-label="机器名称"]').setValue('保留的编辑草稿')

    // 保持真实保存请求未完成，连续关闭和提交都不能重复操作。
    let rejectSave!: (failure: Error) => void
    vi.mocked(api).mockImplementationOnce(
      () =>
        new Promise((_resolveSave, reject) => {
          rejectSave = reject
        }),
    )
    await dialog.get('form').trigger('submit')
    await dialog.get('form').trigger('submit')
    expect(
      vi.mocked(api).mock.calls.filter(([, options]) => options?.method === 'PUT'),
    ).toHaveLength(1)
    expect(dialog.find('.el-dialog__headerbtn').exists()).toBe(false)
    await dialog.trigger('keydown', { key: 'Escape' })
    const overlay = body.get('.el-overlay-dialog')
    await overlay.trigger('mousedown')
    await overlay.trigger('mouseup')
    await overlay.trigger('click')
    await flushPromises()
    expect(body.get('.machine-editor-dialog').isVisible()).toBe(true)

    // 保存失败后恢复关闭入口，关闭时释放滚动锁和键盘焦点。
    rejectSave(new ApiError('设备绑定冲突', 409))
    await flushPromises()
    expect(dialog.get<HTMLInputElement>('[aria-label="机器名称"]').element.value).toBe(
      '保留的编辑草稿',
    )
    expect(dialog.get('.el-alert--error').text()).toContain('设备绑定冲突')
    await dialog.get('.el-dialog__headerbtn').trigger('click')
    await flushPromises()
    expect(body.find('.machine-editor-dialog').exists()).toBe(false)
    await new Promise((resolve) => setTimeout(resolve, 220))
    expect(document.body.classList.contains('el-popup-parent--hidden')).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
  })

  it('切换机器菜单和缓存离页关闭旧浮层，返回后键盘仍可操作', async () => {
    const visible = ref(true)
    const host = defineComponent({
      components: { MachinesView },
      setup: () => ({ visible }),
      template: '<KeepAlive><MachinesView v-if="visible" /><div v-else>其他页面</div></KeepAlive>',
    })
    wrapper = mount(host, { attachTo: document.body })
    await flushPromises()
    const body = new DOMWrapper(document.body)

    // 打开另一机器菜单时关闭之前的浮层。
    for (const machineId of [1, 2]) {
      const trigger = wrapper.get<HTMLButtonElement>(
        `[aria-label="更改 ${machineId} 号机器 的启用状态"]`,
      )
      trigger.element.focus()
      await trigger.trigger('keydown', { key: 'ArrowDown' })
      await new Promise((resolve) => setTimeout(resolve, 50))
      await flushPromises()
      expect(trigger.attributes('aria-expanded')).toBe('true')
      await vi.waitFor(() =>
        expect(body.findAll('.el-dropdown-menu').filter((menu) => menu.isVisible())).toHaveLength(
          1,
        ),
      )
    }
    expect(wrapper.get('[aria-label="更改 1 号机器 的启用状态"]').attributes('aria-expanded')).toBe(
      'false',
    )

    // 缓存离页关闭菜单，返回后 Esc 仅收起菜单并恢复触发按钮焦点。
    visible.value = false
    await new Promise((resolve) => setTimeout(resolve, 50))
    await flushPromises()
    expect(body.findAll('.el-dropdown-menu').filter((menu) => menu.isVisible())).toHaveLength(0)
    visible.value = true
    await flushPromises()
    const trigger = wrapper.get<HTMLButtonElement>('[aria-label="更改 1 号机器 的启用状态"]')
    trigger.element.focus()
    await trigger.trigger('keydown', { key: 'ArrowDown' })
    await vi.waitFor(() => {
      expect(trigger.attributes('aria-expanded')).toBe('true')
      expect(body.findAll('.el-dropdown-menu').filter((menu) => menu.isVisible())).toHaveLength(1)
    })

    // 旧菜单可能仍留在 DOM 中，只对当前可见菜单发送 Esc。
    const openMenu = body.findAll('.el-dropdown-menu').find((menu) => menu.isVisible())!
    const menuItem = openMenu.get<HTMLElement>('[role="menuitem"]')
    menuItem.element.focus()
    await menuItem.trigger('keydown', { key: 'Escape' })
    await vi.waitFor(() => {
      expect(trigger.attributes('aria-expanded')).toBe('false')
      expect(document.activeElement).toBe(trigger.element)
    })
    expect(vi.mocked(api).mock.calls.every(([, options]) => !options?.method)).toBe(true)
  })

  it('缓存离页关闭筛选浮层，返回时保留筛选草稿', async () => {
    const visible = ref(true)
    const filters = ref({ ...emptyFilters(), text_query: '保留的筛选', machine_id: '1' })
    const host = defineComponent({
      components: { RecordFilters },
      setup: () => ({ visible, filters }),
      template: `<KeepAlive>
        <RecordFilters v-if="visible" v-model="filters"
          :machines="[{ machine_id: '1', machine_name: '一号机' }]" />
        <div v-else>其他页面</div>
      </KeepAlive>`,
    })
    wrapper = mount(host, { attachTo: document.body })
    await flushPromises()
    const body = new DOMWrapper(document.body)

    // 选择浮层在缓存离页后关闭，草稿条件保持不变。
    await wrapper.get('.el-select__wrapper').trigger('click')
    await vi.waitFor(() =>
      expect(body.findAll('.el-select-dropdown').some((menu) => menu.isVisible())).toBe(true),
    )
    visible.value = false
    await flushPromises()
    await vi.waitFor(() =>
      expect(body.findAll('.el-select-dropdown').some((menu) => menu.isVisible())).toBe(false),
    )
    visible.value = true
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('[aria-label="搜索识别文字"]').element.value).toBe(
      '保留的筛选',
    )
    expect(filters.value.machine_id).toBe('1')

    // 日期草稿在缓存离页后关闭，再次打开仍使用未提交的页面条件。
    await wrapper.get('.date-range-trigger').trigger('click')
    await vi.waitFor(() => expect(body.get('.date-range-draft').isVisible()).toBe(true))
    visible.value = false
    await flushPromises()
    await vi.waitFor(() => expect(body.get('.date-range-draft').isVisible()).toBe(false))
    visible.value = true
    await flushPromises()
    expect(filters.value).toEqual({ ...emptyFilters(), text_query: '保留的筛选', machine_id: '1' })
  })
})
