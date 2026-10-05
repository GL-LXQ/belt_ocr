<script setup lang="ts">
import {
  onActivated,
  onBeforeUnmount,
  onBeforeUpdate,
  onDeactivated,
  onMounted,
  onUpdated,
  ref,
} from 'vue'

const props = withDefaults(defineProps<{ busy: boolean; blocked?: boolean; revision?: number }>(), {
  blocked: false,
  revision: 0,
})
const body = ref<HTMLElement | null>(null)
const content = ref<HTMLElement | null>(null)
const heightDuration = 180
let renderedRevision = props.revision
let active = false
let motionGeneration = 0
let pendingHeight: number | null = null
let targetHeight: number | null = null
let targetWidth = 0
let frame: number | null = null
let releaseTimer: ReturnType<typeof setTimeout> | null = null
let observer: ResizeObserver | null = null
let motionPreference: MediaQueryList | null = null

/**
 * 取消当前动效并恢复内容的自然高度。
 * Args: 无。
 * Returns: undefined // 高度、帧回调和清理计时器均已释放
 */
function releaseMotion() {
  // 取消帧回调和计时器，并使迟到回调失效。
  motionGeneration += 1
  if (frame !== null) cancelAnimationFrame(frame)
  if (releaseTimer !== null) clearTimeout(releaseTimer)
  frame = null
  releaseTimer = null
  pendingHeight = null
  targetHeight = null

  // 移除临时样式，后续图片和表格可继续自然展开。
  for (const property of ['height', 'overflow', 'transition'])
    body.value?.style.removeProperty(property)
  for (const property of ['opacity', 'transform', 'transition'])
    content.value?.style.removeProperty(property)
}

/**
 * 在新结果替换前保留当前实际显示高度。
 * Args: 无。
 * Returns: undefined // 当前高度保留到本次 DOM 更新之后
 */
function prepareCommit() {
  // 新结果即将替换内容时，记录当前高度并结束旧动效。
  if (props.revision === renderedRevision) return
  renderedRevision = props.revision
  const previousHeight = body.value?.getBoundingClientRect().height ?? 0
  releaseMotion()
  if (!active || motionPreference?.matches || !body.value || !content.value || previousHeight <= 0)
    return

  // 新内容正常更新，只临时固定外层高度。
  pendingHeight = previousHeight
  body.value.style.height = `${previousHeight}px`
  body.value.style.overflow = 'hidden'
  body.value.style.transition = 'none'
  content.value.style.transition = 'none'
  content.value.style.opacity = '0.9'
  content.value.style.transform = 'translateY(2px)'
}

/**
 * 测量已提交的新内容并开始一次可中断的尺寸过渡。
 * Args: 无。
 * Returns: undefined // 新结果立即存在于 DOM，外层高度开始过渡
 */
function finishCommit() {
  // 测量更新后的内容高度，内容不可见时结束动效。
  if (pendingHeight === null || !body.value || !content.value) return
  const previousHeight = pendingHeight
  const bounds = content.value.getBoundingClientRect()
  pendingHeight = null
  if (bounds.height <= 0) {
    releaseMotion()
    return
  }

  // 同高更新仅淡入内容，不固定自然高度。
  if (Math.abs(bounds.height - previousHeight) < 1) {
    for (const property of ['height', 'overflow', 'transition'])
      body.value.style.removeProperty(property)
  } else {
    targetHeight = bounds.height
    targetWidth = bounds.width
  }

  // 读取已固定的布局，让下一帧从旧高度开始。
  body.value.getBoundingClientRect()
  const generation = motionGeneration
  frame = requestAnimationFrame(() => {
    if (generation !== motionGeneration) return
    frame = null
    for (const property of ['opacity', 'transform', 'transition'])
      content.value?.style.removeProperty(property)
    if (targetHeight === null || !body.value) return
    body.value.style.transition = `height ${heightDuration}ms var(--motion-ease, ease-out)`
    body.value.style.height = `${targetHeight}px`

    // 浏览器未发出结束事件时，由计时器恢复自然高度。
    releaseTimer = setTimeout(releaseMotion, heightDuration + 80)
  })
}

