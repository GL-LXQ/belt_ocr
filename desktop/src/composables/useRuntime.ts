import { ref, shallowRef, watch } from 'vue'
import { api, ApiError, errorText, requestOptions } from '../lib/api'
import { createSseParser } from '../lib/sse'
import type { Envelope, Snapshot } from '../lib/types'
export const runtime = shallowRef<Snapshot | null>(null)
type SnapshotSource = 'baseline' | 'subscription' | 'sse' | 'command'
export let snapshotSource: SnapshotSource = 'baseline'
export const connection = ref<'connecting' | 'connected' | 'reconnecting' | 'closed'>('closed')
export const runtimeError = ref('')
export const lastUpdate = ref<Date | null>(null)
export const monitoringRequestPending = ref(false)
export const modelReviewRequestPending = ref(false)
type StopTarget = 'monitoring' | 'model_review'
interface RuntimeStopDialog {
  phase: 'confirm' | 'pending' | 'failed'
  target: StopTarget
  targetId: string | null
  conflict: boolean
  message: string
}
export const runtimeStopDialog = shallowRef<RuntimeStopDialog | null>(null)
const stopWaitMs = 60_000
let streamController: AbortController | null = null
let connectionGeneration = 0
const streamSilenceMs = 45_000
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
  }
}

/** 请求运行命令，仅将结果应用到发起时的连接。 */
async function sendRuntimeCommand(path: string, payload?: object, signal?: AbortSignal) {
  const generation = connectionGeneration
  try {
    const snapshot = await api<Snapshot>(path, {
      method: 'POST',
      body: payload ? JSON.stringify(payload) : undefined,
      signal,
    })
    if (generation !== connectionGeneration || signal?.aborted) return false
    applySnapshot(snapshot)
    runtimeError.value = ''
    return true
  } catch (error) {
    if (generation !== connectionGeneration || signal?.aborted) return false
    throw error
  }
}

/** 打开停止确认，记录操作员看到的任务。 */
export function openRuntimeStop(target: StopTarget, conflict = false) {
  if (runtimeStopDialog.value?.phase === 'pending') return
  const snapshot = runtime.value
  const targetId =
    (target === 'monitoring' ? snapshot?.started_at : snapshot?.model_review?.job_id) ?? null
  runtimeStopDialog.value = { phase: 'confirm', target, targetId, conflict, message: '' }
}

/** 关闭可关闭的停止弹窗。 */
export function dismissRuntimeStop() {
  if (runtimeStopDialog.value?.phase !== 'pending') runtimeStopDialog.value = null
}

/** 在命令发生互斥冲突时，依据当前快照打开确认或状态提示。 */
function showRuntimeConflict(error: unknown, opposingTarget: StopTarget): boolean {
  if (!(error instanceof ApiError) || error.status !== 409) return false
  const data = error.data as { blocker?: string; snapshot?: Snapshot } | undefined
  if (!data?.blocker || !data.snapshot) return false
  applySnapshot(data.snapshot)
  if (runtimeStopDialog.value?.phase === 'pending') return true

  const target = data.blocker.startsWith('monitoring_')
    ? 'monitoring'
    : data.blocker.startsWith('model_review_')
      ? 'model_review'
      : opposingTarget
  const snapshot = runtime.value
  const canStop =
    target === opposingTarget &&
    (target === 'monitoring'
      ? data.blocker === 'monitoring_active' &&
        !snapshot?.cleanup_failed &&
        (snapshot?.status === 'starting' || snapshot?.status === 'running')
      : data.blocker === 'model_review_active' && snapshot?.model_review?.status === 'running')
  if (canStop) openRuntimeStop(target, true)
  else {
    runtimeStopDialog.value = {
      phase: 'failed',
      target,
      targetId: null,
      conflict: true,
      message: error.message,
    }
  }
  return true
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
  try {
    await sendRuntimeCommand(`/monitoring/${action}`)
  } catch (error) {
    if (action !== 'start' || !showRuntimeConflict(error, 'model_review')) {
      runtimeError.value = errorText(error)
    }
  } finally {
    // 已提交的操作结束后释放操作锁。
    monitoringRequestPending.value = false
  }
}

/** 请求手动预审，遇互斥时交由全局停止弹窗处理。 */
export async function startModelReview(cycleIds: string[]): Promise<boolean> {
  if (modelReviewRequestPending.value) return false
  modelReviewRequestPending.value = true
  try {
    return await sendRuntimeCommand('/model-review/start', { cycle_ids: cycleIds })
  } catch (error) {
    if (showRuntimeConflict(error, 'monitoring')) return false
    throw error
  } finally {
    modelReviewRequestPending.value = false
  }
}

/** 请求停止并等待对应任务释放资源。Returns: 是否确认已停止。 */
export async function confirmRuntimeStop(): Promise<boolean> {
  const dialog = runtimeStopDialog.value
  if (dialog?.phase !== 'confirm') return false
  runtimeStopDialog.value = { ...dialog, phase: 'pending' }
  const controller = new AbortController()

  return new Promise((resolve) => {
    let finished = false
    const finish = (message = '') => {
      if (finished) return
      finished = true
      unwatch()
      clearTimeout(timer)
      controller.abort()
      runtimeStopDialog.value = message ? { ...dialog, phase: 'failed', message } : null
      resolve(!message)
    }
    const checkStatus = () => {
      if (connection.value !== 'connected') {
        finish('实时连接已断开，停止结果未确认。')
        return
      }

      // 等待发起操作时的任务退出，防止把新任务的状态当作停止结果。
      const snapshot = runtime.value
      if (dialog.target === 'monitoring' && snapshot) {
        if (snapshot.cleanup_failed) {
          finish(snapshot.failure_summary || snapshot.failure || '监测资源释放失败。')
        } else if (!snapshot.running) finish()
        else if (snapshot.started_at !== dialog.targetId) finish('监测任务已变化，请重新操作。')
      } else if (dialog.target === 'model_review' && snapshot?.model_review) {
        const job = snapshot.model_review
        if (job.status === 'cleanup_failed') finish(job.error || '大模型预审资源释放失败。')
        else if (job.status === 'idle') finish()
        else if (job.job_id !== dialog.targetId) finish('预审任务已变化，请重新操作。')
      }
    }
    const unwatch = watch([runtime, connection], checkStatus, { flush: 'sync' })
    const timer = setTimeout(() => finish('等待停止超时，请查看最新运行状态。'), stopWaitMs)
    checkStatus()
    if (finished) return

    // 对方已经开始收尾时，仅等终态，避免再次发送停止命令。
    const monitoring = dialog.target === 'monitoring'
    const status = monitoring ? runtime.value?.status : runtime.value?.model_review?.status
    if (status === 'stopping') return
    const path = monitoring ? '/monitoring/stop' : '/model-review/stop'
    const payload = monitoring ? undefined : { job_id: dialog.targetId }
    void sendRuntimeCommand(path, payload, controller.signal).catch((error) =>
      finish(errorText(error)),
    )
  })
}
