/**
 * 确定性伪随机数生成器（保证货位分布、纸箱配色与微尘路径稳定可复现）
 */
export function createSeededRandom(seed) {
  let s = seed >>> 0
  return () => {
    s = (s + 0x6d2b79f5) >>> 0
    let t = Math.imul(s ^ (s >>> 15), 1 | s)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

/**
 * 安全规范化属性并合并多个 BufferGeometry 为单次 Draw Call
 */
export function mergeParts(THREE, mergeFn, geometries, keepVertexColor = false) {
  const normalized = geometries.map((raw) => {
    const g = raw.index ? raw.toNonIndexed() : raw.clone()
    if (!g.attributes.normal) g.computeVertexNormals()
    if (!g.attributes.uv) {
      const count = g.attributes.position.count
      g.setAttribute('uv', new THREE.BufferAttribute(new Float32Array(count * 2), 2))
    }
    if (keepVertexColor) {
      if (!g.attributes.color) {
        const count = g.attributes.position.count
        const ones = new Float32Array(count * 3).fill(1)
        g.setAttribute('color', new THREE.BufferAttribute(ones, 3))
      }
    } else if (g.attributes.color) {
      g.deleteAttribute('color')
    }
    return g
  })
  const merged = mergeFn(normalized, false)
  normalized.forEach((g) => g.dispose())
  geometries.forEach((g) => g.dispose())
  return merged
}

/**
 * 为几何体写入均匀顶点色，用于把多色建筑细节合并为单次绘制
 */
export function paintVertexColor(THREE, geo, hex) {
  const g = geo.index ? geo.toNonIndexed() : geo
  const color = new THREE.Color(hex)
  const count = g.attributes.position.count
  const arr = new Float32Array(count * 3)
  for (let i = 0; i < count; i++) {
    arr[i * 3] = color.r
    arr[i * 3 + 1] = color.g
    arr[i * 3 + 2] = color.b
  }
  g.setAttribute('color', new THREE.BufferAttribute(arr, 3))
  return g
}

/**
 * 追加略微外扩的长方体 12 条棱线段，防止与模型表面发生深度闪烁
 */
export function pushBoxEdges(outArray, cx, cy, cz, w, h, d, eps = 0.004) {
  const hx = w / 2 + eps
  const hy = h / 2 + eps
  const hz = d / 2 + eps
  const x0 = cx - hx,
    x1 = cx + hx
  const y0 = cy - hy,
    y1 = cy + hy
  const z0 = cz - hz,
    z1 = cz + hz

  outArray.push(
    x0,
    y0,
    z0,
    x1,
    y0,
    z0,
    x1,
    y0,
    z0,
    x1,
    y0,
    z1,
    x1,
    y0,
    z1,
    x0,
    y0,
    z1,
    x0,
    y0,
    z1,
    x0,
    y0,
    z0,
    x0,
    y1,
    z0,
    x1,
    y1,
    z0,
    x1,
    y1,
    z0,
    x1,
    y1,
    z1,
    x1,
    y1,
    z1,
    x0,
    y1,
    z1,
    x0,
    y1,
    z1,
    x0,
    y1,
    z0,
    x0,
    y0,
    z0,
    x0,
    y1,
    z0,
    x1,
    y0,
    z0,
    x1,
    y1,
    z0,
    x1,
    y0,
    z1,
    x1,
    y1,
    z1,
    x0,
    y0,
    z1,
    x0,
    y1,
    z1,
  )
}

/**
 * 按矩阵变换局部线段顶点并写入目标数组（支持 Float32Array 原地写入，零 GC）
 */
export function appendTransformedSegments(THREE, localCoords, matrix, target, offset = 0) {
  const v = new THREE.Vector3()
  if (Array.isArray(target)) {
    for (let i = 0; i < localCoords.length; i += 3) {
      v.set(localCoords[i], localCoords[i + 1], localCoords[i + 2]).applyMatrix4(matrix)
      target.push(v.x, v.y, v.z)
    }
  } else {
    for (let i = 0; i < localCoords.length; i += 3) {
      v.set(localCoords[i], localCoords[i + 1], localCoords[i + 2]).applyMatrix4(matrix)
      target[offset + i] = v.x
      target[offset + i + 1] = v.y
      target[offset + i + 2] = v.z
    }
  }
}

/**
 * 单位长方体 12 条棱模板（72 浮点数）
 */
export function createUnitBoxEdgeTemplate(eps = 0.005) {
  const arr = []
  pushBoxEdges(arr, 0, 0, 0, 1, 1, 1, eps)
  return arr
}

/**
 * 敞口抽检箱（盒身 + 4 片外翻折页）轮廓线模板
 */
export function createOpenCartonOutlineTemplate(THREE) {
  const out = []
  pushBoxEdges(out, 0, 0, 0, 1, 1, 1, 0.005)

  const flapT = 0.024
  const flapSpecs = [
    { size: [flapT, 0.44, 0.96], axis: 'z', deg: 74, pos: [-0.5 + flapT / 2, 0.5, 0] },
    { size: [flapT, 0.44, 0.96], axis: 'z', deg: -52, pos: [0.5 - flapT / 2, 0.5, 0] },
    { size: [0.92, 0.35, flapT], axis: 'x', deg: 64, pos: [0, 0.5, 0.5 - flapT / 2] },
    { size: [0.92, 0.35, flapT], axis: 'x', deg: -40, pos: [0, 0.5, -0.5 + flapT / 2] },
  ]

  const m = new THREE.Matrix4()
  const rot = new THREE.Matrix4()
  const tr = new THREE.Matrix4()
  const pivot = new THREE.Matrix4()

  for (const f of flapSpecs) {
    const localFlap = []
    pushBoxEdges(localFlap, 0, 0, 0, f.size[0], f.size[1], f.size[2], 0.003)
    pivot.makeTranslation(0, f.size[1] / 2, 0)
    if (f.axis === 'z') rot.makeRotationZ(THREE.MathUtils.degToRad(f.deg))
    else rot.makeRotationX(THREE.MathUtils.degToRad(f.deg))
    tr.makeTranslation(f.pos[0], f.pos[1], f.pos[2])
    m.copy(tr).multiply(rot).multiply(pivot)
    appendTransformedSegments(THREE, localFlap, m, out)
  }
  return out
}
