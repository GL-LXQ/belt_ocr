import * as THREE from 'three'
import { afterEach, expect, it, vi } from 'vitest'
import { buildOverviewSlots } from './overview'
import { createOverviewTwinEngine, type StationProjection } from './overviewTwinEngine'
import { createWorkshopScene } from './workshop/workshopScene.js'
import { overviewFixture, overviewSnapshot, runtimeCycle, runtimeMachine } from '../testOverview'

// 保留真实场景、材质、纹理和机械几何，仅替换 jsdom 缺少的 GPU 后端。
const pixelRatio = vi.hoisted(() => vi.fn())
const renderScene = vi.hoisted(() => vi.fn<(scene: THREE.Scene, camera: THREE.Camera) => void>())
const shadowTracker = vi.hoisted(() => ({
  autoUpdate: true as boolean | undefined,
  passes: 0,
}))
vi.mock('three', async (importOriginal) => {
  const three = await importOriginal<typeof THREE>()
  return {
    ...three,
    WebGLRenderer: class {
      domElement = document.createElement('canvas')
      shadowMap: { enabled?: boolean; type?: number; autoUpdate?: boolean; needsUpdate?: boolean } =
        {}
      setPixelRatio = pixelRatio
      capabilities = { getMaxAnisotropy: () => 8 }
      info = { render: { calls: 80 } }
      setSize() {}
      dispose() {}
      render = (scene: THREE.Scene, camera: THREE.Camera) => {
        shadowTracker.autoUpdate = this.shadowMap.autoUpdate
        if (this.shadowMap.enabled && (this.shadowMap.autoUpdate !== false || this.shadowMap.needsUpdate)) {
          shadowTracker.passes++
          this.shadowMap.needsUpdate = false
        }
        renderScene(scene, camera)
      }
    },
    PMREMGenerator: class {
      compileEquirectangularShader() {}
      fromScene() {
        return new three.WebGLRenderTarget(1, 1)
      }
      dispose() {}
    },
  }
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  renderScene.mockClear()
  shadowTracker.autoUpdate = true
  shadowTracker.passes = 0
})

function mockCanvas() {
  const gradient = { addColorStop: () => {} }
  const fillText = vi.fn()
  const context = new Proxy(
    {
      fillText,
      measureText: () => ({ width: 12 }),
      createLinearGradient: () => gradient,
      createRadialGradient: () => gradient,
    },
    {
      get(target, property, receiver) {
        return Reflect.get(target, property, receiver) ?? (() => {})
      },
    },
  )
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(
    context as unknown as CanvasRenderingContext2D,
  )
  return fillText
}

