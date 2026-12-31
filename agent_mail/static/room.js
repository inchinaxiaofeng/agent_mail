(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const room = $("room");
  const toolbar = $("room-toolbar");
  const reposBar = $("room-repos");
  const kindTabs = $("room-kind-tabs");
  const statusFilter = $("room-status-filter");
  const refreshBtn = $("room-refresh");
  const openForm = $("room-open");
  const urlInput = $("room-url");
  const detailBar = $("room-detail-bar");
  const statusEl = $("room-status");
  const feed = $("room-feed");
  const replyFooter = $("room-reply");
  const draftInput = $("room-body");
  const replyNote = $("room-reply-note");
  const copyBtn = $("room-copy");
  const sendBtn = $("room-send");
  const bridge = window.webkit?.messageHandlers?.agentMailFloat;

  const HEADERS = { "Content-Type": "application/json", "X-Amail": "room" };
  const drafts = new Map();
  const listCache = new Map(); // key `${repo}::${kind}` -> { items, next, synced_at, stale, can_comment }
  const lastSyncAt = new Map(); // repo -> ms
  const SYNC_COOLDOWN_MS = 25000;

  let repos = [];
  let selectedRepo = "";
  let selectedKind = "discussions";
  let selectedStatus = "all";
  let allItems = [];
  let listNext = null;
  let listSyncedAt = "";
  let listCanComment = true;
  let listScrollTop = 0;

  let viewMode = "list"; // "list" | "detail"
  let currentDetail = null;
  let sendingComment = false;

  let reposCtrl = null;
  let listCtrl = null;
  let detailCtrl = null;
  let syncCtrl = null;

  window.amRoomDraft = () => drafts.size > 0;

  function cacheKey(repo, kind) {
    return (repo || "") + "::" + (kind || "discussions");
  }

  function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null && text !== "") node.textContent = String(text);
    if (className) node.className = className;
    return node;
  }

  function btn(label, onClick, className) {
    const b = el("button", label, className);
    b.type = "button";
    b.onclick = onClick;
    return b;
  }

  function safeUrl(url) {
    const s = String(url || "").trim();
    return /^https?:\/\//i.test(s) ? s : "";
  }

  function extLink(label, url, className) {
    const href = safeUrl(url);
    if (!href) return el("span", label, className);
    const a = el("a", label, className);
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    if (bridge) {
      a.onclick = e => {
        e.preventDefault();
        e.stopPropagation();
        bridge.postMessage({ action: "roomLink", url: href });
      };
    } else {
      a.onclick = e => e.stopPropagation();
    }
    return a;
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    const diffSec = Math.floor((Date.now() - d.getTime()) / 1000);
    if (diffSec < 60 && diffSec >= -30) return "刚刚";
    if (diffSec >= 60 && diffSec < 3600) return Math.floor(diffSec / 60) + " 分钟前";
    if (diffSec >= 3600 && diffSec < 86400) return Math.floor(diffSec / 3600) + " 小时前";
    if (diffSec >= 86400 && diffSec < 86400 * 7) return Math.floor(diffSec / 86400) + " 天前";
    const pad = n => String(n).padStart(2, "0");
    const now = new Date();
    const md = pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
    return d.getFullYear() === now.getFullYear() ? md : d.getFullYear() + "-" + md;
  }

  function draftKey(detail) {
    if (!detail) return "";
    if (detail.repo && detail.kind && detail.number) {
      return detail.repo + "#" + detail.kind + "#" + detail.number;
    }
    return detail.url || "";
  }

  async function apiPost(path, payload, signal) {
    const res = await fetch(path, {
      method: "POST",
      headers: HEADERS,
      body: JSON.stringify(payload || {}),
      signal
    });
    let data = {};
    try {
      data = await res.json();
    } catch {
      if (!res.ok) throw new Error("服务响应异常（HTTP " + res.status + "）");
    }
    if (!res.ok) {
      throw new Error(data.error || data.detail || "请求失败（HTTP " + res.status + "）");
    }
    return data;
  }

  function errMessage(err) {
    if (err instanceof TypeError || err instanceof SyntaxError) {
      return "无法连接 amail，请检查本机服务。";
    }
    return err?.message || "操作失败，请重试。";
  }

  function getRepoObj(repoName) {
    return repos.find(r => r.repo === repoName) || null;
  }

  function syncGlobalBadge(count) {
    if (typeof count === "number" && Number.isFinite(count)) {
      window.amRoomUnread = Math.max(0, count);
      window.amUpdateRoomBadge?.(window.amRoomUnread);
    }
  }

  function recomputeUnreadFromRepos() {
    const total = repos.reduce((sum, r) => sum + Math.max(0, Number(r.unread || 0)), 0);
    syncGlobalBadge(total);
  }

  function makeBadge(membership) {
    const m = membership || {};
    const st = m.status || "discovered";
    const decidedBy = String(m.decided_by || "");
    if (st === "joined" && decidedBy.startsWith("router:")) {
      return el("span", "Router 已加入", "room-badge room-badge-router");
    }
    if (st === "joined") {
      return el("span", "已加入", "room-badge room-badge-joined");
    }
    if (st === "muted") {
      return el("span", "已忽略", "room-badge room-badge-muted");
    }
    return el("span", "待决策", "room-badge room-badge-discovered");
  }

  function adjustRepoCounts(repoName, oldStatus, newStatus) {
    if (!repoName || oldStatus === newStatus) return;
    const r = getRepoObj(repoName);
    if (!r) return;
    if (!r.counts) r.counts = { joined: 0, discovered: 0, muted: 0 };
    const keys = ["joined", "discovered", "muted"];
    if (keys.includes(oldStatus) && r.counts[oldStatus] > 0) {
      r.counts[oldStatus] -= 1;
    }
    if (keys.includes(newStatus)) {
      r.counts[newStatus] = (r.counts[newStatus] || 0) + 1;
    }
    renderRepos();
  }

  function syncToolbarState() {
    for (const b of kindTabs.querySelectorAll("button[data-kind]")) {
      b.setAttribute("aria-pressed", String(b.dataset.kind === selectedKind));
    }
    for (const b of statusFilter.querySelectorAll("button[data-status]")) {
      b.setAttribute("aria-pressed", String(b.dataset.status === selectedStatus));
    }
  }

  function renderRepos() {
    reposBar.replaceChildren();
    if (!repos.length) {
      reposBar.append(el("span", "暂无已挂载团队仓库，可在下方粘贴链接直达。", "room-repos-empty"));
      return;
    }
    for (const r of repos) {
      const unread = Math.max(0, Number(r.unread || 0));
      const joined = Number(r.counts?.joined || 0);
      const chip = el("button", "", unread > 0 ? "room-repo-chip has-unread" : "room-repo-chip");
      chip.type = "button";
      const active = r.repo === selectedRepo;
      chip.setAttribute("aria-pressed", String(active));
      const label = r.alias && r.alias !== r.repo ? r.alias + " · " + r.repo : r.repo;
      chip.append(el("span", label, "room-repo-name"));
      chip.append(el("span", String(unread), "room-repo-count"));
      chip.title = r.repo + "（未读 " + unread + " · 已加入 " + joined + "）";
      chip.onclick = () => {
        if (selectedRepo === r.repo && viewMode === "list") return;
        selectRepo(r.repo);
      };
      reposBar.append(chip);
    }
  }

  function filteredItems() {
    if (selectedStatus === "unread") {
      return allItems.filter(it => Boolean(it.unread));
    }
    if (selectedStatus === "all") {
      return allItems;
    }
    return allItems.filter(it => (it.membership?.status || "discovered") === selectedStatus);
  }

  function updateListStatusLine(syncing = false) {
    if (!selectedRepo) return;
    const kindLabel = selectedKind === "discussions" ? "Discussions" : "Issues";
    const visible = filteredItems().length;
    const freshText = listSyncedAt ? formatTime(listSyncedAt) + "同步" : "尚未同步";
    const parts = [
      selectedRepo,
      kindLabel,
      syncing ? "本地缓存 · 后台同步中…" : "本地缓存 · " + freshText,
      "显示 " + visible + " 条"
    ];
    if (listCanComment === false) parts.push("只读");
    statusEl.textContent = parts.join(" · ");
  }

  function selectRepo(repoName) {
    selectedRepo = repoName;
    const obj = getRepoObj(repoName);
    if (obj) {
      if (selectedKind === "discussions" && obj.can_read_discussions === false && obj.can_read_issues !== false) {
        selectedKind = "issues";
      } else if (selectedKind === "issues" && obj.can_read_issues === false && obj.can_read_discussions !== false) {
        selectedKind = "discussions";
      }
    }
    renderRepos();
    syncToolbarState();
    showListView(true);
  }

  async function loadRepos({ backgroundSync = true } = {}) {
    reposCtrl?.abort();
    const ctrl = reposCtrl = new AbortController();
    if (!repos.length) {
      statusEl.textContent = "正在加载团队仓库…";
    }
    try {
      const data = await apiPost("/api/room/repos", {}, ctrl.signal);
      if (reposCtrl !== ctrl) return;
      repos = Array.isArray(data.repos) ? data.repos : [];
      if (typeof data.room_unread === "number") syncGlobalBadge(data.room_unread);
      renderRepos();
      if (!repos.length) {
        selectedRepo = "";
        allItems = [];
        listNext = null;
        if (viewMode === "list") {
          feed.replaceChildren();
          statusEl.textContent = "当前没有已挂载的团队仓库，请粘贴 GitHub Discussion 或 Issue 链接直达。";
          urlInput.focus();
        }
        return;
      }
      if (!selectedRepo || !getRepoObj(selectedRepo)) {
        const first = repos[0];
        selectedRepo = first.repo;
        selectedKind = first.can_read_discussions === false && first.can_read_issues !== false
          ? "issues"
          : "discussions";
      }
      renderRepos();
      syncToolbarState();
      if (viewMode === "list") {
        await loadListCached({ backgroundSync });
      }
    } catch (err) {
      if (reposCtrl !== ctrl) return;
      statusEl.textContent = errMessage(err);
    } finally {
      if (reposCtrl === ctrl) reposCtrl = null;
    }
  }

  async function updateMembership(targetObj, nextStatus, triggerBtn) {
    const repo = targetObj.repo || selectedRepo;
    const kind = targetObj.kind || selectedKind;
    const number = targetObj.number;
    if (!repo || !kind || !number) return;

    const oldStatus = targetObj.membership?.status || "discovered";
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const data = await apiPost("/api/room/membership", {
        repo,
        kind,
        number,
        status: nextStatus,
        title: targetObj.title || "",
        url: targetObj.url || ""
      });
      const updated = data.membership || { status: nextStatus, decided_by: "human" };
      targetObj.membership = updated;
      if (nextStatus === "muted") targetObj.unread = false;

      const cached = allItems.find(
        it => it.number === number && (it.repo || selectedRepo) === repo && (it.kind || selectedKind) === kind
      );
      if (cached) {
        cached.membership = updated;
        if (nextStatus === "muted") cached.unread = false;
      }

      if (
        currentDetail &&
        currentDetail.repo === repo &&
        currentDetail.kind === kind &&
        currentDetail.number === number
      ) {
        currentDetail.membership = updated;
      }

      if (typeof data.room_unread === "number") syncGlobalBadge(data.room_unread);
      adjustRepoCounts(repo, oldStatus, updated.status || nextStatus);

      if (viewMode === "detail") {
        renderDetailBar();
      } else {
        renderList();
        updateListStatusLine(false);
      }
    } catch (err) {
      if (triggerBtn) triggerBtn.disabled = false;
      statusEl.textContent = "更新状态失败：" + errMessage(err);
    }
  }

  async function saveRoomSettings(targetObj, patch, triggerBtn) {
    const repo = targetObj.repo || selectedRepo;
    const kind = targetObj.kind || selectedKind;
    const number = targetObj.number;
    if (!repo || !kind || !number) return;
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const data = await apiPost("/api/room/settings", {
        repo,
        kind,
        number,
        ...patch
      });
      const updated = data.membership || targetObj.membership || {};
      targetObj.membership = updated;
      const cached = allItems.find(
        it => it.number === number && (it.repo || selectedRepo) === repo && (it.kind || selectedKind) === kind
      );
      if (cached) {
        cached.membership = updated;
        if (updated.notify_mode === "muted") cached.unread = false;
      }
      if (
        currentDetail &&
        currentDetail.repo === repo &&
        currentDetail.kind === kind &&
        currentDetail.number === number
      ) {
        currentDetail.membership = updated;
      }
      if (typeof data.room_unread === "number") syncGlobalBadge(data.room_unread);
      if (viewMode === "detail") {
        renderDetailBar();
        statusEl.textContent = "讨论室设置已保存";
      }
    } catch (err) {
      statusEl.textContent = "保存设置失败：" + errMessage(err);
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  function renderListItem(item) {
    const isUnread = Boolean(item.unread);
    const card = el("article", "", isUnread ? "room-item room-item-unread" : "room-item");
    const membership = item.membership || { status: "discovered" };
    const st = membership.status || "discovered";

    const head = el("div", "", "room-item-head");
    if (isUnread) {
      const dot = el("span", "", "room-unread-dot");
      dot.title = "未读动态";
      head.append(dot);
    }
    const titleBtn = btn("", () => openDetail({
      repo: selectedRepo,
      kind: selectedKind,
      number: item.number
    }), "room-item-title");
    titleBtn.append(
      el("span", "#" + item.number, "room-item-num"),
      el("span", item.title || "（无标题）", "room-item-title-text")
    );
    head.append(titleBtn, makeBadge(membership));

    const meta = el("div", "", "room-item-meta");
    const infoParts = [];
    if (item.author) infoParts.push(item.author);
    const ts = formatTime(item.updated);
    if (ts) infoParts.push(ts);
    const commentCount = Number(item.comments || 0);
    infoParts.push(commentCount + " 条评论");
    if (membership.assigned_sid) infoParts.push("已绑会话");
    if (membership.notify_mode === "muted") infoParts.push("已静音");
    meta.append(el("span", infoParts.join(" · "), "room-meta-text"));

    const actions = el("div", "", "room-item-actions");
    if (st === "joined") {
      const muteBtn = btn("退出 / 忽略", e => {
        e.stopPropagation();
        updateMembership(item, "muted", muteBtn);
      }, "room-act-btn room-act-muted");
      actions.append(muteBtn);
    } else {
      const joinBtn = btn("加入", e => {
        e.stopPropagation();
        updateMembership(item, "joined", joinBtn);
      }, "room-act-btn room-act-join");
      actions.append(joinBtn);
      if (st !== "muted") {
        const muteBtn = btn("忽略", e => {
          e.stopPropagation();
          updateMembership(item, "muted", muteBtn);
        }, "room-act-btn room-act-muted");
        actions.append(muteBtn);
      }
    }
    meta.append(actions);

    card.append(head, meta);

    if (membership.reason) {
      card.append(el("p", "理由：" + membership.reason, "room-reason"));
    }

    card.onclick = e => {
      if (e.target.closest("button, a")) return;
      openDetail({ repo: selectedRepo, kind: selectedKind, number: item.number });
    };
    return card;
  }

  function renderList() {
    const items = filteredItems();
    const frag = document.createDocumentFragment();
    if (!items.length) {
      frag.append(el("p", "当前筛选条件下没有讨论。", "room-empty"));
    } else {
      for (const item of items) {
        frag.append(renderListItem(item));
      }
      if (listNext) {
        const pager = el("div", "", "room-pager");
        const moreBtn = btn("加载更多", () => loadListRemote({ append: true, triggerBtn: moreBtn }), "room-more-btn");
        pager.append(moreBtn);
        frag.append(pager);
      }
    }
    feed.replaceChildren(frag);
  }

  function applyListData(repo, kind, data, { append = false } = {}) {
    const incoming = Array.isArray(data.items) ? data.items : [];
    const nextItems = append ? allItems.concat(incoming) : incoming;
    const entry = {
      items: nextItems,
      next: data.next || null,
      synced_at: data.synced_at || "",
      stale: Boolean(data.stale),
      can_comment: data.can_comment !== false
    };
    listCache.set(cacheKey(repo, kind), entry);
    if (typeof data.repo_unread === "number") {
      const r = getRepoObj(repo);
      if (r && r.unread !== data.repo_unread) {
        r.unread = data.repo_unread;
        renderRepos();
        recomputeUnreadFromRepos();
      }
    }
    if (repo === selectedRepo && kind === selectedKind) {
      allItems = entry.items;
      listNext = entry.next;
      listSyncedAt = entry.synced_at;
      listCanComment = entry.can_comment;
      if (viewMode === "list") {
        renderList();
        updateListStatusLine(false);
      }
    }
  }

  async function backgroundSyncRepo(repo, { force = false } = {}) {
    if (!repo) return;
    const now = Date.now();
    if (!force && now - (lastSyncAt.get(repo) || 0) < SYNC_COOLDOWN_MS) return;
    lastSyncAt.set(repo, now);
    syncCtrl?.abort();
    const ctrl = syncCtrl = new AbortController();
    if (viewMode === "list" && repo === selectedRepo) {
      updateListStatusLine(true);
    }
    try {
      const syncRes = await apiPost("/api/room/sync", { repo }, ctrl.signal);
      if (syncCtrl !== ctrl) return;
      if (typeof syncRes.room_unread === "number") syncGlobalBadge(syncRes.room_unread);
      const repoData = await apiPost("/api/room/repos", {}, ctrl.signal);
      if (syncCtrl !== ctrl) return;
      if (Array.isArray(repoData.repos)) {
        repos = repoData.repos;
        renderRepos();
      }
      if (typeof repoData.room_unread === "number") syncGlobalBadge(repoData.room_unread);
      const refreshed = await apiPost("/api/room/list", {
        repo,
        kind: selectedKind,
        status: "all",
        cached_only: true
      }, ctrl.signal);
      if (syncCtrl !== ctrl) return;
      applyListData(repo, selectedKind, refreshed, { append: false });
    } catch (err) {
      if (syncCtrl !== ctrl) return;
      if (viewMode === "list" && repo === selectedRepo) {
        updateListStatusLine(false);
      }
    } finally {
      if (syncCtrl === ctrl) syncCtrl = null;
    }
  }

  async function loadListCached({ backgroundSync = true } = {}) {
    if (!selectedRepo) return;
    const repo = selectedRepo;
    const kind = selectedKind;
    const cached = listCache.get(cacheKey(repo, kind));
    if (cached) {
      allItems = cached.items;
      listNext = cached.next;
      listSyncedAt = cached.synced_at;
      listCanComment = cached.can_comment;
      renderList();
      updateListStatusLine(false);
    }

    listCtrl?.abort();
    const ctrl = listCtrl = new AbortController();
    try {
      const data = await apiPost("/api/room/list", {
        repo,
        kind,
        status: "all",
        cached_only: true
      }, ctrl.signal);
      if (listCtrl !== ctrl) return;
      applyListData(repo, kind, data, { append: false });
      const needRemote = !data.items?.length || data.stale || backgroundSync;
      if (needRemote) {
        backgroundSyncRepo(repo, { force: !data.items?.length });
      }
    } catch (err) {
      if (listCtrl !== ctrl) return;
      statusEl.textContent = errMessage(err);
    } finally {
      if (listCtrl === ctrl) listCtrl = null;
    }
  }

  async function loadListRemote({ append = false, triggerBtn = null } = {}) {
    if (!selectedRepo) return;
    const repo = selectedRepo;
    const kind = selectedKind;
    listCtrl?.abort();
    const ctrl = listCtrl = new AbortController();
    refreshBtn.disabled = true;
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "加载中…";
    }
    const payload = {
      repo,
      kind,
      status: "all",
      force_remote: true
    };
    if (append && listNext) {
      if (typeof listNext === "number" || (kind === "issues" && /^\d+$/.test(String(listNext)))) {
        payload.page = Number(listNext);
      } else {
        payload.cursor = String(listNext);
      }
    } else {
      payload.page = 1;
    }
    try {
      const data = await apiPost("/api/room/list", payload, ctrl.signal);
      if (listCtrl !== ctrl) return;
      applyListData(repo, kind, data, { append });
      if (!append) feed.scrollTop = 0;
    } catch (err) {
      if (listCtrl !== ctrl) return;
      if (triggerBtn) {
        triggerBtn.disabled = false;
        triggerBtn.textContent = "加载更多";
      }
      statusEl.textContent = errMessage(err);
    } finally {
      if (listCtrl === ctrl) {
        listCtrl = null;
        refreshBtn.disabled = false;
      }
    }
  }

  function showListView(reload = false) {
    detailCtrl?.abort();
    detailCtrl = null;
    viewMode = "list";
    currentDetail = null;
    toolbar.hidden = false;
    detailBar.hidden = true;
    replyFooter.hidden = true;
    feed.classList.remove("room-detail-mode");
    if (reload) {
      loadListCached({ backgroundSync: true });
    } else if (allItems.length) {
      renderList();
      feed.scrollTop = listScrollTop;
      updateListStatusLine(false);
    } else if (selectedRepo) {
      loadListCached({ backgroundSync: true });
    } else {
      feed.replaceChildren();
      statusEl.textContent = "当前没有已挂载的团队仓库，请粘贴 GitHub Discussion 或 Issue 链接直达。";
    }
  }

  function renderDetailBar() {
    detailBar.replaceChildren();
    if (!currentDetail) return;

    const topRow = el("div", "", "room-detail-top");
    const backBtn = btn("← 返回列表", () => showListView(false), "room-back-btn");
    const titleWrap = el("div", "", "room-detail-title-wrap");
    const numStr = currentDetail.number ? "#" + currentDetail.number + " " : "";
    titleWrap.append(
      el("strong", numStr + (currentDetail.title || "（无标题）"), "room-detail-title"),
      el("span", [currentDetail.repo, currentDetail.kind === "issues" ? "Issue" : "Discussion"].filter(Boolean).join(" · "), "room-detail-sub")
    );
    topRow.append(backBtn, titleWrap);

    const actionRow = el("div", "", "room-detail-actions");
    const membership = currentDetail.membership || { status: "discovered" };
    const st = membership.status || "discovered";
    actionRow.append(makeBadge(membership));
    if (membership.reason) {
      actionRow.append(el("span", membership.reason, "room-detail-reason"));
    }

    const spacer = el("span", "", "room-spacer");
    actionRow.append(spacer);

    if (currentDetail.repo && currentDetail.kind && currentDetail.number) {
      if (st === "joined") {
        const muteBtn = btn("忽略", () => updateMembership(currentDetail, "muted", muteBtn), "room-act-btn room-act-muted");
        actionRow.append(muteBtn);
      } else {
        const joinBtn = btn("加入", () => updateMembership(currentDetail, "joined", joinBtn), "room-act-btn room-act-join");
        actionRow.append(joinBtn);
        if (st !== "muted") {
          const muteBtn = btn("忽略", () => updateMembership(currentDetail, "muted", muteBtn), "room-act-btn room-act-muted");
          actionRow.append(muteBtn);
        }
      }
      if (window.amHubTools && currentDetail.url) {
        actionRow.append(btn("当前结论", () => window.amHubTools.openBoard(currentDetail), "room-act-btn"));
        if (currentDetail.kind === "issues") {
          actionRow.append(btn("对比方案", () => window.amHubTools.openCompare(currentDetail), "room-act-btn"));
        }
      }
    }
    if (currentDetail.url) {
      actionRow.append(extLink("在 GitHub 打开 ↗", currentDetail.url, "room-ext-link"));
    }

    detailBar.append(topRow, actionRow);

    if (currentDetail.repo && currentDetail.kind && currentDetail.number) {
      const settingsRow = el("div", "", "room-detail-settings");
      const sidGroup = el("div", "", "room-sid-group");
      const sidLabel = el("span", "专职会话", "room-sid-label");
      const sidInput = el("input", "", "room-sid-input");
      sidInput.type = "text";
      sidInput.placeholder = "绑定 assigned_sid（留空不自动唤醒）";
      sidInput.value = membership.assigned_sid || "";
      sidInput.maxLength = 128;
      sidInput.setAttribute("aria-label", "绑定专职会话 ID");
      const sidSaveBtn = btn("保存", () => {
        saveRoomSettings(currentDetail, { assigned_sid: sidInput.value.trim() }, sidSaveBtn);
      }, "room-act-btn");
      sidGroup.append(sidLabel, sidInput, sidSaveBtn);

      const isMuted = (membership.notify_mode || "default") === "muted";
      const notifyBtn = btn(
        isMuted ? "通知：已静音" : "通知：已开启",
        () => saveRoomSettings(currentDetail, { notify_mode: isMuted ? "default" : "muted" }, notifyBtn),
        isMuted ? "room-act-btn room-notify-btn is-muted" : "room-act-btn room-notify-btn"
      );
      notifyBtn.setAttribute("aria-pressed", String(!isMuted));

      settingsRow.append(sidGroup, notifyBtn);
      detailBar.append(settingsRow);
    }
  }

  function renderCommentCard(comment, isReply = false) {
    const card = el("article", "", isReply ? "room-comment room-reply-item" : "room-comment");
    const head = el("div", "", "room-comment-head");
    head.append(el("strong", comment.author || "unknown", "room-comment-author"));
    const ts = formatTime(comment.created || comment.updated);
    if (ts) head.append(el("span", ts, "room-comment-time"));
    if (comment.url) head.append(extLink("原文 ↗", comment.url, "room-comment-link"));
    card.append(head);
    card.append(el("p", comment.body || "（无正文）", "room-comment-body"));

    if (!isReply && Array.isArray(comment.replies) && comment.replies.length) {
      const repliesBox = el("div", "", "room-replies");
      for (const rep of comment.replies) {
        repliesBox.append(renderCommentCard(rep, true));
      }
      card.append(repliesBox);
    }
    return card;
  }

  function syncReplyControls() {
    if (!currentDetail) return;
    const key = draftKey(currentDetail);
    const val = draftInput.value;
    if (key) {
      if (val.trim()) drafts.set(key, val);
      else drafts.delete(key);
    }
    const canComment = Boolean(currentDetail.can_comment);
    const hasText = Boolean(val.trim());

    if (canComment) {
      sendBtn.disabled = sendingComment || !hasText;
      sendBtn.textContent = sendingComment ? "发送中…" : "直接发送到 GitHub";
      copyBtn.hidden = true;
    } else {
      sendBtn.disabled = true;
      sendBtn.textContent = "直接发送到 GitHub";
      copyBtn.hidden = false;
      copyBtn.disabled = !hasText;
    }
  }

  function markLocalItemRead(repo, kind, number, membership) {
    const key = cacheKey(repo, kind);
    const cached = listCache.get(key);
    let wasUnread = false;
    if (cached) {
      const hit = cached.items.find(it => it.number === number);
      if (hit) {
        wasUnread = Boolean(hit.unread);
        hit.unread = false;
        if (membership) hit.membership = membership;
      }
    }
    const inCurrent = allItems.find(
      it => it.number === number && (it.repo || selectedRepo) === repo && (it.kind || selectedKind) === kind
    );
    if (inCurrent) {
      wasUnread = wasUnread || Boolean(inCurrent.unread);
      inCurrent.unread = false;
      if (membership) inCurrent.membership = membership;
    }
    if (wasUnread) {
      const r = getRepoObj(repo);
      if (r && r.unread > 0) {
        r.unread -= 1;
        renderRepos();
      }
    }
  }

  function renderDetailView(data, { scrollToBottom = false } = {}) {
    currentDetail = data;
    viewMode = "detail";
    toolbar.hidden = true;
    detailBar.hidden = false;
    replyFooter.hidden = false;
    feed.classList.add("room-detail-mode");

    if (data.repo && data.kind && data.number) {
      markLocalItemRead(data.repo, data.kind, data.number, data.membership);
    }
    if (typeof data.room_unread === "number") {
      syncGlobalBadge(data.room_unread);
    }

    renderDetailBar();
    const frag = document.createDocumentFragment();

    const op = el("article", "", "room-op");
    const opHead = el("div", "", "room-comment-head");
    opHead.append(el("strong", (data.author || "unknown") + "（主帖）", "room-comment-author"));
    const opTime = formatTime(data.updated);
    if (opTime) opHead.append(el("span", opTime, "room-comment-time"));
    if (data.url) opHead.append(extLink("原文 ↗", data.url, "room-comment-link"));
    op.append(opHead, el("p", data.body || "（主帖暂无正文）", "room-comment-body"));
    frag.append(op);

    const comments = Array.isArray(data.comments) ? data.comments : [];
    if (!comments.length) {
      frag.append(el("p", "暂无评论。", "room-empty"));
    } else {
      for (const c of comments) {
        frag.append(renderCommentCard(c, false));
      }
    }
    feed.replaceChildren(frag);
    feed.scrollTop = scrollToBottom ? feed.scrollHeight : 0;

    statusEl.textContent = "共 " + comments.length + " 条顶层评论" +
      (data.from_cache ? " · 本地缓存" : "") +
      (data.can_comment ? "" : " · 当前账号无写权限");

    const key = draftKey(data);
    draftInput.value = (key && drafts.get(key)) || "";
    draftInput.disabled = sendingComment;
    if (!sendingComment) {
      replyNote.replaceChildren();
      replyNote.textContent = data.can_comment
        ? "支持 ⌘/Ctrl + Enter 直接发送"
        : "当前账号为只读/旁观模式，无写权限，可复制草稿后手动发布。";
    }
    syncReplyControls();
  }

  async function openDetail(query, { scrollToBottom = false, forceRefresh = false } = {}) {
    if (viewMode === "list") listScrollTop = feed.scrollTop;
    detailCtrl?.abort();
    const ctrl = detailCtrl = new AbortController();

    viewMode = "detail";
    toolbar.hidden = true;
    detailBar.hidden = false;
    if (!currentDetail || currentDetail.number !== query.number) {
      detailBar.replaceChildren(el("div", "", "room-detail-top"));
      detailBar.firstChild.append(
        btn("← 返回列表", () => showListView(false), "room-back-btn"),
        el("strong", "正在加载详情…", "room-detail-title")
      );
    }
    replyFooter.hidden = true;
    statusEl.textContent = "正在读取讨论详情…";

    try {
      const payload = forceRefresh ? { ...query, force_refresh: true } : query;
      const data = await apiPost("/api/room/detail", payload, ctrl.signal);
      if (detailCtrl !== ctrl) return false;
      renderDetailView(data, { scrollToBottom });
      return true;
    } catch (err) {
      if (detailCtrl !== ctrl) return false;
      statusEl.textContent = errMessage(err);
      feed.replaceChildren(el("p", "读取详情失败：" + errMessage(err), "room-empty"));
      return false;
    } finally {
      if (detailCtrl === ctrl) detailCtrl = null;
    }
  }

  async function sendComment() {
    if (!currentDetail || !currentDetail.can_comment || sendingComment) return;
    const body = draftInput.value.trim();
    if (!body) return;
    const { repo, kind, number } = currentDetail;
    if (!repo || !kind || !number) {
      replyNote.textContent = "缺少仓库或编号信息，无法直接发送。";
      return;
    }

    sendingComment = true;
    draftInput.disabled = true;
    syncReplyControls();
    replyNote.textContent = "正在发送到 GitHub…";

    try {
      const data = await apiPost("/api/room/comment", { repo, kind, number, body });
      const key = draftKey(currentDetail);
      if (key) drafts.delete(key);
      draftInput.value = "";
      sendingComment = false;
      draftInput.disabled = false;

      await openDetail({ repo, kind, number }, { scrollToBottom: true, forceRefresh: true });
      replyFooter.hidden = false;
      replyNote.replaceChildren(el("span", "已发布到 GitHub "));
      if (data.url) {
        replyNote.append(extLink("查看评论 ↗", data.url, "room-published-link"));
      }
    } catch (err) {
      sendingComment = false;
      draftInput.disabled = false;
      syncReplyControls();
      replyNote.textContent = "发送失败：" + errMessage(err);
    }
  }

  // Event bindings
  kindTabs.addEventListener("click", e => {
    const b = e.target.closest("button[data-kind]");
    if (!b || b.dataset.kind === selectedKind) return;
    selectedKind = b.dataset.kind;
    syncToolbarState();
    loadListCached({ backgroundSync: false });
  });

  statusFilter.addEventListener("click", e => {
    const b = e.target.closest("button[data-status]");
    if (!b || b.dataset.status === selectedStatus) return;
    selectedStatus = b.dataset.status;
    syncToolbarState();
    renderList();
    updateListStatusLine(false);
  });

  refreshBtn.onclick = () => {
    if (viewMode === "detail" && currentDetail) {
      openDetail({ repo: currentDetail.repo, kind: currentDetail.kind, number: currentDetail.number }, { forceRefresh: true });
    } else if (selectedRepo) {
      backgroundSyncRepo(selectedRepo, { force: true });
    } else {
      loadRepos({ backgroundSync: true });
    }
  };

  openForm.onsubmit = e => {
    e.preventDefault();
    const url = urlInput.value.trim();
    if (!url) return;
    openDetail({ url });
  };

  draftInput.oninput = syncReplyControls;
  draftInput.addEventListener("keydown", e => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      sendComment();
    }
  });

  sendBtn.onclick = sendComment;

  copyBtn.onclick = async () => {
    const text = draftInput.value.trim();
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      replyNote.textContent = "已复制草稿，可粘贴到 GitHub 发布。";
    } catch {
      const tmp = el("textarea", "");
      tmp.value = text;
      replyFooter.append(tmp);
      tmp.select();
      const ok = document.execCommand("copy");
      tmp.remove();
      replyNote.textContent = ok ? "已复制草稿，可粘贴到 GitHub 发布。" : "请手动复制草稿。";
    }
  };

  const isServerMode = Boolean(window.AMAIL_SERVER_MODE);
  const roomTitleEl = $("room-title");
  const modeTabs = $("room-mode-tabs");
  const hubToggle = $("hub-toggle");
  const channelsPane = $("mail-channels-pane");
  const chListEl = $("ch-list");
  const chNewBtn = $("ch-new-btn");
  const chCreateForm = $("ch-create-form");
  const chNewNameInput = $("ch-new-name");
  const chNewDescInput = $("ch-new-desc");
  const chNewCancelBtn = $("ch-new-cancel");
  const chStatusEl = $("ch-status");
  const chFeedEl = $("ch-feed");
  const chRefreshBtn = $("ch-refresh");
  const chSubjectInput = $("ch-subject");
  const chBodyInput = $("ch-body");
  const chNoteEl = $("ch-note");
  const chBackBtn = $("ch-back");
  const chSendBtn = $("ch-send");
  let roomMode = isServerMode ? "channels" : "github";
  let chItems = [];
  let activeChannel = "all";
  let activeChThread = null;
  let chBusy = false;
  let localBoxesCache = [];

  async function roomApi(path, options = {}) {
    if (isServerMode && typeof window.amServerApiRequest === "function") {
      return window.amServerApiRequest(path, options);
    }
    const opts = {
      method: options.method || "GET",
      headers: { Accept: "application/json", ...(options.headers || {}) },
      signal: options.signal,
    };
    if (options.body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(options.body);
    }
    const res = await fetch(path, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || "请求失败（HTTP " + res.status + "）");
    return data;
  }

  async function mailboxPost(payload) {
    return roomApi("/api/mailboxes", {
      method: "POST",
      headers: { "X-Amail": "mailboxes" },
      body: payload || {},
    });
  }

  function currentMailboxInfo() {
    if (isServerMode) {
      const srvSel = $("server-mailbox-select");
      return srvSel && srvSel.value && srvSel.value !== "__create__" ? srvSel.value : "server";
    }
    const sel = document.querySelector(".mb-pick");
    const val = sel && sel.value && sel.value !== "all" && sel.value !== "mount" ? sel.value : "internal";
    return val;
  }

  function canCreateChannel() {
    if (isServerMode) return true;
    const sid = currentMailboxInfo();
    if (sid === "internal") return false;
    const box = localBoxesCache.find(b => b.store_id === sid);
    return Boolean(box && box.team && !box.observe);
  }

  function renderChannelTabs() {
    chListEl.replaceChildren();
    if (chNewBtn) chNewBtn.hidden = !canCreateChannel();
    for (const c of chItems) {
      const chip = el("button", "", "room-repo-chip");
      chip.type = "button";
      chip.setAttribute("aria-pressed", String(c.name === activeChannel));
      chip.append(el("span", "#" + c.name, "room-repo-name"), el("span", String(c.thread_count || 0), "room-repo-count"));
      if (c.description) chip.title = c.description;
      chip.onclick = () => {
        activeChannel = c.name;
        activeChThread = null;
        renderChannelTabs();
        loadChannelThreads();
      };
      chListEl.append(chip);
    }
  }

  async function loadChannels() {
    const sid = currentMailboxInfo();
    chStatusEl.textContent = "正在加载公开频道…";
    try {
      if (!isServerMode) {
        const boxesRes = await roomApi("/api/mailboxes").catch(() => ({ boxes: [] }));
        localBoxesCache = Array.isArray(boxesRes.boxes) ? boxesRes.boxes : [];
      }
      const data = await mailboxPost({ action: "channels", store_id: sid });
      chItems = Array.isArray(data.channels) ? data.channels : [];
      if (!chItems.some(c => c.name === activeChannel)) activeChannel = chItems[0]?.name || "all";
      renderChannelTabs();
      await loadChannelThreads();
    } catch (err) {
      chStatusEl.textContent = errMessage(err);
    }
  }

  async function loadChannelThreads() {
    const sid = currentMailboxInfo();
    chBackBtn.hidden = true;
    chSubjectInput.hidden = false;
    chSendBtn.textContent = "发布话题";
    chStatusEl.textContent = "正在加载 #" + activeChannel + " 话题…";
    try {
      const data = await mailboxPost({ action: "channel-threads", store_id: sid, channel: activeChannel });
      const threads = Array.isArray(data.threads) ? data.threads : [];
      chFeedEl.replaceChildren();
      if (!threads.length) {
        chFeedEl.append(el("p", "当前频道暂无公开话题，可在下方直接发布。", "room-empty"));
      } else {
        for (const t of threads) {
          const card = el("article", "", "room-item");
          const head = el("div", "", "room-item-head");
          const titleBtn = btn(t.subject || "（无标题）", () => openChannelThread(t), "room-item-title");
          head.append(titleBtn, el("span", t.message_count + " 条", "room-badge room-badge-joined"));
          const meta = el("div", "", "room-item-meta");
          meta.append(el("span", [t.author, formatTime(t.latest_at)].filter(Boolean).join(" · "), "room-meta-text"));
          card.append(head, meta);
          if (t.latest_preview) card.append(el("p", t.latest_preview, "room-reason"));
          card.onclick = e => { if (!e.target.closest("button, a")) openChannelThread(t); };
          chFeedEl.append(card);
        }
      }
      const targetHint = !isServerMode && sid === "internal"
        ? "all"
        : (activeChannel === "all" ? "all@all" : "#" + activeChannel);
      chStatusEl.textContent = "#" + activeChannel + " · " + threads.length + " 个公开话题 · 标准邮件线程存储";
      chNoteEl.textContent = "目标地址：" + targetHint + " · 零 GitHub 依赖。";
    } catch (err) {
      chStatusEl.textContent = errMessage(err);
    }
  }

  async function openChannelThread(t) {
    const sid = currentMailboxInfo();
    activeChThread = t;
    chBackBtn.hidden = false;
    chSubjectInput.hidden = true;
    chSendBtn.textContent = "回复话题";
    chStatusEl.textContent = "正在加载话题详情…";
    try {
      let messages = [];
      if (isServerMode || sid === "internal") {
        const data = await roomApi("/api/threads/" + encodeURIComponent(t.thread_id));
        messages = data.messages || [];
      } else {
        const data = await mailboxPost({ action: "thread", store_id: sid, thread_id: t.thread_id });
        messages = data.messages || [];
      }
      if (messages.length) {
        activeChThread = { ...t, latest_id: messages[messages.length - 1].id || t.latest_id };
      }
      chFeedEl.replaceChildren();
      for (const m of messages) {
        const card = el("article", "", "room-comment");
        const head = el("div", "", "room-comment-head");
        head.append(el("strong", m.from || m.from_agent || "unknown", "room-comment-author"),
          el("span", formatTime(m.created_at), "room-comment-time"));
        card.append(head, el("p", m.body || "", "room-comment-body"));
        chFeedEl.append(card);
      }
      chStatusEl.textContent = (t.subject || "（无标题）") + " · " + messages.length + " 条消息";
    } catch (err) {
      chStatusEl.textContent = errMessage(err);
    }
  }

  async function sendChannelMessage() {
    if (chBusy) return;
    const sid = currentMailboxInfo();
    const body = chBodyInput.value.trim();
    const subject = chSubjectInput.value.trim();
    if (!body) return;
    if (!activeChThread && !subject) {
      chNoteEl.textContent = "新建公开话题请填写标题。";
      return;
    }
    chBusy = true;
    chSendBtn.disabled = true;
    try {
      const target = activeChannel === "all" ? "all@all" : "#" + activeChannel;
      if (isServerMode) {
        await roomApi("/api/messages", {
          method: "POST",
          body: {
            channel: activeChannel,
            subject: activeChThread
              ? (activeChThread.subject?.toLowerCase().startsWith("re: ") ? activeChThread.subject : "Re: " + activeChThread.subject)
              : subject,
            body,
            type: "note",
            ...(activeChThread ? { reply_to: activeChThread.latest_id } : {}),
          },
        });
        window.amServerReload?.({ resetSelection: false });
      } else if (sid === "internal") {
        await roomApi("/api/messages", {
          method: "POST",
          body: {
            from_agent: localStorage.getItem("agent_mail_persona") || "human",
            to: activeChThread ? [activeChThread.author] : ["all"],
            subject: activeChThread ? "Re: " + activeChThread.subject : subject,
            body,
            type: "note",
            ...(activeChThread ? { reply_to: activeChThread.latest_id } : {}),
          },
        });
      } else {
        const boxesRes = await roomApi("/api/mailboxes");
        localBoxesCache = Array.isArray(boxesRes.boxes) ? boxesRes.boxes : [];
        const box = localBoxesCache.find(b => b.store_id === sid);
        if (!box) throw new Error("未找到当前邮箱");
        if (box.observe) throw new Error("当前邮箱为只读模式");
        const to = activeChThread ? activeChThread.author : target;
        await mailboxPost({
          action: "send",
          store_id: sid,
          identity: box.me,
          from_agent: box.me,
          to,
          subject: activeChThread ? "Re: " + activeChThread.subject : subject,
          body,
          type: "note",
          ...(activeChThread ? { reply_to: activeChThread.latest_id } : {}),
        });
      }
      chBodyInput.value = "";
      chSubjectInput.value = "";
      if (activeChThread) await openChannelThread(activeChThread);
      else await loadChannels();
    } catch (err) {
      chNoteEl.textContent = "发送失败：" + errMessage(err);
    } finally {
      chBusy = false;
      chSendBtn.disabled = false;
    }
  }

  async function createNewChannel(e) {
    e.preventDefault();
    if (!chNewNameInput || chBusy) return;
    const rawName = chNewNameInput.value.trim().toLowerCase().replace(/^#/, "");
    const desc = chNewDescInput ? chNewDescInput.value.trim() : "";
    if (!rawName) return;
    chBusy = true;
    try {
      const sid = currentMailboxInfo();
      const res = await mailboxPost({
        action: "create-channel",
        store_id: sid,
        name: rawName,
        description: desc,
      });
      const createdSlug = res?.channel?.name || rawName;
      chNewNameInput.value = "";
      if (chNewDescInput) chNewDescInput.value = "";
      if (chCreateForm) chCreateForm.hidden = true;
      activeChannel = createdSlug;
      activeChThread = null;
      await loadChannels();
    } catch (err) {
      chStatusEl.textContent = "创建频道失败：" + errMessage(err);
    } finally {
      chBusy = false;
    }
  }

  function setRoomMode(nextMode) {
    roomMode = isServerMode ? "channels" : (nextMode === "github" ? "github" : "channels");
    if (modeTabs) {
      modeTabs.hidden = isServerMode;
      for (const b of modeTabs.querySelectorAll("button[data-room-mode]")) {
        b.setAttribute("aria-pressed", String(b.dataset.roomMode === roomMode));
      }
    }
    const isChannels = roomMode === "channels";
    if (roomTitleEl) {
      roomTitleEl.textContent = isServerMode ? "讨论室 · 公开频道" : "讨论室";
    }
    room.classList.toggle("channels-mode", isChannels);
    channelsPane.hidden = !isChannels;
    if (isChannels) {
      hubToggle.hidden = true;
      room.classList.remove("hub-mode");
      loadChannels();
    } else {
      hubToggle.hidden = false;
      hubToggle.textContent = "仓库浏览";
      hubToggle.setAttribute("aria-expanded", "false");
      loadRepos({ backgroundSync: true });
    }
  }

  async function preferredDefaultRoomMode() {
    if (isServerMode) return "channels";
    try {
      const boxesRes = await roomApi("/api/mailboxes");
      localBoxesCache = Array.isArray(boxesRes.boxes) ? boxesRes.boxes : [];
      const sid = currentMailboxInfo();
      const activeBox = localBoxesCache.find(b => b.store_id === sid);
      if (activeBox && activeBox.supports_github_hub === false) return "channels";
      const hasGithubTeam = localBoxesCache.some(b => b.team && b.supports_github_hub !== false);
      return hasGithubTeam ? "github" : "channels";
    } catch (_) {
      return Number(window.amRoomUnread || 0) > 0 ? "github" : "channels";
    }
  }

  if (modeTabs) {
    modeTabs.addEventListener("click", e => {
      const b = e.target.closest("button[data-room-mode]");
      if (!b || b.dataset.roomMode === roomMode) return;
      setRoomMode(b.dataset.roomMode);
    });
  }
  if (chNewBtn && chCreateForm) {
    chNewBtn.onclick = () => {
      chCreateForm.hidden = !chCreateForm.hidden;
      if (!chCreateForm.hidden) chNewNameInput?.focus();
    };
  }
  if (chNewCancelBtn && chCreateForm) {
    chNewCancelBtn.onclick = () => { chCreateForm.hidden = true; };
  }
  if (chCreateForm) {
    chCreateForm.onsubmit = createNewChannel;
  }
  chRefreshBtn.onclick = () => activeChThread ? openChannelThread(activeChThread) : loadChannels();
  chBackBtn.onclick = () => { activeChThread = null; loadChannelThreads(); };
  chSendBtn.onclick = sendChannelMessage;
  chBodyInput.addEventListener("keydown", e => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      sendChannelMessage();
    }
  });

  $("btn-room").onclick = async () => {
    if (!room.open) bridge ? room.show() : room.showModal();
    window.amHubTools?.close();
    viewMode = "list";
    toolbar.hidden = false;
    detailBar.hidden = true;
    replyFooter.hidden = true;
    feed.classList.remove("room-detail-mode");
    const defaultMode = await preferredDefaultRoomMode();
    setRoomMode(defaultMode);
  };

  $("room-close").onclick = () => room.close();

  room.addEventListener("keydown", e => {
    if (e.key === "Escape" && !e.isComposing) room.close();
  });

  room.onclose = () => {
    reposCtrl?.abort();
    listCtrl?.abort();
    detailCtrl?.abort();
    syncCtrl?.abort();
    reposCtrl = listCtrl = detailCtrl = syncCtrl = null;
  };
})();
