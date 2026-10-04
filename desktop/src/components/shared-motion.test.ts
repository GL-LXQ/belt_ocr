import { afterEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { defineComponent, ref } from 'vue'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import AppDialog from './AppDialog.vue'
import DateRangeFilter from './DateRangeFilter.vue'
import PaginationBar from './PaginationBar.vue'
import StatePanel from './StatePanel.vue'

const stylesheet = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
const dateSource = readFileSync(
  resolve(process.cwd(), 'src/components/DateRangeFilter.vue'),
  'utf8',
)
const mounted: VueWrapper[] = []
const body = new DOMWrapper(document.body)

/**
 * 为真实 Reka Presence 提供动画名称，不模拟视觉帧或像素。
 * Args: reducedMotion: 是否模拟减少运动时的无动画计算样式。
 * Returns: undefined // 保留真实样式读取，只补充当前入场和退出名称
 */
function installPresenceStyles(reducedMotion = false) {
  const originalGetComputedStyle = window.getComputedStyle.bind(window)
  vi.stubGlobal('getComputedStyle', (element: Element) => {
    const styles = originalGetComputedStyle(element)
    return new Proxy(styles, {
      get(target, property) {
        if (property === 'animationName') {
          if (reducedMotion || element.getAttribute('data-motion') === 'immediate') return 'none'
          const opening = element.getAttribute('data-state') === 'open'
          if (element.classList.contains('dialog-panel'))
            return opening ? 'dialog-in' : 'dialog-out'
          if (element.classList.contains('dialog-overlay')) return opening ? 'fade-in' : 'fade-out'
          if (element.classList.contains('date-range-popover'))
            return opening ? 'popover-in' : 'popover-out'
        }
        const value = Reflect.get(target, property, target)
        return typeof value === 'function' ? value.bind(target) : value
      },
    })
  })
  vi.stubGlobal('CSS', { ...CSS, escape: (value: string) => value })
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  )
}

/**
 * 发送指定名称的动画生命周期事件。
 * Args: element: 实际浮层节点。type: 事件类型。name: CSS 动画名称。
 * Returns: undefined // Presence 收到该节点的动画事件
 */
function dispatchAnimation(element: Element, type: string, name: string) {
  const event = new Event(type, { bubbles: true })
  Object.defineProperty(event, 'animationName', { value: name })
  element.dispatchEvent(event)
}

/**
 * 挂载带真实入口、表单和关闭状态的公共对话框。
 * Args: immediate: 是否立即显示故障内容。
 * Returns: VueWrapper // 可从入口操作的真实对话框包装器
 */
function mountDialog(immediate = false) {
  const wrapper = mount(
    defineComponent({
      components: { AppDialog },
      setup() {
        return { open: ref(false), immediate }
      },
      template: `<button class="opener" @click="open = true">打开</button>
      <button class="another-control">其他操作</button>
      <AppDialog v-model:open="open" title="测试对话框" :immediate="immediate">
        <input aria-label="编辑内容" value="未提交草稿" />
      </AppDialog>`,
    }),
    { attachTo: document.body },
  )
  mounted.push(wrapper)
  return wrapper
}

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
  document.body.style.pointerEvents = ''
})

describe('共享动效约束', () => {
  it('集中声明短时长、独立退出时长和自然缓动，不使用全属性过渡', () => {
    for (const [token, duration] of [
      ['press', 100],
      ['state', 160],
      ['popover', 180],
      ['dialog', 200],
      ['exit', 120],
    ]) {
      expect(stylesheet).toContain(`--motion-${token}: ${duration}ms;`)
    }
    expect(stylesheet).toContain('--motion-ease: cubic-bezier(0.2, 0.8, 0.2, 1)')
    expect(stylesheet).not.toMatch(/transition:\s*all\b/)
    expect(stylesheet).toContain('transform: scale(0.98)')
    expect(stylesheet).not.toContain('animation-delay:')
    expect(dateSource).not.toContain('setTimeout')
  })

  it('所有真实浮层同时声明打开、关闭、原点和关闭后的点击防护', () => {
    for (const selector of [
      'dialog-overlay',
      'dialog-panel',
      'machine-enabled-menu',
      'abnormal-handling-menu',
    ]) {
      expect(stylesheet).toContain(`.${selector}[data-state='open']`)
      expect(stylesheet).toContain(`.${selector}[data-state='closed']`)
    }
    expect(stylesheet).toContain(
      'transform-origin: var(--reka-dropdown-menu-content-transform-origin)',
    )
    expect(stylesheet).toContain('pointer-events: none !important')
    expect(dateSource).toContain(".date-range-popover[data-state='open']")
    expect(dateSource).toContain(".date-range-popover[data-state='closed']")
    expect(dateSource).toContain('transform-origin: var(--reka-popover-content-transform-origin)')
  })

  it('减少运动关闭所有动画、过渡和按压缩放，保留静态加载与折叠状态', () => {
    const reducedMotion = stylesheet
      .split('@media (prefers-reduced-motion: reduce)')[1]
      .split('.form-fieldset')[0]
    expect(reducedMotion).toContain('animation: none !important')
    expect(reducedMotion).toContain('transition: none !important')
    expect(reducedMotion).toContain('transform: none !important')
    expect(reducedMotion).toContain('opacity: 1')
    expect(stylesheet).toContain(".filter-disclosure[data-state='open']")
    expect(stylesheet).toContain('grid-template-rows: 1fr')
    expect(stylesheet).toContain(".dialog-panel[data-motion='immediate']")
  })
})

