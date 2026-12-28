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
  window.amFixture=true;await assert.rejects(submit({}),/Read-only/);await assert.rejects(rework({}),/Read-only/);assert.equal(sent,3);
  console.log("PASS offline Float follow-up owner, grant, mode, private-field isolation, read-only fixture");
})().catch(e=>{console.error(e);process.exitCode=1});
