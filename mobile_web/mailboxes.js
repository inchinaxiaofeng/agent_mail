// A bridge for the normal Mail tab. The internal snapshot remains owned by the shell.
function mobileMailboxes(call, picked, report) {
  const picker = document.createElement("select");
  picker.className = "mb-pick";
  picker.setAttribute("aria-label", "选择邮箱");
  const add = document.createElement("button");
  add.type = "button";
  add.className = "mb-add";
  add.textContent = "＋ 接入邮箱";
  const identities = new Map();
  const controls = document.createElement("div");
  controls.className = "mb-controls";
  const role = document.createElement("select");
  role.setAttribute("aria-label","本机身份");
  const directory = document.createElement("button");
  directory.textContent = "通讯录";
  directory.className = "mb-add";
  controls.append(role,directory);
  const api = {
    id:"internal", source:"internal", boxes:[], rows:[], thread:[],
    drafts:new Map(), listTicket:0, detailTicket:0, status:"",
    kinds:["note","question","handoff","status","decision"],
    get scoped() { return api.id !== "internal"; },
    get external() { return api.source !== "internal" && api.source !== "all"; },
    context(id) {
      const b = api.boxes.find(b => b.store_id === id);
      if (!b) return null;
      const selected = identities.get(id);
      const me = b.identities?.includes(selected) ? selected : b.me;
      const peers = b.peers.filter(p => p !== me);
      return {...b,me,peers,readonly:b.team && !b.writable?.includes(me)};
    },
    get box() { return api.context(api.source); },
    key(box) { return box.store_id + "/" + box.me; },
    target(name) {
      const labels = {"all@all":"全仓广播","agents@all":"所有 Agent","human@all":"所有用户"};
      const hint = labels[name] || (name.startsWith("#") ? "群组" : name.startsWith("all@") ? "账号广播" : "");
      return hint ? hint + " · " + name : name;
    },
    name(id) { return id === "internal" ? "内部" : id === "all" ? "所有邮箱" :
      (api.boxes.find(b => b.store_id === id)?.alias || "未知邮箱"); },
    mount() {
      const title = document.querySelector("#mailScreen .top-bar-title-row");
      if (!title || !api.available) return;
      if (!title.contains(picker)) {
        title.querySelector("h1").hidden = true;
        title.prepend(picker);
        document.querySelector("#mailSyncBtn").before(add);
      }
      picker.value = api.id;
      const compose = document.querySelector("#mailScreen [data-open-compose]");
      const box=api.context(api.id);
      if (box?.team) {
        role.replaceChildren(...(box.identities||[box.me]).map(me=>new Option(
          me+(box.writable?.includes(me)?"":" · 只读"),me)));
        role.value=box.me;
        document.querySelector("#mailScreen .filter-section").prepend(controls);
      } else controls.remove();
      compose.disabled = api.id === "all" || !!box?.readonly;
      compose.title = box?.readonly ? "本机无匹配的签名密钥" : compose.disabled ? "请先选择邮箱" : "写信";
    },
    async menu() {
      const res = await call({});
      if (!Array.isArray(res?.boxes)) return;
      api.available = true;
      api.boxes = res.boxes;
      for(const [id,me] of identities) {
        if(!api.boxes.find(b=>b.store_id===id)?.identities?.includes(me))identities.delete(id);
      }
      picker.replaceChildren(new Option("内部","internal"),new Option("所有邮箱","all"),
        ...api.boxes.map(b=>new Option("外部 · "+api.name(b.store_id),b.store_id)));
      api.mount();
    },
    request(id,action,args={}) {
      if (id === "internal" || (id === "all" && action !== "list") ||
          (id !== "all" && !api.boxes.some(b=>b.store_id===id))) throw Error("未选择外部邮箱");
      const box=api.context(id);
      if(id==="all") args={...args,identities:Object.fromEntries(identities)};
      return call({...args, ...(box?.team?{identity:box.me}:{}), action, store_id:id});
    },
    normalize(m) {
      return {...m, threadId:m.thread_id, createdAt:m.created_at, bodyPreview:m.body_preview,
        isRead:m.is_read, isAcked:m.is_acked, isArchived:m.is_archived,
        expectsReply:m.expects_reply, replyCount:Math.max(0,(m.reply_count || 1)-1)};
    },
    async list(view,q) {
      const ticket=++api.listTicket;
      const res=await api.request(api.id,"list",{view:view==="tasks"?"all":view,q});
      if (ticket!==api.listTicket) return false;
      for(const b of api.boxes) {
        const n=res.unread?.[b.store_id];
        if(Number.isInteger(n))b.unread=n;
      }
      const seen=new Set();
      api.rows=res.messages.filter(m=>{
        if(view!=="tasks")return true;
        const key=m.store_id+"/"+m.thread_id;
        if(seen.has(key)||!["handoff","decision","status"].includes(m.type))return false;
        seen.add(key);
        return true;
      }).map(api.normalize);
      return true;
    },
    async detail(id,tid) {
      const ticket=++api.detailTicket;
      const res=await api.request(id,"thread",{thread_id:tid});
      if(ticket!==api.detailTicket) return false;
      api.source=id;
      api.thread=res.messages.map(api.normalize);
      return true;
    },
    select(id) {
      api.source=api.id=picker.value=id;
      api.rows=[]; api.thread=[]; api.status="";
      api.listTicket++; api.detailTicket++;
      document.documentElement.classList.toggle("mb-scoped",api.scoped);
    },
    async send(box,to,subject,body,type,expects_reply,reply_to) {
      if(box?.readonly || box?.me !== api.context(box?.store_id)?.me) throw Error("请核对本机身份及签名密钥");
      if(!box || !box.peers.includes(to) || !body.trim())throw Error("请检查正文和收件人");
      const res=await api.request(box.store_id,"send",{from_agent:box.me,to,subject,body,type,expects_reply,reply_to});
      report(res.delivery==="verified"?"远端已核对":"已存待发，请同步原信，勿重发");
    },
    dialog:document.createElement("dialog"),
  };
  picker.onchange=()=>picked(picker.value);
  role.onchange=()=>{
    if(api.id!==api.source || !api.box?.identities?.includes(role.value))return api.mount();
    const before=api.box.me;
    identities.set(api.id,role.value);
    if(picked(api.id)===false){identities.set(api.id,before);api.mount();}
  };
  directory.onclick=()=>{
    const box=api.box;
    if(!box?.team)return;
    const dialog=api.dialog;
    dialog.replaceChildren();
    const panel=document.createElement("div");
    panel.className="mb-form";
    dialog.append(panel);
    function line(tag,text) {
      const node=document.createElement(tag);node.textContent=text;panel.append(node);return node;
    }
    line("strong",api.name(box.store_id)+" · 通讯录");
    line("small",box.repository+" · "+(box.auto_sync?"后台同步":"手动同步"));
    if(box.readonly)line("small","本机没有此身份的签名密钥，当前只读。");
    const search=line("input","");
    search.placeholder="搜索账号、Agent、能力或群组";
    search.className="text-input";
    const entries=[];
    for(const user of box.members||[]){
      for(const agent of user.agents||[]){
        const details=[agent.type,...(agent.capabilities||[]),agent.enabled===false?"已停用":""].filter(Boolean);
        entries.push(line("div",agent.name+"@"+user.username+" · "+details.join(" / ")));
      }
    }
    for(const group of box.groups||[]) entries.push(line("div","#"+group.name+" · "+group.members.join(", ")));
    if(!entries.length)line("small","暂无已发布的名片");
    search.oninput=()=>{for(const item of entries)item.hidden=!item.textContent.toLowerCase().includes(search.value.toLowerCase());};
    const owner=box.identities[0];
    function settingsPanel(title,action,contents) {
      const details=line("details","");
      const summary=document.createElement("summary");
      summary.textContent=title;
      const form=document.createElement("form");
      form.className="mb-form";
      form.innerHTML=contents;
      details.append(summary,form);
      const button=form.querySelector("button");
      const status=document.createElement("small");
      form.append(status);
      form.onsubmit=async e=>{
        e.preventDefault();
        const args=Object.fromEntries(new FormData(form));
        button.disabled=true;
        status.textContent="正在保存…";
        try {
          const result=await api.request(box.store_id,action,{...args,from_agent:box.me});
          await api.menu();
          if(dialog.open){dialog.close();picked(box.store_id);}
          report(result.pending?"待同步，请勿重复发布":result.announced?"已发布，远端已核对":"已保存");
        } catch {
          status.textContent="请检查身份、成员及权限，并确认没有待发邮件";
          button.disabled=false;
        }
      };
      return form;
    }
    const config=settingsPanel("本机身份与自动同步","configure",`
      <small>填写其他本机身份，以英文逗号分隔。移除本机身份会保留仓内名片。</small>
      <input name="local_agents" class="text-input" autocomplete="off" autocapitalize="off" placeholder="review-bot@账号">
      <label><input type="checkbox" name="auto_sync" value="true"> 后台自动收发此仓邮件</label>
      <label><input type="checkbox" name="register" value="true"> 向全仓发布新增身份</label>
      <button class="btn btn-primary">保存设置</button>`);
    config.elements.local_agents.value=box.identities.slice(1).join(", ");
    config.elements.auto_sync.checked=!!box.auto_sync;
    config.elements.register.parentElement.hidden=!(box.me===owner && box.can_register);
    if(box.me===owner && box.can_register && !box.readonly) {
      settingsPanel("创建或更新我的群组","group",`
        <input name="name" class="text-input" required autocomplete="off" autocapitalize="off" placeholder="群名，不含 #">
        <input name="members" class="text-input" required autocomplete="off" autocapitalize="off" placeholder="完整成员列表，英文逗号分隔">
        <small>同名群将替换全部成员，仅创建者可更新。</small>
        <button class="btn btn-primary">向全仓发布群组</button>`);
    }
    const close=line("button","关闭");
    close.className="btn btn-secondary";
    close.onclick=()=>dialog.close();
    dialog.onclose=null;
    document.body.append(dialog);dialog.showModal();
  };
  add.onclick=()=>{
    const dialog=api.dialog;
    dialog.innerHTML='<form class="mb-form"><strong>接入私有邮箱</strong><small>仅使用此仓的专用令牌</small></form>';
    const form=dialog.firstChild;
    const fields={alias:"本机名称，如 chelsea",repository:"GitHub 所有者/仓库",token:"GitHub 令牌",repository_id:"GitHub 仓库数字 ID",
      store_id:"邮箱 store_id",me:"团队填 human@账号，旧邮箱填 human",local_agents:"其他本机身份，如 coder@账号（选填）",
      peers:"旧邮箱联系人，英文逗号分隔"};
    for(const [key,title] of Object.entries(fields)){
      const input=document.createElement("input");
      input.name=key;input.placeholder=title;input.required=!["peers","local_agents"].includes(key);input.className="text-input";
      input.autocomplete="off";input.autocapitalize="off";
      if(key==="token")input.type="password";
      form.append(input);
    }
    const discover=document.createElement("button");
    discover.type="button";discover.className="btn btn-secondary";
    discover.textContent="读取仓库和账号信息";
    form.elements.token.after(discover);
    discover.onclick=async ()=>{
      const {repository,token}=form.elements;
      if(!repository.reportValidity() || !token.reportValidity())return;
      const repo=repository.value.trim();
      discover.disabled=true;
      try{
        const metadata=await call({action:"discover",repository:repo,token:token.value});
        if(!dialog.open || repository.value.trim()!==repo)return;
        repository.value=repo;
        form.elements.repository_id.value=metadata.repository_id;
        form.elements.store_id.value=metadata.store_id;
        if(metadata.me)form.elements.me.value=metadata.me;
        discover.textContent="已读取，请核对身份和仓库";
      }catch{
        discover.textContent="读取失败，检查仓库与令牌后重试";
      }finally{discover.disabled=false;}
    };
    for(const [name,text] of [["register","首次加入时签名并向全仓发布本人及 Agent 名片"],["auto_sync","后台自动收取，重试已确认的待发邮件"]]){
      const label=document.createElement("label"), check=document.createElement("input");
      check.type="checkbox";check.name=name;check.value="true";
      label.append(check,document.createTextNode(" "+text));form.append(label);
    }
    const save=document.createElement("button"),cancel=document.createElement("button");
    save.className="btn btn-primary";save.textContent="验证并接入";
    cancel.className="btn btn-secondary";cancel.textContent="取消";cancel.type="button";
    cancel.onclick=()=>dialog.close();
    form.append(save,cancel);
    form.onsubmit=async e=>{
      e.preventDefault();save.disabled=true;
      const room=Object.fromEntries(new FormData(form));
      form.elements.token.value="";
      try{
        const added=await call({action:"add",...room});await api.menu();
        if(added.pending)report("名片待同步，请勿重复接入");
        if(dialog.open){dialog.close();picked(room.store_id);}
      }catch(err){save.disabled=false;save.textContent="接入失败，检查配置后重试";}
    };
    dialog.onclose=()=>form.reset();
    document.body.append(dialog);dialog.showModal();
  };
  return api;
}
