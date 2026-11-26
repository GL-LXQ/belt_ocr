import { computed, ref, watch } from 'vue'
import { api } from '../lib/api'
import type { AbnormalEvent } from '../lib/types'
import { connection, runtime } from './useRuntime'
import { useRequest } from './useRequest'

// 人工处理成功后立即刷新共享提醒，不等待 SSE 到达。
export const abnormalEventsHandlingChange = ref(0)

/**
 * 按完整快照同步待处理异常，保留首次连接基线和已经提醒的事件编号。
 * Args: 无；使用共享运行快照与连接状态。
 * Returns: 待处理列表、总数、同步状态、气泡开关和手动刷新入口。
 */
export function useAbnormalNotifications() {
  const request = useRequest<{
    events: AbnormalEvent[]
    total: number
    latest_event_id: number
    has_new_pending_events: boolean
  }>()
  const visible = ref(false)
  let notifiedEventId: number | null = null
  let previousRevision = 0

  async function refresh() {
    // 只接收最后一次查询结果，查询失败时保留上次有效数量和记录。
    const result = await request.run((signal) =>
      api(
        `/abnormal-events?handling_status=pending&page=1&page_size=5&after_event_id=${notifiedEventId ?? 0}`,
        { signal },
      ),
    )
    if (!result) return

    // 首次成功查询建立全库历史基线，后续只提醒数据库确认的新待处理记录。
    if (result.total === 0) visible.value = false
    else if (notifiedEventId !== null && result.has_new_pending_events) visible.value = true
    notifiedEventId = result.latest_event_id
  }

  // 重连重新查询；普通运行快照不查询异常，断线取消尚未完成的读取。
  watch(
    [connection, () => (runtime.value ? (runtime.value.abnormal_events_revision ?? 0) : null)],
    ([state, revision], previous) => {
      if (connection.value !== 'connected') {
        if (state !== previous[0]) request.cancel()
        if (connection.value === 'closed') notifiedEventId = null
        return
      }
      // 后端版本回退时重新建立基线，监测启停不清除已有基线。
      if (revision !== null && revision < previousRevision) notifiedEventId = null
      previousRevision = revision ?? 0
      void refresh()
    },
    { immediate: true, flush: 'sync' },
  )

  // 人工保存成功独立通过 HTTP 同步，基线只取本次数据库结果。
  watch(abnormalEventsHandlingChange, () => void refresh(), {
    flush: 'sync',
  })

  return {
    visible,
    events: computed(() => request.data.value?.events ?? []),
    total: computed(() => request.data.value?.total ?? 0),
    loading: request.loading,
    error: request.error,
    refresh,
  }
}
