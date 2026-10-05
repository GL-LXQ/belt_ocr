import { nextTick } from 'vue'

/**
 * 在 Escape 关闭或退出中重开菜单时同步焦点。
 * Args: event: 菜单的 Escape 事件，或触发按钮的点击、键盘事件。
 * Returns: undefined // 下一次 DOM 更新后聚焦对应入口或已重开的菜单
 */
export function syncDropdownMotionFocus(event: KeyboardEvent | MouseEvent) {
  // 区分 Escape 关闭与点击、方向键打开，找到对应菜单和入口。
  const keyboard = event instanceof KeyboardEvent
  const closing = keyboard && event.key === 'Escape'
  if (keyboard && !closing && !['Enter', ' ', 'ArrowDown'].includes(event.key)) return
  const target = event.target as HTMLElement
  const closingMenu = closing ? target.closest<HTMLElement>('[role="menu"]') : null
  const trigger = closing
    ? document.getElementById(closingMenu?.getAttribute('aria-labelledby') || '')
    : (event.currentTarget as HTMLElement)
  const menu =
    closingMenu ||
    Array.from(document.querySelectorAll<HTMLElement>('[role="menu"]')).find(
      (candidate) => candidate.getAttribute('aria-labelledby') === trigger?.id,
    )
  if (!trigger || !menu) return

  // 等默认开关事件完成，再读取本轮 DOM 更新。
  void nextTick(async () => {
    await nextTick()
    if (
      !trigger.isConnected ||
      !menu.isConnected ||
      document.querySelector('.dialog-panel[data-state="open"]')
    )
      return
    // 关闭时将焦点还给入口，重新打开时将焦点放回菜单。
    if (closing) {
      if (
        menu.dataset.state === 'closed' &&
        !document.querySelector('[role="menu"][data-state="open"]') &&
        !trigger.matches(':disabled, [aria-disabled="true"]')
      )
        trigger.focus({ preventScroll: true })
    } else if (menu.dataset.state === 'open' && trigger.dataset.state === 'open') {
      const destination = keyboard
        ? menu.querySelector<HTMLElement>('[role="menuitem"]:not([data-disabled])')
        : menu
      destination?.focus({ preventScroll: true })
    }
  })
}

/**
 * 菜单退出后仅在焦点尚未转移时恢复入口，避免延迟回调抢焦点。
 * Args: event: Reka 的 close-auto-focus 事件。
 * Returns: undefined // 保留外部焦点，或恢复仍可用的原入口
 */
export function finishDropdownMotionFocus(event: Event) {
  event.preventDefault()
  const menu = event.target as HTMLElement
  const trigger = document.getElementById(menu.getAttribute('aria-labelledby') || '')
  const active = document.activeElement
  if (
    menu.dataset.state !== 'closed' ||
    (active !== document.body && !menu.contains(active)) ||
    document.querySelector('[role="menu"][data-state="open"], .dialog-panel[data-state="open"]')
  )
    return
  if (trigger?.isConnected && !trigger.matches(':disabled, [aria-disabled="true"]'))
    trigger.focus({ preventScroll: true })
}
