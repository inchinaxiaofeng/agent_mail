(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const room = $("room"), hub = $("hub"), toggle = $("hub-toggle");
  const repo = $("hub-repo"), focus = $("hub-focus"), feed = $("hub-feed");
  const status = $("hub-status"), links = $("hub-links"), pager = $("hub-pager");
  const bridge = window.webkit?.messageHandlers?.agentMailFloat;
  const hints = {
    issues: "查看问题与验收标准。在 GitHub 自愿认领或补充证据。",
    discussions: "先看主题，感兴趣再展开。参与和回复留在原帖。",
    branches: "只在需要独立修改时创建分支。讨论留在原帖。"
  };
  let kind = "issues", request, lastPage = {};
  function node(tag, text) {
    const el = document.createElement(tag);
    el.textContent = text;
    return el;
  }
  function button(label, run) {
    const b = node("button", label);
    b.type = "button";
    b.onclick = run;
    return b;
  }
  function link(label, url) {
    const a = node("a", label);
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    if (bridge) a.onclick = e => {
      e.preventDefault();
      bridge.postMessage({action:"roomLink", url});
    };
    return a;
  }
  function reset() {
    request?.abort();
    request = null;
    feed.replaceChildren();
    pager.replaceChildren();
    links.replaceChildren();
    status.textContent = hints[kind];
  }
  function show(open) {
    reset();
    hub.hidden = !open;
    room.classList.toggle("hub-mode", open);
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = open ? "返回讨论室" : "浏览仓库";
    (open ? repo : $("room-url")).focus();
  }
  toggle.onclick = () => show(hub.hidden);
  room.addEventListener("close", () => show(false));
  repo.oninput = focus.oninput = reset;
  function card(item, detail) {
    const el = node("article", "");
    const title = item.number ? "#" + item.number + "  " + item.title : item.title;
    el.append(node("strong", title));
    if (item.by) {
      const label = kind === "issues"
        ? (item.assignees.length ? "参与 · " + item.assignees.join(", ") : "尚无人认领")
        : item.category + (item.answered ? " · 已采纳" : "");
      el.append(node("small", item.by + "  /  " + label));
    }
    el.append(node("p", item.body || item.summary || "原帖暂无正文"));
    if (kind === "issues" && !detail)
      el.append(node("p", "验收 · " + (item.acceptance || "未单列，请核对原帖")));
    const row = node("div", "");
    if (!detail && item.number) row.append(button("展开", () => load({number:item.number})));
    row.append(link(kind === "issues" ? "认领或讨论 ↗" : "GitHub ↗", item.url));
    row.append(button("复制邀请", async e => {
      const label = e.currentTarget;
      try {
        await navigator.clipboard.writeText("有兴趣的话，欢迎看看 " + title + "\n" + item.url + "\n无需确认。");
        label.textContent = "已复制，未发送";
      } catch { label.textContent = "请复制原链接"; }
    }));
    el.append(row);
    feed.append(el);
  }
  async function load(options = {}) {
    reset();
    const name = repo.value.trim().replace(/^https:\/\/github\.com\//i, "").replace(/\/$/, "");
    if (!/^[a-z0-9][a-z0-9-]{0,38}\/[a-z0-9._-]{1,100}$/i.test(name) || /\/\.{1,2}$/.test(name)) {
      status.textContent = "请输入 OWNER/REPO 或 GitHub 仓库链接。";
      return;
    }
    const url = "https://github.com/" + name + "/" + kind;
    if (!options.number) lastPage = options;
    else links.append(button("返回列表", () => load(lastPage)));
    links.append(link(kind === "branches" ? "在 GitHub 管理分支 ↗" :
      kind === "issues" ? "在 GitHub 新建议题 ↗" : "在 GitHub 发起讨论 ↗",
      url + (kind === "branches" ? "" : "/new")));
    const active = request = new AbortController();
    status.textContent = "正在读取 GitHub…";
    const query = options.number ? "" : focus.value.trim();
    try {
      const res = await fetch("/api/room/hub", {
        method:"POST", headers:{"Content-Type":"application/json","X-Amail":"room"},
        body:JSON.stringify({repo:name, kind, focus:query, ...options}), signal:active.signal
      });
      const data = await res.json();
      if (active !== request) return;
      if (!res.ok) throw Error(data.error || "读取失败。");
      status.textContent = data.items.length ? (query ? "本页匹配 " + data.matched + " 条，最多展示 2 条。" :
        hints[kind]) : "本页没有匹配结果。";
      for (const item of data.items) card(item, options.number);
      for (const c of data.comments || []) {
        const el = node("article", "");
        if (c.depth) el.className = "hub-child";
        el.append(link(c.by + " ↗", c.url), node("p", c.text));
        feed.append(el);
      }
      if (data.more_replies) feed.append(node("small", "每串最多展示 5 条回复，其余请看原帖。"));
      feed.scrollTop = 0;
      if (data.next) pager.append(button("下一页", () => load({
        number:options.number || 0, [kind === "discussions" ? "cursor" : "page"]:data.next
      })));
      if (options.page || options.cursor)
        pager.append(button("回首页", () => load({number:options.number || 0})));
    } catch (err) {
      if (active === request) {
        status.textContent = err.message;
        links.append(link("查看原仓 ↗", url));
      }
    }
  }
  $("hub-open").onsubmit = e => { e.preventDefault(); load(); };
  const tabs = $("hub-tabs").querySelectorAll("button");
  for (const b of tabs) b.onclick = () => {
    kind = b.dataset.kind;
    for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab === b));
    if (repo.value.trim()) load();
    else reset();
  };
})();
