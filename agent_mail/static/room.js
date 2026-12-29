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

  let repos = [];
  let selectedRepo = "";
  let selectedKind = "discussions";
  let selectedStatus = "all";
  let listItems = [];
  let listNext = null;
  let listScrollTop = 0;

  let viewMode = "list"; // "list" | "detail"
  let currentDetail = null;
  let sendingComment = false;

  let reposCtrl = null;
  let listCtrl = null;
  let detailCtrl = null;

  window.amRoomDraft = () => drafts.size > 0;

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
      const chip = el("button", "", "room-repo-chip");
      chip.type = "button";
      const active = r.repo === selectedRepo;
      chip.setAttribute("aria-pressed", String(active));
      const label = r.alias && r.alias !== r.repo ? r.alias + " · " + r.repo : r.repo;
      chip.append(el("span", label, "room-repo-name"));
      const joined = Number(r.counts?.joined || 0);
      chip.append(el("span", String(joined), "room-repo-count"));
      chip.title = r.repo + "（已加入 " + joined + "）";
      chip.onclick = () => {
        if (selectedRepo === r.repo && viewMode === "list") return;
        selectRepo(r.repo);
      };
      reposBar.append(chip);
    }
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

  async function loadRepos() {
    reposCtrl?.abort();
    const ctrl = reposCtrl = new AbortController();
    statusEl.textContent = "正在加载团队仓库…";
    try {
      const data = await apiPost("/api/room/repos", {}, ctrl.signal);
      if (reposCtrl !== ctrl) return;
      repos = Array.isArray(data.repos) ? data.repos : [];
      renderRepos();
      if (!repos.length) {
        selectedRepo = "";
        listItems = [];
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
        loadList({ append: false });
      }
    } catch (err) {
      if (reposCtrl !== ctrl) return;
      repos = [];
      renderRepos();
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

      // Sync matching item in cached listItems
      const cached = listItems.find(
        it => it.number === number && (it.repo || selectedRepo) === repo && (it.kind || selectedKind) === kind
      );
      if (cached) cached.membership = updated;

      // Sync currentDetail if open on same item
      if (
        currentDetail &&
        currentDetail.repo === repo &&
        currentDetail.kind === kind &&
        currentDetail.number === number
      ) {
        currentDetail.membership = updated;
      }

      adjustRepoCounts(repo, oldStatus, updated.status || nextStatus);

      if (viewMode === "detail") {
        renderDetailBar();
      } else {
        renderList();
      }
    } catch (err) {
      if (triggerBtn) triggerBtn.disabled = false;
      statusEl.textContent = "更新状态失败：" + errMessage(err);
    }
  }

  function renderListItem(item) {
    const card = el("article", "", "room-item");
    const membership = item.membership || { status: "discovered" };
    const st = membership.status || "discovered";

    const head = el("div", "", "room-item-head");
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
    feed.replaceChildren();
    if (!listItems.length) {
      feed.append(el("p", "当前筛选条件下没有讨论。", "room-empty"));
      return;
    }
    for (const item of listItems) {
      feed.append(renderListItem(item));
    }
    if (listNext) {
      const pager = el("div", "", "room-pager");
      const moreBtn = btn("加载更多", () => loadList({ append: true, triggerBtn: moreBtn }), "room-more-btn");
      pager.append(moreBtn);
      feed.append(pager);
    }
  }

  async function loadList({ append = false, triggerBtn = null } = {}) {
    if (!selectedRepo) return;
    listCtrl?.abort();
    const ctrl = listCtrl = new AbortController();
    refreshBtn.disabled = true;
    if (triggerBtn) {
      triggerBtn.disabled = true;
      triggerBtn.textContent = "加载中…";
    }
    if (!append) {
      listItems = [];
      listNext = null;
      feed.replaceChildren();
      statusEl.textContent = "正在拉取 " + selectedRepo + " 的 " + (selectedKind === "discussions" ? "Discussions" : "Issues") + "…";
    }

    const payload = {
      repo: selectedRepo,
      kind: selectedKind,
      status: selectedStatus
    };
    if (append && listNext) {
      if (typeof listNext === "number" || (selectedKind === "issues" && /^\d+$/.test(String(listNext)))) {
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
      const incoming = Array.isArray(data.items) ? data.items : [];
      listItems = append ? listItems.concat(incoming) : incoming;
      listNext = data.next || null;
      renderList();
      if (!append) feed.scrollTop = 0;

      const kindLabel = selectedKind === "discussions" ? "Discussions" : "Issues";
      statusEl.textContent = selectedRepo + " · " + kindLabel + " · 已加载 " + listItems.length + " 条" +
        (data.can_comment === false ? " · 只读" : "");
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
      loadList({ append: false });
    } else if (listItems.length) {
      renderList();
      feed.scrollTop = listScrollTop;
      const kindLabel = selectedKind === "discussions" ? "Discussions" : "Issues";
      statusEl.textContent = selectedRepo + " · " + kindLabel + " · 已加载 " + listItems.length + " 条";
    } else if (selectedRepo) {
      loadList({ append: false });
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
    }
    if (currentDetail.url) {
      actionRow.append(extLink("在 GitHub 打开 ↗", currentDetail.url, "room-ext-link"));
    }

    detailBar.append(topRow, actionRow);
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

  function renderDetailView(data, { scrollToBottom = false } = {}) {
    currentDetail = data;
    viewMode = "detail";
    toolbar.hidden = true;
    detailBar.hidden = false;
    replyFooter.hidden = false;
    feed.classList.add("room-detail-mode");

    renderDetailBar();
    feed.replaceChildren();

    // Main post
    const op = el("article", "", "room-op");
    const opHead = el("div", "", "room-comment-head");
    opHead.append(el("strong", (data.author || "unknown") + "（主帖）", "room-comment-author"));
    const opTime = formatTime(data.updated);
    if (opTime) opHead.append(el("span", opTime, "room-comment-time"));
    if (data.url) opHead.append(extLink("原文 ↗", data.url, "room-comment-link"));
    op.append(opHead, el("p", data.body || "（主帖暂无正文）", "room-comment-body"));
    feed.append(op);

    // Comments
    const comments = Array.isArray(data.comments) ? data.comments : [];
    if (!comments.length) {
      feed.append(el("p", "暂无评论。", "room-empty"));
    } else {
      for (const c of comments) {
        feed.append(renderCommentCard(c, false));
      }
    }
    feed.scrollTop = scrollToBottom ? feed.scrollHeight : 0;

    statusEl.textContent = "共 " + comments.length + " 条顶层评论" +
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

  async function openDetail(query, { scrollToBottom = false } = {}) {
    if (viewMode === "list") listScrollTop = feed.scrollTop;
    detailCtrl?.abort();
    const ctrl = detailCtrl = new AbortController();

    viewMode = "detail";
    toolbar.hidden = true;
    detailBar.hidden = false;
    detailBar.replaceChildren(
      el("div", "", "room-detail-top")
    );
    detailBar.firstChild.append(
      btn("← 返回列表", () => showListView(false), "room-back-btn"),
      el("strong", "正在加载详情…", "room-detail-title")
    );
    replyFooter.hidden = true;
    if (!scrollToBottom) feed.replaceChildren();
    statusEl.textContent = "正在读取 GitHub 讨论详情…";

    try {
      const data = await apiPost("/api/room/detail", query, ctrl.signal);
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

      // Refresh detail first, then display published confirmation link
      await openDetail({ repo, kind, number }, { scrollToBottom: true });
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
    loadList({ append: false });
  });

  statusFilter.addEventListener("click", e => {
    const b = e.target.closest("button[data-status]");
    if (!b || b.dataset.status === selectedStatus) return;
    selectedStatus = b.dataset.status;
    syncToolbarState();
    loadList({ append: false });
  });

  refreshBtn.onclick = () => {
    if (viewMode === "detail" && currentDetail) {
      openDetail({ repo: currentDetail.repo, kind: currentDetail.kind, number: currentDetail.number });
    } else {
      loadRepos();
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

  $("btn-room").onclick = () => {
    if (!room.open) bridge ? room.show() : room.showModal();
    viewMode = "list";
    toolbar.hidden = false;
    detailBar.hidden = true;
    replyFooter.hidden = true;
    feed.classList.remove("room-detail-mode");
    loadRepos();
  };

  $("room-close").onclick = () => room.close();

  room.addEventListener("keydown", e => {
    if (e.key === "Escape" && !e.isComposing) room.close();
  });

  room.onclose = () => {
    reposCtrl?.abort();
    listCtrl?.abort();
    detailCtrl?.abort();
    reposCtrl = listCtrl = detailCtrl = null;
  };
})();
