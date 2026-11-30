<script setup lang="ts">
import {
  computed,
  inject,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  ref,
  watch,
} from 'vue'
import { routerKey } from 'vue-router'
import OverviewUpperDeck from '../components/OverviewUpperDeck.vue'
import OverviewStation from '../components/OverviewStation.vue'
import OverviewDiagnostics from '../components/OverviewDiagnostics.vue'
import RuntimeAlertBanner from '../components/RuntimeAlertBanner.vue'
import { runtime } from '../composables/useRuntime'
import { useOverviewFeed } from '../composables/useOverviewFeed'
import {
  nextTourSlot,
  tourDurationMs,
  type OverviewPeriod,
  type OverviewScope,
  type OverviewSlotMachine,
} from '../lib/overview'
import {
  createOverviewTwinEngine,
  type CameraPreset,
  type FrameLimit,
  type OverviewTwinEngine,
  type RenderQuality,
} from '../lib/overviewTwinEngine'

const router = inject(routerKey, null)
const period = ref<OverviewPeriod>('today')
const focus = ref<OverviewScope>(null)
const paused = ref(true),
  fallback = ref(false),
  warRoom = ref(false),
  touring = ref(false)
const showCharts = ref(true),
  showControls = ref(false),
  showLabels = ref(true)
const quality = ref<RenderQuality>('high'),
  frameLimit = ref<FrameLimit>(60),
  capacity = ref(3),
  agvPaused = ref(false)
const camera = ref<CameraPreset | 'focus'>('overview')
const cameraOptions: { key: CameraPreset; name: string }[] = [
  { key: 'overview', name: '全景' },
  { key: 'machines', name: '机台' },
  { key: 'racks', name: '货架' },
  { key: 'agv', name: 'AGV 跟随' },
]
const limits: FrameLimit[] = [30, 60, 0]
const calls = ref(0),
  fps = ref(0)
const root = ref<HTMLElement>(),
  container = ref<HTMLElement>()
const labels = new Map<number, InstanceType<typeof OverviewStation>>()
const locked = ref(new Map<number, number>())
const lockTimers = new Map<number, ReturnType<typeof setTimeout>>()
let engine: OverviewTwinEngine | null = null
let observer: ResizeObserver | undefined
let active = false

const { summary, slots, error, refresh } = useOverviewFeed(period, paused, {
  commit(index) {
    engine?.showCommit(index)
    const id = slots.value[index - 1].machineId!
    locked.value.set(index, id)
    clearTimeout(lockTimers.get(index))
    lockTimers.set(
      index,
      setTimeout(() => {
        locked.value.delete(index)
        lockTimers.delete(index)
      }, 1150),
    )
  },
  ocr(index) {
    engine?.sweepOcr(index)
  },
})
const current = computed(() =>
  !error.value && summary.value?.period === period.value ? summary.value : null,
)
const selected = computed(() => (focus.value == null ? null : slots.value[focus.value - 1]))
const notices = computed(() =>
  (runtime.value?.machines.length ?? 0) > 3 ? ['总览仅展示并统计前 3 台在册机台'] : [],
)
function stage(slot: OverviewSlotMachine) {
  return slot.stage === 'idle' && locked.value.get(slot.slotIndex) === slot.machineId
    ? 'locked'
    : slot.stage
}
watch(
  slots,
  (value) => {
    if (!touring.value && focus.value !== null && !value[focus.value - 1]?.configured) select(null)
    if (!paused.value) engine?.syncSlots(value)
  },
  { flush: 'sync' },
)

function select(index: OverviewScope) {
  focus.value = index
  camera.value = index === null ? 'overview' : 'focus'
  engine?.setSelectedMachine(index)
}
function choose(index: OverviewScope) {
  if (index !== null && !slots.value[index - 1]?.configured) return
  if (touring.value) {
    touring.value = false
    engine?.setTouring(false)
  }
  select(index)
}
function toggleTour() {
  touring.value = !touring.value
  engine?.setTouring(touring.value)
  if (touring.value) select(nextTourSlot(slots.value, focus.value))
}
watch(
  [touring, paused],
  ([tour, inactive], _, cleanup) => {
    if (!tour || inactive) return
    const timer = setInterval(() => select(nextTourSlot(slots.value, focus.value)), tourDurationMs)
    cleanup(() => clearInterval(timer))
  },
  { flush: 'sync' },
)

