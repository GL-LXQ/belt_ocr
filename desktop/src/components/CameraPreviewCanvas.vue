<script setup lang="ts">
import { computed, ref, watch, watchPostEffect } from 'vue'
import type { CameraRegion, CameraSize } from '../lib/cameraDebug'

const props = defineProps<{
  image: ImageBitmap | null
  size: CameraSize
  roi: CameraRegion | null
  grid: boolean
  locked: boolean
}>()
const emit = defineEmits<{ select: [CameraRegion | null] }>()
const canvas = ref<HTMLCanvasElement>()
const detail = ref<HTMLCanvasElement>()

// 记住按下鼠标前的选框，拖动太小时可以还原。
let drag: { start: CameraSize; original: CameraRegion | null; changed: boolean } | null = null

// 把原图坐标换成百分比，让绿色选框跟着画布一起缩放。
const regionStyle = computed(() => {
  if (!props.roi) return {}
  const [left, top, width, height] = props.roi
  return {
    left: `${(100 * left) / props.size[0]}%`,
    top: `${(100 * top) / props.size[1]}%`,
    width: `${(100 * width) / props.size[0]}%`,
    height: `${(100 * height) / props.size[1]}%`,
  }
})

// 更新主画布上显示的图片。
watch(
  [canvas, () => props.image],
  ([surface, image], [, previous]) => {
    if (!surface) return

    // 关闭预览后图片变为空，擦掉上一张留下的像素。
    if (image) surface.getContext('2d')?.drawImage(image, 0, 0)
    else if (previous) surface.getContext('2d')?.clearRect(0, 0, surface.width, surface.height)
  },
  { flush: 'post' },
)

// 从原图截出选框里的细节。
watchPostEffect(() => {
  if (!props.image || !props.roi || !detail.value) return
  const context = detail.value.getContext('2d')
  if (!context) return

  // 放大时保留像素边缘，方便看清表屏上的点阵。
  context.imageSmoothingEnabled = false

  // 把原图中的选区画满右侧或下方的特写画布。
  const [left, top, width, height] = props.roi
  context.drawImage(props.image, left, top, width, height, 0, 0, width, height)
})

/** 将鼠标在画布上的落点换算成原图中的像素坐标。 */
function getPoint(event: PointerEvent): CameraSize {
  const rect = canvas.value!.getBoundingClientRect()

  // 鼠标拖出画布时，取离它最近的画面边缘。
  return [
    Math.max(
      0,
      Math.min(
        props.size[0],
        Math.round(((event.clientX - rect.left) * props.size[0]) / rect.width),
      ),
    ),
    Math.max(
      0,
      Math.min(
        props.size[1],
        Math.round(((event.clientY - rect.top) * props.size[1]) / rect.height),
      ),
    ),
  ]
}

/** 从左键按下的位置开始画选框。 */
function startSelection(event: PointerEvent) {
  if (event.button !== 0 || props.locked || !props.image) return
  event.preventDefault()
  drag = { start: getPoint(event), original: props.roi, changed: false }

  // 鼠标移出画布后，画布仍能收到松开按键的通知。
  canvas.value?.setPointerCapture?.(event.pointerId)
}

/**
 * 按当前鼠标位置更新选框。
 *
 * Args:
 *   event: 本次移动或松开鼠标时的位置。
 * Returns:
 *   无返回值。通过 select 把选框传给页面的四个数字框。
 */
function updateSelection(event: PointerEvent) {
  if (!drag || props.locked) return

  // 按原图像素量出从起点到当前位置的宽和高。
  const [startX, startY] = drag.start
  const [endX, endY] = getPoint(event)
  const width = Math.abs(endX - startX)
  const height = Math.abs(endY - startY)

  // 任一边不足四个原图像素时保留原选框。
  if (width < 4 || height < 4) {
    if (drag.changed) emit('select', drag.original)
    drag.changed = false
    return
  }

  // 用两点中较小的坐标作左上角，反向拖动也能画框。
  drag.changed = true
  emit('select', [Math.min(startX, endX), Math.min(startY, endY), width, height])
}

/** 用松开鼠标时的位置定下选框。 */
function finishSelection(event: PointerEvent) {
  updateSelection(event)
  drag = null
}
</script>

<template>
  <div class="camera-images">
    <div class="camera-screen">
      <canvas
        ref="canvas"
        aria-label="频率相机预览，拖动框选 ROI"
        :width="size[0]"
        :height="size[1]"
        @pointerdown="startSelection"
        @pointermove="updateSelection"
        @pointerup="finishSelection"
        @pointercancel="drag = null"
        @lostpointercapture="drag = null"
      />

      <span v-if="!image" class="screen-empty">尚未开始预览</span>

      <!-- 网格和绿框单独盖在画布上，保存的原图里没有这些标记。 -->
      <div v-if="grid && image" class="reference-grid" aria-label="水平参考线"></div>
      <div v-if="roi && image" class="region-box" :style="regionStyle"></div>
      <span v-if="image" class="frame-label"
        >{{ size.join('×') }} · {{ roi ? 'ROI 区域 [' + roi.join(', ') + ']' : '全幅' }}</span
      >
    </div>
    <figure v-if="roi && image" class="roi-detail">
      <figcaption>ROI 放大特写</figcaption>
      <div class="detail-scroll">
        <canvas
          ref="detail"
          :width="roi[2]"
          :height="roi[3]"
          :style="{ width: roi[2] * 3 + 'px' }"
          aria-label="ROI 像素特写"
        />
      </div>
    </figure>
  </div>
</template>

<style scoped>
.camera-images {
  min-width: 0;
}
.camera-screen {
  position: relative;
  background: #182431;
  overflow: hidden;
  border-radius: 7px;
}
.camera-screen canvas {
  display: block;
  width: 100%;
  height: auto;
  touch-action: none;
  cursor: crosshair;
}
.screen-empty {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  color: #d0dbe5;
  pointer-events: none;
}

/* 让鼠标穿过这些标记，落在下面可以拖选的画布上。 */
.reference-grid,
.region-box,
.frame-label {
  position: absolute;
  pointer-events: none;
}
.reference-grid {
  inset: 0;
  background: repeating-linear-gradient(
    to bottom,
    transparent 0 calc(12.5% - 1px),
    #b3e7ffaa calc(12.5% - 1px) 12.5%
  );
}
.region-box {
  border: 2px solid #57efb5;
  box-shadow: inset 0 0 0 1px #112d29;
  box-sizing: border-box;
}
.frame-label {
  bottom: 8px;
  left: 8px;
  background: #102335df;
  color: white;
  border-radius: 4px;
  padding: 3px 7px;
  font-variant-numeric: tabular-nums;
}
.roi-detail {
  margin: 12px 0 0;
}
.roi-detail figcaption {
  font-weight: 600;
  margin-bottom: 5px;
}
.detail-scroll {
  overflow: auto;
  max-height: 230px;
  background: #182431;
  border-radius: 5px;
}

/* 把特写里的每个像素放大成清楚的小方块。 */
.detail-scroll canvas {
  display: block;
  max-width: none;
  image-rendering: pixelated;
}
</style>
