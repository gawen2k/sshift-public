const operationalRequests=(requests)=>requests.filter((request)=>(request.path || request.endpoint)!=="/api/files/activity");
const requestCount=(requests)=>operationalRequests(requests).length;
// Execute the actual UI scripts against a small DOM and mocked HTTP, without SSH.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const managementTests = require("./management_ui.cjs");

class Element {
  constructor(id = "", fragment = false) {
    this.id = id;
    this.fragment = fragment;
    this.children = [];
    this.listeners = {};
    this.attributes = {};
    this.dataset = {};
    this._text = ""; this.open=false; this.style={};
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.className = "";
  }
  get textContent() { return this._text+this.children.map((child)=>child.textContent || "").join(""); }
  set textContent(value) { this._text=String(value);this.children=[]; }
  append(...children) {
    for (const child of children) {
      this.children.push(...(child.fragment ? child.children : [child]));
    }
  }
  replaceChildren(...children) { this.children = []; this._text=""; this.append(...children); }
  addEventListener(name, handler) { (this.listeners[name] ||= []).push(handler); }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name]; }
  removeAttribute(name) { delete this.attributes[name]; }
  focus() { if(!this.disabled && this.ownerDocument)this.ownerDocument.activeElement=this; }
  contains(node) { return node===this || this.children.some((child)=>child.contains(node)); }
  getBoundingClientRect() { return {left:100,top:100,right:300,bottom:130,width:200,height:30}; }
  showModal() { this.open=true; }
  close() { this.open=false;for(const handler of this.listeners.close || [])handler({target:this}); }
  click() {this.ownerDocument?.onClick?.(this);for(const handler of this.listeners.click || [])handler({target:this,preventDefault(){},stopPropagation(){}});}
  remove() {}
  querySelectorAll(selector) {
    const names = selector.split(",").map((name) => name.trim().slice(1));
    return this.children.flatMap((child) => [
      ...(names.includes(child.className) ? [child] : []), ...child.querySelectorAll(selector),
    ]);
  }
  async trigger(name,extra={}) {
    if(this.disabled)return;
    const event={target:this,defaultPrevented:false,preventDefault(){this.defaultPrevented=true;},stopPropagation(){},...extra};
    for (const handler of this.listeners[name] || []) await handler(event);
    await new Promise(setImmediate);
  }
}

