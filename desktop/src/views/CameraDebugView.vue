<script setup lang="ts">
import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  ref,
  shallowRef,
  watch,
} from 'vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import { runtime } from '../composables/useRuntime'
import { api, errorText } from '../lib/api'
import {
  cameraSizes,
  clampRegion,
  fetchCameraFrame,
  type BurstState,
  type CameraCatalog,
  type CameraRegion,
  type CameraSize,
  type FrameState,
} from '../lib/cameraDebug'
import CameraPreviewCanvas from '../components/CameraPreviewCanvas.vue'

// 记住当前标签和页面选中的相机设置。
const tab = ref<'frequency' | 'belt'>('frequency')
const catalog = ref<CameraCatalog>()
const selected = ref('')
const sizeIndex = ref(0)
const exposure = ref(-6)

// 保存已经确定的选框。
const roi = ref<CameraRegion | null>(null)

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

// 保存页面要显示的操作结果。
const feedback = ref('')
const error = ref('')
const native = isTauri()

// 监测占用相机或设备还没清理完时，禁止启动调试预览。
const monitoring = computed(
  () =>
    !!runtime.value &&
    (runtime.value.cleanup_failed ||
      ['starting', 'running', 'stopping'].includes(runtime.value.status)),
)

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

const ownerStorageKey = 'beltvision.camera-debug.owner'
let active = false

// 分别给设备刷新和按钮操作计数，迟到的旧结果可以据此识别。
let catalogVersion = 0
let controlsVersion = 0

// 留好取图和查询进度的定时器，关预览时可以一并取消。
let timer: ReturnType<typeof setTimeout> | undefined
let heartbeat: ReturnType<typeof setTimeout> | undefined
let controller: AbortController | undefined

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
    const previous = sessionStorage.getItem(ownerStorageKey)
    if (!owner.value && previous) await releaseSession(previous)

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
    // 把当前选框发给后台，后台用它来计算画面读数。
    const frame = await fetchCameraFrame(
      '/camera-debug/sessions/' + key + '/frame',
      roi.value,
      signal,
    )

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
      if (owner.value === key) feedback.value = '已保存 ' + filename
    } else if (action === 'exposure') {
      // 把输入框里的曝光值交给读图线程。
      await api(path + '/exposure', {
        method: 'PUT',
        body: JSON.stringify({ exposure: exposure.value }),
      })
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
    if (owner.value === key) error.value = errorText(reason)
  } finally {
    // 只为本次预览恢复按钮。
    if (owner.value === key) {
      controlsVersion++
      busy.value = false
    }
  }
}

