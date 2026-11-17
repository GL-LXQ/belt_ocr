import { afterEach, describe, expect, it } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import type { CaptureScheduleDraft } from '../lib/types'
import CaptureScheduleEditor from './CaptureScheduleEditor.vue'

let wrapper: VueWrapper | undefined

/** 挂载跟随父表单保存的时间表。 */
function openEditor(steps: CaptureScheduleDraft[] = [{ after_ms: 0, fps: 5 }]) {
  wrapper = mount(CaptureScheduleEditor, {
    props: {
      modelValue: steps,
      disabled: false,
      captureTimeoutMs: 5000,
      errorField: '',
      'onUpdate:modelValue': (value) => wrapper!.setProps({ modelValue: value }),
    },
  })
  return wrapper
}

afterEach(() => wrapper?.unmount())

describe('每机拍摄时间表表单', () => {
  it('显示已保存的档位，编辑数据交给机器表单统一提交', async () => {
    const steps = [
      { after_ms: 0, fps: 5 },
      { after_ms: 2000, fps: 10 },
    ]
    const view = openEditor(steps)
    expect(view.get<HTMLInputElement>('[aria-label="第2档生效时间（毫秒）"]').element.value).toBe(
      '2000',
    )
    await view.get('[aria-label="第2档帧率"]').setValue('15')
    expect(steps[1]!.fps).toBe(15)
    expect(view.find('form').exists()).toBe(false)
    expect(view.find('button[type="submit"]').exists()).toBe(false)
    expect(view.text()).not.toContain('曝光')
  })

  it('空表保留列名和添加入口，首档从零开始且不猜测帧率', async () => {
    const view = openEditor([])
    expect(view.get('table').text()).toContain('生效时间（ms）')
    expect(view.get('table').text()).toContain('帧率（FPS）')
    await view.get('#machine-schedule').trigger('click')
    expect(view.get<HTMLInputElement>('[aria-label="第1档生效时间（毫秒）"]').element.value).toBe(
      '0',
    )
    expect(view.get<HTMLInputElement>('[aria-label="第1档帧率"]').element.value).toBe('')
  })

  it('添加和移除档位后，父表单取得完整时间表', async () => {
    const view = openEditor()
    await view.get('#machine-schedule').trigger('click')
    await view.get('[aria-label="第2档生效时间（毫秒）"]').setValue('2000')
    await view.get('[aria-label="第2档帧率"]').setValue('10')
    await view.get('[aria-label="移除第1档"]').trigger('click')
    expect(view.emitted('update:modelValue')?.at(-1)?.[0]).toEqual([{ after_ms: 2000, fps: 10 }])
  })

  it('超过采集时限时显示提示，不改变所填参数', () => {
    const view = openEditor([
      { after_ms: 0, fps: 5 },
      { after_ms: 6000, fps: 10 },
    ])
    expect(view.text()).toContain('5000 ms 采集时限，不会执行')
    expect(view.get<HTMLInputElement>('[aria-label="第2档生效时间（毫秒）"]').element.value).toBe(
      '6000',
    )
  })

  it('运行锁和保存状态统一禁用时间表输入及增删按钮', async () => {
    const view = openEditor()
    await view.setProps({ disabled: true })
    expect(
      view.findAll('input, button').every((input) => input.attributes('disabled') !== undefined),
    ).toBe(true)
  })

  it('将字段错误标记在对应档位输入上', async () => {
    const view = openEditor()
    await view.setProps({ errorField: 'schedule.0.fps' })
    expect(view.get('[aria-label="第1档帧率"]').attributes('aria-invalid')).toBe('true')
    expect(view.get('[aria-label="第1档生效时间（毫秒）"]').attributes('aria-invalid')).toBe(
      'false',
    )
  })
})
