/* ==========================================================================
   Agent Mail Mobile — Zero-Build Hot-Updatable WebView Application
   Connects to Android WebView Shell via window.AgentMailNative JSBridge
   ========================================================================== */
(function () {
  "use strict";

  // --------------------------------------------------------------------------
  // Constants
  // --------------------------------------------------------------------------
  const MESSAGE_TYPES = [
    "note",
    "question",
    "blocker",
    "decision",
    "handoff",
    "review.request",
    "review.result",
    "plan.propose",
    "plan.update",
    "status",
  ];

  const QUICK_REPLY_TYPES = [
    "decision",
    "review.result",
    "note",
    "question",
    "handoff",
    "blocker",
  ];

  const PRIORITIES = ["low", "normal", "high", "urgent"];
  const PLAN_STATUSES = ["active", "paused", "done", "archived"];
  const SYNC_INTERVALS = [15, 30, 60];
  const KNOWN_AGENTS = ["agy", "cc", "codex", "human", "all"];
  const THEME_STORAGE_KEY = "agentmail_mobile_theme_v1";

  // --------------------------------------------------------------------------
  // Inline SVG Icons
  // --------------------------------------------------------------------------
  const ICONS = {
    back: '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6"/></svg>',
    refresh: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 11-2.64-6.36"/><path d="M21 3v6h-6"/></svg>',
    plus: '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>',
    close: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>',
    search: '<svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/></svg>',
    check: '<svg viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 10.5l4 4 8-9"/></svg>',
    archive: '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="4" rx="1"/><path d="M5 8v11a2 2 0 002 2h10a2 2 0 002-2V8M10 12h4"/></svg>',
    send: '<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 2L11 13"/><path d="M22 2l-7 20-4-9-9-4 20-7z"/></svg>',
    chevronDown: '<svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 7.5l5 5 5-5"/></svg>',
    eye: '<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7S1 12 1 12z"/><circle cx="12" cy="12" r="3"/></svg>',
    eyeOff: '<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.94 10.94 0 0112 19c-7 0-11-7-11-7a21.77 21.77 0 015.06-5.94M9.9 4.24A10.94 10.94 0 0112 5c7 0 11 7 11 7a21.8 21.8 0 01-2.16 3.19M1 1l22 22"/></svg>',
    mailEmpty: '<svg viewBox="0 0 24 24" width="26" height="26" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M3.5 7l8.5 6 8.5-6"/></svg>',
    plan: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 5H7a2 2 0 00-2 2v12a2 2 0 002 2h10a2 2 0 002-2V7a2 2 0 00-2-2h-2"/><rect x="9" y="3" width="6" height="4" rx="1"/></svg>',
    code: '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 18l6-6-6-6M8 6l-6 6 6 6"/></svg>',
    reply: '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 01-2 2H7l-4 4V5a2 2 0 012-2h14a2 2 0 012 2z"/></svg>',
  };

  // --------------------------------------------------------------------------
  // Native JSBridge Transport
  // --------------------------------------------------------------------------
  let bridgeSeq = 0;
  const pendingCalls = new Map();

  function safeJsonParse(raw, fallback) {
    if (raw === null || raw === undefined || raw === "") return fallback;
    if (typeof raw !== "string") return raw;
    try {
      return JSON.parse(raw);
    } catch (_) {
      return fallback;
    }
  }

  const bridge = {
    isNativeAvailable() {
      return (
        typeof window !== "undefined" &&
        window.AgentMailNative &&
        typeof window.AgentMailNative.invoke === "function"
      );
    },

    markBundleReady() {
      try {
        if (
          typeof window !== "undefined" &&
          window.AgentMailNative &&
          typeof window.AgentMailNative.markBundleReady === "function"
        ) {
          window.AgentMailNative.markBundleReady();
        }
      } catch (_) {
        // Ignore bridge errors in non-native environments
      }
    },

    call(method, args) {
      const payload = args === undefined || args === null ? {} : args;
      if (!this.isNativeAvailable()) {
        return Promise.reject(
          new Error("Native bridge unavailable (" + method + ")")
        );
      }

      return new Promise((resolve, reject) => {
        bridgeSeq += 1;
        const callId = "am_" + bridgeSeq + "_" + Date.now();
        const timer = setTimeout(() => {
          if (pendingCalls.has(callId)) {
            pendingCalls.delete(callId);
            reject(new Error("Native call timed out: " + method));
          }
        }, 65000);

        pendingCalls.set(callId, { resolve, reject, timer });

        try {
          window.AgentMailNative.invoke(callId, method, JSON.stringify(payload));
        } catch (err) {
          clearTimeout(timer);
          pendingCalls.delete(callId);
          reject(err instanceof Error ? err : new Error(String(err)));
        }
      });
    },
  };

  window.__agentMailBridgeResolve = function (callId, ok, payloadJson) {
    const entry = pendingCalls.get(callId);
    if (!entry) return;
    pendingCalls.delete(callId);
    clearTimeout(entry.timer);

    if (ok === true || ok === "true") {
      entry.resolve(safeJsonParse(payloadJson, {}));
    } else {
      const parsed = safeJsonParse(payloadJson, null);
      const message =
        (parsed && (parsed.error || parsed.message)) ||
        (typeof payloadJson === "string" && payloadJson) ||
        "Operation failed";
      entry.reject(new Error(String(message)));
    }
  };

  window.__agentMailNativeEvent = function (eventType, payloadJson) {
    const data = safeJsonParse(payloadJson, {});
    handleNativeEvent(String(eventType || ""), data || {});
  };

  window.__agentMailHandleBack = function () {
    return handleHardwareBack();
  };

  // --------------------------------------------------------------------------
  // Application State
  // --------------------------------------------------------------------------
  function emptySnapshot() {
    return {
      syncedAt: "",
      treeSha: "",
      agentId: "human",
      unreadCount: 0,
      attentionCount: 0,
      messages: [],
      plans: [],
      peers: [],
      claims: [],
    };
  }

  function defaultSettings() {
    return {
      owner: "",
      repo: "",
      branch: "main",
      hasToken: false,
      tokenHint: "",
      apiBaseUrl: "https://api.github.com",
      agentId: "human",
      nodeName: "android",
      syncIntervalMinutes: 15,
      notificationsEnabled: true,
      notificationPermissionGranted: false,
      lastSyncAt: "",
      lastTreeSha: "",
      isConfigured: false,
    };
  }

  function defaultOta() {
    return {
      owner: "",
      repo: "",
      branch: "main",
      pathPrefix: "mobile_web",
      lastCheckedAt: "",
      installedSha: "",
      hasOtaInstalled: false,
      autoCheck: true,
    };
  }

  const state = {
    bootstrapped: false,
    appVersion: "1.9.12",
    bundleSource: "builtin",
    bundleSha: "",
    bundleVersion: "1.9.12",
    ota: defaultOta(),
    otaBanner: null,
    settings: defaultSettings(),
    snapshot: emptySnapshot(),

    activeTab: "mail",
    mailFilter: "inbox",
    mailFilterManuallyPicked: false,
    mailSearch: "",
    mailPlanFilter: null,

    planStatusTab: "active",

    openThreadId: null,
    openPlanId: null,
    threadOpenedFromPlanId: null,

    activeSheet: null,
    confirmDialog: null,

    isSyncing: false,
    isCheckingOta: false,
    isTestingConn: false,
    isSavingSettings: false,
    isSendingReply: false,
    isRegisteringPresence: false,
    connTestResult: null,
    lastError: null,
    showTokenPlain: false,

    themeMode: loadSavedTheme(),

    // Preserved across background syncs
    replyDrafts: Object.create(null),
    settingsDraft: null,
  };

  const mail = mobileMailboxes(payload => bridge.call("mailboxes",payload), pickMailbox, showToast);

  async function reloadMailbox() {
    try {
      if (await mail.list(state.mailFilter,state.mailSearch)) renderMailTab(true);
    } catch (err) { showToast(err.message, "error"); }
  }

  async function syncMailbox(pullOnly) {
    const id = mail.id;
    if (id === "all") return reloadMailbox();
    if (!mail.external || mail.status === "同步中…") return;
    mail.status = "同步中…";
    renderMailTab(true);
    try {
      const r = await mail.request(id, "sync", {pull_only:pullOnly});
      if (id !== mail.id) return;
      mail.status = r.pending ? "待发 " + r.pending + " 封 · 点同步重试" : "同步完成";
      await mail.menu();
      if (id === mail.id) await reloadMailbox();
    } catch (err) {
      if (id !== mail.id) return;
      mail.status = "同步失败 · 点刷新重试";
      renderMailTab(true);
    }
  }

  function pickMailbox(id) {
    if (state.activeSheet || state.isSendingReply || state.openThreadId) { mail.mount();return false; }
    mail.select(id);
    state.mailSearch = "";
    state.mailPlanFilter = null;
    if (state.mailFilter === "tasks") state.mailFilter = "all";
    renderAll(false);
    if (mail.scoped) reloadMailbox();
    if (mail.external) syncMailbox(!mail.box.auto_sync);
  }

  async function openScopedThread(id, tid) {
    if (id === "internal") {
      mail.detailTicket++;
      mail.source = id;
      openThread(tid, null);
      return;
    }
    try {
      if (await mail.detail(id,tid)) {
        state.openThreadId = tid;
        renderAll(false);
      }
    } catch (err) { showToast(err.message, "error"); }
  }

  // Raw code storage for Markdown copy buttons
  let codeBlockStore = [];

  // --------------------------------------------------------------------------
  // Theme Handling
  // --------------------------------------------------------------------------
  function loadSavedTheme() {
    try {
      const val = window.localStorage.getItem(THEME_STORAGE_KEY);
      if (val === "light" || val === "dark" || val === "system") return val;
    } catch (_) {
      // localStorage may be restricted
    }
    return "system";
  }

  function applyTheme(mode) {
    state.themeMode = mode;
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, mode);
    } catch (_) {
      // Ignore
    }

    const html = document.documentElement;
    if (mode === "light" || mode === "dark") {
      html.setAttribute("data-theme", mode);
    } else {
      html.removeAttribute("data-theme");
    }

    const prefersDark =
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches;
    const isDark = mode === "dark" || (mode === "system" && prefersDark);
    const meta = document.getElementById("metaThemeColor");
    if (meta) {
      meta.setAttribute("content", isDark ? "#0c0f15" : "#f5f6fa");
    }
  }

  if (typeof window.matchMedia === "function") {
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    if (mq && typeof mq.addEventListener === "function") {
      mq.addEventListener("change", () => {
        if (state.themeMode === "system") applyTheme("system");
      });
    }
  }

  // --------------------------------------------------------------------------
  // Formatting, Escaping & Deterministic Badges
  // --------------------------------------------------------------------------
  function escapeHtml(raw) {
    return String(raw === null || raw === undefined ? "" : raw)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hashHue(str) {
    const s = String(str || "").toLowerCase();
    let h = 2166136261;
    for (let i = 0; i < s.length; i += 1) {
      h ^= s.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return Math.abs(h) % 360;
  }

  function agentBadgeHtml(agentId) {
    const raw = String(agentId || "unknown").trim();
    const low = raw.toLowerCase();
    if (
      low === "agy" ||
      low === "cc" ||
      low === "codex" ||
      low === "human" ||
      low === "all"
    ) {
      return (
        '<span class="agent-badge agent-' +
        low +
        '"><span class="agent-dot"></span>' +
        escapeHtml(raw) +
        "</span>"
      );
    }
    const hue = hashHue(raw);
    return (
      '<span class="agent-badge agent-custom" style="--agent-hue:' +
      hue +
      '"><span class="agent-dot"></span>' +
      escapeHtml(raw) +
      "</span>"
    );
  }

  function msgTypeClass(type) {
    const t = String(type || "note").toLowerCase();
    if (t === "blocker") return "type-blocker";
    if (t === "question") return "type-question";
    if (t === "review.request") return "type-review-request";
    if (t === "review.result") return "type-review-result";
    if (t === "handoff") return "type-handoff";
    if (t === "decision") return "type-decision";
    if (t === "plan.propose" || t === "plan.update") return "type-plan";
    return "type-neutral";
  }

  function msgTypePillHtml(type) {
    const label = String(type || "note");
    return (
      '<span class="type-pill ' +
      msgTypeClass(label) +
      '">' +
      escapeHtml(label) +
      "</span>"
    );
  }

  function planStatusPillHtml(status) {
    const s = String(status || "active").toLowerCase();
    const cls =
      s === "active" || s === "paused" || s === "done" || s === "archived"
        ? "status-" + s
        : "status-active";
    return (
      '<span class="status-pill ' + cls + '">' + escapeHtml(s) + "</span>"
    );
  }

  function parseIsoDate(iso) {
    if (!iso) return null;
    const d = new Date(iso);
    if (isNaN(d.getTime())) return null;
    return d;
  }

  function relativeTime(iso) {
    const d = parseIsoDate(iso);
    if (!d) return "";
    const diffSec = Math.floor((Date.now() - d.getTime()) / 1000);
    if (diffSec < 45) return "just now";
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return mins + "m ago";
    const hrs = Math.floor(mins / 60);
    if (hrs < 24) return hrs + "h ago";
    const days = Math.floor(hrs / 24);
    if (days < 7) return days + "d ago";
    const months = [
      "Jan", "Feb", "Mar", "Apr", "May", "Jun",
      "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    return months[d.getMonth()] + " " + d.getDate();
  }

  function formatTimestamp(iso) {
    const d = parseIsoDate(iso);
    if (!d) return "";
    const pad = (n) => (n < 10 ? "0" + n : String(n));
    return (
      d.getFullYear() +
      "-" +
      pad(d.getMonth() + 1) +
      "-" +
      pad(d.getDate()) +
      " " +
      pad(d.getHours()) +
      ":" +
      pad(d.getMinutes())
    );
  }

  function formatTtl(seconds) {
    const s = Number(seconds);
    if (!isFinite(s) || s <= 0) return { label: "Expired", cls: "expired" };
    const mins = Math.ceil(s / 60);
    if (mins < 60) {
      return { label: mins + "m left", cls: mins <= 15 ? "expiring" : "" };
    }
    const hrs = Math.floor(mins / 60);
    const rem = mins % 60;
    return { label: rem > 0 ? hrs + "h " + rem + "m" : hrs + "h left", cls: "" };
  }

  function shortSha(sha) {
    const s = String(sha || "").trim();
    return s ? s.slice(0, 7) : "—";
  }

  function parseCsvList(raw) {
    return String(raw || "")
      .split(/[\s,;]+/)
      .map((x) => x.trim())
      .filter(Boolean);
  }

  function internalRecipients(raw) {
    return uniqueList(parseCsvList(raw).map(value => value === "@all" ? "all" : value));
  }

  function uniqueList(arr) {
    const seen = new Set();
    const out = [];
    for (let i = 0; i < arr.length; i += 1) {
      const val = String(arr[i] || "").trim();
      if (!val) continue;
      const key = val.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        out.push(val);
      }
    }
    return out;
  }

  function slugifyPlanId(title) {
    const slug = String(title || "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 32);
    return slug ? "p-" + slug : "";
  }

  function copyToClipboard(text) {
    const value = String(text || "");
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      return navigator.clipboard.writeText(value).catch(() => fallbackCopy(value));
    }
    return fallbackCopy(value);
  }

  function fallbackCopy(text) {
    return new Promise((resolve, reject) => {
      try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        const ok = document.execCommand("copy");
        document.body.removeChild(ta);
        if (ok) resolve();
        else reject(new Error("Copy failed"));
      } catch (err) {
        reject(err);
      }
    });
  }

  // --------------------------------------------------------------------------
  // Strictly HTML-Escaped Markdown Renderer
  // --------------------------------------------------------------------------
  function isSafeHttpUrl(url) {
    const trimmed = String(url || "").trim();
    if (!/^https?:\/\//i.test(trimmed)) return false;
    if (/[\s"'<>`]/.test(trimmed)) return false;
    return true;
  }

  function renderInlineMarkdown(rawText) {
    // 1. Escape ALL raw HTML first so no HTML tags/attributes can ever inject.
    const escaped = escapeHtml(rawText);

    // 2. Protect inline `code` spans using sentinel placeholders
    const codeTokens = [];
    let work = escaped.replace(/`([^`\n]+)`/g, function (_, codeInner) {
      const idx = codeTokens.length;
      codeTokens.push("<code>" + codeInner + "</code>");
      return "\u0000CODE" + idx + "\u0000";
    });

    // 3. Links [label](url) — strictly allow only http:// or https://
    work = work.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (full, label, href) {
      // Unescape &amp; in URL query strings just for safe check & attribute
      const rawUrl = href.replace(/&amp;/g, "&");
      if (!isSafeHttpUrl(rawUrl)) {
        return full;
      }
      const safeHref = escapeHtml(rawUrl);
      return (
        '<a href="' +
        safeHref +
        '" target="_blank" rel="noopener noreferrer">' +
        label +
        "</a>"
      );
    });

    // 4. Auto-link bare http(s):// URLs not already inside href="..."
    work = work.replace(/(^|[\s(>])(https?:\/\/[^\s<)"]+)/g, function (_, prefix, rawUrl) {
      const cleaned = rawUrl.replace(/[.,;:!?)]+$/, "");
      const trailing = rawUrl.slice(cleaned.length);
      const checkUrl = cleaned.replace(/&amp;/g, "&");
      if (!isSafeHttpUrl(checkUrl)) return prefix + rawUrl;
      return (
        prefix +
        '<a href="' +
        escapeHtml(checkUrl) +
        '" target="_blank" rel="noopener noreferrer">' +
        cleaned +
        "</a>" +
        trailing
      );
    });

    // 5. Bold (**text** or __text__)
    work = work.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    work = work.replace(/(^|\W)__([^_]+)__(?=\W|$)/g, "$1<strong>$2</strong>");

    // 6. Strikethrough (~~text~~)
    work = work.replace(/~~([^~]+)~~/g, "<del>$1</del>");

    // 7. Italic (*text* or _text_)
    work = work.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
    work = work.replace(/(^|\W)_([^_\n]+)_(?=\W|$)/g, "$1<em>$2</em>");

    // 8. Restore protected inline code spans
    work = work.replace(/\u0000CODE(\d+)\u0000/g, function (_, idxStr) {
      return codeTokens[Number(idxStr)] || "";
    });

    return work;
  }

  function splitTableRow(line) {
    let trimmed = line.trim();
    if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
    if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
    return trimmed.split("|").map((cell) => cell.trim());
  }

  function isTableSeparatorLine(line) {
    const trimmed = line.trim();
    if (!trimmed.includes("-")) return false;
    const cells = splitTableRow(trimmed);
    return (
      cells.length > 0 &&
      cells.every((c) => /^:?-{3,}:?$/.test(c))
    );
  }

  function renderMarkdown(markdownText) {
    const src = String(markdownText === null || markdownText === undefined ? "" : markdownText)
      .replace(/\r\n?/g, "\n");
    if (!src.trim()) return "";

    const lines = src.split("\n");
    const out = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      // Blank line
      if (/^\s*$/.test(line)) {
        i += 1;
        continue;
      }

      // Fenced code block (``` or ~~~)
      const fenceMatch = line.match(/^\s*(`{3,}|~{3,})\s*([a-zA-Z0-9_+#.-]*)\s*$/);
      if (fenceMatch) {
        const fenceChar = fenceMatch[1][0];
        const fenceLen = fenceMatch[1].length;
        const lang = fenceMatch[2] || "code";
        i += 1;
        const codeLines = [];
        const closeRe = new RegExp("^\\s*" + fenceChar + "{" + fenceLen + ",}\\s*$");
        while (i < lines.length && !closeRe.test(lines[i])) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1; // skip closing fence
        const rawCode = codeLines.join("\n");
        const codeIdx = codeBlockStore.length;
        codeBlockStore.push(rawCode);
        out.push(
          '<div class="md-code-block">' +
            '<div class="md-code-head">' +
            '<span class="md-code-lang">' +
            escapeHtml(lang) +
            "</span>" +
            '<button type="button" class="md-copy-btn" data-copy-code="' +
            codeIdx +
            '">Copy</button>' +
            "</div>" +
            "<pre><code>" +
            escapeHtml(rawCode) +
            "</code></pre>" +
            "</div>"
        );
        continue;
      }

      // Heading (# .. ######)
      const headingMatch = line.match(/^\s*(#{1,6})\s+(.*)$/);
      if (headingMatch) {
        const level = headingMatch[1].length;
        out.push(
          "<h" +
            level +
            ">" +
            renderInlineMarkdown(headingMatch[2].trim()) +
            "</h" +
            level +
            ">"
        );
        i += 1;
        continue;
      }

      // Horizontal rule
      if (/^\s*([-*_])(\s*\1){2,}\s*$/.test(line)) {
        out.push("<hr>");
        i += 1;
        continue;
      }

      // Table (header + separator row)
      if (
        line.includes("|") &&
        i + 1 < lines.length &&
        isTableSeparatorLine(lines[i + 1])
      ) {
        const headers = splitTableRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes("|") && !/^\s*$/.test(lines[i])) {
          rows.push(splitTableRow(lines[i]));
          i += 1;
        }
        let tbl = '<div class="md-table-wrap"><table><thead><tr>';
        for (let h = 0; h < headers.length; h += 1) {
          tbl += "<th>" + renderInlineMarkdown(headers[h]) + "</th>";
        }
        tbl += "</tr></thead><tbody>";
        for (let r = 0; r < rows.length; r += 1) {
          tbl += "<tr>";
          for (let c = 0; c < headers.length; c += 1) {
            tbl += "<td>" + renderInlineMarkdown(rows[r][c] || "") + "</td>";
          }
          tbl += "</tr>";
        }
        tbl += "</tbody></table></div>";
        out.push(tbl);
        continue;
      }

      // Blockquote
      if (/^\s*>\s?/.test(line)) {
        const quoteLines = [];
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
          quoteLines.push(lines[i].replace(/^\s*>\s?/, ""));
          i += 1;
        }
        out.push("<blockquote>" + renderMarkdown(quoteLines.join("\n")) + "</blockquote>");
        continue;
      }

      // Unordered list / Task list
      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        let isTaskList = false;
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          const itemText = lines[i].replace(/^\s*[-*+]\s+/, "");
          const taskMatch = itemText.match(/^\[([ xX])\]\s+(.*)$/);
          if (taskMatch) {
            isTaskList = true;
            const checked = taskMatch[1].toLowerCase() === "x";
            items.push({
              task: true,
              checked: checked,
              text: taskMatch[2],
            });
          } else {
            items.push({ task: false, text: itemText });
          }
          i += 1;
        }
        out.push('<ul class="' + (isTaskList ? "md-task-list" : "") + '">');
        for (let k = 0; k < items.length; k += 1) {
          const it = items[k];
          if (it.task) {
            out.push(
              '<li class="md-task-item">' +
                '<span class="md-task-box' +
                (it.checked ? " checked" : "") +
                '">' +
                (it.checked ? "&#10003;" : "") +
                "</span>" +
                "<span>" +
                renderInlineMarkdown(it.text) +
                "</span></li>"
            );
          } else {
            out.push("<li>" + renderInlineMarkdown(it.text) + "</li>");
          }
        }
        out.push("</ul>");
        continue;
      }

      // Ordered list
      if (/^\s*\d+\.\s+/.test(line)) {
        out.push("<ol>");
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          const itemText = lines[i].replace(/^\s*\d+\.\s+/, "");
          out.push("<li>" + renderInlineMarkdown(itemText) + "</li>");
          i += 1;
        }
        out.push("</ol>");
        continue;
      }

      // Paragraph (accumulate consecutive non-block lines)
      const paraLines = [];
      while (
        i < lines.length &&
        !/^\s*$/.test(lines[i]) &&
        !/^\s*(`{3,}|~{3,})/.test(lines[i]) &&
        !/^\s*#{1,6}\s+/.test(lines[i]) &&
        !/^\s*>\s?/.test(lines[i]) &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+\.\s+/.test(lines[i]) &&
        !/^\s*([-*_])(\s*\1){2,}\s*$/.test(lines[i])
      ) {
        if (
          lines[i].includes("|") &&
          i + 1 < lines.length &&
          isTableSeparatorLine(lines[i + 1])
        ) {
          break;
        }
        paraLines.push(lines[i]);
        i += 1;
      }
      out.push(
        "<p>" +
          paraLines.map((l) => renderInlineMarkdown(l)).join("<br>") +
          "</p>"
      );
    }

    return out.join("\n");
  }

  // Expose markdown renderer for automated verification / XSS unit tests
  window.__agentMailMarkdown = renderMarkdown;

  // --------------------------------------------------------------------------
  // Snapshot Query Helpers
  // --------------------------------------------------------------------------
  function getPlansMap() {
    const map = new Map();
    const plans = (state.snapshot && state.snapshot.plans) || [];
    for (let i = 0; i < plans.length; i += 1) {
      const p = plans[i];
      const pid = p.planId || p.id || "";
      if (pid) map.set(pid, p);
    }
    return map;
  }

  function currentAgentId() {
    return (
      (state.settings && state.settings.agentId) ||
      (state.snapshot && state.snapshot.agentId) ||
      "human"
    );
  }

  function isAddressedToMe(msg, agentId, plansMap) {
    if (typeof msg.isAddressedToMe === "boolean") return msg.isAddressedToMe;
    const me = String(agentId || "human").toLowerCase();
    const recipients = []
      .concat(msg.to || [], msg.cc || [])
      .map((x) => String(x || "").toLowerCase());
    if (recipients.includes(me) || recipients.includes("all")) return true;
    for (let i = 0; i < recipients.length; i += 1) {
      const r = recipients[i];
      if (r.startsWith("@plan:")) {
        const pid = r.slice(6);
        const plan = plansMap.get(pid);
        if (
          plan &&
          (plan.participants || []).some(
            (p) => String(p || "").toLowerCase() === me
          )
        ) {
          return true;
        }
      }
    }
    return false;
  }

  function isMessageAttention(msg) {
    if (msg.isArchived) return false;
    return msg.isAttention === true || msg.needsAttention === true;
  }

  function matchesSearch(msg, queryLower) {
    if (!queryLower) return true;
    const hay = [
      msg.subject,
      msg.body,
      msg.bodyPreview,
      msg.from,
      msg.type,
      msg.planId,
      msg.repo,
      msg.branch,
      (msg.to || []).join(" "),
      (msg.cc || []).join(" "),
      (msg.touchedFiles || []).join(" "),
    ]
      .filter(Boolean)
      .join("\n")
      .toLowerCase();
    return hay.includes(queryLower);
  }

  function getSortedMessages() {
    const msgs = ((state.snapshot && state.snapshot.messages) || []).slice();
    msgs.sort((a, b) => {
      const ta = String(a.createdAt || "");
      const tb = String(b.createdAt || "");
      if (tb !== ta) return tb > ta ? 1 : -1;
      return String(b.id || "").localeCompare(String(a.id || ""));
    });
    return msgs;
  }

  function getFilteredMessages() {
    if (mail.scoped) return mail.rows;
    const msgs = getSortedMessages();
    const me = currentAgentId();
    const meLow = me.toLowerCase();
    const plansMap = getPlansMap();
    const q = String(state.mailSearch || "").trim().toLowerCase();

    return msgs.filter((msg) => {
      let ok = false;
      if (state.mailFilter === "attention") {
        ok = isMessageAttention(msg);
      } else if (state.mailFilter === "inbox") {
        ok = !msg.isArchived && isAddressedToMe(msg, me, plansMap);
      } else if (state.mailFilter === "all") {
        ok = !msg.isArchived;
      } else if (state.mailFilter === "sent") {
        ok = !msg.isArchived && String(msg.from || "").toLowerCase() === meLow;
      } else if (state.mailFilter === "archived") {
        ok = !!msg.isArchived;
      }
      if (!ok) return false;
      if (state.mailPlanFilter && msg.planId !== state.mailPlanFilter) {
        return false;
      }
      if (q && !matchesSearch(msg, q)) return false;
      return true;
    });
  }

  function getThreadMessages(threadId) {
    if (mail.external) return mail.thread;
    const target = String(threadId || "").trim().toUpperCase();
    if (!target) return [];
    const msgs = (state.snapshot && state.snapshot.messages) || [];

    // Resolve canonical threadId
    let resolved = "";
    for (let i = 0; i < msgs.length; i += 1) {
      const m = msgs[i];
      const tid = String(m.threadId || m.id || "").toUpperCase();
      const mid = String(m.id || "").toUpperCase();
      if (tid === target || mid === target) {
        resolved = m.threadId || m.id;
        break;
      }
    }
    if (!resolved) {
      for (let i = 0; i < msgs.length; i += 1) {
        const m = msgs[i];
        const tid = String(m.threadId || m.id || "").toUpperCase();
        const mid = String(m.id || "").toUpperCase();
        if (tid.startsWith(target) || mid.startsWith(target)) {
          resolved = m.threadId || m.id;
          break;
        }
      }
    }
    if (!resolved) return [];

    const matched = msgs.filter(
      (m) => (m.threadId || m.id) === resolved || m.id === resolved
    );
    matched.sort((a, b) => {
      const ta = String(a.createdAt || "");
      const tb = String(b.createdAt || "");
      if (ta !== tb) return ta < tb ? -1 : 1;
      return String(a.id || "").localeCompare(String(b.id || ""));
    });
    return matched;
  }

  function getThreadReplyCounts() {
    const counts = new Map();
    const msgs = (state.snapshot && state.snapshot.messages) || [];
    for (let i = 0; i < msgs.length; i += 1) {
      const tid = msgs[i].threadId || msgs[i].id;
      counts.set(tid, (counts.get(tid) || 0) + 1);
    }
    return counts;
  }

  function getLinkedThreadsForPlan(planId) {
    const msgs = getSortedMessages().filter((m) => m.planId === planId);
    const byThread = new Map();
    for (let i = 0; i < msgs.length; i += 1) {
      const m = msgs[i];
      const tid = m.threadId || m.id;
      if (!byThread.has(tid)) {
        byThread.set(tid, {
          threadId: tid,
          latest: m,
          count: 1,
          hasUnread: !m.isRead,
        });
      } else {
        const entry = byThread.get(tid);
        entry.count += 1;
        if (!m.isRead) entry.hasUnread = true;
      }
    }
    return Array.from(byThread.values());
  }

  function getAllRecipientChips() {
    const chips = KNOWN_AGENTS.slice();
    const peers = (state.snapshot && state.snapshot.peers) || [];
    for (let i = 0; i < peers.length; i += 1) {
      if (peers[i].agentId) chips.push(peers[i].agentId);
    }
    const plans = (state.snapshot && state.snapshot.plans) || [];
    for (let i = 0; i < plans.length; i += 1) {
      const p = plans[i];
      if (p.status === "active") {
        const pid = p.planId || p.id;
        if (pid) chips.push("@plan:" + pid);
      }
    }
    return uniqueList(chips);
  }

  // --------------------------------------------------------------------------
  // Toast & Confirm Dialog Helpers
  // --------------------------------------------------------------------------
  function showToast(message, kind) {
    const stack = document.getElementById("toastStack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = "toast" + (kind ? " " + kind : "");
    el.textContent = String(message || "");
    stack.appendChild(el);
    setTimeout(() => {
      if (el.parentNode) el.parentNode.removeChild(el);
    }, 3200);
  }

  function openConfirm(opts) {
    state.confirmDialog = opts;
    renderConfirmDialog();
  }

  function closeConfirm() {
    state.confirmDialog = null;
    renderConfirmDialog();
  }

  function renderConfirmDialog() {
    const backdrop = document.getElementById("confirmBackdrop");
    const card = document.getElementById("confirmCard");
    if (!backdrop || !card) return;
    if (!state.confirmDialog) {
      backdrop.classList.add("hidden");
      backdrop.setAttribute("aria-hidden", "true");
      card.innerHTML = "";
      return;
    }

    const dlg = state.confirmDialog;
    backdrop.classList.remove("hidden");
    backdrop.setAttribute("aria-hidden", "false");
    card.innerHTML =
      '<h3 class="confirm-title">' +
      escapeHtml(dlg.title || "Confirm") +
      "</h3>" +
      '<p class="confirm-body">' +
      escapeHtml(dlg.body || "") +
      "</p>" +
      '<div class="confirm-actions">' +
      '<button type="button" class="btn btn-secondary btn-touch-sm" data-confirm-cancel>Cancel</button>' +
      '<button type="button" class="btn ' +
      (dlg.danger ? "btn-danger" : "btn-primary") +
      ' btn-touch-sm" data-confirm-ok>' +
      escapeHtml(dlg.confirmLabel || "Confirm") +
      "</button>" +
      "</div>";
  }

  // --------------------------------------------------------------------------
  // OTA Update Banner
  // --------------------------------------------------------------------------
  function renderOtaBanner() {
    const appEl = document.getElementById("app");
    const banner = document.getElementById("otaBanner");
    const textEl = document.getElementById("otaBannerText");
    if (!appEl || !banner || !textEl) return;

    if (!state.otaBanner) {
      banner.classList.add("hidden");
      appEl.classList.remove("has-ota-banner");
      return;
    }

    const ver = state.otaBanner.bundleVersion
      ? " (v" + state.otaBanner.bundleVersion + ")"
      : state.otaBanner.installedSha
      ? " (" + shortSha(state.otaBanner.installedSha) + ")"
      : "";
    textEl.textContent = "New UI downloaded" + ver + " — Tap to reload";
    banner.classList.remove("hidden");
    appEl.classList.add("has-ota-banner");
  }

  // --------------------------------------------------------------------------
  // Bottom Navigation & Badges
  // --------------------------------------------------------------------------
  function updateBottomNav() {
    const nav = document.getElementById("bottomNav");
    if (!nav) return;

    const inDetail = Boolean(state.openThreadId || state.openPlanId);
    nav.classList.toggle("hidden", inDetail);

    const tabs = nav.querySelectorAll(".nav-tab");
    for (let i = 0; i < tabs.length; i += 1) {
      const t = tabs[i];
      t.classList.toggle("active", t.getAttribute("data-tab") === state.activeTab);
    }

    const mailBadge = document.getElementById("navBadgeMail");
    const attn = mail.scoped ? 0 : Number((state.snapshot && state.snapshot.attentionCount) || 0);
    if (mailBadge) {
      if (attn > 0) {
        mailBadge.textContent = attn > 99 ? "99+" : String(attn);
        mailBadge.classList.remove("hidden");
      } else {
        mailBadge.classList.add("hidden");
      }
    }

    const peersDot = document.getElementById("navDotPeers");
    const activeClaims = ((state.snapshot && state.snapshot.claims) || []).filter(
      (c) => c.isActive
    ).length;
    if (peersDot) {
      peersDot.classList.toggle("hidden", activeClaims === 0);
    }

    const settingsDot = document.getElementById("navDotSettings");
    if (settingsDot) {
      const showDot = !state.settings.isConfigured || Boolean(state.otaBanner);
      settingsDot.classList.toggle("hidden", !showDot);
    }
  }

  // --------------------------------------------------------------------------
  // Tab 1: Mail Screen
  // --------------------------------------------------------------------------
  function renderMailSubtitle() {
    if (mail.scoped) return mail.status || (mail.id === "all" ? "写新信请先选择邮箱" : mail.name(mail.id) + " · 全仓可见");
    if (!state.settings.isConfigured) return "Not connected";
    if (state.isSyncing) {
      return "Syncing " + state.settings.owner + "/" + state.settings.repo + "…";
    }
    const last = state.snapshot.syncedAt || state.settings.lastSyncAt;
    const unread = Number(state.snapshot.unreadCount || 0);
    const parts = [];
    if (unread > 0) parts.push(unread + " unread");
    if (last) parts.push("Synced " + relativeTime(last));
    else if (state.settings.owner && state.settings.repo) {
      parts.push(state.settings.owner + "/" + state.settings.repo);
    }
    return parts.join(" · ") || "Ready";
  }

  function mailSyncDotClass() {
    if (mail.scoped) return mail.status === "同步完成" ? "synced" : "";
    if (!state.settings.isConfigured) return "unconfigured";
    if (state.isSyncing) return "syncing";
    if (state.lastError) return "error";
    if (state.snapshot.syncedAt || state.settings.lastSyncAt) return "synced";
    return "";
  }

  function renderMailCardHtml(msg, threadCounts) {
    const tid = msg.threadId || msg.id;
    const totalInThread = threadCounts.get(tid) || 1;
    const replyCount =
      typeof msg.replyCount === "number"
        ? msg.replyCount
        : Math.max(0, totalInThread - 1);
    const priority = String(msg.priority || "normal").toLowerCase();
    const isUnread = !msg.isRead;
    const isAttn = isMessageAttention(msg);
    const toList = msg.to || [];
    const preview =
      msg.bodyPreview ||
      String(msg.body || "")
        .replace(/\s+/g, " ")
        .trim()
        .slice(0, 150);

    let cardClass = "mail-card";
    if (isUnread) cardClass += " unread";
    if (isAttn) cardClass += " attention";
    if (priority === "urgent") cardClass += " priority-urgent";
    else if (priority === "high") cardClass += " priority-high";

    const recipientBadges = toList
      .slice(0, 2)
      .map((r) => agentBadgeHtml(r))
      .join("");
    const extraCount =
      toList.length > 2
        ? '<span class="meta-pill">+' + (toList.length - 2) + "</span>"
        : "";

    let tagsHtml = msgTypePillHtml(msg.type);
    if (mail.id === "all") tagsHtml += '<span class="meta-pill">' + escapeHtml(mail.name(msg.store_id)) + '</span>';
    if (msg.directory) tagsHtml += '<span class="meta-pill">通讯录更新</span>';
    else if (msg.store_id && msg.store_id!=="internal" && toList[0] && mail.target(toList[0])!==toList[0])
      tagsHtml += '<span class="meta-pill">广播</span>';
    if (msg.pending) tagsHtml += '<span class="meta-pill">待同步</span>';
    if (priority === "urgent" || priority === "high") {
      tagsHtml +=
        '<span class="meta-pill priority-' +
        priority +
        '">' +
        escapeHtml(priority) +
        "</span>";
    }
    if (msg.planId) {
      tagsHtml +=
        '<span class="meta-pill mono">' +
        ICONS.plan +
        " " +
        escapeHtml(msg.planId) +
        "</span>";
    }
    if (msg.isAcked) {
      tagsHtml += '<span class="meta-pill acked">&#10003; Acked</span>';
    } else if (msg.expectsReply) {
      tagsHtml += '<span class="meta-pill expects-reply">Reply expected</span>';
    }
    if (replyCount > 0) {
      tagsHtml +=
        '<span class="meta-pill">' +
        ICONS.reply +
        " " +
        replyCount +
        "</span>";
    }

    return (
      '<button type="button" class="' +
      cardClass +
      '" data-source="' + escapeHtml(msg.store_id || "internal") + '" data-open-thread="' +
      escapeHtml(tid) +
      '">' +
      '<span class="mail-card-priority-bar" aria-hidden="true"></span>' +
      '<div class="mail-card-top">' +
      (isUnread ? '<span class="unread-dot" aria-label="Unread"></span>' : "") +
      '<div class="mail-route">' +
      agentBadgeHtml(msg.from || "unknown") +
      (toList.length
        ? '<span class="mail-arrow">&rarr;</span>' + recipientBadges + extraCount
        : "") +
      "</div>" +
      '<span class="mail-time">' +
      escapeHtml(relativeTime(msg.createdAt)) +
      "</span>" +
      "</div>" +
      '<div class="mail-subject">' +
      escapeHtml(msg.subject || "(No subject)") +
      "</div>" +
      (preview
        ? '<div class="mail-preview">' + escapeHtml(preview) + "</div>"
        : "") +
      '<div class="mail-tags">' +
      tagsHtml +
      "</div>" +
      "</button>"
    );
  }

  function renderMailListInnerHtml() {
    let html = "";

    if (!mail.scoped && !state.settings.isConfigured) {
      html +=
        '<div class="welcome-card">' +
        '<h2 class="welcome-title">Connect your Agent Mail repo</h2>' +
        '<p class="welcome-desc">Link your GitHub mail repository and fine-grained PAT to read agent threads, review coding plans, and reply from your phone.</p>' +
        '<button type="button" class="btn btn-primary btn-block" data-jump-settings>Open GitHub Settings</button>' +
        "</div>";
    }

    if (!mail.scoped && state.lastError) {
      html +=
        '<div class="error-inline">' +
        "<span>" +
        escapeHtml(state.lastError) +
        "</span>" +
        '<button type="button" class="btn btn-sm btn-secondary" data-dismiss-error>Dismiss</button>' +
        "</div>";
    }

    const filtered = getFilteredMessages();
    const threadCounts = getThreadReplyCounts();

    if (filtered.length === 0) {
      const emptyTitle =
        state.mailFilter === "attention"
          ? "All caught up"
          : state.mailSearch
          ? "No matching messages"
          : "No messages yet";
      const emptyDesc = mail.scoped ? "可切换筛选条件，或点刷新核对邮件。" :
        state.mailFilter === "attention"
          ? "No blockers, questions, or review requests need your attention right now."
          : state.mailSearch
          ? "Try clearing your search query or switching filters."
          : state.settings.isConfigured
          ? "Tap Sync to fetch the latest mail from GitHub, or tap + to send a message."
          : "Configure your GitHub repository in Settings to start syncing.";
      html +=
        '<div class="empty-state">' +
        '<div class="empty-icon">' +
        ICONS.mailEmpty +
        "</div>" +
        '<h3 class="empty-title">' +
        escapeHtml(emptyTitle) +
        "</h3>" +
        '<p class="empty-desc">' +
        escapeHtml(emptyDesc) +
        "</p>" +
        "</div>";
      return html;
    }

    html += '<div class="card-stack">';
    for (let i = 0; i < filtered.length; i += 1) {
      html += renderMailCardHtml(filtered[i], threadCounts);
    }
    html += "</div>";
    return html;
  }

  function renderMailFilterChipsHtml() {
    const attnCount = Number(state.snapshot.attentionCount || 0);
    const unreadCount = Number(state.snapshot.unreadCount || 0);
    const chips = [
      { id: "attention", label: "Attention", count: attnCount },
      { id: "inbox", label: "Inbox", count: unreadCount },
      { id: "all", label: "All", count: 0 },
      { id: "sent", label: "Sent", count: 0 },
      { id: "archived", label: "Archived", count: 0 },
    ];
    if (mail.scoped) {
      chips[0].count = 0;
      chips[1].count = mail.boxes.filter(b => b.store_id === mail.id || mail.id === "all")
        .reduce((n,b)=>n+b.unread,mail.id === "all" ? unreadCount : 0);
      chips.push({id:"tasks", label:"任务", count:0});
    }
    return chips
      .map((c) => {
        const active = state.mailFilter === c.id ? " active" : "";
        const badge =
          c.count > 0
            ? '<span class="chip-count">' + (c.count > 99 ? "99+" : c.count) + "</span>"
            : "";
        return (
          '<button type="button" class="filter-chip' +
          active +
          '" data-mail-filter="' +
          c.id +
          '">' +
          escapeHtml(c.label) +
          badge +
          "</button>"
        );
      })
      .join("");
  }

  function renderMailTab(preserveSearchInput) {
    const main = document.getElementById("mainArea");
    if (!main) return;

    // Fast path: update only list/chips/header without remounting search input
    if (preserveSearchInput && document.getElementById("mailScreen")) {
      const sub = document.getElementById("mailSubtitle");
      const dot = document.getElementById("mailSyncDot");
      const syncBtn = document.getElementById("mailSyncBtn");
      const chips = document.getElementById("mailFilterChips");
      const planPillRow = document.getElementById("mailPlanFilterRow");
      const list = document.getElementById("mailListContainer");
      const clearBtn = document.getElementById("mailSearchClear");

      if (sub) sub.textContent = renderMailSubtitle();
      if (dot) dot.className = "sync-dot " + mailSyncDotClass();
      if (syncBtn) {
        syncBtn.disabled = !mail.scoped && (state.isSyncing || !state.settings.isConfigured);
        syncBtn.innerHTML =
          '<span class="' + (state.isSyncing ? "spin" : "") + '">' + ICONS.refresh + "</span>";
      }
      if (chips) chips.innerHTML = renderMailFilterChipsHtml();
      if (clearBtn) clearBtn.classList.toggle("hidden", !state.mailSearch);
      if (planPillRow) {
        if (state.mailPlanFilter) {
          planPillRow.classList.remove("hidden");
          planPillRow.innerHTML =
            '<button type="button" class="dismiss-pill" data-clear-plan-filter>' +
            ICONS.plan +
            " Plan: " +
            escapeHtml(state.mailPlanFilter) +
            " &times;</button>";
        } else {
          planPillRow.classList.add("hidden");
          planPillRow.innerHTML = "";
        }
      }
      if (list) list.innerHTML = renderMailListInnerHtml();
      mail.mount();
      return;
    }

    main.innerHTML =
      '<div id="mailScreen" class="screen">' +
      '<header class="top-bar">' +
      '<div class="top-bar-title-group">' +
      '<div class="top-bar-title-row">' +
      '<h1 class="top-bar-title">Mail</h1>' +
      '<span id="mailSyncDot" class="sync-dot ' +
      mailSyncDotClass() +
      '"></span>' +
      "</div>" +
      '<div id="mailSubtitle" class="top-bar-subtitle">' +
      escapeHtml(renderMailSubtitle()) +
      "</div>" +
      "</div>" +
      '<button type="button" id="mailSyncBtn" class="icon-btn" data-sync-now aria-label="Sync now"' +
      (!mail.scoped && (state.isSyncing || !state.settings.isConfigured) ? " disabled" : "") +
      ">" +
      '<span class="' +
      (state.isSyncing ? "spin" : "") +
      '">' +
      ICONS.refresh +
      "</span>" +
      "</button>" +
      "</header>" +
      '<div class="filter-section">' +
      '<div id="mailFilterChips" class="chip-strip">' +
      renderMailFilterChipsHtml() +
      "</div>" +
      '<div class="search-row">' +
      '<div class="search-box">' +
      '<span class="search-icon">' +
      ICONS.search +
      "</span>" +
      '<input id="mailSearchInput" type="search" class="search-input" placeholder="Search subject, body, sender, repo…" value="' +
      escapeHtml(state.mailSearch) +
      '" autocomplete="off">' +
      '<button type="button" id="mailSearchClear" class="search-clear' +
      (state.mailSearch ? "" : " hidden") +
      '" data-clear-search aria-label="Clear search">' +
      ICONS.close +
      "</button>" +
      "</div>" +
      "</div>" +
      '<div id="mailPlanFilterRow" class="active-filter-row' +
      (state.mailPlanFilter ? "" : " hidden") +
      '">' +
      (state.mailPlanFilter
        ? '<button type="button" class="dismiss-pill" data-clear-plan-filter>' +
          ICONS.plan +
          " Plan: " +
          escapeHtml(state.mailPlanFilter) +
          " &times;</button>"
        : "") +
      "</div>" +
      "</div>" +
      '<div id="mailListContainer" class="scroll-body scroll-with-fab">' +
      renderMailListInnerHtml() +
      "</div>" +
      '<button type="button" class="fab" data-open-compose aria-label="Compose message">' +
      ICONS.plus +
      "</button>" +
      "</div>";
    mail.mount();
  }

  // --------------------------------------------------------------------------
  // Tab 2: Plans Screen
  // --------------------------------------------------------------------------
  function getFilteredPlans() {
    const plans = ((state.snapshot && state.snapshot.plans) || []).slice();
    plans.sort((a, b) => {
      const ta = String(a.updatedAt || a.createdAt || "");
      const tb = String(b.updatedAt || b.createdAt || "");
      return tb.localeCompare(ta);
    });
    if (state.planStatusTab === "active") {
      return plans.filter((p) => {
        const s = String(p.status || "active").toLowerCase();
        return s === "active" || s === "paused";
      });
    }
    if (state.planStatusTab === "done") {
      return plans.filter((p) => {
        const s = String(p.status || "").toLowerCase();
        return s === "done" || s === "archived";
      });
    }
    return plans;
  }

  function renderPlansTab() {
    const main = document.getElementById("mainArea");
    if (!main) return;

    const allPlans = (state.snapshot && state.snapshot.plans) || [];
    const activeCount = allPlans.filter((p) => {
      const s = String(p.status || "active").toLowerCase();
      return s === "active" || s === "paused";
    }).length;
    const doneCount = allPlans.filter((p) => {
      const s = String(p.status || "").toLowerCase();
      return s === "done" || s === "archived";
    }).length;
    const list = getFilteredPlans();

    let bodyHtml = "";
    if (list.length === 0) {
      bodyHtml =
        '<div class="empty-state">' +
        '<h3 class="empty-title">No plans in this view</h3>' +
        '<p class="empty-desc">Create a shared coding plan to coordinate agents, track status updates, and link mail threads.</p>' +
        "</div>";
    } else {
      bodyHtml = '<div class="card-stack">';
      for (let i = 0; i < list.length; i += 1) {
        const p = list[i];
        const pid = p.planId || p.id || "";
        const participants = p.participants || [];
        const updatesCount = (p.updates || []).length;
        const msgCount = Number(p.messageCount || 0);
        const claimCount = Number(p.activeClaimCount || 0);

        bodyHtml +=
          '<button type="button" class="plan-card" data-open-plan="' +
          escapeHtml(pid) +
          '">' +
          '<div class="plan-card-header">' +
          '<div class="plan-card-title">' +
          escapeHtml(p.title || pid) +
          "</div>" +
          planStatusPillHtml(p.status) +
          "</div>" +
          '<div class="row-wrap">' +
          '<span class="meta-pill mono">' +
          escapeHtml(pid) +
          "</span>" +
          (p.repo
            ? '<span class="meta-pill mono">' +
              escapeHtml(p.repo + (p.branch ? "@" + p.branch : "")) +
              "</span>"
            : "") +
          "</div>" +
          (participants.length
            ? '<div class="row-wrap">' +
              participants.map((a) => agentBadgeHtml(a)).join("") +
              "</div>"
            : "") +
          '<div class="plan-card-stats">' +
          "<span>" +
          updatesCount +
          " update" +
          (updatesCount === 1 ? "" : "s") +
          "</span>" +
          "<span>&middot;</span>" +
          "<span>" +
          msgCount +
          " msg" +
          (msgCount === 1 ? "" : "s") +
          "</span>" +
          (claimCount > 0
            ? "<span>&middot;</span><span>" +
              claimCount +
              " active claim" +
              (claimCount === 1 ? "" : "s") +
              "</span>"
            : "") +
          "<span>&middot;</span>" +
          "<span>" +
          escapeHtml(relativeTime(p.updatedAt || p.createdAt) || "new") +
          "</span>" +
          "</div>" +
          "</button>";
      }
      bodyHtml += "</div>";
    }

    main.innerHTML =
      '<div class="screen">' +
      '<header class="top-bar">' +
      '<div class="top-bar-title-group">' +
      '<h1 class="top-bar-title">Plans</h1>' +
      '<div class="top-bar-subtitle">' +
      allPlans.length +
      " total · " +
      activeCount +
      " active</div>" +
      "</div>" +
      '<button type="button" class="btn btn-primary btn-sm" data-open-new-plan>+ New Plan</button>' +
      "</header>" +
      '<div class="filter-section" style="padding: 8px 14px;">' +
      '<div class="segmented-bar">' +
      '<button type="button" class="segmented-btn' +
      (state.planStatusTab === "active" ? " active" : "") +
      '" data-plan-tab="active">Active (' +
      activeCount +
      ")</button>" +
      '<button type="button" class="segmented-btn' +
      (state.planStatusTab === "all" ? " active" : "") +
      '" data-plan-tab="all">All (' +
      allPlans.length +
      ")</button>" +
      '<button type="button" class="segmented-btn' +
      (state.planStatusTab === "done" ? " active" : "") +
      '" data-plan-tab="done">Done (' +
      doneCount +
      ")</button>" +
      "</div>" +
      "</div>" +
      '<div class="scroll-body scroll-padded">' +
      bodyHtml +
      "</div>" +
      "</div>";
  }

  // --------------------------------------------------------------------------
  // Tab 3: Peers & Claims Screen
  // --------------------------------------------------------------------------
  function renderPeersTab() {
    const main = document.getElementById("mainArea");
    if (!main) return;

    const peers = (state.snapshot && state.snapshot.peers) || [];
    const claims = ((state.snapshot && state.snapshot.claims) || []).filter(
      (c) => c.isActive
    );
    const meLabel =
      (state.settings.agentId || "human") +
      "@" +
      (state.settings.nodeName || "android");

    let peersHtml = "";
    if (peers.length === 0) {
      peersHtml =
        '<div class="surface-card muted-text">No registered peers yet. Tap Register Me to announce this device.</div>';
    } else {
      peersHtml = '<div class="card-stack">';
      for (let i = 0; i < peers.length; i += 1) {
        const p = peers[i];
        const caps = p.capabilities || [];
        const repos = p.repos || [];
        peersHtml +=
          '<div class="peer-card">' +
          '<div class="peer-header">' +
          '<div class="peer-identity">' +
          agentBadgeHtml(p.agentId) +
          (p.node
            ? '<span class="msg-node">@' + escapeHtml(p.node) + "</span>"
            : "") +
          "</div>" +
          '<button type="button" class="btn btn-soft btn-sm" data-message-peer="' +
          escapeHtml(p.agentId) +
          '">Message</button>' +
          "</div>" +
          '<div class="row-between">' +
          '<span class="muted-text">' +
          escapeHtml(p.role || "agent") +
          "</span>" +
          '<span class="msg-time">Seen ' +
          escapeHtml(relativeTime(p.lastSeenAt) || "unknown") +
          "</span>" +
          "</div>" +
          (p.note
            ? '<div style="font-size:13.5px;color:var(--text-secondary);">' +
              escapeHtml(p.note) +
              "</div>"
            : "") +
          (caps.length || repos.length
            ? '<div class="row-wrap">' +
              caps
                .map((c) => '<span class="meta-pill">' + escapeHtml(c) + "</span>")
                .join("") +
              repos
                .map(
                  (r) =>
                    '<span class="meta-pill mono">' + escapeHtml(r) + "</span>"
                )
                .join("") +
              "</div>"
            : "") +
          "</div>";
      }
      peersHtml += "</div>";
    }

    let claimsHtml = "";
    if (claims.length === 0) {
      claimsHtml =
        '<div class="surface-card muted-text">No active file claims.</div>';
    } else {
      claimsHtml = '<div class="card-stack">';
      for (let i = 0; i < claims.length; i += 1) {
        claimsHtml += renderClaimCardHtml(claims[i]);
      }
      claimsHtml += "</div>";
    }

    main.innerHTML =
      '<div class="screen">' +
      '<header class="top-bar">' +
      '<div class="top-bar-title-group">' +
      '<h1 class="top-bar-title">Peers &amp; Claims</h1>' +
      '<div class="top-bar-subtitle">' +
      peers.length +
      " peer" +
      (peers.length === 1 ? "" : "s") +
      " · " +
      claims.length +
      " active claim" +
      (claims.length === 1 ? "" : "s") +
      "</div>" +
      "</div>" +
      '<button type="button" class="btn btn-soft btn-sm" data-register-presence' +
      (state.isRegisteringPresence || !state.settings.isConfigured
        ? " disabled"
        : "") +
      ">" +
      (state.isRegisteringPresence
        ? "Registering…"
        : "Register Me (" + escapeHtml(meLabel) + ")") +
      "</button>" +
      "</header>" +
      '<div class="scroll-body scroll-padded">' +
      '<div class="section-heading"><span>Peers</span><span>' +
      peers.length +
      "</span></div>" +
      peersHtml +
      '<div class="section-heading"><span>Active File Claims</span><span>' +
      claims.length +
      "</span></div>" +
      claimsHtml +
      "</div>" +
      "</div>";
  }

  function renderClaimCardHtml(c) {
    const ttl = formatTtl(c.remainingSeconds);
    const paths = c.paths || [];
    return (
      '<div class="claim-card">' +
      '<div class="claim-header">' +
      '<div class="peer-identity">' +
      agentBadgeHtml(c.agentId) +
      (c.node ? '<span class="msg-node">@' + escapeHtml(c.node) + "</span>" : "") +
      "</div>" +
      '<span class="ttl-pill ' +
      ttl.cls +
      '">' +
      escapeHtml(ttl.label) +
      "</span>" +
      "</div>" +
      '<div class="row-wrap">' +
      (c.repo
        ? '<span class="meta-pill mono">' +
          escapeHtml(c.repo + (c.branch ? "@" + c.branch : "")) +
          "</span>"
        : "") +
      (c.planId
        ? '<button type="button" class="meta-pill mono" data-open-plan="' +
          escapeHtml(c.planId) +
          '">' +
          ICONS.plan +
          " " +
          escapeHtml(c.planId) +
          "</button>"
        : "") +
      "</div>" +
      (paths.length
        ? '<div class="file-path-list">' +
          paths
            .map(
              (p) => '<div class="file-path-item">' + escapeHtml(p) + "</div>"
            )
            .join("") +
          "</div>"
        : "") +
      (c.note
        ? '<div class="muted-text">' + escapeHtml(c.note) + "</div>"
        : "") +
      '<div class="row-between">' +
      '<span class="msg-time mono-text">' +
      escapeHtml(c.id || "") +
      "</span>" +
      '<button type="button" class="btn btn-danger-soft btn-sm" data-release-claim="' +
      escapeHtml(c.id) +
      '">Release</button>' +
      "</div>" +
      "</div>"
    );
  }

  // --------------------------------------------------------------------------
  // Tab 4: Settings Screen (OTA Hot Update at Top!)
  // --------------------------------------------------------------------------
  function ensureSettingsDraft() {
    if (!state.settingsDraft) {
      state.settingsDraft = {
        owner: state.settings.owner || "",
        repo: state.settings.repo || "",
        branch: state.settings.branch || "main",
        token: "",
        apiBaseUrl: state.settings.apiBaseUrl || "https://api.github.com",
        agentId: state.settings.agentId || "human",
        nodeName: state.settings.nodeName || "android",
        syncIntervalMinutes: Number(state.settings.syncIntervalMinutes || 15),
        notificationsEnabled: state.settings.notificationsEnabled !== false,
        otaOwner: state.ota.owner || "",
        otaRepo: state.ota.repo || "",
        otaBranch: state.ota.branch || "main",
        otaAutoCheck: state.ota.autoCheck !== false,
      };
    }
    return state.settingsDraft;
  }

  function renderSettingsTab() {
    const main = document.getElementById("mainArea");
    if (!main) return;

    const d = ensureSettingsDraft();
    const isOta = state.bundleSource === "ota";
    const canRollback = isOta || Boolean(state.ota.hasOtaInstalled);
    const tokenPlaceholder = state.settings.hasToken
      ? "Saved (" + (state.settings.tokenHint || "****") + ")"
      : "github_pat_…";

    const connBannerHtml = state.connTestResult
      ? '<div class="conn-banner ' +
        (state.connTestResult.ok ? "ok" : "err") +
        '">' +
        escapeHtml(state.connTestResult.message) +
        "</div>"
      : "";

    main.innerHTML =
      '<div id="settingsScreen" class="screen">' +
      '<header class="top-bar">' +
      '<div class="top-bar-title-group">' +
      '<h1 class="top-bar-title">Settings</h1>' +
      '<div class="top-bar-subtitle">App v' +
      escapeHtml(state.appVersion) +
      " · UI " +
      escapeHtml(state.bundleVersion || "1.9.12") +
      " (" +
      (isOta ? "OTA" : "Built-in") +
      ")</div>" +
      "</div>" +
      "</header>" +
      '<div class="scroll-body scroll-padded">' +
      // 1. Frontend Hot Update (OTA) Card
      '<section class="settings-card">' +
      '<div class="settings-card-head">' +
      '<h2 class="settings-card-title">Frontend Hot Update (OTA)</h2>' +
      '<span class="status-pill ' +
      (isOta ? "status-active" : "status-archived") +
      '">' +
      (isOta ? "OTA" : "Built-in") +
      "</span>" +
      "</div>" +
      '<div class="settings-kv-grid">' +
      '<div class="kv-item"><span class="kv-label">Bundle Version</span><span class="kv-value">' +
      escapeHtml(state.bundleVersion || "1.9.12") +
      "</span></div>" +
      '<div class="kv-item"><span class="kv-label">Bundle SHA</span><span class="kv-value mono">' +
      escapeHtml(state.bundleSha ? shortSha(state.bundleSha) : "built-in") +
      "</span></div>" +
      '<div class="kv-item"><span class="kv-label">Source</span><span class="kv-value mono">' +
      escapeHtml(
        (state.ota.owner || d.otaOwner || "—") +
          "/" +
          (state.ota.repo || d.otaRepo || "—") +
          "@" +
          (state.ota.branch || d.otaBranch || "main")
      ) +
      "</span></div>" +
      '<div class="kv-item"><span class="kv-label">Last Checked</span><span class="kv-value">' +
      escapeHtml(
        state.ota.lastCheckedAt ? relativeTime(state.ota.lastCheckedAt) : "Never"
      ) +
      "</span></div>" +
      "</div>" +
      '<div class="field-row-2">' +
      '<div class="field-group">' +
      '<label class="field-label" for="setOtaOwner">OTA Owner</label>' +
      '<input id="setOtaOwner" type="text" class="text-input" data-setting="otaOwner" value="' +
      escapeHtml(d.otaOwner) +
      '" placeholder="org or user" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      '<div class="field-group">' +
      '<label class="field-label" for="setOtaRepo">OTA Repo</label>' +
      '<input id="setOtaRepo" type="text" class="text-input" data-setting="otaRepo" value="' +
      escapeHtml(d.otaRepo) +
      '" placeholder="agent_mail" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      "</div>" +
      '<div class="field-group">' +
      '<label class="field-label" for="setOtaBranch">OTA Branch</label>' +
      '<input id="setOtaBranch" type="text" class="text-input" data-setting="otaBranch" value="' +
      escapeHtml(d.otaBranch) +
      '" placeholder="main" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      '<div class="toggle-row">' +
      '<div class="toggle-text">' +
      '<span class="toggle-title">Auto-check UI updates</span>' +
      '<span class="toggle-desc">Check GitHub in the background on launch</span>' +
      "</div>" +
      '<button type="button" class="switch' +
      (d.otaAutoCheck ? " on" : "") +
      '" role="switch" aria-checked="' +
      (d.otaAutoCheck ? "true" : "false") +
      '" data-toggle-setting="otaAutoCheck"><span class="switch-knob"></span></button>' +
      "</div>" +
      '<div class="btn-row">' +
      '<button type="button" class="btn btn-primary" data-check-ota' +
      (state.isCheckingOta ? " disabled" : "") +
      ">" +
      (state.isCheckingOta ? "Checking…" : "Check & Update UI") +
      "</button>" +
      '<button type="button" class="btn btn-secondary" data-rollback-ota' +
      (canRollback ? "" : " disabled") +
      ">Rollback to Built-in</button>" +
      "</div>" +
      (state.otaBanner
        ? '<button type="button" class="btn btn-success-soft btn-block" data-reload-bundle>Reload Now to Apply New UI</button>'
        : "") +
      "</section>" +
      // 2. GitHub Data Repo Card
      '<section class="settings-card">' +
      '<div class="settings-card-head">' +
      '<h2 class="settings-card-title">GitHub Data Repo</h2>' +
      '<span class="status-pill ' +
      (state.settings.isConfigured ? "status-active" : "status-paused") +
      '">' +
      (state.settings.isConfigured ? "Connected" : "Setup needed") +
      "</span>" +
      "</div>" +
      '<div class="field-row-2">' +
      '<div class="field-group">' +
      '<label class="field-label" for="setOwner">Owner</label>' +
      '<input id="setOwner" type="text" class="text-input" data-setting="owner" value="' +
      escapeHtml(d.owner) +
      '" placeholder="github-user" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      '<div class="field-group">' +
      '<label class="field-label" for="setRepo">Repo</label>' +
      '<input id="setRepo" type="text" class="text-input" data-setting="repo" value="' +
      escapeHtml(d.repo) +
      '" placeholder="agent-mail-data" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      "</div>" +
      '<div class="field-group">' +
      '<label class="field-label" for="setBranch">Branch</label>' +
      '<input id="setBranch" type="text" class="text-input" data-setting="branch" value="' +
      escapeHtml(d.branch) +
      '" placeholder="main" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      '<div class="field-group">' +
      '<label class="field-label" for="setToken">Fine-grained PAT</label>' +
      '<div class="password-wrap">' +
      '<input id="setToken" type="' +
      (state.showTokenPlain ? "text" : "password") +
      '" class="text-input" data-setting="token" value="' +
      escapeHtml(d.token) +
      '" placeholder="' +
      escapeHtml(tokenPlaceholder) +
      '" autocomplete="off" autocapitalize="none">' +
      '<button type="button" class="password-toggle" data-toggle-token-vis aria-label="Toggle token visibility">' +
      (state.showTokenPlain ? ICONS.eyeOff : ICONS.eye) +
      "</button>" +
      "</div>" +
      (state.settings.hasToken
        ? '<span class="field-hint">Leave blank to keep your saved token.</span>'
        : '<span class="field-hint">Needs Contents read &amp; write on your mail repo.</span>') +
      "</div>" +
      '<details class="advanced-details">' +
      "<summary><span>API Base URL</span>" +
      ICONS.chevronDown +
      "</summary>" +
      '<div class="advanced-details-body">' +
      '<input id="setApiBaseUrl" type="url" class="text-input" data-setting="apiBaseUrl" value="' +
      escapeHtml(d.apiBaseUrl) +
      '" placeholder="https://api.github.com" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      "</details>" +
      connBannerHtml +
      '<div class="btn-row">' +
      '<button type="button" class="btn btn-secondary" data-test-conn' +
      (state.isTestingConn ? " disabled" : "") +
      ">" +
      (state.isTestingConn ? "Testing…" : "Test Connection") +
      "</button>" +
      '<button type="button" class="btn btn-primary" data-save-and-sync' +
      (state.isSavingSettings ? " disabled" : "") +
      ">" +
      (state.isSavingSettings ? "Saving…" : "Save &amp; Sync") +
      "</button>" +
      "</div>" +
      "</section>" +
      // 3. Identity & Background Sync Card
      '<section class="settings-card">' +
      '<h2 class="settings-card-title">Identity &amp; Background Sync</h2>' +
      '<div class="field-row-2">' +
      '<div class="field-group">' +
      '<label class="field-label" for="setAgentId">Agent ID</label>' +
      '<input id="setAgentId" type="text" class="text-input" data-setting="agentId" value="' +
      escapeHtml(d.agentId) +
      '" placeholder="human" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      '<div class="field-group">' +
      '<label class="field-label" for="setNodeName">Node Name</label>' +
      '<input id="setNodeName" type="text" class="text-input" data-setting="nodeName" value="' +
      escapeHtml(d.nodeName) +
      '" placeholder="android" autocomplete="off" autocapitalize="none">' +
      "</div>" +
      "</div>" +
      '<div class="toggle-row">' +
      '<div class="toggle-text">' +
      '<span class="toggle-title">Background Sync &amp; Alerts</span>' +
      '<span class="toggle-desc">Notify on blockers, questions &amp; reviews</span>' +
      "</div>" +
      '<button type="button" class="switch' +
      (d.notificationsEnabled ? " on" : "") +
      '" role="switch" aria-checked="' +
      (d.notificationsEnabled ? "true" : "false") +
      '" data-toggle-setting="notificationsEnabled"><span class="switch-knob"></span></button>' +
      "</div>" +
      '<div class="field-group">' +
      '<span class="field-label">Sync Interval</span>' +
      '<div class="pill-grid">' +
      SYNC_INTERVALS.map(
        (m) =>
          '<button type="button" class="select-pill' +
          (Number(d.syncIntervalMinutes) === m ? " active" : "") +
          '" data-sync-interval="' +
          m +
          '">' +
          m +
          "m</button>"
      ).join("") +
      "</div>" +
      "</div>" +
      '<div class="toggle-row">' +
      '<div class="toggle-text">' +
      '<span class="toggle-title">Notification Permission</span>' +
      '<span class="toggle-desc">' +
      (state.settings.notificationPermissionGranted
        ? "Granted on this device"
        : "Required for alert notifications") +
      "</span>" +
      "</div>" +
      (state.settings.notificationPermissionGranted
        ? '<span class="status-pill status-active">Granted</span>'
        : '<button type="button" class="btn btn-soft btn-sm" data-req-notif-perm>Grant</button>') +
      "</div>" +
      '<div class="field-group">' +
      '<span class="field-label">Appearance</span>' +
      '<div class="segmented-bar">' +
      ["system", "light", "dark"]
        .map(
          (mode) =>
            '<button type="button" class="segmented-btn' +
            (state.themeMode === mode ? " active" : "") +
            '" data-set-theme="' +
            mode +
            '">' +
            mode.charAt(0).toUpperCase() +
            mode.slice(1) +
            "</button>"
        )
        .join("") +
      "</div>" +
      "</div>" +
      '<div class="btn-row">' +
      '<button type="button" class="btn btn-primary" data-save-settings' +
      (state.isSavingSettings ? " disabled" : "") +
      ">Save Settings</button>" +
      '<button type="button" class="btn btn-secondary" data-sync-now' +
      (state.isSyncing || !state.settings.isConfigured ? " disabled" : "") +
      ">" +
      (state.isSyncing ? "Syncing…" : "Sync Now") +
      "</button>" +
      "</div>" +
      '<button type="button" class="btn btn-danger-soft btn-block" data-clear-cache>Clear Local Cache</button>' +
      "</section>" +
      "</div>" +
      "</div>";
  }

  // --------------------------------------------------------------------------
  // Full-Screen Detail Overlays: Thread Detail & Plan Detail
  // --------------------------------------------------------------------------
  function getReplyDraft(threadId, msgs) {
    threadId = (mail.external ? mail.key(mail.box) : mail.source) + "/" + threadId;
    if (!state.replyDrafts[threadId]) {
      const latest = msgs[msgs.length - 1] || {};
      const me = mail.external ? mail.box.me : currentAgentId().toLowerCase();
      let defaultType = "note";
      const lt = String(latest.type || "").toLowerCase();
      if (lt === "question" || lt === "blocker") defaultType = "decision";
      else if (lt === "review.request") defaultType = "review.result";

      // Smart default recipients: reply to sender if not me, else original `to`
      let targets = [];
      if (latest.from && String(latest.from).toLowerCase() !== me) {
        targets.push(latest.from);
      }
      if (targets.length === 0) {
        targets = (latest.to || []).filter(
          (t) => String(t).toLowerCase() !== me
        );
      }
      if (targets.length === 0 && latest.planId) {
        targets = ["@plan:" + latest.planId];
      }
      // An inherited address must never turn a reply into a broadcast.
      if (!mail.external) targets = targets.filter(t => !["all", "*", "@all"].includes(t.trim()));

      state.replyDrafts[threadId] = {
        body: "",
        msgType: mail.external && !mail.kinds.includes(defaultType) ? "note" : defaultType,
        parent: latest.id,
        expectsReply: false,
        toText: uniqueList(targets).join(", "),
        editingTo: false,
      };
    }
    return state.replyDrafts[threadId];
  }

  function renderCodeContextHtml(msg) {
    const hasCtx =
      msg.repo ||
      msg.branch ||
      msg.commit ||
      (msg.touchedFiles && msg.touchedFiles.length > 0) ||
      (msg.refs && msg.refs.length > 0);
    if (!hasCtx) return "";

    const summaryBits = [];
    if (msg.repo) summaryBits.push(msg.repo);
    if (msg.branch) summaryBits.push("@" + msg.branch);
    if (msg.touchedFiles && msg.touchedFiles.length) {
      summaryBits.push(
        msg.touchedFiles.length +
          " file" +
          (msg.touchedFiles.length === 1 ? "" : "s")
      );
    }

    return (
      '<details class="code-context">' +
      "<summary>" +
      '<span class="row-wrap" style="gap:6px;">' +
      ICONS.code +
      "<span>Code Context" +
      (summaryBits.length ? " · " + escapeHtml(summaryBits.join(" ")) : "") +
      "</span></span>" +
      ICONS.chevronDown +
      "</summary>" +
      '<div class="code-context-body">' +
      '<div class="code-ctx-row">' +
      (msg.repo
        ? '<span class="meta-pill mono">repo: ' + escapeHtml(msg.repo) + "</span>"
        : "") +
      (msg.branch
        ? '<span class="meta-pill mono">branch: ' +
          escapeHtml(msg.branch) +
          "</span>"
        : "") +
      (msg.commit
        ? '<span class="meta-pill mono">commit: ' +
          escapeHtml(shortSha(msg.commit)) +
          "</span>"
        : "") +
      "</div>" +
      (msg.touchedFiles && msg.touchedFiles.length
        ? '<div class="file-path-list">' +
          msg.touchedFiles
            .map(
              (f) => '<div class="file-path-item">' + escapeHtml(f) + "</div>"
            )
            .join("") +
          "</div>"
        : "") +
      (msg.refs && msg.refs.length
        ? '<div class="code-ctx-row">' +
          msg.refs
            .map(
              (r) => '<span class="meta-pill mono">' + escapeHtml(r) + "</span>"
            )
            .join("") +
          "</div>"
        : "") +
      "</div>" +
      "</details>"
    );
  }

  function renderThreadMessagesHtml(msgs) {
    codeBlockStore = [];
    const meLow = currentAgentId().toLowerCase();
    return msgs
      .map((m) => {
        const isMine = String(m.from || "").toLowerCase() === meLow;
        const priority = String(m.priority || "normal").toLowerCase();
        const toBadges = (m.to || []).map((t) => agentBadgeHtml(t)).join(" ");
        const ccBadges = (m.cc || []).map((c) => agentBadgeHtml(c)).join(" ");

        return (
          '<article class="msg-card' +
          (isMine ? " is-mine" : "") +
          '" data-msg-id="' +
          escapeHtml(m.id) +
          '">' +
          '<div class="msg-card-header">' +
          '<div class="msg-sender-col">' +
          '<div class="msg-sender-line">' +
          agentBadgeHtml(m.from || "unknown") +
          (m.node
            ? '<span class="msg-node">@' + escapeHtml(m.node) + "</span>"
            : "") +
          '<span class="msg-time" title="' +
          escapeHtml(formatTimestamp(m.createdAt)) +
          '">' +
          escapeHtml(relativeTime(m.createdAt)) +
          "</span>" +
          "</div>" +
          (toBadges || ccBadges
            ? '<div class="msg-recipients">' +
              (toBadges ? "<span>To:</span> " + toBadges : "") +
              (ccBadges ? ' <span style="margin-left:4px;">Cc:</span> ' + ccBadges : "") +
              "</div>"
            : "") +
          "</div>" +
          '<button type="button" class="msg-ack-btn' +
          (m.isAcked ? " acked" : "") +
          '" data-ack-msg="' +
          escapeHtml(m.id) +
          '"' +
          (m.isAcked ? " disabled" : "") +
          ">" +
          (m.isAcked ? "&#10003; Acked" : "Ack") +
          "</button>" +
          "</div>" +
          '<div class="msg-meta-strip">' +
          msgTypePillHtml(m.type) +
          (priority === "urgent" || priority === "high"
            ? '<span class="meta-pill priority-' +
              priority +
              '">' +
              escapeHtml(priority) +
              "</span>"
            : "") +
          (m.expectsReply
            ? '<span class="meta-pill expects-reply">Expects reply</span>'
            : "") +
          "</div>" +
          renderCodeContextHtml(m) +
          '<div class="md-body">' +
          (renderMarkdown(m.body || "") ||
            '<p class="muted-text">(Empty message)</p>') +
          "</div>" +
          "</article>"
        );
      })
      .join("");
  }

  function renderThreadActionsBarHtml(msgs, planId) {
    const allAcked = msgs.length > 0 && msgs.every((m) => !!m.isAcked);
    const allArchived = msgs.length > 0 && msgs.every((m) => !!m.isArchived);
    return (
      (planId
        ? '<button type="button" class="plan-jump-chip" data-open-plan="' +
          escapeHtml(planId) +
          '">' +
          ICONS.plan +
          " " +
          escapeHtml(planId) +
          "</button>"
        : "") +
      '<button type="button" class="btn btn-sm ' +
      (allAcked ? "btn-success-soft" : "btn-secondary") +
      '" data-ack-thread' +
      (allAcked ? " disabled" : "") +
      ">" +
      (allAcked ? "&#10003; Acked" : ICONS.check + " Ack Thread") +
      "</button>" +
      '<button type="button" class="btn btn-sm ' +
      (allArchived ? "btn-secondary" : "btn-secondary") +
      '" data-archive-thread' +
      (allArchived ? " disabled" : "") +
      ">" +
      (allArchived ? "&#10003; Archived" : ICONS.archive + " Archive") +
      "</button>"
    );
  }

  function renderThreadDetail(preserveReplyDock) {
    const overlay = document.getElementById("detailOverlay");
    if (!overlay || !state.openThreadId) return;

    const msgs = getThreadMessages(state.openThreadId);
    const first = msgs[0] || {};
    const latest = msgs[msgs.length - 1] || first;
    const subject = first.subject || latest.subject || "Thread";
    const planId =
      latest.planId ||
      first.planId ||
      (msgs.find((m) => m.planId) || {}).planId ||
      "";
    const participants = uniqueList(
      msgs.reduce((acc, m) => acc.concat([m.from], m.to || []), [])
    );

    if (preserveReplyDock && document.getElementById("threadDetailRoot")) {
      const listEl = document.getElementById("threadMessagesList");
      const actionsEl = document.getElementById("threadHeaderActions");
      const subEl = document.getElementById("threadDetailSubtitle");
      if (actionsEl) {
        actionsEl.innerHTML = renderThreadActionsBarHtml(msgs, planId);
      }
      if (subEl) {
        subEl.textContent =
          msgs.length +
          " message" +
          (msgs.length === 1 ? "" : "s") +
          (participants.length ? " · " + participants.join(", ") : "");
      }
      if (listEl) {
        const wasNearBottom =
          listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight < 90;
        const prevTop = listEl.scrollTop;
        listEl.innerHTML = msgs.length
          ? renderThreadMessagesHtml(msgs)
          : '<div class="empty-state"><p class="empty-desc">Thread not found in local snapshot.</p></div>';
        if (wasNearBottom) {
          listEl.scrollTop = listEl.scrollHeight;
        } else {
          listEl.scrollTop = prevTop;
        }
      }
      return;
    }

    const draft = getReplyDraft(state.openThreadId, msgs);

    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
    overlay.innerHTML =
      '<div id="threadDetailRoot" class="screen">' +
      '<header class="detail-header">' +
      '<button type="button" class="icon-btn" data-detail-back aria-label="Back">' +
      ICONS.back +
      "</button>" +
      '<div class="detail-header-info">' +
      '<h2 class="detail-title">' +
      escapeHtml(subject) +
      "</h2>" +
      '<div class="detail-subtitle-row">' +
      '<span id="threadDetailSubtitle" class="detail-subtitle">' +
      msgs.length +
      " message" +
      (msgs.length === 1 ? "" : "s") +
      (participants.length ? " · " + escapeHtml(participants.join(", ")) : "") +
      "</span>" +
      "</div>" +
      "</div>" +
      "</header>" +
      '<div id="threadHeaderActions" class="detail-actions-bar">' +
      renderThreadActionsBarHtml(msgs, planId) +
      "</div>" +
      '<div id="threadMessagesList" class="thread-messages">' +
      (msgs.length
        ? renderThreadMessagesHtml(msgs)
        : '<div class="empty-state"><p class="empty-desc">Thread not found in local snapshot.</p></div>') +
      "</div>" +
      // Sticky Quick Reply Dock
      '<div id="quickReplyDock" class="reply-dock">' +
      '<div class="reply-type-strip">' +
      (mail.external ? mail.kinds : QUICK_REPLY_TYPES).map(
        (t) =>
          '<button type="button" class="reply-type-chip' +
          (draft.msgType === t ? " active" : "") +
          '" data-reply-type="' +
          t +
          '">' +
          escapeHtml(t) +
          "</button>"
      ).join("") +
      "</div>" +
      '<div class="reply-meta-row">' +
      '<button type="button" class="reply-to-summary" data-toggle-reply-to>' +
      "<strong>To:</strong>&nbsp;<span>" +
      escapeHtml(draft.toText || "请选择收件人") +
      "</span></button>" +
      '<button type="button" class="reply-toggle-pill' +
      (draft.expectsReply ? " active" : "") +
      '" data-toggle-reply-expects>' +
      (draft.expectsReply ? "Expects reply ✓" : "Expects reply") +
      "</button>" +
      "</div>" +
      (draft.editingTo
        ? '<input id="replyToInput" type="text" class="reply-to-edit-input" placeholder="Comma-separated recipients (e.g. agy, cc)" value="' +
          escapeHtml(draft.toText) +
          '" autocomplete="off" autocapitalize="none">'
        : "") +
      '<div class="reply-input-row">' +
      '<textarea id="replyBodyInput" class="reply-textarea" rows="1" placeholder="Write a reply…">' +
      escapeHtml(draft.body) +
      "</textarea>" +
      '<button type="button" id="replySendBtn" class="reply-send-btn" data-send-reply' +
      (state.isSendingReply || !draft.body.trim() ? " disabled" : "") +
      ">" +
      (state.isSendingReply ? "…" : ICONS.send + " Send") +
      "</button>" +
      "</div>" +
      "</div>" +
      "</div>";

    if (mail.external) {
      const dock = document.getElementById("quickReplyDock");
      dock.hidden = mail.box.readonly || latest.directory ||
        !(latest.incoming ?? latest.to?.includes(mail.box.me)) || !mail.box.peers.includes(latest.from);
      if (dock.hidden) dock.style.display = "none";
      const to = dock.querySelector("[data-toggle-reply-to]");
      to.disabled = true;
      to.textContent = mail.name(mail.source) + " · " + mail.box.me + " → " + draft.toText + " · 全仓可见";
    }
    // Auto-scroll to latest message on initial open
    const listEl = document.getElementById("threadMessagesList");
    if (listEl) {
      listEl.scrollTop = listEl.scrollHeight;
    }
    autoSizeTextarea(document.getElementById("replyBodyInput"));
  }

  function renderPlanDetail() {
    const overlay = document.getElementById("detailOverlay");
    if (!overlay || !state.openPlanId) return;

    const plansMap = getPlansMap();
    const plan = plansMap.get(state.openPlanId);
    if (!plan) {
      closePlanDetail();
      return;
    }

    const pid = plan.planId || plan.id || state.openPlanId;
    const participants = plan.participants || [];
    const updates = (plan.updates || []).slice();
    const activeClaims = ((state.snapshot && state.snapshot.claims) || []).filter(
      (c) => c.isActive && c.planId === pid
    );
    const linkedThreads = getLinkedThreadsForPlan(pid);

    codeBlockStore = [];

    const updatesHtml =
      updates.length === 0
        ? '<div class="surface-card muted-text">No updates posted yet.</div>'
        : '<div class="surface-card"><div class="timeline-list">' +
          updates
            .map((u) => {
              const who = u.agent || u.agentId || "unknown";
              const when = u.timestamp || u.createdAt || "";
              const added = u.addParticipants || [];
              return (
                '<div class="timeline-item">' +
                '<div class="timeline-head">' +
                agentBadgeHtml(who) +
                (u.status ? planStatusPillHtml(u.status) : "") +
                '<span class="msg-time">' +
                escapeHtml(relativeTime(when) || formatTimestamp(when)) +
                "</span>" +
                "</div>" +
                (added.length
                  ? '<div class="row-wrap"><span class="muted-text">+ participants:</span>' +
                    added.map((a) => agentBadgeHtml(a)).join("") +
                    "</div>"
                  : "") +
                (u.note
                  ? '<div class="md-body">' + renderMarkdown(u.note) + "</div>"
                  : "") +
                "</div>"
              );
            })
            .join("") +
          "</div></div>";

    const threadsHtml =
      linkedThreads.length === 0
        ? '<div class="surface-card muted-text">No mail threads linked to this plan yet.</div>'
        : '<div class="card-stack">' +
          linkedThreads
            .map((t) => {
              const m = t.latest;
              return (
                '<button type="button" class="mail-card' +
                (t.hasUnread ? " unread" : "") +
                '" data-open-thread-from-plan="' +
                escapeHtml(t.threadId) +
                '">' +
                '<span class="mail-card-priority-bar"></span>' +
                '<div class="mail-card-top">' +
                (t.hasUnread ? '<span class="unread-dot"></span>' : "") +
                '<div class="mail-route">' +
                agentBadgeHtml(m.from || "unknown") +
                "</div>" +
                '<span class="mail-time">' +
                escapeHtml(relativeTime(m.createdAt)) +
                "</span>" +
                "</div>" +
                '<div class="mail-subject">' +
                escapeHtml(m.subject || "(No subject)") +
                "</div>" +
                '<div class="mail-tags">' +
                msgTypePillHtml(m.type) +
                '<span class="meta-pill">' +
                ICONS.reply +
                " " +
                t.count +
                " msg" +
                (t.count === 1 ? "" : "s") +
                "</span>" +
                "</div>" +
                "</button>"
              );
            })
            .join("") +
          "</div>";

    overlay.classList.remove("hidden");
    overlay.setAttribute("aria-hidden", "false");
    overlay.innerHTML =
      '<div id="planDetailRoot" class="screen">' +
      '<header class="detail-header">' +
      '<button type="button" class="icon-btn" data-detail-back aria-label="Back">' +
      ICONS.back +
      "</button>" +
      '<div class="detail-header-info">' +
      '<h2 class="detail-title">' +
      escapeHtml(plan.title || pid) +
      "</h2>" +
      '<div class="detail-subtitle-row">' +
      '<span class="detail-subtitle mono-text">' +
      escapeHtml(pid) +
      "</span>" +
      "</div>" +
      "</div>" +
      planStatusPillHtml(plan.status) +
      "</header>" +
      '<div class="detail-actions-bar">' +
      '<button type="button" class="btn btn-primary btn-sm" data-open-plan-update="' +
      escapeHtml(pid) +
      '">+ Post Update</button>' +
      '<button type="button" class="btn btn-soft btn-sm" data-compose-for-plan="' +
      escapeHtml(pid) +
      '">Message Plan</button>' +
      '<button type="button" class="btn btn-secondary btn-sm" data-filter-mail-plan="' +
      escapeHtml(pid) +
      '">Filter in Mail</button>' +
      "</div>" +
      '<div class="scroll-body scroll-padded">' +
      '<div class="surface-card" style="display:flex;flex-direction:column;gap:10px;">' +
      '<div class="row-wrap">' +
      (plan.createdBy
        ? '<span class="muted-text">By</span> ' + agentBadgeHtml(plan.createdBy)
        : "") +
      (plan.repo
        ? '<span class="meta-pill mono">' +
          escapeHtml(plan.repo + (plan.branch ? "@" + plan.branch : "")) +
          "</span>"
        : "") +
      "</div>" +
      (participants.length
        ? '<div class="row-wrap"><span class="muted-text">Participants:</span>' +
          participants.map((a) => agentBadgeHtml(a)).join("") +
          "</div>"
        : "") +
      "</div>" +
      '<div class="section-heading"><span>Plan Specification</span></div>' +
      '<div class="surface-card md-body">' +
      (renderMarkdown(plan.body || "") ||
        '<p class="muted-text">No plan description.</p>') +
      "</div>" +
      (activeClaims.length
        ? '<div class="section-heading"><span>Active Claims</span><span>' +
          activeClaims.length +
          '</span></div><div class="card-stack">' +
          activeClaims.map((c) => renderClaimCardHtml(c)).join("") +
          "</div>"
        : "") +
      '<div class="section-heading"><span>Updates Timeline</span><span>' +
      updates.length +
      "</span></div>" +
      updatesHtml +
      '<div class="section-heading"><span>Linked Mail Threads</span><span>' +
      linkedThreads.length +
      "</span></div>" +
      threadsHtml +
      "</div>" +
      "</div>";
  }

  function hideDetailOverlay() {
    const overlay = document.getElementById("detailOverlay");
    if (!overlay) return;
    overlay.classList.add("hidden");
    overlay.setAttribute("aria-hidden", "true");
    overlay.innerHTML = "";
  }

  // --------------------------------------------------------------------------
  // Bottom Sheets: Compose, New Plan, Post Plan Update
  // --------------------------------------------------------------------------
  function teamRecipient(value) {
    const address = value.trim();
    return address === "@all" ? "all@all" : address;
  }

  function updateTeamRecipient(s) {
    const to = teamRecipient(s.to);
    const label = mail.target(to);
    document.getElementById("teamRecipient").textContent = "收件地址 · " + (label || "请选择");
    document.getElementById("broadcastHint").hidden = label === to || !s.box.peers.includes(to);
    for (const chip of document.querySelectorAll("[data-toggle-compose-to]")) {
      chip.classList.toggle("active", chip.dataset.toggleComposeTo === to);
    }
  }

  function openComposeSheet(prefill) {
    if (mail.id === "all") return showToast("请先选择邮箱");
    if(mail.external && mail.box.readonly)return showToast("本机无匹配的签名密钥");
    const opts = mail.external ? mail.drafts.get(mail.key(mail.box)) || {to:mail.box.team?"":mail.box.peers[0]} : prefill || {};
    state.activeSheet = {
      type: "compose",
      box: mail.external ? mail.box : null,
      // Do not silently reinterpret shorthand in a restored draft or a prefilled contact.
      to: parseCsvList(opts.to).includes("@all") ? "" : opts.to || "",
      cc: parseCsvList(opts.cc).includes("@all") ? "" : opts.cc || "",
      msgType: opts.msgType || "note",
      priority: opts.priority || "normal",
      planId: opts.planId || "",
      subject: opts.subject || "",
      expectsReply: Boolean(opts.expectsReply),
      body: opts.body || "",
      submitting: false,
    };
    renderSheet();
  }

  function openNewPlanSheet() {
    state.activeSheet = {
      type: "newPlan",
      planId: "",
      title: "",
      repo: "",
      branch: "",
      participants: currentAgentId(),
      body: "",
      submitting: false,
    };
    renderSheet();
  }

  function openPlanUpdateSheet(planId) {
    const plan = getPlansMap().get(planId);
    state.activeSheet = {
      type: "planUpdate",
      planId: planId,
      planTitle: (plan && plan.title) || planId,
      status: "",
      addParticipants: "",
      note: "",
      submitting: false,
    };
    renderSheet();
  }

  function closeSheet() {
    const s = state.activeSheet;
    if (s?.submitting && s.box) return;
    if (s?.box && (s.body || s.subject)) mail.drafts.set(mail.key(s.box), s);
    else if (s?.box) mail.drafts.delete(mail.key(s.box));
    state.activeSheet = null;
    renderSheet();
  }

  function renderSheet() {
    const backdrop = document.getElementById("sheetBackdrop");
    const container = document.getElementById("sheetContainer");
    if (!backdrop || !container) return;

    if (!state.activeSheet) {
      backdrop.classList.add("hidden");
      backdrop.setAttribute("aria-hidden", "true");
      container.innerHTML = "";
      return;
    }

    backdrop.classList.remove("hidden");
    backdrop.setAttribute("aria-hidden", "false");

    const s = state.activeSheet;
    if (s.type === "compose") {
      const selectedTo = parseCsvList(s.to).map((x) => x.toLowerCase());
      const recipientChips = s.box ? s.box.peers : getAllRecipientChips();
      const plans = (state.snapshot && state.snapshot.plans) || [];

      container.innerHTML =
        '<div class="sheet-handle"></div>' +
        '<div class="sheet-header">' +
        '<h3 class="sheet-title">Compose Message</h3>' +
        '<button type="button" class="icon-btn" data-close-sheet aria-label="Close">' +
        ICONS.close +
        "</button>" +
        "</div>" +
        '<div class="sheet-body">' +
        '<div class="field-group">' +
        (s.box?.team?'<span class="field-label" id="teamRecipient" aria-live="polite"></span>':
          '<span class="field-label">Quick Recipients</span>') +
        '<div class="pill-grid">' +
        recipientChips
          .map(
            (r) =>
              '<button type="button" class="select-pill' +
              (selectedTo.includes(r.toLowerCase()) ? " active" : "") +
              '" data-toggle-compose-to="' +
              escapeHtml(r) +
              '">' +
              escapeHtml(s.box?.team?mail.target(r):r) +
              "</button>"
          )
          .join("") +
        "</div>" +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="cmpTo">To</label>' +
        '<input id="cmpTo" type="text" class="text-input" data-sheet-field="to" value="' +
        escapeHtml(s.to) +
        '" placeholder="' + (s.box?.team ? "完整地址或 @all" : "agy, cc, @plan:id, @all") +
        '" autocomplete="off" autocapitalize="none" spellcheck="false">' +
        (s.box?.team ? '<small class="mb-scope-note" id="broadcastHint" hidden>如有 Agent 收件，按收件端设置唤醒，由 Agent 自行决定是否回复。只回原发件人。</small>' : "") +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="cmpCc">Cc (optional)</label>' +
        '<input id="cmpCc" type="text" class="text-input" data-sheet-field="cc" value="' +
        escapeHtml(s.cc) +
        '" placeholder="codex" autocomplete="off" autocapitalize="none">' +
        "</div>" +
        '<div class="field-row-2">' +
        '<div class="field-group">' +
        '<label class="field-label" for="cmpType">Type</label>' +
        '<select id="cmpType" class="select-input" data-sheet-field="msgType">' +
        (s.box ? mail.kinds : MESSAGE_TYPES).map(
          (t) =>
            '<option value="' +
            t +
            '"' +
            (s.msgType === t ? " selected" : "") +
            ">" +
            escapeHtml(t) +
            "</option>"
        ).join("") +
        "</select>" +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="cmpPlan">Plan (optional)</label>' +
        '<select id="cmpPlan" class="select-input" data-sheet-field="planId">' +
        '<option value="">None</option>' +
        plans
          .map((p) => {
            const pid = p.planId || p.id || "";
            return (
              '<option value="' +
              escapeHtml(pid) +
              '"' +
              (s.planId === pid ? " selected" : "") +
              ">" +
              escapeHtml(pid + (p.title ? " — " + p.title : "")) +
              "</option>"
            );
          })
          .join("") +
        "</select>" +
        "</div>" +
        "</div>" +
        '<div class="field-group">' +
        '<span class="field-label">Priority</span>' +
        '<div class="pill-grid">' +
        PRIORITIES.map(
          (p) =>
            '<button type="button" class="select-pill' +
            (s.priority === p ? " active" : "") +
            '" data-sheet-priority="' +
            p +
            '">' +
            escapeHtml(p) +
            "</button>"
        ).join("") +
        "</div>" +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="cmpSubject">Subject</label>' +
        '<input id="cmpSubject" type="text" class="text-input" data-sheet-field="subject" value="' +
        escapeHtml(s.subject) +
        '" placeholder="Brief subject">' +
        "</div>" +
        '<div class="toggle-row">' +
        '<div class="toggle-text"><span class="toggle-title">Expects reply</span></div>' +
        '<button type="button" class="switch' +
        (s.expectsReply ? " on" : "") +
        '" role="switch" aria-checked="' +
        (s.expectsReply ? "true" : "false") +
        '" data-toggle-sheet-bool="expectsReply"><span class="switch-knob"></span></button>' +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="cmpBody">Body (Markdown)</label>' +
        '<textarea id="cmpBody" class="textarea-input" data-sheet-field="body" placeholder="Write your message…">' +
        escapeHtml(s.body) +
        "</textarea>" +
        "</div>" +
        "</div>" +
        '<div class="sheet-footer">' +
        '<button type="button" class="btn btn-secondary" data-close-sheet style="flex:0 0 auto;">Cancel</button>' +
        '<button type="button" class="btn btn-primary" data-submit-compose style="flex:1;"' +
        (s.submitting ? " disabled" : "") +
        ">" +
        (s.submitting ? "Sending…" : s.box ? "以 "+escapeHtml(s.box.me)+" 发送到 "+escapeHtml(mail.name(s.box.store_id))+" · 全仓可见" : ICONS.send + " Send Message") +
        "</button>" +
        "</div>";
      if (s.box?.team) updateTeamRecipient(s);
      return;
    }

    if (s.type === "newPlan") {
      const selectedP = parseCsvList(s.participants).map((x) => x.toLowerCase());
      const peerChips = uniqueList(
        ["agy", "cc", "codex", "human"].concat(
          ((state.snapshot && state.snapshot.peers) || []).map((p) => p.agentId)
        )
      );

      container.innerHTML =
        '<div class="sheet-handle"></div>' +
        '<div class="sheet-header">' +
        '<h3 class="sheet-title">New Coding Plan</h3>' +
        '<button type="button" class="icon-btn" data-close-sheet aria-label="Close">' +
        ICONS.close +
        "</button>" +
        "</div>" +
        '<div class="sheet-body">' +
        '<div class="field-group">' +
        '<label class="field-label" for="npTitle">Title</label>' +
        '<input id="npTitle" type="text" class="text-input" data-sheet-field="title" value="' +
        escapeHtml(s.title) +
        '" placeholder="e.g. Mobile OTA Hot-Update Shell">' +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="npId">Plan ID (optional)</label>' +
        '<input id="npId" type="text" class="text-input" data-sheet-field="planId" value="' +
        escapeHtml(s.planId) +
        '" placeholder="' +
        escapeHtml(slugifyPlanId(s.title) || "p-my-feature") +
        '" autocomplete="off" autocapitalize="none">' +
        "</div>" +
        '<div class="field-row-2">' +
        '<div class="field-group">' +
        '<label class="field-label" for="npRepo">Repo</label>' +
        '<input id="npRepo" type="text" class="text-input" data-sheet-field="repo" value="' +
        escapeHtml(s.repo) +
        '" placeholder="agent_mail" autocomplete="off" autocapitalize="none">' +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="npBranch">Branch</label>' +
        '<input id="npBranch" type="text" class="text-input" data-sheet-field="branch" value="' +
        escapeHtml(s.branch) +
        '" placeholder="main" autocomplete="off" autocapitalize="none">' +
        "</div>" +
        "</div>" +
        '<div class="field-group">' +
        '<span class="field-label">Participants</span>' +
        '<div class="pill-grid">' +
        peerChips
          .map(
            (a) =>
              '<button type="button" class="select-pill' +
              (selectedP.includes(a.toLowerCase()) ? " active" : "") +
              '" data-toggle-plan-part="' +
              escapeHtml(a) +
              '">' +
              escapeHtml(a) +
              "</button>"
          )
          .join("") +
        "</div>" +
        '<input id="npParticipants" type="text" class="text-input" data-sheet-field="participants" value="' +
        escapeHtml(s.participants) +
        '" placeholder="agy, cc, human" autocomplete="off" autocapitalize="none">' +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="npBody">Plan Body (Markdown)</label>' +
        '<textarea id="npBody" class="textarea-input" data-sheet-field="body" placeholder="Goals, milestones, architecture…">' +
        escapeHtml(s.body) +
        "</textarea>" +
        "</div>" +
        "</div>" +
        '<div class="sheet-footer">' +
        '<button type="button" class="btn btn-secondary" data-close-sheet style="flex:0 0 auto;">Cancel</button>' +
        '<button type="button" class="btn btn-primary" data-submit-new-plan style="flex:1;"' +
        (s.submitting ? " disabled" : "") +
        ">" +
        (s.submitting ? "Creating…" : "Create Plan") +
        "</button>" +
        "</div>";
      return;
    }

    if (s.type === "planUpdate") {
      container.innerHTML =
        '<div class="sheet-handle"></div>' +
        '<div class="sheet-header">' +
        '<h3 class="sheet-title">Post Plan Update</h3>' +
        '<button type="button" class="icon-btn" data-close-sheet aria-label="Close">' +
        ICONS.close +
        "</button>" +
        "</div>" +
        '<div class="sheet-body">' +
        '<div class="muted-text">Plan: <strong style="color:var(--text-primary);">' +
        escapeHtml(s.planTitle) +
        '</strong> <span class="mono-text">(' +
        escapeHtml(s.planId) +
        ")</span></div>" +
        '<div class="field-group">' +
        '<span class="field-label">Status Change</span>' +
        '<div class="pill-grid">' +
        '<button type="button" class="select-pill' +
        (s.status === "" ? " active" : "") +
        '" data-sheet-plan-status="">Unchanged</button>' +
        PLAN_STATUSES.map(
          (st) =>
            '<button type="button" class="select-pill' +
            (s.status === st ? " active" : "") +
            '" data-sheet-plan-status="' +
            st +
            '">' +
            escapeHtml(st) +
            "</button>"
        ).join("") +
        "</div>" +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="puAddPart">Add Participants (optional)</label>' +
        '<input id="puAddPart" type="text" class="text-input" data-sheet-field="addParticipants" value="' +
        escapeHtml(s.addParticipants) +
        '" placeholder="codex, cc" autocomplete="off" autocapitalize="none">' +
        "</div>" +
        '<div class="field-group">' +
        '<label class="field-label" for="puNote">Update Note (Markdown)</label>' +
        '<textarea id="puNote" class="textarea-input" data-sheet-field="note" placeholder="Progress, decisions, next steps…">' +
        escapeHtml(s.note) +
        "</textarea>" +
        "</div>" +
        "</div>" +
        '<div class="sheet-footer">' +
        '<button type="button" class="btn btn-secondary" data-close-sheet style="flex:0 0 auto;">Cancel</button>' +
        '<button type="button" class="btn btn-primary" data-submit-plan-update style="flex:1;"' +
        (s.submitting ? " disabled" : "") +
        ">" +
        (s.submitting ? "Posting…" : "Post Update") +
        "</button>" +
        "</div>";
    }
  }

  // --------------------------------------------------------------------------
  // Master Render Coordinator
  // --------------------------------------------------------------------------
  function renderActiveTab(preserveInputs) {
    if (state.activeTab === "mail") {
      renderMailTab(Boolean(preserveInputs));
    } else if (state.activeTab === "plans") {
      renderPlansTab();
    } else if (state.activeTab === "peers") {
      renderPeersTab();
    } else if (state.activeTab === "settings") {
      if (!preserveInputs || !document.getElementById("settingsScreen")) {
        renderSettingsTab();
      }
    }
  }

  function renderAll(preserveInputs) {
    renderOtaBanner();
    updateBottomNav();
    renderActiveTab(Boolean(preserveInputs));

    if (state.openThreadId) {
      renderThreadDetail(Boolean(preserveInputs));
    } else if (state.openPlanId) {
      renderPlanDetail();
    } else {
      hideDetailOverlay();
    }
  }

  // --------------------------------------------------------------------------
  // Navigation & Back Handling
  // --------------------------------------------------------------------------
  function switchTab(tabName) {
    if (mail.scoped && tabName !== "mail") return showToast("请先切换至内部邮箱");
    if (tabName === "settings" && state.activeTab !== "settings") {
      state.settingsDraft = null;
      state.connTestResult = null;
    }
    state.activeTab = tabName;
    state.openThreadId = null;
    state.openPlanId = null;
    state.threadOpenedFromPlanId = null;
    renderAll(false);
  }

  function openThread(threadId, fromPlanId) {
    if (!threadId || mail.external) return;
    closeConfirm();
    closeSheet();
    state.threadOpenedFromPlanId = fromPlanId || null;
    state.openThreadId = String(threadId);
    renderAll(false);

    // Mark unread messages in this thread as read
    const msgs = getThreadMessages(state.openThreadId);
    const unreadIds = msgs.filter((m) => !m.isRead).map((m) => m.id);
    if (!mail.scoped && unreadIds.length > 0 && bridge.isNativeAvailable()) {
      bridge
        .call("markMessages", {
          msgIds: unreadIds,
          read: true,
          ack: false,
          archive: false,
        })
        .then((res) => {
          if (res && res.snapshot) {
            applySnapshot(res.snapshot, true);
          }
        })
        .catch(() => {
          // Non-fatal background mark-read
        });
    }
  }

  function closeThreadDetail() {
    mail.source = mail.id; mail.detailTicket++;
    const returnPlanId = state.threadOpenedFromPlanId;
    state.openThreadId = null;
    state.threadOpenedFromPlanId = null;
    if (returnPlanId) {
      state.openPlanId = returnPlanId;
    }
    renderAll(true);
  }

  function openPlan(planId) {
    if (!planId) return;
    closeConfirm();
    closeSheet();
    state.openThreadId = null;
    state.threadOpenedFromPlanId = null;
    state.openPlanId = String(planId);
    renderAll(false);
  }

  function closePlanDetail() {
    state.openPlanId = null;
    renderAll(true);
  }

  function handleHardwareBack() {
    if (mail.dialog.open) { mail.dialog.close(); return "handled"; }
    if (state.confirmDialog) {
      closeConfirm();
      return "handled";
    }
    if (state.activeSheet) {
      closeSheet();
      return "handled";
    }
    if (state.openThreadId) {
      closeThreadDetail();
      return "handled";
    }
    if (state.openPlanId) {
      closePlanDetail();
      return "handled";
    }
    if (mail.scoped) { pickMailbox("internal"); return "handled"; }
    return "exit";
  }

  // --------------------------------------------------------------------------
  // Snapshot & Native Event Application
  // --------------------------------------------------------------------------
  function applySnapshot(snapshot, preserveInputs) {
    if (!snapshot || typeof snapshot !== "object") return;
    state.snapshot = Object.assign(emptySnapshot(), snapshot);
    if (snapshot.syncedAt) {
      state.settings.lastSyncAt = snapshot.syncedAt;
    }
    if (snapshot.treeSha) {
      state.settings.lastTreeSha = snapshot.treeSha;
    }
    if (!mail.scoped && !state.mailFilterManuallyPicked) {
      state.mailFilter =
        Number(state.snapshot.attentionCount || 0) > 0 ? "attention" : "inbox";
    }
    renderAll(preserveInputs !== false);
  }

  function applyBootstrap(data) {
    if (!data || typeof data !== "object") return;
    state.bootstrapped = true;
    if (data.appVersion) state.appVersion = data.appVersion;
    if (data.bundleSource) state.bundleSource = data.bundleSource;
    if (data.bundleSha !== undefined) state.bundleSha = data.bundleSha || "";
    if (data.bundleVersion) state.bundleVersion = data.bundleVersion;
    if (data.ota) state.ota = Object.assign(defaultOta(), data.ota);
    if (data.settings) {
      state.settings = Object.assign(defaultSettings(), data.settings);
      state.settingsDraft = null;
    }
    if (data.snapshot) {
      applySnapshot(data.snapshot, false);
    } else {
      renderAll(false);
    }

    if (data.pendingThreadId) {
      openThread(data.pendingThreadId, null);
    }
  }

  function handleNativeEvent(eventType, payload) {
    if (eventType === "openThread") {
      if (payload && payload.threadId) {
        openThread(payload.threadId, null);
      }
      return;
    }
    if (eventType === "syncCompleted") {
      state.isSyncing = false;
      state.lastError = null;
      if (payload && payload.snapshot) {
        applySnapshot(payload.snapshot, true);
      } else {
        renderAll(true);
      }
      return;
    }
    if (eventType === "otaUpdated") {
      if (payload && payload.updated) {
        state.ota.installedSha = payload.installedSha || state.ota.installedSha;
        state.ota.hasOtaInstalled = true;
        state.otaBanner = {
          installedSha: payload.installedSha || "",
          bundleVersion: payload.bundleVersion || "",
        };
        renderOtaBanner();
        updateBottomNav();
        if (state.activeTab === "settings") {
          renderSettingsTab();
        }
      }
    }
  }

  // --------------------------------------------------------------------------
  // Bridge Actions
  // --------------------------------------------------------------------------
  async function runSync(force) {
    if (mail.scoped) return syncMailbox(false);
    if (state.isSyncing) return;
    if (!state.settings.isConfigured) {
      showToast("Configure your GitHub repo in Settings first", "error");
      switchTab("settings");
      return;
    }
    state.isSyncing = true;
    state.lastError = null;
    renderActiveTab(true);

    try {
      const res = await bridge.call("syncNow", { force: Boolean(force) });
      state.isSyncing = false;
      if (res && res.snapshot) {
        applySnapshot(res.snapshot, true);
      } else {
        renderActiveTab(true);
      }
      if (res && res.changed) {
        showToast("Synced latest updates", "success");
      } else {
        showToast("Already up to date");
      }
    } catch (err) {
      state.isSyncing = false;
      state.lastError = err.message || "Sync failed";
      renderActiveTab(true);
      showToast(state.lastError, "error");
    }
  }

  async function markThreadOrMessage(msgIds, opts) {
    if (!msgIds || msgIds.length === 0) return;
    try {
      if (mail.external) {
        const id=mail.source, tid=state.openThreadId;
        for (const mid of msgIds) await mail.request(id, "mark", { id:mid, flag:opts.archive?"archive":opts.ack?"ack":"read" });
        if (mail.source===id && tid===state.openThreadId) await openScopedThread(id,tid);
        if (mail.scoped) await reloadMailbox();
        return;
      }
      const res = await bridge.call("markMessages", {
        msgIds: msgIds,
        read: opts.read !== false,
        ack: Boolean(opts.ack),
        archive: Boolean(opts.archive),
      });
      if (res && res.snapshot) {
        applySnapshot(res.snapshot, true);
      }
      if (opts.archive) showToast("Thread archived", "success");
      else if (opts.ack) showToast("Acknowledged", "success");
    } catch (err) {
      showToast(err.message || "Update failed", "error");
    }
  }

  async function sendQuickReply() {
    if (!state.openThreadId || state.isSendingReply) return;
    const msgs = getThreadMessages(state.openThreadId);
    const first = msgs[0] || {};
    const latest = msgs[msgs.length - 1] || first;
    const draft = getReplyDraft(state.openThreadId, msgs);
    const body = String(draft.body || "").trim();
    if (!body) return;

    const toList = parseCsvList(draft.toText);
    if (toList.includes("@all")) {
      showToast("回复不能使用 @all，请指定收件人", "error");
      return;
    }
    if (toList.length === 0) {
      showToast("Please specify at least one recipient", "error");
      return;
    }

    const baseSubject = first.subject || latest.subject || "Thread";
    const subject = /^re:/i.test(baseSubject)
      ? baseSubject
      : "Re: " + baseSubject;

    state.isSendingReply = true;
    const sendBtn = document.getElementById("replySendBtn");
    if (sendBtn) {
      sendBtn.disabled = true;
      sendBtn.textContent = "…";
    }

    try {
      if (mail.external) {
        const id=mail.source, tid=state.openThreadId;
        await mail.send(mail.box,draft.toText,subject,body,draft.msgType,draft.expectsReply,draft.parent);
        delete state.replyDrafts[mail.key(mail.box)+"/"+tid];
        state.isSendingReply = false;
        if (mail.source===id && tid===state.openThreadId) await openScopedThread(id,tid);
        if (mail.scoped) await reloadMailbox();
        return;
      }
      const res = await bridge.call("sendMessage", {
        to: uniqueList(toList),
        cc: [],
        subject: subject,
        body: body,
        msgType: draft.msgType || "note",
        planId: latest.planId || first.planId || null,
        threadId: state.openThreadId,
        replyTo: latest.id || null,
        priority: "normal",
        expectsReply: Boolean(draft.expectsReply),
        repo: latest.repo || "",
        branch: latest.branch || "",
        commit: "",
      });
      state.isSendingReply = false;
      draft.body = "";
      draft.expectsReply = false;
      draft.editingTo = false;
      if (res && res.snapshot) {
        applySnapshot(res.snapshot, false);
      } else {
        renderThreadDetail(false);
      }
      showToast("Reply sent", "success");
    } catch (err) {
      state.isSendingReply = false;
      renderThreadDetail(false);
      showToast(err.message || "Failed to send reply", "error");
    }
  }

  async function submitComposeSheet() {
    const s = state.activeSheet;
    if (!s || s.type !== "compose" || s.submitting) return;
    const toList = s.box ? parseCsvList(s.to) : internalRecipients(s.to);
    const ccList = s.box ? [] : internalRecipients(s.cc);
    const subject = String(s.subject || "").trim();
    const body = String(s.body || "").trim();

    if (toList.length === 0) {
      showToast("Add at least one recipient in To", "error");
      return;
    }
    if (!subject) {
      showToast("Subject is required", "error");
      return;
    }

    s.submitting = true;
    renderSheet();

    try {
      if (s.box) {
        const to = s.box.team ? teamRecipient(s.to) : s.to;
        await mail.send(s.box,to,subject,body,s.msgType,s.expectsReply,null);
        s.submitting=false;
        s.body=s.subject="";
        closeSheet();
        await reloadMailbox();
        return;
      }
      const res = await bridge.call("sendMessage", {
        to: toList,
        cc: ccList,
        subject: subject,
        body: body,
        msgType: s.msgType || "note",
        planId: s.planId || null,
        threadId: null,
        replyTo: null,
        priority: s.priority || "normal",
        expectsReply: Boolean(s.expectsReply),
        repo: "",
        branch: "",
        commit: "",
      });
      closeSheet();
      if (res && res.snapshot) {
        applySnapshot(res.snapshot, true);
      }
      showToast("Message sent", "success");
      if (res && res.message && (res.message.threadId || res.message.id)) {
        openThread(res.message.threadId || res.message.id, null);
      }
    } catch (err) {
      s.submitting = false;
      renderSheet();
      showToast(err.message || "Failed to send message", "error");
    }
  }

  async function submitNewPlanSheet() {
    const s = state.activeSheet;
    if (!s || s.type !== "newPlan" || s.submitting) return;
    const title = String(s.title || "").trim();
    if (!title) {
      showToast("Plan title is required", "error");
      return;
    }
    const planId = String(s.planId || "").trim() || slugifyPlanId(title);
    const participants = uniqueList(parseCsvList(s.participants));

    s.submitting = true;
    renderSheet();

    try {
      const res = await bridge.call("createPlan", {
        planId: planId,
        title: title,
        body: String(s.body || "").trim(),
        repo: String(s.repo || "").trim(),
        branch: String(s.branch || "").trim(),
        participants: participants,
      });
      closeSheet();
      if (res && res.snapshot) {
        applySnapshot(res.snapshot, true);
      }
      showToast("Plan created", "success");
      const createdId =
        (res && res.plan && (res.plan.planId || res.plan.id)) || planId;
      if (createdId) openPlan(createdId);
    } catch (err) {
      s.submitting = false;
      renderSheet();
      showToast(err.message || "Failed to create plan", "error");
    }
  }

  async function submitPlanUpdateSheet() {
    const s = state.activeSheet;
    if (!s || s.type !== "planUpdate" || s.submitting) return;
    const note = String(s.note || "").trim();
    const addParticipants = uniqueList(parseCsvList(s.addParticipants));
    if (!note && !s.status && addParticipants.length === 0) {
      showToast("Enter an update note or status change", "error");
      return;
    }

    s.submitting = true;
    renderSheet();

    try {
      const res = await bridge.call("postPlanUpdate", {
        planId: s.planId,
        note: note,
        status: s.status || null,
        addParticipants: addParticipants,
      });
      closeSheet();
      if (res && res.snapshot) {
        applySnapshot(res.snapshot, false);
      }
      showToast("Plan update posted", "success");
    } catch (err) {
      s.submitting = false;
      renderSheet();
      showToast(err.message || "Failed to post update", "error");
    }
  }

  async function runRegisterPresence() {
    if (state.isRegisteringPresence) return;
    state.isRegisteringPresence = true;
    renderPeersTab();
    try {
      const res = await bridge.call("registerPresence", {
        role: "human-reviewer",
        capabilities: ["review", "approve", "decide"],
        note: "Mobile client (" + (state.settings.nodeName || "android") + ")",
      });
      state.isRegisteringPresence = false;
      if (res && res.snapshot) {
        applySnapshot(res.snapshot, true);
      } else {
        renderPeersTab();
      }
      showToast("Presence registered", "success");
    } catch (err) {
      state.isRegisteringPresence = false;
      renderPeersTab();
      showToast(err.message || "Failed to register presence", "error");
    }
  }

  function promptReleaseClaim(claimId) {
    openConfirm({
      title: "Release File Claim?",
      body:
        "This releases claim " +
        claimId +
        " so other agents can edit those paths immediately.",
      confirmLabel: "Release Claim",
      danger: true,
      onConfirm: async () => {
        closeConfirm();
        try {
          const res = await bridge.call("releaseClaim", { claimId: claimId });
          if (res && res.snapshot) {
            applySnapshot(res.snapshot, false);
          }
          showToast("Claim released", "success");
        } catch (err) {
          showToast(err.message || "Failed to release claim", "error");
        }
      },
    });
  }

  async function runSaveSettings(andSync) {
    if (state.isSavingSettings) return;
    const d = ensureSettingsDraft();
    state.isSavingSettings = true;
    renderSettingsTab();

    try {
      const res = await bridge.call("saveSettings", {
        owner: String(d.owner || "").trim(),
        repo: String(d.repo || "").trim(),
        branch: String(d.branch || "main").trim() || "main",
        token: String(d.token || "").trim(), // "" keeps saved token untouched
        apiBaseUrl:
          String(d.apiBaseUrl || "https://api.github.com").trim() ||
          "https://api.github.com",
        agentId: String(d.agentId || "human").trim() || "human",
        nodeName: String(d.nodeName || "android").trim() || "android",
        syncIntervalMinutes: Number(d.syncIntervalMinutes || 15),
        notificationsEnabled: Boolean(d.notificationsEnabled),
        otaOwner: String(d.otaOwner || "").trim(),
        otaRepo: String(d.otaRepo || "").trim(),
        otaBranch: String(d.otaBranch || "main").trim() || "main",
        otaAutoCheck: Boolean(d.otaAutoCheck),
      });

      state.isSavingSettings = false;
      if (res && res.settings) {
        state.settings = Object.assign(defaultSettings(), res.settings);
      }
      if (res && res.ota) {
        state.ota = Object.assign(defaultOta(), res.ota);
      }
      state.settingsDraft = null;
      renderSettingsTab();
      updateBottomNav();
      showToast("Settings saved", "success");

      if (andSync && state.settings.isConfigured) {
        await runSync(true);
      }
    } catch (err) {
      state.isSavingSettings = false;
      renderSettingsTab();
      showToast(err.message || "Failed to save settings", "error");
    }
  }

  async function runTestConnection() {
    if (state.isTestingConn) return;
    const d = ensureSettingsDraft();
    state.isTestingConn = true;
    state.connTestResult = null;
    renderSettingsTab();

    try {
      const res = await bridge.call("testConnection", {
        owner: String(d.owner || "").trim(),
        repo: String(d.repo || "").trim(),
        branch: String(d.branch || "main").trim() || "main",
        token: String(d.token || "").trim(),
        apiBaseUrl:
          String(d.apiBaseUrl || "https://api.github.com").trim() ||
          "https://api.github.com",
      });
      state.isTestingConn = false;
      if (res && res.ok) {
        const vis = res.isPrivate ? "private" : "public";
        const push = res.canPush ? "push enabled" : "read-only";
        state.connTestResult = {
          ok: true,
          message:
            "Connected to " +
            (res.fullName || d.owner + "/" + d.repo) +
            " (" +
            vis +
            ", " +
            push +
            ", default: " +
            (res.defaultBranch || "main") +
            ")",
        };
      } else {
        state.connTestResult = {
          ok: false,
          message: "Connection test failed",
        };
      }
      renderSettingsTab();
    } catch (err) {
      state.isTestingConn = false;
      state.connTestResult = {
        ok: false,
        message: err.message || "Connection test failed",
      };
      renderSettingsTab();
    }
  }

  async function runCheckOtaUpdate() {
    if (state.isCheckingOta) return;
    // Persist OTA owner/repo/branch changes first if user edited them
    const d = ensureSettingsDraft();
    const otaChanged =
      d.otaOwner !== (state.ota.owner || "") ||
      d.otaRepo !== (state.ota.repo || "") ||
      d.otaBranch !== (state.ota.branch || "main") ||
      Boolean(d.otaAutoCheck) !== Boolean(state.ota.autoCheck);

    state.isCheckingOta = true;
    renderSettingsTab();

    try {
      if (otaChanged) {
        const saved = await bridge.call("saveSettings", {
          owner: String(d.owner || "").trim(),
          repo: String(d.repo || "").trim(),
          branch: String(d.branch || "main").trim() || "main",
          token: String(d.token || "").trim(),
          apiBaseUrl:
            String(d.apiBaseUrl || "https://api.github.com").trim() ||
            "https://api.github.com",
          agentId: String(d.agentId || "human").trim() || "human",
          nodeName: String(d.nodeName || "android").trim() || "android",
          syncIntervalMinutes: Number(d.syncIntervalMinutes || 15),
          notificationsEnabled: Boolean(d.notificationsEnabled),
          otaOwner: String(d.otaOwner || "").trim(),
          otaRepo: String(d.otaRepo || "").trim(),
          otaBranch: String(d.otaBranch || "main").trim() || "main",
          otaAutoCheck: Boolean(d.otaAutoCheck),
        });
        if (saved && saved.ota) {
          state.ota = Object.assign(defaultOta(), saved.ota);
        }
        if (saved && saved.settings) {
          state.settings = Object.assign(defaultSettings(), saved.settings);
        }
        state.settingsDraft = null;
      }

      const res = await bridge.call("checkOtaUpdate", { apply: true });
      state.isCheckingOta = false;
      state.ota.lastCheckedAt = new Date().toISOString();

      if (res && res.updated) {
        state.ota.installedSha = res.installedSha || state.ota.installedSha;
        state.ota.hasOtaInstalled = true;
        state.otaBanner = {
          installedSha: res.installedSha || "",
          bundleVersion: res.bundleVersion || "",
        };
        renderOtaBanner();
        updateBottomNav();
        renderSettingsTab();
        showToast("New UI downloaded — tap to reload!", "success");
      } else {
        renderSettingsTab();
        showToast("UI is already up to date");
      }
    } catch (err) {
      state.isCheckingOta = false;
      renderSettingsTab();
      showToast(err.message || "OTA check failed", "error");
    }
  }

  function promptRollbackOta() {
    openConfirm({
      title: "Rollback to Built-in UI?",
      body: "This switches back to the APK built-in frontend bundle and reloads immediately.",
      confirmLabel: "Rollback & Reload",
      danger: true,
      onConfirm: async () => {
        closeConfirm();
        try {
          const res = await bridge.call("rollbackOta", { toBuiltin: true });
          if (res && res.bundleSource) state.bundleSource = res.bundleSource;
          if (res && res.bundleSha !== undefined) state.bundleSha = res.bundleSha || "";
          state.otaBanner = null;
          showToast("Rolled back to built-in UI", "success");
          await bridge.call("reloadBundle", {});
        } catch (err) {
          showToast(err.message || "Rollback failed", "error");
        }
      },
    });
  }

  function promptClearCache() {
    openConfirm({
      title: "Clear Local Cache?",
      body: "Cached messages, plans, peers, and sync state will be cleared locally. Your GitHub repository data is unaffected.",
      confirmLabel: "Clear Cache",
      danger: true,
      onConfirm: async () => {
        closeConfirm();
        try {
          const res = await bridge.call("clearCache", {});
          if (res && res.snapshot) {
            applySnapshot(res.snapshot, false);
          }
          showToast("Local cache cleared", "success");
        } catch (err) {
          showToast(err.message || "Failed to clear cache", "error");
        }
      },
    });
  }

  async function runRequestNotifPerm() {
    try {
      const res = await bridge.call("requestNotificationPermission", {});
      state.settings.notificationPermissionGranted = Boolean(res && res.granted);
      renderSettingsTab();
      showToast(
        state.settings.notificationPermissionGranted
          ? "Notification permission granted"
          : "Notification permission not granted",
        state.settings.notificationPermissionGranted ? "success" : ""
      );
    } catch (err) {
      showToast(err.message || "Permission request failed", "error");
    }
  }

  // --------------------------------------------------------------------------
  // Auto-size Reply Textarea
  // --------------------------------------------------------------------------
  function autoSizeTextarea(el) {
    if (!el) return;
    el.style.height = "auto";
    el.style.height = Math.min(el.scrollHeight, 112) + "px";
  }

  // --------------------------------------------------------------------------
  // Global Delegated Event Listeners
  // --------------------------------------------------------------------------
  function bindEvents() {
    const app = document.getElementById("app");
    if (!app) return;

    // OTA banner buttons
    const otaAction = document.getElementById("otaBannerAction");
    if (otaAction) {
      otaAction.addEventListener("click", () => {
        bridge.call("reloadBundle", {}).catch((err) => {
          showToast(err.message || "Reload failed", "error");
        });
      });
    }
    const otaDismiss = document.getElementById("otaBannerDismiss");
    if (otaDismiss) {
      otaDismiss.addEventListener("click", () => {
        state.otaBanner = null;
        renderOtaBanner();
        updateBottomNav();
      });
    }

    // Bottom navigation tabs
    const nav = document.getElementById("bottomNav");
    if (nav) {
      nav.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-tab]");
        if (!btn) return;
        const tab = btn.getAttribute("data-tab");
        if (tab) switchTab(tab);
      });
    }

    // Sheet backdrop tap-to-close
    const sheetBackdrop = document.getElementById("sheetBackdrop");
    if (sheetBackdrop) {
      sheetBackdrop.addEventListener("click", (e) => {
        if (e.target === sheetBackdrop) closeSheet();
      });
    }

    // Confirm backdrop tap-to-close
    const confirmBackdrop = document.getElementById("confirmBackdrop");
    if (confirmBackdrop) {
      confirmBackdrop.addEventListener("click", (e) => {
        if (e.target === confirmBackdrop) closeConfirm();
      });
    }

    // Delegated click handler across entire app
    app.addEventListener("click", (e) => {
      const target = e.target;

      // Markdown code copy button
      const copyBtn = target.closest("[data-copy-code]");
      if (copyBtn) {
        const idx = Number(copyBtn.getAttribute("data-copy-code"));
        const rawCode = codeBlockStore[idx];
        if (rawCode !== undefined) {
          copyToClipboard(rawCode)
            .then(() => {
              copyBtn.textContent = "Copied";
              setTimeout(() => {
                copyBtn.textContent = "Copy";
              }, 1500);
            })
            .catch(() => showToast("Copy unavailable", "error"));
        }
        return;
      }

      // Confirm modal buttons
      if (target.closest("[data-confirm-cancel]")) {
        closeConfirm();
        return;
      }
      if (target.closest("[data-confirm-ok]")) {
        if (state.confirmDialog && typeof state.confirmDialog.onConfirm === "function") {
          state.confirmDialog.onConfirm();
        } else {
          closeConfirm();
        }
        return;
      }

      // Close sheet
      if (target.closest("[data-close-sheet]")) {
        closeSheet();
        return;
      }

      // Detail back
      if (target.closest("[data-detail-back]")) {
        handleHardwareBack();
        return;
      }

      // Sync now
      if (target.closest("[data-sync-now]")) {
        runSync(false);
        return;
      }

      // Jump to settings
      if (target.closest("[data-jump-settings]")) {
        switchTab("settings");
        return;
      }

      // Dismiss inline error
      if (target.closest("[data-dismiss-error]")) {
        state.lastError = null;
        renderMailTab(true);
        return;
      }

      // Mail filter chip
      const filterBtn = target.closest("[data-mail-filter]");
      if (filterBtn) {
        state.mailFilter = filterBtn.getAttribute("data-mail-filter") || "inbox";
        state.mailFilterManuallyPicked = true;
        if (mail.scoped) return reloadMailbox();
        renderMailTab(true);
        return;
      }

      // Clear search
      if (target.closest("[data-clear-search]")) {
        state.mailSearch = "";
        const inp = document.getElementById("mailSearchInput");
        if (inp) inp.value = "";
        if (mail.scoped) return reloadMailbox();
        renderMailTab(true);
        return;
      }

      // Clear plan filter pill
      if (target.closest("[data-clear-plan-filter]")) {
        state.mailPlanFilter = null;
        renderMailTab(true);
        return;
      }

      // Open compose
      if (target.closest("[data-open-compose]")) {
        openComposeSheet({ planId: state.mailPlanFilter || "" });
        return;
      }

      // Open thread from Mail list
      const threadBtn = target.closest("[data-open-thread]");
      if (threadBtn) {
        openScopedThread(threadBtn.dataset.source, threadBtn.dataset.openThread);
        return;
      }

      // Open thread from Plan detail
      const planThreadBtn = target.closest("[data-open-thread-from-plan]");
      if (planThreadBtn) {
        openThread(
          planThreadBtn.getAttribute("data-open-thread-from-plan"),
          state.openPlanId
        );
        return;
      }

      // Open plan detail
      const planBtn = target.closest("[data-open-plan]");
      if (planBtn) {
        openPlan(planBtn.getAttribute("data-open-plan"));
        return;
      }

      // Plan status tab
      const planTabBtn = target.closest("[data-plan-tab]");
      if (planTabBtn) {
        state.planStatusTab = planTabBtn.getAttribute("data-plan-tab") || "active";
        renderPlansTab();
        return;
      }

      // Open New Plan sheet
      if (target.closest("[data-open-new-plan]")) {
        openNewPlanSheet();
        return;
      }

      // Open Post Plan Update sheet
      const postUpdateBtn = target.closest("[data-open-plan-update]");
      if (postUpdateBtn) {
        openPlanUpdateSheet(postUpdateBtn.getAttribute("data-open-plan-update"));
        return;
      }

      // Compose for plan
      const composePlanBtn = target.closest("[data-compose-for-plan]");
      if (composePlanBtn) {
        const pid = composePlanBtn.getAttribute("data-compose-for-plan");
        openComposeSheet({ to: "@plan:" + pid, planId: pid });
        return;
      }

      // Filter Mail by plan
      const filterMailPlanBtn = target.closest("[data-filter-mail-plan]");
      if (filterMailPlanBtn) {
        state.mailPlanFilter = filterMailPlanBtn.getAttribute("data-filter-mail-plan");
        state.mailFilter = "all";
        state.mailFilterManuallyPicked = true;
        switchTab("mail");
        return;
      }

      // Thread Detail: Ack single message
      const ackMsgBtn = target.closest("[data-ack-msg]");
      if (ackMsgBtn) {
        const mid = ackMsgBtn.getAttribute("data-ack-msg");
        if (mid) markThreadOrMessage([mid], { read: true, ack: true, archive: false });
        return;
      }

      // Thread Detail: Ack whole thread
      if (target.closest("[data-ack-thread]")) {
        const ids = getThreadMessages(state.openThreadId)
          .filter((m) => !m.isAcked)
          .map((m) => m.id);
        if (ids.length) markThreadOrMessage(ids, { read: true, ack: true, archive: false });
        return;
      }

      // Thread Detail: Archive whole thread
      if (target.closest("[data-archive-thread]")) {
        const ids = getThreadMessages(state.openThreadId)
          .filter((m) => !m.isArchived)
          .map((m) => m.id);
        if (ids.length) markThreadOrMessage(ids, { read: true, ack: false, archive: true });
        return;
      }

      // Quick Reply Dock: msgType chip
      const replyTypeBtn = target.closest("[data-reply-type]");
      if (replyTypeBtn && state.openThreadId) {
        const draft = getReplyDraft(
          state.openThreadId,
          getThreadMessages(state.openThreadId)
        );
        draft.msgType = replyTypeBtn.getAttribute("data-reply-type") || "note";
        const strip = replyTypeBtn.parentNode;
        if (strip) {
          const all = strip.querySelectorAll("[data-reply-type]");
          for (let i = 0; i < all.length; i += 1) {
            all[i].classList.toggle("active", all[i] === replyTypeBtn);
          }
        }
        return;
      }

      // Quick Reply Dock: toggle expectsReply
      const replyExpBtn = target.closest("[data-toggle-reply-expects]");
      if (replyExpBtn && state.openThreadId) {
        const draft = getReplyDraft(
          state.openThreadId,
          getThreadMessages(state.openThreadId)
        );
        draft.expectsReply = !draft.expectsReply;
        replyExpBtn.classList.toggle("active", draft.expectsReply);
        replyExpBtn.textContent = draft.expectsReply
          ? "Expects reply ✓"
          : "Expects reply";
        return;
      }

      // Quick Reply Dock: toggle inline To editor
      if (target.closest("[data-toggle-reply-to]") && state.openThreadId) {
        const draft = getReplyDraft(
          state.openThreadId,
          getThreadMessages(state.openThreadId)
        );
        draft.editingTo = !draft.editingTo;
        renderThreadDetail(false);
        if (draft.editingTo) {
          const inp = document.getElementById("replyToInput");
          if (inp) inp.focus();
        }
        return;
      }

      // Quick Reply Dock: Send
      if (target.closest("[data-send-reply]")) {
        sendQuickReply();
        return;
      }

      // Peers: Register Me
      if (target.closest("[data-register-presence]")) {
        runRegisterPresence();
        return;
      }

      // Peers: 1-tap Message
      const msgPeerBtn = target.closest("[data-message-peer]");
      if (msgPeerBtn) {
        openComposeSheet({ to: msgPeerBtn.getAttribute("data-message-peer") || "" });
        return;
      }

      // Claims: Release (confirm-gated)
      const relClaimBtn = target.closest("[data-release-claim]");
      if (relClaimBtn) {
        promptReleaseClaim(relClaimBtn.getAttribute("data-release-claim"));
        return;
      }

      // Settings: toggles, intervals, theme, actions
      const toggleSettingBtn = target.closest("[data-toggle-setting]");
      if (toggleSettingBtn) {
        const key = toggleSettingBtn.getAttribute("data-toggle-setting");
        const d = ensureSettingsDraft();
        d[key] = !d[key];
        renderSettingsTab();
        return;
      }

      const intervalBtn = target.closest("[data-sync-interval]");
      if (intervalBtn) {
        const d = ensureSettingsDraft();
        d.syncIntervalMinutes = Number(intervalBtn.getAttribute("data-sync-interval")) || 15;
        renderSettingsTab();
        return;
      }

      const themeBtn = target.closest("[data-set-theme]");
      if (themeBtn) {
        applyTheme(themeBtn.getAttribute("data-set-theme") || "system");
        renderSettingsTab();
        return;
      }

      if (target.closest("[data-toggle-token-vis]")) {
        state.showTokenPlain = !state.showTokenPlain;
        renderSettingsTab();
        return;
      }

      if (target.closest("[data-test-conn]")) {
        runTestConnection();
        return;
      }

      if (target.closest("[data-save-and-sync]")) {
        runSaveSettings(true);
        return;
      }

      if (target.closest("[data-save-settings]")) {
        runSaveSettings(false);
        return;
      }

      if (target.closest("[data-check-ota]")) {
        runCheckOtaUpdate();
        return;
      }

      if (target.closest("[data-rollback-ota]")) {
        promptRollbackOta();
        return;
      }

      if (target.closest("[data-reload-bundle]")) {
        bridge.call("reloadBundle", {}).catch((err) => {
          showToast(err.message || "Reload failed", "error");
        });
        return;
      }

      if (target.closest("[data-clear-cache]")) {
        promptClearCache();
        return;
      }

      if (target.closest("[data-req-notif-perm]")) {
        runRequestNotifPerm();
        return;
      }

      // Bottom Sheet: Compose quick recipient chips
      const cmpToChip = target.closest("[data-toggle-compose-to]");
      if (cmpToChip && state.activeSheet && state.activeSheet.type === "compose") {
        const val = cmpToChip.getAttribute("data-toggle-compose-to");
        if (state.activeSheet.box) { state.activeSheet.to = val; renderSheet(); return; }
        const list = parseCsvList(state.activeSheet.to);
        const idx = list.findIndex((x) => x.toLowerCase() === val.toLowerCase());
        if (idx >= 0) list.splice(idx, 1);
        else list.push(val);
        state.activeSheet.to = uniqueList(list).join(", ");
        renderSheet();
        return;
      }

      // Bottom Sheet: Priority pill
      const prioBtn = target.closest("[data-sheet-priority]");
      if (prioBtn && state.activeSheet) {
        state.activeSheet.priority = prioBtn.getAttribute("data-sheet-priority");
        renderSheet();
        return;
      }

      // Bottom Sheet: Boolean toggle
      const sheetBoolBtn = target.closest("[data-toggle-sheet-bool]");
      if (sheetBoolBtn && state.activeSheet) {
        const key = sheetBoolBtn.getAttribute("data-toggle-sheet-bool");
        state.activeSheet[key] = !state.activeSheet[key];
        renderSheet();
        return;
      }

      // Bottom Sheet: New Plan participant chips
      const partChip = target.closest("[data-toggle-plan-part]");
      if (partChip && state.activeSheet && state.activeSheet.type === "newPlan") {
        const val = partChip.getAttribute("data-toggle-plan-part");
        const list = parseCsvList(state.activeSheet.participants);
        const idx = list.findIndex((x) => x.toLowerCase() === val.toLowerCase());
        if (idx >= 0) list.splice(idx, 1);
        else list.push(val);
        state.activeSheet.participants = uniqueList(list).join(", ");
        renderSheet();
        return;
      }

      // Bottom Sheet: Plan Update status pill
      const puStatusBtn = target.closest("[data-sheet-plan-status]");
      if (puStatusBtn && state.activeSheet && state.activeSheet.type === "planUpdate") {
        state.activeSheet.status = puStatusBtn.getAttribute("data-sheet-plan-status") || "";
        renderSheet();
        return;
      }

      // Bottom Sheet: Submit actions
      if (target.closest("[data-submit-compose]")) {
        submitComposeSheet();
        return;
      }
      if (target.closest("[data-submit-new-plan]")) {
        submitNewPlanSheet();
        return;
      }
      if (target.closest("[data-submit-plan-update]")) {
        submitPlanUpdateSheet();
        return;
      }
    });

    // Delegated input handler (preserves focus across live typing!)
    app.addEventListener("input", (e) => {
      const target = e.target;

      // Mail live search
      if (target.id === "mailSearchInput") {
        state.mailSearch = target.value;
        if (mail.scoped) return reloadMailbox();
        renderMailTab(true);
        return;
      }

      // Quick Reply body
      if (target.id === "replyBodyInput" && state.openThreadId) {
        const draft = getReplyDraft(
          state.openThreadId,
          getThreadMessages(state.openThreadId)
        );
        draft.body = target.value;
        autoSizeTextarea(target);
        const sendBtn = document.getElementById("replySendBtn");
        if (sendBtn) {
          sendBtn.disabled = state.isSendingReply || !draft.body.trim();
        }
        return;
      }

      // Quick Reply editable To
      if (target.id === "replyToInput" && state.openThreadId) {
        const draft = getReplyDraft(
          state.openThreadId,
          getThreadMessages(state.openThreadId)
        );
        draft.toText = target.value;
        const summary = document.querySelector(".reply-to-summary span");
        if (summary) summary.textContent = draft.toText || "请选择收件人";
        return;
      }

      // Settings inputs
      const settingKey = target.getAttribute("data-setting");
      if (settingKey) {
        const d = ensureSettingsDraft();
        d[settingKey] = target.value;
        return;
      }

      // Bottom Sheet fields
      const sheetField = target.getAttribute("data-sheet-field");
      if (sheetField && state.activeSheet) {
        state.activeSheet[sheetField] = target.value;
        if (sheetField === "to" && state.activeSheet.box?.team) updateTeamRecipient(state.activeSheet);
        if (state.activeSheet.type === "newPlan" && sheetField === "title") {
          const idInput = document.getElementById("npId");
          if (idInput && !state.activeSheet.planId) {
            idInput.placeholder = slugifyPlanId(target.value) || "p-my-feature";
          }
        }
      }
    });

    // Select change events for sheets
    app.addEventListener("change", (e) => {
      const target = e.target;
      const sheetField = target.getAttribute("data-sheet-field");
      if (sheetField && state.activeSheet) {
        state.activeSheet[sheetField] = target.value;
      }
    });
  }

  // --------------------------------------------------------------------------
  // Boot Sequence (Immediately Signals markBundleReady() for OTA Watchdog!)
  // --------------------------------------------------------------------------
  function boot() {
    applyTheme(state.themeMode);
    bindEvents();
    document.addEventListener("visibilitychange",()=>{
      if(document.visibilityState!=="visible" || state.activeSheet || state.openThreadId || mail.dialog.open)return;
      if(mail.id==="all")reloadMailbox();
      else if(mail.external && mail.box?.auto_sync)syncMailbox(false);
    });
    renderAll(false);

    // Signal native shell IMMEDIATELY that JS booted & rendered initial UI
    // so the 5-second crash-rollback watchdog confirms this OTA bundle is healthy.
    bridge.markBundleReady();
    if (bridge.isNativeAvailable()) mail.menu().catch(()=>{});

    if (bridge.isNativeAvailable()) {
      bridge
        .call("getBootstrap", {})
        .then((data) => {
          applyBootstrap(data);
        })
        .catch((err) => {
          state.lastError = err.message || "Failed to load bootstrap state";
          renderAll(false);
        });
    }
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", boot);
    } else {
      boot();
    }
  }
})();