async function fixture(connectionPath, browserPath, editableFolders=false, display=null) {
  const html=fs.readFileSync(path.join(path.dirname(browserPath),"index.html"),"utf8");
  const ids=[...html.matchAll(/id="([^"]+)"/g)].map((match)=>match[1]);
  const nodes = Object.fromEntries(ids.map((id) => [id, new Element(id)]));
  nodes["file-browser"].hidden = nodes["browse-button"].hidden = true;
  nodes["file-browser"].append(nodes["folder-path"], nodes["file-entries"]);
  nodes["sort-files"].value = "name";
  const savedPreferences=new Map(); if (display !== null) savedPreferences.set("sshift.localExplorerDisplay.v1",display);
  const localStorage={getItem:(key)=>savedPreferences.get(key) || null,setItem:(key,value)=>savedPreferences.set(key,value)};
  nodes["ssh-target"].value = "oci-dev";
  nodes["remote-root"].value = "/srv/project";
  const editablePaths=new Set(editableFolders ? ["","folder","다른 폴더"] : []);
  const requests = [];
  const listeners = {};
  const window = {
    addEventListener(name, handler) { (listeners[name] ||= []).push(handler); },
    dispatchEvent(event) { for (const handler of listeners[event.type] || []) handler(event); },
  };
  const modified = "1970-01-01T09:00:00+09:00";
  const rootEntries = [
    { name: "folder", kind: "directory", size: 0, modified, mtime_ms: 0, path: "folder" },
    { name: "<img src=x onerror=alert(1)>", kind: "file", size: 20, modified, mtime_ms: 0, path: null },
    { name: "2.txt", kind: "file", size: 2, modified, mtime_ms: 0, path: null },
    { name: "10.txt", kind: "file", size: 10, modified, mtime_ms: 0, path: null },
    { name: "link", kind: "symlink", size: 4, modified, mtime_ms: 0, path: null },
  ];
  let failure = null;
  let pending = null;
  let listings = null;
  const fetch = async (endpoint, options = {}) => {
    const body = typeof options.body === "string" ? JSON.parse(options.body) : null;
    requests.push({ endpoint, body, options });
    if(endpoint.startsWith("/api/files/text/")) return managementMocks.fetchText(endpoint,options);
    if(endpoint==="/api/files/permissions") {
      const failure=managementMocks.control.permissionFailure;
      if(failure)return {ok:false,status:failure.status || 403,json:async()=>failure};
      if(body.enabled) editablePaths.add(body.path); else editablePaths.delete(body.path);
      return {ok:true,status:200,json:async()=>({status:"ok",path:body.path,editable:body.enabled,editable_paths:[...editablePaths]})};
    }
    if(["/api/files/download","/api/files/download-folder"].includes(endpoint))return managementMocks.fetchDownload(options);
    if(endpoint==="/api/files/delete")return managementMocks.fetchDelete(options);
    if(["mkdir","rename","move"].some((action)=>endpoint==="/api/files/"+action)){
      if(endpoint==="/api/files/mkdir" && managementMocks.control.mkdirMode==="pending")return await new Promise((resolve)=>{managementMocks.control.resolveMkdir=resolve;});
      if(endpoint==="/api/files/mkdir" && managementMocks.control.applyMutations)rootEntries.push({name:body.name,kind:"directory",size:0,modified,mtime_ms:0,path:[body.path,body.name].filter(Boolean).join("/"),operation_path:[body.path,body.name].filter(Boolean).join("/")});
      return{ok:true,status:200,json:async()=>({status:"ok"})};
    }
    if (endpoint === "/api/ssh/token") return { ok: true, json: async () => ({ token: "token" }) };
    if (endpoint === "/api/ssh/diagnose") return { ok: true, json: async () => ({ status: "ok", root: body.root, message: "진단 완료" }) };
    if (endpoint === "/api/files/close") return { ok: true, json: async () => ({ status: "ok" }) };
    if (endpoint === "/api/files/activity") return { ok: true, json: async () => ({ status: "ok" }) };
    if (pending) return await pending;
    if (failure) return { ok: false, json: async () => failure };
    const path = body.path || "";
    return { ok: true, json: async () => ({ status: "ok", context: "a".repeat(32), root: "/srv/project",
      path, parent: path ? "" : null, editable:editablePaths.has(path),editable_paths:[...editablePaths], entries: listings ? listings(path) : path ? [] : rootEntries }) };
  };
  const document={activeElement:null,
    getElementById: (id) => {assert(nodes[id],`missing element ${id}`);return nodes[id];}, createElement: (tag) => {const node=new Element();node.ownerDocument=document;node.tagName=String(tag).toUpperCase();return node;},
    createDocumentFragment: () => new Element("", true),
    addEventListener() {},
  };
  const managementMocks=managementTests.setup(nodes,Element,document,window);
  nodes["file-browser"].replaceChildren(nodes["folder-path"],nodes["file-content"]);nodes["file-content"].append(nodes["file-entries"]);
  const context = vm.createContext({ window, document, fetch, localStorage, Intl, Date, AbortController, TextEncoder, setTimeout:managementMocks.setTimeout, clearTimeout:managementMocks.clearTimeout, Event, Blob,File:managementTests.MockFile,URL:managementMocks.URL,XMLHttpRequest:managementMocks.XMLHttpRequest,
  CustomEvent: class { constructor(type, options) { this.type = type; this.detail = options.detail; } } });
  vm.runInContext(fs.readFileSync(connectionPath,"utf8"),context);
  vm.runInContext(managementMocks.source(browserPath),context);
  vm.runInContext(fs.readFileSync(path.join(path.dirname(browserPath),"file-selection.js"),"utf8"),context);
  vm.runInContext(fs.readFileSync(path.join(path.dirname(browserPath),"connection-activity.js"),"utf8"),context);
  vm.runInContext(fs.readFileSync(browserPath,"utf8"),context);

  const control={
    get editablePaths() {return [...editablePaths];}, set editablePaths(value) {editablePaths.clear();for(const path of value)editablePaths.add(path);},
    get failure() { return failure; }, set failure(value) { failure=value; },
    get pending() { return pending; }, set pending(value) { pending=value; },
    get listings() { return listings; }, set listings(value) { listings=value; },
  };
  const ready=async()=>{await nodes["connection-form"].trigger("submit");};
  const open=async()=>{await ready();await nodes["browse-button"].trigger("click");};
  return {nodes,requests,window,rootEntries,control,ready,open,document,managementMocks,savedPreferences,reloadDisplay:(display)=>fixture(connectionPath,browserPath,false,display)};
}

