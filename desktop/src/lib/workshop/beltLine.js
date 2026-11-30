import * as BufferGeometryUtils from 'three/addons/utils/BufferGeometryUtils.js'
import { mergeParts, paintVertexColor, pushBoxEdges } from './geometry.js'
import { createBeveledBox } from './beltGeometry.js'
import { createMachineMaterials } from './machineMaterials.js'
import { createBeltMachine } from './beltMachine.js'

export function createBeltMachineLine(THREE, backdrop, slots, maxAnisotropy = 8) {
  const mergeFn = BufferGeometryUtils.mergeGeometries
  let capacity = 3
  let shadowDirty = true
  const materials = createMachineMaterials()
  const machineScale = backdrop.machineScale
  const islandH = backdrop.islandHeight

  const group = new THREE.Group()
  group.name = 'BeltInspectionProductionLine'

  // 1. 一体式圆角深冷太空灰蓝悬浮智检岛台 + 三分段建筑氛围光带（彻底留白，零地面杂牌）
  // -----------------------------------------------------------------------
  const islandW = 14.3
  const islandD = 1.92
  const islandCenterX = 0.0
  const islandCenterZ = 4.38

  // 冷银灰哑光悬浮智检展台（稳托深石墨钛蓝灰主角机台，上下明暗反差干脆利落）
  const islandTopGeo = createBeveledBox(islandW, islandH, islandD, 0.24, 0.014)
  const islandTopMat = new THREE.MeshPhysicalMaterial({
    color: '#8fa4b8',
    roughness: 0.38,
    metalness: 0.32,
    clearcoat: 0.26,
    clearcoatRoughness: 0.24,
    envMapIntensity: 0.72,
  })
  const islandTopMesh = new THREE.Mesh(islandTopGeo, islandTopMat)
  islandTopMesh.position.set(islandCenterX, islandH / 2 + 0.014, islandCenterZ)
  islandTopMesh.castShadow = true
  islandTopMesh.receiveShadow = true
  group.add(islandTopMesh)

  // 岛台顶面极细亮冷银色金属内嵌饰条，增强旗舰级精密工业质感
  const islandRimGeo = createBeveledBox(islandW - 0.16, 0.008, islandD - 0.16, 0.2, 0.003)
  const islandRimMat = new THREE.MeshStandardMaterial({
    color: '#c8d7e6',
    roughness: 0.3,
    metalness: 0.64,
  })
  const islandRimMesh = new THREE.Mesh(islandRimGeo, islandRimMat)
  islandRimMesh.position.set(islandCenterX, islandH + 0.014, islandCenterZ)
  islandRimMesh.receiveShadow = true
  group.add(islandRimMesh)

  const islandPlinthGeo = new THREE.BoxGeometry(islandW - 0.36, 0.028, islandD - 0.26)
  const islandPlinthMat = new THREE.MeshStandardMaterial({
    color: '#162230',
    roughness: 0.7,
    metalness: 0.24,
  })
  const islandPlinth = new THREE.Mesh(islandPlinthGeo, islandPlinthMat)
  islandPlinth.position.set(islandCenterX, 0.014, islandCenterZ)
  group.add(islandPlinth)

  // 岛台底部投射到环氧地坪的柔和冰川青氛围溢光环
  const underGlowCanvas = document.createElement('canvas')
  underGlowCanvas.width = 256
  underGlowCanvas.height = 128
  const ugCtx = underGlowCanvas.getContext('2d')
  ugCtx.clearRect(0, 0, 256, 128)
  for (let step = 0; step < 14; step++) {
    const insetX = 8 + step * 1.8
    const insetY = 8 + step * 1.8
    const a = 0.028 * (1 - step / 15)
    ugCtx.strokeStyle = `rgba(56, 218, 255, ${a.toFixed(4)})`
    ugCtx.lineWidth = 6
    ugCtx.beginPath()
    ugCtx.roundRect(insetX, insetY, 256 - insetX * 2, 128 - insetY * 2, 18)
    ugCtx.stroke()
  }
  const underGlowTex = new THREE.CanvasTexture(underGlowCanvas)
  const underGlowMat = new THREE.MeshBasicMaterial({
    map: underGlowTex,
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
  })
  const underGlowGeo = new THREE.PlaneGeometry(islandW + 1.05, islandD + 0.95)
  underGlowGeo.rotateX(-Math.PI / 2)
  const underGlowMesh = new THREE.Mesh(underGlowGeo, underGlowMat)
  underGlowMesh.position.set(islandCenterX, 0.011, islandCenterZ)
  group.add(underGlowMesh)

  // 岛台后缘与侧缘极细冰川青氛围溢光条
  const glowStripParts = []
  const backGlow = new THREE.BoxGeometry(islandW - 0.44, 0.012, 0.022)
  backGlow.translate(islandCenterX, 0.022, islandCenterZ - islandD / 2 + 0.06)
  glowStripParts.push(backGlow)
  for (const sx of [-1, 1]) {
    const sideGlow = new THREE.BoxGeometry(0.022, 0.012, islandD - 0.44)
    sideGlow.translate(islandCenterX + sx * (islandW / 2 - 0.06), 0.022, islandCenterZ)
    glowStripParts.push(sideGlow)
  }
  const islandGlowGeo = mergeParts(THREE, mergeFn, glowStripParts)
  const islandGlowMat = new THREE.MeshBasicMaterial({ color: '#42e2ff' })
  const islandGlowMesh = new THREE.Mesh(islandGlowGeo, islandGlowMat)
  group.add(islandGlowMesh)

  // 岛台前缘 3 段独立建筑状态光带（M1 / M2 / M3 各自变色：正常冰川青 / 故障红 / 未配置灰）
  const islandFrontSegGeo = new THREE.BoxGeometry(4.18, 0.016, 0.028)
  const islandFrontSegMats = []

  for (let i = 0; i < backdrop.machineZones.length; i++) {
    const mz = backdrop.machineZones[i]
    const segMat = new THREE.MeshBasicMaterial({ color: '#42e4ff' })
    const segMesh = new THREE.Mesh(islandFrontSegGeo, segMat)
    segMesh.position.set(mz.x + 0.15, 0.026, islandCenterZ + islandD / 2 - 0.045)
    group.add(segMesh)
    islandFrontSegMats.push(segMat)
  }

  // 岛台 & 机台接触暗影贴图 (Fake AO)
  const softShadowCanvas = document.createElement('canvas')
  softShadowCanvas.width = softShadowCanvas.height = 128
  const ssCtx = softShadowCanvas.getContext('2d')
  const ssGrad = ssCtx.createRadialGradient(64, 64, 12, 64, 64, 62)
  ssGrad.addColorStop(0.0, 'rgba(20, 38, 62, 0.34)')
  ssGrad.addColorStop(0.62, 'rgba(20, 38, 62, 0.14)')
  ssGrad.addColorStop(1.0, 'rgba(20, 38, 62, 0.0)')
  ssCtx.fillStyle = ssGrad
  ssCtx.fillRect(0, 0, 128, 128)
  const contactShadowTex = new THREE.CanvasTexture(softShadowCanvas)
  const contactShadowMat = new THREE.MeshBasicMaterial({
    map: contactShadowTex,
    transparent: true,
    depthWrite: false,
  })

  const islandShadowGeo = new THREE.PlaneGeometry(islandW + 1.2, islandD + 1.0)
  islandShadowGeo.rotateX(-Math.PI / 2)
  const islandShadowMesh = new THREE.Mesh(islandShadowGeo, contactShadowMat)
  islandShadowMesh.position.set(islandCenterX, 0.008, islandCenterZ)
  group.add(islandShadowMesh)

  // -----------------------------------------------------------------------
  // 2. 货架同款「欧标松木托盘 + 敞口瓦楞纸箱 + 箱内可见叠放橡胶皮带」
  //    与后方货架料箱视觉 100% 统一；每扔进一条皮带，箱内实景多叠出一条橡胶皮带环
  // -----------------------------------------------------------------------
  const podPalletH = backdrop.palletH
  const podW = 0.9
  const podD = 0.88
  const podH = 0.5
  const wallT = 0.032

  // 复用货架同款欧标松木托盘几何与材质（放上货架后与邻位纸箱托盘完全一致）
  const sharedPalletGeo = backdrop.sharedAssets.palletGeo
  const sharedPalletMat = backdrop.sharedAssets.palletMat

  // 货架同源高质感蜂蜜暖黄敞口瓦楞纸箱（外壁 + 暖焦糖内腔 + 4 片自然外翻敞口折页 + 物流标贴）
  const cartonParts = []
  const COL_KRAFT_OUTER = '#ebb96d'
  const COL_KRAFT_FLAP = '#f3ca82'
  const COL_KRAFT_INNER = '#b87a3d'

  // 箱底内腔
  const boxBottom = new THREE.BoxGeometry(podW - wallT * 2, 0.028, podD - wallT * 2)
  boxBottom.translate(0, 0.014, 0)
  cartonParts.push(paintVertexColor(THREE, boxBottom, COL_KRAFT_INNER))

  // 四面瓦楞箱外壁
  const wallSpecs = [
    [wallT, podH, podD, -podW / 2 + wallT / 2, podH / 2, 0],
    [wallT, podH, podD, podW / 2 - wallT / 2, podH / 2, 0],
    [podW - wallT * 2, podH, wallT, 0, podH / 2, podD / 2 - wallT / 2],
    [podW - wallT * 2, podH, wallT, 0, podH / 2, -podD / 2 + wallT / 2],
  ]
  for (const [w, h, d, x, y, z] of wallSpecs) {
    const wg = new THREE.BoxGeometry(w, h, d)
    wg.translate(x, y, z)
    cartonParts.push(paintVertexColor(THREE, wg, COL_KRAFT_OUTER))
  }

  // 箱内壁暖深牛皮纸衬面，增强敞口立体纵深
  const innerSpecs = [
    [0.01, podH - 0.03, podD - wallT * 2 - 0.01, -podW / 2 + wallT + 0.005, podH / 2, 0],
    [0.01, podH - 0.03, podD - wallT * 2 - 0.01, podW / 2 - wallT - 0.005, podH / 2, 0],
    [podW - wallT * 2 - 0.01, podH - 0.03, 0.01, 0, podH / 2, podD / 2 - wallT - 0.005],
    [podW - wallT * 2 - 0.01, podH - 0.03, 0.01, 0, podH / 2, -podD / 2 + wallT + 0.005],
  ]
  for (const [w, h, d, x, y, z] of innerSpecs) {
    const ig = new THREE.BoxGeometry(w, h, d)
    ig.translate(x, y, z)
    cartonParts.push(paintVertexColor(THREE, ig, COL_KRAFT_INNER))
  }

  // 顶部 4 片自然向外微翻的敞口瓦楞折页（方便从全景一眼看出敞口结构与箱内皮带）
  const flapT = 0.02
  const flapSpecs = [
    { size: [flapT, 0.25, podD - 0.02], axis: 'z', deg: 68, pos: [-podW / 2 + flapT / 2, podH, 0] },
    { size: [flapT, 0.25, podD - 0.02], axis: 'z', deg: -62, pos: [podW / 2 - flapT / 2, podH, 0] },
    { size: [podW - 0.04, 0.21, flapT], axis: 'x', deg: 58, pos: [0, podH, podD / 2 - flapT / 2] },
    {
      size: [podW - 0.04, 0.21, flapT],
      axis: 'x',
      deg: -50,
      pos: [0, podH, -podD / 2 + flapT / 2],
    },
  ]
  for (const f of flapSpecs) {
    const fg = new THREE.BoxGeometry(f.size[0], f.size[1], f.size[2])
    fg.translate(0, f.size[1] / 2, 0)
    if (f.axis === 'z') fg.rotateZ(THREE.MathUtils.degToRad(f.deg))
    else fg.rotateX(THREE.MathUtils.degToRad(f.deg))
    fg.translate(f.pos[0], f.pos[1], f.pos[2])
    cartonParts.push(paintVertexColor(THREE, fg, COL_KRAFT_FLAP))
  }

  // 正面与侧面呼应货架箱体的白色物流贴纸 + 彩色分类条与浅蓝打包带
  const frontLabel = new THREE.BoxGeometry(0.26, 0.15, 0.006)
  frontLabel.translate(-0.22, podH * 0.68, podD / 2 + 0.004)
  cartonParts.push(paintVertexColor(THREE, frontLabel, '#ffffff'))
  const frontChip = new THREE.BoxGeometry(0.11, 0.028, 0.008)
  frontChip.translate(-0.27, podH * 0.76, podD / 2 + 0.005)
  cartonParts.push(paintVertexColor(THREE, frontChip, '#ff6b4a'))
  const frontStrap = new THREE.BoxGeometry(podW + 0.008, 0.022, podD + 0.008)
  frontStrap.translate(0, podH * 0.42, 0)
  cartonParts.push(paintVertexColor(THREE, frontStrap, '#54aef8'))

  const sideLabel = new THREE.BoxGeometry(0.006, 0.15, 0.26)
  sideLabel.translate(podW / 2 + 0.004, podH * 0.68, 0.18)
  cartonParts.push(paintVertexColor(THREE, sideLabel, '#ffffff'))
  const sideChip = new THREE.BoxGeometry(0.008, 0.028, 0.11)
  sideChip.translate(podW / 2 + 0.005, podH * 0.76, 0.22)
  cartonParts.push(paintVertexColor(THREE, sideChip, '#2ec492'))

  const podShellGeo = mergeParts(THREE, mergeFn, cartonParts, true)
  const podShellMat = new THREE.MeshStandardMaterial({
    vertexColors: true,
    roughness: 0.82,
    metalness: 0.0,
    envMapIntensity: 0.34,
  })

  const podOutlineCoords = []
  pushBoxEdges(podOutlineCoords, 0, podPalletH + podH / 2, 0, podW, podH, podD, 0.004)
  const podOutlineGeo = new THREE.BufferGeometry()
  podOutlineGeo.setAttribute('position', new THREE.Float32BufferAttribute(podOutlineCoords, 3))
  const podOutlineMat = new THREE.LineBasicMaterial({
    color: '#8a5a32',
    transparent: true,
    opacity: 0.22,
    depthWrite: false,
  })

  const podShadowGeo = new THREE.PlaneGeometry(1.42, 1.4)
  podShadowGeo.rotateX(-Math.PI / 2)

  // 抛物线飞行皮带 & 敞口纸箱内实景叠放的橡胶皮带环（共用几何与材质，零额外显存）
  const thrownBeltGeo = new THREE.TorusGeometry(0.28, 0.042, 10, 28)
  thrownBeltGeo.scale(1.24, 0.84, 1.45)
  const thrownBeltMat = new THREE.MeshStandardMaterial({
    color: '#202834',
    roughness: 0.72,
    metalness: 0.14,
  })

  const stackedBeltGeo = new THREE.TorusGeometry(0.265, 0.048, 10, 26)
  stackedBeltGeo.rotateX(Math.PI / 2)
  stackedBeltGeo.scale(1.12, 1.0, 0.94)

  // 箱内预置 6 层平滑叠放橡胶皮带，按 (count / capacity) 比例渐次填满至箱口不穿模
  const stackOffsets = [
    { x: -0.02, y: 0.08, z: 0.02, yaw: 0.18 },
    { x: 0.03, y: 0.145, z: -0.02, yaw: -0.32 },
    { x: -0.01, y: 0.21, z: 0.01, yaw: 0.48 },
    { x: 0.02, y: 0.275, z: 0.02, yaw: -0.58 },
    { x: -0.03, y: 0.34, z: -0.01, yaw: 0.28 },
    { x: 0.01, y: 0.405, z: 0.01, yaw: -0.18 },
  ]

  function createCollectionBinGroup() {
    const binRoot = new THREE.Group()

    const shadow = new THREE.Mesh(podShadowGeo, contactShadowMat)
    shadow.position.y = 0.009
    binRoot.add(shadow)

    const pallet = new THREE.Mesh(sharedPalletGeo, sharedPalletMat)
    pallet.scale.set(0.92, 1, 0.92)
    pallet.castShadow = true
    pallet.receiveShadow = true
    binRoot.add(pallet)

    const shell = new THREE.Mesh(podShellGeo, podShellMat)
    shell.position.y = podPalletH
    shell.castShadow = true
    shell.receiveShadow = true
    binRoot.add(shell)

    // 纸箱内部预置可叠放的橡胶皮带，随扔箱计数逐条显现
    const storedBelts = stackOffsets.map((cfg) => {
      const b = new THREE.Mesh(stackedBeltGeo, thrownBeltMat)
      b.position.set(cfg.x, podPalletH + cfg.y, cfg.z)
      b.rotation.y = cfg.yaw
      b.visible = false
      b.castShadow = true
      b.receiveShadow = true
      binRoot.add(b)
      return b
    })

    const outline = new THREE.LineSegments(podOutlineGeo, podOutlineMat)
    binRoot.add(outline)

    binRoot.userData.storedBelts = storedBelts
    return binRoot
  }

  const machineShadowGeo = new THREE.PlaneGeometry(4.32, 1.76)
  machineShadowGeo.rotateX(-Math.PI / 2)

  // 工位岛台平贴式深色定位衬垫与极细状态框线（零厚重感，从脚下托出三台主角领地）。
  const bayPadGeo = new THREE.PlaneGeometry(4.14, 1.56)
  bayPadGeo.rotateX(-Math.PI / 2)
  const bayPadMat = new THREE.MeshStandardMaterial({
    color: '#31465c',
    roughness: 0.48,
    metalness: 0.28,
  })
  const bayHalfW = 2.09
  const bayHalfD = 0.8
  const bayFrameGeo = new THREE.BufferGeometry()
  bayFrameGeo.setAttribute(
    'position',
    new THREE.Float32BufferAttribute(
      [
        -bayHalfW,
        0,
        -bayHalfD,
        bayHalfW,
        0,
        -bayHalfD,
        bayHalfW,
        0,
        bayHalfD,
        -bayHalfW,
        0,
        bayHalfD,
      ],
      3,
    ),
  )
  const bayFrameMats = []

  const stations = []
  const hits = []
  for (let i = 0; i < backdrop.machineZones.length; i++) {
    const mz = backdrop.machineZones[i]
    const dz = backdrop.dropZones[i]

    const bayCenterX = mz.x + 0.11 * machineScale
    const bayPad = new THREE.Mesh(bayPadGeo, bayPadMat)
    bayPad.position.set(bayCenterX, islandH + 0.017, mz.z)
    bayPad.receiveShadow = true
    group.add(bayPad)

    const bayFrameMat = new THREE.LineBasicMaterial({
      color: '#42e4ff',
      transparent: true,
      opacity: 0.52,
      depthWrite: false,
    })
    const bayFrame = new THREE.LineLoop(bayFrameGeo, bayFrameMat)
    bayFrame.position.set(bayCenterX, islandH + 0.02, mz.z)
    group.add(bayFrame)
    bayFrameMats.push(bayFrameMat)

    const machine = createBeltMachine(materials, slots[i], maxAnisotropy)
    machine.group.scale.setScalar(machineScale)
    machine.group.position.set(mz.x, islandH + 0.012, mz.z)
    machine.group.userData.machineIndex = i
    group.add(machine.group)

    // 不可见紧凑点击碰撞盒（覆盖整机与底座贯穿黑晶屏，确保点击任意机台 100% 精准唤出诊断卡）
    const hitBox = new THREE.Mesh(
      new THREE.BoxGeometry(4.1, 3.5, 1.75),
      new THREE.MeshBasicMaterial({ visible: false }),
    )
    hitBox.position.set(mz.x + 0.16, islandH + 1.75, mz.z)
    hitBox.userData.machineIndex = i
    group.add(hitBox)
    hits.push(hitBox)

    // 机座与岛台间的接触阴影
    const mShadow = new THREE.Mesh(machineShadowGeo, contactShadowMat)
    mShadow.position.set(mz.x + 0.11 * machineScale, islandH + 0.018, mz.z)
    group.add(mShadow)

    const station = {
      machine,
      slot: slots[i],
      binGroup: null,
      mz,
      dz,
      count: 0,
      flights: [],
      locked: 0,
      selected: false,
    }
    stations.push(station)
    placeEmptyBin(station)
  }

  function placeEmptyBin(st) {
    // 换机或改阈值时只清理工位上的旧箱与在途皮带，叉车上的箱子继续上架。
    st.binGroup?.removeFromParent()
    for (const flight of st.flights) flight.belt.removeFromParent()
    st.flights.length = 0
    st.count = 0
    st.binGroup = createCollectionBinGroup()
    st.binGroup.name = '收集箱 ' + st.slot.slotIndex
    st.binGroup.position.set(st.dz.x, 0, st.dz.z)
    st.binGroup.visible = st.slot.configured
    group.add(st.binGroup)
    shadowDirty = true
  }

  function stageOf(st) {
    return st.slot.stage === 'idle' && st.locked > 0 ? 'locked' : st.slot.stage
  }

  function syncSlots(slots) {
    for (const [index, st] of stations.entries()) {
      const changed = slots[index].machineId !== st.slot.machineId
      st.slot = slots[index]
      if (changed) {
        st.locked = 0
        placeEmptyBin(st)
      }
      if (st.machine.sync(st.slot, stageOf(st), st.selected)) shadowDirty = true
      const accentColor =
        st.slot.slotState === 'fault'
          ? '#ff353d'
          : st.slot.needsReview && st.slot.configured
            ? '#ffb84d'
            : st.slot.configured
              ? '#42e4ff'
              : '#647b8c'
      islandFrontSegMats[index].color.set(accentColor)
      bayFrameMats[index].color.set(accentColor)
      bayFrameMats[index].opacity = st.slot.configured ? 0.56 : 0.22
    }
  }

  function setCapacity(value) {
    capacity = value
    stations.forEach(placeEmptyBin)
  }

  function showCommit(index) {
    const st = stations[index]
    st.locked = 1.15
    st.machine.sync(st.slot, stageOf(st), st.selected)
    st.machine.sweep()

    // 在途皮带已占用本箱名额。满箱或缺箱时仅保留屏幕反馈。
    if (!st.binGroup || st.count + st.flights.length >= capacity) return
    const belt = new THREE.Mesh(thrownBeltGeo, thrownBeltMat)
    belt.name = '抛带 ' + st.slot.slotIndex
    belt.castShadow = true
    group.add(belt)
    st.flights.push({ belt, elapsed: 0, height: 1.18 + (st.flights.length % 3) * 0.14 })
    shadowDirty = true
  }

  function update(dt) {
    let dirty = shadowDirty
    shadowDirty = false
    for (const [index, st] of stations.entries()) {
      if (st.machine.update(dt, st.slot.extended, st.slot.scanning)) dirty = true
      if (st.locked > 0) {
        st.locked = Math.max(0, st.locked - dt)
        if (!st.locked) st.machine.sync(st.slot, stageOf(st), st.selected)
      }
      if (st.flights.length > 0) dirty = true
      for (let i = st.flights.length - 1; i >= 0; i--) {
        const flight = st.flights[i]
        flight.elapsed += dt
        const t = Math.min(1, flight.elapsed / 0.52)
        const startX = st.mz.x + 1.02 * machineScale
        const startY = islandH + 1.18 * machineScale
        const startZ = st.mz.z - 0.06
        flight.belt.position.set(
          startX + (st.dz.x - startX) * t,
          startY + (podPalletH + podH - 0.04 - startY) * t + flight.height * Math.sin(t * Math.PI),
          startZ + (st.dz.z - startZ) * t,
        )
        flight.belt.rotation.set(t * 6.6, t * 4.4, t * 5.7)
        flight.belt.scale.setScalar(1 - Math.max(0, (t - 0.82) / 0.18) * 0.44)
        if (t < 1) continue
        flight.belt.removeFromParent()
        st.flights.splice(i, 1)
        st.count++
        const layers = st.binGroup.userData.storedBelts
        const visible = Math.max(1, Math.round((layers.length * st.count) / capacity))
        layers.forEach((layer, index) => (layer.visible = index < visible))
        backdrop.triggerDropPulse(index)
      }
    }
    return dirty
  }

  function isBinFull(index) {
    const st = stations[index]
    return st.binGroup !== null && st.count >= capacity
  }

  function takeBin(index) {
    // 行车途中可能换机或改阈值，到位只搬当前满箱。
    if (!isBinFull(index)) return null
    const st = stations[index]
    const bin = st.binGroup
    bin.removeFromParent()
    bin.position.set(0, 0, 0)
    st.binGroup = null
    shadowDirty = true
    return bin
  }

  function refillBin(index) {
    const st = stations[index]
    if (!st.binGroup) placeEmptyBin(st)
  }

  function select(index) {
    stations.forEach((st, i) => {
      st.selected = i === index
      st.machine.sync(st.slot, stageOf(st), st.selected)
    })
  }

  function consumeShadowDirty() {
    const dirty = shadowDirty
    shadowDirty = false
    return dirty
  }

  return {
    group,
    hits,
    syncSlots,
    setCapacity,
    showCommit,
    update,
    consumeShadowDirty,
    isBinFull,
    takeBin,
    refillBin,
    select,
    sweep(index) {
      stations[index].machine.sweep()
    },
    resources: [thrownBeltGeo],
  }
}
