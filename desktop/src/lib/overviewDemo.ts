import type { Machine, RuntimeMachine } from './types'

export type OverviewPeriod = 'today' | 'week' | 'month'
export type OverviewScope = number | null
export type OverviewSlotState = 'running' | 'disconnected' | 'disabled' | 'unconfigured'

export interface OverviewBeltBatch {
  longText: string
  serial: string
  brand: string
  code2: string
}

export interface OverviewMachineConfig {
  slotIndex: number
  machineId: number
  name: string
  color: string
  posX: number
  posZ: number
  rotY: number
  baseHz: number
  beltSpeed: number
  phaseOffset: number
  enabled: boolean
}

export interface OverviewSlotMachine {
  slotIndex: number
  slotCode: string
  machineId: number | null
  name: string
  cameraSerial: string
  frequencyMeterSerial: string
  configured: boolean
  enabled: boolean
  slotState: OverviewSlotState
  color: string
  posX: number
  posZ: number
  rotY: number
  baseHz: number
  beltSpeed: number
  phaseOffset: number
}

export interface OverviewFrequencyBin {
  index: number
  lowHz: number
  highHz: number
  midHz: number
  label: string
  isPass: boolean
  side: 'low' | 'pass' | 'high'
}

export interface OverviewSample {
  recordedAt: Date
  machineId: number
  cycleCount: number
  passedBeltCount: number
  failedBeltCount: number
  unjudgedBeltCount: number
}

export interface OverviewMachineSummary extends OverviewSlotMachine {
  cycleCount: number
  passedBeltCount: number
  failedBeltCount: number
  unjudgedBeltCount: number
  judgedBeltCount: number
  passRate: number | null
}

export interface OverviewTrendBucket {
  label: string
  cycleCount: number | null
  passedCount: number | null
  failedCount: number | null
}

export interface OverviewFrequencyDistribution {
  counts: number[]
  lowCount: number
  highCount: number
  meanHz: number | null
}

export interface OverviewLiveDelta {
  cycle: number
  pass: number
  fail: number
  extraBins: number[]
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
  trend: OverviewTrendBucket[]
  latestBucketIndex: number
  machines: OverviewMachineSummary[]
  frequencyDistribution: OverviewFrequencyDistribution
}

// 固定 3 个物理工位的 3D 舞台坐标与演示默认参数。
export const OVERVIEW_DEMO_MACHINES: readonly OverviewMachineConfig[] = [
  {
    slotIndex: 1,
    machineId: 1,
    name: '1号机',
    color: '#376dca',
    posX: -3.76,
    posZ: 0.0,
    rotY: 0.0,
    baseHz: 66.6,
    beltSpeed: 1.08,
    phaseOffset: 3.2,
    enabled: true,
  },
  {
    slotIndex: 2,
    machineId: 2,
    name: '2号机',
    color: '#298266',
    posX: 0.0,
    posZ: 0.0,
    rotY: 0.0,
    baseHz: 67.4,
    beltSpeed: 1.03,
    phaseOffset: 0.35,
    enabled: true,
  },
  {
    slotIndex: 3,
    machineId: 3,
    name: '3号机',
    color: '#ae7927',
    posX: 3.76,
    posZ: 0.0,
    rotY: 0.0,
    baseHz: 62.2,
    beltSpeed: 0.96,
    phaseOffset: 5.9,
    enabled: true,
  },
]

// 默认三工位演示配置（在尚未加载机器表时作为初始结构）。
export const OVERVIEW_DEFAULT_SLOTS: readonly OverviewSlotMachine[] = OVERVIEW_DEMO_MACHINES.map(
  (item) => ({
    slotIndex: item.slotIndex,
    slotCode: String(item.slotIndex).padStart(2, '0'),
    machineId: item.machineId,
    name: item.name,
    cameraSerial: '',
    frequencyMeterSerial: '',
    configured: true,
    enabled: item.enabled,
    slotState: item.enabled ? 'running' : 'disabled',
    color: item.color,
    posX: item.posX,
    posZ: item.posZ,
    rotY: item.rotY,
    baseHz: item.baseHz,
    beltSpeed: item.beltSpeed,
    phaseOffset: item.phaseOffset,
  }),
)