/**
 * 只在当前高度确实到达目标时结束过渡。
 * Args: event: 浏览器的过渡结束事件。
 * Returns: undefined // 当前高度过渡结束后恢复自然布局
 */
function finishHeightTransition(event: TransitionEvent) {
  if (
    !body.value ||
    event.target !== body.value ||
    event.propertyName !== 'height' ||
    targetHeight === null
  )
    return
  if (Math.abs(body.value.getBoundingClientRect().height - targetHeight) < 1) releaseMotion()
}

/**
 * 用户启用减少运动时立即释放正在进行的动效。
 * Args: 无。
 * Returns: undefined // 减少运动时不再保留临时动效样式
 */
function updateMotionPreference() {
  if (motionPreference?.matches) releaseMotion()
}

/**
 * 监听活动页面的尺寸和减少运动设置。
 * Args: 无。
 * Returns: undefined // 活动页面的布局监听已连接
 */
function activateRegion() {
  if (active) return
  active = true
  motionPreference = window.matchMedia?.('(prefers-reduced-motion: reduce)') ?? null
  motionPreference?.addEventListener('change', updateMotionPreference)
  window.addEventListener('resize', releaseMotion)

  // 动效期间内容自行变高或变宽时，立即交还自然布局。
  if (typeof ResizeObserver !== 'undefined' && content.value) {
    observer = new ResizeObserver(() => {
      if (targetHeight === null || !content.value) return
      const bounds = content.value.getBoundingClientRect()
      if (Math.abs(bounds.height - targetHeight) >= 1 || Math.abs(bounds.width - targetWidth) >= 1)
        releaseMotion()
    })
    observer.observe(content.value)
  }
}

/**
 * 页面缓存或卸载时移除所有动效与监听。
 * Args: 无。
 * Returns: undefined // 非活动页面不再持有帧、计时器或监听
 */
function deactivateRegion() {
  active = false
  releaseMotion()
  observer?.disconnect()
  observer = null
  motionPreference?.removeEventListener('change', updateMotionPreference)
  motionPreference = null
  window.removeEventListener('resize', releaseMotion)
}

onBeforeUpdate(prepareCommit)
onUpdated(finishCommit)
onMounted(activateRegion)
onActivated(activateRegion)
onDeactivated(deactivateRegion)
onBeforeUnmount(deactivateRegion)
</script>

<template>
  <div class="results-region" :data-busy="busy">
    <div class="results-main">
      <div
        ref="body"
        class="results-body"
        :aria-busy="busy"
        @transitionend="finishHeightTransition"
      >
        <div ref="content" class="results-content" :inert="blocked || undefined"><slot /></div>
      </div>
      <div v-if="$slots.feedback" class="results-feedback"><slot name="feedback" /></div>
    </div>
    <div v-if="$slots.footer" class="results-footer"><slot name="footer" /></div>
  </div>
</template>

<style scoped>
.results-region,
.results-body {
  min-width: 0;
}
.results-main {
  position: relative;
}
/* 内容保持单份真实 DOM，更新时仅轻微改变可见度和位置。 */
.results-content {
  display: flow-root;
  transition:
    opacity var(--motion-state, 160ms) var(--motion-ease, ease-out),
    transform var(--motion-state, 160ms) var(--motion-ease, ease-out);
}
.results-region[data-busy='true'] .results-content {
  opacity: 0.86;
}
/* 反馈覆盖内容顶部，不参与列表和分页的高度计算。 */
.results-feedback {
  position: absolute;
  inset: 8px 8px auto;
  z-index: 1;
  display: flex;
  justify-content: center;
  pointer-events: none;
}
.results-feedback :deep(> *) {
  pointer-events: auto;
  background: #fff;
  border: 1px solid var(--line, #e7ebf0);
  border-radius: 8px;
  box-shadow: 0 2px 8px #2437470d;
}
@media (prefers-reduced-motion: reduce) {
  .results-body,
  .results-content {
    transition: none !important;
    transform: none !important;
  }
}
</style>
