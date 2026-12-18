"use strict";
(() => {
  const INTERVAL = 45000;
  window.SSHIFTActivity = {create(config) {
    let context=null, lastSent=-Infinity, pending=false, timer=null, flight=null;
    const visible=()=>document.visibilityState !== "hidden";
    function reset() {
      clearTimeout(timer); timer=null; pending=false; context=null; lastSent=-Infinity;
      flight?.controller.abort();
    }
    function flush() {
      clearTimeout(timer); timer=null;
      if (!pending || !visible() || context !== config.getContext()) { pending=false; return; }
      if (flight) return;
      const delay=INTERVAL-(Date.now()-lastSent);
      if (delay > 0) { timer=setTimeout(flush,delay); return; }
      pending=false; lastSent=Date.now();
      const current={context,controller:new AbortController()}; flight=current;
      const timeout=setTimeout(()=>current.controller.abort(),10000);
      Promise.resolve().then(()=>{if (!current.controller.signal.aborted) return config.send(current.context,current.controller.signal);}).catch((error)=>{
        if (!current.controller.signal.aborted && config.getContext() === current.context) config.onError(error);
      }).finally(()=>{
        clearTimeout(timeout); if (flight === current) flight=null;
        if (pending) flush();
      });
    }
    function record() {
      const key=config.getContext();
      if (!key || !visible()) return;
      if (context !== key) { reset(); context=key; }
      pending=true; flush();
    }
    for (const event of ["pointerdown","keydown","input","scroll"]) document.addEventListener(event,record,{capture:true,passive:true});
    document.addEventListener("visibilitychange",()=>{if (!visible()) {clearTimeout(timer);timer=null;pending=false;}});
    return {reset};
  }};
})();
