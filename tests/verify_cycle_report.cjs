const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM, VirtualConsole } = require('../desktop/node_modules/jsdom');

const html = fs.readFileSync(0, 'utf8');
const ocrFrame = { stage_outcome: 'ocr', ocr: { lines: [] } };
const captureWithReadback = {
  retained_frame_count: 1,
  cold_start_skipped_frame_count: 3,
  actual_frame_rate_fps: 40,
  accepted_capture_fps: 50,
};

function renderReport(data, check) {
  const report = {
    cycle_id: 'cycle-1',
    local_time_text: '2026-11-27 12:00:00',
    ...data,
    frames: (data.frames || []).map((frame, index) => ({
      frame_index: index + 1,
      frame_id: `frame-${index + 1}`,
      image_path: `frames/${String(index + 1).padStart(3, '0')}.jpg`,
      relative_ms: 10,
      ...frame,
    })),
  };
  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', (error) => errors.push(error));
  const assignment = `<script>window.__CYCLE_DEBUG_DATA__ = ${JSON.stringify(report)};</script>`;
  const { window } = new JSDOM(html.replace('<script src="data.js"></script>', assignment), {
    runScripts: 'dangerously',
    virtualConsole,
  });
  try {
    const find = (selector) => window.document.querySelector(selector);
    const all = (selector) => [...window.document.querySelectorAll(selector)];
    const click = (selector) => {
      const element = find(selector);
      assert.ok(element, selector);
      assert.equal(Boolean(element.disabled), false, selector);
      element.click();
    };
    const tab = (name) => click(`#tab-${name}`);
    const press = (key) => window.document.body.dispatchEvent(new window.KeyboardEvent('keydown', { key, bubbles: true }));
    const assertFrame = (frame, layer, filter = 'all') => {
      assert.equal(find('#tab-frame').getAttribute('aria-selected'), 'true');
      assert.equal(find('#frame-panel').hidden, false);
      assert.equal(find('#overview-panel').hidden, true);
      assert.equal(find('.frame-card.selected')?.dataset.frameIndex, String(frame));
      assert.equal(find('#current-image').getAttribute('href'), report.frames[frame - 1].image_path);
      assert.ok(find(`#layer-${layer}.active`), layer);
      assert.ok(find(`#filter-bar [data-filter="${filter}"].active`), filter);
    };
    assert.equal(find('#tab-overview').getAttribute('aria-selected'), 'true');
    assert.equal(find('#overview-panel').hidden, false);
    assert.equal(find('#workspace').hidden, true);
    check({ find, all, click, tab, press, assertFrame });
    assert.deepEqual(errors, []);
  } finally {
    window.close();
  }
}

const failed = { executed: true, error: 'OCR 断管' };
const failureText = 'OCR失败，未取得结果';

// 旧报告保留当轮淘汰决定，新报告使用归一化之后实际拒绝的字符。
const recExamples = [
  ['2449/8/ VEGA X 6EPJ1152', '', 'invalid_length', undefined, '格式 · 含 /'],
  ['2449787 VEGA × 6EPJ1152', '', 'invalid_length', undefined, '格式 · 含 ×'],
  ['2449787 VEGA X 6EPJ1152', '2449787VEGAX6EPJ1152', 'adopted', undefined, '采纳'],
  ['2449/8/ VEGA × 6EPJ1152', '', 'invalid_format', '/', '格式 · 含 /'],
  ['1/×/4', '', 'invalid_format', '/×', '格式 · 含 /、×'],
  ['1234', '1234', 'invalid_length', undefined, '长度'],
  ['  ', '', 'invalid_length', undefined, '长度'],
  ['12A', '12A', 'invalid_format', undefined, '格式'],
];
const recLines = recExamples.map(([raw_text, normalized_text, status, invalid_chars]) => ({
  raw_text, normalized_text, status, invalid_chars, confidence: 0.96, bbox: [10, 10, 40, 35],
}));
renderReport({ frames: [{ ...ocrFrame, ocr: { lines: recLines } }] }, ({ all }) => {
  assert.deepEqual(all('.ocr-item .ocr-status').map((label) => label.textContent), recExamples.map((row) => row[4]));
});

