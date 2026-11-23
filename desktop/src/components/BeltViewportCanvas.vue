<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { OcrSlotData } from '../lib/ocrSlots'

interface Props {
  slots: OcrSlotData
  moving: boolean
  showText: boolean
  needsReview: boolean
  hasFailure: boolean
  failureTitle: string
  cycleSeed?: string
}

const props = withDefaults(defineProps<Props>(), {
  cycleSeed: '',
})

const emit = defineEmits<{
  'view-abnormal': []
}>()

const canvasRef = ref<HTMLCanvasElement | null>(null)
const containerRef = ref<HTMLDivElement | null>(null)
const flashFocus = ref(false)
const scanRunning = ref(false)

let rafId = 0
let beltShift = 0
let rubberTile: HTMLCanvasElement | null = null
let resizeObserver: ResizeObserver | null = null

// 生成复用的炭黑橡胶微粒纹理块。
function getRubberTile() {
  if (rubberTile) return rubberTile
  const tile = document.createElement('canvas')
  tile.width = 256
  tile.height = 96
  const ctx = tile.getContext?.('2d')
  if (!ctx) return null

  const imageData = ctx.createImageData(256, 96)
  let seed = 17321
  const nextRand = () => {
    seed = (seed * 16807) % 2147483647
    return (seed - 1) / 2147483646
  }
  for (let y = 0; y < 96; y++) {
    const rib = Math.sin(y * 0.85) * 2.4
    for (let x = 0; x < 256; x++) {
      const idx = (y * 256 + x) * 4
      const val = Math.max(22, Math.min(46, 30 + (nextRand() - 0.5) * 8 + rib))
      imageData.data[idx] = val
      imageData.data[idx + 1] = val + 3
      imageData.data[idx + 2] = val + 8
      imageData.data[idx + 3] = 255
    }
  }
  ctx.putImageData(imageData, 0, 0)
  rubberTile = tile
  return tile
}

// 绘制四角细微取景定位角标。
function drawBrackets(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  len: number,
  color: string,
  lineWidth = 0.95,
) {
  ctx.strokeStyle = color
  ctx.lineWidth = lineWidth
  const arm = Math.min(len, w * 0.35, h * 0.45)
  ctx.beginPath()
  ctx.moveTo(x, y + arm)
  ctx.lineTo(x, y)
  ctx.lineTo(x + arm, y)
  ctx.moveTo(x + w - arm, y)
  ctx.lineTo(x + w, y)
  ctx.lineTo(x + w, y + arm)
  ctx.moveTo(x, y + h - arm)
  ctx.lineTo(x, y + h)
  ctx.lineTo(x + arm, y + h)
  ctx.moveTo(x + w - arm, y + h)
  ctx.lineTo(x + w, y + h)
  ctx.lineTo(x + w, y + h - arm)
  ctx.stroke()
}

// 根据周期标识计算静态皮带纹理偏移量。
function computeSeedOffset(seedText: string) {
  let hash = 0
  for (let i = 0; i < seedText.length; i++) {
    hash = (hash * 31 + seedText.charCodeAt(i)) % 256
  }
  return hash
}

