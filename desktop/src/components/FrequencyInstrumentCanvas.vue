<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

export interface FrequencyWavePoint {
  cycleId: string
  label: string
  hz: number | null
  durationSec: number | null
  needsReview: boolean
}

interface Props {
  currentHz: number | null
  points: FrequencyWavePoint[]
  busy: boolean
  hasFailure: boolean
  needsReview: boolean
  cycleKey?: string
}

const props = withDefaults(defineProps<Props>(), {
  cycleKey: '',
})

const containerRef = ref<HTMLDivElement | null>(null)
const canvasRef = ref<HTMLCanvasElement | null>(null)
const hoverIndex = ref<number | null>(null)
const hoverTipLeft = ref(42)

// 120Hz 二阶弹簧阻尼锁频状态。
const motion = {
  pos: 140,
  vel: 0,
  target: 140,
  mode: 'locked' as 'locked' | 'flight' | 'sweeping' | 'unlocked',
  flightDir: 1,
  recoilX: 0,
  recoilVel: 0,
  impactFlash: 0,
  waveProg: 1,
}

let renderedPoints: (FrequencyWavePoint & { x: number; y: number; miss: boolean })[] = []
let rafId = 0
let lastMs = 0
let resizeObserver: ResizeObserver | null = null

// 计算历史有效频率均值作为扁弧和波形的基准中心。
const meanHz = computed(() => {
  const valid = props.points
    .map((point) => point.hz)
    .filter((hz): hz is number => hz !== null && Number.isFinite(hz))
  if (valid.length > 0) {
    return valid.reduce((sum, val) => sum + val, 0) / valid.length
  }
  return props.currentHz ?? 140
})

const hoveredPoint = computed(() =>
  hoverIndex.value !== null ? renderedPoints[hoverIndex.value] ?? null : null,
)

const hoverLabel = computed(() => {
  const pt = hoveredPoint.value
  if (!pt) return ''
  const hzText = pt.miss ? '缺频' : `${pt.hz!.toFixed(1)} Hz`
  const secText = pt.durationSec !== null ? ` · ${pt.durationSec.toFixed(2)}s` : ''
  return `${pt.label} · ${hzText}${secText}`
})

// 触发一次丝滑加速飞旋至目标频率的阻尼止挡锁频动效。
function triggerLockMotion(targetHz: number) {
  const diff = targetHz - motion.pos
  const dir = Math.abs(diff) < 0.05 ? 1 : Math.sign(diff)
  const dist = Math.max(Math.abs(diff), 3.6)
  motion.target = targetHz
  motion.flightDir = dir
  motion.pos = targetHz - dir * dist
  motion.vel = dir * 10.5
  motion.mode = 'flight'
}

// 推进二阶弹簧阻尼物理状态。
function stepPhysics(dt: number, tSec: number) {
  const isMiss = props.currentHz === null
  const subDt = dt * 0.5

  for (let s = 0; s < 2; s++) {
    if (props.busy) {
      motion.mode = 'sweeping'
      const sweepTarget = meanHz.value + Math.sin(tSec * 9.0) * 3.2 + Math.cos(tSec * 3.9) * 0.9
      const acc = (sweepTarget - motion.pos) * 70 - motion.vel * 5.2
      motion.vel += acc * subDt
      motion.pos += motion.vel * subDt
    } else if (isMiss || props.hasFailure) {
      motion.mode = 'unlocked'
      const idleTarget = meanHz.value + Math.sin(tSec * 0.8) * 0.2
      const acc = (idleTarget - motion.pos) * 14 - motion.vel * 5.8
      motion.vel += acc * subDt
      motion.pos += motion.vel * subDt
    } else if (motion.mode === 'flight') {
      const remain = Math.abs(motion.pos - motion.target)
      const desiredSpeed = Math.min(26, 12.5 + remain * 4.4)
      motion.vel += (motion.flightDir * desiredSpeed - motion.vel) * Math.min(1, subDt * 18)
      motion.pos += motion.vel * subDt

      const offset = motion.pos - motion.target
      if (Math.sign(offset) === motion.flightDir || Math.abs(offset) < 0.015) {
        motion.mode = 'locked'
        motion.vel = motion.flightDir * 1.8
        motion.recoilVel = motion.flightDir * 58
        motion.impactFlash = 1.0
        motion.waveProg = 0.001
      }
    } else {
      const err = motion.target - motion.pos
      const acc = err * 420 - motion.vel * 20
      motion.vel += acc * subDt
      motion.pos += motion.vel * subDt
      if (Math.abs(err) < 0.0004 && Math.abs(motion.vel) < 0.003) {
        motion.pos = motion.target
        motion.vel = 0
      }
    }

    const recoilAcc = (0 - motion.recoilX) * 820 - motion.recoilVel * 32
    motion.recoilVel += recoilAcc * subDt
    motion.recoilX += motion.recoilVel * subDt
  }

  motion.impactFlash *= Math.exp(-dt * 7.2)
  if (motion.impactFlash < 0.003) motion.impactFlash = 0
  if (motion.waveProg > 0 && motion.waveProg < 1) {
    motion.waveProg = Math.min(1, motion.waveProg + dt * 2.0)
  }
}

