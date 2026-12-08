<script setup lang="ts">
import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  reactive,
  ref,
  shallowRef,
  watch,
  watchPostEffect,
} from 'vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { ElMessage } from 'element-plus'
import {
  Camera,
  Check,
  CopyDocument,
  DocumentChecked,
  FolderOpened,
  Minus,
  Plus,
  RefreshRight,
  VideoPause,
  VideoPlay,
} from '@element-plus/icons-vue'
import { rescanOccupiesDevices, runtime } from '../composables/useRuntime'
import { useBeltCameraDebug } from '../composables/useBeltCameraDebug'
import { api, errorText } from '../lib/api'
import { roiNodes, type CameraRange } from '../lib/beltCameraDebug'
import {
  cameraSizes,
  clampRegion,
  fetchCameraFrame,
  type BurstState,
  type CameraCatalog,
  type CameraRegion,
  type CameraSize,
  type FrameState,
  type SavedMachineExposure,
  type SavedMachineRoi,
} from '../lib/cameraDebug'
import CameraPreviewCanvas from '../components/CameraPreviewCanvas.vue'

type CopyTarget = 'binding' | 'exposure' | 'roi' | 'directory'

// 记住当前标签和页面选中的相机设置。
const tab = ref<'frequency' | 'belt'>('frequency')
const catalog = ref<CameraCatalog>()
const selected = ref('')
const sizeIndex = ref(0)
const exposure = ref(-6)
const exposureDraft = ref<string | null>(null)
const exposureVersion = ref<number | null>(0)

// 保存已经确定的选框和特写缩放模式。
const roi = ref<CameraRegion | null>(null)
const roiZoomMode = ref<'fit' | '3x'>('fit')
const roiDetailCanvas = ref<HTMLCanvasElement>()

// 单独保留数字框里还没输完的文字。
const regionDraft = ref<{ index: number; text: string } | null>(null)

// 保存主画布正在显示的图片及其读数。
const size = ref<CameraSize>(cameraSizes[0])
const grid = ref(false)
const image = shallowRef<ImageBitmap | null>(null)
const metrics = shallowRef<FrameState | null>(null)

// 保存后台上次报告的连拍进度。
const burst = ref<BurstState | null>(null)

// 用编号区分这次预览和之前关掉的预览。
const owner = ref('')

// 标记是否正在等待后台完成操作。
const busy = ref(false)
const loading = ref(false)
const switchingTab = ref(false)

// 保存页面要显示的操作结果、复制状态与写入确认弹窗状态。
const feedback = ref('')
const error = ref('')
const copiedKey = ref<CopyTarget | ''>('')
const roiConfirmVisible = ref(false)
const roiConfirmError = ref('')
const savingRoi = ref(false)
const exposureConfirmVisible = ref(false)
const exposureConfirmError = ref('')
const savingExposure = ref(false)
const native = isTauri()

// 监测、重扫占用设备或资源仍未清理时，禁止调试预览。
const monitoring = computed(
  () =>
    rescanOccupiesDevices.value ||
    (!!runtime.value &&
      (runtime.value.cleanup_failed ||
        ['starting', 'running', 'stopping'].includes(runtime.value.status))),
)
const belt = reactive(useBeltCameraDebug(monitoring))
const beltOpticsFields = [
  { key: 'exposure_us', label: '曝光', unit: 'μs' },
  { key: 'gain_db', label: '增益', unit: 'dB' },
] as const

// 连拍或执行命令时，暂时锁住相机设置。
const locked = computed(() => busy.value || !!burst.value?.active)

// 没画选框时，四个数字框显示整张图的范围。
const regionFields = ['X', 'Y', '宽', '高']
const coordinates = computed<CameraRegion>(() => roi.value ?? [0, 0, ...size.value])

// 从设备列表里找到下拉框选中的相机。
const selectedDevice = computed(() =>
  catalog.value?.devices.find((device) => device.binding === selected.value),
)

// 检查当前尺寸是否与正式监测的配置一致。
const mismatch = computed(
  () => catalog.value && size.value.join('×') !== catalog.value.configured_size.join('×'),
)

// 按 600 张上限计算连拍进度条百分比。
const burstPercent = computed(() =>
  burst.value ? Math.min(100, Math.round((burst.value.frame_count / 600) * 100)) : 0,
)

// 生成一键写入绑定机台 ROI 的按钮文字与不可用原因。
const writeRoiLabel = computed(() =>
  selectedDevice.value?.machine_name
    ? `写入${selectedDevice.value.machine_name} ROI`
    : '写入机台 ROI',
)

const writeRoiDisabledReason = computed(() => {
  if (!selectedDevice.value?.machine_name) return '当前摄像头尚未绑定机台，请先在机器管理完成绑定'
  if (!image.value) return '请先开始预览并框选 ROI'
  if (!roi.value) return '请先在画面上框选 ROI，避免将全幅写入机台'
  if (mismatch.value) return '当前分辨率与系统配置不一致，请切回系统配置分辨率后再写入'
  if (locked.value) return '连拍或命令执行中，暂不可写入'
  return ''
})

// 生成一键写入绑定机台曝光的按钮文字与不可用原因。
const writeExposureLabel = computed(() =>
  selectedDevice.value?.machine_name
    ? `写入${selectedDevice.value.machine_name}曝光`
    : '写入机台曝光',
)

const exposureConfirmed = computed(
  () =>
    metrics.value !== null &&
    metrics.value.exposure === exposure.value &&
    metrics.value.exposure_version === exposureVersion.value &&
    metrics.value.target_exposure_version === exposureVersion.value,
)

const writeExposureDisabledReason = computed(() => {
  if (!selectedDevice.value?.machine_name) return '当前摄像头尚未绑定机台，请先在机器管理完成绑定'
  if (!image.value) return '请先开始预览确认画面亮度后再写入'
  if (exposureDraft.value !== null) return '请先提交正在编辑的曝光档位'
  if (!exposureConfirmed.value) return '正在应用曝光，请等待回读更新'
  if (locked.value) return '连拍或命令执行中，暂不可写入'
  return ''
})

const ownerStorageKey = 'beltvision.camera-debug.owner'
let active = false
let tabVersion = 0
let tabRelease: Promise<unknown> | undefined
let storedFrequencyRelease: Promise<void> | undefined

// 分别给设备刷新和按钮操作计数，迟到的旧结果可以据此识别。
let catalogVersion = 0
let controlsVersion = 0

// 留好取图、进度查询与复制状态定时器，关预览或卸载时一并取消。
let timer: ReturnType<typeof setTimeout> | undefined
let heartbeat: ReturnType<typeof setTimeout> | undefined
let copiedTimer: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined

/** 为摄像头下拉选中态生成精简可读标签。 */
function formatDeviceLabel(device: CameraCatalog['devices'][number]) {
  return `${device.name} · ${device.machine_name ? '已绑定：' + device.machine_name : '未绑定'}`
}

/** 判断某档分辨率是否与系统配置一致。 */
function isConfiguredSize(option: CameraSize) {
  return Boolean(catalog.value && option.join('×') === catalog.value.configured_size.join('×'))
}

// 从原图截出选框里的像素细节并绘制到右侧特写画布。
watchPostEffect(() => {
  const surface = roiDetailCanvas.value
  const currentImage = tab.value === 'belt' ? belt.image : image.value
  const currentRoi = tab.value === 'belt' ? belt.detail : roi.value
  if (!currentImage || !currentRoi || !surface) return
  const context = surface.getContext('2d')
  if (!context) return

  // 放大时保留点阵数字和皮带印字的像素边缘。
  context.imageSmoothingEnabled = false
  const [left, top, width, height] = currentRoi
  context.drawImage(currentImage, left, top, width, height, 0, 0, width, height)
})

/**
 * 刷新下拉框里的摄像头列表。
 *
 * Args:
 *   无。
 * Returns:
 *   无返回数据。查询结果显示在设备列表里，失败时页面显示提示。
 */
async function refreshDevices() {
  // 给这次刷新分配一个编号。
  const version = ++catalogVersion
  loading.value = true
  error.value = ''
  try {
    // 窗口刷新后，补发上一次预览的关闭请求。
    await releaseStoredFrequency()

    // 读取当前设备列表。
    const result = await api<CameraCatalog>('/camera-debug/devices')

    // 页面已离开或又刷新过时，丢弃旧列表。
    if (version !== catalogVersion || !active) return

    // 第一次进入时按配置选分辨率，找不到对应档位就选第一档。
    if (!catalog.value) {
      sizeIndex.value = Math.max(
        0,
        cameraSizes.findIndex((value) => value.join() === result.configured_size.join()),
      )
      size.value = cameraSizes[sizeIndex.value]

      // 初始曝光取自系统配置。
      exposure.value = result.default_exposure
    }
    catalog.value = result

    // 原先的相机不在列表里时，优先选 LRCP。
    if (!owner.value && !result.devices.some((device) => device.binding === selected.value)) {
      selected.value =
        (result.devices.find((device) => device.name.includes('LRCP')) ?? result.devices[0])
          ?.binding ?? ''
    }
  } catch (reason) {
    if (version === catalogVersion) error.value = errorText(reason)
  } finally {
    // 只让最后一次刷新恢复按钮。
    if (version === catalogVersion) loading.value = false
  }
}

/** 请后台关闭指定编号的预览。 */
async function releaseSession(key: string, keepalive = false) {
  await api('/camera-debug/sessions/' + key, { method: 'DELETE', keepalive })

  // 离页时保留编号，窗口下次打开还能补发关闭请求。
  if (!keepalive && sessionStorage.getItem(ownerStorageKey) === key)
    sessionStorage.removeItem(ownerStorageKey)
}

