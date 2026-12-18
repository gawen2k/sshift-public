const operationalRequests=(requests)=>requests.filter((request)=>(request.path || request.endpoint)!=="/api/files/activity");
const requestCount=(requests)=>operationalRequests(requests).length;
// Shared assertions for the two shipped UI integrations, using mock HTTP only.
const assert=require("node:assert/strict");
const fs=require("node:fs"), path=require("node:path");
const managementIds=["management-alert","management-alert-message","management-alert-close","management-menu","manage-upload","manage-mkdir","manage-download","manage-move","manage-rename","manage-delete","manage-grant","manage-revoke","management-permission-label","management-permission","management-upload-input","management-dialog","management-form","management-title","management-description","management-name-label","management-name","management-delete-preview","management-recursive-label","management-recursive","management-destination","management-destination-path","management-destination-tree","management-error","management-close","management-confirm","management-transfer","management-transfer-status","management-progress","management-cancel-transfer"];
const descendants=(node)=>[node,...node.children.flatMap(descendants)];
async function flush(){for(let i=0;i<20;i++)await new Promise(setImmediate);}
async function fire(node,type,extra={}){if(node.fire)await node.fire(type,extra);else await node.trigger(type,extra);await flush();}
class MockFile extends Blob {
  constructor(name,size=4){super([new Uint8Array(Math.min(size,4))]);this.name=name;this.mockSize=size;}
  get size(){return this.mockSize;}
}
const mockFile=(name,size=4)=>new MockFile(name,size);
function installDOM(Element,document){
  const p=Element.prototype;
  p.scrollLeft=0;p.scrollTop=0;p.scrollWidth=400;p.scrollHeight=400;p.clientWidth=400;p.clientHeight=400;
  p.append=function(...items){for(const item of items){for(const child of item.fragment?item.children:[item]){child.parentElement=child.parentNode=this;this.children.push(child);}}};
  p.replaceChildren=function(...items){for(const child of this.children)child.parentElement=child.parentNode=null;this.children=[];this._text="";this.append(...items);};
  p.remove=function(){if(this.parentElement){this.parentElement.children=this.parentElement.children.filter((node)=>node!==this);this.parentElement=this.parentNode=null;}};
  p.removeEventListener=function(type,handler){this.listeners[type]=(this.listeners[type]||[]).filter((item)=>item!==handler);};
  p.matches=function(selector){return selector.split(",").some((part)=>{part=part.trim();if(part==="[data-entry]")return typeof this.dataset.entry==="string";if(part[0]==="#")return this.id===part.slice(1);if(part[0]===".")return String(this.className||"").split(/\s+/).includes(part.slice(1));return String(this.tagName||"").toLowerCase()===part.toLowerCase();});};
  p.closest=function(selector){for(let node=this;node;node=node.parentElement)if(node.matches?.(selector))return node;return null;};
  p.querySelectorAll=function(selector){return descendants(this).slice(1).filter((node)=>node.matches?.(selector));};
  p.querySelector=function(selector){return this.querySelectorAll(selector)[0]||null;};
  p.setPointerCapture=function(id){this.capturedPointer=id;};p.releasePointerCapture=function(id){if(this.capturedPointer===id)this.capturedPointer=null;};p.hasPointerCapture=function(id){return this.capturedPointer===id;};
  p.getBoundingClientRect=function(){return this.rect || {left:100,top:100,right:500,bottom:500,width:400,height:400};};
  Object.defineProperty(p,"classList",{configurable:true,get(){const node=this;return{contains:(name)=>String(node.className||"").split(/\s+/).includes(name),add(...names){node.className=[...new Set([...String(node.className||"").split(/\s+/).filter(Boolean),...names])].join(" ");},remove(...names){node.className=String(node.className||"").split(/\s+/).filter((name)=>!names.includes(name)).join(" ");},toggle(name,force){const current=this.contains(name),next=force===undefined?!current:Boolean(force);if(next)this.add(name);else this.remove(name);return next;}};}});
  const documentListeners=new Map();
  document.addEventListener=(type,handler,options)=>{const items=documentListeners.get(type)||[];items.push({handler,capture:options===true || options?.capture===true});documentListeners.set(type,items);};
  document.removeEventListener=(type,handler)=>documentListeners.set(type,(documentListeners.get(type)||[]).filter((item)=>item.handler!==handler));
  document.dispatchEvent=(type,event={})=>{if(typeof type!=="string"){event=type;type=event.type;}for(const {handler} of [...(documentListeners.get(type)||[])])handler(event);};
  function dispatch(node,type,extra={}){
    if(node.disabled)return;
    if(type==="blur" && document.activeElement===node)document.activeElement=null;
    const event={type,target:node,currentTarget:node,button:0,pointerId:1,pointerType:"mouse",isPrimary:true,clientX:120,clientY:120,defaultPrevented:false,preventDefault(){this.defaultPrevented=true;},stopPropagation(){this.stopped=true;},stopImmediatePropagation(){this.stopped=this.immediate=true;},...extra};
    const listeners=documentListeners.get(type)||[];
    for(const {handler,capture} of [...listeners])if(capture)handler(event);
    for(let current=node;current;current=current.parentElement){event.currentTarget=current;for(const handler of [...(current.listeners[type]||[])]){handler(event);if(event.immediate)break;}if(event.stopped || ["blur","focus","cancel","close"].includes(type))break;}
    if(!event.stopped)for(const {handler,capture} of [...listeners])if(!capture)handler(event);
    if(type==="cancel" && !event.defaultPrevented)node.close();
    document.lastEvent=event;return event;
  }
  p.fire=p.trigger=async function(type,extra={}){dispatch(this,type,extra);await flush();};
  p.click=function(){document.onClick?.(this);dispatch(this,"click");};
  document.mockDispatch=dispatch;
}
function entryNode(ui,name){const rows=ui.nodes["file-rows"] || ui.nodes["file-entries"];const node=rows.children.find((node)=>(node.dataset.entry || node.children[0]?.textContent)===name);assert(node,`missing entry ${name}`);return node;}
async function openContext(ui,name=null,extra={}){const node=name===null?ui.nodes["file-content"]:entryNode(ui,name);await fire(node,"contextmenu",{clientX:170,clientY:210,...extra});return node;}
function interactionBlocked(ui){return ui.nodes["path-input"]?ui.nodes["path-input"].disabled:!ui.nodes["browse-button"].hidden || ui.nodes["file-browser"].getAttribute("aria-busy")==="true";}
function setup(nodes,Element,document,window) {
  assert(!nodes["management-button"],"the shipped HTML has no toolbar management button");
  for(const id of managementIds) assert(nodes[id],`management element ${id} must exist in shipped HTML`);
  installDOM(Element,document);
  if(!window.addEventListener){const listeners=new Map();window.addEventListener=(type,handler)=>{const list=listeners.get(type)||[];list.push(handler);listeners.set(type,list);};window.removeEventListener=(type,handler)=>listeners.set(type,(listeners.get(type)||[]).filter((item)=>item!==handler));window.dispatchEvent=(event)=>{for(const handler of [...(listeners.get(event.type)||[])])handler(event);};}
  for(const node of Object.values(nodes)) {node.ownerDocument=document;node.style ||= {};}
  document.body ||= new Element("body"); document.body.ownerDocument=document;
  nodes["management-menu"].append(...["upload","mkdir","download","edit","move","rename","delete","grant","revoke"].map((action)=>nodes["manage-"+action]));
  nodes["management-menu"].hidden=nodes["management-transfer"].hidden=true;
  const alerts=[],saved=[],objects=new Map();
  const control={mode:"success",lastSignal:null,cancelled:false,readStarted:false,uploads:[],uploadMode:"success"};
  const timers=[];let now=0;
  const managedSetTimeout=(callback,delay,...args)=>{
    if(![600000,30000,550,1200].includes(delay) && !(delay>1000 && delay<=45000))return setTimeout(callback,delay,...args);
    const timer={callback,delay,due:now+delay,active:true};timers.push(timer);return timer;
  };
  const managedClearTimeout=(timer)=>{if(timer && timers.includes(timer))timer.active=false;else clearTimeout(timer);};
  control.expireTotal=()=>{const timer=timers.findLast((item)=>item.active && item.delay===600000);assert(timer,"active total transfer timer");timer.active=false;timer.callback();};
  control.hasIdle=()=>timers.some((item)=>item.active && item.delay===30000);
  control.hasTotal=()=>timers.some((item)=>item.active && item.delay===600000);
  control.advance=(duration)=>{now+=duration;for(const timer of timers.filter((item)=>item.active && item.due<=now)){timer.active=false;timer.callback();}};
  window.alert=(message)=>alerts.push(message);window.innerWidth=390;window.innerHeight=800;
  const URL={createObjectURL(blob){const key="blob:mock"+objects.size;objects.set(key,blob);return key;},revokeObjectURL(key){objects.delete(key);}};
  document.onClick=(node)=>{if(node.download)saved.push({name:node.download,blob:objects.get(node.href)});if(node.id==="management-upload-input")control.pickerClicks=(control.pickerClicks || 0)+1;};
  class XMLHttpRequest {
    constructor(){this.upload={};this.headers={};this.status=200;this.responseText='{"status":"ok"}';}
    open(method,url){this.method=method;this.url=url;}
    setRequestHeader(key,value){assert(!/[^\x00-\xff]/.test(value),"Fetch/XHR metadata headers must be ByteString compatible");this.headers[key]=value;}
    send(file){
      this.file=file;control.uploads.push(this);
      this.upload.onprogress?.({loaded:Math.floor(file.size/2),total:file.size,lengthComputable:true});
      if(control.uploadMode==="pending")return;
      if(control.uploadMode==="timeout"){this.ontimeout?.();return;}
      if(control.uploadMode==="error"){this.onerror?.();return;}
      if(control.uploadMode==="denied"){this.status=403;this.responseText='{"message":"현재는 삭제나 변조 기능을 지원하지 않습니다."}';}
      if(control.uploadMode==="exists"){this.status=409;this.responseText='{"code":"target_exists","message":"같은 이름의 대상이 있습니다. 다른 이름을 사용하세요."}';}
      if(control.uploadMode==="success" && control.onUpload)control.onUpload(JSON.parse(this.headers["X-SSHIFT-Metadata"]),file);
      this.upload.onload?.();this.onload?.();
    }
    abort(){this.aborted=true;this.onabort?.();}
  }
  control.completeUpload=(xhr,mode="success")=>{
    if(mode==="exists"){xhr.status=409;xhr.responseText='{"code":"target_exists","message":"같은 이름의 대상이 있습니다."}';}
    else if(mode==="error"){xhr.onerror?.();return;}
    else if(mode==="success")control.onUpload?.(JSON.parse(xhr.headers["X-SSHIFT-Metadata"]),xhr.file);
    xhr.upload.onload?.();xhr.onload?.();
  };
  const fetchDownload=async(options)=>{
    if(control.downloadModes?.length) control.mode=control.downloadModes.shift();
    control.lastSignal=options.signal;control.cancelled=false;control.readStarted=false;
    if(control.mode==="prepare-pending")await new Promise((resolve,reject)=>{
      control.completePreparation=()=>{control.mode="success";resolve();};
      options.signal.addEventListener("abort",()=>reject(Object.assign(new Error("aborted"),{name:"AbortError"})),{once:true});
    });
    if(control.mode==="http")return{ok:false,status:403,json:async()=>({status:"error",code:"denied",message:"파일을 읽을 권한이 없습니다."})};
    if(control.mode==="expired")return{ok:false,status:410,json:async()=>({status:"error",code:"context_expired",message:"다운로드 연결이 만료되었습니다."})};
    if(control.mode==="late-error")return{ok:false,status:410,json:()=>new Promise((resolve)=>{control.resolveLate=resolve;})};
    let index=0, rejectPending=null;
    const body=control.mode==="empty"?new Uint8Array():new Uint8Array([1,2,3,4]);
    const reader={
      async read(){
        control.readStarted=true;
        if(control.mode==="pending")return await new Promise((resolve,reject)=>{rejectPending=reject;options.signal.addEventListener("abort",()=>reject(Object.assign(new Error("aborted"),{name:"AbortError"})),{once:true});});
        if(control.mode==="stream-error" && index>0)throw new Error("모의 전송 끊김");
        return index++===0 && body.byteLength?{done:false,value:body}:{done:true};
      },
      async cancel(){control.cancelled=true;if(rejectPending)rejectPending(Object.assign(new Error("aborted"),{name:"AbortError"}));},
    };
    return{ok:true,status:200,headers:{get(name){
      if(name==="Content-Type")return control.mode==="wrong-type"?"application/json":"application/octet-stream";
      if(name==="Content-Length")return control.mode==="missing-length"?null:control.mode==="oversize"?String(64*1024*1024+1):control.mode==="short"?"8":String(body.byteLength);
      return null;
    }},body:{getReader:()=>reader}};
  };
  const fetchDelete=async(options)=>{
    const mode=control.deleteModes?.shift() || "success";
    const respond=(resultMode)=>{
      if(resultMode === "network")throw new Error("모의 삭제 연결 끊김");
      const failure=resultMode === "denied" ? {status:403,code:"management_blocked",message:"삭제할 폴더의 편집 권한이 해제되었습니다."} : resultMode === "expired" ? {status:410,code:"context_expired",message:"삭제 연결이 만료되었습니다."} : resultMode === "changed" ? {status:409,code:"file_changed",message:"삭제 대상이 바뀌었습니다."} : null;
      if(failure)return {ok:false,status:failure.status,json:async()=>({status:"error",...failure})};
      control.onMutation?.("delete",JSON.parse(options.body));
      return {ok:true,status:200,json:async()=>({status:"ok"})};
    };
    if(mode === "pending")return await new Promise((resolve,reject)=>{
      control.resolveDelete=(resultMode="success")=>{try{resolve(respond(resultMode));}catch(error){reject(error);}};
      options.signal.addEventListener("abort",()=>reject(Object.assign(new Error("aborted"),{name:"AbortError"})),{once:true});
    });
    return respond(mode);
  };
  const fetchText=async(endpoint,options)=>{
    const saving=endpoint.endsWith("/save"),data=JSON.parse(saving ? options.headers["X-SSHIFT-Metadata"] : options.body);
    control.textRequests ||= []; control.textRequests.push({saving,data,options});
    const reply=()=>{
      const failure=saving ? control.textSaveFailure : control.textReadFailure;
      if(failure)return {ok:false,status:failure.status,json:async()=>({status:"error",...failure})};
      if(saving){control.textContent=new TextDecoder("utf-8",{ignoreBOM:true}).decode(options.body);control.textRevision="b".repeat(64);}
      const result={status:"ok",context:data.context,path:data.path,content:control.textContent,revision:control.textRevision || "a".repeat(64),size:Buffer.byteLength(control.textContent)};
      return {ok:true,status:200,json:async()=>result};
    };
    if(control.textPending)return await new Promise((resolve)=>{control.resolveText=()=>resolve(reply());});
    return reply();
  };
  return{alerts,saved,URL,control,fetchDownload,fetchDelete,fetchText,XMLHttpRequest,setTimeout:managedSetTimeout,clearTimeout:managedClearTimeout,source(scriptPath){
    return fs.readFileSync(path.join(path.dirname(scriptPath),"text-editor.js"),"utf8")+"\n"+fs.readFileSync(path.join(path.dirname(scriptPath),"file-management.js"),"utf8");
  }};
}
async function management(ui) {
  const {nodes,requests,rootEntries,managementMocks}=ui;
  const payload={name:"파일.txt",kind:"file",size:4,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:null,operation_path:"파일.txt"};
  rootEntries.push(payload);
  for(const entry of rootEntries)if(entry.kind==="directory")entry.operation_path=entry.path;
  await ui.open();
  const rows=nodes["file-rows"] || nodes["file-entries"];
  const unsupported=rootEntries.find((entry)=>entry.kind==="file" && !entry.operation_path);
  if(unsupported){
    const row=rows.children.find((node)=>(node.dataset.entry || node.children[0].textContent)===unsupported.name);
    await fire(row,"click");await fire(nodes["sort-files"] || nodes["file-sort"],"change");
    assert.equal(rows.children.filter((node)=>node.getAttribute("aria-selected")==="true").length,1,"null operation paths do not select all unsupported entries");
  }
  const before=requestCount(requests);
  await openContext(ui);
  await fire(nodes["management-menu"],"keydown",{key:"End"});
  assert.equal(ui.document.activeElement,nodes["manage-grant"],"menu keyboard skips disabled selection commands");
  await fire(nodes["management-menu"],"keydown",{key:"Escape"});
  assert.equal(ui.document.activeElement,nodes["file-content"]);
  for(const name of [payload.name,"folder"])for(const action of ["rename","move","delete"]){
    await openContext(ui,name);await fire(nodes["manage-"+action],"click");
    assert.equal(nodes["management-alert"].open,true);assert(nodes["management-alert-message"].textContent.includes("편집 권한"));
    assert.equal(ui.document.activeElement,nodes["management-alert-close"]);
    if(action === "move")await fire(nodes["management-alert"],"cancel");else await fire(nodes["management-alert-close"],"click");
    assert.equal(nodes["management-alert"].open,false);
  }
  assert.equal(managementMocks.alerts.length,0,"blocked operations use the custom dialog, never the browser alert");
  assert.equal(requestCount(requests),before,"every blocked action makes zero HTTP requests, including preview and file-picker actions");
  assert.equal(managementMocks.control.pickerClicks || 0,0,"destructive actions do not open the file picker");
  assert.equal(nodes["management-dialog"].open,false);
  const reopen=async()=>{if(ui.window?.dispatchEvent)await fire(nodes["browse-button"],"click");else {await ui.selectSite();await ui.confirmModal();}};
  const download=async()=>{await openContext(ui,payload.name);await fire(nodes["manage-download"],"click");};
  await download();assert.equal(managementMocks.saved.length,1);assert.equal(managementMocks.saved[0].name,payload.name);
  assert.equal(await managementMocks.saved[0].blob.size,4);
  const first=requests.find((request)=>(request.path || request.endpoint)==="/api/files/download");
  assert.equal((first.data || first.body).path,"파일.txt");assert.equal((first.data || first.body).context,"a".repeat(32));
  assert(first.options.headers["X-SSHIFT-CSRF"] || first.options.headers["X-SSHIFT-Token"]);
  assert.equal(nodes["management-cancel-transfer"].hidden,true);
  managementMocks.control.mode="empty";await download();assert.equal(managementMocks.saved.at(-1).blob.size,0,"empty download has valid Content-Length zero");
  const saved=managementMocks.saved.length;
  if(!ui.window)ui.control.closeExpired=true;
  for(const mode of ["http","expired","missing-length","wrong-type","short","oversize","stream-error"]){
    managementMocks.control.mode=mode;const count=requestCount(requests);await download();
    assert.equal(requests.filter((request)=>(request.path || request.endpoint)==="/api/files/download").length,operationalRequests(requests).slice(0,count).filter((request)=>(request.path || request.endpoint)==="/api/files/download").length+1,`${mode} is never retried`);assert.equal(managementMocks.saved.length,saved,`${mode} never saves partial or invalid data`);
    assert.equal(managementMocks.control.lastSignal.aborted,true,`${mode} aborts the response stream`);
    if(mode==="http")assert.equal(interactionBlocked(ui),false,"ordinary HTTP failure preserves the usable context");
    else {assert.equal(interactionBlocked(ui),true,`${mode} invalidates an incomplete download context`);if(mode==="expired")assert((nodes.notice || nodes["browser-status"]).textContent.includes("만료"),"a current fatal response still reports its reason");await reopen();}
  }
  managementMocks.control.mode="pending";await download();assert.equal(interactionBlocked(ui),true);
  assert.equal(nodes["management-cancel-transfer"].disabled,false,"cancel remains active during a transfer");
  const pending=requestCount(requests);await fire(nodes["manage-download"],"click");assert.equal(requestCount(requests),pending,"busy download cannot start twice");
  await fire(nodes["management-cancel-transfer"],"click");assert.equal(managementMocks.control.lastSignal.aborted,true);
  assert.equal(managementMocks.saved.length,saved);assert.equal(interactionBlocked(ui),true);
  assert((nodes.notice || nodes["browser-status"]).textContent.includes("다시 열어"));
  await reopen();
  if(!ui.window)ui.control.closeExpired="late";
  await download();managementMocks.control.expireTotal();await flush();
  assert.equal(interactionBlocked(ui),true,"total timeout clears the old context");
  assert((nodes.notice || nodes["browser-status"]).textContent.includes("초과"));await reopen();
  managementMocks.control.mode="late-error";
  await download();
  if(ui.window?.dispatchEvent)ui.window.dispatchEvent({type:"sshift:reset"});else ui.reset();
  await flush();assert.equal(nodes["management-transfer"].hidden,true,"reset clears and aborts the transfer");
  assert.equal(managementMocks.saved.length,saved,"late completion after reset never saves a file");
  if(ui.window)await ui.open();else await reopen();managementMocks.control.mode="pending";await download();
  if(!ui.window){
    ui.control.resolveClose({ok:false,status:410,json:async()=>({status:"error",message:"늦은 이전 close"})});await flush();
    assert.equal(nodes["management-transfer"].hidden,false,"cleanup 410 from an old context cannot reset a new transfer");
    ui.control.closeExpired=true;
  }
  managementMocks.control.resolveLate({status:"error",code:"context_expired",message:"오래된 응답"});await flush();
  assert.equal(interactionBlocked(ui),true);assert.equal(nodes["management-transfer"].hidden,false,"a late 410 body cannot reset a new transfer");
  assert(!(nodes.notice || nodes["browser-status"]).textContent.includes("오래된 응답"));
  await fire(nodes["management-cancel-transfer"],"click");
}
async function managementFlow(ui) {
  const {nodes,requests,rootEntries,managementMocks,control}=ui;
  const file={name:"표시 이름.txt",kind:"file",size:4,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:null,operation_path:"원본 파일.txt"};
  rootEntries.push(file,{name:"다른 폴더",kind:"directory",size:0,modified:file.modified,mtime_ms:0,path:"다른 폴더",operation_path:"다른 폴더"});
  for(const entry of rootEntries)if(entry.kind==="directory")entry.operation_path=entry.path;
  const child={name:"<script>preview</script>",kind:"file",size:1,modified:file.modified,mtime_ms:0,path:null,operation_path:"folder/preview"};
  control.listings=(path)=>path==="folder"?[child]:rootEntries;
  await ui.open();
  const rows=nodes["file-rows"] || nodes["file-entries"];
  const action=async(name,operation)=>{
    await openContext(ui,name);await fire(nodes["manage-"+operation],"click");
  };
  const mutation=(operation)=>requests.filter((request)=>(request.path || request.endpoint)==="/api/files/"+operation);
  const body=(request)=>request.data || request.body;
  await action(null,"mkdir");assert.equal(nodes["management-dialog"].open,true);
  nodes["management-name"].value="../bad";await fire(nodes["management-form"],"submit");assert.equal(mutation("mkdir").length,0);
  nodes["management-name"].value="새 폴더";await fire(nodes["management-form"],"submit");assert.equal(body(mutation("mkdir")[0]).name,"새 폴더");assert.equal(body(mutation("mkdir")[0]).path,"");
  await action(file.name,"rename");nodes["management-name"].value="새 이름.txt";await fire(nodes["management-form"],"submit");
  assert.equal(body(mutation("rename")[0]).path,file.operation_path,"management uses API operation_path, never the display name");
  assert.equal(body(mutation("rename")[0]).name,"새 이름.txt");
  await action(file.name,"move");
  const tree=nodes["management-destination-tree"];
  await fire(tree.children[0].children[0].children[0],"click");
  const folderNode=tree.children[0].children.find((node)=>node.children[0]?.children[1]?.textContent==="folder");
  assert(folderNode,"destination tree lazily loads folders");await fire(folderNode.children[0].children[1],"click");
  assert(nodes["management-destination-path"].textContent.endsWith("/folder"));
  await fire(nodes["management-form"],"submit");
  assert.equal(body(mutation("move")[0]).destination,"folder/원본 파일.txt","move keeps the canonical basename");
  await action("folder","move");await fire(tree.children[0].children[0].children[0],"click");
  const self=tree.children[0].children.find((node)=>node.children[0]?.children[1]?.textContent==="folder");
  assert.equal(self.children[0].children[1].disabled,true,"directory cannot move into itself");
  const other=tree.children[0].children.find((node)=>node.children[0]?.children[1]?.textContent==="다른 폴더");
  await fire(other.children[0].children[1],"click");await fire(nodes["management-form"],"submit");
  assert.equal(body(mutation("move")[1]).destination,"다른 폴더/folder");
  await action("folder","rename");nodes["management-name"].value="새 폴더 이름";await fire(nodes["management-form"],"submit");
  assert.equal(body(mutation("rename")[1]).name,"새 폴더 이름");
  if(ui.window)control.failure={status:"error",code:"directory_changed",message:"폴더 내용을 확인하지 못했습니다."};else control.navigationFailure=true;
  await action("folder","delete");assert.equal(nodes["management-confirm"].disabled,true,"failed content preview cannot be confirmed");
  await fire(nodes["management-form"],"submit");assert.equal(mutation("delete").length,0);
  await fire(nodes["management-close"],"click");if(ui.window)control.failure=null;else control.navigationFailure=false;
  await action("folder","delete");
  assert(nodes["management-delete-preview"].textContent.includes("직계 항목 1개"));
  assert(nodes["management-delete-preview"].textContent.includes(child.name));
  assert.equal(nodes["management-delete-preview"].children[1].children.length,0,"preview names remain plain text");
  assert(nodes["management-delete-preview"].textContent.includes("미리보기에 포함하지 않습니다"));
  await fire(nodes["management-form"],"submit");assert.equal(mutation("delete").length,0,"folder deletion requires separate recursive consent");
  nodes["management-recursive"].checked=true;await fire(nodes["management-form"],"submit");
  assert.equal(body(mutation("delete")[0]).recursive,true);assert.equal(body(mutation("delete")[0]).confirmed,true);
  await action(file.name,"delete");await fire(nodes["management-form"],"submit");assert.equal(body(mutation("delete")[1]).recursive,false);
  await action(null,"upload");assert.equal(managementMocks.control.pickerClicks,1);
  const uploadFile=mockFile("한글📁.txt");nodes["management-upload-input"].files=[uploadFile];
  await fire(nodes["management-upload-input"],"change");
  const upload=managementMocks.control.uploads[0];
  assert.equal(upload.url,"/api/files/upload");assert.equal(upload.file,uploadFile);assert.equal(upload.headers["Content-Type"],"application/octet-stream");
  assert(!/[^\x00-\x7f]/.test(upload.headers["X-SSHIFT-Metadata"]));
  assert.equal(JSON.parse(upload.headers["X-SSHIFT-Metadata"]).name,uploadFile.name);
  assert.equal(upload.timeout,600000);assert.equal(nodes["management-progress"].value,4);assert(nodes["management-transfer-status"].textContent.includes("완료"));
  await action(null,"upload");managementMocks.control.uploadMode="pending";
  // Dispatch without awaiting the asynchronous upload so cancel remains independently usable.
  for(const handler of nodes["management-upload-input"].listeners.change || [])handler({target:nodes["management-upload-input"]});
  await flush();assert.equal(nodes["management-progress"].value,2,"in-flight upload reports actual sent bytes");
  assert(nodes["management-transfer-status"].textContent.includes("2 B / 4 B"));
  assert.equal(nodes["management-cancel-transfer"].disabled,false);
  await fire(nodes["management-cancel-transfer"],"click");
  assert.equal(managementMocks.control.uploads.at(-1).aborted,true);
  assert(nodes["management-transfer-status"].textContent.includes("다시 확인"));
  assert(nodes["management-transfer-status"].textContent.includes("임시 파일"));
  const stoppedStatus=nodes["management-transfer-status"].textContent;
  managementMocks.control.uploads.at(-1).upload.onload();
  assert.equal(nodes["management-transfer-status"].textContent,stoppedStatus,"late upload callbacks cannot overwrite a canceled job");
  const reopen=async()=>{if(ui.window)await fire(nodes["browse-button"],"click");else {await ui.selectSite();await ui.confirmModal();}};
  assert.equal(interactionBlocked(ui),true,"canceled upload requires a fresh context");await reopen();
  for(const mode of ["denied","error","timeout"]){
    await action(null,"upload");managementMocks.control.uploadMode=mode;await fire(nodes["management-upload-input"],"change");
    assert.equal(interactionBlocked(ui),mode!=="denied",`${mode} restores controls or invalidates the interrupted upload context`);
    assert.equal(nodes["management-cancel-transfer"].hidden,true);
    assert(!nodes["management-transfer-status"].textContent.includes("완료"));
    if(mode!=="denied")await reopen();
  }
  assert.equal(interactionBlocked(ui),false);assert.equal(managementMocks.alerts.length,0,"mock listing grants enable destructive flows without changing shipped source");
}
async function managementCreateUpload(ui) {
  const {nodes,rootEntries,requests,managementMocks}=ui;
  const control=managementMocks.control;
  const entry=(name,kind="file",size=4)=>({name,kind,size,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:kind==="directory"?name:null,operation_path:kind==="symlink"?null:name});
  rootEntries.push(entry("같은 파일.txt"));
  for(const item of rootEntries)if(item.kind==="directory")item.operation_path=item.path;
  control.applyMutations=true;
  control.onUpload=(metadata,file)=>rootEntries.push(entry(metadata.name,"file",file.size));
  await ui.open();
  const action=async(operation)=>{await openContext(ui);await fire(nodes["manage-"+operation],"click");};
  const reopen=async()=>{if(ui.window)await fire(nodes["browse-button"],"click");else {await ui.selectSite();await ui.confirmModal();}};
  const listCount=()=>requests.filter((request)=>(request.path || request.endpoint)==="/api/files/list").length;
  const rows=nodes["file-rows"] || nodes["file-entries"];
  await action("mkdir");assert.equal(nodes["management-dialog"].open,true);assert.equal(ui.document.activeElement,nodes["management-name"]);
  nodes["management-name"].value="../bad";await fire(nodes["management-form"],"submit");
  assert.equal(requests.filter((request)=>(request.path || request.endpoint)==="/api/files/mkdir").length,0);
  const beforeMkdir=listCount();nodes["management-name"].value="새 폴더";await fire(nodes["management-form"],"submit");
  const mkdir=requests.find((request)=>(request.path || request.endpoint)==="/api/files/mkdir");
  assert.equal((mkdir.data || mkdir.body).path,"");assert.equal((mkdir.data || mkdir.body).name,"새 폴더");
  assert(mkdir.options.headers["X-SSHIFT-CSRF"] || mkdir.options.headers["X-SSHIFT-Token"]);
  assert(listCount()>beforeMkdir,"successful mkdir reloads the affected listing");
  assert(rows.textContent.includes("새 폴더"));assert.equal(nodes["management-dialog"].open,false);
  if(nodes["folder-tree"])assert(descendants(nodes["folder-tree"]).some((node)=>node.dataset.path==="새 폴더"),"mkdir updates the directory tree");
  for(const name of ["같은 파일.txt","folder","link"]){
    await action("upload");nodes["management-upload-input"].files=[mockFile(name)];await fire(nodes["management-upload-input"],"change");
    assert.equal(control.uploads.length,0,"existing file, directory and symlink names are blocked before uploading");
    assert(managementMocks.alerts.at(-1).includes("덮어쓰지 않습니다"));
  }
  assert.equal(control.pickerClicks,3,"duplicate detection happens after the file picker");
  await action("upload");nodes["management-upload-input"].files=[mockFile("large.txt",64*1024*1024+1)];await fire(nodes["management-upload-input"],"change");
  assert.equal(control.uploads.length,0,"preflight cap failure makes no upload request");
  assert.equal(interactionBlocked(ui),false);
  const beforeUpload=listCount();await action("upload");
  const file=mockFile("한글📁.txt");nodes["management-upload-input"].files=[file];await fire(nodes["management-upload-input"],"change");
  assert.equal(control.uploads.length,1);const sent=control.uploads[0];
  assert.equal(sent.file,file);assert.equal(sent.timeout,600000);assert.equal(sent.withCredentials,true);
  assert(!/[^\x00-\x7f]/.test(sent.headers["X-SSHIFT-Metadata"]));assert.equal(JSON.parse(sent.headers["X-SSHIFT-Metadata"]).name,file.name);
  assert(sent.headers["X-SSHIFT-CSRF"] || sent.headers["X-SSHIFT-Token"]);
  assert.equal(nodes["management-progress"].value,4);assert(listCount()>beforeUpload,"upload refreshes the affected listing");assert(rows.textContent.includes(file.name));
  await action("upload");nodes["management-upload-input"].files=[mockFile("later.txt")];control.uploadMode="exists";
  const alerts=managementMocks.alerts.length;await fire(nodes["management-upload-input"],"change");
  assert.equal(control.uploads.length,2,"server collision is never retried");assert.equal(managementMocks.alerts.length,alerts+1);
  assert(managementMocks.alerts.at(-1).includes("덮어쓰지 않습니다"));assert.equal(interactionBlocked(ui),false,"target_exists keeps the context usable");
  assert.equal(ui.document.activeElement,nodes["file-content"],"server collision restores keyboard focus");
  await action("upload");control.uploadMode="pending";nodes["management-upload-input"].files=[mockFile("cancel.txt")];
  for(const handler of nodes["management-upload-input"].listeners.change || [])handler({target:nodes["management-upload-input"]});await flush();
  assert.equal(nodes["management-progress"].value,2);assert.equal(nodes["management-cancel-transfer"].disabled,false);
  await fire(nodes["management-cancel-transfer"],"click");assert.equal(control.uploads.at(-1).aborted,true);assert.equal(interactionBlocked(ui),true);
  assert((nodes.notice || nodes["browser-status"]).textContent.includes("임시 파일"));await reopen();
  await action("upload");nodes["management-upload-input"].files=[mockFile("idle.txt")];
  for(const handler of nodes["management-upload-input"].listeners.change || [])handler({target:nodes["management-upload-input"]});await flush();
  assert(control.hasIdle(),"sending bytes retains the 30-second idle limit");control.advance(31000);await flush();
  assert.equal(control.uploads.at(-1).aborted,true,"stalled transmission is canceled after the idle limit");await reopen();
  await action("upload");nodes["management-upload-input"].files=[mockFile("processing.txt")];
  for(const handler of nodes["management-upload-input"].listeners.change || [])handler({target:nodes["management-upload-input"]});await flush();
  const processing=control.uploads.at(-1);processing.upload.onload();
  assert.equal(control.hasIdle(),false,"finished transmission has no byte idle timer");assert(control.hasTotal(),"server processing still has the 600-second total limit");
  control.advance(31000);await flush();
  assert.equal(Boolean(processing.aborted),false,"server processing beyond 30 seconds is not canceled");assert.equal(interactionBlocked(ui),true);
  control.onUpload(JSON.parse(processing.headers["X-SSHIFT-Metadata"]),processing.file);processing.onload();await flush();
  assert.equal(interactionBlocked(ui),false);assert(rows.textContent.includes("processing.txt"));assert(nodes["management-transfer-status"].textContent.includes("완료"));
  await action("upload");nodes["management-upload-input"].files=[mockFile("timeout.txt")];
  for(const handler of nodes["management-upload-input"].listeners.change || [])handler({target:nodes["management-upload-input"]});await flush();
  control.expireTotal();await flush();assert.equal(interactionBlocked(ui),true);assert((nodes.notice || nodes["browser-status"]).textContent.includes("초과"));await reopen();
  await action("upload");nodes["management-upload-input"].files=[mockFile("stale.txt")];
  for(const handler of nodes["management-upload-input"].listeners.change || [])handler({target:nodes["management-upload-input"]});await flush();
  const stale=control.uploads.at(-1);
  if(ui.window)ui.window.dispatchEvent({type:"sshift:reset"});else ui.reset();await flush();
  if(ui.window)await ui.open();else await reopen();
  const alertCount=managementMocks.alerts.length;stale.status=409;stale.responseText='{"code":"target_exists","message":"오래된 업로드 오류"}';stale.onload();await flush();
  assert.equal(managementMocks.alerts.length,alertCount,"late upload errors do not open a popup or change the new explorer");assert.equal(interactionBlocked(ui),false);
  await action("mkdir");control.mkdirMode="pending";nodes["management-name"].value="늦은 새 폴더";
  for(const handler of nodes["management-form"].listeners.submit || [])handler({preventDefault(){}});await flush();
  if(ui.window)ui.window.dispatchEvent({type:"sshift:reset"});else ui.reset();await flush();
  if(ui.window)await ui.open();else await reopen();await action("mkdir");nodes["management-name"].value="현재 입력";
  control.resolveMkdir({ok:false,status:410,json:async()=>({code:"context_expired",message:"오래된 폴더 생성 오류"})});await flush();
  assert.equal(nodes["management-dialog"].open,true);assert.equal(nodes["management-name"].value,"현재 입력","late mkdir error cannot reset a new dialog");
  await fire(nodes["management-close"],"click");
}
function addInteractionEntries(ui){
  for(const name of ["A.txt","B.txt","C.txt","D.txt"])ui.rootEntries.push({name,kind:"file",size:4,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:null,operation_path:name});
  for(const entry of ui.rootEntries)if(entry.kind==="directory")entry.operation_path=entry.path;
}
function selectedNames(ui){return (ui.nodes["file-rows"] || ui.nodes["file-entries"]).children.filter((node)=>node.getAttribute("aria-selected")==="true").map((node)=>node.dataset.entry || node.children[0].textContent).sort();}
function assertMenuScrollsWithViewport(){
  for(const file of ["style.css","web.css"]){
    const css=fs.readFileSync(path.join(__dirname,"../src/sshift/static",file),"utf8");
    const rule=css.match(/\.management-menu\s*\{[^}]*\}/);
    assert(rule,`${file} defines the context menu`);
    assert(rule[0].includes("max-height:calc(100dvh - 16px)"),`${file} lets the menu grow to the viewport`);
    assert(!rule[0].includes("260px"),`${file} does not cap the menu below the screen`);
    assert(rule[0].includes("overflow:auto"),`${file} scrolls only after the menu exceeds its cap`);
  }
}
async function contextInteractions(ui){
  assertMenuScrollsWithViewport();
  addInteractionEntries(ui);await ui.open();
  const {nodes,requests,managementMocks,document}=ui,area=nodes["file-content"],menu=nodes["management-menu"],control=managementMocks.control;
  assert(!nodes["management-button"]);assert.equal(descendants(area).filter((node)=>String(node.className||"").split(/\s+/).includes("entry-actions")).length,0,"all entry management buttons are removed");
  const baseline=requestCount(requests);
  let row=await openContext(ui,"A.txt");assert(document.lastEvent.defaultPrevented,"native context menu is replaced");assert.equal(menu.hidden,false);assert.equal(nodes["manage-download"].disabled,false);
  assert(Number.parseFloat(menu.style.left)>=0 && Number.parseFloat(menu.style.top)>=0,"pointer context menu has bounded coordinates");
  await fire(menu,"scroll");assert.equal(menu.hidden,false,"scrolling the context menu keeps its actions reachable");
  document.dispatchEvent("scroll",{target:area});await flush();assert.equal(menu.hidden,false,"a queued notification with unchanged ancestor coordinates does not dismiss a newly opened menu");
  await fire(menu,"keydown",{key:"Escape"});assert.equal(menu.hidden,true);assert.equal(document.activeElement,row,"escape restores the entry that opened the menu");
  await openContext(ui,"A.txt");area.scrollTop+=30;document.dispatchEvent("scroll",{target:area});await flush();assert.equal(menu.hidden,true,"scrolling the explorer outside the menu dismisses it");area.scrollTop=0;
  await openContext(ui,"A.txt");area.focus();document.dispatchEvent("keydown",{key:"Escape",target:area,preventDefault(){},stopPropagation(){}});await flush();assert.equal(menu.hidden,true,"Escape dismisses a menu after touch focus moved outside it");assert.equal(document.activeElement,row,"document Escape restores the original entry");
  assert.doesNotThrow(()=>document.dispatchEvent("pointerup",{}),"pointer-less unrelated events cannot treat a null suppressed press as a live pointer");
  await fire(row,"keydown",{key:"ContextMenu"});assert.equal(menu.hidden,false);await fire(menu,"keydown",{key:"Escape"});
  await fire(row,"keydown",{key:"F10",shiftKey:true});assert.equal(menu.hidden,false);await fire(menu,"keydown",{key:"Escape"});
  await fire(row,"keydown",{key:"F10"});assert.equal(menu.hidden,true,"F10 alone is not the explorer menu gesture");
  await openContext(ui);assert.equal(menu.hidden,false);for(const action of ["download","rename","move","delete"])assert.equal(nodes["manage-"+action].disabled,true,`${action} requires an entry`);
  assert.equal(nodes["manage-upload"].disabled,false);assert.equal(nodes["manage-mkdir"].disabled,false);
  await fire(menu,"keydown",{key:"End"});assert.equal(document.activeElement,nodes["manage-grant"]);await fire(menu,"keydown",{key:"Escape"});assert.equal(document.activeElement,area);
  for(const cancel of ["move","scroll","pointercancel","second-touch","pointerup"]){
    row=entryNode(ui,"A.txt");await fire(row,"pointerdown",{pointerType:"touch",pointerId:11,clientX:140,clientY:180});
    control.advance(549);await flush();assert.equal(menu.hidden,true,"long press waits for its full delay");
    if(cancel==="move")document.dispatchEvent("pointermove",{pointerId:11,pointerType:"touch",clientX:151,clientY:180});
    else if(cancel==="scroll"){area.scrollTop+=30;document.dispatchEvent("scroll",{target:area});}
    else if(cancel==="second-touch")await fire(area,"pointerdown",{pointerType:"touch",pointerId:12,isPrimary:false});
    else document.dispatchEvent(cancel,{pointerId:11,pointerType:"touch"});
    control.advance(2);await flush();assert.equal(menu.hidden,true,`${cancel} cancels a pending long press`);
    document.dispatchEvent("pointerup",{pointerId:11,pointerType:"touch"});document.dispatchEvent("pointerup",{pointerId:12,pointerType:"touch"});
    area.scrollTop=0;
  }
  row=entryNode(ui,"folder");await fire(row,"pointerdown",{pointerType:"touch",pointerId:20,clientX:140,clientY:180});control.advance(550);await flush();assert.equal(menu.hidden,false,"stationary touch opens the entry menu");
  row.focus();document.dispatchEvent("keydown",{key:"Escape",target:row,preventDefault(){},stopPropagation(){}});await flush();assert.equal(menu.hidden,true,"Escape still works when touch focus returns to the row");assert.equal(document.activeElement,row);document.dispatchEvent("pointerup",{pointerId:20,pointerType:"touch"});
  for(let i=0;i<2;i++)await fire(row,"click");await fire(row,"dblclick");await fire(row,"contextmenu",{pointerType:"touch"});
  assert.equal(menu.hidden,true,"synthetic contextmenu after long press cannot reopen a dismissed menu");assert.equal(requestCount(requests),baseline,"long press suppresses every generated click and navigation");
  control.advance(1200);await flush();await fire(row,"contextmenu");assert.equal(menu.hidden,false,"a later mouse context menu is usable");await fire(menu,"keydown",{key:"Escape"});
  await fire(entryNode(ui,"A.txt"),"pointerdown",{pointerType:"pen",pointerId:30});control.advance(550);await flush();assert.equal(menu.hidden,false,"pen supports the same long press");
  if(ui.window)ui.window.dispatchEvent({type:"sshift:reset"});else ui.reset();await flush();assert.equal(menu.hidden,true,"invalidating the explorer removes its open menu");control.advance(1200);
}
async function fileSelection(ui){
  addInteractionEntries(ui);await ui.open();const {nodes,requests,document}=ui,area=nodes["file-content"],baseline=requestCount(requests);
  await fire(entryNode(ui,"A.txt"),"click");assert.deepEqual(selectedNames(ui),["A.txt"]);
  await fire(entryNode(ui,"C.txt"),"click",{ctrlKey:true});assert.deepEqual(selectedNames(ui),["A.txt","C.txt"]);
  await fire(entryNode(ui,"A.txt"),"click",{metaKey:true});assert.deepEqual(selectedNames(ui),["C.txt"],"Meta toggles selection like Ctrl");
  await fire(entryNode(ui,"A.txt"),"click");await fire(entryNode(ui,"C.txt"),"click",{shiftKey:true});assert.deepEqual(selectedNames(ui),["A.txt","B.txt","C.txt"],"Shift selects the displayed contiguous range");
  await openContext(ui,"B.txt");assert.deepEqual(selectedNames(ui),["A.txt","B.txt","C.txt"],"context menu on a selected entry keeps its group");await fire(nodes["management-menu"],"keydown",{key:"Escape"});
  await openContext(ui,"D.txt");assert.deepEqual(selectedNames(ui),["D.txt"],"context menu on an unselected entry selects it alone");await fire(nodes["management-menu"],"keydown",{key:"Escape"});
  await fire(area,"keydown",{key:"a",ctrlKey:true});assert.equal(selectedNames(ui).length,(nodes["file-rows"] || nodes["file-entries"]).children.length,"Ctrl+A selects the displayed entries");assert(document.lastEvent.defaultPrevented);
  await fire(area,"pointerdown",{pointerType:"mouse",pointerId:39});await fire(area,"pointerup",{pointerType:"mouse",pointerId:39});await fire(area,"click");assert.deepEqual(selectedNames(ui),[],"clicking an empty area clears selection");
  const rows=nodes["file-rows"] || nodes["file-entries"];
  for(let i=0;i<rows.children.length;i++)rows.children[i].rect={left:110,top:110+i*35,right:250,bottom:135+i*35,width:140,height:25};
  area.rect={left:80,top:80,right:600,bottom:600,width:520,height:520};
  const firstTwo=rows.children.slice(0,2).map((node)=>node.dataset.entry || node.children[0].textContent).sort();
  await fire(area,"pointerdown",{pointerId:40,pointerType:"mouse",clientX:90,clientY:90});await fire(area,"pointermove",{pointerId:40,pointerType:"mouse",buttons:1,clientX:270,clientY:170});await fire(area,"pointerup",{pointerId:40,pointerType:"mouse",clientX:270,clientY:170});await flush();
  assert.deepEqual(selectedNames(ui),firstTwo,"empty-area mouse drag selects geometrically intersecting entries");
  await fire(area,"click");assert.deepEqual(selectedNames(ui),firstTwo,"the drag's generated click does not clear its result");
  await fire(entryNode(ui,"folder"),"dblclick");assert.equal(requestCount(requests),baseline,"a drag's generated double click cannot open a folder");
  await fire(area,"pointerdown",{pointerId:41,pointerType:"mouse",clientX:90,clientY:90});await fire(area,"pointermove",{pointerId:41,pointerType:"mouse",buttons:1,clientX:270,clientY:400});await fire(area,"pointercancel",{pointerId:41,pointerType:"mouse"});await flush();assert.deepEqual(selectedNames(ui),firstTwo,"canceled rectangle restores the previous selection");
  await fire(area,"pointerdown",{pointerId:42,pointerType:"touch",clientX:90,clientY:90});document.dispatchEvent("pointermove",{pointerId:42,pointerType:"touch",clientX:270,clientY:400});document.dispatchEvent("pointerup",{pointerId:42,pointerType:"touch"});await flush();assert.deepEqual(selectedNames(ui),firstTwo,"touch scrolling does not start rectangle selection");
  const rectangle=async(id,options={})=>{await fire(area,"pointerdown",{pointerId:id,pointerType:"mouse",clientX:90,clientY:90,...options});await fire(area,"pointermove",{pointerId:id,pointerType:"mouse",buttons:1,clientX:270,clientY:170});await fire(area,"pointerup",{pointerId:id,pointerType:"mouse",clientX:270,clientY:170});};
  await rectangle(43,{ctrlKey:true});assert.deepEqual(selectedNames(ui),[],"Ctrl rectangle toggles the intersecting existing selection");
  await fire(entryNode(ui,"D.txt"),"pointerdown",{pointerId:44,pointerType:"mouse"});await fire(entryNode(ui,"D.txt"),"click");
  await rectangle(45,{shiftKey:true});assert.deepEqual(selectedNames(ui),[...new Set([...firstTwo,"D.txt"])].sort(),"Shift rectangle adds to the previous selection");
  const scrolling=ui.nodes["details-view"] || area;
  await fire(area,"pointerdown",{pointerId:46,pointerType:"mouse",clientX:90,clientY:90});await fire(area,"pointermove",{pointerId:46,pointerType:"mouse",buttons:1,clientX:270,clientY:120});
  scrolling.scrollTop=70;await fire(area,"scroll",{target:scrolling});await fire(area,"pointercancel",{pointerId:46,pointerType:"mouse"});assert.deepEqual(selectedNames(ui),[...new Set([...firstTwo,"D.txt"])].sort(),"cancel after scrolling restores the exact previous group");scrolling.scrollTop=0;
  assert.equal(requestCount(requests),baseline,"selection never contacts SSH");
  if(nodes["file-search"]){nodes["file-search"].value="A.txt";await fire(nodes["file-search"],"input");await fire(area,"keydown",{key:"a",metaKey:true});assert.deepEqual(selectedNames(ui),["A.txt"],"Select All honors the visible filtered list");}
}
function transferItems(files,{directory=false,handle=false,unknown=false}={}){
  const items=files.map((file)=>({kind:"file",type:"",getAsFile:()=>file,...(unknown?{}:handle?{getAsFileSystemHandle:()=>Promise.resolve({kind:directory?"directory":"file",name:file.name})}:{webkitGetAsEntry:()=>({isFile:!directory,isDirectory:directory,name:file.name})})}));
  return {types:["Files"],files,items,dropEffect:"none"};
}
async function dropUpload(ui){
  addInteractionEntries(ui);await ui.open();const {nodes,requests,managementMocks}=ui,area=nodes["file-content"],control=managementMocks.control;
  control.applyMutations=true;control.onUpload=(metadata,file)=>ui.rootEntries.push({name:metadata.name,kind:"file",size:file.size,path:null,operation_path:metadata.name,mtime_ms:0,modified:"1970-01-01T09:00:00+09:00"});
  const drop=async(files,options={})=>fire(area,"drop",{dataTransfer:transferItems(files,options)});
  await fire(area,"dragover",{dataTransfer:{types:["text/plain"]}});assert.equal(ui.document.lastEvent.defaultPrevented,false,"unrelated drag data preserves native behavior");
  await fire(area,"dragover",{dataTransfer:transferItems([mockFile("one.txt")])});assert(ui.document.lastEvent.defaultPrevented,"a Files drag is accepted into the current folder");
  const baseline=requestCount(requests);
  for(const [files,options] of [
    [[mockFile("folder-drop",0)],{directory:true}],[[mockFile("unknown.txt")],{unknown:true}],[[mockFile("folder-handle",0)],{directory:true,handle:true}],
    [[mockFile("good.txt"),mockFile("A.txt")],{}],[[mockFile("dup.txt"),mockFile("dup.txt")],{}],[[mockFile("good.txt"),mockFile("large.txt",64*1024*1024+1)],{}],[[mockFile("good.txt"),mockFile("../escape")],{}],
    [Array.from({length:33},(_,i)=>mockFile(`batch-${i}.txt`)),{}],
  ]){const alerts=managementMocks.alerts.length;await drop(files,options);assert.equal(control.uploads.length,0,"the entire drop is validated before starting its first upload");assert(managementMocks.alerts.length>alerts,"invalid drops produce a visible warning");}
  assert.equal(requestCount(requests),baseline,"preflight rejects do not request SSH, metadata or refresh");
  control.uploadMode="pending";const files=[mockFile("first.txt"),mockFile("second.txt")];await drop(files);assert.equal(control.uploads.length,1,"only the first queued upload starts");assert.equal(control.uploads[0].file,files[0]);
  control.completeUpload(control.uploads[0]);await flush();assert.equal(control.uploads.length,2,"the second starts only after the first success");assert.equal(control.uploads[1].file,files[1]);control.completeUpload(control.uploads[1]);await flush();assert(nodes["management-transfer-status"].textContent.includes("2"),"batch completion reports its count");assert.equal(interactionBlocked(ui),false);
  await drop([mockFile("handle.txt")],{handle:true});assert.equal(control.uploads.length,3,"the standard file-system-handle fallback supports regular files");control.completeUpload(control.uploads[2]);await flush();
  const partialBefore=control.uploads.length,partialAlerts=managementMocks.alerts.length;
  const listCount=()=>requests.filter((request)=>(request.path || request.endpoint)==="/api/files/list").length,partialLists=listCount();
  await drop([mockFile("partial-one.txt"),mockFile("partial-two.txt"),mockFile("partial-never.txt")]);
  control.completeUpload(control.uploads.at(-1));await flush();assert.equal(control.uploads.length,partialBefore+2,"the second partial-batch file starts after the first success");
  control.completeUpload(control.uploads.at(-1),"exists");await flush();
  assert.equal(control.uploads.length,partialBefore+2,"partial success plus a collision stops the third upload");
  for(const name of ["partial-one.txt","partial-two.txt"])assert.equal(control.uploads.filter((xhr)=>xhr.file.name===name).length,1,"a successful upload or colliding upload is never retried or overwritten");
  assert.equal(control.uploads.filter((xhr)=>xhr.file.name==="partial-never.txt").length,0);
  assert(nodes["management-transfer-status"].textContent.includes("1 / 3개 파일 완료"),"partial success reports exactly one of three complete files");
  assert(listCount()>partialLists,"partial success refreshes the current folder before finishing the queue");
  const visible=(nodes["file-rows"] || nodes["file-entries"]).textContent;assert(visible.includes("partial-one.txt"));assert(!visible.includes("partial-two.txt"));assert(!visible.includes("partial-never.txt"));
  assert.equal(managementMocks.alerts.length,partialAlerts+1);assert.equal(interactionBlocked(ui),false,"a synchronized collision preserves the refreshed usable listing");
  const before=control.uploads.length,alerts=managementMocks.alerts.length;await drop([mockFile("raced.txt"),mockFile("never.txt")]);const raced=control.uploads.at(-1);control.completeUpload(raced,"exists");await flush();assert.equal(control.uploads.length,before+1,"server collision stops the remaining queue without retry");assert.equal(managementMocks.alerts.length,alerts+1);assert(managementMocks.alerts.at(-1).includes("덮어쓰지 않습니다"));assert.equal(interactionBlocked(ui),false);
  await drop([mockFile("cancel-first.txt"),mockFile("cancel-never.txt")]);const canceled=control.uploads.at(-1),started=control.uploads.length;await fire(nodes["management-cancel-transfer"],"click");assert(canceled.aborted);await flush();assert.equal(control.uploads.length,started,"cancel never starts the next queued file");
  if(ui.window)await ui.open();else{await ui.selectSite();await ui.confirmModal();}
  await drop([mockFile("current.txt")]);const current=control.uploads.at(-1),status=nodes["management-transfer-status"].textContent,alertCount=managementMocks.alerts.length;canceled.status=409;canceled.responseText='{"code":"target_exists","message":"late canceled upload"}';canceled.onload();await flush();assert.equal(control.uploads.at(-1),current);assert.equal(nodes["management-transfer-status"].textContent,status);assert.equal(managementMocks.alerts.length,alertCount,"late canceled replies cannot affect the current queue");control.completeUpload(current);await flush();
  await openContext(ui);await fire(nodes["manage-upload"],"click");const pickerFiles=[mockFile("picker-one.txt"),mockFile("picker-two.txt")];nodes["management-upload-input"].files=pickerFiles;await fire(nodes["management-upload-input"],"change");const pickerFirst=control.uploads.at(-1),pickerCount=control.uploads.length;control.completeUpload(pickerFirst);await flush();assert.equal(control.uploads.length,pickerCount+1,"multi-file picker uses the same sequential queue");control.completeUpload(control.uploads.at(-1));await flush();
}
async function multiDownload(ui) {
  addInteractionEntries(ui); await ui.open();
  const {nodes,requests,managementMocks}=ui, control=managementMocks.control;
  const count=()=>requests.filter((request)=>(request.path || request.endpoint)==="/api/files/download").length;
  async function selectGroup() {
    await fire(entryNode(ui,"A.txt"),"click"); await fire(entryNode(ui,"C.txt"),"click",{shiftKey:true});
    await openContext(ui,"B.txt"); assert.deepEqual(selectedNames(ui),["A.txt","B.txt","C.txt"]);
    assert.equal(nodes["manage-download"].textContent,"다운로드 (3개)");
  }
  await selectGroup(); const before=count(); await fire(nodes["manage-download"],"click");
  assert.equal(count(),before+3);
  assert.deepEqual(managementMocks.saved.map((item)=>item.name),["A.txt","B.txt","C.txt"]);
  const bodies=requests.filter((request)=>(request.path || request.endpoint)==="/api/files/download").map((request)=>request.data || request.body);
  assert.deepEqual(bodies.map((body)=>body.path),["A.txt","B.txt","C.txt"]);
  assert(bodies.every((body)=>body.context==="a".repeat(32))); assert.equal(control.hasTotal(),false);
  await selectGroup(); control.downloadModes=["success","http"]; const failed=count(); await fire(nodes["manage-download"],"click");
  assert.equal(count(),failed+2,"a failed file stops the rest without retry"); assert.equal(managementMocks.saved.length,4);
  assert(nodes["management-transfer-status"].textContent.includes("1 / 3개"));
  await selectGroup(); control.downloadModes=["success","pending"]; const canceled=count(); await fire(nodes["manage-download"],"click");
  assert.equal(count(),canceled+2); await fire(nodes["management-cancel-transfer"],"click");
  assert.equal(count(),canceled+2,"cancel never requests the third file"); assert.equal(managementMocks.saved.length,5);
  assert.equal(control.hasIdle(),false); assert.equal(control.hasTotal(),false);
}

