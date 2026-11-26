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
  watch,
} from 'vue'
import { invoke, isTauri } from '@tauri-apps/api/core'
import {
  Camera,
  Check,
  Connection,
  Cpu,
  DataLine,
  DocumentChecked,
  FolderOpened,
  InfoFilled,
  Lock,
  RefreshLeft,
  Timer,
  TopRight,
} from '@element-plus/icons-vue'
import { api, ApiError, errorText } from '../lib/api'
import type { Configuration, Machine } from '../lib/types'
import {
  archiveError,
  archiveRequestPending,
  runtime,
  startArchive,
} from '../composables/useRuntime'
import { formatDate } from '../lib/format'
import StatePanel from '../components/StatePanel.vue'

const props = defineProps<{ focusArchive?: boolean }>()

interface ConfigField {
  key: string
  label: string
  unit?: string
  nullable?: boolean
  step?: number
  minimum?: number
  maximum?: number
  enabledBy?: string
  span?: number
  type: 'number' | 'text' | 'switch' | 'radio' | 'region'
  options?: { value: string; label: string }[]
}

interface ConfigSubsection {
  switchField: ConfigField
  fields: ConfigField[]
}

interface ConfigSectionDefinition {
  id: string
  name: string
  icon: Component
  fields: ConfigField[]
  subsection?: ConfigSubsection
}

