<script setup lang="ts">
import { computed, onActivated, onDeactivated, onMounted, reactive, ref, watch } from 'vue'
import { Plus, Pencil, Trash2, Check, ChevronDown, LoaderCircle } from 'lucide-vue-next'
import {
  DropdownMenuRoot,
  DropdownMenuTrigger,
  DropdownMenuPortal,
  DropdownMenuContent,
  DropdownMenuItem,
} from 'reka-ui'
import { api, ApiError, errorText } from '../lib/api'
import type { Machine } from '../lib/types'
import { formatDate } from '../lib/format'
import { syncDropdownMotionFocus, finishDropdownMotionFocus } from '../lib/menuMotion'
import { useRequest } from '../composables/useRequest'
import { runtime } from '../composables/useRuntime'
import AppDialog from '../components/AppDialog.vue'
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
const enabledSavingId = ref<number | null>(null)
const enabledError = ref('')
const deleting = ref<Machine | null>(null)
type MachineDraft = Omit<Machine, 'id' | 'created_at' | 'updated_at'>
const drafts = reactive<Record<string, MachineDraft>>({
  new: {
    machine_name: '',
    camera_serial: '',
    frequency_meter_serial: '',
    enabled: true,
    remark: '',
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
function editMachine(machine?: Machine) {
  // 选择已有草稿，首次编辑时从已保存记录复制。
  if (saving.value) return
  editingId.value = machine?.id ?? null
  const key = String(editingId.value ?? 'new')
  if (machine && !drafts[key])
    drafts[key] = {
      machine_name: machine.machine_name,
      camera_serial: machine.camera_serial,
      frequency_meter_serial: machine.frequency_meter_serial,
      enabled: machine.enabled,
      remark: machine.remark,
    }
  // 清除上次错误并打开编辑表单。
  formError.value = ''
  errorField.value = ''
  editor.value = true
}
/**
 * 提交当前机器草稿并刷新列表。
 * Args: 无。
 * Returns: Promise<void>；成功关闭表单，失败保留草稿。
 */
async function saveMachine() {
  // 记录本次编辑对象并禁用重复提交。
  if (saving.value) return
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
      }
    // 关闭编辑器，显示保存结果并刷新列表。
    editor.value = false
    notice.value = id === null ? '机器已添加，请在系统配置中检查 DI 通道绑定。' : '机器配置已保存。'
    await load()
  } catch (failure) {
    // 保留未保存的草稿，并定位服务端返回的错误字段。
    formError.value = errorText(failure)
    errorField.value = failure instanceof ApiError ? failure.field || '' : ''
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
onDeactivated(() => {
  enabledMenuId.value = null
  editor.value = false
  deleting.value = null
})
watch(locked, (isLocked) => {
  if (isLocked) enabledMenuId.value = null
})
let activated = false
onMounted(load)
onActivated(() => {
  if (activated) void load()
  activated = true
})
</script>
<template>
  <div class="page-stack">
    <div class="page-intro">
      <p class="page-description">管理机器名称、设备绑定与启用状态。</p>
      <button class="button primary" :disabled="locked || saving" @click="editMachine()">
        <Plus :size="17" />添加机器
      </button>
    </div>
    <div v-if="locked" class="notice warning">
      监测尚未完全停止。请先停止监测，并等待设备清理完成后再修改配置。
    </div>
    <div v-if="notice" class="notice success" role="status"><Check :size="17" />{{ notice }}</div>
    <p v-if="enabledError" class="inline-error" role="alert">{{ enabledError }}</p>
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
      class="panel machine-table-panel"
      aria-label="机器列表"
    >
      <div class="machine-list-heading">
        <span>{{ data.machines.length }} 台机器</span>
        <span>设备配置在下次启动监测时生效</span>
      </div>
      <div class="table-scroll" tabindex="0" aria-label="机器配置表，可横向滚动">
        <table class="machine-table">
          <caption class="sr-only">
            机器名称、设备绑定、启用状态与管理操作
          </caption>
          <colgroup>
            <col class="machine-column-id" />
            <col span="6" />
          </colgroup>
          <thead>
            <tr>
              <th scope="col">ID</th>
              <th scope="col">机器名称</th>
              <th scope="col">相机序列号</th>
              <th scope="col">频率仪序列号</th>
              <th scope="col">启用状态</th>
              <th scope="col">更新时间</th>
              <th scope="col">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="machine in data.machines"
              :key="machine.id"
              :aria-busy="enabledSavingId === machine.id"
            >
              <td class="machine-id">{{ machine.id }}</td>
              <td>
                <strong class="machine-cell-text" :title="machine.machine_name">{{
                  machine.machine_name
                }}</strong>
              </td>
              <td>
                <span class="mono machine-cell-text" :title="machine.camera_serial">{{
                  machine.camera_serial
                }}</span>
              </td>
              <td>
                <span class="mono machine-cell-text" :title="machine.frequency_meter_serial">{{
                  machine.frequency_meter_serial
                }}</span>
              </td>
              <td>
                <DropdownMenuRoot
                  :open="enabledMenuId === machine.id"
                  :modal="false"
                  @update:open="enabledMenuId = $event ? machine.id : null"
                >
                  <DropdownMenuTrigger
                    class="badge machine-enabled-trigger"
                    @click="syncDropdownMotionFocus"
                    @keydown="syncDropdownMotionFocus"
                    :class="[
                      machine.enabled ? 'normal' : 'offline',
                      { 'operation-pending': enabledSavingId === machine.id },
                    ]"
                    :aria-busy="enabledSavingId === machine.id"
                    :aria-label="
                      enabledSavingId === machine.id
                        ? `正在保存 ${machine.machine_name} 的启用状态`
                        : `更改 ${machine.machine_name} 的启用状态`
                    "
                    :disabled="locked || saving"
                  >
                    {{ machine.enabled ? '已启用' : '未启用' }}
                    <LoaderCircle
                      v-if="enabledSavingId === machine.id"
                      class="operation-spinner"
                      :size="12"
                      aria-hidden="true"
                    /><ChevronDown
                      v-else
                      class="machine-enabled-chevron"
                      :size="12"
                      aria-hidden="true"
                    />
                  </DropdownMenuTrigger>
                  <DropdownMenuPortal>
                    <DropdownMenuContent
                      as-child
                      align="start"
                      :side-offset="4"
                      @escape-key-down="syncDropdownMotionFocus"
                      @close-auto-focus="finishDropdownMotionFocus"
                    >
                      <div
                        class="machine-enabled-menu"
                        :inert="enabledMenuId === machine.id ? undefined : true"
                        :aria-hidden="enabledMenuId !== machine.id"
                      >
                        <DropdownMenuItem
                          class="machine-enabled-menu-item"
                          :disabled="locked || saving"
                          @select="toggleMachineEnabled(machine)"
                        >
                          {{ machine.enabled ? '停用机器' : '启用机器' }}
                        </DropdownMenuItem>
                      </div>
                    </DropdownMenuContent>
                  </DropdownMenuPortal>
                </DropdownMenuRoot>
              </td>
              <td class="machine-updated">{{ formatMachineDate(machine.updated_at) }}</td>
              <td>
                <div class="machine-row-actions">
                  <button
                    class="button ghost"
                    :disabled="locked || saving"
                    :aria-label="`编辑 ${machine.machine_name}`"
                    @click="editMachine(machine)"
                  >
                    <Pencil :size="14" />编辑
                  </button>
                  <button
                    class="button ghost danger-text"
                    :disabled="locked || saving"
                    :aria-label="`移除 ${machine.machine_name}`"
                    @click="
                      () => {
                        deleting = machine
                        formError = ''
                      }
                    "
                  >
                    <Trash2 :size="14" />移除
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
    <AppDialog
      :open="editor"
      content-class="machine-editor-dialog"
      :title="editingId === null ? '添加机器' : '编辑机器'"
      description="填写机器与设备的绑定信息。关闭后，未保存的草稿仍会保留。"
      @update:open="
        ($event) => {
          if (!saving) editor = $event
        }
      "
      ><form
        v-if="draft"
        class="machine-editor-form"
        :aria-busy="saving"
        @submit.prevent="saveMachine"
      >
        <fieldset :disabled="saving" class="form-fieldset machine-editor-fields">
          <div class="machine-editor-scroll">
            <div class="machine-form-grid">
              <label class="field-label"
                >机器名称 <span class="machine-required">必填</span>
                <input
                  v-model="draft.machine_name"
                  required
                  maxlength="200"
                  :aria-invalid="errorField === 'machine_name'"
                  :aria-describedby="
                    errorField === 'machine_name' ? 'machine-form-error' : undefined
                  "
                  autocomplete="off"
                />
              </label>
              <label class="field-label"
                >相机序列号 <span class="machine-required">必填</span>
                <input
                  v-model="draft.camera_serial"
                  required
                  maxlength="200"
                  :aria-invalid="errorField === 'camera_serial'"
                  :aria-describedby="
                    errorField === 'camera_serial' ? 'machine-form-error' : undefined
                  "
                  autocomplete="off"
                  class="mono"
                />
              </label>
              <label class="field-label"
                >频率仪序列号 <span class="machine-required">必填</span>
                <input
                  v-model="draft.frequency_meter_serial"
                  required
                  maxlength="200"
                  :aria-invalid="errorField === 'frequency_meter_serial'"
                  :aria-describedby="
                    errorField === 'frequency_meter_serial' ? 'machine-form-error' : undefined
                  "
                  autocomplete="off"
                  class="mono"
                />
              </label>
              <label class="check-label machine-enabled"
                ><input v-model="draft.enabled" type="checkbox" />启用此机器</label
              >
              <label class="field-label"
                >备注 <span class="machine-required">选填</span
                ><textarea
                  v-model="draft.remark"
                  rows="3"
                  maxlength="2000"
                  :aria-invalid="errorField === 'remark'"
                  :aria-describedby="errorField === 'remark' ? 'machine-form-error' : undefined"
                />
              </label>
            </div>
            <dl v-if="editingMachine" class="machine-metadata">
              <div>
                <dt>机器 ID</dt>
                <dd>{{ editingMachine.id }}</dd>
              </div>
              <div>
                <dt>创建时间</dt>
                <dd>{{ formatMachineDate(editingMachine.created_at) }}</dd>
              </div>
              <div>
                <dt>更新时间</dt>
                <dd>{{ formatMachineDate(editingMachine.updated_at) }}</dd>
              </div>
            </dl>
            <p v-if="formError" id="machine-form-error" class="inline-error" role="alert">
              {{ formError }}
            </p>
          </div>
          <div class="dialog-actions machine-editor-actions">
            <button
              class="button secondary"
              type="button"
              :disabled="saving"
              @click="editor = false"
            >
              稍后继续
            </button>
            <button
              class="button primary"
              :class="{ 'operation-pending': saving }"
              :aria-busy="saving"
              type="submit"
              :disabled="saving || locked"
            >
              <LoaderCircle v-if="saving" class="operation-spinner" :size="16" aria-hidden="true" />
              {{ saving ? '正在保存' : '保存机器' }}
            </button>
          </div>
        </fieldset>
      </form></AppDialog
    >
    <AppDialog
      :open="Boolean(deleting)"
      title="移除机器？"
      :description="`将从设备列表移除 ${deleting?.machine_name || ''}。历史周期和审计记录仍会保留。`"
      @update:open="
        ($event) => {
          if (!$event && !saving) deleting = null
        }
      "
      ><p v-if="formError" class="inline-error" role="alert">{{ formError }}</p>
      <div class="dialog-actions">
        <button class="button secondary" :disabled="saving" @click="deleting = null">
          保留机器</button
        ><button
          class="button danger"
          :class="{ 'operation-pending': saving }"
          :aria-busy="saving"
          :disabled="saving || locked"
          @click="deleteMachine"
        >
          <LoaderCircle v-if="saving" class="operation-spinner" :size="16" aria-hidden="true" />
          {{ saving ? '正在移除' : '确认移除' }}
        </button>
      </div></AppDialog
    >
  </div>
</template>

<style scoped>
/* 机器列表按固定字段对齐，长名称和序列号保留完整提示。 */
.machine-table-panel {
  overflow: hidden;
}
.machine-list-heading {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  padding: 16px 18px;
  color: var(--muted);
  font-size: 12px;
}
.machine-table {
  table-layout: fixed;
  min-width: 940px;
}
.machine-column-id {
  width: 52px;
}
.machine-table th {
  padding: 13px 12px;
  font-size: 12px;
}
.machine-table td {
  height: 54px;
  padding: 9px 12px;
  font-size: 12px;
}
.machine-table th,
.machine-table td {
  text-align: center;
}
.machine-table td > strong {
  font-size: 13px;
  color: #25313f;
  font-weight: 550;
}
.machine-cell-text {
  display: block;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.machine-updated {
  font-variant-numeric: tabular-nums;
}
.machine-row-actions {
  display: flex;
  justify-content: center;
  gap: 4px;
}
.machine-row-actions .button {
  padding: 7px 5px;
  gap: 4px;
  font-size: 12px;
}
.machine-table .badge {
  font-size: 11px;
  padding: 4px 7px;
}
/* 启用状态菜单沿用状态标签与下拉操作的样式。 */
.machine-enabled-trigger {
  border: 0;
}
.machine-enabled-menu {
  z-index: 60;
  min-width: 130px;
  padding: 4px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: #fff;
  box-shadow: var(--shadow);
}
.machine-enabled-menu-item {
  padding: 8px 10px;
  border-radius: 4px;
  cursor: pointer;
  font-size: 12px;
}
.machine-enabled-menu-item[data-highlighted] {
  background: #f1f5f9;
}
.machine-enabled-menu-item[data-disabled] {
  cursor: not-allowed;
  opacity: 0.45;
}
/* 编辑正文独立滚动，保存和关闭入口固定在底部。 */
:global(.dialog-panel.machine-editor-dialog) {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
:global(.machine-editor-dialog .dialog-heading) {
  flex: none;
  margin-bottom: 20px;
}
.machine-editor-form,
.machine-editor-fields {
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.machine-editor-scroll {
  overflow-y: auto;
  padding: 0 4px 0 1px;
}
.machine-form-grid {
  display: grid;
  gap: 16px;
}
.machine-form-grid .field-label {
  display: block;
  font-size: 13px;
}
.machine-form-grid .field-label input,
.machine-form-grid .field-label textarea {
  margin-top: 8px;
  font-size: 13px;
}
.machine-required {
  color: var(--muted);
  font-size: 11px;
  margin-left: 5px;
  font-weight: 400;
}
.machine-enabled {
  margin: 1px 0;
  font-size: 13px;
}
.machine-metadata {
  display: grid;
  gap: 8px;
  padding-top: 18px;
  margin: 18px 0 0;
  border-top: 1px solid var(--line);
  font-size: 12px;
  color: var(--muted);
}
.machine-metadata > div {
  display: flex;
  justify-content: space-between;
  gap: 12px;
}
.machine-metadata dd {
  margin: 0;
  font-variant-numeric: tabular-nums;
}
.machine-editor-actions {
  flex: none;
  margin-top: 18px;
  padding-top: 18px;
}
@media (max-width: 680px) {
  .machine-list-heading {
    align-items: flex-start;
    flex-direction: column;
    gap: 6px;
  }
  .machine-row-actions .button {
    min-width: 44px;
    min-height: 44px;
  }
}
</style>