/** 首次刷新和快速切换标签共用同一个旧会话关闭请求。 */
function releaseStoredFrequency() {
  const previous = sessionStorage.getItem(ownerStorageKey)
  if (!storedFrequencyRelease && !owner.value && previous) {
    storedFrequencyRelease = releaseSession(previous).finally(() => {
      storedFrequencyRelease = undefined
    })
  }
  return storedFrequencyRelease
}

/** 把页面恢复到还没打开预览的样子。 */
function resetDisplay() {
  // 停止下一轮取图和进度查询。
  controller?.abort()
  clearTimeout(timer)
  clearTimeout(heartbeat)

  // 清掉画布正在使用的图片。
  image.value?.close()
  image.value = null

  // 移除上一次预览留下的读数和选框。
  metrics.value = null
  exposureDraft.value = null
  exposureVersion.value = 0
  burst.value = null
  selectRegion(null)
}

/**
 * 关闭本次预览。
 *
 * Args:
 *   keepalive: 离页时为 true，让浏览器在页面离开后继续发送关闭请求。
 * Returns:
 *   有预览时返回关闭请求的 Promise，没有预览时返回 undefined。
 */
function closePreview(keepalive = false) {
  // 摘下当前编号，正在返回的旧图片就不会再显示。
  const previous = owner.value
  owner.value = ''

  // 把页面切回可以重新开始预览的状态。
  roiConfirmVisible.value = false
  roiConfirmError.value = ''
  savingRoi.value = false
  exposureConfirmVisible.value = false
  exposureConfirmError.value = ''
  savingExposure.value = false
  resetDisplay()
  busy.value = false
  controlsVersion++

  // 让后台释放刚才那次预览使用的相机。
  if (previous) {
    return releaseSession(previous, keepalive).catch((reason) => {
      if (active && !keepalive && !owner.value) error.value = errorText(reason)
    })
  }
}

/**
 * 每次只向后台要一张预览图。
 *
 * Args:
 *   key: 要取图的预览编号。
 *   signal: 关闭预览时用来取消请求的信号。
 * Returns:
 *   这一轮取图完成后结束。预览仍开着时会安排下一轮。
 */
async function pollFrame(key: string, signal: AbortSignal) {
  const revision = controlsVersion
  try {
    const frame = await fetchCameraFrame('/camera-debug/sessions/' + key + '/frame', signal)

    // 图片回来时页面已经切走，就释放这张图片。
    if (key !== owner.value || signal.aborted) {
      frame.image.close()
      return
    }

    // 用新图替换画布上一次使用的图片。
    image.value?.close()
    image.value = frame.image

    // 实际宽高改变时，清除按旧尺寸画的选框。
    if (frame.state.width !== size.value[0] || frame.state.height !== size.value[1])
      selectRegion(null)

    // 显示与这张图同时返回的尺寸和读数。
    size.value = [frame.state.width, frame.state.height]
    metrics.value = frame.state
    // 请求丢失时用后续请求取得的已应用版本重新同步，跳过在途旧帧和待应用的档位。
    const applied = frame.state.exposure_version
    if (
      revision === controlsVersion &&
      !busy.value &&
      applied === frame.state.target_exposure_version &&
      (exposureVersion.value === null || applied > exposureVersion.value)
    ) {
      exposure.value = frame.state.exposure
      exposureVersion.value = applied
      exposureConfirmVisible.value = false
    }

    // 请求发出后若点过连拍按钮，保留按钮带回的较新进度。
    if (revision === controlsVersion) burst.value = frame.state.burst

    // 显示完这张再安排下一次取图。
    timer = setTimeout(() => void pollFrame(key, signal), 80)
  } catch (reason) {
    // 当前预览读图失败时退回未预览状态。
    if (key === owner.value && !signal.aborted) {
      error.value = errorText(reason)
      void closePreview()
    }
  }
}

/**
 * 定时询问后台这批图片拍到了第几张。
 *
 * Args:
 *   key: 正在显示的预览编号。
 *   signal: 关闭预览时用来取消查询的信号。
 * Returns:
 *   本次查询结束后返回，预览仍开着时继续定时查询。
 */
async function syncStatus(key: string, signal: AbortSignal) {
  const revision = controlsVersion
  try {
    // 单独查询进度，即使图片加载慢，后台也知道页面还开着。
    const state = await api<BurstState | null>('/camera-debug/sessions/' + key + '/status', {
      signal,
    })

    // 只显示当前预览的最新进度。
    if (signal.aborted || key !== owner.value) return
    if (revision === controlsVersion) burst.value = state

    // 三秒后再问一次。
    heartbeat = setTimeout(() => void syncStatus(key, signal), 3000)
  } catch (reason) {
    if (key === owner.value && !signal.aborted) {
      error.value = errorText(reason)
      void closePreview()
    }
  }
}

/**
 * 为当前选中的相机打开预览。
 *
 * Args:
 *   无。使用页面选中的相机、尺寸和曝光。
 * Returns:
 *   打开请求结束后返回，成功时页面开始取图。
 */
async function openPreview() {
  // 检查当前页面是否可以开相机。
  if (locked.value || loading.value || monitoring.value || !selected.value || !active) return

  // 把本次预览和待关闭的旧预览区分开。
  const key = crypto.randomUUID()
  const previous = owner.value

  // 清除上一次预览留下的显示内容。
  resetDisplay()
  error.value = ''
  feedback.value = ''

  // 在窗口里记住新编号，刷新页面后也能找到这次预览。
  busy.value = true
  owner.value = key
  sessionStorage.setItem(ownerStorageKey, key)
  try {
    // 请后台按选中的参数打开相机。
    const result = await api<{ width: number; height: number }>('/camera-debug/sessions/' + key, {
      method: 'PUT',
      body: JSON.stringify({
        binding: selected.value,
        size: cameraSizes[sizeIndex.value],
        exposure: exposure.value,
      }),
    })

    // 等相机打开期间如果已经离页，立刻关闭刚刚打开的预览。
    if (owner.value !== key) {
      await releaseSession(key)
      return
    }

    // 以第一张图的实际尺寸作为画布大小。
    size.value = [result.width, result.height]

    // 为这次预览创建一个共用的取消信号。
    controller = new AbortController()
    const signal = controller.signal

    // 安排第一次进度查询。
    heartbeat = setTimeout(() => void syncStatus(key, signal), 3000)

    // 立即开始取第一张预览图。
    void pollFrame(key, signal)
  } catch (reason) {
    // 当前预览打不开时，把后台的提示显示在页面上。
    if (key === owner.value) {
      error.value = errorText(reason)
      void closePreview()
    }

    // 如果这次是切换相机，把旧预览也关掉。
    if (previous) await releaseSession(previous).catch(() => undefined)
  } finally {
    if (key === owner.value) busy.value = false
  }
}

/** 更换相机或分辨率时，从全图重新预览。 */
function changeCamera() {
  selectRegion(null)
  size.value = cameraSizes[sizeIndex.value]
  if (owner.value) void openPreview()
}

/**
 * 执行操作员刚点的相机操作。
 *
 * Args:
 *   action: 截图、开始连拍、停止连拍或设置曝光。
 * Returns:
 *   请求完成后返回，操作结果显示在仍然打开的预览里。
 */
async function runCommand(action: 'snapshot' | 'start' | 'stop' | 'exposure') {
  const key = owner.value
  if (!key || busy.value) return

  // 命令还没结束时先锁住按钮。
  busy.value = true
  controlsVersion++
  error.value = ''
  const path = '/camera-debug/sessions/' + key
  try {
    if (action === 'snapshot') {
      // 让后台保存当前选框里的原图。
      const filename = await api<string>(path + '/snapshot', {
        method: 'POST',
        body: JSON.stringify({ roi: roi.value }),
      })

      // 只在发起截图的页面上显示保存路径。
      if (owner.value === key) {
        feedback.value = '已保存 ' + filename
        ElMessage.success('已保存单张截图')
      }
    } else if (action === 'exposure') {
      // 把输入框里的曝光值交给读图线程。
      const version = await api<number>(path + '/exposure', {
        method: 'PUT',
        body: JSON.stringify({ exposure: exposure.value }),
      })
      if (owner.value === key) exposureVersion.value = version
    } else {
      // 开始连拍时带上选框，停止时只需要预览编号。
      const result = await api<BurstState>(
        path + '/burst',
        action === 'start'
          ? { method: 'POST', body: JSON.stringify({ roi: roi.value }) }
          : { method: 'DELETE' },
      )

      // 用后台确认的连拍进度更新按钮。
      if (owner.value === key) burst.value = result
    }
  } catch (reason) {
    if (owner.value === key) {
      if (action === 'exposure') exposureVersion.value = null
      error.value = errorText(reason)
    }
  } finally {
    // 只为本次预览恢复按钮。
    if (owner.value === key) {
      controlsVersion++
      busy.value = false
    }
  }
}

/** 提交编辑中的档位。步进直接从草稿增减，一次交互只发送最终值。 */
function commitExposure(delta = 0) {
  if (locked.value || (delta === 0 && exposureDraft.value === null)) return
  const draft = exposureDraft.value ?? String(exposure.value)
  exposureDraft.value = null
  const value = Number(draft)
  if (!/^[+-]?\d+$/.test(draft) || value < -2147483648 || value > 2147483647) {
    error.value = '请输入有效的整数曝光步进。'
    return
  }
  exposure.value = Math.max(-2147483648, Math.min(2147483647, value + delta))
  error.value = ''
  if (owner.value) void runCommand('exposure')
}

