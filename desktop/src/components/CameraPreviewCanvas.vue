<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Grid, VideoCamera, WarningFilled } from '@element-plus/icons-vue'
import type { MotionBand } from '../lib/beltCameraDebug'
import type { BurstState, CameraRegion, CameraSize } from '../lib/cameraDebug'

const props = defineProps<{
  image: ImageBitmap | null
  size: CameraSize
  roi: CameraRegion | null
  grid: boolean
  locked: boolean
  fps: number | null
  burst: BurstState | null
  monitoring: boolean
  belt?: boolean
  hardwareRoi?: boolean
  motionBand?: MotionBand | null
}>()
const emit = defineEmits<{
  select: [CameraRegion | null, (MotionBand | null)?]
  'update:motion-edge': [0 | 1, number]
  'update:grid': [boolean]
}>()

const canvas = ref<HTMLCanvasElement>()
const selectable = computed(
  () => !!props.image && !props.locked && !props.monitoring && !props.hardwareRoi,
)

// 记住按下鼠标前的选框，拖动太小时可以还原。
let drag: {
  start: CameraSize
  original: CameraRegion | null
  band: MotionBand | null | undefined
  changed: boolean
} | null = null
let motionEdge: 0 | 1 | null = null

// 按实际帧宽高比维持取景框比例，缩放时紧贴画布四边。
const frameStyle = computed(() => ({
  '--cam-aspect': String(props.size[0] / Math.max(1, props.size[1])),
}))

// 把原图坐标换成百分比，让绿框与压暗遮罩跟着画布等比缩放。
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

const bandStyle = computed(() => {
  if (!props.motionBand) return {}
  const [top, bottom] = props.motionBand
  const [left, , width] = props.roi ?? [0, 0, props.size[0]]
  return {
    left: `${(100 * left) / props.size[0]}%`,
    top: `${(100 * top) / props.size[1]}%`,
    width: `${(100 * width) / props.size[0]}%`,
    height: `${(100 * (bottom - top)) / props.size[1]}%`,
  }
})

