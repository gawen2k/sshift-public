"use strict";

(() => {
  const L = (en, ko) => (typeof window !== "undefined" && window.SSHIFTI18n) ? window.SSHIFTI18n.tr(en, ko) : ko;

  function formatBytes(value) {
    if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "—";
    const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
    let size = value, index = 0;
    while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
    const shown = index === 0 || size >= 10 ? size.toFixed(index === 0 ? 0 : 0) : size.toFixed(1);
    const text = index === 0 ? String(Math.round(size)) : shown;
    return `${text} ${units[index]}`;
  }

  function formatRate(value) {
    return value === null || value === undefined ? "—" : `${formatBytes(value)}/s`;
  }

  function percentText(value) {
    return typeof value === "number" && Number.isFinite(value) ? `${value.toFixed(1)}%` : L("Not measured", "측정 안 됨");
  }

  function uptimeText(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "—";
    const whole = Math.floor(seconds);
    const days = Math.floor(whole / 86400);
    const hours = Math.floor((whole % 86400) / 3600);
    const minutes = Math.floor((whole % 3600) / 60);
    if (days > 0) return L(`${days}d ${hours}h`, `${days}일 ${hours}시간`);
    if (hours > 0) return L(`${hours}h ${minutes}m`, `${hours}시간 ${minutes}분`);
    return L(`${minutes}m`, `${minutes}분`);
  }

  function filesystemName(path) {
    if (typeof path !== "string" || path === "") return L("Root", "루트");
    const parts = path.split("/").filter(Boolean);
    return parts.length ? parts[parts.length - 1] : L("Root", "루트");
  }

  function summary(snapshot, filesystems, partial) {
    const cpu = snapshot && snapshot.cpu ? snapshot.cpu : {};
    const memory = snapshot && snapshot.memory ? snapshot.memory : {};
    const load = snapshot && snapshot.load ? snapshot.load : {};
    const used = memory.used, total = memory.total;
    const memoryPercent = typeof used === "number" && typeof total === "number" && total > 0
      ? Math.round((used / total) * 100) : null;
    const loadText = ["m1", "m5", "m15"].map((key) => (
      typeof load[key] === "number" && Number.isFinite(load[key]) ? load[key].toFixed(2) : "—"
    )).join(" / ");
    const network = Array.isArray(snapshot && snapshot.network) ? snapshot.network.map((item) => ({
      name: typeof item.name === "string" ? item.name : "—",
      down: formatRate(item.rx_bps),
      up: formatRate(item.tx_bps),
    })) : [];
    const disks = Array.isArray(snapshot && snapshot.disks) ? snapshot.disks.map((item) => ({
      name: typeof item.name === "string" ? item.name : "—",
      read: formatRate(item.read_bps),
      write: formatRate(item.write_bps),
    })) : [];
    const volumes = Array.isArray(filesystems) ? filesystems.map((item) => {
      const name = filesystemName(item && item.path);
      if (!item || item.status !== "ok" || typeof item.total !== "number" || typeof item.used !== "number" || item.total <= 0) {
        return {name, text: L("Capacity unavailable", "용량을 확인하지 못했습니다"), percent: null};
      }
      const percent = Math.round((item.used / item.total) * 100);
      return {name, text: `${formatBytes(item.used)} / ${formatBytes(item.total)} · ${percent}%`, percent};
    }) : [];
    const interval = snapshot && typeof snapshot.interval_ms === "number"
      ? L(`Sample interval ${(snapshot.interval_ms / 1000).toFixed(1)}s`, `비교 간격 ${(snapshot.interval_ms / 1000).toFixed(1)}초`)
      : L("Rates unavailable", "속도를 계산하지 못했습니다");
    return {
      cpu: percentText(cpu.percent),
      iowait: L(`I/O wait ${percentText(cpu.iowait_percent)}`, `I/O 대기 ${percentText(cpu.iowait_percent)}`),
      cores: snapshot && typeof snapshot.cores === "number" ? L(`${snapshot.cores} cores`, `코어 ${snapshot.cores}`) : L("Cores —", "코어 —"),
      load: loadText,
      memory: typeof used === "number" && typeof total === "number"
        ? `${formatBytes(used)} / ${formatBytes(total)}` : "—",
      memoryPercent,
      swap: typeof memory.swap_used === "number" && typeof memory.swap_total === "number"
        ? `${formatBytes(memory.swap_used)} / ${formatBytes(memory.swap_total)}` : "—",
      uptime: uptimeText(snapshot && snapshot.uptime_seconds),
      interval,
      network, disks, filesystems: volumes,
      partial: partial === true,
    };
  }

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function row(name, value) {
    const node = element("div", "metrics-row");
    node.append(element("span", "metrics-name", name), element("span", "metrics-value", value));
    return node;
  }

  function meter(percent) {
    const track = element("div", "metrics-meter");
    const bar = element("div", "metrics-meter-bar");
    const width = typeof percent === "number" ? Math.max(0, Math.min(100, percent)) : 0;
    bar.style.width = `${width}%`;
    track.append(bar);
    return track;
  }

  function section(title, nodes) {
    const node = element("section", "metrics-section");
    node.append(element("h3", "", title));
    nodes.forEach((child) => node.append(child));
    return node;
  }

  function render(grid, model) {
    const cpu = element("div", "metrics-gauge");
    cpu.append(element("p", "metrics-kicker", "CPU"), element("p", "metrics-figure", model.cpu),
      element("p", "metrics-note", `${model.iowait} · ${model.cores}`), element("p", "metrics-note", model.load));
    const memory = element("div", "metrics-gauge");
    memory.append(element("p", "metrics-kicker", L("Memory", "메모리")), element("p", "metrics-figure", model.memory),
      meter(model.memoryPercent), element("p", "metrics-note", L(`Swap ${model.swap}`, `스왑 ${model.swap}`)),
      element("p", "metrics-note", L(`Uptime ${model.uptime}`, `가동 ${model.uptime}`)));
    const gauges = element("div", "metrics-gauges");
    gauges.append(cpu, memory);
    const network = model.network.length
      ? model.network.map((item) => row(item.name, `↓ ${item.down}  ↑ ${item.up}`))
      : [element("p", "metrics-note", L("No network interfaces to display.", "표시할 네트워크 인터페이스가 없습니다."))];
    const disks = model.disks.length
      ? model.disks.map((item) => row(item.name, L(`Read ${item.read} · Write ${item.write}`, `읽기 ${item.read} · 쓰기 ${item.write}`)))
      : [element("p", "metrics-note", L("No block disk I/O counters found.", "전체 디스크 입출력을 찾지 못했습니다."))];
    const volumes = model.filesystems.length
      ? model.filesystems.map((item) => {
        const node = element("div", "metrics-volume");
        node.append(row(item.name, item.text));
        if (item.percent !== null) node.append(meter(item.percent));
        return node;
      })
      : [element("p", "metrics-note", L("Filesystem usage not loaded yet.", "파일시스템 용량을 아직 불러오지 않았습니다."))];
    if (model.partial) volumes.push(element("p", "metrics-note", L("Some filesystems were omitted.", "일부 파일시스템은 빠졌습니다.")));
    grid.replaceChildren(gauges, section(L("Network", "네트워크"), network), section(L("Disk", "디스크"), disks),
      section(L("Filesystems", "파일시스템"), volumes), element("p", "metrics-note", model.interval));
  }

  function lost(error) {
    return error && (error.status === 410 || error.code === "context_expired" || error.code === "connection_lost");
  }

  function messageFor(error) {
    const soft = {
      timeout: "리소스 측정 시간이 초과되었습니다. 잠시 후 다시 시도하세요.",
      invalid_response: "리소스 응답을 확인하지 못했습니다. 파일 탐색은 유지됩니다.",
      output_limit: "리소스 응답이 제한을 초과했습니다. 파일 탐색은 유지됩니다.",
      ssh_failed: "리소스 측정에 실패했습니다. 파일 탐색은 유지됩니다.",
      authentication: "SSH 인증에 실패해 리소스를 측정하지 못했습니다.",
      unreachable: "서버에 연결하지 못해 리소스를 측정하지 못했습니다.",
      host_key: "호스트 키를 검증하지 못해 리소스를 측정하지 못했습니다.",
    };
    if (error && typeof soft[error.code] === "string") return soft[error.code];
    return error && typeof error.message === "string" && error.message
      ? error.message : "리소스를 측정하지 못했습니다.";
  }

  async function post(headers, context) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch("/api/host/metrics", {
        method: "POST",
        headers: {"Accept": "application/json", "Content-Type": "application/json", ...await headers()},
        body: JSON.stringify({context}),
        credentials: "same-origin",
        cache: "no-store",
        signal: controller.signal,
      });
      let result = null;
      try { result = await response.json(); } catch { result = null; }
      if (!response.ok || !result || result.status !== "ok" || result.context !== context) {
        const error = new Error(result && typeof result.message === "string" && result.status === "error"
          ? result.message : "리소스 응답을 확인하지 못했습니다.");
        error.status = response.status;
        error.code = result && result.code;
        throw error;
      }
      return result;
    } catch (error) {
      if (error && error.name === "AbortError") {
        const timeout = new Error("리소스 측정 시간이 초과되었습니다. 잠시 후 다시 시도하세요.");
        timeout.code = "timeout";
        timeout.status = 504;
        throw timeout;
      }
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  function attach(options) {
    const dialog = document.getElementById("metrics-dialog");
    const grid = document.getElementById("metrics-grid");
    const status = document.getElementById("metrics-status");
    const refreshButton = document.getElementById("metrics-refresh");
    const closeButton = document.getElementById("metrics-close");
    const auto = document.getElementById("metrics-auto");
    let ticket = 0, timer = null, pending = false, loadedStorage = false;

    function arm() {
      if (timer) clearTimeout(timer);
      timer = null;
      if (!dialog.open || !auto.checked) return;
      timer = setTimeout(async () => {
        await refresh(false);
        arm();
      }, 5000);
    }

    async function refresh(manual) {
      if (pending) return;
      const current = ++ticket;
      const context = options.getContext();
      pending = true;
      status.textContent = context ? L("Measuring…", "측정하는 중…") : L("Open the file explorer to measure resources.", "파일 탐색을 연 뒤 측정할 수 있습니다.");
      if (!context) { grid.replaceChildren(); pending = false; return; }
      try {
        const snapshot = await post(options.headers, context);
        if (current !== ticket || !dialog.open || options.getContext() !== context) return;
        if (manual || !loadedStorage) {
          try {
            if (options.reloadFilesystems) await options.reloadFilesystems();
            loadedStorage = true;
          } catch (error) {
            if (lost(error)) { options.onLost(error); return; }
            loadedStorage = false;
          }
        }
        if (current !== ticket || !dialog.open || options.getContext() !== context) return;
        render(grid, summary(snapshot, options.getFilesystems ? options.getFilesystems() : [],
          options.getPartial ? options.getPartial() : false));
        status.textContent = L("Updated.", "측정했습니다.");
      } catch (error) {
        if (current !== ticket || !dialog.open) return;
        if (lost(error)) { options.onLost(error); return; }
        status.textContent = messageFor(error);
      } finally {
        if (current === ticket) pending = false;
      }
    }

    function close() {
      ticket += 1;
      pending = false;
      loadedStorage = false;
      if (timer) clearTimeout(timer);
      timer = null;
      if (dialog.open) dialog.close();
    }

    function open() {
      loadedStorage = false;
      if (!dialog.open) dialog.showModal();
      refresh(true).finally(arm);
    }

    refreshButton.addEventListener("click", () => { refresh(true).finally(arm); });
    closeButton.addEventListener("click", close);
    auto.addEventListener("change", arm);
    dialog.addEventListener("close", () => {
      ticket += 1;
      pending = false;
      loadedStorage = false;
      if (timer) clearTimeout(timer);
      timer = null;
    });
    return {open, close, summary, formatBytes};
  }

  const api = {attach, summary, formatBytes, render};
  if (typeof window !== "undefined") window.SSHIFTMetrics = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
