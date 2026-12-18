"use strict";

(() => {
  const L = (en, ko) => (typeof window !== "undefined" && window.SSHIFTI18n) ? window.SSHIFTI18n.tr(en, ko) : ko;
  const byId = (id) => document.getElementById(id);
  const panel = byId("file-browser");
  const openButton = byId("browse-button");
  const closeButton = byId("close-browser");
  const upButton = byId("parent-folder");
  const refreshButton = byId("refresh-folder");
  const sort = byId("sort-files");
  const direction = byId("sort-direction");
  const pathNav = byId("folder-path");
  const rows = byId("file-entries");
  const content = byId("file-content");
  const status = byId("browser-status");
  const kindLabel = (kind) => ({
    directory: L("Folder", "폴더"),
    file: L("File", "파일"),
    symlink: L("Symlink", "심볼릭 링크"),
    special: L("Special", "특수 파일"),
  }[kind] || kind);
  const kinds = { directory: "폴더", file: "파일", symlink: "심볼릭 링크", special: "특수 파일" };
  const date = new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const names = new Intl.Collator("ko-KR", { numeric: true });
  let selected = null;
  let listing = null;
  let token = null;
  let busy = false;
  let descending = false;
  let generation = 0;
  let controller = null;
  let selection = null;
  let management = null;
  let activity = null;
  let metricsPanel = {close() {}, open() {}};
  let terminalPanel = {close() {}, open() {}, isOpen: () => false};
  let resourceFiles = [];
  let resourcePartial = false;
  const displayKey = "sshift.localExplorerDisplay.v1";
  try {
    const saved = JSON.parse(localStorage.getItem(displayKey));
    if (saved && typeof saved === "object") {
      if (["name","kind","size","modified"].includes(saved.sort)) sort.value=saved.sort;
      if (typeof saved.descending === "boolean") descending=saved.descending;
    }
  } catch { /* Local browser storage is optional. */ }
  function persistDisplay() {
    try { localStorage.setItem(displayKey,JSON.stringify({sort:sort.value,descending})); }
    catch { /* Display controls continue to work without storage. */ }
  }
  direction.textContent=descending ? "내림차순 ↓" : "오름차순 ↑";

  async function request(endpoint, body, signal) {
    if (!token) {
      const response = await fetch("/api/ssh/token", {
        headers: { "X-SSHIFT-Request": "1" }, cache: "no-store", signal,
      });
      if (!response.ok) throw new Error("로컬 앱 요청을 확인할 수 없습니다. 화면을 새로고침하세요.");
      token = (await response.json()).token;
    }
    const response = await fetch(endpoint, {
      method: "POST", headers: { "Content-Type": "application/json", "X-SSHIFT-Token": token },
      body: JSON.stringify(body), cache: "no-store", signal,
    });
    const data = await response.json();
    if (!response.ok || data.status !== "ok") {
      const error = new Error(data.message || "폴더를 조회할 수 없습니다. 다시 시도하세요.");
      error.code = data.code;
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function forget(key) {
    if (!key || !token) return;
    // This only clears local server memory. It never contacts the SSH host.
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), 5000);
    request("/api/files/close", { context: key }, abort.signal)
      .catch(() => {}).finally(() => clearTimeout(timer));
  }

  function setBusy(value) {
    if (value) selection?.cancel();
    busy = value;
    for (const id of ["ssh-target", "remote-root", "diagnose-button"]) byId(id).disabled = value;
    for (const control of [openButton, closeButton, upButton, refreshButton, sort, direction, byId("open-metrics"), byId("open-metrics-nav"), byId("open-terminal")].filter(Boolean)) {
      control.disabled = value;
    }
    const termBtn = byId("open-terminal");
    if (termBtn) {
      const allowed = Boolean(byId("allow-terminal")?.checked);
      termBtn.disabled = value || !listing;
      termBtn.dataset.allowed = String(allowed);
      termBtn.title = allowed ? "웹 터미널 열기" : "연결 설정에서 웹 터미널 허용을 체크하세요";
    }
    upButton.disabled = value || !listing || listing.parent === null;
    for (const button of panel.querySelectorAll(".folder-link, .path-link")) button.disabled = value || button.dataset.unavailable === "true";
    panel.setAttribute("aria-busy", String(value));
    if (management) management.sync();
  }

  function reset() {
    metricsPanel.close();
    terminalPanel.close(false);
    resourceFiles = [];
    resourcePartial = false;
    activity?.reset();
    if (management) management.reset();
    if (selection) { selection.clear(); selection.setEntries([]); }
    generation += 1;
    if (controller) controller.abort();
    if (busy) setBusy(false);
    controller = null;
    if (listing) forget(listing.context);
    selected = null;
    listing = null;
    panel.hidden = true;
    rows.replaceChildren();
    pathNav.replaceChildren();
    byId("browser-root").textContent = "";
    status.textContent = "";
    openButton.hidden = true;
    openButton.disabled = true;
    if (management) management.sync();
  }

  function pathButton(text, path, current) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "path-link";
    button.textContent = text;
    button.disabled = busy;
    if (current) button.setAttribute("aria-current", "location");
    button.addEventListener("click", () => load(path));
    return button;
  }

  const folderEditable=(path)=>typeof path === "string" && Array.isArray(listing?.editable_paths) && listing.editable_paths.includes(path);
  function folderIcon(path) {
    const icon=document.createElement("span"); icon.className="local-folder-icon"; icon.setAttribute("aria-hidden","true");
    if (folderEditable(path)) { const badge=document.createElement("span"); badge.className="folder-edit-badge"; icon.append(badge); icon.classList.add("folder-editable"); icon.title="편집 가능"; }
    return icon;
  }
  function render() {
    if (!listing) return;
    byId("browser-root").textContent = listing.root;
    pathNav.replaceChildren(pathButton("루트", "", !listing.path));
    const parts = listing.path ? listing.path.split("/") : [];
    parts.forEach((part, index) => {
      const divider = document.createElement("span");
      divider.textContent = "/";
      pathNav.append(divider, pathButton(part, parts.slice(0, index + 1).join("/"), index === parts.length - 1));
    });
    const items = [...listing.entries].sort((a, b) => {
      const primary = sort.value === "size" ? a.size - b.size
        : sort.value === "modified" ? a.mtime_ms - b.mtime_ms
        : sort.value === "kind" ? names.compare(kinds[a.kind], kinds[b.kind])
        : names.compare(a.name, b.name);
      return (primary || names.compare(a.name, b.name)) * (descending ? -1 : 1);
    });
    const fragment = document.createDocumentFragment();
    for (const entry of items) {
      const row = document.createElement("tr");
      row.dataset.entry=entry.name;
      row.tabIndex=0; row.setAttribute("aria-selected",String(selection.has(entry.name)));
      row.addEventListener("click",(event)=>{if(management.allowClick(event) && selection.allowClick(event) && !busy) selection.click(event,entry);});
      row.addEventListener("dblclick",(event)=>{
        if (!management.allowClick(event) || !selection.allowClick(event) || busy || event.ctrlKey || event.metaKey || event.shiftKey) return;
        if (entry.path !== null) load(entry.path);
        else if (entry.kind === "file") management.openEditor(entry,row);
      });
      row.addEventListener("keydown",(event)=>{
        if (event.key === "Enter" && !busy) {
          if (entry.path !== null) {event.preventDefault();load(entry.path);}
          else if (entry.kind === "file") {event.preventDefault();management.openEditor(entry,row);}
        }
        selection.key(event,entry);
      });
      management.contextActions(row,entry);
      const name = document.createElement("td");
      if (entry.path !== null) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "folder-link";
        button.textContent = entry.name;
        if (entry.kind === "directory") {
          button.append(folderIcon(entry.operation_path ?? entry.path));
          if (folderEditable(entry.operation_path ?? entry.path)) button.setAttribute("aria-label",`${entry.name} · 편집 가능`);
        }
        button.disabled = busy;
        button.addEventListener("click", (event) => {
          event.stopPropagation();
          if (!management.allowClick(event) || !selection.allowClick(event) || busy) return;
          if (event.ctrlKey || event.metaKey || event.shiftKey) selection.click(event,entry);
          else load(entry.path);
        });
        name.append(button);
      } else {
        name.textContent = entry.name;
      }
      const kind = document.createElement("td");
      kind.textContent = kindLabel(entry.kind);
      const size = document.createElement("td");
      size.textContent = entry.kind === "file" ? `${entry.size.toLocaleString("ko-KR")} B` : "—";
      const modified = document.createElement("td");
      modified.textContent = date.format(new Date(entry.modified));
      row.append(name, kind, size, modified);
      fragment.append(row);
    }
    rows.replaceChildren(fragment);
    selection.setEntries(items);
    upButton.disabled = busy || listing.parent === null;
    management.sync();
  }

  async function load(path = "", fromManagement = false) {
    if ((busy && !fromManagement) || !selected) return;
    const current = ++generation;
    const previous = listing;
    const operation = new AbortController();
    controller = operation;
    const timer = setTimeout(() => operation.abort(), 30000);
    setBusy(true);
    panel.hidden = false;
    // Old rows remain visible for orientation, but cannot be opened while loading.
    status.dataset.state = "pending";
    status.textContent = "폴더 목록을 조회하고 있습니다…";
    try {
      const data = await request(previous ? "/api/files/list" : "/api/files/open",
        previous ? { context: previous.context, path } : selected, operation.signal);
      if (current !== generation) { forget(data.context); return; }
      if (!previous || previous.context !== data.context || previous.path !== data.path) selection.clear();
      listing = data;
      render();
      status.dataset.state = "success";
      status.textContent = data.entries.length ? `${data.entries.length}개 항목` : "빈 폴더입니다.";
      openButton.hidden = true;
    } catch (error) {
      if (current !== generation) return;
      status.dataset.state = "error";
      const connectionClosed = ["context_expired", "connection_lost", "timeout", "invalid_response", "output_limit", "ssh_failed"].includes(error.code);
      if (connectionClosed) {
        listing = null;
        selection.clear(); selection.setEntries([]);
        rows.replaceChildren();
        pathNav.replaceChildren();
        byId("browser-root").textContent = "";
        openButton.hidden = false;
      }
      status.textContent = error.name === "AbortError"
        ? "조회 시간이 초과되었습니다. 다시 시도하세요."
        : error.code ? error.message : "로컬 앱 응답을 확인할 수 없습니다. 화면을 새로고침하세요.";
      if (connectionClosed && !["context_expired", "connection_lost"].includes(error.code)) {
        status.textContent += " 파일 탐색을 다시 열어 연결하세요.";
      }
      if (listing) status.textContent += " 이전 목록을 표시하고 있습니다.";
    } finally {
      clearTimeout(timer);
      if (current === generation) {
        controller = null;
        setBusy(false);
      }
    }
  }

  function selectionChanged(entries, primary) {
    for (const row of rows.children) row.setAttribute("aria-selected",String(selection.has(row.dataset.entry)));
    byId("selection-status").textContent=entries.length > 1 ? `${entries.length}개 선택` : primary ? `${primary.name} 선택` : "";
    if (management) management.sync();
  }
  function invalidateTransfer() {
    const connection=selected; reset(); selected=connection;
    panel.hidden=false; openButton.hidden=!selected; openButton.disabled=!selected;
  }
  selection=window.SSHIFTSelection.create({isBusy:()=>busy || Boolean(management?.dialogOpen()),onChange:selectionChanged,
    getNodes:()=>rows.children,getScrollContainers:()=>[content,document.scrollingElement].filter(Boolean),
  });
  selection.bindArea(content);
  management=window.SSHIFTManagement.create({getListing:()=>listing,getSelection:()=>selection.getEntries(),select:(entry,options)=>{selection.cancel();selection.select(entry,options);},isBusy:()=>busy,
    beforeMenu:()=>selection.cancel(),beforeDialog:()=>selection.cancel(),
    restoreFocus:()=>{if (listing) content.focus({preventScroll:true});},
    permissionChanged(result,state) {
      if (listing?.context !== state.context) return;
      listing.editable_paths=result.editable_paths.slice(); listing.editable=folderEditable(listing.path); render();
    },
    notice(message,error=false) {status.textContent=message;status.dataset.state=error ? "error" : "success";},
    async headers() {
      if (!token) {
        const response=await fetch("/api/ssh/token",{headers:{"X-SSHIFT-Request":"1"},cache:"no-store"});
        if (!response.ok) throw new Error("로컬 앱 요청을 확인할 수 없습니다."); token=(await response.json()).token;
      }
      return {"X-SSHIFT-Token":token};
    },
    setTransferBusy:setBusy,
    onError(error) {if (error.status === 410 || ['context_expired','connection_lost','timeout','invalid_response','output_limit'].includes(error.code)) invalidateTransfer();},
    invalidateTransfer,
    async listDestination(context,path) {
      let page=await request("/api/files/list",{context,path}), entries=page.entries.slice();
      while (page.more === true) {page=await request("/api/files/list",{context,path,cursor:page.cursor});entries=entries.concat(page.entries);}
      if (listing?.context === context && Array.isArray(page.editable_paths)) { listing.editable_paths=page.editable_paths.slice(); listing.editable=folderEditable(listing.path); }
      return entries;
    },
    async refreshChanged(state) {if(listing?.context === state.context) await load(listing.path,true);},
  });
  management.areaActions(content);
  activity=window.SSHIFTActivity.create({getContext:()=>listing?.context || null,
    send:(context,signal)=>request("/api/files/activity",{context},signal),
    onError(error) {
      if (error.status === 410 || ["context_expired","connection_lost"].includes(error.code)) {
        invalidateTransfer(); status.textContent=error.message; status.dataset.state="error";
      }
    },
  });
  window.addEventListener("sshift:reset", reset);
  window.addEventListener("sshift:validated", (event) => {
    selected = { ...event.detail };
    openButton.hidden = false;
    openButton.disabled = false;
  });
  openButton.addEventListener("click", () => load());
  upButton.addEventListener("click", () => { if (listing && listing.parent !== null) load(listing.parent); });
  refreshButton.addEventListener("click", () => load(listing ? listing.path : ""));
  closeButton.addEventListener("click", () => {
    if (busy) return;
    const connection = selected;
    reset();
    selected = connection;
    openButton.hidden = false;
    openButton.disabled = false;
  });
  sort.addEventListener("change",()=>{persistDisplay();render();});
  direction.addEventListener("click", () => {
    descending = !descending;
    direction.textContent = descending ? L("Descending ↓", "내림차순 ↓") : L("Ascending ↑", "오름차순 ↑");
    persistDisplay();
    render();
  });
  function loseConnection(error) {
    metricsPanel.close();
    terminalPanel.close(false);
    if (listing) forget(listing.context);
    listing = null;
    selection.clear();
    selection.setEntries([]);
    rows.replaceChildren();
    pathNav.replaceChildren();
    byId("browser-root").textContent = "";
    panel.hidden = false;
    openButton.hidden = false;
    openButton.disabled = false;
    status.dataset.state = "error";
    status.textContent = `${error && error.message ? error.message : "서버 연결이 끊겼습니다."} 파일 탐색을 다시 열어 연결하세요.`;
  }
  if (window.SSHIFTMetrics) {
    metricsPanel = window.SSHIFTMetrics.attach({
      headers: async () => {
        if (!token) {
          const response = await fetch("/api/ssh/token", {
            headers: {"X-SSHIFT-Request": "1"}, cache: "no-store",
          });
          if (!response.ok) throw new Error("로컬 앱 요청을 확인할 수 없습니다. 화면을 새로고침하세요.");
          token = (await response.json()).token;
        }
        return {"X-SSHIFT-Token": token};
      },
      getContext: () => listing?.context || null,
      getFilesystems: () => resourceFiles,
      getPartial: () => resourcePartial,
      reloadFilesystems: async () => {
        if (!listing) { resourceFiles = []; resourcePartial = false; return; }
        const data = await request("/api/files/storage", {context: listing.context});
        resourceFiles = Array.isArray(data.storages) ? data.storages : [];
        resourcePartial = data.partial === true;
      },
      onLost: loseConnection,
    });
  }
  byId("open-metrics").addEventListener("click", () => { if (!busy) metricsPanel.open(); });
  byId("open-metrics-nav").addEventListener("click", () => { if (!busy) metricsPanel.open(); });
  if (window.SSHIFTTerminal) {
    terminalPanel = window.SSHIFTTerminal.attach({
      headers: async () => {
        if (!token) {
          const response = await fetch("/api/ssh/token", {
            headers: {"X-SSHIFT-Request": "1"}, cache: "no-store",
          });
          if (!response.ok) throw new Error("로컬 앱 요청을 확인할 수 없습니다. 화면을 새로고침하세요.");
          token = (await response.json()).token;
        }
        return {"X-SSHIFT-Token": token};
      },
      getContext: () => listing?.context || null,
      getPath: () => listing?.path || "",
      isLocalDirect: () => true,
      isTerminalAllowed: () => Boolean(byId("allow-terminal")?.checked),
      onNotice: (msg, isError) => {
        status.textContent = msg;
        status.dataset.state = isError ? "error" : "success";
      },
      onLost: loseConnection,
    });
  }
  byId("open-terminal")?.addEventListener("click", () => {
    if (busy || !listing) return;
    if (!byId("allow-terminal")?.checked) {
      const msg = "웹 터미널이 꺼져 있습니다. 위 SSH 연결 설정에서 '웹 터미널 허용'을 체크하세요.";
      status.textContent = msg;
      status.dataset.state = "error";
      return;
    }
    terminalPanel.open();
  });
  byId("allow-terminal")?.addEventListener("change", () => {
    const termBtn = byId("open-terminal");
    if (termBtn) {
      const allowed = Boolean(byId("allow-terminal")?.checked);
      termBtn.disabled = busy || !listing;
      termBtn.dataset.allowed = String(allowed);
      termBtn.title = allowed ? "웹 터미널 열기" : "연결 설정에서 웹 터미널 허용을 체크하세요";
    }
    if (!byId("allow-terminal")?.checked) terminalPanel.close(true);
  });
})();
