import { describe, it, expect, vi } from 'vitest'
import { effectScope } from 'vue'
import { useRequest } from './useRequest'

describe('请求作用域销毁', () => {
  it('作用域销毁后不再调用迟到的后续读取', async () => {
    // 建立请求作用域，并保存已有读取结果。
    const scope = effectScope()
    const request = scope.run(() => useRequest<string>())!
    await request.run(async () => '已读取')

    // 销毁作用域后拒绝新的读取，并保留原有数据。
    scope.stop()
    const read = vi.fn(async () => '过期读取')
    await expect(request.run(read, true)).resolves.toBeUndefined()
    expect(read).not.toHaveBeenCalled()
    expect(request.data.value).toBe('已读取')
    expect(request.loading.value).toBe(false)
  })

  it('普通取消不销毁作用域，仍允许重试读取', async () => {
    // 在存活的作用域内取消当前请求。
    const scope = effectScope()
    const request = scope.run(() => useRequest<string>())!
    request.cancel()

    // 普通取消后仍可重新读取数据。
    await expect(request.run(async () => '重试结果')).resolves.toBe('重试结果')
    expect(request.data.value).toBe('重试结果')
    scope.stop()
  })
})
