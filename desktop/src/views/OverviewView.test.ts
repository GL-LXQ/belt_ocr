import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import OverviewView from './OverviewView.vue'
import { runtime } from '../composables/useRuntime'
import {
  buildOverviewMachineSlots,
  createOverviewDemoSamples,
  summarizeOverviewDemo,
  type OverviewPeriod,
} from '../lib/overviewDemo'
import type { Machine, RuntimeMachine, Snapshot } from '../lib/types'

const referenceTime = new Date(2026, 9, 8, 18, 30)
let wrapper: VueWrapper | undefined

function createMachineFixture(
  overrides: Partial<Machine> & Pick<Machine, 'id' | 'machine_name'>,
): Machine {
  return {
    camera_serial: `CAM-${overrides.id}`,
    frequency_meter_serial: `FREQ-${overrides.id}`,
    enabled: true,
    remark: '',
    roi_x: 0,
    roi_y: 0,
    roi_width: 640,
    roi_height: 480,
    motion_roi_top: 100,
    motion_roi_bottom: 230,
    frequency_roi_x: 0,
    frequency_roi_y: 0,
    frequency_roi_width: 640,
    frequency_roi_height: 480,
    frequency_exposure: -6,
    capture_fps: 30,
    ...overrides,
  }
}

function createRuntimeMachineFixture(
  overrides: Partial<RuntimeMachine> & Pick<RuntimeMachine, 'id'>,
): RuntimeMachine {
  return {
    machine_name: `机器${overrides.id}`,
    camera_serial: `CAM-${overrides.id}`,
    frequency_meter_serial: `FREQ-${overrides.id}`,
    enabled: true,
    camera_state: '相机已连接',
    camera_error: '',
    failure_reason: '',
    status: 'online',
    warning: '',
    warning_version: 0,
    active_cycle_id: null,
    waiting_cycle_reset: false,
    inflight_count: 0,
    ...overrides,
  }
}

function createRuntimeSnapshotFixture(machines: RuntimeMachine[]): Snapshot {
  return {
    status: 'running',
    running: true,
    failure: '',
    failure_summary: '',
    cleanup_failed: false,
    started_at: '2026-10-08T08:00:00',
    sequence: 1,
    machines,
    cycles: [],
  }
}

const fullDbMachines: Machine[] = [
  createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
  createMachineFixture({ id: 2, machine_name: '机器二', enabled: true }),
  createMachineFixture({ id: 3, machine_name: '机器三', enabled: true }),
]

const fullConnectedRuntimeMachines: RuntimeMachine[] = [
  createRuntimeMachineFixture({ id: '1', machine_name: '机器一' }),
  createRuntimeMachineFixture({ id: '2', machine_name: '机器二' }),
  createRuntimeMachineFixture({ id: '3', machine_name: '机器三' }),
]

