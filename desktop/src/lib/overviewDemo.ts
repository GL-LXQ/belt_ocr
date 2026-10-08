export type OverviewRange = 'today' | 'week' | 'month'
export type OverviewMachineMetric = 'cycleCount' | 'pendingReviewCount' | 'abnormalEventCount'
export type OverviewEventInterval = 'hour' | 'day' | 'week'

export interface OverviewCounts {
  cycleCount: number
  noReviewCount: number
  reviewedCount: number
  pendingReviewCount: number
  abnormalEventCount: number
}

export interface OverviewMachine extends OverviewCounts {
  machineId: string
  machineName: string
  previous: OverviewCounts
}

export interface OverviewEvent {
  eventId: string
  occurredAt: string
  machineId: string
  machineName: string
  reason: string
  description: string
  handlingStatus: '待处理' | '已处理'
}

interface OverviewFixture {
  label: string
  startDate: string
  comparisonLabel: string
  trendLabels: string[]
  cycleWeights: number[]
  eventWeights: number[]
  reasonWeights: number[]
  machines: OverviewMachine[]
}

export interface OverviewDashboard {
  label: string
  startDate: string
  endDate: string
  comparisonLabel: string
  summary: OverviewCounts
  previous: OverviewCounts
  machines: OverviewMachine[]
  trend: {
    label: string
    cycleCount: number
    pendingReviewCount: number
    abnormalEventCount: number
  }[]
  reasons: { label: string; count: number; color: string }[]
  events: OverviewEvent[]
}

// 集中保存演示日期、机器选项和异常分类。
export const overviewDemoDate = '2024-12-25'
export const overviewMachineOptions = [
  { machineId: 'machine-1', machineName: '1号皮带机' },
  { machineId: 'machine-2', machineName: '2号皮带机' },
  { machineId: 'machine-3', machineName: '3号皮带机' },
  { machineId: 'machine-4', machineName: '4号皮带机' },
]
const abnormalReasons = [
  { label: 'OCR 识别异常', color: '#ef5357' },
  { label: '后台处理积压', color: '#ff981f' },
  { label: '设备通信故障', color: '#f4bc28' },
  { label: '图像质量问题', color: '#3278f6' },
  { label: '其他异常', color: '#9cb3d6' },
]

