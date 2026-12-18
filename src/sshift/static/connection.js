"use strict";

(() => {
  const L = (en, ko) => (typeof window !== "undefined" && window.SSHIFTI18n) ? window.SSHIFTI18n.tr(en, ko) : ko;
  const form = document.getElementById("connection-form");
  const target = document.getElementById("ssh-target");
  const root = document.getElementById("remote-root");
  const button = document.getElementById("diagnose-button");
  const result = document.getElementById("diagnostic-result");
  const message = document.getElementById("diagnostic-message");
  const validatedRoot = document.getElementById("validated-root");
  const serverStatus = document.getElementById("server-status");
  const serverDetail = document.getElementById("server-detail");
  let busy = false;

  function showResult(state, text, path = "") {
    result.hidden = false;
    result.dataset.state = state;
    message.textContent = text;
    validatedRoot.textContent = path;
    validatedRoot.hidden = !path;
  }

  function resetResult() {
    if (busy) return;
    window.dispatchEvent(new Event("sshift:reset"));
    result.hidden = true;
    validatedRoot.textContent = "";
    validatedRoot.hidden = true;
    serverStatus.textContent = L("No server checked", "진단한 서버 없음");
    serverDetail.textContent = L("Enter an SSH target", "SSH 대상을 입력하세요");
  }

  target.addEventListener("input", resetResult);
  root.addEventListener("input", resetResult);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    window.dispatchEvent(new Event("sshift:reset"));
    busy = true;
    for (const field of [target, root, button]) field.disabled = true;
    form.setAttribute("aria-busy", "true");
    button.textContent = L("Checking…", "진단 중…");
    serverStatus.textContent = L("Checking connection", "연결 진단 중");
    serverDetail.textContent = L("Please wait", "잠시 기다려 주세요");
    showResult("pending", L("Checking SSH authentication and remote folder access.", "SSH 인증과 원격 폴더 접근을 확인하고 있습니다."));
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 30000);
    try {
      const tokenResponse = await fetch("/api/ssh/token", {
        headers: { "X-SSHIFT-Request": "1" },
        cache: "no-store",
        signal: controller.signal,
      });
      if (!tokenResponse.ok) throw new Error("token");
      const { token } = await tokenResponse.json();
      const response = await fetch("/api/ssh/diagnose", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-SSHIFT-Token": token },
        body: JSON.stringify({ target: target.value.trim(), root: root.value }),
        cache: "no-store",
        signal: controller.signal,
      });
      const data = await response.json();
      if (response.ok && data.status === "ok") {
        showResult("success", data.message, data.root);
        serverStatus.textContent = L("Verified", "진단 완료");
        serverDetail.textContent = L("SSH & remote folder verified", "SSH와 원격 폴더 확인");
        window.dispatchEvent(new CustomEvent("sshift:validated", {
          detail: { target: target.value.trim(), root: data.root },
        }));
      } else {
        showResult("error", data.message || L("Connection check failed. Please try again.", "연결 진단에 실패했습니다. 다시 시도하세요."));
        serverStatus.textContent = L("Check failed", "진단 실패");
        serverDetail.textContent = L("Check target and SSH config", "입력과 SSH 설정을 확인하세요");
      }
    } catch (error) {
      showResult("error", error.name === "AbortError"
        ? L("Request timed out. Please try again shortly.", "응답 시간이 초과되었습니다. 잠시 후 다시 시도하세요.")
        : L("Could not reach the local app. Refresh the page and try again.", "로컬 앱 응답을 확인할 수 없습니다. 화면을 새로고침한 뒤 다시 시도하세요."));
      serverStatus.textContent = L("Not verified", "진단 미완료");
      serverDetail.textContent = L("Check local app status", "로컬 앱 상태를 확인하세요");
    } finally {
      clearTimeout(timer);
      busy = false;
      for (const field of [target, root, button]) field.disabled = false;
      form.removeAttribute("aria-busy");
      button.textContent = L("Check Connection", "연결 진단");
    }
  });
  // Enable only after the handler is installed; there is no automatic SSH request.
  button.disabled = false;
})();
