import * as THREE from 'three'
import { afterEach, expect, it, vi } from 'vitest'
import { buildOverviewSlots } from './overview'
import { createOverviewTwinEngine, type TwinFrameOverlay } from './overviewTwinEngine'
import { overviewFixture, overviewSnapshot, runtimeCycle, runtimeMachine } from '../testOverview'

// 保留真实场景、材质、纹理和机械几何，仅替换 jsdom 缺少的 GPU 后端。
const renderScene = vi.hoisted(() => vi.fn<(scene: THREE.Scene) => void>())
vi.mock('three', async (importOriginal) => {
  const three = await importOriginal<typeof THREE>()
  return {
    ...three,
    WebGLRenderer: class {
      domElement = document.createElement('canvas')
      shadowMap = {}
      setPixelRatio() {}
      setSize() {}
      dispose() {}
      render = renderScene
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
})

it('待机滚轮静止，真实采图才滚带，仅提交时发射一次光子并显示真实入库读数', () => {
  vi.stubGlobal('WebGLRenderingContext', class {})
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
  const arrived = vi.fn()
  const overlay = vi.fn<(value: TwinFrameOverlay) => void>()
  const handle = createOverviewTwinEngine(document.createElement('div'), idle, {
    onSelectMachine: vi.fn(),
    onTourChange: vi.fn(),
    onHoverMachine: vi.fn(),
    onPhotonArrived: arrived,
    onFrameOverlay: overlay,
  })!
  try {
    step(1)
    const scene = renderScene.mock.calls[0][0]
    const belt = scene.getObjectsByProperty('type', 'Mesh').find((object) => {
      const mesh = object as THREE.Mesh<THREE.BufferGeometry, THREE.MeshStandardMaterial>
      const canvas = mesh.material.map?.image
      return (
        mesh.userData.slotIndex === 1 &&
        canvas instanceof HTMLCanvasElement &&
        canvas.width === 1024
      )
    }) as THREE.Mesh<THREE.BufferGeometry, THREE.MeshStandardMaterial>
    const texture = belt.material.map!
    const initialOffset = texture.offset.x
    step(200)
    expect(texture.offset.x).toBe(initialOffset)
    expect(arrived).not.toHaveBeenCalled()
    expect(overlay.mock.lastCall![0].machines[0].stageKey).toBe('idle')
    expect(fillText.mock.calls.map(([text]) => text)).toContain('42.125')

    const cycle = runtimeCycle('active', 'RUNNING')
    const machine = runtimeMachine('5', { active_cycle_id: cycle.cycle_id })
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot([cycle], [machine])))
    step(4)
    expect(texture.offset.x).toBeLessThan(initialOffset)
    expect(overlay.mock.lastCall![0].machines[0].stageKey).toBe('scanning')

    summary.slots[0].latest_record = {
      ...latest,
      cycle_id: 'active',
      recognized_lines: ['NEWCODE'],
      final_frequency_hz: null,
    }
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot()))
    const stoppedOffset = texture.offset.x
    handle.showCommit(1)
    step(1)
    expect(overlay.mock.lastCall![0].machines[0].stageKey).toBe('locked')
    step(40)
    expect(texture.offset.x).toBe(stoppedOffset)
    expect(arrived).toHaveBeenCalledTimes(1)
    expect(fillText.mock.calls.map(([text]) => text)).toEqual(
      expect.arrayContaining(['NEWCODE', '—']),
    )
    expect(overlay.mock.lastCall![0].machines[0].stageKey).toBe('idle')
    // 机台重新映射到同一物理工位时，清除前一台机的入库闪光。
    handle.showCommit(1)
    summary.slots[0].machine_id = 55
    summary.slots[0].latest_record = null
    handle.syncSlots(buildOverviewSlots(summary, overviewSnapshot([], [runtimeMachine('55')])))
    step(1)
    expect(overlay.mock.lastCall![0].machines[0].stageKey).toBe('idle')
    handle.pause()
    expect(nextFrame).toBeNull()
    handle.resume()
    expect(nextFrame).toBeTypeOf('function')
  } finally {
    handle.dispose()
  }
})
