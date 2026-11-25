<script setup lang="ts">
import type { Component } from 'vue'
import {
  computed,
  nextTick,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  onMounted,
  ref,
} from 'vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import {
  DocumentChecked,
  Check,
  RefreshLeft,
  Lock,
  Camera,
  Connection,
  DataLine,
  Timer,
  Collection,
  TopRight,
} from '@element-plus/icons-vue'
import { api, ApiError, errorText } from '../lib/api'
import type { Configuration, Machine } from '../lib/types'
import { runtime } from '../composables/useRuntime'
import StatePanel from '../components/StatePanel.vue'
interface ConfigField {
  key: string
  label: string
  unit?: string
  nullable?: boolean
  step?: number
  minimum?: number
  maximum?: number
  enabledBy?: string
  type: 'number' | 'text' | 'switch' | 'radio'
  options?: { value: string; label: string }[]
}
interface ConfigGroup {
  name: string
  icon: Component
  tone: string
  fields: ConfigField[]
  subsection?: ConfigField[]
}
const logLevelField: ConfigField = {
  key: 'logging.log_level',
  label: '日志级别',
  type: 'radio',
  options: [
    { value: 'INFO', label: 'INFO（生产）' },
    { value: 'DEBUG', label: 'DEBUG（排查）' },
    { value: 'WARNING', label: 'WARNING' },
    { value: 'ERROR', label: 'ERROR' },
    { value: 'CRITICAL', label: 'CRITICAL' },
  ],
}
const groups: ConfigGroup[] = [
  {
    name: '相机采集',
    icon: Camera,
    tone: 'blue',
    fields: [
      {
        key: 'camera_exposure_time_us',
        label: '连接初始曝光',
        unit: 'μs',
        nullable: true,
        type: 'number',
      },
      { key: 'camera_gain', label: '增益', nullable: true, type: 'number' },
      {
        key: 'capture_qualified_frame_count',
        label: '目标合格帧数',
        unit: '张',
        step: 1,
        minimum: 1,
        type: 'number',
      },
      {
        key: 'capture_timeout_ms',
        label: '采集超时时间',
        unit: 'ms',
        step: 1,
        minimum: 1,
        type: 'number',
      },
    ],
    subsection: [
      {
        key: 'displacement_filter.enabled',
        label: '横向位移去重',
        type: 'switch',
      },
      {
        key: 'displacement_filter.min_shift_px',
        label: '最小横向位移',
        unit: 'px',
        minimum: 0,
        enabledBy: 'displacement_filter.enabled',
        type: 'number',
      },
      {
        key: 'displacement_filter.min_response',
        label: '相位响应门槛',
        minimum: 0,
        maximum: 1,
        enabledBy: 'displacement_filter.enabled',
        type: 'number',
      },
      {
        key: 'displacement_filter.motion_roi_top',
        label: '位移条带上沿',
        unit: 'px',
        step: 1,
        minimum: 0,
        enabledBy: 'displacement_filter.enabled',
        type: 'number',
      },
      {
        key: 'displacement_filter.motion_roi_bottom',
        label: '位移条带下沿',
        unit: 'px',
        step: 1,
        minimum: 1,
        enabledBy: 'displacement_filter.enabled',
        type: 'number',
      },
    ],
  },
  {
    name: 'IO 通信',
    icon: Connection,
    tone: 'green',
    fields: [
      { key: 'modbus_serial_port', label: '串口', type: 'text' },
      { key: 'modbus_baudrate', label: '波特率', type: 'number', unit: 'bps' },
      { key: 'modbus_unit_id', label: '设备地址', type: 'number' },
      {
        key: 'di_debounce_ms',
        label: '信号去抖时间',
        type: 'number',
        unit: 'ms',
        step: 1,
        minimum: 1,
      },
    ],
  },
  {
    name: '频率采集',
    icon: DataLine,
    tone: 'purple',
    fields: [
      { key: 'minimum_frequency_hz', label: '有效频率下限', type: 'number', unit: 'Hz' },
      { key: 'maximum_frequency_hz', label: '有效频率上限', type: 'number', unit: 'Hz' },
    ],
  },
  {
    name: '识别与周期',
    icon: Timer,
    tone: 'orange',
    fields: [
      {
        key: 'evidence_image_format',
        label: '证据图片格式',
        type: 'radio',
        options: [
          { value: 'jpg', label: 'JPG（生产）' },
          { value: 'bmp', label: 'BMP（调试）' },
        ],
      },
      { key: 'diagnostics.enabled', label: '周期调试报告', type: 'switch' },
      { key: 'ocr_result_timeout_ms', label: 'OCR 处理期限', type: 'number', unit: 'ms' },
      { key: 'max_cycle_open_ms', label: '周期期限', type: 'number', unit: 'ms' },
      {
        key: 'ocr.final_text_min_confidence',
        label: '终选最低置信度',
        type: 'number',
        minimum: 0,
        maximum: 1,
      },
      {
        key: 'ocr.worker_count',
        label: 'OCR 进程数',
        type: 'number',
        unit: '个',
        step: 1,
        minimum: 1,
      },
      {
        key: 'diagnostics.max_cycles',
        label: '报告保留轮数',
        type: 'number',
        unit: '轮',
        step: 1,
        minimum: 1,
        enabledBy: 'diagnostics.enabled',
      },
    ],
  },
]
function buildFieldRows(fields: ConfigField[]) {
  return [
    {
      type: 'controls',
      fields: fields.filter((field) => field.type === 'radio' || field.type === 'switch'),
    },
    {
      type: 'parameters',
      fields: fields.filter((field) => field.type !== 'radio' && field.type !== 'switch'),
    },
  ].filter((fieldRow) => fieldRow.fields.length > 0)
}
// 每张参数卡片先排列模式和开关，再排列具体参数。
const parameterCards = groups.map((group) => ({
  group,
  fieldRows: buildFieldRows(group.fields),
  subsectionRows: group.subsection ? buildFieldRows(group.subsection) : [],
}))

