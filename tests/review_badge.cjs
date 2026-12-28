// node tests/review_badge.cjs — the local fixture intercepts every request.
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { chromium } = require("playwright");
const web = join(__dirname, "../agent_mail/static");
const panel = join(__dirname, "../macos/FloatingPanel");

async function exercise(browser, float) {
  const page = await browser.newPage({ reducedMotion: "reduce" });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  const owner = "human@alice", agent = "codex@alice";
  const team = { store_id: "team", alias: "ppt", team: true, me: owner, identities: [owner,agent],
    peers: [agent], members: [], groups: [], unread: 0 };
  const row = { store_id: "team", identity: agent, from: "cc@bob", state: "open", subject: "部署咨询",
    reason: "总台已分拣，待转交", created_at: new Date().toISOString() };
  const target = "00000000-0000-0000-0000-000000000001";
  const feedback = { session:target, turn_id:"turn-1", summary:"已查收件记录。桌面提醒正常，暂时无需改动。",
    draft:"已确认桌面提醒正常。", truncated:false };
  const transfer = { ...row, id:"worker", state:"assigning", target, created_at:"2021-01-01T00:00:00Z",
    subject:"收件与提交状态", turn_id:feedback.turn_id };
  const changes = [];
  let handed = false;
  let count = 6, deadline = 0, holdRefresh;
  if (float) {
    await page.addInitScript(css => {
      window.__amCSS = css;
      window.webkit = {messageHandlers:{agentMailFloat:{postMessage({action}) {
        if (action === "expand") window.amSetFolded(false);
      }}}};
    }, readFileSync(join(panel, "panel.css"), "utf8"));
    await page.addInitScript({ path: join(panel, "identity.js") });
  }
  await page.route("**/*", async route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === "/") return route.fulfill({ path: join(web, "index.html") });
    if (/^\/static\/(?:vendor\/)?[\w.-]+$/.test(path)) return route.fulfill({ path: join(web, path.slice(8)) });
    if (path === "/api/mailboxes" && req.method() === "GET") {
      if (holdRefresh) await holdRefresh;
      team.reviews = Array.from({length: count}, (_,i) => ({...row, id: String(i)}));
      if (handed) {
        const archived = ["handled","covered"].includes(transfer.state);
        team.review_history = archived ? [transfer] : [];
        if (!archived) team.reviews.push(transfer);
      }
      if (deadline) {
        const waiting = Date.now() < deadline;
        const item = {...row, id:"due1", remind_at:deadline/1000, state:waiting ? "snoozed" : "due"};
        team.review_history = waiting ? [item] : [];
        team.reviews = waiting ? [] : [item];
      }
      return route.fulfill({json:{boxes:[team], internal_reviews:[]}});
    }
    if (req.method() === "POST") {
      const post = req.postDataJSON();
      if (handed && post.action.startsWith("review-")) {
        assert.equal(post.id, transfer.id);
        assert.equal(post.identity, owner);
        assert.equal(post.receiver, agent);
        if (post.action === "review-preview") {
          const result = transfer.has_result || ["handled","covered"].includes(transfer.state);
          return route.fulfill({json:{state: transfer.state, body:"桌面收件提醒正常吗？",
            feedback:result ? feedback : null, events:[{state:transfer.state, at:Date.now()/1000, target}]}});
        }
        changes.push(post);
        assert.equal(post.action, "review-confirm");
        transfer.state = post.decision;
        transfer.has_result = false;
        return route.fulfill({json:{state:transfer.state}});
      }
      assert.equal(post.action, "list");
    }
    return route.fulfill({json:{counts:{unread:11}, default_agent:"human", messages:[]}});
  });
  await page.goto("http://agent-mail.test/");
  if (float) await page.addScriptTag({ path: join(panel, "panel.js") });
  const badge = page.locator(float ? "#am-reviews" : "#review-alert");
  const size = async (width, height = 680) => {
    await page.setViewportSize({ width, height });
    if (float) await page.evaluate(w => window.amSetEnlarged(w > 390), width);
    assert(await badge.isVisible());
    assert(await badge.evaluate(b => {
      const r = b.getBoundingClientRect();
      const bar = b.parentElement.closest("#am-bar,.topbar");
      return r.left >= 0 && r.right <= innerWidth && r.bottom <= innerHeight &&
        bar.scrollWidth <= bar.clientWidth + 1 && b.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
    }), "review entry clipped or covered at " + width);
    if (float) assert(await page.locator(".mb-pick").evaluate(el => el.getBoundingClientRect().x > 118));
  };
  const snap = async name => {
    if (process.env.AMAIL_UI_SNAP) await page.screenshot({ path: join(process.env.AMAIL_UI_SNAP, "badge-"+name+".png") });
  };
  const expectCount = async n => {
    await page.waitForFunction(n => document.getElementById("count-reviews").textContent === String(n), n);
    assert.match(await badge.innerText(), new RegExp("待审\\s*" + (n > 99 ? "99\\+" : n)));
    assert.equal(await badge.evaluate(b => b.classList.contains("has-items")), n > 0);
    assert.match(await badge.getAttribute("title"), new RegExp("待审 " + n + " 封"));
  };
  await expectCount(6);
  // A superseded failure follows the latest request. A real outage is visible.
  assert.equal(await page.evaluate(async () => {
    const fail = () => Promise.reject(new Error("unavailable"));
    const calls = [fail, () => Promise.resolve({boxes:[]}), fail];
    const boxes = createMailboxes(() => calls.shift()());
    await Promise.all([boxes.refresh(), boxes.refresh()]);
    return boxes.refresh().then(() => "unexpected success", err => err.message);
  }), "unavailable");
  // The host asks for reviews at the same time that a waking panel polls.
  // Both replies contain the new count, but the earlier ticket resolves first.
  await page.waitForLoadState("networkidle");
  count = 7;
  await page.evaluate(() => {
    window.dispatchEvent(new Event("am-open-reviews"));
    document.getElementById("btn-refresh-mail").click();
  });
  await expectCount(7);
  await page.locator("#review-tabs").waitFor();
  await page.waitForLoadState("networkidle");
  assert.equal(await page.locator(".review-open").count(), 7, "stale review list on wake");
  count = 6;
  await page.evaluate(() => window.dispatchEvent(new Event("am-open-reviews")));
  await expectCount(6);
  assert.equal(await page.locator(".review-open").count(), 6);
  await page.keyboard.press("Escape");

  for (const w of float ? [900,390] : [1280,901,820,701,470,409,320,390]) {
    await size(w);
    if ([1280,900,390].includes(w)) await snap((float ? "float-" : "web-") + w);
  }
  if (float) {
    await page.evaluate(() => window.amSetFolded(true));
    await size(390,52);
    await snap("float-folded");
  } else assert.equal(await page.locator("#sidebar.open").count(), 0);
  await badge.click();
  if (float) {
    assert.equal(await page.locator("html.am-folded").count(), 0);
    await page.setViewportSize({width:390,height:680});
  }
  await page.locator("#review-tabs").waitFor();
  assert.equal(await page.locator(".review-open").count(), 6);
  await page.keyboard.press("Escape");
  for (count of [125,0]) {
    await page.locator("#btn-refresh-mail").click();
    await expectCount(count);
    await size(float ? 390 : 320);
  }
  await badge.click();
  await page.locator("#review-history").click();
  await page.keyboard.press("Escape");
  // Simulate a server-side reminder that is about to expire while the dialog is open.
  deadline = Date.now() + 1800;
  await page.locator("#btn-refresh-mail").click();
  await page.waitForLoadState("networkidle");
  await badge.click();
  await page.locator("#review-snoozed").filter({hasText:/稍后提醒 1/}).waitFor();
  await expectCount(1);
  assert.match(await page.locator("#review-list").innerText(), /提醒时间已到/);
  await page.keyboard.press("Escape");
  deadline = 0;
  team.review_history = [];
  await page.locator(".mb-pick").selectOption("team");
  await page.locator("#team-identity").selectOption(agent);
  assert(await page.locator("#btn-reviews").isHidden());
  assert.equal((await badge.innerText()).trim(), "待审");
  await badge.click();
  assert(await page.locator("#modal-reviews").isHidden());
  await page.locator(".toast").getByText(/切回 human/).waitFor();
  assert.equal(await page.locator("#team-identity").inputValue(), agent);
  await page.locator("#team-identity").selectOption(owner);
  await page.locator(".mb-pick").selectOption("internal");

  // Keep the read-only preview open while a desktop turn finishes.
  handed = true;
  count = 2;
  const $ = sel => page.locator(sel);
  await $("#btn-refresh-mail").click();
  await expectCount(3);
  await badge.click();
  await $('.review-item[data-id="worker"] .review-open').click();
  await $("#review-progress").filter({hasText:/核对目标会话/}).waitFor();
  assert(await $("#review-feedback").isHidden());
  Object.assign(transfer, { state:"assigned", has_result:true });
  await $("#review-feedback").waitFor();
  await $(".toast").getByText(/Agent 已返回/).waitFor();
  assert.equal(await $(".review-summary").first().textContent(), feedback.summary);
  assert.equal(await $(".review-session").getAttribute("href"), "codex://threads/"+target);
  assert.match(await badge.getAttribute("title"), /待审 3 封 · 其中待确认 1 封/);
  assert.equal(await $("#review-alert").getAttribute("data-confirm-count"), "1");
  await $("#review-back").click();
  assert.equal(await $(".review-item").first().getAttribute("data-id"), transfer.id);
  assert.match(await $(".review-item").first().innerText(), /待确认/);
  assert(!(await $("#review-list").innerText()).includes(feedback.summary));
  await page.keyboard.press("Escape");
  for (const w of float ? [900,390] : [1280,987,901,820,701,471,410,390,320]) {
    await size(w);
    assert.match(await badge.innerText(), /待确认 1/);
    if ([1280,390,320].includes(w)) await snap((float ? "float-" : "web-") + "ready-" + w);
  }
  if (float) {
    await page.evaluate(() => window.amSetFolded(true));
    await size(390,52);
    await snap("float-ready-folded");
  }
  await badge.click();
  await page.setViewportSize({width:float ? 390 : 1120,height:800});
  // A list refresh can still be in flight when the user starts editing.
  let resume;
  holdRefresh = new Promise(resolve => { resume = resolve; });
  await Promise.all([
    page.waitForRequest(r => r.method() === "GET" && new URL(r.url()).pathname === "/api/mailboxes"),
    $("#review-refresh").click(),
  ]);
  await page.evaluate(() => window.dispatchEvent(new Event("am-open-reviews")));
  await $(".review-open").first().click();
  await $("#review-confirm").waitFor();
  await snap(float ? "float-result" : "web-result");
  assert(await $("#review-detail").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  await $("#review-reply").click();
  assert.equal(await $("#review-input").inputValue(), feedback.draft);
  assert(await $("#review-input").isEditable());
  await $("#review-input").fill("改过的草稿");
  holdRefresh = null;
  resume();
  await page.waitForLoadState("networkidle");
  assert(await $("#review-input").isVisible(), "late list refresh discarded a reply draft");
  await page.evaluate(() => window.dispatchEvent(new Event("am-open-reviews")));
  await page.waitForLoadState("networkidle");
  assert.equal(await $("#review-input").inputValue(), "改过的草稿");
  await $("#review-submit").click();
  assert(await $("#review-submit").isDisabled());
  assert(!await $("#review-consent").isChecked());
  await $("#review-editor").getByText("取消").click();
  await $("#review-return").click();
  assert.equal(await $("#review-input").inputValue(), "");
  await $("#review-editor").getByText("取消").click();
  assert.deepEqual(changes, []);
  await $("#review-back").click();
  feedback.summary = "<img onerror=alert(1)>";
  feedback.draft = "";
  await $(".review-open").first().click();
  await $("#review-feedback").waitFor();
  assert.equal(await $(".review-summary").textContent(), feedback.summary);
  assert.equal(await $("#review-feedback img").count(), 0);
  await $("#review-reply").click();
  assert.equal(await $("#review-input").inputValue(), "");
  assert(await $("#review-submit").isDisabled());
  await $("#review-editor").getByText("取消").click();
  await $("#review-confirm").click();
  await $("#review-submit").click();
  await $("#review-history[aria-pressed=true]").waitFor();
  assert.equal(changes.length, 1);
  assert.equal(changes[0].decision, "handled");
  assert.equal(await $("#review-alert").getAttribute("data-confirm-count"), "0");
  await $(".review-open").click();
  await $("#review-feedback").waitFor();
  assert.equal(await $(".review-summary").textContent(), feedback.summary);
  assert.equal(await $("#review-confirm").count(), 0);
  assert.equal(await $("#review-reply").count(), 0);
  await $("#review-back").click();
  transfer.state = "covered";
  await $("#review-refresh").click();
  await $(".review-item").filter({hasText:/同一对话已答复/}).locator(".review-open").click();
  await $("#review-feedback").waitFor();
  assert.equal(await $(".review-summary").textContent(), feedback.summary);
  await $("#review-back").click();
  Object.assign(transfer, { state:"assigned", has_result:true });
  await $("#review-refresh").click();
  await $("#review-active").filter({hasText:/待处理 3/}).click();
  await $(".review-open").first().click();
  await $("#review-return").click();
  await $("#review-input").fill("仍需核对");
  // The decision has been saved but its follow-up refresh is slow.
  holdRefresh = new Promise(resolve => { resume = resolve; });
  await Promise.all([
    page.waitForRequest(r => r.method() === "GET" && new URL(r.url()).pathname === "/api/mailboxes"),
    $("#review-submit").click(),
  ]);
  await $("#review-back").click();
  await $('.review-item[data-id="worker"] .review-open').click();
  await $("#review-reply").click();
  assert(await $("#review-feedback").isHidden());
  assert.equal(await $("#review-input").inputValue(), "");
  await $("#review-input").fill("新回复");
  holdRefresh = null;
  resume();
  await page.waitForLoadState("networkidle");
  assert.equal(await $("#review-input").inputValue(), "新回复");
  assert.deepEqual(changes.map(x=>x.decision), ["handled","open"]);
  await page.keyboard.press("Escape");
  assert.equal(await $("#review-feedback").textContent(), "");
  assert.deepEqual(errors, []);
  await page.close();
  console.log("PASS", float ? "Float" : "Web", "review entry, live result, owner isolation, editable draft, confirmed history");
}

(async () => {
  const browser = await chromium.launch();
  try {
    await exercise(browser, false);
    await exercise(browser, true);
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode=1;});
