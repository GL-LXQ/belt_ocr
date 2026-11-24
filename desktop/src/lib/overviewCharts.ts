import {
  OVERVIEW_FREQ_BINS,
  OVERVIEW_FREQ_MIN_HZ,
  OVERVIEW_FREQ_STEP_HZ,
  type OverviewFrequencyBin,
  type OverviewSummary,
  type OverviewTrendBucket,
} from './overviewDemo'

// 统一跨平台字体栈，确保 macOS 与 Windows 桌面端渲染清晰一致。
export const OVERVIEW_SANS_FONT =
  "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif"
export const OVERVIEW_MONO_FONT =
  "'JetBrains Mono', 'SFMono-Regular', 'SF Mono', Consolas, 'Liberation Mono', monospace"

export interface DialAnimState {
  value: number
  velocity: number
  target: number | null
  surge: number
}

export interface TrendHoverRegion {
  index: number
  centerX: number
  left: number
  right: number
  bucket: OverviewTrendBucket
}

export interface TrendAnimState {
  prevTotal: (number | null)[]
  prevFail: (number | null)[]
  currTotal: (number | null)[]
  currFail: (number | null)[]
  progress: number
  hoverIndex: number | null
  hoverX: number | null
  smoothX: number
  hoverStrength: number
  regions: TrendHoverRegion[]
}

export interface SpectrumHoverRegion {
  index: number
  centerX: number
  left: number
  right: number
  bin: OverviewFrequencyBin
  count: number
}

export interface SpectrumAnimState {
  prevBins: number[]
  currBins: number[]
  peakHold: number[]
  surgeBin: number
  surgeAmount: number
  meanHz: number | null
  smoothMeanHz: number
  progress: number
  hoverIndex: number | null
  regions: SpectrumHoverRegion[]
}

const numberFormatter = new Intl.NumberFormat('zh-CN')

/**
 * 创建光学良率主仪动画状态。
 * Args:
 *   initialRate: 初始合格率百分数，无判定数据时为 null。
 * Returns:
 *   初始化后的 DialAnimState。
 */
export function createDialAnimState(initialRate: number | null): DialAnimState {
  return {
    value: initialRate ?? 0,
    velocity: 0,
    target: initialRate,
    surge: 0,
  }
}

/**
 * 创建趋势光带图动画状态。
 * Args: 无。
 * Returns:
 *   初始化后的 TrendAnimState。
 */
export function createTrendAnimState(): TrendAnimState {
  return {
    prevTotal: [],
    prevFail: [],
    currTotal: [],
    currFail: [],
    progress: 1,
    hoverIndex: null,
    hoverX: null,
    smoothX: 0,
    hoverStrength: 0,
    regions: [],
  }
}

/**
 * 创建频率分布频谱图动画状态。
 * Args: 无。
 * Returns:
 *   初始化后的 SpectrumAnimState。
 */
export function createSpectrumAnimState(): SpectrumAnimState {
  return {
    prevBins: new Array(12).fill(0),
    currBins: new Array(12).fill(0),
    peakHold: new Array(12).fill(0),
    surgeBin: -1,
    surgeAmount: 0,
    meanHz: 66.4,
    smoothMeanHz: 66.4,
    progress: 1,
    hoverIndex: null,
    regions: [],
  }
}

// 同步高 DPI Canvas 分辨率并返回逻辑尺寸上下文。
function prepareCanvas2D(canvas: HTMLCanvasElement) {
  const rect = canvas.getBoundingClientRect()
  if (rect.width < 4 || rect.height < 4) return null
  const dpr = Math.min(window.devicePixelRatio || 1, 2)
  const pixelW = Math.round(rect.width * dpr)
  const pixelH = Math.round(rect.height * dpr)
  if (canvas.width !== pixelW || canvas.height !== pixelH) {
    canvas.width = pixelW
    canvas.height = pixelH
  }
  const ctx = canvas.getContext('2d')
  if (!ctx) return null
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  return { ctx, width: rect.width, height: rect.height }
}

// 绘制顶部圆角柱路径，兼容不支持 Canvas roundRect 的环境。
function traceTopRoundedRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  radius: number,
) {
  const safeRadius = Math.max(0, Math.min(radius, width * 0.5, height))
  ctx.beginPath()
  ctx.moveTo(x, y + height)
  ctx.lineTo(x, y + safeRadius)
  ctx.quadraticCurveTo(x, y, x + safeRadius, y)
  ctx.lineTo(x + width - safeRadius, y)
  ctx.quadraticCurveTo(x + width, y, x + width, y + safeRadius)
  ctx.lineTo(x + width, y + height)
  ctx.closePath()
}

/**
 * 在暗棚环境下绘制左侧精密光学良率主仪。
 * Args:
 *   canvas: 目标 Canvas 元素。
 *   dialState: 弹簧阻尼表盘状态。
 *   elapsedSec: 全局累计秒数。
 *   deltaSec: 本帧时间步长（秒）。
 * Returns: 无。
 */
