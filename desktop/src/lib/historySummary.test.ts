import { describe, expect, it } from 'vitest'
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
