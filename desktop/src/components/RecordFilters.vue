<script setup lang="ts">
import { Search, ArrowDown } from '@element-plus/icons-vue'
import { ref } from 'vue'
import DateRangeFilter from './DateRangeFilter.vue'
import type { RecordFilters, RecordMachine } from '../lib/types'

defineProps<{ modelValue: RecordFilters; machines: RecordMachine[]; loading?: boolean }>()
const emit = defineEmits<{ 'update:modelValue': [value: RecordFilters]; search: []; reset: [] }>()
// 下拉框使用明确的“全部”选项，提交查询时仍传递空字符串。
const ALL_FILTER_OPTION = '__all__'
const expanded = ref(false)
</script>
<template>
  <ElForm class="filter-panel record-filters" @submit.prevent="emit('search')">
    <div class="filter-primary">
      <ElFormItem class="search-field" label="识别文字：">
        <ElInput
          :model-value="modelValue.text_query"
          :prefix-icon="Search"
          placeholder="搜索识别文字"
          aria-label="搜索识别文字"
          @update:model-value="emit('update:modelValue', { ...modelValue, text_query: $event })"
        />
      </ElFormItem>
      <div class="filter-conditions">
        <ElFormItem label="机器：">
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
        <ElFormItem class="filter-review" label="复核状态：">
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
        <ElFormItem class="filter-date" label="日期范围：">
          <DateRangeFilter
            :start-date="modelValue.start_date"
            :end-date="modelValue.end_date"
            @update:range="emit('update:modelValue', { ...modelValue, ...$event })"
          />
        </ElFormItem>
      </div>
      <div class="filter-actions">
        <ElButton :icon="ArrowDown" :aria-expanded="expanded" @click="expanded = !expanded"
          >更多筛选</ElButton
        >
        <ElButton @click="emit('reset')">重置</ElButton>
        <ElButton
          native-type="submit"
          type="primary"
          :loading="loading"
          :aria-busy="Boolean(loading)"
          :aria-label="loading ? '正在查询' : '查询'"
          >查询</ElButton
        >
      </div>
    </div>
    <ElCollapseTransition>
      <div v-show="expanded" class="filter-expanded">
        <ElFormItem label="文字匹配：">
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
        <ElFormItem label="完整行长度：">
          <ElSelect
            :model-value="modelValue.text_length || ALL_FILTER_OPTION"
            aria-label="完整行长度"
            @update:model-value="
              emit('update:modelValue', {
                ...modelValue,
                text_length: $event === ALL_FILTER_OPTION ? '' : $event,
              })
            "
          >
            <ElOption :value="ALL_FILTER_OPTION" label="不限长度" />
            <ElOption
              v-for="length in [20, 8, 3, 2]"
              :key="length"
              :value="String(length)"
              :label="`${length} 位`"
            />
          </ElSelect>
        </ElFormItem>
      </div>
    </ElCollapseTransition>
  </ElForm>
</template>
