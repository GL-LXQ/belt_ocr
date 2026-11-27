<script setup lang="ts">
import {
  computed,
  inject,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  reactive,
  ref,
  shallowRef,
  watch,
} from 'vue'
import { routerKey } from 'vue-router'
import OverviewUpperDeck from '../components/OverviewUpperDeck.vue'
import RuntimeAlertBanner from '../components/RuntimeAlertBanner.vue'
import { runtime } from '../composables/useRuntime'
import { api, errorText } from '../lib/api'
import {
  buildOverviewSlots,
  formatSlotFrequency,
  formatOverviewDate,
  quantityFormat,
  machineStageLabels,
  nextTourSlot,
  tourDurationMs,
  type MachineStageKey,
  type OverviewPeriod,
  type OverviewScope,
  type OverviewSummary,
} from '../lib/overview'
import type { Snapshot } from '../lib/types'
import {
  createOverviewTwinEngine,
  type OverviewTwinEngine,
  type TwinFrameOverlay,
} from '../lib/overviewTwinEngine'

const router = inject(routerKey, null)

const periodOptions: { value: OverviewPeriod; label: string }[] = [
  { value: 'today', label: '今日' },
  { value: 'week', label: '本周' },
  { value: 'month', label: '本月' },
]

const periodCardLabels: Record<OverviewPeriod, string> = {
  today: '今日',
  week: '本周',
  month: '本月',
}

// 全线和单机视图共用服务端的同一份统计快照。
const selectedPeriod = ref<OverviewPeriod>('today')
const selectedSlot = ref<OverviewScope>(null)
const hoveredSlot = ref<number | null>(null)
const touring = ref(false)
const warRoom = ref(false)
const isPagePaused = ref(true)
const engineReady = ref(false)
const webglUnavailable = ref(false)
const pulse = ref(0)
const summary = shallowRef<OverviewSummary | null>(null)
const loadError = ref('')
const machineSlots = computed(() => buildOverviewSlots(summary.value, runtime.value))
const machineStageKeys = reactive<Record<number, MachineStageKey>>({})
const periodThumbIndex = computed(() =>
  periodOptions.findIndex((option) => option.value === selectedPeriod.value),
)
const displayedSummary = computed(() =>
  summary.value?.period === selectedPeriod.value ? summary.value : null,
)
const dateRangeLabel = computed(() =>
  displayedSummary.value ? formatOverviewDate(displayedSummary.value) : '',
)
const todayPendingReviewCount = computed(() => summary.value?.today_pending_review_count ?? 0)
const overflowNotices = computed(() => {
  const enabledCount = (runtime.value?.machines ?? []).filter((machine) => machine.enabled).length
  return enabledCount > 3 ? ['总览仅展示前 3 台启用机台'] : []
})

const machineOverlayModels = computed(() =>
  machineSlots.value.map((slot) => {
    const isSelected = selectedSlot.value === slot.slotIndex
    const isUnconfigured = !slot.configured
    const state = slot.slotState
    const stage =
      slot.stage === 'idle' && machineStageKeys[slot.slotIndex] === 'locked' ? 'locked' : slot.stage
    const count = displayedSummary.value?.slots[slot.slotIndex - 1]
    const hourly = selectedPeriod.value === 'today'
    return {
      ...slot,
      code: slot.slotCode,
      isUnconfigured,
      isDisabled: state === 'disabled',
      isFault: state === 'fault',
      isDisconnected: state === 'disconnected',
      isSelected,
      isDimmed: selectedSlot.value !== null && !isSelected,
      isHovered: hoveredSlot.value === slot.slotIndex,
      scopeLabel: isUnconfigured ? slot.slotCode + ' 未配置' : slot.name,
      stageClass: 'stage-' + stage,
      stageLabel: machineStageLabels[stage],
      periodLabel: isUnconfigured ? '空工位' : periodCardLabels[selectedPeriod.value],
      liveHzText: formatSlotFrequency(slot.frequencyStatus, slot.frequencyHz),
      shareText: !count || slot.share === null ? '—' : slot.share.toFixed(1) + '%',
      barWidthPct: count ? (slot.share ?? 0) : 0,
      totalText: count ? quantityFormat.format(count.total) : '—',
      recentLabel: hourly ? '近 1 小时' : '日均检测',
      recentText: count
        ? quantityFormat.format(
            hourly ? count.recent_hour : count.total / displayedSummary.value!.elapsed_days,
          )
        : '—',
    }
  }),
)

function openReviewHistory() {
  void router?.push({ path: '/history', query: { review_status: 'pending' } })
}

function openAbnormalForMachine(machineId: number) {
  void router?.push({ path: '/abnormal', query: { machine_id: String(machineId) } })
}

let loadController: AbortController | null = null
let queuedRefresh = false
let routeActive = false
let calibration: ReturnType<typeof setInterval> | undefined
const pendingCommits: { machineId: string; duringLoad: boolean }[] = []

/** 合并同周期的并发刷新，筛选切换和切离页面时立即中止旧请求。 */
async function loadOverview() {
  if (isPagePaused.value) return
  if (loadController) {
    queuedRefresh = true
    return
  }
  const controller = new AbortController()
  loadController = controller
  let result: OverviewSummary | undefined
  try {
    result = await api<OverviewSummary>('/overview?period=' + selectedPeriod.value, {
      signal: controller.signal,
    })
  } catch (error) {
    if (!controller.signal.aborted) {
      loadError.value = errorText(error)
      pendingCommits.length = 0
    }
  }
  if (controller.signal.aborted) return
  loadController = null
  if (result) {
    summary.value = result
    loadError.value = ''
    // 请求途中新到的提交等工位映射就绪后再处理。
    for (const commit of pendingCommits.splice(0)) {
      if (showMachineCommit(commit.machineId) && commit.duringLoad) queuedRefresh = true
    }
  }
  if (queuedRefresh) {
    queuedRefresh = false
    void loadOverview()
  }
}

// DOM 引用集合，供 60fps 投影直接更新定位避免 Vue 响应式高频重绘。
const stageRootRef = ref<HTMLElement | null>(null)
const webglContainerRef = ref<HTMLDivElement | null>(null)
const tourBarRef = ref<HTMLDivElement | null>(null)

const badgeElements = new Map<number, HTMLElement>()
const progFillElements = new Map<number, HTMLSpanElement>()
const sideCardElements = new Map<number, HTMLButtonElement>()
const sidePinElements = new Map<number, HTMLSpanElement>()
const sideCardMetrics = new Map<number, { pinX: number; height: number }>()

function bindBadgeEl(machineId: number, el: unknown) {
  if (el instanceof HTMLElement) badgeElements.set(machineId, el)
  else badgeElements.delete(machineId)
}

function bindProgFillEl(machineId: number, el: unknown) {
  if (el instanceof HTMLSpanElement) progFillElements.set(machineId, el)
  else progFillElements.delete(machineId)
}

function bindSideCardEl(machineId: number, el: unknown) {
  if (el instanceof HTMLButtonElement) sideCardElements.set(machineId, el)
  else sideCardElements.delete(machineId)
}

function bindSidePinEl(machineId: number, el: unknown) {
  if (el instanceof HTMLSpanElement) sidePinElements.set(machineId, el)
  else sidePinElements.delete(machineId)
}

function invalidateSideCardMetrics() {
  sideCardMetrics.clear()
}

// 触发机台吊牌斜角流光与右侧工位数据区分隔线脉冲。
function triggerBadgeGleam(slotIndex: number) {
  const badge = badgeElements.get(slotIndex)
  if (!badge) return
  badge.classList.remove('is-gleam')
  void badge.offsetWidth
  badge.classList.add('is-gleam')
}

function triggerMachineLockVisuals(slotIndex: number) {
  triggerBadgeGleam(slotIndex)
  const card = sideCardElements.get(slotIndex)
  if (!card) return
  card.classList.remove('pulse-commit')
  void card.offsetWidth
  card.classList.add('pulse-commit')
}

let twinEngine: OverviewTwinEngine | null = null
let resizeObserver: ResizeObserver | null = null
let warRoomResizeTimer: ReturnType<typeof setTimeout> | undefined

function selectMachine(machineId: OverviewScope) {
  selectedSlot.value = machineId
  twinEngine?.setSelectedMachine(machineId)
}

function handleScopeClick(target: OverviewScope) {
  if (touring.value) setTouring(false)
  selectMachine(target)
}

function handleHoverMachine(machineId: number | null) {
  hoveredSlot.value = machineId
  twinEngine?.setHoveredMachine(machineId)
}