export function drawOpticalYieldDial(
  canvas: HTMLCanvasElement,
  dialState: DialAnimState,
  elapsedSec: number,
  deltaSec: number,
) {
  const frame = prepareCanvas2D(canvas)
  if (!frame) return
  const { ctx, width, height } = frame
  ctx.clearRect(0, 0, width, height)

  // 用弹簧阻尼推进良率数值，无判定数据时归零并显示空态。
  const hasPassRate = dialState.target !== null
  const targetVal = dialState.target ?? 0
  const err = targetVal - dialState.value
  dialState.velocity += (err * 92 - dialState.velocity * 13) * deltaSec
  dialState.value += dialState.velocity * deltaSec
  if (Math.abs(err) < 0.01 && Math.abs(dialState.velocity) < 0.02) {
    dialState.value = targetVal
    dialState.velocity = 0
  }
  dialState.surge *= Math.exp(-deltaSec * 3.4)

  const clampedVal = Math.max(0, Math.min(100, dialState.value))
  const ratio = hasPassRate ? clampedVal / 100 : 0
  const centerX = width * 0.5
  const centerY = height * 0.52
  const outerRadius = Math.min(width, height) * 0.455

  // 绘制中心柔和径向光学呼吸晕。
  const haloGrad = ctx.createRadialGradient(
    centerX,
    centerY,
    4,
    centerX,
    centerY,
    outerRadius * 0.94,
  )
  haloGrad.addColorStop(0, `rgba(68, 206, 255, ${(0.11 + dialState.surge * 0.14).toFixed(3)})`)
  haloGrad.addColorStop(1, 'rgba(0, 0, 0, 0)')
  ctx.fillStyle = haloGrad
  ctx.beginPath()
  ctx.arc(centerX, centerY, outerRadius * 0.94, 0, Math.PI * 2)
  ctx.fill()

  // 绘制外圈 60 格缓慢旋转精密光学游标刻度环。
  ctx.save()
  ctx.translate(centerX, centerY)
  ctx.rotate(elapsedSec * 0.035)
  for (let tickIdx = 0; tickIdx < 60; tickIdx++) {
    const angle = (tickIdx / 60) * Math.PI * 2
    const isCardinal = tickIdx % 15 === 0
    const isMajor = tickIdx % 5 === 0
    ctx.strokeStyle = isCardinal
      ? 'rgba(186, 240, 255, 0.72)'
      : isMajor
        ? 'rgba(156, 216, 255, 0.36)'
        : 'rgba(128, 166, 208, 0.14)'
    ctx.lineWidth = isCardinal ? 1.35 : isMajor ? 1.0 : 0.65
    const tickLen = isCardinal ? 5.6 : isMajor ? 3.8 : 2.0
    ctx.beginPath()
    ctx.moveTo(Math.cos(angle) * outerRadius, Math.sin(angle) * outerRadius)
    ctx.lineTo(Math.cos(angle) * (outerRadius - tickLen), Math.sin(angle) * (outerRadius - tickLen))
    ctx.stroke()
  }
  ctx.restore()

  const startAngle = Math.PI * 0.75
  const totalSweep = Math.PI * 1.5
  const passEnd = startAngle + totalSweep * ratio
  const arcRadius = outerRadius - 11.5

  // 绘制未达标或空态残余段虚弧。
  if (!hasPassRate) {
    ctx.save()
    ctx.strokeStyle = 'rgba(138, 186, 232, 0.24)'
    ctx.lineWidth = 3.0
    ctx.lineCap = 'round'
    ctx.setLineDash([3, 5])
    ctx.beginPath()
    ctx.arc(centerX, centerY, arcRadius, startAngle, startAngle + totalSweep)
    ctx.stroke()
    ctx.restore()
  } else if (ratio < 0.985) {
    ctx.save()
    ctx.strokeStyle = 'rgba(244, 161, 60, 0.44)'
    ctx.lineWidth = 2.6
    ctx.lineCap = 'round'
    ctx.setLineDash([2.2, 4.2])
    ctx.beginPath()
    ctx.arc(centerX, centerY, arcRadius, passEnd + 0.08, startAngle + totalSweep)
    ctx.stroke()
    ctx.restore()
  }

  // 绘制双层景深主良率光弧及巡游折射高光波峰。
  if (hasPassRate && ratio > 0.005) {
    const arcGrad = ctx.createLinearGradient(
      centerX - arcRadius,
      centerY + arcRadius * 0.55,
      centerX + arcRadius,
      centerY - arcRadius * 0.55,
    )
    arcGrad.addColorStop(0, '#2ce0a2')
    arcGrad.addColorStop(0.55, '#46c6ff')
    arcGrad.addColorStop(1, '#aaf6ff')

    ctx.save()
    ctx.strokeStyle = arcGrad
    ctx.lineCap = 'round'
    ctx.globalAlpha = 0.22
    ctx.lineWidth = 10.5
    ctx.beginPath()
    ctx.arc(centerX, centerY, arcRadius, startAngle, passEnd)
    ctx.stroke()

    ctx.globalAlpha = 1
    ctx.lineWidth = 5.4
    ctx.shadowColor = 'rgba(84, 224, 255, 0.45)'
    ctx.shadowBlur = 9
    ctx.beginPath()
    ctx.arc(centerX, centerY, arcRadius, startAngle, passEnd)
    ctx.stroke()

    const gleamFrac = (elapsedSec * 0.22) % 1
    const gleamSpan = Math.min(0.26, totalSweep * ratio * 0.35)
    if (gleamSpan > 0.05) {
      const gleamStart = startAngle + (totalSweep * ratio - gleamSpan) * gleamFrac
      const gleamFade = Math.sin(gleamFrac * Math.PI)
      ctx.shadowBlur = 0
      ctx.strokeStyle = `rgba(232, 255, 255, ${(0.58 * gleamFade).toFixed(2)})`
      ctx.lineWidth = 2.2
      ctx.beginPath()
      ctx.arc(centerX, centerY, arcRadius, gleamStart, gleamStart + gleamSpan)
      ctx.stroke()
    }
    ctx.restore()
  }

  // 绘制内圈反向微旋双对称扫描细弧。
  const innerRadius = outerRadius - 20.5
  ctx.strokeStyle = 'rgba(138, 214, 255, 0.12)'
  ctx.lineWidth = 0.8
  ctx.beginPath()
  ctx.arc(centerX, centerY, innerRadius, 0, Math.PI * 2)
  ctx.stroke()

  const scanAngle = -elapsedSec * 0.42
  ctx.strokeStyle = 'rgba(98, 228, 255, 0.50)'
  ctx.lineWidth = 1.35
  ctx.lineCap = 'round'
  for (const offset of [0, Math.PI]) {
    ctx.beginPath()
    ctx.arc(centerX, centerY, innerRadius, scanAngle + offset, scanAngle + offset + 0.62)
    ctx.stroke()
  }

  // 绘制弧端游标指针、高亮光学头珠与锁频涟漪。
  if (hasPassRate) {
    const tipX = centerX + Math.cos(passEnd) * arcRadius
    const tipY = centerY + Math.sin(passEnd) * arcRadius
    ctx.strokeStyle = 'rgba(196, 250, 255, 0.65)'
    ctx.lineWidth = 1.2
    ctx.beginPath()
    ctx.moveTo(
      centerX + Math.cos(passEnd) * (arcRadius - 7.5),
      centerY + Math.sin(passEnd) * (arcRadius - 7.5),
    )
    ctx.lineTo(tipX, tipY)
    ctx.stroke()

    if (dialState.surge > 0.03) {
      ctx.strokeStyle = `rgba(114, 244, 212, ${(dialState.surge * 0.72).toFixed(2)})`
      ctx.lineWidth = 1.35
      ctx.beginPath()
      ctx.arc(tipX, tipY, 3.8 + (1 - dialState.surge) * 11, 0, Math.PI * 2)
      ctx.stroke()
    }

    ctx.fillStyle = '#ffffff'
    ctx.beginPath()
    ctx.arc(tipX, tipY, 3.3, 0, Math.PI * 2)
    ctx.fill()
    ctx.strokeStyle = '#56e2ff'
    ctx.lineWidth = 1.65
    ctx.stroke()
  }

  // 绘制中心大小混排良率数值与说明文字。
  const scaleFactor = Math.min(1, width / 138)
  const bigFontPx = Math.round(27 * scaleFactor)
  const subFontPx = Math.round(13 * scaleFactor)
  const baseTextY = Math.round(centerY + bigFontPx * 0.22)

  if (hasPassRate) {
    const [intPart, decPart] = clampedVal.toFixed(1).split('.')
    const decText = `.${decPart}%`

    ctx.textBaseline = 'alphabetic'
    ctx.font = `800 ${bigFontPx}px ${OVERVIEW_MONO_FONT}`
    const intWidth = ctx.measureText(intPart).width
    ctx.font = `700 ${subFontPx}px ${OVERVIEW_MONO_FONT}`
    const decWidth = ctx.measureText(decText).width
    const startTextX = Math.round(centerX - (intWidth + decWidth + 1) * 0.5)

    ctx.textAlign = 'left'
    ctx.font = `800 ${bigFontPx}px ${OVERVIEW_MONO_FONT}`
    ctx.fillStyle = '#f4faff'
    ctx.fillText(intPart, startTextX, baseTextY)

    ctx.font = `700 ${subFontPx}px ${OVERVIEW_MONO_FONT}`
    ctx.fillStyle = '#8aeaff'
    ctx.fillText(decText, startTextX + intWidth + 1, baseTextY - 1)
  } else {
    ctx.textAlign = 'center'
    ctx.textBaseline = 'alphabetic'
    ctx.font = `800 ${bigFontPx}px ${OVERVIEW_MONO_FONT}`
    ctx.fillStyle = 'rgba(186, 214, 242, 0.78)'
    ctx.fillText('—', Math.round(centerX), baseTextY)
  }

  ctx.textAlign = 'center'
  ctx.textBaseline = 'top'
  ctx.font = `600 ${Math.max(10, Math.round(11 * scaleFactor))}px ${OVERVIEW_SANS_FONT}`
  ctx.fillStyle = 'rgba(176, 206, 238, 0.80)'
  ctx.fillText('综合合格率', Math.round(centerX), baseTextY + 6)
}