// 普通参数排在相机采集卡片之前。
const configurationCards = [...parameterCards.slice(1), parameterCards[0]!]
const editable = new Set([
  'mvs_development_directory',
  logLevelField.key,
  ...groups.flatMap((group) => [
    ...group.fields.map((field) => field.key),
    ...(group.subsection ?? []).map((field) => field.key),
  ]),
  'io_machine_channels',
  // 隐藏的相机字段继续随草稿原样保留。
  'camera_line_selector',
  'camera_line_mode',
  'camera_line_source',
  'camera_strobe_enabled',
])
const settings = ref<Configuration>({})
const draft = ref<Configuration>({})
const revision = ref('')
const baseline = ref('')
const machines = ref<Machine[]>([])
const invalidFields = ref<{ field: string; raw_value: string; message: string }[]>([])
const loading = ref(false)
const pendingOperation = ref<'save' | null>(null)
const saving = computed(() => pendingOperation.value !== null)
const error = ref('')
const fieldError = ref('')
const message = ref('')
const openingDebugReport = ref(false)
const debugReportError = ref('')
const restartRequired = ref(false)
const conflict = ref(false)
const reloadDialog = ref(false)
const initialized = ref(false)
let loadGeneration = 0
let loadController: AbortController | null = null
const dirty = computed(() => JSON.stringify(draft.value) !== baseline.value)
const locked = computed(() => Boolean(runtime.value?.running))
const readonlyFields = computed(() =>
  Object.entries(settings.value).filter(([key]) => !editable.has(key)),
)
const channels = computed(
  () => (draft.value.io_machine_channels as Record<string, number | string | null>) || {},
)
const channelIds = computed(() => [
  ...new Set([
    ...Object.keys(channels.value),
    ...machines.value.map((machine) => String(machine.id)),
  ]),
])
/** 判断参数输入是否处于禁用状态，非有限待修字段保持可编辑。 */
function isFieldDisabled(field: ConfigField): boolean {
  if (saving.value) return true
  if (field.key === 'evidence_image_format' && locked.value) return true
  if (
    field.enabledBy &&
    draft.value[field.enabledBy] === false &&
    !invalidFields.value.some((item) => item.field === field.key)
  ) {
    return true
  }
  return false
}
/** 读取配置及机器列表，初始化可编辑草稿。Args: 无。Returns: 无。 */
async function load() {
  // 取消旧读取，并准备本次加载状态。
  loadController?.abort()
  loadController = new AbortController()
  const current = ++loadGeneration
  const signal = loadController.signal
  loading.value = true
  error.value = ''
  fieldError.value = ''
  message.value = ''
  debugReportError.value = ''
  try {
    // 同时读取配置和机器列表，过期请求不更新页面。
    const [configuration, list] = await Promise.all([
      api<{
        settings: Configuration
        revision: string
        restart_required: boolean
        invalid_fields?: { field: string; raw_value: string; message: string }[]
      }>('/configuration', { signal }),
      api<{ machines: Machine[] }>('/machines', { signal }),
    ])
    if (current !== loadGeneration) return

    // 保存服务端配置、版本以及待修正字段。
    invalidFields.value = configuration.invalid_fields || []
    settings.value = configuration.settings
    revision.value = configuration.revision
    machines.value = list.machines

    // 从读取结果同步独立的重启状态。
    restartRequired.value = configuration.restart_required

    // 复制可编辑字段作为草稿，并记录初始内容供修改检测使用。
    draft.value = structuredClone(
      Object.fromEntries(
        Object.entries(configuration.settings).filter(([key]) => editable.has(key)),
      ),
    )
    baseline.value = JSON.stringify(draft.value)
    conflict.value = false
    initialized.value = true
  } catch (failure) {
    if (current === loadGeneration) error.value = errorText(failure)
  } finally {
    if (current === loadGeneration) loading.value = false
  }
}
/**
 * 保存输入原值，防止非有限数值被 JSON 转为空值。
 * Args: field: 当前字段；value: 输入文字。
 * Returns: 无；只更新对应草稿字段。
 */
