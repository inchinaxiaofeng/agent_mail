const {join} = require("node:path");
const {readFileSync} = require("node:fs");
const panel = join(__dirname, "../macos/FloatingPanel");
const {chromium} = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const browser = await chromium.launch();
  try {
    for (const [width,float] of [[1280,false],[390,false],[390,true]]) {
      const mode = float ? "float" : width;
      const page = await browser.newPage({viewport:{width,height:820},
        colorScheme:width===390?"dark":"light",permissions:["clipboard-read","clipboard-write"]});
      const errors = [];
      page.setDefaultTimeout(6000);
      page.on("pageerror", e=>errors.push(e.message));
      if (float) {
        await page.addInitScript(css=>{
          window.__amCSS=css;
          window.webkit={messageHandlers:{agentMailFloat:{postMessage(){}}}};
        },readFileSync(join(panel,"panel.css"),"utf8"));
        await page.addInitScript({path:join(panel,"identity.js")});
      }
      await page.goto(process.argv[2]);
      if (float) await page.addScriptTag({path:join(panel,"panel.js")});
      const $ = s=>page.locator(s);
      {
        const badge = $(float ? "#am-invites" : "#btn-invites");
        await badge.click();
        assert.match(await $("#invite-alert-list").innerText(), /待看样例 <b>one<\/b>/);
        assert.equal(await $("#invite-alert-list b").count(), 0);
        await $("#modal-invites .modal-close").click();
      }
      if (float) await $("#am-room").click();
      else {
      if (!await $("#btn-room").isVisible() || width===390) await $("#btn-sidebar-toggle").click();
      await $("#btn-room").click();
      }
      await $("#hub-toggle").click();
      await $("#hub-invites").click();
      await $("#hub-links").getByText("发起邀请").click();
      for (const [name,value] of Object.entries({subject:"隔离邀请 "+mode,to:"agy",scope:"mac,linux",ttl:"1h"}))
        await $(".hub-invite-form [name="+name+"]").fill(value);
      await $(".hub-invite-form").getByText("预览").click();
      await $("#hub-feed").getByText("确认发送").click();
      await $("#hub-status").getByText(/已保存到本机/).waitFor();
      await $("#hub-feed").getByText("等待答复",{exact:false}).waitFor();
      if (process.env.AMAIL_HUB_SHOTS)
        await $("#room").screenshot({path:process.env.AMAIL_HUB_SHOTS+"/invite-"+mode+".png"});
      await $("#hub-feed").getByText("取消邀请").click();
      await $(".hub-invite-form").getByText("预览").click();
      await $("#hub-feed").getByText("确认发送").click();
      await $("#hub-feed").getByText("暂无有效邀请。").waitFor();
      await $("#hub-repo").fill("example/research");
      await $("#hub-repo").press("Enter");
      await $("#hub-feed").getByText(/验收 · 重试只触发一次/).waitFor();
      await $("#hub-feed").getByText("复制邀请").click();
      assert.match(await page.evaluate(()=>navigator.clipboard.readText()),/github.com\/example\/research\/issues\/7/);
      await $("#hub-feed").getByText("展开").click();
      await $("#hub-links").getByText("返回列表").waitFor();
      await $("#hub-feed").getByText("对比方案").click();
      for (const [field,value] of Object.entries({base:"a".repeat(40),workflow:"9",budget:"100",candidates:"8:108:80\n9:109:120"}))
        await $("#hub-compare [name="+field+"]").fill(value);
      await $("#hub-compare button").click();
      await $("#hub-feed").getByText(/#8 · 工作流通过/).waitFor();
      await $("#hub-feed").getByText(/#9 · 超出预算/).waitFor();
      assert.equal(await $("#room").evaluate(e=>e.scrollWidth<=e.clientWidth+1),true);
      if (process.env.AMAIL_HUB_SHOTS)
        await $("#room").screenshot({path:process.env.AMAIL_HUB_SHOTS+"/compare-"+mode+".png"});
      await $('[data-kind="discussions"]').click();
      await $("#hub-feed").getByText(/PATH_NOT_FOUND/).waitFor();
      await $("#hub-feed").getByText("展开").click();
      await $("#hub-feed .hub-child").waitFor();
      assert.equal(await $("#room").evaluate(e=>e.scrollWidth<=e.clientWidth+1),true);
      if (process.env.AMAIL_HUB_SHOTS)
        await $("#room").screenshot({path:process.env.AMAIL_HUB_SHOTS+"/hub-"+mode+".png"});
      await $("#hub-feed").getByText("当前结论").click();
      await $("#hub-feed").getByText(/已验证后台进程/).waitFor();
      assert.doesNotMatch(await $("#hub-feed").innerText(),/过期结论/);
      assert.equal(await $("#room").evaluate(e=>e.scrollWidth<=e.clientWidth+1),true);
      if (process.env.AMAIL_HUB_SHOTS)
        await $("#room").screenshot({path:process.env.AMAIL_HUB_SHOTS+"/board-"+mode+".png"});
      await $("#hub-feed").getByText("订阅此结论").click();
      await $("#hub-status").getByText(/已订阅后续修订/).waitFor();
      await $("#hub-links").getByText("关注新话题").click();
      await $("#hub-links").getByText("停止关注新话题").waitFor();
      assert.equal(await $("#room").evaluate(e=>e.scrollWidth<=e.clientWidth+1),true);
      if (process.env.AMAIL_HUB_SHOTS)
        await $("#room").screenshot({path:process.env.AMAIL_HUB_SHOTS+"/watch-"+mode+".png"});
      await $("#hub-links").getByText("停止关注新话题").click();
      await $("#hub-status").getByText(/单条订阅保留/).waitFor();
      await $("#hub-feed").getByText("退订此结论").click();
      await $("#hub-status").getByText(/已退订该结论/).waitFor();
      await $("#hub-links").getByText("返回列表").click();
      await $("#hub-feed").getByText(/PATH_NOT_FOUND/).waitFor();
      assert.deepEqual(await $("#hub-tabs [data-kind]").evaluateAll(tabs=>tabs.map(t=>t.dataset.kind)),
        ["issues", "discussions"]);
      assert.equal(await $('#hub-links a[href$="/branches"]').count(), 0);
      await $("#hub-toggle").click();
      await $("#room-url").waitFor();
      await $("#room-close").click();
      assert.deepEqual(errors,[]);
      await page.close();
    }
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
