<script setup lang="ts">
import { ElDialog } from 'element-plus'
import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  ref,
  watch,
} from 'vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import {
  ArrowLeft,
  ArrowRight,
  FolderOpened,
  FullScreen,
  RefreshRight,
  Select,
  ZoomIn,
  ZoomOut,
  Picture,
} from '@element-plus/icons-vue'
import { api, errorText } from '../lib/api'
import type { EvidenceImage, EvidencePage } from '../lib/types'
import { useRequest } from '../composables/useRequest'
import AuthenticatedImage from './AuthenticatedImage.vue'
import StatePanel from './StatePanel.vue'
const props = withDefaults(
  defineProps<{
    cycleId: string
    active?: boolean
    compact?: boolean
    detail?: boolean
    shortcutsActive?: boolean
    selectable?: boolean
    selectedImageIds?: string[]
  }>(),
  { active: true, compact: false, detail: false, shortcutsActive: true },
)
const emit = defineEmits<{
  'update:selectedImageIds': [imageIds: string[]]
  status: [status: { count: number | null; state: string }]
  'frequency-image': [image: EvidenceImage | null]
}>()
const request = useRequest<EvidencePage>()
const { data, loading, error } = request
const page = ref(1)
const selected = ref(0)
const zoom = ref(1)
const loupeEnabled = ref(false)
const loupeZoom = ref(3)
const loupeVisible = ref(false)
const loupeX = ref(0)
const loupeY = ref(0)
const rotated = ref(false)
const detailCanvasRef = ref<HTMLElement | null>(null)
const loupeCanvasRef = ref<HTMLCanvasElement | null>(null)
const folderError = ref('')
const expanded = ref(false)
const viewActive = ref(true)
let folderSequence = 0
const currentImage = computed(() => data.value?.images[selected.value])
const currentImageSelected = computed(() =>
  Boolean(currentImage.value && isImageSelected(currentImage.value.image_id)),
)
// 详情面板只展示当前页缩略图，每页数量小于完整查看器。
const pageSize = computed(() => (props.detail ? 6 : 24))
const currentNumber = computed(
  () => (page.value - 1) * (data.value?.page_size ?? pageSize.value) + selected.value + 1,
)
const selectedCount = computed(() => props.selectedImageIds?.length ?? 0)
const native = isTauri()
const stateMessages: Record<string, string> = {
  no_images: '证据目录中没有 JPG / JPEG / BMP 图片',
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
  const cycleId = props.cycleId
  if (!props.active || !viewActive.value || !cycleId) return
  page.value = target
  selected.value = index
  zoom.value = 1
  hideLoupe()
  emit('status', { count: null, state: '' })
  emit('frequency-image', null)

  // 清空旧列表后读取新页，过期请求不会更新当前预览。
  const result = await request.run(
    (signal) =>
      api<EvidencePage>(
        `/records/${encodeURIComponent(cycleId)}/evidence?page=${target}&page_size=${pageSize.value}`,
        { signal },
      ),
    true,
  )

  // 只向仍在显示当前结果的详情发送证据状态和截图。
  if (
    !result ||
    data.value !== result ||
    cycleId !== props.cycleId ||
    !props.active ||
    !viewActive.value
  )
    return
  emit('status', { count: result.count, state: result.state })
  emit('frequency-image', result.frequency_image ?? null)

  // 向前跨页时选中上一页最后一张图片。
  if (index < 0) selected.value = Math.max(0, result.images.length - 1)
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
    hideLoupe()
  }
}

// 隐藏悬浮光学镜片。
function hideLoupe() {
  loupeVisible.value = false
}

// 切换精密光学放大镜开关。
function toggleLoupe() {
  loupeEnabled.value = !loupeEnabled.value
  if (!loupeEnabled.value) hideLoupe()
}

// 切换 180 度翻转状态，方便倒置皮带字符正读。
function toggleRotate() {
  rotated.value = !rotated.value
  hideLoupe()
}

