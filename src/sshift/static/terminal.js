"use strict";
(() => {
  const L = (en, ko) => (typeof window !== "undefined" && window.SSHIFTI18n) ? window.SSHIFTI18n.tr(en, ko) : ko;
  const INPUT_CHUNK_BYTES = 4096;
  const MAX_PASTE_BYTES = 262144;
  const MAX_INPUT_BYTES = MAX_PASTE_BYTES + 16;
  const MAX_COPY_BYTES = 1048576;
  const SELECT_HINT = "선택 모드 · 이동키 · Shift+이동/Space 범위 · Enter 복사 · Esc 종료";
  const MOVE_KEYS = new Set([
    "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End", "PageUp", "PageDown",
  ]);
  // Shift+these start a keyboard selection from normal input; Shift+PageUp/PageDown stay
  // with xterm, which scrolls the viewport for them.
  const SHIFT_SELECT_KEYS = new Set(["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"]);
  const MODIFIER_KEYS = new Set(["Shift", "Control", "Alt", "Meta", "AltGraph", "CapsLock"]);

  function detectMac() {
    if (typeof navigator === "undefined" || !navigator) return false;
    const platform = navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || "";
    return /mac|iphone|ipad|ipod/i.test(String(platform));
  }

  function comparePos(a, b) {
    return a.y === b.y ? a.x - b.x : a.y - b.y;
  }

  function codePointUtf8Bytes(codePoint) {
    if (codePoint <= 0x7f) return 1;
    if (codePoint <= 0x7ff) return 2;
    if (codePoint <= 0xffff) return 3;
    return 4;
  }

  function utf8ByteLength(text) {
    let total = 0;
    for (const ch of text) {
      total += codePointUtf8Bytes(ch.codePointAt(0));
    }
    return total;
  }

  function splitUtf8Chunks(text, maxBytes) {
    if (utf8ByteLength(text) <= maxBytes) return [text];
    const chunks = [];
    let current = "";
    let currentBytes = 0;
    for (const ch of text) {
      const chBytes = codePointUtf8Bytes(ch.codePointAt(0));
      if (currentBytes + chBytes > maxBytes && current) {
        chunks.push(current);
        current = ch;
        currentBytes = chBytes;
      } else {
        current += ch;
        currentBytes += chBytes;
      }
    }
    if (current) chunks.push(current);
    return chunks;
  }

  function attach(options) {
    const drawer = document.getElementById("terminal-drawer");
    const titleEl = document.getElementById("terminal-title");
    const statusEl = document.getElementById("terminal-status");
    const viewport = document.getElementById("terminal-viewport");
    const pasteBtn = document.getElementById("terminal-paste");
    const pasteBar = document.getElementById("terminal-paste-bar");
    const pasteInput = document.getElementById("terminal-paste-input");
    const pasteSendBtn = document.getElementById("terminal-paste-send");
    const pasteCancelBtn = document.getElementById("terminal-paste-cancel");
    const closeBtn = document.getElementById("terminal-close");
    const reconnectBtn = document.getElementById("terminal-reconnect");
    if (!drawer || !viewport) {
      return { open() {}, close() {}, isOpen: () => false, paste: () => false, copy: async () => false };
    }

    let socket = null;
    let term = null;
    let fitAddon = null;
    let resizeObserver = null;
    let windowResizeBound = false;
    let rafId = null;
    let statusTimer = null;
    let baseStatusText = "";
    let baseStatusState = "idle";
    let lastCols = 0;
    let lastRows = 0;
    let sessionId = null;
    let activeSiteId = null;
    let opened = false;
    let ready = false;
    let generation = 0;
    // Keyboard selection mode: buffer coordinates of the anchor (range start) and cursor.
    let selection = null;
    let menu = null;
    let menuOpen = false;
    let copyBar = null;
    const isMac = detectMac();

    function clearStatusTimer() {
      if (statusTimer !== null) {
        clearTimeout(statusTimer);
        statusTimer = null;
      }
    }

    function renderStatus() {
      if (!statusEl) return;
      if (selection) {
        const extra = baseStatusState !== "connected" && baseStatusText ? ` · ${baseStatusText}` : "";
        statusEl.textContent = SELECT_HINT + extra;
        statusEl.dataset.state = "select";
      } else {
        statusEl.textContent = baseStatusText;
        statusEl.dataset.state = baseStatusState;
      }
    }

    function setStatus(text, state = "idle") {
      clearStatusTimer();
      baseStatusText = text;
      baseStatusState = state;
      renderStatus();
    }

    function flashStatus(text, state = "pending") {
      clearStatusTimer();
      if (statusEl) {
        statusEl.textContent = text;
        statusEl.dataset.state = state;
      }
      if (typeof setTimeout === "function") {
        statusTimer = setTimeout(() => {
          statusTimer = null;
          renderStatus();
        }, 2500);
      }
    }

    function focusTerm() {
      if (term && typeof term.focus === "function") term.focus();
    }

    function canPasteNow() {
      return Boolean(opened && ready && socket && socket.readyState === 1);
    }

    // ---- Copy -------------------------------------------------------------

    function currentSelectionText() {
      if (!term || typeof term.hasSelection !== "function" || !term.hasSelection()) return "";
      const text = typeof term.getSelection === "function" ? term.getSelection() : "";
      return typeof text === "string" ? text : "";
    }

    function notifyCopied(text) {
      const lines = text.split("\n").length;
      const chars = [...text].length;
      flashStatus(`복사했습니다 (${lines}줄 · ${chars}자)`, "copied");
    }

    function execCopy(text) {
      if (typeof document.execCommand !== "function" || typeof document.createElement !== "function") {
        return false;
      }
      const scratch = document.createElement("textarea");
      scratch.className = "terminal-copy-scratch";
      scratch.setAttribute("readonly", "");
      scratch.setAttribute("aria-hidden", "true");
      scratch.tabIndex = -1;
      scratch.value = text;
      drawer.append(scratch);
      let copied = false;
      try {
        if (typeof scratch.focus === "function") scratch.focus();
        if (typeof scratch.select === "function") scratch.select();
        copied = document.execCommand("copy") === true;
      } catch {
        copied = false;
      }
      scratch.value = "";
      if (typeof scratch.remove === "function") scratch.remove();
      focusTerm();
      return copied;
    }

    function ensureCopyBar() {
      if (copyBar) return copyBar;
      if (typeof document.createElement !== "function") return null;
      const root = document.createElement("div");
      root.className = "terminal-copy-bar";
      root.hidden = true;
      const textarea = document.createElement("textarea");
      textarea.rows = 2;
      textarea.readOnly = true;
      textarea.spellcheck = false;
      textarea.setAttribute("aria-label", "복사할 터미널 텍스트");
      const actions = document.createElement("div");
      actions.className = "terminal-paste-actions";
      const closeCopyBtn = document.createElement("button");
      closeCopyBtn.type = "button";
      closeCopyBtn.className = "terminal-copy-close";
      closeCopyBtn.textContent = "닫기";
      actions.append(closeCopyBtn);
      root.append(textarea, actions);
      if (typeof drawer.insertBefore === "function") {
        drawer.insertBefore(root, viewport);
      } else {
        drawer.append(root);
      }
      closeCopyBtn.addEventListener("click", () => hideCopyBar(true));
      textarea.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
          if (typeof event.preventDefault === "function") event.preventDefault();
          hideCopyBar(true);
        }
      });
      textarea.addEventListener("copy", () => {
        // Let the native copy finish before clearing the sensitive text.
        if (typeof setTimeout === "function") {
          setTimeout(() => {
            if (copyBar && !copyBar.root.hidden) {
              hideCopyBar(true);
              flashStatus("복사했습니다.", "copied");
            }
          }, 0);
        }
      });
      copyBar = { root, textarea };
      return copyBar;
    }

    function showCopyBar(text) {
      const bar = ensureCopyBar();
      if (!bar) {
        flashStatus("클립보드에 복사할 수 없습니다.", "error");
        return false;
      }
      bar.textarea.value = text;
      bar.root.hidden = false;
      if (opened) scheduleSync(false);
      if (typeof bar.textarea.focus === "function") bar.textarea.focus();
      if (typeof bar.textarea.select === "function") bar.textarea.select();
      const shortcut = isMac ? "⌘C" : "Ctrl+C";
      flashStatus(`자동 복사가 차단되었습니다. 아래 선택된 텍스트를 ${shortcut}로 복사하세요.`, "pending");
      return true;
    }

    function hideCopyBar(restoreFocus = false) {
      if (!copyBar) return;
      const wasOpen = !copyBar.root.hidden;
      copyBar.textarea.value = "";
      copyBar.root.hidden = true;
      if (wasOpen && opened) scheduleSync(false);
      if (restoreFocus) focusTerm();
    }

    async function copyText(text) {
      if (typeof text !== "string" || !text) {
        flashStatus("복사할 선택 영역이 없습니다.", "pending");
        return false;
      }
      if (utf8ByteLength(text) > MAX_COPY_BYTES) {
        flashStatus("복사 크기는 최대 1 MiB입니다.", "error");
        return false;
      }
      const currentGen = generation;
      const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : null;
      if (clipboard && typeof clipboard.writeText === "function") {
        try {
          await clipboard.writeText(text);
          if (currentGen === generation) notifyCopied(text);
          return true;
        } catch {
          if (currentGen !== generation) return false;
        }
      }
      if (execCopy(text)) {
        notifyCopied(text);
        return true;
      }
      if (!opened) return false;
      showCopyBar(text);
      return false;
    }

    function copySelection(clearAfter = false) {
      const text = currentSelectionText();
      if (!text) {
        flashStatus("복사할 선택 영역이 없습니다.", "pending");
        return Promise.resolve(false);
      }
      if (clearAfter && term && typeof term.clearSelection === "function") term.clearSelection();
      return copyText(text);
    }

    // ---- Keyboard selection mode -----------------------------------------

    function activeBuffer() {
      return term && term.buffer ? term.buffer.active || null : null;
    }

    function termCols() {
      return Math.max(1, Number(term?.cols) || 80);
    }

    function bufferLength() {
      return Math.max(1, Number(activeBuffer()?.length) || Number(term?.rows) || 1);
    }

    function getLine(y) {
      const buffer = activeBuffer();
      return buffer && typeof buffer.getLine === "function" ? buffer.getLine(y) : null;
    }

    function cellWidth(x, y) {
      const line = getLine(y);
      const cell = line && typeof line.getCell === "function" ? line.getCell(x) : null;
      if (!cell || typeof cell.getWidth !== "function") return 1;
      return cell.getWidth();
    }

    function lineEndX(y) {
      const line = getLine(y);
      if (!line) return 0;
      if (typeof line.getCell === "function") {
        for (let x = termCols() - 1; x >= 0; x -= 1) {
          const cell = line.getCell(x);
          const chars = cell && typeof cell.getChars === "function" ? cell.getChars() : "";
          if (chars && chars !== " ") return x;
        }
        return 0;
      }
      if (typeof line.translateToString === "function") {
        return Math.max(0, Math.min(termCols() - 1, line.translateToString(true).length - 1));
      }
      return 0;
    }

    function snapToCell(pos) {
      let { x } = pos;
      while (x > 0 && cellWidth(x, pos.y) === 0) x -= 1;
      return { x, y: pos.y };
    }

    function clampPos(pos) {
      const y = Math.min(bufferLength() - 1, Math.max(0, Math.trunc(Number(pos.y) || 0)));
      const x = Math.min(termCols() - 1, Math.max(0, Math.trunc(Number(pos.x) || 0)));
      return snapToCell({ x, y });
    }

    function movedCursor(cursor, key, ctrl) {
      const cols = termCols();
      const last = bufferLength() - 1;
      const page = Math.max(1, (Number(term?.rows) || 24) - 1);
      let { x, y } = cursor;
      switch (key) {
        case "ArrowLeft":
          if (x > 0) {
            x -= 1;
          } else if (y > 0) {
            y -= 1;
            x = cols - 1;
          }
          return snapToCell({ x, y });
        case "ArrowRight": {
          const width = Math.max(1, cellWidth(x, y));
          x += width;
          if (x >= cols) {
            if (y < last) {
              y += 1;
              x = 0;
            } else {
              x = cols - 1;
            }
          }
          return snapToCell({ x, y });
        }
        case "ArrowUp":
          return clampPos({ x, y: y - 1 });
        case "ArrowDown":
          return clampPos({ x, y: y + 1 });
        case "Home":
          return ctrl ? { x: 0, y: 0 } : { x: 0, y };
        case "End":
          return ctrl ? { x: lineEndX(last), y: last } : { x: lineEndX(y), y };
        case "PageUp":
          return clampPos({ x, y: y - page });
        case "PageDown":
          return clampPos({ x, y: y + page });
        default:
          return null;
      }
    }

    function ensureVisible(y) {
      const buffer = activeBuffer();
      if (!buffer || !term || typeof term.scrollToLine !== "function") return;
      const top = Number(buffer.viewportY) || 0;
      const rows = Number(term.rows) || 24;
      if (y < top) {
        term.scrollToLine(y);
      } else if (y >= top + rows) {
        term.scrollToLine(y - rows + 1);
      }
    }

    function renderSelection() {
      if (!term || !selection || typeof term.select !== "function") return;
      const cursor = selection.cursor;
      const anchor = selection.anchor || cursor;
      const [start, end] = comparePos(anchor, cursor) <= 0 ? [anchor, cursor] : [cursor, anchor];
      const length = (end.y - start.y) * termCols() + (end.x - start.x) + Math.max(1, cellWidth(end.x, end.y));
      term.select(start.x, start.y, length);
      ensureVisible(cursor.y);
    }

    function enterSelection() {
      if (!term || typeof term.select !== "function") return false;
      hideMenu(false);
      const position = typeof term.getSelectionPosition === "function" && currentSelectionText()
        ? term.getSelectionPosition()
        : null;
      if (position && position.start && position.end) {
        const start = clampPos(position.start);
        let end = { x: Number(position.end.x) - 1, y: Number(position.end.y) };
        if (end.x < 0) end = { x: termCols() - 1, y: end.y - 1 };
        end = clampPos(end);
        if (comparePos(end, start) < 0) end = start;
        selection = { anchor: start, cursor: end };
      } else {
        const buffer = activeBuffer();
        const y = (Number(buffer?.baseY) || 0) + (Number(buffer?.cursorY) || 0);
        selection = { anchor: null, cursor: clampPos({ x: Number(buffer?.cursorX) || 0, y }) };
      }
      drawer.dataset.selecting = "true";
      renderSelection();
      renderStatus();
      focusTerm();
      return true;
    }

    function exitSelection(clear = true) {
      if (!selection) return;
      selection = null;
      delete drawer.dataset.selecting;
      if (clear && term && typeof term.clearSelection === "function") term.clearSelection();
      renderStatus();
    }

    function selectEverything() {
      if (!term) return;
      if (selection) {
        const last = bufferLength() - 1;
        selection.anchor = { x: 0, y: 0 };
        selection.cursor = { x: termCols() - 1, y: last };
        renderSelection();
      } else if (typeof term.selectAll === "function") {
        term.selectAll();
      }
      focusTerm();
    }

    function copyFromSelectionMode() {
      if (!selection) return;
      if (!selection.anchor) {
        flashStatus("Shift+이동키나 Space로 범위를 먼저 지정하세요.", "pending");
        return;
      }
      const text = currentSelectionText();
      exitSelection(true);
      copyText(text);
    }

    function isToggleSelectKey(event) {
      return Boolean(
        event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey &&
        (event.key === " " || event.code === "Space"),
      );
    }

    function isShiftSelectKey(event) {
      return Boolean(
        event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey &&
        SHIFT_SELECT_KEYS.has(event.key),
      );
    }

    function isCopyShortcut(event, key) {
      const isCtrlShiftC = event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey && key === "c";
      const isMetaC = event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey && key === "c";
      const isCtrlInsert = event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey && event.key === "Insert";
      return isCtrlShiftC || isMetaC || isCtrlInsert;
    }

    function handleSelectionKey(event) {
      if (event.type !== "keydown") return false;
      if (MODIFIER_KEYS.has(event.key)) return false;
      if (typeof event.preventDefault === "function") event.preventDefault();
      const key = typeof event.key === "string" ? event.key.toLowerCase() : "";
      const plain = !event.ctrlKey && !event.altKey && !event.metaKey;
      if (event.key === "Escape" || isToggleSelectKey(event)) {
        exitSelection(true);
        focusTerm();
        return false;
      }
      if (
        event.key === "Enter" ||
        isCopyShortcut(event, key) ||
        (event.ctrlKey && !event.altKey && !event.metaKey && key === "c") ||
        (plain && !event.shiftKey && key === "y")
      ) {
        copyFromSelectionMode();
        return false;
      }
      if ((event.ctrlKey || event.metaKey) && !event.altKey && key === "a") {
        selectEverything();
        return false;
      }
      if (plain && !event.shiftKey && event.key === " ") {
        selection.anchor = selection.anchor ? null : { ...selection.cursor };
        renderSelection();
        return false;
      }
      if (MOVE_KEYS.has(event.key) && !event.altKey && !event.metaKey) {
        const next = movedCursor(selection.cursor, event.key, event.ctrlKey);
        if (next) {
          if (event.shiftKey && !selection.anchor) selection.anchor = { ...selection.cursor };
          selection.cursor = next;
          renderSelection();
        }
      }
      return false;
    }

    // ---- Context menu ------------------------------------------------------

    const MENU_ITEMS = [
      {
        id: "copy",
        label: () => "복사",
        hint: () => (isMac ? "⌘C" : "Ctrl+Shift+C"),
        enabled: () => Boolean(currentSelectionText()),
        run: () => {
          if (selection) {
            if (selection.anchor) {
              copyFromSelectionMode();
            } else {
              flashStatus("Shift+이동키나 Space로 범위를 먼저 지정하세요.", "pending");
            }
          } else {
            copySelection(false);
          }
          focusTerm();
        },
      },
      {
        id: "paste",
        label: () => "붙여넣기",
        hint: () => (isMac ? "⌘V" : "Ctrl+Shift+V"),
        enabled: () => canPasteNow(),
        run: () => {
          exitSelection(true);
          pasteFromClipboard();
        },
      },
      {
        id: "select-all",
        label: () => "모두 선택",
        hint: () => "",
        enabled: () => Boolean(term),
        run: () => selectEverything(),
      },
      {
        id: "select-mode",
        label: () => (selection ? "선택 모드 끝내기" : "키보드로 선택"),
        hint: () => "Ctrl+Shift+Space",
        enabled: () => Boolean(term && typeof term.select === "function"),
        run: () => {
          if (selection) {
            exitSelection(true);
            focusTerm();
          } else {
            enterSelection();
          }
        },
      },
      {
        id: "clear-selection",
        label: () => "선택 해제",
        hint: () => "",
        enabled: () => Boolean(selection || currentSelectionText()),
        run: () => {
          if (selection) exitSelection(true);
          else if (term && typeof term.clearSelection === "function") term.clearSelection();
          focusTerm();
        },
      },
    ];

    function ensureMenu() {
      if (menu) return menu;
      if (typeof document.createElement !== "function") return null;
      const root = document.createElement("div");
      root.className = "terminal-context-menu";
      root.setAttribute("role", "menu");
      root.setAttribute("aria-label", "터미널 메뉴");
      root.hidden = true;
      const items = MENU_ITEMS.map((def) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "terminal-menu-item";
        button.setAttribute("role", "menuitem");
        button.dataset.action = def.id;
        button.tabIndex = -1;
        const labelEl = document.createElement("span");
        labelEl.className = "terminal-menu-label";
        const hintEl = document.createElement("span");
        hintEl.className = "terminal-menu-hint";
        button.append(labelEl, hintEl);
        const entry = { def, button, labelEl, hintEl };
        button.addEventListener("mousedown", (event) => {
          if (typeof event.preventDefault === "function") event.preventDefault();
        });
        button.addEventListener("click", (event) => {
          if (typeof event.preventDefault === "function") event.preventDefault();
          runMenuItem(entry);
        });
        root.append(button);
        return entry;
      });
      root.addEventListener("keydown", onMenuKeydown);
      root.addEventListener("contextmenu", (event) => {
        if (typeof event.preventDefault === "function") event.preventDefault();
      });
      drawer.append(root);
      menu = { root, items, index: -1 };
      return menu;
    }

    function enabledItems() {
      return menu ? menu.items.filter((entry) => !entry.button.disabled) : [];
    }

    function focusMenuItem(entry) {
      if (!menu || !entry) return;
      menu.index = menu.items.indexOf(entry);
      if (typeof entry.button.focus === "function") entry.button.focus();
    }

    function onMenuOutsidePointer(event) {
      if (!menuOpen || !menu) return;
      const target = event && event.target;
      if (target && typeof menu.root.contains === "function" && menu.root.contains(target)) return;
      hideMenu(false);
    }

    function onMenuDismiss() {
      if (menuOpen) hideMenu(false);
    }

    function openMenu(clientX, clientY) {
      if (!term) return false;
      const current = ensureMenu();
      if (!current) return false;
      for (const entry of current.items) {
        entry.labelEl.textContent = entry.def.label();
        entry.hintEl.textContent = entry.def.hint();
        entry.button.disabled = !entry.def.enabled();
      }
      current.root.hidden = false;
      let x = Math.max(0, Number(clientX) || 0);
      let y = Math.max(0, Number(clientY) || 0);
      if (!x && !y && typeof viewport.getBoundingClientRect === "function") {
        const rect = viewport.getBoundingClientRect();
        x = (Number(rect.left) || 0) + 24;
        y = (Number(rect.top) || 0) + 24;
      }
      const size = typeof current.root.getBoundingClientRect === "function"
        ? current.root.getBoundingClientRect()
        : { width: 0, height: 0 };
      const viewWidth = Number(window.innerWidth) || 0;
      const viewHeight = Number(window.innerHeight) || 0;
      if (viewWidth && x + size.width > viewWidth - 4) x = Math.max(4, viewWidth - size.width - 4);
      if (viewHeight && y + size.height > viewHeight - 4) y = Math.max(4, viewHeight - size.height - 4);
      current.root.style.left = `${Math.round(x)}px`;
      current.root.style.top = `${Math.round(y)}px`;
      if (!menuOpen) {
        menuOpen = true;
        document.addEventListener("pointerdown", onMenuOutsidePointer, true);
        if (typeof window.addEventListener === "function") {
          window.addEventListener("resize", onMenuDismiss);
          window.addEventListener("blur", onMenuDismiss);
        }
        viewport.addEventListener("wheel", onMenuDismiss, { passive: true });
      }
      const first = enabledItems()[0];
      if (first) {
        focusMenuItem(first);
      } else {
        current.index = -1;
        if (typeof current.root.focus === "function") current.root.focus();
      }
      return true;
    }

    function hideMenu(restoreFocus = false) {
      if (!menu) return;
      menu.root.hidden = true;
      menu.index = -1;
      if (menuOpen) {
        menuOpen = false;
        document.removeEventListener("pointerdown", onMenuOutsidePointer, true);
        if (typeof window.removeEventListener === "function") {
          window.removeEventListener("resize", onMenuDismiss);
          window.removeEventListener("blur", onMenuDismiss);
        }
        if (typeof viewport.removeEventListener === "function") {
          viewport.removeEventListener("wheel", onMenuDismiss, { passive: true });
        }
      }
      if (restoreFocus) focusTerm();
    }

    function runMenuItem(entry) {
      if (!entry || entry.button.disabled) return;
      hideMenu(false);
      entry.def.run();
    }

    function onMenuKeydown(event) {
      if (!menu) return;
      const items = enabledItems();
      const currentEntry = menu.items[menu.index];
      const pos = items.indexOf(currentEntry);
      const stop = () => {
        if (typeof event.preventDefault === "function") event.preventDefault();
        if (typeof event.stopPropagation === "function") event.stopPropagation();
      };
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        stop();
        if (!items.length) return;
        const delta = event.key === "ArrowDown" ? 1 : -1;
        const next = pos < 0 ? (delta > 0 ? 0 : items.length - 1) : (pos + delta + items.length) % items.length;
        focusMenuItem(items[next]);
      } else if (event.key === "Home" || event.key === "End") {
        stop();
        if (items.length) focusMenuItem(event.key === "Home" ? items[0] : items[items.length - 1]);
      } else if (event.key === "Enter" || event.key === " ") {
        stop();
        if (pos >= 0) runMenuItem(currentEntry);
      } else if (event.key === "Escape" || event.key === "Tab") {
        stop();
        hideMenu(true);
      }
    }

    function hidePasteBar(restoreFocus = false) {
      const wasOpen = Boolean(pasteBar && !pasteBar.hidden);
      if (pasteInput) pasteInput.value = "";
      if (pasteBar) pasteBar.hidden = true;
      if (wasOpen && opened) scheduleSync(false);
      if (restoreFocus && term && typeof term.focus === "function") term.focus();
    }

    function showPasteBar(reason) {
      if (!pasteBar || !pasteInput) return false;
      pasteBar.hidden = false;
      if (opened) scheduleSync(false);
      if (reason) flashStatus(reason, "pending");
      if (typeof pasteInput.focus === "function") pasteInput.focus();
      return true;
    }

    function syncPasteControl() {
      const canPaste = Boolean(opened && ready && socket && socket.readyState === 1);
      if (pasteBtn) pasteBtn.disabled = !canPaste;
      if (!canPaste) hidePasteBar(false);
    }

    function sendJson(payload) {
      if (socket && socket.readyState === 1) {
        try { socket.send(JSON.stringify(payload)); } catch { /* Socket closing. */ }
      }
    }

    function sendInput(data) {
      if (typeof data !== "string" || !data) return false;
      if (!socket || socket.readyState !== 1 || !ready) return false;
      if (utf8ByteLength(data) > MAX_INPUT_BYTES) {
        flashStatus("붙여넣기 크기는 최대 256 KiB입니다.", "error");
        return false;
      }
      for (const chunk of splitUtf8Chunks(data, INPUT_CHUNK_BYTES)) {
        sendJson({ type: "input", data: chunk });
      }
      return true;
    }

    function pasteText(text) {
      if (typeof text !== "string" || !text) return false;
      if (!socket || socket.readyState !== 1 || !ready) return false;
      exitSelection(true);
      if (utf8ByteLength(text) > MAX_PASTE_BYTES) {
        flashStatus("붙여넣기 크기는 최대 256 KiB입니다.", "error");
        return false;
      }
      if (term && typeof term.paste === "function") {
        term.paste(text);
      } else {
        sendInput(text.replace(/\r?\n/g, "\r"));
      }
      if (term && typeof term.focus === "function") term.focus();
      return true;
    }

    async function pasteFromClipboard() {
      if (!socket || socket.readyState !== 1 || !ready) return;
      const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : null;
      if (clipboard && typeof clipboard.readText === "function") {
        const currentGen = generation;
        try {
          const text = await clipboard.readText();
          if (currentGen !== generation || !opened || !ready) return;
          if (!text) {
            flashStatus("클립보드가 비어 있습니다.", "pending");
            if (term && typeof term.focus === "function") term.focus();
            return;
          }
          hidePasteBar(false);
          pasteText(text);
          return;
        } catch {
          if (currentGen !== generation || !opened || !ready) return;
          if (!showPasteBar("클립보드 접근이 제한되었습니다. 아래 입력창에 붙여넣어 전송하세요.")) {
            flashStatus("클립보드를 읽을 수 없습니다. Ctrl+V로 직접 붙여넣으세요.", "error");
          }
          return;
        }
      }
      if (!showPasteBar("아래 입력창에 붙여넣어 전송하세요.")) {
        flashStatus("Ctrl+V로 직접 붙여넣으세요.", "pending");
      }
    }

    function measureSize() {
      if (fitAddon && typeof fitAddon.fit === "function") {
        try { fitAddon.fit(); } catch { /* Hidden or unmounted viewport. */ }
      }
      const cols = Math.min(400, Math.max(20, Number(term?.cols) || 80));
      const rows = Math.min(200, Math.max(5, Number(term?.rows) || 24));
      return { cols, rows };
    }

    function syncSize(force = false) {
      if (!opened || !term) return { cols: 80, rows: 24 };
      const size = measureSize();
      if (
        socket &&
        socket.readyState === 1 &&
        (force || size.cols !== lastCols || size.rows !== lastRows)
      ) {
        lastCols = size.cols;
        lastRows = size.rows;
        sendJson({ type: "resize", cols: size.cols, rows: size.rows });
      }
      return size;
    }

    function scheduleSync(force = false) {
      if (typeof window.requestAnimationFrame === "function") {
        if (rafId !== null && typeof window.cancelAnimationFrame === "function") {
          window.cancelAnimationFrame(rafId);
        }
        rafId = window.requestAnimationFrame(() => {
          rafId = null;
          syncSize(force);
        });
      } else {
        syncSize(force);
      }
    }

    function onWindowResize() {
      if (opened) scheduleSync(false);
    }

    function bindDrawerResize() {
      if (typeof document.createElement !== "function" || typeof drawer.prepend !== "function") {
        return;
      }
      let resizer = typeof drawer.querySelector === "function"
        ? drawer.querySelector(".terminal-resizer")
        : null;
      if (!resizer) {
        resizer = document.createElement("div");
        resizer.className = "terminal-resizer";
        resizer.setAttribute("role", "separator");
        resizer.setAttribute("aria-orientation", "horizontal");
        resizer.setAttribute("aria-label", "터미널 높이 조절");
        resizer.tabIndex = 0;
        drawer.prepend(resizer);
      }
      const clampHeight = (height) => {
        const parentHeight = drawer.parentElement?.getBoundingClientRect?.().height || window.innerHeight || 800;
        const maxHeight = Math.max(220, Math.floor(parentHeight * 0.7));
        return Math.round(Math.min(maxHeight, Math.max(200, height)));
      };
      resizer.addEventListener("pointerdown", (event) => {
        if (event.button !== undefined && event.button !== 0) return;
        if (event.preventDefault) event.preventDefault();
        const startY = event.clientY;
        const startHeight = drawer.getBoundingClientRect().height || 360;
        const onMove = (moveEvent) => {
          drawer.style.height = `${clampHeight(startHeight + (startY - moveEvent.clientY))}px`;
          scheduleSync(false);
        };
        const onUp = () => {
          document.removeEventListener("pointermove", onMove);
          document.removeEventListener("pointerup", onUp);
          document.removeEventListener("pointercancel", onUp);
          scheduleSync(false);
        };
        document.addEventListener("pointermove", onMove);
        document.addEventListener("pointerup", onUp);
        document.addEventListener("pointercancel", onUp);
        if (resizer.setPointerCapture && event.pointerId !== undefined) {
          try { resizer.setPointerCapture(event.pointerId); } catch { /* Ignore. */ }
        }
      });
      resizer.addEventListener("keydown", (event) => {
        if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
        event.preventDefault();
        const currentHeight = drawer.getBoundingClientRect().height || 360;
        const delta = event.key === "ArrowUp" ? 24 : -24;
        drawer.style.height = `${clampHeight(currentHeight + delta)}px`;
        scheduleSync(false);
      });
    }
    bindDrawerResize();

    function teardownSocket(notifyServer) {
      const prevSession = sessionId;
      const prevSite = activeSiteId;
      sessionId = null;
      activeSiteId = null;
      ready = false;
      lastCols = 0;
      lastRows = 0;
      clearStatusTimer();
      syncPasteControl();
      hideMenu(false);
      hideCopyBar(false);
      if (rafId !== null && typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      if (windowResizeBound) {
        window.removeEventListener("resize", onWindowResize);
        windowResizeBound = false;
      }
      if (resizeObserver) {
        try { resizeObserver.disconnect(); } catch { /* Ignore. */ }
        resizeObserver = null;
      }
      if (socket) {
        const current = socket;
        socket = null;
        current.onopen = null;
        current.onmessage = null;
        current.onclose = null;
        current.onerror = null;
        try { current.close(1000); } catch { /* Ignore. */ }
      }
      if (notifyServer && prevSession) {
        const endpoint = prevSite
          ? `/api/sites/${encodeURIComponent(prevSite)}/terminal/close`
          : "/api/terminal/close";
        Promise.resolve(options.headers())
          .then((hdrs) => fetch(endpoint, {
            method: "POST",
            headers: { "Content-Type": "application/json", ...hdrs },
            body: JSON.stringify({ session_id: prevSession }),
            credentials: "same-origin",
            cache: "no-store",
          }))
          .catch(() => {});
      }
    }

    function mountXterm() {
      exitSelection(false);
      if (term) {
        try { term.dispose(); } catch { /* Ignore. */ }
        term = null;
        fitAddon = null;
      }
      viewport.replaceChildren();
      if (typeof window.Terminal === "function") {
        term = new window.Terminal({
          cursorBlink: true,
          cursorStyle: "block",
          cursorInactiveStyle: "outline",
          rightClickSelectsWord: false,
          macOptionClickForcesSelection: true,
          fontSize: 13,
          fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
          theme: {
            background: "#0f172a",
            foreground: "#e2e8f0",
            cursor: "#38bdf8",
            cursorAccent: "#0f172a",
          },
        });
        if (window.FitAddon && typeof window.FitAddon.FitAddon === "function") {
          fitAddon = new window.FitAddon.FitAddon();
          term.loadAddon(fitAddon);
        }
        term.open(viewport);
        if (typeof term.focus === "function") term.focus();
        if (fitAddon) {
          try { fitAddon.fit(); } catch { /* Ignore. */ }
        }
        term.onData((data) => {
          // Selection mode reads the buffer only; nothing reaches the remote shell.
          if (selection) return;
          sendInput(data);
        });
        if (typeof term.attachCustomKeyEventHandler === "function") {
          term.attachCustomKeyEventHandler((event) => {
            if (selection) return handleSelectionKey(event);
            if (event.type !== "keydown") return true;
            const key = typeof event.key === "string" ? event.key.toLowerCase() : "";
            if (isToggleSelectKey(event)) {
              if (typeof event.preventDefault === "function") event.preventDefault();
              enterSelection();
              return false;
            }
            if (isShiftSelectKey(event) && enterSelection()) {
              // Shift+arrow/Home/End selects text instead of sending ESC[1;2X to the shell;
              // the same key then anchors at the cursor (or mouse range) and extends it.
              return handleSelectionKey(event);
            }
            if (isCopyShortcut(event, key)) {
              if (typeof event.preventDefault === "function") event.preventDefault();
              copySelection(false);
              return false;
            }
            const isCtrlC = event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey && key === "c";
            if (isCtrlC && currentSelectionText()) {
              // Selection present: copy instead of sending ^C (no selection still interrupts).
              if (typeof event.preventDefault === "function") event.preventDefault();
              copySelection(true);
              return false;
            }
            if (event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey && event.key === "F10") {
              if (typeof event.preventDefault === "function") event.preventDefault();
              openMenu(0, 0);
              return false;
            }
            const isCtrlV = event.ctrlKey && !event.altKey && !event.metaKey && !event.shiftKey && key === "v";
            const isCtrlShiftV = event.ctrlKey && !event.altKey && !event.metaKey && event.shiftKey && key === "v";
            const isMetaV = event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey && key === "v";
            const isShiftInsert = !event.ctrlKey && !event.altKey && !event.metaKey && event.shiftKey && event.key === "Insert";
            if (isCtrlV || isMetaV || isShiftInsert) {
              return false;
            }
            if (isCtrlShiftV) {
              const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : null;
              if (clipboard && typeof clipboard.readText === "function") {
                if (typeof event.preventDefault === "function") event.preventDefault();
                pasteFromClipboard();
              }
              return false;
            }
            return true;
          });
        }
        if (typeof ResizeObserver === "function") {
          resizeObserver = new ResizeObserver(() => {
            if (!opened) return;
            scheduleSync(false);
          });
          resizeObserver.observe(viewport);
        }
        if (typeof window.addEventListener === "function" && !windowResizeBound) {
          window.addEventListener("resize", onWindowResize);
          windowResizeBound = true;
        }
      } else {
        const pre = document.createElement("pre");
        pre.className = "terminal-fallback";
        pre.textContent = "터미널 초기화 중…";
        viewport.append(pre);
      }
    }

    function writeOutput(text) {
      if (term) {
        term.write(text);
      } else {
        const pre = viewport.querySelector(".terminal-fallback");
        if (pre) pre.textContent += text;
      }
    }

    async function connect() {
      const currentGen = ++generation;
      teardownSocket(true);
      const context = options.getContext();
      if (!context) {
        setStatus("열린 탐색이 없습니다.", "error");
        return;
      }
      if (!options.isTerminalAllowed()) {
        const msg = "이 서버에서는 웹 터미널이 허용되어 있지 않습니다.";
        setStatus(msg, "error");
        if (options.onNotice) options.onNotice(msg, true);
        return;
      }
      opened = true;
      drawer.hidden = false;
      const site = options.getSite ? options.getSite() : null;
      if (titleEl) {
        titleEl.textContent = site ? `${L("Terminal", "터미널")} · ${site.name}` : L("Terminal", "터미널");
      }
      mountXterm();
      const { cols, rows } = measureSize();
      lastCols = cols;
      lastRows = rows;
      scheduleSync(false);
      if (document.fonts && document.fonts.ready && typeof document.fonts.ready.then === "function") {
        document.fonts.ready.then(() => {
          if (opened && currentGen === generation) scheduleSync(false);
        }).catch(() => {});
      }
      setStatus(L("Preparing connection…", "연결 준비 중…"), "pending");
      const hostedSite = site && !options.isLocalMode?.() ? site.id : null;
      const openUrl = hostedSite
        ? `/api/sites/${encodeURIComponent(hostedSite)}/terminal/open`
        : "/api/terminal/open";
      const payload = {
        context,
        path: options.getPath ? (options.getPath() || "") : "",
        cols,
        rows,
      };
      if (options.isLocalDirect && options.isLocalDirect()) {
        payload.allow_terminal = true;
      }
      let openData;
      try {
        const hdrs = await options.headers();
        const response = await fetch(openUrl, {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json", ...hdrs },
          body: JSON.stringify(payload),
          credentials: "same-origin",
          cache: "no-store",
        });
        openData = await response.json().catch(() => null);
        if (currentGen !== generation) return;
        if (!response.ok || !openData || openData.status !== "ok") {
          const msg = openData?.message || "터미널을 열 수 없습니다.";
          setStatus(msg, "error");
          if (options.onNotice) options.onNotice(msg, true);
          if (response.status === 410 && options.onLost) options.onLost(new Error(msg));
          return;
        }
      } catch {
        if (currentGen !== generation) return;
        setStatus("터미널 요청에 실패했습니다.", "error");
        return;
      }

      sessionId = openData.session_id;
      activeSiteId = hostedSite;
      const wsProto = window.location.protocol === "https:" ? "wss:" : "ws:";
      const wsPath = hostedSite
        ? `/api/sites/${encodeURIComponent(hostedSite)}/terminal/ws/${encodeURIComponent(sessionId)}`
        : `/api/terminal/ws/${encodeURIComponent(sessionId)}`;
      const ws = new WebSocket(`${wsProto}//${window.location.host}${wsPath}`);
      socket = ws;
      setStatus(L("Connecting SSH…", "SSH 연결 중…"), "pending");

      ws.onopen = () => {
        if (currentGen !== generation || socket !== ws) return;
        ws.send(JSON.stringify({ type: "auth", ticket: openData.ticket }));
      };
      ws.onmessage = (event) => {
        if (currentGen !== generation || socket !== ws) return;
        let msg;
        try { msg = JSON.parse(event.data); } catch { return; }
        if (!msg || typeof msg !== "object") return;
        if (msg.type === "ready") {
          ready = true;
          setStatus(L("Connected", "연결됨"), "connected");
          syncPasteControl();
          if (term && typeof term.focus === "function") term.focus();
          syncSize(true);
          scheduleSync(false);
        } else if (msg.type === "output" && typeof msg.data === "string") {
          writeOutput(msg.data);
        } else if (msg.type === "ping") {
          sendJson({ type: "pong" });
        } else if (msg.type === "exit") {
          ready = false;
          syncPasteControl();
          setStatus(L(`Exited (code ${msg.code ?? "—"})`, `종료됨 (코드 ${msg.code ?? "—"})`), "closed");
        } else if (msg.type === "error") {
          ready = false;
          syncPasteControl();
          setStatus(msg.message || "터미널 연결이 종료되었습니다.", "error");
        }
      };
      ws.onclose = () => {
        if (currentGen !== generation || socket !== ws) return;
        socket = null;
        ready = false;
        syncPasteControl();
        if (statusEl && baseStatusState === "connected") {
          setStatus(L("Connection closed.", "연결이 종료되었습니다."), "closed");
        }
      };
      ws.onerror = () => {
        if (currentGen !== generation || socket !== ws) return;
        ready = false;
        syncPasteControl();
        setStatus("WebSocket 연결 오류가 발생했습니다.", "error");
      };
    }

    function close(notifyServer = true) {
      generation += 1;
      opened = false;
      exitSelection(false);
      teardownSocket(notifyServer);
      if (term) {
        try { term.dispose(); } catch { /* Ignore. */ }
        term = null;
        fitAddon = null;
      }
      viewport.replaceChildren();
      drawer.hidden = true;
      setStatus("", "idle");
    }

    if (pasteBtn) pasteBtn.addEventListener("click", () => pasteFromClipboard());
    if (pasteSendBtn) {
      pasteSendBtn.addEventListener("click", () => {
        const value = pasteInput ? pasteInput.value : "";
        hidePasteBar(false);
        if (value) {
          pasteText(value);
        } else if (term && typeof term.focus === "function") {
          term.focus();
        }
      });
    }
    if (pasteCancelBtn) pasteCancelBtn.addEventListener("click", () => hidePasteBar(true));
    if (pasteInput) {
      pasteInput.addEventListener("keydown", (event) => {
        if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
          if (typeof event.preventDefault === "function") event.preventDefault();
          const value = pasteInput.value;
          hidePasteBar(false);
          if (value) {
            pasteText(value);
          } else if (term && typeof term.focus === "function") {
            term.focus();
          }
        } else if (event.key === "Escape") {
          if (typeof event.preventDefault === "function") event.preventDefault();
          hidePasteBar(true);
        }
      });
    }
    viewport.addEventListener("paste", (event) => {
      if (!opened || !ready) return;
      const text = event.clipboardData && typeof event.clipboardData.getData === "function"
        ? event.clipboardData.getData("text/plain")
        : "";
      if (!text) return;
      if (typeof event.preventDefault === "function") event.preventDefault();
      pasteText(text);
    });
    viewport.addEventListener("contextmenu", (event) => {
      // Shift+right-click keeps the browser's native menu.
      if (!term || event.shiftKey) return;
      if (typeof event.preventDefault === "function") event.preventDefault();
      openMenu(event.clientX, event.clientY);
    });
    if (closeBtn) closeBtn.addEventListener("click", () => close(true));
    if (reconnectBtn) reconnectBtn.addEventListener("click", () => connect());

    return {
      open: connect,
      close,
      isOpen: () => opened,
      paste: pasteText,
      copy: copySelection,
    };
  }

  window.SSHIFTTerminal = { attach };
})();
