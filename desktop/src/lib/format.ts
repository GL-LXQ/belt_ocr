import { RuntimeEventType, type CycleRecord } from './types'

// 保留原始读数的有效数字。
const frequencyFormatter = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 21 })

/**
 * 将服务器时间转换为本地显示文字。
 * Args: value 为 ISO 时间、秒时间戳或空值，short 只显示月日和时分。
 * Returns: "2026/10/03 12:00:00"，空值返回 "—"。
 */
export function formatDate(value: string | number | null | undefined, style: 'full' | 'short' = 'full') {
  if (!value) return '—'
  const date = new Date(typeof value === 'number' ? value * 1000 : value)
  return Number.isNaN(date.getTime())
    ? String(value)
    : new Intl.DateTimeFormat('zh-CN', {
        year: style === 'full' ? 'numeric' : undefined,
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: style === 'full' ? '2-digit' : undefined,
        hour12: false,
      }).format(date)
}

const eventTypeLabels: Record<RuntimeEventType, string> = {
  [RuntimeEventType.MACHINE_STARTED]: '机器启动',
  [RuntimeEventType.MACHINE_CLOSED]: '机器关闭',
  [RuntimeEventType.SHUTDOWN]: '应用退出',
  [RuntimeEventType.IO_INTERRUPTED]: 'IO 通信中断',
  [RuntimeEventType.IO_BASELINE_RECEIVED]: 'IO 恢复后收到首组电平',
  [RuntimeEventType.CAPTURE_COMPLETED]: '图像采集完成',
  [RuntimeEventType.CAPTURE_FAILED]: '相机采集失败',
  [RuntimeEventType.CAPTURE_SETTINGS_FAILED]: '拍摄参数设置失败',
  [RuntimeEventType.OCR_COMPLETED]: 'OCR 识别完成',
  [RuntimeEventType.OCR_FAILED]: 'OCR 识别失败',
  [RuntimeEventType.OCR_TIMEOUT]: 'OCR 识别超时',
  [RuntimeEventType.FREQUENCY_MEASURED]: '收到频率读数',
  [RuntimeEventType.CYCLE_TIMEOUT]: '周期超时',
}

/** 展示事件中文含义和原始标识，未知类型直接显示原文。 */
export function formatEventType(eventType: RuntimeEventType) {
  const label = eventTypeLabels[eventType]
  return label ? `${label} (${eventType})` : eventType
}
/**
 * 保留频率数值的显示精度。
 * Args: value: 后端频率或空值。
 * Returns: "50.125"，空值返回 "—"。
 */
export function formatFrequency(value: number | null | undefined) {
  return value == null ? '—' : frequencyFormatter.format(value)
}
/**
 * 将已保存的复核字段映射为界面状态。
 * Args: record: 服务器周期记录。
 * Returns: "normal"、"pending" 或 "reviewed"。
 */
export function reviewStatus(record: CycleRecord) {
  return record.reviewed_at ? 'reviewed' : record.needs_review ? 'pending' : 'normal'
}
/**
 * 展示已保存的人工文字或正式 OCR 文字。
 * Args: record: 服务器周期记录。
 * Returns: ["ABC"]，按服务器原顺序显示。
 */
export function effectiveLines(record: CycleRecord) {
  return record.reviewed_lines ?? record.recognized_lines
}
/**
 * 按保存的业务类别给每行文字添加前缀，无类别时保留原文。
 * Args: lines: 兼容旧接口的纯文字；items: 带类别的文字条目。
 * Returns: '8位：292621\n3位：12'；没有文字时返回 '--'。
 */
export function formatCategorizedLines(
  lines: string[],
  items?: { category: string | null; text: string }[] | null,
) {
  const displayLines = items?.map(({ category, text }) => {
    if (!category) return text
    const label = category === 'long' || category === '>8' ? '>8' : `${category}位`
    return `${label}：${text}`
  }) ?? lines
  return displayLines.join('\n') || '--'
}
/**
 * 展示周期详情的 OCR 文字，并补齐缺失类别提示。
 * Args: lines: 原始 OCR 文字；items: 后端返回的 OCR 类别和文字。
 * Returns: 四类 OCR 结果，缺少的类别显示“缺失”；旧接口无类别时保留原文。
 */
export function formatOcrDetailText(
  lines: string[],
  items?: { category: string | null; text: string }[] | null,
) {
  if (!items && lines.length) return formatCategorizedLines(lines)

  // 按类别整理 OCR 文字，为没有文字的类别补上缺失提示。
  const categorizedItems = (items ?? []).map((item) => ({
    ...item,
    category: item.category === '>8' ? 'long' : item.category,
  }))
  const displayItems = ['long', '8', '3', '2'].flatMap((category) => {
    const matches = categorizedItems.filter((item) => item.category === category)
    return matches.length ? matches : [{ category, text: '缺失' }]
  })

  // 无类别文字保留原文，接在分类结果后面。
  displayItems.push(...categorizedItems.filter((item) => item.category === null))
  return formatCategorizedLines(lines, displayItems)
}
export const reviewLabels: Record<string, string> = {
  normal: '正常',
  pending: '待复核',
  model_reviewed: '模型已预审',
  reviewed: '已复核',
}
export const stageLabels: Record<string, string> = {
  cycle_start: '本轮启动',
  image_capture: '图像采集',
  frequency_collection: '频率采集',
  character_recognition: '字符识别',
  evidence_storage: '证据入库',
}

/**
 * 按现有类别顺序逐行展示 OCR 文字，空结果显示提示。
 * Args:
 *   recognizedLines: 后端已规范化的正式识别文字。
 * Returns:
 *   'ABCDEFGHIJKLMNOPQRST\n1234567A\n123\n45' // 每行显示一条识别文字
 *   '暂无识别结果' // 没有可展示的文字
 */
export function formatOcrResultText(recognizedLines: string[]) {
  return recognizedLines.join('\n') || '暂无识别结果'
}
