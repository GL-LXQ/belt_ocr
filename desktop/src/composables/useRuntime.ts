import { ref, shallowRef } from 'vue'
import { api, ApiError, errorText, requestOptions } from '../lib/api'
import { createSseParser } from '../lib/sse'
import type { Envelope, Snapshot } from '../lib/types'
export const runtime = shallowRef<Snapshot | null>(null)
export const connection = ref<'connecting' | 'connected' | 'reconnecting' | 'closed'>('closed')
export const runtimeError = ref('')
export const lastUpdate = ref<Date | null>(null)
export const monitoringRequestPending = ref(false)
export const archiveRequestPending = ref(false)
export const archiveError = ref('')
let streamController: AbortController | null = null
let connectionGeneration = 0
let archiveUpdateVersion = 0
/**
 * 更新完整运行快照和接收时间。
 * Args:
 *   snapshot: 后端返回的完整机器和周期快照。
 *   reset: 是否在重新连接时允许快照编号重置。
 * Returns:
 *   true // 当前快照已更新
 *   false // 当前快照编号倒退，已忽略
 */
export function applySnapshot(snapshot: Snapshot, reset = false) {
  const previous = runtime.value
  if (!reset && previous && snapshot.sequence < previous.sequence) return false

  // 新任务开始或收到新的归档结果时清除上次手动请求的错误。
  const archiveStarted = snapshot.archiving && !previous?.archiving
  const archiveTime = snapshot.last_archive?.executed_at
  if (archiveStarted || (archiveTime && archiveTime !== previous?.last_archive?.executed_at)) {
    archiveUpdateVersion++
    archiveError.value = ''
  }

  // 更新当前完整快照和接收时间。
  runtime.value = snapshot
  lastUpdate.value = new Date()

  return true
}
/** 读取运行快照并持续接收 SSE 更新，断线后自动重连。Args: 无。Returns: 循环退出时完成。 */
export async function connectRuntime() {
  // 取消旧连接，并为本次连接创建独立编号和取消信号。
  disconnectRuntime()
  const connectionGenerationAtStart = ++connectionGeneration
  streamController = new AbortController()
  const signal = streamController.signal
  let retry = 0
  while (!signal.aborted && connectionGenerationAtStart === connectionGeneration) {
    connection.value = retry ? 'reconnecting' : 'connecting'
    try {
      // 重连后先读取完整状态，允许新后端从头编号。
      const snapshot = await api<Snapshot>('/state', { signal })
      if (signal.aborted || connectionGenerationAtStart !== connectionGeneration) return
      applySnapshot(snapshot, true)

      // 使用当前会话令牌订阅运行事件。
      const endpoint = requestOptions('/events')
      const response = await fetch(endpoint.url, {
        headers: { ...endpoint.headers, Accept: 'text/event-stream' },
        signal,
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
      const parser = createSseParser((event) => {
        if (
          event.event !== 'snapshot' ||
          signal.aborted ||
          connectionGenerationAtStart !== connectionGeneration
        ) return
        const envelope = JSON.parse(event.data) as Envelope<Snapshot>
        if (envelope.success) applySnapshot(envelope.data)
      })
      // 连续解码网络分片，保留分片之间未完成的字符和事件。
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      try {
        while (!signal.aborted) {
          const next = await reader.read()
          if (next.done) break
          parser.push(decoder.decode(next.value, { stream: true }))
        }
      } finally {
        // 结束读取并释放流锁。
        await reader.cancel().catch(() => {})
        reader.releaseLock()
      }
      if (!signal.aborted) throw new Error('实时连接已断开，正在重新同步。')
    } catch (error) {
      if (signal.aborted || connectionGenerationAtStart !== connectionGeneration) return
      runtimeError.value = errorText(error)
      connection.value = 'reconnecting'
      retry++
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
}
/**
 * 中止当前实时连接与待重连任务。
 * Args: 无。
 * Returns: 无；connection 更新为 closed。
 */
export function disconnectRuntime() {
  connectionGeneration++
  streamController?.abort()
  streamController = null
  connection.value = 'closed'
}
/**
 * 请求启停监测，需要操作员选择归档时通知当前页面。
 * Args:
 *   action: 启动或停止监测。
 *   skipArchive: 本次是否直接启动监测。
 *   onArchiveDue: 当前页面展示归档提示的回调。
 * Returns:
 *   请求结束后更新当前连接的状态或错误提示。
 */
export async function controlMonitoring(
  action: 'start' | 'stop',
  skipArchive = false,
  onArchiveDue?: () => void,
) {
  if (monitoringRequestPending.value) return
  if (action === 'start' && (runtime.value?.archiving || archiveRequestPending.value)) {
    runtimeError.value = '正在归档，请稍候。'
    return
  }
  monitoringRequestPending.value = true
  const connectionGenerationAtStart = connectionGeneration
  try {
    const query = action === 'start' && skipArchive ? '?skip_archive=true' : ''
    const snapshot = await api<Snapshot>(`/monitoring/${action}${query}`, { method: 'POST' })
    // 只将操作结果写入发起请求时的连接。
    if (connectionGenerationAtStart !== connectionGeneration) return
    applySnapshot(snapshot)
    runtimeError.value = ''
  } catch (error) {
    if (connectionGenerationAtStart !== connectionGeneration) return
    if (error instanceof ApiError && error.field === 'archive_due' && onArchiveDue) {
      runtimeError.value = ''
      onArchiveDue()
      return
    }
    runtimeError.value = errorText(error)
  } finally {
    // 已提交的操作结束后释放操作锁。
    monitoringRequestPending.value = false
  }
}

/** 提交手动归档，完成后的统计由实时快照更新。 */
export async function startArchive() {
  if (archiveRequestPending.value || runtime.value?.archiving || runtime.value?.running) return
  const generation = connectionGeneration
  const archiveVersionAtStart = archiveUpdateVersion
  archiveRequestPending.value = true
  archiveError.value = ''
  try {
    const snapshot = await api<Snapshot>('/archive/start', { method: 'POST' })
    if (generation === connectionGeneration) applySnapshot(snapshot)
  } catch (error) {
    // 连接或归档状态已更新时忽略迟到的错误响应。
    if (generation !== connectionGeneration || archiveVersionAtStart !== archiveUpdateVersion) return
    archiveError.value = errorText(error)
  } finally {
    archiveRequestPending.value = false
  }
}
