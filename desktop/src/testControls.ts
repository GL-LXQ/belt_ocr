import { ElSelect } from 'element-plus'
import { nextTick } from 'vue'
import { DOMWrapper, type VueWrapper } from '@vue/test-utils'

/**
 * 查找业务筛选对应的 Element Plus 选择器。
 * Args: wrapper: 页面包装器；selector: 原生选择器或字段标签。
 * Returns: VueWrapper // 对应的真实 ElSelect 组件
 */
export function findSelect(wrapper: VueWrapper, selector: string) {
  // 将原生字段编号映射到迁移后的可访问标签。
  const fieldLabels: Record<string, string> = {
    '#record-machine': '机器',
    '#record-review': '复核状态',
  }
  const label = fieldLabels[selector] || selector.match(/aria-label="([^"]+)"/)?.[1]
  const select = wrapper
    .findAllComponents(ElSelect)
    .find((component) => (label ? component.find(`input[aria-label="${label}"]`).exists() : true))
  if (!select) throw new Error(`找不到选择器：${selector}`)
  return select
}

/**
 * 在业务测试中更新真实控件的筛选值。
 * Args: wrapper: 页面包装器；selector: 字段选择器；value: 筛选草稿值。
 * Returns: Promise<void> // 父页面草稿已更新，未触发查询
 */
export async function updateFilter(wrapper: VueWrapper, selector: string, value: string) {
  const fieldLabel = selector.match(/aria-label="([^"]+)"/)?.[1]
  const selectField =
    fieldLabel &&
    wrapper
      .findAllComponents(ElSelect)
      .some((component) => component.find(`input[aria-label="${fieldLabel}"]`).exists())
  if (selectField || selector.startsWith('select') || selector.startsWith('#record-')) {
    findSelect(wrapper, selector).vm.$emit('update:modelValue', value)
    await nextTick()
  } else {
    await wrapper.get(selector).setValue(value)
  }
}

/**
 * 按标签读取描述列表中的业务值。
 * Args: wrapper: 页面或详情包装器；label: 描述字段的显示标签。
 * Returns: DOMWrapper // 对应字段的值单元格
 */
export function getDescription(
  wrapper: { findAll(selector: string): DOMWrapper<Element>[] },
  label: string,
) {
  const field = wrapper.findAll('.el-descriptions__label').find((item) => item.text() === label)!
  return new DOMWrapper(field.element.nextElementSibling!)
}