function handlePeriodChange(period: OverviewPeriod) {
  if (selectedPeriod.value === period) return
  selectedPeriod.value = period
}

function setTouring(active: boolean) {
  touring.value = active
  twinEngine?.setTouring(active)
  if (!active && tourBarRef.value) {
    tourBarRef.value.style.transform = 'scaleX(0)'
  }
}

function toggleTouring() {
  setTouring(!touring.value)
}

// WebGL 降级时，静态工位卡和三联屏仍按相同次序巡屏。
watch(
  [touring, webglUnavailable, isPagePaused],
  ([active, fallback, paused], _, onCleanup) => {
    if (!active || !fallback || paused) return
    const timer = setInterval(
      () => selectMachine(nextTourSlot(machineSlots.value, selectedSlot.value)),
      tourDurationMs,
    )
    onCleanup(() => clearInterval(timer))
  },
  { flush: 'sync' },
)

// 切换大屏展示态（同步兼容原生 Fullscreen API 与容器内全屏覆盖）。
async function setWarRoom(active: boolean) {
  warRoom.value = active
  try {
    if (active && stageRootRef.value?.requestFullscreen && !document.fullscreenElement) {
      await stageRootRef.value.requestFullscreen()
    } else if (!active && document.fullscreenElement && document.exitFullscreen) {
      await document.exitFullscreen()
    }
  } catch {
    // 桌面 WebView 禁止原生全屏时保留固定定位大屏覆盖态。
  }

  invalidateSideCardMetrics()
  twinEngine?.resize()
  if (warRoomResizeTimer) clearTimeout(warRoomResizeTimer)
  warRoomResizeTimer = setTimeout(() => {
    invalidateSideCardMetrics()
    twinEngine?.resize()
  }, 360)
}

function toggleWarRoom() {
  void setWarRoom(!warRoom.value)
}

// 去重覆盖 SSE 重发与断线重连；首次快照仅建立基线，避免重播历史动画。
const seenCommits = new Set<string>()
function showMachineCommit(machineId: string) {
  const slot = machineSlots.value.find(
    (item) => item.configured && String(item.machineId) === machineId,
  )
  if (!slot) return false
  if (slot.slotState === 'running') {
    triggerMachineLockVisuals(slot.slotIndex)
    if (twinEngine) twinEngine.showCommit(slot.slotIndex)
    else pulse.value++
  }
  return true
}

function machineConfiguration(snapshot: Snapshot | null) {
  return JSON.stringify(
    snapshot?.machines.map((machine) => [
      machine.id,
      machine.machine_name,
      machine.enabled,
      machine.camera_serial,
      machine.frequency_meter_serial,
      machine.updated_at,
    ]),
  )
}

const previousOcrKeys = new Map<number, string>()
watch(
  machineSlots,
  (slots) => {
    twinEngine?.syncSlots(slots)
    for (const slot of slots) {
      const previousKey = previousOcrKeys.get(slot.slotIndex)
      if (
        previousKey !== undefined &&
        slot.ocrFinalizedKey &&
        slot.ocrFinalizedKey !== previousKey &&
        !slot.ocrDimmed
      ) {
        triggerBadgeGleam(slot.slotIndex)
      }
      previousOcrKeys.set(slot.slotIndex, slot.ocrFinalizedKey)
    }
  },
  { flush: 'sync' },
)

watch(
  runtime,
  (next, previous) => {
    if (!next) return
    const configurationChanged = machineConfiguration(next) !== machineConfiguration(previous)
    let refresh = configurationChanged
    for (const cycle of next.cycles) {
      if (cycle.state !== 'COMMITTED' || seenCommits.has(cycle.cycle_id)) continue
      seenCommits.add(cycle.cycle_id)
      if (isPagePaused.value || !previous) continue
      if (!summary.value || configurationChanged) {
        pendingCommits.push({ machineId: cycle.machine_id, duringLoad: loadController !== null })
        if (!loadController) refresh = true
      } else if (showMachineCommit(cycle.machine_id)) {
        refresh = true
      }
    }
    // 后端保留一百条已结束周期，此处另外保留最近一千次提交抵御短时重放。
    if (seenCommits.size > 1024) {
      for (const id of seenCommits) {
        seenCommits.delete(id)
        if (seenCommits.size <= 1024) break
      }
    }
    if (refresh) void loadOverview()
  },
  { flush: 'sync' },
)

// 接收 3D 引擎逐帧锚点投影，使用整像素坐标更新吊牌与侧卡位置避免亚像素模糊。
function handleFrameOverlay(overlay: TwinFrameOverlay) {
  if (tourBarRef.value) {
    tourBarRef.value.style.transform = `scaleX(${overlay.tourProgress.toFixed(4)})`
  }

  for (const machineFrame of overlay.machines) {
    const id = machineFrame.slotIndex
    if (machineStageKeys[id] !== machineFrame.stageKey) {
      machineStageKeys[id] = machineFrame.stageKey
    }

    const progEl = progFillElements.get(id)
    if (progEl) {
      progEl.style.transform = `scaleX(${machineFrame.progress.toFixed(4)})`
    }

    const badgeEl = badgeElements.get(id)
    if (badgeEl) {
      if (machineFrame.badgeVisible) {
        badgeEl.style.display = 'inline-flex'
        badgeEl.style.left = `${Math.round(machineFrame.badgeX)}px`
        badgeEl.style.top = `${Math.round(machineFrame.badgeY)}px`
      } else {
        badgeEl.style.display = 'none'
      }
    }

    const sideEl = sideCardElements.get(id)
    const pinEl = sidePinElements.get(id)
    if (sideEl && pinEl) {
      if (machineFrame.sideVisible) {
        sideEl.style.display = 'inline-flex'
        let metrics = sideCardMetrics.get(id)
        if (!metrics || metrics.height <= 0) {
          metrics = {
            pinX: pinEl.offsetLeft + Math.round(pinEl.offsetWidth * 0.5),
            height: sideEl.offsetHeight,
          }
          sideCardMetrics.set(id, metrics)
        }
        sideEl.style.left = `${Math.round(machineFrame.sideX) - metrics.pinX}px`
        sideEl.style.top = `${Math.round(machineFrame.sideY) - metrics.height}px`
      } else {
        sideEl.style.display = 'none'
      }
    }
  }
}

// 快捷键支持：Space 巡屏、F 大屏、1/2/3/0 选机、Esc 退出聚焦或大屏。
function handleKeydown(event: KeyboardEvent) {
  if (isPagePaused.value) return
  const target = event.target as HTMLElement | null
  if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA')) return
  const lowerKey = event.key.toLowerCase()
  if (event.key === ' ' && target?.tagName !== 'BUTTON') {
    event.preventDefault()
    toggleTouring()
  } else if (lowerKey === 'f') {
    toggleWarRoom()
  } else if (event.key === 'Escape') {
    if (selectedSlot.value !== null) {
      if (touring.value) setTouring(false)
      selectMachine(null)
    } else if (warRoom.value) {
      void setWarRoom(false)
    }
  } else if (event.key === '1' || event.key === '2' || event.key === '3') {
    if (touring.value) setTouring(false)
    selectMachine(Number(event.key))
  } else if (event.key === '0') {
    if (touring.value) setTouring(false)
    selectMachine(null)
  }
}

function handleFullscreenChange() {
  if (!document.fullscreenElement && warRoom.value) {
    warRoom.value = false
    invalidateSideCardMetrics()
    twinEngine?.resize()
  }
}

function cancelLoad() {
  loadController?.abort()
  loadController = null
  queuedRefresh = false
}

watch(
  selectedPeriod,
  () => {
    cancelLoad()
    loadError.value = ''
    void loadOverview()
  },
  { flush: 'sync' },
)

