<script setup lang="ts">
import { ElMessage } from 'element-plus'
import type { EvidencePage } from '../lib/types'
import StatePanel from './StatePanel.vue'

defineProps<{ data: EvidencePage | null; loading?: boolean; error?: string }>()
defineEmits<{ retry: [] }>()

const stateMessages: Record<string, string> = {
  no_images: '证据目录中没有 JPG / JPEG / BMP 图片',
  missing_directory: '证据目录不存在',
  access_denied: '没有读取证据目录的权限',
  read_error: '证据目录读取失败',
}

/** 复制记录相对于证据根目录的路径。 */
async function copyEvidencePath(path: string) {
  try {
    await navigator.clipboard.writeText(path)
    ElMessage.success('已复制路径')
  } catch {
    ElMessage.error('复制失败，请选中路径后手动复制。')
  }
}
</script>

<template>
  <StatePanel
    :loading="loading"
    :error="error"
    :empty="Boolean(data && !data.images.length)"
    :title="data ? stateMessages[data.state] || '当前没有证据图片' : ''"
    :description="
      data?.state === 'missing_directory'
        ? data.relative_directory
          ? '可按下方相对路径在备份中查找原图。'
          : '周期记录仍可查看，原目录无法换算为当前证据根目录下的相对路径。'
        : '周期记录仍然保留，可刷新列表或检查证据目录。'
    "
    @retry="$emit('retry')"
  >
    <div
      v-if="data?.state === 'missing_directory' && data.relative_directory"
      class="missing-evidence-path"
    >
      <code aria-label="证据相对路径">{{ data.relative_directory }}</code>
      <ElButton size="small" @click="copyEvidencePath(data.relative_directory)">复制路径</ElButton>
    </div>
  </StatePanel>
</template>

<style scoped>
.missing-evidence-path {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: center;
  gap: 8px;
  overflow-wrap: anywhere;
  user-select: text;
}
</style>
