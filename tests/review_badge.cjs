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
  let count = 6, deadline = 0;
  if (float) {
    await page.addInitScript(css => {
      window.__amCSS = css;
      window.webkit = {messageHandlers:{agentMailFloat:{postMessage({action}) {
        if (action === "expand") window.amSetFolded(false);
      }}}};
    }, readFileSync(join(panel, "panel.css"), "utf8"));
    await page.addInitScript({ path: join(panel, "identity.js") });
  }
  await page.route("**/*", route => {
    const req = route.request(), path = new URL(req.url()).pathname;
    if (path === "/") return route.fulfill({ path: join(web, "index.html") });
    if (/^\/static\/(?:vendor\/)?[\w.-]+$/.test(path)) return route.fulfill({ path: join(web, path.slice(8)) });
    if (path === "/api/mailboxes" && req.method() === "GET") {
      team.reviews = Array.from({length: count}, (_,i) => ({...row, id: String(i)}));
      if (deadline) {
        const waiting = Date.now() < deadline;
        const item = {...row, id:"due1", remind_at:deadline/1000, state:waiting ? "snoozed" : "due"};
        team.review_history = waiting ? [item] : [];
        team.reviews = waiting ? [] : [item];
      }
      return route.fulfill({json:{boxes:[team], internal_reviews:[]}});
    }
    if (req.method() === "POST") assert.equal(req.postDataJSON().action, "list");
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
  assert.deepEqual(errors, []);
  await page.close();
  console.log("PASS", float ? "Float" : "Web", "review entry, live count, history, owner isolation");
}

(async () => {
  const browser = await chromium.launch();
  try {
    await exercise(browser, false);
    await exercise(browser, true);
  } finally { await browser.close(); }
})().catch(e => {console.error(e); process.exitCode=1;});
