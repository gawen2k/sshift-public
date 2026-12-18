// Exercise terminal.js paste/copy UX, selection mode, context menu, clipboard fallbacks,
// and UTF-8 chunking without live SSH.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(id = "") {
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.className = "";
    this._text = "";
  }
  get textContent() { return this._text + this.children.map((c) => c.textContent || "").join(""); }
  set textContent(v) { this._text = String(v); this.children = []; }
  append(...items) {
    for (const item of items) item.parentNode = this;
    this.children.push(...items);
  }
  prepend(...items) {
    for (const item of items) item.parentNode = this;
    this.children.unshift(...items);
  }
  insertBefore(node, ref) {
    node.parentNode = this;
    const index = this.children.indexOf(ref);
    if (index < 0) this.children.push(node);
    else this.children.splice(index, 0, node);
    return node;
  }
  remove() {
    if (!this.parentNode) return;
    const siblings = this.parentNode.children;
    const index = siblings.indexOf(this);
    if (index >= 0) siblings.splice(index, 1);
    this.parentNode = null;
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some((child) => typeof child.contains === "function" && child.contains(node));
  }
  replaceChildren(...items) { this.children = [...items]; this._text = ""; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener(type, fn) {
    this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn);
  }
  select() { this.selected = true; }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k]; }
  querySelector(selector) {
    if (selector.startsWith(".")) {
      const cls = selector.slice(1);
      return this.children.find((c) => c.className === cls) || null;
    }
    return null;
  }
  getBoundingClientRect() { return { height: 360, width: 640 }; }
  focus() { if (!this.disabled && this.ownerDocument) this.ownerDocument.activeElement = this; }
  async fire(type, extra = {}) {
    if (this.disabled) return null;
    const event = {
      type,
      target: this,
      defaultPrevented: false,
      preventDefault() { this.defaultPrevented = true; },
      stopPropagation() {},
      ...extra,
    };
    for (const fn of this.listeners[type] || []) {
      await fn(event);
    }
    await new Promise(setImmediate);
    return event;
  }
}