// 同时考虑路由缓存与文档可见性，首次挂载和激活只启动一次。
function syncActivity() {
  const paused = !routeActive || document.hidden
  if (isPagePaused.value === paused) return
  isPagePaused.value = paused
  if (paused) {
    cancelLoad()
    clearInterval(calibration)
    pendingCommits.length = 0
    twinEngine?.pause()
    return
  }
  for (const cycle of runtime.value?.cycles ?? []) {
    if (cycle.state === 'COMMITTED') seenCommits.add(cycle.cycle_id)
  }
  invalidateSideCardMetrics()
  twinEngine?.resume()
  void loadOverview()
  calibration = setInterval(loadOverview, 45_000)
}

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
  document.addEventListener('fullscreenchange', handleFullscreenChange)
  document.addEventListener('visibilitychange', syncActivity)

  const container = webglContainerRef.value
  if (container) {
    twinEngine = createOverviewTwinEngine(container, machineSlots.value, {
      onSelectMachine: (machineId) => selectMachine(machineId),
      onHoverMachine: (machineId) => {
        hoveredSlot.value = machineId
      },
      onTourChange: (active) => {
        touring.value = active
      },
      onPhotonArrived: () => {
        pulse.value++
      },
      onFrameOverlay: handleFrameOverlay,
    })

    if (twinEngine) {
      if (document.hidden) twinEngine.pause()
      engineReady.value = true
      if (typeof ResizeObserver !== 'undefined') {
        resizeObserver = new ResizeObserver(() => {
          invalidateSideCardMetrics()
          twinEngine?.resize()
        })
        resizeObserver.observe(container)
      }
    } else {
      webglUnavailable.value = true
      engineReady.value = true
    }
  }
  routeActive = true
  syncActivity()
})

onDeactivated(() => {
  routeActive = false
  syncActivity()
  warRoom.value = false
})
onActivated(() => {
  routeActive = true
  syncActivity()
})
onBeforeUnmount(() => {
  routeActive = false
  syncActivity()
  document.removeEventListener('visibilitychange', syncActivity)
  window.removeEventListener('keydown', handleKeydown)
  document.removeEventListener('fullscreenchange', handleFullscreenChange)
  resizeObserver?.disconnect()
  resizeObserver = null
  if (warRoomResizeTimer) clearTimeout(warRoomResizeTimer)
  twinEngine?.dispose()
  twinEngine = null
})
</script>

