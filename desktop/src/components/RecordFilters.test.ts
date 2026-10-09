import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { ElOption, ElSelect } from 'element-plus'
import RecordFilters from './RecordFilters.vue'
import DateRangeFilter from './DateRangeFilter.vue'
import { emptyFilters } from '../composables/useRecords'

let wrapper: VueWrapper
beforeEach(() => {
  wrapper = mount(RecordFilters, {
    props: { modelValue: emptyFilters(), machines: [{ machine_id: '1', machine_name: '一号机' }] },
  })
})
afterEach(() => wrapper.unmount())

describe('Element Plus 记录筛选', () => {
  it('每个查询条件都有可见的简短标签', () => {
    const labels = wrapper
      .findAll('.filter-panel .el-form-item__label')
      .map((label) => label.text())
    expect(labels).toEqual([
      '识别文字：',
      '机器：',
      '复核状态：',
      '日期范围：',
      '文字匹配：',
      '完整行长度：',
    ])
  })

  it('空字符串选项显示默认文案，并保持原始查询值', () => {
    const selects = wrapper.findAllComponents(ElSelect)
    expect(selects.map((select) => select.props('emptyValues'))).toEqual([
      [null, undefined],
      [null, undefined],
      undefined,
      [null, undefined],
    ])
    expect(selects.map((select) => select.props('modelValue'))).toEqual(['', '', 'contains', ''])
    expect(
      selects[0]!.findAllComponents(ElOption).map((option) => option.props('label')),
    ).toContain('全部机器')
    expect(
      selects[1]!.findAllComponents(ElOption).map((option) => option.props('label')),
    ).toContain('全部状态')
  })

  it('更多筛选也显示标签及正确的默认选项', async () => {
    const toggle = wrapper.findAll('button').find((button) => button.text() === '更多筛选')!
    await toggle.trigger('click')
    const fields = wrapper.findAll('.filter-expanded .el-form-item')
    expect(fields.map((field) => field.get('.el-form-item__label').text())).toEqual([
      '文字匹配：',
      '完整行长度：',
    ])
    const selects = wrapper.findAllComponents(ElSelect)
    expect(selects[2]!.props('modelValue')).toBe('contains')
    expect(selects[3]!.props('modelValue')).toBe('')
    expect(selects[3]!.props('emptyValues')).toEqual([null, undefined])
    expect(selects[2]!.findAllComponents(ElOption)[0]!.props('label')).toBe('包含文字')
    expect(selects[3]!.findAllComponents(ElOption)[0]!.props('label')).toBe('不限长度')
  })

  it('选择和输入只更新草稿，提交才触发查询', async () => {
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('ABC')
    expect(wrapper.emitted('update:modelValue')!.at(-1)).toEqual([
      { ...emptyFilters(), text_query: 'ABC' },
    ])
    wrapper.findAllComponents(ElSelect)[0].vm.$emit('update:modelValue', '1')
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')!.at(-1)).toEqual([
      { ...emptyFilters(), machine_id: '1' },
    ])
    expect(wrapper.emitted('search')).toBeUndefined()
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('search')).toEqual([[]])
  })

  it('行长度保留字符串类型，收起筛选不清空草稿', async () => {
    const toggle = wrapper.findAll('button').find((button) => button.text() === '更多筛选')!
    await toggle.trigger('click')
    wrapper.findAllComponents(ElSelect)[3].vm.$emit('update:modelValue', '20')
    await flushPromises()
    const updated = wrapper.emitted('update:modelValue')!.at(-1)![0]
    expect(updated).toEqual({ ...emptyFilters(), text_length: '20' })
    await wrapper.setProps({ modelValue: updated })
    await toggle.trigger('click')
    await toggle.trigger('click')
    expect(wrapper.findAllComponents(ElSelect)[3].props('modelValue')).toBe('20')
    expect(wrapper.emitted('search')).toBeUndefined()
  })

  it('日期确认不触发查询，重置只发出一个重置事件', async () => {
    wrapper
      .findComponent(DateRangeFilter)
      .vm.$emit('update:range', { start_date: '2026-10-01', end_date: '' })
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')!.at(-1)).toEqual([
      { ...emptyFilters(), start_date: '2026-10-01' },
    ])
    await wrapper
      .findAll('button')
      .find((button) => button.text() === '重置')!
      .trigger('click')
    expect(wrapper.emitted('reset')).toEqual([[]])
    expect(wrapper.emitted('search')).toBeUndefined()
  })

  it('加载期间使用真实禁用状态和组件加载图标', async () => {
    await wrapper.setProps({ loading: true })
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('button[type="submit"]').attributes('aria-busy')).toBe('true')
    expect(wrapper.find('button[type="submit"] .is-loading').exists()).toBe(true)
    await wrapper.setProps({ loading: false })
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeUndefined()
  })
})