function createHarness({
  htmlPath,
  terminalScriptPath,
  clipboard = null,
  withXterm = true,
  bracketedPaste = false,
  execCommand = null,
  lines = ["user@host:~$ "],
  cursor = null,
}) {
  const html = fs.readFileSync(htmlPath, "utf8");
  const ids = [...html.matchAll(/id="([^"]+)"/g)].map((m) => m[1]);
  const nodes = Object.fromEntries(ids.map((id) => [id, new Element(id)]));
  nodes["terminal-drawer"].hidden = true;
  nodes["terminal-paste"].disabled = true;
  nodes["terminal-paste-bar"].hidden = true;

  const docListeners = {};
  const doc = {
    activeElement: null,
    getElementById: (id) => nodes[id] || null,
    createElement: (tag) => {
      const el = new Element();
      el.ownerDocument = doc;
      el.tagName = String(tag).toUpperCase();
      return el;
    },
    addEventListener(type, fn) { (docListeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) {
      docListeners[type] = (docListeners[type] || []).filter((f) => f !== fn);
    },
    listenerCount: (type) => (docListeners[type] || []).length,
    fire(type, extra = {}) {
      for (const fn of [...(docListeners[type] || [])]) fn({ type, ...extra });
    },
  };
  if (execCommand) doc.execCommand = execCommand;
  for (const node of Object.values(nodes)) node.ownerDocument = doc;

  const sockets = [];
  class MockWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      this.sent = [];
      sockets.push(this);
    }
    send(payload) { this.sent.push(JSON.parse(payload)); }
    close() {
      this.readyState = 3;
      if (this.onclose) this.onclose();
    }
    receive(obj) {
      if (this.onmessage) this.onmessage({ data: JSON.stringify(obj) });
    }
  }

  let latestTerm = null;
  class MockTerminal {
    constructor(opts) {
      this.opts = opts;
      this.cols = 80;
      this.rows = 24;
      this.focused = false;
      this.disposed = false;
      this.written = [];
      this.pasted = [];
      this._dataListeners = [];
      this._keyHandler = null;
      this.lines = [...lines];
      this.sel = null;
      this.selectCalls = [];
      this.selectAllCalls = 0;
      this.scrolledTo = [];
      this.selectionOverride = null;
      const self = this;
      const baseY = Math.max(0, this.lines.length - this.rows);
      const cur = cursor || { x: this.lines[this.lines.length - 1].length, y: this.lines.length - 1 - baseY };
      this.buffer = {
        active: {
          get length() { return self.lines.length; },
          baseY,
          viewportY: baseY,
          cursorX: cur.x,
          cursorY: cur.y,
          getLine(y) {
            if (y < 0 || y >= self.lines.length) return undefined;
            const text = self.lines[y];
            return {
              translateToString: (trim) => (trim ? text.replace(/\s+$/, "") : text.padEnd(self.cols, " ")),
              getCell: (x) => ({ getChars: () => text[x] || "", getWidth: () => 1 }),
            };
          },
        },
      };
      latestTerm = this;
    }
    hasSelection() { return this.sel !== null; }
    select(x, y, len) {
      this.selectCalls.push([x, y, len]);
      this.sel = { start: y * this.cols + x, end: y * this.cols + x + len };
    }
    selectAll() {
      this.selectAllCalls += 1;
      this.sel = { start: 0, end: this.lines.length * this.cols };
    }
    clearSelection() { this.sel = null; }
    getSelection() {
      if (this.selectionOverride !== null) return this.selectionOverride;
      if (!this.sel) return "";
      const out = [];
      const firstRow = Math.floor(this.sel.start / this.cols);
      const lastRow = Math.floor((this.sel.end - 1) / this.cols);
      for (let row = firstRow; row <= lastRow; row += 1) {
        const padded = (this.lines[row] || "").padEnd(this.cols, " ");
        const from = row === firstRow ? this.sel.start % this.cols : 0;
        const to = row === lastRow ? ((this.sel.end - 1) % this.cols) + 1 : this.cols;
        out.push(padded.slice(from, to).replace(/\s+$/, ""));
      }
      return out.join("\n");
    }
    getSelectionPosition() {
      if (!this.sel) return undefined;
      return {
        start: { x: this.sel.start % this.cols, y: Math.floor(this.sel.start / this.cols) },
        end: { x: this.sel.end % this.cols, y: Math.floor(this.sel.end / this.cols) },
      };
    }
    scrollToLine(y) {
      this.scrolledTo.push(y);
      this.buffer.active.viewportY = y;
    }
    emitData(data) { for (const fn of this._dataListeners) fn(data); }
    loadAddon() {}
    open() {}
    focus() { this.focused = true; doc.activeElement = nodes["terminal-viewport"]; }
    dispose() { this.disposed = true; }
    write(text) { this.written.push(text); }
    onData(fn) { this._dataListeners.push(fn); }
    attachCustomKeyEventHandler(fn) { this._keyHandler = fn; }
    paste(text) {
      this.pasted.push(text);
      let normalized = text.replace(/\r?\n/g, "\r");
      if (bracketedPaste) normalized = `\x1b[200~${normalized}\x1b[201~`;
      for (const fn of this._dataListeners) fn(normalized);
    }
    triggerKey(ev) {
      const event = {
        type: "keydown",
        ctrlKey: false,
        shiftKey: false,
        altKey: false,
        metaKey: false,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        ...ev,
      };
      const allow = this._keyHandler ? this._keyHandler(event) : true;
      return { allow, event };
    }
  }

  const windowListeners = {};
  const windowObj = {
    location: { protocol: "https:", host: "sshift.example.com" },
    innerWidth: 1280,
    innerHeight: 800,
    addEventListener(type, fn) { (windowListeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) {
      windowListeners[type] = (windowListeners[type] || []).filter((f) => f !== fn);
    },
  };
  if (withXterm) windowObj.Terminal = MockTerminal;

  const navigatorObj = clipboard === null ? {} : { clipboard };

  const fetch = async (url) => {
    if (url.endsWith("/terminal/open")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: "ok", session_id: "term-" + "a".repeat(32), ticket: "t1", expires_in: 30 }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ status: "ok" }) };
  };

  let timerSeq = 0;
  const timers = new Map();
  const mockSetTimeout = (fn) => {
    const id = ++timerSeq;
    timers.set(id, fn);
    return id;
  };
  const mockClearTimeout = (id) => { timers.delete(id); };
  const runTimers = () => {
    for (const [id, fn] of [...timers.entries()]) {
      timers.delete(id);
      fn();
    }
  };

  const context = vm.createContext({
    window: windowObj,
    document: doc,
    navigator: navigatorObj,
    WebSocket: MockWebSocket,
    fetch,
    TextEncoder,
    setTimeout: mockSetTimeout,
    clearTimeout: mockClearTimeout,
  });
  vm.runInContext(fs.readFileSync(terminalScriptPath, "utf8"), context);

  const panel = windowObj.SSHIFTTerminal.attach({
    headers: async () => ({ "X-SSHIFT-CSRF": "csrf" }),
    getContext: () => "c".repeat(32),
    getSite: () => ({ id: "site1", name: "OCI" }),
    getPath: () => "",
    isTerminalAllowed: () => true,
  });

  async function openAndReady() {
    await panel.open();
    assert.equal(sockets.length, 1);
    const ws = sockets[0];
    assert.equal(nodes["terminal-paste"].disabled, true, "paste stays disabled until ready");
    ws.onopen();
    ws.receive({ type: "ready" });
    assert.equal(nodes["terminal-paste"].disabled, false, "paste enables on ready");
    return ws;
  }

  const findChild = (cls) => nodes["terminal-drawer"].children.find((c) => c.className === cls) || null;
  const menuRoot = () => findChild("terminal-context-menu");
  const menuItem = (action) => {
    const root = menuRoot();
    return root ? root.children.find((c) => c.dataset.action === action) || null : null;
  };
  const inputs = (ws) => ws.sent.filter((m) => m.type === "input").map((m) => m.data).join("");

  return {
    nodes, doc, panel, openAndReady, getTerm: () => latestTerm, runTimers,
    findChild, menuRoot, menuItem, inputs, windowObj,
    fireWindow: (type) => { for (const fn of [...(windowListeners[type] || [])]) fn({ type }); },
  };
}

