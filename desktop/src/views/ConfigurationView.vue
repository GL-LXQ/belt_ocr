<script setup lang="ts">
import { computed, onActivated, onBeforeUnmount, onDeactivated, onMounted, ref } from 'vue'
import { Save, Check, RotateCcw, ShieldCheck, LockKeyhole, ChevronDown } from 'lucide-vue-next'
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
  type: 'number' | 'text' | 'boolean' | 'select'
  options?: string[]
  hint?: string
}
const groups: { name: string; description: string; fields: ConfigField[] }[] = [
  {
    name: '相机采集',
    description: '相机打开时写入的公共参数。留空沿用设备设置，线路预设以现场 MVS 支持为准。',
    fields: [
      {
        key: 'camera_exposure_time_us',
        label: '曝光时间',
        unit: 'μs',
        nullable: true,
        type: 'number',
      },
      { key: 'camera_gain', label: '增益', nullable: true, type: 'number' },
      {
        key: 'camera_line_selector',
        label: '线路选择器',
        nullable: true,
        type: 'select',
        options: ['Line2'],
        hint: '以设备实际可用值为准，其他线路请选择自定义。',
      },
      {
        key: 'camera_line_mode',
        label: '线路模式',
        nullable: true,
        type: 'select',
        options: ['Strobe'],
        hint: '其他线路模式请选择自定义，并填写现场 MVS 中的值。',
      },
      {
        key: 'camera_line_source',
        label: '线路信号源',
        nullable: true,
        type: 'select',
        options: ['ExposureStartActive'],
        hint: '其他线路信号源请选择自定义，并填写现场 MVS 中的值。',
      },
      { key: 'camera_strobe_enabled', label: '频闪输出', nullable: true, type: 'boolean' },
    ],
  },
  {
    name: 'IO 通信',
    description: 'Modbus RTU 串口连接与设备地址。',
    fields: [
      { key: 'modbus_serial_port', label: '串口', type: 'text' },
      { key: 'modbus_baudrate', label: '波特率', type: 'number', unit: 'bps' },
      { key: 'modbus_unit_id', label: '设备地址', type: 'number' },
    ],
  },
  {
    name: '频率采集',
    description: '有效频率范围由后端校验和执行。',
    fields: [
      { key: 'minimum_frequency_hz', label: '有效频率下限', type: 'number', unit: 'Hz' },
      { key: 'maximum_frequency_hz', label: '有效频率上限', type: 'number', unit: 'Hz' },
    ],
  },
  {
    name: '识别与周期',
    description: '共享识别资源等待、处理和测量周期的时间限制。',
    fields: [
      { key: 'ocr_lock_wait_timeout_ms', label: 'OCR 锁等待期限', type: 'number', unit: 'ms' },
      { key: 'ocr_result_timeout_ms', label: 'OCR 处理期限', type: 'number', unit: 'ms' },
      { key: 'max_cycle_open_ms', label: '测量周期期限', type: 'number', unit: 'ms' },
    ],
  },
]
const editable = new Set([
  ...groups.flatMap((group) => group.fields.map((field) => field.key)),
  'io_machine_channels',
])
const settings = ref<Configuration>({})
const draft = ref<Configuration>({})
const customFields = ref(new Set<string>())
const revision = ref('')
const baseline = ref('')
const machines = ref<Machine[]>([])
const invalidFields = ref<{ field: string; raw_value: string; message: string }[]>([])
const loading = ref(false)
const saving = ref(false)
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
/** 只将允许编辑的字段保存在草稿中。Args: 无。Returns: 无。 */
async function load() {
  loadController?.abort()
  loadController = new AbortController()
  const current = ++loadGeneration
  const signal = loadController.signal
  loading.value = true
  error.value = ''
  fieldError.value = ''
  message.value = ''
  try {
    const [configuration, list] = await Promise.all([
      api<{
        settings: Configuration
        revision: string
        invalid_fields?: { field: string; raw_value: string; message: string }[]
      }>('/configuration', { signal }),
      api<{ machines: Machine[] }>('/machines', { signal }),
    ])
    if (current !== loadGeneration) return
    invalidFields.value = configuration.invalid_fields || []
    settings.value = configuration.settings
    revision.value = configuration.revision
    machines.value = list.machines
    draft.value = structuredClone(
      Object.fromEntries(
        Object.entries(configuration.settings).filter(([key]) => editable.has(key)),
      ),
    )
    baseline.value = JSON.stringify(draft.value)
    customFields.value.clear()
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
 * 根据草稿值选择预设、沿用设备或自定义入口。
 * Args:
 *   field: 当前枚举字段及其项目预设。
 * Returns:
 *   'custom' // 自定义值或正在编辑自定义值
 *   'Line2' // 草稿匹配的项目预设示例
 *   '' // 沿用设备设置
 */
function getFieldOption(field: ConfigField) {
  const value = draft.value[field.key]
  if (
    customFields.value.has(field.key) ||
    (value != null && !field.options?.includes(String(value)))
  ) {
    return 'custom'
  }
  return value == null ? '' : String(value)
}
/**
 * 切换枚举入口，并只把实际设备值写入草稿。
 * Args:
 *   field: 当前枚举字段。
 *   option: 选中的项目预设、空值或自定义入口。
 * Returns:
 *   undefined // 自定义入口保留原值，其他选项更新对应草稿
 */
function updateFieldOption(field: ConfigField, option: string) {
  if (option === 'custom') {
    customFields.value.add(field.key)
    return
  }
  customFields.value.delete(field.key)
  updateField(field, option)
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
  if (saving.value) return
  saving.value = true
  error.value = ''
  fieldError.value = ''
  message.value = ''
  try {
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
      settings.value = result.settings
      revision.value = result.revision || revision.value
      draft.value = structuredClone(
        Object.fromEntries(Object.entries(result.settings).filter(([key]) => editable.has(key))),
      )
      baseline.value = JSON.stringify(draft.value)
      customFields.value.clear()
      message.value = '配置已保存，下次启动监测时生效。'
    } else message.value = '配置校验通过，尚未写入文件。'
  } catch (failure) {
    error.value = errorText(failure)
    fieldError.value = failure instanceof ApiError ? failure.field || '' : ''
    conflict.value = failure instanceof ApiError && failure.status === 409
  } finally {
    saving.value = false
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
      <form class="panel configuration-panel" @submit.prevent="submit(true)">
        <fieldset :disabled="saving" class="form-fieldset">
          <div class="configuration-sections">
            <section
              v-for="group in groups"
              :key="group.name"
              class="configuration-section"
              :aria-label="group.name"
            >
              <div class="configuration-heading">
                <h2>{{ group.name }}</h2>
                <p>{{ group.description }}</p>
              </div>
              <div class="form-grid">
                <label
                  v-for="field in group.fields"
                  :key="field.key"
                  class="field-label"
                  :for="field.key"
                  ><span class="field-name">{{ field.label }}</span
                  ><span class="input-unit" :class="{ 'has-unit': field.unit }"
                    ><select
                      v-if="field.type === 'select'"
                      :id="field.key"
                      :aria-describedby="`${field.key}-hint`"
                      :value="getFieldOption(field)"
                      :title="draft[field.key] == null ? '沿用设备设置' : String(draft[field.key])"
                      :aria-invalid="fieldError === field.key"
                      @change="updateFieldOption(field, ($event.target as HTMLSelectElement).value)"
                    >
                      <option value="">沿用设备设置</option>
                      <option v-for="option in field.options" :key="option" :value="option">
                        {{ option }}（项目预设）
                      </option>
                      <option value="custom">自定义（按设备填写）</option></select
                    ><select
                      v-else-if="field.type === 'boolean'"
                      :id="field.key"
                      :aria-describedby="field.hint ? `${field.key}-hint` : undefined"
                      :value="draft[field.key] === null ? '' : String(draft[field.key])"
                      :aria-invalid="
                        fieldError === field.key ||
                        invalidFields.some((item) => item.field === field.key)
                      "
                      @change="
                        draft[field.key] =
                          ($event.target as HTMLSelectElement).value === ''
                            ? null
                            : ($event.target as HTMLSelectElement).value === 'true'
                      "
                    >
                      <option value="">沿用设备设置</option>
                      <option value="true">开启</option>
                      <option value="false">关闭</option></select
                    ><input
                      v-else
                      :id="field.key"
                      :aria-describedby="field.hint ? `${field.key}-hint` : undefined"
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
                  ><input
                    v-if="field.type === 'select' && getFieldOption(field) === 'custom'"
                    :id="`${field.key}-custom`"
                    type="text"
                    :aria-label="`${field.label}自定义值`"
                    :aria-describedby="`${field.key}-hint`"
                    :aria-invalid="fieldError === field.key"
                    :value="draft[field.key] ?? ''"
                    placeholder="填写现场 MVS 中的值；留空沿用设备设置"
                    @input="
                      (event: Event) => {
                        customFields.add(field.key)
                        updateField(field, (event.target as HTMLInputElement).value)
                      }
                    "
                  /><small v-if="field.hint" :id="`${field.key}-hint`">{{
                    field.hint
                  }}</small></label
                >
              </div>
            </section>
            <section class="configuration-section" aria-labelledby="configuration-channels-title">
              <div class="configuration-heading">
                <h2 id="configuration-channels-title">机器与 DI 通道</h2>
                <p>绑定实际机器编号与数字输入通道，由服务端检查冲突和缺失。</p>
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
                      :aria-invalid="fieldError === `io_machine_channels.${id}`"
                      placeholder="未绑定"
                      @input="updateChannel(id, ($event.target as HTMLInputElement).value)"
                    /><span>DI</span></span
                  ></label
                >
              </div>
            </section>
            <details class="readonly-section">
              <summary>
                <span><LockKeyhole :size="17" />只读运行参数</span><ChevronDown :size="17" />
              </summary>
              <p class="muted">以下配置由部署环境管理，本页不会写入这些字段。</p>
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
                type="button"
                :disabled="saving"
                @click="submit(false)"
              >
                <ShieldCheck :size="16" />校验配置</button
              ><button
                class="button primary"
                type="submit"
                :disabled="saving || locked || conflict || !dirty"
              >
                <Save :size="16" />{{ saving ? '正在处理' : '保存配置' }}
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
  max-width: 1120px;
  align-self: flex-start;
  gap: 16px;
  container-type: inline-size;
}
.configuration-panel {
  min-width: 0;
  border-radius: 12px;
  box-shadow: none;
}
.configuration-sections {
  grid-template-columns: minmax(0, 1fr);
  gap: 0;
}
.configuration-section {
  min-width: 0;
  padding: 22px 24px;
}
.configuration-section + .configuration-section,
.readonly-section {
  border-top: 1px solid #edf0f4;
}
.configuration-heading {
  display: block;
  margin: 0 0 16px;
}
.configuration-heading h2 {
  margin: 0 0 5px;
  color: #344151;
  font-size: 14px;
  line-height: 1.5;
}
.configuration-heading p {
  font-size: 11px;
  line-height: 1.7;
}
.configuration-section .form-grid,
.channel-list {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 372px));
  align-items: start;
  gap: 16px 32px;
}
.configuration-section .field-label,
.channel-row {
  display: grid;
  grid-template-columns: 136px minmax(0, 220px);
  min-width: 0;
  align-items: start;
  column-gap: 16px;
  color: #4d5c6d;
  line-height: 1.5;
}
.configuration-section .field-label {
  grid-column: auto;
  row-gap: 7px;
}
.field-name,
.channel-identity {
  display: flex;
  align-items: center;
  min-height: 40px;
  min-width: 0;
  overflow-wrap: anywhere;
}
.configuration-section input,
.configuration-section select {
  min-width: 0;
  height: 40px;
  min-height: 40px;
}
.configuration-section .input-unit {
  min-width: 0;
}
.configuration-section .input-unit input {
  padding-right: 12px;
  font-variant-numeric: tabular-nums;
}
.configuration-section .has-unit input {
  padding-right: 44px;
}
.configuration-section .input-unit > span {
  font-size: 11px;
}
.configuration-section .field-label > input,
.configuration-section .field-label > small {
  grid-column: 2;
}
.configuration-section .field-label small {
  font-size: 11px;
  line-height: 1.6;
}
.channel-row {
  justify-content: start;
}
.channel-row .input-unit {
  width: 100%;
}
.readonly-section {
  min-width: 0;
  padding: 20px 24px;
}
.readonly-section summary {
  gap: 16px;
  color: #4d5c6d;
  font-size: 12px;
}
.readonly-section summary > svg {
  flex: none;
}
.readonly-section[open] summary > svg {
  transform: rotate(180deg);
}
.readonly-section > p {
  margin: 18px 0 14px;
  font-size: 11px;
}
.readonly-list {
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px 32px;
  margin: 0;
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
  margin-top: 0;
  padding: 18px 24px;
  border: 0;
  border-top: 1px solid #e7ebf0;
  border-radius: 0 0 12px 12px;
  background: #fafbfd;
  backdrop-filter: none;
  box-shadow: none;
}
.configuration-messages {
  display: flex;
  flex: 1 1 240px;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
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
@container (max-width: 820px) {
  .configuration-section .form-grid,
  .channel-list {
    grid-template-columns: minmax(0, 372px);
  }
}
@container (max-width: 520px) {
  .configuration-section,
  .readonly-section {
    padding: 20px;
  }
  .configuration-section .form-grid,
  .channel-list,
  .readonly-list {
    grid-template-columns: minmax(0, 1fr);
  }
  .configuration-section .field-label,
  .channel-row {
    grid-template-columns: minmax(0, 1fr);
    row-gap: 7px;
  }
  .field-name,
  .channel-identity {
    min-height: 0;
  }
  .configuration-section .field-label > input,
  .configuration-section .field-label > small {
    grid-column: 1;
  }
  .configuration-footer {
    padding: 18px 20px;
  }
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
</style>