<template>
  <section
    ref="stageRootRef"
    class="overview-stage"
    :class="{ 'is-war-room': warRoom, 'is-touring': touring }"
    aria-label="检测数据总览"
  >
    <div ref="tourBarRef" class="tour-bar" aria-hidden="true" />

    <!-- Three.js 全视口暗棚 3D 舞台。 -->
    <div ref="webglContainerRef" class="webgl-container" />

    <div v-if="!engineReady" class="engine-loading">
      <div class="loader-ring" />
      <span>正在加载 3D 空间数据总览…</span>
    </div>

    <!-- 跟随 3 台 3D 机台相机正上方的状态吊牌（含紧凑 2 行 4 类 OCR 文字）与右上角宽矩阵数据区。 -->
    <div v-if="!webglUnavailable" class="world-badges">
      <template v-for="machine in machineOverlayModels" :key="machine.slotIndex">
        <div
          :ref="(el) => bindBadgeEl(machine.slotIndex, el)"
          role="button"
          tabindex="0"
          class="m-badge"
          :class="[
            machine.stageClass,
            {
              'is-selected': machine.isSelected,
              'is-dimmed': machine.isDimmed,
              'is-hovered': machine.isHovered,
              'has-review': !machine.isFault && machine.needsReview,
            },
          ]"
          :style="{ '--slot-color': machine.color }"
          :data-badge-id="machine.slotIndex"
          :data-slot-state="machine.slotState"
          @click.stop="
            handleScopeClick(selectedSlot === machine.slotIndex ? null : machine.slotIndex)
          "
          @keydown.enter.prevent="
            handleScopeClick(selectedSlot === machine.slotIndex ? null : machine.slotIndex)
          "
          @keydown.space.prevent="
            handleScopeClick(selectedSlot === machine.slotIndex ? null : machine.slotIndex)
          "
          @pointerenter="handleHoverMachine(machine.slotIndex)"
          @pointerleave="handleHoverMachine(null)"
        >
          <span class="m-card">
            <span class="m-card-row">
              <span class="m-led-wrap">
                <i class="m-badge-led" aria-hidden="true" />
                <i class="m-led-radar" aria-hidden="true" />
              </span>
              <span class="m-code">{{ machine.code }}</span>
              <span class="m-badge-name">{{ machine.name }}</span>
              <span class="m-stage-pill">{{ machine.stageLabel }}</span>
              <span
                v-if="!machine.isFault && machine.needsReview"
                class="m-review-pill"
                data-testid="machine-review-pill"
              >
                待复核
              </span>
              <button
                v-if="machine.isFault && machine.machineId !== null"
                type="button"
                class="m-fault-link"
                data-testid="machine-fault-link"
                @click.stop="openAbnormalForMachine(machine.machineId)"
                @keydown.enter.stop
                @keydown.space.stop
              >
                异常 →
              </button>
              <span v-else-if="!machine.isUnconfigured" class="m-eq" aria-hidden="true"
                ><i /><i /><i
              /></span>
            </span>
            <span
              v-if="!machine.isUnconfigured"
              class="m-ocr-block"
              :class="{ 'is-dimmed': machine.ocrDimmed }"
              data-testid="machine-ocr-lines"
            >
              <span
                class="m-ocr-long"
                data-ocr-slot="long"
                :title="machine.ocrSlots.longText || undefined"
              >
                {{ machine.ocrSlots.longText || '—' }}
              </span>
              <span class="m-ocr-sub">
                <span class="m-ocr-serial-wrap">
                  <span
                    class="m-ocr-val"
                    data-ocr-slot="8"
                    :title="machine.ocrSlots.serials[0] || undefined"
                  >
                    {{ machine.ocrSlots.serials[0] || '—' }}
                  </span>
                  <span
                    v-if="machine.extraSerialCount > 0"
                    class="m-ocr-extra"
                    data-ocr-slot="8-extra"
                  >
                    +{{ machine.extraSerialCount }}
                  </span>
                </span>
                <span class="m-ocr-sep" aria-hidden="true">·</span>
                <span class="m-ocr-val" data-ocr-slot="3">{{ machine.ocrSlots.code3 || '—' }}</span>
                <span class="m-ocr-sep" aria-hidden="true">·</span>
                <span class="m-ocr-val" data-ocr-slot="2">{{ machine.ocrSlots.code2 || '—' }}</span>
              </span>
            </span>
            <span v-if="!machine.isUnconfigured" class="m-prog-track">
              <span :ref="(el) => bindProgFillEl(machine.slotIndex, el)" class="m-prog-fill" />
            </span>
          </span>
          <span class="m-stem" aria-hidden="true">
            <i class="m-stem-line" />
            <i class="m-stem-bead" />
            <i class="m-stem-anchor" />
          </span>
        </div>

        <button
          :ref="(el) => bindSideCardEl(machine.slotIndex, el)"
          type="button"
          class="m-side-card"
          :class="{
            'is-fault': machine.isFault,
            'is-disconnected': machine.isDisconnected,
            'is-standby': machine.isDisabled,
            'is-unconfigured': machine.isUnconfigured,
            'is-selected': machine.isSelected,
            'is-dimmed': machine.isDimmed,
            'is-hovered': machine.isHovered,
          }"
          :style="{ '--slot-color': machine.color }"
          :data-side-id="machine.slotIndex"
          :data-slot-state="machine.slotState"
          @click.stop="
            handleScopeClick(selectedSlot === machine.slotIndex ? null : machine.slotIndex)
          "
          @pointerenter="handleHoverMachine(machine.slotIndex)"
          @pointerleave="handleHoverMachine(null)"
        >
          <span class="ms-body">
            <span class="ms-head">
              <span class="ms-head-left">
                <i class="ms-dot" aria-hidden="true" />
                <span class="ms-period-txt">{{ machine.periodLabel }}</span>
                <span
                  class="ms-hz-val"
                  :class="`is-freq-${machine.frequencyStatus}`"
                  :data-freq-status="machine.frequencyStatus"
                >
                  {{ machine.liveHzText }}
                </span>
              </span>
              <span class="ms-head-right">
                <span class="ms-bar-track">
                  <span
                    v-if="!machine.isUnconfigured"
                    class="ms-bar-fill"
                    :style="{ width: `${machine.barWidthPct.toFixed(1)}%` }"
                  />
                </span>
                <strong class="ms-share-val">{{ machine.shareText }}</strong>
              </span>
            </span>
            <span class="ms-divider" aria-hidden="true" />
            <span class="ms-matrix">
              <span class="ms-cell">
                <span>检测</span>
                <strong class="ms-total-val">{{ machine.totalText }}</strong>
              </span>
              <span class="ms-cell">
                <span>{{ machine.recentLabel }}</span>
                <strong>{{ machine.recentText }}</strong>
              </span>
            </span>
          </span>
          <span
            :ref="(el) => bindSidePinEl(machine.slotIndex, el)"
            class="ms-pin"
            aria-hidden="true"
          >
            <i class="ms-pin-line" />
            <i class="ms-pin-dot" />
          </span>
        </button>
      </template>
    </div>

    <div v-if="webglUnavailable" class="fallback-stations" aria-label="工位状态">
      <div
        v-for="machine in machineOverlayModels"
        :key="machine.slotIndex"
        role="button"
        tabindex="0"
        class="fallback-card"
        :data-fallback-slot="machine.slotIndex"
        :data-slot-state="machine.slotState"
        :aria-pressed="machine.isSelected"
        :style="{ '--slot-color': machine.color }"
        @click="handleScopeClick(machine.isSelected ? null : machine.slotIndex)"
        @keydown.enter.prevent="handleScopeClick(machine.isSelected ? null : machine.slotIndex)"
        @keydown.space.prevent="handleScopeClick(machine.isSelected ? null : machine.slotIndex)"
      >
        <div class="fallback-head">
          <strong>{{ machine.scopeLabel }}</strong>
          <span class="fallback-stage" :class="machine.stageClass">{{ machine.stageLabel }}</span>
          <span v-if="!machine.isFault && machine.needsReview" class="m-review-pill">待复核</span>
          <button
            v-if="machine.isFault && machine.machineId !== null"
            type="button"
            class="m-fault-link"
            data-testid="machine-fault-link"
            @click.stop="openAbnormalForMachine(machine.machineId)"
            @keydown.enter.stop
            @keydown.space.stop
          >
            异常 →
          </button>
        </div>
        <span>{{ machine.totalText }} 条 · {{ machine.shareText }}</span>
        <span>
          {{ machine.recentLabel }} {{ machine.recentText }} ·
          <span
            class="ms-hz-val"
            :class="`is-freq-${machine.frequencyStatus}`"
            :data-freq-status="machine.frequencyStatus"
          >
            {{ machine.liveHzText }}
          </span>
        </span>
        <div
          v-if="!machine.isUnconfigured"
          class="m-ocr-block fallback-ocr"
          :class="{ 'is-dimmed': machine.ocrDimmed }"
          data-testid="machine-ocr-lines"
        >
          <span class="m-ocr-long" data-ocr-slot="long">{{ machine.ocrSlots.longText || '—' }}</span>
          <span class="m-ocr-sub">
            <span class="m-ocr-serial-wrap">
              <span class="m-ocr-val" data-ocr-slot="8">{{ machine.ocrSlots.serials[0] || '—' }}</span>
              <span
                v-if="machine.extraSerialCount > 0"
                class="m-ocr-extra"
                data-ocr-slot="8-extra"
              >
                +{{ machine.extraSerialCount }}
              </span>
            </span>
            <span class="m-ocr-sep" aria-hidden="true">·</span>
            <span class="m-ocr-val" data-ocr-slot="3">{{ machine.ocrSlots.code3 || '—' }}</span>
            <span class="m-ocr-sep" aria-hidden="true">·</span>
            <span class="m-ocr-val" data-ocr-slot="2">{{ machine.ocrSlots.code2 || '—' }}</span>
          </span>
        </div>
      </div>
    </div>

    <!-- 上半区：全局告警条 + 轻磨砂悬浮控制条 + 无边框三联精密光学数据总览屏。 -->
    <section class="upper-deck-layer" aria-label="数据总览面板">
      <RuntimeAlertBanner dark :extra-notices="overflowNotices" />

      <div class="control-row">
        <div class="glass-capsule top-left-hud">
          <button
            type="button"
            class="scope-btn"
            :class="{ active: selectedSlot === null }"
            data-focus="all"
            @click="handleScopeClick(null)"
          >
            全产线
          </button>
          <button
            v-for="machine in machineOverlayModels"
            :key="machine.slotIndex"
            type="button"
            class="scope-btn"
            :class="{
              active: selectedSlot === machine.slotIndex,
              'is-fault': machine.isFault,
              'is-disconnected': machine.isDisconnected,
              'is-standby': machine.isDisabled,
              'is-unconfigured': machine.isUnconfigured,
            }"
            :data-focus="machine.slotIndex"
            :data-slot-state="machine.slotState"
            @click="handleScopeClick(machine.slotIndex)"
          >
            <i class="scope-dot" aria-hidden="true" />{{ machine.scopeLabel }}
          </button>
          <span class="hud-divider" aria-hidden="true" />
          <span class="hud-date">{{ dateRangeLabel }}</span>
        </div>

        <div class="glass-capsule top-right-hud">
          <button
            type="button"
            class="review-hud-btn"
            :class="{ 'has-pending': todayPendingReviewCount > 0 }"
            data-testid="overview-pending-review"
            @click="openReviewHistory"
          >
            <span>待复核</span>
            <strong class="review-hud-count">{{ todayPendingReviewCount }}</strong>
            <span v-if="todayPendingReviewCount > 0" aria-hidden="true">›</span>
          </button>

          <div class="period-switch" role="tablist" aria-label="统计周期">
            <span
              class="period-thumb"
              :style="{ transform: `translateX(${periodThumbIndex * 100}%)` }"
              aria-hidden="true"
            />
            <button
              v-for="option in periodOptions"
              :key="option.value"
              type="button"
              role="tab"
              class="period-btn"
              :class="{ active: selectedPeriod === option.value }"
              :aria-selected="selectedPeriod === option.value"
              :data-period="option.value"
              @click="handlePeriodChange(option.value)"
            >
              {{ option.label }}
            </button>
          </div>

          <button
            type="button"
            class="ctrl-btn"
            :class="{ active: touring }"
            data-control="tour"
            :aria-pressed="touring"
            @click="toggleTouring"
          >
            <svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
              <path
                :d="
                  touring
                    ? 'M4.5 3.2h2.6v9.6H4.5V3.2Zm4.4 0h2.6v9.6H8.9V3.2Z'
                    : 'M4.2 3.1a.7.7 0 0 1 1.05-.6l7.5 4.9a.7.7 0 0 1 0 1.2l-7.5 4.9A.7.7 0 0 1 4.2 12.9V3.1Z'
                "
              />
            </svg>
            <span>{{ touring ? '巡屏中' : '巡屏' }}</span>
          </button>

          <button
            type="button"
            class="ctrl-btn"
            :class="{ active: warRoom }"
            data-control="warroom"
            :aria-pressed="warRoom"
            @click="toggleWarRoom"
          >
            <svg
              viewBox="0 0 16 16"
              fill="none"
              stroke="currentColor"
              stroke-width="1.5"
              stroke-linecap="round"
              aria-hidden="true"
            >
              <path
                d="M2.5 6V3.5a1 1 0 0 1 1-1H6M10 2.5h2.5a1 1 0 0 1 1 1V6M13.5 10v2.5a1 1 0 0 1-1 1H10M6 13.5H3.5a1 1 0 0 1-1-1V10"
              />
            </svg>
            <span>{{ warRoom ? '退出大屏' : '大屏' }}</span>
          </button>
        </div>
      </div>

      <span v-if="loadError" class="overview-message" role="alert"
        >总览读取失败 · {{ loadError }}</span
      >
      <OverviewUpperDeck
        v-if="displayedSummary"
        :summary="displayedSummary"
        :slots="machineSlots"
        :focus="selectedSlot"
        :pulse="pulse"
        :paused="isPagePaused"
        @select-machine="handleScopeClick"
        @hover-machine="handleHoverMachine"
      />
      <span v-else-if="!loadError" class="overview-message" role="status">正在读取检测数据…</span>
    </section>
  </section>
</template>

<style scoped>
/* 暗棚空间数字孪生专属局部配色令牌（中文正文字体服从 Vue 全局 --el-font-family）。 */
.overview-stage {
  --ov-font-mono:
    'JetBrains Mono', 'SFMono-Regular', 'SF Mono', Consolas, 'Liberation Mono', monospace;
  --ov-studio-bg: #070b13;
  --ov-glass-bg-strong: #19263c;
  --ov-badge-bg: #121d30;
  --ov-glass-border: #253754;
  --ov-glass-outer-ring: #253754;
  --ov-ink-1: #f2f8ff;
  --ov-ink-2: #b8cce6;
  --ov-ink-3: #7e95b2;
  --ov-ink-4: #526782;
  --ov-accent: #62c6f7;
  --ov-cyan: #8aeaff;
  --ov-emerald: #30e0a4;
  --ov-emerald-ink: #64f4c4;
  --ov-amber: #f4a13c;
  --ov-amber-ink: #ffc470;
  --ov-danger: #ff4d5e;
  --ov-danger-ink: #ff6e7c;
  --ov-pill-bg: #182438;
  --ov-pill-hover: #21314b;
  --ov-pill-active-bg: #1b3656;
  --ov-pill-active-border: #4384bc;
  --ov-pill-active-ink: #eefaff;
  --ov-ease-expo: cubic-bezier(0.16, 1, 0.3, 1);
  --ov-ease-spring: cubic-bezier(0.22, 1, 0.36, 1);

  position: relative;
  flex: 1;
  width: 100%;
  height: 100%;
  min-height: 0;
  overflow: hidden;
  background: var(--ov-studio-bg);
  color: var(--ov-ink-1);
  font-family: var(--el-font-family);
  -webkit-font-smoothing: antialiased;
}

