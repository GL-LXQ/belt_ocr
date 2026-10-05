import type { RuntimeMachine, Snapshot } from './types'
/** 按后端建立顺序选择当前或最近周期。Args: 快照、机器。Returns: 匹配周期或 undefined。 */
export function getCurrentOrLatestCycle(snapshot: Snapshot | null, machine: RuntimeMachine) {
  const cycles = snapshot?.cycles.filter((runtimeCycle) => runtimeCycle.machine_id === machine.id) ?? []
  return machine.active_cycle_id
    ? cycles.find((runtimeCycle) => runtimeCycle.cycle_id === machine.active_cycle_id)
    : cycles[cycles.length - 1]
}
/** 动画只读取实际活动周期，不使用历史结果驱动现场运动。Args: 快照、机器。Returns: {extended, capturing, frequencyListening} 三个动画开关。 */
export function animationState(snapshot: Snapshot | null, machine: RuntimeMachine) {
  const runtimeCycle = snapshot?.cycles.find(
    (item) => item.machine_id === machine.id && item.cycle_id === machine.active_cycle_id,
  )
  const active = Boolean(
    snapshot?.status === 'running' && machine.active_cycle_id && runtimeCycle && !runtimeCycle.onsite_phase_closed,
  )
  return {
    extended: active,
    capturing: active && runtimeCycle?.stages.image_capture === 'running',
    frequencyListening: active && runtimeCycle?.stages.frequency_collection === 'running',
  }
}
