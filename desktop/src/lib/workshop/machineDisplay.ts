import { CanvasTexture, LinearFilter, LinearMipmapNearestFilter, SRGBColorSpace } from 'three'
import { machineStageLabels, type MachineStageKey, type OverviewSlotMachine } from '../overview'
import { OVERVIEW_MONO_FONT, OVERVIEW_SANS_FONT } from '../overviewCharts'

const DISPLAY_WIDTH = 1880
const DISPLAY_HEIGHT = 200
// 使用 2 的幂多级自定义 Mipmap，各分辨率档位均由原生字体引擎直接栅格化，避开 WebGL 盒式降采样发糊。
const MIP_LEVELS = [
  { width: 2048, height: 256 },
  { width: 1024, height: 128 },
  { width: 512, height: 64 },
  { width: 256, height: 32 },
] as const

/** 绘制与 9.4:1 物理屏面严格等比的高清黑晶屏，仅在内容变化时按分级 Mipmap 上传纹理。 */
export function createMachineDisplay(maxAnisotropy = 8) {
  const levels = MIP_LEVELS.map(({ width, height }) => {
    const canvas = document.createElement('canvas')
    canvas.width = width
    canvas.height = height
    return { canvas, ctx: canvas.getContext('2d')!, width, height }
  })
  const texture = new CanvasTexture(levels[0].canvas)
  texture.mipmaps = levels.map((level) => level.canvas)
  texture.generateMipmaps = false
  texture.colorSpace = SRGBColorSpace
  texture.anisotropy = Math.min(16, Math.max(1, maxAnisotropy))
  // 单层最邻近 Mip + 双线性采样，让全景/高分屏/特写各自命中对应清晰度档位。
  texture.minFilter = LinearMipmapNearestFilter
  texture.magFilter = LinearFilter
  let lastKey = ''

  function roundedFill(
    ctx: CanvasRenderingContext2D,
    x: number,
    y: number,
    w: number,
    h: number,
    radius: number,
    fill: string,
  ) {
    ctx.beginPath()
    ctx.roundRect(x, y, w, h, radius)
    ctx.fillStyle = fill
    ctx.fill()
  }

  // 按真实字符宽度等比缩字号，避免长规格码被横向压扁变形。
  function setFittedMonoFont(
    ctx: CanvasRenderingContext2D,
    text: string,
    weight: number,
    maxSize: number,
    minSize: number,
    maxWidth: number,
  ) {
    ctx.font = `${weight} ${maxSize}px ${OVERVIEW_MONO_FONT}`
    const measured = ctx.measureText(text).width
    if (measured <= maxWidth || measured <= 0) return maxSize
    const fitted = Math.max(minSize, Math.floor((maxSize * maxWidth) / measured))
    ctx.font = `${weight} ${fitted}px ${OVERVIEW_MONO_FONT}`
    return fitted
  }

  function drawSubCodeBadge(
    ctx: CanvasRenderingContext2D,
    x: number,
    y: number,
    w: number,
    h: number,
    accent: string,
    text: string,
  ) {
    roundedFill(ctx, x, y, w, h, 10, accent + '21')
    roundedFill(ctx, x, y + 8, 5, h - 16, 3, accent)
    ctx.textAlign = 'center'
    ctx.font = `700 48px ${OVERVIEW_MONO_FONT}`
    ctx.fillStyle = text === '—' ? '#587088' : accent
    ctx.fillText(text, x + w / 2 + 2, y + h / 2 + 2)
  }

  function drawLevel(
    ctx: CanvasRenderingContext2D,
    width: number,
    height: number,
    slot: OverviewSlotMachine,
    stage: MachineStageKey,
    selected: boolean,
  ) {
    const { longText, serials, code3, code2 } = slot.ocrSlots
    ctx.setTransform(width / DISPLAY_WIDTH, 0, 0, height / DISPLAY_HEIGHT, 0, 0)
    ctx.textBaseline = 'middle'
    ctx.textAlign = 'left'

    // 未配置工位保持休眠暗屏与极淡仪表面板内框。
    if (!slot.configured) {
      const dormant = ctx.createLinearGradient(0, 0, DISPLAY_WIDTH, 0)
      dormant.addColorStop(0, '#070c12')
      dormant.addColorStop(0.5, '#0b121b')
      dormant.addColorStop(1, '#070c12')
      ctx.fillStyle = dormant
      ctx.fillRect(0, 0, DISPLAY_WIDTH, DISPLAY_HEIGHT)
      ctx.strokeStyle = 'rgba(92, 116, 140, 0.34)'
      ctx.lineWidth = 2.5
      ctx.beginPath()
      ctx.roundRect(5, 5, DISPLAY_WIDTH - 10, DISPLAY_HEIGHT - 10, 10)
      ctx.stroke()
      roundedFill(ctx, 18, 30, 7, 140, 4, '#38485a')
      ctx.fillStyle = '#75889c'
      ctx.font = `700 58px ${OVERVIEW_MONO_FONT}`
      ctx.fillText(slot.slotCode, 50, 102)
      ctx.textAlign = 'center'
      ctx.fillStyle = '#7a8ea3'
      ctx.font = `600 62px ${OVERVIEW_SANS_FONT}`
      ctx.fillText(machineStageLabels.unconfigured, DISPLAY_WIDTH / 2, 102)
      return
    }

    const inactive = stage === 'standby' || stage === 'disconnected'
    const review = slot.needsReview && stage !== 'fault'
    const statusColor =
      stage === 'fault'
        ? '#ff696e'
        : review
          ? '#ffc55b'
          : inactive
            ? '#9cb0c4'
            : stage === 'scanning'
              ? '#52e4ff'
              : '#54e6bf'

    // 深邃 OLED 纯黑底板与克制顶缘微光，最大化白字反差。
    const glass = ctx.createLinearGradient(0, 0, DISPLAY_WIDTH, 0)
    glass.addColorStop(0, selected ? '#0b1e34' : '#050c16')
    glass.addColorStop(0.5, selected ? '#102946' : '#091626')
    glass.addColorStop(1, selected ? '#0b1e34' : '#050c16')
    ctx.fillStyle = glass
    ctx.fillRect(0, 0, DISPLAY_WIDTH, DISPLAY_HEIGHT)

    const sheen = ctx.createLinearGradient(0, 4, 0, 48)
    sheen.addColorStop(0, 'rgba(150, 228, 255, 0.045)')
    sheen.addColorStop(1, 'rgba(150, 228, 255, 0)')
    ctx.fillStyle = sheen
    ctx.fillRect(6, 6, DISPLAY_WIDTH - 12, 42)

    ctx.strokeStyle = selected ? '#5ce8ff' : '#324d69'
    ctx.lineWidth = selected ? 5 : 2.5
    ctx.beginPath()
    ctx.roundRect(5, 5, DISPLAY_WIDTH - 10, DISPLAY_HEIGHT - 10, 10)
    ctx.stroke()

    // 1. 左段：状态竖灯 + 干净大号工位编号（与头顶名称胶囊解耦不重复）。
    roundedFill(ctx, 18, 26, 8, 148, 4, statusColor)
    ctx.textAlign = 'center'
    ctx.font = `700 72px ${OVERVIEW_MONO_FONT}`
    ctx.fillStyle = inactive ? '#8ea8c2' : selected ? '#a4f3ff' : '#7ae3ff'
    ctx.fillText(slot.slotCode, 102, 103)

    // 分栏细竖线。
    ctx.fillStyle = 'rgba(116, 164, 206, 0.24)'
    for (const x of [176, 1136, 1588]) ctx.fillRect(x, 28, 2, 144)

    // 2. 中左主码区：等比缩放字号并采用利落 700 字重，缩小时笔画间隙不粘连。
    ctx.globalAlpha = slot.ocrDimmed ? 0.42 : 1
    ctx.textAlign = 'left'
    const primary = longText || '—'
    setFittedMonoFont(ctx, primary, 700, 80, 48, 916)
    ctx.fillStyle = longText ? '#f5fbff' : '#587088'
    ctx.fillText(primary, 204, 104)

    // 3. 中右副码区：放大 8位流水码与下排 3位/2位色标，全景下仍保有清晰像素高度。
    const serial = serials[0] || '—'
    const serialMaxW = slot.extraSerialCount ? 304 : 396
    setFittedMonoFont(ctx, serial, 600, 60, 42, serialMaxW)
    ctx.fillStyle = serials[0] ? '#def0fd' : '#587088'
    ctx.fillText(serial, 1166, 58)
    if (slot.extraSerialCount) {
      const extraText = '+' + slot.extraSerialCount
      roundedFill(ctx, 1480, 30, 84, 54, 10, 'rgba(92, 224, 255, 0.16)')
      ctx.textAlign = 'center'
      ctx.font = `700 36px ${OVERVIEW_MONO_FONT}`
      ctx.fillStyle = '#7fe8ff'
      ctx.fillText(extraText, 1522, 58)
    }
    drawSubCodeBadge(ctx, 1166, 112, 180, 60, '#7cecff', code3 || '—')
    drawSubCodeBadge(ctx, 1366, 112, 152, 60, '#6ef2c4', code2 || '—')
    ctx.globalAlpha = 1

    // 4. 右段：单一醒目状态胶囊（带同色状态点）。
    const statusLabel =
      stage === 'fault'
        ? '故障'
        : review
          ? '待复核'
          : stage === 'disconnected'
            ? '离线'
            : inactive || stage === 'locked' || stage === 'scanning'
              ? machineStageLabels[stage]
              : '正常'
    roundedFill(ctx, 1616, 46, 238, 108, 16, statusColor + '1e')
    ctx.strokeStyle = statusColor + '75'
    ctx.lineWidth = 2.5
    ctx.beginPath()
    ctx.roundRect(1616, 46, 238, 108, 16)
    ctx.stroke()

    ctx.font = `700 48px ${OVERVIEW_SANS_FONT}`
    const labelW = ctx.measureText(statusLabel).width
    const dotRadius = 8
    const gap = 14
    const groupStart = 1616 + (238 - (dotRadius * 2 + gap + labelW)) / 2
    ctx.beginPath()
    ctx.arc(groupStart + dotRadius, 100, dotRadius, 0, Math.PI * 2)
    ctx.fillStyle = statusColor
    ctx.fill()
    ctx.textAlign = 'left'
    ctx.fillStyle = statusColor
    ctx.fillText(statusLabel, groupStart + dotRadius * 2 + gap, 102)
  }

  function draw(slot: OverviewSlotMachine, stage: MachineStageKey, selected: boolean) {
    const { longText, serials, code3, code2 } = slot.ocrSlots
    const key = JSON.stringify([
      slot.slotCode,
      stage,
      slot.needsReview,
      selected,
      longText,
      serials[0],
      slot.extraSerialCount,
      code3,
      code2,
      slot.ocrDimmed,
    ])
    if (key === lastKey) return
    lastKey = key
    for (const level of levels) {
      drawLevel(level.ctx, level.width, level.height, slot, stage, selected)
    }
    texture.needsUpdate = true
  }
  return { texture, draw }
}
