const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// 从生成的页面提取实测数据和页面脚本。
const html = fs.readFileSync(process.argv[2], 'utf8');
const payload = html.match(/<script id="report-data" type="application\/json">([\s\S]*?)<\/script>/)[1];
const script = html.match(/<script>\s*([\s\S]*?)<\/script>/)[1];
const identifiers = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
const elements = new Map();

// 用最小 DOM 记录文本、图片路径和交互回调。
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
vm.runInNewContext(script, { document, JSON, Math, Number });

// 首帧没有单步位移，显示选帧结果及当前条带。
assert.equal(elements.get('position').textContent, '1 / 5');
assert.equal(elements.get('shift').textContent, '—');
assert.equal(elements.get('accumulated').textContent, '0.00 / 50 px');
assert.equal(elements.get('previous').disabled, true);
assert.equal(elements.get('reference-panel').hidden, true);
assert.equal(elements.get('current-box').hidden, false);

// 贴边帧仍有已计入的单步测量，但不入选。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '2 / 5');
assert.equal(elements.get('shift').textContent, '+20.00 px');
assert.equal(elements.get('accumulated').textContent, '20.00 / 50 px');
assert.equal(elements.get('measurement').textContent, '已计入');
assert.equal(elements.get('decision').textContent, '淘汰');
assert.equal(elements.get('edge-filter').textContent, '是');
assert.match(elements.get('reference-image').attributes.src, /0001_01\.png$/);

// 翻页时以紧邻采集帧为参考图，并同步更新累计值和对照图。
elements.get('next').listeners.click();
assert.match(elements.get('reference-image').attributes.src, /0002_02\.png$/);
assert.equal(elements.get('shift').textContent, '+20.00 px');
assert.equal(elements.get('accumulated').textContent, '40.00 / 50 px');
assert.match(elements.get('full-image').href, /frames\/0003_03\.png$/);
elements.get('next').listeners.click();
assert.equal(elements.get('decision').textContent, '保留');
assert.equal(elements.get('accumulated').textContent, '52.00 / 50 px');
assert.match(elements.get('current-image').attributes.src, /0004_04\.png$/);

// 无字帧仍显示低响应候选，累计保持清零后的数值。
elements.get('next').listeners.click();
assert.equal(elements.get('edge-filter').textContent, '未执行');
assert.match(elements.get('response').textContent, /0\.100 \/ 0\.45/);
assert.equal(elements.get('measurement').textContent, '未计入');
assert.equal(elements.get('accumulated').textContent, '0.00 / 50 px');
assert.equal(elements.get('next').disabled, true);

// 下拉框和方向键同步返回与前进。
elements.get('frame-picker').value = '0';
elements.get('frame-picker').listeners.change();
assert.equal(elements.get('position').textContent, '1 / 5');
const keyboardEvent = { key: 'ArrowRight', target: { tagName: 'BODY' }, preventDefault() {} };
documentListeners.keydown(keyboardEvent);
documentListeners.keydown(keyboardEvent);
assert.equal(elements.get('position').textContent, '3 / 5');
