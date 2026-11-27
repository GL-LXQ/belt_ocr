import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { ElMessage, ElOption, ElSelect } from 'element-plus'
import CameraDebugView from './CameraDebugView.vue'
import { runtime } from '../composables/useRuntime'
import { configureApi } from '../lib/api'
import type { FrameState } from '../lib/cameraDebug'
import type { Snapshot } from '../lib/types'
import { findSelect } from '../testControls'

// 用测试命令代替桌面程序，测试中不会真的打开文件管理器。
const native = vi.hoisted(() => ({ enabled: false, invoke: vi.fn() }))
vi.mock('@tauri-apps/api/core', () => ({ isTauri: () => native.enabled, invoke: native.invoke }))

// 准备一台已绑定机台的相机和一台未绑定的相机。
const catalog = {
  devices: [
    {
      name: 'LRCP 一',
      binding: 'usb:one',
      machine_name: '三号机',
      frequency_roi: [0, 0, 640, 480],
      frequency_exposure: -6,
    },
    {
      name: 'LRCP 二',
      binding: 'usb:two',
      machine_name: null,
      frequency_roi: null,
      frequency_exposure: null,
    },
  ],
  configured_size: [640, 480],
  default_exposure: -6,
  directory: '/samples/frequency_samples',
}
let state: FrameState
let wrapper: VueWrapper
let request: ReturnType<typeof vi.fn>
let bitmap: { close: ReturnType<typeof vi.fn> }
let clipboard: ReturnType<typeof vi.fn>
let drawImage: ReturnType<typeof vi.fn>
let clearRect: ReturnType<typeof vi.fn>

/** 按后台的写法，把中文转成可以放进响应头的文字。 */
function getFrameHeader() {
  return JSON.stringify(state).replace(
    /[^\x00-\x7f]/g,
    (character) => '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'),
  )
}

function respond(data: unknown) {
  return new Response(JSON.stringify({ success: true, data }))
}

function getButton(text: string) {
  return wrapper.findAll('button').find((item) => item.text() === text)!
}

async function click(text: string) {
  await getButton(text).trigger('click')
  await flushPromises()
}

async function showPreview() {
  wrapper = mount(CameraDebugView)
  await flushPromises()
  await click('开始预览')
}

beforeEach(() => {
  // 让测试可以直接推进取下一张图的时间。
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })

  // 每次测试都从未打开相机的页面开始。
  configureApi('http://127.0.0.1:8456', 'only-in-headers')
  runtime.value = null
  sessionStorage.clear()
  native.enabled = false
  native.invoke.mockReset()

  // 记录页面对图片、剪贴板和画布的操作。
  bitmap = { close: vi.fn() }
  clipboard = vi.fn().mockResolvedValue(undefined)
  drawImage = vi.fn()
  clearRect = vi.fn()
  vi.stubGlobal(
    'createImageBitmap',
    vi.fn(async () => ({ close: bitmap.close })),
  )

  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: { writeText: clipboard },
  })

  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(
    () => ({ drawImage, clearRect }) as unknown as CanvasRenderingContext2D,
  )

  // 准备预览响应头携带的画面读数。
  state = {
    width: 640,
    height: 480,
    fps: 59.8,
    readback: -6,
    exposure: -6,
    exposure_warning: '',
    burst: null,
  }

  // 让页面平时使用的接口返回本次测试的数据。
  request = vi.fn(async (address: string, init: RequestInit) => {
    const path = new URL(address).pathname
    const body = init.body ? JSON.parse(String(init.body)) : {}
    if (path.endsWith('/devices')) return respond(catalog)
    if (path.endsWith('/status')) return respond(state.burst)

    // 预览图的正文和响应头各有自己的测试数据。
    if (path.endsWith('/frame'))
      return new Response(new Blob(['jpeg']), { headers: { 'X-Camera-State': getFrameHeader() } })
    if (path.endsWith('/snapshot')) return respond('/samples/20261127_101112_123000.png')

    // 模拟后台确认开始或停止连拍。
    if (path.endsWith('/burst')) {
      state.burst = {
        active: init.method === 'POST',
        frame_count: 2,
        directory: '/samples/batch',
        error: '',
      }
      return respond(state.burst)
    }

    // 模拟相机接受新曝光值。
    if (path.endsWith('/exposure')) {
      state.exposure = state.readback = body.exposure
      return respond(null)
    }

    // 模拟一键写入已绑定机台的频率 ROI。
    if (path.endsWith('/machine-roi')) {
      return respond({ machine_id: 3, machine_name: '三号机', roi: body.roi })
    }

    // 模拟一键写入已绑定机台的频率手动曝光。
    if (path.endsWith('/machine-exposure')) {
      return respond({ machine_id: 3, machine_name: '三号机', exposure: body.exposure })
    }

    // 模拟新开的预览返回实际画面尺寸。
    if (init.method === 'PUT') {
      state.width = body.size[0]
      state.height = body.size[1]
      return respond({ width: state.width, height: state.height })
    }
    return respond(null)
  })
  vi.stubGlobal('fetch', request)
})

