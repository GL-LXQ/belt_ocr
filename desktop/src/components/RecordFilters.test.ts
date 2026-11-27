import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { ElSelect } from 'element-plus'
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
  it('顶部展示快捷状态分段与核心筛选标签，搜索框使用自身的可访问名称', () => {
    const statusLabels = wrapper
      .findAll('.status-segment-btn')
      .map((button) => button.text())
    expect(statusLabels).toEqual(['全部', '待复核', '已复核', '正常'])
    expect(wrapper.get('.status-segment-btn.active').text()).toBe('全部')

    const labels = wrapper
      .findAll('.filter-panel .el-form-item__label')
      .map((label) => label.text())
    expect(labels).toEqual(['机器', '日期'])
    expect(wrapper.find('.search-field .el-form-item__label').exists()).toBe(false)
    expect(wrapper.find('.search-field [aria-label="完整行位数"]').exists()).toBe(true)
    expect(wrapper.get('input[aria-label="搜索识别文字"]').attributes('placeholder')).toBe(
      '搜索识别文字',
    )
  })

  it('点击状态分段按钮更新筛选草稿并发出快捷切换事件', async () => {
    const pendingButton = wrapper
      .findAll('.status-segment-btn')
      .find((button) => button.text() === '待复核')!
    await pendingButton.trigger('click')
    expect(wrapper.emitted('update:modelValue')!.at(-1)).toEqual([
      { ...emptyFilters(), review_status: 'pending' },
    ])
    expect(wrapper.emitted('quickStatus')).toEqual([['pending']])
  })

  it('首次进入显示全部机器和不限位数', async () => {
    await flushPromises()
    const selects = wrapper.findAllComponents(ElSelect)
    expect(selects.map((select) => select.props('modelValue'))).toEqual(['__all__', '__all__'])
    expect(selects[0]!.get('.el-select__placeholder').text()).toBe('全部机器')
    expect(selects[1]!.get('.el-select__placeholder').text()).toBe('不限')
    expect(wrapper.emitted('search')).toBeUndefined()
  })

  it('选择全部选项后业务条件仍然使用空字符串', async () => {
    const cases = [
      { index: 0, field: 'machine_id' },
      { index: 1, field: 'text_length' },
    ] as const
    for (const { index, field } of cases) {
      await wrapper.setProps({ modelValue: { ...emptyFilters(), [field]: '1' } })
      wrapper.findAllComponents(ElSelect)[index]!.vm.$emit('update:modelValue', '__all__')
      await flushPromises()
      expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual(emptyFilters())
    }
  })

  it('默认收起高级筛选，主搜索框位数独立高亮且不计入高级条件数量', async () => {
    const toggle = wrapper.get('.advanced-filter-toggle')
    const panel = wrapper.get('#history-advanced-filters').element as HTMLElement
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('.advanced-count-badge').exists()).toBe(false)
    expect(panel.style.display).toBe('none')
    expect(wrapper.find('#history-advanced-filters [aria-label="完整行位数"]').exists()).toBe(false)

    // 仅选择主搜索框位数时，高亮搜索框前缀且不展开高级筛选抽屉。
    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        text_length: '8',
      },
    })
    expect(wrapper.get('.history-search-composite').classes()).toContain('length-active')
    expect(wrapper.find('.advanced-count-badge').exists()).toBe(false)
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(panel.style.display).toBe('none')

    // 启用备用字与追加条件后自动展开高级筛选，仅统计这两类高级条件。
    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        include_backup_text: true,
        text_length: '8',
        additional_text_conditions: [{ length: '3', text: '731' }],
      },
    })
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(panel.style.display).toBe('')
    expect(wrapper.get('.advanced-count-badge').text()).toBe('2')
  })

  it('选择和输入只更新草稿，提交才触发查询', async () => {
    await wrapper.get('input[aria-label="搜索识别文字"]').setValue('ABC')
    expect(wrapper.emitted('update:modelValue')!.at(-1)).toEqual([
      { ...emptyFilters(), text_query: 'ABC' },
    ])
    wrapper.findAllComponents(ElSelect)[0]!.vm.$emit('update:modelValue', '1')
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')!.at(-1)).toEqual([
      { ...emptyFilters(), machine_id: '1' },
    ])
    expect(wrapper.emitted('search')).toBeUndefined()
    await wrapper.get('form').trigger('submit')
    expect(wrapper.emitted('search')).toEqual([[]])
  })

  it('在主搜索框中选择完整行位数只更新草稿', async () => {
    wrapper.findAllComponents(ElSelect)[1]!.vm.$emit('update:modelValue', 'long')
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')!.at(-1)).toEqual([
      { ...emptyFilters(), text_length: 'long' },
    ])
    expect(wrapper.emitted('search')).toBeUndefined()
  })

  it('按需添加和移除唯一的附加文字条件', async () => {
    const body = new DOMWrapper(document.body)
    await wrapper.get('.advanced-filter-toggle').trigger('click')
    await wrapper.get('.add-text-condition-button').trigger('click')
    await flushPromises()
    await body
      .findAll('.el-dropdown-menu li')
      .find((item) => item.text() === '追加 8 位文字')!
      .trigger('click')
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual({
      ...emptyFilters(),
      additional_text_conditions: [{ length: '8', text: '' }],
    })

    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        additional_text_conditions: [{ length: '8', text: '1234567A' }],
      },
    })
    expect(wrapper.find('[aria-label="8 位文字"]').exists()).toBe(true)
    await wrapper.get('[aria-label="移除 8 位文字条件"]').trigger('click')
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')!.at(-1)![0]).toEqual(emptyFilters())
  })

  it('根据主筛选和已添加条件过滤追加类别', async () => {
    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        text_length: '8',
        additional_text_conditions: [{ length: 'long', text: '' }],
      },
    })
    await wrapper.get('.add-text-condition-button').trigger('click')
    await flushPromises()
    const options = new DOMWrapper(document.body)
      .findAll('.el-dropdown-menu li')
      .map((item) => item.text())
    expect(options).toEqual(['追加 3 位文字', '追加 2 位文字'])
  })

  it('主筛选切换到已添加类别时保留原条件并提示', async () => {
    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        text_length: '8',
        text_query: 'MAIN',
        additional_text_conditions: [{ length: '3', text: 'ABC' }],
      },
    })
    const textLengthSelect = wrapper.findAllComponents(ElSelect)[1]!
    const emittedCount = wrapper.emitted('update:modelValue')?.length ?? 0
    textLengthSelect.vm.$emit('update:modelValue', '3')
    await flushPromises()
    expect(wrapper.emitted('update:modelValue')?.length ?? 0).toBe(emittedCount)
    expect(textLengthSelect.props('modelValue')).toBe('8')
    expect(new DOMWrapper(document.body).find('.el-message').text()).toContain('该类别已添加')
  })

  it('全部类别已使用时隐藏追加入口', async () => {
    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        additional_text_conditions: [
          { length: 'long', text: '' },
          { length: '8', text: '' },
          { length: '3', text: '' },
          { length: '2', text: '' },
        ],
      },
    })
    expect(wrapper.find('.add-text-condition-button').exists()).toBe(false)
    expect(wrapper.find('.additional-text-hint').text()).toBe('已添加全部文字条件')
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

  it('搜索框与追加输入框含非字母数字时标红，空格和纯空白不标红', async () => {
    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        text_query: '4226152-E',
        additional_text_conditions: [{ length: '3', text: '中1' }],
      },
    })
    expect(wrapper.get('input[aria-label="搜索识别文字"]').attributes('aria-invalid')).toBe('true')
    expect(wrapper.get('input[aria-label="3 位文字"]').attributes('aria-invalid')).toBe('true')
    expect(wrapper.findAll('.search-input-invalid')).toHaveLength(2)

    await wrapper.setProps({
      modelValue: {
        ...emptyFilters(),
        text_query: ' VEGA X 6EPJ 1152 ',
        additional_text_conditions: [
          { length: '3', text: ' 0 0 1 ' },
          { length: '2', text: '   ' },
        ],
      },
    })
    expect(wrapper.get('input[aria-label="搜索识别文字"]').attributes('aria-invalid')).toBe('false')
    expect(wrapper.get('input[aria-label="3 位文字"]').attributes('aria-invalid')).toBe('false')
    expect(wrapper.get('input[aria-label="2 位文字"]').attributes('aria-invalid')).toBe('false')
    expect(wrapper.findAll('.search-input-invalid')).toHaveLength(0)
  })
})
