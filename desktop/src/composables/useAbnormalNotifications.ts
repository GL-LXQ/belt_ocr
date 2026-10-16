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
  const request = useRequest<{ events: AbnormalEvent[]; total: number }>()
  const visible = ref(false)
  let notifiedEventId: number | null = null
  let previousRevision = 0

  async function refresh() {
    if (connection.value !== 'connected' || !runtime.value) return
    const latestEventId = runtime.value.abnormal_events_latest_id ?? 0
    const revision = runtime.value.abnormal_events_revision ?? 0

    // 首次连接或后端版本重置时建立基线，不提醒已有记录。
    if (
      notifiedEventId === null ||
      revision < previousRevision ||
      latestEventId < notifiedEventId
    ) {
      notifiedEventId = latestEventId
    }
    previousRevision = revision

    // 只接收最后一次查询结果，查询失败时保留上次有效数量和记录。
    const result = await request.run((signal) =>
      api('/abnormal-events?handling_status=pending&page=1&page_size=5', { signal }),
    )
    if (!result) return

    // 新增编号才展开气泡，人工恢复待处理状态只刷新列表。
    if (latestEventId > notifiedEventId && result.total > 0) visible.value = true
    notifiedEventId = latestEventId
  }

  // 重连重新查询；普通运行快照不查询异常，断线取消尚未完成的读取。
  watch(
    [
      connection,
      () => (runtime.value ? (runtime.value.abnormal_events_revision ?? 0) : null),
      abnormalEventsHandlingChange,
    ],
    () => {
      if (connection.value !== 'connected') {
        request.cancel()
        if (connection.value === 'closed') notifiedEventId = null
        return
      }
      void refresh()
    },
    { immediate: true, flush: 'sync' },
  )

  return {
    visible,
    events: computed(() => request.data.value?.events ?? []),
    total: computed(() => request.data.value?.total ?? 0),
    loading: request.loading,
    error: request.error,
    refresh,
  }
}
