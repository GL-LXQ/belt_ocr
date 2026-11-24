import { effectiveLines, reviewStatus } from './format'
import { splitOcrSlots } from './ocrSlots'
import type { CycleRecord, ReviewItem } from './types'

export type OcrCategoryItem = {
  category: ReviewItem['category'] | null
  text: string
}

export interface RecordSummaryView {
  mode: 'empty' | 'slots' | 'plain'
  longText: string
  code3: string
  code2: string
  serials: string[]
  missingLabels: string[]
  plainText: string
  tooltip: string
}

export interface DetailOcrEntry {
  text: string
  missing: boolean
  changed: boolean
}

export interface DetailOcrGroup {
  category: 'long' | '8' | '3' | '2' | 'other'
  badge: string
  entries: DetailOcrEntry[]
}

const ORDERED_CATEGORIES = [
  { key: 'long', badge: '>8' },
  { key: '8', badge: '8位' },
  { key: '3', badge: '3位' },
  { key: '2', badge: '2位' },
] as const

// 将类别标识统一为 long、8、3、2 或 other。
function normalizeCategory(category: string | null | undefined): DetailOcrGroup['category'] {
  if (category === 'long' || category === '>8') return 'long'
  if (category === '8' || category === '3' || category === '2') return category
  return 'other'
}

// 判断单行纯文字是否符合标准皮带四段位长度。
function isStandardSlotText(line: string): boolean {
  const trimmed = line.trim()
  if (!trimmed || trimmed.includes('\n')) return false
  return trimmed.length > 8 || trimmed.length === 8 || trimmed.length === 3 || trimmed.length === 2
}

// 获取当前记录最终展示用的带类别条目。
function getEffectiveItems(record: CycleRecord): OcrCategoryItem[] | null | undefined {
  if (record.reviewed_at) {
    return record.reviewed_lines === null ? record.recognized_items : record.reviewed_items
  }
  return record.recognized_items
}

/**
 * 将周期记录整理为历史表格单行结构化摘要。
 * Args:
 *   record: 当前周期记录。
 * Returns:
 *   RecordSummaryView // 空状态、分槽胶囊结构或纯文本回退摘要
 */
export function buildRecordSummary(record: CycleRecord): RecordSummaryView {
  const lines = effectiveLines(record)
  const tooltip = lines.join('\n')
  const items = getEffectiveItems(record)
  const hasCategorizedItems = Boolean(items && items.some((item) => item.category && item.text.trim()))

  // 没有最终文字时返回空摘要。
  if (!lines.length && !hasCategorizedItems) {
    return {
      mode: 'empty',
      longText: '',
      code3: '',
      code2: '',
      serials: [],
      missingLabels: [],
      plainText: '--',
      tooltip,
    }
  }

  // 存在结构化类别，或全部文本满足标准位数规则时使用分槽摘要。
  const canUseSlotView = hasCategorizedItems || lines.every((line) => isStandardSlotText(line))
  if (canUseSlotView) {
    const slots = splitOcrSlots(lines, items)
    const missingLabels: string[] = []
    if (reviewStatus(record) === 'pending') {
      if (!slots.longText) missingLabels.push('缺>8位')
      if (!slots.serials.length) missingLabels.push('缺8位')
      if (!slots.code3) missingLabels.push('缺3位')
      if (!slots.code2) missingLabels.push('缺2位')
    }
    return {
      mode: 'slots',
      longText: slots.longText,
      code3: slots.code3,
      code2: slots.code2,
      serials: slots.serials,
      missingLabels: missingLabels.slice(0, 2),
      plainText: '',
      tooltip,
    }
  }

  // 非标准纯文本沿用双行摘要拼接并控制最大宽度。
  const joined = lines
    .slice(0, 2)
    .map((line) => line.replace(/\n/g, ' '))
    .join('；')
  const plainText = lines.length > 2 || joined.length > 60 ? `${joined.slice(0, 59)}…` : joined
  return {
    mode: 'plain',
    longText: '',
    code3: '',
    code2: '',
    serials: [],
    missingLabels: [],
    plainText,
    tooltip,
  }
}

/**
 * 将详情页 OCR 原文或人工最终结果整理为按类别分组的只读视图。
 * Args:
 *   lines: 纯字符串文字列表。
 *   items: 后端返回的带类别条目列表。
 *   options: includeMissing 是否补齐缺失槽位；baselineGroups 用于对比差异的原始分组。
 * Returns:
 *   DetailOcrGroup[] // 按 >8、8位、3位、2位 及其他顺序排列的展示分组
 */
export function buildDetailOcrGroups(
  lines: string[],
  items?: OcrCategoryItem[] | null,
  options: {
    includeMissing?: boolean
    baselineGroups?: DetailOcrGroup[]
  } = {},
): DetailOcrGroup[] {
  const { includeMissing = false, baselineGroups } = options

  // 整理原始分组映射，用于高亮人工修改或新增的条目。
  const baselineByCategory = new Map<DetailOcrGroup['category'], Set<string>>()
  if (baselineGroups) {
    for (const group of baselineGroups) {
      const texts = new Set(group.entries.filter((entry) => !entry.missing).map((entry) => entry.text))
      baselineByCategory.set(group.category, texts)
    }
  }

  // 判断当前条目相对原始 OCR 是否发生变更。
  const isEntryChanged = (category: DetailOcrGroup['category'], text: string) => {
    if (!baselineGroups) return false
    const baselineTexts = baselineByCategory.get(category)
    return !baselineTexts || !baselineTexts.has(text)
  }

  // 兼容旧接口无类别字段但有纯文字的场景，保留原始顺序不伪造类别。
  if (!items && lines.length > 0) {
    return [
      {
        category: 'other',
        badge: '',
        entries: lines.map((text) => ({
          text,
          missing: false,
          changed: isEntryChanged('other', text),
        })),
      },
    ]
  }

  // 按标准类别整理条目，必要时为空类别补齐缺失提示。
  const normalizedItems = (items ?? []).map((item) => ({
    category: normalizeCategory(item.category),
    text: item.text,
  }))
  const groups: DetailOcrGroup[] = []

  for (const { key, badge } of ORDERED_CATEGORIES) {
    const matches = normalizedItems.filter((item) => item.category === key)
    if (matches.length > 0) {
      groups.push({
        category: key,
        badge,
        entries: matches.map((item) => ({
          text: item.text,
          missing: false,
          changed: isEntryChanged(key, item.text),
        })),
      })
    } else if (includeMissing) {
      groups.push({
        category: key,
        badge,
        entries: [{ text: '缺失', missing: true, changed: false }],
      })
    }
  }

  // 保留无类别文字并接在四个标准槽位后面。
  const uncategorized = normalizedItems.filter((item) => item.category === 'other')
  if (uncategorized.length > 0) {
    groups.push({
      category: 'other',
      badge: '',
      entries: uncategorized.map((item) => ({
        text: item.text,
        missing: false,
        changed: isEntryChanged('other', item.text),
      })),
    })
  }

  return groups
}

/**
 * 为不同机台编号计算稳定的实验室视觉色标索引。
 * Args:
 *   machineId: 机台编号字符串。
 * Returns:
 *   number // 0 到 3 之间的色标序号
 */
export function getMachineToneIndex(machineId: string): number {
  let hash = 0
  for (const char of machineId) {
    hash = (hash * 31 + char.charCodeAt(0)) % 4
  }
  return Math.abs(hash)
}