/** 让数字框显示新选框的坐标。 */
function selectRegion(region: CameraRegion | null) {
  roi.value = region
  regionDraft.value = null
}

/** 数字输入完成后才更新选框。 */
function commitRegion(index: number, event: Event) {
  if (regionDraft.value?.index !== index) return
  const input = event.target as HTMLInputElement
  regionDraft.value = null

  // 只改刚编辑的那一项，把整个选框限制在原图内。
  if (Number.isFinite(input.valueAsNumber)) {
    const next: CameraRegion = [...coordinates.value]
    next[index] = input.valueAsNumber
    roi.value = clampRegion(next, size.value)
  }

  // 让输入框显示最终坐标，删空时显示原值。
  input.value = String(coordinates.value[index])
}

/** 打开写入机台频率 ROI 的确认弹窗。 */
function openWriteRoiDialog() {
  if (writeRoiDisabledReason.value) return
  roiConfirmError.value = ''
  roiConfirmVisible.value = true
}

/**
 * 确认将当前框选 ROI 写入已绑定机台的频率 ROI 配置。
 *
 * Args:
 *   无。读取当前预览编号与选框坐标。
 * Returns:
 *   请求结束后返回；成功时保持预览不中断并更新本地已保存 ROI 显示。
 */
async function confirmWriteRoi() {
  const key = owner.value
  const region = roi.value
  if (!key || !region || savingRoi.value || busy.value) return

  savingRoi.value = true
  busy.value = true
  roiConfirmError.value = ''
  error.value = ''
  try {
    const saved = await api<SavedMachineRoi>(`/camera-debug/sessions/${key}/machine-roi`, {
      method: 'PUT',
      body: JSON.stringify({ roi: region }),
    })
    if (owner.value !== key) return

    // 同步更新本地设备列表缓存的已保存 ROI，下次确认弹窗直接展示最新原值。
    if (selectedDevice.value) selectedDevice.value.frequency_roi = saved.roi
    roiConfirmVisible.value = false
    feedback.value = `已写入${saved.machine_name} ROI [${saved.roi.join(', ')}]`
    ElMessage.success(`已将 ROI 写入${saved.machine_name}`)
  } catch (reason) {
    if (owner.value === key) roiConfirmError.value = errorText(reason)
  } finally {
    if (owner.value === key) {
      savingRoi.value = false
      busy.value = false
    }
  }
}

/** 打开写入机台频率手动曝光的确认弹窗。 */
function openWriteExposureDialog() {
  if (writeExposureDisabledReason.value) return
  exposureConfirmError.value = ''
  exposureConfirmVisible.value = true
}

/**
 * 确认将当前曝光档位写入已绑定机台的频率手动曝光配置。
 *
 * Args:
 *   无。读取当前预览编号与页面选定的整数曝光档位。
 * Returns:
 *   请求结束后返回；成功时保持预览不中断并更新本地已保存曝光显示。
 */
async function confirmWriteExposure() {
  const key = owner.value
  const targetExposure = exposure.value
  if (!key || writeExposureDisabledReason.value) return

  savingExposure.value = true
  busy.value = true
  exposureConfirmError.value = ''
  error.value = ''
  try {
    const saved = await api<SavedMachineExposure>(
      `/camera-debug/sessions/${key}/machine-exposure`,
      {
        method: 'PUT',
        body: JSON.stringify({ exposure: targetExposure, exposure_version: exposureVersion.value }),
      },
    )
    if (owner.value !== key) return

    // 同步更新本地设备列表缓存的已保存曝光，下次确认弹窗直接展示最新原值。
    if (selectedDevice.value) selectedDevice.value.frequency_exposure = saved.exposure
    exposureConfirmVisible.value = false
    feedback.value = `已写入${saved.machine_name}曝光 ${saved.exposure}`
    ElMessage.success(`已将曝光写入${saved.machine_name}`)
  } catch (reason) {
    if (owner.value === key) exposureConfirmError.value = errorText(reason)
  } finally {
    if (owner.value === key) {
      savingExposure.value = false
      busy.value = false
    }
  }
}

/** 把页面显示的参数复制到剪贴板并给出轻提示。 */
async function copyValue(value: string, target: CopyTarget, label: string) {
  try {
    await navigator.clipboard.writeText(value)
    copiedKey.value = target
    clearTimeout(copiedTimer)
    copiedTimer = setTimeout(() => {
      if (copiedKey.value === target) copiedKey.value = ''
    }, 1200)
    ElMessage.success(`已复制${label}`)
  } catch (reason) {
    error.value = '复制失败：' + errorText(reason)
  }
}

/** 让桌面端用文件管理器打开样本目录。 */
async function openDirectory() {
  try {
    await invoke('open_camera_debug_folder')
  } catch (reason) {
    error.value = errorText(reason)
  }
}

function formatRange(range: CameraRange | null | undefined, unit: string) {
  return range
    ? `${Number(range.min.toFixed(3))}–${Number(range.max.toFixed(3))} ${unit}`
    : '范围未读取'
}

function formatReading(value: number | null | undefined, unit = '') {
  return value == null ? '—' : `${Number(value.toFixed(3))}${unit ? ' ' + unit : ''}`
}

function showTuple(value: readonly number[] | null | undefined) {
  return value ? '[' + value.join(', ') + ']' : '未配置'
}

function copyBeltOptics() {
  const optics = belt.preview!.optics
  const lines = beltOpticsFields.map(({ key, label, unit }) =>
    optics[key] ? `${label} ${optics[key].value} ${unit}` : `${label} 未读回`,
  )
  const strobe = optics.strobe_enabled
  lines.push('频闪 ' + (strobe == null ? '未读回' : strobe ? '开' : '关'))
  void belt.copyValue(lines.join('\n'), 'optics', '光学参数')
}

async function enterCurrentTab(version: number) {
  // 快速来回点标签时也等上一个相机的关闭操作结束。
  switchingTab.value = true
  try {
    await tabRelease
    if (!active || version !== tabVersion) return
    if (tab.value === 'belt') {
      await releaseStoredFrequency()
      if (active && version === tabVersion) belt.enter()
    } else {
      await belt.releaseStored()
      if (active && version === tabVersion) void refreshDevices()
    }
  } catch (reason) {
    if (version === tabVersion) {
      if (tab.value === 'belt') belt.error = errorText(reason)
      else error.value = errorText(reason)
    }
  } finally {
    if (version === tabVersion) switchingTab.value = false
  }
}

/** 第一次打开或从其他页面返回时刷新设备列表。 */
function enterPage() {
  if (active) return
  active = true
  void enterCurrentTab(++tabVersion)
}

/** 离开页面时关闭它占用的相机。 */
function leavePage() {
  active = false
  tabVersion++
  catalogVersion++
  void belt.leave(true)
  void closePreview(true)
}

/** 窗口刷新或关闭时也发送关闭预览的请求。 */
function handlePageHide() {
  leavePage()
}

function handlePageShow(event: PageTransitionEvent) {
  if (event.persisted) enterPage()
}

// 切换相机类别前关闭原标签的预览和取图。
watch(tab, (value) => {
  const version = ++tabVersion
  if (value === 'belt') {
    catalogVersion++
    loading.value = false
  }
  const closing = value === 'belt' ? closePreview() : belt.leave()
  if (closing) tabRelease = Promise.all([tabRelease, closing]).then(() => undefined)
  if (active) void enterCurrentTab(version)
})

// 正式监测开始占用相机时，让调试页停止取图。
watch(monitoring, (value) => {
  if (value) {
    error.value = ''
    void closePreview()
  }
})

onMounted(() => {
  enterPage()
  window.addEventListener('pagehide', handlePageHide)
  window.addEventListener('pageshow', handlePageShow)
})

// KeepAlive 会保留页面，切换导航时用这两个回调处理进出。
onActivated(enterPage)
onDeactivated(leavePage)

// 页面彻底销毁时移除窗口监听和定时器。
onBeforeUnmount(() => {
  clearTimeout(copiedTimer)
  leavePage()
  window.removeEventListener('pagehide', handlePageHide)
  window.removeEventListener('pageshow', handlePageShow)
})
</script>

