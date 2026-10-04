import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import DateRangeFilter from './DateRangeFilter.vue'

let wrapper: VueWrapper
const body = new DOMWrapper(document.body)

/**
 * 点击真实浮层中的按钮并等待组件更新。
 * Args: label: 按钮的完整文字。
 * Returns: Promise<void> // 点击后的组件更新已完成
 */
async function clickButton(label: string) {
  const button = body
    .get('.date-range-popover')
    .findAll('button')
    .find((candidate) => candidate.text() === label)!
  await button.trigger('click')
  await flushPromises()
}

/**
 * 打开日期浮层并等待外部点击监听注册。
 * Args: 无。
 * Returns: Promise<void> // 真实浮层已打开
 */
async function openPopover() {
  await wrapper.get('.date-range-trigger').trigger('click')
  await flushPromises()
  await new Promise((resolve) => setTimeout(resolve, 0))
}

beforeEach(() => {
  // 只固定本地时钟，保留浮层使用的异步计时器。
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date(2026, 9, 4, 0, 30))
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  )
  wrapper = mount(DateRangeFilter, {
    attachTo: document.body,
    props: { startDate: '', endDate: '' },
  })
})

afterEach(() => {
  wrapper.unmount()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('日期范围草稿', () => {
  it('浮层面板携带组件作用域标记，背景和边框样式能够匹配', async () => {
    await openPopover()

    // 核对浮层面板与内部节点使用相同的样式作用域。
    const scopeAttribute = Object.keys(body.get('.date-endpoints').attributes()).find((attribute) =>
      attribute.startsWith('data-v-'),
    )!
    expect(scopeAttribute).toBeDefined()
    expect(body.get('.date-range-popover').element.hasAttribute(scopeAttribute)).toBe(true)
  })

  it('选开始后切换结束，选完保持打开，确定才提交两个端点', async () => {
    await openPopover()
    await body.get('[data-value="2026-10-02"]:not([data-outside-view])').trigger('click')
    expect(body.get('.date-endpoint.active').text()).toContain('结束')
    await body.get('[data-value="2026-10-04"]:not([data-outside-view])').trigger('click')
    expect(wrapper.emitted('update:range')).toBeUndefined()
    expect(wrapper.props()).toMatchObject({ startDate: '', endDate: '' })
    expect(body.find('.date-range-popover').exists()).toBe(true)

    // 检查端点和区间标记，不验收视觉效果。
    expect(body.get('[data-value="2026-10-02"]').classes()).toContain('range-endpoint')
    expect(body.get('[data-value="2026-10-03"]').classes()).toContain('range-middle')
    await clickButton('确定')
    expect(wrapper.emitted('update:range')).toEqual([
      [{ start_date: '2026-10-02', end_date: '2026-10-04' }],
    ])
    expect(body.find('.date-range-popover').exists()).toBe(false)
    expect(document.activeElement).toBe(wrapper.get('.date-range-trigger').element)
  })

  it.each(['取消', 'Esc', '外部点击'])('%s 丢弃草稿，重新打开读取页面当前值', async (method) => {
    await wrapper.setProps({ startDate: '2026-09-28', endDate: '2026-10-04' })
    await openPopover()
    await clickButton('今天')
    if (method === '取消') await clickButton('取消')
    if (method === 'Esc')
      await body.get('.date-range-popover').trigger('keydown', { key: 'Escape' })
    if (method === '外部点击') {
      await body.trigger('pointerdown', { pointerType: 'mouse', button: 0 })
      await body.trigger('click')
    }
    await flushPromises()
    expect(body.find('.date-range-popover').exists()).toBe(false)
    expect(wrapper.emitted('update:range')).toBeUndefined()

    // 页面条件更新后，重开浮层使用新条件。
    await wrapper.setProps({ startDate: '2026-09-29' })
    await openPopover()
    expect(body.findAll('.endpoint-select').map((endpoint) => endpoint.text())).toEqual([
      '开始2026-09-29',
      '结束2026-10-04',
    ])
  })

  it('完整、跨年、单端和空范围按约定显示', async () => {
    for (const [startDate, endDate, label] of [
      ['2026-09-28', '2026-10-04', '2026.09.28 至 10.04'],
      ['2025-12-30', '2026-01-02', '2025.12.30 至 2026.01.02'],
      ['2026-09-28', '', '2026.09.28 起'],
      ['', '2026-10-04', '截至 2026.10.04'],
      ['', '', '不限时间'],
    ]) {
      await wrapper.setProps({ startDate, endDate })
      expect(wrapper.get('.date-range-trigger').text()).toBe(label)
      expect(wrapper.get('.date-range-trigger').attributes('title')).toBe(label)
      expect(wrapper.get('.date-range-trigger').attributes('aria-label')).toBe(`日期范围：${label}`)
    }
  })

  it('允许分别清除端点和提交单端或空范围，逆序不调整日期并禁用确定', async () => {
    await wrapper.setProps({ startDate: '2026-10-02', endDate: '2026-10-04' })
    await openPopover()
    await body.get('[data-value="2026-10-05"]').trigger('click')
    expect(body.get('[role="alert"]').text()).toBe('开始日期不能晚于结束日期')
    expect(body.findAll('.endpoint-select').map((endpoint) => endpoint.text())).toEqual([
      '开始2026-10-05',
      '结束2026-10-04',
    ])
    expect(
      body
        .findAll('button')
        .find((button) => button.text() === '确定')!
        .attributes('disabled'),
    ).toBeDefined()

    // 清除结束端点后提交仅开始范围。
    await body.get('[aria-label="清除结束日期"]').trigger('click')
    expect(body.find('[role="alert"]').exists()).toBe(false)
    await clickButton('确定')
    expect(wrapper.emitted('update:range')!.at(-1)).toEqual([
      { start_date: '2026-10-05', end_date: '' },
    ])

    // 清除开始端点后提交仅结束范围。
    await openPopover()
    await body.get('[aria-label="清除开始日期"]').trigger('click')
    await clickButton('确定')
    expect(wrapper.emitted('update:range')!.at(-1)).toEqual([
      { start_date: '', end_date: '2026-10-04' },
    ])

    // 清除两个端点后提交空范围。
    await openPopover()
    await body.get('[aria-label="清除开始日期"]').trigger('click')
    await body.get('[aria-label="清除结束日期"]').trigger('click')
    await clickButton('确定')
    expect(wrapper.emitted('update:range')!.at(-1)).toEqual([{ start_date: '', end_date: '' }])
  })

  it('快捷范围包含本地今天并跨月计算，快捷选择不提交也不关闭', async () => {
    for (const [label, startDate, endDate] of [
      ['今天', '2026-10-04', '2026-10-04'],
      ['近 7 天', '2026-09-28', '2026-10-04'],
      ['近 30 天', '2026-09-05', '2026-10-04'],
      ['不限时间', '', ''],
    ]) {
      await openPopover()
      const previousCount = wrapper.emitted('update:range')?.length ?? 0
      await clickButton(label)
      expect(wrapper.emitted('update:range')?.length ?? 0).toBe(previousCount)
      expect(body.find('.date-range-popover').exists()).toBe(true)
      await clickButton('确定')
      expect(wrapper.emitted('update:range')!.at(-1)).toEqual([
        { start_date: startDate, end_date: endDate },
      ])
    }
  })

  it('主动切换端点后支持日历键盘选择，Esc 关闭返回触发按钮', async () => {
    await wrapper.setProps({ startDate: '2026-10-02', endDate: '2026-10-04' })
    await openPopover()
    await body.findAll('.endpoint-select')[1].trigger('click')
    const day = body.get('[data-value="2026-10-04"]')
    await day.trigger('keydown', { key: 'ArrowRight', code: 'ArrowRight' })
    expect(document.activeElement?.getAttribute('data-value')).toBe('2026-10-05')
    await body.get('[data-value="2026-10-05"]').trigger('keydown', { key: 'Enter', code: 'Enter' })
    expect(body.findAll('.endpoint-select')[1].text()).toBe('结束2026-10-05')
    await body.get('.date-range-popover').trigger('keydown', { key: 'Escape' })
    await flushPromises()
    expect(document.activeElement).toBe(wrapper.get('.date-range-trigger').element)
  })
})