function openHistory(slot: OverviewSlotMachine | null, pending: boolean) {
  const query: Record<string, string> = {}
  if (slot?.machineId != null) query.machine_id = String(slot.machineId)
  if (pending) query.review_status = 'pending'
  void router?.push({ path: '/history', query })
}
function openAbnormal(slot: OverviewSlotMachine) {
  void router?.push({ path: '/abnormal', query: { machine_id: String(slot.machineId) } })
}
function setPreset(preset: CameraPreset) {
  choose(null)
  camera.value = preset
  engine?.setCameraPreset(preset)
}
function setQuality(value: RenderQuality) {
  quality.value = value
  engine?.setQuality(value)
}
watch(frameLimit, (value) => engine?.setFrameLimit(value))
watch(agvPaused, (value) => engine?.setAgvPaused(value))
watch(showLabels, (value) => engine?.setLabels(value))
watch(capacity, (value) => engine?.setCapacity(value))

async function setWarRoom(value: boolean) {
  warRoom.value = value
  try {
    if (value && !document.fullscreenElement) await root.value?.requestFullscreen?.()
    else if (!value && document.fullscreenElement) await document.exitFullscreen?.()
  } catch {
    // 未授予原生全屏的桌面 WebView 使用固定定位的大屏容器。
  }
  engine?.resize()
}
function fullscreenChanged() {
  if (!document.fullscreenElement) warRoom.value = false
  engine?.resize()
}
function keydown(event: KeyboardEvent) {
  if (
    paused.value ||
    event.defaultPrevented ||
    event.altKey ||
    event.ctrlKey ||
    event.metaKey ||
    event.repeat
  )
    return
  // Element Plus 的关闭弹窗仍可能留在 DOM 中，只隔离当前显示的模态层。
  const modals = document.querySelectorAll<HTMLElement>('[aria-modal="true"]')
  if (
    document.querySelector('dialog:modal') ||
    Array.from(modals).some((modal) => modal.getClientRects().length > 0)
  )
    return
  const target = event.target as HTMLElement | null
  if (target?.closest?.('input, textarea, select, [contenteditable=true]')) {
    if (event.key !== 'Escape' || !showControls.value || !target.closest('.settings')) return
    // 原生下拉列表展开时，第一次 Esc 留给浏览器收起选项。
    if (
      target instanceof HTMLSelectElement &&
      globalThis.CSS?.supports('selector(select:open)') &&
      target.matches(':open')
    )
      return
  }
  if (event.key === 'Escape') {
    if (showControls.value) showControls.value = false
    else if (focus.value !== null || touring.value) choose(null)
    else if (warRoom.value) void setWarRoom(false)
  } else if (event.key === ' ' && !target?.closest?.('button')) {
    event.preventDefault()
    toggleTour()
  } else if (event.key.toLowerCase() === 'f') void setWarRoom(!warRoom.value)
  else if (/^[123]$/.test(event.key)) choose(Number(event.key))
  else if (event.key === '0') choose(null)
}
function syncActivity() {
  const inactive = !active || document.hidden
  if (paused.value === inactive) return
  paused.value = inactive
  if (paused.value) {
    engine?.pause()
    for (const timer of lockTimers.values()) clearTimeout(timer)
    lockTimers.clear()
    locked.value.clear()
  } else {
    engine?.syncSlots(slots.value)
    engine?.resume()
  }
}
function contextLost(event: Event) {
  event.preventDefault()
  engine?.dispose()
  engine = null
  fallback.value = true
}
function mountEngine() {
  if (engine) return
  const restoring = fallback.value
  engine = createOverviewTwinEngine(container.value!, slots.value, {
    onSelectMachine: choose,
    onFrameOverlay(anchors) {
      const now = performance.now()
      anchors.forEach((pair, i) => labels.get(i + 1)?.project(pair, now))
    },
    onPerformance(dc, rate) {
      calls.value = dc
      fps.value = rate
    },
  })
  fallback.value = !engine
  if (!engine || !restoring) return

  // 新场景使用当前页面设置，巡屏与单机聚焦沿用降级期间的选择。
  engine.setQuality(quality.value)
  engine.setFrameLimit(frameLimit.value)
  engine.setCapacity(capacity.value)
  engine.setAgvPaused(agvPaused.value)
  engine.setLabels(showLabels.value)
  engine.setTouring(touring.value)
  engine.setSelectedMachine(focus.value)
  if (camera.value !== 'focus') engine.setCameraPreset(camera.value)
  if (!paused.value) engine.resume()
}
onMounted(() => {
  mountEngine()
  container.value!.addEventListener('webglcontextlost', contextLost, true)
  observer = new ResizeObserver(() => {
    if (!paused.value) engine?.resize()
  })
  observer.observe(container.value!)
  document.addEventListener('visibilitychange', syncActivity)
  document.addEventListener('fullscreenchange', fullscreenChanged)
  window.addEventListener('keydown', keydown)
  active = true
  syncActivity()
})
onActivated(() => {
  active = true
  syncActivity()
})
onDeactivated(() => {
  active = false
  syncActivity()
  if (warRoom.value) void setWarRoom(false)
})
onBeforeUnmount(() => {
  active = false
  syncActivity()
  observer?.disconnect()
  container.value?.removeEventListener('webglcontextlost', contextLost, true)
  document.removeEventListener('visibilitychange', syncActivity)
  document.removeEventListener('fullscreenchange', fullscreenChanged)
  window.removeEventListener('keydown', keydown)
  engine?.dispose()
})
</script>

