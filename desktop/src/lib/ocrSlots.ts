import type { CycleRecord, ReviewItem, RuntimeCycle } from './types'

export interface OcrSlotData {
  longText: string
  code3: string
  code2: string
  serials: string[]
}

export type PipeState = 'idle' | 'done' | 'live' | 'amber' | 'fault'

export const CYCLE_STAGE_ORDER = [
  'cycle_start',
  'image_capture',
  'frequency_collection',
  'character_recognition',
  'evidence_storage',
] as const

/**
 * 将周期识别结果分槽到左三右四显示结构。
 * Args:
 *   lines: 纯字符串识别行列表。
 *   items: 带类别标记的识别条目列表。
 * Returns:
 *   { longText, code3, code2, serials } // 左三右四分槽结果
 */
export function splitOcrSlots(
  lines: string[] = [],
  items?: { category: ReviewItem['category'] | null; text: string }[] | null,
): OcrSlotData {
  const result: OcrSlotData = {
    longText: '',
    code3: '',
    code2: '',
    serials: [],
  }

  // 优先按后端已分类的条目精准填入各槽位。
  if (items && items.length > 0) {
    const fallbackTexts: string[] = []
    for (const item of items) {
      const text = item.text.trim()
      if (!text) continue
      const category = item.category === '>8' ? 'long' : item.category
      if (category === 'long' && !result.longText) {
        result.longText = text
      } else if (category === '3' && !result.code3) {
        result.code3 = text
      } else if (category === '2' && !result.code2) {
        result.code2 = text
      } else if (category === '8') {
        result.serials.push(text)
      } else {
        fallbackTexts.push(text)
      }
    }
    assignByLength(fallbackTexts, result)
    return result
  }

  // 无类别字段时按字符长度自动归类。
  assignByLength(lines, result)
  return result
}

// 按字符长度将未分类文字分配至各槽位，避免遗漏非标准长度文本。
function assignByLength(lines: string[], target: OcrSlotData) {
  for (const rawLine of lines) {
    const text = rawLine.trim()
    if (!text) continue
    if (text.length > 8 && !target.longText) {
      target.longText = text
    } else if (text.length === 8) {
      target.serials.push(text)
    } else if (text.length === 3 && !target.code3) {
      target.code3 = text
    } else if (text.length === 2 && !target.code2) {
      target.code2 = text
    } else if (!target.longText) {
      target.longText = text
    } else {
      target.serials.push(text)
    }
  }
}

/**
 * 判断周期文字是否已最终确定或完成入库。
 * Args:
 *   cycle: 当前展示的实时周期。
 * Returns:
 *   boolean // 为 true 时允许在仿真皮带和码盘上显示最终文字
 */
export function isCycleTextFinalized(cycle: RuntimeCycle | undefined): boolean {
  if (!cycle) return false
  return cycle.state === 'COMMITTED' || cycle.stages?.character_recognition === 'success'
}

/**
 * 判断周期是否仍处于采集或识别进行中。
 * Args:
 *   cycle: 当前展示的实时周期。
 * Returns:
 *   boolean // 为 true 时显示皮带滚动扫描与进行中占位
 */
export function isCycleInProgress(cycle: RuntimeCycle | undefined): boolean {
  if (!cycle) return false
  return cycle.state === 'RUNNING' && cycle.stages?.character_recognition !== 'success'
}

/**
 * 计算周期耗时（秒），缺少起止时间时返回 null。
 * Args:
 *   startTime: 周期开始时间 ISO 字符串。
 *   finishTime: 周期结束时间 ISO 字符串。
 * Returns:
 *   number | null // 耗时秒数
 */
export function computeCycleDurationSec(
  startTime?: string | null,
  finishTime?: string | null,
): number | null {
  if (!startTime || !finishTime) return null
  const startMs = Date.parse(startTime)
  const finishMs = Date.parse(finishTime)
  if (!Number.isFinite(startMs) || !Number.isFinite(finishMs) || finishMs < startMs) return null
  return (finishMs - startMs) / 1000
}

/**
 * 提取周期记录用于显示的最终文字槽位。
 * Args:
 *   cycle: 当前实时周期。
 *   latestRecord: 该机器最近一条已入库记录。
 * Returns:
 *   OcrSlotData // 优先使用匹配周期的已入库/已复核条目
 */
export function resolveDisplayOcrSlots(
  cycle: RuntimeCycle | undefined,
  latestRecord: CycleRecord | undefined,
): OcrSlotData {
  if (cycle && latestRecord && latestRecord.cycle_id === cycle.cycle_id) {
    const items = latestRecord.reviewed_items ?? latestRecord.recognized_items
    const lines = latestRecord.reviewed_lines ?? latestRecord.recognized_lines
    return splitOcrSlots(lines, items)
  }

  if (cycle) {
    return splitOcrSlots(cycle.recognized_lines)
  }

  if (latestRecord) {
    const items = latestRecord.reviewed_items ?? latestRecord.recognized_items
    const lines = latestRecord.reviewed_lines ?? latestRecord.recognized_lines
    return splitOcrSlots(lines, items)
  }

  return {
    longText: '',
    code3: '',
    code2: '',
    serials: [],
  }
}

/**
 * 将后端五阶段状态映射为底部五段导光条显示状态。
 * Args:
 *   cycle: 当前周期快照。
 *   hasFailure: 机器是否存在故障或相机离线。
 *   needsReview: 本轮是否需要人工复核。
 * Returns:
 *   PipeState[] // 长度为 5 的导光段状态数组
 */
export function resolveStagePipes(
  cycle: RuntimeCycle | undefined,
  hasFailure: boolean,
  needsReview: boolean,
): PipeState[] {
  if (hasFailure) {
    return ['fault', 'idle', 'idle', 'idle', 'idle']
  }

  if (!cycle) {
    return ['idle', 'idle', 'idle', 'idle', 'idle']
  }

  return CYCLE_STAGE_ORDER.map((stageKey) => {
    const status = cycle.stages?.[stageKey]
    if (status === 'failed') return 'fault'
    if (status === 'running') return 'live'
    if (status === 'success') {
      if (needsReview && (stageKey === 'frequency_collection' || stageKey === 'character_recognition')) {
        return 'amber'
      }
      return 'done'
    }
    return 'idle'
  })
}
