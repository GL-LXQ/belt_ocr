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
  vi.mocked(api).mockResolvedValue(createPage(5, false, [5], 12))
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

function createPage(
  latestEventId: number,
  hasNewPendingEvents: boolean,
  eventIds = [5],
  total = eventIds.length,
) {
  return {
    events: eventIds.map(createEvent),
    total,
    latest_event_id: latestEventId,
    has_new_pending_events: hasNewPendingEvents,
  }
}

describe('待处理异常同步', () => {
  it('首次基线尚未建立时人工同步静默建基线，恢复连接不重复提醒', async () => {
    connection.value = 'reconnecting'
    const notifications = startNotifications()
    vi.mocked(api).mockResolvedValue(createPage(100, true, [100]))
    abnormalEventsHandlingChange.value++
    await flushPromises()
    expect(notifications.total.value).toBe(1)
    expect(notifications.visible.value).toBe(false)

    // 人工查询已经建立数据库基线，恢复连接使用已确认编号。
    vi.mocked(api).mockResolvedValue(createPage(100, false, [100]))
    connection.value = 'connected'
    await flushPromises()
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=100')
    expect(notifications.visible.value).toBe(false)
  })

  it('首次成功查询使用全库编号建立静默基线，徽标使用总数，普通快照不查询', async () => {
    vi.mocked(api).mockResolvedValue(createPage(100, true, [5], 12))
    const notifications = startNotifications()
    await flushPromises()
    expect(api).toHaveBeenCalledWith(
      '/abnormal-events?handling_status=pending&page=1&page_size=5&after_event_id=0',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    expect(notifications.total.value).toBe(12)
    expect(notifications.visible.value).toBe(false)

    // 全库基线包含未展示的已处理历史，恢复待处理不触发新提醒。
    vi.mocked(api).mockResolvedValue(createPage(100, false, [100, 5]))
    publishChange(10, 0)
    await flushPromises()
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=100')
    expect(notifications.visible.value).toBe(false)
    runtime.value = { ...runtime.value!, status: 'failed', failure: '未成功入库的故障' }
    runtime.value = { ...runtime.value!, status: 'stopped' }
    await flushPromises()
    expect(api).toHaveBeenCalledTimes(2)
  })

  it('新增 B 已处理而旧 A 待处理时不展开，恢复 B 待处理也不当成新增', async () => {
    const notifications = startNotifications()
    await flushPromises()
    vi.mocked(api).mockResolvedValue(createPage(6, false, [5]))
    publishChange(11, 6)
    await flushPromises()
    expect(notifications.total.value).toBe(1)
    expect(notifications.visible.value).toBe(false)

    // 已确认的新增编号仍推进，恢复处理状态只刷新列表。
    vi.mocked(api).mockResolvedValue(createPage(6, false, [6, 5]))
    publishChange(12, 6)
    await flushPromises()
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=6')
    expect(notifications.visible.value).toBe(false)
  })

  it('新待处理不在前五条时仍展开，连续新增合并，关闭后旧批次不重弹', async () => {
    const notifications = startNotifications()
    await flushPromises()
    vi.mocked(api).mockResolvedValue(createPage(6, true, [5, 4, 3, 2, 1], 6))
    publishChange(10, 6)
    await flushPromises()
    expect(notifications.visible.value).toBe(true)
    expect(notifications.events.value.map((event) => event.abnormal_event_id)).not.toContain(6)

    // 同文案的新编号继续更新，旧编号状态变化不重弹。
    vi.mocked(api).mockResolvedValue(createPage(7, true, [7, 6, 5]))
    publishChange(11, 7)
    await flushPromises()
    expect(notifications.visible.value).toBe(true)
    notifications.visible.value = false
    vi.mocked(api).mockResolvedValue(createPage(7, false, [7, 6, 5]))
    publishChange(12, 7)
    await flushPromises()
    expect(notifications.visible.value).toBe(false)
  })

  it('SSE 重连期间人工处理立即通过 HTTP 移除记录，恢复待处理不误弹', async () => {
    const notifications = startNotifications()
    await flushPromises()
    connection.value = 'reconnecting'
    vi.mocked(api).mockResolvedValue(createPage(6, false, []))
    abnormalEventsHandlingChange.value++
    await flushPromises()
    expect(api).toHaveBeenCalledTimes(2)
    expect(notifications.total.value).toBe(0)
    expect(notifications.events.value).toEqual([])

    // 恢复断线期间新增后已处理的记录，连接未恢复也同步列表。
    vi.mocked(api).mockResolvedValue(createPage(6, false, [6]))
    abnormalEventsHandlingChange.value++
    await flushPromises()
    expect(notifications.total.value).toBe(1)
    expect(notifications.visible.value).toBe(false)
    connection.value = 'connected'
    await flushPromises()
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=6')
    expect(notifications.visible.value).toBe(false)
  })

  it('重连期间人工刷新失败保留结果，成功查询新待处理可提醒，恢复连接不重弹', async () => {
    const notifications = startNotifications()
    await flushPromises()
    connection.value = 'reconnecting'
    vi.mocked(api).mockRejectedValueOnce(new Error('读取超时'))
    abnormalEventsHandlingChange.value++
    await flushPromises()
    expect(notifications.total.value).toBe(12)
    expect(notifications.error.value).toBe('读取超时')

    // 人工查询依据数据库确认真正新增待处理，并推进已同步编号。
    vi.mocked(api).mockResolvedValue(createPage(7, true, [7]))
    abnormalEventsHandlingChange.value++
    await flushPromises()
    expect(notifications.total.value).toBe(1)
    expect(notifications.visible.value).toBe(true)
    notifications.visible.value = false
    vi.mocked(api).mockResolvedValue(createPage(7, false, [7]))
    publishChange(11, 7)
    connection.value = 'connected'
    await flushPromises()
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=7')
    expect(notifications.visible.value).toBe(false)
    expect(notifications.error.value).toBe('')
  })

  it('重连补查旧事件不重弹，重新连接软件及后端版本回退都静默建立基线', async () => {
    const notifications = startNotifications()
    await flushPromises()
    connection.value = 'reconnecting'
    connection.value = 'connected'
    await flushPromises()
    expect(api).toHaveBeenCalledTimes(2)
    expect(notifications.visible.value).toBe(false)

    // 新软件连接和后端重启均以首次成功查询为历史基线。
    connection.value = 'closed'
    vi.mocked(api).mockResolvedValue(createPage(8, true, [8]))
    publishChange(12, 8)
    connection.value = 'connected'
    await flushPromises()
    expect(notifications.visible.value).toBe(false)
    publishChange(0, 0)
    await flushPromises()
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=0')
    expect(notifications.visible.value).toBe(false)
  })

  it('人工刷新与 SSE 查询乱序时只接受最新响应，过期结果不能推进基线', async () => {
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
    vi.mocked(api).mockResolvedValue(createPage(7, true, [7]))
    abnormalEventsHandlingChange.value++
    await flushPromises()
    expect(oldSignal.aborted).toBe(true)
    notifications.visible.value = false

    // 旧请求即使返回更大的编号，也不能改变列表或下一次查询的基线。
    finishOldRequest(createPage(99, true, [99], 99))
    await flushPromises()
    expect(notifications.total.value).toBe(1)
    expect(notifications.visible.value).toBe(false)
    vi.mocked(api).mockResolvedValue(createPage(7, false, [7]))
    publishChange(11, 7)
    await flushPromises()
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=7')
  })

  it('查询失败保留数据和新增提醒机会，重试成功后恢复', async () => {
    const notifications = startNotifications()
    await flushPromises()
    vi.mocked(api).mockRejectedValueOnce(new Error('读取超时'))
    publishChange(10, 6)
    await flushPromises()
    expect(notifications.error.value).toBe('读取超时')
    expect(notifications.total.value).toBe(12)
    expect(notifications.visible.value).toBe(false)
    vi.mocked(api).mockResolvedValue(createPage(6, true, [6], 13))
    await notifications.refresh()
    expect(notifications.total.value).toBe(13)
    expect(notifications.visible.value).toBe(true)
    expect(vi.mocked(api).mock.calls.at(-1)![0]).toContain('after_event_id=5')
  })

  it('基线查询被新版本取代时以首次有效数据库结果为准，断线后的旧响应失效', async () => {
    let finishBaseline!: (value: unknown) => void
    vi.mocked(api).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishBaseline = resolve
        }),
    )
    const notifications = startNotifications()
    vi.mocked(api).mockResolvedValue(createPage(6, true, [6]))
    publishChange(10, 6)
    await flushPromises()
    expect(notifications.visible.value).toBe(false)
    finishBaseline(createPage(5, true, []))
    await flushPromises()
    expect(notifications.total.value).toBe(1)

    // 断线使尚未完成的自动读取失效，不清空上次有效结果。
    let finishDisconnected!: (value: unknown) => void
    vi.mocked(api).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishDisconnected = resolve
        }),
    )
    publishChange(11, 7)
    connection.value = 'reconnecting'
    finishDisconnected(createPage(7, true, []))
    await flushPromises()
    expect(notifications.total.value).toBe(1)
  })
})

