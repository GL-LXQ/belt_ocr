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
    hidden: false,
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
vm.runInNewContext(script, { document, JSON, Math, Number, Map });

// 帧 1：首帧建立基准，不显示对比基准图。
assert.equal(elements.get('position').textContent, '1 / 6');
assert.equal(elements.get('shift').textContent, '— / 100 px');
assert.equal(elements.get('baseline').textContent, '无 → #1');
assert.equal(elements.get('measurement').textContent, '建立基准');
assert.equal(elements.get('previous').disabled, true);
assert.equal(elements.get('reference-panel').hidden, true);
assert.equal(elements.get('current-box').hidden, false);

// 帧 2：贴边淘汰，未进入位移过滤。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '2 / 6');
assert.equal(elements.get('shift').textContent, '—');
assert.equal(elements.get('measurement').textContent, '未进入');
assert.equal(elements.get('decision').textContent, '淘汰');
assert.equal(elements.get('edge-filter').textContent, '是');
assert.equal(elements.get('reference-panel').hidden, true);
assert.equal(elements.get('current-box').hidden, true);

// 帧 3：与基准帧 #1 对比，位移 +40px 不足 100px 筛除且保持基准 #1。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '3 / 6');
assert.equal(elements.get('reference-panel').hidden, false);
assert.match(elements.get('reference-image').attributes.src, /0001_01\.png$/);
assert.equal(elements.get('shift').textContent, '+40.00 px / 100 px');
assert.equal(elements.get('baseline').textContent, '保持 #1');
assert.equal(elements.get('decision').textContent, '淘汰');
assert.match(elements.get('full-image').href, /frames\/0003_03\.png$/);

// 帧 4：与基准帧 #1 对比，位移 +120px 达标保留并更新基准为 #4。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '4 / 6');
assert.match(elements.get('reference-image').attributes.src, /0001_01\.png$/);
assert.equal(elements.get('shift').textContent, '+120.00 px / 100 px');
assert.equal(elements.get('baseline').textContent, '#1 → #4');
assert.equal(elements.get('decision').textContent, '保留');

// 帧 5：无字淘汰，未进入边缘与位移。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '5 / 6');
assert.equal(elements.get('no-text-filter').textContent, '是');
assert.equal(elements.get('edge-filter').textContent, '未执行');
assert.equal(elements.get('measurement').textContent, '未进入');
assert.equal(elements.get('reference-panel').hidden, true);

// 帧 6：与新基准帧 #4 对比，低响应宽进保留并更新基准为 #6。
elements.get('next').listeners.click();
assert.equal(elements.get('position').textContent, '6 / 6');
assert.match(elements.get('reference-image').attributes.src, /0004_04\.png$/);
assert.match(elements.get('response').textContent, /0\.100 \/ 0\.45/);
assert.equal(elements.get('baseline').textContent, '#4 → #6');
assert.equal(elements.get('decision').textContent, '保留');
assert.equal(elements.get('next').disabled, true);

// 下拉框和方向键同步返回与前进。
elements.get('frame-picker').value = '0';
elements.get('frame-picker').listeners.change();
assert.equal(elements.get('position').textContent, '1 / 6');
const keyboardEvent = { key: 'ArrowRight', target: { tagName: 'BODY' }, preventDefault() {} };
documentListeners.keydown(keyboardEvent);
documentListeners.keydown(keyboardEvent);
assert.equal(elements.get('position').textContent, '3 / 6');