.overview-stage.is-war-room {
  position: fixed;
  inset: 0;
  z-index: 60;
  height: 100dvh;
}

.webgl-container {
  position: absolute;
  inset: 0;
  cursor: grab;
}

.webgl-container:active {
  cursor: grabbing;
}

.webgl-container :deep(canvas) {
  display: block;
  width: 100%;
  height: 100%;
}

.engine-loading {
  position: absolute;
  inset: 0;
  z-index: 30;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 12px;
  background: var(--ov-studio-bg);
  color: var(--ov-ink-2);
  font-size: 13px;
}

.loader-ring {
  width: 34px;
  height: 34px;
  border-radius: 50%;
  border: 2.5px solid rgba(98, 198, 247, 0.18);
  border-top-color: var(--ov-accent);
  animation: ovSpin 0.9s linear infinite;
}

@keyframes ovSpin {
  to {
    transform: rotate(360deg);
  }
}

/* 巡屏顶部进度光丝。 */
.tour-bar {
  position: absolute;
  top: 0;
  left: 0;
  width: 100%;
  height: 2px;
  z-index: 35;
  transform-origin: left center;
  transform: scaleX(0);
  background: linear-gradient(90deg, rgba(55, 109, 202, 0.3), var(--ov-accent) 75%, var(--ov-cyan));
  box-shadow: 0 0 12px rgba(98, 198, 247, 0.65);
  opacity: 0;
  pointer-events: none;
  transition: opacity 200ms ease;
}

.overview-stage.is-touring .tour-bar {
  opacity: 1;
}

/* 上半区：无边界渐隐天幕 + 轻磨砂控制条 + 三联无框光学面板。 */
.upper-deck-layer {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  z-index: 12;
  pointer-events: none;
  padding: 12px 20px 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.upper-deck-layer::before {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  bottom: -44px;
  z-index: -1;
  pointer-events: none;
  background: linear-gradient(
    180deg,
    rgba(7, 11, 19, 0.86) 0%,
    rgba(7, 11, 19, 0.62) 68%,
    rgba(7, 11, 19, 0) 100%
  );
}

.control-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.glass-capsule {
  position: relative;
  pointer-events: auto;
  border-radius: 11px;
  background: rgba(15, 24, 40, 0.56);
  backdrop-filter: blur(14px) saturate(1.2);
  -webkit-backdrop-filter: blur(14px) saturate(1.2);
  border: 1px solid rgba(130, 202, 255, 0.14);
  box-shadow: 0 8px 24px -8px rgba(0, 0, 0, 0.45);
  overflow: hidden;
}

.top-left-hud,
.top-right-hud {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
}

.scope-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 26px;
  padding: 0 10px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ov-ink-2);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color 160ms ease,
    color 160ms ease,
    border-color 160ms ease;
}

.scope-btn:hover {
  background: var(--ov-pill-hover);
  color: var(--ov-ink-1);
}

.scope-btn.active {
  background: var(--ov-pill-active-bg);
  border-color: var(--ov-pill-active-border);
  color: var(--ov-pill-active-ink);
  font-weight: 650;
}

.scope-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--ov-emerald);
}

.scope-btn.is-disconnected .scope-dot {
  background: var(--ov-amber);
  box-shadow: 0 0 6px rgba(244, 161, 60, 0.72);
}

.scope-btn.is-fault .scope-dot,
.scope-btn.is-standby .scope-dot {
  background: var(--ov-danger);
  box-shadow: 0 0 6px rgba(255, 77, 94, 0.72);
}

.review-hud-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 9px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: rgba(132, 204, 255, 0.06);
  color: var(--ov-ink-3);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color 150ms ease,
    border-color 150ms ease,
    color 150ms ease;
}

.review-hud-btn:hover {
  background: var(--ov-pill-hover);
  color: var(--ov-ink-1);
}

.review-hud-btn.has-pending {
  background: rgba(244, 161, 60, 0.18);
  border-color: rgba(244, 161, 60, 0.56);
  color: var(--ov-amber-ink);
  font-weight: 650;
}

.review-hud-btn.has-pending:hover {
  background: rgba(244, 161, 60, 0.28);
  border-color: rgba(255, 196, 112, 0.78);
}

.review-hud-count {
  font-family: var(--ov-font-mono);
  font-variant-numeric: tabular-nums;
  font-weight: 700;
}

.scope-btn.is-unconfigured {
  border: 1px dashed rgba(108, 198, 255, 0.34);
  color: rgba(146, 204, 248, 0.78);
}

.scope-btn.is-unconfigured .scope-dot {
  background: transparent;
  border: 1.2px dashed rgba(108, 198, 255, 0.8);
}

.hud-divider {
  width: 1px;
  height: 14px;
  background: var(--ov-glass-outer-ring);
}

.hud-date {
  font-family: var(--ov-font-mono);
  font-size: 11.5px;
  color: var(--ov-ink-3);
  padding: 0 4px;
  font-variant-numeric: tabular-nums;
}

.period-switch {
  position: relative;
  display: inline-grid;
  grid-template-columns: repeat(3, 1fr);
  padding: 2px;
  border-radius: 7px;
  background: rgba(132, 204, 255, 0.09);
}

.period-thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: calc((100% - 4px) / 3);
  height: calc(100% - 4px);
  border-radius: 5px;
  background: var(--ov-glass-bg-strong);
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.28);
  transition: transform 260ms var(--ov-ease-spring);
  pointer-events: none;
}

.period-btn {
  position: relative;
  z-index: 1;
  min-width: 44px;
  height: 22px;
  border: 0;
  background: transparent;
  color: var(--ov-ink-3);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}

.period-btn.active {
  color: #ffffff;
  font-weight: 650;
}

.ctrl-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 26px;
  padding: 0 9px;
  border-radius: 7px;
  border: 1px solid transparent;
  background: rgba(132, 204, 255, 0.09);
  color: var(--ov-ink-2);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  transition:
    background-color 150ms ease,
    border-color 150ms ease,
    color 150ms ease;
}

.ctrl-btn:hover {
  background: var(--ov-pill-hover);
  color: var(--ov-ink-1);
}

.ctrl-btn.active {
  background: var(--ov-pill-active-bg);
  border-color: var(--ov-pill-active-border);
  color: var(--ov-pill-active-ink);
  font-weight: 600;
}

.ctrl-btn svg {
  width: 12.5px;
  height: 12.5px;
  flex: none;
}

/* ==================== 3D 空间投影吊牌与机台右上角无边框数据区 ==================== */
.world-badges {
  position: absolute;
  inset: 0;
  z-index: 6;
  pointer-events: none;
  overflow: hidden;
}

.m-badge {
  --stem-col: rgba(98, 220, 255, 0.86);
  --gleam-col: rgba(34, 224, 160, 0.42);
  --stem-rise: -22px;
  position: absolute;
  left: 0;
  top: 0;
  transform: translate(-50%, -100%);
  display: none;
  flex-direction: column;
  align-items: center;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: pointer;
  pointer-events: none;
  user-select: none;
  white-space: nowrap;
  transition: opacity 240ms ease;
}

.m-badge.stage-idle {
  --stem-col: rgba(124, 170, 214, 0.48);
}

.m-badge.stage-disconnected {
  --stem-col: rgba(244, 161, 60, 0.56);
}

.m-badge.stage-disconnected .m-card {
  border-color: rgba(244, 161, 60, 0.44);
}

.m-badge.stage-fault {
  --stem-col: rgba(255, 77, 94, 0.72);
}

.m-badge.stage-fault .m-card {
  border-color: rgba(255, 77, 94, 0.62);
  box-shadow: 0 10px 24px rgba(48, 8, 16, 0.54);
}

