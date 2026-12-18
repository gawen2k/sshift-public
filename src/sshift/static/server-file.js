"use strict";
(() => {
  const encoder = new TextEncoder();
  const base64 = (bytes) => btoa(String.fromCharCode(...bytes));
  async function encrypt(data, password) {
    const salt = crypto.getRandomValues(new Uint8Array(16));
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const material = await crypto.subtle.importKey("raw", encoder.encode(password), "PBKDF2", false, ["deriveKey"]);
    const key = await crypto.subtle.deriveKey({name:"PBKDF2", hash:"SHA-256", salt, iterations:600000},
      material, {name:"AES-GCM", length:256}, false, ["encrypt"]);
    const plain = encoder.encode(JSON.stringify(data));
    try {
      const ciphertext = await crypto.subtle.encrypt({name:"AES-GCM", iv,
        additionalData:encoder.encode("SSHIFT-SERVER-V1"), tagLength:128}, key, plain);
      return {format:"sshift-server", version:1, kdf:"pbkdf2-sha256", iterations:600000,
        salt:base64(salt), iv:base64(iv), ciphertext:base64(new Uint8Array(ciphertext))};
    } finally { plain.fill(0); }
  }
  async function save(data, password, confirmation) {
    if ([...password].length < 8 || [...password].length > 1024) throw new Error("파일 열기 암호는 8~1024자로 입력하세요.");
    if (password !== confirmation) throw new Error("파일 열기 암호 확인이 일치하지 않습니다.");
    if (!data.private_key.trim()) throw new Error("로컬 파일에 저장할 SSH 개인 키를 입력하세요.");
    // Pick before the asynchronous KDF so the browser still has user activation.
    const filename = `${data.name.replace(/[^\p{L}\p{N}_-]/gu,"_").slice(0,80) || "server"}.sshift`;
    const handle = typeof window.showSaveFilePicker === "function"
      ? await window.showSaveFilePicker({suggestedName:filename, types:[{description:"SSHIFT 서버 설정", accept:{"application/json":[".sshift"]}}]}) : null;
    const envelope = await encrypt(data, password);
    const content = JSON.stringify(envelope, null, 2);
    if (handle) {
      const writer = await handle.createWritable();
      try { await writer.write(content); await writer.close(); }
      catch (error) { await writer.abort().catch(()=>{}); throw error; }
      return "원하는 위치에 암호화 서버 파일을 저장했습니다.";
    }
    const url = URL.createObjectURL(new Blob([content], {type:"application/json"}));
    const link = document.createElement("a"); link.href=url; link.download=filename;
    document.body.append(link); link.click(); link.remove();
    setTimeout(()=>URL.revokeObjectURL(url), 10000);
    return "암호화 파일 다운로드를 요청했습니다. 저장 위치는 브라우저 다운로드 설정을 따릅니다. 원하는 위치를 고르려면 ‘다운로드 전에 저장 위치 확인’을 켜세요.";
  }
  window.SSHIFTServerFile = {save, encrypt};
})();
