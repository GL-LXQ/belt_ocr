<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { createRecentDateRange } from '../composables/useRecords'
import { ArrowDown } from '@element-plus/icons-vue'

const props = defineProps<{ startDate: string; endDate: string }>()
const emit = defineEmits<{
  'update:range': [value: { start_date: string; end_date: string }]
}>()

type DateMode = 'range' | 'month' | 'year'
const modes = [
  { label: '日期范围', value: 'range' },
  { label: '按月', value: 'month' },
  { label: '按年', value: 'year' },
] as const
const draftMode = ref<DateMode>('range')
const draftMonth = ref('')
const draftYear = ref('')
const selection = ref({ mode: 'range' as DateMode, start: '', end: '' })
const selectedMode = computed(() =>
  props.startDate === selection.value.start && props.endDate === selection.value.end
    ? selection.value.mode
    : 'range',
)

// 保存日期草稿，确认后才更新页面筛选。
const open = ref(false)
const draftStart = ref('')
const draftEnd = ref('')
const invalidOrder = computed(() =>
  Boolean(
    draftMode.value === 'range' &&
    draftStart.value &&
    draftEnd.value &&
    draftStart.value > draftEnd.value,
  ),
)
// 生成完整范围、单端日期和不限时间的摘要。
const rangeLabel = computed(() => {
  const start = props.startDate.replaceAll('-', '.')
  const end = props.endDate.replaceAll('-', '.')
  if (selectedMode.value === 'year') return `${start.slice(0, 4)} 年`
  if (selectedMode.value === 'month') return start.slice(0, 7)
  if (start && end)
    return `${start} 至 ${start.slice(0, 4) === end.slice(0, 4) ? end.slice(5) : end}`
  if (start) return `${start} 起`
  if (end) return `截至 ${end}`
  return '不限时间'
})

// 打开日期浮层时立即恢复页面条件。
watch(
  open,
  (visible) => {
    if (visible) {
      draftMode.value = selectedMode.value
      const reference = props.startDate || props.endDate || createRecentDateRange(1).end_date
      draftMonth.value = reference.slice(0, 7)
      draftYear.value = reference.slice(0, 4)
      draftStart.value = props.startDate
      draftEnd.value = props.endDate
    }
  },
  { flush: 'sync' },
)

/**
 * 按本地自然日设置快捷日期草稿。
 * Args: days: 包含今天的天数，0 表示不限时间。
 * Returns: undefined // 两个日期草稿已更新
 */
function selectShortcut(days: number) {
  draftMode.value = 'range'
  const range = createRecentDateRange(days)
  draftStart.value = days ? range.start_date : ''
  draftEnd.value = days ? range.end_date : ''

  // 不限时间直接提交两个空日期。
  if (!days) applyRange()
}

/**
 * 提交日期草稿并关闭浮层。
 * Args: 无。
 * Returns: undefined // 两个日期一次性更新，查询仍由页面提交
 */
function applyRange() {
  // 按所选模式换算为包含首尾两天的日期范围。
  let start = draftStart.value || ''
  let end = draftEnd.value || ''
  if (draftMode.value === 'month') {
    start = `${draftMonth.value}-01`
    const lastDay = new Date(`${start}T00:00:00Z`)
    lastDay.setUTCMonth(lastDay.getUTCMonth() + 1, 0)
    end = lastDay.toISOString().slice(0, 10)
  } else if (draftMode.value === 'year') {
    start = `${draftYear.value}-01-01`
    end = `${draftYear.value}-12-31`
  }

  // 记录摘要所用的模式并提交统一日期条件。
  selection.value = { mode: draftMode.value, start, end }
  emit('update:range', { start_date: start, end_date: end })
  open.value = false
}
</script>

<template>
  <ElPopover
    v-model:visible="open"
    trigger="click"
    :hide-after="0"
    :width="360"
    placement="bottom-start"
  >
    <template #reference>
      <ElButton
        class="date-range-trigger"
        :aria-label="`日期范围：${rangeLabel}`"
        :title="rangeLabel"
        ><span class="date-range-label">{{ rangeLabel }}</span
        ><ElIcon><ArrowDown /></ElIcon
      ></ElButton>
    </template>
    <ElForm class="date-range-draft" label-position="top" @submit.prevent.stop>
      <ElRadioGroup v-model="draftMode" aria-label="日期筛选方式">
        <ElRadioButton v-for="mode in modes" :key="mode.value" :value="mode.value">{{
          mode.label
        }}</ElRadioButton>
      </ElRadioGroup>
      <ElFormItem v-if="draftMode === 'month'" label="月份">
        <ElDatePicker
          v-model="draftMonth"
          type="month"
          value-format="YYYY-MM"
          format="YYYY.MM"
          aria-label="月份"
          :teleported="false"
        />
      </ElFormItem>
      <ElFormItem v-else-if="draftMode === 'year'" label="年份">
        <ElDatePicker
          v-model="draftYear"
          type="year"
          value-format="YYYY"
          format="YYYY 年"
          aria-label="年份"
          :teleported="false"
        />
      </ElFormItem>
      <template v-else>
        <ElFormItem label="开始日期">
          <ElDatePicker
            v-model="draftStart"
            type="date"
            value-format="YYYY-MM-DD"
            format="YYYY.MM.DD"
            placeholder="不限开始日期"
            aria-label="开始日期"
            :teleported="false"
          />
        </ElFormItem>
        <ElFormItem label="结束日期">
          <ElDatePicker
            v-model="draftEnd"
            type="date"
            value-format="YYYY-MM-DD"
            format="YYYY.MM.DD"
            placeholder="不限结束日期"
            aria-label="结束日期"
            :teleported="false"
          />
        </ElFormItem>
        <div class="inline-actions date-shortcuts">
          <ElButton
            v-for="shortcut in [
              { label: '今天', days: 1 },
              { label: '近 7 天', days: 7 },
              { label: '近 30 天', days: 30 },
            ]"
            :key="shortcut.days"
            text
            type="primary"
            @click="selectShortcut(shortcut.days)"
          >
            {{ shortcut.label }}
          </ElButton>
        </div>
      </template>
      <ElButton text type="primary" @click="selectShortcut(0)">不限时间</ElButton>
      <ElAlert
        v-if="invalidOrder"
        type="error"
        title="开始日期不能晚于结束日期"
        :closable="false"
      />
      <div class="dialog-actions">
        <ElButton @click="open = false">取消</ElButton>
        <ElButton
          type="primary"
          :disabled="
            invalidOrder ||
            (draftMode === 'month' && !draftMonth) ||
            (draftMode === 'year' && !draftYear)
          "
          @click="applyRange"
          >确定</ElButton
        >
      </div>
    </ElForm>
  </ElPopover>
</template>

<style scoped>
/* 日期入口保留完整的范围文字。 */
.date-range-trigger {
  width: 230px;
  max-width: 100%;
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: flex-start;
  gap: 4px;
}
/* ElButton 自带的内层容器负责排版，箭头跟在文字后面，间距按控件宽度比例缩放。 */
.date-range-trigger :deep(> span) {
  flex: 1;
  min-width: 0;
  gap: 8%;
}
.date-range-label {
  min-width: 0;
  max-width: calc(100% - 16px);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.date-range-trigger :deep(.el-icon) {
  flex: none;
}
.date-range-trigger :deep(.el-icon svg) {
  display: block;
}
.date-range-draft :deep(.el-radio-group) {
  margin-bottom: 12px;
}
.date-range-draft :deep(.el-date-editor) {
  width: 100%;
}
.date-shortcuts {
  gap: 0;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
</style>