// 绘制深炭黑光学取景腔、仿真皮带滚动纹理及识别字符与绿/黄框。
function drawBelt() {
  const canvas = canvasRef.value
  if (!canvas) return
  const rect = canvas.getBoundingClientRect()
  if (rect.width < 10 || rect.height < 10) return

  const dpr = Math.min(window.devicePixelRatio || 1, 2)
  const cw = Math.round(rect.width * dpr)
  const ch = Math.round(rect.height * dpr)
  if (canvas.width !== cw || canvas.height !== ch) {
    canvas.width = cw
    canvas.height = ch
  }

  const ctx = canvas.getContext?.('2d')
  if (!ctx) return
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)

  const W = rect.width
  const H = rect.height
  ctx.fillStyle = '#171e2b'
  ctx.fillRect(0, 0, W, H)

  const padX = 14
  const beltW = W - padX * 2
  const beltH = Math.round(H * 0.72)
  const beltY = Math.round((H - beltH) / 2)
  drawBrackets(ctx, 8.5, 5.5, W - 17, H - 11, 7, 'rgba(148, 210, 255, 0.34)', 0.9)

  // 绘制皮带本体和表面橡胶纹理。
  ctx.save()
  ctx.beginPath()
  ctx.rect(padX, beltY, beltW, beltH)
  ctx.clip()

  const tile = getRubberTile()
  if (tile) {
    const pattern = ctx.createPattern(tile, 'repeat')
    if (pattern) {
      ctx.save()
      const shiftX = props.moving ? beltShift % 256 : computeSeedOffset(props.cycleSeed)
      ctx.translate(shiftX - 256, 0)
      ctx.fillStyle = pattern
      ctx.fillRect(padX, beltY - 4, beltW + 512, beltH + 8)
      ctx.restore()
    }
  } else {
    ctx.fillStyle = '#1e2636'
    ctx.fillRect(padX, beltY, beltW, beltH)
  }

  const vGrad = ctx.createLinearGradient(0, beltY, 0, beltY + beltH)
  vGrad.addColorStop(0, 'rgba(0, 0, 0, 0.42)')
  vGrad.addColorStop(0.24, 'rgba(255, 255, 255, 0.045)')
  vGrad.addColorStop(0.5, 'rgba(255, 255, 255, 0.075)')
  vGrad.addColorStop(0.8, 'rgba(0, 0, 0, 0.16)')
  vGrad.addColorStop(1, 'rgba(0, 0, 0, 0.48)')
  ctx.fillStyle = vGrad
  ctx.fillRect(padX, beltY, beltW, beltH)

  // 仅当文字最终确定/入库完成且不处于滚动采集中时，在皮带上绘制真实识别文字与框。
  if (props.showText && !props.moving) {
    const groups: { xRatio: number; rows: string[]; amber: boolean }[] = []
    if (props.slots.longText) {
      groups.push({ xRatio: 0.04, rows: [props.slots.longText], amber: false })
    }
    if (props.slots.serials.length) {
      groups.push({ xRatio: 0.41, rows: props.slots.serials.slice(0, 5), amber: false })
    }
    if (props.slots.code3) {
      groups.push({ xRatio: 0.7, rows: [props.slots.code3], amber: false })
    }
    if (props.slots.code2) {
      groups.push({ xRatio: 0.85, rows: [props.slots.code2], amber: props.needsReview })
    }

    const fontPx = Math.max(9, Math.min(13, beltH * 0.16))
    ctx.font = `600 ${fontPx.toFixed(1)}px "JetBrains Mono", monospace`
    ctx.textBaseline = 'middle'
    ctx.textAlign = 'left'

    for (const group of groups) {
      const lx = padX + group.xRatio * beltW
      const step = (beltH - 10) / Math.max(1, group.rows.length)
      group.rows.forEach((text, rowIdx) => {
        const cy = beltY + 5 + step * (rowIdx + 0.5)
        const tw = ctx.measureText(text).width
        const bx = Math.round(lx) + 0.5
        const by = Math.round(cy - fontPx * 0.68) + 0.5
        const bw = Math.round(tw + 7)
        const bh = Math.round(fontPx * 1.36)

        ctx.fillStyle = group.amber ? '#FFE5B4' : 'rgba(246, 250, 255, 0.96)'
        ctx.fillText(text, lx + 3.5, cy)
        drawBrackets(ctx, bx, by, bw, bh, 4, group.amber ? '#F0B342' : '#47D19E', 0.95)
      })
    }
  }
  ctx.restore()

  // 左右边缘暗角和皮带细边线。
  const hVig = ctx.createLinearGradient(padX, 0, padX + beltW, 0)
  hVig.addColorStop(0, 'rgba(23, 30, 43, 0.52)')
  hVig.addColorStop(0.08, 'transparent')
  hVig.addColorStop(0.92, 'transparent')
  hVig.addColorStop(1, 'rgba(23, 30, 43, 0.52)')
  ctx.fillStyle = hVig
  ctx.fillRect(padX, beltY, beltW, beltH)

  ctx.strokeStyle = 'rgba(255, 255, 255, 0.11)'
  ctx.lineWidth = 1
  ctx.strokeRect(padX + 0.5, beltY + 0.5, beltW - 1, beltH - 1)
}

// 采集中持续推进皮带滚动帧。
function runMotionLoop() {
  if (!props.moving) {
    rafId = 0
    return
  }
  beltShift = (beltShift + 6.5) % 256
  drawBelt()
  rafId = requestAnimationFrame(runMotionLoop)
}

// 触发采集中对焦框闪烁与激光扫光。
function triggerScanEffect() {
  flashFocus.value = false
  scanRunning.value = false
  requestAnimationFrame(() => {
    flashFocus.value = true
    scanRunning.value = true
  })
}

watch(
  () => props.moving,
  (isMoving) => {
    if (isMoving) {
      triggerScanEffect()
      if (!rafId) rafId = requestAnimationFrame(runMotionLoop)
    } else {
      if (rafId) {
        cancelAnimationFrame(rafId)
        rafId = 0
      }
      drawBelt()
    }
  },
)

watch(
  () => [props.showText, props.needsReview, props.cycleSeed, props.slots],
  () => drawBelt(),
  { deep: true },
)

onMounted(() => {
  drawBelt()
  if (props.moving && !rafId) {
    triggerScanEffect()
    rafId = requestAnimationFrame(runMotionLoop)
  }
  if (typeof ResizeObserver !== 'undefined' && containerRef.value) {
    resizeObserver = new ResizeObserver(() => drawBelt())
    resizeObserver.observe(containerRef.value)
  }
})

onBeforeUnmount(() => {
  if (rafId) cancelAnimationFrame(rafId)
  resizeObserver?.disconnect()
})
</script>

