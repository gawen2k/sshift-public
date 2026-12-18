"use strict";
const assert=require("node:assert/strict"), fs=require("node:fs"), vm=require("node:vm");
const events=new Map(), timers=new Set(), sent=[], errors=[];
let now=1000, key=null, deferred=null;
const document={visibilityState:"visible",addEventListener(type,handler){events.set(type,handler);}};
const window={};
const tick=async()=>{for(let i=0;i<10;i++)await new Promise(setImmediate);};
const advance=async(duration)=>{now+=duration;for(const timer of [...timers])if(timer.due<=now){timers.delete(timer);timer.callback();}await tick();};
const context=vm.createContext({window,document,Date:{now:()=>now},AbortController,
  setTimeout:(callback,delay)=>{const timer={callback,due:now+delay};timers.add(timer);return timer;},clearTimeout:(timer)=>timers.delete(timer)});
vm.runInContext(fs.readFileSync(process.argv[2],"utf8"),context);
const activity=window.SSHIFTActivity.create({getContext:()=>key,send:async(context,signal)=>{sent.push({context,signal});if(deferred)await deferred;},onError:(error)=>errors.push(error)});
async function main() {
  events.get("input")(); await tick(); assert.equal(sent.length,0);
  key="first"; events.get("pointerdown")(); await tick(); assert.equal(sent.length,1);
  await advance(10000); events.get("keydown")(); await tick(); assert.equal(sent.length,1);
  await advance(34999); assert.equal(sent.length,1); await advance(1); assert.equal(sent.length,2);
  await advance(600000); assert.equal(sent.length,2,"there is no renewal loop while idle");
  document.visibilityState="hidden"; events.get("scroll")(); await tick(); assert.equal(sent.length,2);
  document.visibilityState="visible"; events.get("input")(); await tick(); assert.equal(sent.length,3);
  events.get("keydown")(); document.visibilityState="hidden"; events.get("visibilitychange")(); await advance(45000); assert.equal(sent.length,3,"hidden tabs discard deferred actions");
  document.visibilityState="visible";
  let reject; deferred=new Promise((resolve,fail)=>{reject=fail;}); events.get("pointerdown")(); await tick(); assert.equal(sent.length,4);
  key="second"; activity.reset(); assert(sent.at(-1).signal.aborted); reject(new Error("late expired response")); await tick(); assert.equal(errors.length,0,"late responses cannot invalidate a new context");
  deferred=null; events.get("input")(); await tick(); assert.equal(sent.at(-1).context,"second");
  activity.reset(); key=null; await advance(600000); assert.equal(sent.length,5); assert.equal(timers.size,0);
  console.log("Activity renewal passed: throttling, visibility, idle, reset and stale responses");
}
main().catch((error)=>{console.error(error);process.exitCode=1;});
