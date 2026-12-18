const operationalRequests=(requests)=>requests.filter((request)=>(request.path || request.endpoint)!=="/api/files/activity");
const requestCount=(requests)=>operationalRequests(requests).length;
// Exercise the shipped explorer against mock DOM and API; no live SSH or accounts.
const assert=require("node:assert/strict"), fs=require("node:fs"), vm=require("node:vm"), crypto=require("node:crypto").webcrypto;
const managementTests=require("./management_ui.cjs");
const pendingDigests=new Set();
const browserCrypto={subtle:{digest(...args) {
  const pending=crypto.subtle.digest(...args); pendingDigests.add(pending);
  pending.then(()=>pendingDigests.delete(pending),()=>pendingDigests.delete(pending));
  return pending;
}}};
class Element {
  constructor(id="") {
    this.id=id; this.children=[]; this.listeners={}; this.dataset={}; this.attributes={};
    this.value=""; this.hidden=false; this.disabled=false; this.open=false; this._text=""; this.fields={}; this.style={};
    this.elements={namedItem:(key)=>this.fields[key]};
  }
  get textContent() { return this._text+this.children.map((e)=>e.textContent || "").join(""); }
  set textContent(value) { this._text=String(value); this.children=[]; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children=[...items]; this._text=""; }
  setAttribute(name,value) { this.attributes[name]=String(value); }
  getAttribute(name) { return this.attributes[name]; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(type,handler) { (this.listeners[type] ||= []).push(handler); }
  focus() { if(!this.disabled && this.ownerDocument) this.ownerDocument.activeElement=this; }
  contains(node) { return node===this || this.children.some((child)=>child.contains(node)); }
  showModal() { this.open=true; }
  close() {
    if(!this.open) return;
    this.open=false;
    for(const handler of this.listeners.close || []) handler({target:this});
  }
  getBoundingClientRect() { return {left:100,top:100,right:500,bottom:500,width:400,height:400}; }
  scrollIntoView() {}
  click() { this.ownerDocument?.onClick?.(this); for(const handler of this.listeners.click || []) handler({target:this,preventDefault(){},stopPropagation(){}}); }
  remove() {}
  reset() { for(const [key,item] of Object.entries(this.fields)) item.value=key==="port"?"22":""; }
  async fire(type,extra={}) {
    if(this.disabled) return;
    if(type==="blur" && this.ownerDocument?.activeElement===this) this.ownerDocument.activeElement=null;
    const event={target:this,defaultPrevented:false,preventDefault(){this.defaultPrevented=true;},stopPropagation(){},...extra};
    for(const handler of this.listeners[type] || []) handler(event);
    if(type==="cancel" && !event.defaultPrevented) this.close();
    await flush();
  }
}
async function flush() {
  // Web Crypto runs off-thread; an arbitrary number of immediates cannot wait
  // for it. Drain real digest promises while leaving deliberate network stalls pending.
  let quiet=0;
  while(quiet<20) {
    if(pendingDigests.size) { quiet=0; await Promise.allSettled([...pendingDigests]); }
    await new Promise(setImmediate);
    quiet=pendingDigests.size ? 0 : quiet+1;
  }
}
function descendants(node) { return [node,...node.children.flatMap(descendants)]; }
function treeControls(container,path) {
  const node=descendants(container).find((item)=>item.dataset && item.dataset.path===path && item.getAttribute("role")==="treeitem");
  assert(node,`missing tree node ${path}`);
  const label=node.children[0].children.find((child)=>String(child.className).includes("tree-label"));
  const toggle=node.children[0].children.find((child)=>String(child.className).includes("tree-toggle"));
  assert(label,`missing tree label ${path}`);
  return {node,label,toggle};
}
async function fixture(htmlPath, scriptPath, storageMode="normal", editableFolders=false, display=null, stored=null, localMode=false) {
  const html=fs.readFileSync(htmlPath,"utf8");
  assert(html.includes('src="/static/folder-tree-state.js"'),"the shipped page loads folder-tree-state.js");
  assert(html.indexOf('src="/static/folder-tree-state.js"')<html.indexOf('src="/static/web.js"'),"tree state is loaded before the explorer");
  const nodes=Object.fromEntries([...html.matchAll(/id="([^"]+)"/g)].map((m)=>[m[1],new Element(m[1])]));
  const headerTag=html.match(/<details\b[^>]*\bid="app-header"[^>]*>/);
  assert(headerTag,"the application header uses native details");
  nodes["app-header"].open=/\sopen(?:\s|=|>)/.test(headerTag[0]);
  const sortSpace=new Element(); sortSpace.textContent=" ";
  nodes["file-sort-button"].append(nodes["file-sort-label"],sortSpace,nodes["file-sort-arrow"]);
  for(const field of ["name","host","port","username","root","host_key","private_key","passphrase"]) nodes["site-form"].fields[field]=new Element(field);
  nodes["file-sort"].value="name"; nodes.purpose.value="signup"; nodes.email.value="user@example.com"; nodes.code.value="123456";
  let vaultUnlocked=false;
  let authenticated=false, invalidCode=false, saveFailure=false, expired=false, connectionLost=false, fatalCode=null, storageFailure=false, storageExpired=false, navigationFailure=false, listings=null, pageSize=0, failPage=0, closeExpired=false, resolveClose=null;
  const pageOffsets=new Map(), issuedCursors=[];
  const editablePaths=new Set(editableFolders ? ["","folder","다른 폴더"] : []);
  const requests=[], account={id:"user",email:"user@example.com",display_name:"",role:"member",csrf:"csrf-token"};
  const site={id:"site",name:"<img src=x onerror=alert(1)>",host:"oci.example.com",port:22,username:"ubuntu",root:"/",host_key:"ssh-ed25519 AAAA",fingerprint:"SHA256:test"};
  let remoteRoot="/";
  let contextId="a".repeat(32);
  const listFailures=new Map(),pendingLists=new Map(),pageFailures=new Map();
  const volume=(path,filesystem="ext4")=>({path,filesystem,status:"ok",total:1000,used:600,available:350});
  const originalStorages=[volume(""),{path:"folder",filesystem:"xfs",status:"unavailable",total:null,used:null,available:null},
    volume("boot/efi","vfat"),volume("snap/core22/27740","squashfs"),volume("var/lib/snapd/snap/snapd/28225","squashfs")];
  let storages=originalStorages;
  const savedPreferences=stored instanceof Map ? stored : new Map(stored || []);
  if (display !== null) savedPreferences.set("sshift.explorerDisplay.v1",display);
  if(storageMode==="malformed") savedPreferences.set("sshift.storageVisibility.v1","invalid JSON");
  if(storageMode==="wrong-types") savedPreferences.set("sshift.storageVisibility.v1",'{"hideSystem":"false","hideSnap":0}');
  const localStorage={
    getItem:(key)=>{if(storageMode==="blocked") throw new Error("Storage disabled"); return savedPreferences.has(key)?savedPreferences.get(key):null;},
    setItem:(key,value)=>{if(storageMode==="blocked") throw new Error("Storage disabled");savedPreferences.set(key,value);},
    removeItem:(key)=>{if(storageMode==="blocked") throw new Error("Storage disabled");savedPreferences.delete(key);},
  };
  const rootEntries=[
    {name:"<script>unsafe</script>",kind:"file",size:1536,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:null},
    {name:"folder",kind:"directory",size:4096,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:"folder"},
    {name:"link",kind:"symlink",size:3,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:null}];
  const fetch=async(path,options={})=>{
    const data=typeof options.body === "string"?JSON.parse(options.body):null; requests.push({path,data,options});
    if(path.startsWith("/api/files/text/")) return managementMocks.fetchText(path,options);
    if(path==="/api/files/list" && pendingLists.has(data?.path))
      return await new Promise((resolve)=>{pendingLists.set(data.path,resolve);});
    if(path==="/api/files/permissions") {
      const failure=managementMocks.control.permissionFailure;
      if(failure)return {ok:false,status:failure.status || 403,json:async()=>failure};
      if(data.enabled) editablePaths.add(data.path); else editablePaths.delete(data.path);
      return {ok:true,status:200,json:async()=>({status:"ok",path:data.path,editable:data.enabled,editable_paths:[...editablePaths]})};
    }
    if(["/api/files/download","/api/files/download-folder"].includes(path)) return managementMocks.fetchDownload(options);
    if(path==="/api/files/delete") return managementMocks.fetchDelete(options);
    if(path==="/api/files/mkdir" && managementMocks.control.mkdirMode==="pending")return await new Promise((resolve)=>{managementMocks.control.resolveMkdir=resolve;});
    if(path==="/api/files/mkdir" && managementMocks.control.applyMutations)rootEntries.push({name:data.name,kind:"directory",size:0,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:[data.path,data.name].filter(Boolean).join("/"),operation_path:[data.path,data.name].filter(Boolean).join("/")});
    if(path==="/api/files/close" && closeExpired==="late")return await new Promise((resolve)=>{resolveClose=resolve;});
    if(path==="/api/files/close" && closeExpired)return{ok:false,status:410,json:async()=>({status:"error",message:"이미 닫힌 이전 탐색"})};
    if (["rename","move"].some((action)=>path==="/api/files/"+action)) managementMocks.control.onMutation?.(path.split("/").at(-1),data);
    let result={status:"ok"}, status=200;
    if(path==="/api/ssh/token") result={token:"local-token"};
    else if(path==="/api/vault/unlock") {vaultUnlocked=true;result={site};}
    else if(path==="/api/vault/list") result={sites:vaultUnlocked?[site]:[]};
    else if(path==="/api/vault/lock") {vaultUnlocked=false;}
    else if(path==="/api/account") { if(!authenticated) {status=401;result={message:"로그인하세요."};} else result={account}; }
    else if(path==="/api/auth/request") result={message:"코드를 보냈습니다."};
    else if(path==="/api/auth/verify") { if(invalidCode) {status=401;result={message:"잘못된 코드"};} else authenticated=true; }
    else if(path==="/api/admin/users" && data===null) result={users:[{id:"other",email:"other@example.com",display_name:"다른 회원",role:"member",status:"active"}]};
    else if(path==="/api/sites" && data===null) result={sites:[site]};
    else if(path==="/api/sites" && saveFailure) {status=400;result={message:"키를 확인하세요."};}
    else if(path==="/api/files/storage") {
      if(storageExpired) {status=410;result={message:"탐색 만료"};}
      else if(storageFailure) {status=422;result={message:"용량 조회 실패"};}
      else result={root:remoteRoot,storages,partial:true};
    } else if(path.endsWith("/open") || path==="/api/files/list") {
      const branchFailure=path==="/api/files/list" && listFailures.get(data?.path);
      if(fatalCode) {status=fatalCode==="timeout"?504:502;result={status:"error",code:fatalCode};}
      else if(connectionLost) {status=410;result={status:"error",code:"connection_lost"};}
      else if(expired) {status=410;result={message:"탐색 만료"};}
      else if(navigationFailure) {status=502;result={detail:"gateway"};}
      else if(branchFailure) {status=branchFailure.status || 502;result=branchFailure;}
      else {
      const listedPath=data && typeof data.path==="string" ? data.path : "";
      const parent=listedPath.includes("/")?listedPath.slice(0,listedPath.lastIndexOf("/")):(listedPath?"":null);
      let entries=typeof listings==="function" ? listings(listedPath) : (listedPath ? [rootEntries[0]] : rootEntries);
      // Like the server, a folder-only request pages over raw names and then drops files.
      const folders=(items)=>data?.directories===true ? items.filter((entry)=>entry.kind==="directory") : items;
      result={context:contextId,root:remoteRoot,path:listedPath,parent,entries:folders(entries),editable:editablePaths.has(listedPath),editable_paths:[...editablePaths]};
      if(pageSize>0) {
        const cursor=data && typeof data.cursor==="string" ? data.cursor : "";
        if(!cursor) pageOffsets.set(listedPath,0);
        const start=pageOffsets.get(listedPath)||0;
        const pageNumber=Math.floor(start/pageSize)+1;
        const failedPage=pageFailures.get(listedPath) || failPage;
        if(failedPage && cursor && pageNumber===failedPage) { status=502; result={detail:"gateway"}; }
        else {
          const slice=entries.slice(start,start+pageSize);
          const more=start+pageSize<entries.length;
          pageOffsets.set(listedPath,start+slice.length);
          result.entries=folders(slice);
          if(more) {
            const token=String(pageNumber).padStart(2,"0")+"c".repeat(30);
            result.more=true; result.cursor=token; issuedCursors.push(token);
          }
        }
      }
    }
    } else if(path==="/api/service/restart") {
      if(account.role!=="admin") {status=403;result={status:"error",message:"관리자 권한이 필요합니다."};}
      else result={status:"ok",accepted:true,job:"a".repeat(32)};
    } else if(path.startsWith("/api/service/restarts/")) {
      result={status:"ok",job:path.slice(path.lastIndexOf("/")+1),state:"success",release:"b".repeat(40)};
    } else if(path==="/api/auth/logout") authenticated=false;
    return {ok:status===200,status,json:async()=>result};
  };
  const documentListeners=new Map();
  const document={body:Object.assign(new Element("body"),{dataset:{clientMode:localMode?"local":"hosted"}}),activeElement:null,getElementById:(id)=>{assert(nodes[id],`missing element ${id}`);return nodes[id];},
    createElement:(tag)=>{const node=new Element();node.ownerDocument=document;node.tagName=String(tag).toUpperCase();return node;},querySelectorAll:()=>[...new Set(Object.values(nodes).flatMap(descendants)),...Object.values(nodes["site-form"].fields)],
    addEventListener(type,handler){const list=documentListeners.get(type)||[];list.push(handler);documentListeners.set(type,list);},
    removeEventListener(type,handler){documentListeners.set(type,(documentListeners.get(type)||[]).filter((item)=>item!==handler));},
    dispatchEvent(type,event={}){for(const handler of [...(documentListeners.get(type)||[])]) handler(event);}};
  for(const node of Object.values(nodes)) node.ownerDocument=document;
  let narrow=false;
  const mediaListeners=new Set();
  const mediaQuery={media:"(max-width: 760px)",get matches(){return narrow;},
    addEventListener(type,handler){if(type==="change") mediaListeners.add(handler);},
    removeEventListener(type,handler){if(type==="change") mediaListeners.delete(handler);},
    addListener(handler){mediaListeners.add(handler);},removeListener(handler){mediaListeners.delete(handler);}};
  const matchMedia=(query)=>query===mediaQuery.media ? mediaQuery : {matches:false};
  const fileSaves=[];
  const window={matchMedia,crypto:browserCrypto,TextEncoder,localStorage, SSHIFTServerFile:{save:async(data,password,confirmation)=>{
    assert.equal(password,confirmation); fileSaves.push({data:{...data},password}); return "암호화 파일 저장 요청";
  }}};
  const managementMocks=managementTests.setup(nodes,Element,document,window);
  const dispatchAndFlush=Element.prototype.fire;
  // The shared DOM fixture replaces Element.fire with its own HTTP-only drain.
  // Follow its event dispatch with the explorer's Web Crypto completion drain.
  Element.prototype.fire=Element.prototype.trigger=async function(...args) {
    await dispatchAndFlush.apply(this,args); await flush();
  };
  // These shipped combo ancestors stop clicks before the document outside-click handler.
  nodes["file-sort-combo"].append(nodes["file-sort-button"],nodes["file-sort-menu"]);
  nodes["view-combo"].append(nodes["view-button"],nodes["view-menu"]);
  nodes["details-view"].append(nodes["file-rows"]);nodes["file-content"].append(nodes["details-view"],nodes["file-grid"]);
  const context=vm.createContext({document,window,matchMedia,fetch,Event,confirm:()=>{throw new Error("Native confirmation is not supported");},AbortController,setTimeout:managementMocks.setTimeout,clearTimeout:managementMocks.clearTimeout,localStorage,crypto:browserCrypto,TextEncoder,Blob,File:managementTests.MockFile,URL:managementMocks.URL,XMLHttpRequest:managementMocks.XMLHttpRequest});
  vm.runInContext(managementMocks.source(scriptPath),context);
  vm.runInContext(fs.readFileSync(require("node:path").join(require("node:path").dirname(scriptPath),"file-selection.js"),"utf8"),context);
  vm.runInContext(fs.readFileSync(require("node:path").join(require("node:path").dirname(scriptPath),"connection-activity.js"),"utf8"),context);
  vm.runInContext(fs.readFileSync(require("node:path").join(require("node:path").dirname(scriptPath),"folder-tree-state.js"),"utf8"),context);
  const shippedScript=fs.readFileSync(scriptPath,"utf8");
  assert(shippedScript.includes("  management=window.SSHIFTManagement.create("));
  // The isolated VM exposes reset to model external context invalidation during an awaited body.
  vm.runInContext(shippedScript.replace("  management=window.SSHIFTManagement.create(","  window.resetBrowserForTest=resetBrowser;\n  window.openSiteForTest=openSite;\n  management=window.SSHIFTManagement.create("),context); await flush();
  const control={
    get editablePaths() {return [...editablePaths];}, set editablePaths(value) {editablePaths.clear();for(const path of value)editablePaths.add(path);},
    get narrow(){return narrow;},set narrow(value){
      const next=Boolean(value); if(next===narrow) return;
      narrow=next;
      for(const handler of [...mediaListeners]) handler({matches:narrow,media:mediaQuery.media});
    },
    get invalidCode() { return invalidCode; }, set invalidCode(value) { invalidCode=value; },
    get saveFailure() { return saveFailure; }, set saveFailure(value) { saveFailure=value; },
    get expired() { return expired; }, set expired(value) { expired=value; },
    get connectionLost() { return connectionLost; }, set connectionLost(value) { connectionLost=value; },
    get fatalCode() { return fatalCode; }, set fatalCode(value) { fatalCode=value; },
    get storageFailure() { return storageFailure; }, set storageFailure(value) { storageFailure=value; },
    get storageExpired() { return storageExpired; }, set storageExpired(value) { storageExpired=value; },
    get navigationFailure() { return navigationFailure; }, set navigationFailure(value) { navigationFailure=value; },
    get storages() { return storages; }, set storages(value) { storages=value; },
    get remoteRoot() { return remoteRoot; }, set remoteRoot(value) { remoteRoot=value; },
    get contextId() { return contextId; }, set contextId(value) { contextId=value; },
    get listFailures() { return listFailures; },
    get pendingLists() { return pendingLists; },
    get pageFailures() { return pageFailures; },
    get listings() { return listings; }, set listings(value) { listings=value; },
    get pageSize() { return pageSize; }, set pageSize(value) { pageSize=value; },
    get failPage() { return failPage; }, set failPage(value) { failPage=value; },
    get closeExpired() { return closeExpired; }, set closeExpired(value) { closeExpired=value; },
    get resolveClose() { return resolveClose; },
    get cursors() { return issuedCursors; },
    get role() { return account.role; }, set role(value) { account.role=value; },
  };
  const login=async()=>{await nodes["email-form"].fire("submit");await nodes["code-form"].fire("submit");};
  const confirmModal=async()=>{assert.equal(nodes.modal.hidden,false);await nodes["modal-confirm"].fire("click");assert.equal(nodes.modal.hidden,true);};
  const selectSite=async()=>{await nodes["sites-list"].children[0].children.find((node)=>node.className==="site-card-select").fire("click");};
  const open=async()=>{await login();await selectSite();await confirmModal();};
  return {fileSaves,nodes,requests,account,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath,document,login,open,selectSite,confirmModal,managementMocks,reset:()=>window.resetBrowserForTest(),reopenForTest:()=>window.openSiteForTest(site),reloadDisplay:(display)=>fixture(htmlPath,scriptPath,"normal",false,display),reloadPreferences:()=>fixture(htmlPath,scriptPath,"normal",false,null,[...savedPreferences]),fresh:(options={})=>fixture(htmlPath,scriptPath,options.storageMode || "normal",false,null,options.stored || null,Boolean(options.localMode))};
}

async function auth(ui,storageMode="normal") {
  const {nodes,requests,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath}=ui;
  assert.equal(nodes.workspace.hidden,true); assert.equal(requestCount(requests),1,"load never starts SSH");
  await nodes["email-form"].fire("submit"); assert.equal(nodes["code-form"].hidden,false);
  control.invalidCode=true; await nodes["code-form"].fire("submit");
  assert.equal(nodes.code.value,"123456"); assert.equal(nodes.email.value,"user@example.com");
  control.invalidCode=false; await nodes["code-form"].fire("submit");
  assert.equal(nodes.workspace.hidden,false); assert.equal(nodes["admin-panel"].hidden,true);
  assert.equal(nodes["service-settings"].hidden,true); assert.equal(nodes["restart-service"].hidden,true);
  assert.equal(requests.filter((r)=>r.path.endsWith("/open")||r.path.includes("storage")).length,0,"login never starts SSH");
}
async function site(ui,storageMode="normal") {
  const {nodes,requests,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath}=ui;
  await ui.login();
  const card=nodes["sites-list"].children[0];
  assert.equal(card.children[0].textContent,site.name); assert.equal(card.children[0].children.length,0,"site name remains text");
  await nodes["new-site"].fire("click");
  for(const [field,node] of Object.entries(nodes["site-form"].fields)) node.value=field==="port"?"22":`test-${field}`;
  control.saveFailure=true; await nodes["site-form"].fire("submit");
  assert.equal(nodes["site-form"].fields.private_key.value,""); assert.equal(nodes["site-form"].fields.passphrase.value,"");
  assert.equal(requests.find((r)=>r.path==="/api/sites" && r.data).options.headers["X-SSHIFT-CSRF"],"csrf-token");
  const actions=card.children.at(-1);
  assert.equal(actions.children.length,3,"server card only exposes diagnosis, edit and archive actions");
  assert(!actions.children.some((node)=>node.textContent==="파일 탐색"));
  const select=card.children.find((node)=>node.className==="site-card-select");
  assert.equal(select.tagName,"BUTTON","the whole-card control has native keyboard activation");
  assert.equal(select.type,"button");
  assert.equal(select.getAttribute("aria-label"),`${site.name} 서버 선택`);
  assert.equal(nodes.modal.hidden,true);
  await ui.selectSite();
  assert.equal(nodes.modal.hidden,false); assert.equal(nodes["file-panel"].hidden,true);
  assert.equal(nodes["modal-title"].textContent,"서버 선택");
  assert.equal(nodes["modal-confirm"].textContent,"접속");
  assert.equal(nodes["modal-message"].children.length,0,"confirmation stays text");
  assert(nodes["modal-message"].textContent.includes(site.fingerprint));
  assert(nodes["modal-message"].textContent.includes("파일과 폴더를 관리"));
  assert(!/스토리지|용량/.test(nodes["modal-message"].textContent));
  const cardPrompt=nodes["modal-message"].textContent;
  await nodes["modal-cancel"].fire("click");
  assert.equal(nodes.modal.hidden,true); assert.equal(requests.filter((r)=>String(r.path).endsWith("/open")).length,0);
  await nodes["server-nav"].children[0].fire("click");
  assert.equal(nodes["modal-title"].textContent,"서버 선택");
  assert.equal(nodes["modal-message"].textContent,cardPrompt,"server navigation uses the same confirmation");
  await nodes["modal-cancel"].fire("click");
  await actions.children[0].fire("click");
  assert(nodes["modal-message"].textContent.includes("SSH 진단"));
  await nodes["modal-cancel"].fire("click");
  await actions.children[1].fire("click");
  assert.equal(nodes.modal.hidden,true,"editing the card does not ask to connect");
  assert.equal(nodes["site-editor"].hidden,false);
  await nodes["cancel-site"].fire("click");
  await actions.children[2].fire("click");
  assert(nodes["modal-message"].textContent.includes("보관"));
  assert(nodes["modal-message"].textContent.includes(site.name));
  assert.equal(nodes["modal-message"].children.length,0,"archive name stays text");
  await nodes["modal-cancel"].fire("click");
  await ui.selectSite(); await ui.confirmModal();
  assert.equal(nodes["file-panel"].hidden,false); assert.equal(nodes["file-rows"].children.length,3);
}
async function navigation(ui,storageMode="normal") {
  const {nodes,requests,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath}=ui;
  await ui.open();
  assert.equal(nodes["path-input"].value,"/");
  assert(!nodes["path-input"].value.includes(site.name),"address omits the server name");
  const unsafe=nodes["file-rows"].children.find((row)=>row.dataset.entry.startsWith("<script>"));
  const label=unsafe.children[0].children[0].children[1];
  assert.equal(label.textContent,rootEntries[0].name); assert.equal(label.children.length,0,"file name remains text");
  assert.equal(unsafe.children[3].textContent,"1970-01-01 09:00:00"); assert.equal(unsafe.children[2].textContent,"1.5 KiB");
  assert.equal(nodes["back-folder"].disabled,true); assert.equal(nodes["up-folder"].disabled,true);
  const before=requestCount(requests);
  const assertSort=(field,label,descending)=>{
    assert.equal(nodes["file-sort"].value,field);
    assert.equal(nodes["file-sort-label"].textContent,label);
    assert.equal(nodes["file-sort-arrow"].textContent,descending ? "↓" : "↑");
    assert.equal(nodes["file-sort-button"].textContent,`${label} ${descending ? "↓" : "↑"}`);
    assert(nodes["file-sort-button"].title.includes(label));
    assert(nodes["file-sort-button"].title.includes(descending ? "내림차순" : "오름차순"));
    assert.equal(nodes["sort-ascending"].checked,!descending);
    assert.equal(nodes["sort-descending"].checked,descending);
    for(const [id,value] of [["sort-name","name"],["sort-kind","kind"],["sort-size","size"],["sort-mtime","mtime_ms"]])
      assert.equal(nodes[id].getAttribute("aria-selected"),String(value===field));
  };
  assertSort("name","이름",false);
  assert.equal(nodes["file-search"].hidden,true);
  assert.equal(nodes["search-toggle"].getAttribute("aria-expanded"),"false");
  await nodes["search-toggle"].fire("click");
  assert.equal(nodes["file-search"].hidden,false);
  assert.equal(nodes["search-toggle"].getAttribute("aria-expanded"),"true");
  assert.equal(ui.document.activeElement,nodes["file-search"],"expanding search focuses its input");
  await nodes["file-search"].fire("blur");
  assert.equal(nodes["file-search"].hidden,true,"empty search collapses on blur");
  await nodes["search-toggle"].fire("click");
  ui.document.dispatchEvent("pointerdown",{target:nodes["file-sort-button"]});
  await nodes["file-search"].fire("blur",{relatedTarget:null});
  assert.equal(nodes["file-search"].hidden,false,"pointer blur keeps the clicked control in its original layout");
  await nodes["file-sort-button"].fire("click");
  assert.equal(nodes["file-sort-menu"].hidden,false,"the pointer gesture reaches the sort control");
  ui.document.dispatchEvent("click",{target:nodes["file-sort-button"]});
  await new Promise((resolve)=>setTimeout(resolve,0)); await flush();
  assert.equal(nodes["file-search"].hidden,true,"empty search collapses after the pointer click completes");
  await nodes["sort-name"].fire("click");
  await nodes["search-toggle"].fire("click");
  nodes["file-search"].value="FOLDER"; await nodes["file-search"].fire("input");
  await nodes["file-search"].fire("blur");
  assert.equal(nodes["file-search"].hidden,false,"an active filter remains visible on blur");
  assert.equal(nodes["file-rows"].children.length,1);
  await nodes["search-toggle"].fire("click");
  assert.equal(nodes["file-search"].hidden,true); assert.equal(nodes["file-search"].value,"");
  assert.equal(nodes["file-rows"].children.length,3,"closing search restores the folder list");
  await nodes["search-toggle"].fire("click");
  nodes["file-search"].value="folder"; await nodes["file-search"].fire("input");
  await nodes["file-search"].fire("keydown",{key:"Escape"});
  assert.equal(nodes["file-search"].hidden,true); assert.equal(nodes["file-search"].value,"");
  assert.equal(nodes["file-rows"].children.length,3,"Escape removes the search filter");
  await nodes["search-toggle"].fire("click");
  nodes["sort-descending"].checked=true; await nodes["sort-descending"].fire("change");
  assertSort("name","이름",true);
  assert.deepEqual(nodes["file-rows"].children.map((row)=>row.dataset.entry),["folder","link",rootEntries[0].name],"descending names keep directories first");
  nodes["sort-descending"].checked=false; await nodes["sort-descending"].fire("change");
  assertSort("name","이름",true);
  await nodes["sort-size"].fire("click");
  assertSort("size","크기",true);
  assert.deepEqual(nodes["file-rows"].children.map((row)=>row.dataset.entry),["folder",rootEntries[0].name,"link"],"changing the field preserves descending order");
  nodes["sort-ascending"].checked=true; await nodes["sort-ascending"].fire("change");
  assertSort("size","크기",false);
  assert.deepEqual(nodes["file-rows"].children.map((row)=>row.dataset.entry),["folder","link",rootEntries[0].name],"ascending sizes keep directories first");
  nodes["sort-ascending"].checked=false; await nodes["sort-ascending"].fire("change");
  assertSort("size","크기",false);
  await nodes["sort-name"].fire("click"); assertSort("name","이름",false);
  nodes["file-search"].value="FOLDER"; await nodes["file-search"].fire("input");
  assert.equal(nodes["file-rows"].children.length,1); assert(nodes["file-status"].textContent.includes("3개 중 1개"));
  await nodes["view-button"].fire("click"); assert.equal(nodes["view-menu"].hidden,false);
  await nodes["view-grid"].fire("click"); assert.equal(nodes["file-grid"].hidden,false); assert.equal(nodes["view-menu"].hidden,true);
  assert.equal(nodes["view-button"].textContent,"아이콘");
  await nodes["view-button"].fire("click");
  await nodes["view-list"].fire("click");
  assert.equal(nodes["file-grid"].hidden,false); assert.equal(nodes["details-view"].hidden,true);
  assert.equal(nodes["file-grid"].className,"file-grid list");
  assert.equal(nodes["file-content"].dataset.view,"list");
  assert.equal(nodes["view-button"].textContent,"목록");
  assert.equal(nodes["view-list"].getAttribute("aria-selected"),"true");
  assert.equal(nodes["view-grid"].getAttribute("aria-selected"),"false");
  assert.equal(nodes["view-details"].getAttribute("aria-selected"),"false");
  nodes["file-search"].value=""; await nodes["file-search"].fire("input");
  const listFile=nodes["file-grid"].children.find((tile)=>tile.dataset.entry===rootEntries[0].name).children[0];
  assert.equal(listFile.children[1].textContent,rootEntries[0].name);
  assert.equal(listFile.children[1].children.length,0,"list-view file names remain text");
  await listFile.fire("keydown",{key:" "});
  assert.equal(listFile.getAttribute("aria-pressed"),"true","list-view keyboard selection keeps the shared entry behavior");
  await listFile.fire("dblclick");
  const listLink=nodes["file-grid"].children.find((tile)=>tile.dataset.entry==="link").children[0];
  await listLink.fire("keydown",{key:"Enter"});
  assert.equal(requestCount(requests),before,"list-view file and symlink activation do not navigate");
  nodes["file-search"].value="FOLDER"; await nodes["file-search"].fire("input");
  assert.equal(requestCount(requests),before,"search, sort and view are local");
  await nodes["file-grid"].children[0].children[0].fire("click");
  assert.equal(nodes["file-grid"].children[0].children[0].getAttribute("aria-pressed"),"true");
  assert.equal(requestCount(requests),before,"selection never opens a folder");
  await nodes["file-grid"].children[0].children[0].fire("dblclick");
  assert.equal(requests.at(-1).data.path,"folder"); assert.equal(nodes["file-search"].value,"");
  assert.equal(nodes["file-search"].hidden,true,"folder navigation collapses search");
  assert.equal(nodes["search-toggle"].getAttribute("aria-expanded"),"false");
  assert.equal(nodes["back-folder"].disabled,false); assert.equal(nodes["forward-folder"].disabled,true);
  await nodes["back-folder"].fire("click"); assert.equal(requests.at(-1).data.path,"");
  assert.equal(nodes["forward-folder"].disabled,false);
  await nodes["forward-folder"].fire("click"); assert.equal(requests.at(-1).data.path,"folder");
  await nodes["up-folder"].fire("click"); assert.equal(requests.at(-1).data.path,"");
  assert.equal(nodes["forward-folder"].disabled,true);
  assert.equal(nodes["path-input"].value,"/");
  const typed=requestCount(requests);
  nodes["path-input"].value="/folder";
  await nodes["path-input"].fire("keydown",{key:"Enter"});
  assert.equal(requestCount(requests),typed,"address navigation is handled once by form submission");
  await nodes["path-form"].fire("submit");
  assert.equal(requests.at(-1).data.path,"folder"); assert.equal(nodes["path-input"].value,"/folder");
  nodes["path-input"].value="/../secret"; await nodes["path-form"].fire("submit");
  assert.equal(requestCount(requests),typed+1,"paths outside the root are not requested");
  assert(nodes["file-feedback"].textContent.includes("루트"));
  await nodes["path-input"].fire("keydown",{key:"Escape"});
  assert.equal(nodes["path-input"].value,"/folder","Escape restores the current address");
}
async function storage(ui,storageMode="normal") {
  const {nodes,requests,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath}=ui;
  await ui.open();
  async function reopen() {
    await nodes["server-nav"].children[0].fire("click");
    await ui.confirmModal();
  }
  assert.equal(nodes["folder-tree"].children.length,2);
  assert.equal(nodes["storage-hide-system"].checked,true); assert.equal(nodes["storage-hide-snap"].checked,true);
  assert(nodes["folder-tree"].textContent.includes("용량 조회 불가"));
  assert(nodes["folder-tree"].textContent.includes("600 B / "));
  assert(nodes["folder-tree"].textContent.includes("[60%]"));
  const unavailable=nodes["folder-tree"].children.find((node)=>node.textContent.includes("용량 조회 불가"));
  assert(unavailable && !unavailable.textContent.includes("["),"unavailable storage has no capacity figures");
  control.storages=[...originalStorages,volume("data/archive","squashfs"),volume("snapshots/118","squashfs"),volume("boot-data")];
  await reopen();
  assert.equal(nodes["folder-tree"].children.length,5,"ordinary SquashFS and prefix lookalikes remain visible");
  control.remoteRoot="/srv/project"; control.storages=originalStorages;
  await reopen();
  assert.equal(nodes["folder-tree"].children.length,5,"classification uses full remote paths, not relative folder names");
  control.remoteRoot="/boot"; control.storages=[volume("","vfat"),volume("efi","vfat")];
  await reopen();
  assert.equal(nodes["folder-tree"].children.length,1,"approved system root remains visible");
  control.remoteRoot="/snap/core22/27740"; control.storages=[volume("","squashfs")];
  await reopen();
  assert.equal(nodes["folder-tree"].children.length,1,"approved Snap root remains visible");
  control.remoteRoot="/"; control.storages=originalStorages;
  await reopen();
  control.storageFailure=true; await reopen();
  assert(nodes.notice.textContent.includes("용량")); assert.equal(nodes.notice.dataset.error,"true");
  assert.equal(nodes["file-panel"].hidden,false);
  assert.equal(nodes["file-rows"].children.length,3,"capacity failure preserves files");
  const staleRequests=requestCount(requests);
  for(const id of ["storage-hide-system","storage-hide-snap"]) {nodes[id].checked=false;await nodes[id].fire("change");}
  assert.equal(nodes["folder-tree"].children.length,1,"a failed capacity load keeps the fallback root");
  assert(nodes.notice.textContent.includes("용량"),"filter changes keep the capacity error");
  assert.equal(requestCount(requests),staleRequests);
}
async function filter(ui,storageMode="normal") {
  const {nodes,requests,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath}=ui;
  await ui.open();
  assert.equal(nodes["folder-tree"].children.length,2);
  assert.equal(nodes["storage-hide-system"].checked,true); assert.equal(nodes["storage-hide-snap"].checked,true);
  assert(nodes["folder-tree"].textContent.includes("용량 조회 불가"));
  assert(nodes["folder-tree"].textContent.includes("[60%]"));
  const unavailable=nodes["folder-tree"].children.find((node)=>node.textContent.includes("용량 조회 불가"));
  assert(unavailable && !unavailable.textContent.includes("["));
  const beforeFilter=requestCount(requests);
  nodes["storage-hide-system"].checked=false; await nodes["storage-hide-system"].fire("change");
  assert.equal(nodes["folder-tree"].children.length,3);
  assert(nodes["folder-tree"].textContent.includes("efi")); assert(!nodes["folder-tree"].textContent.includes("27740"));
  nodes["storage-hide-snap"].checked=false; await nodes["storage-hide-snap"].fire("change");
  assert.equal(nodes["folder-tree"].children.length,5);
  assert(nodes["folder-tree"].textContent.includes("27740")); assert(nodes["folder-tree"].textContent.includes("28225"));
  nodes["storage-hide-system"].checked=true; await nodes["storage-hide-system"].fire("change");
  assert.equal(nodes["folder-tree"].children.length,4,"system and Snap switches are independent");
  nodes["storage-hide-snap"].checked=true; await nodes["storage-hide-snap"].fire("change");
  assert.equal(nodes["folder-tree"].children.length,2);
  assert.equal(requestCount(requests),beforeFilter,"visibility switches never request SSH");
  assert.equal(nodes["file-rows"].children.length,3,"storage visibility does not hide ordinary files");
  for(const id of ["storage-hide-system","storage-hide-snap"]) {nodes[id].checked=false;await nodes[id].fire("change");}
  await nodes.logout.fire("click"); assert.equal(nodes.workspace.hidden,true); assert.equal(nodes["server-nav"].children.length,0);
  assert.equal(nodes["path-input"].value,""); assert.equal(requests.at(-1).data.all_sessions,false);
  if(storageMode!=="blocked") assert.deepEqual(JSON.parse(savedPreferences.get("sshift.storageVisibility.v1")),{hideSystem:false,hideSnap:false});
  vm.runInContext(fs.readFileSync(process.argv[3],"utf8"),context); await flush();
  assert.equal(nodes["storage-hide-system"].checked,storageMode==="blocked");
  assert.equal(nodes["storage-hide-snap"].checked,storageMode==="blocked");
}
async function expiry(ui,storageMode="normal") {
  const {nodes,requests,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath}=ui;
  await ui.open();
  control.navigationFailure=true;
  const folder=nodes["file-rows"].children.find((row)=>row.dataset.entry==="folder");
  await folder.fire("keydown",{key:"Enter"});
  assert(nodes["notice"].textContent.includes("HTTP 502")); assert(nodes["file-feedback"].textContent.includes("이전 목록"));
  assert.equal(nodes["file-rows"].children.length,3); assert.equal(nodes["up-folder"].disabled,true);
  control.navigationFailure=false; control.narrow=true;
  await nodes["open-folder-tree"].fire("click");
  control.expired=true; await treeControls(nodes["mobile-folder-tree"],"folder").label.fire("click");
  assert.equal(nodes["file-panel"].hidden,true); assert.equal(nodes["folder-tree"].children.length,0);
  assert.equal(nodes["folder-picker"].open,false,"expiry closes the folder picker");
  assert.equal(nodes["mobile-folder-tree"].children.length,0);
  control.expired=false; control.storageExpired=true; await nodes["server-nav"].children[0].fire("click");
  await ui.confirmModal();
  assert.equal(nodes["file-panel"].hidden,true); assert(nodes.notice.textContent.includes("탐색 만료"));
}
async function connection(ui) {
  const {nodes,requests,control}=ui;
  await ui.open();
  control.narrow=true; await nodes["open-folder-tree"].fire("click");
  control.connectionLost=true;
  await treeControls(nodes["mobile-folder-tree"],"folder").label.fire("click");
  assert.equal(nodes["file-panel"].hidden,true);
  assert.equal(nodes["folder-tree"].children.length,0);
  assert.equal(nodes["path-input"].value,"");
  assert.equal(nodes["folder-picker"].open,false,"a dropped connection closes the folder picker");
  assert.equal(nodes["mobile-folder-tree"].children.length,0);
  assert.match(nodes.notice.textContent,/연결이 끊겼습니다.*다시 열어 연결/);
  const after=requestCount(requests);
  await nodes["refresh-files"].fire("click");
  assert.equal(requestCount(requests),after,"a dropped connection does not reuse its context");
  control.connectionLost=false;
  await nodes["server-nav"].children[0].fire("click");
  await ui.confirmModal();
  assert.equal(nodes["file-panel"].hidden,false);
  for(const code of ["timeout","invalid_response","output_limit","ssh_failed"]) {
    control.fatalCode=code;
    await nodes["refresh-files"].fire("click");
    assert.equal(nodes["file-panel"].hidden,true,`${code} closes the old exploration`);
    assert.equal(nodes["folder-tree"].children.length,0);
    assert.match(nodes.notice.textContent,/파일 탐색을 다시 열어 연결/);
    control.fatalCode=null;
    await nodes["server-nav"].children[0].fire("click");
    await ui.confirmModal();
    assert.equal(nodes["file-panel"].hidden,false);
  }
}
async function tree(ui) {
  const {nodes,requests,rootEntries,savedPreferences,control,document,volume,originalStorages}=ui;
  const entry=(name,kind,path)=>({name,kind,size:kind==="file"?4:1,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path});
  const treeItem=(path)=>descendants(nodes["folder-tree"]).find((item)=>item.dataset && item.dataset.path===path && item.getAttribute("role")==="treeitem");
  const treeLabel=(path)=>treeControls(nodes["folder-tree"],path);
  const rootListing=[...rootEntries,entry("side","directory","side"),entry("other","directory","other")];
  control.storages=[...originalStorages,volume("other")];
  control.listings=(path)=>{
    if(!path) return rootListing;
    if(path==="folder") return [entry("<b>nested</b>","directory","folder/nested"),entry("note","file",null)];
    if(path==="folder/nested") return [entry("deep","file",null)];
    if(path==="other") return [entry("open","directory","other/open"),entry("closed","directory","other/closed")];
    if(path==="other/open") return [entry("child","directory","other/open/child")];
    return [];
  };
  await ui.open();
  assert.equal(nodes["folder-tree"].children.length,3);
  assert(nodes["folder-tree"].children[0].textContent.includes("루트 스토리지"));
  assert.equal(treeLabel("").label.getAttribute("aria-current"),"location");
  assert.equal(descendants(treeLabel("").node).filter((item)=>item.getAttribute("role")==="treeitem" && item.dataset.path==="folder").length,0,"a storage root is not repeated under another storage");
  const beforeExpand=requestCount(requests);
  await treeLabel("folder").toggle.fire("click");
  assert.equal(requestCount(requests),beforeExpand+1);
  assert.equal(requests.at(-1).data.path,"folder");
  assert.equal(nodes["file-rows"].children.length,rootListing.length,"expanding a folder keeps the current file list");
  const nestedName=descendants(nodes["folder-tree"]).find((item)=>item.className==="tree-name" && item.textContent==="<b>nested</b>");
  assert(nestedName,"nested folder is visible under its storage");
  assert.equal(nestedName.children.length,0,"folder name remains text");
  const cached=requestCount(requests);
  await treeLabel("folder").toggle.fire("click");
  await treeLabel("folder").toggle.fire("click");
  assert.equal(requestCount(requests),cached,"cached expand does not list again");
  assert(nodes["folder-tree"].textContent.includes("<b>nested</b>"));
  await treeLabel("other").toggle.fire("click");
  await treeLabel("other/open").toggle.fire("click");
  await treeLabel("").toggle.fire("click");
  const assertOtherBranches=()=>{
    for(const [path,open] of [["",false],["other",true],["other/open",true],["other/closed",false]])
      assert.equal(treeLabel(path).node.getAttribute("aria-expanded"),String(open),`tree navigation preserves ${path || "root"} expansion`);
  };
  assertOtherBranches();
  await treeLabel("folder").toggle.fire("click");
  assert.equal(treeLabel("folder").node.getAttribute("aria-expanded"),"false");
  const failedSelection=requestCount(requests);
  control.navigationFailure=true;
  await treeLabel("folder").label.fire("click");
  assert.equal(requestCount(requests),failedSelection+1);
  assert.equal(treeLabel("folder").node.getAttribute("aria-expanded"),"false","a failed selection does not expand its target");
  assert.equal(nodes["path-input"].value,"/"); assert.equal(nodes["back-folder"].disabled,true);
  assertOtherBranches();
  control.navigationFailure=false;
  const selection=requestCount(requests);
  await treeLabel("folder").label.fire("click");
  assert.equal(requestCount(requests),selection+1,"tree selection lists only its target");
  assert.equal(requests.at(-1).data.context,"a".repeat(32));
  assert.equal(requests.at(-1).data.path,"folder");
  assert.equal(nodes["path-input"].value,"/folder"); assert.equal(nodes["back-folder"].disabled,false);
  assert.equal(nodes["file-rows"].children.length,2);
  assert.equal(treeLabel("folder").label.getAttribute("aria-current"),"location");
  assert.equal(treeLabel("folder").node.getAttribute("aria-expanded"),"true","successful selection expands only its target");
  assertOtherBranches();
  await treeLabel("folder").toggle.fire("click");
  const currentExpand=requestCount(requests);
  await treeLabel("folder").toggle.fire("click");
  assert.equal(requestCount(requests),currentExpand+1,"reopening the current folder refreshes only that folder");
  assert.equal(requests.at(-1).data.path,"folder"); assertOtherBranches();
  const selectedRequests=requestCount(requests);
  control.listings=(path)=>{
    if(!path) return rootListing;
    if(path==="folder") return [entry("added","directory","folder/added")];
    return [];
  };
  await treeLabel("folder").label.fire("click");
  assert.equal(requestCount(requests),selectedRequests+1,"selecting the open folder lists it again");
  assert(nodes["folder-tree"].textContent.includes("added"));
  assert.equal(treeItem("folder/nested"),undefined,"removed directories leave the cached tree");
  assertOtherBranches();
  const quiet=requestCount(requests);
  nodes["file-search"].value="added"; await nodes["file-search"].fire("input");
  nodes["sort-descending"].checked=true; await nodes["sort-descending"].fire("change");
  assert.equal(requestCount(requests),quiet,"search and sort do not refresh the tree from SSH");
  assert.equal(nodes["pane-resize"].getAttribute("aria-valuenow"),"224");
  await nodes["pane-resize"].fire("keydown",{key:"ArrowRight"});
  assert.equal(nodes["pane-resize"].getAttribute("aria-valuenow"),"240");
  assert.equal(savedPreferences.get("sshift.explorerSidebarWidth.v1"),"240");
  await nodes["pane-resize"].fire("pointerdown",{button:0,clientX:300,pointerId:1});
  document.dispatchEvent("pointermove",{clientX:360});
  assert.equal(nodes["pane-resize"].getAttribute("aria-valuenow"),"300");
  document.dispatchEvent("pointerup",{});
  assert.equal(savedPreferences.get("sshift.explorerSidebarWidth.v1"),"300");
  document.dispatchEvent("pointermove",{clientX:900});
  assert.equal(nodes["pane-resize"].getAttribute("aria-valuenow"),"300","drag ends on pointerup");
  for(let step=0;step<30;step++) await nodes["pane-resize"].fire("keydown",{key:"ArrowRight"});
  assert.equal(nodes["pane-resize"].getAttribute("aria-valuenow"),"480");
  for(let step=0;step<30;step++) await nodes["pane-resize"].fire("keydown",{key:"ArrowLeft"});
  assert.equal(nodes["pane-resize"].getAttribute("aria-valuenow"),"168");
  assert.equal(requestCount(requests),quiet,"resizing does not request SSH");
}
function configureTreeRegression(ui) {
  const directory=(path)=>({name:path.split("/").at(-1),kind:"directory",size:1,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path});
  const contents=new Map([
    ["",[...ui.rootEntries,directory("side"),directory("other")]],
    ["folder",[directory("folder/nested"),directory("folder/closed")]],
    ["folder/nested",[directory("folder/nested/deep")]],
    ["other",[directory("other/open"),directory("other/closed")]],
    ["other/open",[directory("other/open/child")]],
  ]);
  ui.control.storages=[ui.volume(""),ui.volume("folder"),ui.volume("other")];
  ui.control.listings=(path)=>contents.get(path) || [];
  return contents;
}
function treeExpansion(ui) {
  return descendants(ui.nodes["folder-tree"]).filter((node)=>node.getAttribute("role")==="treeitem")
    .map((node)=>[node.dataset.path,node.getAttribute("aria-expanded")]);
}
function treeLists(ui,start=0) { return ui.requests.slice(start).filter((request)=>request.path==="/api/files/list"); }
async function reconnectTree(ui,contextId) {
  ui.control.contextId=contextId;
  await ui.nodes["server-nav"].children[0].fire("click"); await ui.confirmModal();
}
async function treeNavigation(ui) {
  for(const input of ["dblclick","Enter","mobile-click"]) {
    const current=input==="dblclick" ? ui : await ui.fresh();
    const {nodes,control}=current;
    configureTreeRegression(current); await current.open();
    const branch=(path)=>treeControls(nodes["folder-tree"],path);
    for(const path of ["folder","other","other/open",""]) await branch(path).toggle.fire("click");
    await branch("folder").label.fire("click");
    const assertUnrelated=()=>{
      for(const [path,value] of [["",false],["other",true],["other/open",true],["other/closed",false],["folder/closed",false]])
        assert.equal(branch(path).node.getAttribute("aria-expanded"),String(value),`${input} preserves ${path || "root"}`);
    };
    assertUnrelated();
    if(input==="mobile-click") control.narrow=true;
    const activate=async()=>{
      const row=nodes["file-rows"].children.find((node)=>node.dataset.entry==="nested"); assert(row);
      await row.fire(input==="Enter" ? "keydown" : input==="mobile-click" ? "click" : "dblclick",input==="Enter" ? {key:"Enter"} : {});
    };
    const beforeFailure=treeExpansion(current),failed=treeLists(current).length;
    control.navigationFailure=true; await activate();
    assert.equal(treeLists(current).length,failed+1,"failed list navigation requests only its target");
    assert.deepEqual(treeExpansion(current),beforeFailure,"failed list navigation preserves every expanded state");
    assert.equal(nodes["path-input"].value,"/folder");
    assert.equal(nodes["back-folder"].disabled,false); assert.equal(nodes["forward-folder"].disabled,true);
    control.navigationFailure=false;
    const moved=treeLists(current).length; await activate();
    assert.equal(treeLists(current).length,moved+1,"list navigation requests only its target");
    assert.equal(treeLists(current).at(-1).data.path,"folder/nested");
    assert.equal(nodes["path-input"].value,"/folder/nested");
    assert.equal(branch("folder/nested").node.getAttribute("aria-expanded"),"true","successful list navigation expands its target");
    assertUnrelated();
    // The selected folder can still be opened while its storage parent stays folded.
    await branch("folder").toggle.fire("click");
    const assertHiddenParent=()=>{
      assert.equal(branch("folder").node.getAttribute("aria-expanded"),"false","navigation preserves the folded parent");
      for(const [path,value] of [["",false],["other",true],["other/open",true],["other/closed",false]])
        assert.equal(branch(path).node.getAttribute("aria-expanded"),String(value),"address, history and refresh preserve unrelated branches");
    };
    nodes["path-input"].value="/folder/closed"; await nodes["path-form"].fire("submit"); assertHiddenParent();
    for(const id of ["back-folder","forward-folder","refresh-files"]) {
      await nodes[id].fire("click"); assertHiddenParent();
    }
    await nodes["up-folder"].fire("click");
    assert.equal(branch("folder").node.getAttribute("aria-expanded"),"true","up navigation expands its selected folder");
    assert.equal(branch("").node.getAttribute("aria-expanded"),"false");
    assert.equal(branch("other/open").node.getAttribute("aria-expanded"),"true");
  }
}
async function seedTreeState(ui) {
  const branch=(path)=>treeControls(ui.nodes["folder-tree"],path);
  for(const path of ["folder","folder/nested","other","other/open","folder",""]) await branch(path).toggle.fire("click");
  assert.equal(branch("").node.getAttribute("aria-expanded"),"false");
  assert.equal(branch("folder").node.getAttribute("aria-expanded"),"false");
}
function assertRestoredTree(ui,start=0) {
  const branch=(path)=>treeControls(ui.nodes["folder-tree"],path);
  for(const [path,value] of [["",false],["folder",false],["other",true],["other/open",true],["other/closed",false]])
    assert.equal(branch(path).node.getAttribute("aria-expanded"),String(value),`restore preserves ${path || "root"}`);
  assert.equal(ui.nodes["path-input"].value,"/","restoring branches keeps the initial file listing");
  assert.equal(ui.nodes["back-folder"].disabled,true,"restored branches do not add navigation history");
  assert.deepEqual(treeLists(ui,start).map((request)=>request.data.path).sort(),["other","other/open"],"only visible saved branches are listed once");
  assert(treeLists(ui,start).every((request)=>request.data.context===ui.control.contextId),"restoration uses only the newly opened context");
}
async function openLocalTree(ui) {
  ui.nodes["vault-file"].files=[{size:100,text:async()=>'{"format":"sshift-server"}'}];
  ui.nodes["vault-password"].value="tree-fixture-password";
  await ui.nodes["vault-open-form"].fire("submit"); await ui.selectSite(); await ui.confirmModal();
}
async function treePersistence(ui) {
  configureTreeRegression(ui); await ui.open(); await seedTreeState(ui);
  const records=[...ui.savedPreferences].filter(([key])=>key.startsWith("sshift.folderTree.v2:"));
  assert.equal(records.length,1);
  const [key,value]=records[0];
  assert.match(key,/^sshift\.folderTree\.v2:[0-9a-f]{64}$/);
  const saved=JSON.parse(value); assert.deepEqual(Object.keys(saved),["expanded"]);
  assert(saved.expanded.length>=3);
  assert(saved.expanded.every((token)=>typeof token==="string" && /^[0-9a-f]{64}$/.test(token)),"storage contains only path hashes");
  for(const raw of [ui.site.host,ui.site.username,ui.site.host_key,ui.account.email,ui.control.contextId,"folder/nested","other/open"])
    assert(!`${key}${value}`.includes(raw),"tree storage excludes raw connection, path and context information");
  const persisted=ui.savedPreferences,initial=new Map(persisted);
  const beforeReconnect=ui.requests.length;
  await reconnectTree(ui,"b".repeat(32)); assertRestoredTree(ui,beforeReconnect);
  const reloaded=await ui.fresh({stored:persisted}); configureTreeRegression(reloaded);
  assert.equal(reloaded.savedPreferences,persisted,"a new page reads the same browser storage");
  assert.equal(treeLists(reloaded).length,0,"page load does not automatically open SSH");
  reloaded.control.contextId="c".repeat(32); await reloaded.open(); assertRestoredTree(reloaded);
  const delayed=treeLists(reloaded).length;
  await treeControls(reloaded.nodes["folder-tree"],"folder").toggle.fire("click");
  assert.deepEqual(treeLists(reloaded).slice(delayed).map((request)=>request.data.path),["folder","folder/nested"],"saved descendants load only when their folded parent is expanded");
  assert.equal(treeControls(reloaded.nodes["folder-tree"],"folder/nested").node.getAttribute("aria-expanded"),"true");
  assert.equal(treeControls(reloaded.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),"false");
  assert.equal(reloaded.nodes["path-input"].value,"/"); assert.equal(reloaded.nodes["back-folder"].disabled,true);
  const changes=[
    (next)=>{next.account.id="another-account";},(next)=>{next.site.id="another-site";},
    (next)=>{next.site.host="other.example.com";},(next)=>{next.site.port=2222;},
    (next)=>{next.site.username="another-user";},(next)=>{next.control.remoteRoot="/srv/another";next.site.root="/srv/another";},
    (next)=>{next.site.fingerprint="SHA256:another-host-key";},
  ];
  for(const change of changes) {
    const isolated=await ui.fresh({stored:new Map(initial)}); configureTreeRegression(isolated); change(isolated); await isolated.open();
    assert.equal(treeControls(isolated.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),"true","another owner, server or connection starts with default expansion");
    assert.equal(treeControls(isolated.nodes["folder-tree"],"other").node.getAttribute("aria-expanded"),"false");
    assert.equal(treeLists(isolated).length,0,"another scope never restores old branches");
  }
  const renamed=await ui.fresh({stored:new Map(initial)}); configureTreeRegression(renamed); renamed.site.name="새 표시 이름"; await renamed.open(); assertRestoredTree(renamed);
  const paged=await ui.fresh({stored:new Map(initial)}); configureTreeRegression(paged); await paged.open();
  paged.control.pageSize=1; await paged.nodes["refresh-files"].fire("click");
  assert(treeLists(paged).filter((request)=>request.data.path==="").length>1,"refresh receives the root directory over several pages");
  assert.equal(treeControls(paged.nodes["folder-tree"],"other/open").node.getAttribute("aria-expanded"),"true","partial root pages preserve later expanded branches");
  await treeControls(paged.nodes["folder-tree"],"").toggle.fire("click"); paged.control.pageSize=0;
  const pagedStart=paged.requests.length; await reconnectTree(paged,"f".repeat(32)); assertRestoredTree(paged,pagedStart);
  await treeControls(paged.nodes["folder-tree"],"folder").toggle.fire("click");
  assert.equal(treeControls(paged.nodes["folder-tree"],"folder/nested").node.getAttribute("aria-expanded"),"true","paged refresh preserves folded descendants across reconnect");
  for(const broken of ["invalid JSON",'{"expanded":false}', '{"expanded":[12]}', '{"expanded":["folder/nested"]}']) {
    const stored=new Map(initial); stored.set(key,broken);
    const fallback=await ui.fresh({stored}); configureTreeRegression(fallback); await fallback.open();
    assert.equal(fallback.nodes["file-panel"].hidden,false);
    assert.equal(treeControls(fallback.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),"true","malformed saved state uses the default tree");
    assert.equal(treeLists(fallback).length,0);
  }
  const blocked=await ui.fresh({storageMode:"blocked"}); configureTreeRegression(blocked); await blocked.open(); await seedTreeState(blocked);
  const blockedStart=blocked.requests.length; await reconnectTree(blocked,"d".repeat(32)); assertRestoredTree(blocked,blockedStart);
  const blockedReload=await ui.fresh({storageMode:"blocked"}); configureTreeRegression(blockedReload); await blockedReload.open();
  assert.equal(treeControls(blockedReload.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),"true","blocked storage defaults on a new page");
  assert.equal(treeLists(blockedReload).length,0);
  const noCrypto=await ui.fresh(); configureTreeRegression(noCrypto); vm.runInContext("window.crypto=undefined;",noCrypto.context);
  await noCrypto.open(); await seedTreeState(noCrypto);
  assert(![...noCrypto.savedPreferences.keys()].some((key)=>key.startsWith("sshift.folderTree.v2:")),"missing Web Crypto never persists raw tree state");
  const cryptoStart=noCrypto.requests.length; await reconnectTree(noCrypto,"1".repeat(32)); assertRestoredTree(noCrypto,cryptoStart);
  const removed=await ui.fresh({stored:new Map(initial)}),removedContents=configureTreeRegression(removed);
  removedContents.set("other",[]); await removed.open();
  assert.equal(removed.nodes["file-panel"].hidden,false); assert.equal(removed.nodes["path-input"].value,"/");
  assert.deepEqual(treeLists(removed).map((request)=>request.data.path),["other"],"removed descendants are not queried");
  assert(!treeExpansion(removed).some(([path])=>path==="other/open"));
  const missingStorage=await ui.fresh({stored:new Map(initial)}),missingContents=configureTreeRegression(missingStorage);
  missingStorage.control.storages=[missingStorage.volume(""),missingStorage.volume("folder")];
  missingContents.set("",missingContents.get("").filter((entry)=>entry.path!=="other")); await missingStorage.open();
  assert.equal(missingStorage.nodes["file-panel"].hidden,false); assert.equal(treeLists(missingStorage).length,0,"removed storages are not queried");
  const failed=await ui.fresh({stored:new Map(initial)}); configureTreeRegression(failed);
  failed.control.listFailures.set("other",{status:502,detail:"fixture branch failure"}); await failed.open();
  assert.equal(failed.nodes["file-panel"].hidden,false); assert.equal(failed.nodes["path-input"].value,"/");
  assert.equal(failed.nodes["back-folder"].disabled,true);
  assert.equal(treeControls(failed.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),"false");
  assert.deepEqual(treeLists(failed).map((request)=>request.data.path),["other"],"a failed branch does not recursively query children");
  failed.control.listFailures.clear();
  if(treeControls(failed.nodes["folder-tree"],"other").node.getAttribute("aria-expanded")==="true") await treeControls(failed.nodes["folder-tree"],"other").toggle.fire("click");
  await treeControls(failed.nodes["folder-tree"],"other").toggle.fire("click");
  assert.equal(treeControls(failed.nodes["folder-tree"],"other/open").node.getAttribute("aria-expanded"),"true","retry restores surviving saved descendants");
  const late=await ui.fresh(); configureTreeRegression(late); await late.open();
  const savedBeforeLate=new Map(late.savedPreferences);
  late.control.pendingLists.set("other",null); await treeControls(late.nodes["folder-tree"],"other").toggle.fire("click");
  const resolveLate=late.control.pendingLists.get("other"); assert.equal(typeof resolveLate,"function");
  late.reset();
  resolveLate({ok:true,status:200,json:async()=>({context:late.control.contextId,root:"/",path:"other",parent:"",entries:[{name:"late-child",kind:"directory",size:1,path:"other/late-child"}],editable:false,editable_paths:[]})});
  await flush();
  assert.equal(late.nodes["file-panel"].hidden,true); assert.equal(late.nodes["folder-tree"].children.length,0,"a late branch response cannot recreate a reset tree");
  assert.deepEqual(late.savedPreferences,savedBeforeLate,"an invalidated branch cannot overwrite remembered expansion");
  late.control.pendingLists.clear(); late.control.contextId="2".repeat(32); await late.selectSite(); await late.confirmModal();
  assert(!late.nodes["folder-tree"].textContent.includes("late-child"),"a new context does not inherit the late branch cache");
  const hidden=await ui.fresh(),hiddenContents=configureTreeRegression(hidden);
  const boot={name:"boot",kind:"directory",size:1,path:"boot",modified:"1970-01-01T09:00:00+09:00",mtime_ms:0};
  hiddenContents.get("").push(boot); hiddenContents.set("boot",[{...boot,name:"open",path:"boot/open"}]);
  hiddenContents.set("boot/open",[{...boot,name:"child",path:"boot/open/child"}]);
  hidden.control.storages.push(hidden.volume("boot")); await hidden.open();
  hidden.nodes["storage-hide-system"].checked=false; await hidden.nodes["storage-hide-system"].fire("change");
  for(const path of ["boot","boot/open"]) await treeControls(hidden.nodes["folder-tree"],path).toggle.fire("click");
  hidden.nodes["storage-hide-system"].checked=true; await hidden.nodes["storage-hide-system"].fire("change");
  const hiddenReload=await ui.fresh({stored:hidden.savedPreferences}),hiddenReloadContents=configureTreeRegression(hiddenReload);
  hiddenReloadContents.get("").push(boot); hiddenReloadContents.set("boot",hiddenContents.get("boot")); hiddenReloadContents.set("boot/open",hiddenContents.get("boot/open"));
  hiddenReload.control.storages.push(hiddenReload.volume("boot")); await hiddenReload.open();
  assert.equal(hiddenReload.nodes["storage-hide-system"].checked,true);
  assert.equal(treeLists(hiddenReload).length,0,"hidden storage branches are not automatically queried through the root tree");
  const local=await ui.fresh({localMode:true}); configureTreeRegression(local); await openLocalTree(local); await seedTreeState(local);
  const localReload=await ui.fresh({localMode:true,stored:local.savedPreferences}); configureTreeRegression(localReload);
  localReload.site.id="new-volatile-vault-id"; localReload.control.contextId="e".repeat(32); await openLocalTree(localReload); assertRestoredTree(localReload);
  const hosted=await ui.fresh({stored:local.savedPreferences}); configureTreeRegression(hosted); await hosted.open();
  assert.equal(treeControls(hosted.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),"true","local vault state is isolated from hosted account state");
}
const rememberedFolder="folder/nested/deep";
function configureLocationRegression(ui) {
  const contents=configureTreeRegression(ui);
  const directory=(path)=>({...ui.rootEntries[1],name:path.split("/").at(-1),path});
  contents.set("folder",[directory("folder/decoy"),...contents.get("folder")]);
  contents.set("folder/nested",[directory("folder/nested/decoy"),directory(rememberedFolder)]);
  contents.set(rememberedFolder,[{...ui.rootEntries[0],name:"selected-note.txt"},directory(rememberedFolder+"/leaf"),{...ui.rootEntries[0],name:"another.txt"}]);
  ui.control.remoteRoot=ui.site.root="/srv/project";
  ui.site.private_key="fixture-private-key-do-not-store"; ui.site.passphrase="fixture-key-passphrase";
  return contents;
}
async function selectLocation(ui,path) {
  ui.nodes["path-input"].value=ui.control.remoteRoot+(path ? "/"+path : "");
  await ui.nodes["path-form"].fire("submit");
}
function storedTreeLocation(ui) {
  const records=[...ui.savedPreferences].filter(([key])=>key.startsWith("sshift.folderTree.v2:"));
  assert.equal(records.length,1); return {key:records[0][0],value:JSON.parse(records[0][1])};
}
function assertLocationResult(ui,path=rememberedFolder) {
  assert.equal(ui.nodes["file-panel"].hidden,false);
  assert.equal(ui.nodes["path-input"].value,ui.control.remoteRoot+(path ? "/"+path : ""));
  assert.equal(ui.nodes["back-folder"].disabled,true,"automatic selection restoration creates one history entry");
  assert.equal(ui.nodes["forward-folder"].disabled,true);
  assert.equal(ui.nodes["up-folder"].disabled,!path);
  if(path===rememberedFolder)
    assert.deepEqual(ui.nodes["file-rows"].children.map((row)=>row.dataset.entry).sort(),["another.txt","leaf","selected-note.txt"],"the remembered folder's full listing replaces the root list");
}
function assertLocationTree(ui) {
  for(const [path,open] of [["",false],["folder",false],["other",true],["other/open",true]])
    assert.equal(treeControls(ui.nodes["folder-tree"],path).node.getAttribute("aria-expanded"),String(open),"restoring the selected folder preserves every saved visible branch");
}
function assertLocationRequests(ui,start=0) {
  const requests=treeLists(ui,start);
  assert.deepEqual(requests.filter((request)=>!request.data.cursor).map((request)=>request.data.path),["folder","folder/nested",rememberedFolder,"other","other/open"],"selection follows only its parent chain before restoring visible expanded branches");
  assert(requests.every((request)=>request.data.context===ui.control.contextId),"selection restoration uses the new context for every page");
}
async function treeLocation(ui) {
  configureLocationRegression(ui); await ui.open(); await seedTreeState(ui);
  const branchesBefore=treeExpansion(ui); await selectLocation(ui,rememberedFolder);
  assert.equal(ui.nodes["path-input"].value,"/srv/project/"+rememberedFolder);
  assert.deepEqual(treeExpansion(ui),branchesBefore,"selecting a hidden descendant preserves its folded ancestors and unrelated branches");
  const record=storedTreeLocation(ui),savedSelection=record.value.selected;
  assert.match(record.key,/^sshift\.folderTree\.v2:[0-9a-f]{64}$/);
  assert.deepEqual(Object.keys(record.value).sort(),["expanded","selected"]);
  assert.equal(savedSelection.length,3,"selection stores one hash for each cumulative ancestor");
  assert([...record.value.expanded,...savedSelection].every((hash)=>typeof hash==="string" && /^[0-9a-f]{64}$/.test(hash)));
  for(const raw of [rememberedFolder,"folder/nested",ui.control.remoteRoot,ui.control.contextId,ui.site.host,ui.site.username,ui.site.host_key,ui.site.private_key,ui.site.passphrase,ui.account.email,"selected-note.txt"])
    assert(!JSON.stringify(record).includes(raw),"saved selection contains no raw paths, context, credentials or file listing");
  const initial=new Map(ui.savedPreferences);
  const start=ui.requests.length; await reconnectTree(ui,"b".repeat(32));
  assertLocationResult(ui); assertLocationTree(ui); assertLocationRequests(ui,start);
  const reloaded=await ui.fresh({stored:ui.savedPreferences}); configureLocationRegression(reloaded);
  assert.equal(treeLists(reloaded).length,0,"opening the browser page never reconnects automatically");
  reloaded.control.contextId="c".repeat(32); await reloaded.open();
  assertLocationResult(reloaded); assertLocationTree(reloaded); assertLocationRequests(reloaded);
  await reloaded.nodes["up-folder"].fire("click");
  assert.equal(reloaded.nodes["path-input"].value,"/srv/project/folder/nested"); assert.equal(reloaded.nodes["back-folder"].disabled,false);
  assertLocationTree(reloaded);
  await reloaded.nodes["back-folder"].fire("click");
  assert.equal(reloaded.nodes["path-input"].value,"/srv/project/"+rememberedFolder); assert.equal(reloaded.nodes["forward-folder"].disabled,false);
  await reloaded.nodes["forward-folder"].fire("click");
  assert.equal(storedTreeLocation(reloaded).value.selected.length,2,"successful history navigation updates the remembered folder");
  await reconnectTree(reloaded,"d".repeat(32)); assertLocationResult(reloaded,"folder/nested"); assertLocationTree(reloaded);
  const paged=await ui.fresh({stored:new Map(initial)}),pagedContents=configureLocationRegression(paged); paged.control.pageSize=1;
  pagedContents.set("folder",[{...paged.rootEntries[0],name:"parent-note.txt"},...pagedContents.get("folder")]);
  await paged.open();
  assert.equal(paged.nodes["path-input"].value,paged.control.remoteRoot+"/"+rememberedFolder); assertLocationTree(paged); assertLocationRequests(paged);
  assert.equal(paged.nodes["file-rows"].children.length,1,"the restored folder shows its first page without paging the rest");
  assert.equal(paged.nodes["file-feedback"].hidden,false); assert.match(paged.nodes["file-feedback"].textContent,/처음 1개만 표시/,"a partial restored folder says how to load the rest");
  const pagedRequests=treeLists(paged),lastIndex=(path)=>pagedRequests.findLastIndex((request)=>request.data.path===path),firstIndex=(path)=>pagedRequests.findIndex((request)=>request.data.path===path);
  for(const [parent,child] of [["","folder"],["folder","folder/nested"],["folder/nested",rememberedFolder],[rememberedFolder,"other"]])
    assert(lastIndex(parent)<firstIndex(child),"each parent is fully paged before the next restoration request");
  assert.deepEqual(pagedRequests.filter((request)=>request.data.path===rememberedFolder).map((request)=>request.data),[{context:paged.control.contextId,path:rememberedFolder}],"restoration requests only the final folder's first page");
  assert(pagedRequests.filter((request)=>request.data.path && request.data.path!==rememberedFolder).every((request)=>request.data.directories===true),"parents and tree branches request only subfolders");
  assert(pagedRequests.some((request)=>request.data.path==="folder" && request.data.cursor),"a folder-only page without subfolders still continues to the next cursor");
  await paged.nodes["refresh-files"].fire("click");
  assertLocationResult(paged); assert.equal(paged.nodes["file-feedback"].hidden,true,"refreshing the restored folder loads every page");
  const changes=[
    (next)=>{next.account.id="other-owner";},(next)=>{next.site.id="other-site";},
    (next)=>{next.site.host="different.example.com";},(next)=>{next.site.port=2222;},
    (next)=>{next.site.username="another-login";},(next)=>{next.site.fingerprint="SHA256:different-host";},
    (next)=>{next.control.remoteRoot=next.site.root="/srv/another-root";},
  ];
  for(const change of changes) {
    const isolated=await ui.fresh({stored:new Map(initial)}); configureLocationRegression(isolated); change(isolated); await isolated.open();
    assertLocationResult(isolated,""); assert.equal(treeLists(isolated).length,0,"another account, site or connection does not restore a saved selection");
  }
  for(const failure of ["deleted","permission","parent-page"]) {
    const fallback=await ui.fresh({stored:new Map(initial)}),contents=configureLocationRegression(fallback);
    if(failure==="deleted") contents.set("folder/nested",[]);
    if(failure==="permission") fallback.control.listFailures.set(rememberedFolder,{status:403,code:"permission_denied",message:"이 폴더에 접근할 수 없습니다."});
    if(failure==="parent-page") {fallback.control.pageSize=1;fallback.control.pageFailures.set("folder",2);}
    await fallback.open(); assertLocationResult(fallback,""); assertLocationTree(fallback);
    assert.match(fallback.nodes.notice.textContent,/복원|마지막|기억/);
    assert.deepEqual(storedTreeLocation(fallback).value.selected,savedSelection,"recoverable restoration failure preserves the user's remembered selection");
    assert.deepEqual(fallback.nodes["file-rows"].children.map((row)=>row.dataset.entry).sort(),contents.get("").map((entry)=>entry.name).sort(),"failed selection restoration falls back to the root's full listing");
    if(failure==="deleted") contents.set("folder/nested",[{...fallback.rootEntries[1],name:"deep",path:rememberedFolder}]);
    fallback.control.listFailures.clear(); fallback.control.pageFailures.clear(); fallback.control.pageSize=0;
    await reconnectTree(fallback,"e".repeat(32)); assertLocationResult(fallback);
  }
  const rootChoice=await ui.fresh({stored:new Map(initial)}); configureLocationRegression(rootChoice); await rootChoice.open(); await selectLocation(rootChoice,"");
  assert.deepEqual(storedTreeLocation(rootChoice).value.selected,[],"explicit root navigation remembers root selection");
  for(const path of ["other/open","other",""]) await treeControls(rootChoice.nodes["folder-tree"],path).toggle.fire("click");
  const rootStart=rootChoice.requests.length; await reconnectTree(rootChoice,"f".repeat(32)); assertLocationResult(rootChoice,"");
  assert.equal(treeLists(rootChoice,rootStart).length,0,"root selection and folded branches require no extra listing on reconnect");
  const legacyKey=record.key.replace(".v2:",".v1:"),legacyValue=JSON.stringify({expanded:record.value.expanded});
  const legacy=await ui.fresh({stored:new Map([[legacyKey,legacyValue]])}); configureLocationRegression(legacy); await legacy.open();
  assertLocationResult(legacy,""); assertLocationTree(legacy);
  assert.deepEqual(treeLists(legacy).map((request)=>request.data.path),["other","other/open"],"legacy v1 expansion is restored without inventing a selected folder");
  for(const v2 of [JSON.stringify({expanded:[],selected:[]}),"invalid JSON"]) {
    const precedence=await ui.fresh({stored:new Map([[legacyKey,legacyValue],[record.key,v2]])}); configureLocationRegression(precedence); await precedence.open();
    assertLocationResult(precedence,""); assert.equal(treeLists(precedence).length,0,"a present v2 entry never falls back to v1 selected or expanded state");
    assert.equal(treeControls(precedence.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),String(v2==="invalid JSON"));
  }
  for(const mode of ["blocked","no-crypto"]) {
    const memory=await ui.fresh({storageMode:mode==="blocked" ? "blocked" : "normal"}); configureLocationRegression(memory);
    if(mode==="no-crypto") vm.runInContext("window.crypto=undefined;",memory.context);
    await memory.open(); await seedTreeState(memory); await selectLocation(memory,rememberedFolder);
    assert(![...memory.savedPreferences.keys()].some((key)=>key.startsWith("sshift.folderTree.v2:")),"unavailable persistence never stores a raw selected path");
    const memoryStart=memory.requests.length; await reconnectTree(memory,"1".repeat(32));
    assertLocationResult(memory); assertLocationTree(memory); assertLocationRequests(memory,memoryStart);
    const newPage=await ui.fresh({storageMode:mode==="blocked" ? "blocked" : "normal",stored:memory.savedPreferences}); configureLocationRegression(newPage);
    if(mode==="no-crypto") vm.runInContext("window.crypto=undefined;",newPage.context);
    await newPage.open(); assertLocationResult(newPage,""); assert.equal(treeLists(newPage).length,0,"page memory selection is discarded on full page reload");
  }
  for (const status of [200,401,410]) {
    const late=await ui.fresh({stored:new Map(initial)}); configureLocationRegression(late);
    late.control.pendingLists.set(rememberedFolder,null); await late.open();
    const resolveLate=late.control.pendingLists.get(rememberedFolder),oldContext=late.control.contextId; assert.equal(typeof resolveLate,"function");
    late.reset(); late.control.pendingLists.clear(); late.control.contextId="2".repeat(32);
    await late.reopenForTest(); await flush(); assert.equal(late.nodes["path-input"].value,"/srv/project/"+rememberedFolder);
    const beforeLate=new Map(late.savedPreferences),newTree=treeExpansion(late);
    resolveLate({ok:status === 200,status,json:async()=>status === 200
      ? {context:oldContext,root:late.control.remoteRoot,path:rememberedFolder,parent:"folder/nested",entries:[{...late.rootEntries[0],name:"late-stale-note.txt"}],editable:false,editable_paths:[]}
      : {status:"error",code:status === 410 ? "connection_lost" : "not_authenticated"}});
    await flush(); assertLocationResult(late);
    assert.equal(late.nodes.workspace.hidden,false,"an old authentication failure cannot log out the new context");
    assert.deepEqual(treeExpansion(late),newTree,"an old selected-folder response cannot mutate the new context's tree");
    assert.deepEqual(late.savedPreferences,beforeLate,"an old selected-folder response cannot overwrite the new context's remembered state");
  }
  for (const status of [401,410]) {
    const fatal=await ui.fresh({stored:new Map(initial)}); configureLocationRegression(fatal);
    fatal.control.listFailures.set(rememberedFolder,{status,code:status === 410 ? "connection_lost" : "not_authenticated"}); await fatal.open();
    assert.equal(fatal.nodes["file-panel"].hidden,true); assert.equal(fatal.nodes["folder-tree"].children.length,0,"current authentication or connection failure invalidates the browser context");
    if (status === 401) assert.equal(fatal.nodes.workspace.hidden,true,"current authentication expiry still logs out the account");
    assert.deepEqual(storedTreeLocation(fatal).value.selected,savedSelection);
  }
  const hidden=await ui.fresh(),hiddenContents=configureLocationRegression(hidden);
  const boot={...hidden.rootEntries[1],name:"boot",path:"boot"}; hiddenContents.get("").push(boot);
  hiddenContents.set("boot",[{...boot,name:"open",path:"boot/open"}]); hiddenContents.set("boot/open",hiddenContents.get(rememberedFolder).filter((entry)=>entry.kind==="file"));
  hidden.control.storages.push(hidden.volume("boot")); await hidden.open(); await treeControls(hidden.nodes["folder-tree"],"").toggle.fire("click"); await selectLocation(hidden,"boot/open");
  const hiddenReload=await ui.fresh({stored:hidden.savedPreferences}),hiddenReloadContents=configureLocationRegression(hiddenReload);
  hiddenReloadContents.get("").push(boot); hiddenReloadContents.set("boot",hiddenContents.get("boot")); hiddenReloadContents.set("boot/open",hiddenContents.get("boot/open")); hiddenReload.control.storages.push(hiddenReload.volume("boot"));
  await hiddenReload.open(); assertLocationResult(hiddenReload,"boot/open");
  assert.equal(hiddenReload.nodes["storage-hide-system"].checked,true);
  assert.equal(treeControls(hiddenReload.nodes["folder-tree"],"").node.getAttribute("aria-expanded"),"false");
  assert.deepEqual(treeLists(hiddenReload).map((request)=>request.data.path),["boot","boot/open"],"an explicit remembered selection under hidden storage restores through its real directory entries");
  const local=await ui.fresh({localMode:true}); configureLocationRegression(local); await openLocalTree(local); await seedTreeState(local); await selectLocation(local,rememberedFolder);
  const localReload=await ui.fresh({localMode:true,stored:local.savedPreferences}); configureLocationRegression(localReload); localReload.site.id="new-local-site-id"; await openLocalTree(localReload);
  assertLocationResult(localReload); assertLocationTree(localReload);
}
async function remember(ui) {
  let {nodes,savedPreferences}=ui;
  assert.equal(nodes["remember-account"].checked,false);
  nodes.email.value="kept@example.com";
  nodes["remember-account"].checked=true;
  await nodes["remember-account"].fire("change");
  assert.deepEqual(JSON.parse(savedPreferences.get("sshift.rememberedAccount.v1")),{email:"kept@example.com"});
  assert(!savedPreferences.get("sshift.rememberedAccount.v1").includes("123456"));
  nodes.email.value="";
  const reloaded=await ui.reloadPreferences(); ({nodes,savedPreferences}=reloaded);
  assert.equal(nodes.email.value,"kept@example.com");
  assert.equal(nodes["remember-account"].checked,true);
  nodes["remember-account"].checked=false;
  await nodes["remember-account"].fire("change");
  assert.equal(savedPreferences.has("sshift.rememberedAccount.v1"),false);
  nodes.email.value="kept@example.com";
  await nodes["email-form"].fire("submit");
  assert.equal(savedPreferences.has("sshift.rememberedAccount.v1"),false,"unchecked login does not store the email");
  nodes["remember-account"].checked=true;
  await nodes["code-form"].fire("submit");
  assert.deepEqual(JSON.parse(savedPreferences.get("sshift.rememberedAccount.v1")),{email:"kept@example.com"});
  assert.equal(nodes.workspace.hidden,false);
}
async function mobile(ui) {
  const {nodes,requests,control}=ui;
  control.narrow=true;
  await ui.open();
  const folder=nodes["file-rows"].children.find((row)=>row.dataset.entry==="folder");
  const before=requestCount(requests);
  await folder.fire("click");
  assert.equal(requests.at(-1).data.path,"folder");
  assert.equal(requestCount(requests),before+1,"one tap opens a folder");
  await nodes["back-folder"].fire("click");
  const file=nodes["file-rows"].children.find((row)=>row.dataset.entry!=="folder");
  const stayed=requestCount(requests);
  await file.fire("click");
  assert.equal(requestCount(requests),stayed,"a file tap only selects");
  assert.equal(file.getAttribute("aria-selected"),"true");
  nodes["path-input"].value="/folder";
  await nodes["path-input"].fire("compositionstart");
  await nodes["path-input"].fire("keydown",{key:"Enter",isComposing:true,keyCode:229});
  await nodes["path-form"].fire("submit");
  assert.equal(requestCount(requests),stayed,"confirming IME text does not navigate");
  await nodes["path-input"].fire("compositionend");
  await nodes["path-form"].fire("submit");
  assert.equal(requestCount(requests),stayed+1,"the mobile keyboard submits one path navigation");
  assert.equal(requests.at(-1).data.path,"folder");
}
async function folderPicker(ui) {
  const {nodes,requests,control,site,rootEntries,document}=ui;
  const picker=nodes["folder-picker"], trigger=nodes["open-folder-tree"], popupTree=nodes["mobile-folder-tree"];
  control.narrow=true;
  const side={name:"side",kind:"directory",size:1,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:"side"};
  control.listings=(path)=>path==="folder" ? [
    {name:"<b>nested</b>",kind:"directory",size:1,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path:"folder/nested"},
  ] : (path ? [] : [...rootEntries,side]);
  await ui.open();
  assert.equal(picker.open,false);
  const openPicker=async()=>{
    const before=requestCount(requests);
    await trigger.fire("click");
    assert.equal(picker.open,true);
    assert(nodes["folder-picker-title"].textContent.includes(site.name));
    assert.equal(nodes["folder-picker-title"].children.length,0,"the popup server name remains text");
    assert.equal(document.activeElement,nodes["close-folder-picker"],"the picker focuses its close button");
    assert.equal(nodes["folder-picker-feedback"].hidden,true,"opening the picker clears previous feedback");
    assert.equal(requestCount(requests),before,"opening the picker never reconnects or lists a folder");
  };
  const assertClosed=(restoreFocus=true)=>{
    assert.equal(picker.open,false);
    if(restoreFocus) assert.equal(document.activeElement,trigger,"dismissing the picker restores tree-button focus");
  };
  await openPicker();
  assert.equal(popupTree.children.length,nodes["folder-tree"].children.length);
  assert.equal(treeControls(popupTree,"").label.getAttribute("aria-current"),"location");
  assert(popupTree.textContent.includes("[60%]"),"the picker shares desktop storage capacity");
  const beforeExpand=requestCount(requests);
  const uncachedToggle=treeControls(popupTree,"folder").toggle;
  uncachedToggle.focus(); await uncachedToggle.fire("click");
  assert.equal(document.activeElement,treeControls(popupTree,"folder").toggle,"loading a branch keeps focus on its replacement toggle");
  assert.equal(requestCount(requests),beforeExpand+1,"an uncached branch is listed once");
  assert.equal(requests.at(-1).data.path,"folder");
  assert.equal(nodes["path-input"].value,"/","expanding a branch does not navigate");
  assert.equal(nodes["file-rows"].children.length,4);
  assert.equal(picker.open,true);
  const nested=descendants(popupTree).find((node)=>node.className==="tree-name" && node.textContent==="<b>nested</b>");
  assert(nested); assert.equal(nested.children.length,0,"popup folder names remain text");
  assert(nodes["folder-tree"].textContent.includes("<b>nested</b>"),"both trees share expanded branches");
  const cached=requestCount(requests);
  const collapseToggle=treeControls(popupTree,"folder").toggle;
  collapseToggle.focus(); await collapseToggle.fire("click");
  assert.equal(document.activeElement,treeControls(popupTree,"folder").toggle,"collapsing keeps focus on the same branch");
  const expandToggle=treeControls(popupTree,"folder").toggle;
  expandToggle.focus(); await expandToggle.fire("click");
  assert.equal(document.activeElement,treeControls(popupTree,"folder").toggle,"cached expansion keeps focus on the same branch");
  assert.equal(requestCount(requests),cached,"cached branch toggles never request SSH");
  await nodes["close-folder-picker"].fire("click"); assertClosed();
  assert.equal(requestCount(requests),cached,"closing the picker makes no request");
  await openPicker();
  assert(popupTree.textContent.includes("<b>nested</b>"),"reopening keeps the shared branch cache");
  const beforeDismiss=requestCount(requests);
  await picker.fire("cancel");
  assert.equal(picker.open,true,"Escape does not dismiss the picker");
  await picker.fire("click",{clientX:200,clientY:200});
  assert.equal(picker.open,true,"clicking the dialog surface keeps it open");
  await picker.fire("click",{clientX:10,clientY:10});
  assert.equal(picker.open,true,"backdrop clicks do not dismiss the picker");
  assert.equal(requestCount(requests),beforeDismiss,"ignored dismissal gestures never request HTTP");
  await nodes["close-folder-picker"].fire("click"); assertClosed();
  nodes["storage-hide-system"].checked=false; await nodes["storage-hide-system"].fire("change");
  await openPicker();
  assert.equal(popupTree.children.length,3,"the picker follows the storage visibility option");
  assert.deepEqual(popupTree.children.map((node)=>node.dataset.path),nodes["folder-tree"].children.map((node)=>node.dataset.path));
  await nodes["close-folder-picker"].fire("click");
  nodes["storage-hide-system"].checked=true; await nodes["storage-hide-system"].fire("change");
  await openPicker();
  control.narrow=false; await flush(); assertClosed(false);
  const wide=requestCount(requests);
  await trigger.fire("click");
  assert.equal(picker.open,false,"the wide layout does not open the mobile picker");
  assert.equal(requestCount(requests),wide);
  control.narrow=true;
  await openPicker();
  await treeControls(popupTree,"").toggle.fire("click");
  const assertRootClosed=()=>{
    for(const container of [popupTree,nodes["folder-tree"]])
      assert.equal(treeControls(container,"").node.getAttribute("aria-expanded"),"false","popup selections preserve the unrelated root's collapsed state");
  };
  assertRootClosed();
  const beforeMove=requestCount(requests);
  const selectedFolder=treeControls(popupTree,"folder").label;
  selectedFolder.focus(); await selectedFolder.fire("click");
  assert.equal(requestCount(requests),beforeMove+1);
  assert.equal(requests.at(-1).data.context,"a".repeat(32),"folder selection keeps the existing context");
  assert.equal(requests.at(-1).data.path,"folder");
  assert.equal(nodes["path-input"].value,"/folder"); assert.equal(picker.open,true,"a successful selection keeps the picker open");
  assert.equal(trigger.disabled,false);
  assert.equal(document.activeElement,treeControls(popupTree,"folder").label,"successful selection keeps focus on the selected folder");
  assert.equal(nodes["back-folder"].disabled,false);
  assert.equal(treeControls(nodes["folder-tree"],"folder").label.getAttribute("aria-current"),"location");
  assert.equal(treeControls(popupTree,"folder").label.getAttribute("aria-current"),"location");
  assertRootClosed();
  const selectedNested=treeControls(popupTree,"folder/nested").label;
  selectedNested.focus(); await selectedNested.fire("click");
  assert.equal(requestCount(requests),beforeMove+2,"the same popup supports a second folder selection");
  assert.equal(requests.at(-1).data.path,"folder/nested");
  assert.equal(requests.at(-1).data.context,"a".repeat(32));
  assert.equal(nodes["path-input"].value,"/folder/nested"); assert.equal(picker.open,true);
  assert.equal(treeControls(popupTree,"folder/nested").label.getAttribute("aria-current"),"location");
  assert.equal(document.activeElement,treeControls(popupTree,"folder/nested").label);
  assertRootClosed();
  await treeControls(popupTree,"").label.fire("click");
  assert.equal(requestCount(requests),beforeMove+3); assert.equal(nodes["path-input"].value,"/");
  assert.equal(picker.open,true,"returning to the root also keeps the picker open");
  const beforeClose=requestCount(requests);
  await nodes["close-folder-picker"].fire("click"); assertClosed();
  assert.equal(requestCount(requests),beforeClose);
  await nodes["back-folder"].fire("click");
  assert.equal(nodes["path-input"].value,"/folder/nested","successive popup selections all enter navigation history");
  await nodes["forward-folder"].fire("click"); assert.equal(nodes["path-input"].value,"/");
  await openPicker();
  control.navigationFailure=true;
  await treeControls(popupTree,"folder").label.fire("click");
  assert.equal(picker.open,true,"a recoverable failure keeps the picker available for retry");
  assert.equal(nodes["path-input"].value,"/"); assert.equal(nodes["back-folder"].disabled,false);
  assert.equal(nodes["forward-folder"].disabled,true,"a failed selection preserves the history cursor");
  assert(nodes["file-feedback"].textContent.includes("이전 목록"));
  assert.equal(nodes["folder-picker-feedback"].hidden,false,"a recoverable failure is visible inside the modal picker");
  assert.match(nodes["folder-picker-feedback"].textContent,/HTTP 502.*다시 시도하세요/);
  assert.equal(nodes["folder-picker-feedback"].children.length,0,"picker errors remain text");
  control.navigationFailure=false;
  await nodes["close-folder-picker"].fire("click");
  await openPicker(); await nodes["account-button"].fire("click");
  assert.equal(picker.open,false,"opening settings dismisses the picker");
  assert.equal(nodes["account-panel"].hidden,false);
  await nodes["close-account"].fire("click");
  await openPicker(); await nodes["sites-list"].children[0].children.at(-1).children[1].fire("click");
  assert.equal(picker.open,false,"editing a site dismisses the picker");
  assert.equal(nodes["site-editor"].hidden,false);
  await nodes["cancel-site"].fire("click");
  await openPicker();
  const beforeConfirmation=requestCount(requests);
  await nodes["server-nav"].children[0].fire("click");
  assert.equal(picker.open,false,"entering a connection confirmation dismisses the picker");
  assert.equal(nodes.modal.hidden,false);
  assert.equal(requestCount(requests),beforeConfirmation);
  await nodes["modal-cancel"].fire("click");
  assert.equal(requests.filter((request)=>request.path.endsWith("/open")).length,1,"picker use never reopens the site");
}
async function state(ui,storageMode="normal") {
  const {nodes,requests,site,originalStorages,volume,rootEntries,savedPreferences,control,context,scriptPath}=ui;
  await ui.open();
  await treeControls(nodes["folder-tree"],"folder").label.fire("click");
  await nodes["file-rows"].children[0].fire("click");
  assert.equal(nodes["file-rows"].children[0].getAttribute("aria-selected"),"true");
  const header=nodes["app-header"], fold=nodes["toggle-titlebar"];
  assert.equal(header.open,true,"the application header starts expanded");
  assert.equal(fold.getAttribute("aria-expanded"),"true");
  const expandedLabel=fold.getAttribute("aria-label"), expandedTitle=fold.title;
  const beforeFold=requestCount(requests), pathBeforeFold=nodes["path-input"].value;
  const treeSnapshot=()=>descendants(nodes["folder-tree"]).filter((node)=>node.getAttribute("role")==="treeitem")
    .map((node)=>[node.dataset.path,node.getAttribute("aria-expanded")]);
  const entriesSnapshot=()=>nodes["file-rows"].children.map((node)=>[node.dataset.entry,node.getAttribute("aria-selected")]);
  const branchesBeforeFold=treeSnapshot(), entriesBeforeFold=entriesSnapshot();
  const assertBrowsingPreserved=()=>{
    assert.equal(requestCount(requests),beforeFold,"folding the header never requests HTTP or SSH");
    assert.equal(nodes["path-input"].value,pathBeforeFold);
    assert.equal(nodes["back-folder"].disabled,false,"header folding preserves navigation history");
    assert.deepEqual(treeSnapshot(),branchesBeforeFold,"header folding preserves cached tree and expansion");
    assert.deepEqual(entriesSnapshot(),entriesBeforeFold,"header folding preserves entries and selection");
  };
  header.open=false; await header.fire("toggle");
  assert.equal(fold.getAttribute("aria-expanded"),"false");
  assert.notEqual(fold.getAttribute("aria-label"),expandedLabel);
  assert.notEqual(fold.title,expandedTitle); assertBrowsingPreserved();
  header.open=true; await header.fire("toggle");
  assert.equal(fold.getAttribute("aria-expanded"),"true");
  assert.equal(fold.getAttribute("aria-label"),expandedLabel);
  assert.equal(fold.title,expandedTitle); assertBrowsingPreserved();
  await nodes["search-toggle"].fire("click");
  nodes["file-search"].value="folder"; await nodes["file-search"].fire("input");
  control.narrow=true; await nodes["open-folder-tree"].fire("click");
  await nodes.logout.fire("click"); assert.equal(nodes.workspace.hidden,true); assert.equal(nodes["server-nav"].children.length,0);
  assert.equal(nodes["folder-picker"].open,false,"logout closes the folder picker");
  assert.equal(nodes["mobile-folder-tree"].children.length,0);
  assert.equal(nodes["restart-service"].hidden,true);
  assert.equal(nodes["path-input"].value,""); assert.equal(requests.at(-1).data.all_sessions,false);
  assert.equal(nodes["file-search"].hidden,true); assert.equal(nodes["file-search"].value,"");
  assert.equal(nodes["search-toggle"].getAttribute("aria-expanded"),"false","ending browsing collapses search");
  const html=fs.readFileSync(process.argv[2],"utf8");
  assert(html.includes('id="account-section-title" data-i18n="account.section">Account'));
  assert(html.includes('id="storage-options-title" data-i18n="account.options">Options'));
  assert(!html.includes("장치 스토리지") && !html.includes("용량 새로고침") && !html.includes("storage-filter-summary"));
  const account=html.slice(html.indexOf('id="account-section-title"'), html.indexOf('id="storage-options-title"'));
  assert(account.includes('id="logout"') && account.includes('id="logout-all"'));
  assert(fs.readFileSync(process.argv[2].replace(/web\.html$/,"web.css"),"utf8").includes(".settings-group"));
}

async function restart(ui) {
  const {nodes,requests,control}=ui;
  assert.equal(nodes["service-settings"].hidden,true);
  assert.equal(nodes["restart-service"].hidden,true);
  await ui.login();
  assert.equal(nodes["restart-service"].hidden,true,"members do not see service restart");
  control.role="admin";
  await ui.login();
  await ui.open();
  assert.equal(nodes["service-settings"].hidden,false);
  assert.equal(nodes["restart-service"].hidden,false);
  assert(fs.readFileSync(process.argv[2],"utf8").includes('id="service-settings-title" data-i18n="account.service">Server Control'));
  assert(fs.readFileSync(process.argv[2],"utf8").includes('hidden data-i18n="account.service.restart">Restart Server</button>'));
  await nodes["account-button"].fire("click");
  assert.equal(nodes["account-panel"].hidden,false);
  const before=requestCount(requests);
  await nodes["restart-service"].fire("click");
  assert.equal(nodes.modal.hidden,false);
  assert.equal(nodes["modal-title"].textContent,"서버 재시작");
  assert.match(nodes["modal-message"].textContent,/진행 중인 탐색/);
  assert.equal(requestCount(requests),before);
  await nodes["modal-cancel"].fire("click");
  assert.equal(nodes.modal.hidden,true);
  assert.equal(requestCount(requests),before,"cancel does not restart");
  await nodes["restart-service"].fire("click");
  await ui.confirmModal();
  assert.equal(nodes["file-panel"].hidden,true,"accepted restart clears the old exploration");
  assert.equal(nodes["folder-tree"].children.length,0);
  const posted=requests.filter((item)=>item.path==="/api/service/restart");
  assert.equal(posted.length,1);
  assert.equal(posted[0].options.headers["X-SSHIFT-CSRF"],"csrf-token");
  assert.deepEqual(posted[0].data,{});
  const polled=requests.filter((item)=>String(item.path).startsWith("/api/service/restarts/"));
  assert.equal(polled.length,1);
  assert.equal(nodes["restart-status"].textContent,"SSHIFT 웹 서비스를 다시 시작했습니다.");
  assert.equal(nodes.notice.textContent,"SSHIFT 웹 서비스를 다시 시작했습니다.");
  assert.equal(nodes.notice.dataset.error,"false");
}
async function pages(ui) {
  const {nodes,requests,control}=ui;
  const entry=(name,kind,path)=>({name,kind,size:1,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0,path});
  const many=[entry("a","file",null),entry("b","directory","b"),entry("c","file",null),entry("d","file",null),entry("e","file",null)];
  const nested=Array.from({length:5},(_,index)=>entry(`n${index}`,"file",null));
  control.listings=(path)=>path==="b"?nested:many;
  control.pageSize=2;
  await ui.open();
  assert.equal(nodes["file-rows"].children.length,5);
  assert(nodes["file-status"].textContent.includes("5개"));
  assert.equal(nodes["back-folder"].disabled,true,"paging does not add history steps");
  const opened=requests.filter((item)=>item.path==="/api/files/list");
  assert.equal(opened.length,2);
  assert.equal(opened[0].data.cursor,control.cursors[0]);
  assert.equal(opened[1].data.cursor,control.cursors[1]);
  assert.notEqual(opened[0].data.cursor,opened[1].data.cursor);
  const before=requestCount(requests), mark=control.cursors.length;
  const folder=nodes["file-rows"].children.find((row)=>row.dataset.entry==="b");
  await folder.fire("dblclick");
  const added=operationalRequests(requests).slice(before).filter((item)=>item.path==="/api/files/list");
  assert.equal(added.length,3,"a folder is requested one page at a time");
  assert.equal(added[0].data.path,"b");
  assert.equal(added[0].data.cursor,undefined);
  assert.equal(added[1].data.cursor,control.cursors[mark]);
  assert.equal(added[2].data.cursor,control.cursors[mark+1]);
  assert.equal(nodes["file-rows"].children.length,5);
  assert.equal(nodes["back-folder"].disabled,false);
  assert.equal(nodes["file-feedback"].hidden,true);
  await nodes["back-folder"].fire("click");
  assert.equal(nodes["file-rows"].children.length,5);
  assert.equal(nodes["forward-folder"].disabled,false,"back returns one folder, not one page");
  control.failPage=2;
  await nodes["forward-folder"].fire("click");
  assert.equal(nodes["file-rows"].children.length,2);
  assert(nodes["file-feedback"].textContent.includes("받은 항목만"));
  assert(!nodes["file-feedback"].textContent.includes("이전 목록"));
}
async function settings(ui) {
  ui.control.role="admin"; await ui.login(); await ui.nodes["account-button"].fire("click");
  const row=ui.nodes["users-list"].children[0]; assert(row);
  assert.equal(descendants(row).filter((node)=>node.tagName==="SELECT").length,0);
  const combos=descendants(row).filter((node)=>node.getAttribute("role")==="combobox"); assert.equal(combos.length,2);
  const role=combos[0]; await role.fire("keydown",{key:"ArrowDown"}); assert.equal(role.getAttribute("aria-expanded"),"true");
  await role.fire("keydown",{key:"End"}); await role.fire("keydown",{key:"Enter"}); assert.equal(role.value,"admin");
  const status=combos[1]; await status.fire("click"); await status.fire("keydown",{key:"End"}); await status.fire("keydown",{key:"Escape"}); assert.equal(status.value,"active","Escape cancels tentative choice");
  await status.fire("click"); const option=descendants(row).find((node)=>node.getAttribute("role")==="option" && node.textContent==="비활성");
  await option.fire("pointerdown"); await option.fire("click"); assert.equal(status.value,"disabled");
  await row.children.at(-1).fire("click"); assert.equal(ui.nodes.modal.hidden,false,"admin changes use the custom confirmation");
  assert(!ui.requests.some((request)=>request.path==="/api/admin/users/other")); await ui.confirmModal();
  assert.deepEqual(ui.requests.find((request)=>request.path==="/api/admin/users/other").data,{role:"admin",status:"disabled"});
}

async function treeChangeNavigation(ui) {
  const {nodes,requests,control,managementMocks}=ui;
  const dir=(path)=>({name:path.split("/").at(-1),kind:"directory",path,operation_path:path,size:0,modified:"1970-01-01T09:00:00+09:00",mtime_ms:0});
  let folders=new Set(["folder","folder/child","side","side/leaf","dest"]);
  control.storages=[ui.volume("")];
  control.editablePaths=["","folder","folder/child","dest"];
  control.listings=(path)=>[...folders].filter((item)=>item.split("/").slice(0,-1).join("/")===path).map(dir);
  managementMocks.control.onMutation=(action,data)=>{
    const source=data.path, parent=source.split("/").slice(0,-1).join("/");
    const destination=action==="delete"?null:action==="move"?data.destination:[parent,data.name].filter(Boolean).join("/");
    const affected=(value)=>value===source || value.startsWith(source+"/");
    const rebase=(value)=>destination+value.slice(source.length);
    folders=new Set([...folders].filter((value)=>destination!==null || !affected(value)).map((value)=>affected(value)?rebase(value):value));
    control.editablePaths=control.editablePaths.filter((value)=>destination!==null || !affected(value)).map((value)=>affected(value)?rebase(value):value);
  };
  await ui.open();
  await treeControls(nodes["folder-tree"],"side").toggle.fire("click");
  await treeControls(nodes["folder-tree"],"folder").toggle.fire("click");
  await treeControls(nodes["folder-tree"],"folder/child").label.fire("click");assert.equal(nodes["path-input"].value,"/folder/child");
  const start=async(path,action)=>{await treeControls(nodes["folder-tree"],path).label.fire("contextmenu");await nodes["manage-"+action].fire("click");};
  const lists=()=>requests.filter((request)=>request.path==="/api/files/list");
  const checkSide=()=>{assert.equal(treeControls(nodes["folder-tree"],"side").node.getAttribute("aria-expanded"),"true","unrelated branch stays expanded");treeControls(nodes["folder-tree"],"side/leaf");};
  await start("folder","rename");nodes["management-name"].value="renamed";await nodes["management-form"].fire("submit");
  assert.equal(nodes["path-input"].value,"/renamed/child","renaming the current ancestor rebases its descendant listing");assert.equal(lists().at(-1).data.path,"renamed/child");checkSide();
  await nodes["back-folder"].fire("click");assert.equal(nodes["path-input"].value,"/");await nodes["forward-folder"].fire("click");assert.equal(nodes["path-input"].value,"/renamed/child","history uses the renamed path");checkSide();
  await start("renamed","move");const destination=nodes["management-destination-tree"];await destination.children[0].children[0].children[0].fire("click");const dest=destination.children[0].children.find((node)=>node.children[0]?.children[1]?.textContent==="dest");await dest.children[0].children[1].fire("click");await nodes["management-form"].fire("submit");
  assert.equal(nodes["path-input"].value,"/dest/renamed/child","moving the current ancestor rebases its descendant listing");assert.equal(lists().at(-1).data.path,"dest/renamed/child");checkSide();
  await start("dest/renamed","delete");nodes["management-recursive"].checked=true;await nodes["management-form"].fire("submit");
  assert.equal(nodes["path-input"].value,"/dest","deleting the current ancestor returns to its existing parent");assert.equal(lists().at(-1).data.path,"dest");checkSide();
  const count=lists().length;await nodes["back-folder"].fire("click");await nodes["forward-folder"].fire("click");assert.equal(lists().length,count+2);assert.equal(nodes["path-input"].value,"/dest","history cannot revisit deleted paths");checkSide();
}

async function treeContext(ui) {
  await ui.open();const {nodes,requests,managementMocks,control}=ui;
  let root=treeControls(nodes["folder-tree"],"");
  const before=requestCount(requests);await root.label.fire("contextmenu",{clientX:170,clientY:220});
  assert.equal(nodes["management-menu"].hidden,false);assert.equal(nodes["manage-download"].disabled,false);assert.equal(requestCount(requests),before,"tree context menu never navigates");
  await nodes["manage-download"].fire("click");assert.equal(managementMocks.saved.at(-1).name,"folder.zip");assert.equal(requests.find((r)=>r.path==="/api/files/download-folder").data.path,"");
  const folder=treeControls(nodes["folder-tree"],"folder");await folder.label.fire("keydown",{key:"F10",shiftKey:true});
  assert.equal(nodes["management-menu"].hidden,false);await nodes["manage-mkdir"].fire("click");nodes["management-name"].value="child";await nodes["management-form"].fire("submit");
  assert.equal(requests.find((r)=>r.path==="/api/files/mkdir").data.path,"folder","tree creation targets the clicked folder");
  control.narrow=true;await nodes["open-folder-tree"].fire("click");const mobile=treeControls(nodes["mobile-folder-tree"],"");
  await mobile.label.fire("pointerdown",{pointerId:51,pointerType:"touch"});managementMocks.control.advance(550);await flush();
  assert.equal(nodes["management-menu"].hidden,false);assert.equal(nodes["management-menu"].parentElement,nodes["folder-picker"],"mobile menu belongs to the active dialog top layer");
  const quiet=requestCount(requests);await mobile.label.fire("pointerup",{pointerId:51,pointerType:"touch"});await mobile.label.fire("click");assert.equal(requestCount(requests),quiet,"long press suppresses folder navigation");
  await nodes["manage-delete"].fire("click");assert.equal(nodes["management-alert"].open,true);assert.equal(nodes["folder-picker"].open,false);
  await nodes["management-alert-close"].fire("click");assert.equal(nodes["management-alert"].open,false);assert.equal(managementMocks.alerts.length,0);
}
async function preferences(ui) {
  await ui.nodes["sort-size"].fire("click"); await ui.nodes["sort-descending"].fire("change"); await ui.nodes["view-list"].fire("click");
  const raw=ui.savedPreferences.get("sshift.explorerDisplay.v1"); assert.deepEqual(JSON.parse(raw),{sort:"size",descending:true,view:"list"});
  const restored=await ui.reloadDisplay(raw); assert.equal(restored.nodes["file-sort-label"].textContent,"크기");
  assert.equal(restored.nodes["file-sort-arrow"].textContent,"↓"); assert.equal(restored.nodes["view-button"].textContent,"목록");
  assert(!restored.requests.some((request)=>request.path.startsWith("/api/files")),"restoring display preferences does not open SSH");
  for (const invalid of ["invalid JSON",'{"sort":"__proto__","descending":"true","view":"bad"}',"null"]) {
    const fallback=await ui.reloadDisplay(invalid); assert.equal(fallback.nodes["file-sort-label"].textContent,"이름"); assert.equal(fallback.nodes["view-button"].textContent,"자세히");
  }
}
async function localFiles(ui) {
  const {nodes,requests,fileSaves}=ui;
  await nodes["guest-local-site"].fire("click");
  assert.equal(nodes["site-storage"].value,"local");
  assert.equal(nodes["site-file-passwords"].hidden,false);
  nodes["site-form"].fields.private_key.value="test-key";
  nodes["site-file-password"].value=nodes["site-file-confirm"].value="file-password";
  await nodes["site-form"].fire("submit");
  assert.equal(fileSaves.length,1);
  assert.equal(requests.length,1,"guest save never sends key or password to the hosted API");
  assert.equal(nodes["site-form"].fields.private_key.value,"");
  assert.equal(nodes["site-file-password"].value,"");
  assert.equal(nodes.workspace.hidden,true);
  assert.equal(nodes["auth-panel"].hidden,false);
  await ui.login(); await nodes["new-site"].fire("click");
  assert.equal(nodes["site-storage"].value,"server");
  nodes["site-storage"].value="local"; await nodes["site-storage"].fire("change");
  nodes["site-file-password"].value=nodes["site-file-confirm"].value="another-password";
  nodes["site-form"].fields.private_key.value="another-key";
  const before=requests.length;
  await nodes["site-form"].fire("submit");
  assert.equal(fileSaves.length,2);
  assert.equal(requests.length,before,"logged-in local save also avoids server persistence");
}
async function localVault(ui) {
  const {nodes,requests}=ui;
  assert.equal(nodes["auth-panel"].hidden,true);
  assert.equal(nodes.workspace.hidden,false);
  assert.equal(nodes["vault-controls"].hidden,false);
  assert(!requests.some(request=>request.path==="/api/account"));
  nodes["vault-file"].files=[{size:100,text:async()=>'{"format":"sshift-server"}'}];
  nodes["vault-password"].value="file-password";
  await nodes["vault-open-form"].fire("submit");
  assert.equal(nodes["vault-password"].value,"");
  assert.equal(nodes["sites-list"].children.length,1);
  assert(!requests.some(request=>request.path.endsWith("/open")),"file unlock never opens SSH automatically");
  assert.equal(requests.find(request=>request.path==="/api/vault/unlock").options.headers["X-SSHIFT-Token"],"local-token");
  const actions=nodes["sites-list"].children[0].children.at(-1);
  await ui.selectSite(); await ui.confirmModal();
  assert.equal(nodes["modal-title"].textContent,"서버 선택");
  assert(requests.some(request=>request.path==="/api/vault/sites/site/open"));
  assert.equal(nodes["file-panel"].hidden,false);
  const activity=requests.filter(request=>request.path.startsWith("/api/files/"));
  assert(activity.every(request=>request.options.headers["X-SSHIFT-Token"]==="local-token"));
  await actions.children[1].fire("click");
  assert.equal(nodes["sites-list"].children.length,0);
  assert.equal(nodes["file-panel"].hidden,true);
}
async function terminalUi(ui) {
  const {nodes,requests}=ui;
  await ui.login();
  await ui.selectSite(); await ui.confirmModal();
  assert.equal(nodes["file-panel"].hidden,false);
  assert.equal(nodes["open-terminal"].disabled,false,"terminal icon stays clickable to explain disabled state");
  assert.equal(nodes["open-terminal"].dataset.allowed,"false");
  await nodes["open-terminal"].fire("click");
  assert(!requests.some(request=>String(request.path).includes("/terminal/")),"disabled site never calls terminal open API");
  assert.equal(nodes.notice.hidden,false);
  assert.equal(nodes.notice.dataset.error,"true");
  assert(nodes.notice.textContent.includes("웹 터미널 허용"),"clicking disabled terminal explains how to enable it");
}
const scenarios={"text-editor":managementTests.textEditor,"local-files":localFiles,"local-vault":localVault,"terminal-ui":terminalUi,"tree-context":treeContext,"tree-change-navigation":treeChangeNavigation,"tree-navigation":treeNavigation,"tree-persistence":treePersistence,"tree-location":treeLocation,auth,site,navigation,storage,tree,filter,expiry,connection,state,restart,remember,mobile,"folder-picker":folderPicker,pages,settings,preferences,activity:managementTests.activity,management:managementTests.management,"folder-permissions":managementTests.folderPermissions,"management-flow":managementTests.managementFlow,"management-create-upload":managementTests.managementCreateUpload,"context-interactions":managementTests.contextInteractions,"file-selection":managementTests.fileSelection,"drop-upload":managementTests.dropUpload,"folder-download":managementTests.folderDownload,"multi-download":managementTests.multiDownload,"multi-delete":managementTests.multiDelete};
const storageModes=["normal","malformed","wrong-types","blocked"];
async function main() {
  const [htmlPath,scriptPath,...options]=process.argv.slice(2);
  let selected="all",selectedMode=null;
  for(let index=0;index<options.length;index+=2) {
    const value=options[index+1];
    assert(value,`missing value for ${options[index]}`);
    if(options[index]==="--scenario") selected=value;
    else if(options[index]==="--storage-mode") selectedMode=value;
    else throw new Error(`unknown option ${options[index]}`);
  }
  assert(selected==="all" || Object.hasOwn(scenarios,selected),`unknown scenario ${selected}`);
  assert(selectedMode===null || storageModes.includes(selectedMode),`unknown storage mode ${selectedMode}`);
  assert(selectedMode===null || ["all","filter"].includes(selected),"storage mode applies to filter scenario only");
  const selectedScenarios=selected==="all"?Object.keys(scenarios):[selected];
  for(const name of selectedScenarios) {
    const modes=name==="filter"?(selectedMode?[selectedMode]:storageModes):["normal"];
    for(const mode of modes) {
      try {
        await scenarios[name](await fixture(htmlPath,scriptPath,mode,["management-flow","multi-delete"].includes(name),null,null,name==="local-vault"),mode);
        console.log(`Hosted UI passed: ${name} (${mode})`);
      } catch(error) {
        console.error(`Hosted UI failed: ${name} (${mode})`);
        throw error;
      }
    }
  }
}
main().catch((error)=>{console.error(error);process.exitCode=1;});
