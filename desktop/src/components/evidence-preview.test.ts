import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, KeepAlive, ref } from 'vue'
import { DOMWrapper, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { configureApi } from '../lib/api'
import type { EvidenceImage, EvidencePage } from '../lib/types'
import EvidenceViewer from './EvidenceViewer.vue'
import { ElDialog } from 'element-plus'

const desktop = vi.hoisted(() => ({ native: false, invoke: vi.fn() }))
vi.mock('@tauri-apps/api/core', () => ({
  isTauri: () => desktop.native,
  invoke: desktop.invoke,
}))

// 保留大图弹窗的内容和关闭事件，替换浮层挂载容器。
const DialogHarness = defineComponent({
  props: ['modelValue', 'title', 'beforeClose'],
  emits: ['update:modelValue'],
  template: `<section v-if="modelValue" role="dialog" :aria-label="title">
    <header><slot name="header" title-id="test-title" title-class="test-title"><h2>{{ title }}</h2></slot></header>
    <button aria-label="关闭对话框" @click="$emit('update:modelValue', false)">关闭</button>
    <slot /><slot name="footer" />
  </section>`,
})
const wrappers: VueWrapper[] = []
const requests: { url: URL; options: RequestInit }[] = []
const createObjectURL = vi.fn()
const revokeObjectURL = vi.fn()
let respond: (url: URL) => Response | Promise<Response>

/**
 * 创建证据分页数据，图片名称和地址按位置递增。
 * Args:
 *   count: 证据图片总数。
 *   page: 当前页码。
 *   cycleId: 图片所属周期标识。
 *   size: 每页图片数量。
 * Returns:
 *   object // 证据分页数据
 *     images // 当前页最多 size 张图片
 *       image_id // 图片编号
 *       filename // 原始文件名
 *       url // 鉴权原图地址
 *       thumbnail_url // 鉴权缩略图地址
 *     state // available 或 no_images
 *     count // 证据图片总数
 *     page // 当前页码
 *     page_size // 每页图片数量
 *     total_pages // 总页数，至少一页
 */
function evidencePage(count = 6, page = 1, cycleId = 'session-one', size = 24): EvidencePage {
  const start = (page - 1) * size
  return {
    images: Array.from({ length: Math.min(size, Math.max(0, count - start)) }, (_, index) => {
      const imageId = String(start + index + 1)
      const path = `/api/v1/records/${encodeURIComponent(cycleId)}/evidence/${imageId}`
      return {
        image_id: imageId,
        filename: `frame-${imageId}.jpg`,
        url: path,
        thumbnail_url: `${path}/thumbnail`,
      }
    }),
    frequency_image: null,
    state: count ? 'available' : 'no_images',
    count,
    page,
    page_size: size,
    total_pages: Math.max(1, Math.ceil(count / size)),
  }
}

/**
 * 包装成功响应，沿用真实接口的响应结构。
 * Args:
 *   data: 本次请求返回的证据分页数据。
 * Returns:
 *   Response // JSON 成功响应
 *     success // true
 *     data // 传入的分页数据
 *     message // 空字符串
 */
function success(data: EvidencePage) {
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}

/**
 * 创建由测试控制完成时间的接口响应。
 * Args:
 *   无外部参数。
 * Returns:
 *   object // 延迟响应
 *     promise // 等待接口完成
 *     resolve // 返回给定响应
 */
function deferredResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((complete) => {
    resolve = complete
  })
  return { promise, resolve }
}

/**
 * 挂载证据组件并登记卸载清理。
 * Args:
 *   props: 周期标识和可选的紧凑、详情、激活状态。
 * Returns:
 *   VueWrapper // 可读取和操作组件 DOM 的包装器
 */
function mountViewer(
  props: {
    cycleId?: string
    compact?: boolean
    detail?: boolean
    active?: boolean
    selectable?: boolean
    suggestionRevision?: string
    selectedImageIds?: string[]
    onFrequencyImage?: (image: EvidenceImage | null) => void
  } = {},
) {
  const wrapper = mount(EvidenceViewer, {
    props: { cycleId: 'session-one', ...props },
    global: { stubs: { ElDialog: DialogHarness } },
  })
  wrappers.push(wrapper)
  return wrapper
}

it('只把与详情建议版本一致的推荐图交给预勾选', async () => {
  respond = (url) => {
    if (!url.searchParams.has('page')) return new Response(new Blob(['image']))
    const page = evidencePage(8, 1, 'session-one', 6)
    const revision = url.searchParams.get('suggestion_revision')
    return success({
      ...page,
      suggestion_revision: revision === 'current' ? 'current' : null,
      recommended_image_ids: ['1', '8'],
    })
  }
  const wrapper = mountViewer({ detail: true, selectable: true, suggestionRevision: 'old' })
  await flushPromises()
  expect(wrapper.emitted('recommended')).toBeUndefined()
  await wrapper.setProps({ suggestionRevision: 'current' })
  await flushPromises()
  expect(wrapper.emitted('recommended')).toEqual([[{ revision: 'current', imageIds: ['1', '8'] }]])
  expect(
    requests
      .filter(({ url }) => url.searchParams.has('page'))
      .map(({ url }) => url.searchParams.get('suggestion_revision')),
  ).toEqual(['old', 'current'])
})

