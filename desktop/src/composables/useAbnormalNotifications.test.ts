import { effectScope, type EffectScope } from 'vue'
import { flushPromises } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../lib/api'
import { AbnormalHandlingStatus, type AbnormalEvent } from '../lib/types'
import { connection, runtime } from './useRuntime'
import { abnormalEventsHandlingChange, useAbnormalNotifications } from './useAbnormalNotifications'

vi.mock('../lib/api', () => ({ api: vi.fn(), errorText: (error: Error) => error.message }))
const scopes: EffectScope[] = []

function createEvent(eventId: number): AbnormalEvent {
  return {
    abnormal_event_id: eventId,
    machine_id: '1',
    reason: '同一个故障原因',
    create_time: 1791021600,
    update_time: 1791021600,
    handling_status: AbnormalHandlingStatus.PENDING,
    cycle_id: null,
    event_type: null,
    event_id: null,
    detail: null,
    frequency_meter_serial: null,
    frequency_value_hz: null,
    capacity: null,
    occupied: null,
  }
}

function startNotifications() {
  const scope = effectScope()
  scopes.push(scope)
  return scope.run(useAbnormalNotifications)!
}

function publishChange(revision: number, eventId: number) {
  runtime.value = {
    ...runtime.value!,
    sequence: runtime.value!.sequence + 1,
    abnormal_events_revision: revision,
    abnormal_events_latest_id: eventId,
  }
}

beforeEach(() => {
  vi.mocked(api).mockReset()
  vi.mocked(api).mockResolvedValue({ events: [createEvent(5)], total: 12 })
  connection.value = 'connected'
  runtime.value = {
    status: 'stopped',
    running: false,
    failure: '',
    failure_summary: '',
    cleanup_failed: false,
    started_at: null,
    sequence: 1,
    machines: [],
    cycles: [],
    abnormal_events_revision: 9,
    abnormal_events_latest_id: 5,
  }
  abnormalEventsHandlingChange.value = 0
})

afterEach(() => {
  scopes.splice(0).forEach((scope) => scope.stop())
})

