import * as BufferGeometryUtils from 'three/addons/utils/BufferGeometryUtils.js'
import {
  createBlueSpotTexture,
  createAgvShadowTexture,
  buildAgvForkliftModel,
} from './forkliftModel.js'

function normalizeAngle(rad) {
  let a = (rad + Math.PI) % (Math.PI * 2)
  if (a < 0) a += Math.PI * 2
  return a - Math.PI
}

/**
 * 圆弧平滑 2D 路径采样器（直线 + 切线对齐圆弧，零折角）
 */
function buildSmoothPath(rawPoints, defaultRadius = 1.35) {
  const dedup = []
  for (const p of rawPoints) {
    if (dedup.length === 0) {
      dedup.push({ x: p.x, z: p.z })
      continue
    }
    const prev = dedup[dedup.length - 1]
    if (Math.hypot(p.x - prev.x, p.z - prev.z) > 0.04) {
      dedup.push({ x: p.x, z: p.z })
    }
  }

  const pts = []
  for (let i = 0; i < dedup.length; i++) {
    if (i === 0 || i === dedup.length - 1) {
      pts.push(dedup[i])
      continue
    }
    const a = pts[pts.length - 1]
    const b = dedup[i]
    const c = dedup[i + 1]
    const v1x = b.x - a.x,
      v1z = b.z - a.z
    const v2x = c.x - b.x,
      v2z = c.z - b.z
    const l1 = Math.hypot(v1x, v1z)
    const l2 = Math.hypot(v2x, v2z)
    const cross = Math.abs((v1x * v2z - v1z * v2x) / (l1 * l2))
    if (cross > 0.02) pts.push(b)
  }

  const segments = []
  let totalLength = 0
  if (pts.length < 2) {
    return { segments, totalLength: 0, startYaw: 0, endYaw: 0 }
  }

  const addLine = (x0, z0, x1, z1) => {
    const len = Math.hypot(x1 - x0, z1 - z0)
    if (len < 0.01) return
    const yaw = Math.atan2(x1 - x0, z1 - z0)
    segments.push({ type: 'line', x0, z0, x1, z1, yaw, len, startS: totalLength })
    totalLength += len
  }

  const corners = []
  for (let i = 1; i < pts.length - 1; i++) {
    const p0 = pts[i - 1],
      p1 = pts[i],
      p2 = pts[i + 1]
    const d1 = Math.hypot(p1.x - p0.x, p1.z - p0.z)
    const d2 = Math.hypot(p2.x - p1.x, p2.z - p1.z)
    const u1x = (p1.x - p0.x) / d1,
      u1z = (p1.z - p0.z) / d1
    const u2x = (p2.x - p1.x) / d2,
      u2z = (p2.z - p1.z) / d2

    const dot = Math.max(-0.999, Math.min(0.999, u1x * u2x + u1z * u2z))
    const turnAngle = Math.acos(dot)
    if (turnAngle < 0.05) {
      corners.push(null)
      continue
    }
    const halfTan = Math.tan(turnAngle / 2)
    const maxTrim = Math.min(d1 * 0.44, d2 * 0.44)
    const trim = Math.min(defaultRadius * halfTan, maxTrim)
    const radius = trim / halfTan

    const txIn = p1.x - u1x * trim
    const tzIn = p1.z - u1z * trim
    const txOut = p1.x + u2x * trim
    const tzOut = p1.z + u2z * trim

    const cross = u1z * u2x - u1x * u2z
    const sign = cross >= 0 ? 1 : -1
    const nx = sign * u1z
    const nz = -sign * u1x
    const cx = txIn + nx * radius
    const cz = tzIn + nz * radius

    const startYaw = Math.atan2(u1x, u1z)
    const endYaw = Math.atan2(u2x, u2z)
    const deltaYaw = normalizeAngle(endYaw - startYaw)
    const arcLen = Math.abs(deltaYaw) * radius

    corners.push({
      txIn,
      tzIn,
      txOut,
      tzOut,
      cx,
      cz,
      radius,
      startAngle: Math.atan2(txIn - cx, tzIn - cz),
      deltaAngle: deltaYaw,
      startYaw,
      endYaw,
      arcLen,
      curvature: deltaYaw / Math.max(0.001, arcLen),
    })
  }

  let curX = pts[0].x
  let curZ = pts[0].z
  for (let i = 1; i < pts.length - 1; i++) {
    const c = corners[i - 1]
    if (!c) {
      addLine(curX, curZ, pts[i].x, pts[i].z)
      curX = pts[i].x
      curZ = pts[i].z
    } else {
      addLine(curX, curZ, c.txIn, c.tzIn)
      segments.push({
        type: 'arc',
        cx: c.cx,
        cz: c.cz,
        radius: c.radius,
        startAngle: c.startAngle,
        deltaAngle: c.deltaAngle,
        startYaw: c.startYaw,
        curvature: c.curvature,
        len: c.arcLen,
        startS: totalLength,
      })
      totalLength += c.arcLen
      curX = c.txOut
      curZ = c.tzOut
    }
  }
  addLine(curX, curZ, pts[pts.length - 1].x, pts[pts.length - 1].z)

  const sample = (s) => {
    const clamped = Math.max(0, Math.min(totalLength, s))
    let seg = segments[segments.length - 1]
    for (let i = 0; i < segments.length; i++) {
      if (clamped <= segments[i].startS + segments[i].len + 1e-6) {
        seg = segments[i]
        break
      }
    }
    const t = seg.len > 1e-5 ? Math.max(0, Math.min(1, (clamped - seg.startS) / seg.len)) : 1
    if (seg.type === 'line') {
      return {
        x: seg.x0 + (seg.x1 - seg.x0) * t,
        z: seg.z0 + (seg.z1 - seg.z0) * t,
        yaw: seg.yaw,
        curvature: 0,
      }
    }
    const ang = seg.startAngle + seg.deltaAngle * t
    return {
      x: seg.cx + Math.sin(ang) * seg.radius,
      z: seg.cz + Math.cos(ang) * seg.radius,
      yaw: normalizeAngle(seg.startYaw + seg.deltaAngle * t),
      curvature: seg.curvature,
    }
  }

  const startSample = sample(0)
  const endSample = sample(totalLength)
  return {
    segments,
    totalLength,
    startYaw: startSample.yaw,
    endYaw: endSample.yaw,
    sample,
  }
}

