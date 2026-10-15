import { describe, expect, it } from 'vitest'
import { formatOcrResultText } from './format'

describe('实时 OCR 文字展示', () => {
  it('空结果显示提示，缺失类别不生成占位行', () => {
    expect(formatOcrResultText([])).toBe('暂无识别结果')
    expect(formatOcrResultText(['123'])).toBe('123')
  })
  it('同类多条保留输入顺序，分类展示不修改后端数组', () => {
    const lines = ['12', '1234568A', '123', 'ABCDEFGHIJKLMNOPQRST', '1234567A']
    const original = [...lines]
    expect(formatOcrResultText(lines)).toBe(lines.join('\n'))
    expect(lines).toEqual(original)
  })
  it('按后端返回顺序展示长文本和其他文字', () => {
    expect(formatOcrResultText(['OTHER', 'AB'])).toBe('OTHER\nAB')
  })
})