.m-badge.has-review .m-card {
  border-color: rgba(244, 161, 60, 0.54);
}

.m-badge.stage-standby {
  --stem-col: rgba(255, 94, 110, 0.48);
}

.m-badge.stage-standby .m-card {
  border-color: rgba(255, 94, 110, 0.4);
}

.m-badge.stage-unconfigured {
  --stem-col: rgba(104, 196, 255, 0.56);
}

.m-badge.stage-unconfigured .m-card {
  background: rgba(10, 22, 40, 0.74);
  border: 1px dashed rgba(108, 198, 255, 0.48);
  box-shadow: 0 8px 20px rgba(0, 0, 0, 0.36);
}

.m-badge.stage-unconfigured .m-badge-led {
  background: transparent;
  border: 1.4px dashed #74caff;
  box-shadow: none;
}

.m-badge.stage-unconfigured .m-code {
  background: rgba(78, 164, 235, 0.14);
  border-color: rgba(108, 198, 255, 0.34);
  color: #88d0ff;
}

.m-badge.stage-unconfigured .m-badge-name {
  color: rgba(196, 226, 255, 0.86);
  font-weight: 500;
}

.m-badge.stage-unconfigured .m-stage-pill {
  background: rgba(78, 164, 235, 0.14);
  border: 1px dashed rgba(108, 198, 255, 0.42);
  color: #8ad2ff;
}

.m-badge.stage-unconfigured .m-stem-line {
  width: 0;
  background: transparent;
  border-left: 1px dashed rgba(108, 198, 255, 0.56);
}

.m-badge.stage-scanning {
  --stem-col: rgba(98, 220, 255, 0.86);
}

.m-badge.stage-locked {
  --stem-col: rgba(48, 224, 164, 0.88);
  --gleam-col: rgba(34, 224, 160, 0.42);
}

.m-card {
  position: relative;
  display: inline-flex;
  flex-direction: column;
  padding: 5px 10px 6px 8px;
  border-radius: 10px;
  background: var(--ov-badge-bg);
  border: 1px solid var(--ov-glass-border);
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.44);
  overflow: hidden;
  pointer-events: auto;
  transition:
    border-color 180ms ease,
    box-shadow 200ms ease,
    transform 200ms var(--ov-ease-expo);
}

.m-card::after {
  content: '';
  position: absolute;
  inset: -2px;
  background: linear-gradient(112deg, transparent 20%, var(--gleam-col) 50%, transparent 80%);
  transform: translateX(-135%);
  pointer-events: none;
  opacity: 0;
}

.m-badge.is-gleam .m-card::after {
  opacity: 1;
  animation: badgeGleamSweep 620ms var(--ov-ease-expo) forwards;
}

@keyframes badgeGleamSweep {
  0% {
    transform: translateX(-135%);
    opacity: 0.95;
  }
  100% {
    transform: translateX(135%);
    opacity: 0;
  }
}

.m-badge:hover .m-card,
.m-badge.is-hovered .m-card {
  transform: translateY(-1.5px);
  border-color: var(--ov-accent);
  box-shadow:
    0 0 0 1px var(--ov-accent),
    0 10px 24px rgba(0, 0, 0, 0.5);
}

.m-badge.is-selected .m-card {
  border-color: var(--ov-accent);
  box-shadow:
    0 0 0 1.5px var(--ov-accent),
    0 12px 26px rgba(24, 96, 178, 0.35);
}

.m-badge.is-dimmed {
  opacity: 0.28;
}

.m-badge.is-dimmed:hover {
  opacity: 0.92;
}

.m-card-row {
  position: relative;
  z-index: 1;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.m-led-wrap {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 10px;
  height: 10px;
  flex: none;
}

.m-badge-led {
  width: 6.5px;
  height: 6.5px;
  border-radius: 50%;
  background: var(--ov-emerald);
  box-shadow: 0 0 7px rgba(48, 224, 164, 0.72);
}

.m-badge.stage-idle .m-badge-led {
  background: #6f85a3;
  box-shadow: none;
}

.m-badge.stage-disconnected .m-badge-led {
  background: var(--ov-amber);
  box-shadow: 0 0 8px rgba(244, 161, 60, 0.8);
}

.m-badge.stage-fault .m-badge-led,
.m-badge.stage-standby .m-badge-led {
  background: var(--ov-danger);
  box-shadow: 0 0 8px rgba(255, 77, 94, 0.82);
}

.m-badge.stage-scanning .m-badge-led {
  background: var(--ov-cyan);
  box-shadow: 0 0 8px rgba(138, 234, 255, 0.82);
}

.m-led-radar {
  position: absolute;
  inset: 1.5px;
  border-radius: 50%;
  border: 1.2px solid var(--ov-amber);
  opacity: 0;
  pointer-events: none;
}

@keyframes ledRadar {
  0% {
    transform: scale(1);
    opacity: 0.78;
  }
  75%,
  100% {
    transform: scale(2.85);
    opacity: 0;
  }
}

@keyframes ovBreathe {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.45;
    transform: scale(0.84);
  }
}

.m-code {
  padding: 0.5px 4px;
  border-radius: 4px;
  background: var(--ov-pill-bg);
  border: 1px solid var(--ov-glass-outer-ring);
  font-family: var(--ov-font-mono);
  font-size: 9.5px;
  font-weight: 700;
  line-height: 14px;
  color: var(--slot-color);
}

.m-badge-name {
  font-size: 12px;
  font-weight: 650;
  color: var(--ov-ink-1);
}

.m-stage-pill {
  padding: 0.5px 5.5px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 650;
  line-height: 14px;
  border: 1px solid transparent;
}

.m-badge.stage-idle .m-stage-pill {
  background: rgba(100, 128, 166, 0.16);
  border-color: rgba(100, 128, 166, 0.28);
  color: var(--ov-ink-2);
}

.m-badge.stage-disconnected .m-stage-pill {
  background: rgba(244, 161, 60, 0.18);
  border-color: rgba(244, 161, 60, 0.52);
  color: var(--ov-amber-ink);
  font-weight: 700;
}

.m-badge.stage-fault .m-stage-pill,
.m-badge.stage-standby .m-stage-pill {
  background: rgba(255, 77, 94, 0.2);
  border-color: rgba(255, 94, 110, 0.56);
  color: var(--ov-danger-ink);
  font-weight: 700;
}

.m-review-pill {
  padding: 0.5px 5px;
  border-radius: 4px;
  background: rgba(244, 161, 60, 0.18);
  border: 1px solid rgba(244, 161, 60, 0.54);
  color: var(--ov-amber-ink);
  font-size: 9.5px;
  font-weight: 700;
  line-height: 14px;
  flex: none;
}

.m-fault-link {
  display: inline-flex;
  align-items: center;
  padding: 0.5px 6px;
  border-radius: 4px;
  border: 1px solid rgba(255, 94, 110, 0.62);
  background: rgba(255, 77, 94, 0.22);
  color: #ffc8ce;
  font-size: 10px;
  font-weight: 700;
  line-height: 14px;
  cursor: pointer;
  flex: none;
  transition:
    background-color 140ms ease,
    border-color 140ms ease,
    color 140ms ease;
}

.m-fault-link:hover {
  background: rgba(255, 77, 94, 0.36);
  border-color: rgba(255, 136, 148, 0.84);
  color: #ffffff;
}

/* 头顶吊牌下半区紧凑 2 行 4 类 OCR 文字。 */
.m-ocr-block {
  position: relative;
  z-index: 1;
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-top: 4px;
  padding-top: 4px;
  border-top: 1px solid rgba(132, 206, 255, 0.16);
  min-width: 196px;
  max-width: 244px;
  text-align: left;
  font-family: var(--ov-font-mono);
  font-variant-numeric: tabular-nums;
  transition: opacity 180ms ease;
}

.m-ocr-block.is-dimmed {
  opacity: 0.45;
}