<template>
  <section class="camera-debug">
    <!-- 顶部单行光学工作台工具条：相机类别切换、设备选择与预览启停。 -->
    <header class="debug-toolbar panel">
      <div class="toolbar-left">
        <div class="camera-segment" role="tablist" aria-label="相机类别">
          <button
            type="button"
            role="tab"
            class="segment-btn"
            :class="{ active: tab === 'frequency' }"
            :aria-selected="tab === 'frequency'"
            @click="tab = 'frequency'"
          >
            频率相机
          </button>
          <button
            type="button"
            role="tab"
            class="segment-btn"
            :class="{ active: tab === 'belt' }"
            :aria-selected="tab === 'belt'"
            @click="tab = 'belt'"
          >
            皮带相机
          </button>
        </div>

        <template v-if="tab === 'frequency'">
          <span class="toolbar-divider" aria-hidden="true" />
          <div class="device-select-group">
            <ElSelect
              v-model="selected"
              class="camera-select"
              popper-class="camera-device-popper"
              size="small"
              aria-label="摄像头"
              placeholder="未发现摄像头"
              no-data-text="未发现摄像头"
              :disabled="locked"
              @change="changeCamera"
            >
              <ElOption
                v-for="device in catalog?.devices ?? []"
                :key="device.binding"
                :value="device.binding"
                :label="formatDeviceLabel(device)"
              >
                <div class="device-option">
                  <div class="device-option-top">
                    <span class="device-option-name">{{ device.name }}</span>
                    <ElTag
                      size="small"
                      effect="plain"
                      :type="device.machine_name ? 'primary' : 'info'"
                    >
                      {{ device.machine_name ? '已绑定：' + device.machine_name : '未绑定' }}
                    </ElTag>
                  </div>
                  <code class="device-option-binding">{{ device.binding }}</code>
                </div>
              </ElOption>
            </ElSelect>

            <ElTooltip
              v-if="selectedDevice"
              :content="`固定绑定标识：${selected}`"
              placement="bottom"
            >
              <ElButton
                size="small"
                :class="{ 'is-copied': copiedKey === 'binding' }"
                @click="copyValue(selected, 'binding', '固定绑定标识')"
              >
                <ElIcon :size="14">
                  <Check v-if="copiedKey === 'binding'" />
                  <CopyDocument v-else />
                </ElIcon>
                <span>复制标识</span>
              </ElButton>
            </ElTooltip>

            <ElButton
              size="small"
              :loading="loading"
              :disabled="switchingTab || loading || locked"
              @click="refreshDevices"
            >
              <ElIcon v-if="!loading" :size="14"><RefreshRight /></ElIcon>
              <span>{{ loading ? '正在刷新' : '刷新设备' }}</span>
            </ElButton>
          </div>
        </template>
        <template v-else>
          <span class="toolbar-divider" aria-hidden="true" />
          <div class="device-select-group">
            <ElSelect
              v-model="belt.selected"
              class="camera-select"
              popper-class="camera-device-popper"
              size="small"
              aria-label="皮带相机"
              placeholder="未发现皮带相机"
              no-data-text="未发现皮带相机"
              :disabled="switchingTab || monitoring || belt.loading || belt.locked"
              @change="belt.changeCamera"
            >
              <ElOption
                v-for="device in belt.catalog?.devices ?? []"
                :key="device.serial"
                :value="device.serial"
                :label="
                  [device.model, device.transport, device.machine_name ?? '未绑定'].join(' · ')
                "
              >
                <div class="device-option">
                  <div class="device-option-top">
                    <span class="device-option-name"
                      >{{ device.model }} · {{ device.transport }}</span
                    >
                    <ElTag
                      size="small"
                      effect="plain"
                      :type="device.machine_name ? 'primary' : 'info'"
                    >
                      {{ device.machine_name ? '已绑定：' + device.machine_name : '未绑定' }}
                    </ElTag>
                  </div>
                  <code class="device-option-binding">{{ device.serial }}</code>
                </div>
              </ElOption>
            </ElSelect>
            <ElButton
              size="small"
              :disabled="monitoring || !belt.selected"
              @click="belt.copyValue(belt.selected, 'serial', '序列号')"
            >
              <ElIcon :size="14"
                ><Check v-if="belt.copied === 'serial'" /><CopyDocument v-else
              /></ElIcon>
              <span>复制序列号</span>
            </ElButton>
            <ElButton
              size="small"
              :loading="belt.loading"
              :disabled="switchingTab || monitoring || belt.loading || belt.locked"
              @click="enterCurrentTab(tabVersion)"
            >
              <ElIcon v-if="!belt.loading" :size="14"><RefreshRight /></ElIcon>
              <span>{{ belt.loading ? '正在刷新' : '刷新设备' }}</span>
            </ElButton>
          </div>
        </template>
      </div>

      <div v-if="tab === 'frequency'" class="toolbar-right">
        <ElSelect
          v-model="sizeIndex"
          class="size-select"
          popper-class="camera-size-popper"
          size="small"
          aria-label="分辨率"
          :disabled="locked"
          @change="changeCamera"
        >
          <ElOption
            v-for="(option, index) in cameraSizes"
            :key="index"
            :value="index"
            :label="option.join('×')"
          >
            <div class="size-option">
              <span class="tnum">{{ option.join('×') }}</span>
              <span v-if="isConfiguredSize(option)" class="size-config-badge">系统配置</span>
            </div>
          </ElOption>
        </ElSelect>

        <ElButton
          v-if="!owner"
          type="primary"
          size="small"
          :disabled="switchingTab || monitoring || !selected || loading || locked"
          @click="openPreview"
        >
          <ElIcon :size="14"><VideoPlay /></ElIcon>
          <span>开始预览</span>
        </ElButton>
        <ElButton v-else type="danger" plain size="small" :disabled="busy" @click="closePreview()">
          <ElIcon :size="14"><VideoPause /></ElIcon>
          <span>关闭预览</span>
        </ElButton>
      </div>
      <div v-else class="toolbar-right">
        <ElButtonGroup aria-label="皮带相机预览模式">
          <ElButton
            size="small"
            :type="belt.fullMode ? 'primary' : 'default'"
            :plain="belt.fullMode"
            :aria-pressed="belt.fullMode"
            :disabled="!belt.image || belt.locked || belt.fullMode"
            @click="belt.switchMode('full')"
            >全幅调区</ElButton
          >
          <ElButton
            size="small"
            :type="!belt.fullMode ? 'primary' : 'default'"
            :plain="!belt.fullMode"
            :aria-pressed="!belt.fullMode"
            :disabled="!belt.image || belt.locked || !belt.fullMode || !belt.roi"
            @click="belt.switchMode('roi')"
            >ROI 实测</ElButton
          >
        </ElButtonGroup>
        <ElButton
          v-if="!belt.owner"
          type="primary"
          size="small"
          :disabled="switchingTab || monitoring || !belt.selected || belt.loading || belt.locked"
          @click="belt.openPreview"
        >
          <ElIcon :size="14"><VideoPlay /></ElIcon>
          <span>开始预览</span>
        </ElButton>
        <ElButton
          v-else
          type="danger"
          plain
          size="small"
          :disabled="belt.busy"
          @click="belt.closePreview()"
        >
          <ElIcon :size="14"><VideoPause /></ElIcon>
          <span>关闭预览</span>
        </ElButton>
      </div>
    </header>

    <ElAlert
      v-if="monitoring"
      class="debug-alert"
      type="warning"
      show-icon
      :closable="false"
      :title="rescanOccupiesDevices ? '重扫尚未完全停止，暂不能调试相机' : '监测运行中，请先停止监测'"
    />
    <ElAlert
      v-if="tab === 'frequency' && error"
      class="debug-alert"
      type="error"
      show-icon
      :title="error"
      @close="error = ''"
    />
    <ElAlert
      v-if="tab === 'belt' && belt.error"
      class="debug-alert"
      type="error"
      show-icon
      :title="belt.error"
      @close="belt.error = ''"
    />
    <ElAlert
      v-if="tab === 'belt' && belt.preview?.saved_roi_warning"
      class="debug-alert"
      type="warning"
      show-icon
      :closable="false"
      :title="belt.preview.saved_roi_warning"
    />
    <ElAlert
      v-if="tab === 'belt' && belt.preview?.warnings.length"
      class="debug-alert"
      type="warning"
      show-icon
      :closable="false"
      title="相机参数需要检查"
      :description="belt.preview.warnings.join('；')"
    />

    <div v-if="tab === 'belt'" key="belt" role="tabpanel" class="debug-workbench">
      <CameraPreviewCanvas
        belt
        :hardware-roi="!belt.fullMode"
        :image="belt.image"
        :size="belt.size"
        :roi="belt.fullMode ? belt.roi : null"
        :motion-band="belt.overlayBand"
        :grid="belt.grid"
        :locked="!belt.editable"
        :fps="belt.metrics?.fps ?? null"
        :burst="belt.burst"
        :monitoring="monitoring"
        @select="belt.selectRegion"
        @update:motion-edge="belt.setBandEdge"
        @update:grid="belt.grid = $event"
      />
      <aside class="inspector-panel panel" aria-label="皮带相机调试控制面板">
        <div class="inspector-body">
          <section class="inspector-section">
            <div class="section-head"><h2>画面遥测</h2></div>
            <div class="telemetry-grid">
              <div class="metric-tile">
                <span class="metric-label">实际分辨率</span>
                <strong class="metric-value tnum">{{
                  belt.image ? belt.size.join('×') : '—'
                }}</strong>
              </div>
              <div class="metric-tile">
                <span class="metric-label">实测接收帧率</span>
                <strong class="metric-value tnum">{{
                  formatReading(belt.metrics?.fps, 'FPS')
                }}</strong>
                <span class="metric-label"
                  >设备 {{ formatReading(belt.metrics?.resulting_frame_rate, 'FPS') }}</span
                >
              </div>
              <div class="metric-tile">
                <span class="metric-label">丢包 / 坏帧</span>
                <strong class="metric-value tnum">
                  {{
                    belt.metrics
                      ? belt.metrics.lost_packet_count + ' / ' + belt.metrics.bad_frame_count
                      : '—'
                  }}
                </strong>
              </div>
              <div class="metric-tile">
                <span class="metric-label">平均亮度（0–255）</span>
                <strong class="metric-value tnum">{{
                  formatReading(belt.metrics?.mean_brightness)
                }}</strong>
              </div>
            </div>
          </section>

          <section class="inspector-section">
            <div class="section-head">
              <h2>帧率控制</h2>
              <button
                v-if="belt.fullMode && belt.preview?.target_fps != null"
                type="button"
                class="mini-action-btn"
                :disabled="belt.locked"
                @click="belt.setFps(null)"
              >
                恢复不限帧率
              </button>
            </div>
            <div class="belt-fields">
              <label class="coord-box">
                <span class="coord-prefix">{{ belt.fullMode ? '全幅目标' : '实测目标' }}</span>
                <input
                  type="number"
                  step="any"
                  class="tnum"
                  :aria-label="belt.fullMode ? '全幅目标帧率' : 'ROI 实测帧率'"
                  :value="belt.numericValue('fps', belt.preview?.target_fps)"
                  :placeholder="belt.fullMode ? '不限帧率' : ''"
                  :disabled="!belt.image || belt.locked"
                  @input="belt.stageNumber('fps', $event)"
                  @change="belt.editFps($event)"
                  @blur="belt.editFps($event)"
                  @keydown.enter.prevent="belt.editFps($event)"
                />
              </label>
              <label v-if="belt.fullMode" class="coord-box">
                <span class="coord-prefix">ROI 目标</span>
                <input
                  type="number"
                  step="any"
                  class="tnum"
                  aria-label="ROI 目标帧率"
                  :value="belt.numericValue('roi-fps', belt.preview ? belt.roiTarget : null)"
                  :disabled="!belt.image || belt.locked"
                  @input="belt.stageNumber('roi-fps', $event)"
                  @change="belt.editFps($event, true)"
                  @blur="belt.editFps($event, true)"
                  @keydown.enter.prevent="belt.editFps($event, true)"
                />
              </label>
            </div>
            <p v-if="belt.preview" class="metric-label belt-reading">
              允许 {{ formatRange(belt.preview.fps_range, 'FPS') }} · 回读
              {{ formatReading(belt.preview.readback_fps, 'FPS') }}
            </p>
            <ElButton
              class="write-roi-btn"
              type="primary"
              plain
              size="small"
              :disabled="!belt.canSaveFps"
              @click="belt.openSave('fps')"
            >
              <ElIcon :size="14"><DocumentChecked /></ElIcon><span>写入固定帧率</span>
            </ElButton>
          </section>

          <section class="inspector-section">
            <div class="section-head">
              <h2>临时光学试调</h2>
              <button
                type="button"
                class="mini-action-btn"
                :disabled="!belt.image || belt.locked"
                @click="belt.setOptics({ restore: true })"
              >
                恢复系统配置
              </button>
            </div>
            <div class="belt-fields">
              <label v-for="field in beltOpticsFields" :key="field.key" class="coord-box">
                <span class="coord-prefix">{{ field.label }} {{ field.unit }}</span>
                <input
                  type="number"
                  step="any"
                  class="tnum"
                  :aria-label="field.label + ' ' + field.unit"
                  :value="belt.numericValue(field.key, belt.preview?.optics[field.key]?.value)"
                  :disabled="!belt.image || belt.locked"
                  @input="belt.stageNumber(field.key, $event)"
                  @change="belt.editOptics(field.key, $event)"
                  @blur="belt.editOptics(field.key, $event)"
                  @keydown.enter.prevent="belt.editOptics(field.key, $event)"
                />
              </label>
            </div>
            <div v-if="belt.preview" class="belt-fields">
              <p
                v-for="field in beltOpticsFields"
                :key="field.key"
                class="metric-label belt-reading"
              >
                {{ formatRange(belt.preview.optics[field.key], field.unit) }}
              </p>
            </div>
            <div class="section-head">
              <div class="section-actions">
                <span class="metric-label">频闪</span>
                <ElSwitch
                  :model-value="belt.preview?.optics.strobe_enabled ?? false"
                  aria-label="频闪"
                  :disabled="!belt.image || belt.locked"
                  @change="belt.setOptics({ strobe_enabled: Boolean($event) })"
                />
                <span v-if="belt.preview?.optics.strobe_enabled === null" class="metric-label"
                  >未读回</span
                >
              </div>
              <button
                type="button"
                class="mini-action-btn"
                :disabled="!belt.preview"
                @click="copyBeltOptics"
              >
                <ElIcon :size="12"
                  ><Check v-if="belt.copied === 'optics'" /><CopyDocument v-else
                /></ElIcon>
                复制数值
              </button>
            </div>
          </section>

          <section class="inspector-section">
            <div class="section-head">
              <h2>皮带 ROI 与位移条带</h2>
              <button
                type="button"
                class="mini-action-btn"
                :disabled="!belt.editable || !belt.roi"
                @click="belt.selectRegion(null)"
              >
                清除 ROI
              </button>
            </div>
            <figure v-if="belt.detail && belt.image" class="roi-detail">
              <figcaption class="roi-detail-bar">
                <span class="tnum">ROI 特写 · {{ belt.detail[2] }}×{{ belt.detail[3] }}px</span>
                <div class="zoom-switch" role="group" aria-label="特写缩放方式">
                  <button
                    type="button"
                    class="zoom-btn"
                    :class="{ active: roiZoomMode === 'fit' }"
                    @click="roiZoomMode = 'fit'"
                  >
                    适配
                  </button>
                  <button
                    type="button"
                    class="zoom-btn"
                    :class="{ active: roiZoomMode === '3x' }"
                    @click="roiZoomMode = '3x'"
                  >
                    3×
                  </button>
                </div>
              </figcaption>
              <div class="detail-scroll" :class="{ 'is-fit': roiZoomMode === 'fit' }">
                <canvas
                  ref="roiDetailCanvas"
                  :width="belt.detail[2]"
                  :height="belt.detail[3]"
                  :style="roiZoomMode === '3x' ? { width: belt.detail[2] * 3 + 'px' } : undefined"
                  aria-label="ROI 像素特写"
                />
              </div>
            </figure>
            <div class="roi-fields">
              <label v-for="(field, index) in roiNodes" :key="field" class="coord-box">
                <span class="coord-prefix">{{ regionFields[index] }}</span>
                <input
                  type="number"
                  class="tnum"
                  :aria-label="'ROI ' + regionFields[index]"
                  :step="belt.preview?.geometry.nodes[field].inc ?? 1"
                  :min="belt.preview?.geometry.nodes[field].min"
                  :value="belt.numericValue(field, belt.coordinates[index])"
                  :disabled="!belt.editable"
                  @input="belt.stageNumber(field, $event)"
                  @change="belt.editRegion(index, $event)"
                  @blur="belt.editRegion(index, $event)"
                  @keydown.enter.prevent="belt.editRegion(index, $event)"
                />
              </label>
            </div>
            <div class="belt-fields">
              <label v-for="edge in [0, 1] as const" :key="edge" class="coord-box">
                <span class="coord-prefix">{{ edge === 0 ? '条带上边' : '条带下边' }}</span>
                <input
                  type="number"
                  step="1"
                  class="tnum"
                  :aria-label="edge === 0 ? '位移条带上边' : '位移条带下边'"
                  :value="belt.numericValue(`band-${edge}`, belt.band?.[edge])"
                  :disabled="!belt.editable || !belt.band"
                  @input="belt.stageNumber(`band-${edge}`, $event)"
                  @change="belt.editBand(edge, $event)"
                  @blur="belt.editBand(edge, $event)"
                  @keydown.enter.prevent="belt.editBand(edge, $event)"
                />
              </label>
            </div>
            <ElButton
              class="write-roi-btn"
              type="primary"
              plain
              size="small"
              :disabled="!belt.canSaveRegion"
              @click="belt.openSave('roi')"
            >
              <ElIcon :size="14"><DocumentChecked /></ElIcon><span>写入 ROI 与位移条带</span>
            </ElButton>
          </section>
        </div>

        <footer class="inspector-footer">
          <div class="section-head">
            <h2>无损采图 · {{ belt.fullMode ? '全幅' : '硬件 ROI' }}</h2>
            <span class="footer-limit">最多 5 秒或 600 张</span>
          </div>
          <div class="capture-actions">
            <ElButton :disabled="!belt.image || belt.locked" @click="belt.snapshot">
              <ElIcon :size="14"><Camera /></ElIcon><span>单张截图</span>
            </ElButton>
            <ElButton
              v-if="!belt.burst?.active"
              type="primary"
              :disabled="!belt.image || belt.busy"
              @click="belt.record(true)"
            >
              <ElIcon :size="14"><VideoPlay /></ElIcon>
              <span>{{ belt.fullMode ? '开始全幅连拍' : '开始原速连拍' }}</span>
            </ElButton>
            <ElButton v-else type="danger" :disabled="belt.busy" @click="belt.record(false)">
              <ElIcon :size="14"><VideoPause /></ElIcon><span>停止连拍</span>
            </ElButton>
          </div>
          <div v-if="belt.burst" class="burst-card" :class="{ 'is-active': belt.burst.active }">
            <div class="burst-card-head">
              <span class="burst-status tnum">
                <span class="burst-dot" aria-hidden="true" />
                {{ belt.burst.active ? '连拍中' : '连拍结束' }} · {{ belt.burst.frame_count }} 张
              </span>
              <span class="burst-ratio tnum">{{ belt.burst.frame_count }} / 600</span>
            </div>
            <div class="burst-progress-track" aria-hidden="true">
              <div
                class="burst-progress-fill"
                :style="{ width: (100 * belt.burst.frame_count) / 600 + '%' }"
              />
            </div>
            <code class="burst-dir" :title="belt.burst.directory">{{ belt.burst.directory }}</code>
            <p v-if="belt.burst.error" role="alert" class="burst-error">{{ belt.burst.error }}</p>
          </div>
          <p v-if="belt.feedback" role="status" class="feedback-pill" :title="belt.feedback">
            {{ belt.feedback }}
          </p>
          <div class="directory-bar">
            <ElIcon class="dir-icon" :size="14"><FolderOpened /></ElIcon>
            <code class="dir-path" :title="belt.catalog?.directory">
              {{ belt.catalog?.directory ?? 'camera_debug/belt_samples/' }}
            </code>
            <button
              type="button"
              class="mini-action-btn"
              :class="{ 'is-copied': belt.copied === 'directory' }"
              @click="belt.openDirectory(native)"
            >
              {{ native ? '打开保存目录' : '复制保存目录' }}
            </button>
          </div>
        </footer>
      </aside>
    </div>

    <!-- 频率相机双栏光学工作台：左侧全高取景窗 + 右侧参数与采图控制栏。 -->
    <div v-else key="frequency" role="tabpanel" class="debug-workbench">
      <CameraPreviewCanvas
        :image="image"
        :size="size"
        :roi="roi"
        :grid="grid"
        :locked="locked"
        :fps="metrics?.fps ?? null"
        :burst="burst"
        :monitoring="monitoring"
        @select="selectRegion"
        @update:grid="grid = $event"
      />

      <aside class="inspector-panel panel" aria-label="相机调试控制面板">
        <div class="inspector-body">
          <!-- 1. 画面遥测。 -->
          <section class="inspector-section">
            <div class="section-head">
              <h2>画面遥测</h2>
              <ElTag v-if="mismatch" size="small" type="warning" effect="light">分辨率不一致</ElTag>
            </div>
            <div class="telemetry-grid">
              <div class="metric-tile" :class="{ 'is-warning': mismatch }">
                <span class="metric-label">实际分辨率</span>
                <strong class="metric-value tnum">{{ metrics ? size.join('×') : '—' }}</strong>
              </div>
              <div class="metric-tile">
                <span class="metric-label">实测帧率</span>
                <strong class="metric-value tnum">
                  {{ metrics ? metrics.fps.toFixed(1) + ' FPS' : '—' }}
                </strong>
              </div>
            </div>
            <p v-if="mismatch" class="inline-notice is-warning">
              当前 {{ size.join('×') }} 与系统配置 {{ catalog?.configured_size.join('×') }} 不一致。
            </p>
          </section>

          <!-- 2. 手动曝光步进微调与写入机台。 -->
          <section class="inspector-section">
            <div class="section-head">
              <h2>曝光控制</h2>
              <div class="section-actions">
                <button
                  type="button"
                  class="mini-action-btn"
                  :class="{ 'is-copied': copiedKey === 'exposure' }"
                  @click="copyValue(String(exposure), 'exposure', '曝光值')"
                >
                  <ElIcon :size="12">
                    <Check v-if="copiedKey === 'exposure'" />
                    <CopyDocument v-else />
                  </ElIcon>
                  <span>复制曝光</span>
                </button>
              </div>
            </div>
            <div class="exposure-stepper" :class="{ 'is-disabled': locked }">
              <button
                type="button"
                class="stepper-btn"
                aria-label="降低曝光"
                :disabled="locked"
                @pointerdown.prevent
                @click="commitExposure(-1)"
              >
                <ElIcon :size="14"><Minus /></ElIcon>
              </button>
              <input
                type="text"
                inputmode="numeric"
                class="exposure-input tnum"
                aria-label="手动曝光步进"
                :value="exposureDraft ?? exposure"
                :disabled="locked"
                @input="exposureDraft = ($event.target as HTMLInputElement).value"
                @change="commitExposure()"
                @blur="commitExposure()"
                @keydown.enter.prevent="commitExposure()"
                @keydown.up.prevent="commitExposure(1)"
                @keydown.down.prevent="commitExposure(-1)"
              />
              <button
                type="button"
                class="stepper-btn"
                aria-label="提高曝光"
                :disabled="locked"
                @pointerdown.prevent
                @click="commitExposure(1)"
              >
                <ElIcon :size="14"><Plus /></ElIcon>
              </button>
            </div>
            <p v-if="metrics?.exposure_warning" class="inline-notice is-warning">
              {{ metrics.exposure_warning }}
            </p>
            <ElTooltip
              :disabled="!writeExposureDisabledReason"
              :content="writeExposureDisabledReason"
              placement="top"
            >
              <div class="write-roi-wrap">
                <ElButton
                  type="primary"
                  plain
                  size="small"
                  class="write-roi-btn"
                  :disabled="Boolean(writeExposureDisabledReason)"
                  @click="openWriteExposureDialog"
                >
                  <ElIcon :size="14"><DocumentChecked /></ElIcon>
                  <span>{{ writeExposureLabel }}</span>
                </ElButton>
              </div>
            </ElTooltip>
          </section>

          <!-- 3. ROI 选区坐标与内嵌像素放大特写。 -->
          <section class="inspector-section">
            <div class="section-head">
              <h2>保存范围 · {{ roi ? 'ROI 区域' : '全幅' }}</h2>
              <div class="section-actions">
                <button
                  type="button"
                  class="mini-action-btn"
                  :class="{ 'is-copied': copiedKey === 'roi' }"
                  :disabled="!image"
                  @click="copyValue('[' + coordinates.join(', ') + ']', 'roi', 'ROI 坐标')"
                >
                  <ElIcon :size="12">
                    <Check v-if="copiedKey === 'roi'" />
                    <CopyDocument v-else />
                  </ElIcon>
                  <span>复制 ROI</span>
                </button>
                <button
                  type="button"
                  class="mini-action-btn"
                  :disabled="!roi || locked"
                  @click="selectRegion(null)"
                >
                  <span>清除 ROI</span>
                </button>
              </div>
            </div>

            <figure v-if="roi && image" class="roi-detail">
              <figcaption class="roi-detail-bar">
                <span class="tnum">ROI 特写 · {{ roi[2] }}×{{ roi[3] }}px</span>
                <div class="zoom-switch" role="group" aria-label="特写缩放方式">
                  <button
                    type="button"
                    class="zoom-btn"
                    :class="{ active: roiZoomMode === 'fit' }"
                    @click="roiZoomMode = 'fit'"
                  >
                    适配
                  </button>
                  <button
                    type="button"
                    class="zoom-btn"
                    :class="{ active: roiZoomMode === '3x' }"
                    @click="roiZoomMode = '3x'"
                  >
                    3×
                  </button>
                </div>
              </figcaption>
              <div class="detail-scroll" :class="{ 'is-fit': roiZoomMode === 'fit' }">
                <canvas
                  ref="roiDetailCanvas"
                  :width="roi[2]"
                  :height="roi[3]"
                  :style="roiZoomMode === '3x' ? { width: roi[2] * 3 + 'px' } : undefined"
                  aria-label="ROI 像素特写"
                />
              </div>
            </figure>

            <!-- 正在编辑的数字框保留输入的文字，其他数字框显示已确定的选框。 -->
            <div class="roi-fields">
              <label v-for="(field, index) in regionFields" :key="field" class="coord-box">
                <span class="coord-prefix">{{ field }}</span>
                <input
                  type="number"
                  step="1"
                  class="tnum"
                  :aria-label="'ROI ' + field"
                  :disabled="!image || locked"
                  :value="regionDraft?.index === index ? regionDraft.text : coordinates[index]"
                  :min="index < 2 ? 0 : 1"
                  @input="regionDraft = { index, text: ($event.target as HTMLInputElement).value }"
                  @change="commitRegion(index, $event)"
                  @blur="commitRegion(index, $event)"
                  @keydown.enter.prevent="commitRegion(index, $event)"
                />
              </label>
            </div>

            <ElTooltip
              :disabled="!writeRoiDisabledReason"
              :content="writeRoiDisabledReason"
              placement="top"
            >
              <div class="write-roi-wrap">
                <ElButton
                  type="primary"
                  plain
                  size="small"
                  class="write-roi-btn"
                  :disabled="Boolean(writeRoiDisabledReason)"
                  @click="openWriteRoiDialog"
                >
                  <ElIcon :size="14"><DocumentChecked /></ElIcon>
                  <span>{{ writeRoiLabel }}</span>
                </ElButton>
              </div>
            </ElTooltip>
          </section>
        </div>

        <!-- 吸底无损采图操作区与样本目录入口。 -->
        <footer class="inspector-footer">
          <div class="section-head">
            <h2>无损采图</h2>
            <span class="footer-limit">最多 30 秒或 600 张</span>
          </div>

          <div class="capture-actions">
            <ElButton :disabled="!image || busy" @click="runCommand('snapshot')">
              <ElIcon :size="14"><Camera /></ElIcon>
              <span>单张截图</span>
            </ElButton>
            <ElButton
              v-if="!burst?.active"
              type="primary"
              :disabled="!image || busy"
              @click="runCommand('start')"
            >
              <ElIcon :size="14"><VideoPlay /></ElIcon>
              <span>开始 20fps 连拍</span>
            </ElButton>
            <ElButton v-else type="danger" :disabled="busy" @click="runCommand('stop')">
              <ElIcon :size="14"><VideoPause /></ElIcon>
              <span>停止连拍</span>
            </ElButton>
          </div>

          <div v-if="burst" class="burst-card" :class="{ 'is-active': burst.active }">
            <div class="burst-card-head">
              <span class="burst-status tnum">
                <span class="burst-dot" aria-hidden="true" />
                {{ burst.active ? '连拍中' : '连拍结束' }} · {{ burst.frame_count }} 张
              </span>
              <span class="burst-ratio tnum">{{ burstPercent }}%</span>
            </div>
            <div class="burst-progress-track" aria-hidden="true">
              <div class="burst-progress-fill" :style="{ width: burstPercent + '%' }" />
            </div>
            <code class="burst-dir" :title="burst.directory">{{ burst.directory }}</code>
            <p v-if="burst.error" role="alert" class="burst-error">{{ burst.error }}</p>
          </div>

          <p v-if="feedback" role="status" class="feedback-pill" :title="feedback">
            {{ feedback }}
          </p>

          <!-- 桌面程序直接打开样本目录，浏览器模式提供一键复制路径。 -->
          <div v-if="catalog" class="directory-bar">
            <ElIcon class="dir-icon" :size="14"><FolderOpened /></ElIcon>
            <code class="dir-path" :title="catalog.directory">{{ catalog.directory }}</code>
            <button v-if="native" type="button" class="mini-action-btn" @click="openDirectory">
              打开保存目录
            </button>
            <button
              v-else
              type="button"
              class="mini-action-btn"
              :class="{ 'is-copied': copiedKey === 'directory' }"
              @click="copyValue(catalog.directory, 'directory', '保存目录')"
            >
              复制保存目录
            </button>
          </div>
        </footer>
      </aside>
    </div>

    <ElDialog
      v-if="tab === 'belt'"
      :model-value="belt.saveKind !== null"
      :title="belt.saveKind === 'fps' ? '确认写入机台固定帧率' : '确认写入机台 ROI 与位移条带'"
      width="min(520px, calc(100vw - 32px))"
      append-to-body
      class="roi-confirm-dialog belt-confirm-dialog"
      :show-close="!belt.busy"
      :close-on-click-modal="!belt.busy"
      :close-on-press-escape="!belt.busy"
      @update:model-value="!$event && !belt.busy && (belt.saveKind = null)"
    >
      <div class="roi-confirm-body">
        <p>机台 {{ belt.device?.machine_name }}</p>
        <dl class="roi-confirm-summary">
          <template v-if="belt.saveKind === 'fps'">
            <dt>原固定帧率</dt>
            <dd class="roi-confirm-old tnum">
              {{ formatReading(belt.device?.capture_fps, 'FPS') }}
            </dd>
            <dt>新固定帧率</dt>
            <dd class="roi-confirm-new tnum">
              {{ formatReading(belt.preview?.target_fps, 'FPS') }}
            </dd>
          </template>
          <template v-if="belt.saveKind === 'roi' || belt.needsRoiSync">
            <dt>原 ROI</dt>
            <dd class="roi-confirm-old tnum">{{ showTuple(belt.device?.roi) }}</dd>
            <dt>新 ROI</dt>
            <dd class="roi-confirm-new tnum">{{ showTuple(belt.roi) }}</dd>
            <dt>原位移条带</dt>
            <dd class="roi-confirm-old tnum">{{ showTuple(belt.device?.motion_band) }}</dd>
            <dt>新位移条带</dt>
            <dd class="roi-confirm-new tnum">{{ showTuple(belt.band) }}</dd>
          </template>
        </dl>
        <ElAlert
          v-if="belt.saveKind === 'fps' && belt.needsRoiSync"
          type="warning"
          show-icon
          :closable="false"
          title="当前硬件 ROI 与机台配置不同，将同步写入 ROI 与位移条带。"
        />
        <ElAlert
          v-if="belt.saveError"
          type="error"
          show-icon
          :closable="false"
          :title="belt.saveError"
        />
      </div>
      <template #footer>
        <ElButton :disabled="belt.busy" @click="belt.saveKind = null">取消</ElButton>
        <ElButton
          type="primary"
          :loading="belt.busy"
          :disabled="!belt.owner || belt.busy"
          @click="belt.confirmSave"
          >确认写入</ElButton
        >
      </template>
    </ElDialog>

    <ElDialog
      v-model="roiConfirmVisible"
      class="roi-confirm-dialog"
      title="确认写入机台频率 ROI"
      width="420px"
      append-to-body
      align-center
      :close-on-click-modal="!savingRoi"
      :close-on-press-escape="!savingRoi"
      :show-close="!savingRoi"
    >
      <div class="roi-confirm-body">
        <dl class="roi-confirm-summary">
          <dt>目标机台</dt>
          <dd>{{ selectedDevice?.machine_name }}</dd>
          <template v-if="selectedDevice?.frequency_roi">
            <dt>原 ROI</dt>
            <dd class="roi-confirm-old tnum">[{{ selectedDevice.frequency_roi.join(', ') }}]</dd>
          </template>
          <dt>新 ROI</dt>
          <dd class="roi-confirm-new tnum">{{ roi ? '[' + roi.join(', ') + ']' : '—' }}</dd>
        </dl>
        <ElAlert
          v-if="roiConfirmError"
          type="error"
          show-icon
          :closable="false"
          :title="roiConfirmError"
        />
      </div>
      <template #footer>
        <ElButton :disabled="savingRoi" @click="roiConfirmVisible = false">取消</ElButton>
        <ElButton
          type="primary"
          :loading="savingRoi"
          :disabled="savingRoi || !roi || !owner"
          @click="confirmWriteRoi"
        >
          确认写入
        </ElButton>
      </template>
    </ElDialog>

    <ElDialog
      v-model="exposureConfirmVisible"
      class="roi-confirm-dialog exposure-confirm-dialog"
      title="确认写入机台频率曝光"
      width="420px"
      append-to-body
      align-center
      :close-on-click-modal="!savingExposure"
      :close-on-press-escape="!savingExposure"
      :show-close="!savingExposure"
    >
      <div class="roi-confirm-body">
        <dl class="roi-confirm-summary">
          <dt>目标机台</dt>
          <dd>{{ selectedDevice?.machine_name }}</dd>
          <template v-if="selectedDevice?.frequency_exposure != null">
            <dt>原曝光</dt>
            <dd class="roi-confirm-old tnum">{{ selectedDevice.frequency_exposure }}</dd>
          </template>
          <dt>新曝光</dt>
          <dd class="roi-confirm-new tnum">{{ exposure }}</dd>
          <dt>驱动回读</dt>
          <dd>{{ exposureConfirmed ? (metrics?.readback ?? '未读回') : '等待回读更新' }}</dd>
        </dl>
        <ElAlert
          v-if="exposureConfirmed && metrics?.exposure_warning"
          type="warning"
          show-icon
          :closable="false"
          :title="`${metrics.exposure_warning} 若硬件不支持该档位，Windows 正式监测启动时可能会被拦截。`"
        />
        <ElAlert
          v-if="exposureConfirmError"
          type="error"
          show-icon
          :closable="false"
          :title="exposureConfirmError"
        />
      </div>
      <template #footer>
        <ElButton :disabled="savingExposure" @click="exposureConfirmVisible = false">取消</ElButton>
        <ElButton
          type="primary"
          :loading="savingExposure"
          :disabled="Boolean(writeExposureDisabledReason)"
          @click="confirmWriteExposure"
        >
          确认写入
        </ElButton>
      </template>
    </ElDialog>
  </section>
