<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import BeltViewportCanvas from './BeltViewportCanvas.vue'
import FrequencyInstrumentCanvas, { type FrequencyWavePoint } from './FrequencyInstrumentCanvas.vue'
import {
  computeCycleDurationSec,
  isCycleInProgress,
  isCycleTextFinalized,
  resolveDisplayOcrSlots,
  resolveStagePipes,
} from '../lib/ocrSlots'
import { formatFrequency, reviewStatus } from '../lib/format'
import type { CycleRecord, RuntimeCycle, RuntimeMachine } from '../lib/types'

interface Props {
  machine: RuntimeMachine
  indexLabel: string
  cycle?: RuntimeCycle
  latestRecord?: CycleRecord
  wavePoints: FrequencyWavePoint[]
  monitoringRunning: boolean
  capturing: boolean
  frequencyListening: boolean
}

const props = defineProps<Props>()

const emit = defineEmits<{
  'view-abnormal': [machineId: string]
  'open-review': []
}>()

const cardRef = ref<HTMLElement | null>(null)
const overflowOpen = ref(false)
const copiedKey = ref('')
const sweepActive = ref(false)
const liveElapsedSec = ref(0)

let copyTimer: ReturnType<typeof setTimeout> | undefined
let elapsedTimer: ReturnType<typeof setInterval> | undefined

// 相机连接失败或存在故障原因时视为故障态。
const hasCameraFailure = computed(() => props.machine.camera_state === '连接失败')
const hasFailure = computed(() => Boolean(props.machine.failure_reason) || hasCameraFailure.value)
const failureTitle = computed(() => (hasCameraFailure.value ? '相机连接失败' : '设备故障'))

// 汇总硬件序列号提示，便于悬停查看。
const deviceSerialTitle = computed(
  () =>
    `相机：${props.machine.camera_serial || '—'} · 频率仪：${props.machine.frequency_meter_serial || '—'}`,
)

// 判断当前是否处于本轮采集中或字符识别进行中。
const cycleInProgress = computed(() => isCycleInProgress(props.cycle))
const textFinalized = computed(() => {
  if (props.cycle) return isCycleTextFinalized(props.cycle)
  return Boolean(props.latestRecord)
})

// 关联当前周期匹配的已入库记录，用于读取带分类条目与待复核标记。
const matchedRecord = computed(() => {
  if (!props.latestRecord) return undefined
  if (!props.cycle) return props.latestRecord
  return props.latestRecord.cycle_id === props.cycle.cycle_id ? props.latestRecord : undefined
})

const needsReview = computed(() => {
  if (!matchedRecord.value) return false
  return reviewStatus(matchedRecord.value) === 'pending'
})

// 汇总周期报错或机器警告提示，用于底部状态区简短展示。
const errorHint = computed(() => {
  const firstError = props.cycle?.errors?.find((item) => item.trim())
  if (firstError) return firstError
  if (props.machine.warning?.trim()) return props.machine.warning.trim()
  return ''
})

// 解析左三右四 OCR 槽位数据。
const ocrSlots = computed(() => resolveDisplayOcrSlots(props.cycle, props.latestRecord))
const extraSerialCount = computed(() => Math.max(0, ocrSlots.value.serials.length - 4))

// 提取当前频率数值：进行中显示实时周期频率，否则优先实时周期并回退最近入库记录。
const displayedHz = computed(() => {
  if (props.cycle) return props.cycle.final_frequency_hz
  return props.latestRecord?.final_frequency_hz ?? null
})

// 计算展示周期耗时文本。
const durationText = computed(() => {
  if (cycleInProgress.value) {
    return `${liveElapsedSec.value.toFixed(2)}s`
  }
  const sec = props.cycle
    ? computeCycleDurationSec(props.cycle.start_time, props.cycle.finish_time)
    : computeCycleDurationSec(props.latestRecord?.start_time, props.latestRecord?.finish_time)
  return sec !== null ? `${sec.toFixed(2)}s` : '—'
})

// 卡片视觉状态驱动顶部状态色条与边框色调。
const podVisualState = computed(() => {
  if (hasFailure.value) return 'fault'
  if (cycleInProgress.value || props.capturing) return 'capturing'
  if (needsReview.value || Boolean(errorHint.value)) return 'review'
  return 'idle'
})

