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
  Coin,
  Download,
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
  type: 'number' | 'text' | 'switch' | 'radio'
  options?: { value: string; label: string }[]
}
const groups: {
  name: string
  icon: Component
  tone: string
  fields: ConfigField[]
}[] = [
  {
    name: '相机采集',
    icon: Camera,
    tone: 'blue',
    fields: [
      {
        key: 'capture_stop_mode',
        label: '采集停止模式',
        type: 'radio',
        options: [
          { value: 'duration', label: '按时间采集' },
          { value: 'frames', label: '按帧数采集' },
        ],
      },
      { key: 'camera_frame_rate_enabled', label: '限制相机帧率', type: 'switch' },
      {
        key: 'camera_exposure_time_us',
        label: '曝光时间',
        unit: 'μs',
        nullable: true,
        type: 'number',
      },
      { key: 'camera_gain', label: '增益', nullable: true, type: 'number' },
      {
        key: 'camera_frame_rate_fps',
        label: '帧率',
        unit: 'FPS',
        type: 'number',
      },
      {
        key: 'capture_start_delay_ms',
        label: '启动拍照延迟',
        unit: 'ms',
        step: 1,
        minimum: 0,
        maximum: 10000,
        type: 'number',
      },
      {
        key: 'capture_target_frame_count',
        label: '目标帧数',
        unit: '张',
        step: 1,
        minimum: 1,
        type: 'number',
      },
      {
        key: 'capture_window_ms',
        label: '采集时长',
        unit: 'ms',
        step: 1,
        minimum: 1,
        maximum: 5000,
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
  },
  {
    name: 'IO 通信',
    icon: Connection,
    tone: 'green',
    fields: [
      { key: 'modbus_serial_port', label: '串口', type: 'text' },
      { key: 'modbus_baudrate', label: '波特率', type: 'number', unit: 'bps' },
      { key: 'modbus_unit_id', label: '设备地址', type: 'number' },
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
      { key: 'ocr_result_timeout_ms', label: 'OCR 处理期限', type: 'number', unit: 'ms' },
      { key: 'max_cycle_open_ms', label: '周期期限', type: 'number', unit: 'ms' },
      { key: 'diagnostics.enabled', label: 'OCR 诊断模式', type: 'switch' },
      {
        key: 'evidence_image_format',
        label: '证据图片格式',
        type: 'radio',
        options: [
          { value: 'jpg', label: 'JPG（生产推荐）' },
          { value: 'bmp', label: 'BMP（现场调试）' },
        ],
      },
    ],
  },
]
// 数据管理卡片只展示固定示例，不加入可编辑配置。
const previewGroups = [
  {
    name: '数据分表',
    icon: Coin,
    tone: 'purple',
    fields: [
      { id: 'preview-partition-period', label: '分表周期', value: '每 1 个月' },
      { id: 'preview-partition-start', label: '生效日期', value: '2026-10-01' },
      { id: 'preview-partition-next', label: '下次切换', value: '2026-11-01' },
    ],
  },
  {
    name: '数据备份',
    icon: Download,
    tone: 'green',
    fields: [
      { id: 'preview-backup-directory', label: '备份目录', value: 'D:\\BeltVision\\backups' },
      { id: 'preview-backup-auto', label: '自动备份', value: '已开启' },
      { id: 'preview-backup-time', label: '最近备份时间', value: '2026-10-01 00:05' },
      { id: 'preview-backup-result', label: '最近备份结果', value: '成功' },
    ],
    action: '立即备份',
  },
]
// 普通参数和数据预览排在通栏相机卡片之前。
const cameraGroup = groups[0]!
const configurationCards = [
  ...groups.slice(1).map((group) => ({
    type: 'parameters' as const,
    group,
    fieldRows: [group.fields],
  })),
  ...previewGroups.map((group) => ({ type: 'preview' as const, group })),
  {
    type: 'parameters' as const,
    group: cameraGroup,
    // 相机首行只显示停止模式和帧率开关。
    fieldRows: [cameraGroup.fields.slice(0, 2), cameraGroup.fields.slice(2)],
  },
]
// ROI 坐标共用数字输入与异常值处理。
const regionFields: ConfigField[] = [
  { key: 'roi.x', label: '起始 X 坐标', type: 'number' },
  { key: 'roi.y', label: '起始 Y 坐标', type: 'number' },
  { key: 'roi.w', label: '区域宽度', type: 'number' },
  { key: 'roi.h', label: '区域高度', type: 'number' },
]
const editable = new Set([
  ...regionFields.map((field) => field.key),
  'roi.enabled',
  'mvs_development_directory',
  ...groups.flatMap((group) => group.fields.map((field) => field.key)),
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
            class="panel configuration-section parameter-card configuration-region"
            aria-label="图像识别区域"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon config-icon-purple" :size="19"><Camera /></ElIcon>
              <h2>图像识别区域</h2>
            </div>
            <div class="configuration-card-content">
              <ElFormItem
                label="启用识别区域"
                for="roi.enabled"
                :error="fieldError === 'roi.enabled' ? error : ''"
              >
                <ElSwitch
                  id="roi.enabled"
                  :model-value="draft['roi.enabled'] === true"
                  aria-label="启用识别区域"
                  @update:model-value="
                    (value: string | number | boolean) => {
                      draft['roi.enabled'] = value
                      message = ''
                    }
                  "
                />
              </ElFormItem>
              <ElFormItem
                v-for="field in regionFields"
                :key="field.key"
                :label="field.label"
                :for="field.key"
                :error="
                  fieldError === field.key
                    ? error
                    : invalidFields.find((item) => item.field === field.key)?.message
                "
              >
                <ElInput
                  :id="field.key"
                  :model-value="String(draft[field.key] ?? '')"
                  :type="invalidFields.some((item) => item.field === field.key) ? 'text' : 'number'"
                  step="1"
                  :disabled="draft['roi.enabled'] !== true"
                  :aria-invalid="
                    fieldError === field.key ||
                    invalidFields.some((item) => item.field === field.key)
                  "
                  @update:model-value="updateField(field, $event)"
                >
                  <template #suffix>px</template>
                </ElInput>
              </ElFormItem>
            </div>
          </section>
          <section
            v-for="card in configurationCards"
            :key="card.group.name"
            class="panel configuration-section"
            :class="[
              card.group.name === '相机采集' ? 'configuration-camera' : 'parameter-card',
              { 'configuration-preview': card.type === 'preview' },
            ]"
            :aria-label="card.group.name"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :class="`config-icon-${card.group.tone}`" :size="19"
                ><component :is="card.group.icon"
              /></ElIcon>
              <h2>{{ card.group.name }}</h2>
            </div>
            <!-- 按卡片布局展示参数字段。 -->
            <template v-if="card.type === 'parameters'">
              <div
                v-for="(fieldRow, fieldRowIndex) in card.fieldRows"
                :key="fieldRowIndex"
                :class="
                  card.group.name === '相机采集'
                    ? fieldRowIndex === 0
                      ? 'camera-controls'
                      : 'camera-fields'
                    : 'configuration-card-content'
                "
              >
                <!-- 按停止方式显示采集参数，隐藏字段继续保留在草稿中。 -->
                <template v-for="field in fieldRow" :key="field.key">
                  <ElFormItem
                    v-if="
                      (field.key !== 'capture_target_frame_count' ||
                        draft.capture_stop_mode === 'frames') &&
                      (field.key !== 'capture_window_ms' || draft.capture_stop_mode === 'duration')
                    "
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
                    <ElSwitch
                      v-else-if="field.type === 'switch'"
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
                    <!-- 关闭帧率限制时划掉保留的数值，并显示最大帧率。 -->
                    <ElInput
                      v-else
                      :key="
                        invalidFields.some((item) => item.field === field.key) ? 'text' : field.type
                      "
                      :id="field.key"
                      :class="{
                        'frame-rate-unlimited':
                          field.key === 'camera_frame_rate_fps' &&
                          draft.camera_frame_rate_enabled !== true,
                      }"
                      :model-value="String(draft[field.key] ?? '')"
                      :type="
                        invalidFields.some((item) => item.field === field.key) ? 'text' : field.type
                      "
                      :step="field.step ?? (field.type === 'number' ? 'any' : undefined)"
                      :min="field.minimum"
                      :max="field.maximum"
                      :disabled="
                        saving ||
                        (field.key === 'camera_frame_rate_fps' &&
                          draft.camera_frame_rate_enabled !== true)
                      "
                      :placeholder="field.nullable ? '沿用设备设置' : ''"
                      :aria-invalid="
                        fieldError === field.key ||
                        invalidFields.some((item) => item.field === field.key)
                      "
                      @update:model-value="updateField(field, $event)"
                    >
                      <template
                        v-if="
                          field.key === 'camera_frame_rate_fps' &&
                          draft.camera_frame_rate_enabled !== true
                        "
                        #prefix
                      >
                        <span class="frame-rate-unlimited-display">
                          <span class="frame-rate-unlimited-value" aria-hidden="true">{{
                            draft[field.key]
                          }}</span>
                          <span class="frame-rate-unlimited-label">最大帧率</span>
                        </span>
                      </template>
                      <template v-if="field.unit" #suffix>{{ field.unit }}</template>
                    </ElInput>
                  </ElFormItem>
                </template>
              </div>
            </template>
            <div v-else class="configuration-card-content">
              <ElFormItem
                v-for="field in card.group.fields"
                :key="field.id"
                :label="field.label"
                :for="field.id"
              >
                <ElInput :id="field.id" :model-value="field.value" readonly />
              </ElFormItem>
              <ElFormItem v-if="card.group.action" class="preview-actions"
                ><ElButton>{{ card.group.action }}</ElButton></ElFormItem
              >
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
                  `保留绑定 · 机器 ${machineId}`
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
/* 参数卡片按页面宽度排列。 */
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
/* 参数卡片固定高度，标题保留在内容滚动区之外。 */
.parameter-card {
  display: flex;
  flex-direction: column;
  height: 380px;
  overflow: hidden;
}
.parameter-card .configuration-heading {
  flex: none;
}
.configuration-card-content {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  scrollbar-gutter: stable;
  scrollbar-width: thin;
  scrollbar-color: #d5dae1 transparent;
}
/* 相机、设备环境、DI 通道和只读参数占满一行。 */
.configuration-camera,
.configuration-environment,
.configuration-channels,
.readonly-section {
  grid-column: 1 / -1;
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
/* 单选项与左侧标签使用相同的行高。 */
#capture_stop_mode :deep(.el-radio),
#evidence_image_format :deep(.el-radio) {
  height: var(--el-component-size);
}
/* 首行控制项与下方参数使用相同列宽和间距。 */
.camera-controls,
.camera-fields {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 320px), 1fr));
  gap: 16px;
}
.camera-controls {
  margin-bottom: 16px;
}
.camera-controls :deep(.el-form-item),
.camera-fields :deep(.el-form-item) {
  margin-bottom: 0;
}
.configuration-camera > .muted {
  margin-top: 16px;
}
/* 关闭限制时让提示紧跟划线数值，单位保持在输入框右侧。 */
.frame-rate-unlimited :deep(.el-input__inner) {
  flex: none;
  width: 0;
  min-width: 0;
  opacity: 0;
}
.frame-rate-unlimited :deep(.el-input__suffix) {
  margin-left: auto;
}
.frame-rate-unlimited-display {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.frame-rate-unlimited-value {
  color: var(--el-disabled-text-color);
  text-decoration: line-through;
}
.frame-rate-unlimited-label {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
.configuration-environment :deep(textarea) {
  overflow-wrap: anywhere;
  resize: none;
}
.channel-list {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 0 32px;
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
  .configuration-sections,
  .channel-list {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
@container (min-width: 1112px) {
  .configuration-sections,
  .channel-list {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
</style>
