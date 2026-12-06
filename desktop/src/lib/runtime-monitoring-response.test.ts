import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { configureApi } from './api'
import {
  applySnapshot,
  connectRuntime,
  connection,
  controlMonitoring,
  disconnectRuntime,
  lastUpdate,
  runtime,
  monitoringRequestPending,
  modelReviewRequestPending,
  runtimeStopDialog,
  startModelReview,
  runtimeError,
} from '../composables/useRuntime'
import type { Snapshot } from './types'

const connections: Promise<void>[] = []
const mutations: Promise<unknown>[] = []
const pendingCleanup: (() => void)[] = []

/** 创建完整测试快照。Args: sequence 为序号。Returns: Snapshot，包含空机器和周期列表。 */
function makeSnapshot(sequence: number): Snapshot {
  return {
    sequence,
    status: 'stopped',
    running: false,
    failure_summary: '',
    cleanup_failed: false,
    started_at: null,
    failure: '',
    machines: [],
    cycles: [],
  }
}

/** 创建成功响应数据。Args: snapshot 为完整快照。Returns: 包含 success、data、message 的响应。 */
function createEnvelope(snapshot: Snapshot) {
  return { success: true, data: snapshot, message: '' }
}

/**
 * 模拟两个后端及已经接收、尚未交付结果的监测请求。
 * Args:
 *   delivery: response 延迟响应，body 延迟已经返回响应的正文。
 *   rejectNewStream: 是否让新后端订阅失败。
 * Returns:
 *   fetch // 记录请求和取消信号
 *   settle // 交付旧监测请求的成功或业务失败响应
 *   reject // 交付旧监测请求的网络错误
 *   publish // 发送新后端的 SSE 快照
 */
function installTransport(delivery: 'response' | 'body' = 'response', rejectNewStream = false) {
  // 单独控制监测响应交付，不把连接取消绑定到已经提交的操作。
  let resolveResponse!: (response: Response) => void
  let rejectResponse!: (error: Error) => void
  let bodyController!: ReadableStreamDefaultController<Uint8Array>
  let newStream!: ReadableStreamDefaultController<Uint8Array>
  let settled = false
  let monitoringRequests = 0
  const responsePromise = new Promise<Response>((resolve, reject) => {
    resolveResponse = resolve
    rejectResponse = reject
  })
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      bodyController = controller
    },
  })
  if (delivery === 'body') resolveResponse(new Response(body))

  // 使用真实 api、Response 和流解析，仅替换网络传输。
  const fetch = vi.fn((input: string, options: RequestInit = {}) => {
    const url = new URL(input)
    if (
      url.pathname.startsWith('/api/v1/monitoring/') ||
      url.pathname === '/api/v1/model-review/start'
    ) {
      if (++monitoringRequests === 1) return responsePromise
      return Promise.resolve(new Response(JSON.stringify(createEnvelope(makeSnapshot(2)))))
    }
    if (url.pathname.endsWith('/state'))
      return Promise.resolve(
        new Response(
          JSON.stringify(createEnvelope(makeSnapshot(url.host === 'old.test' ? 90 : 1))),
        ),
      )
    if (url.pathname.endsWith('/events')) {
      if (rejectNewStream && url.host === 'new.test')
        return Promise.resolve(new Response(null, { status: 503 }))
      return Promise.resolve(
        new Response(
          new ReadableStream<Uint8Array>({
            start(controller) {
              if (url.host === 'new.test') newStream = controller
              options.signal?.addEventListener(
                'abort',
                () => controller.error(new DOMException('Aborted', 'AbortError')),
                { once: true },
              )
            },
          }),
          { headers: { 'Content-Type': 'text/event-stream' } },
        ),
      )
    }
    throw new Error(`未配置接口：${input}`)
  })
  vi.stubGlobal('fetch', fetch)

  // 让测试显式决定已经提交的操作何时返回。
  const settle = (snapshot: Snapshot, message = '', blocker?: string) => {
    if (settled) return
    settled = true
    const data = blocker ? { blocker, snapshot } : snapshot
    const payload = JSON.stringify({ success: !message, data, message })
    if (delivery === 'body') {
      bodyController.enqueue(new TextEncoder().encode(payload))
      bodyController.close()
    } else resolveResponse(new Response(payload, { status: message ? 409 : 200 }))
  }
  const reject = (error: Error) => {
    if (settled) return
    settled = true
    if (delivery === 'body') bodyController.error(error)
    else rejectResponse(error)
  }
  pendingCleanup.push(() => settle(makeSnapshot(999)))

  // 将后续小序号快照送入当前连接的真实 SSE 解析器。
  const publish = (sequence: number) => {
    newStream.enqueue(
      new TextEncoder().encode(
        `event: snapshot\nid: ${sequence}\ndata: ${JSON.stringify(createEnvelope(makeSnapshot(sequence)))}\n\n`,
      ),
    )
  }
  return { fetch, settle, reject, publish }
}

