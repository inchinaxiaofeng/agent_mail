// A bridge for the normal Mail tab. The internal snapshot remains owned by the shell.
function mobileMailboxes(call, picked, report) {
  const picker = document.createElement("select");
  picker.className = "mb-pick";
  picker.setAttribute("aria-label", "选择邮箱");
  const add = document.createElement("button");
  add.type = "button";
  add.className = "mb-add";
  add.textContent = "＋ 接入邮箱";
  const api = {
    id:"internal", source:"internal", boxes:[], rows:[], thread:[],
    drafts:new Map(), listTicket:0, detailTicket:0, status:"",
    kinds:["note","question","handoff","status","decision"],
    get scoped() { return api.id !== "internal"; },
    get external() { return api.source !== "internal" && api.source !== "all"; },
    get box() { return api.boxes.find(b => b.store_id === api.source); },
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
      compose.disabled = api.id === "all";
      compose.title = compose.disabled ? "请先选择邮箱" : "写信";
    },
    async menu() {
      const res = await call({});
      if (!Array.isArray(res?.boxes)) return;
      api.available = true;
      api.boxes = res.boxes;
      picker.replaceChildren(new Option("内部","internal"),new Option("所有邮箱","all"),
        ...api.boxes.map(b=>new Option("外部 · "+api.name(b.store_id),b.store_id)));
      api.mount();
    },
    request(id,action,args={}) {
      if (id === "internal" || (id === "all" && action !== "list") ||
          (id !== "all" && !api.boxes.some(b=>b.store_id===id))) throw Error("未选择外部邮箱");
      return call({...args, action, store_id:id});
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
      if(!box || !box.peers.includes(to) || !body.trim())throw Error("请检查正文和收件人");
      const res=await api.request(box.store_id,"send",{from_agent:box.me,to,subject,body,type,expects_reply,reply_to});
      report(res.delivery==="verified"?"远端已核对":"已存待发，请同步原信，勿重发");
    },
    dialog:document.createElement("dialog"),
  };
  picker.onchange=()=>picked(picker.value);
  add.onclick=()=>{
    const dialog=api.dialog;
    dialog.innerHTML='<form class="mb-form"><strong>接入私有邮箱</strong><small>仅使用此仓的专用令牌</small></form>';
    const form=dialog.firstChild;
    const fields={alias:"本机名称，如 chelsea",repository:"GitHub 所有者/仓库",repository_id:"GitHub 仓库数字 ID",
      store_id:"邮箱 store_id",me:"我的身份，如 human",peers:"联系人，英文逗号分隔",token:"GitHub 令牌"};
    for(const [key,title] of Object.entries(fields)){
      const input=document.createElement("input");
      input.name=key;input.placeholder=title;input.required=true;input.className="text-input";
      input.autocomplete="off";input.autocapitalize="off";
      if(key==="token")input.type="password";
      form.append(input);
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
        await call({action:"add",...room});await api.menu();
        if(dialog.open){dialog.close();picked(room.store_id);}
      }catch(err){save.disabled=false;save.textContent="接入失败，检查配置后重试";}
    };
    dialog.onclose=()=>form.reset();
    document.body.append(dialog);dialog.showModal();
  };
  return api;
}