it('累计同一编号只刷新次数，清场后铃铛收起，复发的新编号再次提醒', async () => {
  const notifications = startNotifications()
  await flushPromises()
  vi.mocked(api).mockResolvedValue(createPage(6, true, [6]))
  publishChange(10, 6)
  await flushPromises()
  expect(notifications.visible.value).toBe(true)

  // 同一事件再次发生时，已收起的提醒不重新弹出。
  notifications.visible.value = false
  const repeated = { ...createPage(6, false, [6]), events: [{ ...createEvent(6), occurrence_count: 2 }] }
  vi.mocked(api).mockResolvedValue(repeated)
  publishChange(11, 6)
  await flushPromises()
  expect(notifications.events.value[0].occurrence_count).toBe(2)
  expect(notifications.visible.value).toBe(false)

  // 清场时收起已展开的面板，后续新故障重新触发提醒。
  notifications.visible.value = true
  vi.mocked(api).mockResolvedValue(createPage(6, false, []))
  abnormalEventsHandlingChange.value++
  await flushPromises()
  expect(notifications.total.value).toBe(0)
  expect(notifications.visible.value).toBe(false)
  vi.mocked(api).mockResolvedValue(createPage(7, true, [7]))
  publishChange(12, 7)
  await flushPromises()
  expect(notifications.visible.value).toBe(true)
})
