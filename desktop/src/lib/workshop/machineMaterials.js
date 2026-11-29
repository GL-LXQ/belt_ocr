import * as THREE from 'three'
import {
  createBeltSideTexture,
  createRollerAeroDiskTexture,
  createLeadScrewTexture,
  createCameraPlateTexture,
} from './beltGeometry.js'

export function createMachineMaterials() {
  const driveRollerTex = createRollerAeroDiskTexture(true)
  const drivenRollerTex = createRollerAeroDiskTexture(false)
  const leadScrewTex = createLeadScrewTexture()
  const beltSideTex = createBeltSideTexture()
  const cameraPlateTex = createCameraPlateTexture()

  return {
    // 机身主壳采用深石墨钛蓝灰金属清漆，与浅色阳光厂房和拉丝亮银滚筒拉开主角反差。
    ceramicWhiteMat: new THREE.MeshPhysicalMaterial({
      color: 0x2d435d,
      roughness: 0.24,
      metalness: 0.44,
      clearcoat: 0.82,
      clearcoatRoughness: 0.11,
    }),
    brushedAlumMat: new THREE.MeshStandardMaterial({
      color: 0xe2ecf7,
      roughness: 0.22,
      metalness: 0.68,
    }),
    titaniumTrimMat: new THREE.MeshStandardMaterial({
      color: 0x627992,
      roughness: 0.25,
      metalness: 0.62,
    }),
    driveRollerFaceMat: new THREE.MeshStandardMaterial({
      map: driveRollerTex,
      roughness: 0.28,
      metalness: 0.46,
    }),
    drivenRollerFaceMat: new THREE.MeshStandardMaterial({
      map: drivenRollerTex,
      roughness: 0.28,
      metalness: 0.46,
    }),
    aeroBladeMat: new THREE.MeshPhysicalMaterial({
      color: 0xf0f6fd,
      roughness: 0.18,
      metalness: 0.48,
      clearcoat: 0.65,
      clearcoatRoughness: 0.12,
    }),
    leadScrewMat: new THREE.MeshStandardMaterial({
      map: leadScrewTex,
      roughness: 0.2,
      metalness: 0.72,
    }),
    beltSideMat: new THREE.MeshStandardMaterial({
      map: beltSideTex,
      color: 0x202836,
      roughness: 0.72,
      metalness: 0.14,
    }),
    darkAnodizedMat: new THREE.MeshStandardMaterial({
      color: 0x192433,
      roughness: 0.3,
      metalness: 0.56,
    }),
    chromeSteelMat: new THREE.MeshStandardMaterial({
      color: 0xedf3fb,
      roughness: 0.11,
      metalness: 0.95,
    }),
    lensAccentMat: new THREE.MeshPhysicalMaterial({
      color: 0x289eff,
      emissive: 0x1264c4,
      emissiveIntensity: 0.45,
      roughness: 0.16,
      metalness: 0.86,
      clearcoat: 0.9,
    }),
    sapphireLensMat: new THREE.MeshPhysicalMaterial({
      color: 0x0a1a46,
      emissive: 0x1a3f94,
      emissiveIntensity: 0.42,
      roughness: 0.04,
      metalness: 0.24,
      clearcoat: 1.0,
      clearcoatRoughness: 0.03,
    }),
    reflectiveMarkMat: new THREE.MeshStandardMaterial({
      color: 0xf5d484,
      emissive: 0xdca438,
      emissiveIntensity: 0.45,
      roughness: 0.18,
      metalness: 0.88,
    }),
    cableMat: new THREE.MeshStandardMaterial({
      color: 0x1d2735,
      roughness: 0.62,
      metalness: 0.15,
    }),
    ledMat: new THREE.MeshStandardMaterial({
      color: 0x42e4ff,
      emissive: 0x1fc4f5,
      emissiveIntensity: 1.55,
      roughness: 0.14,
    }),
    tensionGaugeMat: new THREE.MeshBasicMaterial({
      color: 0x3cb8ff,
      transparent: true,
      opacity: 0.88,
    }),
    statusGreenMat: new THREE.MeshBasicMaterial({ color: 0x36e8a4 }),
    encoderGlowMat: new THREE.MeshBasicMaterial({
      color: 0x3ebeff,
      transparent: true,
      opacity: 0.78,
    }),
    colGuideMat: new THREE.MeshBasicMaterial({
      color: 0x3ebeff,
      transparent: true,
      opacity: 0.42,
    }),
    colPulseBeadMat: new THREE.MeshBasicMaterial({
      color: 0x8ef2ff,
      transparent: true,
      opacity: 0.9,
    }),
    camSideLightMat: new THREE.MeshBasicMaterial({
      color: 0x3ebeff,
      transparent: true,
      opacity: 0.92,
    }),
    cameraPlateMat: new THREE.MeshStandardMaterial({
      map: cameraPlateTex,
      roughness: 0.28,
      metalness: 0.2,
    }),
    ringLightMat: new THREE.MeshBasicMaterial({ color: 0x62c6f7 }),
    barLightDiffMat: new THREE.MeshBasicMaterial({ color: 0xd8f3ff }),
    crownCoreMat: new THREE.MeshBasicMaterial({ color: 0x3b9eff }),
    glassHoodMat: new THREE.MeshPhysicalMaterial({
      color: 0xe6f7ff,
      roughness: 0.05,
      metalness: 0.04,
      transparent: true,
      opacity: 0.16,
      clearcoat: 1.0,
      clearcoatRoughness: 0.03,
      reflectivity: 0.95,
      depthWrite: false,
      side: THREE.DoubleSide,
    }),
  }
}