// 绘制自适应高度的一体化光学频率主仪：滚轮大字 + 扁弧天文标尺 + 离散激光探针幕。
function drawInstrument(tSec: number) {
  const canvas = canvasRef.value
  if (!canvas) return
  const rect = canvas.getBoundingClientRect()
  if (rect.width < 10 || rect.height < 10) return

  const dpr = Math.min(window.devicePixelRatio || 1, 2)
  const cw = Math.round(rect.width * dpr)
  const ch = Math.round(rect.height * dpr)
  if (canvas.width !== cw || canvas.height !== ch) {
    canvas.width = cw
    canvas.height = ch
  }

  const ctx = canvas.getContext?.('2d')
  if (!ctx) return
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)

  const W = rect.width
  const H = rect.height
  ctx.clearRect(0, 0, W, H)

  // 根据容器高度动态缩放三段垂直比例，保证紧凑全屏下不重叠不裁切。
  const scale = Math.max(0.72, Math.min(1, H / 230))
  const heroFontPx = Math.round(44 * scale)
  const dotFontPx = Math.round(40 * scale)
  const unitFontPx = Math.max(10, Math.round(12 * scale))
  const deltaFontPx = Math.max(9, Math.round(10 * scale))

  const cx = W * 0.5
  const isMiss = props.currentHz === null
  const isWarn =
    isMiss ||
    props.needsReview ||
    (props.currentHz !== null && Math.abs(props.currentHz - meanHz.value) > 0.65)
  const accent = props.hasFailure ? '#E0636B' : isWarn ? '#E5AA4E' : '#62C6F7'
  const accentTip = props.hasFailure ? '#FFA3AA' : isWarn ? '#FFE1A8' : '#B8F0FF'

  // 绘制中央极淡光学纵轴参考线。
  const axisGrad = ctx.createLinearGradient(0, 10, 0, H - 10)
  axisGrad.addColorStop(0, 'transparent')
  axisGrad.addColorStop(0.35, 'rgba(184, 240, 255, 0.08)')
  axisGrad.addColorStop(0.62, 'rgba(184, 240, 255, 0.14)')
  axisGrad.addColorStop(1, 'transparent')
  ctx.strokeStyle = axisGrad
  ctx.lineWidth = 0.75
  ctx.beginPath()
  ctx.moveTo(cx + 0.5, 10)
  ctx.lineTo(cx + 0.5, H - 10)
  ctx.stroke()

  // 1. 绘制顶部无框大字频率主读数。
  const heroY = Math.max(26, Math.min(58, H * 0.185))
  const rx = cx + motion.recoilX
  const auraR = Math.min(W * 0.38, 170)
  const auraGrad = ctx.createRadialGradient(rx, heroY, 6, rx, heroY, auraR)
  auraGrad.addColorStop(
    0,
    props.hasFailure
      ? 'rgba(224,99,107,0.14)'
      : isWarn
        ? 'rgba(229,170,78,0.13)'
        : `rgba(98,198,247,${(0.13 + motion.impactFlash * 0.14).toFixed(3)})`,
  )
  auraGrad.addColorStop(0.55, 'rgba(98, 198, 247, 0.025)')
  auraGrad.addColorStop(1, 'transparent')
  ctx.fillStyle = auraGrad
  ctx.fillRect(0, 0, W, heroY + Math.round(52 * scale))

  if (props.hasFailure) {
    ctx.font = `600 ${Math.round(24 * scale)}px "JetBrains Mono", monospace`
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillStyle = '#FFA3AA'
    ctx.fillText('离线', rx, heroY)
  } else if (isMiss && !props.busy) {
    ctx.font = `500 ${Math.round(30 * scale)}px "JetBrains Mono", monospace`
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillStyle = '#E5AA4E'
    ctx.fillText('— — . —', rx, heroY)
    ctx.font = `500 ${Math.max(9.5, Math.round(10.5 * scale))}px "Inter", sans-serif`
    ctx.fillStyle = 'rgba(229, 170, 78, 0.85)'
    ctx.fillText(props.needsReview ? '缺频 · 待复核' : '暂无频率', rx, heroY + Math.round(22 * scale))
  } else {
    const val = Math.max(0, motion.pos)
    const speedBlur = Math.min(1, Math.abs(motion.vel) / 22)
    const intStr = String(Math.floor(val))
    const tenths = val * 10
    const tInt = Math.floor(tenths)
    const tFrac = tenths - tInt

    ctx.save()
    ctx.textBaseline = 'alphabetic'
    ctx.font = `600 ${heroFontPx}px "JetBrains Mono", monospace`
    const intW = ctx.measureText(intStr).width
    ctx.font = `400 ${heroFontPx}px "JetBrains Mono", monospace`
    const dotW = ctx.measureText('.').width
    const decW = ctx.measureText('8').width
    ctx.font = `500 ${unitFontPx}px "JetBrains Mono", monospace`
    const unitW = ctx.measureText('Hz').width

    const totalW = intW + dotW * 0.78 + decW + 8 + unitW
    let curX = rx - totalW * 0.5
    const baseY = heroY + Math.round(14 * scale)

    ctx.font = `600 ${heroFontPx}px "JetBrains Mono", monospace`
    ctx.textAlign = 'left'
    ctx.fillStyle = '#F7FAFF'
    ctx.shadowColor = 'rgba(184, 240, 255, 0.22)'
    ctx.shadowBlur = 14
    ctx.globalAlpha = 1 - speedBlur * 0.16
    ctx.fillText(intStr, curX, baseY)
    curX += intW

    ctx.font = `400 ${dotFontPx}px "JetBrains Mono", monospace`
    ctx.fillStyle = 'rgba(184, 240, 255, 0.72)'
    ctx.shadowBlur = 0
    ctx.fillText('.', curX - 2, baseY)
    curX += dotW * 0.78

    // 连续纵滚小数位。
    const rollStep = Math.round(40 * scale)
    const fadeRange = Math.round(38 * scale)
    ctx.save()
    ctx.beginPath()
    ctx.rect(curX - 4, baseY - Math.round(38 * scale), decW + 8, Math.round(43 * scale))
    ctx.clip()
    ctx.font = `500 ${heroFontPx}px "JetBrains Mono", monospace`
    for (let off = -1; off <= 1; off++) {
      const digit = (((tInt + off) % 10) + 10) % 10
      const dy = baseY + (off - tFrac) * rollStep
      const fade = Math.max(0, 1 - Math.abs(dy - baseY) / fadeRange)
      if (fade < 0.04) continue
      ctx.globalAlpha = fade * (1 - speedBlur * 0.22)
      ctx.fillStyle = isWarn ? '#FFE1A8' : '#B8F0FF'
      ctx.shadowColor = isWarn ? 'rgba(229,170,78,0.35)' : 'rgba(98,198,247,0.45)'
      ctx.shadowBlur = 10
      ctx.fillText(String(digit), curX, dy)
    }
    ctx.restore()
    curX += decW + 7

    ctx.globalAlpha = 1
    ctx.shadowBlur = 0
    ctx.font = `500 ${unitFontPx}px "JetBrains Mono", monospace`
    ctx.fillStyle = '#8294B0'
    ctx.fillText('Hz', curX, baseY - 2)

    const delta = (props.currentHz ?? motion.target) - meanHz.value
    const deltaText = props.busy ? '测频中' : `${delta >= 0 ? '+' : ''}${delta.toFixed(1)}`
    ctx.font = `500 ${deltaFontPx}px "JetBrains Mono", monospace`
    ctx.fillStyle = props.busy
      ? '#B8F0FF'
      : isWarn
        ? '#E5AA4E'
        : 'rgba(184, 240, 255, 0.72)'
    ctx.fillText(deltaText, curX, baseY - Math.round(19 * scale))
    ctx.restore()
  }

  // 2. 绘制中段大曲率扁弧天文光学标尺。
  const arcTopY = Math.max(heroY + Math.round(34 * scale), Math.min(118, H * 0.435))
  const chordHalf = W * 0.46
  const sagitta = Math.round(20 * scale)
  const arcR = (chordHalf * chordHalf + sagitta * sagitta) / (2 * sagitta)
  const arcCY = arcTopY + arcR
  const maxAng = Math.asin(Math.min(0.95, chordHalf / arcR))
  const spanHz = 2.6
  const radPerHz = maxAng / spanHz
  const hzToAngle = (hzVal: number) => -Math.PI / 2 + (hzVal - motion.pos) * radPerHz

  ctx.save()
  const baseArcGrad = ctx.createLinearGradient(12, 0, W - 12, 0)
  baseArcGrad.addColorStop(0, 'transparent')
  baseArcGrad.addColorStop(0.18, 'rgba(184, 240, 255, 0.14)')
  baseArcGrad.addColorStop(0.5, 'rgba(184, 240, 255, 0.34)')
  baseArcGrad.addColorStop(0.82, 'rgba(184, 240, 255, 0.14)')
  baseArcGrad.addColorStop(1, 'transparent')
  ctx.strokeStyle = baseArcGrad
  ctx.lineWidth = 1.0
  ctx.beginPath()
  ctx.arc(cx, arcCY, arcR, -Math.PI / 2 - maxAng, -Math.PI / 2 + maxAng)
  ctx.stroke()

  ctx.strokeStyle = 'rgba(255, 255, 255, 0.055)'
  ctx.lineWidth = 0.65
  ctx.beginPath()
  ctx.arc(
    cx,
    arcCY,
    arcR - Math.round(13 * scale),
    -Math.PI / 2 - maxAng * 0.92,
    -Math.PI / 2 + maxAng * 0.92,
  )
  ctx.stroke()

  // 绘制稳态区间光弧带。
  const safeStart = Math.max(-Math.PI / 2 - maxAng, hzToAngle(meanHz.value - 0.6))
  const safeEnd = Math.min(-Math.PI / 2 + maxAng, hzToAngle(meanHz.value + 0.6))
  if (safeEnd > safeStart) {
    ctx.strokeStyle = isMiss ? 'rgba(229, 170, 78, 0.22)' : 'rgba(98, 198, 247, 0.2)'
    ctx.lineWidth = 4.5
    ctx.beginPath()
    ctx.arc(cx, arcCY, arcR - 2.25, safeStart, safeEnd)
    ctx.stroke()

    ctx.strokeStyle = isMiss ? 'rgba(229, 170, 78, 0.8)' : 'rgba(184, 240, 255, 0.85)'
    ctx.lineWidth = 1.4
    ctx.shadowColor = isMiss ? '#E5AA4E' : '#62C6F7'
    ctx.shadowBlur = 7
    ctx.beginPath()
    ctx.arc(cx, arcCY, arcR, safeStart, safeEnd)
    ctx.stroke()
    ctx.shadowBlur = 0
  }

  // 绘制弧面微米刻度与切向光流拖影。
  const smear = Math.min(1, Math.abs(motion.vel) / 24)
  const dirSign = motion.vel >= 0 ? 1 : -1
  const tMin = Math.floor((motion.pos - spanHz) * 10)
  const tMax = Math.ceil((motion.pos + spanHz) * 10)
  ctx.font = '500 8.5px "JetBrains Mono", monospace'
  ctx.textAlign = 'center'
  ctx.textBaseline = 'middle'

  for (let t = tMin; t <= tMax; t++) {
    const val = t / 10
    const rel = (val - motion.pos) / spanHz
    if (Math.abs(rel) > 0.99) continue
    const ang = -Math.PI / 2 + rel * maxAng
    const edgeFade = Math.pow(Math.cos(rel * Math.PI * 0.5), 1.3)
    const isInt = t % 10 === 0
    const isHalf = t % 5 === 0
    const len = (isInt ? 12 : isHalf ? 8 : 4) * scale
    const cosA = Math.cos(ang)
    const sinA = Math.sin(ang)

    if (smear > 0.08 && (isInt || isHalf)) {
      const trailAng = -dirSign * smear * 0.055 * (isInt ? 1 : 0.6)
      ctx.strokeStyle = `rgba(184, 240, 255, ${(edgeFade * smear * 0.34).toFixed(3)})`
      ctx.lineWidth = isInt ? 4.5 : 2.2
      ctx.beginPath()
      ctx.arc(
        cx,
        arcCY,
        arcR - len * 0.45,
        Math.min(ang, ang + trailAng),
        Math.max(ang, ang + trailAng),
      )
      ctx.stroke()
    }

    ctx.strokeStyle = isInt
      ? `rgba(235, 250, 255, ${(0.92 * edgeFade).toFixed(3)})`
      : isHalf
        ? `rgba(176, 224, 248, ${(0.55 * edgeFade).toFixed(3)})`
        : `rgba(126, 138, 158, ${(0.34 * edgeFade).toFixed(3)})`
    ctx.lineWidth = isInt ? 1.2 : 0.75
    ctx.beginPath()
    ctx.moveTo(cx + cosA * (arcR + (isInt ? 2.5 : 0)), arcCY + sinA * (arcR + (isInt ? 2.5 : 0)))
    ctx.lineTo(cx + cosA * (arcR - len), arcCY + sinA * (arcR - len))
    ctx.stroke()

    if (isInt && Math.abs(rel) < 0.84) {
      const rTxt = arcR - Math.round(20 * scale)
      ctx.save()
      ctx.translate(cx + cosA * rTxt, arcCY + sinA * rTxt)
      ctx.rotate(ang + Math.PI / 2)
      ctx.fillStyle = `rgba(168, 226, 252, ${(0.74 * edgeFade).toFixed(3)})`
      ctx.fillText(val.toFixed(0), 0, 0)
      ctx.restore()
    }
  }

  // 锁频瞬间沿弧线向两端扩散的冰白水银光波。
  if (motion.waveProg > 0 && motion.waveProg < 1) {
    const ease = 1 - Math.pow(1 - motion.waveProg, 3)
    const wAlpha = Math.pow(1 - motion.waveProg, 1.4)
    const sweep = ease * maxAng
    ctx.strokeStyle = `rgba(220, 249, 255, ${(wAlpha * 0.95).toFixed(3)})`
    ctx.lineWidth = 2.0
    ctx.shadowColor = '#B8F0FF'
    ctx.shadowBlur = 10
    for (const side of [-1, 1]) {
      const a0 = -Math.PI / 2 + side * Math.max(0, sweep - 0.085)
      const a1 = -Math.PI / 2 + side * Math.min(maxAng, sweep)
      ctx.beginPath()
      ctx.arc(cx, arcCY, arcR, Math.min(a0, a1), Math.max(a0, a1))
      ctx.stroke()
    }
    ctx.shadowBlur = 0
  }

  // 中央菱形光学准星针。
  const needleH = Math.round(8.5 * scale)
  ctx.fillStyle = motion.impactFlash > 0.25 ? '#FFFFFF' : accentTip
  ctx.shadowColor = accent
  ctx.shadowBlur = 10 + motion.impactFlash * 10
  ctx.beginPath()
  ctx.moveTo(cx, arcTopY - 1.5)
  ctx.lineTo(cx - 4.2, arcTopY - needleH)
  ctx.lineTo(cx + 4.2, arcTopY - needleH)
  ctx.closePath()
  ctx.fill()
  ctx.beginPath()
  ctx.arc(cx, arcTopY, 2.0, 0, Math.PI * 2)
  ctx.fillStyle = '#FFFFFF'
  ctx.fill()
  ctx.shadowBlur = 0
  ctx.restore()

  // 3. 绘制下方 18 轮离散激光探针幕 + 底部 X 轴坐标圆点 + 首尾周期号。
  drawStemSpectrum(ctx, W, H, arcTopY, scale, tSec)
}

