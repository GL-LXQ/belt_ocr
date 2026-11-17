<script setup lang="ts">
import {
  computed,
  nextTick,
  onActivated,
  onDeactivated,
  onMounted,
  reactive,
  ref,
  watch,
} from 'vue'
import type { DropdownInstance } from 'element-plus'
import { Plus, EditPen, Delete, ArrowDown } from '@element-plus/icons-vue'
import { api, ApiError, errorText } from '../lib/api'
import type {
  CaptureScheduleDraft,
  CaptureScheduleStep,
  Configuration,
  Machine,
  MachineRegion,
} from '../lib/types'
import { formatDate } from '../lib/format'
import { useRequest } from '../composables/useRequest'
import { runtime } from '../composables/useRuntime'
import StatePanel from '../components/StatePanel.vue'
import CaptureScheduleEditor from '../components/CaptureScheduleEditor.vue'
const request = useRequest<{ machines: Machine[] }>()
const { data, loading, error } = request
const editor = ref(false)
const editingId = ref<number | null>(null)
const saving = ref(false)
const formError = ref('')
const errorField = ref('')
const notice = ref('')
const enabledMenuId = ref<number | null>(null)
const menusActive = ref(true)
const enabledDropdowns = new Map<number, DropdownInstance>()

/**
 * 关闭键盘操作的菜单，并将焦点恢复到对应机器的按钮。
 * Args: machineId: 当前菜单所属机器编号。
 * Returns: undefined // 菜单关闭并恢复按钮焦点
 */
function closeEnabledMenu(machineId: number) {
  const dropdown = enabledDropdowns.get(machineId)
  if (!dropdown) return
  const trigger = (dropdown.$el as HTMLElement).querySelector('button')
  dropdown.handleClose()
  trigger?.focus()
}

// 关闭当前操作之外的菜单，并在离页或刷新时收起浮层。
watch(enabledMenuId, (machineId) => {
  for (const [dropdownMachineId, dropdown] of enabledDropdowns) {
    if (dropdownMachineId !== machineId) dropdown.handleClose()
  }
})
const enabledSavingId = ref<number | null>(null)
const enabledError = ref('')
const deleting = ref<Machine | null>(null)
const defaultsLoading = ref(false)
const defaultsError = ref('')
const defaultsRequest = useRequest<MachineRegion>()
const captureSettingsRequest = useRequest<{ settings: Configuration }>()
const captureTimeoutMs = ref<number | null>(null)
const regionFields = [
  { key: 'roi_x', label: 'X', minimum: 0 },
  { key: 'roi_y', label: 'Y', minimum: 0 },
  { key: 'roi_width', label: '宽度', minimum: 1 },
  { key: 'roi_height', label: '高度', minimum: 1 },
] as const
type MachineDraft = Omit<
  Machine,
  'id' | 'created_at' | 'updated_at' | 'schedule' | keyof MachineRegion
> & {
  [Key in keyof MachineRegion]: number | null
} & {
  schedule: CaptureScheduleDraft[]
}
const drafts = reactive<Record<string, MachineDraft>>({
  new: {
    machine_name: '',
    camera_serial: '',
    frequency_meter_serial: '',
    enabled: true,
    remark: '',
    roi_x: null,
    roi_y: null,
    roi_width: null,
    roi_height: null,
    schedule: [{ after_ms: 0, fps: '' }],
  },
})
const draft = computed(() => drafts[String(editingId.value ?? 'new')])
const locked = computed(() => Boolean(runtime.value?.running))
const editingMachine = computed(() =>
  data.value?.machines.find((machine) => machine.id === editingId.value),
)
/**
 * 将机器记录的 UTC 时间转换为本地显示文字。
 * Args: value: 后端 UTC 时间或空值。
 * Returns: "2026/10/04 10:00:00"；空值返回 "—"。
 */
function formatMachineDate(value: string | undefined) {
  return formatDate(value ? `${value.replace(' ', 'T')}Z` : undefined)
}

/** 将各档时间和帧率整理为机器列表摘要。 */
function formatCaptureSchedule(schedule: CaptureScheduleStep[]) {
  return schedule.length
    ? `${schedule.map((step) => `${step.after_ms}ms: ${step.fps}`).join(' → ')} FPS`
    : '未配置'
}
/**
 * 刷新机器列表并保留编辑草稿。
 * Args: 无。
 * Returns: Promise<void>；列表或错误写入请求状态。
 */
