import { OVERVIEW_SANS_FONT } from '../overviewCharts'
import { createSeededRandom } from './geometry.js'

/**
 * 贴图 0（方案 A 新增）：完全纯平暖浅白顶棚大块建筑板缝纹理 (#f2f6fb，零脏旧噪点)
 */
export function createCleanFlatCeilingTexture(THREE, anisotropy) {
  const size = 512
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = size
  const ctx = canvas.getContext('2d')

  // 暖浅白基础面 (#f2f6fb)
  ctx.fillStyle = '#f2f6fb'
  ctx.fillRect(0, 0, size, size)

  // 2x2 大块现代洁净顶板极柔和明暗区分（增强建筑层次而非一块白板）
  const panelTones = [
    [0, 0, '#f4f8fc'],
    [256, 0, '#eff4fa'],
    [0, 256, '#f0f5fa'],
    [256, 256, '#f5f9fd'],
  ]
  for (const [px, py, col] of panelTones) {
    ctx.fillStyle = col
    ctx.fillRect(px, py, 256, 256)
  }

  // 细腻干脆的大块建筑拼缝（冷灰细槽 + 极淡白高光倒角）
  for (const pos of [0, 256]) {
    ctx.fillStyle = 'rgba(136, 158, 182, 0.28)'
    ctx.fillRect(pos, 0, 2.5, size)
    ctx.fillRect(0, pos, size, 2.5)

    ctx.fillStyle = 'rgba(255, 255, 255, 0.72)'
    ctx.fillRect(pos + 2.5, 0, 1.5, size)
    ctx.fillRect(0, pos + 2.5, size, 1.5)
  }

  // 大板中间极淡的次级装饰折缝
  ctx.fillStyle = 'rgba(150, 172, 196, 0.12)'
  for (const mid of [128, 384]) {
    ctx.fillRect(mid, 0, 1.5, size)
  }

  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  tex.wrapS = tex.wrapT = THREE.RepeatWrapping
  tex.repeat.set(7, 9)
  tex.anisotropy = anisotropy
  return tex
}

/**
 * 贴图 1：浅白货架压型平顶钢板纹理（压筋高光 + 凹凸贴图）
 */
export function createCleanFlatDeckMaps(THREE, anisotropy) {
  const size = 512
  const colorC = document.createElement('canvas')
  const bumpC = document.createElement('canvas')
  colorC.width = bumpC.width = size
  colorC.height = bumpC.height = size
  const cctx = colorC.getContext('2d')
  const bctx = bumpC.getContext('2d')

  const ribs = 14
  const ribW = size / ribs
  for (let i = 0; i < ribs; i++) {
    const x = i * ribW
    const cg = cctx.createLinearGradient(x, 0, x + ribW, 0)
    cg.addColorStop(0.0, '#dde6f0')
    cg.addColorStop(0.14, '#f8fbff')
    cg.addColorStop(0.46, '#eef4fa')
    cg.addColorStop(0.58, '#cfdbe8')
    cg.addColorStop(0.88, '#dde6f0')
    cg.addColorStop(1.0, '#dde6f0')
    cctx.fillStyle = cg
    cctx.fillRect(x, 0, ribW + 1, size)

    const bg = bctx.createLinearGradient(x, 0, x + ribW, 0)
    bg.addColorStop(0.0, '#444444')
    bg.addColorStop(0.16, '#f2f2f2')
    bg.addColorStop(0.48, '#f2f2f2')
    bg.addColorStop(0.62, '#3a3a3a')
    bg.addColorStop(0.9, '#3a3a3a')
    bg.addColorStop(1.0, '#444444')
    bctx.fillStyle = bg
    bctx.fillRect(x, 0, ribW + 1, size)
  }

  cctx.fillStyle = 'rgba(100, 125, 152, 0.16)'
  cctx.fillRect(0, size * 0.5, size, 2)
  bctx.fillStyle = '#242424'
  bctx.fillRect(0, size * 0.5, size, 2)

  const map = new THREE.CanvasTexture(colorC)
  map.colorSpace = THREE.SRGBColorSpace
  map.wrapS = map.wrapT = THREE.RepeatWrapping
  map.repeat.set(1, 3)
  map.anisotropy = anisotropy

  const bumpMap = new THREE.CanvasTexture(bumpC)
  bumpMap.wrapS = bumpMap.wrapT = THREE.RepeatWrapping
  bumpMap.repeat.set(1, 3)
  bumpMap.anisotropy = anisotropy

  return { map, bumpMap }
}

