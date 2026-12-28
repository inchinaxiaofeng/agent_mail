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
  const signals = element("section","");
  signals.id = "room-signals";
  signals.hidden = true;
  status.after(signals);
  const list=element("nav","");
  list.id="room-list";
  list.setAttribute("aria-label","本机订阅");
  list.hidden=true;
  $("room-open").after(list);
  let listSeq=0;
  async function subscriptions() {
    const seq=++listSeq;
    try {
      const res=await fetch("/api/room/subscription",{
        method:"POST", headers:{"Content-Type":"application/json","X-Amail":"room"},
        body:JSON.stringify({url:"",op:"list"})
      });
      const data=await res.json();
      if (seq!==listSeq || !res.ok || !Array.isArray(data.rooms)) return;
      list.replaceChildren(element("small","本机订阅"));
      for (const r of data.rooms) {
        const label=r.alias+" #"+r.issue+(r.target?" · "+r.target:"")+(r.mode==="wake"?" · CLI 草稿":" · 静默");
        list.append(button(label,()=>load(r.url,r.target)));
      }
      list.hidden=!data.rooms.length;
    } catch { if(seq===listSeq) list.hidden=true; }
  }
  let localURL = "", localSeq = 0, receiver;
  async function subscription(url, op="signals") {
    const seq = ++localSeq;
    const endpoint = url.split("#")[0];
    if (op==="signals") {
      signals.hidden = true;
      localURL = "";
    }
    try {
      const res = await fetch("/api/room/subscription", {
        method:"POST", headers:{"Content-Type":"application/json","X-Amail":"room"},
        body:JSON.stringify({url:endpoint,op,target:receiver?.startsWith("codex@") ? undefined : receiver})
      });
      const data = await res.json();
      if (seq !== localSeq || input.value.split("#")[0] !== endpoint) return;
      if (!res.ok) throw Error(data.error || "订阅操作失败");
      if (!["off","silent","wake"].includes(data.mode)) return;
      localURL = endpoint;
      receiver = data.target || receiver;
      if (op!=="signals") subscriptions();
      const enabled = data.mode!=="off", bar=element("div","");
      const mode = data.mode==="wake" ? "CLI 草稿 · "+data.session :
                   data.paused ? "静默订阅 · CLI 未启用" : enabled ? "静默订阅" : "未订阅";
      const toggle = button(enabled?"退订":"静默订阅", () => {
        toggle.disabled = true;
        subscription(endpoint,enabled?"unsubscribe":"subscribe");
      });
      bar.append(element("strong",(receiver?receiver+" · ":"")+mode), original(endpoint), toggle);
      signals.replaceChildren(bar);
      signals.append(element("small", data.mode==="wake" ? "仅接收 "+data.peer+" 的签名点名，草稿仅本机可见。" :
        "仅接收签名点名，普通评论不唤醒。开启推理需本机 CLI 授权。"));
      for (const item of data.signals || []) {
        const row=element("article","");
        const state={draft:"本地草稿",review:"需核对",silent:"静默",limited:"已限频",reserved:"已登记",quiet:"无须回答"};
        const head=element("div","");
        head.append(element("strong",item.sender+" · "+(state[item.state]||"待查")),original(item.url));
        row.append(head,element("p",item.question));
        if(item.answer) {
          const copyDraft=button("复制带引用的草稿",async()=>{
            try {
              await navigator.clipboard.writeText("[回复原文]("+item.url+")\n\n"+item.answer);
              copyDraft.textContent="已复制，尚未发布";
            } catch {copyDraft.textContent="请手动复制";}
          });
          row.append(element("p",item.answer),copyDraft);
        }
        signals.append(row);
      }
      signals.hidden=false;
      if (status.dataset.failed===url) status.textContent="以下为本机记录，完整讨论请点 GitHub。";
    } catch (err) {
      if (seq===localSeq && op!=="signals") {
        signals.hidden=false;
        signals.replaceChildren(element("small",err.message+"，请重新查看。"));
      }
    }
  }
  input.addEventListener("input",()=>{++localSeq; signals.hidden=true; localURL=""; receiver=undefined;});
  async function load(url, selected) {
    if (!url) return;
    receiver = selected || (localURL===url.split("#")[0] ? receiver : undefined);
    request?.abort();
    const active = request = new AbortController();
    input.value = url;
    status.dataset.failed="";
    subscription(url);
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
      status.dataset.failed=url;
      if (localURL && localURL===url.split("#")[0]) {
        status.textContent="以下为本机记录，完整讨论请点 GitHub。";
        return;
      }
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
    subscriptions();
    if (localURL) subscription(input.value);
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
