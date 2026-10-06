import { getCurrentInstance, onDeactivated, onScopeDispose, ref, shallowRef } from 'vue'
import { errorText } from '../lib/api'
/** 取消过期读取，避免旧筛选和旧详情覆盖当前内容。Args: 无。Returns: data、状态和 run 方法。 */
export function useRequest<T>() {
  const data = shallowRef<T | null>(null)
  const loading = ref(false)
  const error = ref('')
  let sequence = 0
  let disposed = false
  let controller: AbortController | null = null
  async function run(read: (signal: AbortSignal) => Promise<T>, clear = false) {
    // 已销毁的请求作用域不再启动后续读取。
    if (disposed) return
    // 中止上次读取，并用新编号区分后续返回的结果。
    controller?.abort()
    controller = new AbortController()
    const current = ++sequence
    // 显示本次加载状态，按需清空旧内容。
    loading.value = true
    error.value = ''
    if (clear) data.value = null
    try {
      // 只将最新请求的结果写入页面。
      const result = await read(controller.signal)
      if (current === sequence) data.value = result
      return current === sequence ? result : undefined
    } catch (failure) {
      // 只显示当前请求的实际错误，取消请求不提示失败。
      if (
        current === sequence &&
        !(failure instanceof DOMException && failure.name === 'AbortError')
      )
        error.value = errorText(failure)
    } finally {
      if (current === sequence) loading.value = false
    }
  }
  // 离开页面时取消读取，并使尚未返回的结果失效。
  function cancel() {
    sequence++
    controller?.abort()
    loading.value = false
  }
  onScopeDispose(() => {
    disposed = true
    cancel()
  })
  if (getCurrentInstance()) onDeactivated(cancel)
  return { data, loading, error, run, cancel }
}
