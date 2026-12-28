"""GitHub collaboration is explicit and never dispatches mail or starts a model."""
import io
import json
import os
import subprocess
import threading
import tempfile
import unittest
import urllib.request
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_mail import cli, hub
from agent_mail.store import ValidationError

REPO = "example/research"
URL = "https://github.com/" + REPO
SHA = "a"*40
ENV = {"AMAIL_HUB_REPO": REPO, "AMAIL_HUB_TOKEN": "read_only", "AMAIL_HUB_WRITE_TOKEN": "write_only"}
ISSUE = dict(number=7, html_url=URL+"/issues/7", user=dict(login="alice"), title="后台偶发卡住",
             body="后台任务找不到工具。\n## 验收标准\n重试只触发一次。", assignees=[], comments=0,
             state="open", locked=False)
DISC = dict(number=3, url=URL+"/discussions/3", title="后台任务定位", body="\n后台任务报 PATH_NOT_FOUND，手动启动时正常。\n每次重启都能复现。",
            author=dict(login="bob"), answer=dict(id="accepted"), category=dict(name="工程"))
NOTE = dict(url=DISC["url"]+"#discussioncomment-22", body="先比较后台和终端的 PATH，确认工具目录是否一致。", author=dict(login="sam"))
BRANCH = dict(name="explore/retry", commit=dict(sha=SHA))
PAGE = dict(hasNextPage=True, endCursor="N2")
ROOT = "repos/"+REPO


def remote(path, token, payload=None, *, writing=False):
    if path == "user":
        return dict(login="bob")
    if path == ROOT:
        return dict(full_name=REPO, archived=False)
    if path.startswith(ROOT+"/issues?"):
        return [dict(ISSUE, pull_request={}), ISSUE]
    if path == ROOT+"/issues/7":
        return ISSUE
    if path == ROOT+"/issues/7/assignees":
        return dict(ISSUE, assignees=[dict(login="bob")])
    if path == ROOT+"/issues":
        return ISSUE
    if path == ROOT+"/issues/7/comments":
        return dict(id=6, html_url=ISSUE["html_url"]+"#issuecomment-6")
    if path.startswith(ROOT+"/branches/"):
        return BRANCH
    if path.startswith(ROOT+"/branches?"):
        return [BRANCH]
    if path == ROOT+"/git/ref/heads/main":
        return dict(ref="refs/heads/main", object=dict(type="commit", sha=SHA))
    if path == ROOT+"/git/refs":
        return dict(ref=payload["ref"],object=dict(sha=payload["sha"]))
    if path.startswith(ROOT+"/actions/runs/"):
        run=int(path.rsplit("/",1)[1])
        return dict(id=run,repository=dict(full_name=REPO),workflow_id=9,event="pull_request",
                    head_sha="b"*40,status="completed",conclusion="success",pull_requests=[
                    dict(number=run-100,base=dict(sha=SHA),head=dict(sha="b"*40))])
    if path == "graphql":
        query = payload["query"]
        if "closingIssuesReferences" in query:
            data=dict(nameWithOwner=REPO,issue=dict(ISSUE,id="I"))
            for n in (8,9):
                data["p"+str(n)]=dict(number=n,headRefOid="b"*40,baseRefOid=SHA,
                    state="OPEN",isDraft=False,closingIssuesReferences=dict(nodes=[dict(id="I")]))
            return dict(data=dict(repository=data))
        if query.startswith("mutation"):
            if "CreateDiscussionInput" in query:
                return dict(data=dict(createDiscussion=dict(discussion=DISC)))
            return dict(data=dict(addDiscussionComment=dict(comment=NOTE)))
        if "field:CREATED_AT" in query:
            return dict(data=dict(repository=dict(id="R",nameWithOwner=REPO,
                discussions=dict(nodes=[],pageInfo=dict(hasNextPage=False)))))
        if "isMinimized" in query:
            def entry(rev,base,text):
                return dict(NOTE,url=DISC["url"]+"#discussioncomment-"+str(rev),
                            author=dict(login="sam",id="U-sam"),isMinimized=False,lastEditedAt=None,
                            body=f"[amail-board:v1 runtime-path put {base}]\n{text}")
            rows=[entry(22,0,"过期结论"),entry(23,22,"已验证后台进程需要显式设置工具路径。")]
            group=dict(nodes=rows,totalCount=len(rows),pageInfo=dict(hasNextPage=False,endCursor=None))
            return dict(data=dict(repository=dict(nameWithOwner=REPO,discussion=dict(DISC,id="D",locked=False,comments=group))))
        child = dict(NOTE, author=dict(login="lee"), body="补了环境变量后，重试通过。", url=DISC["url"]+"#discussioncomment-23")
        group = dict(nodes=[dict(NOTE, replies=dict(totalCount=1, nodes=[child]))], pageInfo=PAGE)
        obj = dict(nameWithOwner=REPO, id="R", discussionCategories=dict(nodes=[dict(slug="ideas", id="cat")]),
                   discussions=dict(pageInfo=PAGE, nodes=[DISC]),
                   discussion=dict(DISC, id="D", locked=False, comments=group))
        return dict(data=dict(repository=obj))
    raise AssertionError(path)