async function connection(ui) {
  const {nodes,requests,window,rootEntries,control}=ui;
  assert.equal(requestCount(requests), 0, "page load must never contact SSH or request a token");
  await nodes["connection-form"].trigger("submit");
  assert.equal(nodes["browse-button"].hidden, false);
  assert.equal(requests.filter((r) => r.endpoint.startsWith("/api/files")).length, 0);
}
async function listing(ui) {
  const {nodes,requests,window,rootEntries,control}=ui;
  await ui.ready();
  await nodes["browse-button"].trigger("click");
  assert.equal(nodes["file-browser"].hidden, false);
  assert.equal(nodes["parent-folder"].disabled, true);
  assert.equal(nodes["file-entries"].children.length, 5);
  const names = () => nodes["file-entries"].children.map((row) => row.children[0].textContent || row.children[0].children[0].textContent);
  assert(names().indexOf("2.txt") < names().indexOf("10.txt"), "natural filename sorting");
  const injected = nodes["file-entries"].children.find((row) => row.children[0].textContent.startsWith("<img"));
  assert.equal(injected.children[0].children.length, 0, "filename is text, never HTML");
  assert.equal(nodes["file-entries"].querySelectorAll(".folder-link").length, 1);
  assert(nodes["file-entries"].children[0].children[3].textContent.includes("09:00:00"), "KST display");
  const count = requestCount(requests);
  nodes["sort-files"].value = "size";
  await nodes["sort-files"].trigger("change");
  await nodes["sort-direction"].trigger("click");
  assert.equal(requestCount(requests), count, "sorting is local");
  assert.equal(names()[0], "<img src=x onerror=alert(1)>");
}
async function navigation(ui) {
  const {nodes,requests,window,rootEntries,control}=ui;
  await ui.open();
  await nodes["file-entries"].querySelectorAll(".folder-link")[0].trigger("click");
  assert.equal(requests.at(-1).body.path, "folder");
  assert.equal(nodes["browser-status"].textContent, "빈 폴더입니다.");
  assert.equal(nodes["parent-folder"].disabled, false);
  await nodes["parent-folder"].trigger("click");
  assert.equal(requests.at(-1).body.path, "");
  assert.equal(nodes["parent-folder"].disabled, true);
}
async function errors(ui) {
  const {nodes,requests,window,rootEntries,control}=ui;
  await ui.open();
  control.failure = { status: "error", code: "directory_changed", message: "새로고침하세요." };
  await nodes["refresh-folder"].trigger("click");
  assert(nodes["browser-status"].textContent.includes("이전 목록"));
  assert.equal(nodes["file-entries"].children.length, 5);
  control.failure = { status: "error", code: "context_expired", message: "만료되었습니다." };
  await nodes["refresh-folder"].trigger("click");
  assert.equal(nodes["file-entries"].children.length, 0);
  assert.equal(nodes["browse-button"].hidden, false);
  for (const code of ["connection_lost", "timeout", "invalid_response", "output_limit"]) {
    control.failure = null;
    await nodes["browse-button"].trigger("click");
    assert.equal(nodes["file-entries"].children.length, 5);
    control.failure = {status:"error",code,message:"연결을 확인하세요."};
    await nodes["refresh-folder"].trigger("click");
    assert.equal(nodes["file-entries"].children.length, 0);
    assert.equal(nodes["browse-button"].hidden, false);
  }
}
async function state(ui) {
  const {nodes,requests,window,rootEntries,control}=ui;
  await ui.open();
  await nodes["close-browser"].trigger("click");
  assert.equal(requests.at(-1).endpoint, "/api/files/close");
  assert.equal(nodes["file-browser"].hidden, true);
  let resolve;
  control.pending = new Promise((done) => { resolve = done; });
  const opening = nodes["browse-button"].trigger("click");
  await new Promise(setImmediate);
  assert.equal(nodes["ssh-target"].disabled, true);
  const beforeDuplicate = requestCount(requests);
  await nodes["browse-button"].trigger("click");
  assert.equal(requestCount(requests), beforeDuplicate, "double click starts one SSH operation");
  window.dispatchEvent(new Event("sshift:reset"));
  resolve({ ok: true, json: async () => ({ context: "b".repeat(32), status: "ok", root: "/old", path: "", parent: null, entries: rootEntries }) });
  await opening;
  assert.equal(nodes["file-browser"].hidden, true, "late response cannot restore an invalidated target");
  assert.equal(nodes["file-entries"].children.length, 0);
  assert.equal(nodes["ssh-target"].disabled, false);
  assert.equal(nodes["browse-button"].hidden, true);
}

