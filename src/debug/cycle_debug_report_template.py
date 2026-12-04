"""提供现场周期调试报告的离线独立 HTML 模板。"""

# 总入口与单轮目录共用同一份零外链离线模板，通过 mode 占位符切换多轮或单轮视图。
CYCLE_DEBUG_HTML_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>BeltVision 周期调试</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f1f4f9;
      --surface: #ffffff;
      --surface-subtle: #f7f9fc;
      --surface-muted: #f2f5fa;
      --border: #dce4ef;
      --border-soft: #e9eef5;
      --border-strong: #c2cfe0;
      --ink: #1a2433;
      --ink-regular: #3e4e63;
      --ink-muted: #64748b;
      --ink-faint: #8c9bb0;
      --accent: #376dca;
      --accent-dark: #2556ae;
      --accent-soft: #ebf2fc;
      --accent-border: #bfd3f0;
      --ok: #1f7a5c;
      --ok-soft: #e8f5f0;
      --ok-border: #b6dace;
      --warn: #a46a18;
      --warn-soft: #fbf4e6;
      --warn-border: #e8d2a9;
      --drop: #b84b48;
      --drop-soft: #fbeeed;
      --drop-border: #eccac8;
      --darkroom-shell: #101620;
      --darkroom-bar: #161f2d;
      --darkroom-footer: #0c1119;
      --darkroom-canvas: #07090d;
      --darkroom-border: #253143;
      --darkroom-line: rgba(255, 255, 255, 0.08);
      --darkroom-ink: #eaf0f8;
      --darkroom-muted: #8fa1b9;
      --darkroom-faint: #64758d;
      --mono: "JetBrains Mono", "SFMono-Regular", Menlo, Consolas, "Liberation Mono", monospace;
      --sans: Inter, -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
      --ease: cubic-bezier(0.2, 0.8, 0.2, 1);
      --shadow-card: 0 1px 3px rgba(15, 23, 42, 0.045), 0 4px 12px rgba(15, 23, 42, 0.025);
      --shadow-darkroom: 0 10px 28px rgba(13, 21, 34, 0.14), 0 2px 6px rgba(13, 21, 34, 0.08);
    }

    * { box-sizing: border-box; }

    html, body {
      margin: 0;
      height: 100%;
      background: var(--bg);
      color: var(--ink);
      font-family: var(--sans);
      font-size: 13px;
      line-height: 1.45;
      overflow: hidden;
      font-synthesis: none;
      text-rendering: optimizeLegibility;
      -webkit-font-smoothing: antialiased;
    }

    /* 仅数字等宽对齐，不覆盖中文 UI 字体；纯编码与数值使用 .mono。 */
    .tnum {
      font-variant-numeric: tabular-nums;
    }

    .mono {
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
    }

    :focus-visible {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }

    /* 轻量工业风滚动条。 */
    .frame-list, .stage-body {
      scrollbar-width: thin;
      scrollbar-color: #cbd6e4 transparent;
    }

    .frame-list::-webkit-scrollbar, .stage-body::-webkit-scrollbar {
      width: 6px;
      height: 6px;
    }

    .frame-list::-webkit-scrollbar-track, .stage-body::-webkit-scrollbar-track {
      background: transparent;
    }

    .frame-list::-webkit-scrollbar-thumb, .stage-body::-webkit-scrollbar-thumb {
      background: #cdd8e6;
      border-radius: 999px;
    }

    .frame-list::-webkit-scrollbar-thumb:hover, .stage-body::-webkit-scrollbar-thumb:hover {
      background: #aebed2;
    }

    .shell {
      display: flex;
      flex-direction: column;
      height: 100dvh;
    }

    /* 48px 浅色工业顶栏：品牌锚点、周期切换、结构化遥测事实、视图分段切换。 */
    .topbar {
      flex: none;
      height: 48px;
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      box-shadow: 0 1px 4px rgba(31, 52, 84, 0.045);
      padding: 0 14px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      z-index: 20;
    }

    .topbar-left {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
      flex: 1;
    }

    .brand {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      flex: none;
      padding-right: 10px;
      border-right: 1px solid var(--border-soft);
      user-select: none;
    }

    .brand-mark {
      position: relative;
      width: 21px;
      height: 20px;
      transform: rotate(-12deg);
      flex: none;
    }

    .brand-mark span {
      position: absolute;
      width: 19px;
      height: 10px;
      border: 1.8px solid var(--accent);
      border-radius: 10px;
      top: 2px;
      left: 0;
    }

    .brand-mark span + span {
      top: 8px;
      left: 3px;
      border-color: #8da8ce;
    }

    .brand-name {
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.06em;
      color: #1b283b;
      white-space: nowrap;
    }

    .switcher {
      display: flex;
      align-items: center;
      gap: 8px;
      flex: none;
    }

    .cycle-nav-group {
      display: inline-flex;
      align-items: center;
      height: 32px;
      border: 1px solid var(--border);
      border-radius: 7px;
      background: var(--surface);
      overflow: hidden;
      transition: border-color 140ms var(--ease), box-shadow 140ms var(--ease);
    }

    .cycle-nav-group:hover {
      border-color: var(--border-strong);
    }

    .cycle-nav-group:focus-within {
      border-color: var(--accent);
      box-shadow: 0 0 0 2px rgba(55, 109, 202, 0.14);
    }

    .nav-step-btn {
      width: 30px;
      height: 100%;
      border: 0;
      background: transparent;
      color: var(--ink-regular);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      padding: 0;
      transition: background-color 120ms var(--ease), color 120ms var(--ease);
    }

    .nav-step-btn:hover:not(:disabled) {
      background: var(--surface-subtle);
      color: var(--ink);
    }

    .nav-step-btn:disabled {
      opacity: 0.34;
      cursor: default;
    }

    .nav-step-btn:first-child {
      border-right: 1px solid var(--border-soft);
    }

    .nav-step-btn:last-child {
      border-left: 1px solid var(--border-soft);
    }

    .select-wrap {
      position: relative;
      display: inline-flex;
      align-items: center;
      height: 100%;
    }

    .select {
      appearance: none;
      -webkit-appearance: none;
      height: 100%;
      min-width: 214px;
      max-width: 316px;
      padding: 0 24px 0 9px;
      border: 0;
      background: transparent;
      color: var(--ink);
      font-family: var(--sans);
      font-size: 12px;
      font-weight: 500;
      font-variant-numeric: tabular-nums;
      cursor: pointer;
      outline: none;
    }

    .select:disabled {
      opacity: 0.45;
      cursor: default;
    }

    .select-chevron {
      position: absolute;
      right: 7px;
      pointer-events: none;
      color: var(--ink-muted);
      display: inline-flex;
      align-items: center;
    }

    .btn {
      height: 32px;
      padding: 0 9px;
      border: 1px solid var(--border);
      border-radius: 7px;
      background: var(--surface);
      color: var(--ink-regular);
      font: inherit;
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease), color 120ms var(--ease);
    }

    .btn:hover:not(:disabled) {
      background: var(--surface-subtle);
      border-color: var(--border-strong);
      color: var(--ink);
    }

    .btn:disabled {
      opacity: 0.4;
      cursor: default;
    }

    .single-title {
      font-weight: 600;
      font-size: 13px;
      color: var(--ink);
      white-space: nowrap;
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }

    .single-title-id {
      font-size: 11.5px;
      font-weight: 500;
      color: var(--ink-muted);
      background: var(--surface-muted);
      border: 1px solid var(--border-soft);
      border-radius: 5px;
      padding: 1px 6px;
    }

    .topbar-divider {
      width: 1px;
      height: 18px;
      background: var(--border-soft);
      flex: none;
    }

    .facts {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: nowrap;
      overflow-x: auto;
      scrollbar-width: none;
      min-width: 0;
      font-size: 12px;
      color: var(--ink-muted);
    }

    .facts::-webkit-scrollbar {
      display: none;
    }

    .fact-group {
      display: inline-flex;
      align-items: baseline;
      gap: 4px;
      white-space: nowrap;
    }

    .fact-k {
      color: var(--ink-muted);
      font-size: 12px;
      font-weight: 500;
    }

    .fact-v {
      color: var(--ink);
      font-size: 12px;
      font-weight: 600;
    }

    .fact-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 22px;
      padding: 0 8px;
      border-radius: 999px;
      font-size: 11.5px;
      font-weight: 600;
      white-space: nowrap;
      border: 1px solid transparent;
    }

    .fact-pill::before {
      content: "";
      width: 5px;
      height: 5px;
      border-radius: 50%;
      background: currentColor;
      opacity: 0.85;
      flex: none;
    }

    .fact-pill.is-neutral {
      background: var(--surface-muted);
      border-color: var(--border);
      color: var(--ink-regular);
    }

    .fact-pill.is-ok {
      background: var(--ok-soft);
      border-color: var(--ok-border);
      color: var(--ok);
    }

    .fact-pill.is-warn {
      background: var(--warn-soft);
      border-color: var(--warn-border);
      color: var(--warn);
    }

    .fact-pill.is-drop {
      background: var(--drop-soft);
      border-color: var(--drop-border);
      color: var(--drop);
    }

    .segmented {
      flex: none;
      display: inline-flex;
      align-items: center;
      padding: 3px;
      border-radius: 8px;
      background: var(--surface-muted);
      border: 1px solid var(--border-soft);
      gap: 2px;
    }

    .seg-btn {
      height: 26px;
      padding: 0 11px;
      border: 0;
      border-radius: 6px;
      background: transparent;
      color: var(--ink-muted);
      font: inherit;
      font-size: 12.5px;
      font-weight: 500;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
      transition: background-color 140ms var(--ease), color 140ms var(--ease), box-shadow 140ms var(--ease);
    }

    .seg-btn:hover {
      color: var(--ink);
    }

    .seg-btn.active {
      background: var(--surface);
      color: var(--accent-dark);
      font-weight: 600;
      box-shadow: 0 1px 3px rgba(31, 52, 84, 0.11), 0 0 0 1px rgba(193, 212, 240, 0.55);
    }

    .review-dot {
      display: inline-block;
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--warn);
      box-shadow: 0 0 0 2px rgba(167, 111, 31, 0.18);
    }

    /* 主分栏：左侧 332px 精密逐帧侧栏 + 右侧光学暗房检视台。 */
    .workspace {
      flex: 1;
      min-height: 0;
      display: grid;
      grid-template-columns: 332px minmax(0, 1fr);
    }

    .workspace.no-frames {
      grid-template-columns: minmax(0, 1fr);
      grid-template-rows: minmax(0, 1fr);
    }

    .workspace.no-frames .rail { display: none; }

    .rail {
      min-height: 0;
      display: flex;
      flex-direction: column;
      background: var(--surface);
      border-right: 1px solid var(--border);
    }

    /* 周期漏斗比例微条。 */
    .funnel-bar {
      flex: none;
      height: 4px;
      display: flex;
      width: 100%;
      background: var(--surface-muted);
      overflow: hidden;
    }

    .funnel-seg {
      height: 100%;
      transition: width 220ms var(--ease);
    }

    .funnel-seg.is-evidence { background: #269370; }
    .funnel-seg.is-ocr { background: #467ed9; }
    .funnel-seg.is-warn { background: #d69838; }
    .funnel-seg.is-drop { background: #d89694; }
    .funnel-seg.is-pending { background: #ab89ca; }
    .funnel-seg.is-unscreened { background: #a4afbe; }

    .rail-header {
      flex: none;
      padding: 9px 11px 9px;
      background: var(--surface-subtle);
      border-bottom: 1px solid var(--border-soft);
      display: flex;
      flex-direction: column;
      gap: 7px;
    }

    .rail-title-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }

    .rail-title-left {
      display: inline-flex;
      align-items: center;
      gap: 7px;
    }

    .rail-title {
      font-size: 12px;
      font-weight: 600;
      color: var(--ink-regular);
      letter-spacing: 0.01em;
    }

    .rail-count {
      font-size: 11px;
      font-weight: 600;
      color: var(--ink-muted);
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 0 7px;
      height: 18px;
      display: inline-flex;
      align-items: center;
    }

    .rail-reset {
      border: 0;
      background: transparent;
      color: var(--accent);
      font: inherit;
      font-size: 11.5px;
      font-weight: 500;
      cursor: pointer;
      padding: 1px 4px;
      border-radius: 4px;
    }

    .rail-reset:hover {
      background: var(--accent-soft);
    }

    .filter-bar {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
    }

    .filter-chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      height: 24px;
      padding: 0 7px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--surface);
      color: var(--ink-regular);
      font: inherit;
      font-size: 11.5px;
      font-weight: 500;
      cursor: pointer;
      transition: border-color 120ms var(--ease), background-color 120ms var(--ease), color 120ms var(--ease), box-shadow 120ms var(--ease);
    }

    .filter-chip strong {
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 11.5px;
      font-weight: 600;
    }

    .filter-chip:hover:not(:disabled) {
      border-color: var(--border-strong);
      background: var(--surface-muted);
    }

    .filter-chip:disabled {
      opacity: 0.36;
      cursor: default;
    }

    .filter-chip.tone-drop strong { color: var(--drop); }
    .filter-chip.tone-accent strong { color: var(--accent); }
    .filter-chip.tone-ok strong { color: var(--ok); }
    .filter-chip.tone-warn strong { color: var(--warn); }

    .filter-chip.active {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: var(--accent-dark);
      box-shadow: 0 1px 2px rgba(55, 109, 202, 0.1);
    }

    .filter-chip.active strong { color: var(--accent-dark); }

    .filter-chip.tone-drop.active {
      border-color: var(--drop);
      background: var(--drop-soft);
      color: var(--drop);
      box-shadow: 0 1px 2px rgba(181, 78, 75, 0.1);
    }

    .filter-chip.tone-drop.active strong { color: var(--drop); }

    .filter-chip.tone-ok.active {
      border-color: var(--ok);
      background: var(--ok-soft);
      color: var(--ok);
      box-shadow: 0 1px 2px rgba(35, 122, 94, 0.1);
    }

    .filter-chip.tone-ok.active strong { color: var(--ok); }

    .filter-chip.tone-warn.active {
      border-color: var(--warn);
      background: var(--warn-soft);
      color: var(--warn);
      box-shadow: 0 1px 2px rgba(167, 111, 31, 0.1);
    }

    .filter-chip.tone-warn.active strong { color: var(--warn); }

    .frame-list {
      flex: 1;
      min-height: 0;
      overflow-y: auto;
      padding: 6px 7px 10px;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }

    .frame-card {
      position: relative;
      width: 100%;
      border: 1px solid transparent;
      border-radius: 7px;
      background: transparent;
      padding: 6px 8px 6px 10px;
      display: flex;
      align-items: center;
      gap: 9px;
      text-align: left;
      cursor: pointer;
      color: inherit;
      font: inherit;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease), box-shadow 120ms var(--ease);
    }

    .frame-card:hover {
      background: var(--surface-subtle);
      border-color: var(--border-soft);
    }

    .frame-card.selected {
      background: #eef4fd;
      border-color: var(--accent-border);
      box-shadow: 0 1px 4px rgba(55, 109, 202, 0.09);
    }

    .frame-card.selected::before {
      content: "";
      position: absolute;
      left: 0;
      top: 7px;
      bottom: 7px;
      width: 3px;
      border-radius: 0 3px 3px 0;
      background: var(--accent);
    }

    /* 深黑暗房缩略图井：淘汰帧降低图片亮度而非整体半透，避免黑底泛灰。 */
    .thumb-wrap {
      position: relative;
      flex: none;
      width: 132px;
      height: 32px;
      border-radius: 5px;
      overflow: hidden;
      background: #07090d;
      border: 1px solid rgba(15, 23, 42, 0.16);
      box-shadow: inset 0 0 0 1px rgba(255, 255, 255, 0.04);
      transition: border-color 120ms var(--ease), box-shadow 120ms var(--ease);
    }

    .thumb {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
      transition: opacity 140ms var(--ease), filter 140ms var(--ease);
    }

    .frame-card.is-dropped .thumb {
      opacity: 0.56;
      filter: saturate(0.75);
    }

    .frame-card.selected .thumb {
      opacity: 1;
      filter: none;
    }

    .frame-card.selected .thumb-wrap {
      border-color: #6b95dc;
      box-shadow: 0 0 0 1px rgba(55, 109, 202, 0.25);
    }

    .card-info {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .card-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }

    .card-id-group {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      min-width: 0;
    }

    .card-idx {
      font-size: 12px;
      font-weight: 700;
      color: var(--ink);
    }

    .frame-card.is-dropped .card-idx {
      color: var(--ink-muted);
      font-weight: 600;
    }

    .anchor-pill {
      display: inline-flex;
      align-items: center;
      height: 16px;
      padding: 0 4.5px;
      border-radius: 4px;
      font-size: 10px;
      font-weight: 500;
      color: var(--accent);
      background: rgba(55, 109, 202, 0.08);
      border: 1px solid rgba(55, 109, 202, 0.18);
      line-height: 1;
      white-space: nowrap;
    }

    .status-tag {
      display: inline-flex;
      align-items: center;
      height: 19px;
      padding: 0 6px;
      border-radius: 4px;
      font-size: 11px;
      font-weight: 600;
      white-space: nowrap;
      border: 1px solid transparent;
    }

    .status-tag.is-drop {
      background: var(--drop-soft);
      border-color: rgba(235, 202, 201, 0.75);
      color: var(--drop);
    }

    .status-tag.is-ocr {
      background: var(--accent-soft);
      border-color: rgba(193, 212, 240, 0.85);
      color: var(--accent);
    }

    .status-tag.is-evidence {
      background: var(--ok-soft);
      border-color: rgba(186, 219, 208, 0.85);
      color: var(--ok);
    }

    .status-tag.is-warn {
      background: var(--warn-soft);
      border-color: rgba(232, 210, 171, 0.85);
      color: var(--warn);
    }

    .card-sub {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      font-size: 11.5px;
      color: var(--ink-muted);
      min-height: 16px;
    }

    .card-metric {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .card-metric.is-pass { color: var(--ink-regular); }
    .card-metric.is-warn { color: var(--warn); }
    .card-metric.is-fail { color: var(--drop); }
    .card-metric.is-faint { color: var(--ink-faint); }

    .rail-empty {
      padding: 28px 16px;
      text-align: center;
      color: var(--ink-faint);
      font-size: 12px;
    }

    /* 右侧主检视台。 */
    .stage {
      min-height: 0;
      display: flex;
      flex-direction: column;
      background: var(--bg);
    }

    .stage-body {
      flex: 1;
      min-height: 0;
      overflow-y: auto;
      padding: 12px 18px 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    /* 精密光学暗房检视卡：禁止被外层 flex 压缩裁切。 */
    .darkroom-card {
      flex: none;
      background: var(--darkroom-shell);
      border: 1px solid var(--darkroom-border);
      border-radius: 12px;
      overflow: hidden;
      box-shadow: var(--shadow-darkroom);
    }

    .darkroom-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      min-height: 40px;
      padding: 6px 14px;
      background: linear-gradient(180deg, #192333 0%, #141c29 100%);
      border-bottom: 1px solid var(--darkroom-line);
    }

    .darkroom-title-group {
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
      flex-wrap: wrap;
    }

    .darkroom-frame-id {
      font-size: 14px;
      font-weight: 600;
      color: var(--darkroom-ink);
      display: inline-flex;
      align-items: baseline;
      gap: 3px;
    }

    .darkroom-frame-num {
      font-size: 15px;
      font-weight: 700;
      color: #ffffff;
    }

    .darkroom-badge {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 22px;
      padding: 0 9px;
      border-radius: 999px;
      font-size: 11.5px;
      font-weight: 600;
    }

    .darkroom-badge::before {
      content: "";
      width: 5px;
      height: 5px;
      border-radius: 50%;
      background: currentColor;
    }

    .darkroom-badge.is-evidence {
      background: rgba(35, 122, 94, 0.25);
      color: #6ee7b7;
      border: 1px solid rgba(110, 231, 183, 0.3);
    }

    .darkroom-badge.is-ocr {
      background: rgba(55, 109, 202, 0.28);
      color: #93c5fd;
      border: 1px solid rgba(147, 197, 253, 0.32);
    }

    .darkroom-badge.is-warn {
      background: rgba(167, 111, 31, 0.28);
      color: #fcd34d;
      border: 1px solid rgba(252, 211, 77, 0.32);
    }

    .darkroom-badge.is-drop {
      background: rgba(181, 78, 75, 0.26);
      color: #fca5a5;
      border: 1px solid rgba(252, 165, 165, 0.3);
    }

    .darkroom-meta {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      font-size: 11.5px;
      color: var(--darkroom-muted);
    }

    .darkroom-meta-sep {
      color: rgba(143, 161, 185, 0.36);
    }

    .darkroom-tools {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      max-width: 100%;
    }

    .glass-bar {
      display: inline-flex;
      align-items: center;
      padding: 3px;
      border-radius: 8px;
      background: rgba(7, 9, 13, 0.65);
      border: 1px solid rgba(255, 255, 255, 0.09);
      gap: 2px;
    }

    #layer-controls {
      max-width: 100%;
      flex-wrap: wrap;
    }

    .glass-btn {
      height: 26px;
      padding: 0 10px;
      border: 0;
      border-radius: 6px;
      background: transparent;
      color: rgba(226, 232, 240, 0.76);
      font: inherit;
      font-size: 11.5px;
      font-weight: 500;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
      transition: background-color 140ms var(--ease), color 140ms var(--ease), box-shadow 140ms var(--ease);
    }

    .glass-btn:hover:not(:disabled) {
      color: #ffffff;
      background: rgba(255, 255, 255, 0.09);
    }

    .glass-btn.active {
      background: rgba(59, 130, 246, 0.28);
      color: #dbeafe;
      font-weight: 600;
      box-shadow: inset 0 0 0 1px rgba(96, 165, 250, 0.44);
    }

    .glass-btn.is-det2-toggle.active {
      background: rgba(139, 92, 246, 0.26);
      color: #ddd6fe;
      box-shadow: inset 0 0 0 1px rgba(167, 139, 250, 0.45);
    }

    .glass-btn.is-ocr-toggle.active {
      background: rgba(16, 185, 129, 0.24);
      color: #a7f3d0;
      box-shadow: inset 0 0 0 1px rgba(52, 211, 153, 0.46);
    }

    .glass-btn:disabled {
      color: rgba(143, 161, 185, 0.44);
      cursor: default;
    }

    .toggle-dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: currentColor;
      opacity: 0.35;
      transition: opacity 140ms var(--ease), transform 140ms var(--ease);
    }

    .glass-btn.active .toggle-dot {
      opacity: 1;
      box-shadow: 0 0 6px currentColor;
    }

    .darkroom-canvas {
      --roi-max-h: clamp(136px, calc(100dvh - 320px), 360px);
      background: radial-gradient(ellipse at 50% 0%, #101520 0%, var(--darkroom-canvas) 62%);
      padding: 10px 14px 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .darkroom-canvas.has-ocr {
      --roi-max-h: clamp(120px, calc(100dvh - 392px), 340px);
    }

    .darkroom-canvas.has-baseline {
      --roi-max-h: clamp(96px, calc((100dvh - 364px) / 2), 260px);
    }

    .darkroom-canvas.has-baseline.has-ocr {
      --roi-max-h: clamp(78px, calc((100dvh - 448px) / 2), 250px);
    }

    .frame-figure {
      margin: 0;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .frame-caption {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      font-size: 11.5px;
      line-height: 1.3;
      color: var(--darkroom-muted);
    }

    .caption-left {
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .caption-label {
      color: var(--darkroom-ink);
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }

    .caption-pill {
      display: inline-flex;
      align-items: center;
      height: 19px;
      padding: 0 7px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 500;
      background: rgba(56, 189, 248, 0.14);
      color: #7dd3fc;
      border: 1px solid rgba(125, 211, 252, 0.25);
    }

    .darkroom-jump {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      height: 20px;
      border: 1px solid rgba(147, 197, 253, 0.32);
      border-radius: 5px;
      padding: 0 7px;
      background: rgba(55, 109, 202, 0.2);
      color: #93c5fd;
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease), color 120ms var(--ease);
    }

    .darkroom-jump:hover {
      background: rgba(55, 109, 202, 0.36);
      border-color: rgba(147, 197, 253, 0.62);
      color: #dbeafe;
    }

    .roi-viewport {
      position: relative;
      border-radius: 6px;
      overflow: hidden;
      background: #030508;
      border: 1px solid rgba(255, 255, 255, 0.1);
      box-shadow: inset 0 0 0 1px rgba(0, 0, 0, 0.5);
    }

    .roi-viewport.loupe-ready {
      cursor: crosshair;
    }

    .roi-viewport.loupe-active {
      cursor: none;
    }

    .roi-stage {
      width: 100%;
      display: flex;
      justify-content: center;
      transition: transform 220ms var(--ease);
      transform-origin: center center;
    }

    .roi-stage.is-rotated {
      transform: rotate(180deg);
    }

    .roi-svg {
      display: block;
      width: min(100%, calc(var(--roi-max-h) * var(--roi-ratio, 6.6667)));
      height: auto;
      user-select: none;
    }

    .svg-motion-box {
      fill: rgba(56, 152, 255, 0.07);
      stroke: #4ea3ff;
      stroke-width: 1.5;
      stroke-dasharray: 6 4;
      vector-effect: non-scaling-stroke;
      pointer-events: none;
    }

    .svg-edge-line {
      stroke: #34d399;
      stroke-width: 1.5;
      stroke-dasharray: 4 3;
      vector-effect: non-scaling-stroke;
      pointer-events: none;
    }

    .svg-edge-hit {
      fill: rgba(248, 113, 113, 0.2);
      stroke: #f87171;
      stroke-width: 2;
      vector-effect: non-scaling-stroke;
      pointer-events: none;
    }

    .svg-comp-box {
      fill: rgba(56, 189, 248, 0.05);
      stroke: #38bdf8;
      stroke-width: 1.3;
      vector-effect: non-scaling-stroke;
      pointer-events: none;
    }

    .svg-cluster-box {
      fill: rgba(56, 189, 248, 0.09);
      stroke: #38bdf8;
      stroke-width: 1.8;
      stroke-dasharray: 6 4;
      vector-effect: non-scaling-stroke;
      pointer-events: none;
    }

    .svg-ocr-box {
      fill: rgba(59, 130, 246, 0.14);
      stroke: #60a5fa;
      stroke-width: 1.6;
      vector-effect: non-scaling-stroke;
      cursor: pointer;
      transition: fill 100ms ease, stroke 100ms ease, stroke-width 100ms ease;
    }

    .svg-ocr-box.is-evidence {
      fill: rgba(16, 185, 129, 0.19);
      stroke: #34d399;
      stroke-width: 2;
    }

    .svg-ocr-box.is-filtered {
      fill: rgba(148, 163, 184, 0.11);
      stroke: #94a3b8;
      stroke-dasharray: 3 3;
    }

    .svg-ocr-box.is-highlight {
      stroke: #fbbf24;
      stroke-width: 2.8;
      fill: rgba(251, 191, 36, 0.26);
    }

    .svg-crop-band {
      fill: rgba(56, 189, 248, 0.045);
      stroke: rgba(56, 189, 248, 0.34);
      stroke-width: 1;
      stroke-dasharray: 4 4;
      vector-effect: non-scaling-stroke;
      pointer-events: none;
    }

    .svg-crop-group-bar {
      fill: none;
      stroke: #34d399;
      stroke-width: 2;
      stroke-linecap: round;
      stroke-linejoin: round;
      vector-effect: non-scaling-stroke;
    }

    .svg-gap-line {
      fill: none;
      stroke-width: 1.6;
      stroke-linecap: round;
      stroke-linejoin: round;
      vector-effect: non-scaling-stroke;
    }

    .svg-gap-line.is-merged {
      stroke: #34d399;
    }

    .svg-gap-line.is-split {
      stroke: #f87171;
      stroke-dasharray: 5 3;
    }

    .svg-gap-line.is-neutral {
      stroke: #94a3b8;
    }

    .svg-gap-cap {
      fill: none;
      stroke-width: 1.6;
      stroke-linecap: round;
      stroke-linejoin: round;
      vector-effect: non-scaling-stroke;
    }

    .svg-gap-cap.is-merged { stroke: #34d399; }
    .svg-gap-cap.is-split { stroke: #f87171; }
    .svg-gap-cap.is-neutral { stroke: #94a3b8; }

    .svg-det1-box {
      fill: rgba(56, 189, 248, 0.09);
      stroke: #38bdf8;
      stroke-width: 1.3;
      vector-effect: non-scaling-stroke;
    }

    .svg-group-box {
      fill: rgba(245, 158, 11, 0.06);
      stroke: #f59e0b;
      stroke-width: 1.8;
      stroke-dasharray: 5 3;
      vector-effect: non-scaling-stroke;
    }

    .svg-group-filtered {
      fill: rgba(148, 163, 184, 0.06);
      stroke: #94a3b8;
      stroke-width: 1.3;
      stroke-dasharray: 3 3;
      vector-effect: non-scaling-stroke;
    }

    .svg-det2-split-source, .svg-det2-split, .svg-det2-trimmed {
      fill: none;
      vector-effect: non-scaling-stroke;
    }

    .svg-det2-split-source {
      stroke: #94a3b8;
      stroke-width: 1.3;
      stroke-dasharray: 4 3;
    }

    .svg-det2-split {
      stroke: #2dd4bf;
      stroke-width: 1.7;
    }

    .svg-det2-trimmed {
      stroke: #fbbf24;
      stroke-width: 1.7;
    }

    .svg-det2-source {
      fill: rgba(148, 163, 184, 0.06);
      stroke: #94a3b8;
      stroke-width: 1.2;
      stroke-dasharray: 3 3;
      vector-effect: non-scaling-stroke;
    }

    .svg-det2-raw, .svg-det2-box {
      fill: rgba(56, 189, 248, 0.13);
      stroke: #38bdf8;
      stroke-width: 1.6;
      vector-effect: non-scaling-stroke;
    }

    .svg-det2-merged {
      fill: rgba(167, 139, 250, 0.18);
      stroke: #a78bfa;
      stroke-width: 2;
      vector-effect: non-scaling-stroke;
    }

    .svg-det2-skipped {
      fill: rgba(248, 113, 113, 0.15);
      stroke: #f87171;
      stroke-width: 1.6;
      stroke-dasharray: 4 3;
      vector-effect: non-scaling-stroke;
    }

    /* 暗房底部图例与快捷翻帧条。 */
    .darkroom-footer {
      min-height: 30px;
      padding: 4px 14px;
      background: var(--darkroom-footer);
      border-top: 1px solid var(--darkroom-line);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      font-size: 11px;
      color: var(--darkroom-muted);
    }

    .legend-list {
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
    }

    .legend-item {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
    }

    .legend-swatch {
      width: 11px;
      height: 9px;
      border-radius: 2px;
      display: inline-block;
      flex: none;
    }

    .legend-swatch.is-motion {
      border: 1.5px dashed #4ea3ff;
      background: rgba(56, 152, 255, 0.16);
    }

    .legend-swatch.is-comp {
      border: 1.5px solid #38bdf8;
      background: rgba(56, 189, 248, 0.12);
    }

    .legend-swatch.is-cluster {
      border: 1.5px dashed #38bdf8;
      background: rgba(56, 189, 248, 0.14);
    }

    .legend-swatch.is-edge-line {
      width: 10px;
      height: 0;
      border-top: 2px dashed #34d399;
      border-radius: 0;
    }

    .legend-swatch.is-edge-hit {
      border: 1.5px solid #f87171;
      background: rgba(248, 113, 113, 0.25);
    }

    .legend-swatch.is-ocr-evidence {
      border: 1.5px solid #34d399;
      background: rgba(16, 185, 129, 0.25);
    }

    .legend-swatch.is-ocr-adopted {
      border: 1.5px solid #60a5fa;
      background: rgba(59, 130, 246, 0.22);
    }

    .legend-swatch.is-ocr-filtered {
      border: 1.5px dashed #94a3b8;
      background: rgba(148, 163, 184, 0.16);
    }

    .legend-swatch.is-det1 {
      border: 1.5px solid #38bdf8;
      background: rgba(56, 189, 248, 0.16);
    }

    .legend-swatch.is-group {
      border: 1.5px dashed #f59e0b;
      background: rgba(245, 158, 11, 0.14);
    }

    .legend-swatch.is-group-filtered {
      border: 1.5px dashed #94a3b8;
      background: rgba(148, 163, 184, 0.12);
    }

    .legend-swatch.is-crop {
      border: 1.5px dashed rgba(56, 189, 248, 0.65);
      background: rgba(56, 189, 248, 0.09);
    }

    .legend-swatch.is-crop-group {
      width: 12px;
      height: 5px;
      border-top: 2px solid #34d399;
      border-left: 1.5px solid #34d399;
      border-right: 1.5px solid #34d399;
      border-radius: 1px 1px 0 0;
    }

    .legend-swatch.is-gap-merged {
      width: 12px;
      height: 0;
      border-top: 2px solid #34d399;
      border-radius: 0;
    }

    .legend-swatch.is-gap-split {
      width: 12px;
      height: 0;
      border-top: 2px dashed #f87171;
      border-radius: 0;
    }

    .legend-params {
      margin-left: 6px;
      padding-left: 10px;
      border-left: 1px solid var(--darkroom-border);
      color: var(--darkroom-muted);
      font-size: 11px;
    }

    .legend-swatch.is-det2-merged {
      border: 1.5px solid #a78bfa;
      background: rgba(167, 139, 250, 0.24);
    }

    .legend-swatch.is-det2-split-source {
      border: 1.5px dashed #94a3b8;
    }

    .legend-swatch.is-det2-split {
      border: 1.5px solid #2dd4bf;
    }

    .legend-swatch.is-det2-trimmed {
      border: 1.5px solid #fbbf24;
    }

    .legend-swatch.is-det2-source {
      border: 1.5px dashed #94a3b8;
      background: rgba(148, 163, 184, 0.14);
    }

    .legend-swatch.is-det2-skipped {
      border: 1.5px dashed #f87171;
      background: rgba(248, 113, 113, 0.2);
    }

    .darkroom-footer-right {
      display: inline-flex;
      align-items: center;
      gap: 10px;
      margin-left: auto;
    }

    .darkroom-stepper {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px;
      border-radius: 6px;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid rgba(255, 255, 255, 0.08);
    }

    .step-mini-btn {
      width: 22px;
      height: 20px;
      border: 0;
      border-radius: 4px;
      background: transparent;
      color: var(--darkroom-ink);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      padding: 0;
      transition: background-color 120ms var(--ease);
    }

    .step-mini-btn:hover:not(:disabled) {
      background: rgba(255, 255, 255, 0.12);
    }

    .step-mini-btn:disabled {
      opacity: 0.3;
      cursor: default;
    }

    .step-counter {
      font-size: 11px;
      color: var(--darkroom-muted);
      padding: 0 5px;
    }

    /* 悬浮纯前端光学放大镜（兼容 file://，不依赖 canvas 读像素）。 */
    .optical-loupe {
      position: fixed;
      top: 0;
      left: 0;
      width: 176px;
      height: 176px;
      margin-left: -88px;
      margin-top: -88px;
      border-radius: 50%;
      overflow: hidden;
      pointer-events: none;
      z-index: 4000;
      opacity: 0;
      transform: scale(0.92);
      transition: opacity 90ms ease, transform 90ms ease;
      background: #07090d;
      box-shadow:
        0 18px 46px rgba(0, 0, 0, 0.68),
        0 0 0 1.5px rgba(255, 255, 255, 0.28),
        0 0 0 4px rgba(15, 23, 42, 0.55),
        inset 0 0 18px rgba(0, 0, 0, 0.5);
    }

    .optical-loupe.visible {
      opacity: 1;
      transform: scale(1);
    }

    .loupe-img {
      position: absolute;
      top: 0;
      left: 0;
      transform-origin: 0 0;
      max-width: none;
      user-select: none;
      pointer-events: none;
    }

    .loupe-reticle {
      position: absolute;
      inset: 0;
      pointer-events: none;
    }

    .loupe-mag {
      position: absolute;
      bottom: 8px;
      left: 50%;
      transform: translateX(-50%);
      padding: 1px 7px;
      border-radius: 999px;
      background: rgba(8, 12, 20, 0.85);
      border: 1px solid rgba(147, 197, 253, 0.42);
      color: #93c5fd;
      font-size: 10.5px;
      font-weight: 600;
    }

    /* 图像下方精密读数仪：禁止被外层 flex 压缩裁切。 */
    .readout-card {
      flex: none;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      box-shadow: var(--shadow-card);
    }

    .stage-trace {
      padding: 7px 14px;
      background: var(--surface-subtle);
      border-bottom: 1px solid var(--border-soft);
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
      font-size: 11.5px;
    }

    .trace-step {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 2px 8px;
      border-radius: 6px;
      border: 1px solid var(--border-soft);
      background: var(--surface);
      color: var(--ink-muted);
      white-space: nowrap;
    }

    .trace-step.is-pass {
      border-color: rgba(186, 219, 208, 0.9);
      background: rgba(233, 244, 240, 0.55);
      color: var(--ok);
    }

    .trace-step.is-warn {
      border-color: rgba(232, 210, 171, 0.9);
      background: rgba(250, 243, 230, 0.72);
      color: var(--warn);
    }

    .trace-step.is-fail {
      border-color: rgba(235, 202, 201, 0.9);
      background: rgba(250, 239, 238, 0.8);
      color: var(--drop);
    }

    .trace-step.is-accent {
      border-color: var(--accent-border);
      background: rgba(235, 241, 251, 0.72);
      color: var(--accent-dark);
    }

    .trace-step.is-skip {
      opacity: 0.58;
      background: transparent;
      border-style: dashed;
    }

    .trace-step-name {
      font-weight: 600;
    }

    .trace-step-detail {
      opacity: 0.88;
    }

    .trace-arrow {
      color: var(--border-strong);
      flex: none;
      display: inline-flex;
      align-items: center;
    }

    /* 使用 1px gap 背景色实现无双线、无断边的等宽网格。 */
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 1px;
      background: var(--border-soft);
    }

    .kpi-cell {
      background: var(--surface);
      padding: 9px 15px 10px;
      display: flex;
      flex-direction: column;
      gap: 3px;
      min-width: 0;
    }

    .kpi-head {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8px;
    }

    .kpi-label {
      font-size: 11.5px;
      font-weight: 500;
      color: var(--ink-muted);
    }

    .kpi-limit {
      font-size: 11px;
      color: var(--ink-faint);
      white-space: nowrap;
    }

    .kpi-value {
      font-size: 18px;
      font-weight: 700;
      line-height: 1.25;
      color: var(--ink);
      letter-spacing: -0.015em;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      display: flex;
      align-items: center;
      gap: 6px;
    }

    .kpi-value.is-ok { color: var(--ok); }
    .kpi-value.is-accent { color: var(--accent); }
    .kpi-value.is-warn { color: var(--warn); }
    .kpi-value.is-drop { color: var(--drop); }

    .kpi-unit {
      font-family: var(--sans);
      font-size: 13px;
      font-weight: 500;
      color: var(--ink-muted);
      margin-left: 1px;
    }

    .kpi-meter {
      position: relative;
      height: 4px;
      border-radius: 999px;
      background: var(--surface-muted);
      overflow: visible;
      margin-top: 2px;
    }

    .kpi-meter-fill {
      height: 100%;
      border-radius: 999px;
      background: var(--accent);
      transition: width 180ms var(--ease);
    }

    .kpi-meter-fill.is-ok { background: var(--ok); }
    .kpi-meter-fill.is-warn { background: #d49533; }
    .kpi-meter-fill.is-drop { background: var(--drop); }

    .kpi-meter-tick {
      position: absolute;
      top: -2px;
      bottom: -2px;
      width: 1.5px;
      background: var(--ink-regular);
      opacity: 0.45;
      border-radius: 1px;
    }

    .kpi-sub {
      margin-top: auto;
      padding-top: 2px;
      font-size: 11.5px;
      color: var(--ink-faint);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .inline-jump-pill {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      height: 23px;
      padding: 0 7px;
      border-radius: 5px;
      border: 1px solid var(--accent-border);
      background: var(--accent-soft);
      color: var(--accent-dark);
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease);
    }

    .inline-jump-pill:hover {
      background: #dce8fa;
      border-color: var(--accent);
    }

    /* 本帧 OCR 识别条。 */
    .ocr-strip {
      padding: 9px 15px 11px;
      background: var(--surface-subtle);
      border-top: 1px solid var(--border-soft);
      display: flex;
      flex-direction: column;
      gap: 7px;
    }

    .ocr-strip-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }

    .ocr-strip-left {
      display: inline-flex;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 4px 10px;
    }

    .ocr-strip-title {
      font-size: 12px;
      font-weight: 700;
      color: var(--ink);
    }

    .ocr-strip-summary {
      font-size: 11.5px;
      color: var(--ink-muted);
    }

    .ocr-strip-summary strong {
      font-family: var(--mono);
      font-weight: 600;
      color: var(--ink-regular);
    }

    .ocr-line-list {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }

    .ocr-item {
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      min-height: 28px;
      padding: 3px 8px 3px 10px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--surface);
      font: inherit;
      font-size: 12px;
      color: inherit;
      cursor: pointer;
      overflow: hidden;
      transition: border-color 120ms var(--ease), background-color 120ms var(--ease), box-shadow 120ms var(--ease);
    }

    .ocr-item::before {
      content: "";
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      width: 3px;
      background: var(--accent);
    }

    .ocr-item:hover {
      border-color: var(--accent-border);
      background: #f5f9ff;
    }

    .ocr-item.is-evidence {
      border-color: var(--ok-border);
      background: #f4faf7;
    }

    .ocr-item.is-evidence::before {
      background: var(--ok);
    }

    .ocr-item.is-evidence:hover {
      background: var(--ok-soft);
    }

    .ocr-item.is-filtered {
      background: var(--surface);
      border-style: dashed;
      border-color: var(--border-strong);
    }

    .ocr-item.is-filtered::before {
      background: #9aa8bc;
    }

    .ocr-item.is-filtered .ocr-text {
      color: var(--ink-muted);
      text-decoration: line-through;
      text-decoration-color: rgba(97, 114, 136, 0.55);
    }

    .ocr-item.is-active {
      border-color: #d99b26;
      border-style: solid;
      background: #fffbf0;
      box-shadow: 0 0 0 2px rgba(251, 191, 36, 0.24);
    }

    .ocr-text {
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-weight: 700;
      font-size: 12.5px;
      color: var(--ink);
    }

    .ocr-conf {
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      color: var(--ink-muted);
      font-size: 11.5px;
    }

    .ocr-status {
      font-size: 11px;
      font-weight: 600;
      color: var(--ink-muted);
      padding: 1px 6px;
      border-radius: 4px;
      background: var(--surface-muted);
    }

    .ocr-item.is-evidence .ocr-status {
      background: rgba(35, 122, 94, 0.14);
      color: var(--ok);
    }

    .ocr-item:not(.is-evidence):not(.is-filtered) .ocr-status {
      background: var(--accent-soft);
      color: var(--accent);
    }

    /* OCR 终选面板。 */
    .final-stack {
      flex: none;
      display: flex;
      flex-direction: column;
      gap: 12px;
      max-width: 1240px;
      width: 100%;
      margin: 0 auto;
    }

    .banner {
      flex: none;
      padding: 9px 14px;
      border-radius: 10px;
      font-size: 12.5px;
      font-weight: 500;
      display: flex;
      align-items: center;
      gap: 9px;
    }

    .banner.is-warn {
      border: 1px solid var(--warn-border);
      background: var(--warn-soft);
      color: var(--warn);
    }

    .banner.is-drop {
      border: 1px solid var(--drop-border);
      background: var(--drop-soft);
      color: var(--drop);
    }

    .final-meta-bar {
      flex: none;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px 18px;
      padding: 10px 16px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      box-shadow: var(--shadow-card);
    }

    .final-meta-item {
      display: inline-flex;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 4px 8px;
      font-size: 12px;
    }

    .final-meta-item + .final-meta-item {
      padding-left: 18px;
      border-left: 1px solid var(--border-soft);
    }

    .final-meta-label {
      font-weight: 500;
      color: var(--ink-muted);
    }

    .final-meta-value {
      font-size: 12.5px;
      font-weight: 700;
      color: var(--ink);
    }

    .final-meta-value.is-ok { color: var(--ok); }
    .final-meta-value.is-warn { color: var(--warn); }
    .final-meta-value.is-drop { color: var(--drop); }
    .final-meta-value.is-accent { color: var(--accent-dark); }

    .final-meta-stage-label {
      font-family: var(--sans);
      font-weight: 500;
      color: var(--ink-muted);
    }

    .final-meta-stage-sep {
      color: var(--border-strong);
      font-weight: 400;
    }

    .final-meta-sub {
      font-size: 11.5px;
      color: var(--ink-muted);
      padding: 1px 6px;
      border-radius: 999px;
      background: var(--surface-muted);
    }

    .final-card {
      flex: none;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      box-shadow: var(--shadow-card);
    }

    .final-card-header {
      padding: 10px 16px;
      background: var(--surface);
      border-bottom: 1px solid var(--border-soft);
      display: flex;
      align-items: center;
      justify-content: flex-start;
      flex-wrap: wrap;
      gap: 6px 14px;
    }

    .final-card-title {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      font-size: 14px;
      font-weight: 700;
      color: var(--ink);
      letter-spacing: -0.01em;
    }

    .final-card-title::before {
      content: "";
      width: 3px;
      height: 13px;
      border-radius: 2px;
      background: var(--accent);
      flex: none;
    }

    .final-card-meta {
      padding-left: 14px;
      border-left: 1px solid var(--border);
      font-size: 12px;
      font-weight: 500;
      color: var(--ink-muted);
    }

    .final-card-body {
      padding: 14px 16px;
    }

    .jump-pill {
      display: inline-flex;
      align-items: center;
      gap: 2px;
      height: 21px;
      padding: 0 6px;
      border-radius: 5px;
      border: 1px solid var(--accent-border);
      background: var(--accent-soft);
      color: var(--accent-dark);
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease), color 120ms var(--ease);
    }

    .jump-pill:hover {
      background: #dce8fa;
      border-color: var(--accent);
    }

    /* 密集表格与结果卡内的来源帧号默认克制灰白，悬停再亮蓝，避免抢夺胜出结果焦点。 */
    .vote-table .jump-pill,
    .overview-result-frames .jump-pill {
      border-color: var(--border);
      background: var(--surface-subtle);
      color: var(--ink-regular);
      font-weight: 500;
    }

    .vote-table .jump-pill:hover,
    .overview-result-frames .jump-pill:hover {
      background: var(--accent-soft);
      border-color: var(--accent-border);
      color: var(--accent-dark);
    }

    .vote-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }

    .vote-table th {
      text-align: left;
      padding: 8px 14px;
      border-bottom: 1px solid var(--border);
      color: #4a5c73;
      font-weight: 600;
      font-size: 11.5px;
      background: #f4f7fb;
      white-space: nowrap;
    }

    .vote-table td {
      padding: 7.5px 14px;
      border-bottom: 1px solid var(--border-soft);
      vertical-align: middle;
    }

    .vote-table tbody tr:last-child td {
      border-bottom: 0;
    }

    .vote-table tbody tr:hover td {
      background: #f5f8fd;
    }

    .vote-table tbody tr.is-winner-row td {
      background: rgba(232, 245, 240, 0.42);
    }

    .vote-table tbody tr.is-winner-row:hover td {
      background: rgba(232, 245, 240, 0.68);
    }

    .vote-table tbody tr.is-muted-row td {
      color: var(--ink-muted);
      background: rgba(247, 249, 252, 0.55);
    }

    .vote-table.orient-table {
      table-layout: fixed;
    }

    .vote-table.orient-table th:nth-child(1) { width: 12%; }
    .vote-table.orient-table th:nth-child(2) { width: 10%; }
    .vote-table.orient-table th:nth-child(3) { width: 24%; }
    .vote-table.orient-table th:nth-child(4) { width: 12%; text-align: right; }
    .vote-table.orient-table td:nth-child(4) { text-align: right; }
    .vote-table.orient-table th:nth-child(5) { width: 42%; padding-left: 28px; }
    .vote-table.orient-table td:nth-child(5) { padding-left: 28px; }

    .vote-table.candidate-table th:nth-child(-n+4),
    .vote-table.candidate-table td:nth-child(-n+4) {
      width: 1%;
      white-space: nowrap;
    }

    .vote-table.candidate-table th:nth-child(4),
    .vote-table.candidate-table td:nth-child(4) {
      text-align: right;
      padding-right: 20px;
    }

    .vote-table tbody tr.orient-toggle-row td {
      padding: 0;
      background: var(--surface-subtle);
    }

    .orient-toggle-btn {
      width: 100%;
      border: 0;
      background: transparent;
      padding: 7px 14px;
      color: var(--ink-muted);
      font: inherit;
      font-size: 11.5px;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: space-between;
      transition: background-color 120ms var(--ease), color 120ms var(--ease);
    }

    .orient-toggle-btn:hover {
      background: var(--surface-muted);
      color: var(--ink);
    }

    .orient-width-max {
      color: var(--ink);
      font-weight: 700;
    }

    .orient-reason {
      color: var(--ink-muted);
      font-size: 12px;
    }

    .vote-table tbody tr.is-cat-start td {
      border-top: 1px solid var(--border);
    }

    .vote-table tbody tr:first-child.is-cat-start td {
      border-top: 0;
    }

    .cat-badge {
      display: inline-flex;
      align-items: center;
      height: 20px;
      padding: 0 7px;
      border-radius: 5px;
      background: var(--surface-muted);
      border: 1px solid var(--border);
      color: var(--ink-regular);
      font-size: 11px;
      font-weight: 600;
      white-space: nowrap;
    }

    .vote-cand {
      display: inline-flex;
      align-items: center;
      gap: 7px;
    }

    .vote-winner-text {
      color: var(--ok);
      font-weight: 700;
    }

    .winner-pill {
      display: inline-flex;
      align-items: center;
      flex: none;
      gap: 3px;
      height: 18px;
      padding: 0 6px;
      border-radius: 999px;
      background: var(--ok-soft);
      border: 1px solid var(--ok-border);
      white-space: nowrap;
      color: var(--ok);
      font-size: 10.5px;
      font-weight: 600;
    }

    .vote-bar-cell {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      min-width: 82px;
    }

    .vote-bar-track {
      display: inline-flex;
      align-items: center;
      width: 54px;
      height: 5px;
      border-radius: 999px;
      background: #e8eef6;
      overflow: hidden;
    }

    .vote-bar-fill {
      display: block;
      height: 100%;
      border-radius: 999px;
      background: #9fb2ca;
    }

    .vote-bar-fill.is-winner {
      background: var(--ok);
    }

    .frame-links {
      display: inline-flex;
      flex-wrap: wrap;
      gap: 4px;
    }

    /* 周期总览：5 块紧凑分层卡片沿流水线自上而下排布。 */
    .overview-panel {
      overflow: auto;
      padding: 14px 20px 28px;
    }

    .overview-grid {
      display: flex;
      flex-direction: column;
      gap: 12px;
      width: 100%;
      max-width: 1360px;
      margin: 0 auto;
    }

    .overview-section-head {
      display: flex;
      align-items: center;
      justify-content: flex-start;
      flex-wrap: wrap;
      gap: 6px 14px;
      padding: 10px 16px;
      background: var(--surface);
      border-bottom: 1px solid var(--border-soft);
    }

    .overview-section-title {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      margin: 0;
      font-size: 14.5px;
      font-weight: 700;
      color: var(--ink);
      letter-spacing: -0.01em;
    }

    .overview-section-num {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      height: 20px;
      padding: 0 6px;
      border-radius: 5px;
      background: var(--accent-soft);
      border: 1px solid rgba(55, 109, 202, 0.2);
      font-family: var(--mono);
      font-size: 11px;
      font-weight: 700;
      color: var(--accent-dark);
      letter-spacing: 0.02em;
    }

    .overview-section-meta {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px 10px;
      padding-left: 14px;
      border-left: 1px solid var(--border);
      font-size: 12px;
      font-weight: 500;
      color: var(--ink-muted);
    }

    .overview-section-meta .fact-group + .fact-group::before {
      content: "·";
      color: var(--border-strong);
      margin-right: 6px;
    }

    .overview-card {
      min-width: 0;
      display: flex;
      flex-direction: column;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      box-shadow: var(--shadow-card);
    }

    /* 01 区：本轮识别结果与频率独立卡片。 */
    .overview-result-band {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px 18px;
      padding: 12px 16px;
      background: linear-gradient(180deg, #fbfdff 0%, #ffffff 100%);
    }

    .overview-result-main {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .overview-result-status {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px 10px;
    }

    .overview-reason {
      font-size: 12.5px;
      font-weight: 500;
      overflow-wrap: anywhere;
    }

    .overview-reason.is-warn { color: var(--warn); }
    .overview-reason.is-drop { color: var(--drop); }

    .overview-results {
      display: flex;
      flex-wrap: wrap;
      gap: 7px 8px;
      align-items: center;
    }

    .overview-results-empty {
      color: var(--ink-faint);
      font-size: 13px;
    }

    .overview-result-line {
      position: relative;
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      padding: 4px 8px 4px 11px;
      border-radius: 6px;
      border: 1px solid #d5e4dd;
      background: var(--surface);
      box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
      min-width: 0;
      max-width: 100%;
      overflow: hidden;
    }

    .overview-result-line::before {
      content: "";
      position: absolute;
      left: 0;
      top: 0;
      bottom: 0;
      width: 3px;
      background: var(--ok);
    }

    .overview-result-text {
      font-size: 13.5px;
      font-weight: 700;
      letter-spacing: 0.015em;
      color: var(--ink);
      overflow-wrap: break-word;
    }

    .overview-result-frames {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px;
    }

    .overview-freq-box {
      flex: none;
      min-width: 108px;
      align-self: stretch;
      display: flex;
      flex-direction: column;
      align-items: flex-end;
      justify-content: center;
      gap: 2px;
      padding-left: 16px;
      border-left: 1px solid var(--border-soft);
      white-space: nowrap;
    }

    .overview-freq-val {
      font-size: 18px;
      font-weight: 700;
      color: var(--ink);
      line-height: 1.2;
      letter-spacing: -0.015em;
    }

    .overview-freq-val.is-empty {
      color: var(--ink-faint);
      font-weight: 500;
    }

    .overview-freq-unit {
      font-family: var(--sans);
      font-size: 12px;
      font-weight: 500;
      color: var(--ink-muted);
    }

    /* 02 区：4×2 统一字号指标网格（末项方向判定跨 2 列，两行竖线严格对齐）。 */
    .overview-metrics-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      background: var(--border-soft);
      gap: 1px;
    }

    .overview-metric {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      justify-content: flex-start;
      min-width: 0;
      gap: 4px;
      padding: 11px 16px;
      background: var(--surface);
    }

    .overview-metric[data-metric="direction"] {
      grid-column: span 2;
    }

    .overview-metric-label {
      color: var(--ink-muted);
      font-size: 12px;
      font-weight: 600;
      line-height: 1.3;
    }

    .overview-metric-value {
      font-size: 21px;
      font-weight: 700;
      line-height: 1.22;
      color: var(--ink);
      letter-spacing: -0.02em;
      overflow-wrap: break-word;
    }

    .overview-metric-unit {
      font-family: var(--sans);
      font-size: 12.5px;
      font-weight: 500;
      color: var(--ink-muted);
      margin-left: 2px;
      letter-spacing: 0;
    }

    .overview-note {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px 6px;
      color: var(--ink-muted);
      font-size: 12px;
      font-weight: 500;
      line-height: 1.35;
      margin-top: 1px;
    }

    .overview-warn {
      padding: 1px 6px;
      border-radius: 5px;
      background: var(--warn-soft);
      border: 1px solid var(--warn-border);
      color: var(--warn);
    }

    .overview-metric-value.overview-warn {
      display: inline-block;
      padding: 0 7px;
      margin: -1px 0 -1px -1px;
      border-radius: 6px;
    }

    .overview-metric-value .overview-link {
      padding: 2px 6px;
      margin: -2px -6px;
      color: var(--ink);
    }

    .overview-metric-value .overview-link::after {
      content: "↗";
      font-size: 11px;
      font-weight: 600;
      color: var(--ink-faint);
      margin-left: 3px;
      transition: color 120ms var(--ease);
    }

    .overview-metric-value .overview-link:hover::after {
      color: var(--accent-dark);
    }

    .overview-table-wrap {
      overflow-x: auto;
    }

    .overview-table {
      width: 100%;
      border-collapse: separate;
      border-spacing: 0;
      color: var(--ink-regular);
      font-size: 12.5px;
    }

    .overview-table th {
      background: #f4f7fb;
      color: #4a5c73;
      font-size: 11.5px;
      font-weight: 600;
      padding: 8px 14px;
      border-bottom: 1px solid var(--border);
      text-align: left;
      white-space: nowrap;
    }

    .overview-table td {
      padding: 8px 14px;
      border-bottom: 1px solid var(--border-soft);
      text-align: left;
      vertical-align: middle;
    }

    .overview-table tbody tr:last-child td {
      border-bottom: 0;
    }

    .overview-table tbody tr:hover td {
      background: #f1f6fe;
    }

    .overview-table .is-muted {
      color: var(--ink-faint);
    }

    .overview-ledger {
      table-layout: fixed;
    }

    .overview-ledger th:nth-child(1) { width: 14%; }
    .overview-ledger th:nth-child(2) { width: 26%; }
    .overview-ledger th:nth-child(n+3) { width: 15%; }

    .overview-ledger th:nth-child(n+3),
    .overview-ledger td:nth-child(n+3) {
      text-align: right;
    }

    .overview-ledger th,
    .overview-ledger td {
      padding: 7.5px 16px;
    }

    .overview-ledger tbody tr:first-child td:first-child {
      font-weight: 600;
      color: var(--ink);
    }

    .overview-ledger .overview-link.is-count-pill {
      margin-right: -8px;
    }

    .overview-ledger tfoot td {
      border-top: 1px solid var(--border);
      border-bottom: 0;
      background: var(--surface-subtle);
      color: var(--ink);
      font-weight: 700;
    }

    .overview-table button {
      max-width: 100%;
    }

    .overview-qualified {
      min-width: 820px;
      table-layout: fixed;
    }

    .overview-qualified td {
      vertical-align: top;
    }

    .overview-qualified tbody tr:nth-child(even) td {
      background: rgba(246, 248, 252, 0.6);
    }

    .overview-qualified tbody tr:hover td {
      background: #eff5fe;
    }

    .overview-qualified th:nth-child(1) { width: 10%; }
    .overview-qualified th:nth-child(2) { width: 11%; }
    .overview-qualified th:nth-child(3) { width: 11%; }
    .overview-qualified th:nth-child(4) { width: 20%; }
    .overview-qualified th:nth-child(5) { width: 9%; }
    .overview-qualified th:nth-child(6) { width: 19%; }
    .overview-qualified th:nth-child(7) { width: 20%; }

    /* 表格与指标内的跳转按钮：默认使用正常深色字，悬停才浮现柔和蓝底。 */
    .overview-link {
      display: inline-flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 3px 6px;
      padding: 3px 6px;
      margin: -3px -6px;
      border: 1px solid transparent;
      border-radius: 6px;
      background: transparent;
      color: var(--ink);
      font: inherit;
      text-align: left;
      cursor: pointer;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease), color 120ms var(--ease);
    }

    .overview-link:hover {
      background: var(--accent-soft);
      border-color: var(--accent-border);
      color: var(--accent-dark);
    }

    .overview-link:focus-visible {
      outline-offset: 0;
    }

    .overview-link.overview-warn {
      margin: 0;
      padding: 2px 6px;
      background: var(--warn-soft);
      border-color: var(--warn-border);
      color: var(--warn);
    }

    .overview-link.overview-warn:hover {
      background: #f5e7cb;
      border-color: #d9b574;
      color: var(--warn);
    }

    /* 合格帧表格中的兜底位移改用左侧琥珀细标，保持与相邻行高一致。 */
    .overview-qualified .overview-link.overview-warn {
      padding: 2px 7px 2px 8px;
      margin: -2px -7px -2px -8px;
      border: 0;
      border-left: 2.5px solid #d49533;
      border-radius: 2px 6px 6px 2px;
      background: rgba(251, 244, 230, 0.78);
    }

    .overview-qualified .overview-link.overview-warn:hover {
      background: #f7ead1;
    }

    .overview-qualified .overview-link.overview-warn .overview-note {
      color: var(--warn);
      font-weight: 600;
    }

    .overview-link.is-count-pill {
      margin: 0;
      padding: 1px 8px;
      background: var(--accent-soft);
      border-color: var(--accent-border);
      color: var(--accent-dark);
      font-family: var(--mono);
      font-weight: 600;
    }

    .overview-link.is-count-pill:hover {
      background: #dce8fa;
      border-color: var(--accent);
    }

    .overview-cell-stack {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      gap: 4px;
    }

    .overview-frame-cell {
      display: inline-flex;
      flex-direction: column;
      align-items: flex-start;
      gap: 2px;
    }

    .overview-frame-head {
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }

    .overview-frame-num {
      font-weight: 700;
      color: var(--ink);
    }

    .overview-link:hover .overview-frame-num {
      color: var(--accent-dark);
    }

    .overview-phase-tag {
      display: inline-flex;
      align-items: center;
      height: 16px;
      padding: 0 5px;
      border-radius: 4px;
      font-size: 10px;
      font-weight: 600;
      background: var(--surface-muted);
      color: var(--ink-muted);
    }

    .overview-phase-tag.is-cold {
      background: var(--accent-soft);
      color: var(--accent-dark);
    }

    .overview-sub-btn {
      margin: 0;
      padding: 1px 8px;
      border-radius: 999px;
      font-size: 11px;
      background: var(--surface-muted);
      border-color: var(--border);
      color: var(--ink-muted);
    }

    .overview-orient-winner {
      color: var(--ok);
      font-weight: 600;
    }

    .overview-rec-lines {
      display: inline-flex;
      flex-wrap: wrap;
      gap: 4px;
      max-width: 100%;
    }

    .overview-rec-hit,
    .overview-rec-other {
      display: inline-flex;
      align-items: center;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 11.5px;
      line-height: 1.4;
      word-break: normal;
      overflow-wrap: break-word;
      max-width: 100%;
    }

    .overview-rec-hit {
      background: var(--ok-soft);
      border: 1px solid var(--ok-border);
      color: var(--ok);
      font-weight: 700;
    }

    .overview-rec-other {
      background: var(--surface-subtle);
      border: 1px solid var(--border-soft);
      color: var(--ink-faint);
    }

    .overview-rec-count {
      margin-left: 4px;
      font-size: 10.5px;
      font-weight: 600;
      opacity: 0.78;
    }

    /* 03 区：舒展等宽的水平漏斗步进条，区分主线保留与淘汰分流。 */
    .overview-flow {
      display: flex;
      align-items: stretch;
      flex-wrap: wrap;
      gap: 6px;
      padding: 10px 16px;
    }

    .overview-flow-item {
      flex: 1 1 104px;
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      justify-content: center;
      gap: 2px;
      min-height: 50px;
      padding: 7px 11px;
      border-radius: 8px;
      border: 1px solid var(--border-soft);
      background: var(--surface-subtle);
      color: var(--ink-regular);
      white-space: nowrap;
      margin: 0;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease), box-shadow 120ms var(--ease);
    }

    .overview-flow .overview-link.overview-flow-item {
      background: var(--surface);
      border-color: var(--border);
      box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
    }

    .overview-flow-item.tone-drop {
      background: #fdf8f8;
      border-color: #efdad9;
    }

    .overview-flow-item.tone-ok {
      background: #f7fcf9;
      border-color: #c9e3d8;
    }

    .overview-flow-item.tone-accent {
      background: #f7faff;
      border-color: #cadcf5;
    }

    .overview-flow-item.tone-warn {
      background: #fdfaf1;
      border-color: var(--warn-border);
    }

    .overview-flow-item.is-zero {
      opacity: 0.56;
    }

    .overview-flow .overview-link.overview-flow-item:hover {
      background: var(--accent-soft);
      border-color: var(--accent-border);
      color: var(--accent-dark);
      box-shadow: 0 2px 5px rgba(55, 109, 202, 0.09);
    }

    .overview-flow-label {
      font-size: 11.5px;
      font-weight: 500;
      color: var(--ink-muted);
      line-height: 1.25;
    }

    .overview-flow .overview-link.overview-flow-item:hover .overview-flow-label {
      color: var(--accent-dark);
    }

    .overview-flow-item strong {
      font-family: var(--mono);
      font-size: 17px;
      font-weight: 700;
      line-height: 1.2;
      color: var(--ink);
    }

    .overview-flow-item.tone-drop strong { color: var(--drop); }
    .overview-flow-item.tone-ok strong { color: var(--ok); }
    .overview-flow-item.tone-accent strong { color: var(--accent-dark); }
    .overview-flow-item.tone-warn strong { color: var(--warn); }

    .overview-flow-arrow {
      align-self: center;
      color: #b7c4d6;
      font-size: 11px;
      user-select: none;
    }

    .overview-health {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 4px 6px;
      font-size: 12px;
      font-weight: 500;
      color: var(--ink-muted);
    }

    .overview-hardware.banner {
      padding: 9px 16px;
    }

    .frame-phase-divider {
      display: flex;
      align-items: center;
      gap: 8px;
      margin: 3px 4px;
      color: var(--ink-muted);
      font-size: 11px;
    }

    .frame-phase-divider::before, .frame-phase-divider::after {
      content: "";
      height: 1px;
      background: var(--border);
      flex: 1;
    }

    .card-time {
      flex: none;
      color: var(--ink-muted);
    }

    .empty-state {
      flex: 1;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 10px;
      color: var(--ink-muted);
      font-size: 13.5px;
      padding: 36px;
      text-align: center;
    }

    .empty-state-icon {
      width: 48px;
      height: 48px;
      border-radius: 14px;
      background: var(--surface);
      border: 1px solid var(--border);
      color: var(--accent);
      display: inline-flex;
      align-items: center;
      justify-content: center;
      box-shadow: var(--shadow-card);
    }

    [hidden] { display: none !important; }

    @media (max-width: 1360px) {
      .brand-name { display: none; }
      .brand { padding-right: 8px; }
      .select { min-width: 196px; max-width: 304px; }
    }

    @media (max-width: 1080px) {
      .topbar {
        display: grid;
        grid-template-columns: auto minmax(0, 1fr) auto;
        height: auto;
        min-height: 52px;
        gap: 4px 8px;
        padding: 5px 12px;
      }
      .topbar-left { display: contents; }
      .switcher { min-width: 0; }
      .single-title { overflow: hidden; }
      .single-title > span:first-child { overflow: hidden; text-overflow: ellipsis; }
      .single-title-id { flex: none; }
      .topbar-divider { display: none; }
      .segmented { grid-column: 3; grid-row: 1; }
      .facts { grid-column: 1 / -1; grid-row: 2; }
      .workspace { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto minmax(0, 1fr); }
      .rail { max-height: min(34dvh, 360px); border-right: 0; border-bottom: 1px solid var(--border); }
      .stage-body { padding: 12px; }
      .overview-panel { padding: 12px; }
      .overview-grid { gap: 12px; }
      .overview-metrics-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }

    @media (max-width: 760px) {
      .topbar { grid-template-columns: auto minmax(0, 1fr); }
      .segmented { grid-column: 1 / -1; grid-row: 3; justify-self: start; }
      .overview-result-band { flex-direction: column; }
      .overview-freq-box {
        align-items: flex-start;
        padding-left: 0;
        padding-top: 8px;
        border-left: 0;
        border-top: 1px solid var(--border-soft);
        width: 100%;
      }
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        animation: none !important;
        transition: none !important;
      }
    }
  </style>
</head>
<body data-mode="__MODE__">
  <div class="shell">
    <header class="topbar">
      <div class="topbar-left">
        <div class="brand" aria-label="BeltVision 周期调试">
          <span class="brand-mark" aria-hidden="true"><span></span><span></span></span>
          <span class="brand-name">BeltVision</span>
        </div>

        <div class="switcher">
          <div id="cycle-nav-group" class="cycle-nav-group" hidden>
            <button id="prev-cycle" class="nav-step-btn" type="button" title="上一周期（更早）" aria-label="上一周期">
              <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                <path d="M10 3.5L5.5 8L10 12.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
              </svg>
            </button>
            <span class="select-wrap">
              <select id="cycle-select" class="select tnum" aria-label="选择周期"></select>
              <span class="select-chevron" aria-hidden="true">
                <svg width="13" height="13" viewBox="0 0 16 16" fill="none">
                  <path d="M4.2 6.2L8 10L11.8 6.2" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                </svg>
              </span>
            </span>
            <button id="next-cycle" class="nav-step-btn" type="button" title="下一周期（更新）" aria-label="下一周期">
              <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                <path d="M6 3.5L10.5 8L6 12.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
              </svg>
            </button>
          </div>
          <button id="reload-page" class="btn" type="button" hidden>
            <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path d="M13.5 8A5.5 5.5 0 1 1 11.9 4.1M13.5 2.5V5.5H10.5" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
            <span>刷新</span>
          </button>
          <span id="single-title" class="single-title tnum" hidden></span>
        </div>

        <span id="topbar-divider" class="topbar-divider" hidden></span>
        <div id="cycle-facts" class="facts tnum"></div>
      </div>

      <div class="segmented" role="tablist" aria-label="视图切换">
        <button id="tab-overview" class="seg-btn active" type="button" role="tab" aria-selected="true"
                aria-controls="overview-panel">
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <rect x="2.2" y="2.2" width="4.8" height="4.8" rx="1.2" stroke="currentColor" stroke-width="1.4"/>
            <rect x="9" y="2.2" width="4.8" height="4.8" rx="1.2" stroke="currentColor" stroke-width="1.4"/>
            <rect x="2.2" y="9" width="4.8" height="4.8" rx="1.2" stroke="currentColor" stroke-width="1.4"/>
            <rect x="9" y="9" width="4.8" height="4.8" rx="1.2" stroke="currentColor" stroke-width="1.4"/>
          </svg>
          <span>周期总览</span>
        </button>
        <button id="tab-frame" class="seg-btn" type="button" role="tab" aria-selected="false"
                aria-controls="frame-panel">
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <rect x="2" y="3" width="12" height="10" rx="2" stroke="currentColor" stroke-width="1.4"/>
            <path d="M5 6.5H11M5 9.5H8.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
          </svg>
          <span>帧级排查</span>
        </button>
        <button id="tab-ocr" class="seg-btn" type="button" role="tab" aria-selected="false"
                aria-controls="ocr-panel">
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M3 4.5H13M3 8H13M3 11.5H9.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
          </svg>
          <span>OCR 终选</span>
          <span id="ocr-review-dot" class="review-dot" hidden></span>
        </button>
      </div>
    </header>

    <div id="empty-state" class="empty-state" hidden>
      <span class="empty-state-icon" aria-hidden="true">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
          <rect x="3" y="5" width="18" height="14" rx="2.5" stroke="currentColor" stroke-width="1.8"/>
          <path d="M7 10H17M7 14H13" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>
        </svg>
      </span>
      <div id="empty-state-text">暂无周期调试记录。请在系统配置中开启「周期调试报告」并运行周期后按 F5 刷新。</div>
    </div>

    <main id="overview-panel" class="overview-panel stage-body" role="tabpanel" aria-labelledby="tab-overview" hidden></main>

    <main id="workspace" class="workspace" hidden>
      <aside class="rail" aria-label="逐帧列表">
        <div id="funnel-bar" class="funnel-bar" aria-hidden="true"></div>
        <div class="rail-header">
          <div class="rail-title-row">
            <span class="rail-title-left">
              <span class="rail-title">采集帧序列</span>
              <span id="rail-count" class="rail-count mono">0</span>
            </span>
            <button id="rail-reset" class="rail-reset" type="button" hidden>显示全部</button>
          </div>
          <div id="filter-bar" class="filter-bar" aria-label="周期阶段筛选"></div>
        </div>
        <div id="frame-list" class="frame-list" role="listbox" aria-label="采集帧列表"></div>
      </aside>

      <section class="stage" aria-label="单帧检验台">
        <div id="frame-panel" class="stage-body" role="tabpanel" aria-labelledby="tab-frame" hidden>
          <div id="frame-empty" class="rail-empty" hidden>本轮未采集到有效图像</div>
          <div class="darkroom-card">
            <div class="darkroom-bar">
              <div class="darkroom-title-group">
                <span id="current-title" class="darkroom-frame-id"></span>
                <span id="current-badge" class="darkroom-badge"></span>
                <span id="current-meta" class="darkroom-meta mono"></span>
              </div>
              <div class="darkroom-tools">
                <div id="source-controls" class="glass-bar" aria-label="图像源切换">
                  <button id="source-raw" class="glass-btn active" type="button" title="相机原始 ROI（快捷键 E）">原图</button>
                  <button id="source-enhanced" class="glass-btn" type="button" title="送入 OCR 的增强图（快捷键 E）">增强</button>
                </div>
                <div id="layer-controls" class="glass-bar" aria-label="阶段叠层切换">
                  <button id="layer-none" class="glass-btn" type="button" title="隐藏叠层（快捷键 1）">无</button>
                  <button id="layer-screen" class="glass-btn active" type="button" title="初筛与位移标注（快捷键 2）">初筛</button>
                  <button id="layer-det1" class="glass-btn" type="button" title="第一次检测与文字组（快捷键 3）">一检</button>
                  <button id="layer-det2-raw" class="glass-btn is-det2-toggle" type="button"
                          title="第二次检测原始框（快捷键 4）" disabled>二检</button>
                  <button id="layer-det2-split" class="glass-btn is-det2-toggle" type="button"
                          title="第二次检测拆框（快捷键 5）" disabled>拆框</button>
                  <button id="layer-det2" class="glass-btn is-det2-toggle" type="button"
                          title="第二次检测合框（快捷键 6）">合框</button>
                  <button id="layer-rec" class="glass-btn is-ocr-toggle" type="button"
                          title="文字识别与终选框（快捷键 7）">REC</button>
                </div>
                <div class="glass-bar" aria-label="光学辅助工具">
                  <button id="tool-loupe" class="glass-btn" type="button" title="精密光学放大镜（快捷键 Z，滚轮调倍）">
                    <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <circle cx="7" cy="7" r="4.5" stroke="currentColor" stroke-width="1.5"/>
                      <path d="M10.5 10.5L13.8 13.8" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
                    </svg>
                    <span id="tool-loupe-label">放大镜</span>
                  </button>
                  <button id="tool-rotate" class="glass-btn" type="button" title="180° 翻转查看倒置字符（快捷键 R）">
                    <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <path d="M13 8A5 5 0 1 1 11.4 4.3M13 2.5V5.2H10.3" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
                    </svg>
                    <span>180°</span>
                  </button>
                </div>
              </div>
            </div>

            <div id="darkroom-canvas" class="darkroom-canvas">
              <figure id="baseline-figure" class="frame-figure" hidden>
                <figcaption class="frame-caption">
                  <span class="caption-left">
                    <span class="caption-label">基准帧</span>
                    <button id="baseline-jump" class="darkroom-jump" type="button" title="跳转查看该基准帧"></button>
                  </span>
                </figcaption>
                <div id="baseline-viewport" class="roi-viewport">
                  <div id="baseline-stage" class="roi-stage">
                    <svg id="baseline-svg" class="roi-svg" viewBox="0 0 1280 192" role="img" aria-label="基准帧">
                      <image id="baseline-image" x="0" y="0" width="1280" height="192" />
                      <g id="baseline-overlay"></g>
                    </svg>
                  </div>
                </div>
              </figure>

              <figure class="frame-figure">
                <figcaption class="frame-caption">
                  <span class="caption-left">
                    <span id="current-figure-label" class="caption-label"></span>
                    <span id="current-figure-pill" class="caption-pill" hidden>新基准</span>
                  </span>
                </figcaption>
                <div id="current-viewport" class="roi-viewport">
                  <div id="current-stage" class="roi-stage">
                    <svg id="current-svg" class="roi-svg" viewBox="0 0 1280 192" role="img" aria-label="当前帧">
                      <image id="current-image" x="0" y="0" width="1280" height="192" />
                      <g id="current-overlay"></g>
                      <g id="current-ocr-label-layer"></g>
                    </svg>
                  </div>
                </div>
              </figure>
            </div>

            <div class="darkroom-footer">
              <div id="darkroom-legend" class="legend-list"></div>
              <div class="darkroom-footer-right">
                <div class="darkroom-stepper" aria-label="相邻帧切换">
                  <button id="step-prev-frame" class="step-mini-btn" type="button" title="上一帧（↑）" aria-label="上一帧">
                    <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <path d="M10 3.5L5.5 8L10 12.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                    </svg>
                  </button>
                  <span id="step-counter" class="step-counter mono">0 / 0</span>
                  <button id="step-next-frame" class="step-mini-btn" type="button" title="下一帧（↓）" aria-label="下一帧">
                    <svg width="12" height="12" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                      <path d="M6 3.5L10.5 8L6 12.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                    </svg>
                  </button>
                </div>
              </div>
            </div>
          </div>

          <div id="readout-card" class="readout-card"></div>
        </div>

        <div id="ocr-panel" class="stage-body" role="tabpanel" aria-labelledby="tab-ocr" hidden></div>
      </section>
    </main>
  </div>

  <div id="optical-loupe" class="optical-loupe" aria-hidden="true">
    <img id="loupe-img" class="loupe-img" alt="" />
    <svg class="loupe-reticle" viewBox="0 0 176 176" fill="none">
      <circle cx="88" cy="88" r="83" stroke="rgba(255,255,255,0.16)" stroke-width="1" stroke-dasharray="2 6"/>
      <line x1="88" y1="64" x2="88" y2="80" stroke="rgba(147,197,253,0.78)" stroke-width="1"/>
      <line x1="88" y1="96" x2="88" y2="112" stroke="rgba(147,197,253,0.78)" stroke-width="1"/>
      <line x1="64" y1="88" x2="80" y2="88" stroke="rgba(147,197,253,0.78)" stroke-width="1"/>
      <line x1="96" y1="88" x2="112" y2="88" stroke="rgba(147,197,253,0.78)" stroke-width="1"/>
      <circle cx="88" cy="88" r="2.2" stroke="rgba(147,197,253,0.9)" stroke-width="1"/>
    </svg>
    <span id="loupe-mag" class="loupe-mag mono">3.0×</span>
  </div>

  __DATA_SCRIPTS__
  <script>
    (() => {
      const MODE = document.body.dataset.mode;
      const SVG_NS = 'http://www.w3.org/2000/svg';
      const LOUPE_SIZE = 176;

      const STOP_REASON_LABELS = {
        qualified_frame_count: '满额停拍',
        capture_timeout: '采集超时',
        external_close: '外部关闭',
        frame_processing_failed: '初筛异常停拍',
        capture_failed: '采集失败',
        capture_settings_failed: '采集设置失败',
      };

      const STOP_REASON_SHORT = {
        qualified_frame_count: '满额',
        capture_timeout: '超时',
        external_close: '关闭',
        frame_processing_failed: '异常',
      };

      const DECISION_LABELS = {
        keep_first: '首帧基准',
        keep_shifted: '位移达标',
        keep_low_response: '低响应放行',
        keep_vertical_mismatch: '纵移放行',
        discard_insufficient_shift: '位移不足',
        keep_disabled: '过滤关闭',
      };

      const OCR_STATUS_LABELS = {
        evidence: '证据',
        adopted: '采纳',
        low_confidence: '低分',
        invalid_format: '格式',
        invalid_length: '长度',
        column_filtered: '归列',
        invalid_bbox: '无效框',
      };

      const state = {
        manifest: [],
        cycleIndex: 0,
        assetPrefix: '',
        report: null,
        framesByIndex: new Map(),
        framesById: new Map(),
        activeFilter: 'all',
        filteredFrames: [],
        selectedFrameIndex: null,
        activeTab: 'overview',
        imageSource: 'raw',
        activeLayer: 'screen',
        pinnedOcrIndex: null,
        hoveredOcrIndex: null,
        loupeEnabled: false,
        loupeZoom: 3.0,
        rotated: false,
        activeViewport: null,
        lastPointer: null,
        loadSequence: 0,
        dynamicScript: null,
      };

      const el = (id) => document.getElementById(id);

      function clearNode(node) {
        while (node.firstChild) node.removeChild(node.firstChild);
      }

      function createSvg(tag, attrs = {}) {
        const node = document.createElementNS(SVG_NS, tag);
        for (const [key, value] of Object.entries(attrs)) {
          node.setAttribute(key, String(value));
        }
        return node;
      }

      function createChevronRight(size = 11) {
        const svg = createSvg('svg', { width: size, height: size, viewBox: '0 0 16 16', fill: 'none', 'aria-hidden': 'true' });
        svg.append(createSvg('path', {
          d: 'M6 3.5L10.5 8L6 12.5',
          stroke: 'currentColor',
          'stroke-width': '1.6',
          'stroke-linecap': 'round',
          'stroke-linejoin': 'round',
        }));
        return svg;
      }

      function padFrame(index) {
        return String(index).padStart(2, '0');
      }

      function formatShortTime(text) {
        if (!text) return '';
        const match = String(text).match(/^\d{4}-(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})/);
        return match ? match[1] : String(text);
      }

      function formatMs(ms) {
        if (ms == null || !Number.isFinite(ms)) return '—';
        if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
        return `${Math.round(ms)}ms`;
      }

      function formatFrameTime(ms) {
        return Number.isFinite(ms) ? `+${(ms / 1000).toFixed(2)}s` : '—';
      }

      function countText(count) {
        return count == null ? '—' : String(count);
      }

      function formatSignedPx(value) {
        if (value == null || !Number.isFinite(value)) return '—';
        return `${value >= 0 ? '+' : ''}${value.toFixed(1)} px`;
      }

      function formatCompactSigned(value) {
        if (value == null || !Number.isFinite(value)) return '—';
        const rounded = Math.round(value);
        return `${rounded >= 0 ? '+' : ''}${rounded}px`;
      }

      function formatSignedFloat(value, digits = 2) {
        if (value == null || !Number.isFinite(value)) return '—';
        return `${value >= 0 ? '+' : ''}${value.toFixed(digits)}`;
      }

      function formatScore(value) {
        if (value == null || !Number.isFinite(value)) return '—';
        return value.toFixed(3);
      }

      function clampPercent(ratio) {
        if (!Number.isFinite(ratio)) return 0;
        return Math.max(0, Math.min(100, ratio * 100));
      }

      function frameMatchesFilter(frame, filterKey) {
        switch (filterKey) {
          case 'all': return true;
          case 'cold_start': return isColdFrame(frame);
          case 'qualified': return ['passed_screening', 'ocr', 'evidence'].includes(frame.stage_outcome);
          case 'dropped_no_text': return frame.stage_outcome === 'discard_no_text';
          case 'dropped_edge': return frame.stage_outcome === 'discard_edge';
          case 'dropped_displacement': return frame.stage_outcome === 'discard_displacement';
          case 'truncated': return frame.stage_outcome === 'truncated';
          case 'passed_screening': return frame.stage_outcome === 'passed_screening';
          case 'unscreened': return frame.stage_outcome === 'unscreened';
          case 'ocr': return frame.stage_outcome === 'ocr' || frame.stage_outcome === 'evidence';
          case 'evidence': return frame.stage_outcome === 'evidence';
          default: return true;
        }
      }

      function isColdFrame(frame) {
        const coldCount = state.report.capture?.cold_start_retained_frame_count;
        return coldCount != null && frame.frame_index <= coldCount;
      }

      function getOutcomeVisual(frame) {
        if (frame.stage_outcome === 'discard_no_text') {
          return { shortLabel: '无字', badgeLabel: '无字淘汰', tagClass: 'is-drop', badgeClass: 'is-drop' };
        }
        if (frame.stage_outcome === 'discard_edge') {
          return { shortLabel: '边缘', badgeLabel: '边缘淘汰', tagClass: 'is-drop', badgeClass: 'is-drop' };
        }
        if (frame.stage_outcome === 'discard_displacement') {
          return { shortLabel: '位移', badgeLabel: '位移不足', tagClass: 'is-drop', badgeClass: 'is-drop' };
        }
        if (frame.stage_outcome === 'truncated') {
          return { shortLabel: '超限', badgeLabel: '超限截断', tagClass: 'is-warn', badgeClass: 'is-warn' };
        }
        if (frame.stage_outcome === 'evidence') {
          return { shortLabel: '证据', badgeLabel: '最终证据', tagClass: 'is-evidence', badgeClass: 'is-evidence' };
        }
        if (frame.stage_outcome === 'ocr') {
          return { shortLabel: 'OCR', badgeLabel: '进入OCR', tagClass: 'is-ocr', badgeClass: 'is-ocr' };
        }
        if (frame.stage_outcome === 'passed_screening') {
          return { shortLabel: '已筛', badgeLabel: '已过初筛，未送OCR', tagClass: 'is-warn', badgeClass: 'is-warn' };
        }
        return { shortLabel: '未筛', badgeLabel: '未完成初筛', tagClass: 'is-warn', badgeClass: 'is-warn' };
      }

      function appendFactPair(parent, keyText, valueText) {
        const key = document.createElement('span');
        key.className = 'fact-k';
        key.textContent = keyText;
        const val = document.createElement('span');
        val.className = 'fact-v mono';
        val.textContent = valueText;
        parent.append(key, val);
      }

      function getCaptureLedger(report) {
        const capture = report.capture || {};
        const retained = capture.retained_frame_count ?? report.funnel?.captured ?? report.frames?.length ?? 0;
        const skipped = capture.cold_start_skipped_frame_count ?? 0;
        const coldRetained = capture.cold_start_retained_frame_count ?? (capture.cold_start_duration_ms === 0 ? 0 : null);
        return {
          retained,
          skipped,
          total: retained + skipped,
          coldRetained,
          coldTotal: coldRetained === null ? null : coldRetained + skipped,
          fullSpeed: coldRetained === null ? null : retained - coldRetained,
        };
      }

      function getReportStatus(report) {
        const ocr = report.ocr_final || {};
        if (report.capture_error || report.status === 'capture_failed') {
          return { label: '采集失败', tone: 'is-drop', reason: report.capture_error || ocr.error };
        }
        if (ocr.error || report.status === 'ocr_failed') {
          return { label: 'OCR 失败', tone: 'is-drop', reason: ocr.error };
        }
        if (ocr.review_reason || ocr.orientation_unknown || ['review', 'no_qualified'].includes(report.status)) {
          return {
            label: '待复核',
            tone: 'is-warn',
            reason: ocr.review_reason || (report.status === 'no_qualified' ? '初筛无合格图片' : ocr.orientation?.reason),
          };
        }
        if (report.status === 'completed' || ocr.executed) return { label: '正常', tone: 'is-ok' };
        return { label: '—', tone: 'is-neutral' };
      }

      function createFactPill(label, tone) {
        const pill = document.createElement('span');
        pill.className = `fact-pill ${tone}`;
        pill.textContent = label;
        return pill;
      }

      function updateHeaderFacts(report) {
        const container = el('cycle-facts');
        clearNode(container);
        el('topbar-divider').hidden = false;
        const stopText = STOP_REASON_LABELS[report.stop_reason] || report.stop_reason || '—';
        const stopTone = report.stop_reason === 'qualified_frame_count'
          ? 'is-ok'
          : report.stop_reason === 'capture_timeout' ? 'is-warn'
            : report.stop_reason?.endsWith('_failed') ? 'is-drop' : 'is-neutral';
        container.append(createFactPill(stopText, stopTone));

        const status = getReportStatus(report);
        const statusPill = createFactPill(status.label, status.tone);
        if (status.reason) statusPill.title = status.reason;
        container.append(statusPill);
      }

      function createOverviewSection(number, title, { id = '', metaNode = null } = {}) {
        const card = document.createElement('section');
        card.className = 'overview-card';
        if (id) card.id = id;

        const head = document.createElement('div');
        head.className = 'overview-section-head';
        const heading = document.createElement('h2');
        heading.className = 'overview-section-title';
        const numSpan = document.createElement('span');
        numSpan.className = 'overview-section-num';
        numSpan.textContent = number;
        heading.append(numSpan, title);
        head.append(heading);
        if (metaNode) {
          const metaWrap = document.createElement('div');
          metaWrap.className = 'overview-section-meta tnum';
          metaWrap.append(metaNode);
          head.append(metaWrap);
        }
        card.append(head);
        return { section: card, card };
      }

      function createOverviewMetric(label, value, { note = '', warn = false, key = '' } = {}) {
        const metric = document.createElement('div');
        metric.className = 'overview-metric';
        if (key) metric.dataset.metric = key;
        const caption = document.createElement('span');
        caption.className = 'overview-metric-label';
        caption.textContent = label;
        const reading = document.createElement('strong');
        reading.className = 'overview-metric-value mono';
        reading.append(value);
        metric.append(caption, reading);
        if (warn) reading.classList.add('overview-warn');
        if (note) {
          const detail = document.createElement('span');
          detail.className = 'overview-note tnum';
          if (warn) detail.classList.add('overview-warn');
          detail.append(note);
          metric.append(detail);
        }
        return metric;
      }

      function createOverviewTable(labels, tableClass) {
        const wrap = document.createElement('div');
        wrap.className = 'overview-table-wrap';
        const table = document.createElement('table');
        table.className = `overview-table tnum ${tableClass}`;
        const header = table.createTHead().insertRow();
        labels.forEach((label) => {
          const cell = document.createElement('th');
          cell.scope = 'col';
          cell.textContent = label;
          header.append(cell);
        });
        const body = table.createTBody();
        wrap.append(table);
        return { wrap, body };
      }

      function createOverviewStageButton(filter, layer, ...content) {
        const button = document.createElement('button');
        button.className = 'overview-link';
        button.type = 'button';
        button.dataset.filter = filter;
        button.append(...content);
        button.addEventListener('click', () => {
          state.activeLayer = layer;
          setActiveTab('frame');
          setFilter(filter, { first: true });
        });
        return button;
      }

      function buildOverviewResults(report) {
        const ocr = report.ocr_final || {};
        const frequency = report.frequency || {};
        const status = getReportStatus(report);
        const { section, card } = createOverviewSection('01', '本轮识别结果', { id: 'overview-results' });

        const resultBand = document.createElement('div');
        resultBand.className = 'overview-result-band';

        const resultMain = document.createElement('div');
        resultMain.className = 'overview-result-main';
        // 正常状态顶栏已展示，卡片内仅在异常或需复核时突出原因提示。
        if (status.tone === 'is-drop' || status.tone === 'is-warn' || status.reason) {
          const statusRow = document.createElement('div');
          statusRow.className = 'overview-result-status';
          statusRow.append(createFactPill(status.label, status.tone));
          if (status.reason) {
            const reason = document.createElement('span');
            reason.className = `overview-reason ${status.tone === 'is-drop' ? 'is-drop' : 'is-warn'}`;
            reason.textContent = status.reason;
            statusRow.append(reason);
          }
          resultMain.append(statusRow);
        }

        const lines = document.createElement('div');
        lines.className = 'overview-results';
        (ocr.recognized_lines || []).forEach((text, index) => {
          const line = document.createElement('div');
          line.className = 'overview-result-line';
          const textNode = document.createElement('span');
          textNode.className = 'overview-result-text mono';
          textNode.textContent = text;
          const framesWrap = document.createElement('span');
          framesWrap.className = 'overview-result-frames';
          (ocr.line_frame_ids?.[index] || []).forEach((frameId) => framesWrap.append(createFrameJumpPill(frameId, 'rec')));
          line.append(textNode);
          if (framesWrap.childNodes.length) line.append(framesWrap);
          lines.append(line);
        });
        if (!lines.childNodes.length) {
          const empty = document.createElement('span');
          empty.className = 'overview-results-empty';
          empty.textContent = '—';
          lines.append(empty);
        }
        resultMain.append(lines);

        const freqBox = document.createElement('div');
        freqBox.className = 'overview-freq-box';
        const hzLabel = document.createElement('span');
        hzLabel.className = 'overview-metric-label';
        hzLabel.textContent = '频率';
        const hzValue = document.createElement('strong');
        hzValue.className = 'overview-freq-val mono';
        if (Number.isFinite(frequency.latest_hz)) {
          const hzUnit = document.createElement('span');
          hzUnit.className = 'overview-freq-unit';
          hzUnit.textContent = ' Hz';
          hzValue.append(frequency.latest_hz.toFixed(2), hzUnit);
        } else {
          hzValue.classList.add('is-empty');
          hzValue.textContent = '—';
        }
        freqBox.append(hzLabel, hzValue);
        if (frequency.values_hz?.length > 1) freqBox.title = `本轮读数：${frequency.values_hz.join(' / ')} Hz`;

        resultBand.append(resultMain, freqBox);
        card.append(resultBand);
        return section;
      }

      function buildOverviewRhythm(report, ledger, qualified) {
        const ocr = report.ocr_final || {};
        const capture = report.capture || {};
        const timings = report.timings || {};
        const orientation = ocr.orientation;

        const steps = [
          ['帧率设置', timings.fps_prepare_ms],
          ['初筛', timings.screening_ms],
          ['增强', timings.enhancement_ms],
          ['OCR', timings.ocr_ms],
        ].filter(([, duration]) => Number.isFinite(duration));
        let stepMeta = null;
        if (steps.length) {
          stepMeta = document.createDocumentFragment();
          steps.forEach(([label, duration]) => {
            const group = document.createElement('span');
            group.className = 'fact-group';
            appendFactPair(group, label, formatMs(duration));
            stepMeta.append(group);
          });
        }

        const { section, card } = createOverviewSection('02', '本轮节奏', {
          id: 'overview-timing',
          metaNode: stepMeta,
        });

        const limit = report.qualified_frame_limit;
        // 新报告按主力图统计停拍进度，旧报告沿用当时的合格帧口径。
        const hasFrameRoles = report.frames.some(frame => frame.displacement?.is_primary != null);
        const quotaFrames = hasFrameRoles ? report.frames.filter(frame => frame.displacement?.is_primary) : qualified;
        const qualifiedCount = hasFrameRoles ? quotaFrames.length : (report.funnel?.qualified ?? qualified.length);
        const hasLimit = limit > 0;
        const full = hasLimit && qualifiedCount >= limit;
        const quota = hasLimit ? `${qualifiedCount} / ${limit}` : countText(qualifiedCount);
        const firstFrame = report.frames?.[0];
        const firstFrameDelay = timings.start_to_first_frame_ms
          ?? capture.start_to_first_frame_ms ?? firstFrame?.relative_ms;
        const lastFrame = quotaFrames[Math.min(quotaFrames.length, limit || Infinity) - 1];
        const lastTime = hasFrameRoles ? lastFrame?.relative_ms
          : (timings.start_to_last_qualified_frame_ms ?? lastFrame?.relative_ms);
        const votes = orientation?.votes;
        const directionLabel = orientation?.direction != null
          ? `${orientation.direction}°`
          : orientation || report.ocr_final?.orientation_unknown ? '未明' : '—';
        const directionNote = document.createDocumentFragment();
        if (votes) directionNote.append(`0° ${votes['0'] ?? 0} 票 · 180° ${votes['180'] ?? 0} 票 `);
        const representativeId = orientation?.selected_frame_id
          ?? state.framesByIndex.get(orientation?.selected_frame_index)?.frame_id;
        if (representativeId) {
          directionNote.append(createFrameJumpPill(representativeId, 'det1'));
        }
        const frameTime = (frame, duration) => {
          const time = formatMs(duration);
          return frame && duration != null ? createFrameJumpPill(frame.frame_id, 'screen', time) : time;
        };

        const capturedTotal = document.createDocumentFragment();
        const frameUnit = document.createElement('span');
        frameUnit.className = 'overview-metric-unit';
        frameUnit.textContent = ' 帧';
        capturedTotal.append(String(ledger.total), frameUnit);

        const metricsGrid = document.createElement('div');
        metricsGrid.className = 'overview-metrics-grid';
        metricsGrid.append(
          createOverviewMetric('整轮总耗时', formatMs(timings.total_elapsed_ms), {
            warn: timings.total_elapsed_ms > 5000, key: 'total',
          }),
          createOverviewMetric('本轮共拍', capturedTotal, {
            note: `跳过 ${ledger.skipped} + 保留 ${ledger.retained}`,
            key: 'captured',
          }),
          createOverviewMetric('采集结束', formatMs(timings.start_to_capture_end_ms), {
            note: `拍照 ${formatMs(timings.capture_ms)}（上限 ${formatMs(capture.capture_timeout_ms)}）`,
            key: 'capture-end',
          }),
          createOverviewMetric(hasFrameRoles ? '主力图停拍进度' : '凑齐合格帧', frameTime(lastFrame, lastTime), {
            key: 'qualified-quota',
            warn: hasLimit && !full,
            note: qualifiedCount && !full ? `未凑齐 · 仅 ${quota} 张` : quota,
          }),
          createOverviewMetric('拍到第 1 帧', frameTime(firstFrame, firstFrameDelay), { key: 'first-frame' }),
          createOverviewMetric(
            '首张合格帧',
            frameTime(qualified[0], timings.start_to_first_qualified_frame_ms ?? qualified[0]?.relative_ms),
            { key: 'first-qualified' }
          ),
          createOverviewMetric('方向判定', directionLabel, {
            note: directionNote.childNodes.length ? directionNote : '', key: 'direction',
          }),
        );

        card.append(metricsGrid);
        return section;
      }

      function buildHardwareWarning(capture, totalFrames) {
        const actual = capture.actual_frame_rate_fps;
        const configured = capture.accepted_capture_fps ?? capture.target_capture_fps;
        const details = [];
        if (totalFrames > 0 && configured > 0 && Number.isFinite(actual) && actual < configured * 0.8) {
          details.push(`帧率偏低 ${actual.toFixed(1)} / ${configured} FPS`);
        }
        if (capture.packet_loss_frame_count > 0 || capture.lost_packet_count > 0) {
          details.push(`丢包 ${capture.packet_loss_frame_count ?? 0} 帧 / ${capture.lost_packet_count ?? 0} 包`);
        }
        if (capture.invalid_payload_frame_count > 0) {
          details.push(`Mono8 坏帧 ${capture.invalid_payload_frame_count}`);
        }
        const otherBadFrames = (capture.abnormal_image_count ?? 0) - (capture.packet_loss_frame_count ?? 0)
          - (capture.invalid_payload_frame_count ?? 0);
        if (otherBadFrames > 0) details.push(`其他坏帧 ${otherBadFrames}`);
        if (capture.frame_number_gap_count > 0) {
          details.push(`帧号跳变 ${capture.frame_number_gap_count} 次（可能缺 ${capture.possible_missing_frame_count ?? 0} 帧）`);
        }
        if (configured > 0 && capture.max_frame_interval_ms > 3000 / configured) {
          details.push(`最大帧间隔 ${capture.max_frame_interval_ms.toFixed(1)}ms`);
        }
        if (!details.length) return null;
        const banner = document.createElement('div');
        banner.className = 'overview-hardware banner is-warn tnum';
        banner.textContent = details.join(' · ');
        return banner;
      }

      function formatColdFps(intervalMs) {
        if (!(intervalMs > 0)) return '—';
        const fps = 1000 / intervalMs;
        return `保留约 ${Number.isInteger(fps) ? fps : fps.toFixed(1).replace(/\.0$/, '')} FPS`;
      }

      function buildColdOverview(report, ledger, coldFrames, qualified) {
        const capture = report.capture || {};
        const duration = capture.cold_start_duration_ms;
        const interval = capture.cold_start_interval_ms;
        const coldQualified = ledger.coldRetained == null ? null : qualified.filter(isColdFrame).length;
        const configured = capture.accepted_capture_fps ?? capture.target_capture_fps;
        const actual = capture.actual_frame_rate_fps;
        const targetKind = capture.accepted_capture_fps == null ? '目标' : '设定';
        const coldFpsText = duration > 0 ? formatColdFps(interval) : '—';
        const fullFpsText = configured != null ? `${targetKind} ${configured} FPS` : '—';
        const actualFpsText = Number.isFinite(actual) ? `实测 ${actual.toFixed(1)} FPS` : '—';
        // 标题右侧紧跟冷启动时间参数与最大帧间隔，各阶段帧率直接写入下方账本行。
        const specMeta = document.createDocumentFragment();
        const configEntries = duration === 0
          ? [['冷启动', '已关闭']]
          : duration > 0
            ? [['冷启动时间', `${duration}ms`], ['抽帧间隔', `${countText(interval)}ms`]]
            : [['冷启动时间', '—']];
        configEntries.push(
          ['最大帧间隔', Number.isFinite(capture.max_frame_interval_ms) ? `${capture.max_frame_interval_ms.toFixed(1)}ms` : '—'],
        );
        configEntries.forEach(([label, value]) => {
          const group = document.createElement('span');
          group.className = 'fact-group';
          appendFactPair(group, label, value);
          specMeta.append(group);
        });
        const { section, card } = createOverviewSection('03', '冷启动抽帧', {
          id: 'overview-cold-ledger',
          metaNode: specMeta,
        });

        // 两行冷启动期 vs 全速期账本（含对应帧率）及合计行。
        const { wrap, body } = createOverviewTable(['阶段', '帧率', '共拍', '跳过', '保留', '合格'], 'overview-ledger');
        const coldKeep = coldFrames.length
          ? createOverviewStageButton('cold_start', 'screen', String(ledger.coldRetained)) : countText(ledger.coldRetained);
        if (coldKeep instanceof HTMLElement) {
          coldKeep.classList.add('is-count-pill');
          coldKeep.title = '跳转到帧级排查查看冷启动期保留帧';
        }
        [
          ['冷启动期', coldFpsText, countText(ledger.coldTotal), countText(ledger.skipped), coldKeep, countText(coldQualified)],
          ['全速期', fullFpsText, countText(ledger.fullSpeed), ledger.fullSpeed == null ? '—' : '0', countText(ledger.fullSpeed),
            coldQualified == null ? '—' : String(qualified.length - coldQualified)],
        ].forEach((values) => {
          const row = body.insertRow();
          values.forEach((value, idx) => {
            const cell = row.insertCell();
            if (idx >= 1 && !(value instanceof HTMLElement)) {
              cell.className = `mono${value === '—' ? ' is-muted' : ''}`;
            }
            cell.append(value);
          });
        });
        const footRow = body.parentElement.createTFoot().insertRow();
        ['合计', actualFpsText, String(ledger.total), String(ledger.skipped), String(ledger.retained), String(qualified.length)]
          .forEach((value, idx) => {
            const cell = footRow.insertCell();
            if (idx >= 1) cell.className = `mono${value === '—' ? ' is-muted' : ''}`;
            cell.textContent = value;
          });
        card.append(wrap);
        return section;
      }

      function buildOverviewFunnel(report, ledger, qualified) {
        const funnel = report.funnel || {};
        const displacement = { keep_first: 0, keep_shifted: 0, keep_low_response: 0, keep_vertical_mismatch: 0 };
        // 位移统计包含未送入 OCR 的候选，避免满额后掩盖起步抖动。
        const candidates = qualified.concat(report.frames.filter(frame =>
          frame.stage_outcome === 'truncated' && frame.displacement
        ));
        candidates.forEach((frame) => {
          const decision = frame.displacement?.decision;
          if (Object.hasOwn(displacement, decision)) displacement[decision] += 1;
        });
        const fallback = displacement.keep_low_response + displacement.keep_vertical_mismatch;
        const measured = displacement.keep_shifted + displacement.keep_first + fallback;
        const health = document.createElement('span');
        health.className = 'overview-health tnum';
        health.append(`位移达标 ${displacement.keep_shifted} + 首帧基准 ${displacement.keep_first} + `);
        const fallbackText = document.createElement('span');
        fallbackText.textContent = `兜底（低响应 ${displacement.keep_low_response} + 纵移 ${displacement.keep_vertical_mismatch} = ${fallback}）`;
        if (fallback >= 2 && fallback / candidates.length >= 1 / 3) fallbackText.classList.add('overview-warn');
        health.append(fallbackText);
        if (candidates.length > 0 && measured === candidates.length) {
          health.append(` = ${candidates.length} 帧`);
        } else {
          health.append(` / 共 ${candidates.length} 候选帧`);
        }

        const { section, card } = createOverviewSection('04', '筛图漏斗', {
          id: 'overview-funnel',
          metaNode: health,
        });
        const flow = document.createElement('div');
        flow.className = 'overview-flow tnum';
        const stages = [
          ['送筛保留', ledger.retained, 'all', 'screen', funnel.captured, ''],
          ['无字淘汰', funnel.discarded_no_text, 'dropped_no_text', 'screen', funnel.discarded_no_text, 'tone-drop'],
          ['边缘淘汰', funnel.discarded_edge, 'dropped_edge', 'screen', funnel.discarded_edge, 'tone-drop'],
          ['位移淘汰', funnel.discarded_displacement, 'dropped_displacement', 'screen', funnel.discarded_displacement, 'tone-drop'],
          ['超限截断', funnel.truncated, 'truncated', 'screen', funnel.truncated, 'tone-warn'],
          ['未完成初筛', funnel.unscreened, 'unscreened', 'screen', funnel.unscreened, 'tone-warn'],
          ['合格', funnel.qualified ?? qualified.length, 'qualified', 'screen', funnel.qualified ?? qualified.length, 'tone-ok'],
          ['进 OCR', funnel.entered_ocr, 'ocr', 'det1', funnel.entered_ocr, 'tone-accent'],
          ['最终证据', funnel.evidence, 'evidence', 'rec', funnel.evidence, 'tone-ok'],
        ].filter(([label, count]) => !['超限截断', '未完成初筛'].includes(label) || count > 0);
        stages.forEach(([label, count, filter, layer, linkCount, tone], index) => {
          if (index) {
            const arrow = document.createElement('span');
            arrow.className = 'overview-flow-arrow';
            arrow.setAttribute('aria-hidden', 'true');
            arrow.textContent = '→';
            flow.append(arrow);
          }
          const labelNode = document.createElement('span');
          labelNode.className = 'overview-flow-label';
          labelNode.textContent = label;
          const number = document.createElement('strong');
          number.textContent = countText(count);
          const item = filter && linkCount > 0
            ? createOverviewStageButton(filter, layer, labelNode, number)
            : document.createElement('span');
          item.classList.add('overview-flow-item');
          if (tone && count > 0) item.classList.add(tone);
          if (count === 0) item.classList.add('is-zero');
          if (!item.childNodes.length) item.append(labelNode, number);
          flow.append(item);
        });
        card.append(flow);
        return section;
      }

      function buildQualifiedOverview(report, qualified, ledger) {
        const { section, card } = createOverviewSection('05', '合格帧全链路', {
          id: 'overview-qualified-frames',
          metaNode: qualified.length ? `${qualified.length} 帧` : null,
        });
        const { wrap, body } = createOverviewTable(
          ['帧号 / 时间', '位移距离 (px)', '一检文字组', '第一次合并文字组', '方向判定', '二检 / 拆框 / 合框', '最终结果映射'],
          'overview-qualified'
        );
        const finalTexts = new Set(report.ocr_final?.recognized_lines || []);
        if (!qualified.length) {
          const cell = body.insertRow().insertCell();
          cell.colSpan = 7;
          cell.className = 'is-muted';
          cell.textContent = '—';
        }
        qualified.forEach((frame) => {
          const row = body.insertRow();
          row.dataset.frameIndex = frame.frame_index;
          const jump = (layer, label) => createFrameJumpPill(frame.frame_id, layer, label);

          // 1. 帧号、分期与相对时间。
          const cold = ledger.coldRetained != null && isColdFrame(frame);
          const phase = ledger.coldRetained == null ? '' : cold ? '冷启动' : '全速';
          const frameBox = document.createElement('span');
          frameBox.className = 'overview-frame-cell';
          const frameHead = document.createElement('span');
          frameHead.className = 'overview-frame-head';
          const frameNum = document.createElement('span');
          frameNum.className = 'overview-frame-num mono';
          frameNum.textContent = `#${padFrame(frame.frame_index)}`;
          frameHead.append(frameNum);
          if (phase) {
            const phaseTag = document.createElement('span');
            phaseTag.className = `overview-phase-tag${cold ? ' is-cold' : ''}`;
            phaseTag.textContent = phase;
            frameHead.append(phaseTag);
          }
          const frameTime = document.createElement('span');
          frameTime.className = 'overview-note mono';
          frameTime.textContent = formatFrameTime(frame.relative_ms);
          frameBox.append(frameHead, frameTime);
          row.insertCell().append(jump('screen', frameBox));

          // 2. 位移与判定。
          const disp = frame.displacement;
          const shift = formatSignedPx(disp?.shift_x);
          const label = disp ? DECISION_LABELS[disp.decision] : '';
          const isFallback = ['keep_low_response', 'keep_vertical_mismatch'].includes(disp?.decision);
          const shiftBox = document.createElement('span');
          shiftBox.className = 'overview-frame-cell';
          const shiftVal = document.createElement('span');
          shiftVal.className = 'mono';
          shiftVal.textContent = shift;
          shiftBox.append(shiftVal);
          if (label) {
            const shiftSub = document.createElement('span');
            shiftSub.className = 'overview-note';
            shiftSub.textContent = label;
            shiftBox.append(shiftSub);
          }
          const shiftLink = jump('screen', shiftBox);
          if (isFallback) shiftLink.classList.add('overview-warn');
          row.insertCell().append(shiftLink);

          // 3. 一检文字组。
          const det = frame.ocr?.detection;
          const filtered = det?.filtered_initial_groups?.length || 0;
          const groups = det?.initial_groups?.length;
          const groupText = groups != null ? `${groups} 组${filtered ? ` · 尺寸滤除 ${filtered}` : ''}` : '—';
          const groupLink = jump('det1', groupText);
          if (groupText === '—') groupLink.classList.add('is-muted');
          row.insertCell().append(groupLink);

          // 4. 第一次合并文字组。
          const crops = det?.crop_groups;
          let cropGroupText = '—';
          if (det?.full_image_fallback) {
            cropGroupText = '0 组 · 整图兜底';
          } else if (Array.isArray(crops)) {
            const ranges = crops.map((crop) => `${crop.x1}–${crop.x2} (${crop.width}px)`);
            cropGroupText = [`${crops.length} 组`, ...ranges].join(' · ');
          }
          const cropGroupLink = jump('det1', cropGroupText);
          if (cropGroupText === '—') cropGroupLink.classList.add('is-muted');
          row.insertCell().append(cropGroupLink);

          // 5. 判向。
          const orientation = frame.ocr?.orientation;
          let orientationText = '—';
          if (orientation?.direction != null) {
            const role = orientation.is_selected ? '代表' : orientation.voted ? '投票' : '未入档';
            orientationText = `${orientation.direction}° · ${role}`;
          } else if (orientation) {
            orientationText = '弃权';
          }
          const orientLink = jump('det1', orientationText);
          if (orientation?.is_selected) orientLink.classList.add('overview-orient-winner');
          else if (orientationText === '—' || orientationText === '弃权') orientLink.classList.add('is-muted');
          row.insertCell().append(orientLink);

          // 6. 按二检、拆框、合框顺序显示入口，标记实际变动。
          const secondCell = row.insertCell();
          const secondStack = document.createElement('div');
          secondStack.className = 'overview-cell-stack';
          if (hasDet2RawLayer(frame)) {
            const rawLink = jump('det2-raw', `二检 ${det.second_raw_polygons.length} 框`);
            rawLink.classList.add('overview-sub-btn');
            secondStack.append(rawLink);
          }
          if (hasDet2SplitLayer(frame)) {
            const splitLink = jump('det2-split', formatSecondSplitChanges(det));
            splitLink.classList.add('overview-sub-btn', 'is-count-pill');
            secondStack.append(splitLink);
          }
          if (hasDet2Layer(frame)) {
            const mergeLink = jump('det2', formatSecondBoxes(det));
            mergeLink.classList.add('overview-sub-btn');
            if (det.second_merge_sources?.length || det.second_boxes?.some((box) => box.merged)) {
              mergeLink.classList.add('is-count-pill');
            }
            secondStack.append(mergeLink);
          }
          if (secondStack.childNodes.length) {
            secondCell.append(secondStack);
          } else {
            secondCell.className = 'is-muted';
            secondCell.textContent = '—';
          }

          // 7. 最终结果映射（同帧重复词条按命中状态合并计数）。
          const recCell = row.insertCell();
          const recLines = document.createElement('span');
          recLines.className = 'overview-rec-lines mono';
          const recEntries = [];
          const recIndexByKey = new Map();
          const recordRecLine = (text, hit) => {
            const key = `${hit ? 1 : 0}:${text}`;
            const existing = recIndexByKey.get(key);
            if (existing != null) {
              recEntries[existing].count += 1;
            } else {
              recIndexByKey.set(key, recEntries.length);
              recEntries.push({ text, hit, count: 1 });
            }
          };
          const displayedHitTexts = new Set();
          (frame.ocr?.lines || []).forEach((line) => {
            const text = line.normalized_text || line.raw_text;
            if (!text) return;
            const hit = (line.status === 'evidence' || line.status === 'adopted') && finalTexts.has(text);
            recordRecLine(text, hit);
            if (hit) displayedHitTexts.add(text);
          });
          (frame.ocr?.evidence_texts || []).forEach((text) => {
            if (!displayedHitTexts.has(text)) recordRecLine(text, true);
          });
          recEntries.forEach(({ text, hit, count }) => {
            const line = document.createElement('span');
            line.className = hit ? 'overview-rec-hit' : 'overview-rec-other';
            line.textContent = text;
            if (count > 1) {
              const badge = document.createElement('span');
              badge.className = 'overview-rec-count';
              badge.textContent = `×${count}`;
              line.append(badge);
            }
            recLines.append(line);
          });
          const recLink = jump('rec', recLines.childNodes.length ? recLines : '—');
          if (!recLines.childNodes.length) recLink.classList.add('is-muted');
          recCell.append(recLink);
        });
        card.append(wrap);
        return section;
      }

      function renderCycleOverview(report) {
        const panel = el('overview-panel');
        clearNode(panel);
        const frames = report.frames || [];
        const ledger = getCaptureLedger(report);
        const coldFrames = report.capture?.cold_start_duration_ms > 0 ? frames.filter(isColdFrame) : [];
        const qualified = frames.filter((frame) => frameMatchesFilter(frame, 'qualified'));
        const rows = document.createElement('div');
        rows.className = 'overview-grid';
        rows.append(
          buildOverviewResults(report),
          buildOverviewRhythm(report, ledger, qualified),
        );
        const hardware = buildHardwareWarning(report.capture || {}, ledger.total);
        if (hardware) rows.append(hardware);
        rows.append(
          buildColdOverview(report, ledger, coldFrames, qualified),
          buildOverviewFunnel(report, ledger, qualified),
          buildQualifiedOverview(report, qualified, ledger),
        );
        panel.append(rows);
      }

      function renderFunnelBar(report) {
        const bar = el('funnel-bar');
        clearNode(bar);
        const f = report.funnel || {};
        const total = f.captured || 0;
        if (!total) return;

        const evidenceCount = f.evidence || 0;
        const ocrOnlyCount = Math.max(0, (f.entered_ocr || 0) - evidenceCount);
        const truncatedCount = f.truncated || 0;
        const passedCount = f.passed_screening || 0;
        const unscreenedCount = f.unscreened || 0;
        const droppedCount = (f.discarded_no_text || 0) + (f.discarded_edge || 0) + (f.discarded_displacement || 0);
        const parts = [
          { count: evidenceCount, cls: 'is-evidence', label: `最终证据 ${evidenceCount}` },
          { count: ocrOnlyCount, cls: 'is-ocr', label: `进OCR ${ocrOnlyCount}` },
          { count: truncatedCount, cls: 'is-warn', label: `超限截断 ${truncatedCount}` },
          { count: passedCount, cls: 'is-pending', label: `已过初筛，未送OCR ${passedCount}` },
          { count: unscreenedCount, cls: 'is-unscreened', label: `未完成初筛 ${unscreenedCount}` },
          { count: droppedCount, cls: 'is-drop', label: `初筛淘汰 ${droppedCount}` },
        ];
        parts.forEach((part) => {
          if (!part.count) return;
          const seg = document.createElement('div');
          seg.className = `funnel-seg ${part.cls}`;
          seg.style.width = `${(part.count / total) * 100}%`;
          seg.title = part.label;
          bar.append(seg);
        });
      }

      function renderFilterBar(report) {
        const bar = el('filter-bar');
        clearNode(bar);
        const f = report.funnel || {};
        const total = f.captured || 0;
        const visibleCount = state.filteredFrames.length;
        const coldCount = (report.frames || []).filter(isColdFrame).length;
        el('rail-count').textContent = state.activeFilter === 'all'
          ? `${total} 帧`
          : `${visibleCount} / ${total}`;
        el('rail-reset').hidden = state.activeFilter === 'all';

        const chips = [
          { key: 'all', label: '全部', count: total, tone: '' },
          { key: 'cold_start', label: '冷启动', count: coldCount, tone: 'tone-accent',
            hideZero: !(report.capture?.cold_start_duration_ms > 0) },
          { key: 'dropped_no_text', label: '无字', count: f.discarded_no_text || 0, tone: 'tone-drop' },
          { key: 'dropped_edge', label: '边缘', count: f.discarded_edge || 0, tone: 'tone-drop' },
          { key: 'dropped_displacement', label: '位移', count: f.discarded_displacement || 0, tone: 'tone-drop' },
          { key: 'truncated', label: '超限', count: f.truncated || 0, tone: 'tone-warn', hideZero: true },
          { key: 'passed_screening', label: '已筛未送', count: f.passed_screening || 0, tone: 'tone-warn', hideZero: true },
          { key: 'unscreened', label: '未筛完', count: f.unscreened || 0, tone: 'tone-warn', hideZero: true },
          { key: 'qualified', label: '合格', count: f.qualified ?? 0, tone: 'tone-ok' },
          { key: 'ocr', label: '进OCR', count: f.entered_ocr || 0, tone: 'tone-accent' },
          { key: 'evidence', label: '证据', count: f.evidence || 0, tone: 'tone-ok' },
        ];

        chips.forEach((item) => {
          if (item.hideZero && item.count === 0) return;
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = `filter-chip ${item.tone} ${state.activeFilter === item.key ? 'active' : ''}`.trim();
          btn.dataset.filter = item.key;
          btn.setAttribute('aria-pressed', String(state.activeFilter === item.key));
          btn.disabled = item.key !== 'all' && item.count === 0;
          const labelSpan = document.createElement('span');
          labelSpan.textContent = item.label;
          const countEl = document.createElement('strong');
          countEl.textContent = String(item.count);
          btn.append(labelSpan, countEl);
          btn.addEventListener('click', () => {
            setFilter(state.activeFilter === item.key ? 'all' : item.key);
          });
          bar.append(btn);
        });
      }

      function getCardMetricSummary(frame) {
        if (frame.stage_outcome === 'discard_no_text' && frame.no_text) {
          return {
            text: `聚集 ${frame.no_text.max_cluster_count}/${frame.no_text.min_cluster_count}`,
            cls: 'is-faint',
            anchor: false,
          };
        }
        if (frame.stage_outcome === 'discard_edge' && frame.edge) {
          return {
            text: `左 ${frame.edge.left_hits} · 右 ${frame.edge.right_hits}`,
            cls: 'is-faint',
            anchor: false,
          };
        }
        const d = frame.displacement;
        if (!d) return { text: '未进入位移', cls: 'is-faint', anchor: false };
        if (d.enabled === false) return { text: '位移过滤关闭', cls: 'is-faint', anchor: false };

        const respPart = d.response == null ? '—' : d.response.toFixed(2);
        if (d.decision === 'keep_first') {
          return { text: '首帧建立基准', cls: 'is-pass', anchor: Boolean(d.baseline_updated) };
        }
        if (d.decision === 'keep_shifted') {
          return {
            text: `${formatCompactSigned(d.shift_x)} · 响应 ${respPart}`,
            cls: 'is-pass',
            anchor: Boolean(d.baseline_updated),
          };
        }
        if (d.decision === 'keep_low_response') {
          return { text: `低响应 ${respPart}`, cls: 'is-warn', anchor: Boolean(d.baseline_updated) };
        }
        if (d.decision === 'keep_vertical_mismatch') {
          return {
            text: `纵移 ${formatCompactSigned(d.shift_x)}`,
            cls: 'is-warn',
            anchor: Boolean(d.baseline_updated),
          };
        }
        return {
          text: `${formatCompactSigned(d.shift_x)} · 响应 ${respPart}`,
          cls: 'is-fail',
          anchor: false,
        };
      }

      function renderFrameList() {
        const list = el('frame-list');
        clearNode(list);

        if (!state.filteredFrames.length) {
          const empty = document.createElement('div');
          empty.className = 'rail-empty';
          empty.textContent = '当前筛选条件下没有采集帧';
          list.append(empty);
          return;
        }

        let sawColdFrame = false;
        state.filteredFrames.forEach((frame) => {
          const cold = isColdFrame(frame);
          if (sawColdFrame && !cold) {
            const divider = document.createElement('div');
            divider.className = 'frame-phase-divider';
            divider.setAttribute('role', 'presentation');
            divider.textContent = '全速期';
            list.append(divider);
          }
          sawColdFrame = cold;
          const dropped = ['discard_no_text', 'discard_edge', 'discard_displacement'].includes(frame.stage_outcome);
          const visual = getOutcomeVisual(frame);
          const summary = getCardMetricSummary(frame);

          const btn = document.createElement('button');
          btn.type = 'button';
          btn.role = 'option';
          btn.ariaSelected = String(frame.frame_index === state.selectedFrameIndex);
          btn.className = `frame-card ${dropped ? 'is-dropped' : ''} ${frame.frame_index === state.selectedFrameIndex ? 'selected' : ''}`.trim();
          btn.dataset.frameIndex = String(frame.frame_index);

          const thumbWrap = document.createElement('span');
          thumbWrap.className = 'thumb-wrap';
          const img = document.createElement('img');
          img.className = 'thumb';
          img.loading = 'lazy';
          img.alt = `第 ${frame.frame_index} 帧`;
          img.src = state.assetPrefix + frame.image_path;
          thumbWrap.append(img);

          const info = document.createElement('div');
          info.className = 'card-info';

          const top = document.createElement('div');
          top.className = 'card-top';
          const idGroup = document.createElement('span');
          idGroup.className = 'card-id-group';
          const idx = document.createElement('span');
          idx.className = 'card-idx mono';
          idx.textContent = `#${padFrame(frame.frame_index)}`;
          idGroup.append(idx);
          if (summary.anchor) {
            const anchor = document.createElement('span');
            anchor.className = 'anchor-pill';
            anchor.textContent = '基准';
            anchor.title = '此帧更新为新的位移基准帧';
            idGroup.append(anchor);
          }

          const tag = document.createElement('span');
          tag.className = `status-tag ${visual.tagClass}`;
          tag.textContent = visual.shortLabel;
          top.append(idGroup, tag);

          const sub = document.createElement('div');
          sub.className = 'card-sub tnum';
          const metric = document.createElement('span');
          metric.className = `card-metric ${summary.cls}`;
          metric.textContent = summary.text;
          const time = document.createElement('span');
          time.className = 'card-time mono';
          time.textContent = formatFrameTime(frame.relative_ms);
          sub.append(metric, time);

          info.append(top, sub);
          btn.append(thumbWrap, info);
          btn.addEventListener('click', () => selectFrame(frame.frame_index, { scrollIntoView: false }));
          list.append(btn);
        });
      }

      function addMotionBand(group, motionBox) {
        if (!motionBox || motionBox.length < 4) return;
        const [x1, y1, x2, y2] = motionBox;
        if (x2 <= x1 || y2 <= y1) return;
        const rect = createSvg('rect', {
          x: x1,
          y: y1,
          width: x2 - x1,
          height: y2 - y1,
          class: 'svg-motion-box',
        });
        const title = createSvg('title');
        title.textContent = `相位计算区域（ROI 像素）X [${x1}, ${x2})，Y [${y1}, ${y2})`;
        rect.append(title);
        group.append(rect);
      }

      function hasDet1Layer(frame) {
        const det = frame?.ocr?.detection;
        if (!det) return false;
        if (!state.report?.ocr_final?.error) return true;
        return Boolean(det.crop_groups || det.full_image_fallback || det.first_polygons?.length
          || det.initial_groups?.length || det.filtered_initial_groups?.length || det.crops?.length);
      }

      function hasDet2RawLayer(frame) {
        return Array.isArray(frame?.ocr?.detection?.second_raw_polygons);
      }

      function hasDet2SplitLayer(frame) {
        return Boolean(frame?.ocr?.detection?.second_split_changes?.length);
      }

      function formatSecondSplitChanges(det) {
        const changes = det.second_split_changes;
        const trimmed = changes.filter((change) => change.kind === 'trimmed').length;
        const split = changes.length - trimmed;
        return [split && `拆框 ${split}`, trimmed && `削边 ${trimmed}`].filter(Boolean).join(' · ');
      }

      function hasDet2Layer(frame) {
        const det = frame?.ocr?.detection;
        if (!det) return false;
        if (det.second_detection_completed || det.second_boxes?.length
          || det.second_skipped_boxes?.length || det.second_merge_sources?.length) return true;
        const ocr = state.report?.ocr_final;
        return det.second_detection_completed == null && Array.isArray(det.second_boxes) && !ocr?.orientation_unknown && !ocr?.error;
      }

      function formatSecondBoxes(det) {
        const boxes = det.second_boxes || [];
        const text = `合框 ${boxes.length} 框`;
        const merged = boxes.filter((box) => box.merged).length;
        if (merged) return `${text} · 其中 ${merged} 个合并框`;
        // 合并框可能在后续被跳过，报告仍保留它的原始碎片。
        if (det.second_merge_sources?.length) return `${text} · 有碎框合并`;
        if (boxes.length && boxes.every((box) => box.merged === false)) return `${text} · 未合并`;
        if (!boxes.length && det.second_detection_completed && Array.isArray(det.second_split_changes)) {
          return `${text} · 未合并`;
        }
        return text;
      }

      function hasRecLayer(frame) {
        return Boolean(frame && frame.ocr && frame.ocr.lines && frame.ocr.lines.length > 0);
      }

      function resolveEffectiveLayer(frame) {
        if (state.activeLayer === 'none') return 'none';
        if (state.activeLayer === 'det1') return hasDet1Layer(frame) ? 'det1' : 'screen';
        if (state.activeLayer === 'det2-raw') return hasDet2RawLayer(frame) ? 'det2-raw' : 'screen';
        if (state.activeLayer === 'det2-split') {
          if (hasDet2SplitLayer(frame)) return 'det2-split';
          // 保留拆框层的选择，翻到有变动的帧时自动回到拆框层。
          const hasSplitData = Array.isArray(frame?.ocr?.detection?.second_split_changes);
          return hasSplitData && hasDet2Layer(frame) ? 'det2' : 'screen';
        }
        if (state.activeLayer === 'det2') return hasDet2Layer(frame) ? 'det2' : 'screen';
        if (state.activeLayer === 'rec') return hasRecLayer(frame) ? 'rec' : 'screen';
        return 'screen';
      }

      function pointsToSvgAttr(polygon) {
        return (polygon || []).map(([px, py]) => `${px},${py}`).join(' ');
      }

      function getActiveOcrIndex() {
        return state.hoveredOcrIndex != null ? state.hoveredOcrIndex : state.pinnedOcrIndex;
      }

      function formatOcrStatus(line) {
        let invalidChars = line.invalid_chars;
        // 旧报告把含非法字符的原文清空后记为「长度」，仅还原当时的淘汰原因。
        if (line.status === 'invalid_length' && line.normalized_text === '') {
          const symbols = line.raw_text?.match(/[^A-Za-z0-9\p{White_Space}\u001c-\u001f]/gu);
          invalidChars = [...new Set(symbols)].join('');
        }
        if (invalidChars) return `格式 · 含 ${[...invalidChars].join('、')}`;
        if (line.status === 'column_filtered' && line.column_id != null) {
          if (line.column_tied) return `列${line.column_id}·平票`;
          return line.column_winner ? `列${line.column_id}·${line.column_winner}胜` : `列${line.column_id}`;
        }
        return OCR_STATUS_LABELS[line.status] || line.status;
      }

      // 仅同步 REC 图框与识别条高亮状态，避免悬停时重建 DOM 导致闪烁。
      function syncOcrHighlight() {
        const activeIdx = getActiveOcrIndex();
        const frame = state.framesByIndex.get(state.selectedFrameIndex);
        const isRecActive = resolveEffectiveLayer(frame) === 'rec';

        el('current-overlay').querySelectorAll('.svg-ocr-box').forEach((rect) => {
          const idx = Number(rect.dataset.ocrIndex);
          rect.classList.toggle('is-highlight', activeIdx === idx);
        });

        el('readout-card').querySelectorAll('.ocr-item').forEach((chip) => {
          const idx = Number(chip.dataset.ocrIndex);
          chip.classList.toggle('is-active', activeIdx === idx);
        });

        const labelLayer = el('current-ocr-label-layer');
        clearNode(labelLayer);
        if (activeIdx == null || !isRecActive || !frame || !frame.ocr || !frame.ocr.lines) return;
        const line = frame.ocr.lines[activeIdx];
        if (!line || !line.bbox || line.bbox.length < 4) return;

        const [width, height] = frame.roi_size || [1280, 192];
        const [x1, y1, x2, y2] = line.bbox;
        if (x2 <= x1 || y2 <= y1) return;

        const rawText = String(line.normalized_text || line.raw_text || '');
        const confText = Number(line.confidence).toFixed(3);
        const labelText = `${rawText} · ${confText}`;
        const fontSize = Math.max(12, Math.round(height * 0.072));
        const pillHeight = Math.round(fontSize * 1.65);
        const estWidth = Math.max(84, Math.round(labelText.length * fontSize * 0.57 + 18));
        const pillX = Math.max(4, Math.min(width - estWidth - 4, x1));
        const aboveY = y1 - pillHeight - 5;
        const pillY = aboveY >= 4 ? aboveY : Math.min(height - pillHeight - 4, y2 + 5);

        const group = createSvg('g', { 'pointer-events': 'none' });
        if (state.rotated) {
          const cx = pillX + estWidth / 2;
          const cy = pillY + pillHeight / 2;
          group.setAttribute('transform', `rotate(180 ${cx} ${cy})`);
        }
        group.append(createSvg('rect', {
          x: pillX,
          y: pillY,
          width: estWidth,
          height: pillHeight,
          rx: 4,
          fill: 'rgba(12, 17, 26, 0.94)',
          stroke: '#fbbf24',
          'stroke-width': 1.2,
          'vector-effect': 'non-scaling-stroke',
        }));
        const textNode = createSvg('text', {
          x: pillX + 9,
          y: pillY + pillHeight * 0.71,
          fill: '#fef3c7',
          'font-size': fontSize,
          'font-family': 'JetBrains Mono, SFMono-Regular, Menlo, Consolas, monospace',
          'font-weight': '600',
        });
        const mainSpan = createSvg('tspan', { fill: '#ffffff' });
        mainSpan.textContent = rawText;
        const confSpan = createSvg('tspan', { fill: '#fcd34d' });
        confSpan.textContent = ` · ${confText}`;
        textNode.append(mainSpan, confSpan);
        group.append(textNode);
        labelLayer.append(group);
      }

      function estimateSvgLabelWidth(text, fontSize) {
        let units = 0;
        for (const ch of String(text)) {
          units += ch.charCodeAt(0) > 127 ? 1.04 : 0.62;
        }
        return Math.max(36, Math.ceil(units * fontSize + 12));
      }

      function createSvgPillTag({ x, y, text, fontSize, pillHeight, stroke, fillText, title = '' }) {
        const estWidth = estimateSvgLabelWidth(text, fontSize);
        const tagGroup = createSvg('g', { 'pointer-events': title ? 'auto' : 'none' });
        if (state.rotated) {
          const cx = x + estWidth / 2;
          const cy = y + pillHeight / 2;
          tagGroup.setAttribute('transform', `rotate(180 ${cx} ${cy})`);
        }
        if (title) {
          const titleNode = createSvg('title');
          titleNode.textContent = title;
          tagGroup.append(titleNode);
        }
        tagGroup.append(createSvg('rect', {
          x,
          y,
          width: estWidth,
          height: pillHeight,
          rx: 3,
          fill: 'rgba(12, 17, 26, 0.9)',
          stroke,
          'stroke-width': 1,
          'vector-effect': 'non-scaling-stroke',
        }));
        const textNode = createSvg('text', {
          x: x + estWidth / 2,
          y: y + pillHeight * 0.72,
          'text-anchor': 'middle',
          fill: fillText,
          'font-size': fontSize,
          'font-family': 'JetBrains Mono, SFMono-Regular, Menlo, Consolas, Inter, sans-serif',
          'font-weight': '600',
        });
        textNode.textContent = text;
        tagGroup.append(textNode);
        return { node: tagGroup, width: estWidth };
      }

      function collectInitialGroupGaps(det) {
        const sortedGroups = (det?.initial_groups || [])
          .filter((item) => Array.isArray(item.bbox) && item.bbox[2] > item.bbox[0] && item.bbox[3] > item.bbox[1])
          .slice()
          .sort((a, b) => a.bbox[0] - b.bbox[0]);
        if (sortedGroups.length < 2) return [];
        const cropGroups = det.full_image_fallback ? [] : (det.crop_groups || []);
        const maxMergeGap = det.group_parameters?.crop_group_gap_px;
        const gaps = [];
        for (let i = 0; i < sortedGroups.length - 1; i += 1) {
          const left = sortedGroups[i];
          const right = sortedGroups[i + 1];
          const x1 = left.bbox[2];
          const x2 = right.bbox[0];
          const gap = Math.round(x2 - x1);
          if (gap <= 0) continue;
          let merged = null;
          if (cropGroups.length) {
            merged = cropGroups.some((cg) => cg.x1 <= left.bbox[0] + 1 && cg.x2 >= right.bbox[2] - 1);
          } else if (maxMergeGap != null) {
            merged = gap <= maxMergeGap;
          }
          gaps.push({ x1, x2, gap, merged, left, right });
        }
        return gaps;
      }

      function renderDet1Overlay(group, frame, width, height) {
        const det = frame.ocr && frame.ocr.detection;
        if (!det) return;

        // 绘制二检裁剪横向范围。
        (det.crops || []).forEach((crop) => {
          const cw = Math.max(0, crop.x2 - crop.x1);
          if (cw <= 0) return;
          const band = createSvg('rect', {
            x: crop.x1,
            y: 0,
            width: cw,
            height,
            class: 'svg-crop-band',
          });
          group.append(band);
        });

        // 绘制因尺寸过小被滤除的初步文字组。
        (det.filtered_initial_groups || []).forEach((item) => {
          const [x1, y1, x2, y2] = item.bbox || [0, 0, 0, 0];
          if (x2 <= x1 || y2 <= y1) return;
          const rect = createSvg('rect', {
            x: x1,
            y: y1,
            width: x2 - x1,
            height: y2 - y1,
            class: 'svg-group-filtered',
          });
          const title = createSvg('title');
          title.textContent = `尺寸滤除 ${item.width}×${item.height}px（${item.box_count} 框）`;
          rect.append(title);
          group.append(rect);
        });

        // 绘制第一次 DET 原始多边形。
        (det.first_polygons || []).forEach((polygon) => {
          if (!Array.isArray(polygon) || polygon.length < 3) return;
          group.append(createSvg('polygon', {
            points: pointsToSvgAttr(polygon),
            class: 'svg-det1-box',
          }));
        });

        const fontSize = Math.max(10, Math.round(height * 0.062));
        const pillHeight = Math.round(fontSize * 1.52);
        const cropGroups = det.full_image_fallback ? [] : (det.crop_groups || []);
        const topReserveY = cropGroups.length ? Math.max(22, pillHeight + 9) : 2;

        // 绘制保留的初步文字组及其宽×高标注。
        (det.initial_groups || []).forEach((item, index) => {
          const [x1, y1, x2, y2] = item.bbox || [0, 0, 0, 0];
          if (x2 <= x1 || y2 <= y1) return;
          const rect = createSvg('rect', {
            x: x1,
            y: y1,
            width: x2 - x1,
            height: y2 - y1,
            class: 'svg-group-box',
          });
          const title = createSvg('title');
          title.textContent = `初步文字组 #${index + 1}：${item.width}×${item.height}px（${item.box_count} 框）`;
          rect.append(title);
          group.append(rect);

          const labelText = `${item.width}×${item.height}`;
          const estWidth = estimateSvgLabelWidth(labelText, fontSize);
          const pillX = Math.max(2, Math.min(width - estWidth - 2, x1));
          const aboveY = y1 - pillHeight - 3;
          const belowY = y2 + 3;
          let pillY = aboveY >= topReserveY ? aboveY : belowY;
          if (pillY + pillHeight > height - 2) {
            pillY = Math.max(topReserveY, Math.min(height - pillHeight - 2, y1 + 2));
          }
          group.append(createSvgPillTag({
            x: pillX,
            y: pillY,
            text: labelText,
            fontSize,
            pillHeight,
            stroke: 'rgba(245, 158, 11, 0.78)',
            fillText: '#fde68a',
          }).node);
        });

        // 在顶部边沿绘制第一次合并文字组范围标尺，避免覆盖皮带字符。
        cropGroups.forEach((cg, index) => {
          const cw = Math.max(0, cg.x2 - cg.x1);
          if (cw <= 0) return;
          const barY = 4;
          const tick = 7;
          const bracket = createSvg('path', {
            d: `M ${cg.x1} ${barY + tick} V ${barY} H ${cg.x2} V ${barY + tick}`,
            class: 'svg-crop-group-bar',
          });
          const title = createSvg('title');
          title.textContent = `合并组 #${index + 1}：X ${cg.x1}–${cg.x2}（宽 ${cg.width}px，含 ${cg.box_count} 框）`;
          bracket.append(title);
          group.append(bracket);

          const fullLabel = `合并组 #${index + 1} · ${cg.width}px`;
          const compactLabel = `#${index + 1} · ${cg.width}px`;
          const label = estimateSvgLabelWidth(fullLabel, fontSize) <= cw + 24 ? fullLabel : compactLabel;
          const estWidth = estimateSvgLabelWidth(label, fontSize);
          const pillX = Math.max(2, Math.min(width - estWidth - 2, Math.round((cg.x1 + cg.x2 - estWidth) / 2)));
          group.append(createSvgPillTag({
            x: pillX,
            y: barY + 2,
            text: label,
            fontSize,
            pillHeight,
            stroke: 'rgba(52, 211, 153, 0.85)',
            fillText: '#a7f3d0',
            title: title.textContent,
          }).node);
        });

        // 绘制相邻初步文字组之间的水平距离标尺与合并结论。
        const maxMergeGap = det.group_parameters?.crop_group_gap_px;
        collectInitialGroupGaps(det).forEach(({ x1, x2, gap, merged, left, right }) => {
          const toneClass = merged === true ? 'is-merged' : merged === false ? 'is-split' : 'is-neutral';
          const strokeColor = merged === true
            ? 'rgba(52, 211, 153, 0.88)'
            : merged === false ? 'rgba(248, 113, 113, 0.9)' : 'rgba(148, 163, 184, 0.82)';
          const textColor = merged === true ? '#a7f3d0' : merged === false ? '#fecaca' : '#e2e8f0';
          const midY = Math.max(
            topReserveY + 8,
            Math.min(height - pillHeight - 8, Math.round((left.bbox[1] + left.bbox[3] + right.bbox[1] + right.bbox[3]) / 4)),
          );
          const cap = 5;
          const arrow = Math.min(5, Math.max(3, Math.floor(gap / 4)));
          const gapGroup = createSvg('g', { class: `svg-gap-group ${toneClass}`, 'data-gap-px': String(gap) });
          const limitNote = maxMergeGap != null
            ? (merged === true ? ` ≤ 合并上限 ${maxMergeGap}px` : merged === false ? ` > 合并上限 ${maxMergeGap}px` : '')
            : '';
          const statusNote = merged === true ? ' · 已合并' : merged === false ? ' · 未合并' : '';
          const tip = `组间距离 ${gap}px${limitNote}${statusNote}`;
          const titleNode = createSvg('title');
          titleNode.textContent = tip;
          gapGroup.append(titleNode);

          // 水平标尺主线与两端刻度、箭头。
          gapGroup.append(createSvg('line', {
            x1, y1: midY, x2, y2: midY, class: `svg-gap-line ${toneClass}`,
          }));
          gapGroup.append(createSvg('path', {
            d: `M ${x1} ${midY - cap} V ${midY + cap} M ${x2} ${midY - cap} V ${midY + cap}`
              + ` M ${x1 + arrow} ${midY - arrow + 1} L ${x1 + 1} ${midY} L ${x1 + arrow} ${midY + arrow - 1}`
              + ` M ${x2 - arrow} ${midY - arrow + 1} L ${x2 - 1} ${midY} L ${x2 - arrow} ${midY + arrow - 1}`,
            class: `svg-gap-cap ${toneClass}`,
          }));

          // 按空白宽度自适应标签文字和高度，不遮挡两侧字符。
          const fullLabel = `${gap}px${statusNote}`;
          const shortLabel = `${gap}px`;
          const fullW = estimateSvgLabelWidth(fullLabel, fontSize);
          const shortW = estimateSvgLabelWidth(shortLabel, fontSize);
          const inlineFull = gap >= fullW + 14;
          const inlineShort = !inlineFull && gap >= shortW + 12;
          const label = inlineFull ? fullLabel : shortLabel;
          const labelW = inlineFull ? fullW : shortW;
          const pillX = Math.max(2, Math.min(width - labelW - 2, Math.round((x1 + x2 - labelW) / 2)));
          let pillY = Math.round(midY - pillHeight / 2);
          if (!inlineFull && !inlineShort) {
            const above = midY - pillHeight - 6;
            pillY = above >= topReserveY ? above : Math.min(height - pillHeight - 2, midY + 6);
          }
          gapGroup.append(createSvgPillTag({
            x: pillX,
            y: pillY,
            text: label,
            fontSize,
            pillHeight,
            stroke: strokeColor,
            fillText: textColor,
            title: tip,
          }).node);
          group.append(gapGroup);
        });
      }

      function renderDet2RawOverlay(group, frame) {
        for (const polygon of frame.ocr.detection.second_raw_polygons) {
          group.append(createSvg('polygon', { points: pointsToSvgAttr(polygon), class: 'svg-det2-raw' }));
        }
      }

      function renderDet2SplitOverlay(group, frame) {
        const changes = frame.ocr.detection.second_split_changes;

        // 先画变动来源的虚线框，再画拆分或削边得到的实线框。
        for (const change of changes) {
          group.append(createSvg('polygon', {
            points: pointsToSvgAttr(change.source_polygon),
            class: 'svg-det2-split-source',
          }));
        }
        for (const change of changes) {
          const style = change.kind === 'trimmed' ? 'svg-det2-trimmed' : 'svg-det2-split';
          for (const polygon of change.output_polygons) {
            group.append(createSvg('polygon', { points: pointsToSvgAttr(polygon), class: style }));
          }
        }
      }

      function renderDet2Overlay(group, frame) {
        const det = frame.ocr && frame.ocr.detection;
        if (!det) return;

        // 先绘制被合并的原始碎片框，便于与合并后外框对照。
        (det.second_merge_sources || []).forEach((polygon) => {
          if (!Array.isArray(polygon) || polygon.length < 3) return;
          const poly = createSvg('polygon', {
            points: pointsToSvgAttr(polygon),
            class: 'svg-det2-source',
          });
          const title = createSvg('title');
          title.textContent = '合并前碎片框';
          poly.append(title);
          group.append(poly);
        });

        // 绘制因高宽比超限被跳过未送入 REC 的二检框。
        (det.second_skipped_boxes || []).forEach((item) => {
          if (!Array.isArray(item.polygon) || item.polygon.length < 3) return;
          const poly = createSvg('polygon', {
            points: pointsToSvgAttr(item.polygon),
            class: 'svg-det2-skipped',
          });
          const title = createSvg('title');
          title.textContent = `高宽比跳过 ratio=${Number(item.ratio).toFixed(2)}`;
          poly.append(title);
          group.append(poly);
        });

        // 绘制最终二检框，区分普通框与合并框。
        (det.second_boxes || []).forEach((item) => {
          if (!Array.isArray(item.polygon) || item.polygon.length < 3) return;
          const poly = createSvg('polygon', {
            points: pointsToSvgAttr(item.polygon),
            class: item.merged ? 'svg-det2-merged' : 'svg-det2-box',
          });
          const title = createSvg('title');
          title.textContent = item.merged ? `合并框（${item.source_count} 碎片）` : '普通框';
          poly.append(title);
          group.append(poly);
        });
      }

      function renderOcrOverlay(group, frame) {
        if (!frame.ocr || !frame.ocr.lines) return;
        const activeIdx = getActiveOcrIndex();
        frame.ocr.lines.forEach((line, index) => {
          const [x1, y1, x2, y2] = line.bbox || [0, 0, 0, 0];
          if (x2 <= x1 || y2 <= y1) return;
          const classes = ['svg-ocr-box'];
          if (line.status === 'evidence') classes.push('is-evidence');
          else if (line.status !== 'adopted') classes.push('is-filtered');
          if (activeIdx === index) classes.push('is-highlight');

          const rect = createSvg('rect', {
            x: x1,
            y: y1,
            width: x2 - x1,
            height: y2 - y1,
            class: classes.join(' '),
            'data-ocr-index': String(index),
          });
          rect.addEventListener('mouseenter', () => {
            state.hoveredOcrIndex = index;
            syncOcrHighlight();
          });
          rect.addEventListener('mouseleave', () => {
            if (state.hoveredOcrIndex === index) {
              state.hoveredOcrIndex = null;
              syncOcrHighlight();
            }
          });
          rect.addEventListener('click', (event) => {
            event.stopPropagation();
            state.pinnedOcrIndex = state.pinnedOcrIndex === index ? null : index;
            syncOcrHighlight();
          });
          group.append(rect);
        });
      }

      function renderDarkroomLegend(frame, effectiveLayer, effectiveSource) {
        const container = el('darkroom-legend');
        clearNode(container);
        const items = [];
        const disp = frame.displacement;
        const det = frame.ocr && frame.ocr.detection;

        if (effectiveLayer === 'screen') {
          if (frame.stage_outcome === 'discard_no_text' && frame.no_text) {
            items.push({ swatch: 'is-comp', label: '合格连通域' });
            items.push({ swatch: 'is-cluster', label: '最大聚集窗口' });
          } else if (frame.stage_outcome === 'discard_edge' && frame.edge) {
            items.push({ swatch: 'is-edge-line', label: `边缘禁区 ${frame.edge.edge_width}px` });
            items.push({ swatch: 'is-edge-hit', label: '边缘命中' });
          } else if (disp && disp.enabled !== false && disp.motion_box) {
            items.push({ swatch: 'is-motion', label: `相位条带（ROI 行）[${disp.motion_box[1]}, ${disp.motion_box[3]})` });
          }
        } else if (effectiveLayer === 'det1' && det) {
          items.push({ swatch: 'is-det1', label: `一检框 (${(det.first_polygons || []).length})` });
          items.push({ swatch: 'is-group', label: `初步组 (${(det.initial_groups || []).length})` });
          if ((det.filtered_initial_groups || []).length) {
            items.push({ swatch: 'is-group-filtered', label: `尺寸滤除 (${det.filtered_initial_groups.length})` });
          }
          const cropGroups = det.full_image_fallback ? [] : (det.crop_groups || []);
          if (cropGroups.length) {
            items.push({ swatch: 'is-crop-group', label: `合并组 (${cropGroups.length})` });
          }
          if ((det.crops || []).length) {
            items.push({ swatch: 'is-crop', label: `裁剪带 (${det.crops.length})` });
          }
          const gaps = collectInitialGroupGaps(det);
          if (gaps.some((item) => item.merged === true)) {
            items.push({ swatch: 'is-gap-merged', label: '已合并' });
          }
          if (gaps.some((item) => item.merged === false)) {
            items.push({ swatch: 'is-gap-split', label: '未合并' });
          }
          if (det.full_image_fallback) {
            items.push({ swatch: 'is-group-filtered', label: '整图兜底' });
          }
        } else if (effectiveLayer === 'det2-raw') {
          items.push({ swatch: 'is-det1', label: `二检原始框 (${det.second_raw_polygons.length})` });
        } else if (effectiveLayer === 'det2-split') {
          const changes = det.second_split_changes;
          let splitCount = 0;
          let trimmedCount = 0;
          for (const change of changes) {
            if (change.kind === 'trimmed') trimmedCount += change.output_polygons.length;
            else splitCount += change.output_polygons.length;
          }
          items.push({ swatch: 'is-det2-split-source', label: `拆前原框 (${changes.length})` });
          if (splitCount) items.push({ swatch: 'is-det2-split', label: `拆后子框 (${splitCount})` });
          if (trimmedCount) items.push({ swatch: 'is-det2-trimmed', label: `削边框 (${trimmedCount})` });
        } else if (effectiveLayer === 'det2' && det) {
          const secondBoxes = det.second_boxes || [];
          const mergedCount = secondBoxes.filter((item) => item.merged).length;
          if ((det.second_merge_sources || []).length) {
            items.push({ swatch: 'is-det2-source', label: `合并前碎片 (${det.second_merge_sources.length})` });
          }
          items.push({ swatch: 'is-det1', label: `普通框 (${secondBoxes.length - mergedCount})` });
          if (mergedCount) {
            items.push({ swatch: 'is-det2-merged', label: `合并框 (${mergedCount})` });
          }
          if ((det.second_skipped_boxes || []).length) {
            items.push({ swatch: 'is-det2-skipped', label: `比例跳过 (${det.second_skipped_boxes.length})` });
          }
        } else if (effectiveLayer === 'rec') {
          items.push({ swatch: 'is-ocr-evidence', label: '证据框' });
          items.push({ swatch: 'is-ocr-adopted', label: '采纳框' });
          items.push({ swatch: 'is-ocr-filtered', label: '过滤框' });
        }

        if (!items.length) {
          const rawHint = document.createElement('span');
          rawHint.textContent = effectiveLayer === 'none'
            ? (effectiveSource === 'enhanced' ? '增强图 · 无叠层' : '原图 · 无叠层')
            : '当前帧无对应叠层标注';
          container.append(rawHint);
          return;
        }

        items.forEach((item) => {
          const span = document.createElement('span');
          span.className = 'legend-item';
          const swatch = document.createElement('span');
          swatch.className = `legend-swatch ${item.swatch}`;
          const text = document.createElement('span');
          text.textContent = item.label;
          span.append(swatch, text);
          container.append(span);
        });

        if (effectiveLayer === 'det1' && det?.group_parameters) {
          const p = det.group_parameters;
          const parts = [];
          if (p.initial_group_gap_px != null) parts.push(`组间距 ≤${p.initial_group_gap_px}px`);
          if (p.crop_group_gap_px != null) parts.push(`合并 ≤${p.crop_group_gap_px}px`);
          if (p.crop_margin_px != null) parts.push(`扩边 ${p.crop_margin_px}px`);
          if (parts.length) {
            const paramSpan = document.createElement('span');
            paramSpan.className = 'legend-params mono';
            paramSpan.textContent = parts.join(' · ');
            container.append(paramSpan);
          }
        }
      }

      function createTraceStep(name, detail, tone) {
        const step = document.createElement('span');
        step.className = `trace-step ${tone}`;
        const n = document.createElement('span');
        n.className = 'trace-step-name';
        n.textContent = name;
        const d = document.createElement('span');
        d.className = 'trace-step-detail tnum';
        d.textContent = detail;
        step.append(n, d);
        return step;
      }

      function hasMissingOcrResult(frame) {
        return frame.stage_outcome === 'ocr' && Boolean(state.report.ocr_final?.error) && !frame.ocr.lines?.length;
      }

      function renderStageTrace(frame) {
        const trace = document.createElement('div');
        trace.className = 'stage-trace';

        // 第一关：无字初筛。
        let noTextTone = 'is-skip';
        let noTextDetail = '未记录';
        if (frame.no_text) {
          noTextTone = frame.no_text.excluded ? 'is-fail' : 'is-pass';
          noTextDetail = `${frame.no_text.excluded ? '✕' : '✓'} ${frame.no_text.max_cluster_count}/${frame.no_text.min_cluster_count}`;
        }

        // 第二关：边缘检测。
        let edgeTone = 'is-skip';
        let edgeDetail = '未进入';
        if (frame.edge) {
          edgeTone = frame.edge.excluded ? 'is-fail' : 'is-pass';
          edgeDetail = frame.edge.excluded
            ? `✕ 左${frame.edge.left_hits}·右${frame.edge.right_hits}`
            : `✓ 左${frame.edge.left_hits}·右${frame.edge.right_hits}`;
        }

        // 第三关：位移去重。
        let dispTone = 'is-skip';
        let dispDetail = '未进入';
        const disp = frame.displacement;
        if (disp) {
          if (disp.enabled === false) {
            dispTone = 'is-skip';
            dispDetail = '已关闭';
          } else if (disp.decision === 'keep_first') {
            dispTone = 'is-pass';
            dispDetail = '✓ 首帧基准';
          } else if (disp.decision === 'keep_shifted') {
            dispTone = 'is-pass';
            dispDetail = `✓ ${formatCompactSigned(disp.shift_x)}`;
          } else if (disp.decision === 'keep_low_response') {
            dispTone = 'is-warn';
            dispDetail = `! 低响应 ${disp.response == null ? '—' : disp.response.toFixed(2)}`;
          } else if (disp.decision === 'keep_vertical_mismatch') {
            dispTone = 'is-warn';
            dispDetail = `! 纵移 ${formatSignedFloat(disp.shift_y, 1)}`;
          } else {
            dispTone = 'is-fail';
            dispDetail = `✕ ${formatCompactSigned(disp.shift_x)}`;
          }
        }

        // 第四关：OCR 终选。
        let ocrTone = 'is-skip';
        let ocrDetail = '未进入';
        if (frame.stage_outcome === 'truncated') {
          ocrTone = 'is-warn';
          ocrDetail = '! 超限截断';
        } else if (frame.ocr) {
          const lines = frame.ocr.lines || [];
          const evCount = lines.filter((item) => item.status === 'evidence').length;
          if (hasMissingOcrResult(frame)) {
            ocrTone = 'is-fail';
            ocrDetail = 'OCR失败，未取得结果';
          } else if (frame.stage_outcome === 'evidence') {
            ocrTone = 'is-pass';
            ocrDetail = `✓ 证据 ${evCount}/${lines.length}`;
          } else {
            ocrTone = 'is-accent';
            ocrDetail = `检出 ${lines.length} 行`;
          }
        }

        const steps = [
          ['1. 无字初筛', noTextDetail, noTextTone],
          ['2. 边缘检测', edgeDetail, edgeTone],
          ['3. 位移去重', dispDetail, dispTone],
          ['4. OCR终选', ocrDetail, ocrTone],
        ];
        steps.forEach(([name, detail, tone], idx) => {
          if (idx > 0) {
            const arrow = document.createElement('span');
            arrow.className = 'trace-arrow';
            arrow.append(createChevronRight(11));
            trace.append(arrow);
          }
          trace.append(createTraceStep(name, detail, tone));
        });
        return trace;
      }

      function createKpiCell({ label, value, limit = '', sub = '', valueTone = '', isMonoValue = true, meter = null, valueNode = null }) {
        const cell = document.createElement('div');
        cell.className = 'kpi-cell';

        const head = document.createElement('div');
        head.className = 'kpi-head';
        const l = document.createElement('span');
        l.className = 'kpi-label';
        l.textContent = label;
        head.append(l);
        if (limit) {
          const lim = document.createElement('span');
          lim.className = 'kpi-limit tnum';
          lim.textContent = limit;
          head.append(lim);
        }

        const v = document.createElement('div');
        v.className = `kpi-value ${isMonoValue ? 'mono' : ''} ${valueTone}`.trim();
        if (valueNode) {
          v.append(valueNode);
        } else {
          v.textContent = value;
        }

        cell.append(head, v);

        if (meter) {
          const track = document.createElement('div');
          track.className = 'kpi-meter';
          const fill = document.createElement('div');
          fill.className = `kpi-meter-fill ${meter.tone || ''}`.trim();
          fill.style.width = `${clampPercent(meter.ratio)}%`;
          track.append(fill);
          if (meter.tickRatio != null) {
            const tick = document.createElement('span');
            tick.className = 'kpi-meter-tick';
            tick.style.left = `${clampPercent(meter.tickRatio)}%`;
            track.append(tick);
          }
          cell.append(track);
        }

        if (sub) {
          const s = document.createElement('div');
          s.className = 'kpi-sub tnum';
          s.textContent = sub;
          cell.append(s);
        }

        return cell;
      }

      function buildBaselineValueNode(disp) {
        const frag = document.createDocumentFragment();
        const makeRef = (idx) => {
          if (idx == null) {
            const span = document.createElement('span');
            span.textContent = '无';
            return span;
          }
          if (idx !== state.selectedFrameIndex && state.framesByIndex.has(idx)) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'inline-jump-pill';
            btn.textContent = `#${padFrame(idx)}`;
            btn.title = `跳转到第 ${padFrame(idx)} 帧`;
            btn.addEventListener('click', () => selectFrame(idx, { ensureVisible: true }));
            return btn;
          }
          const span = document.createElement('span');
          span.className = 'mono';
          span.textContent = `#${padFrame(idx)}`;
          return span;
        };

        if (disp.baseline_updated) {
          if (disp.baseline_frame_index != null) {
            frag.append(makeRef(disp.baseline_frame_index));
            const arrow = document.createElement('span');
            arrow.style.color = 'var(--ink-faint)';
            arrow.style.fontWeight = '500';
            arrow.textContent = '→';
            frag.append(arrow);
          }
          frag.append(makeRef(disp.baseline_after_frame_index));
        } else {
          const keep = document.createElement('span');
          keep.style.fontFamily = 'var(--sans)';
          keep.style.fontSize = '15px';
          keep.style.fontWeight = '600';
          keep.textContent = '保持';
          frag.append(keep, makeRef(disp.baseline_frame_index));
        }
        return frag;
      }

      function renderReadoutCard(frame) {
        const card = el('readout-card');
        clearNode(card);
        card.append(renderStageTrace(frame));

        const thresholds = state.report.thresholds || {};
        const grid = document.createElement('div');
        grid.className = 'kpi-grid';

        const disp = frame.displacement;
        if (frame.stage_outcome === 'discard_no_text' && frame.no_text) {
          const minCluster = Math.max(1, frame.no_text.min_cluster_count || 1);
          grid.append(
            createKpiCell({
              label: '最大窗口聚集',
              value: String(frame.no_text.max_cluster_count),
              limit: `门槛 ≥ ${frame.no_text.min_cluster_count}`,
              valueTone: 'is-drop',
              meter: {
                ratio: frame.no_text.max_cluster_count / (minCluster * 2),
                tickRatio: 0.5,
                tone: 'is-drop',
              },
            }),
            createKpiCell({
              label: '合格连通域',
              value: String(frame.no_text.component_count),
            }),
            createKpiCell({
              label: '阶段结论',
              value: '无字淘汰',
              valueTone: 'is-drop',
              isMonoValue: false,
            }),
          );
        } else if (frame.stage_outcome === 'discard_edge' && frame.edge) {
          grid.append(
            createKpiCell({
              label: '左侧边缘命中',
              value: String(frame.edge.left_hits),
              limit: `禁区 ${frame.edge.edge_width} px`,
              valueTone: frame.edge.left_hits > 0 ? 'is-drop' : 'is-ok',
            }),
            createKpiCell({
              label: '右侧边缘命中',
              value: String(frame.edge.right_hits),
              limit: `禁区 ${frame.edge.edge_width} px`,
              valueTone: frame.edge.right_hits > 0 ? 'is-drop' : 'is-ok',
            }),
            createKpiCell({
              label: '阶段结论',
              value: '边缘淘汰',
              valueTone: 'is-drop',
              isMonoValue: false,
            }),
          );
        } else if (disp && disp.enabled !== false) {
          const minShift = thresholds.min_shift_px != null ? Number(thresholds.min_shift_px) : null;
          const minResp = thresholds.min_response != null ? Number(thresholds.min_response) : null;
          const shiftLimit = minShift != null ? `门槛 ≥ ${minShift} px` : '';
          const respLimit = minResp != null ? `门槛 ≥ ${minResp}` : '';
          const shiftTone = disp.decision === 'discard_insufficient_shift'
            ? 'is-drop'
            : disp.decision === 'keep_shifted' ? 'is-ok' : '';
          const respTone = disp.decision === 'keep_low_response' ? 'is-warn' : '';
          const shiftYTone = disp.decision === 'keep_vertical_mismatch' ? 'is-warn' : '';
          const decisionLabel = DECISION_LABELS[disp.decision] || disp.decision;
          const baseTone = disp.excluded
            ? 'is-drop'
            : (disp.decision === 'keep_low_response' || disp.decision === 'keep_vertical_mismatch')
              ? 'is-warn' : 'is-accent';

          const shiftMeter = (disp.shift_x != null && minShift && minShift > 0)
            ? {
                ratio: Math.abs(disp.shift_x) / (minShift * 2),
                tickRatio: 0.5,
                tone: Math.abs(disp.shift_x) >= minShift ? 'is-ok' : 'is-drop',
              }
            : null;
          const respMeter = (disp.response != null && minResp != null)
            ? {
                ratio: disp.response,
                tickRatio: minResp,
                tone: disp.response >= minResp ? 'is-ok' : 'is-warn',
              }
            : null;
          const shiftYMeter = disp.shift_y != null
            ? {
                ratio: Math.abs(disp.shift_y) / 5.0,
                tickRatio: 0.5,
                tone: Math.abs(disp.shift_y) <= 2.5 ? 'is-ok' : 'is-warn',
              }
            : null;

          grid.append(
            createKpiCell({
              label: '横向净位移',
              value: formatSignedPx(disp.shift_x),
              limit: disp.decision === 'keep_first' ? '首帧' : shiftLimit,
              valueTone: shiftTone,
              meter: shiftMeter,
            }),
            createKpiCell({
              label: '相位响应',
              value: formatScore(disp.response),
              limit: respLimit,
              valueTone: respTone,
              meter: respMeter,
            }),
            createKpiCell({
              label: '纵向偏移',
              value: formatSignedFloat(disp.shift_y, 2),
              limit: '上限 ≤ 2.5',
              valueTone: shiftYTone,
              meter: shiftYMeter,
            }),
            createKpiCell({
              label: '基准帧',
              limit: decisionLabel,
              valueNode: buildBaselineValueNode(disp),
              valueTone: baseTone,
              isMonoValue: false,
            }),
          );
        } else {
          grid.append(
            createKpiCell({
              label: '位移过滤',
              value: disp?.enabled === false
                ? '已关闭'
                : frame.stage_outcome === 'unscreened' ? '未完成初筛' : '未进入位移',
              isMonoValue: false,
            }),
            createKpiCell({
              label: '无字聚集',
              value: frame.no_text ? String(frame.no_text.max_cluster_count) : '—',
              limit: frame.no_text ? `门槛 ≥ ${frame.no_text.min_cluster_count}` : '',
            }),
            createKpiCell({
              label: '左右边缘',
              value: frame.edge ? `左 ${frame.edge.left_hits} · 右 ${frame.edge.right_hits}` : '—',
              limit: frame.edge ? `禁区 ${frame.edge.edge_width} px` : '',
              isMonoValue: false,
            }),
          );
        }
        card.append(grid);

        // 本帧进入 OCR 时在读数仪下方独立展示结构化识别行。
        if (frame.ocr) {
          const strip = document.createElement('div');
          strip.className = 'ocr-strip';
          const lines = frame.ocr.lines || [];
          const det = frame.ocr.detection || null;
          const orient = frame.ocr.orientation || null;
          const evidenceLines = lines.filter((item) => item.status === 'evidence').length;
          const adoptedLines = lines.filter((item) => item.status === 'adopted').length;
          const filteredLines = lines.length - evidenceLines - adoptedLines;

          const header = document.createElement('div');
          header.className = 'ocr-strip-header';
          const left = document.createElement('div');
          left.className = 'ocr-strip-left';
          const title = document.createElement('span');
          title.className = 'ocr-strip-title';
          title.textContent = '本帧 OCR';

          const summary = document.createElement('span');
          summary.className = 'ocr-strip-summary tnum';
          const summaryParts = [];
          const appendSummaryPart = (label, value = '', suffix = '') => {
            if (summaryParts.length) summary.append(' · ');
            summaryParts.push(true);
            if (value !== '') {
              summary.append(`${label} `);
              const strong = document.createElement('strong');
              strong.textContent = String(value);
              summary.append(strong);
              if (suffix) summary.append(suffix);
            } else {
              summary.append(label);
            }
          };
          if (det) {
            const firstCount = (det.first_polygons || []).length;
            const groupCount = (det.initial_groups || []).length;
            const filteredCount = (det.filtered_initial_groups || []).length;
            const cropGroupCount = det.full_image_fallback ? 0 : det.crop_groups?.length;
            appendSummaryPart('一检原始框', firstCount);
            appendSummaryPart('初步文字组', groupCount, filteredCount ? `（尺寸滤除 ${filteredCount}）` : '');
            appendSummaryPart('第一次合并文字组', countText(cropGroupCount));
            if (det.full_image_fallback) appendSummaryPart('整图兜底');
          }
          if (orient) {
            if (orient.voted && orient.direction != null) {
              appendSummaryPart('判向', `${orient.direction}°`, orient.is_selected ? '(代表)' : '');
            } else if (orient.direction != null) {
              appendSummaryPart('判向', `${orient.direction}°`, '(未入档)');
            } else if (orient.reason) {
              appendSummaryPart(`判向弃权 · ${orient.reason}`);
            }
          }
          if (det) {
            if (hasDet2RawLayer(frame)) {
              appendSummaryPart('二检', det.second_raw_polygons.length, ' 框');
            }
            if (hasDet2SplitLayer(frame)) {
              appendSummaryPart(formatSecondSplitChanges(det));
            }
            appendSummaryPart(hasDet2Layer(frame) ? formatSecondBoxes(det) : '合框 —');
            if ((det.second_skipped_boxes || []).length) {
              appendSummaryPart('比例跳过', det.second_skipped_boxes.length);
            }
          }
          if (lines.length) {
            appendSummaryPart('REC', lines.length);
            if (evidenceLines) appendSummaryPart('证据', evidenceLines);
            if (adoptedLines) appendSummaryPart('采纳', adoptedLines);
            if (filteredLines) appendSummaryPart('过滤', filteredLines);
          } else if (hasMissingOcrResult(frame)) {
            appendSummaryPart('OCR失败，未取得结果');
          } else {
            appendSummaryPart('REC 无检出');
          }
          left.append(title, summary);
          header.append(left);
          strip.append(header);

          if (lines.length) {
            const list = document.createElement('div');
            list.className = 'ocr-line-list';
            const activeIdx = getActiveOcrIndex();
            lines.forEach((item, index) => {
              const chip = document.createElement('button');
              chip.type = 'button';
              chip.dataset.ocrIndex = String(index);
              const isEvidence = item.status === 'evidence';
              const isFiltered = !isEvidence && item.status !== 'adopted';
              chip.className = `ocr-item ${isEvidence ? 'is-evidence' : ''} ${isFiltered ? 'is-filtered' : ''} ${activeIdx === index ? 'is-active' : ''}`.trim();
              if (item.raw_text && item.normalized_text && item.raw_text !== item.normalized_text) {
                chip.title = `原文：${item.raw_text}`;
              }

              const txt = document.createElement('span');
              txt.className = 'ocr-text';
              txt.textContent = item.normalized_text || item.raw_text;

              const conf = document.createElement('span');
              conf.className = 'ocr-conf';
              conf.textContent = Number(item.confidence).toFixed(3);

              const st = document.createElement('span');
              st.className = 'ocr-status';
              st.textContent = formatOcrStatus(item);

              chip.append(txt, conf, st);
              chip.addEventListener('click', () => {
                const needSwitchLayer = resolveEffectiveLayer(frame) !== 'rec';
                state.activeLayer = 'rec';
                state.pinnedOcrIndex = state.pinnedOcrIndex === index ? null : index;
                if (needSwitchLayer) {
                  renderFrameInspector();
                } else {
                  syncOcrHighlight();
                }
              });
              chip.addEventListener('mouseenter', () => {
                state.hoveredOcrIndex = index;
                if (resolveEffectiveLayer(frame) === 'rec') {
                  syncOcrHighlight();
                }
              });
              chip.addEventListener('mouseleave', () => {
                if (state.hoveredOcrIndex === index) {
                  state.hoveredOcrIndex = null;
                  if (resolveEffectiveLayer(frame) === 'rec') {
                    syncOcrHighlight();
                  }
                }
              });
              list.append(chip);
            });
            strip.append(list);
          }
          card.append(strip);
        }
      }

      function updateOpticalToolStates() {
        el('tool-loupe').classList.toggle('active', state.loupeEnabled);
        el('tool-loupe-label').textContent = state.loupeEnabled
          ? `放大镜 ${state.loupeZoom.toFixed(1)}×`
          : '放大镜';
        el('tool-rotate').classList.toggle('active', state.rotated);
        el('baseline-stage').classList.toggle('is-rotated', state.rotated);
        el('current-stage').classList.toggle('is-rotated', state.rotated);
        ['baseline-viewport', 'current-viewport'].forEach((id) => {
          const vp = el(id);
          vp.classList.toggle('loupe-ready', state.loupeEnabled);
          if (!state.loupeEnabled) vp.classList.remove('loupe-active');
        });
        if (!state.loupeEnabled) hideLoupe();
        syncOcrHighlight();
      }

      function hideLoupe() {
        el('optical-loupe').classList.remove('visible');
        el('baseline-viewport').classList.remove('loupe-active');
        el('current-viewport').classList.remove('loupe-active');
      }

      function updateLoupeAt(viewport, clientX, clientY) {
        if (!state.loupeEnabled) {
          hideLoupe();
          return;
        }
        const svg = viewport.querySelector('.roi-svg');
        const imgNode = svg ? svg.querySelector('image') : null;
        const src = imgNode ? imgNode.getAttribute('href') : '';
        if (!svg || !src) {
          hideLoupe();
          return;
        }
        const box = svg.getBoundingClientRect();
        if (box.width <= 0 || box.height <= 0) {
          hideLoupe();
          return;
        }
        if (clientX < box.left || clientX > box.right || clientY < box.top || clientY > box.bottom) {
          hideLoupe();
          return;
        }

        const loupe = el('optical-loupe');
        const loupeImg = el('loupe-img');
        if (loupeImg.dataset.src !== src) {
          loupeImg.dataset.src = src;
          loupeImg.src = src;
        }

        const zoom = state.loupeZoom;
        const normX = (clientX - box.left) / box.width;
        const normY = (clientY - box.top) / box.height;
        const scaledW = box.width * zoom;
        const scaledH = box.height * zoom;

        // 按当前是否 180° 翻转映射原图焦点，使放大镜所见方向与视口完全一致。
        const sampleX = (state.rotated ? 1 - normX : normX) * scaledW;
        const sampleY = (state.rotated ? 1 - normY : normY) * scaledH;
        const half = LOUPE_SIZE / 2;

        loupeImg.style.width = `${scaledW}px`;
        loupeImg.style.height = `${scaledH}px`;
        if (state.rotated) {
          const tx = half - (scaledW - sampleX);
          const ty = half - (scaledH - sampleY);
          loupeImg.style.transform = `translate(${tx}px, ${ty}px) translate(${scaledW}px, ${scaledH}px) rotate(180deg)`;
        } else {
          loupeImg.style.transform = `translate(${half - sampleX}px, ${half - sampleY}px)`;
        }

        loupe.style.left = `${clientX}px`;
        loupe.style.top = `${clientY}px`;
        el('loupe-mag').textContent = `${zoom.toFixed(1)}×`;
        loupe.classList.add('visible');
        viewport.classList.add('loupe-active');
      }

      function updateFrameStepper() {
        const pos = state.filteredFrames.findIndex((f) => f.frame_index === state.selectedFrameIndex);
        const total = state.filteredFrames.length;
        el('step-counter').textContent = pos >= 0 ? `${pos + 1} / ${total}` : `0 / ${total}`;
        el('step-prev-frame').disabled = pos <= 0;
        el('step-next-frame').disabled = pos < 0 || pos >= total - 1;
      }

      function renderFrameInspector() {
        const frame = state.framesByIndex.get(state.selectedFrameIndex);
        if (!frame) return;

        const [width, height] = frame.roi_size || [1280, 192];
        const disp = frame.displacement;
        const visual = getOutcomeVisual(frame);
        const hasBaseline = Boolean(
          disp && disp.enabled !== false && disp.baseline_frame_index != null
          && state.framesByIndex.has(disp.baseline_frame_index)
        );
        const baseFrame = hasBaseline ? state.framesByIndex.get(disp.baseline_frame_index) : null;

        // 更新暗房顶部当前帧身份、结论徽章和采集元信息。
        const titleEl = el('current-title');
        clearNode(titleEl);
        titleEl.append('第 ', Object.assign(document.createElement('span'), {
          className: 'darkroom-frame-num mono',
          textContent: padFrame(frame.frame_index),
        }), ' 帧');

        const badge = el('current-badge');
        badge.className = `darkroom-badge ${visual.badgeClass}`;
        badge.textContent = visual.badgeLabel;

        const metaEl = el('current-meta');
        clearNode(metaEl);
        const metaParts = [];
        if (frame.relative_ms != null) metaParts.push(`+${Math.round(frame.relative_ms)}ms`);
        if (frame.frame_number != null) metaParts.push(`SDK#${frame.frame_number}`);
        if (frame.roi_size) metaParts.push(`${frame.roi_size[0]}×${frame.roi_size[1]}`);
        if (frame.lost_packet_count > 0) metaParts.push(`丢包 ${frame.lost_packet_count}`);
        metaParts.forEach((part, idx) => {
          if (idx > 0) {
            const sep = document.createElement('span');
            sep.className = 'darkroom-meta-sep';
            sep.textContent = '·';
            metaEl.append(sep);
          }
          const span = document.createElement('span');
          span.textContent = part;
          metaEl.append(span);
        });

        // 更新图像源和阶段叠层开关状态。
        const hasEnhanced = Boolean(frame.enhanced_image_path);
        const effectiveSource = (state.imageSource === 'enhanced' && hasEnhanced) ? 'enhanced' : 'raw';
        el('source-raw').classList.toggle('active', effectiveSource === 'raw');
        el('source-enhanced').disabled = !hasEnhanced;
        el('source-enhanced').classList.toggle('active', effectiveSource === 'enhanced');

        const det1Ready = hasDet1Layer(frame);
        const det2RawReady = hasDet2RawLayer(frame);
        const det2SplitReady = hasDet2SplitLayer(frame);
        const det2Ready = hasDet2Layer(frame);
        const recReady = hasRecLayer(frame);
        const effectiveLayer = resolveEffectiveLayer(frame);
        el('layer-none').classList.toggle('active', effectiveLayer === 'none');
        el('layer-screen').classList.toggle('active', effectiveLayer === 'screen');
        const firstBoxes = frame.ocr?.detection?.first_polygons;
        const det1Button = el('layer-det1');
        det1Button.textContent = det1Ready && firstBoxes ? `一检 ${firstBoxes.length} 框` : '一检';
        det1Button.disabled = !det1Ready;
        det1Button.classList.toggle('active', effectiveLayer === 'det1');
        const det2RawButton = el('layer-det2-raw');
        det2RawButton.textContent = det2RawReady ? `二检 ${frame.ocr.detection.second_raw_polygons.length} 框` : '二检';
        det2RawButton.disabled = !det2RawReady;
        det2RawButton.classList.toggle('active', effectiveLayer === 'det2-raw');
        const det2SplitButton = el('layer-det2-split');
        const splitChanges = frame.ocr?.detection?.second_split_changes;
        det2SplitButton.textContent = Array.isArray(splitChanges) && !det2SplitReady ? '拆框 · 无变动' : '拆框';
        det2SplitButton.disabled = !det2SplitReady;
        det2SplitButton.classList.toggle('active', effectiveLayer === 'det2-split');
        const det2Button = el('layer-det2');
        det2Button.textContent = det2Ready ? formatSecondBoxes(frame.ocr.detection) : '合框';
        det2Button.disabled = !det2Ready;
        det2Button.classList.toggle('active', effectiveLayer === 'det2');
        el('layer-rec').disabled = !recReady;
        el('layer-rec').classList.toggle('active', effectiveLayer === 'rec');

        // 仅在初筛或无叠层模式下展示位移基准帧对照图，让检测与 REC 模式拥有更大画幅。
        const showBaseline = Boolean(baseFrame && (effectiveLayer === 'screen' || effectiveLayer === 'none'));
        const darkroomCanvas = el('darkroom-canvas');
        darkroomCanvas.classList.toggle('has-baseline', showBaseline);
        darkroomCanvas.classList.toggle('has-ocr', Boolean(frame.ocr));
        const baselineFigure = el('baseline-figure');
        const baselineOverlay = el('baseline-overlay');
        clearNode(baselineOverlay);
        if (showBaseline) {
          const [baseWidth, baseHeight] = baseFrame.roi_size || [width, height];
          baselineFigure.hidden = false;
          el('baseline-jump').textContent = `#${padFrame(baseFrame.frame_index)} ↗`;
          el('baseline-jump').onclick = () => selectFrame(baseFrame.frame_index, { ensureVisible: true });
          const baseSvg = el('baseline-svg');
          baseSvg.setAttribute('viewBox', `0 0 ${baseWidth} ${baseHeight}`);
          baseSvg.style.setProperty('--roi-ratio', String(baseWidth / Math.max(1, baseHeight)));
          const baseImg = el('baseline-image');
          baseImg.setAttribute('width', String(baseWidth));
          baseImg.setAttribute('height', String(baseHeight));
          baseImg.setAttribute('href', state.assetPrefix + baseFrame.image_path);
          if (effectiveLayer === 'screen' && disp.motion_box) {
            addMotionBand(baselineOverlay, disp.motion_box);
          }
        } else {
          baselineFigure.hidden = true;
        }

        // 当前帧主图与叠层。
        const curLabel = el('current-figure-label');
        clearNode(curLabel);
        curLabel.append('当前帧 ', Object.assign(document.createElement('span'), {
          className: 'mono',
          textContent: `#${padFrame(frame.frame_index)}`,
        }));
        el('current-figure-pill').hidden = !(disp && disp.enabled !== false && disp.baseline_updated);

        const curSvg = el('current-svg');
        curSvg.setAttribute('viewBox', `0 0 ${width} ${height}`);
        curSvg.style.setProperty('--roi-ratio', String(width / Math.max(1, height)));
        const curImg = el('current-image');
        curImg.setAttribute('width', String(width));
        curImg.setAttribute('height', String(height));
        const activeImagePath = effectiveSource === 'enhanced' ? frame.enhanced_image_path : frame.image_path;
        curImg.setAttribute('href', state.assetPrefix + activeImagePath);

        const curOverlay = el('current-overlay');
        clearNode(curOverlay);
        if (effectiveLayer === 'screen') {
          if (frame.stage_outcome === 'discard_no_text' && frame.no_text) {
            (frame.no_text.boxes || []).forEach(([bx, by, bw, bh]) => {
              curOverlay.append(createSvg('rect', { x: bx, y: by, width: bw, height: bh, class: 'svg-comp-box' }));
            });
            if (frame.no_text.cluster_window) {
              const [wx, wy, ww, wh] = frame.no_text.cluster_window;
              curOverlay.append(createSvg('rect', { x: wx, y: wy, width: ww, height: wh, class: 'svg-cluster-box' }));
            }
          } else if (frame.stage_outcome === 'discard_edge' && frame.edge) {
            const ew = frame.edge.edge_width;
            curOverlay.append(createSvg('line', { x1: ew, y1: 0, x2: ew, y2: height, class: 'svg-edge-line' }));
            curOverlay.append(createSvg('line', { x1: width - ew, y1: 0, x2: width - ew, y2: height, class: 'svg-edge-line' }));
            (frame.edge.boxes || []).forEach(([bx, by, bw, bh]) => {
              curOverlay.append(createSvg('rect', { x: bx, y: by, width: bw, height: bh, class: 'svg-edge-hit' }));
            });
          } else if (disp && disp.enabled !== false && disp.motion_box) {
            addMotionBand(curOverlay, disp.motion_box);
          }
        } else if (effectiveLayer === 'det1') {
          renderDet1Overlay(curOverlay, frame, width, height);
        } else if (effectiveLayer === 'det2-raw') {
          renderDet2RawOverlay(curOverlay, frame);
        } else if (effectiveLayer === 'det2-split') {
          renderDet2SplitOverlay(curOverlay, frame);
        } else if (effectiveLayer === 'det2') {
          renderDet2Overlay(curOverlay, frame);
        } else if (effectiveLayer === 'rec') {
          renderOcrOverlay(curOverlay, frame);
        }

        renderDarkroomLegend(frame, effectiveLayer, effectiveSource);
        updateFrameStepper();
        renderReadoutCard(frame);
        syncOcrHighlight();
      }

      function jumpToFrame(frame, layer) {
        state.activeLayer = layer;
        setActiveTab('frame');
        selectFrame(frame.frame_index, { ensureVisible: true });
      }

      function createFrameJumpPill(frameId, targetLayer = 'rec', label = '') {
        const frame = state.framesById.get(frameId);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = label ? 'overview-link' : 'jump-pill';
        btn.dataset.layer = targetLayer;
        btn.append(label || (frame ? `#${padFrame(frame.frame_index)} ↗` : frameId));
        if (frame) {
          const layerHint = {
            screen: '初筛', det1: '一检文字组', 'det2-raw': '二检原框',
            'det2-split': '拆框', det2: '合框', rec: '识别框',
          }[targetLayer];
          btn.title = `跳转到第 ${padFrame(frame.frame_index)} 帧并查看${layerHint}`;
          btn.addEventListener('click', () => jumpToFrame(frame, targetLayer));
        } else {
          btn.disabled = true;
        }
        return btn;
      }

      function buildOrientationCard(orientation) {
        const candidates = orientation.candidates || [];
        const votingRows = candidates.filter((item) => item.voted);
        const nonVotingRows = candidates.filter((item) => !item.voted);
        const votes = orientation.votes || {};
        const zeroVotes = Number(votes['0'] || 0);
        const flipVotes = Number(votes['180'] || 0);

        const card = document.createElement('div');
        card.className = 'final-card';
        const header = document.createElement('div');
        header.className = 'final-card-header';
        const title = document.createElement('span');
        title.className = 'final-card-title';
        title.textContent = '方向判定';
        const meta = document.createElement('span');
        meta.className = 'final-card-meta tnum';
        if (orientation.direction != null && orientation.voting_group_count != null) {
          meta.textContent = `${orientation.direction}° 胜出 · ${orientation.voting_group_count}组档 ${zeroVotes}:${flipVotes}`;
        } else {
          meta.textContent = `方向未明 · 共 ${candidates.length} 帧参与`;
        }
        header.append(title, meta);
        card.append(header);

        const table = document.createElement('table');
        table.className = 'vote-table orient-table';
        const thead = document.createElement('thead');
        const headRow = document.createElement('tr');
        ['帧', '组数', '组宽 (px)', '高差', '判定'].forEach((col) => {
          const th = document.createElement('th');
          th.textContent = col;
          headRow.append(th);
        });
        thead.append(headRow);
        table.append(thead);

        const tbody = document.createElement('tbody');
        const createOrientRow = (item, isMuted) => {
          const tr = document.createElement('tr');
          if (item.is_selected) tr.classList.add('is-winner-row');
          if (isMuted) tr.classList.add('is-muted-row');

          const tdFrame = document.createElement('td');
          tdFrame.append(createFrameJumpPill(item.frame_id, 'det1'));

          const tdGroups = document.createElement('td');
          tdGroups.className = 'tnum';
          tdGroups.textContent = `${item.group_count} 组`;

          const tdWidths = document.createElement('td');
          tdWidths.className = 'mono';
          const widths = Array.isArray(item.widths) ? item.widths : [];
          if (!widths.length) {
            tdWidths.textContent = '—';
          } else {
            const maxWidth = Math.max(...widths);
            const hasUniqueMax = widths.filter((value) => value === maxWidth).length === 1;
            widths.forEach((value, idx) => {
              if (idx > 0) tdWidths.append(' · ');
              const span = document.createElement('span');
              if (hasUniqueMax && value === maxWidth && !isMuted) {
                span.className = 'orient-width-max';
              }
              span.textContent = String(value);
              tdWidths.append(span);
            });
          }

          const tdHeightDiff = document.createElement('td');
          tdHeightDiff.className = 'mono';
          tdHeightDiff.textContent = item.height_difference != null ? Number(item.height_difference).toFixed(1) : '—';

          const tdDecision = document.createElement('td');
          if (item.voted && item.direction != null) {
            const wrap = document.createElement('span');
            wrap.className = 'vote-cand';
            const dirSpan = document.createElement('span');
            dirSpan.className = `mono ${item.is_selected ? 'vote-winner-text' : ''}`.trim();
            dirSpan.textContent = `${item.direction}°`;
            wrap.append(dirSpan);
            if (item.is_selected) {
              const pill = document.createElement('span');
              pill.className = 'winner-pill';
              pill.textContent = '代表';
              wrap.append(pill);
            }
            tdDecision.append(wrap);
          } else {
            const reasonSpan = document.createElement('span');
            reasonSpan.className = 'orient-reason';
            if (item.direction != null) {
              reasonSpan.textContent = `${item.direction}° · 未入投票档`;
            } else {
              reasonSpan.textContent = item.reason || '未投票';
            }
            tdDecision.append(reasonSpan);
          }

          tr.append(tdFrame, tdGroups, tdWidths, tdHeightDiff, tdDecision);
          return tr;
        };

        votingRows.forEach((item) => tbody.append(createOrientRow(item, false)));

        if (nonVotingRows.length) {
          const defaultExpanded = orientation.direction == null;
          const hiddenRows = nonVotingRows.map((item) => {
            const tr = createOrientRow(item, true);
            tr.hidden = !defaultExpanded;
            return tr;
          });

          if (!defaultExpanded) {
            const toggleRow = document.createElement('tr');
            toggleRow.className = 'orient-toggle-row';
            const td = document.createElement('td');
            td.colSpan = 5;
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'orient-toggle-btn';
            let expanded = false;
            const updateLabel = () => {
              btn.textContent = expanded
                ? `收起未投票帧（${nonVotingRows.length}）`
                : `展开未投票帧（${nonVotingRows.length}）`;
            };
            updateLabel();
            btn.addEventListener('click', () => {
              expanded = !expanded;
              hiddenRows.forEach((row) => { row.hidden = !expanded; });
              updateLabel();
            });
            td.append(btn);
            toggleRow.append(td);
            tbody.append(toggleRow);
          }
          hiddenRows.forEach((row) => tbody.append(row));
        }

        table.append(tbody);
        card.append(table);
        return card;
      }

      function renderOcrFinalPanel(report) {
        const panel = el('ocr-panel');
        clearNode(panel);
        const ocr = report.ocr_final || {};
        const timings = report.timings || {};
        const orientation = ocr.orientation || null;
        const hasOrientTable = Boolean(orientation && Array.isArray(orientation.candidates) && orientation.candidates.length);
        el('ocr-review-dot').hidden = !ocr.review_reason && !ocr.error;

        const stack = document.createElement('div');
        stack.className = 'final-stack';

        if (ocr.error) {
          const err = document.createElement('div');
          err.className = 'banner is-drop';
          err.textContent = `OCR 异常：${ocr.error}`;
          stack.append(err);
        } else if (ocr.review_reason) {
          const rev = document.createElement('div');
          rev.className = 'banner is-warn';
          rev.textContent = `复核提示：${ocr.review_reason}`;
          stack.append(rev);
        }

        // 顶部精简信息条：仅保留总览未展示的门槛与子阶段耗时拆解。
        const finalConfs = ocr.recognized_confidences || [];
        const validConfs = finalConfs.filter((v) => v != null && Number.isFinite(Number(v))).map(Number);
        const minWinnerConf = validConfs.length ? Math.min(...validConfs) : null;

        const stageTimingParts = [];
        const stages = timings.ocr_stages || null;
        if (stages) {
          if (stages.first_det_ms != null) stageTimingParts.push(['一检', formatMs(stages.first_det_ms)]);
          if (stages.orientation_ms != null && stages.orientation_ms >= 1) {
            stageTimingParts.push(['判向', formatMs(stages.orientation_ms)]);
          }
          if (stages.second_det_ms != null) stageTimingParts.push(['二检', formatMs(stages.second_det_ms)]);
          if (stages.rec_ms != null) stageTimingParts.push(['REC', formatMs(stages.rec_ms)]);
        }

        const createMetaItem = (key, label, value, { tone = '', mono = true, sub = '' } = {}) => {
          const item = document.createElement('div');
          item.className = 'final-meta-item tnum';
          item.dataset.ocrMeta = key;
          const lbl = document.createElement('span');
          lbl.className = 'final-meta-label';
          lbl.textContent = label;
          const val = document.createElement('span');
          val.className = `final-meta-value${mono ? ' mono' : ''}${tone ? ` ${tone}` : ''}`;
          val.append(value);
          item.append(lbl, val);
          if (sub) {
            const subEl = document.createElement('span');
            subEl.className = 'final-meta-sub mono';
            subEl.textContent = sub;
            item.append(subEl);
          }
          return item;
        };

        const metaBar = document.createElement('div');
        metaBar.className = 'final-meta-bar';
        metaBar.append(createMetaItem(
          'confidence',
          '终选置信度门槛',
          ocr.min_confidence != null ? `≥ ${Number(ocr.min_confidence).toFixed(3)}` : '—',
          { tone: 'is-accent', sub: minWinnerConf != null ? `胜出最低 ${minWinnerConf.toFixed(3)}` : '' },
        ));
        if (stageTimingParts.length) {
          const stageFrag = document.createDocumentFragment();
          stageTimingParts.forEach(([stageLabel, stageTime], index) => {
            if (index > 0) {
              const sep = document.createElement('span');
              sep.className = 'final-meta-stage-sep';
              sep.textContent = ' · ';
              stageFrag.append(sep);
            }
            const nameSpan = document.createElement('span');
            nameSpan.className = 'final-meta-stage-label';
            nameSpan.textContent = `${stageLabel} `;
            stageFrag.append(nameSpan, stageTime);
          });
          metaBar.append(createMetaItem('stages', '子阶段耗时', stageFrag));
        }
        if (!hasOrientTable) {
          let orientValue = ocr.executed ? (ocr.orientation_unknown ? '未明' : '已确认') : '未执行';
          let orientTone = !ocr.executed ? '' : (ocr.orientation_unknown ? 'is-warn' : 'is-ok');
          let orientMono = false;
          if (orientation) {
            if (orientation.direction != null) {
              orientValue = `${orientation.direction}°`;
              orientTone = 'is-ok';
              orientMono = true;
            } else {
              orientValue = '未明';
              orientTone = 'is-warn';
            }
          } else if (ocr.executed && ocr.error && !ocr.orientation_unknown) {
            orientValue = '未完成';
            orientTone = '';
          }
          metaBar.append(createMetaItem('direction', '字符方向', orientValue, {
            tone: orientTone,
            mono: orientMono,
            sub: orientation?.direction == null ? (orientation?.reason || '') : '',
          }));
        }
        stack.append(metaBar);

        // 方向判定卡片。
        if (hasOrientTable) {
          stack.append(buildOrientationCard(orientation));
        }

        // 各类候选投票明细卡片（最终胜出项已内置标注与来源帧跳转）。
        const votesByCategory = ocr.votes_by_category || {};
        const categories = ['>8 位', '8 位', '3 位', '2 位'];
        const totalCandidates = categories.reduce((sum, cat) => sum + (votesByCategory[cat] || []).length, 0);
        const voteCard = document.createElement('div');
        voteCard.className = 'final-card';
        const voteHeader = document.createElement('div');
        voteHeader.className = 'final-card-header';
        const voteTitle = document.createElement('span');
        voteTitle.className = 'final-card-title';
        voteTitle.textContent = '各类候选投票明细';
        const voteMeta = document.createElement('span');
        voteMeta.className = 'final-card-meta tnum';
        voteMeta.textContent = `共 ${totalCandidates} 项候选`;
        voteHeader.append(voteTitle, voteMeta);
        voteCard.append(voteHeader);

        if (totalCandidates > 0) {
          const table = document.createElement('table');
          table.className = 'vote-table candidate-table';
          const thead = document.createElement('thead');
          const headRow = document.createElement('tr');
          ['类别', '候选文字', '票数', '最高置信度', '来源帧'].forEach((col) => {
            const th = document.createElement('th');
            th.textContent = col;
            headRow.append(th);
          });
          thead.append(headRow);
          table.append(thead);

          const tbody = document.createElement('tbody');
          categories.forEach((cat) => {
            const items = votesByCategory[cat] || [];
            if (!items.length) {
              const tr = document.createElement('tr');
              tr.className = 'is-cat-start';
              const tdCat = document.createElement('td');
              const badge = document.createElement('span');
              badge.className = 'cat-badge tnum';
              badge.textContent = cat;
              tdCat.append(badge);
              const tdEmpty = document.createElement('td');
              tdEmpty.colSpan = 4;
              tdEmpty.style.color = 'var(--ink-faint)';
              tdEmpty.textContent = '无合格候选';
              tr.append(tdCat, tdEmpty);
              tbody.append(tr);
              return;
            }
            const maxVotes = Math.max(1, ...items.map((item) => Number(item.votes) || 0));
            items.forEach((item, idx) => {
              const tr = document.createElement('tr');
              if (idx === 0) tr.classList.add('is-cat-start');
              if (item.winner) tr.classList.add('is-winner-row');

              const tdCat = document.createElement('td');
              if (idx === 0) {
                const badge = document.createElement('span');
                badge.className = 'cat-badge tnum';
                badge.textContent = cat;
                tdCat.append(badge);
              }

              const tdText = document.createElement('td');
              const cand = document.createElement('span');
              cand.className = 'vote-cand';
              const txtSpan = document.createElement('span');
              txtSpan.className = `mono ${item.winner ? 'vote-winner-text' : ''}`.trim();
              txtSpan.textContent = item.text;
              cand.append(txtSpan);
              if (item.winner || (ocr.backup_lines || []).includes(item.text)) {
                const winPill = document.createElement('span');
                winPill.className = 'winner-pill';
                winPill.textContent = item.winner ? '胜出' : '备用检索文字';
                cand.append(winPill);
              }
              tdText.append(cand);

              const tdVotes = document.createElement('td');
              const voteWrap = document.createElement('span');
              voteWrap.className = 'vote-bar-cell';
              const voteNum = document.createElement('span');
              voteNum.className = 'mono';
              voteNum.style.minWidth = '16px';
              voteNum.style.fontWeight = item.winner ? '700' : '500';
              voteNum.textContent = String(item.votes);
              const track = document.createElement('span');
              track.className = 'vote-bar-track';
              const fill = document.createElement('span');
              fill.className = `vote-bar-fill ${item.winner ? 'is-winner' : ''}`.trim();
              fill.style.width = `${clampPercent((Number(item.votes) || 0) / maxVotes)}%`;
              track.append(fill);
              voteWrap.append(voteNum, track);
              tdVotes.append(voteWrap);

              const tdConf = document.createElement('td');
              tdConf.className = 'mono';
              tdConf.textContent = Number(item.max_confidence).toFixed(3);

              const tdFrames = document.createElement('td');
              const links = document.createElement('span');
              links.className = 'frame-links';
              (item.frame_ids || []).forEach((fid) => links.append(createFrameJumpPill(fid, 'rec')));
              tdFrames.append(links);

              tr.append(tdCat, tdText, tdVotes, tdConf, tdFrames);
              tbody.append(tr);
            });
          });
          table.append(tbody);
          voteCard.append(table);
        } else {
          const emptyBody = document.createElement('div');
          emptyBody.className = 'final-card-body';
          emptyBody.style.color = 'var(--ink-muted)';
          emptyBody.textContent = ocr.error ? 'OCR 失败，无候选结果' : (ocr.executed ? '未检出合格候选文字' : '未执行 OCR');
          voteCard.append(emptyBody);
        }
        stack.append(voteCard);

        panel.append(stack);
      }

      function setActiveTab(tab) {
        state.activeTab = tab;
        ['overview', 'frame', 'ocr'].forEach((name) => {
          const selected = name === tab;
          el(`tab-${name}`).classList.toggle('active', selected);
          el(`tab-${name}`).setAttribute('aria-selected', String(selected));
          el(`${name}-panel`).hidden = !selected || !state.report;
        });
        el('workspace').hidden = tab === 'overview' || !state.report;
        if (tab !== 'frame') hideLoupe();
      }

      // 仅原地同步左侧列表选中态，避免重建列表 DOM 导致滚动条跳回顶部。
      function syncFrameListSelection() {
        el('frame-list').querySelectorAll('.frame-card').forEach((card) => {
          const isSelected = Number(card.dataset.frameIndex) === state.selectedFrameIndex;
          card.classList.toggle('selected', isSelected);
          card.setAttribute('aria-selected', String(isSelected));
        });
      }

      function selectFrame(frameIndex, options = {}) {
        if (!state.framesByIndex.has(frameIndex)) return;
        let listRebuilt = false;
        if (options.ensureVisible && !state.filteredFrames.some((f) => f.frame_index === frameIndex)) {
          state.activeFilter = 'all';
          state.filteredFrames = state.report.frames.slice();
          renderFilterBar(state.report);
          renderFrameList();
          listRebuilt = true;
        }
        state.selectedFrameIndex = frameIndex;
        state.pinnedOcrIndex = null;
        state.hoveredOcrIndex = null;
        hideLoupe();
        syncFrameListSelection();
        renderFrameInspector();
        if (options.scrollIntoView !== false || listRebuilt) {
          const item = el('frame-list').querySelector(`button[data-frame-index="${frameIndex}"]`);
          if (item && typeof item.scrollIntoView === 'function') item.scrollIntoView({ block: 'nearest' });
        }
      }

      function stepSelectedFrame(delta) {
        if (!state.filteredFrames.length) return;
        const pos = state.filteredFrames.findIndex((f) => f.frame_index === state.selectedFrameIndex);
        const nextPos = pos + delta;
        if (pos >= 0 && nextPos >= 0 && nextPos < state.filteredFrames.length) {
          selectFrame(state.filteredFrames[nextPos].frame_index);
        }
      }

      function setFilter(filterKey, { first = false } = {}) {
        state.activeFilter = filterKey;
        state.filteredFrames = state.report.frames.filter((frame) => frameMatchesFilter(frame, filterKey));
        renderFilterBar(state.report);
        renderFrameList();
        el('frame-list').scrollTop = 0;
        if (!state.filteredFrames.length) {
          updateFrameStepper();
          return;
        }
        const stillExists = state.filteredFrames.some((f) => f.frame_index === state.selectedFrameIndex);
        selectFrame(stillExists && !first ? state.selectedFrameIndex : state.filteredFrames[0].frame_index);
      }

      function applyReport(report, assetPrefix) {
        state.report = report;
        state.assetPrefix = assetPrefix;
        state.activeFilter = 'all';
        state.framesByIndex = new Map();
        state.framesById = new Map();
        const frames = report.frames ??= [];
        // 旧报告没有中间状态计数，仍按帧明细显示。
        const funnel = report.funnel ||= {};
        funnel.captured ??= frames.length;
        funnel.passed_screening ??= frames.filter((frame) => frame.stage_outcome === 'passed_screening').length;
        funnel.unscreened ??= frames.filter((frame) => frame.stage_outcome === 'unscreened').length;
        funnel.qualified ??= frames.filter((frame) => frameMatchesFilter(frame, 'qualified')).length;
        frames.forEach((frame) => {
          state.framesByIndex.set(frame.frame_index, frame);
          state.framesById.set(frame.frame_id, frame);
        });
        state.filteredFrames = frames.slice();

        el('empty-state').hidden = true;
        el('overview-panel').scrollTop = 0;

        if (MODE === 'single') {
          const title = el('single-title');
          clearNode(title);
          title.hidden = false;
          const mainText = document.createElement('span');
          mainText.textContent = `${report.machine_name || ('机' + report.machine_id)} · ${report.local_time_text || report.start_time}`;
          const idBadge = document.createElement('span');
          idBadge.className = 'single-title-id mono';
          idBadge.textContent = String(report.cycle_id || '').slice(0, 8);
          title.append(mainText, idBadge);
        }

        updateHeaderFacts(report);
        renderCycleOverview(report);
        renderFunnelBar(report);
        renderFilterBar(report);
        renderFrameList();
        el('frame-list').scrollTop = 0;
        renderOcrFinalPanel(report);
        setActiveTab('overview');
        updateOpticalToolStates();
        const hasFrames = Boolean(state.filteredFrames.length);
        el('workspace').classList.toggle('no-frames', !hasFrames);
        const error = report.capture_error || report.ocr_final?.error;
        el('frame-empty').textContent = error || '本轮未采集到有效图像';
        el('frame-empty').hidden = hasFrames;
        el('frame-panel').querySelector('.darkroom-card').hidden = !hasFrames;
        el('readout-card').hidden = !hasFrames;
        if (state.filteredFrames.length) {
          selectFrame(state.filteredFrames[0].frame_index);
        } else {
          state.selectedFrameIndex = null;
          hideLoupe();
        }
      }

      function loadCycleByIndex(index) {
        if (index < 0 || index >= state.manifest.length) return;
        state.cycleIndex = index;
        el('cycle-select').value = String(index);
        el('prev-cycle').disabled = index >= state.manifest.length - 1;
        el('next-cycle').disabled = index <= 0;

        const entry = state.manifest[index];
        const seq = ++state.loadSequence;
        if (state.dynamicScript) {
          state.dynamicScript.remove();
          state.dynamicScript = null;
        }
        window.__CYCLE_DEBUG_DATA__ = null;
        const script = document.createElement('script');
        script.src = `${entry.folder}/data.js`;
        script.onload = () => {
          if (seq !== state.loadSequence || !window.__CYCLE_DEBUG_DATA__) return;
          applyReport(window.__CYCLE_DEBUG_DATA__, `${entry.folder}/`);
        };
        script.onerror = () => {
          if (seq !== state.loadSequence) return;
          state.report = null;
          el('workspace').hidden = true;
          el('overview-panel').hidden = true;
          el('empty-state').hidden = false;
          el('empty-state-text').textContent = `无法读取周期数据：${entry.folder}/data.js`;
        };
        state.dynamicScript = script;
        document.body.append(script);
      }

      function bindViewportLoupe(viewportId) {
        const viewport = el(viewportId);
        viewport.addEventListener('mousemove', (event) => {
          state.activeViewport = viewport;
          state.lastPointer = { x: event.clientX, y: event.clientY };
          if (state.loupeEnabled) {
            updateLoupeAt(viewport, event.clientX, event.clientY);
          }
        });
        viewport.addEventListener('mouseleave', () => {
          if (state.activeViewport === viewport) {
            state.activeViewport = null;
            state.lastPointer = null;
          }
          hideLoupe();
        });
        viewport.addEventListener('wheel', (event) => {
          if (!state.loupeEnabled) return;
          event.preventDefault();
          const step = event.deltaY < 0 ? 0.5 : -0.5;
          state.loupeZoom = Math.min(5.0, Math.max(2.0, Number((state.loupeZoom + step).toFixed(1))));
          el('tool-loupe-label').textContent = `放大镜 ${state.loupeZoom.toFixed(1)}×`;
          updateLoupeAt(viewport, event.clientX, event.clientY);
        }, { passive: false });
      }

      function setActiveLayer(layer) {
        state.activeLayer = layer;
        if (layer !== 'rec') {
          state.pinnedOcrIndex = null;
          state.hoveredOcrIndex = null;
        }
        renderFrameInspector();
      }

      function setImageSource(source) {
        state.imageSource = source;
        renderFrameInspector();
        if (state.loupeEnabled && state.activeViewport && state.lastPointer) {
          updateLoupeAt(state.activeViewport, state.lastPointer.x, state.lastPointer.y);
        }
      }

      function bindEvents() {
        el('tab-overview').addEventListener('click', () => setActiveTab('overview'));
        el('tab-frame').addEventListener('click', () => setActiveTab('frame'));
        el('tab-ocr').addEventListener('click', () => setActiveTab('ocr'));
        el('rail-reset').addEventListener('click', () => setFilter('all'));

        el('source-raw').addEventListener('click', () => setImageSource('raw'));
        el('source-enhanced').addEventListener('click', () => setImageSource('enhanced'));

        el('layer-none').addEventListener('click', () => setActiveLayer('none'));
        el('layer-screen').addEventListener('click', () => setActiveLayer('screen'));
        el('layer-det1').addEventListener('click', () => setActiveLayer('det1'));
        el('layer-det2-raw').addEventListener('click', () => setActiveLayer('det2-raw'));
        el('layer-det2-split').addEventListener('click', () => setActiveLayer('det2-split'));
        el('layer-det2').addEventListener('click', () => setActiveLayer('det2'));
        el('layer-rec').addEventListener('click', () => setActiveLayer('rec'));

        el('tool-loupe').addEventListener('click', () => {
          state.loupeEnabled = !state.loupeEnabled;
          updateOpticalToolStates();
          renderFrameInspector();
        });
        el('tool-rotate').addEventListener('click', () => {
          state.rotated = !state.rotated;
          updateOpticalToolStates();
          renderFrameInspector();
          if (state.loupeEnabled && state.activeViewport && state.lastPointer) {
            updateLoupeAt(state.activeViewport, state.lastPointer.x, state.lastPointer.y);
          }
        });

        el('step-prev-frame').addEventListener('click', () => stepSelectedFrame(-1));
        el('step-next-frame').addEventListener('click', () => stepSelectedFrame(1));

        // 点击主图空白处取消已锁定的 OCR 框高亮。
        el('current-svg').addEventListener('click', () => {
          if (state.pinnedOcrIndex != null) {
            state.pinnedOcrIndex = null;
            syncOcrHighlight();
          }
        });

        bindViewportLoupe('baseline-viewport');
        bindViewportLoupe('current-viewport');

        document.addEventListener('keydown', (event) => {
          if (event.metaKey || event.ctrlKey || event.altKey) return;
          if (event.target && ['INPUT', 'SELECT', 'TEXTAREA'].includes(event.target.tagName)) return;
          if (state.activeTab !== 'frame' || !state.filteredFrames.length) return;

          const currentFrame = state.framesByIndex.get(state.selectedFrameIndex);
          if (event.key === 'ArrowDown') {
            event.preventDefault();
            stepSelectedFrame(1);
          } else if (event.key === 'ArrowUp') {
            event.preventDefault();
            stepSelectedFrame(-1);
          } else if (event.key === '1') {
            setActiveLayer('none');
          } else if (event.key === '2') {
            setActiveLayer('screen');
          } else if (event.key === '3' && hasDet1Layer(currentFrame)) {
            setActiveLayer('det1');
          } else if (event.key === '4' && hasDet2RawLayer(currentFrame)) {
            setActiveLayer('det2-raw');
          } else if (event.key === '5' && hasDet2SplitLayer(currentFrame)) {
            setActiveLayer('det2-split');
          } else if (event.key === '6' && hasDet2Layer(currentFrame)) {
            setActiveLayer('det2');
          } else if (event.key === '7' && hasRecLayer(currentFrame)) {
            setActiveLayer('rec');
          } else if ((event.key === 'e' || event.key === 'E') && currentFrame && currentFrame.enhanced_image_path) {
            setImageSource(state.imageSource === 'enhanced' ? 'raw' : 'enhanced');
          } else if (event.key === 'z' || event.key === 'Z') {
            state.loupeEnabled = !state.loupeEnabled;
            updateOpticalToolStates();
            renderFrameInspector();
          } else if (event.key === 'r' || event.key === 'R') {
            state.rotated = !state.rotated;
            updateOpticalToolStates();
            renderFrameInspector();
          }
        });
      }

      function init() {
        bindEvents();

        if (MODE === 'single') {
          if (window.__CYCLE_DEBUG_DATA__) {
            applyReport(window.__CYCLE_DEBUG_DATA__, '');
          } else {
            el('empty-state').hidden = false;
          }
          return;
        }

        const navGroup = el('cycle-nav-group');
        const select = el('cycle-select');
        const prevBtn = el('prev-cycle');
        const nextBtn = el('next-cycle');
        const reloadBtn = el('reload-page');
        navGroup.hidden = false;
        reloadBtn.hidden = false;
        reloadBtn.addEventListener('click', () => window.location.reload());

        const manifest = Array.isArray(window.__CYCLE_DEBUG_MANIFEST__) ? window.__CYCLE_DEBUG_MANIFEST__ : [];
        state.manifest = manifest;
        if (!manifest.length) {
          select.disabled = true;
          prevBtn.disabled = true;
          nextBtn.disabled = true;
          el('empty-state').hidden = false;
          return;
        }

        clearNode(select);
        manifest.forEach((entry, index) => {
          const option = document.createElement('option');
          option.value = String(index);
          const stopLabel = STOP_REASON_SHORT[entry.stop_reason] || STOP_REASON_LABELS[entry.stop_reason] || entry.stop_reason || '';
          const machineLabel = entry.machine_name || `机${entry.machine_id}`;
          const shortTime = formatShortTime(entry.local_time_text);
          option.textContent = `${machineLabel} · ${shortTime} · ${stopLabel} · ${entry.captured}→${entry.entered_ocr}→${entry.evidence}`;
          option.title = `${machineLabel} · ${entry.local_time_text || ''} · ${entry.cycle_id || ''}`;
          select.append(option);
        });

        select.addEventListener('change', () => loadCycleByIndex(Number(select.value)));
        prevBtn.addEventListener('click', () => loadCycleByIndex(state.cycleIndex + 1));
        nextBtn.addEventListener('click', () => loadCycleByIndex(state.cycleIndex - 1));
        loadCycleByIndex(0);
      }

      init();
    })();
  </script>
</body>
</html>
"""


def render_cycle_debug_html(*, mode: str) -> str:
    """按总入口或单轮模式渲染独立离线 HTML 页面。

    Args:
        mode: index 表示根目录多周期总入口，single 表示单轮自包含离线页。

    Returns:
        可直接写入 index.html 的完整 UTF-8 HTML 文本。
    """
    # 校验页面模式并选择对应的数据脚本标签。
    if mode == "index":
        data_scripts = '<script src="manifest.js"></script>'
    elif mode == "single":
        data_scripts = '<script src="data.js"></script>'
    else:
        raise ValueError(f"不支持的周期调试页面模式：{mode}")

    # 替换模式与脚本占位符，返回完整离线页面。
    return (
        CYCLE_DEBUG_HTML_TEMPLATE
        .replace("__MODE__", mode)
        .replace("__DATA_SCRIPTS__", data_scripts)
    )