</template>

<style scoped>
.camera-debug {
  --el-component-size-small: 30px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  flex: 1;
  min-height: 0;
  color: var(--el-text-color-primary);
}

.tnum {
  font-family: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  font-variant-numeric: tabular-nums;
}

/* 顶部单行控制条：对齐全站雾灰卡片与分段胶囊风格。 */
.debug-toolbar {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px 14px;
  flex-wrap: wrap;
  padding: 8px 12px;
  border-color: var(--mist-border);
}

.toolbar-left,
.toolbar-right,
.device-select-group {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
}

.toolbar-left {
  flex: 1 1 540px;
}

.device-select-group {
  flex: 1 1 320px;
}

.toolbar-divider {
  width: 1px;
  height: 18px;
  background: var(--mist-border);
  flex: none;
}

.camera-segment {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 8px;
  background: var(--mist-surface-muted);
  border: 1px solid var(--mist-border-soft);
  flex: none;
}

.segment-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 26px;
  padding: 0 11px;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--el-text-color-secondary);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition:
    color 140ms ease,
    background-color 140ms ease,
    border-color 140ms ease,
    box-shadow 140ms ease;
}

.segment-btn:hover {
  color: var(--el-text-color-primary);
  background: rgb(255 255 255 / 60%);
}

.segment-btn.active {
  color: var(--el-color-primary);
  font-weight: 600;
  background: var(--mist-surface);
  border-color: var(--mist-border);
  box-shadow: 0 1px 2px rgb(31 52 84 / 7%);
}

