import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import RecordFilters from './RecordFilters.vue'
import { emptyFilters } from '../composables/useRecords'

let wrapper: VueWrapper

beforeEach(() => {
  wrapper = mount(RecordFilters, {
    props: {
      modelValue: emptyFilters(),
      machines: [{ machine_id: '1', machine_name: '一号机' }],
    },
  })
})

afterEach(() => {
  wrapper.unmount()
})

describe('记录筛选工具栏', () => {
  it('常用条件和操作各自成组，重置默认可用且只有一个查询入口', async () => {
    expect(wrapper.get('.filter-conditions').findAll('select')).toHaveLength(2)
    expect(wrapper.find('.filter-conditions .date-range-trigger').exists()).toBe(true)
    expect(
      wrapper
        .get('.filter-actions')
        .findAll('button')
        .map((button) => button.text()),
    ).toEqual(['更多筛选', '重置', '查询'])
    expect(wrapper.findAll('button[type="submit"]')).toHaveLength(1)
    expect(wrapper.find('.filter-expanded').exists()).toBe(false)

    // 重置只通知父页面，不重复触发查询事件。
    await wrapper.get('.filter-actions .button:not(.filter-more):not(.primary)').trigger('click')
    expect(wrapper.emitted('reset')).toEqual([[]])
    expect(wrapper.emitted('search')).toBeUndefined()
  })

  it('更多筛选展开和收起都不查询，也不移动或复制操作按钮', async () => {
    const actionElements = wrapper
      .get('.filter-actions')
      .findAll('button')
      .map((button) => button.element)
    const moreButton = wrapper.get('.filter-more')
    expect(moreButton.attributes('aria-expanded')).toBe('false')
    await moreButton.trigger('click')
    expect(moreButton.attributes('aria-expanded')).toBe('true')
    expect(moreButton.attributes('aria-controls')).toBe(
      wrapper.get('.filter-expanded').attributes('id'),
    )
    expect(wrapper.get('.filter-expanded').findAll('select')).toHaveLength(2)
    expect(wrapper.get('.filter-expanded').findAll('button')).toHaveLength(0)

    // 收起后仍保留同一组操作节点。
    await moreButton.trigger('click')
    expect(wrapper.find('.filter-expanded').exists()).toBe(false)
    expect(
      wrapper
        .get('.filter-actions')
        .findAll('button')
        .map((button) => button.element),
    ).toEqual(actionElements)
    expect(wrapper.emitted('search')).toBeUndefined()
    expect(wrapper.emitted('reset')).toBeUndefined()
  })

  it('低频条件写入草稿，收起再展开后仍保留条件', async () => {
    await wrapper.get('.filter-more').trigger('click')
    await wrapper.get('.filter-expanded select').setValue('exact')
    const updatedFilters = wrapper.emitted('update:modelValue')!.at(-1)![0]
    expect(updatedFilters).toEqual({ ...emptyFilters(), text_match_mode: 'exact' })
    await wrapper.setProps({ modelValue: updatedFilters })

    // 切换展开状态不清空父页面保留的草稿。
    await wrapper.get('.filter-more').trigger('click')
    await wrapper.get('.filter-more').trigger('click')
    expect((wrapper.get('.filter-expanded select').element as HTMLSelectElement).value).toBe(
      'exact',
    )
    expect(wrapper.emitted('search')).toBeUndefined()
  })

  it('表单提交只发起一次查询，读取期间查询按钮禁用', async () => {
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('search')).toEqual([[]])
    await wrapper.setProps({ loading: true })
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('.filter-more').attributes('disabled')).toBeUndefined()
  })
})