// 五段周期导光条状态。
const stagePipes = computed(() => resolveStagePipes(props.cycle, hasFailure.value, needsReview.value))

// 底部状态文字。
const footerLabel = computed(() => {
  if (hasFailure.value) return hasCameraFailure.value ? '相机离线' : '设备故障'
  if (props.capturing) return '采集中…'
  if (cycleInProgress.value) {
    return props.cycle?.stages?.character_recognition === 'running' ? '识别中…' : '处理中…'
  }
  if (props.cycle?.state === 'SAVING_RESULT') return '正在入库…'
  if (needsReview.value) return '待复核'
  if (textFinalized.value) return '识别通过'
  return props.machine.waiting_cycle_reset ? '等待复位' : '待机就绪'
})

const cycleKey = computed(() => props.cycle?.cycle_id || props.latestRecord?.cycle_id || '')

// 跟随鼠标移动更新卡片边框微光坐标。
function onMouseMove(event: MouseEvent) {
  const el = cardRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  el.style.setProperty('--mx', `${(event.clientX - rect.left).toFixed(1)}px`)
  el.style.setProperty('--my', `${(event.clientY - rect.top).toFixed(1)}px`)
}

// 单击任意识别码复制到剪贴板并显示短暂勾选反馈。
async function copyCode(key: string, text: string) {
  if (!text) return
  try {
    await navigator.clipboard?.writeText(text)
  } catch {
    // 剪贴板不可用时静默保留视觉反馈。
  }
  copiedKey.value = key
  if (copyTimer) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => {
    if (copiedKey.value === key) copiedKey.value = ''
  }, 1100)
}

// 周期进行中按 100ms 刷新计时显示。
function syncElapsedTimer() {
  if (elapsedTimer) {
    clearInterval(elapsedTimer)
    elapsedTimer = undefined
  }
  if (!cycleInProgress.value || !props.cycle?.start_time) {
    liveElapsedSec.value = 0
    return
  }
  const startMs = Date.parse(props.cycle.start_time)
  const update = () => {
    if (!Number.isFinite(startMs)) {
      liveElapsedSec.value = 0
      return
    }
    liveElapsedSec.value = Math.max(0, (Date.now() - startMs) / 1000)
  }
  update()
  elapsedTimer = setInterval(update, 100)
}

watch([cycleInProgress, () => props.cycle?.start_time], syncElapsedTimer, { immediate: true })

// 新周期文字最终确定时在 OCR 码盘触发一次轻扫光效果。
watch(
  () => [cycleKey.value, textFinalized.value] as const,
  ([, finalized], [, prevFinalized]) => {
    if (finalized && !prevFinalized) {
      sweepActive.value = false
      requestAnimationFrame(() => {
        sweepActive.value = true
      })
    }
  },
)

onBeforeUnmount(() => {
  if (copyTimer) clearTimeout(copyTimer)
  if (elapsedTimer) clearInterval(elapsedTimer)
})
</script>

