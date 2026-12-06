import { effectiveLines, reviewStatus } from './format'
import type { HistorySearch, TextSegment } from './historySearch'
import { splitOcrSlots } from './ocrSlots'
import type { CycleRecord, ReviewItem } from './types'

export type OcrCategoryItem = {
  category: ReviewItem['category'] | null
  text: string
}

export interface OriginalSearchHit {
  text: string
  segments: TextSegment[]
  tooltip: string
}

export interface RecordSummaryView {
  mode: 'empty' | 'slots' | 'plain'
  longText: string
  code3: string
  code2: string
  serials: string[]
  displaySerial: string
  missingLabels: string[]
  plainText: string
  plainSegments: TextSegment[]
  tooltip: string
  highlightSearch: boolean
  originalSearchHit: OriginalSearchHit | null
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

// 获取当前记录最终展示用的带类别条目，正常记录事后改字同样优先采用人工条目。
function getEffectiveItems(record: CycleRecord): OcrCategoryItem[] | null | undefined {
  if (record.reviewed_lines !== null) {
    return record.reviewed_items
  }
  return record.recognized_items
}

// 逐条匹配纯文本，再按列表摘要的两行、60 字符上限截取可见片段。
function buildPlainPreview(lines: string[], search?: HistorySearch): TextSegment[] {
  const previewLines = lines.slice(0, 2)
  const truncated = lines.length > 2 || previewLines.join('；').length > 60
  let remaining = truncated ? 59 : 60
  const preview: TextSegment[] = []

  for (const [index, line] of previewLines.entries()) {
    // 两条文字之间的分隔符单独显示。
    if (index && remaining > 0) {
      preview.push({ text: '；', matched: false })
      remaining -= 1
    }

    // 按完整条目匹配，只写入可见的原文。
    const segments = search?.splitText(line, 'plain') ?? [{ text: line, matched: false }]
    for (const segment of segments) {
      if (!remaining) break
      const text = segment.text.slice(0, remaining).replace(/\n/g, ' ')
      preview.push({ text, matched: segment.matched })
      remaining -= text.length
    }
  }

  // 截短提示始终使用普通文字。
  if (truncated) preview.push({ text: '…', matched: false })
  return preview
}

type SearchCategory = 'long' | '8' | '3' | '2' | 'plain'

// 将条目类别或标准位数文本映射为搜索匹配类别。
function resolveSearchCategory(text: string, category?: string | null): SearchCategory {
  const normalized = normalizeCategory(category)
  if (normalized !== 'other') return normalized
  if (text.length > 8) return 'long'
  if (text.length === 8) return '8'
  if (text.length === 3) return '3'
  if (text.length === 2) return '2'
  return 'plain'
}

// 仅在模型已预审且主动文字搜索命中原 OCR 时返回命中提示，平时保持单行。
function buildOriginalSearchHit(
  lines: string[],
  items: OcrCategoryItem[] | null | undefined,
  search?: HistorySearch,
): OriginalSearchHit | null {
  if (!search) return null
  const entries =
    items && items.length > 0
      ? items
          .map((item) => {
            const text = item.text.trim()
            return { text, category: resolveSearchCategory(text, item.category) }
          })
          .filter((entry) => Boolean(entry.text))
      : lines
          .map((line) => {
            const text = line.trim()
            return { text, category: resolveSearchCategory(text) }
          })
          .filter((entry) => Boolean(entry.text))

  if (!entries.length) return null
  const segments: TextSegment[] = []
  let hasMatch = false
  for (const [index, entry] of entries.entries()) {
    if (index > 0) segments.push({ text: ' · ', matched: false })
    const itemSegments = search.splitText(entry.text, entry.category)
    if (itemSegments.some((segment) => segment.matched)) hasMatch = true
    segments.push(...itemSegments)
  }
  if (!hasMatch) return null
  const text = entries.map((entry) => entry.text).join(' · ')
  return { text, segments, tooltip: `原 OCR：${text}` }
}

// 生成模型已预审记录的悬停说明，保留模型建议与原 OCR 对照。
function buildSuggestionTooltip(
  modelId: string,
  suggestionLines: string[],
  originalLines: string[],
): string {
  const label = modelId === 'mock' ? '模拟预审' : '模型预审'
  const suggestionText = suggestionLines.join(' · ') || '--'
  const cleanedOriginal = originalLines.map((line) => line.trim()).filter(Boolean)
  const sameAsOriginal =
    cleanedOriginal.length === suggestionLines.length &&
    cleanedOriginal.every((line, index) => line === suggestionLines[index])
  if (sameAsOriginal) return `${label}：${suggestionText}`
  const originalText = cleanedOriginal.length ? cleanedOriginal.join(' · ') : '无'
  return `${label}：${suggestionText}\n原 OCR：${originalText}`
}

/**
 * 将周期记录整理为历史表格展示数据；模型已预审时优先展示模型建议。
 * Args:
 *   record: 当前周期记录。
 *   search: 已提交的文字搜索条件。
 * Returns:
 *   RecordSummaryView // 空状态、分槽数据或纯文本回退结果
 */
export function buildRecordSummary(record: CycleRecord, search?: HistorySearch): RecordSummaryView {
  const originalLines = effectiveLines(record)
  const originalItems = getEffectiveItems(record)
  const isPending = reviewStatus(record) === 'pending'
  const suggestion = isPending ? (record.model_review_suggestion ?? null) : null
  const lines = suggestion
    ? suggestion.items.map((item) => item.text.trim()).filter(Boolean)
    : originalLines
  const items = suggestion ? suggestion.items : originalItems
  const hasCategorizedItems = Boolean(
    items && items.some((item) => item.category && item.text.trim()),
  )
  const mainSearch = suggestion ? undefined : search

  // 准备空摘要和悬停时显示的完整文字。
  const summary: RecordSummaryView = {
    mode: 'empty',
    longText: '',
    code3: '',
    code2: '',
    serials: [],
    displaySerial: '',
    missingLabels: [],
    plainText: '--',
    plainSegments: [],
    tooltip: suggestion
      ? buildSuggestionTooltip(suggestion.model_id, lines, originalLines)
      : lines.join('\n'),
    highlightSearch: !suggestion,
    originalSearchHit: suggestion
      ? buildOriginalSearchHit(originalLines, originalItems, search)
      : null,
  }
  if (!lines.length && !hasCategorizedItems) return summary

  // 存在结构化类别，或全部文本满足标准位数规则时使用分槽摘要。
  const canUseSlotView = hasCategorizedItems || lines.every((line) => isStandardSlotText(line))
  if (canUseSlotView) {
    const slots = splitOcrSlots(lines, items)
    const missingLabels: string[] = []
    if (isPending && !suggestion) {
      if (!slots.longText) missingLabels.push('缺>8位')
      if (!slots.serials.length) missingLabels.push('缺8位')
      if (!slots.code3) missingLabels.push('缺3位')
      if (!slots.code2) missingLabels.push('缺2位')
    }
    return {
      ...summary,
      ...slots,
      mode: 'slots',
      displaySerial: mainSearch?.selectSerial(slots.serials) ?? slots.serials[0] ?? '',
      missingLabels: missingLabels.slice(0, 2),
      plainText: '',
    }
  }

  // 用逐行匹配后的片段组成纯文本摘要。
  const plainSegments = buildPlainPreview(lines, mainSearch)
  return {
    ...summary,
    mode: 'plain',
    plainText: plainSegments.map((segment) => segment.text).join(''),
    plainSegments,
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
