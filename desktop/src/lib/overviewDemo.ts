export type OverviewPeriod = 'today' | 'week' | 'month'

export interface OverviewSample {
  recordedAt: Date
  machineId: number
  cycleCount: number
  passedBeltCount: number
  failedBeltCount: number
  unjudgedBeltCount: number
}

export interface OverviewMachine {
  machineId: number
  name: string
  color: string
  cycleCount: number
  passedBeltCount: number
  failedBeltCount: number
  unjudgedBeltCount: number
}

export interface OverviewSummary {
  startDate: Date
  endDate: Date
  cycleCount: number
  passedBeltCount: number
  failedBeltCount: number
  unjudgedBeltCount: number
  judgedBeltCount: number
  passRate: number | null
  trend: { label: string; cycleCount: number | null }[]
  machines: OverviewMachine[]
}

// 固定六台演示机器的名称和图表颜色。
const demoMachines = [
  { machineId: 1, name: '1号机', color: '#3283f5' },
  { machineId: 2, name: '2号机', color: '#38b9db' },
  { machineId: 3, name: '3号机', color: '#35b889' },
  { machineId: 4, name: '4号机', color: '#f8b544' },
  { machineId: 5, name: '5号机', color: '#ff8b58' },
  { machineId: 6, name: '6号机', color: '#9475ee' },
]

/**
 * 生成当前周和当前月共用的逐小时演示记录。
 * Args:
 *   referenceTime: 本次演示的本地时间快照。
 * Returns:
 *   [
 *     {
 *       recordedAt: new Date('2026-10-08T08:00:00'), // 模拟记录所属小时
 *       machineId: 1, // 演示机器编号
 *       cycleCount: 8, // 已入库检测轮数
 *       passedBeltCount: 13, // 频率合格皮带条数
 *       failedBeltCount: 2, // 频率不合格皮带条数
 *       unjudgedBeltCount: 1, // 未取得频率判定的皮带条数
 *     },
 *   ]
 */
export function createOverviewDemoSamples(referenceTime: Date): OverviewSample[] {
  // 从月初和本周一中较早的日期开始生成记录。
  const monthStart = new Date(referenceTime.getFullYear(), referenceTime.getMonth(), 1)
  const weekStart = new Date(referenceTime)
  weekStart.setHours(0, 0, 0, 0)
  weekStart.setDate(weekStart.getDate() - ((weekStart.getDay() + 6) % 7))
  const sampleTime = new Date(Math.min(monthStart.getTime(), weekStart.getTime()))
  const samples: OverviewSample[] = []

  // 按小时设置白天较高、夜间较低的演示工作量。
  const hourlyWeights = [
    0.2, 0.15, 0.12, 0.1, 0.15, 0.22, 0.38, 0.65, 1.05, 1.2, 1.05, 1.4, 1.55, 1.6, 1.9, 1.65, 1.35,
    1.1, 0.95, 0.8, 0.75, 0.8, 0.65, 0.35,
  ]
  while (sampleTime < referenceTime) {
    const elapsedHour = Math.min(1, (referenceTime.getTime() - sampleTime.getTime()) / 3_600_000)
    for (const machine of demoMachines) {
      // 计算每台机器在当前小时完成的轮数和皮带条数。
      const variation = 0.88 + ((sampleTime.getDate() * 7 + machine.machineId * 3) % 9) * 0.04
      const workload = (7.8 - machine.machineId * 0.65) * hourlyWeights[sampleTime.getHours()]
      const cycleCount = Math.floor(workload * variation * elapsedHour)
      const beltCount = cycleCount * 2

      // 将模拟皮带分为合格、不合格和未判定三类。
      const unjudgedBeltCount = Math.floor(beltCount * 0.08)
      const judgedBeltCount = beltCount - unjudgedBeltCount
      const failureRatio = 0.12 + ((sampleTime.getDate() + machine.machineId) % 5) * 0.025
      const failedBeltCount = Math.round(judgedBeltCount * failureRatio)
      samples.push({
        recordedAt: new Date(sampleTime),
        machineId: machine.machineId,
        cycleCount,
        passedBeltCount: judgedBeltCount - failedBeltCount,
        failedBeltCount,
        unjudgedBeltCount,
      })
    }
    sampleTime.setHours(sampleTime.getHours() + 1)
  }
  return samples
}