interface NavGroupDefinition {
  title: string
  items: {
    id: string
    label: string
    icon: Component
    keys: string[]
  }[]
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

const cameraSection: ConfigSectionDefinition = {
  id: 'section-camera',
  name: '相机采集',
  icon: Camera,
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
  subsection: {
    switchField: {
      key: 'displacement_filter.enabled',
      label: '横向位移去重',
      type: 'switch',
    },
    fields: [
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
}

const recognitionSection: ConfigSectionDefinition = {
  id: 'section-recognition',
  name: '识别与周期',
  icon: Timer,
  fields: [
    {
      key: 'evidence_image_format',
      label: '证据图片格式',
      span: 2,
      type: 'radio',
      options: [
        { value: 'jpg', label: 'JPG（生产）' },
        { value: 'bmp', label: 'BMP（调试）' },
      ],
    },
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
  ],
  subsection: {
    switchField: { key: 'diagnostics.enabled', label: '周期调试报告', type: 'switch' },
    fields: [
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
}

const ioFields: ConfigField[] = [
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
]

const frequencyRoiKey = 'default_roi'
const frequencyRoiFields = [
  { label: 'X', minimum: 0 },
  { label: 'Y', minimum: 0 },
  { label: '宽', minimum: 1 },
  { label: '高', minimum: 1 },
]

const frequencySection: ConfigSectionDefinition = {
  id: 'section-frequency',
  name: '频率采集',
  icon: DataLine,
  fields: [
    { key: 'minimum_frequency_hz', label: '有效频率下限', type: 'number', unit: 'Hz' },
    { key: 'maximum_frequency_hz', label: '有效频率上限', type: 'number', unit: 'Hz' },
    {
      key: 'start_ignore_ms',
      label: '启动噪音忽略时长',
      type: 'number',
      unit: 'ms',
      step: 1,
      minimum: 0,
    },
    {
      key: 'close_tail_window_ms',
      label: 'CLOSE 短尾窗时长',
      type: 'number',
      unit: 'ms',
      step: 1,
      minimum: 1,
    },
    {
      key: 'camera_width',
      label: '频率相机画面宽度',
      type: 'number',
      unit: 'px',
      step: 1,
      minimum: 1,
    },
    {
      key: 'camera_height',
      label: '频率相机画面高度',
      type: 'number',
      unit: 'px',
      step: 1,
      minimum: 1,
    },
    {
      key: 'camera_fps',
      label: '频率相机采集帧率',
      type: 'number',
      unit: 'FPS',
      step: 1,
      minimum: 1,
    },
    { key: 'default_exposure', label: '新建机台默认手动曝光', type: 'number', step: 1 },
    { key: frequencyRoiKey, label: '新建机台默认 ROI', type: 'region' },
    { key: 'template_directory', label: '数字模板目录', type: 'text', span: 2 },
  ],
}

const standardSections = [cameraSection, recognitionSection]
const archiveKeys = ['auto_archive_enabled', 'archive_time', 'archive_retention_months']

// 提取分区定义中的所有配置键，供目录修改指示与草稿白名单复用。
function collectSectionKeys(section: ConfigSectionDefinition): string[] {
  return [
    ...section.fields.map((field) => field.key),
    ...(section.subsection
      ? [section.subsection.switchField.key, ...section.subsection.fields.map((field) => field.key)]
      : []),
  ]
}

const navGroups: NavGroupDefinition[] = [
  {
    title: '采集与识别',
    items: [
      {
        id: cameraSection.id,
        label: cameraSection.name,
        icon: Camera,
        keys: collectSectionKeys(cameraSection),
      },
      {
        id: recognitionSection.id,
        label: recognitionSection.name,
        icon: Timer,
        keys: collectSectionKeys(recognitionSection),
      },
      {
        id: 'section-io',
        label: 'IO 通信与通道',
        icon: Connection,
        keys: [...ioFields.map((field) => field.key), 'io_machine_channels'],
      },
      {
        id: frequencySection.id,
        label: frequencySection.name,
        icon: DataLine,
        keys: collectSectionKeys(frequencySection),
      },
    ],
  },
  {
    title: '存储与系统',
    items: [
      { id: 'archive', label: '月度归档', icon: FolderOpened, keys: archiveKeys },
      {
        id: 'section-environment',
        label: '设备环境',
        icon: Cpu,
        keys: [logLevelField.key, 'mvs_development_directory'],
      },
      { id: 'section-readonly', label: '只读运行参数', icon: Lock, keys: [] },
    ],
  },
]

const allNavItems = navGroups.flatMap((group) => group.items)

const editable = new Set([
  ...archiveKeys,
  'mvs_development_directory',
  logLevelField.key,
  ...collectSectionKeys(cameraSection),
  ...collectSectionKeys(recognitionSection),
  ...ioFields.map((field) => field.key),
  ...collectSectionKeys(frequencySection),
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
const openingArchiveDirectory = ref(false)
const archiveDirectoryError = ref('')
const restartRequired = ref(false)
const conflict = ref(false)
const reloadDialog = ref(false)
const initialized = ref(false)
const pageActive = ref(true)
const activeSectionId = ref(cameraSection.id)
const archiveSection = ref<HTMLElement>()
const archiving = computed(() => Boolean(runtime.value?.archiving || archiveRequestPending.value))
const lastArchive = computed(() => runtime.value?.last_archive)

let loadGeneration = 0
let loadController: AbortController | null = null
let scrollFrame: number | null = null

const dirty = computed(() => JSON.stringify(draft.value) !== baseline.value)
const locked = computed(() => Boolean(runtime.value?.running))

// 统计已修改的字段键，用于输入框高亮和左侧目录提示。
const dirtyFieldKeys = computed(() => {
  const modified = new Set<string>()
  for (const key of Object.keys(draft.value)) {
    if (key === 'io_machine_channels') {
      const savedMap = (settings.value.io_machine_channels as Record<string, unknown>) || {}
      const draftMap = (draft.value.io_machine_channels as Record<string, unknown>) || {}
      const ids = new Set([...Object.keys(savedMap), ...Object.keys(draftMap)])
      for (const machineId of ids) {
        if ((draftMap[machineId] ?? null) !== (savedMap[machineId] ?? null)) {
          modified.add(`io_machine_channels.${machineId}`)
          modified.add('io_machine_channels')
        }
      }
      continue
    }
    if (JSON.stringify(draft.value[key]) !== JSON.stringify(settings.value[key])) {
      modified.add(key)
    }
  }
  return modified
})

const dirtyCount = computed(() => {
  let count = 0
  for (const key of dirtyFieldKeys.value) {
    if (key !== 'io_machine_channels') count += 1
  }
  return count
})

const dirtyStatusLabel = computed(() =>
  dirtyCount.value > 0 ? `有未保存的修改（${dirtyCount.value}）` : '有未保存的修改',
)

interface ReadonlyFieldMeta {
  label: string
  unit?: string
  span?: number
}

// 为已知只读运行参数提供中文标签、单位和通栏展示标记，未知字段自动回退显示英文键。
const readonlyFieldCatalog: Record<string, ReadonlyFieldMeta> = {
  database_path: { label: '数据库路径', span: 2 },
  evidence_directory: { label: '证据图片目录', span: 2 },
  mvs_dll_directory: { label: 'SDK 动态库目录', span: 2 },
  frame_screening_memory_limit_mib: { label: '初筛内存预算', unit: 'MiB' },
  camera_timeout_ms: { label: '单次取帧超时', unit: 'ms' },
  camera_pixel_format: { label: '相机像素格式' },
  max_inflight_cycles: { label: '并发周期容量' },
  event_queue_capacity: { label: '事件队列容量' },
  frame_screening_worker_count: { label: '初筛工作线程数' },
  frame_screening_queue_capacity: { label: '初筛交接队列容量' },
  shutdown_timeout_ms: { label: '停机清理期限', unit: 'ms' },
  log_level: { label: '配置默认日志级别' },
  modbus_parity: { label: 'Modbus 校验方式' },
  modbus_stopbits: { label: 'Modbus 停止位' },
  modbus_bytesize: { label: 'Modbus 数据位' },
  modbus_timeout_seconds: { label: 'Modbus 请求超时', unit: 's' },
  modbus_input_address: { label: 'DI 起始地址' },
  modbus_poll_interval_ms: { label: 'DI 轮询间隔', unit: 'ms' },
  modbus_reconnect_interval_ms: { label: 'IO 重连等待间隔', unit: 'ms' },
  io_failure_confirm_ms: { label: 'IO 中断确认期限', unit: 'ms' },
}

const readonlyFields = computed(() => {
  // 过滤只读运行参数并补充中文名、单位及通栏布局信息。
  const items = Object.entries(settings.value)
    .filter(([key]) => !editable.has(key) && key !== 'archive_directory')
    .map(([key, value]) => {
      const meta = readonlyFieldCatalog[key]
      const displayValue = formatReadonlyValue(value)
      const isWide = meta?.span === 2 || displayValue.length > 36
      return {
        key,
        value,
        label: meta?.label || '',
        unit: meta?.unit,
        displayValue,
        span: isWide ? 2 : 1,
      }
    })

  // 将路径等通栏项排在前面，下方保持整齐的双列参数网格。
  return [...items.filter((item) => item.span === 2), ...items.filter((item) => item.span === 1)]
})

// 默认 ROI 以一个四元素数组保存，各坐标独立显示修改状态。
const frequencyRoi = computed(() => {
  const value = draft.value[frequencyRoiKey]
  return Array.isArray(value) ? value : []
})
const frequencyRoiInputs = computed(() => {
  const saved = settings.value[frequencyRoiKey]
  return frequencyRoiFields.map((field, index) => ({
    ...field,
    id: `${frequencyRoiKey}.${index}`,
    value: frequencyRoi.value[index],
    dirty:
      (Array.isArray(saved) ? (saved[index] ?? null) : null) !==
      (frequencyRoi.value[index] ?? null),
  }))
})

const channels = computed(
  () => (draft.value.io_machine_channels as Record<string, number | string | null>) || {},
)

const channelIds = computed(() => [
  ...new Set([
    ...Object.keys(channels.value),
    ...machines.value.map((machine) => String(machine.id)),
  ]),
])

// 归档区挂载、切换锚点或返回缓存页时重新定位并同步目录高亮。
watch(
  [archiveSection, () => props.focusArchive, pageActive],
  ([section, focus, active], _, onCleanup) => {
    if (!section || !focus || !active) return

    activeSectionId.value = 'archive'

    // 在页面恢复滚动位置后的下一帧定位归档区。
    const frame = requestAnimationFrame(() => section.scrollIntoView?.({ block: 'center' }))
    onCleanup(() => cancelAnimationFrame(frame))
  },
  { flush: 'post' },
)

/** 判断左侧目录对应分区是否存在未保存修改。 */
function isSectionDirty(keys: string[]): boolean {
  return keys.some((key) => dirtyFieldKeys.value.has(key))
}

/** 按机器编号获取机器名称，未在列表中的原绑定保持默认标签。 */
function getChannelLabel(machineId: string): string {
  return (
    machines.value.find((machine) => String(machine.id) === machineId)?.machine_name ||
    `绑定 · 机器 ${machineId}`
  )
}

/** 判断通道编号是否对应当前已登记机器。 */
function hasMachineRecord(machineId: string): boolean {
  return machines.value.some((machine) => String(machine.id) === machineId)
}

/** 格式化只读运行参数的展示文本。 */
function formatReadonlyValue(value: unknown): string {
  if (value === null) return '未设置'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

/** 获取字段当前的校验错误文案。 */
function getFieldError(fieldKey: string): string | undefined {
  if (fieldError.value === fieldKey) return error.value
  return invalidFields.value.find((item) => item.field === fieldKey)?.message
}

/** 判断字段是否存在待修正的非有限数值。 */
function isInvalidField(fieldKey: string): boolean {
  return invalidFields.value.some((item) => item.field === fieldKey)
}

/** 判断子面板是否因主开关关闭而进入弱化显示。 */
function isSubsectionInactive(subsection: ConfigSubsection): boolean {
  if (draft.value[subsection.switchField.key] !== false) return false
  return !subsection.fields.some((field) => isInvalidField(field.key))
}

/** 判断参数输入是否处于禁用状态，非有限待修字段保持可编辑。 */
function isFieldDisabled(field: ConfigField): boolean {
  if (saving.value) return true
  if (field.key === 'evidence_image_format' && locked.value) return true
  if (field.enabledBy && draft.value[field.enabledBy] === false && !isInvalidField(field.key)) {
    return true
  }
  return false
}

/** 点击左侧目录后平滑滚动至目标分区并更新当前选中项。 */
function jumpToSection(sectionId: string) {
  activeSectionId.value = sectionId
  document.getElementById(sectionId)?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })
}

/** 根据视口滚动位置同步左侧目录的当前高亮分区。 */
function syncActiveSection() {
  if (!initialized.value || loading.value) return
  let currentId = allNavItems[0]!.id
  for (const item of allNavItems) {
    const element = document.getElementById(item.id)
    if (element && element.getBoundingClientRect().top <= 168) {
      currentId = item.id
    }
  }
  activeSectionId.value = currentId
}

function handleWindowScroll() {
  if (scrollFrame !== null) return
  scrollFrame = requestAnimationFrame(() => {
    scrollFrame = null
    syncActiveSection()
  })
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
  archiveDirectoryError.value = ''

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

/** 更新一个默认 ROI 坐标，草稿始终按 X、Y、宽、高保存。 */
function updateFrequencyRoi(index: number, value: string) {
  const inputId = frequencyRoiInputs.value[index]!.id
  const inputWasFocused = document.activeElement?.id === inputId
  const coordinates = frequencyRoiFields.map((_, position) => frequencyRoi.value[position] ?? null)

  // 保留清空和待修正的原值，提交时检查整数。
  const numeric = Number(value)
  coordinates[index] = value === '' ? null : Number.isFinite(numeric) ? numeric : value
  draft.value[frequencyRoiKey] = coordinates

  // 输入恢复为数字后移除待修标记，并保留当前焦点。
  if (value !== '' && Number.isFinite(numeric)) {
    invalidFields.value = invalidFields.value.filter((item) => item.field !== inputId)
  }
  message.value = ''
  if (inputWasFocused) void nextTick(() => document.getElementById(inputId)?.focus())
}

/**
 * 更新布尔开关草稿并清除上次保存反馈。
 * Args: fieldKey: 配置键名；value: 开关最新状态。
 * Returns: 无。
 */
function updateSwitch(fieldKey: string, value: string | number | boolean) {
  draft.value[fieldKey] = value
  message.value = ''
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
  archiveDirectoryError.value = ''

  try {
    // 先在页面指出归档时间和保留月数的错误。
    const months = draft.value.archive_retention_months
    if (
      months !== undefined &&
      (typeof months !== 'number' || !Number.isInteger(months) || months < 1)
    ) {
      throw new ApiError('保留整月数必须是至少为 1 的整数。', 400, 'archive_retention_months')
    }
    const dailyTime = draft.value.archive_time
    if (dailyTime !== undefined && !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(String(dailyTime))) {
      throw new ApiError('每日归档时间必须是 24 小时制 HH:MM。', 400, 'archive_time')
    }

    // 默认 ROI 坐标逐项校验，画面边界由后端按合并后的尺寸检查。
    if (frequencyRoiKey in draft.value) {
      const invalidCoordinate = frequencyRoiInputs.value.find(
        ({ value, minimum }) =>
          typeof value !== 'number' || !Number.isInteger(value) || value < minimum,
      )
      if (invalidCoordinate) {
        const { label, minimum, id } = invalidCoordinate
        throw new ApiError(`默认 ROI ${label} 必须是至少为 ${minimum} 的整数。`, 400, id)
      }
      if (frequencyRoi.value.length !== frequencyRoiFields.length) {
        throw new ApiError('默认 ROI 须包含 X、Y、宽、高四个坐标。', 400, frequencyRoiKey)
      }
    }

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

    // 比较实际保存的字段值，通道映射按内容比较。
    const changedKeys = Object.keys(draft.value).filter(
      (key) => JSON.stringify(result.settings[key]) !== JSON.stringify(settings.value[key]),
    )
    const onlyArchiveChanged =
      changedKeys.length > 0 && changedKeys.every((key) => archiveKeys.includes(key))

    // 用已保存配置重新建立草稿和修改比较内容。
    settings.value = result.settings
    revision.value = result.revision || revision.value
    draft.value = structuredClone(
      Object.fromEntries(Object.entries(result.settings).filter(([key]) => editable.has(key))),
    )
    baseline.value = JSON.stringify(draft.value)

    // 顶部重启提醒优先，其余保存结果显示在操作栏反馈区。
    restartRequired.value = result.restart_required
    if (!result.restart_required) {
      message.value = onlyArchiveChanged
        ? '归档设置已保存，下次归档检查时生效。'
        : '配置已保存，下次启动监测时生效。'
    }
  } catch (failure) {
    // 显示字段错误或版本冲突，保留当前草稿。
    error.value = errorText(failure)
    fieldError.value = failure instanceof ApiError ? failure.field || '' : ''
    conflict.value = failure instanceof ApiError && failure.status === 409
  } finally {
    pendingOperation.value = null

    // 表单恢复可编辑后，聚焦服务端或页面指出的字段。
    if (fieldError.value) {
      const field = fieldError.value
      const inputId =
        field === frequencyRoiKey
          ? frequencyRoiInputs.value[0]!.id
          : field.startsWith('io_machine_channels.')
            ? `machine-channel-${field.slice('io_machine_channels.'.length)}`
            : field
      await nextTick()
      document.getElementById(inputId)?.focus()
    }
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
 * 通过桌面端或本机接口打开归档根目录。
 * Args: 无。
 * Returns: Promise<void>；失败时在归档区域显示具体提示。
 */
async function openArchiveDirectory() {
  if (openingArchiveDirectory.value) return
  openingArchiveDirectory.value = true
  archiveDirectoryError.value = ''
  try {
    if (isTauri()) {
      await invoke('open_archive_directory')
    } else {
      const result = await api<{ directory: string }>('/configuration/archive-directory')
      message.value = `归档目录：${result.directory}`
    }
  } catch (failure) {
    archiveDirectoryError.value = errorText(failure)
  } finally {
    openingArchiveDirectory.value = false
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
 * 中止过期配置读取并清理滚动监听。
 * Args: 无。
 * Returns: 无；已编辑草稿保持不变。
 */
function cancelLoad() {
  loadGeneration++
  loadController?.abort()
  loading.value = false
  reloadDialog.value = false
  window.removeEventListener('scroll', handleWindowScroll)
  if (scrollFrame !== null) {
    cancelAnimationFrame(scrollFrame)
    scrollFrame = null
  }
}

onDeactivated(() => {
  pageActive.value = false
  cancelLoad()
})

onBeforeUnmount(cancelLoad)

onMounted(() => {
  window.addEventListener('scroll', handleWindowScroll, { passive: true })
  void load()
})

onActivated(() => {
  window.addEventListener('scroll', handleWindowScroll, { passive: true })
  if (!pageActive.value && (!initialized.value || !dirty.value) && !saving.value) void load()
  pageActive.value = true
})
</script>

<template>
  <div class="configuration-page">
    <!-- 未初始化或读取中时保持页面主标题，并展示加载或重试面板。 -->
    <template v-if="loading || !initialized">
      <header class="configuration-header configuration-header-loading">
        <div class="configuration-header-bar">
          <div class="configuration-header-title">
            <h1>系统配置</h1>
          </div>
        </div>
      </header>
      <div class="configuration-alerts">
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
      </div>
      <StatePanel :loading="loading" :error="error" @retry="load" />
    </template>

    <!-- 已初始化时由单一表单承载吸顶操作栏、左侧目录与右侧限宽分区。 -->
    <ElForm
      v-else
      class="configuration-panel"
      label-position="top"
      :disabled="saving"
      :aria-busy="saving"
      @submit.prevent="submit()"
    >
      <!-- 吸顶页头操作栏：标题、草稿状态、保存按钮与提交反馈集中展示。 -->
      <header class="configuration-header" :class="{ 'has-unsaved-changes': dirty }">
        <div class="configuration-header-bar">
          <div class="configuration-header-title">
            <h1>系统配置</h1>
            <ElTag :type="dirty ? 'warning' : 'success'" disable-transitions>
              <ElIcon v-if="!dirty"><Check /></ElIcon>{{ dirty ? dirtyStatusLabel : '已保存' }}
            </ElTag>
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
        <div v-if="error || conflict || message" class="configuration-messages">
          <ElAlert v-if="error" type="error" :closable="false" :title="error" />
          <p v-if="conflict" class="muted">
            草稿仍保留。请重新读取最新配置，再检查并应用需要的修改。
          </p>
          <ElAlert v-if="message" type="success" :closable="false" :title="message" role="status" />
        </div>
      </header>

      <!-- 全局状态提醒（重启要求、运行锁定、非有限待修数值）。 -->
      <div v-if="restartRequired || locked || invalidFields.length" class="configuration-alerts">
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
        <ElAlert v-if="invalidFields.length" type="warning" :closable="false" show-icon>
          配置包含需要修正的非有限数值：<span v-for="item in invalidFields" :key="item.field"
            >{{ item.field }} = {{ item.raw_value }}（{{ item.message }}）。</span
          >
        </ElAlert>
      </div>

      <!-- 方案 A 双栏骨架：左侧粘性分区目录 + 右侧限宽配置卡片流。 -->
      <div class="configuration-workspace">
        <aside class="configuration-sidebar">
          <nav class="configuration-nav" aria-label="配置分区导航">
            <template v-for="group in navGroups" :key="group.title">
              <div class="configuration-nav-group-label">{{ group.title }}</div>
              <button
                v-for="item in group.items"
                :key="item.id"
                type="button"
                class="configuration-nav-item"
                :class="{
                  active: activeSectionId === item.id,
                  'has-dirty': isSectionDirty(item.keys),
                }"
                :aria-current="activeSectionId === item.id ? 'location' : undefined"
                @click="jumpToSection(item.id)"
              >
                <ElIcon class="configuration-nav-icon" :size="15">
                  <component :is="item.icon" />
                </ElIcon>
                <span>{{ item.label }}</span>
                <span class="configuration-nav-dot" aria-hidden="true" />
              </button>
            </template>
          </nav>
        </aside>

        <div class="configuration-sections">
          <!-- 1. 相机采集 & 2. 识别与周期 -->
          <section
            v-for="section in standardSections"
            :id="section.id"
            :key="section.id"
            class="panel configuration-section"
            :aria-label="section.name"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :size="15">
                <component :is="section.icon" />
              </ElIcon>
              <h2>{{ section.name }}</h2>
            </div>

            <div class="configuration-card-body">
              <!-- 卡片主体双列上置标签字段。 -->
              <div class="configuration-fields">
                <ElFormItem
                  v-for="field in section.fields"
                  :key="field.key"
                  :class="{ 'is-span-2': field.span === 2 }"
                  :label="field.label"
                  :for="field.key"
                  :error="getFieldError(field.key)"
                >
                  <ElRadioGroup
                    v-if="field.type === 'radio'"
                    :id="field.key"
                    class="configuration-segment"
                    :model-value="draft[field.key] ?? field.options?.[0]?.value"
                    :disabled="field.key === 'evidence_image_format' && locked"
                    :aria-label="field.label"
                    :aria-invalid="fieldError === field.key || isInvalidField(field.key)"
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

                  <ElInput
                    v-else
                    :key="isInvalidField(field.key) ? 'text' : field.type"
                    :id="field.key"
                    :class="{ 'is-field-dirty': dirtyFieldKeys.has(field.key) }"
                    :model-value="String(draft[field.key] ?? '')"
                    :type="isInvalidField(field.key) ? 'text' : field.type"
                    :step="field.step ?? (field.type === 'number' ? 'any' : undefined)"
                    :required="field.key === 'capture_qualified_frame_count'"
                    :min="field.minimum"
                    :max="field.maximum"
                    :disabled="isFieldDisabled(field)"
                    :placeholder="field.nullable ? '沿用设备设置' : ''"
                    :aria-invalid="fieldError === field.key || isInvalidField(field.key)"
                    @update:model-value="updateField(field, $event)"
                  >
                    <template v-if="field.unit" #suffix>{{ field.unit }}</template>
                  </ElInput>
                </ElFormItem>
              </div>

              <!-- 开关主导的嵌入式联动子面板。 -->
              <div
                v-if="section.subsection"
                class="configuration-subsection"
                :class="{ 'is-inactive': isSubsectionInactive(section.subsection) }"
              >
                <div class="configuration-subsection-head">
                  <ElFormItem
                    class="subpanel-switch-item"
                    :label="section.subsection.switchField.label"
                    :for="section.subsection.switchField.key"
                    :error="getFieldError(section.subsection.switchField.key)"
                  >
                    <div class="switch-control-row">
                      <ElButton
                        v-if="section.subsection.switchField.key === 'diagnostics.enabled'"
                        class="debug-report-link"
                        link
                        type="primary"
                        size="small"
                        :loading="openingDebugReport"
                        @click="openDebugReport"
                      >
                        打开报告<ElIcon class="debug-report-icon"><TopRight /></ElIcon>
                      </ElButton>
                      <ElSwitch
                        :id="section.subsection.switchField.key"
                        :model-value="draft[section.subsection.switchField.key] === true"
                        :aria-label="section.subsection.switchField.label"
                        :aria-invalid="fieldError === section.subsection.switchField.key"
                        @update:model-value="
                          updateSwitch(section.subsection.switchField.key, $event)
                        "
                      />
                    </div>
                  </ElFormItem>
                  <p
                    v-if="
                      section.subsection.switchField.key === 'diagnostics.enabled' &&
                      debugReportError
                    "
                    class="debug-report-error"
                    role="alert"
                  >
                    {{ debugReportError }}
                  </p>
                </div>

                <div class="configuration-subsection-body">
                  <div class="configuration-fields">
                    <ElFormItem
                      v-for="field in section.subsection.fields"
                      :key="field.key"
                      :label="field.label"
                      :for="field.key"
                      :error="getFieldError(field.key)"
                    >
                      <ElInput
                        :key="isInvalidField(field.key) ? 'text' : field.type"
                        :id="field.key"
                        :class="{ 'is-field-dirty': dirtyFieldKeys.has(field.key) }"
                        :model-value="String(draft[field.key] ?? '')"
                        :type="isInvalidField(field.key) ? 'text' : field.type"
                        :step="field.step ?? (field.type === 'number' ? 'any' : undefined)"
                        :min="field.minimum"
                        :max="field.maximum"
                        :disabled="isFieldDisabled(field)"
                        :aria-invalid="fieldError === field.key || isInvalidField(field.key)"
                        @update:model-value="updateField(field, $event)"
                      >
                        <template v-if="field.unit" #suffix>{{ field.unit }}</template>
                      </ElInput>
                    </ElFormItem>
                  </div>
                </div>
              </div>
            </div>
          </section>

          <!-- 3. IO 通信与通道（合并 Modbus 参数与机器 DI 通道列表）。 -->
          <section
            id="section-io"
            class="panel configuration-section configuration-io"
            aria-label="IO 通信与通道"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :size="15"><Connection /></ElIcon>
              <h2>IO 通信与通道</h2>
            </div>

            <div class="configuration-card-body">
              <div class="configuration-fields">
                <ElFormItem
                  v-for="field in ioFields"
                  :key="field.key"
                  :label="field.label"
                  :for="field.key"
                  :error="getFieldError(field.key)"
                >
                  <ElInput
                    :key="isInvalidField(field.key) ? 'text' : field.type"
                    :id="field.key"
                    :class="{ 'is-field-dirty': dirtyFieldKeys.has(field.key) }"
                    :model-value="String(draft[field.key] ?? '')"
                    :type="isInvalidField(field.key) ? 'text' : field.type"
                    :step="field.step ?? (field.type === 'number' ? 'any' : undefined)"
                    :min="field.minimum"
                    :max="field.maximum"
                    :disabled="isFieldDisabled(field)"
                    :aria-invalid="fieldError === field.key || isInvalidField(field.key)"
                    @update:model-value="updateField(field, $event)"
                  >
                    <template v-if="field.unit" #suffix>{{ field.unit }}</template>
                  </ElInput>
                </ElFormItem>
              </div>

              <!-- 机器与 DI 通道按行列表展示，避免长机台名挤压输入框。 -->
              <div class="configuration-channels" aria-labelledby="configuration-channels-title">
                <div class="configuration-channels-heading">
                  <h3 id="configuration-channels-title">机器与 DI 通道</h3>
                  <span v-if="channelIds.length" class="configuration-channels-count"
                    >{{ channelIds.length }} 项</span
                  >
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
                    :for="`machine-channel-${machineId}`"
                    :error="getFieldError(`io_machine_channels.${machineId}`)"
                  >
                    <template #label>
                      <span class="channel-machine-label">
                        <span class="machine-id-badge">M{{ machineId }}</span>
                        <span class="channel-machine-name">{{ getChannelLabel(machineId) }}</span>
                        <span v-if="!hasMachineRecord(machineId)" class="channel-orphan-tag"
                          >原绑定</span
                        >
                      </span>
                    </template>
                    <ElInput
                      :key="isInvalidField(`io_machine_channels.${machineId}`) ? 'text' : 'number'"
                      :id="`machine-channel-${machineId}`"
                      :class="{
                        'is-field-dirty': dirtyFieldKeys.has(`io_machine_channels.${machineId}`),
                      }"
                      :type="isInvalidField(`io_machine_channels.${machineId}`) ? 'text' : 'number'"
                      step="1"
                      :model-value="String(channels[machineId] ?? '')"
                      :aria-label="`机器 ${machineId} DI 通道`"
                      :aria-invalid="
                        fieldError === `io_machine_channels.${machineId}` ||
                        isInvalidField(`io_machine_channels.${machineId}`)
                      "
                      placeholder="未绑定"
                      @update:model-value="updateChannel(machineId, $event)"
                    >
                      <template #suffix>DI</template>
                    </ElInput>
                  </ElFormItem>
                </div>
              </div>
            </div>
          </section>

          <!-- 4. 频率采集 -->
          <section
            :id="frequencySection.id"
            class="panel configuration-section"
            :aria-label="frequencySection.name"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :size="15"><DataLine /></ElIcon>
              <h2>{{ frequencySection.name }}</h2>
            </div>

            <div class="configuration-card-body">
              <div class="configuration-fields">
                <template v-for="field in frequencySection.fields" :key="field.key">
                  <fieldset v-if="field.type === 'region'" class="frequency-roi is-span-2">
                    <legend>{{ field.label }}</legend>
                    <div class="frequency-roi-fields">
                      <ElFormItem
                        v-for="(coordinate, index) in frequencyRoiInputs"
                        :key="coordinate.id"
                        :label="coordinate.label"
                        :for="coordinate.id"
                        :class="{ 'is-error': Boolean(getFieldError(field.key)) }"
                        :error="getFieldError(coordinate.id)"
                      >
                        <ElInput
                          :id="coordinate.id"
                          :class="{ 'is-field-dirty': coordinate.dirty }"
                          :model-value="String(coordinate.value ?? '')"
                          :type="typeof coordinate.value === 'string' ? 'text' : 'number'"
                          step="1"
                          :min="coordinate.minimum"
                          :disabled="saving"
                          :aria-invalid="
                            Boolean(getFieldError(coordinate.id) || getFieldError(field.key))
                          "
                          :aria-describedby="
                            getFieldError(field.key) ? 'frequency-roi-error' : undefined
                          "
                          @update:model-value="updateFrequencyRoi(index, $event)"
                        >
                          <template #suffix>px</template>
                        </ElInput>
                      </ElFormItem>
                    </div>
                    <p
                      v-if="getFieldError(field.key)"
                      id="frequency-roi-error"
                      class="frequency-roi-error"
                    >
                      {{ getFieldError(field.key) }}
                    </p>
                  </fieldset>
                  <ElFormItem
                    v-else
                    :class="{ 'is-span-2': field.span === 2 }"
                    :label="field.label"
                    :for="field.key"
                    :error="getFieldError(field.key)"
                  >
                    <ElInput
                      :key="isInvalidField(field.key) ? 'text' : field.type"
                      :id="field.key"
                      :class="{ 'is-field-dirty': dirtyFieldKeys.has(field.key) }"
                      :model-value="String(draft[field.key] ?? '')"
                      :type="isInvalidField(field.key) ? 'text' : field.type"
                      :step="field.step ?? (field.type === 'number' ? 'any' : undefined)"
                      :min="field.minimum"
                      :max="field.maximum"
                      :disabled="isFieldDisabled(field)"
                      :aria-invalid="fieldError === field.key || isInvalidField(field.key)"
                      @update:model-value="updateField(field, $event)"
                    >
                      <template v-if="field.unit" #suffix>{{ field.unit }}</template>
                    </ElInput>
                  </ElFormItem>
                </template>
              </div>
            </div>
          </section>

          <!-- 5. 月度归档 -->
          <section
            id="archive"
            ref="archiveSection"
            class="panel configuration-section"
            aria-label="月度归档"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :size="15"><FolderOpened /></ElIcon>
              <h2>月度归档</h2>
            </div>

            <div class="configuration-card-body">
              <!-- 只读归档目录与打开目录按钮放在同一行。 -->
              <ElFormItem label="归档目录" for="archive_directory">
                <div class="archive-directory-row">
                  <ElInput
                    id="archive_directory"
                    class="is-readonly-input"
                    :model-value="String(settings.archive_directory ?? '')"
                    readonly
                  />
                  <ElButton
                    plain
                    :loading="openingArchiveDirectory"
                    :disabled="openingArchiveDirectory"
                    @click="openArchiveDirectory"
                  >
                    打开目录<ElIcon class="debug-report-icon"><TopRight /></ElIcon>
                  </ElButton>
                </div>
              </ElFormItem>

              <!-- 自动归档子面板：开关与时间、保留月数聚合展示。 -->
              <div
                class="configuration-subsection"
                :class="{ 'is-dimmed': draft.auto_archive_enabled !== true }"
              >
                <div class="configuration-subsection-head">
                  <ElFormItem
                    class="subpanel-switch-item"
                    label="启用自动归档"
                    for="auto_archive_enabled"
                  >
                    <ElSwitch
                      id="auto_archive_enabled"
                      aria-label="启用自动归档"
                      :model-value="draft.auto_archive_enabled === true"
                      @update:model-value="updateSwitch('auto_archive_enabled', $event)"
                    />
                  </ElFormItem>
                </div>

                <div class="configuration-subsection-body">
                  <div class="configuration-fields">
                    <ElFormItem
                      label="每日归档时间"
                      for="archive_time"
                      :error="fieldError === 'archive_time' ? error : ''"
                    >
                      <ElInput
                        id="archive_time"
                        :class="{ 'is-field-dirty': dirtyFieldKeys.has('archive_time') }"
                        placeholder="HH:MM"
                        :model-value="String(draft.archive_time ?? '')"
                        :aria-invalid="fieldError === 'archive_time'"
                        @update:model-value="
                          updateField(
                            { key: 'archive_time', label: '每日归档时间', type: 'text' },
                            $event,
                          )
                        "
                      />
                    </ElFormItem>
                    <ElFormItem
                      label="保留整月数"
                      for="archive_retention_months"
                      :error="fieldError === 'archive_retention_months' ? error : ''"
                    >
                      <ElInput
                        id="archive_retention_months"
                        :class="{
                          'is-field-dirty': dirtyFieldKeys.has('archive_retention_months'),
                        }"
                        type="number"
                        min="1"
                        step="1"
                        :model-value="String(draft.archive_retention_months ?? '')"
                        :aria-invalid="fieldError === 'archive_retention_months'"
                        @update:model-value="
                          updateField(
                            {
                              key: 'archive_retention_months',
                              label: '保留整月数',
                              type: 'number',
                            },
                            $event,
                          )
                        "
                      >
                        <template #suffix>个月</template>
                      </ElInput>
                    </ElFormItem>
                  </div>
                </div>
              </div>

              <!-- 归档状态摘要与手动归档操作条。 -->
              <div class="archive-exec-bar">
                <div class="archive-exec-info">
                  <div v-if="lastArchive" class="archive-result" aria-live="polite">
                    <p class="archive-result-meta">
                      <span
                        class="archive-trigger-badge"
                        :class="lastArchive.trigger === 'auto' ? 'is-auto' : 'is-manual'"
                        >{{ lastArchive.trigger === 'auto' ? '自动' : '手动' }}</span
                      >
                      <span>上次归档 · {{ formatDate(lastArchive.executed_at) }}</span>
                    </p>
                    <ElAlert
                      :closable="false"
                      :title="lastArchive.message"
                      :type="
                        lastArchive.status === 'failed'
                          ? 'error'
                          : lastArchive.status === 'partial'
                            ? 'warning'
                            : 'info'
                      "
                    />
                  </div>
                  <p v-else class="muted">暂无归档记录。</p>
                  <span class="archive-policy-note">{{
                    locked
                      ? '请先停止监测后再归档。'
                      : `按已保存设置，保留当前月及之前 ${settings.archive_retention_months ?? 3} 个完整自然月。`
                  }}</span>
                </div>
                <ElButton
                  type="primary"
                  plain
                  :loading="archiving"
                  :aria-busy="archiving"
                  :disabled="archiving || locked"
                  @click="startArchive"
                  >{{ archiving ? '正在归档' : '立即归档' }}</ElButton
                >
              </div>

              <ElAlert v-if="archiveError" type="error" :closable="false" :title="archiveError" />
              <ElAlert
                v-if="archiveDirectoryError"
                type="error"
                :closable="false"
                :title="archiveDirectoryError"
              />
            </div>
          </section>

          <!-- 6. 设备环境 -->
          <section
            id="section-environment"
            class="panel configuration-section configuration-environment"
            aria-label="设备环境"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :size="15"><Cpu /></ElIcon>
              <h2>设备环境</h2>
            </div>

            <div class="configuration-card-body">
              <ElFormItem
                :label="logLevelField.label"
                :for="logLevelField.key"
                :error="fieldError === logLevelField.key ? error : ''"
              >
                <ElRadioGroup
                  :id="logLevelField.key"
                  class="configuration-segment environment-radio-group"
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
                  :class="{ 'is-field-dirty': dirtyFieldKeys.has('mvs_development_directory') }"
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
              <p class="environment-hint">
                <ElIcon :size="14"><InfoFilled /></ElIcon>
                <span>修改 SDK 路径后，请完全退出并重新打开软件再启动监测。</span>
              </p>
            </div>
          </section>

          <!-- 7. 只读运行参数（常驻展开，使用中文名与英文键配灰底只读框展示）。 -->
          <section
            id="section-readonly"
            class="panel configuration-section readonly-section"
            aria-label="只读运行参数"
          >
            <div class="configuration-heading">
              <ElIcon class="config-icon" :size="15"><Lock /></ElIcon>
              <h2>只读运行参数</h2>
              <span class="configuration-heading-badge">由配置文件维护 · 仅展示</span>
            </div>

            <div class="configuration-card-body">
              <p v-if="!readonlyFields.length" class="muted">当前没有只读运行参数。</p>
              <div v-else class="configuration-fields readonly-list">
                <ElFormItem
                  v-for="item in readonlyFields"
                  :key="item.key"
                  :class="{ 'is-span-2': item.span === 2 }"
                  :for="`readonly-${item.key}`"
                >
                  <template #label>
                    <span class="readonly-field-label">
                      <span class="readonly-field-name">{{ item.label || item.key }}</span>
                      <span v-if="item.label" class="readonly-field-key">{{ item.key }}</span>
                    </span>
                  </template>
                  <ElInput
                    :id="`readonly-${item.key}`"
                    class="is-readonly-input"
                    :model-value="item.displayValue"
                    readonly
                  >
                    <template v-if="item.unit && item.value !== null" #suffix>{{
                      item.unit
                    }}</template>
                  </ElInput>
                </ElFormItem>
              </div>
            </div>
          </section>
        </div>
      </div>
    </ElForm>

    <ElDialog
      v-model="reloadDialog"
      title="重新读取并放弃草稿？"
      width="520"
      append-to-body
      destroy-on-close
      align-center
    >
      <p class="dialog-description">当前未保存的修改将被最新已保存配置替换。</p>
      <template #footer>
        <ElButton @click="reloadDialog = false">保留草稿</ElButton>
        <ElButton
          type="danger"
          @click="
            () => {
              reloadDialog = false
              load()
            }
          "
          >放弃草稿并读取</ElButton
        >
      </template>
    </ElDialog>
  </div>
</template>

<style scoped>
/* 方案 A 居中限宽容器，局部采用雾灰实验室紧凑控件高度。 */
.configuration-page {
  --el-component-size: 34px;
  container-type: inline-size;
  max-width: 1120px;
  margin: 0 auto;
  padding-bottom: 40px;
}

.configuration-panel {
  display: flex;
  flex-direction: column;
  gap: 18px;
}

/* 吸顶页头操作栏：紧贴 48px 全站顶栏下方。 */
.configuration-header {
  position: sticky;
  top: 48px;
  z-index: 20;
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: -6px;
  padding: 12px 0 14px;
  background: rgb(243 246 250 / 92%);
  backdrop-filter: blur(10px);
  border-bottom: 1px solid var(--mist-border-soft);
  transition: border-color var(--motion-state) ease;
}

.configuration-header.has-unsaved-changes {
  border-bottom-color: var(--el-color-warning-light-5);
}

.configuration-header-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px 16px;
}

.configuration-header-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  min-width: 0;
}

.configuration-header-title h1 {
  font-size: 24px;
  font-weight: 650;
  line-height: 1.35;
  letter-spacing: -0.04em;
  color: var(--el-text-color-primary);
}

.configuration-header-title :deep(.el-tag) {
  border-radius: 999px;
  padding: 0 11px;
  font-weight: 500;
}

.configuration-header-title :deep(.el-tag__content) {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.configuration-header-bar :deep(.el-button--primary:not(.is-disabled)) {
  box-shadow: 0 2px 6px rgb(55 109 202 / 22%);
}

.configuration-messages {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.configuration-alerts {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

/* 左侧粘性目录 + 右侧限宽内容双栏骨架。 */
.configuration-workspace {
  display: grid;
  grid-template-columns: 196px minmax(0, 1fr);
  gap: 28px;
  align-items: start;
}

.configuration-sidebar {
  position: sticky;
  top: 122px;
  min-width: 0;
}

.configuration-nav {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.configuration-nav-group-label {
  padding: 6px 10px 4px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.05em;
  color: var(--el-text-color-placeholder);
}

.configuration-nav-group-label:not(:first-child) {
  margin-top: 10px;
}

.configuration-nav-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 9px;
  width: 100%;
  height: 36px;
  padding: 0 12px;
  border: 1px solid transparent;
  border-radius: 8px;
  background: transparent;
  color: var(--el-text-color-regular);
  font-size: 13px;
  font-weight: 500;
  text-align: left;
  cursor: pointer;
  white-space: nowrap;
  transition:
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease,
    color var(--motion-state) ease,
    box-shadow var(--motion-state) ease;
}

.configuration-nav-item:hover {
  background: rgb(255 255 255 / 76%);
  color: var(--el-text-color-primary);
}

.configuration-nav-item.active {
  background: var(--mist-surface);
  border-color: var(--mist-border);
  color: var(--el-color-primary);
  font-weight: 600;
  box-shadow: 0 1px 3px rgb(31 52 84 / 6%);
}

.configuration-nav-item.active::before {
  content: '';
  position: absolute;
  left: -1px;
  top: 8px;
  bottom: 8px;
  width: 3px;
  border-radius: 0 3px 3px 0;
  background: var(--el-color-primary);
}

.configuration-nav-icon {
  flex: none;
  color: var(--el-text-color-secondary);
}

.configuration-nav-item.active .configuration-nav-icon {
  color: var(--el-color-primary);
}

.configuration-nav-dot {
  margin-left: auto;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--el-color-warning);
  box-shadow: 0 0 0 3px var(--el-color-warning-light-8);
  opacity: 0;
  transform: scale(0.5);
  transition:
    opacity var(--motion-state) ease,
    transform var(--motion-state) ease;
}

.configuration-nav-item.has-dirty .configuration-nav-dot {
  opacity: 1;
  transform: scale(1);
}

/* 右侧限宽配置卡片流。 */
.configuration-sections {
  display: flex;
  flex-direction: column;
  gap: 18px;
  max-width: 848px;
  min-width: 0;
}

.configuration-section {
  scroll-margin-top: 126px;
  min-width: 0;
  overflow: hidden;
  border-color: var(--mist-border);
  box-shadow:
    0 1px 2px rgb(31 52 84 / 4%),
    0 6px 18px rgb(31 52 84 / 3%);
  transition: border-color var(--motion-state) ease;
}

.configuration-heading {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 22px;
  background: linear-gradient(180deg, #fcfdff 0%, #f8fafd 100%);
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.configuration-heading h2 {
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.configuration-heading-badge {
  margin-left: auto;
  padding: 2px 9px;
  border-radius: 999px;
  background: var(--mist-surface-muted);
  border: 1px solid var(--mist-border-soft);
  color: var(--el-text-color-secondary);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
}

.config-icon {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  flex: none;
  color: #3d5678;
  background: #eef3fa;
  border: 1px solid #dce6f4;
}

.readonly-section .config-icon {
  color: var(--el-text-color-secondary);
  background: var(--mist-surface-muted);
  border-color: var(--mist-border-soft);
}

.configuration-card-body {
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 20px 22px 22px;
}

/* 卡片内统一双列上置标签网格。 */
.configuration-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px 24px;
}

.configuration-fields .is-span-2 {
  grid-column: 1 / -1;
}

.frequency-roi {
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
}

.frequency-roi legend {
  margin-bottom: 8px;
  padding: 0;
  font-size: var(--el-font-size-base);
  font-weight: 500;
  color: var(--el-text-color-regular);
}

.frequency-roi-fields {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.frequency-roi-error {
  margin: 6px 0 0;
  font-size: var(--el-font-size-small);
  color: var(--el-color-danger);
}

.configuration-section :deep(.el-form-item) {
  margin-bottom: 0;
  min-width: 0;
}

.configuration-section :deep(.el-form-item__label) {
  margin-bottom: 6px;
  height: auto;
  line-height: 1.4;
  font-size: var(--el-font-size-base);
  font-weight: 500;
  color: var(--el-text-color-regular);
}

.configuration-section :deep(.el-input__wrapper) {
  border-radius: 8px;
  box-shadow: 0 0 0 1px var(--mist-border) inset;
  transition:
    box-shadow var(--motion-state) ease,
    background-color var(--motion-state) ease;
}

.configuration-section :deep(.el-input__wrapper:hover) {
  box-shadow: 0 0 0 1px #bac8dc inset;
}

.configuration-section :deep(.el-input__wrapper.is-focus) {
  box-shadow:
    0 0 0 1px var(--el-color-primary) inset,
    0 0 0 3px rgb(55 109 202 / 11%);
}

.configuration-section :deep(.el-input__inner) {
  font-variant-numeric: tabular-nums;
}

.configuration-section :deep(.el-input__suffix) {
  color: var(--el-text-color-placeholder);
  font-size: 12px;
}

.configuration-section :deep(.el-textarea__inner) {
  border-radius: 8px;
  box-shadow: 0 0 0 1px var(--mist-border) inset;
  transition:
    box-shadow var(--motion-state) ease,
    background-color var(--motion-state) ease;
}

.configuration-section :deep(.el-textarea__inner:focus) {
  box-shadow:
    0 0 0 1px var(--el-color-primary) inset,
    0 0 0 3px rgb(55 109 202 / 11%);
}

.is-field-dirty :deep(.el-input__wrapper),
.is-field-dirty :deep(.el-textarea__inner) {
  background-color: #f7faff;
  box-shadow: 0 0 0 1px #8eb2ea inset;
}

/* 只读输入框统一使用沉静的雾灰底色，保留可选中复制能力。 */
.is-readonly-input :deep(.el-input__wrapper) {
  background-color: #f2f5f9;
  box-shadow: 0 0 0 1px #e2e8f0 inset;
}

.is-readonly-input :deep(.el-input__wrapper:hover) {
  box-shadow: 0 0 0 1px #d3dce8 inset;
}

.is-readonly-input :deep(.el-input__wrapper.is-focus) {
  background-color: #eff3f8;
  box-shadow: 0 0 0 1px #b8c7dc inset;
}

.is-readonly-input :deep(.el-input__inner) {
  color: #526277;
}

/* 只读参数标签左放中文名、右放英文配置键，保持清晰对照。 */
.readonly-list :deep(.el-form-item__label) {
  display: flex;
  width: 100%;
  padding-right: 0;
}

.readonly-field-label {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  min-width: 0;
}

.readonly-field-name {
  color: var(--el-text-color-regular);
  font-weight: 500;
  white-space: nowrap;
}

.readonly-field-key {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  font-weight: 400;
  color: var(--el-text-color-placeholder);
}

/* 分段选择器复用原生单选控件以保留完整键盘与无障碍语义。 */
.configuration-segment {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 8px;
  background: var(--mist-surface-muted);
  border: 1px solid var(--mist-border-soft);
}

.configuration-segment :deep(.el-radio) {
  position: relative;
  height: 26px;
  margin-right: 0;
  padding: 0 12px;
  border: 1px solid transparent;
  border-radius: 6px;
  color: var(--el-text-color-secondary);
  transition:
    color var(--motion-state) ease,
    background-color var(--motion-state) ease,
    border-color var(--motion-state) ease;
}

.configuration-segment :deep(.el-radio:hover:not(.is-disabled)) {
  color: var(--el-text-color-primary);
  background: rgb(255 255 255 / 65%);
}

.configuration-segment :deep(.el-radio.is-checked) {
  background: var(--mist-surface);
  border-color: var(--mist-border);
  box-shadow: 0 1px 2px rgb(31 52 84 / 7%);
}

.configuration-segment :deep(.el-radio__input) {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
}

.configuration-segment :deep(.el-radio__label) {
  padding-left: 0;
  font-size: var(--el-font-size-base);
  font-weight: 500;
  color: inherit;
}

.configuration-segment :deep(.el-radio.is-checked .el-radio__label) {
  color: var(--el-color-primary);
  font-weight: 600;
}

.configuration-segment :deep(.el-radio:has(input:focus-visible)) {
  outline: 2px solid var(--el-color-primary);
  outline-offset: 1px;
}

/* 开关主导的嵌入式淡雾灰子面板。 */
.configuration-subsection {
  border: 1px solid #dce5f2;
  border-radius: 10px;
  background: #f8fafd;
  overflow: hidden;
  transition: border-color var(--motion-state) ease;
}

.configuration-subsection.is-inactive,
.configuration-subsection.is-dimmed {
  border-color: var(--mist-border-soft);
}

.configuration-subsection-head {
  padding: 11px 16px;
  background: rgb(255 255 255 / 72%);
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.subpanel-switch-item {
  display: flex;
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.subpanel-switch-item :deep(.el-form-item__label) {
  margin-bottom: 0;
  padding: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.subpanel-switch-item :deep(.el-form-item__content) {
  flex: none;
  justify-content: flex-end;
}

.switch-control-row {
  display: inline-flex;
  align-items: center;
  gap: 12px;
}

.debug-report-link {
  padding: 0 4px;
  font-weight: 500;
}

.debug-report-icon {
  margin-left: 2px;
}

.debug-report-error {
  margin-top: 6px;
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.4;
}

.configuration-subsection-body {
  padding: 15px 16px 16px;
  transition: opacity var(--motion-state) ease;
}

.configuration-subsection.is-inactive .configuration-subsection-body {
  opacity: 0.52;
}

.configuration-subsection.is-dimmed .configuration-subsection-body {
  opacity: 0.72;
}

.configuration-subsection :deep(.el-input__wrapper) {
  background-color: var(--mist-surface);
}

/* 机器与 DI 通道按行列表展示。 */
.configuration-channels {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding-top: 16px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.configuration-channels-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.configuration-channels-heading h3 {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-regular);
}

.configuration-channels-count {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.channel-list {
  border: 1px solid var(--mist-border-soft);
  border-radius: 10px;
  overflow: hidden;
  background: var(--mist-surface);
}

.channel-list :deep(.el-form-item) {
  display: flex;
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 11px 15px;
  border-bottom: 1px solid var(--el-border-color-lighter);
  transition: background-color var(--motion-state) ease;
}

.channel-list :deep(.el-form-item:last-child) {
  border-bottom: 0;
}

.channel-list :deep(.el-form-item:hover) {
  background: #f9fbfe;
}

.channel-list :deep(.el-form-item__label) {
  flex: 1 1 auto;
  min-width: 0;
  margin-bottom: 0;
  padding: 0;
}

.channel-list :deep(.el-form-item__content) {
  flex: 0 0 132px;
  justify-content: flex-end;
}

.channel-machine-label {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.machine-id-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 34px;
  height: 22px;
  padding: 0 6px;
  border-radius: 6px;
  background: #eef3fa;
  border: 1px solid #dce6f4;
  color: #3d5678;
  font-size: 12px;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  flex: none;
}

.channel-machine-name {
  font-size: 13px;
  font-weight: 500;
  color: var(--el-text-color-primary);
  overflow-wrap: anywhere;
}

.channel-orphan-tag {
  padding: 1px 7px;
  border-radius: 5px;
  background: var(--mist-amber-alert-bg);
  border: 1px solid var(--mist-amber-alert-border);
  color: var(--mist-amber-strong);
  font-size: 11px;
  line-height: 1.5;
  flex: none;
}

/* 月度归档目录行与执行状态条。 */
.archive-directory-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
}

.archive-directory-row .el-input {
  flex: 1;
  min-width: 0;
}

.archive-exec-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 14px 18px;
  padding: 14px 16px;
  border-radius: 10px;
  border: 1px solid var(--mist-border-soft);
  background: var(--mist-surface-subtle);
}

.archive-exec-info {
  display: flex;
  flex: 1 1 280px;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.archive-result {
  display: grid;
  gap: 8px;
}

.archive-result-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-size: var(--el-font-size-base);
  font-variant-numeric: tabular-nums;
  color: var(--el-text-color-primary);
}

.archive-trigger-badge {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 7px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 500;
}

.archive-trigger-badge.is-auto {
  background: var(--el-color-success-light-9);
  color: var(--el-color-success);
}

.archive-trigger-badge.is-manual {
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}

.archive-policy-note {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.configuration-environment :deep(textarea) {
  overflow-wrap: anywhere;
  resize: none;
}

.environment-hint {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 12px;
  border-radius: 8px;
  background: #f5f8fc;
  border: 1px solid #e3ebf6;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
}

.environment-hint .el-icon {
  flex: none;
  color: var(--el-color-primary);
}

/* 中等宽度收缩侧栏，窄屏收拢为横向可滚动目录。 */
@container (max-width: 920px) {
  .configuration-workspace {
    grid-template-columns: 164px minmax(0, 1fr);
    gap: 20px;
  }
}

@container (max-width: 740px) {
  .configuration-workspace {
    grid-template-columns: minmax(0, 1fr);
    gap: 14px;
  }

  .configuration-sidebar {
    position: static;
  }

  .configuration-nav {
    flex-direction: row;
    overflow-x: auto;
    padding-bottom: 4px;
    gap: 6px;
  }

  .configuration-nav-group-label {
    display: none;
  }

  .configuration-nav-item {
    width: auto;
    flex: none;
    height: 32px;
    padding: 0 11px;
  }

  .configuration-nav-item.active::before {
    display: none;
  }

  .configuration-fields {
    grid-template-columns: minmax(0, 1fr);
  }
}

@container (max-width: 520px) {
  .frequency-roi-fields {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .configuration-header-bar .inline-actions {
    width: 100%;
    justify-content: flex-end;
  }

  .configuration-heading {
    flex-wrap: wrap;
  }

  .channel-list :deep(.el-form-item) {
    flex-direction: column;
    align-items: stretch;
    gap: 8px;
  }

  .channel-list :deep(.el-form-item__content) {
    flex: none;
    width: 100%;
  }
}
</style>
