import { describe, expect, it } from 'vitest'
import imageSource from './AuthenticatedImage.vue?raw'
import viewerSource from './EvidenceViewer.vue?raw'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

describe('历史证据图片动效契约', () => {
  it('图片淡入和交互统一使用共享时长与缓动，并为减少动态保留静态反馈', () => {
    expect(imageSource).toContain(
      'animation: image-reveal var(--motion-state, 160ms) var(--motion-ease, ease-out)',
    )
    expect(imageSource).toMatch(/@media \(prefers-reduced-motion: reduce\)[\s\S]*animation: none/)
    expect(imageSource).toContain('<ElImage')
    expect(viewerSource).toContain('ElDialog')
    expect(readFileSync(resolve(process.cwd(), 'src/style.css'), 'utf8')).toContain(
      'prefers-reduced-motion: reduce',
    )
    expect(viewerSource).not.toMatch(/transition:\s*all/)
    expect(viewerSource).toContain(':aria-pressed="selected === index"')
    expect(viewerSource).not.toContain('v-if="!compact || expanded"')
  })
})
