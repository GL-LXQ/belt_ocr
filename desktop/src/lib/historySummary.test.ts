import { describe, expect, it } from 'vitest'
import { createHistorySearch } from './historySearch'
import { buildDetailOcrGroups, buildRecordSummary, getMachineToneIndex } from './historySummary'
import type { CycleRecord } from './types'

function createRecord(overrides: Partial<CycleRecord> = {}): CycleRecord {
  return {
    cycle_id: 'cycle-1',
    machine_id: '1',
    machine_name: '机器一',
    start_time: '2026-11-23T10:00:00Z',
    finish_time: '2026-11-23T10:00:05Z',
    recognized_lines: ['BANDO6PK1180EPDM', '26112301', '26112302', '731', '14'],
    recognized_items: [
      { category: 'long', text: 'BANDO6PK1180EPDM' },
      { category: '8', text: '26112301' },
      { category: '8', text: '26112302' },
      { category: '3', text: '731' },
      { category: '2', text: '14' },
    ],
    final_frequency_hz: 52.6,
    evidence_directory: '/tmp/evidence',
    needs_review: false,
    review_reason: null,
    reviewed_at: null,
    reviewed_lines: null,
    reviewed_items: null,
    ...overrides,
  }
}

describe('historySummary 历史摘要与详情分槽', () => {
  it('将完整四段位记录整理为结构化摘要且无缺失标签', () => {
    const summary = buildRecordSummary(createRecord())
    expect(summary).toMatchObject({
      mode: 'slots',
      longText: 'BANDO6PK1180EPDM',
      code3: '731',
      code2: '14',
      serials: ['26112301', '26112302'],
      missingLabels: [],
    })
  })

  it('待复核记录缺少槽位时标注最多两个缺失提醒', () => {
    const summary = buildRecordSummary(
      createRecord({
        needs_review: true,
        recognized_lines: ['MITSUBOSHI5PK1420', '26112311'],
        recognized_items: [
          { category: 'long', text: 'MITSUBOSHI5PK1420' },
          { category: '8', text: '26112311' },
        ],
      }),
    )
    expect(summary.mode).toBe('slots')
    expect(summary.missingLabels).toEqual(['缺3位', '缺2位'])
  })

  it('模型已预审记录优先展示预审建议，仅在搜中原 OCR 时返回命中提示', () => {
    const suggested = createRecord({
      needs_review: true,
      recognized_lines: ['ORIGINALB01', '7000001A'],
      recognized_items: [
        { category: 'long', text: 'ORIGINALB01' },
        { category: '8', text: '7000001A' },
      ],
      model_review_suggestion: {
        revision: 'rev-1',
        model_id: 'mock',
        items: [
          { category: 'long', text: 'ACCEPTSEVENTH' },
          { category: '8', text: '7000007B' },
        ],
        retained_filenames: ['7.bmp'],
      },
    })
    const idleSummary = buildRecordSummary(suggested)
    expect(idleSummary).toMatchObject({
      mode: 'slots',
      longText: 'ACCEPTSEVENTH',
      displaySerial: '7000007B',
      highlightSearch: false,
      originalSearchHit: null,
      tooltip: '模拟预审：ACCEPTSEVENTH · 7000007B\n原 OCR：ORIGINALB01 · 7000001A',
    })

    const search = createHistorySearch({
      text_query: '',
      text_length: '',
      additional_text_conditions: [{ length: '8', text: '00001a' }],
    })
    const hitSummary = buildRecordSummary(suggested, search)
    expect(hitSummary.originalSearchHit?.segments).toEqual([
      { text: 'ORIGINALB01', matched: false },
      { text: ' · ', matched: false },
      { text: '70', matched: false },
      { text: '00001A', matched: true },
    ])
  })

  it('非标准纯文本回退为单行摘要，空结果返回 empty 模式', () => {
    const plain = buildRecordSummary(
      createRecord({
        recognized_items: undefined,
        recognized_lines: ['原始记录'],
        needs_review: true,
      }),
    )
    expect(plain.mode).toBe('plain')
    expect(plain.plainText).toBe('原始记录')

    const empty = buildRecordSummary(
      createRecord({
        recognized_items: [],
        recognized_lines: [],
      }),
    )
    expect(empty.mode).toBe('empty')
    expect(empty.plainText).toBe('--')
  })

  it('正常记录事后改字或全清空文字时，按最新人工结果展示摘要', () => {
    const edited = buildRecordSummary(
      createRecord({
        needs_review: false,
        reviewed_at: null,
        reviewed_lines: ['UPDATEDLONG01', '777'],
        reviewed_items: [
          { category: 'long', text: 'UPDATEDLONG01' },
          { category: '3', text: '777' },
        ],
      }),
    )
    expect(edited).toMatchObject({
      mode: 'slots',
      longText: 'UPDATEDLONG01',
      code3: '777',
      code2: '',
      serials: [],
      missingLabels: [],
    })

    const cleared = buildRecordSummary(
      createRecord({
        needs_review: false,
        reviewed_at: null,
        reviewed_lines: [],
        reviewed_items: [],
      }),
    )
    expect(cleared.mode).toBe('empty')
    expect(cleared.plainText).toBe('--')
  })

  it('详情分槽可补齐缺失类别并高亮人工修改的条目', () => {
    const original = buildDetailOcrGroups(
      ['BANDO6PK1180EPDM', '26112301', '731'],
      [
        { category: 'long', text: 'BANDO6PK1180EPDM' },
        { category: '8', text: '26112301' },
        { category: '3', text: '731' },
      ],
      { includeMissing: true },
    )
    expect(original.map((group) => [group.badge, group.entries[0]?.text, group.entries[0]?.missing])).toEqual([
      ['>8', 'BANDO6PK1180EPDM', false],
      ['8位', '26112301', false],
      ['3位', '731', false],
      ['2位', '缺失', true],
    ])

    const finalGroups = buildDetailOcrGroups(
      ['BANDO6PK1180EPDM', '26112309', '731', '14'],
      [
        { category: 'long', text: 'BANDO6PK1180EPDM' },
        { category: '8', text: '26112309' },
        { category: '3', text: '731' },
        { category: '2', text: '14' },
      ],
      { includeMissing: false, baselineGroups: original },
    )
    expect(finalGroups.find((group) => group.category === 'long')?.entries[0]?.changed).toBe(false)
    expect(finalGroups.find((group) => group.category === '8')?.entries[0]?.changed).toBe(true)
    expect(finalGroups.find((group) => group.category === '2')?.entries[0]?.changed).toBe(true)
  })

  it('为机台编号生成稳定的色标索引', () => {
    const tone = getMachineToneIndex('1')
    expect(tone).toBeGreaterThanOrEqual(0)
    expect(tone).toBeLessThan(4)
    expect(getMachineToneIndex('1')).toBe(tone)
  })
})