const liveBadge = computed(() => {
  if (props.burst?.active) {
    return { tone: 'rec', label: `REC · ${props.burst.frame_count} / 600 张` }
  }
  if (props.image) {
    return {
      tone: 'live',
      label: props.fps !== null ? `LIVE · ${props.fps.toFixed(1)} FPS` : 'LIVE',
    }
  }
  if (props.monitoring) {
    return { tone: 'warn', label: '监测占用中' }
  }
  return { tone: 'idle', label: '待机' }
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

/** 以画布边界为基准，将舞台上的指针位置换算成原图像素。 */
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
  if (event.button !== 0 || !selectable.value) return
  event.preventDefault()
  drag = { start: getPoint(event), original: props.roi, band: props.motionBand, changed: false }

  // 拖出舞台后仍用同一个指针完成框选。
  const stage = event.currentTarget as HTMLElement
  stage.setPointerCapture?.(event.pointerId)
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
  if (!drag || !selectable.value) return

  // 按原图像素量出从起点到当前位置的宽和高。
  const [startX, startY] = drag.start
  const [endX, endY] = getPoint(event)
  const width = Math.abs(endX - startX)
  const height = Math.abs(endY - startY)

  // 任一边不足四个原图像素时保留原选框。
  if (width < 4 || height < 4) {
    if (drag.changed) emit('select', drag.original, drag.band)
    drag.changed = false
    return
  }

  // 用两点中较小的坐标作左上角，反向拖动也能画框。
  drag.changed = true
  emit('select', [Math.min(startX, endX), Math.min(startY, endY), width, height], drag.band)
}

/** 用松开鼠标时的位置定下选框。 */
function finishSelection(event: PointerEvent) {
  updateSelection(event)
  drag = null
}

/** 捕获条带边缘的指针，移动时用原图行号更新对应边界。 */
function startBandDrag(event: PointerEvent, edge: 0 | 1) {
  if (event.button !== 0 || !selectable.value) return
  event.preventDefault()
  motionEdge = edge
  const handle = event.currentTarget as HTMLElement
  handle.setPointerCapture?.(event.pointerId)
}

function updateBandDrag(event: PointerEvent) {
  if (motionEdge !== null && selectable.value)
    emit('update:motion-edge', motionEdge, getPoint(event)[1])
}

function finishBandDrag(event: PointerEvent) {
  updateBandDrag(event)
  motionEdge = null
}
</script>

<template>
  <section class="optical-viewport" aria-label="实时取景视口">
    <header class="viewport-hud">
      <div class="hud-left">
        <span class="live-badge" :class="`tone-${liveBadge.tone}`">
          <span class="live-dot" aria-hidden="true" />
          <span class="tnum">{{ liveBadge.label }}</span>
        </span>
      </div>
      <div class="hud-right">
        <button
          type="button"
          class="hud-toggle"
          :class="{ active: grid }"
          :aria-pressed="grid"
          @click="emit('update:grid', !grid)"
        >
          <ElIcon :size="14"><Grid /></ElIcon>
          <span>水平参考线</span>
        </button>
      </div>
    </header>

    <div
      class="optical-stage"
      :class="{ 'is-selectable': selectable }"
      @pointerdown="startSelection"
      @pointermove="updateSelection"
      @pointerup="finishSelection"
      @pointercancel="drag = null"
      @lostpointercapture="drag = null"
    >
      <div class="canvas-frame" :class="{ 'is-idle': !image }" :style="frameStyle">
        <canvas
          ref="canvas"
          :aria-label="
            belt
              ? hardwareRoi
                ? '皮带相机硬件 ROI 预览'
                : '皮带相机预览，拖动框选 ROI'
              : '频率相机预览，拖动框选 ROI'
          "
          :width="size[0]"
          :height="size[1]"
        />

        <!-- 网格和绿框只画在覆盖层，保存的原图里没有这些标记。 -->
        <div v-if="grid && image" class="reference-grid" aria-label="水平参考线" />
        <div v-if="roi && image" class="region-box" :style="regionStyle">
          <span class="region-corner tl" aria-hidden="true" />
          <span class="region-corner tr" aria-hidden="true" />
          <span class="region-corner bl" aria-hidden="true" />
          <span class="region-corner br" aria-hidden="true" />
        </div>
        <div v-if="motionBand && image" class="motion-band" :style="bandStyle" aria-hidden="true">
          <span
            v-for="edge in [0, 1] as const"
            :key="edge"
            class="motion-edge"
            :class="{ 'is-top': edge === 0, 'is-editable': selectable }"
            @pointerdown.stop="startBandDrag($event, edge)"
            @pointermove.stop="updateBandDrag"
            @pointerup.stop="finishBandDrag"
            @pointercancel.stop="motionEdge = null"
            @lostpointercapture.stop="motionEdge = null"
          />
        </div>
      </div>

      <div v-if="!image" class="viewport-empty" :class="{ 'is-warning': monitoring }">
        <span class="empty-icon-ring" aria-hidden="true">
          <ElIcon :size="24">
            <WarningFilled v-if="monitoring" />
            <VideoCamera v-else />
          </ElIcon>
        </span>
        <strong class="screen-empty">
          {{ monitoring ? '监测运行中，请先停止监测' : '尚未开始预览' }}
        </strong>
      </div>
    </div>

    <footer v-if="image" class="viewport-footer">
      <span class="frame-label tnum">
        {{ size.join('×') }} ·
        {{ roi ? 'ROI 区域 [' + roi.join(', ') + ']' : hardwareRoi ? '硬件 ROI' : '全幅' }}
      </span>
    </footer>
  </section>
</template>

<style scoped>
.optical-viewport {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  height: 100%;
  border-radius: 12px;
  border: 1px solid #263347;
  background:
    radial-gradient(ellipse 68% 55% at 50% 45%, rgb(41 72 118 / 16%), transparent 72%), #0b1018;
  box-shadow:
    0 10px 28px rgb(16 28 48 / 16%),
    inset 0 1px 0 rgb(255 255 255 / 5%);
  overflow: hidden;
}

.tnum {
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  font-variant-numeric: tabular-nums;
}

.viewport-hud {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  height: 40px;
  padding: 0 12px;
  background: rgb(15 22 33 / 92%);
  border-bottom: 1px solid rgb(255 255 255 / 7%);
}

.hud-left,
.hud-right {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.live-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 24px;
  padding: 0 9px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.02em;
  border: 1px solid rgb(255 255 255 / 10%);
  background: rgb(255 255 255 / 5%);
  color: #9cb0c9;
}

.live-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentcolor;
}

.live-badge.tone-live {
  color: #5ee7b5;
  background: rgb(41 130 102 / 18%);
  border-color: rgb(94 231 181 / 28%);
}

.live-badge.tone-rec {
  color: #ff8c89;
  background: rgb(182 83 80 / 22%);
  border-color: rgb(255 140 137 / 36%);
}

.live-badge.tone-rec .live-dot {
  animation: rec-pulse 1.1s ease-in-out infinite;
}

.live-badge.tone-warn {
  color: #f3c46b;
  background: rgb(174 121 39 / 20%);
  border-color: rgb(243 196 107 / 32%);
}

.hud-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 26px;
  padding: 0 10px;
  border-radius: 6px;
  border: 1px solid rgb(255 255 255 / 12%);
  background: rgb(255 255 255 / 5%);
  color: #b7c7dc;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color 140ms ease,
    border-color 140ms ease,
    color 140ms ease;
}

.hud-toggle:hover {
  background: rgb(255 255 255 / 10%);
  border-color: rgb(255 255 255 / 22%);
  color: #eef5ff;
}

