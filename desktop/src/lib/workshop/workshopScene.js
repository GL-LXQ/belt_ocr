import * as THREE from 'three'
import { createFactoryBackdrop, createSunnyFactoryEnvironment } from './factoryBackdrop.js'
import { createBeltMachineLine } from './beltLine.js'
import { createForkliftController } from './forkliftFleet.js'

/** 组合 v18 的日光、仓储、三台检测机和两台满箱回收叉车。 */
export function createWorkshopScene(renderer, slots) {
  const scene = new THREE.Scene()
  scene.background = new THREE.Color('#dce6f0')
  scene.fog = new THREE.Fog('#dce6f0', 24, 105)
  const environment = createSunnyFactoryEnvironment(THREE, renderer)
  scene.environment = environment.texture
  scene.environmentIntensity = 0.56
  scene.add(new THREE.HemisphereLight('#e8f1fa', '#8092a6', 1.06))
  const sun = new THREE.DirectionalLight('#fff4dc', 2.36)
  sun.position.set(14, 22, 14)
  sun.target.position.set(0, 1, 1.5)
  sun.castShadow = true
  Object.assign(sun.shadow.camera, { near: 4, far: 62, left: -13, right: 13, top: 11, bottom: -14 })
  sun.shadow.camera.updateProjectionMatrix()
  sun.shadow.mapSize.set(2048, 2048)
  sun.shadow.bias = -0.00035
  sun.shadow.normalBias = 0.022
  const rim = new THREE.DirectionalLight('#e8f1fa', 0.5)
  rim.position.set(0, 18, -28)
  scene.add(sun, sun.target, rim)

  const maxAnisotropy = renderer.capabilities.getMaxAnisotropy()
  const backdrop = createFactoryBackdrop(THREE, {
    scene,
    maxAnisotropy,
  })
  backdrop.setWallColor('#cdd7e2')
  backdrop.disableRackShadows()
  const line = createBeltMachineLine(THREE, backdrop, slots, maxAnisotropy)
  const fleet = createForkliftController(THREE, backdrop, line)
  scene.add(backdrop.group, line.group, fleet.group)

  // 首次同步会切换灯具材质，先登记原材质以及在线入库时才使用的抛带几何。
  const resources = new Set(line.resources)
  scene.traverse((object) => {
    if (object.isInstancedMesh) resources.add(object)
    if (object.geometry) resources.add(object.geometry)
    if (!object.material) return
    for (const mat of [object.material].flat()) {
      resources.add(mat)
      for (const value of Object.values(mat)) if (value?.isTexture) resources.add(value)
    }
  })
  line.syncSlots(slots)
  return {
    scene,
    sun,
    line,
    fleet,
    zones: backdrop.machineZones,
    scale: backdrop.machineScale,
    baseY: backdrop.islandHeight + 0.012,
    update(dt) {
      backdrop.update(dt)
      const lineDirty = line.update(dt)
      const fleetDirty = fleet.update(dt)
      return lineDirty || fleetDirty || line.consumeShadowDirty()
    },
    dispose() {
      for (const resource of resources) resource.dispose()
      environment.dispose()
      sun.shadow.dispose()
      scene.clear()
    },
  }
}
