// Mailbox transport and selection. The mail list, thread and composers belong to app.js.
function createMailboxes(api, onSelect) {
  const picker = document.createElement("select");
  picker.className = "mb-pick";
  picker.setAttribute("aria-label", "选择邮箱");
  let boxes = [], epoch = 0;
  const labels = { internal: "内部", all: "所有邮箱" };
  const mb = {
    picker, id: "internal", source: "internal", drafts: new Map(), sending: new Set(),
    name(id) {
      const alias = boxes.find(b => b.store_id === id)?.alias;
      return labels[id] || (alias === "chelsea" ? "Chelsea" : alias || "已停用");
    },
    context(id, persona) {
      if (id === "internal") return { id, me: mb.id === "all" ? "human" : persona };
      const box = boxes.find(b => b.store_id === id);
      if (!box) throw Error("邮箱已停用，请重新选择");
      return { id, me: box.me, peers: box.peers, name: mb.name(id), repository: box.repository };
    },
    async refresh() {
      const ticket = ++epoch;
      const data = await api("/api/mailboxes");
      if (ticket !== epoch) return;
      boxes = data.boxes;
      window.amExternalUnread = boxes.reduce((n, b) => n + b.unread, 0);
      if (mb.id !== "internal" && mb.id !== "all" && !boxes.some(b => b.store_id === mb.id)) {
        picker.disabled = false;
        onSelect("internal");
      }
      if (!boxes.length) { picker.remove(); return; }
      const choices = [new Option("内部", "internal"), new Option("所有邮箱", "all")];
      for (const b of boxes) choices.push(new Option("外部 · " + mb.name(b.store_id), b.store_id));
      if (Array.from(picker.options).map(o => o.value+o.text).join() !== choices.map(o => o.value+o.text).join()) {
        picker.replaceChildren(...choices);
        picker.value = mb.id;
      }
      if (!picker.isConnected) document.querySelector(".topbar-right").prepend(picker);
      // The WebKit title bar may be injected before or after DOMContentLoaded.
      const role = document.querySelector("#am-bar .am-role");
      if (role && role.nextElementSibling !== picker) role.after(picker);
    },
    counts(internal) {
      const result = { ...(mb.id === "all" || mb.id === "internal" ? internal : {}) };
      for (const b of boxes) {
        if (mb.id !== "all" && mb.id !== b.store_id) continue;
        for (const key of ["attention", "unread", "total_messages"])
          result[key] = (result[key] || 0) + (b[key] || 0);
      }
      return result;
    },
    request(id, action, args = {}) {
      if (id === "internal" || (id === "all" && action !== "list"))
        throw Error("请选择目标邮箱");
      return api("/api/mailboxes", {
        method: "POST", headers: { "X-Amail": "mailboxes" },
        body: { ...args, store_id: id, action },
      });
    },
    async send(ctx, message) {
      const { subject, body, type, expects_reply, reply_to, to } = message;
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
  picker.onchange = () => onSelect(picker.value);
  return mb;
}