.hud-toggle.active {
  background: rgb(55 109 202 / 28%);
  border-color: rgb(115 153 218 / 65%);
  color: #dcebff;
}

.optical-stage {
  container-type: size;
  position: relative;
  flex: 1;
  min-height: 0;
  display: grid;
  place-items: center;
  padding: 14px;
  overflow: hidden;
  background-image: radial-gradient(rgb(148 176 214 / 8%) 1px, transparent 1px);
  background-size: 20px 20px;
}

.optical-stage.is-selectable {
  cursor: crosshair;
  touch-action: none;
}

/* 利用容器尺寸单位等比贴合画布，4:3 与 16:9 都能完整铺满不溢出。 */
.canvas-frame {
  position: relative;
  width: min(100cqw, calc(100cqh * var(--cam-aspect)));
  height: min(100cqh, calc(100cqw / var(--cam-aspect)));
  max-width: 100%;
  max-height: 100%;
  background: #0d131d;
  border-radius: 6px;
  overflow: hidden;
  touch-action: inherit;
  box-shadow:
    0 0 0 1px rgb(255 255 255 / 10%),
    0 12px 32px rgb(0 0 0 / 45%);
}

.canvas-frame.is-idle {
  opacity: 0;
  pointer-events: none;
}

.canvas-frame canvas {
  display: block;
  width: 100%;
  height: 100%;
}

/* 辅助标记不拦截舞台框选，只有可编辑的条带手柄接收指针。 */
.reference-grid,
.region-box,
.motion-band {
  position: absolute;
  pointer-events: none;
}

.motion-band {
  border-block: 1px solid #f9c467;
  background: rgb(249 196 103 / 17%);
  box-sizing: border-box;
}

.motion-edge {
  position: absolute;
  inset: auto 0 -5px;
  height: 10px;
}

.motion-edge.is-top {
  inset: -5px 0 auto;
}

.motion-edge.is-editable {
  pointer-events: auto;
  cursor: ns-resize;
  touch-action: none;
}

.reference-grid {
  inset: 0;
  background: repeating-linear-gradient(
    to bottom,
    transparent 0 calc(12.5% - 1px),
    rgb(138 220 255 / 55%) calc(12.5% - 1px) 12.5%
  );
}

.region-box {
  border: 1.5px solid #57efb5;
  box-shadow:
    0 0 0 9999px rgb(5 10 18 / 48%),
    inset 0 0 0 1px rgb(15 44 38 / 85%);
  box-sizing: border-box;
}

.region-corner {
  position: absolute;
  width: 10px;
  height: 10px;
  border-color: #7bf8c8;
  border-style: solid;
  border-width: 0;
}

.region-corner.tl {
  top: -1px;
  left: -1px;
  border-top-width: 2.5px;
  border-left-width: 2.5px;
}

.region-corner.tr {
  top: -1px;
  right: -1px;
  border-top-width: 2.5px;
  border-right-width: 2.5px;
}

.region-corner.bl {
  bottom: -1px;
  left: -1px;
  border-bottom-width: 2.5px;
  border-left-width: 2.5px;
}

.region-corner.br {
  bottom: -1px;
  right: -1px;
  border-bottom-width: 2.5px;
  border-right-width: 2.5px;
}

.viewport-empty {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 24px;
  text-align: center;
  pointer-events: none;
}

.empty-icon-ring {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 54px;
  height: 54px;
  border-radius: 14px;
  border: 1px solid rgb(138 171 218 / 22%);
  background: rgb(255 255 255 / 4%);
  color: #88a4c9;
  box-shadow: inset 0 1px 0 rgb(255 255 255 / 8%);
}

.viewport-empty.is-warning .empty-icon-ring {
  border-color: rgb(243 196 107 / 32%);
  background: rgb(174 121 39 / 14%);
  color: #f3c46b;
}

.screen-empty {
  font-size: 15px;
  font-weight: 600;
  color: #e4edf8;
  letter-spacing: 0.01em;
}

.viewport-empty.is-warning .screen-empty {
  color: #f7d594;
}

.viewport-footer {
  flex: none;
  display: flex;
  align-items: center;
  min-height: 32px;
  padding: 4px 12px;
  background: rgb(12 18 28 / 92%);
  border-top: 1px solid rgb(255 255 255 / 7%);
  font-size: 12px;
}

.frame-label {
  color: #d6e4f5;
  font-weight: 500;
}

@keyframes rec-pulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.35;
  }
}

@media (max-width: 1050px) {
  .optical-stage {
    container-type: normal;
    min-height: 340px;
  }

  .canvas-frame {
    width: 100%;
    height: auto;
    aspect-ratio: var(--cam-aspect);
  }
}

@media (prefers-reduced-motion: reduce) {
  .live-badge.tone-rec .live-dot {
    animation: none;
  }
}
</style>
