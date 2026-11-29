import { flushPromises } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { configureApi } from './api'
import {
  connectRuntime,
  connection,
  disconnectRuntime,
  runtime,
  snapshotSource,
} from '../composables/useRuntime'
import type { Snapshot } from './types'
const makeSnapshot = (sequence: number): Snapshot => ({
  sequence,
  abnormal_events_revision: sequence,
  abnormal_events_latest_id: sequence + 20,
  status: 'stopped',
  running: false,
  failure_summary: '',
  cleanup_failed: false,
  started_at: null,
  failure: '',
  machines: [],
  cycles: [],
})
const envelope = (sequence: number) => ({
  success: true,
  data: makeSnapshot(sequence),
  message: '',
})

afterEach(() => {
  disconnectRuntime()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('实时断线恢复', () => {
  it('心跳和快照各自续期，静默 45 秒后重新拉状态并订阅', async () => {
    vi.useFakeTimers()
    configureApi('', 'secret')
    let stream!: ReadableStreamDefaultController<Uint8Array>
    const signals: AbortSignal[] = []
    const fetch = vi.fn(async (url: string, options: RequestInit) => {
      if (url.endsWith('/state'))
        return new Response(JSON.stringify(envelope(signals.length ? 1 : 8)))
      const signal = options.signal!
      signals.push(signal)
      return new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            stream = controller
            signal.addEventListener('abort', () => controller.error(signal.reason), { once: true })
          },
        }),
      )
    })
    vi.stubGlobal('fetch', fetch)
    const running = connectRuntime()
    const encoder = new TextEncoder()
    await vi.advanceTimersByTimeAsync(0)
    for (const chunk of [
      ': keepalive\n\n',
      `event: snapshot\ndata: ${JSON.stringify(envelope(9))}\n\n`,
    ]) {
      await vi.advanceTimersByTimeAsync(44_000)
      stream.enqueue(encoder.encode(chunk))
      await vi.advanceTimersByTimeAsync(1)
      expect(connection.value).toBe('connected')
      expect(signals[0].aborted).toBe(false)
    }
    expect(runtime.value?.sequence).toBe(9)
    expect(snapshotSource).toBe('subscription')

    // 没有新字节时按原退避间隔重连，新的后端快照可以从 1 开始。
    await vi.advanceTimersByTimeAsync(44_998)
    expect(signals[0].aborted).toBe(false)
    stream.enqueue(new Uint8Array())
    await vi.advanceTimersByTimeAsync(1)
    expect(signals[0].aborted).toBe(true)
    expect(connection.value).toBe('reconnecting')
    expect(runtime.value?.sequence).toBe(9)
    await vi.advanceTimersByTimeAsync(1000)
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      '/api/v1/state',
      '/api/v1/events',
      '/api/v1/state',
      '/api/v1/events',
    ])
    expect(connection.value).toBe('connected')
    expect(runtime.value?.sequence).toBe(1)
    expect(snapshotSource).toBe('baseline')
    expect(signals[1].aborted).toBe(false)

    disconnectRuntime()
    await running
    expect(signals[1].aborted).toBe(true)
    expect(vi.getTimerCount()).toBe(0)
    await vi.advanceTimersByTimeAsync(90_000)
    expect(fetch).toHaveBeenCalledTimes(4)
    expect(connection.value).toBe('closed')
  })

  it('首页已应用基线时直接订阅，每次重连仍先读取 /state', async () => {
    vi.useFakeTimers()
    configureApi('', 'secret')
    let streams = 0
    const fetch = vi.fn(async (url: string, opts: RequestInit) => {
      if (url.endsWith('/state')) return new Response(JSON.stringify(envelope(1)))
      return new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            if (++streams === 1) controller.close()
            else opts.signal!.addEventListener('abort', () => controller.close(), { once: true })
          },
        }),
      )
    })
    vi.stubGlobal('fetch', fetch)
    const running = connectRuntime({ baselineApplied: true })
    await vi.advanceTimersByTimeAsync(1000)
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      '/api/v1/events',
      '/api/v1/state',
      '/api/v1/events',
    ])
    disconnectRuntime()
    await running
  })

  it('每次重连都先获取快照，并允许新进程序号从头开始', async () => {
    vi.useFakeTimers()
    configureApi('', 'secret')
    runtime.value = null
    const encoder = new TextEncoder()
    let streams = 0
    let snapshots = 0
    const fetch = vi.fn(async (url: string, options: RequestInit) => {
      if (url.endsWith('/state'))
        return new Response(JSON.stringify(envelope(++snapshots === 1 ? 5 : 1)))
      streams++
      return new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(
              encoder.encode(
                `event: snapshot\nid: ${streams === 1 ? 6 : 2}\ndata: ${JSON.stringify(envelope(streams === 1 ? 6 : 2))}\n\n`,
              ),
            )
            if (streams === 1) controller.close()
            else
              options.signal?.addEventListener(
                'abort',
                () => controller.error(new DOMException('Aborted', 'AbortError')),
                { once: true },
              )
          },
        }),
        { headers: { 'Content-Type': 'text/event-stream' } },
      )
    })
    vi.stubGlobal('fetch', fetch)
    const running = connectRuntime()
    await vi.advanceTimersByTimeAsync(0)
    expect((runtime.value as Snapshot | null)?.sequence).toBe(6)
    expect((runtime.value as Snapshot | null)?.abnormal_events_revision).toBe(6)
    expect((runtime.value as Snapshot | null)?.abnormal_events_latest_id).toBe(26)
    expect(connection.value).toBe('reconnecting')
    await vi.advanceTimersByTimeAsync(1000)
    expect(snapshots).toBe(2)
    expect((runtime.value as Snapshot | null)?.sequence).toBe(2)
    expect((runtime.value as Snapshot | null)?.abnormal_events_revision).toBe(2)
    expect((runtime.value as Snapshot | null)?.abnormal_events_latest_id).toBe(22)
    expect(connection.value).toBe('connected')
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      '/api/v1/state',
      '/api/v1/events',
      '/api/v1/state',
      '/api/v1/events',
    ])
    for (const [, options] of fetch.mock.calls)
      expect((options.headers as Record<string, string>).Authorization).toBe('Bearer secret')
    disconnectRuntime()
    await running
    expect(connection.value).toBe('closed')
  })
})