function updateField(field: ConfigField, value: string) {
  // 记录当前字段的输入焦点。
  const inputWasFocused = document.activeElement?.id === field.key

  // 按字段类型更新草稿，并保留异常原文。
  const numeric = Number(value)
  draft.value[field.key] =
    field.nullable && value === ''
      ? null
      : field.type === 'number'
        ? value === ''
          ? null
          : Number.isFinite(numeric)
            ? numeric
            : value
        : value

  // 清除已修正字段的错误标记。
  invalidFields.value = invalidFields.value.filter(
    (item) => item.field !== field.key || (field.type !== 'radio' && !Number.isFinite(numeric)),
  )

  // 清除上次操作反馈。
  message.value = ''

  // 输入类型更新后恢复原字段焦点。
  if (inputWasFocused) void nextTick(() => document.getElementById(field.key)?.focus())
}
/**
 * 更新 DI 草稿并保留清空或异常输入给后端校验。
 * Args: id: 机器编号；value: 输入文字。
 * Returns: 无；草稿通道更新，未保存文件。
 */
function updateChannel(id: string, value: string) {
  // 记录当前通道的输入焦点。
  const inputId = `machine-channel-${id}`
  const inputWasFocused = document.activeElement?.id === inputId

  // 更新通道草稿并保留空值和异常原文。
  const updated = { ...channels.value }
  const numeric = Number(value)
  updated[id] = value === '' ? null : Number.isFinite(numeric) ? numeric : value
  draft.value.io_machine_channels = updated

  // 清除已修正通道的错误标记。
  invalidFields.value = invalidFields.value.filter(
    (item) => item.field !== `io_machine_channels.${id}` || !Number.isFinite(numeric),
  )

  // 清除上次操作反馈。
  message.value = ''

  // 输入类型更新后恢复原通道焦点。
  if (inputWasFocused) void nextTick(() => document.getElementById(inputId)?.focus())
}
/**
 * 向后端保存可编辑配置并执行完整校验。
 * Args: 无。
 * Returns: Promise<void>；显示成功、字段错误或版本冲突。
 */
