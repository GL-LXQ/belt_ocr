"""提供现场周期调试报告的离线独立 HTML 模板。"""

# 总入口与单轮目录共用同一份零外链离线模板，通过 mode 占位符切换多轮或单轮视图。
CYCLE_DEBUG_HTML_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>BeltVision 周期调试</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f3f5f8;
      --surface: #ffffff;
      --surface-alt: #f8fafc;
      --border: #dde3ec;
      --border-strong: #c4cfde;
      --ink: #182230;
      --ink-muted: #5a6a7e;
      --ink-faint: #92a0b2;
      --accent: #1d5fd6;
      --accent-soft: #edf3ff;
      --ok: #13795b;
      --ok-soft: #e9f7f2;
      --warn: #b26a00;
      --warn-soft: #fff5e5;
      --drop: #c03846;
      --drop-soft: #fdf0f1;
      --mono: "JetBrains Mono", "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
      --sans: "Microsoft YaHei", "PingFang SC", system-ui, -apple-system, sans-serif;
    }

    * { box-sizing: border-box; }

    html, body {
      margin: 0;
      height: 100%;
      background: var(--bg);
      color: var(--ink);
      font-family: var(--sans);
      font-size: 13px;
      line-height: 1.4;
      overflow: hidden;
    }

    .tnum {
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
    }

    .shell {
      display: flex;
      flex-direction: column;
      height: 100dvh;
    }

    /* 顶部双行精简栏：第一行周期上下文，第二行管道漏斗筛选。 */
    .topbar {
      flex: none;
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 8px 14px 9px;
      display: flex;
      flex-direction: column;
      gap: 7px;
    }

    .context-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      min-height: 28px;
    }

    .switcher {
      display: flex;
      align-items: center;
      gap: 6px;
      min-width: 0;
    }

    .btn, .select {
      height: 28px;
      padding: 0 9px;
      border: 1px solid var(--border-strong);
      border-radius: 5px;
      background: var(--surface);
      color: var(--ink);
      font: inherit;
      cursor: pointer;
    }

    .btn:hover:not(:disabled) {
      background: var(--surface-alt);
      border-color: #9cb0c9;
    }

    .btn:disabled {
      opacity: 0.4;
      cursor: default;
    }

    .select {
      min-width: 260px;
      max-width: 440px;
      padding-right: 24px;
    }

    .single-title {
      font-weight: 600;
      font-size: 13.5px;
      white-space: nowrap;
    }

    .facts {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      color: var(--ink-muted);
      font-size: 12px;
    }

    .fact-sep {
      color: var(--border-strong);
    }

    .fact-strong {
      color: var(--ink);
      font-weight: 600;
    }

    .fact-warn {
      color: var(--warn);
      font-weight: 600;
    }

    .fact-drop {
      color: var(--drop);
      font-weight: 600;
    }

    /* 管道漏斗：位置即流程，点击即筛选。 */
    .funnel-row {
      display: flex;
      align-items: center;
      gap: 4px;
      overflow-x: auto;
      padding-bottom: 1px;
    }

    .stage-btn {
      display: inline-flex;
      align-items: baseline;
      gap: 6px;
      height: 28px;
      padding: 0 10px;
      border: 1px solid var(--border);
      border-radius: 5px;
      background: var(--surface-alt);
      color: var(--ink-muted);
      font: inherit;
      font-size: 12px;
      cursor: pointer;
      white-space: nowrap;
      transition: border-color 120ms ease, background-color 120ms ease, color 120ms ease;
    }

    .stage-btn strong {
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 13px;
      color: var(--ink);
    }

    .stage-btn:hover {
      border-color: var(--border-strong);
      background: #eef3fa;
    }

    .stage-btn.active {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: var(--accent);
    }

    .stage-btn.active strong {
      color: var(--accent);
    }

    .stage-btn.is-evidence strong {
      color: var(--ok);
    }

    .stage-btn.is-evidence.active {
      border-color: var(--ok);
      background: var(--ok-soft);
      color: var(--ok);
    }

    .drop-link {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      height: 24px;
      padding: 0 6px;
      border: 1px solid transparent;
      border-radius: 4px;
      background: transparent;
      color: var(--ink-faint);
      font-family: var(--mono);
      font-variant-numeric: tabular-nums;
      font-size: 11.5px;
      cursor: default;
      white-space: nowrap;
    }

    .drop-link.has-drops {
      color: var(--drop);
      cursor: pointer;
    }

    .drop-link.has-drops:hover {
      background: var(--drop-soft);
      border-color: #f0c2c7;
    }

    .drop-link.active {
      background: var(--drop-soft);
      border-color: var(--drop);
      color: var(--drop);
      font-weight: 600;
    }

    .arrow-only {
      color: var(--ink-faint);
      font-size: 11px;
      padding: 0 2px;
      user-select: none;
    }

    /* 主分栏：左紧凑帧表 + 右大画布检验台。 */
    .workspace {
      flex: 1;
      min-height: 0;
      display: grid;
      grid-template-columns: 456px minmax(0, 1fr);
    }

    .rail {
      min-height: 0;
      border-right: 1px solid var(--border);
      background: var(--surface);
      overflow-y: auto;
      overflow-x: hidden;
    }

    .frame-table {
      width: 100%;
      border-collapse: collapse;
      table-layout: fixed;
    }

    .frame-table thead th {
      position: sticky;
      top: 0;
      z-index: 2;
      background: var(--surface-alt);
      border-bottom: 1px solid var(--border);
      padding: 6px 5px;
      font-size: 11.5px;
      font-weight: 600;
      color: var(--ink-muted);
      text-align: left;
      white-space: nowrap;
    }

    .frame-table thead th.col-idx { width: 32px; text-align: right; padding-right: 6px; }
    .frame-table thead th.col-thumb { width: 106px; }
    .frame-table thead th.col-ms { width: 54px; text-align: right; }
    .frame-table thead th.col-gate { width: 24px; text-align: center; }
    .frame-table thead th.col-disp { width: 138px; }
    .frame-table thead th.col-dest { width: 54px; text-align: right; padding-right: 8px; }

    .frame-row {
      border-bottom: 1px solid #edf1f6;
      cursor: pointer;
      transition: background-color 80ms ease;
    }

    .frame-row:hover {
      background: #f5f8fc;
    }

    .frame-row.is-dropped {
      color: var(--ink-muted);
    }

    .frame-row.is-dropped .thumb {
      opacity: 0.68;
    }

    .frame-row.selected {
      background: var(--accent-soft);
      box-shadow: inset 3px 0 0 var(--accent);
    }

    .frame-row.selected .thumb {
      opacity: 1;
    }

    .frame-row td {
      padding: 4px 5px;
      vertical-align: middle;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .cell-idx {
      text-align: right;
      padding-right: 6px !important;
      color: var(--ink-muted);
      font-size: 11.5px;
    }

    .thumb {
      display: block;
      width: 98px;
      height: 18px;
      object-fit: cover;
      background: #10151d;
      border-radius: 2px;
      border: 1px solid #d5dde8;
    }

    .cell-ms {
      text-align: right;
      font-size: 11.5px;
      color: var(--ink-muted);
    }

    .cell-gate {
      text-align: center;
      font-size: 12px;
      line-height: 1;
    }

    .gate-pass {
      color: var(--ok);
    }

    .gate-fail {
      color: var(--drop);
      font-weight: 700;
    }

    .cell-disp {
      font-size: 11.5px;
    }

    .disp-pass {
      color: var(--ink);
    }

    .disp-warn {
      color: var(--warn);
    }

    .disp-fail {
      color: var(--drop);
    }

    .disp-faint {
      color: var(--ink-faint);
    }

    .anchor-mark {
      color: var(--accent);
      margin-left: 4px;
      font-size: 10px;
    }

    .cell-dest {
      text-align: right;
      padding-right: 8px !important;
      font-size: 11.5px;
      font-weight: 600;
    }

    .dest-ocr { color: var(--accent); }
    .dest-evidence { color: var(--ok); }
    .dest-truncated { color: var(--warn); font-weight: 500; }

    /* 右侧视觉检验台。 */
    .stage {
      min-height: 0;
      display: flex;
      flex-direction: column;
      background: var(--bg);
    }

    .stage-bar {
      flex: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 7px 14px;
      background: var(--surface);
      border-bottom: 1px solid var(--border);
    }

    .tabs, .layers {
      display: flex;
      align-items: center;
      gap: 4px;
    }

    .tab-btn, .layer-btn {
      height: 26px;
      padding: 0 10px;
      border: 1px solid transparent;
      border-radius: 5px;
      background: transparent;
      color: var(--ink-muted);
      font: inherit;
      font-size: 12px;
      cursor: pointer;
    }

    .tab-btn:hover, .layer-btn:hover {
      background: var(--surface-alt);
      color: var(--ink);
    }

    .tab-btn.active {
      background: var(--accent-soft);
      border-color: #c4d7fb;
      color: var(--accent);
      font-weight: 600;
    }

    .layer-btn {
      border-color: var(--border);
      background: var(--surface);
    }

    .layer-btn.active {
      border-color: var(--ink);
      background: var(--ink);
      color: #ffffff;
    }

    .layer-btn:disabled {
      opacity: 0.35;
      cursor: default;
    }

    .review-dot {
      display: inline-block;
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--warn);
      margin-left: 5px;
      vertical-align: middle;
    }

    .stage-body {
      flex: 1;
      min-height: 0;
      overflow-y: auto;
      padding: 12px 14px 18px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }

    .canvas-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 10px 12px 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .frame-figure {
      margin: 0;
      display: flex;
      flex-direction: column;
      gap: 5px;
    }

    .frame-caption {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
      font-size: 12px;
    }

    .caption-left {
      display: flex;
      align-items: baseline;
      gap: 8px;
    }

    .caption-title {
      font-weight: 600;
      color: var(--ink);
    }

    .jump-link {
      border: 0;
      padding: 0;
      background: transparent;
      color: var(--accent);
      font: inherit;
      cursor: pointer;
      text-decoration: underline;
      text-underline-offset: 2px;
    }

    .roi-svg {
      display: block;
      width: 100%;
      height: auto;
      background: #0d1218;
      border-radius: 3px;
    }

    .svg-motion-box {
      fill: rgba(52, 152, 255, 0.08);
      stroke: #3498ff;
      stroke-width: 1.6;
      stroke-dasharray: 6 4;
      vector-effect: non-scaling-stroke;
    }

    .svg-edge-line {
      stroke: #22c55e;
      stroke-width: 1.5;
      vector-effect: non-scaling-stroke;
    }

    .svg-edge-hit {
      fill: rgba(239, 68, 68, 0.16);
      stroke: #ef4444;
      stroke-width: 2;
      vector-effect: non-scaling-stroke;
    }

    .svg-comp-box {
      fill: none;
      stroke: #38bdf8;
      stroke-width: 1.3;
      vector-effect: non-scaling-stroke;
    }

    .svg-cluster-box {
      fill: rgba(56, 189, 248, 0.08);
      stroke: #38bdf8;
      stroke-width: 2;
      stroke-dasharray: 6 4;
      vector-effect: non-scaling-stroke;
    }

    .svg-ocr-box {
      fill: rgba(29, 95, 214, 0.12);
      stroke: #60a5fa;
      stroke-width: 1.6;
      vector-effect: non-scaling-stroke;
    }

    .svg-ocr-box.is-evidence {
      fill: rgba(19, 121, 91, 0.18);
      stroke: #22c55e;
      stroke-width: 2.2;
    }

    .svg-ocr-box.is-filtered {
      fill: rgba(148, 163, 184, 0.1);
      stroke: #94a3b8;
      stroke-dasharray: 3 3;
    }

    .svg-ocr-box.is-highlight {
      stroke: #f59e0b;
      stroke-width: 3;
      fill: rgba(245, 158, 11, 0.2);
    }

    /* 底部极简数据行：仅展示已到达阶段的判据数值。 */
    .metrics-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 9px 12px;
      display: flex;
      flex-direction: column;
      gap: 7px;
    }

    .metric-line {
      display: flex;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 6px 18px;
      font-size: 12.5px;
    }

    .metric-line + .metric-line {
      padding-top: 7px;
      border-top: 1px solid #eef2f6;
    }

    .metric-group {
      display: inline-flex;
      align-items: baseline;
      gap: 6px;
    }

    .metric-label {
      color: var(--ink-muted);
      font-size: 12px;
    }

    .metric-value {
      color: var(--ink);
      font-weight: 600;
    }

    .metric-limit {
      color: var(--ink-faint);
      font-weight: 400;
    }

    .ocr-line-list {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }

    .ocr-item {
      display: inline-flex;
      align-items: baseline;
      gap: 6px;
      padding: 3px 8px;
      border: 1px solid var(--border);
      border-radius: 4px;
      background: var(--surface-alt);
      font-size: 12px;
      cursor: default;
    }

    .ocr-item.is-evidence {
      border-color: #9ddbc7;
      background: var(--ok-soft);
    }

    .ocr-item.is-filtered {
      opacity: 0.65;
    }

    .ocr-item.is-filtered .ocr-text {
      text-decoration: line-through;
    }

    .ocr-text {
      font-family: var(--mono);
      font-weight: 600;
    }

    .ocr-conf {
      font-family: var(--mono);
      color: var(--ink-muted);
      font-size: 11.5px;
    }

    .ocr-status {
      font-size: 11px;
      color: var(--ink-muted);
    }

    .ocr-item.is-evidence .ocr-status {
      color: var(--ok);
      font-weight: 600;
    }

    /* OCR 终选面板。 */
    .final-section {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }

    .review-banner {
      padding: 8px 10px;
      border-radius: 5px;
      border: 1px solid #f0d09d;
      background: var(--warn-soft);
      color: var(--warn);
      font-size: 12.5px;
      font-weight: 500;
    }

    .error-banner {
      padding: 8px 10px;
      border-radius: 5px;
      border: 1px solid #f0b8be;
      background: var(--drop-soft);
      color: var(--drop);
      font-size: 12.5px;
      font-weight: 500;
    }

    .vote-table {
      width: 100%;
      border-collapse: collapse;
      font-size: 12.5px;
    }

    .vote-table th {
      text-align: left;
      padding: 6px 8px;
      border-bottom: 1px solid var(--border);
      color: var(--ink-muted);
      font-weight: 600;
      font-size: 11.5px;
    }

    .vote-table td {
      padding: 6px 8px;
      border-bottom: 1px solid #edf1f6;
      vertical-align: top;
    }

    .vote-winner {
      color: var(--ok);
      font-weight: 600;
    }

    .frame-links {
      display: inline-flex;
      flex-wrap: wrap;
      gap: 6px;
    }

    .empty-state {
      flex: 1;
      display: flex;
      align-items: center;
      justify-content: center;
      color: var(--ink-muted);
      font-size: 14px;
      padding: 24px;
      text-align: center;
    }

    [hidden] { display: none !important; }

    @media (max-width: 1024px) {
      html, body { overflow: auto; height: auto; }
      .shell { height: auto; min-height: 100dvh; }
      .workspace { grid-template-columns: 1fr; }
      .rail { max-height: 360px; border-right: 0; border-bottom: 1px solid var(--border); }
    }
  </style>
