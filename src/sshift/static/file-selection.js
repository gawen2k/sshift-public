"use strict";

(() => {
  function create(config) {
    let entries=[], chosen=new Set(), primary=null, anchor=null, area=null, gesture=null;
    let ignoreClickUntil=0;
    const ignoredClicks=new WeakSet();
    const available=()=>!config.isBusy();
    const keyOf=(entry)=>entry?.name;
    const getEntries=()=>entries.filter((entry)=>chosen.has(entry.name));
    const getSelection=()=>entries.find((entry)=>entry.name === primary) || null;
    const notify=()=>config.onChange(getEntries(),getSelection());
    const nodes=()=>Array.from(config.getNodes()).filter((node)=>node.dataset?.entry !== undefined);

    function cancel() {
      if (!gesture) return;
      const previous=gesture;
      gesture=null;
      previous.box?.remove();
      if (previous.frame !== null && typeof window.cancelAnimationFrame === "function") window.cancelAnimationFrame(previous.frame);
      try { if (area.hasPointerCapture?.(previous.id)) area.releasePointerCapture(previous.id); } catch { /* Capture can already be lost. */ }
      chosen=new Set(previous.chosen); primary=previous.primary; anchor=previous.anchor;
      notify();
    }
    function setEntries(items) {
      cancel();
      entries=items.slice();
      const present=new Set(entries.map(keyOf));
      chosen=new Set([...chosen].filter((name)=>present.has(name)));
      if (!chosen.has(primary)) primary=getEntries().at(-1)?.name ?? null;
      if (!present.has(anchor)) anchor=primary;
      notify();
    }
    function clear() {
      cancel(); chosen.clear(); primary=null; anchor=null; ignoreClickUntil=0; notify();
    }
    function select(entry, options={}) {
      if (!available() || !entries.some((item)=>item.name === keyOf(entry))) return;
      const name=entry.name, additive=options.ctrlKey || options.metaKey;
      if (options.context) {
        if (!chosen.has(name)) chosen=new Set([name]);
        primary=name; anchor=name;
      } else if (options.shiftKey && anchor !== null) {
        const start=entries.findIndex((item)=>item.name === anchor), end=entries.findIndex((item)=>item.name === name);
        const range=entries.slice(Math.min(start,end),Math.max(start,end)+1).map(keyOf);
        chosen=new Set(additive ? [...chosen,...range] : range); primary=name;
      } else if (additive) {
        if (chosen.has(name)) chosen.delete(name); else chosen.add(name);
        primary=chosen.has(name) ? name : getEntries().at(-1)?.name ?? null; anchor=name;
      } else { chosen=new Set([name]); primary=name; anchor=name; }
      notify();
    }
    function allowClick(event) {
      if (ignoredClicks.has(event)) return false;
      if (ignoreClickUntil && Date.now() <= ignoreClickUntil && event.detail !== 0) {
        ignoredClicks.add(event); event.preventDefault(); return false;
      }
      if (Date.now() > ignoreClickUntil) ignoreClickUntil=0;
      return true;
    }
    function click(event, entry) { if (allowClick(event)) select(entry,event); }
    function editable(target) {
      for (let node=target; node && node !== area; node=node.parentElement) {
        if (["INPUT","TEXTAREA","SELECT"].includes(node.tagName) || node.isContentEditable) return true;
      }
      return false;
    }
    function key(event, entry) {
      if (event.defaultPrevented || !available() || editable(event.target)) return;
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "a") {
        event.preventDefault(); chosen=new Set(entries.map(keyOf)); primary=primary ?? entries[0]?.name ?? null; anchor=anchor ?? primary; notify();
      } else if (entry && event.key === " ") { event.preventDefault(); select(entry,event); }
      else if (event.key === "Escape" && gesture) { event.preventDefault(); cancel(); }
    }
    function isBlank(target) {
      for (let node=target; node && node !== area; node=node.parentElement) {
        if (node.dataset?.entry !== undefined || ["BUTTON","INPUT","SELECT","TEXTAREA","A","TH"].includes(node.tagName) || node.isContentEditable) return false;
      }
      return true;
    }
    function bounds() {
      const g=gesture;
      const x=g.x-g.scrolls.reduce((sum,[node,left])=>sum+(node.scrollLeft-left),0);
      const y=g.y-g.scrolls.reduce((sum,[node,,top])=>sum+(node.scrollTop-top),0);
      return {left:Math.min(x,g.clientX),right:Math.max(x,g.clientX),top:Math.min(y,g.clientY),bottom:Math.max(y,g.clientY)};
    }
    function update() {
      if (!gesture || !gesture.started) return;
      if (!available()) { cancel(); return; }
      const g=gesture, rect=bounds(), clip=area.getBoundingClientRect();
      const left=Math.max(clip.left,Math.min(clip.right,rect.left)), right=Math.max(left,Math.min(clip.right,rect.right));
      const top=Math.max(clip.top,Math.min(clip.bottom,rect.top)), bottom=Math.max(top,Math.min(clip.bottom,rect.bottom));
      Object.assign(g.box.style,{left:`${left}px`,top:`${top}px`,width:`${right-left}px`,height:`${bottom-top}px`});
      const hit=new Set(nodes().filter((node)=>{
        const r=node.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.left < rect.right && r.right > rect.left && r.top < rect.bottom && r.bottom > rect.top;
      }).map((node)=>node.dataset.entry));
      const next=g.toggle ? new Set([...g.chosen].filter((name)=>!hit.has(name)).concat([...hit].filter((name)=>!g.chosen.has(name))))
        : g.extend ? new Set([...g.chosen,...hit]) : hit;
      const nextPrimary=next.has(g.primary) ? g.primary : entries.filter((entry)=>next.has(entry.name)).at(-1)?.name ?? null;
      const changed=primary !== nextPrimary || chosen.size !== next.size || [...next].some((name)=>!chosen.has(name));
      chosen=next; primary=nextPrimary; anchor=primary;
      if (changed) notify();
    }
    function autoScroll() {
      if (!gesture || !gesture.started || typeof window.requestAnimationFrame !== "function") return;
      if (!available()) { cancel(); return; }
      const g=gesture;
      for (const [node] of g.scrolls) {
        const r=node === document.scrollingElement ? {left:0,top:0,right:window.innerWidth,bottom:window.innerHeight} : node.getBoundingClientRect(), margin=24;
        if (g.clientY >= r.top && g.clientY <= r.bottom && node.scrollWidth > node.clientWidth) {
          if (g.clientX < r.left+margin) node.scrollLeft-=10;
          else if (g.clientX > r.right-margin) node.scrollLeft+=10;
        }
        if (g.clientX >= r.left && g.clientX <= r.right && node.scrollHeight > node.clientHeight) {
          if (g.clientY < r.top+margin) node.scrollTop-=10;
          else if (g.clientY > r.bottom-margin) node.scrollTop+=10;
        }
      }
      update();
      if (gesture === g) g.frame=window.requestAnimationFrame(autoScroll);
    }
    function finish(event) {
      if (!gesture || event.pointerId !== gesture.id) return;
      if (!available()) { cancel(); return; }
      const g=gesture;
      if (g.started) { g.clientX=event.clientX; g.clientY=event.clientY; update(); event.preventDefault(); ignoreClickUntil=Date.now()+700; }
      else if (!g.toggle && !g.extend) { chosen.clear(); primary=null; anchor=null; notify(); }
      gesture=null; g.box?.remove();
      if (g.frame !== null && typeof window.cancelAnimationFrame === "function") window.cancelAnimationFrame(g.frame);
      try { if (area.hasPointerCapture?.(g.id)) area.releasePointerCapture(g.id); } catch { /* Pointer capture ended with the gesture. */ }
    }
    function bindArea(node) {
      area=node;
      area.addEventListener("keydown",(event)=>key(event));
      area.addEventListener("pointerdown",(event)=>{
        if (event.button === 0 && event.isPrimary !== false) ignoreClickUntil=0;
        if (!available() || event.button !== 0 || event.isPrimary === false || event.pointerType !== "mouse" || !isBlank(event.target)) return;
        cancel();
        gesture={id:event.pointerId,x:event.clientX,y:event.clientY,clientX:event.clientX,clientY:event.clientY,
          chosen:new Set(chosen),primary,anchor,toggle:event.ctrlKey || event.metaKey,extend:event.shiftKey,started:false,box:null,frame:null,
          scrolls:Array.from(new Set(config.getScrollContainers())).map((scroller)=>[scroller,scroller.scrollLeft || 0,scroller.scrollTop || 0])};
        area.focus({preventScroll:true});
        try { area.setPointerCapture(event.pointerId); } catch { cancel(); }
      });
      area.addEventListener("pointermove",(event)=>{
        if (!gesture || event.pointerId !== gesture.id) return;
        if (!available() || event.buttons === 0) { cancel(); return; }
        gesture.clientX=event.clientX; gesture.clientY=event.clientY;
        if (!gesture.started && Math.hypot(event.clientX-gesture.x,event.clientY-gesture.y) >= 5) {
          gesture.started=true; gesture.box=document.createElement("div"); gesture.box.className="file-selection-box";
          gesture.box.setAttribute("aria-hidden","true"); document.body.append(gesture.box);
          autoScroll();
        }
        if (gesture.started) { event.preventDefault(); update(); }
      });
      area.addEventListener("pointerup",finish);
      area.addEventListener("pointercancel",(event)=>{if (gesture?.id === event.pointerId) cancel();});
      area.addEventListener("lostpointercapture",(event)=>{if (gesture?.id === event.pointerId) cancel();});
      area.addEventListener("scroll",update,true);
      area.addEventListener("click",(event)=>{if (isBlank(event.target)) allowClick(event);});
      window.addEventListener("scroll",update,true);
      window.addEventListener("blur",cancel);
      window.addEventListener("resize",cancel);
    }
    return {setEntries,clear,getSelection,getEntries,has:(name)=>chosen.has(name),select,click,key,bindArea,allowClick,cancel};
  }
  window.SSHIFTSelection={create};
})();
