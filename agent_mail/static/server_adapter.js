/* ==========================================================================
   Agent Mail — Remote HTTP+SQLite Server Mode Adapter
   Bridges the unified 2-row Web UI (index.html + app.js + room.js) to /api/v1/*.
   Zero impact on local amail-web / Float mode (no-op unless AMAIL_SERVER_MODE).
   ========================================================================== */

(function () {
  "use strict";
  if (!window.AMAIL_SERVER_MODE) return;

  const STORAGE_TOKEN = "amail_server_token";
  const STORAGE_IDENTITY = "amail_server_identity";
  const STORAGE_MAILBOX = "amail_server_mailbox";
  const STORAGE_READ_PREFIX = "amail_server_read:";
  const SYSTEM_CONTROL_REF = "amail:directory:v1";
  const SYSTEM_INVITE_PREFIX = "[amail-invite:v1] ";
  const REPLY_REQUIRED_TYPES = new Set([
    "blocker",
    "question",
    "review.request",
    "review_request",
    "plan.propose",
    "approval",
    "task",
  ]);
  const ATTENTION_PRIORITIES = new Set(["high", "urgent"]);

  const ctx = {
    health: null,
    authRequired: false,
    mailboxes: [],
    activeMailbox: safeGet(localStorage, STORAGE_MAILBOX) || "",
    lastRevision: "0",
    contactNotes: {},
    authModalOpen: false,
    eventsAbort: null,
    eventsRunning: false,
  };

  function safeGet(storage, key) {
    try {
      return storage.getItem(key) || "";
    } catch (_) {
      return "";
    }
  }

  function safeSet(storage, key, val) {
    try {
      if (val) storage.setItem(key, val);
      else storage.removeItem(key);
    } catch (_) {}
  }

  function getToken() {
    return safeGet(sessionStorage, STORAGE_TOKEN) || safeGet(localStorage, STORAGE_TOKEN) || "";
  }

  function setToken(token, remember) {
    const clean = (token || "").trim();
    if (remember) {
      safeSet(localStorage, STORAGE_TOKEN, clean);
      safeSet(sessionStorage, STORAGE_TOKEN, "");
    } else {
      safeSet(sessionStorage, STORAGE_TOKEN, clean);
      safeSet(localStorage, STORAGE_TOKEN, "");
    }
    window.AMAIL_API_TOKEN = clean;
  }

  function clearToken() {
    safeSet(localStorage, STORAGE_TOKEN, "");
    safeSet(sessionStorage, STORAGE_TOKEN, "");
    window.AMAIL_API_TOKEN = "";
  }

  function getIdentity() {
    return (
      safeGet(localStorage, "agent_mail_persona") ||
      safeGet(localStorage, STORAGE_IDENTITY) ||
      "human"
    );
  }

  function setIdentity(id) {
    const clean = (id || "").trim() || "human";
    safeSet(localStorage, STORAGE_IDENTITY, clean);
    safeSet(localStorage, "agent_mail_persona", clean);
    window.amServerSetPersona?.(clean);
  }

  function readSetKey(storeId, agent) {
    return `${STORAGE_READ_PREFIX}${storeId || "none"}:${agent || "human"}`;
  }

  function loadReadSet(storeId, agent) {
    try {
      const raw = localStorage.getItem(readSetKey(storeId, agent));
      const arr = raw ? JSON.parse(raw) : [];
      return new Set(Array.isArray(arr) ? arr : []);
    } catch (_) {
      return new Set();
    }
  }

  function saveReadSet(storeId, agent, set) {
    try {
      const arr = Array.from(set).slice(-2000);
      localStorage.setItem(readSetKey(storeId, agent), JSON.stringify(arr));
    } catch (_) {}
  }

  function isSystemMessage(msg) {
    const refs = Array.isArray(msg?.refs) ? msg.refs : [];
    if (refs.includes(SYSTEM_CONTROL_REF)) return true;
    const subj = String(msg?.subject || "");
    return subj.startsWith(SYSTEM_INVITE_PREFIX);
  }

  function needsReply(msg, agent) {
    if (!msg || isSystemMessage(msg)) return false;
    if (msg.acked || msg.archived) return false;
    const from = msg.from || msg.from_agent || "";
    if (agent && from === agent) return false;
    const type = String(msg.type || msg.msg_type || "note");
    const prio = String(msg.priority || "normal").toLowerCase();
    return Boolean(
      msg.expects_reply || REPLY_REQUIRED_TYPES.has(type) || ATTENTION_PRIORITIES.has(prio)
    );
  }

  function enrichMessage(msg, readSet, agent) {
    const id = msg.id || "";
    const from = msg.from || msg.from_agent || "";
    const serverRead = msg.read === true;
    const isRead = isSystemMessage(msg) || (agent && from === agent) || serverRead || readSet.has(id);
    const isAcked = Boolean(msg.acked);
    const isArchived = Boolean(msg.archived);
    return {
      ...msg,
      from_agent: from,
      msg_type: msg.type || msg.msg_type || "note",
      store_id: "internal",
      is_read: isRead,
      is_acked: isAcked,
      is_archived: isArchived,
      needs_reply: needsReply(msg, agent),
    };
  }

  async function v1Fetch(path, options = {}) {
    const headers = { Accept: "application/json", ...(options.headers || {}) };
    const token = getToken();
    if (token && !headers.Authorization) {
      headers.Authorization = `Bearer ${token}`;
    }
    const opts = {
      method: options.method || "GET",
      headers,
      signal: options.signal,
    };
    if (options.body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(options.body);
    }
    const res = await fetch(path, opts);
    let data = null;
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) {
      data = await res.json();
    } else {
      const txt = await res.text();
      try {
        data = JSON.parse(txt);
      } catch (_) {
        data = { error: txt || res.statusText };
      }
    }
    if (res.status === 401) {
      stopEventStream();
      openAuthModal("凭据无效或已过期，请重新输入 Bearer Token。", false);
      const err = new Error("未认证，请输入有效 Bearer Token");
      err.status = 401;
      err.data = data;
      throw err;
    }
    if (!res.ok) {
      const err = new Error((data && (data.error || data.message)) || `HTTP ${res.status}`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  async function ensureHealth() {
    if (ctx.health) return ctx.health;
    const res = await fetch("/api/v1/health", { headers: { Accept: "application/json" } });
    if (res.ok) {
      ctx.health = await res.json();
      ctx.authRequired = Boolean(ctx.health.auth_required);
    } else {
      ctx.health = { ok: true, version: "", auth_required: false };
    }
    return ctx.health;
  }

  function renderMailboxSwitcher() {
    const slot = document.getElementById("mailbox-switch");
    if (!slot) return;
    if (ctx.authRequired && !getToken()) {
      slot.replaceChildren();
      return;
    }

    let sel = document.getElementById("server-mailbox-select");
    if (!sel) {
      sel = document.createElement("select");
      sel.id = "server-mailbox-select";
      sel.className = "mb-pick";
      sel.setAttribute("aria-label", "选择或新建远端邮箱");
      sel.addEventListener("change", () => {
        const next = sel.value;
        if (next === "__create__") {
          sel.value = ctx.activeMailbox || "";
          openCreateMailboxModal();
          return;
        }
        if (!next || next === ctx.activeMailbox) return;
        ctx.activeMailbox = next;
        safeSet(localStorage, STORAGE_MAILBOX, next);
        ctx.lastRevision = "0";
        restartEventStream();
        window.amServerReload?.({ resetSelection: true });
      });
    }

    const sig = ctx.mailboxes.map((m) => `${m.id}:${m.alias || m.id}`).join("|") + "|__create__";
    if (sel.dataset.sig !== sig) {
      const opts = [];
      if (!ctx.mailboxes.length) {
        const emptyOpt = new Option("暂无远端邮箱", "");
        emptyOpt.disabled = true;
        opts.push(emptyOpt);
      } else {
        for (const m of ctx.mailboxes) {
          opts.push(new Option(`远端 · ${m.alias || m.id}`, m.id));
        }
      }
      opts.push(new Option("＋ 新建远端邮箱…", "__create__"));
      sel.replaceChildren(...opts);
      sel.dataset.sig = sig;
    }
    sel.value = ctx.activeMailbox || "";

    let newBtn = document.getElementById("btn-server-empty-new-mb");
    if (!ctx.mailboxes.length) {
      if (!newBtn) {
        newBtn = document.createElement("button");
        newBtn.id = "btn-server-empty-new-mb";
        newBtn.type = "button";
        newBtn.className = "btn btn-primary btn-xs";
        newBtn.textContent = "+ 新建邮箱";
        newBtn.addEventListener("click", () => openCreateMailboxModal());
      }
      slot.replaceChildren(sel, newBtn);
    } else {
      if (newBtn) newBtn.remove();
      if (!sel.isConnected) slot.replaceChildren(sel);
    }
  }

  async function refreshMailboxes() {
    await ensureHealth();
    if (ctx.authRequired && !getToken()) {
      openAuthModal("", false);
      return [];
    }
    const agent = getIdentity();
    const data = await v1Fetch(`/api/v1/mailboxes?agent=${encodeURIComponent(agent)}`);
    ctx.mailboxes = Array.isArray(data.mailboxes) ? data.mailboxes : [];
    if (data.revision) ctx.lastRevision = String(data.revision);
    if (!ctx.mailboxes.some((m) => m.id === ctx.activeMailbox)) {
      ctx.activeMailbox = ctx.mailboxes[0]?.id || "";
      safeSet(localStorage, STORAGE_MAILBOX, ctx.activeMailbox);
    }
    renderMailboxSwitcher();
    if (ctx.activeMailbox && !ctx.eventsRunning) {
      startEventStream();
    }
    return ctx.mailboxes;
  }

  function stopEventStream() {
    ctx.eventsRunning = false;
    if (ctx.eventsAbort) {
      try {
        ctx.eventsAbort.abort();
      } catch (_) {}
      ctx.eventsAbort = null;
    }
  }

  function restartEventStream() {
    stopEventStream();
    if (ctx.activeMailbox) startEventStream();
  }

  async function startEventStream() {
    if (ctx.eventsRunning || !ctx.activeMailbox) return;
    if (ctx.authRequired && !getToken()) return;
    ctx.eventsRunning = true;
    let since = ctx.lastRevision || "0";
    while (ctx.eventsRunning && ctx.activeMailbox) {
      if (document.hidden) {
        await new Promise((r) => setTimeout(r, 1500));
        continue;
      }
      const ctrl = new AbortController();
      ctx.eventsAbort = ctrl;
      try {
        const mbId = ctx.activeMailbox;
        const url = `/api/v1/events?mailbox=${encodeURIComponent(mbId)}&since=${encodeURIComponent(since)}&wait=25`;
        const ev = await v1Fetch(url, { signal: ctrl.signal });
        if (!ctx.eventsRunning || mbId !== ctx.activeMailbox) break;
        const nextRev = String(ev.revision || ev.head || since);
        if (ev.changed || nextRev !== since) {
          since = nextRev;
          ctx.lastRevision = nextRev;
          window.amServerReload?.({ resetSelection: false });
        }
      } catch (err) {
        if (!ctx.eventsRunning || err?.name === "AbortError" || err?.status === 401) break;
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
    ctx.eventsRunning = false;
  }

  // --------------------------------------------------------------------------
  // Modals: Auth, Create Mailbox (POST /api/v1/mailboxes), Profile Editor
  // --------------------------------------------------------------------------
  function ensureAuthModal() {
    let modal = document.getElementById("modal-server-auth");
    if (modal) return modal;

    modal = document.createElement("div");
    modal.id = "modal-server-auth";
    modal.className = "modal-overlay";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", "server-auth-title");
    modal.hidden = true;
    modal.innerHTML = `
      <div class="modal-card modal-sm">
        <div class="modal-header">
          <h2 id="server-auth-title">连接 AgentMail 服务端</h2>
          <button id="server-auth-close" class="icon-btn modal-close" type="button" aria-label="关闭">&times;</button>
        </div>
        <form id="server-auth-form" class="modal-body">
          <div id="server-auth-error" class="server-auth-error" role="alert" hidden></div>
          <div class="form-row" id="server-auth-token-row">
            <label class="form-label" for="server-auth-token">Bearer Token</label>
            <input id="server-auth-token" type="password" class="input mono" autocomplete="off" placeholder="输入服务端 Bearer Token">
          </div>
          <div class="form-row">
            <label class="form-label" for="server-auth-identity">当前身份</label>
            <input id="server-auth-identity" type="text" class="input mono" autocomplete="off" placeholder="例如 human 或 human@alice">
          </div>
          <div class="form-row">
            <label class="checkbox-inline">
              <input id="server-auth-remember" type="checkbox" checked>
              <span>记住登录凭据（取消则仅本次会话有效）</span>
            </label>
          </div>
          <div class="modal-footer">
            <button id="server-auth-logout" type="button" class="btn btn-subtle" hidden>退出登录</button>
            <button id="server-auth-submit" type="submit" class="btn btn-primary">连接</button>
          </div>
        </form>
      </div>
    `;
    document.body.appendChild(modal);

    const closeBtn = modal.querySelector("#server-auth-close");
    const form = modal.querySelector("#server-auth-form");
    const logoutBtn = modal.querySelector("#server-auth-logout");

    closeBtn.addEventListener("click", () => {
      if (!ctx.authRequired || getToken()) closeAuthModal();
    });

    logoutBtn.addEventListener("click", () => {
      stopEventStream();
      clearToken();
      openAuthModal("已清除本地凭据，请重新输入 Bearer Token。", !ctx.authRequired);
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const tokenInput = modal.querySelector("#server-auth-token");
      const idInput = modal.querySelector("#server-auth-identity");
      const rememberInput = modal.querySelector("#server-auth-remember");
      const errBox = modal.querySelector("#server-auth-error");
      const submitBtn = modal.querySelector("#server-auth-submit");

      const token = tokenInput.value.trim();
      const identity = idInput.value.trim() || "human";
      if (ctx.authRequired && !token) {
        errBox.textContent = "请输入 Bearer Token。";
        errBox.hidden = false;
        tokenInput.focus();
        return;
      }

      errBox.hidden = true;
      submitBtn.disabled = true;
      submitBtn.textContent = "验证中…";
      setToken(token, rememberInput.checked);
      setIdentity(identity);

      try {
        await refreshMailboxes();
        closeAuthModal();
        await window.amServerReload?.({ resetSelection: true });
      } catch (err) {
        errBox.textContent =
          err?.status === 401
            ? "Bearer Token 无效，请核对后重试。"
            : `连接失败：${err?.message || "未知错误"}`;
        errBox.hidden = false;
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = "连接";
      }
    });

    return modal;
  }

  function openAuthModal(message = "", allowClose = true) {
    const modal = ensureAuthModal();
    const errBox = modal.querySelector("#server-auth-error");
    const tokenInput = modal.querySelector("#server-auth-token");
    const tokenRow = modal.querySelector("#server-auth-token-row");
    const idInput = modal.querySelector("#server-auth-identity");
    const rememberInput = modal.querySelector("#server-auth-remember");
    const closeBtn = modal.querySelector("#server-auth-close");
    const logoutBtn = modal.querySelector("#server-auth-logout");

    const curToken = getToken();
    tokenInput.value = curToken;
    tokenInput.required = ctx.authRequired;
    tokenRow.hidden = !ctx.authRequired && !curToken;
    idInput.value = getIdentity();
    rememberInput.checked = !safeGet(sessionStorage, STORAGE_TOKEN);
    closeBtn.hidden = !allowClose && ctx.authRequired && !curToken;
    logoutBtn.hidden = !curToken;

    if (message) {
      errBox.textContent = message;
      errBox.hidden = false;
    } else {
      errBox.hidden = true;
    }
    modal.hidden = false;
    ctx.authModalOpen = true;
    (ctx.authRequired && !curToken ? tokenInput : idInput).focus();
  }

  function closeAuthModal() {
    const modal = document.getElementById("modal-server-auth");
    if (modal) modal.hidden = true;
    ctx.authModalOpen = false;
  }

  function ensureCreateMailboxModal() {
    let modal = document.getElementById("modal-server-create-mailbox");
    if (modal) return modal;

    modal = document.createElement("div");
    modal.id = "modal-server-create-mailbox";
    modal.className = "modal-overlay";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", "server-create-mb-title");
    modal.hidden = true;
    modal.innerHTML = `
      <div class="modal-card modal-sm">
        <div class="modal-header">
          <h2 id="server-create-mb-title">新建远端邮箱</h2>
          <button id="server-create-mb-close" class="icon-btn modal-close" type="button" aria-label="关闭">&times;</button>
        </div>
        <form id="server-create-mb-form" class="modal-body">
          <div id="server-create-mb-error" class="server-auth-error" role="alert" hidden></div>
          <div class="form-row">
            <label class="form-label" for="server-mb-alias">邮箱别名 <span class="required">*</span></label>
            <input id="server-mb-alias" type="text" class="input mono" required maxlength="40" pattern="[a-zA-Z][a-zA-Z0-9_-]{0,39}" autocomplete="off" placeholder="例如 team-exp 或 core-rtl">
          </div>
          <div class="form-row">
            <label class="form-label" for="server-mb-desc">说明（可选）</label>
            <input id="server-mb-desc" type="text" class="input" maxlength="200" autocomplete="off" placeholder="团队职责或用途说明">
          </div>
          <div class="form-row">
            <label class="form-label" for="server-mb-store-id">指定 Store ID（可选，留空自动生成 ULID）</label>
            <input id="server-mb-store-id" type="text" class="input mono" maxlength="26" autocomplete="off" placeholder="26 位大写 ULID（一般留空）">
          </div>
          <div class="modal-footer">
            <button id="server-create-mb-cancel" type="button" class="btn btn-subtle">取消</button>
            <button id="server-create-mb-submit" type="submit" class="btn btn-primary">创建并切换</button>
          </div>
        </form>
      </div>
    `;
    document.body.appendChild(modal);

    const close = () => { modal.hidden = true; };
    modal.querySelector("#server-create-mb-close").addEventListener("click", close);
    modal.querySelector("#server-create-mb-cancel").addEventListener("click", close);

    modal.querySelector("#server-create-mb-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const aliasInput = modal.querySelector("#server-mb-alias");
      const descInput = modal.querySelector("#server-mb-desc");
      const storeInput = modal.querySelector("#server-mb-store-id");
      const errBox = modal.querySelector("#server-create-mb-error");
      const submitBtn = modal.querySelector("#server-create-mb-submit");

      const alias = aliasInput.value.trim().toLowerCase();
      const description = descInput.value.trim();
      const storeId = storeInput.value.trim().toUpperCase();

      errBox.hidden = true;
      submitBtn.disabled = true;
      submitBtn.textContent = "创建中…";
      try {
        const body = { alias, kind: "team" };
        if (description) body.description = description;
        if (storeId) body.store_id = storeId;
        const created = await v1Fetch("/api/v1/mailboxes", { method: "POST", body });
        const newId = created?.mailbox?.store_id || created?.mailbox?.id || "";
        if (newId) {
          ctx.activeMailbox = newId;
          safeSet(localStorage, STORAGE_MAILBOX, newId);
        }
        ctx.lastRevision = "0";
        await refreshMailboxes();
        restartEventStream();
        close();
        aliasInput.value = "";
        descInput.value = "";
        storeInput.value = "";
        await window.amServerReload?.({ resetSelection: true });
      } catch (err) {
        errBox.textContent = `创建失败：${err?.message || "未知错误"}`;
        errBox.hidden = false;
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = "创建并切换";
      }
    });
    return modal;
  }

  function openCreateMailboxModal() {
    const modal = ensureCreateMailboxModal();
    modal.querySelector("#server-create-mb-error").hidden = true;
    modal.hidden = false;
    modal.querySelector("#server-mb-alias").focus();
  }

  function ensureProfileModal() {
    let modal = document.getElementById("modal-server-profile");
    if (modal) return modal;

    modal = document.createElement("div");
    modal.id = "modal-server-profile";
    modal.className = "modal-overlay";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-labelledby", "server-profile-title");
    modal.hidden = true;
    modal.innerHTML = `
      <div class="modal-card modal-sm">
        <div class="modal-header">
          <h2 id="server-profile-title">编辑个人名片</h2>
          <button id="server-profile-close" class="icon-btn modal-close" type="button" aria-label="关闭">&times;</button>
        </div>
        <form id="server-profile-form" class="modal-body">
          <div id="server-profile-error" class="server-auth-error" role="alert" hidden></div>
          <div class="form-row">
            <label class="form-label" for="server-profile-agent">当前身份</label>
            <input id="server-profile-agent" type="text" class="input mono" readonly>
          </div>
          <div class="form-row">
            <label class="form-label" for="server-profile-name">显示名称（团队可见）</label>
            <input id="server-profile-name" type="text" class="input" maxlength="60" autocomplete="off" placeholder="例如 张宇驰（可留空）">
          </div>
          <div class="form-row">
            <label class="form-label" for="server-profile-bio">个人简介 / 职责（团队可见）</label>
            <input id="server-profile-bio" type="text" class="input" maxlength="200" autocomplete="off" placeholder="例如 Core DE / RTL（可留空）">
          </div>
          <div class="modal-footer">
            <button id="server-profile-cancel" type="button" class="btn btn-subtle">取消</button>
            <button id="server-profile-submit" type="submit" class="btn btn-primary">保存名片</button>
          </div>
        </form>
      </div>
    `;
    document.body.appendChild(modal);

    const close = () => { modal.hidden = true; };
    modal.querySelector("#server-profile-close").addEventListener("click", close);
    modal.querySelector("#server-profile-cancel").addEventListener("click", close);

    modal.querySelector("#server-profile-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!ctx.activeMailbox) return;
      const errBox = modal.querySelector("#server-profile-error");
      const nameInput = modal.querySelector("#server-profile-name");
      const bioInput = modal.querySelector("#server-profile-bio");
      const submitBtn = modal.querySelector("#server-profile-submit");

      errBox.hidden = true;
      submitBtn.disabled = true;
      submitBtn.textContent = "保存中…";
      try {
        await v1Fetch(`/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/profile`, {
          method: "PUT",
          body: {
            agent: getIdentity(),
            display_name: nameInput.value.trim(),
            bio: bioInput.value.trim(),
          },
        });
        close();
        await window.amServerReload?.({ resetSelection: false });
      } catch (err) {
        errBox.textContent = `保存失败：${err?.message || "未知错误"}`;
        errBox.hidden = false;
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = "保存名片";
      }
    });
    return modal;
  }

  async function openProfileModal() {
    if (!ctx.activeMailbox) {
      openCreateMailboxModal();
      return;
    }
    const modal = ensureProfileModal();
    const errBox = modal.querySelector("#server-profile-error");
    const agentInput = modal.querySelector("#server-profile-agent");
    const nameInput = modal.querySelector("#server-profile-name");
    const bioInput = modal.querySelector("#server-profile-bio");
    const identity = getIdentity();

    errBox.hidden = true;
    agentInput.value = identity;
    nameInput.value = "";
    bioInput.value = "";
    modal.hidden = false;
    nameInput.focus();

    try {
      const data = await v1Fetch(
        `/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/profile?agent=${encodeURIComponent(identity)}`
      );
      nameInput.value = data.display_name || "";
      bioInput.value = data.bio || "";
    } catch (err) {
      errBox.textContent = `读取名片失败：${err?.message || "未知错误"}`;
      errBox.hidden = false;
    }
  }

  function injectServerMenuActions() {
    const popover = document.getElementById("more-menu-popover");
    if (!popover || document.getElementById("btn-server-auth")) return;
    const footer = popover.querySelector(".more-menu-footer");
    const group = document.createElement("div");
    group.className = "more-menu-group";
    group.innerHTML = `
      <div class="more-menu-heading">服务端与名片</div>
      <button id="btn-server-new-mailbox" class="more-menu-item" role="menuitem" type="button">
        <span>新建远端邮箱</span>
      </button>
      <button id="btn-server-profile" class="more-menu-item" role="menuitem" type="button">
        <span>编辑个人名片</span>
      </button>
      <button id="btn-server-contacts" class="more-menu-item" role="menuitem" type="button">
        <span>通讯录与备注</span>
      </button>
      <button id="btn-server-auth" class="more-menu-item" role="menuitem" type="button">
        <span>切换凭据 / 身份</span>
      </button>
      <button id="btn-server-logout" class="more-menu-item" role="menuitem" type="button">
        <span>退出登录</span>
      </button>
    `;
    if (footer) popover.insertBefore(group, footer);
    else popover.appendChild(group);

    group.querySelector("#btn-server-new-mailbox").addEventListener("click", () => {
      popover.hidden = true;
      openCreateMailboxModal();
    });
    group.querySelector("#btn-server-profile").addEventListener("click", () => {
      popover.hidden = true;
      openProfileModal();
    });
    group.querySelector("#btn-server-contacts").addEventListener("click", () => {
      popover.hidden = true;
      document.querySelector('[data-nav="peers"]')?.click();
    });
    group.querySelector("#btn-server-auth").addEventListener("click", () => {
      popover.hidden = true;
      openAuthModal("", true);
    });
    group.querySelector("#btn-server-logout").addEventListener("click", () => {
      popover.hidden = true;
      stopEventStream();
      clearToken();
      openAuthModal("已退出登录，请重新输入凭据。", !ctx.authRequired);
    });
  }

  // --------------------------------------------------------------------------
  // Unified API Bridge: /api/* -> /api/v1/*
  // --------------------------------------------------------------------------
  async function handleServerApiRequest(rawPath, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const url = new URL(rawPath, location.origin);
    const pathname = url.pathname;
    const params = url.searchParams;

    // 1. /api/mailboxes (GET list + POST channels / contact-note / thread)
    if (pathname === "/api/mailboxes" && method === "GET") {
      try {
        await refreshMailboxes();
      } catch (err) {
        if (err?.status !== 401) throw err;
      }
      return {
        boxes: [],
        can_mount: false,
        internal_contact_notes: ctx.contactNotes,
        invite_alerts: [],
        internal_reviews: null,
        internal_history: [],
        room_unread: 0,
      };
    }

    if (pathname === "/api/mailboxes" && method === "POST") {
      const b = options.body || {};
      const action = b.action || "";
      if (!ctx.activeMailbox) {
        await refreshMailboxes();
      }
      if (!ctx.activeMailbox) {
        if (action === "channels") return { mailbox: "", channels: [] };
        if (action === "channel-threads") return { mailbox: "", channel: b.channel || "all", threads: [], count: 0 };
        throw new Error("当前尚无远端邮箱，请先新建远端邮箱");
      }
      const mbEnc = encodeURIComponent(ctx.activeMailbox);
      if (action === "contact-note") {
        const addr = String(b.address || "").trim();
        if (!addr) throw new Error("缺少联系人地址");
        const res = await v1Fetch(
          `/api/v1/mailboxes/${mbEnc}/contacts/${encodeURIComponent(addr)}/note`,
          {
            method: "PUT",
            body: {
              agent: getIdentity(),
              alias: b.alias || "",
              note: b.note || "",
            },
          }
        );
        if (res.deleted) delete ctx.contactNotes[addr];
        else ctx.contactNotes[addr] = { alias: res.alias || "", note: res.note || "" };
        return res;
      }
      if (action === "channels") {
        return v1Fetch(`/api/v1/mailboxes/${mbEnc}/channels`);
      }
      if (action === "create-channel") {
        return v1Fetch(`/api/v1/mailboxes/${mbEnc}/channels`, {
          method: "POST",
          body: {
            name: b.name || "",
            description: b.description || "",
            created_by: getIdentity(),
          },
        });
      }
      if (action === "channel-threads") {
        const chSlug = encodeURIComponent(b.channel || "all");
        return v1Fetch(`/api/v1/mailboxes/${mbEnc}/channels/${chSlug}/threads`);
      }
      if (action === "thread") {
        return v1Fetch(
          `/api/v1/mailboxes/${mbEnc}/threads/${encodeURIComponent(b.thread_id || "")}?agent=${encodeURIComponent(getIdentity())}`
        );
      }
      return {};
    }

    // 2. /api/overview -> health + remote mailbox counts
    if (pathname === "/api/overview" && method === "GET") {
      const health = await ensureHealth();
      const agent = params.get("agent") || getIdentity();
      if (ctx.authRequired && !getToken()) {
        openAuthModal("", false);
        return {
          version: health.version || "",
          default_agent: agent,
          node: location.host || "remote",
          home: "",
          git: { is_repo: false, branch: null, commit: null, dirty: false, remote: null },
          counts: { attention: 0, unread: 0, total_messages: 0, active_plans: 0, active_claims: 0 },
          claim_conflicts: [],
        };
      }
      if (!ctx.activeMailbox) {
        await refreshMailboxes();
      }
      let unread = 0;
      let attention = 0;
      let totalMessages = 0;
      if (ctx.activeMailbox) {
        const res = await v1Fetch(
          `/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/messages?agent=${encodeURIComponent(agent)}&view=all&limit=0`
        );
        const readSet = loadReadSet(ctx.activeMailbox, agent);
        for (const m of res.messages || []) {
          if (isSystemMessage(m)) continue;
          totalMessages += 1;
          const enriched = enrichMessage(m, readSet, agent);
          if (enriched.is_archived) continue;
          if (!enriched.is_read) unread += 1;
          if (enriched.needs_reply) attention += 1;
        }
      }
      const activeBox = ctx.mailboxes.find((b) => b.id === ctx.activeMailbox);
      return {
        version: health.version || "",
        default_agent: agent,
        node: location.host || "remote",
        home: activeBox ? activeBox.alias || activeBox.id : "",
        git: { is_repo: false, branch: null, commit: null, dirty: false, remote: null },
        counts: {
          attention,
          unread,
          total_messages: totalMessages,
          active_plans: 0,
          active_claims: 0,
        },
        claim_conflicts: [],
      };
    }

    // 3. /api/messages (GET list)
    if (pathname === "/api/messages" && method === "GET") {
      if ((ctx.authRequired && !getToken()) || !ctx.activeMailbox) {
        return {
          messages: [],
          total: 0,
          agent: params.get("agent") || getIdentity(),
          view: params.get("view") || "all",
          system_notice_count: 0,
          system_notices: [],
        };
      }
      const agent = params.get("agent") || getIdentity();
      const view = params.get("view") || "all";
      const q = params.get("q") || "";
      const filterType = params.get("type") || "";
      const unreadOnly = params.get("unread") === "true";
      const includeSystem = params.get("include_system") === "1" || params.get("include_system") === "true";
      const limit = params.get("limit") || "100";

      const sp = new URLSearchParams();
      if (agent) sp.set("agent", agent);
      if (view) sp.set("view", view);
      if (q) sp.set("q", q);
      sp.set("limit", filterType || unreadOnly ? "0" : limit);

      const data = await v1Fetch(
        `/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/messages?${sp.toString()}`
      );
      if (data.revision) ctx.lastRevision = String(data.revision);
      const readSet = loadReadSet(ctx.activeMailbox, agent);
      const rawMsgs = Array.isArray(data.messages) ? data.messages : [];
      const systemNotices = [];
      const filtered = [];

      for (const m of rawMsgs) {
        const enriched = enrichMessage(m, readSet, agent);
        if (!includeSystem && isSystemMessage(m)) {
          if (view === "inbox" || view === "all") {
            systemNotices.push(enriched);
          }
          continue;
        }
        if (view !== "archived" && enriched.is_archived) continue;
        if (filterType && enriched.msg_type !== filterType) continue;
        if (unreadOnly && enriched.is_read) continue;
        filtered.push(enriched);
      }
      const maxLim = Number(limit);
      const out = maxLim > 0 ? filtered.slice(0, maxLim) : filtered;
      return {
        messages: out,
        total: filtered.length,
        agent,
        view,
        system_notice_count: systemNotices.length,
        system_notices: systemNotices,
      };
    }

    // 4. /api/threads/<tid>
    const threadMatch = pathname.match(/^\/api\/threads\/([^/]+)$/);
    if (threadMatch && method === "GET") {
      if (!ctx.activeMailbox) return { thread_id: decodeURIComponent(threadMatch[1]), messages: [] };
      const tid = decodeURIComponent(threadMatch[1]);
      const agent = params.get("agent") || getIdentity();
      const markRead = params.get("mark_read") === "true";
      const qs = new URLSearchParams({ agent });
      if (markRead) qs.set("mark_read", "true");
      const data = await v1Fetch(
        `/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/threads/${encodeURIComponent(tid)}?${qs.toString()}`
      );
      const readSet = loadReadSet(ctx.activeMailbox, agent);
      if (markRead) {
        for (const m of data.messages || []) {
          if (m.id) readSet.add(m.id);
        }
        saveReadSet(ctx.activeMailbox, agent, readSet);
      }
      return {
        thread_id: data.thread_id || tid,
        channel: data.channel || null,
        messages: (data.messages || []).map((m) => enrichMessage(m, readSet, agent)),
      };
    }

    // 5. /api/messages/<msgId> fallback
    const singleMatch = pathname.match(/^\/api\/messages\/([^/]+)$/);
    if (singleMatch && method === "GET") {
      if (!ctx.activeMailbox) throw Object.assign(new Error("Not found"), { status: 404 });
      const msgId = decodeURIComponent(singleMatch[1]);
      const agent = params.get("agent") || getIdentity();
      const data = await v1Fetch(
        `/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/threads/${encodeURIComponent(msgId)}?agent=${encodeURIComponent(agent)}`
      );
      const readSet = loadReadSet(ctx.activeMailbox, agent);
      const found = (data.messages || []).find((m) => m.id === msgId) || (data.messages || [])[0];
      if (!found) throw Object.assign(new Error("Not found"), { status: 404 });
      return { message: enrichMessage(found, readSet, agent) };
    }

    // 6. /api/messages (POST send / reply / channel topic)
    if (pathname === "/api/messages" && method === "POST") {
      if (!ctx.activeMailbox) {
        throw new Error("当前尚无远端邮箱，请先新建远端邮箱");
      }
      const b = options.body || {};
      const payload = {
        from_agent: b.from_agent || getIdentity(),
        cc: b.cc || [],
        subject: b.subject || "",
        body: b.body || "",
        type: b.msg_type || b.type || "note",
        priority: b.priority || "normal",
        expects_reply: b.expects_reply,
        refs: b.refs || [],
      };
      if (b.to !== undefined) payload.to = b.to;
      if (b.channel) payload.channel = b.channel;
      if (b.thread_id) payload.thread_id = b.thread_id;
      if (b.reply_to) payload.reply_to = b.reply_to;
      const res = await v1Fetch(
        `/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/messages`,
        { method: "POST", body: payload }
      );
      if (res.head) ctx.lastRevision = String(res.head);
      return { message: res.message, id: res.message?.id };
    }

    // 7. /api/messages/state -> server SQLite read_cursors + local optimistic set
    if (pathname === "/api/messages/state" && method === "POST") {
      const b = options.body || {};
      const agent = b.agent || getIdentity();
      if (!ctx.activeMailbox) return { ok: true, updated: 0 };
      const mbEnc = encodeURIComponent(ctx.activeMailbox);
      const readSet = loadReadSet(ctx.activeMailbox, agent);

      if (b.action === "mark_all_read" || b.action === "mark-all-read") {
        const res = await v1Fetch(`/api/v1/mailboxes/${mbEnc}/mark-all-read`, {
          method: "POST",
          body: { agent },
        });
        for (const id of res.updated_ids || []) {
          readSet.add(id);
        }
        saveReadSet(ctx.activeMailbox, agent, readSet);
        return { ok: true, updated: Number(res.updated || 0), updated_ids: res.updated_ids || [] };
      }

      const ids = Array.isArray(b.msg_ids) ? b.msg_ids : [];
      let stateAction = "read";
      if (b.archive === true) stateAction = "archive";
      else if (b.archive === false && "archive" in b) stateAction = "unarchive";
      else if (b.ack === true) stateAction = "ack";
      else if (b.read === false) stateAction = "unread";

      let updated = 0;
      for (const id of ids) {
        await v1Fetch(`/api/v1/mailboxes/${mbEnc}/messages/${encodeURIComponent(id)}/state`, {
          method: "POST",
          body: { agent, action: stateAction },
        });
        if (stateAction === "unread") readSet.delete(id);
        else readSet.add(id);
        updated += 1;
      }
      saveReadSet(ctx.activeMailbox, agent, readSet);
      return { ok: true, updated };
    }

    // 8. /api/peers -> /api/v1/mailboxes/<id>/contacts?agent=...
    if (pathname === "/api/peers" && method === "GET") {
      if ((ctx.authRequired && !getToken()) || !ctx.activeMailbox) {
        return { peers: [] };
      }
      const agent = params.get("agent") || getIdentity();
      const data = await v1Fetch(
        `/api/v1/mailboxes/${encodeURIComponent(ctx.activeMailbox)}/contacts?agent=${encodeURIComponent(agent)}`
      );
      const notes = data.contact_notes ? { ...data.contact_notes } : {};
      const peers = (data.contacts || []).map((c) => {
        const addr = c.address || c.agent_id || "";
        let displayName = c.display_name || "";
        if (displayName && addr.includes("@")) {
          const role = addr.split("@")[0];
          if (role && role !== "human") {
            displayName = `${role} · ${displayName}`;
          }
        }
        if (c.local_alias || c.local_note) {
          notes[addr] = { alias: c.local_alias || "", note: c.local_note || "" };
        }
        return {
          agent_id: addr,
          node: "remote",
          role: c.type || c.role || c.source || "",
          capabilities: Array.isArray(c.capabilities) ? c.capabilities : [],
          repos: [],
          note: c.bio || "",
          display_name: displayName,
          local_alias: c.local_alias || "",
          local_note: c.local_note || "",
        };
      });
      ctx.contactNotes = notes;
      return { peers };
    }

    // 9. /api/mail-revision -> /api/v1/events (non-blocking check)
    if (pathname === "/api/mail-revision" && method === "GET") {
      if ((ctx.authRequired && !getToken()) || !ctx.activeMailbox) {
        return { revision: ctx.lastRevision || "" };
      }
      const ev = await v1Fetch(
        `/api/v1/events?mailbox=${encodeURIComponent(ctx.activeMailbox)}&since=${encodeURIComponent(ctx.lastRevision || "0")}&wait=0`
      );
      const rev = String(ev.revision || ev.head || ctx.lastRevision || "");
      ctx.lastRevision = rev;
      return { revision: rev };
    }

    // 10. Local-only endpoints -> clean empty stubs (zero 404s)
    if (pathname === "/api/plans") return { plans: [] };
    if (pathname === "/api/claims") return { claims: [], conflicts: [] };
    if (pathname === "/api/policy") return { content: "", path: "", scope: "" };
    if (pathname === "/api/sync") {
      await refreshMailboxes();
      return { ok: true };
    }

    return {};
  }

  window.amServerApiRequest = handleServerApiRequest;

  document.addEventListener("DOMContentLoaded", () => {
    document.title = "Amail · AgentMail Server";
    injectServerMenuActions();
    ensureAuthModal();
    ensureCreateMailboxModal();
    ensureProfileModal();
    const personaSelect = document.getElementById("persona-select");
    if (personaSelect) {
      personaSelect.addEventListener("change", () => {
        if (personaSelect.value && personaSelect.value !== "__custom__") {
          safeSet(localStorage, STORAGE_IDENTITY, personaSelect.value);
        }
      });
    }
  });
})();
