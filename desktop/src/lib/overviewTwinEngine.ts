import * as THREE from 'three'
import { OVERVIEW_MONO_FONT, OVERVIEW_SANS_FONT } from './overviewCharts'
import {
  OVERVIEW_BELT_CODE_BATCHES,
  OVERVIEW_DEFAULT_SLOTS,
  type OverviewBeltBatch,
  type OverviewSlotMachine,
  type OverviewSlotState,
  type OverviewSummary,
} from './overviewDemo'

export type MachineStageKey =
  | 'unconfigured'
  | 'disconnected'
  | 'standby'
  | 'retract'
  | 'swap'
  | 'tension'
  | 'scanning'
  | 'locked_pass'
  | 'locked_fail'

export interface MachineOverlayFrame {
  machineId: number
  slotState: OverviewSlotState
  enabled: boolean
  stageKey: MachineStageKey
  stageLabel: string
  progress: number
  liveHz: number
  badgeX: number
  badgeY: number
  badgeVisible: boolean
  sideX: number
  sideY: number
  sideVisible: boolean
}

export interface TwinFrameOverlay {
  tourProgress: number
  machines: MachineOverlayFrame[]
}

export interface CycleLockedEvent {
  machineId: number
  isFail: boolean
  frequencyHz: number
}

export interface OverviewTwinCallbacks {
  onSelectMachine: (machineId: number | null) => void
  onHoverMachine: (machineId: number | null) => void
  onTourChange: (active: boolean) => void
  onCycleLocked: (event: CycleLockedEvent) => void
  onPhotonArrived: (isFail: boolean) => void
  onFrameOverlay: (overlay: TwinFrameOverlay) => void
}

export interface OverviewTwinEngine {
  setSelectedMachine: (machineId: number | null) => void
  setHoveredMachine: (machineId: number | null) => void
  setTouring: (active: boolean) => void
  syncSlots: (slots: readonly OverviewSlotMachine[]) => void
  updateSummary: (summary: OverviewSummary) => void
  resize: () => void
  pause: () => void
  resume: () => void
  dispose: () => void
}

// 3D 皮带机核心机械几何常量。
const SMALL_ROLLER_RADIUS = 0.2
const LARGE_ROLLER_RADIUS = 0.39
const ROLLER_CENTER_Y = 1.02
const LEFT_ROLLER_X = -0.82
const RIGHT_ROLLER_RETRACTED_X = 0.46
const RIGHT_ROLLER_EXTENDED_X = 1.0
const BELT_THICKNESS = 0.032
const BELT_WIDTH = 0.34
const BELT_REPEAT_WORLD_LEN = 3.25
const CAMERA_COLUMN_X = 0.16

const BELT_TOP_SEGS = 22
const BELT_RIGHT_SEGS = 24
const BELT_BOT_SEGS = 16
const BELT_LEFT_SEGS = 18
const BELT_STATION_COUNT = BELT_TOP_SEGS + BELT_RIGHT_SEGS + BELT_BOT_SEGS + BELT_LEFT_SEGS
const PHOTON_TAIL_SEGS = 16
const TOUR_DURATION_MS = 6500

const STAGE_LABEL_MAP: Record<MachineStageKey, string> = {
  unconfigured: '未配置',
  disconnected: '未连接',
  standby: '已停用',
  retract: '松带',
  swap: '换带',
  tension: '张紧',
  scanning: '采图',
  locked_pass: '合格',
  locked_fail: '复核',
}

function easeInOutCubic(progress: number): number {
  const clamped = Math.min(1, Math.max(0, progress))
  return clamped < 0.5 ? 4 * clamped * clamped * clamped : 1 - Math.pow(-2 * clamped + 2, 3) * 0.5
}

function easeOutCubic(progress: number): number {
  const clamped = Math.min(1, Math.max(0, progress))
  return 1 - Math.pow(1 - clamped, 3)
}

function easeInQuad(progress: number): number {
  const clamped = Math.min(1, Math.max(0, progress))
  return clamped * clamped
}

// 构造带倒角圆角的工业精密块体几何体。
function createBeveledBox(
  width: number,
  height: number,
  depth: number,
  radius = 0.036,
  bevel = 0.016,
): THREE.ExtrudeGeometry {
  const shape = new THREE.Shape()
  const halfW = Math.max(0.01, width * 0.5 - bevel)
  const halfH = Math.max(0.01, height * 0.5 - bevel)
  const cornerR = Math.min(radius, halfW * 0.45, halfH * 0.45)

  shape.moveTo(-halfW + cornerR, -halfH)
  shape.lineTo(halfW - cornerR, -halfH)
  shape.quadraticCurveTo(halfW, -halfH, halfW, -halfH + cornerR)
  shape.lineTo(halfW, halfH - cornerR)
  shape.quadraticCurveTo(halfW, halfH, halfW - cornerR, halfH)
  shape.lineTo(-halfW + cornerR, halfH)
  shape.quadraticCurveTo(-halfW, halfH, -halfW, halfH - cornerR)
  shape.lineTo(-halfW, -halfH + cornerR)
  shape.quadraticCurveTo(-halfW, -halfH, -halfW + cornerR, -halfH)

  const geo = new THREE.ExtrudeGeometry(shape, {
    depth: Math.max(0.015, depth - bevel * 2),
    bevelEnabled: true,
    bevelThickness: bevel,
    bevelSize: bevel,
    bevelSegments: 2,
  })
  geo.center()
  return geo
}

// 创建暗棚无影摄影棚柔光箱环境贴图。
function createDarkStudioEnvTarget(renderer: THREE.WebGLRenderer): THREE.WebGLRenderTarget {
  const pmrem = new THREE.PMREMGenerator(renderer)
  pmrem.compileEquirectangularShader()
  const envScene = new THREE.Scene()
  envScene.background = new THREE.Color(0x0b1220)

  const addSoftbox = (
    width: number,
    height: number,
    colorHex: number,
    pos: [number, number, number],
    lookAt: [number, number, number],
  ) => {
    const mat = new THREE.MeshBasicMaterial({ color: colorHex, side: THREE.DoubleSide })
    const geo = new THREE.PlaneGeometry(width, height)
    const mesh = new THREE.Mesh(geo, mat)
    mesh.position.set(pos[0], pos[1], pos[2])
    mesh.lookAt(lookAt[0], lookAt[1], lookAt[2])
    envScene.add(mesh)
  }

  addSoftbox(28, 28, 0x060a12, [0, -7, 0], [0, 0, 0])
  addSoftbox(16, 9, 0x8ad8ff, [0, 9, 2], [0, 0, 0])
  addSoftbox(12, 6, 0x3f88ff, [-11, 5, 4], [0, 1, 0])
  addSoftbox(12, 6, 0x3ee4b4, [11, 4, -3], [0, 1, 0])
  addSoftbox(14, 4, 0xd8f4ff, [0, 3, -10], [0, 1, 0])
  addSoftbox(15, 7, 0x7cb4e8, [2, 4.5, 11], [0, 1, 0])

  const renderTarget = pmrem.fromScene(envScene, 0.04)
  envScene.traverse((obj) => {
    if (obj instanceof THREE.Mesh) {
      obj.geometry.dispose()
      if (obj.material instanceof THREE.Material) obj.material.dispose()
    }
  })
  pmrem.dispose()
  return renderTarget
}

// 绘制暗棚精密测绘网格地坪纹理。
function createDarkFloorTexture(): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 1024
  canvas.height = 1024
  const ctx = canvas.getContext('2d')!

  ctx.fillStyle = '#090f1a'
  ctx.fillRect(0, 0, 1024, 1024)

  ctx.strokeStyle = 'rgba(130, 200, 255, 0.06)'
  ctx.lineWidth = 1
  const step = 64
  for (let pos = 0; pos <= 1024; pos += step) {
    ctx.beginPath()
    ctx.moveTo(pos, 0)
    ctx.lineTo(pos, 1024)
    ctx.stroke()
    ctx.beginPath()
    ctx.moveTo(0, pos)
    ctx.lineTo(1024, pos)
    ctx.stroke()
  }

  ctx.fillStyle = 'rgba(154, 224, 255, 0.16)'
  for (let posY = 0; posY <= 1024; posY += step * 2) {
    for (let posX = 0; posX <= 1024; posX += step * 2) {
      ctx.fillRect(posX - 3, posY - 0.5, 6, 1)
      ctx.fillRect(posX - 0.5, posY - 3, 1, 6)
    }
  }

  const texture = new THREE.CanvasTexture(canvas)
  texture.wrapS = THREE.RepeatWrapping
  texture.wrapT = THREE.RepeatWrapping
  texture.repeat.set(7, 7)
  return texture
}

function createContactShadowTexture(): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 128
  const ctx = canvas.getContext('2d')!
  ctx.clearRect(0, 0, 256, 128)
  ctx.save()
  ctx.scale(1, 0.5)
  const grad = ctx.createRadialGradient(128, 128, 18, 128, 128, 120)
  grad.addColorStop(0, 'rgba(8, 16, 32, 0.44)')
  grad.addColorStop(0.55, 'rgba(12, 24, 46, 0.18)')
  grad.addColorStop(1, 'rgba(12, 24, 46, 0)')
  ctx.fillStyle = grad
  ctx.fillRect(0, 0, 256, 256)
  ctx.restore()
  return new THREE.CanvasTexture(canvas)
}

function createSoftParticleTexture(): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 64
  canvas.height = 64
  const ctx = canvas.getContext('2d')!
  const grad = ctx.createRadialGradient(32, 32, 2, 32, 32, 30)
  grad.addColorStop(0, 'rgba(255,255,255,1)')
  grad.addColorStop(0.38, 'rgba(255,255,255,0.55)')
  grad.addColorStop(1, 'rgba(255,255,255,0)')
  ctx.fillStyle = grad
  ctx.fillRect(0, 0, 64, 64)
  return new THREE.CanvasTexture(canvas)
}

function createPedestalRingTexture(isOuter: boolean): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 512
  canvas.height = 512
  const ctx = canvas.getContext('2d')!
  ctx.clearRect(0, 0, 512, 512)
  ctx.translate(256, 256)

  if (isOuter) {
    ctx.strokeStyle = 'rgba(255,255,255,0.42)'
    ctx.lineWidth = 1.6
    ctx.beginPath()
    ctx.arc(0, 0, 232, 0, Math.PI * 2)
    ctx.stroke()

    for (let tickIdx = 0; tickIdx < 72; tickIdx++) {
      const angle = (tickIdx / 72) * Math.PI * 2
      const isMajor = tickIdx % 6 === 0
      ctx.strokeStyle = isMajor ? 'rgba(255,255,255,0.88)' : 'rgba(255,255,255,0.34)'
      ctx.lineWidth = isMajor ? 2.2 : 1.1
      ctx.beginPath()
      ctx.moveTo(Math.cos(angle) * 232, Math.sin(angle) * 232)
      ctx.lineTo(Math.cos(angle) * (isMajor ? 214 : 223), Math.sin(angle) * (isMajor ? 214 : 223))
      ctx.stroke()
    }
  } else {
    ctx.strokeStyle = 'rgba(255,255,255,0.68)'
    ctx.lineWidth = 2.6
    for (let segIdx = 0; segIdx < 4; segIdx++) {
      const a0 = segIdx * Math.PI * 0.5 + 0.22
      const a1 = a0 + Math.PI * 0.34
      ctx.beginPath()
      ctx.arc(0, 0, 198, a0, a1)
      ctx.stroke()
    }
  }
  return new THREE.CanvasTexture(canvas)
}

function createCrownRingTexture(isInner: boolean): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 256
  const ctx = canvas.getContext('2d')!
  ctx.clearRect(0, 0, 256, 256)
  ctx.translate(128, 128)

  if (!isInner) {
    ctx.strokeStyle = 'rgba(255,255,255,0.48)'
    ctx.lineWidth = 1.6
    ctx.beginPath()
    ctx.arc(0, 0, 112, 0, Math.PI * 2)
    ctx.stroke()

    for (let tickIdx = 0; tickIdx < 36; tickIdx++) {
      const angle = (tickIdx / 36) * Math.PI * 2
      const isMajor = tickIdx % 9 === 0
      ctx.strokeStyle = isMajor ? 'rgba(255,255,255,0.95)' : 'rgba(255,255,255,0.38)'
      ctx.lineWidth = isMajor ? 2.4 : 1.15
      ctx.beginPath()
      ctx.moveTo(Math.cos(angle) * 112, Math.sin(angle) * 112)
      ctx.lineTo(Math.cos(angle) * (isMajor ? 96 : 104), Math.sin(angle) * (isMajor ? 96 : 104))
      ctx.stroke()
    }
  } else {
    for (let segIdx = 0; segIdx < 3; segIdx++) {
      const a0 = (segIdx * Math.PI * 2) / 3 + 0.16
      const a1 = a0 + 1.32
      ctx.strokeStyle = 'rgba(255,255,255,0.88)'
      ctx.lineWidth = 3.2
      ctx.lineCap = 'round'
      ctx.beginPath()
      ctx.arc(0, 0, 88, a0, a1)
      ctx.stroke()

      ctx.fillStyle = 'rgba(255,255,255,1)'
      ctx.beginPath()
      ctx.arc(Math.cos(a1) * 88, Math.sin(a1) * 88, 3.6, 0, Math.PI * 2)
      ctx.fill()
    }
  }
  return new THREE.CanvasTexture(canvas)
}

// 绘制多楔带外表面哑光橡胶纹理与激光喷码批次字符。
function redrawBeltPrintTexture(
  canvas: HTMLCanvasElement,
  texture: THREE.CanvasTexture,
  batch: OverviewBeltBatch,
) {
  const ctx = canvas.getContext('2d')!
  const width = canvas.width
  const height = canvas.height

  ctx.fillStyle = '#171d27'
  ctx.fillRect(0, 0, width, height)
  for (let posY = 0; posY < height; posY += 5) {
    ctx.fillStyle = posY % 10 === 0 ? 'rgba(255,255,255,0.048)' : 'rgba(0,0,0,0.30)'
    ctx.fillRect(0, posY, width, 2)
  }

  for (let grainIdx = 0; grainIdx < 640; grainIdx++) {
    const gx = (grainIdx * 197 + 31) % width
    const gy = (grainIdx * 89 + 17) % height
    ctx.fillStyle = grainIdx % 2 === 0 ? 'rgba(255,255,255,0.035)' : 'rgba(0,0,0,0.22)'
    ctx.fillRect(gx, gy, 2, 1.5)
  }

  const edgeGrad = ctx.createLinearGradient(0, 0, 0, height)
  edgeGrad.addColorStop(0, 'rgba(0,0,0,0.62)')
  edgeGrad.addColorStop(0.12, 'rgba(255,255,255,0.06)')
  edgeGrad.addColorStop(0.5, 'rgba(255,255,255,0.07)')
  edgeGrad.addColorStop(0.88, 'rgba(0,0,0,0.10)')
  edgeGrad.addColorStop(1, 'rgba(0,0,0,0.64)')
  ctx.fillStyle = edgeGrad
  ctx.fillRect(0, 0, width, height)

  ctx.fillStyle = 'rgba(182, 214, 248, 0.18)'
  ctx.fillRect(0, 12, width, 2)
  ctx.fillRect(0, height - 14, width, 2)

  ctx.textBaseline = 'middle'
  ctx.textAlign = 'left'
  for (const baseX of [48, 560]) {
    ctx.fillStyle = 'rgba(244, 250, 255, 0.90)'
    ctx.font = `700 32px ${OVERVIEW_MONO_FONT}`
    ctx.fillText(batch.longText, baseX, height * 0.5)

    ctx.fillStyle = 'rgba(218, 232, 248, 0.80)'
    ctx.font = `600 22px ${OVERVIEW_MONO_FONT}`
    ctx.fillText(batch.brand, baseX + 188, height * 0.36)
    ctx.fillText(batch.serial, baseX + 188, height * 0.66)

    ctx.fillStyle = 'rgba(234, 244, 255, 0.88)'
    ctx.font = `700 28px ${OVERVIEW_MONO_FONT}`
    ctx.fillText(batch.code2, baseX + 356, height * 0.5)

    ctx.fillStyle = 'rgba(130, 206, 255, 0.34)'
    ctx.fillRect(baseX - 18, height * 0.28, 4, height * 0.44)
  }
  texture.needsUpdate = true
}

function createPrintedBeltCanvasTexture(batch: OverviewBeltBatch) {
  const canvas = document.createElement('canvas')
  canvas.width = 1024
  canvas.height = 192
  const texture = new THREE.CanvasTexture(canvas)
  texture.wrapS = THREE.RepeatWrapping
  texture.wrapT = THREE.ClampToEdgeWrapping
  texture.anisotropy = 4
  texture.colorSpace = THREE.SRGBColorSpace
  redrawBeltPrintTexture(canvas, texture, batch)
  return { canvas, texture }
}

function createBeltSideTexture(): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 32
  const ctx = canvas.getContext('2d')!
  ctx.fillStyle = '#1b222e'
  ctx.fillRect(0, 0, 256, 32)
  for (let posX = 0; posX < 256; posX += 8) {
    ctx.fillStyle = 'rgba(255,255,255,0.06)'
    ctx.fillRect(posX, 4, 2, 24)
    ctx.fillStyle = 'rgba(0,0,0,0.34)'
    ctx.fillRect(posX + 3, 2, 2, 28)
  }
  ctx.fillStyle = 'rgba(176, 204, 236, 0.14)'
  ctx.fillRect(0, 2, 256, 2)
  const texture = new THREE.CanvasTexture(canvas)
  texture.wrapS = THREE.RepeatWrapping
  texture.wrapT = THREE.RepeatWrapping
  texture.repeat.set(8, 1)
  return texture
}