beforeEach(() => {
  configureApi('http://127.0.0.1:8765', 'evidence-token')
  requests.length = 0
  desktop.native = false
  desktop.invoke.mockReset().mockResolvedValue(undefined)
  createObjectURL
    .mockReset()
    .mockImplementation(() => `blob:evidence-${createObjectURL.mock.calls.length}`)
  revokeObjectURL.mockReset()
  vi.stubGlobal(
    'URL',
    class extends URL {
      static createObjectURL = createObjectURL
      static revokeObjectURL = revokeObjectURL
    },
  )
  respond = (url) =>
    url.searchParams.has('page')
      ? success(evidencePage())
      : new Response(new Blob(['authenticated-image']))
  vi.stubGlobal(
    'fetch',
    vi.fn((input: string, options: RequestInit) => {
      const url = new URL(input)
      requests.push({ url, options })
      return Promise.resolve(respond(url))
    }),
  )
})

afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
  vi.unstubAllGlobals()
})

describe('历史记录紧凑证据预览', () => {
  it('从同一次列表响应通知频率截图，刷新和切换周期时清空旧值', async () => {
    // 让旧周期的刷新请求在新周期加载之后才返回。
    const delayed = deferredResponse()
    const screenshot = {
      image_id: 'frequency',
      filename: 'frequency.jpg',
      url: '/api/v1/records/session-one/images/frequency',
      thumbnail_url: '/api/v1/records/session-one/images/frequency?thumbnail=true',
    }
    const firstPage = { ...evidencePage(2), frequency_image: screenshot }
    let oldCycleReads = 0
    respond = (url) => {
      if (!url.searchParams.has('page')) return new Response(new Blob(['belt']))
      if (url.pathname.includes('session-two')) return success(evidencePage(1, 1, 'session-two'))
      oldCycleReads++
      return oldCycleReads === 1 ? success(firstPage) : delayed.promise
    }

    // 截图通过事件发送给父级，皮带缩略图数量保持不变。
    const onFrequencyImage = vi.fn()
    const wrapper = mountViewer({ compact: true, onFrequencyImage })
    await flushPromises()
    expect(wrapper.emitted('frequency-image')?.at(-1)).toEqual([screenshot])
    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(2)
    expect(requests.filter(({ url }) => url.searchParams.has('page'))).toHaveLength(1)
    expect(requests.some(({ url }) => url.pathname.endsWith('/images/frequency'))).toBe(false)

    // 旧请求被取消且不会把频率截图写回后续周期。
    await wrapper.get('[aria-label="刷新证据图片预览"]').trigger('click')
    expect(wrapper.emitted('frequency-image')?.at(-1)).toEqual([null])
    await wrapper.setProps({ cycleId: 'session-two' })
    await flushPromises()
    delayed.resolve(success(firstPage))
    await flushPromises()
    expect(wrapper.emitted('frequency-image')?.filter(([image]) => image != null)).toEqual([
      [screenshot],
    ])
    expect(wrapper.emitted('frequency-image')?.at(-1)).toEqual([null])
    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(1)

    // 卸载后通知父级清空频率截图。
    onFrequencyImage.mockClear()
    wrappers.pop()
    wrapper.unmount()
    expect(onFrequencyImage).toHaveBeenCalledExactlyOnceWith(null)
  })

  it('JPG、JPEG、BMP 混合证据保持服务端顺序，并读取选中的原图', async () => {
    // 生成同一周期中三种后缀的混合证据列表。
    const images = evidencePage(3)
    images.images[1]!.filename = 'frame-2.jpeg'
    images.images[2]!.filename = 'frame-3.bmp'
    respond = (url) =>
      url.searchParams.has('page')
        ? success(images)
        : new Response(new Blob(['image'], { type: 'image/bmp' }))
    const wrapper = mountViewer()
    await flushPromises()

    // 文件列表按接口顺序展示，切换后显示 BMP 原图文件名。
    expect(wrapper.findAll('.evidence-file').map((file) => file.text())).toEqual([
      'frame-1.jpg',
      'frame-2.jpeg',
      'frame-3.bmp',
    ])
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('frame-3.bmp')
    expect(requests.some(({ url }) => url.pathname.endsWith('/evidence/3'))).toBe(true)
  })

  it('默认模式仍直接显示完整查看器并默认读取原图', async () => {
    const wrapper = mountViewer()
    await flushPromises()

    expect(wrapper.get('.evidence-viewer').attributes('aria-label')).toBe('证据图片')
    expect(wrapper.find('.evidence-preview').exists()).toBe(false)
    expect(wrapper.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.find('.evidence-canvas').exists()).toBe(true)
    expect(wrapper.get('.evidence-toolbar').text()).toContain('现存 6 张')
    expect(wrapper.findAll('.evidence-file')).toHaveLength(6)
    expect(wrapper.get('img').attributes('alt')).toBe('frame-1.jpg')
    expect(requests.map(({ url }) => url.pathname)).toEqual([
      '/api/v1/records/session-one/evidence',
      '/api/v1/records/session-one/evidence/1',
    ])
    expect(wrapper.text()).toContain('在桌面应用中可直接打开本地证据目录。')
  })

  it('紧凑模式只加载最多四张鉴权缩略图，并隐藏完整查看器控件', async () => {
    const wrapper = mountViewer({ compact: true })
    await flushPromises()

    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(4)
    expect(wrapper.get('.evidence-preview-heading h3').text()).toBe('证据图片（6 张）')
    expect(wrapper.get('.evidence-view-all').text()).toBe('查看全部')
    expect(wrapper.findAll('img')).toHaveLength(4)
    expect(wrapper.find('.evidence-toolbar').exists()).toBe(false)
    expect(wrapper.find('.evidence-canvas').exists()).toBe(false)
    expect(wrapper.find('.evidence-file-list').exists()).toBe(false)
    expect(wrapper.find('.evidence-folder-button').exists()).toBe(false)
    expect(requests.filter(({ url }) => !url.search).map(({ url }) => url.pathname)).toEqual([
      '/api/v1/records/session-one/evidence/1/thumbnail',
      '/api/v1/records/session-one/evidence/2/thumbnail',
      '/api/v1/records/session-one/evidence/3/thumbnail',
      '/api/v1/records/session-one/evidence/4/thumbnail',
    ])
    expect(
      requests.every(
        ({ options }) =>
          (options.headers as Record<string, string>).Authorization === 'Bearer evidence-token',
      ),
    ).toBe(true)
    expect(
      wrapper.findAll('img').every((image) => image.attributes('src')?.startsWith('blob:')),
    ).toBe(true)
    expect(wrapper.find('.evidence-thumbnail button').exists()).toBe(false)
  })

  it('点击指定缩略图后保留文件名、键盘切图、缩放和文件列表，关闭时释放原图', async () => {
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    await wrapper.findAll('.evidence-thumbnail')[2]!.trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')

    expect(dialog.get('.evidence-filename').text()).toBe('frame-3.jpg')
    expect(dialog.get('.evidence-canvas img').attributes('alt')).toBe('frame-3.jpg')
    expect(dialog.get('.evidence-controls').text()).toContain('3 / 6')
    expect(dialog.findAll('.evidence-file')).toHaveLength(6)
    await dialog.get('.evidence-canvas').trigger('keydown', { key: 'ArrowLeft' })
    await flushPromises()
    expect(dialog.get('.evidence-filename').text()).toBe('frame-2.jpg')
    await dialog.get('.evidence-canvas').trigger('keydown', { key: 'ArrowRight' })
    await dialog.get('[aria-label="放大图片"]').trigger('click')
    await flushPromises()
    expect(dialog.get('.evidence-controls').text()).toContain('125%')
    expect(dialog.get('.evidence-zoom').attributes('style')).toContain('width: 125%')
    const source = dialog.get('.evidence-canvas img').attributes('src')
    await dialog.get('[aria-label="关闭对话框"], .el-dialog__headerbtn').trigger('click')
    await flushPromises()

    expect(wrapper.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(4)
    expect(revokeObjectURL).toHaveBeenCalledWith(source)
    expect(requests.filter(({ url }) => url.searchParams.has('page'))).toHaveLength(1)
    await wrapper.findAll('.evidence-thumbnail')[0]!.trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-controls').text()).toContain('100%')
    expect(wrapper.get('.evidence-filename').text()).toBe('frame-1.jpg')
  })

  it('查看全部按 24 张跨页切换，关闭后恢复第一页的四张预览', async () => {
    respond = (url) =>
      url.searchParams.has('page')
        ? success(evidencePage(25, Number(url.searchParams.get('page'))))
        : new Response(new Blob(['image']))
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    await wrapper.findAll('.evidence-thumbnail')[3]!.trigger('click')
    await wrapper.findAll('.evidence-file')[23]!.trigger('click')
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-filename').text()).toBe('frame-25.jpg')
    expect(wrapper.get('.evidence-controls').text()).toContain('25 / 25')
    expect(wrapper.get('[aria-label="下一张图片"]').attributes('disabled')).toBeDefined()
    await wrapper.get('.evidence-canvas').trigger('keydown', { key: 'ArrowLeft' })
    await flushPromises()
    expect(wrapper.get('.evidence-filename').text()).toBe('frame-24.jpg')
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="关闭对话框"], .el-dialog__headerbtn').trigger('click')
    await flushPromises()
    expect(
      wrapper.findAll('.evidence-thumbnail img').map((image) => image.attributes('alt')),
    ).toEqual(['frame-1.jpg', 'frame-2.jpg', 'frame-3.jpg', 'frame-4.jpg'])
    expect(
      requests.filter(({ url }) => url.search).map(({ url }) => url.searchParams.get('page')),
    ).toEqual(['1', '2', '1', '2', '1'])
  })

  it('跨页读取保留同一画布，快速关闭取消列表且不显示旧文件名', async () => {
    respond = (url) =>
      url.search
        ? success(evidencePage(25, Number(url.searchParams.get('page'))))
        : new Response(new Blob(['image']))
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    expect(wrapper.get('.evidence-preview-heading h3').text()).toBe('证据图片（25 张）')
    await wrapper.get('.evidence-view-all').trigger('click')
    await flushPromises()
    await wrapper.findAll('.evidence-file')[23]!.trigger('click')
    await flushPromises()
    const canvas = wrapper.get('.evidence-canvas').element
    const oldSource = wrapper.get('.evidence-canvas img').attributes('src')
    const nextPage = deferredResponse()
    respond = (url) =>
      url.searchParams.get('page') === '2'
        ? nextPage.promise
        : url.search
          ? success(evidencePage(25))
          : new Response(new Blob(['image']))
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    expect(wrapper.get('.evidence-canvas').element).toBe(canvas)
    expect(wrapper.get('.evidence-canvas').attributes('aria-busy')).toBe('true')
    expect(wrapper.find('.evidence-filename').exists()).toBe(false)
    expect(wrapper.find('.evidence-canvas img').exists()).toBe(false)
    expect(revokeObjectURL).toHaveBeenCalledWith(oldSource)
    const pending = requests.find(({ url }) => url.searchParams.get('page') === '2')!

    await wrapper.get('[aria-label="关闭对话框"], .el-dialog__headerbtn').trigger('click')
    expect(pending.options.signal?.aborted).toBe(true)
    nextPage.resolve(success(evidencePage(25, 2)))
    await flushPromises()
    expect(wrapper.find('.el-dialog').exists()).toBe(false)
    expect(
      wrapper.findAll('.evidence-thumbnail img').map((image) => image.attributes('alt')),
    ).toEqual(['frame-1.jpg', 'frame-2.jpg', 'frame-3.jpg', 'frame-4.jpg'])
  })

  it('图片切换不等待淡入完成，选中状态和文件名即时一致', async () => {
    const wrapper = mountViewer()
    await flushPromises()
    const canvas = wrapper.get('.evidence-canvas').element
    const firstSource = wrapper.get('img').attributes('src')
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-canvas').element).toBe(canvas)
    expect(wrapper.get('.evidence-filename').text()).toBe('frame-3.jpg')
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('frame-3.jpg')
    expect(wrapper.get('.evidence-canvas .el-image').classes()).not.toContain('is-ready')
    expect(
      wrapper.findAll('.evidence-file').map((button) => button.attributes('aria-pressed')),
    ).toEqual(['false', 'false', 'true', 'false', 'false', 'false'])
    expect(revokeObjectURL).toHaveBeenCalledWith(firstSource)
    await wrapper.get('.evidence-canvas img').trigger('load')
    expect(wrapper.get('.evidence-canvas .el-image').classes()).toContain('is-ready')
  })

  it('弹窗退出内容仍在时立即释放原图，关闭期间不再读取或显示迟到解码', async () => {
    const PresenceHarness = defineComponent({
      props: ['modelValue'],
      emits: ['update:modelValue'],
      template: `<section class="dialog-presence" :data-open="modelValue">
        <button aria-label="关闭对话框" @click="$emit('update:modelValue', false)">关闭</button>
        <slot />
      </section>`,
    })
    const wrapper = mount(EvidenceViewer, {
      props: { cycleId: 'session-one', compact: true },
      global: { stubs: { ElDialog: PresenceHarness } },
    })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.find('.evidence-canvas img').exists()).toBe(false)
    expect(
      requests.filter(({ url }) => !url.search && !url.pathname.endsWith('/thumbnail')),
    ).toHaveLength(0)
    const presence = wrapper.get('.dialog-presence').element
    await wrapper.get('.evidence-thumbnail').trigger('click')
    await flushPromises()
    const image = wrapper.get<HTMLImageElement>('.evidence-canvas img')
    const source = image.attributes('src')
    let finishDecode!: () => void
    image.element.decode = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishDecode = resolve
        }),
    )
    await image.trigger('load')
    const requestCount = requests.length
    await wrapper.get('[aria-label="关闭对话框"], .el-dialog__headerbtn').trigger('click')
    expect(wrapper.get('.dialog-presence').element).toBe(presence)
    expect(wrapper.get('.dialog-presence').attributes('data-open')).toBe('false')
    expect(wrapper.find('.evidence-canvas img').exists()).toBe(false)
    expect(revokeObjectURL).toHaveBeenCalledWith(source)
    finishDecode()
    await flushPromises()
    expect(wrapper.find('.evidence-canvas img').exists()).toBe(false)
    expect(requests).toHaveLength(requestCount)
    await wrapper.get('.evidence-thumbnail').trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-canvas .el-image').classes()).not.toContain('is-ready')
    expect(wrapper.get('.evidence-filename').text()).toBe('frame-1.jpg')
  })

  it.each([new Error('目录打开失败'), '目录打开失败'])(
    '原生文件夹按钮仅按周期标识调用，并显示系统错误：%s',
    async (failure) => {
      desktop.native = true
      desktop.invoke.mockRejectedValueOnce(failure)
      const cycleId = 'session/with spaces'
      const wrapper = mountViewer({ cycleId, compact: true })
      await flushPromises()
      const button = wrapper.get('.evidence-folder-button')
      expect(button.attributes('aria-label')).toBe('打开证据文件夹')
      expect(button.text()).toBe('')
      expect(requests[0]!.url.pathname).toContain('session%2Fwith%20spaces')
      await button.trigger('click')
      await flushPromises()
      expect(desktop.invoke).toHaveBeenCalledWith('open_evidence_folder', { cycleId })
      expect(wrapper.get('[role="alert"]').text()).toBe('目录打开失败')
      await button.trigger('click')
      await flushPromises()
      expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    },
  )

  it('历史详情的大图弹窗保留桌面命令的字符串错误', async () => {
    // 模拟桌面命令返回目录打开失败。
    desktop.native = true
    desktop.invoke.mockRejectedValueOnce('无法打开系统文件管理器：拒绝访问。')
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    await wrapper.get('.evidence-view-all').trigger('click')
    await flushPromises()

    // 点击大图弹窗的目录按钮并核对错误原文。
    await wrapper.get('.evidence-toolbar .el-button.is-text').trigger('click')
    await flushPromises()
    expect(desktop.invoke).toHaveBeenCalledWith('open_evidence_folder', {
      cycleId: 'session-one',
    })
    expect(wrapper.get('[role="alert"]').text()).toBe('无法打开系统文件管理器：拒绝访问。')
  })

  it.each([
    { compact: true, detail: true },
    { compact: true, detail: false },
    { compact: false, detail: false },
  ])('缺图时展示并复制相对路径 %o', async (options) => {
    const path = '2026/04/18/1/session-one'
    const writeText = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    respond = () => success({ ...evidencePage(0), state: 'missing_directory', count: null, relative_directory: path })
    const wrapper = mountViewer(options)
    await flushPromises()
    const empty = wrapper.get('[role="status"]')
    expect(empty.text()).toContain('证据目录不存在')
    expect(empty.get('code').text()).toBe(path)
    await empty.get('button').trigger('click')
    expect(writeText).toHaveBeenCalledWith(path)

    // 根外旧目录没有可用的相对路径时仍显示缺图状态。
    respond = () => success({ ...evidencePage(0), state: 'missing_directory', count: null, relative_directory: null })
    await wrapper.setProps({ cycleId: 'another-cycle' })
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain('证据目录不存在')
    expect(wrapper.find('.missing-evidence-path').exists()).toBe(false)
  })

  it.each([
    ['no_images', '证据目录中没有 JPG / JPEG / BMP 图片', 0],
    ['missing_directory', '证据目录不存在', null],
    ['access_denied', '没有读取证据目录的权限', null],
    ['read_error', '证据目录读取失败', null],
  ])('保留 %s 的精确空状态，并允许重新读取', async (state, title, count) => {
    desktop.native = true
    respond = () => success({ ...evidencePage(0), state, count })
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain(title)
    expect(wrapper.find('.evidence-folder-button').exists()).toBe(state !== 'missing_directory')
    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(0)
    await wrapper.get('.el-button.is-text').trigger('click')
    await flushPromises()
    expect(requests).toHaveLength(2)
  })

  it('接口失败时显示错误并通过原有重试按钮恢复预览', async () => {
    respond = () =>
      new Response(JSON.stringify({ success: false, message: '证据服务不可用' }), { status: 503 })
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('证据服务不可用')
    respond = (url) => (url.search ? success(evidencePage(2)) : new Response(new Blob(['image'])))
    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(2)
  })

  it('缩略图错误不会嵌套重试按钮，大图仍提供鉴权重试', async () => {
    respond = (url) => (url.search ? success(evidencePage(1)) : new Response('', { status: 404 }))
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    expect(wrapper.get('.evidence-thumbnail').text()).toContain('404')
    expect(wrapper.find('.evidence-thumbnail button').exists()).toBe(false)
    await wrapper.get('.evidence-thumbnail').trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-canvas .el-button.is-text').text()).toBe('重新读取')
    respond = (url) =>
      url.search ? success(evidencePage(1)) : new Response(new Blob(['recovered']))
    await wrapper.get('.evidence-canvas .el-button.is-text').trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('frame-1.jpg')
  })

  it('切换周期时关闭大图并忽略旧列表和旧目录操作的迟到结果', async () => {
    desktop.native = true
    const wrapper = mountViewer({ compact: true })
    await flushPromises()
    await wrapper.get('.evidence-thumbnail').trigger('click')
    await flushPromises()
    let rejectFolder!: (reason: Error) => void
    desktop.invoke.mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectFolder = reject
        }),
    )
    await wrapper.get('.evidence-folder-button').trigger('click')
    const pending = deferredResponse()
    respond = (url) => (url.search ? pending.promise : new Response(new Blob(['image'])))
    await wrapper.get('[aria-label="刷新图片列表"]').trigger('click')
    const oldRequest = requests.filter(({ url }) => url.search).at(-1)!
    respond = (url) =>
      url.search
        ? success(evidencePage(1, 1, 'session-two'))
        : new Response(new Blob(['new-image']))
    await wrapper.setProps({ cycleId: 'session-two' })
    await flushPromises()
    expect(oldRequest.options.signal?.aborted).toBe(true)
    expect(wrapper.find('.el-dialog').exists()).toBe(false)
    pending.resolve(success(evidencePage(6)))
    rejectFolder(new Error('旧目录错误'))
    await flushPromises()
    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(1)
    expect(wrapper.text()).not.toContain('旧目录错误')
    expect(requests.at(-1)!.url.pathname).toContain('session-two')
  })

  it('非激活状态不读取数据，失活时关闭弹窗并释放所有图片地址', async () => {
    const wrapper = mountViewer({ compact: true, active: false })
    await flushPromises()
    expect(requests).toHaveLength(0)
    await wrapper.setProps({ active: true })
    await flushPromises()
    await wrapper.get('.evidence-thumbnail').trigger('click')
    await flushPromises()
    const sources = wrapper.findAll('img').map((image) => image.attributes('src'))
    const count = requests.length
    await wrapper.setProps({ active: false })
    await flushPromises()
    expect(requests).toHaveLength(count)
    expect(wrapper.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.find('img').exists()).toBe(false)
    sources.forEach((source) => expect(revokeObjectURL).toHaveBeenCalledWith(source))
  })

  it('真实嵌套弹窗关闭大图时保留外层记录详情', async () => {
    const parent = defineComponent({
      components: { ElDialog, EvidenceViewer },
      setup: () => ({ open: ref(true) }),
      template: `<ElDialog v-model="open" title="记录详情">
        <EvidenceViewer cycle-id="session-one" compact />
      </ElDialog>`,
    })
    const wrapper = mount(parent, { attachTo: document.body })
    wrappers.push(wrapper)
    await flushPromises()
    const body = new DOMWrapper(document.body)
    await body.findAll('.evidence-thumbnail')[2]!.trigger('click')
    await flushPromises()
    expect(body.findAll('.el-dialog')).toHaveLength(2)
    expect(body.get('.evidence-filename').text()).toBe('frame-3.jpg')
    await body.findAll('[aria-label="关闭对话框"], .el-dialog__headerbtn')[1]!.trigger('click')
    await flushPromises()
    expect(body.findAll('.el-dialog')).toHaveLength(1)
    expect(body.get('.el-dialog').text()).toContain('记录详情')
    expect(body.find('.evidence-canvas').exists()).toBe(false)
    await body.get('.evidence-thumbnail').trigger('click')
    await flushPromises()
    await body.get('.evidence-canvas').trigger('keydown', { key: 'Escape' })
    await flushPromises()
    expect(body.findAll('.el-dialog')).toHaveLength(1)
    expect(body.get('.el-dialog').text()).toContain('记录详情')
  })

  it('缓存页面失活时关闭弹窗，返回后恢复第一页预览', async () => {
    const visible = ref(true)
    const parent = defineComponent({
      setup: () => () =>
        h(
          KeepAlive,
          {},
          {
            default: () =>
              visible.value ? h(EvidenceViewer, { cycleId: 'session-one', compact: true }) : null,
          },
        ),
    })
    const wrapper = mount(parent, { global: { stubs: { ElDialog: DialogHarness } } })
    wrappers.push(wrapper)
    await flushPromises()
    await wrapper.get('.evidence-thumbnail').trigger('click')
    await flushPromises()
    visible.value = false
    await flushPromises()
    visible.value = true
    await flushPromises()
    expect(wrapper.find('.el-dialog').exists()).toBe(false)
    expect(wrapper.findAll('.evidence-thumbnail')).toHaveLength(4)
    expect(requests.filter(({ url }) => url.search)).toHaveLength(2)
  })

  it('人工复核默认不选图片，选中状态跨页保留', async () => {
    respond = (url) =>
      url.searchParams.has('page')
        ? success(evidencePage(25, Number(url.searchParams.get('page'))))
        : new Response(new Blob(['image']))
    const selectedImageIds = ref<string[]>([])
    const wrapper = mount(EvidenceViewer, {
      props: {
        cycleId: 'session-one',
        selectable: true,
        selectedImageIds: selectedImageIds.value,
        'onUpdate:selectedImageIds': (imageIds: string[]) => {
          selectedImageIds.value = imageIds
          void wrapper.setProps({ selectedImageIds: imageIds })
        },
      },
      global: { stubs: { ElDialog: DialogHarness } },
    })
    wrappers.push(wrapper)
    await flushPromises()
    expect(
      wrapper
        .findAll('input[type="checkbox"]')
        .every((input) => (input.element as HTMLInputElement).checked === false),
    ).toBe(true)
    await wrapper.find('.evidence-current-checkbox input').setValue(true)
    expect(selectedImageIds.value).toEqual(['1'])
    for (let pageStep = 0; pageStep < 24; pageStep += 1) {
      await wrapper.get('[aria-label="下一张图片"]').trigger('click')
    }
    await flushPromises()
    expect(wrapper.get('.evidence-filename').text()).toBe('frame-25.jpg')
    expect(selectedImageIds.value).toEqual(['1'])
  })
})

