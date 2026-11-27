import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import OverviewView from './OverviewView.vue'
import { connection, runtime, runtimeError } from '../composables/useRuntime'
import * as engine from '../lib/overviewTwinEngine'
import type { OverviewPeriod, OverviewSummary } from '../lib/overview'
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
    setTouring: vi.fn(),
    setHoveredMachine: vi.fn(),
    setSelectedMachine: vi.fn(),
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
  runtime.value = overviewSnapshot()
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
    expect([metric('dial'), metric('cycles'), metric('previous'), metric('recent')]).toEqual([
      '12',
      '12',
      '6',
      '12',
    ])
    expect(wrapper.get('.delta-pill').text()).toBe('较上期 +100.0%')
    expect(wrapper.get('.is-center .panel-meta').text()).toContain('1.2/分')
    expect(wrapper.get('.record-ticker').text()).toContain('43.25 Hz')
    expect(wrapper.get('.record-ticker').text()).toContain('丙线')
    expect(wrapper.get('[data-fallback-slot="3"]').text()).toContain('1234567A')
    expect(wrapper.get('.is-right .panel-meta').text()).toContain('1/3')
    expect(wrapper.get('[data-machine-bar="2"]').attributes('data-slot-state')).toBe('disconnected')
    expect(wrapper.get('[data-machine-bar="3"]').attributes('data-slot-state')).toBe('disabled')
    expect(wrapper.get('[data-machine-bar="3"] .m-bar-count').text()).toBe('6 条')
    expect(wrapper.text()).not.toMatch(/演示数据|合格率|不合格|64–70/)

    await wrapper.get('[data-machine-bar="1"]').trigger('click')
    expect([metric('dial'), metric('cycles'), metric('previous')]).toEqual(['16.7%', '2', '0'])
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

  it('空库保持三个未配置工位，显示零节拍、空光环与清晰播报', async () => {
    setupApi((period) => overviewFixture(period, true))
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(wrapper.findAll('[data-slot-state="unconfigured"].scope-btn')).toHaveLength(3)
    expect(wrapper.get('[data-metric="dial"]').text()).toBe('0')
    expect(wrapper.get('.is-center .panel-meta').text()).toContain('0/分')
    expect(wrapper.get('.record-ticker').text()).toContain('暂无入库记录')
    await wrapper.get('[data-focus="2"]').trigger('click')
    expect(wrapper.get('[data-metric="dial"]').text()).toBe('—')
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
    expect(wrapper.get('.is-center .panel-title').text()).toBe('本月检测量趋势')
  })

  it('SSE 入库逐周期闪光且同一快照合并刷新，初始历史、重放和其他机台不触发', async () => {
    const { handle, create } = stubEngine()
    const old = runtimeCycle('historical', 'COMMITTED')
    runtime.value = overviewSnapshot([old])
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(handle.showCommit).not.toHaveBeenCalled()
    const cycles = [old, runtimeCycle('active', 'RUNNING')]
    runtime.value = overviewSnapshot(cycles, [runtimeMachine('5', { active_cycle_id: 'active' })])
    await nextTick()
    expect(wrapper.get('[data-badge-id="1"] .m-stage-pill').text()).toBe('采图')
    expect(fetch).toHaveBeenCalledTimes(1)
    const batch = [
      old,
      runtimeCycle('active', 'COMMITTED'),
      runtimeCycle('next', 'COMMITTED'),
      runtimeCycle('other', 'COMMITTED', '99'),
    ]
    runtime.value = overviewSnapshot(batch)
    await flushPromises()
    runtime.value = overviewSnapshot([...batch])
    await flushPromises()
    expect(handle.showCommit).toHaveBeenCalledTimes(2)
    expect(handle.showCommit).toHaveBeenCalledWith(1)
    expect(fetch).toHaveBeenCalledTimes(2)
    create.mock.calls[0][2].onPhotonArrived()
    await nextTick()
    expect(wrapper.get('.overview-deck').classes()).toContain('pulse-commit')
    expect(wrapper.get('[data-metric="cycles"] .metric-value').text()).toBe('12')
  })

  it('工位表由 SSE 配置变化触发重读，单纯相机断线只更新状态', async () => {
    const fetch = setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    runtime.value = overviewSnapshot([], [runtimeMachine('5', { status: 'offline' })])
    await nextTick()
    expect(wrapper.get('[data-focus="1"]').attributes('data-slot-state')).toBe('disconnected')
    expect(fetch).toHaveBeenCalledTimes(1)
    runtime.value = overviewSnapshot([], [runtimeMachine('5', { machine_name: '设备改名' })])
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
    const { create } = stubEngine()
    setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    const key = async (key: string) => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key }))
      await nextTick()
    }
    for (const index of [1, 2, 3]) {
      await key(String(index))
      expect(wrapper.get('[data-focus="' + index + '"]').classes()).toContain('active')
    }
    await key('0')
    await key(' ')
    expect(wrapper.get('[data-control="tour"]').attributes('aria-pressed')).toBe('true')
    await key('f')
    expect(wrapper.get('.overview-stage').classes()).toContain('is-war-room')
    create.mock.calls[0][2].onSelectMachine(2)
    await nextTick()
    expect(wrapper.get('.meta-pill').text()).toBe('乙线')
    await key('Escape')
    await key('Escape')
    expect(wrapper.get('[data-control="warroom"]').attributes('aria-pressed')).toBe('false')
    await wrapper.get('[data-badge-id="3"]').trigger('click')
    expect(wrapper.get('.meta-pill').text()).toBe('丙线')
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
    expect(wrapper.get('.trend-chips').text()).toContain('00:00 · 0')
  })

  it('首次查询失败后由新提交恢复，工位映射就绪时仅触发一次完成效果', async () => {
    const { handle } = stubEngine()
    const fetch = setupApi()
    fetch.mockRejectedValueOnce(new Error('连接中断'))
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('连接中断')
    expect(wrapper.find('[data-metric="cycles"]').exists()).toBe(false)
    runtime.value = overviewSnapshot([runtimeCycle('recovered', 'COMMITTED')])
    await flushPromises()
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(handle.showCommit).toHaveBeenCalledTimes(1)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('WebGL 不可用时巡屏也能切到已配置工位', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    setupApi()
    wrapper = mount(OverviewView)
    await flushPromises()
    await wrapper.get('[data-control="tour"]').trigger('click')
    await vi.advanceTimersByTimeAsync(6500)
    expect(wrapper.get('.meta-pill').text()).toBe('甲线')
    await wrapper.get('[data-control="tour"]').trigger('click')
    await vi.advanceTimersByTimeAsync(6500)
    expect(wrapper.get('.meta-pill').text()).toBe('甲线')
  })

  it('头顶吊牌紧凑 2 行展示 4 类 OCR 文字与刷新时序，支持压暗留旧字、即时出字、失败清空与人工改字同步', async () => {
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
    const badge1 = () => wrapper!.get('[data-badge-id="1"]')
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('OLD-LONG-MODEL')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('1111111A')
    expect(badge1().get('[data-ocr-slot="8-extra"]').text()).toBe('+2')
    expect(badge1().get('[data-ocr-slot="3"]').text()).toBe('321')
    expect(badge1().get('[data-ocr-slot="2"]').text()).toBe('45')
    expect(wrapper.get('[data-badge-id="2"]').find('[data-testid="machine-ocr-lines"]').exists()).toBe(
      false,
    )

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
    runtime.value = overviewSnapshot([runningCycle], [runtimeMachine('5', { active_cycle_id: 'c-live' })])
    await nextTick()
    expect(badge1().get('[data-testid="machine-ocr-lines"]').classes()).toContain('is-dimmed')
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('OLD-LONG-MODEL')

    // 3. OCR 完成瞬间立刻刷出新字并取消压暗，不等 CLOSE 与落库（仅 1 条 8 位不带 +N，缺 3 位显 —）。
    runtime.value = overviewSnapshot(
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
    )
    await nextTick()
    expect(badge1().get('[data-testid="machine-ocr-lines"]').classes()).not.toContain('is-dimmed')
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('NEW-BELT-MODEL')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('2222222B')
    expect(badge1().find('[data-ocr-slot="8-extra"]').exists()).toBe(false)
    expect(badge1().get('[data-ocr-slot="3"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="2"]').text()).toBe('88')

    // 4. 本轮失败或 0 字结果时清空为 —，不残留旧文字。
    runtime.value = overviewSnapshot(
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
    )
    await nextTick()
    expect(badge1().get('[data-ocr-slot="long"]').text()).toBe('—')
    expect(badge1().get('[data-ocr-slot="8"]').text()).toBe('—')

    runtime.value = overviewSnapshot(
      [
        {
          ...runtimeCycle('c-fail', 'FAILED', '5'),
          stages: { cycle_start: 'success', image_capture: 'failed' },
          recognized_lines: [],
        },
      ],
      [runtimeMachine('5')],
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
    runtime.value = overviewSnapshot(
      [{ ...runtimeCycle('c-live', 'COMMITTED', '5'), recognized_lines: ['RAW-TEXT'] }],
      [runtimeMachine('5')],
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
    runtime.value = overviewSnapshot(
      [{ ...runtimeCycle('c-cleared', 'COMMITTED', '5'), recognized_lines: ['RAW-LONG-TEXT', '1234567A'] }],
      [runtimeMachine('5')],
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

    const hzEl = () => wrapper!.get('[data-side-id="1"] .ms-hz-val')

    // 1. 收到 CLOSE 进入短尾窗（onsite_phase_closed=true, active_cycle_id=null），frequency_collection 仍在运行。
    runtime.value = overviewSnapshot(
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
    )
    await nextTick()
    expect(hzEl().text()).toBe('测频中')
    expect(hzEl().attributes('data-freq-status')).toBe('measuring')

    // 2. 频率结算拿到有效值（即使 OCR 仍在跑且未入库），立即更新真实 Hz。
    runtime.value = overviewSnapshot(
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
    )
    await nextTick()
    expect(hzEl().text()).toBe('138.6 Hz')
    expect(hzEl().attributes('data-freq-status')).toBe('value')

    // 3. 结算缺频时显示琥珀态「缺频」，页面任何位置都不暴露 FREQUENCY_NO_VALID_MEASUREMENT。
    runtime.value = overviewSnapshot(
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
    runtime.value = overviewSnapshot(
      [
        {
          ...runtimeCycle('c-miss', 'COMMITTED', '5'),
          final_frequency_hz: null,
          errors: ['FREQUENCY_NO_VALID_MEASUREMENT'],
        },
        runtimeCycle('c-refresh', 'COMMITTED', '5'),
      ],
      [runtimeMachine('5')],
    )
    // 将活动/最新周期对齐 c-miss 验证同 cycle 人工补录覆盖旧快照 null。
    runtime.value = overviewSnapshot(
      [
        {
          ...runtimeCycle('c-miss', 'COMMITTED', '5'),
          final_frequency_hz: null,
          errors: ['FREQUENCY_NO_VALID_MEASUREMENT'],
        },
      ],
      [runtimeMachine('5')],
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

    runtime.value = {
      ...overviewSnapshot([], [
        runtimeMachine('5', { warning: '频率仪已黑屏，请开启频率仪' }),
        runtimeMachine('17', {
          machine_name: '乙线',
          camera_state: '连接失败',
          failure_reason: '相机断线',
          status: 'fault',
        }),
        runtimeMachine('31', { machine_name: '丙线', enabled: true }),
        runtimeMachine('42', { machine_name: '丁线', enabled: true }),
      ]),
      io_status: 'disconnected',
    }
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

    // 2. 单机待复核标显示在吊牌，2 位码不附加争议标黄类名。
    const badge1 = wrapper.get('[data-badge-id="1"]')
    expect(badge1.get('[data-testid="machine-review-pill"]').text()).toBe('待复核')
    expect(badge1.get('[data-ocr-slot="2"]').classes()).not.toContain('code-disputed')

    // 3. 故障机台显示红色「故障」，点击「异常 →」跳转且不触发单机聚焦。
    const badge2 = wrapper.get('[data-badge-id="2"]')
    expect(badge2.attributes('data-slot-state')).toBe('fault')
    expect(badge2.get('.m-stage-pill').text()).toBe('故障')
    await badge2.get('[data-testid="machine-fault-link"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/abnormal')
    expect(router.currentRoute.value.query).toEqual({ machine_id: '17' })
    expect(wrapper.get('.meta-pill').text()).toBe('全产线')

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
    runtime.value = overviewSnapshot(
      [],
      [
        runtimeMachine('5', { machine_name: '甲线', enabled: false }),
        runtimeMachine('17', { machine_name: '乙线', enabled: true }),
        runtimeMachine('31', { machine_name: '丙线', enabled: true }),
        runtimeMachine('42', { machine_name: '丁线', enabled: true }),
      ],
    )
    wrapper = mount(OverviewView)
    await flushPromises()
    expect(wrapper.get('.system-alert-stack').text()).toContain('总览仅展示并统计前 3 台在册机台')

    runtime.value = overviewSnapshot(
      [],
      [
        runtimeMachine('5', { machine_name: '甲线', enabled: false }),
        runtimeMachine('17', { machine_name: '乙线', enabled: true }),
        runtimeMachine('31', { machine_name: '丙线', enabled: true }),
      ],
    )
    await nextTick()
    expect(wrapper.find('.system-alert-stack').exists()).toBe(false)
  })
})
