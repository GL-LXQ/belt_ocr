import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, ref } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { configureApi } from '../lib/api'
import { createRecentDateRange, useRecords } from './useRecords'

let records: ReturnType<typeof useRecords>
let wrapper: VueWrapper
const visible = ref(true)
const requests: URL[] = []

beforeEach(async () => {
  // 记录实际 GET 参数并返回三页记录。
  configureApi('http://localhost')
  requests.length = 0
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: string) => {
      const url = new URL(input)
      requests.push(url)
      const data = url.pathname.endsWith('/machines')
        ? { machines: [] }
        : {
            records: [],
            page: Number(url.searchParams.get('page')),
            total: 60,
            total_pages: 3,
            page_size: 20,
          }
      return new Response(JSON.stringify({ success: true, data }))
    }),
  )

  // 在缓存页面中运行真实筛选和请求逻辑。
  visible.value = true
  const RecordsPage = defineComponent({
    setup() {
      records = useRecords()
      return () => null
    },
  })
  wrapper = mount(
    defineComponent({
      components: { RecordsPage },
      setup: () => ({ visible }),
      template: '<KeepAlive><RecordsPage v-if="visible" /></KeepAlive>',
    }),
  )
  await flushPromises()
})

afterEach(() => {
  wrapper.unmount()
  vi.unstubAllGlobals()
})

