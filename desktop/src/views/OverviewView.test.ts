import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import OverviewView from './OverviewView.vue'
import { runtime } from '../composables/useRuntime'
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
  runtime.value = overviewSnapshot()
})
afterEach(() => {
  wrapper?.unmount()
  wrapper = undefined
  runtime.value = null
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
})
