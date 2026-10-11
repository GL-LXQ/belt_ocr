<script setup lang="ts">
import { ElDialog } from 'element-plus'
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import {
  ArrowLeft,
  ArrowRight,
  FolderOpened,
  ZoomIn,
  ZoomOut,
  RefreshRight,
  Picture,
} from '@element-plus/icons-vue'
import { api, errorText } from '../lib/api'
import type { EvidencePage } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import AuthenticatedImage from './AuthenticatedImage.vue'
import StatePanel from './StatePanel.vue'
const props = withDefaults(
  defineProps<{
    cycleId: string
    active?: boolean
    compact?: boolean
    selectable?: boolean
    selectedImageIds?: string[]
  }>(),
  { active: true, compact: false },
)
const emit = defineEmits<{
  'update:selectedImageIds': [imageIds: string[]]
  status: [status: { count: number | null; state: string }]
}>()
const request = useRequest<EvidencePage>()
const { data, loading, error } = request
const page = ref(1)
const selected = ref(0)
const zoom = ref(1)
const folderError = ref('')
const expanded = ref(false)
const viewActive = ref(true)
let folderSequence = 0
const currentImage = computed(() => data.value?.images[selected.value])
const native = isTauri()
const stateMessages: Record<string, string> = {
  no_jpg: '证据目录中没有 JPG / JPEG 图片',
  missing_directory: '证据目录不存在',
  access_denied: '没有读取证据目录的权限',
  read_error: '证据目录读取失败',
}
/**
 * 分页读取当前周期的证据文件名。
 * Args: target: 页码；index: 页内位置，-1 表示最后一张。
 * Returns: Promise<void>；仅当前请求更新列表。
 */
async function load(target = page.value, index = 0) {
  // 检查当前预览是否可用，并设置目标页和图片位置。
  if (!props.active || !viewActive.value || !props.cycleId) return
  page.value = target
  selected.value = index
  zoom.value = 1
  emit('status', { count: null, state: '' })
  // 清空旧列表后读取新页，过期请求不会更新当前预览。
  const result = await request.run(
    (signal) =>
      api<EvidencePage>(
        `/records/${encodeURIComponent(props.cycleId)}/evidence?page=${target}&page_size=24`,
        { signal },
      ),
    true,
  )
  if (result) emit('status', { count: result.count, state: result.state })
  // 向前跨页时选中上一页最后一张图片。
  if (result && index < 0) selected.value = Math.max(0, result.images.length - 1)
}
/**
 * 切换图片是否作为长期留存证据。
 * Args: imageId: 证据图片编号。
 * Returns: undefined // 向父页面发送新的留存编号集合
 */
function toggleImage(imageId: string) {
  if (!props.selectable || !props.active || !viewActive.value) return
  const imageIds = new Set(props.selectedImageIds ?? [])
  if (imageIds.has(imageId)) imageIds.delete(imageId)
  else imageIds.add(imageId)
  emit('update:selectedImageIds', [...imageIds])
}
/** 返回图片是否已被人工标记为长期留存。 */
function isImageSelected(imageId: string) {
  return (props.selectedImageIds ?? []).includes(imageId)
}
/**
 * 切换图片并在边界读取相邻分页。
 * Args: direction: -1 为上一张，1 为下一张。
 * Returns: Promise<void>；更新页码或当前图片。
 */
async function move(direction: number) {
  if (!props.active || !viewActive.value || !data.value || loading.value) return
  const next = selected.value + direction
  if (next < 0 && page.value > 1) await load(page.value - 1, -1)
  else if (next >= data.value.images.length && page.value < data.value.total_pages)
    await load(page.value + 1)
  else if (next >= 0 && next < data.value.images.length) {
    selected.value = next
    zoom.value = 1
  }
}
/**
 * 请求桌面按周期标识打开证据目录。
 * Args: 无。
 * Returns: Promise<void>；失败时显示 folderError。
 */