async function submit() {
  // 禁止重复操作，并清除上次字段错误和提示。
  if (saving.value) return
  pendingOperation.value = 'save'
  error.value = ''
  fieldError.value = ''
  message.value = ''
  debugReportError.value = ''
  try {
    // 保存时提交草稿和读取到的版本，由后端完成完整校验。
    const result = await api<{
      settings: Configuration
      revision?: string
      restart_required: boolean
    }>('/configuration', {
      method: 'PUT',
      body: JSON.stringify({
        settings: draft.value,
        revision: revision.value,
      }),
    })
    // 用已保存配置重新建立草稿和修改比较内容。
    settings.value = result.settings
    revision.value = result.revision || revision.value
    draft.value = structuredClone(
      Object.fromEntries(Object.entries(result.settings).filter(([key]) => editable.has(key))),
    )
    baseline.value = JSON.stringify(draft.value)
    // 同步重启状态，普通保存反馈单独展示。
    restartRequired.value = result.restart_required
    message.value = result.restart_required ? '' : '配置已保存，下次启动监测时生效。'
  } catch (failure) {
    // 显示字段错误或版本冲突，保留当前草稿。
    error.value = errorText(failure)
    fieldError.value = failure instanceof ApiError ? failure.field || '' : ''
    conflict.value = failure instanceof ApiError && failure.status === 409
  } finally {
    pendingOperation.value = null
  }
}
/**
 * 通过桌面端或本机接口打开周期调试报告总入口。
 * Args: 无。
 * Returns: Promise<void>；失败时在调试开关处显示具体提示。
 */
async function openDebugReport() {
  if (openingDebugReport.value) return
  openingDebugReport.value = true
  debugReportError.value = ''
  try {
    if (isTauri()) {
      await invoke('open_cycle_debug_report')
    } else {
      const result = await api<{ report_path: string }>('/configuration/debug-report-path')
      message.value = `周期调试报告：${result.report_path}`
    }
  } catch (failure) {
    debugReportError.value = errorText(failure)
  } finally {
    openingDebugReport.value = false
  }
}
/**
 * 检查草稿后请求重新读取配置。
 * Args: 无。
 * Returns: 无；存在修改时先显示确认对话框。
 */
function requestReload() {
  if (dirty.value) reloadDialog.value = true
  else void load()
}
/**
 * 中止过期配置读取并关闭重新读取确认。
 * Args: 无。
 * Returns: 无；已编辑草稿保持不变。
 */
