import { mergeParts, pushBoxEdges } from './geometry.js'

export function createBlueSpotTexture(THREE) {
  const size = 128
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = size
  const ctx = canvas.getContext('2d')
  const g = ctx.createRadialGradient(size / 2, size / 2, 4, size / 2, size / 2, size / 2)
  g.addColorStop(0.0, 'rgba(130, 232, 255, 0.96)')
  g.addColorStop(0.28, 'rgba(28, 178, 255, 0.72)')
  g.addColorStop(0.62, 'rgba(18, 130, 238, 0.24)')
  g.addColorStop(1.0, 'rgba(18, 130, 238, 0.0)')
  ctx.fillStyle = g
  ctx.fillRect(0, 0, size, size)
  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  return tex
}

export function createAgvShadowTexture(THREE) {
  const size = 128
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = size
  const ctx = canvas.getContext('2d')
  const g = ctx.createRadialGradient(size / 2, size / 2, 10, size / 2, size / 2, size / 2)
  g.addColorStop(0.0, 'rgba(24, 46, 74, 0.34)')
  g.addColorStop(0.65, 'rgba(24, 46, 74, 0.14)')
  g.addColorStop(1.0, 'rgba(24, 46, 74, 0.0)')
  ctx.fillStyle = g
  ctx.fillRect(0, 0, size, size)
  return new THREE.CanvasTexture(canvas)
}
/**
 * 程序化构建现代激光 SLAM 无人驾驶紧凑型 AGV 叉车（无驾驶室、无司机）
 */
