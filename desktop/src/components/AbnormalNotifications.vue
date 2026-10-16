<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { Bell, Close } from '@element-plus/icons-vue'
import { useAbnormalNotifications } from '../composables/useAbnormalNotifications'
import { connection, runtime } from '../composables/useRuntime'
import { formatDate } from '../lib/format'

const router = useRouter()
const { visible, events, total, loading, error, refresh } = useAbnormalNotifications()
const machineNames = computed(() =>
  Object.fromEntries(
    (runtime.value?.machines ?? []).map((machine) => [machine.id, machine.machine_name]),
  ),
)

// 关闭气泡后通过记录编号导航，查看操作不修改人工处理状态。
function viewEvents(eventId?: number) {
  visible.value = false
  void router.push({ path: '/abnormal', query: eventId ? { event_id: String(eventId) } : {} })
}
</script>

<template>
  <ElPopover
    v-model:visible="visible"
    trigger="click"
    placement="bottom-end"
    strategy="fixed"
    :width="360"
    :popper-options="{
      modifiers: [
        { name: 'preventOverflow', options: { padding: 12, tether: false, altAxis: true } },
        { name: 'computeStyles', options: { adaptive: false } },
      ],
    }"
    popper-class="abnormal-notifications-popover"
    :persistent="false"
  >
    <template #reference>
      <ElBadge :value="String(total)" :hidden="total === 0" class="abnormal-notifications-badge">
        <ElButton
          class="abnormal-notifications-trigger"
          :icon="Bell"
          :aria-expanded="visible"
          :aria-label="`异常提醒，${total} 条待处理${error ? '，同步失败' : ''}`"
          >异常提醒<span v-if="error" class="notification-sync-failed">同步失败</span></ElButton
        >
      </ElBadge>
    </template>
    <div class="notification-heading">
      <strong
        >待处理异常 <span>{{ total }}</span></strong
      >
      <ElButton :icon="Close" text circle aria-label="关闭异常提醒" @click="visible = false" />
    </div>
    <ElAlert v-if="error" type="error" :closable="false" show-icon>
      异常同步失败，保留上次结果。{{ error }}
      <ElButton link type="primary" :loading="loading" @click="refresh()">重试</ElButton>
    </ElAlert>
    <p v-else-if="connection !== 'connected'" role="status">实时连接中断，恢复后同步异常。</p>
    <div class="notification-list" :aria-busy="loading">
      <button
        v-for="event in events"
        :key="event.abnormal_event_id"
        class="notification-event"
        @click="viewEvents(event.abnormal_event_id)"
      >
        <strong>{{ event.reason }}</strong>
        <span>{{
          machineNames[event.machine_id || ''] || (event.machine_id ? `机器 ${event.machine_id}` : '系统')
        }}</span>
        <time>{{ formatDate(event.create_time) }}</time>
      </button>
      <p v-if="!events.length && !error" class="notification-empty">
        {{ loading ? '正在同步异常…' : '暂无待处理异常' }}
      </p>
    </div>
    <ElButton class="notification-view-all" text type="primary" @click="viewEvents()"
      >查看全部异常</ElButton
    >
  </ElPopover>
</template>

<style>
/* 气泡限制在窗口内，较长列表在浮层中滚动。 */
.abnormal-notifications-popover.el-popover {
  max-width: calc(100% - 24px);
  max-height: calc(100dvh - 24px);
  overflow: auto;
  box-sizing: border-box;
  box-shadow: 0 6px 24px rgb(20 35 55 / 12%);
}
.abnormal-notifications-badge {
  flex-shrink: 0;
}
.notification-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.notification-heading strong span {
  color: var(--el-color-danger);
  margin-left: 6px;
}
.notification-list {
  max-height: min(380px, 55dvh);
  overflow-y: auto;
}
/* 每条记录使用完整按钮承载原因、机器和时间。 */
.notification-event {
  display: flex;
  flex-direction: column;
  gap: 5px;
  width: 100%;
  padding: 12px 6px;
  border: 0;
  border-bottom: 1px solid var(--el-border-color-lighter);
  background: white;
  text-align: left;
  font: inherit;
  cursor: pointer;
  overflow-wrap: anywhere;
}
.notification-event:hover,
.notification-event:focus-visible {
  background: var(--el-fill-color-light);
}
.notification-event strong {
  color: var(--el-text-color-primary);
  font-weight: 500;
}
.notification-event span,
.notification-event time,
.notification-empty {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.notification-sync-failed {
  color: var(--el-color-danger);
  margin-left: 6px;
  font-size: 12px;
}
.notification-view-all {
  width: 100%;
  margin-top: 8px;
}
</style>