function redrawOcrHoloTexture(
  canvas: HTMLCanvasElement,
  texture: THREE.CanvasTexture,
  batch: OverviewBeltBatch,
  isFail: boolean,
  isScanning: boolean,
) {
  const ctx = canvas.getContext('2d')!
  const width = canvas.width
  const height = canvas.height
  ctx.clearRect(0, 0, width, height)

  const mainColor = isFail ? '#ffb147' : isScanning ? '#5fd4ff' : '#3ee6a8'
  const softBg = isFail
    ? 'rgba(244, 161, 60, 0.14)'
    : isScanning
      ? 'rgba(72, 198, 255, 0.11)'
      : 'rgba(46, 224, 164, 0.13)'

  const drawCornerBox = (x: number, y: number, w: number, h: number, color: string, arm = 12) => {
    ctx.fillStyle = softBg
    ctx.fillRect(x, y, w, h)
    ctx.strokeStyle = color
    ctx.lineWidth = 3.2
    ctx.beginPath()
    ctx.moveTo(x, y + arm)
    ctx.lineTo(x, y)
    ctx.lineTo(x + arm, y)
    ctx.moveTo(x + w - arm, y)
    ctx.lineTo(x + w, y)
    ctx.lineTo(x + w, y + arm)
    ctx.moveTo(x, y + h - arm)
    ctx.lineTo(x, y + h)
    ctx.lineTo(x + arm, y + h)
    ctx.moveTo(x + w - arm, y + h)
    ctx.lineTo(x + w, y + h)
    ctx.lineTo(x + w, y + h - arm)
    ctx.stroke()
  }

  drawCornerBox(24, 62, 186, 62, mainColor, 14)
  drawCornerBox(224, 62, 166, 62, mainColor, 14)
  drawCornerBox(404, 62, 82, 62, isFail ? '#ffb147' : mainColor, 12)

  ctx.font = `700 24px ${OVERVIEW_MONO_FONT}`
  ctx.textBaseline = 'middle'
  ctx.textAlign = 'left'
  ctx.fillStyle = isFail ? '#ffe1ad' : '#d8fff0'
  ctx.fillText(`${batch.longText}  ${batch.serial}`, 28, 34)

  ctx.textAlign = 'right'
  ctx.fillStyle = mainColor
  ctx.font = `700 23px ${OVERVIEW_SANS_FONT}`
  ctx.fillText(isFail ? `复核 · ${batch.code2}` : `${batch.code2} ✓`, width - 26, 34)
  texture.needsUpdate = true
}

function createOcrHoloTexture() {
  const canvas = document.createElement('canvas')
  canvas.width = 512
  canvas.height = 176
  const texture = new THREE.CanvasTexture(canvas)
  texture.anisotropy = 4
  return { canvas, texture }
}

// 构造左小轮左上方的 3D 多层景深立体频率读数与声波光丝。
function create3DFreqDisplay() {
  const faceCanvas = document.createElement('canvas')
  faceCanvas.width = 512
  faceCanvas.height = 192
  const faceTex = new THREE.CanvasTexture(faceCanvas)
  faceTex.anisotropy = 4

  const depthCanvas = document.createElement('canvas')
  depthCanvas.width = 512
  depthCanvas.height = 192
  const depthTex = new THREE.CanvasTexture(depthCanvas)
  depthTex.anisotropy = 4

  const group = new THREE.Group()
  const planeGeo = new THREE.PlaneGeometry(1.24, 0.465)

  const depthMats = [0.24, 0.36, 0.52].map((baseOp, layerIdx) => {
    const mat = new THREE.MeshBasicMaterial({
      map: depthTex,
      transparent: true,
      opacity: 0,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
    const mesh = new THREE.Mesh(planeGeo, mat)
    mesh.position.z = -(3 - layerIdx) * 0.017
    group.add(mesh)
    return { mat, baseOp }
  })

  const faceMat = new THREE.MeshBasicMaterial({
    map: faceTex,
    transparent: true,
    opacity: 0,
    side: THREE.DoubleSide,
    depthWrite: false,
  })
  group.add(new THREE.Mesh(planeGeo, faceMat))

  const waveCount = 44
  const waveGeoMain = new THREE.BufferGeometry()
  waveGeoMain.setAttribute(
    'position',
    new THREE.BufferAttribute(new Float32Array(waveCount * 3), 3),
  )
  const waveMatMain = new THREE.LineBasicMaterial({
    color: 0x62d6ff,
    transparent: true,
    opacity: 0.85,
  })
  const waveLineMain = new THREE.Line(waveGeoMain, waveMatMain)
  waveLineMain.position.set(0, -0.235, 0)
  group.add(waveLineMain)

  const waveGeoEcho = new THREE.BufferGeometry()
  waveGeoEcho.setAttribute(
    'position',
    new THREE.BufferAttribute(new Float32Array(waveCount * 3), 3),
  )
  const waveMatEcho = new THREE.LineBasicMaterial({
    color: 0x5be3ff,
    transparent: true,
    opacity: 0.36,
  })
  const waveLineEcho = new THREE.Line(waveGeoEcho, waveMatEcho)
  waveLineEcho.position.set(0, -0.235, -0.025)
  group.add(waveLineEcho)

  const tetherMat = new THREE.MeshBasicMaterial({
    color: 0x4baeff,
    transparent: true,
    opacity: 0.28,
  })
  const tether = new THREE.Mesh(new THREE.CylinderGeometry(0.0032, 0.0032, 0.24, 6), tetherMat)
  tether.position.set(0.08, -0.37, -0.01)
  group.add(tether)

  const tipDotMat = new THREE.MeshBasicMaterial({
    color: 0x62d6ff,
    transparent: true,
    opacity: 0.65,
  })
  const tipDot = new THREE.Mesh(new THREE.SphereGeometry(0.014, 10, 10), tipDotMat)
  tipDot.position.set(0.08, -0.49, -0.01)
  group.add(tipDot)

  let lastSignature = ''

  function renderDigits(
    hzVal: number | null,
    mode: 'scanning' | 'locked_pass' | 'locked_fail',
    gleam: number,
  ) {
    const numText = hzVal === null ? '--.-' : hzVal.toFixed(1)
    const gleamBucket = Math.round(gleam * 12)
    const sig = `${numText}-${mode}-${gleamBucket}`
    if (sig === lastSignature) return
    lastSignature = sig

    const width = 512
    const height = 192
    const fCtx = faceCanvas.getContext('2d')!
    const dCtx = depthCanvas.getContext('2d')!
    fCtx.clearRect(0, 0, width, height)
    dCtx.clearRect(0, 0, width, height)

    let topCol = '#d2f5ff'
    let botCol = '#4cc2ff'
    let strokeCol = 'rgba(182, 238, 255, 0.72)'
    let depthCol = '#16539e'
    let unitCol = '#88dcff'
    let glowCol = 'rgba(72, 186, 255, 0.48)'
    if (mode === 'locked_fail') {
      topCol = '#ffe3a8'
      botCol = '#f49a2a'
      strokeCol = 'rgba(255, 224, 160, 0.72)'
      depthCol = '#8a4806'
      unitCol = '#ffcb74'
      glowCol = 'rgba(244, 161, 60, 0.55)'
    } else if (mode === 'locked_pass') {
      topCol = '#b8ffea'
      botCol = '#24d99b'
      strokeCol = 'rgba(180, 255, 232, 0.75)'
      depthCol = '#0b6d4f'
      unitCol = '#7af6cd'
      glowCol = 'rgba(34, 224, 160, 0.52)'
    }

    const padX = mode === 'scanning' ? 28 : 42
    const arm = 16
    fCtx.strokeStyle = unitCol
    fCtx.globalAlpha = mode === 'scanning' ? 0.5 : 0.78
    fCtx.lineWidth = 2.6
    fCtx.beginPath()
    fCtx.moveTo(padX, 26 + arm)
    fCtx.lineTo(padX, 26)
    fCtx.lineTo(padX + arm, 26)
    fCtx.moveTo(width - padX - arm, 26)
    fCtx.lineTo(width - padX, 26)
    fCtx.lineTo(width - padX, 26 + arm)
    fCtx.moveTo(padX, height - 24 - arm)
    fCtx.lineTo(padX, height - 24)
    fCtx.lineTo(padX + arm, height - 24)
    fCtx.moveTo(width - padX - arm, height - 24)
    fCtx.lineTo(width - padX, height - 24)
    fCtx.lineTo(width - padX, height - 24 - arm)
    fCtx.stroke()
    fCtx.globalAlpha = 1

    fCtx.font = `800 116px ${OVERVIEW_MONO_FONT}`
    const numW = fCtx.measureText(numText).width
    fCtx.font = `700 44px ${OVERVIEW_MONO_FONT}`
    const unitW = fCtx.measureText('Hz').width
    const totalW = numW + 14 + unitW
    const startX = (width - totalW) * 0.5
    const baseY = 136

    dCtx.textAlign = 'left'
    dCtx.textBaseline = 'alphabetic'
    dCtx.fillStyle = depthCol
    dCtx.font = `800 116px ${OVERVIEW_MONO_FONT}`
    dCtx.fillText(numText, startX, baseY)
    dCtx.font = `700 44px ${OVERVIEW_MONO_FONT}`
    dCtx.fillText('Hz', startX + numW + 14, baseY - 4)

    fCtx.textAlign = 'left'
    fCtx.textBaseline = 'alphabetic'
    const grad = fCtx.createLinearGradient(0, 38, 0, 146)
    grad.addColorStop(0, topCol)
    grad.addColorStop(1, botCol)

    fCtx.save()
    fCtx.shadowColor = glowCol
    fCtx.shadowBlur = 24
    fCtx.fillStyle = grad
    fCtx.font = `800 116px ${OVERVIEW_MONO_FONT}`
    fCtx.fillText(numText, startX, baseY)
    fCtx.lineWidth = 2.0
    fCtx.strokeStyle = strokeCol
    fCtx.strokeText(numText, startX, baseY)

    fCtx.fillStyle = unitCol
    fCtx.font = `700 44px ${OVERVIEW_MONO_FONT}`
    fCtx.fillText('Hz', startX + numW + 14, baseY - 4)
    fCtx.restore()

    if (gleam > 0.04) {
      const gx = padX + (1 - gleam) * (width - padX * 2)
      const gGrad = fCtx.createLinearGradient(gx - 55, 0, gx + 55, 0)
      gGrad.addColorStop(0, 'rgba(255,255,255,0)')
      gGrad.addColorStop(0.5, `rgba(255,255,255,${(gleam * 0.85).toFixed(2)})`)
      gGrad.addColorStop(1, 'rgba(255,255,255,0)')
      fCtx.fillStyle = gGrad
      fCtx.fillRect(padX, 34, width - padX * 2, 120)
    }

    faceTex.needsUpdate = true
    depthTex.needsUpdate = true
  }

  function setOpacity(opacity: number) {
    faceMat.opacity = opacity
    for (const depthLayer of depthMats) {
      depthLayer.mat.opacity = opacity * depthLayer.baseOp
    }
    tetherMat.opacity = opacity * 0.28
    tipDotMat.opacity = opacity * 0.65
  }

  return {
    group,
    waveGeoMain,
    waveMatMain,
    waveGeoEcho,
    waveMatEcho,
    tetherMat,
    tipDotMat,
    renderDigits,
    setOpacity,
  }
}

function createLaserFanTexture(): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 256
  const ctx = canvas.getContext('2d')!
  const vGrad = ctx.createLinearGradient(0, 0, 0, 256)
  vGrad.addColorStop(0, 'rgba(255,255,255,0.92)')
  vGrad.addColorStop(0.28, 'rgba(255,255,255,0.34)')
  vGrad.addColorStop(0.84, 'rgba(255,255,255,0.18)')
  vGrad.addColorStop(1, 'rgba(255,255,255,0.90)')
  ctx.fillStyle = vGrad
  ctx.fillRect(0, 0, 256, 256)

  ctx.globalCompositeOperation = 'destination-in'
  const hGrad = ctx.createLinearGradient(0, 0, 256, 0)
  hGrad.addColorStop(0, 'rgba(0,0,0,0)')
  hGrad.addColorStop(0.16, 'rgba(0,0,0,1)')
  hGrad.addColorStop(0.84, 'rgba(0,0,0,1)')
  hGrad.addColorStop(1, 'rgba(0,0,0,0)')
  ctx.fillStyle = hGrad
  ctx.fillRect(0, 0, 256, 256)
  return new THREE.CanvasTexture(canvas)
}

// 滚筒方案 C：深钛低风阻凹槽底盘纹理（配 3 道实体 CNC 弧形导流切面，无圆孔）。
function createRollerAeroDiskTexture(isDrive: boolean): THREE.CanvasTexture {
  const size = 512
  const canvas = document.createElement('canvas')
  canvas.width = size
  canvas.height = size
  const ctx = canvas.getContext('2d')!
  const centerX = size * 0.5
  const centerY = size * 0.5

  const baseGrad = ctx.createRadialGradient(
    centerX,
    centerY,
    size * 0.08,
    centerX,
    centerY,
    size * 0.5,
  )
  baseGrad.addColorStop(0, '#141c29')
  baseGrad.addColorStop(0.55, '#1c2739')
  baseGrad.addColorStop(0.86, '#151e2c')
  baseGrad.addColorStop(1.0, '#101723')
  ctx.fillStyle = baseGrad
  ctx.fillRect(0, 0, size, size)

  const twist = 0.36
  const spanOut = 1.32
  const spanIn = 1.06
  for (let bladeIdx = 0; bladeIdx < 3; bladeIdx++) {
    const sectorStart = (bladeIdx * Math.PI * 2) / 3
    ctx.strokeStyle = isDrive ? 'rgba(98, 206, 255, 0.34)' : 'rgba(170, 214, 248, 0.24)'
    ctx.lineWidth = 2.6
    ctx.beginPath()
    for (let stepIdx = 0; stepIdx <= 14; stepIdx++) {
      const ratio = stepIdx / 14
      const radiusPx = size * (0.17 + 0.275 * ratio)
      const trailAngle = sectorStart + spanIn + (twist + spanOut - spanIn) * ratio
      const nextLeadAngle = sectorStart + (Math.PI * 2) / 3 + twist * ratio * ratio
      const channelAngle = (trailAngle + nextLeadAngle) * 0.5
      const pointX = centerX + Math.cos(channelAngle) * radiusPx
      const pointY = centerY - Math.sin(channelAngle) * radiusPx
      if (stepIdx === 0) ctx.moveTo(pointX, pointY)
      else ctx.lineTo(pointX, pointY)
    }
    ctx.stroke()
  }

  ctx.strokeStyle = 'rgba(218, 234, 252, 0.44)'
  ctx.lineWidth = 2.0
  ctx.beginPath()
  ctx.arc(centerX, centerY, size * 0.452, 0, Math.PI * 2)
  ctx.stroke()

  const exitOffset = (twist + spanOut + (Math.PI * 2) / 3 + twist) * 0.5
  for (let markIdx = 0; markIdx < 3; markIdx++) {
    const markAngle = (markIdx * Math.PI * 2) / 3 + exitOffset
    ctx.strokeStyle = markIdx === 0 ? 'rgba(116, 224, 255, 0.92)' : 'rgba(212, 232, 252, 0.62)'
    ctx.lineWidth = 3.2
    ctx.beginPath()
    ctx.moveTo(
      centerX + Math.cos(markAngle) * (size * 0.456),
      centerY - Math.sin(markAngle) * (size * 0.456),
    )
    ctx.lineTo(
      centerX + Math.cos(markAngle) * (size * 0.488),
      centerY - Math.sin(markAngle) * (size * 0.488),
    )
    ctx.stroke()
  }

  const texture = new THREE.CanvasTexture(canvas)
  texture.anisotropy = 4
  texture.colorSpace = THREE.SRGBColorSpace
  return texture
}

function createLeadScrewTexture(): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 64
  const ctx = canvas.getContext('2d')!
  ctx.fillStyle = '#bccad8'
  ctx.fillRect(0, 0, 256, 64)
  for (let posX = -64; posX < 320; posX += 10) {
    ctx.strokeStyle = 'rgba(24, 38, 58, 0.46)'
    ctx.lineWidth = 3.2
    ctx.beginPath()
    ctx.moveTo(posX, 0)
    ctx.lineTo(posX + 28, 64)
    ctx.stroke()
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.52)'
    ctx.lineWidth = 1.6
    ctx.beginPath()
    ctx.moveTo(posX + 3.5, 0)
    ctx.lineTo(posX + 31.5, 64)
    ctx.stroke()
  }
  const texture = new THREE.CanvasTexture(canvas)
  texture.wrapS = THREE.RepeatWrapping
  texture.wrapT = THREE.RepeatWrapping
  texture.repeat.set(1, 5)
  return texture
}

