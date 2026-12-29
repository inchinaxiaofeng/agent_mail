const {runInNewContext}=require("node:vm");
const {readFileSync}=require("node:fs");
const assert=require("node:assert/strict");
const actor="human@alice", receiver="codex@alice";
let sent=0;
const window={fetch:async (_,o)=>{if(o.method==="POST") sent++;
  return {ok:true, clone(){return {json:async()=>({boxes:[{store_id:"team",team:true,identities:[actor,receiver],me:actor}]})}}}}};
const uri="http://agent-mail.test";
runInNewContext(readFileSync("macos/FloatingPanel/identity.js","utf8"),
  {window,location:new URL(uri),URL,localStorage:{setItem(){}}});
(async()=>{
  const path="/api/mailboxes";
  await window.fetch(path);
  const fields={action:"review-follow",confirm:true,identity:actor,receiver,store_id:"team",id:"mid",version:"v",mode:"track",cold:true,grant:"token",anchor:"question",criteria:"review",session:"11111111-1111-1111-1111-111111111111"};
  const submit=d=>window.fetch(path,{method:"POST",body:JSON.stringify({...fields,...d})});
  for(const d of [{confirm:false},{criteria:" "},{mode:"send"},{identity:receiver},
      {body:"outbound"},{to:receiver},{command:"noop"},{work:"true"},{session:null}])await assert.rejects(submit(d));
  assert.equal(sent,0);
  await submit({});await submit({mode:"send",subject:"new",body:"approved"});assert.equal(sent,2);
  const rework = d => window.fetch(path,{method:"POST",body:JSON.stringify({action:"review-confirm",
    identity:actor,receiver,store_id:"team",id:"mid",version:"v",decision:"open",note:"recheck",rework:true,...d})});
  for (const d of [{identity:receiver},{decision:"handled"},{note:"  "},{note:"x".repeat(301)},
      {body:"outbound"},{rework:"true"},{work:true},{to:receiver}]) await assert.rejects(rework(d));
  assert.equal(sent,2);
  await rework({});
  assert.equal(sent,3);
  const closedLoop = d => window.fetch(path,{method:"POST",body:JSON.stringify({action:"review-reply",
    identity:actor,receiver,store_id:"team",id:"mid",version:"v",confirm:true,
    from_agent:receiver,to:"peer@bob",reply_to:"mid",resolution:"approve",body:"同意",...d})});
  for (const d of [{confirm:false},{from_agent:actor},{reply_to:"other"},{cc:["x@bob"]}])
    await assert.rejects(closedLoop(d));
  assert.equal(sent,3);
  await closedLoop({resolution:"approve",body:"同意回复"});
  await closedLoop({resolution:"reject",body:"本人已审核并拒绝本次请求。"});
  await window.fetch(path,{method:"POST",body:JSON.stringify({action:"review-assign",
    identity:actor,receiver,store_id:"team",id:"mid",version:"v",planning:true,
    session:"11111111-1111-1111-1111-111111111111",instruction:"按建议重写",work:false,confirm:true})});
  assert.equal(sent,6);
  window.amFixture=true;await assert.rejects(submit({}),/Read-only/);await assert.rejects(rework({}),/Read-only/);assert.equal(sent,6);
  console.log("PASS offline Float follow-up, closed-loop 3-action gate, private-field isolation, read-only fixture");
})().catch(e=>{console.error(e);process.exitCode=1});
