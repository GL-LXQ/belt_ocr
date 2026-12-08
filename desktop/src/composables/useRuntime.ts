import { computed, ref, shallowRef } from 'vue'
import { api, errorText, requestOptions } from '../lib/api'
import { createSseParser } from '../lib/sse'
import type { Envelope, RescanProgress, Snapshot } from '../lib/types'
export const runtime = shallowRef<Snapshot | null>(null)
type SnapshotSource = 'baseline' | 'subscription' | 'sse' | 'command'
export let snapshotSource: SnapshotSource = 'baseline'
export const connection = ref<'connecting' | 'connected' | 'reconnecting' | 'closed'>('closed')
export const runtimeError = ref('')
export const lastUpdate = ref<Date | null>(null)
export const monitoringRequestPending = ref(false)
export const rescanRequestPending = ref(false)
export const rescanCommandError = ref('')
let streamController: AbortController | null = null
let connectionGeneration = 0
const streamSilenceMs = 45_000

export function isRescanRunning(status?: RescanProgress['status']) {
  return status === 'starting' || status === 'running' || status === 'stopping'
}

export const rescanOccupiesDevices = computed(() => {
  const status = runtime.value?.rescan?.status
  return rescanRequestPending.value || isRescanRunning(status) || status === 'cleanup_failed'
})

/** 仅在记录有写回或批次结束时刷新月库数据。 */
export function rescanRefreshNeeded(next: Snapshot, previous: Snapshot | null) {
  return (
    next.rescan_records_revision !== previous?.rescan_records_revision ||
    (isRescanRunning(previous?.rescan?.status) && !isRescanRunning(next.rescan?.status))
  )
}
/**
 * 更新完整运行快照和接收时间。
 * Args:
 *   snapshot: 后端返回的完整机器和周期快照。
 *   reset: 是否作为首次读取或重连基线并允许编号重置。
 *   source: 区分在线推送和监测命令响应。
 * Returns:
 *   true // 当前快照已更新
 *   false // 当前快照编号倒退，已忽略
 */