/**
 * 贴图 2：洁净阳光蓝竖向压型彩钢墙纹理（纯几何压筋光影，零噪点）
 */
export function createCleanCorrugatedWallMaps(THREE, anisotropy) {
  const size = 512
  const colorC = document.createElement('canvas')
  const bumpC = document.createElement('canvas')
  colorC.width = bumpC.width = size
  colorC.height = bumpC.height = size
  const cctx = colorC.getContext('2d')
  const bctx = bumpC.getContext('2d')

  const ribs = 12
  const ribW = size / ribs
  for (let i = 0; i < ribs; i++) {
    const x = i * ribW
    const cg = cctx.createLinearGradient(x, 0, x + ribW, 0)
    cg.addColorStop(0.0, '#d8e5f2')
    cg.addColorStop(0.15, '#ffffff')
    cg.addColorStop(0.46, '#f4f9fd')
    cg.addColorStop(0.6, '#b7cae0')
    cg.addColorStop(0.88, '#d0dfef')
    cg.addColorStop(1.0, '#d8e5f2')
    cctx.fillStyle = cg
    cctx.fillRect(x, 0, ribW + 1, size)

    const bg = bctx.createLinearGradient(x, 0, x + ribW, 0)
    bg.addColorStop(0.0, '#3e3e3e')
    bg.addColorStop(0.16, '#f2f2f2')
    bg.addColorStop(0.46, '#f2f2f2')
    bg.addColorStop(0.62, '#343434')
    bg.addColorStop(0.9, '#343434')
    bg.addColorStop(1.0, '#3e3e3e')
    bctx.fillStyle = bg
    bctx.fillRect(x, 0, ribW + 1, size)
  }

  cctx.fillStyle = 'rgba(26, 52, 82, 0.14)'
  cctx.fillRect(0, size * 0.5, size, 2)
  bctx.fillStyle = '#1e1e1e'
  bctx.fillRect(0, size * 0.5, size, 2)

  const map = new THREE.CanvasTexture(colorC)
  map.colorSpace = THREE.SRGBColorSpace
  map.wrapS = map.wrapT = THREE.RepeatWrapping
  map.anisotropy = anisotropy

  const bumpMap = new THREE.CanvasTexture(bumpC)
  bumpMap.wrapS = bumpMap.wrapT = THREE.RepeatWrapping
  bumpMap.anisotropy = anisotropy

  return { map, bumpMap }
}

/**
 * 贴图 3：洁净浅冷灰混凝土防撞墙裙 (#c5cfd9，清晰大板缝 + 干净踢脚线)
 */
export function createCleanDadoTexture(THREE, anisotropy) {
  const size = 512
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = size
  const ctx = canvas.getContext('2d')

  const grad = ctx.createLinearGradient(0, 0, 0, size)
  grad.addColorStop(0, '#bcc6d0')
  grad.addColorStop(0.76, '#b1bcc7')
  grad.addColorStop(1, '#98a4b2')
  ctx.fillStyle = grad
  ctx.fillRect(0, 0, size, size)

  for (const sx of [0, 256]) {
    ctx.fillStyle = 'rgba(82, 102, 124, 0.22)'
    ctx.fillRect(sx, 0, 3, size)
    ctx.fillStyle = 'rgba(255, 255, 255, 0.36)'
    ctx.fillRect(sx + 3, 0, 2, size)
  }
  ctx.fillStyle = 'rgba(84, 102, 124, 0.22)'
  ctx.fillRect(0, size - 22, size, 22)

  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  tex.wrapS = tex.wrapT = THREE.RepeatWrapping
  tex.anisotropy = anisotropy
  return tex
}

