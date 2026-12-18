"use strict";

(() => {
  const PREFIX="sshift.folderTree.v2:", LEGACY_PREFIX="sshift.folderTree.v1:";
  const MAX_PATHS=8192, MAX_LEVELS=512, MAX_JSON=600*1024;
  const HASH=/^[0-9a-f]{64}$/;

  async function digest(value) {
    const subtle=window.crypto?.subtle;
    if (!subtle || typeof TextEncoder !== "function") throw new Error("Hashing unavailable");
    const bytes=await subtle.digest("SHA-256",new TextEncoder().encode(value));
    return Array.from(new Uint8Array(bytes),(byte)=>byte.toString(16).padStart(2,"0")).join("");
  }
  function pathsSnapshot(paths) {
    const result=new Set();
    try {
      if (!paths || typeof paths === "string" || typeof paths[Symbol.iterator] !== "function") return null;
      for (const path of paths) {
        if (typeof path !== "string" || path.length > 1024) return null;
        result.add(path);
      }
    } catch { return null; }
    return result;
  }
  function selectionPrefixes(path) {
    if (typeof path !== "string" || path.length > 1024) return null;
    if (!path) return [];
    let bytes=0;
    for (const char of path) {
      const code=char.codePointAt(0);
      bytes+=code < 0x80 ? 1 : code < 0x800 ? 2 : code < 0x10000 ? 3 : 4;
    }
    if (bytes > 1024) return null;
    const parts=path.split("/");
    if (parts.length > MAX_LEVELS || parts.some((part)=>!part || part === "." || part === "..")) return null;
    let prefix="";
    return parts.map((part)=>{prefix=prefix ? `${prefix}/${part}` : part; return prefix;});
  }
  function readStored(key, legacy=false) {
    const raw=window.localStorage.getItem(key);
    const invalid={present:raw !== null,expanded:null,selected:null};
    if (raw === null || typeof raw !== "string" || raw.length > MAX_JSON) return invalid;
    try {
      const saved=JSON.parse(raw);
      if (!saved || typeof saved !== "object" || Array.isArray(saved) || !Array.isArray(saved.expanded)) return invalid;
      const allowed=legacy ? ["expanded"] : ["expanded","selected"];
      if (Object.keys(saved).some((key)=>!allowed.includes(key))) return invalid;
      if (saved.expanded.length > MAX_PATHS || saved.expanded.some((hash)=>typeof hash !== "string" || !HASH.test(hash))) return invalid;
      let selected=null;
      if (Object.hasOwn(saved,"selected")) {
        if (!Array.isArray(saved.selected) || saved.selected.length > MAX_LEVELS
          || saved.selected.some((hash)=>typeof hash !== "string" || !HASH.test(hash))) return invalid;
        selected=saved.selected.slice();
      }
      return {present:true,expanded:new Set(saved.expanded),selected};
    } catch { return invalid; }
  }

  function create() {
    const snapshots=new Map();
    let current=null, generation=0;

    // Raw scope and paths remain in page memory. Disk contains only SHA-256
    // hashes: scope JSON for the key, [scope JSON, relative path] for each node.
    // Selection stores those same hashes for every cumulative path prefix.
    async function initialize(state) {
      if (typeof state.scope !== "string" || state.scope.length > 8192) return;
      try {
        const [scopeHash,rootHash]=await Promise.all([digest(state.scope),digest(JSON.stringify([state.scope,""]))]);
        state.key=PREFIX+scopeHash; state.hashing=true;
        state.pathHashes.set("",rootHash);
        let stored=null;
        try {
          stored=readStored(state.key);
          if (!stored.present) stored=readStored(LEGACY_PREFIX+scopeHash,true);
        }
        catch { state.storage=false; }
        state.hashes=stored?.expanded ?? new Set([rootHash]);
        state.expanded=state.hashes.has(rootHash) ? new Set([""]) : new Set();
        if (stored?.selected !== null && stored?.selected !== undefined) {
          state.selected={paths:null,hashes:stored.selected};
        }
      } catch { /* Keep the default tree and page-memory fallback. */ }
    }
    function enqueue(state, operation) {
      const result=state.queue.then(operation);
      state.queue=result.then(()=>undefined,()=>undefined);
      return result;
    }
    async function hashPaths(state, paths) {
      if (!state.hashing) return null;
      try {
        return await Promise.all([...paths].map(async (path)=>{
          if (!state.pathHashes.has(path)) {
            state.pathHashes.set(path,digest(JSON.stringify([state.scope,path])));
          }
          return [path,await state.pathHashes.get(path)];
        }));
      } catch {
        state.hashing=false;
        return null;
      }
    }
    async function open(scope) {
      const version=++generation;
      current=null;
      let serialized;
      try { serialized=JSON.stringify(scope); } catch { /* Use memory only for an unserializable scope. */ }
      const identity=typeof serialized === "string" ? serialized : scope;
      let state=snapshots.get(identity);
      if (!state) {
        state={scope:serialized,key:null,hashing:false,storage:true,hashes:new Set(),selected:null,
          expanded:new Set([""]),pathHashes:new Map(),queue:Promise.resolve()};
        snapshots.set(identity,state);
        state.ready=initialize(state);
      }
      await state.ready;
      await state.queue;
      if (generation === version) current=state;
    }
    async function restore(paths) {
      const state=current, snapshot=pathsSnapshot(paths);
      if (!state || !snapshot) return new Set();
      return enqueue(state,async ()=>{
        const hashes=await hashPaths(state,snapshot);
        if (hashes) {
          for (const [path,hash] of hashes) {
            if (state.hashes.has(hash)) state.expanded.add(path);
            else state.expanded.delete(path);
          }
        }
        return new Set([...snapshot].filter((path)=>state.expanded.has(path)));
      });
    }
    async function select(path) {
      const state=current, prefixes=selectionPrefixes(path);
      if (!state || !prefixes) return;
      return enqueue(state,async ()=>{
        const hashes=await hashPaths(state,prefixes);
        state.selected={paths:prefixes,hashes:hashes ? hashes.map(([,hash])=>hash) : null};
      });
    }
    async function selection() {
      const state=current;
      if (!state) return null;
      return enqueue(state,()=>{
        if (!state.selected) return null;
        const paths=state.selected.paths?.slice() ?? null;
        const selected=state.selected.hashes?.slice() ?? null;
        const depth=paths?.length ?? selected?.length ?? 0;
        return {depth,async match(candidates, level) {
          if (!Number.isInteger(level) || level < 0 || level >= depth) return null;
          const snapshot=pathsSnapshot(candidates);
          if (!snapshot) return null;
          if (paths) return snapshot.has(paths[level]) ? paths[level] : null;
          const hashes=await hashPaths(state,snapshot);
          return hashes?.find(([,hash])=>hash === selected[level])?.[0] ?? null;
        }};
      });
    }
    async function save(expanded, knownPaths) {
      // Capture both caller-owned sets and the scope before hashing yields.
      // A late save after reset/open can update only its original scope.
      const state=current, desired=pathsSnapshot(expanded), known=pathsSnapshot(knownPaths);
      if (!state || !desired || !known) return;
      return enqueue(state,async ()=>{
        for (const path of known) state.expanded.delete(path);
        for (const path of desired) state.expanded.add(path);
        const hashes=await hashPaths(state,new Set([...known,...desired]));
        if (!hashes) return;
        for (const [path,hash] of hashes) {
          if (desired.has(path)) state.hashes.add(hash);
          else state.hashes.delete(hash);
        }
        // Unseen descendant hashes remain until their paths are rediscovered.
        if (!state.storage || state.hashes.size > MAX_PATHS) return;
        try {
          const saved={expanded:[...state.hashes]};
          if (state.selected?.hashes) saved.selected=state.selected.hashes.slice();
          window.localStorage.setItem(state.key,JSON.stringify(saved));
        } catch { state.storage=false; }
      });
    }
    function reset() { generation++; current=null; }
    return {open,restore,save,select,selection,reset};
  }
  window.SSHIFTFolderTreeState={create};
})();
