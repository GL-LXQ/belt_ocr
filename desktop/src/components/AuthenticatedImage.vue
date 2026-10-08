<script setup lang="ts">
import { onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { Picture, Loading } from '@element-plus/icons-vue'
import { imageBlob, errorText } from '../lib/api'
const props = withDefaults(
  defineProps<{ path: string; alt: string; active?: boolean; retryable?: boolean }>(),
  { active: true, retryable: true },
)
const source = ref('')
const error = ref('')
const loading = ref(false)
const ready = ref(false)
let controller: AbortController | null = null
let generation = 0
let viewActive = true
/**
 * 释放当前图片的浏览器对象地址。
 * Args: 无。
 * Returns: 无；当前 source 清空。
 */
function release() {
  if (source.value) URL.revokeObjectURL(source.value)
  source.value = ''
  ready.value = false
}
/** 读取当前图片，取消旧请求并释放旧图片地址。Args: 无。Returns: 无。 */
async function loadImage() {
  // 使旧请求失效，并清空上张图片和错误提示。
  const current = ++generation
  controller?.abort()
  release()
  error.value = ''
  loading.value = false
  if (!props.path || props.active === false || !viewActive) return
  // 读取当前图片，只为仍在显示的请求创建对象地址。
  controller = new AbortController()
  loading.value = true
  try {
    const blob = await imageBlob(props.path, controller.signal)
    if (current === generation) source.value = URL.createObjectURL(blob)
  } catch (failure) {
    if (
      current === generation &&
      !(failure instanceof DOMException && failure.name === 'AbortError')
    ) {
      error.value = errorText(failure)
      loading.value = false
    }
  } finally {
    if (current === generation) controller = null
  }
}
/**
 * 图片实际载入并解码后显示内容，忽略已切走图片的迟到结果。
 * Args: event: 当前图片的加载事件。
 * Returns: Promise<void>；成功后 ready 为 true，loading 为 false。
 */
async function finishImageLoad(event: Event) {
  // 忽略已经切走的图片发出的加载事件。
  const image = event.target as HTMLImageElement
  const current = generation
  if (image.getAttribute('src') !== source.value) return
  try {
    // 等待解码完成，且图片仍是当前图片时才显示。
    if (image.decode) await image.decode()
    if (current !== generation || image.getAttribute('src') !== source.value) return
    ready.value = true
    loading.value = false
  } catch {
    if (current === generation) failImageLoad(event)
  }
}
/**
 * 显示当前图片的解码错误并释放无法使用的对象地址。
 * Args: event: 当前图片的加载或错误事件。
 * Returns: 无；error 为错误提示，loading 为 false，source 清空。
 */
function failImageLoad(event: Event) {
  const image = event.target as HTMLImageElement
  if (image.getAttribute('src') !== source.value) return
  release()
  error.value = '图片无法解码，文件可能已损坏。'
  loading.value = false
}
watch(() => [props.path, props.active], loadImage, { immediate: true })
let activated = false
// 返回缓存页面时重新读取图片。
onActivated(() => {
  viewActive = true
  if (activated) void loadImage()
  activated = true
})
// 离开缓存页面时中止请求并释放图片。
onDeactivated(() => {
  viewActive = false
  generation++
  controller?.abort()
  release()
  loading.value = false
})
// 组件销毁时清理尚未完成的请求和图片地址。
onBeforeUnmount(() => {
  generation++
  controller?.abort()
  release()
})
</script>
<template>
  <div class="authenticated-image" :aria-busy="loading">
    <ElImage
      fit="contain"
      v-if="source && !error"
      :key="source"
      :src="source"
      :alt="alt"
      :class="{ 'is-ready': ready }"
      :aria-hidden="!ready"
      @load="finishImageLoad"
      @error="failImageLoad"
    />
    <div v-if="error" class="image-placeholder" role="status">
      <ElIcon :size="25"><Picture /></ElIcon><span>{{ error }}</span
      ><ElButton text type="primary" v-if="retryable !== false" @click.stop="loadImage">
        重新读取
      </ElButton>
    </div>
    <div v-else-if="!ready" class="image-placeholder" role="status">
      <ElIcon v-if="loading" class="is-loading" :size="23"><Loading /></ElIcon
      ><span>{{ loading ? '正在读取图片' : '图片尚未加载' }}</span>
    </div>
  </div>
</template>

<style scoped>
/* 图片占位保持原有尺寸，加载提示不参与内容的尺寸计算。 */
.authenticated-image {
  position: relative;
}
.authenticated-image > .image-placeholder {
  position: absolute;
  inset: 0;
  width: 100%;
}
.authenticated-image > .el-image {
  opacity: 0;
}
/* 仅在浏览器确认图片可显示后执行一次轻淡入。 */
.authenticated-image > .el-image.is-ready {
  opacity: 1;
  animation: image-reveal var(--motion-state, 160ms) var(--motion-ease, ease-out);
}
@keyframes image-reveal {
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
}
@media (prefers-reduced-motion: reduce) {
  .authenticated-image > .el-image.is-ready {
    animation: none;
  }
}
</style>
