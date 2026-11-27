import { quantityFormat, type ChartSeries, type OverviewSlotMachine } from './overview'

// 统一跨平台字体栈，确保 macOS 与 Windows 桌面端渲染清晰一致。
export const OVERVIEW_SANS_FONT =
  "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif"
export const OVERVIEW_MONO_FONT =
  "'JetBrains Mono', 'SFMono-Regular', 'SF Mono', Consolas, 'Liberation Mono', monospace"

export interface ChartHover {
  index: number | null
  x: number
  y: number
}

const padLeft = 32
const padRight = 10

/** 将指针坐标换算为两张趋势图共用的时段命中区域。 */
export function hitChartBucket(x: number, width: number, count: number): number | null {
  if (!count || x < padLeft || x >= width - padRight) return null
  return Math.floor(((x - padLeft) * count) / (width - padLeft - padRight))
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
 * 绘制三机共用的检测量光环或单机占比弧。
 * Args: 画布、工位、全线总量、聚焦工位、动画时间。
 * Returns: 无。
 */
export function drawQuantityDial(
  canvas: HTMLCanvasElement,
  slots: OverviewSlotMachine[],
  total: number,
  focus: number | null,
  elapsedSec: number,
) {
  const prepared = prepareCanvas2D(canvas)
  if (!prepared) return
  const { ctx, width, height } = prepared
  ctx.clearRect(0, 0, width, height)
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
  haloGrad.addColorStop(0, 'rgba(68, 206, 255, 0.14)')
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

  // 累计原始条数确定每段边界，末段终点与整圆起点重合。
  const radius = Math.max(1, outerRadius - 10)
  const start = -Math.PI / 2
  const circle = 2 * Math.PI
  ctx.lineCap = 'butt'
  ctx.lineWidth = 6
  ctx.strokeStyle = 'rgba(125, 168, 204, .17)'
  ctx.beginPath()
  ctx.arc(centerX, centerY, radius, start, start + circle)
  ctx.stroke()
  let cumulative = 0
  for (const slot of slots) {
    const count = slot.counts?.total ?? 0
    if (!count || (focus !== null && slot.slotIndex !== focus)) continue
    const from = start + circle * (cumulative / total)
    cumulative += count
    ctx.strokeStyle = slot.color
    ctx.shadowColor = slot.color
    ctx.shadowBlur = 8
    ctx.beginPath()
    ctx.arc(centerX, centerY, radius, from, start + circle * (cumulative / total))
    ctx.stroke()
  }
  ctx.shadowBlur = 0

  // 绘制内圈反向微旋双对称扫描细弧。
  const innerRadius = Math.max(1, outerRadius - 20.5)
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

  const share = focus === null ? null : slots[focus - 1].share
  const value =
    focus === null ? quantityFormat.format(total) : share === null ? '—' : share.toFixed(1) + '%'
  ctx.textAlign = 'center'
  ctx.textBaseline = 'middle'
  ctx.font = `800 ${Math.round(Math.min(30, width / 4.8))}px ${OVERVIEW_MONO_FONT}`
  ctx.fillStyle = '#f2faff'
  ctx.fillText(value, centerX, centerY - 4, radius * 1.62)
  ctx.font = `600 11px ${OVERVIEW_SANS_FONT}`
  ctx.fillStyle = '#accde4'
  ctx.fillText(focus === null ? '检测总量' : '占全产线', centerX, centerY + 15)
}

/** 绘制真实时段的光学棱柱、趋势光带和十字准星。 */
export function drawOpticalTrendChart(
  canvas: HTMLCanvasElement,
  values: (number | null)[],
  labels: string[],
  currentIndex: number,
  hover: ChartHover,
  elapsedSec: number,
) {
  const prepared = prepareCanvas2D(canvas)
  if (!prepared || !values.length) return
  const { ctx, width, height } = prepared
  ctx.clearRect(0, 0, width, height)
  const bucketCount = values.length
  const padTop = 18
  const padBottom = 22
  const plotW = width - padLeft - padRight
  const plotH = Math.max(38, height - padTop - padBottom)
  const baseY = Math.round(padTop + plotH) + 0.5
  const maxVal = Math.max(1, ...values.map((value) => value ?? 0))
  const niceMax = Math.ceil((maxVal * 1.24) / 2) * 2
  const slotW = plotW / bucketCount
  const hasHover = hover.index !== null && values[hover.index] != null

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

  // 将每个已历经时段的实际数量投影到同一纵轴。
  interface SplinePoint {
    index: number
    x: number
    y: number
    barH: number
    rawCount: number
  }
  const splinePoints: SplinePoint[] = []
  let peakPoint: SplinePoint | null = null

  for (let idx = 0; idx < bucketCount; idx++) {
    const centerX = padLeft + slotW * (idx + 0.5)
    const rawCount = values[idx]
    if (rawCount === null) continue
    const barH = (rawCount / niceMax) * plotH
    const topY = baseY - barH
    const point: SplinePoint = {
      index: idx,
      x: centerX,
      y: topY,
      barH,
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

  // 绘制光学玻璃棱柱、晶棱高光、悬停倒影。
  const barW = Math.max(4.5, Math.min(11, slotW * 0.44))
  for (const pt of splinePoints) {
    if (pt.barH <= 0) continue
    const isHovered = hover.index === pt.index
    const alphaScale = hasHover ? (isHovered ? 1 : 0.34) : 1
    ctx.save()
    ctx.globalAlpha = alphaScale

    const barGrad = ctx.createLinearGradient(0, pt.y, 0, baseY)
    barGrad.addColorStop(0, isHovered ? '#aaf8ff' : '#4ec8ff')
    barGrad.addColorStop(0.54, 'rgba(46, 224, 164, 0.44)')
    barGrad.addColorStop(1, 'rgba(46, 224, 164, 0.02)')
    ctx.fillStyle = barGrad
    traceTopRoundedRect(ctx, pt.x - barW * 0.5, pt.y, barW, pt.barH, barW * 0.42)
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

    ctx.restore()
  }

  // 绘制平滑趋势光带、沿线巡游微光光子、峰值王冠与悬停十字准星。
  if (splinePoints.length > 0) {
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
    if (splinePoints.length > 1 && cycleU < 0.72) {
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
      ctx.fillText(quantityFormat.format(peakPoint.rawCount), peakX + 6, peakY)
    }

    if (hasHover) {
      const hovPt = splinePoints.find((pt) => pt.index === hover.index)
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
  ctx.fillText(labels[0], padLeft, baseY + 5)
  ctx.textAlign = 'right'
  ctx.fillText(labels[bucketCount - 1], width - padRight, baseY + 5)

  const currentX = padLeft + slotW * (currentIndex + 0.5)
  if (currentX > padLeft + 48 && currentX < width - 48) {
    ctx.textAlign = 'center'
    ctx.fillStyle = '#92eeff'
    ctx.fillText(labels[currentIndex], currentX, baseY + 5)
  }
}

/** 同轴绘制多机或两期数量曲线，空桶处断开路径。 */
export function drawComparisonChart(
  canvas: HTMLCanvasElement,
  series: ChartSeries[],
  labels: string[],
  hover: ChartHover,
) {
  const prepared = prepareCanvas2D(canvas)
  if (!prepared || !labels.length) return
  const { ctx, width, height } = prepared
  ctx.clearRect(0, 0, width, height)
  const top = 18
  const base = height - 22
  const slotWidth = (width - padLeft - padRight) / labels.length
  const maxValue = Math.max(2, ...series.flatMap((line) => line.values.map((value) => value ?? 0)))
  const ceiling = Math.ceil(maxValue / 2) * 2
  const xAt = (index: number) => padLeft + (index + 0.5) * slotWidth
  const yAt = (value: number) => base - ((base - top) * value) / ceiling

  ctx.font = `600 11px ${OVERVIEW_MONO_FONT}`
  ctx.textAlign = 'right'
  ctx.textBaseline = 'middle'
  for (const value of [0, ceiling / 2, ceiling]) {
    const y = yAt(value)
    ctx.fillStyle = '#839ab4'
    ctx.fillText(String(value), padLeft - 5, y)
    ctx.strokeStyle = 'rgba(145, 194, 236, .15)'
    ctx.setLineDash([2, 4])
    ctx.lineWidth = 1
    ctx.beginPath()
    ctx.moveTo(padLeft, y)
    ctx.lineTo(width - padRight, y)
    ctx.stroke()
  }

  for (const line of series) {
    ctx.save()
    ctx.strokeStyle = ctx.fillStyle = ctx.shadowColor = line.color
    ctx.shadowBlur = line.dashed ? 2 : 6
    ctx.lineWidth = line.dashed ? 1.5 : 2
    ctx.setLineDash(line.dashed ? [5, 4] : [])
    ctx.beginPath()
    let previousY: number | null = null
    line.values.forEach((value, index) => {
      if (value === null) {
        previousY = null
        return
      }
      const x = xAt(index)
      const y = yAt(value)
      if (previousY === null) ctx.moveTo(x, y)
      else ctx.bezierCurveTo(x - slotWidth / 2, previousY, x - slotWidth / 2, y, x, y)
      previousY = y
    })
    ctx.stroke()
    // 每个实测时段都留下采样点，周期初的单个点也能看到。
    line.values.forEach((value, index) => {
      if (value === null) return
      ctx.beginPath()
      ctx.arc(xAt(index), yAt(value), hover.index === index ? 3.6 : 1.6, 0, Math.PI * 2)
      ctx.fill()
    })
    ctx.restore()
  }

  if (hover.index !== null) {
    ctx.setLineDash([2, 3])
    ctx.strokeStyle = 'rgba(170, 229, 255, .56)'
    ctx.beginPath()
    ctx.moveTo(xAt(hover.index), top)
    ctx.lineTo(xAt(hover.index), base)
    const y = Math.min(base, Math.max(top, hover.y))
    ctx.moveTo(padLeft, y)
    ctx.lineTo(width - padRight, y)
    ctx.stroke()
  }
  ctx.setLineDash([])
  ctx.fillStyle = '#94aac1'
  ctx.textBaseline = 'top'
  ctx.textAlign = 'left'
  ctx.fillText(labels[0], padLeft, base + 5)
  ctx.textAlign = 'right'
  ctx.fillText(labels.at(-1)!, width - padRight, base + 5)
}
