import * as THREE from 'three'
import * as BufferGeometryUtils from 'three/addons/utils/BufferGeometryUtils.js'
import { mergeParts } from './geometry.js'
import {
  createBeveledBox,
  createBeltTexture,
  createAeroFacetGeometry,
  createDynamicRingBelt,
  SMALL_ROLLER_RADIUS,
  LARGE_ROLLER_RADIUS,
  ROLLER_CENTER_Y,
  LEFT_ROLLER_X,
  RIGHT_ROLLER_RETRACTED_X,
  RIGHT_ROLLER_EXTENDED_X,
  BELT_WIDTH,
  BELT_REPEAT_WORLD_LEN,
  CAMERA_COLUMN_X,
} from './beltGeometry.js'
import { createMachineDisplay } from './machineDisplay'

/**
 * 按材质与渲染顺序自动合批容器内的静态子网格（零画质损失，显著压低 Draw Call）
 */
function batchStaticMeshesByMaterial(container, excludeSet, mergeFn) {
  const buckets = new Map()
  const toRemove = []
  const uniqueOldGeos = new Set()

  for (const child of container.children) {
    if (!child.isMesh || child.children.length > 0) continue
    if (excludeSet && excludeSet.has(child)) continue
    const mat = child.material
    const key = `${mat.uuid}|${child.renderOrder}`
    if (!buckets.has(key)) {
      buckets.set(key, {
        mat,
        renderOrder: child.renderOrder,
        castShadow: false,
        receiveShadow: false,
        meshes: [],
      })
    }
    const b = buckets.get(key)
    b.meshes.push(child)
    if (child.castShadow) b.castShadow = true
    if (child.receiveShadow) b.receiveShadow = true
  }

  for (const bucket of buckets.values()) {
    if (bucket.meshes.length <= 1) continue
    const geos = []
    for (const m of bucket.meshes) {
      m.updateMatrix()
      const g = m.geometry.clone()
      g.applyMatrix4(m.matrix)
      geos.push(g)
      uniqueOldGeos.add(m.geometry)
      toRemove.push(m)
    }
    const mergedGeo = mergeParts(THREE, mergeFn, geos)
    const mergedMesh = new THREE.Mesh(mergedGeo, bucket.mat)
    mergedMesh.castShadow = bucket.castShadow
    mergedMesh.receiveShadow = bucket.receiveShadow
    mergedMesh.renderOrder = bucket.renderOrder
    container.add(mergedMesh)
  }

  for (const m of toRemove) container.remove(m)
  for (const g of uniqueOldGeos) g.dispose()
}
export function createBeltMachine(shared, slot, maxAnisotropy = 8) {
  const group = new THREE.Group()
  group.name = 'BeltInspectionMachine'

  const {
    ceramicWhiteMat,
    brushedAlumMat,
    titaniumTrimMat,
    driveRollerFaceMat,
    drivenRollerFaceMat,
    aeroBladeMat,
    leadScrewMat,
    beltSideMat: beltSideMatLocal,
    darkAnodizedMat,
    chromeSteelMat,
    lensAccentMat,
    sapphireLensMat,
    reflectiveMarkMat,
    cableMat,
    ledMat,
    tensionGaugeMat,
    statusGreenMat,
    encoderGlowMat,
    colGuideMat,
    colPulseBeadMat,
    camSideLightMat,
    cameraPlateMat,
    ringLightMat,
    barLightDiffMat,
    crownCoreMat,
    glassHoodMat,
  } = shared

  function createPrecisionRoller(radius, depth, isDrive, encoderGlowMat) {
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

    // 滚筒外缘深钛灰倒角环与极细阳极蓝精密环，保持轻盈轮廓同时提升机械层次。
    const darkBevelRing = new THREE.Mesh(
      new THREE.TorusGeometry(radius * 0.905, Math.max(0.0045, radius * 0.015), 10, 48),
      darkAnodizedMat,
    )
    darkBevelRing.position.z = halfDepth + 0.014
    group.add(darkBevelRing)

    const precisionAccentRing = new THREE.Mesh(
      new THREE.TorusGeometry(radius * 0.845, Math.max(0.0028, radius * 0.0085), 8, 48),
      lensAccentMat,
    )
    precisionAccentRing.position.z = halfDepth + 0.0135
    group.add(precisionAccentRing)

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

  // 底座调平脚垫、承重底盘、陶瓷白主梁、U 形光缝与正面 OLED 状态微屏。
  const footGeo = new THREE.CylinderGeometry(0.06, 0.076, 0.092, 20)
  const footCollarGeo = new THREE.CylinderGeometry(0.068, 0.068, 0.024, 20)
  const footPositions = [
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
    group.add(foot)
    const collar = new THREE.Mesh(footCollarGeo, chromeSteelMat)
    collar.position.set(fx, 0.095, fz)
    group.add(collar)
  }

  const plinth = new THREE.Mesh(createBeveledBox(2.68, 0.12, 0.82, 0.04, 0.014), darkAnodizedMat)
  plinth.position.set(0.11, 0.16, 0)
  plinth.castShadow = true
  plinth.receiveShadow = true
  group.add(plinth)

  const baseBeam = new THREE.Mesh(createBeveledBox(2.78, 0.22, 0.88, 0.05, 0.018), ceramicWhiteMat)
  baseBeam.position.set(0.11, 0.335, 0)
  baseBeam.castShadow = true
  baseBeam.receiveShadow = true
  group.add(baseBeam)

  const topDeck = new THREE.Mesh(createBeveledBox(2.68, 0.036, 0.78, 0.03, 0.008), brushedAlumMat)
  topDeck.position.set(0.11, 0.45, 0)
  topDeck.receiveShadow = true
  group.add(topDeck)

  // 两侧悬浮冰川青光缝、散热刻槽与四角微定位销，零厚重感提升精密细节。
  for (const sx of [-1.255, 1.475]) {
    const seamSide = new THREE.Mesh(new THREE.BoxGeometry(0.02, 0.015, 0.78), ledMat)
    seamSide.position.set(sx, 0.224, 0)
    group.add(seamSide)

    const sideSign = sx < 0 ? -1 : 1
    for (const ventOffset of [-0.14, -0.05, 0.04, 0.13]) {
      const ventSlot = new THREE.Mesh(new THREE.BoxGeometry(0.014, 0.014, 0.058), darkAnodizedMat)
      ventSlot.position.set(sx + sideSign * 0.022, 0.34, ventOffset)
      group.add(ventSlot)
    }
  }
  const deckPinGeo = new THREE.CylinderGeometry(0.016, 0.016, 0.014, 14)
  for (const [px, pz] of [
    [-1.16, -0.34],
    [1.38, -0.34],
    [-1.16, 0.34],
    [1.38, 0.34],
  ]) {
    const pin = new THREE.Mesh(deckPinGeo, chromeSteelMat)
    pin.position.set(px, 0.474, pz)
    group.add(pin)
  }

  // 微仰 12° 贯穿式黑晶仪表条（纵向借入深色底盘，高度拉至 ~0.42m 实景，直面主视角零畸变）
  const consoleTilt = -THREE.MathUtils.degToRad(12)
  const consoleCenterY = 0.286
  const consoleCenterZ = 0.45

  const consoleHousing = new THREE.Mesh(
    createBeveledBox(2.64, 0.305, 0.056, 0.028, 0.009),
    darkAnodizedMat,
  )
  consoleHousing.position.set(0.11, consoleCenterY, consoleCenterZ)
  consoleHousing.rotation.x = consoleTilt
  consoleHousing.castShadow = true
  consoleHousing.receiveShadow = true
  group.add(consoleHousing)

  // 内收银色外框法线偏移 (0.021 -> 前表面 0.0325)，确保黑晶屏面 (0.0370) 稳稳凸出 4.5mm 零遮挡零闪烁
  const consoleBezel = new THREE.Mesh(
    createBeveledBox(2.58, 0.284, 0.018, 0.022, 0.004),
    chromeSteelMat,
  )
  consoleBezel.position.set(
    0.11,
    consoleCenterY + 0.021 * Math.sin(-consoleTilt),
    consoleCenterZ + 0.021 * Math.cos(-consoleTilt),
  )
  consoleBezel.rotation.x = consoleTilt
  group.add(consoleBezel)

  const seamFront = new THREE.Mesh(new THREE.BoxGeometry(2.54, 0.014, 0.018), ledMat)
  seamFront.position.set(0.11, 0.126, 0.468)
  group.add(seamFront)

  const frontDisplay = createMachineDisplay(maxAnisotropy)
  // 纯自发光黑晶屏关闭光照漫反射与 ACES 曝光压缩，避免阳光过曝把小字抗锯齿边缘撑糊。
  const frontPlate = new THREE.Mesh(
    new THREE.PlaneGeometry(2.52, 0.268),
    new THREE.MeshBasicMaterial({
      map: frontDisplay.texture,
      toneMapped: false,
    }),
  )
  frontPlate.position.set(
    0.11,
    consoleCenterY + 0.037 * Math.sin(-consoleTilt),
    consoleCenterZ + 0.037 * Math.cos(-consoleTilt),
  )
  frontPlate.rotation.x = consoleTilt
  group.add(frontPlate)

  // 每次完成 OCR 扫读时沿黑晶屏面掠过的克制冰川青高光刃
  const screenSweepMat = new THREE.MeshBasicMaterial({
    color: 0x72eeff,
    transparent: true,
    opacity: 0.0,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  })
  const screenSweep = new THREE.Mesh(new THREE.PlaneGeometry(0.32, 0.266), screenSweepMat)
  screenSweep.position.set(
    0.11,
    consoleCenterY + 0.04 * Math.sin(-consoleTilt),
    consoleCenterZ + 0.04 * Math.cos(-consoleTilt),
  )
  screenSweep.rotation.x = consoleTilt
  screenSweep.visible = false
  screenSweep.renderOrder = 3
  group.add(screenSweep)
  let screenSweepT = 1.0

  // 左侧固定支座与低风阻切面小从动滚筒。
  const leftBaseMount = new THREE.Mesh(
    createBeveledBox(0.34, 0.12, 0.56, 0.024, 0.008),
    titaniumTrimMat,
  )
  leftBaseMount.position.set(LEFT_ROLLER_X, 0.52, 0)
  leftBaseMount.castShadow = true
  group.add(leftBaseMount)

  const leftTower = new THREE.Mesh(createBeveledBox(0.24, 0.56, 0.15, 0.025, 0.01), ceramicWhiteMat)
  leftTower.position.set(LEFT_ROLLER_X, 0.82, -0.26)
  leftTower.castShadow = true
  group.add(leftTower)

  const leftRib = new THREE.Mesh(createBeveledBox(0.07, 0.44, 0.165, 0.012, 0.004), titaniumTrimMat)
  leftRib.position.set(LEFT_ROLLER_X, 0.8, -0.26)
  group.add(leftRib)

  const leftBearingCap = new THREE.Mesh(
    new THREE.CylinderGeometry(0.088, 0.098, 0.13, 20).rotateX(Math.PI * 0.5),
    darkAnodizedMat,
  )
  leftBearingCap.position.set(LEFT_ROLLER_X, ROLLER_CENTER_Y, -0.24)
  group.add(leftBearingCap)

  const smallRoller = createPrecisionRoller(SMALL_ROLLER_RADIUS, 0.39, false, null)
  smallRoller.name = 'IdlerRoller'
  smallRoller.position.set(LEFT_ROLLER_X, ROLLER_CENTER_Y, 0)
  group.add(smallRoller)

  // 右侧张紧滑台：双直线导轨、螺纹丝杆、位移光尺、滑动大轮与伺服电机。
  const railGeo = new THREE.CylinderGeometry(0.022, 0.022, 1.56, 16)
  railGeo.rotateZ(Math.PI * 0.5)
  for (const rz of [-0.19, 0.19]) {
    const rail = new THREE.Mesh(railGeo, chromeSteelMat)
    rail.position.set(0.62, 0.505, rz)
    rail.castShadow = true
    group.add(rail)
  }

  const screwGeo = new THREE.CylinderGeometry(0.025, 0.025, 1.62, 18)
  screwGeo.rotateZ(Math.PI * 0.5)
  const leadScrew = new THREE.Mesh(screwGeo, leadScrewMat)
  leadScrew.position.set(0.62, 0.505, 0)
  group.add(leadScrew)

  const gaugeSlot = new THREE.Mesh(new THREE.BoxGeometry(1.44, 0.012, 0.028), darkAnodizedMat)
  gaugeSlot.position.set(0.62, 0.47, 0.29)
  group.add(gaugeSlot)

  // tensionGaugeMat 复用共享实例
  const tensionGaugeBar = new THREE.Mesh(new THREE.BoxGeometry(1.0, 0.01, 0.014), tensionGaugeMat)
  tensionGaugeBar.position.set(0.45, 0.478, 0.29)
  group.add(tensionGaugeBar)

  const endBlockGeo = createBeveledBox(0.09, 0.13, 0.52, 0.02, 0.008)
  for (const bx of [-0.16, 1.38]) {
    const block = new THREE.Mesh(endBlockGeo, darkAnodizedMat)
    block.position.set(bx, 0.51, 0)
    block.castShadow = true
    group.add(block)
  }
  const limitLed = new THREE.Mesh(new THREE.SphereGeometry(0.014, 10, 10), statusGreenMat)
  limitLed.position.set(1.38, 0.585, 0.22)
  group.add(limitLed)

  const tensionMotor = new THREE.Mesh(
    createBeveledBox(0.15, 0.13, 0.17, 0.02, 0.008),
    titaniumTrimMat,
  )
  tensionMotor.position.set(1.49, 0.51, 0)
  tensionMotor.castShadow = true
  group.add(tensionMotor)

  const rightSlideGroup = new THREE.Group()
  rightSlideGroup.name = 'TensionCarriage'
  rightSlideGroup.position.set(RIGHT_ROLLER_EXTENDED_X, 0, 0)
  group.add(rightSlideGroup)

  const rightCarriage = new THREE.Mesh(
    createBeveledBox(0.38, 0.13, 0.54, 0.024, 0.008),
    titaniumTrimMat,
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

  const rightTower = new THREE.Mesh(createBeveledBox(0.34, 0.62, 0.18, 0.03, 0.012), brushedAlumMat)
  rightTower.position.set(0, 0.8, -0.29)
  rightTower.castShadow = true
  rightSlideGroup.add(rightTower)

  const rightRib = new THREE.Mesh(createBeveledBox(0.09, 0.5, 0.195, 0.014, 0.005), titaniumTrimMat)
  rightRib.position.set(0, 0.8, -0.29)
  rightSlideGroup.add(rightRib)

  const motorBody = new THREE.Mesh(
    new THREE.CylinderGeometry(0.19, 0.19, 0.32, 24).rotateX(Math.PI * 0.5),
    darkAnodizedMat,
  )
  motorBody.position.set(0, ROLLER_CENTER_Y, -0.54)
  motorBody.castShadow = true
  rightSlideGroup.add(motorBody)

  // 珍珠白流线型伺服护罩（包裹外露散热片，消除重工业机械感）
  const motorShroud = new THREE.Mesh(
    createBeveledBox(0.46, 0.46, 0.36, 0.16, 0.024),
    ceramicWhiteMat,
  )
  motorShroud.position.set(0, ROLLER_CENTER_Y, -0.53)
  motorShroud.castShadow = true
  rightSlideGroup.add(motorShroud)

  const motorRingAccent = new THREE.Mesh(new THREE.TorusGeometry(0.15, 0.008, 10, 28), ledMat)
  motorRingAccent.position.set(0, ROLLER_CENTER_Y, -0.712)
  rightSlideGroup.add(motorRingAccent)

  // encoderGlowMat 复用共享实例
  const largeRoller = createPrecisionRoller(LARGE_ROLLER_RADIUS, 0.4, true, encoderGlowMat)
  largeRoller.name = 'DriveRoller'
  largeRoller.position.set(0, ROLLER_CENTER_Y, 0)
  rightSlideGroup.add(largeRoller)

  // 喷码随环形皮带移动。
  const beltPrint = createBeltTexture(maxAnisotropy)
  const beltTexture = beltPrint.texture
  const beltOuterMat = new THREE.MeshStandardMaterial({
    map: beltTexture,
    roughness: 0.74,
    metalness: 0.1,
  })
  // beltSideMatLocal 复用共享实例
  const ringBelt = createDynamicRingBelt(beltOuterMat, beltSideMatLocal)
  group.add(ringBelt.group)

  // 装配光学相机、固定支架、镜头与补光条。
  const camColumn = new THREE.Mesh(createBeveledBox(0.14, 1.94, 0.14, 0.025, 0.01), brushedAlumMat)
  camColumn.position.set(CAMERA_COLUMN_X, 1.4, -0.42)
  camColumn.castShadow = true
  group.add(camColumn)

  const colAccent = new THREE.Mesh(
    createBeveledBox(0.044, 1.78, 0.044, 0.01, 0.005),
    titaniumTrimMat,
  )
  colAccent.position.set(CAMERA_COLUMN_X, 1.4, -0.48)
  group.add(colAccent)

  const colChannel = new THREE.Mesh(new THREE.BoxGeometry(0.026, 1.64, 0.014), darkAnodizedMat)
  colChannel.position.set(CAMERA_COLUMN_X, 1.38, -0.348)
  group.add(colChannel)

  // colGuideMat 复用共享实例
  const colGuideLine = new THREE.Mesh(new THREE.BoxGeometry(0.009, 1.58, 0.018), colGuideMat)
  colGuideLine.position.set(CAMERA_COLUMN_X, 1.38, -0.344)
  group.add(colGuideLine)

  // colPulseBeadMat 复用共享实例
  const colPulseBead = new THREE.Mesh(new THREE.BoxGeometry(0.014, 0.14, 0.022), colPulseBeadMat)
  colPulseBead.name = '立柱光点'
  colPulseBead.position.set(CAMERA_COLUMN_X, 0.8, -0.34)
  group.add(colPulseBead)

  const camArm = new THREE.Mesh(createBeveledBox(0.14, 0.11, 0.58, 0.024, 0.01), ceramicWhiteMat)
  camArm.position.set(CAMERA_COLUMN_X, 2.32, -0.18)
  camArm.castShadow = true
  group.add(camArm)

  const camMount = new THREE.Mesh(
    createBeveledBox(0.22, 0.056, 0.24, 0.016, 0.006),
    darkAnodizedMat,
  )
  camMount.position.set(CAMERA_COLUMN_X, 2.24, 0)
  group.add(camMount)

  const camBody = new THREE.Mesh(createBeveledBox(0.34, 0.23, 0.24, 0.045, 0.014), ceramicWhiteMat)
  camBody.name = 'InspectionCamera'
  camBody.position.set(CAMERA_COLUMN_X, 2.1, 0)
  camBody.castShadow = true
  group.add(camBody)

  for (const cy of [2.21, 1.99]) {
    const armorPlate = new THREE.Mesh(
      createBeveledBox(0.34, 0.024, 0.236, 0.016, 0.004),
      brushedAlumMat,
    )
    armorPlate.position.set(CAMERA_COLUMN_X, cy, 0)
    group.add(armorPlate)
  }

  for (let finOffset = -1.5; finOffset <= 1.5; finOffset += 1) {
    const heatFin = new THREE.Mesh(new THREE.BoxGeometry(0.016, 0.022, 0.17), darkAnodizedMat)
    heatFin.position.set(CAMERA_COLUMN_X + finOffset * 0.058, 2.23, 0)
    group.add(heatFin)
  }

  // camSideLightMat 复用共享实例
  for (const side of [-1, 1]) {
    const sideBlade = new THREE.Mesh(new THREE.BoxGeometry(0.012, 0.135, 0.022), camSideLightMat)
    sideBlade.position.set(CAMERA_COLUMN_X + side * 0.166, 2.1, 0.04)
    group.add(sideBlade)
  }

  const camPlate = new THREE.Mesh(new THREE.PlaneGeometry(0.24, 0.072), cameraPlateMat)
  camPlate.position.set(CAMERA_COLUMN_X, 2.125, 0.114)
  group.add(camPlate)

  const camLed = new THREE.Mesh(new THREE.SphereGeometry(0.014, 10, 10), statusGreenMat)
  camLed.position.set(CAMERA_COLUMN_X + 0.118, 2.175, 0.113)
  group.add(camLed)

  const lensBarrel = new THREE.Mesh(
    new THREE.CylinderGeometry(0.07, 0.076, 0.138, 28),
    darkAnodizedMat,
  )
  lensBarrel.position.set(CAMERA_COLUMN_X, 1.92, 0)
  group.add(lensBarrel)

  for (const ky of [1.958, 1.918]) {
    const knurlRing = new THREE.Mesh(
      new THREE.CylinderGeometry(0.079, 0.079, 0.018, 28),
      titaniumTrimMat,
    )
    knurlRing.position.set(CAMERA_COLUMN_X, ky, 0)
    group.add(knurlRing)
  }

  const lensBlueRing = new THREE.Mesh(new THREE.TorusGeometry(0.076, 0.006, 10, 32), lensAccentMat)
  lensBlueRing.rotation.x = Math.PI * 0.5
  lensBlueRing.position.set(CAMERA_COLUMN_X, 1.884, 0)
  group.add(lensBlueRing)

  const lensGlass = new THREE.Mesh(
    new THREE.CylinderGeometry(0.06, 0.06, 0.018, 28),
    sapphireLensMat,
  )
  lensGlass.position.set(CAMERA_COLUMN_X, 1.848, 0)
  group.add(lensGlass)

  // ringLightMat 复用共享实例
  const ringLight = new THREE.Mesh(new THREE.TorusGeometry(0.075, 0.009, 10, 32), ringLightMat)
  ringLight.rotation.x = Math.PI * 0.5
  ringLight.position.set(CAMERA_COLUMN_X, 1.856, 0)
  group.add(ringLight)

  const camCableCurve = new THREE.CatmullRomCurve3([
    new THREE.Vector3(CAMERA_COLUMN_X + 0.08, 2.22, -0.04),
    new THREE.Vector3(CAMERA_COLUMN_X + 0.12, 2.4, -0.22),
    new THREE.Vector3(CAMERA_COLUMN_X + 0.1, 2.18, -0.45),
    new THREE.Vector3(CAMERA_COLUMN_X + 0.09, 0.62, -0.46),
  ])
  group.add(new THREE.Mesh(new THREE.TubeGeometry(camCableCurve, 20, 0.012, 8, false), cableMat))

  const barLightBracket = new THREE.Mesh(
    createBeveledBox(0.03, 0.24, 0.15, 0.008, 0.003),
    brushedAlumMat,
  )
  barLightBracket.position.set(CAMERA_COLUMN_X + 0.24, 1.91, 0.085)
  group.add(barLightBracket)

  const barLightHousing = new THREE.Mesh(
    createBeveledBox(0.56, 0.052, 0.068, 0.012, 0.005),
    darkAnodizedMat,
  )
  barLightHousing.position.set(CAMERA_COLUMN_X, 1.77, 0.155)
  barLightHousing.rotation.x = 0.44
  group.add(barLightHousing)

  // barLightDiffMat 复用共享实例
  const barLightDiff = new THREE.Mesh(new THREE.PlaneGeometry(0.5, 0.028), barLightDiffMat)
  barLightDiff.position.set(CAMERA_COLUMN_X, 1.744, 0.142)
  barLightDiff.rotation.x = Math.PI * 0.5 + 0.44
  group.add(barLightDiff)

  const crownPort = new THREE.Mesh(
    new THREE.CylinderGeometry(0.032, 0.044, 0.022, 18),
    darkAnodizedMat,
  )
  crownPort.position.set(CAMERA_COLUMN_X, 2.386, 0)
  group.add(crownPort)

  // crownCoreMat 复用共享实例
  const crownCore = new THREE.Mesh(
    new THREE.CylinderGeometry(0.017, 0.017, 0.008, 16),
    crownCoreMat,
  )
  crownCore.position.set(CAMERA_COLUMN_X, 2.399, 0)
  group.add(crownCore)

  // 未来洁净感点缀 1：无框流线弧面透明亚克力洁净罩（彻底去除生硬 CAD 线框感，仅靠高光勾勒轮廓）
  // glassHoodMat 复用共享实例
  const archShape = new THREE.Shape()
  const hw = 0.56,
    hh = 0.34,
    r = 0.14
  archShape.moveTo(-hw, 0)
  archShape.lineTo(-hw, hh - r)
  archShape.quadraticCurveTo(-hw, hh, -hw + r, hh)
  archShape.lineTo(hw - r, hh)
  archShape.quadraticCurveTo(hw, hh, hw, hh - r)
  archShape.lineTo(hw, 0)
  archShape.lineTo(hw - 0.016, 0)
  archShape.lineTo(hw - 0.016, hh - r)
  archShape.quadraticCurveTo(hw - 0.016, hh - 0.016, hw - r, hh - 0.016)
  archShape.lineTo(-hw + r, hh - 0.016)
  archShape.quadraticCurveTo(-hw + 0.016, hh - 0.016, -hw + 0.016, hh - r)
  archShape.lineTo(-hw + 0.016, 0)
  archShape.closePath()

  const curvedHoodGeo = new THREE.ExtrudeGeometry(archShape, {
    depth: 0.52,
    bevelEnabled: false,
    curveSegments: 16,
  })
  curvedHoodGeo.translate(0, 0, -0.26)
  const glassHood = new THREE.Mesh(curvedHoodGeo, glassHoodMat)
  glassHood.position.set(CAMERA_COLUMN_X, 1.38, 0.01)
  glassHood.renderOrder = 2
  group.add(glassHood)

  // 透明弧面罩前后边缘的极细冰川青折射勾边，保持通透感同时在亮厂房里勾出清晰拱线。
  const archCurve = new THREE.CurvePath()
  archCurve.add(
    new THREE.LineCurve3(new THREE.Vector3(-hw, 0, 0), new THREE.Vector3(-hw, hh - r, 0)),
  )
  archCurve.add(
    new THREE.QuadraticBezierCurve3(
      new THREE.Vector3(-hw, hh - r, 0),
      new THREE.Vector3(-hw, hh, 0),
      new THREE.Vector3(-hw + r, hh, 0),
    ),
  )
  archCurve.add(
    new THREE.LineCurve3(new THREE.Vector3(-hw + r, hh, 0), new THREE.Vector3(hw - r, hh, 0)),
  )
  archCurve.add(
    new THREE.QuadraticBezierCurve3(
      new THREE.Vector3(hw - r, hh, 0),
      new THREE.Vector3(hw, hh, 0),
      new THREE.Vector3(hw, hh - r, 0),
    ),
  )
  archCurve.add(new THREE.LineCurve3(new THREE.Vector3(hw, hh - r, 0), new THREE.Vector3(hw, 0, 0)))
  const archPoints = archCurve.getPoints(36)
  const rimCoords = []
  for (const rz of [-0.262, 0.262]) {
    for (let i = 0; i < archPoints.length - 1; i++) {
      const a = archPoints[i]
      const b = archPoints[i + 1]
      rimCoords.push(a.x, a.y, rz, b.x, b.y, rz)
    }
  }
  const hoodRimGeo = new THREE.BufferGeometry()
  hoodRimGeo.setAttribute('position', new THREE.Float32BufferAttribute(rimCoords, 3))
  const hoodRimMat = new THREE.LineBasicMaterial({
    color: 0x52d6ff,
    transparent: true,
    opacity: 0.46,
    depthWrite: false,
  })
  const hoodRim = new THREE.LineSegments(hoodRimGeo, hoodRimMat)
  hoodRim.name = '透明罩光边'
  hoodRim.position.set(CAMERA_COLUMN_X, 1.38, 0.01)
  hoodRim.renderOrder = 3
  group.add(hoodRim)

  // 罩体顶部极细拉丝银压条 + 冰川青微光高光丝，精致且克制
  const hoodTopTrim = new THREE.Mesh(new THREE.BoxGeometry(0.84, 0.012, 0.022), chromeSteelMat)
  hoodTopTrim.position.set(CAMERA_COLUMN_X, 1.724, 0.255)
  group.add(hoodTopTrim)

  const hoodGlowHairline = new THREE.Mesh(new THREE.BoxGeometry(0.76, 0.007, 0.01), ledMat)
  hoodGlowHairline.position.set(CAMERA_COLUMN_X, 1.724, 0.268)
  group.add(hoodGlowHairline)

  // 未来洁净感点缀 2：视觉相机正下方的冰川青 OCR 柔和扫描光幕、带面激光细线与短促冷白频闪
  const scanFanGeo = new THREE.CylinderGeometry(0.045, 0.26, 0.48, 4, 1, true)
  scanFanGeo.rotateY(Math.PI / 4)
  const scanFanMat = new THREE.MeshBasicMaterial({
    color: 0x4ae8ff,
    transparent: true,
    opacity: 0.18,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
    side: THREE.DoubleSide,
  })
  const scanFan = new THREE.Mesh(scanFanGeo, scanFanMat)
  scanFan.name = '扫描光幕'
  scanFan.position.set(CAMERA_COLUMN_X, 1.6, 0)
  scanFan.renderOrder = 3
  group.add(scanFan)

  const scanLineMat = new THREE.MeshBasicMaterial({
    color: 0x7ef2ff,
    transparent: true,
    opacity: 0.85,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  })
  const scanLine = new THREE.Mesh(new THREE.PlaneGeometry(0.018, BELT_WIDTH + 0.05), scanLineMat)
  scanLine.name = '带面激光线'
  scanLine.rotation.x = -Math.PI / 2
  scanLine.position.set(CAMERA_COLUMN_X, 1.385, 0)
  scanLine.renderOrder = 3
  group.add(scanLine)

  const strobeFlashMat = new THREE.MeshBasicMaterial({
    color: 0xdff8ff,
    transparent: true,
    opacity: 0.0,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  })
  const strobeFlash = new THREE.Mesh(
    new THREE.PlaneGeometry(0.44, BELT_WIDTH + 0.04),
    strobeFlashMat,
  )
  strobeFlash.name = '频闪光斑'
  strobeFlash.rotation.x = -Math.PI / 2
  strobeFlash.position.set(CAMERA_COLUMN_X, 1.388, 0)
  strobeFlash.visible = false
  strobeFlash.renderOrder = 3
  group.add(strobeFlash)

  // 同步滑台、皮带曲面与机座上的张紧指示。
  let configured
  let extension = 0
  let scanClock = 0
  function applyTension(amount) {
    const rightX = THREE.MathUtils.lerp(RIGHT_ROLLER_RETRACTED_X, RIGHT_ROLLER_EXTENDED_X, amount)
    rightSlideGroup.position.x = rightX
    leadScrew.rotation.x = (amount - 1) * 12
    ringBelt.update(rightX, amount)
    const gaugeStart = -0.1
    const gaugeLength = rightX - gaugeStart
    tensionGaugeBar.scale.x = gaugeLength
    tensionGaugeBar.position.x = gaugeStart + gaugeLength * 0.5
  }
  applyTension(extension)
  function update(deltaSeconds, extended, running) {
    if (!configured) return false
    let shadowDirty = false
    const target = extended ? 1 : 0
    if (extension !== target) {
      const next = target + (extension - target) * Math.exp(-7 * deltaSeconds)
      extension = Math.abs(next - target) < 0.0001 ? target : next
      applyTension(extension)
      shadowDirty = true
    }
    scanClock += deltaSeconds * 3.4
    const scanAlpha = running ? 0.14 + 0.07 * Math.sin(scanClock) : 0.0
    const fadeStep = Math.min(1, deltaSeconds * 9)
    scanFanMat.opacity += (scanAlpha - scanFanMat.opacity) * fadeStep
    scanLineMat.opacity += ((running ? 0.86 : 0.0) - scanLineMat.opacity) * fadeStep

    // 透明度归零后关闭扫光网格绘制，避免待机态产生不可见的透明片元过绘。
    if (!running && scanFanMat.opacity < 0.005) scanFanMat.opacity = 0
    if (!running && scanLineMat.opacity < 0.005) scanLineMat.opacity = 0
    scanFan.visible = scanFanMat.opacity > 0
    scanLine.visible = scanLineMat.opacity > 0

    // 底座黑晶屏 OCR 刷新扫光刃动画
    if (screenSweepT < 1.0) {
      screenSweepT = Math.min(1.0, screenSweepT + deltaSeconds * 1.9)
      const ease = 1 - Math.pow(1 - screenSweepT, 2)
      screenSweep.visible = true
      screenSweep.position.x = 0.11 - 1.12 + ease * 2.24
      screenSweepMat.opacity = Math.sin(screenSweepT * Math.PI) * 0.42
      if (screenSweepT >= 1.0) {
        screenSweep.visible = false
        screenSweepMat.opacity = 0
      }
    }

    if (!running) {
      strobeFlash.visible = false
      strobeFlashMat.opacity = 0
      return shadowDirty
    }

    // 呼应海康 Line1 频闪：扫描周期内给出短促干净的冷白补光微闪。
    const strobePhase = (scanClock * 0.36) % 1
    const strobePower = strobePhase < 0.16 ? Math.sin((strobePhase / 0.16) * Math.PI) : 0
    strobeFlashMat.opacity = strobePower * 0.34
    strobeFlash.visible = strobePower > 0.01

    scanLine.position.x = CAMERA_COLUMN_X + Math.sin(scanClock * 0.85) * 0.14
    colPulseBead.position.y = 0.72 + ((scanClock * 0.22) % 1) * 1.32

    const travel = 1.18 * deltaSeconds
    smallRoller.rotation.z -= travel / SMALL_ROLLER_RADIUS
    largeRoller.rotation.z -= travel / LARGE_ROLLER_RADIUS
    beltTexture.offset.x = (beltTexture.offset.x - travel / BELT_REPEAT_WORLD_LEN) % 1
    return shadowDirty
  }

  // 机台内部滚筒与滑台按材质合批（零画质损失，单机滚筒与滑台 Draw Call 减半）
  batchStaticMeshesByMaterial(smallRoller, null, BufferGeometryUtils.mergeGeometries)
  batchStaticMeshesByMaterial(largeRoller, null, BufferGeometryUtils.mergeGeometries)
  batchStaticMeshesByMaterial(
    rightSlideGroup,
    new Set([largeRoller]),
    BufferGeometryUtils.mergeGeometries,
  )

  const dynamicObjects = new Set([
    smallRoller,
    rightSlideGroup,
    ringBelt.group,
    leadScrew,
    tensionGaugeBar,
    colPulseBead,
    scanFan,
    scanLine,
    strobeFlash,
    frontPlate,
    screenSweep,
  ])

  // 合批后记录本工位的灯具网格，切换时保留镜头镀层、反光标记和机身原材质。
  batchStaticMeshesByMaterial(group, dynamicObjects, BufferGeometryUtils.mergeGeometries)
  const lampMaterials = new Set([
    ledMat,
    tensionGaugeMat,
    statusGreenMat,
    encoderGlowMat,
    colGuideMat,
    camSideLightMat,
    ringLightMat,
    barLightDiffMat,
    crownCoreMat,
    strobeFlashMat,
  ])
  const lamps = new Map()
  group.traverse((part) => {
    if (lampMaterials.has(part.material)) lamps.set(part, part.material)
  })

  let printKey
  function sync(slot, stage, selected) {
    let shadowDirty = false
    if (configured !== slot.configured) {
      configured = slot.configured
      for (const [mesh, litMaterial] of lamps) {
        mesh.material = configured ? litMaterial : darkAnodizedMat
      }
      scanFan.visible = scanLine.visible = colPulseBead.visible = hoodRim.visible = configured
      frontPlate.material.color.setHex(configured ? 0xffffff : 0x7a8a9c)
      screenSweep.visible = false
      screenSweepT = 1
      if (!configured) {
        if (extension !== 0) shadowDirty = true
        extension = 0
        applyTension(extension)
        scanFanMat.opacity = scanLineMat.opacity = strobeFlashMat.opacity = 0
        strobeFlash.visible = false
      }
    }
    const lines = configured ? slot.displayLines : undefined
    const key = lines?.join(' ')
    if (key !== printKey) {
      beltPrint.draw(lines)
      printKey = key
    }
    frontDisplay.draw(slot, stage, selected)
    return shadowDirty
  }
  group.name = '工位 ' + slot.slotCode
  rightSlideGroup.name = '张紧滑台'
  smallRoller.name = '小滚筒'
  frontPlate.name = '黑晶屏'
  screenSweep.name = '屏幕扫光'
  return {
    group,
    sync,
    update,
    sweep() {
      screenSweepT = 0
    },
  }
}