<template>
  <div class="pod-shell" :data-state="podVisualState">
    <article
      ref="cardRef"
      class="machine-pod"
      :aria-label="`${machine.machine_name} 实时监测卡片`"
      @mousemove="onMouseMove"
    >
      <div
        class="pod-blade"
        :class="{ passed: textFinalized && podVisualState === 'idle' }"
        aria-hidden="true"
      />

      <!-- 1. 精简机台头部 -->
      <header class="pod-head">
        <div class="ph-left">
          <div class="unit-tag" :title="deviceSerialTitle">
            <span class="ph-idx tnum">{{ indexLabel }}</span>
            <h3 class="ph-name">{{ machine.machine_name }}</h3>
          </div>
          <div class="leds">
            <span class="led-item" title="DI 触发状态">
              <span class="tally" :class="{ ice: capturing || cycleInProgress }" />
              <span class="led-txt tnum">DI</span>
            </span>
            <span class="led-item" :title="machine.camera_state || '相机状态'">
              <span
                class="tally"
                :class="{
                  red: hasFailure,
                  ice: !hasFailure && capturing,
                  green: !hasFailure && !capturing && machine.camera_state === '相机已连接',
                }"
              />
              <span class="led-txt tnum">CAM</span>
            </span>
          </div>
        </div>
        <div class="ph-right">
          <span
            class="timer tnum"
            :class="{ live: cycleInProgress || capturing }"
            :title="`实时频率 ${formatFrequency(displayedHz)} Hz`"
          >
            {{ durationText }}
          </span>
        </div>
      </header>

      <!-- 2. 嵌入式深炭黑光学取景窗 -->
      <section class="optical-sec" aria-label="仿真皮带取景窗">
        <BeltViewportCanvas
          :slots="ocrSlots"
          :moving="monitoringRunning && (capturing || cycleInProgress)"
          :show-text="textFinalized"
          :needs-review="needsReview"
          :has-failure="hasFailure"
          :failure-title="failureTitle"
          :cycle-seed="cycleKey"
          @view-abnormal="emit('view-abnormal', machine.id)"
        />
      </section>

      <!-- 3. 左三右四 OCR 码盘 -->
      <section class="ocr-plate" aria-label="识别码盘">
        <div class="sweep-wrap" aria-hidden="true">
          <div
            class="sweep-beam"
            :class="{ run: sweepActive }"
            @animationend="sweepActive = false"
          />
        </div>

        <div class="ocr-col-left">
          <div class="ocr-row">
            <span class="laser-tag primary tnum">&gt;8</span>
            <span v-if="cycleInProgress" class="ocr-pending tnum">
              {{ capturing ? '采集中…' : '识别中…' }}
            </span>
            <button
              v-else-if="textFinalized && ocrSlots.longText"
              type="button"
              class="code-btn code-main tnum"
              :title="ocrSlots.longText"
              @click="copyCode('long', ocrSlots.longText)"
            >
              {{ ocrSlots.longText
              }}<span v-if="copiedKey === 'long'" class="copied-mark">✓</span>
            </button>
            <span v-else class="ocr-empty tnum">—</span>
          </div>

          <div class="ocr-row">
            <span class="laser-tag tnum">03</span>
            <span v-if="cycleInProgress" class="ocr-empty tnum">—</span>
            <button
              v-else-if="textFinalized && ocrSlots.code3"
              type="button"
              class="code-btn code-sub tnum"
              :title="ocrSlots.code3"
              @click="copyCode('c3', ocrSlots.code3)"
            >
              {{ ocrSlots.code3 }}<span v-if="copiedKey === 'c3'" class="copied-mark">✓</span>
            </button>
            <span v-else class="ocr-empty tnum">—</span>
          </div>

          <div class="ocr-row">
            <span class="laser-tag tnum">02</span>
            <span v-if="cycleInProgress" class="ocr-empty tnum">—</span>
            <template v-else-if="textFinalized && ocrSlots.code2">
              <button
                type="button"
                class="code-btn tnum"
                :class="needsReview ? 'code-disputed' : 'code-sub'"
                :title="ocrSlots.code2"
                @click="copyCode('c2', ocrSlots.code2)"
              >
                {{ ocrSlots.code2 }}<span v-if="copiedKey === 'c2'" class="copied-mark">✓</span>
              </button>
              <button
                v-if="needsReview"
                type="button"
                class="review-chip"
                @click="emit('open-review')"
              >
                去复核 →
              </button>
            </template>
            <template v-else>
              <span class="ocr-empty tnum">—</span>
              <button
                v-if="needsReview"
                type="button"
                class="review-chip"
                @click="emit('open-review')"
              >
                去复核 →
              </button>
            </template>
          </div>
        </div>

        <div class="ocr-col-right" @mouseleave="overflowOpen = false">
          <div
            v-for="slotIndex in 4"
            :key="slotIndex"
            class="ocr-row"
            :class="{ 'has-val': textFinalized && Boolean(ocrSlots.serials[slotIndex - 1]) }"
          >
            <span class="s-idx tnum">S{{ slotIndex }}</span>
            <span v-if="cycleInProgress" class="ocr-empty tnum">—</span>
            <template v-else-if="textFinalized && ocrSlots.serials[slotIndex - 1]">
              <button
                type="button"
                class="code-btn code-serial tnum"
                :title="ocrSlots.serials[slotIndex - 1]"
                @click="copyCode(`s${slotIndex}`, ocrSlots.serials[slotIndex - 1])"
              >
                {{ ocrSlots.serials[slotIndex - 1]
                }}<span v-if="copiedKey === `s${slotIndex}`" class="copied-mark">✓</span>
              </button>
              <button
                v-if="slotIndex === 4 && extraSerialCount > 0"
                type="button"
                class="overflow-badge tnum"
                @mouseenter="overflowOpen = true"
                @click="overflowOpen = !overflowOpen"
              >
                +{{ extraSerialCount }}
              </button>
            </template>
            <span v-else class="ocr-empty tnum">—</span>
          </div>

          <div
            v-if="overflowOpen && extraSerialCount > 0"
            class="serial-popover"
            role="dialog"
            aria-label="完整 8 位序列号列表"
          >
            <div class="serial-popover-head tnum">
              <span>8位序列号全集 ({{ ocrSlots.serials.length }})</span>
              <span class="popover-hint">点击复制</span>
            </div>
            <button
              v-for="(serial, idx) in ocrSlots.serials"
              :key="`${serial}-${idx}`"
              type="button"
              class="serial-popover-item tnum"
              @click="copyCode(`pop-${idx}`, serial)"
            >
              <span><span class="popover-idx">S{{ idx + 1 }}</span>{{ serial }}</span>
              <span v-if="copiedKey === `pop-${idx}`" class="copied-mark">✓</span>
            </button>
          </div>
        </div>
      </section>

      <!-- 4. 嵌入式深石板蓝光学频率主仪屏 -->
      <section class="instrument-sec" aria-label="频率与走势">
        <FrequencyInstrumentCanvas
          :current-hz="displayedHz"
          :points="wavePoints"
          :busy="frequencyListening || (monitoringRunning && cycleInProgress)"
          :has-failure="hasFailure"
          :needs-review="needsReview"
          :cycle-key="cycleKey"
        />
      </section>

      <!-- 5. 五段周期导光底栏 -->
      <footer class="pod-foot">
        <div
          class="pipe-housing"
          title="五阶周期：启动 → 采集 → 频率 → 识别 → 入库"
          aria-label="周期五阶段进度"
        >
          <span v-for="(pipeState, idx) in stagePipes" :key="idx" class="pipe" :class="pipeState" />
        </div>

        <div class="foot-st">
          <template v-if="hasFailure">
            <button
              type="button"
              class="foot-error-btn"
              @click="emit('view-abnormal', machine.id)"
            >
              {{ footerLabel }} · 查看异常 →
            </button>
          </template>
          <template v-else-if="errorHint">
            <span class="foot-warn-text" :title="errorHint">{{ errorHint }}</span>
            <button
              type="button"
              class="review-chip"
              @click="emit('view-abnormal', machine.id)"
            >
              查看异常 →
            </button>
          </template>
          <template v-else-if="needsReview">
            <button type="button" class="review-chip" @click="emit('open-review')">
              去复核 →
            </button>
          </template>
          <span
            v-else
            class="foot-label"
            :class="{
              live: cycleInProgress || capturing,
              pass: !cycleInProgress && !capturing && textFinalized,
            }"
          >
            {{ footerLabel }}
          </span>
        </div>
      </footer>
    </article>
  </div>