function cancelLoad() {
  loadGeneration++
  loadController?.abort()
  loading.value = false
  reloadDialog.value = false
}
onDeactivated(cancelLoad)
onBeforeUnmount(cancelLoad)
let activated = false
onMounted(load)
onActivated(() => {
  if (activated && (!initialized.value || !dirty.value) && !saving.value) void load()
  activated = true
})
</script>
<template>
  <div class="page-stack configuration-page">
    <ElAlert
      v-if="restartRequired"
      class="configuration-restart-reminder"
      type="warning"
      :closable="false"
      show-icon
      title="SDK 路径已保存，请完全退出并重新打开软件后再启动监测。"
      role="status"
    />
    <ElAlert
      v-if="locked"
      type="warning"
      :closable="false"
      show-icon
      title="监测运行期间不能保存配置。请先停止监测，已有草稿会保留。"
    />
    <StatePanel v-if="loading || !initialized" :loading="loading" :error="error" @retry="load" />
    <template v-if="initialized && !loading">
      <ElAlert v-if="invalidFields.length" type="warning" :closable="false" show-icon>
        配置包含需要修正的非有限数值：<span v-for="item in invalidFields" :key="item.field"
          >{{ item.field }} = {{ item.raw_value }}（{{ item.message }}）。</span
        >
      </ElAlert>
      <ElForm
        class="configuration-panel"
        label-position="left"
        label-width="112px"
        :disabled="saving"
        :aria-busy="saving"
        @submit.prevent="submit()"
      >
        <div class="configuration-sections">
          <section
            v-for="card in configurationCards"
            :key="card.group.name"
            class="panel configuration-section"
            :aria-label="card.group.name"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :class="`config-icon-${card.group.tone}`" :size="19"
                ><component :is="card.group.icon"
              /></ElIcon>
              <h2>{{ card.group.name }}</h2>
            </div>
            <!-- 按卡片布局展示参数字段。 -->
            <div
              v-for="fieldRow in card.fieldRows"
              :key="fieldRow.type"
              :class="
                fieldRow.type === 'controls' ? 'configuration-controls' : 'configuration-fields'
              "
            >
              <!-- 显示当前行的配置字段。 -->
              <template v-for="field in fieldRow.fields" :key="field.key">
                <ElFormItem
                  :label="field.label"
                  :for="field.key"
                  :error="
                    fieldError === field.key
                      ? error
                      : invalidFields.find((item) => item.field === field.key)?.message
                  "
                >
                  <!-- 显示字段对应的单选控件。 -->
                  <ElRadioGroup
                    v-if="field.type === 'radio'"
                    :id="field.key"
                    :model-value="draft[field.key] ?? field.options?.[0]?.value"
                    :disabled="field.key === 'evidence_image_format' && locked"
                    :aria-label="field.label"
                    :aria-invalid="
                      fieldError === field.key ||
                      invalidFields.some((item) => item.field === field.key)
                    "
                    @update:model-value="updateField(field, String($event))"
                  >
                    <ElRadio
                      v-for="option in field.options"
                      :key="option.value"
                      :value="option.value"
                    >
                      {{ option.label }}
                    </ElRadio>
                  </ElRadioGroup>
                  <div v-else-if="field.type === 'switch'" class="switch-control-row">
                    <ElSwitch
                      :id="field.key"
                      :model-value="draft[field.key] === true"
                      :aria-label="field.label"
                      :aria-invalid="fieldError === field.key"
                      @update:model-value="
                        (value: string | number | boolean) => {
                          draft[field.key] = value
                          message = ''
                        }
                      "
                    />
                    <ElButton
                      v-if="field.key === 'diagnostics.enabled'"
                      class="debug-report-link"
                      link
                      type="primary"
                      size="small"
                      :loading="openingDebugReport"
                      @click="openDebugReport"
                    >
                      打开报告<ElIcon class="debug-report-icon"><TopRight /></ElIcon>
                    </ElButton>
                    <span
                      v-if="field.key === 'diagnostics.enabled' && debugReportError"
                      class="debug-report-error"
                      role="alert"
                    >
                      {{ debugReportError }}
                    </span>
                  </div>
                  <!-- 显示数值或文本输入。 -->
                  <ElInput
                    v-else
                    :key="
                      invalidFields.some((item) => item.field === field.key) ? 'text' : field.type
                    "
                    :id="field.key"
                    :model-value="String(draft[field.key] ?? '')"
                    :type="
                      invalidFields.some((item) => item.field === field.key) ? 'text' : field.type
                    "
                    :step="field.step ?? (field.type === 'number' ? 'any' : undefined)"
                    :required="field.key === 'capture_qualified_frame_count'"
                    :min="field.minimum"
                    :max="field.maximum"
                    :disabled="isFieldDisabled(field)"
                    :placeholder="field.nullable ? '沿用设备设置' : ''"
                    :aria-invalid="
                      fieldError === field.key ||
                      invalidFields.some((item) => item.field === field.key)
                    "
                    @update:model-value="updateField(field, $event)"
                  >
                    <template v-if="field.unit" #suffix>{{ field.unit }}</template>
                  </ElInput>
                </ElFormItem>
              </template>
            </div>
            <!-- 展示卡片内由开关引导的二级参数区块。 -->
            <div v-if="card.subsectionRows.length" class="configuration-subsection">
              <div
                v-for="fieldRow in card.subsectionRows"
                :key="fieldRow.type"
                :class="
                  fieldRow.type === 'controls' ? 'configuration-controls' : 'configuration-fields'
                "
              >
                <template v-for="field in fieldRow.fields" :key="field.key">
                  <ElFormItem
                    :label="field.label"
                    :for="field.key"
                    :error="
                      fieldError === field.key
                        ? error
                        : invalidFields.find((item) => item.field === field.key)?.message
                    "
                  >
                    <div v-if="field.type === 'switch'" class="switch-control-row">
                      <ElSwitch
                        :id="field.key"
                        :model-value="draft[field.key] === true"
                        :aria-label="field.label"
                        :aria-invalid="fieldError === field.key"
                        @update:model-value="
                          (value: string | number | boolean) => {
                            draft[field.key] = value
                            message = ''
                          }
                        "
                      />
                    </div>
                    <ElInput
                      v-else
                      :key="
                        invalidFields.some((item) => item.field === field.key) ? 'text' : field.type
                      "
                      :id="field.key"
                      :model-value="String(draft[field.key] ?? '')"
                      :type="
                        invalidFields.some((item) => item.field === field.key) ? 'text' : field.type
                      "
                      :step="field.step ?? (field.type === 'number' ? 'any' : undefined)"
                      :min="field.minimum"
                      :max="field.maximum"
                      :disabled="isFieldDisabled(field)"
                      :aria-invalid="
                        fieldError === field.key ||
                        invalidFields.some((item) => item.field === field.key)
                      "
                      @update:model-value="updateField(field, $event)"
                    >
                      <template v-if="field.unit" #suffix>{{ field.unit }}</template>
                    </ElInput>
                  </ElFormItem>
                </template>
              </div>
            </div>
          </section>
          <section
            class="panel configuration-section configuration-channels"
            aria-labelledby="configuration-channels-title"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon config-icon-blue" :size="19"><Collection /></ElIcon>
              <h2 id="configuration-channels-title">机器与 DI 通道</h2>
            </div>
            <ElEmpty
              v-if="!channelIds.length"
              :image-size="48"
              description="添加机器后，可在此配置 DI 通道。"
            />
            <div v-else class="channel-list">
              <ElFormItem
                v-for="machineId in channelIds"
                :key="machineId"
                :label="
                  machines.find((machine) => String(machine.id) === machineId)?.machine_name ||
                  `绑定 · 机器 ${machineId}`
                "
                :error="
                  fieldError === `io_machine_channels.${machineId}`
                    ? error
                    : invalidFields.find(
                        (item) => item.field === `io_machine_channels.${machineId}`,
                      )?.message
                "
              >
                <ElInput
                  :key="
                    invalidFields.some((item) => item.field === `io_machine_channels.${machineId}`)
                      ? 'text'
                      : 'number'
                  "
                  :id="`machine-channel-${machineId}`"
                  :type="
                    invalidFields.some((item) => item.field === `io_machine_channels.${machineId}`)
                      ? 'text'
                      : 'number'
                  "
                  step="1"
                  :model-value="String(channels[machineId] ?? '')"
                  :aria-label="`机器 ${machineId} DI 通道`"
                  :aria-invalid="
                    fieldError === `io_machine_channels.${machineId}` ||
                    invalidFields.some((item) => item.field === `io_machine_channels.${machineId}`)
                  "
                  placeholder="未绑定"
                  @update:model-value="updateChannel(machineId, $event)"
                  ><template #suffix>DI</template></ElInput
                >
              </ElFormItem>
            </div>
          </section>
          <!-- 相机 SDK 路径在设备环境卡片中单独展示。 -->
          <section
            class="panel configuration-section configuration-environment"
            aria-label="设备环境"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon config-icon-green" :size="19"><Connection /></ElIcon>
              <h2>设备环境</h2>
            </div>
            <ElFormItem
              :label="logLevelField.label"
              :for="logLevelField.key"
              :error="fieldError === logLevelField.key ? error : ''"
            >
              <ElRadioGroup
                :id="logLevelField.key"
                class="environment-radio-group"
                :model-value="String(draft[logLevelField.key] ?? 'INFO')"
                :aria-label="logLevelField.label"
                :aria-invalid="fieldError === logLevelField.key"
                @update:model-value="updateField(logLevelField, String($event))"
              >
                <ElRadio
                  v-for="option in logLevelField.options"
                  :key="option.value"
                  :value="option.value"
                >
                  {{ option.label }}
                </ElRadio>
              </ElRadioGroup>
            </ElFormItem>
            <ElFormItem
              label="相机 SDK 路径"
              for="mvs_development_directory"
              :error="fieldError === 'mvs_development_directory' ? error : ''"
            >
              <ElInput
                id="mvs_development_directory"
                type="textarea"
                :autosize="{ minRows: 1 }"
                :model-value="String(draft.mvs_development_directory ?? '')"
                :aria-invalid="fieldError === 'mvs_development_directory'"
                @update:model-value="
                  updateField(
                    { key: 'mvs_development_directory', label: '相机 SDK 路径', type: 'text' },
                    $event,
                  )
                "
              />
            </ElFormItem>
            <p class="muted">修改 SDK 路径后，请完全退出并重新打开软件再启动监测。</p>
          </section>
          <ElCollapse class="panel readonly-section">
            <ElCollapseItem name="readonly">
              <template #title
                ><ElIcon><Lock /></ElIcon><span>只读运行参数</span></template
              >
              <ElDescriptions :column="1" border size="small" class="readonly-list">
                <ElDescriptionsItem v-for="[key, value] in readonlyFields" :key="key" :label="key">
                  {{
                    value === null
                      ? '未设置'
                      : typeof value === 'object'
                        ? JSON.stringify(value)
                        : String(value)
                  }}
                </ElDescriptionsItem>
              </ElDescriptions>
            </ElCollapseItem>
          </ElCollapse>
        </div>
        <!-- 保存栏随页面滚动吸附在底部。 -->
        <div class="configuration-footer panel" :class="{ 'has-unsaved-changes': dirty }">
          <div class="configuration-messages">
            <ElTag :type="dirty ? 'warning' : 'success'" disable-transitions>
              <ElIcon v-if="!dirty"><Check /></ElIcon>{{ dirty ? '有未保存的修改' : '已保存' }}
            </ElTag>
            <ElAlert v-if="error" type="error" :closable="false" :title="error" />
            <p v-if="conflict" class="muted">
              草稿仍保留。请重新读取最新配置，再检查并应用需要的修改。
            </p>
            <ElAlert
              v-if="message"
              type="success"
              :closable="false"
              :title="message"
              role="status"
            />
          </div>
          <div class="inline-actions">
            <ElButton :icon="RefreshLeft" :disabled="saving" @click="requestReload"
              >重新读取</ElButton
            >
            <ElButton
              type="primary"
              native-type="submit"
              :icon="DocumentChecked"
              :loading="pendingOperation === 'save'"
              :aria-busy="pendingOperation === 'save'"
              :disabled="saving || locked || conflict || !dirty"
              >{{ pendingOperation === 'save' ? '正在保存' : '保存配置' }}</ElButton
            >
          </div>
        </div>
      </ElForm>
    </template>
    <ElDialog
      v-model="reloadDialog"
      title="重新读取并放弃草稿？"
      width="520"
      append-to-body
      destroy-on-close
      align-center
    >
      <p class="dialog-description">当前未保存的修改将被最新已保存配置替换。</p>
      <template #footer
        ><ElButton @click="reloadDialog = false">保留草稿</ElButton>
        <ElButton
          type="danger"
          @click="
            () => {
              reloadDialog = false
              load()
            }
          "
          >放弃草稿并读取</ElButton
        ></template
      >
    </ElDialog>
  </div>
