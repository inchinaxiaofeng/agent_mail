// Local owner controls. Never interpret subjects, addresses or bodies as markup.
function deliveryControls(mail, {
  apiRequest, openModal, closeModal, closeMobileSidebar, showToast, openReviewThread, persona, formatExactTime,
}) {
  const $ = id => document.getElementById(id);
  let pending = false, currentOnly = false;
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

  function refresh() {
    const visible = mail.deliveryScopes(persona());
    const count = visible.reduce((n, scope) => n + scope.reviews.length, 0);
    const receivers = visible.flatMap(scope => scope.receivers);
    const enabled = receivers.filter(row => row.enabled && !row.expired).length;
    $("btn-reviews").hidden = !visible.length;
    $("btn-live-settings").hidden = !receivers.length;
    $("count-reviews").textContent = String(count);
    $("count-reviews").classList.toggle("has-items", count > 0);
    $("live-state").textContent = enabled ? enabled + " 已开" : "已关";
    const current = visible.find(scope => scope.id === mail.id);
    $("team-delivery").hidden = !current;
    if (!current) return;
    const local = current.reviews.length;
    $("team-reviews").textContent = local ? "人工审查 " + local : "人工审查";
    $("team-reviews").classList.toggle("has-items", local > 0);
    $("team-live").hidden = !current.receivers.length;
    const localEnabled = current.receivers.filter(row => row.enabled && !row.expired).length;
    $("team-live").textContent = "自动问答 · " + (localEnabled ? localEnabled + " 已开" : "已关");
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
      (id === "modal-live" ? "自动问答" : "人工审查") + " · " + (scoped ? mail.name(mail.id) : "所有邮箱");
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
      $("review-thread").onclick = $("review-done").onclick = null;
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
    card.dataset.receiver = row.identity;
    card.dataset.session = row.session;
    const currentEffort = row.reasoning_effort || "low";
    const header = element("div", "delivery-row");
    const title = element("div", "delivery-info");
    title.append(element("strong", "", row.identity),
      element("small", "", [
        mail.name(scope.id),
        row.session,
        row.model,
        "推理: " + (EFFORT_SHORT[currentEffort] || currentEffort),
      ].join(" · ")));
    const toggle = choice("checkbox", "live-enabled", "enabled", "开启", row.enabled && !row.expired);
    const enabled = toggle.firstChild;
    enabled.setAttribute("role", "switch");
    enabled.setAttribute("aria-label", row.identity + " · " + row.session + " 自动问答");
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

    async function update(activate, peers, model = row.model, effort = currentEffort) {
      const result = await request(scope, "live-settings", row, {
        session: row.session,
        enabled: activate,
        peers,
        model,
        reasoning_effort: effort,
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
    enabled.onchange = () => update(enabled.checked, row.peers, row.model, currentEffort);
    editor.onsubmit = event => {
      event.preventDefault();
      const model = (modelSelect.value === "__custom__" ? customModelInput.value : modelSelect.value).trim();
      if (!model) return error("live", "请输入有效的接入模型名称");
      const effort = effortSelect.value || "low";
      const peers = all.firstChild.checked ? ["*"] :
        Array.from(members.querySelectorAll("input:checked"), input => input.value);
      if (!peers.length) return error("live", "请至少选择一名发件人，或关闭自动问答");
      update(row.enabled, peers, model, effort);
    };
    return card;
  }

  function settings() {
    error("live");
    $("live-list").replaceChildren(...scopes().flatMap(scope =>
      scope.receivers.map(row => receiverCard(scope, row))));
  }

  function reviewInfo(row) {
    const info = element("div", "delivery-info");
    info.append(element("strong", "", row.subject || "（无主题）"),
      element("small", "", [mail.name(row.store_id), row.from + " → " + row.identity, formatExactTime(row.created_at)].join(" · ")),
      element("span", "review-reason", row.reason));
    return info;
  }

  async function preview(scope, row) {
    $("review-list").hidden = true;
    $("review-detail").hidden = false;
    const info = reviewInfo(row);
    info.append(element("small", "mono", row.id));
    $("review-meta").replaceChildren(info);
    $("review-body").textContent = "正在读取原信…";
    $("review-thread").textContent = "以 " + row.identity + " 打开对话";
    $("review-thread").hidden = row.store_id === "internal" && !document.documentElement.classList.contains("web");
    $("review-done").disabled = $("review-thread").disabled = true;
    const result = await request(scope, "review-preview", row, { id: row.id });
    $("review-body").textContent = result?.body || "";
    if (!result) return;
    $("review-done").disabled = $("review-thread").disabled = false;
    $("review-thread").onclick = () => {
      closeModal("modal-reviews");
      openReviewThread(row);
    };
    $("review-done").onclick = async () => {
      const done = await request(scope, "review-done", row, { id: row.id });
      if (!done?.ok) return;
      const index = scope.reviews.indexOf(row);
      if (index !== -1) scope.reviews.splice(index, 1);
      refresh();
      reviews();
      showToast("已标记为已审", "success");
    };
    $("review-back").focus();
  }

  function reviews() {
    error("review");
    $("review-detail").hidden = true;
    $("review-body").textContent = "";
    $("review-list").hidden = false;
    const rows = scopes().flatMap(scope => scope.reviews.map(row => ({ scope, row })));
    rows.sort((a, b) => Date.parse(b.row.created_at) - Date.parse(a.row.created_at));
    const items = rows.map(({ scope, row }) => {
      const card = element("section", "review-item delivery-row");
      card.dataset.id = row.id;
      card.append(reviewInfo(row), button("查看原信", "review-open", () => preview(scope, row)));
      return card;
    });
    $("review-list").replaceChildren(...items);
    if (!items.length) $("review-list").append(element("p", "team-empty", "暂无待审邮件"));
  }

  $("btn-live-settings").onclick = () => open("modal-live", settings, false);
  $("team-live").onclick = () => open("modal-live", settings, true);
  $("btn-reviews").onclick = () => open("modal-reviews", reviews, false);
  $("team-reviews").onclick = () => open("modal-reviews", reviews, true);
  $("review-back").onclick = reviews;
  return { refresh, close };
}
