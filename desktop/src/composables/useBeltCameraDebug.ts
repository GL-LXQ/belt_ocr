import { computed, ref, shallowRef, watch, type Ref } from 'vue'
import { invoke } from '@tauri-apps/api/core'
import { ElMessage } from 'element-plus'
import { api, errorText } from '../lib/api'
import {
  alignBeltRoi,
  beltDebugPath,
  fitMotionBand,
  minimumMotionHeight,
  roiNodes,
  type BeltCameraCatalog,
  type BeltCameraMode,
  type BeltCameraState,
  type BeltRoiNode,
  type MotionBand,
  type SavedBeltMachine,
} from '../lib/beltCameraDebug'
import {
  fetchCameraFrame,
  type BurstState,
  type CameraRegion,
  type CameraSize,
} from '../lib/cameraDebug'

const beltOwnerKey = 'beltvision.camera-debug.belt-owner'
type SaveKind = 'roi' | 'fps'
type OpticsField = 'exposure_us' | 'gain_db'
type CopyKey = 'serial' | 'optics' | 'directory'
type NumericField = 'fps' | 'roi-fps' | OpticsField | BeltRoiNode | 'band-0' | 'band-1'

/** 管理皮带预览租约、画布选区和机台写入，供调试页的皮带标签使用。 */
export function useBeltCameraDebug(monitoring: Ref<boolean>) {
  const catalog = ref<BeltCameraCatalog>()
  const selected = ref('')
  const owner = ref('')
  const loading = ref(false)
  const busy = ref(false)
  const error = ref('')
  const feedback = ref('')
  const copied = ref<CopyKey>()
  const preview = shallowRef<BeltCameraState>()
  const metrics = shallowRef<BeltCameraState>()
  const image = shallowRef<ImageBitmap | null>(null)
  const burst = ref<BurstState | null>(null)
  const grid = ref(false)
  const roi = ref<CameraRegion | null>(null)
  const band = ref<MotionBand | null>(null)
  const roiTarget = ref(80)
  const numericDraft = shallowRef<{ field: NumericField; text: string }>()
  const saveKind = ref<SaveKind | null>(null)
  const saveError = ref('')

  let active = false
  let catalogVersion = 0
  let controlVersion = 0
  let nextFrame: ReturnType<typeof setTimeout> | undefined
  let heartbeat: ReturnType<typeof setTimeout> | undefined
  let copyTimer: ReturnType<typeof setTimeout> | undefined
  let controller: AbortController | undefined

  const device = computed(() =>
    catalog.value?.devices.find(({ serial }) => serial === selected.value),
  )
  const locked = computed(() => busy.value || !!burst.value?.active)
  const fullMode = computed(() => preview.value?.mode !== 'roi')
  const editable = computed(() => fullMode.value && !locked.value && !!image.value)
  const size = computed<CameraSize>(() =>
    preview.value ? [preview.value.width, preview.value.height] : [640, 480],
  )
  const coordinates = computed<CameraRegion>(() => roi.value ?? [0, 0, ...size.value])
  const detail = computed<CameraRegion | null>(() => {
    if (!roi.value) return null
    return fullMode.value ? roi.value : [0, 0, ...size.value]
  })
  const overlayBand = computed<MotionBand | null>(() => {
    if (!band.value || !roi.value) return null
    const offset = fullMode.value ? 0 : roi.value[1]
    return [band.value[0] - offset, band.value[1] - offset]
  })
  const needsRoiSync = computed(() => !!roi.value && roi.value.join() !== device.value?.roi?.join())
  const canSaveRegion = computed(
    () =>
      !!device.value?.machine_name && !!roi.value && !!band.value && !!image.value && !locked.value,
  )
  const canSaveFps = computed(() => {
    const target = preview.value?.target_fps
    const readback = preview.value?.readback_fps
    return (
      canSaveRegion.value &&
      !fullMode.value &&
      target != null &&
      readback != null &&
      Math.abs(readback - target) <= target * 0.0001
    )
  })

  function sessionPath(key: string) {
    return beltDebugPath + '/sessions/' + key
  }

  async function releaseSession(key: string, keepalive = false) {
    await api(sessionPath(key), { method: 'DELETE', keepalive })
    if (!keepalive && sessionStorage.getItem(beltOwnerKey) === key)
      sessionStorage.removeItem(beltOwnerKey)
  }

  async function releaseStored() {
    const previous = sessionStorage.getItem(beltOwnerKey)
    if (!owner.value && previous) await releaseSession(previous)
  }

  async function refreshDevices() {
    if (!active || monitoring.value || loading.value || locked.value) return
    const version = ++catalogVersion
    loading.value = true
    error.value = ''
    try {
      await releaseStored()
      if (version !== catalogVersion || monitoring.value) return
      const result = await api<BeltCameraCatalog>(beltDebugPath + '/devices')
      if (version !== catalogVersion) return
      catalog.value = result
      if (!owner.value && !result.devices.some(({ serial }) => serial === selected.value))
        selected.value = result.devices[0]?.serial ?? ''
    } catch (reason) {
      if (version === catalogVersion) error.value = errorText(reason)
    } finally {
      if (version === catalogVersion) loading.value = false
    }
  }

  function clearImage() {
    image.value?.close()
    image.value = null
    metrics.value = undefined
  }

  function closePreview(keepalive = false) {
    const key = owner.value
    owner.value = ''
    controlVersion++
    controller?.abort()
    clearTimeout(nextFrame)
    clearTimeout(heartbeat)
    clearImage()
    preview.value = undefined
    roi.value = band.value = null
    numericDraft.value = undefined
    burst.value = null
    saveKind.value = null
    busy.value = false
    if (key)
      return releaseSession(key, keepalive).catch((reason) => {
        if (active && !keepalive && !owner.value) error.value = errorText(reason)
      })
  }

  function enter() {
    active = true
    void refreshDevices()
  }

  function leave(keepalive = false) {
    active = false
    catalogVersion++
    loading.value = false
    clearTimeout(copyTimer)
    copied.value = undefined
    return closePreview(keepalive)
  }

  watch(monitoring, (occupied) => {
    if (!active) return
    if (occupied) {
      catalogVersion++
      loading.value = false
      error.value = ''
      void closePreview()
    } else void refreshDevices()
  })

  async function pollFrame(key: string, signal: AbortSignal) {
    const version = controlVersion
    try {
      const frame = await fetchCameraFrame<BeltCameraState>(sessionPath(key) + '/frame', signal)
      if (
        signal.aborted ||
        owner.value !== key ||
        version !== controlVersion ||
        frame.state.mode !== preview.value?.mode
      ) {
        frame.image.close()
        return
      }
      image.value?.close()
      image.value = frame.image
      metrics.value = frame.state
      burst.value = frame.state.burst
      if (!busy.value) {
        // 帧率设置失败后，新帧会报告回退后的读回状态。
        const { readback_fps, fps_range, warnings } = frame.state
        preview.value = { ...preview.value!, readback_fps, fps_range, warnings }
      }
    } catch (reason) {
      if (!signal.aborted && owner.value === key && version === controlVersion && !busy.value) {
        error.value = errorText(reason)
        void closePreview()
      }
    } finally {
      if (!signal.aborted && owner.value === key)
        nextFrame = setTimeout(() => void pollFrame(key, signal), 80)
    }
  }

  async function pollStatus(key: string, signal: AbortSignal) {
    const version = controlVersion
    try {
      const state = await api<BeltCameraState>(sessionPath(key) + '/status', { signal })
      if (!signal.aborted && owner.value === key && version === controlVersion)
        burst.value = state.burst
    } catch (reason) {
      if (!signal.aborted && owner.value === key && version === controlVersion && !busy.value) {
        error.value = errorText(reason)
        void closePreview()
      }
    } finally {
      if (!signal.aborted && owner.value === key)
        heartbeat = setTimeout(() => void pollStatus(key, signal), 3000)
    }
  }

  /** 打开当前相机，从后端回显已校验的机台选区。 */
  async function openPreview() {
    if (!active || !selected.value || monitoring.value || loading.value || locked.value) return
    const previous = closePreview()
    const key = crypto.randomUUID()
    owner.value = key
    sessionStorage.setItem(beltOwnerKey, key)
    error.value = feedback.value = ''
    busy.value = true
    try {
      await previous
      if (owner.value !== key) return
      const state = await api<BeltCameraState>(sessionPath(key), {
        method: 'PUT',
        body: JSON.stringify({ serial: selected.value }),
      })
      if (owner.value !== key) {
        await releaseSession(key)
        return
      }
      preview.value = state
      roi.value = state.roi
      band.value = state.motion_band
      roiTarget.value = state.roi_target_fps
      controller = new AbortController()
      const { signal } = controller
      heartbeat = setTimeout(() => void pollStatus(key, signal), 3000)
      void pollFrame(key, signal)
    } catch (reason) {
      if (owner.value === key) {
        error.value = errorText(reason)
        void closePreview()
      }
    } finally {
      if (owner.value === key) busy.value = false
    }
  }

  function changeCamera() {
    if (owner.value) void openPreview()
  }

  function selectRegion(region: CameraRegion | null, previousBand = band.value) {
    if (!editable.value) return
    roi.value = region ? alignBeltRoi(region, preview.value!.geometry) : null
    band.value = roi.value ? fitMotionBand(previousBand, roi.value) : null
  }

  // 取图会反复刷新视图，输入框在提交前只显示正在编辑的文字。
  function numericValue(field: NumericField, value: number | null | undefined) {
    return numericDraft.value?.field === field ? numericDraft.value.text : (value ?? '')
  }

  function stageNumber(field: NumericField, event: Event) {
    numericDraft.value = { field, text: (event.target as HTMLInputElement).value }
  }

  function takeNumberInput(field: NumericField, event: Event) {
    if (numericDraft.value?.field !== field) return
    // change 后的 blur 只结束焦点，避免重复提交。
    numericDraft.value = undefined
    return event.target as HTMLInputElement
  }

  function editRegion(index: number, event: Event) {
    const input = takeNumberInput(roiNodes[index], event)
    if (!input) return
    if (Number.isFinite(input.valueAsNumber)) {
      const region: CameraRegion = [...coordinates.value]
      region[index] = input.valueAsNumber
      selectRegion(region)
    }
    input.value = String(coordinates.value[index])
  }

  function setBandEdge(index: 0 | 1, value: number) {
    if (!editable.value || !roi.value || !band.value) return
    const [, top, , height] = roi.value
    const [start, end] = band.value
    band.value =
      index === 0
        ? [Math.max(top, Math.min(end - minimumMotionHeight, Math.round(value))), end]
        : [start, Math.max(start + minimumMotionHeight, Math.min(top + height, Math.round(value)))]
  }

  function editBand(index: 0 | 1, event: Event) {
    const input = takeNumberInput(`band-${index}`, event)
    if (!input) return
    if (Number.isFinite(input.valueAsNumber)) setBandEdge(index, input.valueAsNumber)
    input.value = String(band.value?.[index] ?? '')
  }

  /** 串行提交当前预览的命令，忽略切页后返回的旧结果。 */
  async function runCommand<T>(
    endpoint: string,
    method: string,
    body: object | undefined,
    apply: (result: T) => void,
    writing = false,
  ) {
    const key = owner.value
    if (!key || busy.value) return
    busy.value = true
    controlVersion++
    error.value = saveError.value = ''
    try {
      const result = await api<T>(sessionPath(key) + endpoint, {
        method,
        ...(body && { body: JSON.stringify(body) }),
      })
      if (owner.value === key) apply(result)
    } catch (reason) {
      if (owner.value === key) {
        if (writing) saveError.value = errorText(reason)
        else error.value = errorText(reason)
      }
    } finally {
      if (owner.value === key) {
        controlVersion++
        busy.value = false
      }
    }
  }

  /** 将选框和目标帧率交给相机，收到硬件确认后再更新画面模式。 */
  async function switchMode(mode: BeltCameraMode) {
    if (
      locked.value ||
      !image.value ||
      mode === preview.value?.mode ||
      (mode === 'roi' && !roi.value)
    )
      return
    const body =
      mode === 'full'
        ? { mode }
        : { mode, roi: roi.value, motion_band: band.value, target_fps: roiTarget.value }
    await runCommand<BeltCameraState>('/mode', 'PUT', body, (state) => {
      clearImage()
      numericDraft.value = undefined
      preview.value = state
      if (state.mode === 'roi') {
        roi.value = state.roi
        band.value = state.motion_band
        roiTarget.value = state.roi_target_fps
      }
    })
  }

  async function setFps(target: number | null) {
    if (locked.value || !image.value) return
    await runCommand<BeltCameraState>('/fps', 'PUT', { target_fps: target }, (state) => {
      preview.value = state
      if (state.mode === 'roi' && state.target_fps != null) roiTarget.value = state.target_fps
    })
  }

  async function editFps(event: Event, roiOnly = false) {
    const input = takeNumberInput(roiOnly ? 'roi-fps' : 'fps', event)
    if (!input) return
    const target = input.valueAsNumber
    if (Number.isFinite(target) && target > 0) {
      if (roiOnly) roiTarget.value = target
      else await setFps(target)
    } else if (!input.value && !input.validity.badInput && fullMode.value && !roiOnly) {
      await setFps(null)
    } else error.value = '请输入大于零的目标帧率。'
    input.value = String((roiOnly ? roiTarget.value : preview.value?.target_fps) ?? '')
  }

  async function setOptics(
    body: Partial<Record<OpticsField, number>> & {
      restore?: true
      strobe_enabled?: boolean
    },
  ) {
    if (locked.value || !image.value) return
    await runCommand<BeltCameraState>('/optics', 'PUT', body, (state) => {
      preview.value = state
    })
  }

  async function editOptics(field: OpticsField, event: Event) {
    const input = takeNumberInput(field, event)
    if (!input) return
    if (Number.isFinite(input.valueAsNumber)) await setOptics({ [field]: input.valueAsNumber })
    input.value = String(preview.value?.optics[field]?.value ?? '')
  }

  function snapshot() {
    void runCommand<string>('/snapshot', 'POST', undefined, (filename) => {
      feedback.value = '已保存 ' + filename
      ElMessage.success('已保存单张截图')
    })
  }

  function record(start: boolean) {
    void runCommand<BurstState | null>(
      '/burst',
      start ? 'POST' : 'DELETE',
      start ? { roi: roi.value, motion_band: band.value } : undefined,
      (state) => {
        burst.value = state
      },
    )
  }

  function openSave(kind: SaveKind) {
    if (!(kind === 'fps' ? canSaveFps.value : canSaveRegion.value)) return
    saveError.value = ''
    saveKind.value = kind
  }

  function confirmSave() {
    const kind = saveKind.value
    if (!kind || !(kind === 'fps' ? canSaveFps.value : canSaveRegion.value)) return
    const body = {
      roi: roi.value,
      motion_band: band.value,
      ...(kind === 'fps' && { sync_roi: needsRoiSync.value }),
    }
    void runCommand<SavedBeltMachine>(
      '/machine-' + kind,
      'PUT',
      body,
      (saved) => {
        Object.assign(device.value!, saved)
        if (preview.value && (kind === 'roi' || body.sync_roi))
          preview.value = { ...preview.value, saved_roi_warning: '' }
        saveKind.value = null
        feedback.value =
          kind === 'fps'
            ? `已写入${saved.machine_name}固定帧率 ${saved.capture_fps} FPS`
            : `已写入${saved.machine_name} ROI 与位移条带`
        ElMessage.success(feedback.value)
      },
      true,
    )
  }

  async function copyValue(value: string, key: CopyKey, label: string) {
    try {
      await navigator.clipboard.writeText(value)
      copied.value = key
      clearTimeout(copyTimer)
      copyTimer = setTimeout(() => {
        copied.value = undefined
      }, 1200)
      ElMessage.success('已复制' + label)
    } catch (reason) {
      error.value = '复制失败：' + errorText(reason)
    }
  }

  async function openDirectory(native: boolean) {
    try {
      if (native) await invoke('open_camera_debug_folder', { camera: 'belt' })
      else {
        const directory =
          catalog.value?.directory ??
          (await api<{ directory: string }>(beltDebugPath + '/directory')).directory
        await copyValue(directory, 'directory', '保存目录')
      }
    } catch (reason) {
      error.value = errorText(reason)
    }
  }

  return {
    catalog,
    selected,
    owner,
    loading,
    busy,
    error,
    feedback,
    copied,
    preview,
    metrics,
    image,
    burst,
    grid,
    roi,
    band,
    roiTarget,
    saveKind,
    saveError,
    device,
    locked,
    fullMode,
    editable,
    size,
    coordinates,
    detail,
    overlayBand,
    needsRoiSync,
    canSaveRegion,
    canSaveFps,
    releaseStored,
    refreshDevices,
    closePreview,
    enter,
    leave,
    openPreview,
    changeCamera,
    selectRegion,
    numericValue,
    stageNumber,
    editRegion,
    setBandEdge,
    editBand,
    switchMode,
    setFps,
    editFps,
    setOptics,
    editOptics,
    snapshot,
    record,
    openSave,
    confirmSave,
    copyValue,
    openDirectory,
  }
}
