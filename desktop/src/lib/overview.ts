import { splitOcrSlots, type OcrSlotData } from './ocrSlots'
import { animationState, getCurrentOrLatestCycle } from './runtimeView'
import type { ReviewItem, RuntimeCycle, RuntimeMachine, Snapshot } from './types'

export type OverviewPeriod = 'today' | 'week' | 'month'
export const periodLabels = { today: '今日', week: '本周', month: '本月' } as const
export type OverviewScope = number | null
export type OverviewSlotState = 'running' | 'fault' | 'disconnected' | 'disabled' | 'unconfigured'
export type MachineStageKey =
  'unconfigured' | 'disconnected' | 'fault' | 'standby' | 'idle' | 'scanning' | 'locked'
export type OverviewFrequencyStatus = 'measuring' | 'value' | 'missing' | 'empty'

export const machineStageLabels: Record<MachineStageKey, string> = {
  unconfigured: '未配置',
  disconnected: '未连接',
  fault: '故障',
  standby: '已停用',
  idle: '待机',
  scanning: '采图',
  locked: '已入库',
}

export interface OverviewRecord {
  machine_id: number
  machine_name: string
  cycle_id: string
  finish_time: string
  final_frequency_hz: number | null
  recognized_lines: string[]
  reviewed_lines?: string[] | null
  reviewed_items?: ReviewItem[] | null
  needs_review?: boolean
  reviewed_at?: string | null
  model_reviewed?: boolean
}

export interface OverviewCounts {
  current_counts: (number | null)[]
  previous_counts: number[]
  total: number
  previous_total: number
  change_percent: number | null
  recent_ten: number
  recent_hour: number
  latest_record: OverviewRecord | null
}

export interface OverviewSlot extends OverviewCounts {
  machine_id: number | null
  machine_name: string | null
  enabled: boolean
}

export interface OverviewSummary {
  period: OverviewPeriod
  as_of: string
  current_buckets: string[]
  previous_buckets: string[]
  current_index: number
  elapsed_days: number
  today_pending_review_count?: number
  slots: OverviewSlot[]
  line: OverviewCounts
}

const EMPTY_SLOTS: OcrSlotData = {
  longText: '',
  code3: '',
  code2: '',
  serials: [],
}

// 三个物理工位的图表识别色，机台身份取自后端映射。
const slotColors = ['#64d9ff', '#74e4b7', '#ffab76']

/** 将余下的千分位分配给余数最大的工位，使有产量时显示占比合计 100.0%。 */
export function allocateShares(counts: number[]): (number | null)[] {
  const total = counts.reduce((sum, value) => sum + value, 0)
  if (total === 0) return counts.map(() => null)
  const tenths = counts.map((value) => Math.floor((value * 1000) / total))
  const order = counts
    .map((value, index) => ({ index, remainder: (value * 1000) % total }))
    .sort((left, right) => right.remainder - left.remainder)
  const spare = 1000 - tenths.reduce((sum, value) => sum + value, 0)
  for (const { index } of order.slice(0, spare)) tenths[index]++
  return tenths.map((value) => value / 10)
}

/** 从月库记录或实时周期提取生效文字，人工修订和主动清空均优先。 */
export function slotsFromRecord(
  record: Pick<OverviewRecord, 'recognized_lines' | 'reviewed_lines' | 'reviewed_items'> | null,
): OcrSlotData {
  if (!record) return { ...EMPTY_SLOTS, serials: [] }
  if (record.reviewed_lines !== null && record.reviewed_lines !== undefined) {
    return splitOcrSlots(record.reviewed_lines, record.reviewed_items)
  }
  return splitOcrSlots(record.recognized_lines)
}

function flattenSlotLines(slots: OcrSlotData): string[] {
  const lines: string[] = []
  if (slots.longText) lines.push(slots.longText)
  if (slots.serials.length) lines.push(...slots.serials)
  if (slots.code3) lines.push(slots.code3)
  if (slots.code2) lines.push(slots.code2)
  return lines
}

// 采图或识别进行中时，定位本机上一轮已完成的有效文字用于压暗保留。
function resolvePreviousSlots(
  snapshot: Snapshot | null,
  machineId: string,
  currentCycleId: string,
  latest: OverviewRecord | null,
): OcrSlotData {
  const machineCycles =
    snapshot?.cycles.filter(
      (item) => item.machine_id === machineId && item.cycle_id !== currentCycleId,
    ) ?? []
  const previousCompleted = [...machineCycles]
    .reverse()
    .find(
      (item) =>
        item.state === 'FAILED' ||
        item.stages?.character_recognition === 'failed' ||
        item.state === 'COMMITTED' ||
        item.stages?.character_recognition === 'success',
    )
  if (previousCompleted) {
    if (latest && latest.cycle_id === previousCompleted.cycle_id) {
      return slotsFromRecord(latest)
    }
    if (
      previousCompleted.state === 'FAILED' ||
      previousCompleted.stages?.character_recognition === 'failed'
    ) {
      return { ...EMPTY_SLOTS, serials: [] }
    }
    return splitOcrSlots(previousCompleted.recognized_lines)
  }
  return slotsFromRecord(latest)
}

