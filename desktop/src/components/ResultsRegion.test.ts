import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, KeepAlive, nextTick, ref } from 'vue'
import { mount, type VueWrapper } from '@vue/test-utils'
import ResultsRegion from './ResultsRegion.vue'

const mounted: VueWrapper[] = []
let frameSequence = 0
let frames: Map<number, FrameRequestCallback>
let resizeCallbacks: ResizeObserverCallback[]
let observers: { observe: ReturnType<typeof vi.fn>; disconnect: ReturnType<typeof vi.fn> }[]
let mediaListeners: Set<EventListener>
let reducedMotion: boolean
let viewportHeight: number | null
let contentWidth: number

/**
 * 返回用于验证布局流程的矩形，不模拟截图或视觉像素。
 * Args: height: 内容高度。width: 内容宽度。
 * Returns: DOMRect // 包含完整矩形边界与尺寸
 */
function createBounds(height: number, width = contentWidth): DOMRect {
  return {
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: width,
    bottom: height,
    width,
    height,
    toJSON: () => ({}),
  }
}

/**
 * 执行当前已排定的动画帧，不额外等待请求或动画时间。
 * Args: 无。
 * Returns: Promise<void> // 当前帧及其 Vue 更新已完成
 */
async function runFrame() {
  const pending = [...frames.values()]
  frames.clear()
  pending.forEach((callback) => callback(performance.now()))
  await nextTick()
}

/**
 * 在指定节点发送带属性名的过渡结束事件。
 * Args: element: 接收事件的节点。propertyName: 完成过渡的 CSS 属性。
 * Returns: undefined // 事件已发送到真实组件处理函数
 */
function endTransition(element: Element, propertyName = 'height') {
  const event = new Event('transitionend', { bubbles: true })
  Object.defineProperty(event, 'propertyName', { value: propertyName })
  element.dispatchEvent(event)
}

/**
 * 更新减少运动设置并通知当前活动组件。
 * Args: matches: 是否启用减少运动。
 * Returns: undefined // 当前设置的 change 事件已发送
 */
function changeMotionPreference(matches: boolean) {
  reducedMotion = matches
  mediaListeners.forEach((listener) => listener(new Event('change')))
}

/**
 * 挂载真实结果容器与可立即更新的数据和操作按钮。
 * Args: 无。
 * Returns: Object
 *   wrapper: VueWrapper // 外层测试页面
 *   revision: Ref<number> // 已提交结果版本
 *   height: Ref<number> // 本次内容自然高度
 *   label: Ref<string> // 当前显示结果
 *   busy: Ref<boolean> // 实际请求状态
 *   blocked: Ref<boolean> // 旧结果只读状态
 *   visible: Ref<boolean> // KeepAlive 页面可见状态
 *   clickFooter: Mock // 分页按钮处理函数
 *   clickRetry: Mock // 重试按钮处理函数
 */
function mountRegion() {
  const revision = ref(0)
  const height = ref(240)
  const label = ref('上次结果')
  const busy = ref(false)
  const blocked = ref(false)
  const visible = ref(true)
  const clickFooter = vi.fn()
  const clickRetry = vi.fn()
  const wrapper = mount(
    defineComponent({
      components: { ResultsRegion, KeepAlive },
      setup() {
        return { revision, height, label, busy, blocked, visible, clickFooter, clickRetry }
      },
      template: `<KeepAlive>
      <ResultsRegion v-if="visible" :revision="revision" :busy="busy" :blocked="blocked">
        <div class="result-row" :data-height="height"><button>{{ label }}</button></div>
        <template #feedback><p v-if="busy" role="status">正在更新<button @click="clickRetry">重试</button></p></template>
        <template #footer><button class="next-page" @click="clickFooter">下一页</button></template>
      </ResultsRegion>
    </KeepAlive>`,
    }),
    { attachTo: document.body },
  )
  mounted.push(wrapper)
  return { wrapper, revision, height, label, busy, blocked, visible, clickFooter, clickRetry }
}

