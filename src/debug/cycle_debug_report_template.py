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
      --bg: #f2f5fa;
      --surface: #ffffff;
      --surface-subtle: #f7f9fc;
      --surface-muted: #eef3f9;
      --border: #dbe3ee;
      --border-soft: #e7edf5;
      --border-strong: #c2cfe0;
      --ink: #1e2a39;
      --ink-regular: #415064;
      --ink-muted: #617288;
      --ink-faint: #8796ab;
      --accent: #376dca;
      --accent-dark: #2556ae;
      --accent-soft: #ebf1fb;
      --accent-border: #c1d4f0;
      --ok: #237a5e;
      --ok-soft: #e9f4f0;
      --ok-border: #badbd0;
      --warn: #a76f1f;
      --warn-soft: #faf3e6;
      --warn-border: #e8d2ab;
      --drop: #b54e4b;
      --drop-soft: #faefee;
      --drop-border: #ebcac9;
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
      --shadow-card: 0 2px 10px rgba(27, 42, 65, 0.045), 0 1px 2px rgba(27, 42, 65, 0.03);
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
      gap: 7px;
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

    .fact-divider {
      width: 1px;
      height: 12px;
      background: var(--border);
      flex: none;
    }

    .fact-group {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      white-space: nowrap;
    }

    .fact-k {
      color: var(--ink-faint);
      font-size: 11.5px;
    }

    .fact-v {
      color: var(--ink-regular);
      font-size: 12px;
      font-weight: 600;
    }

    .fact-slash {
      color: var(--border-strong);
      font-size: 11px;
      margin: 0 1px;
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
      padding: 10px 12px 10px;
      background: var(--surface-subtle);
      border-bottom: 1px solid var(--border-soft);
      display: flex;
      flex-direction: column;
      gap: 8px;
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
      gap: 5px;
    }

    .filter-chip {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 25px;
      padding: 0 8px;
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
      padding: 8px 8px 12px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .frame-card {
      position: relative;
      width: 100%;
      border: 1px solid transparent;
      border-radius: 8px;
      background: transparent;
      padding: 7px 9px 7px 11px;
      display: flex;
      align-items: center;
      gap: 10px;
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

    .svg-det2-source {
      fill: rgba(148, 163, 184, 0.06);
      stroke: #94a3b8;
      stroke-width: 1.2;
      stroke-dasharray: 3 3;
      vector-effect: non-scaling-stroke;
    }

    .svg-det2-box {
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

    .legend-swatch.is-det2-merged {
      border: 1.5px solid #a78bfa;
      background: rgba(167, 139, 250, 0.24);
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
      border-radius: 12px;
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
      padding: 10px 16px 11px;
      display: flex;
      flex-direction: column;
      gap: 4px;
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
      padding: 10px 16px 12px;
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
      gap: 12px;
      flex-wrap: wrap;
    }

    .ocr-strip-left {
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }

    .ocr-strip-title {
      font-size: 12px;
      font-weight: 600;
      color: var(--ink-regular);
    }

    .ocr-strip-summary {
      font-size: 11.5px;
      color: var(--ink-muted);
    }

    .ocr-line-list {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }

    .ocr-item {
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 4px 9px 4px 11px;
      border: 1px solid var(--border);
      border-radius: 7px;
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
      max-width: 1160px;
      width: 100%;
    }

    .banner {
      flex: none;
      padding: 10px 14px;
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

    .final-card {
      flex: none;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
      box-shadow: var(--shadow-card);
    }

    .final-card-header {
      padding: 11px 18px;
      background: var(--surface-subtle);
      border-bottom: 1px solid var(--border-soft);
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }

    .final-card-title {
      font-size: 12.5px;
      font-weight: 600;
      color: var(--ink);
    }

    .final-card-meta {
      font-size: 11.5px;
      color: var(--ink-faint);
    }

    .final-card-body {
      padding: 16px 18px;
    }

    .final-result-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
      gap: 12px;
    }

    .final-result-tile {
      border: 1px solid var(--ok-border);
      background: linear-gradient(180deg, #f6fbf9 0%, #ffffff 100%);
      border-radius: 10px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 9px;
    }

    .result-tile-top {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 10px;
    }

    .result-text {
      font-size: 16px;
      font-weight: 700;
      letter-spacing: 0.02em;
      color: var(--ink);
      word-break: break-all;
    }

    .result-conf {
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 12px;
      font-weight: 700;
      color: var(--ok);
      flex: none;
    }

    .result-conf-bar {
      height: 3px;
      border-radius: 999px;
      background: rgba(35, 122, 94, 0.12);
      overflow: hidden;
    }

    .result-conf-fill {
      height: 100%;
      border-radius: 999px;
      background: var(--ok);
    }

    .result-tile-foot {
      display: flex;
      align-items: center;
      gap: 6px;
      padding-top: 2px;
    }

    .jump-pill {
      display: inline-flex;
      align-items: center;
      gap: 2px;
      height: 22px;
      padding: 0 7px;
      border-radius: 5px;
      border: 1px solid var(--accent-border);
      background: var(--accent-soft);
      color: var(--accent-dark);
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      transition: background-color 120ms var(--ease), border-color 120ms var(--ease);
    }

    .jump-pill:hover {
      background: #dce8fa;
      border-color: var(--accent);
    }

    .vote-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }

    .vote-table th {
      text-align: left;
      padding: 9px 16px;
      border-bottom: 1px solid var(--border);
      color: var(--ink-muted);
      font-weight: 600;
      font-size: 11.5px;
      background: var(--surface-subtle);
    }

    .vote-table td {
      padding: 10px 16px;
      border-bottom: 1px solid var(--border-soft);
      vertical-align: middle;
    }

    .vote-table tbody tr:last-child td {
      border-bottom: 0;
    }

    .vote-table tbody tr.is-winner-row {
      background: rgba(233, 244, 240, 0.45);
    }

    .vote-table tbody tr.is-muted-row {
      color: var(--ink-muted);
      background: rgba(247, 249, 252, 0.55);
    }

    .vote-table tbody tr.orient-toggle-row td {
      padding: 0;
      background: var(--surface-subtle);
    }

    .orient-toggle-btn {
      width: 100%;
      border: 0;
      background: transparent;
      padding: 7px 16px;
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
      height: 21px;
      padding: 0 7px;
      border-radius: 5px;
      background: var(--surface-muted);
      border: 1px solid var(--border);
      color: var(--ink-regular);
      font-size: 11.5px;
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
      gap: 3px;
      height: 19px;
      padding: 0 6px;
      border-radius: 999px;
      background: var(--ok-soft);
      border: 1px solid var(--ok-border);
      color: var(--ok);
      font-size: 10.5px;
      font-weight: 600;
    }

    .vote-bar-cell {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      min-width: 78px;
    }

    .vote-bar-track {
      display: inline-flex;
      align-items: center;
      width: 52px;
      height: 5px;
      border-radius: 999px;
      background: var(--surface-muted);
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
      gap: 5px;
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
      html, body { overflow: auto; height: auto; }
      .shell { height: auto; min-height: 100dvh; }
      .topbar { height: auto; min-height: 52px; padding: 8px 14px; flex-wrap: wrap; }
      .facts { flex-wrap: wrap; overflow-x: visible; }
      .workspace { grid-template-columns: 1fr; }
      .rail { max-height: 360px; border-right: 0; border-bottom: 1px solid var(--border); }
      .stage-body { padding: 12px; }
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
        <button id="tab-frame" class="seg-btn active" type="button" role="tab" aria-selected="true">
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <rect x="2" y="3" width="12" height="10" rx="2" stroke="currentColor" stroke-width="1.4"/>
            <path d="M5 6.5H11M5 9.5H8.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
          </svg>
          <span>逐帧检验</span>
        </button>
        <button id="tab-ocr" class="seg-btn" type="button" role="tab" aria-selected="false">
          <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
            <path d="M3 4.5H13M3 8H13M3 11.5H9.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
          </svg>
          <span>OCR终选</span>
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
        <div id="frame-panel" class="stage-body">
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
                  <button id="layer-det2" class="glass-btn is-det2-toggle" type="button" title="第二次检测与合并框（快捷键 4）">二检</button>
                  <button id="layer-rec" class="glass-btn is-ocr-toggle" type="button" title="文字识别与终选框（快捷键 5）">REC</button>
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

        <div id="ocr-panel" class="stage-body" hidden></div>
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
        activeTab: 'frame',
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

      function appendFactDivider(container) {
        if (!container.childNodes.length) return;
        const div = document.createElement('span');
        div.className = 'fact-divider';
        container.append(div);
      }

      function updateHeaderFacts(report) {
        const container = el('cycle-facts');
        clearNode(container);
        el('topbar-divider').hidden = false;

        const stopText = STOP_REASON_LABELS[report.stop_reason] || report.stop_reason || '未知停拍';
        const stopPill = document.createElement('span');
        const stopTone = report.stop_reason === 'capture_timeout'
          ? 'is-warn'
          : report.stop_reason === 'frame_processing_failed'
            ? 'is-drop'
            : report.stop_reason === 'qualified_frame_count'
              ? 'is-ok'
              : 'is-neutral';
        stopPill.className = `fact-pill ${stopTone}`;
        stopPill.textContent = stopText;
        container.append(stopPill);

        const timings = report.timings || {};
        const timingEntries = [];
        if (timings.capture_ms != null) timingEntries.push(['采', formatMs(timings.capture_ms)]);
        if (timings.screening_ms != null) timingEntries.push(['筛', formatMs(timings.screening_ms)]);
        if (timings.ocr_ms != null) timingEntries.push(['OCR', formatMs(timings.ocr_ms)]);
        if (timingEntries.length) {
          appendFactDivider(container);
          const group = document.createElement('span');
          group.className = 'fact-group';
          timingEntries.forEach(([label, value], idx) => {
            if (idx > 0) {
              const slash = document.createElement('span');
              slash.className = 'fact-slash';
              slash.textContent = '/';
              group.append(slash);
            }
            appendFactPair(group, label, value);
          });
          container.append(group);
        }

        const capture = report.capture || {};
        if (capture.retained_frame_count != null) {
          const missingImages = capture.retained_frame_count > (report.funnel?.captured || 0);
          const retainedText = `${capture.retained_frame_count} 帧${missingImages ? '（部分无图可查）' : ''}`;
          appendFactPair(container, '采集保留', retainedText);
        }
        if (capture.cold_start_skipped_frame_count != null) {
          appendFactPair(container, '冷启动跳过', `${capture.cold_start_skipped_frame_count} 帧`);
        }
        const configuredFps = capture.accepted_capture_fps ?? capture.target_capture_fps;
        const actualFps = capture.actual_frame_rate_fps;
        if (configuredFps != null || actualFps != null) {
          appendFactDivider(container);
          const group = document.createElement('span');
          group.className = 'fact-group';
          const configuredLabel = capture.accepted_capture_fps == null ? '相机设定目标' : '相机设定读回值';
          const configuredText = `${Number(configuredFps)} FPS${capture.accepted_capture_fps == null ? '（目标）' : ''}`;
          group.title = configuredFps == null ? '主机有效帧率' : `主机有效帧率 / ${configuredLabel}`;
          const label = document.createElement('span');
          label.className = 'fact-k';
          label.textContent = '帧率';
          group.append(label);
          if (actualFps != null && configuredFps != null) {
            const actualSpan = document.createElement('span');
            actualSpan.className = 'fact-v mono';
            actualSpan.textContent = Number(actualFps).toFixed(1);
            const targetSpan = document.createElement('span');
            targetSpan.className = 'fact-k mono';
            targetSpan.textContent = `/ ${configuredText}`;
            group.append(actualSpan, targetSpan);
          } else if (actualFps != null) {
            const actualSpan = document.createElement('span');
            actualSpan.className = 'fact-v mono';
            actualSpan.textContent = `${Number(actualFps).toFixed(1)} FPS`;
            group.append(actualSpan);
          } else {
            const targetSpan = document.createElement('span');
            targetSpan.className = 'fact-v mono';
            targetSpan.textContent = configuredText;
            group.append(targetSpan);
          }
          container.append(group);
        }

        if (capture.resulting_frame_rate_fps != null) {
          appendFactPair(container, '设备预计', `${Number(capture.resulting_frame_rate_fps).toFixed(2)} FPS`);
        }
        if (capture.abnormal_image_count > 0) {
          const lossPill = document.createElement('span');
          lossPill.className = 'fact-pill is-warn';
          lossPill.textContent = `弃帧 ${capture.abnormal_image_count} · 丢包帧 ${capture.packet_loss_frame_count}`;
          lossPill.title = `SDK 报告丢包 ${capture.lost_packet_count} 个，`
            + `Mono8 长度异常 ${capture.invalid_payload_frame_count} 张`;
          container.append(lossPill);
        }

        if (capture.frame_number_gap_count > 0) {
          const gapPill = document.createElement('span');
          gapPill.className = 'fact-pill is-warn';
          gapPill.textContent = `跳号 ${capture.frame_number_gap_count}(+${capture.possible_missing_frame_count})`;
          gapPill.title = '相邻有效帧的编号缺口，可能包含已丢弃的异常帧';
          container.append(gapPill);
        }

        const hardware = report.hardware || null;
        if (hardware && (Array.isArray(hardware.camera_region) || hardware.camera_exposure_time_us != null)) {
          appendFactDivider(container);
          const group = document.createElement('span');
          group.className = 'fact-group';
          let added = false;
          if (Array.isArray(hardware.camera_region) && hardware.camera_region.length >= 4) {
            const [rx, ry, rw, rh] = hardware.camera_region;
            appendFactPair(group, 'ROI', `${rx},${ry}·${rw}×${rh}`);
            added = true;
          }
          if (hardware.camera_exposure_time_us != null) {
            if (added) {
              const slash = document.createElement('span');
              slash.className = 'fact-slash';
              slash.textContent = '/';
              group.append(slash);
            }
            const gain = hardware.camera_gain != null && Number(hardware.camera_gain) > 0
              ? `·G${Number(hardware.camera_gain)}`
              : '';
            appendFactPair(group, '曝光', `${Number(hardware.camera_exposure_time_us)}μs${gain}`);
          }
          container.append(group);
        }

        const thresholds = report.thresholds || {};
        if (thresholds.motion_roi_top != null && thresholds.motion_roi_bottom != null) {
          appendFactDivider(container);
          const band = `[${thresholds.motion_roi_top}, ${thresholds.motion_roi_bottom})`;
          appendFactPair(container, '位移条带（传感器行）', band);
        }

        const frequency = report.frequency || null;
        if (frequency && frequency.latest_hz != null) {
          appendFactDivider(container);
          const group = document.createElement('span');
          group.className = 'fact-group';
          if (Array.isArray(frequency.values_hz) && frequency.values_hz.length > 1) {
            group.title = `本轮读数：${frequency.values_hz.join(' / ')} Hz`;
          }
          appendFactPair(group, '频率', `${Number(frequency.latest_hz).toFixed(1)}Hz`);
          container.append(group);
        }

        const ocrFinal = report.ocr_final || {};
        if (ocrFinal.error) {
          const errPill = document.createElement('span');
          errPill.className = 'fact-pill is-drop';
          errPill.textContent = 'OCR失败';
          container.append(errPill);
        } else if (ocrFinal.review_reason) {
          const revPill = document.createElement('span');
          revPill.className = 'fact-pill is-warn';
          revPill.textContent = '待复核';
          container.append(revPill);
        }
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
        el('rail-count').textContent = state.activeFilter === 'all'
          ? `${total} 帧`
          : `${visibleCount} / ${total}`;
        el('rail-reset').hidden = state.activeFilter === 'all';

        const chips = [
          { key: 'all', label: '全部', count: total, tone: '' },
          { key: 'dropped_no_text', label: '无字', count: f.discarded_no_text || 0, tone: 'tone-drop' },
          { key: 'dropped_edge', label: '边缘', count: f.discarded_edge || 0, tone: 'tone-drop' },
          { key: 'dropped_displacement', label: '位移', count: f.discarded_displacement || 0, tone: 'tone-drop' },
          { key: 'truncated', label: '超限', count: f.truncated || 0, tone: 'tone-warn', hideZero: true },
          { key: 'passed_screening', label: '已筛未送', count: f.passed_screening || 0, tone: 'tone-warn', hideZero: true },
          { key: 'unscreened', label: '未筛完', count: f.unscreened || 0, tone: 'tone-warn', hideZero: true },
          { key: 'ocr', label: '进OCR', count: f.entered_ocr || 0, tone: 'tone-accent' },
          { key: 'evidence', label: '证据', count: f.evidence || 0, tone: 'tone-ok' },
        ];

        chips.forEach((item) => {
          if (item.hideZero && item.count === 0) return;
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = `filter-chip ${item.tone} ${state.activeFilter === item.key ? 'active' : ''}`.trim();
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

        state.filteredFrames.forEach((frame) => {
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
          sub.append(metric);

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
        return Boolean(frame && frame.ocr && frame.ocr.detection);
      }

      function hasDet2Layer(frame) {
        const det = frame && frame.ocr && frame.ocr.detection;
        if (!det) return false;
        const orientationUnknown = Boolean(state.report && state.report.ocr_final && state.report.ocr_final.orientation_unknown);
        if (!orientationUnknown) return true;
        return Boolean(
          (det.second_boxes && det.second_boxes.length)
          || (det.second_skipped_boxes && det.second_skipped_boxes.length)
          || (det.second_merge_sources && det.second_merge_sources.length)
        );
      }

      function hasRecLayer(frame) {
        return Boolean(frame && frame.ocr && frame.ocr.lines && frame.ocr.lines.length > 0);
      }

      function resolveEffectiveLayer(frame) {
        if (state.activeLayer === 'none') return 'none';
        if (state.activeLayer === 'det1') return hasDet1Layer(frame) ? 'det1' : 'screen';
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

        // 绘制保留的有效文字组及其宽×高标注。
        const fontSize = Math.max(10, Math.round(height * 0.062));
        const pillHeight = Math.round(fontSize * 1.48);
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
          title.textContent = `有效文字组 #${index + 1}：${item.width}×${item.height}px（${item.box_count} 框）`;
          rect.append(title);
          group.append(rect);

          const labelText = `${item.width}×${item.height}`;
          const estWidth = Math.max(46, Math.round(labelText.length * fontSize * 0.6 + 10));
          const pillX = Math.max(2, Math.min(width - estWidth - 2, x1));
          const aboveY = y1 - pillHeight - 3;
          const pillY = aboveY >= 2 ? aboveY : Math.min(height - pillHeight - 2, y1 + 2);
          const tagGroup = createSvg('g', { 'pointer-events': 'none' });
          if (state.rotated) {
            const cx = pillX + estWidth / 2;
            const cy = pillY + pillHeight / 2;
            tagGroup.setAttribute('transform', `rotate(180 ${cx} ${cy})`);
          }
          tagGroup.append(createSvg('rect', {
            x: pillX,
            y: pillY,
            width: estWidth,
            height: pillHeight,
            rx: 3,
            fill: 'rgba(12, 17, 26, 0.88)',
            stroke: 'rgba(245, 158, 11, 0.72)',
            'stroke-width': 1,
            'vector-effect': 'non-scaling-stroke',
          }));
          const textNode = createSvg('text', {
            x: pillX + 5,
            y: pillY + pillHeight * 0.73,
            fill: '#fde68a',
            'font-size': fontSize,
            'font-family': 'JetBrains Mono, SFMono-Regular, Menlo, Consolas, monospace',
            'font-weight': '600',
          });
          textNode.textContent = labelText;
          tagGroup.append(textNode);
          group.append(tagGroup);
        });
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
          title.textContent = item.merged ? `合并二检框（${item.source_count} 碎片）` : '二检框';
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
          items.push({ swatch: 'is-group', label: `有效组 (${(det.initial_groups || []).length})` });
          if ((det.filtered_initial_groups || []).length) {
            items.push({ swatch: 'is-group-filtered', label: `尺寸滤除 (${det.filtered_initial_groups.length})` });
          }
          if ((det.crops || []).length) {
            items.push({ swatch: 'is-crop', label: `裁剪带 (${det.crops.length})` });
          }
          if (det.full_image_fallback) {
            items.push({ swatch: 'is-group-filtered', label: '整图兜底' });
          }
        } else if (effectiveLayer === 'det2' && det) {
          const secondBoxes = det.second_boxes || [];
          const mergedCount = secondBoxes.filter((item) => item.merged).length;
          items.push({ swatch: 'is-det1', label: `二检框 (${secondBoxes.length - mergedCount})` });
          if (mergedCount) {
            items.push({ swatch: 'is-det2-merged', label: `合并框 (${mergedCount})` });
          }
          if ((det.second_merge_sources || []).length) {
            items.push({ swatch: 'is-det2-source', label: `合并前碎片 (${det.second_merge_sources.length})` });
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
          if (det) {
            const firstCount = (det.first_polygons || []).length;
            const groupCount = (det.initial_groups || []).length;
            const secondCount = (det.second_boxes || []).length;
            summaryParts.push(`一检 ${firstCount}`);
            summaryParts.push(`${groupCount}组`);
            if (det.full_image_fallback) summaryParts.push('整图兜底');
            if (secondCount || (det.second_skipped_boxes || []).length) {
              summaryParts.push(`二检 ${secondCount}`);
            }
            if ((det.second_skipped_boxes || []).length) {
              summaryParts.push(`跳过 ${det.second_skipped_boxes.length}`);
            }
          }
          if (orient) {
            if (orient.voted && orient.direction != null) {
              summaryParts.push(`判向 ${orient.direction}°${orient.is_selected ? '(代表)' : ''}`);
            } else if (orient.direction != null) {
              summaryParts.push(`判向 ${orient.direction}°(未入档)`);
            } else if (orient.reason) {
              summaryParts.push(`判向弃权 · ${orient.reason}`);
            }
          }
          if (lines.length) {
            summaryParts.push(`REC ${lines.length}`);
            if (evidenceLines) summaryParts.push(`证据 ${evidenceLines}`);
            if (adoptedLines) summaryParts.push(`采纳 ${adoptedLines}`);
            if (filteredLines) summaryParts.push(`过滤 ${filteredLines}`);
          } else if (hasMissingOcrResult(frame)) {
            summaryParts.push('OCR失败，未取得结果');
          } else {
            summaryParts.push('REC 无检出');
          }
          summary.textContent = summaryParts.join(' · ');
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
              if (item.status === 'column_filtered' && item.column_id != null) {
                st.textContent = item.column_tied
                  ? `列${item.column_id}·平票`
                  : (item.column_winner ? `列${item.column_id}·${item.column_winner}胜` : `列${item.column_id}`);
              } else {
                st.textContent = OCR_STATUS_LABELS[item.status] || item.status;
              }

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
        const det2Ready = hasDet2Layer(frame);
        const recReady = hasRecLayer(frame);
        const effectiveLayer = resolveEffectiveLayer(frame);
        el('layer-none').classList.toggle('active', effectiveLayer === 'none');
        el('layer-screen').classList.toggle('active', effectiveLayer === 'screen');
        el('layer-det1').disabled = !det1Ready;
        el('layer-det1').classList.toggle('active', effectiveLayer === 'det1');
        el('layer-det2').disabled = !det2Ready;
        el('layer-det2').classList.toggle('active', effectiveLayer === 'det2');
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

      function createFrameJumpPill(frameId, targetLayer = 'rec') {
        const frame = state.framesById.get(frameId);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'jump-pill';
        btn.textContent = frame ? `#${padFrame(frame.frame_index)} ↗` : frameId;
        if (frame) {
          const layerHint = targetLayer === 'det1' ? '一检文字组' : '识别框';
          btn.title = `跳转到第 ${padFrame(frame.frame_index)} 帧并查看${layerHint}`;
          btn.addEventListener('click', () => {
            if (targetLayer === 'det1' && hasDet1Layer(frame)) {
              state.activeLayer = 'det1';
            } else if (targetLayer === 'det2' && hasDet2Layer(frame)) {
              state.activeLayer = 'det2';
            } else if (targetLayer === 'rec' && hasRecLayer(frame)) {
              state.activeLayer = 'rec';
            }
            setActiveTab('frame');
            selectFrame(frame.frame_index, { ensureVisible: true });
          });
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
        table.className = 'vote-table';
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
        const funnel = report.funnel || {};
        const timings = report.timings || {};
        const orientation = ocr.orientation || null;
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

        // 顶部终选概要 KPI 卡。
        const summaryCard = document.createElement('div');
        summaryCard.className = 'readout-card';
        const kpiGrid = document.createElement('div');
        kpiGrid.className = 'kpi-grid';

        const finalLines = ocr.recognized_lines || [];
        const finalConfs = ocr.recognized_confidences || [];
        const finalFrameIds = ocr.line_frame_ids || [];
        const validConfs = finalConfs.filter((v) => v != null && Number.isFinite(Number(v))).map(Number);
        const minWinnerConf = validConfs.length ? Math.min(...validConfs) : null;

        const lineCountNode = document.createDocumentFragment();
        const lineCountNum = document.createElement('span');
        lineCountNum.className = 'mono';
        lineCountNum.textContent = String(finalLines.length);
        const lineCountUnit = document.createElement('span');
        lineCountUnit.className = 'kpi-unit';
        lineCountUnit.textContent = '行';
        lineCountNode.append(lineCountNum, lineCountUnit);

        let orientValue = ocr.executed ? (ocr.orientation_unknown ? '未明' : '已确认') : '未执行';
        let orientLimit = '';
        let orientSub = '';
        let orientTone = !ocr.executed ? '' : (ocr.orientation_unknown ? 'is-warn' : 'is-ok');
        let orientMono = false;
        if (orientation) {
          const votes = orientation.votes || {};
          if (orientation.direction != null) {
            orientValue = `${orientation.direction}°`;
            orientTone = 'is-ok';
            orientMono = true;
            if (orientation.voting_group_count != null) {
              orientLimit = `${orientation.voting_group_count}组档 · ${votes['0'] || 0}:${votes['180'] || 0}`;
            }
            if (orientation.selected_frame_index != null) {
              orientSub = `代表 #${padFrame(orientation.selected_frame_index)}`;
            }
          } else {
            orientValue = '未明';
            orientTone = 'is-warn';
            orientSub = orientation.reason || '';
          }
        } else if (ocr.executed && ocr.error && !ocr.orientation_unknown) {
          orientValue = '未完成';
          orientTone = '';
        }

        const stageTimingParts = [];
        const stages = timings.ocr_stages || null;
        if (stages) {
          if (stages.first_det_ms != null) stageTimingParts.push(`一检 ${formatMs(stages.first_det_ms)}`);
          if (stages.orientation_ms != null && stages.orientation_ms >= 1) {
            stageTimingParts.push(`判向 ${formatMs(stages.orientation_ms)}`);
          }
          if (stages.second_det_ms != null) stageTimingParts.push(`二检 ${formatMs(stages.second_det_ms)}`);
          if (stages.rec_ms != null) stageTimingParts.push(`REC ${formatMs(stages.rec_ms)}`);
        }

        kpiGrid.append(
          createKpiCell({
            label: '最终识别行数',
            valueNode: lineCountNode,
            limit: `进OCR ${funnel.entered_ocr || 0} · 证据 ${funnel.evidence || 0}`,
            valueTone: finalLines.length ? 'is-ok' : (ocr.error ? 'is-drop' : 'is-warn'),
            isMonoValue: false,
          }),
          createKpiCell({
            label: '终选置信度门槛',
            value: ocr.min_confidence != null ? `≥ ${Number(ocr.min_confidence).toFixed(3)}` : '—',
            limit: minWinnerConf != null ? `最低 ${minWinnerConf.toFixed(3)}` : '',
            valueTone: 'is-accent',
          }),
          createKpiCell({
            label: '字符方向',
            value: orientValue,
            limit: orientLimit,
            sub: orientSub,
            valueTone: orientTone,
            isMonoValue: orientMono,
          }),
          createKpiCell({
            label: 'OCR 耗时',
            value: formatMs(timings.ocr_ms),
            limit: timings.enhancement_ms != null ? `增强 ${formatMs(timings.enhancement_ms)}` : '',
            sub: stageTimingParts.join(' · '),
          }),
        );
        summaryCard.append(kpiGrid);
        stack.append(summaryCard);

        // 方向判定卡片。
        if (orientation && Array.isArray(orientation.candidates) && orientation.candidates.length) {
          stack.append(buildOrientationCard(orientation));
        }

        // 最终识别输出卡片。
        const outputCard = document.createElement('div');
        outputCard.className = 'final-card';
        const outputHeader = document.createElement('div');
        outputHeader.className = 'final-card-header';
        const outputTitle = document.createElement('span');
        outputTitle.className = 'final-card-title';
        outputTitle.textContent = '最终识别输出';
        outputHeader.append(outputTitle);
        outputCard.append(outputHeader);

        const outputBody = document.createElement('div');
        outputBody.className = 'final-card-body';
        if (!finalLines.length) {
          const empty = document.createElement('div');
          empty.style.color = 'var(--ink-muted)';
          empty.textContent = ocr.error ? 'OCR失败' : (ocr.executed ? '未选出最终文字' : '未执行 OCR');
          outputBody.append(empty);
        } else {
          const resultGrid = document.createElement('div');
          resultGrid.className = 'final-result-grid';
          finalLines.forEach((text, idx) => {
            const tile = document.createElement('div');
            tile.className = 'final-result-tile';

            const top = document.createElement('div');
            top.className = 'result-tile-top';
            const txt = document.createElement('div');
            txt.className = 'result-text mono';
            txt.textContent = text;
            const conf = document.createElement('span');
            conf.className = 'result-conf';
            const confNum = finalConfs[idx] != null ? Number(finalConfs[idx]) : null;
            conf.textContent = confNum != null ? confNum.toFixed(3) : '—';
            top.append(txt, conf);

            const confBar = document.createElement('div');
            confBar.className = 'result-conf-bar';
            const confFill = document.createElement('div');
            confFill.className = 'result-conf-fill';
            confFill.style.width = `${clampPercent(confNum != null ? confNum : 0)}%`;
            confBar.append(confFill);

            const foot = document.createElement('div');
            foot.className = 'result-tile-foot';
            const links = document.createElement('span');
            links.className = 'frame-links';
            (finalFrameIds[idx] || []).forEach((fid) => links.append(createFrameJumpPill(fid, 'rec')));
            foot.append(links);

            tile.append(top, confBar, foot);
            resultGrid.append(tile);
          });
          outputBody.append(resultGrid);
        }
        outputCard.append(outputBody);
        stack.append(outputCard);

        // 各类候选投票明细卡片。
        const votesByCategory = ocr.votes_by_category || {};
        const categories = ['>8 位', '8 位', '3 位', '2 位'];
        const totalCandidates = categories.reduce((sum, cat) => sum + (votesByCategory[cat] || []).length, 0);
        if (totalCandidates > 0) {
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

          const table = document.createElement('table');
          table.className = 'vote-table';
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
          stack.append(voteCard);
        }

        panel.append(stack);
      }

      function setActiveTab(tab) {
        state.activeTab = tab;
        const isFrame = tab === 'frame';
        el('tab-frame').classList.toggle('active', isFrame);
        el('tab-frame').setAttribute('aria-selected', String(isFrame));
        el('tab-ocr').classList.toggle('active', !isFrame);
        el('tab-ocr').setAttribute('aria-selected', String(!isFrame));
        el('frame-panel').hidden = !isFrame;
        el('ocr-panel').hidden = isFrame;
        if (!isFrame) hideLoupe();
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

      function setFilter(filterKey) {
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
        selectFrame(stillExists ? state.selectedFrameIndex : state.filteredFrames[0].frame_index);
      }

      function applyReport(report, assetPrefix) {
        state.report = report;
        state.assetPrefix = assetPrefix;
        state.activeFilter = 'all';
        state.framesByIndex = new Map();
        state.framesById = new Map();
        const frames = report.frames || [];
        // 旧报告没有中间状态计数，仍按帧明细显示。
        const funnel = report.funnel ||= {};
        funnel.passed_screening ??= frames.filter((frame) => frame.stage_outcome === 'passed_screening').length;
        funnel.unscreened ??= frames.filter((frame) => frame.stage_outcome === 'unscreened').length;
        frames.forEach((frame) => {
          state.framesByIndex.set(frame.frame_index, frame);
          state.framesById.set(frame.frame_id, frame);
        });
        state.filteredFrames = frames.slice();

        el('empty-state').hidden = true;
        el('workspace').hidden = false;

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
        renderFunnelBar(report);
        renderFilterBar(report);
        renderFrameList();
        el('frame-list').scrollTop = 0;
        renderOcrFinalPanel(report);
        setActiveTab('frame');
        updateOpticalToolStates();
        if (state.filteredFrames.length) {
          selectFrame(state.filteredFrames[0].frame_index);
        } else {
          state.selectedFrameIndex = null;
          hideLoupe();
          el('workspace').hidden = true;
          const error = report.ocr_final?.error;
          el('empty-state-text').textContent = error
            ? `本轮无图可查，故障原因：${error}`
            : '本轮未采集到有效图像，未进入初筛和 OCR。';
          el('empty-state').hidden = false;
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
          el('workspace').hidden = true;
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
        el('tab-frame').addEventListener('click', () => setActiveTab('frame'));
        el('tab-ocr').addEventListener('click', () => setActiveTab('ocr'));
        el('rail-reset').addEventListener('click', () => setFilter('all'));

        el('source-raw').addEventListener('click', () => setImageSource('raw'));
        el('source-enhanced').addEventListener('click', () => setImageSource('enhanced'));

        el('layer-none').addEventListener('click', () => setActiveLayer('none'));
        el('layer-screen').addEventListener('click', () => setActiveLayer('screen'));
        el('layer-det1').addEventListener('click', () => setActiveLayer('det1'));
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
          } else if (event.key === '4' && hasDet2Layer(currentFrame)) {
            setActiveLayer('det2');
          } else if (event.key === '5' && hasRecLayer(currentFrame)) {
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
