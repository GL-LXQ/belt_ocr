const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// 从生成的页面提取实测数据和页面脚本。
const html = fs.readFileSync(process.argv[2], 'utf8');
const payload = html.match(/<script id="report-data" type="application\/json">([\s\S]*?)<\/script>/)[1];
const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
const identifiers = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
const elements = new Map();

// 用最小 DOM 记录页面文本、图片路径和交互回调。
function createElement() {
  return {
    textContent: '',
    value: '',
    disabled: false,
    style: {},
    attributes: {},
    listeners: {},
    children: [],
    append(element) { this.children.push(element); },
    setAttribute(name, value) { this.attributes[name] = value; },
    addEventListener(event, listener) { this.listeners[event] = listener; }
  };
}
identifiers.forEach(identifier => elements.set(identifier, createElement()));
elements.get('report-data').textContent = payload;
const documentListeners = {};
const document = {
  getElementById(identifier) {
    assert(elements.has(identifier), `页面缺少元素：${identifier}`);
    return elements.get(identifier);
  },
  createElement,
  addEventListener(event, listener) { documentListeners[event] = listener; }
};
const browser = { document, JSON, Math, Number };
vm.runInNewContext(script, browser);

// 首帧建立基准，显示未计算位移和下一张基准。
assert.equal(elements.get('position').textContent, '1 / 5');
assert.equal(elements.get('shift').textContent, '未计算');
assert.equal(elements.get('previous-shift').textContent, '未计算');
assert.equal(elements.get('previous').disabled, true);
assert.match(elements.get('baseline-after').textContent, /01\.png/);
assert.equal(elements.get('no-text-filter').textContent, '否');
assert.equal(elements.get('edge-filter').textContent, '否');
assert.equal(elements.get('reference-panel').hidden, true);
assert.equal(elements.get('baseline-note').hidden, true);

// 触边淘汰帧仍显示两种位移，且不改变实际基准。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '2 / 5');
assert.equal(elements.get('shift').textContent, '+28.0 px');
assert.equal(elements.get('previous-shift').textContent, '+28.0 px');
assert.equal(elements.get('decision').textContent, '过滤');
assert.equal(elements.get('edge-filter').textContent, '是');
assert.match(elements.get('baseline-after').textContent, /01\.png/);

// 切换原始相邻图对照后，同步显示匹配框和图片路径。
elements.get('previous-view').listeners.click();
assert.match(elements.get('full-image').href, /0002_02_previous\.png$/);
assert.match(elements.get('reference-image').attributes.href, /0001_01\.png$/);
assert.equal(elements.get('previous-view').attributes['aria-pressed'], 'true');
elements.get('next').listeners.click();
assert.equal(elements.get('previous-shift').textContent, '+40.0 px');
assert.equal(elements.get('shift').textContent, '+68.0 px');
assert.match(elements.get('match-position').textContent, /\(116, 20\)/);
assert.equal(elements.get('match-box').attributes.x, 116);
assert.match(elements.get('reference-image').attributes.href, /0002_02\.png$/);
assert.match(elements.get('previous-reference').textContent, /02\.png/);
elements.get('baseline-view').listeners.click();
assert.match(elements.get('match-position').textContent, /\(144, 20\)/);
assert.equal(elements.get('match-box').attributes.x, 144);
assert.match(elements.get('reference-image').attributes.href, /0001_01\.png$/);

// 位移达标帧按保留基准更新，两个位移仍分别展示。
elements.get('next').listeners.click();
assert.equal(elements.get('shift').textContent, '+100.0 px');
assert.equal(elements.get('previous-shift').textContent, '+32.0 px');
assert.equal(elements.get('decision').textContent, '保留');
assert.equal(elements.get('baseline-before').textContent, '01.png');
assert.match(elements.get('baseline-after').textContent, /04\.png/);
assert.match(elements.get('reference-position').textContent, /\(76, 20\)/);
assert.match(elements.get('match-position').textContent, /\(176, 20\)/);
assert.match(elements.get('current-image').attributes.href, /0004_04\.png$/);
assert.equal(elements.get('movement-line').attributes.x1, 76);
assert.equal(elements.get('movement-line').attributes.x2, 176);

// 无字淘汰后边缘阶段未执行，低对比度仍显示不可靠候选值和分数。
elements.get('next').listeners.click();
assert.equal(elements.get('no-text-filter').textContent, '是');
assert.equal(elements.get('edge-filter').textContent, '未执行');
assert.match(elements.get('shift').textContent, /^候选 [-+]?\d+\.\d px$/);
assert.match(elements.get('score').textContent, /^\d\.\d{4}$/);
assert.match(elements.get('baseline-note').textContent, /对比度不足/);
assert.equal(elements.get('baseline-note').hidden, false);
assert.equal(elements.get('next').disabled, true);

// 下拉框和方向键同步返回与前进，并保持边界。
elements.get('frame-picker').value = '0';
elements.get('frame-picker').listeners.change();
assert.equal(elements.get('position').textContent, '1 / 5');
const keyboardEvent = { key: 'ArrowRight', target: { tagName: 'BODY' }, preventDefault() {} };
documentListeners.keydown(keyboardEvent);
documentListeners.keydown(keyboardEvent);
assert.equal(elements.get('position').textContent, '3 / 5');

// 低分数匹配仅显示候选值。
const candidate = browser.formatMeasurement({
  quality: 'low_score',
  result: {
    shift_x: 44,
    match_score: 0.2,
    decision: 'keep_low_score'
  }
});
assert.equal(candidate.shift, '候选 +44.0 px');
assert.match(candidate.note, /相似度不足/);