export function applySnapshot(
  snapshot: Snapshot,
  reset = false,
  source: Exclude<SnapshotSource, 'baseline'> = 'command',
) {
  const previous = runtime.value
  if (!reset && previous && snapshot.sequence < previous.sequence) return false

  // 更新当前完整快照和接收时间。
  snapshotSource = reset ? 'baseline' : source
  runtime.value = snapshot
  lastUpdate.value = new Date()

  return true
}
/** 订阅运行状态。Args: baselineApplied 表示首页已读取并应用此次会话基线。Returns: 连接关闭时完成。 */
export async function connectRuntime({ baselineApplied = false } = {}) {
  // 取消旧连接，并为本次连接创建独立编号和取消信号。
  disconnectRuntime()
  const connectionGenerationAtStart = ++connectionGeneration
  streamController = new AbortController()
  const signal = streamController.signal
  let retry = 0
  while (!signal.aborted && connectionGenerationAtStart === connectionGeneration) {
    connection.value = retry ? 'reconnecting' : 'connecting'
    const attempt = new AbortController()
    const stopAttempt = () => attempt.abort()
    signal.addEventListener('abort', stopAttempt, { once: true })
    try {
      // 重连后先读取完整状态，允许新后端从头编号。
      if (!baselineApplied) {
        const snapshot = await api<Snapshot>('/state', { signal: attempt.signal })
        if (signal.aborted || connectionGenerationAtStart !== connectionGeneration) return
        applySnapshot(snapshot, true)
      }
      baselineApplied = false

      // 使用当前会话令牌订阅运行事件。
      const endpoint = requestOptions('/events')
      const response = await fetch(endpoint.url, {
        headers: { ...endpoint.headers, Accept: 'text/event-stream' },
        signal: attempt.signal,
      })
      // 释放取消后才返回的响应，不再更新连接状态。
      if (signal.aborted || connectionGenerationAtStart !== connectionGeneration) {
        await response.body?.cancel().catch(() => {})
        return
      }
      if (!response.ok || !response.body) throw new Error(`实时连接失败（${response.status}）`)
      connection.value = 'connected'
      runtimeError.value = ''
      retry = 0
      // 只接受当前连接收到的成功快照事件。
      // subscribe() 会先推送订阅时的整份快照。它可能已包含 /state 返回后的入库。
      let firstSnapshot = true
      const parser = createSseParser((event) => {
        if (
          event.event !== 'snapshot' ||
          signal.aborted ||
          connectionGenerationAtStart !== connectionGeneration
        )
          return
        const envelope = JSON.parse(event.data) as Envelope<Snapshot>
        if (envelope.success) {
          applySnapshot(envelope.data, false, firstSnapshot ? 'subscription' : 'sse')
          firstSnapshot = false
        }
      })
      // 连续解码网络分片，保留分片之间未完成的字符和事件。
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      // 收到任意非空分片即续期，静默超时只取消这次订阅。
      const expire = () => attempt.abort(new Error('实时连接超时，正在重新同步。'))
      let silenceTimer = setTimeout(expire, streamSilenceMs)
      try {
        while (!attempt.signal.aborted) {
          const next = await reader.read()
          if (next.done || attempt.signal.aborted) break
          if (!next.value.byteLength) continue
          clearTimeout(silenceTimer)
          silenceTimer = setTimeout(expire, streamSilenceMs)
          parser.push(decoder.decode(next.value, { stream: true }))
        }
      } finally {
        clearTimeout(silenceTimer)
        await reader.cancel().catch(() => {})
        reader.releaseLock()
      }
      if (signal.aborted) return
      throw new Error('实时连接已断开，正在重新同步。')
    } catch (error) {
      if (signal.aborted || connectionGenerationAtStart !== connectionGeneration) return
      runtimeError.value = errorText(attempt.signal.aborted ? attempt.signal.reason : error)
      connection.value = 'reconnecting'
      retry++
    } finally {
      signal.removeEventListener('abort', stopAttempt)
    }
    // 逐步延长重连间隔，收到取消信号时立即结束等待。
    await new Promise<void>((resolve) => {
      const finish = () => {
        clearTimeout(timer)
        signal.removeEventListener('abort', finish)
        resolve()
      }
      const timer = setTimeout(finish, Math.min(1000 * 2 ** Math.min(retry - 1, 4), 15000))
      signal.addEventListener('abort', finish, { once: true })
    })
  }
}
/**
 * 中止当前实时连接与待重连任务。
 * Args: clearSnapshot 表示后端会话已结束，需要一并释放其显示状态。
 * Returns: 无，connection 更新为 closed。
 */
export function disconnectRuntime({ clearSnapshot = false } = {}) {
  connectionGeneration++
  streamController?.abort()
  streamController = null
  connection.value = 'closed'
  if (clearSnapshot) {
    runtime.value = null
    lastUpdate.value = null
    runtimeError.value = ''
    rescanCommandError.value = ''
  }
}
/**
 * 请求启停监测并更新运行快照。
 * Args:
 *   action: 启动或停止监测。
 * Returns:
 *   请求结束后更新当前连接的状态或错误提示。
 */
export async function controlMonitoring(action: 'start' | 'stop') {
  if (monitoringRequestPending.value) return
  monitoringRequestPending.value = true
  const connectionGenerationAtStart = connectionGeneration
  try {
    const snapshot = await api<Snapshot>(`/monitoring/${action}`, { method: 'POST' })
    // 只将操作结果写入发起请求时的连接。
    if (connectionGenerationAtStart !== connectionGeneration) return
    applySnapshot(snapshot)
    runtimeError.value = ''
  } catch (error) {
    if (connectionGenerationAtStart !== connectionGeneration) return
    runtimeError.value = errorText(error)
  } finally {
    // 已提交的操作结束后释放操作锁。
    monitoringRequestPending.value = false
  }
}

/** 发送手动重扫命令，并在当前后端连接上应用响应快照。 */
export async function controlRescan(action: 'start' | 'stop') {
  if (rescanRequestPending.value) return
  rescanRequestPending.value = true
  rescanCommandError.value = ''
  const requestGeneration = connectionGeneration
  try {
    const snapshot = await api<Snapshot>(`/rescan/${action}`, { method: 'POST' })
    if (requestGeneration === connectionGeneration) applySnapshot(snapshot)
  } catch (error) {
    if (requestGeneration === connectionGeneration) rescanCommandError.value = errorText(error)
  } finally {
    rescanRequestPending.value = false
  }
}
