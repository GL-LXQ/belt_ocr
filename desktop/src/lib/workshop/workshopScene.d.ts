import type * as THREE from 'three'
import type { OverviewSlotMachine } from '../overview'

export function createWorkshopScene(
  renderer: THREE.WebGLRenderer,
  slots: readonly OverviewSlotMachine[],
): {
  scene: THREE.Scene
  sun: THREE.DirectionalLight
  zones: { x: number; z: number }[]
  baseY: number
  scale: number
  line: {
    hits: THREE.Mesh[]
    syncSlots(slots: readonly OverviewSlotMachine[]): void
    select(index: number | null): void
    setCapacity(capacity: number): void
    showCommit(index: number): void
    sweep(index: number): void
  }
  fleet: {
    setPaused(paused: boolean): void
    getPrimaryPose(): { x: number; z: number; yaw: number; forkY: number }
  }
  update(delta: number): boolean
  dispose(): void
}
