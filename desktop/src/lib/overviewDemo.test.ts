import { describe, expect, it } from 'vitest'
import {
  buildOverviewDashboard,
  distributeOverviewCounts,
  overviewMachineOptions,
  type OverviewRange,
} from './overviewDemo'

describe('总览固定演示数据', () => {
  it('今天的数据与设计图的四项核心数量一致', () => {
    expect(buildOverviewDashboard('today', 'all').summary).toEqual({
      cycleCount: 1284,
      noReviewCount: 1236,
      reviewedCount: 16,
      pendingReviewCount: 32,
      abnormalEventCount: 18,
    })
  })

  it.each<OverviewRange>(['today', 'week', 'month'])(
    '%s 所有机器筛选的图表和表格数量闭合',
    (range) => {
      // 检查全部机器及四台单机的汇总与趋势。
      for (const machineId of [
        'all',
        ...overviewMachineOptions.map((machine) => machine.machineId),
      ]) {
        const dashboard = buildOverviewDashboard(range, machineId)
        const { summary, previous } = dashboard
        expect(summary.noReviewCount + summary.reviewedCount + summary.pendingReviewCount).toBe(
          summary.cycleCount,
        )
        expect(previous.noReviewCount + previous.reviewedCount + previous.pendingReviewCount).toBe(
          previous.cycleCount,
        )
        expect(dashboard.machines.reduce((sum, machine) => sum + machine.cycleCount, 0)).toBe(
          summary.cycleCount,
        )
        expect(dashboard.trend.reduce((sum, point) => sum + point.cycleCount, 0)).toBe(
          summary.cycleCount,
        )
        expect(dashboard.trend.reduce((sum, point) => sum + point.pendingReviewCount, 0)).toBe(
          summary.pendingReviewCount,
        )
        expect(dashboard.trend.reduce((sum, point) => sum + point.abnormalEventCount, 0)).toBe(
          summary.abnormalEventCount,
        )
        expect(dashboard.reasons.reduce((sum, reason) => sum + reason.count, 0)).toBe(
          summary.abnormalEventCount,
        )

        // 样例只能来自当前时间范围与选中机器。
        expect(
          dashboard.events.every((event) => event.occurredAt.slice(0, 10) >= dashboard.startDate),
        ).toBe(true)
        expect(
          dashboard.events.every((event) => event.occurredAt.slice(0, 10) <= dashboard.endDate),
        ).toBe(true)
        if (machineId !== 'all')
          expect(dashboard.events.every((event) => event.machineId === machineId)).toBe(true)
      }
    },
  )

  it('少量异常分配后保持整数和总数，零权重位置没有异常', () => {
    expect(distributeOverviewCounts(3, [0, 1, 2, 3])).toEqual([0, 1, 1, 1])
    expect(distributeOverviewCounts(0, [1, 2, 3])).toEqual([0, 0, 0])
  })
})