function hasMachineFault(machine: RuntimeMachine | undefined): boolean {
  if (!machine) return false
  return (
    Boolean(machine.failure_reason) ||
    machine.camera_state === '连接失败' ||
    machine.status === 'fault'
  )
}

function isFrequencyMissingInCycle(cycle: RuntimeCycle): boolean {
  if (cycle.state === 'FAILED') return false
  return (
    cycle.stages?.frequency_collection === 'failed' ||
    cycle.errors.includes('FREQUENCY_NO_VALID_MEASUREMENT') ||
    cycle.state === 'SAVING_RESULT' ||
    cycle.state === 'COMMITTED'
  )
}

/** 用后端工位映射和现场活动周期驱动舞台与底座实时识别展示。Args: 聚合结果、SSE 快照。Returns: 三个工位。 */
export function buildOverviewSlots(summary: OverviewSummary | null, snapshot: Snapshot | null) {
  const shares = allocateShares(summary?.slots.map((slot) => slot.total) ?? [])
  // 首份统计到达前，按主库的数字编号顺序展示快照中的在册机台，含停用机。
  const roster =
    !summary && snapshot
      ? [...snapshot.machines].sort((left, right) => Number(left.id) - Number(right.id)).slice(0, 3)
      : []
  return slotColors.map((color, index) => {
    const slot = summary?.slots[index]
    const provisional = roster[index]
    const machineId = slot?.machine_id ?? (provisional ? Number(provisional.id) : null)
    const machineIdStr = machineId === null ? '' : String(machineId)
    const machine = provisional ?? snapshot?.machines.find((item) => item.id === machineIdStr)
    const enabled = slot?.enabled ?? provisional?.enabled ?? false
    const machineName = slot?.machine_name ?? provisional?.machine_name
    const isFault = enabled && hasMachineFault(machine)
    const connected =
      machine?.status === 'online' &&
      machine.camera_state === '相机已连接' &&
      !machine.failure_reason
    const slotState: OverviewSlotState =
      machineId === null
        ? 'unconfigured'
        : !enabled
          ? 'disabled'
          : isFault
            ? 'fault'
            : connected
              ? 'running'
              : 'disconnected'

    const latest = slot?.latest_record ?? null
    const cycle = machine && enabled ? getCurrentOrLatestCycle(snapshot, machine) : undefined
    const matchedLatest = latest && cycle && latest.cycle_id === cycle.cycle_id ? latest : null

    // 1. 解析底座 4 类 OCR 文字与刷新态（与频率、入库严格解耦）。
    const ocrRunning = Boolean(
      cycle && cycle.state === 'RUNNING' && cycle.stages?.character_recognition !== 'success',
    )
    const ocrFinished = Boolean(
      cycle && (cycle.state === 'COMMITTED' || cycle.stages?.character_recognition === 'success'),
    )
    const cycleFailed =
      cycle?.state === 'FAILED' || cycle?.stages.character_recognition === 'failed'

    let ocrSlots: OcrSlotData
    let ocrDimmed = false
    let ocrFinalizedKey = ''
    if (machineId === null) {
      ocrSlots = { ...EMPTY_SLOTS, serials: [] }
    } else if (matchedLatest) {
      ocrSlots = slotsFromRecord(matchedLatest)
      ocrFinalizedKey = matchedLatest.cycle_id
    } else if (cycleFailed) {
      ocrSlots = { ...EMPTY_SLOTS, serials: [] }
    } else if (ocrFinished && cycle) {
      ocrSlots = splitOcrSlots(cycle.recognized_lines)
      ocrFinalizedKey = cycle.cycle_id
    } else if (ocrRunning && cycle) {
      ocrSlots = resolvePreviousSlots(snapshot, machineIdStr, cycle.cycle_id, latest)
      ocrDimmed = true
    } else {
      ocrSlots = slotsFromRecord(latest)
      ocrFinalizedKey = latest?.cycle_id ?? ''
    }

    // 2. 解析频率状态与读数（覆盖 CLOSE 后短尾窗，频率结算即刻出数）。
    let frequencyStatus: OverviewFrequencyStatus = 'empty'
    let frequencyHz: number | null = null
    if (machineId !== null) {
      if (
        !matchedLatest &&
        cycle &&
        (slotState !== 'disconnected' || cycle.state === 'COMMITTED')
      ) {
        if (cycle.state === 'RUNNING' && cycle.stages?.frequency_collection === 'running') {
          frequencyStatus = 'measuring'
        } else if (cycle.final_frequency_hz !== null) {
          frequencyStatus = 'value'
          frequencyHz = cycle.final_frequency_hz
        } else if (isFrequencyMissingInCycle(cycle)) {
          frequencyStatus = 'missing'
        }
      } else if (latest) {
        if (latest.final_frequency_hz !== null) {
          frequencyStatus = 'value'
          frequencyHz = latest.final_frequency_hz
        } else if (latest.needs_review && !latest.reviewed_at) {
          frequencyStatus = 'missing'
        }
      }
    }

    // 3. 判定单机最新周期是否处于待复核状态（与历史页待复核口径一致，不含模型已预审）。
    const needsReview = Boolean(
      machineId !== null &&
      (matchedLatest
        ? matchedLatest.needs_review && !matchedLatest.reviewed_at && !matchedLatest.model_reviewed
        : !cycle && latest
          ? latest.needs_review && !latest.reviewed_at && !latest.model_reviewed
          : cycle && frequencyStatus === 'missing'),
    )

    const motion = machine && slotState === 'running' ? animationState(snapshot, machine) : null
    // 3D 滚带仅跟随未关闭的现场活动周期，避免现场已停机时后台尾窗继续驱动滚带。
    const scanning = Boolean(motion?.capturing || motion?.frequencyListening)
    const stage: MachineStageKey =
      slotState === 'running'
        ? scanning
          ? 'scanning'
          : 'idle'
        : slotState === 'disabled'
          ? 'standby'
          : slotState
    const slotCode = String(index + 1).padStart(2, '0')
    return {
      color,
      slotCode,
      slotIndex: index + 1,
      machineId,
      slotState,
      name: machineId === null ? '未配置工位' : machineName?.trim() || `${index + 1}号机`,
      enabled,
      configured: machineId !== null,
      extended: !!motion?.extended,
      scanning,
      stage,
      share: shares[index] ?? null,
      counts: slot,
      latest,
      ocrSlots,
      extraSerialCount: Math.max(0, ocrSlots.serials.length - 1),
      ocrDimmed,
      ocrFinalizedKey,
      displayLines: flattenSlotLines(ocrSlots),
      frequencyStatus,
      frequencyHz,
      needsReview,
      failureReason: machine?.failure_reason ?? '',
    }
  })
}