describe('历史文字搜索', () => {
  const textFilters = {
    text_query: '',
    text_length: '',
    additional_text_conditions: [],
  }
  const serials = ['4226152E', '4226153E', '4226154e', '9926154E']

  it.each([
    [
      '115211',
      '11',
      '',
      [
        ['11', true],
        ['52', false],
        ['11', true],
      ],
    ],
    [
      'A1111B',
      '111',
      '',
      [
        ['A', false],
        ['1111', true],
        ['B', false],
      ],
    ],
    [
      '4226154e',
      '2615',
      '154E',
      [
        ['42', false],
        ['26154e', true],
      ],
    ],
    [
      'ßa1B2尾',
      'b2',
      'A1',
      [
        ['ß', false],
        ['a1B2', true],
        ['尾', false],
      ],
    ],
  ] as const)('切分 %s 中的重复、重叠或相邻命中', (text, main, additional, expected) => {
    const search = createHistorySearch({
      ...textFilters,
      text_query: main,
      additional_text_conditions: [{ length: '8', text: additional }],
    })
    expect(search.splitText(text, '8').map((part) => [part.text, part.matched])).toEqual(expected)
  })

  it('不限位数的主条件作用于所有类别，限定位数的主条件和追加条件只作用于本类别', () => {
    const global = createHistorySearch({ ...textFilters, text_query: 'a' })
    const scoped = createHistorySearch({
      ...textFilters,
      text_length: '3',
      text_query: 'a',
      additional_text_conditions: [{ length: '2', text: 'b' }],
    })
    for (const category of ['long', '8', '3', '2', 'plain'] as const) {
      expect(global.splitText('AB', category)).toEqual([
        { text: 'A', matched: true },
        { text: 'B', matched: false },
      ])
      const matches = scoped.splitText('AB', category).filter((part) => part.matched)
      const expected = { long: [], '8': [], '3': ['A'], '2': ['B'], plain: [] }
      expect(matches.map((part) => part.text)).toEqual(expected[category])
    }
  })

  it('优先选择首个命中 8 位专属条件的编号，保留原序和完整提示', () => {
    const record = createRecord({ recognized_lines: serials, recognized_items: undefined })
    const main = { ...textFilters, text_query: '2615' }
    const search = createHistorySearch({
      ...main,
      additional_text_conditions: [{ length: '8', text: '154E' }],
    })
    expect(buildRecordSummary(record, search)).toMatchObject({
      displaySerial: '4226154e',
      serials,
      tooltip: serials.join('\n'),
    })
    expect(createHistorySearch({ ...main, text_query: '154e' }).selectSerial(serials)).toBe(
      serials[2],
    )
    expect(
      createHistorySearch({ ...main, text_length: '8', text_query: '154e' }).selectSerial(serials),
    ).toBe(serials[2])
  })

  it('空条件、其他类别和未命中的 8 位专属条件都保留第一条编号', () => {
    const lengthOnly = createHistorySearch({
      ...textFilters,
      text_length: '3',
      additional_text_conditions: [{ length: '8', text: '' }],
    })
    expect(lengthOnly.splitText('123', '3')).toEqual([{ text: '123', matched: false }])
    expect(lengthOnly.splitText('', '8')).toEqual([{ text: '', matched: false }])
    expect(lengthOnly.selectSerial(serials)).toBe(serials[0])

    const other = createHistorySearch({ ...textFilters, text_query: '154', text_length: 'long' })
    expect(other.selectSerial(serials)).toBe(serials[0])
    const noSerialHit = createHistorySearch({
      ...textFilters,
      text_query: '154',
      additional_text_conditions: [{ length: '8', text: '999' }],
    })
    expect(noSerialHit.selectSerial(serials)).toBe(serials[0])
  })

  it('完整编号同时命中长文本中的相同片段，高亮保留原文大小写', () => {
    const search = createHistorySearch({
      ...textFilters,
      text_query: '4226154E',
    })
    expect(search.selectSerial(serials)).toBe(serials[2])
    expect(search.splitText(serials[2], '8')).toEqual([{ text: '4226154e', matched: true }])
    expect(search.splitText('X4226154E', 'long')).toEqual([
      { text: 'X', matched: false },
      { text: '4226154E', matched: true },
    ])

    // 人工短编号和正常编号都可能命中，列表优先显示原序中的第一条。
    const scoped = createHistorySearch({
      ...textFilters,
      additional_text_conditions: [{ length: '8', text: '154e' }],
    })
    expect(scoped.selectSerial([...serials, '154E'])).toBe(serials[2])
    expect(scoped.splitText('154E', '8')).toEqual([{ text: '154E', matched: true }])
  })

  it('纯文本先匹配完整条目，再按摘要长度截取命中部分', () => {
    const prefix = 'X'.repeat(55)
    const lines = [`${prefix}aBcDeF`, '备注文字']
    const record = createRecord({ recognized_items: undefined, recognized_lines: lines })
    const search = createHistorySearch({ ...textFilters, text_query: 'abcdef' })
    expect(buildRecordSummary(record, search)).toMatchObject({
      mode: 'plain',
      plainText: `${prefix}aBcD…`,
      plainSegments: [
        { text: prefix, matched: false },
        { text: 'aBcD', matched: true },
        { text: '…', matched: false },
      ],
      tooltip: lines.join('\n'),
    })
  })
})
