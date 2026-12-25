(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const room = $("room"), input = $("room-url"), feed = $("room-feed");
  const draft = $("room-body"), reply = $("room-reply"), copy = $("room-copy");
  const status = $("room-status"), copyNote = $("room-copy-note");
  const bridge = window.webkit?.messageHandlers?.agentMailFloat;
  const drafts = new Map();
  let target = "", base = "", request;
  // No mailbox state or persistent storage. Keep drafts separate for each exact parent.
  window.amRoomDraft = () => drafts.size > 0;
  function syncDraft() {
    if (draft.value.trim()) drafts.set(target, draft.value);
    else drafts.delete(target);
    copy.disabled = !draft.value.trim();
    copyNote.textContent = "复制后到 GitHub 粘贴并发布";
  }
  draft.oninput = syncDraft;
  function element(tag, text) {
    const item = document.createElement(tag);
    item.textContent = text;
    return item;
  }
  function button(label, action) {
    const b = element("button", label);
    b.type = "button";
    b.onclick = action;
    return b;
  }
  function original(url) {
    const a = element("a", "GitHub ↗");
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    if (bridge) a.onclick = e => {
      e.preventDefault();
      bridge.postMessage({action:"roomLink", url});
    };
    return a;
  }
  function display(data, focus) {
    base = data.url;
    const current = focus ? data.comments[0] : null;
    target = current?.url || base;
    input.value = target;
    const headline = element("div", "");
    headline.append(element("strong", data.title), original(base));
    feed.replaceChildren(headline, element("p", data.topic || "主帖没有正文"));
    for (const comment of data.comments) {
      const card = element("article", ""), row = element("div", "");
      row.append(element("strong", comment.by), original(comment.url));
      if (!focus) row.append(button("定位并引用", () => load(comment.url)));
      card.append(row, element("p", comment.text || "（无文字）"));
      if (comment.reference) card.append(button("查看被引用的原文", () => load(comment.reference)));
      feed.append(card);
    }
    feed.hidden = false;
    feed.scrollTop = 0;
    status.textContent = [data.state === "open" ? "进行中" : "已关闭",
      "共 " + data.total + " 条评论", focus ? "已定位原评论" : "最近更新"].join(" · ");
    $("room-target").textContent = current ? "引用 " + current.by + " 的评论" : "引用主帖";
    $("room-back").hidden = !focus;
    draft.value = drafts.get(target) || "";
    syncDraft();
    reply.hidden = data.locked;
    if (data.locked) status.textContent += " · 讨论已锁定";
  }
  async function load(url) {
    if (!url) return;
    request?.abort();
    const active = request = new AbortController();
    input.value = url;
    feed.hidden = reply.hidden = true;
    status.textContent = "正在读取 GitHub…";
    try {
      const result = await fetch("/api/room", {
        method: "POST", headers: {"Content-Type":"application/json","X-Amail":"room"},
        body: JSON.stringify({url}), signal: active.signal
      });
      const data = await result.json();
      if (request !== active) return;
      if (!result.ok) throw new Error(data.error || "读取失败，请检查链接。");
      display(data, url.includes("#issuecomment-"));
    } catch (err) {
      if (request !== active) return;
      status.textContent = err instanceof TypeError || err instanceof SyntaxError ?
        "无法连接 amail，请检查本机服务。" : err.message;
    } finally {
      if (request === active) request = null;
    }
  }
  $("room-back").onclick = () => load(base);
  copy.onclick = async () => {
    if (!target || !draft.value.trim()) return;
    const text = "[回复原文](" + target + ")\n\n" + draft.value.trim();
    try {
      await navigator.clipboard.writeText(text);
      copyNote.textContent = "已复制，尚未发布";
    } catch {
      const field = element("textarea", "");
      field.value = text;
      reply.append(field);
      field.select();
      const ok = document.execCommand("copy");
      field.remove();
      copyNote.textContent = ok ? "已复制，尚未发布" : "请允许剪贴板访问后重试";
    }
  };
  $("room-open").onsubmit = e => { e.preventDefault(); load(input.value.trim()); };
  $("btn-room").onclick = () => {
    if (!room.open) bridge ? room.show() : room.showModal();
    input.focus();
    input.select();
  };
  $("room-close").onclick = () => room.close();
  room.addEventListener("keydown", e => {
    if (e.key === "Escape" && !e.isComposing) room.close();
  });
  room.onclose = () => {
    if (request) {
      request.abort();
      request = null;
      status.textContent = "已停止读取，可重新查看。";
    }
  };
})();
