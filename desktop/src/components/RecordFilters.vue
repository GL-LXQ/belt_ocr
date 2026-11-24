<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  ArrowDown,
  Calendar,
  Close,
  Cpu,
  Filter,
  Link,
  Plus,
  Refresh,
  Search,
} from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import DateRangeFilter from './DateRangeFilter.vue'
import {
  textLengthOptions,
  type AdditionalTextLength,
  type RecordFilters,
  type RecordMachine,
} from '../lib/types'

const props = defineProps<{
  modelValue: RecordFilters
  machines: RecordMachine[]
  loading?: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [value: RecordFilters]
  search: []
  reset: []
  quickStatus: [status: string]
}>()

// 下拉框使用明确的“全部”选项，提交查询时仍传递空字符串。
const ALL_FILTER_OPTION = '__all__'
const additionalLengthOptions = textLengthOptions

const statusSegments = [
  { value: '', label: '全部', tone: 'all' },
  { value: 'pending', label: '待复核', tone: 'pending' },
  { value: 'reviewed', label: '已复核', tone: 'reviewed' },
  { value: 'normal', label: '正常', tone: 'normal' },
] as const

// 统计已启用或已添加的高级检索条件数量。
const advancedActiveCount = computed(() => {
  let count = 0
  if (props.modelValue.text_match_mode !== 'contains') count += 1
  if (props.modelValue.text_length) count += 1
  count += props.modelValue.additional_text_conditions.length
  return count
})

const advancedExpanded = ref(advancedActiveCount.value > 0)

// 当外部注入高级条件时自动展开高级区，避免已生效条件被隐藏。
watch(advancedActiveCount, (count, previous) => {
  if (count > 0 && previous === 0) {
    advancedExpanded.value = true
  }
})

// 根据主筛选和已添加条件计算仍可追加的文字类别。
const availableAdditionalLengths = computed(() =>
  additionalLengthOptions.filter(
    (option) =>
      option.value !== props.modelValue.text_length &&
      !props.modelValue.additional_text_conditions.some(
        (condition) => condition.length === option.value,
      ),
  ),
)

// 快捷切换复核状态并通知父页面立即查询。
function selectQuickStatus(status: string) {
  emit('update:modelValue', { ...props.modelValue, review_status: status })
  emit('quickStatus', status)
}

// 更新附加文字条件草稿。
function updateAdditionalConditions(conditions: RecordFilters['additional_text_conditions']) {
  emit('update:modelValue', { ...props.modelValue, additional_text_conditions: conditions })
}

// 添加、修改和移除附加文字条件。
function addAdditionalCondition(length: AdditionalTextLength) {
  updateAdditionalConditions([...props.modelValue.additional_text_conditions, { length, text: '' }])
}

function updateAdditionalText(index: number, text: string) {
  const conditions = props.modelValue.additional_text_conditions.map((condition, conditionIndex) =>
    conditionIndex === index ? { ...condition, text } : condition,
  )
  updateAdditionalConditions(conditions)
}

function removeAdditionalCondition(index: number) {
  updateAdditionalConditions(
    props.modelValue.additional_text_conditions.filter(
      (_, conditionIndex) => conditionIndex !== index,
    ),
  )
}

function updateTextLength(length: string) {
  if (
    length &&
    props.modelValue.additional_text_conditions.some((condition) => condition.length === length)
  ) {
    ElMessage.warning('该类别已添加，请先移除对应追加条件。')
    return
  }
  emit('update:modelValue', {
    ...props.modelValue,
    text_length: length === ALL_FILTER_OPTION ? '' : length,
  })
}

function getTextLengthLabel(length: AdditionalTextLength) {
  return textLengthOptions.find((option) => option.value === length)?.label ?? length
}
</script>