async function load() {
  enabledMenuId.value = null
  await request.run((signal) => api('/machines', { signal }))
}
/**
 * 切换已保存机器的启用状态并同步草稿和列表。
 * Args: machine: 列表中的已保存机器配置。
 * Returns: Promise<void>；成功刷新列表，失败保留原状态并显示错误。
 */
async function toggleMachineEnabled(machine: Machine) {
  if (locked.value || saving.value) return
  // 关闭菜单并准备本次保存状态。
  enabledMenuId.value = null
  saving.value = true
  enabledSavingId.value = machine.id
  enabledError.value = ''
  notice.value = ''
  const enabled = !machine.enabled
  try {
    // 提交已保存的配置，只切换启用字段。
    await api(`/machines/${machine.id}`, {
      method: 'PUT',
      body: JSON.stringify({
        machine_name: machine.machine_name,
        camera_serial: machine.camera_serial,
        frequency_meter_serial: machine.frequency_meter_serial,
        enabled,
        remark: machine.remark,
      }),
    })

    // 同步草稿中的启用字段并刷新列表。
    const existingDraft = drafts[String(machine.id)]
    if (existingDraft) existingDraft.enabled = enabled
    notice.value = `${machine.machine_name}已${enabled ? '启用' : '停用'}，配置在下次启动监测时生效。`
    await load()
  } catch (failure) {
    enabledError.value = `${machine.machine_name}的启用状态未保存：${errorText(failure)}`
  } finally {
    enabledSavingId.value = null
    saving.value = false
  }
}
/**
 * 打开所选机器的现有草稿或新建表单。
 * Args: machine: 已选机器，省略表示新建。
 * Returns: 无；editor 打开并保留该机器的草稿。
 */
async function editMachine(machine?: Machine) {
  // 选择已有草稿，首次编辑时从已保存记录复制。
  if (saving.value || locked.value || defaultsLoading.value) return
  editingId.value = machine?.id ?? null
  const key = String(editingId.value ?? 'new')
  if (machine && !drafts[key])
    drafts[key] = {
      machine_name: machine.machine_name,
      camera_serial: machine.camera_serial,
      frequency_meter_serial: machine.frequency_meter_serial,
      enabled: machine.enabled,
      remark: machine.remark,
      roi_x: machine.roi_x,
      roi_y: machine.roi_y,
      roi_width: machine.roi_width,
      roi_height: machine.roi_height,
      schedule: machine.schedule.length
        ? machine.schedule.map((step) => ({ after_ms: step.after_ms, fps: step.fps }))
        : [{ after_ms: 0, fps: '' }],
    }
  // 清除上次错误并打开编辑表单。
  formError.value = ''
  errorField.value = ''
  defaultsError.value = ''
  editor.value = true

  // 读取本机时间表，新建草稿同时读取尚未填写的默认区域。
  await Promise.all([
    loadCaptureSettings(),
    !machine && regionFields.some((field) => drafts.new![field.key] === null)
      ? loadMachineDefaults()
      : Promise.resolve(),
  ])
}

/** 读取采集时限，时间表直接使用机器列表中的独立草稿。 */
async function loadCaptureSettings() {
  const configuration = await captureSettingsRequest.run(
    (signal) => api<{ settings: Configuration }>('/configuration', { signal }),
    true,
  )
  if (configuration) captureTimeoutMs.value = Number(configuration.settings.capture_timeout_ms)
}