// 3D 皮带表面轮换喷码批次列表。
export const OVERVIEW_BELT_CODE_BATCHES: readonly OverviewBeltBatch[] = [
  { longText: '5EPJ1152', serial: '2378244', brand: 'VEGA X', code2: '04' },
  { longText: '6PK1840', serial: '2409188', brand: 'VEGA X', code2: '12' },
  { longText: '4PJ915', serial: '2385610', brand: 'VEGA X', code2: '07' },
  { longText: '8EPJ1320', serial: '2411502', brand: 'VEGA X', code2: '19' },
  { longText: '5PJ1092', serial: '2390421', brand: 'VEGA X', code2: '08' },
  { longText: '7PK1655', serial: '2403877', brand: 'VEGA X', code2: '15' },
]

// 频率分布 12 分桶定义：58~76 Hz，每 1.5 Hz 一档，64~70 Hz 为达标区间。
export const OVERVIEW_FREQ_MIN_HZ = 58
export const OVERVIEW_FREQ_STEP_HZ = 1.5
export const OVERVIEW_FREQ_BINS: readonly OverviewFrequencyBin[] = Array.from(
  { length: 12 },
  (_, binIndex) => {
    const lowHz = OVERVIEW_FREQ_MIN_HZ + binIndex * OVERVIEW_FREQ_STEP_HZ
    const highHz = lowHz + OVERVIEW_FREQ_STEP_HZ
    const isPass = lowHz >= 64 && highHz <= 70
    const side: 'low' | 'pass' | 'high' = lowHz < 64 ? 'low' : highHz > 70 ? 'high' : 'pass'
    return {
      index: binIndex,
      lowHz,
      highHz,
      midHz: (lowHz + highHz) * 0.5,
      label: `${lowHz.toFixed(1)}–${highHz.toFixed(1)} Hz`,
      isPass,
      side,
    }
  },
)

/**
 * 将数据库 machine 表记录与实时快照中的相机连接态映射到固定 3 个物理工位，不足 3 台时补足为未配置工位。
 * Args:
 *   machines: 来自 GET /api/v1/machines 的未删除机器配置列表。
 *   runtimeMachines: 来自全局运行快照的机器实时状态列表，用于判断启用机器的相机是否已连接。
 * Returns:
 *   长度恒为 3 的工位配置数组，按机器 id 升序填入前 3 个工位。
 */
export function buildOverviewMachineSlots(
  machines: readonly Machine[],
  runtimeMachines: readonly RuntimeMachine[] = [],
): OverviewSlotMachine[] {
  const orderedMachines = [...machines].sort((left, right) => left.id - right.id).slice(0, 3)
  const runtimeById = new Map(runtimeMachines.map((item) => [String(item.id), item]))

  return OVERVIEW_DEMO_MACHINES.map((template, idx) => {
    const record = orderedMachines[idx]
    if (!record) {
      return {
        slotIndex: template.slotIndex,
        slotCode: String(template.slotIndex).padStart(2, '0'),
        machineId: null,
        name: '未配置工位',
        cameraSerial: '',
        frequencyMeterSerial: '',
        configured: false,
        enabled: false,
        slotState: 'unconfigured',
        color: template.color,
        posX: template.posX,
        posZ: template.posZ,
        rotY: template.rotY,
        baseHz: template.baseHz,
        beltSpeed: template.beltSpeed,
        phaseOffset: template.phaseOffset,
      }
    }

    // 停用优先于连接态；启用机台仅在实时快照在线、相机已连接且无故障时标记为运行中。
    const isEnabled = Boolean(record.enabled)
    const runtimeMachine = runtimeById.get(String(record.id))
    const isConnected =
      runtimeMachine !== undefined &&
      runtimeMachine.status === 'online' &&
      runtimeMachine.camera_state === '相机已连接' &&
      !runtimeMachine.failure_reason
    const slotState: OverviewSlotState = !isEnabled
      ? 'disabled'
      : isConnected
        ? 'running'
        : 'disconnected'

    return {
      slotIndex: template.slotIndex,
      slotCode: String(template.slotIndex).padStart(2, '0'),
      machineId: record.id,
      name: record.machine_name.trim() || `${template.slotIndex}号机`,
      cameraSerial: record.camera_serial,
      frequencyMeterSerial: record.frequency_meter_serial,
      configured: true,
      enabled: isEnabled,
      slotState,
      color: template.color,
      posX: template.posX,
      posZ: template.posZ,
      rotY: template.rotY,
      baseHz: template.baseHz,
      beltSpeed: template.beltSpeed,
      phaseOffset: template.phaseOffset,
    }
  })
}

