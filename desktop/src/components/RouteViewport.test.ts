import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { defineComponent, nextTick, onMounted, ref } from 'vue'
import { mount, type VueWrapper } from '@vue/test-utils'
import RouteViewport from './RouteViewport.vue'

const mounted: VueWrapper[] = []
const animations: { cancel: ReturnType<typeof vi.fn>; onfinish: (() => void) | null }[] = []
let animate: ReturnType<typeof vi.fn>
let reducedMotion: MediaQueryList
let notifyMotionChange: () => void
const animateDescriptor = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'animate')

/**
 * 挂载立即更新页面内容的动效容器。
 * Args: 无。
 * Returns:
 *   {
 *     wrapper: VueWrapper, // 可检查当前页面内容的容器
 *     navigate: Function, // 立即更新路由和页面内容
 *     pageMounted: Mock, // 记录每个页面开始挂载的时机
 *   }
 */
function mountViewport() {
  const routeKey = ref('/history')
  const pageMounted = vi.fn()
  const Page = defineComponent({
    props: { name: { type: String, required: true } },
    setup(props) {
      onMounted(() => pageMounted(props.name))
    },
    template: '<section :data-page="name"><button>{{ name }}</button></section>',
  })
  const wrapper = mount(
    defineComponent({
      components: { RouteViewport, Page },
      setup: () => ({ routeKey }),
      template: `<RouteViewport :route-key="routeKey" :live="routeKey === '/'">
        <KeepAlive><Page :key="routeKey" :name="routeKey" /></KeepAlive>
      </RouteViewport>`,
    }),
    { attachTo: document.body },
  )
  mounted.push(wrapper)
  return { wrapper, navigate: (path: string) => (routeKey.value = path), pageMounted }
}

beforeEach(() => {
  // 只记录浏览器动画调用，不模拟像素、计时或帧渲染。
  animate = vi.fn(() => {
    const animation = { cancel: vi.fn(), onfinish: null }
    animations.push(animation)
    return animation
  })
  Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: animate })
  reducedMotion = {
    matches: false,
    addEventListener: vi.fn(
      (_event: string, listener: () => void) => (notifyMotionChange = listener),
    ),
    removeEventListener: vi.fn(),
  } as unknown as MediaQueryList
  vi.stubGlobal(
    'matchMedia',
    vi.fn(() => reducedMotion),
  )
})

afterEach(() => {
  mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  animations.splice(0)
  if (animateDescriptor) Object.defineProperty(HTMLElement.prototype, 'animate', animateDescriptor)
  else Reflect.deleteProperty(HTMLElement.prototype, 'animate')
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('路由位移接续', () => {
  it('请求和内容先切换，快速导航取消旧动画并接续当前位移', async () => {
    const { wrapper, navigate, pageMounted } = mountViewport()
    expect(animate).not.toHaveBeenCalled()
    navigate('/abnormal')
    await nextTick()
    expect(pageMounted).toHaveBeenLastCalledWith('/abnormal')
    expect(wrapper.find('[data-page="/history"]').exists()).toBe(false)
    expect(wrapper.get('button').text()).toBe('/abnormal')
    await nextTick()
    expect(animate).toHaveBeenCalledTimes(1)
    expect(animate.mock.calls[0][0][0]).toEqual({ transform: 'translateY(6px)', minHeight: '0px' })

    // 后续导航从当前已渲染位置接续，旧动画完成回调不影响新动画。
    vi.spyOn(window, 'getComputedStyle').mockReturnValue({
      transform: 'matrix(1, 0, 0, 1, 0, 2)',
    } as CSSStyleDeclaration)
    navigate('/machines')
    await nextTick()
    await nextTick()
    expect(animations[0].cancel).toHaveBeenCalledTimes(1)
    expect(animate.mock.calls[1][0][0].transform).toBe('matrix(1, 0, 0, 1, 0, 2)')
    expect(wrapper.get('button').text()).toBe('/machines')
    expect(wrapper.get('.route-viewport').element.children).toHaveLength(1)
    animations[0].onfinish?.()
    navigate('/configuration')
    await nextTick()
    await nextTick()
    expect(animations[1].cancel).toHaveBeenCalledTimes(1)
    expect(wrapper.get('button').text()).toBe('/configuration')
    expect(
      animate.mock.calls.every(([frames]) =>
        frames.every((frame: Keyframe) => !('opacity' in frame)),
      ),
    ).toBe(true)
  })

  it('实时页立即取消普通页面动效，实时更新不触发容器动画', async () => {
    const { wrapper, navigate } = mountViewport()
    navigate('/abnormal')
    await nextTick()
    await nextTick()
    navigate('/')
    await nextTick()
    await nextTick()
    expect(animations[0].cancel).toHaveBeenCalledTimes(1)
    expect(animate).toHaveBeenCalledTimes(1)
    expect(wrapper.get('.route-viewport').classes()).toContain('route-viewport-live')
    expect(wrapper.get('button').text()).toBe('/')
    await wrapper.get('button').trigger('click')
    expect(animate).toHaveBeenCalledTimes(1)
  })

  it('减少运动立即释放动画，后续导航保持即时并在卸载时移除监听', async () => {
    const { wrapper, navigate } = mountViewport()
    navigate('/abnormal')
    await nextTick()
    await nextTick()
    Object.defineProperty(reducedMotion, 'matches', { value: true })
    notifyMotionChange()
    expect(animations[0].cancel).toHaveBeenCalledTimes(1)
    navigate('/configuration')
    await nextTick()
    await nextTick()
    expect(animate).toHaveBeenCalledTimes(1)
    expect(wrapper.get('button').text()).toBe('/configuration')
    wrapper.unmount()
    mounted.splice(mounted.indexOf(wrapper), 1)
    expect(reducedMotion.removeEventListener).toHaveBeenCalledWith('change', notifyMotionChange)
  })

  it('卸载取消当前动画，已排队的 DOM 更新不会再创建动画', async () => {
    const { wrapper, navigate } = mountViewport()
    navigate('/abnormal')
    await nextTick()
    await nextTick()
    navigate('/configuration')
    wrapper.unmount()
    mounted.splice(mounted.indexOf(wrapper), 1)
    await nextTick()
    expect(animations[0].cancel).toHaveBeenCalledTimes(1)
    expect(animate).toHaveBeenCalledTimes(1)
  })

  it('内容保持自然高度，选中底板只过渡位置并遵循全局减少运动设置', () => {
    const source = readFileSync(resolve(process.cwd(), 'src/components/RouteViewport.vue'), 'utf8')
    const stylesheet = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')
    expect(source).not.toMatch(/(?:^|[;{])\s*(?:height|max-height|overflow)\s*:/m)
    expect(source).toContain('minHeight: `${previousHeight}px`')
    expect(source).not.toContain('setTimeout')
    expect(stylesheet).toContain('transition: transform 280ms var(--motion-ease)')
    expect(stylesheet).toContain('transition: none !important')
    expect(stylesheet).toMatch(/\.nav-selection\s*\{[^}]*pointer-events: none/)
  })
})
