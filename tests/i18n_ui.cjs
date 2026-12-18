"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const i18nPath = process.argv[2];
const metricsPath = process.argv[3];
const htmlPaths = process.argv.slice(4);
assert(i18nPath && metricsPath && htmlPaths.length >= 2, "Expected i18n.js, metrics.js, index.html, web.html");

const i18nSource = fs.readFileSync(i18nPath, "utf8");
const metricsSource = fs.readFileSync(metricsPath, "utf8");

// 1. Verify HTML wiring and dictionary completeness
const store = new Map();
const localStorageMock = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
};

const events = [];
const sandbox = {
  window: {
    dispatchEvent: (ev) => events.push(ev),
  },
  document: {
    readyState: "complete",
    documentElement: { lang: "en", dataset: { i18nTitle: "title.local" } },
    title: "",
    querySelectorAll: () => [],
  },
  localStorage: localStorageMock,
  CustomEvent: class CustomEvent {
    constructor(type, init) {
      this.type = type;
      this.detail = init?.detail;
    }
  },
  module: { exports: {} },
};
vm.createContext(sandbox);
vm.runInContext(i18nSource, sandbox);

const i18n = sandbox.window.SSHIFTI18n;
assert.equal(i18n.DEFAULT_LANGUAGE, "en");
assert.equal(i18n.getLanguage(), "en", "Default language must be English");
assert.equal(i18n.tr("Hello", "안녕"), "Hello");

for (const htmlPath of htmlPaths) {
  const html = fs.readFileSync(htmlPath, "utf8");
  assert(html.includes('<html lang="en"'), `${htmlPath} must default to lang="en"`);
  assert(html.includes('src="/static/i18n.js"'), `${htmlPath} must load i18n.js`);
  assert(html.includes('id="language-switcher"'), `${htmlPath} must include language switcher`);
  assert(html.includes('data-lang-option="en"') && html.includes('data-lang-option="ko"'), `${htmlPath} must include EN and KO buttons`);

  const attrPattern = /data-i18n(?:-(?:placeholder|title|aria-label))?="([^"]+)"/g;
  let match;
  let count = 0;
  while ((match = attrPattern.exec(html)) !== null) {
    const key = match[1];
    count += 1;
    assert(Object.prototype.hasOwnProperty.call(i18n.MESSAGES.en, key), `Missing EN key "${key}" referenced in ${htmlPath}`);
    assert(Object.prototype.hasOwnProperty.call(i18n.MESSAGES.ko, key), `Missing KO key "${key}" referenced in ${htmlPath}`);
  }
  assert(count > 20, `Expected i18n keys in ${htmlPath}, found ${count}`);
}

// 2. Verify language switching, persistence, and invalid value fallback
i18n.setLanguage("ko");
assert.equal(i18n.getLanguage(), "ko");
assert.equal(sandbox.document.documentElement.lang, "ko");
assert.equal(store.get(i18n.STORAGE_KEY), "ko");
assert.equal(i18n.tr("Hello", "안녕"), "안녕");
assert.equal(events.at(-1)?.type, "sshift:language-change");
assert.equal(events.at(-1)?.detail?.language, "ko");

i18n.setLanguage("invalid-lang");
assert.equal(i18n.getLanguage(), "en", "Unsupported language falls back to English");
assert.equal(sandbox.document.documentElement.lang, "en");

// 3. Verify metrics.js renders English by default and Korean after switch
vm.runInContext(metricsSource, sandbox);
const metrics = sandbox.window.SSHIFTMetrics;
const sample = {
  interval_ms: 1000,
  cores: 4,
  cpu: { percent: 12.5, iowait_percent: null },
  load: { m1: 0.2, m5: 0.3, m15: 0.4 },
  memory: { used: 1024, total: 4096, swap_used: 0, swap_total: 1024 },
  uptime_seconds: 90000,
  network: [{ name: "ens3", rx_bps: 2048, tx_bps: 1024 }],
  disks: [],
};

const enModel = metrics.summary(sample, [{ path: "", status: "ok", used: 500, total: 1000 }], false);
assert.equal(enModel.cores, "4 cores");
assert.equal(enModel.iowait, "I/O wait Not measured");
assert.equal(enModel.uptime, "1d 1h");
assert.equal(enModel.filesystems[0].name, "Root");

i18n.setLanguage("ko");
const koModel = metrics.summary(sample, [{ path: "", status: "ok", used: 500, total: 1000 }], false);
assert.equal(koModel.cores, "코어 4");
assert.equal(koModel.iowait, "I/O 대기 측정 안 됨");
assert.equal(koModel.uptime, "1일 1시간");
assert.equal(koModel.filesystems[0].name, "루트");

console.log("i18n_ui.cjs passed");