async function multiDelete(ui) {
  const {nodes,requests,rootEntries,managementMocks,control}=ui, mocks=managementMocks.control;
  const modified="1970-01-01T09:00:00+09:00";
  const make=(name,kind="file",operationPath=name)=>({name,kind,size:kind === "directory" ? 0 : 4,modified,mtime_ms:0,path:kind === "directory" ? operationPath : null,operation_path:operationPath});
  for(const entry of rootEntries)if(entry.kind === "directory")entry.operation_path=entry.path;
  const deleted=()=>requests.filter((request)=>(request.path || request.endpoint) === "/api/files/delete");
  const body=(request)=>request.data || request.body;
  const notice=()=>nodes.notice || nodes["browser-status"];
  const refresh=async()=>fire(nodes["refresh-files"] || nodes["refresh-folder"],"click");
  const addFiles=()=>{for(const name of ["A.txt","B.txt","C.txt"])if(!rootEntries.some((entry)=>entry.name === name))rootEntries.push(make(name));};
  const addFolders=()=>{for(const name of ["folder","다른 폴더"])if(!rootEntries.some((entry)=>entry.name === name))rootEntries.push(make(name,"directory"));};
  control.listings=(path)=>path ? [make(`${path} 내용.txt`,"file",`${path}/내용.txt`)] : rootEntries;
  const apply=(action,data)=>{
    if(action !== "delete")return;
    const index=rootEntries.findIndex((entry)=>entry.operation_path === data.path);
    if(index>=0)rootEntries.splice(index,1);
  };
  mocks.onMutation=apply;
  const select=async(names)=>{await fire(entryNode(ui,names[0]),"click");for(const name of names.slice(1))await fire(entryNode(ui,name),"click",{ctrlKey:true});};
  const start=async(names)=>{await select(names);await openContext(ui,names[0]);assert.equal(nodes["manage-delete"].textContent,names.length > 1 ? `삭제 (${names.length}개)` : "삭제");await fire(nodes["manage-delete"],"click");};
  const close=async()=>{if(nodes["management-dialog"].open)await fire(nodes["management-close"],"click");if(nodes["management-alert"].open)await fire(nodes["management-alert-close"],"click");};
  const replenish=async()=>{addFiles();await refresh();};
  const reopen=async()=>{if(ui.window)await ui.open();else {await ui.selectSite();await ui.confirmModal();}};
  addFiles();addFolders();await ui.open();

  await start(["A.txt","B.txt","C.txt"]);
  assert(nodes["management-description"].textContent.includes("A.txt") && nodes["management-description"].textContent.includes("C.txt"),"the confirmation lists the entire fixed selection");
  const first=deleted().length;await fire(nodes["management-form"],"submit");
  assert.deepEqual(deleted().slice(first).map((request)=>body(request).path),["A.txt","B.txt","C.txt"]);
  assert(deleted().slice(first).every((request)=>body(request).confirmed && !body(request).recursive && body(request).context === "a".repeat(32)));
  assert(deleted().slice(first).every((request)=>request.options.headers["X-SSHIFT-CSRF"] || request.options.headers["X-SSHIFT-Token"]),"each queued delete keeps the existing POST authentication");
  assert.equal(nodes["management-dialog"].open,false);assert(notice().textContent.includes("3개 항목 삭제 완료"));assert.deepEqual(selectedNames(ui),[]);
  assert(!rootEntries.some((entry)=>["A.txt","B.txt","C.txt"].includes(entry.name)),"every selected file is removed and refreshed");

  await replenish();await start(["A.txt","folder","다른 폴더"]);
  assert.equal(nodes["management-recursive-label"].hidden,false);
  assert(nodes["management-delete-preview"].textContent.includes("folder 내용.txt") && nodes["management-delete-preview"].textContent.includes("다른 폴더 내용.txt"),"every selected folder gets its own safe text preview");
  const mixed=deleted().length;await fire(nodes["management-form"],"submit");assert.equal(deleted().length,mixed,"mixed deletion waits for explicit recursive consent");
  nodes["management-recursive"].checked=true;await fire(nodes["management-form"],"submit");
  const mixedBodies=deleted().slice(mixed).map(body);
  assert.deepEqual(mixedBodies.map((item)=>item.path).sort(),["A.txt","folder","다른 폴더"].sort());
  assert(mixedBodies.every((item)=>item.recursive === (item.path !== "A.txt")),"only folders request recursive deletion");

  addFolders();await replenish();
  for(const unsupported of ["link",rootEntries.find((entry)=>entry.kind === "file" && !entry.operation_path)?.name].filter(Boolean)){
    const before=requestCount(requests);await start(["A.txt",unsupported]);
    assert.equal(nodes["management-alert"].open,true);assert(nodes["management-alert-message"].textContent.includes("삭제할 수 없는"));
    assert.equal(requestCount(requests),before,"an unsupported selected member blocks the entire batch before even a folder preview");await close();
  }
  control.editablePaths=[""];await refresh();const blockedBefore=requestCount(requests);await start(["A.txt","folder"]);
  assert.equal(nodes["management-alert"].open,true);assert.equal(requestCount(requests),blockedBefore,"a folder lacking its own grant blocks all selected deletes before HTTP");await close();
  control.editablePaths=["","folder","다른 폴더"];await refresh();

  await start(["A.txt","B.txt","C.txt"]);const canceled=deleted().length;await fire(nodes["management-dialog"],"cancel");assert.equal(deleted().length,canceled,"canceling confirmation deletes nothing");
  mocks.deleteModes=["success","denied"];await start(["A.txt","B.txt","C.txt"]);const failed=deleted().length;await fire(nodes["management-form"],"submit");
  assert.deepEqual(deleted().slice(failed).map((request)=>body(request).path),["A.txt","B.txt"],"the first failure stops the remaining item without retry");
  assert(nodes["management-error"].textContent.includes("1 / 3개 삭제 완료"));assert(nodes["management-error"].textContent.includes("해제"));assert.equal(nodes["management-confirm"].disabled,true);
  await fire(nodes["management-form"],"submit");assert.equal(deleted().length,failed+2,"a finished partial snapshot cannot submit its already deleted file again");
  assert(!rootEntries.some((entry)=>entry.name === "A.txt"));assert(rootEntries.some((entry)=>entry.name === "C.txt"));await close();

  await replenish();mocks.onMutation=(action,data)=>{apply(action,data);if(data.path === "A.txt")control.editablePaths=[];};
  await start(["A.txt","B.txt","C.txt"]);const revoked=deleted().length;await fire(nodes["management-form"],"submit");
  assert.equal(deleted().length,revoked+1,"revoked permission refreshed after one success prevents starting the next delete");assert(nodes["management-error"].textContent.includes("1 / 3개 삭제 완료"));await close();
  mocks.onMutation=apply;control.editablePaths=["","folder","다른 폴더"];await replenish();

  mocks.onMutation=(action,data)=>{apply(action,data);if(data.path === "A.txt")rootEntries.find((entry)=>entry.name === "B.txt").mtime_ms=1000;};
  await start(["A.txt","B.txt","C.txt"]);const changed=deleted().length;await fire(nodes["management-form"],"submit");
  assert.equal(deleted().length,changed+1,"a remaining target changed in the refreshed listing never receives a delete request");assert(nodes["management-error"].textContent.includes("대상이 바뀌었습니다"));await close();mocks.onMutation=apply;await replenish();

  mocks.deleteModes=["success","pending"];await start(["A.txt","B.txt","C.txt"]);const pending=deleted().length;await fire(nodes["management-form"],"submit");
  assert.equal(deleted().length,pending+2);assert.equal(nodes["management-confirm"].disabled,true);
  await fire(nodes["management-form"],"submit");assert.equal(deleted().length,pending+2,"duplicate form submissions do not create another queue");
  const pendingRequest=deleted().at(-1);await fire(nodes["management-dialog"],"cancel");
  assert.equal(pendingRequest.options.signal.aborted,true);assert.equal(deleted().length,pending+2,"cancel aborts the pending request and never starts the final file");
  assert(notice().textContent.includes("1 / 3개 삭제 완료"));assert(notice().textContent.includes("완료 여부"));await reopen();await replenish();

  mocks.deleteModes=["success","expired"];await start(["A.txt","B.txt","C.txt"]);const expired=deleted().length;await fire(nodes["management-form"],"submit");
  assert.equal(deleted().length,expired+2,"context expiry stops the queue");assert.equal(nodes["management-dialog"].open,false);assert(notice().textContent.includes("만료") && notice().textContent.includes("1 / 3개 삭제 완료"));await reopen();await replenish();

  await select(["A.txt","B.txt"]);await openContext(ui,"C.txt");assert.equal(nodes["manage-delete"].textContent,"삭제");await fire(nodes["manage-delete"],"click");const single=deleted().length;await fire(nodes["management-form"],"submit");assert.deepEqual(deleted().slice(single).map((request)=>body(request).path),["C.txt"],"an unselected item menu deletes that item alone");
  if(nodes["folder-tree"]){
    await select(["A.txt","B.txt"]);
    const row=descendants(nodes["folder-tree"]).find((node)=>node.className === "tree-node" && node.dataset.path === "folder").children[0];
    await fire(row,"contextmenu");assert.equal(nodes["manage-delete"].textContent,"삭제");await fire(nodes["manage-delete"],"click");nodes["management-recursive"].checked=true;
    const tree=deleted().length;await fire(nodes["management-form"],"submit");assert.deepEqual(deleted().slice(tree).map((request)=>body(request).path),["folder"],"a tree menu is independent of the file area's selected group");
    assert(rootEntries.some((entry)=>entry.name === "A.txt") && rootEntries.some((entry)=>entry.name === "B.txt"));
  }
  assert.equal(mocks.hasTotal(),false,"all deletion deadlines are cleaned up");
}