/**
 * 贴图 4：共享建筑图集（左半：浅灰滑升卷帘门；右半：活泼圆角蓝/橘 R-01 ~ R-08 端头标牌）
 */
export function createDoorAndSignAtlas(THREE, anisotropy) {
  const w = 1024
  const h = 512
  const canvas = document.createElement('canvas')
  canvas.width = w
  canvas.height = h
  const ctx = canvas.getContext('2d')

  const fillRoundRect = (x, y, rw, rh, r) => {
    ctx.beginPath()
    ctx.roundRect(x, y, rw, rh, r)
    ctx.fill()
  }
  const strokeRoundRect = (x, y, rw, rh, r) => {
    ctx.beginPath()
    ctx.roundRect(x, y, rw, rh, r)
    ctx.stroke()
  }

  // ---- 左半区 (0..512)：干净浅银灰工业滑升卷帘门 ----
  ctx.fillStyle = '#d8e2ec'
  ctx.fillRect(0, 0, 512, 512)

  const panels = 10
  const ph = 512 / panels
  for (let i = 0; i < panels; i++) {
    const y = i * ph
    const g = ctx.createLinearGradient(0, y, 0, y + ph)
    g.addColorStop(0, '#c6d3e1')
    g.addColorStop(0.16, '#ecf3fa')
    g.addColorStop(0.62, '#dde7f1')
    g.addColorStop(0.92, '#cad7e4')
    g.addColorStop(1, '#98abbe')
    ctx.fillStyle = g
    ctx.fillRect(0, y, 512, ph)

    ctx.fillStyle = 'rgba(92, 114, 138, 0.14)'
    ctx.fillRect(0, y + ph * 0.5, 512, 2)
  }

  // 4 扇圆角晴空观察窗
  const winY = ph * 5.2
  const winH = ph * 0.56
  const winW = 78
  for (let i = 0; i < 4; i++) {
    const wx = 44 + i * 116
    ctx.fillStyle = '#607994'
    fillRoundRect(wx - 4, winY - 4, winW + 8, winH + 8, 7)

    const wg = ctx.createLinearGradient(wx, winY, wx + winW, winY + winH)
    wg.addColorStop(0, '#d8e6f2')
    wg.addColorStop(1, '#9bb3c8')
    ctx.fillStyle = wg
    fillRoundRect(wx, winY, winW, winH, 5)

    ctx.fillStyle = 'rgba(255, 255, 255, 0.44)'
    ctx.beginPath()
    ctx.moveTo(wx + 12, winY)
    ctx.lineTo(wx + 32, winY)
    ctx.lineTo(wx + 16, winY + winH)
    ctx.lineTo(wx + 2, winY + winH)
    ctx.closePath()
    ctx.fill()
  }
  ctx.fillStyle = '#617488'
  ctx.fillRect(0, 496, 512, 16)

  // ---- 右半区 (512..1024)：2 列 × 4 行 深岩灰底 + 纯白字 R-01 ~ R-08 端头标牌（呼应深灰蓝岛台与烟熏顶卡） ----
  const cellW = 256
  const cellH = 128
  for (let i = 0; i < 8; i++) {
    const cx = 512 + (i % 2) * cellW
    const cy = Math.floor(i / 2) * cellH

    ctx.fillStyle = '#dde5ee'
    ctx.fillRect(cx, cy, cellW, cellH)

    ctx.fillStyle = '#253547'
    fillRoundRect(cx + 8, cy + 8, cellW - 16, cellH - 16, 16)

    ctx.strokeStyle = 'rgba(226, 238, 250, 0.34)'
    ctx.lineWidth = 2.5
    strokeRoundRect(cx + 12, cy + 12, cellW - 24, cellH - 24, 13)

    ctx.fillStyle = '#56ccf2'
    fillRoundRect(cx + 24, cy + 26, 8, cellH - 52, 4)

    ctx.fillStyle = '#f8fbff'
    ctx.font = '700 46px ' + OVERVIEW_SANS_FONT
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillText(`R-0${i + 1}`, cx + cellW * 0.56, cy + cellH * 0.44)

    ctx.fillStyle = 'rgba(206, 224, 242, 0.78)'
    ctx.font = '600 16px ' + OVERVIEW_SANS_FONT
    ctx.fillText(`AISLE 0${Math.floor(i / 2) + 1}`, cx + cellW * 0.56, cy + cellH * 0.78)
  }

  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  tex.anisotropy = anisotropy
  return tex
}