/** 读取新建默认区域，失败时保留草稿并允许重试。 */
async function loadMachineDefaults() {
  if (defaultsLoading.value || locked.value) return
  defaultsLoading.value = true
  defaultsError.value = ''
  try {
    const region = await defaultsRequest.run((signal) =>
      api<MachineRegion>('/machines/defaults', { signal }),
    )
    if (region) {
      for (const field of regionFields) {
        if (drafts.new![field.key] === null) drafts.new![field.key] = region[field.key]
      }
    } else defaultsError.value = defaultsRequest.error.value || '无法读取默认识别区域。'
  } finally {
    defaultsLoading.value = false
  }
}
/** 校验完整拍摄时间表，失败时定位首个错误输入。 */
function validateMachineSchedule() {
  // 检查时间表的首档、时间顺序和帧率，并定位具体输入。
  const schedule = draft.value!.schedule
  let scheduleError = schedule.length ? '' : '请至少配置一档拍摄参数。'
  let scheduleField = 'schedule'
  for (const [index, step] of schedule.entries()) {
    const previous = schedule[index - 1]
    if (step.after_ms === '' || !Number.isSafeInteger(step.after_ms) || step.after_ms < 0)
      scheduleError = `第 ${index + 1} 档生效时间必须是非负整数毫秒。`
    else if (index === 0 && step.after_ms !== 0) scheduleError = '第一档生效时间必须是 0 毫秒。'
    else if (previous && step.after_ms <= Number(previous.after_ms))
      scheduleError = `第 ${index + 1} 档生效时间必须晚于上一档。`
    if (scheduleError) {
      scheduleField = `schedule.${index}.after_ms`
      break
    }
    if (step.fps === '' || !Number.isFinite(step.fps) || step.fps <= 0)
      scheduleError = `第 ${index + 1} 档帧率必须是大于零的有限数值。`
    else if (previous && step.fps < Number(previous.fps))
      scheduleError = `第 ${index + 1} 档帧率不能低于上一档。`
    if (scheduleError) {
      scheduleField = `schedule.${index}.fps`
      break
    }
  }
  if (scheduleError) {
    errorField.value = scheduleField
    formError.value = scheduleError
    document.getElementById(`machine-${scheduleField}`)?.focus()
    return false
  }
  return true
}

/**
 * 提交当前机器草稿并刷新列表。
 * Args: 无。
 * Returns: Promise<void>；成功关闭表单，失败保留草稿。
 */
async function saveMachine() {
  // 保存前检查完整的整数区域，并定位首个错误字段。
  if (
    saving.value ||
    locked.value ||
    defaultsLoading.value ||
    captureSettingsRequest.loading.value ||
    captureSettingsRequest.error.value
  )
    return
  for (const field of regionFields) {
    const value = draft.value![field.key]
    if (value === null || !Number.isSafeInteger(value) || value < field.minimum) {
      errorField.value = field.key
      formError.value = `${field.label}必须是${field.minimum === 0 ? '非负' : '正'}整数。`
      document.getElementById(`machine-${field.key}`)?.focus()
      return
    }
  }

  // 时间表校验通过后再提交整份配置。
  if (!validateMachineSchedule()) return

  // 记录本次编辑对象并禁用重复提交。
  const id = editingId.value
  saving.value = true
  notice.value = ''
  formError.value = ''
  errorField.value = ''
  try {
    // 根据是否已有机器编号，提交新增或修改请求。
    await api(id === null ? '/machines' : `/machines/${id}`, {
      method: id === null ? 'POST' : 'PUT',
      body: JSON.stringify(draft.value),
    })
    // 保存成功后删除旧草稿，新增表单恢复为空白。
    delete drafts[String(id ?? 'new')]
    if (id === null)
      drafts.new = {
        machine_name: '',
        camera_serial: '',
        frequency_meter_serial: '',
        enabled: true,
        remark: '',
        roi_x: null,
        roi_y: null,
        roi_width: null,
        roi_height: null,
        schedule: [{ after_ms: 0, fps: '' }],
      }
    // 关闭编辑器，显示保存结果并刷新列表。
    editor.value = false
    notice.value =
      id === null
        ? '机器已添加，请在系统配置中检查 DI 通道绑定。'
        : '机器配置已保存，下次启动监测时生效。'
    await load()
  } catch (failure) {
    // 保留未保存的草稿，并定位服务端返回的错误字段。
    formError.value = errorText(failure)
    errorField.value = failure instanceof ApiError ? failure.field || '' : ''
    await nextTick()
    document.getElementById(`machine-${errorField.value}`)?.focus()
  } finally {
    saving.value = false
  }
}
/**
 * 提交已确认机器的删除请求。
 * Args: 无。
 * Returns: Promise<void>；完成后刷新列表并显示结果。
 */