async function folderPermissions(ui) {
  const {nodes,requests,rootEntries,managementMocks,control}=ui;
  const modified="1970-01-01T09:00:00+09:00";
  const entry=(name,kind="file",path=name)=>({name,kind,size:4,modified,mtime_ms:0,path:kind==="directory"?path:null,operation_path:kind==="symlink"?null:path});
  rootEntries.push(entry("editable.txt"));
  for(const item of rootEntries)if(item.kind==="directory")item.operation_path=item.path;
  const children=[entry("child","directory","folder/child"),entry("inner.txt","file","folder/inner.txt")];
  control.listings=(path)=>path==="folder"?children:path==="folder/child"?[entry("nested.txt","file","folder/child/nested.txt")]:rootEntries;
  const action=async(name,operation)=>{await openContext(ui,name);await fire(nodes["manage-"+operation],"click");};
  const permissionRequests=()=>requests.filter((request)=>(request.path || request.endpoint)==="/api/files/permissions");
  const body=(request)=>request.data || request.body;
  await ui.open();
  await openContext(ui,"editable.txt");assert.equal(nodes["manage-grant"].hidden,true,"a file cannot own folder edit permission");assert.equal(nodes["manage-revoke"].hidden,true);await fire(nodes["management-menu"],"keydown",{key:"Escape"});
  await action(null,"grant");assert.equal(nodes["management-dialog"].open,true);assert.equal(nodes["management-permission-label"].hidden,false);assert.equal(ui.document.activeElement,nodes["management-permission"]);
  for(const value of ["","편집 권한 추가 "," 편집 권한 추가","편집권한 추가"]){nodes["management-permission"].value=value;await fire(nodes["management-form"],"submit");assert.equal(permissionRequests().length,0,"only the exact confirmation text can send a grant");assert(nodes["management-error"].textContent.includes("정확히"));}
  await fire(nodes["management-dialog"],"cancel");assert.equal(nodes["management-dialog"].open,false);assert.equal(permissionRequests().length,0);assert.equal(ui.document.activeElement,nodes["file-content"]);
  await action(null,"grant");nodes["management-permission"].value="편집 권한 추가";await fire(nodes["management-form"],"submit");
  assert.deepEqual(body(permissionRequests()[0]),{context:"a".repeat(32),path:"",enabled:true,confirmation:"편집 권한 추가"});assert.equal(nodes["management-dialog"].open,false);
  await openContext(ui);assert.equal(nodes["manage-grant"].hidden,true);assert.equal(nodes["manage-revoke"].hidden,false);await fire(nodes["management-menu"],"keydown",{key:"Escape"});
  await action("folder","rename");assert.equal(nodes["management-alert"].open,true,"granting the root does not grant a child directory");await fire(nodes["management-alert-close"],"click");
  await action("editable.txt","rename");assert.equal(nodes["management-dialog"].open,true,"files use their exact parent folder permission");await fire(nodes["management-close"],"click");
  await action("folder","grant");nodes["management-permission"].value="편집 권한 추가";await fire(nodes["management-form"],"submit");
  assert.equal(body(permissionRequests().at(-1)).path,"folder");
  const folder=entryNode(ui,"folder");assert(folder.querySelector(".folder-edit-badge"),"editable folders have a visible icon badge");
  if(nodes["folder-tree"]){const treeFolder=descendants(nodes["folder-tree"]).find((node)=>node.className==="tree-node" && node.dataset.path==="folder");assert(treeFolder.querySelector(".folder-edit-badge"),"desktop tree uses the same exact permission badge");const root=descendants(nodes["folder-tree"]).find((node)=>node.className==="tree-node" && node.dataset.path==="");assert(root.children[0].querySelector(".folder-edit-badge"),"editable root is marked on its drive icon");}
  await action("folder","rename");assert.equal(nodes["management-dialog"].open,true);await fire(nodes["management-close"],"click");
  const upload=async(files)=>{await action(null,"upload");nodes["management-upload-input"].files=files;await fire(nodes["management-upload-input"],"change");};
  await upload([mockFile("editable.txt")]);assert.equal(managementMocks.control.uploads.length,0,"replacement waits for an explicit confirmation");assert.equal(nodes["management-dialog"].open,true);assert(nodes["management-description"].textContent.includes("editable.txt"));
  await fire(nodes["management-close"],"click");assert.equal(managementMocks.control.uploads.length,0,"canceling replacement sends no bytes");
  await upload([mockFile("editable.txt"),mockFile("fresh.txt")]);await fire(nodes["management-form"],"submit");assert.equal(managementMocks.control.uploads.length,2);
  const metadata=managementMocks.control.uploads.map((request)=>JSON.parse(request.headers["X-SSHIFT-Metadata"]));assert.equal(metadata[0].overwrite,true);assert.equal(Object.hasOwn(metadata[1],"overwrite"),false,"new file upload does not request replacement");
  for(const name of ["folder","link"]){const before=managementMocks.control.uploads.length;await upload([mockFile(name)]);assert.equal(managementMocks.control.uploads.length,before,"directories and links cannot be replaced");assert.equal(nodes["management-dialog"].open,false);}
  await action("editable.txt","move");const destination=nodes["management-destination-tree"];await fire(destination.children[0].children[0].children[0],"click");const destinationFolder=destination.children[0].children.find((node)=>node.children[0]?.children[1]?.textContent==="folder");await fire(destinationFolder.children[0].children[0],"click");const refreshedFolder=destination.children[0].children.find((node)=>node.children[0]?.children[1]?.textContent==="folder");const childDestination=refreshedFolder.children.find((node)=>node.children[0]?.children[1]?.textContent==="child");assert.equal(childDestination.children[0].children[1].disabled,true,"destination parent requires its own permission");await fire(nodes["management-close"],"click");
  await fire(entryNode(ui,"folder"),"dblclick");await action("child","delete");assert.equal(nodes["management-alert"].open,true,"a granted folder does not grant its children");await fire(nodes["management-alert-close"],"click");
  await action("inner.txt","rename");assert.equal(nodes["management-dialog"].open,true,"file in the granted folder can be renamed");await fire(nodes["management-close"],"click");
  await action(null,"revoke");assert.equal(nodes["management-permission-label"].hidden,true,"revocation uses a simple confirmation");const beforeRevoke=permissionRequests().length;await fire(nodes["management-dialog"],"cancel");assert.equal(permissionRequests().length,beforeRevoke,"cancel keeps the permission");
  await action(null,"revoke");await fire(nodes["management-form"],"submit");assert.deepEqual(body(permissionRequests().at(-1)),{context:"a".repeat(32),path:"folder",enabled:false,confirmation:""});
  await action("inner.txt","rename");assert.equal(nodes["management-alert"].open,true,"revocation immediately blocks changes");await fire(nodes["management-alert-close"],"click");
  managementMocks.control.permissionFailure={status:403,code:"permission_denied",message:"편집 권한을 설정하지 못했습니다."};await action(null,"grant");nodes["management-permission"].value="편집 권한 추가";await fire(nodes["management-form"],"submit");assert.equal(nodes["management-dialog"].open,true);assert(nodes["management-error"].textContent.includes("설정하지 못했습니다"));await fire(nodes["management-close"],"click");managementMocks.control.permissionFailure=null;
  if(ui.window){await fire(nodes["close-browser"],"click");await fire(nodes["browse-button"],"click");}else {
    ui.reset();await ui.selectSite();await ui.confirmModal();
    assert.equal(nodes["path-input"].value,"/folder","reconnecting restores the last folder");
    assert.deepEqual(nodes["file-rows"].children.map((node)=>node.dataset.entry).sort(),["child","inner.txt"],"reconnecting shows the restored folder entries");
    await action("inner.txt","rename");assert.equal(nodes["management-alert"].open,true,"revoked permission remains revoked in the restored folder");await fire(nodes["management-alert-close"],"click");
    await fire(nodes["up-folder"],"click");
    assert.equal(nodes["path-input"].value,"/","return to the root before checking its permission");
  }
  await action("editable.txt","rename");assert.equal(nodes["management-dialog"].open,true,"root permission survives reconnecting");await fire(nodes["management-close"],"click");await action("folder","rename");assert.equal(nodes["management-alert"].open,true,"revoked permission remains revoked after reconnecting");await fire(nodes["management-alert-close"],"click");
  if(nodes["folder-picker"]){control.narrow=true;await fire(nodes["open-folder-tree"],"click");const rootLabel=descendants(nodes["mobile-folder-tree"]).find((node)=>node.className==="tree-label" && node.dataset.treePath==="");assert(rootLabel.querySelector(".folder-edit-badge"),"mobile picker shows editable root badge");await fire(rootLabel,"contextmenu");await fire(nodes["manage-revoke"],"click");rootLabel.isConnected=false;assert.equal(nodes["folder-picker"].open,false,"permission dialog leaves the mobile picker top layer");await fire(nodes["management-close"],"click");assert.equal(ui.document.activeElement,nodes["open-folder-tree"],"cancel restores the mobile picker entry point");}
}