/**
 * 贴图 5：浅暖松木欧标托盘木纹
 */
export function createCleanPineWoodTexture(THREE, anisotropy) {
  const size = 256
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = size
  const ctx = canvas.getContext('2d')

  ctx.fillStyle = '#e8cb9e'
  ctx.fillRect(0, 0, size, size)

  const rand = createSeededRandom(5512)
  for (let i = 0; i < 64; i++) {
    const y = rand() * size
    const h = 2 + rand() * 4
    ctx.fillStyle = rand() > 0.5 ? 'rgba(176, 126, 72, 0.11)' : 'rgba(255, 246, 226, 0.22)'
    ctx.fillRect(0, y, size, h)
  }
  ctx.fillStyle = 'rgba(148, 102, 54, 0.24)'
  for (const py of [64, 128, 192]) {
    ctx.fillRect(0, py, size, 2)
  }

  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  tex.wrapS = tex.wrapT = THREE.RepeatWrapping
  tex.anisotropy = anisotropy
  return tex
}

/**
 * 贴图 6A：85% 蜂蜜暖黄纸箱图集（奶白胶带 + 白/天蓝打包带 + 珊瑚橘/薄荷绿/天蓝圆角标签）
 */
export function createHoneyCartonAtlas(THREE, anisotropy) {
  const w = 1024
  const h = 512
  const canvas = document.createElement('canvas')
  canvas.width = w
  canvas.height = h
  const ctx = canvas.getContext('2d')

  ctx.fillStyle = '#ffffff'
  ctx.fillRect(0, 0, w, h)

  // 极轻盈整齐的瓦楞微线
  for (let y = 0; y < h; y += 7) {
    ctx.fillStyle = 'rgba(166, 112, 52, 0.032)'
    ctx.fillRect(0, y, w, 2)
  }

  const drawCrispSeamBorder = (ox, oy, pw, ph) => {
    const b = 16
    const edges = [
      [ox, oy, ox + b, oy, ox, oy, b, ph],
      [ox + pw, oy, ox + pw - b, oy, ox + pw - b, oy, b, ph],
      [ox, oy, ox, oy + b, ox, oy, pw, b],
      [ox, oy + ph, ox, oy + ph - b, ox, oy + ph - b, pw, b],
    ]
    for (const [x0, y0, x1, y1, rx, ry, rw, rh] of edges) {
      const g = ctx.createLinearGradient(x0, y0, x1, y1)
      g.addColorStop(0, 'rgba(138, 86, 36, 0.13)')
      g.addColorStop(1, 'rgba(138, 86, 36, 0)')
      ctx.fillStyle = g
      ctx.fillRect(rx, ry, rw, rh)
    }
  }

  const drawStrap = (x, y, sw, sh, isHoriz, color) => {
    ctx.fillStyle = 'rgba(116, 72, 28, 0.14)'
    if (isHoriz) ctx.fillRect(x, y - 1.5, sw, sh + 3)
    else ctx.fillRect(x - 1.5, y, sw + 3, sh)

    ctx.fillStyle = color
    ctx.fillRect(x, y, sw, sh)

    ctx.fillStyle = 'rgba(255, 255, 255, 0.34)'
    if (isHoriz) ctx.fillRect(x, y + 2, sw, 2.5)
    else ctx.fillRect(x + 2, y, 2.5, sh)
  }

  // ---- 左半侧面 (0..512) ----
  drawCrispSeamBorder(0, 0, 512, 512)

  // 圆角白色物流贴纸 + 珊瑚橘/薄荷绿/天蓝彩色分类块
  const lx = 38,
    ly = 48,
    lw = 176,
    lh = 112
  ctx.fillStyle = '#ffffff'
  ctx.beginPath()
  ctx.roundRect(lx, ly, lw, lh, 12)
  ctx.fill()
  ctx.strokeStyle = 'rgba(138, 96, 52, 0.22)'
  ctx.lineWidth = 2.5
  ctx.stroke()

  const chips = [
    { x: lx + 12, w: 54, col: '#ff6b4a' },
    { x: lx + 72, w: 46, col: '#2ec492' },
    { x: lx + 124, w: 40, col: '#3da5f5' },
  ]
  for (const ch of chips) {
    ctx.fillStyle = ch.col
    ctx.beginPath()
    ctx.roundRect(ch.x, ly + 12, ch.w, 16, 5)
    ctx.fill()
  }

  ctx.fillStyle = '#94a8bd'
  ctx.fillRect(lx + 12, ly + 36, 128, 5)
  ctx.fillRect(lx + 12, ly + 46, 94, 5)

  ctx.fillStyle = '#2d4056'
  let bx = lx + 14
  for (let i = 0; i < 27; i++) {
    const bw = i % 3 === 0 ? 4.0 : 2.2
    if (bx + bw < lx + lw - 14) ctx.fillRect(bx, ly + 60, bw, 38)
    bx += bw + (i % 2 === 0 ? 3.2 : 1.9)
  }

  // 右上活泼薄荷绿优先圆角标
  ctx.fillStyle = '#2ec492'
  ctx.beginPath()
  ctx.roundRect(392, 52, 76, 30, 8)
  ctx.fill()
  ctx.fillStyle = '#ffffff'
  ctx.beginPath()
  ctx.roundRect(404, 62, 52, 10, 4)
  ctx.fill()

  // 右下角清晰向上储运图标
  ctx.fillStyle = 'rgba(128, 78, 30, 0.56)'
  const ix = 398,
    iy = 430
  ctx.fillRect(ix, iy + 24, 46, 4.5)
  for (const dx of [11, 35]) {
    ctx.beginPath()
    ctx.moveTo(ix + dx, iy)
    ctx.lineTo(ix + dx - 7, iy + 11)
    ctx.lineTo(ix + dx + 7, iy + 11)
    ctx.closePath()
    ctx.fill()
    ctx.fillRect(ix + dx - 2.4, iy + 10, 4.8, 11)
  }

  // 洁净白/天蓝 PP 打包带
  drawStrap(150, 0, 12, 512, false, 'rgba(252, 254, 255, 0.94)')
  drawStrap(352, 0, 12, 512, false, 'rgba(252, 254, 255, 0.94)')
  drawStrap(0, 256, 512, 11, true, 'rgba(84, 174, 248, 0.82)')

  // 顶部垂下奶白色胶带头
  ctx.fillStyle = 'rgba(255, 252, 242, 0.80)'
  ctx.fillRect(230, 0, 52, 56)

  // ---- 右半顶面 (512..1024) ----
  drawCrispSeamBorder(512, 0, 512, 512)

  ctx.fillStyle = 'rgba(128, 82, 36, 0.36)'
  ctx.fillRect(512, 254, 512, 3.5)

  ctx.fillStyle = 'rgba(255, 252, 244, 0.80)'
  ctx.fillRect(512, 226, 512, 60)
  ctx.fillStyle = 'rgba(255, 255, 255, 0.50)'
  ctx.fillRect(512, 232, 512, 10)
  ctx.strokeStyle = 'rgba(186, 148, 98, 0.25)'
  ctx.lineWidth = 1.5
  ctx.strokeRect(512, 226, 512, 60)

  drawStrap(512 + 150, 0, 12, 512, false, 'rgba(252, 254, 255, 0.94)')
  drawStrap(512 + 352, 0, 12, 512, false, 'rgba(252, 254, 255, 0.94)')
  drawStrap(512, 152, 512, 11, true, 'rgba(84, 174, 248, 0.82)')
  drawStrap(512, 352, 512, 11, true, 'rgba(84, 174, 248, 0.82)')

  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  tex.anisotropy = anisotropy
  return tex
}

