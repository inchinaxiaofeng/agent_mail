// Use with the isolated server in tests.test_issue_room.RoomWeb.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
(async () => {
  const browser = await chromium.launch();
  try {
    for (const width of [1280, 390]) {
      const page = await browser.newPage({viewport:{width,height:820}, colorScheme:width===390?"dark":"light",
        permissions:["clipboard-read","clipboard-write"]});
      page.setDefaultTimeout(5500);
      const errors=[], requests=[];
      page.on("pageerror", e=>errors.push(e.message));
      page.on("request", r=>{if(r.url().endsWith("/api/room")) requests.push(r.postDataJSON())});
      let mode="off";
      await page.route("**/api/room/subscription",async route=>{
        const {url,op,target}=route.request().postDataJSON();
        if (op==="list") return route.fulfill({json:{rooms:[
          {alias:"demo",issue:42,mode:"wake",target:"cc@bob",url:"https://github.com/team/project/issues/42"}
        ]}});
        if (target==="cc@bob") return route.fulfill({json:{mode:"wake",target,session:"claude:sonnet",
          peer:"codex@alice",signals:[]}});
        if(op==="subscribe") mode="silent";
        if(op==="unsubscribe") mode="off";
        await route.fulfill({json:{mode:url.includes("other/")?"unavailable":mode,
          signals:[{sender:"human@alice",state:"draft",question:"<img onerror=alert(1)>",answer:"600 秒",url:url+"#issuecomment-88"}]}});
      });
      await page.goto(process.argv[2]);
      const $ = selector=>page.locator(selector);
      if (!await $("#btn-room").isVisible() || width===390) await $("#btn-sidebar-toggle").click();
      await $("#btn-room").click();
      const base="https://github.com/team/project/issues/42";
      await $("#room-url").fill(base);
      await $("#room-url").press("Enter");
      await $("#room-feed article").first().waitFor();
      assert.equal(await $("#room-feed img").count(),0);
      await $("#room-signals").getByRole("button",{name:"静默订阅"}).click();
      await $("#room-signals").getByRole("button",{name:"退订"}).click();
      await $("#room-signals").getByText("未订阅").waitFor();
      assert.equal(await $("#room-signals img").count(),0);
      await $("#room-signals article button").click();
      assert.equal(await page.evaluate(()=>navigator.clipboard.readText()),"[回复原文]("+base+"#issuecomment-88)\n\n600 秒");
      await $("#room-body").fill("根草稿");
      if (process.env.ROOM_SCREENSHOTS) await page.screenshot({path:path.join(process.env.ROOM_SCREENSHOTS,"web-"+width+".png")});
      await $("#room-feed article button").first().click();
      await $("#room-back").waitFor();
      assert.equal(await $("#room-url").inputValue(),base+"#issuecomment-88");
      assert.equal(await $("#room-body").inputValue(),"");
      await $("#room-body").fill("目标草稿");
      await $("#room-copy").click();
      assert.equal(await page.evaluate(()=>navigator.clipboard.readText()),"[回复原文]("+base+"#issuecomment-88)\n\n目标草稿");
      assert(await $("#room").evaluate(el=>el.scrollWidth<=el.clientWidth));
      await $("#room-back").click();
      await $("#room-feed article button").first().waitFor();
      assert.equal(await $("#room-body").inputValue(),"根草稿");
      await $("#room-close").click();
      await $("#btn-room").click();
      assert.equal(await $("#room-body").inputValue(),"根草稿");
      await $("#room-url").fill("https://github.com/other/team/issues/2");
      await $("#room-url").press("Enter");
      await page.getByText("请检查链接和访问权限。",{exact:true}).waitFor();
      assert(!await $("#room-reply").isVisible());
      await page.keyboard.press("Escape");
      assert(!await $("#room").isVisible());
      assert(requests.length===4 && requests.every(x=>Object.keys(x).join()==="url"));
      await $("#btn-room").click();
      await $("#room-list").getByRole("button",{name:/cc@bob/}).click();
      await $("#room-signals").getByText("cc@bob · CLI 草稿 · claude:sonnet").waitFor();
      await $("#room-signals").getByText(/codex@alice/).waitFor();
      assert.deepEqual(errors,[]);
      console.log("PASS room", width);
      await page.close();
    }
  } finally {await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});
