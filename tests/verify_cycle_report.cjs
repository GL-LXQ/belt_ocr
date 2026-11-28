const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('../desktop/node_modules/jsdom');

const html = fs.readFileSync(0, 'utf8');
const ocrFrame = { stage_outcome: 'ocr', ocr: { lines: [] } };
const captureWithReadback = {
  retained_frame_count: 1,
  cold_start_skipped_frame_count: 3,
  actual_frame_rate_fps: 40,
  accepted_capture_fps: 50,
};

function renderReport(ocrFinal, frame, check, capture = captureWithReadback) {
  const report = {
    cycle_id: 'cycle-1',
    local_time_text: '2026-11-27 12:00:00',
    frames: [{ frame_index: 1, frame_id: 'frame-1', image_path: 'frames/001.jpg', relative_ms: 10, ...frame }],
    funnel: { captured: 1 },
    capture,
    ocr_final: ocrFinal,
  };
  const data = `<script>window.__CYCLE_DEBUG_DATA__ = ${JSON.stringify(report)};</script>`;
  const { window } = new JSDOM(html.replace('<script src="data.js"></script>', data), { runScripts: 'dangerously' });
  try {
    const find = (selector) => window.document.querySelector(selector);
    const direction = find('#ocr-panel .kpi-cell:nth-child(3) .kpi-value');
    const trace = find('#readout-card .trace-step:last-child .trace-step-detail');
    const summary = find('#readout-card .ocr-strip-summary');
    const displacement = find('#readout-card .kpi-grid .kpi-value');
    const facts = find('#cycle-facts');
    check({ direction, trace, summary, displacement, facts });
  } finally {
    window.close();
  }
}

const failed = { executed: true, error: 'OCR 断管' };
const failureText = 'OCR失败，未取得结果';
renderReport(failed, ocrFrame, ({ direction, trace, summary, facts }) => {
  assert.equal(direction.textContent, '未完成');
  assert.equal(direction.classList.contains('is-ok'), false);
  assert.equal(trace.textContent, failureText);
  assert.equal(trace.parentElement.classList.contains('is-fail'), true);
  assert.equal(summary.textContent, failureText);
  assert.match(facts.textContent, /采集保留1 帧冷启动跳过3 帧/);
  assert.equal(facts.querySelector('[title="主机有效帧率 / 相机设定读回值"]').textContent, '帧率40.0/ 50 FPS');
});

renderReport(failed, ocrFrame, ({ facts }) => {
  assert.equal(facts.querySelector('[title="主机有效帧率 / 相机设定目标"]').textContent, '帧率0.0/ 80 FPS（目标）');
}, { actual_frame_rate_fps: 0, target_capture_fps: 80 });

const orientation = { direction: 0 };
renderReport({ ...failed, orientation }, { ...ocrFrame, ocr: { lines: [], detection: {} } }, ({ direction, summary }) => {
  assert.equal(direction.textContent, '0°');
  assert.equal(summary.textContent, `一检 0 · 0组 · ${failureText}`);
});

renderReport({ executed: true, orientation }, ocrFrame, ({ direction, trace, summary }) => {
  assert.equal(direction.textContent, '0°');
  assert.equal(trace.textContent, '检出 0 行');
  assert.equal(summary.textContent, 'REC 无检出');
});

for (const [frame, expected] of [
  [{ stage_outcome: 'unscreened' }, '未完成初筛'],
  [{ stage_outcome: 'passed_screening' }, '未进入位移'],
  [{ stage_outcome: 'passed_screening', displacement: { enabled: false } }, '已关闭'],
]) {
  renderReport({}, frame, ({ displacement }) => assert.equal(displacement.textContent, expected));
}
