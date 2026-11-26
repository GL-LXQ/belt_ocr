import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { ElDatePicker, ElPopover } from 'element-plus'
import DateRangeFilter from './DateRangeFilter.vue'

let wrapper: VueWrapper
const body = new DOMWrapper(document.body)

/**
 * 打开日期草稿并等待浮层初始化。
 * Args: 无。
 * Returns: Promise<void> // 浮层草稿已初始化
 */
async function openDraft() {
  await wrapper.get('.date-range-trigger').trigger('click')
  await new Promise((resolve) => setTimeout(resolve, 0))
  await flushPromises()
}

/**
 * 点击草稿中的确认、取消或快捷范围。
 * Args: label: 按钮显示文字。
 * Returns: Promise<void> // 草稿控件已更新
 */
async function clickDraftButton(label: string) {
  const button = body
    .get('.date-range-draft')
    .findAll('button')
    .find((button) => button.text() === label)!
  await button.trigger('click')
  await new Promise((resolve) => setTimeout(resolve, 0))
  await flushPromises()
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date(2026, 9, 4, 0, 30))
  wrapper = mount(DateRangeFilter, {
    attachTo: document.body,
    props: { startDate: '', endDate: '' },
  })
})
afterEach(() => {
  wrapper.unmount()
  vi.useRealTimers()
  document.body.innerHTML = ''
})

describe('Element Plus 日期草稿', () => {
  it('确认才一次性提交日期字符串，日期控件不提交外层查询', async () => {
    await openDraft()
    const pickers = wrapper.findAllComponents(ElDatePicker)
    pickers[0].vm.$emit('update:modelValue', '2026-10-02')
    pickers[1].vm.$emit('update:modelValue', '2026-10-04')
    await flushPromises()
    expect(wrapper.emitted('update:range')).toBeUndefined()
    expect(pickers.every((picker) => picker.props('valueFormat') === 'YYYY-MM-DD')).toBe(true)
    await clickDraftButton('确定')
    expect(wrapper.emitted('update:range')).toEqual([
      [{ start_date: '2026-10-02', end_date: '2026-10-04' }],
    ])
    expect(wrapper.findComponent(ElPopover).props('visible')).toBe(false)
  })

  it.each([
    ['2026-10-02', null, { start_date: '2026-10-02', end_date: '' }],
    [null, '2026-10-04', { start_date: '', end_date: '2026-10-04' }],
    [null, null, { start_date: '', end_date: '' }],
  ])('允许单端和空范围 %s / %s', async (start, end, expected) => {
    await openDraft()
    const pickers = wrapper.findAllComponents(ElDatePicker)
    pickers[0].vm.$emit('update:modelValue', start)
    pickers[1].vm.$emit('update:modelValue', end)
    await flushPromises()
    await clickDraftButton('确定')
    expect(wrapper.emitted('update:range')!.at(-1)).toEqual([expected])
  })

  it('逆序日期保留原值并禁用确认，清除端点后恢复', async () => {
    await wrapper.setProps({ startDate: '2026-10-05', endDate: '2026-10-04' })
    await openDraft()
    const confirm = body.findAll('button').find((button) => button.text() === '确定')!
    expect(confirm.attributes('disabled')).toBeDefined()
    expect(body.get('.el-alert').text()).toContain('开始日期不能晚于结束日期')
    wrapper.findAllComponents(ElDatePicker)[1].vm.$emit('update:modelValue', null)
    await flushPromises()
    expect(confirm.attributes('disabled')).toBeUndefined()
  })

  it('取消丢弃草稿，重开读取新的页面条件', async () => {
    await wrapper.setProps({ startDate: '2026-09-28', endDate: '2026-10-04' })
    await openDraft()
    await clickDraftButton('今天')
    await clickDraftButton('取消')
    expect(wrapper.emitted('update:range')).toBeUndefined()
    await wrapper.setProps({ startDate: '2026-09-29' })
    await openDraft()
    expect(
      wrapper.findAllComponents(ElDatePicker).map((picker) => picker.props('modelValue')),
    ).toEqual(['2026-09-29', '2026-10-04'])
  })

  it.each([
    ['今天', '2026-10-04', '2026-10-04'],
    ['近 7 天', '2026-09-28', '2026-10-04'],
    ['近 30 天', '2026-09-05', '2026-10-04'],
  ])('快捷范围 %s 包含本地今天且只修改草稿', async (label, start, end) => {
    await openDraft()
    await clickDraftButton(label)
    expect(wrapper.emitted('update:range')).toBeUndefined()
    await clickDraftButton('确定')
    expect(wrapper.emitted('update:range')!.at(-1)).toEqual([{ start_date: start, end_date: end }])
  })

  it.each([
    ['month', '2024-02', '2024-02-01', '2024-02-29', '2024.02'],
    ['month', '2015-12', '2015-12-01', '2015-12-31', '2015.12'],
    ['year', '2031', '2031-01-01', '2031-12-31', '2031 年'],
  ])('确认 %s 后提交完整自然月或年，重开仍可一键清空', async (mode, value, start, end, label) => {
    await openDraft()
    await body.get(`input[type="radio"][value="${mode}"]`).setValue(true)
    const picker = wrapper.getComponent(ElDatePicker)
    expect(picker.props('type')).toBe(mode)
    picker.vm.$emit('update:modelValue', value)
    await flushPromises()
    expect(wrapper.emitted('update:range')).toBeUndefined()
    await clickDraftButton('确定')
    expect(wrapper.emitted('update:range')?.at(-1)).toEqual([{ start_date: start, end_date: end }])

    // 模拟父页面接收日期条件，检查摘要和再次打开的草稿。
    await wrapper.setProps({ startDate: start, endDate: end })
    expect(wrapper.get('.date-range-trigger').text()).toBe(label)
    await openDraft()
    expect(wrapper.getComponent(ElDatePicker).props('modelValue')).toBe(value)
    await clickDraftButton('不限时间')
    expect(wrapper.emitted('update:range')?.at(-1)).toEqual([{ start_date: '', end_date: '' }])
    expect(wrapper.getComponent(ElPopover).props('visible')).toBe(false)
    await wrapper.setProps({ startDate: '', endDate: '' })
    expect(wrapper.get('.date-range-trigger').text()).toBe('不限时间')
  })

  it.each([
    ['2026-09-28', '2026-10-04', '2026.09.28 至 10.04'],
    ['2025-12-30', '2026-01-02', '2025.12.30 至 2026.01.02'],
    ['2026-09-28', '', '2026.09.28 起'],
    ['', '2026-10-04', '截至 2026.10.04'],
    ['', '', '不限时间'],
  ])('日期摘要 %s / %s 保持原有格式', async (startDate, endDate, label) => {
    await wrapper.setProps({ startDate, endDate })
    expect(wrapper.get('.date-range-trigger').text()).toBe(label)
    expect(wrapper.get('.date-range-trigger').attributes('aria-label')).toBe(`日期范围：${label}`)
  })
})