afterEach(() => {
  // 在两个测试之间还原浏览器环境。
  ElMessage.closeAll()
  wrapper?.unmount()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  configureApi('')
  runtime.value = null
})

describe('调试相机', () => {
  it('显示绑定机台、三档分辨率、配置提示和双标签占位', async () => {
    // 核对下拉列表给两台相机显示的绑定情况。
    await showPreview()
    const devices = findSelect(wrapper, 'select[aria-label="摄像头"]')
    const sizes = findSelect(wrapper, 'select[aria-label="分辨率"]')
    const deviceOptions = devices.findAllComponents(ElOption)
    expect(deviceOptions.map((item) => item.props('label'))).toEqual([
      'LRCP 一 · 已绑定：三号机',
      'LRCP 二 · 未绑定',
    ])
    expect(deviceOptions.map((item) => item.props('value'))).toEqual(['usb:one', 'usb:two'])

    // 核对可选的三档分辨率。
    expect(sizes.findAllComponents(ElOption).map((item) => item.props('label'))).toEqual([
      '640×480',
      '1280×720',
      '1920×1080',
    ])

    // 换分辨率后应清除旧选框。
    await wrapper.get('[aria-label="ROI 宽"]').setValue('30')
    for (const index of [1, 2]) {
      sizes.vm.$emit('update:modelValue', index)
      sizes.vm.$emit('change', index)
      await flushPromises()
      expect(wrapper.text()).toContain('与系统配置 640×480 不一致')
      expect(wrapper.text()).toContain('保存范围 · 全幅')
    }

    // 检查复制的是当前选中那台相机的标识。
    devices.vm.$emit('update:modelValue', 'usb:two')
    devices.vm.$emit('change', 'usb:two')
    await flushPromises()
    await click('复制标识')
    expect(clipboard).toHaveBeenLastCalledWith('usb:two')
    await click('复制保存目录')
    expect(clipboard).toHaveBeenLastCalledWith(catalog.directory)

    // 切到皮带相机时，原来的取图请求应该结束。
    const signal = request.mock.calls.filter(([url]) => url.endsWith('/frame')).at(-1)![1].signal
    await click('皮带相机')
    expect(wrapper.get('[role=tabpanel]').text()).toContain('皮带相机调试待接入')
    expect(signal.aborted).toBe(true)

    // 回到频率相机后可以重新查找设备。
    await click('频率相机')
    expect(getButton('开始预览').exists()).toBe(true)
    await click('刷新设备')
    expect(request.mock.calls.filter(([url]) => url.endsWith('/devices'))).toHaveLength(3)
  })

  it('按实际像素反向拖选、实时微调和限幅，参考线与像素特写只在显示层', async () => {
    // 把 640×480 的图显示在一半大小的画布里。
    await showPreview()
    const canvas = wrapper.get('canvas')
    vi.spyOn(canvas.element, 'getBoundingClientRect').mockReturnValue({
      left: 10,
      top: 20,
      width: 320,
      height: 240,
    } as DOMRect)

    // 往左上拖动，核对选框坐标已经换算成原图像素。
    await canvas.trigger('pointerdown', { button: 0, clientX: 110, clientY: 100 })
    await canvas.trigger('pointermove', { clientX: 20, clientY: 30 })
    expect(wrapper.get('.frame-label').text()).toContain('[20, 20, 180, 140]')
    await canvas.trigger('pointerup', { clientX: -200, clientY: -200 })
    expect(wrapper.get('.frame-label').text()).toContain('[0, 0, 200, 160]')
    expect(wrapper.get('[aria-label="ROI 宽"]').element).toHaveProperty('value', '200')
    const detailCanvas = wrapper.get('[aria-label="ROI 像素特写"]')
    expect(detailCanvas.attributes('width')).toBe('200')
    expect(wrapper.get('.detail-scroll').classes()).toContain('is-fit')

    // 切到 3× 缩放时按三倍原图像素展开特写画布。
    await click('3×')
    expect(wrapper.get('.detail-scroll').classes()).not.toContain('is-fit')
    expect(wrapper.get('[aria-label="ROI 像素特写"]').attributes('style')).toContain('600px')

    // 输入超出画面的坐标，核对复制出的选框仍在图内。
    await wrapper.get('[aria-label="ROI X"]').setValue('9999')
    await wrapper.get('[aria-label="ROI 高"]').setValue('9999')
    await wrapper.get('[aria-label="ROI Y"]').setValue('-8')
    await click('复制 ROI')
    expect(clipboard).toHaveBeenCalledWith('[639, 0, 1, 480]')
    expect(wrapper.get('.frame-label').text()).toContain('[639, 0, 1, 480]')

    // 打开水平参考线后核对画面辅助提示与帧率。
    await click('水平参考线')
    expect(wrapper.find('[aria-label="水平参考线"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('59.8 FPS')

    // 核对截图请求只提交原图选框。
    await click('单张截图')
    const snapshot = request.mock.calls.find(([url]) => url.endsWith('/snapshot'))!
    expect(JSON.parse(snapshot[1].body)).toEqual({ roi: [639, 0, 1, 480] })
    expect(wrapper.text()).toContain('/samples/20261127_101112_123000.png')

    // 清除选框后应恢复成保存全图。
    await click('清除 ROI')
    expect(wrapper.find('.roi-detail').exists()).toBe(false)
    expect(wrapper.text()).toContain('保存范围 · 全幅')
  })

  it('应用手动曝光与步进微调，连拍锁定参数，手停和后端自动停止均恢复控件', async () => {
    native.enabled = true
    await showPreview()
    const exposureInput = wrapper.get('[aria-label="手动曝光步进"]')
    await exposureInput.setValue('-8')
    await flushPromises()
    await wrapper.get('[aria-label="降低曝光"]').trigger('click')
    await flushPromises()
    expect(exposureInput.element).toHaveProperty('value', '-9')
    await wrapper.get('[aria-label="提高曝光"]').trigger('click')
    await flushPromises()
    expect(exposureInput.element).toHaveProperty('value', '-8')
    await click('复制曝光')
    expect(clipboard).toHaveBeenLastCalledWith('-8')

    // 连拍期间，设备和曝光控件都应暂时不可修改。
    await click('开始 20fps 连拍')
    expect(wrapper.findAllComponents(ElSelect).every((item) => item.props('disabled'))).toBe(true)
    expect(exposureInput.attributes('disabled')).toBeDefined()
    expect(wrapper.get('[aria-label="降低曝光"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('连拍中 · 2 张')

    // 手动停拍后下拉框应恢复可用。
    await click('停止连拍')
    expect(wrapper.findAllComponents(ElSelect).every((item) => !item.props('disabled'))).toBe(true)

    // 模拟后台拍满 600 张后主动结束。
    await click('开始 20fps 连拍')
    state.burst = { active: false, frame_count: 600, directory: '/samples/batch', error: '' }
    state.readback = null
    state.exposure_warning = '驱动未确认手动曝光，当前画面仍可预览。'
    await vi.advanceTimersByTimeAsync(80)
    await flushPromises()
    expect(wrapper.text()).toContain('连拍结束 · 600 张')
    expect(wrapper.text()).toContain('驱动未确认手动曝光')
    await click('打开保存目录')
    expect(native.invoke).toHaveBeenCalledWith('open_camera_debug_folder')

    // 令牌只应出现在请求头里。
    for (const [url, init] of request.mock.calls) {
      expect(url).not.toContain('only-in-headers')
      expect(init.headers.Authorization).toBe('Bearer only-in-headers')
    }
  })

  it('数字框允许删空并逐位键入，提交时限幅，步进立即更新选区', async () => {
    await showPreview()
    const width = wrapper.get<HTMLInputElement>('[aria-label="ROI 宽"]')
    const left = wrapper.get<HTMLInputElement>('[aria-label="ROI X"]')

    // 清空宽度框后等下一张图，框内应保持空白。
    width.element.value = ''
    await width.trigger('input')
    await vi.advanceTimersByTimeAsync(80)
    await flushPromises()
    expect(width.element.value).toBe('')

    // 分三次键入 200，按回车时才改变选框。
    for (const text of ['2', '20', '200']) {
      width.element.value = text
      await width.trigger('input')
      expect(wrapper.get('.frame-label').text()).toContain('全幅')
    }
    await width.trigger('keydown', { key: 'Enter' })
    expect(wrapper.get('.frame-label').text()).toContain('[0, 0, 200, 480]')

    // 输入 X 的过程中，原宽度应保持到输完为止。
    for (const text of ['', '5', '590', '20']) {
      left.element.value = text
      await left.trigger('input')
      expect(width.element.value).toBe('200')
    }
    await left.trigger('blur')
    expect(wrapper.get('.frame-label').text()).toContain('[20, 0, 200, 480]')

    // 点一步数字框的加号，绿框就应加宽一个像素。
    width.element.stepUp()
    await width.trigger('input')
    await width.trigger('change')
    expect(wrapper.get('.frame-label').text()).toContain('[20, 0, 201, 480]')

    // 空着离开输入框时恢复刚才的宽度。
    width.element.value = ''
    await width.trigger('input')
    await width.trigger('blur')
    expect(width.element.value).toBe('201')
  })

  it('忽略误点和任一边不足四个原图像素的拖动，保留原选区', async () => {
    await showPreview()
    const canvas = wrapper.get('canvas')
    vi.spyOn(canvas.element, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      top: 0,
      width: 320,
      height: 240,
    } as DOMRect)

    // 从全图状态拖出又退回起点，仍然保存全图。
    const start = { button: 0, clientX: 10, clientY: 10 }
    await canvas.trigger('pointerdown', start)
    await canvas.trigger('pointermove', { clientX: 60, clientY: 80 })
    await canvas.trigger('pointerup', start)
    expect(wrapper.get('.frame-label').text()).toContain('全幅')

    // 已有选框时分别试单击、窄竖条和窄横条。
    await wrapper.get('[aria-label="ROI 宽"]').setValue('100')
    for (const [endX, endY] of [
      [10, 10],
      [11, 80],
      [80, 11],
    ]) {
      await canvas.trigger('pointerdown', start)
      await canvas.trigger('pointerup', { clientX: endX, clientY: endY })
      expect(wrapper.get('.frame-label').text()).toContain('[0, 0, 100, 480]')
    }

    // 拖到一半又缩成窄条，也应恢复原选框。
    await canvas.trigger('pointerdown', start)
    await canvas.trigger('pointermove', { clientX: 60, clientY: 80 })
    expect(wrapper.get('.frame-label').text()).toContain('[20, 20, 100, 140]')
    await canvas.trigger('pointerup', { clientX: 11, clientY: 80 })
    expect(wrapper.get('.frame-label').text()).toContain('[0, 0, 100, 480]')

    // 两边恰好都是四个原图像素时可以选中。
    await canvas.trigger('pointerdown', start)
    await canvas.trigger('pointerup', { clientX: 12, clientY: 12 })
    expect(wrapper.get('.frame-label').text()).toContain('[20, 20, 4, 4]')
  })

  it('关闭预览后擦除最后一帧并显示空画布', async () => {
    await showPreview()
    expect(drawImage).toHaveBeenCalled()
    await click('关闭预览')
    expect(clearRect).toHaveBeenCalledWith(0, 0, 640, 480)
    expect(wrapper.get('.screen-empty').text()).toBe('尚未开始预览')
    expect(wrapper.find('.frame-label').exists()).toBe(false)
  })

  it.each(['starting', 'running', 'stopping'] as const)(
    '监测 %s 时停止取帧并禁止打开',
    async (status) => {
      await showPreview()
      runtime.value = { status, cleanup_failed: false } as Snapshot
      await nextTick()
      expect(wrapper.text()).toContain('监测运行中，请先停止监测')
      expect(getButton('开始预览').attributes('disabled')).toBeDefined()

      // 再往后等，确认页面没有继续发取图请求。
      const total = request.mock.calls.length
      await vi.advanceTimersByTimeAsync(500)
      expect(request.mock.calls).toHaveLength(total)
      expect(request.mock.calls.at(-1)![1].method).toBe('DELETE')
    },
  )

  it('KeepAlive 离页停止连拍，刷新窗口携带认证释放当前会话', async () => {
    // 用和实际导航相同的 KeepAlive 保留调试页面。
    const shown = ref(true)
    wrapper = mount(
      defineComponent({
        setup: () => () => h(KeepAlive, () => (shown.value ? h(CameraDebugView) : null)),
      }),
    )
    await flushPromises()
    await click('开始预览')
    await click('开始 20fps 连拍')

    // 切走时即使页面还在内存中，也应该发送关闭请求。
    shown.value = false
    await nextTick()
    const release = request.mock.calls.at(-1)!
    expect(release[1]).toMatchObject({ method: 'DELETE', keepalive: true })
    expect(bitmap.close).toHaveBeenCalled()

    // 重新进入后刷新窗口，应关闭新开的那次预览。
    shown.value = true
    await flushPromises()
    await click('开始预览')
    window.dispatchEvent(new Event('pagehide'))
    await nextTick()
    expect(getButton('开始预览').exists()).toBe(true)
    const latest = request.mock.calls.at(-1)!
    expect(latest[0]).not.toBe(release[0])
    expect(latest[1]).toMatchObject({ method: 'DELETE', keepalive: true })
  })

  it('窗口刷新时补交未送达的旧会话释放请求，再枚举新设备', async () => {
    // 假装上一个窗口没来得及关闭预览。
    const previous = crypto.randomUUID()
    sessionStorage.setItem('beltvision.camera-debug.owner', previous)
    wrapper = mount(CameraDebugView)
    await flushPromises()

    // 先确认旧预览关闭，之后才去查询相机列表。
    const [release, catalog] = request.mock.calls
    expect(release[0]).toContain('/sessions/' + previous)
    expect(release[1].method).toBe('DELETE')
    expect(catalog[0]).toContain('/devices')
    expect(sessionStorage.getItem('beltvision.camera-debug.owner')).toBeNull()
  })

  it('延迟返回的首帧响应不会重新启动已离开的页面', async () => {
    // 暂时扣住第一张图的回复。
    let resolveFrame!: (response: Response) => void
    const normal = request.getMockImplementation()!
    request.mockImplementation((url, options) =>
      url.endsWith('/frame')
        ? new Promise((resolve) => {
            resolveFrame = resolve
          })
        : normal(url, options),
    )
    await showPreview()

    // 等图期间仍可查进度，取图请求应只有一个。
    await vi.advanceTimersByTimeAsync(3100)
    expect(request.mock.calls.some(([url]) => url.endsWith('/status'))).toBe(true)
    expect(request.mock.calls.filter(([url]) => url.endsWith('/frame'))).toHaveLength(1)

    // 页面切走后才送回旧图，检查它已被释放。
    await click('皮带相机')
    resolveFrame(
      new Response(new Blob(['jpeg']), { headers: { 'X-Camera-State': getFrameHeader() } }),
    )
    await flushPromises()
    expect(bitmap.close).toHaveBeenCalled()
    expect(wrapper.find('canvas').exists()).toBe(false)
  })

  it('仅在已绑定机台、已框选 ROI 且分辨率一致时允许弹窗确认写入，写入后保持预览不断', async () => {
    await showPreview()

    // 尚未框选 ROI（全幅）时按钮必须禁用，防止把全图写进机台。
    const writeButton = () => getButton('写入三号机 ROI')
    expect(writeButton().attributes('disabled')).toBeDefined()

    // 框选 ROI 后允许点击，并弹出确认弹窗核对原 ROI 与新 ROI。
    await wrapper.get('[aria-label="ROI X"]').setValue('40')
    await wrapper.get('[aria-label="ROI Y"]').setValue('30')
    await wrapper.get('[aria-label="ROI 宽"]').setValue('220')
    await wrapper.get('[aria-label="ROI 高"]').setValue('110')
    expect(writeButton().attributes('disabled')).toBeUndefined()

    await writeButton().trigger('click')
    await nextTick()
    const dialog = document.body.querySelector('.roi-confirm-dialog')!
    expect(dialog.textContent).toContain('确认写入机台频率 ROI')
    expect(dialog.textContent).toContain('三号机')
    expect(dialog.textContent).toContain('[0, 0, 640, 480]')
    expect(dialog.textContent).toContain('[40, 30, 220, 110]')

    // 点取消不发送写入请求。
    const cancelBtn = Array.from(dialog.querySelectorAll('button')).find(
      (btn) => btn.textContent?.trim() === '取消',
    )!
    cancelBtn.click()
    await flushPromises()
    expect(request.mock.calls.some(([url]) => url.endsWith('/machine-roi'))).toBe(false)

    // 再次打开并确认写入，保持当前预览且更新原 ROI 显示。
    await writeButton().trigger('click')
    await nextTick()
    const confirmBtn = Array.from(
      document.body.querySelectorAll('.roi-confirm-dialog button'),
    ).find((btn) => btn.textContent?.trim() === '确认写入') as HTMLButtonElement
    confirmBtn.click()
    await flushPromises()

    const saveCall = request.mock.calls.find(([url]) => url.endsWith('/machine-roi'))!
    expect(saveCall[1].method).toBe('PUT')
    expect(JSON.parse(saveCall[1].body)).toEqual({ roi: [40, 30, 220, 110] })
    expect(getButton('关闭预览').exists()).toBe(true)
    expect(wrapper.text()).toContain('已写入三号机 ROI [40, 30, 220, 110]')

    // 切到非系统配置分辨率或未绑定机台时按钮重新禁用。
    const sizes = findSelect(wrapper, 'select[aria-label="分辨率"]')
    sizes.vm.$emit('update:modelValue', 1)
    sizes.vm.$emit('change', 1)
    await flushPromises()
    await wrapper.get('[aria-label="ROI 宽"]').setValue('200')
    expect(writeButton().attributes('disabled')).toBeDefined()

    sizes.vm.$emit('update:modelValue', 0)
    sizes.vm.$emit('change', 0)
    await flushPromises()
    const devices = findSelect(wrapper, 'select[aria-label="摄像头"]')
    devices.vm.$emit('update:modelValue', 'usb:two')
    devices.vm.$emit('change', 'usb:two')
    await flushPromises()
    await wrapper.get('[aria-label="ROI 宽"]').setValue('200')
    expect(getButton('写入机台 ROI').attributes('disabled')).toBeDefined()
  })

  it('写入机台 ROI 失败时保留弹窗并展示后台错误原因', async () => {
    const normal = request.getMockImplementation()!
    request.mockImplementation((url, options) =>
      url.endsWith('/machine-roi')
        ? Promise.resolve(
            new Response(JSON.stringify({ success: false, message: '该机台已被删除。' }), {
              status: 404,
            }),
          )
        : normal(url, options),
    )

    await showPreview()
    await wrapper.get('[aria-label="ROI 宽"]').setValue('200')
    await getButton('写入三号机 ROI').trigger('click')
    await nextTick()
    const confirmBtn = Array.from(
      document.body.querySelectorAll('.roi-confirm-dialog button'),
    ).find((btn) => btn.textContent?.trim() === '确认写入') as HTMLButtonElement
    confirmBtn.click()
    await flushPromises()

    const dialog = document.body.querySelector('.roi-confirm-dialog')!
    expect(dialog.textContent).toContain('该机台已被删除。')
  })

  it('已绑定机台开启预览后支持弹窗确认写入曝光，驱动未确认时黄字提醒但仍可写入', async () => {
    // 未开预览前隐藏常驻驱动回读文案且写入按钮禁用。
    wrapper = mount(CameraDebugView)
    await flushPromises()
    expect(wrapper.text()).not.toContain('驱动回读')
    expect(getButton('写入三号机曝光').attributes('disabled')).toBeDefined()

    // 打开预览并模拟驱动限幅提示，调整曝光后弹出确认窗。
    state.exposure_warning = '驱动未确认手动曝光 -13，回读 -11，当前画面仍可预览。'
    await click('开始预览')
    await wrapper.get('[aria-label="手动曝光步进"]').setValue('-13')
    await flushPromises()
    expect(getButton('写入三号机曝光').attributes('disabled')).toBeUndefined()

    await getButton('写入三号机曝光').trigger('click')
    await nextTick()
    const dialog = document.body.querySelector('.exposure-confirm-dialog')!
    expect(dialog.textContent).toContain('确认写入机台频率曝光')
    expect(dialog.textContent).toContain('三号机')
    expect(dialog.textContent).toContain('-6')
    expect(dialog.textContent).toContain('-13')
    expect(dialog.textContent).toContain('回读 -11')
    expect(dialog.textContent).toContain('启动时可能会被拦截')

    // 确认写入后保持当前预览并更新反馈。
    const confirmBtn = Array.from(dialog.querySelectorAll('button')).find(
      (btn) => btn.textContent?.trim() === '确认写入',
    ) as HTMLButtonElement
    confirmBtn.click()
    await flushPromises()

    const saveCall = request.mock.calls.find(([url]) => url.endsWith('/machine-exposure'))!
    expect(saveCall[1].method).toBe('PUT')
    expect(JSON.parse(saveCall[1].body)).toEqual({ exposure: -13 })
    expect(getButton('关闭预览').exists()).toBe(true)
    expect(wrapper.text()).toContain('已写入三号机曝光 -13')

    // 切到未绑定摄像头时按钮禁用。
    const devices = findSelect(wrapper, 'select[aria-label="摄像头"]')
    devices.vm.$emit('update:modelValue', 'usb:two')
    devices.vm.$emit('change', 'usb:two')
    await flushPromises()
    expect(getButton('写入机台曝光').attributes('disabled')).toBeDefined()
  })
})
