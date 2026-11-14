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
    listeners: {},
    children: [],
    append(element) { this.children.push(element); },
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
vm.runInNewContext(script, { document, JSON, Math, Number });

// 首帧建立基准，显示未计算位移和下一张基准。
assert.equal(elements.get('position').textContent, '1 / 2');
assert.equal(elements.get('shift').textContent, '未计算');
assert.equal(elements.get('previous').disabled, true);
assert.match(elements.get('baseline-after').textContent, /01\.png/);

// 下一张按钮同步更新位移、基准身份和对照图。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '2 / 2');
assert.equal(elements.get('shift').textContent, '+100.0 px');
assert.equal(elements.get('decision').textContent, '保留');
assert.equal(elements.get('baseline-before').textContent, '01.png');
assert.match(elements.get('baseline-after').textContent, /02\.png/);
assert.match(elements.get('reference-position').textContent, /\(76, 20\)/);
assert.match(elements.get('match-position').textContent, /\(176, 20\)/);
assert.match(elements.get('comparison').src, /0002_02\.png$/);
assert.equal(elements.get('next').disabled, true);

// 下拉框和方向键同步返回与前进，并保持边界。
elements.get('frame-picker').value = '0';
elements.get('frame-picker').listeners.change();
assert.equal(elements.get('position').textContent, '1 / 2');
const keyboardEvent = { key: 'ArrowRight', target: { tagName: 'BODY' }, preventDefault() {} };
documentListeners.keydown(keyboardEvent);
documentListeners.keydown(keyboardEvent);
assert.equal(elements.get('position').textContent, '2 / 2');