// 绘制下方 18 轮离散激光探针幕与 X 轴坐标圆点。
function drawStemSpectrum(
  ctx: CanvasRenderingContext2D,
  W: number,
  H: number,
  arcTopY: number,
  scale: number,
  tSec: number,
) {
  const padL = 40
  const padR = 16
  const specTop = arcTopY + Math.round(28 * scale)
  const axisY = Math.round(H - 18) + 0.5
  const specBot = axisY - 6
  const uW = Math.max(24, W - padL - padR)
  const uH = Math.max(22, specBot - specTop)

  const baseMean = meanHz.value
  const validHz = props.points
    .map((p) => p.hz)
    .filter((v): v is number => v !== null && Number.isFinite(v))
  const spread = Math.max(
    1.5,
    ...validHz.map((v) => Math.abs(v - baseMean) * 1.25),
  )
  const minHz = baseMean - spread
  const maxHz = baseMean + spread
  const hzY = (v: number) =>
    specTop + (1 - Math.max(0.08, Math.min(0.92, (v - minHz) / (maxHz - minHz)))) * uH
  const meanY = Math.round(hzY(baseMean)) + 0.5

  // 绘制稳态微光带、均值虚线与左侧 Y 轴刻度。
  ctx.fillStyle = 'rgba(98, 198, 247, 0.03)'
  ctx.fillRect(padL, hzY(baseMean + 0.6), uW, hzY(baseMean - 0.6) - hzY(baseMean + 0.6))

  ctx.strokeStyle = 'rgba(255, 255, 255, 0.08)'
  ctx.lineWidth = 0.75
  ctx.setLineDash([2.5, 4])
  ctx.beginPath()
  ctx.moveTo(padL, meanY)
  ctx.lineTo(W - padR, meanY)
  ctx.stroke()
  ctx.setLineDash([])

  ctx.font = '400 8.5px "JetBrains Mono", monospace'
  ctx.textAlign = 'right'
  ctx.textBaseline = 'middle'
  ctx.fillStyle = 'rgba(155, 174, 200, 0.52)'
  ctx.fillText((baseMean + spread * 0.8).toFixed(1), padL - 6, specTop + 3)
  ctx.fillStyle = 'rgba(184, 240, 255, 0.78)'
  ctx.fillText(baseMean.toFixed(1), padL - 6, meanY)
  ctx.fillStyle = 'rgba(155, 174, 200, 0.52)'
  ctx.fillText((baseMean - spread * 0.8).toFixed(1), padL - 6, specBot - 2)

  // 绘制底部 X 轴基线与左右金属端帽。
  ctx.save()
  const xLineGrad = ctx.createLinearGradient(padL - 4, 0, W - padR + 4, 0)
  xLineGrad.addColorStop(0, 'rgba(255, 255, 255, 0.08)')
  xLineGrad.addColorStop(0.2, 'rgba(184, 240, 255, 0.18)')
  xLineGrad.addColorStop(0.8, 'rgba(184, 240, 255, 0.2)')
  xLineGrad.addColorStop(1, 'rgba(184, 240, 255, 0.32)')
  ctx.strokeStyle = xLineGrad
  ctx.lineWidth = 0.75
  ctx.beginPath()
  ctx.moveTo(padL - 3, axisY)
  ctx.lineTo(W - padR + 3, axisY)
  ctx.moveTo(padL - 3, axisY - 2.5)
  ctx.lineTo(padL - 3, axisY + 2.5)
  ctx.moveTo(W - padR + 3, axisY - 2.5)
  ctx.lineTo(W - padR + 3, axisY + 2.5)
  ctx.stroke()
  ctx.restore()

  const sourcePoints = props.points.slice(-18)
  if (!sourcePoints.length) {
    renderedPoints = []
    ctx.font = '400 10px "Inter", sans-serif'
    ctx.textAlign = 'center'
    ctx.fillStyle = 'rgba(155, 174, 200, 0.62)'
    ctx.fillText('暂无历史频率曲线', padL + uW * 0.5, meanY - 6)
    return
  }

  const denom = Math.max(1, sourcePoints.length - 1)
  const stepX = sourcePoints.length === 1 ? 0 : uW / denom
  const pts = sourcePoints.map((pt, idx) => ({
    ...pt,
    x: sourcePoints.length === 1 ? padL + uW : padL + idx * stepX,
    y: pt.hz === null ? meanY : hzY(pt.hz),
    miss: pt.hz === null,
  }))
  renderedPoints = pts

  const last = pts[pts.length - 1]!
  const solid = pts.filter((pt) => !pt.miss)
  const recentStart = Math.max(0, pts.length - 6)

  // 绘制微雾填充、平滑激光曲线与垂直渐隐激光探针。
  if (solid.length > 1) {
    const traceAt = (dy: number) => {
      ctx.beginPath()
      ctx.moveTo(solid[0]!.x, solid[0]!.y + dy)
      for (let i = 0; i < solid.length - 1; i++) {
        const p0 = solid[i]!
        const p1 = solid[i + 1]!
        const mx = (p0.x + p1.x) * 0.5
        ctx.bezierCurveTo(mx, p0.y + dy, mx, p1.y + dy, p1.x, p1.y + dy)
      }
    }

    ctx.save()
    traceAt(0)
    ctx.lineTo(solid[solid.length - 1]!.x, axisY)
    ctx.lineTo(solid[0]!.x, axisY)
    ctx.closePath()
    const mistGrad = ctx.createLinearGradient(0, specTop, 0, axisY)
    mistGrad.addColorStop(0, 'rgba(98, 198, 247, 0.14)')
    mistGrad.addColorStop(0.65, 'rgba(98, 198, 247, 0.035)')
    mistGrad.addColorStop(1, 'transparent')
    ctx.fillStyle = mistGrad
    ctx.fill()
    ctx.restore()

    ctx.save()
    traceAt(3.5)
    ctx.strokeStyle = 'rgba(98, 198, 247, 0.14)'
    ctx.lineWidth = 0.85
    ctx.stroke()
    ctx.restore()

    ctx.save()
    traceAt(0)
    const lineGrad = ctx.createLinearGradient(solid[0]!.x, 0, solid[solid.length - 1]!.x, 0)
    lineGrad.addColorStop(0, 'rgba(98, 198, 247, 0.28)')
    lineGrad.addColorStop(0.58, 'rgba(98, 198, 247, 0.88)')
    lineGrad.addColorStop(1, '#F2FDFF')
    ctx.shadowColor = 'rgba(98, 198, 247, 0.55)'
    ctx.shadowBlur = 7
    ctx.strokeStyle = lineGrad
    ctx.lineWidth = 1.55
    ctx.stroke()
    ctx.restore()
  }

  // 绘制对齐真实周期的垂直渐隐探针、曲线节点与 X 轴坐标圆点。
  pts.forEach((pt, idx) => {
    const isLast = idx === pts.length - 1
    const isRecent = idx >= recentStart
    const isActive = idx === hoverIndex.value
    const px = Math.round(pt.x) + 0.5

    // 垂直渐隐激光探针。
    ctx.save()
    if (pt.miss) {
      ctx.strokeStyle = isActive ? 'rgba(229, 170, 78, 0.78)' : 'rgba(229, 170, 78, 0.36)'
      ctx.lineWidth = 0.85
      ctx.setLineDash([2, 2.5])
      ctx.beginPath()
      ctx.moveTo(px, pt.y + 4)
      ctx.lineTo(px, axisY - 2.5)
      ctx.stroke()
      ctx.setLineDash([])
    } else {
      const stemGrad = ctx.createLinearGradient(0, pt.y + 2.5, 0, axisY - 2)
      if (isActive) {
        stemGrad.addColorStop(
          0,
          pt.needsReview ? 'rgba(255, 224, 166, 0.92)' : 'rgba(224, 250, 255, 0.92)',
        )
        stemGrad.addColorStop(
          1,
          pt.needsReview ? 'rgba(229, 170, 78, 0.28)' : 'rgba(98, 198, 247, 0.28)',
        )
        ctx.lineWidth = 1.1
      } else if (pt.needsReview) {
        stemGrad.addColorStop(0, 'rgba(229, 170, 78, 0.52)')
        stemGrad.addColorStop(1, 'rgba(229, 170, 78, 0.08)')
        ctx.lineWidth = 0.9
      } else if (isRecent) {
        stemGrad.addColorStop(0, 'rgba(184, 240, 255, 0.44)')
        stemGrad.addColorStop(1, 'rgba(98, 198, 247, 0.07)')
        ctx.lineWidth = 0.85
      } else {
        stemGrad.addColorStop(0, 'rgba(98, 198, 247, 0.24)')
        stemGrad.addColorStop(1, 'rgba(98, 198, 247, 0.035)')
        ctx.lineWidth = 0.75
      }
      ctx.strokeStyle = stemGrad
      ctx.beginPath()
      ctx.moveTo(px, pt.y + 2.5)
      ctx.lineTo(px, axisY - 2)
      ctx.stroke()
    }
    ctx.restore()

    // 曲线采样空心微光节点。
    if (!isLast) {
      ctx.save()
      ctx.beginPath()
      ctx.arc(
        pt.x,
        pt.y,
        isActive ? 3.4 : pt.needsReview ? 2.3 : isRecent ? 2.1 : 1.65,
        0,
        Math.PI * 2,
      )
      ctx.fillStyle = '#121926'
      ctx.fill()
      ctx.strokeStyle = isActive
        ? '#FFFFFF'
        : pt.needsReview
          ? '#E5AA4E'
          : isRecent
            ? 'rgba(184, 240, 255, 0.88)'
            : 'rgba(98, 198, 247, 0.48)'
      ctx.lineWidth = isActive ? 1.35 : isRecent ? 1.1 : 0.9
      ctx.stroke()
      ctx.restore()
    }

    // 底部 X 轴坐标圆点。
    ctx.save()
    if (pt.miss) {
      ctx.beginPath()
      ctx.arc(pt.x, axisY, 2.2, 0, Math.PI * 2)
      ctx.fillStyle = '#121926'
      ctx.fill()
      ctx.strokeStyle = '#E5AA4E'
      ctx.lineWidth = 1.1
      ctx.stroke()
    } else {
      const dotR = isActive ? 2.3 : isLast ? 2.1 : isRecent ? 1.65 : 1.3
      ctx.beginPath()
      ctx.arc(pt.x, axisY, dotR, 0, Math.PI * 2)
      ctx.fillStyle = pt.needsReview
        ? '#E5AA4E'
        : isLast || isActive
          ? '#FFFFFF'
          : isRecent
            ? '#B8F0FF'
            : 'rgba(126, 152, 184, 0.46)'
      ctx.fill()
    }
    if (isActive || (isLast && hoverIndex.value === null)) {
      ctx.beginPath()
      ctx.arc(pt.x, axisY, 4.2, 0, Math.PI * 2)
      ctx.strokeStyle = pt.needsReview ? 'rgba(229, 170, 78, 0.72)' : 'rgba(184, 240, 255, 0.65)'
      ctx.lineWidth = 0.85
      ctx.stroke()
    }
    ctx.restore()
  })

  // 末端最新采样点脉冲光环。
  if (last.miss) {
    ctx.save()
    ctx.beginPath()
    ctx.arc(last.x, last.y, 3.6, 0, Math.PI * 2)
    ctx.fillStyle = '#121926'
    ctx.fill()
    ctx.strokeStyle = '#E5AA4E'
    ctx.lineWidth = 1.4
    ctx.stroke()
    ctx.restore()
  } else {
    const pulse = 0.72 + Math.sin(tSec * 2.8) * 0.28
    ctx.beginPath()
    ctx.arc(last.x, last.y, 6.2 * pulse, 0, Math.PI * 2)
    ctx.fillStyle = `rgba(184, 240, 255, ${(0.18 * pulse).toFixed(3)})`
    ctx.fill()
    ctx.beginPath()
    ctx.arc(last.x, last.y, 3.4, 0, Math.PI * 2)
    ctx.strokeStyle = 'rgba(184, 240, 255, 0.78)'
    ctx.lineWidth = 1.05
    ctx.stroke()
    ctx.beginPath()
    ctx.arc(last.x, last.y, 1.8, 0, Math.PI * 2)
    ctx.fillStyle = '#FFFFFF'
    ctx.fill()
  }

  // 悬停水平参考准线。
  if (hoverIndex.value !== null && pts[hoverIndex.value]) {
    const hp = pts[hoverIndex.value]!
    ctx.strokeStyle = hp.miss ? 'rgba(229,170,78,0.36)' : 'rgba(184,240,255,0.28)'
    ctx.lineWidth = 0.75
    ctx.beginPath()
    ctx.moveTo(padL, Math.round(hp.y) + 0.5)
    ctx.lineTo(W - padR, Math.round(hp.y) + 0.5)
    ctx.stroke()
  }

  // X 轴下方极简首尾周期编号。
  const lblY = axisY + 9.5
  ctx.font = '400 8.5px "JetBrains Mono", monospace'
  ctx.textBaseline = 'middle'
  ctx.textAlign = 'left'
  ctx.fillStyle = 'rgba(155, 174, 200, 0.62)'
  ctx.fillText(pts[0]!.label, pts[0]!.x - 2, lblY)
  if (pts.length > 1) {
    ctx.textAlign = 'right'
    ctx.fillStyle = last.miss ? 'rgba(229, 170, 78, 0.85)' : 'rgba(184, 240, 255, 0.84)'
    ctx.fillText(last.label, last.x + 2, lblY)
  }
}