renderReport({ frames: [ocrFrame], capture: captureWithReadback, ocr_final: failed }, ({ find, click, tab, assertFrame }) => {
  assert.doesNotMatch(find('#cycle-facts').textContent, /共拍|总耗时|拍照|帧率/);
  assert.match(find('#cycle-facts').textContent, /OCR 失败/);
  assert.match(find('#overview-cold-ledger').textContent, /设定 50 FPS.*实测 40\.0 FPS/);
  assert.equal(find('#overview-cold-frames'), null);
  assert.equal(find('.overview-hardware'), null);
  assert.equal(find('[data-metric="total"] strong').textContent, '—');

  assert.equal(find('[data-metric="first-frame"] button').textContent, '10ms');
  click('[data-metric="first-frame"] button');
  assertFrame(1, 'screen');
  const trace = find('#readout-card .trace-step:last-child .trace-step-detail');
  assert.equal(trace.textContent, failureText);
  assert.equal(trace.parentElement.classList.contains('is-fail'), true);
  assert.equal(find('#readout-card .ocr-strip-summary').textContent, failureText);
  assert.equal(find('#filter-bar [data-filter="cold_start"]'), null);
  assert.equal(find('.frame-phase-divider'), null);

  tab('ocr');
  const direction = find('#ocr-panel [data-ocr-meta="direction"] .final-meta-value');
  assert.equal(direction.textContent, '未完成');
  assert.equal(direction.classList.contains('is-ok'), false);
});

renderReport({
  frames: [ocrFrame],
  capture: { actual_frame_rate_fps: 0, target_capture_fps: 80 },
  ocr_final: failed,
}, ({ find }) => {
  assert.match(find('#overview-cold-ledger').textContent, /目标 80 FPS.*实测 0\.0 FPS/);
  assert.match(find('.overview-hardware').textContent, /帧率偏低/);
});

const orientation = { direction: 0 };
renderReport({
  qualified_frame_limit: 2,
  frames: [
    { ...ocrFrame, displacement: { decision: 'keep_first', is_primary: true } },
    { stage_outcome: 'truncated', displacement: { decision: 'keep_low_response', is_primary: false } },
    { ...ocrFrame, displacement: { decision: 'keep_vertical_mismatch', is_primary: false } },
  ],
}, ({ find }) => {
  assert.match(find('[data-metric="qualified-quota"]').textContent, /未凑齐 · 仅 1 \/ 2 张/);
  assert.match(find('#overview-funnel .overview-health').textContent, /低响应 1 \+ 纵移 1 = 2.*= 3 帧/);
});

renderReport({
  frames: [{ ...ocrFrame, ocr: { lines: [], detection: {} } }],
  ocr_final: { ...failed, orientation },
}, ({ find }) => {
  assert.equal(find('#ocr-panel [data-ocr-meta="direction"] .final-meta-value').textContent, '0°');
  assert.equal(
    find('#readout-card .ocr-strip-summary').textContent,
    `一检原始框 0 · 初步文字组 0 · 第一次合并文字组 — · 合框 — · ${failureText}`,
  );
});

renderReport({ frames: [ocrFrame], ocr_final: { executed: true, orientation } }, ({ find }) => {
  assert.equal(find('#ocr-panel [data-ocr-meta="direction"] .final-meta-value').textContent, '0°');
  assert.equal(find('#readout-card .trace-step:last-child .trace-step-detail').textContent, '检出 0 行');
  assert.equal(find('#readout-card .ocr-strip-summary').textContent, 'REC 无检出');
});

for (const [frame, expected] of [
  [{ stage_outcome: 'unscreened' }, '未完成初筛'],
  [{ stage_outcome: 'passed_screening' }, '未进入位移'],
  [{ stage_outcome: 'passed_screening', displacement: { enabled: false } }, '已关闭'],
]) {
  renderReport({ frames: [frame] }, ({ find }) => {
    assert.equal(find('#readout-card .kpi-grid .kpi-value').textContent, expected);
  });
}

const polygon = [[10, 10], [40, 10], [40, 35], [10, 35]];
const fragments = [
  [[50, 10], [65, 10], [65, 35], [50, 35]],
  [[70, 10], [90, 10], [90, 35], [70, 35]],
];
const firstGroup = { bbox: [10, 10, 40, 35], width: 30, height: 25, box_count: 1 };
const detection = {
  first_polygons: [polygon],
  initial_groups: [firstGroup],
  filtered_initial_groups: [firstGroup],
  crop_groups: [{ x1: 10, x2: 60, width: 50, box_count: 2 }],
  crops: [{ x1: 0, x2: 80, width: 80 }],
  second_detection_completed: true,
  second_boxes: [
    { polygon, merged: false },
    { polygon: [[50, 10], [90, 10], [90, 35], [50, 35]], merged: true, source_count: 2 },
  ],
  second_merge_sources: fragments,
};

