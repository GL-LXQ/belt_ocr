import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick, type Component } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api, ApiError } from '../lib/api'
import {
  applySnapshot,
  connection,
  runtime,
  monitoringRequestPending,
  runtimeError,
} from '../composables/useRuntime'
import type { Configuration, Machine, Snapshot } from '../lib/types'
import ConfigurationView from './ConfigurationView.vue'
import MachinesView from './MachinesView.vue'
import RealtimeView from './RealtimeView.vue'

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const DialogHarness = defineComponent({
  props: ['modelValue', 'title', 'beforeClose'],
  emits: ['update:modelValue'],
  template: `<section v-if="modelValue" role="dialog" :aria-label="title">
    <header><slot name="header" title-id="test-title" title-class="test-title"><h2>{{ title }}</h2></slot></header>
    <button aria-label="关闭对话框" @click="$emit('update:modelValue', false)">关闭</button>
    <slot /><slot name="footer" />
  </section>`,
})
const mountedPages: VueWrapper[] = []
const machine: Machine = {
  capture_fps: 10,
  frequency_roi_x: 0,
  frequency_roi_y: 0,
  frequency_roi_width: 640,
  frequency_roi_height: 480,
  frequency_exposure: -6,
  id: 1,
  machine_name: '一号机',
  camera_serial: 'CAM-1',
  frequency_meter_serial: 'FREQ-1',
  roi_x: 0,
  roi_y: 436,
  roi_width: 1280,
  roi_height: 192,
  motion_roi_top: 465,
  motion_roi_bottom: 580,
  enabled: true,
  remark: '',
}
const settings: Configuration = {
  camera_exposure_time_us: 1200,
  camera_gain: null,
  modbus_serial_port: 'COM3',
  io_machine_channels: { '1': 0 },
  database_path: '/private/measurements.db',
}

/**
 * 挂载真实页面并用轻量容器承载确认表单。
 * Args:
 *   component: 待测试的页面。
 * Returns:
 *   VueWrapper // 页面和真实操作控件
 */
function mountPage(component: Component) {
  const wrapper = mount(component, {
    attachTo: document.body,
    global: {
      plugins: [
        createRouter({
          history: createMemoryHistory(),
          routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
        }),
      ],
      stubs: { ElDialog: DialogHarness, BeltAnimation: true, RouterLink: true },
    },
  })
  mountedPages.push(wrapper)
  return wrapper
}

/**
 * 取得指定文字的操作按钮。
 * Args:
 *   wrapper: 当前页面。
 *   label: 按钮显示文字。
 * Returns:
 *   DOMWrapper // 匹配的按钮
 */
function getButton(wrapper: VueWrapper, label: string) {
  const button = wrapper.findAll('button').find((candidate) => candidate.text() === label)
  if (!button) throw new Error(`找不到按钮：${label}`)
  return button
}

/**
 * 创建由测试决定结束时间的请求。
 * Args:
 *   无外部参数。
 * Returns:
 *   object // 可手动完成的请求
 *     promise // 待完成的结果
 *     resolve // 提交成功结果
 *     reject // 提交失败结果
 */
function createDeferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((complete, fail) => {
    resolve = complete
    reject = fail
  })
  return { promise, resolve, reject }
}

/**
 * 创建含活动周期的运行快照。
 * Args:
 *   overrides: 本次覆盖的运行字段。
 * Returns:
 *   Snapshot // 包含一台机器及其活动周期的完整状态
 */
function createSnapshot(overrides: Partial<Snapshot> = {}): Snapshot {
  return {
    status: 'running',
    running: true,
    failure: '',
    failure_summary: '',
    cleanup_failed: false,
    started_at: null,
    sequence: 1,
    machines: [
      {
        ...machine,
        id: '1',
        camera_state: '相机已连接',
        camera_error: '',
        failure_reason: '',
        status: 'online',
        warning: '',
        warning_version: 0,
        active_cycle_id: 'cycle-1',
        waiting_cycle_reset: false,
        inflight_count: 1,
      },
    ],
    cycles: [
      {
        machine_id: '1',
        cycle_id: 'cycle-1',
        state: 'RUNNING',
        onsite_phase_closed: false,
        stages: { cycle_start: 'success', image_capture: 'running' },
        recognized_lines: ['FIRST'],
        final_frequency_hz: 52.5,
        start_time: null,
        finish_time: null,
        errors: [],
      },
    ],
    ...overrides,
  }
}