// 保存三个时间范围的固定数量及趋势权重。
const overviewFixtures: Record<OverviewRange, OverviewFixture> = {
  today: {
    label: '今天',
    startDate: overviewDemoDate,
    comparisonLabel: '较昨日',
    trendLabels: Array.from(
      { length: 24 },
      (_hourValue, hourIndex) => `${String(hourIndex).padStart(2, '0')}:00`,
    ),
    cycleWeights: [
      4, 12, 10, 6, 12, 22, 27, 23, 32, 37, 36, 47, 32, 28, 41, 45, 56, 74, 56, 53, 57, 59, 71, 56,
    ],
    eventWeights: [0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 2, 2, 0, 3, 4, 1, 1, 1, 0, 0, 0, 0, 0, 0],
    reasonWeights: [8, 4, 3, 2, 1],
    machines: [
      {
        ...overviewMachineOptions[0],
        cycleCount: 320,
        noReviewCount: 308,
        reviewedCount: 4,
        pendingReviewCount: 8,
        abnormalEventCount: 4,
        previous: {
          cycleCount: 290,
          noReviewCount: 276,
          reviewedCount: 5,
          pendingReviewCount: 9,
          abnormalEventCount: 6,
        },
      },
      {
        ...overviewMachineOptions[1],
        cycleCount: 286,
        noReviewCount: 274,
        reviewedCount: 6,
        pendingReviewCount: 6,
        abnormalEventCount: 3,
        previous: {
          cycleCount: 254,
          noReviewCount: 240,
          reviewedCount: 5,
          pendingReviewCount: 9,
          abnormalEventCount: 5,
        },
      },
      {
        ...overviewMachineOptions[2],
        cycleCount: 412,
        noReviewCount: 399,
        reviewedCount: 1,
        pendingReviewCount: 12,
        abnormalEventCount: 8,
        previous: {
          cycleCount: 364,
          noReviewCount: 349,
          reviewedCount: 4,
          pendingReviewCount: 11,
          abnormalEventCount: 10,
        },
      },
      {
        ...overviewMachineOptions[3],
        cycleCount: 266,
        noReviewCount: 255,
        reviewedCount: 5,
        pendingReviewCount: 6,
        abnormalEventCount: 3,
        previous: {
          cycleCount: 238,
          noReviewCount: 225,
          reviewedCount: 5,
          pendingReviewCount: 8,
          abnormalEventCount: 4,
        },
      },
    ],
  },
  week: {
    label: '本周',
    startDate: '2024-12-23',
    comparisonLabel: '较上周同期',
    trendLabels: ['12-23', '12-24', '12-25'],
    cycleWeights: [1082, 1146, 1284],
    eventWeights: [11, 25, 18],
    reasonWeights: [24, 12, 8, 6, 4],
    machines: [
      {
        ...overviewMachineOptions[0],
        cycleCount: 880,
        noReviewCount: 836,
        reviewedCount: 20,
        pendingReviewCount: 24,
        abnormalEventCount: 12,
        previous: {
          cycleCount: 810,
          noReviewCount: 769,
          reviewedCount: 16,
          pendingReviewCount: 25,
          abnormalEventCount: 15,
        },
      },
      {
        ...overviewMachineOptions[1],
        cycleCount: 782,
        noReviewCount: 751,
        reviewedCount: 15,
        pendingReviewCount: 16,
        abnormalEventCount: 10,
        previous: {
          cycleCount: 750,
          noReviewCount: 710,
          reviewedCount: 20,
          pendingReviewCount: 20,
          abnormalEventCount: 12,
        },
      },
      {
        ...overviewMachineOptions[2],
        cycleCount: 1128,
        noReviewCount: 1087,
        reviewedCount: 13,
        pendingReviewCount: 28,
        abnormalEventCount: 21,
        previous: {
          cycleCount: 1060,
          noReviewCount: 1000,
          reviewedCount: 28,
          pendingReviewCount: 32,
          abnormalEventCount: 28,
        },
      },
      {
        ...overviewMachineOptions[3],
        cycleCount: 722,
        noReviewCount: 694,
        reviewedCount: 12,
        pendingReviewCount: 16,
        abnormalEventCount: 11,
        previous: {
          cycleCount: 700,
          noReviewCount: 670,
          reviewedCount: 10,
          pendingReviewCount: 20,
          abnormalEventCount: 14,
        },
      },
    ],
  },
  month: {
    label: '本月',
    startDate: '2024-12-01',
    comparisonLabel: '较上月同期',
    trendLabels: Array.from(
      { length: 25 },
      (_dayValue, dayIndex) => `12-${String(dayIndex + 1).padStart(2, '0')}`,
    ),
    cycleWeights: [
      32, 38, 42, 36, 45, 44, 37, 40, 49, 51, 48, 56, 52, 47, 50, 59, 62, 53, 58, 63, 54, 61, 60,
      64, 71,
    ],
    eventWeights: [2, 1, 3, 2, 4, 1, 3, 2, 4, 3, 2, 4, 3, 4, 5, 3, 2, 5, 4, 7, 3, 6, 5, 6, 9],
    reasonWeights: [42, 28, 16, 12, 8],
    machines: [
      {
        ...overviewMachineOptions[0],
        cycleCount: 6420,
        noReviewCount: 6152,
        reviewedCount: 132,
        pendingReviewCount: 136,
        abnormalEventCount: 28,
        previous: {
          cycleCount: 5910,
          noReviewCount: 5601,
          reviewedCount: 134,
          pendingReviewCount: 175,
          abnormalEventCount: 39,
        },
      },
      {
        ...overviewMachineOptions[1],
        cycleCount: 5816,
        noReviewCount: 5590,
        reviewedCount: 108,
        pendingReviewCount: 118,
        abnormalEventCount: 23,
        previous: {
          cycleCount: 5320,
          noReviewCount: 5072,
          reviewedCount: 98,
          pendingReviewCount: 150,
          abnormalEventCount: 31,
        },
      },
      {
        ...overviewMachineOptions[2],
        cycleCount: 8052,
        noReviewCount: 7776,
        reviewedCount: 132,
        pendingReviewCount: 144,
        abnormalEventCount: 36,
        previous: {
          cycleCount: 7640,
          noReviewCount: 7288,
          reviewedCount: 142,
          pendingReviewCount: 210,
          abnormalEventCount: 47,
        },
      },
      {
        ...overviewMachineOptions[3],
        cycleCount: 5468,
        noReviewCount: 5238,
        reviewedCount: 126,
        pendingReviewCount: 104,
        abnormalEventCount: 19,
        previous: {
          cycleCount: 5020,
          noReviewCount: 4780,
          reviewedCount: 90,
          pendingReviewCount: 150,
          abnormalEventCount: 28,
        },
      },
    ],
  },
}

