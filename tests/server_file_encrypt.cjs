"use strict";
const fs = require("node:fs"), vm = require("node:vm"), {webcrypto} = require("node:crypto");
const context = vm.createContext({window:{}, crypto:webcrypto, TextEncoder, btoa});
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
let input="";
process.stdin.setEncoding("utf8");
process.stdin.on("data", chunk=>input+=chunk);
process.stdin.on("end", async()=>{
  const {data,password}=JSON.parse(input);
  process.stdout.write(JSON.stringify(await context.window.SSHIFTServerFile.encrypt(data,password)));
});
