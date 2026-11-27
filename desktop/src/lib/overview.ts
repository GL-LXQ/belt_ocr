import { animationState } from './runtimeView'
import type { Snapshot } from './types'

export type OverviewPeriod = 'today' | 'week' | 'month'
export type OverviewScope = number | null
export type OverviewSlotState = 'running' | 'disconnected' | 'disabled' | 'unconfigured'
export type MachineStageKey =
  'unconfigured' | 'disconnected' | 'standby' | 'idle' | 'scanning' | 'locked'
export const machineStageLabels: Record<MachineStageKey, string> = {
  unconfigured: '未配置',
  disconnected: '未连接',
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
  slots: OverviewSlot[]
  line: OverviewCounts
}

// 三个物理工位共享舞台坐标和识别色，业务编号只来自后端映射。
const positions = [
  { posX: -3.76, color: '#62b6ff' },
  { posX: 0, color: '#42daa9' },
  { posX: 3.76, color: '#efb15a' },
]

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

/** 用后端工位映射和现场活动周期驱动舞台。Args: 聚合结果、SSE 快照。Returns: 三个工位。 */
export function buildOverviewSlots(summary: OverviewSummary | null, snapshot: Snapshot | null) {
  const shares = allocateShares(summary?.slots.map((slot) => slot.total) ?? [])
  return positions.map((position, index) => {
    const slot = summary?.slots[index]
    const machineId = slot?.machine_id ?? null
    const machine = snapshot?.machines.find((item) => item.id === String(machineId))
    const connected =
      machine?.status === 'online' &&
      machine.camera_state === '相机已连接' &&
      !machine.failure_reason
    const slotState: OverviewSlotState =
      machineId === null
        ? 'unconfigured'
        : !slot?.enabled
          ? 'disabled'
          : connected
            ? 'running'
            : 'disconnected'
    const motion = machine && slotState === 'running' ? animationState(snapshot, machine) : null
    const scanning = !!(motion?.capturing || motion?.frequencyListening)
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
      ...position,
      slotCode,
      slotIndex: index + 1,
      machineId,
      slotState,
      name: machineId === null ? '未配置工位' : slot!.machine_name?.trim() || `${index + 1}号机`,
      enabled: slot?.enabled ?? false,
      configured: machineId !== null,
      extended: !!motion?.extended,
      scanning,
      stage,
      share: shares[index] ?? null,
      counts: slot,
      latest: slot?.latest_record ?? null,
    }
  })
}

export type OverviewSlotMachine = ReturnType<typeof buildOverviewSlots>[number]
export const tourDurationMs = 6500

/** 巡屏依次选中全线和已配置工位。 */
export function nextTourSlot(slots: OverviewSlotMachine[], current: OverviewScope): OverviewScope {
  const order = [null, ...slots.filter((slot) => slot.configured).map((slot) => slot.slotIndex)]
  return order[(order.indexOf(current) + 1) % order.length]
}
export const slotStateLabels: Record<OverviewSlotState, string> = {
  running: '运行',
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
