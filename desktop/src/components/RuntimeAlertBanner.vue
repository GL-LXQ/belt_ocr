<script setup lang="ts">
import { computed, inject } from 'vue'
import { RouterLink, routerKey } from 'vue-router'
import { connection, isRescanRunning, runtime, runtimeError } from '../composables/useRuntime'

const router = inject(routerKey, null)

const props = withDefaults(
  defineProps<{
    dark?: boolean
    showConnectionAlert?: boolean
    showRescanAlert?: boolean
    extraNotices?: string[]
  }>(),
  {
    dark: false,
    showConnectionAlert: true,
    showRescanAlert: true,
    extraNotices: () => [],
  },
)

interface AlertItem {
  key: string
  type: 'error' | 'warning' | 'info'
  role: 'alert' | 'status'
  text: string
  historyLink?: boolean
}

// 统一汇总系统级告警与启用机台的运行警告，普通页和大屏全屏态共用同一口径。
const alerts = computed<AlertItem[]>(() => {
  const items: AlertItem[] = []
  const snapshot = runtime.value

  if (snapshot?.cleanup_failed) {
    items.push({
      key: 'cleanup-failed',
      type: 'error',
      role: 'alert',
      text: '资源释放失败，暂不可重新启动监测，请查看日志并完成资源清理。',
    })
  }

  const rescan = snapshot?.rescan
  if (props.showRescanAlert && rescan) {
    if (rescan.status === 'cleanup_failed') {
      items.push({
        key: 'rescan-cleanup-failed',
        type: 'error',
        role: 'alert',
        text: '重扫资源清理失败，暂不可启动监测。请重启服务。',
      })
    } else if (isRescanRunning(rescan.status)) {
      const progress = rescan.total ? ` 已处理 ${rescan.processed} / ${rescan.total} 条。` : ''
      items.push({
        key: 'rescan-progress',
        type: 'info',
        role: 'status',
        text: `${rescan.message || '重扫进行中。'}${progress} 暂不可启动监测。`,
        historyLink: true,
      })
    }
  }

  const requestError = runtimeError.value.trim()
  if (requestError) {
    items.push({
      key: 'runtime-error',
      type: 'error',
      role: 'alert',
      text: requestError,
    })
  }

  if (snapshot?.status === 'failed') {
    const failureText = (snapshot.failure_summary || snapshot.failure || '').trim()
    if (failureText && failureText !== requestError) {
      items.push({
        key: 'monitoring-failure',
        type: 'error',
        role: 'alert',
        text: `监测故障：${failureText}`,
      })
    }
  }

  if (props.showConnectionAlert && connection.value !== 'connected') {
    items.push({
      key: 'connection-lost',
      type: 'warning',
      role: 'status',
      text: '实时连接中断，当前为最后一次同步状态。重新连接后将自动读取完整快照。',
    })
  }

  if (snapshot?.io_status === 'disconnected') {
    items.push({
      key: 'io-disconnected',
      type: 'error',
      role: 'alert',
      text: 'IO 通信中断，正在重连',
    })
  }

  for (const machine of snapshot?.machines ?? []) {
    const warningText = machine.warning?.trim()
    if (machine.enabled && warningText) {
      items.push({
        key: `machine-warning-${machine.id}`,
        type: 'warning',
        role: 'alert',
        text: `${machine.machine_name}：${warningText}`,
      })
    }
  }

  for (const [index, notice] of props.extraNotices.entries()) {
    const trimmed = notice.trim()
    if (trimmed) {
      items.push({
        key: `notice-${index}`,
        type: 'info',
        role: 'status',
        text: trimmed,
      })
    }
  }

  return items
})
</script>

<template>
  <div
    v-if="alerts.length"
    class="system-alert-stack"
    :class="{ 'is-dark': dark }"
    aria-label="运行状态告警"
  >
    <template v-if="dark">
      <div
        v-for="item in alerts"
        :key="item.key"
        class="dark-alert-pill"
        :class="`is-${item.type}`"
        :role="item.role"
        :data-alert-key="item.key"
      >
        <i class="dark-alert-dot" aria-hidden="true" />
        <span class="dark-alert-text">{{ item.text }}</span>
        <RouterLink v-if="item.historyLink && router" to="/history" class="rescan-history-link"
          >前往历史记录</RouterLink
        >
      </div>
    </template>
    <template v-else>
      <ElAlert
        v-for="item in alerts"
        :key="item.key"
        :type="item.type"
        :closable="false"
        show-icon
        :role="item.role"
        :data-alert-key="item.key"
      >
        <span>{{ item.text }}</span>
        <RouterLink v-if="item.historyLink && router" to="/history" class="rescan-history-link"
          >前往历史记录</RouterLink
        >
      </ElAlert>
    </template>
  </div>
</template>

<style scoped>
.system-alert-stack {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 12px;
  flex: none;
}

.system-alert-stack.is-dark {
  flex-direction: row;
  flex-wrap: wrap;
  gap: 6px 8px;
  margin-bottom: 0;
  pointer-events: auto;
}

.dark-alert-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-height: 28px;
  padding: 4px 11px;
  border-radius: 8px;
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.4;
  box-shadow: 0 6px 18px -6px rgba(0, 0, 0, 0.55);
}

.dark-alert-pill.is-error {
  background: rgba(62, 18, 28, 0.88);
  border: 1px solid rgba(255, 94, 110, 0.58);
  color: #ffc2c8;
}

.dark-alert-pill.is-warning {
  background: rgba(58, 38, 14, 0.88);
  border: 1px solid rgba(244, 161, 60, 0.56);
  color: #ffd89b;
}

.dark-alert-pill.is-info {
  background: rgba(16, 36, 62, 0.84);
  border: 1px solid rgba(108, 198, 255, 0.42);
  color: #bfe4ff;
}

.dark-alert-dot {
  width: 6.5px;
  height: 6.5px;
  border-radius: 50%;
  flex: none;
}

.dark-alert-pill.is-error .dark-alert-dot {
  background: #ff5e6e;
  box-shadow: 0 0 8px rgba(255, 94, 110, 0.85);
}

.dark-alert-pill.is-warning .dark-alert-dot {
  background: #f4a13c;
  box-shadow: 0 0 8px rgba(244, 161, 60, 0.85);
}

.dark-alert-pill.is-info .dark-alert-dot {
  background: #62c6f7;
  box-shadow: 0 0 8px rgba(98, 198, 247, 0.85);
}

.dark-alert-text {
  overflow-wrap: anywhere;
}

.rescan-history-link {
  margin-inline-start: 8px;
  color: inherit;
  font-weight: 600;
  text-decoration: underline;
  text-underline-offset: 2px;
  white-space: nowrap;
}
</style>
