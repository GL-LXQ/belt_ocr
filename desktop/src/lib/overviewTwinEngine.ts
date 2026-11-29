import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import { createWorkshopScene } from './workshop/workshopScene.js'
import { tourDurationMs, type OverviewScope, type OverviewSlotMachine } from './overview'

export type RenderQuality = 'low' | 'high'
export type FrameLimit = 0 | 30 | 60
export type CameraPreset = 'overview' | 'machines' | 'racks' | 'agv'

const MANUAL_FLIGHT_SECONDS = 0.6
const TOUR_FLIGHT_SECONDS = 1.7
const TOUR_DWELL_SECONDS = tourDurationMs / 1000

// 三台工位特写略作角度和高度区分，避免巡屏时沿横轴机械平移。
const FOCUS_SHOTS = [
  { offsetX: -0.25, height: 3.02, distZ: 6.95, lookOffsetX: 0.08, driftDir: 1 },
  { offsetX: 0.45, height: 3.22, distZ: 6.85, lookOffsetX: 0.14, driftDir: -1 },
  { offsetX: 0.78, height: 2.98, distZ: 6.95, lookOffsetX: 0.16, driftDir: -1 },
] as const

export interface StationAnchor {
  x: number
  y: number
  scale: number
  visible: boolean
}
export interface StationProjection {
  frequency: StationAnchor
  quantity: StationAnchor
  badge: StationAnchor
  holo: StationAnchor
}
export interface OverviewTwinCallbacks {
  onSelectMachine(slot: OverviewScope): void
  onManualCamera(): void
  onFrameOverlay(anchors: StationProjection[]): void
  onPerformance(calls: number, fps: number): void
}
export interface OverviewTwinEngine {
  syncSlots(slots: readonly OverviewSlotMachine[]): void
  showCommit(slot: number): void
  sweepOcr(slot: number): void
  setSelectedMachine(slot: OverviewScope): void
  setTouring(active: boolean): void
  setCameraPreset(preset: CameraPreset): void
  setQuality(quality: RenderQuality): void
  setFrameLimit(limit: FrameLimit): void
  setLabels(visible: boolean): void
  setAgvPaused(paused: boolean): void
  setCapacity(capacity: number): void
  resize(): void
  pause(): void
  resume(): void
  dispose(): void
}

