import type { ChartSeries } from './overview'

export const OVERVIEW_SANS_FONT =
  "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif"
export const OVERVIEW_MONO_FONT = "'SFMono-Regular', Consolas, 'Liberation Mono', monospace"
export interface ChartHover {
  index: number | null
  x: number
  y: number
}
const minLeft = 32,
  right = 10

/** 将两张 Canvas 上的指针坐标换算成相同的相对时段。 */
export function hitChartBucket(x: number, width: number, count: number, left = minLeft) {
  if (!count || x < left || x >= width - right) return null
  return Math.floor(((x - left) * count) / (width - left - right))
}

function drawAxes(
  canvas: HTMLCanvasElement,
  labels: string[],
  maximum: number,
  hover: ChartHover,
  current?: number,
  large = false,
) {
  const { width, height } = canvas.getBoundingClientRect()
  if (width < 4 || height < 4) return null
  const ratio = Math.min(window.devicePixelRatio || 1, 2)
  if (canvas.width !== Math.round(width * ratio)) canvas.width = Math.round(width * ratio)
  if (canvas.height !== Math.round(height * ratio)) canvas.height = Math.round(height * ratio)
  const ctx = canvas.getContext('2d')
  if (!ctx) return null
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0)
  ctx.clearRect(0, 0, width, height)
  if (!labels.length) return null
  const base = height - (large ? 22 : 19),
    top = large ? 13 : 11
  const ceiling = Math.max(2, Math.ceil(maximum / 2) * 2)
  ctx.font = (large ? '12px ' : '10px ') + OVERVIEW_MONO_FONT
  const left = Math.max(minLeft, Math.ceil(ctx.measureText(String(ceiling)).width) + 8)
  if (width <= left + right) return null
  const step = (width - left - right) / labels.length
  const x = (index: number) => left + (index + 0.5) * step
  const y = (value: number) => base - (value / ceiling) * (base - top)
  ctx.fillStyle = '#d0e1ee'
  ctx.strokeStyle = 'rgba(211,233,248,.18)'
  ctx.lineWidth = 1
  ctx.textAlign = 'right'
  ctx.textBaseline = 'middle'
  ctx.setLineDash([3, 4])
  for (const tick of [0, ceiling / 2, ceiling]) {
    ctx.fillText(String(tick), left - 6, y(tick))
    ctx.beginPath()
    ctx.moveTo(left, y(tick))
    ctx.lineTo(width - right, y(tick))
    ctx.stroke()
  }
  ctx.textAlign = 'center'
  ctx.textBaseline = 'bottom'
  const every = Math.max(
    1,
    Math.ceil(labels.length / Math.max(2, Math.floor((width - left - right) / (large ? 54 : 45)))),
  )
  const minCurrentGap = large ? 40 : 34
  for (let i = 0; i < labels.length; i += every) {
    if (current === undefined || Math.abs(x(i) - x(current)) >= minCurrentGap)
      ctx.fillText(labels[i], x(i), height - 1)
  }
  if (current !== undefined) {
    ctx.fillStyle = '#9cfaff'
    ctx.fillText(labels[current], x(current), height - 1)
    ctx.fillRect(x(current) - 2, base - 1, 4, 2)
  }
  if (hover.index !== null) {
    ctx.beginPath()
    ctx.moveTo(x(hover.index), top)
    ctx.lineTo(x(hover.index), base)
    ctx.strokeStyle = '#dff7ff'
    ctx.stroke()
  }
  ctx.setLineDash([])
  return { ctx, x, y, base, step, left }
}

/** 绘制已发生时段的检测量，当前桶使用冰川青渐变，未来桶留空。 */
export function drawTrendChart(
  canvas: HTMLCanvasElement,
  values: (number | null)[],
  labels: string[],
  current: number,
  hover: ChartHover,
  large = false,
) {
  const plot = drawAxes(
    canvas,
    labels,
    Math.max(0, ...values.map((value) => value ?? 0)),
    hover,
    current,
    large,
  )
  if (!plot) return
  const { ctx, x, y, base, step } = plot
  const width = Math.max(2, step * 0.6)
  for (const [i, value] of values.entries()) {
    if (value === null || value === 0) continue
    const top = y(value)
    const gradient = ctx.createLinearGradient(0, top, 0, base)
    const active = i === current || i === hover.index
    gradient.addColorStop(0, active ? '#adffff' : '#dbeeffdc')
    gradient.addColorStop(1, active ? '#18bdd8' : '#9ec3df52')
    ctx.fillStyle = gradient
    ctx.beginPath()
    const radius = Math.min(width / 2, 5, base - top)
    ctx.roundRect(x(i) - width / 2, top, width, base - top, [radius, radius, 0, 0])
    ctx.fill()
  }
  return plot.left
}

/** 同轴绘制多机或两期平滑面积线，每段填充在首末实测桶处闭合。 */
export function drawComparisonChart(
  canvas: HTMLCanvasElement,
  series: ChartSeries[],
  labels: string[],
  hover: ChartHover,
  large = false,
) {
  const plot = drawAxes(
    canvas,
    labels,
    Math.max(0, ...series.flatMap((line) => line.values.map((value) => value ?? 0))),
    hover,
    undefined,
    large,
  )
  if (!plot) return
  const { ctx, x, y, base, step } = plot
  for (const line of series) {
    const fill = ctx.createLinearGradient(0, 0, 0, base)
    fill.addColorStop(0, line.color + '57')
    fill.addColorStop(1, line.color + '04')
    ctx.fillStyle = fill
    ctx.strokeStyle = line.color
    ctx.lineWidth = large ? 2.5 : 2
    ctx.setLineDash(line.dashed ? [5, 4] : [])
    let start = 0
    let lastY: number | null = null
    for (let i = 0; i <= line.values.length; i++) {
      const value = line.values[i]
      if (value == null) {
        if (lastY !== null) {
          ctx.stroke()
          ctx.lineTo(x(i - 1), base)
          ctx.lineTo(x(start), base)
          ctx.closePath()
          ctx.fill()
          lastY = null
        }
        continue
      }
      const nextY = y(value)
      if (lastY === null) {
        start = i
        ctx.beginPath()
        ctx.moveTo(x(i), nextY)
      } else ctx.bezierCurveTo(x(i) - step / 2, lastY, x(i) - step / 2, nextY, x(i), nextY)
      lastY = nextY
    }
    ctx.setLineDash([])
    ctx.fillStyle = line.color
    line.values.forEach((value, i) => {
      if (value === null) return
      ctx.beginPath()
      ctx.arc(
        x(i),
        y(value),
        hover.index === i ? (large ? 4.4 : 3.6) : large ? 2.2 : 1.7,
        0,
        2 * Math.PI,
      )
      ctx.fill()
    })
  }
  return plot.left
}
