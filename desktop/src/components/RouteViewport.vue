<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

const props = defineProps<{ routeKey: string; live: boolean }>()
const viewport = ref<HTMLElement>()
const scrollPositions = new Map<
  string,
  { left: number; top: number; regions: { element: HTMLElement; left: number; top: number }[] }
>()
let motion: Animation | undefined
let navigationVersion = 0
let reducedMotion: MediaQueryList | undefined

/**
 * 取消当前位移动效，让页面立即回到自然布局。
 * Args: 无。
 * Returns: undefined // 当前页面不再保留动画效果
 */
function cancelMotion() {
  motion?.cancel()
  motion = undefined
}

// 页面更新前保存当前位置，新页面挂载后直接接续，不保留旧页面副本。
watch(
  () => props.routeKey,
  async (destination, previous) => {
    const element = viewport.value
    if (!element) return
    const version = ++navigationVersion
    const previousHeight = element.getBoundingClientRect().height
    const previousTransform = motion ? getComputedStyle(element).transform : 'translateY(6px)'

    // 缓存文档和内部滚动区的位置，草稿仍由 KeepAlive 保存。
    scrollPositions.set(previous, {
      left: window.scrollX,
      top: window.scrollY,
      regions: Array.from(element.querySelectorAll<HTMLElement>('*'))
        .filter((region) => region.scrollTop || region.scrollLeft)
        .map((region) => ({ element: region, left: region.scrollLeft, top: region.scrollTop })),
    })
    cancelMotion()
    await nextTick()
    if (version !== navigationVersion) return

    // 返回缓存页面时立即恢复滚动，不使用平滑滚动或动画等待。
    const position = scrollPositions.get(destination)
    for (const region of position?.regions ?? []) {
      region.element.scrollLeft = region.left
      region.element.scrollTop = region.top
    }
    const left = position?.left ?? 0
    const top = position?.top ?? 0
    if (window.scrollX !== left || window.scrollY !== top)
      window.scrollTo({ left, top, behavior: 'instant' })

    // 实时数据与减少运动模式直接呈现，普通页面仅接续位置和最小高度。
    if (props.live || reducedMotion?.matches || !element.animate) return
    const nextHeight = element.getBoundingClientRect().height
    const currentMotion = element.animate(
      [
        { transform: previousTransform || 'none', minHeight: `${previousHeight}px` },
        { transform: 'none', minHeight: `${nextHeight}px` },
      ],
      { duration: 240, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)' },
    )
    motion = currentMotion
    currentMotion.onfinish = () => {
      if (motion === currentMotion) motion = undefined
    }
  },
)

onMounted(() => {
  reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)')
  reducedMotion?.addEventListener('change', cancelMotion)
})
onBeforeUnmount(() => {
  navigationVersion += 1
  cancelMotion()
  reducedMotion?.removeEventListener('change', cancelMotion)
  scrollPositions.clear()
})
</script>

<template>
  <div ref="viewport" class="route-viewport" :class="{ 'route-viewport-live': live }">
    <slot />
  </div>
</template>

<style scoped>
/* 内容始终使用自然高度，新页面变长时不裁切或等待容器展开。 */
.route-viewport {
  display: flow-root;
  min-width: 0;
}

/* 实时页面继续把可用高度交给自身的左右滚动区。 */
.route-viewport-live {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}
</style>