.m-ocr-long {
  display: block;
  font-size: 11px;
  font-weight: 650;
  line-height: 15px;
  color: var(--ov-ink-1);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.m-ocr-sub {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  font-weight: 600;
  line-height: 15px;
  color: var(--ov-ink-2);
  min-width: 0;
}

.m-ocr-serial-wrap {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}

.m-ocr-val {
  color: var(--ov-ink-2);
}

.m-ocr-extra {
  display: inline-flex;
  align-items: center;
  padding: 0 3.5px;
  border-radius: 3px;
  background: rgba(98, 198, 247, 0.2);
  border: 1px solid rgba(114, 214, 255, 0.36);
  color: var(--ov-cyan);
  font-size: 9.5px;
  font-weight: 700;
  line-height: 13px;
}

.m-ocr-sep {
  color: var(--ov-ink-4);
  flex: none;
}

.m-badge.stage-scanning .m-stage-pill {
  background: rgba(21, 148, 212, 0.18);
  border-color: rgba(98, 220, 255, 0.32);
  color: #84ecff;
}

.m-badge.stage-locked .m-stage-pill {
  background: rgba(48, 224, 164, 0.15);
  border-color: rgba(48, 224, 164, 0.32);
  color: var(--ov-emerald-ink);
}

.m-eq {
  display: inline-flex;
  align-items: flex-end;
  gap: 1.5px;
  width: 9px;
  height: 10px;
  flex: none;
}

.m-eq i {
  display: block;
  width: 2px;
  height: 10px;
  border-radius: 1.5px;
  background: var(--ov-cyan);
  transform-origin: bottom center;
  transform: scaleY(0.24);
  opacity: 0.46;
  transition:
    transform 220ms ease,
    background-color 200ms ease,
    opacity 200ms ease;
}

.m-badge.stage-disconnected .m-eq i,
.m-badge.stage-standby .m-eq i {
  background: #6f85a3;
  opacity: 0.32;
}

.m-badge.stage-scanning .m-eq i {
  opacity: 0.92;
  background: var(--ov-cyan);
}

.m-badge.stage-scanning .m-eq i:nth-child(1) {
  animation: eqWaveA 0.72s ease-in-out infinite;
}

.m-badge.stage-scanning .m-eq i:nth-child(2) {
  animation: eqWaveB 0.58s ease-in-out infinite;
}

.m-badge.stage-scanning .m-eq i:nth-child(3) {
  animation: eqWaveC 0.84s ease-in-out infinite;
}

.m-badge.stage-locked .m-eq i {
  opacity: 0.88;
  background: var(--ov-emerald);
}

.m-badge.stage-locked .m-eq i:nth-child(1) {
  transform: scaleY(0.56);
}

.m-badge.stage-locked .m-eq i:nth-child(2) {
  transform: scaleY(0.9);
}

.m-badge.stage-locked .m-eq i:nth-child(3) {
  transform: scaleY(0.46);
}

@keyframes eqWaveA {
  0%,
  100% {
    transform: scaleY(0.32);
  }
  50% {
    transform: scaleY(0.95);
  }
}

@keyframes eqWaveB {
  0%,
  100% {
    transform: scaleY(0.86);
  }
  50% {
    transform: scaleY(0.28);
  }
}

@keyframes eqWaveC {
  0%,
  100% {
    transform: scaleY(0.45);
  }
  45% {
    transform: scaleY(1);
  }
  75% {
    transform: scaleY(0.3);
  }
}

.m-prog-track {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 2px;
  background: rgba(154, 214, 255, 0.12);
  overflow: hidden;
}

.m-prog-fill {
  display: block;
  width: 100%;
  height: 100%;
  transform-origin: left center;
  transform: scaleX(0);
  background: linear-gradient(90deg, var(--ov-accent), var(--ov-cyan));
}

.m-badge.stage-idle .m-prog-fill,
.m-badge.stage-standby .m-prog-fill {
  background: rgba(112, 140, 176, 0.55);
}

.m-badge.stage-locked .m-prog-fill {
  background: linear-gradient(90deg, var(--ov-cyan), var(--ov-emerald));
}

.m-stem {
  position: relative;
  display: block;
  width: 12px;
  height: 26px;
  pointer-events: none;
}

.m-stem-line {
  position: absolute;
  left: 50%;
  top: 0;
  bottom: 1px;
  width: 1px;
  transform: translateX(-50%);
  background: linear-gradient(180deg, var(--stem-col) 0%, rgba(98, 198, 247, 0.18) 100%);
}

.m-stem-bead {
  position: absolute;
  left: 50%;
  bottom: 1px;
  width: 3.5px;
  height: 5.5px;
  border-radius: 99px;
  background: var(--ov-cyan);
  box-shadow: 0 0 7px var(--ov-cyan);
  transform: translate(-50%, 0);
  opacity: 0;
}

.m-badge.stage-scanning .m-stem-bead {
  animation: stemBeadRise 1.15s cubic-bezier(0.24, 0.82, 0.36, 1) infinite;
}

@keyframes stemBeadRise {
  0% {
    transform: translate(-50%, 0);
    opacity: 0;
  }
  18% {
    opacity: 1;
  }
  82% {
    opacity: 0.95;
  }
  100% {
    transform: translate(-50%, var(--stem-rise));
    opacity: 0;
  }
}

.m-stem-anchor {
  position: absolute;
  left: 50%;
  bottom: -2px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  transform: translateX(-50%);
  background: var(--stem-col);
  box-shadow: 0 0 8px var(--stem-col);
}

@media (max-height: 740px) {
  .m-badge {
    --stem-rise: -13px;
  }
  .m-stem {
    height: 16px;
  }
}

/* 每台皮带机右上角无边框悬浮宽矩阵文字（整像素档位防模糊）。 */
.m-side-card {
  --pin-col: rgba(98, 216, 255, 0.82);
  --line-col: rgba(110, 214, 255, 0.5);
  --sep-col: rgba(136, 214, 255, 0.26);
  --pulse-col: #44f2b8;
  --ms-halo: 0 1px 2px rgba(4, 8, 16, 0.58);
  --ms-label-ink: #dceaff;
  position: absolute;
  left: 0;
  top: 0;
  display: none;
  flex-direction: column;
  align-items: flex-start;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: pointer;
  pointer-events: none;
  user-select: none;
  white-space: nowrap;
  text-align: left;
  transition: opacity 240ms ease;
}

.m-side-card.is-disconnected {
  --pin-col: rgba(244, 161, 60, 0.68);
  --line-col: rgba(118, 142, 174, 0.34);
}

.m-side-card.is-fault {
  --pin-col: rgba(255, 77, 94, 0.78);
  --line-col: rgba(255, 94, 110, 0.44);
}

.m-side-card.is-standby {
  --pin-col: rgba(255, 94, 110, 0.62);
  --line-col: rgba(118, 142, 174, 0.32);
}

.m-side-card.is-unconfigured {
  --pin-col: rgba(114, 206, 255, 0.72);
  --line-col: rgba(114, 206, 255, 0.52);
  --sep-col: rgba(114, 206, 255, 0.3);
  --ms-label-ink: rgba(182, 222, 252, 0.88);
}

.m-side-card.is-unconfigured .ms-dot {
  background: transparent;
  border: 1.5px dashed #7ed0ff;
  box-shadow: none;
}

.m-side-card.is-unconfigured .ms-period-txt {
  color: rgba(210, 236, 255, 0.94);
  font-weight: 600;
}

.m-side-card.is-unconfigured .ms-hz-val {
  color: rgba(154, 210, 252, 0.88);
}

.m-side-card.is-unconfigured .ms-bar-track {
  height: 0;
  background: transparent;
  border-top: 1px dashed rgba(122, 208, 255, 0.5);
  overflow: visible;
}

.m-side-card.is-unconfigured .ms-divider {
  height: 0;
  background: transparent;
  border-top: 1px dashed rgba(122, 208, 255, 0.54);
}

.m-side-card.is-unconfigured .ms-share-val,
.m-side-card.is-unconfigured .ms-cell strong {
  color: rgba(176, 218, 252, 0.82);
}

.m-side-card.is-unconfigured .ms-pin-line {
  width: 0;
  background: transparent;
  border-left: 1px dashed rgba(108, 198, 255, 0.56);
}

.ms-body {
  position: relative;
  width: 264px;
  padding: 4px 0 6px;
  background: transparent;
  border: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  pointer-events: auto;
  text-shadow: var(--ms-halo);
  transition: transform 200ms var(--ov-ease-expo);
}

.m-side-card:hover .ms-body,
.m-side-card.is-hovered .ms-body {
  transform: translateY(-2px);
}

.m-side-card.is-dimmed {
  opacity: 0.26;
}

.m-side-card.is-dimmed:hover {
  opacity: 0.92;
}

.ms-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 0 4px;
}

.ms-head-left {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.ms-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ov-emerald);
  box-shadow: 0 0 8px rgba(48, 224, 164, 0.72);
  flex: none;
}

.m-side-card.is-disconnected .ms-dot {
  background: var(--ov-amber);
  box-shadow: 0 0 8px rgba(244, 161, 60, 0.78);
}

