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
    expect(formatOcrResultText(lines)).toBe('ABCDEFGHIJKLMNOPQRST\n1234568A\n1234567A\n123\n12')
    expect(lines).toEqual(original)
  })
  it('与旧界面一致，只展示四种正式类别', () => {
    expect(formatOcrResultText(['OTHER', 'AB'])).toBe('AB')
  })
})
