// The directory, identities and compose targets all come from the same store.
function teamControls(mail, { switchMailbox, openModal, closeModal, openComposeModal, showToast }) {
  const $ = id => document.getElementById(id);
  const picker = $("team-identity"), rows = $("team-rows"), fields = $("team-fields");
  const query = $("team-query"), filter = $("team-to-filter"), recipient = $("mb-recipient");
  let ctx, mode, noteTarget = "", pending = false;
  const groupName = name => "#" + name.replace(/^#/, "");
  const groupTarget = address => address.startsWith("#") || address.startsWith("all@") || address.endsWith("@all");
  const agents = box => (box.members || []).flatMap(member => member.agents || []);
  const memberByUser = (box, username) => (box?.members || []).find(member => member.username === username) || null;
  const contactNote = (box, address) => box?.contact_notes?.[address] || null;
  const isOwner = () => ctx && ctx.me === ctx.owner && ctx.me.startsWith("human@");
  const canEdit = () => isOwner() && !ctx.observe;
  const backendLabel = box => {
    if (!box) return "";
    if (box.transport_kind === "http-sqlite" && box.endpoint) return box.endpoint;
    return box.repository || "";
  };
  const isGithubBox = box => box && box.supports_github_hub !== false && box.transport_kind !== "http-sqlite";
  const statusLabels = { online: "在线", offline: "离线", unknown: "状态未知" };
  const broadcastLabels = { "all@all": "全仓广播（人和 Agent）", "human@all": "仅人类用户", "agents@all": "仅 Agent" };

  function element(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text) el.textContent = text;
    return el;
  }
  function button(text, action, cls = "btn btn-subtle btn-xs") {
    const b = element("button", cls, text);
    b.type = "button";
    b.onclick = action;
    return b;
  }
  function refresh() {
    const box = mail.id === "internal" || mail.id === "all" ? null : mail.context(mail.id);
    if ($("team-tools")) $("team-tools").hidden = !box?.team;
    document.documentElement.classList.toggle("mb-team", !!box?.team);
    if (!box?.team) return;
    const options = box.identities.map(id => {
      const role = id.split("@")[0];
      return new Option(role, id);
    });
    if (picker && (options.length !== picker.options.length || options.some((o, i) =>
      o.value !== picker.options[i].value || o.text !== picker.options[i].text))) {
      picker.replaceChildren(...options);
    }
    if (picker) {
      picker.value = box.me;
      picker.title = [box.me, backendLabel(box), box.autosync ? "自动同步" : "手动同步"].join(" · ");
      picker.title += "\n默认仅显示与你相关的对话，需要时可在全部邮件中开启「全仓」。";
      if (box.observe) picker.title += " · 本机只读";
      picker.disabled = box.identities.length < 2;
    }
  }
  if (picker) {
    picker.onchange = () => {
      const selected = picker.value;
      picker.value = mail.context(mail.id).me;
      if (selected !== picker.value) switchMailbox(mail.id, selected);
    };
  }

  // An empty choice is intentional. Never substitute a broadcast, even when
  // the original contact of a saved draft is no longer in the directory.
  function addressLabel(address, box = ctx) {
    const label = broadcastLabels[address] || (address.startsWith("all@") ? "该用户全部身份" : "");
    const alias = contactNote(box, address)?.alias || "";
    const user = address.includes("@") ? address.split("@")[1] : "";
    const member = user && user !== "all" ? memberByUser(box, user) : null;
    const displayName = member?.display_name || "";
    const shownName = displayName && displayName !== alias ? displayName : "";
    const parts = [alias, shownName, label, address].filter(Boolean);
    return parts.join(" · ");
  }
  function renderTargets(box, selected) {
    filter.hidden = !box?.team;
    filter.value = "";
    filter.onkeydown = filter.oninput = recipient.onchange = null;
    $("mb-compose-note").classList.remove("team-wide");
    if (!box?.team) {
      if (box?.peers) {
        recipient.replaceChildren(...box.peers.map(p => new Option(p === "all" ? "全仓广播 · all" : addressLabel(p, box), p)));
        recipient.value = selected || box.peers[0];
        $("mb-compose-note").textContent = "外部 · " + backendLabel(box) + " · 全仓成员可见";
      }
      return;
    }
    const terms = new Map();
    for (const member of box.members || []) {
      const profileTerms = [member.username, member.display_name, member.bio].filter(Boolean);
      terms.set("all@" + member.username, profileTerms.join(" "));
      for (const a of member.agents || []) {
        const note = contactNote(box, a.address);
        terms.set(a.address, [
          ...profileTerms, a.type, ...(a.capabilities || []),
          a.local_alias, a.local_note, note?.alias, note?.note,
        ].filter(Boolean).join(" "));
      }
    }
    const note = $("mb-compose-note");
    recipient.onchange = () => {
      const target = recipient.value;
      const bulk = groupTarget(target);
      const group = box.groups?.find(g => groupName(g.name) === target);
      const targetUser = target.includes("@") ? target.split("@")[1] : "";
      const targetMember = targetUser && targetUser !== "all" ? memberByUser(box, targetUser) : null;
      const scope = group ? target + " · " + group.members.length + " 个地址" : addressLabel(target, box);
      note.classList.toggle("team-wide", bulk);
      const peopleOnly = target === "human@all" || group?.members?.every(m => m.startsWith("human@"));
      const hint = peopleOnly ? "仅发给人" : "按收件端设置唤醒，已启用的 Agent 自行决定是否回复";
      note.textContent = [
        backendLabel(box), scope, targetMember?.bio || "", "全仓可见",
        bulk && hint, bulk && "只回原发件人",
      ].filter(Boolean).join(" · ");
      $("btn-compose-submit").textContent = bulk ? "群发到 " + target : "发送到 " + box.name;
    };
    const options = value => {
      const q = filter.value.trim().toLowerCase();
      const matches = box.peers.filter(addr => {
        const cn = contactNote(box, addr);
        const searchable = [addressLabel(addr, box), terms.get(addr) || "", cn?.alias || "", cn?.note || ""].join(" ").toLowerCase();
        return searchable.includes(q);
      });
      recipient.replaceChildren(new Option(matches.length ? "选择收件地址" : "没有匹配的地址", ""),
        ...matches.map(addr => new Option(addressLabel(addr, box), addr)));
      if (value && matches.includes(value)) recipient.value = value;
      recipient.onchange();
    };
    filter.oninput = () => options(recipient.value);
    filter.onkeydown = event => {
      if (event.key === "Enter") {
        event.preventDefault();
        recipient.focus();
      }
    };
    options(selected);
  }
  function canReply(box, parent) {
    if (box.observe) return false;
    if (parent.from_agent === box.me) return !groupTarget(parent.to[0]);
    if (parent.to.includes(box.me)) return true;
    const [agent, user] = box.me.split("@");
    const to = parent.to[0];
    if (to === "all@all" || to === "all@" + user) return true;
    if (to === "human@all") return agent === "human";
    if (to === "agents@all") return agent !== "human";
    // Group membership at the time of delivery is recorded in the message.
    return to.startsWith("#") && parent.refs.includes("amail:member:" + box.me);
  }

  function addRow(address, detail, status, edit, noteAction, localNote) {
    const row = element("div", "team-row");
    const info = element("div", "team-info");
    const title = element("div", "team-title-line");
    title.append(element("strong", "", address));
    if (localNote?.alias) title.append(element("span", "team-alias", localNote.alias));
    info.append(title);
    if (detail) info.append(element("small", "", detail));
    if (localNote?.note) info.append(element("small", "team-local-note", "备注：" + localNote.note));
    row.append(info);
    if (status) {
      const label = element("span", "team-label", statusLabels[status] || "已停用");
      label.dataset.status = status;
      row.append(label);
    }
    if (noteAction) {
      const nb = button(localNote?.alias || localNote?.note ? "改本机备注" : "本机备注", noteAction);
      nb.setAttribute("aria-label", "本机备注 " + address);
      row.append(nb);
    }
    if (edit) row.append(button("编辑", edit));
    if (!ctx.observe && ctx.peers.includes(address) && address !== ctx.me && status !== "disabled") {
      const draft = mail.drafts.get([ctx.id, ctx.me, "new"].join("/"));
      const b = button("写信", () => {
        if (ctx.id !== mail.id || mail.context(ctx.id).me !== ctx.me) return;
        closeModal("modal-team");
        if (draft && draft.to?.[0] !== address) showToast("已保留原草稿和收件人，请核对后再发", "info");
        openComposeModal({ to: [address] });
      }, "btn btn-primary btn-xs");
      b.setAttribute("aria-label", "写信给 " + address);
      row.append(b);
    }
    rows.append(row);
  }
  function renderRows() {
    const q = query.value.trim().toLowerCase();
    rows.replaceChildren();
    if (mode === "group") {
      for (const g of ctx.groups) {
        if (![g.name, groupName(g.name), ...g.members].join(" ").toLowerCase().includes(q)) continue;
        const own = !g.owner || "human@" + g.owner === ctx.me;
        const members = g.members.join(" · ");
        addRow(groupName(g.name), g.owner ? "@" + g.owner + " 创建 · " + members : members,
          null, canEdit() && own ? () => edit(g) : null, null, null);
      }
    } else {
      const ownUser = ctx.me.split("@")[1];
      for (const member of ctx.members) {
        const visible = member.agents.filter(a => {
          const cn = contactNote(ctx, a.address);
          return [
            member.username, member.display_name || "", member.bio || "",
            a.address, a.type, ...(a.capabilities || []),
            a.local_alias || "", a.local_note || "", cn?.alias || "", cn?.note || "",
          ].join(" ").toLowerCase().includes(q);
        });
        if (!visible.length) continue;
        const header = element("div", "team-member-header");
        const heading = element("div", "team-member-heading");
        const titleLine = element("div", "team-member-title");
        titleLine.append(element("h3", "", "@" + member.username));
        if (member.display_name) titleLine.append(element("span", "team-display-name", member.display_name));
        heading.append(titleLine);
        if (member.bio) heading.append(element("small", "team-member-bio", member.bio));
        header.append(heading);
        if (canEdit() && member.username === ownUser) {
          const pb = button("编辑个人名片", () => editProfile(member));
          pb.setAttribute("aria-label", "编辑个人名片");
          header.append(pb);
        }
        rows.append(header);
        for (const a of visible) {
          const local = a.address.endsWith("@" + ownUser);
          const cn = contactNote(ctx, a.address) || (a.local_alias || a.local_note
            ? { alias: a.local_alias || "", note: a.local_note || "" } : null);
          addRow(a.address, [a.type, ...(a.capabilities || [])].filter(Boolean).join(" · "),
            a.enabled === false ? "disabled" : a.status || "unknown",
            canEdit() && local && a.name !== "human" ? () => edit(a) : null,
            () => editNote(a.address, cn),
            cn);
        }
      }
    }
    if (!rows.children.length)
      rows.append(element("p", "team-empty", q ? "没有匹配结果" : mode === "group" ? "当前邮箱还没有群组" : "等待成员发布名片"));
  }
  function error(text = "") {
    $("team-error").textContent = text;
    $("team-error").hidden = !text;
  }
  function syncStatus(box) {
    const state = box?.listener;
    if (!state) return "";
    const parts = [!box.autosync ? "已关闭自动同步" :
      state.watching ? "后台收信中" : "未检测到新版收信服务"];
    if (state.last_sync) {
      const date = new Date(state.last_sync * 1000);
      parts.push("上次同步 " + date.toLocaleString([], {
        month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"
      }));
    } else if (box.autosync) parts.push("等待首次同步");
    if (!box.observe) {
      const routers = state.routers ? Object.values(state.routers) : [state.desktop].filter(Boolean);
      parts.push(routers.length ? "已绑定 " + routers.join("、") : "未绑定桌面总台");
    }
    return parts.join(" · ");
  }
  function renderScope() {
    $("team-scope").textContent = ctx
      ? [backendLabel(ctx), ctx.me, !isOwner() && (ctx.autosync ? "自动同步" : "手动同步"),
          ctx.observe && "本机只读"].filter(Boolean).join(" · ")
      : "选择后端：SQLite 服务器（HTTP）或 GitHub 私有仓";
    const health = $("team-sync-status");
    if (health) {
      health.textContent = syncStatus(ctx);
      health.hidden = !health.textContent;
    }
    $("team-hub").hidden = mode === "group" || !isOwner() || !isGithubBox(ctx) || !!window.amFixture;
    $("team-sync-label").hidden = !isOwner();
    $("team-sync").checked = !!ctx?.autosync;
    $("team-sync-label").querySelector("span").textContent = ctx?.observe
      ? "自动拉取此邮箱" : "自动同步此邮箱";
  }
  $("team-sync").onchange = async () => {
    if (pending || !isOwner() || ctx.id !== mail.id) return;
    error();
    pending = $("team-browser").inert = true;
    try {
      const { autosync } = await mail.request(ctx.id, "autosync", {
        identity: ctx.me, enabled: $("team-sync").checked,
      });
      ctx.autosync = autosync;
      await mail.refresh();
      ctx = mail.context(ctx.id);
      refresh();
    } catch (err) {
      error(err.message);
    } finally {
      pending = $("team-browser").inert = false;
      renderScope();
    }
  };
  function browse() {
    error();
    fields.replaceChildren();
    $("team-editor").hidden = true;
    $("team-browser").hidden = false;
    $("team-title").textContent = mode === "group" ? "群组" : "通讯录";
    $("team-new").hidden = !canEdit();
    $("team-new").textContent = mode === "group" ? "新建群组" : "注册 Agent";
    query.placeholder = mode === "group" ? "搜索群组或成员" : "搜索用户、名片、简介、Agent、能力或本机备注";
    renderRows();
    query.focus();
  }
  function editProfile(member) {
    mode = "update-profile";
    error();
    fields.replaceChildren();
    $("team-editor").hidden = false;
    $("team-browser").hidden = true;
    $("team-title").textContent = "编辑个人名片";
    $("team-cancel").textContent = "返回";
    $("team-submit").textContent = "发布名片";
    const nameInput = field(
      "display_name",
      "显示名称（团队可见）",
      member?.display_name ?? ctx?.display_name ?? "",
      "例如 张宇驰（可留空）",
      false,
    );
    nameInput.maxLength = 60;
    const bioInput = field(
      "bio",
      "个人简介 / 职责（团队可见）",
      member?.bio ?? ctx?.bio ?? "",
      "例如 Core DE / DTE & amail（可留空）",
      false,
    );
    bioInput.maxLength = 200;
    $("team-editor-hint").textContent = "个人名片会通过签名目录广播给全仓成员；仅本机可见的私人备注请使用「本机备注」。";
    nameInput.focus();
  }
  function editNote(address, existing) {
    mode = "contact-note";
    noteTarget = address;
    error();
    fields.replaceChildren();
    $("team-editor").hidden = false;
    $("team-browser").hidden = true;
    $("team-title").textContent = "本机备注";
    $("team-cancel").textContent = "返回";
    $("team-submit").textContent = "保存备注";
    const addrInput = field("address", "联系人地址", address, "", false);
    addrInput.readOnly = true;
    const aliasInput = field("local_alias", "本地别名", existing?.alias || "", "例如 张三 / 主控 Agent（可留空）", false);
    aliasInput.maxLength = 100;
    const noteInput = field("local_note", "本地备注", existing?.note || "", "仅本机可见的说明（留空保存可清除）", false);
    noteInput.maxLength = 500;
    $("team-editor-hint").textContent = "备注仅保存在本机 contact_notes.json，不会同步到仓库或团队通讯录。别名和备注均留空并保存即可清除。";
    aliasInput.focus();
  }
  function field(name, label, value, placeholder, required = true) {
    const row = element("div", "form-row");
    const caption = element("label", "form-label", label);
    row.append(caption);
    const input = element("input", "input");
    caption.htmlFor = input.id = "team-field-" + name;
    input.name = name;
    if (["name", "adapter", "alias"].includes(name)) {
      input.pattern = "[a-z][a-z0-9_\\-]{0,39}";
      input.title = "以小写字母开头，只包含小写字母、数字、短横线和下划线，最多 40 字符";
    }
    if (name === "repository_id") input.pattern = "[0-9]+";
    input.required = required;
    input.value = value || "";
    input.placeholder = placeholder;
    input.autocomplete = "off";
    row.append(input);
    fields.append(row);
    return input;
  }
  function mountFields(hint) {
    $("team-title").textContent = "接入团队邮箱";
    let timer, epoch = 0, suggestion = "";
    const backendInput = document.createElement("input");
    backendInput.type = "hidden";
    backendInput.name = "transport_kind";
    backendInput.value = "http-sqlite";

    const switcher = element("div", "team-backend-switch");
    switcher.setAttribute("role", "tablist");
    switcher.setAttribute("aria-label", "选择邮箱后端");
    const httpTab = button("SQLite 服务器 (HTTP)", () => selectBackend("http-sqlite"), "btn btn-subtle btn-sm");
    const ghTab = button("GitHub 私有仓", () => selectBackend("git-bare"), "btn btn-subtle btn-sm");
    httpTab.setAttribute("role", "tab");
    ghTab.setAttribute("role", "tab");
    switcher.append(httpTab, ghTab);

    const dynamic = element("div", "team-backend-fields");
    fields.append(backendInput, switcher, dynamic);

    function addField(parent, name, label, value, placeholder, required = true, type = "text") {
      const row = element("div", "form-row");
      const caption = element("label", "form-label", label);
      row.append(caption);
      const input = element("input", "input");
      caption.htmlFor = input.id = "team-field-" + name;
      input.name = name;
      input.type = type;
      if (["name", "adapter", "alias"].includes(name)) {
        input.pattern = "[a-z][a-z0-9_\\-]{0,39}";
        input.title = "以小写字母开头，只包含小写字母、数字、短横线和下划线，最多 40 字符";
      }
      if (name === "repository_id") input.pattern = "[0-9]+";
      input.required = required;
      input.value = value || "";
      input.placeholder = placeholder;
      input.autocomplete = "off";
      row.append(input);
      parent.append(row);
      return input;
    }

    function selectBackend(kind) {
      epoch++;
      clearTimeout(timer);
      backendInput.value = kind;
      httpTab.setAttribute("aria-pressed", String(kind === "http-sqlite"));
      ghTab.setAttribute("aria-pressed", String(kind === "git-bare"));
      httpTab.classList.toggle("btn-primary", kind === "http-sqlite");
      httpTab.classList.toggle("btn-subtle", kind !== "http-sqlite");
      ghTab.classList.toggle("btn-primary", kind === "git-bare");
      ghTab.classList.toggle("btn-subtle", kind !== "git-bare");
      dynamic.replaceChildren();
      error();

      if (kind === "http-sqlite") {
        const endpoint = addField(dynamic, "endpoint", "服务器地址 (HTTP/HTTPS)", "", "例如 http://127.0.0.1:8765", true, "url");
        addField(dynamic, "token", "Bearer Token 或环境变量名（可选）", "", "例如 AMAIL_SERVER_TOKEN 或直接粘贴 Token", false);

        const modeRow = element("div", "form-row");
        modeRow.append(element("span", "form-label", "接入方式"));
        const modeChoice = element("div", "team-mode-row");
        const joinRadioLabel = element("label", "team-enabled");
        const joinRadio = document.createElement("input");
        joinRadio.type = "radio";
        joinRadio.name = "http_mode";
        joinRadio.value = "join";
        joinRadio.checked = true;
        joinRadioLabel.append(joinRadio, "加入已有邮箱");
        const bootRadioLabel = element("label", "team-enabled");
        const bootRadio = document.createElement("input");
        bootRadio.type = "radio";
        bootRadio.name = "http_mode";
        bootRadio.value = "bootstrap";
        bootRadioLabel.append(bootRadio, "新建邮箱 (Bootstrap)");
        modeChoice.append(joinRadioLabel, bootRadioLabel);
        modeRow.append(modeChoice);
        dynamic.append(modeRow);

        const store = addField(dynamic, "store_id", "Store ID", "", "加入必填；新建留空自动生成", true);
        const storeWrap = element("div", "team-search");
        const lookup = button("读取信息", discoverHttp, "btn btn-subtle btn-sm");
        const status = element("small", "", "填写服务器地址和 Store ID 后可验证并读取清单。");
        status.setAttribute("role", "status");
        store.parentNode.append(storeWrap, status);
        storeWrap.append(store, lookup);

        const alias = addField(dynamic, "alias", "本机别名", "", "例如 team-exp");
        addField(dynamic, "username", "用户名", "", "例如 alice（无需 GitHub 账号）");
        const displayName = addField(dynamic, "display_name", "显示名称（选填）", "", "团队通讯录展示名", false);
        displayName.maxLength = 60;
        const bio = addField(dynamic, "bio", "个人简介（选填）", "", "职责或分工说明", false);
        bio.maxLength = 200;

        const obsLabel = element("label", "team-enabled");
        const observe = document.createElement("input");
        observe.name = "observe";
        observe.type = "checkbox";
        obsLabel.append(observe, "仅观察，不发送成员介绍");
        dynamic.append(obsLabel);

        function syncHttpMode() {
          const isBoot = bootRadio.checked;
          store.required = !isBoot;
          lookup.hidden = isBoot;
          if (isBoot) {
            observe.checked = false;
            observe.disabled = true;
            status.textContent = "新建模式将在服务器上创建新邮箱（Store ID 留空会自动生成）。";
          } else {
            observe.disabled = false;
            status.textContent = "填写服务器地址和 Store ID 后可读取远端清单。";
          }
          $("team-submit").textContent = isBoot ? "新建并接入" : (observe.checked ? "只读接入" : "接入并介绍");
          hint.textContent = isBoot
            ? "零 Git / GitHub 依赖：直接通过 HTTP + SQLite 服务器建仓并发布签名名片。"
            : (observe.checked ? "只读拉取该服务器邮箱，不发信或改通讯录。" : "零 Git / GitHub 依赖：通过 HTTP + SQLite 同步并发布签名名片。");
        }
        joinRadio.onchange = bootRadio.onchange = observe.onchange = syncHttpMode;
        syncHttpMode();

        async function discoverHttp() {
          if (!endpoint.isConnected || pending || !endpoint.value.trim() || !store.value.trim()) return;
          const ticket = ++epoch;
          lookup.disabled = true;
          status.textContent = "正在读取服务器清单…";
          try {
            const tokenVal = (dynamic.querySelector('[name="token"]')?.value || "").trim();
            const data = await mail.request(undefined, "discover", {
              transport_kind: "http-sqlite",
              endpoint: endpoint.value.trim(),
              store_id: store.value.trim(),
              ...(tokenVal ? { token: tokenVal } : {}),
            });
            if (ticket !== epoch || !endpoint.isConnected || pending) return;
            const suggestedAlias = (data.manifest?.alias || "").toLowerCase().replace(/[^a-z0-9_-]/g, "-").slice(0, 40);
            if (!alias.value && /^[a-z]/.test(suggestedAlias)) alias.value = suggestedAlias;
            status.textContent = "已验证远端邮箱清单（head " + (data.head || "0") + "）。请确认别名和用户名。";
          } catch (err) {
            if (ticket === epoch) status.textContent = "未能读取清单：" + err.message;
          } finally {
            if (ticket === epoch && !pending) lookup.disabled = false;
          }
        }
        endpoint.focus();
        return;
      }

      const repository = addField(dynamic, "repository", "GitHub 私有仓", "", "粘贴 GitHub 地址或 owner/repository");
      const controls = element("div", "team-search");
      const lookup = button("读取信息", discover, "btn btn-subtle btn-sm");
      const status = element("small", "", "只读取仓库信息，也可以手动填写。");
      status.setAttribute("role", "status");
      repository.parentNode.append(controls, status);
      controls.append(repository, lookup);
      const alias = addField(dynamic, "alias", "本机别名", "", "例如 ppt");
      const repoId = addField(dynamic, "repository_id", "仓库数字 ID", "", "例如 12345678");
      repoId.inputMode = "numeric";
      const store = addField(dynamic, "store_id", "邮箱 ID", "", "仓库清单中的 store_id");
      const username = addField(dynamic, "username", "GitHub 用户名", "", "与本机 SSH 账号相同，不含 @");
      const label = element("label", "team-enabled");
      const observe = document.createElement("input");
      observe.name = "observe";
      observe.type = "checkbox";
      label.append(observe, "仅观察，不发送成员介绍");
      dynamic.append(label);
      const setupLabel = element("label", "team-enabled");
      const setup = document.createElement("input");
      setup.type = "checkbox";
      setup.id = "team-setup-hub";
      setupLabel.append(setup, "接入后配置 GitHub 讨论和议题权限（可选）");
      dynamic.append(setupLabel);
      observe.onchange = () => {
        $("team-submit").textContent = observe.checked ? "只读接入" : "接入并介绍";
        hint.textContent = observe.checked ? "接入后自动拉取本仓邮件。本机无法发信或更改通讯录。"
          : "接入后自动同步。首次加入会向全仓发送成员介绍。";
      };
      observe.onchange();

      function reset() {
        epoch++;
        clearTimeout(timer);
        lookup.disabled = false;
        status.textContent = "可手动填写仓库和邮箱信息。";
      }
      for (const input of [repoId, store, username]) input.oninput = reset;
      repository.oninput = event => {
        reset();
        repoId.value = store.value = username.value = "";
        if (alias.value === suggestion) alias.value = "";
        if (/^(?:https:\/\/github\.com\/|git@github\.com:)?[\w-]+\/[\w.-]+\/?$/i.test(repository.value.trim()))
          timer = setTimeout(discover, event.inputType === "insertFromPaste" ? 0 : 600);
      };
      async function discover() {
        if (!repository.isConnected || pending || !repository.value.trim()) return;
        clearTimeout(timer);
        const ticket = ++epoch;
        lookup.disabled = true;
        status.textContent = "正在读取仓库清单…";
        try {
          const data = await mail.request(undefined, "discover", {
            transport_kind: "git-bare",
            repository: repository.value.trim(),
          });
          if (ticket !== epoch || !repository.isConnected || pending) return;
          repository.value = data.repository;
          repoId.value = data.repository_id;
          store.value = data.store_id;
          username.value = data.username;
          suggestion = data.repository.split("/")[1].toLowerCase()
            .replace(/^agent_mail_data_/, "").replace(/[^a-z0-9_-]/g, "-").slice(0, 40);
          if (!alias.value && /^[a-z]/.test(suggestion)) alias.value = suggestion;
          status.textContent = "已读取清单。请核对本机别名和身份。";
        } catch (err) {
          if (ticket === epoch) status.textContent = "未能自动填写，可手填。" + err.message;
        } finally {
          if (ticket === epoch && !pending) lookup.disabled = false;
        }
      }
      repository.focus();
    }

    selectBackend("http-sqlite");
  }
  // The page gets capability results only. Credentials stay in the local client.
  const hubNames = { discussions: "讨论 Discussions", issues: "议题 Issues" };
  function hubFields() {
    mode = "hub-settings";
    error();
    fields.replaceChildren();
    $("team-editor").hidden = false;
    $("team-browser").hidden = true;
    $("team-title").textContent = "GitHub 协作权限";
    $("team-cancel").textContent = "返回";
    $("team-editor-hint").textContent = "设置仅对本机邮箱别名、网页和浮窗生效。收发邮件不受影响。";
    fields.append(element("p", "hub-intro", ctx.hub_levels
      ? "当前选择来自本机设置。检查只读取所选列表，不发帖。"
      : "当前沿用已有授权。请分别选择两项权限，不需要的功能可选关闭。"));
    for (const [key, title] of Object.entries(hubNames)) {
      const row = element("div", "hub-choice");
      const label = element("label", "", title);
      const select = element("select", "select-compact");
      select.name = key;
      label.htmlFor = select.id = "hub-level-" + key;
      select.required = true;
      if (!ctx.hub_levels) {
        const empty = new Option("请选择", "");
        empty.disabled = true;
        select.append(empty);
      }
      select.append(new Option("关闭", "off"), new Option("只读", "read"));
      if (!ctx.observe) select.append(new Option("读取和发布", "write"));
      const current = ctx.hub_levels?.[key] || "";
      select.value = ctx.observe && current === "write" ? "read" : current;
      select.onchange = updatePlan;
      row.append(label, select);
      fields.append(row);
    }
    const status = element("div", "hub-result");
    status.id = "hub-check-result";
    status.setAttribute("role", "status");
    const setup = element("details", "hub-setup");
    setup.id = "hub-setup";
    fields.append(status, setup);
    function updatePlan() {
      error();
      const choices = Object.keys(hubNames).map(k => [k, $("hub-level-" + k).value]);
      if (choices.some(([, v]) => !v)) {
        $("team-submit").textContent = "检查并保存";
        status.textContent = "仅试读所选列表，不会发帖或自动更改 GitHub 权限。";
        setup.hidden = true;
        return;
      }
      const levels = choices.filter(([, level]) => level !== "off");
      $("team-submit").textContent = levels.length ? "检查并保存" : "关闭两项权限";
      status.textContent = !levels.length ? "关闭后，网页、浮窗和邮箱别名都将停止访问这两项。"
        : levels.some(([, level]) => level === "write")
          ? "只检查读取权限。发布仍需明确授权，写权限由 GitHub 在提交时核验。"
          : "只读检查所选列表，不读取邮件，不发表内容。";
      setup.hidden = !levels.length;
      setup.open = false;
      setup.replaceChildren();
      if (!levels.length) return;
      const create = new URL("https://github.com/settings/personal-access-tokens/new");
      create.searchParams.set("target_name", ctx.repository.split("/")[0]);
      create.searchParams.set("name", "AgentMail-" + ctx.alias);
      for (const [name, level] of levels) create.searchParams.set(name, level);
      function link(title, url) {
        const a = element("a", "", title);
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.href = url;
        return a;
      }
      const steps = element("div");
      steps.append("已有令牌可在 ", link("GitHub 设置", "https://github.com/settings/personal-access-tokens"),
        " 调整权限，再回来检查。也可 ", link("按所选权限创建令牌", create.href),
        "，请只选择 " + ctx.repository + "，如需组织审批请等待批准。");
      const flags = levels.map(([k,v]) => " --" + k + " " + v).join("");
      const mac = /Mac/.test(navigator.platform);
      const command = (mac ? "env -u GITHUB_TOKEN " : "") + "amail mailbox auth " + ctx.alias + (mac ? " --keychain" : "") + flags;
      setup.append(element("summary", "", "如何在 GitHub 授权？"), steps,
        element("div", "", mac ? "在本机终端隐藏输入新令牌。验证通过后会替换钥匙串中的旧令牌。"
          : "新令牌通过本机安全环境提供 GITHUB_TOKEN，运行客户端时也需保留该变量。"),
        element("code", "", command), element("div", "", "命令验证通过后会保存选择，请重新打开设置查看。请勿在聊天或命令参数中粘贴令牌。"));
    }
    updatePlan();
    $("hub-level-discussions").focus();
  }

  async function saveHub(levels) {
    if (!isOwner() || ctx.id !== mail.id) throw Error("请使用本仓主账号操作");
    const status = $("hub-check-result");
    status.textContent = "正在核对本机设置和所选权限…";
    const result = await mail.request(ctx.id, mode, {
      identity: ctx.me, repository: ctx.repository, previous: ctx.hub_levels || null, levels,
    });
    if (result.repo !== ctx.repository || result.login !== ctx.me.split("@")[1])
      throw Error("仓库或账号已变化，请重新打开");
    const labels = {readable:"可读", forbidden:"GitHub 拒绝读取", disabled:"仓库未启用", off:"已关闭"};
    const lines = Object.keys(hubNames).filter(k => levels[k] !== "off")
      .map(k => hubNames[k] + " · " + labels[result[k]]);
    if (result.saved) {
      ctx.hub_levels = levels;
      fields.querySelector(".hub-intro").textContent = "下方为已保存的权限。更改选择后，再次检查并保存。";
      lines.push("已保存到本机。" + (Object.values(levels).includes("write") ? "写权限未测试。" : ""));
      $("hub-setup").open = false;
      mail.refresh().catch(() => showToast("已保存，请刷新邮箱列表", "info"));
    } else {
      lines.push("未保存，原设置保留。");
      if (result.credential === "hub") lines.push("当前使用专用 Hub 凭据，请核对该凭据。");
      else if (Object.values(result).includes("forbidden")) $("hub-setup").open = true;
    }
    status.textContent = lines.join("\n");
  }
  function edit(item) {
    error();
    fields.replaceChildren();
    $("team-editor").hidden = false;
    $("team-browser").hidden = true;
    $("team-cancel").textContent = mode === "mount" ? "取消" : "返回";
    $("team-submit").textContent = mode === "mount" ? "接入并介绍" : "保存";
    const hint = $("team-editor-hint");
    if (mode === "mount") {
      mountFields(hint);
    } else if (mode === "group") {
      $("team-title").textContent = item ? "编辑群组" : "新建群组";
      field("name", "群名", item?.name.replace(/^#/, ""), "例如 rtl").readOnly = !!item;
      fields.append(element("span", "form-label", "选择成员"));
      const list = element("div", "team-members");
      for (const a of agents(ctx).filter(a => a.enabled !== false)) {
        const label = element("label");
        const input = element("input");
        input.type = "checkbox";
        input.value = a.address;
        input.name = "members";
        input.checked = !!item?.members.includes(a.address);
        label.append(input, a.address);
        list.append(label);
      }
      fields.append(list);
      hint.textContent = "保存后本仓成员可以选择该群组。全仓读者仍能查看群内邮件。";
    } else {
      $("team-title").textContent = item ? "编辑 Agent" : "注册 Agent";
      field("name", "名称", item?.name, "例如 rtl-reviewer").readOnly = !!item;
      const adapter = field("adapter", "适配器", item?.type, "例如 custom");
      adapter.setAttribute("list", "team-adapters");
      const choices = element("datalist");
      choices.id = "team-adapters";
      for (const v of ["custom", "mcp", "webhook", "claude-code", "codex-desktop", "antigravity-desktop"])
        choices.append(new Option(v, v));
      fields.append(choices);
      field("capabilities", "能力", item?.capabilities?.join(", "), "用逗号分隔，可留空", false);
      const label = element("label", "team-enabled");
      const enabled = element("input");
      enabled.type = "checkbox";
      enabled.name = "enabled";
      enabled.checked = item?.enabled !== false;
      label.append(enabled, "启用此 Agent");
      fields.append(label);
      hint.textContent = "公开名称和能力会同步到本仓。运行程序及唤醒权限需在收件设备单独设置。";
    }
    fields.querySelector("input:not([readonly])")?.focus();
  }

  function open(action) {
    if (mail.sending.size || document.querySelector(".modal-overlay:not([hidden])")) return;
    ctx = action === "mount" ? null : mail.context(mail.id);
    mode = action;
    query.value = "";
    renderScope();
    mail.picker.disabled = true;
    openModal("modal-team");
    if (mode === "hub-settings") hubFields();
    else if (mode === "mount") edit();
    else browse();
  }
  $("team-editor").onsubmit = async event => {
    event.preventDefault();
    if (pending) return;
    const setup = mode === "mount" && !!$("team-setup-hub")?.checked;
    const form = new FormData(event.target);
    const data = Object.fromEntries([...form].map(([name, value]) => [name, value.trim()]));
    if (mode === "mount") {
      data.observe = form.has("observe");
      if (data.transport_kind === "http-sqlite") {
        data.bootstrap = data.http_mode === "bootstrap";
        delete data.http_mode;
        if (!data.token) delete data.token;
        if (!data.store_id) delete data.store_id;
        if (!data.display_name) delete data.display_name;
        if (!data.bio) delete data.bio;
      }
    } else if (mode === "group") {
      data.members = form.getAll("members");
      if (!data.members.length) return error("请至少选择一名成员");
    } else if (mode === "register-agent") {
      data.capabilities = data.capabilities.split(/[,，]/).map(v => v.trim()).filter(Boolean);
      data.enabled = form.has("enabled");
    }
    pending = true;
    error();
    for (const control of event.target.elements) control.disabled = true;
    try {
      if (mode === "hub-settings") return await saveHub(data);
      if (mode === "contact-note") {
        if (!ctx || ctx.id !== mail.id) throw Error("当前邮箱已切换，请重新打开");
        const result = await mail.request(ctx.id, "contact-note", {
          address: noteTarget,
          alias: data.local_alias || "",
          note: data.local_note || "",
        });
        await mail.refresh();
        ctx = mail.context(ctx.id);
        showToast(result.deleted ? "已清除本地备注" : "已保存本地备注", "success");
        pending = false;
        mode = "register-agent";
        noteTarget = "";
        refresh();
        browse();
        return;
      }
      if (ctx && (ctx.id !== mail.id || !canEdit())) throw Error("请使用本仓主账号操作");
      const reqId = ctx?.id || data.store_id;
      const result = await mail.request(reqId, mode, ctx ? { ...data, identity: ctx.me } : data);
      const id = result?.store_id || reqId;
      await mail.refresh();
      if (result.delivery === "pending" || result.pending)
        showToast("已在本机保存，等待同步", "warn");
      else if (result.observe) showToast("已接入，本设备仅可查看和拉取", "info");
      else showToast(mode === "mount" ? "已接入团队邮箱" : "已保存", "success");
      pending = false;
      if (mode === "mount") {
        closeModal("modal-team");
        // The successful join already fetched and verified this repository.
        switchMailbox(id, mail.context(id).me);
        if (setup && id === mail.id) open("hub-settings");
      } else {
        if (mode === "update-profile") mode = "register-agent";
        ctx = mail.context(id);
        query.value = "";
        refresh();
        browse();
      }
    } catch (err) {
      if (mode === "hub-settings") {
        $("hub-check-result").textContent = "未能确认设置，请核对后再试。";
        if (/没有 GitHub API 凭据|HTTP 401/.test(err.message)) $("hub-setup").open = true;
      }
      error(err.message);
    } finally {
      pending = false;
      for (const control of event.target.elements) control.disabled = false;
    }
  };
  $("team-hub").onclick = () => { if (isOwner()) hubFields(); };
  $("team-people").onclick = () => open("register-agent");
  $("team-groups").onclick = () => open("group");
  $("team-new").onclick = () => edit();
  $("team-cancel").onclick = () => {
    if (mode === "mount") return closeModal("modal-team");
    if (mode === "hub-settings" || mode === "contact-note" || mode === "update-profile") mode = "register-agent";
    noteTarget = "";
    browse();
  };
  query.oninput = renderRows;
  function directorySummary(message) {
    const refs = message.refs || [];
    if (typeof message.subject === "string" && message.subject.startsWith("[amail-invite:v1] ")) {
      return "讨论室邀请 · " + message.subject.slice("[amail-invite:v1] ".length);
    }
    if (!refs.includes("amail:directory:v1")) return "";
    try {
      const d = JSON.parse(message.body);
      if (d.kind === "profile") {
        const header = [d.display_name, d.bio].filter(Boolean).join(" · ");
        const lines = (d.agents || []).map(a => [a.name + "@" + d.username, a.type,
          ...(a.capabilities || []), a.enabled === false ? "已停用" : ""].filter(Boolean).join(" · "));
        const summary = header ? [header, ...lines].join("\n") : lines.join("\n");
        return summary || ("成员名片 · @" + (d.username || ""));
      }
      if (d.kind === "group") return "群组变更 · " + groupName(d.name) + " · " + (d.members || []).join("、");
    } catch (_) { /* Keep the original text when a card is unavailable. */ }
    return "";
  }
  function openProfile() {
    if (mail.id === "internal" || mail.id === "all") return;
    if (mail.sending.size || document.querySelector(".modal-overlay:not([hidden])")) return;
    ctx = mail.context(mail.id);
    if (!ctx?.team) return;
    if (!canEdit()) return open("register-agent");
    const ownUser = ctx.me.split("@")[1];
    const ownMember = memberByUser(ctx, ownUser);
    query.value = "";
    renderScope();
    mail.picker.disabled = true;
    openModal("modal-team");
    editProfile(ownMember);
  }
  function openHub() {
    if (mail.id === "internal" || mail.id === "all") return;
    const box = mail.context(mail.id);
    if (!box?.team) return;
    open("hub-settings");
  }
  return {
    refresh, renderTargets, groupTarget, canReply, directorySummary,
    mount: () => open("mount"),
    openDirectory: () => open("register-agent"),
    openGroups: () => open("group"),
    openProfile,
    openHub,
    busy: () => pending,
  };
}
