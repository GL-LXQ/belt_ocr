import { describe, expect, it } from 'vitest'
import { formatCategorizedLines, formatEventType, formatOcrDetailText, formatOcrResultText } from './format'
import { RuntimeEventType } from './types'

describe('异常事件类型', () => {
  it('已知类型显示中文和原始标识，旧设备的未知类型保留原文', () => {
    expect(formatEventType(RuntimeEventType.CAPTURE_FAILED)).toBe('相机采集失败 (CaptureFailed)')
    expect(formatEventType(RuntimeEventType.CAPTURE_SETTINGS_FAILED)).toBe('拍摄参数设置失败 (CaptureSettingsFailed)')
    expect(formatEventType('LegacyEvent' as RuntimeEventType)).toBe('LegacyEvent')
  })
})

describe('周期详情 OCR 缺失提示', () => {
  it('补齐缺失类别，同类多条保留顺序，不修改原数据', () => {
    const items = [
      { category: '8', text: '1234567A' },
      { category: '8', text: '1234567B' },
      { category: '>8', text: 'BATCH20261016' },
      { category: null, text: 'OTHER' },
    ]
    const original = structuredClone(items)
    expect(formatOcrDetailText([], items)).toBe(
      '>8：BATCH20261016\n8位：1234567A\n8位：1234567B\n3位：缺失\n2位：缺失\nOTHER',
    )
    expect(items).toEqual(original)
  })

  it('空 OCR 显示四类缺失，旧接口的无类别文字不猜类别', () => {
    expect(formatOcrDetailText([], [])).toBe('>8：缺失\n8位：缺失\n3位：缺失\n2位：缺失')
    expect(formatOcrDetailText([])).toBe('>8：缺失\n8位：缺失\n3位：缺失\n2位：缺失')
    expect(formatOcrDetailText(['123456'], null)).toBe('123456')
  })
})

describe('详情文字类别前缀', () => {
  it('按保存的类别显示，短文字不重新分类', () => {
    expect(formatCategorizedLines([], [
      { category: 'long', text: 'BATCH20261016' },
      { category: '8', text: '292621' },
      { category: '8', text: '12' },
      { category: '3', text: '12' },
      { category: '2', text: '0' },
    ])).toBe('>8：BATCH20261016\n8位：292621\n8位：12\n3位：12\n2位：0')
  })

  it('没有类别的旧文字保留原文，空结果显示占位符', () => {
    expect(formatCategorizedLines(['123456'], null)).toBe('123456')
    expect(formatCategorizedLines([], [{ category: null, text: 'OTHER' }])).toBe('OTHER')
    expect(formatCategorizedLines([], [])).toBe('--')
    expect(formatCategorizedLines([], [{ category: '>8', text: 'BATCH20261016' }])).toBe('>8：BATCH20261016')
  })
})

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
