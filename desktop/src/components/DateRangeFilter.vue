<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import { CalendarDate, parseDate, type DateValue } from '@internationalized/date'
import { CalendarDays, ChevronDown, ChevronLeft, ChevronRight, X } from 'lucide-vue-next'
import {
  PopoverRoot,
  PopoverTrigger,
  PopoverPortal,
  PopoverContent,
  CalendarRoot,
  CalendarHeader,
  CalendarHeading,
  CalendarPrev,
  CalendarNext,
  CalendarGrid,
  CalendarGridHead,
  CalendarGridBody,
  CalendarGridRow,
  CalendarHeadCell,
  CalendarCell,
  CalendarCellTrigger,
} from 'reka-ui'

const props = defineProps<{ startDate: string; endDate: string }>()
const emit = defineEmits<{
  'update:range': [value: { start_date: string; end_date: string }]
}>()

// 保存浮层草稿和当前编辑端点。
const open = ref(false)
const triggerElement = ref<HTMLButtonElement>()
const panelElement = ref<HTMLDivElement>()
let restoreFocusOnClose = true
const draftStart = ref('')
const draftEnd = ref('')
const activeEndpoint = ref<'start' | 'end'>('start')
const placeholder = ref<DateValue>()
const selectedDate = computed(() => {
  const value = activeEndpoint.value === 'start' ? draftStart.value : draftEnd.value
  return value ? parseDate(value) : undefined
})
const invalidOrder = computed(() =>
  Boolean(draftStart.value && draftEnd.value && draftStart.value > draftEnd.value),
)

// 按完整、单端和空范围显示页面当前条件。
const rangeLabel = computed(() => {
  const start = props.startDate.replaceAll('-', '.')
  const end = props.endDate.replaceAll('-', '.')
  if (start && end)
    return `${start} 至 ${start.slice(0, 4) === end.slice(0, 4) ? end.slice(5) : end}`
  if (start) return `${start} 起`
  if (end) return `截至 ${end}`
  return '不限时间'
})

/**
 * 打开时从页面条件初始化草稿，关闭时保留退出中的内容。
 * Args: value: 浮层是否打开。
 * Returns: undefined // 更新浮层和草稿状态
 */
function updateOpen(value: boolean) {
  const retainedPanel = !open.value ? panelElement.value : undefined
  open.value = value
  if (!value) {
    // 关闭后恢复触发按钮焦点；其他弹窗已打开时不抢走焦点。
    if (restoreFocusOnClose) {
      void nextTick(() => {
        const anotherDialog = document.querySelector('.dialog-panel[data-state="open"]')
        if (
          !open.value &&
          triggerElement.value?.isConnected &&
          (!anotherDialog || triggerElement.value.closest('.dialog-panel[data-state="open"]'))
        )
          triggerElement.value.focus({ preventScroll: true })
      })
    }
    return
  }
  // 打开时复制页面日期作为本次草稿。
  restoreFocusOnClose = true
  draftStart.value = props.startDate
  draftEnd.value = props.endDate

  // 已有开始日期时继续选择结束日期，否则从开始日期选起。
  activeEndpoint.value = props.startDate && !props.endDate ? 'end' : 'start'
  // 重开退出中的同一浮层时聚焦当前端点。
  if (retainedPanel) {
    void nextTick(() => {
      if (
        open.value &&
        retainedPanel.isConnected &&
        document.activeElement === triggerElement.value
      )
        retainedPanel
          .querySelector<HTMLElement>('.endpoint-select[aria-pressed="true"]')
          ?.focus({ preventScroll: true })
    })
  }
  // 将日历定位到已有日期或本地当天所在月份。
  const initialDate = props.startDate || props.endDate
  const currentDate = new Date()
  placeholder.value = initialDate
    ? parseDate(initialDate)
    : new CalendarDate(currentDate.getFullYear(), currentDate.getMonth() + 1, currentDate.getDate())
}

/**
 * 将日历选择写入当前端点并切换到结束端点。
 * Args: value: 日历选中的日期。
 * Returns: undefined // 仅更新浮层草稿
 */
function selectDate(value: DateValue | undefined) {
  if (!value) return
  if (activeEndpoint.value === 'start') {
    draftStart.value = value.toString()
    activeEndpoint.value = 'end'
  } else {
    draftEnd.value = value.toString()
  }
}

/**
 * 按本地自然日设置快捷范围草稿。
 * Args: days: 包含今天的天数，0 表示不限时间。
 * Returns: undefined // 更新两个端点和月历显示月份
 */
function selectShortcut(days: number) {
  const currentDate = new Date()
  const today = new CalendarDate(
    currentDate.getFullYear(),
    currentDate.getMonth() + 1,
    currentDate.getDate(),
  )
  draftStart.value = days ? today.subtract({ days: days - 1 }).toString() : ''
  draftEnd.value = days ? today.toString() : ''
  placeholder.value = today
  activeEndpoint.value = 'start'
}

