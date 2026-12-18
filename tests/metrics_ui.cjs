"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const metrics = require(process.argv[2]);

const html = [process.argv[3], process.argv[4]];
for (const file of html) {
  const page = fs.readFileSync(file, "utf8");
  assert(page.includes('src="/static/metrics.js"'), file);
  assert(page.includes('id="metrics-dialog"'), file);
  assert(page.includes('id="open-metrics"'), file);
  assert(page.indexOf('src="/static/metrics.js"') < page.indexOf('src="/static/web.js"')
    || page.indexOf('src="/static/metrics.js"') < page.indexOf('src="/static/browser.js"'), file);
}

const model = metrics.summary({
  interval_ms: 1000,
  cores: 2,
  cpu: {percent: 6.8, iowait_percent: null},
  load: {m1: 0.5, m5: 0.4, m15: 0.3},
  memory: {used: 1536, total: 4096, swap_used: 0, swap_total: 1024},
  uptime_seconds: 90000,
  network: [{name: "<eth0>", rx_bps: 4000, tx_bps: null}],
  disks: [],
}, [{path: "", status: "ok", used: 600, total: 1000}], true);

assert.equal(model.cpu, "6.8%");
assert.equal(model.iowait, "I/O 대기 측정 안 됨");
assert.equal(model.cores, "코어 2");
assert.equal(model.uptime, "1일 1시간");
assert.equal(model.network[0].down, "3.9 KiB/s");
assert.equal(model.network[0].up, "—");
assert.equal(model.filesystems[0].text, "600 B / 1000 B · 60%");
assert.equal(model.partial, true);
assert.equal(metrics.formatBytes(null), "—");

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.className = ""; this.style = {}; this._text = ""; }
  get textContent() { return this._text + this.children.map((child) => child.textContent || "").join(""); }
  set textContent(value) { this._text = String(value); this.children = []; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = [...children]; this._text = ""; }
}
const document = {createElement: (tag) => new Element(tag)};
global.document = document;
const grid = new Element("div");
metrics.render(grid, model);
assert(grid.textContent.includes("<eth0>"), "interface names stay text");
assert(grid.textContent.includes("↓ 3.9 KiB/s"));
assert(grid.textContent.includes("일부 파일시스템은 빠졌습니다."));
assert(grid.textContent.includes("전체 디스크 입출력을 찾지 못했습니다."));