// 读取已解码的高清原图并在圆形光学镜片中精确采样绘制。
function drawLoupeAt(clientX: number, clientY: number) {
  if (!props.detail || !loupeEnabled.value || !currentImage.value || loading.value || error.value) {
    hideLoupe()
    return
  }
  const stage = detailCanvasRef.value
  const imgElement = stage?.querySelector<HTMLImageElement>('.evidence-detail-image img')
  if (!stage || !imgElement || !imgElement.naturalWidth || !imgElement.naturalHeight) {
    hideLoupe()
    return
  }

  // 按 object-fit: contain 还原图片真实渲染矩形，避免把留黑区域算进采样范围。
  const box = imgElement.getBoundingClientRect()
  if (box.width <= 0 || box.height <= 0) {
    hideLoupe()
    return
  }
  const fitScale = Math.min(
    box.width / imgElement.naturalWidth,
    box.height / imgElement.naturalHeight,
  )
  const renderedWidth = imgElement.naturalWidth * fitScale
  const renderedHeight = imgElement.naturalHeight * fitScale
  const renderedLeft = box.left + (box.width - renderedWidth) / 2
  const renderedTop = box.top + (box.height - renderedHeight) / 2
  const edgePadding = 24
  const inside =
    renderedWidth > 0 &&
    renderedHeight > 0 &&
    clientX >= renderedLeft - edgePadding &&
    clientX <= renderedLeft + renderedWidth + edgePadding &&
    clientY >= renderedTop - edgePadding &&
    clientY <= renderedTop + renderedHeight + edgePadding
  if (!inside) {
    hideLoupe()
    return
  }

  // 更新镜片悬浮坐标。
  loupeX.value = clientX
  loupeY.value = clientY
  loupeVisible.value = true

  // 按设备像素比初始化镜片画布。
  const canvas = loupeCanvasRef.value
  const context = canvas?.getContext('2d')
  if (!canvas || !context) return
  const lensSize = 180
  const pixelRatio = Math.min(window.devicePixelRatio || 1, 2)
  const targetSize = Math.round(lensSize * pixelRatio)
  if (canvas.width !== targetSize || canvas.height !== targetSize) {
    canvas.width = targetSize
    canvas.height = targetSize
  }

  // 将指针坐标映射回原图像素，等比采样并同步 180 度旋转方向。
  const normX = (clientX - renderedLeft) / renderedWidth
  const normY = (clientY - renderedTop) / renderedHeight
  const sourceCenterX = (rotated.value ? 1 - normX : normX) * imgElement.naturalWidth
  const sourceCenterY = (rotated.value ? 1 - normY : normY) * imgElement.naturalHeight
  const sourceSize = lensSize / loupeZoom.value / fitScale

  context.save()
  context.clearRect(0, 0, targetSize, targetSize)
  context.fillStyle = '#07090d'
  context.fillRect(0, 0, targetSize, targetSize)
  if (rotated.value) {
    context.translate(targetSize / 2, targetSize / 2)
    context.rotate(Math.PI)
    context.translate(-targetSize / 2, -targetSize / 2)
  }
  context.imageSmoothingEnabled = true
  context.imageSmoothingQuality = 'high'
  context.drawImage(
    imgElement,
    sourceCenterX - sourceSize / 2,
    sourceCenterY - sourceSize / 2,
    sourceSize,
    sourceSize,
    0,
    0,
    targetSize,
    targetSize,
  )
  context.restore()
}

// 放大镜开启时响应滚轮步进调节 2.0x 到 5.0x 倍率。
function handleDetailWheel(event: WheelEvent) {
  if (!props.detail || !loupeEnabled.value) return
  event.preventDefault()
  const step = event.deltaY < 0 ? 0.5 : -0.5
  loupeZoom.value = Math.min(5, Math.max(2, Number((loupeZoom.value + step).toFixed(1))))
  drawLoupeAt(event.clientX, event.clientY)
}