/**
 * 将频率读数映射到 12 档频率分布桶索引。
 * Args:
 *   frequencyHz: 检测得到的频率值（Hz）。
 * Returns:
 *   0~11 之间的有效桶索引。
 */
export function hzToFrequencyBinIndex(frequencyHz: number): number {
  return Math.max(
    0,
    Math.min(11, Math.floor((frequencyHz - OVERVIEW_FREQ_MIN_HZ) / OVERVIEW_FREQ_STEP_HZ)),
  )
}

/**
 * 创建三工位实时增量统计初始容器（按 slotIndex 1..3 索引）。
 * Args: 无。
 * Returns:
 *   按工位号索引的实时检测增量字典。
 */
export function createEmptyOverviewLiveDelta(): Record<number, OverviewLiveDelta> {
  const deltaMap: Record<number, OverviewLiveDelta> = {}
  for (const machine of OVERVIEW_DEMO_MACHINES) {
    deltaMap[machine.slotIndex] = {
      cycle: 0,
      pass: 0,
      fail: 0,
      extraBins: new Array(12).fill(0),
    }
  }
  return deltaMap
}

/**
 * 生成当前周和当前月共用的三工位逐小时演示记录。
 * Args:
 *   referenceTime: 本次演示的本地时间快照。
 * Returns:
 *   按小时与工位展开的稳定演示样本列表。
 */