/**
 * 在暗棚环境下绘制中区光学玻璃棱柱与巡游光子趋势图。
 * Args:
 *   canvas: 目标 Canvas 元素。
 *   trendState: 趋势图插值与悬停状态。
 *   summary: 当前周期总览汇总数据。
 *   elapsedSec: 全局累计秒数。
 *   deltaSec: 本帧时间步长（秒）。
 * Returns: 无。
 */
export function drawOpticalTrendChart(
  canvas: HTMLCanvasElement,
  trendState: TrendAnimState,
  summary: OverviewSummary,
  elapsedSec: number,
  deltaSec: number,
) {
  const frame = prepareCanvas2D(canvas)
  if (!frame) return
  const { ctx, width, height } = frame
  ctx.clearRect(0, 0, width, height)

  // 更新切换过渡进度与鼠标悬停平滑光标位置。
  trendState.progress = Math.min(1, trendState.progress + deltaSec * 3.1)
  const ease = 1 - Math.pow(1 - trendState.progress, 3)
  const targetStrength = trendState.hoverX !== null ? 1 : 0
  trendState.hoverStrength +=
    (targetStrength - trendState.hoverStrength) * Math.min(1, deltaSec * 12)
  if (trendState.hoverX !== null) {
    if (trendState.hoverStrength < 0.05) trendState.smoothX = trendState.hoverX
    else trendState.smoothX += (trendState.hoverX - trendState.smoothX) * Math.min(1, deltaSec * 16)
  }

  const trend = summary.trend
  const bucketCount = trend.length
  if (bucketCount === 0) return

  const padLeft = 32
  const padRight = 10
  const padTop = 18
  const padBottom = 22
  const plotW = width - padLeft - padRight
  const plotH = Math.max(38, height - padTop - padBottom)
  const baseY = Math.round(padTop + plotH) + 0.5
  const maxVal = Math.max(
    8,
    ...trend.map((bucket) =>
      bucket.cycleCount === null ? 0 : (bucket.passedCount ?? 0) + (bucket.failedCount ?? 0),
    ),
  )
  const niceMax = Math.ceil((maxVal * 1.24) / 2) * 2
  const slotW = plotW / bucketCount
  const hasHover = trendState.hoverIndex !== null && trendState.hoverIndex >= 0

  // 绘制极淡水平参考虚线与 Y 轴刻度。
  ctx.font = `600 11px ${OVERVIEW_MONO_FONT}`
  ctx.textAlign = 'right'
  ctx.textBaseline = 'middle'
  const yTicks: [number, string][] = [
    [0, String(niceMax)],
    [0.5, String(Math.round(niceMax * 0.5))],
    [1, '0'],
  ]
  for (const [fraction, label] of yTicks) {
    const gridY = Math.round(padTop + plotH * fraction) + 0.5
    ctx.strokeStyle = fraction === 1 ? 'rgba(148, 196, 245, 0.16)' : 'rgba(148, 192, 240, 0.09)'
    ctx.lineWidth = 1
    if (fraction < 1) ctx.setLineDash([2, 4])
    ctx.beginPath()
    ctx.moveTo(padLeft, gridY)
    ctx.lineTo(width - padRight, gridY)
    ctx.stroke()
    ctx.setLineDash([])
    ctx.fillStyle = 'rgba(144, 178, 216, 0.66)'
    ctx.fillText(label, padLeft - 6, gridY)
  }

  // 计算每根棱柱坐标与悬停命中区域。
  trendState.regions = []
  interface SplinePoint {
    index: number
    x: number
    y: number
    barH: number
    valTotal: number
    valFail: number
    rawCount: number
  }
  const splinePoints: SplinePoint[] = []
  let peakPoint: SplinePoint | null = null

  for (let idx = 0; idx < bucketCount; idx++) {
    const centerX = padLeft + slotW * (idx + 0.5)
    trendState.regions.push({
      index: idx,
      centerX,
      left: padLeft + slotW * idx,
      right: padLeft + slotW * (idx + 1),
      bucket: trend[idx],
    })

    const targetTotal = trendState.currTotal[idx]
    if (targetTotal === null || targetTotal === undefined) continue
    const prevTotal = trendState.prevTotal[idx] ?? 0
    const prevFail = trendState.prevFail[idx] ?? 0
    const currFail = trendState.currFail[idx] ?? 0
    const valTotal = prevTotal + (targetTotal - prevTotal) * ease
    const valFail = prevFail + (currFail - prevFail) * ease
    const dist = Math.abs(centerX - trendState.smoothX) / Math.max(10, slotW)
    const magnifier = Math.exp(-(dist * dist) / 2.4) * trendState.hoverStrength
    const barH = Math.max(4, (valTotal / niceMax) * (plotH - 10) + magnifier * 3.5)
    const topY = Math.max(padTop + 6, baseY - 1 - barH)
    const rawCount = trend[idx].cycleCount ?? 0
    const point: SplinePoint = {
      index: idx,
      x: centerX,
      y: topY,
      barH,
      valTotal,
      valFail,
      rawCount,
    }
    splinePoints.push(point)
    if (!peakPoint || point.rawCount > peakPoint.rawCount) peakPoint = point
  }

  // 绘制底部柔和面积光幕。
  if (splinePoints.length >= 2) {
    ctx.save()
    ctx.beginPath()
    ctx.moveTo(splinePoints[0].x, baseY - 1)
    ctx.lineTo(splinePoints[0].x, splinePoints[0].y)
    for (let idx = 0; idx < splinePoints.length - 1; idx++) {
      const p0 = splinePoints[idx]
      const p1 = splinePoints[idx + 1]
      const midX = (p0.x + p1.x) * 0.5
      ctx.bezierCurveTo(midX, p0.y, midX, p1.y, p1.x, p1.y)
    }
    ctx.lineTo(splinePoints[splinePoints.length - 1].x, baseY - 1)
    ctx.closePath()
    const veilGrad = ctx.createLinearGradient(0, padTop, 0, baseY)
    veilGrad.addColorStop(0, 'rgba(72, 206, 255, 0.14)')
    veilGrad.addColorStop(0.65, 'rgba(46, 224, 164, 0.05)')
    veilGrad.addColorStop(1, 'rgba(46, 224, 164, 0.00)')
    ctx.fillStyle = veilGrad
    ctx.fill()
    ctx.restore()
  }

  // 绘制光学玻璃棱柱、晶棱高光、悬停倒影与不合格琥珀珠。
  const barW = Math.max(4.5, Math.min(11, slotW * 0.44))
  for (const pt of splinePoints) {
    const isHovered = trendState.hoverIndex === pt.index
    const alphaScale = hasHover ? (isHovered ? 1 : 0.34) : 1
    ctx.save()
    ctx.globalAlpha = alphaScale

    const barGrad = ctx.createLinearGradient(0, pt.y, 0, baseY)
    barGrad.addColorStop(0, isHovered ? '#aaf8ff' : '#4ec8ff')
    barGrad.addColorStop(0.54, 'rgba(46, 224, 164, 0.44)')
    barGrad.addColorStop(1, 'rgba(46, 224, 164, 0.02)')
    ctx.fillStyle = barGrad
    traceTopRoundedRect(ctx, pt.x - barW * 0.5, pt.y, barW, baseY - 1 - pt.y, barW * 0.42)
    ctx.fill()

    if (pt.barH > 8) {
      ctx.fillStyle = 'rgba(220, 252, 255, 0.28)'
      ctx.fillRect(pt.x - barW * 0.5 + 1.2, pt.y + 3, 1, Math.max(2, pt.barH - 7))
    }
    ctx.fillStyle = '#e6ffff'
    ctx.globalAlpha = alphaScale * 0.8
    ctx.fillRect(pt.x - barW * 0.34, pt.y + 1, barW * 0.68, 1.5)

    if (isHovered) {
      ctx.globalAlpha = 1
      const reflGrad = ctx.createRadialGradient(pt.x, baseY, 1, pt.x, baseY, 16)
      reflGrad.addColorStop(0, 'rgba(114, 236, 255, 0.48)')
      reflGrad.addColorStop(1, 'rgba(0, 0, 0, 0)')
      ctx.fillStyle = reflGrad
      ctx.fillRect(pt.x - 16, baseY - 3, 32, 6)
    }

    if (pt.valFail > 0.25) {
      ctx.globalAlpha = alphaScale
      ctx.fillStyle = '#ffbe64'
      ctx.beginPath()
      ctx.arc(pt.x, Math.max(padTop + 2, pt.y - 5), isHovered ? 2.7 : 1.9, 0, Math.PI * 2)
      ctx.fill()
    }
    ctx.restore()
  }

  // 绘制平滑趋势光带、沿线巡游微光光子、峰值王冠与悬停十字准星。
  if (splinePoints.length >= 2) {
    ctx.save()
    ctx.beginPath()
    ctx.moveTo(splinePoints[0].x, splinePoints[0].y)
    for (let idx = 0; idx < splinePoints.length - 1; idx++) {
      const p0 = splinePoints[idx]
      const p1 = splinePoints[idx + 1]
      const midX = (p0.x + p1.x) * 0.5
      ctx.bezierCurveTo(midX, p0.y, midX, p1.y, p1.x, p1.y)
    }
    ctx.strokeStyle = 'rgba(136, 240, 255, 0.80)'
    ctx.lineWidth = 1.7
    ctx.shadowColor = 'rgba(98, 224, 255, 0.62)'
    ctx.shadowBlur = 8
    ctx.stroke()
    ctx.shadowBlur = 0

    const sampleSplinePoint = (normU: number) => {
      const segF = Math.max(0, Math.min(splinePoints.length - 1, normU * (splinePoints.length - 1)))
      const idx0 = Math.min(splinePoints.length - 2, Math.floor(segF))
      const t = segF - idx0
      const p0 = splinePoints[idx0]
      const p1 = splinePoints[idx0 + 1]
      const midX = (p0.x + p1.x) * 0.5
      const mt = 1 - t
      return {
        x: mt * mt * mt * p0.x + 3 * mt * mt * t * midX + 3 * mt * t * t * midX + t * t * t * p1.x,
        y: mt * mt * mt * p0.y + 3 * mt * mt * t * p0.y + 3 * mt * t * t * p1.y + t * t * t * p1.y,
      }
    }

    const cycleU = (elapsedSec / 4.6) % 1
    if (cycleU < 0.72) {
      const headU = cycleU / 0.72
      const fadeU = Math.sin(headU * Math.PI)
      for (let tailIdx = 6; tailIdx >= 0; tailIdx--) {
        const sampleU = Math.max(0, headU - tailIdx * 0.015)
        const sp = sampleSplinePoint(sampleU)
        const frac = 1 - tailIdx / 7
        ctx.fillStyle = `rgba(210, 252, 255, ${(frac * fadeU * 0.85).toFixed(2)})`
        ctx.beginPath()
        ctx.arc(sp.x, sp.y, tailIdx === 0 ? 2.5 : 1.1 + frac * 0.9, 0, Math.PI * 2)
        ctx.fill()
      }
    }

    if (peakPoint && !hasHover && peakPoint.rawCount > 0 && peakPoint.y > padTop + 2) {
      const peakX = Math.round(peakPoint.x)
      const peakY = Math.max(padTop + 1, peakPoint.y - 11)
      ctx.fillStyle = '#9ef4ff'
      ctx.beginPath()
      ctx.moveTo(peakX, peakY - 3)
      ctx.lineTo(peakX + 2.8, peakY)
      ctx.lineTo(peakX, peakY + 3)
      ctx.lineTo(peakX - 2.8, peakY)
      ctx.closePath()
      ctx.fill()
      ctx.font = `700 10.5px ${OVERVIEW_MONO_FONT}`
      ctx.textAlign = 'left'
      ctx.textBaseline = 'middle'
      ctx.fillStyle = 'rgba(180, 242, 255, 0.88)'
      ctx.fillText(numberFormatter.format(peakPoint.rawCount), peakX + 6, peakY)
    }

    if (hasHover) {
      const hovPt = splinePoints.find((pt) => pt.index === trendState.hoverIndex)
      if (hovPt) {
        const laserX = Math.round(hovPt.x) + 0.5
        const laserY = Math.round(hovPt.y) + 0.5
        const vGrad = ctx.createLinearGradient(0, padTop, 0, baseY)
        vGrad.addColorStop(0, 'transparent')
        vGrad.addColorStop(0.5, 'rgba(128, 236, 255, 0.58)')
        vGrad.addColorStop(1, 'transparent')
        ctx.strokeStyle = vGrad
        ctx.lineWidth = 1
        ctx.beginPath()
        ctx.moveTo(laserX, padTop)
        ctx.lineTo(laserX, baseY)
        ctx.stroke()

        ctx.strokeStyle = 'rgba(128, 236, 255, 0.24)'
        ctx.setLineDash([2, 3])
        ctx.beginPath()
        ctx.moveTo(padLeft, laserY)
        ctx.lineTo(width - padRight, laserY)
        ctx.stroke()
        ctx.setLineDash([])

        ctx.strokeStyle = '#b8f8ff'
        ctx.lineWidth = 1.4
        ctx.beginPath()
        ctx.arc(hovPt.x, hovPt.y, 5, 0, Math.PI * 2)
        ctx.stroke()
      }
    }

    const lastPt = splinePoints[splinePoints.length - 1]
    const arriveBoost =
      cycleU >= 0.72 && cycleU < 0.88 ? Math.sin(((cycleU - 0.72) / 0.16) * Math.PI) : 0
    const pulse = 0.5 + 0.5 * Math.sin(elapsedSec * 4.0)
    ctx.fillStyle = `rgba(130, 238, 255, ${(0.18 + pulse * 0.22 + arriveBoost * 0.3).toFixed(2)})`
    ctx.beginPath()
    ctx.arc(lastPt.x, lastPt.y, 4.5 + pulse * 3.0 + arriveBoost * 4.0, 0, Math.PI * 2)
    ctx.fill()

    ctx.fillStyle = '#ecffff'
    ctx.beginPath()
    ctx.arc(lastPt.x, lastPt.y, 2.6, 0, Math.PI * 2)
    ctx.fill()
    ctx.restore()
  }

  // 绘制首尾及当前时段 X 轴时间标签。
  ctx.font = `600 11px ${OVERVIEW_MONO_FONT}`
  ctx.textBaseline = 'top'
  ctx.fillStyle = 'rgba(146, 178, 214, 0.72)'
  ctx.textAlign = 'left'
  ctx.fillText(trend[0].label, padLeft, baseY + 5)
  ctx.textAlign = 'right'
  ctx.fillText(trend[bucketCount - 1].label, width - padRight, baseY + 5)

  const latestRegion = trendState.regions[summary.latestBucketIndex]
  if (latestRegion && latestRegion.centerX > padLeft + 48 && latestRegion.centerX < width - 48) {
    ctx.textAlign = 'center'
    ctx.fillStyle = '#92eeff'
    ctx.fillText(latestRegion.bucket.label, latestRegion.centerX, baseY + 5)
  }
}

