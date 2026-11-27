import { describe, expect, it } from 'vitest'
import {
  OVERVIEW_DEMO_MACHINES,
  buildOverviewMachineSlots,
  createEmptyOverviewLiveDelta,
  createOverviewDemoSamples,
  formatOverviewDateRange,
  hzToFrequencyBinIndex,
  summarizeOverviewDemo,
  type OverviewPeriod,
  type OverviewSample,
} from './overviewDemo'
import type { Machine, RuntimeMachine } from './types'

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

const referenceTime = new Date(2026, 9, 8, 18, 30)
const periods: OverviewPeriod[] = ['today', 'week', 'month']

describe('数据总览演示统计', () => {
  it('固定三台演示机且默认全部启用', () => {
    expect(OVERVIEW_DEMO_MACHINES).toHaveLength(3)
    expect(OVERVIEW_DEMO_MACHINES.map((machine) => machine.name)).toEqual([
      '1号机',
      '2号机',
      '3号机',
    ])
    expect(OVERVIEW_DEMO_MACHINES.every((machine) => machine.enabled)).toBe(true)
  })

  it.each(periods)('%s 的指标、趋势与三台机汇总保持一致', (period) => {
    const samples = createOverviewDemoSamples(referenceTime)
    const summary = summarizeOverviewDemo(samples, period, referenceTime)
    const selectedSamples = samples.filter((sample) => sample.recordedAt >= summary.startDate)

    // 将检测总数与原始记录、时间轴和机器检测数量分别核对。
    const expectedCycles = selectedSamples.reduce((total, sample) => total + sample.cycleCount, 0)
    expect(summary.cycleCount).toBeGreaterThan(0)
    expect(summary.cycleCount).toBe(expectedCycles)
    expect(summary.trend.reduce((total, bucket) => total + (bucket.cycleCount ?? 0), 0)).toBe(
      expectedCycles,
    )
    expect(summary.machines).toHaveLength(3)
    expect(summary.machines.reduce((total, machine) => total + machine.cycleCount, 0)).toBe(
      expectedCycles,
    )

    // 分别核对三类皮带数量与频率分布 12 分桶。
    for (const field of ['passedBeltCount', 'failedBeltCount', 'unjudgedBeltCount'] as const) {
      const expectedCount = selectedSamples.reduce((total, sample) => total + sample[field], 0)
      expect(summary[field]).toBe(expectedCount)
      expect(summary.machines.reduce((total, machine) => total + machine[field], 0)).toBe(
        expectedCount,
      )
    }
    expect(summary.unjudgedBeltCount).toBeGreaterThan(0)
    expect(summary.cycleCount).toBe(summary.judgedBeltCount + summary.unjudgedBeltCount)
    expect(summary.frequencyDistribution.counts).toHaveLength(12)
    expect(
      summary.frequencyDistribution.lowCount + summary.frequencyDistribution.highCount,
    ).toBeGreaterThan(0)

    // 每份记录和每台机器均满足三类判定数量之和等于检测总数。
    for (const record of [...selectedSamples, ...summary.machines]) {
      expect(record.cycleCount).toBe(
        record.passedBeltCount + record.failedBeltCount + record.unjudgedBeltCount,
      )
    }
  })

  it('按单机筛选时仅汇总选中机台的指标和趋势，但保留全部三台机列表', () => {
    const samples = createOverviewDemoSamples(referenceTime)
    const allSummary = summarizeOverviewDemo(samples, 'today', referenceTime)
    const machine1Summary = summarizeOverviewDemo(samples, 'today', referenceTime, 1)
    const machine1Row = allSummary.machines.find((machine) => machine.machineId === 1)!

    expect(machine1Summary.machines).toHaveLength(3)
    expect(machine1Summary.cycleCount).toBe(machine1Row.cycleCount)
    expect(machine1Summary.passedBeltCount).toBe(machine1Row.passedBeltCount)
    expect(machine1Summary.failedBeltCount).toBe(machine1Row.failedBeltCount)
    expect(
      machine1Summary.trend.reduce((total, bucket) => total + (bucket.cycleCount ?? 0), 0),
    ).toBe(machine1Row.cycleCount)
  })

  it('实时增量正确累加到对应机台、总指标、最新时段和频率分桶', () => {
    const samples = createOverviewDemoSamples(referenceTime)
    const base = summarizeOverviewDemo(samples, 'today', referenceTime)
    const liveDelta = createEmptyOverviewLiveDelta()
    const hitBin = hzToFrequencyBinIndex(61.8)
    liveDelta[3].cycle += 1
    liveDelta[3].fail += 1
    liveDelta[3].extraBins[hitBin] += 1

    const updated = summarizeOverviewDemo(samples, 'today', referenceTime, null, liveDelta)
    expect(updated.cycleCount).toBe(base.cycleCount + 1)
    expect(updated.failedBeltCount).toBe(base.failedBeltCount + 1)
    expect(updated.trend[updated.latestBucketIndex].cycleCount).toBe(
      (base.trend[base.latestBucketIndex].cycleCount ?? 0) + 1,
    )
    expect(updated.frequencyDistribution.counts[hitBin]).toBe(
      base.frequencyDistribution.counts[hitBin] + 1,
    )
  })

  it('同一快照生成稳定数据，切换范围不重造检测结果', () => {
    const samples = createOverviewDemoSamples(referenceTime)
    expect(createOverviewDemoSamples(referenceTime)).toEqual(samples)
    const today = summarizeOverviewDemo(samples, 'today', referenceTime)
    const week = summarizeOverviewDemo(samples, 'week', referenceTime)
    const month = summarizeOverviewDemo(samples, 'month', referenceTime)

    // 当前日数据同时包含在本周和本月的对应日期中。
    expect(week.trend.find((bucket) => bucket.label === '10/8')?.cycleCount).toBe(today.cycleCount)
    expect(month.trend.find((bucket) => bucket.label === '10/8')?.cycleCount).toBe(today.cycleCount)
    expect(month.cycleCount).toBeGreaterThan(week.cycleCount)
    expect(week.cycleCount).toBeGreaterThan(today.cycleCount)
    expect(summarizeOverviewDemo(samples, 'today', referenceTime)).toEqual(today)
  })

  it('时间轴按小时或自然日分组，未来时段不生成结果', () => {
    const samples = createOverviewDemoSamples(referenceTime)
    const today = summarizeOverviewDemo(samples, 'today', referenceTime)
    const week = summarizeOverviewDemo(samples, 'week', referenceTime)
    const month = summarizeOverviewDemo(samples, 'month', referenceTime)

    expect(today.trend).toHaveLength(24)
    expect(today.trend[0].label).toBe('00:00')
    expect(week.trend).toHaveLength(7)
    expect(week.trend[0].label).toBe('10/5')
    expect(month.trend).toHaveLength(31)
    expect(month.trend[0].label).toBe('10/1')

    expect(today.trend.slice(19).every((bucket) => bucket.cycleCount === null)).toBe(true)
    expect(week.trend.slice(4).every((bucket) => bucket.cycleCount === null)).toBe(true)
    expect(month.trend.slice(8).every((bucket) => bucket.cycleCount === null)).toBe(true)
    expect(samples.every((sample) => sample.recordedAt < referenceTime)).toBe(true)
  })

  it.each([new Date(2027, 0, 1, 18), new Date(2026, 9, 1, 18)])(
    '跨月或跨年时本周保留前一个月的记录：%s',
    (snapshotTime) => {
      const samples = createOverviewDemoSamples(snapshotTime)
      const week = summarizeOverviewDemo(samples, 'week', snapshotTime)
      const month = summarizeOverviewDemo(samples, 'month', snapshotTime)
      expect(week.startDate.getDay()).toBe(1)
      expect(week.startDate.getMonth()).not.toBe(month.startDate.getMonth())
      expect(week.cycleCount).toBeGreaterThan(month.cycleCount)
      expect(week.trend[0].cycleCount).toBeGreaterThan(0)
    },
  )

  it('跨年本周日期格式化分别展示起止年份', () => {
    expect(formatOverviewDateRange(new Date(2026, 11, 28), new Date(2027, 0, 1), 'week')).toBe(
      '2026年12月28日 — 2027年1月1日',
    )
    expect(formatOverviewDateRange(new Date(2026, 9, 8), new Date(2026, 9, 8), 'today')).toBe(
      '2026年10月8日',
    )
  })

  it('闰年二月保留二十九天，零点合格率显示无判定结果', () => {
    const midnight = new Date(2028, 1, 29)
    const samples = createOverviewDemoSamples(midnight)
    const month = summarizeOverviewDemo(samples, 'month', midnight)
    const today = summarizeOverviewDemo(samples, 'today', midnight)
    expect(month.trend).toHaveLength(29)
    expect(today.cycleCount).toBe(0)
    expect(today.judgedBeltCount).toBe(0)
    expect(today.passRate).toBeNull()
  })

  it('检测总数包含未判定结果，合格率仅使用已判定数量', () => {
    const samples: OverviewSample[] = [
      {
        recordedAt: new Date(2026, 9, 8, 8),
        machineId: 1,
        cycleCount: 25,
        passedBeltCount: 4,
        failedBeltCount: 1,
        unjudgedBeltCount: 20,
      },
    ]
    const summary = summarizeOverviewDemo(samples, 'today', referenceTime)
    expect(summary.cycleCount).toBe(25)
    expect(summary.judgedBeltCount).toBe(5)
    expect(summary.passRate).toBe(80)
    expect(summary.trend[8].cycleCount).toBe(25)
  })

  it.each([
    { passedBeltCount: 0, failedBeltCount: 0, unjudgedBeltCount: 5, passRate: null },
    { passedBeltCount: 5, failedBeltCount: 0, unjudgedBeltCount: 0, passRate: 100 },
    { passedBeltCount: 0, failedBeltCount: 5, unjudgedBeltCount: 0, passRate: 0 },
    { passedBeltCount: 0, failedBeltCount: 0, unjudgedBeltCount: 0, passRate: null },
  ])('正确处理单一判定和无检测结果：%j', (counts) => {
    const cycleCount = counts.passedBeltCount + counts.failedBeltCount + counts.unjudgedBeltCount
    const samples: OverviewSample[] = [
      {
        recordedAt: new Date(2026, 9, 8, 8),
        machineId: 1,
        cycleCount,
        passedBeltCount: counts.passedBeltCount,
        failedBeltCount: counts.failedBeltCount,
        unjudgedBeltCount: counts.unjudgedBeltCount,
      },
    ]
    const summary = summarizeOverviewDemo(samples, 'today', referenceTime)
    expect(summary.cycleCount).toBe(cycleCount)
    expect(summary.passRate).toBe(counts.passRate)
    expect(summary.judgedBeltCount + summary.unjudgedBeltCount).toBe(cycleCount)
  })

  it('将数据库机器表与相机实时连接状态映射到固定三个物理工位并补齐未配置工位', () => {
    // 完整三台启用机器且相机均在线时，按 id 升序填入 01/02/03 工位并标记为 running。
    const fullSlots = buildOverviewMachineSlots(
      [
        createMachineFixture({ id: 3, machine_name: '机器三', enabled: true }),
        createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
        createMachineFixture({ id: 2, machine_name: '机器二', enabled: true }),
      ],
      [
        createRuntimeMachineFixture({ id: '1' }),
        createRuntimeMachineFixture({ id: '2' }),
        createRuntimeMachineFixture({ id: '3' }),
      ],
    )
    expect(fullSlots).toHaveLength(3)
    expect(fullSlots.map((slot) => slot.name)).toEqual(['机器一', '机器二', '机器三'])
    expect(fullSlots.map((slot) => slot.slotCode)).toEqual(['01', '02', '03'])
    expect(fullSlots.map((slot) => slot.slotState)).toEqual(['running', 'running', 'running'])

    // 区分相机已连接、相机未连接/故障、已停用与未配置四种状态。
    const mixedSlots = buildOverviewMachineSlots(
      [
        createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
        createMachineFixture({ id: 2, machine_name: '机器二', enabled: true }),
        createMachineFixture({ id: 3, machine_name: '机器三', enabled: false }),
      ],
      [
        createRuntimeMachineFixture({ id: '1', status: 'online', camera_state: '相机已连接' }),
        createRuntimeMachineFixture({ id: '2', status: 'offline', camera_state: '连接失败' }),
        createRuntimeMachineFixture({ id: '3', enabled: false, status: 'offline', camera_state: '未检测' }),
      ],
    )
    expect(mixedSlots.map((slot) => slot.slotState)).toEqual(['running', 'disconnected', 'disabled'])

    // 未启动监测（未检测）、连接中、相机故障、存在故障原因或无实时快照均归为 disconnected。
    const offlineSlots = buildOverviewMachineSlots(
      [
        createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
        createMachineFixture({ id: 2, machine_name: '机器二', enabled: true }),
        createMachineFixture({ id: 3, machine_name: '机器三', enabled: true }),
      ],
      [
        createRuntimeMachineFixture({ id: '1', status: 'offline', camera_state: '未检测' }),
        createRuntimeMachineFixture({ id: '2', status: 'online', camera_state: '相机故障' }),
        createRuntimeMachineFixture({
          id: '3',
          status: 'online',
          camera_state: '相机已连接',
          failure_reason: '机器事件队列已满',
        }),
      ],
    )
    expect(offlineSlots.map((slot) => slot.slotState)).toEqual([
      'disconnected',
      'disconnected',
      'disconnected',
    ])

    // 仅配置两台机器（1 启用无快照 + 1 停用）时，第 1 工位未连接，第 3 工位补齐为未配置空工位。
    const partialSlots = buildOverviewMachineSlots([
      createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
      createMachineFixture({ id: 2, machine_name: '机器二', enabled: false }),
    ])
    expect(partialSlots.map((slot) => slot.slotState)).toEqual([
      'disconnected',
      'disabled',
      'unconfigured',
    ])
    expect(partialSlots[2]).toMatchObject({
      slotIndex: 3,
      slotCode: '03',
      machineId: null,
      name: '未配置工位',
      configured: false,
      enabled: false,
    })

    // 空机器表时全部三个工位均标记为未配置。
    const emptySlots = buildOverviewMachineSlots([])
    expect(emptySlots).toHaveLength(3)
    expect(emptySlots.every((slot) => slot.slotState === 'unconfigured' && !slot.configured)).toBe(
      true,
    )

    // 超过三台机器时按 id 升序截取前 3 台，空白名称回退为默认工位名，物理工位号保持 01/02/03。
    const overflowSlots = buildOverviewMachineSlots([
      createMachineFixture({ id: 9, machine_name: '九号机' }),
      createMachineFixture({ id: 5, machine_name: '   ' }),
      createMachineFixture({ id: 2, machine_name: '二号产线' }),
      createMachineFixture({ id: 1, machine_name: '一号产线' }),
    ])
    expect(overflowSlots.map((slot) => slot.machineId)).toEqual([1, 2, 5])
    expect(overflowSlots.map((slot) => slot.name)).toEqual(['一号产线', '二号产线', '3号机'])
    expect(overflowSlots.map((slot) => slot.slotCode)).toEqual(['01', '02', '03'])
  })

  it('未配置空工位保留在三工位列表中但不计入全产线汇总、趋势和频率分布', () => {
    const samples = createOverviewDemoSamples(referenceTime)
    const partialSlots = buildOverviewMachineSlots([
      createMachineFixture({ id: 1, machine_name: '机器一', enabled: true }),
      createMachineFixture({ id: 2, machine_name: '机器二', enabled: false }),
    ])
    const liveDelta = createEmptyOverviewLiveDelta()
    liveDelta[3].cycle += 10
    liveDelta[3].fail += 10
    liveDelta[3].extraBins[0] += 10

    // 全产线汇总仅累计前两个已配置工位，忽略第 3 工位样本与实时增量。
    const partialSummary = summarizeOverviewDemo(
      samples,
      'today',
      referenceTime,
      null,
      liveDelta,
      partialSlots,
    )
    expect(partialSummary.machines).toHaveLength(3)
    expect(partialSummary.machines[2]).toMatchObject({
      configured: false,
      cycleCount: 0,
      passedBeltCount: 0,
      failedBeltCount: 0,
      passRate: null,
    })
    const expectedConfiguredCycles =
      partialSummary.machines[0].cycleCount + partialSummary.machines[1].cycleCount
    expect(partialSummary.cycleCount).toBe(expectedConfiguredCycles)
    expect(
      partialSummary.trend.reduce((total, bucket) => total + (bucket.cycleCount ?? 0), 0),
    ).toBe(expectedConfiguredCycles)

    // 单选未配置工位返回全零与空合格率。
    const unconfiguredFocus = summarizeOverviewDemo(
      samples,
      'today',
      referenceTime,
      3,
      liveDelta,
      partialSlots,
    )
    expect(unconfiguredFocus.cycleCount).toBe(0)
    expect(unconfiguredFocus.passRate).toBeNull()
    expect(unconfiguredFocus.frequencyDistribution.lowCount).toBe(0)
    expect(unconfiguredFocus.frequencyDistribution.highCount).toBe(0)
    expect(unconfiguredFocus.frequencyDistribution.meanHz).toBeNull()

    // 零台已配置机器时全产线返回全零与空合格率。
    const emptySummary = summarizeOverviewDemo(
      samples,
      'today',
      referenceTime,
      null,
      liveDelta,
      buildOverviewMachineSlots([]),
    )
    expect(emptySummary.cycleCount).toBe(0)
    expect(emptySummary.passRate).toBeNull()
  })
})
