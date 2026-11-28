import type { BurstState, CameraRegion } from './cameraDebug'

export type BeltCameraMode = 'full' | 'roi'
export type MotionBand = [number, number]
export type BeltRoiNode = 'x' | 'y' | 'width' | 'height'

export interface CameraRange {
  min: number
  max: number
}

type NodeLimit = CameraRange & { inc: number }
type OpticalValue = CameraRange & { value: number }

export interface BeltGeometry {
  width: number
  height: number
  nodes: Record<BeltRoiNode, NodeLimit>
}

export interface SavedBeltMachine {
  machine_id: number
  machine_name: string
  roi: CameraRegion
  motion_band: MotionBand
  capture_fps: number | null
}

export interface BeltCameraDevice {
  serial: string
  model: string
  transport: string
  machine_name: string | null
  roi: CameraRegion | null
  motion_band: MotionBand | null
  capture_fps: number | null
}

export interface BeltCameraCatalog {
  devices: BeltCameraDevice[]
  directory: string
}

export interface BeltCameraState {
  serial: string
  mode: BeltCameraMode
  width: number
  height: number
  roi: CameraRegion | null
  motion_band: MotionBand | null
  geometry: BeltGeometry
  target_fps: number | null
  roi_target_fps: number
  readback_fps: number | null
  fps_range: CameraRange | null
  fps: number
  resulting_frame_rate: number | null
  lost_packet_count: number
  bad_frame_count: number
  mean_brightness: number | null
  optics: {
    exposure_us: OpticalValue | null
    gain_db: OpticalValue | null
    strobe_enabled: boolean | null
  }
  warnings: string[]
  saved_roi_warning: string
  burst: BurstState | null
}

export const beltDebugPath = '/camera-debug/belt'
export const minimumMotionHeight = 32
export const roiNodes = ['x', 'y', 'width', 'height'] as const

/** 将数值对齐到节点允许的步进，同时满足画幅给出的上下界。 */
function alignNode(value: number, node: NodeLimit, minimum: number, maximum: number) {
  const minStep = Math.max(0, Math.ceil((minimum - node.min) / node.inc))
  const maxStep = Math.floor((Math.min(maximum, node.max) - node.min) / node.inc)
  const step = Math.round((value - node.min) / node.inc)
  return node.min + Math.max(minStep, Math.min(maxStep, step)) * node.inc
}

/** 将用户新选的矩形对齐到相机的四个节点并留足位移条带高度。 */
export function alignBeltRoi(region: CameraRegion, geometry: BeltGeometry): CameraRegion {
  const { x, y, width, height } = geometry.nodes
  const minimumHeight = alignNode(minimumMotionHeight, height, minimumMotionHeight, height.max)
  const left = alignNode(region[0], x, x.min, geometry.width - width.min)
  const top = alignNode(region[1], y, y.min, geometry.height - minimumHeight)
  return [
    left,
    top,
    alignNode(region[2], width, width.min, geometry.width - left),
    alignNode(region[3], height, minimumHeight, geometry.height - top),
  ]
}

/** 新画的 ROI 默认在中间取条带，重画时尽量保留条带的高度和位置。 */
export function fitMotionBand(band: MotionBand | null, roi: CameraRegion): MotionBand {
  const [, y, , height] = roi
  const bandHeight = band
    ? Math.min(height, band[1] - band[0])
    : Math.max(minimumMotionHeight, Math.floor(height / 2))
  const top = Math.max(
    y,
    Math.min(y + height - bandHeight, band?.[0] ?? y + Math.floor((height - bandHeight) / 2)),
  )
  return [top, top + bandHeight]
}