it('未配置工位保留机身材质，单独熄灯并停带，重新配置后恢复原灯光', () => {
  const fillText = mockCanvas()
  const cycle = runtimeCycle('active', 'RUNNING')
  cycle.stages.character_recognition = 'success'
  cycle.recognized_lines = ['BELT123456']
  const snapshot = overviewSnapshot([cycle], [runtimeMachine('5', { active_cycle_id: 'active' })])
  const active = buildOverviewSlots(overviewFixture(), snapshot)
  const workshop = createWorkshopScene(new THREE.WebGLRenderer(), active)
  try {
    const station = workshop.scene.getObjectByName('工位 01')!
    const neighbor = workshop.scene.getObjectByName('工位 03')!
    const screen = station.getObjectByName('黑晶屏') as THREE.Mesh<
      THREE.PlaneGeometry,
      THREE.MeshBasicMaterial
    >
    const belt = station.getObjectByName('BeltSurface') as THREE.Mesh<
      THREE.BufferGeometry,
      THREE.MeshStandardMaterial
    >
    const roller = station.getObjectByName('小滚筒')!
    const slide = station.getObjectByName('张紧滑台')!
    const effects = ['扫描光幕', '带面激光线', '立柱光点'].map((name) =>
      station.getObjectByName(name)!,
    )
    const meshes = station.getObjectsByProperty('isMesh', true) as THREE.Mesh<
      THREE.BufferGeometry,
      THREE.MeshBasicMaterial | THREE.MeshStandardMaterial
    >[]
    const originals = new Map(meshes.map((mesh) => [mesh, mesh.material]))
    const lamps = meshes.filter(
      (mesh) =>
        !effects.includes(mesh) &&
        mesh.name !== '屏幕扫光' &&
        mesh.name !== '黑晶屏' &&
        (mesh.material instanceof THREE.MeshBasicMaterial || mesh.material.emissiveIntensity > 1),
    )
    const seam = lamps.find((mesh) => mesh.material instanceof THREE.MeshStandardMaterial)!
    const lit = seam.material as THREE.MeshStandardMaterial
    const peer = neighbor.getObjectByProperty('material', lit) as typeof seam
    const parkedX = slide.position.x
    const screenTint = screen.material.color.getHex()
    expect(screen.material.toneMapped).toBe(false)
    const screenMap = screen.material.map!
    expect(screenMap.generateMipmaps).toBe(false)
    expect(
      (screenMap.mipmaps as HTMLCanvasElement[]).map((canvas) => [canvas.width, canvas.height]),
    ).toEqual([
      [2048, 256],
      [1024, 128],
      [512, 64],
      [256, 32],
    ])
    expect(screenMap.anisotropy).toBe(8)
    expect((belt.material.map!.image as HTMLCanvasElement).width).toBe(2048)
    expect((belt.material.map!.image as HTMLCanvasElement).height).toBe(256)
    expect(belt.material.map!.anisotropy).toBe(8)
    workshop.update(0.05)
    const rotation = roller.rotation.z
    const texture = belt.material.map!
    const offset = texture.offset.x
    const version = texture.version
    expect(rotation).not.toBe(0)
    expect(slide.position.x).toBeGreaterThan(parkedX)

    fillText.mockClear()
    const empty = buildOverviewSlots(overviewFixture('today', true), snapshot)[0]
    workshop.line.syncSlots([empty, ...active.slice(1)])
    workshop.update(0.05)
    for (const [mesh, original] of originals) {
      if (lamps.includes(mesh)) {
        expect(mesh.material).not.toBe(original)
        expect((mesh.material as THREE.MeshStandardMaterial).emissive.getHex()).toBe(0)
      } else expect(mesh.material).toBe(original)
    }
    expect(peer.material).toBe(lit)
    expect(lit.emissiveIntensity).toBeGreaterThan(1)
    expect(effects.every((part) => !part.visible)).toBe(true)
    expect(screen.material.color.getHex()).toBeLessThan(screenTint)
    expect([...new Set(fillText.mock.calls.map(([value]) => value))]).toEqual(['01', '未配置'])
    expect(texture.version).toBeGreaterThan(version)
    expect(texture.offset.x).toBe(offset)
    expect(roller.rotation.z).toBe(rotation)
    expect(slide.position.x).toBe(parkedX)
    expect(workshop.scene.getObjectByName('收集箱 1')!.visible).toBe(false)

    workshop.line.syncSlots(active)
    for (const [mesh, original] of originals) expect(mesh.material).toBe(original)
    expect(effects.every((part) => part.visible)).toBe(true)
    expect(screen.material.color.getHex()).toBe(screenTint)
    expect(fillText.mock.calls.map(([value]) => value)).toContain('BELT123456')
    workshop.update(0.05)
    expect(roller.rotation.z).toBeLessThan(rotation)
  } finally {
    workshop.dispose()
  }
})