.camera-select {
  flex: 1 1 240px;
  min-width: 210px;
  max-width: 380px;
}

.size-select {
  width: 128px;
  flex: none;
}

.debug-alert {
  flex: none;
  border-radius: 10px;
}

.belt-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.belt-reading {
  margin: 0;
}

/* 左光学取景窗 + 右 356px 检测控制栏。 */
.debug-workbench {
  flex: 1;
  min-height: 0;
  display: grid;
  grid-template-columns: minmax(0, 1fr) 356px;
  gap: 12px;
  align-items: stretch;
}

.inspector-panel {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  border-color: var(--mist-border);
}

.inspector-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 16px;
  scrollbar-width: thin;
  scrollbar-color: rgb(45 68 102 / 22%) transparent;
}

.inspector-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.inspector-section + .inspector-section {
  padding-top: 14px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.section-head h2 {
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.section-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

/* 画面遥测双列仪表格。 */
.telemetry-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.metric-tile {
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: 9px 11px;
  border-radius: 8px;
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
  min-width: 0;
}

.metric-tile.is-warning {
  background: var(--mist-amber-alert-bg);
  border-color: var(--mist-amber-alert-border);
}

.metric-label {
  font-size: 11.5px;
  color: var(--el-text-color-secondary);
}

.metric-value {
  font-size: 15px;
  font-weight: 650;
  color: var(--el-text-color-primary);
  line-height: 1.25;
}

.metric-tile.is-warning .metric-value {
  color: var(--mist-amber-strong);
}

.inline-notice {
  margin: 0;
  padding: 7px 10px;
  border-radius: 7px;
  font-size: 12px;
  line-height: 1.5;
}

.inline-notice.is-warning {
  background: var(--mist-amber-alert-bg);
  border: 1px solid var(--mist-amber-alert-border);
  color: var(--mist-amber-strong);
}

/* 曝光步进器。 */
.exposure-stepper {
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr) 36px;
  height: 34px;
  border: 1px solid var(--mist-border);
  border-radius: 8px;
  background: var(--mist-surface);
  overflow: hidden;
  transition:
    border-color 140ms ease,
    box-shadow 140ms ease;
}

.exposure-stepper:focus-within {
  border-color: var(--el-color-primary);
  box-shadow: 0 0 0 2px rgb(55 109 202 / 14%);
}

.exposure-stepper.is-disabled {
  background: var(--el-fill-color-light);
  opacity: 0.72;
}

.stepper-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 0;
  background: var(--mist-surface-subtle);
  color: var(--el-text-color-regular);
  cursor: pointer;
  transition:
    background-color 120ms ease,
    color 120ms ease;
}

