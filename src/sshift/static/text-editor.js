"use strict";

(() => {
  const L = (en, ko) => (typeof window !== "undefined" && window.SSHIFTI18n) ? window.SSHIFTI18n.tr(en, ko) : ko;
  const LIMIT=1024 * 1024;
  const revision=(value)=>typeof value === "string" && /^[a-f0-9]{64}$/.test(value);
  const normalize=(value)=>value.replace(/\r\n|\r/g,"\n");
  window.SSHIFTTextEditor={create(config) {
    const $=(id)=>document.getElementById(id);
    const dialog=$("text-editor"), input=$("text-editor-content");
    const encoder=new TextEncoder();
    let draft=null, pending=null, sequence=0;
    const current=(state)=>draft === state && config.getListing()?.context === state.context;
    const dirty=()=>Boolean(draft?.loaded && input.value !== draft.baseline);
    const allowed=(state)=>config.canSave(state);
    function encoded(state) {
      const lines=normalize(input.value).split("\n");
      return encoder.encode((state.bom ? "\ufeff" : "")+lines.map((line,index)=>line+(index < lines.length-1 ? state.breaks[index] || state.newline : "")).join(""));
    }
    function controls() {
      const state=draft, waiting=Boolean(pending), changed=dirty();
      input.disabled=waiting || !state?.loaded;
      input.readOnly=Boolean(state && !allowed(state));
      $("text-editor-save").disabled=waiting || !state?.loaded || !allowed(state) || !changed;
      $("text-editor-reload").disabled=waiting || !state?.loaded;
      $("text-editor-close").disabled=pending?.saving === true;
      $("text-editor-dirty").textContent=changed ? L("Unsaved changes", "저장하지 않은 변경 사항") : "";
      $("text-editor-permission").textContent=state && !allowed(state)
        ? L("Read-only. Enable edit permission on this folder and reopen to save.", "읽기 전용입니다. 해당 폴더에 편집 권한을 추가한 뒤 다시 열면 저장할 수 있습니다.")
        : L("UTF-8 · Max 1 MiB · Ctrl/⌘+S to save", "UTF-8 · 최대 1 MiB · Ctrl/⌘+S로 저장");
      dialog.setAttribute("aria-busy",String(waiting));
    }
    function reset(restore=false) {
      const request=pending;
      pending=null; draft=null; sequence++;
      if (request) {
        clearTimeout(request.timer); request.controller.abort();
        config.setTransferBusy(false);
      }
      input.value="";
      $("text-editor-path").textContent="";
      $("text-editor-status").textContent="";
      $("text-editor-error").textContent="";
      $("text-editor-dirty").textContent="";
      if (dialog.open) dialog.close();
      if (restore) config.restoreFocus?.();
    }
    function close() {
      if (pending?.saving) return;
      if (dirty() && !window.confirm(L("Discard unsaved changes and close?", "저장하지 않은 변경 사항을 버리고 닫을까요?"))) return;
      reset(true);
    }
    async function request(state,saving,body) {
      const job={controller:new AbortController(),saving,id:++sequence};
      pending=job;
      job.timer=setTimeout(()=>{job.timedOut=true;job.controller.abort();},600000);
      config.setTransferBusy(true); controls();
      $("text-editor-error").textContent="";
      $("text-editor-status").textContent=saving ? L("Saving file…", "파일 저장 중…") : L("Loading text file…", "텍스트 파일을 읽는 중…");
      try {
        const headers=await config.headers();
        if (pending !== job || !current(state)) return null;
        const metadata={context:state.context,path:state.entry.operation_path,revision:state.revision,size:body?.byteLength};
        const response=await fetch(saving ? "/api/files/text/save" : "/api/files/text/read",{
          method:"POST",headers:saving ? {...headers,"Content-Type":"application/octet-stream",
            "X-SSHIFT-Metadata":JSON.stringify(metadata).replace(/[^\x20-\x7e]/g,(char)=>"\\u"+char.charCodeAt(0).toString(16).padStart(4,"0"))} : {...headers,"Content-Type":"application/json"},
          body:saving ? body : JSON.stringify({context:state.context,path:state.entry.operation_path}),
          credentials:"same-origin",cache:"no-store",signal:job.controller.signal,
        });
        const data=await response.json();
        if (pending !== job || !current(state) || job.controller.signal.aborted) return null;
        if (!response.ok || data.status !== "ok") throw Object.assign(new Error(data.message || "파일 작업을 완료하지 못했습니다."),{status:response.status,code:data.code});
        if (data.context !== state.context || data.path !== state.entry.operation_path || !revision(data.revision) || !Number.isSafeInteger(data.size) || data.size < 0 || data.size > LIMIT) throw new Error("텍스트 파일 응답을 확인하지 못했습니다.");
        return data;
      } catch(error) {
        if (pending !== job || !current(state)) return null;
        const message=error.code === "file_changed" ? "원격 파일이 변경되었습니다. 입력한 내용은 유지했습니다. 내용을 복사하거나 다시 불러온 뒤 수정하세요."
          : job.timedOut ? "응답 시간이 초과되었습니다. 저장을 요청했다면 원격 파일을 다시 확인하세요."
          : error.message || "파일 작업을 완료하지 못했습니다. 입력한 내용은 유지했습니다.";
        $("text-editor-error").textContent=message;
        config.onError?.(error);
        return null;
      } finally {
        clearTimeout(job.timer);
        if (pending === job) {
          pending=null; config.setTransferBusy(false);
          if (current(state)) {$("text-editor-status").textContent="";controls();}
        }
      }
    }
    async function load(state) {
      const result=await request(state,false);
      if (!result || !current(state)) return;
      if (typeof result.content !== "string" || encoder.encode(result.content).byteLength !== result.size) {
        $("text-editor-error").textContent="텍스트 파일 응답을 확인하지 못했습니다."; return;
      }
      state.bom=result.content.startsWith("\ufeff");
      const source=state.bom ? result.content.slice(1) : result.content;
      state.breaks=source.match(/\r\n|\r|\n/g) || [];
      state.newline=state.breaks[0] || "\n";
      state.baseline=normalize(source); state.revision=result.revision; state.loaded=true;
      input.value=state.baseline; controls(); input.focus();
    }
    async function save() {
      const state=draft;
      if (!state?.loaded || pending || !current(state) || !dirty()) return;
      if (!allowed(state)) {controls();return;}
      const body=encoded(state);
      if (body.byteLength > LIMIT) {$("text-editor-error").textContent="텍스트 편집은 UTF-8 기준 1 MiB까지 지원합니다.";return;}
      const result=await request(state,true,body);
      if (!result || !current(state)) return;
      if (result.size !== body.byteLength) {$("text-editor-error").textContent="저장 결과를 확인하지 못했습니다. 원격 파일을 다시 확인하세요.";return;}
      state.revision=result.revision; state.baseline=normalize(input.value);
      $("text-editor-status").textContent=L("Saved.", "저장했습니다."); controls();
      try {await config.refreshChanged?.({...state,action:"text-save"},{path:state.entry.operation_path});}
      catch(error) {if (current(state)) {$("text-editor-error").textContent="저장했지만 목록을 갱신하지 못했습니다.";config.onError?.(error);}}
    }
    input.addEventListener("input",controls);
    $("text-editor-save").addEventListener("click",save);
    $("text-editor-close").addEventListener("click",close);
    $("text-editor-reload").addEventListener("click",()=>{
      if (!draft || pending || dirty() && !window.confirm("수정한 내용을 버리고 원격 파일을 다시 불러올까요?")) return;
      load(draft);
    });
    dialog.addEventListener("cancel",(event)=>{event.preventDefault();close();});
    dialog.addEventListener("keydown",(event)=>{
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") {event.preventDefault();event.stopPropagation();save();}
    });
    window.addEventListener("beforeunload",(event)=>{if (dirty()) {event.preventDefault();event.returnValue="";}});
    return {
      async open(state) {
        if (pending || !state?.entry || state.entry.kind !== "file" || typeof state.entry.operation_path !== "string" || !state.entry.operation_path) return;
        if (state.entry.size > LIMIT) {config.notice("텍스트 편집은 1 MiB 이하 파일만 지원합니다.",true);return;}
        if (draft && dirty() && !window.confirm("저장하지 않은 변경 사항을 버리고 다른 파일을 열까요?")) return;
        reset(); draft={...state,loaded:false};
        $("text-editor-path").textContent=`${state.root.replace(/\/$/,"")}/${state.entry.operation_path}`;
        dialog.showModal(); controls();
        await load(draft);
      },
      isOpen:()=>dialog.open,
      sync() {if (draft && !current(draft)) reset();else if (draft) controls();},
      reset,
    };
  }};
})();
