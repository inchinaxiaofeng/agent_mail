// Run with "node tests/team_browser.cjs". All requests are intercepted.
// Exercise the shipped Web assets and Float's own identity guard and layout.
const { chromium } = require("playwright");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const assert = require("node:assert/strict");

const staticDir = join(__dirname, "../agent_mail/static");
const panelDir = join(__dirname, "../macos/FloatingPanel");
const human = "human@alice", agent = "cc@alice", contact = "cc@bob";
const receiver = "codex@alice";
const review = {
  store_id: "de-store", identity: receiver, id: "01AAAAAAAAAAAAAAAAAAAAAAAA",
  thread_id: "01BBBBBBBBBBBBBBBBBBBBBBBB", session: "live", version: "review-1",
  reason: "待核查", subject: "<b>追问</b>", from: contact, created_at: new Date().toISOString(),
};
function box(alias) {
  const all = [human, agent, receiver, contact, "all@all", "agents@all", "human@all", "all@bob", "#rtl"];
  const identities = [human, agent, receiver];
  return {
    store_id: alias + "-store", alias, repository: "owner/" + alias, team: true,
    listener: { watching: true, desktop: receiver, last_sync: 1700000000 },
    me: human, identities, peers: all.filter(a => a !== human),
    identity_peers: Object.fromEntries(identities.map(id => [id, all.filter(a => a !== id)])),
    unread: 2, counts_by_identity: { [human]: { unread: 2 }, [agent]: { unread: 5 }, [receiver]: { unread: 1 } },
    reviews: alias === "de" ? [review] : [],
    clients: alias === "de" ? [{identity: receiver, adapter: "codex-router", client: "desktop", enabled: true}] : [],
    live_receivers: alias === "de" ? [{
      identity: receiver, session: "live", adapter: "codex-live", model: "test-model",
      enabled: true, expired: false, peers: [contact], available: [human, agent, contact], version: "v1",
    }] : [],
    groups: [{ name: "rtl", owner: "bob", members: [human, contact] }],
    members: [
      { username: "alice", agents: [
        { name: "human", address: human, type: "human" },
        { name: "cc", address: agent, type: "claude-code", capabilities: ["test"] },
        { name: "codex", address: receiver, type: "codex-desktop" }
      ] },
      { username: "bob", agents: [
        { name: "cc", address: contact, type: "mcp", capabilities: ["review", "<b>dev</b>"], status: "online" }
      ] }
    ],
  };
}