<template>
  <ElForm class="filter-panel record-filters history-filters-shell" @submit.prevent="emit('search')">
    <div class="history-filter-primary">
      <!-- 左侧快捷状态分段，点击一键按复核状态筛选。 -->
      <div class="status-segment" role="group" aria-label="复核状态">
        <button
          v-for="item in statusSegments"
          :key="item.value || 'all'"
          type="button"
          class="status-segment-btn"
          :class="[`tone-${item.tone}`, { active: modelValue.review_status === item.value }]"
          :aria-pressed="modelValue.review_status === item.value"
          :disabled="loading"
          @click="selectQuickStatus(item.value)"
        >
          <span v-if="item.value" class="status-segment-dot" aria-hidden="true" />
          <span>{{ item.label }}</span>
        </button>
      </div>

      <!-- 中部高频核心筛选：机器、日期范围与识别文字搜索。 -->
      <div class="history-core-filters">
        <ElFormItem
          class="history-inline-item history-machine-filter"
          :class="{ 'filter-active': Boolean(modelValue.machine_id) }"
        >
          <template #label>
            <span class="filter-label">
              <ElIcon><Cpu /></ElIcon>机器
            </span>
          </template>
          <ElSelect
            :model-value="modelValue.machine_id || ALL_FILTER_OPTION"
            aria-label="机器"
            @update:model-value="
              emit('update:modelValue', {
                ...modelValue,
                machine_id: $event === ALL_FILTER_OPTION ? '' : $event,
              })
            "
          >
            <ElOption :value="ALL_FILTER_OPTION" label="全部机器" />
            <ElOption
              v-for="machine in machines"
              :key="machine.machine_id"
              :value="machine.machine_id"
              :label="machine.machine_name"
            />
          </ElSelect>
        </ElFormItem>

        <ElFormItem
          class="history-inline-item filter-date"
          :class="{ 'filter-active': Boolean(modelValue.start_date || modelValue.end_date) }"
        >
          <template #label>
            <span class="filter-label">
              <ElIcon><Calendar /></ElIcon>日期
            </span>
          </template>
          <DateRangeFilter
            :start-date="modelValue.start_date"
            :end-date="modelValue.end_date"
            @update:range="emit('update:modelValue', { ...modelValue, ...$event })"
          />
        </ElFormItem>

        <ElFormItem class="history-search-item search-field">
          <ElInput
            :model-value="modelValue.text_query"
            :prefix-icon="Search"
            clearable
            placeholder="搜索识别文字"
            aria-label="搜索识别文字"
            @update:model-value="emit('update:modelValue', { ...modelValue, text_query: $event })"
          />
        </ElFormItem>
      </div>

      <!-- 右侧高级筛选开关、重置与主查询按钮。 -->
      <div class="filter-actions history-filter-actions">
        <button
          type="button"
          class="advanced-filter-toggle"
          :class="{ expanded: advancedExpanded, active: advancedActiveCount > 0 }"
          :aria-expanded="advancedExpanded"
          aria-controls="history-advanced-filters"
          @click="advancedExpanded = !advancedExpanded"
        >
          <ElIcon :size="14" aria-hidden="true"><Filter /></ElIcon>
          <span>高级筛选</span>
          <span v-if="advancedActiveCount > 0" class="advanced-count-badge">{{
            advancedActiveCount
          }}</span>
          <ElIcon class="advanced-arrow" :class="{ open: advancedExpanded }" :size="12" aria-hidden="true">
            <ArrowDown />
          </ElIcon>
        </button>

        <ElButton class="history-reset-btn" @click="emit('reset')">
          <ElIcon aria-hidden="true"><Refresh /></ElIcon>
          重置
        </ElButton>

        <ElButton
          type="primary"
          native-type="submit"
          class="history-search-btn"
          :icon="Search"
          :loading="loading"
          :aria-busy="Boolean(loading)"
          :aria-label="loading ? '正在查询' : '查询'"
        >
          查询
        </ElButton>
      </div>
    </div>

    <!-- 进阶检索抽屉：匹配方式、完整行位数与多位数追加条件。 -->
    <div
      v-show="advancedExpanded"
      id="history-advanced-filters"
      class="history-filter-advanced"
      aria-label="高级筛选条件"
    >
      <div class="history-advanced-controls">
        <ElFormItem
          class="history-inline-item filter-match"
          :class="{ 'filter-active': modelValue.text_match_mode !== 'contains' }"
        >
          <template #label>
            <span class="filter-label">
              <ElIcon><Link /></ElIcon>匹配
            </span>
          </template>
          <ElSelect
            :model-value="modelValue.text_match_mode"
            aria-label="文字匹配"
            @update:model-value="
              emit('update:modelValue', { ...modelValue, text_match_mode: $event })
            "
          >
            <ElOption value="contains" label="包含文字" />
            <ElOption value="exact" label="整行相等" />
          </ElSelect>
        </ElFormItem>

        <ElFormItem
          class="history-inline-item filter-length"
          :class="{ 'filter-active': Boolean(modelValue.text_length) }"
        >
          <template #label>
            <span class="filter-label">
              <ElIcon aria-hidden="true">
                <svg
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.8"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                >
                  <path d="M3 5h10M8 5v14M5 19h6M15 10h6M18 10v9M16 19h4" />
                </svg>
              </ElIcon>
              位数
            </span>
          </template>
          <ElSelect
            :model-value="modelValue.text_length || ALL_FILTER_OPTION"
            aria-label="完整行位数"
            @update:model-value="updateTextLength"
          >
            <ElOption :value="ALL_FILTER_OPTION" label="不限位数" />
            <ElOption
              v-for="length in textLengthOptions"
              :key="length.value"
              :value="length.value"
              :label="length.label"
            />
          </ElSelect>
        </ElFormItem>

        <div class="additional-text-conditions history-additional-inline">
          <div
            v-for="(condition, index) in modelValue.additional_text_conditions"
            :key="condition.length"
            class="additional-text-condition"
          >
            <span class="additional-text-condition-label"
              >{{ getTextLengthLabel(condition.length) }}文字</span
            >
            <ElInput
              :model-value="condition.text"
              :aria-label="`${getTextLengthLabel(condition.length)}文字`"
              :placeholder="`输入 ${getTextLengthLabel(condition.length)}文字`"
              @update:model-value="updateAdditionalText(index, $event)"
            />
            <ElButton
              text
              class="remove-text-condition-button"
              :aria-label="`移除 ${getTextLengthLabel(condition.length)}文字条件`"
              @click="removeAdditionalCondition(index)"
            >
              <ElIcon aria-hidden="true"><Close /></ElIcon>
            </ElButton>
          </div>
          <div class="additional-text-toolbar">
            <ElDropdown
              v-if="availableAdditionalLengths.length"
              trigger="click"
              @command="addAdditionalCondition"
            >
              <ElButton text type="primary" class="add-text-condition-button">
                <ElIcon aria-hidden="true"><Plus /></ElIcon>
                追加条件
              </ElButton>
              <template #dropdown>
                <ElDropdownMenu>
                  <ElDropdownItem
                    v-for="option in availableAdditionalLengths"
                    :key="option.value"
                    :command="option.value"
                  >
                    追加 {{ option.label }}文字
                  </ElDropdownItem>
                </ElDropdownMenu>
              </template>
            </ElDropdown>
            <div v-if="!availableAdditionalLengths.length" class="additional-text-hint">
              已添加全部文字条件
            </div>
          </div>
        </div>
      </div>
    </div>

    <slot name="footer" />
  </ElForm>
