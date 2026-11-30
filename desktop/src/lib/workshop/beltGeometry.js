import * as THREE from 'three'

// 皮带机使用目标场景的坐标系、照明和渲染循环。机脚底面位于局部 y = 0。
import { OVERVIEW_MONO_FONT as MONO_FONT } from '../overviewCharts'

export const SMALL_ROLLER_RADIUS = 0.2
export const LARGE_ROLLER_RADIUS = 0.39
export const ROLLER_CENTER_Y = 1.02
export const LEFT_ROLLER_X = -0.82
export const RIGHT_ROLLER_RETRACTED_X = 0.46
export const RIGHT_ROLLER_EXTENDED_X = 1.0
export const BELT_THICKNESS = 0.032
export const BELT_WIDTH = 0.34
export const BELT_REPEAT_WORLD_LEN = 3.25
export const CAMERA_COLUMN_X = 0.16

const BELT_TOP_SEGS = 22
const BELT_RIGHT_SEGS = 24
const BELT_BOT_SEGS = 16
const BELT_LEFT_SEGS = 18
const BELT_STATION_COUNT = BELT_TOP_SEGS + BELT_RIGHT_SEGS + BELT_BOT_SEGS + BELT_LEFT_SEGS

export function createBeveledBox(width, height, depth, radius = 0.036, bevel = 0.016) {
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

// 绘制带面上的橡胶纹理和喷码，使用 2 的幂 2048×256 画布与最大各向异性过滤减少斜视角发糊。
export function createBeltTexture(maxAnisotropy = 8) {
  const canvas = document.createElement('canvas')
  canvas.width = 2048
  canvas.height = 256
  const texture = new THREE.CanvasTexture(canvas)
  texture.wrapS = THREE.RepeatWrapping
  texture.wrapT = THREE.ClampToEdgeWrapping
  texture.anisotropy = Math.min(16, Math.max(1, maxAnisotropy))
  texture.colorSpace = THREE.SRGBColorSpace
  const ctx = canvas.getContext('2d')
  function draw(lines) {
    const width = canvas.width
    const height = canvas.height

    ctx.fillStyle = '#171d27'
    ctx.fillRect(0, 0, width, height)
    for (let posY = 0; posY < height; posY += 6) {
      ctx.fillStyle = posY % 12 === 0 ? 'rgba(255,255,255,0.048)' : 'rgba(0,0,0,0.30)'
      ctx.fillRect(0, posY, width, 3)
    }

    for (let grainIdx = 0; grainIdx < 960; grainIdx++) {
      const gx = (grainIdx * 397 + 61) % width
      const gy = (grainIdx * 119 + 23) % height
      ctx.fillStyle = grainIdx % 2 === 0 ? 'rgba(255,255,255,0.035)' : 'rgba(0,0,0,0.22)'
      ctx.fillRect(gx, gy, 3, 2)
    }

    const edgeGrad = ctx.createLinearGradient(0, 0, 0, height)
    edgeGrad.addColorStop(0, 'rgba(0,0,0,0.62)')
    edgeGrad.addColorStop(0.12, 'rgba(255,255,255,0.06)')
    edgeGrad.addColorStop(0.5, 'rgba(255,255,255,0.07)')
    edgeGrad.addColorStop(0.88, 'rgba(0,0,0,0.10)')
    edgeGrad.addColorStop(1, 'rgba(0,0,0,0.64)')
    ctx.fillStyle = edgeGrad
    ctx.fillRect(0, 0, width, height)

    ctx.fillStyle = 'rgba(182, 214, 248, 0.22)'
    ctx.fillRect(0, 16, width, 3)
    ctx.fillRect(0, height - 19, width, 3)

    // 已配置机台保留喷码区定位线，空工位只画橡胶底纹。
    if (lines) {
      ctx.textBaseline = 'middle'
      ctx.textAlign = 'left'
      for (const baseX of [96, 1120]) {
        ctx.fillStyle = 'rgba(248, 252, 255, 0.96)'
        ctx.font = `700 46px ${MONO_FONT}`
        ctx.fillText(lines.slice(0, 4).join('  '), baseX, height * 0.36, 880)
        ctx.fillStyle = 'rgba(226, 240, 255, 0.88)'
        ctx.font = `600 38px ${MONO_FONT}`
        ctx.fillText(lines.slice(4).join('  '), baseX, height * 0.68, 880)

        ctx.fillStyle = 'rgba(130, 206, 255, 0.42)'
        ctx.fillRect(baseX - 32, height * 0.26, 6, height * 0.48)
      }
    }
    texture.needsUpdate = true
  }
  draw()
  return { texture, draw }
}

export function createBeltSideTexture() {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 32
  const ctx = canvas.getContext('2d')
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

export function createRollerAeroDiskTexture(isDrive) {
  const size = 512
  const canvas = document.createElement('canvas')
  canvas.width = size
  canvas.height = size
  const ctx = canvas.getContext('2d')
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
  baseGrad.addColorStop(0, '#f2f7fc')
  baseGrad.addColorStop(0.52, '#d2e0ee')
  baseGrad.addColorStop(0.86, '#b4c6da')
  baseGrad.addColorStop(1.0, '#8ea4bc')
  ctx.fillStyle = baseGrad
  ctx.fillRect(0, 0, size, size)

  const twist = 0.36
  const spanOut = 1.32
  const spanIn = 1.06
  for (let bladeIdx = 0; bladeIdx < 3; bladeIdx++) {
    const sectorStart = (bladeIdx * Math.PI * 2) / 3
    ctx.strokeStyle = isDrive ? 'rgba(26, 168, 245, 0.72)' : 'rgba(96, 152, 208, 0.48)'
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

export function createLeadScrewTexture() {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 64
  const ctx = canvas.getContext('2d')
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

export function createCameraPlateTexture() {
  const canvas = document.createElement('canvas')
  canvas.width = 256
  canvas.height = 72
  const ctx = canvas.getContext('2d')
  ctx.fillStyle = '#141e2e'
  ctx.fillRect(0, 0, 256, 72)
  ctx.fillStyle = '#3cbaff'
  ctx.fillRect(16, 12, 34, 4)
  ctx.fillStyle = '#edf6ff'
  ctx.font = `700 26px ${MONO_FONT}`
  ctx.textAlign = 'left'
  ctx.textBaseline = 'middle'
  ctx.fillText('VISION · HD', 16, 44)
  return new THREE.CanvasTexture(canvas)
}

export function createAeroFacetGeometry(radius) {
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

export function createDynamicRingBelt(outerMat, sideMat) {
  const stationCount = BELT_STATION_COUNT
  const outerPos = new Float32Array((stationCount + 1) * 2 * 3)
  const outerUv = new Float32Array((stationCount + 1) * 2 * 2)
  const outerIdx = []
  for (let idx = 0; idx < stationCount; idx++) {
    const v0 = idx * 2
    outerIdx.push(v0, v0 + 1, v0 + 2, v0 + 1, v0 + 3, v0 + 2)
  }
  const outerGeo = new THREE.BufferGeometry()
  outerGeo.setAttribute('position', new THREE.BufferAttribute(outerPos, 3))
  outerGeo.setAttribute('uv', new THREE.BufferAttribute(outerUv, 2))
  outerGeo.setIndex(outerIdx)
  const outerMesh = new THREE.Mesh(outerGeo, outerMat)
  outerMesh.name = 'BeltSurface'
  outerMesh.castShadow = true
  outerMesh.receiveShadow = true

  const wallPos = new Float32Array((stationCount + 1) * 6 * 3)
  const wallIdx = []
  const addStripIdx = (baseOffset, flip) => {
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
  const wallUv = new Float32Array((stationCount + 1) * 6 * 2)
  wallGeo.setAttribute('uv', new THREE.BufferAttribute(wallUv, 2))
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

  function update(rightX, extension) {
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
    const pushPoint = (ox, oy, nx, ny) => {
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
    const oPosArr = outerGeo.attributes.position.array
    const oUvArr = outerGeo.attributes.uv.array
    const wPosArr = wallGeo.attributes.position.array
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

      // 内侧和两条切边沿周长展开，同步保留侧面的橡胶纹理。
      for (const stripOffset of [0, frontOff, backOff]) {
        const uvOffset = (stripOffset + idx * 2) * 2
        wallUv[uvOffset] = uCoord
        wallUv[uvOffset + 1] = 1
        wallUv[uvOffset + 2] = uCoord
        wallUv[uvOffset + 3] = 0
      }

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

    // 张紧滑台会改变皮带的外廓。
    wallGeo.attributes.uv.needsUpdate = true
    for (const geometry of [outerGeo, wallGeo]) {
      geometry.computeBoundingBox()
      geometry.computeBoundingSphere()
    }
  }

  return { group, update }
}