describe('实时连接资源回收', () => {
  it.each([false, true])('迟到响应取消失败为 %s 时仍保持关闭并释放响应流', async (cancelFails) => {
    configureApi('', 'secret')
    runtime.value = null
    let finishEvents!: (response: Response) => void
    const cancel = vi.fn(() => (cancelFails ? Promise.reject(new Error('取消失败')) : undefined))
    const body = new ReadableStream<Uint8Array>({ cancel })
    const getReader = vi.spyOn(body, 'getReader')
    vi.stubGlobal(
      'fetch',
      vi.fn((url: string) => {
        if (url.endsWith('/state'))
          return Promise.resolve(new Response(JSON.stringify(envelope(1))))
        return new Promise<Response>((resolve) => {
          finishEvents = resolve
        })
      }),
    )
    const running = connectRuntime()
    await flushPromises()

    // 响应已经完成，但等待中的调用尚未恢复时关闭连接。
    finishEvents(new Response(body))
    disconnectRuntime()
    await running
    expect(connection.value).toBe('closed')
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(getReader).not.toHaveBeenCalled()
    expect(body.locked).toBe(false)
  })

  it('正在读取的连接关闭时取消读取并释放流锁，不再重连', async () => {
    configureApi('', 'secret')
    let stream!: ReadableStream<Uint8Array>
    const fetch = vi.fn(async (url: string, options: RequestInit) => {
      if (url.endsWith('/state')) return new Response(JSON.stringify(envelope(1)))
      stream = new ReadableStream<Uint8Array>({
        start(controller) {
          options.signal?.addEventListener(
            'abort',
            () => {
              controller.error(new DOMException('Aborted', 'AbortError'))
            },
            { once: true },
          )
        },
      })
      vi.spyOn(stream, 'getReader')
      return new Response(stream)
    })
    vi.stubGlobal('fetch', fetch)
    const running = connectRuntime()
    await flushPromises()
    expect(connection.value).toBe('connected')
    const reader = vi.mocked(stream.getReader).mock.results[0]!
      .value as ReadableStreamDefaultReader<Uint8Array>
    const cancel = vi.spyOn(reader, 'cancel')
    const release = vi.spyOn(reader, 'releaseLock')

    // 已持有读取器时走取消和释放流锁的完整路径。
    disconnectRuntime()
    await running
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(release).toHaveBeenCalledTimes(1)
    expect(stream.locked).toBe(false)
    expect(connection.value).toBe('closed')
    expect(fetch).toHaveBeenCalledTimes(2)
  })
})