class Hub(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        stub = patch.object(hub, "request", side_effect=remote)
        self.net = stub.start()
        self.addCleanup(stub.stop)

    def run_cli(self, *args, ok=True):
        out = io.StringIO()
        with redirect_stdout(out), patch("sys.stdin", io.StringIO("正文")), \
                patch("agent_mail.cli.MailStore", side_effect=AssertionError("unexpected mail access")):
            status = cli.main(["hub", REPO, *args, "--json"])
        self.assertEqual(status, 0 if ok else 1, out.getvalue())
        return json.loads(out.getvalue())

    def test_local_only_ranking_no_pr_or_private_query(self):
        item, = self.run_cli("issues", "--focus", "后台 secret-hint")["items"]
        self.assertNotIn("acceptance", item)
        self.assertEqual(item["by"], "alice")
        self.assertEqual(self.run_cli("issues")["items"][0]["acceptance"], "重试只触发一次。")
        self.assertNotIn("secret-hint", str(self.net.call_args_list))
        self.assertEqual(self.net.call_args.args[1], "read_only")
        self.assertEqual(self.run_cli("issues", "7")["comments"], [])
        self.net.side_effect = lambda *a, **k: [ISSUE]*4
        self.assertEqual(len(self.run_cli("issues", "--focus", "后台")["items"]), 2)

    def test_branch_changed_hint_exact_only(self):
        args = ("branches", "--focus", BRANCH["name"], "--baseline")
        self.assertIn("hint", self.run_cli(*args, "b"*40)["items"][0])
        self.assertNotIn("hint", self.run_cli(*args, SHA)["items"][0])
        self.run_cli("branches", "--focus", "other", "--baseline", SHA, ok=False)

    def test_discussion_preview_and_nested_replies(self):
        result = self.run_cli("discussions", "--blocked", "PATH_NOT_FOUND")
        self.assertEqual(result["next"], "N2")
        self.assertEqual(result["items"][0]["summary"], "后台任务报 PATH_NOT_FOUND，手动启动时正常。")
        self.assertIn("hint", result["items"][0])
        self.assertNotIn("PATH_NOT_FOUND", str(self.net.call_args))
        detail = self.run_cli("discussions", "3", "--cursor", "N2")
        self.assertEqual([c["depth"] for c in detail["comments"]], [0,1])
        self.assertNotIn("more_replies", detail)
        self.assertEqual(self.net.call_args.args[2]["variables"]["after"], "N2")

    def test_multiple_matching_answers_no_hint(self):
        def many(*args, **kwargs):
            data = remote(*args, **kwargs)
            data["data"]["repository"]["discussions"]["nodes"].append(
                dict(DISC, number=4, url=URL+"/discussions/4"))
            return data
        self.net.side_effect = many
        result = self.run_cli("discussions", "--blocked", "PATH_NOT_FOUND")
        self.assertEqual(result["matched"], 2)
        self.assertFalse(any("hint" in item for item in result["items"]))

    def test_create_comment_claim_and_branch_preview_then_single_write(self):
        operations = [
            ["issues","--action","create","--title","A","--body-file","-","--accept","B"],
            ["issues","7","--action","claim"],
            ["issues","7","--action","comment","--body-file","-"],
            ["discussions","--action","create","--category","ideas","--title","A","--body-file","-"],
            ["discussions","3","--action","comment","--body-file","-"],
            ["branches","--action","create","--name","explore/x","--base","main"],
        ]
        for op in operations:
            with self.subTest(op=op):
                self.net.reset_mock()
                self.assertFalse(self.run_cli(*op)["published"])
                self.net.assert_not_called()
                self.assertTrue(self.run_cli(*op,"--publish-as","bob")["published"])
                writes = [call for call in self.net.call_args_list if call.kwargs.get("writing")]
                self.assertEqual(len(writes), 1)
                path, token, data = writes[0].args
                self.assertEqual(token, "write_only")
                if path.endswith("/assignees"):
                    self.assertEqual(data, {"assignees":["bob"]})
                if path.endswith("/git/refs"):
                    self.assertEqual(data, dict(ref="refs/heads/explore/x", sha=SHA))
                if path.endswith("/issues"):
                    self.assertEqual(hub.acceptance(data["body"]), "B")

    def test_claim_is_additive_and_already_assigned_noop(self):
        def assigned(path, *a, **k):
            if path == ROOT+"/issues/7":
                return dict(ISSUE, assignees=[dict(login="bob"),dict(login="sam")])
            return remote(path, *a, **k)
        self.net.side_effect = assigned
        result = self.run_cli("issues","7","--action","claim","--publish-as","bob")
        self.assertTrue(result["existing"])
        self.assertFalse(result["published"])
        self.assertFalse(any(c.kwargs.get("writing") for c in self.net.call_args_list))

    def test_wrong_auth_missing_fields_and_protected_paths(self):
        for name in ["../repo", "explore/..", "explore/a.lock", "/main", "publish/v1", "explore/x y"]:
            self.run_cli("branches","--action","create","--name",name,"--base","main",ok=False)
        self.run_cli("issues","--action","create","--body-file","-","--title","A",ok=False)
        self.run_cli("issues","--action","claim",ok=False)
        self.net.assert_not_called()
        self.run_cli("issues","7","--action","claim","--publish-as","other",ok=False)
        self.assertEqual(self.net.call_count, 1)
        with patch.dict(os.environ, {"AMAIL_HUB_REPO":"other/repo"}):
            self.run_cli("issues","7","--action","claim","--publish-as","bob",ok=False)
            self.run_cli("discussions",ok=False)
            self.assertEqual(self.net.call_count, 1)

    def test_mismatched_url_and_pr_are_rejected(self):
        for wrong in [dict(ISSUE, html_url="https://evil.invalid"),dict(ISSUE, pull_request={})]:
            self.net.side_effect = lambda *a, **kw: wrong
            self.run_cli("issues","7",ok=False)
        for bad in ["a/..","a/b/c","//evil", "a/b?x", "x/.", "a/b#x"]:
            with self.assertRaises(ValidationError):
                hub.browse(bad)

    def test_uncertain_result_no_retry(self):
        def uncertainty(path, *a, **k):
            return {} if k.get("writing") else remote(path, *a, **k)
        self.net.side_effect = uncertainty
        result = self.run_cli("issues","7","--action","claim","--publish-as","bob",ok=False)
        self.assertIn("勿重复", result["message"])
        self.assertEqual(sum(bool(c.kwargs.get("writing")) for c in self.net.call_args_list),1)


class HubWeb(unittest.TestCase):
    def setUp(self):
        from agent_mail.web import create_server
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, HOME=home.name, USERPROFILE=home.name)
        env.start()
        self.addCleanup(env.stop)
        server = create_server(home=str(Path(home.name)/".agent_mail"),port=0,quiet=True,default_agent="human")
        self.store = server.store
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever,daemon=True).start()

    def test_no_browser_writes(self):
        with patch.object(hub,"request") as client:
            for origin,params in [(self.base,{"action":"claim"}),("https://invalid.example",{})]:
                req = urllib.request.Request(self.base+"/api/room/hub",
                    data=json.dumps(dict(repo=REPO,**params)).encode(),
                    headers={"Content-Type":"application/json","X-Amail":"room","Origin":origin})
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(req,timeout=4)
                caught.exception.close()
                self.assertIn(caught.exception.code,(400,403))
            client.assert_not_called()

    @unittest.skipUnless(os.getenv("AMAIL_BROWSER_TEST"), "opt-in browser test")
    def test_browser(self):
        from tests.test_invites import run_invite
        with patch("agent_mail.store.utc_now_iso", return_value="2020-01-01T00:00:00Z"), patch.dict(os.environ, AGENT_MAIL_AGENT=""):
            run_invite(self.store.home, "codex", "open", "--to", "agy", "--subject",
                       "待看样例 <b>one</b>", "--scope", "gpu", confirm=True)
        with patch.dict(os.environ,ENV), patch.object(hub,"request",side_effect=remote) as client:
            subprocess.run(["node",str(Path(__file__).with_name("hub_browser.cjs")),self.base],
                env=dict(os.environ,HOME=os.environ["AMAIL_BROWSER_TEST"]),check=True,timeout=50)
            self.assertFalse(any(c.kwargs.get("writing") for c in client.call_args_list))