/** 提交曝光输入框里的整数。 */
function editExposure(event: Event) {
  const input = event.target as HTMLInputElement
  const value = input.valueAsNumber

  // 相机接口只接受有符号 32 位整数。
  if (Number.isInteger(value) && value >= -2147483648 && value <= 2147483647) {
    exposure.value = value
    if (owner.value) void runCommand('exposure')
  } else {
    // 输入无效时，把框内文字还原成上次的值。
    input.value = String(exposure.value)
    error.value = '请输入有效的整数曝光步进。'
  }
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

/** 把页面显示的参数复制到剪贴板。 */
async function copyValue(value: string) {
  try {
    await navigator.clipboard.writeText(value)
    feedback.value = '已复制 ' + value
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

/** 第一次打开或从其他页面返回时刷新设备列表。 */
function enterPage() {
  if (active) return
  active = true
  if (tab.value === 'frequency') void refreshDevices()
}

/** 离开页面时关闭它占用的相机。 */
function leavePage() {
  active = false
  catalogVersion++
  void closePreview(true)
}

/** 窗口刷新或关闭时也发送关闭预览的请求。 */
function handlePageHide() {
  void closePreview(true)
}

// 切到皮带相机时，结束频率相机预览。
watch(tab, (value) => {
  if (value === 'belt') {
    catalogVersion++
    void closePreview()
  } else if (active) void refreshDevices()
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
})

// KeepAlive 会保留页面，切换导航时用这两个回调处理进出。
onActivated(enterPage)
onDeactivated(leavePage)

// 页面彻底销毁时移除窗口监听。
onBeforeUnmount(() => {
  leavePage()
  window.removeEventListener('pagehide', handlePageHide)
})
</script>

<template>
  <section class="camera-debug">
    <div class="camera-tabs" role="tablist" aria-label="相机类别">
      <button role="tab" :aria-selected="tab === 'frequency'" @click="tab = 'frequency'">
        频率相机
      </button>
      <button role="tab" :aria-selected="tab === 'belt'" @click="tab = 'belt'">皮带相机</button>
    </div>
    <p v-if="tab === 'belt'" role="tabpanel" class="camera-card">皮带相机调试待接入</p>
    <div v-else role="tabpanel">
      <div class="camera-card device-bar">
        <label
          >摄像头<select v-model="selected" :disabled="locked" @change="changeCamera">
            <option v-if="!catalog?.devices.length" value="">未发现摄像头</option>
            <option
              v-for="device in catalog?.devices"
              :key="device.binding"
              :value="device.binding"
            >
              {{ device.name }}
              {{ device.machine_name ? '[已绑定：' + device.machine_name + ']' : '[未绑定]' }} ·
              {{ device.binding }}
            </option>
          </select></label
        >
        <button :disabled="loading || locked" @click="refreshDevices">
          {{ loading ? '正在刷新' : '刷新设备' }}
        </button>
        <label
          >分辨率<select v-model="sizeIndex" :disabled="locked" @change="changeCamera">
            <option v-for="(option, index) in cameraSizes" :key="index" :value="index">
              {{ option.join('×') }}
            </option>
          </select></label
        >
        <button
          v-if="!owner"
          class="primary"
          :disabled="monitoring || !selected || loading || locked"
          @click="openPreview"
        >
          开始预览
        </button>
        <button v-else :disabled="busy" @click="closePreview()">关闭预览</button>
        <div v-if="selectedDevice" class="binding-line">
          <span>固定绑定标识</span><code>{{ selected }}</code>
          <button @click="copyValue(selected)">复制标识</button>
        </div>
      </div>
      <p v-if="monitoring" class="notice" role="status">监测运行中，请先停止监测</p>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div class="camera-workspace">
        <div class="camera-card">
          <div class="card-heading">
            <h2>实时预览</h2>
            <label><input v-model="grid" type="checkbox" /> 水平参考线</label>
          </div>
          <CameraPreviewCanvas
            :image="image"
            :size="size"
            :roi="roi"
            :grid="grid"
            :locked="locked"
            @select="selectRegion"
          />
        </div>
        <aside class="camera-card camera-settings">
          <h2>画面参数</h2>
          <dl class="metrics">
            <dt>实际分辨率</dt>
            <dd>{{ metrics ? size.join('×') : '—' }}</dd>
            <dt>实测帧率</dt>
            <dd>{{ metrics ? metrics.fps.toFixed(1) + ' FPS' : '—' }}</dd>
            <dt>清晰度参考</dt>
            <dd>{{ metrics?.sharpness ?? '—' }}</dd>
            <dt title="保存范围内 B、G、R 均 ≥ 245 的像素超过 1% 时提示">高光过曝</dt>
            <dd>
              {{
                metrics
                  ? metrics.highlight_count +
                    ' 像素 · ' +
                    (100 * metrics.highlight_ratio).toFixed(2) +
                    '%'
                  : '—'
              }}
            </dd>
          </dl>
          <p v-if="metrics?.overexposed" role="alert" class="notice">
            高光过曝，请降低曝光并检查数字是否发白。
          </p>
          <p v-if="mismatch" class="notice">
            当前{{ size.join('×') }} 与系统配置 {{ catalog?.configured_size.join('×') }} 不一致。
          </p>
          <label class="inline-field"
            >手动曝光步进<input
              type="number"
              step="1"
              :value="exposure"
              :disabled="locked"
              @change="editExposure"
          /></label>
          <div class="button-row">
            <span>驱动回读 {{ metrics?.readback ?? '—' }}</span
            ><button @click="copyValue(String(exposure))">复制曝光</button>
          </div>
          <p v-if="metrics?.exposure_warning" class="muted">{{ metrics.exposure_warning }}</p>

          <!-- 正在编辑的数字框保留输入的文字，其他数字框显示已确定的选框。 -->
          <h2>保存范围 · {{ roi ? 'ROI 区域' : '全幅' }}</h2>
          <div class="roi-fields">
            <label v-for="(field, index) in regionFields" :key="field"
              >{{ field }}
              <input
                type="number"
                step="1"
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
          <div class="button-row">
            <button :disabled="!image" @click="copyValue('[' + coordinates.join(', ') + ']')">
              复制 ROI
            </button>
            <button :disabled="!roi || locked" @click="selectRegion(null)">清除 ROI</button>
          </div>
          <section class="save-panel">
            <div class="button-row">
              <h2>无损采图</h2>
              <button :disabled="!image || busy" @click="runCommand('snapshot')">单张截图</button>
              <button
                v-if="!burst?.active"
                class="primary"
                :disabled="!image || busy"
                @click="runCommand('start')"
              >
                开始 20fps 连拍
              </button>
              <button v-else :disabled="busy" @click="runCommand('stop')">停止连拍</button>
              <span class="muted">最多 30 秒或 600 张</span>
            </div>
            <p v-if="burst">
              {{ burst.active ? '连拍中' : '连拍结束' }} · {{ burst.frame_count }} 张 ·
              {{ burst.directory }}
            </p>
            <p v-if="burst?.error" role="alert" class="error">{{ burst.error }}</p>

            <!-- 桌面程序可以打开样本目录，浏览器提供复制路径的按钮。 -->
            <div v-if="catalog" class="button-row">
              <span>保存目录</span><code>{{ catalog.directory }}</code>
              <button v-if="native" @click="openDirectory">打开保存目录</button>
              <button v-else @click="copyValue(catalog.directory)">复制保存目录</button>
            </div>
            <p v-if="feedback" role="status">{{ feedback }}</p>
          </section>
        </aside>
      </div>
    </div>
  </section>
</template>

<style scoped>
.camera-debug {
  color: #23364b;
  font-size: 14px;
}
.camera-tabs,
.button-row,
.device-bar,
.binding-line,
.card-heading,
.inline-field {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.camera-tabs {
  gap: 3px;
  margin-bottom: 12px;
}
.camera-debug button,
.camera-debug input,
.camera-debug select {
  font: inherit;
}
.camera-debug button,
.camera-debug select,
.camera-debug input[type='number'] {
  min-height: 32px;
  border: 1px solid #ccd7e2;
  border-radius: 5px;
  background: white;
  color: inherit;
  padding: 3px 9px;
}
.camera-debug button {
  cursor: pointer;
}
.camera-debug button:hover:enabled {
  border-color: #5585bd;
}
.camera-debug button:disabled {
  opacity: 0.5;
  cursor: default;
}
.camera-debug .primary,
.camera-tabs [aria-selected='true'] {
  background: #285d9b;
  color: white;
  border-color: #285d9b;
}
.camera-card {
  background: white;
  border: 1px solid #dbe3ec;
  border-radius: 9px;
  padding: 16px;
  min-width: 0;
}
.camera-card h2 {
  margin: 0;
  font-size: 16px;
}
.device-bar label,
.roi-fields label {
  display: grid;
  gap: 4px;
}
.device-bar {
  align-items: end;
}
.device-bar label:first-child {
  flex: 1 1 300px;
  min-width: 0;
}
.device-bar select {
  width: 100%;
}
.binding-line {
  flex-basis: 100%;
}
.camera-debug code,
.save-panel p {
  overflow-wrap: anywhere;
}
.camera-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 0.47fr);
  gap: 12px;
  margin: 12px 0;
  align-items: start;
}
.card-heading {
  justify-content: space-between;
  margin-bottom: 12px;
}
.camera-settings {
  display: grid;
  gap: 12px;
}
.metrics {
  display: grid;
  grid-template-columns: auto 1fr;
  margin: 0;
  gap: 7px;
}
.metrics dd {
  text-align: right;
  margin: 0;
  font-variant-numeric: tabular-nums;
}
.roi-fields {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
}
.roi-fields input {
  width: 100%;
  min-width: 0;
  box-sizing: border-box;
}
.inline-field input {
  width: 86px;
}
.save-panel {
  border-top: 1px solid #dbe3ec;
  padding-top: 12px;
  display: grid;
  gap: 10px;
}
.camera-settings p,
.save-panel p {
  margin: 0;
}
.muted {
  color: #52677d;
}
.notice,
.error {
  padding: 8px 10px;
  border-radius: 4px;
  background: #fff2d5;
  color: #774500;
}
.error {
  background: #fff0ef;
  color: #a43127;
}
@media (max-width: 800px) {
  .camera-workspace {
    grid-template-columns: 1fr;
  }
}
</style>
