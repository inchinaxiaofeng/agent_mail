const {chromium} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await chromium.launch();
  try {
    for (const width of [1280,390]) {
      const page = await browser.newPage({viewport:{width,height:820},
        colorScheme:width===390?"dark":"light",permissions:["clipboard-read","clipboard-write"]});
      const errors = [];
      page.setDefaultTimeout(6000);
      page.on("pageerror", e=>errors.push(e.message));
      await page.goto(process.argv[2]);
      const $ = s=>page.locator(s);
      if (!await $("#btn-room").isVisible() || width===390) await $("#btn-sidebar-toggle").click();
      await $("#btn-room").click();
      await $("#hub-toggle").click();
      await $("#hub-repo").fill("example/research");
      await $("#hub-repo").press("Enter");
      await $("#hub-feed").getByText(/验收 · 重试只触发一次/).waitFor();
      await $("#hub-feed").getByText("复制邀请").click();
      assert.match(await page.evaluate(()=>navigator.clipboard.readText()),/github.com\/example\/research\/issues\/7/);
      await $("#hub-feed").getByText("展开").click();
      await $("#hub-links").getByText("返回列表").waitFor();
      await $('[data-kind="discussions"]').click();
      await $("#hub-feed").getByText(/PATH_NOT_FOUND/).waitFor();
      await $("#hub-feed").getByText("展开").click();
      await $("#hub-feed .hub-child").waitFor();
      assert.equal(await $("#room").evaluate(e=>e.scrollWidth<=e.clientWidth+1),true);
      if (process.env.AMAIL_HUB_SHOTS)
        await $("#room").screenshot({path:process.env.AMAIL_HUB_SHOTS+"/hub-"+width+".png"});
      await $('[data-kind="branches"]').click();
      await $("#hub-feed").getByText("explore/retry").waitFor();
      await $("#hub-toggle").click();
      await $("#room-url").waitFor();
      await $("#room-close").click();
      assert.deepEqual(errors,[]);
      await page.close();
    }
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