for (const [detection, expected] of [
  [{ second_boxes: [{ polygon, merged: false }] }, '合框 1 框 · 未合并'],
  [{ second_boxes: [{ polygon }] }, '合框 1 框'],
  [{ second_detection_completed: true, second_boxes: [] }, '合框 0 框'],
  [{ second_boxes: [], second_merge_sources: fragments }, '合框 0 框 · 有碎框合并'],
]) {
  renderReport({ frames: [{ ...ocrFrame, ocr: { lines: [], detection } }] }, ({ find, click, assertFrame }) => {
    const cell = '#overview-qualified-frames tbody td:nth-child(6)';
    const link = `${cell} button[data-layer="det2"]`;
    assert.equal(find(link).textContent, expected);
    assert.equal(find(`${cell} button[data-layer="det2-raw"]`), null);
    assert.equal(find(`${cell} button[data-layer="det2-split"]`), null);
    click(link);
    assertFrame(1, 'det2');
    assert.equal(find('#layer-det1').textContent, '一检');
    assert.equal(find('#layer-det2').textContent, expected);
    assert.equal(find('#layer-det2-raw:disabled').textContent, '二检');
    assert.equal(find('#layer-det2-split:disabled').textContent, '拆框');
    assert.ok(find('#readout-card .ocr-strip-summary').textContent.includes(expected));
  });
}

const winner = { normalized_text: '1234567A', confidence: 0.99, bbox: [10, 10, 40, 35], status: 'evidence' };
const runner = { normalized_text: '7654321A', confidence: 0.98, bbox: [10, 10, 40, 35], status: 'adopted' };
const displacement = { shift_x: 117, response: 0.8, baseline_frame_index: 2, decision: 'keep_shifted' };

const splitChange = {
  kind: 'split',
  source_polygon: [[10, 10], [40, 10], [40, 60], [10, 60]],
  output_polygons: [polygon, [[10, 42], [40, 42], [40, 60], [10, 60]]],
};
const trimChange = {
  kind: 'trimmed',
  source_polygon: [[100, 5], [130, 5], [130, 35], [100, 35]],
  output_polygons: [[[100, 12], [130, 12], [130, 35], [100, 35]]],
};
const ratioSkipped = { polygon: [[145, 10], [155, 10], [155, 40], [145, 40]], ratio: 3 };
const ordinaryDetection = { second_detection_completed: true, second_boxes: [{ polygon, merged: false }] };