</head>
<body data-mode="__MODE__">
  <div class="shell">
    <header class="topbar">
      <div class="context-row">
        <div class="switcher">
          <button id="prev-cycle" class="btn" type="button" hidden>◀</button>
          <select id="cycle-select" class="select tnum" aria-label="选择周期" hidden></select>
          <button id="next-cycle" class="btn" type="button" hidden>▶</button>
          <button id="reload-page" class="btn" type="button" hidden>刷新</button>
          <span id="single-title" class="single-title tnum" hidden></span>
        </div>
        <div id="cycle-facts" class="facts tnum"></div>
      </div>
      <div id="funnel-row" class="funnel-row" aria-label="周期漏斗"></div>
    </header>

    <div id="empty-state" class="empty-state" hidden>
      暂无周期调试记录。请在系统配置中开启「周期调试报告」并运行周期后按 F5 刷新。
    </div>

    <main id="workspace" class="workspace" hidden>
      <aside class="rail" aria-label="逐帧列表">
        <table class="frame-table">
          <thead>
            <tr>
              <th class="col-idx">#</th>
              <th class="col-thumb">缩略图</th>
              <th class="col-ms">+ms</th>
              <th class="col-gate" title="无字初筛">无</th>
              <th class="col-gate" title="边缘初筛">边</th>
              <th class="col-disp">累计 / 响应</th>
              <th class="col-dest">去向</th>
            </tr>
          </thead>
          <tbody id="frame-tbody"></tbody>
        </table>
      </aside>

      <section class="stage" aria-label="单帧检验台">
        <div class="stage-bar">
          <div class="tabs">
            <button id="tab-frame" class="tab-btn active" type="button">逐帧对照</button>
            <button id="tab-ocr" class="tab-btn" type="button">OCR终选<span id="ocr-review-dot" class="review-dot" hidden></span></button>
          </div>
          <div id="layer-controls" class="layers">
            <button id="layer-raw" class="layer-btn" type="button">原图</button>
            <button id="layer-screen" class="layer-btn active" type="button">初筛框</button>
            <button id="layer-ocr" class="layer-btn" type="button">OCR框</button>
          </div>
        </div>

        <div id="frame-panel" class="stage-body">
          <div class="canvas-card">
            <figure id="prev-figure" class="frame-figure" hidden>
              <figcaption class="frame-caption">
                <span class="caption-left">
                  <span class="caption-title">上一帧</span>
                  <button id="prev-jump" class="jump-link tnum" type="button"></button>
                </span>
                <span id="prev-meta" class="tnum" style="color: var(--ink-muted)"></span>
              </figcaption>
              <svg id="prev-svg" class="roi-svg" viewBox="0 0 1280 192" role="img" aria-label="上一帧">
                <image id="prev-image" x="0" y="0" width="1280" height="192" />
                <g id="prev-overlay"></g>
              </svg>
            </figure>

            <figure class="frame-figure">
              <figcaption class="frame-caption">
                <span class="caption-left">
                  <span id="current-title" class="caption-title tnum"></span>
                </span>
                <span id="current-summary" class="tnum"></span>
              </figcaption>
              <svg id="current-svg" class="roi-svg" viewBox="0 0 1280 192" role="img" aria-label="当前帧">
                <image id="current-image" x="0" y="0" width="1280" height="192" />
                <g id="current-overlay"></g>
              </svg>
            </figure>
          </div>

          <div id="metrics-card" class="metrics-card"></div>
        </div>

        <div id="ocr-panel" class="stage-body" hidden></div>
      </section>
    </main>
  </div>

  __DATA_SCRIPTS__
  <script>
    (() => {
      const MODE = document.body.dataset.mode;
      const SVG_NS = 'http://www.w3.org/2000/svg';

      const STOP_REASON_LABELS = {
        qualified_frame_count: '满额停拍',
        capture_timeout: '采集超时',
        external_close: '外部关闭',
        frame_processing_failed: '初筛异常停拍',
      };

      const DECISION_LABELS = {
        keep_first: '首帧入选',
        keep_shifted: '累计达标',
        discard_insufficient_shift: '累计不足',
        discard_low_response: '响应不足',
        discard_step_out_of_range: '单步越界',
        discard_ineligible: '前置淘汰',
        keep_disabled: '位移过滤关闭',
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
        showScreeningOverlay: true,
        showOcrOverlay: false,
        highlightedOcrIndex: null,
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

      function formatMs(ms) {
        if (ms == null || !Number.isFinite(ms)) return '—';
        if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
        return `${Math.round(ms)}ms`;
      }

      function formatSignedPx(value) {
        if (value == null || !Number.isFinite(value)) return '—';
        return `${value >= 0 ? '+' : ''}${value.toFixed(1)}px`;
      }

      function formatCompactSigned(value) {
        if (value == null || !Number.isFinite(value)) return '—';
        const rounded = Math.round(value);
        return `${rounded >= 0 ? '+' : ''}${rounded}`;
      }

      function formatScore(value) {
        if (value == null || !Number.isFinite(value)) return '—';
        return value.toFixed(3);
      }

      function framePassedStage(frame, stage) {
        switch (stage) {
          case 'all': return true;
          case 'passed_no_text': return frame.no_text && !frame.no_text.excluded;
          case 'dropped_no_text': return frame.stage_outcome === 'discard_no_text';
          case 'passed_edge': return frame.edge && !frame.edge.excluded;
          case 'dropped_edge': return frame.stage_outcome === 'discard_edge';
          case 'passed_displacement': return ['truncated', 'ocr', 'evidence'].includes(frame.stage_outcome);
          case 'dropped_displacement': return frame.stage_outcome === 'discard_displacement';
          case 'truncated': return frame.stage_outcome === 'truncated';
          case 'ocr': return frame.stage_outcome === 'ocr' || frame.stage_outcome === 'evidence';
          case 'evidence': return frame.stage_outcome === 'evidence';
          default: return true;
        }
      }

      function updateHeaderFacts(report) {
        const container = el('cycle-facts');
        clearNode(container);
        const parts = [];

        const stopText = STOP_REASON_LABELS[report.stop_reason] || report.stop_reason || '未知停拍';
        parts.push({ text: stopText, cls: report.stop_reason === 'capture_timeout' ? 'fact-warn' : 'fact-strong' });

        const timings = report.timings || {};
        const timingItems = [];
        if (timings.capture_ms != null) timingItems.push(`采 ${formatMs(timings.capture_ms)}`);
        if (timings.screening_ms != null) timingItems.push(`筛 ${formatMs(timings.screening_ms)}`);
        if (timings.ocr_ms != null) timingItems.push(`OCR ${formatMs(timings.ocr_ms)}`);
        if (timingItems.length) parts.push({ text: timingItems.join(' / '), cls: '' });

        const updates = (report.capture && report.capture.capture_settings_updates) || [];
        if (updates.length) {
          const scheduleText = updates
            .map((step) => `${Math.round(step.elapsed_ms)}ms:${Number(step.accepted_fps).toFixed(0)}FPS`)
            .join(' → ');
          parts.push({ text: `切档 ${scheduleText}`, cls: '' });
        }

        if (report.capture && report.capture.frame_number_gap_count > 0) {
          parts.push({
            text: `跳号 ${report.capture.frame_number_gap_count}(+${report.capture.possible_missing_frame_count})`,
            cls: 'fact-warn',
          });
        }

        const ocrFinal = report.ocr_final || {};
        if (ocrFinal.error) {
          parts.push({ text: 'OCR失败', cls: 'fact-drop' });
        } else if (ocrFinal.review_reason) {
          parts.push({ text: '待复核', cls: 'fact-warn' });
        }

        parts.forEach((item, index) => {
          if (index > 0) {
            const sep = document.createElement('span');
            sep.className = 'fact-sep';
            sep.textContent = '·';
            container.append(sep);
          }
          const span = document.createElement('span');
          if (item.cls) span.className = item.cls;
          span.textContent = item.text;
          container.append(span);
        });
      }

      function renderFunnel(report) {
        const row = el('funnel-row');
        clearNode(row);
        const f = report.funnel;

        const addStage = (key, label, count, extraClass = '') => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = `stage-btn ${extraClass} ${state.activeFilter === key ? 'active' : ''}`.trim();
          btn.textContent = label + ' ';
          const strong = document.createElement('strong');
          strong.textContent = String(count);
          btn.append(strong);
          btn.addEventListener('click', () => setFilter(state.activeFilter === key ? 'all' : key));
          row.append(btn);
        };

        const addDrop = (key, count) => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = `drop-link ${count > 0 ? 'has-drops' : ''} ${state.activeFilter === key ? 'active' : ''}`.trim();
          btn.textContent = count > 0 ? `─(-${count})→` : '─→';
          if (count > 0) {
            btn.addEventListener('click', () => setFilter(state.activeFilter === key ? 'all' : key));
          } else {
            btn.disabled = true;
          }
          row.append(btn);
        };

        const addArrow = () => {
          const span = document.createElement('span');
          span.className = 'arrow-only';
          span.textContent = '→';
          row.append(span);
        };

        addStage('all', '全部', f.captured);
        addDrop('dropped_no_text', f.discarded_no_text);
        addStage('passed_no_text', '过无字', f.passed_no_text);
        addDrop('dropped_edge', f.discarded_edge);
        addStage('passed_edge', '过边缘', f.passed_edge);
        addDrop('dropped_displacement', f.discarded_displacement);
        addStage('passed_displacement', '过位移', f.passed_displacement);
        addDrop('truncated', f.truncated);
        addStage('ocr', '进OCR', f.entered_ocr);
        addArrow();
        addStage('evidence', '证据', f.evidence, 'is-evidence');
      }

      function renderDisplacementCell(frame, td) {
        const d = frame.displacement;
        if (!d) return;
        if (d.enabled === false) {
          td.className = 'cell-disp tnum';
          td.textContent = '关闭';
          return;
        }
        if (d.decision === 'discard_ineligible') {
          if (d.measurement_valid && d.shift_x != null) {
            const span = document.createElement('span');
            span.className = 'disp-faint';
            span.textContent = `${formatCompactSigned(d.shift_x)} → ${Math.round(d.accumulated_shift_px)}`;
            td.append(span);
          }
          return;
        }
        const span = document.createElement('span');
        const respPart = d.response == null ? '—' : d.response.toFixed(2);
        if (d.decision === 'keep_first') {
          span.className = 'disp-pass';
          span.textContent = '首帧';
        } else if (d.decision === 'keep_shifted') {
          span.className = 'disp-pass';
          span.textContent = `+${Math.round(d.accumulated_shift_px)} · ${respPart}`;
        } else if (d.decision === 'discard_low_response') {
          span.className = 'disp-fail';
          span.textContent = `低响应 ${respPart}`;
        } else if (d.decision === 'discard_step_out_of_range') {
          span.className = 'disp-fail';
          span.textContent = `越界 ${formatCompactSigned(d.shift_x)}`;
        } else {
          span.className = 'disp-fail';
          const accPart = formatCompactSigned(d.accumulated_shift_px);
          span.textContent = `${accPart} · ${respPart}`;
        }
        td.append(span);
        if (!d.excluded) {
          const anchor = document.createElement('span');
          anchor.className = 'anchor-mark';
          anchor.textContent = '◆';
          anchor.title = '入选并清零累计';
          td.append(anchor);
        }
      }

      function renderFrameTable() {
        const tbody = el('frame-tbody');
        clearNode(tbody);
        const frames = state.filteredFrames;

        frames.forEach((frame) => {
          const tr = document.createElement('tr');
          const dropped = ['discard_no_text', 'discard_edge', 'discard_displacement'].includes(frame.stage_outcome);
          tr.className = `frame-row ${dropped ? 'is-dropped' : ''} ${frame.frame_index === state.selectedFrameIndex ? 'selected' : ''}`.trim();
          tr.dataset.frameIndex = String(frame.frame_index);

          const tdIdx = document.createElement('td');
          tdIdx.className = 'cell-idx tnum';
          tdIdx.textContent = String(frame.frame_index).padStart(2, '0');

          const tdThumb = document.createElement('td');
          const img = document.createElement('img');
          img.className = 'thumb';
          img.loading = 'lazy';
          img.alt = `第 ${frame.frame_index} 帧`;
          img.src = state.assetPrefix + frame.image_path;
          tdThumb.append(img);

          const tdMs = document.createElement('td');
          tdMs.className = 'cell-ms tnum';
          tdMs.textContent = frame.relative_ms == null ? '—' : `+${Math.round(frame.relative_ms)}`;

          const tdNoText = document.createElement('td');
          tdNoText.className = 'cell-gate';
          if (frame.no_text) {
            const mark = document.createElement('span');
            mark.className = frame.no_text.excluded ? 'gate-fail' : 'gate-pass';
            mark.textContent = frame.no_text.excluded ? '×' : '●';
            tdNoText.append(mark);
          }

          const tdEdge = document.createElement('td');
          tdEdge.className = 'cell-gate';
          if (frame.edge) {
            const mark = document.createElement('span');
            mark.className = frame.edge.excluded ? 'gate-fail' : 'gate-pass';
            mark.textContent = frame.edge.excluded ? '×' : '●';
            tdEdge.append(mark);
          }

          const tdDisp = document.createElement('td');
          tdDisp.className = 'cell-disp tnum';
          renderDisplacementCell(frame, tdDisp);

          const tdDest = document.createElement('td');
          tdDest.className = 'cell-dest';
          if (frame.stage_outcome === 'evidence') {
            tdDest.classList.add('dest-evidence');
            tdDest.textContent = '证据';
          } else if (frame.stage_outcome === 'ocr') {
            tdDest.classList.add('dest-ocr');
            tdDest.textContent = 'OCR';
          } else if (frame.stage_outcome === 'truncated') {
            tdDest.classList.add('dest-truncated');
            tdDest.textContent = '超限';
          }

          tr.append(tdIdx, tdThumb, tdMs, tdNoText, tdEdge, tdDisp, tdDest);
          tr.addEventListener('click', () => selectFrame(frame.frame_index, { scrollIntoView: false }));
          tbody.append(tr);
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
        title.textContent = `相位计算条带 y=${y1}..${y2}`;
        rect.append(title);
        group.append(rect);
      }

      function renderOcrOverlay(group, frame) {
        if (!state.showOcrOverlay || !frame.ocr || !frame.ocr.lines) return;
        frame.ocr.lines.forEach((line, index) => {
          const [x1, y1, x2, y2] = line.bbox || [0, 0, 0, 0];
          if (x2 <= x1 || y2 <= y1) return;
          const classes = ['svg-ocr-box'];
          if (line.status === 'evidence') classes.push('is-evidence');
          else if (line.status !== 'adopted') classes.push('is-filtered');
          if (state.highlightedOcrIndex === index) classes.push('is-highlight');

          const rect = createSvg('rect', {
            x: x1,
            y: y1,
            width: x2 - x1,
            height: y2 - y1,
            class: classes.join(' '),
          });
          const title = createSvg('title');
          title.textContent = `${line.raw_text} (${line.confidence.toFixed(3)})`;
          rect.append(title);
          group.append(rect);
        });
      }

      function renderFrameInspector() {
        const frame = state.framesByIndex.get(state.selectedFrameIndex);
        if (!frame) return;

        const [width, height] = frame.roi_size || [1280, 192];
        const disp = frame.displacement;
        const hasPrev = Boolean(
          disp && disp.enabled !== false && disp.previous_frame_index != null
          && state.framesByIndex.has(disp.previous_frame_index)
        );

        // 更新图层按钮状态。
        const hasOcr = Boolean(frame.ocr && frame.ocr.lines && frame.ocr.lines.length > 0);
        const btnRaw = el('layer-raw');
        const btnScreen = el('layer-screen');
        const btnOcr = el('layer-ocr');
        btnRaw.classList.toggle('active', !state.showScreeningOverlay && !state.showOcrOverlay);
        btnScreen.classList.toggle('active', state.showScreeningOverlay);
        btnOcr.disabled = !hasOcr;
        btnOcr.classList.toggle('active', hasOcr && state.showOcrOverlay);

        // 相邻上一帧对照图：仅在启用相位位移且存在上一帧时显示。
        const prevFigure = el('prev-figure');
        const prevOverlay = el('prev-overlay');
        clearNode(prevOverlay);
        if (hasPrev) {
          const prevFrame = state.framesByIndex.get(disp.previous_frame_index);
          const [prevWidth, prevHeight] = prevFrame.roi_size || [width, height];
          prevFigure.hidden = false;
          el('prev-jump').textContent = `#${String(prevFrame.frame_index).padStart(2, '0')}`;
          el('prev-jump').onclick = () => selectFrame(prevFrame.frame_index, { ensureVisible: true });
          el('prev-meta').textContent = disp.motion_box
            ? `条带 y=${disp.motion_box[1]}–${disp.motion_box[3]}`
            : '';
          const prevSvg = el('prev-svg');
          prevSvg.setAttribute('viewBox', `0 0 ${prevWidth} ${prevHeight}`);
          const prevImg = el('prev-image');
          prevImg.setAttribute('width', String(prevWidth));
          prevImg.setAttribute('height', String(prevHeight));
          prevImg.setAttribute('href', state.assetPrefix + prevFrame.image_path);
          if (state.showScreeningOverlay && disp.motion_box) {
            addMotionBand(prevOverlay, disp.motion_box);
          }
        } else {
          prevFigure.hidden = true;
        }

        // 当前帧主图与叠层。
        el('current-title').textContent = `当前 #${String(frame.frame_index).padStart(2, '0')}`;
        const summaryEl = el('current-summary');
        summaryEl.className = 'tnum';
        if (frame.stage_outcome === 'discard_no_text') {
          summaryEl.classList.add('fact-drop');
          summaryEl.textContent = `无字淘汰 · 聚集 ${frame.no_text.max_cluster_count}/${frame.no_text.min_cluster_count}`;
        } else if (frame.stage_outcome === 'discard_edge') {
          summaryEl.classList.add('fact-drop');
          summaryEl.textContent = `边缘淘汰 · 左${frame.edge.left_hits} 右${frame.edge.right_hits}`;
        } else if (disp && disp.enabled !== false) {
          const decisionLabel = DECISION_LABELS[disp.decision] || disp.decision;
          summaryEl.classList.add(disp.excluded ? 'fact-drop' : 'fact-strong');
          const parts = [];
          if (disp.shift_x != null) parts.push(`单步 ${formatSignedPx(disp.shift_x)}`);
          if (disp.decision !== 'keep_first' && disp.accumulated_shift_px != null) {
            parts.push(`累计 ${disp.accumulated_shift_px.toFixed(1)}px`);
          }
          if (disp.response != null) parts.push(`响应 ${formatScore(disp.response)}`);
          parts.push(decisionLabel);
          summaryEl.textContent = parts.join(' · ');
        } else {
          summaryEl.textContent = frame.stage_outcome === 'evidence' ? '最终证据' : '进入OCR';
        }

        const curSvg = el('current-svg');
        curSvg.setAttribute('viewBox', `0 0 ${width} ${height}`);
        const curImg = el('current-image');
        curImg.setAttribute('width', String(width));
        curImg.setAttribute('height', String(height));
        curImg.setAttribute('href', state.assetPrefix + frame.image_path);

        const curOverlay = el('current-overlay');
        clearNode(curOverlay);
        if (state.showScreeningOverlay) {
          if (disp && disp.enabled !== false && disp.motion_box) {
            addMotionBand(curOverlay, disp.motion_box);
          }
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
          }
        }
        renderOcrOverlay(curOverlay, frame);

        renderMetricsCard(frame);
      }

      function addMetricGroup(line, label, valueText, limitText = '') {
        const group = document.createElement('span');
        group.className = 'metric-group';
        const l = document.createElement('span');
        l.className = 'metric-label';
        l.textContent = label;
        const v = document.createElement('span');
        v.className = 'metric-value tnum';
        v.textContent = valueText;
        group.append(l, v);
        if (limitText) {
          const lim = document.createElement('span');
          lim.className = 'metric-limit tnum';
          lim.textContent = limitText;
          group.append(lim);
        }
        line.append(group);
      }

      function renderMetricsCard(frame) {
        const card = el('metrics-card');
        clearNode(card);
        const thresholds = state.report.thresholds || {};

        // 第一行：采集与基础初筛。
        const line1 = document.createElement('div');
        line1.className = 'metric-line';
        const captureParts = [];
        if (frame.relative_ms != null) captureParts.push(`+${Math.round(frame.relative_ms)}ms`);
        if (frame.frame_number != null) captureParts.push(`SDK#${frame.frame_number}`);
        if (frame.roi_size) captureParts.push(`${frame.roi_size[0]}×${frame.roi_size[1]}`);
        addMetricGroup(line1, '采集', captureParts.join(' · '));
        if (frame.no_text) {
          addMetricGroup(
            line1,
            '无字',
            `聚集 ${frame.no_text.max_cluster_count}`,
            `/ ≥${frame.no_text.min_cluster_count} · 连通域 ${frame.no_text.component_count}`,
          );
        }
        if (frame.edge) {
          addMetricGroup(
            line1,
            '边缘',
            `左${frame.edge.left_hits} 右${frame.edge.right_hits}`,
            `宽 ${frame.edge.edge_width}px`,
          );
        }
        card.append(line1);

        // 第二行：相邻帧相位位移判定明细。
        const disp = frame.displacement;
        if (disp && disp.enabled !== false) {
          const line2 = document.createElement('div');
          line2.className = 'metric-line';
          const shiftYText = disp.shift_y == null
            ? ''
            : `纵 ${disp.shift_y >= 0 ? '+' : ''}${disp.shift_y.toFixed(2)}`;
          addMetricGroup(line2, '单步', formatSignedPx(disp.shift_x), shiftYText);
          addMetricGroup(
            line2,
            '响应',
            formatScore(disp.response),
            thresholds.min_response != null ? `/ ≥${thresholds.min_response}` : '',
          );
          const accText = disp.accumulated_shift_px == null
            ? '—'
            : `${disp.accumulated_shift_px.toFixed(1)}px${!disp.excluded ? ' → 清零' : ''}`;
          addMetricGroup(
            line2,
            '累计',
            accText,
            thresholds.min_shift_px != null ? `/ ≥${thresholds.min_shift_px}px` : '',
          );
          const decisionBase = DECISION_LABELS[disp.decision] || disp.decision;
          const decisionText = disp.decision === 'discard_ineligible'
            ? `${decisionBase} · ${disp.measurement_valid ? '已计入' : '未计入'}`
            : decisionBase;
          addMetricGroup(line2, '判定', decisionText);
          card.append(line2);
        }

        // 第三行：本帧 OCR 识别明细。
        if (frame.ocr) {
          const line3 = document.createElement('div');
          line3.className = 'metric-line';
          const label = document.createElement('span');
          label.className = 'metric-label';
          label.textContent = '本帧OCR';
          line3.append(label);

          const lines = frame.ocr.lines || [];
          if (!lines.length) {
            const empty = document.createElement('span');
            empty.className = 'metric-limit';
            empty.textContent = '无检出文字';
            line3.append(empty);
          } else {
            const list = document.createElement('div');
            list.className = 'ocr-line-list';
            lines.forEach((item, index) => {
              const chip = document.createElement('span');
              const isEvidence = item.status === 'evidence';
              const isFiltered = !isEvidence && item.status !== 'adopted';
              chip.className = `ocr-item ${isEvidence ? 'is-evidence' : ''} ${isFiltered ? 'is-filtered' : ''}`.trim();

              const txt = document.createElement('span');
              txt.className = 'ocr-text';
              txt.textContent = item.normalized_text || item.raw_text;

              const conf = document.createElement('span');
              conf.className = 'ocr-conf';
              conf.textContent = item.confidence.toFixed(3);

              const st = document.createElement('span');
              st.className = 'ocr-status';
              st.textContent = OCR_STATUS_LABELS[item.status] || item.status;

              chip.append(txt, conf, st);
              chip.addEventListener('mouseenter', () => {
                if (!state.showOcrOverlay) return;
                state.highlightedOcrIndex = index;
                renderFrameInspector();
              });
              chip.addEventListener('mouseleave', () => {
                if (state.highlightedOcrIndex === null) return;
                state.highlightedOcrIndex = null;
                renderFrameInspector();
              });
              list.append(chip);
            });
            line3.append(list);
          }
          card.append(line3);
        }
      }

      function createFrameJumpLink(frameId) {
        const frame = state.framesById.get(frameId);
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'jump-link tnum';
        btn.textContent = frame ? `#${String(frame.frame_index).padStart(2, '0')}` : frameId;
        if (frame) {
          btn.addEventListener('click', () => {
            setActiveTab('frame');
            selectFrame(frame.frame_index, { ensureVisible: true });
          });
        }
        return btn;
      }

      function renderOcrFinalPanel(report) {
        const panel = el('ocr-panel');
        clearNode(panel);
        const ocr = report.ocr_final || {};
        el('ocr-review-dot').hidden = !ocr.review_reason && !ocr.error;

        const section = document.createElement('div');
        section.className = 'final-section';

        if (ocr.error) {
          const err = document.createElement('div');
          err.className = 'error-banner';
          err.textContent = `OCR 异常：${ocr.error}`;
          section.append(err);
        } else if (ocr.review_reason) {
          const rev = document.createElement('div');
          rev.className = 'review-banner';
          rev.textContent = `复核：${ocr.review_reason}`;
          section.append(rev);
        }

        // 最终输出行。
        const summaryLine = document.createElement('div');
        summaryLine.className = 'metric-line';
        const finalLines = ocr.recognized_lines || [];
        const finalConfs = ocr.recognized_confidences || [];
        const finalFrameIds = ocr.line_frame_ids || [];
        if (!finalLines.length) {
          addMetricGroup(summaryLine, '最终输出', ocr.executed ? '无' : '未执行 OCR');
        } else {
          const lbl = document.createElement('span');
          lbl.className = 'metric-label';
          lbl.textContent = '最终输出';
          summaryLine.append(lbl);
          const list = document.createElement('div');
          list.className = 'ocr-line-list';
          finalLines.forEach((text, idx) => {
            const chip = document.createElement('span');
            chip.className = 'ocr-item is-evidence';
            const t = document.createElement('span');
            t.className = 'ocr-text';
            t.textContent = text;
            const c = document.createElement('span');
            c.className = 'ocr-conf';
            c.textContent = finalConfs[idx] != null ? Number(finalConfs[idx]).toFixed(3) : '—';
            chip.append(t, c);
            const srcIds = finalFrameIds[idx] || [];
            srcIds.forEach((fid) => chip.append(createFrameJumpLink(fid)));
            list.append(chip);
          });
          summaryLine.append(list);
        }
        section.append(summaryLine);

        // 各类候选投票表。
        const votesByCategory = ocr.votes_by_category || {};
        const categories = ['>8 位', '8 位', '3 位', '2 位'];
        const hasAnyVotes = categories.some((cat) => (votesByCategory[cat] || []).length > 0);
        if (hasAnyVotes) {
          const table = document.createElement('table');
          table.className = 'vote-table';
          const thead = document.createElement('thead');
          const headRow = document.createElement('tr');
          ['类别', '候选文字', '票数', '最高分', '来源帧'].forEach((heading) => {
            const th = document.createElement('th');
            th.textContent = heading;
            headRow.append(th);
          });
          thead.append(headRow);
          table.append(thead);

          const tbody = document.createElement('tbody');
          categories.forEach((cat) => {
            const items = votesByCategory[cat] || [];
            if (!items.length) {
              const tr = document.createElement('tr');
              const tdCat = document.createElement('td');
              tdCat.className = 'tnum';
              tdCat.textContent = cat;
              const tdEmpty = document.createElement('td');
              tdEmpty.colSpan = 4;
              tdEmpty.style.color = 'var(--ink-faint)';
              tdEmpty.textContent = '无合格候选';
              tr.append(tdCat, tdEmpty);
              tbody.append(tr);
              return;
            }
            items.forEach((item, idx) => {
              const tr = document.createElement('tr');
              const tdCat = document.createElement('td');
              tdCat.className = 'tnum';
              tdCat.textContent = idx === 0 ? cat : '';

              const tdText = document.createElement('td');
              tdText.className = `tnum ${item.winner ? 'vote-winner' : ''}`.trim();
              tdText.textContent = item.winner ? `${item.text} ✓` : item.text;

              const tdVotes = document.createElement('td');
              tdVotes.className = 'tnum';
              tdVotes.textContent = String(item.votes);

              const tdConf = document.createElement('td');
              tdConf.className = 'tnum';
              tdConf.textContent = Number(item.max_confidence).toFixed(3);

              const tdFrames = document.createElement('td');
              const links = document.createElement('span');
              links.className = 'frame-links';
              (item.frame_ids || []).forEach((fid) => links.append(createFrameJumpLink(fid)));
              tdFrames.append(links);

              tr.append(tdCat, tdText, tdVotes, tdConf, tdFrames);
              tbody.append(tr);
            });
          });
          table.append(tbody);
          section.append(table);
        }

        panel.append(section);
      }

      function setActiveTab(tab) {
        state.activeTab = tab;
        el('tab-frame').classList.toggle('active', tab === 'frame');
        el('tab-ocr').classList.toggle('active', tab === 'ocr');
        el('frame-panel').hidden = tab !== 'frame';
        el('ocr-panel').hidden = tab !== 'ocr';
        el('layer-controls').hidden = tab !== 'frame';
      }

      function selectFrame(frameIndex, options = {}) {
        if (!state.framesByIndex.has(frameIndex)) return;
        if (options.ensureVisible && !state.filteredFrames.some((f) => f.frame_index === frameIndex)) {
          state.activeFilter = 'all';
          state.filteredFrames = state.report.frames.slice();
          renderFunnel(state.report);
        }
        state.selectedFrameIndex = frameIndex;
        state.highlightedOcrIndex = null;
        renderFrameTable();
        renderFrameInspector();
        if (options.scrollIntoView !== false) {
          const row = el('frame-tbody').querySelector(`tr[data-frame-index="${frameIndex}"]`);
          if (row && typeof row.scrollIntoView === 'function') row.scrollIntoView({ block: 'nearest' });
        }
      }

      function setFilter(filterKey) {
        state.activeFilter = filterKey;
        state.filteredFrames = state.report.frames.filter((frame) => framePassedStage(frame, filterKey));
        renderFunnel(state.report);
        if (!state.filteredFrames.length) {
          renderFrameTable();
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
        (report.frames || []).forEach((frame) => {
          state.framesByIndex.set(frame.frame_index, frame);
          state.framesById.set(frame.frame_id, frame);
        });
        state.filteredFrames = (report.frames || []).slice();

        el('empty-state').hidden = true;
        el('workspace').hidden = false;

        if (MODE === 'single') {
          const title = el('single-title');
          title.hidden = false;
          title.textContent = `${report.machine_name || ('机' + report.machine_id)} · ${report.local_time_text || report.start_time} · ${report.cycle_id.slice(0, 8)}`;
        }

        updateHeaderFacts(report);
        renderFunnel(report);
        renderOcrFinalPanel(report);
        setActiveTab('frame');
        if (state.filteredFrames.length) {
          selectFrame(state.filteredFrames[0].frame_index);
        } else {
          renderFrameTable();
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
          el('empty-state').textContent = `无法读取周期数据：${entry.folder}/data.js`;
        };
        state.dynamicScript = script;
        document.body.append(script);
      }

      function bindEvents() {
        el('tab-frame').addEventListener('click', () => setActiveTab('frame'));
        el('tab-ocr').addEventListener('click', () => setActiveTab('ocr'));

        el('layer-raw').addEventListener('click', () => {
          state.showScreeningOverlay = false;
          state.showOcrOverlay = false;
          renderFrameInspector();
        });
        el('layer-screen').addEventListener('click', () => {
          state.showScreeningOverlay = !state.showScreeningOverlay;
          renderFrameInspector();
        });
        el('layer-ocr').addEventListener('click', () => {
          state.showOcrOverlay = !state.showOcrOverlay;
          renderFrameInspector();
        });

        document.addEventListener('keydown', (event) => {
          if (state.activeTab !== 'frame' || !state.filteredFrames.length) return;
          if (event.target && ['INPUT', 'SELECT', 'TEXTAREA'].includes(event.target.tagName)) return;
          const pos = state.filteredFrames.findIndex((f) => f.frame_index === state.selectedFrameIndex);
          if (event.key === 'ArrowDown' && pos >= 0 && pos < state.filteredFrames.length - 1) {
            event.preventDefault();
            selectFrame(state.filteredFrames[pos + 1].frame_index);
          } else if (event.key === 'ArrowUp' && pos > 0) {
            event.preventDefault();
            selectFrame(state.filteredFrames[pos - 1].frame_index);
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

        const select = el('cycle-select');
        const prevBtn = el('prev-cycle');
        const nextBtn = el('next-cycle');
        const reloadBtn = el('reload-page');
        select.hidden = false;
        prevBtn.hidden = false;
        nextBtn.hidden = false;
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
          const stopLabel = STOP_REASON_LABELS[entry.stop_reason] || entry.stop_reason || '';
          const machineLabel = entry.machine_name || `机${entry.machine_id}`;
          option.textContent = `${machineLabel} · ${entry.local_time_text} · ${stopLabel} · ${entry.captured}→${entry.entered_ocr}→${entry.evidence}`;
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