.stepper-btn:first-child {
  border-right: 1px solid var(--mist-border-soft);
}

.stepper-btn:last-child {
  border-left: 1px solid var(--mist-border-soft);
}

.stepper-btn:hover:not(:disabled) {
  background: #eaf1fd;
  color: var(--el-color-primary);
}

.stepper-btn:disabled {
  cursor: not-allowed;
  opacity: 0.5;
}

.exposure-input {
  width: 100%;
  min-width: 0;
  border: 0;
  outline: none;
  background: transparent;
  text-align: center;
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

/* ROI 内嵌像素放大特写与 4 格坐标输入。 */
.roi-detail {
  margin: 0;
  border-radius: 8px;
  border: 1px solid #263347;
  background: #0d131d;
  overflow: hidden;
}

.roi-detail-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  height: 28px;
  padding: 0 9px;
  background: rgb(18 26 39 / 95%);
  border-bottom: 1px solid rgb(255 255 255 / 7%);
  font-size: 11.5px;
  color: #a4b7ce;
}

.zoom-switch {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  border-radius: 5px;
  background: rgb(255 255 255 / 6%);
}

.zoom-btn {
  height: 18px;
  padding: 0 7px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: #8fa4be;
  font-size: 11px;
  cursor: pointer;
}

.zoom-btn.active {
  background: #376dca;
  color: #fff;
  font-weight: 600;
}