describe('待处理异常同步', () => {
  it('首次读取历史建立静默基线，使用服务端总数，普通快照和停止不触发查询', async () => {
    const notifications = startNotifications()
    await flushPromises()
    expect(api).toHaveBeenCalledWith(
      '/abnormal-events?handling_status=pending&page=1&page_size=5',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    expect(notifications.total.value).toBe(12)
    expect(notifications.events.value).toHaveLength(1)
    expect(notifications.visible.value).toBe(false)

    // 监测状态和故障原因变化不生成数据库之外的异常。
    runtime.value = { ...runtime.value!, status: 'failed', failure: '未成功入库的故障' }
    runtime.value = { ...runtime.value!, status: 'stopped', sequence: 3 }
    await flushPromises()
    expect(api).toHaveBeenCalledTimes(1)
    expect(notifications.total.value).toBe(12)
  })

  it('不同编号的同原因异常连续合并，手动关闭后只有新编号再次展开', async () => {
    const notifications = startNotifications()
    await flushPromises()
    vi.mocked(api).mockResolvedValue({ events: [createEvent(7), createEvent(6)], total: 14 })
    publishChange(11, 7)
    await flushPromises()
    expect(notifications.visible.value).toBe(true)
    expect(notifications.events.value.map((event) => event.abnormal_event_id)).toEqual([7, 6])

    // 已打开时更新同一个浮层，关闭后旧编号不重复提醒。
    publishChange(12, 8)
    await flushPromises()
    expect(notifications.visible.value).toBe(true)
    notifications.visible.value = false
    publishChange(13, 8)
    await flushPromises()
    expect(notifications.visible.value).toBe(false)
    publishChange(14, 9)
    await flushPromises()
    expect(notifications.visible.value).toBe(true)
  })

  it('人工处理立即查询并移除记录，恢复从未展示的历史待处理也不自动展开', async () => {
    const notifications = startNotifications()
    await flushPromises()
    vi.mocked(api).mockResolvedValue({ events: [], total: 0 })
    abnormalEventsHandlingChange.value++
    await flushPromises()
    expect(notifications.total.value).toBe(0)
    expect(notifications.events.value).toEqual([])

    // 历史记录可能不在原来五条中，编号不作为本次新增编号。
    vi.mocked(api).mockResolvedValue({ events: [createEvent(100)], total: 1 })
    publishChange(10, 5)
    await flushPromises()
    expect(notifications.events.value[0]!.abnormal_event_id).toBe(100)
    expect(notifications.visible.value).toBe(false)
    expect(runtime.value!.status).toBe('stopped')
  })

  it('重连补查列表，旧事件不重弹，断线期间新事件展开，重新打开软件静默', async () => {
    const notifications = startNotifications()
    await flushPromises()
    connection.value = 'reconnecting'
    connection.value = 'connected'
    await flushPromises()
    expect(api).toHaveBeenCalledTimes(2)
    expect(notifications.visible.value).toBe(false)

    // 断线期间发生新增，恢复后仍能与已知编号比较。
    connection.value = 'reconnecting'
    publishChange(11, 7)
    expect(api).toHaveBeenCalledTimes(2)
    connection.value = 'connected'
    await flushPromises()
    expect(notifications.visible.value).toBe(true)
    notifications.visible.value = false
    connection.value = 'closed'
    publishChange(12, 8)
    connection.value = 'connected'
    await flushPromises()
    expect(notifications.visible.value).toBe(false)
  })

  it('连续版本请求乱序时旧响应不能覆盖最新列表或再次弹出', async () => {
    const notifications = startNotifications()
    await flushPromises()
    let finishOldRequest!: (value: unknown) => void
    vi.mocked(api).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishOldRequest = resolve
        }),
    )
    publishChange(10, 6)
    const oldSignal = vi.mocked(api).mock.calls.at(-1)![1]!.signal!
    vi.mocked(api).mockResolvedValue({ events: [createEvent(7)], total: 1 })
    publishChange(11, 7)
    await flushPromises()
    expect(oldSignal.aborted).toBe(true)
    notifications.visible.value = false

    // 模拟已中止的旧网络请求仍然返回。
    finishOldRequest({ events: [createEvent(6)], total: 99 })
    await flushPromises()
    expect(notifications.total.value).toBe(1)
    expect(notifications.events.value[0]!.abnormal_event_id).toBe(7)
    expect(notifications.visible.value).toBe(false)
  })

  it('查询失败保留有效数据和新事件提醒机会，手动重试成功后恢复', async () => {
    const notifications = startNotifications()
    await flushPromises()
    vi.mocked(api).mockRejectedValueOnce(new Error('读取超时'))
    publishChange(10, 6)
    await flushPromises()
    expect(notifications.error.value).toBe('读取超时')
    expect(notifications.total.value).toBe(12)
    expect(notifications.events.value[0]!.abnormal_event_id).toBe(5)
    expect(notifications.visible.value).toBe(false)
    vi.mocked(api).mockResolvedValue({ events: [createEvent(6)], total: 13 })
    await notifications.refresh()
    expect(notifications.error.value).toBe('')
    expect(notifications.total.value).toBe(13)
    expect(notifications.visible.value).toBe(true)
  })

  it('首次基线查询未完成时的新版本仍会提醒，断线使请求失效', async () => {
    let finishBaseline!: (value: unknown) => void
    vi.mocked(api).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishBaseline = resolve
        }),
    )
    const notifications = startNotifications()
    publishChange(10, 6)
    await flushPromises()
    expect(notifications.visible.value).toBe(true)
    finishBaseline({ events: [], total: 0 })
    await flushPromises()
    expect(notifications.total.value).toBe(12)

    // 网络断开后旧结果不能覆盖上次有效状态。
    let finishDisconnected!: (value: unknown) => void
    vi.mocked(api).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishDisconnected = resolve
        }),
    )
    publishChange(11, 7)
    connection.value = 'reconnecting'
    finishDisconnected({ events: [], total: 0 })
    await flushPromises()
    expect(notifications.total.value).toBe(12)
  })
})