<template>
  <div ref="containerRef" class="belt-viewport" :class="{ 'is-moving': moving }">
    <canvas ref="canvasRef" class="belt-canvas" aria-label="仿真皮带监测视图" />

    <div class="focus-box" :class="{ flash: flashFocus }" aria-hidden="true">
      <span /><span /><span /><span />
    </div>
    <div class="laser-bar" :class="{ run: scanRunning && moving }" aria-hidden="true" />

    <div v-if="hasFailure" class="fault-mask" role="alert">
      <span class="fault-tag">{{ failureTitle }}</span>
      <button type="button" class="fault-action-btn" @click="emit('view-abnormal')">
        查看异常 →
      </button>
    </div>
  </div>
</template>

<style scoped>
.belt-viewport {
  position: relative;
  width: 100%;
  height: 100%;
  border-radius: 8px;
  background: #171e2b;
  border: 1px solid #253042;
  box-shadow: inset 0 2px 8px rgb(0 0 0 / 35%);
  overflow: hidden;
}

.belt-viewport::after {
  content: '';
  position: absolute;
  inset: 0;
  pointer-events: none;
  z-index: 4;
  background: linear-gradient(
    118deg,
    rgb(184 240 255 / 4%) 0%,
    transparent 28%,
    transparent 82%,
    rgb(98 198 247 / 3%) 100%
  );
}

.belt-canvas {
  width: 100%;
  height: 100%;
  display: block;
}

.focus-box {
  position: absolute;
  left: 50%;
  top: 50%;
  width: 104px;
  height: 48px;
  transform: translate(-50%, -50%) scale(1.42);
  opacity: 0;
  pointer-events: none;
  z-index: 6;
}

.focus-box.flash {
  animation: focusPop 380ms cubic-bezier(0.16, 1, 0.3, 1);
}

@keyframes focusPop {
  0% {
    transform: translate(-50%, -50%) scale(1.42);
    opacity: 0;
  }
  35% {
    transform: translate(-50%, -50%) scale(1);
    opacity: 1;
  }
  100% {
    transform: translate(-50%, -50%) scale(0.95);
    opacity: 0;
  }
}

.focus-box span {
  position: absolute;
  width: 10px;
  height: 10px;
  border-color: #b8f0ff;
  border-style: solid;
  filter: drop-shadow(0 0 4px rgb(98 198 247 / 80%));
}

.focus-box span:nth-child(1) {
  top: 0;
  left: 0;
  border-width: 1.5px 0 0 1.5px;
}

.focus-box span:nth-child(2) {
  top: 0;
  right: 0;
  border-width: 1.5px 1.5px 0 0;
}

.focus-box span:nth-child(3) {
  bottom: 0;
  left: 0;
  border-width: 0 0 1.5px 1.5px;
}

.focus-box span:nth-child(4) {
  bottom: 0;
  right: 0;
  border-width: 0 1.5px 1.5px 0;
}

.laser-bar {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 34px;
  left: -38px;
  background: linear-gradient(
    90deg,
    transparent,
    rgb(98 198 247 / 22%) 68%,
    rgb(205 248 255 / 92%) 94%,
    transparent
  );
  pointer-events: none;
  z-index: 5;
  opacity: 0;
}

.laser-bar.run {
  animation: laserLoop 1.15s cubic-bezier(0.4, 0, 0.2, 1) infinite;
}

@keyframes laserLoop {
  0% {
    left: -38px;
    opacity: 0.95;
  }
  100% {
    left: 104%;
    opacity: 0;
  }
}

.fault-mask {
  position: absolute;
  inset: 0;
  z-index: 10;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  background: repeating-linear-gradient(
    -45deg,
    rgb(224 99 107 / 13%),
    rgb(224 99 107 / 13%) 7px,
    rgb(17 23 34 / 88%) 7px,
    rgb(17 23 34 / 88%) 15px
  );
  backdrop-filter: blur(1.5px);
}

.fault-tag {
  padding: 3px 10px;
  border-radius: 4px;
  background: rgb(46 18 24 / 96%);
  border: 1px solid rgb(224 99 107 / 60%);
  color: #ffb3b9;
  font-size: 11.5px;
  font-weight: 600;
}

.fault-action-btn {
  height: 26px;
  padding: 0 12px;
  border-radius: 5px;
  background: linear-gradient(180deg, #2d384c 0%, #1e2636 100%);
  border: 1px solid rgb(255 255 255 / 22%);
  border-top-color: rgb(255 255 255 / 32%);
  color: #f7faff;
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  box-shadow: 0 2px 6px rgb(0 0 0 / 45%);
  transition: all 130ms ease;
}

.fault-action-btn:hover {
  border-color: rgb(184 240 255 / 50%);
  background: linear-gradient(180deg, #37445c 0%, #242f42 100%);
}

.fault-action-btn:active {
  transform: translateY(1px);
}
</style>