// 拦截机器表接口返回指定配置，并记录请求路径供断言仅访问 /api/v1/machines。
function mockMachineTableApi(machinesProvider: Machine[] | (() => Machine[])) {
  const requestedUrls: string[] = []
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
    requestedUrls.push(url)
    const machines = typeof machinesProvider === 'function' ? machinesProvider() : machinesProvider
    return new Response(
      JSON.stringify({
        success: true,
        data: { machines },
        message: '',
      }),
      {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      },
    )
  })
  return requestedUrls
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(referenceTime)
  runtime.value = null
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('暗棚 3D 空间数据总览页面交互', () => {
  it('接入机器表三台机名称，并通过周期和机台控件同步更新三联光学总览指标', async () => {
    mockMachineTableApi(fullDbMachines)
    wrapper = mount(OverviewView)
    await flushPromises()

    const samples = createOverviewDemoSamples(referenceTime)
    const slots = buildOverviewMachineSlots(fullDbMachines)
    const numberFormatter = new Intl.NumberFormat('zh-CN')

    // 确认顶部固定三台机入口展示数据库真实机台名，且仅保留巡屏和大屏控制项。
    expect(wrapper.findAll('.scope-btn').map((btn) => btn.text())).toEqual([
      '全产线',
      '机器一',
      '机器二',
      '机器三',
    ])
    expect(wrapper.findAll('.ctrl-btn').map((btn) => btn.text())).toEqual(['巡屏', '大屏'])
    expect(wrapper.text()).not.toContain('日光棚')
    expect(wrapper.text()).not.toContain('暗棚')
    expect(wrapper.get('.freq-alert-ticker').text()).toContain('机器三')

    // 依次切换今日、本周、本月并核对核心汇总数值与日期范围。
    for (const period of ['today', 'week', 'month', 'today'] as OverviewPeriod[]) {
      await wrapper.get(`[data-period="${period}"]`).trigger('click')
      const summary = summarizeOverviewDemo(samples, period, referenceTime, null, undefined, slots)
      expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe(
        numberFormatter.format(summary.cycleCount),
      )
      expect(wrapper.get('[data-metric="passed"] .metric-value').text()).toBe(
        numberFormatter.format(summary.passedBeltCount),
      )
      expect(wrapper.get('[data-metric="failed"] .metric-value').text()).toBe(
        numberFormatter.format(summary.failedBeltCount),
      )
      expect(wrapper.get('[data-metric="rate"] .metric-value').text()).toBe(
        `${summary.passRate!.toFixed(1)}%`,
      )
    }
    expect(wrapper.get('.hud-date').text()).toBe('2026年10月8日')

    // 点击单台机台按钮切换聚焦范围，指标同步缩小到单机统计并展示真实名称。
    await wrapper.get('[data-focus="2"]').trigger('click')
    const machine2Summary = summarizeOverviewDemo(
      samples,
      'today',
      referenceTime,
      2,
      undefined,
      slots,
    )
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe(
      numberFormatter.format(machine2Summary.cycleCount),
    )
    expect(wrapper.get('.meta-pill').text()).toBe('机器二')
  })

  it('仅请求机器表配置接口，检测统计仍明确标记演示数据且不请求检测记录', async () => {
    const requestedUrls = mockMachineTableApi(fullDbMachines)
    wrapper = mount(OverviewView)
    await flushPromises()

    expect(wrapper.get('.demo-tag').text()).toBe('演示数据')
    expect(wrapper.text().match(/演示数据/g)).toHaveLength(1)
    expect(requestedUrls).toEqual(['/api/v1/machines'])
  })

  it('机器表不足三台时仍固定展示三个工位，区分运行、已停用和未配置标记并排除空工位统计', async () => {
    const partialMachines = [
      createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
      createMachineFixture({ id: 2, machine_name: '机器二', enabled: false }),
    ]
    runtime.value = createRuntimeSnapshotFixture([
      createRuntimeMachineFixture({ id: '1', machine_name: '机器一' }),
      createRuntimeMachineFixture({
        id: '2',
        machine_name: '机器二',
        enabled: false,
        status: 'offline',
        camera_state: '未检测',
      }),
    ])
    mockMachineTableApi(partialMachines)
    wrapper = mount(OverviewView)
    await flushPromises()

    // 确认顶部三个工位按钮分别标记 running / disabled / unconfigured。
    expect(wrapper.findAll('.scope-btn').map((btn) => btn.text())).toEqual([
      '全产线',
      '机器一',
      '机器二',
      '03 未配置',
    ])
    expect(wrapper.get('[data-focus="1"]').attributes('data-slot-state')).toBe('running')
    expect(wrapper.get('[data-focus="2"]').attributes('data-slot-state')).toBe('disabled')
    expect(wrapper.get('[data-focus="3"]').attributes('data-slot-state')).toBe('unconfigured')

    // 确认三工位光轨同时展示启用、已停用与未配置占位文案。
    expect(wrapper.get('[data-machine-bar="2"] .m-bar-hz').text()).toBe('已停用')
    expect(wrapper.get('[data-machine-bar="3"] .m-bar-label').text()).toBe('03 未配置')
    expect(wrapper.get('[data-machine-bar="3"] .m-bar-rate').text()).toBe('—')
    expect(wrapper.get('[data-machine-bar="3"] .m-bar-hz').text()).toBe('待接入')

    // 核对全产线汇总仅计算前两个已配置工位，未配置工位 03 不计入总数。
    const samples = createOverviewDemoSamples(referenceTime)
    const partialSlots = buildOverviewMachineSlots(partialMachines, runtime.value.machines)
    const expectedSummary = summarizeOverviewDemo(
      samples,
      'today',
      referenceTime,
      null,
      undefined,
      partialSlots,
    )
    const numberFormatter = new Intl.NumberFormat('zh-CN')
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe(
      numberFormatter.format(expectedSummary.cycleCount),
    )

    // 点击未配置工位 03 后，主指标展示 0 与短横线且不产生 NaN。
    await wrapper.get('[data-focus="3"]').trigger('click')
    expect(wrapper.get('.meta-pill').text()).toBe('未配置工位')
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="rate"] .metric-value').text()).toBe('—')
    expect(wrapper.get('.delta-pill').text()).toBe('暂无环比')
    expect(wrapper.text()).not.toContain('NaN')
  })

  it('根据实时快照区分相机未连接与已连接状态，并在快照变化时自动刷新工位标记', async () => {
    const machines = [
      createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
      createMachineFixture({ id: 2, machine_name: '机器二', enabled: true }),
      createMachineFixture({ id: 3, machine_name: '机器三', enabled: false }),
    ]
    runtime.value = createRuntimeSnapshotFixture([
      createRuntimeMachineFixture({ id: '1', status: 'online', camera_state: '相机已连接' }),
      createRuntimeMachineFixture({ id: '2', status: 'offline', camera_state: '连接失败' }),
      createRuntimeMachineFixture({
        id: '3',
        enabled: false,
        status: 'offline',
        camera_state: '未检测',
      }),
    ])
    mockMachineTableApi(machines)
    wrapper = mount(OverviewView)
    await flushPromises()

    // 工位 1 运行中、工位 2 相机未连接、工位 3 已停用。
    expect(wrapper.get('[data-focus="1"]').attributes('data-slot-state')).toBe('running')
    expect(wrapper.get('[data-focus="2"]').attributes('data-slot-state')).toBe('disconnected')
    expect(wrapper.get('[data-focus="2"]').classes()).toContain('is-disconnected')
    expect(wrapper.get('[data-focus="3"]').attributes('data-slot-state')).toBe('disabled')
    expect(wrapper.get('[data-machine-bar="2"]').classes()).toContain('is-disconnected')
    expect(wrapper.get('[data-machine-bar="2"] .m-bar-hz').text()).toBe('未连接')
    expect(wrapper.get('[data-machine-bar="3"] .m-bar-hz').text()).toBe('已停用')

    // 实时快照中工位 2 相机恢复连接后，自动切换为 running 状态。
    runtime.value = createRuntimeSnapshotFixture([
      ...fullConnectedRuntimeMachines.slice(0, 2),
      createRuntimeMachineFixture({
        id: '3',
        enabled: false,
        status: 'offline',
        camera_state: '未检测',
      }),
    ])
    await nextTick()

    expect(wrapper.get('[data-focus="2"]').attributes('data-slot-state')).toBe('running')
    expect(wrapper.get('[data-focus="2"]').classes()).not.toContain('is-disconnected')
    expect(wrapper.get('[data-machine-bar="2"] .m-bar-hz').text()).toContain('Hz')
  })

  it('机器表为空时三个工位全部标记为未配置，总指标归零且不出现 NaN', async () => {
    mockMachineTableApi([])
    wrapper = mount(OverviewView)
    await flushPromises()

    expect(
      [1, 2, 3].map((slot) => wrapper!.get(`[data-focus="${slot}"]`).attributes('data-slot-state')),
    ).toEqual(['unconfigured', 'unconfigured', 'unconfigured'])
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="rate"] .metric-value').text()).toBe('—')
    expect(wrapper.get('.freq-alert-ticker').text()).toContain('待接入机台')
    expect(wrapper.text()).not.toContain('NaN')
  })

  it('巡屏与大屏控制按钮可正常切换状态，大屏模式下展开覆盖视口', async () => {
    mockMachineTableApi(fullDbMachines)
    wrapper = mount(OverviewView)
    await flushPromises()

    const tourBtn = wrapper.get('[data-control="tour"]')
    const warRoomBtn = wrapper.get('[data-control="warroom"]')

    expect(tourBtn.attributes('aria-pressed')).toBe('false')
    await tourBtn.trigger('click')
    expect(tourBtn.attributes('aria-pressed')).toBe('true')
    expect(tourBtn.text()).toBe('巡屏中')
    expect(wrapper.get('.overview-stage').classes()).toContain('is-touring')

    await warRoomBtn.trigger('click')
    expect(warRoomBtn.attributes('aria-pressed')).toBe('true')
    expect(warRoomBtn.text()).toBe('退出大屏')
    expect(wrapper.get('.overview-stage').classes()).toContain('is-war-room')
  })

  it('跨年本周日期分别展示起止年份', async () => {
    vi.setSystemTime(new Date(2027, 0, 1, 18))
    mockMachineTableApi(fullDbMachines)
    wrapper = mount(OverviewView)
    await flushPromises()

    await wrapper.get('[data-period="week"]').trigger('click')
    expect(wrapper.get('.hud-date').text()).toBe('2026年12月28日 — 2027年1月1日')
  })

  it('当日尚无检测时合格率展示短横线，不伪造为零或 NaN', async () => {
    vi.setSystemTime(new Date(2026, 9, 8, 0, 0, 0))
    mockMachineTableApi(fullDbMachines)
    wrapper = mount(OverviewView)
    await flushPromises()

    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="passed"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="failed"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="rate"] .metric-value').text()).toBe('—')
    expect(wrapper.text()).not.toContain('NaN')
  })

  it('在 KeepAlive 缓存切走与切回时重新拉取机器表并更新工位状态', async () => {
    let currentMachines = [createMachineFixture({ id: 1, machine_name: '机器一', enabled: true })]
    const requestedUrls = mockMachineTableApi(() => currentMachines)

    const visible = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, { default: () => (visible.value ? h(OverviewView) : null) })
      },
    })
    wrapper = mount(Host)
    await flushPromises()

    expect(wrapper.get('[data-focus="2"]').attributes('data-slot-state')).toBe('unconfigured')

    // 切离总览页后在机器管理页新增 2 号机，再切回总览页自动刷新。
    visible.value = false
    await flushPromises()
    currentMachines = [
      createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
      createMachineFixture({ id: 2, machine_name: '新二号机', enabled: false }),
    ]
    visible.value = true
    await flushPromises()

    expect(requestedUrls.length).toBeGreaterThanOrEqual(2)
    expect(wrapper.get('[data-focus="2"]').text()).toBe('新二号机')
    expect(wrapper.get('[data-focus="2"]').attributes('data-slot-state')).toBe('disabled')
  })
})
