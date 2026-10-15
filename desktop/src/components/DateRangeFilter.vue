<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ArrowDown } from '@element-plus/icons-vue'

const props = defineProps<{ startDate: string; endDate: string }>()
const emit = defineEmits<{
  'update:range': [value: { start_date: string; end_date: string }]
}>()

// 保存日期草稿，确认后才更新页面筛选。
const open = ref(false)
const draftStart = ref('')
const draftEnd = ref('')
const invalidOrder = computed(() =>
  Boolean(draftStart.value && draftEnd.value && draftStart.value > draftEnd.value),
)
// 生成完整范围、单端日期和不限时间的摘要。
const rangeLabel = computed(() => {
  const start = props.startDate.replaceAll('-', '.')
  const end = props.endDate.replaceAll('-', '.')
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
  // 将本地日期转换为接口使用的 YYYY-MM-DD 字符串。
  const end = new Date()
  const start = new Date(end)
  start.setDate(start.getDate() - Math.max(0, days - 1))
  const dateFormat = new Intl.DateTimeFormat('sv-SE')
  draftStart.value = days ? dateFormat.format(start) : ''
  draftEnd.value = days ? dateFormat.format(end) : ''
}

/**
 * 提交日期草稿并关闭浮层。
 * Args: 无。
 * Returns: undefined // 两个日期一次性更新，查询仍由页面提交
 */
function applyRange() {
  emit('update:range', {
    start_date: draftStart.value || '',
    end_date: draftEnd.value || '',
  })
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
            { label: '不限时间', days: 0 },
          ]"
          :key="shortcut.days"
          text
          type="primary"
          @click="selectShortcut(shortcut.days)"
        >
          {{ shortcut.label }}
        </ElButton>
      </div>
      <ElAlert
        v-if="invalidOrder"
        type="error"
        title="开始日期不能晚于结束日期"
        :closable="false"
      />
      <div class="dialog-actions">
        <ElButton @click="open = false">取消</ElButton>
        <ElButton type="primary" :disabled="invalidOrder" @click="applyRange">确定</ElButton>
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
.date-range-draft :deep(.el-date-editor) {
  width: 100%;
}
.date-shortcuts {
  gap: 0;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
</style>