describe('历史组合查询参数', () => {
  it.each(['contains', 'exact'])(
    '以 %s 提交全部条件，草稿编辑不影响翻页、刷新和重新激活',
    async (mode) => {
      // 同时提交主文字、追加条件及原有筛选。
      records.filters.value = {
        text_query: '1234567A',
        text_length: '8',
        text_match_mode: mode,
        include_backup_text: true,
        additional_text_conditions: [
          { length: '3', text: '832' },
          { length: 'long', text: 'BATCH2026A' },
        ],
        machine_id: '1',
        review_status: 'pending',
        start_date: '2026-10-01',
        end_date: '2026-10-16',
      }
      await records.search()
      const submitted = requests.at(-1)!.searchParams
      expect(Object.fromEntries(submitted)).toEqual({
        text_query: '1234567A',
        text_length: '8',
        text_match_mode: mode,
        include_backup_text: 'true',
        additional_text_conditions: JSON.stringify([
          { length: '3', text: '832' },
          { length: 'long', text: 'BATCH2026A' },
        ]),
        machine_id: '1',
        review_status: 'pending',
        start_date: '2026-10-01',
        end_date: '2026-10-16',
        page: '1',
        page_size: '20',
      })

      // 直接修改追加对象，检查已应用条件与草稿隔离。
      records.filters.value.include_backup_text = false
      records.filters.value.text_query = '未提交'
      records.filters.value.additional_text_conditions[0]!.text = '999'
      await records.load(2)
      await records.load()
      expect(requests.at(-1)!.searchParams.get('page')).toBe('2')
      expect(requests.at(-1)!.searchParams.get('include_backup_text')).toBe('true')
      expect(requests.at(-1)!.searchParams.get('additional_text_conditions')).toBe(
        submitted.get('additional_text_conditions'),
      )
      expect(records.applied.value.additional_text_conditions[0]!.text).toBe('832')

      // 返回缓存页面时沿用已应用条件和页码。
      visible.value = false
      await flushPromises()
      visible.value = true
      await flushPromises()
      const reactivated = requests.filter((url) => url.pathname.endsWith('/records')).at(-1)!
      expect(Object.fromEntries(reactivated.searchParams)).toEqual({
        ...Object.fromEntries(submitted),
        page: '2',
      })

      // 重置恢复默认近 7 天日期范围并回到第一页。
      records.reset()
      await flushPromises()
      expect(Object.fromEntries(requests.at(-1)!.searchParams)).toEqual({
        ...createRecentDateRange(7),
        text_match_mode: 'contains',
        page: '1',
        page_size: '20',
      })
      expect(records.applied.value.additional_text_conditions).toEqual([])
    },
  )

  it.each([
    ['8', '123456789', 'exact'],
    ['8', '123456789', 'contains'],
    ['3', '1234', 'exact'],
    ['3', '1234', 'contains'],
    ['2', '123', 'exact'],
    ['2', '123', 'contains'],
    ['long', '12345678', 'exact'],
  ] as const)('阻止 %s 位的 %s 使用 %s 查询，保留草稿和结果', async (length, text, mode) => {
    const previousData = records.data.value
    const previousApplied = records.applied.value
    const requestCount = requests.length

    // 主文字与追加文字执行相同的位数检查。
    for (const additional of [false, true]) {
      records.filters.value.text_match_mode = mode
      records.filters.value.text_length = additional ? '' : length
      records.filters.value.text_query = additional ? '' : text
      records.filters.value.additional_text_conditions = additional ? [{ length, text }] : []
      const draft = JSON.stringify(records.filters.value)
      await records.search()
      expect(requests).toHaveLength(requestCount)
      expect(records.filterNotice.value).not.toBe('')
      expect(JSON.stringify(records.filters.value)).toBe(draft)
      expect(records.data.value).toBe(previousData)
      expect(records.applied.value).toBe(previousApplied)
    }
  })

  it.each([
    ['8', '292621', 'exact'],
    ['3', '12', 'exact'],
    ['2', '0', 'exact'],
    ['8', '12345678', 'exact'],
    ['3', '832', 'exact'],
    ['2', 'aB', 'exact'],
    ['long', 'BATCH2026', 'exact'],
    ['long', 'AB', 'contains'],
  ] as const)('接受 %s 位的 %s 使用 %s 查询', async (length, text, mode) => {
    records.filters.value.text_match_mode = mode
    records.filters.value.additional_text_conditions = [{ length, text }]
    await records.search()
    expect(records.filterNotice.value).toBe('')
    expect(JSON.parse(requests.at(-1)!.searchParams.get('additional_text_conditions')!)).toEqual([
      { length, text },
    ])

    // 主筛选同样允许按类别精确查找短文字。
    records.filters.value.additional_text_conditions = []
    records.filters.value.text_length = length
    records.filters.value.text_query = text
    await records.search()
    expect(requests.at(-1)!.searchParams.get('text_length')).toBe(length)
    expect(requests.at(-1)!.searchParams.get('text_query')).toBe(text)
  })

  it('自动去除主搜索框和追加条件中的全部空白并按清洗后文字校验位数', async () => {
    // 含首尾和中间空白的合法文字按清洗后长度校验并提交。
    records.filters.value.text_length = '3'
    records.filters.value.text_query = ' 8\t3 2 '
    records.filters.value.additional_text_conditions = [
      { length: 'long', text: ' VEGA X 6EPJ1152 ' },
      { length: '2', text: '   ' },
    ]
    await records.search()
    expect(records.filterNotice.value).toBe('')
    expect(requests.at(-1)!.searchParams.get('text_query')).toBe('832')
    expect(requests.at(-1)!.searchParams.get('additional_text_conditions')).toBe(
      JSON.stringify([{ length: 'long', text: 'VEGAX6EPJ1152' }]),
    )

    // 纯空白视作未填文字条件，不触发跨月无字重查按钮。
    records.filters.value.text_length = ''
    records.filters.value.text_query = ' \t '
    records.filters.value.additional_text_conditions = [{ length: '8', text: '  ' }]
    await records.search()
    expect(records.filterNotice.value).toBe('')
    expect(requests.at(-1)!.searchParams.get('text_query')).toBeNull()
    expect(requests.at(-1)!.searchParams.get('additional_text_conditions')).toBeNull()
    records.data.value = { records: [], total: 0, total_pages: 1, page: 1, page_size: 20 }
    expect(records.canSearchAllDates.value).toBe(false)

    // 精确匹配 >8 位按去空白后的实际字符数拦截。
    const requestCount = requests.length
    records.filters.value.text_match_mode = 'exact'
    records.filters.value.text_length = 'long'
    records.filters.value.text_query = 'A B C D E'
    records.filters.value.additional_text_conditions = []
    await records.search()
    expect(requests).toHaveLength(requestCount)
    expect(records.filterNotice.value).toBe('>8 位文字精确匹配时，文字长度必须大于 8 位。')
  })

  it.each(['4226152-E', ' 4226152-E ', '2449/8/', '中文', '😀AB'])(
    '拒绝包含非字母数字的查询文字 %s，保留草稿并不发请求',
    async (invalidText) => {
      const requestCount = requests.length

      // 主搜索框拒绝非法字符。
      records.filters.value.text_query = invalidText
      records.filters.value.additional_text_conditions = []
      await records.search()
      expect(requests).toHaveLength(requestCount)
      expect(records.filterNotice.value).toBe('搜索文字仅支持英文字母和数字。')
      expect(records.filters.value.text_query).toBe(invalidText)

      // 追加文字条件同样拒绝非法字符。
      records.filters.value.text_query = ''
      records.filters.value.additional_text_conditions = [{ length: '8', text: invalidText }]
      await records.search()
      expect(requests).toHaveLength(requestCount)
      expect(records.filterNotice.value).toBe('8 位文字仅支持英文字母和数字。')
      expect(records.filters.value.additional_text_conditions[0]!.text).toBe(invalidText)
    },
  )

  it('首次挂载默认查询近 7 天记录', () => {
    const initialRequest = requests.find((url) => url.pathname.endsWith('/records'))!
    const expectedRange = createRecentDateRange(7)
    expect(initialRequest.searchParams.get('start_date')).toBe(expectedRange.start_date)
    expect(initialRequest.searchParams.get('end_date')).toBe(expectedRange.end_date)
    expect(records.filters.value.start_date).toBe(expectedRange.start_date)
    expect(records.filters.value.end_date).toBe(expectedRange.end_date)
  })

  it('只带有效追加文字时也可跨月重查，保留原筛选和未提交草稿', async () => {
    records.filters.value.text_length = '8'
    records.filters.value.machine_id = '2'
    records.filters.value.additional_text_conditions = [{ length: '3', text: '' }]
    await records.search()
    records.data.value = { records: [], total: 0, total_pages: 1, page: 1, page_size: 20 }
    expect(records.canSearchAllDates.value).toBe(false)

    records.filters.value.additional_text_conditions = [{ length: '3', text: '832' }]
    await records.search()
    records.data.value = { records: [], total: 0, total_pages: 1, page: 1, page_size: 20 }
    expect(records.canSearchAllDates.value).toBe(true)
    records.filters.value.text_query = 'DRAFT'
    await records.searchAllDates()
    expect(Object.fromEntries(requests.at(-1)!.searchParams)).toEqual({
      text_match_mode: 'contains', text_length: '8', machine_id: '2',
      additional_text_conditions: JSON.stringify([{ length: '3', text: '832' }]),
      page: '1', page_size: '20',
    })
    expect(records.filters.value.text_query).toBe('DRAFT')
    expect(records.canSearchAllDates.value).toBe(false)
  })

  it('记录减少跨过末页时立即用原筛选重读新的末页', async () => {
    const pages: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      const params = new URL(input).searchParams
      pages.push(params.get('page')!)
      return new Response(JSON.stringify({ success: true, data: {
        records: [], page: Number(params.get('page')), page_size: 20, total: 23, total_pages: 2,
      } }))
    }))
    await records.load(3)
    expect(pages).toEqual(['3', '2'])
    expect(records.page.value).toBe(2)
    expect(records.data.value?.total).toBe(23)
    expect(records.stale.value).toBe(false)
  })

  it('忽略空字符串追加条件，主位数仍可单独提交', async () => {
    records.filters.value.text_query = ''
    records.filters.value.text_length = '8'
    records.filters.value.additional_text_conditions = [{ length: '3', text: '' }]
    await records.search()
    expect(Object.fromEntries(requests.at(-1)!.searchParams)).toEqual({
      ...createRecentDateRange(7),
      text_match_mode: 'contains',
      text_length: '8',
      page: '1',
      page_size: '20',
    })
    expect(records.applied.value.additional_text_conditions).toEqual([])
    expect(records.applied.value.text_query).toBe('')
    expect(records.filters.value.additional_text_conditions).toHaveLength(1)
  })

  it('读取路由携带的 review_status 与 machine_id 参数自动筛选，切换状态时清理旧参数', async () => {
    const router = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/history', component: { template: '<div />' } }],
    })
    await router.push({ path: '/history', query: { review_status: 'pending', machine_id: '2' } })
    await router.isReady()

    let routedRecords!: ReturnType<typeof useRecords>
    const RoutedHost = defineComponent({
      setup() {
        routedRecords = useRecords()
        return () => null
      },
    })
    const routedWrapper = mount(RoutedHost, {
      global: { plugins: [router] },
    })
    await flushPromises()

    const latest = requests.filter((url) => url.pathname.endsWith('/records')).at(-1)!
    expect(latest.searchParams.get('review_status')).toBe('pending')
    expect(latest.searchParams.get('machine_id')).toBe('2')
    expect(latest.searchParams.has('start_date')).toBe(false)
    expect(latest.searchParams.has('end_date')).toBe(false)
    expect(routedRecords.applied.value.review_status).toBe('pending')

    await routedRecords.selectReviewStatus('')
    await flushPromises()
    const afterQuickSwitch = requests.filter((url) => url.pathname.endsWith('/records')).at(-1)!
    expect(afterQuickSwitch.searchParams.has('review_status')).toBe(false)
    expect(router.currentRoute.value.query.review_status).toBeUndefined()

    routedWrapper.unmount()
  })
})
