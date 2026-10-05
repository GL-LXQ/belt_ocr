<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from 'vue'
import {
  Save,
  Check,
  RotateCcw,
  ShieldCheck,
  LockKeyhole,
  ChevronDown,
  Camera,
  Cable,
  Activity,
  Clock3,
  Layers,
  Database,
  HardDriveDownload,
  LoaderCircle,
  type LucideIcon,
} from 'lucide-vue-next'
import { api, ApiError, errorText } from '../lib/api'
import type { Configuration, Machine } from '../lib/types'
import { runtime } from '../composables/useRuntime'
import AppDialog from '../components/AppDialog.vue'
import StatePanel from '../components/StatePanel.vue'
interface ConfigField {
  key: string
  label: string
  unit?: string
  nullable?: boolean
  type: 'number' | 'text'
}
const groups: { name: string; icon: LucideIcon; tone: string; fields: ConfigField[] }[] = [
  {
    name: '相机采集',
    icon: Camera,
    tone: 'blue',
    fields: [
      {
        key: 'camera_exposure_time_us',
        label: '曝光时间',
        unit: 'μs',
        nullable: true,
        type: 'number',
      },
      { key: 'camera_gain', label: '增益', nullable: true, type: 'number' },
    ],
  },
  {
    name: 'IO 通信',
    icon: Cable,
    tone: 'green',
    fields: [
      { key: 'modbus_serial_port', label: '串口', type: 'text' },
      { key: 'modbus_baudrate', label: '波特率', type: 'number', unit: 'bps' },
      { key: 'modbus_unit_id', label: '设备地址', type: 'number' },
    ],
  },
  {
    name: '频率采集',
    icon: Activity,
    tone: 'purple',
    fields: [
      { key: 'minimum_frequency_hz', label: '有效频率下限', type: 'number', unit: 'Hz' },
      { key: 'maximum_frequency_hz', label: '有效频率上限', type: 'number', unit: 'Hz' },
    ],
  },
  {
    name: '识别与周期',
    icon: Clock3,
    tone: 'orange',
    fields: [
      { key: 'ocr_lock_wait_timeout_ms', label: 'OCR 锁等待期限', type: 'number', unit: 'ms' },
      { key: 'ocr_result_timeout_ms', label: 'OCR 处理期限', type: 'number', unit: 'ms' },
      { key: 'max_cycle_open_ms', label: '测量周期期限', type: 'number', unit: 'ms' },
    ],
  },
]
// 数据管理卡片只展示固定示例，不加入可编辑配置。
const previewGroups = [
  {
    name: '数据分表',
    icon: Database,
    tone: 'purple',
    fields: [
      { id: 'preview-partition-period', label: '分表周期', value: '每 1 个月' },
      { id: 'preview-partition-start', label: '生效日期', value: '2026-10-01' },
      { id: 'preview-partition-next', label: '下次切换', value: '2026-11-01' },
    ],
  },
  {
    name: '数据备份',
    icon: HardDriveDownload,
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
const editable = new Set([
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
const pendingOperation = ref<'save' | 'validate' | null>(null)
const saving = computed(() => pendingOperation.value !== null)
const error = ref('')
const fieldError = ref('')
const message = ref('')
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
  invalidFields.value = invalidFields.value.filter(
    (item) => item.field !== field.key || !Number.isFinite(numeric),
  )
  message.value = ''
}
/**
 * 更新 DI 草稿并保留清空或异常输入给后端校验。
 * Args: id: 机器编号；value: 输入文字。
 * Returns: 无；草稿通道更新，未保存文件。
 */
function updateChannel(id: string, value: string) {
  const updated = { ...channels.value }
  const numeric = Number(value)
  updated[id] = value === '' ? null : Number.isFinite(numeric) ? numeric : value
  invalidFields.value = invalidFields.value.filter(
    (item) => item.field !== `io_machine_channels.${id}` || !Number.isFinite(numeric),
  )
  draft.value.io_machine_channels = updated
  message.value = ''
}
/**
 * 向后端校验或带版本保存可编辑配置。
 * Args: save: true 保存，false 仅校验。
 * Returns: Promise<void>；显示成功、字段错误或版本冲突。
 */
async function submit(save: boolean) {
  // 禁止重复操作，并清除上次字段错误和提示。
  if (saving.value) return
  pendingOperation.value = save ? 'save' : 'validate'
  error.value = ''
  fieldError.value = ''
  message.value = ''
  try {
    // 校验时只发送草稿，保存时同时发送读取到的版本。
    const result = await api<{ settings: Configuration; revision?: string }>(
      save ? '/configuration' : '/configuration/validate',
      {
        method: save ? 'PUT' : 'POST',
        body: JSON.stringify({
          settings: draft.value,
          ...(save ? { revision: revision.value } : {}),
        }),
      },
    )
    if (save) {
      // 用已保存配置重新建立草稿和修改比较内容。
      settings.value = result.settings
      revision.value = result.revision || revision.value
      draft.value = structuredClone(
        Object.fromEntries(Object.entries(result.settings).filter(([key]) => editable.has(key))),
      )
      baseline.value = JSON.stringify(draft.value)
      message.value = '配置已保存，下次启动监测时生效。'
    } else message.value = '配置校验通过，尚未写入文件。'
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
    <div class="page-intro">
      <p class="page-description">统一管理现场采集参数。修改先保留为草稿，校验通过后再保存。</p>
    </div>
    <div v-if="locked" class="notice warning">
      监测运行期间不能保存配置。请先停止监测，已有草稿会保留。
    </div>
    <StatePanel
      v-if="loading || !initialized"
      :loading="loading"
      :error="error"
      @retry="load"
    /><template v-if="initialized && !loading"
      ><div v-if="invalidFields.length" class="notice warning" role="alert">
        <span
          >配置包含需要修正的非有限数值：<span v-for="item in invalidFields" :key="item.field"
            >{{ item.field }} = {{ item.raw_value }}（{{ item.message }}）。</span
          ></span
        >
      </div>
      <form class="configuration-panel" :aria-busy="saving" @submit.prevent="submit(true)">
        <fieldset :disabled="saving" class="form-fieldset">
          <div class="configuration-sections">
            <section
              v-for="group in groups"
              :key="group.name"
              class="panel configuration-section parameter-card"
              :aria-label="group.name"
            >
              <div class="configuration-heading">
                <span class="config-icon" :class="`config-icon-${group.tone}`" aria-hidden="true">
                  <component :is="group.icon" :size="19" />
                </span>
                <h2>{{ group.name }}</h2>
              </div>
              <div class="form-grid">
                <label
                  v-for="field in group.fields"
                  :key="field.key"
                  class="field-label"
                  :for="field.key"
                  ><span class="field-name">{{ field.label }}</span
                  ><span class="input-unit" :class="{ 'has-unit': field.unit }"
                    ><input
                      :id="field.key"
                      :type="
                        invalidFields.some((item) => item.field === field.key) ? 'text' : field.type
                      "
                      :value="draft[field.key] ?? ''"
                      :step="field.type === 'number' ? 'any' : undefined"
                      :placeholder="field.nullable ? '沿用设备设置' : ''"
                      :aria-invalid="
                        fieldError === field.key ||
                        invalidFields.some((item) => item.field === field.key)
                      "
                      @input="updateField(field, ($event.target as HTMLInputElement).value)"
                    /><span v-if="field.unit">{{ field.unit }}</span></span
                  ></label
                >
              </div>
            </section>
            <section
              v-for="group in previewGroups"
              :key="group.name"
              class="panel configuration-section parameter-card configuration-preview"
              :aria-label="group.name"
            >
              <div class="configuration-heading">
                <span class="config-icon" :class="`config-icon-${group.tone}`" aria-hidden="true">
                  <component :is="group.icon" :size="19" />
                </span>
                <h2>{{ group.name }}</h2>
              </div>
              <div class="form-grid">
                <label
                  v-for="field in group.fields"
                  :key="field.id"
                  class="field-label"
                  :for="field.id"
                  ><span class="field-name">{{ field.label }}</span
                  ><span class="input-unit"
                    ><input :id="field.id" type="text" :value="field.value" readonly /></span
                ></label>
                <div v-if="group.action" class="preview-actions">
                  <button class="button secondary" type="button">{{ group.action }}</button>
                </div>
              </div>
            </section>
            <section
              class="panel configuration-section configuration-channels"
              aria-labelledby="configuration-channels-title"
            >
              <div class="configuration-heading">
                <span class="config-icon config-icon-blue" aria-hidden="true">
                  <Layers :size="19" />
                </span>
                <h2 id="configuration-channels-title">机器与 DI 通道</h2>
              </div>
              <div v-if="!channelIds.length" class="muted">添加机器后，可在此配置 DI 通道。</div>
              <div v-else class="channel-list">
                <label v-for="id in channelIds" :key="id" class="channel-row"
                  ><span class="channel-identity" :title="`机器 ${id}`">{{
                    machines.find((machine) => String(machine.id) === id)?.machine_name ||
                    `保留绑定 · 机器 ${id}`
                  }}</span
                  ><span class="input-unit has-unit"
                    ><input
                      :type="
                        invalidFields.some((item) => item.field === `io_machine_channels.${id}`)
                          ? 'text'
                          : 'number'
                      "
                      step="1"
                      :value="channels[id] ?? ''"
                      :aria-label="`机器 ${id} DI 通道`"
                      :aria-invalid="
                        fieldError === `io_machine_channels.${id}` ||
                        invalidFields.some((item) => item.field === `io_machine_channels.${id}`)
                      "
                      placeholder="未绑定"
                      @input="updateChannel(id, ($event.target as HTMLInputElement).value)"
                    /><span>DI</span></span
                  ></label
                >
              </div>
            </section>
            <details class="panel readonly-section">
              <summary>
                <span><LockKeyhole :size="17" />只读运行参数</span><ChevronDown :size="17" />
              </summary>
              <dl class="readonly-list">
                <div v-for="[key, value] in readonlyFields" :key="key">
                  <dt class="mono">{{ key }}</dt>
                  <dd class="mono">
                    {{
                      value === null
                        ? '未设置'
                        : typeof value === 'object'
                          ? JSON.stringify(value)
                          : String(value)
                    }}
                  </dd>
                </div>
              </dl>
            </details>
          </div>
          <div class="configuration-footer">
            <div class="configuration-messages">
              <span v-if="dirty" class="badge pending">有未保存修改</span
              ><span v-else class="badge normal"><Check :size="13" />已与配置同步</span>
              <p v-if="error" class="inline-error" role="alert">{{ error }}</p>
              <p v-if="conflict" class="muted">
                草稿仍保留。请重新读取最新配置，再检查并应用需要的修改。
              </p>
              <p v-if="message" class="save-message" role="status">
                <Check :size="16" />{{ message }}
              </p>
            </div>
            <div class="inline-actions">
              <button class="button ghost" type="button" :disabled="saving" @click="requestReload">
                <RotateCcw :size="15" />重新读取</button
              ><button
                class="button secondary"
                :class="{ 'operation-pending': pendingOperation === 'validate' }"
                :aria-busy="pendingOperation === 'validate'"
                type="button"
                :disabled="saving"
                @click="submit(false)"
              >
                <LoaderCircle
                  v-if="pendingOperation === 'validate'"
                  class="operation-spinner"
                  :size="16"
                  aria-hidden="true"
                /><ShieldCheck v-else :size="16" />{{
                  pendingOperation === 'validate' ? '正在校验' : '校验配置'
                }}</button
              ><button
                class="button primary"
                :class="{ 'operation-pending': pendingOperation === 'save' }"
                :aria-busy="pendingOperation === 'save'"
                type="submit"
                :disabled="saving || locked || conflict || !dirty"
              >
                <LoaderCircle
                  v-if="pendingOperation === 'save'"
                  class="operation-spinner"
                  :size="16"
                  aria-hidden="true"
                /><Save v-else :size="16" />{{
                  pendingOperation === 'save' ? '正在保存' : '保存配置'
                }}
              </button>
            </div>
          </div>
        </fieldset>
      </form></template
    ><AppDialog
      :open="reloadDialog"
      title="重新读取并放弃草稿？"
      description="当前未保存的修改将被最新已保存配置替换。"
      @update:open="reloadDialog = $event"
      ><div class="dialog-actions">
        <button class="button secondary" @click="reloadDialog = false">保留草稿</button
        ><button
          class="button danger"
          @click="
            ($event) => {
              reloadDialog = false
              load()
            }
          "
        >
          放弃草稿并读取
        </button>
      </div></AppDialog
    >
  </div>
</template>

<style scoped>
.configuration-page {
  width: 100%;
  align-self: flex-start;
  gap: 16px;
  container-type: inline-size;
}
.configuration-panel {
  min-width: 0;
}
.configuration-sections {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: stretch;
  gap: 16px;
}
.configuration-section,
.readonly-section {
  min-width: 0;
  border-color: #e2e8f0;
  border-radius: 12px;
  box-shadow: 0 2px 6px #20365103;
}
.configuration-section {
  padding: 18px;
}
.configuration-channels,
.readonly-section {
  grid-column: 1 / -1;
}
.configuration-heading {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 0 0 16px;
}
.configuration-heading h2 {
  margin: 0;
  color: #344151;
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
}
.config-icon {
  width: 32px;
  height: 32px;
  border-radius: 9px;
}
.config-icon-blue {
  color: #376dca;
  background: #edf3ff;
}
.config-icon-green {
  color: #208266;
  background: #eaf7f1;
}
.config-icon-purple {
  color: #7854bb;
  background: #f2edfc;
}
.config-icon-orange {
  color: #b57132;
  background: #fff3e8;
}
.configuration-section .form-grid,
.channel-list {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  gap: 10px 16px;
}
.configuration-section .field-label,
.preview-actions,
.channel-row {
  display: grid;
  grid-template-columns: 112px minmax(0, 200px);
  min-width: 0;
  align-items: start;
  justify-content: start;
  gap: 0 8px;
  color: #4d5c6d;
  font-size: 12px;
  line-height: 1.5;
}
.configuration-section .field-label {
  grid-column: auto;
}
.preview-actions .button {
  grid-column: 2;
  justify-self: start;
}
.field-name,
.channel-identity {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  min-height: 40px;
  min-width: 0;
  text-align: right;
  overflow-wrap: anywhere;
}
.configuration-section input {
  min-width: 0;
  height: 40px;
  min-height: 40px;
  border-radius: 8px;
}
.configuration-section input:hover:not(:disabled):not(:focus):not([aria-invalid='true']) {
  border-color: #b6c6dc;
}
.configuration-section .input-unit {
  min-width: 0;
  width: 100%;
}
.configuration-section .input-unit input {
  padding-right: 10px;
  font-variant-numeric: tabular-nums;
}
.configuration-section .has-unit input {
  padding-right: 44px;
}
.configuration-section .input-unit > span {
  font-size: 11px;
}
.readonly-section {
  padding: 0;
}
.readonly-section summary {
  gap: 16px;
  padding: 15px 18px;
  border-radius: 11px;
  color: #4d5c6d;
  font-size: 12px;
  transition: background-color var(--motion-state) var(--motion-ease);
}
.readonly-section summary:hover {
  background: #f8fafc;
}
.readonly-section summary > svg {
  flex: none;
  transition: transform var(--motion-state) var(--motion-ease);
}
.readonly-section[open] summary > svg {
  transform: rotate(180deg);
}
/* 支持原生折叠插值的浏览器平滑展开，其他浏览器保持原生即时开合。 */
@supports (interpolate-size: allow-keywords) {
  .readonly-section::details-content {
    interpolate-size: allow-keywords;
    block-size: 0;
    overflow: clip;
    transition:
      block-size var(--motion-state) var(--motion-ease),
      content-visibility var(--motion-state) allow-discrete;
  }
  .readonly-section[open]::details-content {
    block-size: auto;
  }
}
.readonly-list {
  grid-template-columns: minmax(0, 1fr);
  gap: 16px 32px;
  margin: 0 18px 18px;
  padding-top: 16px;
  border-top: 1px solid #edf0f4;
}
.readonly-list dt,
.readonly-list dd {
  font-size: 11px;
}
.configuration-footer {
  position: static;
  flex-wrap: wrap;
  gap: 16px 24px;
  margin-top: 16px;
  padding: 16px 18px;
  border: 1px solid #e2e8f0;
  border-radius: 12px;
  background: #fff;
  backdrop-filter: none;
  box-shadow: none;
}
.configuration-messages {
  display: flex;
  flex: 1 1 240px;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  min-width: 0;
  overflow-wrap: anywhere;
}
.configuration-messages .muted,
.save-message {
  font-size: 12px;
}
.save-message {
  align-items: flex-start;
  line-height: 1.6;
}
.save-message svg {
  flex: none;
  margin-top: 2px;
}
.configuration-footer .inline-actions {
  width: auto;
  flex-wrap: wrap;
  gap: 8px;
}
.configuration-footer .button {
  flex: none;
  min-height: 40px;
  padding: 9px 14px;
  font-size: 12px;
}
@container (min-width: 736px) {
  .configuration-sections,
  .readonly-list {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .channel-list {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    column-gap: 54px;
  }
}
@container (min-width: 1112px) {
  .configuration-sections {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
  .channel-list {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}
@container (max-width: 520px) {
  .configuration-footer .inline-actions {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    width: 100%;
  }
  .configuration-footer .button {
    min-height: 44px;
  }
  .configuration-footer .button.primary {
    grid-column: 1 / -1;
  }
}
@container (max-width: 360px) {
  .configuration-section {
    padding: 14px;
  }
  .configuration-section .field-label,
  .preview-actions,
  .channel-row {
    grid-template-columns: 104px minmax(0, 200px);
  }
}
@media (prefers-reduced-motion: reduce) {
  .readonly-section summary,
  .readonly-section summary > svg,
  .readonly-section::details-content {
    transition: none;
  }
}
</style>
