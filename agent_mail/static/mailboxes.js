// Mailbox transport and selection. The mail list, thread and composers belong to app.js.
function createMailboxes(api, onSelect, onMount) {
  const picker = document.createElement("select");
  picker.className = "mb-pick";
  picker.setAttribute("aria-label", "选择邮箱");
  let boxes = [], internalReviews = null, internalHistory = [], latestRefresh;
  const active = new Map();
  const labels = { internal: "内部", all: "所有邮箱" };
  const mb = {
    picker, id: "internal", source: "internal", drafts: new Map(), sending: new Set(),
    internalContactNotes: {}, roomUnread: 0,
    allBoxes() { return boxes; },
    observed(id = mb.id) {
      return !!boxes.find(b => b.store_id === id)?.observe;
    },
    name(id) {
      const alias = boxes.find(b => b.store_id === id)?.alias;
      return labels[id] || (alias === "chelsea" ? "Chelsea" : ["de", "ppt"].includes(alias) ? alias.toUpperCase() : alias || "已停用");
    },
    backendLabel(box) {
      if (!box) return "";
      if (box.transport_kind === "http-sqlite" && box.endpoint) return box.endpoint;
      return box.repository || "";
    },
    context(id, persona) {
      if (id === "internal") return { id, me: mb.id === "all" ? "human" : persona };
      const box = boxes.find(b => b.store_id === id);
      if (!box) throw Error("邮箱已停用，请重新选择");
      const identities = box.team ? box.identities || [box.me] : [box.me];
      const selected = mb.id === "all" ? box.me : active.get(id);
      const me = identities.includes(selected) ? selected : box.me;
      const peers = box.team ? (box.identity_peers?.[me] || box.peers).filter(p => p !== me) : box.peers;
      return { ...box, id, me, peers, identities, name: mb.name(id), owner: box.me };
    },
    selectIdentity(id, identity) {
      const ctx = mb.context(id);
      if (!ctx.team || !ctx.identities.includes(identity)) throw Error("请选择已挂载的身份");
      active.set(id, identity);
    },
    deliveryScopes(persona) {
      if (mb.id === "internal" && persona !== "human") return [];
      if (mb.id !== "internal" && mb.id !== "all") {
        const current = mb.context(mb.id);
        if (current.me !== current.owner || current.observe) return [];
      }
      const scopes = [];
      if (internalReviews) {
        scopes.push({ id: "internal", owner: "human", reviews: internalReviews, history: internalHistory, receivers: [] });
      }
      for (const box of boxes) {
        if (!box.team || box.observe || !box.me.startsWith("human@")) continue;
        if (!box.live_receivers && !box.reviews) continue;
        scopes.push({ id: box.store_id, owner: box.me, reviews: box.reviews || [], history: box.review_history || [], clients: box.clients || [], receivers: box.live_receivers || [] });
      }
      return scopes;
    },
    refresh() {
      // A waking panel can start an overview poll while Glass Island opens
      // reviews. Wait for the winning request before drawing either view.
      const update = api("/api/mailboxes").then(
        data => update === latestRefresh ? mb.applyMailboxes(data) : latestRefresh,
        err => {
          if (update !== latestRefresh) return latestRefresh;
          throw err;
        }
      );
      latestRefresh = update;
      return update;
    },
    applyMailboxes(data) {
      const previous = boxes.find(b => b.store_id === mb.id);
      const previousMe = previous && mb.context(mb.id).me;
      boxes = data.boxes;
      mb.internalContactNotes = data.internal_contact_notes || {};
      mb.inviteAlerts = data.invite_alerts || [];
      internalReviews = data.internal_reviews;
      internalHistory = data.internal_history || [];
      const current = boxes.find(b => b.store_id === mb.id);
      if (previous && current && (previousMe !== mb.context(mb.id).me || !!current.observe !== !!previous.observe)) {
        onSelect(mb.id, mb.context(mb.id).me);
      }
      window.amExternalUnread = boxes.reduce((n, b) => n + b.unread, 0);
      mb.roomUnread = Math.max(0, Number(data.room_unread || 0));
      window.amRoomUnread = mb.roomUnread;
      window.amUpdateRoomBadge?.(mb.roomUnread);
      if (mb.id !== "internal" && mb.id !== "all" && !boxes.some(b => b.store_id === mb.id)) {
        picker.disabled = false;
        onSelect("internal");
      }
      const canMount = !window.amFixture && data.can_mount === true;
      if (!boxes.length && !canMount) { picker.remove(); return; }
      const choices = [new Option("内部", "internal"), new Option("所有邮箱", "all")];
      for (const b of boxes) {
        const prefix = b.observe ? "只读 · " : b.team ? "团队 · " : "外部 · ";
        choices.push(new Option(prefix + mb.name(b.store_id), b.store_id));
      }
      if (canMount) choices.push(new Option("＋ 接入邮箱", "mount"));
      if (Array.from(picker.options).map(o => o.value+o.text).join() !== choices.map(o => o.value+o.text).join()) {
        picker.replaceChildren(...choices);
        picker.value = mb.id;
      }
      if (!picker.isConnected) document.getElementById("mailbox-switch").append(picker);
      // The WebKit title bar may be injected before or after DOMContentLoaded.
      const role = document.querySelector("#am-bar .am-role");
      if (role && role.nextElementSibling !== picker) role.after(picker);
    },
    counts(internal) {
      const result = { ...(mb.id === "all" || mb.id === "internal" ? internal : {}) };
      for (const b of boxes) {
        if (mb.id !== "all" && mb.id !== b.store_id) continue;
        const counts = b.counts_by_identity?.[mb.context(b.store_id).me] || b;
        for (const key of ["attention", "unread", "total_messages"])
          result[key] = (result[key] || 0) + (counts[key] || 0);
      }
      return result;
    },
    request(id, action, args = {}) {
      if ((id === "internal" && !["contact-note", "channels", "channel-threads"].includes(action)) || (id === "all" && !["list", "mark-all-read"].includes(action)))
        throw Error("请选择目标邮箱");
      const ctx = id === "all" || id === "internal" || ["mount", "discover"].includes(action) ? null : mb.context(id);
      if (ctx?.observe && ["send", "register-agent", "group", "create-channel", "update-profile"].includes(action)) throw Error("本机只读");
      const scoped = ctx?.team ? { identity: ctx.me } : {};
      if (args.identity && args.identity !== ctx?.me) throw Error("当前邮箱身份已变更，请重新打开");
      return api("/api/mailboxes", {
        method: "POST", headers: { "X-Amail": "mailboxes" },
        body: { ...scoped, ...args, store_id: id, action },
      });
    },
    async send(ctx, message) {
      const { subject, body, type, expects_reply, reply_to, to } = message;
      const current = mb.context(ctx.id);
      if (ctx.me !== current.me || !current.peers.includes(to)) throw Error("收发身份已变更，请重新选择");
      if (!ctx.peers.includes(to) || !body.trim()) throw Error("请选择收件人并填写正文");
      return mb.request(ctx.id, "send", {
        subject, body, type, expects_reply, reply_to, to, from_agent: ctx.me,
      });
    },
    save(key, draft) {
      if (draft) mb.drafts.set(key, draft);
      else mb.drafts.delete(key);
      window.amBoxDraft = mb.drafts.size > 0;
    },
  };
  picker.onchange = () => {
    if (picker.value !== "mount") return onSelect(picker.value);
    picker.value = mb.id;
    onMount();
  };
  return mb;
}