it('在线入库抛带，双车认领满箱，缺箱期间只扫光；支持画质热切和停帧恢复', () => {
  vi.stubGlobal('WebGLRenderingContext', class {})
  const fillText = mockCanvas()
  let nextFrame: FrameRequestCallback | null = null
  let time = performance.now()
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    nextFrame = callback
    return 1
  })
  vi.stubGlobal('cancelAnimationFrame', () => {
    nextFrame = null
  })
  const step = (frames: number) => {
    for (let frame = 0; frame < frames; frame++) {
      time += 50
      nextFrame!(time)
    }
  }
  const advanceUntil = (reached: () => boolean) => {
    for (let frame = 0; frame < 3000 && !reached(); frame++) step(1)
    expect(reached()).toBe(true)
  }
  const summary = overviewFixture()
  const latest = {
    ...summary.slots[2].latest_record!,
    machine_id: 5,
    machine_name: '甲线',
    recognized_lines: ['REALBELT', '1234567A'],
    final_frequency_hz: 42.125,
  }
  summary.slots[0].latest_record = latest
  const idle = buildOverviewSlots(summary, overviewSnapshot())
  const overlay = vi.fn<(value: StationProjection[]) => void>()
  const performanceSample = vi.fn()
  const container = document.createElement('div')
  Object.defineProperty(container, 'clientWidth', { value: 1920 })
  Object.defineProperty(container, 'clientHeight', { value: 1080 })
  vi.stubGlobal('devicePixelRatio', 2)
  const handle = createOverviewTwinEngine(container, idle, {
    onSelectMachine: vi.fn(),
    onFrameOverlay: overlay,
    onPerformance: performanceSample,
  })!
  try {
    handle.resume()
    time = performance.now()
    step(1)
    const scene = renderScene.mock.calls[0][0]
    const station = scene.getObjectByName('工位 01')!
    const roller = station.getObjectByName('小滚筒')!
    const slide = station.getObjectByName('张紧滑台')!
    const initialX = slide.position.x
    const sweep = station.getObjectByName('屏幕扫光')!
    const line = station.parent!
    const bin = (slot = 1) => line.getObjectByName('收集箱 ' + slot)
    const ejections = () => line.getObjectsByProperty('name', '抛带 1')
    const layers = (box: THREE.Object3D) =>
      box.userData.storedBelts.filter((belt: THREE.Mesh) => belt.visible).length
    const sun = scene.children.find(
      (child) => child instanceof THREE.DirectionalLight && child.castShadow,
    ) as THREE.DirectionalLight
    expect(station.getObjectByName('黑晶屏')).toBeDefined()
    const drawnTexts = fillText.mock.calls.map(([value]) => value)
    expect(drawnTexts).toContain('01')
    expect(drawnTexts).toContain('REALBELT')
    expect(drawnTexts).not.toContain('甲线')
    expect(sun.shadow.mapSize.x).toBe(2048)
    expect(pixelRatio).toHaveBeenLastCalledWith(2)
    const shadow = new THREE.WebGLRenderTarget(1, 1)
    sun.shadow.map = shadow
    const disposeMap = vi.spyOn(shadow, 'dispose')
    handle.setQuality('low')
    expect(disposeMap).toHaveBeenCalledTimes(1)
    expect(sun.shadow.map).toBeNull()
    expect(sun.shadow.mapSize.x).toBe(1024)
    expect(pixelRatio).toHaveBeenLastCalledWith(1.25)
    handle.setQuality('high')
    expect(sun.shadow.mapSize.x).toBe(2048)
    expect(pixelRatio).toHaveBeenLastCalledWith(2)
    expect(overlay.mock.lastCall![0]).toHaveLength(3)
    step(200)
    expect(roller.rotation.z).toBe(0)
    expect(ejections()).toHaveLength(0)
    expect(layers(bin()!)).toBe(0)

    // 同一工位两笔可同时在途，装满三条后，后续提交只触发屏幕反馈。
    handle.setAgvPaused(true)
    handle.setCapacity(3)
    const [leftBox, middleBox, rightBox] = [1, 2, 3].map((slot) => bin(slot)!)
    handle.showCommit(1)
    handle.showCommit(1)
    expect(ejections()).toHaveLength(2)
    step(12)
    expect(layers(leftBox)).toBe(4)
    handle.showCommit(1)
    handle.showCommit(1)
    expect(ejections()).toHaveLength(1)
    for (const slot of [2, 3]) {
      for (let i = 0; i < 3; i++) handle.showCommit(slot)
    }
    step(12)
    expect([leftBox, middleBox, rightBox].map(layers)).toEqual([6, 6, 6])
    expect(sweep.visible).toBe(false)
    const cycle = runtimeCycle('active', 'RUNNING')
    const machine = runtimeMachine('5', { active_cycle_id: 'active' })
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot([cycle], [machine])))
    handle.showCommit(1)
    step(1)
    expect(sweep.visible).toBe(true)
    expect(ejections()).toHaveLength(0)
    step(20)
    expect(roller.rotation.z).toBeLessThan(0)
    expect(slide.position.x).toBeGreaterThan(initialX)
    handle.syncSlots(idle)
    const idleRotation = roller.rotation.z

    // 两车分别取走外侧箱，中间满箱原地等待。缺箱期间的提交不带入新箱。
    handle.setAgvPaused(false)
    advanceUntil(() => !bin())
    handle.showCommit(1)
    step(1)
    expect(ejections()).toHaveLength(0)
    expect(sweep.visible).toBe(true)
    advanceUntil(() => rightBox.parent !== line)
    expect(bin(2)).toBe(middleBox)
    advanceUntil(() => !!bin())
    step(12)
    expect(layers(bin()!)).toBe(0)
    handle.showCommit(1)
    step(12)
    expect(layers(bin()!)).toBe(2)
    advanceUntil(() => !bin(2))
    summary.slots[1].machine_id = 57
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot()))
    const replacement = bin(2)!
    handle.showCommit(2)
    step(160)
    expect(bin(2)).toBe(replacement)
    expect(layers(replacement)).toBe(2)
    expect(roller.rotation.z).toBe(idleRotation)

    // 修改阈值与换机均从空箱开始，并清掉旧箱尚在空中的皮带。
    handle.showCommit(1)
    fillText.mockClear()
    handle.setCapacity(5)
    step(24)
    expect(fillText.mock.calls.map(([value]) => value)).toContain('正常')
    expect(layers(bin()!)).toBe(0)
    handle.showCommit(1)
    step(12)
    expect(layers(bin()!)).toBe(1)
    handle.showCommit(1)
    summary.slots[0].machine_id = 55
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot()))
    step(12)
    expect(layers(bin()!)).toBe(0)
    expect(ejections()).toHaveLength(0)
    expect(performanceSample).toHaveBeenCalled()
    handle.setLabels(false)
    overlay.mockClear()
    step(2)
    expect(overlay).not.toHaveBeenCalled()
    handle.pause()
    expect(nextFrame).toBeNull()
    handle.resume()
    expect(nextFrame).toBeTypeOf('function')
    summary.slots[0].machine_id = null
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot()))
    expect(station.visible).toBe(true)
    expect(bin()!.visible).toBe(false)
  } finally {
    handle.dispose()
  }
  expect(container.children).toHaveLength(0)
})

