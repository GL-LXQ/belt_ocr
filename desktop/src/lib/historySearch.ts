import type { AdditionalTextLength, RecordFilters } from './types'

type TextCategory = AdditionalTextLength | 'plain'
type TextFilters = Pick<
  RecordFilters,
  'text_query' | 'text_length' | 'text_match_mode' | 'additional_text_conditions'
>
type TextRange = { start: number; end: number }
export type TextSegment = { text: string; matched: boolean }

// 按整条相等或字面包含查找命中区间。
function findTextRanges(text: string, terms: string[], exactMatch: boolean): TextRange[] {
  if (!terms.length) return []

  // 只转换可搜索的英文字母，保留纯文本中每个字符的位置。
  const normalizedText = text.replace(/[a-z]+/g, (letters) => letters.toUpperCase())
  if (exactMatch) return terms.includes(normalizedText) ? [{ start: 0, end: text.length }] : []

  // 从命中起点的下一个字符继续找，保留同一词的重叠命中。
  const ranges: TextRange[] = []
  for (const term of terms) {
    let start = normalizedText.indexOf(term)
    while (start !== -1) {
      ranges.push({ start, end: start + term.length })
      start = normalizedText.indexOf(term, start + 1)
    }
  }
  return ranges
}

/**
 * 用已提交的文字条件计算列表和详情的搜索命中。
 * Args: filters: 已生效的主条件、追加条件和匹配方式。
 * Returns: splitText 按类别切分原文，selectSerial 选出列表展示的编号。
 */
export function createHistorySearch(filters: TextFilters) {
  const exactMatch = filters.text_match_mode === 'exact'
  const termsByLength = new Map<string, string>()
  const mainCondition = { length: filters.text_length, text: filters.text_query }

  // 收集非空搜索词，空类别对应不限位数的主条件。
  for (const { length, text } of [mainCondition, ...filters.additional_text_conditions]) {
    if (text) termsByLength.set(length, text.toUpperCase())
  }
  const globalTerm = termsByLength.get('')

  // 同一类别同时接受不限位数的主条件和本类别的条件。
  function splitText(text: string, category: TextCategory): TextSegment[] {
    const terms = [globalTerm, termsByLength.get(category)].filter((term) => term !== undefined)
    const ranges = findTextRanges(text, terms, exactMatch)
    if (!ranges.length) return [{ text, matched: false }]

    // 按起点合并相邻或重叠的命中区间。
    const mergedRanges: TextRange[] = []
    for (const range of ranges.sort((left, right) => left.start - right.start)) {
      const previous = mergedRanges.at(-1)
      if (previous && range.start <= previous.end) {
        previous.end = Math.max(previous.end, range.end)
      } else {
        mergedRanges.push(range)
      }
    }

    // 按合并后的区间切分原文，保留原有大小写。
    const segments: TextSegment[] = []
    let offset = 0
    for (const { start, end } of mergedRanges) {
      if (offset < start) segments.push({ text: text.slice(offset, start), matched: false })
      segments.push({ text: text.slice(start, end), matched: true })
      offset = end
    }
    if (offset < text.length) segments.push({ text: text.slice(offset), matched: false })
    return segments
  }

  // 优先按 8 位专属条件选取第一条命中编号。
  function selectSerial(serials: string[]): string {
    const term = termsByLength.get('8') ?? globalTerm
    if (!term || serials.length < 2) return serials[0] ?? ''
    return (
      serials.find((serial) => findTextRanges(serial, [term], exactMatch).length > 0) ?? serials[0]
    )
  }

  return { splitText, selectSerial }
}

export type HistorySearch = ReturnType<typeof createHistorySearch>