</template>

<style scoped>
/* 雾灰实验室单行紧凑控制栏，窄窗口自动流式折行。 */
.history-filters-shell {
  --el-component-size: 32px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px 14px;
  background: var(--mist-surface);
  border: 1px solid var(--mist-border);
  border-radius: 10px;
  box-shadow: 0 1px 4px rgb(31 52 84 / 4%);
}

.history-filter-primary {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  min-width: 0;
}

/* 顶部快捷状态分段胶囊。 */
.status-segment {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex: none;
  padding: 3px;
  border-radius: 8px;
  background: var(--mist-surface-muted);
  border: 1px solid var(--mist-border-soft);
}

.status-segment-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 26px;
  padding: 0 10px;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition:
    color var(--motion-state) ease,
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease;
}

.status-segment-btn:hover:not(:disabled) {
  color: var(--el-text-color-primary);
  background: rgb(255 255 255 / 60%);
}

.status-segment-btn.active {
  color: var(--el-text-color-primary);
  font-weight: 600;
  background: var(--mist-surface);
  border-color: var(--mist-border);
  box-shadow: 0 1px 2px rgb(31 52 84 / 6%);
}

.status-segment-btn.tone-pending.active {
  color: var(--el-color-warning-dark-2);
  border-color: var(--el-color-warning-light-7);
}

.status-segment-btn.tone-reviewed.active {
  color: var(--el-color-primary-dark-2);
  border-color: var(--el-color-primary-light-7);
}

.status-segment-btn.tone-normal.active {
  color: var(--el-color-success-dark-2);
  border-color: var(--el-color-success-light-7);
}

.status-segment-btn:disabled {
  cursor: not-allowed;
  opacity: 0.65;
}

.status-segment-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex: none;
}

.tone-pending .status-segment-dot {
  background: var(--el-color-warning);
}

.tone-reviewed .status-segment-dot {
  background: var(--el-color-primary);
}

.tone-normal .status-segment-dot {
  background: var(--el-color-success);
}

/* 中部核心筛选控件组。 */
.history-core-filters {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1 1 360px;
  min-width: 0;
  flex-wrap: wrap;
}

.history-inline-item {
  margin-bottom: 0;
  display: inline-flex;
  align-items: center;
  padding: 0 8px;
  height: 32px;
  border-radius: 7px;
  border: 1px solid var(--mist-border-soft);
  background: var(--mist-surface-subtle);
  transition:
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease;
}

.history-inline-item:hover {
  border-color: var(--mist-border);
  background: var(--mist-surface);
}

.history-inline-item.filter-active {
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary-light-7);
}

.history-inline-item :deep(.el-form-item__label) {
  width: auto;
  height: 30px;
  line-height: 30px;
  padding: 0 6px 0 0;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  white-space: nowrap;
}

.history-inline-item.filter-active :deep(.el-form-item__label) {
  color: var(--el-color-primary);
}

.history-inline-item :deep(.el-form-item__content) {
  line-height: 30px;
}