renderReport({
  frames: [
    {
      ...ocrFrame,
      enhanced_image_path: 'frames_enhanced/001.jpg',
      ocr: {
        lines: [winner],
        detection: {
          ...detection,
          second_raw_polygons: [splitChange.source_polygon, trimChange.source_polygon, fragments[1], ratioSkipped.polygon],
          second_split_changes: [splitChange, trimChange],
          second_skipped_boxes: [ratioSkipped],
        },
      },
    },
    {
      ...ocrFrame,
      ocr: { lines: [], detection: { ...ordinaryDetection, second_raw_polygons: [polygon], second_split_changes: [] } },
    },
    {
      ...ocrFrame,
      ocr: {
        lines: [],
        detection: {
          ...ordinaryDetection, second_raw_polygons: [trimChange.source_polygon], second_split_changes: [trimChange],
        },
      },
    },
    {
      ...ocrFrame,
      ocr: {
        lines: [],
        detection: {
          second_detection_completed: true,
          second_raw_polygons: [],
          second_boxes: [],
          second_split_changes: [],
        },
      },
    },
    { ...ocrFrame, ocr: { lines: [], detection: ordinaryDetection } },
    ocrFrame,
  ],
}, ({ find, all, click, tab, press, assertFrame }) => {
  const stageCell = (frame) => `#overview-qualified-frames tr[data-frame-index="${frame}"] td:nth-child(6)`;
  const rawLink = (frame) => `${stageCell(frame)} button[data-layer="det2-raw"]`;
  const splitLink = (frame) => `${stageCell(frame)} button[data-layer="det2-split"]`;
  const mergeLink = (frame) => `${stageCell(frame)} button[data-layer="det2"]`;
  assert.deepEqual(all(`${stageCell(1)} button`).map((button) => button.dataset.layer), ['det2-raw', 'det2-split', 'det2']);
  assert.equal(find(rawLink(1)).textContent, '二检 4 框');
  assert.equal(find(splitLink(1)).textContent, '拆框 1 · 削边 1');
  assert.equal(find(mergeLink(1)).textContent, '合框 2 框 · 其中 1 个合并框');
  assert.equal(find(splitLink(3)).textContent, '削边 1');
  for (const frame of [2, 4, 5, 6]) assert.equal(find(splitLink(frame)), null);
  assert.equal(find(rawLink(2)).textContent, '二检 1 框');
  assert.equal(find(rawLink(4)).textContent, '二检 0 框');
  assert.equal(find(rawLink(5)), null);
  assert.equal(find(rawLink(6)), null);
  assert.equal(find(mergeLink(2)).textContent, '合框 1 框 · 未合并');
  assert.equal(find(mergeLink(4)).textContent, '合框 0 框 · 未合并');
  assert.ok(find(mergeLink(5)));
  assert.equal(find(mergeLink(6)), null);

  click(rawLink(1));
  assertFrame(1, 'det2-raw');
  assert.equal(find('#layer-det2-raw').textContent, '二检 4 框');
  assert.equal(all('#current-overlay .svg-det2-raw').length, 4);
  assert.equal(find('#current-overlay .svg-det2-raw').getAttribute('points'), '10,10 40,10 40,60 10,60');
  assert.equal(find('#current-overlay .svg-det2-split-source, #current-overlay .svg-det2-merged'), null);
  assert.equal(find('#current-overlay .svg-det2-skipped'), null);
  assert.equal(find('#darkroom-legend').textContent, '二检原始框 (4)');

  tab('overview');
  click(splitLink(1));
  assertFrame(1, 'det2-split');
  assert.equal(all('#current-overlay .svg-det2-split-source').length, 2);
  assert.equal(all('#current-overlay .svg-det2-split').length, 2);
  assert.equal(all('#current-overlay .svg-det2-trimmed').length, 1);
  assert.equal(find('#current-overlay .svg-det2-split-source').getAttribute('points'), '10,10 40,10 40,60 10,60');
  assert.equal(find('#current-overlay .svg-det2-raw'), null);
  assert.equal(find('#current-overlay .svg-det2-merged'), null);
  assert.equal(find('#current-overlay .svg-det2-skipped'), null);
  assert.match(find('#darkroom-legend').textContent, /拆前原框 \(2\).*拆后子框 \(2\).*削边框 \(1\)/);
  assert.doesNotMatch(find('#darkroom-legend').textContent, /比例跳过/);
  assert.match(find('#readout-card .ocr-strip-summary').textContent, /二检 4 框.*拆框 1 · 削边 1.*合框 2 框/);

  click('#source-enhanced');
  assert.equal(find('#current-image').getAttribute('href'), 'frames_enhanced/001.jpg');
  click('#tool-loupe');
  click('#tool-rotate');
  assert.ok(find('#current-viewport.loupe-ready'));
  assert.ok(find('#current-stage.is-rotated'));
  assert.ok(find('#current-overlay .svg-det2-split'));
  click('#source-raw');
  assertFrame(1, 'det2-split');

  tab('overview');
  click(mergeLink(1));
  assertFrame(1, 'det2');
  assert.equal(all('#current-overlay .svg-det2-source').length, 2);
  assert.equal(all('#current-overlay .svg-det2-merged').length, 1);
  assert.equal(all('#current-overlay .svg-det2-skipped').length, 1);
  assert.equal(find('#current-overlay .svg-det2-raw'), null);
  assert.equal(find('#current-overlay .svg-det2-split-source'), null);
  assert.match(find('#darkroom-legend').textContent, /合并前碎片 \(2\).*合并框 \(1\).*比例跳过 \(1\)/);
  assert.ok(find('#current-viewport.loupe-ready'));
  assert.ok(find('#current-stage.is-rotated'));

  for (const [key, layer] of [
    ['1', 'none'], ['2', 'screen'], ['3', 'det1'], ['4', 'det2-raw'],
    ['5', 'det2-split'], ['6', 'det2'], ['7', 'rec'],
  ]) {
    press(key);
    assertFrame(1, layer);
  }
  click('#layer-det2-split');
  click('#step-next-frame');
  assertFrame(2, 'det2');
  assert.equal(find('#layer-det2-split:disabled').textContent, '拆框 · 无变动');
  click('#step-next-frame');
  assertFrame(3, 'det2-split');
  assert.equal(all('#current-overlay .svg-det2-trimmed').length, 1);
  assert.equal(find('#current-overlay .svg-det2-split'), null);
  click('#step-next-frame');
  assertFrame(4, 'det2');
  assert.equal(find('#layer-det2-split:disabled').textContent, '拆框 · 无变动');
  click('#step-next-frame');
  assertFrame(5, 'screen');
  assert.equal(find('#layer-det2-split:disabled').textContent, '拆框');
  click('#step-next-frame');
  assertFrame(6, 'screen');
  assert.ok(find('#layer-det2:disabled'));
  assert.equal(find('#layer-det2-split:disabled').textContent, '拆框');

  tab('overview');
  click(rawLink(4));
  assertFrame(4, 'det2-raw');
  assert.equal(find('#layer-det2-raw').textContent, '二检 0 框');
  assert.equal(find('#current-overlay .svg-det2-raw'), null);
  assert.equal(find('#darkroom-legend').textContent, '二检原始框 (0)');
  click('#step-next-frame');
  assertFrame(5, 'screen');
  assert.equal(find('#layer-det2-raw:disabled').textContent, '二检');
  click('#step-prev-frame');
  assertFrame(4, 'det2-raw');
});