// 保存仅供静态详情与列表展示的异常样例。
const overviewEvents: OverviewEvent[] = [
  {
    eventId: 'DEMO-018',
    occurredAt: '2024-12-25 14:32:18',
    ...overviewMachineOptions[2],
    reason: 'OCR 识别异常',
    description: '号码识别失败，图像模糊',
    handlingStatus: '待处理',
  },
  {
    eventId: 'DEMO-017',
    occurredAt: '2024-12-25 13:18:07',
    ...overviewMachineOptions[0],
    reason: '后台处理积压',
    description: '后台处理容量已满，本次启动未采集',
    handlingStatus: '待处理',
  },
  {
    eventId: 'DEMO-016',
    occurredAt: '2024-12-25 11:45:33',
    ...overviewMachineOptions[1],
    reason: '设备通信故障',
    description: '频率仪未返回有效读数',
    handlingStatus: '已处理',
  },
  {
    eventId: 'DEMO-015',
    occurredAt: '2024-12-25 10:22:11',
    ...overviewMachineOptions[3],
    reason: 'OCR 识别异常',
    description: '识别结果缺少完整文字行',
    handlingStatus: '待处理',
  },
  {
    eventId: 'DEMO-014',
    occurredAt: '2024-12-25 09:17:06',
    ...overviewMachineOptions[2],
    reason: '图像质量问题',
    description: '图像遮挡，未获取可靠文字',
    handlingStatus: '已处理',
  },
  {
    eventId: 'DEMO-013',
    occurredAt: '2024-12-24 16:08:42',
    ...overviewMachineOptions[0],
    reason: '设备通信故障',
    description: '相机连接中断',
    handlingStatus: '已处理',
  },
  {
    eventId: 'DEMO-012',
    occurredAt: '2024-12-24 10:36:20',
    ...overviewMachineOptions[1],
    reason: '后台处理积压',
    description: '后台周期数量达到处理容量',
    handlingStatus: '待处理',
  },
  {
    eventId: 'DEMO-011',
    occurredAt: '2024-12-23 15:22:09',
    ...overviewMachineOptions[3],
    reason: '图像质量问题',
    description: '图像曝光不足',
    handlingStatus: '已处理',
  },
  {
    eventId: 'DEMO-010',
    occurredAt: '2024-12-20 11:04:35',
    ...overviewMachineOptions[2],
    reason: 'OCR 识别异常',
    description: '未识别到可靠文字',
    handlingStatus: '已处理',
  },
  {
    eventId: 'DEMO-009',
    occurredAt: '2024-12-16 09:48:16',
    ...overviewMachineOptions[1],
    reason: '其他异常',
    description: '周期在采集完成前被中断',
    handlingStatus: '已处理',
  },
  {
    eventId: 'DEMO-008',
    occurredAt: '2024-12-12 14:15:28',
    ...overviewMachineOptions[0],
    reason: 'OCR 识别异常',
    description: '识别文字置信度不足',
    handlingStatus: '已处理',
  },
  {
    eventId: 'DEMO-007',
    occurredAt: '2024-12-05 08:32:50',
    ...overviewMachineOptions[3],
    reason: '其他异常',
    description: '周期未获得有效采集帧',
    handlingStatus: '已处理',
  },
]

/**
 * 按固定权重分配整数数量并保留总数。
 * Args:
 *   total: 待分配的演示数量。
 *   weights: 各时间点或分类的固定权重。
 * Returns:
 *   [8, 4, 3, 2, 1] // 各位置的整数数量，合计等于 total
 */
export function distributeOverviewCounts(total: number, weights: number[]): number[] {
  // 计算各位置的整数部分与小数余量。
  const weightTotal = weights.reduce((sum, weight) => sum + weight, 0)
  const exactCounts = weights.map((weight) => (total * weight) / weightTotal)
  const counts = exactCounts.map(Math.floor)
  const remainingCount = total - counts.reduce((sum, count) => sum + count, 0)

  // 按小数余量从大到小补齐未分配数量。
  const positions = exactCounts.map((count, position) => ({
    position,
    remainder: count - counts[position],
  }))
  positions.sort((left, right) => right.remainder - left.remainder)
  for (const { position } of positions.slice(0, remainingCount)) counts[position] += 1
  return counts
}

