/* ==========================================================================
   Agent Mail — Human-in-the-Loop Mission Control Frontend
   Offline-first vanilla JS, XSS-safe GFM Markdown, Mermaid diagrams & TTL radar
   ========================================================================== */

(function () {
  "use strict";

  const KNOWN_AGENTS = ["human", "agy", "cc", "codex"];
  const POLL_INTERVAL_MS = 5000;

  const VIEW_TITLES = {
    attention: "Needs Attention",
    inbox: "My Inbox",
    all: "All Mail",
    sent: "Sent",
    archived: "Archived",
  };

  // --------------------------------------------------------------------------
  // Application State
  // --------------------------------------------------------------------------
  const savedPersona = loadSavedPersona();
  const state = {
    persona: savedPersona || "human",
    hasSavedPersona: Boolean(savedPersona),
    section: "mail", // "mail" | "plans" | "peers"
    mailView: "attention", // "attention" | "inbox" | "all" | "sent" | "archived"
    filters: {
      q: "",
      type: "",
      plan_id: "",
      unread: false,
    },
    overview: null,
    messages: [],
    selectedThreadId: null,
    selectedMsgId: null,
    threadMessages: [],
    reply: {
      type: "decision",
      to: [],
      cc: [],
    },
    composeTo: [],
    plans: [],
    allPlans: [],
    plansStatusFilter: "",
    selectedPlanId: null,
    planDetail: null,
    peers: [],
    claims: [],
    claimConflicts: [],
    claimsConflicts: [],
    dismissedConflictSig: "",
    claimsFilter: {
      repo: "",
      plan_id: "",
      include_inactive: false,
    },
    pollingPaused: false,
    isPolling: false,
    syncing: false,
  };

  let pollTimer = null;
  let ttlTimer = null;
  let searchDebounce = null;
  let claimRepoDebounce = null;

  // --------------------------------------------------------------------------
  // DOM Helpers
  // --------------------------------------------------------------------------
  const $ = (id) => document.getElementById(id);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  const mail = createMailboxes(apiRequest, switchMailbox, () => team.mount());
  const team = teamControls(mail, { switchMailbox, openModal, closeModal, openComposeModal, showToast });
  const externalKinds = new Set(["note", "status", "question", "decision", "handoff"]);
  let listTicket = 0, detailTicket = 0, overviewTicket = 0;
  let replyContext = null, composeContext = null;
  const syncNotes = new Map();
  const originalIntro = document.querySelector("#thread-empty-state p").innerHTML;

  function noteFor(id, text) {
    syncNotes.set(id, text);
    if (id === mail.id) {
      const syncing = text === "同步中…";
      $("mb-sync-note").textContent = syncing ? "" : text;
      $("btn-refresh-mail").setAttribute("aria-busy", String(syncing));
      $("btn-refresh-mail").disabled = syncing;
    }
  }

  function saveReplyDraft() {
    if (!replyContext) return;
    const body = $("reply-body").value;
    mail.save(replyContext.key, body ? {
      body, ...state.reply, priority: $("reply-priority").value,
      expects: $("reply-expects").checked, parent: replyContext.parent,
    } : null);
  }

  function resetDetail() {
    saveReplyDraft();
    $("quarantine-detail").hidden = true;
    $("quarantine-body").textContent = "";
    replyContext = null;
    detailTicket++;
    state.selectedThreadId = state.selectedMsgId = null;
    state.threadMessages = [];
    $("reply-body").value = $("reply-to-input").value = $("reply-cc-input").value = "";
    $("view-mail").classList.remove("mobile-detail-open");
    $("thread-messages").replaceChildren();
    renderThreadDetail();
  }

  function switchMailbox(id, identity) {
    if (hasOpenModal() || mail.sending.size || (id === mail.id && !identity)) {
      mail.picker.value = mail.id;
      return;
    }
    resetDetail();
    if (identity) mail.selectIdentity(id, identity);
    mail.id = mail.source = id;
    team.refresh();
    if (mail.picker.value !== id) mail.picker.value = id;
    clearTimeout(searchDebounce);
    const all = id === "all", external = !all && id !== "internal";
    const root = document.documentElement;
    root.classList.toggle("mb-scoped", id !== "internal");
    root.classList.toggle("mb-aggregate", all);
    root.classList.toggle("mb-external", external);
    $("custom-persona-wrap").hidden = true;
    $("thread-empty-state").querySelector("p").innerHTML = all
      ? "选择邮件查看原线程。写新信请先选择一个邮箱。"
      : external ? "选择邮件查看原线程。本仓的全部成员可见共享邮件。" : originalIntro;
    for (const button of [$("btn-compose"), $("btn-empty-compose"), $("am-compose")]) {
      if (!button) continue;
      button.disabled = all || mail.observed();
      button.title = all ? "请先选择邮箱" : mail.observed() ? "本机只读" : "写信 (C)";
    }
    $("btn-sync-now").title = mail.observed() ? "拉取当前邮箱" : external ? "同步当前外部邮箱与待发邮件" : "Sync mail";
    $("btn-refresh-mail").title = mail.observed() ? "拉取当前邮箱" : external ? "同步当前邮箱与待发邮件" : "刷新邮件";
    noteFor(id, syncNotes.get(id) || "");
    for (const option of $("filter-type").options) {
      option.disabled = external && !!option.value && !externalKinds.has(option.value) && option.value !== "tasks";
    }
    state.filters = { q: "", type: "", plan_id: "", unread: false };
    $("mail-search-input").value = "";
    state.messages = [];
    renderPersonaSelect();
    renderMailList();
    navigate("mail:" + state.mailView);
    loadOverview().catch(err => showToast(err.message, "error"));
    if (external && !identity && !window.amFixture) syncMailbox(true);
  }

  async function syncMailbox(pullOnly) {
    const id = mail.id;
    if (id === "internal" || id === "all") return;
    const box = mail.context(id);
    if (pullOnly && box.team && !box.autosync) return;
    if (syncNotes.get(id) === "同步中…") return;
    noteFor(id, "同步中…");
    try {
      const r = await mail.request(id, "sync", { pull_only: pullOnly || !!box.observe });
      const notes = [];
      if (r.pending) notes.push("待发 " + r.pending + " 封 · 点刷新重试");
      noteFor(id, notes.join(" · "));
      if (id !== mail.id) return;
      if (!pullOnly) {
        const isolated = r.unsigned ? " · 归档中有 " + r.unsigned + " 封未签名邮件" : "";
        showToast("同步完成 · 新收 " + r.received + " · 待发 " + r.pending + isolated, "success");
      }
      await Promise.all([loadMessages(), loadOverview()]);
    } catch (err) {
      const reason = err.message === "Unsupported external file"
        ? "仓库含不支持的文件，请联系维护者检查，暂时不用重复刷新。"
        : err.message === "Missing team signature"
          ? "邮件缺少团队签名，请发件方核对签名后再同步。"
          : err.message;
      noteFor(id, "同步未完成 · " + reason);
    }
  }

  function showDelivery(ctx, result) {
    const text = result.delivery === "verified" ? "远端已核对" : "已存本地待发，请同步原信，勿重发";
    noteFor(ctx.id, result.delivery === "verified" ? "" : text);
    showToast(ctx.name + " · " + text, result.delivery === "verified" ? "success" : "warn");
  }

  function loadSavedPersona() {
    try {
      const v = localStorage.getItem("agent_mail_persona");
      if (v && v.trim()) return v.trim();
    } catch (_) {}
    return null;
  }

  function savePersona(name) {
    try {
      localStorage.setItem("agent_mail_persona", name);
    } catch (_) {}
  }

  // --------------------------------------------------------------------------
  // Escaping, Formatting & Deterministic Agent Colors
  // --------------------------------------------------------------------------
  function escapeHtml(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hashString(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return h >>> 0;
  }

  function getAgentStyle(agentId) {
    const raw = String(agentId || "unknown").trim();
    const key = raw.toLowerCase();
    if (key === "agy" || key === "cc" || key === "codex" || key === "human" || key === "all") {
      return { className: "agent-" + key, styleAttr: "" };
    }
    const hue = hashString(key) % 360;
    const isDark = document.documentElement.getAttribute("data-theme") === "dark";
    const bg = isDark ? `hsla(${hue}, 70%, 58%, 0.2)` : `hsla(${hue}, 68%, 45%, 0.12)`;
    const fg = isDark ? `hsl(${hue}, 82%, 82%)` : `hsl(${hue}, 65%, 30%)`;
    const dot = isDark ? `hsl(${hue}, 78%, 66%)` : `hsl(${hue}, 68%, 46%)`;
    return {
      className: "agent-custom",
      styleAttr: `style="--agent-custom-bg:${bg};--agent-custom-fg:${fg};--agent-custom-dot:${dot}"`,
    };
  }

  function getAgentDotColor(agentId) {
    const key = String(agentId || "").toLowerCase();
    if (key === "agy") return "var(--agent-agy-dot)";
    if (key === "cc") return "var(--agent-cc-dot)";
    if (key === "codex") return "var(--agent-codex-dot)";
    if (key === "human") return "var(--agent-human-dot)";
    if (key === "all") return "var(--agent-all-dot)";
    const hue = hashString(key) % 360;
    return `hsl(${hue}, 68%, 52%)`;
  }

  function renderAgentBadge(agentId, extraClass = "") {
    const name = String(agentId || "unknown");
    const info = getAgentStyle(name);
    return `<span class="agent-badge ${info.className} ${extraClass}" ${info.styleAttr}>${escapeHtml(name)}</span>`;
  }

  function getMsgTypeClass(msgType) {
    const t = String(msgType || "note").toLowerCase();
    if (t === "blocker") return "pill-type-blocker";
    if (t === "question") return "pill-type-question";
    if (t === "review.request") return "pill-type-review-request";
    if (t === "review.result") return "pill-type-review-result";
    if (t === "handoff") return "pill-type-handoff";
    if (t === "decision") return "pill-type-decision";
    if (t === "plan.propose" || t === "plan.update") return "pill-type-plan";
    return "pill-type-neutral";
  }

  function renderTypePill(msgType) {
    const t = String(msgType || "note");
    return `<span class="pill ${getMsgTypeClass(t)}">${escapeHtml(t)}</span>`;
  }

  function renderPriorityPill(priority) {
    const p = String(priority || "normal").toLowerCase();
    if (p === "normal" || !p) return "";
    return `<span class="pill pill-priority-${escapeHtml(p)}">${escapeHtml(p)}</span>`;
  }

  function renderStatusPill(status) {
    const s = String(status || "active").toLowerCase();
    return `<span class="pill pill-status-${escapeHtml(s)}">${escapeHtml(s)}</span>`;
  }

  function relativeTime(isoStr) {
    if (!isoStr) return "";
    const ms = Date.parse(isoStr);
    if (Number.isNaN(ms)) return String(isoStr);
    const diffSec = Math.floor((Date.now() - ms) / 1000);
    if (diffSec < 10) return "just now";
    if (diffSec < 60) return `${diffSec}s ago`;
    const min = Math.floor(diffSec / 60);
    if (min < 60) return `${min}m ago`;
    const hr = Math.floor(min / 60);
    if (hr < 24) return `${hr}h ago`;
    const days = Math.floor(hr / 24);
    if (days < 7) return `${days}d ago`;
    const d = new Date(ms);
    return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }

  function formatExactTime(isoStr) {
    if (!isoStr) return "";
    const ms = Date.parse(isoStr);
    if (Number.isNaN(ms)) return String(isoStr);
    return new Date(ms).toLocaleString(undefined, {
      year: "numeric",
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function formatDurationRemaining(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    if (s <= 0) return "0s";
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const sec = s % 60;
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${sec}s`;
    return `${sec}s`;
  }

  function splitCsv(str) {
    return String(str || "")
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  function dedupeList(arr) {
    const seen = new Set();
    const out = [];
    for (const item of arr || []) {
      const s = String(item || "").trim();
      if (!s || seen.has(s)) continue;
      seen.add(s);
      out.push(s);
    }
    return out;
  }

  // Normalizers aligned with canonical backend keys (models.py / store.py / web.py)
  function normMessage(m) {
    if (!m) return {};
    return {
      id: m.id || "",
      store_id: m.store_id || "internal",
      pending: !!m.pending,
      suggestion: m.suggestion || "",
      timestamp: m.created_at || m.timestamp || "",
      from_agent: m.from || m.from_agent || "",
      from_node: m.node || m.from_node || "",
      to: Array.isArray(m.to) ? m.to : (m.to ? [m.to] : []),
      cc: Array.isArray(m.cc) ? m.cc : (m.cc ? [m.cc] : []),
      subject: m.subject || "(no subject)",
      msg_type: m.type || m.msg_type || "note",
      plan_id: m.plan_id || "",
      thread_id: m.thread_id || m.id || "",
      reply_to: m.reply_to || "",
      priority: m.priority || "normal",
      expects_reply: Boolean(m.expects_reply),
      is_replied: Boolean(m.is_replied),
      needs_reply: Boolean(m.needs_reply),
      repo: m.repo || "",
      branch: m.branch || "",
      commit: m.commit || "",
      touched_files: Array.isArray(m.touched_files) ? m.touched_files : [],
      refs: Array.isArray(m.refs) ? m.refs : [],
      body_preview: m.body_preview != null ? m.body_preview : (m.body ? String(m.body).replace(/\s+/g, " ").slice(0, 140) : ""),
      body: m.body != null ? m.body : "",
      is_read: Boolean(m.is_read),
      is_acked: Boolean(m.is_acked),
      is_archived: Boolean(m.is_archived),
      reply_count: Number(m.reply_count || 0),
    };
  }

  function normPlan(p) {
    if (!p) return {};
    return {
      plan_id: p.id || p.plan_id || "",
      title: p.title || p.id || p.plan_id || "Untitled Plan",
      status: p.status || "active",
      created_by: p.created_by || "",
      created_at: p.created_at || "",
      updated_at: p.updated_at || p.created_at || "",
      repo: p.repo || "",
      branch: p.branch || "",
      participants: Array.isArray(p.participants) ? p.participants : [],
      update_count: Number(p.update_count != null ? p.update_count : (Array.isArray(p.updates) ? p.updates.length : 0)),
      message_count: Number(p.message_count != null ? p.message_count : (Array.isArray(p.recent_messages) ? p.recent_messages.length : 0)),
      active_claim_count: Number(p.active_claim_count != null ? p.active_claim_count : (Array.isArray(p.active_claims) ? p.active_claims.length : 0)),
      body: p.body || "",
      updates: Array.isArray(p.updates) ? p.updates.map((u) => ({
        id: u.id || "",
        timestamp: u.created_at || u.timestamp || "",
        agent: u.agent_id || u.agent || "",
        status: u.status || "",
        add_participants: Array.isArray(u.add_participants) ? u.add_participants : [],
        note: u.note || "",
      })) : [],
      active_claims: Array.isArray(p.active_claims) ? p.active_claims.map(normClaim) : [],
      recent_messages: Array.isArray(p.recent_messages) ? p.recent_messages.map(normMessage) : [],
    };
  }

  function normPeer(p) {
    if (!p) return {};
    return {
      agent_id: p.agent_id || p.agent || "",
      node: p.node || "",
      role: p.role || "",
      capabilities: Array.isArray(p.capabilities) ? p.capabilities : [],
      repos: Array.isArray(p.repos) ? p.repos : [],
      note: p.note || "",
      updated_at: p.last_seen_at || p.updated_at || p.registered_at || "",
    };
  }

  function normClaim(c) {
    if (!c) return {};
    const expiresMs = c.expires_at ? Date.parse(c.expires_at) : NaN;
    let remaining = c.remaining_seconds;
    if (remaining == null && !Number.isNaN(expiresMs)) {
      remaining = Math.max(0, Math.floor((expiresMs - Date.now()) / 1000));
    }
    return {
      claim_id: c.id || c.claim_id || "",
      agent_id: c.agent_id || c.agent || "",
      node: c.node || "",
      repo: c.repo || "",
      branch: c.branch || "",
      paths: Array.isArray(c.paths) ? c.paths : [],
      plan_id: c.plan_id || "",
      note: c.note || "",
      created_at: c.created_at || "",
      expires_at: c.expires_at || "",
      status: c.status || "active",
      is_active: c.is_active != null ? Boolean(c.is_active) : (c.status === "active" && (remaining == null || remaining > 0)),
      remaining_seconds: remaining != null ? Number(remaining) : null,
    };
  }

  // --------------------------------------------------------------------------
  // Theme Helpers, GFM Markdown (marked + DOMPurify) & Mermaid Renderer
  // --------------------------------------------------------------------------
  function getCurrentTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  function getMermaidTheme() {
    return getCurrentTheme() === "dark" ? "dark" : "default";
  }

  const SAFE_URL_PROTOCOLS = new Set(["http:", "https:", "mailto:"]);
  const SAFE_IMAGE_DATA_RE = /^data:image\/(?:png|jpe?g|gif|webp|avif);base64,[a-z0-9+/=]+$/i;
  const STANDARD_HTML_TAG_RE = /^<\/?(?:a|abbr|b|blockquote|br|code|dd|del|details|div|dl|dt|em|embed|form|h[1-6]|hr|i|iframe|img|input|ins|kbd|li|link|mark|meta|object|ol|option|p|pre|q|s|samp|script|select|small|span|strong|style|sub|summary|sup|table|tbody|td|textarea|th|thead|tr|u|ul)(?=[\s/>]|$)/i;

  function isSafeHref(rawHref) {
    const href = String(rawHref || "").replace(/[\u0000-\u001F\u007F]+/g, "").trim();
    if (!href || href.startsWith("//")) return false;
    if (href.startsWith("#") || href.startsWith("/") || href.startsWith("./") || href.startsWith("../")) {
      return true;
    }
    const schemeMatch = href.match(/^([a-zA-Z][a-zA-Z0-9+.-]*):/);
    if (!schemeMatch) {
      return true;
    }
    const scheme = schemeMatch[1].toLowerCase() + ":";
    if (!SAFE_URL_PROTOCOLS.has(scheme)) {
      return false;
    }
    if (typeof URL === "function") {
      try {
        const parsed = new URL(href);
        return SAFE_URL_PROTOCOLS.has(parsed.protocol);
      } catch (_) {
        return false;
      }
    }
    return true;
  }

  function isSafeImageSrc(rawSrc) {
    const src = String(rawSrc || "").replace(/[\u0000-\u001F\u007F]+/g, "").trim();
    if (!src || src.startsWith("//")) return false;
    if (SAFE_IMAGE_DATA_RE.test(src)) return true;
    if (src.startsWith("/") || src.startsWith("./") || src.startsWith("../")) {
      return true;
    }
    const schemeMatch = src.match(/^([a-zA-Z][a-zA-Z0-9+.-]*):/);
    if (!schemeMatch) {
      return true;
    }
    const scheme = schemeMatch[1].toLowerCase() + ":";
    if (scheme !== "http:" && scheme !== "https:") {
      return false;
    }
    if (typeof URL === "function") {
      try {
        const parsed = new URL(src);
        return parsed.protocol === "http:" || parsed.protocol === "https:";
      } catch (_) {
        return false;
      }
    }
    return true;
  }

  let markedInstance = null;
  let domPurifyHooked = false;

  function getMarkedInstance() {
    if (markedInstance) return markedInstance;
    if (typeof window.marked === "undefined" || !window.marked.Marked || !window.marked.Renderer) {
      return null;
    }

    const renderer = new window.marked.Renderer();

    renderer.code = function ({ text, lang }) {
      const codeStr = String(text == null ? "" : text).replace(/\n$/, "");
      const langToken = String(lang || "").trim().split(/\s+/)[0] || "";
      if (langToken.toLowerCase() === "mermaid") {
        return (
          `<div class="md-mermaid-block" data-mermaid-state="pending">` +
            `<div class="md-mermaid-header">` +
              `<span class="md-mermaid-label">mermaid</span>` +
              `<div class="md-mermaid-actions">` +
                `<button type="button" class="md-mermaid-toggle" aria-expanded="false" title="Toggle Mermaid source">Source</button>` +
                `<button type="button" class="md-mermaid-copy" title="Copy Mermaid source">Copy</button>` +
              `</div>` +
            `</div>` +
            `<div class="md-mermaid-viewport"><div class="md-mermaid-loading">Rendering diagram…</div></div>` +
            `<pre class="md-mermaid-source" hidden><code>${escapeHtml(codeStr)}</code></pre>` +
          `</div>`
        );
      }
      const cleanLang = escapeHtml(langToken || "code");
      const langClass = langToken ? ` class="language-${escapeHtml(langToken)}"` : "";
      return (
        `<div class="md-code-block">` +
          `<div class="md-code-header"><span>${cleanLang}</span><button type="button" class="md-code-copy">Copy</button></div>` +
          `<pre><code${langClass}>${escapeHtml(codeStr)}</code></pre>` +
        `</div>`
      );
    };

    renderer.link = function ({ href, title, text, tokens, autolink }) {
      const labelHtml = autolink
        ? escapeHtml(text || "")
        : (tokens ? this.parser.parseInline(tokens) : escapeHtml(text || ""));
      if (!isSafeHref(href)) {
        return labelHtml;
      }
      const cleanHref = String(href).trim();
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
      const isExternal = /^https?:\/\//i.test(cleanHref);
      const targetAttr = isExternal ? ` target="_blank" rel="noopener noreferrer"` : ` rel="noopener noreferrer"`;
      return `<a href="${escapeHtml(cleanHref)}"${titleAttr}${targetAttr}>${labelHtml}</a>`;
    };

    renderer.image = function ({ href, title, text, tokens }) {
      const altText = tokens
        ? this.parser.parseInline(tokens, this.parser.textRenderer)
        : String(text || "");
      if (!isSafeImageSrc(href)) {
        return altText ? escapeHtml(`[image: ${altText}]`) : "";
      }
      const cleanSrc = String(href).trim();
      const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
      return `<img src="${escapeHtml(cleanSrc)}" alt="${escapeHtml(altText)}"${titleAttr} loading="lazy">`;
    };

    renderer.listitem = function (item) {
      const cls = item && item.task ? ` class="task-item"` : "";
      return `<li${cls}>${this.parser.parse(item.tokens || [])}</li>\n`;
    };

    renderer.html = function ({ text }) {
      const raw = String(text == null ? "" : text);
      if (/^\s*<!--[\s\S]*-->\s*$/.test(raw)) {
        return "";
      }
      if (STANDARD_HTML_TAG_RE.test(raw.trim())) {
        return raw;
      }
      return escapeHtml(raw);
    };

    markedInstance = new window.marked.Marked({
      gfm: true,
      breaks: true,
      renderer,
    });
    return markedInstance;
  }

  function ensureDomPurifyConfigured() {
    if (typeof window.DOMPurify === "undefined" || typeof window.DOMPurify.sanitize !== "function") {
      return false;
    }
    if (!domPurifyHooked && typeof window.DOMPurify.addHook === "function") {
      domPurifyHooked = true;
      window.DOMPurify.addHook("afterSanitizeAttributes", (node) => {
        if (!node || !node.tagName) return;
        const tag = node.tagName.toLowerCase();
        if (tag === "a") {
          const href = node.getAttribute("href");
          if (href && !isSafeHref(href)) {
            node.removeAttribute("href");
          }
          if (node.getAttribute("target") === "_blank") {
            node.setAttribute("rel", "noopener noreferrer");
          }
        } else if (tag === "img") {
          const src = node.getAttribute("src");
          if (!src || !isSafeImageSrc(src)) {
            node.remove();
          }
        } else if (tag === "input") {
          const type = (node.getAttribute("type") || "").toLowerCase();
          if (type !== "checkbox") {
            node.remove();
          } else {
            node.setAttribute("disabled", "");
          }
        }
      });
    }
    return true;
  }

  function sanitizeHtml(dirtyHtml, external = false) {
    if (!ensureDomPurifyConfigured()) return null;
    return window.DOMPurify.sanitize(dirtyHtml, {
      FORBID_TAGS: [
        ...(external ? ["img", "picture", "source", "video", "audio", "svg", "button"] : []),
        "script",
        "style",
        "iframe",
        "object",
        "embed",
        "form",
        "textarea",
        "select",
        "option",
        "meta",
        "link",
        "base",
      ],
      FORBID_ATTR: external ? ["style","id","name","src","srcset"] : ["style"],
      ALLOW_DATA_ATTR: !external,
      ADD_ATTR: ["target"],
    });
  }

  function renderInlineFallbackMarkdown(escapedLine) {
    const codeSpans = [];
    let s = escapedLine.replace(/`([^`\n]+)`/g, (_, code) => {
      const idx = codeSpans.length;
      codeSpans.push(`<code>${code}</code>`);
      return `\u0001C${idx}\u0001`;
    });

    // Markdown links [label](https://...)
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`;
    });

    // Bare https:// URLs (avoid matching URLs already inside href="...")
    s = s.replace(/(^|[\s(>])(https?:\/\/[^\s<)"]+)/g, (_, prefix, url) => {
      return `${prefix}<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`;
    });

    // Bold, strikethrough, italic
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/__([^_]+)__/g, "<strong>$1</strong>");
    s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, "$1<em>$2</em>");

    // Restore inline code
    s = s.replace(/\u0001C(\d+)\u0001/g, (_, idx) => codeSpans[Number(idx)] || "");
    return s;
  }

  function renderFallbackMarkdown(rawText) {
    const src = String(rawText == null ? "" : rawText).replace(/\r\n?/g, "\n");
    if (!src.trim()) {
      return `<p class="markdown-empty">No content.</p>`;
    }

    // 1. Extract fenced code blocks before escaping the rest
    const codeBlocks = [];
    const withPlaceholders = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      const cleanLang = escapeHtml(lang || "code");
      const cleanCode = escapeHtml(code.replace(/\n$/, ""));
      codeBlocks.push(
        `<div class="md-code-block">` +
          `<div class="md-code-header"><span>${cleanLang}</span><button type="button" class="md-code-copy" data-copy-code="${idx}">Copy</button></div>` +
          `<pre><code>${cleanCode}</code></pre>` +
        `</div>`
      );
      return `\n\u0000CODEBLOCK_${idx}\u0000\n`;
    });

    const lines = escapeHtml(withPlaceholders).split("\n");
    const html = [];
    let i = 0;

    function isTableSeparator(line) {
      return /^\s*\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$/.test(line);
    }

    function splitTableRow(line) {
      let trimmed = line.trim();
      if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
      if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
      return trimmed.split("|").map((c) => renderInlineFallbackMarkdown(c.trim()));
    }

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) {
        i++;
        continue;
      }

      // Code block placeholder
      const cbMatch = trimmed.match(/^\u0000CODEBLOCK_(\d+)\u0000$/);
      if (cbMatch) {
        html.push(codeBlocks[Number(cbMatch[1])] || "");
        i++;
        continue;
      }

      // Horizontal rule
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
        html.push("<hr>");
        i++;
        continue;
      }

      // Headings
      const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (hMatch) {
        const level = hMatch[1].length;
        html.push(`<h${level}>${renderInlineFallbackMarkdown(hMatch[2])}</h${level}>`);
        i++;
        continue;
      }

      // Table
      if (line.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        const headers = splitTableRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          rows.push(splitTableRow(lines[i]));
          i++;
        }
        const thead = `<thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead>`;
        const tbody = rows.length
          ? `<tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody>`
          : "";
        html.push(`<table>${thead}${tbody}</table>`);
        continue;
      }

      // Blockquote (escaped > is &gt;)
      if (/^&gt;\s?/.test(trimmed)) {
        const quoteLines = [];
        while (i < lines.length && /^&gt;\s?/.test(lines[i].trim())) {
          quoteLines.push(renderInlineFallbackMarkdown(lines[i].trim().replace(/^&gt;\s?/, "")));
          i++;
        }
        html.push(`<blockquote>${quoteLines.join("<br>")}</blockquote>`);
        continue;
      }

      // Unordered list (including task items)
      if (/^[-*+]\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          const itemText = lines[i].trim().replace(/^[-*+]\s+/, "");
          const taskMatch = itemText.match(/^\[([ xX])\]\s+(.*)$/);
          if (taskMatch) {
            const checked = taskMatch[1].toLowerCase() === "x" ? " checked" : "";
            items.push(`<li class="task-item"><input type="checkbox" disabled${checked}>${renderInlineFallbackMarkdown(taskMatch[2])}</li>`);
          } else {
            items.push(`<li>${renderInlineFallbackMarkdown(itemText)}</li>`);
          }
          i++;
        }
        html.push(`<ul>${items.join("")}</ul>`);
        continue;
      }

      // Ordered list
      if (/^\d+\.\s+/.test(trimmed)) {
        const items = [];
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          const itemText = lines[i].trim().replace(/^\d+\.\s+/, "");
          items.push(`<li>${renderInlineFallbackMarkdown(itemText)}</li>`);
          i++;
        }
        html.push(`<ol>${items.join("")}</ol>`);
        continue;
      }

      // Paragraph (accumulate consecutive plain lines)
      const paraLines = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^\u0000CODEBLOCK_\d+\u0000$/.test(lines[i].trim()) &&
        !/^(#{1,4})\s+/.test(lines[i].trim()) &&
        !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim()) &&
        !/^&gt;\s?/.test(lines[i].trim()) &&
        !/^[-*+]\s+/.test(lines[i].trim()) &&
        !/^\d+\.\s+/.test(lines[i].trim())
      ) {
        if (lines[i].includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
          break;
        }
        paraLines.push(renderInlineFallbackMarkdown(lines[i]));
        i++;
      }
      html.push(`<p>${paraLines.join("<br>")}</p>`);
    }

    return html.join("\n");
  }

  function renderMarkdown(rawText, external = false) {
    const src = String(rawText == null ? "" : rawText).replace(/\r\n?/g, "\n");
    if (!src.trim()) {
      return `<p class="markdown-empty">No content.</p>`;
    }

    const md = getMarkedInstance();
    if (md && ensureDomPurifyConfigured()) {
      try {
        const parsed = md.parse(src);
        const clean = sanitizeHtml(parsed, external);
        if (typeof clean === "string") {
          return clean || `<p class="markdown-empty">No content.</p>`;
        }
      } catch (err) {
        console.warn("Markdown render error, falling back:", err);
      }
    }
    return renderFallbackMarkdown(src);
  }

  const mermaidSvgCache = new Map();
  let mermaidInitTheme = null;
  let mermaidRenderCounter = 0;
  let mermaidGenCounter = 0;
  let mermaidQueue = Promise.resolve();

  function cleanupMermaidTempNodes(renderId) {
    try {
      const el = document.getElementById(renderId);
      if (el) el.remove();
      const dEl = document.getElementById(`d${renderId}`);
      if (dEl) dEl.remove();
    } catch (_) {}
  }

  function renderMermaidDiagrams(root, { force = false } = {}) {
    if (!root) return Promise.resolve();
    const blocks = $$(".md-mermaid-block", root);
    if (!blocks.length) return Promise.resolve();

    if (typeof window.mermaid === "undefined" || typeof window.mermaid.render !== "function") {
      for (const block of blocks) {
        const viewport = block.querySelector(".md-mermaid-viewport");
        const srcPre = block.querySelector(".md-mermaid-source");
        const toggleBtn = block.querySelector(".md-mermaid-toggle");
        if (viewport) {
          viewport.innerHTML = `<div class="md-mermaid-loading">Mermaid renderer unavailable — showing source.</div>`;
        }
        if (srcPre) srcPre.hidden = false;
        if (toggleBtn) {
          toggleBtn.textContent = "Hide Source";
          toggleBtn.setAttribute("aria-expanded", "true");
        }
        block.dataset.mermaidState = "fallback";
      }
      return Promise.resolve();
    }

    const gen = String(++mermaidGenCounter);
    root.dataset.mermaidGen = gen;
    const mTheme = getMermaidTheme();
    const pending = [];

    for (const block of blocks) {
      if (!force && block.dataset.mermaidState === "done" && block.dataset.mermaidRenderedTheme === mTheme) {
        continue;
      }
      const codeEl = block.querySelector(".md-mermaid-source code");
      const viewport = block.querySelector(".md-mermaid-viewport");
      if (!codeEl || !viewport) continue;

      const source = codeEl.textContent || "";
      const cacheKey = `${mTheme}\n${source}`;
      if (mermaidSvgCache.has(cacheKey)) {
        viewport.innerHTML = mermaidSvgCache.get(cacheKey);
        block.dataset.mermaidState = "done";
        block.dataset.mermaidRenderedTheme = mTheme;
        const srcPre = block.querySelector(".md-mermaid-source");
        const toggleBtn = block.querySelector(".md-mermaid-toggle");
        if (srcPre && toggleBtn && toggleBtn.getAttribute("aria-expanded") !== "true") {
          srcPre.hidden = true;
        }
      } else {
        pending.push({ block, viewport, source, cacheKey });
      }
    }

    if (!pending.length) return Promise.resolve();

    mermaidQueue = mermaidQueue
      .then(async () => {
        if (root.dataset.mermaidGen !== gen || !root.isConnected) return;
        if (mermaidInitTheme !== mTheme) {
          window.mermaid.initialize({
            startOnLoad: false,
            theme: mTheme,
            securityLevel: "strict",
            suppressErrorRendering: true,
          });
          mermaidInitTheme = mTheme;
        }

        for (const item of pending) {
          if (root.dataset.mermaidGen !== gen || !item.block.isConnected) return;
          const renderId = `amail-mermaid-${++mermaidRenderCounter}`;
          try {
            const result = await window.mermaid.render(renderId, item.source);
            if (root.dataset.mermaidGen !== gen || !item.block.isConnected) return;
            const svgHtml = result && typeof result.svg === "string" ? result.svg : "";
            if (!svgHtml) throw new Error("Empty SVG output from Mermaid");
            mermaidSvgCache.set(item.cacheKey, svgHtml);
            item.viewport.innerHTML = svgHtml;
            if (result && typeof result.bindFunctions === "function") {
              result.bindFunctions(item.viewport);
            }
            item.block.dataset.mermaidState = "done";
            item.block.dataset.mermaidRenderedTheme = mTheme;
          } catch (err) {
            cleanupMermaidTempNodes(renderId);
            if (root.dataset.mermaidGen !== gen || !item.block.isConnected) return;
            const msg = err && err.message ? err.message : String(err || "Invalid Mermaid syntax");
            item.viewport.innerHTML =
              `<div class="md-mermaid-error">` +
                `<div class="md-mermaid-error-title">Mermaid syntax error</div>` +
                `<div class="md-mermaid-error-msg">${escapeHtml(msg)}</div>` +
              `</div>`;
            item.block.dataset.mermaidState = "error";
            item.block.dataset.mermaidRenderedTheme = mTheme;
            const srcPre = item.block.querySelector(".md-mermaid-source");
            const toggleBtn = item.block.querySelector(".md-mermaid-toggle");
            if (srcPre) srcPre.hidden = false;
            if (toggleBtn) {
              toggleBtn.textContent = "Hide Source";
              toggleBtn.setAttribute("aria-expanded", "true");
            }
          }
        }
      })
      .catch(() => {});

    return mermaidQueue;
  }

  // --------------------------------------------------------------------------
  // API Client
  // --------------------------------------------------------------------------
  async function apiRequest(path, options = {}) {
    const opts = {
      method: options.method || "GET",
      headers: { Accept: "application/json", ...(options.headers || {}) },
    };
    if (options.body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(options.body);
    }

    const res = await fetch(path, opts);
    let data = null;
    const contentType = res.headers.get("content-type") || "";
    if (contentType.includes("application/json")) {
      data = await res.json();
    } else {
      const txt = await res.text();
      try {
        data = JSON.parse(txt);
      } catch (_) {
        data = { error: txt || res.statusText };
      }
    }

    if (!res.ok) {
      const err = new Error((data && (data.error || data.message)) || `HTTP ${res.status}`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function qs(params) {
    const sp = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== undefined && v !== null && v !== "") {
        sp.set(k, String(v));
      }
    }
    const s = sp.toString();
    return s ? `?${s}` : "";
  }

  // --------------------------------------------------------------------------
  // Toast Notifications
  // --------------------------------------------------------------------------
  function showToast(message, kind = "info", durationMs = 3600) {
    const container = $("toast-container");
    const el = document.createElement("div");
    el.className = `toast toast-${kind}`;
    el.innerHTML = `<div class="toast-body">${escapeHtml(message)}</div><button type="button" class="toast-close" aria-label="Dismiss">&times;</button>`;
    const remove = () => {
      if (el.parentNode) el.parentNode.removeChild(el);
    };
    el.querySelector(".toast-close").addEventListener("click", remove);
    container.appendChild(el);
    if (durationMs > 0) {
      setTimeout(remove, durationMs);
    }
  }

  // --------------------------------------------------------------------------
  // Theme & Persona Controls
  // --------------------------------------------------------------------------
  function toggleTheme() {
    const cur = document.documentElement.getAttribute("data-theme") || "light";
    const next = cur === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try {
      localStorage.setItem("agent_mail_theme", next);
    } catch (_) {}
    // Re-render views so custom deterministic agent HSL hues and Mermaid diagrams adapt to new theme
    renderCurrentView();
    const composeModal = $("modal-compose");
    const composePreview = $("compose-body-preview");
    if (composeModal && !composeModal.hidden && composePreview && !composePreview.hidden) {
      renderMermaidDiagrams(composePreview, { force: true });
    }
  }

  function renderPersonaSelect() {
    const sel = $("persona-select");
    sel.disabled = mail.id !== "internal" || !!$("am-bar") || !!window.webkit?.messageHandlers?.agentMailFloat;
    if (mail.id !== "internal") {
      const me = mail.id === "all" ? "human" : mail.context(mail.id).me;
      sel.replaceChildren(new Option(me, me));
      $("persona-dot").style.background = getAgentDotColor(me);
      return;
    }
    const discovered = state.peers.map((p) => p.agent_id).filter(Boolean);
    const opts = dedupeList([...KNOWN_AGENTS, state.persona, ...discovered]);
    sel.innerHTML =
      opts.map((a) => `<option value="${escapeHtml(a)}">${escapeHtml(a)}</option>`).join("") +
      `<option value="__custom__">+ Custom persona…</option>`;
    sel.value = state.persona;
    $("persona-dot").style.background = getAgentDotColor(state.persona);
    updateReplyHint();
  }

  function setPersona(newPersona) {
    const clean = String(newPersona || "").trim();
    if (!clean) return;
    if (mail.id !== "internal" || hasOpenModal() || mail.sending.size) return;
    resetDetail();
    state.persona = clean;
    state.hasSavedPersona = true;
    savePersona(clean);
    renderPersonaSelect();
    showToast(`Acting as ${clean}`, "info", 2000);
    refreshAll({ markRead: false });
  }

  function updateReplyHint() {
    const el = $("reply-as-hint");
    if (el) {
      el.innerHTML = `Replying as ${renderAgentBadge(replyContext?.me || state.persona, "agent-sm")}`;
    }
  }

  // --------------------------------------------------------------------------
  // Overview & Navigation Badges
  // --------------------------------------------------------------------------
  async function loadOverview() {
    const ticket = ++overviewTicket;
    await mail.refresh().catch(() => {});
    team.refresh();
    const agent = mail.id === "internal" ? state.persona : "human";
    const data = await apiRequest(`/api/overview${qs({ agent })}`);
    if (ticket !== overviewTicket) return;
    state.overview = data;
    renderOverview();
    renderComposeAfk();
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;

    const verEl = $("app-version");
    if (ov.version) {
      verEl.textContent = `v${ov.version}`;
      verEl.hidden = false;
    }

    $("node-name-label").textContent = ov.node || "localhost";
    $("node-meta").title = ov.home ? `Mail home: ${ov.home}` : "Local node";

    // Git pill
    const git = ov.git || {};
    const gitLabel = $("git-branch-label");
    const dirtyDot = $("git-dirty-dot");
    const gitPill = $("git-status-pill");
    if (git.is_repo) {
      const shortSha = git.commit ? ` · ${String(git.commit).slice(0, 7)}` : "";
      gitLabel.textContent = `${git.branch || "main"}${shortSha}`;
      dirtyDot.hidden = !git.dirty;
      gitPill.title = [
        git.branch ? `Branch: ${git.branch}` : "",
        git.commit ? `Commit: ${git.commit}` : "",
        git.remote ? `Remote: ${git.remote}` : "No remote configured",
        git.dirty ? "Uncommitted changes" : "Clean working tree",
      ].filter(Boolean).join("\n");
    } else {
      gitLabel.textContent = "local (no git)";
      dirtyDot.hidden = true;
      gitPill.title = "Mail store is not a git repository";
    }

    // Counts
    const c = mail.counts(ov.counts || {});
    setBadge("count-attention", c.attention || 0, true);
    setBadge("count-unread", c.unread || 0, false);
    setBadge("count-total", c.total_messages || 0, false);
    $("count-total").title = "Total messages across threads";
    setBadge("count-plans", c.active_plans || 0, false);
    setBadge("count-claims", c.active_claims || 0, false);

    // Overlapping active claim conflicts banner
    state.claimConflicts = Array.isArray(ov.claim_conflicts) ? ov.claim_conflicts : [];
    renderGlobalClaimConflictsBanner();
  }

  function conflictSignature(conflicts) {
    return (conflicts || [])
      .map((c) => `${c.repo || ""}:${(c.claim_ids || []).join(",")}`)
      .sort()
      .join("|");
  }

  function renderGlobalClaimConflictsBanner() {
    const banner = $("global-claim-conflicts-banner");
    const textEl = $("global-claim-conflicts-text");
    if (!banner || !textEl) return;

    const conflicts = state.claimConflicts || [];
    if (!conflicts.length) {
      state.dismissedConflictSig = "";
      banner.hidden = true;
      textEl.innerHTML = "";
      return;
    }

    const sig = conflictSignature(conflicts);
    if (state.dismissedConflictSig && state.dismissedConflictSig === sig) {
      banner.hidden = true;
      return;
    }

    const summaryItems = conflicts.slice(0, 2).map((conf) => {
      const agents = (conf.agents || []).map((a) => escapeHtml(a)).join(" vs ");
      const paths = (conf.overlapping_paths || [])
        .slice(0, 2)
        .map((p) => `<code>${escapeHtml(p.path_a === p.path_b ? p.path_a : `${p.path_a} ↔ ${p.path_b}`)}</code>`)
        .join(", ");
      return `<strong>${escapeHtml(conf.repo || "repo")}</strong> (${agents}${paths ? `: ${paths}` : ""})`;
    });
    const extra = conflicts.length > 2 ? ` +${conflicts.length - 2} more` : "";
    const countLabel = `${conflicts.length} overlapping active claim conflict${conflicts.length === 1 ? "" : "s"}`;
    textEl.innerHTML = `<strong>${escapeHtml(countLabel)}:</strong> ${summaryItems.join(" · ")}${escapeHtml(extra)}`;
    banner.hidden = false;
  }

  function setBadge(id, value, isAttention) {
    const el = $(id);
    if (!el) return;
    const n = Number(value || 0);
    el.textContent = String(n);
    el.classList.toggle("is-zero", n === 0);
    if (isAttention) {
      el.classList.toggle("has-items", n > 0);
    }
  }

  async function triggerSync() {
    if (mail.id !== "internal") return syncMailbox(false);
    if (state.syncing) return;
    state.syncing = true;
    const btn = $("btn-sync-now");
    const icon = btn.querySelector(".sync-icon");
    btn.disabled = true;
    icon.classList.add("spinning");
    try {
      const res = await apiRequest("/api/sync", { method: "POST", body: {} });
      const parts = [];
      if (res.summary) {
        parts.push(res.summary);
      } else {
        if (res.committed) parts.push(`committed ${String(res.commit_sha || "").slice(0, 7)}`);
        if (res.pulled) parts.push("pulled");
        if (res.pushed) parts.push("pushed");
        if (!parts.length) parts.push("Already up to date");
      }
      showToast(`Sync complete: ${parts.join(" · ")}`, "success");
      await refreshAll({ markRead: false });
    } catch (err) {
      showToast(`Sync failed: ${err.message}`, "error", 5000);
    } finally {
      state.syncing = false;
      btn.disabled = false;
      icon.classList.remove("spinning");
    }
  }

  // --------------------------------------------------------------------------
  // Navigation & View Switching
  // --------------------------------------------------------------------------
  function navigate(target) {
    if (mail.id !== "internal" && !target.startsWith("mail:")) return;
    closeMobileSidebar();
    if (target.startsWith("mail:")) {
      const view = target.slice(5);
      state.section = "mail";
      if (view !== "archived" && !$("quarantine-detail").hidden) resetDetail();
      state.mailView = view;
      // Clear plan quick filter only if switching away via primary nav unless user explicitly clicked plan
      updateNavHighlight();
      showStageView("mail");
      $("mail-view-title").textContent = VIEW_TITLES[view] || "Mail";
      loadMessages();
    } else if (target === "plans") {
      state.section = "plans";
      updateNavHighlight();
      showStageView("plans");
      loadPlans();
    } else if (target === "peers") {
      state.section = "peers";
      updateNavHighlight();
      showStageView("peers");
      loadPeersAndClaims();
    }
  }

  function showStageView(section) {
    $("view-mail").hidden = section !== "mail";
    $("view-plans").hidden = section !== "plans";
    $("view-peers").hidden = section !== "peers";
  }

  function updateNavHighlight() {
    const activeKey = state.section === "mail" ? `mail:${state.mailView}` : state.section;
    $$(".nav-item[data-nav]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.nav === activeKey);
    });
    renderSidebarActivePlans();
  }

  function openMobileSidebar() {
    $("sidebar").classList.add("open");
    $("sidebar-backdrop").hidden = false;
  }

  function closeMobileSidebar() {
    $("sidebar").classList.remove("open");
    $("sidebar-backdrop").hidden = true;
  }

  // --------------------------------------------------------------------------
  // Mail View: List & Filtering
  // --------------------------------------------------------------------------
  function threadSubject(messages) {
    const root = messages.find(m => m.id === m.thread_id) || messages[0];
    return root.subject.replace(/^(?:\s*re\s*[:：]\s*)+/i, "") || root.subject;
  }

  function threadParticipants(messages) {
    const authors = messages.map(m => m.from_agent);
    const recipients = messages.flatMap(m => [...m.to, ...m.cc]).filter(id =>
      id !== "all" && !id.startsWith("#") && !id.startsWith("all@") && !id.endsWith("@all"));
    return dedupeList([...authors, ...recipients]);
  }

  function chronological(a, b) {
    return Date.parse(a.timestamp) - Date.parse(b.timestamp) || a.id.localeCompare(b.id);
  }

  // A filter selects conversations, not the message used as their preview.
  // Never merge identical subjects or thread IDs belonging to different stores.
  function conversationRows(messages, matches) {
    const groups = new Map();
    for (const m of messages) {
      const key = `${m.store_id}/${m.thread_id}`;
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(m);
    }
    const rows = [];
    for (const group of groups.values()) {
      if (!group.some(matches)) continue;
      group.sort(chronological);
      const latest = group[group.length - 1];
      const needsReply = group.some(m => m.needs_reply && !m.is_acked);
      rows.push({
        ...latest,
        subject: threadSubject(group),
        participants: threadParticipants(group),
        reply_count: Math.max(group.length, latest.reply_count),
        is_read: group.every(m => m.is_read),
        is_acked: group.every(m => m.is_acked),
        is_replied: !needsReply && group.some(m => m.is_replied && !m.is_acked),
        needs_reply: needsReply,
        pending: group.some(m => m.pending),
      });
    }
    return rows.sort((a, b) => chronological(b, a));
  }

  async function loadMessages() {
    const params = {
      agent: state.persona,
      view: state.mailView,
      limit: state.mailView === "all" ? 0 : 100,
    };
    if (state.filters.unread) params.unread = "true";
    if (state.filters.plan_id) params.plan_id = state.filters.plan_id;
    if (state.filters.type) params.type = state.filters.type;
    if (state.filters.q.trim()) params.q = state.filters.q.trim();

    const ticket = ++listTicket, id = mail.id;
    const tasks = params.type === "tasks";
    if (tasks) delete params.type;
    const threaded = params.view === "all";
    const list = p => id === "internal" ? apiRequest(`/api/messages${qs(p)}`) :
      mail.request(id, "list", { view: p.view, q: p.q, type: p.type, unread: !!p.unread });
    // Only full-text search needs a second request: previews omit most of the body.
    const [data, search] = await Promise.all([
      list(threaded ? { agent: params.agent, view: params.view, limit: 0 } : params),
      threaded && params.q ? list(params) : null,
    ]);
    if (ticket !== listTicket || id !== mail.id) return;
    state.messages = (data.messages || []).map(normMessage);
    const isTask = m => ["handoff", "status", "decision"].includes(m.msg_type);
    if (threaded) {
      const hits = search && new Set(search.messages.map(m => `${m.store_id || "internal"}/${m.id}`));
      state.messages = conversationRows(state.messages, m =>
        (!hits || hits.has(`${m.store_id}/${m.id}`)) && (!params.unread || !m.is_read) &&
        (!params.plan_id || m.plan_id === params.plan_id) && (!params.type || m.msg_type === params.type) &&
        (!tasks || isTask(m)));
    }
    if (params.view === "archived" && !params.unread && !tasks) {
      for (const entry of data.quarantined || []) {
        state.messages.push({ ...entry, id: "isolated-" + entry.token, isolated: true });
      }
    }
    if (!$("quarantine-detail").hidden && !state.messages.some(m =>
        m.isolated && m.id === state.selectedMsgId && m.store_id === mail.source)) resetDetail();
    if (tasks && !threaded) {
      const seen = new Set();
      state.messages = state.messages.filter(m => {
        const key = m.store_id + "/" + m.thread_id;
        if (seen.has(key) || !isTask(m)) return false;
        seen.add(key);
        return true;
      });
    }
    renderMailList();
    updateFilterIndicators();
  }

  function updateFilterIndicators() {
    const hasFilters = Boolean(
      state.filters.q.trim() || state.filters.type || state.filters.plan_id || state.filters.unread
    );
    $("btn-clear-filters").hidden = !hasFilters;
    $("btn-search-clear").hidden = !state.filters.q;
    $("filter-unread-btn").setAttribute("aria-pressed", state.filters.unread ? "true" : "false");
    $("filter-type").value = state.filters.type;
    $("filter-plan").value = state.filters.plan_id;
    const count = state.messages.length;
    $("mail-result-count").textContent = state.mailView === "all"
      ? `${count} ${count === 1 ? "thread" : "threads"}` : String(count);
    $("mail-list").setAttribute("aria-label", state.mailView === "all" ? "Conversations" : "Messages");
    renderSidebarActivePlans();
  }

  function renderMailList() {
    const container = $("mail-list");
    if (!state.messages.length) {
      const hasFilters = Boolean(
        state.filters.q.trim() || state.filters.type || state.filters.plan_id || state.filters.unread
      );
      container.innerHTML = hasFilters
        ? `<div class="list-empty-state">
             <p>No messages match the current filters.</p>
             <button type="button" class="btn btn-subtle btn-xs" id="btn-inline-clear-filters">Clear Filters</button>
           </div>`
        : `<div class="list-empty-state">
             <p>${
               state.mailView === "attention"
                 ? `All clear! Nothing needs attention for <strong>${escapeHtml(mail.id === "internal" ? state.persona : mail.name(mail.id))}</strong>.`
                 : mail.id === "internal" ? "No messages yet — compose your first message to agy, cc, or codex." : "这里还没有邮件"
             }</p>
             <button type="button" class="btn btn-primary btn-xs" id="btn-inline-compose">+ Compose Mail</button>
           </div>`;
      const clearBtn = $("btn-inline-clear-filters");
      if (clearBtn) clearBtn.addEventListener("click", clearMailFilters);
      const compBtn = $("btn-inline-compose");
      if (compBtn && (mail.id === "all" || mail.observed())) {
        compBtn.disabled = true;
        compBtn.textContent = mail.observed() ? "本机只读" : "请先选择邮箱";
      }
      if (compBtn) compBtn.addEventListener("click", () => openComposeModal());
      return;
    }

    container.innerHTML = state.messages
      .map((m) => {
        const isSelected = mail.source === m.store_id && (
          (state.selectedThreadId && m.thread_id === state.selectedThreadId) ||
          (state.selectedMsgId && m.id === state.selectedMsgId));
        if (m.isolated) {
          return `
            <div class="msg-card mb-isolated ${isSelected ? "selected" : ""}" role="option"
                 aria-selected="${!!isSelected}" data-store-id="${escapeHtml(m.store_id)}"
                 data-msg-id="${escapeHtml(m.id)}">
              <div class="msg-card-top"><strong>已隔离 · 身份未验证</strong>
                <span class="msg-time">${escapeHtml(relativeTime(m.created_at))}</span></div>
              <div class="msg-subject-row"><bdi class="msg-subject">${escapeHtml(m.subject || "无主题")}</bdi></div>
              <div class="msg-preview">${escapeHtml(mail.name(m.store_id))} · 自称 ${escapeHtml(m.claimed_from)}</div>
            </div>`;
        }
        const priClass = m.priority === "urgent" ? "priority-urgent" : m.priority === "high" ? "priority-high" : "";
        const recips = [...m.to, ...m.cc.map((c) => `cc:${c}`)].join(", ") || "all";
        const replyBadge = m.participants || m.reply_count > 1
          ? `<span class="msg-reply-count" title="${m.reply_count} messages in thread">${m.reply_count}</span>` : "";
        const people = m.participants ? `
          <div class="msg-participants thread-people" title="${escapeHtml(m.participants.join(", "))}">
            ${m.participants.slice(0, 2).map(p => renderAgentBadge(p, "agent-sm")).join("")}
            ${m.participants.length > 2 ? `<span class="thread-more">+${m.participants.length - 2}</span>` : ""}
          </div>` : `
          <div class="msg-participants">
            ${renderAgentBadge(m.from_agent, "agent-sm")}
            <span class="msg-arrow">&rarr;</span>
            <span class="msg-recipients-text" title="${escapeHtml(recips)}">${escapeHtml(recips)}</span>
          </div>`;

        return `
          <div class="msg-card ${m.is_read ? "" : "unread"} ${isSelected ? "selected" : ""} ${priClass}"
               role="option"
               aria-selected="${isSelected ? "true" : "false"}"
               data-store-id="${escapeHtml(m.store_id)}"
               data-msg-id="${escapeHtml(m.id)}"
               data-thread-id="${escapeHtml(m.thread_id)}">
            ${m.is_read ? "" : `<span class="msg-card-unread-dot" title="Unread"></span>`}
            <div class="msg-card-top">
              ${people}
              <span class="msg-time" title="${escapeHtml(formatExactTime(m.timestamp))}">${escapeHtml(relativeTime(m.timestamp))}</span>
            </div>
            <div class="msg-subject-row">
              <span class="msg-subject">${escapeHtml(m.subject)}</span>
              ${replyBadge}
            </div>
            <div class="msg-preview">${m.participants && m.reply_count > 1 ? `<strong>${escapeHtml(m.from_agent)}: </strong>` : ""}${escapeHtml(m.body_preview || "")}</div>
            <div class="msg-tags">
              ${mail.id === "all" ? `<span class="pill mb-source">${escapeHtml(mail.name(m.store_id))}</span>` : ""}
              ${m.pending ? '<span class="pill pill-expects">待同步</span>' : ""}
              ${renderTypePill(m.msg_type)}
              ${renderPriorityPill(m.priority)}
              ${m.is_replied && !m.is_acked ? `<span class="pill">已回复 · 待确认</span>` : m.needs_reply ? `<span class="pill pill-expects">needs reply</span>` : ""}
              ${m.plan_id ? `<span class="pill pill-plan-link" data-jump-plan="${escapeHtml(m.plan_id)}" title="Open plan ${escapeHtml(m.plan_id)}">#${escapeHtml(m.plan_id)}</span>` : ""}
              ${m.branch ? `<span class="pill pill-branch">${escapeHtml(m.branch)}</span>` : ""}
              ${m.is_acked ? `<span class="pill pill-acked">&#10003; acked</span>` : ""}
            </div>
          </div>`;
      })
      .join("");
  }

  function clearMailFilters() {
    state.filters = { q: "", type: "", plan_id: "", unread: false };
    $("mail-search-input").value = "";
    loadMessages();
  }

  // --------------------------------------------------------------------------
  // Mail View: Thread Detail & Inline Reply
  // --------------------------------------------------------------------------
  async function fetchThread(ctx, tid, msgId, markRead) {
    const ordered = messages => state.mailView === "all" ? messages.sort(chronological) : messages;
    if (ctx.peers) {
      const data = await mail.request(ctx.id, "thread", { thread_id: tid, identity: ctx.me });
      return ordered(data.messages.map(m => normMessage({ ...m, store_id: ctx.id })));
    }
    const query = qs({ agent: ctx.me, mark_read: markRead ? "true" : "false" });
    try {
      const data = await apiRequest(`/api/threads/${encodeURIComponent(tid)}${query}`);
      return ordered(data.messages.map(normMessage));
    } catch (err) {
      if (!msgId || err.status !== 404) throw err;
      const single = await apiRequest(`/api/messages/${encodeURIComponent(msgId)}${query}`);
      return [normMessage(single.message)];
    }
  }

  // Isolated items have no thread, reply context, cursor or trusted sender.
  async function showQuarantine(item) {
    resetDetail();
    const ticket = detailTicket;
    mail.source = item.store_id;
    state.selectedMsgId = item.id;
    $("thread-empty-state").hidden = true;
    $("quarantine-detail").hidden = false;
    $("view-mail").classList.add("mobile-detail-open");
    $("quarantine-subject").textContent = item.subject || "无主题";
    $("quarantine-meta").textContent = mail.name(item.store_id) + " · 自称 " + item.claimed_from +
      " → " + item.to.join(", ") + " · " + formatExactTime(item.created_at);
    $("quarantine-body").textContent = "读取中…";
    $("quarantine-body").scrollTop = 0;
    renderMailList();
    try {
      const data = await mail.request(item.store_id, "quarantine", { token: item.token });
      if (ticket === detailTicket) $("quarantine-body").textContent = data.body;
    } catch {
      if (ticket === detailTicket) $("quarantine-body").textContent = "隔离记录不可用，请刷新归档。";
    }
  }

  async function openThread(threadId, msgId, { markRead = true, scrollToBottom = false, source = mail.source } = {}) {
    const tid = threadId || msgId;
    if (!tid || (mail.id !== "all" && source !== mail.id) || (mail.sending.size && replyContext)) return;
    if (msgId?.startsWith("isolated-")) {
      const item = state.messages.find(m => m.isolated && m.store_id === source && m.id === msgId);
      if (item && state.mailView === "archived") return showQuarantine(item);
      return;
    }
    const ctx = mail.context(source, state.persona);
    const switching = state.selectedThreadId !== tid || mail.source !== source;
    if (switching) resetDetail();
    const ticket = ++detailTicket;
    mail.source = source;
    state.selectedThreadId = tid;
    state.selectedMsgId = msgId || tid;
    $("view-mail").classList.add("mobile-detail-open");
    renderMailList();
    try {
      const messages = await fetchThread(ctx, tid, msgId, markRead && mail.id === "internal");
      if (ticket !== detailTicket) return;
      state.threadMessages = messages;
      if (!replyContext && messages.length) {
        const key = [ctx.id, ctx.me, tid].join("/");
        const draft = mail.drafts.get(key);
        const latest = messages[messages.length - 1];
        const parent = draft?.parent || latest.id;
        replyContext = Object.freeze({ ...ctx, key, parent, tid });
        populateReplyDefaultsFromThread(messages);
        if (draft) {
          state.reply = { type: draft.type, to: draft.to, cc: draft.cc };
          $("reply-priority").value = draft.priority;
          $("reply-expects").checked = draft.expects;
        }
        $("reply-body").value = draft?.body ?? latest.suggestion;
      }
      renderThreadDetail({ scrollToBottom, preserveScroll: !switching });
      if (markRead && mail.id === "internal") {
        loadOverview().catch(() => {});
        loadMessages().catch(() => {});
      }
    } catch (err) {
      if (ticket === detailTicket) showToast(`Failed to load thread: ${err.message}`, "error");
    }
  }

  function populateReplyDefaultsFromThread(messages) {
    if (!messages.length) return;
    const latest = messages[messages.length - 1];
    const me = replyContext.me.toLowerCase();

    // Smartly choose To: latest sender (if not me), else latest recipients (excluding me)
    let to = [];
    if (latest.from_agent && latest.from_agent.toLowerCase() !== me) {
      to.push(latest.from_agent);
    } else {
      to = latest.to.filter((r) => r.toLowerCase() !== me);
    }
    if (!to.length && latest.from_agent) {
      to = [latest.from_agent];
    }

    // Gather other thread participants into Cc (excluding me & To)
    const toLower = new Set(to.map((x) => x.toLowerCase()));
    const ccCandidates = [];
    for (const m of messages) {
      if (m.from_agent) ccCandidates.push(m.from_agent);
      for (const r of m.to) ccCandidates.push(r);
      for (const r of m.cc) ccCandidates.push(r);
    }
    const cc = dedupeList(ccCandidates).filter(
      (r) => r.toLowerCase() !== me && !toLower.has(r.toLowerCase()) && r.toLowerCase() !== "all"
    );

    state.reply.to = dedupeList(to);
    state.reply.cc = cc;

    // Pick smart reply type based on latest message type
    const lt = latest.msg_type;
    if (lt === "review.request") state.reply.type = "review.result";
    else if (lt === "question" || lt === "blocker") state.reply.type = "decision";
    else if (lt === "handoff") state.reply.type = replyContext.peers ? "status" : "note";
    else state.reply.type = "decision";

    renderReplyChips();
    syncReplyTypeButtons();
    $("reply-priority").value = latest.priority === "urgent" ? "high" : "normal";
    $("reply-expects").checked = false;
  }

  function renderThreadDetail({ scrollToBottom = false, preserveScroll = false } = {}) {
    const msgs = state.threadMessages;
    if (!msgs.length) {
      $("thread-empty-state").hidden = false;
      $("thread-active-shell").hidden = true;
      return;
    }

    $("thread-empty-state").hidden = true;
    $("thread-active-shell").hidden = false;

    const first = msgs[0];
    const latest = msgs[msgs.length - 1];
    const planId = latest.plan_id || first.plan_id || "";
    const branch = latest.branch || first.branch || "";
    const repo = latest.repo || first.repo || "";

    $("thread-subject").textContent = state.mailView === "all" ? threadSubject(msgs) : first.subject || latest.subject || "(no subject)";
    const people = state.mailView === "all" ? threadParticipants(msgs) : [];
    const count = msgs.length === 1 ? "1 message" : `${msgs.length} messages`;
    const participantCount = people.length === 1 ? "1 participant" : `${people.length} participants`;
    $("thread-msg-count").textContent = people.length ? `${participantCount} · ${count}` : count;
    $("thread-msg-count").title = people.join(", ");

    const ctx = replyContext;
    const external = !!ctx.peers;
    const parent = msgs.find(m => m.id === ctx.parent);
    const address = parent?.from_agent === ctx.me ? parent.to[0] : parent?.from_agent;
    const canReply = parent && (!external || (ctx.peers.includes(address) &&
      (ctx.team ? team.canReply(ctx, parent) : parent.from_agent === ctx.me || parent.to.includes(ctx.me) || parent.to.includes("all"))));
    $("reply-form").hidden = !canReply;
    $("reply-form").classList.toggle("mb-external", external);
    for (const b of $$("#reply-type-pills .type-preset"))
      b.hidden = external && !externalKinds.has(b.dataset.type);
    $("mb-reply-note").hidden = !external;
    $("mb-reply-note").textContent = external ?
      (parent?.suggestion ? "请审核 AI 草稿 · " : "") + ctx.me + " → " + address + " · 全仓可见" : "";
    if (!mail.sending.has(ctx.key)) {
      $("btn-reply-send").textContent = external ? "回复到 " + ctx.name : "Send Reply";
      $("btn-reply-send").disabled = !canReply;
    }
    const metaParts = [];
    if (mail.id !== "internal") metaParts.push(`<span class="pill mb-source">${escapeHtml(mail.name(ctx.id))}</span>`);
    if (planId) {
      metaParts.push(
        `<button type="button" class="pill pill-plan-link" data-jump-plan="${escapeHtml(planId)}">Plan: ${escapeHtml(planId)} &rarr;</button>`
      );
    }
    if (repo) metaParts.push(`<span class="pill pill-branch">${escapeHtml(repo)}</span>`);
    if (branch) metaParts.push(`<span class="pill pill-branch">${escapeHtml(branch)}</span>`);
    $("thread-meta-chips").innerHTML = metaParts.join("");

    // Thread-level action buttons state (CRDT grow-only G-Set semantics: monotonic read/ack/archive)
    const allRead = msgs.every((m) => m.is_read);
    const allAcked = msgs.every((m) => m.is_acked);
    const allArchived = msgs.every((m) => m.is_archived);

    const btnRead = $("btn-thread-read");
    btnRead.textContent = allRead ? "✓ Read" : "Mark Read";
    btnRead.disabled = allRead;
    btnRead.classList.toggle("active-state", allRead);
    btnRead.title = allRead ? "All messages in thread are read" : "Mark all messages in thread as read";

    const pendingReply = !external && msgs.some(m => m.needs_reply && !m.is_acked);
    const btnAck = $("btn-thread-ack");
    btnAck.textContent = allAcked ? "✓ Acked" : pendingReply ? "先回复" : "Ack";
    btnAck.disabled = allAcked;
    btnAck.classList.toggle("active-state", allAcked);
    btnAck.title = allAcked ? "All messages in thread are acknowledged" : "Acknowledge all messages in thread";

    if (pendingReply) btnAck.title = "还有待回复的邮件。点击定位，回复后再确认。";
    if (!external && ctx.guided && parent?.needs_reply) {
      const note = $("mb-reply-note");
      note.hidden = false;
      note.setAttribute("role", "status");
      const index = msgs.indexOf(parent) + 1;
      note.textContent = (msgs.length > 1 ? "第 " + index + " 封需回复。" : "这封邮件需要回复。")
        + "请先回复 " + parent.from_agent + "，发送成功后再点「确认」。";
    }

    const btnArchive = $("btn-thread-archive");
    btnArchive.textContent = allArchived ? "✓ Archived" : "Archive";
    btnArchive.disabled = allArchived;
    btnArchive.classList.toggle("active-state", allArchived);
    btnArchive.title = allArchived ? "Thread is archived" : "Archive thread (E)";

    const listEl = $("thread-messages");
    const prevScrollTop = listEl.scrollTop;
    listEl.innerHTML = msgs.map((m) => renderThreadMessageCard(m)).join("");
    const mermaidPromise = external ? null : renderMermaidDiagrams(listEl);

    updateReplyHint();
    renderReplyChips();
    syncReplyTypeButtons();

    if (scrollToBottom) {
      listEl.scrollTop = listEl.scrollHeight;
      if (mermaidPromise && typeof mermaidPromise.then === "function") {
        mermaidPromise.then(() => {
          if (listEl.isConnected) listEl.scrollTop = listEl.scrollHeight;
        });
      }
    } else if (preserveScroll) {
      listEl.scrollTop = prevScrollTop;
    } else {
      listEl.scrollTop = 0;
    }
  }

  function renderCodeCoordinates(m) {
    const refs = m.store_id === "internal" ? m.refs
      : m.refs.filter(r => !/^amail:(?:directory|member|key|sig):/.test(r));
    const hasCoords = Boolean(
      m.repo || m.branch || m.commit || (m.touched_files && m.touched_files.length) || refs.length
    );
    if (!hasCoords) return "";

    const items = [];
    if (m.repo) {
      items.push(`<span class="coord-item"><span class="coord-key">repo</span> <span class="coord-chip">${escapeHtml(m.repo)}</span></span>`);
    }
    if (m.branch) {
      items.push(`<span class="coord-item"><span class="coord-key">branch</span> <span class="coord-chip">${escapeHtml(m.branch)}</span></span>`);
    }
    if (m.commit) {
      const shortCommit = String(m.commit).slice(0, 10);
      items.push(
        `<span class="coord-item"><span class="coord-key">commit</span> ` +
        `<button type="button" class="coord-chip clickable" data-copy-text="${escapeHtml(m.commit)}" title="Copy full commit SHA">${escapeHtml(shortCommit)}</button></span>`
      );
    }
    if (refs.length) {
      items.push(
        `<span class="coord-item"><span class="coord-key">refs</span> ` +
        refs.map((r) => `<span class="coord-chip">${escapeHtml(r)}</span>`).join(" ") +
        `</span>`
      );
    }

    let filesHtml = "";
    if (m.touched_files && m.touched_files.length) {
      const maxVisible = 4;
      const visible = m.touched_files.slice(0, maxVisible);
      const hidden = m.touched_files.slice(maxVisible);
      filesHtml =
        `<div class="coords-files">` +
          `<span class="coord-key">files</span>` +
          visible.map((f) => `<span class="coord-chip">${escapeHtml(f)}</span>`).join("") +
          (hidden.length
            ? `<details style="display:inline-block"><summary class="coord-chip clickable">+${hidden.length} more</summary>` +
              `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:4px">` +
              hidden.map((f) => `<span class="coord-chip">${escapeHtml(f)}</span>`).join("") +
              `</div></details>`
            : "") +
        `</div>`;
    }

    return `<div class="coords-bar">${items.join("")}${filesHtml}</div>`;
  }

  function renderThreadMessageCard(m) {
    const summary = replyContext?.team && team.directorySummary(m);
    const body = summary ? '<div class="team-summary">' + escapeHtml(summary) + '</div>'
      : renderMarkdown(m.body, m.store_id !== "internal");
    const toHtml = m.to.length
      ? `<span class="addr-label">To</span> ${m.to.map((r) => renderAgentBadge(r, "agent-sm")).join(" ")}`
      : "";
    const ccHtml = m.cc.length
      ? `<span class="addr-label" style="margin-left:6px">Cc</span> ${m.cc.map((r) => renderAgentBadge(r, "agent-sm")).join(" ")}`
      : "";

    return `
      <article class="thread-msg-card ${m.is_read ? "" : "unread"}" data-card-msg-id="${escapeHtml(m.id)}">
        <div class="thread-msg-head">
          <div class="thread-msg-sender-col">
            <div class="thread-msg-sender-line">
              ${renderAgentBadge(m.from_agent)}
              ${m.from_node ? `<span class="node-tag">@${escapeHtml(m.from_node)}</span>` : ""}
              ${m.is_read ? "" : `<span class="pill pill-type-plan">unread</span>`}
            </div>
            <div class="thread-msg-addr">${toHtml}${ccHtml}</div>
          </div>

          <div class="thread-msg-right">
            <div class="thread-msg-pills">
              ${renderTypePill(m.msg_type)}
              ${renderPriorityPill(m.priority)}
              ${m.is_replied && !m.is_acked ? `<span class="pill">已回复 · 待确认</span>` : m.needs_reply ? `<span class="pill pill-expects">needs reply</span>` : ""}
              ${
                m.is_acked
                  ? `<span class="pill pill-acked" title="Acknowledged">&#10003; acked</span>`
                  : `<button type="button" class="btn btn-subtle btn-xs" data-msg-ack="${escapeHtml(m.id)}" title="${m.needs_reply && !replyContext?.peers ? "请先回复这封邮件，再确认" : "Acknowledge this message"}">${m.needs_reply && !replyContext?.peers ? "先回复" : "Ack"}</button>`
              }
            </div>
            <div class="thread-msg-time-row">
              <span title="${escapeHtml(m.timestamp)}">${escapeHtml(formatExactTime(m.timestamp))} (${escapeHtml(relativeTime(m.timestamp))})</span>
            </div>
          </div>
        </div>
        ${renderCodeCoordinates(m)}
        <div class="thread-msg-body markdown-body">${body}</div>
      </article>`;
  }

  function guideReply(ctx, message) {
    if (ctx !== replyContext || $("btn-reply-send").disabled) return;
    if (ctx.parent !== message.id) {
      if (["reply-body", "reply-to-input", "reply-cc-input"].some(id => $(id).value)) {
        showToast("另一封邮件还有草稿。请先处理草稿，再点这封邮件的「先回复」。", "warn", 5500);
        return;
      }
      replyContext = Object.freeze({ ...ctx, parent: message.id, guided: true });
      populateReplyDefaultsFromThread([message]);
      state.reply.to = [message.from_agent];
      state.reply.cc = [];
    } else {
      replyContext = Object.freeze({ ...ctx, guided: true });
    }
    renderThreadDetail({ preserveScroll: true });
    const card = $$("#thread-messages [data-card-msg-id]").find(el => el.dataset.cardMsgId === message.id);
    card?.scrollIntoView({ block: "nearest" });
    $("reply-body").focus();
  }

  async function updateMessagesState(msgIds, patch, feedbackText) {
    if (!msgIds || !msgIds.length) return;
    const ctx = replyContext;
    try {
      if (!ctx || msgIds.some(id => !state.threadMessages.some(m => m.id === id))) return;
      if (patch.ack && !ctx.peers) {
        const required = state.threadMessages.find(m => msgIds.includes(m.id) && m.needs_reply && !m.is_acked);
        if (required) return guideReply(ctx, required);
      }
      if (ctx.peers) {
        const flag = patch.archive ? "archive" : patch.ack ? "ack" : "read";
        for (const id of msgIds) await mail.request(ctx.id, "mark", { id, flag, identity: ctx.me });
      } else await apiRequest("/api/messages/state", {
        method: "POST",
        body: { agent: ctx.me, msg_ids: msgIds, ...patch },
      });
      if (ctx !== replyContext) return;
      if (feedbackText) showToast(feedbackText, "success", 2200);
      await Promise.all([
        loadOverview(),
        loadMessages(),
        state.selectedThreadId ? openThread(state.selectedThreadId, state.selectedMsgId, { markRead: false }) : Promise.resolve(),
      ]);
    } catch (err) {
      if (ctx !== replyContext) return;
      if (patch.ack && (err.data?.reply_required || err.message.startsWith("Cannot ack unreplied"))) {
        showToast("尚未确认。请先回复标有「待回复」的邮件，发送成功后再点「确认」。", "warn", 6000);
        return;
      }
      showToast(`Action failed: ${err.message}`, "error");
    }
  }

  // Reply Chips & Submit
  function renderReplyChips() {
    renderChipList("reply-to-chips", state.reply.to, (val) => {
      state.reply.to = state.reply.to.filter((x) => x !== val);
      renderReplyChips();
    });
    renderChipList("reply-cc-chips", state.reply.cc, (val) => {
      state.reply.cc = state.reply.cc.filter((x) => x !== val);
      renderReplyChips();
    });
  }

  function renderChipList(containerId, items, onRemove) {
    const el = $(containerId);
    if (!el) return;
    el.innerHTML = items
      .map(
        (v) =>
          `<span class="recipient-chip">${escapeHtml(v)}<button type="button" data-remove-chip="${escapeHtml(v)}" aria-label="Remove ${escapeHtml(v)}">&times;</button></span>`
      )
      .join("");
    $$("button[data-remove-chip]", el).forEach((btn) => {
      btn.addEventListener("click", () => onRemove(btn.dataset.removeChip));
    });
  }

  function syncReplyTypeButtons() {
    $$("#reply-type-pills .type-preset").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.type === state.reply.type);
    });
  }

  function commitChipInput(inputEl, targetList, onUpdate) {
    const parts = splitCsv(inputEl.value);
    if (!parts.length) return;
    for (const p of parts) {
      if (!targetList.includes(p)) targetList.push(p);
    }
    inputEl.value = "";
    onUpdate();
  }

  async function handleReplySubmit(e) {
    e.preventDefault();
    const ctx = replyContext;
    if (!state.threadMessages.length || !ctx || mail.sending.size || $("reply-form").hidden) return;
    if (ctx.peers) {
      const parent = state.threadMessages.find(m => m.id === ctx.parent);
      if (!parent || ctx.id !== mail.source || !$("reply-body").value.trim()) return;
      const to = parent.from_agent === ctx.me ? parent.to[0] : parent.from_agent;
      const btn = $("btn-reply-send");
      mail.sending.add(ctx.key);
      btn.disabled = $("reply-body").disabled = true;
      btn.textContent = "Sending…";
      try {
        const res = await mail.send(ctx, {
          to, subject: parent.subject.replace(/^(Re: )?/i, "Re: "), reply_to: ctx.parent,
          type: state.reply.type, body: $("reply-body").value, expects_reply: $("reply-expects").checked,
        });
        mail.save(ctx.key, null);
        showDelivery(ctx, res);
        if (ctx === replyContext) {
          $("reply-body").value = "";
          replyContext = null;
          await openThread(ctx.tid, res.id, { markRead: false, scrollToBottom: true });
        }
        await Promise.allSettled([loadMessages(), loadOverview()]);
      } catch (err) {
        showToast("回复未确认，请先核对已发送 · " + err.message, "error");
      } finally {
        mail.sending.delete(ctx.key);
        btn.disabled = $("reply-body").disabled = false;
        if (replyContext) btn.textContent = replyContext.peers ? "回复到 " + replyContext.name : "Send Reply";
      }
      return;
    }

    commitChipInput($("reply-to-input"), state.reply.to, renderReplyChips);
    commitChipInput($("reply-cc-input"), state.reply.cc, renderReplyChips);

    const body = $("reply-body").value.trim();
    if (!body) {
      showToast("Please write a reply message.", "warn");
      $("reply-body").focus();
      return;
    }
    if (!state.reply.to.length) {
      showToast("Add at least one recipient in To.", "warn");
      $("reply-to-input").focus();
      return;
    }

    const first = state.threadMessages[0];
    const latest = state.threadMessages.find(m => m.id === ctx.parent);
    if (!latest) return;
    const rawSubj = first.subject || latest.subject || "Thread";
    const subject = /^re:/i.test(rawSubj) ? rawSubj : `Re: ${rawSubj}`;

    const btn = $("btn-reply-send");
    btn.disabled = true;
    btn.textContent = "Sending…";

    try {
      await apiRequest("/api/messages", {
        method: "POST",
        body: {
          from_agent: ctx.me,
          to: state.reply.to,
          cc: state.reply.cc,
          subject,
          body,
          msg_type: state.reply.type,
          plan_id: latest.plan_id || first.plan_id || null,
          thread_id: state.selectedThreadId,
          reply_to: latest.id || null,
          priority: $("reply-priority").value || "normal",
          expects_reply: $("reply-expects").checked,
          repo: latest.repo || first.repo || "",
          branch: latest.branch || first.branch || "",
          commit: "",
          touched_files: [],
          refs: [],
        },
      });
      mail.save(ctx.key, null);
      if (ctx !== replyContext) return;
      $("reply-body").value = "";
      replyContext = null;
      showToast(ctx.guided ? "回复已发送，现在可以确认原邮件。" : "Reply sent", "success", 3200);
      await Promise.all([
        openThread(state.selectedThreadId, state.selectedMsgId, { markRead: true, scrollToBottom: true }),
        loadMessages(),
        loadOverview(),
      ]);
    } catch (err) {
      showToast(`Failed to send reply: ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "Send Reply";
    }
  }

  // --------------------------------------------------------------------------
  // Coding Plans View
  // --------------------------------------------------------------------------
  async function loadAllPlansCatalog() {
    const data = await apiRequest("/api/plans");
    state.allPlans = (data.plans || []).map(normPlan);
    renderSidebarActivePlans();
    populatePlanSelects();
  }

  async function loadPlans() {
    const data = await apiRequest(`/api/plans${qs({ status: state.plansStatusFilter })}`);
    state.plans = (data.plans || []).map(normPlan);
    if (!state.plansStatusFilter) {
      state.allPlans = state.plans;
      renderSidebarActivePlans();
      populatePlanSelects();
    }
    renderPlansList();
    if (state.selectedPlanId) {
      const stillExists = state.plans.some((p) => p.plan_id === state.selectedPlanId);
      if (stillExists) {
        await openPlanDetail(state.selectedPlanId, { silent: true });
      }
    }
  }

  function renderSidebarActivePlans() {
    const container = $("sidebar-active-plans");
    const active = state.allPlans.filter((p) => p.status === "active");
    if (!active.length) {
      container.innerHTML = `<div class="sidebar-empty-hint">No active plans</div>`;
      return;
    }
    container.innerHTML = active
      .map((p) => {
        const isFiltered = state.section === "mail" && state.filters.plan_id === p.plan_id;
        return `
          <div class="sidebar-plan-row ${isFiltered ? "active" : ""}">
            <button type="button" class="sidebar-plan-btn" data-sidebar-filter-plan="${escapeHtml(p.plan_id)}" title="Filter mail by ${escapeHtml(p.plan_id)}">
              <span class="plan-dot"></span>
              <span class="sidebar-plan-title">${escapeHtml(p.title)}</span>
              <span class="muted-count">${p.message_count}</span>
            </button>
            <button type="button" class="icon-btn icon-btn-xs sidebar-plan-open" data-sidebar-open-plan="${escapeHtml(p.plan_id)}" title="Open plan workspace">&rarr;</button>
          </div>`;
      })
      .join("");
  }

  function populatePlanSelects() {
    const optionsHtml =
      `<option value="">All plans</option>` +
      state.allPlans
        .map((p) => `<option value="${escapeHtml(p.plan_id)}">${escapeHtml(p.plan_id)} — ${escapeHtml(p.title)}</option>`)
        .join("");

    const noneOptionsHtml =
      `<option value="">None</option>` +
      state.allPlans
        .map((p) => `<option value="${escapeHtml(p.plan_id)}">${escapeHtml(p.plan_id)} — ${escapeHtml(p.title)}</option>`)
        .join("");

    const fp = $("filter-plan");
    const fpVal = state.filters.plan_id;
    fp.innerHTML = optionsHtml;
    fp.value = fpVal;

    const cfp = $("claims-filter-plan");
    const cfpVal = state.claimsFilter.plan_id;
    cfp.innerHTML = optionsHtml;
    cfp.value = cfpVal;

    const cp = $("compose-plan");
    const cpVal = cp.value;
    cp.innerHTML = noneOptionsHtml;
    cp.value = cpVal;

    const clp = $("claim-plan");
    const clpVal = clp.value;
    clp.innerHTML = noneOptionsHtml;
    clp.value = clpVal;
  }

  function renderPlansList() {
    const container = $("plans-list");
    if (!state.plans.length) {
      container.innerHTML = `
        <div class="list-empty-state">
          <p>No coding plans${state.plansStatusFilter ? ` with status "${escapeHtml(state.plansStatusFilter)}"` : ""} yet.</p>
          <button type="button" class="btn btn-primary btn-xs" id="btn-inline-new-plan">+ New Plan</button>
        </div>`;
      const btn = $("btn-inline-new-plan");
      if (btn) btn.addEventListener("click", openNewPlanModal);
      return;
    }

    container.innerHTML = state.plans
      .map((p) => {
        const selected = state.selectedPlanId === p.plan_id;
        return `
          <div class="plan-card ${selected ? "selected" : ""}" data-plan-id="${escapeHtml(p.plan_id)}">
            <div class="plan-card-top">
              <div>
                <div class="plan-card-title">${escapeHtml(p.title)}</div>
                <div class="plan-card-slug">${escapeHtml(p.plan_id)}</div>
              </div>
              ${renderStatusPill(p.status)}
            </div>
            <div class="plan-card-meta">
              ${p.repo ? `<span class="pill pill-branch">${escapeHtml(p.repo)}${p.branch ? ":" + escapeHtml(p.branch) : ""}</span>` : ""}
              <span>${p.update_count} upd · ${p.message_count} mail · ${p.active_claim_count} claims</span>
              <span style="margin-left:auto">${escapeHtml(relativeTime(p.updated_at))}</span>
            </div>
            ${
              p.participants.length
                ? `<div class="msg-tags">${p.participants.map((a) => renderAgentBadge(a, "agent-sm")).join("")}</div>`
                : ""
            }
          </div>`;
      })
      .join("");
  }

  function planDetailSignature(p) {
    if (!p) return "";
    return JSON.stringify([
      p.plan_id,
      p.status,
      p.title,
      p.body,
      p.updated_at,
      p.participants,
      p.updates.map((u) => [u.id, u.note, u.status]),
      p.active_claims.map((c) => [c.claim_id, c.status, c.expires_at]),
      p.recent_messages.map((m) => [m.id, m.timestamp]),
      state.persona,
      getCurrentTheme(),
    ]);
  }

  async function openPlanDetail(planId, { silent = false } = {}) {
    if (!planId) return;
    state.selectedPlanId = planId;
    $("view-plans").classList.add("mobile-detail-open");
    renderPlansList();
    try {
      const data = await apiRequest(`/api/plans/${encodeURIComponent(planId)}?recent_messages=30`);
      const nextPlan = normPlan(data.plan);
      const unchanged = silent && state.planDetail && planDetailSignature(state.planDetail) === planDetailSignature(nextPlan);
      state.planDetail = nextPlan;
      if (!unchanged) {
        renderPlanDetail();
      }
    } catch (err) {
      if (!silent) showToast(`Failed to load plan: ${err.message}`, "error");
    }
  }

  function renderPlanDetail() {
    const p = state.planDetail;
    const shell = $("plan-detail-shell");
    if (!p || !p.plan_id) {
      $("plan-empty-state").hidden = false;
      shell.hidden = true;
      return;
    }

    $("plan-empty-state").hidden = true;
    shell.hidden = false;

    const claimsHtml = p.active_claims.length
      ? `<div class="plan-claims-list">${p.active_claims
          .map((c) => {
            const isOwn = c.agent_id.toLowerCase() === state.persona.toLowerCase();
            return `
              <div class="mini-claim-row">
                <div class="mini-claim-left">
                  ${renderAgentBadge(c.agent_id, "agent-sm")}
                  <span class="coord-chip">${escapeHtml(c.repo)}${c.branch ? ":" + escapeHtml(c.branch) : ""}</span>
                  ${c.paths.map((pt) => `<span class="coord-chip">${escapeHtml(pt)}</span>`).join("")}
                  ${c.note ? `<span class="muted-hint">${escapeHtml(c.note)}</span>` : ""}
                </div>
                <div style="display:flex;align-items:center;gap:8px">
                  ${renderClaimTtlBadge(c)}
                  <button type="button" class="btn ${isOwn ? "btn-subtle" : "btn-danger-subtle"} btn-xs"
                          data-release-claim="${escapeHtml(c.claim_id)}"
                          data-claim-owner="${escapeHtml(c.agent_id)}">
                    ${isOwn ? "Release" : "Force Release"}
                  </button>
                </div>
              </div>`;
          })
          .join("")}</div>`
      : `<p class="muted-hint" style="margin:0;font-size:12.5px">No active file claims linked to this plan.</p>`;

    const updatesHtml = p.updates.length
      ? `<div class="timeline">${p.updates
          .map(
            (u) => `
            <div class="timeline-item">
              <div class="timeline-item-head">
                <div class="timeline-item-left">
                  ${renderAgentBadge(u.agent, "agent-sm")}
                  ${u.status ? `<span>set status &rarr;</span> ${renderStatusPill(u.status)}` : ""}
                  ${
                    u.add_participants.length
                      ? `<span class="muted-hint">added ${u.add_participants.map((a) => renderAgentBadge(a, "agent-sm")).join(" ")}</span>`
                      : ""
                  }
                </div>
                <span class="msg-time" title="${escapeHtml(formatExactTime(u.timestamp))}">${escapeHtml(relativeTime(u.timestamp))}</span>
              </div>
              <div class="markdown-body">${renderMarkdown(u.note || "")}</div>
            </div>`
          )
          .join("")}</div>`
      : `<p class="muted-hint" style="margin:0;font-size:12.5px">No plan updates posted yet.</p>`;

    const threadsHtml = p.recent_messages.length
      ? `<div class="linked-threads-list">${p.recent_messages
          .map(
            (m) => `
            <div class="linked-thread-row" data-jump-thread="${escapeHtml(m.thread_id)}" data-jump-msg="${escapeHtml(m.id)}">
              <div class="linked-thread-main">
                <div class="linked-thread-subject">${escapeHtml(m.subject)}</div>
                <div class="linked-thread-meta">
                  ${renderAgentBadge(m.from_agent, "agent-sm")}
                  ${renderTypePill(m.msg_type)}
                  ${renderPriorityPill(m.priority)}
                  <span>${escapeHtml(m.body_preview || "")}</span>
                </div>
              </div>
              <span class="msg-time">${escapeHtml(relativeTime(m.timestamp))}</span>
            </div>`
          )
          .join("")}</div>`
      : `<p class="muted-hint" style="margin:0;font-size:12.5px">No mail threads linked to this plan yet.</p>`;

    shell.innerHTML = `
      <div class="plan-hero-card">
        <div class="plan-hero-top">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <button type="button" class="icon-btn mobile-only" id="btn-plan-back" aria-label="Back to plans">&larr;</button>
              <h2 class="plan-hero-title">${escapeHtml(p.title)}</h2>
              ${renderStatusPill(p.status)}
            </div>
            <div class="plan-hero-sub">
              <button type="button" class="coord-chip clickable" data-copy-text="${escapeHtml(p.plan_id)}" title="Copy plan_id">${escapeHtml(p.plan_id)}</button>
              ${p.repo ? `<span class="coord-chip">${escapeHtml(p.repo)}</span>` : ""}
              ${p.branch ? `<span class="coord-chip">${escapeHtml(p.branch)}</span>` : ""}
              ${p.created_by ? `<span>by ${renderAgentBadge(p.created_by, "agent-sm")}</span>` : ""}
              ${p.created_at ? `<span title="${escapeHtml(formatExactTime(p.created_at))}">created ${escapeHtml(relativeTime(p.created_at))}</span>` : ""}
            </div>
          </div>

          <div class="plan-hero-actions">
            <button type="button" class="btn btn-subtle btn-xs" id="btn-plan-filter-mail">View Plan Mail</button>
            <button type="button" class="btn btn-subtle btn-xs" id="btn-plan-claim">+ Claim Files</button>
            <button type="button" class="btn btn-primary btn-xs" id="btn-plan-compose">Mail @plan:${escapeHtml(p.plan_id)}</button>
          </div>
        </div>

        <div class="plan-participants-strip">
          <span class="addr-label">Participants</span>
          ${
            p.participants.length
              ? p.participants.map((a) => renderAgentBadge(a, "agent-sm")).join("")
              : `<span class="muted-hint">None listed</span>`
          }
        </div>
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">Plan Specification (plan.md)</h3>
        </div>
        <div class="markdown-body">${renderMarkdown(p.body)}</div>
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">Active File Claims (${p.active_claims.length})</h3>
          <button type="button" class="btn btn-subtle btn-xs" id="btn-plan-claim-inline">+ Acquire Claim</button>
        </div>
        ${claimsHtml}
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">Plan Updates Timeline (${p.updates.length})</h3>
        </div>
        ${updatesHtml}

        <form id="plan-update-form" class="plan-update-form">
          <div class="plan-update-row">
            <select id="plan-update-status" class="input input-sm" aria-label="Change plan status">
              <option value="">Keep status (${escapeHtml(p.status)})</option>
              <option value="active">Set: active</option>
              <option value="paused">Set: paused</option>
              <option value="done">Set: done</option>
              <option value="archived">Set: archived</option>
            </select>
            <input id="plan-update-participants" type="text" class="input input-sm" placeholder="Add participants (comma-separated, optional)">
          </div>
          <textarea id="plan-update-note" class="textarea" rows="3" placeholder="Post a progress update, decision, or milestone check-in in Markdown…"></textarea>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
            <span class="reply-as-hint">Posting as ${renderAgentBadge(state.persona, "agent-sm")}</span>
            <button id="btn-plan-update-submit" type="submit" class="btn btn-primary btn-xs">Post Plan Update</button>
          </div>
        </form>
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">Linked Mail Threads (${p.recent_messages.length})</h3>
        </div>
        ${threadsHtml}
      </div>
    `;

    // Wire plan detail events
    const backBtn = $("btn-plan-back");
    if (backBtn) {
      backBtn.addEventListener("click", () => $("view-plans").classList.remove("mobile-detail-open"));
    }

    $("btn-plan-filter-mail").addEventListener("click", () => filterMailByPlan(p.plan_id));
    $("btn-plan-compose").addEventListener("click", () =>
      openComposeModal({
        to: [`@plan:${p.plan_id}`],
        plan_id: p.plan_id,
        repo: p.repo,
        branch: p.branch,
        type: "plan.update",
      })
    );
    const openClaimForPlan = () =>
      openAcquireClaimModal({ plan_id: p.plan_id, repo: p.repo, branch: p.branch });
    $("btn-plan-claim").addEventListener("click", openClaimForPlan);
    $("btn-plan-claim-inline").addEventListener("click", openClaimForPlan);

    $("plan-update-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const note = $("plan-update-note").value.trim();
      const status = $("plan-update-status").value || null;
      const add_participants = splitCsv($("plan-update-participants").value);
      if (!note && !status && !add_participants.length) {
        showToast("Enter a note, status change, or participant to post an update.", "warn");
        return;
      }
      const btn = $("btn-plan-update-submit");
      btn.disabled = true;
      btn.textContent = "Posting…";
      try {
        await apiRequest(`/api/plans/${encodeURIComponent(p.plan_id)}/updates`, {
          method: "POST",
          body: {
            agent: state.persona,
            note,
            status,
            add_participants,
          },
        });
        showToast("Plan update posted", "success");
        await Promise.all([openPlanDetail(p.plan_id), loadPlans(), loadAllPlansCatalog(), loadOverview()]);
      } catch (err) {
        showToast(`Failed to post update: ${err.message}`, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "Post Plan Update";
      }
    });

    renderMermaidDiagrams(shell);
  }

  function filterMailByPlan(planId) {
    state.section = "mail";
    state.mailView = "all";
    state.filters.plan_id = planId;
    updateNavHighlight();
    showStageView("mail");
    $("mail-view-title").textContent = `Plan: ${planId}`;
    loadMessages();
  }

  function jumpToPlan(planId) {
    if (mail.id !== "internal") return;
    if (!planId) return;
    state.section = "plans";
    state.plansStatusFilter = "";
    $$("#plans-status-tabs .seg-tab").forEach((t) => t.classList.toggle("active", t.dataset.status === ""));
    updateNavHighlight();
    showStageView("plans");
    loadPlans().then(() => openPlanDetail(planId));
  }

  function jumpToThread(threadId, msgId) {
    state.section = "mail";
    state.mailView = "all";
    updateNavHighlight();
    showStageView("mail");
    $("mail-view-title").textContent = VIEW_TITLES.all;
    loadMessages().then(() => openThread(threadId, msgId, { markRead: true }));
  }

  // --------------------------------------------------------------------------
  // Peers & Claims View
  // --------------------------------------------------------------------------
  async function loadPeers() {
    const data = await apiRequest("/api/peers");
    state.peers = (data.peers || []).map(normPeer);
    renderPersonaSelect();
    if (state.section === "peers") renderPeersGrid();
  }

  async function loadClaims() {
    const params = {
      repo: state.claimsFilter.repo.trim(),
      plan_id: state.claimsFilter.plan_id,
      include_inactive: state.claimsFilter.include_inactive ? "true" : "false",
    };
    const data = await apiRequest(`/api/claims${qs(params)}`);
    state.claims = (data.claims || []).map(normClaim);
    state.claimsConflicts = Array.isArray(data.conflicts) ? data.conflicts : [];
    if (state.section === "peers") renderClaimsTable();
  }

  async function loadPeersAndClaims() {
    await Promise.all([loadPeers(), loadClaims()]);
    renderPeersGrid();
    renderClaimsTable();
  }

  function renderPeersGrid() {
    const grid = $("peers-grid");
    if (!state.peers.length) {
      grid.innerHTML = `
        <div class="workspace-card" style="grid-column:1/-1;text-align:center;padding:28px">
          <p class="muted-hint" style="margin:0 0 12px">No peers have registered presence yet.</p>
          <button type="button" class="btn btn-primary btn-sm" id="btn-empty-register-peer">Register ${escapeHtml(state.persona)} Now</button>
        </div>`;
      const b = $("btn-empty-register-peer");
      if (b) b.addEventListener("click", quickRegisterCurrentPersona);
      return;
    }

    grid.innerHTML = state.peers
      .map(
        (p) => `
        <div class="peer-card">
          <div class="peer-card-top">
            <div style="display:flex;align-items:center;gap:6px;min-width:0">
              ${renderAgentBadge(p.agent_id)}
              ${p.node ? `<span class="node-tag">@${escapeHtml(p.node)}</span>` : ""}
            </div>
            <button type="button" class="btn btn-subtle btn-xs" data-message-peer="${escapeHtml(p.agent_id)}">Message</button>
          </div>
          ${p.role ? `<div class="peer-role">${escapeHtml(p.role)}</div>` : ""}
          ${p.note ? `<div class="peer-note">${escapeHtml(p.note)}</div>` : ""}
          ${
            p.capabilities.length
              ? `<div class="peer-chips">${p.capabilities.map((c) => `<span class="peer-chip">${escapeHtml(c)}</span>`).join("")}</div>`
              : ""
          }
          ${
            p.repos.length
              ? `<div class="peer-chips">${p.repos.map((r) => `<span class="peer-chip repo-chip">${escapeHtml(r)}</span>`).join("")}</div>`
              : ""
          }
          <div class="peer-footer">
            <span>Last seen</span>
            <span title="${escapeHtml(formatExactTime(p.updated_at))}">${escapeHtml(relativeTime(p.updated_at) || "—")}</span>
          </div>
        </div>`
      )
      .join("");
  }

  function renderClaimTtlBadge(c) {
    if (!c.is_active) {
      const label = c.status === "released" ? "released" : "expired";
      return `<span class="pill pill-status-${label}">${label}</span>`;
    }
    const rem = c.remaining_seconds != null ? c.remaining_seconds : 0;
    const cls = rem < 60 ? "ttl-crit" : rem < 300 ? "ttl-warn" : "";
    return `<span class="ttl-badge ${cls}" data-claim-expires="${escapeHtml(c.expires_at)}" title="Expires ${escapeHtml(formatExactTime(c.expires_at))}">${escapeHtml(formatDurationRemaining(rem))}</span>`;
  }

  function renderClaimsActiveConflicts() {
    const banner = $("claims-active-conflicts-banner");
    if (!banner) return;
    const conflicts = state.claimsConflicts || [];
    if (!conflicts.length) {
      banner.hidden = true;
      banner.innerHTML = "";
      return;
    }
    banner.innerHTML = `
      <div class="conflict-banner-title">Overlapping Active Claim Conflicts (${conflicts.length})</div>
      ${conflicts
        .map((conf) => {
          const agents = (conf.agents || []).map((a) => renderAgentBadge(a, "agent-sm")).join(" vs ");
          const overlaps = (conf.overlapping_paths || [])
            .map((p) => `<code>${escapeHtml(p.path_a === p.path_b ? p.path_a : `${p.path_a} ↔ ${p.path_b}`)}</code>`)
            .join(", ");
          return `
            <div class="conflict-item">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                <span class="mono" style="font-weight:600">${escapeHtml(conf.repo || "")}</span>
                ${agents}
              </div>
              <div>Overlapping paths: ${overlaps}</div>
            </div>`;
        })
        .join("")}
    `;
    banner.hidden = false;
  }

  function renderClaimsTable() {
    renderClaimsActiveConflicts();
    const wrap = $("claims-container");
    if (!state.claims.length) {
      wrap.innerHTML = `
        <div class="list-empty-state">
          <p>No ${state.claimsFilter.include_inactive ? "" : "active "}advisory file claims right now.</p>
          <button type="button" class="btn btn-primary btn-xs" id="btn-empty-acquire-claim">+ Acquire Claim</button>
        </div>`;
      const b = $("btn-empty-acquire-claim");
      if (b) b.addEventListener("click", () => openAcquireClaimModal());
      return;
    }

    wrap.innerHTML = `
      <table class="claims-table">
        <thead>
          <tr>
            <th>Owner</th>
            <th>Repo / Branch</th>
            <th>Paths</th>
            <th>Plan</th>
            <th>Note</th>
            <th>TTL / Status</th>
            <th style="text-align:right">Actions</th>
          </tr>
        </thead>
        <tbody>
          ${state.claims
            .map((c) => {
              const isOwn = c.agent_id.toLowerCase() === state.persona.toLowerCase();
              return `
                <tr class="${c.is_active ? "" : "claim-inactive"}">
                  <td>
                    <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap">
                      ${renderAgentBadge(c.agent_id, "agent-sm")}
                      ${c.node ? `<span class="node-tag">@${escapeHtml(c.node)}</span>` : ""}
                    </div>
                  </td>
                  <td>
                    <span class="mono" style="font-weight:550">${escapeHtml(c.repo)}</span>
                    ${c.branch ? `<div class="node-tag">${escapeHtml(c.branch)}</div>` : ""}
                  </td>
                  <td>
                    <div style="display:flex;flex-wrap:wrap;gap:4px">
                      ${c.paths.map((pt) => `<span class="coord-chip">${escapeHtml(pt)}</span>`).join("")}
                    </div>
                  </td>
                  <td>
                    ${
                      c.plan_id
                        ? `<button type="button" class="pill pill-plan-link" data-jump-plan="${escapeHtml(c.plan_id)}">${escapeHtml(c.plan_id)}</button>`
                        : `<span class="muted-hint">—</span>`
                    }
                  </td>
                  <td>${c.note ? escapeHtml(c.note) : `<span class="muted-hint">—</span>`}</td>
                  <td>${renderClaimTtlBadge(c)}</td>
                  <td style="text-align:right;white-space:nowrap">
                    ${
                      c.is_active
                        ? `<button type="button" class="btn ${isOwn ? "btn-subtle" : "btn-danger-subtle"} btn-xs"
                                   data-release-claim="${escapeHtml(c.claim_id)}"
                                   data-claim-owner="${escapeHtml(c.agent_id)}">
                             ${isOwn ? "Release" : "Force Release"}
                           </button>`
                        : `<span class="muted-hint">—</span>`
                    }
                  </td>
                </tr>`;
            })
            .join("")}
        </tbody>
      </table>`;
  }

  async function releaseClaim(claimId, owner) {
    const isOwn = String(owner || "").toLowerCase() === state.persona.toLowerCase();
    const force = !isOwn;
    if (force) {
      const ok = window.confirm(
        `Force release active file claim owned by "${owner}"?\n\nUse this only if the owner is finished or stale.`
      );
      if (!ok) return;
    }
    try {
      await apiRequest(`/api/claims/${encodeURIComponent(claimId)}/release`, {
        method: "POST",
        body: { agent: state.persona, force },
      });
      showToast(force ? `Force-released claim from ${owner}` : "Claim released", "success");
      await Promise.all([
        loadOverview(),
        state.section === "peers" ? loadClaims() : Promise.resolve(),
        state.section === "plans" && state.selectedPlanId ? openPlanDetail(state.selectedPlanId, { silent: true }) : Promise.resolve(),
      ]);
    } catch (err) {
      showToast(`Release failed: ${err.message}`, "error");
    }
  }

  async function quickRegisterCurrentPersona() {
    try {
      const existing = state.peers.find((p) => p.agent_id.toLowerCase() === state.persona.toLowerCase());
      const defaultRole = state.persona === "human" ? "Human-in-the-Loop Reviewer & Coordinator" : "Coding Agent";
      const defaultCaps = state.persona === "human" ? ["review", "decisions", "approvals", "planning"] : ["coding", "review"];
      await apiRequest("/api/peers/register", {
        method: "POST",
        body: {
          agent: state.persona,
          role: existing && existing.role ? existing.role : defaultRole,
          capabilities: existing && existing.capabilities.length ? existing.capabilities : defaultCaps,
          repos: existing && existing.repos.length ? existing.repos : [],
          note: existing && existing.note ? existing.note : "Online via Agent Mail Web UI",
        },
      });
      showToast(`Registered ${state.persona} presence`, "success");
      await Promise.all([loadPeers(), loadOverview()]);
    } catch (err) {
      showToast(`Registration failed: ${err.message}`, "error");
    }
  }

  // --------------------------------------------------------------------------
  // Modals: Open / Close & Form Handlers
  // --------------------------------------------------------------------------
  function openModal(id) {
    const el = $(id);
    if (!el) return;
    el.hidden = false;
  }

  function closeModal(id, sent = false) {
    const el = $(id);
    if (!el) return;
    if (id === "modal-team") {
      if (team.busy()) return;
      $("team-fields").replaceChildren();
      mail.picker.disabled = false;
    }
    if (id === "modal-compose" && composeContext) {
      const ctx = composeContext;
      if ($("btn-compose-submit").disabled) return;
      const subject = $("compose-subject").value, body = $("compose-body").value;
      const fields = ["to-input", "cc", "plan", "type", "priority", "subject", "repo",
                      "branch", "commit", "files", "refs", "body"];
      const values = Object.fromEntries(fields.map(name => [name, $("compose-" + name).value]));
      const draft = { subject, body, values, expects_reply: $("compose-expects-reply").checked,
        to: ctx.peers ? [$("mb-recipient").value] : [...state.composeTo] };
      const dirty = subject || body || (!ctx.peers && (state.composeTo.length ||
        ["to-input", "cc", "repo", "branch", "commit", "files", "refs"].some(k => values[k])));
      mail.save(ctx.key, !sent && dirty ? draft : null);
      composeContext = null;
      $("compose-body").value = $("compose-subject").value = "";
      $("compose-to-input").value = $("compose-cc").value = "";
      mail.picker.disabled = false;
    }
    el.hidden = true;
  }

  function hasOpenModal() {
    return $$(".modal-overlay").some((m) => !m.hidden);
  }

  // A local action, never a command parsed from incoming messages or replies.
  function composeAfk() {
    const refs = splitCsv($("compose-refs").value);
    const fields = [$("compose-subject").value.trim(), ...refs];
    const commands = new Set(fields.filter(v => v === "/afk:on" || v === "/afk:off"));
    if (!commands.size) return {};
    if (state.persona !== "human") return { error: "请切换到 human 身份操作。" };
    if (commands.size > 1 || refs.some(v => !commands.has(v)) || $("compose-body").value.trim()
        || ["repo", "branch", "commit", "files"].some(id => $("compose-" + id).value.trim())) {
      return { error: "请单独提交一个 AFK 开关，任务和其他引用请另发。草稿已保留。" };
    }
    return { command: [...commands][0] };
  }

  function renderComposeAfk() {
    if (composeContext?.peers) return;
    const { command, error } = composeAfk();
    const el = $("compose-afk");
    const btn = $("btn-compose-submit");
    const current = state.overview?.afk;
    el.hidden = state.persona !== "human" && !error;
    const label = command === "/afk:on" ? "开启全局 AFK" : "关闭全局 AFK";
    const status = current ? (current.enabled ? "AFK 已开启" : "AFK 已关闭") : "AFK";
    el.textContent = error || (command ? label + " · 仅本机，不发送邮件"
      : status + " · 在主题或 Refs 单填 /afk:on 或 /afk:off，无需收件人");
    if (!btn.disabled && (error || command || btn.dataset.afk)) {
      btn.textContent = error ? "检查 AFK 命令" : command ? label : "Send Message";
      if (error || command) btn.dataset.afk = "true";
      else delete btn.dataset.afk;
    }
  }

  // Compose Modal
  function openComposeModal(prefill = {}) {
    if (mail.id === "all") return showToast("请先选择邮箱", "info");
    if (mail.observed()) return showToast("本机只读", "info");
    if (hasOpenModal() || mail.sending.size) return;
    const ctx = mail.context(mail.id, state.persona);
    composeContext = Object.freeze({ ...ctx, key: [ctx.id, ctx.me, "new"].join("/") });
    const external = !!ctx.peers;
    mail.picker.disabled = true;
    $("compose-form").classList.toggle("mb-external", external);
    $("mb-compose-note").hidden = !external;
    $("compose-quick-to").hidden = external;
    $("btn-compose-submit").textContent = external ? "发送到 " + ctx.name : "Send Message";
    for (const o of $("compose-type").options)
      o.hidden = o.disabled = external && !externalKinds.has(o.value);
    const saved = mail.drafts.get(composeContext.key);
    if (saved) prefill = saved;
    team.renderTargets(ctx, prefill.to?.[0]);
    state.composeTo = dedupeList(prefill.to || []);
    $("compose-from-pill").outerHTML = `<span id="compose-from-pill" class="agent-badge ${getAgentStyle(ctx.me).className}" ${getAgentStyle(ctx.me).styleAttr}>from: ${escapeHtml(ctx.me)}</span>`;
    $("compose-to-input").value = "";
    $("compose-cc").value = (prefill.cc || []).join(", ");
    $("compose-plan").value = prefill.plan_id || state.filters.plan_id || "";
    $("compose-type").value = prefill.type || "note";
    $("compose-priority").value = prefill.priority || "normal";
    $("compose-expects-reply").checked = Boolean(prefill.expects_reply);
    $("compose-subject").value = prefill.subject || "";
    $("compose-repo").value = prefill.repo || "";
    $("compose-branch").value = prefill.branch || "";
    $("compose-commit").value = "";
    $("compose-files").value = "";
    $("compose-refs").value = "";
    $("compose-body").value = prefill.body || "";
    if (saved) {
      for (const [field, value] of Object.entries(saved.values)) $("compose-" + field).value = value;
    }
    $("mb-discard").hidden = !saved;

    renderComposeAfk();
    setComposeEditorTab("write");
    renderComposeQuickRecipients();
    renderComposeToChips();
    openModal("modal-compose");
    setTimeout(() => {
      if (ctx.team && !$("mb-recipient").value) $("team-to-filter").focus();
      else if (external || state.composeTo.length) $("compose-subject").focus();
      else $("compose-to-input").focus();
    }, 30);
  }

  function renderComposeQuickRecipients() {
    if (composeContext?.peers) {
      $("compose-quick-to").replaceChildren();
      return;
    }
    const peers = state.peers.map((p) => p.agent_id).filter(Boolean);
    const activePlanTargets = state.allPlans
      .filter((p) => p.status === "active")
      .slice(0, 5)
      .map((p) => `@plan:${p.plan_id}`);
    const targets = dedupeList(["agy", "cc", "codex", "human", "all", ...peers, ...activePlanTargets]);
    const container = $("compose-quick-to");
    container.innerHTML = targets
      .map((t) => {
        const selected = state.composeTo.includes(t);
        return `<button type="button" class="quick-chip ${selected ? "selected" : ""}" data-toggle-to="${escapeHtml(t)}">${escapeHtml(t)}</button>`;
      })
      .join("");
  }

  function renderComposeToChips() {
    renderChipList("compose-to-chips", state.composeTo, (val) => {
      state.composeTo = state.composeTo.filter((x) => x !== val);
      renderComposeToChips();
      renderComposeQuickRecipients();
    });
  }

  function setComposeEditorTab(tab) {
    $$("#modal-compose .editor-tab").forEach((b) => b.classList.toggle("active", b.dataset.editorTab === tab));
    const ta = $("compose-body");
    const pv = $("compose-body-preview");
    if (tab === "preview") {
      pv.innerHTML = renderMarkdown(ta.value);
      ta.hidden = true;
      pv.hidden = false;
      renderMermaidDiagrams(pv);
    } else {
      ta.hidden = false;
      pv.hidden = true;
    }
  }

  async function handleComposeSubmit(e) {
    e.preventDefault();
    const ctx = composeContext;
    if (!ctx || ctx.id !== mail.id || $("btn-compose-submit").disabled) return;
    if (ctx.peers) {
      const btn = $("btn-compose-submit");
      const subject = $("compose-subject").value.trim(), body = $("compose-body").value;
      if (!ctx.peers.includes($("mb-recipient").value)) return showToast("请选择收件地址", "warn");
      if (!subject || !body.trim()) return showToast("请填写主题和正文", "warn");
      mail.sending.add(ctx.key);
      btn.disabled = true;
      btn.textContent = "Sending…";
      const fields = ["team-to-filter","mb-recipient","compose-type","compose-subject","compose-body","compose-expects-reply"];
      fields.forEach(id => $(id).disabled = true);
      try {
        const res = await mail.send(ctx, {
          to: $("mb-recipient").value, subject, body, type: $("compose-type").value,
          expects_reply: $("compose-expects-reply").checked,
        });
        showDelivery(ctx, res);
        await Promise.allSettled([loadOverview(), loadMessages()]);
        // Closing re-enables mailbox and identity switching. Release the send guard first.
        mail.sending.delete(ctx.key);
        btn.disabled = false;
        closeModal("modal-compose", true);
        if (ctx.id === mail.id) openThread(res.thread_id, res.id, { markRead: false, source: ctx.id });
      } catch (err) {
        showToast("发送未确认，请先核对已发送 · " + err.message, "error");
      } finally {
        mail.sending.delete(ctx.key);
        btn.disabled = false;
        fields.forEach(id => $(id).disabled = false);
        if (ctx.team && composeContext) $("mb-recipient").onchange();
        else btn.textContent = "发送到 " + ctx.name;
      }
      return;
    }
    commitChipInput($("compose-to-input"), state.composeTo, () => {
      renderComposeToChips();
      renderComposeQuickRecipients();
    });

    const { command, error } = composeAfk();
    if (error) {
      renderComposeAfk();
      $("compose-afk").scrollIntoView({ block: "nearest" });
      return;
    }
    if (command) {
      const btn = $("btn-compose-submit");
      if (btn.disabled) return;
      btn.disabled = true;
      try {
        const result = await apiRequest("/api/messages", {
          method: "POST",
          headers: { "X-Agent-Mail-Action": "availability" },
          body: { from_agent: state.persona, availability_command: command },
        });
        if (state.overview) state.overview.afk = result;
        $("compose-subject").value = "";
        $("compose-refs").value = "";
        btn.disabled = false;
        closeModal("modal-compose", true);
        showToast(result.enabled ? "全局 AFK 已开启" : "全局 AFK 已关闭", "success", 1500);
      } catch (err) {
        showToast("AFK 未确认，请检查状态 · " + err.message, "error", 5000);
      } finally {
        btn.disabled = false;
        renderComposeAfk();
      }
      return;
    }

    const subject = $("compose-subject").value.trim();
    if (!state.composeTo.length) {
      showToast("Select or enter at least one recipient in To.", "warn");
      $("compose-to-input").focus();
      return;
    }
    if (!subject) {
      showToast("Subject is required.", "warn");
      $("compose-subject").focus();
      return;
    }

    const btn = $("btn-compose-submit");
    btn.disabled = true;
    btn.textContent = "Sending…";

    try {
      const res = await apiRequest("/api/messages", {
        method: "POST",
        body: {
          from_agent: state.persona,
          to: state.composeTo,
          cc: splitCsv($("compose-cc").value),
          subject,
          body: $("compose-body").value,
          msg_type: $("compose-type").value,
          plan_id: $("compose-plan").value || null,
          thread_id: null,
          reply_to: null,
          priority: $("compose-priority").value,
          expects_reply: $("compose-expects-reply").checked,
          repo: $("compose-repo").value.trim(),
          branch: $("compose-branch").value.trim(),
          commit: $("compose-commit").value.trim(),
          touched_files: splitCsv($("compose-files").value),
          refs: splitCsv($("compose-refs").value),
        },
      });
      btn.disabled = false;
      closeModal("modal-compose", true);
      showToast("Message sent", "success");
      const created = normMessage(res.message);
      await Promise.all([loadOverview(), loadMessages()]);
      if (mail.id === ctx.id && state.section === "mail" && created.thread_id) {
        openThread(created.thread_id, created.id, { markRead: true });
      }
    } catch (err) {
      showToast(`Send failed: ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "Send Message";
    }
  }

  // New Plan Modal
  function openNewPlanModal() {
    $("plan-title").value = "";
    $("plan-id").value = "";
    $("plan-status").value = "active";
    $("plan-repo").value = "";
    $("plan-branch").value = state.overview && state.overview.git && state.overview.git.branch ? state.overview.git.branch : "";
    $("plan-participants").value = dedupeList([state.persona, "agy", "cc", "codex"]).join(", ");
    $("plan-body").value = "";
    renderPlanQuickParticipants();
    openModal("modal-new-plan");
    setTimeout(() => $("plan-title").focus(), 30);
  }

  function renderPlanQuickParticipants() {
    const current = splitCsv($("plan-participants").value);
    const candidates = dedupeList(["human", "agy", "cc", "codex", ...state.peers.map((p) => p.agent_id)]);
    $("plan-quick-participants").innerHTML = candidates
      .map(
        (a) =>
          `<button type="button" class="quick-chip ${current.includes(a) ? "selected" : ""}" data-toggle-participant="${escapeHtml(a)}">${escapeHtml(a)}</button>`
      )
      .join("");
  }

  async function handleNewPlanSubmit(e) {
    e.preventDefault();
    const title = $("plan-title").value.trim();
    if (!title) {
      showToast("Plan title is required.", "warn");
      return;
    }
    const btn = $("btn-plan-submit");
    btn.disabled = true;
    btn.textContent = "Creating…";

    try {
      const res = await apiRequest("/api/plans", {
        method: "POST",
        body: {
          plan_id: $("plan-id").value.trim() || null,
          title,
          created_by: state.persona,
          body: $("plan-body").value,
          repo: $("plan-repo").value.trim(),
          branch: $("plan-branch").value.trim(),
          participants: splitCsv($("plan-participants").value),
          status: $("plan-status").value || "active",
        },
      });
      closeModal("modal-new-plan");
      const created = normPlan(res.plan);
      showToast(`Created plan ${created.plan_id}`, "success");
      await Promise.all([loadOverview(), loadAllPlansCatalog()]);
      jumpToPlan(created.plan_id);
    } catch (err) {
      showToast(`Failed to create plan: ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "Create Plan";
    }
  }

  // Register Peer Modal
  function openRegisterPeerModal() {
    const existing = state.peers.find((p) => p.agent_id.toLowerCase() === state.persona.toLowerCase());
    $("peer-agent").value = state.persona;
    $("peer-role").value = existing ? existing.role : state.persona === "human" ? "Human-in-the-Loop Reviewer" : "";
    $("peer-capabilities").value = existing ? existing.capabilities.join(", ") : state.persona === "human" ? "review, decisions, approvals" : "";
    $("peer-repos").value = existing ? existing.repos.join(", ") : "";
    $("peer-note").value = existing ? existing.note : "";
    openModal("modal-register-peer");
    setTimeout(() => $("peer-role").focus(), 30);
  }

  async function handleRegisterPeerSubmit(e) {
    e.preventDefault();
    const agent = $("peer-agent").value.trim();
    if (!agent) {
      showToast("Agent ID is required.", "warn");
      return;
    }
    const btn = $("btn-peer-submit");
    btn.disabled = true;
    btn.textContent = "Saving…";

    try {
      await apiRequest("/api/peers/register", {
        method: "POST",
        body: {
          agent,
          role: $("peer-role").value.trim(),
          capabilities: splitCsv($("peer-capabilities").value),
          repos: splitCsv($("peer-repos").value),
          note: $("peer-note").value.trim(),
        },
      });
      closeModal("modal-register-peer");
      showToast(`Updated presence for ${agent}`, "success");
      await Promise.all([loadPeers(), loadOverview()]);
    } catch (err) {
      showToast(`Failed to register peer: ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "Save Presence";
    }
  }

  // Acquire Claim Modal (with HTTP 409 conflict banner & Force Override)
  function openAcquireClaimModal(prefill = {}) {
    $("claim-conflict-banner").hidden = true;
    $("claim-conflict-banner").innerHTML = "";
    $("btn-claim-force").hidden = true;

    $("claim-agent").value = prefill.agent || state.persona;
    $("claim-ttl").value = prefill.ttl || "1h";
    $("claim-repo").value = prefill.repo || "";
    $("claim-branch").value = prefill.branch || "";
    $("claim-paths").value = (prefill.paths || []).join("\n");
    $("claim-plan").value = prefill.plan_id || "";
    $("claim-note").value = prefill.note || "";

    openModal("modal-acquire-claim");
    setTimeout(() => {
      if ($("claim-repo").value) $("claim-paths").focus();
      else $("claim-repo").focus();
    }, 30);
  }

  async function submitAcquireClaim(force = false) {
    const agent = $("claim-agent").value.trim();
    const repo = $("claim-repo").value.trim();
    const paths = splitCsv($("claim-paths").value);
    if (!agent || !repo || !paths.length) {
      showToast("Agent, repo, and at least one file/glob path are required.", "warn");
      return;
    }

    const btn = force ? $("btn-claim-force") : $("btn-claim-submit");
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = force ? "Overriding…" : "Acquiring…";

    try {
      await apiRequest("/api/claims", {
        method: "POST",
        body: {
          agent,
          repo,
          paths,
          branch: $("claim-branch").value.trim(),
          plan_id: $("claim-plan").value || "",
          ttl: $("claim-ttl").value.trim() || "1h",
          note: $("claim-note").value.trim(),
          force,
        },
      });
      closeModal("modal-acquire-claim");
      showToast(force ? "Claim acquired (forced override)" : "File claim acquired", "success");
      await Promise.all([
        loadOverview(),
        state.section === "peers" ? loadClaims() : Promise.resolve(),
        state.section === "plans" && state.selectedPlanId ? openPlanDetail(state.selectedPlanId, { silent: true }) : Promise.resolve(),
      ]);
    } catch (err) {
      if (err.status === 409 && err.data && (err.data.code === "claim_conflict" || Array.isArray(err.data.conflicts))) {
        renderClaimConflictBanner(err.data);
      } else {
        showToast(`Failed to acquire claim: ${err.message}`, "error", 5000);
      }
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }

  function renderClaimConflictBanner(data) {
    const banner = $("claim-conflict-banner");
    const conflicts = (data.conflicts || []).map(normClaim);
    banner.innerHTML = `
      <div class="conflict-banner-title">Overlapping Active Lease Conflict</div>
      <div>${escapeHtml(data.error || "Another agent already holds an active lease overlapping these paths.")}</div>
      ${conflicts
        .map(
          (c) => `
          <div class="conflict-item">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
              <div>${renderAgentBadge(c.agent_id, "agent-sm")} ${c.node ? `<span class="node-tag">@${escapeHtml(c.node)}</span>` : ""}</div>
              <span class="node-tag">expires ${escapeHtml(formatExactTime(c.expires_at))}</span>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:4px">
              ${c.paths.map((p) => `<span class="coord-chip">${escapeHtml(p)}</span>`).join("")}
            </div>
            ${c.note ? `<div class="muted-hint">${escapeHtml(c.note)}</div>` : ""}
          </div>`
        )
        .join("")}
    `;
    banner.hidden = false;
    $("btn-claim-force").hidden = false;
  }

  // --------------------------------------------------------------------------
  // Polling & Live TTL Countdown
  // --------------------------------------------------------------------------
  function isUserTyping() {
    const el = document.activeElement;
    if (!el) return false;
    const tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
  }

  function updatePollIndicator(status) {
    const btn = $("btn-poll-toggle");
    const label = $("poll-label");
    btn.classList.toggle("paused", state.pollingPaused);
    btn.classList.toggle("syncing", status === "syncing");
    label.textContent = state.pollingPaused ? "Paused" : "Live";
  }

  async function refreshAll({ markRead = false } = {}) {
    const tasks = [loadOverview()];
    if (mail.id === "internal") tasks.push(loadAllPlansCatalog(), loadPeers());
    if (state.section === "mail") {
      tasks.push(loadMessages());
      if (state.selectedThreadId) {
        tasks.push(openThread(state.selectedThreadId, state.selectedMsgId, { markRead }));
      }
    } else if (state.section === "plans") {
      tasks.push(loadPlans());
    } else if (state.section === "peers") {
      tasks.push(loadClaims());
    }
    await Promise.allSettled(tasks);
  }

  let lastRevision = "", lastCheck = 0;
  async function pollTick() {
    if (state.pollingPaused || document.hidden || state.isPolling || hasOpenModal()) return;
    const typing = isUserTyping();
    state.isPolling = true;
    updatePollIndicator("syncing");
    try {
      let revision = "";
      if (state.section === "mail" && !window.amFixture) {
        const res = await apiRequest("/api/mail-revision").catch(() => null);
        revision = res?.revision || "";
        if (revision && revision === lastRevision && Date.now() - lastCheck < 60000) return;
      }
      await loadOverview();
      if (!typing) {
        if (state.section === "mail") {
          await loadMessages();
          // Only refresh thread messages list silently if user isn't typing in reply box
          if (state.selectedThreadId && replyContext && !mail.sending.size) {
            const ctx = replyContext, stamp = detailTicket;
            const incoming = await fetchThread(ctx, ctx.tid, null, false);
            if (stamp !== detailTicket || ctx !== replyContext) return;
            // Re-render thread messages only if message count or state changed
            const prevSig = state.threadMessages.map((m) => `${m.id}:${m.is_read}:${m.is_acked}:${m.is_archived}`).join("|");
            const nextSig = incoming.map((m) => `${m.id}:${m.is_read}:${m.is_acked}:${m.is_archived}`).join("|");
            if (prevSig !== nextSig) {
              state.threadMessages = incoming;
              renderThreadDetail({ scrollToBottom: false });
            }
          }
          lastRevision = revision;
          lastCheck = Date.now();
        } else if (state.section === "plans") {
          await loadPlans();
        } else if (state.section === "peers") {
          await loadPeersAndClaims();
        }
      }
    } catch (_) {
      // Silent during background poll
    } finally {
      state.isPolling = false;
      updatePollIndicator("idle");
    }
  }

  function startTimers() {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(pollTick, POLL_INTERVAL_MS);

    if (ttlTimer) clearInterval(ttlTimer);
    ttlTimer = setInterval(() => {
      if (document.hidden) return;
      $$("[data-claim-expires]").forEach((el) => {
        const exp = Date.parse(el.dataset.claimExpires);
        if (Number.isNaN(exp)) return;
        const rem = Math.max(0, Math.floor((exp - Date.now()) / 1000));
        if (rem <= 0) {
          el.textContent = "expired";
          el.className = "pill pill-status-expired";
        } else {
          el.textContent = formatDurationRemaining(rem);
          el.classList.toggle("ttl-crit", rem < 60);
          el.classList.toggle("ttl-warn", rem >= 60 && rem < 300);
        }
      });
    }, 1000);
  }

  function renderCurrentView() {
    renderPersonaSelect();
    if (state.section === "mail") {
      renderMailList();
      if (state.threadMessages.length) renderThreadDetail({ preserveScroll: true });
    } else if (state.section === "plans") {
      renderPlansList();
      if (state.planDetail) renderPlanDetail();
    } else if (state.section === "peers") {
      renderPeersGrid();
      renderClaimsTable();
    }
  }

  // --------------------------------------------------------------------------
  // Global Event Wiring & Keyboard Shortcuts
  // --------------------------------------------------------------------------
  function wireEvents() {
    // Topbar controls
    $("btn-theme-toggle").addEventListener("click", toggleTheme);
    $("btn-sync-now").addEventListener("click", triggerSync);
    $("btn-compose").addEventListener("click", () => openComposeModal());
    $("brand-home").addEventListener("click", () => navigate("mail:attention"));

    $("btn-sidebar-toggle").addEventListener("click", () => {
      if ($("sidebar").classList.contains("open")) closeMobileSidebar();
      else openMobileSidebar();
    });
    $("sidebar-backdrop").addEventListener("click", closeMobileSidebar);

    $("btn-poll-toggle").addEventListener("click", () => {
      state.pollingPaused = !state.pollingPaused;
      updatePollIndicator("idle");
      showToast(state.pollingPaused ? "Auto-refresh paused" : "Auto-refresh resumed (5s)", "info", 1800);
      if (!state.pollingPaused) pollTick();
    });

    // Persona switcher
    $("persona-select").addEventListener("change", (e) => {
      if (e.target.value === "__custom__") {
        $("custom-persona-wrap").hidden = false;
        $("custom-persona-input").value = "";
        $("custom-persona-input").focus();
      } else {
        setPersona(e.target.value);
      }
    });

    const applyCustomPersona = () => {
      const val = $("custom-persona-input").value.trim();
      $("custom-persona-wrap").hidden = true;
      if (val) setPersona(val);
      else renderPersonaSelect();
    };
    $("btn-custom-persona-apply").addEventListener("click", applyCustomPersona);
    $("btn-custom-persona-cancel").addEventListener("click", () => {
      $("custom-persona-wrap").hidden = true;
      renderPersonaSelect();
    });
    $("custom-persona-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        applyCustomPersona();
      } else if (e.key === "Escape") {
        $("custom-persona-wrap").hidden = true;
        renderPersonaSelect();
      }
    });

    // Sidebar nav buttons
    $$(".nav-item[data-nav]").forEach((btn) => {
      btn.addEventListener("click", () => {
        if (btn.dataset.nav.startsWith("mail:") && state.filters.plan_id) {
          state.filters.plan_id = "";
        }
        navigate(btn.dataset.nav);
      });
    });

    $("btn-sidebar-new-plan").addEventListener("click", openNewPlanModal);

    // Sidebar active plans delegation
    $("sidebar-active-plans").addEventListener("click", (e) => {
      const openBtn = e.target.closest("[data-sidebar-open-plan]");
      if (openBtn) {
        closeMobileSidebar();
        jumpToPlan(openBtn.dataset.sidebarOpenPlan);
        return;
      }
      const filterBtn = e.target.closest("[data-sidebar-filter-plan]");
      if (filterBtn) {
        closeMobileSidebar();
        filterMailByPlan(filterBtn.dataset.sidebarFilterPlan);
      }
    });

    // Mail toolbar & filters
    $("btn-refresh-mail").addEventListener("click", () => {
      if (mail.id !== "internal" && mail.id !== "all") return syncMailbox(false);
      loadMessages();
      loadOverview();
    });

    $("mail-search-input").addEventListener("input", (e) => {
      state.filters.q = e.target.value;
      $("btn-search-clear").hidden = !state.filters.q;
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(() => loadMessages(), 200);
    });

    $("btn-search-clear").addEventListener("click", () => {
      state.filters.q = "";
      $("mail-search-input").value = "";
      loadMessages();
    });

    $("filter-type").addEventListener("change", (e) => {
      state.filters.type = e.target.value;
      loadMessages();
    });

    $("filter-plan").addEventListener("change", (e) => {
      state.filters.plan_id = e.target.value;
      loadMessages();
    });

    $("filter-unread-btn").addEventListener("click", () => {
      state.filters.unread = !state.filters.unread;
      loadMessages();
    });

    $("btn-clear-filters").addEventListener("click", clearMailFilters);

    // Mail list click delegation
    $("mail-list").addEventListener("click", (e) => {
      const planJump = e.target.closest("[data-jump-plan]");
      if (planJump) {
        e.stopPropagation();
        jumpToPlan(planJump.dataset.jumpPlan);
        return;
      }
      const card = e.target.closest(".msg-card");
      if (card) {
        openThread(card.dataset.threadId, card.dataset.msgId, { markRead: true, source: card.dataset.storeId });
      }
    });

    // Empty detail actions
    $("btn-empty-compose").addEventListener("click", () => openComposeModal());
    $("btn-empty-plans").addEventListener("click", () => navigate("plans"));

    // Thread header actions
    $("quarantine-back").addEventListener("click", () => {
      resetDetail();
      renderMailList();
    });
    $("btn-thread-back").addEventListener("click", () => {
      $("view-mail").classList.remove("mobile-detail-open");
    });

    $("btn-thread-read").addEventListener("click", () => {
      const ids = state.threadMessages.filter((m) => !m.is_read).map((m) => m.id);
      if (!ids.length) return;
      updateMessagesState(ids, { read: true }, "Marked thread read");
    });

    $("btn-thread-ack").addEventListener("click", () => {
      const ids = state.threadMessages.filter((m) => !m.is_acked).map((m) => m.id);
      if (!ids.length) return;
      updateMessagesState(ids, { ack: true, read: true }, "Thread acknowledged");
    });

    $("btn-thread-archive").addEventListener("click", () => {
      const ids = state.threadMessages.filter((m) => !m.is_archived).map((m) => m.id);
      if (!ids.length) return;
      updateMessagesState(ids, { archive: true, read: true }, "Archived thread");
    });

    $("btn-thread-refresh").addEventListener("click", () => {
      if (state.selectedThreadId) openThread(state.selectedThreadId, state.selectedMsgId, { markRead: false });
    });

    // Thread meta & messages click delegation (plan jump, ack per message, copy code/sha)
    $("thread-meta-chips").addEventListener("click", (e) => {
      const planJump = e.target.closest("[data-jump-plan]");
      if (planJump) jumpToPlan(planJump.dataset.jumpPlan);
    });

    document.addEventListener("click", (e) => {
      // Code block copy button
      const copyCodeBtn = e.target.closest(".md-code-copy");
      if (copyCodeBtn) {
        const pre = copyCodeBtn.closest(".md-code-block")?.querySelector("pre code");
        if (pre && navigator.clipboard) {
          navigator.clipboard.writeText(pre.textContent || "").then(() => {
            copyCodeBtn.textContent = "Copied";
            setTimeout(() => (copyCodeBtn.textContent = "Copy"), 1400);
          });
        }
        return;
      }

      // Mermaid source copy button
      const copyMermaidBtn = e.target.closest(".md-mermaid-copy");
      if (copyMermaidBtn) {
        const srcCode = copyMermaidBtn.closest(".md-mermaid-block")?.querySelector(".md-mermaid-source code");
        if (srcCode && navigator.clipboard) {
          navigator.clipboard.writeText(srcCode.textContent || "").then(() => {
            copyMermaidBtn.textContent = "Copied";
            setTimeout(() => (copyMermaidBtn.textContent = "Copy"), 1400);
          });
        }
        return;
      }

      // Mermaid source toggle button
      const toggleMermaidBtn = e.target.closest(".md-mermaid-toggle");
      if (toggleMermaidBtn) {
        const block = toggleMermaidBtn.closest(".md-mermaid-block");
        const srcPre = block?.querySelector(".md-mermaid-source");
        if (srcPre) {
          const isOpen = !srcPre.hidden;
          srcPre.hidden = isOpen;
          toggleMermaidBtn.textContent = isOpen ? "Source" : "Hide Source";
          toggleMermaidBtn.setAttribute("aria-expanded", isOpen ? "false" : "true");
        }
        return;
      }

      // Copy text chip (commit SHA, plan ID)
      const copyTextBtn = e.target.closest("[data-copy-text]");
      if (copyTextBtn) {
        const txt = copyTextBtn.dataset.copyText;
        if (txt && navigator.clipboard) {
          navigator.clipboard.writeText(txt).then(() => showToast(`Copied: ${txt}`, "info", 1600));
        }
        return;
      }

      // Per-message Ack button
      const msgAckBtn = e.target.closest("[data-msg-ack]");
      if (msgAckBtn) {
        const id = msgAckBtn.dataset.msgAck;
        updateMessagesState([id], { ack: true, read: true }, "Message acknowledged");
        return;
      }

      // Release claim buttons (in both Plan detail & Claims table)
      const relBtn = e.target.closest("[data-release-claim]");
      if (relBtn) {
        releaseClaim(relBtn.dataset.releaseClaim, relBtn.dataset.claimOwner);
        return;
      }

      // Jump to plan from Claims table
      const planJump = e.target.closest("#claims-container [data-jump-plan]");
      if (planJump) {
        jumpToPlan(planJump.dataset.jumpPlan);
        return;
      }

      // Jump to thread from Plan detail
      const threadJump = e.target.closest("[data-jump-thread]");
      if (threadJump) {
        jumpToThread(threadJump.dataset.jumpThread, threadJump.dataset.jumpMsg);
        return;
      }

      // Message peer shortcut button
      const msgPeer = e.target.closest("[data-message-peer]");
      if (msgPeer) {
        openComposeModal({ to: [msgPeer.dataset.messagePeer] });
        return;
      }

      // Close modal buttons
      const closeBtn = e.target.closest("[data-close-modal]");
      if (closeBtn) {
        closeModal(closeBtn.dataset.closeModal);
        return;
      }

      // Click outside modal card closes modal
      if (e.target.classList.contains("modal-overlay")) {
        closeModal(e.target.id);
      }
    });

    // Inline Quick Reply Composer
    $("reply-type-pills").addEventListener("click", (e) => {
      const btn = e.target.closest(".type-preset");
      if (!btn) return;
      state.reply.type = btn.dataset.type;
      syncReplyTypeButtons();
    });

    wireChipInput("reply-to-input", () => state.reply.to, renderReplyChips);
    wireChipInput("reply-cc-input", () => state.reply.cc, renderReplyChips);

    $("reply-body").addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        $("reply-form").requestSubmit();
      }
    });
    $("reply-form").addEventListener("submit", handleReplySubmit);

    // Plans View
    $("btn-new-plan").addEventListener("click", openNewPlanModal);
    $("btn-empty-new-plan").addEventListener("click", openNewPlanModal);
    $("plans-status-tabs").addEventListener("click", (e) => {
      const tab = e.target.closest(".seg-tab");
      if (!tab) return;
      state.plansStatusFilter = tab.dataset.status;
      $$("#plans-status-tabs .seg-tab").forEach((t) => t.classList.toggle("active", t === tab));
      loadPlans();
    });
    $("plans-list").addEventListener("click", (e) => {
      const card = e.target.closest(".plan-card");
      if (card) openPlanDetail(card.dataset.planId);
    });

    // Peers & Claims View
    const btnViewConflicts = $("btn-view-claim-conflicts");
    if (btnViewConflicts) {
      btnViewConflicts.addEventListener("click", () => {
        navigate("peers");
        const claimsEl = $("claims-active-conflicts-banner") || $("claims-container");
        if (claimsEl) claimsEl.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    }
    const btnDismissConflicts = $("btn-dismiss-claim-conflicts");
    if (btnDismissConflicts) {
      btnDismissConflicts.addEventListener("click", () => {
        state.dismissedConflictSig = conflictSignature(state.claimConflicts);
        const banner = $("global-claim-conflicts-banner");
        if (banner) banner.hidden = true;
      });
    }
    $("btn-quick-register-human").addEventListener("click", quickRegisterCurrentPersona);
    $("btn-open-register-peer").addEventListener("click", openRegisterPeerModal);
    $("btn-open-acquire-claim").addEventListener("click", () => openAcquireClaimModal());
    $("btn-refresh-claims").addEventListener("click", () => loadPeersAndClaims());

    $("claims-filter-repo").addEventListener("input", (e) => {
      state.claimsFilter.repo = e.target.value;
      clearTimeout(claimRepoDebounce);
      claimRepoDebounce = setTimeout(() => loadClaims(), 220);
    });
    $("claims-filter-plan").addEventListener("change", (e) => {
      state.claimsFilter.plan_id = e.target.value;
      loadClaims();
    });
    $("claims-include-inactive").addEventListener("change", (e) => {
      state.claimsFilter.include_inactive = e.target.checked;
      loadClaims();
    });

    // Compose Modal interactions
    $("compose-quick-to").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-toggle-to]");
      if (!btn) return;
      const val = btn.dataset.toggleTo;
      if (state.composeTo.includes(val)) {
        state.composeTo = state.composeTo.filter((x) => x !== val);
      } else {
        state.composeTo.push(val);
      }
      renderComposeToChips();
      renderComposeQuickRecipients();
    });

    wireChipInput(
      "compose-to-input",
      () => state.composeTo,
      () => {
        renderComposeToChips();
        renderComposeQuickRecipients();
      }
    );

    $$("#modal-compose .editor-tab").forEach((btn) => {
      btn.addEventListener("click", () => setComposeEditorTab(btn.dataset.editorTab));
    });
    $("compose-body").addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        $("compose-form").requestSubmit();
      }
    });
    $("mb-discard").addEventListener("click", () => {
      if (composeContext && !$("btn-compose-submit").disabled && confirm("确认丢弃当前邮箱的草稿？"))
        closeModal("modal-compose", true);
    });
    $("compose-form").addEventListener("input", renderComposeAfk);
    $("compose-form").addEventListener("submit", handleComposeSubmit);

    // New Plan Modal interactions
    $("plan-quick-participants").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-toggle-participant]");
      if (!btn) return;
      const val = btn.dataset.toggleParticipant;
      let list = splitCsv($("plan-participants").value);
      if (list.includes(val)) list = list.filter((x) => x !== val);
      else list.push(val);
      $("plan-participants").value = list.join(", ");
      renderPlanQuickParticipants();
    });
    $("plan-participants").addEventListener("input", renderPlanQuickParticipants);
    $("new-plan-form").addEventListener("submit", handleNewPlanSubmit);

    // Register Peer Modal
    $("register-peer-form").addEventListener("submit", handleRegisterPeerSubmit);

    // Acquire Claim Modal
    $$(".ttl-preset").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("claim-ttl").value = btn.dataset.ttl;
      });
    });
    $("acquire-claim-form").addEventListener("submit", (e) => {
      e.preventDefault();
      submitAcquireClaim(false);
    });
    $("btn-claim-force").addEventListener("click", () => submitAcquireClaim(true));

    // Visibility change: immediately poll when returning to tab
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && !state.pollingPaused) {
        pollTick();
      }
    });

    // Global Keyboard Shortcuts
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (hasOpenModal()) {
          $$(".modal-overlay:not([hidden])").forEach(m => closeModal(m.id));
          return;
        }
        if (document.activeElement && document.activeElement !== document.body) {
          document.activeElement.blur();
        }
        return;
      }

      if (hasOpenModal() || isUserTyping() || e.metaKey || e.ctrlKey || e.altKey) return;

      if (e.key === "/") {
        e.preventDefault();
        if (state.section !== "mail") navigate("mail:all");
        $("mail-search-input").focus();
      } else if (e.key === "c" || e.key === "C") {
        e.preventDefault();
        openComposeModal();
      } else if (e.key === "j" && state.section === "mail" && state.messages.length) {
        e.preventDefault();
        stepMailSelection(1);
      } else if (e.key === "k" && state.section === "mail" && state.messages.length) {
        e.preventDefault();
        stepMailSelection(-1);
      } else if (e.key === "r" && state.section === "mail" && state.selectedThreadId) {
        e.preventDefault();
        $("reply-body").focus();
      } else if (e.key === "e" && state.section === "mail" && state.threadMessages.length) {
        e.preventDefault();
        const archiveBtn = $("btn-thread-archive");
        if (archiveBtn && !archiveBtn.disabled) archiveBtn.click();
      }
    });
  }

  function wireChipInput(inputId, getList, onRender) {
    const input = $(inputId);
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === ",") {
        e.preventDefault();
        commitChipInput(input, getList(), onRender);
      } else if (e.key === "Backspace" && !input.value) {
        const list = getList();
        if (list.length) {
          list.pop();
          onRender();
        }
      }
    });
    input.addEventListener("blur", () => {
      commitChipInput(input, getList(), onRender);
    });
  }

  function stepMailSelection(delta) {
    let idx = state.selectedMsgId
      ? state.messages.findIndex((m) => m.store_id === mail.source && m.id === state.selectedMsgId)
      : -1;
    if (idx < 0 && state.selectedThreadId) {
      idx = state.messages.findIndex((m) => m.store_id === mail.source && m.thread_id === state.selectedThreadId);
    }
    const nextIdx = idx < 0 ? 0 : Math.max(0, Math.min(state.messages.length - 1, idx + delta));
    const target = state.messages[nextIdx];
    if (target) {
      openThread(target.thread_id, target.id, { markRead: true, source: target.store_id });
      const card = $(`mail-list`).querySelector(`[data-store-id="${CSS.escape(target.store_id)}"][data-msg-id="${CSS.escape(target.id)}"]`);
      if (card) card.scrollIntoView({ block: "nearest" });
    }
  }

  // --------------------------------------------------------------------------
  // Bootstrap
  // --------------------------------------------------------------------------
  async function init() {
    $("filter-type").add(new Option("任务", "tasks"));
    window.addEventListener("online", () => syncMailbox(true));
    window.addEventListener("am-bar-ready", () => {
      if (mail.picker.isConnected) document.querySelector("#am-bar .am-role").after(mail.picker);
    });
    renderPersonaSelect();
    wireEvents();
    updateNavHighlight();

    try {
      if (!state.hasSavedPersona) {
        const ov = await apiRequest("/api/overview");
        await mail.refresh().catch(() => {});
        state.overview = ov;
        if (ov && ov.default_agent && ov.default_agent !== state.persona) {
          state.persona = ov.default_agent;
          renderPersonaSelect();
        }
        renderOverview();
        await Promise.all([loadAllPlansCatalog(), loadPeers(), loadMessages()]);
      } else {
        await Promise.all([loadOverview(), loadAllPlansCatalog(), loadPeers(), loadMessages()]);
      }
      // A read-only entry point to the combined list. Never open or mark a thread on load.
      if (location.hash === "#all-mail" && state.mailView === "attention" && !state.selectedThreadId) {
        if (mail.picker.isConnected) {
          state.mailView = "all";
          switchMailbox("all");
        } else {
          navigate("mail:all");
        }
      }
    } catch (err) {
      showToast(`Unable to connect to Agent Mail API: ${err.message}`, "error", 6000);
    }

    startTimers();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