beforeEach(() => {
  runtime.value = null
  monitoringRequestPending.value = false
  runtimeError.value = ''
  connection.value = 'connected'
  vi.mocked(api).mockReset()
  vi.mocked(api).mockImplementation(async (path) => {
    if (path === '/machines') return { machines: [{ ...machine }] }
    if (path === '/records/summary') return { recognition_count: 1, pending_review_count: 0 }
    if (path.startsWith('/records?'))
      return { records: [], page: 1, page_size: 18, total: 0, total_pages: 1 }
    return { settings: structuredClone(settings), revision: 'revision-1' }
  })
})

afterEach(() => {
  mountedPages.splice(0).forEach((wrapper) => wrapper.unmount())
  runtime.value = null
  monitoringRequestPending.value = false
  runtimeError.value = ''
  connection.value = 'closed'
})

describe('真实操作状态与轻量动效', () => {
  it('启动立即发送且保持对应请求提示，较新的运行快照不被旧响应覆盖', async () => {
    runtime.value = createSnapshot({ status: 'stopped', running: false })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    const start = createDeferred<Snapshot>()
    vi.mocked(api).mockImplementationOnce(() => start.promise)

    // 请求无需等待动效开始，重复操作不产生额外请求。
    await getButton(wrapper, '启动监测').trigger('click')
    expect(api).toHaveBeenLastCalledWith('/monitoring/start', { method: 'POST' })
    expect(getButton(wrapper, '正在启动').attributes('aria-busy')).toBe('true')
    expect(getButton(wrapper, '停止监测').attributes('aria-busy')).toBe('false')
    await getButton(wrapper, '正在启动').trigger('click')
    expect(vi.mocked(api).mock.calls.filter(([path]) => path === '/monitoring/start')).toHaveLength(
      1,
    )

    // 请求未完成时即刻显示新快照中的数据，不把启动提示误换成停止。
    applySnapshot(createSnapshot({ sequence: 3 }))
    await nextTick()
    expect(getButton(wrapper, '正在启动').exists()).toBe(true)
    expect(getButton(wrapper, '停止监测').attributes('aria-busy')).toBe('false')
    start.resolve(createSnapshot({ status: 'starting', running: false, sequence: 2 }))
    await flushPromises()
    expect(runtime.value?.sequence).toBe(3)
    expect(getButton(wrapper, '启动监测').attributes('aria-busy')).toBe('false')
    expect(getButton(wrapper, '停止监测').attributes('disabled')).toBeUndefined()
  })

  it('停止确认立即发请求，失败解除待处理提示且不伪造已停止状态', async () => {
    runtime.value = createSnapshot()
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    const stop = createDeferred<Snapshot>()
    vi.mocked(api).mockImplementationOnce(() => stop.promise)
    await getButton(wrapper, '停止监测').trigger('click')
    await wrapper.get('[role="dialog"] .el-button--danger').trigger('click')
    expect(api).toHaveBeenLastCalledWith('/monitoring/stop', { method: 'POST' })
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(getButton(wrapper, '正在停止').attributes('aria-busy')).toBe('true')
    stop.reject(new ApiError('停止请求失败', 503))
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('停止请求失败')
    expect(runtime.value?.running).toBe(true)
    expect(getButton(wrapper, '停止监测').attributes('aria-busy')).toBe('false')
  })

  it('后端过渡状态按明确状态显示，故障、恢复与五段导光条节点立即更新', async () => {
    runtime.value = createSnapshot({ status: 'stopping', running: false })
    const wrapper = mountPage(RealtimeView)
    await flushPromises()
    expect(getButton(wrapper, '正在停止').attributes('aria-busy')).toBe('true')
    expect(getButton(wrapper, '启动监测').attributes('aria-busy')).toBe('false')
    expect(wrapper.findAll('.pipe-housing .pipe').map((pipe) => pipe.classes())).toEqual([
      ['pipe', 'done'],
      ['pipe', 'live'],
      ['pipe', 'idle'],
      ['pipe', 'idle'],
      ['pipe', 'idle'],
    ])

    // 运行字段和告警直接跟随本次快照，视觉过渡不延后故障遮罩。
    const failed = createSnapshot({ sequence: 2 })
    failed.machines[0]!.failure_reason = '采集失败'
    failed.cycles[0]!.stages = { cycle_start: 'success', image_capture: 'failed' }
    runtime.value = failed
    await nextTick()
    expect(wrapper.get('.pod-shell').attributes('data-state')).toBe('fault')
    expect(wrapper.get('.fault-mask .fault-tag').text()).toBe('设备故障')
    expect(wrapper.findAll('.pipe-housing .pipe')[0]!.classes()).toContain('fault')

    // 恢复后不残留故障遮罩，导光段与频率数据同步更新。
    const recovered = createSnapshot({ sequence: 3 })
    recovered.cycles[0]!.stages = {
      cycle_start: 'success',
      image_capture: 'success',
      frequency_collection: 'running',
      character_recognition: 'running',
    }
    recovered.cycles[0]!.final_frequency_hz = 61.25
    runtime.value = recovered
    await nextTick()
    expect(wrapper.find('.fault-mask').exists()).toBe(false)
    expect(wrapper.findAll('.pipe-housing .pipe').map((pipe) => pipe.classes())).toEqual([
      ['pipe', 'done'],
      ['pipe', 'done'],
      ['pipe', 'live'],
      ['pipe', 'live'],
      ['pipe', 'idle'],
    ])
    expect(wrapper.get('.timer').attributes('title')).toContain('61.25')
  })

  it('保存显示真实待处理状态，成功消息只在接口完成后出现', async () => {
    const wrapper = mountPage(ConfigurationView)
    await flushPromises()
    await wrapper.get('#modbus_serial_port').setValue('COM8')
    const save = createDeferred<unknown>()
    vi.mocked(api).mockImplementationOnce(() => save.promise)
    await wrapper.get('form').trigger('submit')
    expect(getButton(wrapper, '正在保存').attributes('aria-busy')).toBe('true')
    expect(wrapper.find('.configuration-messages .el-alert--success').exists()).toBe(false)
    // 保存进行期间禁止重复提交，失败保留草稿并恢复再次操作。
    await wrapper.get('form').trigger('submit')
    expect(
      vi.mocked(api).mock.calls.filter(([, options]) => options?.method === 'PUT'),
    ).toHaveLength(1)
    save.reject(new ApiError('串口不可用', 400, 'modbus_serial_port'))
    await flushPromises()
    expect(wrapper.get<HTMLInputElement>('#modbus_serial_port').element.value).toBe('COM8')
    expect(wrapper.get('#modbus_serial_port').attributes('aria-invalid')).toBe('true')
    expect(getButton(wrapper, '保存配置').attributes('aria-busy')).toBe('false')
    expect(wrapper.find('.configuration-messages .el-alert--success').exists()).toBe(false)
  })

  it('机器启用请求保留已保存标签，失败移除等待标记并保留重试入口', async () => {
    const wrapper = mountPage(MachinesView)
    await flushPromises()
    const save = createDeferred<unknown>()
    vi.mocked(api).mockImplementationOnce(() => save.promise)
    await wrapper.get('.machine-enabled-trigger').trigger('keydown', { key: 'ArrowDown' })
    await flushPromises()
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()
    const menu = new DOMWrapper(document.body).get('[role="menu"]')
    expect(menu.attributes('inert')).toBeUndefined()
    expect(menu.isVisible()).toBe(true)
    await new DOMWrapper(document.body).get('[role="menuitem"]').trigger('click')
    await flushPromises()
    const trigger = wrapper.get('.machine-enabled-trigger')
    expect(trigger.text()).toBe('已启用')
    expect(trigger.attributes('aria-busy')).toBe('true')
    expect(trigger.find('.is-loading').exists()).toBe(true)
    expect(wrapper.find('.el-alert--success').exists()).toBe(false)
    save.reject(new ApiError('机器正在使用', 409))
    await flushPromises()
    expect(trigger.text()).toBe('已启用')
    expect(trigger.attributes('aria-busy')).toBe('false')
    expect(trigger.attributes('disabled')).toBeUndefined()
    expect(trigger.find('.is-loading').exists()).toBe(false)
    expect(wrapper.get('[role="alert"]').text()).toContain('机器正在使用')
  })

  it('机器编辑和删除仅在真实请求中显示忙碌，下一次操作清除旧成功提示', async () => {
    const wrapper = mountPage(MachinesView)
    await flushPromises()
    await getButton(wrapper, '编辑').trigger('click')
    await flushPromises()
    const save = createDeferred<unknown>()
    vi.mocked(api).mockImplementationOnce(() => save.promise)
    await wrapper.get('.machine-editor-form').trigger('submit')
    expect(api).toHaveBeenLastCalledWith('/machines/1', expect.objectContaining({ method: 'PUT' }))
    expect(getButton(wrapper, '正在保存').attributes('aria-busy')).toBe('true')
    expect(wrapper.find('.el-alert--success').exists()).toBe(false)
    save.resolve({ machine_id: 1 })
    await flushPromises()
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.get('.el-alert--success').text()).toBe('机器配置已保存，下次启动监测时生效。')

    // 删除请求不复用上次保存成功的提示，失败仍保留确认窗口。
    await getButton(wrapper, '移除').trigger('click')
    const removal = createDeferred<unknown>()
    vi.mocked(api).mockImplementationOnce(() => removal.promise)
    await getButton(wrapper, '确认移除').trigger('click')
    expect(api).toHaveBeenLastCalledWith('/machines/1', { method: 'DELETE' })
    expect(getButton(wrapper, '正在移除').attributes('aria-busy')).toBe('true')
    expect(wrapper.find('.el-alert--success').exists()).toBe(false)
    removal.reject(new ApiError('暂时无法移除', 503))
    await flushPromises()
    expect(wrapper.get('[role="dialog"] [role="alert"]').text()).toBe('暂时无法移除')
    expect(getButton(wrapper, '确认移除').attributes('aria-busy')).toBe('false')
    expect(getButton(wrapper, '保留机器').attributes('disabled')).toBeUndefined()
  })

  it('只读参数常驻以只读输入框展示，不发送额外接口请求', async () => {
    const wrapper = mountPage(ConfigurationView)
    await flushPromises()
    const databaseInput = wrapper.get<HTMLInputElement>('.readonly-list #readonly-database_path')
    expect(databaseInput.element.readOnly).toBe(true)
    expect(databaseInput.element.value).toBe('/private/measurements.db')
    expect(wrapper.get('.readonly-section').text()).toContain('数据库路径')
    expect(vi.mocked(api).mock.calls).toHaveLength(2)
  })
})

describe('保存后的读取生命周期', () => {
  it('卸载后保存请求才成功时不再启动机器列表读取', async () => {
    const save = createDeferred<unknown>()
    vi.mocked(api).mockImplementation(async (path, options) => {
      if (options?.method === 'POST') return save.promise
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
      if (path === '/machines') return { machines: [{ ...machine }] }
      return { settings: structuredClone(settings), revision: 'revision-1' }
    })
    const wrapper = mountPage(MachinesView)
    await flushPromises()
    await getButton(wrapper, '添加机器').trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="机器名称"]').setValue('新机器')
    await wrapper.get('[aria-label="皮带相机序列号"]').setValue('NEWCAM')
    await wrapper.get('[aria-label="频率相机"]').setValue('NEWFREQ')
    await wrapper.get('[aria-label="固定帧率"]').setValue('10')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method === 'POST')).toBe(true)
    wrapper.unmount()
    mountedPages.splice(mountedPages.indexOf(wrapper), 1)
    const requestsAtUnmount = vi.mocked(api).mock.calls.length

    // 写操作已提交，完成后不能再为销毁的页面创建请求。
    save.resolve({})
    await flushPromises()
    expect(vi.mocked(api).mock.calls).toHaveLength(requestsAtUnmount)
  })
})
