import * as BufferGeometryUtils from 'three/addons/utils/BufferGeometryUtils.js'
import {
  createSeededRandom,
  mergeParts,
  paintVertexColor,
  pushBoxEdges,
  appendTransformedSegments,
  createUnitBoxEdgeTemplate,
  createOpenCartonOutlineTemplate,
} from './geometry.js'
import {
  createCleanFlatCeilingTexture,
  createCleanFlatDeckMaps,
  createCleanCorrugatedWallMaps,
  createCleanDadoTexture,
  createDoorAndSignAtlas,
  createCleanPineWoodTexture,
  createHoneyCartonAtlas,
  createBrandedCartonAtlas,
  buildAtlasCartonGeometry,
  createSunnyEpoxyFloorMaps,
  createContactShadowTexture,
} from './factoryTextures.js'
import {
  buildEuroPalletGeometry,
  buildSunnyOpenCartonGeometry,
  buildExhaustFanBladesGeometry,
  makeTiledWallPlane,
} from './factoryGeometry.js'

/**
 * 核心对外工厂函数：创建完全纯平洁净顶 · 阳光轻风格化 3D 微动画仓储背景
 * @param {object} THREE - Three.js 命名空间
 * @param {object} options - { scene, renderer, mergeGeometries, maxAnisotropy, seed }
 */
