<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  ArrowDown,
  Calendar,
  Close,
  Cpu,
  Filter,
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
const ALPHANUMERIC_PATTERN = /^[A-Za-z0-9]+$/

// 忽略全部空白后校验搜索文字仅包含英文字母和数字。
function isInvalidSearchText(text: string): boolean {
  const normalized = text.replace(/\s+/g, '')
  return normalized !== '' && !ALPHANUMERIC_PATTERN.test(normalized)
}

const statusSegments = [
  { value: '', label: '全部', tone: 'all' },
  { value: 'pending', label: '待复核', tone: 'pending' },
  { value: 'reviewed', label: '已复核', tone: 'reviewed' },
  { value: 'normal', label: '正常', tone: 'normal' },
] as const

// 统计已启用或已添加的高级检索条件数量。
const advancedActiveCount = computed(() => {
  let count = props.modelValue.include_backup_text ? 1 : 0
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
  <ElForm
    class="filter-panel record-filters mist-filters-shell history-filters-shell"
    @submit.prevent="emit('search')"
  >
    <div class="mist-filter-primary history-filter-primary">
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
      <div class="mist-core-filters history-core-filters">
        <ElFormItem
          class="mist-inline-item history-inline-item history-machine-filter"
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
          class="mist-inline-item history-inline-item filter-date"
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
          <div
            class="history-search-composite"
            :class="{
              'length-active': Boolean(modelValue.text_length),
              'search-input-invalid': isInvalidSearchText(modelValue.text_query),
            }"
          >
            <ElSelect
              class="history-search-length-select"
              :model-value="modelValue.text_length || ALL_FILTER_OPTION"
              aria-label="完整行位数"
              @update:model-value="updateTextLength"
            >
              <ElOption :value="ALL_FILTER_OPTION" label="不限">
                <span>不限位数</span>
              </ElOption>
              <ElOption
                v-for="length in textLengthOptions"
                :key="length.value"
                :value="length.value"
                :label="length.label"
              />
            </ElSelect>
            <span class="history-search-divider" aria-hidden="true" />
            <ElInput
              :model-value="modelValue.text_query"
              :aria-invalid="isInvalidSearchText(modelValue.text_query)"
              :prefix-icon="Search"
              clearable
              placeholder="搜索识别文字"
              aria-label="搜索识别文字"
              @update:model-value="emit('update:modelValue', { ...modelValue, text_query: $event })"
            />
          </div>
        </ElFormItem>
      </div>

      <!-- 右侧高级筛选开关、重置与主查询按钮。 -->
      <div class="filter-actions mist-filter-actions history-filter-actions">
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

        <ElButton class="mist-reset-btn history-reset-btn" @click="emit('reset')">
          <ElIcon aria-hidden="true"><Refresh /></ElIcon>
          重置
        </ElButton>

        <ElButton
          type="primary"
          native-type="submit"
          class="mist-search-btn history-search-btn"
          :icon="Search"
          :loading="loading"
          :aria-busy="Boolean(loading)"
          :aria-label="loading ? '正在查询' : '查询'"
        >
          查询
        </ElButton>
      </div>
    </div>

    <!-- 高级筛选可启用备用字检索并追加其他类别的文字条件。 -->
    <div
      v-show="advancedExpanded"
      id="history-advanced-filters"
      class="history-filter-advanced"
      aria-label="高级筛选条件"
    >
      <div class="history-advanced-controls">
        <ElCheckbox
          :model-value="modelValue.include_backup_text"
          @update:model-value="emit('update:modelValue', { ...modelValue, include_backup_text: $event === true })"
        >
          包含备用字
        </ElCheckbox>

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
              :class="{ 'search-input-invalid': isInvalidSearchText(condition.text) }"
              :aria-invalid="isInvalidSearchText(condition.text)"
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
/* 历史记录页专属的复合文字搜索框与可展开高级筛选抽屉样式（通用栏体由 style.css 共享）。 */
.history-search-item {
  margin-bottom: 0;
  flex: 1 1 250px;
  min-width: 230px;
  max-width: 360px;
}

.history-search-item :deep(.el-form-item__content) {
  width: 100%;
  min-width: 0;
}

.history-search-composite {
  display: flex;
  align-items: center;
  width: 100%;
  height: 32px;
  border-radius: 7px;
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
  overflow: hidden;
  transition:
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease,
    box-shadow var(--motion-state) ease;
}

.history-search-composite:hover,
.history-search-composite:focus-within {
  background: var(--mist-surface);
  border-color: var(--el-color-primary-light-5);
  box-shadow: 0 0 0 2px var(--el-color-primary-light-9);
}

.history-search-length-select {
  width: 74px;
  flex: none;
}

.history-search-length-select :deep(.el-select__wrapper) {
  height: 30px;
  min-height: 30px;
  padding: 0 6px 0 9px;
  gap: 2px;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
  font-size: 12px;
}

.history-search-length-select :deep(.el-select__wrapper:hover),
.history-search-length-select :deep(.el-select__wrapper.is-focused) {
  background: transparent;
  box-shadow: none;
}

.history-search-length-select :deep(.el-select__placeholder) {
  color: var(--el-text-color-secondary);
  font-weight: 500;
}

.history-search-composite.length-active .history-search-length-select :deep(.el-select__wrapper) {
  background: var(--el-color-primary-light-9);
}

.history-search-composite.length-active
  .history-search-length-select
  :deep(.el-select__placeholder),
.history-search-composite.length-active .history-search-length-select :deep(.el-select__caret) {
  color: var(--el-color-primary);
}

.history-search-divider {
  width: 1px;
  height: 16px;
  flex: none;
  background: var(--mist-border);
}

.history-search-composite.length-active .history-search-divider {
  height: 100%;
  background: var(--el-color-primary-light-7);
}

.history-search-composite :deep(.el-input) {
  flex: 1 1 0;
  min-width: 0;
}

.history-search-composite :deep(.el-input__wrapper) {
  height: 30px;
  min-height: 30px;
  padding: 0 9px;
  border: 0;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
}

.history-search-composite :deep(.el-input__wrapper:hover),
.history-search-composite :deep(.el-input__wrapper.is-focus) {
  background: transparent;
  box-shadow: none;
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

.history-search-composite.search-input-invalid,
.history-additional-inline
  .additional-text-condition
  :deep(.search-input-invalid .el-input__wrapper) {
  border-color: var(--el-color-danger);
  box-shadow: 0 0 0 2px var(--el-color-danger-light-8);
}
</style>