async function preferences(ui) {
  ui.nodes["sort-files"].value="size"; await ui.nodes["sort-files"].trigger("change"); await ui.nodes["sort-direction"].trigger("click");
  const raw=ui.savedPreferences.get("sshift.localExplorerDisplay.v1"); assert.deepEqual(JSON.parse(raw),{sort:"size",descending:true});
  const restored=await ui.reloadDisplay(raw); assert.equal(restored.nodes["sort-files"].value,"size"); assert(restored.nodes["sort-direction"].textContent.includes("↓"));
  assert.equal(restored.requests.length,0);
  const modified=await ui.reloadDisplay('{"sort":"modified","descending":false}'); assert.equal(modified.nodes["sort-files"].value,"modified");
  const invalid=await ui.reloadDisplay('{"sort":"bad","descending":1}'); assert.equal(invalid.nodes["sort-files"].value,"name"); assert(invalid.nodes["sort-direction"].textContent.includes("↑"));
}
const scenarios={"text-editor":managementTests.textEditor,connection,listing,navigation,errors,state,preferences,activity:managementTests.activity,management:managementTests.management,"folder-permissions":managementTests.folderPermissions,"management-flow":managementTests.managementFlow,"management-create-upload":managementTests.managementCreateUpload,"context-interactions":managementTests.contextInteractions,"file-selection":managementTests.fileSelection,"drop-upload":managementTests.dropUpload,"folder-download":managementTests.folderDownload,"multi-download":managementTests.multiDownload,"multi-delete":managementTests.multiDelete};
async function main() {
  const [connectionPath,browserPath,...options]=process.argv.slice(2);
  assert(options.length===0 || (options.length===2 && options[0]==="--scenario"),"expected --scenario <name>");
  const selected=options[1] || "all";
  assert(selected==="all" || Object.hasOwn(scenarios,selected),`unknown scenario ${selected}`);
  for(const name of selected==="all"?Object.keys(scenarios):[selected]) {
    try {
      await scenarios[name](await fixture(connectionPath,browserPath,["management-flow","multi-delete"].includes(name)));
      console.log(`Local UI passed: ${name}`);
    } catch(error) {
      console.error(`Local UI failed: ${name}`);
      throw error;
    }
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