/** 管理阳光车间的 WebGL 生命周期、视角、画质及双侧标注投影。 */
export function createOverviewTwinEngine(
  container: HTMLElement,
  slots: readonly OverviewSlotMachine[],
  callbacks: OverviewTwinCallbacks,
): OverviewTwinEngine | null {
  if (typeof WebGLRenderingContext === 'undefined') return null
  let renderer: THREE.WebGLRenderer
  try {
    renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance' })
  } catch {
    return null
  }
  renderer.shadowMap.enabled = true
  renderer.shadowMap.type = THREE.PCFShadowMap
  renderer.toneMapping = THREE.ACESFilmicToneMapping
  renderer.toneMappingExposure = 1.13
  renderer.outputColorSpace = THREE.SRGBColorSpace
  container.appendChild(renderer.domElement)
  const workshop = createWorkshopScene(renderer, slots)
  const camera = new THREE.PerspectiveCamera(45, 1, 0.2, 130)
  const controls = new OrbitControls(camera, renderer.domElement)
  controls.enableDamping = true
  controls.dampingFactor = 0.06
  controls.maxPolarAngle = Math.PI * 0.49
  controls.minDistance = 2.6
  controls.maxDistance = 42
  let width = 1,
    height = 1
  let selected: OverviewScope = null
  let preset: CameraPreset | 'focus' | 'manual' = 'overview'
  let touring = false
  let quality: RenderQuality = 'low'
  let limit: FrameLimit = 60
  let labels = true
  let paused = true
  let frame = 0
  let previousFrame = 0,
    nextFrame = 0,
    sampleStart = 0,
    sampleFrames = 0
  let flight = 1
  let flightDuration = MANUAL_FLIGHT_SECONDS
  let flightArcZ = 0
  let flightArcY = 0
  let shotTime = 0
  const start = new THREE.Vector3(),
    startLook = new THREE.Vector3()
  const destination = new THREE.Vector3(),
    look = new THREE.Vector3()
  const projectPoint = new THREE.Vector3()
  const caster = new THREE.Raycaster(),
    pointer = new THREE.Vector2()
  let down: { x: number; y: number } | null = null

  // 计算当前镜头姿态；巡屏模式下叠加缓慢弧线滑移与轻微推近，避免到点后画面僵停。
  function computeShotPose(outPos: THREE.Vector3, outLook: THREE.Vector3, driftSeconds: number) {
    if (preset === 'focus' && selected !== null) {
      const zone = workshop.zones[selected - 1]
      const shot = FOCUS_SHOTS[selected - 1]
      // 为顶部三卡预留画幅，特写仍能同时看见相机冠部与机座。
      outPos.set(zone.x + shot.offsetX, shot.height, zone.z + shot.distZ)
      outLook.set(zone.x + shot.lookOffsetX, 2.3, zone.z)
      if (!touring) return
      const phase = (driftSeconds / TOUR_DWELL_SECONDS) * Math.PI
      const sweep = -Math.cos(phase)
      const yaw = shot.driftDir * sweep * 0.085
      const zoomScale = 1 - sweep * 0.032
      const relX = (outPos.x - outLook.x) * zoomScale
      const relZ = (outPos.z - outLook.z) * zoomScale
      const cos = Math.cos(yaw)
      const sin = Math.sin(yaw)
      outPos.x = outLook.x + relX * cos + relZ * sin
      outPos.z = outLook.z - relX * sin + relZ * cos
      outPos.y += sweep * 0.08
    } else if (preset === 'machines') {
      outPos.set(1.1, 3.35, 10.1)
      outLook.set(0, 1.6, 4.5)
    } else if (preset === 'racks') {
      outPos.set(2.3, 4.9, 0.6)
      outLook.set(-2.6, 2.8, -8.2)
    } else {
      // 全景采用紧致微俯视视角（约 13° 俯角），按当前画幅宽高比精确推算距机台距离，三机饱满居中且完整展示后景货架层次。
      const aspect = Math.max(1.0, width / height)
      const pitch = 0.225
      const dist = 7.18 / (aspect * Math.tan(Math.PI / 8)) + 0.44
      outLook.set(0.02, 2.62, 3.65)
      outPos.set(
        outLook.x + 0.08,
        outLook.y + dist * Math.sin(pitch),
        outLook.z + dist * Math.cos(pitch),
      )
      if (!touring) return
      const phase = (driftSeconds / TOUR_DWELL_SECONDS) * Math.PI
      const sweep = -Math.cos(phase)
      const yaw = sweep * 0.055
      const zoomScale = 1.03 - sweep * 0.02
      const relX = (outPos.x - outLook.x) * zoomScale
      const relZ = (outPos.z - outLook.z) * zoomScale
      const cos = Math.cos(yaw)
      const sin = Math.sin(yaw)
      outPos.x = outLook.x + relX * cos + relZ * sin
      outPos.z = outLook.z - relX * sin + relZ * cos
      outPos.y += Math.sin(phase) * 0.18
    }
  }

  function composeCamera(instant = false) {
    if (preset === 'manual' || preset === 'agv') return
    shotTime = 0
    computeShotPose(destination, look, 0)
    start.copy(camera.position)
    startLook.copy(controls.target)
    const lateralSpan = Math.abs(destination.x - start.x)
    flightDuration = touring ? TOUR_FLIGHT_SECONDS : MANUAL_FLIGHT_SECONDS
    flightArcZ = touring ? Math.min(2.1, lateralSpan * 0.3) : Math.min(0.75, lateralSpan * 0.12)
    flightArcY = touring ? Math.min(0.42, lateralSpan * 0.065) : Math.min(0.16, lateralSpan * 0.025)
    flight = instant ? 1 : 0
    if (instant) {
      camera.position.copy(destination)
      controls.target.copy(look)
      controls.update()
    }
  }

  function resize() {
    width = Math.max(1, container.clientWidth)
    height = Math.max(1, container.clientHeight)
    const dpr = window.devicePixelRatio || 1
    const physicalWidth = Math.max(width, window.screen.width) * dpr
    renderer.setPixelRatio(
      Math.min(dpr, quality === 'high' ? 2 : physicalWidth >= 3840 ? 1.25 : 1.5),
    )
    renderer.setSize(width, height)
    camera.aspect = width / height
    camera.updateProjectionMatrix()
    if (preset === 'overview' && !touring) composeCamera(true)
  }

  const anchors = workshop.zones.map((zone) => {
    const position = (x: number, y: number, z = 0.12) =>
      new THREE.Vector3(
        zone.x + x * workshop.scale,
        workshop.baseY + y * workshop.scale,
        zone.z + z * workshop.scale,
      )
    return {
      frequency: position(-0.84, 1.28),
      quantity: position(1.02, 1.48),
      badge: position(0.16, 2.5, 0),
      holo: position(0.06, 1.5, 0.24),
    }
  })
  const projected = anchors.map(() => ({
    frequency: { x: 0, y: 0, scale: 1, visible: false },
    quantity: { x: 0, y: 0, scale: 1, visible: false },
    badge: { x: 0, y: 0, scale: 1, visible: false },
    holo: { x: 0, y: 0, scale: 1, visible: false },
  }))
  function project(point: THREE.Vector3, anchor: StationAnchor) {
    projectPoint.copy(point).project(camera)
    anchor.x = (projectPoint.x * 0.5 + 0.5) * width
    anchor.y = (-projectPoint.y * 0.5 + 0.5) * height
    anchor.visible =
      Math.abs(projectPoint.z) < 1 &&
      Math.abs(projectPoint.x) < 1.12 &&
      Math.abs(projectPoint.y) < 1.12
    anchor.scale = THREE.MathUtils.clamp(
      (11.6 / Math.max(4.5, camera.position.distanceTo(point))) *
        THREE.MathUtils.clamp(height / 920, 0.84, 1.1),
      0.66,
      1.18,
    )
  }

  function animate(now: number) {
    frame = 0
    if (paused || document.hidden) return
    frame = requestAnimationFrame(animate)
    const interval = limit ? 1000 / limit : 0
    if (interval && now + 0.5 < nextFrame) return
    nextFrame = interval
      ? nextFrame + interval * Math.max(1, Math.floor((now + 0.5 - nextFrame) / interval) + 1)
      : now
    const dt = Math.min(0.065, Math.max(0, (now - previousFrame) / 1000))
    previousFrame = now
    workshop.update(dt)
    if (preset === 'agv') {
      const pose = workshop.fleet.getPrimaryPose()
      const sin = Math.sin(pose.yaw),
        cos = Math.cos(pose.yaw)
      destination.set(
        pose.x - sin * 4.6 + cos * 2.1,
        2.9 + pose.forkY * 0.25,
        pose.z - cos * 4.6 - sin * 2.1,
      )
      look.set(pose.x, 1.05 + pose.forkY * 0.35, pose.z)
      const mix = 1 - Math.exp(-dt * 4.2)
      camera.position.lerp(destination, mix)
      controls.target.lerp(look, mix)
    } else if (preset !== 'manual') {
      if (touring) {
        shotTime += dt
        computeShotPose(destination, look, shotTime)
      }
      if (flight < 1) {
        flight = Math.min(1, flight + dt / flightDuration)
        // 巡屏采用缓入缓出 S 曲线并叠加坡度柔和的外弧微退拉，手工切镜保持干脆缓出。
        const mix = touring
          ? flight < 0.5
            ? 4 * flight * flight * flight
            : 1 - (-2 * flight + 2) ** 3 / 2
          : 1 - (1 - flight) ** 3
        camera.position.lerpVectors(start, destination, mix)
        controls.target.lerpVectors(startLook, look, mix)
        const arc = Math.sin(Math.PI * mix)
        camera.position.z += flightArcZ * arc
        camera.position.y += flightArcY * arc
      } else if (touring) {
        camera.position.copy(destination)
        controls.target.copy(look)
      }
    }
    controls.update()
    renderer.render(workshop.scene, camera)
    if (labels) {
      anchors.forEach((pair, i) => {
        project(pair.frequency, projected[i].frequency)
        project(pair.quantity, projected[i].quantity)
        project(pair.badge, projected[i].badge)
        project(pair.holo, projected[i].holo)
      })
      callbacks.onFrameOverlay(projected)
    }
    sampleFrames++
    if (now - sampleStart >= 500) {
      callbacks.onPerformance(
        renderer.info.render.calls,
        Math.round((sampleFrames * 1000) / (now - sampleStart)),
      )
      sampleStart = now
      sampleFrames = 0
    }
  }

  function pointerDown(event: PointerEvent) {
    down = event.button === 0 ? { x: event.clientX, y: event.clientY } : null
  }
  function pointerUp(event: PointerEvent) {
    const origin = down
    down = null
    if (!origin || Math.hypot(event.clientX - origin.x, event.clientY - origin.y) > 5) return
    const rect = renderer.domElement.getBoundingClientRect()
    pointer.set(
      ((event.clientX - rect.left) / width) * 2 - 1,
      (-(event.clientY - rect.top) / height) * 2 + 1,
    )
    caster.setFromCamera(pointer, camera)
    const hit = caster.intersectObjects(workshop.line.hits, false)[0]
    const target = hit ? Number(hit.object.userData.machineIndex) + 1 : null
    callbacks.onSelectMachine(target === selected ? null : target)
  }
  function manualCamera() {
    touring = false
    preset = 'manual'
    flight = 1
    callbacks.onManualCamera()
  }
  renderer.domElement.addEventListener('pointerdown', pointerDown)
  renderer.domElement.addEventListener('pointerup', pointerUp)
  controls.addEventListener('start', manualCamera)
  resize()

  function pause() {
    paused = true
    cancelAnimationFrame(frame)
    frame = 0
  }
  return {
    syncSlots: workshop.line.syncSlots,
    showCommit(slot) {
      if (!paused) workshop.line.showCommit(slot - 1)
    },
    sweepOcr(slot) {
      if (!paused) workshop.line.sweep(slot - 1)
    },
    setCapacity: workshop.line.setCapacity,
    setAgvPaused: workshop.fleet.setPaused,
    setLabels(visible) {
      labels = visible
    },
    setSelectedMachine(slot) {
      selected = slot
      workshop.line.select(slot === null ? null : slot - 1)
      preset = slot === null ? 'overview' : 'focus'
      composeCamera()
    },
    setTouring(active) {
      if (touring === active) return
      touring = active
      if (active) {
        composeCamera()
      } else if (flight < 1) {
        // 过场中途停巡时从当前位置柔和收尾至静态构图，避免切曲线引起跳帧。
        computeShotPose(destination, look, 0)
        start.copy(camera.position)
        startLook.copy(controls.target)
        flight = 0
        flightDuration = MANUAL_FLIGHT_SECONDS
        flightArcZ = 0
        flightArcY = 0
      }
    },
    setCameraPreset(value) {
      preset = value
      composeCamera()
    },
    setQuality(value) {
      if (value === quality) return
      quality = value
      limit = quality === 'low' ? 60 : 0
      const shadow = workshop.sun.shadow
      shadow.map?.dispose()
      shadow.map = null
      shadow.mapSize.setScalar(quality === 'low' ? 1024 : 2048)
      renderer.shadowMap.needsUpdate = true
      resize()
    },
    setFrameLimit(value) {
      limit = value
      nextFrame = 0
    },
    resize,
    pause,
    resume() {
      if (!paused || document.hidden) return
      paused = false
      resize()
      nextFrame = sampleStart = previousFrame = performance.now()
      sampleFrames = 0
      frame = requestAnimationFrame(animate)
    },
    dispose() {
      pause()
      renderer.domElement.removeEventListener('pointerdown', pointerDown)
      renderer.domElement.removeEventListener('pointerup', pointerUp)
      controls.removeEventListener('start', manualCamera)
      controls.dispose()
      workshop.dispose()
      renderer.dispose()
      renderer.domElement.remove()
    },
  }
}
