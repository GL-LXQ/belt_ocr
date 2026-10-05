import { describe, expect, it } from 'vitest'
import imageSource from './AuthenticatedImage.vue?raw'
import viewerSource from './EvidenceViewer.vue?raw'

describe('历史证据图片动效契约', () => {
  it('图片淡入和交互统一使用共享时长与缓动，并为减少动态保留静态反馈', () => {
    expect(imageSource).toContain(
      'animation: image-reveal var(--motion-state, 160ms) var(--motion-ease, ease-out)',
    )
    expect(imageSource).toMatch(/@media \(prefers-reduced-motion: reduce\)[\s\S]*animation: none/)
    for (const source of [viewerSource]) {
      expect(source).toContain('transform var(--motion-press, 100ms) var(--motion-ease, ease-out)')
      expect(source).toMatch(/@media \(prefers-reduced-motion: reduce\)[\s\S]*transition: none/)
      expect(source).not.toMatch(/transition:\s*all/)
    }
    expect(viewerSource).toContain(':aria-pressed="selected === index"')
    expect(viewerSource).not.toContain('v-if="!compact || expanded"')
  })
})
