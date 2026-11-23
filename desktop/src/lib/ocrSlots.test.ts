import { describe, expect, it } from 'vitest'
import {
  computeCycleDurationSec,
  isCycleInProgress,
  isCycleTextFinalized,
  resolveDisplayOcrSlots,
  resolveStagePipes,
  splitOcrSlots,
} from './ocrSlots'
import type { CycleRecord, RuntimeCycle } from './types'

/**
 * 构造用于槽位和阶段测试的实时周期对象。
 * Args:
 *   overrides: 覆盖的字段。
 * Returns: RuntimeCycle
 */
function createCycle(overrides: Partial<RuntimeCycle> = {}): RuntimeCycle {
  return {
    machine_id: '1',
    cycle_id: 'cycle-100',
    state: 'COMMITTED',
    onsite_phase_closed: true,
    stages: {
      cycle_start: 'success',
      image_capture: 'success',
      frequency_collection: 'success',
      character_recognition: 'success',
      evidence_storage: 'success',
    },
    recognized_lines: [],
    final_frequency_hz: 118.4,
    start_time: '2026-11-23T08:00:00.000Z',
    finish_time: '2026-11-23T08:00:03.250Z',
    errors: [],
    ...overrides,
  }
}

describe('splitOcrSlots', () => {
  it('按类别条目精准填入左三右四槽位并保留全部 8 位流水码', () => {
    const slots = splitOcrSlots([], [
      { category: 'long', text: 'GT4-1520-8M-30' },
      { category: '3', text: 'B09' },
      { category: '2', text: '17' },
      { category: '8', text: '26080101' },
      { category: '8', text: '26080102' },
      { category: '8', text: '26080103' },
      { category: '8', text: '26080104' },
      { category: '8', text: '26080105' },
    ])

    expect(slots).toEqual({
      longText: 'GT4-1520-8M-30',
      code3: 'B09',
      code2: '17',
      serials: ['26080101', '26080102', '26080103', '26080104', '26080105'],
    })
  })

  it('无类别标记时按字符长度归类并兼容 >8 类别名', () => {
    const fromLines = splitOcrSlots(['ABCDEFGHIJKLMNOPQRST', '1234567A', '1234568A', '123', '45'])
    expect(fromLines).toEqual({
      longText: 'ABCDEFGHIJKLMNOPQRST',
      code3: '123',
      code2: '45',
      serials: ['1234567A', '1234568A'],
    })

    const fromAlias = splitOcrSlots([], [{ category: '>8', text: 'BELT-SPEC-999' }])
    expect(fromAlias.longText).toBe('BELT-SPEC-999')
  })
})

describe('周期文字最终确定与进行中判断', () => {
  it('RUNNING 且字符识别未完成时判定为进行中且文字未确定', () => {
    const runningCycle = createCycle({
      state: 'RUNNING',
      stages: {
        cycle_start: 'success',
        image_capture: 'running',
        frequency_collection: 'running',
      },
    })

    expect(isCycleInProgress(runningCycle)).toBe(true)
    expect(isCycleTextFinalized(runningCycle)).toBe(false)
  })

  it('字符识别成功或周期 COMMITTED 后判定为文字已最终确定', () => {
    const ocrDoneCycle = createCycle({
      state: 'SAVING_RESULT',
      stages: {
        cycle_start: 'success',
        image_capture: 'success',
        character_recognition: 'success',
        evidence_storage: 'running',
      },
    })

    expect(isCycleInProgress(ocrDoneCycle)).toBe(false)
    expect(isCycleTextFinalized(ocrDoneCycle)).toBe(true)
    expect(isCycleTextFinalized(createCycle({ state: 'COMMITTED', stages: {} }))).toBe(true)
  })
})

describe('computeCycleDurationSec 与 resolveDisplayOcrSlots', () => {
  it('正确计算周期耗时并在时间异常时返回 null', () => {
    expect(
      computeCycleDurationSec('2026-11-23T08:00:00.000Z', '2026-11-23T08:00:03.250Z'),
    ).toBeCloseTo(3.25)
    expect(
      computeCycleDurationSec('2026-11-23T08:00:05.000Z', '2026-11-23T08:00:01.000Z'),
    ).toBeNull()
    expect(computeCycleDurationSec(null, null)).toBeNull()
  })

  it('当前周期与最近入库记录匹配时优先采用已复核条目', () => {
    const cycle = createCycle({
      cycle_id: 'cycle-100',
      recognized_lines: ['RAW-LONG-TEXT'],
    })
    const latestRecord: CycleRecord = {
      cycle_id: 'cycle-100',
      machine_id: '1',
      machine_name: '一号机',
      start_time: '2026-11-23T08:00:00.000Z',
      finish_time: '2026-11-23T08:00:03.250Z',
      final_frequency_hz: 118.4,
      recognized_lines: ['RAW-LONG-TEXT'],
      evidence_directory: '',
      reviewed_lines: ['REVIEWED-LONG-TEXT', 'C12', '09', '88776655'],
      reviewed_items: [
        { category: 'long', text: 'REVIEWED-LONG-TEXT' },
        { category: '3', text: 'C12' },
        { category: '2', text: '09' },
        { category: '8', text: '88776655' },
      ],
      needs_review: false,
      review_reason: '',
      reviewed_at: '2026-11-23T08:01:00.000Z',
    }

    expect(resolveDisplayOcrSlots(cycle, latestRecord)).toEqual({
      longText: 'REVIEWED-LONG-TEXT',
      code3: 'C12',
      code2: '09',
      serials: ['88776655'],
    })
  })
})

describe('resolveStagePipes', () => {
  it('按五阶段状态和复核/故障状态映射导光段颜色', () => {
    expect(resolveStagePipes(undefined, true, false)).toEqual([
      'fault',
      'idle',
      'idle',
      'idle',
      'idle',
    ])

    expect(
      resolveStagePipes(
        createCycle({
          stages: {
            cycle_start: 'success',
            image_capture: 'success',
            frequency_collection: 'running',
            character_recognition: 'failed',
          },
        }),
        false,
        false,
      ),
    ).toEqual(['done', 'done', 'live', 'fault', 'idle'])

    expect(resolveStagePipes(createCycle(), false, true)).toEqual([
      'done',
      'done',
      'amber',
      'amber',
      'done',
    ])
  })
})
