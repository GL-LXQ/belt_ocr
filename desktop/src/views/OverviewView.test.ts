import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import { ElDialog } from 'element-plus'
import OverviewView from './OverviewView.vue'
import { applySnapshot, connection, runtime, runtimeError } from '../composables/useRuntime'
import * as engine from '../lib/overviewTwinEngine'
import { tourDurationMs, type OverviewPeriod, type OverviewSummary } from '../lib/overview'
import { overviewFixture, overviewSnapshot, runtimeCycle, runtimeMachine } from '../testOverview'

let wrapper: VueWrapper | undefined
function response(data: OverviewSummary) {
  return new Response(JSON.stringify({ success: true, data, message: '' }))
}
function setupApi(getSummary: (period: OverviewPeriod) => OverviewSummary = overviewFixture) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = new URL(String(input), 'http://localhost')
    expect(url.pathname).toBe('/api/v1/overview')
    return response(getSummary(url.searchParams.get('period') as OverviewPeriod))
  })
}
function stubEngine() {
  const handle: engine.OverviewTwinEngine = {
    syncSlots: vi.fn(),
    showCommit: vi.fn(),
    sweepOcr: vi.fn(),
    setCapacity: vi.fn(),
    setQuality: vi.fn(),
    setFrameLimit: vi.fn(),
    setCameraPreset: vi.fn(),
    setAgvPaused: vi.fn(),
    setLabels: vi.fn(),
    setSelectedMachine: vi.fn(),
    setTouring: vi.fn(),
    pause: vi.fn(),
    resume: vi.fn(),
    resize: vi.fn(),
    dispose: vi.fn(),
  }
  const create = vi.spyOn(engine, 'createOverviewTwinEngine').mockReturnValue(handle)
  return { handle, create }
}

