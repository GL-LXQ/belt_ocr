import { ApiError, requestOptions } from './api'

// 用像素记录画面的宽和高。
export type CameraSize = [number, number]

// 选框的四项依次是左、上、宽、高，都按原图像素填写。
export type CameraRegion = [number, number, number, number]

/** 后台查到的相机和页面首次打开时使用的设置。 */
export interface CameraCatalog {
  devices: {
    binding: string
    name: string
    machine_name: string | null
    frequency_roi?: CameraRegion | null
    frequency_exposure?: number | null
  }[]
  configured_size: CameraSize
  default_exposure: number
  directory: string
}

/** 一键写入机台频率 ROI 的后台返回结果。 */
export interface SavedMachineRoi {
  machine_id: number
  machine_name: string
  roi: CameraRegion
}

/** 一键写入机台频率手动曝光的后台返回结果。 */
export interface SavedMachineExposure {
  machine_id: number
  machine_name: string
  exposure: number
}

/** 一次连拍的保存进度。 */
export interface BurstState {
  active: boolean
  frame_count: number
  directory: string
  error: string
}

/** 后台随一张预览图送来的相机读数。 */
export interface FrameState {
  width: number
  height: number
  fps: number
  exposure: number
  exposure_version: number
  target_exposure_version: number
  readback: number | null
  exposure_warning: string
  burst: BurstState | null
}

// 分辨率下拉框的三个选项。
export const cameraSizes: CameraSize[] = [
  [640, 480],
  [1280, 720],
  [1920, 1080],
]

/**
 * 把整个选框限制在原图内。
 *
 * Args:
 *   region: 待检查的左、上、宽、高。
 *   [width, height]: 相机实际拍出的画面宽高。
 * Returns:
 *   可以直接用于裁图的整数坐标，宽和高至少各有一个像素。
 */
export function clampRegion(region: CameraRegion, [width, height]: CameraSize): CameraRegion {
  // 先把左上角放到图内的一个像素上。
  const left = Math.max(0, Math.min(Math.round(region[0]), width - 1))
  const top = Math.max(0, Math.min(Math.round(region[1]), height - 1))

  // 宽和高最多取到图片的右边和下边。
  return [
    left,
    top,
    Math.max(1, Math.min(Math.round(region[2]), width - left)),
    Math.max(1, Math.min(Math.round(region[3]), height - top)),
  ]
}

/**
 * 从后台读取一张可以画到画布上的预览图。
 *
 * Args:
 *   path: 当前预览的取图地址。
 *   signal: 页面离开时用来取消请求的信号。
 * Returns:
 *   image 是解码后的图片，state 是后台为这张图片返回的读数。
 */
export async function fetchCameraFrame<State = FrameState>(path: string, signal: AbortSignal) {
  // 从共用的请求设置中取出携带 Bearer token 的请求头。
  const { url, headers } = requestOptions(path)

  const response = await fetch(url, {
    method: 'POST',
    headers,
    signal,
  })

  // 请求失败时把后台提示交给页面。
  if (!response.ok) {
    const body = await response.json()
    throw new ApiError(body.message || '无法读取相机画面。', response.status)
  }

  // 从响应头读取画面尺寸、曝光和帧率等读数。
  const state: State = JSON.parse(response.headers.get('X-Camera-State')!)

  // 把响应正文中的 JPEG 变成浏览器可以绘制的图片。
  const image = await createImageBitmap(await response.blob())
  return { state, image }
}