for (const [qualifiedCount, fallbackCount, warned] of [[1, 1, false], [3, 1, false], [6, 2, true], [7, 2, false]]) {
  const frames = Array.from({ length: qualifiedCount }, (_, index) => ({
    stage_outcome: 'passed_screening',
    displacement: { ...displacement, decision: index < fallbackCount ? 'keep_low_response' : 'keep_shifted' },
  }));
  renderReport({ frames }, ({ find }) => {
    const health = find('#overview-funnel .overview-health');
    assert.ok(health.textContent.includes(`兜底（低响应 ${fallbackCount} + 纵移 0 = ${fallbackCount}）`));
    assert.ok(health.textContent.includes(`= ${qualifiedCount} 帧`));
    assert.equal(Boolean(health.querySelector('.overview-warn')), warned);
  });
}

const fullReport = {
  status: 'completed',
  stop_reason: 'capture_timeout',
  qualified_frame_limit: 5,
  capture: {
    retained_frame_count: 8,
    cold_start_retained_frame_count: 3,
    cold_start_skipped_frame_count: 31,
    cold_start_duration_ms: 500,
    cold_start_interval_ms: 50,
    actual_frame_rate_fps: 61.5,
    accepted_capture_fps: 80,
    capture_timeout_ms: 5000,
    abnormal_image_count: 4,
    packet_loss_frame_count: 1,
    lost_packet_count: 7,
    invalid_payload_frame_count: 1,
    frame_number_gap_count: 1,
    possible_missing_frame_count: 2,
    max_frame_interval_ms: 81,
  },
  hardware: { camera_region: [0, 100, 1280, 192], camera_exposure_time_us: 80, camera_gain: 2 },
  thresholds: { motion_roi_top: 120, motion_roi_bottom: 152 },
  frequency: { latest_hz: 36.25 },
  timings: {
    capture_ms: 5000,
    start_to_capture_end_ms: 5040,
    total_elapsed_ms: 5000.04,
    start_to_first_frame_ms: 49.8,
    start_to_first_qualified_frame_ms: 130.3,
    start_to_last_qualified_frame_ms: 4190.4,
    ocr_stages: { first_det_ms: 120, orientation_ms: 2, second_det_ms: 230, rec_ms: 450 },
  },
  funnel: {
    captured: 8, qualified: 4, entered_ocr: 3, evidence: 1,
    discarded_no_text: 1, discarded_edge: 1, discarded_displacement: 1, truncated: 1,
  },
  ocr_final: {
    executed: true,
    min_confidence: 0.85,
    recognized_lines: ['1234567A'],
    recognized_confidences: [0.99],
    line_frame_ids: [['frame-2']],
    orientation: {
      direction: 0,
      voting_group_count: 1,
      votes: { 0: 2, 180: 1 },
      selected_frame_id: 'frame-2',
      selected_frame_index: 2,
      candidates: [{ frame_id: 'frame-2', group_count: 1, widths: [50], height_difference: 1.2, direction: 0, voted: true, is_selected: true }],
    },
    votes_by_category: {
      '8 位': [{ text: '1234567A', votes: 2, max_confidence: 0.99, winner: true, frame_ids: ['frame-2'] }],
    },
  },
  frames: [
    { stage_outcome: 'discard_no_text', relative_ms: 49.8 },
    {
      stage_outcome: 'evidence',
      relative_ms: 130.3,
      displacement: { decision: 'keep_first', baseline_updated: true, baseline_after_frame_index: 2 },
      ocr: { lines: [winner, runner], detection, orientation: { direction: 0, voted: true, is_selected: true } },
    },
    { stage_outcome: 'passed_screening', relative_ms: 500.0, displacement },
    { stage_outcome: 'discard_edge', relative_ms: 500.0 },
    { stage_outcome: 'discard_displacement', relative_ms: 780, displacement: { ...displacement, decision: 'discard_insufficient_shift' } },
    { stage_outcome: 'truncated', relative_ms: 2650 },
    {
      stage_outcome: 'ocr',
      relative_ms: 3030,
      displacement: { ...displacement, decision: 'keep_low_response' },
      ocr: { lines: [{ ...winner, status: 'adopted' }], detection, orientation: { direction: 180, voted: true } },
    },
    {
      stage_outcome: 'ocr',
      relative_ms: 4190.4,
      displacement: { ...displacement, decision: 'keep_vertical_mismatch' },
      ocr: {
        lines: [],
        detection: {
          ...detection, first_polygons: [], initial_groups: [], crop_groups: [], full_image_fallback: true,
          second_detection_completed: false, second_boxes: [], second_merge_sources: [],
        },
        orientation: { direction: null, reason: '无有效组' },
      },
    },
  ],
};

