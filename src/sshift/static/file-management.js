"use strict";

(() => {
  const L = (en, ko) => (typeof window !== "undefined" && window.SSHIFTI18n) ? window.SSHIFTI18n.tr(en, ko) : ko;
  const DESTRUCTIVE_MUTATIONS = new Set(["rename","move","delete"]);
  const permissionConfirmation = () => L("Enable edit permission", "편집 권한 추가");
  const blockedMessage = () => L(
    "Enable edit permission on this folder before deleting, moving, renaming, or overwriting files. Permissions apply per folder.",
    "이 폴더에 편집 권한을 추가해야 삭제·이동·이름 변경·파일 갱신을 할 수 있습니다. 하위 폴더의 권한은 각각 설정하세요."
  );
  const labelFor = (action) => ({
    upload: L("Upload", "업로드"),
    mkdir: L("New Folder", "새 폴더"),
    download: L("Download", "다운로드"),
    edit: L("Edit Text", "텍스트 편집"),
    move: L("Move", "이동"),
    rename: L("Rename", "이름 변경"),
    delete: L("Delete", "삭제"),
    grant: L("Enable Edit Permission", "편집 권한 추가"),
    revoke: L("Disable Edit Permission", "편집 권한 해제"),
  }[action] || action);
  const PERMISSION_CONFIRMATION = "편집 권한 추가";
  const BLOCKED_MESSAGE = "이 폴더에 편집 권한을 추가해야 삭제·이동·이름 변경·파일 갱신을 할 수 있습니다. 하위 폴더의 권한은 각각 설정하세요.";
  const EXISTS_MESSAGE = "같은 이름의 항목이 이미 있습니다. 덮어쓰지 않습니다.";
  const MAX_BYTES = 64 * 1024 * 1024;
  const MAX_UPLOAD_FILES = 32;
  const labels = {upload:"업로드",mkdir:"새 폴더",download:"다운로드",edit:"텍스트 편집",move:"이동",rename:"이름 변경",delete:"삭제",grant:"편집 권한 추가",revoke:"편집 권한 해제"};
  const aborted = () => Object.assign(new Error("전송을 취소했습니다."), {name:"AbortError"});
  const text = (tag,value,cls="") => {
    const node=document.createElement(tag); node.textContent=value; node.className=cls; return node;
  };
  const bytes = (value) => value < 1024 ? `${value} B` : value < 1024 * 1024 ? `${(value / 1024).toLocaleString("ko-KR",{maximumFractionDigits:2})} KiB` : `${(value / (1024 * 1024)).toLocaleString("ko-KR",{maximumFractionDigits:2})} MiB`;
  window.SSHIFTManagement = {create(config) {
    const $=(id)=>document.getElementById(id);
    const menu=$("management-menu"), dialog=$("management-dialog"), warningDialog=$("management-alert");
    let anchor=null, target=null, draft=null, job=null, press=null, suppressed=null, menuScroll=null, dropPending=false, generation=0;
    const entryNodes=new WeakMap(), areas=new WeakSet(), dropAreas=new Set(), touchPointers=new Set();
    const destinationCache=new Map(), destinationExpanded=new Set();
    const snapshot=(entry,tree=false)=>{
      const listing=config.getListing();
      if (!listing) return null;
      const selected=config.getSelection?.() || [];
      const entries=!tree && entry && selected.some((item)=>item.name === entry.name) ? selected : entry ? [entry] : [];
      return {context:listing.context,parent:tree ? entry.operation_path : listing.path,visiblePath:listing.path,root:listing.root,tree,generation,entry:entry ? {...entry} : null,
        downloads:entries.filter(available).map((item)=>({...item})),deletions:entries.map((item)=>({...item}))};
    };
    const available=(entry)=>entry && ["file","directory"].includes(entry.kind) && typeof entry.operation_path === "string" && (entry.kind === "directory" || entry.operation_path !== "");
    const editable=(path)=>{
      const listing=config.getListing();
      return typeof path === "string" && (Array.isArray(listing?.editable_paths) ? listing.editable_paths.includes(path) : listing?.path === path && listing.editable === true);
    };
    const permissionPath=(state)=>state.entry?.kind === "directory" ? state.entry.operation_path : state.entry ? null : state.parent;
    const canMutate=(state)=>available(state?.entry) && state.entry.operation_path !== "" && editable(state.entry.kind === "directory" ? state.entry.operation_path : state.entry.operation_path.split("/").slice(0,-1).join("/"));
    const deleteBlocked=(entries)=>entries.some((entry)=>!available(entry)) ? "선택한 항목에 삭제할 수 없는 링크·특수 파일 또는 안전한 작업 경로가 없는 항목이 있습니다. 선택을 확인하세요." : entries.some((entry)=>entry.operation_path === "") ? "등록 루트는 삭제·이동·이름 변경할 수 없습니다." : entries.some((entry)=>!canMutate({entry})) ? BLOCKED_MESSAGE : null;
    const sameDeleteTargets=(state,entries)=>state.tree || entries.every((entry)=>config.getListing()?.entries.some((item)=>["name","kind","operation_path","size","mtime_ms","modified"].every((key)=>item[key] === entry[key])));
    const currentFolder=(state)=>{
      const listing=config.getListing();
      return listing && listing.context === state.context && listing.path === (state.visiblePath ?? state.parent);
    };
    const absolute=(state,path)=>`${state.root.replace(/\/$/,"")}/${path}`.replace(/\/$/,"") || "/";
    const parentOf=(node)=>node?.parentElement || node?.parentNode;
    const entryAt=(node)=>{
      for (let current=node;current;current=parentOf(current)) if (entryNodes.has(current)) return {node:current,entry:entryNodes.get(current)};
      return null;
    };
    const editableAt=(node,area)=>{
      for (let current=node;current && current !== area;current=parentOf(current)) {
        if (["INPUT","TEXTAREA","SELECT","BUTTON","A"].includes(current.tagName?.toUpperCase()) || current.isContentEditable) return true;
      }
      return false;
    };
    function restoreFocus() {
      if (anchor && !anchor.disabled && anchor.isConnected !== false) anchor.focus({preventScroll:true});
      else config.restoreFocus?.();
    }
    const editor=window.SSHIFTTextEditor?.create({...config,restoreFocus,
      canSave:(state)=>editable(state.entry.operation_path.split("/").slice(0,-1).join("/")),
    });
    function openEditor(state) {
      if (!editor || !state || config.isBusy() || job || dialog.open || warningDialog.open || !currentFolder(state)) return;
      config.beforeDialog?.(); closeMenu(false); editor.open(state);
    }
    function captureMenuScroll(source) {
      const positions=new Map();
      const remember=(target,node=target)=>positions.set(target,{node,top:node.scrollTop || 0,left:node.scrollLeft || 0});
      for (let node=source;node;node=parentOf(node)) remember(node);
      const scrolling=document.scrollingElement || document.documentElement || document.body;
      if (scrolling) { remember(document,scrolling); remember(window,scrolling); }
      return positions;
    }
    function cancelPress() {
      if (press) clearTimeout(press.timer);
      press=null;
    }
    function suppressClick(node,pointer) {
      if (suppressed) clearTimeout(suppressed.timer);
      suppressed={node,pointer,timer:null};
    }
    function allowClick(event) {
      if (!suppressed || !(event.target === suppressed.node || suppressed.node.contains(event.target))) return true;
      event.preventDefault(); event.stopPropagation(); return false;
    }
    function closeMenu(restore=true) {
      const wasOpen=!menu.hidden; menu.hidden=true; menuScroll=null;
      if (restore && wasOpen) restoreFocus();
    }
    function sync() {
      if (!config.getListing() || config.isBusy() || job) { cancelPress(); closeMenu(false); }
      editor?.sync();
    }
    function openMenu(entry,source,point=null,tree=false) {
      if (!config.getListing() || config.isBusy() || job || dropPending || dialog.open || warningDialog.open || editor?.isOpen()) return;
      cancelPress();
      if (config.beforeMenu) config.beforeMenu();
      anchor=source; target=snapshot(entry,tree);
      (config.menuHost?.() || document.body).append(menu); menu.hidden=false;
      menu.setAttribute("aria-label",entry ? `${entry.name} 파일 작업` : "현재 폴더 파일 작업");
      for (const action of Object.keys(labels)) {
        const button=$("manage-"+action);
        button.disabled=["upload","mkdir"].includes(action) ? false : action === "download" ? !target.downloads.length : !available(entry);
        if (action === "edit") button.disabled=!editor || entry?.kind !== "file" || !available(entry);
        if (["grant","revoke"].includes(action)) {
          const path=permissionPath(target);
          button.hidden=path === null || action === (editable(path) ? "grant" : "revoke");
          button.disabled=path === null;
        }
        if (action === "download") button.textContent=target.downloads.length > 1 ? `다운로드 (${target.downloads.length}개)` : labels.download;
        if (action === "delete") button.textContent=target.deletions.length > 1 ? `삭제 (${target.deletions.length}개)` : labels.delete;
      }
      const rect=source.getBoundingClientRect();
      const width=Math.min(200,(window.innerWidth || 1024)-16);
      menu.style.width=`${width}px`;
      const height=menu.getBoundingClientRect().height || 270;
      menu.style.left=`${Math.max(8,Math.min(point?.x ?? rect.left,(window.innerWidth || 1024)-width-8))}px`;
      menu.style.top=`${Math.max(8,Math.min(point?.y ?? rect.bottom+4,(window.innerHeight || 768)-height-8))}px`;
      menuScroll=captureMenuScroll(source);
      [...menu.children].find((node)=>!node.disabled && !node.hidden)?.focus({preventScroll:true});
    }
    function closeDialog() {
      if (draft?.action === "delete" && draft.submitting) { draft.cancelled=true; draft.controller?.abort(); }
      if (dialog.open) dialog.close(); draft=null;
      restoreFocus();
    }
    function warning(message) {
      window.alert(message);
      restoreFocus();
    }
    function closeWarning() { if (warningDialog.open) warningDialog.close(); restoreFocus(); }
    function blocked(message=BLOCKED_MESSAGE) {
      config.beforeDialog?.(); closeMenu(false);
      $("management-alert-message").textContent=message;
      warningDialog.showModal(); $("management-alert-close").focus();
    }
    async function responseError(response,transfer=null,mutation=null) {
      let data=null;
      try { data=await response.json(); } catch { /* Binary or proxy errors use fixed text. */ }
      if (transfer && (job !== transfer || transfer.controller.signal.aborted)) throw aborted();
      if (mutation && draft !== mutation) throw aborted();
      const error=Object.assign(new Error(data && typeof data.message === "string" ? data.message : `파일 작업을 완료하지 못했습니다. (HTTP ${response.status})`),{status:response.status,code:data?.code});
      error.transferOwned=Boolean(transfer);
      error.mutationOwned=Boolean(mutation);
      if (transfer?.operation === "upload" && error.status === 409 && error.code === "target_exists") warning(EXISTS_MESSAGE);
      if (config.onError) config.onError(error); throw error;
    }
    function beginTransfer(name) {
      const state={controller:new AbortController(),reader:null}; job=state;
      state.timeout=setTimeout(()=>{state.timedOut=true;state.controller.abort();},600000);
      state.idleTimeout=setTimeout(()=>{state.timedOut=true;state.controller.abort();},30000);
      config.setTransferBusy(true); sync(); closeMenu(false);
      $("management-transfer").hidden=false; $("management-progress").removeAttribute("value");
      $("management-transfer-status").textContent=name;
      $("management-cancel-transfer").hidden=false; $("management-cancel-transfer").disabled=false;
      return state;
    }
    function finishTransfer(state,message) {
      clearTimeout(state.timeout); clearTimeout(state.idleTimeout);
      if (job !== state) return;
      job=null; config.setTransferBusy(false); sync();
      $("management-cancel-transfer").hidden=true; $("management-transfer-status").textContent=message;
    }
    async function download(state) {
      if (job || config.isBusy() || dialog.open || warningDialog.open || editor?.isOpen()) return;
      if (!state?.downloads.length || !currentFolder(state)) return;
      if (state.downloads.some((entry)=>entry.kind === "file" && entry.size > MAX_BYTES)) { config.notice("다운로드는 파일당 64 MiB 이하만 지원합니다.",true); return; }
      config.beforeDownload?.();
      const transfer=beginTransfer(`${state.downloads.length}개 항목 다운로드 준비 중…`);
      let completed=0;
      try {
        for (const entry of state.downloads) {
          const headers=await config.headers();
          if (transfer.controller.signal.aborted || job !== transfer || !currentFolder(state)) throw aborted();
          transfer.requested=true;
          clearTimeout(transfer.idleTimeout);
          transfer.idleTimeout=setTimeout(()=>{transfer.timedOut=true;transfer.controller.abort();},30000);
          $("management-progress").removeAttribute("value");
          const folder=entry.kind === "directory";
          if (folder) {clearTimeout(transfer.idleTimeout);transfer.idleTimeout=null;}
          $("management-transfer-status").textContent=`${completed+1} / ${state.downloads.length} · ${entry.name} ${folder ? "ZIP 준비" : "다운로드 준비"} 중…`;
          const response=await fetch(folder ? "/api/files/download-folder" : "/api/files/download",{method:"POST",headers:{...headers,Accept:"application/octet-stream","Content-Type":"application/json"},
            body:JSON.stringify({context:state.context,path:entry.operation_path}),credentials:"same-origin",cache:"no-store",signal:transfer.controller.signal});
          if (!response.ok) await responseError(response,transfer);
          const rawLength=response.headers?.get("Content-Length"), contentType=response.headers?.get("Content-Type");
          if (typeof rawLength !== "string" || !/^\d+$/.test(rawLength) || contentType?.split(";")[0].trim().toLowerCase() !== "application/octet-stream") throw new Error("다운로드 응답을 확인하지 못했습니다.");
          const length=Number(rawLength);
          if (!Number.isSafeInteger(length) || length > MAX_BYTES) throw new Error("다운로드는 64 MiB 이하 파일만 지원합니다.");
          const chunks=[]; let received=0;
          const add=(chunk)=>{
            received+=chunk.byteLength;
            if (received > MAX_BYTES) throw new Error("다운로드는 64 MiB 이하 파일만 지원합니다.");
            chunks.push(chunk);
            $("management-progress").max=length || Math.max(received,1);
            $("management-progress").value=received;
            $("management-transfer-status").textContent=`${completed+1} / ${state.downloads.length} · ${entry.name} · ${bytes(received)} / ${bytes(length)}`;
          };
          if (response.body && typeof response.body.getReader === "function") {
            transfer.reader=response.body.getReader();
            while (true) {
              clearTimeout(transfer.idleTimeout);
              transfer.idleTimeout=setTimeout(()=>{transfer.timedOut=true;transfer.controller.abort();},30000);
              const part=await transfer.reader.read();
              if (transfer.controller.signal.aborted) throw aborted();
              if (part.done) break; add(part.value);
            }
          } else add(new Uint8Array(await response.arrayBuffer()));
          if (transfer.controller.signal.aborted || job !== transfer || !currentFolder(state)) throw aborted();
          if (length !== null && received !== length) throw new Error("다운로드가 완전히 전달되지 않았습니다. 다시 시도하세요.");
          const url=URL.createObjectURL(new Blob(chunks,{type:"application/octet-stream"}));
          const link=text("a",""); link.href=url; link.download=folder ? entry.name+".zip" : entry.name;
          document.body.append(link); link.click(); link.remove();
          setTimeout(()=>URL.revokeObjectURL(url),1000);
          transfer.reader?.releaseLock?.(); transfer.reader=null;
          completed+=1;
        }
        finishTransfer(transfer,`${completed}개 파일 다운로드를 브라우저에 전달했습니다.`);
      } catch (error) {
        transfer.controller.abort();
        if (transfer.reader) { try { await transfer.reader.cancel(); } catch { /* Fetch may already have closed. */ } }
        const current=job === transfer || error.transferOwned === true;
        const interrupted=transfer.requested && !error.status;
        let message=transfer.timedOut ? "다운로드 시간이 초과되었습니다." : error.name === "AbortError" ? "다운로드를 취소했습니다." : error.message || "다운로드하지 못했습니다.";
        if (state.downloads.length > 1) message+=` (${completed} / ${state.downloads.length}개 전달 완료)`;
        if (interrupted) message+=" 파일 탐색을 다시 열어 연결하세요.";
        finishTransfer(transfer,message);
        if (current && interrupted && config.invalidateTransfer) config.invalidateTransfer(state);
        if (current && (interrupted || error.name !== "AbortError")) config.notice(message,error.name !== "AbortError");
      }
    }
    async function renderDestination() {
      if (!draft || draft.action !== "move") return;
      const state=draft, tree=$("management-destination-tree");
      const render=(path,name)=>{
        const node=text("div","","management-destination-node");
        const row=text("div","","management-destination-row");
        const toggle=text("button",destinationExpanded.has(path) ? "▾" : "▸"); toggle.type="button";
        toggle.setAttribute("aria-label",`${name} 펼침 변경`);
        toggle.addEventListener("click",async()=>{
          if (destinationExpanded.has(path)) destinationExpanded.delete(path);
          else {
            if (!destinationCache.has(path)) {
              toggle.disabled=true;
              try { const entries=await config.listDestination(state.context,path); if (draft !== state) return; destinationCache.set(path,entries.filter((entry)=>entry.kind === "directory" && entry.path !== null)); }
              catch(error) { $("management-error").textContent=error.message; return; }
              finally { toggle.disabled=false; }
            }
            destinationExpanded.add(path);
          }
          renderDestination();
        });
        const choose=text("button",name); choose.type="button";
        choose.disabled=!editable(path) || (state.entry.kind === "directory" && (path === state.entry.operation_path || path.startsWith(state.entry.operation_path+"/")));
        if (!editable(path)) choose.title="편집 권한이 없는 폴더입니다.";
        choose.setAttribute("aria-pressed",String(path === state.destination));
        choose.addEventListener("click",()=>{state.destination=path; $("management-destination-path").textContent=absolute(state,path); renderDestination();});
        row.append(toggle,choose); node.append(row);
        if (destinationExpanded.has(path)) for (const entry of destinationCache.get(path) || []) node.append(render(entry.path,entry.name));
        return node;
      };
      tree.replaceChildren(render("","루트 폴더"));
    }
    async function startMutation(action,state) {
      if (!state || !currentFolder(state) || config.isBusy() || job || dialog.open || warningDialog.open || editor?.isOpen()) return;
      if (action === "delete") { const message=deleteBlocked(state.deletions); if (message) { blocked(message); return; } }
      else if (DESTRUCTIVE_MUTATIONS.has(action) && !canMutate(state)) { blocked(state.entry?.operation_path === "" ? "등록 루트는 삭제·이동·이름 변경할 수 없습니다." : BLOCKED_MESSAGE); return; }
      const permission=["grant","revoke"].includes(action);
      if (permission && permissionPath(state) === null) return;
      if (!permission && !["upload","mkdir"].includes(action) && !available(state.entry)) return;
      if (config.beforeDialog) config.beforeDialog();
      draft={...state,action,destination:state.entry?.operation_path?.split("/").slice(0,-1).join("/") ?? state.parent};
      if (action === "upload") { $("management-upload-input").value=""; $("management-upload-input").click(); return; }
      $("management-title").textContent=action === "delete" && state.deletions.length > 1
        ? L(`Delete ${state.deletions.length} selected items`, `선택한 ${state.deletions.length}개 항목 삭제`)
        : labelFor(action);
      const phrase = permissionConfirmation();
      $("management-description").textContent=permission
        ? L(
            `${action === "grant" ? "Enable" : "Disable"} edit permission for ${absolute(state,permissionPath(state))}. Subfolders are not inherited.${action === "grant" ? ` Type the confirmation phrase exactly: ${phrase}` : ""}`,
            `${absolute(state,permissionPath(state))}의 편집 권한을 ${action === "grant" ? "추가" : "해제"}합니다. 하위 폴더에는 상속되지 않습니다.${action === "grant" ? ` 확인 문구를 정확히 입력하세요: ${phrase}` : ""}`
          )
        : action === "mkdir"
          ? L(`Create a new folder in ${absolute(state,state.parent)}.`, `${absolute(state,state.parent)}에 새 폴더를 만듭니다.`)
          : action === "delete"
            ? state.deletions.map((entry)=>`${entry.name} · ${absolute(state,entry.operation_path)}`).join("\n")
            : `${state.entry.name} · ${absolute(state,state.entry.operation_path)}`;
      $("management-permission-label").hidden=action !== "grant"; $("management-permission").value="";
      $("management-name-label").hidden=!['mkdir','rename'].includes(action);
      $("management-name").value=action === "rename" ? state.entry.name : "";
      const deleteFolders=action === "delete" ? state.deletions.filter((entry)=>entry.kind === "directory") : [];
      $("management-recursive-label").hidden=!deleteFolders.length;
      $("management-recursive").checked=false;
      $("management-destination").hidden=action !== "move";
      $("management-confirm").textContent=action === "move" ? L("Move Here", "여기로 이동") : labelFor(action);
      $("management-confirm").disabled=false;
      $("management-error").textContent="";
      $("management-delete-preview").replaceChildren();
      if (action === "delete") $("management-description").textContent+="\n영구 삭제합니다. 하위 폴더도 각각 편집 권한이 있어야 삭제할 수 있습니다.";
      if (action === "move") { destinationCache.clear(); destinationExpanded.clear(); renderDestination(); $("management-destination-path").textContent=absolute(state,draft.destination); }
      dialog.showModal();
      (action === "grant" ? $("management-permission") : ["mkdir","rename"].includes(action) ? $("management-name") : $("management-close")).focus();
      if (deleteFolders.length) {
        const preview=draft; $("management-confirm").disabled=true;
        $("management-delete-preview").textContent="폴더 내용을 확인하는 중…";
        try {
          const contents=[];
          for (const folder of deleteFolders) {
            const entries=await config.listDestination(state.context,folder.operation_path);
            if (draft !== preview || !currentFolder(preview)) return;
            if (deleteFolders.length > 1) contents.push(text("p",`${folder.name} · ${absolute(state,folder.operation_path)}`));
            contents.push(text("p",`직계 항목 ${entries.length}개. 하위 폴더 안의 항목은 이 미리보기에 포함하지 않습니다. 삭제하면 그 내용도 함께 삭제합니다.`),...entries.slice(0,20).map((entry)=>text("p",entry.name)));
            if (entries.length > 20) contents.push(text("p",`외 ${entries.length-20}개 항목`));
          }
          const message=deleteBlocked(preview.deletions); if (message) throw new Error(message);
          $("management-delete-preview").replaceChildren(...contents);
          preview.checkedContents=true; $("management-confirm").disabled=false;
        } catch(error) { if (draft === preview) { $("management-delete-preview").textContent=""; $("management-error").textContent=error.message || "폴더 내용을 확인하지 못했습니다."; } }
      }
    }
    async function deleteSelection(state) {
      const entries=state.deletions, total=entries.length;
      state.submitting=true; state.controller=new AbortController(); state.completed=0;
      const operation={controller:state.controller,operation:"delete"}; job=operation;
      operation.timeout=setTimeout(()=>{state.timedOut=true;state.controller.abort();},600000);
      $("management-confirm").disabled=true;
      try {
        for (let index=0;index<total;index++) {
          const remaining=entries.slice(index), entry=entries[index];
          if (state.controller.signal.aborted || draft !== state || !currentFolder(state)) throw aborted();
          if (!sameDeleteTargets(state,remaining)) throw new Error("선택한 삭제 대상이 바뀌었습니다. 폴더 내용을 확인한 뒤 다시 선택하세요.");
          const message=deleteBlocked(remaining); if (message) throw new Error(message);
          $("management-description").textContent=`${index+1} / ${total} · ${entry.name} 삭제 중…`;
          const headers=await config.headers();
          if (state.controller.signal.aborted || draft !== state || !currentFolder(state)) throw aborted();
          if (!sameDeleteTargets(state,remaining)) throw new Error("선택한 삭제 대상이 바뀌었습니다. 폴더 내용을 확인한 뒤 다시 선택하세요.");
          const revoked=deleteBlocked(remaining); if (revoked) throw new Error(revoked);
          state.requested=true;
          const data={context:state.context,path:entry.operation_path,confirmed:true,recursive:entry.kind === "directory"};
          const response=await fetch("/api/files/delete",{method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify(data),credentials:"same-origin",cache:"no-store",signal:state.controller.signal});
          if (!response.ok) await responseError(response,null,state);
          const result=await response.json();
          if (result?.status !== "ok") throw new Error("삭제 결과를 확인하지 못했습니다. 폴더 내용을 다시 확인하세요.");
          state.completed+=1; state.requested=false;
          if (state.controller.signal.aborted || draft !== state || !currentFolder(state)) throw aborted();
          await config.refreshChanged({...state,entry,deletions:[entry]},data);
          if (draft !== state || config.getListing()?.context !== state.context || index+1 < total && !currentFolder(state)) throw aborted();
        }
        state.submitting=false; closeDialog();
        config.notice(total > 1 ? `${total}개 항목 삭제 완료` : "삭제 완료");
      } catch (error) {
        const interrupted=state.requested && !error.status;
        let message=state.timedOut ? "삭제 시간이 초과되었습니다." : error.name === "AbortError" ? "삭제를 중단했습니다." : error.message || "삭제하지 못했습니다.";
        message+=` (${state.completed} / ${total}개 삭제 완료)`;
        if (interrupted) message+=" 마지막 요청의 삭제 완료 여부는 폴더 내용을 다시 확인하세요.";
        if (draft === state) { $("management-error").textContent=message; $("management-description").textContent="남은 항목은 삭제하지 않았습니다. 내용을 확인한 뒤 다시 선택하세요."; }
        const current=draft === state || error.mutationOwned || state.cancelled && state.generation === generation;
        if (interrupted && current) config.invalidateTransfer?.(state);
        if (current) config.notice(message,true);
      } finally {
        clearTimeout(operation.timeout);
        if (job === operation) job=null;
        state.submitting=false; state.finished=true;
        // A completed or partially failed snapshot cannot submit its deleted items again.
        if (draft === state) $("management-confirm").disabled=true;
        sync();
      }
    }
    async function submitMutation(event) {
      event.preventDefault();
      const state=draft; if (!state || job || state.submitting || state.finished) return;
      if (state.action === "delete") { const message=deleteBlocked(state.deletions); if (message) { closeDialog(); blocked(message); return; } }
      else if (DESTRUCTIVE_MUTATIONS.has(state.action) && !canMutate(state)) { closeDialog(); blocked(); return; }
      if (state.action === "upload") return;
      if (!currentFolder(state)) { closeDialog(); config.notice("작업할 폴더가 바뀌었습니다. 다시 선택하세요.",true); return; }
      if (state.action === "overwrite") {
        if (!editable(state.parent)) { closeDialog(); blocked(); return; }
        closeDialog(); await uploadFiles({...state,action:"upload",overwriteConfirmed:true},state.files); return;
      }
      const permission=["grant","revoke"].includes(state.action);
      const expectedPhrase = permissionConfirmation();
      if (state.action === "grant" && $("management-permission").value !== expectedPhrase && $("management-permission").value !== PERMISSION_CONFIRMATION) {
        $("management-error").textContent=L(`Enter "${expectedPhrase}" exactly.`, "편집 권한 추가를 정확히 입력하세요.");
        $("management-permission").focus(); return;
      }
      if (state.action === "move" && !editable(state.destination)) { $("management-error").textContent="이동 목적지 폴더에도 편집 권한을 추가하세요."; return; }
      if (state.action === "delete" && state.deletions.some((entry)=>entry.kind === "directory") && (!state.checkedContents || !$("management-recursive").checked)) { $("management-error").textContent="확인한 폴더와 하위 내용 삭제에 동의하세요."; return; }
      if (state.action === "delete") { await deleteSelection(state); return; }
      const name=$("management-name").value;
      if (['mkdir','rename'].includes(state.action) && (!name || /[\/\\\u0000-\u001f\u007f]/.test(name) || ['.','..'].includes(name))) { $("management-error").textContent="경로 구분자가 없는 이름을 입력하세요."; $("management-name").focus(); return; }
      const data={context:state.context,path:permission ? permissionPath(state) : state.action === "mkdir" ? state.parent : state.entry.operation_path};
      if (['mkdir','rename'].includes(state.action)) data.name=name;
      if (state.action === "delete") { data.confirmed=true; data.recursive=state.entry.kind === "directory" && $("management-recursive").checked; }
      if (state.action === "move") data.destination=[state.destination,state.entry.operation_path.split("/").at(-1)].filter(Boolean).join("/");
      if (permission) { data.enabled=state.action === "grant"; data.confirmation=data.enabled ? $("management-permission").value : ""; }
      state.submitting=true; $("management-confirm").disabled=true;
      try {
        const headers=await config.headers(); if (draft !== state) return;
        const response=await fetch('/api/files/'+(permission ? 'permissions' : state.action),{method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify(data),credentials:"same-origin",cache:"no-store"});
        if (!response.ok) await responseError(response,null,state);
        const result=await response.json(); if (draft !== state) return;
        if (result?.status !== "ok") throw new Error("파일 작업 결과를 확인하지 못했습니다. 폴더 내용을 다시 확인하세요.");
        if (permission) {
          if (!Array.isArray(result.editable_paths) || typeof result.editable !== "boolean") throw new Error("편집 권한 결과를 확인하지 못했습니다. 폴더를 새로고침하세요.");
          config.permissionChanged?.(result,state);
        }
        closeDialog(); await config.refreshChanged(state,data);
        if (config.getListing()?.context === state.context) config.notice(`${labels[state.action]} 완료`);
      } catch(error) {
        if (draft === state) $("management-error").textContent=error.message || "파일 작업을 완료하지 못했습니다.";
        else if (error.mutationOwned) config.notice(error.message || "파일 작업을 완료하지 못했습니다.",true);
      }
      finally { state.submitting=false; if(draft === state) $("management-confirm").disabled=false; }
    }
    function validUploadName(name,parent) {
      if (typeof name !== "string" || !name || [".",".."].includes(name) || /[\/\\\p{Cc}\p{Cf}\p{Cs}]/u.test(name)) return false;
      // Reject unpaired surrogates before the metadata header is encoded.
      for (let index=0;index<name.length;index++) {
        const code=name.charCodeAt(index);
        if (code >= 0xd800 && code <= 0xdbff) {
          const next=name.charCodeAt(++index); if (!(next >= 0xdc00 && next <= 0xdfff)) return false;
        } else if (code >= 0xdc00 && code <= 0xdfff) return false;
      }
      const encoded=(value)=>encodeURIComponent(value).replace(/%[0-9A-F]{2}/g,"x").length;
      return encoded(name) <= 255 && encoded([parent,name].filter(Boolean).join("/")) <= 1024;
    }
    function preflightUploads(state,files) {
      if (!files.length) return false;
      if (files.length > MAX_UPLOAD_FILES) { warning("파일은 한 번에 최대 32개까지 업로드할 수 있습니다."); return false; }
      const listing=config.getListing();
      const names=new Set(), existing=new Map(listing?.path === state.parent ? listing.entries.map((entry)=>[entry.name,entry]) : []), replacements=[];
      for (const file of files) {
        if (!file || !validUploadName(file.name,state.parent) || !Number.isSafeInteger(file.size) || file.size < 0) { warning("업로드할 파일 이름과 크기를 확인하세요. 폴더는 끌어 업로드할 수 없습니다."); return false; }
        if (file.size > MAX_BYTES) { warning("업로드는 64 MiB 이하 파일만 지원합니다."); return false; }
        if (names.has(file.name)) { warning("업로드할 파일끼리 이름이 같습니다. 이름을 바꾼 뒤 다시 선택하세요."); return false; }
        if (existing.has(file.name)) {
          const entry=existing.get(file.name);
          if (!editable(state.parent) || entry.kind !== "file" || !available(entry)) { warning(EXISTS_MESSAGE); return false; }
          replacements.push(file.name);
        }
        names.add(file.name);
      }
      state.overwrites=new Set(replacements);
      if (replacements.length && !state.overwriteConfirmed) {
        config.beforeDialog?.();
        draft={...state,action:"overwrite",files};
        $("management-title").textContent="파일 갱신 확인";
        $("management-description").textContent=`${absolute(state,state.parent)}의 기존 파일 ${replacements.length}개를 새 내용으로 덮어씁니다. 기존 내용은 복구할 수 없습니다.\n${replacements.join("\n")}`;
        for (const id of ["management-name-label","management-permission-label","management-recursive-label","management-destination"]) $(id).hidden=true;
        $("management-delete-preview").replaceChildren(); $("management-error").textContent="";
        $("management-confirm").textContent="파일 갱신"; $("management-confirm").disabled=false;
        dialog.showModal(); $("management-close").focus(); return false;
      }
      return true;
    }
    async function uploadFiles(state,files) {
      if (!state || state.action !== "upload" || !files.length || job || config.isBusy() || dialog.open || warningDialog.open || editor?.isOpen()) return;
      if (!currentFolder(state)) { draft=null; config.notice("업로드할 폴더가 바뀌었습니다. 다시 파일을 선택하세요.",true); return; }
      if (!preflightUploads(state,files)) return;
      draft=null;
      const transfer=beginTransfer(`${files.length}개 파일 업로드 준비 중…`);
      transfer.operation="upload";
      let completed=0;
      try {
        for (const file of files) {
          if (transfer.controller.signal.aborted || job !== transfer) throw aborted();
          if (!currentFolder(state)) throw new Error("업로드할 폴더가 바뀌었습니다. 남은 파일을 전송하지 않았습니다.");
          transfer.requested=false;
          if (state.overwrites.has(file.name) && !editable(state.parent)) throw new Error("편집 권한이 해제되어 파일 갱신을 중단했습니다.");
          const metadata=JSON.stringify({context:state.context,path:state.parent,name:file.name,size:file.size,...(state.overwrites.has(file.name) ? {overwrite:true} : {})}).replace(/[^\x20-\x7e]/g,(char)=>"\\u"+char.charCodeAt(0).toString(16).padStart(4,"0"));
          clearTimeout(transfer.idleTimeout);
          transfer.idleTimeout=setTimeout(()=>{transfer.timedOut=true;transfer.controller.abort();},30000);
          const headers=await config.headers();
          if (transfer.controller.signal.aborted || job !== transfer) throw aborted();
          if (!currentFolder(state)) throw new Error("업로드할 폴더가 바뀌었습니다. 남은 파일을 전송하지 않았습니다.");
          const response=await new Promise((resolve,reject)=>{
            const request=new XMLHttpRequest(); transfer.request=request;
            let settled=false;
            const abort=()=>request.abort();
            const done=(error,result)=>{
              if (settled) return; settled=true;
              transfer.controller.signal.removeEventListener("abort",abort);
              if(error) reject(error); else resolve(result);
            };
            request.open("POST","/api/files/upload"); request.withCredentials=true; request.timeout=600000;
            for(const [key,value] of Object.entries({...headers,"Content-Type":"application/octet-stream","X-SSHIFT-Metadata":metadata})) request.setRequestHeader(key,value);
            const progress=(loaded)=>{
              if (transfer.controller.signal.aborted || job !== transfer) return;
              clearTimeout(transfer.idleTimeout);
              transfer.idleTimeout=setTimeout(()=>{transfer.timedOut=true;transfer.controller.abort();},30000);
              $("management-progress").max=file.size || 1; $("management-progress").value=loaded;
              $("management-transfer-status").textContent=`${completed+1} / ${files.length} · ${file.name} · ${bytes(loaded)} / ${bytes(file.size)}`;
            };
            request.upload.onprogress=(event)=>progress(event.loaded);
            request.upload.onload=()=>{
              if(transfer.controller.signal.aborted || job !== transfer)return;
              progress(file.size); clearTimeout(transfer.idleTimeout); transfer.idleTimeout=null;
              $("management-transfer-status").textContent+=" · 서버 처리 중…";
            };
            request.onload=()=>done(null,{ok:request.status>=200 && request.status<300,status:request.status,json:async()=>JSON.parse(request.responseText)});
            request.onerror=()=>done(new Error("업로드 연결이 끊겼습니다. 폴더에서 결과를 다시 확인하세요."));
            request.onabort=()=>done(aborted());
            request.ontimeout=()=>{transfer.timedOut=true;done(aborted());};
            transfer.controller.signal.addEventListener("abort",abort,{once:true});
            progress(0); transfer.requested=true; request.send(file);
          });
          if (transfer.controller.signal.aborted || job !== transfer) throw aborted();
          if (!response.ok) await responseError(response,transfer);
          const result=await response.json();
          if (transfer.controller.signal.aborted || job !== transfer) throw aborted();
          if (result?.status !== "ok") throw new Error("업로드 결과를 확인하지 못했습니다. 폴더에서 결과를 다시 확인하세요.");
          completed++; transfer.requested=false;
        }
        clearTimeout(transfer.idleTimeout); transfer.idleTimeout=null;
        if (!currentFolder(state)) throw new Error("업로드할 폴더가 바뀌었습니다. 결과를 해당 폴더에서 확인하세요.");
        await config.refreshChanged(state,{name:files.at(-1).name});
        if (transfer.controller.signal.aborted || job !== transfer) throw aborted();
        finishTransfer(transfer,files.length === 1 ? `${files[0].name} 업로드 완료` : `${completed} / ${files.length}개 파일 업로드 완료`);
      } catch(error) {
        transfer.controller.abort(); const current=job === transfer || error.transferOwned === true;
        const interrupted=transfer.requested && (!error.status || ["request_timeout","file_changed","transfer_limit"].includes(error.code));
        let message=transfer.timedOut ? "업로드 시간이 초과되었습니다. 폴더에서 결과를 다시 확인하세요." : error.name === "AbortError" ? "업로드 취소를 요청했습니다. 임시 파일이나 업로드 완료 여부를 폴더에서 다시 확인하세요." : error.message || "업로드하지 못했습니다.";
        if (files.length > 1) message=`${completed} / ${files.length}개 파일 완료. ${message} 남은 파일은 전송하지 않았습니다.`;
        if(interrupted) message+=" 파일 탐색을 다시 열어 연결하세요.";
        if (current && completed && !interrupted && currentFolder(state)) {
          try { await config.refreshChanged(state,{}); } catch { /* The listing handler reports its own failure. */ }
        }
        finishTransfer(transfer,message);
        if(current && interrupted && config.invalidateTransfer) config.invalidateTransfer(state);
        if (current && (interrupted || error.name !== "AbortError")) config.notice(message,error.name !== "AbortError");
        if(current && error.code === "target_exists") restoreFocus();
      }
    }
    function upload() {
      const state=draft, files=Array.from($("management-upload-input").files || []);
      return uploadFiles(state,files);
    }
    function wireContext(node,entry,area=false,tree=false) {
      const eligible=(event)=>!area || (!entryAt(event.target) && !editableAt(event.target,node));
      const ready=()=>config.getListing() && !config.isBusy() && !job && !dropPending && !dialog.open && !warningDialog.open && !editor?.isOpen();
      const select=()=>{if (entry && !tree) config.select(entry,{context:true});};
      const source=()=>tree ? node.querySelector(".tree-label") || node : node;
      node.addEventListener("contextmenu",(event)=>{
        if (!eligible(event)) return;
        event.preventDefault(); event.stopPropagation();
        if (!allowClick(event)) return;
        if (!ready()) return;
        if (press?.node === node) suppressClick(node,press.pointer);
        select();
        const point=event.clientX || event.clientY ? {x:event.clientX || 0,y:event.clientY || 0} : null;
        openMenu(entry,source(),point,tree);
      });
      node.addEventListener("keydown",(event)=>{
        if (!eligible(event) || !((event.key === "F10" && event.shiftKey) || event.key === "ContextMenu")) return;
        event.preventDefault(); event.stopPropagation();
        if (event.repeat || !ready()) return;
        select(); openMenu(entry,source(),null,tree);
      });
      node.addEventListener("pointerdown",(event)=>{
        if (!eligible(event) || !["touch","pen"].includes(event.pointerType)) return;
        cancelPress();
        if (event.isPrimary === false || touchPointers.size > 1 || config.isBusy() || job || dropPending || dialog.open || warningDialog.open || editor?.isOpen()) return;
        const state=snapshot(entry,tree); if (!state) return;
        const next={node,pointer:event.pointerId,x:event.clientX || 0,y:event.clientY || 0}; press=next;
        next.timer=setTimeout(()=>{
          if (press !== next) return;
          press=null;
          if (!currentFolder(state) || config.isBusy() || job || dropPending || dialog.open || warningDialog.open || editor?.isOpen() || node.isConnected === false) return;
          suppressClick(node,next.pointer); select(); openMenu(entry,source(),{x:next.x,y:next.y},tree);
        },550);
      });
    }
    const carriesFiles=(event)=>Array.from(event.dataTransfer?.types || []).includes("Files");
    async function acceptDrop(event,area) {
      if (!carriesFiles(event)) return;
      event.preventDefault(); event.stopPropagation();
      area.classList.remove("file-drop-active"); cancelPress();
      if (!config.getListing() || config.isBusy() || job || dropPending || dialog.open || warningDialog.open || editor?.isOpen()) return;
      const state={...snapshot(null),action:"upload"}, identity=generation;
      const items=Array.from(event.dataTransfer.items || []).filter((item)=>item.kind === "file");
      const number=Math.max(items.length,event.dataTransfer.files?.length || 0);
      anchor=area;
      if (number > MAX_UPLOAD_FILES) { warning("파일은 한 번에 최대 32개까지 업로드할 수 있습니다."); return; }
      // Capture every item while the drop data store is readable, before awaiting handles.
      const candidates=items.map((item)=>{
        try {
          const file=item.getAsFile?.();
          if (typeof item.webkitGetAsEntry === "function") return {file,entry:item.webkitGetAsEntry()};
          if (typeof item.getAsFileSystemHandle === "function") return {file,handle:item.getAsFileSystemHandle()};
        } catch { /* Unsupported or unreadable items fail the whole batch below. */ }
        return {file:null,entry:null};
      });
      dropPending=true; closeMenu(false);
      try {
        const entries=await Promise.all(candidates.map(async(item)=>item.entry || (item.handle ? await item.handle : null)));
        if (identity !== generation) return;
        if (!items.length || entries.some((entry)=>!entry || entry.isDirectory || entry.kind === "directory" || !(entry.isFile || entry.kind === "file")) || candidates.some((item)=>!item.file)) {
          warning("폴더는 끌어 업로드할 수 없습니다. 일반 파일만 선택하거나 파일 선택을 이용하세요."); return;
        }
        if (!currentFolder(state)) { config.notice("업로드할 폴더가 바뀌었습니다. 다시 파일을 선택하세요.",true); return; }
        dropPending=false;
        await uploadFiles(state,candidates.map((item)=>item.file));
      } catch {
        if (identity === generation) warning("끌어 놓은 파일을 확인하지 못했습니다. 파일 선택을 이용하세요.");
      } finally { if (identity === generation) dropPending=false; }
    }
    for (const action of Object.keys(labels)) $("manage-"+action).addEventListener("click",()=>{
      const state=target; closeMenu(false);
      if (action === "download") download(state); else if (action === "edit") openEditor(state); else startMutation(action,state);
    });
    menu.addEventListener("keydown",(event)=>{
      const items=[...menu.children].filter((node)=>!node.disabled && !node.hidden);
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); closeMenu(); }
      if (['ArrowDown','ArrowUp','Home','End'].includes(event.key)) {
        event.preventDefault(); const index=items.indexOf(document.activeElement);
        items[event.key === "Home" ? 0 : event.key === "End" ? items.length-1 : (index+(event.key === "ArrowDown" ? 1 : -1)+items.length)%items.length]?.focus();
      }
    });
    document.addEventListener("keydown",(event)=>{
      if (event.key !== "Escape" || menu.hidden) return;
      event.preventDefault(); event.stopPropagation(); closeMenu();
    });
    document.addEventListener("pointerdown",(event)=>{
      if (suppressed?.timer) { clearTimeout(suppressed.timer); suppressed=null; }
      if (["touch","pen"].includes(event.pointerType)) {
        touchPointers.add(event.pointerId); if (touchPointers.size > 1) cancelPress();
      }
      if (!menu.hidden && !menu.contains(event.target) && event.target !== anchor) closeMenu(false);
    },true);
    document.addEventListener("pointermove",(event)=>{
      if (press && event.pointerId === press.pointer && Math.hypot((event.clientX || 0)-press.x,(event.clientY || 0)-press.y) > 10) cancelPress();
    },true);
    for (const kind of ["pointerup","pointercancel"]) document.addEventListener(kind,(event)=>{
      touchPointers.delete(event.pointerId); if (press?.pointer === event.pointerId) cancelPress();
      if (suppressed && suppressed.pointer === event.pointerId) {
        const state=suppressed;
        state.timer=setTimeout(()=>{if (suppressed === state) suppressed=null;},1200);
      }
    },true);
    document.addEventListener("scroll",(event)=>{
      cancelPress();
      if (menu.contains(event.target)) return;
      const position=menuScroll?.get(event.target);
      // A queued scroll notification from before opening must not dismiss a new menu.
      if (position && position.top === (position.node.scrollTop || 0) && position.left === (position.node.scrollLeft || 0)) return;
      closeMenu(false);
    },true);
    for (const kind of ["dragover","drop"]) document.addEventListener(kind,(event)=>{
      // Only native external file drags need protection against opening a local file.
      if (!carriesFiles(event)) return;
      event.preventDefault();
      if (kind === "dragover" && ![...dropAreas].some((area)=>area.contains(event.target))) event.dataTransfer.dropEffect="none";
    },true);
    $("management-form").addEventListener("submit",submitMutation);
    $("management-close").addEventListener("click",closeDialog);
    dialog.addEventListener("cancel",(event)=>{event.preventDefault(); closeDialog();});
    $("management-alert-close").addEventListener("click",closeWarning);
    warningDialog.addEventListener("cancel",(event)=>{event.preventDefault();closeWarning();});
    $("management-upload-input").addEventListener("change",upload);
    $("management-cancel-transfer").addEventListener("click",()=>{
      if (!job) return; job.controller.abort(); if (job.reader) job.reader.cancel().catch(()=>{});
      $("management-transfer-status").textContent="전송을 취소하는 중…"; $("management-cancel-transfer").disabled=true;
    });
    return {sync,allowClick,isBusy:()=>Boolean(job),dialogOpen:()=>dialog.open || warningDialog.open || Boolean(editor?.isOpen()),
      openEditor(entry,source) {anchor=source;openEditor(snapshot(entry));},
      contextActions(node,entry,options={}) {
        entryNodes.set(node,entry); wireContext(node,entry,false,options.tree === true);
      },
      areaActions(area) {
        if (areas.has(area)) return; areas.add(area); dropAreas.add(area);
        if (!(area.tabIndex >= 0)) area.tabIndex=0;
        wireContext(area,null,true);
        area.addEventListener("dragover",(event)=>{
          if (!carriesFiles(event)) return;
          event.preventDefault();
          const ready=Boolean(config.getListing()) && !config.isBusy() && !job && !dropPending && !dialog.open && !warningDialog.open && !editor?.isOpen();
          event.dataTransfer.dropEffect=ready ? "copy" : "none";
          area.classList.toggle("file-drop-active",ready); cancelPress();
        });
        area.addEventListener("dragleave",(event)=>{if (!area.contains(event.relatedTarget)) area.classList.remove("file-drop-active");});
        area.addEventListener("drop",(event)=>acceptDrop(event,area));
      },
      reset() {
        editor?.reset();
        if (warningDialog.open) warningDialog.close();
        generation++; dropPending=false; cancelPress(); touchPointers.clear();
        if (suppressed) clearTimeout(suppressed.timer); suppressed=null;
        for (const area of dropAreas) area.classList.remove("file-drop-active");
        closeMenu(false); if (dialog.open) dialog.close(); draft=null; target=null;
        if (job) { const state=job; job=null; clearTimeout(state.timeout); clearTimeout(state.idleTimeout); state.controller.abort(); config.setTransferBusy(false); }
        $("management-transfer").hidden=true; sync();
      },
    };
  }};
})();