describe('周期详情左栏证据复核面板', () => {
  /**
   * 挂载详情左栏并按请求的每页数量返回证据。
   * Args:
   *   count: 证据图片总数。
   * Returns:
   *   object // 详情面板测试数据
   *     wrapper // 可操作 DOM 的组件包装器
   *     imageIds // 当前留存的证据图片编号
   */
  function mountDetail(count: number) {
    respond = (url) =>
      url.search
        ? success(
            evidencePage(
              count,
              Number(url.searchParams.get('page')),
              'session-one',
              Number(url.searchParams.get('page_size')),
            ),
          )
        : new Response(new Blob(['authenticated-image']))
    const imageIds = ref<string[]>([])
    const wrapper = mount(EvidenceViewer, {
      props: {
        cycleId: 'session-one',
        compact: true,
        detail: true,
        selectable: true,
        selectedImageIds: imageIds.value,
        'onUpdate:selectedImageIds': (nextIds: string[]) => {
          imageIds.value = nextIds
          void wrapper.setProps({ selectedImageIds: nextIds })
        },
      },
      global: { stubs: { ElDialog: DialogHarness } },
    })
    wrappers.push(wrapper)
    return { wrapper, imageIds }
  }

  it('每页读取六张缩略图，默认不勾选任何留存图片', async () => {
    const { wrapper } = mountDetail(13)
    await flushPromises()

    expect(wrapper.get('.evidence-detail-title').text()).toBe('证据图片')
    expect(wrapper.get('.evidence-detail-heading small').text()).toBe('（13 张）')
    expect(wrapper.findAll('.evidence-detail-thumbnail')).toHaveLength(6)
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('frame-1.jpg')
    expect(wrapper.get('.evidence-detail-number').text()).toBe('1 / 13')
    expect(wrapper.get('.evidence-detail-selection').text()).toContain('已选择 0 张')
    const listing = requests.find(({ url }) => url.search)!
    expect(listing.url.searchParams.get('page_size')).toBe('6')
    expect(
      requests.every(
        ({ options }) =>
          (options.headers as Record<string, string>).Authorization === 'Bearer evidence-token',
      ),
    ).toBe(true)
    expect(wrapper.find('.evidence-thumbnail').exists()).toBe(false)
    expect(wrapper.find('.evidence-view-all').exists()).toBe(false)
    expect(
      wrapper
        .findAll('.evidence-select-checkbox input')
        .every((input) => (input.element as HTMLInputElement).checked === false),
    ).toBe(true)
  })

  it('点击缩略图立即切换大图，勾选跨页保留并同步已选数量', async () => {
    const { wrapper, imageIds } = mountDetail(13)
    await flushPromises()
    await wrapper.findAll('.evidence-detail-preview')[2]!.trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('frame-3.jpg')
    expect(wrapper.get('.evidence-detail-number').text()).toBe('3 / 13')
    expect(wrapper.findAll('.evidence-detail-thumbnail')[2]!.classes()).toContain('active')
    expect(wrapper.get('[aria-pressed="true"].evidence-detail-preview').text()).toContain('#3')

    const firstPage = wrapper.findAll('.evidence-select-checkbox input')
    await firstPage[0]!.setValue(true)
    await firstPage[2]!.setValue(true)
    expect(imageIds.value).toEqual(['1', '3'])

    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-detail-selection').text()).toContain('已选择 2 张')
    expect(wrapper.findAll('.evidence-detail-sequence').map((tag) => tag.text())).toEqual([
      '#7',
      '#8',
      '#9',
      '#10',
      '#11',
      '#12',
    ])
    await wrapper.findAll('.evidence-select-checkbox input')[0]!.setValue(true)
    expect(imageIds.value).toEqual(['1', '3', '7'])

    await wrapper.get('[aria-label="上一页"]').trigger('click')
    await flushPromises()
    expect(
      wrapper
        .findAll('.evidence-select-checkbox input')
        .filter((input) => (input.element as HTMLInputElement).checked),
    ).toHaveLength(2)
  })

  it('放大原图沿用当前分页，关闭后保留分页、勾选和方向键切图', async () => {
    const { wrapper, imageIds } = mountDetail(13)
    await flushPromises()
    await wrapper.findAll('.evidence-select-checkbox input')[4]!.setValue(true)
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('.evidence-detail-preview')[1]!.trigger('click')
    await flushPromises()
    expect(wrapper.get('.evidence-detail-number').text()).toBe('8 / 13')

    await wrapper.get('[aria-label="放大查看原图"]').trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"]')
    expect(dialog.attributes('aria-label')).toBe('证据原图 8 / 13')
    expect(dialog.get('img').attributes('alt')).toBe('frame-8.jpg')
    await dialog.get('[aria-label="关闭对话框"]').trigger('click')
    await flushPromises()

    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)
    expect(wrapper.get('.evidence-detail-number').text()).toBe('8 / 13')
    expect(imageIds.value).toEqual(['5'])
    await wrapper.get('.evidence-canvas').trigger('keydown', { key: 'ArrowRight' })
    await flushPromises()
    expect(wrapper.get('.evidence-canvas img').attributes('alt')).toBe('frame-9.jpg')
    expect(wrapper.get('.evidence-detail-number').text()).toBe('9 / 13')
  })

  it('末页只渲染剩余缩略图，最后一张禁用下一张', async () => {
    const { wrapper } = mountDetail(13)
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    await wrapper.get('[aria-label="下一页"]').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.evidence-detail-sequence').map((tag) => tag.text())).toEqual([
      '#13',
    ])
    expect(wrapper.get('.evidence-detail-number').text()).toBe('13 / 13')
    expect(wrapper.get('[aria-label="下一张图片"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[aria-label="放大查看原图"]').attributes('disabled')).toBeUndefined()
  })

  it('详情面板提供一键保留此图、精密光学放大镜与 180 度翻转控制', async () => {
    const { wrapper, imageIds } = mountDetail(3)
    await flushPromises()

    // 验证底部胶片带一键保留开关与复选框双向同步。
    const keepButton = wrapper.get('.evidence-detail-keep-btn')
    expect(keepButton.text()).toContain('保留此图')
    expect(keepButton.attributes('aria-pressed')).toBe('false')

    await keepButton.trigger('click')
    expect(imageIds.value).toEqual(['1'])
    expect(wrapper.get('.evidence-detail-keep-btn').text()).toContain('已保留')
    expect(wrapper.get('.evidence-detail-keep-btn').attributes('aria-pressed')).toBe('true')
    expect(
      (wrapper.findAll('.evidence-select-checkbox input')[0]!.element as HTMLInputElement).checked,
    ).toBe(true)

    // 开启精密光学放大镜，验证倍率滚轮调节与快捷键 Z（忽略组合键）。
    const loupeButton = wrapper.get('[aria-label="精密光学放大镜"]')
    expect(loupeButton.attributes('aria-pressed')).toBe('false')
    expect(document.body.querySelector('.evidence-optical-loupe')).toBeNull()

    await loupeButton.trigger('click')
    expect(loupeButton.attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('.evidence-detail-canvas').classes()).toContain('loupe-ready')
    expect(wrapper.get('.evidence-loupe-hint').text()).toContain('3.0×')
    expect(document.body.querySelector('.evidence-optical-loupe')).not.toBeNull()

    // 模拟已解码原图与 object-fit: contain 留黑区域，验证镜片仅在图像区内显示。
    const imgElement = wrapper.get('.evidence-detail-image img').element as HTMLImageElement
    Object.defineProperty(imgElement, 'naturalWidth', { value: 1280, configurable: true })
    Object.defineProperty(imgElement, 'naturalHeight', { value: 1024, configurable: true })
    vi.spyOn(imgElement, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      top: 0,
      right: 800,
      bottom: 256,
      width: 800,
      height: 256,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    })
    await wrapper.get('.evidence-detail-canvas').trigger('mousemove', { clientX: 400, clientY: 128 })
    expect(
      document.body.querySelector('.evidence-optical-loupe')?.classList.contains('visible'),
    ).toBe(true)
    await wrapper.get('.evidence-detail-canvas').trigger('mousemove', { clientX: 20, clientY: 128 })
    expect(
      document.body.querySelector('.evidence-optical-loupe')?.classList.contains('visible'),
    ).toBe(false)

    await wrapper.get('.evidence-detail-canvas').trigger('wheel', { deltaY: -100 })
    expect(wrapper.get('.evidence-loupe-hint').text()).toContain('3.5×')
    await wrapper.get('.evidence-detail-canvas').trigger('wheel', { deltaY: 100 })
    expect(wrapper.get('.evidence-loupe-hint').text()).toContain('3.0×')

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'z', ctrlKey: true }))
    await flushPromises()
    expect(loupeButton.attributes('aria-pressed')).toBe('true')
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'z' }))
    await flushPromises()
    expect(loupeButton.attributes('aria-pressed')).toBe('false')
    expect(document.body.querySelector('.evidence-optical-loupe')).toBeNull()

    // 切换 180 度翻转并验证快捷键 R 与组合键隔离。
    const rotateButton = wrapper.get('[aria-label="翻转 180 度"]')
    expect(rotateButton.attributes('aria-pressed')).toBe('false')
    await rotateButton.trigger('click')
    expect(rotateButton.attributes('aria-pressed')).toBe('true')
    expect(wrapper.get('.evidence-detail-stage').classes()).toContain('is-rotated')

    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'r', metaKey: true }))
    await flushPromises()
    expect(rotateButton.attributes('aria-pressed')).toBe('true')
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'r' }))
    await flushPromises()
    expect(rotateButton.attributes('aria-pressed')).toBe('false')
    expect(wrapper.get('.evidence-detail-stage').classes()).not.toContain('is-rotated')
  })

  it('详情面板空状态保留原有提示，不渲染缩略图与分页', async () => {
    const { wrapper } = mountDetail(0)
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toContain('证据目录中没有 JPG / JPEG / BMP 图片')
    expect(wrapper.find('.evidence-canvas').exists()).toBe(false)
    expect(wrapper.find('.evidence-detail-footer').exists()).toBe(false)
    expect(wrapper.findAll('.evidence-detail-thumbnail')).toHaveLength(0)
  })
})