// 底座正面曜石黑玻璃 OLED 精工状态微屏（支持运行态、未连接态、已停用待机态与未配置空工位蓝图态）。
function createFrontOledPanel(initialCode: string) {
  const canvas = document.createElement('canvas')
  canvas.width = 512
  canvas.height = 112
  const texture = new THREE.CanvasTexture(canvas)
  texture.anisotropy = 4
  texture.colorSpace = THREE.SRGBColorSpace
  let machineCode = initialCode
  let lastSig = ''

  function setCode(nextCode: string) {
    if (machineCode === nextCode) return
    machineCode = nextCode
    lastSig = ''
  }

  function render(stage: string, isFail: boolean, hzVal: number | null) {
    const isUnconfigured = stage === 'unconfigured'
    const isOfflineStage = isUnconfigured || stage === 'standby' || stage === 'disconnected'
    const hzText = isOfflineStage || hzVal === null ? '--.-Hz' : `${hzVal.toFixed(1)}Hz`
    const sig = `${machineCode}-${stage}-${isFail ? 1 : 0}-${hzText}`
    if (sig === lastSig) return
    lastSig = sig

    const ctx = canvas.getContext('2d')!
    const width = canvas.width
    const height = canvas.height

    const bgGrad = ctx.createLinearGradient(0, 0, width, height)
    if (isUnconfigured) {
      bgGrad.addColorStop(0, '#091526')
      bgGrad.addColorStop(0.55, '#071120')
      bgGrad.addColorStop(1, '#0c1d34')
    } else {
      bgGrad.addColorStop(0, '#0d1522')
      bgGrad.addColorStop(0.55, '#09101b')
      bgGrad.addColorStop(1, '#111c2e')
    }
    ctx.fillStyle = bgGrad
    ctx.fillRect(0, 0, width, height)

    ctx.fillStyle = 'rgba(255, 255, 255, 0.035)'
    ctx.beginPath()
    ctx.moveTo(0, 0)
    ctx.lineTo(width * 0.42, 0)
    ctx.lineTo(width * 0.24, height)
    ctx.lineTo(0, height)
    ctx.closePath()
    ctx.fill()

    let accentCol = '#5cd4ff'
    let statusLabel = 'SCAN · OCR'
    if (isUnconfigured) {
      accentCol = '#66bfff'
      statusLabel = 'UNCONFIGURED'
    } else if (stage === 'disconnected') {
      accentCol = '#f4a13c'
      statusLabel = 'CAM · OFFLINE'
    } else if (stage === 'standby') {
      accentCol = '#ff5e6e'
      statusLabel = 'STANDBY · OFF'
    } else if (stage === 'locked') {
      accentCol = isFail ? '#ffb24a' : '#30e6a8'
      statusLabel = isFail ? 'REVIEW · WARN' : 'LOCK · PASS'
    } else if (stage === 'tension') {
      accentCol = '#72c8ff'
      statusLabel = 'TENSIONING'
    } else if (stage === 'retract' || stage === 'swap') {
      accentCol = '#8ca6c6'
      statusLabel = 'SWAP · BELT'
    }

    ctx.save()
    ctx.strokeStyle = isUnconfigured
      ? 'rgba(104, 198, 255, 0.44)'
      : stage === 'disconnected'
        ? 'rgba(244, 161, 60, 0.44)'
        : stage === 'standby'
          ? 'rgba(255, 94, 110, 0.44)'
          : 'rgba(132, 206, 255, 0.22)'
    ctx.lineWidth = 2
    if (isUnconfigured) ctx.setLineDash([8, 6])
    ctx.strokeRect(4, 4, width - 8, height - 8)
    ctx.restore()

    ctx.fillStyle = isUnconfigured ? '#7dcaff' : isOfflineStage ? '#d5e2f2' : '#f2f8ff'
    ctx.font = `800 54px ${OVERVIEW_MONO_FONT}`
    ctx.textAlign = 'left'
    ctx.textBaseline = 'middle'
    ctx.fillText(machineCode, 26, height * 0.53)

    ctx.fillStyle = 'rgba(132, 206, 255, 0.26)'
    ctx.fillRect(114, 24, 2, height - 48)

    if (isUnconfigured) {
      ctx.strokeStyle = accentCol
      ctx.lineWidth = 2.4
      ctx.beginPath()
      ctx.arc(140, 39, 6, 0, Math.PI * 2)
      ctx.stroke()
    } else {
      ctx.fillStyle = accentCol
      ctx.beginPath()
      ctx.arc(140, 39, 6.5, 0, Math.PI * 2)
      ctx.fill()
    }

    ctx.fillStyle = accentCol
    ctx.font = `700 22px ${OVERVIEW_MONO_FONT}`
    ctx.fillText(statusLabel, 158, 40)

    ctx.fillStyle = isUnconfigured ? '#76a4ce' : '#9bb6d8'
    ctx.font = `600 18px ${OVERVIEW_MONO_FONT}`
    const subtitleText = isUnconfigured
      ? `NO MACHINE · SLOT ${machineCode}`
      : `BELTVISION · ${hzText}`
    ctx.fillText(subtitleText, 134, 78)

    const barHeights = isOfflineStage
      ? [6, 6, 6, 6]
      : stage === 'scanning'
        ? [18, 34, 26, 42]
        : stage === 'locked'
          ? [26, 38, 32, 22]
          : [12, 14, 12, 10]
    for (let barIdx = 0; barIdx < 4; barIdx++) {
      ctx.fillStyle =
        barIdx < 3 && !isOfflineStage ? accentCol : 'rgba(154, 194, 236, 0.28)'
      ctx.fillRect(
        width - 62 + barIdx * 11,
        height - 26 - barHeights[barIdx],
        6,
        barHeights[barIdx],
      )
    }
    texture.needsUpdate = true
  }

  render('scanning', false, 66.6)
  return { texture, render, setCode }
}

function createCameraPlateTexture(): THREE.CanvasTexture {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 72
  const ctx = canvas.getContext('2d')!
  ctx.fillStyle = '#141e2e'
  ctx.fillRect(0, 0, 256, 72)
  ctx.fillStyle = '#3cbaff'
  ctx.fillRect(16, 12, 34, 4)
  ctx.fillStyle = '#edf6ff'
  ctx.font = `700 26px ${OVERVIEW_MONO_FONT}`
  ctx.textAlign = 'left'
  ctx.textBaseline = 'middle'
  ctx.fillText('VISION · HD', 16, 44)
  return new THREE.CanvasTexture(canvas)
}

// 生成单个 3D 低风阻封闭弧形导流切面几何体（方案 C）。
function createAeroFacetGeometry(radius: number) {
  const innerRadius = radius * 0.305
  const outerRadius = radius * 0.885
  const twist = 0.36
  const spanOut = 1.32
  const spanIn = 1.06
  const curveSteps = 12

  const shape = new THREE.Shape()
  for (let stepIdx = 0; stepIdx <= curveSteps; stepIdx++) {
    const ratio = stepIdx / curveSteps
    const currRadius = innerRadius + (outerRadius - innerRadius) * ratio
    const currAngle = twist * ratio * ratio
    const pointX = Math.cos(currAngle) * currRadius
    const pointY = Math.sin(currAngle) * currRadius
    if (stepIdx === 0) shape.moveTo(pointX, pointY)
    else shape.lineTo(pointX, pointY)
  }

  for (let stepIdx = 1; stepIdx <= curveSteps; stepIdx++) {
    const ratio = stepIdx / curveSteps
    const currAngle = twist + spanOut * ratio
    shape.lineTo(Math.cos(currAngle) * outerRadius, Math.sin(currAngle) * outerRadius)
  }

  for (let stepIdx = 1; stepIdx <= curveSteps; stepIdx++) {
    const ratio = 1 - stepIdx / curveSteps
    const currRadius = innerRadius + (outerRadius - innerRadius) * ratio
    const currAngle = spanIn + (twist + spanOut - spanIn) * ratio
    shape.lineTo(Math.cos(currAngle) * currRadius, Math.sin(currAngle) * currRadius)
  }

  for (let stepIdx = 1; stepIdx <= curveSteps; stepIdx++) {
    const ratio = 1 - stepIdx / curveSteps
    const currAngle = spanIn * ratio
    shape.lineTo(Math.cos(currAngle) * innerRadius, Math.sin(currAngle) * innerRadius)
  }
  shape.closePath()

  const bevel = Math.max(0.0022, radius * 0.0085)
  return {
    geometry: new THREE.ExtrudeGeometry(shape, {
      depth: Math.max(0.0045, radius * 0.018),
      bevelEnabled: true,
      bevelThickness: bevel,
      bevelSize: bevel,
      bevelSegments: 3,
    }),
    bevel,
  }
}

// 构造随右大轮位移同步伸缩的动态环形皮带网格。
function createDynamicRingBelt(outerMat: THREE.Material, sideMat: THREE.Material) {
  const stationCount = BELT_STATION_COUNT
  const outerPos = new Float32Array((stationCount + 1) * 2 * 3)
  const outerUv = new Float32Array((stationCount + 1) * 2 * 2)
  const outerIdx: number[] = []
  for (let idx = 0; idx < stationCount; idx++) {
    const v0 = idx * 2
    outerIdx.push(v0, v0 + 1, v0 + 2, v0 + 1, v0 + 3, v0 + 2)
  }
  const outerGeo = new THREE.BufferGeometry()
  outerGeo.setAttribute('position', new THREE.BufferAttribute(outerPos, 3))
  outerGeo.setAttribute('uv', new THREE.BufferAttribute(outerUv, 2))
  outerGeo.setIndex(outerIdx)
  const outerMesh = new THREE.Mesh(outerGeo, outerMat)
  outerMesh.castShadow = true
  outerMesh.receiveShadow = true

  const wallPos = new Float32Array((stationCount + 1) * 6 * 3)
  const wallIdx: number[] = []
  const addStripIdx = (baseOffset: number, flip: boolean) => {
    for (let idx = 0; idx < stationCount; idx++) {
      const v0 = baseOffset + idx * 2
      if (flip) wallIdx.push(v0, v0 + 2, v0 + 1, v0 + 1, v0 + 2, v0 + 3)
      else wallIdx.push(v0, v0 + 1, v0 + 2, v0 + 1, v0 + 3, v0 + 2)
    }
  }
  addStripIdx(0, true)
  addStripIdx((stationCount + 1) * 2, false)
  addStripIdx((stationCount + 1) * 4, true)

  const wallGeo = new THREE.BufferGeometry()
  wallGeo.setAttribute('position', new THREE.BufferAttribute(wallPos, 3))
  wallGeo.setIndex(wallIdx)
  const wallMesh = new THREE.Mesh(wallGeo, sideMat)
  wallMesh.castShadow = true
  wallMesh.receiveShadow = true

  const group = new THREE.Group()
  group.add(outerMesh)
  group.add(wallMesh)

  const stationsOutX = new Float32Array(stationCount + 1)
  const stationsOutY = new Float32Array(stationCount + 1)
  const stationsInX = new Float32Array(stationCount + 1)
  const stationsInY = new Float32Array(stationCount + 1)
  const stationsArc = new Float32Array(stationCount + 1)

  function update(rightX: number, extension: number) {
    const rSmallIn = SMALL_ROLLER_RADIUS + 0.003
    const rLargeIn = LARGE_ROLLER_RADIUS + 0.003
    const rSmallOut = rSmallIn + BELT_THICKNESS
    const rLargeOut = rLargeIn + BELT_THICKNESS
    const spanDist = rightX - LEFT_ROLLER_X
    const alpha = Math.asin(Math.min(0.85, (rLargeOut - rSmallOut) / spanDist))
    const sinA = Math.sin(alpha)
    const cosA = Math.cos(alpha)

    const slack = 1 - extension
    let ptr = 0
    const pushPoint = (ox: number, oy: number, nx: number, ny: number) => {
      stationsOutX[ptr] = ox
      stationsOutY[ptr] = oy
      stationsInX[ptr] = ox - nx * BELT_THICKNESS
      stationsInY[ptr] = oy - ny * BELT_THICKNESS
      ptr += 1
    }

    const topLx = LEFT_ROLLER_X - rSmallOut * sinA
    const topLy = ROLLER_CENTER_Y + rSmallOut * cosA
    const topRx = rightX - rLargeOut * sinA
    const topRy = ROLLER_CENTER_Y + rLargeOut * cosA
    for (let idx = 0; idx < BELT_TOP_SEGS; idx++) {
      const ratio = idx / BELT_TOP_SEGS
      const sag = -0.044 * slack * Math.sin(ratio * Math.PI)
      pushPoint(
        topLx + (topRx - topLx) * ratio - sinA * sag,
        topLy + (topRy - topLy) * ratio + cosA * sag,
        -sinA,
        cosA,
      )
    }

    const rightStart = Math.PI * 0.5 + alpha
    const rightEnd = -Math.PI * 0.5 - alpha
    for (let idx = 0; idx < BELT_RIGHT_SEGS; idx++) {
      const angle = rightStart + (rightEnd - rightStart) * (idx / BELT_RIGHT_SEGS)
      const nx = Math.cos(angle)
      const ny = Math.sin(angle)
      pushPoint(rightX + rLargeOut * nx, ROLLER_CENTER_Y + rLargeOut * ny, nx, ny)
    }

    const botRx = rightX - rLargeOut * sinA
    const botRy = ROLLER_CENTER_Y - rLargeOut * cosA
    const botLx = LEFT_ROLLER_X - rSmallOut * sinA
    const botLy = ROLLER_CENTER_Y - rSmallOut * cosA
    for (let idx = 0; idx < BELT_BOT_SEGS; idx++) {
      const ratio = idx / BELT_BOT_SEGS
      const sag = 0.06 * slack * Math.sin(ratio * Math.PI)
      pushPoint(
        botRx + (botLx - botRx) * ratio - sinA * sag,
        botRy + (botLy - botRy) * ratio - cosA * sag,
        -sinA,
        -cosA,
      )
    }

    const leftStart = Math.PI * 1.5 - alpha
    const leftEnd = Math.PI * 0.5 + alpha
    for (let idx = 0; idx < BELT_LEFT_SEGS; idx++) {
      const angle = leftStart + (leftEnd - leftStart) * (idx / BELT_LEFT_SEGS)
      const nx = Math.cos(angle)
      const ny = Math.sin(angle)
      pushPoint(LEFT_ROLLER_X + rSmallOut * nx, ROLLER_CENTER_Y + rSmallOut * ny, nx, ny)
    }

    stationsOutX[stationCount] = stationsOutX[0]
    stationsOutY[stationCount] = stationsOutY[0]
    stationsInX[stationCount] = stationsInX[0]
    stationsInY[stationCount] = stationsInY[0]

    stationsArc[0] = 0
    for (let idx = 1; idx <= stationCount; idx++) {
      stationsArc[idx] =
        stationsArc[idx - 1] +
        Math.hypot(
          stationsOutX[idx] - stationsOutX[idx - 1],
          stationsOutY[idx] - stationsOutY[idx - 1],
        )
    }

    const halfZ = BELT_WIDTH * 0.5
    const oPosArr = outerGeo.attributes.position.array as Float32Array
    const oUvArr = outerGeo.attributes.uv.array as Float32Array
    const wPosArr = wallGeo.attributes.position.array as Float32Array
    const frontOff = (stationCount + 1) * 2
    const backOff = (stationCount + 1) * 4

    for (let idx = 0; idx <= stationCount; idx++) {
      const ox = stationsOutX[idx]
      const oy = stationsOutY[idx]
      const ix = stationsInX[idx]
      const iy = stationsInY[idx]
      const uCoord = stationsArc[idx] / BELT_REPEAT_WORLD_LEN

      const oi = idx * 6
      oPosArr[oi] = ox
      oPosArr[oi + 1] = oy
      oPosArr[oi + 2] = -halfZ
      oPosArr[oi + 3] = ox
      oPosArr[oi + 4] = oy
      oPosArr[oi + 5] = halfZ

      const uvi = idx * 4
      oUvArr[uvi] = uCoord
      oUvArr[uvi + 1] = 1
      oUvArr[uvi + 2] = uCoord
      oUvArr[uvi + 3] = 0

      const wi = idx * 6
      wPosArr[wi] = ix
      wPosArr[wi + 1] = iy
      wPosArr[wi + 2] = -halfZ
      wPosArr[wi + 3] = ix
      wPosArr[wi + 4] = iy
      wPosArr[wi + 5] = halfZ

      const fi = (frontOff + idx * 2) * 3
      wPosArr[fi] = ox
      wPosArr[fi + 1] = oy
      wPosArr[fi + 2] = halfZ
      wPosArr[fi + 3] = ix
      wPosArr[fi + 4] = iy
      wPosArr[fi + 5] = halfZ

      const bi = (backOff + idx * 2) * 3
      wPosArr[bi] = ox
      wPosArr[bi + 1] = oy
      wPosArr[bi + 2] = -halfZ
      wPosArr[bi + 3] = ix
      wPosArr[bi + 4] = iy
      wPosArr[bi + 5] = -halfZ
    }

    outerGeo.attributes.position.needsUpdate = true
    outerGeo.attributes.uv.needsUpdate = true
    outerGeo.computeVertexNormals()
    wallGeo.attributes.position.needsUpdate = true
    wallGeo.computeVertexNormals()

    const camRatio = (CAMERA_COLUMN_X - topLx) / Math.max(0.01, topRx - topLx)
    return { alpha, camSurfY: topLy + (topRy - topLy) * camRatio }
  }

  return { group, outerMesh, wallMesh, update }
}

/**
 * 创建暗棚 3D 环形皮带机数字孪生引擎；在无 WebGL 的测试环境安全返回 null。
 * Args:
 *   container: 挂载 WebGL 画布的容器元素。
 *   initialSummary: 初始总览汇总数据。
 *   callbacks: 交互、锁频与帧投影回调集合。
 * Returns:
 *   引擎控制句柄，或 WebGL 不可用时返回 null。
 */
