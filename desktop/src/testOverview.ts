// 总览接口与 SSE 的测试样本，两期包含不同长度的自然月。
import type { OverviewCounts, OverviewPeriod, OverviewSlot, OverviewSummary } from './lib/overview'
import type { RuntimeCycle, RuntimeMachine, Snapshot } from './lib/types'

export function overviewFixture(period: OverviewPeriod = 'today', empty = false): OverviewSummary {
  const hourly = period === 'today'
  const weekly = period === 'week'
  const currentIndex = hourly ? 2 : weekly ? 6 : 0
  const keys = (previous: boolean) => {
    const start = weekly
      ? previous
        ? '2026-01-19'
        : '2026-01-26'
      : previous
        ? hourly
          ? '2026-01-31'
          : '2026-01-01'
        : '2026-02-01'
    const length = hourly ? 24 : weekly ? 7 : previous ? 31 : 28
    return Array.from({ length }, (_, index) =>
      hourly
        ? start + 'T' + String(index).padStart(2, '0')
        : new Date(Date.parse(start + 'T00:00:00Z') + index * 86400000).toISOString().slice(0, 10),
    )
  }
  const current = keys(false)
  const previous = keys(true)
  const makeCounts = (total: number, prior: number): OverviewCounts => ({
    total,
    previous_total: prior,
    change_percent: prior ? ((total - prior) * 100) / prior : null,
    recent_hour: total,
    recent_ten: total,
    current_counts: current.map((_, index) =>
      index > currentIndex ? null : index === currentIndex ? total : 0,
    ),
    previous_counts: previous.map((_, index) =>
      index === 0 || index === previous.length - 1 ? prior : 0,
    ),
    latest_record: null,
  })
  const slots: OverviewSlot[] = [0, 1, 2].map((index) => ({
    ...makeCounts(empty ? 0 : (index + 1) * 2, empty || index === 0 ? 0 : index * 2),
    machine_id: empty ? null : [5, 17, 31][index],
    machine_name: empty ? null : ['甲线', '乙线', '丙线'][index],
    enabled: !empty && index < 2,
  }))
  if (!empty)
    slots[2].latest_record = {
      machine_id: 31,
      machine_name: '丙线',
      cycle_id: 'latest',
      finish_time: '2026-02-01T02:24:00+08:00',
      final_frequency_hz: 43.25,
      recognized_lines: ['1234567A', '24'],
      reviewed_lines: null,
      reviewed_items: null,
      needs_review: false,
      reviewed_at: null,
    }
  return {
    period,
    as_of: '2026-02-01T02:30:00+08:00',
    current_buckets: current,
    previous_buckets: previous,
    current_index: currentIndex,
    elapsed_days: weekly ? 7 : 1,
    today_pending_review_count: 0,
    slots,
    line: { ...makeCounts(empty ? 0 : 12, empty ? 0 : 6), latest_record: slots[2].latest_record },
  }
}

export function runtimeMachine(
  id: string,
  overrides: Partial<RuntimeMachine> = {},
): RuntimeMachine {
  return {
    id,
    machine_name: id,
    camera_serial: id + 'C',
    frequency_meter_serial: id + 'F',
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

export function runtimeCycle(cycle_id: string, state: string, machine_id = '5'): RuntimeCycle {
  return {
    cycle_id,
    state,
    machine_id,
    onsite_phase_closed: state === 'COMMITTED',
    stages: { image_capture: state === 'RUNNING' ? 'running' : 'success' },
    recognized_lines: [],
    final_frequency_hz: null,
    start_time: null,
    finish_time: null,
    errors: [],
  }
}

export function overviewSnapshot(
  cycles: RuntimeCycle[] = [],
  machines = [runtimeMachine('5')],
): Snapshot {
  return {
    status: 'running',
    running: true,
    failure: '',
    failure_summary: '',
    cleanup_failed: false,
    started_at: null,
    sequence: 1,
    machines,
    cycles,
  }
}