// 响应鼠标悬停并定位最近周期采样点。
function onMouseMove(event: MouseEvent) {
  if (!renderedPoints.length || !containerRef.value) return
  const rect = containerRef.value.getBoundingClientRect()
  const my = event.clientY - rect.top
  if (my < rect.height * 0.45) {
    hoverIndex.value = null
    return
  }
  const mx = event.clientX - rect.left
  let best = 0
  let minDist = Infinity
  renderedPoints.forEach((pt, idx) => {
    const dist = Math.abs(mx - pt.x)
    if (dist < minDist) {
      minDist = dist
      best = idx
    }
  })
  hoverIndex.value = best
  hoverTipLeft.value = Math.max(40, Math.min(rect.width - 154, renderedPoints[best]!.x - 70))
}

function onMouseLeave() {
  hoverIndex.value = null
}

function loop(now: number) {
  const dt = Math.min(0.032, Math.max(0.001, (now - lastMs) / 1000))
  lastMs = now
  const tSec = now / 1000
  stepPhysics(dt, tSec)
  drawInstrument(tSec)
  rafId = requestAnimationFrame(loop)
}

watch(
  () => [props.currentHz, props.cycleKey] as const,
  ([hz]) => {
    if (hz !== null && Number.isFinite(hz)) {
      triggerLockMotion(hz)
    }
  },
)

