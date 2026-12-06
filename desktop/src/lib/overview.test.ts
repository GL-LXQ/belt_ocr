import { describe, expect, it, vi } from 'vitest'
import { allocateShares, buildComparison, buildOverviewSlots, formatOverviewDate } from './overview'
import { drawComparisonChart, drawTrendChart, hitChartBucket } from './overviewCharts'
import { overviewFixture, overviewSnapshot, runtimeCycle, runtimeMachine } from '../testOverview'

describe('三工位检测总览', () => {
  it('按最大余数分配显示百分比，零产量与零占比均可区分', () => {
    expect(allocateShares([1, 1, 1])).toEqual([33.4, 33.3, 33.3])
    expect(allocateShares([0, 1, 7])).toEqual([0, 12.5, 87.5])
    expect(allocateShares([0, 0, 0])).toEqual([null, null, null])
    expect(buildOverviewSlots(null, null).map((slot) => slot.slotState)).toEqual(
      Array(3).fill('unconfigured'),
    )
  })

  it('工位顺序使用服务端映射，旧周期和已关闭现场不会驱动滚带', () => {
    const summary = overviewFixture()
    const cycle = runtimeCycle('C', 'RUNNING')
    const machine = runtimeMachine('5', { active_cycle_id: 'C' })
    const slots = buildOverviewSlots(summary, overviewSnapshot([cycle], [machine]))
    expect(slots.map((slot) => slot.slotState)).toEqual(['running', 'disconnected', 'disabled'])
    expect(slots[0]).toMatchObject({ machineId: 5, slotIndex: 1, extended: true, scanning: true })
    cycle.stages = { frequency_collection: 'running' }
    expect(buildOverviewSlots(summary, overviewSnapshot([cycle], [machine]))[0].scanning).toBe(true)
    cycle.onsite_phase_closed = true
    expect(buildOverviewSlots(summary, overviewSnapshot([cycle], [machine]))[0].scanning).toBe(
      false,
    )
    expect(buildOverviewSlots(summary, overviewSnapshot([cycle]))[0].extended).toBe(false)
  })

  it('全线只画已配置工位，单机坐标轴保留完整上月多出的三天', () => {
    const summary = overviewFixture('month')
    const slots = buildOverviewSlots(summary, null)
    const all = buildComparison(summary, slots, null)
    expect(all.series.map((line) => line.color)).toEqual(slots.map((slot) => slot.color))
    const focused = buildComparison(summary, slots, 3)
    expect(focused.labels).toHaveLength(31)
    expect(focused.labels.at(-1)).toBe('31日')
    expect(focused.series[0].values).toHaveLength(28)
    expect(focused.series[1]).toMatchObject({
      dashed: true,
      values: summary.slots[2].previous_counts,
    })
    summary.slots[2].machine_id = null
    expect(buildComparison(summary, buildOverviewSlots(summary, null), null).series).toHaveLength(2)
    expect(buildComparison(summary, buildOverviewSlots(summary, null), 3).series).toHaveLength(0)
    summary.current_buckets[0] = '2025-12-29'
    summary.as_of = '2026-01-01T15:56:00+08:00'
    expect(formatOverviewDate(summary)).toBe('2025年12月29日 — 2026年1月1日')
  })

  it.each([
    { needs_review: false, reviewed_at: null, model_reviewed: false, expected: 'empty', pending: false },
    {
      needs_review: true,
      reviewed_at: '2026-02-01T10:00:00Z',
      model_reviewed: false,
      expected: 'empty',
      pending: false,
    },
    { needs_review: true, reviewed_at: null, model_reviewed: false, expected: 'missing', pending: true },
    { needs_review: true, reviewed_at: null, model_reviewed: true, expected: 'missing', pending: false },
  ])(
    '频率留空按同一复核状态展示，模型已预审不再标为单机待复核 %j',
    ({ needs_review, reviewed_at, model_reviewed, expected, pending }) => {
      const summary = overviewFixture()
      summary.slots[0].latest_record = {
        ...summary.slots[2].latest_record!,
        machine_id: 5,
        final_frequency_hz: null,
        needs_review,
        reviewed_at,
        model_reviewed,
      }
      const machine = runtimeMachine('5', { status: 'offline' })
      for (const cycles of [
        [],
        [{ ...runtimeCycle('latest', 'COMMITTED'), final_frequency_hz: 45 }],
      ]) {
        const slot = buildOverviewSlots(summary, overviewSnapshot(cycles, [machine]))[0]
        expect(slot).toMatchObject({
          frequencyStatus: expected,
          frequencyHz: null,
          needsReview: pending,
        })
      }
    },
  )

  it('柱图以渐变和圆角区分当前时段，同轴曲线保留虚线并跳过未来空桶', () => {
    const addColorStop = vi.fn()
    const ctx = new Proxy(
      {
        roundRect: vi.fn(),
        arc: vi.fn(),
        measureText: (label: string) => ({ width: label.length * 7 }),
        createLinearGradient: () => ({ addColorStop }),
        setLineDash: vi.fn(),
        createRadialGradient: () => ({ addColorStop: vi.fn() }),
      },
      {
        get(target, prop, receiver) {
          return Reflect.get(target, prop, receiver) ?? vi.fn()
        },
      },
    )
    const canvas = {
      getBoundingClientRect: () => ({ width: 240, height: 140 }),
      getContext: () => ctx,
    } as unknown as HTMLCanvasElement
    const summary = overviewFixture()
    const slots = buildOverviewSlots(summary, null)
    drawTrendChart(canvas, [2, 0, 3, null], ['00', '01', '02', '03'], 2, {
      index: null,
      x: 0,
      y: 0,
    })
    expect(ctx.roundRect).toHaveBeenCalledTimes(2)
    expect(addColorStop).toHaveBeenCalledWith(0, '#adffff')
    expect(addColorStop).toHaveBeenCalledWith(0, '#dbeeffdc')
    const { series, labels } = buildComparison(summary, slots, 1)
    ctx.arc.mockClear()
    drawComparisonChart(canvas, series, labels, { index: null, x: 0, y: 0 })
    expect(ctx.setLineDash).toHaveBeenCalledWith([5, 4])
    expect(ctx.arc).toHaveBeenCalledTimes(3 + 24)
    expect(hitChartBucket(229, 240, 24)).toBe(23)
    expect(hitChartBucket(230, 240, 24)).toBeNull()
  })
})
