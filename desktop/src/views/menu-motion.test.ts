import { AbnormalHandlingStatus } from '../lib/types'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { api } from '../lib/api'
import { finishDropdownMotionFocus } from '../lib/menuMotion'
import { runtime } from '../composables/useRuntime'
import MachinesView from './MachinesView.vue'
import AbnormalView from './AbnormalView.vue'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

const stylesheet = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')

vi.mock('../lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const mounted: VueWrapper[] = []
let animatedMenus = true
const body = new DOMWrapper(document.body)
const cases = [
  {
    name: '机器启用状态',
    view: MachinesView,
    trigger: '.machine-enabled-trigger',
    menu: '.machine-enabled-menu',
  },
  {
    name: '异常处理状态',
    view: AbnormalView,
    trigger: '.abnormal-handling-trigger',
    menu: '.abnormal-handling-menu',
  },
] as const

/**
 * 发送真实 Presence 节点的动画事件。
 * Args: element: 菜单节点。type: 事件名称。name: CSS 动画名称。
 * Returns: undefined // 菜单 Presence 已收到事件
 */
function dispatchAnimation(element: Element, type: string, name: string) {
  const event = new Event(type, { bubbles: true })
  Object.defineProperty(event, 'animationName', { value: name })
  element.dispatchEvent(event)
}

/**
 * 挂载真实状态菜单并通过键盘打开。
 * Args: entry: 机器或异常页面配置。
 * Returns:
 *   object // 实际页面和菜单元素
 *     wrapper // 页面包装器
 *     trigger // 菜单触发按钮
 *     menu // 持有真实 Reka Presence 的菜单
 */
async function openMenu(entry: (typeof cases)[number]) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', component: entry.view }],
  })
  await router.push('/')
  await router.isReady()
  const wrapper = mount(entry.view, { attachTo: document.body, global: { plugins: [router] } })
  mounted.push(wrapper)
  await flushPromises()
  const trigger = wrapper.get(entry.trigger)
  ;(trigger.element as HTMLElement).focus()
  await trigger.trigger('keydown', { key: 'ArrowDown', code: 'ArrowDown' })
  await flushPromises()
  await new Promise((resolve) => setTimeout(resolve, 0))
  const menu = body.get(entry.menu)
  dispatchAnimation(menu.element, 'animationstart', 'surface-in')
  return { wrapper, trigger, menu }
}

