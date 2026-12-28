// Chromium drives the real local HTTP server. The fixture substitutes only Desktop transport.
const {chromium} = require("playwright");
const {join} = require("node:path");
const {readFileSync} = require("node:fs");
const assert = require("node:assert/strict");
const panel = join(__dirname, "../macos/FloatingPanel");
const [url,mode] = process.argv.slice(2);
const float = mode === "float";
(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({viewport:float ? {width:390,height:740} : {width:1210,height:800}});
  const errors = [],posts = [];
  page.setDefaultTimeout(7000);
  page.on("pageerror",err=>errors.push(err.message));
  page.on("request",r=>{
    if (r.url().endsWith("/api/mailboxes") && r.method() === "POST") posts.push(r.postDataJSON());
  });
  const $ = s => page.locator(s);
  const snap = async name => {
    if (process.env.AMAIL_REVIEW_SHOTS) await page.screenshot({path:join(process.env.AMAIL_REVIEW_SHOTS,mode+"-"+name+".png")});
  };
  try {
    if (float) {
      await page.addInitScript(css=>{
        window.__amCSS=css;
        window.webkit={messageHandlers:{agentMailFloat:{postMessage(){}}}};
      },readFileSync(join(panel,"panel.css"),"utf8"));
      await page.addInitScript({path:join(panel,"identity.js")});
    }
    await page.goto(url);
    if (float) await page.addScriptTag({path:join(panel,"panel.js")});
    const open = async () => {
      await $(float?"#am-reviews":"#btn-reviews").click();
      await $("#review-tabs").waitFor();
    };
    const detail = async () => {
      await $(".review-open").first().click();
      await page.waitForFunction(()=>document.querySelector("#review-body").textContent.trim()==="Please check?");
    };
    await open();
    await $("#review-legacy").click();
    await detail();
    await $("#review-reopen").click();
    await $(".review-open").waitFor();
    await detail();
    await snap("open");
    await $("#review-later").click();
    await $("#review-input").selectOption("15");
    await $("#review-submit").click();
    await $("#review-list").getByText(/提醒时间/).waitFor();
    assert.equal(await $("#count-reviews").textContent(), "0");
    await page.reload();
    if (float) await page.addScriptTag({path:join(panel,"panel.js")});
    await open();
    await $("#review-snoozed").click();
    await detail();
    await $("#review-reopen").click();
    await $(".review-open").waitFor();
    assert.equal(await $("#count-reviews").textContent(), "1");
    await detail();
    await $("#review-ignore").click();
    assert(await $("#review-submit").isDisabled());
    await $("#review-input").fill("已当面解决");
    if (float) assert(await page.evaluate(() => window.amHasDraft()));
    await $("#review-submit").click();
    await $("#review-list").getByText(/无需回复/).waitFor();
    await page.keyboard.press("Escape");
    await open();
    await $("#review-history").click();
    await detail();
    assert.match(await $("#review-progress").innerText(),/已当面解决/);
    await $("#review-reopen").click();
    await $(".review-open").waitFor();
    await detail();
    await $("#review-assign").click();
    assert(await $("#review-submit").isDisabled());
    await $("#review-input").selectOption({index:1});
    await $("#review-submit").click();
    await $("#review-list").getByText(/未成功/).waitFor();
    await detail();
    await $("#review-reply").click();
    await $("#review-input").fill("Draft only");
    await $("#review-submit").click();
    assert.equal(posts.filter(p=>p.action==="review-reply").length,0);
    await $("#review-editor").getByText("修改").click();
    await $("#review-input").fill("Confirmed answer");
    await $("#review-submit").click();
    assert(await $("#review-input").evaluate(el=>el.readOnly));
    if (float) assert(await page.evaluate(() => window.amHasDraft()));
    assert(await $("#review-submit").isDisabled());
    await $("#review-consent").check();
    await snap("confirm");
    assert(await $("#review-detail").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    await $("#review-submit").click();
    await $("#review-list").getByText(/已回复/).waitFor();
    assert.doesNotMatch(await $("#review-list").innerText(), /任务已完成|已处理/);
    await detail();
    assert.equal(posts.filter(p=>p.action==="review-reply").length,1);
    assert.equal(posts.filter(p=>p.action==="review-assign").length,1);
    assert.deepEqual(errors,[]);
    console.log("PASS",mode,"real HTTP restore, defer, ignore, history, busy handoff, edited confirmed reply");
  } catch (err) {
    await snap("error");
    console.error("dialog",await $("#modal-reviews").innerText(), errors);
    throw err;
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
