import { execFileSync } from 'node:child_process'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { createSseParser } from './sse'
import { getCurrentOrLatestCycle, animationState } from './runtimeView'
import { applySnapshot, runtime } from '../composables/useRuntime'
import type { Envelope, Snapshot } from './types'

describe('真实周期协议闭环', () => {
  it('读取 Python 实际生成的非空 HTTP 和 SSE 数据', () => {
    // 从隔离 Python 服务获取真实回调和路由生成的内容。
    const project = resolve('..')
    const executable = resolve(
      project,
      process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python',
    )
    const sample = JSON.parse(
      execFileSync(executable, [resolve(project, 'tests/cycle_protocol_sample.py')], {
        cwd: project,
        env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
        encoding: 'utf-8',
        timeout: 20_000,
      }),
    ) as { http: Envelope<Snapshot>; sse: string }

    // 前端实际状态和展示函数读取新字段，不依赖另一份手写快照。
    expect(sample.http.success).toBe(true)
    applySnapshot(sample.http.data, true)
    const machine = runtime.value!.machines[0]
    expect(machine.active_cycle_id).toBe('session-retained-value')
    expect(getCurrentOrLatestCycle(runtime.value, machine)?.recognized_lines).toEqual(['ABC123'])
    expect(getCurrentOrLatestCycle(runtime.value, machine)?.stages.cycle_start).toBe('success')
    expect(animationState(runtime.value, machine).capturing).toBe(true)
    expect(sample.http.data).not.toHaveProperty('sessions')
    expect(sample.http.data.cycles[0]).not.toHaveProperty('session_id')
    expect(sample.http.data.cycles[0]).not.toHaveProperty('cycle_closed')

    // 将真实 SSE 分片交给正式解析器，关闭通知只停止现场动画。
    const parser = createSseParser((event) => {
      expect(event.event).toBe('snapshot')
      applySnapshot((JSON.parse(event.data) as Envelope<Snapshot>).data)
    })
    parser.push(sample.sse.slice(0, 17))
    parser.push(sample.sse.slice(17))
    expect(runtime.value!.cycles[0].onsite_phase_closed).toBe(true)
    expect(runtime.value!.cycles[0].state).toBe('RUNNING')
    expect(getCurrentOrLatestCycle(runtime.value, machine)?.final_frequency_hz).toBe(50)
    expect(animationState(runtime.value, machine).capturing).toBe(false)
  }, 25_000)
})