/**
 * 确认日期草稿并关闭浮层。
 * Args: 无。
 * Returns: undefined // 一次性通知父组件更新两个日期，不提交查询
 */
function applyRange() {
  emit('update:range', {
    start_date: draftStart.value,
    end_date: draftEnd.value,
  })
  updateOpen(false)
}
</script>

<template>
  <PopoverRoot :open="open" @update:open="updateOpen">
    <PopoverTrigger as-child>
      <button
        ref="triggerElement"
        class="date-range-trigger"
        type="button"
        :aria-label="`日期范围：${rangeLabel}`"
        :title="rangeLabel"
      >
        <CalendarDays :size="16" /><span>{{ rangeLabel }}</span
        ><ChevronDown :size="14" class="disclosure-chevron" />
      </button>
    </PopoverTrigger>
    <PopoverPortal>
      <PopoverContent
        as-child
        align="start"
        :side-offset="6"
        :collision-padding="12"
        aria-label="选择日期范围"
        @interact-outside="restoreFocusOnClose = false"
        @close-auto-focus="$event.preventDefault()"
      >
        <!-- 将浮层样式绑定到组件自身的面板元素。 -->
        <div
          ref="panelElement"
          class="date-range-popover"
          :inert="open ? undefined : true"
          :aria-hidden="!open"
        >
          <div class="date-endpoints">
            <div class="date-endpoint" :class="{ active: activeEndpoint === 'start' }">
              <button
                type="button"
                class="endpoint-select"
                :aria-pressed="activeEndpoint === 'start'"
                @click="
                  () => {
                    activeEndpoint = 'start'
                    placeholder = selectedDate || placeholder
                  }
                "
              >
                <span>开始</span><strong>{{ draftStart || '不限' }}</strong>
              </button>
              <button
                type="button"
                class="endpoint-clear"
                aria-label="清除开始日期"
                @click="draftStart = ''"
              >
                <X :size="14" />
              </button>
            </div>
            <div class="date-endpoint" :class="{ active: activeEndpoint === 'end' }">
              <button
                type="button"
                class="endpoint-select"
                :aria-pressed="activeEndpoint === 'end'"
                @click="
                  () => {
                    activeEndpoint = 'end'
                    placeholder = selectedDate || placeholder
                  }
                "
              >
                <span>结束</span><strong>{{ draftEnd || '不限' }}</strong>
              </button>
              <button
                type="button"
                class="endpoint-clear"
                aria-label="清除结束日期"
                @click="draftEnd = ''"
              >
                <X :size="14" />
              </button>
            </div>
          </div>
          <CalendarRoot
            v-slot="{ grid, weekDays }"
            v-model:placeholder="placeholder"
            :model-value="selectedDate"
            locale="zh-CN"
            :week-starts-on="1"
            prevent-deselect
            @update:model-value="selectDate"
          >
            <CalendarHeader class="calendar-header">
              <CalendarPrev class="calendar-navigation" type="button" aria-label="上个月"
                ><ChevronLeft :size="16"
              /></CalendarPrev>
              <CalendarHeading />
              <CalendarNext class="calendar-navigation" type="button" aria-label="下个月"
                ><ChevronRight :size="16"
              /></CalendarNext>
            </CalendarHeader>
            <CalendarGrid v-for="month in grid" :key="month.value.toString()" class="calendar-grid">
              <CalendarGridHead
                ><CalendarGridRow>
                  <CalendarHeadCell v-for="day in weekDays" :key="day" class="calendar-weekday">{{
                    day
                  }}</CalendarHeadCell>
                </CalendarGridRow></CalendarGridHead
              >
              <CalendarGridBody
                ><CalendarGridRow v-for="(week, weekIndex) in month.rows" :key="weekIndex">
                  <CalendarCell
                    v-for="day in week"
                    :key="day.toString()"
                    :date="day"
                    class="calendar-cell"
                  >
                    <CalendarCellTrigger
                      :day="day"
                      :month="month.value"
                      class="calendar-day"
                      :class="{
                        'range-endpoint':
                          day.toString() === draftStart || day.toString() === draftEnd,
                        'range-middle':
                          !invalidOrder &&
                          draftStart &&
                          draftEnd &&
                          day.toString() > draftStart &&
                          day.toString() < draftEnd,
                      }"
                    />
                  </CalendarCell> </CalendarGridRow
              ></CalendarGridBody>
            </CalendarGrid>
          </CalendarRoot>
          <div class="date-shortcuts">
            <button
              v-for="shortcut in [
                { label: '今天', days: 1 },
                { label: '近 7 天', days: 7 },
                { label: '近 30 天', days: 30 },
                { label: '不限时间', days: 0 },
              ]"
              :key="shortcut.days"
              type="button"
              @click="selectShortcut(shortcut.days)"
            >
              {{ shortcut.label }}
            </button>
          </div>
          <p v-if="invalidOrder" class="inline-error date-error" role="alert">
            开始日期不能晚于结束日期
          </p>
          <div class="date-actions">
            <button type="button" class="button ghost" @click="updateOpen(false)">取消</button>
            <button
              type="button"
              class="button primary"
              :disabled="invalidOrder"
              @click="applyRange"
            >
              确定
            </button>
          </div>
        </div>
      </PopoverContent>
    </PopoverPortal>
  </PopoverRoot>