// 在详情模式提供 Z（放大镜）与 R（180°翻正）快捷操作，输入框聚焦或组合键时不拦截。
function handleDetailKeydown(event: KeyboardEvent) {
  if (
    !props.detail ||
    !props.active ||
    !props.shortcutsActive ||
    !viewActive.value ||
    expanded.value ||
    event.metaKey ||
    event.ctrlKey ||
    event.altKey
  ) {
    return
  }
  const target = event.target as HTMLElement | null
  if (
    target &&
    (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable)
  ) {
    return
  }
  if (event.key === 'z' || event.key === 'Z') {
    toggleLoupe()
  } else if (event.key === 'r' || event.key === 'R') {
    toggleRotate()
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
 * 关闭大图弹窗，紧凑预览回到第一页，详情面板保留当前分页。
 * Args:
 *   open: 弹窗请求的新开关状态。
 * Returns:
 *   undefined // 弹窗关闭，分页读取已取消或恢复第一页
 */
function closeExpanded(open: boolean) {
  if (open) return
  expanded.value = false
  request.cancel()
  if (props.detail) return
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
    zoom.value = 1
    rotated.value = false
    hideLoupe()
    folderError.value = ''
    if (props.active !== false && props.cycleId) void load(1)
    else emit('frequency-image', null)
  },
  { immediate: true },
)
onMounted(() => {
  if (props.detail) window.addEventListener('keydown', handleDetailKeydown)
})
// 缓存页面离开时关闭浮层，并使未完成的目录操作失效。
onDeactivated(() => {
  viewActive.value = false
  expanded.value = false
  hideLoupe()
  folderSequence++
  folderError.value = ''
  request.cancel()
  emit('frequency-image', null)
})
// 返回缓存页面时重新读取第一页缩略图。
onActivated(() => {
  if (!viewActive.value) {
    viewActive.value = true
    void load(1)
  }
})
onBeforeUnmount(() => {
  viewActive.value = false
  if (props.detail) window.removeEventListener('keydown', handleDetailKeydown)
  hideLoupe()
  folderSequence++
  request.cancel()
  emit('frequency-image', null)
})
</script>
<template>
  <template v-if="!detail">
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
            ><span class="mono">{{ currentNumber }} / {{ data?.count }}</span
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
  <!-- 详情面板采用通栏纯黑光学暗房：顶部悬浮工具条、中央高清看图+放大镜、底部胶片选图。 -->
  <section
    v-else
    class="evidence-preview evidence-viewer evidence-detail-viewer"
    aria-label="证据图片"
  >
    <div class="evidence-darkroom-stage">
      <div class="evidence-darkroom-top">
        <div class="evidence-detail-heading">
          <h3>
            <span class="evidence-detail-title">证据图片</span>
            <small v-if="data?.count != null">（{{ data.count }} 张）</small>
          </h3>
          <span v-if="loading || currentImage" class="evidence-detail-number mono"
            >{{ currentNumber }} / {{ data?.count }}</span
          >
          <span v-if="loupeEnabled && currentImage" class="evidence-loupe-hint mono">
            · 滚轮 {{ loupeZoom.toFixed(1) }}×
          </span>
        </div>

        <div class="evidence-darkroom-actions">
          <div class="evidence-glass-bar">
            <button
              v-if="currentImage && !loading && !error"
              type="button"
              class="evidence-glass-btn"
              :class="{ active: loupeEnabled }"
              :aria-pressed="loupeEnabled"
              aria-label="精密光学放大镜"
              title="精密光学放大镜（快捷键 Z，滚轮调倍率）"
              @click="toggleLoupe"
            >
              <ElIcon :size="13"><ZoomIn /></ElIcon>
              <span>放大镜</span>
            </button>
            <button
              v-if="currentImage && !loading && !error"
              type="button"
              class="evidence-glass-btn"
              :class="{ active: rotated }"
              :aria-pressed="rotated"
              aria-label="翻转 180 度"
              title="翻转 180° 翻正倒置皮带（快捷键 R）"
              @click="toggleRotate"
            >
              <ElIcon :size="13"><RefreshRight /></ElIcon>
              <span class="mono">180°</span>
            </button>
            <span
              v-if="currentImage && !loading && !error"
              class="evidence-glass-sep"
              aria-hidden="true"
            />
            <button
              v-if="currentImage && !loading && !error"
              type="button"
              class="evidence-glass-btn evidence-detail-expand"
              aria-label="放大查看原图"
              title="放大查看原图"
              @click="expandImage(selected)"
            >
              <ElIcon :size="14"><FullScreen /></ElIcon>
            </button>
            <button
              type="button"
              class="evidence-glass-btn"
              aria-label="刷新图片列表"
              title="刷新图片列表"
              :disabled="loading || !active || !viewActive"
              @click="load(1)"
            >
              <ElIcon :size="14"><RefreshRight /></ElIcon>
            </button>
            <button
              v-if="native"
              type="button"
              class="evidence-glass-btn"
              aria-label="打开证据文件夹"
              title="打开证据文件夹"
              :disabled="!active || !viewActive"
              @click="openFolder"
            >
              <ElIcon :size="14"><FolderOpened /></ElIcon>
              <span>目录</span>
            </button>
          </div>
          <slot name="top-extra" />
        </div>
      </div>

      <ElAlert
        type="error"
        :closable="false"
        v-if="folderError"
        class="evidence-darkroom-alert"
        role="alert"
      >
        {{ folderError }}
      </ElAlert>

      <div v-if="!loading && !currentImage" class="evidence-darkroom-empty">
        <StatePanel
          :error="error"
          :empty="Boolean(data && !data.images.length)"
          :title="data ? stateMessages[data.state] || '当前没有证据图片' : ''"
          description="周期记录仍然保留，可刷新列表或检查证据目录。"
          @retry="load(1)"
        />
      </div>

      <div
        v-if="loading || currentImage"
        ref="detailCanvasRef"
        class="evidence-canvas evidence-detail-canvas"
        :class="{
          'loupe-ready': loupeEnabled && Boolean(currentImage) && !loading && !error,
          'loupe-active': loupeVisible,
        }"
        tabindex="0"
        aria-label="证据图片；使用左右方向键切换"
        :aria-busy="loading"
        @keydown.left.prevent="move(-1)"
        @keydown.right.prevent="move(1)"
        @mousemove="drawLoupeAt($event.clientX, $event.clientY)"
        @mouseleave="hideLoupe"
        @wheel="handleDetailWheel"
      >
        <StatePanel :loading="loading" />
        <div
          v-if="currentImage && !loading && !error"
          class="evidence-detail-stage"
          :class="{ 'is-rotated': rotated }"
        >
          <AuthenticatedImage
            class="evidence-detail-image"
            :path="currentImage.url"
            :alt="currentImage.filename"
            :active="active && viewActive"
          />
        </div>
        <ElButton
          circle
          class="evidence-detail-previous"
          aria-label="上一张图片"
          :disabled="page === 1 && selected === 0"
          @click="move(-1)"
        >
          <ElIcon :size="18"><ArrowLeft /></ElIcon>
        </ElButton>
        <ElButton
          circle
          class="evidence-detail-next"
          aria-label="下一张图片"
          :disabled="page === data?.total_pages && selected === (data?.images.length || 0) - 1"
          @click="move(1)"
        >
          <ElIcon :size="18"><ArrowRight /></ElIcon>
        </ElButton>
      </div>
    </div>

    <!-- 底部暗色胶片带：横向缩略图、文件名、翻页与一键留存开关。 -->
    <div v-if="data?.images.length" class="evidence-detail-footer">
      <div class="evidence-detail-thumbnails" aria-label="证据图片缩略图">
        <div
          v-for="(image, index) in data.images"
          :key="image.image_id"
          class="evidence-detail-thumbnail"
          :class="{
            active: selected === index,
            retained: selectable && isImageSelected(image.image_id),
          }"
        >
          <ElButton
            class="evidence-detail-preview"
            :aria-label="`查看证据图片 ${image.filename}`"
            :aria-pressed="selected === index"
            @click="
              () => {
                selected = index
                zoom = 1
                hideLoupe()
              }
            "
          >
            <AuthenticatedImage
              :path="image.thumbnail_url"
              :alt="image.filename"
              :active="active && viewActive"
              :retryable="false"
            />
            <span class="evidence-detail-sequence mono">#{{ (page - 1) * pageSize + index + 1 }}</span>
          </ElButton>
          <ElCheckbox
            v-if="selectable"
            class="evidence-select-checkbox"
            :model-value="isImageSelected(image.image_id)"
            :aria-label="`保留证据图片 ${image.filename}`"
            @change="toggleImage(image.image_id)"
          />
        </div>
      </div>

      <div class="evidence-filmstrip-right">
        <span
          v-if="currentImage && !loading && !error"
          class="evidence-detail-filename mono"
          :title="currentImage.filename"
        >
          {{ currentImage.filename }}
        </span>
        <ElPagination
          v-if="data.total_pages > 1"
          class="evidence-detail-pagination"
          size="small"
          layout="prev, pager, next"
          :current-page="page"
          :page-count="data.total_pages"
          :disabled="loading || !active || !viewActive"
          @current-change="load"
        />
        <span v-if="selectable" class="evidence-detail-selection mono">
          <ElIcon :size="13"><Select /></ElIcon>已选择 {{ selectedCount }} 张
        </span>
        <button
          v-if="selectable && currentImage && !loading && !error"
          type="button"
          class="evidence-detail-keep-btn"
          :class="{ retained: currentImageSelected }"
          :aria-pressed="currentImageSelected"
          :aria-label="`保留当前图片 ${currentImage.filename}`"
          @click="toggleImage(currentImage.image_id)"
        >
          <ElIcon :size="13"><Select /></ElIcon>
          <span>{{ currentImageSelected ? '已保留' : '保留此图' }}</span>
        </button>
      </div>
    </div>

    <Teleport to="body">
      <div
        v-if="detail && loupeEnabled"
        class="evidence-optical-loupe"
        :class="{ visible: loupeVisible }"
        :style="{ left: `${loupeX}px`, top: `${loupeY}px` }"
        aria-hidden="true"
      >
        <canvas ref="loupeCanvasRef" class="evidence-loupe-canvas" />
        <svg class="evidence-loupe-reticle" viewBox="0 0 180 180" fill="none">
          <circle
            cx="90"
            cy="90"
            r="85"
            stroke="rgba(255,255,255,0.16)"
            stroke-width="1"
            stroke-dasharray="2 6"
          />
          <line x1="90" y1="66" x2="90" y2="82" stroke="rgba(147,197,253,0.78)" stroke-width="1" />
          <line x1="90" y1="98" x2="90" y2="114" stroke="rgba(147,197,253,0.78)" stroke-width="1" />
          <line x1="66" y1="90" x2="82" y2="90" stroke="rgba(147,197,253,0.78)" stroke-width="1" />
          <line x1="98" y1="90" x2="114" y2="90" stroke="rgba(147,197,253,0.78)" stroke-width="1" />
          <circle cx="90" cy="90" r="2.2" stroke="rgba(147,197,253,0.9)" stroke-width="1" />
        </svg>
        <span class="evidence-loupe-mag mono">{{ loupeZoom.toFixed(1) }}×</span>
      </div>
    </Teleport>

    <ElDialog
      v-model="expanded"
      append-to-body
      destroy-on-close
      align-center
      width="min(1000px, calc(100vw - 40px))"
      class="evidence-detail-expanded-dialog"
      :title="`证据原图 ${currentNumber} / ${data?.count ?? 0}`"
    >
      <div v-if="currentImage" class="evidence-expanded-image" :class="{ 'is-rotated': rotated }">
        <AuthenticatedImage
          :path="currentImage.url"
          :alt="currentImage.filename"
          :active="active && viewActive && expanded"
        />
      </div>
    </ElDialog>
  </section>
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
/* 详情模式采用通栏纯黑光学暗房，顶部悬浮工具条，底部贴边暗色胶片选图条。 */
.evidence-detail-viewer {
  min-width: 0;
  display: flex;
  flex-direction: column;
  background: var(--mist-darkroom-bg);
  user-select: none;
}
.evidence-darkroom-stage {
  position: relative;
  display: flex;
  flex-direction: column;
  min-height: 290px;
  background: var(--mist-darkroom-bg);
}
.evidence-darkroom-top {
  position: absolute;
  top: 12px;
  left: 16px;
  right: 14px;
  z-index: 6;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  pointer-events: none;
}
.evidence-detail-heading {
  pointer-events: auto;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px;
  border-radius: 8px;
  background: rgb(14 18 26 / 68%);
  border: 1px solid rgb(255 255 255 / 9%);
  color: rgb(226 232 240 / 82%);
  font-size: 12px;
}
.evidence-detail-heading h3 {
  display: inline-flex;
  align-items: center;
  margin: 0;
  color: rgb(226 232 240 / 86%);
  font-size: 12px;
  font-weight: 500;
}
.evidence-detail-heading h3 small {
  color: rgb(148 163 184 / 82%);
  font-weight: 400;
  font-size: 11.5px;
}
.evidence-detail-number {
  color: rgb(241 245 249 / 92%);
  font-size: 12px;
  font-weight: 600;
}
.evidence-loupe-hint {
  color: rgb(147 197 253 / 88%);
  font-size: 11px;
}
.evidence-darkroom-actions {
  pointer-events: auto;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.evidence-glass-bar {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 9px;
  background: rgb(14 18 26 / 78%);
  border: 1px solid rgb(255 255 255 / 11%);
}
.evidence-glass-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  height: 25px;
  min-width: 26px;
  padding: 0 8px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: rgb(226 232 240 / 78%);
  font-size: 11.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition:
    background-color var(--motion-state) ease,
    color var(--motion-state) ease;
}
.evidence-glass-btn:hover:not(:disabled) {
  background: rgb(255 255 255 / 14%);
  color: var(--el-color-white);
}
.evidence-glass-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.evidence-glass-btn.active {
  background: rgb(59 130 246 / 32%);
  color: #93c5fd;
  box-shadow: inset 0 0 0 1px rgb(96 165 250 / 48%);
}
.evidence-glass-sep {
  width: 1px;
  height: 13px;
  margin: 0 3px;
  background: rgb(255 255 255 / 14%);
}
.evidence-darkroom-alert {
  margin: 48px 16px 8px;
}
.evidence-darkroom-empty {
  min-height: 290px;
  display: flex;
  align-items: center;
  justify-content: center;
  padding-top: 36px;
}
.evidence-darkroom-empty :deep(.state-panel) {
  color: rgb(203 213 225 / 78%);
}
.evidence-darkroom-empty :deep(.el-empty__description p),
.evidence-darkroom-empty :deep(.el-result__title p) {
  color: rgb(226 232 240 / 88%);
}
.evidence-detail-viewer .evidence-detail-canvas {
  position: relative;
  height: 310px;
  padding: 40px 52px 8px;
  overflow: hidden;
  border: 0;
  border-radius: 0;
  background: var(--mist-darkroom-bg);
}
.evidence-detail-viewer .evidence-detail-canvas.loupe-ready {
  cursor: crosshair;
}
.evidence-detail-viewer .evidence-detail-canvas.loupe-active {
  cursor: none;
}
.evidence-detail-stage {
  width: 100%;
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: transform 220ms cubic-bezier(0.2, 0.8, 0.2, 1);
}
.evidence-detail-stage.is-rotated {
  transform: rotate(180deg);
}
.evidence-detail-image {
  height: 100%;
  min-height: 0;
}
.evidence-detail-image :deep(img) {
  object-fit: contain;
  user-select: none;
  -webkit-user-drag: none;
}
.evidence-detail-previous,
.evidence-detail-next {
  position: absolute;
  top: 50%;
  transform: translateY(-50%);
  z-index: 4;
  color: rgb(255 255 255 / 78%);
  border: 0;
  background: rgb(255 255 255 / 8%);
}
.evidence-detail-previous:hover:not(:disabled),
.evidence-detail-next:hover:not(:disabled) {
  color: var(--el-color-white);
  background: rgb(255 255 255 / 18%);
}
.evidence-detail-previous {
  left: 12px;
}
.evidence-detail-next {
  right: 12px;
}
/* 底部暗色胶片选图条：缩略图横排，右侧放文件名、分页与一键留存开关。 */
.evidence-detail-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  min-height: 54px;
  padding: 7px 18px;
  background: var(--mist-darkroom-strip);
  border-top: 1px solid var(--mist-darkroom-border);
  flex-wrap: wrap;
}
.evidence-detail-thumbnails {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  overflow-x: auto;
}
.evidence-detail-thumbnail {
  position: relative;
  flex: none;
  width: 68px;
}
.evidence-detail-preview {
  width: 68px;
  height: 38px;
  padding: 0;
  overflow: hidden;
  border: 1.5px solid rgb(255 255 255 / 15%);
  border-radius: 5px;
  background: #000;
}
.evidence-detail-thumbnail.retained .evidence-detail-preview {
  border-color: #10b981;
}
.evidence-detail-thumbnail.active .evidence-detail-preview {
  border-color: var(--el-color-white);
  box-shadow: 0 0 0 1px rgb(255 255 255 / 35%);
}
.evidence-detail-thumbnail.active.retained .evidence-detail-preview {
  border-color: #10b981;
  box-shadow: 0 0 0 2px rgb(16 185 129 / 35%);
}
.evidence-detail-preview :deep(.authenticated-image) {
  min-height: 0;
  width: 100%;
  height: 100%;
}
.evidence-detail-preview :deep(.image-placeholder) {
  min-height: 0;
  padding: 2px;
  font-size: 9px;
  color: rgb(203 213 225 / 72%);
}
.evidence-detail-preview > span {
  min-width: 0;
  width: 100%;
  height: 100%;
}
.evidence-detail-sequence {
  position: absolute;
  left: 4px;
  bottom: 2px;
  color: rgb(255 255 255 / 88%);
  font-size: 10px;
  text-shadow: 0 1px 2px #000;
}
.evidence-detail-thumbnail .evidence-select-checkbox {
  top: 2px;
  right: 2px;
  padding: 0;
  height: 16px;
  background: rgb(0 0 0 / 60%);
  border-radius: 3px;
}
.evidence-filmstrip-right {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  margin-left: auto;
  min-width: 0;
  flex-wrap: wrap;
}
.evidence-detail-filename {
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: rgb(203 213 225 / 60%);
  font-size: 11.5px;
}
.evidence-detail-selection {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: #34d399;
  font-size: 11.5px;
  white-space: nowrap;
}
.evidence-detail-keep-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  flex: none;
  height: 28px;
  padding: 0 11px;
  border-radius: 6px;
  border: 1px solid rgb(255 255 255 / 20%);
  background: rgb(255 255 255 / 7%);
  color: rgb(241 245 249 / 92%);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease,
    color var(--motion-state) ease;
}
.evidence-detail-keep-btn:hover {
  background: rgb(255 255 255 / 15%);
  color: var(--el-color-white);
}
.evidence-detail-keep-btn.retained {
  border-color: #10b981;
  background: #10b981;
  color: var(--el-color-white);
}
.evidence-detail-pagination :deep(button),
.evidence-detail-pagination :deep(.el-pager li) {
  background: transparent;
  color: rgb(203 213 225 / 75%);
}
.evidence-detail-pagination :deep(.el-pager li.is-active) {
  color: var(--el-color-white);
  font-weight: 600;
}
.evidence-expanded-image {
  height: min(70vh, 680px);
  background: var(--mist-darkroom-bg);
}
.evidence-expanded-image :deep(.authenticated-image) {
  height: 100%;
}
.evidence-expanded-image.is-rotated :deep(img) {
  transform: rotate(180deg);
}
/* 悬浮精密圆形光学放大镜（Teleport 到 body，避免被弹窗 overflow 裁切）。 */
:global(.evidence-optical-loupe) {
  position: fixed;
  top: 0;
  left: 0;
  width: 180px;
  height: 180px;
  margin-left: -90px;
  margin-top: -90px;
  border-radius: 50%;
  overflow: hidden;
  pointer-events: none;
  z-index: 4000;
  opacity: 0;
  transform: scale(0.92);
  transition:
    opacity 90ms ease,
    transform 90ms ease;
  background: #07090d;
  box-shadow:
    0 18px 46px rgb(0 0 0 / 68%),
    0 0 0 1.5px rgb(255 255 255 / 28%),
    0 0 0 4px rgb(15 23 42 / 55%),
    inset 0 0 18px rgb(0 0 0 / 50%);
}
:global(.evidence-optical-loupe.visible) {
  opacity: 1;
  transform: scale(1);
}
:global(.evidence-loupe-canvas) {
  width: 100%;
  height: 100%;
  display: block;
}
:global(.evidence-loupe-reticle) {
  position: absolute;
  inset: 0;
  pointer-events: none;
}
:global(.evidence-loupe-mag) {
  position: absolute;
  bottom: 9px;
  left: 50%;
  transform: translateX(-50%);
  padding: 2px 7px;
  border-radius: 999px;
  background: rgb(8 12 20 / 82%);
  border: 1px solid rgb(147 197 253 / 42%);
  color: #93c5fd;
  font-size: 10.5px;
  font-weight: 600;
}
/* 分页请求与图片切换共用固定画布，加载期间不改变画布高度。 */
.evidence-canvas > :deep(.state-panel) {
  min-height: 100%;
  margin: 0;
  color: rgb(203 213 225 / 78%);
}
@media (max-width: 680px) {
  .evidence-preview-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