/**
 * 贴图 6B：15% 奶油白彩条品牌箱 & 粉彩天蓝/暖杏零件盒 2x1 图集
 */
export function createBrandedCartonAtlas(THREE, anisotropy) {
  const w = 1024
  const h = 512
  const canvas = document.createElement('canvas')
  canvas.width = w
  canvas.height = h
  const ctx = canvas.getContext('2d')

  ctx.fillStyle = '#ffffff'
  ctx.fillRect(0, 0, w, h)

  // 左半侧面：天蓝 + 珊瑚橘活力条纹与圆角徽标
  ctx.fillStyle = '#3da5f5'
  ctx.fillRect(0, 356, 512, 46)
  ctx.fillStyle = '#ff6b4a'
  ctx.fillRect(0, 408, 512, 16)

  ctx.fillStyle = '#2ec492'
  ctx.beginPath()
  ctx.roundRect(44, 56, 54, 54, 14)
  ctx.fill()
  ctx.fillStyle = '#ffffff'
  ctx.beginPath()
  ctx.arc(71, 83, 14, 0, Math.PI * 2)
  ctx.fill()

  ctx.fillStyle = '#3b6ea5'
  ctx.beginPath()
  ctx.roundRect(114, 62, 136, 16, 6)
  ctx.fill()
  ctx.fillStyle = '#9bb2c9'
  ctx.beginPath()
  ctx.roundRect(114, 88, 96, 10, 5)
  ctx.fill()

  ctx.fillStyle = '#f2f7fc'
  ctx.beginPath()
  ctx.roundRect(334, 54, 136, 86, 10)
  ctx.fill()
  ctx.strokeStyle = 'rgba(61, 165, 245, 0.35)'
  ctx.lineWidth = 2
  ctx.stroke()

  ctx.fillStyle = '#ff6b4a'
  ctx.beginPath()
  ctx.roundRect(348, 66, 48, 12, 4)
  ctx.fill()

  ctx.fillStyle = '#334e68'
  let bx = 348
  for (let i = 0; i < 20; i++) {
    const bw = i % 3 === 0 ? 3.6 : 2.0
    if (bx + bw < 456) ctx.fillRect(bx, 90, bw, 36)
    bx += bw + 2.4
  }

  ctx.strokeStyle = 'rgba(100, 128, 158, 0.18)'
  ctx.lineWidth = 8
  ctx.strokeRect(4, 4, 504, 504)

  // 右半顶面：天蓝胶带 + 珊瑚橘角标
  ctx.fillStyle = 'rgba(61, 165, 245, 0.24)'
  ctx.fillRect(512, 224, 512, 64)
  ctx.fillStyle = 'rgba(61, 165, 245, 0.55)'
  ctx.fillRect(512, 253, 512, 6)

  ctx.fillStyle = '#ff6b4a'
  ctx.beginPath()
  ctx.roundRect(552, 46, 88, 22, 7)
  ctx.fill()

  ctx.strokeStyle = 'rgba(100, 128, 158, 0.16)'
  ctx.lineWidth = 8
  ctx.strokeRect(516, 4, 504, 504)

  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  tex.anisotropy = anisotropy
  return tex
}

