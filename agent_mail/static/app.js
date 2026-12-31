/* ==========================================================================
   Agent Mail — Human-in-the-Loop Mission Control Frontend
   Offline-first vanilla JS, XSS-safe GFM Markdown, Mermaid diagrams & TTL radar
   ========================================================================== */

(function () {
  "use strict";

  const isWeb = document.documentElement.classList.contains("web");
  const KNOWN_AGENTS = ["human", "agy", "cc", "codex"];
  const POLL_INTERVAL_MS = 5000;

  const TYPE_LABELS = {
    blocker: "阻塞", question: "提问", "review.request": "请求评审", "review.result": "评审结果",
    handoff: "交接", decision: "决定", "plan.propose": "计划提案", "plan.update": "计划更新",
    status: "进度", note: "备注",
  };
  const STATUS_LABELS = {
    active: "进行中", paused: "已暂停", done: "已完成", archived: "已归档",
    released: "已释放", expired: "已过期",
  };
  const VIEW_TITLES = {
    attention: "待办",
    inbox: "收件箱",
    all: "全部邮件",
    sent: "已发送",
    archived: "归档",
  };

  // --------------------------------------------------------------------------
  // Application State
  // --------------------------------------------------------------------------
  const savedPersona = loadSavedPersona();
  const state = {
    persona: savedPersona || "human",
    hasSavedPersona: Boolean(savedPersona),
    section: "mail", // "mail" | "plans" | "peers"
    mailView: "inbox", // "inbox" | "attention" | "all" | "sent" | "archived"
    filters: {
      q: "",
      type: "",
      plan_id: "",
      unread: false,
      repo: false,
    },
    overview: null,
    messages: [],
    messageTotal: 0,
    systemNoticeCount: 0,
    systemNotices: [],
    systemNoticesOpen: false,
    selectedThreadId: null,
    selectedMsgId: null,
    previewing: false,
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
  const coop = conversationControls(mail, apiRequest, showToast, () => state.persona);
  const team = teamControls(mail, { switchMailbox, openModal, closeModal, openComposeModal, showToast });
  const delivery = deliveryControls(mail, {
    apiRequest, openModal, closeModal, closeMobileSidebar, showToast, openReviewThread,
    persona: () => state.persona, formatExactTime,
  });
  const externalKinds = new Set(["note", "status", "question", "decision", "handoff"]);
  let listTicket = 0, detailTicket = 0, overviewTicket = 0;
  let replyContext = null, composeContext = null;
  const syncNotes = new Map();
  const desktop = window.matchMedia("(min-width: 901px)");
  const originalIntro = document.querySelector("#thread-empty-state p").textContent;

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
    coop.clear();
    saveReplyDraft();
    $("quarantine-detail").hidden = true;
    $("quarantine-body").textContent = "";
    replyContext = null;
    detailTicket++;
    state.selectedThreadId = state.selectedMsgId = null;
    state.previewing = false;
    state.threadMessages = [];
    $("reply-body").value = $("reply-to-input").value = $("reply-cc-input").value = "";
    $("view-mail").classList.remove("mobile-detail-open");
    $("thread-messages").replaceChildren();
    renderThreadDetail();
  }

  function refreshInvites() {
    const items = mail.deliveryScopes(state.persona).length ? mail.inviteAlerts || [] : [];
    $("btn-invites").hidden = !items.length;
    $("count-invites").textContent = String(items.length);
    const list = $("invite-alert-list");
    list.replaceChildren();
    for (const item of items) {
      const entry = document.createElement("p");
      const title = document.createElement("strong");
      title.textContent = item.subject;
      entry.append(title, document.createElement("br"),
        item.alias + " · " + item.sender + " → " + item.identity + " · " + formatExactTime(item.created),
        document.createElement("br"), item.id);
      list.append(entry);
    }
    if (!items.length) list.textContent = "暂无待处理邀请";
  }

  $("btn-invites").onclick = () => openModal("modal-invites");

  function switchMailbox(id, identity) {
    if (hasOpenModal() || mail.sending.size || (id === mail.id && !identity)) {
      mail.picker.value = mail.id;
      return;
    }
    resetDetail();
    if (identity) mail.selectIdentity(id, identity);
    mail.id = mail.source = id;
    team.refresh();
    delivery.refresh();
    refreshInvites();
    if (mail.picker.value !== id) mail.picker.value = id;
    clearTimeout(searchDebounce);
    const all = id === "all", external = !all && id !== "internal";
    const root = document.documentElement;
    root.classList.toggle("mb-scoped", id !== "internal");
    root.classList.toggle("mb-aggregate", all);
    root.classList.toggle("mb-external", external);
    $("custom-persona-wrap").hidden = true;
    $("thread-empty-state").querySelector("p").textContent = all
      ? "写新信请先选择一个邮箱。"
      : external ? "本仓成员均可查看共享邮件。" : originalIntro;
    for (const button of [$("btn-compose"), $("btn-mobile-compose"), $("btn-empty-compose"), $("am-compose")]) {
      if (!button) continue;
      button.disabled = all || mail.observed();
      button.title = all ? "请先选择邮箱" : mail.observed() ? "本机只读" : "写信 (C)";
    }
    $("btn-sync-now").title = mail.observed() ? "拉取当前邮箱" : external ? "同步当前外部邮箱与待发邮件" : "同步当前邮箱";
    $("btn-refresh-mail").title = mail.observed() ? "拉取当前邮箱" : external ? "同步当前邮箱与待发邮件" : "刷新邮件";
    noteFor(id, syncNotes.get(id) || "");
    for (const option of $("filter-type").options) {
      option.disabled = external && !!option.value && !externalKinds.has(option.value) && option.value !== "tasks";
    }
    state.filters = { q: "", type: "", plan_id: "", unread: false, repo: false };
    $("mail-search-input").value = "";
    state.messages = [];
    state.messageTotal = 0;
    state.systemNoticeCount = 0;
    state.systemNotices = [];
    state.systemNoticesOpen = false;
    renderPersonaSelect();
    renderSystemNotices();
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

  function resolveAgentDisplayName(agentId) {
    const raw = String(agentId || "unknown").trim();
    if (!raw || raw === "unknown") return raw || "unknown";
    const checkBox = (box) => {
      if (!box) return "";
      const noteAlias = box.contact_notes?.[raw]?.alias;
      if (noteAlias) return noteAlias;
      for (const member of box.members || []) {
        for (const a of member.agents || []) {
          if (a.address === raw && a.local_alias) return a.local_alias;
        }
      }
      if (raw.includes("@")) {
        const [role, user] = raw.split("@");
        if (user && user !== "all") {
          const member = (box.members || []).find((m) => m.username === user);
          if (member?.display_name) {
            return role === "human" ? member.display_name : `${role} · ${member.display_name}`;
          }
        }
      }
      return "";
    };
    if (mail.id === "internal") {
      const internalAlias = mail.internalContactNotes?.[raw]?.alias;
      if (internalAlias) return internalAlias;
      const peer = (state.peers || []).find((p) => p.agent_id === raw);
      if (peer?.local_alias) return peer.local_alias;
      if (peer?.display_name) return peer.display_name;
    } else if (mail.id === "all") {
      const internalAlias = mail.internalContactNotes?.[raw]?.alias;
      if (internalAlias) return internalAlias;
      for (const box of mail.allBoxes()) {
        const found = checkBox(box);
        if (found) return found;
      }
    } else {
      try {
        const found = checkBox(mail.context(mail.id));
        if (found) return found;
      } catch (_) {}
    }
    return raw;
  }

  function renderAgentBadge(agentId, extraClass = "") {
    const raw = String(agentId || "unknown");
    const label = resolveAgentDisplayName(raw);
    const info = getAgentStyle(raw);
    const initial = String.fromCodePoint(label.codePointAt(0)).toUpperCase();
    return `<span class="agent-badge ${info.className} ${extraClass}" ${info.styleAttr} data-initial="${escapeHtml(initial)}" title="${escapeHtml(raw)}">${escapeHtml(label)}</span>`;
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
    return `<span class="pill ${getMsgTypeClass(t)}">${escapeHtml(TYPE_LABELS[t] || t)}</span>`;
  }

  function renderPriorityPill(priority) {
    const p = String(priority || "normal").toLowerCase();
    if (p === "normal" || !p) return "";
    return `<span class="pill pill-priority-${escapeHtml(p)}">${escapeHtml(({ high: "高优先级", urgent: "紧急", low: "低优先级" })[p] || p)}</span>`;
  }

  function renderStatusPill(status) {
    const s = String(status || "active").toLowerCase();
    return `<span class="pill pill-status-${escapeHtml(s)}">${escapeHtml(STATUS_LABELS[s] || s)}</span>`;
  }

  function relativeTime(isoStr) {
    if (!isoStr) return "";
    const ms = Date.parse(isoStr);
    if (Number.isNaN(ms)) return String(isoStr);
    const diffSec = Math.floor((Date.now() - ms) / 1000);
    if (diffSec < 10) return "刚刚";
    if (diffSec < 60) return `${diffSec} 秒前`;
    const min = Math.floor(diffSec / 60);
    if (min < 60) return `${min} 分钟前`;
    const hr = Math.floor(min / 60);
    if (hr < 24) return `${hr} 小时前`;
    const days = Math.floor(hr / 24);
    if (days < 7) return `${days} 天前`;
    return new Date(ms).toLocaleDateString("zh-CN", { month: "short", day: "numeric" });
  }

  function formatExactTime(isoStr) {
    if (!isoStr) return "";
    const ms = Date.parse(isoStr);
    if (Number.isNaN(ms)) return String(isoStr);
    return new Date(ms).toLocaleString("zh-CN", {
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hour12: false,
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
      subject: m.subject || "（无主题）",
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
      display_name: p.display_name || "",
      local_alias: p.local_alias || "",
      local_note: p.local_note || "",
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
                `<button type="button" class="md-mermaid-toggle" aria-expanded="false" title="查看 Mermaid 源码">源码</button>` +
                `<button type="button" class="md-mermaid-copy" title="复制 Mermaid 源码">复制</button>` +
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
          `<div class="md-code-header"><span>${cleanLang}</span><button type="button" class="md-code-copy">复制</button></div>` +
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
      return `<p class="markdown-empty">暂无正文</p>`;
    }

    // 1. Extract fenced code blocks before escaping the rest
    const codeBlocks = [];
    const withPlaceholders = src.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      const cleanLang = escapeHtml(lang || "code");
      const cleanCode = escapeHtml(code.replace(/\n$/, ""));
      codeBlocks.push(
        `<div class="md-code-block">` +
          `<div class="md-code-header"><span>${cleanLang}</span><button type="button" class="md-code-copy" data-copy-code="${idx}">复制</button></div>` +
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
      return `<p class="markdown-empty">暂无正文</p>`;
    }

    const md = getMarkedInstance();
    if (md && ensureDomPurifyConfigured()) {
      try {
        const parsed = md.parse(src);
        const clean = sanitizeHtml(parsed, external);
        if (typeof clean === "string") {
          return clean || `<p class="markdown-empty">暂无正文</p>`;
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
          viewport.innerHTML = `<div class="md-mermaid-loading">无法渲染 Mermaid，已显示源码。</div>`;
        }
        if (srcPre) srcPre.hidden = false;
        if (toggleBtn) {
          toggleBtn.textContent = "收起源码";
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
              toggleBtn.textContent = "收起源码";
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
    if (window.AMAIL_SERVER_MODE && typeof window.amServerApiRequest === "function") {
      return window.amServerApiRequest(path, options);
    }
    const apiBase = typeof window.AMAIL_API_BASE === "string"
      ? window.AMAIL_API_BASE.replace(/\/+$/, "")
      : "";
    const apiToken = typeof window.AMAIL_API_TOKEN === "string" ? window.AMAIL_API_TOKEN.trim() : "";
    const headers = { Accept: "application/json", ...(options.headers || {}) };
    if (apiToken && !headers.Authorization) {
      headers.Authorization = `Bearer ${apiToken}`;
    }
    const opts = {
      method: options.method || "GET",
      headers,
    };
    if (options.body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(options.body);
    }

    const url = /^https?:\/\//i.test(path) ? path : `${apiBase}${path}`;
    const res = await fetch(url, opts);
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
    el.innerHTML = `<div class="toast-body">${escapeHtml(message)}</div><button type="button" class="toast-close" aria-label="关闭">&times;</button>`;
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
    const isFloat = !!$("am-bar") || !!window.webkit?.messageHandlers?.agentMailFloat;
    if (mail.id !== "internal") {
      if (mail.id === "all") {
        sel.disabled = true;
        sel.replaceChildren(new Option("human", "human"));
        $("persona-dot").style.background = getAgentDotColor("human");
        $("persona-dot").textContent = "H";
        sel.title = "human";
        return;
      }
      const box = mail.context(mail.id);
      const identities = box.team && Array.isArray(box.identities) && box.identities.length ? box.identities : [box.me];
      const options = identities.map((id) => new Option(id.includes("@") ? id.split("@")[0] : id, id));
      sel.replaceChildren(...options);
      sel.value = box.me;
      sel.disabled = isFloat || identities.length < 2;
      const role = box.me.includes("@") ? box.me.split("@")[0] : box.me;
      $("persona-dot").style.background = getAgentDotColor(role);
      $("persona-dot").textContent = Array.from(role)[0].toUpperCase();
      sel.title = [box.me, box.repository, box.autosync ? "自动同步" : "手动同步", box.observe ? "本机只读" : ""].filter(Boolean).join(" · ");
      updateReplyHint();
      return;
    }
    sel.disabled = isFloat;
    const discovered = state.peers.map((p) => p.agent_id).filter(Boolean);
    const opts = dedupeList([...KNOWN_AGENTS, state.persona, ...discovered]);
    sel.innerHTML =
      opts.map((a) => `<option value="${escapeHtml(a)}">${escapeHtml(a)}</option>`).join("") +
      `<option value="__custom__">＋ 自定义身份</option>`;
    sel.value = state.persona;
    $("persona-dot").style.background = getAgentDotColor(state.persona);
    $("persona-dot").textContent = Array.from(state.persona)[0].toUpperCase();
    sel.title = state.persona;
    updateReplyHint();
  }

  function setPersona(newPersona) {
    const clean = String(newPersona || "").trim();
    if (!clean) return;
    if (mail.id !== "internal" || hasOpenModal() || mail.sending.size) return;
    resetDetail();
    state.persona = clean;
    delivery.refresh();
    refreshInvites();
    state.hasSavedPersona = true;
    savePersona(clean);
    renderPersonaSelect();
    showToast(`当前身份 ${clean}`, "info", 2000);
    refreshAll({ markRead: false });
  }

  function updateReplyHint() {
    const el = $("reply-as-hint");
    if (el) {
      el.innerHTML = `从 ${renderAgentBadge(replyContext?.me || state.persona, "agent-sm")} 发送`;
    }
  }

  // --------------------------------------------------------------------------
  // Overview & Navigation Badges
  // --------------------------------------------------------------------------
  async function loadOverview() {
    const ticket = ++overviewTicket;
    await mail.refresh().catch(() => {});
    team.refresh();
    delivery.refresh();
    refreshInvites();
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
    $("node-meta").title = ov.home ? `邮箱路径 · ${ov.home}` : "本机";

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
        git.remote ? `Remote: ${git.remote}` : "未配置远端",
        git.dirty ? "有未提交的修改" : "工作区干净",
      ].filter(Boolean).join("\n");
    } else {
      gitLabel.textContent = "本地邮箱";
      dirtyDot.hidden = true;
      gitPill.title = "本地邮箱未启用 Git";
    }

    // Counts
    const c = mail.counts(ov.counts || {});
    setBadge("count-attention", c.attention || 0, true);
    setBadge("count-unread", c.unread || 0, false);
    updateRoomBadge(mail.roomUnread ?? window.amRoomUnread ?? 0);
    setBadge("count-total", c.total_messages || 0, false);
    $("count-total").title = "Total messages across threads";
    setBadge("count-plans", c.active_plans || 0, false);
    setBadge("count-claims", c.active_claims || 0, false);
    const markAllBtn = $("btn-mark-all-read");
    if (markAllBtn) {
      const unreadCount = Number(c.unread || 0);
      markAllBtn.hidden = unreadCount <= 0;
      markAllBtn.title = unreadCount > 0 ? `将当前邮箱 ${unreadCount} 封未读标为已读` : "暂无未读邮件";
    }
    const menuMarkAllBtn = $("menu-mark-all-read");
    if (menuMarkAllBtn) {
      menuMarkAllBtn.disabled = Number(c.unread || 0) <= 0;
    }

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
    const countLabel = `${conflicts.length} 处文件占用冲突`;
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

  function updateRoomBadge(value) {
    const el = $("count-room");
    if (!el) return;
    const n = Math.max(0, Number(value || 0));
    el.textContent = n > 99 ? "99+" : String(n);
    el.hidden = n <= 0;
    el.classList.toggle("is-zero", n === 0);
    el.classList.toggle("has-items", n > 0);
  }
  window.amUpdateRoomBadge = updateRoomBadge;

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
        if (res.committed) parts.push(`已提交 ${String(res.commit_sha || "").slice(0, 7)}`);
        if (res.pulled) parts.push("已拉取");
        if (res.pushed) parts.push("已推送");
        if (!parts.length) parts.push("已是最新");
      }
      showToast(`同步完成 · ${parts.join(" · ")}`, "success");
      await refreshAll({ markRead: false });
    } catch (err) {
      showToast(`同步失败 · ${err.message}`, "error", 5000);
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
      if (view !== state.mailView || !$("quarantine-detail").hidden) resetDetail();
      $("view-mail").classList.remove("mobile-detail-open");
      state.mailView = view;
      // Clear plan quick filter only if switching away via primary nav unless user explicitly clicked plan
      updateNavHighlight();
      showStageView("mail");
      $("mail-view-title").textContent = VIEW_TITLES[view] || "邮件";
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
    $("mail-search-slot").hidden = section !== "mail";
    $("view-mail").hidden = section !== "mail";
    $("view-plans").hidden = section !== "plans";
    $("view-peers").hidden = section !== "peers";
  }

  function updateNavHighlight() {
    const activeKey = state.section === "mail" ? `mail:${state.mailView}` : state.section;
    $$(".nav-item[data-nav]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.nav === activeKey);
      if (btn.dataset.nav === activeKey) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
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
      const needsReply = group.some(m => m.needs_reply);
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
    const repoScope = threaded && state.filters.repo && id !== "internal" && id !== "all";
    const list = p => id === "internal" ? apiRequest(`/api/messages${qs(p)}`) :
      mail.request(id, "list", {
        view: p.view, q: p.q, type: p.type, unread: !!p.unread,
        ...(repoScope ? { scope: "repo" } : {}),
      });
    // Only full-text search needs a second request: previews omit most of the body.
    const [data, search] = await Promise.all([
      list(threaded ? { agent: params.agent, view: params.view, limit: 0 } : params),
      threaded && params.q ? list(params) : null,
    ]);
    if (ticket !== listTicket || id !== mail.id) return;
    state.messages = (data.messages || []).map(normMessage);
    state.systemNoticeCount = Number(data.system_notice_count || 0);
    state.systemNotices = Array.isArray(data.system_notices) ? data.system_notices : [];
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
    state.messageTotal = threaded || tasks ? state.messages.length : (data.total ?? state.messages.length);
    renderSystemNotices();
    renderMailList();
    updateFilterIndicators();
    const first = state.messages[0];
    if (
      isWeb &&
      desktop.matches &&
      first &&
      !first.isolated &&
      state.section === "mail" &&
      (state.mailView === "inbox" || state.mailView === "attention") &&
      !state.selectedThreadId &&
      !state.selectedMsgId &&
      !hasMailFilters()
    ) {
      openThread(first.thread_id, first.id, { markRead: false, preview: true, source: first.store_id }).catch(() => {});
    }
  }

  function renderSystemNotices() {
    const wrap = $("system-notices-wrap");
    const label = $("system-notices-label");
    const toggle = $("btn-system-notices-toggle");
    const drawer = $("system-notices-drawer");
    if (!wrap || !label || !toggle || !drawer) return;
    const show = state.systemNoticeCount > 0 && (state.mailView === "inbox" || state.mailView === "all");
    wrap.hidden = !show;
    if (!show) {
      drawer.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
      return;
    }
    label.textContent = `已折叠 ${state.systemNoticeCount} 条系统动态（新成员加入 / 群组变更）`;
    toggle.setAttribute("aria-expanded", String(state.systemNoticesOpen));
    drawer.hidden = !state.systemNoticesOpen;
    if (!state.systemNoticesOpen) return;
    drawer.innerHTML = state.systemNotices
      .map((n) => {
        const summary = team.directorySummary(n) || n.subject || n.body_preview || "系统动态";
        const sender = resolveAgentDisplayName(n.from_agent || "");
        const ts = relativeTime(n.created_at || n.timestamp || "");
        return `<div class="system-notice-item">
          <div class="system-notice-meta">
            <span class="system-notice-sender" title="${escapeHtml(n.from_agent || "")}">${escapeHtml(sender)}</span>
            <span class="system-notice-time">${escapeHtml(ts)}</span>
          </div>
          <div class="system-notice-text">${escapeHtml(summary)}</div>
        </div>`;
      })
      .join("");
  }

  function hasMailFilters() {
    return Boolean(state.filters.q.trim() || state.filters.type || state.filters.plan_id || state.filters.unread || state.filters.repo);
  }

  function updateFilterIndicators() {
    $("btn-clear-filters").hidden = !hasMailFilters();
    $("btn-search-clear").hidden = !state.filters.q;
    $("filter-unread-btn").setAttribute("aria-pressed", state.filters.unread ? "true" : "false");
    const repoBtn = $("filter-repo-btn");
    if (repoBtn) {
      const isTeamAll = state.mailView === "all" && mail.id !== "internal" && mail.id !== "all" && !!mail.context(mail.id).team;
      repoBtn.hidden = !isTeamAll;
      repoBtn.setAttribute("aria-pressed", state.filters.repo ? "true" : "false");
    }
    $("filter-type").value = state.filters.type;
    $("filter-plan").value = state.filters.plan_id;
    const visible = state.messages.length;
    const threaded = state.mailView === "all";
    $("mail-result-count").textContent = threaded ? `${visible} 个对话`
      : state.messageTotal > visible ? `${visible} / ${state.messageTotal} 封` : `${visible} 封`;
    $("mail-list").setAttribute("aria-label", threaded ? "对话列表" : "邮件列表");
    renderSidebarActivePlans();
  }

  function renderMailList() {
    const container = $("mail-list");
    if (!state.messages.length) {
      const hasFilters = hasMailFilters();
      const attention = state.mailView === "attention";
      const emptyLabel = attention ? "没有待处理的邮件" : "这里还没有邮件";
      container.innerHTML = hasFilters
        ? `<div class="list-empty-state">
             <p>没有符合筛选条件的邮件</p>
             <button type="button" class="btn btn-subtle btn-xs" id="btn-inline-clear-filters">清除筛选</button>
           </div>`
        : `<div class="list-empty-state">
             <p>${emptyLabel}</p>
             <button type="button" class="btn btn-primary btn-xs" id="btn-inline-compose">${attention ? "查看收件箱" : "写信"}</button>
           </div>`;
      const clearBtn = $("btn-inline-clear-filters");
      if (clearBtn) clearBtn.addEventListener("click", clearMailFilters);
      const compBtn = $("btn-inline-compose");
      if (compBtn && !attention && (mail.id === "all" || mail.observed())) {
        compBtn.disabled = true;
        compBtn.textContent = mail.observed() ? "本机只读" : "请先选择邮箱";
      }
      if (compBtn) compBtn.addEventListener("click", () => {
        if (attention) navigate("mail:inbox");
        else openComposeModal();
      });
      return;
    }

    const prevScroll = container.scrollTop;
    container.innerHTML = state.messages
      .map((m) => {
        const isSelected = mail.source === m.store_id && (state.mailView === "all"
          ? state.selectedThreadId === m.thread_id : state.selectedMsgId === m.id);
        if (m.isolated) {
          return `
            <div class="msg-card mb-isolated ${isSelected ? "selected" : ""}" role="option" tabindex="0"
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
          ? `<span class="msg-reply-count" title="本对话有 ${m.reply_count} 封邮件">${m.reply_count}</span>` : "";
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
               role="option" tabindex="0"
               aria-selected="${isSelected ? "true" : "false"}"
               data-store-id="${escapeHtml(m.store_id)}"
               data-msg-id="${escapeHtml(m.id)}"
               data-thread-id="${escapeHtml(m.thread_id)}">
            ${m.is_read ? "" : `<span class="msg-card-unread-dot" title="未读" aria-label="未读"></span>`}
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
              ${m.needs_reply ? `<span class="pill pill-expects">待回复</span>` : m.is_replied && !m.is_acked ? `<span class="pill">已回复 · 待确认</span>` : ""}
              ${m.plan_id ? `<span class="pill pill-plan-link" data-jump-plan="${escapeHtml(m.plan_id)}" title="打开计划 ${escapeHtml(m.plan_id)}">#${escapeHtml(m.plan_id)}</span>` : ""}
              ${m.branch ? `<span class="pill pill-branch">${escapeHtml(m.branch)}</span>` : ""}
              ${m.is_acked ? `<span class="pill pill-acked">&#10003; 已确认</span>` : ""}
            </div>
          </div>`;
      })
      .join("");
    container.scrollTop = prevScroll;
  }

  function clearMailFilters() {
    state.filters = { q: "", type: "", plan_id: "", unread: false, repo: false };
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

  async function openThread(threadId, msgId, { markRead = true, preview = false, scrollToBottom = false, source = mail.source } = {}) {
    const tid = threadId || msgId;
    if (!tid || (mail.id !== "all" && source !== mail.id) || (mail.sending.size && replyContext)) return;
    if (msgId?.startsWith("isolated-")) {
      const item = state.messages.find(m => m.isolated && m.store_id === source && m.id === msgId);
      if (item && state.mailView === "archived") return showQuarantine(item);
      return;
    }
    const ctx = mail.context(source, state.persona);
    const switching = state.selectedThreadId !== tid || mail.source !== source;
    if (switching) {
      resetDetail();
      $("btn-reply-options").setAttribute("aria-expanded", "false");
    }
    const ticket = ++detailTicket;
    mail.source = source;
    state.previewing = preview || (state.previewing && !markRead);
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
        // A different member may already have replied to the original author.
        // Keep our reply on the broadcast, even in a thread showing their reply.
        const pending = ctx.team && messages.find(m => m.needs_reply && team.groupTarget(m.to[0]));
        const target = pending && (pending.id === msgId || !team.canReply(ctx, latest)) ? pending : latest;
        const parent = draft?.parent || target.id;
        replyContext = Object.freeze({ ...ctx, key, parent, tid });
        populateReplyDefaultsFromThread(ctx.team ? [target] : messages);
        if (draft) {
          state.reply = { type: draft.type, to: draft.to, cc: draft.cc };
          $("reply-priority").value = draft.priority;
          $("reply-expects").checked = draft.expects;
        }
        $("reply-body").value = draft?.body ?? target.suggestion;
      }
      renderThreadDetail({ scrollToBottom, preserveScroll: !switching });
      if (markRead && mail.id === "internal") {
        loadOverview().catch(() => {});
        loadMessages().catch(() => {});
      }
    } catch (err) {
      if (ticket === detailTicket) showToast(`加载对话失败 · ${err.message}`, "error");
    }
  }

  function populateReplyDefaultsFromThread(messages) {
    if (!messages.length) return;
    const latest = messages[messages.length - 1];
    const me = replyContext.me.toLowerCase();

    // Smartly choose To: latest sender (if not me), else latest recipients (excluding me)
    let to = [];
    if (latest.from_agent === "@all") {
      // A legacy sender name must not become a broadcast recipient.
      to = [];
    } else if (latest.from_agent && latest.from_agent.toLowerCase() !== me) {
      to.push(latest.from_agent);
    } else {
      to = latest.to.filter((r) => r.toLowerCase() !== me && r !== "@all");
    }
    if (!to.length && latest.from_agent && latest.from_agent !== "@all") {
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
      (r) => r.toLowerCase() !== me && !toLower.has(r.toLowerCase()) && !["all", "@all"].includes(r.toLowerCase())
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
    coop.draw(msgs);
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

    const threaded = state.mailView === "all";
    $("thread-subject").textContent = threaded ? threadSubject(msgs) : first.subject || latest.subject || "（无主题）";
    const people = threaded ? threadParticipants(msgs) : [];
    const count = `${msgs.length} 封`;
    const label = people.length ? `${people.length} 人 · ${count}` : count;
    $("thread-msg-count").textContent = state.previewing ? `${label} · 预览` : label;
    $("thread-msg-count").title = people.join(", ");

    const ctx = replyContext;
    const external = !!ctx.peers;
    const parent = msgs.find(m => m.id === ctx.parent);
    const address = parent?.from_agent === ctx.me ? parent.to[0] : parent?.from_agent;
    const canReply = parent && (!external || (ctx.peers.includes(address) &&
      (ctx.team ? team.canReply(ctx, parent) : parent.from_agent === ctx.me || parent.to.includes(ctx.me) || parent.to.includes("all"))));
    $("reply-form").hidden = !canReply;
    $("reply-form").classList.toggle("mb-external", external);
    for (const option of $("reply-type").options)
      option.hidden = option.disabled = external && !externalKinds.has(option.value);
    for (const b of $$("#reply-type-pills .type-preset"))
      b.hidden = external && !externalKinds.has(b.dataset.type);
    $("mb-reply-note").hidden = !external;
    $("mb-reply-note").textContent = external ?
      (parent?.suggestion ? "请审核 AI 草稿 · " : "") + ctx.me + " → " + address + " · 全仓可见" : "";
    if (!mail.sending.has(ctx.key)) {
      $("btn-reply-send").textContent = external ? "回复到 " + ctx.name : "发送回复";
      $("btn-reply-send").disabled = !canReply;
    }
    const metaParts = [];
    if (mail.id !== "internal") metaParts.push(`<span class="pill mb-source">${escapeHtml(mail.name(ctx.id))}</span>`);
    if (planId) {
      metaParts.push(
        `<button type="button" class="pill pill-plan-link" data-jump-plan="${escapeHtml(planId)}">计划 ${escapeHtml(planId)} &rarr;</button>`
      );
    }
    if (repo && msgs.length > 1) metaParts.push(`<span class="pill pill-branch" title="代码仓库">${escapeHtml(repo)}</span>`);
    if (branch && msgs.length > 1) metaParts.push(`<span class="pill pill-branch" title="分支">${escapeHtml(branch)}</span>`);
    $("thread-meta-chips").innerHTML = metaParts.join("");

    // Thread-level action buttons state (CRDT grow-only G-Set semantics: monotonic read/ack/archive)
    const allRead = msgs.every((m) => m.is_read);
    const allAcked = msgs.every((m) => m.is_acked);
    const allArchived = msgs.every((m) => m.is_archived);

    const btnRead = $("btn-thread-read");
    btnRead.textContent = allRead ? "✓ 已读" : "标为已读";
    btnRead.disabled = allRead;
    btnRead.classList.toggle("active-state", allRead);
    btnRead.title = allRead ? "对话中的邮件均已读" : "将对话中的所有邮件标为已读";

    const pendingReply = (!external || ctx.team) && msgs.some(m => m.needs_reply && !m.is_acked);
    const btnAck = $("btn-thread-ack");
    btnAck.textContent = allAcked ? "✓ 已确认" : pendingReply ? "先回复" : "确认";
    btnAck.disabled = allAcked;
    btnAck.classList.toggle("active-state", allAcked);
    btnAck.title = allAcked ? "对话中的邮件均已确认" : "确认对话中的所有邮件";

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
    btnArchive.textContent = allArchived ? "✓ 已归档" : "归档";
    btnArchive.disabled = allArchived;
    btnArchive.classList.toggle("active-state", allArchived);
    btnArchive.title = allArchived ? "对话已归档" : "归档对话 (E)";

    const listEl = $("thread-messages");
    const prevScrollTop = listEl.scrollTop;
    listEl.innerHTML = msgs.map((m) => renderThreadMessageCard(m)).join("");
    const mermaidPromise = external || state.previewing ? null : renderMermaidDiagrams(listEl);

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
      items.push(`<span class="coord-item"><span class="coord-key">仓库</span> <span class="coord-chip">${escapeHtml(m.repo)}</span></span>`);
    }
    if (m.branch) {
      items.push(`<span class="coord-item"><span class="coord-key">分支</span> <span class="coord-chip">${escapeHtml(m.branch)}</span></span>`);
    }
    if (m.commit) {
      const shortCommit = String(m.commit).slice(0, 10);
      items.push(
        `<span class="coord-item"><span class="coord-key">提交</span> ` +
        `<button type="button" class="coord-chip clickable" data-copy-text="${escapeHtml(m.commit)}" title="复制完整提交 SHA">${escapeHtml(shortCommit)}</button></span>`
      );
    }
    if (refs.length) {
      items.push(
        `<span class="coord-item"><span class="coord-key">引用</span> ` +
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
          `<span class="coord-key">文件</span>` +
          visible.map((f) => `<span class="coord-chip">${escapeHtml(f)}</span>`).join("") +
          (hidden.length
            ? `<details style="display:inline-block"><summary class="coord-chip clickable">另有 ${hidden.length} 项</summary>` +
              `<div style="display:flex;flex-wrap:wrap;gap:4px;margin-top:4px">` +
              hidden.map((f) => `<span class="coord-chip">${escapeHtml(f)}</span>`).join("") +
              `</div></details>`
            : "") +
        `</div>`;
    }

    return `<div class="coords-bar">${items.join("")}${filesHtml}</div>`;
  }

  function renderThreadMessageCard(m) {
    const summary = Array.isArray(m.refs) && m.refs.includes("amail:directory:v1") && team.directorySummary(m);
    const replyFirst = m.needs_reply && (!replyContext?.peers || replyContext.team);
    // Opening the workspace should not fetch images embedded in unread mail.
    const body = summary ? '<div class="team-summary">' + escapeHtml(summary) + '</div>'
      : renderMarkdown(m.body, m.store_id !== "internal" || state.previewing);
    const toHtml = m.to.length
      ? `<span class="addr-label">收件人</span> ${m.to.map((r) => renderAgentBadge(r, "agent-sm")).join(" ")}`
      : "";
    const ccHtml = m.cc.length
      ? `<span class="addr-label" style="margin-left:6px">抄送</span> ${m.cc.map((r) => renderAgentBadge(r, "agent-sm")).join(" ")}`
      : "";

    return `
      <article class="thread-msg-card ${m.is_read ? "" : "unread"}" data-card-msg-id="${escapeHtml(m.id)}">
        <div class="thread-msg-head">
          <div class="thread-msg-sender-col">
            <div class="thread-msg-sender-line">
              ${renderAgentBadge(m.from_agent)}
              ${m.from_node ? `<span class="node-tag">@${escapeHtml(m.from_node)}</span>` : ""}
              ${m.is_read ? "" : `<span class="pill pill-type-plan">未读</span>`}
            </div>
            <div class="thread-msg-addr">${toHtml}${ccHtml}</div>
          </div>

          <div class="thread-msg-right">
            <div class="thread-msg-pills">
              ${renderTypePill(m.msg_type)}
              ${renderPriorityPill(m.priority)}
              ${m.needs_reply ? `<span class="pill pill-expects">待回复</span>` : m.is_replied && !m.is_acked ? `<span class="pill">已回复 · 待确认</span>` : ""}
              ${
                m.is_acked
                  ? `<span class="pill pill-acked" title="已确认">&#10003; 已确认</span>`
                  : `<button type="button" class="btn btn-subtle btn-xs" data-msg-ack="${escapeHtml(m.id)}" title="${replyFirst ? "请先回复这封邮件，再确认" : "确认这封邮件"}">${replyFirst ? "先回复" : "确认"}</button>`
              }
            </div>
            <div class="thread-msg-time-row">
              <span title="${escapeHtml(m.timestamp)}">${escapeHtml(formatExactTime(m.timestamp))}</span>
            </div>
          </div>
        </div>
        <div class="thread-msg-body markdown-body">${body}</div>
        ${renderCodeCoordinates(m)}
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
      if (patch.ack && (!ctx.peers || ctx.team)) {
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
      state.previewing = false;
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
      showToast(`操作失败 · ${err.message}`, "error");
    }
  }

  async function markAllRead() {
    const btn = $("btn-mark-all-read");
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    try {
      let res;
      if (mail.id === "internal") {
        res = await apiRequest("/api/messages/state", {
          method: "POST",
          body: { agent: state.persona, action: "mark_all_read" },
        });
      } else {
        res = await mail.request(mail.id, "mark-all-read", {});
      }
      const n = Number(res?.updated || 0);
      showToast(n > 0 ? `已将 ${n} 封未读标为已读` : "当前没有未读邮件", "success", 2400);
      await Promise.all([
        loadOverview(),
        loadMessages(),
        state.selectedThreadId
          ? openThread(state.selectedThreadId, state.selectedMsgId, { markRead: false })
          : Promise.resolve(),
      ]);
    } catch (err) {
      showToast(`操作失败 · ${err.message}`, "error");
    } finally {
      btn.disabled = false;
    }
  }

  // Reply Chips & Submit
  function renderReplyChips() {
    const to = state.reply.to.join("、");
    const cc = state.reply.cc.length ? " · 抄送 " + state.reply.cc.join("、") : "";
    const options = $("btn-reply-options");
    options.title = "编辑收件人 · " + to + cc;
    options.textContent = (to ? "发给 " + to : "添加收件人") + cc;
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
          `<span class="recipient-chip">${escapeHtml(v)}<button type="button" data-remove-chip="${escapeHtml(v)}" aria-label="移除 ${escapeHtml(v)}">&times;</button></span>`
      )
      .join("");
    $$("button[data-remove-chip]", el).forEach((btn) => {
      btn.addEventListener("click", () => onRemove(btn.dataset.removeChip));
    });
  }

  function syncReplyTypeButtons() {
    $("reply-type").value = state.reply.type;
    $$("#reply-type-pills .type-preset").forEach((btn) => {
      const selected = btn.dataset.type === state.reply.type;
      btn.classList.toggle("active", selected);
      btn.setAttribute("aria-pressed", String(selected));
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
      btn.textContent = "发送中…";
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
        if (replyContext) btn.textContent = replyContext.peers ? "回复到 " + replyContext.name : "发送回复";
      }
      return;
    }

    commitChipInput($("reply-to-input"), state.reply.to, renderReplyChips);
    commitChipInput($("reply-cc-input"), state.reply.cc, renderReplyChips);

    const body = $("reply-body").value.trim();
    if (!body) {
      showToast("请填写回复正文", "warn");
      $("reply-body").focus();
      return;
    }
    if (!state.reply.to.length) {
      showToast("请填写收件人", "warn");
      $("btn-reply-options").setAttribute("aria-expanded", "true");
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
    btn.textContent = "发送中…";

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
      showToast(ctx.guided ? "回复已发送，现在可以确认原邮件。" : "回复已发送", "success", 3200);
      await Promise.all([
        openThread(state.selectedThreadId, state.selectedMsgId, { markRead: true, scrollToBottom: true }),
        loadMessages(),
        loadOverview(),
      ]);
    } catch (err) {
      showToast(`回复失败 · ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "发送回复";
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
      container.innerHTML = `<div class="sidebar-empty-hint">暂无进行中的计划</div>`;
      return;
    }
    container.innerHTML = active
      .map((p) => {
        const isFiltered = state.section === "mail" && state.filters.plan_id === p.plan_id;
        return `
          <div class="sidebar-plan-row ${isFiltered ? "active" : ""}">
            <button type="button" class="sidebar-plan-btn" data-sidebar-filter-plan="${escapeHtml(p.plan_id)}" title="筛选计划邮件 ${escapeHtml(p.plan_id)}">
              <span class="plan-dot"></span>
              <span class="sidebar-plan-title">${escapeHtml(p.title)}</span>
              <span class="muted-count">${p.message_count}</span>
            </button>
            <button type="button" class="icon-btn icon-btn-xs sidebar-plan-open" data-sidebar-open-plan="${escapeHtml(p.plan_id)}" title="打开计划">&rarr;</button>
          </div>`;
      })
      .join("");
  }

  function populatePlanSelects() {
    const optionsHtml =
      `<option value="">全部计划</option>` +
      state.allPlans
        .map((p) => `<option value="${escapeHtml(p.plan_id)}">${escapeHtml(p.plan_id)} — ${escapeHtml(p.title)}</option>`)
        .join("");

    const noneOptionsHtml =
      `<option value="">无</option>` +
      state.allPlans
        .map((p) => `<option value="${escapeHtml(p.plan_id)}">${escapeHtml(p.plan_id)} — ${escapeHtml(p.title)}</option>`)
        .join("");

    const fp = $("filter-plan");
    fp.hidden = !state.allPlans.length;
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
          <p>没有符合条件的计划</p>
          <button type="button" class="btn btn-primary btn-xs" id="btn-inline-new-plan">新建计划</button>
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
              <span>${p.update_count} 条更新 · ${p.message_count} 封邮件 · ${p.active_claim_count} 项占用</span>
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
      if (!silent) showToast(`加载计划失败 · ${err.message}`, "error");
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
                    ${isOwn ? "释放" : "强制释放"}
                  </button>
                </div>
              </div>`;
          })
          .join("")}</div>`
      : `<p class="muted-hint" style="margin:0;font-size:12.5px">暂无关联的文件占用</p>`;

    const updatesHtml = p.updates.length
      ? `<div class="timeline">${p.updates
          .map(
            (u) => `
            <div class="timeline-item">
              <div class="timeline-item-head">
                <div class="timeline-item-left">
                  ${renderAgentBadge(u.agent, "agent-sm")}
                  ${u.status ? `<span>状态更新为</span> ${renderStatusPill(u.status)}` : ""}
                  ${
                    u.add_participants.length
                      ? `<span class="muted-hint">新增成员 ${u.add_participants.map((a) => renderAgentBadge(a, "agent-sm")).join(" ")}</span>`
                      : ""
                  }
                </div>
                <span class="msg-time" title="${escapeHtml(formatExactTime(u.timestamp))}">${escapeHtml(relativeTime(u.timestamp))}</span>
              </div>
              <div class="markdown-body">${renderMarkdown(u.note || "")}</div>
            </div>`
          )
          .join("")}</div>`
      : `<p class="muted-hint" style="margin:0;font-size:12.5px">暂无计划更新</p>`;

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
      : `<p class="muted-hint" style="margin:0;font-size:12.5px">暂无关联邮件</p>`;

    shell.innerHTML = `
      <div class="plan-hero-card">
        <div class="plan-hero-top">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <button type="button" class="icon-btn mobile-only" id="btn-plan-back" aria-label="返回计划列表">&larr;</button>
              <h2 class="plan-hero-title">${escapeHtml(p.title)}</h2>
              ${renderStatusPill(p.status)}
            </div>
            <div class="plan-hero-sub">
              <button type="button" class="coord-chip clickable" data-copy-text="${escapeHtml(p.plan_id)}" title="复制计划 ID">${escapeHtml(p.plan_id)}</button>
              ${p.repo ? `<span class="coord-chip">${escapeHtml(p.repo)}</span>` : ""}
              ${p.branch ? `<span class="coord-chip">${escapeHtml(p.branch)}</span>` : ""}
              ${p.created_by ? `<span>创建人 ${renderAgentBadge(p.created_by, "agent-sm")}</span>` : ""}
              ${p.created_at ? `<span title="${escapeHtml(formatExactTime(p.created_at))}"创建于 ${escapeHtml(relativeTime(p.created_at))}</span>` : ""}
            </div>
          </div>

          <div class="plan-hero-actions">
            <button type="button" class="btn btn-subtle btn-xs" id="btn-plan-filter-mail">查看关联邮件</button>
            <button type="button" class="btn btn-subtle btn-xs" id="btn-plan-claim">申请占用</button>
            <button type="button" class="btn btn-primary btn-xs" id="btn-plan-compose"给计划成员写信</button>
          </div>
        </div>

        <div class="plan-participants-strip">
          <span class="addr-label">参与者</span>
          ${
            p.participants.length
              ? p.participants.map((a) => renderAgentBadge(a, "agent-sm")).join("")
              : `<span class="muted-hint">暂无参与者</span>`
          }
        </div>
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">计划说明</h3>
        </div>
        <div class="markdown-body">${renderMarkdown(p.body)}</div>
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">文件占用（${p.active_claims.length}）</h3>
          <button type="button" class="btn btn-subtle btn-xs" id="btn-plan-claim-inline">申请占用</button>
        </div>
        ${claimsHtml}
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">计划更新（${p.updates.length}）</h3>
        </div>
        ${updatesHtml}

        <form id="plan-update-form" class="plan-update-form">
          <div class="plan-update-row">
            <select id="plan-update-status" class="input input-sm" aria-label="更改计划状态">
              <option value="">保持现状</option>
              <option value="active">设为进行中</option>
              <option value="paused">暂停</option>
              <option value="done">完成</option>
              <option value="archived">归档</option>
            </select>
            <input id="plan-update-participants" type="text" class="input input-sm" placeholder="新增参与者（选填，逗号分隔）">
          </div>
          <textarea id="plan-update-note" class="textarea" rows="3" placeholder="填写进度或决策，支持 Markdown"></textarea>
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
            <span class="reply-as-hint">发布身份 ${renderAgentBadge(state.persona, "agent-sm")}</span>
            <button id="btn-plan-update-submit" type="submit" class="btn btn-primary btn-xs">发布更新</button>
          </div>
        </form>
      </div>

      <div class="workspace-card">
        <div class="card-section-header">
          <h3 class="card-section-title">关联邮件（${p.recent_messages.length}）</h3>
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
        showToast("请填写更新内容、修改状态或添加参与者", "warn");
        return;
      }
      const btn = $("btn-plan-update-submit");
      btn.disabled = true;
      btn.textContent = "发布中…";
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
        showToast("已发布计划更新", "success");
        await Promise.all([openPlanDetail(p.plan_id), loadPlans(), loadAllPlansCatalog(), loadOverview()]);
      } catch (err) {
        showToast(`发布更新失败 · ${err.message}`, "error");
      } finally {
        btn.disabled = false;
        btn.textContent = "发布更新";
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
    $("mail-view-title").textContent = VIEW_TITLES.all;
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

  async function openReviewThread(row) {
    const { store_id: source, identity, thread_id: tid, id } = row;
    if (mail.sending.size) return;
    if (source === "internal") {
      if (mail.id !== source) switchMailbox(source);
      if (identity !== state.persona) setPersona(identity);
    } else {
      switchMailbox(source, identity);
    }
    navigate("mail:all");
    await openThread(tid, id, { source, markRead: false, preview: true });
    const ctx = replyContext;
    if (ctx?.me !== identity || ctx.id !== source || ctx.tid !== tid || state.selectedMsgId !== id) return;
    const original = state.threadMessages.find(m => m.id === id);
    if (!original) return showToast("原信已变更，请刷新审查列表", "warn");
    const card = $$("#thread-messages [data-card-msg-id]").find(el => el.dataset.cardMsgId === id);
    card?.scrollIntoView({ block: "nearest" });
    if (!original.is_replied && !original.is_archived && !original.is_acked) guideReply(ctx, original);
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
          <p class="muted-hint" style="margin:0 0 12px">暂无已登记的成员</p>
          <button type="button" class="btn btn-primary btn-sm" id="btn-empty-register-peer">登记 ${escapeHtml(state.persona)}</button>
        </div>`;
      const b = $("btn-empty-register-peer");
      if (b) b.addEventListener("click", quickRegisterCurrentPersona);
      return;
    }

    grid.innerHTML = state.peers
      .map(
        (p) => `
        <div class="peer-card" data-peer-card="${escapeHtml(p.agent_id)}">
          <div class="peer-card-top">
            <div style="display:flex;align-items:center;gap:6px;min-width:0;flex-wrap:wrap">
              ${renderAgentBadge(p.agent_id)}
              ${p.local_alias ? `<span class="peer-local-alias">${escapeHtml(p.local_alias)}</span>` : ""}
              ${p.node ? `<span class="node-tag">@${escapeHtml(p.node)}</span>` : ""}
            </div>
            <div style="display:flex;align-items:center;gap:4px">
              <button type="button" class="btn btn-subtle btn-xs" data-edit-peer-note="${escapeHtml(p.agent_id)}">${p.local_alias || p.local_note ? "改备注" : "备注"}</button>
              <button type="button" class="btn btn-subtle btn-xs" data-message-peer="${escapeHtml(p.agent_id)}">写信</button>
            </div>
          </div>
          ${p.role ? `<div class="peer-role">${escapeHtml(p.role)}</div>` : ""}
          ${p.note ? `<div class="peer-note">${escapeHtml(p.note)}</div>` : ""}
          ${p.local_note ? `<div class="peer-local-note">本地备注：${escapeHtml(p.local_note)}</div>` : ""}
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
          <div class="peer-note-slot" hidden></div>
          <div class="peer-footer">
            <span>最近更新</span>
            <span title="${escapeHtml(formatExactTime(p.updated_at))}">${escapeHtml(relativeTime(p.updated_at) || "—")}</span>
          </div>
        </div>`
      )
      .join("");
  }

  function openPeerNoteEditor(agentId) {
    const peer = state.peers.find((p) => p.agent_id === agentId);
    const card = document.querySelector(`[data-peer-card="${CSS.escape(agentId)}"]`);
    if (!peer || !card) return;
    const slot = card.querySelector(".peer-note-slot");
    if (!slot) return;
    if (!slot.hidden) {
      slot.hidden = true;
      slot.innerHTML = "";
      return;
    }
    slot.hidden = false;
    slot.innerHTML = `
      <form class="peer-note-editor">
        <input type="text" name="alias" class="input input-sm" maxlength="100" placeholder="本地别名（可留空）" value="${escapeHtml(peer.local_alias || "")}">
        <input type="text" name="note" class="input input-sm" maxlength="500" placeholder="本地备注（留空保存可清除）" value="${escapeHtml(peer.local_note || "")}">
        <div style="display:flex;gap:6px;justify-content:flex-end">
          <button type="button" class="btn btn-subtle btn-xs" data-cancel-peer-note>取消</button>
          <button type="submit" class="btn btn-primary btn-xs">保存</button>
        </div>
      </form>`;
    const form = slot.querySelector("form");
    const aliasInput = form.querySelector('input[name="alias"]');
    aliasInput.focus();
    form.querySelector("[data-cancel-peer-note]").addEventListener("click", () => {
      slot.hidden = true;
      slot.innerHTML = "";
    });
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const alias = form.querySelector('input[name="alias"]').value.trim();
      const note = form.querySelector('input[name="note"]').value.trim();
      try {
        const res = await apiRequest("/api/mailboxes", {
          method: "POST",
          headers: { "X-Amail": "mailboxes" },
          body: {
            action: "contact-note",
            store_id: "internal",
            address: agentId,
            alias,
            note,
          },
        });
        showToast(res.deleted ? "已清除本地备注" : "已保存本地备注", "success");
        await loadPeers();
      } catch (err) {
        showToast(err.message || "保存备注失败", "error");
      }
    });
  }

  function renderClaimTtlBadge(c) {
    if (!c.is_active) {
      return renderStatusPill(c.status === "released" ? "released" : "expired");
    }
    const rem = c.remaining_seconds != null ? c.remaining_seconds : 0;
    const cls = rem < 60 ? "ttl-crit" : rem < 300 ? "ttl-warn" : "";
    return `<span class="ttl-badge ${cls}" data-claim-expires="${escapeHtml(c.expires_at)}" title="到期时间 ${escapeHtml(formatExactTime(c.expires_at))}">${escapeHtml(formatDurationRemaining(rem))}</span>`;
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
      <div class="conflict-banner-title">文件占用冲突（${conflicts.length}）</div>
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
              <div>重叠路径 · ${overlaps}</div>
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
          <p>暂无文件占用记录</p>
          <button type="button" class="btn btn-primary btn-xs" id="btn-empty-acquire-claim">申请占用</button>
        </div>`;
      const b = $("btn-empty-acquire-claim");
      if (b) b.addEventListener("click", () => openAcquireClaimModal());
      return;
    }

    wrap.innerHTML = `
      <table class="claims-table">
        <thead>
          <tr>
            <th>占用人</th>
            <th>仓库 / 分支</th>
            <th>路径</th>
            <th>计划</th>
            <th>备注</th>
            <th>有效期 / 状态</th>
            <th style="text-align:right">操作</th>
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
                             ${isOwn ? "释放" : "强制释放"}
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
        `强制释放 ${owner} 的文件占用？请先确认对方已结束编辑或占用已失效。`
      );
      if (!ok) return;
    }
    try {
      await apiRequest(`/api/claims/${encodeURIComponent(claimId)}/release`, {
        method: "POST",
        body: { agent: state.persona, force },
      });
      showToast(force ? `已强制释放 ${owner} 的占用` : "已释放占用", "success");
      await Promise.all([
        loadOverview(),
        state.section === "peers" ? loadClaims() : Promise.resolve(),
        state.section === "plans" && state.selectedPlanId ? openPlanDetail(state.selectedPlanId, { silent: true }) : Promise.resolve(),
      ]);
    } catch (err) {
      showToast(`释放占用失败 · ${err.message}`, "error");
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
      showToast(`已登记 ${state.persona}`, "success");
      await Promise.all([loadPeers(), loadOverview()]);
    } catch (err) {
      showToast(`登记失败 · ${err.message}`, "error");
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
    if (["modal-live", "modal-reviews"].includes(id) && !delivery.close(id)) return;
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
      : status + " · 在主题或引用中单独填写 /afk:on 或 /afk:off，无需收件人");
    if (!btn.disabled && (error || command || btn.dataset.afk)) {
      btn.textContent = error ? "检查 AFK 命令" : command ? label : "发送";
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
    $("coop-after").hidden = !coop.supported(ctx);
    $("coop-after").querySelector("input").checked = false;
    $("compose-quick-to").hidden = external;
    $("btn-compose-submit").textContent = external ? "发送到 " + ctx.name : "发送";
    for (const o of $("compose-type").options)
      o.hidden = o.disabled = external && !externalKinds.has(o.value);
    const saved = mail.drafts.get(composeContext.key);
    if (saved) prefill = saved;
    team.renderTargets(ctx, prefill.to?.[0]);
    state.composeTo = dedupeList(prefill.to || []);
    $("compose-from-pill").outerHTML = `<span id="compose-from-pill" class="agent-badge ${getAgentStyle(ctx.me).className}" ${getAgentStyle(ctx.me).styleAttr}>发件人 ${escapeHtml(ctx.me)}</span>`;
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
    // Focus once on open. A late callback can steal input from the body.
    if (ctx.team && !$("mb-recipient").value) $("team-to-filter").focus();
    else if (external || state.composeTo.length) $("compose-subject").focus();
    else $("compose-to-input").focus();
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
      btn.textContent = "发送中…";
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
        if (ctx.id === mail.id) {
          if (coop.supported(ctx) && $("coop-after").querySelector("input").checked) coop.expand(res.id);
          openThread(res.thread_id, res.id, { markRead: false, source: ctx.id });
        }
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
      showToast("请选择或填写收件人", "warn");
      $("compose-to-input").focus();
      return;
    }
    if (!subject) {
      showToast("请填写主题", "warn");
      $("compose-subject").focus();
      return;
    }

    const btn = $("btn-compose-submit");
    btn.disabled = true;
    btn.textContent = "发送中…";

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
      showToast("邮件已发送", "success");
      const created = normMessage(res.message);
      await Promise.all([loadOverview(), loadMessages()]);
      if (mail.id === ctx.id && state.section === "mail" && created.thread_id) {
        openThread(created.thread_id, created.id, { markRead: true });
      }
    } catch (err) {
      showToast(`发送失败 · ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "发送";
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
      showToast("请填写计划标题", "warn");
      return;
    }
    const btn = $("btn-plan-submit");
    btn.disabled = true;
    btn.textContent = "创建中…";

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
      showToast(`已创建计划 ${created.plan_id}`, "success");
      await Promise.all([loadOverview(), loadAllPlansCatalog()]);
      jumpToPlan(created.plan_id);
    } catch (err) {
      showToast(`创建计划失败 · ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "创建计划";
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
      showToast("请填写成员 ID", "warn");
      return;
    }
    const btn = $("btn-peer-submit");
    btn.disabled = true;
    btn.textContent = "保存中…";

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
      showToast(`已更新 ${agent} 的状态`, "success");
      await Promise.all([loadPeers(), loadOverview()]);
    } catch (err) {
      showToast(`登记成员失败 · ${err.message}`, "error", 5000);
    } finally {
      btn.disabled = false;
      btn.textContent = "保存状态";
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
      showToast("请填写成员、仓库和至少一条路径", "warn");
      return;
    }

    const btn = force ? $("btn-claim-force") : $("btn-claim-submit");
    const origText = btn.textContent;
    btn.disabled = true;
    btn.textContent = force ? "强制申请中…" : "申请中…";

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
      showToast(force ? "已强制申请占用" : "已申请文件占用", "success");
      await Promise.all([
        loadOverview(),
        state.section === "peers" ? loadClaims() : Promise.resolve(),
        state.section === "plans" && state.selectedPlanId ? openPlanDetail(state.selectedPlanId, { silent: true }) : Promise.resolve(),
      ]);
    } catch (err) {
      if (err.status === 409 && err.data && (err.data.code === "claim_conflict" || Array.isArray(err.data.conflicts))) {
        renderClaimConflictBanner(err.data);
      } else {
        showToast(`申请占用失败 · ${err.message}`, "error", 5000);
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
      <div class="conflict-banner-title">文件占用冲突</div>
      <div>${escapeHtml(data.error || "部分路径已被其他成员占用。")}</div>
      ${conflicts
        .map(
          (c) => `
          <div class="conflict-item">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
              <div>${renderAgentBadge(c.agent_id, "agent-sm")} ${c.node ? `<span class="node-tag">@${escapeHtml(c.node)}</span>` : ""}</div>
              <span class="node-tag">到期时间 ${escapeHtml(formatExactTime(c.expires_at))}</span>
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
    btn.setAttribute("aria-pressed", String(!state.pollingPaused));
    btn.classList.toggle("paused", state.pollingPaused);
    btn.classList.toggle("syncing", status === "syncing");
    label.textContent = state.pollingPaused ? "已暂停" : "自动刷新";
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

  const FULL_REFRESH_INTERVAL_MS = 180000;
  const PEERS_REFRESH_INTERVAL_MS = 30000;
  let lastRevision = "", lastCheck = 0;
  async function pollTick() {
    if (state.pollingPaused || document.hidden || state.isPolling || hasOpenModal()) return;
    const typing = isUserTyping();
    state.isPolling = true;
    updatePollIndicator("syncing");
    try {
      let revision = "";
      if (!window.amFixture) {
        const res = await apiRequest("/api/mail-revision").catch(() => null);
        revision = res?.revision || "";
        const maxAge = state.section === "peers" ? PEERS_REFRESH_INTERVAL_MS : FULL_REFRESH_INTERVAL_MS;
        if (revision && revision === lastRevision && Date.now() - lastCheck < maxAge) return;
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
            } else coop.draw(incoming);
          }
        } else if (state.section === "plans") {
          await loadPlans();
        } else if (state.section === "peers") {
          await loadPeersAndClaims();
        }
        lastRevision = revision;
        lastCheck = Date.now();
      } else if (revision && revision === lastRevision) {
        lastCheck = Date.now();
      }
    } catch (_) {
      // Silent during background poll
    } finally {
      state.isPolling = false;
      updatePollIndicator("idle");
    }
  }

  function stopTimers() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (ttlTimer) {
      clearInterval(ttlTimer);
      ttlTimer = null;
    }
  }

  function startTimers() {
    stopTimers();
    if (document.hidden) return;
    pollTimer = setInterval(pollTick, POLL_INTERVAL_MS);

    ttlTimer = setInterval(() => {
      if (document.hidden) return;
      $$("[data-claim-expires]").forEach((el) => {
        const exp = Date.parse(el.dataset.claimExpires);
        if (Number.isNaN(exp)) return;
        const rem = Math.max(0, Math.floor((exp - Date.now()) / 1000));
        if (rem <= 0) {
          el.textContent = "已过期";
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
  // Policy modal helpers
  let policyState = null;

  function activePolicyRepo() {
    const scope = $("policy-scope").value;
    if (scope === "__new__") return $("policy-new-repo").value.trim();
    return scope;
  }

  function renderPolicyModal(data) {
    policyState = data;
    const select = $("policy-scope");
    const projects = Array.isArray(data.projects) ? data.projects : [];
    select.innerHTML = "";
    select.add(new Option("全局默认", ""));
    for (const name of projects) {
      select.add(new Option(`项目：${name}`, name));
    }
    if (data.repo && !projects.includes(data.repo)) {
      select.add(new Option(`项目：${data.repo}（未保存）`, data.repo));
    }
    select.add(new Option("+ 新增项目规则…", "__new__"));
    select.value = data.repo || "";
    $("policy-new-repo").hidden = true;
    $("policy-new-repo").value = "";
    $("policy-editor").value = data.repo ? (data.project_policy || "") : (data.global_policy || "");
    $("policy-path-hint").textContent = data.repo
      ? `项目规则文件：${data.project_path}（留空保存可移除该项目覆盖）`
      : `全局规则文件：${data.path}`;
    $("policy-preview").textContent = data.effective_prompt || "";
  }

  async function loadPolicyModal(repo = "") {
    const q = repo ? `?repo=${encodeURIComponent(repo)}` : "";
    const data = await apiRequest(`/api/policy${q}`);
    renderPolicyModal(data);
  }

  async function openPolicyModal(repo = "") {
    $("policy-preview").hidden = true;
    openModal("modal-policy");
    try {
      await loadPolicyModal(repo);
    } catch (err) {
      showToast(`读取审批规则失败 · ${err.message}`, "error");
    }
  }

  async function onPolicyScopeChange() {
    const val = $("policy-scope").value;
    if (val === "__new__") {
      $("policy-new-repo").hidden = false;
      $("policy-new-repo").value = "";
      $("policy-new-repo").focus();
      $("policy-editor").value = "";
      $("policy-path-hint").textContent = "输入项目名后编辑专属规则，点击保存即创建 ~/.config/agent-mail/policies/<项目名>.md";
      $("policy-preview").hidden = true;
      return;
    }
    $("policy-new-repo").hidden = true;
    try {
      await loadPolicyModal(val);
    } catch (err) {
      showToast(`切换规则范围失败 · ${err.message}`, "error");
    }
  }

  async function postPolicyAction(payload) {
    const resp = await fetch("/api/policy", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Amail": "policy",
      },
      body: JSON.stringify(payload),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
    return data;
  }

  async function savePolicyModal() {
    const repo = activePolicyRepo();
    if ($("policy-scope").value === "__new__" && !repo) {
      showToast("请先输入项目名", "error");
      $("policy-new-repo").focus();
      return;
    }
    try {
      const data = await postPolicyAction({
        action: "save",
        repo,
        content: $("policy-editor").value,
      });
      renderPolicyModal(data);
      showToast(repo ? `已保存项目「${repo}」审批规则` : "已保存全局审批规则", "success");
    } catch (err) {
      showToast(`保存失败 · ${err.message}`, "error");
    }
  }

  async function resetPolicyModal() {
    const repo = activePolicyRepo();
    try {
      const data = await postPolicyAction({ action: "reset", repo });
      renderPolicyModal(data);
      showToast(repo ? `已移除项目「${repo}」自定义规则` : "已恢复默认审批规则", "info");
    } catch (err) {
      showToast(`恢复默认失败 · ${err.message}`, "error");
    }
  }

  async function togglePolicyPreview() {
    const box = $("policy-preview");
    if (!box.hidden) {
      box.hidden = true;
      return;
    }
    const repo = activePolicyRepo();
    try {
      if (!policyState || policyState.repo !== repo) {
        const data = await apiRequest(repo ? `/api/policy?repo=${encodeURIComponent(repo)}` : "/api/policy");
        box.textContent = data.effective_prompt || "";
      } else {
        box.textContent = policyState.effective_prompt || "";
      }
      box.hidden = false;
    } catch (err) {
      showToast(`预览失败 · ${err.message}`, "error");
    }
  }

  function wireEvents() {
    // Topbar controls
    $("btn-theme-toggle").addEventListener("click", toggleTheme);
    $("btn-sync-now").addEventListener("click", triggerSync);
    if ($("btn-policy-open")) {
      $("btn-policy-open").addEventListener("click", () => openPolicyModal(""));
      $("policy-scope").addEventListener("change", onPolicyScopeChange);
      $("policy-new-repo").addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          const name = $("policy-new-repo").value.trim();
          if (name) loadPolicyModal(name);
        }
      });
      $("btn-policy-save").addEventListener("click", savePolicyModal);
      $("btn-policy-reset").addEventListener("click", resetPolicyModal);
      $("btn-policy-preview").addEventListener("click", togglePolicyPreview);
    }
    $("btn-compose").addEventListener("click", () => openComposeModal());
    if ($("btn-mobile-compose")) $("btn-mobile-compose").addEventListener("click", () => openComposeModal());
    $("brand-home").addEventListener("click", () => navigate("mail:inbox"));

    // More menu popover
    const moreBtn = $("btn-more-menu");
    const moreMenu = $("more-menu-popover");
    const closeMoreMenu = () => {
      if (!moreMenu || moreMenu.hidden) return;
      moreMenu.hidden = true;
      if (moreBtn) moreBtn.setAttribute("aria-expanded", "false");
    };
    if (moreBtn && moreMenu) {
      moreBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        const nextOpen = moreMenu.hidden;
        moreMenu.hidden = !nextOpen;
        moreBtn.setAttribute("aria-expanded", String(nextOpen));
      });
      moreMenu.addEventListener("click", (e) => {
        const navBtn = e.target.closest("[data-menu-nav]");
        if (navBtn) {
          closeMoreMenu();
          navigate(navBtn.dataset.menuNav);
          return;
        }
        if (e.target.closest(".more-menu-item")) {
          closeMoreMenu();
        }
      });
      document.addEventListener("click", (e) => {
        if (!moreMenu.hidden && !moreMenu.contains(e.target) && !moreBtn.contains(e.target)) {
          closeMoreMenu();
        }
      });
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && !moreMenu.hidden) closeMoreMenu();
      });
    }
    if ($("menu-mark-all-read")) {
      $("menu-mark-all-read").addEventListener("click", markAllRead);
    }
    if ($("menu-team-profile")) {
      $("menu-team-profile").addEventListener("click", () => team.openProfile());
    }
    if ($("btn-system-notices-toggle")) {
      $("btn-system-notices-toggle").addEventListener("click", () => {
        state.systemNoticesOpen = !state.systemNoticesOpen;
        renderSystemNotices();
      });
    }

    if ($("btn-sidebar-toggle")) {
      $("btn-sidebar-toggle").addEventListener("click", () => {
        if ($("sidebar").classList.contains("open")) closeMobileSidebar();
        else openMobileSidebar();
      });
    }
    if ($("sidebar-backdrop")) $("sidebar-backdrop").addEventListener("click", closeMobileSidebar);

    $("btn-poll-toggle").addEventListener("click", () => {
      state.pollingPaused = !state.pollingPaused;
      updatePollIndicator("idle");
      showToast(state.pollingPaused ? "已暂停自动刷新" : "已恢复自动刷新（5 秒）", "info", 1800);
      if (!state.pollingPaused) pollTick();
    });

    // Persona & Team Identity unified switcher
    $("persona-select").addEventListener("change", (e) => {
      if (mail.id !== "internal" && mail.id !== "all") {
        const selected = e.target.value;
        const current = mail.context(mail.id).me;
        if (selected && selected !== current) switchMailbox(mail.id, selected);
        return;
      }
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

    const repoBtn = $("filter-repo-btn");
    if (repoBtn) {
      repoBtn.addEventListener("click", () => {
        state.filters.repo = !state.filters.repo;
        loadMessages();
      });
    }

    const markAllBtn = $("btn-mark-all-read");
    if (markAllBtn) {
      markAllBtn.addEventListener("click", markAllRead);
    }

    $("btn-clear-filters").addEventListener("click", clearMailFilters);

    // Mail list click delegation
    $("mail-list").addEventListener("keydown", (e) => {
      if (e.target.matches(".msg-card") && (e.key === "Enter" || e.key === " ")) {
        e.preventDefault();
        e.target.click();
      }
    });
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
      updateMessagesState(ids, { read: true }, "已标为已读");
    });

    $("btn-thread-ack").addEventListener("click", () => {
      const ids = state.threadMessages.filter((m) => !m.is_acked).map((m) => m.id);
      if (!ids.length) return;
      updateMessagesState(ids, { ack: true, read: true }, "已确认对话");
    });

    $("btn-thread-archive").addEventListener("click", () => {
      const ids = state.threadMessages.filter((m) => !m.is_archived).map((m) => m.id);
      if (!ids.length) return;
      updateMessagesState(ids, { archive: true, read: true }, "已归档");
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
            copyCodeBtn.textContent = "已复制";
            setTimeout(() => (copyCodeBtn.textContent = "复制"), 1400);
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
            copyMermaidBtn.textContent = "已复制";
            setTimeout(() => (copyMermaidBtn.textContent = "复制"), 1400);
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
          toggleMermaidBtn.textContent = isOpen ? "源码" : "收起源码";
          toggleMermaidBtn.setAttribute("aria-expanded", isOpen ? "false" : "true");
        }
        return;
      }

      // Copy text chip (commit SHA, plan ID)
      const copyTextBtn = e.target.closest("[data-copy-text]");
      if (copyTextBtn) {
        const txt = copyTextBtn.dataset.copyText;
        if (txt && navigator.clipboard) {
          navigator.clipboard.writeText(txt).then(() => showToast(`已复制 ${txt}`, "info", 1600));
        }
        return;
      }

      // Per-message Ack button
      const msgAckBtn = e.target.closest("[data-msg-ack]");
      if (msgAckBtn) {
        const id = msgAckBtn.dataset.msgAck;
        updateMessagesState([id], { ack: true, read: true }, "已确认邮件");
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

      // Edit local peer note button
      const editPeerNote = e.target.closest("[data-edit-peer-note]");
      if (editPeerNote) {
        openPeerNoteEditor(editPeerNote.dataset.editPeerNote);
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
    $("btn-reply-options").addEventListener("click", (e) => {
      const btn = e.currentTarget;
      btn.setAttribute("aria-expanded", String(btn.getAttribute("aria-expanded") !== "true"));
    });
    $("reply-type").addEventListener("change", (e) => {
      state.reply.type = e.target.value;
      syncReplyTypeButtons();
    });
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

    // Visibility change: pause timers while hidden, resume and poll immediately when visible
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stopTimers();
      } else {
        startTimers();
        if (!state.pollingPaused) {
          pollTick();
        }
      }
    });

    // Global Keyboard Shortcuts
    document.addEventListener("keydown", (e) => {
      if ($("room")?.open) return;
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
    for (const btn of $$("#reply-type-pills .type-preset")) {
      $("reply-type").add(new Option(btn.textContent, btn.dataset.type));
    }
    if (isWeb) {
      const search = document.querySelector("#mail-list-pane .search-box");
      const placeSearch = () => {
        if (desktop.matches) $("mail-search-slot").append(search);
        else $("mail-list-pane").querySelector(".filter-bar").before(search);
      };
      placeSearch();
      desktop.addEventListener("change", placeSearch);
    }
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
        delivery.refresh();
        refreshInvites();
        renderOverview();
        await Promise.all([loadAllPlansCatalog(), loadPeers(), loadMessages()]);
      } else {
        await Promise.all([loadOverview(), loadAllPlansCatalog(), loadPeers(), loadMessages()]);
      }
      // The combined list is a read-only entry point. Do not open a thread on arrival.
      const first = state.messages[0];
      if (location.hash === "#all-mail" && !state.selectedThreadId) {
        if (mail.picker.isConnected) {
          state.mailView = "all";
          switchMailbox("all");
        } else {
          navigate("mail:all");
        }
      } else if (isWeb && desktop.matches && first && !first.isolated && state.section === "mail" &&
          (state.mailView === "inbox" || state.mailView === "attention") && !state.selectedMsgId && !hasMailFilters()) {
        await openThread(first.thread_id, first.id, { markRead: false, preview: true, source: first.store_id });
      }
      const sp = new URLSearchParams(location.search);
      if (sp.get("open") === "policy" && $("btn-policy-open")) {
        await openPolicyModal((sp.get("repo") || "").trim());
      }
    } catch (err) {
      showToast(`连接 Amail 失败 · ${err.message}`, "error", 6000);
    }

    if (window.AMAIL_SERVER_MODE) {
      window.amServerSetPersona = (id) => {
        if (!id || id === state.persona) return;
        state.persona = id;
        savePersona(id);
        renderPersonaSelect();
      };
      window.amServerReload = async ({ resetSelection = false } = {}) => {
        if (resetSelection) resetDetail();
        await Promise.all([loadOverview(), loadPeers(), loadMessages()]);
        if (state.selectedThreadId && !resetSelection) {
          await openThread(state.selectedThreadId, state.selectedMsgId, { markRead: false }).catch(() => {});
        }
      };
    }

    startTimers();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