it('巡屏采用缓入缓出外弧转场与停留期连续滑移，三机构图区分且停巡原地静止', () => {
  vi.stubGlobal('WebGLRenderingContext', class {})
  mockCanvas()
  let nextFrame: FrameRequestCallback | null = null
  let time = performance.now()
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    nextFrame = callback
    return 1
  })
  vi.stubGlobal('cancelAnimationFrame', () => {
    nextFrame = null
  })
  const step = (frames: number) => {
    for (let frame = 0; frame < frames; frame++) {
      time += 50
      nextFrame!(time)
    }
  }
  const slots = buildOverviewSlots(overviewFixture(), overviewSnapshot())
  const container = document.createElement('div')
  Object.defineProperty(container, 'clientWidth', { value: 1920 })
  Object.defineProperty(container, 'clientHeight', { value: 1080 })
  const handle = createOverviewTwinEngine(container, slots, {
    onSelectMachine: vi.fn(),
    onFrameOverlay: vi.fn(),
    onPerformance: vi.fn(),
  })!
  try {
    handle.resume()
    time = performance.now()
    step(1)
    const camera = renderScene.mock.lastCall![1] as THREE.PerspectiveCamera
    const canvas = container.firstElementChild as HTMLCanvasElement
    const overviewPos = camera.position.clone()

    // 禁用自由拖拽与滚轮缩放：拖动和滚轮不改变镜头位置。
    canvas.dispatchEvent(new MouseEvent('pointerdown', { button: 0, clientX: 400, clientY: 300 }))
    canvas.dispatchEvent(new MouseEvent('pointermove', { button: 0, clientX: 620, clientY: 180 }))
    canvas.dispatchEvent(new MouseEvent('pointerup', { button: 0, clientX: 620, clientY: 180 }))
    canvas.dispatchEvent(new WheelEvent('wheel', { deltaY: -240 }))
    step(5)
    expect(camera.position.distanceTo(overviewPos)).toBeLessThan(1e-4)

    // 手动选 1/2/3 号机落定后，高度与构图略有差异而非机械平移。
    const heights: number[] = []
    for (const slot of [1, 2, 3]) {
      handle.setSelectedMachine(slot)
      step(20)
      heights.push(camera.position.y)
    }
    expect(heights[1]).toBeGreaterThan(heights[0] + 0.1)
    expect(heights[1]).toBeGreaterThan(heights[2] + 0.1)

    // 巡屏从 1 号机切往 2 号机：中段带外弧微退拉（Z 明显大于两端），且 1.7s 后仍持续缓滑。
    handle.setSelectedMachine(1)
    step(20)
    const startZ = camera.position.z
    handle.setTouring(true)
    handle.setSelectedMachine(2)
    step(17) // 0.85s，处于约 1.7s 缓入缓出中段
    const midZ = camera.position.z
    step(20) // 1.85s，过场完成进入停留滑移段
    const settledPos = camera.position.clone()
    expect(midZ).toBeGreaterThan(Math.max(startZ, settledPos.z) + 0.5)

    step(40) // 再推进 2.0s，验证停留期持续缓慢弧线移动
    const driftedPos = camera.position.clone()
    expect(driftedPos.distanceTo(settledPos)).toBeGreaterThan(0.15)
    expect(driftedPos.distanceTo(settledPos)).toBeLessThan(1.5)

    // 停留期停止巡屏：镜头原地静止不回弹。
    handle.setTouring(false)
    step(10)
    expect(camera.position.distanceTo(driftedPos)).toBeLessThan(1e-4)
  } finally {
    handle.dispose()
  }
})

