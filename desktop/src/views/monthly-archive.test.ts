import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from '../lib/api'
import type { ArchiveSummary, Configuration, Snapshot } from '../lib/types'
import {
  applySnapshot,
  archiveError,
  archiveRequestPending,
  connection,
  monitoringRequestPending,
  runtime,
} from '../composables/useRuntime'
import ConfigurationView from './ConfigurationView.vue'
import RealtimeView from './RealtimeView.vue'
import RouteViewport from '../components/RouteViewport.vue'

vi.mock('../lib/api', async (original) => ({
  ...(await original<typeof import('../lib/api')>()),
  api: vi.fn(),
}))

const snapshot: Snapshot = {
  status: 'stopped',
  running: false,
  failure: '',
  failure_summary: '',
  cleanup_failed: false,
  started_at: null,
  sequence: 1,
  machines: [],
  cycles: [],
  archiving: false,
  last_archive: null,
}
const completed: ArchiveSummary = {
  trigger: 'manual',
  executed_at: '2026-11-02T08:00:00+08:00',
  status: 'partial',
  archived_count: 3,
  moved_count: 2,
  skipped_count: 1,
  message: '已归档 3 条，移动图片目录 2 个，失败跳过 1 条。',
}
const automaticResult: ArchiveSummary = {
  ...completed,
  executed_at: '2026-11-03T03:00:00+08:00',
  trigger: 'auto',
  status: 'success',
  skipped_count: 0,
  message: '已归档 3 条。',
}
const Dialog = defineComponent({
  props: ['modelValue', 'title'],
  template:
    '<div v-if="modelValue" role="dialog" :aria-label="title"><slot/><slot name="footer"/></div>',
})
let wrapper: VueWrapper
let settings: Configuration

/** 挂载两个真实页面并通过正式路由切换。 */
async function openPage(path: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/realtime', component: RealtimeView },
      {
        path: '/configuration',
        component: ConfigurationView,
        props: (route) => ({ focusArchive: route.hash === '#archive' }),
      },
    ],
  })
  await router.push(path)
  const shell = defineComponent({
    components: { RouteViewport },
    template: `<router-view v-slot="{ Component, route }">
      <RouteViewport :route-key="route.path" :live="route.path === '/realtime'">
        <KeepAlive><component :is="Component" /></KeepAlive>
      </RouteViewport>
    </router-view>`,
  })
  wrapper = mount(shell, {
    attachTo: document.body,
    global: { plugins: [router], stubs: { ElDialog: Dialog, RouterLink: true } },
  })
  await flushPromises()
  return router
}

function getButton(text: string) {
  const button = wrapper.findAll('button').find((item) => item.text() === text)
  if (!button) throw Error(`找不到按钮 ${text}`)
  return button
}

beforeEach(() => {
  settings = {
    archive_directory: '/现场/archive',
    auto_archive_enabled: true,
    archive_time: '03:00',
    archive_retention_months: 3,
  }
  connection.value = 'connected'
  archiveRequestPending.value = false
  monitoringRequestPending.value = false
  archiveError.value = ''
  applySnapshot({ ...snapshot }, true)
  let restartRequired = false

  // 模拟正式接口的确认、跳过及任务受理响应。
  vi.mocked(api)
    .mockReset()
    .mockImplementation(async (path, options) => {
      if (path === '/monitoring/start')
        throw new ApiError('存在待归档的历史整月数据。', 409, 'archive_due')
      if (path === '/monitoring/start?skip_archive=true')
        return { ...snapshot, status: 'running', running: true, sequence: 2 }
      if (path === '/archive/start') return { ...snapshot, archiving: true, sequence: 2 }
      if (path === '/configuration/archive-directory') return { directory: settings.archive_directory }
      if (path === '/configuration') {
        if (options?.method === 'PUT') {
          const draft = JSON.parse(String(options.body)).settings
          restartRequired ||= draft.mvs_development_directory !== settings.mvs_development_directory
          settings = { ...settings, ...draft }
        }
        return {
          settings: structuredClone(settings),
          restart_required: restartRequired,
          revision: 'saved',
        }
      }
      if (path === '/machines') return { machines: [] }
      if (path === '/records/summary') return { recognition_count: 0, pending_review_count: 0 }
      throw new Error(`意外请求 ${path}`)
    })
})