async function exercise(browser, float, narrow = false) {
  const page = await browser.newPage({ viewport: float || narrow ? { width: 390, height: 690 } : { width: 1280, height: 860 } });
  const errors = [], posts = [], boxes = [box("de"), box("ppt")];
  // Include the original service response on the narrow layout.
  if (float) boxes[0].listener = { ...boxes[0].listener, desktop: null, routers: { agy: "agy@alice" } };
  else if (!narrow) boxes[0].listener.routers = { codex: receiver, agy: "agy@alice" };
  const internal = { ...review, store_id: "internal", identity: "codex", from: "agy",
    id: "01CCCCCCCCCCCCCCCCCCCCCCCC", version: "review-2" };
  let internal_reviews = [internal];
  const invite_alerts = float ? [{ id: "invite-1", alias: "de", sender: contact,
    identity: human, subject: "协作邀请", created: review.created_at }] : [];
  page.setDefaultTimeout(5000);
  page.on("pageerror", e => errors.push(e.message));
  if (float) {
    await page.addInitScript(css => {
      window.__amCSS = css;
      window.webkit = { messageHandlers: { agentMailFloat: { postMessage() {} } } };
    }, readFileSync(join(panelDir, "panel.css"), "utf8"));
    await page.addInitScript({ path: join(panelDir, "identity.js") });
  }
  const grant = {thread:review.thread_id, peer:contact, receiver, available:true, enabled:true,
    version:0, session:"first", choices:[{sid:"first", project:"Demo", original:true}, {sid:"second", project:"Mail"}]};
  await page.route("**/*", route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === "/") return route.fulfill({ path: join(staticDir, "index.html") });
    if (/^\/static\/(?:vendor\/)?[\w.-]+$/.test(path))
      return route.fulfill({ path: join(staticDir, path.slice(8)) });
    if (path !== "/api/mailboxes")
      return route.fulfill({ json: { counts: { unread: 0 }, default_agent: "human" } });
    if (req.method() === "GET") return route.fulfill({ json: { boxes, internal_reviews, invite_alerts, can_mount: true } });
    const p = req.postDataJSON();
    posts.push(p);
    const target = boxes.find(b => b.store_id === p.store_id);
    if (p.action === "coop") {
      assert.equal(p.identity, human);
      assert.equal(p.receiver, receiver);
      assert.equal(p.id, review.id);
      if (p.mode !== "show") {
        assert.equal(p.confirm, true);
        assert.equal(p.version, grant.version);
        Object.assign(grant, {mode:p.mode, session:p.session, goal:p.goal, version:p.version+1, turns:0,
          status:p.session ? "waiting" : p.mode});
      }
      return route.fulfill({json:grant});
    }
    if (p.action === "live-settings") {
      const config = target.live_receivers[0];
      assert.equal(p.version, config.version);
      Object.assign(config, {
        enabled: p.enabled,
        peers: p.peers,
        ...(p.model ? { model: p.model } : {}),
        ...(p.reasoning_effort ? { reasoning_effort: p.reasoning_effort } : {}),
        version: config.version + "a",
      });
      return route.fulfill({ json: config });
    }
    if (p.action === "review-preview")
      return route.fulfill({ json: { body: "<img src=x> 原信内容" } });
    if (p.action === "review-ignore") {
      if (p.store_id === "internal") internal_reviews = [];
      else target.reviews = [];
      return route.fulfill({ json: { state: "ignored" } });
    }
    if (p.store_id === review.store_id && p.identity === receiver && ["list", "thread"].includes(p.action)) {
      return route.fulfill({ json: { messages: [{
        ...review, to: [receiver], body: "原信内容", type: "question", is_read: false,
      }] } });
    }
    if (p.store_id === "de-store" && p.identity === agent && ["list", "thread"].includes(p.action)) {
      const messages = [{
        id: "review", thread_id: "review", store_id: p.store_id, from: contact, to: [agent],
        subject: "评审请求", body: "请核对", type: "question", created_at: new Date().toISOString(),
      }, {
        id: "broadcast", thread_id: "broadcast", store_id: p.store_id, from: contact, to: ["all@all"],
        subject: "全仓问题", body: "请回复", type: "question", expects_reply: true, needs_reply: true,
        created_at: new Date(Date.now() - 10000).toISOString(),
      }, {
        id: "another", thread_id: "broadcast", store_id: p.store_id, from: human, to: [contact],
        subject: "Re: 全仓问题", body: "其他成员的回复", type: "note", reply_to: "broadcast",
        created_at: new Date(Date.now() - 5000).toISOString(),
      }];
      return route.fulfill({ json: { messages: messages.filter(m => p.action === "list" || m.thread_id === p.thread_id) } });
    }
    if (p.action === "list" && p.view === "archived" && p.store_id === "ppt-store")
      return route.fulfill({ json: { messages: [], quarantined: [{
        token: "abc", store_id: p.store_id, claimed_from: contact, to: [human],
        subject: "<img src=x> example", created_at: new Date().toISOString(),
      }] } });
    if (p.action === "quarantine")
      return route.fulfill({ json: { body: "<img src=x> **unverified**" } });
    if (p.action === "discover") {
      return route.fulfill({ json: {
        repository: "owner/agent_mail_data_Demo", repository_id: "1234", store_id: "demo-store", username: "alice"
      } });
    }
    if (p.action === "hub-settings") {
      const denied = p.levels.issues !== "off";
      if (!denied) target.hub_levels = p.levels;
      return route.fulfill({ json: { repo: target.repository, login: "alice", credential: "mailbox",
        saved: !denied, issues: denied ? "forbidden" : "off", discussions: "readable", write: "not_tested" } });
    }
    if (p.action === "autosync") {
      target.autosync = p.enabled;
      return route.fulfill({ json: { autosync: target.autosync } });
    }
    if (p.action === "mount") boxes.push({ ...box(p.alias), observe: p.observe, autosync: true });
    if (p.action === "group") target.groups.push({ name: p.name, members: p.members, owner: "alice" });
    if (p.action === "register-agent")
      target.members[0].agents.push({ name: p.name, address: p.name + "@alice", type: p.adapter });
    return route.fulfill({ json: { messages: [], delivery: "verified" } });
  });
  await page.goto("http://agent-mail.test/");
  if (float) await page.addScriptTag({ path: join(panelDir, "panel.js") });
  const $ = sel => page.locator(sel);
  const compose = () => $(float ? "#am-compose" : "#btn-compose").click();
  const close = () => page.keyboard.press("Escape");
  const picker = $(".mb-pick");
  const act = $("#team-identity");
  const recipient = $("#mb-recipient");
  const last = action => posts.filter(p => p.action === action).at(-1);
  const snap = async name => {
    if (process.env.AMAIL_UI_SNAP)
      await page.screenshot({ path: join(process.env.AMAIL_UI_SNAP, (float ? "float-" : "web-") + name + ".png") });
  };
  await page.waitForFunction(() => document.querySelector("#count-reviews").textContent === "2");
  if (float) {
    assert.equal(await $("#am-invites").innerText(), "邀请 1");
    assert.equal(await $("#am-reviews").innerText(), "待审 2");
    assert(await $("#am-nav").evaluate(el => el.scrollWidth <= el.clientWidth));
    assert(await $(".pane-toolbar #filter-unread-btn + #am-archived + #btn-refresh-mail").isVisible());
    assert.equal(await $("#am-archived").getAttribute("aria-label"), "归档");
    assert.equal(await $("#am-nav #am-archived").count(), 0);
  }
  if (narrow) await $("#btn-sidebar-toggle").click();
  await $(float ? "#am-reviews" : "#btn-reviews").click();
  if (float) {
    // A result arrives while the total number of reviews stays the same.
    boxes[0].reviews = [{ ...review, state: "assigned", has_result: true, turn_id: "result-1" }];
    await $("#review-refresh").click();
    await page.waitForFunction(() => document.querySelector("#am-reviews").textContent === "待确认 1");
    assert.equal(await $("#count-reviews").textContent(), "2");
    boxes[0].reviews = [review];
  }
  await $('.review-item[data-id="' + internal.id + '"] .review-open').click();
  await page.waitForFunction(() => document.querySelector("#review-ignore") !== null);
  assert.deepEqual(last("review-preview"), {
    action: "review-preview", store_id: "internal", identity: "human", receiver: "codex",
    id: internal.id, version: internal.version,
  });
  if (float) assert(await $("#review-thread").isHidden());
  await $("#review-ignore").click();
  assert(await $("#review-submit").isDisabled());
  await $("#review-input").fill("已线下处理");
  await $("#review-submit").click();
  await page.waitForFunction(() => document.querySelector("#count-reviews").textContent === "1");
  await close();
  await picker.selectOption("de-store");
  await act.waitFor();
  assert.equal(await act.locator("option:checked").textContent(), "human · 2 未读");
  assert.match(await act.getAttribute("title"), /human@alice/);
  const settingsButton = $(float || narrow ? "#team-live" : "#btn-live-settings");
  const reviewButton = $(float || narrow ? "#team-reviews" : "#btn-reviews");
  const liveCard = $('.live-receiver[data-receiver="codex@alice"][data-session="live"]');
  const toggle = liveCard.locator(".live-enabled");
  assert.equal(await $("#count-reviews").textContent(), "1");
  if (float) {
    assert.equal(await $("#am-reviews").innerText(), "待审 1");
    assert.equal(await settingsButton.innerText(), "客户端 · CLI 1");
  }
  await settingsButton.click();
  assert.match(await $("#live-title").innerText(), /接收客户端/);
  const hint = $("#modal-live .modal-body > .delivery-hint");
  assert.equal(await hint.count(), 1);
  assert.match(await hint.innerText(), /Desktop.*CLI 自动问答需单独开启.*普通广播和群信/);
  const desktop = $('#live-list [data-client="desktop"]');
  assert.match(await desktop.innerText(), /Desktop.*codex@alice/);
  assert.equal(await desktop.locator("input").count(), 0);
  assert.match(await liveCard.innerText(), /CLI 自动问答/);
  assert(await toggle.isChecked());
  await toggle.uncheck();
  await page.waitForFunction(() => document.querySelector("#live-state").textContent === "CLI 已关");
  if (float) assert.equal(await settingsButton.textContent(), "客户端 · CLI 关");
  assert.deepEqual(last("live-settings"), {
    action: "live-settings", store_id: "de-store", identity: human, receiver,
    client: "cli", session: "live", version: "v1", enabled: false, peers: [contact],
  });
  await liveCard.locator(".live-edit").click();
  assert(await $('.live-scope[value="selected"]').isChecked());
  await $('.live-peer[value="cc@bob"]').uncheck();
  await $(".live-save").click();
  assert(await $("#live-error").isVisible());
  assert.equal(posts.filter(p => p.action === "live-settings").length, 1);
  await $('.live-peer[value="human@alice"]').check();
  await $(".live-save").click();
  await page.waitForFunction(() => document.querySelector(".live-summary").textContent === "human@alice");
  assert.deepEqual(last("live-settings").peers, [human]);
  assert.equal(last("live-settings").enabled, false);
  await toggle.check();
  await page.waitForFunction(() => document.querySelector("#live-state").textContent.includes("已开"));
  assert.deepEqual(last("live-settings").peers, [human]);
  assert.equal(last("live-settings").enabled, true);
  await close();
  const preview = async () => {
    await reviewButton.click();
    await $(".review-open").click();
    await page.waitForFunction(() => !document.querySelector("#review-thread").disabled);
    assert.equal(await $("#review-body").innerText(), "<img src=x> 原信内容");
    assert.equal(await $("#modal-reviews b, #modal-reviews img").count(), 0);
    assert.deepEqual(last("review-preview"), {
      action: "review-preview", store_id: review.store_id, identity: human, receiver,
      id: review.id, version: review.version,
    });
  };
  await preview();
  await close();
  if (narrow) {
    await $("#team-people").click();
    await $("#team-hub").click();
    await $("#hub-level-discussions").selectOption("off");
    await $("#hub-level-issues").selectOption("read");
    await $("#team-submit").click();
    await page.waitForFunction(() => document.querySelector("#hub-check-result").textContent.includes("未保存"));
    assert(await $("#team-editor").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    await snap("narrow-permissions");
    assert.deepEqual(errors, []);
    await page.close();
    console.log("PASS narrow Web live controls and reviews");
    return;
  }
  await $("#team-people").click();
  assert.match(await $("#team-sync-status").innerText(), /已关闭自动同步/);
  await $("#team-sync").check();
  await page.waitForFunction(() => !document.querySelector("#team-browser").inert);
  assert.deepEqual(last("autosync"), { action: "autosync", store_id: "de-store", identity: human, enabled: true });
  assert(await $("#team-sync").isChecked());
  const status = await $("#team-sync-status").innerText();
  assert.match(status, /后台收信中.*上次同步.*已绑定/);
  assert(status.endsWith(float ? "已绑定 agy@alice" : narrow ? "已绑定 codex@alice" : "已绑定 codex@alice、agy@alice"));
  assert.equal(last("hub-settings"), undefined);
  await $("#team-hub").click();
  if (process.env.AMAIL_UI_SNAP) await page.waitForFunction(() => !document.querySelector("#toast-container .toast"), null, {timeout:10000});
  await snap("permission-options");
  assert.equal(await $("#hub-level-discussions").inputValue(), "");
  assert.equal(await $("#team-editor").evaluate(el => el.checkValidity()), false);
  await $("#hub-level-discussions").selectOption("write");
  await $("#hub-level-issues").selectOption("read");
  assert.equal(last("hub-settings"), undefined);
  await $("#team-submit").click();
  await page.waitForFunction(() => document.querySelector("#hub-check-result").textContent.includes("未保存"));
  assert.deepEqual(last("hub-settings"), {action:"hub-settings", identity:human, store_id:"de-store",
    repository:"owner/de", previous:null, levels:{discussions:"write",issues:"read"}});
  assert.equal(await $("#hub-setup a").last().getAttribute("href"),
    "https://github.com/settings/personal-access-tokens/new?target_name=owner&name=AgentMail-de&discussions=write&issues=read");
  assert.equal(await $("#team-editor input").count(), 0);
  assert(await $("#team-editor").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  await snap("permissions");
  await $("#hub-level-issues").selectOption("off");
  await $("#team-submit").click();
  await page.waitForFunction(() => document.querySelector("#hub-check-result").textContent.includes("已保存到本机"));
  assert.match(await $("#hub-check-result").innerText(), /写权限未测试/);
  await $("#team-cancel").click();
  await $("#team-hub").click();
  assert.equal(await $("#hub-level-discussions").inputValue(), "write");
  await $("#team-cancel").click();
  await $("#team-query").fill("review");
  assert.equal(await $(".team-row").count(), 1);
  assert.equal(await $("#team-rows b").count(), 0);
  assert.equal(await $(".team-info strong").innerText(), contact);
  await $("#team-query").clear();
  await snap("contacts");
  await $('button[aria-label="写信给 cc@bob"]').click();
  assert.equal(await recipient.inputValue(), contact);
  await $("#compose-body").fill("unpublished");
  await close();

  await picker.selectOption("ppt-store");
  assert(await $("#team-live").isHidden());
  assert.equal(await $("#team-reviews").innerText(), "人工审查");
  assert.equal(await $("#count-reviews").textContent(), "1");
  const nav = view => $(float ? "#am-" + view : '[data-nav="mail:' + view + '"]').click();
  await nav("archived");
  const isolated = $(".mb-isolated");
  await isolated.waitFor();
  if (float) {
    assert.equal(await $("#am-archived").getAttribute("aria-pressed"), "true");
    assert(await $("#am-archived svg path").first().isVisible());
  }
  assert.match(await isolated.innerText(), /身份未验证/);
  assert.equal(await $(".mb-isolated img").count(), 0);
  await isolated.click();
  await page.waitForFunction(() => document.querySelector("#quarantine-body").textContent.includes("unverified"));
  assert.equal(await $("#quarantine-body").innerText(), "<img src=x> **unverified**");
  assert.equal(await $("#quarantine-body img").count(), 0);
  for (const selector of ["#reply-form", "#btn-thread-ack", "#btn-thread-archive"])
    assert.equal(await $(selector).isVisible(), false);
  assert.equal(last("quarantine").token, "abc");
  await $("#quarantine-back").click();
  await page.keyboard.press("j");
  await $("#quarantine-detail").waitFor();
  await $("#quarantine-back").click();
  assert(!posts.some(p => ["mark", "thread", "send"].includes(p.action)));
  await nav("all");
  await isolated.waitFor({ state: "detached" });
  if (float) assert.equal(await $("#am-archived").getAttribute("aria-pressed"), "false");
  await compose();
  assert.equal(await $("#compose-body").inputValue(), "");
  assert.equal(await recipient.inputValue(), "");
  await close();
  await picker.selectOption("de-store");
  await act.selectOption(agent);
  await page.waitForFunction(() => document.querySelector("#count-unread").textContent === "5");
  assert(await settingsButton.isHidden());
  assert(await reviewButton.isHidden());
  assert.equal(last("list").identity, agent);
  assert.equal(await act.locator("option:checked").textContent(), "cc · 5 未读");
  await $("#mail-list [data-msg-id=review]").click();
  await $("#reply-form").waitFor();
  assert.match(await $("#mb-reply-note").innerText(), /cc@alice → cc@bob/);
  assert(await $("#reply-expects").isVisible());
  assert(await $("#reply-cc-input").isHidden());
  if (float) {
    assert(await $("#reply-type").isVisible());
    await $("#reply-type").selectOption("note");
    assert(await $("#reply-type-pills [data-type=note]").evaluate(el => el.classList.contains("active")));
    await $("#btn-thread-back").click();
  }
  await $("#team-people").click();
  assert(await $("#team-new").isHidden());
  assert(await $("#team-sync").isHidden());
  assert(await $("#team-hub").isHidden());
  await close();
  await compose();
  assert.equal(await $("#compose-body").inputValue(), "");
  await $("#team-to-filter").fill("review");
  assert.equal(await $("#mb-recipient option").count(), 2);
  await recipient.selectOption(contact);
  await $("#team-to-filter").fill("@all");
  assert.equal(await recipient.inputValue(), "");
  assert.deepEqual(await recipient.locator("option").evaluateAll(opts => opts.map(o => o.value)),
    ["", "all@all", "agents@all", "human@all"]);
  await recipient.selectOption("all@all");
  assert.match(await $("#mb-compose-note").textContent(), /全仓广播/);
  assert.match(await $("#mb-compose-note").textContent(), /已启用的 Agent 自行决定是否回复/);
  await $("#compose-subject").fill("news");
  await $("#compose-body").fill("test");
  await snap("compose");
  await $("#btn-compose-submit").click();
  await $("#modal-compose").waitFor({ state: "hidden" });
  assert.equal(last("send").identity, agent);
  assert.equal(last("send").from_agent, agent);
  assert.equal(last("send").to, "all@all");
  assert.equal(last("send").store_id, "de-store");
  assert.equal(posts.filter(p => p.action === "send").length, 1);
  if (float && await $("#btn-thread-back").isVisible()) await $("#btn-thread-back").click();
  await $("#mail-list [data-msg-id=another]").click();
  await $("#reply-form").waitFor();
  assert.match(await $("#mb-reply-note").innerText(), /cc@alice → cc@bob/);
  assert.equal(await $("#btn-thread-ack").textContent(), "先回复");
  await $('[data-msg-ack="broadcast"]').click();
  assert(!posts.some(p => p.action === "mark" && p.flag === "ack"));
  await $("#reply-body").fill("已收到");
  await $("#btn-reply-send").click();
  await page.waitForFunction(() => !document.querySelector("#reply-body").value);
  assert.equal(last("send").reply_to, "broadcast");
  assert.equal(last("send").to, contact);
  if (float) await $("#btn-thread-back").click();
  await act.selectOption(human);
  await compose();
  assert.equal(await $("#compose-body").inputValue(), "unpublished");
  assert.equal(await recipient.inputValue(), contact);
  await close();

  const start = posts.length;
  await preview();
  await $("#review-thread").click();
  await $('[data-card-msg-id="' + review.id + '"]').waitFor();
  assert.equal(await act.inputValue(), receiver);
  assert.equal(last("thread").thread_id, review.thread_id);
  assert.equal(last("thread").store_id, review.store_id);
  assert.equal(last("thread").identity, receiver);
  assert.match(await $("#thread-msg-count").textContent(), /预览/);
  assert.match(await $("#mb-reply-note").innerText(), /codex@alice → cc@bob/);
  const summary = $("#thread-coop summary");
  await summary.click();
  assert.equal(await $("#coop-session").inputValue(), "first");
  await $("#coop-session").selectOption("second");
  await $("#coop-mode").selectOption("auto");
  assert(await $("#coop-save").isDisabled());
  await $("#coop-goal").fill("Agree on a sample");
  assert(await $("#thread-coop").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  await $("#coop-save").click();
  await summary.filter({hasText:"自主协作"}).waitFor();
  assert.equal(grant.session,"second");
  assert.equal(grant.goal,"Agree on a sample");
  await summary.click();
  await $("#coop-take").click();
  await summary.filter({hasText:"本人接管"}).click();
  await $("#coop-stop").click();
  await summary.filter({hasText:"已停止"}).waitFor();
  if (float) await $("#btn-thread-back").click();
  await act.selectOption(human);
  await preview();
  await $("#review-ignore").click();
  assert(await $("#review-submit").isDisabled());
  await $("#review-input").fill("已线下处理");
  await $("#review-submit").click();
  await page.waitForFunction(() => document.querySelector("#count-reviews").textContent === "0");
  assert.deepEqual(last("review-ignore"), { ...last("review-preview"), action: "review-ignore", note:"已线下处理" });
  assert(!posts.slice(start).some(p => ["mark", "send"].includes(p.action)));
  await close();
  await $("#team-people").click();
  await $("#team-new").click();
  await $('input[name="name"]').fill("review-bot");
  await $('input[name="adapter"]').fill("mcp");
  await $('input[name="capabilities"]').fill("lint，review");
  await $("#team-submit").click();
  await $("#team-rows").getByText("review-bot@alice").waitFor();
  assert.deepEqual(last("register-agent").capabilities, ["lint", "review"]);
  assert.equal(last("register-agent").enabled, true);
  await close();
  await $("#team-groups").click();
  assert.equal(await $("#team-rows").getByText("编辑").count(), 0);
  await $("#team-new").click();
  await $('input[name="name"]').fill("layout");
  await $('input[value="cc@bob"]').check();
  await $("#team-submit").click();
  await $("#team-rows").getByText("#layout").waitFor();
  assert.deepEqual(last("group").members, [contact]);
  await close();
  await picker.selectOption("mount");
  const url = "https://github.com/owner/agent_mail_data_Demo";
  const mount = { repository: "owner/agent_mail_data_Demo", alias: "demo", username: "alice",
    repository_id: "1234", store_id: "demo-store", observe: true };
  await $('input[name="repository"]').fill(url);
  await page.waitForFunction(() => document.querySelector('input[name="store_id"]').value === "demo-store");
  assert.deepEqual(last("discover"), { action: "discover", repository: url });
  assert.equal(last("mount"), undefined);
  assert.equal(await $('input[name="alias"]').inputValue(), "demo");
  await $('input[name="observe"]').check();
  assert.equal(await $("#team-submit").innerText(), "只读接入");
  await $("#team-setup-hub").check();
  await snap("mount");
  await $("#team-submit").click();
  await $("#hub-level-discussions").waitFor();
  assert.equal(await $('#hub-level-discussions option[value="write"]').count(), 0);
  assert.equal(last("hub-settings").store_id, "de-store");
  await $("#hub-level-discussions").selectOption("read");
  await $("#hub-level-issues").selectOption("off");
  await $("#team-submit").click();
  await page.waitForFunction(() => document.querySelector("#hub-check-result").textContent.includes("已保存到本机"));
  assert.equal(last("hub-settings").store_id, "demo-store");
  assert.equal(posts.filter(p => p.action === "mount").length, 1);
  await close();
  await $("#modal-team").waitFor({ state: "hidden" });
  assert.deepEqual(last("mount"), { ...mount, action: "mount" });
  assert.equal(await picker.inputValue(), "demo-store");
  assert(await $(float ? "#am-compose" : "#btn-compose").isDisabled());
  await $("#team-people").click();
  assert(await $("#team-new").isHidden());
  // Observation still permits private contact notes, never edits or mail.
  assert.equal(await $('#team-rows button:not([aria-label^="本地备注 "])').count(), 0);
  assert(await $("#team-sync").isChecked());
  await $("#team-sync").uncheck();
  await page.waitForFunction(() => !document.querySelector("#team-browser").inert);
  assert.deepEqual(last("autosync"), { action: "autosync", store_id: "demo-store", identity: human, enabled: false });
  assert(boxes.find(b => b.alias === "de").autosync);
  await close();
  await picker.selectOption("ppt-store");
  await picker.selectOption("demo-store");
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await $("#team-identity").waitFor();
  const synced = () => posts.filter(p => p.action === "sync" && p.store_id === "demo-store");
  assert.equal(synced().length, 0);
  await $("#btn-refresh-mail").click();
  await page.waitForFunction(() => !document.querySelector("#btn-refresh-mail").disabled);
  assert.equal(synced().length, 1);
  assert.equal(last("sync").pull_only, true);
  await picker.selectOption("mount");
  const manual = { repository: "owner/manual", alias: "manual", username: "alice",
    repository_id: "256", store_id: "manual-store" };
  for (const [k, v] of Object.entries(manual)) await $('input[name="' + k + '"]').fill(v);
  await $("#team-submit").click();
  await $("#modal-team").waitFor({ state: "hidden" });
  assert.deepEqual(last("mount"), { ...manual, observe: false, action: "mount" });
  assert.deepEqual(errors, []);
  await page.close();
  console.log("PASS", float ? "Float" : "Web", "team identities, directory, drafts, broadcasts, groups, discovery, observe, autosync, manual mount, live controls and reviews");
}

(async () => {
  const browser = await chromium.launch();
  try {
    await exercise(browser, false);
    await exercise(browser, true);
    await exercise(browser, false, true);
  } finally {
    await browser.close();
  }
})();