function writableClipboard({ readText = async () => "", fail = false } = {}) {
  const writes = [];
  return {
    writes,
    readText,
    writeText: async (text) => {
      if (fail) throw new Error("NotAllowedError");
      writes.push(text);
    },
  };
}

const flush = () => new Promise(setImmediate);

async function main() {
  const [htmlPath, terminalScriptPath] = process.argv.slice(2);
  assert(htmlPath && terminalScriptPath, "Usage: node terminal_ui.cjs <htmlPath> <terminalJsPath>");

  // 1. Clipboard button paste, empty clipboard notice, and keyboard shortcuts
  {
    let clipText = "echo '안녕'\nls -la\n";
    const h = createHarness({
      htmlPath,
      terminalScriptPath,
      clipboard: { readText: async () => clipText },
      bracketedPaste: true,
    });
    const ws = await h.openAndReady();
    const term = h.getTerm();

    // Ctrl+V / Meta+V / Shift+Insert let native paste happen (return false without preventDefault)
    const ctrlV = term.triggerKey({ key: "v", ctrlKey: true });
    assert.equal(ctrlV.allow, false);
    assert.equal(ctrlV.event.defaultPrevented, false);

    const metaV = term.triggerKey({ key: "v", metaKey: true });
    assert.equal(metaV.allow, false);
    assert.equal(metaV.event.defaultPrevented, false);

    const shiftIns = term.triggerKey({ key: "Insert", shiftKey: true });
    assert.equal(shiftIns.allow, false);
    assert.equal(shiftIns.event.defaultPrevented, false);

    // Normal keys and Ctrl+C still pass through to xterm
    assert.equal(term.triggerKey({ key: "c", ctrlKey: true }).allow, true);
    assert.equal(term.triggerKey({ key: "a" }).allow, true);

    // Header paste button reads clipboard and sends via term.paste (with bracketed paste)
    await h.nodes["terminal-paste"].fire("click");
    const inputs1 = ws.sent.filter((m) => m.type === "input").map((m) => m.data).join("");
    assert.equal(inputs1, "\x1b[200~echo '안녕'\rls -la\r\x1b[201~");
    assert.equal(term.focused, true);

    // Ctrl+Shift+V prevents default and reads clipboard once
    ws.sent.length = 0;
    clipText = "pwd";
    const ctrlShiftV = term.triggerKey({ key: "V", ctrlKey: true, shiftKey: true });
    assert.equal(ctrlShiftV.allow, false);
    assert.equal(ctrlShiftV.event.defaultPrevented, true);
    await new Promise(setImmediate);
    const inputs2 = ws.sent.filter((m) => m.type === "input").map((m) => m.data).join("");
    assert.equal(inputs2, "\x1b[200~pwd\x1b[201~");

    // Empty clipboard flashes notice and restores connected status
    ws.sent.length = 0;
    clipText = "";
    await h.nodes["terminal-paste"].fire("click");
    assert.equal(ws.sent.filter((m) => m.type === "input").length, 0);
    assert(h.nodes["terminal-status"].textContent.includes("비어"));
    h.runTimers();
    assert.equal(h.nodes["terminal-status"].textContent, "연결됨");
    assert.equal(h.nodes["terminal-status"].dataset.state, "connected");
  }

  // 2. Clipboard permission denied / unavailable opens inline paste bar and clears sensitive text
  {
    const h = createHarness({
      htmlPath,
      terminalScriptPath,
      clipboard: { readText: async () => { throw new Error("NotAllowedError"); } },
    });
    const ws = await h.openAndReady();
    await h.nodes["terminal-paste"].fire("click");
    assert.equal(h.nodes["terminal-paste-bar"].hidden, false);
    assert.equal(h.doc.activeElement, h.nodes["terminal-paste-input"]);

    // Escape closes and clears value
    h.nodes["terminal-paste-input"].value = "secret-token";
    await h.nodes["terminal-paste-input"].fire("keydown", { key: "Escape" });
    assert.equal(h.nodes["terminal-paste-bar"].hidden, true);
    assert.equal(h.nodes["terminal-paste-input"].value, "");
    assert.equal(ws.sent.filter((m) => m.type === "input").length, 0);

    // Reopen and send via Ctrl+Enter
    await h.nodes["terminal-paste"].fire("click");
    h.nodes["terminal-paste-input"].value = "line1\nline2";
    await h.nodes["terminal-paste-input"].fire("keydown", { key: "Enter", ctrlKey: true });
    assert.equal(h.nodes["terminal-paste-bar"].hidden, true);
    assert.equal(h.nodes["terminal-paste-input"].value, "");
    const inputs = ws.sent.filter((m) => m.type === "input").map((m) => m.data).join("");
    assert.equal(inputs, "line1\rline2");

    // Socket exit disables paste button and hides bar
    await h.nodes["terminal-paste"].fire("click");
    h.nodes["terminal-paste-input"].value = "leftover";
    ws.receive({ type: "exit", code: 0 });
    assert.equal(h.nodes["terminal-paste"].disabled, true);
    assert.equal(h.nodes["terminal-paste-bar"].hidden, true);
    assert.equal(h.nodes["terminal-paste-input"].value, "");
  }

  // 3. Large multibyte paste is split into <=4096 UTF-8 byte chunks without breaking code points, and >256 KiB is rejected
  {
    const h = createHarness({
      htmlPath,
      terminalScriptPath,
      clipboard: null,
      bracketedPaste: true,
    });
    const ws = await h.openAndReady();

    // Unavailable clipboard opens fallback bar
    await h.nodes["terminal-paste"].fire("click");
    assert.equal(h.nodes["terminal-paste-bar"].hidden, false);

    // 20 KiB+ string with Korean (3 bytes) and emoji surrogate pairs (4 bytes)
    const unit = "한글😀ab"; // 3+3+4+2 = 12 UTF-8 bytes
    const big = unit.repeat(2000); // 24,000 UTF-8 bytes (> 16 KiB server frame limit)
    h.nodes["terminal-paste-input"].value = big;
    await h.nodes["terminal-paste-send"].fire("click");
    const frames = ws.sent.filter((m) => m.type === "input");
    assert(frames.length >= 6, `expected chunked frames, got ${frames.length}`);
    const enc = new TextEncoder();
    for (const frame of frames) {
      assert(enc.encode(frame.data).length <= 4096, "each input frame must stay <= 4096 UTF-8 bytes");
      assert(!/[\uD800-\uDBFF]$|^[\uDC00-\uDFFF]/.test(frame.data), "chunks must never split surrogate pairs");
    }
    assert.equal(frames.map((m) => m.data).join(""), `\x1b[200~${big}\x1b[201~`);

    // Oversized paste (> 256 KiB) is rejected cleanly
    ws.sent.length = 0;
    const tooBig = "a".repeat(262145);
    assert.equal(h.panel.paste(tooBig), false);
    assert.equal(ws.sent.filter((m) => m.type === "input").length, 0);
    assert.equal(h.nodes["terminal-status"].dataset.state, "error");
    assert(h.nodes["terminal-status"].textContent.includes("256 KiB"));
  }

  // 4. Fallback mode (without xterm) supports viewport paste event
  {
    const h = createHarness({ htmlPath, terminalScriptPath, withXterm: false });
    const ws = await h.openAndReady();
    const ev = await h.nodes["terminal-viewport"].fire("paste", {
      clipboardData: { getData: (t) => (t === "text/plain" ? "echo fallback\n" : "") },
    });
    assert.equal(ev.defaultPrevented, true);
    const inputs = ws.sent.filter((m) => m.type === "input").map((m) => m.data).join("");
    assert.equal(inputs, "echo fallback\r");
  }

  // 5. Copy shortcuts: Ctrl+Shift+C / Meta+C / Ctrl+Insert copy, Ctrl+C copies only with a selection
  {
    const clipboard = writableClipboard();
    const h = createHarness({ htmlPath, terminalScriptPath, clipboard, lines: ["hello world", "user@host:~$ "] });
    const ws = await h.openAndReady();
    const term = h.getTerm();
    assert.equal(term.opts.rightClickSelectsWord, false, "right click must keep the current selection");
    assert.equal(term.opts.macOptionClickForcesSelection, true);

    // No selection: Ctrl+C still interrupts (passes to xterm), Ctrl+Shift+C is swallowed with a notice
    assert.equal(term.triggerKey({ key: "c", ctrlKey: true }).allow, true);
    const emptyCopy = term.triggerKey({ key: "C", ctrlKey: true, shiftKey: true });
    assert.equal(emptyCopy.allow, false);
    assert.equal(emptyCopy.event.defaultPrevented, true);
    await flush();
    assert.equal(clipboard.writes.length, 0);
    assert(h.nodes["terminal-status"].textContent.includes("선택 영역이 없습니다"));

    // Mouse selection then copy shortcuts keep the selection
    term.select(0, 0, 5);
    for (const ev of [
      { key: "C", ctrlKey: true, shiftKey: true },
      { key: "c", metaKey: true },
      { key: "Insert", ctrlKey: true },
    ]) {
      const result = term.triggerKey(ev);
      assert.equal(result.allow, false);
      assert.equal(result.event.defaultPrevented, true);
      await flush();
    }
    assert.deepEqual(clipboard.writes, ["hello", "hello", "hello"]);
    assert.equal(term.hasSelection(), true);
    assert.equal(h.nodes["terminal-status"].dataset.state, "copied");
    assert(h.nodes["terminal-status"].textContent.includes("1줄 · 5자"));

    // Ctrl+C with a selection copies and clears the selection instead of sending ^C
    const ctrlC = term.triggerKey({ key: "c", ctrlKey: true });
    assert.equal(ctrlC.allow, false);
    assert.equal(ctrlC.event.defaultPrevented, true);
    await flush();
    assert.equal(clipboard.writes.length, 4);
    assert.equal(term.hasSelection(), false);
    // After the selection is gone Ctrl+C interrupts again
    assert.equal(term.triggerKey({ key: "c", ctrlKey: true }).allow, true);
    assert.equal(ws.sent.filter((m) => m.type === "input").length, 0, "copy never sends terminal input");
    h.runTimers();
    assert.equal(h.nodes["terminal-status"].textContent, "연결됨");

    // Copy limit: more than 1 MiB is rejected without touching the clipboard
    term.select(0, 0, 5);
    term.selectionOverride = "a".repeat(1048577);
    term.triggerKey({ key: "C", ctrlKey: true, shiftKey: true });
    await flush();
    assert.equal(clipboard.writes.length, 4);
    assert.equal(h.nodes["terminal-status"].dataset.state, "error");
    assert(h.nodes["terminal-status"].textContent.includes("1 MiB"));
  }

  // 6. Clipboard write fallbacks: execCommand, then a read-only copy bar that is cleared on close
  {
    const execCalls = [];
    let execResult = true;
    const clipboard = writableClipboard({ fail: true });
    const h = createHarness({
      htmlPath,
      terminalScriptPath,
      clipboard,
      execCommand: (cmd) => { execCalls.push(cmd); return execResult; },
      lines: ["secret-token-value", "user@host:~$ "],
    });
    await h.openAndReady();
    const term = h.getTerm();
    term.select(0, 0, 18);

    await h.panel.copy();
    assert.deepEqual(execCalls, ["copy"]);
    assert.equal(h.findChild("terminal-copy-scratch"), null, "scratch textarea is removed");
    assert.equal(h.nodes["terminal-status"].dataset.state, "copied");
    assert.equal(term.focused, true);

    execResult = false;
    await h.panel.copy();
    const bar = h.findChild("terminal-copy-bar");
    assert(bar, "copy bar is created");
    assert.equal(bar.hidden, false);
    const area = bar.children[0];
    assert.equal(area.value, "secret-token-value");
    assert.equal(area.readOnly, true);
    assert.equal(area.selected, true);
    assert.equal(h.doc.activeElement, area);
    await area.fire("keydown", { key: "Escape" });
    assert.equal(bar.hidden, true);
    assert.equal(area.value, "", "copy bar clears copied text when closed");

    // Native copy from the bar clears it after the copy completes
    await h.panel.copy();
    assert.equal(bar.hidden, false);
    await area.fire("copy");
    assert.equal(area.value, "secret-token-value", "value stays until the native copy finishes");
    h.runTimers();
    assert.equal(bar.hidden, true);
    assert.equal(area.value, "");

    // Closing the terminal also clears a pending copy bar
    await h.panel.copy();
    assert.equal(bar.hidden, false);
    h.panel.close(false);
    assert.equal(bar.hidden, true);
    assert.equal(area.value, "");
  }

  // 7. Keyboard selection mode: movement, range, copy, select all, input suppression, scrolling
  {
    const clipboard = writableClipboard();
    const h = createHarness({
      htmlPath,
      terminalScriptPath,
      clipboard,
      lines: ["user@host:~$ ls", "alpha beta", "gamma", "user@host:~$ "],
    });
    const ws = await h.openAndReady();
    const term = h.getTerm();
    const status = h.nodes["terminal-status"];
    const drawer = h.nodes["terminal-drawer"];

    const toggle = term.triggerKey({ key: " ", code: "Space", ctrlKey: true, shiftKey: true });
    assert.equal(toggle.allow, false);
    assert.equal(toggle.event.defaultPrevented, true);
    assert.equal(drawer.dataset.selecting, "true");
    assert.equal(status.dataset.state, "select");
    assert(status.textContent.includes("선택 모드"));
    assert.deepEqual(term.selectCalls.at(-1), [13, 3, 1], "mode starts at the terminal cursor");

    // Keys and xterm data never reach the shell while selecting
    const typed = term.triggerKey({ key: "x" });
    assert.equal(typed.allow, false);
    assert.equal(typed.event.defaultPrevented, true);
    assert.equal(term.triggerKey({ key: "x", type: "keypress" }).allow, false);
    term.emitData("x");
    assert.equal(ws.sent.filter((m) => m.type === "input").length, 0);

    // Enter without a range keeps the mode and explains how to select
    term.triggerKey({ key: "Enter" });
    await flush();
    assert.equal(clipboard.writes.length, 0);
    assert.equal(drawer.dataset.selecting, "true");
    assert(status.textContent.includes("범위를 먼저"));
    h.runTimers();
    assert.equal(status.dataset.state, "select");

    term.triggerKey({ key: "ArrowUp" });
    term.triggerKey({ key: "ArrowUp" });
    term.triggerKey({ key: "Home" });
    assert.deepEqual(term.selectCalls.at(-1), [0, 1, 1]);
    term.triggerKey({ key: "End", shiftKey: true });
    assert.equal(term.getSelection(), "alpha beta");
    term.triggerKey({ key: "ArrowDown", shiftKey: true });
    assert.equal(term.getSelection(), "alpha beta\ngamma");
    term.triggerKey({ key: "Enter" });
    await flush();
    assert.deepEqual(clipboard.writes, ["alpha beta\ngamma"]);
    assert.equal(drawer.dataset.selecting, undefined);
    assert.equal(term.hasSelection(), false);
    assert.equal(status.dataset.state, "copied");
    h.runTimers();
    assert.equal(status.textContent, "연결됨");

    // Space anchors a range; plain movement extends it; "y" copies
    term.triggerKey({ key: " ", code: "Space", ctrlKey: true, shiftKey: true });
    term.triggerKey({ key: "Home", ctrlKey: true });
    assert.deepEqual(term.selectCalls.at(-1), [0, 0, 1]);
    term.triggerKey({ key: " " });
    for (let i = 0; i < 3; i += 1) term.triggerKey({ key: "ArrowRight" });
    assert.equal(term.getSelection(), "user");
    term.triggerKey({ key: "y" });
    await flush();
    assert.equal(clipboard.writes.at(-1), "user");

    // Ctrl+A selects the whole buffer; Esc leaves the mode and clears the selection
    term.triggerKey({ key: " ", code: "Space", ctrlKey: true, shiftKey: true });
    term.triggerKey({ key: "a", ctrlKey: true });
    assert.equal(term.getSelection(), "user@host:~$ ls\nalpha beta\ngamma\nuser@host:~$");
    term.triggerKey({ key: "Escape" });
    assert.equal(drawer.dataset.selecting, undefined);
    assert.equal(term.hasSelection(), false);
    assert.equal(term.triggerKey({ key: "x" }).allow, true, "normal input resumes after leaving the mode");

    // Entering with a mouse selection starts from that range
    term.select(0, 1, 5);
    term.triggerKey({ key: " ", code: "Space", ctrlKey: true, shiftKey: true });
    assert.equal(term.getSelection(), "alpha");
    term.triggerKey({ key: "c", ctrlKey: true });
    await flush();
    assert.equal(clipboard.writes.at(-1), "alpha");
    assert.equal(drawer.dataset.selecting, undefined);

    // Pasting leaves the mode before sending input
    term.triggerKey({ key: " ", code: "Space", ctrlKey: true, shiftKey: true });
    assert.equal(h.panel.paste("pwd"), true);
    assert.equal(drawer.dataset.selecting, undefined);
    assert.equal(h.inputs(ws), "pwd");
  }

  // 7a. Shift+arrow/Home/End in normal input starts a selection instead of sending ESC[1;2X
  {
    const clipboard = writableClipboard();
    const h = createHarness({
      htmlPath,
      terminalScriptPath,
      clipboard,
      lines: ["user@host:~$ ls", "alpha beta", "gamma", "user@host:~$ "],
    });
    const ws = await h.openAndReady();
    const term = h.getTerm();
    const drawer = h.nodes["terminal-drawer"];

    // Shift+ArrowLeft anchors at the terminal cursor (13,3) and extends one cell left
    const left = term.triggerKey({ key: "ArrowLeft", shiftKey: true });
    assert.equal(left.allow, false, "Shift+ArrowLeft must not reach xterm/the shell");
    assert.equal(left.event.defaultPrevented, true);
    assert.equal(drawer.dataset.selecting, "true");
    assert.deepEqual(term.selectCalls.at(-1), [12, 3, 2]);
    assert.equal(term.hasSelection(), true);
    for (let i = 0; i < 3; i += 1) term.triggerKey({ key: "ArrowLeft", shiftKey: true });
    assert.equal(term.getSelection(), ":~$");
    term.triggerKey({ key: "ArrowUp", shiftKey: true });
    term.triggerKey({ key: "ArrowUp", shiftKey: true });
    assert.equal(term.getSelection(), "a\ngamma\nuser@host:~$");
    term.emitData("\x1b[1;2D");
    assert.equal(ws.sent.filter((m) => m.type === "input").length, 0, "no input while selecting");
    term.triggerKey({ key: "Enter" });
    await flush();
    assert.equal(clipboard.writes.at(-1), "a\ngamma\nuser@host:~$");
    assert.equal(drawer.dataset.selecting, undefined);

    // Shift+Home selects to the line start; Esc exits without copying
    const home = term.triggerKey({ key: "Home", shiftKey: true });
    assert.equal(home.allow, false);
    assert.equal(term.getSelection(), "user@host:~$");
    term.triggerKey({ key: "Escape" });
    assert.equal(term.hasSelection(), false);

    // Each Shift+arrow direction is consumed; none of them echo letters to the shell
    for (const key of ["ArrowRight", "ArrowDown", "ArrowUp", "End"]) {
      assert.equal(term.triggerKey({ key, shiftKey: true }).allow, false, key);
      assert.equal(drawer.dataset.selecting, "true", key);
      term.triggerKey({ key: "Escape" });
    }
    assert.equal(ws.sent.filter((m) => m.type === "input").length, 0);

    // A mouse selection is extended from its end
    term.select(0, 1, 5);
    term.triggerKey({ key: "ArrowRight", shiftKey: true });
    assert.equal(term.getSelection(), "alpha");
    term.triggerKey({ key: "End", shiftKey: true });
    assert.equal(term.getSelection(), "alpha beta");
    term.triggerKey({ key: "Escape" });

    // Unchanged: plain arrows, Ctrl/Alt+Shift+arrows and Shift+PageUp/PageDown still go to xterm
    assert.equal(term.triggerKey({ key: "ArrowLeft" }).allow, true);
    assert.equal(term.triggerKey({ key: "ArrowLeft", shiftKey: true, ctrlKey: true }).allow, true);
    assert.equal(term.triggerKey({ key: "ArrowLeft", shiftKey: true, altKey: true }).allow, true);
    assert.equal(term.triggerKey({ key: "PageUp", shiftKey: true }).allow, true);
    assert.equal(term.triggerKey({ key: "PageDown", shiftKey: true }).allow, true);
    assert.equal(term.triggerKey({ key: "ArrowLeft", shiftKey: true, type: "keyup" }).allow, true);
    assert.equal(drawer.dataset.selecting, undefined);
  }

  // 7b. Selection mode scrolls the viewport to keep the cursor visible
  {
    const many = Array.from({ length: 40 }, (_, i) => `line ${i}`);
    const h = createHarness({ htmlPath, terminalScriptPath, clipboard: writableClipboard(), lines: many });
    await h.openAndReady();
    const term = h.getTerm();
    term.triggerKey({ key: " ", code: "Space", ctrlKey: true, shiftKey: true });
    assert.deepEqual(term.selectCalls.at(-1), [7, 39, 1]);
    term.triggerKey({ key: "Home", ctrlKey: true });
    assert.deepEqual(term.scrolledTo, [0]);
    term.triggerKey({ key: "PageDown" });
    assert.deepEqual(term.selectCalls.at(-1), [0, 23, 1]);
    term.triggerKey({ key: "End", ctrlKey: true });
    assert.deepEqual(term.selectCalls.at(-1), [6, 39, 1]);
    assert.equal(term.scrolledTo.at(-1), 16);
    h.panel.close(false);
    assert.equal(h.nodes["terminal-drawer"].dataset.selecting, undefined, "closing ends the selection mode");
  }

  // 8. Right-click context menu: actions, enable state, keyboard navigation, dismissal
  {
    const clipboard = writableClipboard({ readText: async () => "whoami" });
    const h = createHarness({ htmlPath, terminalScriptPath, clipboard, lines: ["hello world", "user@host:~$ "] });
    const ws = await h.openAndReady();
    const term = h.getTerm();
    const viewport = h.nodes["terminal-viewport"];

    // Shift+right-click keeps the native browser menu
    const native = await viewport.fire("contextmenu", { clientX: 100, clientY: 120, shiftKey: true });
    assert.equal(native.defaultPrevented, false);
    assert.equal(h.menuRoot(), null);

    const ev = await viewport.fire("contextmenu", { clientX: 100, clientY: 120 });
    assert.equal(ev.defaultPrevented, true);
    const root = h.menuRoot();
    assert(root, "menu is created");
    assert.equal(root.hidden, false);
    assert.equal(root.getAttribute("role"), "menu");
    assert.equal(root.style.left, "100px");
    assert.equal(root.style.top, "120px");
    assert.equal(h.menuItem("copy").disabled, true, "copy disabled without selection");
    assert.equal(h.menuItem("clear-selection").disabled, true);
    assert.equal(h.menuItem("paste").disabled, false);
    assert.equal(h.menuItem("copy").getAttribute("role"), "menuitem");
    assert.equal(h.doc.activeElement, h.menuItem("paste"), "first enabled item is focused");
    assert.equal(h.doc.listenerCount("pointerdown"), 1);

    // Arrow keys move among enabled items and wrap; Escape closes and refocuses xterm
    await root.fire("keydown", { key: "ArrowDown" });
    assert.equal(h.doc.activeElement, h.menuItem("select-all"));
    await root.fire("keydown", { key: "ArrowUp" });
    await root.fire("keydown", { key: "ArrowUp" });
    assert.equal(h.doc.activeElement, h.menuItem("select-mode"), "wraps to the last enabled item");
    term.focused = false;
    await root.fire("keydown", { key: "Escape" });
    assert.equal(root.hidden, true);
    assert.equal(term.focused, true);
    assert.equal(h.doc.listenerCount("pointerdown"), 0, "outside listener removed on close");

    // Paste item reads the clipboard and sends it
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    await h.menuItem("paste").fire("click");
    await flush();
    assert.equal(root.hidden, true);
    assert.equal(h.inputs(ws), "whoami");

    // Copy item with a selection, triggered from the keyboard
    term.select(6, 0, 5);
    await viewport.fire("contextmenu", { clientX: 1000, clientY: 700 });
    assert.equal(root.style.left, "636px", "menu is clamped inside the window");
    assert.equal(root.style.top, "436px");
    assert.equal(h.menuItem("copy").disabled, false);
    assert.equal(h.doc.activeElement, h.menuItem("copy"));
    await root.fire("keydown", { key: "Enter" });
    await flush();
    assert.equal(root.hidden, true);
    assert.deepEqual(clipboard.writes, ["world"]);
    assert.equal(term.hasSelection(), true, "menu copy keeps the selection");

    // Clear selection item
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    await h.menuItem("clear-selection").fire("click");
    assert.equal(term.hasSelection(), false);

    // Select all item
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    await h.menuItem("select-all").fire("click");
    assert.equal(term.selectAllCalls, 1);

    // Keyboard selection item toggles the mode and relabels itself
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    assert.equal(h.menuItem("select-mode").children[0].textContent, "키보드로 선택");
    await h.menuItem("select-mode").fire("click");
    assert.equal(h.nodes["terminal-drawer"].dataset.selecting, "true");
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    assert.equal(h.menuItem("select-mode").children[0].textContent, "선택 모드 끝내기");
    await h.menuItem("select-mode").fire("click");
    assert.equal(h.nodes["terminal-drawer"].dataset.selecting, undefined);

    // Outside pointerdown and window resize dismiss the menu; clicks inside do not
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    h.doc.fire("pointerdown", { target: h.menuItem("paste") });
    assert.equal(root.hidden, false);
    h.doc.fire("pointerdown", { target: viewport });
    assert.equal(root.hidden, true);
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    h.fireWindow("resize");
    assert.equal(root.hidden, true, "window resize dismisses the menu");
    await viewport.fire("contextmenu", { clientX: 10, clientY: 10 });
    h.panel.close(false);
    assert.equal(root.hidden, true, "closing the terminal hides the menu");
    assert.equal(h.doc.listenerCount("pointerdown"), 0);
  }

  // 9. Shift+F10 opens the menu from the keyboard; disconnected sessions disable paste
  {
    const h = createHarness({ htmlPath, terminalScriptPath, clipboard: writableClipboard() });
    const ws = await h.openAndReady();
    const term = h.getTerm();
    const result = term.triggerKey({ key: "F10", shiftKey: true });
    assert.equal(result.allow, false);
    assert.equal(result.event.defaultPrevented, true);
    const root = h.menuRoot();
    assert.equal(root.hidden, false);
    assert.equal(root.style.left, "24px");
    await root.fire("keydown", { key: "Tab" });
    assert.equal(root.hidden, true);

    ws.receive({ type: "exit", code: 0 });
    await h.nodes["terminal-viewport"].fire("contextmenu", { clientX: 10, clientY: 10 });
    assert.equal(h.menuItem("paste").disabled, true);
    assert.equal(h.menuItem("select-all").disabled, false, "scrollback stays selectable after exit");
  }

  // 10. Without xterm the native context menu is untouched
  {
    const h = createHarness({ htmlPath, terminalScriptPath, withXterm: false });
    await h.openAndReady();
    const ev = await h.nodes["terminal-viewport"].fire("contextmenu", { clientX: 5, clientY: 5 });
    assert.equal(ev.defaultPrevented, false);
    assert.equal(h.menuRoot(), null);
  }

  console.log(`Terminal UI paste/copy tests passed (${path.basename(htmlPath)})`);
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