export function createOverviewTwinEngine(
  container: HTMLElement,
  initialSummary: OverviewSummary,
  callbacks: OverviewTwinCallbacks,
): OverviewTwinEngine | null {
  // 无 WebGL 环境（如 jsdom 单测）直接降级返回 null，不触发不支持上下文警告。
  if (typeof WebGLRenderingContext === 'undefined') return null

  let renderer: THREE.WebGLRenderer
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' })
  } catch {
    return null
  }

  // 初始化暗棚场景、雾效、相机与高动态范围色调映射。
  const scene = new THREE.Scene()
  const darkBgColor = new THREE.Color(0x070b13)
  scene.background = darkBgColor
  scene.fog = new THREE.FogExp2(0x070b13, 0.036)

  const initWidth = Math.max(1, container.clientWidth)
  const initHeight = Math.max(1, container.clientHeight)
  const camera = new THREE.PerspectiveCamera(34, initWidth / initHeight, 0.1, 80)

  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5))
  renderer.setSize(initWidth, initHeight)
  renderer.shadowMap.enabled = true
  renderer.shadowMap.type = THREE.PCFSoftShadowMap
  renderer.toneMapping = THREE.ACESFilmicToneMapping
  renderer.toneMappingExposure = 1.12
  renderer.outputColorSpace = THREE.SRGBColorSpace
  container.appendChild(renderer.domElement)

  // 构建暗棚柔光箱 PBR 反射贴图与三点主辅轮廓光（适配 Three.js r187 物理光强单位）。
  const envRenderTarget = createDarkStudioEnvTarget(renderer)
  scene.environment = envRenderTarget.texture

  const hemiLight = new THREE.HemisphereLight(0x78aee8, 0x0b1220, 1.05)
  scene.add(hemiLight)

  const keyLight = new THREE.DirectionalLight(0xdceeff, 3.25)
  keyLight.position.set(5.5, 12.0, 6.8)
  keyLight.castShadow = true
  keyLight.shadow.mapSize.width = 1024
  keyLight.shadow.mapSize.height = 1024
  keyLight.shadow.radius = 2.6
  keyLight.shadow.camera.near = 2
  keyLight.shadow.camera.far = 28
  keyLight.shadow.camera.left = -9.8
  keyLight.shadow.camera.right = 9.8
  keyLight.shadow.camera.top = 6.8
  keyLight.shadow.camera.bottom = -6.8
  keyLight.shadow.bias = -0.0005
  scene.add(keyLight)

  const fillLight = new THREE.DirectionalLight(0x4692ff, 2.25)
  fillLight.position.set(-8, 5, 5)
  scene.add(fillLight)

  const rimLight = new THREE.DirectionalLight(0x7be0ff, 3.65)
  rimLight.position.set(0, 6.5, -8.5)
  scene.add(rimLight)

  // 构建大尺寸暗棚测绘地坪、扫描雷达环、悬浮光尘与远景三股声波光丝。
  const floorTex = createDarkFloorTexture()
  const floorMat = new THREE.MeshStandardMaterial({
    map: floorTex,
    roughness: 0.58,
    metalness: 0.14,
  })
  const floorMesh = new THREE.Mesh(new THREE.PlaneGeometry(110, 110), floorMat)
  floorMesh.rotation.x = -Math.PI * 0.5
  floorMesh.receiveShadow = true
  scene.add(floorMesh)

  const contactShadowMat = new THREE.MeshBasicMaterial({
    map: createContactShadowTexture(),
    transparent: true,
    opacity: 0.35,
    depthWrite: false,
  })
  const pedestalOuterTex = createPedestalRingTexture(true)
  const pedestalInnerTex = createPedestalRingTexture(false)
  const crownOuterTex = createCrownRingTexture(false)
  const crownInnerTex = createCrownRingTexture(true)

  const groundScanMat = new THREE.MeshBasicMaterial({
    color: 0x62d6ff,
    transparent: true,
    opacity: 0,
    side: THREE.DoubleSide,
    depthWrite: false,
  })
  const groundScanMesh = new THREE.Mesh(new THREE.RingGeometry(0.96, 1.0, 72), groundScanMat)
  groundScanMesh.rotation.x = -Math.PI * 0.5
  groundScanMesh.position.set(0, 0.011, 0)
  scene.add(groundScanMesh)

  const particleCount = 76
  const particlePositions = new Float32Array(particleCount * 3)
  const particleMeta: { bx: number; by: number; bz: number; speed: number; phase: number }[] = []
  let particleSeed = 5113
  const nextPseudoRand = () => {
    particleSeed = (particleSeed * 16807) % 2147483647
    return (particleSeed - 1) / 2147483646
  }
  for (let idx = 0; idx < particleCount; idx++) {
    const px = (nextPseudoRand() - 0.5) * 16.5
    const py = 0.4 + nextPseudoRand() * 4.4
    const pz = -5.5 + nextPseudoRand() * 8.5
    particlePositions[idx * 3] = px
    particlePositions[idx * 3 + 1] = py
    particlePositions[idx * 3 + 2] = pz
    particleMeta.push({
      bx: px,
      by: py,
      bz: pz,
      speed: 0.25 + nextPseudoRand() * 0.45,
      phase: nextPseudoRand() * Math.PI * 2,
    })
  }
  const particleGeo = new THREE.BufferGeometry()
  particleGeo.setAttribute('position', new THREE.BufferAttribute(particlePositions, 3))
  const particleMat = new THREE.PointsMaterial({
    map: createSoftParticleTexture(),
    color: 0x76dcff,
    size: 0.14,
    transparent: true,
    opacity: 0.52,
    depthWrite: false,
    sizeAttenuation: true,
  })
  scene.add(new THREE.Points(particleGeo, particleMat))

  const horizonWaves: {
    cfg: {
      color: number
      op: number
      y: number
      z: number
      freq: number
      speed: number
      amp: number
    }
    geo: THREE.BufferGeometry
    mat: THREE.LineBasicMaterial
  }[] = []
  const horizonPointCount = 88
  const horizonConfigs = [
    { color: 0x62d4ff, op: 0.52, y: 1.82, z: -3.7, freq: 4.5, speed: 1.5, amp: 0.22 },
    { color: 0x4ae0ff, op: 0.35, y: 1.76, z: -3.9, freq: 6.5, speed: -1.1, amp: 0.16 },
    { color: 0x36e6aa, op: 0.29, y: 1.88, z: -4.1, freq: 3.2, speed: 0.85, amp: 0.14 },
  ]
  for (const cfg of horizonConfigs) {
    const geo = new THREE.BufferGeometry()
    geo.setAttribute(
      'position',
      new THREE.BufferAttribute(new Float32Array(horizonPointCount * 3), 3),
    )
    const mat = new THREE.LineBasicMaterial({
      color: cfg.color,
      transparent: true,
      opacity: cfg.op,
    })
    scene.add(new THREE.Line(geo, mat))
    horizonWaves.push({ cfg, geo, mat })
  }

  // 地面产线双基准细光丝。
  const alignRailMat = new THREE.LineBasicMaterial({
    color: 0x5ccaff,
    transparent: true,
    opacity: 0.34,
  })
  for (const railZ of [-0.74, 0.74]) {
    const railPts = [new THREE.Vector3(-5.8, 0.01, railZ), new THREE.Vector3(6.0, 0.01, railZ)]
    scene.add(new THREE.Line(new THREE.BufferGeometry().setFromPoints(railPts), alignRailMat))
  }

  // 共享 PBR 机身与方案 C 滚筒材质库。
  const ceramicWhiteMat = new THREE.MeshPhysicalMaterial({
    color: 0xf7faff,
    roughness: 0.2,
    metalness: 0.06,
    clearcoat: 0.8,
    clearcoatRoughness: 0.12,
  })
  const brushedAlumMat = new THREE.MeshStandardMaterial({
    color: 0xd6e0ed,
    roughness: 0.23,
    metalness: 0.88,
  })
  const titaniumTrimMat = new THREE.MeshStandardMaterial({
    color: 0x2a374b,
    roughness: 0.28,
    metalness: 0.82,
  })
  const driveRollerFaceMat = new THREE.MeshStandardMaterial({
    map: createRollerAeroDiskTexture(true),
    roughness: 0.42,
    metalness: 0.56,
  })
  const drivenRollerFaceMat = new THREE.MeshStandardMaterial({
    map: createRollerAeroDiskTexture(false),
    roughness: 0.42,
    metalness: 0.56,
  })
  const aeroBladeMat = new THREE.MeshPhysicalMaterial({
    color: 0xc8d8eb,
    roughness: 0.28,
    metalness: 0.76,
    clearcoat: 0.38,
    clearcoatRoughness: 0.16,
  })
  const leadScrewMat = new THREE.MeshStandardMaterial({
    map: createLeadScrewTexture(),
    roughness: 0.22,
    metalness: 0.9,
  })
  const beltSideTex = createBeltSideTexture()
  const darkAnodizedMat = new THREE.MeshStandardMaterial({
    color: 0x1d2635,
    roughness: 0.32,
    metalness: 0.78,
  })
  const chromeSteelMat = new THREE.MeshStandardMaterial({
    color: 0xedf3fb,
    roughness: 0.11,
    metalness: 0.95,
  })
  const lensAccentMat = new THREE.MeshPhysicalMaterial({
    color: 0x289eff,
    emissive: 0x1264c4,
    emissiveIntensity: 0.45,
    roughness: 0.16,
    metalness: 0.86,
    clearcoat: 0.9,
  })
  const sapphireLensMat = new THREE.MeshPhysicalMaterial({
    color: 0x0a1a46,
    emissive: 0x1a3f94,
    emissiveIntensity: 0.42,
    roughness: 0.04,
    metalness: 0.24,
    clearcoat: 1.0,
    clearcoatRoughness: 0.03,
  })
  const reflectiveMarkMat = new THREE.MeshStandardMaterial({
    color: 0xf5d484,
    emissive: 0xdca438,
    emissiveIntensity: 0.45,
    roughness: 0.18,
    metalness: 0.88,
  })
  const cableMat = new THREE.MeshStandardMaterial({
    color: 0x1d2735,
    roughness: 0.62,
    metalness: 0.15,
  })
  // 未配置空工位专用全息蓝图虚影材质（半透明冷蓝机身 + 工程轮廓线框）。
  const holoGhostBodyMat = new THREE.MeshPhysicalMaterial({
    color: 0x3f8de0,
    emissive: 0x1a5ca8,
    emissiveIntensity: 0.48,
    roughness: 0.28,
    metalness: 0.14,
    transparent: true,
    opacity: 0.16,
    depthWrite: false,
  })
  const holoGhostBeltMat = new THREE.MeshPhysicalMaterial({
    color: 0x4ca6f0,
    emissive: 0x1f6bc0,
    emissiveIntensity: 0.38,
    roughness: 0.36,
    metalness: 0.1,
    transparent: true,
    opacity: 0.22,
    depthWrite: false,
  })
  const holoEdgeMat = new THREE.LineBasicMaterial({
    color: 0x62ccff,
    transparent: true,
    opacity: 0.46,
  })
  const laserFanTex = createLaserFanTexture()
  const cameraPlateTex = createCameraPlateTexture()

  // 装配单个方案 C 低风阻封闭几何切面转子滚筒。
  function createPrecisionRoller(
    radius: number,
    depth: number,
    isDrive: boolean,
    encoderGlowMat: THREE.MeshBasicMaterial | null,
  ): THREE.Group {
    const group = new THREE.Group()
    const halfDepth = depth * 0.5

    const rimGeo = new THREE.CylinderGeometry(radius, radius, depth, 48)
    rimGeo.rotateX(Math.PI * 0.5)
    const rim = new THREE.Mesh(rimGeo, brushedAlumMat)
    rim.castShadow = true
    rim.receiveShadow = true
    group.add(rim)

    const flangeGeo = new THREE.CylinderGeometry(radius + 0.015, radius + 0.015, 0.014, 48)
    flangeGeo.rotateX(Math.PI * 0.5)
    for (const flangeZ of [-(halfDepth - 0.001), halfDepth - 0.001]) {
      const flange = new THREE.Mesh(flangeGeo, chromeSteelMat)
      flange.position.z = flangeZ
      group.add(flange)
    }

    const lipTube = Math.max(0.006, radius * 0.023)
    const outerLip = new THREE.Mesh(
      new THREE.TorusGeometry(radius * 0.962, lipTube, 12, 48),
      chromeSteelMat,
    )
    outerLip.position.z = halfDepth + 0.0155
    group.add(outerLip)

    const faceGeo = new THREE.CircleGeometry(radius * 0.96, 48)
    const faceMat = isDrive ? driveRollerFaceMat : drivenRollerFaceMat
    const frontFace = new THREE.Mesh(faceGeo, faceMat)
    frontFace.position.z = halfDepth + 0.011
    group.add(frontFace)

    const backFace = new THREE.Mesh(faceGeo, faceMat)
    backFace.rotation.y = Math.PI
    backFace.position.z = -(halfDepth + 0.011)
    group.add(backFace)

    const { geometry: facetGeo, bevel: facetBevel } = createAeroFacetGeometry(radius)
    for (let bladeIdx = 0; bladeIdx < 3; bladeIdx++) {
      const blade = new THREE.Mesh(facetGeo, aeroBladeMat)
      blade.rotation.z = (bladeIdx * Math.PI * 2) / 3
      blade.position.z = halfDepth + 0.011 + facetBevel * 0.65
      blade.castShadow = false
      blade.receiveShadow = false
      group.add(blade)
    }

    const hubBaseGeo = new THREE.CylinderGeometry(radius * 0.255, radius * 0.285, depth + 0.054, 32)
    hubBaseGeo.rotateX(Math.PI * 0.5)
    group.add(new THREE.Mesh(hubBaseGeo, titaniumTrimMat))

    const hubCapGeo = new THREE.CylinderGeometry(radius * 0.145, radius * 0.172, depth + 0.068, 32)
    hubCapGeo.rotateX(Math.PI * 0.5)
    group.add(new THREE.Mesh(hubCapGeo, chromeSteelMat))

    if (isDrive) {
      if (encoderGlowMat) {
        const encRing = new THREE.Mesh(
          new THREE.TorusGeometry(radius * 0.282, 0.0065, 12, 48),
          encoderGlowMat,
        )
        encRing.position.z = halfDepth + 0.025
        group.add(encRing)
      }

      const markAngle = 2.067
      const mark = new THREE.Mesh(new THREE.BoxGeometry(0.018, 0.044, 0.014), reflectiveMarkMat)
      mark.position.set(
        Math.cos(markAngle) * (radius * 0.918),
        Math.sin(markAngle) * (radius * 0.918),
        halfDepth + 0.019,
      )
      mark.rotation.z = markAngle
      group.add(mark)
    }

    return group
  }

  // 构建 3 台机台实例及其可点击拾取集合。
  const clickableMeshes: THREE.Object3D[] = []

  interface SolidMeshRecord {
    mesh: THREE.Mesh
    solidMaterial: THREE.Material | THREE.Material[]
    castShadow: boolean
    receiveShadow: boolean
    isBelt: boolean
  }

  interface MachineRig {
    cfg: OverviewSlotMachine
    slotState: OverviewSlotState
    enabled: boolean
    index: number
    root: THREE.Group
    machineAo: THREE.Mesh
    camPlate: THREE.Mesh
    barLightDiff: THREE.Mesh
    solidMeshes: SolidMeshRecord[]
    holoEdges: THREE.LineSegments[]
    pedOuter: THREE.Mesh
    pedOuterMat: THREE.MeshBasicMaterial
    pedInner: THREE.Mesh
    pedInnerMat: THREE.MeshBasicMaterial
    rightSlideGroup: THREE.Group
    leadScrew: THREE.Mesh
    smallRoller: THREE.Group
    largeRoller: THREE.Group
    ringBelt: ReturnType<typeof createDynamicRingBelt>
    beltOuterMat: THREE.MeshStandardMaterial
    beltSideMatLocal: THREE.MeshStandardMaterial
    exitBelt: ReturnType<typeof createDynamicRingBelt>
    exitOuterMat: THREE.MeshStandardMaterial
    exitSideMat: THREE.MeshStandardMaterial
    beltPrint: ReturnType<typeof createPrintedBeltCanvasTexture>
    ocrHolo: ReturnType<typeof createOcrHoloTexture>
    ocrHoloMesh: THREE.Mesh
    ocrHoloMat: THREE.MeshBasicMaterial
    freqDisplay: ReturnType<typeof create3DFreqDisplay>
    crownCoreMat: THREE.MeshBasicMaterial
    crownOuter: THREE.Mesh
    crownOuterMat: THREE.MeshBasicMaterial
    crownInner: THREE.Mesh
    crownInnerMat: THREE.MeshBasicMaterial
    crownBurst: THREE.Mesh
    crownBurstMat: THREE.MeshBasicMaterial
    crownOuterAngle: number
    crownInnerAngle: number
    crownBurstProg: number
    ledMat: THREE.MeshStandardMaterial
    frontOled: ReturnType<typeof createFrontOledPanel>
    encoderGlowMat: THREE.MeshBasicMaterial
    tensionGaugeBar: THREE.Mesh
    tensionGaugeMat: THREE.MeshBasicMaterial
    limitLedMat: THREE.MeshBasicMaterial
    camSideLightMat: THREE.MeshBasicMaterial
    colGuideMat: THREE.MeshBasicMaterial
    colPulseBead: THREE.Mesh
    colPulseBeadMat: THREE.MeshBasicMaterial
    camLedMat: THREE.MeshBasicMaterial
    ringLightMat: THREE.MeshBasicMaterial
    barLightDiffMat: THREE.MeshBasicMaterial
    laserFan: THREE.Group
    laserFanMat: THREE.MeshBasicMaterial
    scanLine: THREE.Mesh
    scanLineMat: THREE.MeshBasicMaterial
    rippleMesh: THREE.Mesh
    rippleMat: THREE.MeshBasicMaterial
    badgeLocalAnchor: THREE.Vector3
    sideCardLocalAnchor: THREE.Vector3
    cycleTime: number
    cycleDur: number
    cycleCounted: boolean
    cycleIsFail: boolean
    firstLockPending: boolean
    batchSwapped: boolean
    exitSnapDone: boolean
    batchIdx: number
    currentBatch: OverviewBeltBatch
    stage:
      | 'unconfigured'
      | 'disconnected'
      | 'standby'
      | 'retract'
      | 'swap'
      | 'tension'
      | 'scanning'
      | 'locked'
    extension: number
    travel: number
    flash: number
    rippleProg: number
    waveSurge: number
    liveHz: number
    displayHz: number | null
    jumpAccum: number
    freqOp: number
    lockPop: number
    lockGleam: number
    holoDirty: boolean
  }

  const machineRigs: MachineRig[] = []

  function applyRigVisualMode(rig: MachineRig) {
    const isUnconfigured = rig.slotState === 'unconfigured'
    rig.machineAo.visible = !isUnconfigured
    rig.camPlate.visible = !isUnconfigured
    rig.barLightDiff.visible = !isUnconfigured

    // 未配置空工位切换为半透明冷蓝全息虚影与工程轮廓线框，已配置机台恢复实体 PBR 材质。
    for (const record of rig.solidMeshes) {
      if (isUnconfigured) {
        record.mesh.material = record.isBelt ? holoGhostBeltMat : holoGhostBodyMat
        record.mesh.castShadow = false
        record.mesh.receiveShadow = false
      } else {
        record.mesh.material = record.solidMaterial
        record.mesh.castShadow = record.castShadow
        record.mesh.receiveShadow = record.receiveShadow
      }
    }
    for (const edgeLine of rig.holoEdges) {
      edgeLine.visible = isUnconfigured
    }
  }

  function buildBeltInspectionMachine(cfg: OverviewSlotMachine, index: number) {
    const root = new THREE.Group()
    root.position.set(cfg.posX, 0, cfg.posZ)
    root.rotation.y = cfg.rotY
    scene.add(root)

    const tagClickable = <T extends THREE.Object3D>(mesh: T): T => {
      mesh.userData.machineId = cfg.slotIndex
      clickableMeshes.push(mesh)
      return mesh
    }

    // 脚下双层精密天文刻度基座环与接地阴影。
    const pedOuterMat = new THREE.MeshBasicMaterial({
      map: pedestalOuterTex,
      color: 0x62c6f7,
      transparent: true,
      opacity: 0.36,
      depthWrite: false,
    })
    const pedOuter = new THREE.Mesh(new THREE.PlaneGeometry(3.52, 2.02), pedOuterMat)
    pedOuter.rotation.x = -Math.PI * 0.5
    pedOuter.position.set(0.11, 0.008, 0)
    root.add(pedOuter)

    const pedInnerMat = new THREE.MeshBasicMaterial({
      map: pedestalInnerTex,
      color: 0x42e4b4,
      transparent: true,
      opacity: 0.3,
      depthWrite: false,
    })
    const pedInner = new THREE.Mesh(new THREE.PlaneGeometry(3.26, 1.84), pedInnerMat)
    pedInner.rotation.x = -Math.PI * 0.5
    pedInner.position.set(0.11, 0.009, 0)
    root.add(pedInner)

    const machineAo = new THREE.Mesh(new THREE.PlaneGeometry(3.35, 1.45), contactShadowMat)
    machineAo.rotation.x = -Math.PI * 0.5
    machineAo.position.set(0.11, 0.006, 0)
    root.add(machineAo)

    // 底座调平脚垫、承重底盘、陶瓷白主梁、U 形光缝与正面 OLED 状态微屏。
    const footGeo = new THREE.CylinderGeometry(0.06, 0.076, 0.092, 20)
    const footCollarGeo = new THREE.CylinderGeometry(0.068, 0.068, 0.024, 20)
    const footPositions: [number, number, number][] = [
      [-1.08, 0.046, -0.34],
      [1.3, 0.046, -0.34],
      [-1.08, 0.046, 0.34],
      [1.3, 0.046, 0.34],
    ]
    for (const [fx, fy, fz] of footPositions) {
      const foot = new THREE.Mesh(footGeo, darkAnodizedMat)
      foot.position.set(fx, fy, fz)
      foot.castShadow = true
      foot.receiveShadow = true
      root.add(foot)
      const collar = new THREE.Mesh(footCollarGeo, chromeSteelMat)
      collar.position.set(fx, 0.095, fz)
      root.add(collar)
    }

    const plinth = tagClickable(
      new THREE.Mesh(createBeveledBox(2.68, 0.12, 0.82, 0.04, 0.014), darkAnodizedMat),
    )
    plinth.position.set(0.11, 0.16, 0)
    plinth.castShadow = true
    plinth.receiveShadow = true
    root.add(plinth)

    const baseBeam = tagClickable(
      new THREE.Mesh(createBeveledBox(2.78, 0.22, 0.88, 0.05, 0.018), ceramicWhiteMat),
    )
    baseBeam.position.set(0.11, 0.335, 0)
    baseBeam.castShadow = true
    baseBeam.receiveShadow = true
    root.add(baseBeam)

    const topDeck = new THREE.Mesh(createBeveledBox(2.68, 0.036, 0.78, 0.03, 0.008), brushedAlumMat)
    topDeck.position.set(0.11, 0.45, 0)
    topDeck.receiveShadow = true
    root.add(topDeck)

    const ledMat = new THREE.MeshStandardMaterial({
      color: 0x20d698,
      emissive: 0x16b882,
      emissiveIntensity: 1.35,
      roughness: 0.18,
    })
    const seamFront = new THREE.Mesh(new THREE.BoxGeometry(2.62, 0.015, 0.022), ledMat)
    seamFront.position.set(0.11, 0.224, 0.436)
    root.add(seamFront)
    for (const sx of [-1.255, 1.475]) {
      const seamSide = new THREE.Mesh(new THREE.BoxGeometry(0.02, 0.015, 0.78), ledMat)
      seamSide.position.set(sx, 0.224, 0)
      root.add(seamSide)
    }

    const cheekGeo = createBeveledBox(0.54, 0.11, 0.026, 0.018, 0.005)
    for (const cx of [-0.9, 1.12]) {
      const cheek = new THREE.Mesh(cheekGeo, titaniumTrimMat)
      cheek.position.set(cx, 0.335, 0.438)
      root.add(cheek)
    }
    const boltGeo = new THREE.CylinderGeometry(0.016, 0.016, 0.018, 6).rotateX(Math.PI * 0.5)
    const boltPositions: [number, number][] = [
      [-0.48, 0.375],
      [-0.48, 0.295],
      [0.7, 0.375],
      [0.7, 0.295],
    ]
    for (const [bx, by] of boltPositions) {
      const bolt = new THREE.Mesh(boltGeo, chromeSteelMat)
      bolt.position.set(bx, by, 0.443)
      root.add(bolt)
    }

    const oledBezel = new THREE.Mesh(
      createBeveledBox(0.98, 0.195, 0.022, 0.02, 0.004),
      chromeSteelMat,
    )
    oledBezel.position.set(0.11, 0.335, 0.438)
    root.add(oledBezel)

    const frontOled = createFrontOledPanel(cfg.slotCode)
    const frontPlate = new THREE.Mesh(
      new THREE.PlaneGeometry(0.93, 0.165),
      new THREE.MeshPhysicalMaterial({
        map: frontOled.texture,
        emissiveMap: frontOled.texture,
        emissive: new THREE.Color(0xffffff),
        emissiveIntensity: 0.45,
        roughness: 0.12,
        metalness: 0.08,
        clearcoat: 1.0,
        clearcoatRoughness: 0.06,
      }),
    )
    frontPlate.position.set(0.11, 0.335, 0.452)
    root.add(frontPlate)

    // 左侧固定支座与低风阻切面小从动滚筒。
    const leftBaseMount = tagClickable(
      new THREE.Mesh(createBeveledBox(0.34, 0.12, 0.56, 0.024, 0.008), titaniumTrimMat),
    )
    leftBaseMount.position.set(LEFT_ROLLER_X, 0.52, 0)
    leftBaseMount.castShadow = true
    root.add(leftBaseMount)

    const leftTower = tagClickable(
      new THREE.Mesh(createBeveledBox(0.24, 0.56, 0.15, 0.025, 0.01), ceramicWhiteMat),
    )
    leftTower.position.set(LEFT_ROLLER_X, 0.82, -0.26)
    leftTower.castShadow = true
    root.add(leftTower)

    const leftRib = new THREE.Mesh(
      createBeveledBox(0.07, 0.44, 0.165, 0.012, 0.004),
      titaniumTrimMat,
    )
    leftRib.position.set(LEFT_ROLLER_X, 0.8, -0.26)
    root.add(leftRib)

    const leftBearingCap = new THREE.Mesh(
      new THREE.CylinderGeometry(0.088, 0.098, 0.13, 20).rotateX(Math.PI * 0.5),
      darkAnodizedMat,
    )
    leftBearingCap.position.set(LEFT_ROLLER_X, ROLLER_CENTER_Y, -0.24)
    root.add(leftBearingCap)

    const smallRoller = createPrecisionRoller(SMALL_ROLLER_RADIUS, 0.39, false, null)
    smallRoller.position.set(LEFT_ROLLER_X, ROLLER_CENTER_Y, 0)
    root.add(smallRoller)

    // 右侧张紧滑台：双直线导轨、螺纹丝杆、位移光尺、滑动大轮与伺服电机。
    const railGeo = new THREE.CylinderGeometry(0.022, 0.022, 1.56, 16)
    railGeo.rotateZ(Math.PI * 0.5)
    for (const rz of [-0.19, 0.19]) {
      const rail = new THREE.Mesh(railGeo, chromeSteelMat)
      rail.position.set(0.62, 0.505, rz)
      rail.castShadow = true
      root.add(rail)
    }

    const screwGeo = new THREE.CylinderGeometry(0.025, 0.025, 1.62, 18)
    screwGeo.rotateZ(Math.PI * 0.5)
    const leadScrew = new THREE.Mesh(screwGeo, leadScrewMat)
    leadScrew.position.set(0.62, 0.505, 0)
    root.add(leadScrew)

    const gaugeSlot = new THREE.Mesh(new THREE.BoxGeometry(1.44, 0.012, 0.028), darkAnodizedMat)
    gaugeSlot.position.set(0.62, 0.47, 0.29)
    root.add(gaugeSlot)

    const tensionGaugeMat = new THREE.MeshBasicMaterial({
      color: 0x3cb8ff,
      transparent: true,
      opacity: 0.88,
    })
    const tensionGaugeBar = new THREE.Mesh(new THREE.BoxGeometry(1.0, 0.01, 0.014), tensionGaugeMat)
    tensionGaugeBar.position.set(0.45, 0.478, 0.29)
    root.add(tensionGaugeBar)

    const endBlockGeo = createBeveledBox(0.09, 0.13, 0.52, 0.02, 0.008)
    for (const bx of [-0.16, 1.38]) {
      const block = new THREE.Mesh(endBlockGeo, darkAnodizedMat)
      block.position.set(bx, 0.51, 0)
      block.castShadow = true
      root.add(block)
    }
    const limitLedMat = new THREE.MeshBasicMaterial({ color: 0x36e8a4 })
    const limitLed = new THREE.Mesh(new THREE.SphereGeometry(0.014, 10, 10), limitLedMat)
    limitLed.position.set(1.38, 0.585, 0.22)
    root.add(limitLed)

    const tensionMotor = new THREE.Mesh(
      createBeveledBox(0.15, 0.13, 0.17, 0.02, 0.008),
      titaniumTrimMat,
    )
    tensionMotor.position.set(1.49, 0.51, 0)
    tensionMotor.castShadow = true
    root.add(tensionMotor)

    const rightSlideGroup = new THREE.Group()
    rightSlideGroup.position.set(RIGHT_ROLLER_EXTENDED_X, 0, 0)
    root.add(rightSlideGroup)

    const rightCarriage = tagClickable(
      new THREE.Mesh(createBeveledBox(0.38, 0.13, 0.54, 0.024, 0.008), titaniumTrimMat),
    )
    rightCarriage.position.set(0, 0.54, 0)
    rightCarriage.castShadow = true
    rightSlideGroup.add(rightCarriage)

    const carriageTrim = new THREE.Mesh(
      createBeveledBox(0.39, 0.032, 0.55, 0.012, 0.004),
      chromeSteelMat,
    )
    carriageTrim.position.set(0, 0.6, 0)
    rightSlideGroup.add(carriageTrim)

    const rightTower = tagClickable(
      new THREE.Mesh(createBeveledBox(0.34, 0.62, 0.18, 0.03, 0.012), brushedAlumMat),
    )
    rightTower.position.set(0, 0.8, -0.29)
    rightTower.castShadow = true
    rightSlideGroup.add(rightTower)

    const rightRib = new THREE.Mesh(
      createBeveledBox(0.09, 0.5, 0.195, 0.014, 0.005),
      titaniumTrimMat,
    )
    rightRib.position.set(0, 0.8, -0.29)
    rightSlideGroup.add(rightRib)

    const motorBody = new THREE.Mesh(
      new THREE.CylinderGeometry(0.19, 0.19, 0.32, 24).rotateX(Math.PI * 0.5),
      darkAnodizedMat,
    )
    motorBody.position.set(0, ROLLER_CENTER_Y, -0.54)
    motorBody.castShadow = true
    rightSlideGroup.add(motorBody)

    const finGeo = new THREE.CylinderGeometry(0.218, 0.218, 0.018, 24).rotateX(Math.PI * 0.5)
    for (let finIdx = 0; finIdx < 5; finIdx++) {
      const fin = new THREE.Mesh(finGeo, finIdx % 2 === 0 ? titaniumTrimMat : darkAnodizedMat)
      fin.position.set(0, ROLLER_CENTER_Y, -0.43 - finIdx * 0.052)
      rightSlideGroup.add(fin)
    }

    const encoderGlowMat = new THREE.MeshBasicMaterial({
      color: 0x3ebeff,
      transparent: true,
      opacity: 0.78,
    })
    const largeRoller = createPrecisionRoller(LARGE_ROLLER_RADIUS, 0.4, true, encoderGlowMat)
    largeRoller.position.set(0, ROLLER_CENTER_Y, 0)
    rightSlideGroup.add(largeRoller)

    const largeHit = tagClickable(
      new THREE.Mesh(
        new THREE.CylinderGeometry(
          LARGE_ROLLER_RADIUS + 0.04,
          LARGE_ROLLER_RADIUS + 0.04,
          0.46,
          16,
        ).rotateX(Math.PI * 0.5),
        new THREE.MeshBasicMaterial({ visible: false }),
      ),
    )
    largeHit.position.set(0, ROLLER_CENTER_Y, 0)
    rightSlideGroup.add(largeHit)

    // 主环形皮带与换带退场皮带。
    const initBatch = OVERVIEW_BELT_CODE_BATCHES[index % OVERVIEW_BELT_CODE_BATCHES.length]
    const beltPrint = createPrintedBeltCanvasTexture(initBatch)
    const beltOuterMat = new THREE.MeshStandardMaterial({
      map: beltPrint.texture,
      roughness: 0.74,
      metalness: 0.1,
      transparent: true,
      opacity: 1,
    })
    const beltSideMatLocal = new THREE.MeshStandardMaterial({
      map: beltSideTex,
      color: 0x202836,
      roughness: 0.72,
      metalness: 0.14,
      transparent: true,
      opacity: 1,
    })
    const ringBelt = createDynamicRingBelt(beltOuterMat, beltSideMatLocal)
    tagClickable(ringBelt.outerMesh)
    root.add(ringBelt.group)

    const exitOuterMat = new THREE.MeshStandardMaterial({
      map: beltPrint.texture,
      roughness: 0.74,
      metalness: 0.1,
      emissive: 0x14b882,
      emissiveIntensity: 0.32,
      transparent: true,
      opacity: 0,
    })
    const exitSideMat = new THREE.MeshStandardMaterial({
      color: 0x1d2635,
      roughness: 0.72,
      metalness: 0.14,
      emissive: 0x14b882,
      emissiveIntensity: 0.48,
      transparent: true,
      opacity: 0,
    })
    const exitBelt = createDynamicRingBelt(exitOuterMat, exitSideMat)
    exitBelt.group.visible = false
    root.add(exitBelt.group)

    // 光学相机模组：导光立柱、双拼机身、多环镜头、扫描光幕与顶部状态冠环。
    const camColumn = tagClickable(
      new THREE.Mesh(createBeveledBox(0.14, 1.94, 0.14, 0.025, 0.01), brushedAlumMat),
    )
    camColumn.position.set(CAMERA_COLUMN_X, 1.4, -0.42)
    camColumn.castShadow = true
    root.add(camColumn)

    const colAccent = new THREE.Mesh(
      createBeveledBox(0.044, 1.78, 0.044, 0.01, 0.005),
      titaniumTrimMat,
    )
    colAccent.position.set(CAMERA_COLUMN_X, 1.4, -0.48)
    root.add(colAccent)

    const colChannel = new THREE.Mesh(new THREE.BoxGeometry(0.026, 1.64, 0.014), darkAnodizedMat)
    colChannel.position.set(CAMERA_COLUMN_X, 1.38, -0.348)
    root.add(colChannel)

    const colGuideMat = new THREE.MeshBasicMaterial({
      color: 0x3ebeff,
      transparent: true,
      opacity: 0.42,
    })
    const colGuideLine = new THREE.Mesh(new THREE.BoxGeometry(0.009, 1.58, 0.018), colGuideMat)
    colGuideLine.position.set(CAMERA_COLUMN_X, 1.38, -0.344)
    root.add(colGuideLine)

    const colPulseBeadMat = new THREE.MeshBasicMaterial({
      color: 0x8ef2ff,
      transparent: true,
      opacity: 0.9,
    })
    const colPulseBead = new THREE.Mesh(new THREE.BoxGeometry(0.014, 0.14, 0.022), colPulseBeadMat)
    colPulseBead.position.set(CAMERA_COLUMN_X, 0.8, -0.34)
    root.add(colPulseBead)

    const camArm = tagClickable(
      new THREE.Mesh(createBeveledBox(0.14, 0.11, 0.58, 0.024, 0.01), ceramicWhiteMat),
    )
    camArm.position.set(CAMERA_COLUMN_X, 2.32, -0.18)
    camArm.castShadow = true
    root.add(camArm)

    const camMount = new THREE.Mesh(
      createBeveledBox(0.22, 0.056, 0.24, 0.016, 0.006),
      darkAnodizedMat,
    )
    camMount.position.set(CAMERA_COLUMN_X, 2.24, 0)
    root.add(camMount)

    const camBody = tagClickable(
      new THREE.Mesh(createBeveledBox(0.32, 0.22, 0.22, 0.03, 0.01), titaniumTrimMat),
    )
    camBody.position.set(CAMERA_COLUMN_X, 2.1, 0)
    camBody.castShadow = true
    root.add(camBody)

    for (const cy of [2.21, 1.99]) {
      const armorPlate = new THREE.Mesh(
        createBeveledBox(0.34, 0.024, 0.236, 0.016, 0.004),
        brushedAlumMat,
      )
      armorPlate.position.set(CAMERA_COLUMN_X, cy, 0)
      root.add(armorPlate)
    }

    for (let finOffset = -1.5; finOffset <= 1.5; finOffset += 1) {
      const heatFin = new THREE.Mesh(new THREE.BoxGeometry(0.016, 0.022, 0.17), darkAnodizedMat)
      heatFin.position.set(CAMERA_COLUMN_X + finOffset * 0.058, 2.23, 0)
      root.add(heatFin)
    }

    const camSideLightMat = new THREE.MeshBasicMaterial({
      color: 0x3ebeff,
      transparent: true,
      opacity: 0.92,
    })
    for (const side of [-1, 1]) {
      const sideBlade = new THREE.Mesh(new THREE.BoxGeometry(0.012, 0.135, 0.022), camSideLightMat)
      sideBlade.position.set(CAMERA_COLUMN_X + side * 0.166, 2.1, 0.04)
      root.add(sideBlade)
    }

    const camPlate = new THREE.Mesh(
      new THREE.PlaneGeometry(0.24, 0.072),
      new THREE.MeshStandardMaterial({ map: cameraPlateTex, roughness: 0.28, metalness: 0.2 }),
    )
    camPlate.position.set(CAMERA_COLUMN_X, 2.125, 0.114)
    root.add(camPlate)

    const camLedMat = new THREE.MeshBasicMaterial({ color: 0x36e8a4 })
    const camLed = new THREE.Mesh(new THREE.SphereGeometry(0.014, 10, 10), camLedMat)
    camLed.position.set(CAMERA_COLUMN_X + 0.118, 2.175, 0.113)
    root.add(camLed)

    const lensBarrel = new THREE.Mesh(
      new THREE.CylinderGeometry(0.07, 0.076, 0.138, 28),
      darkAnodizedMat,
    )
    lensBarrel.position.set(CAMERA_COLUMN_X, 1.92, 0)
    root.add(lensBarrel)

    for (const ky of [1.958, 1.918]) {
      const knurlRing = new THREE.Mesh(
        new THREE.CylinderGeometry(0.079, 0.079, 0.018, 28),
        titaniumTrimMat,
      )
      knurlRing.position.set(CAMERA_COLUMN_X, ky, 0)
      root.add(knurlRing)
    }

    const lensBlueRing = new THREE.Mesh(
      new THREE.TorusGeometry(0.076, 0.006, 10, 32),
      lensAccentMat,
    )
    lensBlueRing.rotation.x = Math.PI * 0.5
    lensBlueRing.position.set(CAMERA_COLUMN_X, 1.884, 0)
    root.add(lensBlueRing)

    const lensGlass = new THREE.Mesh(
      new THREE.CylinderGeometry(0.06, 0.06, 0.018, 28),
      sapphireLensMat,
    )
    lensGlass.position.set(CAMERA_COLUMN_X, 1.848, 0)
    root.add(lensGlass)

    const ringLightMat = new THREE.MeshBasicMaterial({ color: 0x62c6f7 })
    const ringLight = new THREE.Mesh(new THREE.TorusGeometry(0.075, 0.009, 10, 32), ringLightMat)
    ringLight.rotation.x = Math.PI * 0.5
    ringLight.position.set(CAMERA_COLUMN_X, 1.856, 0)
    root.add(ringLight)

    const camCableCurve = new THREE.CatmullRomCurve3([
      new THREE.Vector3(CAMERA_COLUMN_X + 0.08, 2.22, -0.04),
      new THREE.Vector3(CAMERA_COLUMN_X + 0.12, 2.4, -0.22),
      new THREE.Vector3(CAMERA_COLUMN_X + 0.1, 2.18, -0.45),
      new THREE.Vector3(CAMERA_COLUMN_X + 0.09, 0.62, -0.46),
    ])
    root.add(new THREE.Mesh(new THREE.TubeGeometry(camCableCurve, 20, 0.012, 8, false), cableMat))

    const barLightBracket = new THREE.Mesh(
      createBeveledBox(0.03, 0.24, 0.15, 0.008, 0.003),
      brushedAlumMat,
    )
    barLightBracket.position.set(CAMERA_COLUMN_X + 0.24, 1.91, 0.085)
    root.add(barLightBracket)

    const barLightHousing = new THREE.Mesh(
      createBeveledBox(0.56, 0.052, 0.068, 0.012, 0.005),
      darkAnodizedMat,
    )
    barLightHousing.position.set(CAMERA_COLUMN_X, 1.77, 0.155)
    barLightHousing.rotation.x = 0.44
    root.add(barLightHousing)

    const barLightDiffMat = new THREE.MeshBasicMaterial({ color: 0xd8f3ff })
    const barLightDiff = new THREE.Mesh(new THREE.PlaneGeometry(0.5, 0.028), barLightDiffMat)
    barLightDiff.position.set(CAMERA_COLUMN_X, 1.744, 0.142)
    barLightDiff.rotation.x = Math.PI * 0.5 + 0.44
    root.add(barLightDiff)

    const laserFanMat = new THREE.MeshBasicMaterial({
      map: laserFanTex,
      color: 0x5ec6f8,
      transparent: true,
      opacity: 0.36,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
    const laserFan = new THREE.Group()
    laserFan.add(new THREE.Mesh(new THREE.PlaneGeometry(0.54, 0.48), laserFanMat))
    const fanCross = new THREE.Mesh(new THREE.PlaneGeometry(BELT_WIDTH + 0.02, 0.48), laserFanMat)
    fanCross.rotation.y = Math.PI * 0.5
    laserFan.add(fanCross)
    laserFan.position.set(CAMERA_COLUMN_X, 1.6, 0)
    root.add(laserFan)

    const scanLineMat = new THREE.MeshBasicMaterial({
      color: 0x7ce6ff,
      transparent: true,
      opacity: 0.9,
    })
    const scanLine = new THREE.Mesh(
      new THREE.BoxGeometry(0.018, 0.01, BELT_WIDTH + 0.02),
      scanLineMat,
    )
    scanLine.position.set(CAMERA_COLUMN_X, 1.38, 0)
    root.add(scanLine)

    const ocrHolo = createOcrHoloTexture()
    redrawOcrHoloTexture(ocrHolo.canvas, ocrHolo.texture, initBatch, false, true)
    const ocrHoloMat = new THREE.MeshBasicMaterial({
      map: ocrHolo.texture,
      transparent: true,
      opacity: 0,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
    const ocrHoloMesh = new THREE.Mesh(new THREE.PlaneGeometry(0.86, 0.295), ocrHoloMat)
    ocrHoloMesh.rotation.order = 'ZYX'
    ocrHoloMesh.rotation.x = -Math.PI * 0.5
    root.add(ocrHoloMesh)

    const crownPort = new THREE.Mesh(
      new THREE.CylinderGeometry(0.032, 0.044, 0.022, 18),
      darkAnodizedMat,
    )
    crownPort.position.set(CAMERA_COLUMN_X, 2.386, 0)
    root.add(crownPort)

    const crownCoreMat = new THREE.MeshBasicMaterial({ color: 0x3b9eff })
    const crownCore = new THREE.Mesh(
      new THREE.CylinderGeometry(0.017, 0.017, 0.008, 16),
      crownCoreMat,
    )
    crownCore.position.set(CAMERA_COLUMN_X, 2.399, 0)
    root.add(crownCore)

    const crownOuterMat = new THREE.MeshBasicMaterial({
      map: crownOuterTex,
      color: 0x62dcff,
      transparent: true,
      opacity: 0.56,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
    const crownOuter = new THREE.Mesh(new THREE.PlaneGeometry(0.56, 0.56), crownOuterMat)
    crownOuter.rotation.x = -Math.PI * 0.5
    crownOuter.position.set(CAMERA_COLUMN_X, 2.432, 0)
    root.add(crownOuter)

    const crownInnerMat = new THREE.MeshBasicMaterial({
      map: crownInnerTex,
      color: 0x62dcff,
      transparent: true,
      opacity: 0.72,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
    const crownInner = new THREE.Mesh(new THREE.PlaneGeometry(0.42, 0.42), crownInnerMat)
    crownInner.rotation.x = -Math.PI * 0.5
    crownInner.position.set(CAMERA_COLUMN_X, 2.437, 0)
    root.add(crownInner)

    const crownBurstMat = new THREE.MeshBasicMaterial({
      color: 0x22e09e,
      transparent: true,
      opacity: 0,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
    const crownBurst = new THREE.Mesh(new THREE.RingGeometry(0.175, 0.21, 48), crownBurstMat)
    crownBurst.rotation.x = -Math.PI * 0.5
    crownBurst.position.set(CAMERA_COLUMN_X, 2.44, 0)
    root.add(crownBurst)

    const freqDisplay = create3DFreqDisplay()
    freqDisplay.group.position.set(LEFT_ROLLER_X + 0.04, 1.78, 0.08)
    freqDisplay.group.rotation.y = 0.06
    root.add(freqDisplay.group)

    const rippleMat = new THREE.MeshBasicMaterial({
      color: 0x16c88a,
      transparent: true,
      opacity: 0,
      side: THREE.DoubleSide,
      depthWrite: false,
    })
    const rippleMesh = new THREE.Mesh(new THREE.RingGeometry(1.18, 1.25, 56), rippleMat)
    rippleMesh.rotation.x = -Math.PI * 0.5
    rippleMesh.scale.set(1.16, 0.56, 1)
    rippleMesh.position.set(0.11, 0.013, 0)
    root.add(rippleMesh)

    ringBelt.update(RIGHT_ROLLER_EXTENDED_X, 1)
    freqDisplay.renderDigits(cfg.baseHz, cfg.slotIndex === 3 ? 'locked_fail' : 'locked_pass', 0)

    // 收集可切换为全息蓝图虚影态的实体网格，并为关键主体轮廓附加 CAD 工程线框。
    const skipGhostSet = new Set<THREE.Object3D>([
      pedOuter,
      pedInner,
      machineAo,
      frontPlate,
      largeHit,
      ocrHoloMesh,
      crownOuter,
      crownInner,
      crownBurst,
      rippleMesh,
      scanLine,
      colPulseBead,
      barLightDiff,
      camPlate,
    ])
    const isUnderSkippedGroup = (obj: THREE.Object3D): boolean => {
      let parent: THREE.Object3D | null = obj
      while (parent) {
        if (
          parent === exitBelt.group ||
          parent === laserFan ||
          parent === freqDisplay.group ||
          skipGhostSet.has(parent)
        ) {
          return true
        }
        parent = parent.parent
      }
      return false
    }

    const solidMeshes: SolidMeshRecord[] = []
    root.traverse((obj) => {
      if (!(obj instanceof THREE.Mesh) || isUnderSkippedGroup(obj)) return
      const isBelt = obj === ringBelt.outerMesh || obj === ringBelt.wallMesh
      solidMeshes.push({
        mesh: obj,
        solidMaterial: obj.material,
        castShadow: obj.castShadow,
        receiveShadow: obj.receiveShadow,
        isBelt,
      })
    })

    const holoEdges: THREE.LineSegments[] = []
    const contourTargets: THREE.Mesh[] = [
      plinth,
      baseBeam,
      leftBaseMount,
      leftTower,
      rightCarriage,
      rightTower,
      camColumn,
      camArm,
      camBody,
      barLightHousing,
    ]
    const smallRim = smallRoller.children[0]
    const largeRim = largeRoller.children[0]
    if (smallRim instanceof THREE.Mesh) contourTargets.push(smallRim)
    if (largeRim instanceof THREE.Mesh) contourTargets.push(largeRim)

    for (const targetMesh of contourTargets) {
      const edgeLine = new THREE.LineSegments(
        new THREE.EdgesGeometry(targetMesh.geometry, 26),
        holoEdgeMat,
      )
      edgeLine.visible = false
      targetMesh.add(edgeLine)
      holoEdges.push(edgeLine)
    }

    const rig: MachineRig = {
      cfg,
      slotState: cfg.slotState,
      enabled: cfg.enabled,
      index,
      root,
      machineAo,
      camPlate,
      barLightDiff,
      solidMeshes,
      holoEdges,
      pedOuter,
      pedOuterMat,
      pedInner,
      pedInnerMat,
      rightSlideGroup,
      leadScrew,
      smallRoller,
      largeRoller,
      ringBelt,
      beltOuterMat,
      beltSideMatLocal,
      exitBelt,
      exitOuterMat,
      exitSideMat,
      beltPrint,
      ocrHolo,
      ocrHoloMesh,
      ocrHoloMat,
      freqDisplay,
      crownCoreMat,
      crownOuter,
      crownOuterMat,
      crownInner,
      crownInnerMat,
      crownBurst,
      crownBurstMat,
      crownOuterAngle: index * 0.9,
      crownInnerAngle: index * 1.4,
      crownBurstProg: 1,
      ledMat,
      frontOled,
      encoderGlowMat,
      tensionGaugeBar,
      tensionGaugeMat,
      limitLedMat,
      camSideLightMat,
      colGuideMat,
      colPulseBead,
      colPulseBeadMat,
      camLedMat,
      ringLightMat,
      barLightDiffMat,
      laserFan,
      laserFanMat,
      scanLine,
      scanLineMat,
      rippleMesh,
      rippleMat,
      badgeLocalAnchor: new THREE.Vector3(CAMERA_COLUMN_X, 2.47, 0.0),
      sideCardLocalAnchor: new THREE.Vector3(0.94, 1.48, 0.08),
      cycleTime: cfg.phaseOffset,
      cycleDur: 8.2 + index * 0.3,
      cycleCounted: false,
      cycleIsFail: cfg.slotIndex === 3,
      firstLockPending: cfg.slotIndex === 1,
      batchSwapped: false,
      exitSnapDone: false,
      batchIdx: index % OVERVIEW_BELT_CODE_BATCHES.length,
      currentBatch: initBatch,
      stage:
        cfg.slotState === 'unconfigured'
          ? 'unconfigured'
          : cfg.slotState === 'disconnected'
            ? 'disconnected'
            : cfg.slotState === 'disabled'
              ? 'standby'
              : 'scanning',
      extension: 1,
      travel: 0,
      flash: 0,
      rippleProg: 1,
      waveSurge: 0,
      liveHz: cfg.baseHz,
      displayHz: cfg.baseHz,
      jumpAccum: 0,
      freqOp: cfg.slotState === 'running' ? 1 : 0,
      lockPop: 0,
      lockGleam: 0,
      holoDirty: true,
    }

    applyRigVisualMode(rig)
    machineRigs.push(rig)
  }

  const initialSlots =
    initialSummary.machines.length === 3 ? initialSummary.machines : OVERVIEW_DEFAULT_SLOTS
  initialSlots.forEach((slotCfg, idx) => buildBeltInspectionMachine(slotCfg, idx))

  // 锁频飞升数据光子池。
  interface ActivePhoton {
    start: THREE.Vector3
    ctrl: THREE.Vector3
    end: THREE.Vector3
    head: THREE.Mesh
    headMat: THREE.MeshBasicMaterial
    tail: THREE.Line
    tailGeo: THREE.BufferGeometry
    tailMat: THREE.LineBasicMaterial
    progress: number
    isFail: boolean
  }
  const activePhotons: ActivePhoton[] = []

  function spawnDataPhoton(rig: MachineRig, isFail: boolean) {
    const start = new THREE.Vector3(CAMERA_COLUMN_X, 2.02, 0.05)
    rig.root.localToWorld(start)

    const end = isFail
      ? new THREE.Vector3(3.15 + (Math.random() - 0.5) * 0.8, 4.15, -1.5)
      : new THREE.Vector3((Math.random() - 0.5) * 1.4, 4.15, -1.5)
    const ctrl = new THREE.Vector3(
      (start.x + end.x) * 0.5,
      Math.max(start.y, end.y) + 0.45,
      (start.z + end.z) * 0.5 - 0.6,
    )

    const colorHex = isFail ? 0xffaa3b : 0x24e6a4
    const headMat = new THREE.MeshBasicMaterial({
      color: colorHex,
      transparent: true,
      opacity: 0.95,
    })
    const head = new THREE.Mesh(new THREE.SphereGeometry(0.052, 10, 10), headMat)
    scene.add(head)

    const tailGeo = new THREE.BufferGeometry()
    tailGeo.setAttribute(
      'position',
      new THREE.BufferAttribute(new Float32Array(PHOTON_TAIL_SEGS * 3), 3),
    )
    const tailMat = new THREE.LineBasicMaterial({
      color: colorHex,
      transparent: true,
      opacity: 0.82,
    })
    const tail = new THREE.Line(tailGeo, tailMat)
    scene.add(tail)

    activePhotons.push({
      start,
      ctrl,
      end,
      head,
      headMat,
      tail,
      tailGeo,
      tailMat,
      progress: 0,
      isFail,
    })
  }

  function evalQuadBezier(
    p0: THREE.Vector3,
    p1: THREE.Vector3,
    p2: THREE.Vector3,
    ratio: number,
    out: THREE.Vector3,
  ) {
    const inv = 1 - ratio
    out.set(
      inv * inv * p0.x + 2 * inv * ratio * p1.x + ratio * ratio * p2.x,
      inv * inv * p0.y + 2 * inv * ratio * p1.y + ratio * ratio * p2.y,
      inv * inv * p0.z + 2 * inv * ratio * p1.z + ratio * ratio * p2.z,
    )
  }

  // 相机轨道状态与交互状态。
  let currentSummary = initialSummary
  let selectedMachineId: number | null = null
  let hoveredMachineId: number | null = null
  let touring = false
  let tourStartMs = performance.now()
  let horizonSurge = 0
  let paused = false
  let disposed = false
  let rafId = 0
  let lastMs = performance.now()

  function getOverviewRadius(): number {
    const aspect = Math.max(1, container.clientWidth) / Math.max(1, container.clientHeight)
    const tanHalf = Math.tan((34 * Math.PI) / 360)
    return Math.max(8.5, 5.86 / (tanHalf * Math.max(1.15, aspect)))
  }

  const camCtrl = {
    theta: 0.0,
    targetTheta: 0.0,
    phi: 1.28,
    targetPhi: 1.28,
    radius: getOverviewRadius(),
    targetRadius: getOverviewRadius(),
    look: new THREE.Vector3(0.54, 2.54, 0.0),
    targetLook: new THREE.Vector3(0.54, 2.54, 0.0),
    dragging: false,
    dragMoved: false,
    lastX: 0,
    lastY: 0,
  }

  function applyCameraPreset(machineId: number | null) {
    if (machineId === null) {
      camCtrl.targetLook.set(0.54, 2.54, 0.0)
      camCtrl.targetRadius = getOverviewRadius()
      camCtrl.targetTheta = 0.0
      camCtrl.targetPhi = 1.28
    } else {
      const targetCfg = OVERVIEW_DEFAULT_SLOTS.find((item) => item.slotIndex === machineId)
      if (!targetCfg) return
      camCtrl.targetLook.set(targetCfg.posX + 0.36, 2.38, 0.0)
      camCtrl.targetRadius = 6.42
      camCtrl.targetTheta = 0.14
      camCtrl.targetPhi = 1.24
    }
  }

  function stopTourIfManual() {
    if (!touring) return
    touring = false
    callbacks.onTourChange(false)
  }

  // 射线拾取与鼠标拖拽缩放事件绑定。
  const raycaster = new THREE.Raycaster()
  const pointerNdc = new THREE.Vector2()

  function hitTestMachine(clientX: number, clientY: number): number | null {
    const rect = renderer.domElement.getBoundingClientRect()
    if (rect.width < 1 || rect.height < 1) return null
    pointerNdc.x = ((clientX - rect.left) / rect.width) * 2 - 1
    pointerNdc.y = -((clientY - rect.top) / rect.height) * 2 + 1
    raycaster.setFromCamera(pointerNdc, camera)
    const hits = raycaster.intersectObjects(clickableMeshes, false)
    return hits.length > 0 ? (hits[0].object.userData.machineId as number) : null
  }

  const handlePointerDown = (event: PointerEvent) => {
    camCtrl.dragging = true
    camCtrl.dragMoved = false
    camCtrl.lastX = event.clientX
    camCtrl.lastY = event.clientY
  }

  const handlePointerMove = (event: PointerEvent) => {
    if (camCtrl.dragging) {
      const dx = event.clientX - camCtrl.lastX
      const dy = event.clientY - camCtrl.lastY
      if (Math.hypot(dx, dy) > 3) camCtrl.dragMoved = true
      camCtrl.lastX = event.clientX
      camCtrl.lastY = event.clientY
      camCtrl.targetTheta -= dx * 0.0052
      camCtrl.targetPhi = Math.max(0.58, Math.min(1.42, camCtrl.targetPhi - dy * 0.0042))
      stopTourIfManual()
      return
    }
    const targetEl = event.target as HTMLElement | null
    if (targetEl?.closest?.('.m-badge, .m-side-card, .upper-deck-layer')) return
    const rect = renderer.domElement.getBoundingClientRect()
    if (
      event.clientX >= rect.left &&
      event.clientX <= rect.right &&
      event.clientY >= rect.top &&
      event.clientY <= rect.bottom
    ) {
      const hitId = hitTestMachine(event.clientX, event.clientY)
      if (hitId !== hoveredMachineId) {
        hoveredMachineId = hitId
        callbacks.onHoverMachine(hitId)
      }
      container.style.cursor = hitId ? 'pointer' : 'grab'
    }
  }

  const handlePointerUp = (event: PointerEvent) => {
    if (!camCtrl.dragging) return
    camCtrl.dragging = false
    if (camCtrl.dragMoved) return
    const rect = renderer.domElement.getBoundingClientRect()
    if (
      event.clientX >= rect.left &&
      event.clientX <= rect.right &&
      event.clientY >= rect.top &&
      event.clientY <= rect.bottom
    ) {
      const hitId = hitTestMachine(event.clientX, event.clientY)
      stopTourIfManual()
      if (hitId !== null) {
        callbacks.onSelectMachine(selectedMachineId === hitId ? null : hitId)
      } else if (selectedMachineId !== null) {
        callbacks.onSelectMachine(null)
      }
    }
  }

  const handleWheel = (event: WheelEvent) => {
    event.preventDefault()
    camCtrl.targetRadius = Math.max(
      3.6,
      Math.min(19.5, camCtrl.targetRadius + event.deltaY * 0.0048),
    )
  }

  const handleDoubleClick = () => {
    stopTourIfManual()
    callbacks.onSelectMachine(null)
  }

  const handleVisibilityChange = () => {
    if (disposed || paused) return
    if (!document.hidden && !rafId) {
      lastMs = performance.now()
      rafId = requestAnimationFrame(animate)
    }
  }

  container.addEventListener('pointerdown', handlePointerDown)
  container.addEventListener('wheel', handleWheel, { passive: false })
  container.addEventListener('dblclick', handleDoubleClick)
  window.addEventListener('pointermove', handlePointerMove)
  window.addEventListener('pointerup', handlePointerUp)
  document.addEventListener('visibilitychange', handleVisibilityChange)

  // 逐帧步进相机、暗棚氛围、三台机台（区分运行态与停机待机态）及 2D 锚点投影。
  const tmpWorld = new THREE.Vector3()
  const tmpProj = new THREE.Vector3()
  const tmpPhotonPt = new THREE.Vector3()

  function projectLocalToScreen(rig: MachineRig, localVec: THREE.Vector3, rect: DOMRect) {
    tmpWorld.copy(localVec)
    rig.root.localToWorld(tmpWorld)
    tmpProj.copy(tmpWorld).project(camera)
    return {
      x: (tmpProj.x * 0.5 + 0.5) * rect.width,
      y: (-tmpProj.y * 0.5 + 0.5) * rect.height,
      visible: tmpProj.z < 1,
    }
  }

  function stepScene(nowMs: number, deltaSec: number) {
    const elapsedSec = nowMs / 1000

    // 推进自动巡屏状态与阻尼相机运镜（有已配置机台时跳过未配置空工位）。
    let tourProgress = 0
    if (touring) {
      const elapsed = nowMs - tourStartMs
      tourProgress = Math.min(1, elapsed / TOUR_DURATION_MS)
      camCtrl.targetTheta += 0.0018
      if (elapsed >= TOUR_DURATION_MS) {
        tourStartMs = nowMs
        const configuredSlots = machineRigs
          .filter((rig) => rig.slotState !== 'unconfigured')
          .map((rig) => rig.cfg.slotIndex)
        const order: (number | null)[] =
          configuredSlots.length > 0 ? [null, ...configuredSlots] : [null]
        const nextScope = order[(order.indexOf(selectedMachineId) + 1) % order.length]
        callbacks.onSelectMachine(nextScope)
      }
    }

    const idleSway = camCtrl.dragging || touring ? 0 : Math.sin(elapsedSec * 0.26) * 0.024
    camCtrl.theta += (camCtrl.targetTheta + idleSway - camCtrl.theta) * Math.min(1, deltaSec * 4.8)
    camCtrl.phi += (camCtrl.targetPhi - camCtrl.phi) * Math.min(1, deltaSec * 4.8)
    camCtrl.radius += (camCtrl.targetRadius - camCtrl.radius) * Math.min(1, deltaSec * 4.8)
    camCtrl.look.lerp(camCtrl.targetLook, Math.min(1, deltaSec * 4.8))

    camera.position.set(
      camCtrl.look.x + camCtrl.radius * Math.sin(camCtrl.phi) * Math.sin(camCtrl.theta),
      camCtrl.look.y + camCtrl.radius * Math.cos(camCtrl.phi),
      camCtrl.look.z + camCtrl.radius * Math.sin(camCtrl.phi) * Math.cos(camCtrl.theta),
    )
    camera.lookAt(camCtrl.look)

    // 推进地坪光学扫描波、空间悬浮微粒与地平线声波光丝。
    const scanCycle = (elapsedSec % 7.5) / 7.5
    if (scanCycle < 0.42) {
      const u = scanCycle / 0.42
      const radius = 0.8 + easeOutCubic(u) * 12.8
      groundScanMesh.scale.set(radius, radius, 1)
      groundScanMat.opacity = Math.sin(u * Math.PI) * 0.28
    } else {
      groundScanMat.opacity = 0
    }

    const pPos = particleGeo.attributes.position as THREE.BufferAttribute
    for (let idx = 0; idx < particleCount; idx++) {
      const pm = particleMeta[idx]
      pPos.setXYZ(
        idx,
        pm.bx + Math.sin(elapsedSec * pm.speed * 0.6 + pm.phase) * 0.28,
        pm.by + Math.cos(elapsedSec * pm.speed + pm.phase) * 0.18,
        pm.bz,
      )
    }
    pPos.needsUpdate = true

    horizonSurge *= Math.exp(-deltaSec * 2.8)
    horizonWaves.forEach((wave, waveIdx) => {
      const pos = wave.geo.attributes.position as THREE.BufferAttribute
      const amp = wave.cfg.amp * (1 + horizonSurge * 0.7)
      for (let ptIdx = 0; ptIdx < horizonPointCount; ptIdx++) {
        const u = ptIdx / (horizonPointCount - 1)
        const px = (u - 0.5) * 21.0 + 0.42
        const env = Math.sin(u * Math.PI)
        const py =
          wave.cfg.y +
          (Math.sin(u * Math.PI * wave.cfg.freq - elapsedSec * wave.cfg.speed + waveIdx) +
            Math.sin(u * Math.PI * wave.cfg.freq * 2.1 + elapsedSec * 1.4) * 0.24) *
            amp *
            env
        pos.setXYZ(ptIdx, px, py, wave.cfg.z)
      }
      pos.needsUpdate = true
    })

    // 推进飞升数据光子轨迹并在抵达时通知上方光学区触发扫光脉冲。
    for (let idx = activePhotons.length - 1; idx >= 0; idx--) {
      const photon = activePhotons[idx]
      photon.progress += deltaSec * 1.32
      if (photon.progress >= 1) {
        callbacks.onPhotonArrived(photon.isFail)
        scene.remove(photon.head)
        scene.remove(photon.tail)
        photon.head.geometry.dispose()
        photon.headMat.dispose()
        photon.tailGeo.dispose()
        photon.tailMat.dispose()
        activePhotons.splice(idx, 1)
        continue
      }
      const eased = easeInOutCubic(photon.progress)
      evalQuadBezier(photon.start, photon.ctrl, photon.end, eased, photon.head.position)
      const tPos = photon.tailGeo.attributes.position as THREE.BufferAttribute
      for (let segIdx = 0; segIdx < PHOTON_TAIL_SEGS; segIdx++) {
        const segRatio = Math.max(0, eased - (segIdx / (PHOTON_TAIL_SEGS - 1)) * 0.22)
        evalQuadBezier(photon.start, photon.ctrl, photon.end, segRatio, tmpPhotonPt)
        tPos.setXYZ(segIdx, tmpPhotonPt.x, tmpPhotonPt.y, tmpPhotonPt.z)
      }
      tPos.needsUpdate = true
      const fade = Math.sin(photon.progress * Math.PI)
      photon.headMat.opacity = 0.95 * fade
      photon.tailMat.opacity = 0.78 * fade
    }

    // 全息蓝图轮廓线柔和呼吸闪烁。
    holoEdgeMat.opacity = 0.42 + 0.14 * Math.sin(elapsedSec * 1.9)

    // 推进三台环形皮带机状态并采集 2D 锚点投影坐标。
    const rect = renderer.domElement.getBoundingClientRect()
    const overlayMachines: MachineOverlayFrame[] = []

    machineRigs.forEach((rig, idx) => {
      const mStat = currentSummary.machines[idx]
      const judged = mStat ? mStat.passedBeltCount + mStat.failedBeltCount : 100
      const failProb = mStat && judged > 0 ? mStat.failedBeltCount / judged : 0.14
      const isSel = selectedMachineId === rig.cfg.slotIndex
      const isDim = selectedMachineId !== null && !isSel
      const isHov = hoveredMachineId === rig.cfg.slotIndex

      if (rig.slotState !== 'running') {
        // 非运行态：区分为「未配置空工位全息虚影」、「相机未连接静止态」与「已停用待机态」。
        const isUnconfigured = rig.slotState === 'unconfigured'
        const isDisconnected = rig.slotState === 'disconnected'
        const inactiveStage = isUnconfigured
          ? 'unconfigured'
          : isDisconnected
            ? 'disconnected'
            : 'standby'
        rig.stage = inactiveStage
        rig.extension += (1.0 - rig.extension) * Math.min(1, deltaSec * 6)
        rig.ringBelt.group.position.set(0, 0, 0)
        rig.ringBelt.group.rotation.set(0, 0, 0)
        rig.beltOuterMat.opacity = 1
        rig.beltSideMatLocal.opacity = 1
        rig.exitBelt.group.visible = false

        const rightX =
          RIGHT_ROLLER_RETRACTED_X +
          (RIGHT_ROLLER_EXTENDED_X - RIGHT_ROLLER_RETRACTED_X) * rig.extension
        rig.rightSlideGroup.position.x = rightX
        rig.ringBelt.update(rightX, rig.extension)

        const gaugeLeft = -0.1
        const gaugeLen = Math.max(0.08, rightX - gaugeLeft)
        rig.tensionGaugeBar.scale.x = gaugeLen
        rig.tensionGaugeBar.position.x = gaugeLeft + gaugeLen * 0.5

        const mutedHex = isUnconfigured ? 0x52a8eb : 0x4e637d
        const holoPulse = 0.78 + 0.22 * Math.sin(elapsedSec * 1.7 + idx)
        rig.frontOled.render(inactiveStage, false, null)
        rig.encoderGlowMat.color.setHex(mutedHex)
        rig.encoderGlowMat.opacity = isUnconfigured ? 0.24 * holoPulse : 0.16
        rig.tensionGaugeMat.color.setHex(mutedHex)
        rig.tensionGaugeMat.opacity = isUnconfigured ? 0.2 : 0.22
        rig.limitLedMat.color.setHex(isUnconfigured ? 0x4b8ec4 : 0x4b5c73)
        rig.camSideLightMat.color.setHex(mutedHex)
        rig.camSideLightMat.opacity = isUnconfigured ? 0.22 : 0.18
        rig.colGuideMat.color.setHex(mutedHex)
        rig.colGuideMat.opacity = isUnconfigured ? 0.18 : 0.14
        rig.colPulseBeadMat.opacity = 0
        rig.laserFanMat.opacity += (0 - rig.laserFanMat.opacity) * Math.min(1, deltaSec * 8)
        rig.scanLineMat.opacity = 0
        rig.ocrHoloMat.opacity += (0 - rig.ocrHoloMat.opacity) * Math.min(1, deltaSec * 8)
        rig.ringLightMat.color.setHex(mutedHex)
        rig.camLedMat.color.setHex(
          isUnconfigured ? 0x5ba8e6 : isDisconnected ? 0xe09634 : 0x5d718c,
        )
        rig.barLightDiffMat.color.setHex(isUnconfigured ? 0x3b6d9e : 0x52657c)
        rig.ledMat.color.setHex(mutedHex)
        rig.ledMat.emissive.setHex(isUnconfigured ? 0x2064a6 : 0x28364a)
        rig.ledMat.emissiveIntensity = isUnconfigured ? 0.42 * holoPulse : 0.3
        rig.pedOuter.rotation.z = isUnconfigured ? elapsedSec * 0.04 : rig.pedOuter.rotation.z
        rig.pedOuterMat.color.setHex(mutedHex)
        rig.pedOuterMat.opacity =
          (isSel ? 0.42 : isUnconfigured ? 0.24 * holoPulse : 0.16) * (isDim ? 0.5 : 1)
        rig.pedInnerMat.color.setHex(mutedHex)
        rig.pedInnerMat.opacity =
          (isSel ? 0.32 : isUnconfigured ? 0.18 * holoPulse : 0.12) * (isDim ? 0.5 : 1)
        rig.crownCoreMat.color.setHex(mutedHex)
        rig.crownOuterMat.color.setHex(mutedHex)
        rig.crownInnerMat.color.setHex(mutedHex)
        rig.crownOuterMat.opacity = (isUnconfigured ? 0.24 * holoPulse : 0.18) * (isDim ? 0.4 : 1)
        rig.crownInnerMat.opacity = (isUnconfigured ? 0.18 * holoPulse : 0.14) * (isDim ? 0.4 : 1)
        rig.crownBurstMat.opacity = 0
        rig.rippleMat.opacity = 0
        rig.freqOp += (0 - rig.freqOp) * Math.min(1, deltaSec * 8)
        rig.freqDisplay.setOpacity(rig.freqOp)
        rig.freqDisplay.waveMatMain.opacity = 0
        rig.freqDisplay.waveMatEcho.opacity = 0

        const stageKey: MachineStageKey = inactiveStage
        const badgePos = projectLocalToScreen(rig, rig.badgeLocalAnchor, rect)
        const sidePos = projectLocalToScreen(rig, rig.sideCardLocalAnchor, rect)
        overlayMachines.push({
          machineId: rig.cfg.slotIndex,
          slotState: rig.slotState,
          enabled: rig.enabled,
          stageKey,
          stageLabel: STAGE_LABEL_MAP[stageKey],
          progress: 0,
          liveHz: rig.liveHz,
          badgeX: badgePos.x,
          badgeY: badgePos.y,
          badgeVisible: badgePos.visible,
          sideX: sidePos.x,
          sideY: sidePos.y,
          sideVisible: sidePos.visible,
        })
        return
      }

      // 运行态：推进五拍闭环（松带 -> 换带 -> 张紧 -> 采图 -> 锁频判定）。
      rig.cycleTime += deltaSec
      if (rig.cycleTime >= rig.cycleDur) {
        rig.cycleTime -= rig.cycleDur
        rig.cycleCounted = false
        rig.batchSwapped = false
        rig.exitSnapDone = false
      }

      const cycleProg = rig.cycleTime / rig.cycleDur
      const prevStage = rig.stage
      let beltVel = 0
      let isScanning = false
      let holoTargetOp = 0
      let freqTargetOp = 0
      let freqMode: 'scanning' | 'locked_pass' | 'locked_fail' = 'scanning'

      rig.ringBelt.group.position.set(0, 0, 0)
      rig.ringBelt.group.rotation.set(0, 0, 0)
      rig.beltOuterMat.opacity = 1
      rig.beltSideMatLocal.opacity = 1
      rig.exitBelt.group.visible = false

      if (cycleProg < 0.07) {
        rig.stage = 'retract'
        const u = cycleProg / 0.07
        rig.extension = 1.0 - 0.92 * easeInOutCubic(u)
        rig.leadScrew.rotation.x -= deltaSec * 15
        freqTargetOp = Math.max(0, 1 - u * 1.8)
        freqMode = rig.cycleIsFail ? 'locked_fail' : 'locked_pass'
      } else if (cycleProg < 0.24) {
        rig.stage = 'swap'
        rig.extension = 0.08
        const swapU = (cycleProg - 0.07) / 0.17

        if (!rig.exitSnapDone) {
          rig.exitSnapDone = true
          const retractRightX =
            RIGHT_ROLLER_RETRACTED_X + (RIGHT_ROLLER_EXTENDED_X - RIGHT_ROLLER_RETRACTED_X) * 0.08
          rig.exitBelt.update(retractRightX, 0.08)
          const exitGlowHex = rig.cycleIsFail ? 0xf4a13c : 0x1ee0a0
          rig.exitOuterMat.emissive.setHex(exitGlowHex)
          rig.exitSideMat.emissive.setHex(exitGlowHex)
        }

        if (swapU < 0.72) {
          const outU = swapU / 0.72
          const easeOut = easeOutCubic(outU)
          const fadeOut = Math.max(0, 1 - easeInQuad(outU))
          const dirX = rig.cycleIsFail ? 0.34 : -0.3
          rig.exitBelt.group.visible = true
          rig.exitBelt.group.position.set(dirX * easeOut, -0.34 * easeInQuad(outU), 0.74 * easeOut)
          rig.exitBelt.group.rotation.x = 0.24 * easeOut
          rig.exitBelt.group.rotation.z = (rig.cycleIsFail ? -0.14 : 0.14) * easeOut
          rig.exitOuterMat.opacity = fadeOut
          rig.exitSideMat.opacity = fadeOut
        }

        if (swapU >= 0.22) {
          if (!rig.batchSwapped) {
            rig.batchSwapped = true
            rig.batchIdx = (rig.batchIdx + 1) % OVERVIEW_BELT_CODE_BATCHES.length
            rig.currentBatch = OVERVIEW_BELT_CODE_BATCHES[rig.batchIdx]
            redrawBeltPrintTexture(rig.beltPrint.canvas, rig.beltPrint.texture, rig.currentBatch)
            rig.holoDirty = true
          }
          const inU = Math.min(1, (swapU - 0.22) / 0.78)
          const land = 1 - easeOutCubic(inU)
          rig.ringBelt.group.position.set(0, 0.28 * land, 0.68 * land)
          rig.ringBelt.group.rotation.x = -0.16 * land
          const inOp = Math.min(1, inU * 1.45)
          rig.beltOuterMat.opacity = inOp
          rig.beltSideMatLocal.opacity = inOp
        } else {
          rig.beltOuterMat.opacity = 0
          rig.beltSideMatLocal.opacity = 0
        }
        freqTargetOp = 0
      } else if (cycleProg < 0.32) {
        rig.stage = 'tension'
        const u = (cycleProg - 0.24) / 0.08
        rig.extension = 0.08 + 0.92 * easeInOutCubic(u)
        rig.leadScrew.rotation.x += deltaSec * 16
        freqTargetOp = u > 0.55 ? ((u - 0.55) / 0.45) * 0.55 : 0
        rig.displayHz = null
        freqMode = 'scanning'
      } else if (cycleProg < 0.8) {
        rig.stage = 'scanning'
        rig.extension = 1.0
        const scanU = (cycleProg - 0.32) / 0.48
        const ramp = Math.min(1, scanU * 5.5) * Math.min(1, (1 - scanU) * 6.5)
        beltVel = rig.cfg.beltSpeed * 1.18 * (0.35 + 0.65 * ramp)
        isScanning = true
        holoTargetOp = scanU > 0.2 ? 0.74 : 0.16
        freqTargetOp = 0.94
        freqMode = 'scanning'

        rig.jumpAccum += deltaSec
        if (rig.jumpAccum >= 0.075 || rig.displayHz === null) {
          rig.jumpAccum = 0
          const spread = (1 - scanU * 0.78) * 5.6 + 0.45
          const swing = (Math.random() * 2 - 1) * spread
          rig.displayHz = Math.max(58.0, Math.min(76.0, rig.cfg.baseHz + swing))
        }
      } else {
        rig.stage = 'locked'
        rig.extension = 1.0
        holoTargetOp = 0.96
        freqTargetOp = 1.0

        if (!rig.cycleCounted) {
          rig.cycleCounted = true
          if (rig.firstLockPending) {
            rig.firstLockPending = false
            rig.cycleIsFail = false
            rig.liveHz = 66.6
          } else {
            rig.cycleIsFail = Math.random() < failProb
            if (rig.cycleIsFail) {
              const isHigh = Math.random() > 0.72
              rig.liveHz = isHigh
                ? Number((70.8 + Math.random() * 2.8).toFixed(1))
                : Number((60.4 + Math.random() * 2.8).toFixed(1))
            } else {
              rig.liveHz = Number((rig.cfg.baseHz + (Math.random() - 0.5) * 1.2).toFixed(1))
            }
          }
          rig.displayHz = rig.liveHz
          rig.flash = 1.0
          rig.rippleProg = 0
          rig.crownBurstProg = 0
          rig.waveSurge = 1.0
          rig.lockPop = 1.0
          rig.lockGleam = 1.0
          rig.holoDirty = true
          horizonSurge = 1.0

          spawnDataPhoton(rig, rig.cycleIsFail)
          callbacks.onCycleLocked({
            machineId: rig.cfg.slotIndex,
            isFail: rig.cycleIsFail,
            frequencyHz: rig.liveHz,
          })
        }
        freqMode = rig.cycleIsFail ? 'locked_fail' : 'locked_pass'
      }

      if (prevStage !== rig.stage) rig.holoDirty = true
      if (rig.holoDirty) {
        rig.holoDirty = false
        redrawOcrHoloTexture(
          rig.ocrHolo.canvas,
          rig.ocrHolo.texture,
          rig.currentBatch,
          rig.stage === 'locked' && rig.cycleIsFail,
          rig.stage === 'scanning',
        )
      }

      const rightX =
        RIGHT_ROLLER_RETRACTED_X +
        (RIGHT_ROLLER_EXTENDED_X - RIGHT_ROLLER_RETRACTED_X) * rig.extension
      rig.rightSlideGroup.position.x = rightX

      const travelDelta = beltVel * deltaSec
      rig.travel += travelDelta
      rig.smallRoller.rotation.z -= travelDelta / SMALL_ROLLER_RADIUS
      rig.largeRoller.rotation.z -= travelDelta / LARGE_ROLLER_RADIUS
      rig.beltPrint.texture.offset.x -= travelDelta / BELT_REPEAT_WORLD_LEN

      const beltMetrics = rig.ringBelt.update(rightX, rig.extension)
      const fanHeight = Math.max(0.14, 1.845 - beltMetrics.camSurfY)
      rig.laserFan.scale.set(1, fanHeight / 0.48, 1)
      rig.laserFan.position.set(CAMERA_COLUMN_X, beltMetrics.camSurfY + fanHeight * 0.5, 0)

      const scanSweep = isScanning ? Math.sin(elapsedSec * 5.2 + idx * 1.3) * 0.12 : 0
      rig.scanLine.position.set(
        CAMERA_COLUMN_X + scanSweep,
        beltMetrics.camSurfY + 0.008 + scanSweep * Math.tan(beltMetrics.alpha),
        0,
      )
      rig.scanLine.rotation.z = beltMetrics.alpha

      rig.ocrHoloMesh.position.set(CAMERA_COLUMN_X, beltMetrics.camSurfY + 0.042, 0)
      rig.ocrHoloMesh.rotation.z = beltMetrics.alpha
      rig.ocrHoloMat.opacity += (holoTargetOp - rig.ocrHoloMat.opacity) * Math.min(1, deltaSec * 8)

      const gaugeLeft = -0.1
      const gaugeLen = Math.max(0.08, rightX - gaugeLeft)
      rig.tensionGaugeBar.scale.x = gaugeLen
      rig.tensionGaugeBar.position.x = gaugeLeft + gaugeLen * 0.5

      rig.flash *= Math.exp(-deltaSec * 3.6)
      rig.waveSurge *= Math.exp(-deltaSec * 3.2)
      rig.lockPop *= Math.exp(-deltaSec * 7.8)
      rig.lockGleam = Math.max(0, rig.lockGleam - deltaSec * 2.1)
      if (rig.rippleProg < 1) rig.rippleProg = Math.min(1, rig.rippleProg + deltaSec * 1.35)

      const lockedHex = rig.cycleIsFail ? 0xffa63d : 0x26e8a6
      const activeHex = rig.stage === 'locked' || rig.flash > 0.12 ? lockedHex : 0x5ec6f8

      rig.frontOled.render(rig.stage, rig.cycleIsFail, rig.displayHz)
      rig.encoderGlowMat.color.setHex(activeHex)
      rig.encoderGlowMat.opacity =
        (isScanning ? 0.88 : rig.stage === 'locked' ? 0.82 : 0.34) + rig.flash * 0.18
      rig.tensionGaugeMat.color.setHex(rig.stage === 'tension' ? 0x56d4ff : activeHex)
      rig.tensionGaugeMat.opacity = rig.stage === 'tension' || isScanning ? 0.92 : 0.45
      rig.limitLedMat.color.setHex(rig.extension > 0.94 ? 0x30e6a8 : 0x5a7392)
      rig.camSideLightMat.color.setHex(activeHex)
      rig.camSideLightMat.opacity =
        (isScanning || rig.stage === 'locked' ? 0.94 : 0.4) + rig.flash * 0.06
      rig.colGuideMat.color.setHex(activeHex)
      rig.colGuideMat.opacity = isScanning ? 0.65 : 0.28
      rig.colPulseBeadMat.color.setHex(isScanning ? 0x98f4ff : activeHex)
      const beadProg = (elapsedSec * (isScanning ? 0.95 : 0.32) + idx * 0.33) % 1
      rig.colPulseBead.position.y = 0.66 + beadProg * 1.44
      rig.colPulseBeadMat.opacity = (isScanning ? 0.95 : 0.22) * Math.sin(beadProg * Math.PI)

      const fanTargetOp = isScanning
        ? 0.42
        : rig.stage === 'locked'
          ? 0.34 + rig.flash * 0.32
          : 0.02
      rig.laserFanMat.color.setHex(activeHex)
      rig.laserFanMat.opacity += (fanTargetOp - rig.laserFanMat.opacity) * Math.min(1, deltaSec * 9)
      rig.scanLineMat.color.setHex(activeHex)
      rig.scanLineMat.opacity = isScanning || rig.stage === 'locked' ? 0.92 : 0.08
      rig.ringLightMat.color.setHex(activeHex)
      rig.camLedMat.color.setHex(
        isScanning ? 0x45e8a6 : rig.stage === 'locked' ? lockedHex : 0x7a92aa,
      )
      rig.barLightDiffMat.color.setHex(isScanning ? 0xe6f8ff : 0x8ea4ba)

      rig.ledMat.color.setHex(activeHex)
      rig.ledMat.emissive.setHex(activeHex)
      rig.ledMat.emissiveIntensity = (isScanning ? 1.25 : 0.72) + rig.flash * 1.45

      rig.pedOuter.rotation.z = elapsedSec * (0.1 + idx * 0.015)
      rig.pedInner.rotation.z = -elapsedSec * (0.16 + idx * 0.02)
      const pedBaseOp = isSel ? 0.78 : isHov ? 0.52 : 0.36
      rig.pedOuterMat.color.setHex(rig.flash > 0.15 ? lockedHex : 0x62c6f7)
      rig.pedOuterMat.opacity = pedBaseOp + rig.flash * 0.35
      rig.pedInnerMat.color.setHex(rig.flash > 0.15 ? lockedHex : 0x42e4b4)
      rig.pedInnerMat.opacity = pedBaseOp * 0.85 + rig.flash * 0.4

      rig.crownOuterAngle +=
        deltaSec * (isScanning ? -0.52 : rig.stage === 'locked' ? -0.22 : -0.26)
      rig.crownInnerAngle += deltaSec * (isScanning ? 2.25 : rig.stage === 'locked' ? 0.38 : 0.42)
      rig.crownOuter.rotation.z = rig.crownOuterAngle
      rig.crownInner.rotation.z = rig.crownInnerAngle

      const crownHex =
        rig.stage === 'locked' || rig.flash > 0.12 ? lockedHex : isScanning ? 0x62dcff : 0x7cb2e0
      const crownFocusBoost = isSel ? 0.18 : isHov ? 0.12 : 0
      const crownDimMul = isDim ? 0.35 : 1.0
      rig.crownCoreMat.color.setHex(crownHex)
      rig.crownOuterMat.color.setHex(crownHex)
      rig.crownInnerMat.color.setHex(crownHex)
      rig.crownOuterMat.opacity =
        ((isScanning || rig.stage === 'locked' ? 0.76 : 0.4) + crownFocusBoost + rig.flash * 0.22) *
        crownDimMul
      rig.crownInnerMat.opacity =
        ((isScanning ? 0.9 : rig.stage === 'locked' ? 0.84 : 0.34) +
          crownFocusBoost +
          rig.flash * 0.2) *
        crownDimMul

      if (rig.crownBurstProg < 1) {
        rig.crownBurstProg = Math.min(1, rig.crownBurstProg + deltaSec * 1.95)
        const burstScale = 1.0 + easeOutCubic(rig.crownBurstProg) * 1.55
        rig.crownBurst.scale.set(burstScale, burstScale, 1)
        rig.crownBurstMat.color.setHex(lockedHex)
        rig.crownBurstMat.opacity = Math.pow(1 - rig.crownBurstProg, 1.7) * 0.82 * crownDimMul
      } else {
        rig.crownBurstMat.opacity = 0
      }

      rig.freqOp += (freqTargetOp - rig.freqOp) * Math.min(1, deltaSec * 8.5)
      rig.freqDisplay.renderDigits(rig.displayHz, freqMode, rig.lockGleam)
      rig.freqDisplay.setOpacity(rig.freqOp * (isDim ? 0.36 : 1.0))

      const popScale = 1 + Math.sin(rig.lockPop * Math.PI) * 0.14
      rig.freqDisplay.group.scale.setScalar(popScale)
      rig.freqDisplay.group.position.y = 1.78 + Math.sin(elapsedSec * 1.6 + idx) * 0.012

      const waveHex =
        freqMode === 'locked_fail' ? 0xf4a13c : freqMode === 'locked_pass' ? 0x22dc9e : 0x62d6ff
      const mainPos = rig.freqDisplay.waveGeoMain.attributes.position as THREE.BufferAttribute
      const echoPos = rig.freqDisplay.waveGeoEcho.attributes.position as THREE.BufferAttribute
      const waveAmp =
        (isScanning ? 0.072 : rig.stage === 'locked' ? 0.022 : 0.01) + rig.waveSurge * 0.055
      const freqRate = freqMode === 'locked_fail' ? 8.8 : isScanning ? 9.5 : 4.2
      for (let ptIdx = 0; ptIdx < mainPos.count; ptIdx++) {
        const u = ptIdx / (mainPos.count - 1)
        const env = Math.sin(u * Math.PI)
        const xLoc = (u - 0.5) * 1.06
        const jitter =
          freqMode === 'locked_fail' ? Math.sin(u * Math.PI * 15 + elapsedSec * 16) * 0.016 : 0
        const y1 =
          (Math.sin(u * Math.PI * 6 - elapsedSec * (freqRate + idx * 0.5)) +
            Math.sin(u * Math.PI * 11 + elapsedSec * 7.2) * 0.25) *
            waveAmp *
            env +
          jitter * env
        const y2 =
          Math.sin(u * Math.PI * 6 - elapsedSec * (freqRate + idx * 0.5) - 0.85) *
          waveAmp *
          0.65 *
          env
        mainPos.setXYZ(ptIdx, xLoc, y1, 0)
        echoPos.setXYZ(ptIdx, xLoc, y2, 0)
      }
      mainPos.needsUpdate = true
      echoPos.needsUpdate = true
      const waveFade = rig.freqOp * (isDim ? 0.35 : 1.0)
      rig.freqDisplay.waveMatMain.color.setHex(waveHex)
      rig.freqDisplay.waveMatMain.opacity = waveFade * (isScanning ? 0.9 : 0.72)
      rig.freqDisplay.waveMatEcho.color.setHex(waveHex)
      rig.freqDisplay.waveMatEcho.opacity = waveFade * 0.36
      rig.freqDisplay.tetherMat.color.setHex(waveHex)
      rig.freqDisplay.tipDotMat.color.setHex(waveHex)

      if (rig.rippleProg < 1) {
        const easeR = 1 - Math.pow(1 - rig.rippleProg, 3)
        const sc = 0.72 + easeR * 0.78
        rig.rippleMesh.scale.set(1.16 * sc, 0.56 * sc, 1)
        rig.rippleMat.color.setHex(rig.cycleIsFail ? 0xe88b1e : 0x16c88a)
        rig.rippleMat.opacity = Math.pow(1 - rig.rippleProg, 1.8) * 0.54
      } else {
        rig.rippleMat.opacity = 0
      }

      const stageKey: MachineStageKey =
        rig.stage === 'locked' ? (rig.cycleIsFail ? 'locked_fail' : 'locked_pass') : rig.stage
      const badgePos = projectLocalToScreen(rig, rig.badgeLocalAnchor, rect)
      const sidePos = projectLocalToScreen(rig, rig.sideCardLocalAnchor, rect)
      overlayMachines.push({
        machineId: rig.cfg.slotIndex,
        slotState: rig.slotState,
        enabled: true,
        stageKey,
        stageLabel: STAGE_LABEL_MAP[stageKey],
        progress: Math.max(0.02, Math.min(1, cycleProg)),
        liveHz: rig.liveHz,
        badgeX: badgePos.x,
        badgeY: badgePos.y,
        badgeVisible: badgePos.visible,
        sideX: sidePos.x,
        sideY: sidePos.y,
        sideVisible: sidePos.visible,
      })
    })

    callbacks.onFrameOverlay({ tourProgress, machines: overlayMachines })
  }

  function animate(nowMs: number) {
    if (disposed || paused || document.hidden) {
      rafId = 0
      return
    }
    const deltaSec = Math.min(0.05, Math.max(0.001, (nowMs - lastMs) / 1000))
    lastMs = nowMs

    stepScene(nowMs, deltaSec)
    renderer.render(scene, camera)
    rafId = requestAnimationFrame(animate)
  }

  function resize() {
    if (disposed) return
    const width = Math.max(1, container.clientWidth)
    const height = Math.max(1, container.clientHeight)
    camera.aspect = width / height
    camera.updateProjectionMatrix()
    renderer.setSize(width, height)
    if (selectedMachineId === null) {
      camCtrl.targetRadius = getOverviewRadius()
    }
  }

  function pause() {
    paused = true
    if (rafId) {
      cancelAnimationFrame(rafId)
      rafId = 0
    }
  }

  function resume() {
    if (disposed) return
    paused = false
    resize()
    if (!document.hidden && !rafId) {
      lastMs = performance.now()
      rafId = requestAnimationFrame(animate)
    }
  }

  function dispose() {
    if (disposed) return
    disposed = true
    pause()

    container.removeEventListener('pointerdown', handlePointerDown)
    container.removeEventListener('wheel', handleWheel)
    container.removeEventListener('dblclick', handleDoubleClick)
    window.removeEventListener('pointermove', handlePointerMove)
    window.removeEventListener('pointerup', handlePointerUp)
    document.removeEventListener('visibilitychange', handleVisibilityChange)

    const disposedGeos = new Set<THREE.BufferGeometry>()
    const disposedMats = new Set<THREE.Material>()
    const disposedTextures = new Set<THREE.Texture>()

    const disposeMaterial = (mat: THREE.Material | null | undefined) => {
      if (!mat || disposedMats.has(mat)) return
      disposedMats.add(mat)
      const texCandidate = mat as {
        map?: THREE.Texture | null
        emissiveMap?: THREE.Texture | null
      }
      if (texCandidate.map && !disposedTextures.has(texCandidate.map)) {
        disposedTextures.add(texCandidate.map)
        texCandidate.map.dispose()
      }
      if (texCandidate.emissiveMap && !disposedTextures.has(texCandidate.emissiveMap)) {
        disposedTextures.add(texCandidate.emissiveMap)
        texCandidate.emissiveMap.dispose()
      }
      mat.dispose()
    }

    scene.traverse((obj) => {
      if (obj instanceof THREE.Mesh || obj instanceof THREE.Line || obj instanceof THREE.Points) {
        if (obj.geometry && !disposedGeos.has(obj.geometry)) {
          disposedGeos.add(obj.geometry)
          obj.geometry.dispose()
        }
        const mats = Array.isArray(obj.material) ? obj.material : [obj.material]
        for (const mat of mats) disposeMaterial(mat)
      }
    })

    // 同步释放未在当前材质槽中挂载的原始实体与全息共享材质。
    for (const rig of machineRigs) {
      for (const record of rig.solidMeshes) {
        const mats = Array.isArray(record.solidMaterial)
          ? record.solidMaterial
          : [record.solidMaterial]
        for (const mat of mats) disposeMaterial(mat)
      }
    }
    for (const sharedMat of [holoGhostBodyMat, holoGhostBeltMat, holoEdgeMat]) {
      disposeMaterial(sharedMat)
    }

    envRenderTarget.dispose()
    renderer.dispose()
    renderer.domElement.remove()
  }

  // 启动首帧渲染循环。
  rafId = requestAnimationFrame(animate)

  return {
    setSelectedMachine(machineId) {
      selectedMachineId = machineId
      applyCameraPreset(machineId)
    },
    setHoveredMachine(machineId) {
      hoveredMachineId = machineId
    },
    setTouring(active) {
      touring = active
      tourStartMs = performance.now()
    },
    syncSlots(slots) {
      slots.forEach((slot) => {
        const rig = machineRigs.find((item) => item.cfg.slotIndex === slot.slotIndex)
        if (!rig) return
        rig.cfg = slot
        rig.slotState = slot.slotState
        rig.enabled = slot.enabled
        rig.frontOled.setCode(slot.slotCode)
        applyRigVisualMode(rig)
      })
    },
    updateSummary(summary) {
      currentSummary = summary
    },
    resize,
    pause,
    resume,
    dispose,
  }
}
