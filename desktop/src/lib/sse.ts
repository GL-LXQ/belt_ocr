export interface StreamEvent {
  event: string
  id: string
  data: string
}
/** 按 SSE 空行分隔事件，保留未接收完整的内容。Args: 事件回调。Returns: push 方法。 */
export function createSseParser(dispatch: (event: StreamEvent) => void) {
  let pending = ''
  function push(chunk: string) {
    // 合并新分片，每次取出一个由空行结束的完整事件。
    pending += chunk
    let boundary = pending.search(/\r?\n\r?\n/)
    while (boundary >= 0) {
      const separator = pending.slice(boundary).match(/^\r?\n\r?\n/)![0]
      const block = pending.slice(0, boundary)
      pending = pending.slice(boundary + separator.length)
      // 解析事件字段，忽略以冒号开头的注释行。
      const event: StreamEvent = { event: 'message', id: '', data: '' }
      const lines: string[] = []
      block.split(/\r?\n/).forEach((line) => {
        if (line.startsWith(':')) return
        const colon = line.indexOf(':')
        const field = colon < 0 ? line : line.slice(0, colon)
        const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '')
        if (field === 'data') lines.push(value)
        else if (field === 'event') event.event = value
        else if (field === 'id') event.id = value
      })
      // 合并多行 data，有数据时才发送事件。
      event.data = lines.join('\n')
      if (lines.length) dispatch(event)
      boundary = pending.search(/\r?\n\r?\n/)
    }
  }
  return { push }
}