describe('真实公共控件的中断行为', () => {
  it('Esc 关闭立即禁用内容并恢复入口，退出未完成即可重开同一对话框', async () => {
    installPresenceStyles()
    const wrapper = mountDialog()
    const opener = wrapper.get('.opener')
    ;(opener.element as HTMLButtonElement).focus()
    await opener.trigger('click')
    await flushPromises()
    const panel = body.get('.dialog-panel').element
    dispatchAnimation(panel, 'animationstart', 'dialog-in')
    expect(body.get('.dialog-panel').attributes('inert')).toBeUndefined()
    expect(panel.contains(document.activeElement)).toBe(true)
    expect(document.body.style.pointerEvents).toBe('none')

    // 关闭状态马上阻止交互，底层入口不等退出动画完成。
    await body.get('.dialog-panel').trigger('keydown', { key: 'Escape' })
    await flushPromises()
    expect(body.get('.dialog-panel').element).toBe(panel)
    expect(body.get('.dialog-panel').attributes('data-state')).toBe('closed')
    expect(body.get('.dialog-panel').attributes('inert')).toBeDefined()
    expect(body.get('.dialog-panel').attributes('aria-hidden')).toBe('true')
    expect(document.activeElement).toBe(opener.element)
    expect(document.body.style.pointerEvents).not.toBe('none')

    // 退出过程被重开取消，旧动画结束不得卸载或重置表单。
    await opener.trigger('click')
    await flushPromises()
    expect(body.findAll('.dialog-panel')).toHaveLength(1)
    expect(body.get('.dialog-panel').element).toBe(panel)
    expect(body.get('.dialog-panel').attributes('inert')).toBeUndefined()
    expect(panel.contains(document.activeElement)).toBe(true)
    dispatchAnimation(panel, 'animationend', 'dialog-out')
    await flushPromises()
    expect(body.get('.dialog-panel').attributes('data-state')).toBe('open')
    expect((body.get('[aria-label="编辑内容"]').element as HTMLInputElement).value).toBe(
      '未提交草稿',
    )

    // 真正退出只卸载当前浮层，不抢走用户已经移到其他入口的焦点。
    await body.get('[aria-label="关闭对话框"]').trigger('click')
    await flushPromises()
    const anotherControl = wrapper.get('.another-control').element as HTMLButtonElement
    anotherControl.focus()
    dispatchAnimation(panel, 'animationend', 'dialog-out')
    dispatchAnimation(body.get('.dialog-overlay').element, 'animationend', 'fade-out')
    await flushPromises()
    expect(body.find('.dialog-panel').exists()).toBe(false)
    expect(opener.element.closest('[aria-hidden="true"]')).toBeNull()
    expect(document.activeElement).toBe(anotherControl)
  })

  it('旧对话框退出时打开另一个对话框，旧回调不抢走新焦点', async () => {
    installPresenceStyles()
    const wrapper = mount(
      defineComponent({
        components: { AppDialog },
        setup() {
          return { first: ref(false), second: ref(false) }
        },
        template: `<button class="opener" @click="first = true">打开</button>
        <AppDialog v-model:open="first" title="第一个" content-class="first-dialog">
          <button class="switch-dialog" @click="first = false; second = true">切换对话框</button>
        </AppDialog>
        <AppDialog v-model:open="second" title="第二个" content-class="second-dialog" />`,
      }),
      { attachTo: document.body },
    )
    mounted.push(wrapper)
    ;(wrapper.get('.opener').element as HTMLButtonElement).focus()
    await wrapper.get('.opener').trigger('click')
    await flushPromises()
    const firstPanel = body.get('.first-dialog').element
    dispatchAnimation(firstPanel, 'animationstart', 'dialog-in')
    await body.get('.switch-dialog').trigger('click')
    await flushPromises()
    const secondPanel = body.get('.second-dialog').element
    expect(secondPanel.contains(document.activeElement)).toBe(true)
    dispatchAnimation(firstPanel, 'animationend', 'dialog-out')
    dispatchAnimation(
      body.get('.dialog-overlay[data-state="closed"]').element,
      'animationend',
      'fade-out',
    )
    await flushPromises()
    expect(body.find('.first-dialog').exists()).toBe(false)
    expect(secondPanel.contains(document.activeElement)).toBe(true)
    expect(body.get('.second-dialog').attributes('data-state')).toBe('open')
  })

  it('故障对话框不等待任何动画事件即可显示和关闭', async () => {
    installPresenceStyles()
    const wrapper = mountDialog(true)
    await wrapper.get('.opener').trigger('click')
    await flushPromises()
    expect(body.get('.dialog-panel').attributes('data-motion')).toBe('immediate')
    expect(body.get('.dialog-overlay').attributes('data-motion')).toBe('immediate')
    await body.get('[aria-label="关闭对话框"]').trigger('click')
    await flushPromises()
    expect(body.find('.dialog-panel').exists()).toBe(false)
    expect(wrapper.get('.opener').element.closest('[aria-hidden="true"]')).toBeNull()
  })

  it('减少运动时普通对话框立即卸载并完整恢复背景访问', async () => {
    installPresenceStyles(true)
    const wrapper = mountDialog()
    ;(wrapper.get('.opener').element as HTMLButtonElement).focus()
    await wrapper.get('.opener').trigger('click')
    await flushPromises()
    expect(body.get('.dialog-panel').attributes('data-state')).toBe('open')
    await body.get('.dialog-panel').trigger('keydown', { key: 'Escape' })
    await flushPromises()
    expect(body.find('.dialog-panel').exists()).toBe(false)
    expect(body.find('.dialog-overlay').exists()).toBe(false)
    expect(document.activeElement).toBe(wrapper.get('.opener').element)
    expect(wrapper.get('.opener').element.closest('[aria-hidden="true"]')).toBeNull()
    expect(document.body.style.pointerEvents).not.toBe('none')
  })

  it('日期退出保留已显示草稿但禁用交互，快速重开重新读取页面条件', async () => {
    installPresenceStyles()
    const wrapper = mount(DateRangeFilter, {
      attachTo: document.body,
      props: { startDate: '2026-10-02', endDate: '2026-10-04' },
    })
    mounted.push(wrapper)
    await wrapper.get('.date-range-trigger').trigger('click')
    await flushPromises()
    const panel = body.get('.date-range-popover').element
    dispatchAnimation(panel, 'animationstart', 'popover-in')
    await body.get('[aria-label="清除结束日期"]').trigger('click')
    await body.get('.date-range-popover').trigger('keydown', { key: 'Escape' })
    await flushPromises()
    expect(body.get('.date-range-popover').attributes('data-state')).toBe('closed')
    expect(body.get('.date-range-popover').attributes('inert')).toBeDefined()
    expect(body.findAll('.endpoint-select')[1].text()).toBe('结束不限')
    expect(document.activeElement).toBe(wrapper.get('.date-range-trigger').element)
    expect(wrapper.emitted('update:range')).toBeUndefined()

    // 重新打开不等待退出事件，也不沿用已取消的草稿。
    await wrapper.get('.date-range-trigger').trigger('click')
    await flushPromises()
    expect(body.get('.date-range-popover').element).toBe(panel)
    expect(body.get('.date-range-popover').attributes('inert')).toBeUndefined()
    expect(body.findAll('.endpoint-select')[1].text()).toBe('结束2026-10-04')
    expect(panel.contains(document.activeElement)).toBe(true)
    dispatchAnimation(panel, 'animationend', 'popover-out')
    await flushPromises()
    expect(body.get('.date-range-popover').attributes('data-state')).toBe('open')
  })

  it('状态面板立即展示错误，加载结束不保留旋转图标或延迟空状态', async () => {
    const wrapper = mount(StatePanel, { props: { loading: true } })
    mounted.push(wrapper)
    expect(wrapper.get('.state-panel').attributes('data-state')).toBe('loading')
    expect(wrapper.find('.spin').exists()).toBe(true)
    await wrapper.setProps({ error: '连接中断' })
    expect(wrapper.get('[role="alert"]').text()).toContain('连接中断')
    expect(wrapper.get('[role="alert"]').attributes('aria-busy')).toBe('false')
    expect(wrapper.get('strong').text()).toBe('暂时无法读取')
    expect(wrapper.find('.spin').exists()).toBe(false)
    await wrapper.get('button').trigger('click')
    expect(wrapper.emitted('retry')).toEqual([[]])
    await wrapper.setProps({ loading: false, error: '', empty: true })
    expect(wrapper.get('.state-panel').attributes('data-state')).toBe('empty')
    expect(wrapper.find('.spin').exists()).toBe(false)
    await wrapper.setProps({ empty: false })
    expect(wrapper.find('.state-panel').exists()).toBe(false)
  })

  it('分页只在实际读取时禁用，结束后立即接受下一次请求', async () => {
    const wrapper = mount(PaginationBar, { props: { page: 2, pages: 3, total: 50, loading: true } })
    mounted.push(wrapper)
    expect(wrapper.get('nav').attributes('aria-busy')).toBe('true')
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    expect(wrapper.emitted('change')).toBeUndefined()
    await wrapper.setProps({ loading: false })
    expect(wrapper.get('nav').attributes('aria-busy')).toBe('false')
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    expect(wrapper.emitted('change')).toEqual([[3]])
    await wrapper.setProps({ page: 3 })
    expect(wrapper.get('[aria-label="下一页"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[aria-live="polite"]').text()).toContain('第 3 / 3 页')
  })
})
