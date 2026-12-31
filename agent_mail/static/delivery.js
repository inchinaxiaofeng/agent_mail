// Local owner controls. Never interpret subjects, addresses or bodies as markup.
function deliveryControls(mail, {
  apiRequest, openModal, closeModal, closeMobileSidebar, showToast, openReviewThread, persona, formatExactTime,
}) {
  const $ = id => document.getElementById(id);
  let pending = false, currentOnly = false, tab = "active", watching = null;
  const scopes = () => mail.deliveryScopes(persona()).filter(scope => !currentOnly || scope.id === mail.id);

  function element(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text) el.textContent = text;
    return el;
  }

  function button(text, cls, action) {
    const el = element("button", "btn btn-subtle btn-xs " + cls, text);
    el.type = "button";
    el.onclick = action;
    return el;
  }

  let reminder, nextReminder = 0, previousResults;
  const ready = row => ["assigned", "followed"].includes(row.state) && row.has_result === true;
  const countText = count => count > 99 ? "99+" : String(count);

  function resultCount(visible) {
    const results = new Set();
    let newlyFollowed = false;
    for (const scope of visible) for (const row of scope.reviews.filter(ready)) {
      const key = [scope.id, row.identity, row.id, row.state, row.turn_id || row.version].join("/");
      results.add(key);
      if (row.state === "followed" && previousResults && !previousResults.has(key)) newlyFollowed = true;
    }
    if (newlyFollowed) {
      showToast("原会话已返回跟进结论，请查看待确认邮件。", "warn");
    } else if (previousResults && [...results].some(key => !previousResults.has(key))) {
      showToast("Agent 已返回处理结果，请查看待确认邮件。", "warn");
    }
    previousResults = visible.length ? results : null;
    return results.size;
  }
  function scheduleReminders(visible) {
    clearTimeout(reminder);
    const deadlines = visible.flatMap(scope => (scope.history || [])
      .filter(row => row.state === "snoozed").map(row => row.remind_at * 1000));
    const due = visible.some(scope => scope.reviews.some(row =>
      row.state === "due" && row.remind_at * 1000 >= nextReminder));
    if (nextReminder && nextReminder <= Date.now() && due) {
      showToast("稍后处理的邮件已到提醒时间，请查看待审。");
    }
    nextReminder = deadlines.length ? Math.min(...deadlines) : 0;
    if (nextReminder) reminder = setTimeout(checkReminders, Math.max(1000, nextReminder - Date.now() + 100));
  }

  async function checkReminders() {
    if (!nextReminder || document.hidden) return;
    if (pending) {
      reminder = setTimeout(checkReminders, 1500);
      return;
    }
    try {
      await reload();
      if (!$("modal-reviews").hidden && $("review-detail").hidden && !pending) reviews();
    } catch {
      reminder = setTimeout(checkReminders, 15000);
    }
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && nextReminder && nextReminder <= Date.now()) checkReminders();
  });

  // Keep the way back to the human view discoverable without exposing its queue.
  function reviewHint() {
    if (mail.id === "internal" && persona() !== "human") return "请在顶部把身份切回 human，再查看待审。";
    if (mail.id === "all" || mail.id === "internal") return "";
    const box = mail.context(mail.id);
    return box.team && !box.observe && box.me !== box.owner && box.owner.startsWith("human@") &&
      box.identities.includes(box.owner) ? "请在收件列表把团队身份切回 human，再查看待审。" : "";
  }
  const bindings = scope => (scope.clients || []).filter(row =>
    row.client === "desktop" || (row.client === "cli" && !["agy-live", "codex-live"].includes(row.adapter)));

  function refresh() {
    const visible = mail.deliveryScopes(persona());
    scheduleReminders(visible);
    const count = visible.reduce((n, scope) => n + scope.reviews.length, 0);
    const confirmations = resultCount(visible);
    const receivers = visible.flatMap(scope => scope.receivers);
    const enabled = receivers.filter(row => row.enabled && !row.expired).length;
    const badge = $("review-alert"), hint = visible.length ? "" : reviewHint();
    $("btn-reviews").hidden = !visible.length;
    badge.hidden = !visible.length && !hint;
    badge.classList.toggle("has-items", count > 0);
    badge.classList.toggle("has-results", confirmations > 0);
    badge.dataset.confirmCount = String(confirmations);
    badge.title = hint || "所有邮箱 · 待审 " + count + " 封" +
      (confirmations ? " · 其中待确认 " + confirmations + " 封" : "") + " · 查看审查记录";
    badge.setAttribute("aria-haspopup", hint ? "false" : "dialog");
    const total = $("review-alert-count");
    total.hidden = !visible.length;
    const label = countText(count);
    if (total.textContent !== label) total.textContent = label;
    const resultBadge = $("review-alert-confirm");
    resultBadge.hidden = !confirmations;
    const text = confirmations ? "待确认 " + countText(confirmations) : "";
    if (resultBadge.textContent !== text) resultBadge.textContent = text;
    $("btn-live-settings").hidden = !receivers.length && !visible.some(s => bindings(s).length);
    $("count-reviews").textContent = String(count);
    $("count-reviews").classList.toggle("has-items", count > 0);
    $("live-state").textContent = receivers.length ? (enabled ? "CLI " + enabled + " 已开" : "CLI 已关") : "";
    const current = visible.find(scope => scope.id === mail.id);
    $("team-delivery").hidden = !current;
    if (!current) return;
    const local = current.reviews.length;
    const check = current.reviews.filter(ready).length;
    $("team-reviews").textContent = (local ? "人工审查 " + local : "人工审查") +
      (check ? " · 待确认 " + check : "");
    $("team-reviews").classList.toggle("has-items", local > 0);
    $("team-live").hidden = !current.receivers.length && !bindings(current).length;
    const localEnabled = current.receivers.filter(row => row.enabled && !row.expired).length;
    $("team-live").textContent = "客户端" + (current.receivers.length ? (localEnabled ? " · CLI " + localEnabled : " · CLI 关") : "");
  }

  function error(id, message = "") {
    const box = $(id + "-error");
    box.textContent = message;
    box.hidden = !message;
  }

  async function request(scope, action, row, fields = {}) {
    if (pending) return;
    const modal = action === "live-settings" ? "live" : "review";
    const panel = $(modal === "live" ? "live-list" : "review-detail");
    const data = { ...fields, identity: scope.owner, receiver: row.identity, version: row.version };
    error(modal);
    pending = panel.inert = true;
    try {
      const current = scopes().find(item => item.id === scope.id && item.owner === scope.owner);
      if (!current) throw Error("当前邮箱或身份已变更，请重新打开");
      return await apiRequest("/api/mailboxes", {
        method: "POST", headers: { "X-Amail": "mailboxes" },
        body: { ...data, store_id: scope.id, action },
      });
    } catch (err) {
      error(modal, err.message);
    } finally {
      pending = panel.inert = false;
    }
  }

  function open(id, render, scoped) {
    if (mail.sending.size || document.querySelector(".modal-overlay:not([hidden])")) return;
    closeMobileSidebar();
    mail.picker.disabled = true;
    currentOnly = scoped;
    $(id === "modal-live" ? "live-title" : "review-title").textContent =
      (id === "modal-live" ? "接收客户端" : "人工审查") + " · " + (scoped ? mail.name(mail.id) : "所有邮箱");
    tab = "active";
    render();
    openModal(id);
    $(id).querySelector(".modal-close").focus();
  }

  function close(id) {
    if (pending) return false;
    mail.picker.disabled = false;
    if (id === "modal-live") $("live-list").replaceChildren();
    else {
      $("review-body").textContent = "";
      $("review-list").replaceChildren();
      $("review-thread").onclick = null;
      clearReview();
    }
    return true;
  }

  function choice(type, cls, value, text, checked) {
    const label = element("label", "delivery-choice");
    const input = element("input", cls);
    input.type = type;
    input.value = value;
    input.checked = checked;
    label.append(input, document.createTextNode(text));
    return label;
  }

  const EFFORT_LABELS = {
    low: "低 (low · 快速省额)",
    medium: "中 (medium · 均衡)",
    high: "高 (high · 深度思考)",
    xhigh: "超高 (xhigh)",
    max: "极高 (max)",
    ultra: "极限 (ultra)",
    persistent: "持久 (persistent)",
  };
  const EFFORT_SHORT = {
    low: "低",
    medium: "中",
    high: "高",
    xhigh: "超高",
    max: "极高",
    ultra: "极限",
    persistent: "持久",
  };

  function receiverCard(scope, row) {
    const card = element("section", "live-receiver");
    card.dataset.client = "cli";
    card.dataset.receiver = row.identity;
    card.dataset.session = row.session;
    const currentEffort = row.reasoning_effort || "low";
    const header = element("div", "delivery-row");
    const title = element("div", "delivery-info");
    title.append(element("strong", "", "CLI 自动问答 · " + row.identity),
      element("small", "", [
        mail.name(scope.id),
        row.session,
        row.model,
        "推理: " + (EFFORT_SHORT[currentEffort] || currentEffort),
      ].join(" · ")));
    const toggle = choice("checkbox", "live-enabled", "enabled", "开启", row.enabled && !row.expired);
    const enabled = toggle.firstChild;
    enabled.setAttribute("role", "switch");
    enabled.setAttribute("aria-label", row.identity + " · " + row.session + " CLI 自动问答");
    enabled.disabled = row.expired;
    header.append(title, toggle);

    const wildcard = row.peers.includes("*");
    const summary = element("div", "delivery-row");
    const selected = wildcard ? "全部启用成员，含新增成员" : row.peers.join("、");
    const edit = button("编辑配置", "live-edit", () => {
      editor.hidden = !editor.hidden;
      edit.setAttribute("aria-expanded", String(!editor.hidden));
    });
    edit.setAttribute("aria-expanded", "false");
    edit.disabled = row.expired;
    summary.append(element("span", "live-summary", row.expired ? "登记已过期" : selected), edit);
    const editor = element("form", "live-editor");
    editor.hidden = true;

    const modelsList = Array.isArray(row.available_models) && row.available_models.length
      ? row.available_models
      : [{ id: row.model, efforts: row.available_efforts || ["low", "medium", "high", "xhigh"] }];
    const effortMap = new Map(modelsList.map(item => [item.id, item.efforts || []]));
    const fallbackEfforts = Array.isArray(row.available_efforts) && row.available_efforts.length
      ? row.available_efforts
      : ["low", "medium", "high", "xhigh"];

    const configGrid = element("div", "live-config-grid");
    const modelField = element("label", "live-field");
    modelField.append(element("span", "live-field-label", "接入模型"));
    const modelSelect = element("select", "live-select live-model-select");
    for (const item of modelsList) {
      const opt = element("option", "", item.id);
      opt.value = item.id;
      modelSelect.append(opt);
    }
    const customOpt = element("option", "", "自定义模型…");
    customOpt.value = "__custom__";
    modelSelect.append(customOpt);
    const hasModel = modelsList.some(item => item.id === row.model);
    modelSelect.value = hasModel ? row.model : "__custom__";
    const customModelInput = element("input", "live-input live-custom-model");
    customModelInput.type = "text";
    customModelInput.placeholder = "输入模型名，如 gpt-6.3-astra";
    customModelInput.value = hasModel ? "" : (row.model || "");
    customModelInput.hidden = hasModel;
    modelField.append(modelSelect, customModelInput);

    const effortField = element("label", "live-field");
    effortField.append(element("span", "live-field-label", "推理强度"));
    const effortSelect = element("select", "live-select live-effort-select");
    function populateEfforts(selectedModel, preferred) {
      const supported = effortMap.get(selectedModel);
      const list = supported && supported.length ? supported : fallbackEfforts;
      effortSelect.replaceChildren();
      for (const lv of list) {
        const opt = element("option", "", EFFORT_LABELS[lv] || lv);
        opt.value = lv;
        effortSelect.append(opt);
      }
      if (list.includes(preferred)) effortSelect.value = preferred;
      else if (list.includes("medium")) effortSelect.value = "medium";
      else effortSelect.value = list[0] || "low";
    }
    populateEfforts(modelSelect.value, currentEffort);
    effortField.append(effortSelect);
    configGrid.append(modelField, effortField);

    modelSelect.onchange = () => {
      const isCustom = modelSelect.value === "__custom__";
      customModelInput.hidden = !isCustom;
      if (isCustom) customModelInput.focus();
      populateEfforts(modelSelect.value, effortSelect.value);
    };

    const scopeLabel = element("span", "live-field-label", "发件人白名单");
    const all = choice("radio", "live-scope", "all", "全部启用成员，含新增成员", wildcard);
    const specific = choice("radio", "live-scope", "selected", "仅指定发件人", !wildcard);
    all.firstChild.name = specific.firstChild.name = "scope";
    const members = element("div", "team-members");
    members.hidden = wildcard;
    for (const address of row.available) {
      members.append(choice("checkbox", "live-peer", address, address, row.peers.includes(address)));
    }
    if (!row.available.length) members.append(element("p", "delivery-hint", "通讯录暂无可选发件人"));
    all.onchange = specific.onchange = () => { members.hidden = all.firstChild.checked; };
    const save = element("button", "btn btn-primary btn-sm live-save", "保存设置");
    save.type = "submit";
    editor.append(configGrid, scopeLabel, all, specific, members, save);
    card.append(header, summary, editor);

    async function update(activate, peers, extra = {}) {
      const result = await request(scope, "live-settings", row, {
        client: "cli",
        session: row.session,
        enabled: activate,
        peers,
        ...extra,
      });
      if (!result) {
        enabled.checked = row.enabled;
        return;
      }
      Object.assign(row, result);
      card.replaceWith(receiverCard(scope, row));
      refresh();
      showToast(
        "已保存 · " + row.identity + " (" + row.model + " · " + (EFFORT_SHORT[row.reasoning_effort] || row.reasoning_effort || "低") + ")",
        "success",
      );
    }
    enabled.onchange = () => update(enabled.checked, row.peers);
    editor.onsubmit = event => {
      event.preventDefault();
      const model = (modelSelect.value === "__custom__" ? customModelInput.value : modelSelect.value).trim();
      if (!model) return error("live", "请输入有效的接入模型名称");
      const effort = effortSelect.value || "low";
      const peers = all.firstChild.checked ? ["*"] :
        Array.from(members.querySelectorAll("input:checked"), input => input.value);
      if (!peers.length) return error("live", "请至少选择一名发件人，或关闭自动问答");
      update(row.enabled, peers, { model, reasoning_effort: effort });
    };
    return card;
  }

  function settings() {
    error("live");
    $("live-list").replaceChildren(...scopes().flatMap(scope => {
      const cards = bindings(scope).map(row => {
        const card = element("section", "live-receiver delivery-info");
        card.dataset.client = row.client;
        const label = row.client === "desktop" ? "Desktop" : "CLI";
        const type = row.adapter === "codex-router" ? "桌面总台" : row.adapter;
        const state = row.expired ? "已过期" : row.enabled ? "已登记" : "未授权";
        card.append(element("strong", "", label + " · " + row.identity),
          element("small", "", [mail.name(scope.id), type, state].join(" · ")));
        return card;
      });
      return cards.concat(scope.receivers.map(row => receiverCard(scope, row)));
    }));
  }

  const states = {
    following: "原会话跟进中", followed: "跟进结论待确认", "follow-stopped": "已停止跟进",
    snoozed: "稍后提醒", due: "提醒时间已到", covered: "同一对话已答复",
    open: "待处理", later: "稍后处理", reviewed: "已审阅 · 未处理", ignored: "无需回复",
    assigning: "等待投递", awaiting: "等待确认接手", assigned: "已分派 · 待跟进",
    uncertain: "结果不明 · 请核对", failed: "未成功 · 待处理",
    sending: "正在发送", pending: "待同步 · 请勿重发", handled: "已处理", closed: "原信已确认或归档",
  };
  const label = state => states[state] || states.open;
  const timeLabel = at => formatExactTime(new Date(at * 1000).toISOString());
  const isSession = id => typeof id === "string" && /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(id);
  const routing = row => row.routed && row.state === "assigning";

  // Invalidate pending list and decision callbacks on navigation. A refresh
  // must not replace a newer detail or the draft the user started there.
  let reviewEpoch = 0;
  function clearReview() {
    reviewEpoch++;
    clearTimeout(watching);
    watching = null;
    $("review-feedback").replaceChildren();
    $("review-feedback").hidden = true;
    $("review-actions").replaceChildren();
    $("review-editor").replaceChildren();
    $("review-editor").hidden = true;
    $("review-log").open = false;
    $("review-log").querySelector("ol").replaceChildren();
    $("review-progress").textContent = "";
  }

  function reviewInfo(row) {
    const info = element("div", "delivery-info");
    info.append(element("strong", "", row.subject || "（无主题）"),
      element("small", "", [mail.name(row.store_id), row.from + " → " + row.identity, formatExactTime(row.created_at)].join(" · ")));
    if (row.reply) info.append(element("small", "mono",
      (row.receipt === "pending" ? "回复待同步 · " : "已回复 · ") + row.reply));
    if (row.state === "handled" && row.confirmed) {
      info.append(element("span", "review-reason", "已确认完成"));
      return info;
    }
    if (row.reply && row.state === "handled" && !row.routed) return info;
    if (ready(row)) {
      info.append(element("span", "review-reason review-ready", row.state === "followed" ?
        "待确认 · 原会话已返回跟进结论" : row.routed ? "待确认 · Router 已返回结果" : "待确认 · Agent 已返回结果"));
      return info;
    }
    if (row.follow_note) {
      info.append(element("span", "review-reason", label(row.state) + " · " + row.follow_note));
      if (row.next_check) info.append(element("small", "", "下次核对 " + timeLabel(row.next_check)));
      return info;
    }
    if (routing(row)) {
      info.append(element("span", "review-reason", "Router 处理中 · 结果会显示在这里"));
      return info;
    }
    info.append(element("span", "review-reason", label(row.state) + (row.state === "open" ? " · " : " · 原审查原因 · ") + row.reason));
    if (row.remind_at) info.append(element("small", "", "提醒时间 " + timeLabel(row.remind_at)));
    if (row.turn_id && !row.has_result) info.append(element("small", "mono", "目标会话已响应 · 回合 " + row.turn_id));
    if (row.target && !row.has_result) info.append(element("small", "", "目标会话 " + row.target));
    return info;
  }

  async function reload() {
    await mail.refresh();
    refresh();
  }

  // Only poll a read-only detail while the worker is running. Never replace an editor.
  function watchTransfer(scope, row, delay = 2500) {
    const timer = watching = setTimeout(async () => {
      try {
        await reload();
        if (timer !== watching || $("modal-reviews").hidden || $("review-detail").hidden) return;
        const current = scopes().find(s => s.id === scope.id && s.owner === scope.owner);
        const updated = current?.reviews.find(r => r.id === row.id && r.identity === row.identity);
        if (!updated) return reviews();
        const progressChanged = (routing(updated) || updated.state === "following") && updated.version !== row.version;
        if (updated.state !== row.state || progressChanged) await preview(current, updated);
        else watchTransfer(current, updated);
      } catch {
        if (timer === watching) error("review", "进度刷新失败，请返回列表重新核对。");
      }
    }, delay);
  }

  function sessionLink(parent, session, title, cls) {
    if (!isSession(session)) return;
    const link = element("a", "link-btn " + cls, title + " ↗");
    link.href = "codex://threads/" + session;
    link.title = session;
    parent.append(link);
  }

  function showProjects(parent, projects) {
    if (!Array.isArray(projects) || !projects.length) return;
    const list = element("div", "review-projects");
    for (const project of projects) {
      if (!project?.label) continue;
      const section = element("section", "review-project");
      const bar = element("div", "review-feedback-bar");
      const mode = project.reused == null ? "" : project.reused ? " · 复用会话" : " · 新会话";
      bar.append(element("strong", "", project.label + mode));
      sessionLink(bar, project.session, "打开项目会话", "review-project-link");
      section.append(bar);
      if (project.summary) section.append(element("pre", "review-summary", project.summary));
      list.append(section);
    }
    if (list.childElementCount) parent.append(list);
  }

  function showFollow(task, row) {
    const box = $("review-feedback"), plan = task.plan;
    const section = element("section", "review-follow-report");
    const header = element("div", "review-feedback-bar");
    const finished = row.state === "followed" || task.phase === "done";
    header.append(element("strong", "", finished ? "跟进结论" : label(row.state)));
    sessionLink(header, plan.session, "打开原负责会话", "review-follow-session");
    const subject = task.question_subject || plan.subject || task.question || plan.anchor;
    const relation = task.linked === false ? "不同对话" : task.linked ? "同一对话" : "跟进问题";
    section.append(header, element("div", task.linked === false ? "review-reason" : "delivery-hint",
      [relation, subject].filter(Boolean).join(" · ")));
    const summary = element("pre", "review-summary", finished ? task.conclusion || row.follow_note :
      row.follow_note || task.conclusion);
    summary.tabIndex = 0;
    const details = element("details", "review-draft");
    const lines = [plan.identity + " → " + plan.peer, "完成条件 · " + plan.criteria];
    if (task.rework) lines.push("打回要求 · " + task.rework);
    if (plan.cold) lines.push("原计划要求核实空闲自动唤醒、无手动介入、无重复。");
    if (task.accepted) lines.push("已接手 · " + task.accepted);
    if (task.question) lines.push((task.verified ? "已核实投递 · " : "跟踪问题 · ") + task.question);
    if (task.seen?.length) lines.push("已核对回信 · " + task.seen.join(" / "));
    if (task.quotes?.length) lines.push("回信依据", ...task.quotes);
    if (task.conclusion && task.conclusion !== summary.textContent) lines.push(task.conclusion);
    if (task.due) lines.push("下次核对 · " + timeLabel(task.due));
    if (plan.subject) lines.push("批准的新题 · " + plan.subject, plan.body);
    details.append(element("summary", "", "查看跟进依据和记录"), element("pre", "review-summary", lines.join("\n")));
    section.append(summary, details);
    box.append(section);
    box.hidden = false;
  }

  function showFeedback(feedback, routed, original) {
    const box = $("review-feedback");
    const header = element("div", "review-feedback-bar");
    const summary = element("pre", "review-summary");
    for (const [index, part] of feedback.summary.split(/\*\*([^*\n]+)\*\*/g).entries()) {
      summary.append(index % 2 ? element("strong", "", part) : part);
    }
    summary.tabIndex = 0;
    const copy = button("复制结论", "review-copy", async () => {
      try {
        await navigator.clipboard.writeText(feedback.summary);
        showToast("已复制 Agent 结论", "success");
      } catch {
        window.getSelection()?.selectAllChildren(summary.isConnected ? summary : box);
        showToast("请手动复制选中的结论。");
      }
    });
    const title = !routed ? "Agent 结论" : feedback.projects?.length ? "Router 汇总" : "Router 答复";
    header.append(element("strong", "", (original ? "原交办 · " : "") + title), copy);
    sessionLink(header, feedback.session, routed ? "打开 Router 会话" : "打开 Codex 会话", "review-session");
    box.append(header);
    if (feedback.reason && feedback.projects?.length) {
      box.append(element("div", "delivery-hint", feedback.reason));
    } else {
      box.append(summary);
    }
    showProjects(box, feedback.projects);
    if (feedback.truncated) box.append(element("p", "review-reason", "内容已截短，请在原会话查看完整结果。"));
    if (feedback.draft) {
      const draft = element("details", "review-draft");
      draft.append(element("summary", "", "查看回复草稿"), element("pre", "review-summary", feedback.draft));
      box.append(draft);
    }
    box.hidden = false;
  }

  async function preview(scope, row) {
    if (pending) return;
    clearReview();
    $("review-tabs").hidden = $("review-hint").hidden = $("review-list").hidden = true;
    $("review-detail").hidden = false;
    const info = reviewInfo(row);
    info.append(element("small", "mono", row.id));
    $("review-meta").replaceChildren(info);
    $("review-body").textContent = "正在读取原信…";
    $("review-thread").textContent = "以 " + row.identity + " 打开对话";
    $("review-thread").hidden = row.store_id === "internal" && !document.documentElement.classList.contains("web");
    $("review-thread").disabled = true;
    const result = await request(scope, "review-preview", row, { id: row.id });
    $("review-body").textContent = result?.body || "";
    if (!result) {
      // A project can start between listing and preview. Refresh the version,
      // retrying only the read-only preview when a newer event is available.
      if (routing(row) || row.state === "following") watchTransfer(scope, row, 250);
      return;
    }
    $("review-thread").disabled = false;
    $("review-thread").onclick = () => {
      closeModal("modal-reviews");
      openReviewThread(row);
    };
    const actions = $("review-actions"), editor = $("review-editor"), progress = $("review-progress");
    const state = result.state || row.state || "open";
    const feedback = result.feedback;
    const returned = state === "assigned" && ready(row) && feedback?.summary &&
      feedback.session === row.target && feedback.turn_id === row.turn_id;
    const followed = state === "followed" && ready(row) && result.follow;
    const confirmed = state === "handled" && row.confirmed;
    if (result.follow) showFollow(result.follow, row);
    // Keep the verified project report visible while the owner resolves a
    // separate reply failure. Never reuse that report as an outgoing draft.
    const replyIssue = ["failed", "pending", "uncertain"].includes(state) &&
      (result.events?.at(-1)?.during_handoff ||
        (result.events?.at(-1)?.during_route && Array.isArray(feedback?.projects)));
    if (returned || ((replyIssue || result.follow || ["handled", "covered"].includes(state)) && feedback?.summary)) {
      showFeedback(feedback, row.routed || Array.isArray(feedback.projects), !!result.follow);
    }
    if (state === "assigning" || state === "following") watchTransfer(scope, row);
    const events = (result.events || []).map(e => e.note === "Router 已直接答复。" ?
      {...e, note:"Router 已返回本机结果。"} : e);
    const log = $("review-log");
    log.hidden = !events.length;
    for (const e of events) {
      const entry = element("li", "", [timeLabel(e.at), e.progress || label(e.state), e.target,
        e.turn_id, e.remind_at && timeLabel(e.remind_at), e.note, e.reply].filter(Boolean).join(" · "));
      if (e.instruction) entry.append(element("div", "review-instruction",
        "给 Router 的要求 · " + (e.work ? "允许项目内修改文件" : "项目文件只读") + "\n" + e.instruction));
      log.querySelector("ol").append(entry);
    }
    const lastEvent = events.at(-1);
    const note = lastEvent?.state === state && lastEvent.note;
    progress.textContent = returned || followed ? (returned && row.routed && note && note !== feedback.summary ? note + " " : "") +
      "确认完成会保留结论，不会向发件人发送邮件。" : note || ({
      covered: "已关联同一对话中的回复，没有重复发信。",
      snoozed: "到时会重新显示在待审中。可提前恢复。",
      reviewed: "旧版只记录了已查看。恢复后可继续处理，不会自动唤醒或发送。",
      assigning: "正在核对目标会话。关闭窗口不会重复投递。",
      pending: "请刷新原邮箱，按上面的回复 ID 核对同步进度。",
      uncertain: "请先查看原线程或接收会话，核实结果后再选择。",
      handled: row.receipt === "local" ? "回复已写入本机邮箱。" :
        row.receipt === "cached" ? "回复已在本机缓存的远端记录中找到。" : "处理记录已保存。",
    }[state] || "查看原信不会标为已读，也不会确认或归档。");
    if (state === "following") progress.textContent = row.next_check ? "下次核对 " + timeLabel(row.next_check) :
      "跟进结论会回到这里，等你确认。";
    if (routing(row)) {
      progress.textContent = lastEvent?.progress || "Router 正在处理。处理结果会汇总到这封信。";
      showProjects(progress, lastEvent?.projects);
    } else if (state === "uncertain" && row.routed) {
      // Don't link to a previous dispatch if this one never started a session.
      const recent = events.findLast(e => e.instruction || e.projects?.length);
      showProjects(progress, recent?.projects);
    }

    async function decide(action, data = {}) {
      if (pending) return;
      progress.textContent = action === "reply" ? "正在核对并发送，请勿重复提交…" : "正在保存…";
      const done = await request(scope, "review-" + action, row, {id: row.id, ...data});
      if (!done) {
        progress.textContent = "操作未确认。请先刷新并核对处理记录，避免重复提交。";
        return;
      }
      clearReview();
      const epoch = reviewEpoch;
      $("review-thread").disabled = true;
      try {
        await reload();
        if (epoch !== reviewEpoch || $("modal-reviews").hidden) return;
        if (data.planning) {
          const current = scopes().find(s => s.id === scope.id && s.owner === scope.owner);
          const updated = current?.reviews.find(r => r.id === row.id && r.identity === row.identity);
          if (updated) return preview(current, updated);
        }
        tab = done.state === "snoozed" ? "snoozed" :
          ["ignored", "handled", "covered", "follow-stopped"].includes(done.state) ? "history" : "active";
        reviews();
        $("review-hint").textContent = data.rework && ["following", "assigning"].includes(done.state) ?
          "已打回原会话。复核结果会回到待确认，不会自动发信。" :
          action === "route" && done.state === "assigning" ?
          "已交给 Router。可以关闭窗口，结果会在这里提醒你确认。" :
          done.remind_at ? "将于 " + timeLabel(done.remind_at) + " 重新提醒" :
          label(done.state) + (done.reply ? " · " + done.reply : "");
      } catch {
        if (epoch === reviewEpoch) error("review", "操作已登记，请刷新核对结果，勿重复提交。");
      }
    }

    function add(name, text, run, primary = false) {
      const b = button(text, "", run);
      b.id = "review-" + name;
      if (primary) b.className = "btn btn-primary btn-sm";
      actions.append(b);
    }

    function form(hint, input, title, run) {
      editor.replaceChildren(element("label", "", hint), input);
      input.id = "review-input";
      editor.firstChild.htmlFor = input.id;
      const submit = button(title, "", () => run(input.value));
      submit.id = "review-submit";
      submit.className = "btn btn-primary btn-sm";
      const toggle = () => { submit.disabled = !input.value.trim(); };
      input.oninput = input.onchange = toggle;
      toggle();
      const buttons = element("div", "review-actions");
      buttons.append(submit, button("取消", "", () => {
        editor.hidden = true; actions.hidden = false; error("review");
      }));
      editor.append(buttons);
      actions.hidden = true; editor.hidden = false;
      input.focus();
    }
    function explain(title, decision) {
      const input = element("textarea");
      input.maxLength = 300;
      if ((returned || followed) && decision === "handled") input.value = followed ?
        "已核对跟进结论，确认处理完成。" : "已核对本次 Agent 结论，确认处理完成。";
      form("请记下原因或核对依据。仅本机可见，不会发送。", input, title, note =>
        decide(decision ? "confirm" : "ignore", {note, ...(decision ? {decision} : {})}));
    }
    function rework() {
      const input = element("textarea");
      input.maxLength = 300;
      input.rows = 3;
      input.required = true;
      input.placeholder = "请写明还要核对什么，最多 300 字。";
      const subject = result.follow?.question_subject || result.follow?.plan.subject || result.follow?.question;
      const subjectHint = subject ? (result.follow.linked === false ? "不同对话 · " : "跟进问题 · ") + subject + "。" : "";
      form(subjectHint + "请写给原负责会话的复核要求。不会自动发信。", input, "确认打回原会话", value => {
        const note = value.trim();
        if (note && note.length <= input.maxLength) decide("confirm", {decision:"open", note, rework:true});
      });
      editor.scrollIntoView({block:"nearest"});
    }
    actions.hidden = false;
    if (confirmed) {
      progress.textContent = "已确认完成，结论已保留。";
      return;
    }
    const plan = result.proposal;
    if (plan) {
      // Render the actual decision below, after collecting optional tools.
    } else if (["reviewed","ignored","snoozed","covered"].includes(state) || (state === "handled" && !row.reply)) {
      add("reopen", "恢复到待处理", () => decide("reopen"), true);
    } else if (returned || followed) {
      add("confirm", "确认完成", () => explain("确认完成", "handled"), true);
    } else if (["uncertain","awaiting","assigned"].includes(state)) {
      add("confirm", "已核实处理完成", () => explain("确认完成", "handled"), state !== "assigned");
      add("return", "核实后重新处理", () => explain("确认尚未处理，返回待处理", "open"));
    }
    if (!plan && result.follow && !followed) {
      if (state === "following") {
        add("check-follow", "刷新进度", async () => {
          const epoch = reviewEpoch;
          await reload();
          if (epoch !== reviewEpoch || $("modal-reviews").hidden) return;
          const current = scopes().find(s => s.id === scope.id && s.owner === scope.owner);
          const updated = current && [...current.reviews, ...(current.history || [])]
            .find(r => r.id === row.id && r.identity === row.identity);
          if (updated) await preview(current, updated); else reviews();
        });
        add("stop-follow", "停止跟进", () => {
          if (window.confirm("停止后续跟进？已发出或正在投递的邮件无法撤回。"))
            decide("stop-follow", {confirm:true});
        });
      }
      return;
    }
    const followup = state === "handled" && row.reply;
    const actionable = ["open","failed","later","due"].includes(state);
    const priorRouter = Array.isArray(feedback?.projects);
    const routeBack = (returned || followed) && priorRouter;
    const router = (routeBack || followup || actionable) && isSession(result.router?.session) && result.router;
    function offerFollow() {
      add("follow", "交回原会话持续跟进", () => {
        const criteria = element("textarea");
        criteria.rows = 3;
        criteria.maxLength = 1200;
        criteria.value = "核对原问题和对方直接回信，确认问题得到实质答复，有明确依据才完成。";
        const select = element("select"), mode = element("select");
        select.id = "review-owner";
        select.setAttribute("aria-label", "与此人联络的原问题及负责会话");
        const same = result.owners.find(q => q.linked);
        if (!same) select.add(new Option("没有同一对话的问题，请选择其他对话", ""));
        for (const q of result.owners) {
          const option = element("option", "", (q.linked ? "同一对话 · " : "不同对话 · ") + q.subject);
          option.value = q.anchor;
          select.append(option);
        }
        select.value = same?.anchor || "";
        mode.id = "review-follow-mode";
        mode.setAttribute("aria-label", "已批准的操作");
        mode.add(new Option("跟进已发问题，不再发信", "track"));
        mode.add(new Option("由该会话接手，并向原发件人发一封新问题", "send"));
        const who = element("div", "delivery-hint");
        const subject = element("input"), body = element("textarea");
        subject.placeholder = "新问题标题，不能与旧问题重复";
        subject.maxLength = 240;
        subject.id = "review-question-subject";
        body.placeholder = "只会发送这里的正文，要求对方回信";
        body.rows = 4;
        body.maxLength = 8000;
        body.id = "review-question-body";
        const address = element("strong", "", row.identity + " → " + row.from);
        const selected = () => result.owners.find(q => q.anchor === select.value);
        form("收到新回信后由原会话核验。关闭窗口也会跟进。", criteria, "确认跟进", value => {
          const q = selected();
          if (!q) return;
          const {session, grant, anchor} = q;
          const fresh = mode.value === "send";
          // The installed Float bridge still requires a boolean for this retired option.
          decide("follow", {session, grant, anchor, criteria:value, mode:mode.value,
            ...(fresh ? {subject:subject.value, body:body.value} : {}), cold:false, confirm:true});
        });
        const submit = $("review-submit");
        const update = () => {
          const q = selected(), fresh = mode.value === "send";
          who.textContent = q ? [q.linked ? "同一对话" : "不同对话", q.subject, q.project,
            timeLabel(Date.parse(q.created)/1000), q.anchor, q.session].join(" · ") :
            "没有同一对话的原问题，请先核对要跟进的另一封信。";
          subject.hidden = body.hidden = !fresh;
          submit.textContent = fresh ? "确认发送并跟进" : "确认跟进";
          submit.disabled = !q || !criteria.value.trim() || (fresh && (!body.value.trim() || !subject.value.trim()));
        };
        for (const el of [select, mode, subject, body, criteria]) el.oninput = el.onchange = update;
        editor.firstChild.before(address, select, who, mode, subject, body);
        update();
        editor.scrollIntoView({block:"nearest"});
      }, !router && !returned);
    }
    if (router && !plan) {
      const action = routeBack ? "打回 Router 继续处理" : followup ? "另交 Router 跟进" : "交给 Router";
      add("route", action, () => {
        const input = element("textarea");
        input.rows = 4;
        input.maxLength = 2000;
        input.required = true;
        input.placeholder = routeBack ? "还需要补充或更正什么？" :
          "写下想解决的问题。";
        if (state === "failed" && row.routed) input.value = events.findLast(e => e.instruction)?.instruction || "";
        const allow = choice("checkbox", "", "", "允许在选定项目内修改文件", false);
        allow.firstChild.id = "review-route-work";
        form("给 Router 的处理要求", input, routeBack ? "确认打回 Router" : "确认交给 Router", value => {
          const instruction = value.trim();
          if (!instruction || instruction.length > input.maxLength) return;
          decide("route", {instruction, session:router.session, work:allow.firstChild.checked, confirm:true});
        });
        const hint = element("div", "delivery-hint", (router.label || "Router") +
          (routeBack ? " 会结合上次结论，" : " 会") + "直接答复你或选择项目，按需复用或新开会话。结果会回到这里。");
        hint.id = "review-route-hint";
        hint.title = router.session;
        const limits = element("div", "delivery-hint", router.replies && !row.reply ?
          "要求回复时会直接回给原发件人。只想看草稿请写「仅拟稿」。项目文件默认只读。" :
          "默认只读，不会自动回信、推送或合并。需要联系他人时可先拟稿。");
        limits.id = "review-route-limits";
        allow.firstChild.setAttribute("aria-describedby", limits.id);
        const count = element("small", "review-route-count");
        const update = () => { count.textContent = input.value.length + " / " + input.maxLength; };
        input.addEventListener("input", update);
        update();
        editor.firstChild.append(count);
        input.before(hint);
        const description = [hint.id];
        if (typeof router.context === "string" && router.context.trim()) {
          const context = element("pre", "review-summary", router.context);
          context.id = "review-route-context";
          context.tabIndex = 0;
          input.before(element("strong", "", "内部参考 · 请核对"), context);
          description.push(context.id);
        }
        input.setAttribute("aria-describedby", [...description, limits.id].join(" "));
        input.after(allow, limits);
        editor.scrollIntoView({block:"nearest"});
      }, !routeBack);
    }
    if (!plan && (followed || (returned && !priorRouter && result.can_rework))) add("rework", "打回原会话继续处理", rework);
    if (!plan && returned) add("return", "仅返回待处理", () => explain("返回待处理", "open"));
    if (result.owners?.length && !followed) offerFollow();
    if (actionable || state === "assigned") {
      if (!plan && row.informational && state !== "assigned") {
        add("seen", "已知悉，无需回复", () => decide("ignore", {note:"已查看答复，无需继续回复。"}), !router);
      }
      if (!plan && !row.reply) add("reply", router || row.routed ? "直接回复 " + row.from : returned ? "核对后发送" : "回复", () => {
        const input = element("textarea");
        input.maxLength = 32000;
        input.rows = 5;
        // A private review summary must never become an outgoing email.
        if (returned && !feedback.truncated && typeof feedback.draft === "string" &&
            feedback.draft.length <= input.maxLength) input.value = feedback.draft;
        const route = row.identity + " → " + row.from;
        function checkReply(body) {
          input.readOnly = true;
          const submit = $("review-submit");
          const consent = element("input");
          consent.type = "checkbox";
          consent.id = "review-consent";
          const line = element("label", "", " 我已核对发件身份、收件人和正文");
          line.prepend(consent);
          input.after(line);
          submit.disabled = true;
          consent.onchange = () => { submit.disabled = !consent.checked; };
          const edit = button("修改", "", () => {
            line.remove();
            edit.remove();
            submit.disabled = false;
            input.readOnly = false;
            submit.textContent = "核对回复";
            submit.onclick = () => checkReply(input.value);
            input.focus();
          });
          submit.textContent = "确认以 " + row.identity + " 发送";
          submit.onclick = () => decide("reply", {body, confirm:true, from_agent:row.identity,
            to:row.from, reply_to:row.id});
          submit.before(edit);
        }
        form("仅回复原发件人 · " + route, input, "核对回复", checkReply);
      }, !router && !row.routed && !returned && !row.informational);
      if (result.answers?.length) add("cover", "同一对话已答复", () => {
        const select = element("select");
        const body = element("pre", "review-answer");
        select.add(new Option("请选择已发出的回复", ""));
        for (const answer of result.answers) {
          select.add(new Option(formatExactTime(answer.at) + " · " + answer.id, answer.id));
        }
        form("请核对这封回复是否也解答了当前问题。仅关联记录，不会再发信。", select,
          "确认已答复", reply => decide("cover", {reply, confirm:true}));
        select.after(body);
        select.addEventListener("change", () => {
          body.textContent = result.answers.find(a => a.id === select.value)?.body || "";
        });
      });
    }
    if (actionable && !row.reply && (!plan || result.targets?.length)) {
      add("assign", "转交会话", () => {
        const select = element("select");
        select.add(new Option("请选择已登记的会话", ""));
        for (const t of result.targets || []) select.add(new Option(t.label + " · " + t.session, t.token));
        form("仅请所选会话核对原信和拟稿，不授权代发或执行任务。Codex 返回的结论将显示在这里。", select, "确认转交",
          token => decide("assign", {target:token, session:result.targets.find(t=>t.token===token).session, confirm:true}));
      });
      $("review-assign").disabled = !result.targets?.length;
      if (!router && !result.targets?.length) progress.textContent += " 当前没有符合权限的已登记会话。";
    }
    if (actionable) {
      if (!plan && !row.informational) add("ignore", "无需回复", () => explain("确认无需回复"));
      add("later", "稍后处理", () => {
        const select = element("select");
        for (const [minutes, text] of [[5,"5 分钟"], [15,"15 分钟"], [60,"1 小时"], [240,"4 小时"], [1440,"24 小时"]]) {
          select.add(new Option(text + "后", String(minutes)));
        }
        select.value = "60";
        form("到时重新显示在待审中。关闭应用后，下次打开时提醒。", select,
          "设置提醒", minutes => decide("later", {minutes:Number(minutes)}));
      });
    }
    if (plan) {
      const extras = element("details", "review-tools");
      const tools = element("div", "review-actions");
      tools.append(...actions.children);
      extras.append(element("summary", "", "其他操作"), tools);
      const planner = result.router?.session && result.router;
      const address = row.identity + " → " + row.from;
      const send = (resolution, body) => decide("reply", {resolution, body, confirm:true,
        from_agent:row.identity, to:row.from, reply_to:row.id});
      const replan = instruction => decide("assign", {planning:true, instruction,
        session:planner.session, confirm:true, work:false});
      const box = $("review-feedback");
      function present(action, text) {
        actions.replaceChildren();
        extras.open = false;
        editor.hidden = true;
        actions.hidden = false;
        const sending = action === "reply" || action === "manual";
        const process = action === "process";
        const compose = action === "plan" && !planner;
        if (sending || process || (action === "close" && feedback?.proposal)) {
          const header = element("strong", "", sending ? "拟回信 · " + address :
            process ? "交给 Router · " + (plan.work ? "允许修改项目文件" : "只读") : "本机办结");
          box.replaceChildren(header, element("pre", "review-summary", text));
          box.hidden = false;
        }
        progress.replaceChildren(element("div", "", sending ? (row.reply ? "此前已回复。同意后追加上方回信。" : "同意后发送上方回信。") :
          process ? (planner ? "同意后执行上方方案。" : "Router 暂不可用，请检查登记。") :
          action === "close" ? text : compose ? "请先写回信，核对后点同意。" :
          "同意后请 Router 拟方案，方案会回到这里等你确认。"));
        progress.append(element("div", "delivery-hint", "拒绝会回复 " + row.from + "「" + result.rejection + "」"));
        const manual = () => {
          const input = element("textarea");
          input.maxLength = 32000;
          input.rows = 5;
          input.value = sending ? text : "";
          form("写回信 · " + address, input, "预览回信", value => present("manual", value.trim()));
        };
        add("approve", "同意", () => {
          if (sending) return send(action === "reply" ? "approve" : "manual", text);
          if (process) return decide("route", {session:planner.session, confirm:true, work:plan.work, instruction:text});
          if (action === "close") return decide("ignore", {resolution:"close", confirm:true});
          if (planner) return replan(text);
          manual();
        }, true);
        $("review-approve").disabled = process && !planner;
        add("reject", "拒绝", () => send("reject", result.rejection));
        add("correct", "建议", () => {
          if (!planner) return result.can_rework ? rework() : manual();
          const input = element("textarea");
          input.rows = 3;
          input.maxLength = 2000;
          input.placeholder = "例如，只回复最小配置和启动命令，控制在 150 字内。";
          form("给 Agent 的修改建议，重新规划后等你同意再执行。", input, "重新规划", value => replan(value.trim()));
          editor.scrollIntoView({block:"nearest"});
        });
        tools.querySelector("#review-write")?.remove();
        if (!compose && (planner || result.can_rework)) {
          add("write", "自己写回信", manual);
          tools.append($("review-write"));
        }
        if (tools.childElementCount) actions.append(extras);
      }
      present(plan.action, plan.text);
    }
    $("review-back").focus();
  }

  function reviews() {
    clearReview();
    error("review");
    $("review-detail").hidden = true;
    $("review-body").textContent = "";
    $("review-list").hidden = $("review-tabs").hidden = $("review-hint").hidden = false;
    const groups = {active:[], snoozed:[], legacy:[], history:[]};
    for (const scope of scopes()) {
      for (const row of scope.reviews) groups.active.push({scope,row});
      for (const row of scope.history || []) groups[row.state === "reviewed" ? "legacy" : row.state === "snoozed" ? "snoozed" : "history"].push({scope,row});
    }
    for (const [key,text] of Object.entries({active:"待处理",snoozed:"稍后提醒",legacy:"旧版已审",history:"处理历史"})) {
      const btn = $("review-" + key);
      btn.setAttribute("aria-pressed", String(key === tab));
      btn.textContent = text + " " + groups[key].length;
      btn.onclick = () => { tab = key; reviews(); };
    }
    const confirmations = groups.active.filter(({row}) => ready(row)).length;
    $("review-hint").textContent = tab === "legacy" ? "这些信只标记了已审，未记录处理结果。可以逐封恢复。"
      : tab === "snoozed" ? "到时回到待处理。点开原信可提前恢复。"
      : tab === "history" ? "回复、无需回复和原信关闭记录。点开可查详情。"
      : confirmations ? "有 " + confirmations + " 封待确认，请先查看 Agent 的处理结果。"
      : "转交后仍会保留，直到核实处理结果。";
    const rows = groups[tab];
    rows.sort((a,b) => tab === "snoozed" ? a.row.remind_at - b.row.remind_at
      : tab === "active" ? Number(ready(b.row)) - Number(ready(a.row)) ||
        (b.row.remind_at || Date.parse(b.row.created_at)/1000) -
        (a.row.remind_at || Date.parse(a.row.created_at)/1000)
      : b.row.updated-a.row.updated);
    const items = rows.map(({scope,row}) => {
      const card = element("section", "review-item delivery-row");
      card.dataset.id = row.id;
      card.append(reviewInfo(row), button(ready(row) || row.confirmed ? "查看结果" : routing(row) || row.state === "following" ? "查看进度" : "查看原信", "review-open", () => preview(scope,row)));
      return card;
    });
    $("review-list").replaceChildren(...items);
    if (!items.length) $("review-list").append(element("p", "team-empty", "此处暂无记录"));
    if (rows.some(({row}) => ["assigning","sending","pending","assigned","awaiting","following"].includes(row.state))) {
      const fast = rows.some(({row}) => ["assigning","sending"].includes(row.state));
      watching = setTimeout(async () => {
        if ($("modal-reviews").hidden || !$("review-detail").hidden) return;
        try {
          await reload();
          if (!$("modal-reviews").hidden && $("review-detail").hidden) reviews();
        } catch { error("review","请刷新核对处理结果。"); }
      }, fast ? 2500 : 15000);
    }
  }

  $("btn-live-settings").onclick = () => open("modal-live", settings, false);
  $("team-live").onclick = () => open("modal-live", settings, true);
  // Glass Island opens the owner's review list. Do not dismiss an existing
  // modal, switch identity or replace a draft when the host is clicked.
  window.addEventListener("am-open-reviews", async () => {
    const busy = () => pending || mail.sending.size || document.querySelector(".modal-overlay:not(#modal-reviews):not([hidden]), #room[open]");
    const listing = () => !$("modal-reviews").hidden && $("review-detail").hidden && !currentOnly && tab === "active";
    const reopen = listing();
    if (busy() || (!reopen && !$("modal-reviews").hidden)) return;
    try { await reload(); }
    catch { showToast("无法刷新待审，请稍后重试。", "warn"); return; }
    if (busy()) return;
    if (reopen) {
      if (listing()) reviews();
    } else if ($("modal-reviews").hidden && !$("review-alert").hidden) $("review-alert").click();
  });
  $("btn-reviews").onclick = () => open("modal-reviews", reviews, false);
  $("review-alert").onclick = () => {
    if (!$("btn-reviews").hidden) return $("btn-reviews").click();
    const hint = reviewHint();
    if (hint) showToast(hint, "info");
  };
  $("team-reviews").onclick = () => open("modal-reviews", reviews, true);
  $("review-back").onclick = reviews;
  $("review-refresh").onclick = async () => {
    const epoch = reviewEpoch;
    try {
      await reload();
      if (epoch === reviewEpoch && !$("modal-reviews").hidden && $("review-detail").hidden && !pending) reviews();
    } catch {
      if (epoch === reviewEpoch) error("review","刷新失败，请重试。");
    }
  };
  return { refresh, close };
}