</template>

<style scoped>
.date-range-trigger {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 40px;
  width: 224px;
  min-width: 0;
  flex: none;
  max-width: 100%;
  padding: 0 12px;
  border: 1px solid #dfe5ec;
  border-radius: 9px;
  background: #fff;
  font-size: 12px;
  color: #627284;
}
.date-range-trigger:hover:not(:disabled),
.date-range-trigger[data-state='open'] {
  border-color: #a9bfdf;
  background: #f8fafd;
}
.date-range-trigger span {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-align: left;
}
.date-range-trigger svg {
  flex-shrink: 0;
}
.date-range-popover {
  z-index: 60;
  width: 340px;
  max-width: calc(100vw - 24px);
  max-height: var(--reka-popover-content-available-height);
  overflow: auto;
  padding: 14px;
  border: 1px solid var(--line);
  border-radius: 12px;
  background: #fff;
  box-shadow: var(--shadow);
  font-size: 12px;
  transform-origin: var(--reka-popover-content-transform-origin);
}
.date-range-popover[data-state='open'] {
  animation: popover-in var(--motion-popover) var(--motion-ease);
}
.date-range-popover[data-state='closed'] {
  animation: popover-out var(--motion-exit) var(--motion-ease-out);
}
@keyframes popover-in {
  from {
    opacity: 0;
    transform: translateY(-3px) scale(0.985);
  }
  to {
    opacity: 1;
    transform: translateY(0) scale(1);
  }
}
@keyframes popover-out {
  to {
    opacity: 0;
    transform: scale(0.985);
  }
}
.date-endpoints {
  display: flex;
  gap: 8px;
}
.date-endpoint {
  display: flex;
  flex: 1;
  min-width: 0;
  border: 1px solid var(--line);
  border-radius: 8px;
  transition:
    border-color var(--motion-state) var(--motion-ease),
    background-color var(--motion-state) var(--motion-ease);
}
.date-endpoint.active {
  border-color: var(--accent);
  background: #376dca0d;
}
.endpoint-select {
  flex: 1;
  min-width: 0;
  padding: 8px;
  text-align: left;
}
.endpoint-select:hover:not(:disabled) {
  background: #376dca08;
}
.endpoint-select span {
  display: block;
  color: var(--muted);
  margin-bottom: 4px;
}
.endpoint-select strong {
  font-weight: 500;
}
.endpoint-clear {
  align-self: center;
  padding: 6px;
  color: var(--muted);
}
.calendar-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin: 12px 0 6px;
}
.calendar-navigation {
  display: grid;
  place-items: center;
  width: 30px;
  height: 30px;
  border-radius: 6px;
}
.calendar-grid {
  width: 100%;
  table-layout: fixed;
  border-collapse: collapse;
}
.calendar-weekday {
  padding: 6px 0;
  text-align: center;
  color: var(--muted);
  font-size: 12px;
  background: transparent;
}
.calendar-cell {
  padding: 2px 0;
  border: 0;
}
.calendar-day {
  display: grid;
  place-items: center;
  height: 34px;
  border-radius: 6px;
  cursor: pointer;
}
.calendar-day[data-outside-view] {
  color: var(--muted);
  opacity: 0.5;
}
.calendar-day[data-today] {
  font-weight: 700;
  text-decoration: underline;
  text-underline-offset: 4px;
}
.calendar-day.range-middle {
  background: #376dca12;
}
.calendar-day.range-endpoint {
  background: var(--accent);
  color: #fff;
  opacity: 1;
}
.calendar-navigation:hover:not(:disabled, [data-disabled]),
.endpoint-clear:hover:not(:disabled),
.date-shortcuts button:hover:not(:disabled) {
  background: #376dca12;
}
.calendar-day:hover:not([data-disabled], [aria-disabled='true']) {
  box-shadow: inset 0 0 0 1px var(--accent);
}
.date-shortcuts {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 10px;
}
.date-shortcuts button {
  padding: 6px 8px;
  border-radius: 6px;
  color: var(--accent);
}
.date-error {
  margin-top: 8px;
}
.date-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--line);
}
@media (max-width: 680px) {
  .date-range-trigger {
    height: 44px;
  }
}
</style>