export function createOverviewDemoSamples(referenceTime: Date): OverviewSample[] {
  // 从月初和本周一中较早的日期开始生成记录。
  const monthStart = new Date(referenceTime.getFullYear(), referenceTime.getMonth(), 1)
  const weekStart = new Date(referenceTime)
  weekStart.setHours(0, 0, 0, 0)
  weekStart.setDate(weekStart.getDate() - ((weekStart.getDay() + 6) % 7))
  const sampleTime = new Date(Math.min(monthStart.getTime(), weekStart.getTime()))
  const samples: OverviewSample[] = []

  // 按小时设置白天较高、夜间较低的演示工作量权重。
  const hourlyWeights = [
    0.22, 0.16, 0.14, 0.12, 0.18, 0.28, 0.45, 0.72, 1.12, 1.32, 1.18, 1.48, 1.62, 1.7, 1.95, 1.72,
    1.44, 1.18, 1.02, 0.86, 0.78, 0.82, 0.65, 0.36,
  ]

  while (sampleTime < referenceTime) {
    const elapsedHour = Math.min(1, (referenceTime.getTime() - sampleTime.getTime()) / 3_600_000)
    for (const machine of OVERVIEW_DEMO_MACHINES) {
      // 按工位节奏和时段权重生成当前小时检测总数。
      const variation = 0.88 + ((sampleTime.getDate() * 7 + machine.slotIndex * 5) % 9) * 0.04
      const workload = (11.8 - machine.slotIndex * 1.1) * hourlyWeights[sampleTime.getHours()]
      const cycleCount = Math.floor(workload * variation * elapsedHour)

      // 将单小时皮带数拆分为合格、不合格与未判定三类。
      const unjudgedBeltCount = Math.floor(cycleCount * 0.05)
      const judgedBeltCount = cycleCount - unjudgedBeltCount
      const machineBias = machine.slotIndex === 3 ? 0.088 : machine.slotIndex === 2 ? 0.015 : 0
      const failureRatio =
        0.08 + ((sampleTime.getDate() + machine.slotIndex * 2) % 4) * 0.018 + machineBias
      const failedBeltCount = Math.round(judgedBeltCount * failureRatio)

      samples.push({
        recordedAt: new Date(sampleTime),
        machineId: machine.slotIndex,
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

// 将已配置工位的合格与不合格数量映射到 12 档钟形频率分布与偏低/偏高异常桶。
function computeFrequencyDistribution(
  machines: OverviewMachineSummary[],
  selectedSlotIndex: OverviewScope,
  liveDelta?: Record<number, OverviewLiveDelta>,
): OverviewFrequencyDistribution {
  const counts = new Array(12).fill(0)
  const passWeights = [0.16, 0.34, 0.33, 0.17]
  const lowWeightsBySlot: Record<number, number[]> = {
    1: [0.08, 0.18, 0.34, 0.4],
    2: [0.06, 0.16, 0.36, 0.42],
    3: [0.1, 0.24, 0.4, 0.26],
  }
  const highWeights = [0.46, 0.3, 0.16, 0.08]

  for (const machine of machines) {
    if (!machine.configured) continue
    if (selectedSlotIndex !== null && machine.slotIndex !== selectedSlotIndex) continue

    const lowRatio = machine.slotIndex === 3 ? 0.78 : machine.slotIndex === 2 ? 0.56 : 0.64
    const lowFail = Math.round(machine.failedBeltCount * lowRatio)
    const highFail = Math.max(0, machine.failedBeltCount - lowFail)
    const lowWeights = lowWeightsBySlot[machine.slotIndex] ?? lowWeightsBySlot[1]

    for (let offset = 0; offset < 4; offset++) {
      counts[4 + offset] += Math.round(machine.passedBeltCount * passWeights[offset])
      counts[offset] += Math.round(lowFail * lowWeights[offset])
      counts[8 + offset] += Math.round(highFail * highWeights[offset])
    }

    const extraBins = liveDelta?.[machine.slotIndex]?.extraBins
    if (extraBins) {
      for (let binIndex = 0; binIndex < 12; binIndex++) {
        counts[binIndex] += extraBins[binIndex] ?? 0
      }
    }
  }

  // 统计偏低、偏高总数与加权均值频率。
  let lowCount = 0
  let highCount = 0
  let weightedSum = 0
  let totalCount = 0
  for (let binIndex = 0; binIndex < 12; binIndex++) {
    const binCount = counts[binIndex]
    if (binIndex < 4) lowCount += binCount
    else if (binIndex >= 8) highCount += binCount
    weightedSum += binCount * OVERVIEW_FREQ_BINS[binIndex].midHz
    totalCount += binCount
  }

  return {
    counts,
    lowCount,
    highCount,
    meanHz: totalCount > 0 ? weightedSum / totalCount : null,
  }
}

/**
 * 汇总指定时间范围、工位范围与真实机器表配置下的演示指标、趋势和频率分布。
 * 未配置空工位固定保留在 machines 列表中，但不计入任何产线检测总数、趋势与频谱。
 * Args:
 *   samples: 共用的逐小时演示记录。
 *   period: today 按小时统计，week 和 month 按自然日统计。
 *   referenceTime: 本次演示的本地时间快照。
 *   selectedSlotIndex: 选中的工位号（1..3），null 表示汇总所有已配置工位。
 *   liveDelta: 可选的运行期实时检测增量字典（按 slotIndex 索引）。
 *   slots: 可选的 3 工位真实机器映射，默认使用内置 3 工位演示配置。
 * Returns:
 *   包含总览指标、趋势桶、三工位指标和 12 档频率分布的完整汇总对象。
 */
export function summarizeOverviewDemo(
  samples: OverviewSample[],
  period: OverviewPeriod,
  referenceTime: Date,
  selectedSlotIndex: OverviewScope = null,
  liveDelta?: Record<number, OverviewLiveDelta>,
  slots: readonly OverviewSlotMachine[] = OVERVIEW_DEFAULT_SLOTS,
): OverviewSummary {
  // 计算今日、本周一或本月初的统计起点。
  const startDate = new Date(referenceTime)
  startDate.setHours(0, 0, 0, 0)
  if (period === 'week') startDate.setDate(startDate.getDate() - ((startDate.getDay() + 6) % 7))
  if (period === 'month') startDate.setDate(1)

  // 构建完整时间轴，未来时段保持 null。
  const bucketCount =
    period === 'today'
      ? 24
      : period === 'week'
        ? 7
        : new Date(startDate.getFullYear(), startDate.getMonth() + 1, 0).getDate()

  const trend: OverviewTrendBucket[] = Array.from({ length: bucketCount }, (_, bucketIndex) => {
    const bucketDate = new Date(startDate)
    if (period === 'today') bucketDate.setHours(bucketIndex)
    else bucketDate.setDate(startDate.getDate() + bucketIndex)
    const isFuture = bucketDate > referenceTime
    return {
      label:
        period === 'today'
          ? `${String(bucketIndex).padStart(2, '0')}:00`
          : `${bucketDate.getMonth() + 1}/${bucketDate.getDate()}`,
      cycleCount: isFuture ? null : 0,
      passedCount: isFuture ? null : 0,
      failedCount: isFuture ? null : 0,
    }
  })

  // 初始化固定三个物理工位的汇总桶。
  const machines: OverviewMachineSummary[] = slots.map((slot) => ({
    ...slot,
    cycleCount: 0,
    passedBeltCount: 0,
    failedBeltCount: 0,
    unjudgedBeltCount: 0,
    judgedBeltCount: 0,
    passRate: null,
  }))

  let latestBucketIndex = 0
  for (const sample of samples) {
    if (sample.recordedAt < startDate || sample.recordedAt > referenceTime) continue
    const machine = machines.find((candidate) => candidate.slotIndex === sample.machineId)
    if (!machine || !machine.configured) continue

    machine.cycleCount += sample.cycleCount
    machine.passedBeltCount += sample.passedBeltCount
    machine.failedBeltCount += sample.failedBeltCount
    machine.unjudgedBeltCount += sample.unjudgedBeltCount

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
    if (bucketIndex > latestBucketIndex) latestBucketIndex = bucketIndex

    if (selectedSlotIndex !== null && machine.slotIndex !== selectedSlotIndex) continue
    const bucket = trend[bucketIndex]
    if (bucket && bucket.cycleCount !== null) {
      bucket.cycleCount += sample.cycleCount
      bucket.passedCount = (bucket.passedCount ?? 0) + sample.passedBeltCount
      bucket.failedCount = (bucket.failedCount ?? 0) + sample.failedBeltCount
    }
  }

  // 叠加实时演示增量到已配置工位及当前最新时段。
  for (const machine of machines) {
    if (machine.configured) {
      const delta = liveDelta?.[machine.slotIndex]
      if (delta) {
        machine.cycleCount += delta.cycle
        machine.passedBeltCount += delta.pass
        machine.failedBeltCount += delta.fail
        if (selectedSlotIndex === null || selectedSlotIndex === machine.slotIndex) {
          const latestBucket = trend[latestBucketIndex]
          if (latestBucket && latestBucket.cycleCount !== null) {
            latestBucket.cycleCount += delta.cycle
            latestBucket.passedCount = (latestBucket.passedCount ?? 0) + delta.pass
            latestBucket.failedCount = (latestBucket.failedCount ?? 0) + delta.fail
          }
        }
      }
    }
    machine.judgedBeltCount = machine.passedBeltCount + machine.failedBeltCount
    machine.passRate =
      machine.judgedBeltCount === 0
        ? null
        : (machine.passedBeltCount / machine.judgedBeltCount) * 100
  }

  // 仅对已配置工位按筛选范围汇总总指标与频率分布。
  const scopedMachines =
    selectedSlotIndex === null
      ? machines.filter((machine) => machine.configured)
      : machines.filter((machine) => machine.configured && machine.slotIndex === selectedSlotIndex)
  const cycleCount = scopedMachines.reduce((total, machine) => total + machine.cycleCount, 0)
  const passedBeltCount = scopedMachines.reduce(
    (total, machine) => total + machine.passedBeltCount,
    0,
  )
  const failedBeltCount = scopedMachines.reduce(
    (total, machine) => total + machine.failedBeltCount,
    0,
  )
  const unjudgedBeltCount = scopedMachines.reduce(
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
    latestBucketIndex,
    machines,
    frequencyDistribution: computeFrequencyDistribution(machines, selectedSlotIndex, liveDelta),
  }
}

/**
 * 格式化当前统计周期的自然日期展示文案。
 * Args:
 *   startDate: 周期起始日期。
 *   endDate: 周期截至日期。
 *   period: 统计周期类型。
 * Returns:
 *   形如 '2026年11月24日' 或 '2026年12月28日 — 2027年1月1日' 的日期文本。
 */
export function formatOverviewDateRange(
  startDate: Date,
  endDate: Date,
  period: OverviewPeriod,
): string {
  const startLabel = `${startDate.getMonth() + 1}月${startDate.getDate()}日`
  const endLabel = `${endDate.getMonth() + 1}月${endDate.getDate()}日`
  if (period === 'today') return `${endDate.getFullYear()}年${endLabel}`
  if (startDate.getFullYear() !== endDate.getFullYear()) {
    return `${startDate.getFullYear()}年${startLabel} — ${endDate.getFullYear()}年${endLabel}`
  }
  return `${endDate.getFullYear()}年 ${startLabel} — ${endLabel}`
}