.detail-scroll {
  height: 116px;
  overflow: auto;
  background: #0b1018;
}

.detail-scroll.is-fit {
  display: grid;
  place-items: center;
  overflow: hidden;
  padding: 6px;
}

/* 保留锐利像素边缘，适配模式下完整展示表屏数字，3× 模式可滚动查细节。 */
.detail-scroll canvas {
  display: block;
  max-width: none;
  image-rendering: pixelated;
}

.detail-scroll.is-fit canvas {
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.roi-fields {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
}

.coord-box {
  display: flex;
  align-items: center;
  height: 32px;
  padding: 0 6px 0 8px;
  border-radius: 7px;
  border: 1px solid var(--mist-border);
  background: var(--mist-surface);
  gap: 4px;
  min-width: 0;
  transition:
    border-color 140ms ease,
    box-shadow 140ms ease;
}

.coord-box:focus-within {
  border-color: var(--el-color-primary);
  box-shadow: 0 0 0 2px rgb(55 109 202 / 12%);
}

.coord-prefix {
  flex: none;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
}

.coord-box input {
  width: 100%;
  min-width: 0;
  border: 0;
  outline: none;
  background: transparent;
  font-size: 12.5px;
  color: var(--el-text-color-primary);
  text-align: right;
}

.coord-box input:disabled {
  color: var(--el-text-color-placeholder);
}

/* 窄坐标格隐藏原生微调箭头，避免 4 位像素值被遮挡，键盘上下键仍可微调。 */
.coord-box input::-webkit-inner-spin-button,
.coord-box input::-webkit-outer-spin-button {
  -webkit-appearance: none;
  margin: 0;
}

.write-roi-wrap {
  width: 100%;
}

.write-roi-btn {
  width: 100%;
}

.mini-action-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 24px;
  padding: 0 8px;
  border-radius: 6px;
  border: 1px solid var(--mist-border);
  background: var(--mist-surface);
  color: var(--el-text-color-regular);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition:
    color 140ms ease,
    border-color 140ms ease,
    background-color 140ms ease;
}

.mini-action-btn:hover:not(:disabled) {
  color: var(--el-color-primary);
  border-color: var(--el-color-primary-light-5);
  background: var(--el-color-primary-light-9);
}

.mini-action-btn:disabled {
  opacity: 0.48;
  cursor: not-allowed;
}

.is-copied,
.mini-action-btn.is-copied {
  color: var(--el-color-success) !important;
  border-color: var(--el-color-success-light-5) !important;
  background: var(--el-color-success-light-9) !important;
}

/* 底部吸底无损采图操作区。 */
.inspector-footer {
  flex: none;
  padding: 12px 16px 14px;
  border-top: 1px solid var(--mist-border-soft);
  background: #f8fafd;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.footer-limit {
  font-size: 11.5px;
  color: var(--el-text-color-secondary);
}

.capture-actions {
  display: grid;
  grid-template-columns: 1fr 1.35fr;
  gap: 8px;
}

.capture-actions :deep(.el-button) {
  width: 100%;
  height: 36px;
}

.burst-card {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 9px 10px;
  border-radius: 8px;
  background: var(--mist-surface);
  border: 1px solid var(--mist-border-soft);
}

.burst-card.is-active {
  border-color: var(--el-color-primary-light-5);
  background: #f4f8ff;
}

.burst-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.burst-status {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.burst-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--el-color-success);
}

.burst-card.is-active .burst-dot {
  background: var(--el-color-danger);
}

.burst-ratio {
  color: var(--el-text-color-secondary);
}

.burst-progress-track {
  height: 4px;
  border-radius: 999px;
  background: #e4ebf5;
  overflow: hidden;
}

.burst-progress-fill {
  height: 100%;
  border-radius: inherit;
  background: var(--el-color-success);
  transition: width 160ms ease;
}

.burst-card.is-active .burst-progress-fill {
  background: var(--el-color-primary);
}

.burst-dir {
  font-size: 11.5px;
  color: var(--el-text-color-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.burst-error {
  margin: 0;
  font-size: 12px;
  color: var(--el-color-danger);
  overflow-wrap: anywhere;
}

.feedback-pill {
  margin: 0;
  padding: 6px 9px;
  border-radius: 7px;
  background: var(--el-color-success-light-9);
  border: 1px solid var(--el-color-success-light-7);
  color: var(--el-color-success-dark-2);
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.directory-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  padding-top: 4px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.dir-icon {
  flex: none;
  color: var(--el-text-color-secondary);
}

.dir-path {
  flex: 1;
  min-width: 0;
  font-size: 11.5px;
  color: var(--el-text-color-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

@media (max-width: 1050px) {
  .debug-workbench {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: auto auto;
  }

  .inspector-body {
    overflow: visible;
  }
}
</style>

<style>
/* Element Plus 下拉浮层挂载在 body 下，使用专属 popper-class 控制双行设备项样式。 */
.camera-device-popper .el-select-dropdown__item {
  height: auto;
  padding-top: 6px;
  padding-bottom: 6px;
  line-height: 1.35;
}

.camera-device-popper .device-option {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.camera-device-popper .device-option-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.camera-device-popper .device-option-name {
  font-weight: 500;
  color: var(--el-text-color-primary);
}

.camera-device-popper .device-option-binding {
  font-size: 11.5px;
  color: var(--el-text-color-secondary);
  overflow: hidden;
  text-overflow: ellipsis;
}

.camera-size-popper .size-option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.camera-size-popper .size-config-badge {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 999px;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}

.roi-confirm-dialog .roi-confirm-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.roi-confirm-dialog .roi-confirm-summary {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 8px 16px;
  margin: 0;
  padding: 12px 14px;
  border-radius: 8px;
  background: var(--mist-surface-subtle);
  border: 1px solid var(--mist-border-soft);
  font-size: 13px;
}

.roi-confirm-dialog .roi-confirm-summary dt {
  color: var(--el-text-color-secondary);
}

.roi-confirm-dialog .roi-confirm-summary dd {
  margin: 0;
  text-align: right;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.roi-confirm-dialog .roi-confirm-summary .roi-confirm-old {
  color: var(--el-text-color-secondary);
  font-weight: 500;
}

.roi-confirm-dialog .roi-confirm-summary .roi-confirm-new {
  color: var(--el-color-primary);
}
</style>