</template>

<style scoped>
.pod-shell {
  position: relative;
  min-width: 0;
  min-height: 0;
  display: flex;
}

.machine-pod {
  --mx: 50%;
  --my: 0%;
  position: relative;
  z-index: 2;
  flex: 1;
  min-width: 0;
  min-height: 0;
  border-radius: 12px;
  background: #f6f8fb;
  border: 1px solid #cfd9e6;
  box-shadow:
    0 4px 16px rgb(28 46 74 / 7%),
    inset 0 1px 0 rgb(255 255 255 / 85%);
  display: grid;
  grid-template-rows: 42px minmax(104px, 0.92fr) minmax(132px, 1fr) minmax(188px, 1.48fr) 34px;
  overflow: hidden;
  transition:
    border-color 200ms ease,
    box-shadow 200ms ease;
}

.machine-pod:hover {
  box-shadow:
    0 8px 22px rgb(28 46 74 / 9%),
    0 1px 3px rgb(28 46 74 / 5%),
    inset 0 1px 0 rgb(255 255 255 / 95%);
}

.machine-pod::before {
  content: '';
  position: absolute;
  inset: 0;
  border-radius: inherit;
  padding: 1px;
  background: radial-gradient(
    240px circle at var(--mx) var(--my),
    rgb(55 109 202 / 24%),
    rgb(55 109 202 / 4%) 45%,
    transparent 72%
  );
  -webkit-mask:
    linear-gradient(#000 0 0) content-box,
    linear-gradient(#000 0 0);
  -webkit-mask-composite: xor;
  mask-composite: exclude;
  opacity: 0;
  pointer-events: none;
  transition: opacity 200ms ease;
  z-index: 20;
}

.machine-pod:hover::before {
  opacity: 1;
}

.pod-blade {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  height: 3px;
  z-index: 22;
  pointer-events: none;
  background: linear-gradient(90deg, #9eb2cd 0%, #c4d2e4 100%);
}

.pod-blade.passed {
  background: linear-gradient(90deg, #2ea37b 0%, #60c4a2 100%);
}

.pod-shell[data-state='capturing'] .machine-pod {
  border-color: #9cbcf0;
}

.pod-shell[data-state='capturing'] .pod-blade {
  background: linear-gradient(90deg, #93b8f5 0%, #376dca 45%, #5eb4f5 60%, #93b8f5 100%);
  background-size: 200% 100%;
  animation: bladeFlow 1.25s linear infinite;
}

@keyframes bladeFlow {
  0% {
    background-position: 100% 0;
  }
  100% {
    background-position: -100% 0;
  }
}

.pod-shell[data-state='review'] .machine-pod {
  border-color: #e8c78d;
}

.pod-shell[data-state='review'] .pod-blade {
  background: linear-gradient(90deg, #e09c2b 0%, #f0bd63 100%);
}

.pod-shell[data-state='fault'] .machine-pod {
  border-color: #eab3b8;
}

.pod-shell[data-state='fault'] .pod-blade {
  background: linear-gradient(90deg, #d6555e 0%, #ea848b 100%);
}

.tnum {
  font-family: 'JetBrains Mono', 'SFMono-Regular', Consolas, monospace;
  font-variant-numeric: tabular-nums;
}

/* 1. 头部 */
.pod-head {
  position: relative;
  z-index: 4;
  padding: 2px 12px 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  background: #eff3f8;
  border-bottom: 1px solid #dde5f0;
}

.ph-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.unit-tag {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.ph-idx {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 22px;
  height: 20px;
  padding: 0 5px;
  border-radius: 5px;
  background: #e3ecfa;
  color: #2f63be;
  font-size: 11.5px;
  font-weight: 700;
  flex-shrink: 0;
}

.pod-shell[data-state='review'] .ph-idx {
  background: #faedd6;
  color: #a66207;
}

.pod-shell[data-state='fault'] .ph-idx {
  background: #fbe4e6;
  color: #b93841;
}

.ph-name {
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
  color: #1b283b;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.leds {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: 2px;
  padding-left: 8px;
  border-left: 1px solid #d5dfec;
  flex-shrink: 0;
}

.led-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.tally {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #c5d0df;
  transition: all 150ms ease;
}

.tally.green {
  background: #249c74;
  box-shadow: 0 0 0 2.5px rgb(36 156 116 / 16%);
}

.tally.ice {
  background: #376dca;
  box-shadow: 0 0 0 2.5px rgb(55 109 202 / 16%);
}

.tally.red {
  background: #d64e57;
  box-shadow: 0 0 0 2.5px rgb(214 78 87 / 16%);
}

.led-txt {
  font-size: 10px;
  font-weight: 500;
  letter-spacing: 0.04em;
  color: #647791;
}

.ph-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.timer {
  font-size: 11.5px;
  font-weight: 500;
  color: #5c6f88;
  min-width: 34px;
  text-align: right;
}

.timer.live {
  color: #2f63be;
  font-weight: 600;
}

/* 2. 嵌入式深炭黑光学取景窗 */
.optical-sec {
  position: relative;
  min-height: 0;
  padding: 10px 14px 8px;
  background: #f6f8fb;
  border-bottom: 1px solid #dde5f0;
}

/* 3. 雾灰 OCR 码盘 */
.ocr-plate {
  position: relative;
  z-index: 5;
  padding: 8px 14px;
  background: #f6f8fb;
  border-bottom: 1px solid #dde5f0;
  display: grid;
  grid-template-columns: 54fr 46fr;
  overflow: visible;
}

.ocr-plate::after {
  content: '';
  position: absolute;
  left: 54%;
  top: 8px;
  bottom: 8px;
  width: 1px;
  background: #dde5f0;
  pointer-events: none;
}

.sweep-wrap {
  position: absolute;
  inset: 0;
  overflow: hidden;
  pointer-events: none;
  z-index: 4;
}

.sweep-beam {
  position: absolute;
  top: 0;
  bottom: 0;
  width: 42%;
  left: -48%;
  opacity: 0;
  background: linear-gradient(
    90deg,
    transparent,
    rgb(55 109 202 / 14%),
    rgb(255 255 255 / 45%),
    transparent
  );
}

.sweep-beam.run {
  animation: sweepGo 480ms cubic-bezier(0.22, 1, 0.36, 1);
}

@keyframes sweepGo {
  0% {
    left: -48%;
    opacity: 1;
  }
  100% {
    left: 112%;
    opacity: 0;
  }
}

.ocr-col-left {
  padding-right: 10px;
  display: grid;
  grid-template-rows: 1.28fr 1fr 1fr;
  min-width: 0;
}

.ocr-col-right {
  position: relative;
  padding-left: 12px;
  display: grid;
  grid-template-rows: repeat(4, 1fr);
  min-width: 0;
}

.ocr-row {
  position: relative;
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.ocr-row:not(:last-child)::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 1px;
  background: linear-gradient(90deg, rgb(207 217 230 / 65%), rgb(207 217 230 / 28%) 75%, transparent);
  pointer-events: none;
}

.ocr-col-right .ocr-row {
  padding-left: 8px;
}

.ocr-col-right .ocr-row::before {
  content: '';
  position: absolute;
  left: 0;
  top: 7px;
  bottom: 7px;
  width: 2px;
  border-radius: 1px;
  background: #d5dfec;
  transition: all 140ms ease;
}

.ocr-col-right .ocr-row.has-val:hover::before {
  top: 5px;
  bottom: 5px;
  background: #376dca;
}

.laser-tag {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 18px;
  border-radius: 4px;
  flex-shrink: 0;
  font-size: 10.5px;
  font-weight: 600;
  letter-spacing: 0.02em;
  background: #e8eef6;
  color: #5c6f88;
}

.laser-tag.primary {
  background: #e3ecfa;
  color: #2f63be;
}

.s-idx {
  font-size: 10.5px;
  font-weight: 500;
  color: #7b8da6;
  width: 18px;
  flex-shrink: 0;
}

.ocr-pending {
  font-size: 13.5px;
  font-weight: 600;
  color: #2f63be;
}

.ocr-empty {
  font-size: 13px;
  color: #9aa9be;
}

.code-btn {
  background: transparent;
  padding: 1px 5px;
  margin-left: -5px;
  border-radius: 4px;
  border: 1px solid transparent;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;
  transition: all 130ms ease;
}

.code-btn:hover {
  background: #e6effc;
  border-color: #bdd3f5;
  color: #162235;
}

.code-main {
  font-size: clamp(16px, 1.25vw, 22px);
  font-weight: 700;
  letter-spacing: -0.02em;
  color: #18263b;
}

.code-sub {
  font-size: clamp(14px, 1vw, 18px);
  font-weight: 600;
  color: #2d3e56;
}

.code-serial {
  font-size: clamp(12.5px, 0.88vw, 15px);
  font-weight: 500;
  color: #2d3e56;
}

.code-disputed {
  font-size: clamp(14px, 1vw, 18px);
  font-weight: 700;
  color: #a66207;
  border-bottom: 1.5px dashed #d98d22;
  border-radius: 0;
  padding-bottom: 1px;
}

.copied-mark {
  color: #248a68;
  font-size: 11px;
  margin-left: 4px;
}

.review-chip {
  margin-left: auto;
  height: 21px;
  padding: 0 7px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 600;
  color: #9e5d06;
  background: #fdf5e7;
  border: 1px solid #efd3a1;
  box-shadow: 0 1px 2px rgb(166 98 7 / 8%);
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex-shrink: 0;
  cursor: pointer;
  transition: all 130ms ease;
}

.review-chip:hover {
  background: #f9e9cc;
  border-color: #dfae58;
  color: #7e4802;
}

.review-chip:active {
  transform: translateY(1px);
}

.overflow-badge {
  height: 19px;
  padding: 0 6px;
  margin-left: auto;
  border-radius: 4px;
  border: 1px solid #c0d5f5;
  background: #e8f0fc;
  color: #2c5cb2;
  font-size: 10.5px;
  font-weight: 600;
  flex-shrink: 0;
  cursor: pointer;
  transition: all 130ms ease;
}

.overflow-badge:hover {
  background: #d8e7fb;
  border-color: #8fb4ec;
  color: #1d4691;
}

.serial-popover {
  position: absolute;
  right: 0;
  bottom: 34px;
  width: 224px;
  max-height: 200px;
  overflow-y: auto;
  padding: 8px;
  border-radius: 8px;
  background: #ffffff;
  border: 1px solid #cfd9e6;
  border-top: 2px solid #376dca;
  box-shadow: 0 12px 28px rgb(28 46 74 / 16%);
  z-index: 30;
}

.serial-popover-head {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: #5c6f88;
  padding-bottom: 6px;
  margin-bottom: 4px;
  border-bottom: 1px solid #e6ecf4;
}

.popover-hint {
  color: #2f63be;
  font-weight: 500;
}

.serial-popover-item {
  width: 100%;
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 4px 6px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  font-size: 12px;
  color: #1b283b;
  cursor: pointer;
}

.serial-popover-item:hover {
  background: #edf3fc;
}

.popover-idx {
  color: #7b8da6;
  margin-right: 6px;
}

/* 4. 嵌入式深色频率仪舱 */
.instrument-sec {
  position: relative;
  min-height: 0;
  padding: 10px 14px;
  background: #f6f8fb;
}

/* 5. 底轨 */
.pod-foot {
  position: relative;
  z-index: 4;
  padding: 0 12px;
  border-top: 1px solid #dde5f0;
  background: #edf1f7;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.pipe-housing {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.pipe {
  width: 18px;
  height: 4px;
  border-radius: 999px;
  background: #d5dfec;
  position: relative;
  overflow: hidden;
}

.pipe::after {
  content: '';
  position: absolute;
  inset: 0;
  background: transparent;
  transition: all 220ms ease;
}

.pipe.done::after {
  background: #376dca;
}

.pod-shell[data-state='idle'] .pipe.done::after {
  background: #249c74;
}

.pipe.live::after {
  background: #376dca;
  animation: pipePulse 0.85s ease-in-out infinite;
}

.pipe.amber::after {
  background: #e09c2b;
}

.pipe.fault::after {
  background: #d6555e;
}

@keyframes pipePulse {
  0%,
  100% {
    opacity: 0.35;
  }
  50% {
    opacity: 1;
  }
}

.foot-st {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 11.5px;
}

.foot-label {
  color: #5c6f88;
  font-weight: 500;
  white-space: nowrap;
}

.foot-label.live {
  color: #2f63be;
  font-weight: 600;
}

.foot-label.pass {
  color: #248a68;
  font-weight: 600;
}

.foot-warn-text {
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: #a66207;
  font-size: 11px;
}

.foot-error-btn {
  height: 21px;
  padding: 0 7px;
  border-radius: 4px;
  background: #fdf0f1;
  border: 1px solid #f0b8bd;
  color: #b93841;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  transition: all 130ms ease;
}

.foot-error-btn:hover {
  background: #fbe1e3;
  border-color: #e49aa1;
  color: #96252e;
}
</style>
