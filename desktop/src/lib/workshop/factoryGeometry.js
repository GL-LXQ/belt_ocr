import { mergeParts, paintVertexColor } from './geometry.js'

export function buildEuroPalletGeometry(THREE, mergeFn, widthX, depthZ, heightY) {
  const parts = []
  const deckH = 0.024
  const baseH = 0.022
  const blockH = heightY - deckH - baseH

  for (const rx of [-widthX * 0.41, 0, widthX * 0.41]) {
    const bottom = new THREE.BoxGeometry(0.11, baseH, depthZ)
    bottom.translate(rx, baseH / 2, 0)
    parts.push(bottom)

    for (const rz of [-depthZ * 0.41, 0, depthZ * 0.41]) {
      const block = new THREE.BoxGeometry(0.11, blockH, 0.11)
      block.translate(rx, baseH + blockH / 2, rz)
      parts.push(block)
    }
  }

  const slats = 5
  const slatD = (depthZ / slats) * 0.74
  for (let i = 0; i < slats; i++) {
    const sz = -depthZ / 2 + (depthZ / slats) * (i + 0.5)
    const slat = new THREE.BoxGeometry(widthX, deckH, slatD)
    slat.translate(0, heightY - deckH / 2, sz)
    parts.push(slat)
  }

  return mergeParts(THREE, mergeFn, parts)
}

/**
 * 构建活泼阳光感敞口抽检箱（蜂蜜黄外壁 + 4 片错落折页 + 暖焦糖内腔 + 橡胶皮带卷 + 泡沫隔板 + 彩色小备件盒）
 */
export function buildSunnyOpenCartonGeometry(THREE, mergeFn) {
  const parts = []
  const t = 0.036
  const outerCol = '#ebb96d'
  const flapCol = '#f3ca82'
  const caramelInner = '#b87a3d'

  const bottom = new THREE.BoxGeometry(1 - t * 2, t, 1 - t * 2)
  bottom.translate(0, -0.5 + t / 2, 0)
  parts.push(paintVertexColor(THREE, bottom, caramelInner))

  const wallSpecs = [
    [t, 1, 1, -0.5 + t / 2, 0, 0],
    [t, 1, 1, 0.5 - t / 2, 0, 0],
    [1 - t * 2, 1, t, 0, 0, 0.5 - t / 2],
    [1 - t * 2, 1, t, 0, 0, -0.5 + t / 2],
  ]
  for (const [w, h, d, x, y, z] of wallSpecs) {
    const wg = new THREE.BoxGeometry(w, h, d)
    wg.translate(x, y, z)
    parts.push(paintVertexColor(THREE, wg, outerCol))
  }

  const innerWalls = [
    [0.012, 0.92, 0.91, -0.456, -0.02, 0],
    [0.012, 0.92, 0.91, 0.456, -0.02, 0],
    [0.91, 0.92, 0.012, 0, -0.02, 0.456],
    [0.91, 0.92, 0.012, 0, -0.02, -0.456],
  ]
  for (const [w, h, d, x, y, z] of innerWalls) {
    const ig = new THREE.BoxGeometry(w, h, d)
    ig.translate(x, y, z)
    parts.push(paintVertexColor(THREE, ig, caramelInner))
  }

  const flapT = 0.024
  const flapSpecs = [
    { size: [flapT, 0.44, 0.96], axis: 'z', deg: 74, pos: [-0.5 + flapT / 2, 0.5, 0] },
    { size: [flapT, 0.44, 0.96], axis: 'z', deg: -52, pos: [0.5 - flapT / 2, 0.5, 0] },
    { size: [0.92, 0.35, flapT], axis: 'x', deg: 64, pos: [0, 0.5, 0.5 - flapT / 2] },
    { size: [0.92, 0.35, flapT], axis: 'x', deg: -40, pos: [0, 0.5, -0.5 + flapT / 2] },
  ]
  for (const f of flapSpecs) {
    const g = new THREE.BoxGeometry(f.size[0], f.size[1], f.size[2])
    g.translate(0, f.size[1] / 2, 0)
    if (f.axis === 'z') g.rotateZ(THREE.MathUtils.degToRad(f.deg))
    else g.rotateX(THREE.MathUtils.degToRad(f.deg))
    g.translate(f.pos[0], f.pos[1], f.pos[2])
    parts.push(paintVertexColor(THREE, g, flapCol))
  }

  // 洁净浅色十字泡沫隔板
  const foamA = new THREE.BoxGeometry(0.036, 0.58, 0.88)
  foamA.translate(0.01, -0.14, 0)
  parts.push(paintVertexColor(THREE, foamA, '#faf7f0'))

  const foamB = new THREE.BoxGeometry(0.88, 0.54, 0.036)
  foamB.translate(0, -0.16, -0.01)
  parts.push(paintVertexColor(THREE, foamB, '#faf7f0'))

  // 2 卷深灰黑色橡胶工业皮带卷 + 浅灰卷芯
  const coils = [
    { x: -0.22, y: -0.15, z: -0.22, r: 0.175, h: 0.52 },
    { x: -0.21, y: -0.19, z: 0.22, r: 0.155, h: 0.44 },
  ]
  for (const c of coils) {
    const rubber = new THREE.CylinderGeometry(c.r, c.r, c.h, 14)
    rubber.translate(c.x, c.y, c.z)
    parts.push(paintVertexColor(THREE, rubber, '#313d4d'))

    const core = new THREE.CylinderGeometry(c.r * 0.44, c.r * 0.44, c.h + 0.018, 10)
    core.translate(c.x, c.y, c.z)
    parts.push(paintVertexColor(THREE, core, '#cad7e6'))
  }

  // 轻快浅蓝与阳光黄备件小盒
  const blueSpare = new THREE.BoxGeometry(0.32, 0.42, 0.34)
  blueSpare.translate(0.24, -0.2, -0.22)
  parts.push(paintVertexColor(THREE, blueSpare, '#5fb5f7'))

  const yellowSpare = new THREE.BoxGeometry(0.3, 0.48, 0.32)
  yellowSpare.translate(0.23, -0.17, 0.22)
  parts.push(paintVertexColor(THREE, yellowSpare, '#ffd15c'))

  return mergeParts(THREE, mergeFn, parts, true)
}

/**
 * 圆形工业排风扇 5 叶旋转扇叶
 */
export function buildExhaustFanBladesGeometry(THREE, mergeFn, radius = 0.45) {
  const parts = []
  const hub = new THREE.CylinderGeometry(0.11, 0.11, 0.06, 14)
  hub.rotateX(Math.PI / 2)
  parts.push(hub)

  for (let i = 0; i < 5; i++) {
    const ang = (i / 5) * Math.PI * 2
    const blade = new THREE.BoxGeometry(0.15, radius - 0.08, 0.018)
    blade.rotateY(0.36)
    blade.translate(0, (radius + 0.06) / 2, 0)
    blade.rotateZ(ang)
    parts.push(blade)
  }

  return mergeParts(THREE, mergeFn, parts)
}

export function makeTiledWallPlane(THREE, width, height, tileW, tileH) {
  const geo = new THREE.PlaneGeometry(width, height)
  const uv = geo.attributes.uv
  const repX = width / tileW
  const repY = height / tileH
  for (let i = 0; i < uv.count; i++) {
    uv.setXY(i, uv.getX(i) * repX, uv.getY(i) * repY)
  }
  uv.needsUpdate = true
  return geo
}