afterEach(() => {
  wrapper?.unmount()
  runtime.value = null
  connection.value = 'closed'
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('月度归档', () => {
  it('展示只读归档目录，拒绝非法草稿，保存合法的开关、时间和保留月数', async () => {
    settings.io_machine_channels = { '1': 0 }
    await openPage('/configuration')
    const directory = wrapper.get<HTMLInputElement>('#archive_directory')
    expect(directory.element.readOnly).toBe(true)
    expect(directory.element.value).toBe('/现场/archive')

    // 非整数、零及非法时间均保留表单并说明错误。
    for (const value of ['0', '1.5']) {
      await wrapper.get('#archive_retention_months').setValue(value)
      await wrapper.get('form').trigger('submit')
      expect(wrapper.text()).toContain('保留整月数必须是至少为 1 的整数')
    }
    await wrapper.get('#archive_retention_months').setValue('2')
    await wrapper.get('#archive_time').setValue('24:00')
    await wrapper.get('form').trigger('submit')
    expect(wrapper.text()).toContain('每日归档时间必须是 24 小时制 HH:MM')
    expect(vi.mocked(api).mock.calls.some(([, options]) => options?.method === 'PUT')).toBe(false)

    // 保存后使用归档检查生效提示，只提交可编辑字段。
    await wrapper.get('#archive_time').setValue('17:45')
    await wrapper.get('#auto_archive_enabled').setValue(false)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    const put = vi.mocked(api).mock.calls.find(([, options]) => options?.method === 'PUT')!
    expect(JSON.parse(String(put[1]!.body)).settings).toEqual({
      io_machine_channels: { '1': 0 },
      auto_archive_enabled: false,
      archive_time: '17:45',
      archive_retention_months: 2,
    })
    expect(wrapper.text()).toContain('下次归档检查时生效')
  })

  it.each([
    ['#capture_timeout_ms', '4500'],
    ['#machine-channel-1', '2'],
  ])('同时修改归档时间与监测参数 %s 时提示监测参数的生效时机', async (selector, value) => {
    settings.capture_timeout_ms = 5000
    settings.io_machine_channels = { '1': 0 }
    await openPage('/configuration')
    await wrapper.get('#archive_time').setValue('04:00')
    await wrapper.get(selector).setValue(value)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('.configuration-footer [role="status"]').text()).toContain(
      '下次启动监测时生效',
    )
  })

  it('同时修改归档和 SDK 路径时只在顶部显示重启提示', async () => {
    settings.mvs_development_directory = 'old-sdk'
    await openPage('/configuration')
    await wrapper.get('#mvs_development_directory').setValue('new-sdk')
    await wrapper.get('#archive_time').setValue('04:00')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('.configuration-restart-reminder').text()).toContain('重新打开软件')
    expect(wrapper.find('.configuration-footer [role="status"]').exists()).toBe(false)
  })

  it('启动前立即归档会跳到对应区域并自动执行，完成后留在配置页', async () => {
    const router = await openPage('/realtime')
    await getButton('启动监测').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain('待归档的历史整月数据')
    await getButton('立即归档').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/configuration#archive')
    expect(wrapper.find('section#archive').exists()).toBe(true)
    expect(api).toHaveBeenCalledWith('/archive/start', { method: 'POST' })
    expect(getButton('正在归档').attributes('disabled')).toBeDefined()

    // 后台结束快照带回持久化摘要，页面不会再次发送监测启动命令。
    applySnapshot({ ...snapshot, sequence: 3, last_archive: completed })
    await nextTick()
    expect(wrapper.get('#archive').text()).toContain(completed.message)
    expect(wrapper.get('#archive').text()).toContain('手动')
    expect(getButton('立即归档').attributes('disabled')).toBeUndefined()
    expect(router.currentRoute.value.path).toBe('/configuration')
    expect(
      vi.mocked(api).mock.calls.filter(([path]) => path.startsWith('/monitoring/start')),
    ).toHaveLength(1)
  })

  it('跳过仅影响本次启动，下一次仍然弹窗，归档运行中禁止发送启动命令', async () => {
    const router = await openPage('/realtime')
    await getButton('启动监测').trigger('click')
    await flushPromises()
    await getButton('跳过').trigger('click')
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/monitoring/start?skip_archive=true', { method: 'POST' })
    expect(wrapper.find('[role="dialog"]').exists()).toBe(false)

    // 模拟停止后再次启动，及同时从其他入口开始的归档。
    applySnapshot({ ...snapshot, sequence: 3 })
    await nextTick()
    await getButton('启动监测').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"]').text()).toContain('立即归档')
    applySnapshot({ ...snapshot, sequence: 4, archiving: true })
    await nextTick()
    expect(getButton('正在归档，请稍候').attributes('disabled')).toBeDefined()
    expect(getButton('跳过').attributes('disabled')).toBeDefined()
    expect(getButton('立即归档').attributes('disabled')).toBeDefined()
    await getButton('立即归档').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/realtime')
    expect(vi.mocked(api).mock.calls.some(([path]) => path === '/archive/start')).toBe(false)
    expect(vi.mocked(api).mock.calls.filter(([path]) => path === '/monitoring/start')).toHaveLength(
      2,
    )
  })

  it('从启动弹窗第二次进入有草稿的缓存页时，恢复滚动后重新定位归档区', async () => {
    vi.stubGlobal('scrollY', 0)
    vi.stubGlobal('scrollTo', (position: ScrollToOptions) =>
      vi.stubGlobal('scrollY', position.top ?? 0),
    )
    const router = await openPage('/realtime')
    await getButton('启动监测').trigger('click')
    await flushPromises()
    await getButton('立即归档').trigger('click')
    await flushPromises()
    applySnapshot({ ...snapshot, sequence: 3, last_archive: completed })
    await wrapper.get('#archive_time').setValue('04:20')
    await new Promise(requestAnimationFrame)

    // 记录配置页离开时的位置，跟踪同一个归档区的再次定位。
    const section = wrapper.get<HTMLElement>('#archive').element
    vi.stubGlobal('scrollY', 70)
    const focusArchive = vi.fn(() => {
      const previousPosition = window.scrollY
      vi.stubGlobal('scrollY', 420)
      return previousPosition
    })
    section.scrollIntoView = focusArchive
    await router.push('/realtime')
    await flushPromises()
    expect(window.scrollY).toBe(0)

    // 从弹窗返回时保留输入，归档区定位覆盖页面的滚动恢复。
    await getButton('启动监测').trigger('click')
    await flushPromises()
    await getButton('立即归档').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.fullPath).toBe('/configuration#archive')
    expect(wrapper.get<HTMLInputElement>('#archive_time').element.value).toBe('04:20')
    expect(vi.mocked(api).mock.calls.filter(([path]) => path === '/configuration')).toHaveLength(1)
    await new Promise(requestAnimationFrame)
    expect(focusArchive).toHaveBeenCalledWith({ block: 'center' })
    expect(focusArchive).toHaveReturnedWith(70)
    expect(window.scrollY).toBe(420)

    // 从普通导航返回时沿用页面位置。
    focusArchive.mockClear()
    await router.push('/realtime')
    await router.push('/configuration')
    await flushPromises()
    await new Promise(requestAnimationFrame)
    expect(focusArchive).not.toHaveBeenCalled()
  })

  it.each(['开始', '完成'])('自动归档%s快照清除之前的手动请求错误', async (stage) => {
    applySnapshot({ ...snapshot, sequence: 2, last_archive: completed })
    await openPage('/configuration')
    vi.mocked(api).mockRejectedValueOnce(new ApiError('归档请求失败', 409))
    await getButton('立即归档').trigger('click')
    await flushPromises()
    const section = wrapper.get('#archive')
    expect(section.text()).toContain('归档请求失败')

    // 无关快照及过期的开始事件均保留当前错误。
    applySnapshot({ ...snapshot, sequence: 3, last_archive: { ...completed } })
    applySnapshot({ ...snapshot, sequence: 2, archiving: true })
    await nextTick()
    expect(section.text()).toContain('归档请求失败')

    // 自动任务可能先推送开始状态，也可能在重新连接时直接带回结果。
    applySnapshot({
      ...snapshot,
      sequence: 4,
      archiving: stage === '开始',
      last_archive: stage === '开始' ? completed : automaticResult,
    })
    await nextTick()
    expect(section.text()).not.toContain('归档请求失败')
  })

  it('手动请求的错误响应晚于自动归档结果时，保留新结果', async () => {
    await openPage('/configuration')
    let rejectRequest!: (error: Error) => void
    vi.mocked(api).mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          rejectRequest = reject
        }),
    )
    await getButton('立即归档').trigger('click')

    // 先收到自动任务的完成快照，再收到手动请求的拒绝响应。
    applySnapshot({ ...snapshot, sequence: 2, last_archive: automaticResult })
    rejectRequest(new ApiError('正在归档，请稍候。', 409))
    await flushPromises()
    expect(wrapper.get('#archive').text()).toContain(automaticResult.message)
    expect(wrapper.get('#archive').text()).not.toContain('正在归档，请稍候。')
  })

  it('显示重启恢复的上次结果，监测中禁用手动归档，完成空检查后给出提示', async () => {
    applySnapshot({
      ...snapshot,
      running: true,
      status: 'running',
      last_archive: { ...completed, trigger: 'auto' },
    })
    await openPage('/configuration')
    expect(wrapper.get('#archive').text()).toContain('自动')
    expect(wrapper.get('#archive').text()).toContain(completed.message)
    expect(getButton('立即归档').attributes('disabled')).toBeDefined()
    expect(getButton('打开目录').attributes('disabled')).toBeUndefined()
    await getButton('打开目录').trigger('click')
    await flushPromises()
    expect(api).toHaveBeenCalledWith('/configuration/archive-directory')
    expect(wrapper.text()).toContain('归档目录：/现场/archive')

    // 停止监测后可在配置页独立触发。
    applySnapshot({ ...snapshot, sequence: 2 })
    await nextTick()
    await getButton('立即归档').trigger('click')
    await flushPromises()
    expect(getButton('正在归档').attributes('aria-busy')).toBe('true')
    const empty = { ...completed, status: 'empty' as const, message: '当前没有可归档的整月记录。' }
    applySnapshot({ ...snapshot, sequence: 3, last_archive: empty })
    await nextTick()
    expect(wrapper.get('#archive').text()).toContain(empty.message)
  })
})