export function createFactoryBackdrop(THREE, options = {}) {
  const mergeFn = options.mergeGeometries || BufferGeometryUtils.mergeGeometries
  const anisotropy = Math.min(16, options.maxAnisotropy || 8)
  const rand = createSeededRandom(options.seed ?? 20261128)
  const targetScene = options.scene

  // 车间空间尺度（1 单位 = 1 米）
  const rackDepth = 1.28
  const backGap = 0.24
  const aisleWidth = 3.7
  const bayLength = 3.9 // 宽跨度 3.9m，每跨 3 组托盘
  const frontBays = 3 // 前段 3 宽跨
  const rearBays = 2 // 后段 2 宽跨
  const midCorridorWidth = 3.4
  const levels = 3 // 3 层货位 + 封闭平顶
  const levelHeight = 1.42
  const rackHeight = 4.4 // 立柱齐平 4.40m，不出头
  const deckTopY = 4.37 // 平顶压型封板低 3cm，留出金属包边高光

  // 货架整体后退至 -6.50m，中景 AGV 通道移至 -2.20m，与前景 3 台皮带机彻底拉开物理纵深
  const rackFrontZ = -6.5
  const mainCorridorZ = -2.2
  const sec0EndZ = rackFrontZ - frontBays * bayLength // -18.20
  const midCorridorZ = sec0EndZ - midCorridorWidth / 2 // -19.90
  const sec1StartZ = sec0EndZ - midCorridorWidth // -21.60
  const sec1EndZ = sec1StartZ - rearBays * bayLength // -29.40

  const rearWallZ = -33.2
  const wallHalfW = 18.0
  const ceilingY = 9.0 // 纯平洁净顶棚标高（零下方支架与吊杆）
  const dadoH = 1.8
  const frontLimitZ = 20.0
  const sideLen = frontLimitZ - rearWallZ
  const sideCenterZ = (frontLimitZ + rearWallZ) / 2

  // 方案 1（前检后运）：3 台 1.38x 大比例主角机台稳居前景岛台，3 个周转舱移至岛台后缘右后侧 (Z = 2.75)
  // AGV 全程在中景主干道 (Z = -1.80) 与岛台后方 (Z = 0.25 ~ 1.90) 作业，100% 留在默认画幅内
  const machineXs = [-4.95, -0.15, 4.65]
  const machineZ = 4.5
  const machineScale = 1.46
  const islandHeight = 0.055
  const binOffsetX = 2.4
  const dropZoneZ = 2.75
  const frontLaneZ = 0.25

  const sections = [
    { sectionIndex: 0, startZ: rackFrontZ, bays: frontBays },
    { sectionIndex: 1, startZ: sec1StartZ, bays: rearBays },
  ]

  // 横向对称排布：单左 + 4 宽过道 + 3 组背靠背双排 + 单右 = 8 排货架（总宽 ~25.76m）
  const doubleW = rackDepth * 2 + backGap
  const totalRackW = 4 * aisleWidth + 3 * doubleW + 2 * rackDepth
  let cursorX = -totalRackW / 2

  const rackRows = []
  const aisles = []

  rackRows.push({
    rowIndex: 0,
    rackId: 'R-01',
    centerX: cursorX + rackDepth / 2,
    aisleIndex: 0,
    side: 'left',
  })
  cursorX += rackDepth

  for (let a = 0; a < 4; a++) {
    const aisleX = Number((cursorX + aisleWidth / 2).toFixed(3))
    aisles.push({
      index: a,
      x: aisleX,
      zStart: rackFrontZ,
      zEnd: sec1EndZ,
      width: aisleWidth,
    })
    cursorX += aisleWidth

    if (a < 3) {
      const rRight = rackRows.length
      rackRows.push({
        rowIndex: rRight,
        rackId: `R-0${rRight + 1}`,
        centerX: cursorX + rackDepth / 2,
        aisleIndex: a,
        side: 'right',
      })
      cursorX += rackDepth + backGap
      const rLeft = rackRows.length
      rackRows.push({
        rowIndex: rLeft,
        rackId: `R-0${rLeft + 1}`,
        centerX: cursorX + rackDepth / 2,
        aisleIndex: a + 1,
        side: 'left',
      })
      cursorX += rackDepth
    } else {
      const rLast = rackRows.length
      rackRows.push({
        rowIndex: rLast,
        rackId: `R-0${rLast + 1}`,
        centerX: cursorX + rackDepth / 2,
        aisleIndex: a,
        side: 'right',
      })
      cursorX += rackDepth
    }
  }

  const machineZones = machineXs.map((x, idx) => ({
    id: `M${idx + 1}`,
    code: `0${idx + 1}`,
    x,
    y: 0,
    z: machineZ,
    width: 3.12,
    depth: 1.48,
  }))

  const dropZones = machineXs.map((x, idx) => ({
    id: `M${idx + 1}`,
    x: Number((x + binOffsetX).toFixed(3)),
    y: 0,
    z: dropZoneZ,
    width: 1.24,
    depth: 1.22,
  }))

  const group = new THREE.Group()
  group.name = 'SunlitFlatCeilingFactoryBackdrop'

  // -----------------------------------------------------------------------
  // 1. 清爽冷灰蓝哑光环氧地坪 (Draw Call #1)
  // -----------------------------------------------------------------------
  const floorBounds = {
    floorMinX: -wallHalfW - 0.5,
    floorMaxX: wallHalfW + 0.5,
    floorMinZ: rearWallZ - 0.5,
    floorMaxZ: frontLimitZ + 1.0,
  }
  const floorMaps = createSunnyEpoxyFloorMaps(
    THREE,
    { ...floorBounds, aisles, mainCorridorZ, midCorridorZ, dropZones, rackFrontZ, sec1EndZ },
    anisotropy,
  )

  const floorGeo = new THREE.PlaneGeometry(
    floorBounds.floorMaxX - floorBounds.floorMinX,
    floorBounds.floorMaxZ - floorBounds.floorMinZ,
  )
  floorGeo.rotateX(-Math.PI / 2)
  const floorMat = new THREE.MeshStandardMaterial({
    map: floorMaps.map,
    roughnessMap: floorMaps.roughnessMap,
    roughness: 0.88,
    metalness: 0.0,
    envMapIntensity: 0.3,
  })
  const floorMesh = new THREE.Mesh(floorGeo, floorMat)
  floorMesh.position.set(
    (floorBounds.floorMinX + floorBounds.floorMaxX) / 2,
    0,
    (floorBounds.floorMinZ + floorBounds.floorMaxZ) / 2,
  )
  floorMesh.receiveShadow = true
  group.add(floorMesh)

  // -----------------------------------------------------------------------
  // 2. 洁净浅冷灰混凝土墙裙 (#c5cfd9, Draw Call #2) & 晴空蓝压型彩钢上墙 (Draw Call #3)
  // -----------------------------------------------------------------------
  const dadoTex = createCleanDadoTexture(THREE, anisotropy)
  const dadoParts = []

  const dRear = makeTiledWallPlane(THREE, wallHalfW * 2, dadoH, 3.6, dadoH)
  dRear.translate(0, dadoH / 2, rearWallZ)
  dadoParts.push(dRear)

  const dLeft = makeTiledWallPlane(THREE, sideLen, dadoH, 3.6, dadoH)
  dLeft.rotateY(Math.PI / 2)
  dLeft.translate(-wallHalfW, dadoH / 2, sideCenterZ)
  dadoParts.push(dLeft)

  const dRight = makeTiledWallPlane(THREE, sideLen, dadoH, 3.6, dadoH)
  dRight.rotateY(-Math.PI / 2)
  dRight.translate(wallHalfW, dadoH / 2, sideCenterZ)
  dadoParts.push(dRight)

  const dadoGeo = mergeParts(THREE, mergeFn, dadoParts)
  const dadoMat = new THREE.MeshStandardMaterial({
    map: dadoTex,
    roughness: 0.84,
    metalness: 0.02,
  })
  const dadoMesh = new THREE.Mesh(dadoGeo, dadoMat)
  dadoMesh.receiveShadow = true
  group.add(dadoMesh)

  const upperH = ceilingY - dadoH
  const upperCY = dadoH + upperH / 2
  const wallMaps = createCleanCorrugatedWallMaps(THREE, anisotropy)

  const upperParts = []
  const uRear = makeTiledWallPlane(THREE, wallHalfW * 2, upperH, 2.5, 3.6)
  uRear.translate(0, upperCY, rearWallZ)
  upperParts.push(uRear)

  const uLeft = makeTiledWallPlane(THREE, sideLen, upperH, 2.5, 3.6)
  uLeft.rotateY(Math.PI / 2)
  uLeft.translate(-wallHalfW, upperCY, sideCenterZ)
  upperParts.push(uLeft)

  const uRight = makeTiledWallPlane(THREE, sideLen, upperH, 2.5, 3.6)
  uRight.rotateY(-Math.PI / 2)
  uRight.translate(wallHalfW, upperCY, sideCenterZ)
  upperParts.push(uRight)

  const upperWallGeo = mergeParts(THREE, mergeFn, upperParts)
  const defaultWallColor = '#cdd7e2'
  const upperWallMat = new THREE.MeshStandardMaterial({
    color: defaultWallColor,
    map: wallMaps.map,
    bumpMap: wallMaps.bumpMap,
    bumpScale: 0.022,
    roughness: 0.56,
    metalness: 0.12,
    envMapIntensity: 0.48,
  })
  const upperWallMesh = new THREE.Mesh(upperWallGeo, upperWallMat)
  group.add(upperWallMesh)

  // -----------------------------------------------------------------------
  // 3. 方案 A：完全纯平暖浅白洁净顶棚 (#f2f6fb, Draw Call #4)
  //    无桁架、无横梁、无吊杆，仅带大块干净建筑板缝纹理
  // -----------------------------------------------------------------------
  const flatCeilingTex = createCleanFlatCeilingTexture(THREE, anisotropy)

  const ceilingGeo = new THREE.PlaneGeometry(wallHalfW * 2 + 0.6, sideLen + 0.8)
  ceilingGeo.rotateX(Math.PI / 2)
  const ceilingMat = new THREE.MeshStandardMaterial({
    color: '#f2f6fb',
    map: flatCeilingTex,
    roughness: 0.68,
    metalness: 0.04,
    envMapIntensity: 0.52,
  })
  const ceilingMesh = new THREE.Mesh(ceilingGeo, ceilingMat)
  ceilingMesh.position.set(0, ceilingY, sideCenterZ)
  group.add(ceilingMesh)

  // -----------------------------------------------------------------------
  // 4. 极简建筑细节（壁柱、窗框、齐平天窗镶边、排风扇壳、防撞护脚、货架中灰连接件）
  //    合并为 1 个顶点色 Draw Call (#5) — 已彻底清除所有屋顶桁架、吊杆与远墙 X 拉杆
  // -----------------------------------------------------------------------
  const structParts = []
  const COL_PILASTER = '#dbe2ea' // 洁净浅银灰贴墙立柱
  const COL_CLEAN_WHITE = '#f5f8fc' // 纯净白窗框与齐平天窗镶边
  const COL_CONDUIT = '#c6d0db' // 轻盈浅灰墙面管线
  const COL_RACK_SLATE = '#8b9cad' // 货架顺色浅冷灰底板、挂片与侧斜撑
  const COL_TRIM_SILVER = '#dce4ed' // 墙裙极简银灰收口压条（去亮黄腰线）
  const COL_GUARD_SLATE = '#4a5c70' // 哑光深冷灰金属防撞柱/护脚主体
  const COL_GUARD_RING = '#8598ad' // 冷银灰金属反光环与顶帽

  // 墙裙顶部极简银灰收口压条（彻底去黄，呈现现代净室建筑线条）
  const trimSilverR = new THREE.BoxGeometry(wallHalfW * 2, 0.06, 0.11)
  trimSilverR.translate(0, dadoH + 0.03, rearWallZ + 0.055)
  structParts.push(paintVertexColor(THREE, trimSilverR, COL_TRIM_SILVER))
  const trimWhiteR = new THREE.BoxGeometry(wallHalfW * 2, 0.04, 0.09)
  trimWhiteR.translate(0, dadoH - 0.02, rearWallZ + 0.05)
  structParts.push(paintVertexColor(THREE, trimWhiteR, COL_CLEAN_WHITE))

  for (const sx of [-1, 1]) {
    const tyS = new THREE.BoxGeometry(0.11, 0.06, sideLen)
    tyS.translate(sx * (wallHalfW - 0.055), dadoH + 0.03, sideCenterZ)
    structParts.push(paintVertexColor(THREE, tyS, COL_TRIM_SILVER))
    const twS = new THREE.BoxGeometry(0.09, 0.04, sideLen)
    twS.translate(sx * (wallHalfW - 0.05), dadoH - 0.02, sideCenterZ)
    structParts.push(paintVertexColor(THREE, twS, COL_CLEAN_WHITE))
  }

  // 顶棚与蓝墙交界极简纯白阴角压条（让平顶与墙体收口利落干净）
  const crownR = new THREE.BoxGeometry(wallHalfW * 2, 0.1, 0.1)
  crownR.translate(0, ceilingY - 0.05, rearWallZ + 0.05)
  structParts.push(paintVertexColor(THREE, crownR, COL_CLEAN_WHITE))
  for (const sx of [-1, 1]) {
    const crownS = new THREE.BoxGeometry(0.1, 0.1, sideLen)
    crownS.translate(sx * (wallHalfW - 0.05), ceilingY - 0.05, sideCenterZ)
    structParts.push(paintVertexColor(THREE, crownS, COL_CLEAN_WHITE))
  }

  // 远墙与侧墙极简平直通顶建筑壁柱（恢复洁净晴空厂房后墙）
  const addCleanPilaster = (cx, cz, isSide = false) => {
    const w = isSide ? 0.22 : 0.34
    const d = isSide ? 0.34 : 0.22
    const col = new THREE.BoxGeometry(w, ceilingY, d)
    col.translate(cx, ceilingY / 2, cz)
    structParts.push(paintVertexColor(THREE, col, COL_PILASTER))
  }

  for (const cx of [-17.6, -12.6, -6.5, 0, 6.5, 12.6, 17.6]) {
    addCleanPilaster(cx, rearWallZ + 0.11, false)
  }
  for (const tz of [-23.0, -15.0, -7.0, 1.0, 9.0, 16.5]) {
    addCleanPilaster(-wallHalfW + 0.11, tz, true)
    addCleanPilaster(wallHalfW - 0.11, tz, true)
  }

  // 远墙与侧墙上部磨砂高窗采光带 (Y = 6.2m ~ 7.6m) 纯白窗框与竖梃
  const winH = 1.4
  const winY = 6.9
  const rearWinW = wallHalfW * 2 - 2.2

  for (const wy of [winY + winH / 2, winY - winH / 2]) {
    const frameR = new THREE.BoxGeometry(rearWinW + 0.22, 0.085, 0.11)
    frameR.translate(0, wy, rearWallZ + 0.07)
    structParts.push(paintVertexColor(THREE, frameR, COL_CLEAN_WHITE))
  }
  for (let mx = -16.0; mx <= 16.0; mx += 1.6) {
    const mullion = new THREE.BoxGeometry(0.05, winH, 0.09)
    mullion.translate(mx, winY, rearWallZ + 0.07)
    structParts.push(paintVertexColor(THREE, mullion, COL_CLEAN_WHITE))
  }

  for (const sx of [-1, 1]) {
    for (const wy of [winY + winH / 2, winY - winH / 2]) {
      const fS = new THREE.BoxGeometry(0.11, 0.085, sideLen - 6)
      fS.translate(sx * (wallHalfW - 0.07), wy, sideCenterZ)
      structParts.push(paintVertexColor(THREE, fS, COL_CLEAN_WHITE))
    }
    for (let mz = rearWallZ + 3.5; mz <= frontLimitZ - 3.5; mz += 2.4) {
      const sm = new THREE.BoxGeometry(0.09, winH, 0.05)
      sm.translate(sx * (wallHalfW - 0.07), winY, mz)
      structParts.push(paintVertexColor(THREE, sm, COL_CLEAN_WHITE))
    }
  }

  // 高窗上方简洁整齐的贴墙管线与桥架
  const tray = new THREE.BoxGeometry(wallHalfW * 2 - 1.2, 0.11, 0.2)
  tray.translate(0, 8.12, rearWallZ + 0.16)
  structParts.push(paintVertexColor(THREE, tray, COL_CONDUIT))
  for (const py of [7.9, 7.79]) {
    const pipe = new THREE.CylinderGeometry(0.036, 0.036, wallHalfW * 2 - 1.2, 8)
    pipe.rotateZ(Math.PI / 2)
    pipe.translate(0, py, rearWallZ + 0.14)
    structParts.push(paintVertexColor(THREE, pipe, COL_CLEAN_WHITE))
  }

  // 远墙 4 台对齐过道的圆形工业排风扇外壳 (Y = 5.30m)
  const fanCenterY = 5.3
  const fanPositions = aisles.map((a) => ({ x: a.x, y: fanCenterY, z: rearWallZ + 0.15 }))
  for (const fp of fanPositions) {
    const backDisc = new THREE.CylinderGeometry(0.49, 0.49, 0.04, 24)
    backDisc.rotateX(Math.PI / 2)
    backDisc.translate(fp.x, fp.y, rearWallZ + 0.055)
    structParts.push(paintVertexColor(THREE, backDisc, '#2e4a68'))

    const ringOuter = new THREE.TorusGeometry(0.52, 0.055, 10, 24)
    ringOuter.translate(fp.x, fp.y, fp.z + 0.035)
    structParts.push(paintVertexColor(THREE, ringOuter, COL_CLEAN_WHITE))

    const barH = new THREE.BoxGeometry(1.02, 0.02, 0.024)
    barH.translate(fp.x, fp.y, fp.z + 0.085)
    structParts.push(paintVertexColor(THREE, barH, COL_PILASTER))
    const barV = new THREE.BoxGeometry(0.02, 1.02, 0.024)
    barV.translate(fp.x, fp.y, fp.z + 0.085)
    structParts.push(paintVertexColor(THREE, barV, COL_PILASTER))
  }

  // 2 扇凹陷式浅灰工业滑升卷帘门外框 + 阳光黄/活力橘圆顶防撞柱
  const doorW = 4.25
  const doorH = 4.35
  const doorCentersX = [aisles[1].x, aisles[2].x]
  const doorAndSignGeos = []
  const ledItems = []

  for (const dx of doorCentersX) {
    const dGeo = new THREE.PlaneGeometry(doorW, doorH)
    const duv = dGeo.attributes.uv
    for (let i = 0; i < duv.count; i++) duv.setX(i, duv.getX(i) * 0.5)
    dGeo.translate(dx, doorH / 2, rearWallZ + 0.055)
    doorAndSignGeos.push(dGeo)

    const topF = new THREE.BoxGeometry(doorW + 0.34, 0.22, 0.28)
    topF.translate(dx, doorH + 0.11, rearWallZ + 0.14)
    structParts.push(paintVertexColor(THREE, topF, COL_CLEAN_WHITE))

    for (const sx of [-1, 1]) {
      const jamb = new THREE.BoxGeometry(0.17, doorH + 0.1, 0.28)
      jamb.translate(dx + sx * (doorW / 2 + 0.085), doorH / 2, rearWallZ + 0.14)
      structParts.push(paintVertexColor(THREE, jamb, COL_CLEAN_WHITE))

      const bx = dx + sx * (doorW / 2 + 0.35)
      const bz = rearWallZ + 0.46
      const postCyl = new THREE.CylinderGeometry(0.082, 0.082, 0.9, 12)
      postCyl.translate(bx, 0.45, bz)
      structParts.push(paintVertexColor(THREE, postCyl, COL_GUARD_SLATE))

      const band = new THREE.CylinderGeometry(0.086, 0.086, 0.18, 12)
      band.translate(bx, 0.66, bz)
      structParts.push(paintVertexColor(THREE, band, COL_GUARD_RING))

      const cap = new THREE.SphereGeometry(0.082, 12, 8)
      cap.translate(bx, 0.9, bz)
      structParts.push(paintVertexColor(THREE, cap, COL_GUARD_SLATE))
    }

    ledItems.push({
      x: dx + doorW / 2 + 0.25,
      y: doorH - 0.35,
      z: rearWallZ + 0.2,
      phase: dx > 0 ? 1.5 : 0.3,
      kind: 'amber',
    })
  }

  // -----------------------------------------------------------------------
  // 5. 齐平嵌入式采光天窗面板 + 齐平嵌入式线性 LED 灯带 + 高窗采光面 (Draw Call #6)
  //    完全平贴在 ceilingY 表面，零向下突出的吊杆或灯壳
  // -----------------------------------------------------------------------
  const emissiveParts = []
  const flushY = ceilingY - 0.008
  const trimH = 0.014
  const trimY = ceilingY - trimH / 2

  // 每条过道正上方布置 3 块齐平采光天窗（节律清晰、干净通透）
  const skylightZCenters = [-5.2, -14.6, -24.0]
  const skylightW = 1.72
  const skylightLen = 7.4
  const trimW = 0.065

  // 晴空蓝 -> 暖白柔和天窗渐变贴图（增强采光井通透感）
  const skyGradCanvas = document.createElement('canvas')
  skyGradCanvas.width = 128
  skyGradCanvas.height = 256
  const sgCtx = skyGradCanvas.getContext('2d')
  const sg = sgCtx.createLinearGradient(0, 0, 128, 256)
  sg.addColorStop(0.0, '#cfeaff')
  sg.addColorStop(0.45, '#eef8ff')
  sg.addColorStop(1.0, '#fffaf0')
  sgCtx.fillStyle = sg
  sgCtx.fillRect(0, 0, 128, 256)
  sgCtx.strokeStyle = 'rgba(116, 152, 188, 0.32)'
  sgCtx.lineWidth = 6
  sgCtx.strokeRect(3, 3, 122, 250)
  const skylightGradTex = new THREE.CanvasTexture(skyGradCanvas)
  skylightGradTex.colorSpace = THREE.SRGBColorSpace
  const skylightGradParts = []

  for (const aisle of aisles) {
    for (const sz of skylightZCenters) {
      // 齐平晴空渐变采光井面
      const skyPane = new THREE.PlaneGeometry(skylightW, skylightLen)
      skyPane.rotateX(Math.PI / 2)
      skyPane.translate(aisle.x, flushY, sz)
      skylightGradParts.push(skyPane)

      // 极薄纯白齐平四边框 + 中段细分隔条（高度仅 1.4cm，完全贴顶齐平）
      for (const sx of [-1, 1]) {
        const sideTrim = new THREE.BoxGeometry(trimW, trimH, skylightLen + trimW * 2)
        sideTrim.translate(aisle.x + sx * (skylightW / 2 + trimW / 2), trimY, sz)
        structParts.push(paintVertexColor(THREE, sideTrim, COL_CLEAN_WHITE))
      }
      for (const ez of [-1, 0, 1]) {
        const endTrim = new THREE.BoxGeometry(skylightW, trimH, ez === 0 ? 0.04 : trimW)
        endTrim.translate(aisle.x, trimY, sz + ez * (skylightLen / 2 + (ez === 0 ? 0 : trimW / 2)))
        structParts.push(paintVertexColor(THREE, endTrim, COL_CLEAN_WHITE))
      }

      // 天窗左右两侧伴随式极简齐平嵌入线性 LED 灯带（零吊杆、零突出）
      for (const side of [-1, 1]) {
        const ledX = aisle.x + side * (skylightW / 2 + 0.56)
        const ledStrip = new THREE.PlaneGeometry(0.11, skylightLen - 0.6)
        ledStrip.rotateX(Math.PI / 2)
        ledStrip.translate(ledX, flushY, sz)
        emissiveParts.push(paintVertexColor(THREE, ledStrip, '#fffdf5'))

        // 齐平白色灯槽边饰
        const ledTrim = new THREE.BoxGeometry(0.16, 0.008, skylightLen - 0.52)
        ledTrim.translate(ledX, ceilingY - 0.004, sz)
        structParts.push(paintVertexColor(THREE, ledTrim, COL_CLEAN_WHITE))
      }
    }
  }

  // 前方主通道正上方补 1 排横向齐平嵌入式线性 LED 灯带，提亮主通道
  for (const lx of [-11.5, -3.8, 3.8, 11.5]) {
    const mainStrip = new THREE.PlaneGeometry(5.6, 0.13)
    mainStrip.rotateX(Math.PI / 2)
    mainStrip.translate(lx, flushY, 3.8)
    emissiveParts.push(paintVertexColor(THREE, mainStrip, '#fffdf5'))

    const mainTrim = new THREE.BoxGeometry(5.68, 0.008, 0.18)
    mainTrim.translate(lx, ceilingY - 0.004, 3.8)
    structParts.push(paintVertexColor(THREE, mainTrim, COL_CLEAN_WHITE))
  }

  // 远墙与侧墙磨砂高窗采光玻璃
  const rearWin = new THREE.PlaneGeometry(rearWinW, winH)
  rearWin.translate(0, winY, rearWallZ + 0.05)
  emissiveParts.push(paintVertexColor(THREE, rearWin, '#eef8ff'))
  for (const sx of [-1, 1]) {
    const sWin = new THREE.PlaneGeometry(sideLen - 6, winH)
    sWin.rotateY(sx < 0 ? Math.PI / 2 : -Math.PI / 2)
    sWin.translate(sx * (wallHalfW - 0.05), winY, sideCenterZ)
    emissiveParts.push(paintVertexColor(THREE, sWin, '#dff1ff'))
  }

  const skylightGradGeo = mergeParts(THREE, mergeFn, skylightGradParts)
  const skylightGradMat = new THREE.MeshBasicMaterial({ map: skylightGradTex })
  const skylightGradMesh = new THREE.Mesh(skylightGradGeo, skylightGradMat)
  group.add(skylightGradMesh)

  const emissiveGeo = mergeParts(THREE, mergeFn, emissiveParts, true)
  const emissiveMat = new THREE.MeshBasicMaterial({ vertexColors: true })
  const emissiveMesh = new THREE.Mesh(emissiveGeo, emissiveMat)
  group.add(emissiveMesh)

  // -----------------------------------------------------------------------
  // 6. 构建珍珠浅白大跨平顶货架、松木托盘、85% 蜂蜜黄 + 15% 彩条/粉彩箱、敞口箱与分色轮廓线
  // -----------------------------------------------------------------------
  const whiteRackParts = [] // Draw Call #9: 珍珠浅白立柱、承载长梁与 3cm 凸起四周包边
  const roofDeckMatrices = [] // Draw Call #10: 浅白压型平顶封板
  const aoDecalMatrices = [] // Draw Call #8: 底部接触暗影贴片
  const palletMatrices = [] // Draw Call #11: 清爽松木欧标托盘
  const honeyBoxItems = [] // Draw Call #12: 85% 蜂蜜暖黄纸箱
  const brandedBoxItems = [] // Draw Call #13: 15% 奶油白彩条 & 浅天蓝/暖杏盒
  const openBoxItems = [] // Draw Call #14: ~10% 暖焦糖内腔敞口抽检箱

  const rackOutlineCoords = [] // Draw Call #15: 冷钢蓝货架细轮廓线 (#385a7c)
  const openOutlineCoords = [] // Draw Call #16: 暖焦糖棕敞口箱细轮廓线 (#8a5a32)
  const closedOutlineEntries = [] // Draw Call #17: 暖焦糖棕封闭箱动态轮廓线 (#8a5a32)

  const slots = []

  const postW = 0.092
  const halfD = rackDepth / 2 - postW / 2
  const beamH = 0.105
  const beamThick = 0.064
  const rimBeamH = 0.142
  const rimBeamThick = 0.072
  const palletH = 0.135

  // 85% 柔雅浅牛皮纸色盘（低饱和柔和过渡，保持清晰立体感同时不与前景皮带机抢戏）
  const honeyPalette = [
    new THREE.Color('#ceb592'),
    new THREE.Color('#d6c1a2'),
    new THREE.Color('#c5a881'),
    new THREE.Color('#dccab0'),
  ]

  // 15% 柔和浅灰蓝 / 米灰工业零件箱（去除纯白亮斑，退居后景层次）
  const brandedPalette = [
    new THREE.Color('#cfd8e2'),
    new THREE.Color('#d6dce3'),
    new THREE.Color('#d9d4ca'),
    new THREE.Color('#c2d3e2'),
    new THREE.Color('#dfd3c3'),
  ]

  const dummy = new THREE.Object3D()

  // 端头圆角蓝/橘编号牌 R-01 ~ R-08 + 左侧薄荷青呼吸状态灯
  rackRows.forEach((row, idx) => {
    const col = idx % 2
    const r = Math.floor(idx / 2)
    const sg = new THREE.BoxGeometry(0.96, 0.44, 0.042)
    const uv = sg.attributes.uv
    for (let i = 0; i < uv.count; i++) {
      const u = uv.getX(i)
      const v = uv.getY(i)
      uv.setXY(i, 0.5 + (col + u) * 0.25, 1 - (r + 1 - v) * 0.25)
    }
    sg.translate(row.centerX, rackHeight - 0.3, rackFrontZ + 0.072)
    doorAndSignGeos.push(sg)

    ledItems.push({
      x: row.centerX - 0.55,
      y: rackHeight - 0.3,
      z: rackFrontZ + 0.085,
      phase: idx * 0.65,
      kind: 'mint',
    })
  })

  // 遍历 8 排货架 × 2 段（3+2 宽跨）生成骨架与全部货位
  for (const row of rackRows) {
    const aisle = aisles[row.aisleIndex]
    const facingX = row.side === 'left' ? 1 : -1

    for (const sec of sections) {
      const secLen = sec.bays * bayLength
      const secCenterZ = sec.startZ - secLen / 2

      // 每段货架底部接触暗影贴片
      dummy.position.set(row.centerX, 0.007, secCenterZ)
      dummy.rotation.set(0, 0, 0)
      dummy.scale.set(rackDepth + 0.48, 1, secLen + 0.48)
      dummy.updateMatrix()
      aoDecalMatrices.push(dummy.matrix.clone())

      // 宽跨端框立柱（顶部在 4.40m 与顶梁齐平收口）
      for (let i = 0; i <= sec.bays; i++) {
        const zPos = sec.startZ - i * bayLength

        for (const sx of [-1, 1]) {
          const px = row.centerX + sx * halfD
          const post = new THREE.BoxGeometry(postW, rackHeight, postW)
          post.translate(px, rackHeight / 2, zPos)
          whiteRackParts.push(post)
          pushBoxEdges(rackOutlineCoords, px, rackHeight / 2, zPos, postW, rackHeight, postW, 0.003)

          // 中冷灰底座法兰板
          const plate = new THREE.BoxGeometry(0.19, 0.032, 0.17)
          plate.translate(px, 0.016, zPos)
          structParts.push(paintVertexColor(THREE, plate, COL_RACK_SLATE))

          // 中冷灰横梁挂片
          for (const cy of [levelHeight - 0.052, levelHeight * 2 - 0.052, rackHeight - 0.08]) {
            const clip = new THREE.BoxGeometry(0.114, 0.145, 0.14)
            clip.translate(px, cy, zPos)
            structParts.push(paintVertexColor(THREE, clip, COL_RACK_SLATE))
          }
        }

        // 中冷灰端框横撑与 Z 形斜撑
        const spanX = halfD * 2 - postW
        const stepY = (rackHeight - 0.46) / 3
        for (let k = 0; k <= 3; k++) {
          const y = 0.23 + k * stepY
          const hBar = new THREE.BoxGeometry(spanX, 0.034, 0.034)
          hBar.translate(row.centerX, y, zPos)
          structParts.push(paintVertexColor(THREE, hBar, COL_RACK_SLATE))

          if (k < 3) {
            const dLen = Math.hypot(spanX, stepY)
            const ang = Math.atan2(stepY, spanX) * (k % 2 === 0 ? 1 : -1)
            const diag = new THREE.BoxGeometry(dLen, 0.03, 0.03)
            diag.rotateZ(ang)
            diag.translate(row.centerX, y + stepY / 2, zPos)
            structParts.push(paintVertexColor(THREE, diag, COL_RACK_SLATE))
          }
        }

        // 过道入口哑光深冷灰金属防撞护脚（彻底退居背景，不与暖黄纸箱抢戏）
        if (i === 0 || i === sec.bays) {
          const gx = row.centerX + facingX * halfD
          const zDir = i === 0 ? 1 : -1
          const guardBase = new THREE.CylinderGeometry(0.115, 0.125, 0.36, 12)
          guardBase.translate(gx + facingX * 0.03, 0.18, zPos + zDir * 0.04)
          structParts.push(paintVertexColor(THREE, guardBase, COL_GUARD_SLATE))

          const guardStripe = new THREE.CylinderGeometry(0.12, 0.12, 0.09, 12)
          guardStripe.translate(gx + facingX * 0.03, 0.23, zPos + zDir * 0.04)
          structParts.push(paintVertexColor(THREE, guardStripe, COL_GUARD_RING))

          const guardCap = new THREE.SphereGeometry(0.115, 12, 8)
          guardCap.translate(gx + facingX * 0.03, 0.36, zPos + zDir * 0.04)
          structParts.push(paintVertexColor(THREE, guardCap, COL_GUARD_SLATE))
        }
      }

      // 3cm 凸起四周金属包边顶梁
      for (const endZ of [sec.startZ, sec.startZ - secLen]) {
        const rimEnd = new THREE.BoxGeometry(rackDepth, rimBeamH, rimBeamThick)
        rimEnd.translate(row.centerX, rackHeight - rimBeamH / 2, endZ)
        whiteRackParts.push(rimEnd)
      }
      for (const sx of [-1, 1]) {
        const rx = row.centerX + sx * (rackDepth / 2 - rimBeamThick / 2)
        const rimLong = new THREE.BoxGeometry(rimBeamThick, rimBeamH, secLen)
        rimLong.translate(rx, rackHeight - rimBeamH / 2, secCenterZ)
        whiteRackParts.push(rimLong)
      }

      // 平顶包边冷钢蓝细轮廓线
      pushBoxEdges(
        rackOutlineCoords,
        row.centerX,
        rackHeight - rimBeamH / 2,
        secCenterZ,
        rackDepth,
        rimBeamH,
        secLen + rimBeamThick,
        0.004,
      )
      pushBoxEdges(
        rackOutlineCoords,
        row.centerX,
        deckTopY + 0.004,
        secCenterZ,
        rackDepth - rimBeamThick * 2,
        0.004,
        secLen - rimBeamThick,
        0.002,
      )

      // 逐宽跨（3.9m）生成承载长横梁、压型平顶封板与 3 托盘货位
      for (let bay = 0; bay < sec.bays; bay++) {
        const bayCenterZ = sec.startZ - (bay + 0.5) * bayLength

        for (let lvl = 1; lvl < levels; lvl++) {
          const beamY = lvl * levelHeight - beamH / 2
          for (const sx of [-1, 1]) {
            const bx = row.centerX + sx * (rackDepth / 2 - beamThick / 2)
            const bGeo = new THREE.BoxGeometry(beamThick, beamH, bayLength - postW)
            bGeo.translate(bx, beamY, bayCenterZ)
            whiteRackParts.push(bGeo)
            pushBoxEdges(
              rackOutlineCoords,
              bx,
              beamY,
              bayCenterZ,
              beamThick,
              beamH,
              bayLength - postW,
              0.003,
            )
          }
        }

        // 凹陷 3cm 的浅白压型平顶封板
        dummy.position.set(row.centerX, deckTopY - 0.018, bayCenterZ)
        dummy.rotation.set(0, 0, 0)
        dummy.scale.set(1, 1, 1)
        dummy.updateMatrix()
        roofDeckMatrices.push(dummy.matrix.clone())

        const palletOffsets = [1.24, 0, -1.24]
        for (let lvl = 0; lvl < levels; lvl++) {
          const baseY = lvl * levelHeight
          const fillProb = lvl === 2 ? 0.82 : 0.88

          for (let pIdx = 0; pIdx < 3; pIdx++) {
            const slotZ = bayCenterZ + palletOffsets[pIdx]
            const globalBay = sec.sectionIndex === 0 ? bay : frontBays + bay
            const slotId = `${row.rackId}-B${globalBay + 1}-P${pIdx + 1}-L${lvl + 1}`
            const occupied = rand() < fillProb

            // 仅前 3 跨 1~2 层随机出现 ~10% 敞口抽检箱
            const canBeOpen = occupied && sec.sectionIndex === 0 && lvl <= 1
            const isOpen = canBeOpen && rand() < 0.145

            // 封闭箱按 85% 蜂蜜暖黄 + 15% 奶油白品牌彩条/粉彩盒混搭
            const isBranded = occupied && !isOpen && rand() < 0.15

            const slotRecord = {
              id: slotId,
              rackId: row.rackId,
              aisleIndex: row.aisleIndex,
              bay: globalBay,
              layer: lvl,
              palletY: Number(baseY.toFixed(3)),
              isOpen,
              occupied,
              boxPos: {
                x: Number(row.centerX.toFixed(3)),
                y: Number((baseY + palletH + 0.45).toFixed(3)),
                z: Number(slotZ.toFixed(3)),
              },
              pickStopPos: {
                x: aisle.x,
                y: 0,
                z: Number(slotZ.toFixed(3)),
                facingX: -facingX,
              },
            }

            if (occupied) {
              const palletYaw = (rand() - 0.5) * THREE.MathUtils.degToRad(1.8)
              dummy.position.set(row.centerX, baseY, slotZ)
              dummy.rotation.set(0, palletYaw, 0)
              dummy.scale.set(1, 1, 1)
              dummy.updateMatrix()
              const palletMatrix = dummy.matrix.clone()
              palletMatrices.push(palletMatrix)

              const pickHoneyColor = () => {
                const c = honeyPalette[Math.floor(rand() * honeyPalette.length)].clone()
                c.offsetHSL((rand() - 0.5) * 0.008, (rand() - 0.5) * 0.025, (rand() - 0.5) * 0.025)
                return c
              }
              const pickBrandedColor = () =>
                brandedPalette[Math.floor(rand() * brandedPalette.length)].clone()

              if (isOpen) {
                const boxW = 0.88 + rand() * 0.1
                const boxD = 0.86 + rand() * 0.1
                const boxH = 0.62 + rand() * 0.1
                const jitterYaw = (rand() - 0.5) * THREE.MathUtils.degToRad(3.2)
                const qTurn = Math.floor(rand() * 4) * (Math.PI / 2)
                const cy = baseY + palletH + boxH / 2

                dummy.position.set(
                  row.centerX + (rand() - 0.5) * 0.03,
                  cy,
                  slotZ + (rand() - 0.5) * 0.03,
                )
                dummy.rotation.set(0, qTurn + jitterYaw, 0)
                dummy.scale.set(boxW, boxH, boxD)
                dummy.updateMatrix()
                const m = dummy.matrix.clone()

                const tint = new THREE.Color('#ffffff').offsetHSL(0, 0, (rand() - 0.5) * 0.04)
                openBoxItems.push({ matrix: m, color: tint })
                slotRecord.boxPos.y = Number(cy.toFixed(3))
              } else {
                const targetPool = isBranded ? brandedBoxItems : honeyBoxItems
                const isSmallStack = rand() < 0.42

                if (!isSmallStack) {
                  const boxW = 0.92 + rand() * 0.12
                  const boxD = 0.9 + rand() * 0.12
                  const boxH = 0.78 + rand() * 0.18
                  const jitterYaw = (rand() - 0.5) * THREE.MathUtils.degToRad(3.0)
                  const ox = (rand() - 0.5) * 0.03
                  const oz = (rand() - 0.5) * 0.03
                  const ly = palletH + boxH / 2
                  const cy = baseY + ly

                  dummy.position.set(row.centerX + ox, cy, slotZ + oz)
                  dummy.rotation.set(0, jitterYaw, 0)
                  dummy.scale.set(boxW, boxH, boxD)
                  dummy.updateMatrix()
                  const m = dummy.matrix.clone()

                  const boxCol = isBranded ? pickBrandedColor() : pickHoneyColor()
                  targetPool.push({ matrix: m, color: boxCol })
                  closedOutlineEntries.push(m)

                  slotRecord.boxPos.y = Number(cy.toFixed(3))
                } else {
                  const subW = 0.45 + rand() * 0.04
                  const subD = 0.44 + rand() * 0.04
                  const subH = 0.4 + rand() * 0.05
                  const stackCol = isBranded ? pickBrandedColor() : pickHoneyColor()
                  const topLayers = rand() < 0.82 ? 2 : 1

                  for (let lyIdx = 0; lyIdx < topLayers; lyIdx++) {
                    for (const oxBase of [-0.255, 0.255]) {
                      for (const ozBase of [-0.245, 0.245]) {
                        if (lyIdx === 1 && rand() < 0.12) continue
                        const jitterYaw = (rand() - 0.5) * THREE.MathUtils.degToRad(2.8)
                        const ox = oxBase + (rand() - 0.5) * 0.014
                        const oz = ozBase + (rand() - 0.5) * 0.014
                        const ly = palletH + subH * (lyIdx + 0.5)
                        const cy = baseY + ly

                        dummy.position.set(row.centerX + ox, cy, slotZ + oz)
                        dummy.rotation.set(0, jitterYaw, 0)
                        dummy.scale.set(subW, subH, subD)
                        dummy.updateMatrix()
                        const m = dummy.matrix.clone()

                        const c = stackCol.clone()
                        if (!isBranded) c.offsetHSL(0, 0, (rand() - 0.5) * 0.02)

                        targetPool.push({ matrix: m, color: c })
                        closedOutlineEntries.push(m)
                      }
                    }
                  }
                  slotRecord.boxPos.y = Number((baseY + palletH + subH).toFixed(3))
                }
              }
            }

            slots.push(slotRecord)
          }
        }
      }
    }
  }

  // 合并建筑构件与货架中灰连接件 (Draw Call #5)
  const structGeo = mergeParts(THREE, mergeFn, structParts, true)
  const structMat = new THREE.MeshStandardMaterial({
    vertexColors: true,
    roughness: 0.48,
    metalness: 0.2,
    envMapIntensity: 0.55,
  })
  const structMesh = new THREE.Mesh(structGeo, structMat)
  structMesh.castShadow = false
  structMesh.receiveShadow = true
  group.add(structMesh)

  // 合并卷帘门 + 端头圆角标牌 R-01 ~ R-08 (Draw Call #7)
  const doorSignTex = createDoorAndSignAtlas(THREE, anisotropy)
  const doorSignGeo = mergeParts(THREE, mergeFn, doorAndSignGeos)
  const doorSignMat = new THREE.MeshStandardMaterial({
    map: doorSignTex,
    roughness: 0.44,
    metalness: 0.14,
    envMapIntensity: 0.58,
  })
  const doorSignMesh = new THREE.Mesh(doorSignGeo, doorSignMat)
  group.add(doorSignMesh)

  // 通用 InstancedMesh 挂载器
  const addInstanced = (geo, mat, matrices, colors = null, shadowOpts = {}) => {
    const mesh = new THREE.InstancedMesh(geo, mat, Math.max(1, matrices.length))
    for (let i = 0; i < matrices.length; i++) {
      mesh.setMatrixAt(i, matrices[i])
      if (colors) mesh.setColorAt(i, colors[i])
    }
    mesh.instanceMatrix.needsUpdate = true
    if (colors && mesh.instanceColor) mesh.instanceColor.needsUpdate = true
    mesh.castShadow = Boolean(shadowOpts.cast)
    mesh.receiveShadow = Boolean(shadowOpts.receive)
    mesh.frustumCulled = false
    group.add(mesh)
    return mesh
  }

  // 底部接触暗影 Fake AO (Draw Call #8)
  const aoTex = createContactShadowTexture(THREE)
  const aoGeo = new THREE.PlaneGeometry(1, 1)
  aoGeo.rotateX(-Math.PI / 2)
  const aoMat = new THREE.MeshBasicMaterial({
    map: aoTex,
    transparent: true,
    depthWrite: false,
    polygonOffset: true,
    polygonOffsetFactor: -1,
  })
  addInstanced(aoGeo, aoMat, aoDecalMatrices)

  // 建筑冷浅灰静电喷涂钢架主体 (#bcc7d3，退居背景不抢前景皮带机风头；永久关闭货架投射阴影)
  const whiteRackGeo = mergeParts(THREE, mergeFn, whiteRackParts)
  const whiteRackMat = new THREE.MeshStandardMaterial({
    color: '#bcc7d3',
    metalness: 0.18,
    roughness: 0.54,
    envMapIntensity: 0.42,
  })
  const whiteRackMesh = new THREE.Mesh(whiteRackGeo, whiteRackMat)
  whiteRackMesh.castShadow = false
  whiteRackMesh.receiveShadow = true
  group.add(whiteRackMesh)

  // 凹陷 3cm 的压型平顶封板 (#b6c3d0)
  const deckMaps = createCleanFlatDeckMaps(THREE, anisotropy)
  const deckGeo = new THREE.BoxGeometry(rackDepth - rimBeamThick * 1.8, 0.036, bayLength - 0.05)
  const deckMat = new THREE.MeshStandardMaterial({
    color: '#b6c3d0',
    map: deckMaps.map,
    bumpMap: deckMaps.bumpMap,
    bumpScale: 0.016,
    metalness: 0.18,
    roughness: 0.54,
    envMapIntensity: 0.42,
  })
  const roofDeckMesh = addInstanced(deckGeo, deckMat, roofDeckMatrices, null, {
    cast: false,
    receive: true,
  })

  // 浅暖松木欧标托盘
  const woodTex = createCleanPineWoodTexture(THREE, anisotropy)
  const palletGeo = buildEuroPalletGeometry(THREE, mergeFn, 1.12, 1.1, palletH)
  const palletMat = new THREE.MeshStandardMaterial({
    map: woodTex,
    roughness: 0.84,
    metalness: 0.0,
  })
  addInstanced(palletGeo, palletMat, palletMatrices, null, { cast: false, receive: true })

  // 85% 蜂蜜暖黄高质感瓦楞纸箱（带打包带、奶白胶带与彩色圆角物流标）
  const honeyAtlas = createHoneyCartonAtlas(THREE, anisotropy)
  const honeyGeo = buildAtlasCartonGeometry(THREE)
  const honeyMat = new THREE.MeshStandardMaterial({
    color: '#ffffff',
    map: honeyAtlas,
    roughness: 0.82,
    metalness: 0.0,
    envMapIntensity: 0.34,
  })
  const honeyCartonMesh = addInstanced(
    honeyGeo,
    honeyMat,
    honeyBoxItems.map((it) => it.matrix),
    honeyBoxItems.map((it) => it.color),
    { cast: false, receive: true },
  )

  // 15% 奶油白彩条品牌箱 & 浅蓝/暖杏零件盒
  const brandedAtlas = createBrandedCartonAtlas(THREE, anisotropy)
  const brandedGeo = buildAtlasCartonGeometry(THREE)
  const brandedMat = new THREE.MeshStandardMaterial({
    color: '#ffffff',
    map: brandedAtlas,
    roughness: 0.72,
    metalness: 0.02,
    envMapIntensity: 0.42,
  })
  const brandedCartonMesh = addInstanced(
    brandedGeo,
    brandedMat,
    brandedBoxItems.map((it) => it.matrix),
    brandedBoxItems.map((it) => it.color),
    { cast: false, receive: true },
  )

  // ~10% 暖焦糖内腔敞口抽检箱（内含橡胶皮带卷、泡沫隔板与彩色备件盒）
  const openCartonGeo = buildSunnyOpenCartonGeometry(THREE, mergeFn)
  const openCartonMat = new THREE.MeshStandardMaterial({
    vertexColors: true,
    roughness: 0.84,
    metalness: 0.02,
    envMapIntensity: 0.36,
  })
  const openCartonMesh = addInstanced(
    openCartonGeo,
    openCartonMat,
    openBoxItems.map((it) => it.matrix),
    openBoxItems.map((it) => it.color),
    { cast: false, receive: true },
  )

  // -----------------------------------------------------------------------
  // 7. 分色极细淡轮廓线系统（货架收轻至 0.13 降网格噪点，纸箱保持 0.22 立体锐利）
  // -----------------------------------------------------------------------
  const rackOutlineMat = new THREE.LineBasicMaterial({
    color: '#385a7c',
    transparent: true,
    opacity: 0.13,
    depthWrite: false,
  })
  const cartonOutlineMat = new THREE.LineBasicMaterial({
    color: '#8a5a32',
    transparent: true,
    opacity: 0.22,
    depthWrite: false,
  })

  const rackOutlineGeo = new THREE.BufferGeometry()
  rackOutlineGeo.setAttribute('position', new THREE.Float32BufferAttribute(rackOutlineCoords, 3))
  const rackOutlineMesh = new THREE.LineSegments(rackOutlineGeo, rackOutlineMat)
  rackOutlineMesh.frustumCulled = false
  group.add(rackOutlineMesh)

  const openOutlineTemplate = createOpenCartonOutlineTemplate(THREE)
  for (const item of openBoxItems) {
    appendTransformedSegments(THREE, openOutlineTemplate, item.matrix, openOutlineCoords)
  }
  const openOutlineGeo = new THREE.BufferGeometry()
  openOutlineGeo.setAttribute('position', new THREE.Float32BufferAttribute(openOutlineCoords, 3))
  const openOutlineMesh = new THREE.LineSegments(openOutlineGeo, cartonOutlineMat)
  openOutlineMesh.frustumCulled = false
  group.add(openOutlineMesh)

  const FLOATS_PER_BOX = 72
  const unitBoxTemplate = createUnitBoxEdgeTemplate(0.005)
  const closedOutlinePositions = new Float32Array(closedOutlineEntries.length * FLOATS_PER_BOX)

  for (let i = 0; i < closedOutlineEntries.length; i++) {
    appendTransformedSegments(
      THREE,
      unitBoxTemplate,
      closedOutlineEntries[i],
      closedOutlinePositions,
      i * FLOATS_PER_BOX,
    )
  }

  const closedOutlineGeo = new THREE.BufferGeometry()
  const closedOutlineAttr = new THREE.BufferAttribute(closedOutlinePositions, 3)
  closedOutlineGeo.setAttribute('position', closedOutlineAttr)
  const closedOutlineMesh = new THREE.LineSegments(closedOutlineGeo, cartonOutlineMat)
  closedOutlineMesh.frustumCulled = false
  group.add(closedOutlineMesh)

  // -----------------------------------------------------------------------
  // 8. 洁净环境微动画（4 台平滑旋转排风扇 + 门廊/端头低频呼吸状态指示灯）
  // -----------------------------------------------------------------------
  const fanBladesGeo = buildExhaustFanBladesGeometry(THREE, mergeFn, 0.45)
  const fanBladesMat = new THREE.MeshStandardMaterial({
    color: '#52708f',
    roughness: 0.42,
    metalness: 0.3,
  })
  const fanMesh = new THREE.InstancedMesh(fanBladesGeo, fanBladesMat, fanPositions.length)
  const fanStates = fanPositions.map((fp, i) => ({
    x: fp.x,
    y: fp.y,
    z: fp.z + 0.02,
    angle: i * 1.18,
    speed: [1.55, 1.84, 1.66, 1.98][i % 4],
  }))
  const updateFanMatrices = () => {
    for (let i = 0; i < fanStates.length; i++) {
      const f = fanStates[i]
      dummy.position.set(f.x, f.y, f.z)
      dummy.rotation.set(0, 0, f.angle)
      dummy.scale.set(1, 1, 1)
      dummy.updateMatrix()
      fanMesh.setMatrixAt(i, dummy.matrix)
    }
    fanMesh.instanceMatrix.needsUpdate = true
  }
  updateFanMatrices()
  fanMesh.frustumCulled = false
  group.add(fanMesh)

  // 8.4 低频呼吸薄荷青 / 暖琥珀状态指示灯 (Draw Call #21)
  const ledGeo = new THREE.SphereGeometry(0.042, 10, 10)
  const ledMat = new THREE.MeshBasicMaterial({ color: '#ffffff' })
  const ledMesh = new THREE.InstancedMesh(ledGeo, ledMat, ledItems.length)
  ledMesh.name = '环境指示灯'
  const mintBright = new THREE.Color('#38f2b8')
  const mintDim = new THREE.Color('#198268')
  const amberBright = new THREE.Color('#ffd154')
  const amberDim = new THREE.Color('#a86c1c')
  const tmpLedCol = new THREE.Color()

  for (let i = 0; i < ledItems.length; i++) {
    const lp = ledItems[i]
    dummy.position.set(lp.x, lp.y, lp.z)
    dummy.rotation.set(0, 0, 0)
    dummy.scale.set(1, 1.25, 0.72)
    dummy.updateMatrix()
    ledMesh.setMatrixAt(i, dummy.matrix)
    ledMesh.setColorAt(i, lp.kind === 'amber' ? amberBright : mintBright)
  }
  ledMesh.instanceMatrix.needsUpdate = true
  if (ledMesh.instanceColor) ledMesh.instanceColor.needsUpdate = true
  group.add(ledMesh)

  // -----------------------------------------------------------------------
  // 9. 对外标准接口与二期叉车无缝联动方法
  // -----------------------------------------------------------------------
  let elapsedTime = 0
  let ledUploadAccumulator = 0
  const LED_UPLOAD_INTERVAL_SECONDS = 0.05

  // 8.5 M1 / M2 / M3 上料位到达反馈光环（托盘放稳时柔和脉冲闪烁）
  const dropPulses = dropZones.map((dz) => {
    const outerW = dz.width + 0.14
    const outerD = dz.depth + 0.14
    const borderT = 0.085
    const ringParts = []

    const topB = new THREE.PlaneGeometry(outerW, borderT)
    topB.rotateX(-Math.PI / 2)
    topB.translate(0, 0, -outerD / 2 + borderT / 2)
    ringParts.push(topB)

    const botB = new THREE.PlaneGeometry(outerW, borderT)
    botB.rotateX(-Math.PI / 2)
    botB.translate(0, 0, outerD / 2 - borderT / 2)
    ringParts.push(botB)

    const leftB = new THREE.PlaneGeometry(borderT, outerD - borderT * 2)
    leftB.rotateX(-Math.PI / 2)
    leftB.translate(-outerW / 2 + borderT / 2, 0, 0)
    ringParts.push(leftB)

    const rightB = new THREE.PlaneGeometry(borderT, outerD - borderT * 2)
    rightB.rotateX(-Math.PI / 2)
    rightB.translate(outerW / 2 - borderT / 2, 0, 0)
    ringParts.push(rightB)

    const ringGeo = mergeParts(THREE, mergeFn, ringParts)
    const ringMat = new THREE.MeshBasicMaterial({
      color: '#38e8ff',
      transparent: true,
      opacity: 0,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    })
    const ringMesh = new THREE.Mesh(ringGeo, ringMat)
    ringMesh.position.set(dz.x, 0.018, dz.z)
    ringMesh.visible = false
    ringMesh.renderOrder = 2
    group.add(ringMesh)
    return { mesh: ringMesh, mat: ringMat, timer: 0, duration: 0.72 }
  })

  function triggerDropPulse(machineIndex, colorHex = '#38e8ff') {
    const p = dropPulses[machineIndex]
    if (!p) return
    p.mat.color.set(colorHex)
    p.timer = p.duration
    p.mesh.visible = true
  }

  function setWallColor(hex) {
    const c = new THREE.Color(hex)
    upperWallMat.color.copy(c)
    if (targetScene) {
      const airyFog = c.clone().lerp(new THREE.Color('#ebf0f5'), 0.58)
      if (targetScene.background && targetScene.background.isColor) {
        targetScene.background.copy(airyFog)
      }
      if (targetScene.fog) {
        targetScene.fog.color.copy(airyFog)
      }
    }
  }

  // 后景仓储货架、料箱与墙体永久不投射实时阴影（HIGH 模式同样保持洁净无杂影，依赖脚下 Fake AO 落地）
  function disableRackShadows() {
    structMesh.castShadow = false
    whiteRackMesh.castShadow = false
    roofDeckMesh.castShadow = false
    honeyCartonMesh.castShadow = false
    brandedCartonMesh.castShadow = false
    openCartonMesh.castShadow = false
  }

  /**
   * 每帧驱动环境微动画：4 台排风扇平稳旋转 + 状态指示灯低频呼吸
   */
  function update(delta) {
    const dt = Math.min(delta, 0.05)
    elapsedTime += dt

    for (let i = 0; i < fanStates.length; i++) {
      fanStates[i].angle = (fanStates[i].angle + fanStates[i].speed * dt) % (Math.PI * 2)
    }
    updateFanMatrices()

    // 低频呼吸指示灯按 20Hz 节流上传实例颜色，肉眼观感不变并减少每帧 GPU 缓冲上传。
    ledUploadAccumulator += dt
    if (ledUploadAccumulator >= LED_UPLOAD_INTERVAL_SECONDS) {
      ledUploadAccumulator %= LED_UPLOAD_INTERVAL_SECONDS
      for (let i = 0; i < ledItems.length; i++) {
        const lp = ledItems[i]
        const pulse = 0.5 + 0.5 * Math.sin(elapsedTime * 2.0 + lp.phase)
        if (lp.kind === 'amber') {
          tmpLedCol.copy(amberDim).lerp(amberBright, 0.25 + pulse * 0.75)
        } else {
          tmpLedCol.copy(mintDim).lerp(mintBright, 0.25 + pulse * 0.75)
        }
        ledMesh.setColorAt(i, tmpLedCol)
      }
      if (ledMesh.instanceColor) ledMesh.instanceColor.needsUpdate = true
    }

    for (let i = 0; i < dropPulses.length; i++) {
      const p = dropPulses[i]
      if (p.timer <= 0) continue
      p.timer = Math.max(0, p.timer - dt)
      const progress = 1 - p.timer / p.duration
      const fade = Math.sin(progress * Math.PI)
      const scale = 1.0 + progress * 0.14
      p.mesh.scale.set(scale, 1, scale)
      p.mat.opacity = fade * 0.8
      if (p.timer <= 0) {
        p.mesh.visible = false
        p.mesh.scale.set(1, 1, 1)
      }
    }
  }

  return {
    group,
    aisles,
    mainCorridorZ,
    machineZones,
    machineScale,
    islandHeight,
    dropZones,
    frontLaneZ,
    slots,
    palletH,
    triggerDropPulse,
    update,
    setWallColor,
    disableRackShadows,
    sharedAssets: {
      palletGeo,
      palletMat,
    },
  }
}

