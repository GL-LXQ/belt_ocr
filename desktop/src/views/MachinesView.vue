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
import type { Machine, MachineDefaults } from '../lib/types'
import { formatDate } from '../lib/format'
import { useRequest } from '../composables/useRequest'
import { runtime } from '../composables/useRuntime'
import StatePanel from '../components/StatePanel.vue'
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
const {
  loading: defaultsLoading,
  error: defaultsError,
  run: requestDefaults,
} = useRequest<MachineDefaults>()
let newDefaultsLoaded = false
const minimumExposure = -(2 ** 31)
const maximumFrequencyInteger = 2 ** 31 - 1
const minimumMotionHeight = 32
const regionFields = [
  { key: 'roi_x', label: 'X', minimum: 0 },
  { key: 'roi_y', label: 'Y', minimum: 0 },
  { key: 'roi_width', label: '宽度', minimum: 1 },
  { key: 'roi_height', label: '高度', minimum: 1 },
] as const
const frequencyRegionFields = [
  { key: 'frequency_roi_x', label: 'X', minimum: 0 },
  { key: 'frequency_roi_y', label: 'Y', minimum: 0 },
  { key: 'frequency_roi_width', label: '宽度', minimum: 1 },
  { key: 'frequency_roi_height', label: '高度', minimum: 1 },
] as const
const motionFields = [
  { key: 'motion_roi_top', label: '位移条带上沿' },
  { key: 'motion_roi_bottom', label: '位移条带下沿' },
] as const
const defaultFields = [
  ...regionFields.map(({ key }) => key),
  ...motionFields.map(({ key }) => key),
  ...frequencyRegionFields.map(({ key }) => key),
  'frequency_exposure',
] as const
type MachineDraft = Omit<Machine, 'id' | 'created_at' | 'updated_at' | keyof MachineDefaults> & {
  [Key in keyof MachineDefaults]: number | null
}

/** 创建未填写的机器草稿，等待读取相机默认配置。 */
function createMachineDraft(): MachineDraft {
  return {
    machine_name: '',
    camera_serial: '',
    frequency_meter_serial: '',
    enabled: true,
    remark: '',
    roi_x: null,
    roi_y: null,
    roi_width: null,
    roi_height: null,
    motion_roi_top: null,
    motion_roi_bottom: null,
    frequency_roi_x: null,
    frequency_roi_y: null,
    frequency_roi_width: null,
    frequency_roi_height: null,
    frequency_exposure: null,
    capture_fps: null,
  }
}
const drafts = reactive<Record<string, MachineDraft>>({ new: createMachineDraft() })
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
      motion_roi_top: machine.motion_roi_top,
      motion_roi_bottom: machine.motion_roi_bottom,
      frequency_roi_x: machine.frequency_roi_x,
      frequency_roi_y: machine.frequency_roi_y,
      frequency_roi_width: machine.frequency_roi_width,
      frequency_roi_height: machine.frequency_roi_height,
      frequency_exposure: machine.frequency_exposure,
      capture_fps: machine.capture_fps,
    }
  // 清除上次错误并打开编辑表单。
  formError.value = ''
  errorField.value = ''
  defaultsError.value = ''
  editor.value = true

  // 新草稿首次打开时读取相机默认配置。
  if (!machine && !newDefaultsLoaded) await loadMachineDefaults()
}

/** 读取两台相机的默认配置，保留已填写的草稿字段。 */
async function loadMachineDefaults() {
  if (defaultsLoading.value || locked.value) return
  const defaults = await requestDefaults((signal) =>
    api<MachineDefaults>('/machines/defaults', { signal }),
  )
  if (!defaults) return

  // 只填入新草稿尚未填写的默认配置。
  for (const field of defaultFields) {
    if (drafts.new![field] === null) drafts.new![field] = defaults[field]
  }
  newDefaultsLoaded = true
}

/** 在输入旁显示错误并定位对应输入。 */
async function showFieldError(field: string, message: string) {
  errorField.value = field
  formError.value = message
  await nextTick()
  document.getElementById(`machine-${field}`)?.focus()
}

/**
 * 提交当前机器草稿并刷新列表。
 * Args: 无。
 * Returns: Promise<void>；成功关闭表单，失败保留草稿。
 */