export type OverviewSlotMachine = ReturnType<typeof buildOverviewSlots>[number]
export const slotStateLabels: Record<OverviewSlotState, string> = {
  running: '运行',
  fault: '故障',
  disconnected: '未连接',
  disabled: '已停用',
  unconfigured: '未配置',
}
export const quantityFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 })

export function formatChange(value: number | null) {
  return value === null ? '暂无环比' : `较上期 ${value > 0 ? '+' : ''}${value.toFixed(1)}%`
}

export function formatFrequency(value: number | null | undefined) {
  return value == null ? '—' : `${value} Hz`
}

export function formatSlotFrequency(
  status: OverviewFrequencyStatus,
  value: number | null | undefined,
) {
  if (status === 'measuring') return '测频中'
  if (status === 'missing') return '缺频'
  return formatFrequency(value)
}

export function formatBucket(key: string, period: OverviewPeriod) {
  if (period === 'today') return key.slice(11) + ':00'
  return period === 'week' ? key.slice(5).replace('-', '/') : Number(key.slice(8)) + '日'
}

export function formatOverviewDate(summary: OverviewSummary) {
  const start = summary.current_buckets[0].slice(0, 10)
  const end = summary.as_of.slice(0, 10)
  const monthDay = (key: string) => `${Number(key.slice(5, 7))}月${Number(key.slice(8, 10))}日`
  if (summary.period === 'today') return end.slice(0, 4) + '年' + monthDay(end)
  const endYear = end.slice(0, 4) !== start.slice(0, 4) ? end.slice(0, 4) + '年' : ''
  return `${start.slice(0, 4)}年${monthDay(start)} — ${endYear}${monthDay(end)}`
}

export const tourDurationMs = 8000

/** 巡屏在全线和已配置工位之间轮转，无配置时按三个物理工位依次展示。 */
export function nextTourSlot(
  slots: readonly OverviewSlotMachine[],
  current: OverviewScope,
): OverviewScope {
  const configured = slots.filter((slot) => slot.configured).map((slot) => slot.slotIndex)
  const order: OverviewScope[] = [
    null,
    ...(configured.length ? configured : slots.map((slot) => slot.slotIndex)),
  ]
  const index = order.indexOf(current)
  return order[(index + 1) % order.length]!
}

export interface ChartSeries {
  label: string
  color: string
  values: (number | null)[]
  dashed?: boolean
}

/** 对齐右屏两期的相对时段，较长月份的尾部仍可悬停读取。 */
export function buildComparison(
  summary: OverviewSummary,
  slots: OverviewSlotMachine[],
  focus: OverviewScope,
) {
  const series: ChartSeries[] = []
  const keys = summary.current_buckets.slice()
  if (focus === null) {
    for (const slot of slots.filter((item) => item.configured)) {
      series.push({ label: slot.name, color: slot.color, values: slot.counts!.current_counts })
    }
  } else if (slots[focus - 1].configured) {
    const slot = slots[focus - 1]
    series.push({ label: '本期', color: slot.color, values: slot.counts!.current_counts })
    series.push({
      label: '完整上期',
      color: '#c1cce7',
      values: slot.counts!.previous_counts,
      dashed: true,
    })
    keys.push(...summary.previous_buckets.slice(keys.length))
  }
  return { labels: keys.map((key) => formatBucket(key, summary.period)), series }
}