renderReport(fullReport, ({ find, all, click, tab, assertFrame }) => {
  assert.match(find('#cycle-facts').textContent, /采集超时.*正常/);
  assert.doesNotMatch(find('#cycle-facts').textContent, /共拍|总耗时|拍照/);
  assert.doesNotMatch(find('#cycle-facts').textContent + find('#overview-panel').textContent, /曝光|增益/);
  assert.equal(find('#overview-results .overview-result-status'), null);
  assert.match(find('#overview-results').textContent, /1234567A.*#02.*36\.25 Hz/);
  assert.equal(find('[data-metric="total"] strong.overview-warn').textContent, '5.00s');
  assert.equal(find('[data-metric="capture-end"] strong').textContent, '5.04s');
  assert.match(find('[data-metric="capture-end"]').textContent, /拍照 5\.00s（上限 5\.00s）/);
  assert.doesNotMatch(find('[data-metric="capture-end"]').textContent, /采集超时/);
  assert.equal(find('[data-metric="first-frame"] strong').textContent, '50ms');
  assert.equal(find('[data-metric="first-qualified"] strong').textContent, '130ms');
  assert.match(find('[data-metric="qualified-quota"]').textContent, /4\.19s.*未凑齐 · 仅 4 \/ 5 张/);
  assert.ok(find('[data-metric="qualified-quota"] .overview-warn'));
  assert.match(find('[data-metric="direction"]').textContent, /0°.*0° 2 票 · 180° 1 票.*#02/);
  assert.match(find('.overview-hardware').textContent, /帧率偏低.*丢包.*Mono8 坏帧.*其他坏帧 2.*帧号跳变.*最大帧间隔/);
  assert.match(find('#overview-cold-ledger').textContent, /冷启动时间500ms.*抽帧间隔50ms.*81\.0ms/);
  assert.doesNotMatch(find('#overview-cold-ledger').textContent, /设备预计|ROI|位移条带/);
  assert.match(find('[data-metric="captured"]').textContent, /39 帧.*跳过 31 \+ 保留 8/);
  assert.deepEqual(all('.overview-ledger tbody tr').map((row) => [...row.cells].map((cell) => cell.textContent)), [
    ['冷启动期', '保留约 20 FPS', '34', '31', '3', '2'],
    ['全速期', '设定 80 FPS', '5', '0', '5', '2'],
  ]);
  assert.deepEqual([...find('.overview-ledger tfoot tr').cells].map((cell) => cell.textContent), [
    '合计', '实测 61.5 FPS', '39', '31', '8', '4',
  ]);

  // 冷启动抽到帧明细已收口到「帧级排查 → 冷启动」，总览只保留阶段账本。
  assert.equal(find('#overview-cold-frames'), null);
  assert.match(find('#overview-funnel .overview-health .overview-warn').textContent, /兜底（低响应 1 \+ 纵移 1 = 2）/);
  assert.match(find('#overview-funnel .overview-health').textContent, /= 4 帧/);

  const qualified = '#overview-qualified-frames';
  const second = `${qualified} tr[data-frame-index="2"]`;
  assert.deepEqual(all(`${qualified} thead th`).map((cell) => cell.textContent), [
    '帧号 / 时间', '位移距离 (px)', '一检文字组', '第一次合并文字组', '方向判定', '二检 / 拆框 / 合框', '最终结果映射',
  ]);
  assert.deepEqual(all(`${qualified} tbody tr`).map((row) => row.dataset.frameIndex), ['2', '3', '7', '8']);
  assert.match(find(`${second} td:nth-child(3)`).textContent, /1 组 · 尺寸滤除 1/);
  assert.equal(find(`${second} td:nth-child(4)`).textContent, '1 组 · 10–60 (50px)');
  assert.equal(find(`${second} td:nth-child(5)`).textContent, '0° · 代表');
  assert.equal(find(`${second} td:nth-child(6)`).textContent, '合框 2 框 · 其中 1 个合并框');
  assert.equal(find(`${second} .overview-rec-hit`).textContent, '1234567A');
  assert.equal(find(`${second} .overview-rec-other`).textContent, '7654321A');
  assert.equal(find(`${qualified} tr[data-frame-index="8"] td:nth-child(4)`).textContent, '0 组 · 整图兜底');
  assert.equal(find(`${qualified} tr[data-frame-index="8"] td:nth-child(5)`).textContent, '弃权');

  const stages = all('#overview-funnel .overview-flow-item').map((item) => item.firstChild.textContent);
  assert.deepEqual(stages.slice(0, 3), ['送筛保留', '无字淘汰', '边缘淘汰']);
  assert.equal(find('#overview-funnel button[data-filter="cold_start"]'), null);
  click('#overview-cold-ledger button[data-filter="cold_start"]');
  assertFrame(1, 'screen', 'cold_start');
  assert.deepEqual(all('#frame-list .frame-card').map((card) => card.dataset.frameIndex), ['1', '2', '3']);
  assert.equal(find('.frame-card[data-frame-index="1"] .card-time').textContent, '+0.05s');
  click('.frame-card[data-frame-index="3"]');
  assertFrame(3, 'screen', 'cold_start');
  assert.equal(find('#baseline-figure').hidden, false);
  assert.match(find('#baseline-jump').textContent, /02/);
  click('#filter-bar [data-filter="all"]');
  assert.equal(find('.frame-phase-divider + .frame-card').dataset.frameIndex, '4');

  // 漏斗始终定位对应分类的首张图，切标签保留筛选、帧号和图层。
  for (const [filter, frame, layer] of [
    ['dropped_no_text', 1, 'screen'], ['dropped_edge', 4, 'screen'],
    ['dropped_displacement', 5, 'screen'], ['qualified', 2, 'screen'], ['ocr', 2, 'det1'], ['evidence', 2, 'rec'],
  ]) {
    tab('overview');
    click(`#overview-funnel button[data-filter="${filter}"]`);
    assertFrame(frame, layer, filter);
  }
  tab('ocr');
  assert.equal(find('#ocr-panel').hidden, false);
  assert.equal(find('#ocr-panel .kpi-grid'), null);
  assert.doesNotMatch(find('#ocr-panel').textContent, /最终识别输出/);
  assert.match(find('#ocr-panel [data-ocr-meta="confidence"]').textContent, /≥ 0\.850.*胜出最低 0\.990/);
  assert.match(find('#ocr-panel [data-ocr-meta="stages"]').textContent, /一检 120ms.*判向 2ms.*二检 230ms.*REC 450ms/);
  assert.equal(find('#ocr-panel [data-ocr-meta="direction"]'), null);
  tab('frame');
  assertFrame(2, 'rec', 'evidence');

  for (const [column, layer] of [[1, 'screen'], [2, 'screen'], [3, 'det1'], [4, 'det1'], [5, 'det1'], [6, 'det2'], [7, 'rec']]) {
    tab('overview');
    click(`${second} td:nth-child(${column}) button[data-layer="${layer}"]`);
    assertFrame(2, layer, 'evidence');
    assert.equal(find('#layer-det1').textContent, '一检 1 框');
    assert.equal(find('#layer-det2').textContent, '合框 2 框 · 其中 1 个合并框');
    if (layer === 'det2') {
      assert.equal(all('#current-overlay .svg-det2-source').length, 2);
      assert.equal(all('#current-overlay .svg-det2-merged').length, 1);
    }
  }
  tab('overview');
  click('[data-metric="direction"] .jump-pill');
  assertFrame(2, 'det1', 'evidence');
  assert.match(find('#readout-card .ocr-strip-summary').textContent,
    /一检原始框 1.*初步文字组 1.*第一次合并文字组 1.*合框 2 框 · 其中 1 个合并框/);
  assert.equal(find('.svg-crop-band').getAttribute('width'), '80');

  tab('overview');
  click('#overview-results .jump-pill');
  assertFrame(2, 'rec', 'evidence');
  tab('overview');
  click(`${qualified} tr[data-frame-index="8"] td:nth-child(7) button`);
  assertFrame(8, 'screen');
  assert.equal(find('#layer-det1').textContent, '一检 0 框');
  assert.equal(find('#layer-det2:disabled').textContent, '合框');
  assert.ok(find('#layer-rec:disabled'));
});

renderReport({
  status: 'capture_failed',
  stop_reason: 'capture_failed',
  capture_error: '相机掉线',
  qualified_frame_limit: 24,
  capture: {
    retained_frame_count: 0, cold_start_duration_ms: 0, cold_start_retained_frame_count: 0,
    actual_frame_rate_fps: 0, target_capture_fps: 80,
  },
}, ({ find, tab }) => {
  assert.match(find('#overview-results').textContent, /采集失败.*相机掉线/);
  assert.match(find('#overview-cold-ledger').textContent, /已关闭/);
  assert.equal(find('[data-metric="first-qualified"] strong').textContent, '—');
  assert.equal(find('[data-metric="qualified-quota"] strong').textContent, '—');
  assert.match(find('[data-metric="qualified-quota"]').textContent, /0 \/ 24/);
  assert.ok(find('[data-metric="qualified-quota"] .overview-warn'));
  assert.equal(find('#overview-cold-frames'), null);
  assert.equal(find('.overview-hardware'), null);
  assert.equal(find('#overview-qualified-frames tbody td').colSpan, 7);
  assert.equal(find('#filter-bar [data-filter="cold_start"]'), null);
  tab('frame');
  assert.equal(find('#frame-empty').hidden, false);
  assert.equal(find('#frame-empty').textContent, '相机掉线');
  assert.equal(find('.darkroom-card').hidden, true);
  tab('ocr');
  assert.equal(find('#ocr-panel').hidden, false);
});

renderReport({
  status: 'capture_failed',
  stop_reason: 'external_close',
  capture: { retained_frame_count: 0, actual_frame_rate_fps: 0, target_capture_fps: 80 },
}, ({ find }) => {
  assert.match(find('#cycle-facts').textContent, /外部关闭/);
  assert.equal(find('.overview-hardware'), null);
});

renderReport({
  status: 'capture_failed',
  capture: { retained_frame_count: 0, actual_frame_rate_fps: 0, target_capture_fps: 80, packet_loss_frame_count: 1 },
}, ({ find }) => {
  const hardware = find('.overview-hardware').textContent;
  assert.match(hardware, /丢包 1 帧/);
  assert.doesNotMatch(hardware, /帧率偏低/);
});

renderReport({
  status: 'review',
  qualified_frame_limit: 1,
  capture: { retained_frame_count: 1, cold_start_duration_ms: 1500, cold_start_retained_frame_count: 1 },
  timings: { total_elapsed_ms: 5000 },
  frames: [ocrFrame],
  ocr_final: { executed: true, orientation_unknown: true, review_reason: '无法确定文字方向' },
}, ({ find, tab }) => {
  assert.match(find('#overview-results').textContent, /待复核.*无法确定文字方向/);
  assert.equal(find('[data-metric="direction"] strong').textContent, '未明');
  assert.match(find('[data-metric="qualified-quota"]').textContent, /1 \/ 1/);
  assert.equal(find('[data-metric="qualified-quota"] .overview-warn'), null);
  assert.equal(find('[data-metric="total"] .overview-warn'), null);
  assert.deepEqual([...find('.overview-ledger tbody tr:last-child').cells].map((cell) => cell.textContent), [
    '全速期', '—', '0', '0', '0', '0',
  ]);
  tab('frame');
  assert.equal(find('.frame-phase-divider'), null);
});

renderReport({
  status: 'completed',
  frames: [{
    stage_outcome: 'ocr',
    roi_size: [1280, 192],
    ocr: {
      lines: [],
      detection: {
        first_polygons: [],
        initial_groups: [
          { bbox: [40, 50, 180, 110], width: 140, height: 60, box_count: 1 },
          { bbox: [320, 52, 470, 112], width: 150, height: 60, box_count: 1 },
          { bbox: [860, 50, 1020, 110], width: 160, height: 60, box_count: 1 },
        ],
        filtered_initial_groups: [],
        crop_groups: [
          { x1: 40, x2: 470, width: 430, box_count: 2 },
          { x1: 860, x2: 1020, width: 160, box_count: 1 },
        ],
        crops: [
          { x1: 0, x2: 510, width: 510 },
          { x1: 820, x2: 1060, width: 240 },
        ],
        group_parameters: { initial_group_gap_px: 25, crop_group_gap_px: 300, crop_margin_px: 40 },
        full_image_fallback: false,
      },
    },
  }],
}, ({ find, all, click }) => {
  click('#overview-qualified-frames tr[data-frame-index="1"] td:nth-child(3) button');
  assert.equal(all('.svg-crop-group-bar').length, 2);
  const mergedGap = find('.svg-gap-group.is-merged');
  const splitGap = find('.svg-gap-group.is-split');
  assert.equal(mergedGap.dataset.gapPx, '140');
  assert.match(mergedGap.textContent, /140px · 已合并/);
  assert.equal(splitGap.dataset.gapPx, '390');
  assert.match(splitGap.textContent, /390px · 未合并/);
  assert.match(find('#darkroom-legend').textContent, /合并组 \(2\).*已合并.*未合并.*组间距 ≤25px · 合并 ≤300px · 扩边 40px/);
});