</template>

<style scoped>
/* 参数卡片统一通栏排列。 */
.configuration-page {
  container-type: inline-size;
}
.configuration-sections {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
}
.configuration-section {
  padding: 18px;
  min-width: 0;
}
.configuration-heading {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 18px;
}
.configuration-heading h2 {
  font-size: 14px;
  font-weight: 600;
}
.config-icon {
  width: 32px;
  height: 32px;
  border-radius: 9px;
  flex: none;
}
.config-icon-blue {
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}
.config-icon-green {
  color: var(--el-color-success);
  background: var(--el-color-success-light-9);
}
.config-icon-purple {
  color: #7854bb;
  background: #f2edfc;
}
.config-icon-orange {
  color: var(--el-color-warning);
  background: var(--el-color-warning-light-9);
}
.configuration-section :deep(.el-form-item) {
  margin-bottom: 16px;
}
.configuration-section :deep(.el-form-item:last-child) {
  margin-bottom: 0;
}
.configuration-section :deep(.el-form-item__label) {
  justify-content: flex-end;
  height: auto;
  line-height: 20px;
  padding-top: 10px;
  overflow-wrap: anywhere;
}
/* 首行单选项和开关与左侧标签使用相同的行高。 */
.configuration-controls :deep(.el-radio),
.configuration-controls :deep(.el-switch) {
  height: var(--el-component-size);
}
.switch-control-row {
  display: inline-flex;
  align-items: center;
  gap: 12px;
  min-height: var(--el-component-size);
}
.debug-report-link {
  padding: 0 2px;
  font-weight: 500;
}
.debug-report-icon {
  margin-left: 2px;
}
.debug-report-error {
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.4;
}
/* 首行单选项统一使用紧凑间距，空间不足时自动换行。 */
.configuration-controls :deep(.el-radio-group) {
  gap: 0 8px;
}
.configuration-controls :deep(.el-radio) {
  margin-right: 0;
}
/* 首行控制项与下方参数使用相同列宽和间距。 */
.configuration-controls,
.configuration-fields {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
}
.configuration-controls {
  align-items: start;
  margin-bottom: 16px;
}
.configuration-controls :deep(.el-form-item),
.configuration-fields :deep(.el-form-item) {
  margin-bottom: 0;
}
.configuration-subsection {
  margin-top: 16px;
  padding-top: 16px;
  border-top: 1px solid var(--el-border-color-lighter);
}
.environment-radio-group {
  gap: 0 12px;
}
.environment-radio-group :deep(.el-radio) {
  height: var(--el-component-size);
  margin-right: 0;
}
.configuration-environment :deep(textarea) {
  overflow-wrap: anywhere;
  resize: none;
}
/* 机器通道统一使用网格行间距。 */
.channel-list {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px 32px;
}
.channel-list :deep(.el-form-item) {
  margin-bottom: 0;
}
.readonly-section {
  padding: 0 18px;
}
.readonly-section :deep(.el-collapse-item__header) {
  gap: 10px;
}
/* 保存栏保留原有布局空间，并吸附在视口底部。 */
.configuration-footer {
  position: sticky;
  bottom: 16px;
  z-index: 10;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 16px 24px;
  margin-top: 16px;
  padding: 16px 18px;
  box-shadow: 0 -4px 20px rgb(36 55 71 / 10%);
}
/* 未保存的修改同时显示橙色边框和状态提示。 */
.configuration-footer.has-unsaved-changes {
  border-color: var(--el-color-warning-light-5);
}
.configuration-messages {
  display: flex;
  flex: 1 1 240px;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
}
.configuration-footer .inline-actions {
  flex-wrap: wrap;
}
/* 窄窗口中状态单独占行，保存按钮靠右排列。 */
@container (max-width: 520px) {
  .configuration-messages {
    flex-basis: 100%;
  }
  .configuration-footer .inline-actions {
    width: 100%;
    justify-content: flex-end;
  }
}
@container (min-width: 736px) {
  .configuration-controls,
  .configuration-fields,
  .channel-list {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@container (min-width: 960px) {
  .configuration-controls,
  .configuration-fields,
  .channel-list {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
/* 原三列宽度的窗口统一显示四列控制项和参数。 */
@container (min-width: 1112px) {
  .configuration-controls,
  .configuration-fields,
  .channel-list {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}
</style>
