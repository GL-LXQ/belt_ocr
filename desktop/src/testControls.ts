import { ElSelect } from 'element-plus'
import { nextTick } from 'vue'
import { DOMWrapper, type VueWrapper } from '@vue/test-utils'

/**
 * 查找业务筛选对应的 Element Plus 选择器。
 * Args: wrapper: 页面包装器；selector: 原生选择器或字段标签。
 * Returns: VueWrapper // 对应的真实 ElSelect 组件
 */
export function findSelect(wrapper: VueWrapper, selector: string) {
  const label = selector.match(/aria-label="([^"]+)"/)?.[1]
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
  if (selectField || selector.startsWith('select')) {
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
/**
 * 查找人工复核的位数输入框。
 * Args: wrapper: 页面或详情包装器；label: 位数标签；index: 同一标签下的第几条输入。
 * Returns:
 *   DOMWrapper // 对应的输入框节点
 */
function getReviewInput(
  wrapper: { findAll(selector: string): DOMWrapper<Element>[] },
  label: string,
  index: number,
) {
  const input = wrapper.findAll(`input[aria-label="${label}"]`)[index]
  if (!input) throw new Error(`找不到复核输入框：${label} 第 ${index + 1} 条`)
  return input
}
/**
 * 填写人工复核输入框。
 * Args: wrapper: 页面或详情包装器；label: 位数标签；value: 输入内容；index: 同一标签下的第几条输入。
 * Returns: Promise<void> // 复核草稿已更新
 */
export async function setReviewField(
  wrapper: { findAll(selector: string): DOMWrapper<Element>[] },
  label: string,
  value: string,
  index = 0,
) {
  await getReviewInput(wrapper, label, index).setValue(value)
}
/**
 * 读取人工复核输入框的内容。
 * Args: wrapper: 页面或详情包装器；label: 位数标签；index: 同一标签下的第几条输入。
 * Returns: '1234567A' // 输入框当前文字
 */
export function getReviewField(
  wrapper: { findAll(selector: string): DOMWrapper<Element>[] },
  label: string,
  index = 0,
) {
  return (getReviewInput(wrapper, label, index).element as HTMLInputElement).value
}