beforeEach(() => {
  vi.useFakeTimers()
  frames = new Map()
  resizeCallbacks = []
  observers = []
  mediaListeners = new Set()
  reducedMotion = false
  viewportHeight = null
  contentWidth = 800

  // 显式控制布局与帧调度，只检查组件的尺寸管理行为。
  vi.stubGlobal(
    'requestAnimationFrame',
    vi.fn((callback: FrameRequestCallback) => {
      const id = ++frameSequence
      frames.set(id, callback)
      return id
    }),
  )
  vi.stubGlobal(
    'cancelAnimationFrame',
    vi.fn((id: number) => frames.delete(id)),
  )
  vi.stubGlobal(
    'matchMedia',
    vi.fn(() => ({
      get matches() {
        return reducedMotion
      },
      addEventListener: vi.fn((_event: string, listener: EventListener) =>
        mediaListeners.add(listener),
      ),
      removeEventListener: vi.fn((_event: string, listener: EventListener) =>
        mediaListeners.delete(listener),
      ),
    })),
  )
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe = vi.fn()
      disconnect = vi.fn()
      constructor(callback: ResizeObserverCallback) {
        resizeCallbacks.push(callback)
        observers.push(this)
      }
    },
  )

  // 固定高度来自容器样式，自然高度来自当前唯一一份结果 DOM。
  const originalBounds = HTMLElement.prototype.getBoundingClientRect
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (
    this: HTMLElement,
  ) {
    const result = this.querySelector<HTMLElement>('.result-row')
    if (this.classList.contains('results-content'))
      return createBounds(Number(result?.dataset.height ?? 0))
    if (this.classList.contains('results-body')) {
      return createBounds(
        viewportHeight ?? (parseFloat(this.style.height) || Number(result?.dataset.height ?? 0)),
      )
    }
    return originalBounds.call(this)
  })
})

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.useRealTimers()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('结果区域的真实 DOM 与操作范围', () => {
  it('请求开始不卸载旧结果，不固定高度，反馈和分页不进入只读正文', async () => {
    const state = mountRegion()
    const content = state.wrapper.get('.results-content')
    const row = state.wrapper.get('.result-row').element
    const footer = state.wrapper.get('.next-page').element
    state.busy.value = true
    state.blocked.value = true
    await nextTick()

    expect(content.attributes('inert')).toBeDefined()
    expect(state.wrapper.get('.results-body').attributes('aria-busy')).toBe('true')
    expect(state.wrapper.get('.result-row').element).toBe(row)
    expect(state.wrapper.get('.result-row').text()).toBe('上次结果')
    expect((state.wrapper.get('.results-body').element as HTMLElement).style.height).toBe('')
    expect(state.wrapper.get('[role="status"]').element.closest('[inert]')).toBeNull()
    expect(footer.closest('.results-body')).toBeNull()
    expect(footer.closest('[inert]')).toBeNull()
    expect(frames.size).toBe(0)
    expect(vi.getTimerCount()).toBe(0)

    // 重试和分页始终由父页面自己的状态决定是否可用。
    await state.wrapper.get('.next-page').trigger('click')
    await state.wrapper.get('[role="status"] button').trigger('click')
    expect(state.clickFooter).toHaveBeenCalledOnce()
    expect(state.clickRetry).toHaveBeenCalledOnce()
    state.busy.value = false
    state.blocked.value = false
    await nextTick()
    expect(content.attributes('inert')).toBeUndefined()
    expect(state.wrapper.find('[role="status"]').exists()).toBe(false)
    expect(state.wrapper.get('.next-page').element).toBe(footer)
  })

  it('提交新结果立即更新唯一一份 DOM，随后从旧高度过渡并释放', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 120
    state.label.value = '最新结果'
    state.revision.value += 1
    await nextTick()

    expect(state.wrapper.findAll('.result-row')).toHaveLength(1)
    expect(state.wrapper.get('.result-row').text()).toBe('最新结果')
    expect(state.wrapper.text()).not.toContain('上次结果')
    expect(body.style.height).toBe('240px')
    expect(body.style.overflow).toBe('hidden')
    expect((state.wrapper.get('.results-content').element as HTMLElement).style.opacity).toBe('0.9')
    expect(vi.getTimerCount()).toBe(0)
    await state.wrapper.get('.next-page').trigger('click')
    expect(state.clickFooter).toHaveBeenCalledOnce()

    await runFrame()
    expect(body.style.height).toBe('120px')
    expect(body.style.transition).toContain('height 180ms')
    expect(vi.getTimerCount()).toBe(1)
    endTransition(body)
    expect(body.style.height).toBe('')
    expect(body.style.overflow).toBe('')
    expect(body.style.transition).toBe('')
    expect(vi.getTimerCount()).toBe(0)
  })

  it('普通槽内容变化不触发尺寸动画，同高提交也不保留固定高度', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.label.value = '直接更新'
    state.height.value = 300
    await nextTick()
    expect(body.style.height).toBe('')
    expect(frames.size).toBe(0)

    state.revision.value += 1
    await nextTick()
    expect(body.style.height).toBe('')
    await runFrame()
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('结果高度的中断与释放', () => {
  it('连续提交从当前显示高度重定向，旧帧与旧结束事件不会释放新过渡', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 480
    state.revision.value += 1
    await nextTick()
    const outdatedFrame = [...frames.values()][0]
    await runFrame()

    // 模拟浏览器正在旧目标中间的位置，而非旧目标值。
    viewportHeight = 330
    state.height.value = 120
    state.label.value = '第二次结果'
    state.revision.value += 1
    await nextTick()
    expect(body.style.height).toBe('330px')
    expect(state.wrapper.get('.result-row').text()).toBe('第二次结果')
    expect(vi.getTimerCount()).toBe(0)
    outdatedFrame(performance.now())
    expect(body.style.height).toBe('330px')
    await runFrame()
    expect(body.style.height).toBe('120px')
    endTransition(body)
    expect(body.style.height).toBe('120px')

    viewportHeight = null
    endTransition(state.wrapper.get('.result-row').element)
    endTransition(body, 'opacity')
    expect(body.style.height).toBe('120px')
    endTransition(body)
    expect(body.style.height).toBe('')
    expect(frames.size).toBe(0)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('下一帧之前再次提交只保留最后一帧，迟到帧不会写入旧高度', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 100
    state.revision.value += 1
    await nextTick()
    const canceledFrame = [...frames.values()][0]
    state.height.value = 360
    state.revision.value += 1
    await nextTick()
    expect(frames.size).toBe(1)
    canceledFrame(performance.now())
    expect(body.style.height).toBe('240px')
    await runFrame()
    expect(body.style.height).toBe('360px')
    expect(vi.getTimerCount()).toBe(1)
  })

  it('过渡结束事件缺失时有界释放高度，不延迟新结果或加载状态', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 120
    state.label.value = '无需等待的结果'
    state.revision.value += 1
    await nextTick()
    await runFrame()
    state.busy.value = true
    state.blocked.value = true
    await nextTick()
    expect(state.wrapper.get('.result-row').text()).toBe('无需等待的结果')
    expect(state.wrapper.get('.results-body').attributes('aria-busy')).toBe('true')
    expect(state.wrapper.get('.results-content').attributes('inert')).toBeDefined()
    vi.advanceTimersByTime(259)
    expect(body.style.height).toBe('120px')
    vi.advanceTimersByTime(1)
    expect(body.style.height).toBe('')
    expect(state.wrapper.get('[role="status"]').text()).toContain('正在更新')
  })

  it('图片或表格自行扩展时释放尺寸限制，后续扩展保持自然高度', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 120
    state.revision.value += 1
    await nextTick()
    await runFrame()
    resizeCallbacks[0]([], {} as ResizeObserver)
    expect(body.style.height).toBe('120px')

    state.height.value = 420
    await nextTick()
    resizeCallbacks[0]([], {} as ResizeObserver)
    expect(body.style.height).toBe('')
    expect(vi.getTimerCount()).toBe(0)
    state.height.value = 600
    await nextTick()
    resizeCallbacks[0]([], {} as ResizeObserver)
    expect(body.style.height).toBe('')
    expect(frames.size).toBe(0)
  })

  it('容器改宽或窗口变化立即恢复自然布局', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 120
    state.revision.value += 1
    await nextTick()
    await runFrame()
    contentWidth = 480
    resizeCallbacks[0]([], {} as ResizeObserver)
    expect(body.style.height).toBe('')

    state.height.value = 360
    state.revision.value += 1
    await nextTick()
    expect(frames.size).toBe(1)
    window.dispatchEvent(new Event('resize'))
    expect(body.style.height).toBe('')
    expect(frames.size).toBe(0)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('减少运动直接更新结果，中途启用也取消所有临时样式', async () => {
    reducedMotion = true
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    const content = state.wrapper.get('.results-content').element as HTMLElement
    state.height.value = 120
    state.label.value = '减少运动结果'
    state.revision.value += 1
    await nextTick()
    expect(state.wrapper.get('.result-row').text()).toBe('减少运动结果')
    expect(body.style.height).toBe('')
    expect(content.style.opacity).toBe('')
    expect(frames.size).toBe(0)

    changeMotionPreference(false)
    state.height.value = 300
    state.revision.value += 1
    await nextTick()
    await runFrame()
    expect(body.style.height).toBe('300px')
    changeMotionPreference(true)
    expect(body.style.height).toBe('')
    expect(content.style.transform).toBe('')
    expect(vi.getTimerCount()).toBe(0)
  })

  it('KeepAlive 离开释放动画与监听，返回只连接一份新监听', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 120
    state.revision.value += 1
    await nextTick()
    await runFrame()
    expect(mediaListeners.size).toBe(1)
    state.visible.value = false
    await nextTick()
    expect(body.style.height).toBe('')
    expect(observers[0].disconnect).toHaveBeenCalledOnce()
    expect(mediaListeners.size).toBe(0)
    expect(vi.getTimerCount()).toBe(0)
    expect(frames.size).toBe(0)

    state.visible.value = true
    await nextTick()
    expect(state.wrapper.get('.results-body').element).toBe(body)
    expect(observers).toHaveLength(2)
    expect(mediaListeners.size).toBe(1)
    state.height.value = 300
    state.revision.value += 1
    await nextTick()
    await runFrame()
    expect(body.style.height).toBe('300px')
  })

  it('卸载取消待执行帧，旧回调不会重新写入已分离的节点', async () => {
    const state = mountRegion()
    const body = state.wrapper.get('.results-body').element as HTMLElement
    state.height.value = 120
    state.revision.value += 1
    await nextTick()
    const canceledFrame = [...frames.values()][0]
    state.wrapper.unmount()
    mounted.splice(mounted.indexOf(state.wrapper), 1)
    expect(frames.size).toBe(0)
    expect(mediaListeners.size).toBe(0)
    expect(observers[0].disconnect).toHaveBeenCalledOnce()
    canceledFrame(performance.now())
    expect(body.style.height).toBe('')
    expect(vi.getTimerCount()).toBe(0)
  })
})
