<script setup lang="ts">
import {
  DialogRoot,
  DialogPortal,
  DialogOverlay,
  DialogContent,
  DialogTitle,
  DialogDescription,
  DialogClose,
} from 'reka-ui'
import { X } from 'lucide-vue-next'
import { nextTick, ref, watch } from 'vue'
const props = defineProps<{
  open: boolean
  title: string
  description?: string
  wide?: boolean
  contentClass?: string
  immediate?: boolean
}>()
defineEmits<{ 'update:open': [value: boolean] }>()
const content = ref<InstanceType<typeof DialogContent>>()
let opener: HTMLElement | null = null

// 打开前记住入口，关闭后立即恢复焦点，不等待退出动画。
watch(
  () => props.open,
  (open, _previousOpen, onCleanup) => {
    let cancelled = false
    onCleanup(() => {
      cancelled = true
    })
    if (open) {
      opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
      const retainedPanel = content.value?.$el
      // 重开退出中的同一节点时恢复对话框焦点。
      if (retainedPanel instanceof HTMLElement && retainedPanel.dataset.state === 'closed') {
        void nextTick(() => {
          if (
            !cancelled &&
            props.open &&
            retainedPanel.isConnected &&
            document.activeElement === opener
          )
            retainedPanel.focus({ preventScroll: true })
        })
      }
      return
    }
    void nextTick(() => {
      const anotherDialog = document.querySelector('.dialog-panel[data-state="open"]')
      if (
        !cancelled &&
        !props.open &&
        opener?.isConnected &&
        (!anotherDialog || opener.closest('.dialog-panel[data-state="open"]'))
      )
        opener.focus({ preventScroll: true })
    })
  },
  { immediate: true },
)
</script>
<template>
  <DialogRoot :open="open" @update:open="$emit('update:open', $event)">
    <DialogPortal
      ><DialogOverlay
        class="dialog-overlay"
        :data-motion="immediate ? 'immediate' : undefined" /><DialogContent
        ref="content"
        class="dialog-panel"
        :inert="open ? undefined : true"
        :aria-hidden="!open"
        :disable-outside-pointer-events="open"
        @close-auto-focus="$event.preventDefault()"
        :data-motion="immediate ? 'immediate' : undefined"
        :class="[{ 'dialog-wide': wide }, contentClass]"
      >
        <div class="dialog-heading">
          <div>
            <DialogTitle class="dialog-title">{{ title }}</DialogTitle
            ><DialogDescription class="muted" v-if="description">{{
              description
            }}</DialogDescription
            ><DialogDescription v-else class="sr-only">{{ title }}</DialogDescription>
          </div>
          <slot name="heading-actions" />
          <DialogClose class="icon-button" aria-label="关闭对话框"><X :size="19" /></DialogClose>
        </div>
        <slot /> </DialogContent
    ></DialogPortal>
  </DialogRoot>
</template>