beforeEach(() => {
  connection.value = 'connected'
  runtimeError.value = ''
  applySnapshot(overviewSnapshot(), true)
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
  runtimeError.value = ''
  connection.value = 'closed'
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('真实数据总览', () => {
  it('三联屏和降级工位呈现同一份产量、真实频率和状态，单机聚焦复用已有数据', async () => {
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    const metric = (key: string) => wrapper!.get('[data-metric="' + key + '"] .metric-value').text()
    expect([metric('cycles'), metric('previous'), metric('recent'), metric('pace')]).toEqual([
      '12',
      '6',
      '12',
      '1.2',
    ])
    expect(wrapper.get('.delta-pill').text()).toBe('较上期 +100.0%')
    expect(wrapper.get('.is-center .chart-meta').text()).toContain('02:00 · 12')
    expect(wrapper.get('.record-ticker').text()).toContain('43.25 Hz')
    expect(wrapper.get('.record-ticker').text()).toContain('丙线')
    expect(wrapper.get('[data-fallback-slot="3"]').text()).toContain('1234567A')
    expect(wrapper.get('.series-legend').text()).toContain('丙线')
    expect(wrapper.get('[data-machine-bar="2"]').attributes('data-slot-state')).toBe('disconnected')
    expect(wrapper.get('[data-machine-bar="3"]').attributes('data-slot-state')).toBe('disabled')
    expect(wrapper.get('[data-machine-bar="3"] .m-bar-count').text()).toBe('6 条')
    expect(wrapper.text()).not.toMatch(/张力|良率|日计划|置信度|PASS|微偏|模拟测完|1,350|不合格/)

    await wrapper.get('[data-machine-bar="3"]').trigger('click')
    expect(wrapper.get('[data-frequency-id="3"] .frequency').text()).toBe('43.25 Hz')
    expect(wrapper.get('.diagnostic .vitals span').text()).toBe('43.25 Hz')
    await wrapper.get('[data-machine-bar="1"]').trigger('click')
    expect(wrapper.get('.distribution').text()).toContain('占全线 16.7%')
    expect([metric('cycles'), metric('previous')]).toEqual(['2', '0'])
    expect(wrapper.get('.delta-pill').text()).toBe('暂无环比')
    expect(wrapper.get('.series-legend').text()).toContain('完整上期')
    expect(wrapper.get('.record-ticker').text()).toContain('丙线')
    expect(fetch).toHaveBeenCalledTimes(1)
    await wrapper.get('[data-period="week"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-metric="recent"]').text()).toContain('日均检测')
    expect(metric('recent')).toBe('0.3')
  })

  it('十字准星能读取三机同桶数、单机占比和较长上月的尾部', async () => {
    setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    const rect = { left: 0, top: 0, width: 342, height: 150 } as DOMRect
    const trends = wrapper.findAll('.chart-well canvas')
    trends.forEach((canvas) =>
      vi.spyOn(canvas.element, 'getBoundingClientRect').mockReturnValue(rect),
    )
    await trends[0].trigger('pointermove', { clientX: 63, clientY: 30 })
    expect(wrapper.findAll('.is-center .tt-row').map((row) => row.text())).toEqual([
      '全产线12 条',
      '甲线2 条',
      '乙线4 条',
      '丙线6 条',
    ])
    await trends[1].trigger('pointermove', { clientX: 63, clientY: 30 })
    expect(wrapper.findAll('.is-right .tt-row').map((row) => row.text())).toEqual([
      '甲线2 条',
      '乙线4 条',
      '丙线6 条',
    ])
    await wrapper.get('[data-focus="3"]').trigger('click')
    await trends[0].trigger('pointermove', { clientX: 63, clientY: 30 })
    expect(wrapper.get('.is-center .chart-tip').text()).toContain('占全线50.0%')
    await wrapper.get('[data-period="month"]').trigger('click')
    await flushPromises()
    const canvas = wrapper.get('.is-right canvas')
    vi.spyOn(canvas.element, 'getBoundingClientRect').mockReturnValue(rect)
    await canvas.trigger('pointermove', { clientX: 328, clientY: 40 })
    expect(wrapper.get('.is-right .chart-tip').text()).toContain('31日')
    expect(wrapper.findAll('.is-right .tt-row strong').map((row) => row.text())).toEqual([
      '—',
      '4 条',
    ])
  })

  it.each([
    { large: false, lineCount: 12000, charWidth: 6 },
    { large: true, lineCount: 1200, charWidth: 7.2 },
  ])('两图按各自刻度宽度绘制和拾取首桶 %j', async ({ large, lineCount, charWidth }) => {
    const data = overviewFixture()
    data.line.current_counts[0] = lineCount
    data.slots.forEach((slot) => {
      slot.current_counts[0] = lineCount / 3
    })
    setupApi(() => data)
    const fillText = vi.fn()
    const context = new Proxy(
      {
        font: '',
        fillText,
        measureText(label: string) {
          return { width: label.length * (this.font.startsWith('12px') ? 7.2 : 6) }
        },
        createLinearGradient: () => ({ addColorStop: vi.fn() }),
      },
      { get: (target, prop, receiver) => Reflect.get(target, prop, receiver) ?? vi.fn() },
    )
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(
      context as unknown as CanvasRenderingContext2D,
    )
    vi.spyOn(HTMLCanvasElement.prototype, 'getBoundingClientRect').mockReturnValue({
      width: 342,
      height: 150,
      left: 0,
      top: 0,
    } as DOMRect)
    wrapper = mount(OverviewView)
    await flushPromises()
    if (large) await wrapper.get('[data-control="warroom"]').trigger('click')
    const left = Math.ceil(String(lineCount).length * charWidth) + 8
    await vi.waitFor(() => {
      expect(fillText).toHaveBeenCalledWith(String(lineCount), left - 6, expect.any(Number))
    })
    const charts = wrapper.findAll('.chart-well canvas')
    await charts[0].trigger('pointermove', { clientX: left - 1, clientY: 10 })
    expect(wrapper.find('.is-center .chart-tip').exists()).toBe(false)
    await charts[1].trigger('pointermove', { clientX: left - 1, clientY: 10 })
    expect(wrapper.get('.is-right .tt-row').text()).toContain(String(lineCount / 3))
    await charts[0].trigger('pointermove', { clientX: left, clientY: 10 })
    expect(wrapper.get('.is-center .tt-row').text()).toContain(String(lineCount))
  })

  it('空库保持三个未配置工位，显示弱化头顶身份牌且不可点击聚焦', async () => {
    const { create, handle } = stubEngine()
    setupApi((period) => overviewFixture(period, true))
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(wrapper.findAll('[data-slot-state="unconfigured"][data-machine-bar]')).toHaveLength(3)
    expect(wrapper.find('[data-frequency-id], [data-side-id], [data-holo-id]').exists()).toBe(false)
    expect(wrapper.findAll('[data-badge-id] .station-badge.is-unconfigured')).toHaveLength(3)
    expect(wrapper.get('[data-badge-id="2"]').text()).toBe('02未配置')
    expect(wrapper.get('[data-badge-id="2"] button').attributes('disabled')).toBeDefined()
    expect(wrapper.get('[data-focus="2"]').attributes('disabled')).toBeDefined()
    const point = { x: 240, y: 120, visible: true, scale: 1 }
    create.mock.calls[0][2].onFrameOverlay(
      Array(3).fill({ frequency: point, quantity: point, badge: point, holo: point }),
    )
    expect(wrapper.get('[data-badge-id="2"]').attributes('style')).toContain('visibility: visible')
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="pace"]').text()).toContain('0/分')
    expect(wrapper.get('.record-ticker').text()).toContain('暂无入库记录')
    await wrapper.get('[data-focus="2"]').trigger('click')
    create.mock.calls[0][2].onSelectMachine(2)
    window.dispatchEvent(new KeyboardEvent('keydown', { key: '2' }))
    await nextTick()
    expect(wrapper.get('[data-focus="2"]').attributes('aria-pressed')).toBe('false')
    expect(wrapper.find('.diagnostic').exists()).toBe(false)
    expect(handle.setSelectedMachine).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('NaN')
  })

  it('快速切期取消旧请求，迟到响应不能覆盖当前月', async () => {
    let finishWeek!: (value: Response) => void
    let signal: AbortSignal | null | undefined
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, options) => {
      const period = new URL(String(input), 'http://localhost').searchParams.get(
        'period',
      ) as OverviewPeriod
      if (period === 'week') {
        signal = options?.signal
        return new Promise<Response>((resolve) => {
          finishWeek = resolve
        })
      }
      return response(overviewFixture(period))
    })
    wrapper = mount(OverviewView)
    await flushPromises()
    await wrapper.get('[data-period="week"]').trigger('click')
    await wrapper.get('[data-period="month"]').trigger('click')
    await flushPromises()
    expect(signal?.aborted).toBe(true)
    finishWeek(response(overviewFixture('week')))
    await flushPromises()
    expect(wrapper.get('.is-center .chart-foot').text()).toContain('本月')
    expect(wrapper.get('.is-center .panel-title').text()).toBe('分日检测趋势')
  })

  it('SSE 入库逐周期闪光且同一快照合并刷新，初始历史、重放和其他机台不触发', async () => {
    const { handle } = stubEngine()
    const old = runtimeCycle('historical', 'COMMITTED')
    applySnapshot(overviewSnapshot([old]), false, 'sse')
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(handle.showCommit).not.toHaveBeenCalled()
    const cycles = [old, runtimeCycle('active', 'RUNNING')]
    applySnapshot(
      overviewSnapshot(cycles, [runtimeMachine('5', { active_cycle_id: 'active' })]),
      false,
      'sse',
    )
    await nextTick()
    expect(wrapper.get('[data-station="1"] .stage-label').text()).toBe('采图')
    expect(fetch).toHaveBeenCalledTimes(1)
    const batch = [
      old,
      runtimeCycle('active', 'COMMITTED'),
      runtimeCycle('next', 'COMMITTED'),
      runtimeCycle('other', 'COMMITTED', '99'),
    ]
    applySnapshot(overviewSnapshot(batch), false, 'sse')
    await flushPromises()
    applySnapshot(overviewSnapshot([...batch]), false, 'sse')
    await flushPromises()
    expect(vi.mocked(handle.showCommit).mock.calls).toEqual([[1], [1]])
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(wrapper.get('[data-station="1"] .stage-label').text()).toBe('已入库')
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('12')
  })

  it('重扫写回和结束刷新今日待复核且不触发抛带', async () => {
    const { handle } = stubEngine()
    const data = overviewFixture()
    data.today_pending_review_count = 3
    const fetch = setupApi(() => data)
    wrapper = mount(OverviewView)
    await flushPromises()
    const rescan = {
      status: 'running' as const,
      total: 2,
      processed: 1,
      updated: 1,
      unchanged: 0,
      skipped: 0,
      failed: 0,
      message: '',
    }
    data.today_pending_review_count = 2
    applySnapshot({ ...overviewSnapshot(), rescan, rescan_records_revision: 1 }, false, 'sse')
    await flushPromises()
    expect(wrapper.get('[data-testid="overview-pending-review"]').text()).toContain('2 条')
    applySnapshot(
      { ...overviewSnapshot(), rescan: { ...rescan, status: 'idle' }, rescan_records_revision: 1 },
      false,
      'sse',
    )
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(3)
    expect(handle.showCommit).not.toHaveBeenCalled()
    expect(handle.sweepOcr).not.toHaveBeenCalled()
  })

  it('工位表由 SSE 配置变化触发重读，单纯相机断线只更新状态', async () => {
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    applySnapshot(overviewSnapshot([], [runtimeMachine('5', { status: 'offline' })]), false, 'sse')
    await nextTick()
    expect(wrapper.get('[data-focus="1"]').attributes('data-slot-state')).toBe('disconnected')
    expect(fetch).toHaveBeenCalledTimes(1)
    applySnapshot(
      overviewSnapshot([], [runtimeMachine('5', { machine_name: '设备改名' })]),
      false,
      'sse',
    )
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('激活时校准，KeepAlive 切离和文档隐藏暂停，再次可见只拉一次', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const { handle } = stubEngine()
    const fetch = setupApi()
    const visible = ref(true)
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
    const host = defineComponent({
      setup: () => () =>
        h(KeepAlive, null, { default: () => (visible.value ? h(OverviewView) : null) }),
    })
    wrapper = mount(host)
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(45000)
    expect(fetch).toHaveBeenCalledTimes(2)
    hidden.mockReturnValue(true)
    document.dispatchEvent(new Event('visibilitychange'))
    expect(handle.pause).toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(90000)
    expect(fetch).toHaveBeenCalledTimes(2)
    visible.value = false
    await flushPromises()
    hidden.mockReturnValue(false)
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(45000)
    expect(fetch).toHaveBeenCalledTimes(2)
    visible.value = true
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(3)
    expect(handle.resume).toHaveBeenCalledTimes(2)
  })

  it('快捷键、巡屏、大屏和 3D 拾取仍可切换同一个聚焦范围', async () => {
    const { create, handle } = stubEngine()
    setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    const key = async (key: string) => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key }))
      await nextTick()
    }
    for (const index of [1, 2, 3]) {
      await key(String(index))
      expect(wrapper.get('[data-focus="' + index + '"]').attributes('aria-pressed')).toBe('true')
    }
    await key('0')
    await key(' ')
    expect(wrapper.get('[data-control="tour"]').attributes('aria-pressed')).toBe('true')
    expect(handle.setTouring).toHaveBeenLastCalledWith(true)
    await key('f')
    expect(wrapper.get('.overview-stage').classes()).toContain('is-war-room')
    expect(wrapper.get('.overview-deck').classes()).toContain('is-war-room')
    create.mock.calls[0][2].onSelectMachine(2)
    await nextTick()
    expect(handle.setTouring).toHaveBeenLastCalledWith(false)
    expect(wrapper.get('.diagnostic h2').text()).toBe('乙线')
    await key('Escape')
    await key('Escape')
    expect(wrapper.get('[data-control="warroom"]').attributes('aria-pressed')).toBe('false')
    await wrapper.get('[data-station="3"] .quantity').trigger('click')
    expect(wrapper.get('.diagnostic h2').text()).toBe('丙线')
  })

  it('停止确认框独占快捷键，控制面板的表单仅放行 Esc', async () => {
    stubEngine()
    setupApi()
    const dialogOpen = ref(false)
    wrapper = mount(
      defineComponent({
        setup: () => () => [
          h(OverviewView),
          h(ElDialog, {
            title: '停止现场监测？',
            appendToBody: true,
            modelValue: dialogOpen.value,
            'onUpdate:modelValue': (open: boolean) => {
              dialogOpen.value = open
            },
          }),
        ],
      }),
      { attachTo: document.body },
    )
    await flushPromises()
    const settings = wrapper.get('[data-control="settings"]')
    await settings.trigger('click')
    dialogOpen.value = true
    await flushPromises()
    const dialog = document.querySelector<HTMLElement>('[role="dialog"][aria-modal="true"]')!
    // jsdom 无布局，用非空矩形模拟真实的可见弹窗。
    const rectangles = vi
      .spyOn(dialog, 'getClientRects')
      .mockReturnValue([{}] as unknown as DOMRectList)
    for (const key of [' ', 'f', '2', '0', 'Escape']) {
      dialog.dispatchEvent(new KeyboardEvent('keydown', { key, code: key, bubbles: true }))
    }
    await flushPromises()
    expect(wrapper.find('.diagnostic').exists()).toBe(false)
    expect(wrapper.get('[data-control="tour"]').attributes('aria-pressed')).toBe('false')
    expect(wrapper.get('[data-control="warroom"]').attributes('aria-pressed')).toBe('false')
    expect(settings.attributes('aria-expanded')).toBe('true')

    dialogOpen.value = false
    rectangles.mockReturnValue([] as unknown as DOMRectList)
    await flushPromises()
    for (const control of ['input', 'select']) {
      await wrapper.get('.settings ' + control).trigger('keydown', { key: '2' })
      expect(wrapper.find('.diagnostic').exists()).toBe(false)
      await wrapper.get('.settings ' + control).trigger('keydown', { key: 'Escape' })
      expect(settings.attributes('aria-expanded')).toBe('false')
      await settings.trigger('click')
    }
  })

  it('跨午夜校准重置今日时段，同时保留跨日的近一小时入库量', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    let data = overviewFixture()
    setupApi(() => data)
    wrapper = mount(OverviewView)
    await flushPromises()
    data = overviewFixture()
    data.as_of = '2026-02-02T00:01:00+08:00'
    data.current_buckets = data.current_buckets.map((key) => key.replace('02-01', '02-02'))
    data.current_index = 0
    for (const counts of [data.line, ...data.slots]) {
      counts.current_counts = [0, ...Array(23).fill(null)]
      counts.total = 0
      counts.recent_ten = 0
      counts.change_percent = counts.previous_total ? -100 : null
    }
    await vi.advanceTimersByTimeAsync(45000)
    await flushPromises()
    expect(wrapper.get('.hud-date').text()).toBe('2026年2月2日')
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('0')
    expect(wrapper.get('[data-metric="recent"] .metric-value').text()).toBe('12')
    expect(wrapper.get('.is-center canvas').attributes('data-current-bucket')).toBe('00:00')
  })

  it('首次查询失败后由新提交恢复，工位映射就绪时仅触发一次完成效果', async () => {
    const { handle } = stubEngine()
    const machines = [
      runtimeMachine('17', { failure_reason: '相机故障' }),
      runtimeMachine('100'),
      runtimeMachine('5', { active_cycle_id: 'active' }),
      runtimeMachine('2', { enabled: false }),
    ]
    const active = {
      ...runtimeCycle('active', 'RUNNING'),
      stages: { image_capture: 'running', character_recognition: 'success' },
      final_frequency_hz: 123.45,
      recognized_lines: ['1234567A'],
    }
    applySnapshot(overviewSnapshot([active], machines), true)
    const fetch = setupApi()
    fetch.mockRejectedValueOnce(new Error('连接中断'))
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('连接中断')
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('—')
    expect(wrapper.findAll('[data-machine-bar] .machine-name').map((el) => el.text())).toEqual([
      '2',
      '5',
      '17',
    ])
    expect(wrapper.get('[data-station="1"]').attributes('data-slot-state')).toBe('disabled')
    expect(wrapper.find('[data-station="3"] [data-testid="machine-fault-link"]').exists()).toBe(
      true,
    )
    expect(wrapper.get('[data-frequency-id="2"] .frequency').text()).toBe('123.45 Hz')
    expect(wrapper.get('[data-station="2"] [data-ocr-slot="8"]').text()).toBe('1234567A')
    expect(vi.mocked(handle.syncSlots).mock.lastCall?.[0][1].scanning).toBe(true)
    await wrapper.get('[data-focus="2"]').trigger('click')
    expect(wrapper.get('.diagnostic .stats').text()).toContain('—')
    expect(wrapper.get('[data-side-id="2"] .share-fill').attributes('style')).toContain('width: 0%')
    applySnapshot(
      overviewSnapshot([active, runtimeCycle('recovered', 'COMMITTED')], machines),
      false,
      'sse',
    )
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(handle.showCommit).toHaveBeenCalledTimes(1)
    expect(handle.showCommit).toHaveBeenCalledWith(1)
    expect(wrapper.get('[data-machine-bar="1"] .machine-name').text()).toBe('甲线')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('WebGL 不可用时巡屏也能切到已配置工位', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    await wrapper.get('[data-control="tour"]').trigger('click')
    expect(wrapper.get('.diagnostic h2').text()).toBe('甲线')
    await vi.advanceTimersByTimeAsync(tourDurationMs)
    expect(wrapper.get('.diagnostic h2').text()).toBe('乙线')
    await wrapper.get('[data-control="tour"]').trigger('click')
    await vi.advanceTimersByTimeAsync(tourDurationMs)
    expect(wrapper.get('.diagnostic h2').text()).toBe('乙线')
  })

  it('底座黑晶屏分区展示 4 类 OCR 文字与刷新时序，支持压暗留旧字、即时出字、失败清空与人工改字同步', async () => {
    stubEngine()
    let data = overviewFixture('today')
    data.slots[0]!.latest_record = {
      machine_id: 5,
      machine_name: '甲线',
      cycle_id: 'c-prev',
      finish_time: '2026-02-01T02:20:00+08:00',
      final_frequency_hz: 118.4,
      recognized_lines: ['OLD-LONG-MODEL', '1111111A', '1111112A', '1111113A', '321', '45'],
      reviewed_lines: null,
      reviewed_items: null,
      needs_review: false,
      reviewed_at: null,
    }
    data.slots[1]!.machine_id = null
    data.slots[1]!.machine_name = null
    data.slots[1]!.enabled = false
    data.slots[1]!.latest_record = null
    setupApi(() => data)

    wrapper = mount(OverviewView)
    await flushPromises()

    // 1. 待机展示 4 类紧凑 2 行，多条 8 位带 +N，未配置工位不渲染文字区。
    const badge1 = () => wrapper!.get('[data-station="1"]')
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('OLD-LONG-MODEL')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('1111111A')
    expect(badge1().get('[data-ocr-slot="8-extra"]').text()).toBe('+2')
    expect(badge1().get('[data-ocr-slot="3"]').text()).toBe('321')
    expect(badge1().get('[data-ocr-slot="2"]').text()).toBe('45')
    expect(
      wrapper.get('[data-station="2"]').find('[data-testid="machine-ocr-lines"]').exists(),
    ).toBe(false)

    // 2. 新周期采图/OCR 进行中，压暗保留上一轮文字不闪白。
    const runningCycle = {
      ...runtimeCycle('c-live', 'RUNNING', '5'),
      stages: {
        cycle_start: 'success',
        image_capture: 'running',
        frequency_collection: 'running',
        character_recognition: 'running',
      },
    }
    applySnapshot(
      overviewSnapshot([runningCycle], [runtimeMachine('5', { active_cycle_id: 'c-live' })]),
      false,
      'sse',
    )
    await nextTick()
    expect(badge1().get('[data-testid="machine-ocr-lines"]').classes()).toContain('is-dimmed')
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('OLD-LONG-MODEL')

    // 3. OCR 完成瞬间立刻刷出新字并取消压暗，不等 CLOSE 与落库（仅 1 条 8 位不带 +N，缺 3 位显 —）。
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runningCycle,
            stages: {
              ...runningCycle.stages,
              image_capture: 'success',
              character_recognition: 'success',
            },
            recognized_lines: ['NEW-BELT-MODEL', '2222222B', '88'],
          },
        ],
        [runtimeMachine('5', { active_cycle_id: 'c-live' })],
      ),
      false,
      'sse',
    )
    await nextTick()
    expect(badge1().get('[data-testid="machine-ocr-lines"]').classes()).not.toContain('is-dimmed')
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('NEW-BELT-MODEL')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('2222222B')
    expect(badge1().find('[data-ocr-slot="8-extra"]').exists()).toBe(false)
    expect(badge1().get('[data-ocr-slot="3"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="2"]').text()).toBe('88')

    // 4. 本轮失败或 0 字结果时清空为 —，不残留旧文字。
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-empty-ocr', 'RUNNING', '5'),
            stages: {
              cycle_start: 'success',
              image_capture: 'success',
              character_recognition: 'success',
              frequency_collection: 'running',
            },
            recognized_lines: [],
          },
        ],
        [runtimeMachine('5', { active_cycle_id: 'c-empty-ocr' })],
      ),
      false,
      'sse',
    )
    await nextTick()
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('—')

    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-fail', 'FAILED', '5'),
            stages: { cycle_start: 'success', image_capture: 'failed' },
            recognized_lines: [],
          },
        ],
        [runtimeMachine('5')],
      ),
      false,
      'sse',
    )
    await nextTick()
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="3"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="2"]').text()).toBe('—')

    // 5. 落库且在历史页人工改字或主动清空后回到总览，同步显示修订后文字。
    data = overviewFixture('today')
    data.slots[0]!.latest_record = {
      machine_id: 5,
      machine_name: '甲线',
      cycle_id: 'c-live',
      finish_time: '2026-02-01T02:25:00+08:00',
      final_frequency_hz: 121.6,
      recognized_lines: ['RAW-TEXT'],
      reviewed_lines: ['MANUAL-REVISED', '9999999Z', '777', '12'],
      reviewed_items: [
        { category: 'long', text: 'MANUAL-REVISED' },
        { category: '8', text: '9999999Z' },
        { category: '3', text: '777' },
        { category: '2', text: '12' },
      ],
      needs_review: true,
      reviewed_at: '2026-02-01T02:26:00+08:00',
    }
    applySnapshot(
      overviewSnapshot(
        [{ ...runtimeCycle('c-live', 'COMMITTED', '5'), recognized_lines: ['RAW-TEXT'] }],
        [runtimeMachine('5')],
      ),
      false,
      'sse',
    )
    await flushPromises()
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('MANUAL-REVISED')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('9999999Z')
    expect(badge1().get('[data-ocr-slot="3"]').text()).toBe('777')
    expect(badge1().get('[data-ocr-slot="2"]').text()).toBe('12')

    // 人工主动清空文字时全部显示 —，不回退原始 OCR 字。
    data = overviewFixture('today')
    data.slots[0]!.latest_record = {
      machine_id: 5,
      machine_name: '甲线',
      cycle_id: 'c-cleared',
      finish_time: '2026-02-01T02:27:00+08:00',
      final_frequency_hz: 121.6,
      recognized_lines: ['RAW-LONG-TEXT', '1234567A'],
      reviewed_lines: [],
      reviewed_items: [],
      needs_review: false,
      reviewed_at: null,
    }
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-cleared', 'COMMITTED', '5'),
            recognized_lines: ['RAW-LONG-TEXT', '1234567A'],
          },
        ],
        [runtimeMachine('5')],
      ),
      false,
      'sse',
    )
    await flushPromises()
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('—')
  })

  it('频率严格跟 frequency_collection 走：短尾窗保持测频中、结算即出数、缺频显缺频不漏英文、人工补录同步', async () => {
    stubEngine()
    let data = overviewFixture('today')
    setupApi(() => data)
    wrapper = mount(OverviewView)
    await flushPromises()

    const hzEl = () => wrapper!.get('[data-frequency-id="1"] .frequency')

    // 1. 收到 CLOSE 进入短尾窗（onsite_phase_closed=true, active_cycle_id=null），frequency_collection 仍在运行。
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-tail', 'RUNNING', '5'),
            onsite_phase_closed: true,
            stages: {
              cycle_start: 'success',
              image_capture: 'success',
              character_recognition: 'success',
              frequency_collection: 'running',
            },
            final_frequency_hz: null,
          },
        ],
        [runtimeMachine('5', { active_cycle_id: null })],
      ),
      false,
      'sse',
    )
    await nextTick()
    expect(hzEl().text()).toBe('测频中')
    expect(hzEl().attributes('data-freq-status')).toBe('measuring')

    // 2. 频率结算拿到有效值（即使 OCR 仍在跑且未入库），立即更新真实 Hz。
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-tail', 'RUNNING', '5'),
            onsite_phase_closed: true,
            stages: {
              cycle_start: 'success',
              image_capture: 'success',
              character_recognition: 'running',
              frequency_collection: 'success',
            },
            final_frequency_hz: 138.6,
          },
        ],
        [runtimeMachine('5', { active_cycle_id: null })],
      ),
      false,
      'sse',
    )
    await nextTick()
    expect(hzEl().text()).toBe('138.6 Hz')
    expect(hzEl().attributes('data-freq-status')).toBe('value')

    // 3. 结算缺频时显示琥珀态「缺频」，页面任何位置都不暴露 FREQUENCY_NO_VALID_MEASUREMENT。
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-miss', 'COMMITTED', '5'),
            stages: {
              cycle_start: 'success',
              image_capture: 'success',
              character_recognition: 'success',
              frequency_collection: 'failed',
              evidence_storage: 'success',
            },
            final_frequency_hz: null,
            errors: ['FREQUENCY_NO_VALID_MEASUREMENT'],
          },
        ],
        [runtimeMachine('5')],
      ),
      false,
      'sse',
    )
    await flushPromises()
    expect(hzEl().text()).toBe('缺频')
    expect(hzEl().attributes('data-freq-status')).toBe('missing')
    expect(wrapper.text()).not.toContain('FREQUENCY_NO_VALID_MEASUREMENT')

    // 4. 历史页人工补录频率后，总览侧卡立即同步为补录后的频率。
    data = overviewFixture('today')
    data.slots[0]!.latest_record = {
      machine_id: 5,
      machine_name: '甲线',
      cycle_id: 'c-miss',
      finish_time: '2026-02-01T02:27:00+08:00',
      final_frequency_hz: 141.2,
      recognized_lines: ['1234567A', '02'],
      reviewed_lines: null,
      reviewed_items: null,
      needs_review: true,
      reviewed_at: '2026-02-01T02:28:00+08:00',
    }
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-miss', 'COMMITTED', '5'),
            final_frequency_hz: null,
            errors: ['FREQUENCY_NO_VALID_MEASUREMENT'],
          },
          runtimeCycle('c-refresh', 'COMMITTED', '5'),
        ],
        [runtimeMachine('5')],
      ),
      false,
      'sse',
    )
    // 将活动/最新周期对齐 c-miss 验证同 cycle 人工补录覆盖旧快照 null。
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...runtimeCycle('c-miss', 'COMMITTED', '5'),
            final_frequency_hz: null,
            errors: ['FREQUENCY_NO_VALID_MEASUREMENT'],
          },
        ],
        [runtimeMachine('5')],
      ),
      false,
      'sse',
    )
    await flushPromises()
    expect(hzEl().text()).toBe('141.2 Hz')
    expect(hzEl().attributes('data-freq-status')).toBe('value')
  })

  it('待复核入口、单机故障跳转（不触发聚焦）、单机待复核标、超 3 机提示与 warRoom 告警均正常', async () => {
    stubEngine()
    const data = overviewFixture('today')
    data.today_pending_review_count = 4
    data.slots[0]!.latest_record = {
      machine_id: 5,
      machine_name: '甲线',
      cycle_id: 'c-rev',
      finish_time: '2026-02-01T02:20:00+08:00',
      final_frequency_hz: null,
      recognized_lines: ['LONG-MODEL', '1234567A', '123', '45'],
      reviewed_lines: null,
      reviewed_items: null,
      needs_review: true,
      reviewed_at: null,
    }
    setupApi(() => data)

    applySnapshot(
      {
        ...overviewSnapshot(
          [],
          [
            runtimeMachine('5', { warning: '频率仪已黑屏，请开启频率仪' }),
            runtimeMachine('17', {
              machine_name: '乙线',
              camera_state: '连接失败',
              failure_reason: '相机断线',
              status: 'fault',
            }),
            runtimeMachine('31', { machine_name: '丙线', enabled: true }),
            runtimeMachine('42', { machine_name: '丁线', enabled: true }),
          ],
        ),
        io_status: 'disconnected',
      },
      false,
      'sse',
    )
    connection.value = 'reconnecting'

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div />' } }],
    })
    await router.push('/overview')
    await router.isReady()
    wrapper = mount(OverviewView, { global: { plugins: [router] } })
    await flushPromises()

    // 1. 在册机台超过 3 台时顶部给出与后端前 3 台在册机台一致的提示。
    expect(wrapper.get('.system-alert-stack').text()).toContain('总览仅展示并统计前 3 台在册机台')
    expect(wrapper.get('.system-alert-stack').text()).toContain('IO 通信中断，正在重连')
    expect(wrapper.get('.system-alert-stack').text()).toContain('5：频率仪已黑屏，请开启频率仪')

    // 2. 单机待复核入口显示在数量旁，2 位码不附加争议标黄类名。
    const badge1 = wrapper.get('[data-station="1"]')
    expect(badge1.get('[data-testid="machine-review-pill"]').text()).toContain('待复核')
    expect(badge1.get('[data-ocr-slot="2"]').classes()).not.toContain('code-disputed')

    // 3. 故障机台显示红色「故障」，点击「异常 →」跳转且不触发单机聚焦。
    const badge2 = wrapper.get('[data-station="2"]')
    expect(badge2.attributes('data-slot-state')).toBe('fault')
    expect(badge2.get('.stage-label').text()).toBe('故障')
    await badge2.get('[data-testid="machine-fault-link"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/abnormal')
    expect(router.currentRoute.value.query).toEqual({ machine_id: '17' })
    expect(wrapper.find('.diagnostic').exists()).toBe(false)

    // 4. 顶部今日待复核入口醒目可点，跳转历史待复核。
    const reviewBtn = wrapper.get('[data-testid="overview-pending-review"]')
    expect(reviewBtn.classes()).toContain('has-pending')
    expect(reviewBtn.text()).toContain('4')
    await reviewBtn.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/history')
    expect(router.currentRoute.value.query).toEqual({ review_status: 'pending' })

    // 5. warRoom 大屏全屏态仍浮现顶部告警，且大屏内无启停按钮。
    await wrapper.get('[data-control="warroom"]').trigger('click')
    await nextTick()
    expect(wrapper.get('.overview-stage').classes()).toContain('is-war-room')
    expect(wrapper.get('.overview-stage.is-war-room .system-alert-stack').text()).toContain(
      'IO 通信中断，正在重连',
    )
    expect(wrapper.get('.overview-stage.is-war-room .system-alert-stack').text()).toContain(
      '实时连接中断，当前为最后一次同步状态',
    )
    expect(wrapper.get('.overview-stage.is-war-room').text()).not.toContain('启动监测')
    expect(wrapper.get('.overview-stage.is-war-room').text()).not.toContain('停止监测')
  })

  it('前 3 台含停用机台但总在册超过 3 台时仍给出超限提示，不超过 3 台时不显示', async () => {
    setupApi(() => overviewFixture('today', true))
    applySnapshot(
      overviewSnapshot(
        [],
        [
          runtimeMachine('5', { machine_name: '甲线', enabled: false }),
          runtimeMachine('17', { machine_name: '乙线', enabled: true }),
          runtimeMachine('31', { machine_name: '丙线', enabled: true }),
          runtimeMachine('42', { machine_name: '丁线', enabled: true }),
        ],
      ),
      false,
      'sse',
    )
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(wrapper.get('.system-alert-stack').text()).toContain('总览仅展示并统计前 3 台在册机台')

    applySnapshot(
      overviewSnapshot(
        [],
        [
          runtimeMachine('5', { machine_name: '甲线', enabled: false }),
          runtimeMachine('17', { machine_name: '乙线', enabled: true }),
          runtimeMachine('31', { machine_name: '丙线', enabled: true }),
        ],
      ),
      false,
      'sse',
    )
    await nextTick()
    expect(wrapper.find('.system-alert-stack').exists()).toBe(false)
  })
  it('重连覆盖、重放与页面恢复只建基线，故障和离线后的在途入库仍能逐笔抛带', async () => {
    const { handle } = stubEngine()
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    const offline = [runtimeMachine('5', { status: 'offline' })]
    const duringDisconnect = runtimeCycle('offline-history', 'COMMITTED')
    const live = runtimeCycle('finishing', 'COMMITTED')
    const atSubscription = runtimeCycle('subscription-history', 'COMMITTED')
    connection.value = 'reconnecting'
    applySnapshot(overviewSnapshot([duringDisconnect], offline), true)
    connection.value = 'connected'
    await flushPromises()
    applySnapshot(
      overviewSnapshot([duringDisconnect, atSubscription], offline),
      false,
      'subscription',
    )
    await flushPromises()
    applySnapshot(overviewSnapshot([duringDisconnect, atSubscription], offline), false, 'sse')
    await flushPromises()
    expect(handle.showCommit).not.toHaveBeenCalled()
    expect(fetch).toHaveBeenCalledTimes(3)
    applySnapshot(overviewSnapshot([duringDisconnect, live], offline), false, 'sse')
    await flushPromises()
    expect(wrapper!.get('[data-station="1"]').attributes('data-slot-state')).toBe('disconnected')
    expect(handle.showCommit).toHaveBeenCalledWith(1)
    const fault = [runtimeMachine('5', { status: 'fault', failure_reason: '相机断线' })]
    const next = [duringDisconnect, atSubscription, live, runtimeCycle('after-fault', 'COMMITTED')]
    applySnapshot(overviewSnapshot(next, fault), false, 'sse')
    await flushPromises()
    expect(wrapper!.get('[data-station="1"]').attributes('data-slot-state')).toBe('fault')
    expect(handle.showCommit).toHaveBeenCalledTimes(2)
    expect(fetch).toHaveBeenCalledTimes(5)

    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    document.dispatchEvent(new Event('visibilitychange'))
    next.push(runtimeCycle('while-hidden', 'COMMITTED'))
    applySnapshot(overviewSnapshot(next, fault), false, 'sse')
    hidden.mockReturnValue(false)
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    applySnapshot(overviewSnapshot([...next], fault), false, 'sse')
    await flushPromises()
    expect(handle.showCommit).toHaveBeenCalledTimes(2)
    expect(fetch).toHaveBeenCalledTimes(6)
    next.push(runtimeCycle('after-resume', 'COMMITTED'))
    applySnapshot(overviewSnapshot(next, fault), false, 'sse')
    applySnapshot(overviewSnapshot([...next], fault), false, 'sse')
    await flushPromises()
    expect(vi.mocked(handle.showCommit).mock.calls).toEqual([[1], [1], [1]])
    expect(fetch).toHaveBeenCalledTimes(7)
  })

  it('首份统计返回时按工位映射播放在线入库，同批重放和其他机台不触发', async () => {
    const { handle } = stubEngine()
    let answer!: (result: Response) => void
    const fetch = setupApi()
    fetch.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve
        }),
    )
    wrapper = mount(OverviewView)
    const cycles = [
      runtimeCycle('a', 'COMMITTED'),
      runtimeCycle('b', 'COMMITTED', '17'),
      runtimeCycle('other', 'COMMITTED', '99'),
    ]
    applySnapshot(overviewSnapshot(cycles), false, 'sse')
    applySnapshot(overviewSnapshot([...cycles]), false, 'sse')
    expect(handle.showCommit).not.toHaveBeenCalled()
    const data = overviewFixture()
    data.slots[0].latest_record = { ...data.slots[2].latest_record!, machine_id: 5, cycle_id: 'a' }
    answer(response(data))
    await flushPromises()
    expect(vi.mocked(handle.showCommit).mock.calls).toEqual([[1], [2]])
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('诊断卡展开全部十条人工八位码，缓存冷启动取最新一笔，热缓存按本机时间取四笔', async () => {
    const data = overviewFixture()
    const serials = Array.from({ length: 10 }, (_, i) => 'A' + String(i).padStart(7, '0'))
    const latest = (data.slots[0].latest_record = {
      ...data.slots[2].latest_record!,
      machine_id: 5,
      machine_name: '甲线',
      recognized_lines: ['ORIGINAL-MODEL'],
      reviewed_lines: serials,
      reviewed_items: serials.map((text) => ({ category: '8' as const, text })),
      final_frequency_hz: null,
      needs_review: true,
      reviewed_at: null,
    })
    const fetch = setupApi(() => data)
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/:pathMatch(.*)*', component: { template: '<div/>' } }],
    })
    await router.push('/overview')
    wrapper = mount(OverviewView, { global: { plugins: [router] } })
    await flushPromises()
    await wrapper.get('[data-machine-bar="1"]').trigger('click')
    expect(wrapper.get('[data-station="1"] [data-ocr-slot="8-extra"]').text()).toBe('+9')
    expect(wrapper.findAll('.diagnostic .serials span').map((line) => line.text())).toEqual(serials)
    expect(wrapper.findAll('.diagnostic li').map((row) => row.attributes('title'))).toEqual([
      latest.cycle_id,
    ])
    expect(wrapper.get('.diagnostic .record-ocr').text()).toBe(serials[0])
    expect(wrapper.get('.diagnostic .review').text()).toContain('该轮待复核 · 缺频')
    await wrapper.get('.diagnostic .review button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.query).toEqual({ machine_id: '5', review_status: 'pending' })
    expect(fetch).toHaveBeenCalledTimes(1)

    const old = [4, 1, 5, 2, 3].map((n) => ({
      ...runtimeCycle('old-' + n, 'COMMITTED'),
      finish_time: '2026-01-31T23:59:0' + n + '+08:00',
      recognized_lines: n === 5 ? ['1234567A', 'RECENT-MODEL'] : n === 4 ? ['7654321B'] : [],
    }))
    applySnapshot(
      overviewSnapshot([
        ...old,
        runtimeCycle('not-saved', 'RUNNING'),
        runtimeCycle('other', 'COMMITTED', '17'),
      ]),
      true,
    )
    await flushPromises()
    expect(wrapper.findAll('.diagnostic li').map((row) => row.attributes('title'))).toEqual([
      'old-5',
      'old-4',
      'old-3',
      'old-2',
    ])
    expect(wrapper.findAll('.diagnostic .record-ocr').map((row) => row.text())).toEqual([
      'RECENT-MODEL',
      '7654321B',
      '—',
      '—',
    ])
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('新周期识别阶段失败立即清空旧字，成功时扫光一次，停用和断线保留频率且波纹静止', async () => {
    const { handle, create } = stubEngine()
    const data = overviewFixture()
    data.slots[0].latest_record = {
      ...data.slots[2].latest_record!,
      machine_id: 5,
      cycle_id: 'last',
      recognized_lines: ['OLD-PRINT-CODE'],
    }
    setupApi(() => data)
    wrapper = mount(OverviewView)
    await flushPromises()
    const capture = runtimeCycle('capture', 'RUNNING')
    const active = runtimeMachine('5', { active_cycle_id: 'capture' })
    const publish = (state: string) =>
      applySnapshot(
        overviewSnapshot(
          [
            {
              ...capture,
              stages: { character_recognition: state },
              recognized_lines: ['NEW-PRINT-CODE'],
            },
          ],
          [active],
        ),
        false,
        'sse',
      )
    publish('running')
    await nextTick()
    const ocr = () => wrapper!.get('[data-station="1"] [data-ocr-slot="long"]')
    expect(ocr().text()).toBe('OLD-PRINT-CODE')
    publish('failed')
    await nextTick()
    expect(ocr().text()).toBe('—')
    expect(
      wrapper.get('[data-station="1"] [data-testid="machine-ocr-lines"]').classes(),
    ).not.toContain('is-dimmed')
    expect(handle.sweepOcr).not.toHaveBeenCalled()
    publish('success')
    publish('success')
    await nextTick()
    expect(ocr().text()).toBe('NEW-PRINT-CODE')
    expect(handle.sweepOcr).toHaveBeenCalledTimes(1)
    applySnapshot(
      overviewSnapshot(
        [{ ...capture, stages: { frequency_collection: 'running' } }],
        [runtimeMachine('5', { status: 'offline', active_cycle_id: 'capture' })],
      ),
      false,
      'sse',
    )
    await nextTick()
    const point = { x: 200, y: 100, visible: true, scale: 1 }
    create.mock.calls[0][2].onFrameOverlay(
      Array(3).fill({ frequency: point, quantity: point, badge: point, holo: point }),
    )
    for (const slot of [1, 3]) {
      const label = wrapper.get('[data-frequency-id="' + slot + '"] .frequency')
      expect(label.classes()).toContain('is-idle')
      expect(label.text()).toBe('43.25 Hz')
      expect(label.get('path').attributes('d')).toBe('M0 8 L136 8')
    }
  })

  it('默认 HIGH、60 帧与满箱阈值 3；调整满箱阈值只通知场景，切换统计周期只刷新数据', async () => {
    const { handle } = stubEngine()
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(wrapper.get('[data-control="quality"]').text()).toBe('HIGH')
    await wrapper.get('[data-control="settings"]').trigger('click')
    const cap = wrapper.get('[aria-label="满箱阈值"]')
    expect((cap.element as HTMLSelectElement).value).toBe('3')
    expect(
      wrapper
        .findAll('.settings button[aria-pressed="true"]')
        .map((button) => button.text().trim()),
    ).toContain('60')
    await cap.setValue('10')
    expect(fetch).toHaveBeenCalledTimes(1)
    await wrapper.get('[data-period="week"]').trigger('click')
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(vi.mocked(handle.setCapacity).mock.calls).toEqual([[10]])
    expect(handle.showCommit).not.toHaveBeenCalled()
  })

  it('手动重建失败后保持静态，成功时恢复当前设置与镜头', async () => {
    const { handle, create } = stubEngine()
    setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    await wrapper.get('[data-control="settings"]').trigger('click')
    await wrapper.get('[data-control="quality"]').trigger('click')
    const buttons = wrapper.findAll('.settings fieldset button')
    await buttons.find((button) => button.text() === '30')!.trigger('click')
    await buttons.find((button) => button.text() === 'AGV 跟随')!.trigger('click')
    await wrapper.get('.settings select').setValue('10')
    const inputs = wrapper.findAll('.settings input')
    await inputs[0].setValue(false)
    await inputs[1].setValue(true)
    await wrapper.get('.webgl-container').trigger('webglcontextlost')
    expect(handle.dispose).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('[data-fallback-slot]')).toHaveLength(3)
    const retry = () =>
      wrapper!.findAll('.settings button').find((button) => button.text() === '重新加载 3D 视图')!
    create.mockReturnValueOnce(null)
    await retry().trigger('click')
    await flushPromises()
    expect(create).toHaveBeenCalledTimes(2)
    expect(wrapper.findAll('[data-fallback-slot]')).toHaveLength(3)

    vi.clearAllMocks()
    await retry().trigger('click')
    expect(wrapper.find('[data-fallback-slot]').exists()).toBe(false)
    expect(handle.setQuality).toHaveBeenCalledWith('low')
    expect(handle.setFrameLimit).toHaveBeenCalledWith(30)
    expect(handle.setCapacity).toHaveBeenCalledWith(10)
    expect(handle.setLabels).toHaveBeenCalledWith(false)
    expect(handle.setAgvPaused).toHaveBeenCalledWith(true)
    expect(handle.setCameraPreset).toHaveBeenCalledWith('agv')
    expect(handle.resume).toHaveBeenCalledTimes(1)

    await wrapper.get('.webgl-container').trigger('webglcontextlost')
    await wrapper.get('[data-control="tour"]').trigger('click')
    await retry().trigger('click')
    expect(handle.setTouring).toHaveBeenLastCalledWith(true)
    expect(handle.setSelectedMachine).toHaveBeenLastCalledWith(1)
    expect(handle.setCameraPreset).toHaveBeenCalledTimes(1)
  })

  it.each(['降级', '隐藏标注'])('%s时中止滚转并显示真实频率', async (mode) => {
    const { create } = stubEngine()
    setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    const point = { x: 100, y: 100, visible: false, scale: 1 }
    const overlay = create.mock.calls[0][2].onFrameOverlay
    overlay(Array(3).fill({ frequency: point, quantity: point, badge: point, holo: point }))
    const machine = runtimeMachine('5', { active_cycle_id: 'reading' })
    const cycle = runtimeCycle('reading', 'RUNNING')
    const updateFrequency = (hz: number | null) =>
      applySnapshot(
        overviewSnapshot(
          [
            {
              ...cycle,
              final_frequency_hz: hz,
              stages: { frequency_collection: hz === null ? 'running' : 'success' },
            },
          ],
          [machine],
        ),
        false,
        'sse',
      )
    updateFrequency(null)
    await nextTick()
    updateFrequency(100)
    await nextTick()
    const reading = () => wrapper!.get('[data-frequency-id="1"] .frequency strong').text()
    expect(reading()).toBe('86')

    if (mode === '降级') {
      await wrapper.get('.webgl-container').trigger('webglcontextlost')
      expect(
        wrapper.get('[data-fallback-slot="1"] [data-frequency-id="1"]').attributes('style') ?? '',
      ).not.toContain('hidden')
    } else {
      await wrapper.get('[data-control="settings"]').trigger('click')
      await wrapper.get('.settings input').setValue(false)
      updateFrequency(102)
      await nextTick()
      await wrapper.get('.settings input').setValue(true)
    }
    expect(reading()).toBe(mode === '降级' ? '100' : '102')
  })

  it('切期待读与读取失败时产量及占比同步清空，重试成功后恢复', async () => {
    stubEngine()
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    const side = () => wrapper!.get('[data-side-id="1"]')
    expect(side().get('.quantity-share em').text()).toBe('17%')
    let fail!: (reason: Error) => void
    fetch.mockReturnValueOnce(
      new Promise<Response>((_, reject) => {
        fail = reject
      }),
    )
    await wrapper.get('[data-period="week"]').trigger('click')
    const assertEmpty = () => {
      expect(side().get('.quantity-metrics strong').text()).toBe('—')
      expect(side().get('.quantity-share em').text()).toBe('—')
      expect(side().get('.share-fill').attributes('style')).toContain('width: 0%')
    }
    assertEmpty()
    fail(new Error('统计读取失败'))
    await flushPromises()
    assertEmpty()
    await wrapper.get('.load-error button').trigger('click')
    await flushPromises()
    expect(side().get('.quantity-metrics strong').text()).toBe('2')
    expect(side().get('.quantity-share em').text()).toBe('17%')

    // 同期刷新失败保留正式机台映射，统计不可用时不把旧数当成本次查询结果。
    fetch.mockResolvedValueOnce(
      new Response(JSON.stringify({ success: false, message: '统计月不可读' }), { status: 500 }),
    )
    applySnapshot(overviewSnapshot(), true)
    await flushPromises()
    expect(wrapper.get('.load-error').text()).toContain('统计月不可读')
    expect(wrapper.get('[data-machine-bar="2"] .machine-name').text()).toBe('乙线')
    assertEmpty()
  })

  it('图表按需绘制单帧，隐藏取消待绘帧，恢复后重绘两块 Canvas', async () => {
    stubEngine()
    setupApi()
    const frames = new Map<number, FrameRequestCallback>()
    let id = 0
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
      frames.set(++id, callback)
      return id
    })
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((key) => {
      frames.delete(key)
    })
    vi.spyOn(HTMLCanvasElement.prototype, 'getBoundingClientRect').mockReturnValue({
      width: 360,
      height: 130,
    } as DOMRect)
    const clear = vi.fn()
    const context = new Proxy(
      {
        clearRect: clear,
        measureText: () => ({ width: 8 }),
        createLinearGradient: () => ({ addColorStop: vi.fn() }),
      },
      { get: (target, prop, receiver) => Reflect.get(target, prop, receiver) ?? vi.fn() },
    )
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(
      context as unknown as CanvasRenderingContext2D,
    )
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(frames.size).toBe(1)
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    document.dispatchEvent(new Event('visibilitychange'))
    await nextTick()
    expect(frames.size).toBe(0)
    hidden.mockReturnValue(false)
    document.dispatchEvent(new Event('visibilitychange'))
    await flushPromises()
    const callbacks = [...frames.values()]
    frames.clear()
    callbacks.forEach((cb) => cb(performance.now()))
    expect(clear).toHaveBeenCalledTimes(2)
    expect(frames.size).toBe(0)
  })

  it('在线频率出数支持滚转锁定与双轨声波，同值复测触发锁定脉冲，离线保持静止', async () => {
    const { create } = stubEngine()
    const summary = overviewFixture('today')
    summary.slots[0]!.latest_record = {
      ...summary.slots[2]!.latest_record!,
      machine_id: 5,
      machine_name: '甲线',
      final_frequency_hz: 43.25,
    }
    setupApi(() => summary)
    let now = 1000
    vi.spyOn(performance, 'now').mockImplementation(() => now)
    wrapper = mount(OverviewView)
    await flushPromises()

    const point = { x: 200, y: 100, visible: true, scale: 1 }
    const renderFrame = async (timestamp: number) => {
      now = timestamp
      create.mock.calls[0][2].onFrameOverlay(
        Array(3).fill({ frequency: point, quantity: point, badge: point, holo: point }),
      )
      await nextTick()
    }

    // 冷启动加载历史读数不误触发锁定闪烁；在线运行态双轨波形起振、锚点开启心跳。
    await renderFrame(1100)
    await renderFrame(1200)
    const station1 = () => wrapper!.get('[data-frequency-id="1"]')
    const freq1 = () => station1().get('.frequency')
    expect(freq1().text()).toBe('43.25 Hz')
    expect(freq1().classes()).not.toContain('is-locked')
    expect(station1().get('.stem').classes()).toContain('is-live')
    expect(wrapper.get('[data-badge-id="1"]').text()).toContain('甲线')
    expect(wrapper.get('[data-holo-id="1"]').classes()).not.toContain('is-active')
    expect(freq1().get('.wave-main').attributes('d')).not.toBe('M0 8 L136 8')
    expect(freq1().get('.wave-echo').attributes('d')).not.toBe('M0 8 L136 8')

    // 离线工位保持双轨平线与静态锚点。
    const station2 = wrapper.get('[data-frequency-id="2"]')
    expect(station2.get('.stem').classes()).not.toContain('is-live')
    expect(station2.get('.wave-main').attributes('d')).toBe('M0 8 L136 8')
    expect(station2.get('.wave-echo').attributes('d')).toBe('M0 8 L136 8')

    // 进入测频中并结算新频率 138.65 Hz：过程平滑滚转，结束锁定精确值并点亮脉冲。
    const measuring = {
      ...runtimeCycle('c-roll', 'RUNNING', '5'),
      stages: {
        cycle_start: 'success',
        image_capture: 'success',
        character_recognition: 'success',
        frequency_collection: 'running',
      },
      final_frequency_hz: null,
    }
    applySnapshot(
      overviewSnapshot([measuring], [runtimeMachine('5', { active_cycle_id: 'c-roll' })]),
      false,
      'sse',
    )
    await nextTick()
    expect(freq1().text()).toBe('测频中')
    expect(wrapper.get('[data-holo-id="1"]').classes()).toContain('is-active')

    applySnapshot(
      overviewSnapshot(
        [
          {
            ...measuring,
            stages: { ...measuring.stages, frequency_collection: 'success' },
            final_frequency_hz: 138.65,
          },
        ],
        [runtimeMachine('5', { active_cycle_id: 'c-roll' })],
      ),
      false,
      'sse',
    )
    await nextTick()
    await renderFrame(1300)
    await renderFrame(1460)
    const midValue = Number(freq1().get('strong').text())
    expect(midValue).toBeGreaterThan(43.25)
    expect(midValue).toBeLessThan(138.65)
    expect(freq1().get('strong').text()).toMatch(/^\d+\.\d{2}$/)

    await renderFrame(1750)
    expect(freq1().text()).toBe('138.65 Hz')
    expect(freq1().classes()).toContain('is-locked')
    expect(station1().get('.stem').classes()).toContain('is-locked')

    // 新一轮测频再次结算同值 138.65 Hz：数字不抖动，直接触发锁定脉冲。
    applySnapshot(
      overviewSnapshot(
        [{ ...measuring, cycle_id: 'c-same' }],
        [runtimeMachine('5', { active_cycle_id: 'c-same' })],
      ),
      false,
      'sse',
    )
    await nextTick()
    applySnapshot(
      overviewSnapshot(
        [
          {
            ...measuring,
            cycle_id: 'c-same',
            stages: { ...measuring.stages, frequency_collection: 'success' },
            final_frequency_hz: 138.65,
          },
        ],
        [runtimeMachine('5', { active_cycle_id: 'c-same' })],
      ),
      false,
      'sse',
    )
    await nextTick()
    expect(freq1().text()).toBe('138.65 Hz')
    expect(freq1().classes()).toContain('is-locked')
  })

  it('右侧产量卡仅在同周期真实递增时触发 +1 高亮，冷启动与切换周期不误闪', async () => {
    const { create } = stubEngine()
    let todayTotal = 12
    setupApi((period) => {
      const fixture = overviewFixture(period)
      if (period === 'today') {
        fixture.slots[0]!.total = todayTotal
        fixture.line.total = todayTotal + 6
      } else {
        fixture.slots[0]!.total = 96
        fixture.line.total = 120
      }
      return fixture
    })
    wrapper = mount(OverviewView)
    await flushPromises()

    const point = { x: 240, y: 320, scale: 1, visible: true }
    create.mock.calls[0][2].onFrameOverlay(
      Array(3).fill({ frequency: point, quantity: point, badge: point, holo: point }),
    )
    await nextTick()

    const side1 = () => wrapper!.get('[data-side-id="1"]')
    expect(side1().find('.count-delta').exists()).toBe(false)
    expect(side1().get('.quantity').classes()).not.toContain('is-bumped')

    // 真实入库后同周期计数递增 +1：出现 +1 飘字并点亮产量卡。
    todayTotal = 13
    applySnapshot(
      overviewSnapshot([runtimeCycle('c-bump', 'COMMITTED', '5')], [runtimeMachine('5')]),
      false,
      'sse',
    )
    await flushPromises()
    expect(side1().get('.count-delta').text()).toBe('+1')
    expect(side1().get('.quantity').classes()).toContain('is-bumped')

    // 切换到「本周」后总量虽从 13 变 96，但跨周期不误触发 +N 飘字。
    await wrapper.get('[data-period="week"]').trigger('click')
    await flushPromises()
    expect(side1().find('.count-delta').exists()).toBe(false)
    expect(side1().get('.quantity').classes()).not.toContain('is-bumped')
  })

  it('悬浮标签使用整像素居中定位且无缩放，静止时跳过重复 DOM 写入和平线 SVG 改写', async () => {
    const { create } = stubEngine()
    setupApi()
    applySnapshot(overviewSnapshot([], [runtimeMachine('5', { status: 'offline' })]), true)
    wrapper = mount(OverviewView)
    await flushPromises()

    const badgeEl = wrapper.get('[data-badge-id="1"]').element as HTMLElement
    const badgeStack = badgeEl.firstElementChild as HTMLElement
    Object.defineProperty(badgeStack, 'offsetWidth', { value: 127, configurable: true })

    const nowSpy = vi.spyOn(performance, 'now').mockReturnValue(1000)
    const point = { x: 240.6, y: 320.4, scale: 1.14, visible: true }
    const emitOverlay = (anchor = point) =>
      create.mock.calls[0][2].onFrameOverlay(
        Array(3).fill({ frequency: anchor, quantity: anchor, badge: anchor, holo: anchor }),
      )

    emitOverlay()
    await nextTick()

    // 奇数宽度（127px）按整像素居中（round(240.6) - floor(127/2) = 178px），不使用 scale 拉伸。
    expect(badgeEl.style.left).toBe('178px')
    expect(badgeEl.style.top).toBe('320px')
    expect(badgeEl.style.transform).toBe('')

    const wavePath = wrapper.get('[data-station="1"] .wave-main').element as SVGPathElement
    const leftSet = vi.spyOn(badgeEl.style, 'left', 'set')
    const topSet = vi.spyOn(badgeEl.style, 'top', 'set')
    const setAttr = vi.spyOn(wavePath, 'setAttribute')

    // 同一锚点连续推送多帧（含跨过 32ms 节流间隔）：不重复写 left/top 和平线 SVG d。
    nowSpy.mockReturnValue(1060)
    emitOverlay()
    nowSpy.mockReturnValue(1120)
    emitOverlay()
    expect(leftSet).not.toHaveBeenCalled()
    expect(topSet).not.toHaveBeenCalled()
    expect(setAttr).not.toHaveBeenCalled()

    // 坐标变动时立刻写回新整像素坐标。
    nowSpy.mockReturnValue(1180)
    emitOverlay({ x: 268.2, y: 311.8, scale: 1.04, visible: true })
    expect(leftSet).toHaveBeenCalledWith('205px')
    expect(topSet).toHaveBeenCalledWith('312px')
  })
})