/**
 * 汇总指定时间范围的演示指标、趋势和机器工作量。
 * Args:
 *   samples: 共用的逐小时演示记录。
 *   period: today 按小时统计，week 和 month 按天统计。
 *   referenceTime: 本次演示的本地时间快照。
 * Returns:
 *   {
 *     startDate: new Date('2026-10-08T00:00:00'), // 所选范围起点
 *     endDate: new Date('2026-10-08T18:00:00'), // 统计截至时间
 *     cycleCount: 8, // 已入库检测轮数
 *     passedBeltCount: 13, // 频率合格皮带条数
 *     failedBeltCount: 2, // 频率不合格皮带条数
 *     unjudgedBeltCount: 1, // 未取得频率判定的皮带条数
 *     judgedBeltCount: 15, // 已取得频率判定的皮带条数
 *     passRate: 86.66666666666667, // 合格率百分数，无判定结果时为 null
 *     trend: [
 *       {
 *         label: '08:00', // 小时或日期标签
 *         cycleCount: 8, // 该时段轮数，未来时段为 null
 *       },
 *     ],
 *     machines: [
 *       {
 *         machineId: 1, // 演示机器编号
 *         name: '1号机', // 演示机器名称
 *         color: '#3283f5', // 机器图表颜色
 *         cycleCount: 8, // 机器检测轮数
 *         passedBeltCount: 13, // 机器合格皮带条数
 *         failedBeltCount: 2, // 机器不合格皮带条数
 *         unjudgedBeltCount: 1, // 机器未判定皮带条数
 *       },
 *     ],
 *   }
 */
export function summarizeOverviewDemo(
  samples: OverviewSample[],
  period: OverviewPeriod,
  referenceTime: Date,
): OverviewSummary {
  // 设置今日、本周一或本月初的统计起点。
  const startDate = new Date(referenceTime)
  startDate.setHours(0, 0, 0, 0)
  if (period === 'week') startDate.setDate(startDate.getDate() - ((startDate.getDay() + 6) % 7))
  if (period === 'month') startDate.setDate(1)

  // 生成完整时间轴，未来时段保留空值。
  const bucketCount =
    period === 'today'
      ? 24
      : period === 'week'
        ? 7
        : new Date(startDate.getFullYear(), startDate.getMonth() + 1, 0).getDate()
  const trend = Array.from({ length: bucketCount }, (unusedValue, bucketIndex) => {
    const bucketDate = new Date(startDate)
    if (period === 'today') bucketDate.setHours(bucketIndex)
    else bucketDate.setDate(startDate.getDate() + bucketIndex)
    return {
      label:
        period === 'today'
          ? `${String(bucketIndex).padStart(2, '0')}:00`
          : `${bucketDate.getMonth() + 1}/${bucketDate.getDate()}`,
      cycleCount: bucketDate > referenceTime ? null : 0,
    }
  })

  // 从同一份记录累计各机器工作量、频率结果和时间段轮数。
  const machines = demoMachines.map((machine) => ({
    ...machine,
    cycleCount: 0,
    passedBeltCount: 0,
    failedBeltCount: 0,
    unjudgedBeltCount: 0,
  }))
  for (const sample of samples) {
    if (sample.recordedAt < startDate || sample.recordedAt > referenceTime) continue
    const machine = machines.find((candidate) => candidate.machineId === sample.machineId)!
    machine.cycleCount += sample.cycleCount
    machine.passedBeltCount += sample.passedBeltCount
    machine.failedBeltCount += sample.failedBeltCount
    machine.unjudgedBeltCount += sample.unjudgedBeltCount

    // 将记录放入对应小时或自然日。
    const bucketIndex =
      period === 'today'
        ? sample.recordedAt.getHours()
        : Math.round(
            (new Date(
              sample.recordedAt.getFullYear(),
              sample.recordedAt.getMonth(),
              sample.recordedAt.getDate(),
            ).getTime() -
              startDate.getTime()) /
              86_400_000,
          )
    trend[bucketIndex].cycleCount! += sample.cycleCount
  }

  // 合并机器统计，并仅用已判定皮带计算合格率。
  const cycleCount = machines.reduce((total, machine) => total + machine.cycleCount, 0)
  const passedBeltCount = machines.reduce((total, machine) => total + machine.passedBeltCount, 0)
  const failedBeltCount = machines.reduce((total, machine) => total + machine.failedBeltCount, 0)
  const unjudgedBeltCount = machines.reduce(
    (total, machine) => total + machine.unjudgedBeltCount,
    0,
  )
  const judgedBeltCount = passedBeltCount + failedBeltCount
  return {
    startDate,
    endDate: new Date(referenceTime),
    cycleCount,
    passedBeltCount,
    failedBeltCount,
    unjudgedBeltCount,
    judgedBeltCount,
    passRate: judgedBeltCount === 0 ? null : (passedBeltCount / judgedBeltCount) * 100,
    trend,
    machines,
  }
}