async function openFolder() {
  if (!props.active || !viewActive.value || !props.cycleId) return
  const current = ++folderSequence
  folderError.value = ''
  try {
    await invoke('open_evidence_folder', { cycleId: props.cycleId })
  } catch (failure) {
    if (current === folderSequence) folderError.value = errorText(failure)
  }
}
/**
 * 将点击的缩略图作为大图弹窗的当前图片。
 * Args:
 *   index: 当前页内的图片位置。
 * Returns:
 *   undefined // 弹窗显示所选图片，缩放恢复为 100%
 */
function expandImage(index: number) {
  if (!props.active || !viewActive.value || loading.value) return
  selected.value = index
  zoom.value = 1
  expanded.value = true
}
/**
 * 关闭大图弹窗，并将预览恢复到第一页。
 * Args:
 *   open: 弹窗请求的新开关状态。
 * Returns:
 *   undefined // 弹窗关闭，分页读取已取消或恢复第一页
 */
function closeExpanded(open: boolean) {
  if (open) return
  expanded.value = false
  request.cancel()
  if (page.value !== 1 || !data.value) void load(1)
}

// 切换周期或显示状态时取消旧请求，重新准备第一页预览。
watch(
  () => [props.cycleId, props.active],
  () => {
    request.cancel()
    folderSequence++
    expanded.value = false
    data.value = null
    emit('status', { count: null, state: '' })
    page.value = 1
    selected.value = 0
    folderError.value = ''
    if (props.active !== false && props.cycleId) void load(1)
  },
  { immediate: true },
)
// 缓存页面离开时关闭浮层，并使未完成的目录操作失效。
onDeactivated(() => {
  viewActive.value = false
  expanded.value = false
  folderSequence++
  folderError.value = ''
  request.cancel()
})
// 返回缓存页面时重新读取第一页缩略图。
onActivated(() => {
  if (!viewActive.value) {
    viewActive.value = true
    void load(1)
  }
})
onBeforeUnmount(() => {
  folderSequence++
  request.cancel()
})
</script>
<template>
  <section v-if="compact" class="evidence-preview" aria-label="证据图片预览">
    <div class="evidence-preview-heading">
      <h3>
        证据图片<span v-if="data?.count != null">（{{ data.count }} 张）</span>
      </h3>
      <div v-if="data?.images.length" class="inline-actions">
        <ElButton
          circle
          aria-label="刷新证据图片预览"
          :disabled="loading || !active || !viewActive"
          @click="load(1)"
        >
          <ElIcon :size="15"><RefreshRight /></ElIcon>
        </ElButton>
        <ElButton
          text
          type="primary"
          class="evidence-view-all"
          :disabled="loading || !active || !viewActive"
          @click="expandImage(0)"
        >
          查看全部
        </ElButton>
      </div>
    </div>
    <div class="evidence-preview-row">
      <div class="evidence-preview-content">
        <StatePanel
          :loading="loading"
          :error="error"
          :empty="Boolean(data && !data.images.length)"
          :title="data ? stateMessages[data.state] || '当前没有证据图片' : ''"
          description="周期记录仍然保留，可刷新列表或检查证据目录。"
          @retry="load(1)"
        />
        <div v-if="data?.images.length && !loading && !error" class="evidence-preview-grid">
          <ElButton
            v-for="(image, index) in data.images.slice(0, 4)"
            :key="image.image_id"
            class="evidence-thumbnail"
            :aria-label="`查看证据图片 ${image.filename}`"
            :title="image.filename"
            @click="expandImage(index)"
          >
            <AuthenticatedImage
              :path="image.thumbnail_url"
              :alt="image.filename"
              :active="active && viewActive"
              :retryable="false"
            />
            <ElCheckbox
              v-if="selectable"
              class="evidence-select-checkbox"
              :model-value="isImageSelected(image.image_id)"
              :aria-label="`保留证据图片 ${image.filename}`"
              @click.stop
              @change="toggleImage(image.image_id)"
            />
          </ElButton>
        </div>
        <ElButton
          text
          type="primary"
          v-if="data && !data.images.length && !loading && !error"
          @click="load(1)"
        >
          刷新图片列表
        </ElButton>
      </div>
      <ElButton
        circle
        v-if="native && data && data.state !== 'missing_directory'"
        class="evidence-folder-button"
        aria-label="打开证据文件夹"
        title="打开证据文件夹"
        :disabled="!active || !viewActive"
        @click="openFolder"
      >
        <ElIcon :size="22"><FolderOpened /></ElIcon>
      </ElButton>
    </div>
    <ElAlert type="error" :closable="false" v-if="folderError" role="alert">{{
      folderError
    }}</ElAlert>
  </section>
  <component
    :is="compact ? ElDialog : 'section'"
    v-bind="
      compact
        ? {
            modelValue: expanded,
            title: '证据图片',
            width: '920px',
            appendToBody: true,
            destroyOnClose: true,
            alignCenter: true,
            class: 'evidence-dialog',
          }
        : { class: 'evidence-viewer', 'aria-label': '证据图片' }
    "
    @update:model-value="closeExpanded"
  >
    <div class="evidence-toolbar">
      <span
        ><ElIcon :size="15"><Picture /></ElIcon
        >{{ data?.count == null ? '图片数量未知' : `现存 ${data.count} 张` }}</span
      >
      <div class="inline-actions">
        <ElButton circle aria-label="刷新图片列表" :disabled="loading" @click="load(1)">
          <ElIcon :size="15"><RefreshRight /></ElIcon></ElButton
        ><ElButton text size="small" v-if="native" @click="openFolder">
          <ElIcon :size="15"><FolderOpened /></ElIcon>打开目录
        </ElButton>
      </div>
    </div>
    <p v-if="!native" class="muted">在桌面应用中可直接打开本地证据目录。</p>
    <ElAlert type="error" :closable="false" v-if="folderError" role="alert">{{
      folderError
    }}</ElAlert>
    <StatePanel
      v-if="!loading && !currentImage"
      :error="error"
      :empty="Boolean(data && !data.images.length)"
      :title="data ? stateMessages[data.state] || '当前没有证据图片' : ''"
      description="周期记录仍然保留，可刷新列表或检查证据目录。"
      @retry="load(1)"
    />
    <div
      v-if="loading || currentImage"
      class="evidence-canvas"
      tabindex="0"
      aria-label="证据图片；使用左右方向键切换"
      :aria-busy="loading"
      @keydown.left.prevent="move(-1)"
      @keydown.right.prevent="move(1)"
    >
      <StatePanel :loading="loading" />
      <div
        v-if="currentImage && !loading && !error"
        class="evidence-zoom"
        :style="{ width: `${zoom * 100}%`, minHeight: `${zoom * 300}px` }"
      >
        <AuthenticatedImage
          :path="currentImage.url"
          :alt="currentImage.filename"
          :active="active && viewActive && (!compact || expanded)"
        />
      </div>
    </div>
    <template v-if="currentImage && !loading && !error">
      <div class="evidence-controls">
        <div class="inline-actions">
          <ElButton
            circle
            aria-label="上一张图片"
            :disabled="page === 1 && selected === 0"
            @click="move(-1)"
          >
            <ElIcon :size="19"><ArrowLeft /></ElIcon></ElButton
          ><span class="mono">{{ (page - 1) * 24 + selected + 1 }} / {{ data?.count }}</span
          ><ElButton
            circle
            aria-label="下一张图片"
            :disabled="page === data?.total_pages && selected === (data?.images.length || 0) - 1"
            @click="move(1)"
          >
            <ElIcon :size="19"><ArrowRight /></ElIcon>
          </ElButton>
        </div>
        <div class="inline-actions">
          <ElButton
            circle
            aria-label="缩小图片"
            :disabled="zoom <= 1"
            @click="zoom = Math.max(1, zoom - 0.25)"
          >
            <ElIcon :size="17"><ZoomOut /></ElIcon></ElButton
          ><span class="mono">{{ Math.round(zoom * 100) }}%</span
          ><ElButton
            circle
            aria-label="放大图片"
            :disabled="zoom >= 3"
            @click="zoom = Math.min(3, zoom + 0.25)"
          >
            <ElIcon :size="17"><ZoomIn /></ElIcon>
          </ElButton>
        </div>
      </div>
      <p class="evidence-filename mono">{{ currentImage.filename }}</p>
      <ElCheckbox
        v-if="selectable"
        class="evidence-current-checkbox"
        :model-value="isImageSelected(currentImage.image_id)"
        :aria-label="`保留当前证据图片 ${currentImage.filename}`"
        @change="toggleImage(currentImage.image_id)"
      >
        保留这张图片
      </ElCheckbox>
      <div class="evidence-file-list" aria-label="当前页图片">
        <ElButton
          v-for="(image, index) in data?.images"
          :key="image.image_id"
          class="evidence-file"
          :class="{ active: selected === index }"
          :aria-pressed="selected === index"
          @click="
            () => {
              selected = index
              zoom = 1
            }
          "
        >
          <ElIcon :size="14"><Picture /></ElIcon><span>{{ image.filename }}</span>
          <ElCheckbox
            v-if="selectable"
            :model-value="isImageSelected(image.image_id)"
            :aria-label="`保留证据图片 ${image.filename}`"
            @click.stop
            @change="toggleImage(image.image_id)"
          />
        </ElButton></div
    ></template>
  </component>