.history-inline-item :deep(.el-select) {
  width: fit-content;
  min-width: 92px;
  max-width: 148px;
}

.history-inline-item :deep(.el-select__wrapper) {
  min-height: 30px;
  height: 30px;
  padding: 0 2px;
  background: transparent;
  box-shadow: none;
}

.history-inline-item :deep(.el-select__wrapper:hover),
.history-inline-item :deep(.el-select__wrapper.is-focused) {
  background: transparent;
  box-shadow: none;
}

.history-inline-item :deep(.date-range-trigger) {
  width: auto;
  min-width: 92px;
  height: 30px;
  min-height: 30px;
  padding: 0 2px;
  background: transparent;
  border: 0;
  color: var(--el-text-color-primary);
  font-size: 13px;
}

.history-inline-item :deep(.date-range-trigger:hover) {
  background: transparent;
}

.history-search-item {
  margin-bottom: 0;
  flex: 1 1 190px;
  min-width: 170px;
  max-width: 300px;
}

.history-search-item :deep(.el-form-item__content) {
  width: 100%;
  min-width: 0;
}

.history-search-item :deep(.el-input) {
  width: 100%;
}

.history-search-item :deep(.el-input__wrapper) {
  height: 32px;
  min-height: 32px;
  padding: 0 10px;
  border-radius: 7px;
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
  box-shadow: none;
}

.history-search-item :deep(.el-input__wrapper:hover),
.history-search-item :deep(.el-input__wrapper.is-focus) {
  background: var(--mist-surface);
  border-color: var(--el-color-primary-light-5);
  box-shadow: 0 0 0 2px var(--el-color-primary-light-9);
}

/* 右侧工具与主查询按钮。 */
.history-filter-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: none;
  margin-left: auto;
}

.advanced-filter-toggle {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 32px;
  padding: 0 10px;
  border-radius: 7px;
  border: 1px solid var(--mist-border-soft);
  background: var(--mist-surface-subtle);
  color: var(--el-text-color-regular);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition:
    color var(--motion-state) ease,
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease;
}

.advanced-filter-toggle:hover,
.advanced-filter-toggle.expanded {
  color: var(--el-text-color-primary);
  background: var(--mist-surface-muted);
  border-color: var(--mist-border);
}

.advanced-filter-toggle.active {
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  border-color: var(--el-color-primary-light-7);
}

.advanced-count-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 17px;
  height: 17px;
  padding: 0 4px;
  border-radius: 999px;
  background: var(--el-color-primary);
  color: var(--el-color-white);
  font-size: 11px;
  font-weight: 600;
  line-height: 1;
  font-variant-numeric: tabular-nums;
}

.advanced-arrow {
  transition: transform var(--motion-state) ease;
}

.advanced-arrow.open {
  transform: rotate(180deg);
}

.history-filter-actions > .history-reset-btn {
  height: 32px;
  padding: 0 10px;
  border-radius: 7px;
  color: var(--el-text-color-regular);
  border: 1px solid var(--mist-border);
  background: var(--mist-surface);
}

.history-filter-actions > .history-reset-btn:hover,
.history-filter-actions > .history-reset-btn:focus-visible {
  color: var(--el-text-color-primary);
  border: 1px solid var(--mist-border);
  background: var(--mist-surface-subtle);
}

.history-filter-actions > .history-search-btn {
  height: 32px;
  padding: 0 14px;
  border-radius: 7px;
  border: 1px solid var(--el-color-primary);
  background: var(--el-color-primary);
  color: var(--el-color-white);
  font-weight: 500;
}

.history-filter-actions > .history-search-btn:hover,
.history-filter-actions > .history-search-btn:focus-visible {
  border: 1px solid var(--el-color-primary-dark-2);
  background: var(--el-color-primary-dark-2);
  color: var(--el-color-white);
}

/* 可展开的高级筛选抽屉区。 */
.history-filter-advanced {
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
}

.history-advanced-controls {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px 10px;
}

.history-filter-advanced .history-inline-item {
  background: var(--mist-surface);
}

.history-filter-advanced .history-inline-item.filter-active {
  background: var(--el-color-primary-light-9);
}

.history-additional-inline {
  margin-top: 0;
  flex: 1 1 auto;
  min-width: 0;
}

.history-additional-inline .additional-text-condition {
  width: min(240px, 100%);
}

.history-additional-inline .additional-text-condition :deep(.el-input__wrapper) {
  height: 32px;
  min-height: 32px;
  background: var(--mist-surface);
  border: 1px solid var(--mist-border-soft);
  border-radius: 7px;
}

.history-additional-inline .additional-text-toolbar {
  min-height: 32px;
}

@container (min-width: 1120px) {
  .history-filter-primary {
    flex-wrap: nowrap;
  }
  .history-core-filters {
    flex-wrap: nowrap;
  }
}
</style>