<template>
  <section
    ref="root"
    class="overview-stage"
    :class="{ 'is-war-room': warRoom, 'charts-hidden': !showCharts }"
    aria-label="检测数据总览"
  >
    <div
      ref="container"
      class="webgl-container"
      aria-hidden="true"
      @click.self="fallback && choose(null)"
    />
    <div class="upper-deck-layer">
      <RuntimeAlertBanner dark :extra-notices="notices" />
      <div v-if="error" class="load-error" role="alert">
        {{ error }} <button @click="refresh">重新读取</button>
      </div>
      <OverviewUpperDeck
        v-if="showCharts"
        :summary="current"
        :period="period"
        :slots="slots"
        :focus="focus"
        :paused="paused"
        :war-room="warRoom"
        @select-machine="choose"
        @period="period = $event"
        @review="openHistory(null, true)"
      />
    </div>
    <div :class="fallback ? 'fallback-stations' : 'world-labels'" aria-label="工位状态">
      <OverviewStation
        v-for="slot in slots"
        :key="slot.slotIndex"
        :ref="
          (el) => {
            if (el) labels.set(slot.slotIndex, el as InstanceType<typeof OverviewStation>)
            else labels.delete(slot.slotIndex)
          }
        "
        :slot="slot"
        :stage="stage(slot)"
        :period="period"
        :elapsed="current?.elapsed_days ?? null"
        :fallback="fallback"
        :labels="showLabels"
        :selected="focus === slot.slotIndex"
        :dimmed="focus !== null && focus !== slot.slotIndex"
        @select="choose(focus === slot.slotIndex ? null : slot.slotIndex)"
        @abnormal="openAbnormal(slot)"
        @review="openHistory(slot, true)"
      />
    </div>
    <Transition name="diagnostic-fade">
      <OverviewDiagnostics
        v-if="selected"
        :slot="selected"
        :stage="stage(selected)"
        :period="period"
        :ready="!!current"
        @close="choose(null)"
        @history="openHistory(selected, $event)"
        @abnormal="openAbnormal(selected)"
      />
    </Transition>
    <div class="controls">
      <aside v-if="showControls" class="settings" aria-label="3D 控制">
        <header>
          <b>3D 控制</b><button aria-label="关闭控制" @click="showControls = false">×</button>
        </header>
        <button v-if="fallback" @click="mountEngine">重新加载 3D 视图</button>
        <fieldset :disabled="fallback">
          <legend>相机视角</legend>
          <button
            v-for="opt in cameraOptions"
            :key="opt.key"
            :aria-pressed="camera === opt.key"
            @click="setPreset(opt.key)"
          >
            {{ opt.name }}
          </button>
        </fieldset>
        <fieldset :disabled="fallback">
          <legend>帧率上限</legend>
          <button
            v-for="limit in limits"
            :key="limit"
            :aria-pressed="frameLimit === limit"
            @click="frameLimit = limit"
          >
            {{ limit || '不限' }}
          </button>
        </fieldset>
        <div class="setting-row">
          <label
            ><input v-model="showLabels" type="checkbox" :disabled="fallback" /> 工位标注</label
          >
          <label><input v-model="agvPaused" type="checkbox" :disabled="fallback" /> 暂停 AGV</label>
        </div>
        <label class="setting-row"
          >满箱阈值
          <select v-model.number="capacity" :disabled="fallback" aria-label="满箱阈值">
            <option v-for="n in [3, 5, 10, 20, 50]" :key="n" :value="n">{{ n }} 条</option>
          </select></label
        >
        <output>{{ fallback ? '静态工位视图' : 'DC ' + calls + ' · FPS ' + fps }}</output>
      </aside>
      <div class="control-buttons">
        <button
          data-control="quality"
          :disabled="fallback"
          title="切换 LOW / HIGH 画质"
          @click="setQuality(quality === 'low' ? 'high' : 'low')"
        >
          <i />{{ quality.toUpperCase() }}
        </button>
        <button data-control="tour" :aria-pressed="touring" @click="toggleTour">
          {{ touring ? '巡屏中' : '巡屏' }}
        </button>
        <button data-control="warroom" :aria-pressed="warRoom" @click="setWarRoom(!warRoom)">
          {{ warRoom ? '退出大屏' : '大屏' }}
        </button>
        <button data-control="charts" :aria-pressed="!showCharts" @click="showCharts = !showCharts">
          {{ showCharts ? '隐藏图表' : '显示图表' }}
        </button>
        <button
          data-control="settings"
          :aria-expanded="showControls"
          @click="showControls = !showControls"
        >
          3D 控制
        </button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.overview-stage {
  --ov-mono: 'SFMono-Regular', Consolas, 'Liberation Mono', monospace;
  --cards-height: clamp(204px, 23vh, 246px);
  width: 100%;
  height: 100%;
  min-height: 0;
  position: relative;
  overflow: hidden;
  isolation: isolate;
  background: #dce6f0;
  font-family: var(--el-font-family);
}
.overview-stage.is-war-room {
  --cards-height: clamp(256px, 29vh, 380px);
  position: fixed;
  inset: 0;
  width: 100vw;
  height: 100dvh;
  z-index: 3000;
}
.overview-stage.is-war-room .upper-deck-layer {
  max-width: none;
  padding: clamp(10px, 1.4vh, 18px) clamp(16px, 1.8vw, 32px) 0;
}
.overview-stage.charts-hidden {
  --cards-height: 0px;
}
.webgl-container,
.world-labels {
  position: absolute;
  inset: 0;
}
.webgl-container {
  touch-action: none;
}
.webgl-container :deep(canvas) {
  width: 100%;
  height: 100%;
  display: block;
}
.world-labels {
  pointer-events: none;
}
.upper-deck-layer {
  position: absolute;
  top: 0;
  left: 50%;
  transform: translateX(-50%);
  width: 100%;
  max-width: 1820px;
  padding: clamp(8px, 1.45vh, 14px) clamp(10px, 1.2vw, 20px) 0;
  display: grid;
  gap: 6px;
  z-index: 4;
  pointer-events: none;
}
.load-error {
  background: #582e26e6;
  color: white;
  border-radius: 8px;
  padding: 5px 10px;
  pointer-events: auto;
}
.fallback-stations {
  position: absolute;
  top: max(43%, calc(var(--cards-height) + 44px));
  width: min(960px, 90%);
  left: 50%;
  transform: translateX(-50%);
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}
.controls {
  position: absolute;
  z-index: 8;
  right: clamp(10px, 1.2vw, 20px);
  bottom: 14px;
  display: flex;
  align-items: flex-end;
  flex-direction: column;
  gap: 8px;
}
.control-buttons,
.settings header,
.setting-row {
  display: flex;
  gap: 6px;
  align-items: center;
}
.control-buttons button {
  display: flex;
  align-items: center;
  gap: 6px;
  border: 1px solid #ffffff4a;
  background: linear-gradient(155deg, #142236b5, #0b142c99);
  color: #f2f8ff;
  border-radius: 20px;
  box-shadow: 0 6px 17px #08122029;
  backdrop-filter: blur(12px);
  font: 650 11px var(--el-font-family);
  padding: 5px 11px;
  cursor: pointer;
}
.control-buttons button[aria-pressed='true'],
.control-buttons button[aria-expanded='true'] {
  background: #1486af;
}
.control-buttons button:disabled {
  opacity: 0.5;
}
.control-buttons i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #69e5b0;
}
.settings {
  width: 262px;
  border: 1px solid rgba(255, 255, 255, 0.24);
  border-radius: 14px;
  background: linear-gradient(158deg, rgba(14, 24, 38, 0.88), rgba(9, 17, 29, 0.82));
  color: #edf6ff;
  padding: 12px 14px;
  box-shadow:
    0 14px 34px rgba(6, 14, 26, 0.42),
    inset 0 1px 0 rgba(255, 255, 255, 0.16);
  backdrop-filter: blur(16px);
  font-size: 12px;
}
.settings header,
.setting-row {
  justify-content: space-between;
}
.settings header {
  margin-bottom: 8px;
  color: #f6fbff;
}
.settings fieldset {
  border: 0;
  margin: 6px 0;
  padding: 0;
}
.settings legend {
  font-size: 11px;
  color: #93b0c9;
  padding: 0;
  margin: 0 0 4px;
}
.settings button,
.settings select {
  border: 1px solid rgba(176, 212, 240, 0.24);
  background: rgba(255, 255, 255, 0.07);
  color: #e2f1fc;
  border-radius: 6px;
  font: inherit;
  padding: 3px 8px;
  margin-right: 4px;
  cursor: pointer;
}
.settings select option {
  background: #101c2c;
  color: #edf6ff;
}
.settings [aria-pressed='true'] {
  background: rgba(20, 134, 175, 0.56);
  border-color: #66dcff;
  color: #ffffff;
}
.settings header button {
  border: 0;
  background: none;
  color: #9ab5cc;
  margin-right: 0;
}
.settings header button:hover {
  color: #ffffff;
}
.setting-row {
  margin: 8px 0;
  color: #dbeaf7;
}
.setting-row input[type='checkbox'] {
  accent-color: #38c4f4;
}
.settings output {
  display: block;
  border-top: 1px solid rgba(176, 206, 232, 0.16);
  padding-top: 6px;
  color: #8eb4d0;
  font: 650 11px var(--ov-mono);
}
.diagnostic-fade-enter-active {
  transition:
    opacity 0.24s cubic-bezier(0.22, 1, 0.36, 1),
    transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
}
.diagnostic-fade-leave-active {
  transition:
    opacity 0.18s ease-out,
    transform 0.18s ease-out;
}
.diagnostic-fade-enter-from,
.diagnostic-fade-leave-to {
  opacity: 0;
  transform: translateY(8px);
}
@media (max-width: 850px) {
  .overview-stage {
    --cards-height: 350px;
  }
  .fallback-stations {
    width: 96%;
    gap: 5px;
  }
  .controls {
    bottom: 5px;
  }
}
</style>
