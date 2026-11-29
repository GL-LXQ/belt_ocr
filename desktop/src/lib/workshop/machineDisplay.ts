import { CanvasTexture, SRGBColorSpace } from 'three'
import { machineStageLabels, type MachineStageKey, type OverviewSlotMachine } from '../overview'
import { OVERVIEW_MONO_FONT, OVERVIEW_SANS_FONT } from '../overviewCharts'

const DISPLAY_WIDTH = 1880
const DISPLAY_HEIGHT = 200

/** 绘制与 9.4:1 物理屏面严格等比的高清黑晶屏，仅在内容变化时上传纹理。 */
export function createMachineDisplay() {
  const canvas = document.createElement('canvas')
  canvas.width = DISPLAY_WIDTH
  canvas.height = DISPLAY_HEIGHT
  const ctx = canvas.getContext('2d')!
  const texture = new CanvasTexture(canvas)
  texture.colorSpace = SRGBColorSpace
  texture.anisotropy = 8
  let lastKey = ''

  function roundedFill(x: number, y: number, w: number, h: number, radius: number, fill: string) {
    ctx.beginPath()
    ctx.roundRect(x, y, w, h, radius)
    ctx.fillStyle = fill
    ctx.fill()
  }

  // 按真实字符宽度等比缩字号，避免长规格码被横向压扁变形。
  function setFittedMonoFont(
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
    x: number,
    y: number,
    w: number,
    h: number,
    accent: string,
    text: string,
  ) {
    roundedFill(x, y, w, h, 10, accent + '21')
    roundedFill(x, y + 8, 5, h - 16, 3, accent)
    ctx.textAlign = 'center'
    ctx.font = `800 44px ${OVERVIEW_MONO_FONT}`
    ctx.fillStyle = text === '—' ? '#587088' : accent
    ctx.fillText(text, x + w / 2 + 2, y + h / 2 + 2)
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
      roundedFill(18, 30, 7, 140, 4, '#38485a')
      ctx.fillStyle = '#75889c'
      ctx.font = `700 58px ${OVERVIEW_MONO_FONT}`
      ctx.fillText(slot.slotCode, 50, 102)
      ctx.textAlign = 'center'
      ctx.fillStyle = '#7a8ea3'
      ctx.font = `600 62px ${OVERVIEW_SANS_FONT}`
      ctx.fillText(machineStageLabels.unconfigured, DISPLAY_WIDTH / 2, 102)
      texture.needsUpdate = true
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

    // 深邃 OLED 底板与顶部极轻玻璃反光带。
    const glass = ctx.createLinearGradient(0, 0, DISPLAY_WIDTH, 0)
    glass.addColorStop(0, selected ? '#0d223b' : '#060f1c')
    glass.addColorStop(0.5, selected ? '#122c4a' : '#0c1b2e')
    glass.addColorStop(1, selected ? '#0d223b' : '#060f1c')
    ctx.fillStyle = glass
    ctx.fillRect(0, 0, DISPLAY_WIDTH, DISPLAY_HEIGHT)

    const sheen = ctx.createLinearGradient(0, 4, 0, 56)
    sheen.addColorStop(0, 'rgba(150, 228, 255, 0.085)')
    sheen.addColorStop(1, 'rgba(150, 228, 255, 0)')
    ctx.fillStyle = sheen
    ctx.fillRect(6, 6, DISPLAY_WIDTH - 12, 50)

    ctx.strokeStyle = selected ? '#5ce8ff' : '#35506c'
    ctx.lineWidth = selected ? 5 : 2.5
    ctx.beginPath()
    ctx.roundRect(5, 5, DISPLAY_WIDTH - 10, DISPLAY_HEIGHT - 10, 10)
    ctx.stroke()

    // 1. 左段：状态竖灯 + 干净大号工位编号（与头顶名称胶囊解耦不重复）。
    roundedFill(18, 26, 8, 148, 4, statusColor)
    ctx.textAlign = 'center'
    ctx.font = `800 68px ${OVERVIEW_MONO_FONT}`
    ctx.fillStyle = inactive ? '#8ea8c2' : selected ? '#a4f3ff' : '#7ae3ff'
    ctx.fillText(slot.slotCode, 102, 103)

    // 分栏细竖线。
    ctx.fillStyle = 'rgba(116, 164, 206, 0.24)'
    for (const x of [178, 1138, 1592]) ctx.fillRect(x, 28, 2, 144)

    // 2. 中左主码区：等比缩放字号，大号饱满绝不横向压扁。
    ctx.globalAlpha = slot.ocrDimmed ? 0.42 : 1
    ctx.textAlign = 'left'
    const primary = longText || '—'
    setFittedMonoFont(primary, 800, 76, 46, 896)
    ctx.fillStyle = longText ? '#f2faff' : '#587088'
    ctx.fillText(primary, 212, 104)

    // 3. 中右副码区：8位流水码 + 其余条数角标，下排清爽无硬框 3位/2位色标。
    const serial = serials[0] || '—'
    const serialMaxW = slot.extraSerialCount ? 300 : 390
    setFittedMonoFont(serial, 700, 54, 38, serialMaxW)
    ctx.fillStyle = serials[0] ? '#d8eefc' : '#587088'
    ctx.fillText(serial, 1170, 62)
    if (slot.extraSerialCount) {
      const extraText = '+' + slot.extraSerialCount
      roundedFill(1482, 34, 82, 50, 10, 'rgba(92, 224, 255, 0.16)')
      ctx.textAlign = 'center'
      ctx.font = `700 34px ${OVERVIEW_MONO_FONT}`
      ctx.fillStyle = '#7fe8ff'
      ctx.fillText(extraText, 1523, 61)
    }
    drawSubCodeBadge(1170, 114, 174, 54, '#7cecff', code3 || '—')
    drawSubCodeBadge(1364, 114, 146, 54, '#6ef2c4', code2 || '—')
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
    roundedFill(1622, 50, 228, 100, 16, statusColor + '1e')
    ctx.strokeStyle = statusColor + '6e'
    ctx.lineWidth = 2.5
    ctx.beginPath()
    ctx.roundRect(1622, 50, 228, 100, 16)
    ctx.stroke()

    ctx.font = `800 44px ${OVERVIEW_SANS_FONT}`
    const labelW = ctx.measureText(statusLabel).width
    const dotRadius = 8
    const gap = 14
    const groupStart = 1622 + (228 - (dotRadius * 2 + gap + labelW)) / 2
    ctx.beginPath()
    ctx.arc(groupStart + dotRadius, 100, dotRadius, 0, Math.PI * 2)
    ctx.fillStyle = statusColor
    ctx.fill()
    ctx.textAlign = 'left'
    ctx.fillStyle = statusColor
    ctx.fillText(statusLabel, groupStart + dotRadius * 2 + gap, 102)
    texture.needsUpdate = true
  }
  return { texture, draw }
}
