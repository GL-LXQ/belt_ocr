import { computed, ref, shallowRef, watch, type Ref } from 'vue'
import { api, errorText } from '../lib/api'
import { buildOverviewSlots, type OverviewPeriod, type OverviewSummary } from '../lib/overview'
import type { Snapshot } from '../lib/types'
import { connection, rescanRefreshNeeded, runtime, snapshotSource } from './useRuntime'

function machineConfiguration(snapshot: Snapshot | null) {
  return JSON.stringify(
    snapshot?.machines.map((machine) => [
      machine.id,
      machine.machine_name,
      machine.enabled,
      machine.camera_serial,
      machine.frequency_meter_serial,
      machine.updated_at,
    ]),
  )
}

/** 以月库统计建立三工位映射，只把在线增量推送交给现场动画。 */
export function useOverviewFeed(
  period: Ref<OverviewPeriod>,
  paused: Ref<boolean>,
  events: {
    commit(slot: number): void
    ocr(slot: number): void
  },
) {
  const summary = shallowRef<OverviewSummary | null>(null)
  const error = ref('')
  const slots = computed(() => buildOverviewSlots(summary.value, runtime.value))
  const seenCommits = new Set<string>()
  // 工位映射未就绪时，每笔在线入库保留一个机台 ID，映射就绪后逐笔播放。
  const waiting: string[] = []
  let controller: AbortController | null = null
  let queued = false
  let mappingPending = true
  let timer: ReturnType<typeof setInterval> | undefined

  function seed(snapshot: Snapshot | null) {
    for (const cycle of snapshot?.cycles ?? [])
      if (cycle.state === 'COMMITTED') seenCommits.add(cycle.cycle_id)
  }

  function cancel() {
    controller?.abort()
    controller = null
    queued = false
  }

  async function refresh() {
    if (paused.value) return
    if (controller) {
      queued = true
      return
    }
    const request = new AbortController()
    controller = request
    const waitingAtStart = waiting.length
    let result: OverviewSummary | undefined
    try {
      result = await api<OverviewSummary>('/overview?period=' + period.value, {
        signal: request.signal,
      })
    } catch (cause) {
      if (!request.signal.aborted) error.value = errorText(cause)
    }
    if (request.signal.aborted) return
    controller = null
    if (result) {
      error.value = ''
      summary.value = result
      mappingPending = false
      for (const [index, machineId] of waiting.splice(0).entries()) {
        const slot = slots.value.find((item) => String(item.machineId) === machineId)
        if (slot) {
          events.commit(slot.slotIndex)
          // 查询期间到达的在册提交共用一次后续统计刷新。
          if (index >= waitingAtStart) queued = true
        }
      }
    }
    if (queued) {
      queued = false
      void refresh()
    }
  }

  watch(
    runtime,
    (next, previous) => {
      if (!next || paused.value) return
      if (!previous || snapshotSource === 'baseline') {
        seed(next)
        waiting.length = 0
        cancel()
        mappingPending = true
        void refresh()
        return
      }
      const changed = machineConfiguration(next) !== machineConfiguration(previous)
      if (changed) {
        cancel()
        mappingPending = true
      }
      const subscription = snapshotSource === 'subscription'
      let reload = changed || (subscription && !controller) || rescanRefreshNeeded(next, previous)
      const live = snapshotSource === 'sse' && connection.value === 'connected'
      if (live || subscription) {
        for (const cycle of next.cycles) {
          if (cycle.state !== 'COMMITTED' || seenCommits.has(cycle.cycle_id)) continue
          seenCommits.add(cycle.cycle_id)
          const slot = slots.value.find((item) => String(item.machineId) === cycle.machine_id)
          if (!slot && !mappingPending) continue
          if (subscription) {
            reload = true
          } else if (mappingPending) {
            waiting.push(cycle.machine_id)
            if (!controller) reload = true
          } else if (slot) {
            events.commit(slot.slotIndex)
            reload = true
          }
        }
        while (seenCommits.size > 1024) seenCommits.delete(seenCommits.values().next().value!)
      }
      if (live && !mappingPending) {
        const oldCycles = new Map(previous.cycles.map((cycle) => [cycle.cycle_id, cycle]))
        for (const slot of slots.value) {
          const key = slot.ocrFinalizedKey
          const prior = oldCycles.get(key)
          if (
            key &&
            !seenCommits.has(key) &&
            prior?.state !== 'COMMITTED' &&
            prior?.stages.character_recognition !== 'success' &&
            next.cycles.some(
              (cycle) => cycle.cycle_id === key && cycle.stages.character_recognition === 'success',
            )
          ) {
            events.ocr(slot.slotIndex)
          }
        }
      }
      if (reload) void refresh()
    },
    { flush: 'sync' },
  )

  watch(
    period,
    () => {
      cancel()
      error.value = ''
      void refresh()
    },
    { flush: 'sync' },
  )

  watch(
    paused,
    (inactive) => {
      clearInterval(timer)
      cancel()
      waiting.length = 0
      if (inactive) return
      seed(runtime.value)
      mappingPending = true
      void refresh()
      timer = setInterval(refresh, 45_000)
    },
    { flush: 'sync' },
  )

  return { summary, slots, error, refresh }
}
