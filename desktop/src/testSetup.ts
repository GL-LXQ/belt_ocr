import { config } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import chineseLocale from 'element-plus/es/locale/lang/zh-cn'
import { vi } from 'vitest'

// 测试使用与桌面入口相同的中文组件库。
// 使用真实过渡钩子，测试不等待弹窗的 CSS 动画。
config.global.plugins.push([
  ElementPlus,
  { locale: chineseLocale, dialog: { transition: { name: 'dialog-fade', css: false } } },
])
config.global.stubs.transition = false

// 为浮层和表格提供 jsdom 缺少的浏览器布局接口。
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
}
window.matchMedia ??= vi.fn().mockImplementation((query: string) => ({
  matches: false,
  media: query,
  addEventListener() {},
  removeEventListener() {},
}))