/**
 * 核心对外工厂函数：无人 AGV 满箱回收与货架上架闭环控制器
 */
export function createForkliftController(THREE, backdrop, { isBinFull, takeBin, refillBin }) {
  const mergeFn = BufferGeometryUtils.mergeGeometries
  const dropZones = backdrop.dropZones

  const config = {
    count: 2,
    cruiseSpeed: 3.9,
    approachSpeed: 1.36,
    turnSpeed: 3.0,
    liftSpeed: 1.96,
    safeCarryHeight: 0.15,
    pickInsertDist: 1.64,
    dropOffsetZ: 0.85,
    frontLaneZ: backdrop.frontLaneZ,
    laneNorthZ: backdrop.mainCorridorZ - 0.68, // AGV-01 专属北道 (Z = -2.48)
    laneSouthZ: backdrop.mainCorridorZ + 0.68, // AGV-02 专属南道 (Z = -1.12)
    recycleDelaySec: 12.0,
  }

  const group = new THREE.Group()
  group.name = 'UnmannedAgvForkliftSystem'

  const blueSpotTex = createBlueSpotTexture(THREE)
  const agvShadowTex = createAgvShadowTexture(THREE)
  const sharedMats = {
    bodyWhite: new THREE.MeshStandardMaterial({
      color: '#f4f8fc',
      roughness: 0.36,
      metalness: 0.16,
      envMapIntensity: 0.72,
    }),
    trimOrange: new THREE.MeshStandardMaterial({
      color: '#ff7d29',
      roughness: 0.38,
      metalness: 0.1,
      envMapIntensity: 0.56,
    }),
    chassisSlate: new THREE.MeshStandardMaterial({
      color: '#38485c',
      roughness: 0.52,
      metalness: 0.28,
      envMapIntensity: 0.52,
    }),
    mastSteel: new THREE.MeshStandardMaterial({
      color: '#46586e',
      roughness: 0.44,
      metalness: 0.38,
      envMapIntensity: 0.6,
    }),
    tireDark: new THREE.MeshStandardMaterial({
      color: '#232c37',
      roughness: 0.86,
      metalness: 0.04,
    }),
    lidarGlass: new THREE.MeshStandardMaterial({
      color: '#112233',
      roughness: 0.14,
      metalness: 0.45,
      transparent: true,
      opacity: 0.72,
    }),
  }

  const agvOutlineMat = new THREE.LineBasicMaterial({
    color: '#385a7c',
    transparent: true,
    opacity: 0.22,
    depthWrite: false,
  })
  const agvShadowMat = new THREE.MeshBasicMaterial({
    map: agvShadowTex,
    transparent: true,
    depthWrite: false,
  })

  // 地坪动态流动导航光轨纹理（冰川青空车赴命 / 暖琥珀满载上架，带方向性光箭脉动）
  const navFlowCanvas = document.createElement('canvas')
  navFlowCanvas.width = 256
  navFlowCanvas.height = 64
  const nfCtx = navFlowCanvas.getContext('2d')
  nfCtx.clearRect(0, 0, 256, 64)
  // 柔和底光带
  const nfBg = nfCtx.createLinearGradient(0, 0, 0, 64)
  nfBg.addColorStop(0.0, 'rgba(255, 255, 255, 0.0)')
  nfBg.addColorStop(0.25, 'rgba(255, 255, 255, 0.16)')
  nfBg.addColorStop(0.5, 'rgba(255, 255, 255, 0.30)')
  nfBg.addColorStop(0.75, 'rgba(255, 255, 255, 0.16)')
  nfBg.addColorStop(1.0, 'rgba(255, 255, 255, 0.0)')
  nfCtx.fillStyle = nfBg
  nfCtx.fillRect(0, 0, 256, 64)
  // 两组流动双折箭头光脉
  nfCtx.strokeStyle = 'rgba(255, 255, 255, 0.92)'
  nfCtx.lineWidth = 6
  nfCtx.lineCap = 'round'
  nfCtx.lineJoin = 'round'
  for (const cx of [64, 192]) {
    nfCtx.beginPath()
    nfCtx.moveTo(cx - 18, 16)
    nfCtx.lineTo(cx + 10, 32)
    nfCtx.lineTo(cx - 18, 48)
    nfCtx.stroke()
  }
  const NAV_RIBBON_STEPS = 72
  const NAV_HALF_W = 0.24
  function createNavRibbon() {
    const positions = new Float32Array((NAV_RIBBON_STEPS + 1) * 2 * 3)
    const uvs = new Float32Array((NAV_RIBBON_STEPS + 1) * 2 * 2)
    const indices = []
    for (let k = 0; k < NAV_RIBBON_STEPS; k++) {
      const v = k * 2
      indices.push(v, v + 1, v + 2, v + 1, v + 3, v + 2)
    }
    const geo = new THREE.BufferGeometry()
    geo.setAttribute('position', new THREE.BufferAttribute(positions, 3))
    geo.setAttribute('uv', new THREE.BufferAttribute(uvs, 2))
    geo.setIndex(indices)

    const tex = new THREE.CanvasTexture(navFlowCanvas)
    tex.wrapS = THREE.RepeatWrapping
    tex.colorSpace = THREE.SRGBColorSpace
    const mat = new THREE.MeshBasicMaterial({
      map: tex,
      color: '#38dcff',
      transparent: true,
      opacity: 0.0,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
      side: THREE.DoubleSide,
    })
    const mesh = new THREE.Mesh(geo, mat)
    mesh.visible = false
    mesh.frustumCulled = false
    mesh.renderOrder = 2
    group.add(mesh)
    return { mesh, geo, mat, tex, positions, uvs }
  }

  // 后区天然空货位池（优先前 3 跨 1~2 层，视野佳，供满箱回收上架）
  const emptyRackSlots = backdrop.slots.filter((s) => !s.occupied)
  const reservedRackSlotIds = new Set()
  const storedRackBins = []

  const LED_CYAN = new THREE.Color('#1cd8f5')
  const LED_AMBER = new THREE.Color('#ffaa22')
  const LED_AMBER_DIM = new THREE.Color('#8f4c08')

  // 固定双道 + 左右分区：AGV-01 专属北道与左半区(0/1 过道)，AGV-02 专属南道与右半区(2/3 过道)
  const dockPresets = [
    {
      x: backdrop.aisles[1].x,
      z: config.laneNorthZ,
      laneZ: config.laneNorthZ,
      yaw: Math.PI * 0.5,
      preferredAisles: [0, 1],
      pickupOrder: [0, 1, 2],
    },
    {
      x: backdrop.aisles[2].x,
      z: config.laneSouthZ,
      laneZ: config.laneSouthZ,
      yaw: -Math.PI * 0.5,
      preferredAisles: [2, 3],
      pickupOrder: [2, 1, 0],
    },
  ]

  const agvs = []
  for (let idx = 0; idx < config.count; idx++) {
    const ownBlueSpotMat = new THREE.MeshBasicMaterial({
      map: blueSpotTex,
      color: '#34c8ff',
      transparent: true,
      opacity: 0.22,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    })
    const model = buildAgvForkliftModel(
      THREE,
      mergeFn,
      sharedMats,
      agvOutlineMat,
      ownBlueSpotMat,
      agvShadowMat,
    )
    const dock = dockPresets[idx % dockPresets.length]
    model.root.position.set(dock.x, 0, dock.z)
    model.root.rotation.y = dock.yaw
    model.setForkHeight(config.safeCarryHeight)
    group.add(model.root)

    const navRibbon = createNavRibbon()
    agvs.push({
      index: idx,
      id: `AGV-0${idx + 1}`,
      model,
      navRibbon,
      dockX: dock.x,
      dockZ: dock.z,
      laneZ: dock.laneZ,
      dockYaw: dock.yaw,
      preferredAisles: dock.preferredAisles,
      pickupOrder: dock.pickupOrder,
      x: dock.x,
      z: dock.z,
      yaw: dock.yaw,
      forkY: config.safeCarryHeight,
      speed: 0,
      steerAngle: 0,
      state: 'STANDBY',
      ledMode: 'cruise',
      machineIndex: -1,
      targetSlot: null,
      carriedBin: null,
      path: null,
      pathS: 0,
      afterTurnState: null,
      targetYaw: dock.yaw,
      lineMove: null,
    })
  }

  let paused = false
  let elapsedTime = 0

  // 分区选货位：左车优先左半区 0/1 号过道，右车优先右半区 2/3 号过道，天然错开互不干扰
  function selectEmptyRackSlot(agv) {
    const available = emptyRackSlots.filter((s) => !reservedRackSlotIds.has(s.id))
    if (available.length === 0) return null

    const ownHalf = available.filter((s) => agv.preferredAisles.includes(s.aisleIndex))
    const zonePool = ownHalf.length > 0 ? ownHalf : available
    const prime = zonePool.filter((s) => s.bay <= 2 && s.layer <= 1)
    const pool = prime.length > 0 ? prime : zonePool
    return pool[Math.floor(Math.random() * pool.length)]
  }

  function startSmoothDrive(agv, waypoints, nextState, ledMode = 'cruise') {
    const path = buildSmoothPath(waypoints, 1.15)
    if (path.totalLength < 0.05) {
      agv.state = nextState
      if (nextState === 'STANDBY') agv.ledMode = 'cruise'
      return
    }
    agv.path = path
    agv.pathS = 0
    agv.speed = 0
    agv.nextAfterPath = nextState

    const yawDiff = Math.abs(normalizeAngle(path.startYaw - agv.yaw))
    if (yawDiff > 0.08) {
      agv.targetYaw = path.startYaw
      agv.afterTurnState = 'FOLLOW_PATH'
      agv.pathLedMode = ledMode
      agv.state = 'IN_PLACE_TURN'
      agv.ledMode = 'caution'
    } else {
      agv.state = 'FOLLOW_PATH'
      agv.ledMode = ledMode
    }
  }

  function startStraightMove(agv, toX, toZ, isReverse, nextState, ledMode) {
    const dist = Math.hypot(toX - agv.x, toZ - agv.z)
    agv.lineMove = {
      fromX: agv.x,
      fromZ: agv.z,
      toX,
      toZ,
      dist,
      traveled: 0,
      isReverse,
      nextState,
    }
    agv.state = 'STRAIGHT_MOVE'
    agv.ledMode = ledMode
  }

  // 只看工位当前满箱和两车取箱位置。认领后沿本车车道驶向岛台。
  function claimFullBin(agv) {
    const index = agv.pickupOrder.find(
      (slot) => isBinFull(slot) && !agvs.some((car) => car.machineIndex === slot),
    )
    if (index === undefined) return false
    agv.machineIndex = index
    const dz = dropZones[index]

    const laneZ = agv.laneZ
    const approachZ = config.frontLaneZ
    const waypoints = [{ x: agv.x, z: agv.z }]
    if (Math.abs(agv.z - laneZ) > 0.15) waypoints.push({ x: agv.x, z: laneZ })
    if (Math.abs(agv.x - dz.x) > 0.15) waypoints.push({ x: dz.x, z: laneZ })
    waypoints.push({ x: dz.x, z: approachZ })

    startSmoothDrive(agv, waypoints, 'ARRIVED_BIN_LANE', 'cruise')
    return true
  }

  function updateAgvNavRibbon(agv, dt) {
    const nr = agv.navRibbon
    const showRibbon =
      agv.path &&
      agv.path.totalLength > 0.25 &&
      (agv.state === 'FOLLOW_PATH' || agv.state === 'IN_PLACE_TURN') &&
      agv.nextAfterPath !== 'STANDBY'

    const targetOp = showRibbon ? 0.72 : 0.0
    nr.mat.opacity += (targetOp - nr.mat.opacity) * Math.min(1, dt * 8)
    if (nr.mat.opacity <= 0.015) {
      nr.mesh.visible = false
      return
    }
    nr.mesh.visible = true

    // 满载上架切暖琥珀流光，空车取箱用冰川青流光
    nr.mat.color.set(agv.carriedBin ? '#ffad33' : '#38e0ff')
    nr.tex.offset.x = (nr.tex.offset.x - dt * 2.4) % 1

    if (!showRibbon) return
    const startS = Math.min(agv.path.totalLength, agv.pathS + 0.55)
    const endS = agv.path.totalLength
    const span = Math.max(0.01, endS - startS)
    const pos = nr.positions
    const uv = nr.uvs

    for (let k = 0; k <= NAV_RIBBON_STEPS; k++) {
      const t = k / NAV_RIBBON_STEPS
      const s = startS + span * t
      const sample = agv.path.sample(s)
      const nx = Math.cos(sample.yaw) * NAV_HALF_W
      const nz = -Math.sin(sample.yaw) * NAV_HALF_W
      const pIdx = k * 6
      pos[pIdx] = sample.x - nx
      pos[pIdx + 1] = 0.024
      pos[pIdx + 2] = sample.z - nz
      pos[pIdx + 3] = sample.x + nx
      pos[pIdx + 4] = 0.024
      pos[pIdx + 5] = sample.z + nz

      const u = (s - startS) * 0.78
      const uIdx = k * 4
      uv[uIdx] = u
      uv[uIdx + 1] = 0
      uv[uIdx + 2] = u
      uv[uIdx + 3] = 1
    }
    nr.geo.attributes.position.needsUpdate = true
    nr.geo.attributes.uv.needsUpdate = true
  }

  function updateAgvWheelsAndVisuals(agv, dt, linearVel, targetSteer, isReverse) {
    const m = agv.model
    updateAgvNavRibbon(agv, dt)
    m.lidarRotor.rotation.y = (m.lidarRotor.rotation.y + 6.2 * dt) % (Math.PI * 2)

    const dir = isReverse ? -1 : 1
    m.frontWheelL.rotation.x += (linearVel * dt * dir) / 0.135
    m.frontWheelR.rotation.x += (linearVel * dt * dir) / 0.135
    m.rearWheel.rotation.x += (linearVel * dt * dir) / 0.155

    const nextSteer = agv.steerAngle + (targetSteer - agv.steerAngle) * Math.min(1, dt * 10)
    agv.steerAngle = Math.abs(targetSteer - nextSteer) < 0.001 ? targetSteer : nextSteer
    m.rearSteerPivot.rotation.y = agv.steerAngle

    if (agv.ledMode === 'cruise') {
      m.statusLedMat.color.copy(LED_CYAN)
    } else if (agv.ledMode === 'work') {
      m.statusLedMat.color.copy(LED_AMBER)
    } else {
      const blink = 0.5 + 0.5 * Math.sin(elapsedTime * 7.5 + agv.index * 1.4)
      m.statusLedMat.color.copy(LED_AMBER_DIM).lerp(LED_AMBER, blink)
    }

    const spotTargetZ = isReverse ? -2.05 : 2.1
    m.blueSpotMesh.position.z += (spotTargetZ - m.blueSpotMesh.position.z) * Math.min(1, dt * 8)
    const movingFactor = Math.min(1, Math.abs(linearVel) / 0.35)
    m.blueSpotMat.opacity = 0.14 + movingFactor * 0.54

    m.root.position.set(agv.x, 0, agv.z)
    m.root.rotation.y = agv.yaw
  }

  function stepAgvStateMachine(agv, dt) {
    const prevX = agv.x
    const prevZ = agv.z
    const prevYaw = agv.yaw
    const prevForkY = agv.forkY
    const prevCarried = agv.carriedBin
    const prevSteer = agv.steerAngle
    let linearVel = 0
    let targetSteer = 0
    let isReverse = false

    switch (agv.state) {
      case 'STANDBY': {
        const yawDiff = normalizeAngle(agv.dockYaw - agv.yaw)
        if (Math.abs(yawDiff) > 0.02) {
          const step = Math.min(Math.abs(yawDiff), config.turnSpeed * dt)
          agv.yaw = normalizeAngle(agv.yaw + Math.sign(yawDiff) * step)
        }
        claimFullBin(agv)
        break
      }

      case 'IN_PLACE_TURN': {
        const diff = normalizeAngle(agv.targetYaw - agv.yaw)
        const absDiff = Math.abs(diff)
        const omega = Math.min(config.turnSpeed, Math.max(0.64, absDiff * 5.2))
        const step = Math.min(absDiff, omega * dt)
        agv.yaw = normalizeAngle(agv.yaw + Math.sign(diff) * step)
        targetSteer = Math.sign(diff) * 0.72
        linearVel = omega * 0.42

        if (absDiff - step <= 0.008) {
          agv.yaw = agv.targetYaw
          agv.state = agv.afterTurnState
          if (agv.state === 'FOLLOW_PATH') {
            agv.ledMode = agv.pathLedMode || 'cruise'
          }
        }
        break
      }

      case 'FOLLOW_PATH': {
        const path = agv.path
        const remaining = Math.max(0, path.totalLength - agv.pathS)
        const curSample = path.sample(agv.pathS)

        const curveCap =
          Math.abs(curSample.curvature) > 0.12 ? config.cruiseSpeed * 0.72 : config.cruiseSpeed
        const decel = 4.4
        const accel = 4.8
        const brakeSpeed = Math.sqrt(Math.max(0, 2 * decel * remaining))
        const desiredSpeed = Math.min(curveCap, Math.max(0.32, brakeSpeed))

        if (agv.speed < desiredSpeed) {
          agv.speed = Math.min(desiredSpeed, agv.speed + accel * dt)
        } else {
          agv.speed = Math.max(desiredSpeed, agv.speed - decel * 1.4 * dt)
        }

        agv.pathS = Math.min(path.totalLength, agv.pathS + agv.speed * dt)
        const s = path.sample(agv.pathS)
        agv.x = s.x
        agv.z = s.z
        agv.yaw = s.yaw
        linearVel = agv.speed
        targetSteer = Math.max(-0.68, Math.min(0.68, -Math.atan(0.84 * s.curvature) * 1.2))

        if (agv.pathS >= path.totalLength - 0.015) {
          const end = path.sample(path.totalLength)
          agv.x = end.x
          agv.z = end.z
          agv.yaw = end.yaw
          agv.speed = 0
          agv.state = agv.nextAfterPath
          if (agv.state === 'STANDBY') {
            agv.ledMode = 'cruise'
          }
        }
        break
      }

      case 'STRAIGHT_MOVE': {
        const lm = agv.lineMove
        isReverse = lm.isReverse
        const remaining = Math.max(0, lm.dist - lm.traveled)
        const progress = lm.dist > 1e-4 ? lm.traveled / lm.dist : 1
        const ramp = Math.sin(Math.min(1, Math.max(0.06, progress)) * Math.PI)
        const v = Math.max(0.32, config.approachSpeed * (0.35 + 0.65 * ramp))
        const step = Math.min(remaining, v * dt)
        lm.traveled += step
        const t = lm.dist > 1e-4 ? lm.traveled / lm.dist : 1
        agv.x = lm.fromX + (lm.toX - lm.fromX) * t
        agv.z = lm.fromZ + (lm.toZ - lm.fromZ) * t
        linearVel = v

        if (remaining - step <= 0.004) {
          agv.x = lm.toX
          agv.z = lm.toZ
          agv.state = lm.nextState
        }
        break
      }

      // --- 岛台后缘集料舱取箱流程 ---
      case 'ARRIVED_BIN_LANE': {
        const yawErr = Math.abs(normalizeAngle(0 - agv.yaw))
        if (yawErr <= 0.04) {
          agv.yaw = 0
          agv.state = 'LOWER_FOR_PICKUP'
        } else {
          agv.targetYaw = 0
          agv.afterTurnState = 'LOWER_FOR_PICKUP'
          agv.state = 'IN_PLACE_TURN'
          agv.ledMode = 'caution'
        }
        break
      }

      case 'LOWER_FOR_PICKUP': {
        const diff = 0 - agv.forkY
        if (Math.abs(diff) <= 0.006) {
          agv.forkY = 0
          agv.model.setForkHeight(0)
          const dz = dropZones[agv.machineIndex]
          startStraightMove(agv, dz.x, dz.z - config.dropOffsetZ, false, 'ATTACH_FULL_BIN', 'work')
        } else {
          agv.forkY += Math.sign(diff) * Math.min(Math.abs(diff), config.liftSpeed * dt)
          agv.model.setForkHeight(agv.forkY)
        }
        break
      }

      case 'ATTACH_FULL_BIN': {
        const binGroup = takeBin(agv.machineIndex)
        if (!binGroup) {
          agv.state = 'RETURN_TO_MAIN'
          break
        }
        agv.model.cargoMount.add(binGroup)
        agv.carriedBin = binGroup
        agv.state = 'LIFT_CARRY_HEIGHT'
        agv.ledMode = 'work'
        break
      }

      case 'LIFT_CARRY_HEIGHT': {
        const diff = config.safeCarryHeight - agv.forkY
        if (Math.abs(diff) <= 0.006) {
          agv.forkY = config.safeCarryHeight
          agv.model.setForkHeight(agv.forkY)
          const dz = dropZones[agv.machineIndex]
          startStraightMove(agv, dz.x, config.frontLaneZ, true, 'ROUTE_TO_EMPTY_RACK', 'caution')
        } else {
          agv.forkY += Math.sign(diff) * Math.min(Math.abs(diff), config.liftSpeed * 0.8 * dt)
          agv.model.setForkHeight(agv.forkY)
        }
        break
      }

      // --- 沿本车固定车道返回分区货架空位上架流程 ---
      case 'ROUTE_TO_EMPTY_RACK': {
        refillBin(agv.machineIndex)
        agv.machineIndex = -1

        const slot = selectEmptyRackSlot(agv)
        if (!slot) {
          if (agv.carriedBin) {
            agv.model.cargoMount.remove(agv.carriedBin)
            agv.carriedBin = null
          }
          agv.state = 'RETURN_TO_MAIN'
          break
        }

        reservedRackSlotIds.add(slot.id)
        agv.targetSlot = slot

        const laneZ = agv.laneZ
        const waypoints = [
          { x: agv.x, z: agv.z },
          { x: agv.x, z: laneZ },
          { x: slot.pickStopPos.x, z: laneZ },
          { x: slot.pickStopPos.x, z: slot.pickStopPos.z },
        ]

        startSmoothDrive(agv, waypoints, 'TURN_TO_RACK_PUTAWAY', 'cruise')
        break
      }

      case 'TURN_TO_RACK_PUTAWAY': {
        const facingX = agv.targetSlot.pickStopPos.facingX
        agv.targetYaw = Math.atan2(facingX, 0)
        agv.afterTurnState = 'LIFT_FOR_PUTAWAY'
        agv.state = 'IN_PLACE_TURN'
        agv.ledMode = 'caution'
        break
      }

      case 'LIFT_FOR_PUTAWAY': {
        const targetH = agv.targetSlot.palletY + 0.13
        agv.ledMode = 'work'
        const diff = targetH - agv.forkY
        if (Math.abs(diff) <= 0.008) {
          agv.forkY = targetH
          agv.model.setForkHeight(agv.forkY)
          const facingX = agv.targetSlot.pickStopPos.facingX
          startStraightMove(
            agv,
            agv.targetSlot.pickStopPos.x + facingX * config.pickInsertDist,
            agv.targetSlot.pickStopPos.z,
            false,
            'LOWER_PUTAWAY',
            'work',
          )
        } else {
          agv.forkY += Math.sign(diff) * Math.min(Math.abs(diff), config.liftSpeed * dt)
          agv.model.setForkHeight(agv.forkY)
        }
        break
      }

      case 'LOWER_PUTAWAY': {
        const targetH = agv.targetSlot.palletY
        const diff = targetH - agv.forkY
        if (Math.abs(diff) <= 0.006) {
          agv.forkY = targetH
          agv.model.setForkHeight(agv.forkY)

          if (agv.carriedBin) {
            agv.model.cargoMount.remove(agv.carriedBin)
            agv.carriedBin.position.set(
              agv.targetSlot.boxPos.x,
              agv.targetSlot.palletY,
              agv.targetSlot.boxPos.z,
            )
            agv.carriedBin.rotation.y = 0
            group.add(agv.carriedBin)

            storedRackBins.push({
              binGroup: agv.carriedBin,
              slot: agv.targetSlot,
              timer: config.recycleDelaySec,
              fade: 0,
            })
            agv.carriedBin = null
          }

          startStraightMove(
            agv,
            agv.targetSlot.pickStopPos.x,
            agv.targetSlot.pickStopPos.z,
            true,
            'LOWER_EMPTY_MAST',
            'caution',
          )
        } else {
          agv.forkY += Math.sign(diff) * Math.min(Math.abs(diff), config.liftSpeed * 0.72 * dt)
          agv.model.setForkHeight(agv.forkY)
        }
        break
      }

      case 'LOWER_EMPTY_MAST': {
        agv.ledMode = 'work'
        const diff = config.safeCarryHeight - agv.forkY
        if (Math.abs(diff) <= 0.008) {
          agv.forkY = config.safeCarryHeight
          agv.model.setForkHeight(agv.forkY)
          agv.state = 'RETURN_TO_MAIN'
        } else {
          agv.forkY += Math.sign(diff) * Math.min(Math.abs(diff), config.liftSpeed * dt)
          agv.model.setForkHeight(agv.forkY)
        }
        break
      }

      case 'RETURN_TO_MAIN': {
        const aisleX = agv.targetSlot ? agv.targetSlot.pickStopPos.x : agv.x
        agv.targetSlot = null
        agv.machineIndex = -1

        if (claimFullBin(agv)) break

        const waypoints = [
          { x: agv.x, z: agv.z },
          { x: aisleX, z: agv.laneZ },
          { x: agv.dockX, z: agv.dockZ },
        ]
        startSmoothDrive(agv, waypoints, 'STANDBY', 'cruise')
        break
      }
    }

    updateAgvWheelsAndVisuals(agv, dt, linearVel, targetSteer, isReverse)
    return (
      agv.x !== prevX ||
      agv.z !== prevZ ||
      agv.yaw !== prevYaw ||
      agv.forkY !== prevForkY ||
      agv.carriedBin !== prevCarried ||
      agv.steerAngle !== prevSteer
    )
  }

  // 后台静默释放已上架满箱，保持 24 小时永动空位充裕
  function updateStoredRackBins(dt) {
    let shadowDirty = false
    for (let i = storedRackBins.length - 1; i >= 0; i--) {
      const item = storedRackBins[i]
      if (item.timer > 0) {
        item.timer -= dt
        continue
      }
      const aisleX = backdrop.aisles[item.slot.aisleIndex].x
      const agvNear = agvs.some(
        (a) => Math.abs(a.x - aisleX) < 2.4 && Math.abs(a.z - item.slot.pickStopPos.z) < 4.0,
      )
      if (agvNear) continue

      shadowDirty = true
      item.fade += dt / 0.65
      const ease = 1 - Math.min(1, item.fade)
      item.binGroup.scale.setScalar(Math.max(0.01, ease))
      if (item.fade >= 1) {
        group.remove(item.binGroup)
        reservedRackSlotIds.delete(item.slot.id)
        storedRackBins.splice(i, 1)
      }
    }
    return shadowDirty
  }

  function update(delta) {
    if (paused) return false
    const dt = Math.min(delta, 0.05)
    elapsedTime += dt
    let shadowDirty = false
    for (let i = 0; i < agvs.length; i++) {
      if (stepAgvStateMachine(agvs[i], dt)) shadowDirty = true
    }
    if (updateStoredRackBins(dt)) shadowDirty = true
    return shadowDirty
  }

  function setPaused(flag) {
    paused = Boolean(flag)
  }

  function getPrimaryPose() {
    const primary = agvs[0]
    return { x: primary.x, z: primary.z, yaw: primary.yaw, forkY: primary.forkY }
  }

  return { group, update, setPaused, getPrimaryPose }
}