// A grant belongs to the local human. Reading mail as a team Agent does not
// change that Agent's sender identity or grant it the controls below.
function conversationControls(mail, api, toast, persona) {
  const $ = id => document.getElementById("coop-" + id);
  const panel = document.getElementById("thread-coop");
  const summary = panel.querySelector("summary");
  const mode = $("mode"), session = $("session"), goal = $("goal");
  const modes = {brief:"只做简报", once:"只答一次", auto:"自主协作", take:"本人接管", stop:"已停止"};
  const states = {queued:"等待会话空闲", review:"投递待核对", cancelled:"已取消等待", expired:"等待已过期", waiting:"等来信", working:"处理中", decide:"等你决定", paused:"无进展，已暂停", done:"已结束"};
  let epoch = 0, key = "", expandId = "", saving = false;
  function supported(ctx) {
    return !window.amFixture && persona() === "human" && ctx.team && !ctx.observe &&
      ctx.owner?.startsWith("human@") && /^(codex|agy)@/.test(ctx.me);
  }
  function clear() {
    epoch++;
    key = "";
    panel.hidden = true;
    panel.open = saving = false;
    goal.value = "";
    session.replaceChildren();
    summary.textContent = $("info").textContent = "";
  }
  function explain() {
    goal.hidden = mode.value !== "auto";
    $("why").textContent = ({
      brief:"只读简报，不发信。",
      once:"最多回复一封，随后结束。",
      auto:"仅在原线程与这个人交流。连续三轮无进展暂停，最多发八封。"
    })[mode.value] + " 默认从下封来信开始。换人后旧会话不能再发信。";
    $("save").disabled = saving || !session.value || (mode.value === "auto" && !goal.value.trim());
  }
  goal.oninput = session.onchange = mode.onchange = explain;
  async function draw(messages) {
    const m = messages.at(-1);
    if (!m || mail.source === "internal") return clear();
    const ctx = mail.context(mail.source);
    if (!supported(ctx) || m.pending || m.cc.length || m.to.length !== 1 ||
        (m.from_agent !== ctx.me && m.to[0] !== ctx.me) || m.to[0].endsWith("@all") ||
        /^(all@|#)/.test(m.to[0])) return clear();
    const next = [ctx.id, ctx.me, m.thread_id].join("/");
    if (key === next && (panel.open || saving)) return;
    if (key !== next) clear();
    key = next;
    const ticket = ++epoch;
    const valid = () => ticket === epoch && mail.source === ctx.id &&
      mail.context(ctx.id).me === ctx.me && supported(mail.context(ctx.id));
    const request = fields => api("/api/mailboxes", {
      method:"POST", headers:{"X-Amail":"mailboxes"},
      body:{action:"coop", store_id:ctx.id, identity:ctx.owner, receiver:ctx.me, id:m.id, ...fields}
    });
    const expand = expandId === m.id;
    if (expand) expandId = "";
    try {
      const s = await request({mode:"show"});
      if (!valid() || panel.open || s.receiver !== ctx.me || s.thread !== m.thread_id) return;
      const who = s.choices.find(c => c.sid === s.session);
      const name = c => c.project + " · " + c.sid.slice(-6) + (c.original ? "（原会话）" : "");
      const active = states[s.status] && s.status !== "done";
      summary.textContent = [modes[s.mode] || "默认路由", who && name(who),
        active && (!s.available || (!s.enabled && s.mode !== "brief")) ? "授权或会话已失效" : states[s.status]
      ].filter(Boolean).join(" · ") + "　管理";
      $("info").textContent = ["本人管理 " + ctx.me + " 与 " + s.peer + " 的对话",
        s.mode && "已发 " + s.turns + " 封", s.out && (s.verified ? "最近发信已核验" : "最近发信待核验"),
        s.summary, !s.enabled && "本机未开放直信回复", !s.choices.length && "请先登记 Desktop 工作会话"
      ].filter(Boolean).join(" · ");
      session.replaceChildren(new Option("选择 Desktop 会话",""),
        ...s.choices.map(c => new Option(name(c),c.sid)));
      session.value = who?.sid || "";
      for (const o of mode.options) o.disabled = o.value !== "brief" && !s.enabled;
      mode.value = s.enabled && ["auto","once"].includes(s.mode) ? s.mode : "brief";
      goal.value = s.goal || "";
      $("include").hidden = m.from_agent !== s.peer || m.is_read || m.is_archived || m.is_acked || m.is_replied;
      $("include").querySelector("input").checked = false;
      $("take").disabled = $("stop").disabled = false;
      explain();
      async function change(action) {
        if (!valid() || saving) return;
        saving = true;
        $("take").disabled = $("stop").disabled = $("save").disabled = true;
        const assign = action !== "stop" && action !== "take";
        try {
          await request({mode:action, confirm:true, version:s.version, session:assign ? session.value : "",
            include:assign && !$("include").hidden && $("include").querySelector("input").checked,
            goal:action === "auto" ? goal.value.trim() : ""});
          if (valid()) toast(modes[action] + " · 已保存", "success");
        } catch (e) {
          if (valid()) toast(e.message + "，请核对最新状态", "warn");
        } finally {
          if (valid()) {
            panel.open = saving = false;
            draw(messages);
          }
        }
      }
      $("save").onclick = () => change(mode.value);
      $("take").onclick = () => change("take");
      $("stop").onclick = () => change("stop");
      panel.hidden = false;
      panel.open = expand;
    } catch (e) {
      if (valid() && !panel.open) {
        clear();
        if (expand) toast("邮件已提交，未授权协作 · " + e.message, "warn");
      }
    }
  }
  return {draw, clear, supported, expand(id) { expandId = id; }};
}
