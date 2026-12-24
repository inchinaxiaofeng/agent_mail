// Mobile UI contract test. Uses synthetic private stores and an in-memory Android bridge.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { pathToFileURL } = require('node:url');
const { resolve } = require('node:path');

(async () => {
  const browser = await chromium.launch();
  try {
    const phone = await browser.newPage({viewport:{width:390,height:760}});
    phone.setDefaultTimeout(5000);
    const sid = "A".repeat(26), other = "B".repeat(26);
    const human = "human@alice", agent = "review-bot_2@alice";
    const peers = ["human@bob","review-bot_2@bob","all@all","human@all","agents@all","all@bob","#rtl"];
    const team = {
      store_id:sid, alias:"first", team:true, me:human, identities:[human,agent,"cc@alice"],
      can_register:true, writable:[human,agent], repository:"org/mail", auto_sync:true, peers, unread:1,
      members:[{username:"bob",agents:[{name:"review-bot_2",type:"custom",capabilities:["reviews"]}]}],
      groups:[{name:"rtl",members:[agent,"human@bob"]}]
    };
    const boxes = [team, {...team,store_id:other,alias:"second",repository:"org/other"},
      {store_id:"C".repeat(26),alias:"legacy",me:"human",peers:["partner"],unread:0}];
    const sample = {id:"1",thread_id:"1",type:"note",subject:"team update",from:"human@bob",
       to:["all@all"],body_preview:"hello",created_at:"2026-01-01T00:00:00Z",incoming:true};
    const calls = [], errors = [];
    phone.on('pageerror',e=>errors.push(e.message));
    await phone.exposeFunction("testBridge", async payload => {
      calls.push(payload);
      if (!payload.action) return {boxes};
      if (payload.action==="discover")return {store_id:sid,repository_id:"1",me:human};
      if (payload.action==="list") return {messages:[{...sample,store_id:payload.store_id}]};
      if (payload.action==="send") return {delivery:"verified"};
      if (payload.action==="sync") return {pending:0};
      if (["configure","group"].includes(payload.action)) return {announced:true,pending:false};
      throw Error(payload.action);
    });
    await phone.addInitScript(() => {
      window.AgentMailNative = {
        invoke: async (id,method,json) => {
          const result=method==="mailboxes"?await window.testBridge(JSON.parse(json)):{};
          window.__agentMailBridgeResolve(id,true,JSON.stringify(result));
        },
        markBundleReady() {}
      };
    });
    await phone.goto(pathToFileURL(resolve(__dirname,"../mobile_web/index.html")).href);
    const picker = phone.locator(".mb-pick");
    const role = phone.locator(".mb-controls select");
    const compose = phone.locator("[data-open-compose]");
    const back = async () => assert.equal(await phone.evaluate(()=>window.__agentMailHandleBack()),"handled");
    await picker.waitFor();
    await phone.getByRole("button",{name:"＋ 接入邮箱"}).click();
    const add=phone.locator("dialog > .mb-form");
    await add.locator("[name=repository]").fill("org/mail");
    await add.locator("[name=token]").fill("fixture");
    await add.getByRole("button",{name:"读取仓库和账号信息"}).click();
    await add.getByText("已读取，请核对身份和仓库").waitFor();
    assert.equal(await add.locator("[name=me]").inputValue(),human);
    assert.equal(await add.locator("[name=store_id]").inputValue(),sid);
    await add.getByRole("button",{name:"取消"}).click();
    await picker.selectOption(sid);
    await phone.locator("[data-mail-filter=all]").click();
    await phone.locator(".mail-card").getByText("广播",{exact:true}).waitFor();
    assert.equal(await role.inputValue(),human);
    await phone.locator(".mb-controls button").click();
    const directory = phone.locator("dialog > .mb-form");
    await directory.getByText("review-bot_2@bob",{exact:false}).waitFor();
    await directory.getByPlaceholder("搜索账号、Agent、能力或群组").fill("#rtl");
    assert(await directory.getByText("reviews").isHidden());
    assert(await directory.getByText("#rtl").isVisible());
    await directory.getByText("本机身份与自动同步").click();
    assert.equal(await directory.locator("[name=local_agents]").inputValue(),agent+", cc@alice");
    await directory.locator("[name=register]").check();
    await directory.locator("[name=auto_sync]").uncheck();
    await directory.getByRole("button",{name:"保存设置"}).click();
    await directory.first().waitFor({state:"hidden"});
    const settings=calls.find(c=>c.action==="configure");
    assert.equal(settings.from_agent,human);
    assert.equal(settings.register,"true");
    assert.equal(settings.auto_sync,undefined);
    await phone.locator(".mb-controls button").click();
    await directory.getByText("创建或更新我的群组").click();
    await directory.locator("[name=name]").fill("rtl");
    await directory.locator("[name=members]").fill("human@bob");
    await directory.getByRole("button",{name:"向全仓发布群组"}).click();
    await directory.first().waitFor({state:"hidden"});
    const group=calls.find(c=>c.action==="group");
    assert.deepEqual([group.name,group.members,group.from_agent],["rtl","human@bob",human]);
    await compose.click();
    await phone.locator('#cmpSubject').fill('private draft');
    await phone.locator('#cmpBody').fill('human body');
    await back();
    await role.selectOption("cc@alice");
    assert(await compose.isDisabled());
    await role.selectOption(agent);
    await compose.click();
    assert.equal(await phone.locator('#cmpSubject').inputValue(),"");
    for (const to of peers) assert.equal(await phone.locator('[data-toggle-compose-to="'+to+'"]').count(),1);
    await phone.locator('[data-toggle-compose-to="all@all"]').click();
    await phone.locator('#cmpSubject').fill('test broadcast');
    await phone.locator('#cmpBody').fill('an isolated example');
    await phone.locator('[data-submit-compose]').click();
    await phone.locator('#cmpBody').waitFor({state:'hidden'});
    const sent = calls.filter(c=>c.action==="send");
    assert.equal(sent.length,1);
    assert.deepEqual([sent[0].identity,sent[0].from_agent,sent[0].store_id,sent[0].to],[agent,agent,sid,"all@all"]);
    await picker.selectOption("all");
    assert(await compose.isDisabled());
    await phone.locator(".mail-card").waitFor();
    assert.equal(calls.filter(c=>c.action==="list" && c.store_id==="all").at(-1).identities[sid],agent);
    await picker.selectOption(other);
    assert.equal(await role.inputValue(),human);
    await compose.click();
    assert.equal(await phone.locator('#cmpSubject').inputValue(),"");
    await back();
    await picker.selectOption(sid);
    assert.equal(await role.inputValue(),agent);
    await role.selectOption(human);
    await compose.click();
    assert.equal(await phone.locator('#cmpSubject').inputValue(),"private draft");
    assert.equal(await phone.locator('#cmpBody').inputValue(),"human body");
    await back();
    assert(await phone.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
    await picker.selectOption({index:4});
    assert.equal(await role.count(),0);
    assert(await compose.isEnabled());
    assert.deepEqual(errors,[]);
    console.log("PASS mobile identity, team directory, broadcast, read-only role, multi-store drafts, legacy mailbox");
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1});