async function activity(ui) {
  const count=()=>ui.requests.filter((request)=>(request.path || request.endpoint)==="/api/files/activity").length;
  ui.document.dispatchEvent("input",{target:ui.nodes["file-content"]}); await flush(); assert.equal(count(),0);
  await ui.open(); ui.document.dispatchEvent("input",{target:ui.nodes["file-content"]}); await flush(); assert.equal(count(),1);
  ui.document.dispatchEvent("input",{target:ui.nodes["file-content"]}); await flush(); assert.equal(count(),1,"activity requests are throttled");
  const sent=ui.requests.find((request)=>(request.path || request.endpoint)==="/api/files/activity"); assert.equal((sent.data || sent.body).context,"a".repeat(32));
  if (ui.window) ui.window.dispatchEvent({type:"sshift:reset"}); else ui.reset();
  ui.document.dispatchEvent("input",{target:ui.nodes["file-content"]}); await flush(); assert.equal(count(),1,"closed contexts stop activity renewal");
}
async function folderDownload(ui) {
  addInteractionEntries(ui);await ui.open(); const {nodes,requests,managementMocks}=ui;
  await openContext(ui,"folder");assert.equal(nodes["manage-download"].disabled,false);
  await fire(nodes["manage-download"],"click");
  assert.equal(managementMocks.saved.at(-1).name,"folder.zip");
  const folder=requests.find((request)=>(request.path || request.endpoint)==="/api/files/download-folder");assert.deepEqual(folder.data || folder.body,{context:"a".repeat(32),path:"folder"});
  await fire(entryNode(ui,"A.txt"),"click");await fire(entryNode(ui,"folder"),"click",{ctrlKey:true});await openContext(ui,"folder");
  assert.equal(nodes["manage-download"].textContent,"다운로드 (2개)");await fire(nodes["manage-download"],"click");
  assert.deepEqual(managementMocks.saved.slice(1).map((item)=>item.name).sort(),["A.txt","folder.zip"]);
  assert.equal(managementMocks.control.hasIdle(),false);assert.equal(managementMocks.control.hasTotal(),false);
  await fire(entryNode(ui,"folder"),"click");await openContext(ui,"folder");const control=managementMocks.control;
  control.downloadModes=["prepare-pending"];await fire(nodes["manage-download"],"click");
  assert.equal(control.hasIdle(),false,"ZIP preparation keeps the total deadline without the incoming-data idle timer");assert.equal(control.hasTotal(),true);
  control.advance(31000);await flush();assert.equal(control.lastSignal.aborted,false,"a valid ZIP preparation may take over 30 seconds");
  const saved=managementMocks.saved.length;await fire(nodes["management-cancel-transfer"],"click");
  assert.equal(control.lastSignal.aborted,true);assert.equal(managementMocks.saved.length,saved,"canceling preparation never publishes a partial ZIP");
  assert.equal(control.hasTotal(),false);assert(nodes["management-transfer-status"].textContent.includes("취소"));
}
async function textEditor(ui) {
  const {nodes,rootEntries,managementMocks}=ui,control=managementMocks.control,window=ui.window || ui.context.window;
  const source="\ufeffSECRET=한글\r\nENABLED=yes\r\n";
  control.textContent=source;
  const entry={name:"설정.env",kind:"file",size:Buffer.byteLength(source),modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:null,operation_path:"설정.env"};
  rootEntries.push(entry);
  ui.control.editablePaths=[""];
  let confirmed=false,confirmCount=0;
  window.confirm=()=>{confirmCount++;return confirmed;};
  await ui.open();
  const input=nodes["text-editor-content"],dialog=nodes["text-editor"];
  await openContext(ui,entry.name);
  assert.equal(nodes["manage-edit"].disabled,false,"regular files expose text editing without an extension whitelist");
  await fire(nodes["manage-edit"],"click");
  assert.equal(dialog.open,true);assert.equal(input.value,"SECRET=한글\nENABLED=yes\n");
  assert.equal(nodes["text-editor-save"].disabled,true,"unchanged documents cannot overwrite the remote file");
  assert.equal(ui.document.activeElement,input);
  input.value="SECRET=수정\nENABLED=yes\n";await fire(input,"input");
  assert.equal(nodes["text-editor-save"].disabled,false);
  assert(ui.requests.some(request=>(request.endpoint || request.path) === "/api/files/activity"),"editing activity renews the existing explorer context");
  const read=control.textRequests.at(-1);
  assert(read.options.headers["X-SSHIFT-Token"] || read.options.headers["X-SSHIFT-CSRF"],"read uses the existing authentication header");
  let unloaded=false;
  window.dispatchEvent({type:"beforeunload",preventDefault(){unloaded=true;}});
  assert.equal(unloaded,true,"unsaved content protects browser navigation");
  await fire(dialog,"cancel");assert.equal(dialog.open,true);assert.equal(confirmCount,1);
  await fire(dialog,"keydown",{key:"s",ctrlKey:true});
  const save=control.textRequests.at(-1);
  assert.equal(save.saving,true);assert.equal(save.options.headers["Content-Type"],"application/octet-stream");
  assert(!/[^\x20-\x7e]/.test(save.options.headers["X-SSHIFT-Metadata"]),"non-ASCII filenames have ByteString-safe metadata headers");
  assert.equal(save.data.path,entry.operation_path);assert.equal(save.data.revision,"a".repeat(64));
  assert.equal(Buffer.from(save.options.body).toString("utf8"),"\ufeffSECRET=수정\r\nENABLED=yes\r\n","BOM and CRLF survive textarea normalization");
  assert.equal(nodes["text-editor-save"].disabled,true);assert.equal(dialog.open,true);
  await fire(nodes["text-editor-close"],"click");assert.equal(dialog.open,false);assert.equal(input.value,"");
  await fire(entryNode(ui,entry.name),"dblclick");assert.equal(dialog.open,true,"double click opens the same editor");
  input.value="SECRET=keep my draft\nENABLED=yes\n";await fire(input,"input");
  control.textSaveFailure={status:409,code:"file_changed",message:"원본 변경"};
  await fire(nodes["text-editor-save"],"click");
  assert.equal(input.value,"SECRET=keep my draft\nENABLED=yes\n");assert(nodes["text-editor-error"].textContent.includes("원격 파일이 변경"));
  const priorRead=control.textRequests.filter(request=>!request.saving).length;
  await fire(nodes["text-editor-reload"],"click");
  assert.equal(control.textRequests.filter(request=>!request.saving).length,priorRead,"canceling reload preserves the draft without a remote read");
  confirmed=true;control.textSaveFailure=null;control.textContent="latest\rmixed\nend\r\n";
  await fire(nodes["text-editor-reload"],"click");assert.equal(input.value,"latest\nmixed\nend\n");
  input.value="changed\nmixed\nend\n";await fire(input,"input");await fire(nodes["text-editor-save"],"click");
  assert.equal(Buffer.from(control.textRequests.at(-1).options.body).toString("utf8"),"changed\rmixed\nend\r\n","mixed separators are preserved by row");
  input.value="x".repeat(1024 * 1024+1);await fire(input,"input");
  const beforeOversize=control.textRequests.length;await fire(nodes["text-editor-save"],"click");
  assert.equal(control.textRequests.length,beforeOversize,"oversized text is rejected before sending a body");
  assert(nodes["text-editor-error"].textContent.includes("1 MiB"));
  await fire(nodes["text-editor-close"],"click");
  control.textReadFailure={status:422,code:"text_encoding",message:"UTF-8 텍스트 파일만 편집할 수 있습니다."};
  await openContext(ui,entry.name);await fire(nodes["manage-edit"],"click");
  assert.equal(input.value,"");assert.equal(input.disabled,true);assert(nodes["text-editor-error"].textContent.includes("UTF-8"));
  await fire(nodes["text-editor-close"],"click");control.textReadFailure=null;
  ui.control.editablePaths=[];
  await fire(nodes["refresh-files"] || nodes["refresh-folder"],"click");
  await openContext(ui,entry.name);await fire(nodes["manage-edit"],"click");
  assert.equal(input.readOnly,true);assert(nodes["text-editor-permission"].textContent.includes("편집 권한"));
  const beforeSave=control.textRequests.length;
  input.value="must not write";await fire(input,"input");await fire(dialog,"keydown",{key:"s",metaKey:true});
  assert.equal(control.textRequests.length,beforeSave,"missing parent permission blocks saves before HTTP");
  await fire(nodes["text-editor-close"],"click");
  control.textPending=true;
  await fire(entryNode(ui,entry.name),"keydown",{key:"Enter"});
  assert.equal(input.disabled,true);assert(control.resolveText,"read is pending");
  if(ui.reset)ui.reset();else window.dispatchEvent({type:"sshift:reset"});
  assert.equal(control.textRequests.at(-1).options.signal.aborted,true,"reset aborts the owned request");
  control.resolveText();await flush();
  assert.equal(dialog.open,false);assert.equal(input.value,"","late reads cannot restore expired content");
  assert(![...(ui.savedPreferences?.values() || [])].some(value=>String(value).includes("SECRET")),"file content is never persisted in browser storage");
}
module.exports={setup,folderPermissions,management,managementFlow,managementCreateUpload,contextInteractions,fileSelection,dropUpload,multiDownload,multiDelete,folderDownload,activity,textEditor,MockFile,managementIds};