</template>

<style scoped>
/* 证据标题显示总数，右侧提供刷新和全部图片入口。 */
.evidence-preview-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
}
.evidence-preview-heading h3 {
  margin: 0;
  font-size: 13px;
  font-weight: 500;
}
.evidence-preview-heading h3 span {
  color: var(--muted);
  font-size: 12px;
}
/* 证据缩略图保留四列，右侧文件夹按钮垂直居中。 */
.evidence-preview-row {
  display: flex;
  align-items: center;
  gap: 12px;
}
.evidence-preview-content {
  flex: 1;
  min-width: 0;
}
.evidence-preview-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}
.evidence-thumbnail {
  position: relative;
  min-width: 0;
  height: 120px;
  padding: 10px;
  overflow: hidden;
  border: 1px solid #e6ecf3;
  border-radius: 8px;
  background: #f8fafd;
  transition:
    border-color var(--motion-state, 160ms) var(--motion-ease, ease-out),
    background-color var(--motion-state, 160ms) var(--motion-ease, ease-out),
    transform var(--motion-press, 100ms) var(--motion-ease, ease-out);
}
.evidence-select-checkbox {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 1;
  padding: 3px;
  border-radius: 4px;
  background: rgba(255, 255, 255, 0.9);
}
.evidence-current-checkbox {
  display: flex;
  justify-content: center;
  margin: 10px 0;
}

.evidence-thumbnail :deep(.authenticated-image) {
  min-height: 0;
  height: 100%;
}
.evidence-thumbnail :deep(.image-placeholder) {
  min-width: 0;
  min-height: 0;
  padding: 4px;
  overflow-wrap: anywhere;
  font-size: 10px;
}
.evidence-folder-button {
  flex: 0 0 44px;
  width: 44px;
  height: 44px;
  align-self: center;
}
.evidence-preview-content > .el-button.is-text {
  margin-top: 8px;
}
/* 分页请求与图片切换共用固定画布，加载期间不改变画布高度。 */
.evidence-canvas > :deep(.state-panel) {
  min-height: 100%;
  margin: 0;
}
@media (max-width: 680px) {
  .evidence-preview-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