export function buildAgvForkliftModel(
  THREE,
  mergeFn,
  materials,
  outlineMat,
  blueSpotMat,
  shadowMat,
) {
  const root = new THREE.Group()
  root.name = 'UnmannedSlamAgvForklift'

  const shadowGeo = new THREE.PlaneGeometry(1.72, 2.35)
  shadowGeo.rotateX(-Math.PI / 2)
  const shadowMesh = new THREE.Mesh(shadowGeo, shadowMat)
  shadowMesh.position.set(0, 0.013, -0.18)
  root.add(shadowMesh)

  const spotGeo = new THREE.PlaneGeometry(0.95, 0.95)
  spotGeo.rotateX(-Math.PI / 2)
  const blueSpotMesh = new THREE.Mesh(spotGeo, blueSpotMat)
  blueSpotMesh.position.set(0, 0.016, 2.05)
  blueSpotMesh.renderOrder = 2
  root.add(blueSpotMesh)

  const whiteParts = []
  const outlineCoords = []

  const mainHood = new THREE.BoxGeometry(0.98, 0.62, 1.04)
  mainHood.translate(0, 0.62, -0.58)
  whiteParts.push(mainHood)
  pushBoxEdges(outlineCoords, 0, 0.62, -0.58, 0.98, 0.62, 1.04, 0.004)

  const upperDeck = new THREE.BoxGeometry(0.88, 0.16, 0.9)
  upperDeck.translate(0, 1.01, -0.59)
  whiteParts.push(upperDeck)
  pushBoxEdges(outlineCoords, 0, 1.01, -0.59, 0.88, 0.16, 0.9, 0.004)

  const rearCowling = new THREE.CylinderGeometry(
    0.49,
    0.49,
    0.6,
    16,
    1,
    false,
    Math.PI * 0.5,
    Math.PI,
  )
  rearCowling.translate(0, 0.61, -0.73)
  whiteParts.push(rearCowling)

  const frontCheekL = new THREE.BoxGeometry(0.24, 0.48, 0.24)
  frontCheekL.translate(-0.37, 0.54, -0.02)
  whiteParts.push(frontCheekL)
  const frontCheekR = new THREE.BoxGeometry(0.24, 0.48, 0.24)
  frontCheekR.translate(0.37, 0.54, -0.02)
  whiteParts.push(frontCheekR)

  const lidarCap = new THREE.CylinderGeometry(0.115, 0.125, 0.04, 18)
  lidarCap.translate(0, 1.48, -0.58)
  whiteParts.push(lidarCap)

  const whiteGeo = mergeParts(THREE, mergeFn, whiteParts)
  const whiteMesh = new THREE.Mesh(whiteGeo, materials.bodyWhite)
  whiteMesh.castShadow = true
  whiteMesh.receiveShadow = true
  root.add(whiteMesh)

  const slateParts = []
  const baseSkirt = new THREE.BoxGeometry(1.02, 0.22, 1.24)
  baseSkirt.translate(0, 0.21, -0.54)
  slateParts.push(baseSkirt)
  pushBoxEdges(outlineCoords, 0, 0.21, -0.54, 1.02, 0.22, 1.24, 0.004)

  const rearSensorBox = new THREE.BoxGeometry(0.44, 0.13, 0.08)
  rearSensorBox.translate(0, 0.22, -1.17)
  slateParts.push(rearSensorBox)

  const frontSensorL = new THREE.BoxGeometry(0.18, 0.11, 0.06)
  frontSensorL.translate(-0.4, 0.2, 0.08)
  slateParts.push(frontSensorL)
  const frontSensorR = new THREE.BoxGeometry(0.18, 0.11, 0.06)
  frontSensorR.translate(0.4, 0.2, 0.08)
  slateParts.push(frontSensorR)

  // 顶部撞色深冷灰机盖，避免白色 AGV 在白货架前隐身
  const topCanopy = new THREE.BoxGeometry(0.76, 0.036, 0.78)
  topCanopy.translate(0, 1.1, -0.59)
  slateParts.push(topCanopy)

  const lidarPedestal = new THREE.CylinderGeometry(0.095, 0.135, 0.19, 16)
  lidarPedestal.translate(0, 1.18, -0.58)
  slateParts.push(lidarPedestal)

  const outerMastH = 2.02
  for (const sx of [-0.3, 0.3]) {
    const rail = new THREE.BoxGeometry(0.078, outerMastH, 0.105)
    rail.translate(sx, 0.16 + outerMastH / 2, 0.12)
    slateParts.push(rail)
    pushBoxEdges(outlineCoords, sx, 0.16 + outerMastH / 2, 0.12, 0.078, outerMastH, 0.105, 0.003)

    const tiltCyl = new THREE.CylinderGeometry(0.026, 0.026, 0.34, 8)
    tiltCyl.rotateX(Math.PI / 2)
    tiltCyl.translate(sx, 0.44, -0.04)
    slateParts.push(tiltCyl)
  }
  for (const cy of [0.24, 1.18, 2.12]) {
    const cross = new THREE.BoxGeometry(0.66, 0.075, 0.075)
    cross.translate(0, cy, 0.12)
    slateParts.push(cross)
  }
  for (const sy of [0.46, 0.54, 0.62]) {
    const vent = new THREE.BoxGeometry(1.0, 0.024, 0.36)
    vent.translate(0, sy, -0.76)
    slateParts.push(vent)
  }

  const slateGeo = mergeParts(THREE, mergeFn, slateParts)
  const slateMesh = new THREE.Mesh(slateGeo, materials.chassisSlate)
  slateMesh.castShadow = true
  slateMesh.receiveShadow = true
  root.add(slateMesh)

  const orangeParts = []
  for (const sx of [-1, 1]) {
    const sideStripe = new THREE.BoxGeometry(0.022, 0.1, 0.88)
    sideStripe.translate(sx * 0.495, 0.86, -0.56)
    orangeParts.push(sideStripe)

    const fenderAccent = new THREE.BoxGeometry(0.026, 0.08, 0.24)
    fenderAccent.translate(sx * 0.515, 0.23, 0.0)
    orangeParts.push(fenderAccent)
  }
  const rearBumper = new THREE.BoxGeometry(0.76, 0.09, 0.06)
  rearBumper.translate(0, 0.34, -1.17)
  orangeParts.push(rearBumper)

  const mastTopStripe = new THREE.BoxGeometry(0.67, 0.055, 0.115)
  mastTopStripe.translate(0, 2.02, 0.12)
  orangeParts.push(mastTopStripe)

  const orangeGeo = mergeParts(THREE, mergeFn, orangeParts)
  const orangeMesh = new THREE.Mesh(orangeGeo, materials.trimOrange)
  orangeMesh.castShadow = true
  root.add(orangeMesh)

  const ledParts = []
  for (const sx of [-1, 1]) {
    const sideLed = new THREE.BoxGeometry(0.028, 0.055, 0.96)
    sideLed.translate(sx * 0.498, 0.72, -0.56)
    ledParts.push(sideLed)
  }
  const rearLed = new THREE.BoxGeometry(0.78, 0.055, 0.032)
  rearLed.translate(0, 0.72, -1.16)
  ledParts.push(rearLed)

  const collarLed = new THREE.CylinderGeometry(0.115, 0.115, 0.032, 18)
  collarLed.translate(0, 1.29, -0.58)
  ledParts.push(collarLed)

  const scanRear = new THREE.BoxGeometry(0.36, 0.04, 0.02)
  scanRear.translate(0, 0.22, -1.21)
  ledParts.push(scanRear)

  const ledGeo = mergeParts(THREE, mergeFn, ledParts)
  const statusLedMat = new THREE.MeshBasicMaterial({ color: '#1cd8f5' })
  const ledMesh = new THREE.Mesh(ledGeo, statusLedMat)
  root.add(ledMesh)

  const visorGeo = new THREE.CylinderGeometry(0.105, 0.105, 0.15, 18)
  const visorMesh = new THREE.Mesh(visorGeo, materials.lidarGlass)
  visorMesh.position.set(0, 1.385, -0.58)
  root.add(visorMesh)

  const lidarRotor = new THREE.Group()
  lidarRotor.position.set(0, 1.385, -0.58)
  const rotorBodyGeo = new THREE.BoxGeometry(0.085, 0.1, 0.11)
  const rotorBody = new THREE.Mesh(rotorBodyGeo, materials.trimOrange)
  const lensGeo = new THREE.CylinderGeometry(0.032, 0.032, 0.03, 12)
  lensGeo.rotateX(Math.PI / 2)
  const lensMesh = new THREE.Mesh(lensGeo, statusLedMat)
  lensMesh.position.set(0, 0, 0.058)
  lidarRotor.add(rotorBody, lensMesh)
  root.add(lidarRotor)

  const bodyOutlineGeo = new THREE.BufferGeometry()
  bodyOutlineGeo.setAttribute('position', new THREE.Float32BufferAttribute(outlineCoords, 3))
  root.add(new THREE.LineSegments(bodyOutlineGeo, outlineMat))

  const innerMastGroup = new THREE.Group()
  const innerParts = []
  const innerMastH = 1.92
  for (const sx of [-0.225, 0.225]) {
    const iRail = new THREE.BoxGeometry(0.058, innerMastH, 0.078)
    iRail.translate(sx, 0.2 + innerMastH / 2, 0.13)
    innerParts.push(iRail)
  }
  const innerTop = new THREE.BoxGeometry(0.51, 0.065, 0.075)
  innerTop.translate(0, 0.2 + innerMastH - 0.03, 0.13)
  innerParts.push(innerTop)

  const liftPiston = new THREE.CylinderGeometry(0.034, 0.038, innerMastH - 0.12, 12)
  liftPiston.translate(0, 0.22 + (innerMastH - 0.12) / 2, 0.13)
  innerParts.push(liftPiston)

  const innerGeo = mergeParts(THREE, mergeFn, innerParts)
  const innerMesh = new THREE.Mesh(innerGeo, materials.mastSteel)
  innerMesh.castShadow = true
  innerMastGroup.add(innerMesh)
  root.add(innerMastGroup)

  const carriageGroup = new THREE.Group()
  const carriageSlateParts = []
  const carriageOrangeParts = []
  const carriageOutlineCoords = []

  for (const by of [0.16, 0.44, 0.62]) {
    const bar = new THREE.BoxGeometry(0.84, 0.058, 0.048)
    bar.translate(0, by, 0.195)
    carriageSlateParts.push(bar)
  }
  for (const bx of [-0.39, -0.14, 0.14, 0.39]) {
    const vBar = new THREE.BoxGeometry(0.042, 0.5, 0.042)
    vBar.translate(bx, 0.39, 0.195)
    carriageSlateParts.push(vBar)
  }
  for (const fx of [-0.27, 0.27]) {
    const shank = new THREE.BoxGeometry(0.095, 0.42, 0.048)
    shank.translate(fx, 0.24, 0.235)
    carriageSlateParts.push(shank)

    const blade = new THREE.BoxGeometry(0.095, 0.04, 0.9)
    blade.translate(fx, 0.045, 0.69)
    carriageSlateParts.push(blade)
    pushBoxEdges(carriageOutlineCoords, fx, 0.045, 0.76, 0.095, 0.04, 1.04, 0.002)

    const tip = new THREE.BoxGeometry(0.095, 0.034, 0.15)
    tip.translate(fx, 0.042, 1.215)
    carriageOrangeParts.push(tip)
  }

  const carriageSlateGeo = mergeParts(THREE, mergeFn, carriageSlateParts)
  const carriageSlateMesh = new THREE.Mesh(carriageSlateGeo, materials.mastSteel)
  carriageSlateMesh.castShadow = true
  carriageGroup.add(carriageSlateMesh)

  const carriageOrangeGeo = mergeParts(THREE, mergeFn, carriageOrangeParts)
  carriageGroup.add(new THREE.Mesh(carriageOrangeGeo, materials.trimOrange))

  const carriageOutlineGeo = new THREE.BufferGeometry()
  carriageOutlineGeo.setAttribute(
    'position',
    new THREE.Float32BufferAttribute(carriageOutlineCoords, 3),
  )
  carriageGroup.add(new THREE.LineSegments(carriageOutlineGeo, outlineMat))

  const cargoMount = new THREE.Group()
  cargoMount.position.set(0, 0, 0.85)
  carriageGroup.add(cargoMount)
  root.add(carriageGroup)

  const buildWheel = (radius, width) => {
    const wg = new THREE.Group()
    const tireGeo = new THREE.CylinderGeometry(radius, radius, width, 18)
    tireGeo.rotateZ(Math.PI / 2)
    const tire = new THREE.Mesh(tireGeo, materials.tireDark)
    tire.castShadow = true

    const hubGeo = new THREE.CylinderGeometry(radius * 0.56, radius * 0.56, width + 0.012, 14)
    hubGeo.rotateZ(Math.PI / 2)
    const hub = new THREE.Mesh(hubGeo, materials.bodyWhite)

    const spokeGeo = new THREE.BoxGeometry(width + 0.018, radius * 0.92, 0.026)
    const spoke = new THREE.Mesh(spokeGeo, materials.trimOrange)

    wg.add(tire, hub, spoke)
    return wg
  }

  const frontWheelL = buildWheel(0.135, 0.11)
  frontWheelL.position.set(-0.44, 0.135, -0.02)
  const frontWheelR = buildWheel(0.135, 0.11)
  frontWheelR.position.set(0.44, 0.135, -0.02)
  root.add(frontWheelL, frontWheelR)

  const rearSteerPivot = new THREE.Group()
  rearSteerPivot.position.set(0, 0.155, -0.84)
  const rearWheel = buildWheel(0.155, 0.16)
  rearSteerPivot.add(rearWheel)
  root.add(rearSteerPivot)

  return {
    root,
    innerMastGroup,
    carriageGroup,
    cargoMount,
    lidarRotor,
    statusLedMat,
    blueSpotMesh,
    blueSpotMat,
    frontWheelL,
    frontWheelR,
    rearSteerPivot,
    rearWheel,
    setForkHeight(h) {
      const clamped = Math.max(0, Math.min(3.15, h))
      carriageGroup.position.y = clamped
      innerMastGroup.position.y = Math.max(0, clamped - 1.4)
    },
  }
}