export function createSunnyFactoryEnvironment(THREE, renderer) {
  const pmrem = new THREE.PMREMGenerator(renderer)
  pmrem.compileEquirectangularShader()

  const envScene = new THREE.Scene()
  envScene.background = new THREE.Color('#dce5ef')

  const roomGeo = new THREE.BoxGeometry(38, 12, 46)
  const roomMats = [
    new THREE.MeshBasicMaterial({ color: '#cfd9e3', side: THREE.BackSide }), // 建筑浅雾灰侧墙反弹
    new THREE.MeshBasicMaterial({ color: '#cfd9e3', side: THREE.BackSide }),
    new THREE.MeshBasicMaterial({ color: '#f2f6fa', side: THREE.BackSide }), // 暖浅白纯平顶棚反弹
    new THREE.MeshBasicMaterial({ color: '#8d9baa', side: THREE.BackSide }), // 冷灰地坪反弹
    new THREE.MeshBasicMaterial({ color: '#d4dde7', side: THREE.BackSide }),
    new THREE.MeshBasicMaterial({ color: '#c8d3de', side: THREE.BackSide }),
  ]
  const room = new THREE.Mesh(roomGeo, roomMats)
  room.position.set(0, 5.5, -4)
  envScene.add(room)

  // 4 条平顶齐平天窗柔和反射光带
  const stripGeo = new THREE.PlaneGeometry(1.6, 30)
  stripGeo.rotateX(Math.PI / 2)
  const stripMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(2.1, 2.22, 2.38) })
  for (const sx of [-9.75, -3.25, 3.25, 9.75]) {
    const strip = new THREE.Mesh(stripGeo, stripMat)
    strip.position.set(sx, 11.2, -6)
    envScene.add(strip)
  }

  const winMat = new THREE.MeshBasicMaterial({ color: new THREE.Color(1.42, 1.64, 1.88) })
  const backWin = new THREE.Mesh(new THREE.PlaneGeometry(30, 2.0), winMat)
  backWin.position.set(0, 8.0, -26.5)
  envScene.add(backWin)

  const rt = pmrem.fromScene(envScene, 0.04)
  roomGeo.dispose()
  roomMats.forEach((m) => m.dispose())
  stripGeo.dispose()
  stripMat.dispose()
  backWin.geometry.dispose()
  winMat.dispose()
  pmrem.dispose()

  return rt
}
