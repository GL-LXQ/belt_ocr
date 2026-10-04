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
    expect(wrapper.get('.filter-disclosure').attributes('data-state')).toBe('closed')
    expect(wrapper.get('.filter-disclosure').attributes('inert')).toBeDefined()
    expect(wrapper.get('.filter-disclosure').attributes('aria-hidden')).toBe('true')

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
      wrapper.get('.filter-disclosure').attributes('id'),
    )
    expect(wrapper.get('.filter-expanded').findAll('select')).toHaveLength(2)
    expect(wrapper.get('.filter-disclosure').attributes('inert')).toBeUndefined()
    expect(wrapper.get('.filter-disclosure').attributes('aria-hidden')).toBe('false')
    expect(wrapper.get('.filter-expanded').findAll('button')).toHaveLength(0)

    // 收起后仍保留同一组操作节点。
    await moreButton.trigger('click')
    expect(wrapper.get('.filter-disclosure').attributes('data-state')).toBe('closed')
    expect(wrapper.get('.filter-disclosure').attributes('inert')).toBeDefined()
    expect(wrapper.get('.filter-disclosure').attributes('aria-hidden')).toBe('true')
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

  it('连续反向切换保留同一组条件节点和箭头，不等待动画完成', async () => {
    const conditionElements = wrapper
      .get('.filter-expanded')
      .findAll('select')
      .map((select) => select.element)
    const moreButton = wrapper.get('.filter-more')
    expect(moreButton.find('.disclosure-chevron').exists()).toBe(true)

    // 每次点击都同步更新可访问状态，条件节点从不卸载。
    for (const expanded of [true, false, true, false, true]) {
      await moreButton.trigger('click')
      expect(moreButton.attributes('aria-expanded')).toBe(String(expanded))
      expect(wrapper.get('.filter-disclosure').attributes('data-state')).toBe(
        expanded ? 'open' : 'closed',
      )
      expect(
        wrapper
          .get('.filter-expanded')
          .findAll('select')
          .map((select) => select.element),
      ).toEqual(conditionElements)
    }
    expect(wrapper.emitted('search')).toBeUndefined()
    expect(wrapper.emitted('reset')).toBeUndefined()
  })

  it('表单提交只发起一次查询，读取期间查询按钮禁用', async () => {
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('search')).toEqual([[]])
    await wrapper.setProps({ loading: true })
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('button[type="submit"]').attributes('aria-busy')).toBe('true')
    expect(wrapper.get('button[type="submit"]').attributes('aria-label')).toBe('正在查询')
    expect(wrapper.find('button[type="submit"] .spin').exists()).toBe(true)
    expect(wrapper.get('button[type="submit"]').text()).toBe('查询')
    await wrapper.setProps({ loading: false })
    expect(wrapper.get('button[type="submit"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.find('button[type="submit"] .spin').exists()).toBe(false)
    expect(wrapper.get('.filter-more').attributes('disabled')).toBeUndefined()
  })
})
