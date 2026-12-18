"use strict";
(() => {
  const L = (en, ko) => (typeof window !== "undefined" && window.SSHIFTI18n) ? window.SSHIFTI18n.tr(en, ko) : ko;
  const $ = (id) => document.getElementById(id);
  const localMode = document.body?.dataset?.clientMode === "local";
  let localToken = null;
  async function authHeaders() {
    if (!localMode) return me ? {"X-SSHIFT-CSRF":me.csrf} : {};
    if (!localToken) {
      const response = await fetch("/api/ssh/token", {headers:{"X-SSHIFT-Request":"1"}, cache:"no-store"});
      if (!response.ok) throw new Error("로컬 SSHIFT 앱을 확인하세요.");
      localToken = (await response.json()).token;
    }
    return {"X-SSHIFT-Token":localToken};
  }
  function syncStorage() {
    const local = $("site-storage").value === "local";
    $("site-file-passwords").hidden = !local;
    for (const id of ["site-file-password", "site-file-confirm"]) $(id).required = local;
    $("site-form").elements.namedItem("private_key").required = local || !editing;
    $("site-storage-help").textContent = local
      ? "" : "SSHIFT 서버 저장은 로그인한 계정이 필요합니다.";
    if (local) $("site-storage-help").textContent = "서버 하나를 파일 하나로 저장합니다. 열기 암호는 SSH 키 암호와 별개이며 복구할 수 없습니다. 파일 탐색은 PC의 로컬 SSHIFT 앱에서 실행하세요.";
    if (localMode && !local) {
      $("site-storage-help").textContent = "SSHIFT 웹 서버에서 계정으로 로그인한 뒤 서버 저장을 사용하세요.";
    }
  }
  const kindLabel = (kind) => ({
    directory: L("Folder", "폴더"),
    file: L("File", "파일"),
    symlink: L("Symlink", "심볼릭 링크"),
    special: L("Special", "특수 파일"),
  }[kind] || kind);
  const sortLabel = (field) => ({
    name: L("Name", "이름"),
    size: L("Size", "크기"),
    mtime_ms: L("Modified", "수정한 날짜"),
    kind: L("Type", "유형"),
  }[field] || field);
  const kinds = {directory:"폴더", file:"파일", symlink:"심볼릭 링크", special:"특수 파일"};
  const names = new Intl.Collator("ko-KR", {numeric:true});
  const sortLabels = {name:"이름", size:"크기", mtime_ms:"수정한 날짜", kind:"유형"};
  const sortChoices = [["sort-name","name"],["sort-size","size"],["sort-mtime","mtime_ms"],["sort-kind","kind"]];
  let me=null, sites=[], editing=null, listing=null, activeSite=null, descending=false, busy=false;
  let history=[], historyIndex=-1, view="details", storageSnapshot=null, listingComplete=true;
  let management=null, transferControls=null;
  let selection=null;
  let modalOpen=false, modalResolve=null;
  let pathComposing=false;
  let activity=null, choiceId=0;
  let metricsPanel={close(){}};
  let terminalPanel={close(){}, open(){}, isOpen:()=>false};
  let choiceCleanups=[];
  function clearChoices() { for (const cleanup of choiceCleanups) cleanup(); choiceCleanups=[]; }
  const explorerPreferenceKey="sshift.explorerDisplay.v1";
  try {
    const saved=JSON.parse(localStorage.getItem(explorerPreferenceKey));
    if (saved && typeof saved === "object") {
      if (Object.hasOwn(sortLabels,saved.sort)) $("file-sort").value=saved.sort;
      if (typeof saved.descending === "boolean") descending=saved.descending;
      if (["details","grid","list"].includes(saved.view)) view=saved.view;
    }
  } catch { /* Display defaults also work with unavailable browser storage. */ }
  function persistDisplay() {
    try { localStorage.setItem(explorerPreferenceKey,JSON.stringify({sort:$("file-sort").value,descending,view})); }
    catch { /* Storage is optional. */ }
  }
  let folderFocusPending=false;
  let searchPointerActive=false, searchBlurPending=false;
  const narrowMedia=(() => {
    try {
      const host=typeof window !== "undefined" && typeof window.matchMedia === "function" ? window : globalThis;
      return typeof host.matchMedia === "function" ? host.matchMedia("(max-width: 760px)") : null;
    } catch { return null; }
  })();
  const narrowScreen=()=>narrowMedia !== null && narrowMedia.matches === true;
  const storagePreferenceKey="sshift.storageVisibility.v1";
  const storageVisibility={hideSystem:true,hideSnap:true};
  try {
    const saved=JSON.parse(localStorage.getItem(storagePreferenceKey));
    if (saved && typeof saved === "object") {
      for (const key of ["hideSystem","hideSnap"]) if (typeof saved[key] === "boolean") storageVisibility[key]=saved[key];
    }
  } catch { /* Browser storage can be disabled; defaults remain usable. */ }
  let folderCache=new Map(), expanded=new Set();
  const treeState=window.SSHIFTFolderTreeState.create();
  let treeGeneration=0, seenTreePaths=new Set(), forgottenTreePaths=new Set(), treeRestoreFailures=new Set();
  const rememberedAccountKey="sshift.rememberedAccount.v1";
  function readRememberedEmail() {
    try {
      const saved=JSON.parse(localStorage.getItem(rememberedAccountKey));
      if (!saved || typeof saved !== "object" || typeof saved.email !== "string") return "";
      const email=saved.email.trim();
      if (!email || email.length > 254 || /[\u0000-\u001f]/.test(email)) return "";
      return email;
    } catch { return ""; }
  }
  function writeRememberedEmail(email) {
    try {
      if (email) localStorage.setItem(rememberedAccountKey, JSON.stringify({email}));
      else localStorage.removeItem(rememberedAccountKey);
    } catch { /* Login continues when browser storage is blocked. */ }
  }
  function persistRememberedAccount() {
    const email=$("email").value.trim();
    writeRememberedEmail($("remember-account").checked && email ? email : "");
  }
  function applyRememberedAccount() {
    const email=readRememberedEmail();
    $("remember-account").checked=Boolean(email);
    if (email) $("email").value=email;
  }
  const sidebarWidthKey="sshift.explorerSidebarWidth.v1";
  const sidebarWidthLimit={min:168,max:480};
  let sidebarWidth=224;
  try {
    const raw=localStorage.getItem(sidebarWidthKey);
    const value=Number(raw);
    if (raw !== null && Number.isFinite(value) && value >= sidebarWidthLimit.min && value <= sidebarWidthLimit.max) sidebarWidth=Math.round(value);
  } catch { /* Width stays at the default when browser storage is blocked. */ }
  const text = (tag, value, cls) => {
    const node=document.createElement(tag); node.textContent=value;
    if (cls) node.className=cls;
    return node;
  };
  const folderEditable=(path)=>typeof path === "string" && Array.isArray(listing?.editable_paths) && listing.editable_paths.includes(path);
  const icon = (kind,path=null) => {
    const node=text("span", "", kind === "drive" ? "drive-icon" : `file-icon ${kind}`);
    node.setAttribute("aria-hidden", "true");
    if (folderEditable(path)) { node.classList.add("folder-editable"); node.title="편집 가능"; node.append(text("span","","folder-edit-badge")); }
    return node;
  };
  const notice = (message, error=false) => {
    $("notice").textContent=message; $("notice").dataset.error=String(error); $("notice").hidden=!message;
  };
  const idle = () => !busy && !modalOpen && !(management && management.dialogOpen());
  function bytes(value) {
    if (value === null || value === undefined) return "—";
    if (value < 1024) return `${value.toLocaleString("ko-KR")} B`;
    const units=["KiB","MiB","GiB","TiB","PiB","EiB"];
    let amount=value/1024, index=0;
    while (amount >= 1024 && index < units.length-1) { amount/=1024; index++; }
    return `${amount.toLocaleString("ko-KR", {maximumFractionDigits:1})} ${units[index]}`;
  }
  const absolutePath = (path) => `${listing.root.replace(/\/$/, "")}/${path}`.replace(/\/$/, "") || "/";
  function relativeFromInput(raw) {
    if (!listing) return null;
    const root=listing.root && listing.root !== "/" ? listing.root.replace(/\/$/, "") : "/";
    let value=String(raw ?? "").trim();
    if (!value) return null;
    if (!value.startsWith("/")) {
      const base=absolutePath(listing.path);
      value=`${base === "/" ? "" : base}/${value}`;
    }
    const parts=[];
    for (const part of value.split("/")) {
      if (part === "" || part === ".") continue;
      if (part === "..") {
        if (!parts.length) return null;
        parts.pop();
        continue;
      }
      parts.push(part);
    }
    const absolute=parts.length ? `/${parts.join("/")}` : "/";
    let relative;
    if (root === "/") relative=parts.join("/");
    else if (absolute === root) relative="";
    else if (absolute.startsWith(`${root}/`)) relative=absolute.slice(root.length + 1);
    else return null;
    if (relative && relative.split("/").some((part)=>!part || part === "." || part === "..")) return null;
    let size=0;
    for (const char of relative) {
      const code=char.codePointAt(0);
      size += code < 0x80 ? 1 : code < 0x800 ? 2 : code < 0x10000 ? 3 : 4;
    }
    return size > 1024 ? null : relative;
  }
  function setSearchExpanded(open) {
    searchBlurPending=false;
    $("search-box").dataset.expanded=String(open);
    $("search-toggle").setAttribute("aria-expanded",String(open));
    $("search-toggle").setAttribute("aria-label",open ? "검색 접기" : "현재 폴더 검색");
    $("search-toggle").title=open ? "검색 접기" : "현재 폴더 검색";
    $("file-search").hidden=!open;
    if (!open) $("file-search").value="";
  }
  function resetBrowser() {
    metricsPanel.close();
    terminalPanel.close(false);
    activity?.reset();
    if (management) management.reset();
    if (selection) { selection.clear(); selection.setEntries([]); }
    closeFolderPicker(false);
    listing=null; activeSite=null; history=[]; historyIndex=-1; storageSnapshot=null;
    listingComplete=true;
    pathComposing=false;
    folderCache=new Map(); expanded=new Set();
    treeGeneration++; treeState.reset();
    seenTreePaths=new Set(); forgottenTreePaths=new Set(); treeRestoreFailures=new Set();
    $("file-panel").hidden=true; $("sites-panel").hidden=false;
    for (const id of ["file-rows","file-grid","folder-tree"]) $(id).replaceChildren();
    $("path-input").value=""; $("file-status").textContent="";
    $("folder-tree-section").hidden=true;
    setSearchExpanded(false); $("file-feedback").hidden=true; $("selection-status").textContent="";
    closeCombos(); renderServerNav(); syncNavigation();
  }
  function loggedOut() {
    clearChoices();
    me=null; sites=[]; editing=null; resetBrowser();
    $("workspace").hidden=true; $("auth-panel").hidden=false; $("welcome").hidden=false;
    $("identity").textContent="이메일로 시작하세요"; $("account-button").hidden=true;
    $("service-settings").hidden=true; $("restart-service").hidden=true;
    $("restart-status").textContent=""; $("restart-status").hidden=true;
    $("site-form").reset(); $("site-editor").hidden=true; $("account-panel").hidden=true;
    $("sites-list").replaceChildren(); $("users-list").replaceChildren();
  }
  async function api(path, data) {
    const generation=treeGeneration;
    if (localMode) {
      if (path === "/api/sites") { path = "/api/vault/list"; data = {}; }
      else if (path.startsWith("/api/sites/")) path = path.replace("/api/sites/", "/api/vault/sites/");
    }
    const headers={Accept:"application/json", ...await authHeaders()};
    if (data !== undefined) {
      headers["Content-Type"]="application/json";
      if (me && !localMode) headers["X-SSHIFT-CSRF"]=me.csrf;
    }
    const controller=new AbortController(), timer=setTimeout(() => controller.abort(), 25000);
    try {
      const response=await fetch(path, {method:data === undefined ? "GET" : "POST", headers,
        body:data === undefined ? undefined : JSON.stringify(data), credentials:"same-origin", cache:"no-store", signal:controller.signal});
      let result;
      try { result=await response.json(); } catch { result=null; }
      if (!response.ok || !result || typeof result !== "object" || result.status === "error") {
        if (response.status === 401 && me && generation === treeGeneration) loggedOut();
        const fileRequest=path.startsWith("/api/files/");
        const fatalMessages={connection_lost:"서버 연결이 끊겼습니다.",
          timeout:"서버 응답 시간이 초과되어 연결을 종료했습니다.",
          invalid_response:"서버 응답을 확인하지 못해 연결을 종료했습니다.",
          output_limit:"서버 응답이 제한을 초과하여 연결을 종료했습니다.",
          ssh_failed:"서버 연결 요청에 실패했습니다."};
        const fatal=fileRequest && result && Object.hasOwn(fatalMessages,result.code);
        const currentRequest=generation === treeGeneration && data?.context === listing?.context;
        if (currentRequest && (fileRequest && response.status === 410 || fatal)) resetBrowser();
        const fallback={401:"로그인 상태를 확인하세요.", 403:"요청 권한을 확인하고 화면을 새로고침하세요.",
          410:"탐색 정보가 만료되었습니다. 서버에서 파일 탐색을 다시 여세요.",
          502:"서버 연결 요청에 실패했습니다. SSH 호스트 키·접속 계정·네트워크를 확인하세요.",
          503:"서버가 일시적으로 요청을 처리할 수 없습니다.", 504:"서버 응답 시간이 초과되었습니다."};
        const message=fatal ? `${fatalMessages[result.code]} 파일 탐색을 다시 열어 연결하세요.`
          : result && typeof result.message === "string" && result.message
            ? result.message : `${fallback[response.status] || "서버 요청을 완료하지 못했습니다."} (HTTP ${response.status})`;
        const error=new Error(message); error.status=response.status; throw error;
      }
      return result;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("응답 시간이 초과되었습니다. 다시 시도하세요.");
      throw error;
    } finally { clearTimeout(timer); }
  }
  async function action(work) {
    if (busy || modalOpen) return;
    selection?.cancel();
    busy=true;
    let failed=false;
    const focused=document.activeElement;
    const pickerFocus=$("folder-picker").open && focused && $("mobile-folder-tree").contains(focused) ? {...focused.dataset} : null;
    if ($("folder-picker").open) {
      $("folder-picker-feedback").textContent="폴더를 불러오는 중…"; $("folder-picker-feedback").hidden=false;
    }
    const controls=[...document.querySelectorAll("button,input,textarea,select")].filter((node)=>node.id !== "close-folder-picker");
    const states=controls.map((node)=>node.disabled);
    controls.forEach((node)=>{node.disabled=true;});
    try { await work(); } catch (error) {
      failed=true; notice(error.message || "다시 시도하세요.", true);
      if ($("folder-picker").open) {
        $("folder-picker-feedback").textContent=`${error.message || "폴더를 불러오지 못했습니다."} 다시 시도하세요.`;
        $("folder-picker-feedback").hidden=false;
      }
    } finally {
      if (!failed) $("folder-picker-feedback").hidden=true;
      controls.forEach((node,i)=>{node.disabled=states[i];}); busy=false; syncNavigation();
      if (pickerFocus && $("folder-picker").open) restoreFolderTreeFocus(pickerFocus);
    }
  }
  const button = (label, work, cls="") => {
    const node=text("button", label, cls); node.type="button";
    node.addEventListener("click", ()=>action(work)); return node;
  };
  function askModal({title, message, confirmLabel}) {
    closeFolderPicker(false);
    return new Promise((resolve) => {
      modalResolve=resolve; modalOpen=true;
      $("modal-title").textContent=title; $("modal-message").textContent=message;
      $("modal-confirm").textContent=confirmLabel || "확인"; $("modal").hidden=false;
      if (typeof $("modal-confirm").focus === "function") $("modal-confirm").focus();
    });
  }
  function closeModal(result) {
    const resolve=modalResolve; modalResolve=null; modalOpen=false; $("modal").hidden=true;
    if (resolve) resolve(result);
  }
  async function restartService() {
    if (busy || modalOpen || !me || me.role !== "admin") return;
    busy=true; $("restart-service").disabled=true;
    $("restart-status").hidden=false; $("restart-status").textContent="재시작을 요청하는 중…";
    try {
      const accepted=await api("/api/service/restart",{});
      const job=accepted.job;
      if (typeof job !== "string" || !/^[0-9a-f]{32}$/.test(job)) throw new Error("재시작 작업을 확인하지 못했습니다.");
      resetBrowser();
      $("restart-status").textContent="재시작 확인 중…";
      for (let attempt=0; attempt<90; attempt++) {
        try {
          const progress=await api(`/api/service/restarts/${job}`);
          if (progress.state === "success") {
            notice("SSHIFT 웹 서비스를 다시 시작했습니다."); $("restart-status").textContent="SSHIFT 웹 서비스를 다시 시작했습니다."; return;
          }
          if (progress.state === "failed") {
            const message=typeof progress.message === "string" && progress.message ? progress.message : "재시작에 실패했습니다.";
            notice(message,true); $("restart-status").textContent=message; return;
          }
          $("restart-status").textContent="재시작 확인 중…";
        } catch (error) {
          if (error.status === 401 || error.status === 403) throw error;
        }
        await new Promise((resolve)=>setTimeout(resolve,1000));
      }
      notice("재시작 상태를 확인하지 못했습니다.",true);
      $("restart-status").textContent="재시작 상태를 확인하지 못했습니다.";
    } catch (error) {
      const message=error.message || "재시작을 시작하지 못했습니다.";
      notice(message,true); $("restart-status").textContent=message;
    } finally { busy=false; $("restart-service").disabled=false; syncNavigation(); }
  }
  function confirmThen(prompt, work) {
    if (!idle()) return;
    closeCombos();
    askModal(prompt).then((ok) => { if (ok) action(work); });
  }
  function syncNavigation() {
    $("back-folder").disabled=busy || !listing || historyIndex <= 0;
    $("forward-folder").disabled=busy || !listing || historyIndex >= history.length-1;
    $("up-folder").disabled=busy || !listing || listing.path === "";
    $("path-input").disabled=busy || !listing;
    $("open-folder-tree").disabled=busy || !listing || !activeSite;
    $("open-metrics").disabled=busy || !listing;
    const termBtn=$("open-terminal");
    if (termBtn) {
      const allowed=Boolean(activeSite?.terminal_enabled);
      termBtn.disabled=busy || !listing || !activeSite;
      termBtn.dataset.allowed=String(allowed);
      termBtn.title=allowed ? "웹 터미널" : "사이트 설정에서 웹 터미널 허용이 필요합니다";
      termBtn.setAttribute("aria-label", allowed ? "웹 터미널" : "웹 터미널 (허용 필요)");
    }
    if (management) management.sync();
    if (folderFocusPending && !busy) {
      folderFocusPending=false;
      if (listing && narrowScreen()) $("open-folder-tree").focus();
    }
  }
  async function loadAccount() {
    me=localMode ? {id:"local",email:L("Local file · No account", "로컬 파일 · 계정 없이 사용 중"),display_name:"",role:"local"} : (await api("/api/account")).account;
    $("identity").textContent=me.email; $("display-name").value=me.display_name;
    $("auth-panel").hidden=true; $("welcome").hidden=true; $("workspace").hidden=false;
    $("account-button").hidden=localMode; $("admin-panel").hidden=me.role !== "admin";
    if (localMode) { $("vault-controls").hidden=false; $("guest-local-site").hidden=true; }
    $("service-settings").hidden=me.role !== "admin"; $("restart-service").hidden=me.role !== "admin";
    $("code").value=""; $("code-form").hidden=true;
    await loadSites(); if (me.role === "admin") await loadUsers();
  }
  function renderServerNav() {
    const name=activeSite ? activeSite.name : "";
    $("open-folder-tree").title=name ? `${name} · 폴더 트리 열기` : "폴더 트리 열기";
    $("open-folder-tree").setAttribute("aria-label",name ? `${name} · 폴더 트리 열기` : "폴더 트리 열기");
    $("server-nav").replaceChildren();
    for (const site of sites) {
      const node=text("button", "", "sidebar-link"); node.type="button";
      node.append(icon("drive"), text("span",site.name));
      node.addEventListener("click", ()=>selectServer(site));
      if (activeSite && activeSite.id === site.id) node.setAttribute("aria-current","location");
      $("server-nav").append(node);
    }
  }
  function selectServer(site) {
    confirmThen({
      title:L("Select Server", "서버 선택"), confirmLabel:L("Connect", "접속"),
      message:L(
        `Connect to ${site.name} to manage files and folders in ${site.root}.\n\nVerify the host key fingerprint:\n${site.fingerprint}`,
        `${site.name} 서버에 접속해 ${site.root}의 파일과 폴더를 관리합니다.\n\n호스트 키 지문을 확인하세요.\n${site.fingerprint}`
      ),
    }, ()=>openSite(site));
  }
  async function loadSites() {
    sites=(await api("/api/sites")).sites;
    $("sites-empty").hidden=sites.length !== 0; $("sites-list").replaceChildren(); renderServerNav();
    for (const site of sites) {
      const card=document.createElement("article"); card.className="site-card";
      card.append(text("h3",site.name),icon("drive"),text("code",`${site.username}@${site.host}:${site.port}`),
        text("p",site.root,"help"),text("code",site.fingerprint,"fingerprint"));
      const select=text("button","","site-card-select"); select.type="button";
      select.setAttribute("aria-label",`${site.name} 서버 선택`);
      select.addEventListener("click",()=>selectServer(site));
      const actions=document.createElement("div"); actions.className="site-actions";
      const diagnose=text("button","연결 확인"); diagnose.type="button";
      diagnose.addEventListener("click", ()=>confirmThen({
        title:"연결 확인", confirmLabel:"진단",
        message:`확인한 호스트 키: ${site.fingerprint}\n${site.host}에 SSH 진단을 실행할까요?`,
      }, async()=>{ notice((await api(`/api/sites/${site.id}/diagnose`,{})).message); }));
      const archive=text("button","보관"); archive.type="button";
      archive.addEventListener("click", ()=>confirmThen({
        title:"보관", confirmLabel:"보관",
        message:`${site.name}을 연결 목록에서 보관할까요? 저장 정보는 보존됩니다.`,
      }, async()=>{
        await api(`/api/sites/${site.id}/archive`,{}); await closeFiles(); await loadSites(); notice("연결 사이트를 보관했습니다.");
      }));
      if (localMode) actions.append(diagnose, button("파일 잠금", async()=>{
        await api("/api/vault/lock", {site:site.id});
        if (activeSite?.id === site.id) resetBrowser();
        await loadSites(); notice("서버 파일을 잠그고 해당 연결을 종료했습니다.");
      }));
      else actions.append(diagnose,button("수정",async()=>edit(site)),archive);
      card.append(select,actions); $("sites-list").append(card);
    }
  }
  function edit(site) {
    closeFolderPicker(false);
    editing=site ? site.id : null; $("site-form").reset();
    for (const field of ["name","host","port","username","root","host_key"]) {
      if (site) $("site-form").elements.namedItem(field).value=site[field];
    }
    const termField=$("site-form").elements.namedItem("terminal_enabled");
    if (termField) termField.checked=Boolean(site?.terminal_enabled);
    $("site-storage").value=localMode || !me ? "local" : "server";
    $("site-storage").disabled=Boolean(site);
    syncStorage();
    if (!me) { $("workspace").hidden=false; $("sites-panel").hidden=true; }
    $("editor-title").textContent=site ? "연결 사이트 수정" : "연결 사이트 등록";
    $("site-editor").hidden=false; $("account-panel").hidden=true;
  }
  async function closeFiles() {
    const previous=listing; resetBrowser();
    $("site-editor").hidden=true; $("account-panel").hidden=true;
    if (previous) {
      try { await api("/api/files/close",{context:previous.context}); }
      catch (error) { if (me && error.status !== 410) notice(error.message,true); }
    }
  }
  function commitHistory(path, previous, targetIndex) {
    if (targetIndex !== null) historyIndex=targetIndex;
    else if (history[historyIndex] !== path) { history=history.slice(0,historyIndex+1); history.push(path); historyIndex=history.length-1; }
    if (previous.path !== path || previous.context !== listing.context) { setSearchExpanded(false); selection.clear(); }
    expanded.add(path || "");
    treeRestoreFailures.delete(path || "");
  }
  async function nextPages(first, onPage, directories=false) {
    if (!Array.isArray(first.entries)) throw new Error("폴더 목록을 확인하지 못했습니다.");
    let entries=first.entries.slice(), page=first;
    const request=(cursor)=>directories ? {context:first.context,path:page.path,cursor,directories:true} : {context:first.context,path:page.path,cursor};
    while (page.more === true) {
      if (onPage) onPage(entries);
      const cursor=page.cursor;
      if (typeof cursor !== "string" || !/^[A-Za-z0-9_-]{32}$/.test(cursor)) {
        const error=new Error("이어서 받을 목록이 없습니다. 폴더를 다시 여세요.");
        error.partialListing=entries.length > 0; throw error;
      }
      try { page=await api("/api/files/list",request(cursor)); }
      catch (error) { error.partialListing=entries.length > 0; throw error; }
      if (!Array.isArray(page.entries)) {
        const error=new Error("폴더 목록을 확인하지 못했습니다.");
        error.partialListing=entries.length > 0; throw error;
      }
      const before=entries.length;
      entries=entries.concat(page.entries);
      // A folder-only page may skip files without finding a folder; the server cursor still advances.
      if (page.more === true && entries.length === before && !directories) {
        const error=new Error("이어서 받을 목록이 없습니다. 폴더를 다시 여세요.");
        error.partialListing=entries.length > 0; throw error;
      }
    }
    const done=Object.assign({}, page, {entries});
    delete done.more; delete done.cursor;
    return done;
  }
  function showPartial(error) {
    const message=`나머지 목록을 불러오지 못했습니다. 받은 항목만 표시합니다. ${error.message || ""}`.trim();
    $("file-feedback").textContent=message; $("file-feedback").hidden=false; notice(message, true); renderFiles();
  }
  async function openSite(site) {
    await closeFiles();
    const generation=treeGeneration;
    const result=await api(`/api/sites/${site.id}/open`,{});
    if (generation !== treeGeneration) return;
    listing=result; activeSite=site; history=[result.path || ""]; historyIndex=0;
    listingComplete=result.more !== true;
    await treeState.open({mode:localMode ? "local" : "hosted",owner:localMode ? null : me?.id,
      site:localMode ? null : site.id,host:site.host,port:site.port,username:site.username,
      root:result.root,fingerprint:site.fingerprint});
    if (generation !== treeGeneration || listing?.context !== result.context) return;
    $("site-editor").hidden=true; $("sites-panel").hidden=true; $("file-panel").hidden=false;
    renderServerNav(); renderFiles(); notice("");
    if (result.more === true) {
      try {
        const complete=await nextPages(result,(entries)=>{
          if (!listing || generation !== treeGeneration) return;
          listing=Object.assign({}, listing, {entries:entries.slice()});
          $("file-feedback").textContent=`${entries.length}개를 불러왔습니다. 이어서 받는 중…`;
          $("file-feedback").hidden=false; renderFiles();
        });
        if (!listing || generation !== treeGeneration) return;
        listing=complete; listingComplete=true;
        $("file-feedback").hidden=true; renderFiles();
      } catch (error) {
        if (generation !== treeGeneration && listing) return;
        if (!listing || !error.partialListing) throw error;
        showPartial(error);
      }
    }
    await loadStorage();
    if (!listing || generation !== treeGeneration) return;
    const locationWarning=await restoreSelectedFolder();
    if (!listing || generation !== treeGeneration) return;
    await restoreKnownTreeStates();
    await restoreExpandedBranches(treeRoots().map((item)=>item.path));
    await persistTreeState();
    if (locationWarning && listing && generation === treeGeneration) {
      notice(locationWarning,true);
      $("file-feedback").textContent=locationWarning; $("file-feedback").hidden=false;
    }
  }
  async function restoreSelectedFolder() {
    const context=listing.context, generation=treeGeneration;
    const current=()=>listing?.context === context && generation === treeGeneration;
    const saved=await treeState.selection();
    if (!current() || !saved || saved.depth === 0) return "";
    const warning="마지막 폴더를 복원하지 못해 루트에서 시작합니다.";
    if (!listingComplete) return warning;
    let restored=listing, complete=true;
    $("file-feedback").textContent="마지막 폴더를 복원하는 중…"; $("file-feedback").hidden=false;
    try {
      for (let level=0; level<saved.depth; level++) {
        const paths=restored.entries.filter((entry)=>entry.kind === "directory" && typeof entry.path === "string"
          && entry.path !== "" && entry.path.split("/").slice(0,-1).join("/") === restored.path).map((entry)=>entry.path);
        const path=await saved.match(paths,level);
        if (!current()) return "";
        if (path === null) return warning;
        const last=level === saved.depth-1;
        // Parents only need their subfolders; the restored folder shows its first page at once.
        const first=await api("/api/files/list",last ? {context,path} : {context,path,directories:true});
        if (!current()) return "";
        if (!Array.isArray(first.entries)) throw new Error("폴더 목록을 확인하지 못했습니다.");
        const full=last ? first : await nextPages(first,null,true);
        if (!current()) return "";
        if (full.context !== context || full.path !== path) throw new Error("폴더 목록을 확인하지 못했습니다.");
        if (last) {
          complete=first.more !== true;
          restored=Object.assign({}, first, {entries:first.entries.slice()});
          delete restored.more; delete restored.cursor;
        } else {
          rememberDirectories(full.path,full.entries);
          restored=full;
        }
      }
      // Restoring a location changes the file pane, never the saved tree folds.
      listing=restored; listingComplete=complete; history=[restored.path]; historyIndex=0;
      setSearchExpanded(false); selection.clear();
      if (complete) $("file-feedback").hidden=true;
      else {
        $("file-feedback").textContent=`처음 ${restored.entries.length}개만 표시합니다. 전체 목록은 새로고침하거나 폴더를 다시 열면 받습니다.`;
        $("file-feedback").hidden=false;
      }
      renderFiles();
      return "";
    } catch (error) {
      if (!current()) {
        if (!listing && generation !== treeGeneration) throw error;
        return "";
      }
      return warning;
    }
  }
  async function persistSelectedFolder() {
    if (!listing) return;
    const generation=treeGeneration;
    await treeState.select(listing.path || "");
    if (listing && generation === treeGeneration) await persistTreeState();
  }
  async function navigate(path, targetIndex=null) {
    if (!listing) return;
    const previous=listing;
    const generation=treeGeneration, previousComplete=listingComplete;
    let committed=false;
    $("file-feedback").textContent="폴더를 불러오는 중…"; $("file-feedback").hidden=false;
    try {
      const first=await api("/api/files/list",{context:previous.context,path});
      if (!listing || generation !== treeGeneration) return;
      listing=Object.assign({}, first, {entries:Array.isArray(first.entries) ? first.entries.slice() : []});
      listingComplete=first.more !== true;
      delete listing.more; delete listing.cursor;
      commitHistory(first.path || path, previous, targetIndex);
      committed=true; renderFiles();
      if (first.more === true) {
        $("file-feedback").textContent=`${listing.entries.length}개를 불러왔습니다. 이어서 받는 중…`;
        $("file-feedback").hidden=false;
        const complete=await nextPages(first,(entries)=>{
          if (!listing || generation !== treeGeneration) return;
          listing=Object.assign({}, listing, {entries:entries.slice()});
          $("file-feedback").textContent=`${entries.length}개를 불러왔습니다. 이어서 받는 중…`;
          renderFiles();
        });
        if (!listing || generation !== treeGeneration) return;
        listing=complete; listingComplete=true;
      }
      $("file-feedback").hidden=true; notice(""); renderFiles();
      await persistSelectedFolder();
    } catch (error) {
      if (generation !== treeGeneration && listing) return;
      if (committed && listing) { showPartial(error); await persistSelectedFolder(); return; }
      if (!committed && listing) {
        listing=previous; listingComplete=previousComplete; renderFiles();
        $("file-feedback").textContent=`${error.message} 이전 목록을 표시합니다.`; $("file-feedback").hidden=false;
      }
      throw error;
    }
  }
  function selectionChanged(entries, primary) {
    for (const row of $("file-rows").children) row.setAttribute("aria-selected",String(selection.has(row.dataset.entry)));
    for (const wrap of $("file-grid").children) wrap.children[0].setAttribute("aria-pressed",String(selection.has(wrap.dataset.entry)));
    const openHint=opensFolderOnClick()
      ? L("Click a folder to open", "폴더를 눌러 여세요")
      : L("Double-click or press Enter to open a folder", "폴더를 더블클릭하거나 Enter를 눌러 여세요");
    $("selection-status").textContent=entries.length > 1
      ? L(`${entries.length} selected`, `${entries.length}개 선택`)
      : primary ? `${primary.name} · ${kindLabel(primary.kind)}${primary.kind === "file" ? " · "+bytes(primary.size) : ""}` : openHint;
    if (management) management.sync();
  }
  function opensFolderOnClick() {
    return narrowScreen();
  }
  function entryEvents(node, entry) {
    node.dataset.entry=entry.name;
    node.addEventListener("click",(event)=>{
      if (!management.allowClick(event) || !selection.allowClick(event) || !idle()) return;
      if (entry.path !== null && opensFolderOnClick() && !event.ctrlKey && !event.metaKey && !event.shiftKey) { action(()=>navigate(entry.path)); return; }
      selection.click(event,entry);
    });
    node.addEventListener("dblclick",(event)=>{
      if (!management.allowClick(event) || !selection.allowClick(event) || !idle() || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (entry.path !== null && !opensFolderOnClick()) action(()=>navigate(entry.path));
      else if (entry.kind === "file") management.openEditor(entry,node);
    });
    node.addEventListener("keydown",(event)=>{
      if (event.key === "Enter" && entry.path !== null) { event.preventDefault(); action(()=>navigate(entry.path)); }
      else if (event.key === "Enter" && entry.kind === "file" && idle()) {event.preventDefault();management.openEditor(entry,node);}
      selection.key(event,entry);
    });
  }
  function syncControls() {
    const field=sortLabels[$("file-sort").value] ? $("file-sort").value : "name";
    $("file-sort").value=field;
    $("file-sort-label").textContent=sortLabel(field); $("file-sort-arrow").textContent=descending ? "↓" : "↑";
    const direction=descending ? L("Descending", "내림차순") : L("Ascending", "오름차순");
    $("file-sort-button").title=`${sortLabel(field)} · ${direction}`;
    $("file-sort-button").setAttribute("aria-label",`${sortLabel(field)} ${descending ? "↓" : "↑"} · ${direction}`);
    $("sort-ascending").checked=!descending; $("sort-descending").checked=descending;
    for (const [id,value] of sortChoices) $(id).setAttribute("aria-selected", String(value === field));
    const viewLabels={details:L("Details", "자세히"), grid:L("Icons", "아이콘"), list:L("List", "목록")};
    if (!viewLabels[view]) view="details";
    $("view-button").textContent=viewLabels[view];
    $("view-button").title=viewLabels[view];
    $("view-details").setAttribute("aria-selected", String(view === "details"));
    $("view-grid").setAttribute("aria-selected", String(view === "grid"));
    $("view-list").setAttribute("aria-selected", String(view === "list"));
    $("details-view").hidden=view !== "details";
    $("file-grid").hidden=view === "details";
    $("file-grid").className=view === "list" ? "file-grid list" : "file-grid";
    $("file-grid").setAttribute("aria-label",view === "list" ? "파일 목록 보기" : "파일 아이콘 보기");
    $("file-content").dataset.view=view;
  }
  function closeCombos() {
    document.dispatchEvent(new Event("sshift:settings-choice"));
    for (const [menu,control] of [["file-sort-menu","file-sort-button"],["view-menu","view-button"]]) {
      $(menu).hidden=true; $(control).setAttribute("aria-expanded","false");
    }
  }
  function toggleMenu(menu, control) {
    if (!idle()) return;
    const open=$(menu).hidden; closeCombos();
    if (open) { $(menu).hidden=false; $(control).setAttribute("aria-expanded","true"); }
  }
  function chooseSort(value) {
    $("file-sort").value=value; closeCombos();
    persistDisplay();
    if (listing) renderFiles(); else syncControls();
  }
  function chooseDirection(next) {
    descending=next; closeCombos();
    persistDisplay();
    if (listing) renderFiles(); else syncControls();
    $("file-sort-button").focus();
  }
  function chooseView(next) {
    view=next; closeCombos();
    persistDisplay();
    if (listing) renderFiles(); else syncControls();
  }
  function storageHiddenKind(item) {
    // The approved root remains visible, even when it is a system or Snap folder.
    if (!item.path) return "";
    const path=absolutePath(item.path);
    const under=(base)=>path === base || path.startsWith(base+"/");
    const snap=item.filesystem === "squashfs" && ["/snap","/var/lib/snapd/snap"].some(under);
    const system=!snap && ["/boot","/dev","/proc","/sys","/run"].some(under);
    if (snap && storageVisibility.hideSnap) return "snap";
    if (system && storageVisibility.hideSystem) return "system";
    return "";
  }
  function visibleStorages() {
    if (!listing || !storageSnapshot) return [];
    return storageSnapshot.storages.filter((item)=>!storageHiddenKind(item));
  }
  function rememberDirectories(path, entries, complete=true) {
    const directories=entries.filter((entry)=>entry.path !== null).map((entry)=>({name:entry.name,path:entry.path})).sort((a,b)=>names.compare(a.name,b.name));
    const previous=folderCache.get(path) || [];
    const next=new Set(directories.map((entry)=>entry.path));
    if (complete) for (const entry of previous) if (!next.has(entry.path)) forgetBranch(entry.path);
    const retained=complete ? [] : previous.filter((entry)=>!next.has(entry.path));
    folderCache.set(path, [...retained,...directories].sort((a,b)=>names.compare(a.name,b.name)));
  }
  function forgetBranch(path) {
    const prefix=`${path}/`;
    for (const key of knownTreePaths()) if (key === path || key.startsWith(prefix)) {
      forgottenTreePaths.add(key); treeRestoreFailures.delete(key);
    }
    for (const key of [...folderCache.keys()]) if (key === path || key.startsWith(prefix)) folderCache.delete(key);
    for (const key of [...expanded]) if (key === path || key.startsWith(prefix)) expanded.delete(key);
  }
  function knownTreePaths() {
    const paths=new Set([...(storageSnapshot?.storages || []).map((item)=>item.path),
      ...treeRoots().map((item)=>item.path),...expanded,...forgottenTreePaths]);
    for (const [path,children] of folderCache) {
      paths.add(path);
      for (const entry of children) paths.add(entry.path);
    }
    return paths;
  }
  async function restoreKnownTreeStates() {
    const generation=treeGeneration;
    const paths=[...knownTreePaths()].filter((path)=>!seenTreePaths.has(path) && !forgottenTreePaths.has(path));
    const restored=await treeState.restore(paths);
    if (!listing || generation !== treeGeneration) return;
    for (const path of paths) seenTreePaths.add(path);
    for (const path of restored) if (!treeRestoreFailures.has(path)) expanded.add(path);
    renderTree();
  }
  async function persistTreeState() {
    const generation=treeGeneration;
    await restoreKnownTreeStates();
    if (!listing || generation !== treeGeneration) return;
    await treeState.save(new Set([...expanded].filter((path)=>!treeRestoreFailures.has(path))),
      new Set([...knownTreePaths()].filter((path)=>!treeRestoreFailures.has(path))));
  }
  async function restoreExpandedBranches(paths) {
    const context=listing?.context, generation=treeGeneration, queue=[...paths], visited=new Set();
    const hiddenRoots=(storageSnapshot?.storages || []).filter((item)=>storageHiddenKind(item)).map((item)=>item.path);
    const under=(path,root)=>path === root || path.startsWith(root+"/");
    const explicitHidden=paths.filter((path)=>hiddenRoots.some((root)=>under(path,root)));
    let warning="";
    while (queue.length && listing?.context === context && generation === treeGeneration) {
      const path=queue.shift();
      if (visited.has(path) || !expanded.has(path) || treeRestoreFailures.has(path)) continue;
      if (hiddenRoots.some((root)=>under(path,root)) && !explicitHidden.some((root)=>under(path,root))) continue;
      visited.add(path);
      try {
        // A partially shown current folder may hide subfolders beyond its first page.
        if (!folderCache.has(path) || (listing.path === path && !listingComplete)) await loadBranch(path);
        if (listing?.context !== context || generation !== treeGeneration) return;
        await restoreKnownTreeStates();
        queue.push(...childDirectories(path).map((entry)=>entry.path));
      } catch (error) {
        if (!listing || listing.context !== context || generation !== treeGeneration) throw error;
        expanded.delete(path); treeRestoreFailures.add(path);
        warning=`일부 폴더의 펼침 상태를 복원하지 못했습니다. ${error.message}`;
      }
    }
    renderTree();
    if (warning) {
      notice(warning,true);
      if ($("folder-picker").open) {
        $("folder-picker-feedback").textContent=warning; $("folder-picker-feedback").hidden=false;
      }
    }
  }
  function revealPath(path) {
    const owner=treeRoots().map((item)=>item.path).filter((root)=>!root || path === root || path.startsWith(root+"/"))
      .sort((a,b)=>b.length-a.length)[0] || "";
    expanded.add(owner);
    let accumulated=owner;
    for (const part of path.slice(owner ? owner.length+1 : 0).split("/").filter(Boolean)) {
      accumulated=accumulated ? `${accumulated}/${part}` : part;
      expanded.add(accumulated);
    }
  }
  function childDirectories(path) {
    const roots=new Set(visibleStorages().map((item)=>item.path));
    return (folderCache.get(path) || []).filter((entry)=>!roots.has(entry.path));
  }
  function capacityText(item) {
    if (!item || item.status !== "ok" || typeof item.total !== "number" || typeof item.used !== "number" || item.total <= 0) return "";
    const percent=Math.round((item.used / item.total) * 100);
    return `${bytes(item.used)} / ${bytes(item.total)} [${percent}%]`;
  }
  function treeRoots() {
    const items=visibleStorages();
    const rootLabel = L("Root storage", "루트 스토리지");
    if (items.length) return items.map((item)=>{
      const name=item.path ? item.path.split("/").at(-1) : rootLabel;
      return {path:item.path, label:item.status === "ok" ? name : `${name} · ${L("Capacity unavailable", "용량 조회 불가")}`, kind:"drive", capacity:capacityText(item)};
    });
    if (listing) return [{path:"", label:rootLabel, kind:"drive"}];
    return [];
  }
  async function loadBranch(path) {
    const context=listing.context, generation=treeGeneration;
    // The tree only needs subfolders, so the server skips file names of large folders.
    const feedback=$("file-feedback"), prior={text:feedback.textContent, hidden:feedback.hidden};
    let progress="";
    const first=await api("/api/files/list",{context,path,directories:true});
    const full=await nextPages(first,(entries)=>{
      if (!listing || listing.context !== context || generation !== treeGeneration) return;
      progress=`하위 폴더 ${entries.length}개를 찾았습니다. 이어서 확인하는 중…`;
      feedback.textContent=progress; feedback.hidden=false;
    },true);
    if (!listing || listing.context !== context || generation !== treeGeneration) return;
    rememberDirectories(full.path, full.entries);
    await restoreKnownTreeStates();
    if (!listing || listing.context !== context || generation !== treeGeneration) return;
    // Put back what the file pane showed before, such as a partial-listing notice.
    if (progress && feedback.textContent === progress) { feedback.textContent=prior.text; feedback.hidden=prior.hidden; }
    renderTree();
  }
  function toggleTree(path) {
    if (!listing || busy) return;
    treeRestoreFailures.delete(path);
    if (expanded.has(path)) { expanded.delete(path); renderTree(); action(persistTreeState); return; }
    expanded.add(path); renderTree();
    action(async()=>{
      try {
        if (listing.path === path) await navigate(path);
        else if (!folderCache.has(path)) await loadBranch(path);
        await restoreExpandedBranches([path]);
        await persistTreeState();
      }
      catch (error) {
        expanded.delete(path); await persistTreeState(); renderTree();
        if ($("file-feedback").textContent.includes("이어서 받는 중")) $("file-feedback").hidden=true;
        throw error;
      }
    });
  }
  function renderTreeNode(path, label, kind, capacity="") {
    const node=document.createElement("div");
    node.className="tree-node"; node.dataset.path=path; node.setAttribute("role","treeitem");
    const known=folderCache.has(path);
    const children=known ? childDirectories(path) : [];
    const expandable=!known || children.length > 0;
    const open=expandable && expanded.has(path);
    node.setAttribute("aria-expanded", String(open));
    const row=document.createElement("div"); row.className="tree-row";
    if (expandable) {
      const toggle=text("button", open ? "▾" : "▸", "tree-toggle");
      toggle.type="button"; toggle.setAttribute("aria-label", `${label} ${open ? "접기" : "펼치기"}`);
      toggle.dataset.treePath=path; toggle.dataset.treeControl="toggle";
      toggle.addEventListener("click", (event)=>{if (management.allowClick(event)) toggleTree(path);});
      row.append(toggle);
    } else row.append(text("span", "", "tree-spacer"));
    const labelButton=text("button","","tree-label"); labelButton.type="button";
    labelButton.addEventListener("click",(event)=>{if (management.allowClick(event)) action(()=>navigate(path));});
    labelButton.dataset.treePath=path; labelButton.dataset.treeControl="label";
    labelButton.title=absolutePath(path);
    if (listing && listing.path === path) labelButton.setAttribute("aria-current", "location");
    if (folderEditable(path)) labelButton.setAttribute("aria-label",`${label} · 편집 가능`);
    labelButton.append(icon(kind,path), text("span", label, "tree-name"));
    if (capacity) labelButton.append(text("span", capacity, "tree-capacity"));
    row.append(labelButton); node.append(row);
    row.classList.add("file-selection-surface");
    management.contextActions(row,{name:path.split("/").at(-1) || "folder",kind:"directory",size:0,path,operation_path:path},{tree:true});
    if (open) {
      const group=document.createElement("div");
      group.className="tree-children"; group.setAttribute("role", "group");
      for (const entry of children) group.append(renderTreeNode(entry.path, entry.name, "directory"));
      node.append(group);
    }
    return node;
  }
  function renderTree() {
    if (!listing) {
      $("folder-tree-section").hidden=true; $("folder-tree").replaceChildren();
      closeFolderPicker(false); return;
    }
    $("folder-tree-section").hidden=false;
    const roots=treeRoots();
    $("folder-tree").replaceChildren(...roots.map((item)=>renderTreeNode(item.path, item.label, item.kind, item.capacity)));
    if ($("folder-picker").open) {
      const tree=$("mobile-folder-tree"), focused=document.activeElement;
      const restore=focused && tree.contains(focused) ? focused.dataset : null;
      const nodes=roots.map((item)=>renderTreeNode(item.path, item.label, item.kind, item.capacity));
      tree.replaceChildren(...nodes);
      if (restore) restoreFolderTreeFocus(restore);
    }
  }
  function restoreFolderTreeFocus(identity) {
    const find=(node)=>{
      if (node.dataset.treePath === identity.treePath && node.dataset.treeControl === identity.treeControl) return node;
      for (const child of node.children) { const found=find(child); if (found) return found; }
      return null;
    };
    (find($("mobile-folder-tree")) || $("close-folder-picker")).focus();
  }
  function closeFolderPicker(restoreFocus=true) {
    const picker=$("folder-picker"), wasOpen=picker.open;
    if (wasOpen) picker.close();
    $("open-folder-tree").setAttribute("aria-expanded","false");
    $("mobile-folder-tree").replaceChildren();
    $("folder-picker-feedback").textContent=""; $("folder-picker-feedback").hidden=true;
    $("folder-picker-title").textContent="폴더 선택";
    folderFocusPending=wasOpen && restoreFocus && Boolean(listing) && narrowScreen();
    if (folderFocusPending && !busy) { folderFocusPending=false; $("open-folder-tree").focus(); }
  }
  function openFolderPicker() {
    if (!idle() || !listing || !activeSite || !narrowScreen() || $("folder-picker").open) return;
    closeCombos();
    $("folder-picker-title").textContent=`${activeSite.name} · 폴더 선택`;
    $("folder-picker").showModal();
    $("open-folder-tree").setAttribute("aria-expanded","true");
    renderTree(); $("close-folder-picker").focus();
  }
  function renderFiles() {
    if (!listing) return;
    rememberDirectories(listing.path, listing.entries, listingComplete);
    $("path-input").value=absolutePath(listing.path);
    const field=sortLabels[$("file-sort").value] ? $("file-sort").value : "name";
    $("file-sort").value=field;
    const query=$("file-search").value.trim().toLocaleLowerCase("ko-KR");
    const entries=listing.entries.filter((e)=>e.name.toLocaleLowerCase("ko-KR").includes(query)).sort((a,b)=>{
      if ((a.kind === "directory") !== (b.kind === "directory")) return a.kind === "directory" ? -1 : 1;
      const order=field === "name" ? names.compare(a.name,b.name) : field === "kind" ? names.compare(kinds[a.kind],kinds[b.kind]) : a[field]-b[field];
      return (descending ? -1 : 1)*(order || names.compare(a.name,b.name));
    });
    selection.cancel();
    $("file-rows").replaceChildren(); $("file-grid").replaceChildren();
    for (const entry of entries) {
      const row=document.createElement("tr"); row.tabIndex=0; row.setAttribute("aria-selected",String(selection.has(entry.name))); entryEvents(row,entry);
      if (entry.kind === "directory" && folderEditable(entry.operation_path ?? entry.path)) { row.title=`${entry.name} · ${L("Editable", "편집 가능")}`; row.setAttribute("aria-label",row.title); }
      const name=document.createElement("td"), wrap=document.createElement("span"); wrap.className="file-name";
      wrap.append(icon(entry.kind,entry.kind === "directory" ? entry.operation_path ?? entry.path : null),text("span",entry.name,"entry-name")); name.append(wrap);
      management.contextActions(row,entry);
      row.append(name,text("td",kindLabel(entry.kind)),text("td",entry.kind === "file" ? bytes(entry.size) : "—"),
        text("td",entry.modified.replace("T"," ").replace("+09:00","")));
      $("file-rows").append(row);
      const tile=document.createElement("button"); tile.type="button"; tile.className="file-tile";
      tile.setAttribute("aria-pressed",String(selection.has(entry.name))); tile.title=entry.name;
      if (entry.kind === "directory" && folderEditable(entry.operation_path ?? entry.path)) { tile.title+=` · ${L("Editable", "편집 가능")}`; tile.setAttribute("aria-label",tile.title); }
      tile.append(icon(entry.kind,entry.kind === "directory" ? entry.operation_path ?? entry.path : null),text("span",entry.name,"entry-name")); entryEvents(tile,entry); management.contextActions(tile,entry);
      const tileWrap=text("div","","file-tile-wrap"); tileWrap.dataset.entry=entry.name;
      tileWrap.append(tile); $("file-grid").append(tileWrap);
    }
    syncControls();
    $("files-empty").hidden=entries.length !== 0;
    $("files-empty-text").textContent=query ? L("No matching items.", "검색 조건에 맞는 항목이 없습니다.") : L("This folder is empty.", "이 폴더는 비어 있습니다.");
    $("file-status").textContent=query
      ? L(`${entries.length} of ${listing.entries.length} items`, `${listing.entries.length}개 중 ${entries.length}개 항목`)
      : L(`${entries.length} items`, `${entries.length}개 항목`);
    selection.setEntries(entries);
    renderTree(); syncNavigation();
  }
  async function loadStorage() {
    if (!listing) return;
    const context=listing.context;
    $("folder-tree-section").hidden=false;
    try {
      const result=await api("/api/files/storage",{context});
      if (!listing || listing.context !== context) return;
      storageSnapshot=result; renderStorage();
    } catch (error) {
      if (listing && listing.context === context) {
        notice(`${error.message}${storageSnapshot ? " 이전 용량 정보를 표시합니다." : ""}`, true);
      } else notice(error.message,true);
    }
  }
  function renderStorage() {
    if (!listing || !storageSnapshot) return;
    renderTree();
  }
  function choice(label, options, value) {
    const id=`settings-choice-${++choiceId}`, node=text("div","","settings-choice");
    const caption=text("span",label); caption.id=id+"-label";
    const combo=text("div","","settings-combo"), select=text("button","","settings-choice-button");
    combo.addEventListener("click",(event)=>event.stopPropagation());
    select.type="button"; select.id=id; select.value=value;
    select.setAttribute("role","combobox"); select.setAttribute("aria-haspopup","listbox");
    select.setAttribute("aria-labelledby",caption.id); select.setAttribute("aria-controls",id+"-options");
    const list=text("div","","settings-choice-options"); list.id=id+"-options"; list.hidden=true;
    list.setAttribute("role","listbox"); list.setAttribute("aria-labelledby",caption.id);
    let active=0;
    function close() { list.hidden=true; select.setAttribute("aria-expanded","false"); select.removeAttribute("aria-activedescendant"); }
    function highlight() {
      select.setAttribute("aria-activedescendant",list.children[active].id);
      for (const [index,option] of Array.from(list.children).entries()) option.dataset.active=String(index === active);
    }
    function open() {
      if (!idle() || select.disabled) return;
      document.dispatchEvent(new Event("sshift:settings-choice"));
      active=Math.max(0,options.findIndex(([key])=>key === select.value));
      list.hidden=false; select.setAttribute("aria-expanded","true"); highlight();
    }
    function choose(index) {
      select.value=options[index][0]; select.textContent=options[index][1]+" ▾";
      for (const [i,option] of Array.from(list.children).entries()) option.setAttribute("aria-selected",String(i === index));
      close(); select.focus();
    }
    for (const [index,[key,title]] of options.entries()) {
      const measure=text("span",title+" ▾","settings-choice-measure"); measure.setAttribute("aria-hidden","true"); combo.append(measure);
      const option=text("button",title); option.id=id+"-"+index; option.type="button"; option.tabIndex=-1;
      option.setAttribute("role","option"); option.setAttribute("aria-selected",String(key === value));
      option.addEventListener("pointerdown",(event)=>event.preventDefault());
      option.addEventListener("click",()=>{if (!select.disabled && idle()) choose(index);}); list.append(option);
    }
    select.textContent=(options.find(([key])=>key === value) || options[0])[1]+" ▾"; close();
    select.addEventListener("click",()=>list.hidden ? open() : close());
    select.addEventListener("keydown",(event)=>{
      if (select.disabled || !idle()) return;
      if (["ArrowDown","ArrowUp","Home","End"].includes(event.key)) {
        event.preventDefault();
        if (list.hidden) { open(); if (event.key === "Home") active=0; else if (event.key === "End") active=options.length-1; }
        else active=event.key === "Home" ? 0 : event.key === "End" ? options.length-1 : (active+(event.key === "ArrowDown" ? 1 : -1)+options.length)%options.length;
        highlight();
      } else if (["Enter"," "].includes(event.key)) { event.preventDefault(); if (list.hidden) open(); else choose(active); }
      else if (event.key === "Escape") { event.preventDefault(); close(); }
      else if (event.key === "Tab") { if (!list.hidden) choose(active); }
    });
    const outside=(event)=>{if (!combo.contains(event.target)) close();};
    document.addEventListener("pointerdown",outside);
    document.addEventListener("sshift:settings-choice",close);
    choiceCleanups.push(()=>{close();document.removeEventListener("pointerdown",outside);document.removeEventListener("sshift:settings-choice",close);});
    select.addEventListener("blur",()=>{if (!combo.contains(document.activeElement)) close();});
    combo.append(select,list); node.append(caption,combo); return [node,select];
  }
  async function loadUsers() {
    const users=(await api("/api/admin/users")).users; clearChoices(); $("users-list").replaceChildren();
    for (const user of users) {
      const row=document.createElement("div"); row.className="user-row";
      const [roleLabel,role]=choice("역할",[["member","회원"],["admin","관리자"]],user.role);
      const [statusLabel,status]=choice("상태",[["active","활성"],["disabled","비활성"]],user.status);
      const apply=text("button","적용"); apply.type="button";
      apply.addEventListener("click",()=>confirmThen({title:"계정 상태 변경",message:`${user.email}의 역할·상태를 변경하고 모든 세션을 종료할까요?`,confirmLabel:"변경"},async()=>{
          await api(`/api/admin/users/${user.id}`,{role:role.value,status:status.value});
          if (user.id === me.id) { loggedOut(); notice("계정 상태가 변경되었습니다. 다시 인증하세요."); }
          else { await loadUsers(); notice("계정 상태를 변경했습니다."); }
        }));
      row.append(text("p",`${user.email}${user.display_name ? ` · ${user.display_name}` : ""}`,"help"),roleLabel,statusLabel,apply); $("users-list").append(row);
    }
  }
  function syncTitlebar() {
    const open=$("app-header").open;
    const label=open ? "상단 로고·설정 접기" : "상단 로고·설정 펼치기";
    $("toggle-titlebar").setAttribute("aria-expanded",String(open));
    $("toggle-titlebar").setAttribute("aria-label",label); $("toggle-titlebar").title=label;
  }
  selection=window.SSHIFTSelection.create({isBusy:()=>!idle(),onChange:selectionChanged,
    getNodes:()=>view === "details" ? $("file-rows").children : Array.from($("file-grid").children,(wrap)=>wrap.children[0]),
    getScrollContainers:()=>[$("file-content"),view === "details" ? $("details-view") : $("file-grid")],
  });
  selection.bindArea($("file-content"));
  management=window.SSHIFTManagement.create({getListing:()=>listing,getSelection:()=>selection.getEntries(),select:(entry,options)=>{selection.cancel();selection.select(entry,options);},
    isBusy:()=>busy || modalOpen,notice,headers:authHeaders,
    beforeMenu:()=>{selection.cancel();closeCombos();},beforeDialog:()=>{selection.cancel();closeFolderPicker(false);closeCombos();},
    menuHost:()=>$("folder-picker").open ? $("folder-picker") : document.body,
    beforeDownload:()=>{selection.cancel();closeFolderPicker(false);closeCombos();},
    restoreFocus:()=>{if (listing) (narrowScreen() ? $("open-folder-tree") : $("file-content")).focus({preventScroll:true});},
    permissionChanged(result,state) {
      if (listing?.context !== state.context) return;
      listing.editable_paths=result.editable_paths.slice(); listing.editable=folderEditable(listing.path); renderFiles();
    },
    setTransferBusy(value) {
      if (value) selection.cancel();
      if (value) {
        transferControls=[...document.querySelectorAll("button,input,textarea,select")].filter((node)=>node.id !== "management-cancel-transfer").map((node)=>[node,node.disabled]);
        transferControls.forEach(([node])=>{node.disabled=true;});
      } else { for (const [node,disabled] of transferControls || []) node.disabled=disabled; transferControls=null; }
      busy=value; syncNavigation();
    },
    onError(error) {
      if (error.status === 401) loggedOut();
      else if (error.status === 410 || ['connection_lost','timeout','invalid_response','output_limit','ssh_failed'].includes(error.code)) resetBrowser();
    },
    invalidateTransfer(state) {
      resetBrowser();
      // Cleanup for an old context must not apply a late 401/410 to a new explorer.
      const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),25000);
      fetch("/api/files/close",{method:"POST",headers:{"Content-Type":"application/json", ...(localMode ? {"X-SSHIFT-Token":localToken || ""} : {"X-SSHIFT-CSRF":me?.csrf || ""})},
        body:JSON.stringify({context:state.context}),credentials:"same-origin",cache:"no-store",signal:controller.signal})
        .then((response)=>response.body?.cancel()).catch(()=>{}).finally(()=>clearTimeout(timer));
    },
    async listDestination(context,path) {
      const result=await nextPages(await api("/api/files/list",{context,path}));
      if (listing?.context === context && Array.isArray(result.editable_paths)) { listing.editable_paths=result.editable_paths.slice(); listing.editable=folderEditable(listing.path); }
      return result.entries;
    },
    async refreshChanged(state,data) {
      if (!listing || listing.context !== state.context) return;
      let path=listing.path, historyTarget=null;
      if (["delete","move","rename"].includes(state.action) && state.entry?.kind === "directory") {
        const source=state.entry.operation_path, parent=source.split("/").slice(0,-1).join("/");
        const destination=state.action === "delete" ? null : state.action === "move" ? data.destination : [parent,data.name].filter(Boolean).join("/");
        const affected=(value)=>value === source || value.startsWith(source+"/");
        const rebased=(value)=>affected(value) ? destination === null ? parent : destination+value.slice(source.length) : value;
        const sourceChildren=folderCache.get(parent);
        if (sourceChildren) folderCache.set(parent,sourceChildren.filter((entry)=>entry.path !== source));
        if (destination !== null) {
          const destinationParent=destination.split("/").slice(0,-1).join("/");
          const destinationChildren=folderCache.get(destinationParent);
          if (destinationChildren) {
            const updated=[...destinationChildren.filter((entry)=>entry.path !== destination),{name:destination.split("/").at(-1),path:destination}];
            folderCache.set(destinationParent,updated.sort((a,b)=>names.compare(a.name,b.name)));
          }
        }
        const movedCaches=[...folderCache.entries()].filter(([value])=>affected(value));
        const movedExpansions=[...expanded].filter(affected);
        forgetBranch(source);
        if (destination !== null) {
          for (const [value,entries] of movedCaches) folderCache.set(rebased(value),entries.map((entry)=>({...entry,path:rebased(entry.path)})));
          for (const value of movedExpansions) expanded.add(rebased(value));
          const destinationParent=destination.split("/").slice(0,-1).join("/");
          if (!folderCache.has(destinationParent)) {
            const parentListing=await nextPages(await api("/api/files/list",{context:state.context,path:destinationParent}));
            if (!listing || listing.context !== state.context) return;
            rememberDirectories(destinationParent,parentListing.entries);
          }
        }
        if (storageSnapshot) storageSnapshot={...storageSnapshot,storages:storageSnapshot.storages.filter((item)=>destination !== null || !affected(item.path)).map((item)=>({...item,path:rebased(item.path)}))};
        history=history.map(rebased);
        path=rebased(path); historyTarget=historyIndex; revealPath(path);
      } else {
        folderCache.delete(state.parent);
        if (data.destination) folderCache.delete(data.destination.split("/").slice(0,-1).join("/"));
      }
      selection.clear();
      await navigate(path,historyTarget);
    },
  });
  management.areaActions($("file-content"));
  activity=window.SSHIFTActivity.create({getContext:()=>listing?.context || null,
    async send(context,signal) {
      const response=await fetch("/api/files/activity",{method:"POST",headers:{"Content-Type":"application/json", ...(localMode ? {"X-SSHIFT-Token":localToken || ""} : {"X-SSHIFT-CSRF":me?.csrf || ""})},
        body:JSON.stringify({context}),credentials:"same-origin",cache:"no-store",signal});
      if (!response.ok) {
        const data=await response.json().catch(()=>null);
        throw Object.assign(new Error(data?.message || "연결 유지 상태를 확인하세요."),{status:response.status,code:data?.code});
      }
    },
    onError(error) {
      if (error.status === 401) {loggedOut();notice("로그인 상태를 다시 확인하세요.",true);}
      else if (error.status === 410) {resetBrowser();notice(error.message,true);}
    },
  });
  $("app-header").addEventListener("toggle",syncTitlebar); syncTitlebar();
  $("modal").hidden=true; $("service-settings").hidden=true; $("restart-service").hidden=true; closeCombos();
  applyRememberedAccount();
  $("remember-account").addEventListener("change", persistRememberedAccount);
  $("email-form").addEventListener("submit",(event)=>{event.preventDefault(); action(async()=>{
    const result=await api("/api/auth/request",{email:$("email").value,purpose:$("purpose").value});
    persistRememberedAccount();
    $("code-form").hidden=false; notice(result.message);
  });});
  $("code-form").addEventListener("submit",(event)=>{event.preventDefault(); action(async()=>{
    await api("/api/auth/verify",{email:$("email").value,purpose:$("purpose").value,code:$("code").value});
    persistRememberedAccount();
    await loadAccount(); notice("로그인했습니다.");
  });});
  $("profile-form").addEventListener("submit",(event)=>{event.preventDefault(); action(async()=>{
    await api("/api/account",{display_name:$("display-name").value}); await loadAccount(); notice("표시 이름을 저장했습니다.");
  });});
  $("site-form").addEventListener("submit",(event)=>{event.preventDefault(); action(async()=>{
    const form=$("site-form"), data={};
    for (const field of ["name","host","port","username","root","host_key","private_key","passphrase"]) data[field]=form.elements.namedItem(field).value;
    data.port=Number(data.port);
    const termField=form.elements.namedItem("terminal_enabled");
    if (termField) data.terminal_enabled=Boolean(termField.checked);
    try {
      if ($("site-storage").value === "local") {
        const message = await window.SSHIFTServerFile.save(data, $("site-file-password").value, $("site-file-confirm").value);
        form.reset(); $("site-editor").hidden=true;
        if (!me) $("workspace").hidden=true;
        notice(message); return;
      }
      if (localMode || !me) throw new Error("SSHIFT 서버 저장은 웹 서버에서 계정으로 로그인한 뒤 사용하세요.");
      await api(editing ? `/api/sites/${editing}` : "/api/sites",data);
      await closeFiles(); await loadSites(); $("site-editor").hidden=true; form.reset(); notice("연결 사이트를 저장했습니다. 호스트 키 지문을 확인한 후 연결하세요.");
    } finally { form.elements.namedItem("private_key").value=""; form.elements.namedItem("passphrase").value=""; data.private_key=""; data.passphrase=""; $("site-file-password").value=""; $("site-file-confirm").value=""; }
  });});
  for (const [id,all] of [["logout",false],["logout-all",true]]) $(id).addEventListener("click",()=>action(async()=>{
    if (all && !confirm("모든 기기의 로그인 세션을 종료할까요?")) return;
    await closeFiles(); await api("/api/auth/logout",{all_sessions:all}); loggedOut(); notice("로그아웃했습니다.");
  }));
  if ($("site-storage")) {
    $("site-storage").addEventListener("change",syncStorage);
    $("guest-local-site").addEventListener("click",()=>{if (idle()) edit(null);});
    $("vault-open-form").addEventListener("submit",(event)=>{event.preventDefault(); action(async()=>{
      const file=$("vault-file").files[0];
      try {
        if (!localMode) throw new Error("서버 파일은 PC의 로컬 SSHIFT 앱에서 여세요.");
        if (!file || file.size > 131072) throw new Error("서버 파일 크기를 확인하세요.");
        const envelope=await file.text();
        await api("/api/vault/unlock",{file:envelope,password:$("vault-password").value});
        await loadSites(); notice("서버 파일을 열었습니다. 호스트 키 지문을 확인한 후 연결하세요.");
      } finally { $("vault-password").value=""; $("vault-file").value=""; }
    });});
  }
  $("new-site").addEventListener("click",()=>{if(idle()) edit(null);});
  $("cancel-site").addEventListener("click",()=>{$("site-form").reset(); $("site-editor").hidden=true; editing=null; if (!me) $("workspace").hidden=true;});
  $("account-button").addEventListener("click",()=>{if(idle()) {closeFolderPicker(false); $("account-panel").hidden=false; $("site-editor").hidden=true;}});
  $("restart-service").addEventListener("click",()=>{
    if (!idle() || !me || me.role !== "admin") return;
    closeCombos();
    askModal({
      title:"서버 재시작", confirmLabel:"재시작",
      message:"SSHIFT 웹 서비스를 다시 시작합니다. 진행 중인 탐색과 연결은 끊길 수 있습니다.",
    }).then((ok)=>{ if (ok) restartService(); });
  });
  $("close-account").addEventListener("click",()=>{closeCombos();$("account-panel").hidden=true;});
  $("refresh-users").addEventListener("click",()=>action(loadUsers));
  $("refresh-files").addEventListener("click",()=>action(()=>navigate(listing ? listing.path : "")));
  if (window.SSHIFTMetrics) {
    metricsPanel=window.SSHIFTMetrics.attach({
      headers:authHeaders,
      getContext:()=>listing?.context || null,
      getFilesystems:()=>Array.isArray(storageSnapshot?.storages) ? storageSnapshot.storages : [],
      getPartial:()=>storageSnapshot?.partial === true,
      reloadFilesystems:()=>loadStorage(),
      onLost:()=>resetBrowser(),
    });
  }
  $("open-metrics").addEventListener("click",()=>{ if (!busy && listing) metricsPanel.open(); });
  if (window.SSHIFTTerminal) {
    terminalPanel=window.SSHIFTTerminal.attach({
      headers:authHeaders,
      getContext:()=>listing?.context || null,
      getPath:()=>listing?.path || "",
      getSite:()=>activeSite,
      isLocalMode:()=>localMode,
      isLocalDirect:()=>false,
      isTerminalAllowed:()=>Boolean(activeSite?.terminal_enabled),
      onNotice:(message,error)=>notice(message,error),
      onLost:()=>resetBrowser(),
    });
  }
  $("open-terminal")?.addEventListener("click",()=>{
    if (busy || !listing || !activeSite) return;
    if (!activeSite.terminal_enabled) {
      notice(
        localMode
          ? "이 서버 파일에서는 웹 터미널이 허용되어 있지 않습니다. 서버 파일 저장 시 '웹 터미널 허용'을 체크하세요."
          : "이 서버는 웹 터미널이 꺼져 있습니다. 내 서버 목록에서 '수정' → '웹 터미널 허용'을 켠 뒤 다시 접속하세요.",
        true,
      );
      return;
    }
    terminalPanel.open();
  });
  for (const [id,key] of [["storage-hide-system","hideSystem"],["storage-hide-snap","hideSnap"]]) {
    $(id).checked=storageVisibility[key];
    $(id).addEventListener("change",()=>{
      storageVisibility[key]=$(id).checked;
      try { localStorage.setItem(storagePreferenceKey,JSON.stringify(storageVisibility)); }
      catch { /* Filtering still works for this page when persistence is unavailable. */ }
      renderStorage();
    });
  }
  $("back-folder").addEventListener("click",()=>{if(historyIndex>0) action(()=>navigate(history[historyIndex-1],historyIndex-1));});
  $("forward-folder").addEventListener("click",()=>{if(historyIndex<history.length-1) action(()=>navigate(history[historyIndex+1],historyIndex+1));});
  $("up-folder").addEventListener("click",()=>{if(listing && listing.path) action(()=>navigate(listing.path.split("/").slice(0,-1).join("/")));});
  $("search-toggle").addEventListener("pointerdown",(event)=>{
    if (!$("file-search").hidden) event.preventDefault();
  });
  $("search-toggle").addEventListener("click",()=>{
    const open=$("file-search").hidden;
    setSearchExpanded(open);
    if (open) { closeCombos(); $("file-search").focus(); }
    else renderFiles();
  });
  $("file-search").addEventListener("input",renderFiles);
  $("file-search").addEventListener("keydown",(event)=>{
    if (event.key !== "Escape" || event.isComposing) return;
    event.preventDefault(); setSearchExpanded(false); renderFiles(); $("search-toggle").focus();
  });
  $("file-search").addEventListener("blur",(event)=>{
    if ($("file-search").value || event.relatedTarget === $("search-toggle")) return;
    if (searchPointerActive) searchBlurPending=true;
    else setSearchExpanded(false);
  });
  $("sort-ascending").addEventListener("change",()=>chooseDirection(false));
  $("sort-descending").addEventListener("change",()=>chooseDirection(true));
  $("file-sort-button").addEventListener("click",()=>toggleMenu("file-sort-menu","file-sort-button"));
  $("view-button").addEventListener("click",()=>toggleMenu("view-menu","view-button"));
  for (const [id,value] of sortChoices) $(id).addEventListener("click",()=>chooseSort(value));
  $("view-details").addEventListener("click",()=>chooseView("details"));
  $("view-grid").addEventListener("click",()=>chooseView("grid"));
  $("view-list").addEventListener("click",()=>chooseView("list"));
  for (const id of ["file-sort-combo","view-combo"]) $(id).addEventListener("click",(event)=>{ if (event.stopPropagation) event.stopPropagation(); });
  $("path-input").addEventListener("keydown",(event)=>{
    if (event.isComposing || event.keyCode === 229 || pathComposing) {
      if (event.key === "Enter") event.preventDefault();
      return;
    }
    if (event.key === "Escape" && listing) { $("path-input").value=absolutePath(listing.path); return; }
  });
  $("path-input").addEventListener("compositionstart",()=>{pathComposing=true;});
  $("path-input").addEventListener("compositionend",()=>{pathComposing=false;});
  $("path-form").addEventListener("submit",(event)=>{
    event.preventDefault();
    if (!listing || !idle() || pathComposing) return;
    const relative=relativeFromInput($("path-input").value);
    if (relative === null) {
      $("file-feedback").textContent="등록한 루트 안의 경로를 입력하세요."; $("file-feedback").hidden=false; return;
    }
    if (relative === listing.path) { $("path-input").value=absolutePath(listing.path); $("file-feedback").hidden=true; return; }
    const before=listing.path;
    action(async()=>{
      try { await navigate(relative); }
      finally { if (listing && listing.path === before) $("path-input").value=absolutePath(listing.path); }
    });
  });
  $("modal-confirm").addEventListener("click",()=>closeModal(true));
  $("modal-cancel").addEventListener("click",()=>closeModal(false));
  $("modal-backdrop").addEventListener("click",()=>closeModal(false));
  $("open-folder-tree").addEventListener("click",openFolderPicker);
  $("close-folder-picker").addEventListener("click",()=>closeFolderPicker());
  $("folder-picker").addEventListener("cancel",(event)=>{event.preventDefault();});
  $("folder-picker").addEventListener("close",()=>{
    if ($("folder-picker").open) return;
    $("open-folder-tree").setAttribute("aria-expanded","false"); $("mobile-folder-tree").replaceChildren();
  });
  if (narrowMedia && typeof narrowMedia.addEventListener === "function") narrowMedia.addEventListener("change",(event)=>{
    if (!event.matches && $("folder-picker").open) {
      closeFolderPicker(false); if (listing) $("path-input").focus();
    }
  });
  $("modal-dialog").addEventListener("keydown",(event)=>{
    if ($("modal").hidden || event.key !== "Tab") return;
    const items=[$("modal-cancel"),$("modal-confirm")];
    const index=items.indexOf(document.activeElement);
    const next=items[event.shiftKey ? (index <= 0 ? items.length-1 : index-1) : (index === items.length-1 || index < 0 ? 0 : index+1)];
    if (event.preventDefault) event.preventDefault();
    if (next && typeof next.focus === "function") next.focus();
  });
  if (typeof document.addEventListener === "function") {
    const finishSearchPointer=()=>{
      searchPointerActive=false;
      const collapse=searchBlurPending; searchBlurPending=false;
      if (collapse && !$("file-search").value && document.activeElement !== $("file-search") && document.activeElement !== $("search-toggle")) setSearchExpanded(false);
    };
    document.addEventListener("pointerdown",()=>{searchPointerActive=true;},true);
    document.addEventListener("pointercancel",finishSearchPointer,true);
    document.addEventListener("click",()=>{searchPointerActive=false; if (searchBlurPending) setTimeout(finishSearchPointer,0);},true);
    document.addEventListener("keydown",()=>{if (searchPointerActive) finishSearchPointer();},true);
    document.addEventListener("click",()=>closeCombos());
    document.addEventListener("keydown",(event)=>{
      if (event.key !== "Escape") return;
      if (!$("modal").hidden) closeModal(false); else closeCombos();
    });
  }
  syncControls();  function applySidebarWidth() {
    const shell=$("workspace");
    if (shell) {
      if (!shell.style || typeof shell.style.setProperty !== "function") {
        const bag={};
        shell.style={setProperty:(name,value)=>{bag[name]=value;}, getPropertyValue:(name)=>bag[name] || ""};
      }
      shell.style.setProperty("--sidebar-width", `${sidebarWidth}px`);
    }
    const root=document.documentElement;
    if (root && root.style && typeof root.style.setProperty === "function") root.style.setProperty("--sidebar-width", `${sidebarWidth}px`);
    const handle=$("pane-resize");
    if (!handle) return;
    handle.setAttribute("aria-valuemin", String(sidebarWidthLimit.min));
    handle.setAttribute("aria-valuemax", String(sidebarWidthLimit.max));
    handle.setAttribute("aria-valuenow", String(sidebarWidth));
  }
  function persistSidebarWidth() {
    try { localStorage.setItem(sidebarWidthKey, String(sidebarWidth)); }
    catch { /* The current page keeps the chosen width. */ }
  }
  function setSidebarWidth(next, persist) {
    sidebarWidth=Math.min(sidebarWidthLimit.max, Math.max(sidebarWidthLimit.min, Math.round(next)));
    applySidebarWidth();
    if (persist) persistSidebarWidth();
  }
  function sidebarIsNarrow() {
    return narrowScreen();
  }
  function bindSidebarResize() {
    const handle=$("pane-resize");
    if (!handle) return;
    handle.addEventListener("keydown", (event)=>{
      if ((event.key !== "ArrowLeft" && event.key !== "ArrowRight") || sidebarIsNarrow()) return;
      event.preventDefault();
      setSidebarWidth(sidebarWidth + (event.key === "ArrowLeft" ? -16 : 16), true);
    });
    handle.addEventListener("pointerdown", (event)=>{
      if (sidebarIsNarrow() || (event.button !== undefined && event.button !== 0)) return;
      if (typeof document.addEventListener !== "function") return;
      if (event.preventDefault) event.preventDefault();
      const originX=event.clientX, originWidth=sidebarWidth;
      const move=(ev)=>setSidebarWidth(originWidth + (ev.clientX - originX), false);
      const stop=()=>{
        document.removeEventListener("pointermove", move);
        document.removeEventListener("pointerup", stop);
        persistSidebarWidth();
      };
      document.addEventListener("pointermove", move);
      document.addEventListener("pointerup", stop);
      if (handle.setPointerCapture && event.pointerId !== undefined) {
        try { handle.setPointerCapture(event.pointerId); } catch { /* Document events still track the drag. */ }
      }
    });
  }
  applySidebarWidth(); bindSidebarResize();
  if (typeof window.addEventListener === "function") {
    window.addEventListener("sshift:language-change", () => {
      if (me) $("identity").textContent = localMode ? L("Local file · No account", "로컬 파일 · 계정 없이 사용 중") : me.email;
      if (listing) renderFiles();
      else syncControls();
      if (sites.length) renderServerNav();
    });
  }
  action(async()=>{try {await loadAccount();} catch(error) {if(error.status===401) loggedOut(); else notice(error.message,true);}});
})();