it('静止帧复用阴影贴图、隐藏零透明扫光网格，并按 20Hz 节流上传指示灯实例色', () => {
  vi.stubGlobal('WebGLRenderingContext', class {})
  mockCanvas()
  let nextFrame: FrameRequestCallback | null = null
  let time = performance.now()
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
    nextFrame = callback
    return 1
  })
  vi.stubGlobal('cancelAnimationFrame', () => {
    nextFrame = null
  })
  const stepMs = (frames: number, intervalMs: number) => {
    for (let frame = 0; frame < frames; frame++) {
      time += intervalMs
      nextFrame!(time)
    }
  }
  const summary = overviewFixture()
  const idle = buildOverviewSlots(summary, overviewSnapshot())
  const container = document.createElement('div')
  Object.defineProperty(container, 'clientWidth', { value: 1920 })
  Object.defineProperty(container, 'clientHeight', { value: 1080 })
  const handle = createOverviewTwinEngine(container, idle, {
    onSelectMachine: vi.fn(),
    onFrameOverlay: vi.fn(),
    onPerformance: vi.fn(),
  })!
  try {
    handle.resume()
    time = performance.now()
    stepMs(1, 16.7)
    const scene = renderScene.mock.calls[0][0]
    const station = scene.getObjectByName('工位 01')!
    const scanFan = station.getObjectByName('扫描光幕')!
    const scanLine = station.getObjectByName('带面激光线')!
    const ledMesh = scene.getObjectByName('环境指示灯') as THREE.InstancedMesh

    // 首帧关闭自动阴影更新并完成初次阴影渲染，后续静止待机帧不再重绘阴影。
    expect(shadowTracker.autoUpdate).toBe(false)
    const settledPasses = shadowTracker.passes
    expect(settledPasses).toBe(1)

    const ledVersionBefore = ledMesh.instanceColor!.version
    stepMs(6, 16.7) // 约 100ms（6 帧）：静止帧零阴影重绘，20Hz 指示灯最多上传 2 次
    expect(shadowTracker.passes).toBe(settledPasses)
    const ledUploads = ledMesh.instanceColor!.version - ledVersionBefore
    expect(ledUploads).toBeGreaterThanOrEqual(1)
    expect(ledUploads).toBeLessThanOrEqual(2)

    // 待机扫光淡出归零后自动隐藏，整个静止期间始终保持 0 次额外阴影重绘。
    stepMs(15, 50)
    expect(scanFan.visible).toBe(false)
    expect(scanLine.visible).toBe(false)
    expect(shadowTracker.passes).toBe(settledPasses)

    // 开启采图后立即恢复扫光可见性，滑台伸出期间触发阴影重绘，到位后停止重绘。
    const cycle = runtimeCycle('scan-opt', 'RUNNING')
    const machine = runtimeMachine('5', { active_cycle_id: 'scan-opt' })
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot([cycle], [machine])))
    stepMs(2, 50)
    expect(scanFan.visible).toBe(true)
    expect(scanLine.visible).toBe(true)
    expect(shadowTracker.passes).toBeGreaterThan(settledPasses)

    // 滑台完全伸出并稳定后，即使皮带滚转也不再重复渲染阴影贴图。
    stepMs(40, 50)
    const extendedPasses = shadowTracker.passes
    stepMs(10, 50)
    expect(shadowTracker.passes).toBe(extendedPasses)

    // 抛带入库期间立即触发阴影更新，全部落箱稳定后恢复静止复用。
    handle.setAgvPaused(true)
    handle.showCommit(1)
    stepMs(2, 50)
    expect(shadowTracker.passes).toBeGreaterThan(extendedPasses)
    stepMs(15, 50)
    const afterLandingPasses = shadowTracker.passes
    stepMs(5, 50)
    expect(shadowTracker.passes).toBe(afterLandingPasses)
  } finally {
    handle.dispose()
  }
})