onMounted(() => {
  const initVal = props.currentHz ?? meanHz.value
  motion.pos = initVal
  motion.target = initVal
  lastMs = performance.now()
  drawInstrument(lastMs / 1000)
  rafId = requestAnimationFrame(loop)
  if (typeof ResizeObserver !== 'undefined' && containerRef.value) {
    resizeObserver = new ResizeObserver(() => drawInstrument(performance.now() / 1000))
    resizeObserver.observe(containerRef.value)
  }
})

onBeforeUnmount(() => {
  if (rafId) cancelAnimationFrame(rafId)
  resizeObserver?.disconnect()
})
</script>

<template>
  <div
    ref="containerRef"
    class="instrument-bay"
    @mousemove="onMouseMove"
    @mouseleave="onMouseLeave"
  >
    <canvas ref="canvasRef" class="instrument-canvas" aria-label="实时频率主仪与近期走势" />
    <div v-if="hoverLabel" class="wave-hud" :style="{ left: `${hoverTipLeft}px` }" role="status">
      {{ hoverLabel }}
    </div>
  </div>
</template>

<style scoped>
.instrument-bay {
  position: relative;
  min-height: 0;
  height: 100%;
  border-radius: 8px;
  border: 1px solid #243248;
  background:
    radial-gradient(ellipse 75% 55% at 50% 24%, rgb(36 86 134 / 28%), transparent 72%),
    linear-gradient(180deg, #161f2f 0%, #101723 100%);
  box-shadow: inset 0 2px 8px rgb(0 0 0 / 35%);
  overflow: hidden;
  cursor: crosshair;
}

.instrument-canvas {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  display: block;
}

.wave-hud {
  position: absolute;
  bottom: clamp(44px, 26%, 72px);
  padding: 3px 8px;
  border-radius: 4px;
  background: rgb(16 23 35 / 96%);
  border: 1px solid rgb(184 240 255 / 36%);
  font-family: 'JetBrains Mono', 'SFMono-Regular', Consolas, monospace;
  font-variant-numeric: tabular-nums;
  font-size: 10.5px;
  color: #f7faff;
  pointer-events: none;
  white-space: nowrap;
  box-shadow: 0 8px 20px rgb(0 0 0 / 45%);
  z-index: 10;
}
</style>
