import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h, KeepAlive, ref } from 'vue'
import AuthenticatedImage from './AuthenticatedImage.vue'
import { configureApi } from '../lib/api'

describe('鉴权图片生命周期', () => {
  const wrappers: ReturnType<typeof mount>[] = []
  const createObjectURL = vi.fn(() => 'blob:current-image')
  const revokeObjectURL = vi.fn()
  beforeEach(() => {
    configureApi('', 'private-token')
    createObjectURL.mockClear()
    revokeObjectURL.mockClear()
    vi.stubGlobal(
      'URL',
      class extends URL {
        static createObjectURL = createObjectURL
        static revokeObjectURL = revokeObjectURL
      },
    )
  })
  afterEach(() => {
    wrappers.forEach((wrapper) => wrapper.unmount())
    wrappers.length = 0
    vi.unstubAllGlobals()
  })

  it('快速切图时忽略迟到的旧图片并释放对象地址', async () => {
    const responses: ((response: Response) => void)[] = []
    const fetch = vi.fn(() => new Promise<Response>((resolve) => responses.push(resolve)))
    vi.stubGlobal('fetch', fetch)
    const wrapper = mount(AuthenticatedImage, { props: { path: '/api/v1/first', alt: 'first' } })
    wrappers.push(wrapper)
    await wrapper.setProps({ path: '/api/v1/second', alt: 'second' })
    expect((fetch.mock.calls[0] as unknown as [string, RequestInit])[1].signal?.aborted).toBe(true)
    responses[1](new Response(new Blob(['second'])))
    await flushPromises()
    responses[0](new Response(new Blob(['first'])))
    await flushPromises()
    expect(createObjectURL).toHaveBeenCalledTimes(1)
    expect(wrapper.get('img').attributes('alt')).toBe('second')
    await wrapper.setProps({ active: false })
    expect(revokeObjectURL).toHaveBeenCalledWith('blob:current-image')
    expect(wrapper.find('img').exists()).toBe(false)
  })

  it('卸载后完成的请求不能创建对象地址', async () => {
    let resolve!: (response: Response) => void
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>((finish) => {
            resolve = finish
          }),
      ),
    )
    const wrapper = mount(AuthenticatedImage, { props: { path: '/api/v1/image', alt: 'image' } })
    wrapper.unmount()
    resolve(new Response(new Blob(['late'])))
    await flushPromises()
    expect(createObjectURL).not.toHaveBeenCalled()
  })

  it('KeepAlive 隐藏时释放图片，返回后重新读取', async () => {
    const fetch = vi
      .fn()
      .mockImplementation(() => Promise.resolve(new Response(new Blob(['image']))))
    vi.stubGlobal('fetch', fetch)
    const visible = ref(true)
    const parent = defineComponent({
      setup: () => () =>
        h(
          KeepAlive,
          {},
          {
            default: () =>
              visible.value ? h(AuthenticatedImage, { path: '/api/v1/image', alt: 'image' }) : null,
          },
        ),
    })
    const wrapper = mount(parent)
    wrappers.push(wrapper)
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(1)
    visible.value = false
    await flushPromises()
    expect(revokeObjectURL).toHaveBeenCalledTimes(1)
    visible.value = true
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('卡片图片读取失败不会生成嵌套重试按钮', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 404 })))
    const wrapper = mount(AuthenticatedImage, {
      props: { path: '/api/v1/missing', alt: 'missing', retryable: false },
    })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.text()).toContain('404')
    expect(wrapper.find('button').exists()).toBe(false)
  })

  it('证据图定位失败时展示后台返回的故障月份', async () => {
    const message = '历史查询不完整，未能读取的月份为 2026-10。'
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(Response.json({ success: false, message }, { status: 503 })),
    )
    const wrapper = mount(AuthenticatedImage, {
      props: { path: '/api/v1/records/a/images/b', alt: '周期证据' },
    })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain(message)
  })

  it('网络完成仍保持占位，实际加载和解码成功后才淡入', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(new Blob(['image']))))
    const wrapper = mount(AuthenticatedImage, { props: { path: '/api/v1/image', alt: 'image' } })
    wrappers.push(wrapper)
    await flushPromises()
    const image = wrapper.get('img')
    expect(wrapper.attributes('aria-busy')).toBe('true')
    expect(Array.from(image.element.parentElement!.classList)).not.toContain('is-ready')
    expect(image.attributes('aria-hidden')).toBe('true')
    expect(wrapper.text()).toContain('正在读取图片')

    let finishDecode!: () => void
    image.element.decode = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishDecode = resolve
        }),
    )
    await image.trigger('load')
    expect(Array.from(image.element.parentElement!.classList)).not.toContain('is-ready')
    expect(wrapper.attributes('aria-busy')).toBe('true')
    finishDecode()
    await flushPromises()
    expect(Array.from(image.element.parentElement!.classList)).toContain('is-ready')
    expect(image.attributes('aria-hidden')).toBe('false')
    expect(wrapper.attributes('aria-busy')).toBe('false')
    expect(wrapper.find('.image-placeholder').exists()).toBe(false)
  })

  it('没有 decode 接口时仍等待浏览器 load 事件', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(new Blob(['image']))))
    const wrapper = mount(AuthenticatedImage, { props: { path: '/api/v1/image', alt: 'image' } })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.get('.el-image').classes()).not.toContain('is-ready')
    await wrapper.get('img').trigger('load')
    expect(wrapper.get('.el-image').classes()).toContain('is-ready')
    expect(wrapper.attributes('aria-busy')).toBe('false')
  })

  it.each(['error', 'decode'])(
    '真实 %s 失败立即结束加载并释放地址，原有重试可恢复',
    async (failure) => {
      vi.stubGlobal(
        'fetch',
        vi.fn().mockImplementation(() => Promise.resolve(new Response(new Blob(['image'])))),
      )
      const wrapper = mount(AuthenticatedImage, { props: { path: '/api/v1/image', alt: 'image' } })
      wrappers.push(wrapper)
      await flushPromises()
      const image = wrapper.get('img')
      if (failure === 'decode')
        image.element.decode = vi.fn().mockRejectedValue(new Error('broken'))
      await image.trigger(failure === 'decode' ? 'load' : 'error')
      await flushPromises()
      expect(wrapper.attributes('aria-busy')).toBe('false')
      expect(wrapper.find('img').exists()).toBe(false)
      expect(wrapper.text()).toContain('图片无法解码')
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:current-image')

      await wrapper.get('button').trigger('click')
      await flushPromises()
      expect(wrapper.text()).toContain('正在读取图片')
      await wrapper.get('img').trigger('load')
      expect(wrapper.get('.el-image').classes()).toContain('is-ready')
      expect(wrapper.text()).not.toContain('图片无法解码')
    },
  )

  it.each(['resolve', 'reject'])(
    '快速切图后旧解码 %s 和旧错误事件都不能影响新图',
    async (outcome) => {
      createObjectURL.mockReturnValueOnce('blob:old').mockReturnValueOnce('blob:new')
      vi.stubGlobal(
        'fetch',
        vi.fn().mockImplementation(() => Promise.resolve(new Response(new Blob(['image'])))),
      )
      const wrapper = mount(AuthenticatedImage, { props: { path: '/api/v1/old', alt: 'old' } })
      wrappers.push(wrapper)
      await flushPromises()
      const previousImage = wrapper.get('img')
      let resolveDecode!: () => void
      let rejectDecode!: (error: Error) => void
      previousImage.element.decode = vi.fn(
        () =>
          new Promise<void>((resolve, reject) => {
            resolveDecode = resolve
            rejectDecode = reject
          }),
      )
      await previousImage.trigger('load')
      await wrapper.setProps({ path: '/api/v1/new', alt: 'new' })
      await flushPromises()
      if (outcome === 'resolve') resolveDecode()
      else rejectDecode(new Error('old image failed'))
      await previousImage.trigger('error')
      await flushPromises()
      expect(revokeObjectURL).toHaveBeenCalledWith('blob:old')
      expect(wrapper.get('img').attributes('src')).toBe('blob:new')
      expect(wrapper.get('img').attributes('alt')).toBe('new')
      expect(wrapper.get('.el-image').classes()).not.toContain('is-ready')
      expect(wrapper.attributes('aria-busy')).toBe('true')
      expect(wrapper.text()).not.toContain('图片无法解码')
      await wrapper.get('img').trigger('load')
      expect(wrapper.get('.el-image').classes()).toContain('is-ready')
    },
  )

  it('失活立即清除等待解码的图片，迟到解码不得再次显示', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(new Blob(['image']))))
    const wrapper = mount(AuthenticatedImage, { props: { path: '/api/v1/image', alt: 'image' } })
    wrappers.push(wrapper)
    await flushPromises()
    let finishDecode!: () => void
    wrapper.get('img').element.decode = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishDecode = resolve
        }),
    )
    await wrapper.get('img').trigger('load')
    await wrapper.setProps({ active: false })
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.attributes('aria-busy')).toBe('false')
    expect(revokeObjectURL).toHaveBeenCalledTimes(1)
    finishDecode()
    await flushPromises()
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).toContain('图片尚未加载')
  })

  it('缓存页面隐藏期间的路径变化不启动读取，返回后只读取最新路径', async () => {
    const fetch = vi
      .fn()
      .mockImplementation(() => Promise.resolve(new Response(new Blob(['image']))))
    vi.stubGlobal('fetch', fetch)
    const visible = ref(true)
    const path = ref('/api/v1/first')
    const imageView = defineComponent({
      setup: () => () => h(AuthenticatedImage, { path: path.value, alt: 'image' }),
    })
    const parent = defineComponent({
      setup: () => () => h(KeepAlive, {}, { default: () => (visible.value ? h(imageView) : null) }),
    })
    const wrapper = mount(parent)
    wrappers.push(wrapper)
    await flushPromises()
    visible.value = false
    await flushPromises()
    path.value = '/api/v1/second'
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(revokeObjectURL).toHaveBeenCalledTimes(1)
    visible.value = true
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(fetch.mock.calls.at(-1)![0]).toContain('/api/v1/second')
  })
})
