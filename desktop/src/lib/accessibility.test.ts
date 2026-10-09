import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

const stylesheet = readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')

describe('共享组件主题与可访问入口', () => {
  it.each(['primary', 'success', 'warning', 'danger'])('%s 状态在统一主题中定义', (state) => {
    expect(stylesheet).toMatch(new RegExp(`--el-color-${state}: #[0-9a-f]{6}`))
    expect(stylesheet).toContain(`--el-color-${state}-light-9`)
  })

  it('保留键盘焦点、减少运动和窄屏布局规则', () => {
    expect(stylesheet).toContain('prefers-reduced-motion: reduce')
    expect(stylesheet).toContain(':focus-visible')
    expect(stylesheet).toContain('min-width: 320px')
    expect(stylesheet).toContain('--el-component-size: 40px')
  })

  it('普通筛选和更多筛选共用紧凑标签间距', () => {
    expect(stylesheet).toMatch(
      /\.filter-primary \.el-form-item__label,\s*\.filter-expanded \.el-form-item__label \{[^}]*padding-right: 2px;/,
    )
  })

  it('标准控件只使用 Element Plus 和官方图标依赖', () => {
    const manifest = JSON.parse(readFileSync(resolve(process.cwd(), 'package.json'), 'utf8'))
    expect(manifest.dependencies).toHaveProperty('element-plus')
    expect(manifest.dependencies).toHaveProperty('@element-plus/icons-vue')
    for (const dependency of ['reka-ui', '@internationalized/date', 'lucide-vue-next']) {
      expect(manifest.dependencies).not.toHaveProperty(dependency)
    }
    expect(manifest.devDependencies).not.toHaveProperty('tailwindcss')
    expect(manifest.devDependencies).not.toHaveProperty('@tailwindcss/vite')
  })
})
