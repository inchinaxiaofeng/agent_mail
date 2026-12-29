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
  let handed = false, router = null, dispatch = null;
  const detail = {};
  const longRequest = [
    "请检查这两个项目的 Windows 兼容性改动，汇总测试结果和合并建议。",
    "1. GlassIsland\n重点核对团队收件范围、验签与已有接收器的协作。",
    "2. Agent Mail\n重点核对文件锁、签名与合批发送前的复核。",
    "附录 · 需验证的场景",
    ...Array.from({length:30}, (_,i) => "用例 " + (i+1) + "  ·  同一目录并发打开多个邮箱"),
  ].join("\n\n");
  let count = 6, deadline = 0, holdRefresh;
  if (float) {
    await page.addInitScript(css => {
      window.__amCSS = css;
      window.webkit = {messageHandlers:{agentMailFloat:{postMessage({action,confirmations}) {
        if (confirmations !== undefined) window.reviewConfirmations = confirmations;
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
          if (!float && transfer.version === "routing" && changes.length === 3) {
            transfer.version = "routing-advanced";
            return route.fulfill({status:409, json:{error:"项目已启动，进度已更新"}});
          }
          const result = transfer.has_result || transfer.replyIssue || ["handled","covered","following"].includes(transfer.state);
          const events = dispatch ? [dispatch] : [];
          if (!dispatch || transfer.state !== "assigning") events.push({state:transfer.state, at:Date.now()/1000, target});
          if (transfer.replyIssue) Object.assign(events.at(-1), {during_route:true, note:"回复未确认"});
          return route.fulfill({json:{state: transfer.state, router,
            targets:[{label:"既有会话", token:"manual", session:target}],
            body:router ? longRequest : "桌面收件提醒正常吗？", feedback:result ? feedback : null, events, ...detail}});
        }
        changes.push(post);
        if (post.action === "review-route") {
          dispatch = {state:"assigning", at:Date.now()/1000, target:post.session,
            instruction:post.instruction, work:post.work, progress:"Router 正在选择项目"};
          Object.assign(transfer, {state:"assigning", turn_id:null, routed:true, has_result:false, version:"routing", target:post.session});
          return route.fulfill({json:{state:transfer.state}});
        }
        if (post.action === "review-follow" || post.rework) {
          transfer.state = post.action === "review-follow" || detail.follow ? "following" : "assigning";
          transfer.has_result = false;
          transfer.follow_note = "正在复核原问题";
          return route.fulfill({json:{state:transfer.state}});
        }
        assert.equal(post.action, "review-confirm");
        transfer.confirmed = transfer.state === "followed" && post.decision === "handled";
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
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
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
  assert.equal(await $("#review-route").count(), 0);
  assert.equal(await $("#review-input").inputValue(), "");
  await $("#review-input").fill("新回复");
  holdRefresh = null;
  resume();
  await page.waitForLoadState("networkidle");
  assert.equal(await $("#review-input").inputValue(), "新回复");
  assert.deepEqual(changes.map(x=>x.decision), ["handled","open"]);
  await page.keyboard.press("Escape");
  assert.equal(await $("#review-feedback").textContent(), "");

  // Human instructions must stay internal. Use each surface to exercise one permission level.
  const surface = float ? "float" : "web", work = float;
  await page.evaluate(theme => document.documentElement.dataset.theme = theme, float ? "light" : "dark");
  router = {session:"invalid", label:"本机 Codex Router", replies:float};
  Object.assign(transfer, {subject:"请审核两个项目的 Windows 兼容性改动", version:"ready", turn_id:null, target:null});
  await $(".toast-close").evaluateAll(buttons => buttons.forEach(b => b.click()));
  const worker = $('.review-item[data-id="worker"] .review-open');
  await badge.click();
  await $("#review-refresh").click();
  await worker.click();
  await $("#review-assign").waitFor();
  assert.equal(await $("#review-route").count(), 0);
  await $("#review-back").click();
  router.session = "00000000-0000-0000-0000-000000000002";
  await worker.click();
  await $("#review-route.btn-primary:first-child").waitFor();
  assert.equal(await $("#review-reply.btn-primary").count(), 0);
  assert((await $("#review-reply").innerText()).includes(transfer.from));
  await snap(surface+"-route-actions");
  await $("#review-assign").click();
  await $("#review-input").selectOption("manual");
  assert(await $("#review-submit").isEnabled());
  await $("#review-editor").getByText("取消").click();
  await $("#review-route").click();
  assert.equal(await $("#review-input").getAttribute("maxlength"), "2000");
  assert.equal(await $("#review-route-hint").getAttribute("title"), router.session);
  assert.match(await $("#review-route-hint").innerText(), /直接答复.*复用/);
  assert.match(await $("#review-route-limits").innerText(), float ?
    /直接回给原发件人.*仅拟稿/ : /默认只读.*不会自动回信/);
  await $("#review-input").fill("   \n ");
  assert(await $("#review-submit").isDisabled());
  await $("#review-input").fill("只给 Router 的内容");
  await $("#review-route-work").check();
  await $("#review-editor").getByText("取消").click();
  await $("#review-reply").click();
  assert.equal(await $("#review-input").inputValue(), "");
  await $("#review-editor").getByText("取消").click();
  await $("#review-route").click();
  assert(!await $("#review-route-work").isChecked());
  const instruction = "按项目分别核对这两个 PR。\n" + (work ? "修复项目内的问题，汇总风险。" : "请列出风险和合并建议。");
  await $("#review-input").fill(" " + instruction + " ");
  if (work) await $("#review-route-work").check();
  if (float) assert(await page.evaluate(() => window.amHasDraft()));
  assert(await $("#review-detail").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  await snap(surface+"-route-form");
  await $("#review-submit").click();
  await worker.filter({hasText:/查看进度/}).waitFor();
  assert.equal(changes.length, 3);
  assert.deepEqual(changes.at(-1), {id:transfer.id, store_id:"team", identity:owner, receiver:agent,
    version:"ready", action:"review-route", session:router.session, instruction, work, confirm:true});
  await worker.click();
  await $("#review-progress").filter({hasText:/正在选择项目/}).waitFor();
  assert((await $(".review-instruction").textContent()).includes(instruction));
  assert((await $(".review-instruction").textContent()).includes(work ? "允许项目内修改文件" : "只读"));
  assert.equal(await $("#review-route").count(), 0);
  const projects = [{label:"Agent Mail", session:target}, {label:"GlassIsland", session:"javascript:alert(1)"}];
  dispatch.projects = projects;
  dispatch.progress = "已分给两个项目，正在等待汇总";
  transfer.version = "started";
  await $("#review-progress").filter({hasText:/等待汇总/}).waitFor();
  assert.equal(await $(".review-project-link").getAttribute("href"), "codex://threads/"+target);
  await snap(surface+"-route-progress");
  Object.assign(feedback, {session:router.session, summary:"两项检查已完成，建议补充 Windows 联测后再合并。", projects:[
    {...projects[0], summary:"文件锁行为已核对。"}, {...projects[1], summary:"建议补测多人收件。"}]});
  router.context = "上次要求\n"+instruction+"\n上次结论\n"+feedback.summary;
  Object.assign(transfer, {state:"assigned", version:"ready-result", turn_id:feedback.turn_id, has_result:true});
  await $("#review-confirm").waitFor();
  assert.match(await $("#review-feedback").innerText(), /Router 汇总/);
  assert.equal(await $(".review-project").count(), 2);
  assert.equal(await $(".review-project-link").getAttribute("href"), "codex://threads/"+target);
  assert.equal(await $(".review-session").getAttribute("href"), "codex://threads/"+router.session);
  assert.match(await badge.getAttribute("title"), /待确认 1 封/);
  await $(".toast-close").evaluateAll(buttons => buttons.forEach(b => b.click()));
  await snap(surface+"-route-result");
  await $("#review-route").filter({hasText:"打回 Router 继续处理"}).click();
  assert.match(await $("#review-route-hint").innerText(), /结合上次结论/);
  assert.equal(await $("#review-route-context").textContent(), router.context);
  assert.equal(await $("#review-input").inputValue(), "");
  assert(!await $("#review-route-work").isChecked());
  assert(await $("#review-submit").isDisabled());
  await snap(surface+"-route-more");
  await $("#review-editor").getByText("取消").click();
  assert(await $("#review-return").isVisible());
  await $("#review-reply").click();
  assert.equal(await $("#review-input").inputValue(), "");
  await $("#review-back").click();
  feedback.projects[1] = {label:"<img onerror=alert(1)>", session:target+"/extra", summary:"<img> "+"x".repeat(1000)};
  dispatch.instruction = "<img> " + "z".repeat(1900);
  await worker.click();
  await $("#review-log summary").click();
  assert.equal(await $("#review-detail img").count(), 0);
  assert.equal(await $(".review-project-link").count(), 1);
  assert.equal(await $(".review-project .review-summary").last().textContent(), feedback.projects[1].summary);
  assert(await $("#review-detail").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  assert.equal(changes.length, 3);
  const again = async (state, history = false) => {
    await $("#review-back").click();
    Object.assign(transfer, {state, has_result:state==="assigned", turn_id:feedback.turn_id, version:"new-"+state});
    await $("#review-refresh").click();
    if (history) await $("#review-history").click();
    await worker.click();
    await $("#review-thread:enabled").waitFor();
  };
  const previous = {...feedback};
  Object.assign(feedback, {projects:[], summary:"**直接回答**\n<img> 仅供本机查看"});
  await again("assigned");
  assert.match(await $("#review-feedback").innerText(), /Router 答复/);
  assert.equal(await $("#review-feedback img").count(), 0);
  assert.equal(await $("#review-feedback .review-summary strong").innerText(), "直接回答");
  assert.equal(await $(".review-project-link").count(), 0);
  await $("#review-route").filter({hasText:"打回 Router 继续处理"}).waitFor();
  Object.assign(feedback, previous);
  transfer.replyIssue = true;
  await again("failed");
  assert.match(await $("#review-feedback").innerText(), /Router 汇总/);
  assert.match(await $("#review-progress").innerText(), /回复未确认/);
  await $("#review-reply").click();
  assert.equal(await $("#review-input").inputValue(), "");
  delete transfer.replyIssue;
  await again("assigned");
  await $("#review-route").click();
  await $("#review-input").fill("核对上次风险");
  await $("#review-submit").click();
  await worker.filter({hasText:/查看进度/}).click();
  assert.equal(changes.at(-1).instruction, "核对上次风险");
  assert(!("context" in changes.at(-1)));
  dispatch.projects = projects;
  dispatch.work = true;
  await again("uncertain");
  assert.equal(await $("#review-route").count(), 0);
  assert.equal(await $(".review-project-link").getAttribute("href"), "codex://threads/"+target);
  await again("failed");
  await $("#review-route").click();
  assert.equal(await $("#review-input").inputValue(), dispatch.instruction);
  assert(!await $("#review-route-work").isChecked());
  transfer.reply = "sent-before";
  router.context = "内部参考 <img>";
  await again("handled", true);
  assert.match(await $("#review-meta").innerText(), /已回复/);
  assert.equal(await $("#review-reply").count(), 0);
  await $("#review-route").filter({hasText:"另交 Router 跟进"}).click();
  assert.equal(await $("#review-route-context img").count(), 0);
  assert.equal(await $("#review-input").inputValue(), "");
  await $("#review-input").fill("追踪先前已回复的来信");
  await $("#review-submit").click();
  await worker.filter({hasText:/查看进度/}).click();
  await again("assigned");
  assert.equal(await $("#review-reply").count(), 0);
  assert(await $("#review-confirm").isVisible());
  assert.equal(changes.length, 5);
  assert(changes.slice(2).every(x => x.action === "review-route"));
  await checkFollowup({page, $, surface, badge, snap, worker, changes, transfer, detail, feedback, router, target, again});
  assert.deepEqual(errors, []);
  await page.close();
  console.log("PASS", float ? "Float" : "Web", "review entry, live result, owner isolation, editable draft, confirmed history, Router dispatch, progress and summary");
}

async function checkFollowup({page, $, surface, badge, snap, worker, changes, transfer, detail, feedback, router, target, again}) {
  const question = {subject:"联测 · 空闲唤醒", linked:false, anchor:"q1", grant:"token",
    project:"Desktop", session:target, created:new Date().toISOString()};
  const dismiss = () => $(".toast-close").evaluateAll(buttons => buttons.forEach(b => b.click()));
  // A manual session can receive an explicit rework. The old return-only
  // action above still omits that grant.
  delete feedback.projects;
  transfer.routed = false;
  transfer.target = feedback.session = target;
  detail.can_rework = true;
  detail.owners = [question,{...question,linked:true,anchor:"same-thread"}];
  await again("assigned");
  assert(await $("#review-confirm:first-child + #review-rework").isVisible());
  await $("#review-follow").click();
  assert.equal(await $("#review-owner").inputValue(), "same-thread");
  await $("#review-editor").getByText("取消").click();
  await $("#review-rework").click();
  await $("#review-input").fill("核对原信的最后一项。");
  await $("#review-submit").click();
  await $("#review-list").waitFor();
  assert.equal(changes.at(-1).action,"review-confirm");
  assert.equal(changes.at(-1).rework,true);
  await worker.click();
  transfer.routed = true;
  transfer.target = feedback.session = router.session;
  detail.owners = [question];
  feedback.projects = [{label:"Agent Mail", session:target, summary:"已核对文件锁。"}];
  feedback.summary = "原交办已核对 Windows 兼容性。";
  router.context = feedback.summary;
  await again("assigned");
  assert(await $("#review-confirm:first-child + #review-route").isVisible());
  await dismiss();
  await $("#review-follow").click();
  assert.equal(await $("#review-cold").count(), 0);
  assert.equal(await $("#review-owner").inputValue(), "");
  assert(await $("#review-submit").isDisabled());
  await $("#review-owner").selectOption(question.anchor);
  assert.match(await $("#review-editor").innerText(), /不同对话/);
  assert(await $("#review-submit").isEnabled());
  await snap(surface+"-follow-owner");
  await $("#review-submit").click();
  await worker.filter({hasText:/查看进度/}).waitFor();
  assert.equal(changes.at(-1).action,"review-follow");
  assert.equal(changes.at(-1).mode,"track");
  assert.equal(changes.at(-1).anchor,question.anchor);
  assert(!("body" in changes.at(-1)));
  detail.owners = [];
  const task = detail.follow = {phase:"watch", question_subject:question.subject, linked:false,
    question:question.anchor, seen:[], plan:{session:target, identity:transfer.identity, peer:transfer.from,
      criteria:"核实空闲时是否自动唤醒。"}};
  await worker.click();
  await $("#review-check-follow").waitFor();
  assert.match(await $("#review-feedback").innerText(), /原交办 · Router 汇总/);
  assert.equal(await $("#review-confirm").count(),0);
  const finish = (version, conclusion) => {
    Object.assign(transfer,{state:"followed", version, has_result:true, turn_id:null, follow_note:conclusion});
    Object.assign(task,{phase:"done", conclusion, quotes:["回复中的 <img> 纯文本"], seen:["answer-1"]});
    detail.can_rework = true;
  };
  finish("follow-1","跟进问题已核对，无重复唤醒。");
  await $("#review-confirm").waitFor();
  await $(".toast").getByText(/已返回跟进结论/).waitFor();
  assert.match(await badge.getAttribute("title"),/待确认 1 封/);
  assert.equal(await $("#review-alert").getAttribute("data-confirm-count"),"1");
  if (surface === "float") assert.equal(await page.evaluate(() => window.reviewConfirmations),1);
  await $("#review-back").click();
  assert.equal(await $(".review-item").first().getAttribute("data-id"),transfer.id);
  assert.match(await $(".review-item").first().innerText(),/待确认 · 原会话/);
  assert(!(await $("#review-list").innerText()).includes(task.conclusion));
  await snap(surface+"-follow-ready");
  await worker.filter({hasText:"查看结果"}).click();
  await $("#review-rework").waitFor();
  assert(await $("#review-confirm:first-child + #review-route + #review-rework").isVisible());
  assert.equal(await $("#review-reply").count(),0);
  const report = $(".review-follow-report");
  assert((await report.innerText()).includes(task.conclusion));
  assert((await report.innerText()).includes("不同对话 · "+question.subject));
  assert((await $("#review-feedback").innerText()).includes(feedback.summary));
  assert.equal(await $("#review-feedback img").count(),0);
  assert(await $("#review-detail").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
  await dismiss();
  await snap(surface+"-follow-result");
  await $("#review-route").filter({hasText:"打回 Router 继续处理"}).click();
  assert(!await $("#review-route-work").isChecked());
  assert(await $("#review-submit").isDisabled());
  await $("#review-editor").getByText("取消").click();
  await $("#review-rework").click();
  assert.match(await $("#review-editor").innerText(),/不同对话.*不会自动发信/);
  assert.equal(await $("#review-input").getAttribute("maxlength"),"300");
  await $("#review-input").fill("   ");
  assert(await $("#review-submit").isDisabled());
  const note = "请补充空闲时长和自动唤醒的直接依据。";
  await $("#review-input").fill(note);
  await snap(surface+"-follow-rework");
  await $("#review-submit").click();
  await worker.filter({hasText:"查看进度"}).waitFor();
  assert.deepEqual(changes.at(-1),{action:"review-confirm",decision:"open",rework:true,note,version:"follow-1",
    id:transfer.id,identity:"human@alice",receiver:transfer.identity,store_id:transfer.store_id});
  assert.equal(await $("#review-alert").getAttribute("data-confirm-count"),"0");
  finish("follow-2","经补充核对，空闲 80 秒后自动唤醒，未重复。");
  await $("#review-refresh").click();
  await worker.filter({hasText:"查看结果"}).click();
  await $(".toast").getByText(/已返回跟进结论/).waitFor();
  assert((await report.innerText()).includes(task.conclusion));
  await $("#review-confirm").click();
  await $("#review-submit").click();
  await $("#review-history[aria-pressed=true]").waitFor();
  assert.equal(changes.at(-1).decision,"handled");
  assert.equal(changes.at(-1).rework,undefined);
  assert.equal(await $("#review-alert").getAttribute("data-confirm-count"),"0");
  assert.match(await $("#review-list").innerText(),/已确认完成/);
  await worker.click();
  await $("#review-feedback").waitFor();
  assert((await report.innerText()).includes(task.conclusion));
  assert((await $("#review-feedback").innerText()).includes(feedback.summary));
  assert.equal(await $("#review-actions button").count(),0);
  assert.equal(changes.length,9);
  await dismiss();
  await snap(surface+"-follow-history");
  // A different verdict is returned to the Router, not the follow-up owner.
  await $("#review-back").click();
  transfer.confirmed = false;
  finish("follow-3","另一个待核对的跟进结论");
  await $("#review-refresh").click();
  await $("#review-active").filter({hasText:/待处理 3/}).click();
  await worker.click();
  await $("#review-route").click();
  await $("#review-input").fill("补充项目内实际核查依据");
  await $("#review-submit").click();
  await worker.filter({hasText:"查看进度"}).waitFor();
  assert.equal(changes.length,10);
  assert.deepEqual(changes.at(-1), {action:"review-route", instruction:"补充项目内实际核查依据",
    work:false, confirm:true, version:"follow-3", session:router.session, store_id:transfer.store_id,
    id:transfer.id, identity:"human@alice",receiver:transfer.identity});
  console.log("PASS",surface,"follow-up explicit source, results, badges, rework, confirmation and history");
}

(async () => {
  const browser = await chromium.launch();
  try {
    await Promise.all([exercise(browser, false), exercise(browser, true)]);
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode=1;});
