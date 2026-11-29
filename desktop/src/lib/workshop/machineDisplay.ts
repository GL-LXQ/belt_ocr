import { CanvasTexture, SRGBColorSpace } from 'three'
import { machineStageLabels, type MachineStageKey, type OverviewSlotMachine } from '../overview'
import { OVERVIEW_MONO_FONT, OVERVIEW_SANS_FONT } from '../overviewCharts'

/** 绘制底座微仰黑晶屏，只在实际显示内容改变时上传纹理。 */
export function createMachineDisplay() {
  const canvas = document.createElement('canvas')
  canvas.width = 1024
  canvas.height = 128
  const ctx = canvas.getContext('2d')!
  const texture = new CanvasTexture(canvas)
  texture.colorSpace = SRGBColorSpace
  texture.anisotropy = 8
  let lastKey = ''

  function pill(x: number, y: number, w: number, h: number, tint: string) {
    ctx.beginPath()
    ctx.roundRect(x, y, w, h, 9)
    ctx.fillStyle = tint + '26'
    ctx.fill()
    ctx.strokeStyle = tint + '79'
    ctx.lineWidth = 1.5
    ctx.stroke()
  }

  function draw(slot: OverviewSlotMachine, stage: MachineStageKey, selected: boolean) {
    const { longText, serials, code3, code2 } = slot.ocrSlots
    const key = JSON.stringify([
      slot.slotCode,
      slot.name,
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
    if (!slot.configured) {
      ctx.fillStyle = '#080d13'
      ctx.fillRect(0, 0, canvas.width, canvas.height)
      ctx.fillStyle = '#667788'
      ctx.font = '700 37px ' + OVERVIEW_MONO_FONT
      ctx.fillText(slot.slotCode, 28, 64)
      ctx.textAlign = 'center'
      ctx.font = '600 44px ' + OVERVIEW_SANS_FONT
      ctx.fillText(machineStageLabels.unconfigured, canvas.width / 2, 64)
      texture.needsUpdate = true
      return
    }

    const inactive = stage === 'standby' || stage === 'disconnected'
    const accent = stage === 'fault' ? '#ff696c' : inactive ? '#a0afc3' : '#54e6bf'
    const glass = ctx.createLinearGradient(0, 0, 1024, 128)
    glass.addColorStop(0, selected ? '#10243d' : '#08111e')
    glass.addColorStop(0.55, '#0d1b2b')
    glass.addColorStop(1, '#08111e')
    ctx.fillStyle = glass
    ctx.fillRect(0, 0, 1024, 128)
    ctx.strokeStyle = selected ? '#5ce8ff' : '#455d74'
    ctx.lineWidth = selected ? 4 : 2
    ctx.strokeRect(3, 3, 1018, 122)
    pill(14, 10, 75, 49, '#54dfff')
    ctx.font = '800 37px ' + OVERVIEW_MONO_FONT
    ctx.fillStyle = '#8aeaff'
    ctx.fillText(slot.slotCode, 28, 36)
    ctx.font = '700 20px ' + OVERVIEW_SANS_FONT
    ctx.fillStyle = accent
    ctx.fillText('● ' + machineStageLabels[stage], 16, 79, 145)
    ctx.font = '600 20px ' + OVERVIEW_SANS_FONT
    let name = slot.name
    if (ctx.measureText(name).width > 147) {
      while (name.length && ctx.measureText(name + '…').width > 147) name = name.slice(0, -1)
      name += '…'
    }
    ctx.fillStyle = '#c2d5e9'
    ctx.fillText(name, 16, 105)
    ctx.fillStyle = '#33475e'
    for (const x of [171, 568, 838]) ctx.fillRect(x, 15, 2, 98)
    ctx.globalAlpha = slot.ocrDimmed ? 0.42 : 1
    ctx.font = '800 54px ' + OVERVIEW_MONO_FONT
    ctx.fillStyle = '#eff9ff'
    ctx.fillText(longText || '—', 188, 65, 365)
    ctx.font = '700 33px ' + OVERVIEW_MONO_FONT
    ctx.fillText(serials[0] || '—', 586, 38, 180)
    ctx.font = '700 22px ' + OVERVIEW_MONO_FONT
    ctx.fillStyle = '#81e3fa'
    if (slot.extraSerialCount) ctx.fillText('+' + slot.extraSerialCount, 773, 38, 52)
    pill(585, 65, 113, 44, '#7cecff')
    pill(712, 65, 91, 44, '#6ef2c4')
    ctx.font = '800 30px ' + OVERVIEW_MONO_FONT
    ctx.textAlign = 'center'
    ctx.fillStyle = '#7cecff'
    ctx.fillText(code3 || '—', 642, 88)
    ctx.fillStyle = '#6ef2c4'
    ctx.fillText(code2 || '—', 757, 88)
    ctx.globalAlpha = 1
    const review = slot.needsReview && stage !== 'fault'
    const badge =
      stage === 'fault'
        ? '故障'
        : review
          ? '待复核'
          : stage === 'disconnected'
            ? '离线'
            : inactive || stage === 'locked'
              ? machineStageLabels[stage]
              : '正常'
    const color = review ? '#ffc55b' : accent
    pill(858, 38, 144, 54, color)
    ctx.fillStyle = color
    ctx.textAlign = 'center'
    ctx.font = '800 29px ' + OVERVIEW_SANS_FONT
    ctx.fillText(badge, 930, 66, 132)
    texture.needsUpdate = true
  }
  return { texture, draw }
}
