"use strict";

(() => {
  const STORAGE_KEY = "sshift.language.v1";
  const SUPPORTED = new Set(["en", "ko"]);
  const DEFAULT_LANGUAGE = "en";

  const MESSAGES = {
    en: {
      // Document titles
      "title.local": "SSHIFT — Remote File Workspace",
      "title.web": "SSHIFT · SSH File Explorer",

      // Common / Language switcher
      "lang.label": "Language",
      "common.close": "Close",
      "common.cancel": "Cancel",
      "common.confirm": "Confirm",
      "common.save": "Save",
      "common.refresh": "Refresh",
      "common.settings": "Settings",

      // Local index.html sidebar & topbar
      "nav.workspace": "Workspace",
      "nav.start": "Start",
      "nav.files": "Files",
      "nav.monitoring": "Monitoring",
      "nav.transfers": "Transfers",
      "nav.connection": "Connection",
      "local.badge": "Local app running",
      "local.server.none": "No server checked",
      "local.server.enter": "Enter an SSH target",

      // Local hero & vault card
      "local.hero.title.line1": "Remote server files,",
      "local.hero.title.line2": "light and clear.",
      "local.hero.intro": "SSHIFT is a browser workspace for browsing, editing, and transferring files on SSH servers.",
      "local.vault.title": "Server configuration files",
      "local.vault.desc": "Save encrypted per-server files anywhere without an account and unlock them with a passphrase.",
      "local.vault.link": "Open local server file manager",

      // Local SSH diagnostics
      "diag.title": "SSH Connection Check",
      "diag.readonly": "Read-only",
      "diag.help": "Verifies folder access using your existing SSH config and keys. Passwords and private keys are never entered here.",
      "diag.target.label": "SSH Target",
      "diag.target.placeholder": "SSH alias or user@host",
      "diag.target.help": "Configure custom ports in your existing SSH config.",
      "diag.root.label": "Remote Folder",
      "diag.root.placeholder": "/absolute/folder/path",
      "diag.root.help": "Enter a real absolute folder path without symbolic links.",
      "diag.terminal.optin": "Allow web terminal (uses full OS shell permissions of the remote SSH account)",
      "diag.submit": "Check Connection",
      "diag.browse": "Browse Files",
      "diag.note": "Does not modify or transfer any files.",
      "diag.noscript": "Enable JavaScript in your browser to run connection diagnostics.",

      // Local file browser
      "browser.title": "Remote Files",
      "browser.badge": "Browse · Download",
      "browser.close": "Close Explorer",
      "browser.parent": "↑ Up",
      "browser.metrics": "Resources",
      "browser.terminal": "Terminal",
      "browser.sort.label": "Sort",
      "browser.sort.name": "Name",
      "browser.sort.kind": "Type",
      "browser.sort.size": "Size",
      "browser.sort.modified": "Modified",
      "browser.sort.asc": "Ascending ↑",
      "browser.col.name": "Name",
      "browser.col.kind": "Type",
      "browser.col.size": "Size",
      "browser.col.modified": "Modified (KST)",
      "browser.help": "Click a folder to open it. Right-click, long-press, or press Shift+F10 for file actions. Use Ctrl/⌘-click or Shift-click to select multiple items, Ctrl/⌘+A to select all. Drag empty space to box-select, or drop files from your computer to upload. Symbolic links, special files, and escaped names are not opened.",

      // Local workflow cards & security note
      "workflow.kicker": "WORKFLOW",
      "workflow.title": "Seamless tasks in one explorer",
      "workflow.browse.title": "Browse",
      "workflow.browse.desc": "Navigate remote directories and inspect file details and structure.",
      "workflow.edit.title": "Edit",
      "workflow.edit.desc": "Open text files in place and save with conflict verification.",
      "workflow.transfer.title": "Transfer",
      "workflow.transfer.desc": "Upload and download files while tracking transfer progress.",
      "local.security": "Targets and folders stay in memory only during browsing. Host keys are verified against known_hosts.",

      // Web header & welcome
      "web.caption": "SSH File Explorer",
      "web.identity.default": "Sign in with email",
      "web.welcome.line1": "Your server files,",
      "web.welcome.line2": "in a familiar explorer.",
      "web.welcome.desc": "Inspect servers and storage at a glance.",

      // Web auth panel
      "auth.title": "Email Verification",
      "auth.help": "Sign in with a 6-digit one-time code, no password needed.",
      "auth.purpose": "Action",
      "auth.purpose.login": "Sign in",
      "auth.purpose.signup": "Create account",
      "auth.email": "Email",
      "auth.remember": "Remember account",
      "auth.send": "Send verification code",
      "auth.code": "Verification code",
      "auth.code.help": "Valid for 5 minutes. Wait 60 seconds before requesting a new code.",
      "auth.verify": "Verify & Continue",
      "auth.guest": "Create server file without an account",

      // Web explorer & sites
      "web.sites.title": "My Servers",
      "web.sites.help": "Select a server to browse its folders and storage.",
      "web.sites.add": "+ Add Server",
      "web.sites.empty": "No servers registered yet. Add a server to start browsing right away.",
      "web.vault.file": "Server config file",
      "web.vault.password": "File unlock passphrase",
      "web.vault.open": "Unlock File",
      "web.view.details": "Details",
      "web.view.grid": "Icons",
      "web.view.list": "List",
      "web.sort.asc": "Ascending",
      "web.sort.desc": "Descending",
      "web.search.placeholder": "Search current folder",
      "web.empty.folder": "This folder is empty.",
      "web.status.zero": "0 items",
      "web.folderPicker.title": "Select Folder",
      "web.col.modified": "Modified · KST",

      // Web site editor
      "site.editor.title": "Add SSH Server",
      "site.storage.label": "Storage",
      "site.storage.server": "SSHIFT Server · Account required",
      "site.storage.local": "Local File · No account needed",
      "site.storage.help": "Server storage saves this profile to your signed-in account.",
      "site.file.pw": "File unlock passphrase",
      "site.file.confirm": "Confirm unlock passphrase",
      "site.name": "Site name",
      "site.name.placeholder": "My SSH Server",
      "site.host": "SSH host",
      "site.host.placeholder": "Domain or IP address",
      "site.port": "SSH port",
      "site.username": "SSH username",
      "site.root": "Remote root folder",
      "site.hostkey": "Verified server host public key",
      "site.hostkey.help": "Enter the host public key verified via your server admin or trusted console. Verify the displayed SHA256 fingerprint before connecting.",
      "site.privkey": "SSH private key",
      "site.passphrase": "Private key passphrase (optional)",
      "site.privkey.help": "Local files encrypt settings and private keys with the unlock passphrase. Server storage encrypts private keys in a dedicated store. Leave blank when editing to keep the existing key.",
      "site.terminal": "Allow web terminal (uses full OS shell permissions of this SSH account)",
      "site.save": "Save Server",

      // Web settings / account
      "account.section": "Account",
      "account.displayName": "Display name",
      "account.logout": "Sign out",
      "account.logoutAll": "Sign out all devices",
      "account.options": "Options",
      "account.hideSystem": "Hide system mounts",
      "account.hideSnap": "Hide Snap mounts",
      "account.service": "Server Control",
      "account.service.help": "Restart the SSHIFT web service. Active browsing sessions may disconnect.",
      "account.service.restart": "Restart Server",
      "account.admin": "Account Management",
      "account.admin.help": "Changing a role or status terminates all sessions for that account.",

      // File management menu & dialogs
      "manage.upload": "Upload",
      "manage.mkdir": "New Folder",
      "manage.download": "Download",
      "manage.edit": "Edit Text",
      "manage.move": "Move",
      "manage.rename": "Rename",
      "manage.delete": "Delete",
      "manage.grant": "Enable Edit Permission",
      "manage.revoke": "Disable Edit Permission",
      "manage.name": "Name",
      "manage.confirmPhrase": "Confirmation phrase",
      "manage.confirmPlaceholder": "Enable edit permission",
      "manage.recursive": "I agree to delete this folder and all of its contents.",
      "manage.alert.title": "Unavailable Action",

      // Metrics dialog
      "metrics.title": "Server Resources",
      "metrics.help": "Host-wide CPU, memory, disk, and network metrics. Separate from folder capacity; measurement errors do not interrupt file browsing.",
      "metrics.auto": "Refresh every 5s",

      // Text editor dialog
      "editor.title": "Text Editor",
      "editor.reload": "Reload",

      // Terminal drawer
      "terminal.title": "Terminal",
      "terminal.paste": "Paste",
      "terminal.reconnect": "Reconnect",
      "terminal.paste.placeholder": "Paste text here and send (Ctrl/⌘+Enter)",
      "terminal.paste.send": "Send",
    },
    ko: {
      "title.local": "SSHIFT — 원격 파일 작업 공간",
      "title.web": "SSHIFT · SSH 파일 탐색기",

      "lang.label": "언어",
      "common.close": "닫기",
      "common.cancel": "취소",
      "common.confirm": "확인",
      "common.save": "저장",
      "common.refresh": "새로고침",
      "common.settings": "설정",

      "nav.workspace": "워크스페이스",
      "nav.start": "시작",
      "nav.files": "파일 탐색",
      "nav.monitoring": "모니터링",
      "nav.transfers": "전송",
      "nav.connection": "연결",
      "local.badge": "로컬 앱 실행 중",
      "local.server.none": "진단한 서버 없음",
      "local.server.enter": "SSH 대상을 입력하세요",

      "local.hero.title.line1": "서버 파일 작업을",
      "local.hero.title.line2": "가볍고 명확하게.",
      "local.hero.intro": "SSHIFT는 SSH 서버의 파일을 브라우저에서 탐색하고 편집하며 전송하기 위한 작업 공간입니다.",
      "local.vault.title": "서버 설정 파일",
      "local.vault.desc": "계정 없이 서버별 암호화 파일을 원하는 위치에 저장하고 암호로 엽니다.",
      "local.vault.link": "로컬 서버 파일 관리 열기",

      "diag.title": "SSH 연결 진단",
      "diag.readonly": "읽기 전용",
      "diag.help": "기존 SSH 설정과 키로 접속해 폴더 접근을 확인합니다. 비밀번호나 개인 키는 입력하지 않습니다.",
      "diag.target.label": "SSH 대상",
      "diag.target.placeholder": "SSH 별칭 또는 user@host",
      "diag.target.help": "포트는 기존 SSH 설정에서 지정합니다.",
      "diag.root.label": "원격 폴더",
      "diag.root.placeholder": "/절대/폴더/경로",
      "diag.root.help": "심볼릭 링크가 없는 실제 폴더 경로를 입력하세요.",
      "diag.terminal.optin": "웹 터미널 허용 (원격 SSH 계정의 OS 셸 권한 전체를 사용합니다)",
      "diag.submit": "연결 진단",
      "diag.browse": "파일 탐색",
      "diag.note": "파일을 변경하거나 전송하지 않습니다.",
      "diag.noscript": "연결 진단을 사용하려면 브라우저의 JavaScript를 활성화하세요.",

      "browser.title": "원격 파일",
      "browser.badge": "탐색 · 다운로드",
      "browser.close": "탐색 닫기",
      "browser.parent": "↑ 상위 폴더",
      "browser.metrics": "리소스",
      "browser.terminal": "터미널",
      "browser.sort.label": "정렬",
      "browser.sort.name": "이름",
      "browser.sort.kind": "종류",
      "browser.sort.size": "크기",
      "browser.sort.modified": "수정 시각",
      "browser.sort.asc": "오름차순 ↑",
      "browser.col.name": "이름",
      "browser.col.kind": "종류",
      "browser.col.size": "크기",
      "browser.col.modified": "수정 시각 (KST)",
      "browser.help": "폴더 이름을 눌러 이동하세요. 우클릭·길게 누르기 또는 Shift+F10으로 파일 작업을 엽니다. Ctrl/⌘ 클릭·Shift 클릭으로 여러 항목을 선택하고 Ctrl/⌘+A로 전체 선택합니다. 빈 공간을 끌면 영역을 선택하고 PC 파일을 놓으면 업로드합니다. 심볼릭 링크·특수 파일과 표시가 이스케이프된 이름은 열지 않습니다.",

      "workflow.kicker": "작업 흐름",
      "workflow.title": "하나의 탐색기에서 이어지는 작업",
      "workflow.browse.title": "탐색",
      "workflow.browse.desc": "원격 폴더를 이동하고 파일 정보와 구조를 살펴봅니다.",
      "workflow.edit.title": "편집",
      "workflow.edit.desc": "텍스트 파일을 열고 변경 충돌을 확인하며 저장합니다.",
      "workflow.transfer.title": "전송",
      "workflow.transfer.desc": "진행 상태를 보면서 파일을 업로드하고 다운로드합니다.",
      "local.security": "대상과 폴더는 탐색 중 메모리에만 보관합니다. 호스트 키는 기존 known_hosts로 검증합니다.",

      "web.caption": "SSH 파일 탐색기",
      "web.identity.default": "이메일로 시작하세요",
      "web.welcome.line1": "내 서버의 파일을,",
      "web.welcome.line2": "익숙한 탐색기에서.",
      "web.welcome.desc": "서버와 스토리지를 한눈에 살펴보세요.",

      "auth.title": "이메일 인증",
      "auth.help": "비밀번호 없이 6자리 코드로 로그인합니다.",
      "auth.purpose": "진행 방식",
      "auth.purpose.login": "로그인",
      "auth.purpose.signup": "새 계정 만들기",
      "auth.email": "이메일",
      "auth.remember": "계정 기억하기",
      "auth.send": "인증 코드 받기",
      "auth.code": "인증 코드",
      "auth.code.help": "유효 시간은 5분입니다. 재발송은 위 버튼으로 60초 후 요청하세요.",
      "auth.verify": "인증하고 시작하기",
      "auth.guest": "계정 없이 서버 파일 만들기",

      "web.sites.title": "내 서버",
      "web.sites.help": "서버를 선택해 폴더와 스토리지를 살펴보세요.",
      "web.sites.add": "＋ 서버 등록",
      "web.sites.empty": "등록된 서버가 없습니다. 서버를 등록하면 이곳에서 바로 탐색할 수 있습니다.",
      "web.vault.file": "서버 설정 파일",
      "web.vault.password": "이 파일의 열기 암호",
      "web.vault.open": "파일 열기",
      "web.view.details": "자세히",
      "web.view.grid": "아이콘",
      "web.view.list": "목록",
      "web.sort.asc": "오름차순",
      "web.sort.desc": "내림차순",
      "web.search.placeholder": "현재 폴더 검색",
      "web.empty.folder": "이 폴더는 비어 있습니다.",
      "web.status.zero": "0개 항목",
      "web.folderPicker.title": "폴더 선택",
      "web.col.modified": "수정한 날짜 · KST",

      "site.editor.title": "연결 사이트 등록",
      "site.storage.label": "저장 위치",
      "site.storage.server": "SSHIFT 서버 · 계정 필요",
      "site.storage.local": "로컬 파일 · 계정 불필요",
      "site.storage.help": "SSHIFT 서버 저장은 로그인한 계정에 보관합니다.",
      "site.file.pw": "이 파일의 열기 암호",
      "site.file.confirm": "열기 암호 확인",
      "site.name": "사이트 이름",
      "site.name.placeholder": "내 SSH 서버",
      "site.host": "SSH 호스트",
      "site.host.placeholder": "서버 도메인 또는 IP",
      "site.port": "SSH 포트",
      "site.username": "SSH 사용자",
      "site.root": "원격 루트 폴더",
      "site.hostkey": "확인한 서버 호스트 공개 키",
      "site.hostkey.help": "서버 관리자 또는 신뢰할 수 있는 콘솔에서 확인한 공개 키를 입력하세요. 등록 후 표시되는 SHA256 지문을 확인한 다음 연결하세요.",
      "site.privkey": "SSH 개인 키",
      "site.passphrase": "개인 키 암호 (있는 경우)",
      "site.privkey.help": "로컬 파일은 열기 암호로 연결 설정과 개인 키를 함께 암호화합니다. 서버 저장 시 개인 키는 서버의 전용 저장소에 암호화해 보관합니다. 수정할 때 키를 비워 두면 기존 키를 유지합니다. 서버 호스트 공개 키는 서버 자체의 키이며 접속용 공개 키와 구분됩니다.",
      "site.terminal": "웹 터미널 허용 (이 서버의 SSH 계정 OS 셸 권한 전체를 사용합니다)",
      "site.save": "사이트 저장",

      "account.section": "계정",
      "account.displayName": "표시 이름",
      "account.logout": "로그아웃",
      "account.logoutAll": "모든 기기 로그아웃",
      "account.options": "옵션",
      "account.hideSystem": "시스템 영역 숨기기",
      "account.hideSnap": "Snap 숨기기",
      "account.service": "서버 컨트롤",
      "account.service.help": "SSHIFT 웹 서비스를 다시 시작합니다. 접속 중인 탐색은 끊길 수 있습니다.",
      "account.service.restart": "서버 재시작",
      "account.admin": "계정 관리",
      "account.admin.help": "역할·상태를 바꾸면 해당 계정의 모든 세션을 종료합니다.",

      "manage.upload": "업로드",
      "manage.mkdir": "새 폴더",
      "manage.download": "다운로드",
      "manage.edit": "텍스트 편집",
      "manage.move": "이동",
      "manage.rename": "이름 변경",
      "manage.delete": "삭제",
      "manage.grant": "편집 권한 추가",
      "manage.revoke": "편집 권한 해제",
      "manage.name": "이름",
      "manage.confirmPhrase": "확인 문구",
      "manage.confirmPlaceholder": "편집 권한 추가",
      "manage.recursive": "확인한 폴더와 하위 내용을 모두 삭제하는 데 동의합니다.",
      "manage.alert.title": "사용할 수 없는 기능",

      "metrics.title": "서버 리소스",
      "metrics.help": "연결된 서버 전체의 CPU, 메모리, 디스크, 네트워크입니다. 폴더 용량과는 별개이며 측정이 실패해도 파일 탐색은 유지됩니다.",
      "metrics.auto": "5초마다 갱신",

      "editor.title": "텍스트 편집",
      "editor.reload": "다시 불러오기",

      "terminal.title": "터미널",
      "terminal.paste": "붙여넣기",
      "terminal.reconnect": "다시 연결",
      "terminal.paste.placeholder": "여기에 텍스트를 붙여넣은 뒤 전송하세요 (Ctrl/⌘+Enter)",
      "terminal.paste.send": "전송",
    },
  };

  function readStoredLanguage() {
    try {
      const saved = typeof localStorage !== "undefined" ? localStorage.getItem(STORAGE_KEY) : null;
      if (saved && SUPPORTED.has(saved)) return saved;
    } catch { /* Storage can be disabled; default to English. */ }
    return DEFAULT_LANGUAGE;
  }

  let current = readStoredLanguage();

  function getLanguage() {
    return current;
  }

  function t(key, fallback) {
    const dict = MESSAGES[current] || MESSAGES.en;
    if (Object.prototype.hasOwnProperty.call(dict, key)) return dict[key];
    if (Object.prototype.hasOwnProperty.call(MESSAGES.en, key)) return MESSAGES.en[key];
    return typeof fallback === "string" ? fallback : key;
  }

  function tr(en, ko) {
    return current === "ko" ? ko : en;
  }

  function locale() {
    return current === "ko" ? "ko-KR" : "en-US";
  }

  function applyDocument(doc) {
    if (!doc) return;
    if (doc.documentElement) doc.documentElement.lang = current;
    const titleKey = doc.documentElement?.dataset?.i18nTitle;
    if (titleKey) doc.title = t(titleKey, doc.title);

    if (typeof doc.querySelectorAll === "function") {
      doc.querySelectorAll("[data-i18n]").forEach((el) => {
        el.textContent = t(el.dataset.i18n, el.textContent);
      });
      doc.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
        el.placeholder = t(el.dataset.i18nPlaceholder, el.placeholder);
      });
      doc.querySelectorAll("[data-i18n-title]").forEach((el) => {
        el.title = t(el.dataset.i18nTitle, el.title);
      });
      doc.querySelectorAll("[data-i18n-aria-label]").forEach((el) => {
        el.setAttribute("aria-label", t(el.dataset.i18nAriaLabel, el.getAttribute("aria-label") || ""));
      });
      doc.querySelectorAll("[data-lang-option]").forEach((btn) => {
        const active = btn.dataset.langOption === current;
        btn.classList.toggle("active", active);
        btn.setAttribute("aria-pressed", String(active));
      });
    }
  }

  function setLanguage(lang) {
    const next = SUPPORTED.has(lang) ? lang : DEFAULT_LANGUAGE;
    const changed = next !== current;
    current = next;
    try {
      if (typeof localStorage !== "undefined") localStorage.setItem(STORAGE_KEY, next);
    } catch { /* Ignore storage errors. */ }
    if (typeof document !== "undefined") applyDocument(document);
    if (changed && typeof window !== "undefined" && typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
      window.dispatchEvent(new CustomEvent("sshift:language-change", { detail: { language: next } }));
    }
    return current;
  }

  function bindSwitcher(doc) {
    if (!doc || typeof doc.querySelectorAll !== "function") return;
    doc.querySelectorAll("[data-lang-option]").forEach((btn) => {
      if (btn.dataset.i18nBound === "1") return;
      btn.dataset.i18nBound = "1";
      btn.addEventListener("click", () => setLanguage(btn.dataset.langOption));
    });
  }

  function init() {
    if (typeof document === "undefined") return;
    bindSwitcher(document);
    applyDocument(document);
  }

  const api = {
    DEFAULT_LANGUAGE,
    STORAGE_KEY,
    MESSAGES,
    getLanguage,
    setLanguage,
    t,
    tr,
    locale,
    applyDocument,
    init,
  };

  if (typeof window !== "undefined") window.SSHIFTI18n = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;

  if (typeof document !== "undefined") {
    if (document.readyState === "loading" && typeof document.addEventListener === "function") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }
})();