/**
 * 在暗棚环境下绘制右区精密光学频谱分析仪（通带卡尺 + 三层频谱 + Peak Hold + 均值激光）。
 * Args:
 *   canvas: 目标 Canvas 元素。
 *   spectrumState: 频谱插值、峰值保持与悬停状态。
 *   summary: 当前周期总览汇总数据。
 *   elapsedSec: 全局累计秒数。
 *   deltaSec: 本帧时间步长（秒）。
 * Returns: 无。
 */
export function drawOpticalSpectrumChart(
  canvas: HTMLCanvasElement,
  spectrumState: SpectrumAnimState,
  summary: OverviewSummary,
  elapsedSec: number,
  deltaSec: number,
) {
  const frame = prepareCanvas2D(canvas)
  if (!frame) return
  const { ctx, width, height } = frame
  ctx.clearRect(0, 0, width, height)

  // 更新频谱过渡进度、峰值冲击衰减和平滑均值准线。
  spectrumState.progress = Math.min(1, spectrumState.progress + deltaSec * 3.4)
  spectrumState.surgeAmount *= Math.exp(-deltaSec * 4.0)
  if (spectrumState.meanHz !== null) {
    spectrumState.smoothMeanHz +=
      (spectrumState.meanHz - spectrumState.smoothMeanHz) * Math.min(1, deltaSec * 8.5)
  }
  const ease = 1 - Math.pow(1 - spectrumState.progress, 3)

  const padLeft = 8
  const padRight = 8
  const padTop = 20
  const padBottom = 22
  const plotW = width - padLeft - padRight
  const plotH = Math.max(34, height - padTop - padBottom)
  const baseY = Math.round(padTop + plotH) + 0.5
  const slotW = plotW / 12
  const hasHover = spectrumState.hoverIndex !== null && spectrumState.hoverIndex >= 0

  // 绘制中央 64~70 Hz 光学通带光幕与顶部卡尺括号。
  const passX0 = padLeft + slotW * 4
  const passW = slotW * 4
  const passGrad = ctx.createLinearGradient(0, padTop, 0, baseY)
  passGrad.addColorStop(0, 'rgba(48, 224, 164, 0.00)')
  passGrad.addColorStop(0.55, 'rgba(48, 224, 164, 0.10)')
  passGrad.addColorStop(1, 'rgba(48, 224, 164, 0.18)')
  ctx.fillStyle = passGrad
  ctx.fillRect(passX0, padTop, passW, plotH)

  const caliperY = padTop - 4
  const passCenter = passX0 + passW * 0.5
  ctx.strokeStyle = 'rgba(92, 240, 192, 0.56)'
  ctx.lineWidth = 1
  ctx.beginPath()
  ctx.moveTo(Math.round(passX0) + 0.5, caliperY + 4)
  ctx.lineTo(Math.round(passX0) + 0.5, caliperY)
  ctx.lineTo(Math.max(passX0 + 6, passCenter - 38), caliperY)
  ctx.moveTo(Math.min(passX0 + passW - 6, passCenter + 38), caliperY)
  ctx.lineTo(Math.round(passX0 + passW) - 0.5, caliperY)
  ctx.lineTo(Math.round(passX0 + passW) - 0.5, caliperY + 4)
  ctx.stroke()

  // 绘制底部主基准细丝与通带翠绿高亮底丝。
  ctx.strokeStyle = 'rgba(148, 196, 245, 0.15)'
  ctx.lineWidth = 1
  ctx.beginPath()
  ctx.moveTo(padLeft, baseY)
  ctx.lineTo(width - padRight, baseY)
  ctx.stroke()

  ctx.strokeStyle = 'rgba(72, 236, 180, 0.65)'
  ctx.lineWidth = 1.5
  ctx.beginPath()
  ctx.moveTo(passX0 + 1, baseY)
  ctx.lineTo(passX0 + passW - 1, baseY)
  ctx.stroke()

  // 绘制顶部三区微标。
  ctx.font = `600 11px ${OVERVIEW_SANS_FONT}`
  ctx.textBaseline = 'top'
  ctx.textAlign = 'center'
  ctx.fillStyle = 'rgba(255, 198, 116, 0.78)'
  ctx.fillText('偏低', padLeft + slotW * 2, 2)
  ctx.fillText('偏高', padLeft + slotW * 10, 2)
  ctx.fillStyle = 'rgba(108, 246, 200, 0.94)'
  const passText = summary.passRate === null ? '达标区 —' : `达标区 ${summary.passRate.toFixed(1)}%`
  ctx.fillText(passText, passCenter, 2)

  // 计算 12 档频谱高度与 Peak Hold 峰值保持位置。
  const interpVals = OVERVIEW_FREQ_BINS.map(
    (_, idx) =>
      spectrumState.prevBins[idx] +
      (spectrumState.currBins[idx] - spectrumState.prevBins[idx]) * ease,
  )
  const maxBin = Math.max(6, ...interpVals)
  spectrumState.regions = []
  interface SpectrumPoint {
    index: number
    x: number
    y: number
    barH: number
    peakY: number
    bin: OverviewFrequencyBin
  }
  const envPoints: SpectrumPoint[] = []

  for (let idx = 0; idx < 12; idx++) {
    const bin = OVERVIEW_FREQ_BINS[idx]
    const centerX = padLeft + slotW * (idx + 0.5)
    const ratio = interpVals[idx] / maxBin
    const visualRatio =
      interpVals[idx] <= 0.1 ? 0 : bin.isPass ? ratio : Math.max(0.14, Math.pow(ratio, 0.68))
    const breath = interpVals[idx] > 0.1 ? Math.sin(elapsedSec * 2.4 + idx * 0.75) * 0.65 : 0
    const surge = spectrumState.surgeBin === idx ? spectrumState.surgeAmount * 7.5 : 0
    const barH = Math.max(0, Math.min(plotH - 7, visualRatio * (plotH - 11) + breath + surge))
    const topY = baseY - 1 - barH

    const prevPeak = spectrumState.peakHold[idx] || 0
    const peakTarget = barH + (spectrumState.surgeBin === idx ? spectrumState.surgeAmount * 5 : 0)
    spectrumState.peakHold[idx] =
      peakTarget >= prevPeak ? peakTarget : Math.max(barH, prevPeak - deltaSec * 16)

    spectrumState.regions.push({
      index: idx,
      centerX,
      left: padLeft + slotW * idx,
      right: padLeft + slotW * (idx + 1),
      bin,
      count: Math.round(interpVals[idx]),
    })
    envPoints.push({
      index: idx,
      x: centerX,
      y: topY,
      barH,
      peakY: Math.max(padTop + 2, baseY - 1 - spectrumState.peakHold[idx] - 4),
      bin,
    })
  }

  // 绘制底层平滑频谱微光山脊与柔光轮廓丝。
  if (envPoints.length >= 2) {
    ctx.save()
    ctx.beginPath()
    ctx.moveTo(envPoints[0].x, baseY - 1)
    ctx.lineTo(envPoints[0].x, envPoints[0].y)
    for (let idx = 0; idx < envPoints.length - 1; idx++) {
      const p0 = envPoints[idx]
      const p1 = envPoints[idx + 1]
      const midX = (p0.x + p1.x) * 0.5
      ctx.bezierCurveTo(midX, p0.y, midX, p1.y, p1.x, p1.y)
    }
    ctx.lineTo(envPoints[envPoints.length - 1].x, baseY - 1)
    ctx.closePath()
    const ridgeGrad = ctx.createLinearGradient(padLeft, 0, width - padRight, 0)
    ridgeGrad.addColorStop(0.0, 'rgba(232, 140, 30, 0.16)')
    ridgeGrad.addColorStop(0.32, 'rgba(232, 140, 30, 0.16)')
    ridgeGrad.addColorStop(0.35, 'rgba(24, 186, 134, 0.21)')
    ridgeGrad.addColorStop(0.65, 'rgba(24, 186, 134, 0.21)')
    ridgeGrad.addColorStop(0.68, 'rgba(232, 140, 30, 0.16)')
    ridgeGrad.addColorStop(1.0, 'rgba(232, 140, 30, 0.16)')
    ctx.fillStyle = ridgeGrad
    ctx.fill()

    ctx.beginPath()
    ctx.moveTo(envPoints[0].x, envPoints[0].y)
    for (let idx = 0; idx < envPoints.length - 1; idx++) {
      const p0 = envPoints[idx]
      const p1 = envPoints[idx + 1]
      const midX = (p0.x + p1.x) * 0.5
      ctx.bezierCurveTo(midX, p0.y, midX, p1.y, p1.x, p1.y)
    }
    ctx.strokeStyle = 'rgba(140, 240, 218, 0.52)'
    ctx.lineWidth = 1.25
    ctx.stroke()
    ctx.restore()
  }

  // 绘制 12 根光学能量柱与独立 Peak Hold 峰值光珠。
  const needleW = Math.max(4, Math.min(7, slotW * 0.28))
  for (const pt of envPoints) {
    if (pt.barH < 1) continue
    const isHovered = spectrumState.hoverIndex === pt.index
    const alpha = hasHover ? (isHovered ? 1 : 0.36) : 1
    ctx.save()
    ctx.globalAlpha = alpha

    const colGrad = ctx.createLinearGradient(0, pt.y, 0, baseY)
    if (pt.bin.isPass) {
      colGrad.addColorStop(0, isHovered ? '#a8ffea' : '#3ee6b0')
      colGrad.addColorStop(0.62, 'rgba(52, 184, 240, 0.38)')
      colGrad.addColorStop(1, 'rgba(52, 184, 240, 0.03)')
    } else {
      colGrad.addColorStop(0, isHovered ? '#ffe29e' : '#ffb44c')
      colGrad.addColorStop(0.62, 'rgba(244, 146, 48, 0.34)')
      colGrad.addColorStop(1, 'rgba(244, 146, 48, 0.03)')
    }
    const currW = isHovered ? needleW + 1.5 : needleW
    ctx.fillStyle = colGrad
    traceTopRoundedRect(ctx, pt.x - currW * 0.5, pt.y, currW, baseY - 1 - pt.y, currW * 0.45)
    ctx.fill()

    ctx.fillStyle = pt.bin.isPass ? '#d2fff0' : '#ffe8b2'
    ctx.fillRect(pt.x - currW * 0.35, pt.y + 0.8, currW * 0.7, 1.3)

    const failPulse = !pt.bin.isPass ? 0.72 + 0.28 * Math.sin(elapsedSec * 3.2 + pt.index) : 1
    ctx.fillStyle = pt.bin.isPass ? '#b8ffea' : `rgba(255, 206, 122, ${failPulse.toFixed(2)})`
    ctx.beginPath()
    ctx.arc(pt.x, pt.peakY, isHovered ? 3.2 : 2.1, 0, Math.PI * 2)
    ctx.fill()
    ctx.restore()
  }

  // 有有效频率数据时绘制平滑阻尼垂直均值激光基准丝与菱形游标。
  if (spectrumState.meanHz !== null) {
    const meanFrac = Math.max(
      0,
      Math.min(
        1,
        (spectrumState.smoothMeanHz - OVERVIEW_FREQ_MIN_HZ) / (12 * OVERVIEW_FREQ_STEP_HZ),
      ),
    )
    const meanX = Math.round(padLeft + meanFrac * plotW) + 0.5
    ctx.strokeStyle = 'rgba(134, 240, 255, 0.74)'
    ctx.lineWidth = 1
    ctx.setLineDash([2, 3])
    ctx.beginPath()
    ctx.moveTo(meanX, padTop + 1)
    ctx.lineTo(meanX, baseY)
    ctx.stroke()
    ctx.setLineDash([])

    ctx.fillStyle = '#aef4ff'
    ctx.beginPath()
    ctx.moveTo(meanX, padTop - 1)
    ctx.lineTo(meanX + 3.2, padTop + 3)
    ctx.lineTo(meanX, padTop + 7)
    ctx.lineTo(meanX - 3.2, padTop + 3)
    ctx.closePath()
    ctx.fill()
  }

  // 绘制底部频率标尺刻度。
  ctx.font = `600 11px ${OVERVIEW_MONO_FONT}`
  ctx.textBaseline = 'top'
  ctx.fillStyle = 'rgba(146, 178, 214, 0.72)'
  ctx.textAlign = 'left'
  ctx.fillText('58', padLeft, baseY + 5)
  ctx.textAlign = 'center'
  ctx.fillStyle = '#64f4c4'
  ctx.fillText('64 Hz', passX0, baseY + 5)
  ctx.fillText('70 Hz', passX0 + passW, baseY + 5)
  ctx.textAlign = 'right'
  ctx.fillStyle = 'rgba(146, 178, 214, 0.72)'
  ctx.fillText('76', width - padRight, baseY + 5)
}