beforeEach(() => {
  animatedMenus = true
  runtime.value = null
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path) => {
      if (path === '/machines')
        return {
          machines: [
            {
              id: 1,
              machine_name: '一号机',
              camera_serial: 'CAM1',
              frequency_meter_serial: 'METER1',
              enabled: true,
              remark: '',
            },
          ],
        }
      if (path === '/abnormal-events/machines') return { machine_ids: ['1'] }
      if (path.startsWith('/abnormal-events'))
        return {
          events: [
            {
              abnormal_event_id: 31,
              machine_id: '1',
              cycle_id: null,
              create_time: 1791021600,
              update_time: 1791021600,
              handling_status: AbnormalHandlingStatus.PENDING,
              reason: '请检查',
              event_type: null,
              event_id: null,
              detail: '串口超时',
              frequency_meter_serial: null,
              frequency_value_hz: null,
              capacity: null,
              occupied: null,
            },
          ],
          page: 1,
          page_size: 20,
          total: 1,
          total_pages: 1,
        }
      throw new Error(`未配置接口：${path}`)
    })
  // 只补充动画名称，让真实 Reka Presence 等待真实结束事件。
  const originalGetComputedStyle = window.getComputedStyle.bind(window)
  vi.stubGlobal('getComputedStyle', (element: Element) => {
    const styles = originalGetComputedStyle(element)
    return new Proxy(styles, {
      get(target, property) {
        if (property === 'animationName' && cases.some((entry) => element.matches(entry.menu)))
          return animatedMenus
            ? element.getAttribute('data-state') === 'open'
              ? 'surface-in'
              : 'surface-out'
            : 'none'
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
})

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.useRealTimers()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
  document.body.style.pointerEvents = ''
})

describe.each(cases)('$name 菜单中断', (entry) => {
  it('Escape 立即回到入口，ArrowDown 重开退出中的同一菜单并聚焦选项', async () => {
    const { trigger, menu } = await openMenu(entry)
    expect(menu.element.contains(document.activeElement)).toBe(true)
    expect(menu.attributes('aria-labelledby')).toBe(trigger.attributes('id'))
    if (entry.view === MachinesView) {
      expect(trigger.find('.machine-enabled-chevron').exists()).toBe(true)
      expect(stylesheet).toContain(
        ".machine-enabled-trigger[data-state='open'] > .machine-enabled-chevron",
      )
    }
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await menu.trigger('keydown', { key: 'Escape' })
    await flushPromises()
    expect(body.get(entry.menu).attributes('data-state')).toBe('closed')
    expect(body.get(entry.menu).attributes('inert')).toBeDefined()
    expect(document.activeElement).toBe(trigger.element)

    // 无需等待退出事件或计时器即可继续同一组键盘操作。
    await trigger.trigger('keydown', { key: 'ArrowDown', code: 'ArrowDown' })
    await flushPromises()
    expect(body.get(entry.menu).element).toBe(menu.element)
    expect(body.get(entry.menu).attributes('inert')).toBeUndefined()
    expect(document.activeElement?.getAttribute('role')).toBe('menuitem')
    dispatchAnimation(menu.element, 'animationend', 'surface-out')
    await flushPromises()
    await vi.runOnlyPendingTimersAsync()
    expect(body.get(entry.menu).attributes('data-state')).toBe('open')
    expect(menu.element.contains(document.activeElement)).toBe(true)
    expect(vi.mocked(api).mock.calls.every(([, options]) => !options?.method)).toBe(true)
  })

  it('外部点击关闭后的退出回调不抢回外部控件焦点', async () => {
    const { menu } = await openMenu(entry)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const anotherControl = document.createElement('button')
    document.body.append(anotherControl)
    const outside = new DOMWrapper(anotherControl)
    await outside.trigger('pointerdown', { pointerType: 'mouse', button: 0 })
    anotherControl.focus()
    await outside.trigger('click')
    await flushPromises()
    expect(body.get(entry.menu).attributes('data-state')).toBe('closed')
    dispatchAnimation(menu.element, 'animationend', 'surface-out')
    await flushPromises()
    await vi.runOnlyPendingTimersAsync()
    expect(body.find(entry.menu).exists()).toBe(false)
    expect(document.activeElement).toBe(anotherControl)
  })

  it('减少运动时 Escape 无需动画或计时器即可卸载菜单并恢复焦点', async () => {
    animatedMenus = false
    const { menu, trigger } = await openMenu(entry)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await menu.trigger('keydown', { key: 'Escape' })
    await flushPromises()
    expect(body.find(entry.menu).exists()).toBe(false)
    expect(document.activeElement).toBe(trigger.element)
  })

  it('退出中鼠标重开也恢复菜单焦点，真正退出后不抢外部焦点', async () => {
    const { trigger, menu } = await openMenu(entry)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await menu.trigger('keydown', { key: 'Escape' })
    await flushPromises()
    await trigger.trigger('click')
    await flushPromises()
    expect(body.get(entry.menu).element).toBe(menu.element)
    expect(menu.element.contains(document.activeElement)).toBe(true)

    // 外部操作已取得焦点时，退出完成及旧计时器均不改变焦点。
    await menu.trigger('keydown', { key: 'Escape' })
    await flushPromises()
    const anotherControl = document.createElement('button')
    document.body.append(anotherControl)
    anotherControl.focus()
    dispatchAnimation(menu.element, 'animationend', 'surface-out')
    await flushPromises()
    await vi.runOnlyPendingTimersAsync()
    expect(body.find(entry.menu).exists()).toBe(false)
    expect(document.activeElement).toBe(anotherControl)
  })
})

describe('菜单常规关闭焦点', () => {
  it('普通选择可恢复可用入口，禁用入口与已经转移的焦点保持不变', () => {
    const trigger = document.createElement('button')
    trigger.id = 'menu-trigger'
    const menu = document.createElement('div')
    menu.setAttribute('role', 'menu')
    menu.setAttribute('aria-labelledby', trigger.id)
    menu.dataset.state = 'closed'
    document.body.append(trigger, menu)
    const event = new Event('close-auto-focus', { cancelable: true })
    Object.defineProperty(event, 'target', { value: menu })
    finishDropdownMotionFocus(event)
    expect(event.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(trigger)

    // 保存期间禁用入口不被强行聚焦。
    trigger.blur()
    trigger.disabled = true
    finishDropdownMotionFocus(event)
    expect(document.activeElement).toBe(document.body)
    trigger.disabled = false
    const anotherControl = document.createElement('button')
    document.body.append(anotherControl)
    anotherControl.focus()
    finishDropdownMotionFocus(event)
    expect(document.activeElement).toBe(anotherControl)
  })
})
