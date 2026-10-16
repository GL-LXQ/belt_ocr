<script setup lang="ts">
import { computed } from 'vue'
import {
  Calendar,
  CircleCheck,
  Close,
  Cpu,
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
const emit = defineEmits<{ 'update:modelValue': [value: RecordFilters]; search: []; reset: [] }>()
// 下拉框使用明确的“全部”选项，提交查询时仍传递空字符串。
const ALL_FILTER_OPTION = '__all__'
const additionalLengthOptions = textLengthOptions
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
  <ElForm class="filter-panel record-filters" @submit.prevent="emit('search')">
    <div class="filter-primary">
      <div class="filter-conditions">
        <ElFormItem :class="{ 'filter-active': Boolean(modelValue.machine_id) }">
          <template #label
            ><span class="filter-label"
              ><ElIcon><Cpu /></ElIcon>机器</span
            ></template
          >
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
          class="filter-review"
          :class="{ 'filter-active': Boolean(modelValue.review_status) }"
        >
          <template #label
            ><span class="filter-label"
              ><ElIcon><CircleCheck /></ElIcon>状态</span
            ></template
          >
          <ElSelect
            :model-value="modelValue.review_status || ALL_FILTER_OPTION"
            aria-label="复核状态"
            @update:model-value="
              emit('update:modelValue', {
                ...modelValue,
                review_status: $event === ALL_FILTER_OPTION ? '' : $event,
              })
            "
          >
            <ElOption :value="ALL_FILTER_OPTION" label="全部状态" />
            <ElOption value="normal" label="正常" />
            <ElOption value="pending" label="待复核" />
            <ElOption value="reviewed" label="已复核" />
          </ElSelect>
        </ElFormItem>
        <ElFormItem
          class="filter-date"
          :class="{ 'filter-active': Boolean(modelValue.start_date || modelValue.end_date) }"
        >
          <template #label
            ><span class="filter-label"
              ><ElIcon><Calendar /></ElIcon>日期</span
            ></template
          >
          <DateRangeFilter
            :start-date="modelValue.start_date"
            :end-date="modelValue.end_date"
            @update:range="emit('update:modelValue', { ...modelValue, ...$event })"
          />
        </ElFormItem>
        <ElFormItem
          class="filter-match"
          :class="{ 'filter-active': modelValue.text_match_mode !== 'contains' }"
        >
          <template #label
            ><span class="filter-label"
              ><ElIcon><Link /></ElIcon>匹配</span
            ></template
          >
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
          class="filter-length"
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
      </div>
      <ElFormItem class="search-field">
        <ElInput
          :model-value="modelValue.text_query"
          :prefix-icon="Search"
          placeholder="搜索识别文字"
          aria-label="搜索识别文字"
          @update:model-value="emit('update:modelValue', { ...modelValue, text_query: $event })"
        />
      </ElFormItem>
      <div class="filter-actions">
        <ElButton @click="emit('reset')">
          <ElIcon aria-hidden="true"><Refresh /></ElIcon>
          重置
        </ElButton>
        <ElButton
          native-type="submit"
          :icon="Search"
          :loading="loading"
          :aria-busy="Boolean(loading)"
          :aria-label="loading ? '正在查询' : '查询'"
          >查询</ElButton
        >
      </div>
    </div>
    <div class="additional-text-conditions">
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
  </ElForm>
</template>