.m-side-card.is-disconnected .ms-hz-val {
  color: var(--ov-amber-ink);
  font-weight: 700;
}

.m-side-card.is-fault .ms-dot,
.m-side-card.is-standby .ms-dot {
  background: var(--ov-danger);
  box-shadow: 0 0 8px rgba(255, 77, 94, 0.78);
}

.m-side-card.is-fault .ms-hz-val,
.m-side-card.is-standby .ms-hz-val {
  color: var(--ov-danger-ink);
  font-weight: 700;
}

.ms-hz-val.is-freq-measuring {
  color: var(--ov-cyan);
  font-weight: 650;
}

.ms-hz-val.is-freq-missing {
  color: var(--ov-amber-ink);
  font-weight: 700;
}

.ms-period-txt {
  font-size: 15px;
  line-height: 20px;
  font-weight: 700;
  color: var(--ov-ink-1);
  transition: color 180ms ease;
}

.m-side-card:hover .ms-period-txt,
.m-side-card.is-hovered .ms-period-txt,
.m-side-card.is-selected .ms-period-txt {
  color: var(--ov-accent);
}

.ms-hz-val {
  font-family: var(--ov-font-mono);
  font-size: 13px;
  line-height: 18px;
  font-weight: 600;
  color: var(--ov-ink-2);
  font-variant-numeric: tabular-nums;
}

.ms-head-right {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  flex: none;
}

.ms-bar-track {
  width: 44px;
  height: 4px;
  border-radius: 99px;
  background: rgba(146, 214, 255, 0.2);
  overflow: hidden;
}

.ms-bar-fill {
  display: block;
  height: 100%;
  border-radius: 99px;
  background: var(--slot-color);
  transition: width 460ms var(--ov-ease-expo);
}

.ms-share-val {
  font-family: var(--ov-font-mono);
  font-size: 21px;
  font-weight: 800;
  line-height: 22px;
  letter-spacing: -0.02em;
  color: var(--ov-ink-1);
  font-variant-numeric: tabular-nums;
}

.ms-divider {
  position: relative;
  width: 100%;
  height: 1px;
  background: linear-gradient(90deg, var(--line-col) 0%, var(--sep-col) 86%, transparent 100%);
  overflow: hidden;
  transition: height 180ms ease;
}

.m-side-card:hover .ms-divider,
.m-side-card.is-hovered .ms-divider,
.m-side-card.is-selected .ms-divider {
  height: 2px;
  background: linear-gradient(90deg, var(--ov-accent) 0%, var(--line-col) 86%, transparent 100%);
}

.ms-divider::after {
  content: '';
  position: absolute;
  inset: 0;
  width: 48%;
  background: linear-gradient(90deg, transparent, var(--pulse-col) 55%, #ffffff 78%, transparent);
  transform: translateX(-120%);
  opacity: 0;
}

.m-side-card.pulse-commit .ms-divider::after {
  --pulse-col: #18d496;
  animation: msDividerSweep 560ms var(--ov-ease-expo) forwards;
}

@keyframes msDividerSweep {
  0% {
    transform: translateX(-110%);
    opacity: 1;
  }
  100% {
    transform: translateX(240%);
    opacity: 0;
  }
}

.ms-matrix {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  padding-top: 2px;
}

.ms-cell {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 2px 4px;
}

.ms-cell + .ms-cell::before {
  content: '';
  position: absolute;
  left: 0;
  top: 14%;
  bottom: 14%;
  width: 1px;
  background: linear-gradient(180deg, transparent, var(--sep-col), transparent);
}

.ms-cell span {
  font-size: 14px;
  line-height: 18px;
  font-weight: 600;
  color: var(--ms-label-ink);
  letter-spacing: 0.02em;
}

.ms-cell strong {
  font-family: var(--ov-font-mono);
  font-size: 25px;
  font-weight: 800;
  line-height: 28px;
  letter-spacing: -0.025em;
  color: var(--ov-ink-1);
  font-variant-numeric: tabular-nums;
  transform-origin: center center;
}

.m-side-card.pulse-commit .ms-total-val {
  animation: msTickPop 400ms var(--ov-ease-spring);
}

@keyframes msTickPop {
  0% {
    transform: scale(1);
  }
  38% {
    transform: scale(1.14);
  }
  100% {
    transform: scale(1);
  }
}

.ms-pin {
  position: relative;
  display: block;
  width: 12px;
  height: 11px;
  margin-left: 52px;
  pointer-events: none;
}

.ms-pin-line {
  position: absolute;
  left: 50%;
  top: 0;
  bottom: 1px;
  width: 1px;
  transform: translateX(-50%);
  background: linear-gradient(180deg, var(--pin-col) 0%, rgba(98, 216, 255, 0.16) 100%);
}

.ms-pin-dot {
  position: absolute;
  left: 50%;
  bottom: -2px;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  transform: translateX(-50%);
  background: var(--pin-col);
  box-shadow: 0 0 8px var(--pin-col);
}

/* 整像素多档响应式缩放，避免小数像素字号与亚像素列宽发糊。 */
@media (min-width: 1800px) {
  .ms-body {
    width: 312px;
    gap: 9px;
  }
  .ms-period-txt {
    font-size: 17px;
    line-height: 22px;
  }
  .ms-hz-val {
    font-size: 15px;
    line-height: 20px;
  }
  .ms-bar-track {
    width: 52px;
  }
  .ms-share-val {
    font-size: 24px;
    line-height: 24px;
  }
  .ms-cell {
    gap: 5px;
    padding: 2px 6px;
  }
  .ms-cell span {
    font-size: 15px;
    line-height: 20px;
  }
  .ms-cell strong {
    font-size: 27px;
    line-height: 30px;
  }
  .ms-pin {
    height: 12px;
    margin-left: 63px;
  }
}

@media (max-width: 1559px) {
  .ms-body {
    width: 240px;
    gap: 7px;
  }
  .ms-period-txt {
    font-size: 14px;
    line-height: 18px;
  }
  .ms-hz-val {
    font-size: 13px;
    line-height: 18px;
  }
  .ms-bar-track {
    width: 38px;
  }
  .ms-share-val {
    font-size: 19px;
    line-height: 20px;
  }
  .ms-cell {
    gap: 4px;
    padding: 2px 4px;
  }
  .ms-cell span {
    font-size: 13px;
    line-height: 17px;
  }
  .ms-cell strong {
    font-size: 22px;
    line-height: 25px;
  }
  .ms-pin {
    height: 10px;
    margin-left: 47px;
  }
}

@media (max-width: 1360px) {
  .ms-body {
    width: 222px;
    gap: 6px;
  }
  .ms-period-txt {
    font-size: 14px;
    line-height: 18px;
  }
  .ms-hz-val {
    font-size: 12px;
    line-height: 16px;
  }
  .ms-bar-track {
    width: 32px;
  }
  .ms-share-val {
    font-size: 18px;
    line-height: 19px;
  }
  .ms-cell {
    gap: 3px;
    padding: 2px 2px;
  }
  .ms-cell span {
    font-size: 13px;
    line-height: 17px;
  }
  .ms-cell strong {
    font-size: 20px;
    line-height: 23px;
  }
  .ms-pin {
    height: 9px;
    margin-left: 43px;
  }
}

@media (max-height: 820px) {
  .upper-deck-layer {
    padding: 8px 18px 0;
    gap: 6px;
  }
}

@media (max-height: 760px) {
  .ms-body {
    padding: 2px 0 4px;
    gap: 5px;
  }
  .ms-cell {
    gap: 2px;
    padding: 1px 2px;
  }
  .ms-pin {
    height: 8px;
  }
}

.overview-message {
  color: var(--ov-ink-2);
  padding: 10px;
}
.fallback-stations {
  position: absolute;
  inset: 53% 5% 5%;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  align-items: center;
  gap: 3%;
}
.fallback-stations .fallback-card {
  display: grid;
  gap: 7px;
  padding: 16px 18px;
  background: #111b2a;
  color: var(--ov-ink-2);
  border: 1px solid #314456;
  border-top: 2px solid var(--slot-color);
  border-radius: 8px;
  cursor: pointer;
}
.fallback-stations .fallback-card[aria-pressed='true'] {
  border-color: var(--slot-color);
}
.fallback-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.fallback-stage {
  font-size: 12px;
  color: var(--ov-ink-3);
}
.fallback-stage.stage-fault {
  color: var(--ov-danger-ink);
  font-weight: 700;
}
.fallback-ocr {
  max-width: 100%;
  min-width: 0;
}
</style>
