const assert = require('node:assert/strict');
const fs = require('node:fs');
const { JSDOM } = require('../desktop/node_modules/jsdom');

const html = fs.readFileSync(0, 'utf8');
const ocrFrame = { stage_outcome: 'ocr', ocr: { lines: [] } };

function renderReport(ocrFinal, frame, check) {
  const report = {
    cycle_id: 'cycle-1',
    local_time_text: '2026-11-27 12:00:00',
    frames: [{ frame_index: 1, frame_id: 'frame-1', image_path: 'frames/001.jpg', relative_ms: 10, ...frame }],
    funnel: { captured: 1 },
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
    check({ direction, trace, summary, displacement });
  } finally {
    window.close();
  }
}

const failed = { executed: true, error: 'OCR 断管' };
const failureText = 'OCR失败，未取得结果';
renderReport(failed, ocrFrame, ({ direction, trace, summary }) => {
  assert.equal(direction.textContent, '未完成');
  assert.equal(direction.classList.contains('is-ok'), false);
  assert.equal(trace.textContent, failureText);
  assert.equal(trace.parentElement.classList.contains('is-fail'), true);
  assert.equal(summary.textContent, failureText);
});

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
