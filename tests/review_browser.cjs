// Chromium drives the real local HTTP server. The fixture substitutes only Desktop transport.
const {chromium} = require("playwright");
const {join} = require("node:path");
const {readFileSync} = require("node:fs");
const assert = require("node:assert/strict");
const panel = join(__dirname, "../macos/FloatingPanel");
const [url,mode,decision] = process.argv.slice(2);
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
    if (decision) {
      await detail();
      await $("#review-correct").click();
      await $("#review-input").fill("只回复最小配置。");
      await $("#review-submit").click();
      await $("#review-feedback").getByText("这是新方案。").waitFor();
      assert.deepEqual(await $("#review-actions > button").allTextContents(),["忽略","同意","拒绝","纠正"]);
      assert.equal(posts.filter(p=>p.action==="review-reply").length,0);
      assert.match(await $("#review-progress").innerText(), /本人已审核并拒绝本次请求/);
      await snap("replanned");
      await $("#review-"+decision).click();
      await $("#review-list").getByText(/已回复/).waitFor();
      assert.deepEqual(posts.filter(p=>p.action==="review-reply").map(p=>p.resolution),[decision]);
      assert.deepEqual(errors,[]);
      console.log("PASS",mode,"correct then",decision);
      return;
    }
    await $("#review-legacy").click();
    await detail();
    await $("#review-reopen").click();
    await $(".review-open").waitFor();
    await detail();
    await snap("open");
    const more = () => $("#review-actions .review-tools > summary").click();
    await more();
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
    assert.deepEqual(await $("#review-actions > button").allTextContents(),["忽略","同意","拒绝","纠正"]);
    await $("#review-ignore").click();
    await $("#review-list").getByText(/无需回复/).waitFor();
    await page.keyboard.press("Escape");
    await open();
    await $("#review-history").click();
    await detail();
    assert.match(await $("#review-progress").innerText(),/已忽略/);
    await $("#review-reopen").click();
    await $(".review-open").waitFor();
    await detail();
    await more();
    await $("#review-assign").click();
    assert(await $("#review-submit").isDisabled());
    await $("#review-input").selectOption({index:1});
    await $("#review-submit").click();
    await $("#review-list").getByText(/未成功/).waitFor();
    await detail();
    await more();
    await $("#review-write").click();
    await $("#review-input").fill("Draft only");
    await $("#review-submit").click();
    assert.equal(posts.filter(p=>p.action==="review-reply").length,0);
    await more();
    await $("#review-write").click();
    await $("#review-input").fill("Confirmed answer");
    if (float) assert(await page.evaluate(() => window.amHasDraft()));
    await $("#review-submit").click();
    assert.equal(await $("#review-feedback .review-summary").innerText(),"Confirmed answer");
    await snap("confirm");
    assert(await $("#review-detail").evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    await $("#review-approve").click();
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