/**
 * 按时间范围和机器组织完整的演示总览。
 * Args:
 *   range: today、week 或 month。
 *   machineId: 演示机器编号，all 表示全部机器。
 * Returns:
 *   {
 *     label: '今天', // 范围名称
 *     startDate: '2024-12-25', // 范围开始日期
 *     endDate: '2024-12-25', // 固定演示截止日期
 *     comparisonLabel: '较昨日', // 对比范围名称
 *     summary: { // 当前范围总数
 *       cycleCount: 1284, // 周期数量
 *       noReviewCount: 1236, // 无需复核数量
 *       reviewedCount: 16, // 已复核数量
 *       pendingReviewCount: 32, // 待复核数量
 *       abnormalEventCount: 18, // 异常事件数量
 *     },
 *     previous: { // 对比范围总数
 *       cycleCount: 1146, // 周期数量
 *       noReviewCount: 1090, // 无需复核数量
 *       reviewedCount: 19, // 已复核数量
 *       pendingReviewCount: 37, // 待复核数量
 *       abnormalEventCount: 25, // 异常事件数量
 *     },
 *     machines: [{ // 筛选后的机器，数组展示一项
 *       machineId: 'machine-1', // 演示机器编号
 *       machineName: '1号皮带机', // 机器名称
 *       cycleCount: 320, // 周期数量
 *       noReviewCount: 308, // 无需复核数量
 *       reviewedCount: 4, // 已复核数量
 *       pendingReviewCount: 8, // 待复核数量
 *       abnormalEventCount: 4, // 异常事件数量
 *       previous: { // 对比范围数量
 *         cycleCount: 290, // 周期数量
 *         noReviewCount: 276, // 无需复核数量
 *         reviewedCount: 5, // 已复核数量
 *         pendingReviewCount: 9, // 待复核数量
 *         abnormalEventCount: 6, // 异常事件数量
 *       },
 *     }],
 *     trend: [{ // 各时间点的数量
 *       label: '00:00', // 时间点名称
 *       cycleCount: 6, // 周期数量
 *       pendingReviewCount: 0, // 待复核数量
 *       abnormalEventCount: 0, // 异常事件数量
 *     }],
 *     reasons: [{ // 按数量降序排列的原因
 *       label: 'OCR 识别异常', // 原因名称
 *       count: 8, // 异常数量
 *       color: '#ef5357', // 图表颜色
 *     }],
 *     events: [{ // 筛选后的异常样例，数组展示一项
 *       eventId: 'DEMO-018', // 演示异常编号
 *       occurredAt: '2024-12-25 14:32:18', // 发生时间
 *       machineId: 'machine-3', // 演示机器编号
 *       machineName: '3号皮带机', // 机器名称
 *       reason: 'OCR 识别异常', // 原因分类
 *       description: '号码识别失败，图像模糊', // 异常描述
 *       handlingStatus: '待处理', // 样例处理状态
 *     }],
 *   }
 */
export function buildOverviewDashboard(range: OverviewRange, machineId: string): OverviewDashboard {
  // 筛选固定范围内的演示机器。
  const fixture = overviewFixtures[range]
  const machines = fixture.machines.filter(
    (machine) => machineId === 'all' || machine.machineId === machineId,
  )
  // 初始化两个范围的汇总数量。
  const summary: OverviewCounts = {
    cycleCount: 0,
    noReviewCount: 0,
    reviewedCount: 0,
    pendingReviewCount: 0,
    abnormalEventCount: 0,
  }
  const previous: OverviewCounts = { ...summary }

  // 汇总当前范围及对比范围的机器数量。
  for (const machine of machines) {
    for (const field of Object.keys(summary) as (keyof OverviewCounts)[]) {
      summary[field] += machine[field]
      previous[field] += machine.previous[field]
    }
  }

  // 将同一组汇总数量分配到趋势与异常分类。
  const cycleCounts = distributeOverviewCounts(summary.cycleCount, fixture.cycleWeights)
  const pendingCounts = distributeOverviewCounts(summary.pendingReviewCount, fixture.cycleWeights)
  const eventCounts = distributeOverviewCounts(summary.abnormalEventCount, fixture.eventWeights)
  const reasonCounts = distributeOverviewCounts(summary.abnormalEventCount, fixture.reasonWeights)

  // 整理各时间点的趋势数量。
  const trend = fixture.trendLabels.map((label, position) => ({
    label,
    cycleCount: cycleCounts[position],
    pendingReviewCount: pendingCounts[position],
    abnormalEventCount: eventCounts[position],
  }))
  // 按数量降序整理异常原因。
  const reasons = abnormalReasons
    .map((reason, position) => ({ ...reason, count: reasonCounts[position] }))
    .sort((left, right) => right.count - left.count)
  // 筛选当前范围内的异常样例。
  const events = overviewEvents.filter(
    (event) =>
      event.occurredAt.slice(0, 10) >= fixture.startDate &&
      (machineId === 'all' || event.machineId === machineId),
  )
  // 输出总览页面所需的演示数据。
  return {
    label: fixture.label,
    startDate: fixture.startDate,
    endDate: overviewDemoDate,
    comparisonLabel: fixture.comparisonLabel,
    summary,
    previous,
    machines,
    trend,
    reasons,
    events,
  }
}