async function saveMachine() {
  // 保存前检查必填身份字段。
  if (saving.value || locked.value || defaultsLoading.value) return
  const currentDraft = draft.value!
  const identityFields = [
    ['machine_name', '机器名称'],
    ['camera_serial', '皮带相机序列号'],
    ['frequency_meter_serial', '频率相机'],
  ] as const
  for (const [field, label] of identityFields) {
    if (!currentDraft[field].trim()) return showFieldError(field, `请填写${label}。`)
  }

  // 检查皮带相机 ROI。
  for (const field of regionFields) {
    const value = currentDraft[field.key]
    if (value === null || !Number.isSafeInteger(value) || value < field.minimum) {
      return showFieldError(
        field.key,
        `${field.label}必须是${field.minimum === 0 ? '非负' : '正'}整数。`,
      )
    }
  }

  // 检查本机采集区域能否容纳位移条带。
  const roiStart = currentDraft.roi_y!
  const roiHeight = currentDraft.roi_height!
  if (roiHeight < minimumMotionHeight) {
    return showFieldError('roi_height', `皮带相机 ROI 高度至少为 ${minimumMotionHeight} px。`)
  }

  // 按传感器绝对行号检查上沿，给下沿留出最小高度。
  const roiEnd = roiStart + roiHeight
  const lastTop = roiEnd - minimumMotionHeight
  const top = currentDraft.motion_roi_top
  if (top === null || !Number.isSafeInteger(top) || top < roiStart || top > lastTop) {
    return showFieldError(
      'motion_roi_top',
      `位移条带上沿必须是整数，范围为 ${roiStart} 到 ${lastTop} px。`,
    )
  }

  // 下沿可以等于 ROI 的结束行。
  const firstBottom = top + minimumMotionHeight
  const bottom = currentDraft.motion_roi_bottom
  if (bottom === null || !Number.isSafeInteger(bottom) || bottom < firstBottom || bottom > roiEnd) {
    return showFieldError(
      'motion_roi_bottom',
      `位移条带下沿必须是整数，范围为 ${firstBottom} 到 ${roiEnd} px，条带高度至少 ${minimumMotionHeight} px。`,
    )
  }

  // 检查固定帧率并定位错误输入。
  const captureFps = currentDraft.capture_fps
  if (captureFps === null || !Number.isFinite(captureFps) || captureFps <= 0) {
    return showFieldError('capture_fps', '固定帧率必须是大于零的有限数值。')
  }

  // 检查频率相机 ROI 的整数范围。
  for (const field of frequencyRegionFields) {
    const value = currentDraft[field.key]
    if (
      value === null ||
      !Number.isInteger(value) ||
      value < field.minimum ||
      value > maximumFrequencyInteger
    ) {
      return showFieldError(
        field.key,
        `频率相机 ROI ${field.label}必须是 ${field.minimum} 到 ${maximumFrequencyInteger} 的整数。`,
      )
    }
  }

  // 检查频率手动曝光步进值。
  const frequencyExposure = currentDraft.frequency_exposure
  if (
    frequencyExposure === null ||
    !Number.isInteger(frequencyExposure) ||
    frequencyExposure < minimumExposure ||
    frequencyExposure > maximumFrequencyInteger
  ) {
    return showFieldError('frequency_exposure', '频率手动曝光必须是有效的有符号整数。')
  }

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
      body: JSON.stringify(currentDraft),
    })
    // 保存成功后删除旧草稿，新增表单恢复为空白。
    delete drafts[String(id ?? 'new')]
    if (id === null) {
      drafts.new = createMachineDraft()
      newDefaultsLoaded = false
    }
    // 关闭编辑器，显示保存结果并刷新列表。
    editor.value = false
    notice.value =
      id === null
        ? '机器已添加，请在系统配置中检查 DI 通道绑定。'
        : '机器配置已保存，下次启动监测时生效。'
    await load()
  } catch (failure) {
    // 恢复输入后定位服务端返回的错误字段。
    saving.value = false
    await showFieldError(failure instanceof ApiError ? failure.field || '' : '', errorText(failure))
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
      description="添加机器名称、皮带相机序列号与频率相机。"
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
          label="皮带相机序列号"
          min-width="160"
          show-overflow-tooltip
        />
        <ElTableColumn
          prop="frequency_meter_serial"
          label="频率相机"
          min-width="160"
          show-overflow-tooltip
        />
        <ElTableColumn label="皮带相机 ROI" min-width="230">
          <template #default="{ row: machine }">
            ({{ machine.roi_x }}, {{ machine.roi_y }}) · {{ machine.roi_width }} ×
            {{ machine.roi_height }} px
          </template>
        </ElTableColumn>
        <ElTableColumn label="固定帧率" min-width="115">
          <template #default="{ row: machine }">{{
            machine.capture_fps === null ? '未配置' : `${machine.capture_fps} FPS`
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
        :aria-busy="saving || defaultsLoading"
        novalidate
        @submit.prevent="saveMachine"
      >
        <ElFormItem
          label="机器名称"
          for="machine-machine_name"
          required
          :error="errorField === 'machine_name' ? formError : ''"
        >
          <ElInput
            id="machine-machine_name"
            v-model="draft.machine_name"
            required
            maxlength="200"
            autocomplete="off"
            aria-label="机器名称"
            :aria-invalid="errorField === 'machine_name'"
          />
        </ElFormItem>
        <ElFormItem
          label="皮带相机序列号"
          for="machine-camera_serial"
          required
          :error="errorField === 'camera_serial' ? formError : ''"
        >
          <ElInput
            id="machine-camera_serial"
            v-model="draft.camera_serial"
            required
            maxlength="200"
            autocomplete="off"
            aria-label="皮带相机序列号"
            :aria-invalid="errorField === 'camera_serial'"
          />
        </ElFormItem>
        <fieldset class="machine-region" aria-label="皮带相机 ROI">
          <legend>皮带相机 ROI</legend>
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
        </fieldset>
        <fieldset class="machine-region" aria-label="位移条带">
          <legend>位移条带</legend>
          <div class="machine-region-fields">
            <ElFormItem
              v-for="field in motionFields"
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
                required
                :aria-label="field.label"
                :aria-invalid="errorField === field.key"
                @update:model-value="draft[field.key] = $event === '' ? null : Number($event)"
              >
                <template #suffix>px</template>
              </ElInput>
            </ElFormItem>
          </div>
        </fieldset>
        <ElFormItem
          label="固定帧率"
          for="machine-capture_fps"
          required
          :error="errorField === 'capture_fps' ? formError : ''"
        >
          <ElInput
            id="machine-capture_fps"
            :model-value="String(draft.capture_fps ?? '')"
            type="number"
            step="any"
            required
            aria-label="固定帧率"
            :aria-invalid="errorField === 'capture_fps'"
            @update:model-value="draft.capture_fps = $event === '' ? null : Number($event)"
          >
            <template #suffix>FPS</template>
          </ElInput>
        </ElFormItem>
        <ElFormItem
          label="频率相机"
          for="machine-frequency_meter_serial"
          required
          :error="errorField === 'frequency_meter_serial' ? formError : ''"
        >
          <ElInput
            id="machine-frequency_meter_serial"
            v-model="draft.frequency_meter_serial"
            placeholder="从调试相机复制固定绑定标识"
            required
            maxlength="200"
            autocomplete="off"
            aria-label="频率相机"
            :aria-invalid="errorField === 'frequency_meter_serial'"
          />
        </ElFormItem>
        <fieldset class="machine-region" aria-label="频率相机 ROI">
          <legend>频率相机 ROI</legend>
          <div class="machine-region-fields">
            <ElFormItem
              v-for="field in frequencyRegionFields"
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
                :max="maximumFrequencyInteger"
                required
                :aria-label="`频率相机 ROI ${field.label}`"
                :aria-invalid="errorField === field.key"
                @update:model-value="draft[field.key] = $event === '' ? null : Number($event)"
              >
                <template #suffix>px</template>
              </ElInput>
            </ElFormItem>
          </div>
        </fieldset>
        <ElFormItem
          label="频率手动曝光"
          for="machine-frequency_exposure"
          required
          :error="errorField === 'frequency_exposure' ? formError : ''"
        >
          <ElInput
            id="machine-frequency_exposure"
            :model-value="String(draft.frequency_exposure ?? '')"
            type="number"
            step="1"
            :min="minimumExposure"
            :max="maximumFrequencyInteger"
            required
            aria-label="频率手动曝光"
            :aria-invalid="errorField === 'frequency_exposure'"
            @update:model-value="draft.frequency_exposure = $event === '' ? null : Number($event)"
          />
        </ElFormItem>
        <ElAlert v-if="defaultsError" type="error" :closable="false" :title="defaultsError" />
        <ElButton v-if="defaultsError" :loading="defaultsLoading" @click="loadMachineDefaults">
          重新读取默认配置
        </ElButton>
        <ElFormItem><ElCheckbox v-model="draft.enabled">启用此机器</ElCheckbox></ElFormItem>
        <ElFormItem
          label="备注"
          for="machine-remark"
          :error="errorField === 'remark' ? formError : ''"
        >
          <ElInput
            id="machine-remark"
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
            :disabled="saving || locked || defaultsLoading"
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
.machine-region {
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