/**
 * 映射到 2x1 图集的单位纸箱几何体（侧面左半、顶底面右半）
 */
export function buildAtlasCartonGeometry(THREE) {
  const geo = new THREE.BoxGeometry(1, 1, 1)
  const uv = geo.attributes.uv
  for (let i = 0; i < uv.count; i++) {
    const faceIdx = Math.floor(i / 4)
    const u = uv.getX(i)
    const isTopOrBottom = faceIdx === 2 || faceIdx === 3
    uv.setX(i, isTopOrBottom ? 0.5 + u * 0.5 : u * 0.5)
  }
  uv.needsUpdate = true
  return geo
}

/**
 * 贴图 7：清爽哑光冷灰蓝环氧地坪 (#93a3b3)，配阳光黄 & 洁白过道标线、圆角箭头与 M1/M2/M3 上料位
 */
export function createSunnyEpoxyFloorMaps(THREE, layout, anisotropy) {
  const size = 2048
  const roughSize = 1024
  const cCanvas = document.createElement('canvas')
  cCanvas.width = cCanvas.height = size
  const ctx = cCanvas.getContext('2d')

  const rCanvas = document.createElement('canvas')
  rCanvas.width = rCanvas.height = roughSize
  const rctx = rCanvas.getContext('2d')

  const {
    floorMinX,
    floorMaxX,
    floorMinZ,
    floorMaxZ,
    aisles,
    mainCorridorZ,
    midCorridorZ,
    dropZones,
    rackFrontZ,
    sec1EndZ,
  } = layout
  const spanX = floorMaxX - floorMinX
  const spanZ = floorMaxZ - floorMinZ

  const toX = (x, s = size) => ((x - floorMinX) / spanX) * s
  const toY = (z, s = size) => ((z - floorMinZ) / spanZ) * s
  const scX = (w, s = size) => (w / spanX) * s
  const scY = (d, s = size) => (d / spanZ) * s

  // 1. 清爽冷灰蓝哑光环氧底色 (#93a3b3)
  ctx.fillStyle = '#93a3b3'
  ctx.fillRect(0, 0, size, size)

  rctx.fillStyle = '#b8b8b8'
  rctx.fillRect(0, 0, roughSize, roughSize)

  // 柔和的天窗中心明亮过渡
  const glow = ctx.createRadialGradient(toX(0), toY(-8), 120, toX(0), toY(-10), size * 0.58)
  glow.addColorStop(0, 'rgba(242, 250, 255, 0.14)')
  glow.addColorStop(1, 'rgba(54, 78, 106, 0.10)')
  ctx.fillStyle = glow
  ctx.fillRect(0, 0, size, size)

  // 2. 利落的 3.0m 地坪伸缩分缝
  ctx.strokeStyle = 'rgba(68, 88, 112, 0.20)'
  ctx.lineWidth = 2
  for (let x = Math.ceil(floorMinX / 3) * 3; x <= floorMaxX; x += 3) {
    ctx.beginPath()
    ctx.moveTo(toX(x), 0)
    ctx.lineTo(toX(x), size)
    ctx.stroke()
  }
  for (let z = Math.ceil(floorMinZ / 3) * 3; z <= floorMaxZ; z += 3) {
    ctx.beginPath()
    ctx.moveTo(0, toY(z))
    ctx.lineTo(size, toY(z))
    ctx.stroke()
  }

  // 3. 后方仓储区底坪柔和压深冷灰，与前方智检区和 AGV 通道拉出清晰前中后层次
  ctx.fillStyle = 'rgba(42, 62, 86, 0.24)'
  ctx.fillRect(toX(-17.8), toY(sec1EndZ - 0.4), scX(35.6), scY(rackFrontZ + 0.3 - (sec1EndZ - 0.4)))

  // 4. 4 条纵向过道：极克制浅调通道底色（去掉繁杂黄线与中心虚线）
  for (const aisle of aisles) {
    const laneW = aisle.width - 0.56
    ctx.fillStyle = 'rgba(218, 234, 248, 0.11)'
    ctx.fillRect(
      toX(aisle.x - laneW / 2),
      toY(aisle.zEnd),
      scX(laneW),
      scY(aisle.zStart - aisle.zEnd),
    )

    rctx.fillStyle = '#9c9c9c'
    rctx.fillRect(
      toX(aisle.x - laneW * 0.42, roughSize),
      toY(aisle.zEnd, roughSize),
      scX(laneW * 0.84, roughSize),
      scY(aisle.zStart - aisle.zEnd, roughSize),
    )
  }

  // 5. 中景 AGV 横向物流走廊：整洁单一柔和通道面 + 极细浅银灰边界丝（去掉黄色粗线与大箭头）
  const mainHalf = 1.68
  ctx.setLineDash([])
  ctx.fillStyle = 'rgba(226, 240, 252, 0.13)'
  ctx.fillRect(toX(-16.8), toY(mainCorridorZ - mainHalf), scX(33.6), scY(mainHalf * 2))
  rctx.fillStyle = '#9e9e9e'
  rctx.fillRect(
    toX(-16.8, roughSize),
    toY(mainCorridorZ - mainHalf, roughSize),
    scX(33.6, roughSize),
    scY(mainHalf * 2, roughSize),
  )

  ctx.strokeStyle = 'rgba(226, 240, 252, 0.28)'
  ctx.lineWidth = 2.4
  for (const sz of [-1, 1]) {
    const ly = toY(mainCorridorZ + sz * mainHalf)
    ctx.beginPath()
    ctx.moveTo(toX(-16.8), ly)
    ctx.lineTo(toX(16.8), ly)
    ctx.stroke()
  }

  // 6. 中段横向副通道（低对比度柔和底带）
  const midHalf = 1.42
  ctx.fillStyle = 'rgba(218, 234, 248, 0.09)'
  ctx.fillRect(toX(-13.8), toY(midCorridorZ - midHalf), scX(27.6), scY(midHalf * 2))

  // 6.6 主干道左右对称双 AGV 极简待命泊位（无多余虚线网，把动态亮点留给 AGV 流动光轨）
  const laneNorthZ = mainCorridorZ - 0.68
  const laneSouthZ = mainCorridorZ + 0.68
  const dockConfigs = [
    { x: -3.25, z: laneNorthZ, label: 'AGV-01' },
    { x: 3.25, z: laneSouthZ, label: 'AGV-02' },
  ]
  for (const dc of dockConfigs) {
    const dockW = scX(2.2)
    const dockH = scY(1.18)
    const dockX = toX(dc.x) - dockW / 2
    const dockY = toY(dc.z) - dockH / 2
    ctx.save()
    ctx.fillStyle = 'rgba(72, 206, 255, 0.07)'
    ctx.beginPath()
    ctx.roundRect(dockX, dockY, dockW, dockH, 10)
    ctx.fill()
    ctx.strokeStyle = 'rgba(116, 214, 255, 0.34)'
    ctx.lineWidth = 2.0
    ctx.stroke()
    ctx.fillStyle = 'rgba(226, 244, 255, 0.62)'
    ctx.font = '600 15px ' + OVERVIEW_SANS_FONT
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillText(dc.label, toX(dc.x), toY(dc.z))
    ctx.restore()
  }

  // 7. 岛台后缘 M1 / M2 / M3 极简克制周转舱泊位框
  for (const dz of dropZones) {
    const bx = toX(dz.x - dz.width / 2)
    const by = toY(dz.z - dz.depth / 2)
    const bw = scX(dz.width)
    const bh = scY(dz.depth)

    ctx.fillStyle = 'rgba(216, 236, 252, 0.09)'
    ctx.beginPath()
    ctx.roundRect(bx, by, bw, bh, 11)
    ctx.fill()

    ctx.strokeStyle = 'rgba(116, 204, 250, 0.38)'
    ctx.lineWidth = 2.2
    ctx.stroke()

    ctx.fillStyle = 'rgba(224, 242, 255, 0.68)'
    ctx.font = '700 18px ' + OVERVIEW_SANS_FONT
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillText(dz.id, toX(dz.x), toY(dz.z))
  }

  const map = new THREE.CanvasTexture(cCanvas)
  map.colorSpace = THREE.SRGBColorSpace
  map.anisotropy = anisotropy

  const roughnessMap = new THREE.CanvasTexture(rCanvas)
  roughnessMap.anisotropy = anisotropy

  return { map, roughnessMap }
}

/**
 * 贴图 8：货架底部柔和接触暗影贴片（Fake AO，增强扎实落地感）
 */
export function createContactShadowTexture(THREE) {
  const w = 128,
    h = 256
  const canvas = document.createElement('canvas')
  canvas.width = w
  canvas.height = h
  const ctx = canvas.getContext('2d')
  ctx.clearRect(0, 0, w, h)

  const padX = 20,
    padY = 16
  for (let i = 0; i < 12; i++) {
    const exp = i * 1.9
    const alpha = 0.048 * (1 - i / 13)
    ctx.fillStyle = `rgba(28, 52, 82, ${alpha.toFixed(4)})`
    ctx.fillRect(
      padX - exp * 0.7,
      padY - exp * 0.5,
      w - (padX - exp * 0.7) * 2,
      h - (padY - exp * 0.5) * 2,
    )
  }
  return new THREE.CanvasTexture(canvas)
}
