<script setup lang="ts">
import { Search, ChevronDown, LoaderCircle } from 'lucide-vue-next'
import { ref, useId } from 'vue'
import DateRangeFilter from './DateRangeFilter.vue'
import type { RecordFilters, RecordMachine } from '../lib/types'
defineProps<{ modelValue: RecordFilters; machines: RecordMachine[]; loading?: boolean }>()
const emit = defineEmits<{ 'update:modelValue': [value: RecordFilters]; search: []; reset: [] }>()
const expanded = ref(false)
const expandedId = useId()
</script>
<template>
  <form class="filter-panel record-filters" @submit.prevent="emit('search')">
    <div class="filter-primary">
      <label class="search-field"
        ><Search :size="17" /><input
          :value="modelValue.text_query"
          @input="
            emit('update:modelValue', {
              ...modelValue,
              text_query: ($event.target as HTMLInputElement).value,
            })
          "
          placeholder="搜索识别文字"
          aria-label="搜索识别文字"
      /></label>
      <div class="filter-conditions">
        <label class="sr-only" for="record-machine">机器</label
        ><select
          id="record-machine"
          :value="modelValue.machine_id"
          @change="
            emit('update:modelValue', {
              ...modelValue,
              machine_id: ($event.target as HTMLSelectElement).value,
            })
          "
        >
          <option value="">全部机器</option>
          <option v-for="machine in machines" :key="machine.machine_id" :value="machine.machine_id">
            {{ machine.machine_name }}
          </option>
        </select>
        <label class="sr-only" for="record-review">复核状态</label
        ><select
          id="record-review"
          class="filter-review"
          :value="modelValue.review_status"
          @change="
            emit('update:modelValue', {
              ...modelValue,
              review_status: ($event.target as HTMLSelectElement).value,
            })
          "
        >
          <option value="">全部状态</option>
          <option value="normal">正常</option>
          <option value="pending">待复核</option>
          <option value="reviewed">已复核</option>
        </select>
        <DateRangeFilter
          :start-date="modelValue.start_date"
          :end-date="modelValue.end_date"
          @update:range="emit('update:modelValue', { ...modelValue, ...$event })"
        />
      </div>
      <div class="filter-actions">
        <button
          type="button"
          class="button ghost filter-more"
          :aria-expanded="expanded"
          :aria-controls="expandedId"
          @click="expanded = !expanded"
        >
          <ChevronDown :size="16" class="disclosure-chevron" />更多筛选
        </button>
        <button type="button" class="button ghost" @click="emit('reset')">重置</button>
        <button
          type="submit"
          class="button primary"
          :disabled="loading"
          :aria-busy="Boolean(loading)"
          :aria-label="loading ? '正在查询' : '查询'"
        >
          <LoaderCircle v-if="loading" class="spin" :size="14" aria-hidden="true" />查询
        </button>
      </div>
    </div>
    <div
      :id="expandedId"
      class="filter-disclosure"
      :data-state="expanded ? 'open' : 'closed'"
      :aria-hidden="!expanded"
      :inert="expanded ? undefined : true"
    >
      <div class="filter-disclosure-inner">
        <div class="filter-expanded">
          <label
            >文字匹配<select
              :value="modelValue.text_match_mode"
              @change="
                emit('update:modelValue', {
                  ...modelValue,
                  text_match_mode: ($event.target as HTMLSelectElement).value,
                })
              "
            >
              <option value="contains">包含文字</option>
              <option value="exact">整行相等</option>
            </select></label
          ><label
            >完整行长度<select
              :value="modelValue.text_length"
              @change="
                emit('update:modelValue', {
                  ...modelValue,
                  text_length: ($event.target as HTMLSelectElement).value,
                })
              "
            >
              <option value="">不限长度</option>
              <option v-for="length in [20, 8, 3, 2]" :key="length" :value="length">
                {{ length }} 位
              </option>
            </select></label
          >
        </div>
      </div>
    </div>
  </form>
</template>