/** 启动指定后端连接。Args: host 为模拟后端域名。Returns: Promise<void>，初始请求已完成。 */
async function connectBackend(host: 'old.test' | 'new.test') {
  configureApi(`http://${host}`, `token-${host}`)
  connections.push(connectRuntime())
  await flushPromises()
}

beforeEach(() => {
  disconnectRuntime()
  runtime.value = null
  runtimeError.value = ''
  monitoringRequestPending.value = false
  modelReviewRequestPending.value = false
  runtimeStopDialog.value = null
  lastUpdate.value = null
})

afterEach(async () => {
  // 结束所有流与尚未交付的响应，避免断言失败留下异步任务。
  disconnectRuntime()
  for (const finish of pendingCleanup.splice(0)) finish()
  await Promise.all([...connections.splice(0), ...mutations.splice(0)])
  vi.unstubAllGlobals()
})

describe('监测响应连接归属', () => {
  it.each([
    ['start', 'response'],
    ['stop', 'response'],
    ['start', 'body'],
    ['stop', 'body'],
  ] as const)('新后端连接后忽略旧 %s 的迟到 %s 成功快照', async (action, delivery) => {
    const transport = installTransport(delivery)
    await connectBackend('old.test')
    expect(connection.value).toBe('connected')
    const mutation = controlMonitoring(action)
    mutations.push(mutation)
    await flushPromises()
    expect(monitoringRequestPending.value).toBe(true)

    // 旧操作已经提交，后端退出后启动新的低序号连接。
    disconnectRuntime()
    await connectBackend('new.test')
    const currentSnapshot = runtime.value
    const currentUpdate = lastUpdate.value
    expect(currentSnapshot?.sequence).toBe(1)
    expect(connection.value).toBe('connected')
    transport.settle(
      action === 'start'
        ? { ...makeSnapshot(91), status: 'running', running: true }
        : makeSnapshot(91),
    )
    await mutation

    // 旧结果不得覆盖新状态，也不得阻止新后端继续推进序号。
    expect.soft(runtime.value).toBe(currentSnapshot)
    expect.soft(lastUpdate.value).toBe(currentUpdate)
    expect.soft(runtimeError.value).toBe('')
    expect.soft(monitoringRequestPending.value).toBe(false)
    transport.publish(2)
    await flushPromises()
    expect(runtime.value?.sequence).toBe(2)
  })

  it.each(['start', 'stop'] as const)('新后端连接后忽略旧 %s 的迟到业务失败', async (action) => {
    const transport = installTransport()
    await connectBackend('old.test')
    const mutation = controlMonitoring(action)
    mutations.push(mutation)
    disconnectRuntime()
    await connectBackend('new.test')
    transport.settle(makeSnapshot(91), '旧后端监测失败')
    await mutation
    expect(runtimeError.value).toBe('')
    expect(runtime.value?.sequence).toBe(1)
    expect(monitoringRequestPending.value).toBe(false)
  })

  it('新后端连接后忽略旧请求的迟到网络失败', async () => {
    const transport = installTransport()
    await connectBackend('old.test')
    const mutation = controlMonitoring('start')
    mutations.push(mutation)
    disconnectRuntime()
    await connectBackend('new.test')
    transport.reject(new TypeError('Failed to fetch from old backend'))
    await mutation
    expect(runtimeError.value).toBe('')
    expect(runtime.value?.sequence).toBe(1)
  })

  it.each(['success', 'failure'] as const)(
    '旧操作 %s 不能改变新连接已经产生的错误',
    async (outcome) => {
      const transport = installTransport('response', true)
      await connectBackend('old.test')
      const mutation = controlMonitoring('stop')
      mutations.push(mutation)
      disconnectRuntime()
      await connectBackend('new.test')
      expect(connection.value).toBe('reconnecting')
      expect(runtimeError.value).toBe('实时连接失败（503）')
      transport.settle(makeSnapshot(91), outcome === 'failure' ? '旧后端操作失败' : '')
      await mutation
      expect(runtimeError.value).toBe('实时连接失败（503）')
      expect(runtime.value?.sequence).toBe(1)
    },
  )

  it.each(['success', 'failure'] as const)(
    '仅断开连接时也忽略旧操作的 %s 结果',
    async (outcome) => {
      const transport = installTransport()
      await connectBackend('old.test')
      const mutation = controlMonitoring('stop')
      mutations.push(mutation)
      const snapshotBeforeDisconnect = runtime.value
      const updateBeforeDisconnect = lastUpdate.value
      disconnectRuntime()
      transport.settle(makeSnapshot(91), outcome === 'failure' ? '旧后端停止失败' : '')
      await mutation
      expect(connection.value).toBe('closed')
      expect(runtime.value).toBe(snapshotBeforeDisconnect)
      expect(lastUpdate.value).toBe(updateBeforeDisconnect)
      expect(runtimeError.value).toBe('')
    },
  )

  it('连接切换不取消已提交操作，也不提前释放操作锁或允许重复提交', async () => {
    const transport = installTransport()
    await connectBackend('old.test')
    const mutation = controlMonitoring('start')
    mutations.push(mutation)
    const post = transport.fetch.mock.calls.find(([url]) => url.endsWith('/monitoring/start'))!
    const postOptions = post[1]!
    expect(postOptions.method).toBe('POST')
    expect(postOptions.signal).toBeUndefined()
    expect(post[0]).toBe('http://old.test/api/v1/monitoring/start')
    expect((postOptions.headers as Record<string, string>).Authorization).toBe(
      'Bearer token-old.test',
    )
    disconnectRuntime()
    await connectBackend('new.test')
    expect(monitoringRequestPending.value).toBe(true)
    await controlMonitoring('stop')
    expect(transport.fetch.mock.calls.filter(([url]) => url.includes('/monitoring/'))).toHaveLength(
      1,
    )
    transport.settle(makeSnapshot(91))
    await mutation
    expect(monitoringRequestPending.value).toBe(false)
    await controlMonitoring('stop')
    expect(transport.fetch.mock.calls.filter(([url]) => url.includes('/monitoring/'))).toHaveLength(
      2,
    )
    expect(transport.fetch.mock.calls.at(-1)?.[0]).toBe('http://new.test/api/v1/monitoring/stop')
    expect(monitoringRequestPending.value).toBe(false)
  })

  it('同一连接的成功结果仍更新快照并清除错误', async () => {
    const transport = installTransport()
    await connectBackend('old.test')
    runtimeError.value = '先前操作错误'
    const mutation = controlMonitoring('start')
    mutations.push(mutation)
    transport.settle({ ...makeSnapshot(91), status: 'running', running: true })
    await mutation
    expect(runtime.value?.sequence).toBe(91)
    expect(runtime.value?.running).toBe(true)
    expect(runtimeError.value).toBe('')
    expect(monitoringRequestPending.value).toBe(false)
  })

  it('同一连接的失败结果仍显示错误并保留快照', async () => {
    const transport = installTransport()
    await connectBackend('old.test')
    const currentSnapshot = runtime.value
    const mutation = controlMonitoring('stop')
    mutations.push(mutation)
    transport.settle(makeSnapshot(91), '当前后端停止失败')
    await mutation
    expect(runtime.value).toBe(currentSnapshot)
    expect(runtimeError.value).toBe('当前后端停止失败')
    expect(monitoringRequestPending.value).toBe(false)
  })

  it('同一连接的较旧成功快照仍服从现有序号规则', async () => {
    const transport = installTransport()
    await connectBackend('old.test')
    const mutation = controlMonitoring('start')
    mutations.push(mutation)
    applySnapshot(makeSnapshot(92))
    const currentSnapshot = runtime.value
    const currentUpdate = lastUpdate.value
    transport.settle(makeSnapshot(91))
    await mutation
    expect(runtime.value).toBe(currentSnapshot)
    expect(lastUpdate.value).toBe(currentUpdate)
    expect(monitoringRequestPending.value).toBe(false)
  })

  it('旧后端的迟到预审冲突不覆盖新快照或打开停止弹窗', async () => {
    const transport = installTransport('body')
    await connectBackend('old.test')
    const mutation = startModelReview(['cycle-1'])
    mutations.push(mutation)
    expect(modelReviewRequestPending.value).toBe(true)
    disconnectRuntime()
    await connectBackend('new.test')
    transport.settle(
      { ...makeSnapshot(91), status: 'running', running: true },
      '监测正在进行中。',
      'monitoring_active',
    )

    expect(await mutation).toBe(false)
    expect(runtime.value?.sequence).toBe(1)
    expect(runtimeStopDialog.value).toBeNull()
    expect(modelReviewRequestPending.value).toBe(false)
  })
})
