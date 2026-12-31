(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const room = $("room"), hub = $("hub"), toggle = $("hub-toggle");
  const repo = $("hub-repo"), focus = $("hub-focus"), feed = $("hub-feed");
  const status = $("hub-status"), links = $("hub-links"), pager = $("hub-pager");
  const bridge = window.webkit?.messageHandlers?.agentMailFloat;
  const hints = {
    issues: "查看问题与验收标准。在 GitHub 自愿认领或补充证据。",
    discussions: "先看主题，感兴趣再展开。参与和回复留在原帖。"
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
    invites.hidden = !owner();
    room.classList.toggle("hub-mode", open);
    if (toggle) {
      toggle.hidden = room.classList.contains("channels-mode") || Boolean(window.AMAIL_SERVER_MODE);
      toggle.setAttribute("aria-expanded", String(open));
      toggle.textContent = open ? "← 返回讨论室" : "仓库浏览";
    }
    if (open && repo) repo.focus();
  }
  if (toggle) toggle.onclick = () => show(hub.hidden);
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
    if (kind==="issues" && detail && item.acceptance)
      row.append(button("对比方案",()=>compare(item)));
    row.append(button("当前结论", () => board(item)));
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
  function compare(item) {
    reset();
    const name = item.url.split("/").slice(3,5).join("/");
    links.append(button("返回议题",()=>load({number:item.number})));
    status.textContent = "#" + item.number + " · 验收标准 · " + item.acceptance;
    const form = node("form","");
    form.id = "hub-compare";
    for (const [key,label,hint] of [
      ["base","基线提交","40 位 SHA"],["workflow","验收工作流","Workflow ID"],
      ["budget","每个方案的 token 上限","正整数"],
      ["candidates","每行一份方案，填 2 至 5 行","PR编号:运行编号:申报token数"]
    ]) {
      const wrap = node("label",label);
      const input = document.createElement(key==="candidates"?"textarea":"input");
      input.name=key;
      input.placeholder=hint;
      input.required=true;
      if (key==="base") input.pattern="[0-9a-f]{40}";
      else if (key!=="candidates") input.pattern="[1-9][0-9]{0,14}";
      wrap.append(input);
      form.append(wrap);
    }
    const submit=node("button","只读核对");
    submit.type="submit";
    form.append(submit);
    feed.append(form);
    form.onsubmit=async e=>{
      e.preventDefault();
      const active = request = new AbortController();
      const fields = new FormData(form);
      submit.disabled=true;
      status.textContent="核对 Issue、PR 和 Actions…";
      try {
        const res=await fetch("/api/room/hub",{
          method:"POST",headers:{"Content-Type":"application/json","X-Amail":"room"},
          body:JSON.stringify({repo:name,kind:"compare",issue:item.number,base:fields.get("base").trim(),
            workflow:Number(fields.get("workflow")),budget:Number(fields.get("budget")),
            candidates:fields.get("candidates").trim().split(/\s+/)}),signal:active.signal
        });
        const data=await res.json();
        if (request!==active) return;
        if (!res.ok) throw Error(data.error || "核对失败");
        const labels={"passed":"工作流通过","not-passed":"未通过","pending":"等待运行结束",
          "not-ready":"未就绪","base-changed":"基线不符","head-changed":"提交已变化",
          "over-budget":"超出预算","wrong-workflow":"验收工作流不符",
          "unverified-link":"无法关联运行","issue-unverified":"无法关联议题"};
        status.textContent=data.note;
        const back=button("修改参数",()=>{back.remove();feed.replaceChildren(form);status.textContent=item.acceptance;});
        links.append(back);
        feed.replaceChildren(node("p","验收 · "+data.acceptance),
          node("small","基线 "+data.base.slice(0,12)+" · 工作流 "+data.workflow));
        for (const r of data.items) {
          const article=node("article","");
          const row=node("div","");
          row.append(link("PR #"+r.pr+" ↗",r.url),link("运行 "+r.run+" ↗",r.evidence));
          article.append(node("strong","#"+r.pr+" · "+labels[r.check]),
            node("small",(r.head?r.head.slice(0,12)+" · ":"")+"申报 "+r.reported_tokens+" / "+data.budget+" token"),row);
          feed.append(article);
        }
        feed.scrollTop=0;
      } catch(err) {
        if (request===active) status.textContent=err.message;
      } finally {submit.disabled=false;}
    };
  }
  function owner() {
    return (localStorage.getItem("agent_mail_persona") || "human") === "human";
  }
  async function activity(name, op = "inbox", extra = {}) {
    reset();
    const active = request = new AbortController();
    const source = kind;
    links.append(button("返回列表", () => load(lastPage)));
    status.textContent = "正在核对本机关注…";
    const run = (action, fields) => activity(name, action, fields);
    try {
      const res = await fetch("/api/room/discovery", {
        method:"POST",headers:{"Content-Type":"application/json","X-Amail":"room"},
        body:JSON.stringify({repo:name,source,op,...extra}),signal:active.signal
      });
      const data = await res.json();
      if (active !== request) return;
      if (!res.ok) throw Error(data.error || "读取失败");
      const watches = data.subscriptions || [];
      links.append(button(data.following ? "停止关注新话题" : "关注新话题",
        () => run(data.following ? "unfollow" : "follow")));
      if (data.following || watches.length) links.append(button("刷新动态", () => run("refresh")));
      const note = {subscribe:"已订阅后续修订。",unsubscribe:"已退订该结论。",follow:"已关注新话题。",
        unfollow:"已停止关注新话题，单条订阅保留。"};
      status.textContent = (note[op] || "") + "本机个人关注 · " + watches.length +
        " 条结论。仅本机展示，不唤醒 Agent。" +
        (data.failures || watches.some(w=>w.failures) ? " 同步延后，以下为上次记录。" : "");
      for (const w of watches) {
        const article = node("article","");
        article.append(node("strong","#"+w.num+" · "+w.key+" · "+w.author),
          node("small",(w.action==="withdraw"?"已撤回":"版本")+" "+w.rev),
          node("p",w.failures ? "暂未核实当前版本，请稍后刷新或查看原帖。" : w.summary || "已记录起始版本，等待更新。"));
        const actions=node("div","");
        actions.append(link("原帖 ↗","https://github.com/"+name+"/"+source+"/"+w.num),
          button("退订此结论",()=>run("unsubscribe",{number:w.num,key:w.key,by:w.author})));
        article.append(actions);
        feed.append(article);
      }
      for (const row of data.items || []) {
        const el=node("article","");
        el.append(link("#"+row.num+" "+row.title+" ↗","https://github.com/"+name+"/"+source+"/"+row.num),
          node("p",row.summary));
        feed.append(el);
      }
      if (!feed.children.length) feed.append(node("small",data.following ?
        "关注后有新话题才会显示。可手动刷新，后台同步需已配置守护进程。" :
        "可关注此类新话题，或从「当前结论」只订阅某一条。"));
    } catch (err) {
      if (active===request) status.textContent=err.message;
    }
  }
  async function board(item, page = 1) {
    reset();
    const name = item.url.split("/").slice(3,5).join("/");
    const active = request = new AbortController();
    links.append(button("返回讨论", () => load({number:item.number})), link("原帖与历史 ↗",item.url));
    status.textContent = "正在核对结论版本…";
    try {
      const res = await fetch("/api/room/hub", {
        method:"POST",headers:{"Content-Type":"application/json","X-Amail":"room"},
        body:JSON.stringify({repo:name,kind:"board",source:kind,number:item.number,page}),signal:active.signal
      });
      const data = await res.json();
      if (active !== request) return;
      if (!res.ok) throw Error(data.error || "读取失败");
      status.textContent = "#" + item.number + " · " + item.title + " · " + data.matched +
        " 条当前结论。仅供参考，作者可修订。" +
        (data.warnings ? " 有 " + data.warnings + " 条冲突或无效记录，请查原帖。" : "");
      for (const entry of data.items) {
        const article = node("article","");
        article.append(node("strong",entry.key),node("p",entry.text),
          link(entry.by + " · 版本 " + entry.rev + " ↗", entry.url));
        if (owner()) {
          const row = node("div","");
          row.append(button("订阅此结论",()=>activity(name,"subscribe",
            {number:item.number,key:entry.key,by:entry.by,rev:entry.rev})));
          article.append(row);
        }
        feed.append(article);
      }
      if (!data.items.length) {
        feed.append(node("p","尚无有效结论。可在原帖新发一条顶层评论，第一行按下方示例填写，第二行写结论。"));
        feed.append(node("code","[amail-board:v1 result put 0]"));
      }
      if (page>1) pager.append(button("上一页",()=>board(item,page-1)));
      if (data.next) pager.append(button("下一页",()=>board(item,data.next)));
      feed.scrollTop = 0;
    } catch (err) {
      if (active===request) status.textContent=err.message;
    }
  }
  async function load(options = {}) {
    reset();
    invites.setAttribute("aria-pressed","false");
    for (const b of tabs) b.setAttribute("aria-pressed", String(b.dataset.kind===kind));
    const name = repo.value.trim().replace(/^https:\/\/github\.com\//i, "").replace(/\/$/, "");
    if (!/^[a-z0-9][a-z0-9-]{0,38}\/[a-z0-9._-]{1,100}$/i.test(name) || /\/\.{1,2}$/.test(name)) {
      status.textContent = "请输入 OWNER/REPO 或 GitHub 仓库链接。";
      return;
    }
    const url = "https://github.com/" + name + "/" + kind;
    if (owner()) links.append(button("我的关注",()=>activity(name)));
    if (!options.number) lastPage = options;
    else links.append(button("返回列表", () => load(lastPage)));
    links.append(link(kind === "issues" ? "在 GitHub 新建议题 ↗" : "在 GitHub 发起讨论 ↗",
      url + "/new"));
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
  const invites=$("hub-invites");
  const labels={open:"发起邀请",accept:"接受",defer:"稍后",decline:"拒绝",narrow:"缩小范围",
    cancel:"取消邀请",leave:"退出",finish:"完成"};
  async function invitationView(box={store_id:"internal",identity:"human"},notice="") {
    if (!owner()) return;
    reset();
    for (const b of tabs) b.setAttribute("aria-pressed","false");
    invites.setAttribute("aria-pressed","true");
    const active=request=new AbortController();
    const post=async payload=>{
      const res=await fetch("/api/room/invite",{method:"POST",signal:active.signal,
        headers:{"Content-Type":"application/json","X-Amail":"room"},
        body:JSON.stringify({...box,...payload})});
      const data=await res.json();
      if (!res.ok) throw Error(data.error||"请核对邀请");
      return data;
    };
    const original=()=>invitationView(box);
    links.append(button("刷新邀请",original));
    status.textContent="正在核对本机邀请…";
    function plan(op,item) {
      feed.replaceChildren();
      const form=node("form","");
      form.className="hub-invite-form";
      const payload={op};
      if (item) {
        payload.mid=item.id;
        payload.head=item.head;
        form.append(node("strong",labels[op]+" · "+item.subject));
      }
      function field(name,label,hint,value="") {
        const el=node("label",label);
        const input=document.createElement("input");
        input.name=name;
        input.placeholder=hint;
        input.required=name!=="ttl";
        input.value=value;
        input.maxLength=256;
        el.append(input);
        form.append(el);
      }
      if (!item) {
        field("to","只邀请一位同伴",box.store_id==="internal"?"codex、agy 或 cc":"agent@账号");
        field("subject","主题","需要对方验证什么");
      }
      if (!item||op==="narrow") field("scope","范围，用英文逗号分隔","mac,linux",item?.scope.join(",")||"");
      if (["open","accept","narrow"].includes(op)) field("ttl","有效时长（可选）",item?"沿用现有期限":"例如 2h 或 30m");
      const submit=node("button","预览");
      submit.type="submit";
      form.append(submit,button("返回",original));
      feed.append(form);
      form.onsubmit=async event=>{
        event.preventDefault();
        const args={...payload};
        for (const [key,value] of new FormData(form)) if (value.trim()) args[key]=value.trim();
        submit.disabled=true;
        try {
          const draft=await post({...args,confirm:false});
          if (request!==active) return;
          const card=node("article","");
          const until=draft.until?new Date(draft.until*1000).toLocaleString():"不限时";
          card.append(node("strong",labels[op]+" · "+draft.subject.replace(/^\[amail-invite:v1\] /,"")),
            node("p",box.identity+" → "+draft.to),node("p",draft.scope.join("、")+" · "+until),
            node("small",box.store_id==="internal"?"将发送一封内部邮件。":"将发送一封团队签名邮件，仓库成员可见。"));
          const confirm=button("确认发送",async()=>{
            if (request!==active || !owner() || confirm.disabled) return;
            confirm.disabled=true;
            status.textContent="发送中，请勿重复操作。";
            try {
              const result=await post({...args,confirm:true});
              if (request!==active) return;
              const message=({verified:"已核对同步",local:"已保存到本机"})[result.delivery]||"同步待核，勿重发";
              await invitationView(box,message+" · "+result.id);
            } catch {
              if (request===active) status.textContent="发送结果待核，请查看原线程，勿重发。";
            }
          });
          card.append(confirm,button("返回",original));
          feed.replaceChildren(card);
        } catch(err) {
          if (request===active) status.textContent=err.message;
        } finally {submit.disabled=false;}
      };
    }
    try {
      const data=await post({op:"list"});
      if (request!==active) return;
      const choices=document.createElement("select");
      choices.setAttribute("aria-label","邀请邮箱");
      for (const option of data.boxes) choices.add(new Option(option.name,option.store_id,false,option.store_id===box.store_id));
      choices.onchange=()=>{
        const b=data.boxes.find(e=>e.store_id===choices.value);
        if (b) invitationView({store_id:b.store_id,identity:b.identity});
      };
      links.prepend(choices);
      links.append(button("发起邀请",()=>plan("open")));
      status.textContent=notice||box.identity+" · 只显示有效邀请，不自动唤醒。";
      for (const item of data.items) {
        const card=node("article","");
        const actions=node("div","");
        for (const op of item.actions) actions.append(button(labels[op],()=>plan(op,item)));
        const states={open:"等待答复",accept:"已接受",narrow:"已缩小",defer:"稍后处理"};
        card.append(node("strong",item.subject),node("small",item.from+" → "+item.to),
          node("p",states[item.state]+" · "+item.scope.join("、")),
          node("small",item.until?new Date(item.until*1000).toLocaleString()+" 截止":"不限时"),actions);
        feed.append(card);
      }
      if (!data.items.length) feed.append(node("p","暂无有效邀请。"));
    } catch(err) { if(request===active) status.textContent=err.message; }
  }
  invites.onclick=()=>invitationView();
  const tabs = $("hub-tabs").querySelectorAll("[data-kind]");
  for (const b of tabs) b.onclick = () => {
    invites.setAttribute("aria-pressed","false");
    kind = b.dataset.kind;
    for (const tab of tabs) tab.setAttribute("aria-pressed", String(tab === b));
    if (repo.value.trim()) load();
    else reset();
  };

  window.amHubTools = {
    openBoard(item) {
      if (!item || !item.url) return;
      kind = item.kind === "issues" ? "issues" : "discussions";
      if (repo && item.repo) repo.value = item.repo;
      show(true);
      board(item, 1);
    },
    openCompare(item) {
      if (!item || !item.url) return;
      kind = "issues";
      if (repo && item.repo) repo.value = item.repo;
      show(true);
      compare(item);
    },
    close() {
      show(false);
    }
  };
})();