async function deleteMachine() {
  if (!deleting.value || saving.value) return
  const deletedId = deleting.value.id
  saving.value = true
  notice.value = ''
  formError.value = ''
  try {
    // 请求删除机器，成功后移除对应草稿和确认框。
    await api(`/machines/${deletedId}`, { method: 'DELETE' })
    delete drafts[String(deletedId)]
    if (deleting.value?.id === deletedId) deleting.value = null
    // 显示删除结果并重新读取机器列表。
    notice.value = '机器已移除，已保存的周期记录仍可查询。'
    await load()
  } catch (failure) {
    formError.value = errorText(failure)
  } finally {
    saving.value = false
  }
}
// 缓存离页时卸载菜单浮层并关闭业务弹窗。
onDeactivated(() => {
  menusActive.value = false
  enabledMenuId.value = null
  editor.value = false
  deleting.value = null
})
watch(locked, (isLocked) => {
  if (isLocked) enabledMenuId.value = null
})
let activated = false
onMounted(load)
// 返回缓存页面时恢复菜单入口并刷新机器列表。
onActivated(() => {
  menusActive.value = true
  if (activated) void load()
  activated = true
})
</script>
<template>
  <div class="page-stack table-page machines-page">
    <div class="page-intro">
      <ElButton type="primary" :icon="Plus" :disabled="locked || saving" @click="editMachine()"
        >添加机器</ElButton
      >
    </div>
    <ElAlert
      v-if="locked"
      type="warning"
      :closable="false"
      show-icon
      title="监测尚未完全停止，机器信息暂不可修改。"
    />
    <ElAlert
      v-if="notice"
      role="status"
      type="success"
      :closable="false"
      show-icon
      :title="notice"
    />
    <ElAlert v-if="enabledError" type="error" :closable="false" show-icon :title="enabledError" />
    <StatePanel
      :loading="loading"
      :error="error"
      :empty="Boolean(data && !data.machines.length)"
      title="开始连接你的设备"
      description="添加机器名称、相机序列号与频率仪序列号。"
      @retry="load"
    />
    <section
      v-if="data?.machines.length && !loading && !error"
      class="panel table-panel table-results machine-results"
      aria-label="机器列表"
    >
      <div class="table-heading">
        <span>{{ data.machines.length }} 台机器</span><span>设备配置在下次启动监测时生效</span>
      </div>
      <ElTable :data="data.machines" row-key="id" class="machine-table" aria-label="机器配置表">
        <ElTableColumn prop="id" label="ID" width="64" align="center" />
        <ElTableColumn prop="machine_name" label="机器名称" min-width="150" show-overflow-tooltip />
        <ElTableColumn
          prop="camera_serial"
          label="相机序列号"
          min-width="160"
          show-overflow-tooltip
        />
        <ElTableColumn
          prop="frequency_meter_serial"
          label="频率仪序列号"
          min-width="160"
          show-overflow-tooltip
        />
        <ElTableColumn label="识别区域" min-width="230">
          <template #default="{ row: machine }">
            ({{ machine.roi_x }}, {{ machine.roi_y }}) · {{ machine.roi_width }} ×
            {{ machine.roi_height }} px
          </template>
        </ElTableColumn>
        <ElTableColumn label="拍摄时间表" min-width="250" show-overflow-tooltip>
          <template #default="{ row: machine }">{{
            formatCaptureSchedule(machine.schedule)
          }}</template>
        </ElTableColumn>
        <ElTableColumn label="更新时间" min-width="180" class-name="machine-updated">
          <template #default="{ row: machine }">{{
            formatMachineDate(machine.updated_at)
          }}</template>
        </ElTableColumn>
        <ElTableColumn label="启用状态" width="130" align="center">
          <template #default="{ row: machine }">
            <ElDropdown
              v-if="menusActive"
              trigger="click"
              :show-timeout="0"
              :hide-timeout="0"
              :disabled="locked || saving"
              :persistent="false"
              :ref="
                (instance: unknown) => {
                  if (instance) enabledDropdowns.set(machine.id, instance as DropdownInstance)
                  else enabledDropdowns.delete(machine.id)
                }
              "
              @visible-change="
                (visible: boolean) => {
                  if (visible) enabledMenuId = machine.id
                  else if (enabledMenuId === machine.id) enabledMenuId = null
                }
              "
              @command="toggleMachineEnabled(machine)"
            >
              <ElButton
                class="machine-enabled-trigger"
                size="small"
                plain
                :type="machine.enabled ? 'success' : 'info'"
                :disabled="locked || saving"
                :loading="enabledSavingId === machine.id"
                :aria-busy="enabledSavingId === machine.id"
                :aria-label="
                  enabledSavingId === machine.id
                    ? `正在保存 ${machine.machine_name} 的启用状态`
                    : `更改 ${machine.machine_name} 的启用状态`
                "
              >
                {{ machine.enabled ? '已启用' : '未启用' }}<ElIcon><ArrowDown /></ElIcon>
              </ElButton>
              <template #dropdown>
                <ElDropdownMenu @keydown.esc.capture.stop.prevent="closeEnabledMenu(machine.id)">
                  <ElDropdownItem command="toggle" :disabled="locked || saving">
                    {{ machine.enabled ? '停用机器' : '启用机器' }}
                  </ElDropdownItem>
                </ElDropdownMenu>
              </template>
            </ElDropdown>
          </template>
        </ElTableColumn>
        <ElTableColumn label="操作" width="170" fixed="right" align="center">
          <template #default="{ row: machine }">
            <div class="inline-actions">
              <ElButton
                text
                type="primary"
                :icon="EditPen"
                :disabled="locked || saving"
                :aria-label="`编辑 ${machine.machine_name}`"
                @click="editMachine(machine)"
                >编辑</ElButton
              >
              <ElButton
                text
                type="danger"
                :icon="Delete"
                :disabled="locked || saving"
                :aria-label="`移除 ${machine.machine_name}`"
                @click="
                  () => {
                    deleting = machine
                    formError = ''
                  }
                "
                >移除</ElButton
              >
            </div>
          </template>
        </ElTableColumn>
      </ElTable>
    </section>
    <ElDialog
      :model-value="editor"
      :title="editingMachine ? `编辑 ${editingMachine.machine_name}` : '添加机器'"
      class="machine-editor-dialog"
      width="560"
      append-to-body
      destroy-on-close
      align-center
      :before-close="
        (done: () => void) => {
          if (!saving) done()
        }
      "
      :close-on-click-modal="!saving"
      :close-on-press-escape="!saving"
      :show-close="!saving"
      @update:model-value="!saving && (editor = $event)"
    >
      <ElForm
        v-if="draft"
        class="machine-editor-form"
        :model="draft"
        label-position="top"
        :disabled="saving || locked || defaultsLoading"
        :aria-busy="saving"
        @submit.prevent="saveMachine"
      >
        <ElFormItem
          label="机器名称"
          required
          :error="errorField === 'machine_name' ? formError : ''"
        >
          <ElInput
            v-model="draft.machine_name"
            required
            maxlength="200"
            autocomplete="off"
            aria-label="机器名称"
            :aria-invalid="errorField === 'machine_name'"
          />
        </ElFormItem>
        <ElFormItem
          label="相机序列号"
          required
          :error="errorField === 'camera_serial' ? formError : ''"
        >
          <ElInput
            v-model="draft.camera_serial"
            required
            maxlength="200"
            autocomplete="off"
            aria-label="相机序列号"
            :aria-invalid="errorField === 'camera_serial'"
          />
        </ElFormItem>
        <fieldset class="machine-region" aria-label="相机识别区域">
          <legend>相机识别区域</legend>
          <div class="machine-region-fields">
            <ElFormItem
              v-for="field in regionFields"
              :key="field.key"
              :label="field.label"
              :for="`machine-${field.key}`"
              required
              :error="errorField === field.key ? formError : ''"
            >
              <ElInput
                :id="`machine-${field.key}`"
                :model-value="String(draft[field.key] ?? '')"
                type="number"
                step="1"
                :min="field.minimum"
                required
                :aria-label="field.label"
                :aria-invalid="errorField === field.key"
                @update:model-value="draft[field.key] = $event === '' ? null : Number($event)"
              >
                <template #suffix>px</template>
              </ElInput>
            </ElFormItem>
          </div>
          <ElAlert v-if="defaultsError" type="error" :closable="false" :title="defaultsError" />
          <ElButton v-if="defaultsError" :loading="defaultsLoading" @click="loadMachineDefaults">
            重新读取默认区域
          </ElButton>
        </fieldset>
        <fieldset class="machine-schedule" aria-label="拍摄时间表">
          <legend>拍摄时间表</legend>
          <p v-if="captureSettingsRequest.loading.value" role="status">正在读取采集时限…</p>
          <ElAlert
            v-if="captureSettingsRequest.error.value"
            type="error"
            :closable="false"
            :title="captureSettingsRequest.error.value"
          />
          <ElButton
            v-if="captureSettingsRequest.error.value"
            :disabled="saving || locked"
            @click="loadCaptureSettings"
            >重新读取采集时限</ElButton
          >
          <CaptureScheduleEditor
            v-if="draft.schedule"
            v-model="draft.schedule"
            :disabled="
              saving ||
              locked ||
              captureSettingsRequest.loading.value ||
              Boolean(captureSettingsRequest.error.value)
            "
            :capture-timeout-ms="captureTimeoutMs"
            :error-field="errorField"
          />
        </fieldset>
        <ElFormItem
          label="频率仪序列号"
          required
          :error="errorField === 'frequency_meter_serial' ? formError : ''"
        >
          <ElInput
            v-model="draft.frequency_meter_serial"
            required
            maxlength="200"
            autocomplete="off"
            aria-label="频率仪序列号"
            :aria-invalid="errorField === 'frequency_meter_serial'"
          />
        </ElFormItem>
        <ElFormItem><ElCheckbox v-model="draft.enabled">启用此机器</ElCheckbox></ElFormItem>
        <ElFormItem label="备注" :error="errorField === 'remark' ? formError : ''">
          <ElInput
            v-model="draft.remark"
            type="textarea"
            :rows="3"
            maxlength="2000"
            aria-label="备注"
            :aria-invalid="errorField === 'remark'"
          />
        </ElFormItem>
        <ElDescriptions
          v-if="editingMachine"
          :column="1"
          border
          size="small"
          class="machine-metadata"
        >
          <ElDescriptionsItem label="机器 ID">{{ editingMachine.id }}</ElDescriptionsItem>
          <ElDescriptionsItem label="创建时间">{{
            formatMachineDate(editingMachine.created_at)
          }}</ElDescriptionsItem>
          <ElDescriptionsItem label="更新时间">{{
            formatMachineDate(editingMachine.updated_at)
          }}</ElDescriptionsItem>
        </ElDescriptions>
        <ElAlert
          v-if="formError"
          id="machine-form-error"
          type="error"
          :closable="false"
          :title="formError"
        />
        <div class="dialog-actions">
          <ElButton :disabled="saving" @click="editor = false">稍后继续</ElButton>
          <ElButton
            native-type="submit"
            type="primary"
            :loading="saving"
            :aria-busy="saving"
            :disabled="
              saving ||
              locked ||
              defaultsLoading ||
              captureSettingsRequest.loading.value ||
              Boolean(captureSettingsRequest.error.value)
            "
            >{{ saving ? '正在保存' : '保存机器' }}</ElButton
          >
        </div>
      </ElForm>
    </ElDialog>
    <ElDialog
      :model-value="Boolean(deleting)"
      title="移除机器？"
      width="520"
      append-to-body
      destroy-on-close
      align-center
      :before-close="
        (done: () => void) => {
          if (!saving) done()
        }
      "
      :close-on-click-modal="!saving"
      :close-on-press-escape="!saving"
      :show-close="!saving"
      @update:model-value="!$event && !saving && (deleting = null)"
    >
      <p class="dialog-description">
        将从设备列表移除 {{ deleting?.machine_name }}。历史周期和审计记录仍会保留。
      </p>
      <ElAlert v-if="formError" type="error" :closable="false" :title="formError" />
      <template #footer>
        <ElButton :disabled="saving" @click="deleting = null">保留机器</ElButton>
        <ElButton
          type="danger"
          :loading="saving"
          :aria-busy="saving"
          :disabled="saving || locked"
          @click="deleteMachine"
          >{{ saving ? '正在移除' : '确认移除' }}</ElButton
        >
      </template>
    </ElDialog>
  </div>
</template>

<style scoped>
.machine-region,
.machine-schedule {
  margin: 0 0 18px;
  padding: 14px;
  border: 1px solid var(--el-border-color);
  border-radius: 8px;
}
.machine-region-fields {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 14px;
}
</style>
