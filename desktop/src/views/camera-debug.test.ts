import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { ElMessage, ElOption, ElSelect } from 'element-plus'
import CameraDebugView from './CameraDebugView.vue'
import { runtime } from '../composables/useRuntime'
import { configureApi } from '../lib/api'
import type { BeltCameraCatalog, BeltCameraState } from '../lib/beltCameraDebug'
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
let beltState: BeltCameraState
let beltCatalog: BeltCameraCatalog
let wrapper: VueWrapper
let request: ReturnType<typeof vi.fn>
let bitmap: { close: ReturnType<typeof vi.fn> }
let clipboard: ReturnType<typeof vi.fn>
let drawImage: ReturnType<typeof vi.fn>
let clearRect: ReturnType<typeof vi.fn>

/** 按后台的写法，把中文转成可以放进响应头的文字。 */
function getFrameHeader(value: FrameState | BeltCameraState = state) {
  return JSON.stringify(value).replace(
    /[^\x00-\x7f]/g,
    (character) => '\\u' + character.charCodeAt(0).toString(16).padStart(4, '0'),
  )
}

const beltPrefix = '/api/v1/camera-debug/belt'

function respond(data: unknown) {
  return new Response(JSON.stringify({ success: true, data }))
}

function respondBelt(path: string, init: RequestInit, body: Record<string, unknown>) {
  const session = path.slice(beltPrefix.length)
  if (session === '/devices') return respond(beltCatalog)
  if (session === '/directory') return respond({ directory: beltCatalog.directory })
  if (session.endsWith('/frame'))
    return new Response(new Blob(['jpeg']), {
      headers: { 'X-Camera-State': getFrameHeader(beltState) },
    })
  if (session.endsWith('/status')) return respond(beltState)
  if (session.endsWith('/mode')) {
    if (body.mode === 'roi') {
      const roi = body.roi as BeltCameraState['roi']
      const target = Number(body.target_fps)
      beltState = {
        ...beltState,
        mode: 'roi',
        width: roi![2],
        height: roi![3],
        roi,
        motion_band: body.motion_band as BeltCameraState['motion_band'],
        target_fps: target,
        roi_target_fps: target,
        readback_fps: target,
        fps_range: { min: 5, max: 210 },
      }
    } else
      beltState = {
        ...beltState,
        mode: 'full',
        width: 640,
        height: 480,
        target_fps: null,
        readback_fps: null,
        fps_range: { min: 5, max: 90 },
      }
    return respond(beltState)
  }
  if (session.endsWith('/fps')) {
    beltState.target_fps = beltState.readback_fps = body.target_fps as number | null
    return respond(beltState)
  }
  if (session.endsWith('/optics')) {
    if (body.restore) {
      beltState.optics.exposure_us!.value = 80
      beltState.optics.gain_db!.value = 3
      beltState.optics.strobe_enabled = true
    } else {
      if (body.exposure_us != null) beltState.optics.exposure_us!.value = Number(body.exposure_us)
      if (body.gain_db != null) beltState.optics.gain_db!.value = Number(body.gain_db)
      if (body.strobe_enabled != null)
        beltState.optics.strobe_enabled = Boolean(body.strobe_enabled)
    }
    return respond(beltState)
  }
  if (session.endsWith('/snapshot')) return respond(beltCatalog.directory + '/image.png')
  if (session.endsWith('/burst')) {
    beltState.burst = {
      active: init.method === 'POST',
      frame_count: 2,
      directory: beltCatalog.directory + '/batch',
      error: '',
    }
    return respond(beltState.burst)
  }
  if (session.endsWith('/machine-roi') || session.endsWith('/machine-fps')) {
    const device = beltCatalog.devices[0]
    const saveRegion = session.endsWith('/machine-roi') || body.sync_roi
    return respond({
      machine_id: 3,
      machine_name: device.machine_name,
      roi: saveRegion ? body.roi : device.roi,
      motion_band: saveRegion ? body.motion_band : device.motion_band,
      capture_fps: session.endsWith('/machine-fps') ? beltState.target_fps : device.capture_fps,
    })
  }
  return respond(init.method === 'PUT' ? beltState : null)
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
    exposure_version: 0,
    target_exposure_version: 0,
    exposure_warning: '',
    burst: null,
  }
  beltState = {
    serial: 'MV-123',
    mode: 'full',
    width: 640,
    height: 480,
    roi: [16, 12, 320, 96],
    motion_band: [20, 52],
    geometry: {
      width: 640,
      height: 480,
      nodes: {
        x: { min: 0, max: 632, inc: 8 },
        y: { min: 0, max: 476, inc: 4 },
        width: { min: 16, max: 640, inc: 16 },
        height: { min: 8, max: 480, inc: 8 },
      },
    },
    target_fps: null,
    roi_target_fps: 160,
    readback_fps: null,
    fps_range: { min: 5, max: 90 },
    fps: 87.2,
    resulting_frame_rate: 88.3,
    lost_packet_count: 3,
    bad_frame_count: 1,
    mean_brightness: 126.4,
    optics: {
      exposure_us: { value: 80, min: 10, max: 4000 },
      gain_db: { value: 3, min: 0, max: 12 },
      strobe_enabled: true,
    },
    warnings: [],
    saved_roi_warning: '',
    burst: null,
  }
  beltCatalog = {
    devices: [
      {
        serial: 'MV-123',
        model: 'MV-CU013',
        transport: 'USB3',
        machine_name: '三号机',
        roi: beltState.roi,
        motion_band: beltState.motion_band,
        capture_fps: 160,
      },
      {
        serial: 'MV-456',
        model: 'MV-CA013',
        transport: 'GigE',
        machine_name: null,
        roi: null,
        motion_band: null,
        capture_fps: null,
      },
    ],
    directory: '/samples/belt_samples',
  }

  // 让页面平时使用的接口返回本次测试的数据。
  request = vi.fn(async (address: string, init: RequestInit) => {
    const path = new URL(address).pathname
    const body = init.body ? JSON.parse(String(init.body)) : {}
    if (path.startsWith(beltPrefix + '/')) return respondBelt(path, init, body)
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
      state.exposure_version = ++state.target_exposure_version
      return respond(state.exposure_version)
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

describe('调试频率相机', () => {
  it('显示绑定机台、三档分辨率、配置提示和切换标签', async () => {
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
    expect(wrapper.get('[role=tabpanel]').text()).toContain('尚未开始预览')
    expect(signal.aborted).toBe(true)

    // 回到频率相机后可以重新查找设备。
    await click('频率相机')
    expect(getButton('开始预览').exists()).toBe(true)
    await click('刷新设备')
    expect(
      request.mock.calls.filter(([url]) => url.endsWith('/camera-debug/devices')),
    ).toHaveLength(3)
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

  it('曝光草稿跨帧保留，回车、失焦和步进点击只提交最终档位一次', async () => {
    await showPreview()
    const field = wrapper.get<HTMLInputElement>('[aria-label="手动曝光步进"]')
    const requests = () =>
      request.mock.calls
        .filter(([url]) => url.endsWith('/exposure'))
        .map(([, init]) => JSON.parse(init.body).exposure)
    async function typeDraft(value: string) {
      field.element.value = value
      await field.trigger('input')
      await vi.advanceTimersByTimeAsync(81)
      expect(field.element.value).toBe(value)
    }
    for (const value of ['', '-', '-9']) await typeDraft(value)
    expect(requests()).toEqual([])
    await field.trigger('keydown.enter')
    await field.trigger('change')
    await field.trigger('blur')
    await flushPromises()
    expect(requests()).toEqual([-9])

    for (const [label, expected] of [
      ['提高曝光', -6],
      ['降低曝光', -8],
    ] as const) {
      await typeDraft('-7')
      const step = wrapper.get(`[aria-label="${label}"]`)
      const down = new Event('pointerdown', { bubbles: true, cancelable: true })
      step.element.dispatchEvent(down)
      expect(down.defaultPrevented).toBe(true)
      await step.trigger('click')
      await field.trigger('blur')
      await flushPromises()
      expect(field.element.value).toBe(String(expected))
    }
    await typeDraft('2147483648')
    await field.trigger('blur')
    expect(field.element.value).toBe('-8')
    expect(wrapper.text()).toContain('请输入有效的整数曝光步进')
    await typeDraft('-')
    await click('关闭预览')
    expect(field.element.value).toBe('-8')
    expect(requests()).toEqual([-9, -6, -8])
  })

  it('曝光回到原值也须等对应版本才能确认，弹窗等待期间拒绝提交', async () => {
    await showPreview()
    const normal = request.getMockImplementation()!
    request.mockImplementation((url, options) =>
      url.endsWith('/exposure')
        ? Promise.resolve(respond(++state.target_exposure_version))
        : normal(url, options),
    )
    const field = wrapper.get('[aria-label="手动曝光步进"]')
    for (const value of ['-9', '-6']) {
      await field.setValue(value)
      await flushPromises()
    }
    await vi.advanceTimersByTimeAsync(81)
    expect(getButton('写入三号机曝光').attributes('disabled')).toBeDefined()
    state.exposure_version = 2
    await vi.advanceTimersByTimeAsync(81)
    await click('写入三号机曝光')
    const dialog = document.body.querySelector('.exposure-confirm-dialog')!
    const confirm = Array.from(dialog.querySelectorAll('button')).find((btn) =>
      btn.textContent?.includes('确认写入'),
    )!
    state.target_exposure_version++
    await vi.advanceTimersByTimeAsync(81)
    expect(dialog.textContent).toContain('等待回读更新')
    expect(confirm.disabled).toBe(true)
    confirm.click()
    expect(request.mock.calls.some(([url]) => url.endsWith('/machine-exposure'))).toBe(false)
  })

  it.each([false, true])('曝光响应丢失后从新帧恢复，后台已接受设置为 %s', async (accepted) => {
    await showPreview()
    const field = wrapper.get<HTMLInputElement>('[aria-label="手动曝光步进"]')
    let releaseFrame!: (value: Response) => void
    request.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          releaseFrame = resolve
        }),
    )
    await vi.advanceTimersByTimeAsync(81)
    const oldFrame = new Response(new Blob(['jpeg']), {
      headers: { 'X-Camera-State': getFrameHeader() },
    })
    request.mockRejectedValueOnce(new TypeError('连接中断'))
    await field.setValue('-9')
    await flushPromises()
    releaseFrame(oldFrame)
    await flushPromises()
    expect(field.element.value).toBe('-9')
    expect(getButton('写入三号机曝光').attributes('disabled')).toBeDefined()
    if (accepted) {
      state.target_exposure_version = 1
      await vi.advanceTimersByTimeAsync(81)
      expect(field.element.value).toBe('-9')
      expect(getButton('写入三号机曝光').attributes('disabled')).toBeDefined()
      state.exposure_version = 1
      state.exposure = state.readback = -9
    }
    await vi.advanceTimersByTimeAsync(81)
    expect(field.element.value).toBe(accepted ? '-9' : '-6')
    expect(getButton('写入三号机曝光').attributes('disabled')).toBeUndefined()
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

  it('刷新后马上切到皮带标签时等待同一个旧频率会话关闭请求', async () => {
    const previous = crypto.randomUUID()
    const key = 'beltvision.camera-debug.owner'
    sessionStorage.setItem(key, previous)
    const closingPath = '/api/v1/camera-debug/sessions/' + previous
    const normal = request.getMockImplementation()!
    let completeClose!: () => void
    request.mockImplementation((url, options) =>
      url.endsWith(closingPath) && options.method === 'DELETE'
        ? new Promise<void>((resolve) => {
            completeClose = resolve
          }).then(() => normal(url, options))
        : normal(url, options),
    )

    wrapper = mount(CameraDebugView)
    await flushPromises()
    expect(completeClose).toBeTypeOf('function')
    await click('皮带相机')

    expect(request.mock.calls.filter(([url]) => url.endsWith(closingPath))).toHaveLength(1)
    expect(request.mock.calls.some(([url]) => url.endsWith(beltPrefix + '/devices'))).toBe(false)

    completeClose()
    await flushPromises()
    expect(sessionStorage.getItem(key)).toBeNull()
    expect(
      request.mock.calls.filter(([url]) => url.endsWith(beltPrefix + '/devices')),
    ).toHaveLength(1)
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
    expect(wrapper.get('.screen-empty').text()).toBe('尚未开始预览')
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
    await click('开始预览')
    await wrapper.get('[aria-label="手动曝光步进"]').setValue('-13')
    await flushPromises()
    expect(getButton('写入三号机曝光').attributes('disabled')).toBeDefined()
    state.readback = -11
    state.exposure_warning = '驱动未确认手动曝光 -13，回读 -11，当前画面仍可预览。'
    await vi.advanceTimersByTimeAsync(81)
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
    expect(JSON.parse(saveCall[1].body)).toEqual({ exposure: -13, exposure_version: 1 })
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

describe('调试皮带相机', () => {
  function beltRequests(endpoint: string) {
    return request.mock.calls.filter(([url]) => url.includes(beltPrefix) && url.endsWith(endpoint))
  }

  async function showBeltPreview() {
    wrapper = mount(CameraDebugView)
    await flushPromises()
    await click('皮带相机')
    await click('开始预览')
  }

  async function confirmBeltWrite() {
    const dialog = document.body.querySelector('.belt-confirm-dialog')!
    const confirm = Array.from(dialog.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === '确认写入',
    )!
    confirm.click()
    await flushPromises()
  }

  it('等待旧频率预览关闭，再发现并显示两种传输类型，同时提供复制和桌面目录入口', async () => {
    native.enabled = true
    await showPreview()
    let completeClose!: () => void
    const normal = request.getMockImplementation()!
    request.mockImplementation((url, options) => {
      if (url.includes('/camera-debug/sessions/') && options.method === 'DELETE')
        return new Promise<void>((resolve) => {
          completeClose = resolve
        }).then(() => normal(url, options))
      return normal(url, options)
    })

    await click('皮带相机')
    expect(completeClose).toBeTypeOf('function')
    expect(beltRequests('/devices')).toHaveLength(0)
    completeClose()
    await flushPromises()
    const devices = findSelect(wrapper, 'select[aria-label="皮带相机"]')
    expect(devices.findAllComponents(ElOption).map((item) => item.props('label'))).toEqual([
      'MV-CU013 · USB3 · 三号机',
      'MV-CA013 · GigE · 未绑定',
    ])
    await click('复制序列号')
    expect(clipboard).toHaveBeenCalledWith('MV-123')
    await click('打开保存目录')
    expect(native.invoke).toHaveBeenCalledWith('open_camera_debug_folder', { camera: 'belt' })
  })

  it.each(['starting', 'running', 'stopping', 'failed'] as const)(
    '监测 %s 占用时不枚举皮带相机，停止后才刷新',
    async (status) => {
      runtime.value = { status, cleanup_failed: status === 'failed' } as Snapshot
      wrapper = mount(CameraDebugView)
      await flushPromises()
      await click('皮带相机')
      expect(beltRequests('/devices')).toHaveLength(0)
      expect(getButton('刷新设备').attributes('disabled')).toBeDefined()
      expect(getButton('开始预览').attributes('disabled')).toBeDefined()
      expect(wrapper.text()).toContain('监测运行中，请先停止监测')
      runtime.value = { status: 'stopped', cleanup_failed: false } as Snapshot
      await flushPromises()
      expect(beltRequests('/devices')).toHaveLength(1)
      expect(getButton('开始预览').attributes('disabled')).toBeUndefined()
    },
  )

  it('全幅默认自由取流并回显区域，采图不传裁剪范围，连拍时锁定现场设置', async () => {
    await showBeltPreview()
    expect(
      JSON.parse(
        String(
          request.mock.calls.find(
            ([url, options]) => url.includes(beltPrefix + '/sessions/') && options.method === 'PUT',
          )![1].body,
        ),
      ),
    ).toEqual({ serial: 'MV-123' })
    expect(wrapper.text()).toContain('640×480')
    expect(wrapper.text()).toContain('87.2 FPS')
    expect(wrapper.text()).toContain('设备 88.3 FPS')
    expect(wrapper.text()).toContain('3 / 1')
    expect(wrapper.text()).toContain('126.4')
    expect(wrapper.text()).toContain('5–90 FPS')
    expect((wrapper.get('[aria-label="全幅目标帧率"]').element as HTMLInputElement).value).toBe('')
    expect((wrapper.get('[aria-label="ROI 目标帧率"]').element as HTMLInputElement).value).toBe(
      '160',
    )
    expect(wrapper.get('.frame-label').text()).toContain('[16, 12, 320, 96]')
    expect(wrapper.get('.motion-band').attributes('style')).toContain('width: 50%')
    expect(getButton('写入固定帧率').attributes('disabled')).toBeDefined()

    await wrapper.get('[aria-label="全幅目标帧率"]').setValue('40.5')
    await flushPromises()
    expect(wrapper.text()).toContain('回读 40.5 FPS')
    await click('恢复不限帧率')
    expect(JSON.parse(String(beltRequests('/fps').at(-1)![1].body))).toEqual({ target_fps: null })
    await click('单张截图')
    expect(beltRequests('/snapshot')[0][1].body).toBeUndefined()
    await click('复制保存目录')
    expect(clipboard).toHaveBeenCalledWith(beltCatalog.directory)

    await click('开始全幅连拍')
    expect(getButton('ROI 实测').attributes('disabled')).toBeDefined()
    expect(getButton('刷新设备').attributes('disabled')).toBeDefined()
    expect(getButton('写入 ROI 与位移条带').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[aria-label="曝光 μs"]').attributes('disabled')).toBeDefined()
    expect(JSON.parse(String(beltRequests('/burst').at(-1)![1].body))).toEqual({
      roi: [16, 12, 320, 96],
      motion_band: [20, 52],
    })
    await click('停止连拍')
    expect(beltRequests('/burst').at(-1)![1].method).toBe('DELETE')
    expect(getButton('ROI 实测').attributes('disabled')).toBeUndefined()
  })

  it('皮带预览断流后清除旧画面、关闭会话并禁用截图', async () => {
    await showBeltPreview()
    const normal = request.getMockImplementation()!
    request.mockImplementation((url, options) =>
      url.endsWith('/frame')
        ? Promise.resolve(
            new Response(JSON.stringify({ message: '相机连续 3 秒未输出有效帧' }), { status: 409 }),
          )
        : normal(url, options),
    )
    await vi.advanceTimersByTimeAsync(81)
    await flushPromises()
    expect(wrapper.text()).toContain('未输出有效帧')
    expect(wrapper.get('.screen-empty').text()).toBe('尚未开始预览')
    expect(getButton('单张截图').attributes('disabled')).toBeDefined()
    expect(beltRequests('').some(([, init]) => init.method === 'DELETE')).toBe(true)
  })

  it('逐字输入数字时连续更新预览帧，回车或失焦只提交一次', async () => {
    await showBeltPreview()

    async function typeNumber(label: string, ...drafts: string[]) {
      const field = wrapper.get<HTMLInputElement>(`input[aria-label="${label}"]`)
      for (const draft of drafts) {
        field.element.value = draft
        await field.trigger('input')
        const frameCount = beltRequests('/frame').length
        await vi.advanceTimersByTimeAsync(160)
        expect(beltRequests('/frame')).toHaveLength(frameCount + 2)
        expect(field.element.value).toBe(draft)
      }
      return field
    }

    const fps = await typeNumber('全幅目标帧率', '4', '40', '40.5')
    expect(beltRequests('/fps')).toHaveLength(0)
    await fps.trigger('change')
    await fps.trigger('blur')
    expect(beltRequests('/fps')).toHaveLength(1)
    expect(JSON.parse(String(beltRequests('/fps')[0][1].body))).toEqual({ target_fps: 40.5 })
    expect(wrapper.text()).toContain('回读 40.5 FPS')

    const exposure = await typeNumber('曝光 μs', '', '9', '95.5')
    expect(beltRequests('/optics')).toHaveLength(0)
    await exposure.trigger('keydown', { key: 'Enter' })
    await exposure.trigger('blur')
    expect(beltRequests('/optics')).toHaveLength(1)
    expect(JSON.parse(String(beltRequests('/optics')[0][1].body))).toEqual({ exposure_us: 95.5 })

    const offset = await typeNumber('ROI X', '', '5', '51')
    expect(wrapper.get('.frame-label').text()).toContain('[16, 12, 320, 96]')
    await offset.trigger('change')
    await offset.trigger('blur')
    expect(offset.element.value).toBe('48')
    expect(wrapper.get('.frame-label').text()).toContain('[48, 12, 320, 96]')

    const band = await typeNumber('位移条带下边', '', '5', '58')
    await band.trigger('blur')
    expect(band.element.value).toBe('58')

    const roiFps = await typeNumber('ROI 目标帧率', '', '1', '15', '155.25')
    await roiFps.trigger('change')
    expect(beltRequests('/fps')).toHaveLength(1)
    await typeNumber('全幅目标帧率', '59')
    await click('ROI 实测')
    expect(JSON.parse(String(beltRequests('/mode')[0][1].body))).toEqual({
      mode: 'roi',
      roi: [48, 12, 320, 96],
      motion_band: [20, 58],
      target_fps: 155.25,
    })
    expect(wrapper.get<HTMLInputElement>('[aria-label="ROI 实测帧率"]').element.value).toBe(
      '155.25',
    )
  })

  it('选框对齐硬件步进、映射绝对条带，实测帧率确认后可同步写入新 ROI', async () => {
    await showBeltPreview()
    const canvas = wrapper.get('[aria-label="皮带相机预览，拖动框选 ROI"]')
    vi.spyOn(canvas.element, 'getBoundingClientRect').mockReturnValue({
      left: 0,
      top: 0,
      width: 640,
      height: 480,
    } as DOMRect)
    await canvas.trigger('pointerdown', { button: 0, clientX: 19, clientY: 21 })
    await canvas.trigger('pointerup', { clientX: 334, clientY: 81 })
    expect(wrapper.get('.frame-label').text()).toContain('[16, 20, 320, 64]')
    const bottomEdge = wrapper.get('.motion-edge:not(.is-top)')
    await bottomEdge.trigger('pointerdown', { button: 0, clientY: 52 })
    await bottomEdge.trigger('pointerup', { clientY: 80 })
    await wrapper.get('[aria-label="位移条带上边"]').setValue('30')
    expect((wrapper.get('[aria-label="位移条带下边"]').element as HTMLInputElement).value).toBe(
      '80',
    )
    await wrapper.get('[aria-label="ROI 目标帧率"]').setValue('151.2')
    await click('ROI 实测')
    expect(JSON.parse(String(beltRequests('/mode')[0][1].body))).toEqual({
      mode: 'roi',
      roi: [16, 20, 320, 64],
      motion_band: [30, 80],
      target_fps: 151.2,
    })
    await vi.advanceTimersByTimeAsync(100)
    expect(wrapper.get('.frame-label').text()).toBe('320×64 · 硬件 ROI')
    expect(wrapper.get('.motion-band').attributes('style')).toContain('top: 15.625%')
    expect(wrapper.get('.motion-band').attributes('style')).toContain('width: 100%')
    expect(wrapper.get('[aria-label="位移条带上边"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('回读 151.2 FPS')

    await click('写入固定帧率')
    const dialog = document.body.querySelector('.belt-confirm-dialog')!
    expect(dialog.textContent).toContain('当前硬件 ROI 与机台配置不同')
    expect(dialog.textContent).toContain('[16, 12, 320, 96]')
    expect(dialog.textContent).toContain('[16, 20, 320, 64]')
    expect(dialog.textContent).toContain('[30, 80]')
    await confirmBeltWrite()
    expect(JSON.parse(String(beltRequests('/machine-fps')[0][1].body))).toEqual({
      roi: [16, 20, 320, 64],
      motion_band: [30, 80],
      sync_roi: true,
    })
    expect(wrapper.get('.frame-label').text()).toContain('硬件 ROI')
    expect(beltRequests('/mode')).toHaveLength(1)

    await click('全幅调区')
    await vi.advanceTimersByTimeAsync(100)
    expect(wrapper.get('.frame-label').text()).toContain('[16, 20, 320, 64]')
    expect((wrapper.get('[aria-label="位移条带上边"]').element as HTMLInputElement).value).toBe(
      '30',
    )
    expect((wrapper.get('[aria-label="全幅目标帧率"]').element as HTMLInputElement).value).toBe('')
    expect(getButton('写入固定帧率').attributes('disabled')).toBeDefined()
  })

  it('拒绝未确认帧率写入，模式切换停流时的暂时错误不会关闭预览', async () => {
    await showBeltPreview()
    const normal = request.getMockImplementation()!
    let finishMode!: () => void
    let changing = false
    request.mockImplementation((url, options) => {
      if (url.includes(beltPrefix) && url.endsWith('/mode')) {
        changing = true
        return new Promise<void>((resolve) => {
          finishMode = resolve
        }).then(async () => {
          changing = false
          await normal(url, options)
          beltState.readback_fps = 159.8
          return respond(beltState)
        })
      }
      if (changing && url.endsWith('/frame'))
        return Promise.resolve(
          new Response(JSON.stringify({ message: '等待相机首帧' }), { status: 409 }),
        )
      return normal(url, options)
    })
    await click('ROI 实测')
    await vi.advanceTimersByTimeAsync(100)
    expect(getButton('关闭预览').exists()).toBe(true)
    finishMode()
    await flushPromises()
    await vi.advanceTimersByTimeAsync(100)
    expect(wrapper.get('.frame-label').text()).toContain('硬件 ROI')
    expect(getButton('写入固定帧率').attributes('disabled')).toBeDefined()
    expect(
      request.mock.calls.filter(
        ([url, options]) => url.includes(beltPrefix + '/sessions') && options.method === 'DELETE',
      ),
    ).toHaveLength(0)
  })

  it('切换帧率后读回回退失败，从下一张预览帧撤销写入资格并显示警告', async () => {
    await showBeltPreview()
    await click('ROI 实测')
    await vi.advanceTimersByTimeAsync(80)
    expect(wrapper.text()).toContain('回读 160 FPS')
    expect(getButton('写入固定帧率').attributes('disabled')).toBeUndefined()

    const normal = request.getMockImplementation()!
    request.mockImplementation((url, options) => {
      if (url.includes(beltPrefix) && url.endsWith('/fps')) {
        beltState.readback_fps = null
        beltState.fps_range = null
        beltState.warnings = ['设备未确认原帧率，请重新设置。']
        return Promise.resolve(
          new Response(JSON.stringify({ message: '设置设备帧率失败' }), { status: 409 }),
        )
      }
      return normal(url, options)
    })
    const input = wrapper.get<HTMLInputElement>('input[aria-label="ROI 实测帧率"]')
    await input.setValue('175')
    await flushPromises()
    await vi.advanceTimersByTimeAsync(80)

    expect(wrapper.text()).toContain('设备未确认原帧率')
    expect(wrapper.text()).toContain('回读 —')
    expect(wrapper.text()).toContain('范围未读取')
    expect(input.element.value).toBe('160')
    expect(getButton('写入固定帧率').attributes('disabled')).toBeDefined()
    expect(getButton('关闭预览').exists()).toBe(true)
  })

  it('旧 ROI 超出范围时只告警，重新框选后比较原值并合并写入', async () => {
    beltCatalog.devices[0].roi = [600, 440, 320, 96]
    beltCatalog.devices[0].motion_band = [441, 475]
    beltState.roi = beltState.motion_band = null
    beltState.saved_roi_warning = '已保存的皮带 ROI 或位移条带不可用，请重新框选'
    beltState.warnings = ['Line1 设置失败。此项拒绝会阻止正式监测连接。']
    await showBeltPreview()
    expect(wrapper.get('.frame-label').text()).toBe('640×480 · 全幅')
    expect(wrapper.text()).toContain('已保存的皮带 ROI 或位移条带不可用')
    expect(wrapper.text()).toContain('此项拒绝会阻止正式监测连接')
    expect(getButton('ROI 实测').attributes('disabled')).toBeDefined()
    expect(beltRequests('/machine-roi')).toHaveLength(0)

    await wrapper.get('[aria-label="ROI 高"]').setValue('17')
    expect(wrapper.get('.frame-label').text()).toContain('[0, 0, 640, 32]')
    await click('写入 ROI 与位移条带')
    const dialog = document.body.querySelector('.belt-confirm-dialog')!
    expect(dialog.textContent).toContain('[600, 440, 320, 96]')
    expect(dialog.textContent).toContain('[441, 475]')
    expect(dialog.textContent).toContain('[0, 0, 640, 32]')
    await confirmBeltWrite()
    expect(JSON.parse(String(beltRequests('/machine-roi')[0][1].body))).toEqual({
      roi: [0, 0, 640, 32],
      motion_band: [0, 32],
    })
    expect(wrapper.text()).not.toContain('已保存的皮带 ROI 或位移条带不可用')
    expect(wrapper.text()).toContain('此项拒绝会阻止正式监测连接')
  })

  it('临时试调显示设备数值范围，恢复系统配置保持预览和选区', async () => {
    await showBeltPreview()
    expect(wrapper.text()).toContain('10–4000 μs')
    expect(wrapper.text()).toContain('0–12 dB')
    await wrapper.get('[aria-label="曝光 μs"]').setValue('120')
    await flushPromises()
    await wrapper.get('[aria-label="增益 dB"]').setValue('4.5')
    await flushPromises()
    await click('复制数值')
    expect(clipboard).toHaveBeenCalledWith('曝光 120 μs\n增益 4.5 dB\n频闪 开')
    await click('恢复系统配置')
    expect(beltRequests('/optics').map(([, options]) => JSON.parse(String(options.body)))).toEqual([
      { exposure_us: 120 },
      { gain_db: 4.5 },
      { restore: true },
    ])
    expect((wrapper.get('[aria-label="曝光 μs"]').element as HTMLInputElement).value).toBe('80')
    expect(wrapper.get('.frame-label').text()).toContain('[16, 12, 320, 96]')
  })

  it('刷新页面补交皮带预览关闭，离开页面时带认证释放连拍会话', async () => {
    const previous = crypto.randomUUID()
    sessionStorage.setItem('beltvision.camera-debug.belt-owner', previous)
    await showBeltPreview()
    const [release, catalogRequest] = request.mock.calls
    expect(release[0]).toContain(beltPrefix + '/sessions/' + previous)
    expect(release[1].method).toBe('DELETE')
    expect(catalogRequest[0]).toContain('/camera-debug/devices')
    await click('开始全幅连拍')
    window.dispatchEvent(new Event('pagehide'))
    await nextTick()
    const [url, options] = request.mock.calls.at(-1)!
    expect(url).toContain(beltPrefix + '/sessions/')
    expect(url).not.toContain(previous)
    expect(options).toMatchObject({
      method: 'DELETE',
      keepalive: true,
      headers: { Authorization: 'Bearer only-in-headers' },
    })
    expect(getButton('开始预览').exists()).toBe(true)
    expect(bitmap.close).toHaveBeenCalled()
  })
})

describe('取景区框选', () => {
  function mockPreviewBounds() {
    const canvas = wrapper.get<HTMLCanvasElement>('canvas')
    const stage = wrapper.get<HTMLElement>('.optical-stage')
    // 模拟缩小到 50% 且四周留白的 640×480 预览画布。
    vi.spyOn(canvas.element, 'getBoundingClientRect').mockReturnValue({
      left: 30,
      top: 40,
      width: 320,
      height: 240,
    } as DOMRect)
    const capture = vi.fn()
    stage.element.setPointerCapture = capture
    return { canvas, stage, capture }
  }

  it.each(['频率相机', '皮带相机'])('%s 能从留白框选全幅且同侧收尾时保留旧选区', async (tab) => {
    wrapper = mount(CameraDebugView)
    await flushPromises()
    const belt = tab === '皮带相机'
    if (belt) await click(tab)
    expect(wrapper.get('.optical-stage').classes()).not.toContain('is-selectable')
    await click('开始预览')
    const { canvas, stage, capture } = mockPreviewBounds()

    if (!belt) {
      // 原有直接从画布内开始的拖动仍通过冒泡处理。
      await canvas.trigger('pointerdown', { button: 0, pointerId: 1, clientX: 50, clientY: 55 })
      await canvas.trigger('pointerup', { pointerId: 1, clientX: 160, clientY: 110 })
    }
    const original = belt ? '[16, 12, 320, 96]' : '[40, 30, 220, 110]'
    expect(wrapper.get('.frame-label').text()).toContain(original)
    const bandStyle = belt ? wrapper.get('.motion-band').attributes('style') : undefined

    const padding = { button: 0, pointerId: 2, clientX: 10, clientY: 15 }
    // 始终在左侧留白划动时，原选区和条带都保留。
    await stage.trigger('pointerdown', padding)
    await stage.trigger('pointermove', { pointerId: 2, clientX: 12, clientY: 120 })
    expect(wrapper.get('.frame-label').text()).toContain(original)
    await stage.trigger('pointerup', { pointerId: 2, clientX: 12, clientY: 200 })
    expect(wrapper.get('.frame-label').text()).toContain(original)
    if (belt) expect(wrapper.get('.motion-band').attributes('style')).toBe(bandStyle)

    // 中途入画后回到同侧留白松开时，恢复原选区和条带。
    await stage.trigger('pointerdown', { ...padding, pointerId: 3 })
    await stage.trigger('pointermove', { pointerId: 3, clientX: 110, clientY: 55 })
    expect(wrapper.get('.frame-label').text()).toContain(
      belt ? '[0, 0, 160, 32]' : '[0, 0, 160, 30]',
    )
    if (belt) expect(wrapper.get('.motion-band').attributes('style')).not.toBe(bandStyle)
    await stage.trigger('pointerup', { pointerId: 3, clientX: 12, clientY: 200 })
    expect(wrapper.get('.frame-label').text()).toContain(original)
    if (belt) expect(wrapper.get('.motion-band').attributes('style')).toBe(bandStyle)

    // 从左上留白横跨画面到右下留白，坐标按画布边缘裁住。
    await stage.trigger('pointerdown', { ...padding, pointerId: 4 })
    await stage.trigger('pointerup', { pointerId: 4, clientX: 375, clientY: 310 })
    expect(wrapper.get('.frame-label').text()).toContain('[0, 0, 640, 480]')
    expect(stage.classes()).toContain('is-selectable')
    expect(capture).toHaveBeenCalledWith(2)
    expect(capture).toHaveBeenCalledWith(4)
  })

  it('分别拖动上下条带边缘只改条带，取景区不会同时框选', async () => {
    wrapper = mount(CameraDebugView)
    await flushPromises()
    await click('皮带相机')
    await click('开始预览')
    const { capture } = mockPreviewBounds()
    const edgeDrags = [
      { selector: '.motion-edge.is-top', startY: 50, endY: 45, value: '12', label: '位移条带上边' },
      {
        selector: '.motion-edge:not(.is-top)',
        startY: 66,
        endY: 83,
        value: '86',
        label: '位移条带下边',
      },
    ]
    for (const [index, { selector, startY, endY, value, label }] of edgeDrags.entries()) {
      const edge = wrapper.get<HTMLElement>(selector)
      edge.element.setPointerCapture = vi.fn()
      const pointerId = index + 1
      await edge.trigger('pointerdown', { button: 0, pointerId, clientX: 70, clientY: startY })
      // 水平、竖直都跨过 4 像素。事件若漏到取景区就会误画单独的 ROI。
      await edge.trigger('pointermove', { pointerId, clientX: 165, clientY: endY })
      await edge.trigger('pointerup', { pointerId, clientX: 165, clientY: endY })
      expect(edge.element.setPointerCapture).toHaveBeenCalledWith(pointerId)
      expect(wrapper.get(`input[aria-label="${label}"]`).element).toHaveProperty('value', value)
      expect(wrapper.get('.frame-label').text()).toContain('[16, 12, 320, 96]')
    }
    expect(capture).not.toHaveBeenCalled()
  })

  it('皮带连拍与硬件 ROI 模式不启用取景区或条带拖动', async () => {
    wrapper = mount(CameraDebugView)
    await flushPromises()
    await click('皮带相机')
    await click('开始预览')
    const { stage, capture } = mockPreviewBounds()
    const start = { button: 0, pointerId: 1, clientX: 10, clientY: 15 }
    const end = { pointerId: 1, clientX: 375, clientY: 310 }

    await click('开始全幅连拍')
    expect(stage.classes()).not.toContain('is-selectable')
    expect(wrapper.find('.motion-edge.is-editable').exists()).toBe(false)
    await stage.trigger('pointerdown', start)
    await stage.trigger('pointerup', end)
    expect(wrapper.get('.frame-label').text()).toContain('[16, 12, 320, 96]')
    await click('停止连拍')
    expect(stage.classes()).toContain('is-selectable')

    await click('ROI 实测')
    await vi.advanceTimersByTimeAsync(80)
    expect(wrapper.get('.frame-label').text()).toBe('320×96 · 硬件 ROI')
    expect(stage.classes()).not.toContain('is-selectable')
    expect(wrapper.find('.motion-edge.is-editable').exists()).toBe(false)
    await stage.trigger('pointerdown', start)
    await stage.trigger('pointerup', end)
    expect(wrapper.get('[aria-label="ROI 宽"]').element).toHaveProperty('value', '320')
    expect(capture).not.toHaveBeenCalled()
  })
})
