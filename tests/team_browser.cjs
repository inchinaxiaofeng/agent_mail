// Run with "node tests/team_browser.cjs". All requests are intercepted.
// Exercise the shipped Web assets and Float's own identity guard and layout.
const { chromium } = require("playwright");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const assert = require("node:assert/strict");

const staticDir = join(__dirname, "../agent_mail/static");
const panelDir = join(__dirname, "../macos/FloatingPanel");
const human = "human@alice", agent = "cc@alice", contact = "cc@bob";
function box(alias) {
  const all = [human, agent, contact, "all@all", "agents@all", "human@all", "all@bob", "#rtl"];
  const identities = [human, agent];
  return {
    store_id: alias + "-store", alias, repository: "owner/" + alias, team: true,
    me: human, identities, peers: all.filter(a => a !== human),
    identity_peers: Object.fromEntries(identities.map(id => [id, all.filter(a => a !== id)])),
    unread: 2, counts_by_identity: { [human]: { unread: 2 }, [agent]: { unread: 5 } },
    groups: [{ name: "rtl", owner: "bob", members: [human, contact] }],
    members: [
      { username: "alice", agents: [
        { name: "human", address: human, type: "human" },
        { name: "cc", address: agent, type: "claude-code", capabilities: ["test"] }
      ] },
      { username: "bob", agents: [
        { name: "cc", address: contact, type: "mcp", capabilities: ["review", "<b>dev</b>"], status: "online" }
      ] }
    ],
  };
}

async function exercise(browser, float) {
  const page = await browser.newPage({ viewport: float ? { width: 390, height: 690 } : { width: 1280, height: 860 } });
  const errors = [], posts = [], boxes = [box("de"), box("ppt")];
  page.setDefaultTimeout(5000);
  page.on("pageerror", e => errors.push(e.message));
  if (float) {
    await page.addInitScript(css => {
      window.__amCSS = css;
      window.webkit = { messageHandlers: { agentMailFloat: { postMessage() {} } } };
    }, readFileSync(join(panelDir, "panel.css"), "utf8"));
    await page.addInitScript({ path: join(panelDir, "identity.js") });
  }
  await page.route("**/*", route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === "/") return route.fulfill({ path: join(staticDir, "index.html") });
    if (/^\/static\/(?:vendor\/)?[\w.-]+$/.test(path))
      return route.fulfill({ path: join(staticDir, path.slice(8)) });
    if (path !== "/api/mailboxes")
      return route.fulfill({ json: { counts: { unread: 0 }, default_agent: "human" } });
    if (req.method() === "GET") return route.fulfill({ json: { boxes, can_mount: true } });
    const p = req.postDataJSON();
    posts.push(p);
    const target = boxes.find(b => b.store_id === p.store_id);
    if (p.store_id === "de-store" && p.identity === agent && ["list", "thread"].includes(p.action)) {
      return route.fulfill({ json: { messages: [{
        id: "review", thread_id: "review", store_id: p.store_id, from: contact, to: [agent],
        subject: "评审请求", body: "请核对", type: "question", created_at: new Date().toISOString(),
      }] } });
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
  await picker.selectOption("de-store");
  await act.waitFor();
  assert.equal(await act.locator("option:checked").textContent(), "human · 2 未读");
  assert.match(await act.getAttribute("title"), /human@alice/);
  await $("#team-people").click();
  await $("#team-sync").check();
  await page.waitForFunction(() => !document.querySelector("#team-browser").inert);
  assert.deepEqual(last("autosync"), { action: "autosync", store_id: "de-store", identity: human, enabled: true });
  assert(await $("#team-sync").isChecked());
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
  const nav = view => $(float ? "#am-" + view : '[data-nav="mail:' + view + '"]').click();
  await nav("archived");
  const isolated = $(".mb-isolated");
  await isolated.waitFor();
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
  await compose();
  assert.equal(await $("#compose-body").inputValue(), "");
  assert.equal(await recipient.inputValue(), "");
  await close();
  await picker.selectOption("de-store");
  await act.selectOption(agent);
  await page.waitForFunction(() => document.querySelector("#count-unread").textContent === "5");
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
  await close();
  await compose();
  assert.equal(await $("#compose-body").inputValue(), "");
  await $("#team-to-filter").fill("review");
  assert.equal(await $("#mb-recipient option").count(), 2);
  await recipient.selectOption(contact);
  await $("#team-to-filter").fill("all@all");
  assert.equal(await recipient.inputValue(), "");
  await recipient.selectOption("all@all");
  assert.match(await $("#mb-compose-note").textContent(), /全仓广播/);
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
  await act.selectOption(human);
  await compose();
  assert.equal(await $("#compose-body").inputValue(), "unpublished");
  assert.equal(await recipient.inputValue(), contact);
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
  await snap("mount");
  await $("#team-submit").click();
  await $("#modal-team").waitFor({ state: "hidden" });
  assert.deepEqual(last("mount"), { ...mount, action: "mount" });
  assert.equal(await picker.inputValue(), "demo-store");
  assert(await $(float ? "#am-compose" : "#btn-compose").isDisabled());
  await $("#team-people").click();
  assert(await $("#team-new").isHidden());
  assert.equal(await $("#team-rows button").count(), 0);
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
  console.log("PASS", float ? "Float" : "Web", "team identities, directory, drafts, broadcasts, groups, discovery, observe, autosync, manual mount");
}

(async () => {
  const browser = await chromium.launch();
  try {
    await exercise(browser, false);
    await exercise(browser, true);
  } finally {
    await browser.close();
  }
})();
