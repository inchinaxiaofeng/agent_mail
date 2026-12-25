import contextlib
import io
import json
import os
import unittest
import urllib.error
from unittest.mock import patch

from agent_mail import cli
from agent_mail import issue_room as room
from agent_mail.store import ValidationError


URL = "https://github.com/team/project/issues/42"


def issue(count=0, **kw):
    return dict(number=42, html_url=URL, state="open", comments=count,
                title="A question", body="topic", locked=False, **kw)


def comment(i, body="reply"):
    return dict(id=i, html_url=f"{URL}#issuecomment-{i}", user={"login": "peer"}, body=body)


class IssueRoom(unittest.TestCase):
    def test_recent_pages(self):
        for count in (0, 1, 4, 5, 6, 10, 11, 502):
            def read(path):
                if "?" not in path:
                    return issue(count)
                start = (int(path.split("=")[-1]) - 1) * 5 + 1
                return [comment(i) for i in range(start, min(start + 5, count + 1))]
            with self.subTest(count=count), patch.object(room, "_get", side_effect=read) as request:
                rows = room.preview(URL)["comments"]
                self.assertEqual([r["url"] for r in rows],
                                 [comment(i)["html_url"] for i in range(max(count-4, 1), count+1)])
                self.assertLessEqual(request.call_count, 3)

    def test_focus_without_scanning(self):
        with patch.object(room, "_get", side_effect=[issue(800), comment(88)]) as read:
            result = room.preview(URL+"#issuecomment-88")
            self.assertEqual(result["comments"][0]["url"], comment(88)["html_url"])
            self.assertEqual(read.call_args.args[0], "team/project/issues/comments/88")

    def test_local_reply_and_reference(self):
        focus = URL+"#issuecomment-88"
        with patch.object(room, "_get", side_effect=[issue(5), comment(88)]) as read:
            draft = room.preview(focus, io.StringIO("my answer"))
            self.assertEqual(read.call_count, 2)
            self.assertEqual(draft["mode"], "local-draft")
            self.assertEqual(draft["markdown"], f"[回复原文]({focus})\n\nmy answer")
        with patch.object(room, "_get", side_effect=[issue(1), [comment(93, draft["markdown"])]]) as read:
            row = room.preview(URL)["comments"][0]
            self.assertEqual(row["reference"], focus)
            self.assertEqual(row["text"], "my answer")
            self.assertEqual(read.call_count, 2)

    def test_wrong_room_or_wrong_id(self):
        for c in (comment(9), dict(comment(8),html_url=URL+"0#issuecomment-8")):
            with patch.object(room, "_get", side_effect=[issue(8),c]), self.assertRaises(ValidationError):
                room.preview(URL+"#issuecomment-8", io.StringIO("test"))

    def test_unknown_or_locked(self):
        for data in (issue(pull_request={}),dict(issue(),locked=True), dict(issue(),number=3)):
            with patch.object(room,"_get",return_value=data), self.assertRaises(ValidationError):
                room.preview(URL, io.StringIO("not sent"))

    def test_reject_paths_before_network(self):
        with patch.object(room, "_get") as read:
            for url in (URL+"?token=abc",URL+"#bad",URL.replace(".com", ".com.evil"),
                        URL.replace("project",".."), URL.replace("issues","pull"), "file:///tmp/x"):
                with self.assertRaises(ValidationError):
                    room.preview(url)
            read.assert_not_called()

    def test_changed_pages(self):
        with patch.object(room, "_get", side_effect=[issue(2),[comment(1),comment(1)]]):
            with self.assertRaises(ValidationError):
                room.preview(URL)

    def test_network_redaction(self):
        for code in (403,404,429,500):
            error = urllib.error.HTTPError("private",code,"SECRET",{},io.BytesIO(b"SECRET"))
            with patch("urllib.request.build_opener") as opener, self.assertRaises(ValidationError) as caught:
                opener.return_value.open.side_effect=error
                room.preview(URL)
            self.assertNotIn("SECRET",str(caught.exception))

    def test_untrusted_text(self):
        c = comment(1,"[回复原文](https://example.org)\n\n@bot\x1b[2J\n"+("x"*3000))
        with patch.object(room,"_get",side_effect=[issue(1),[c]]) as read:
            row = room.preview(URL)["comments"][0]
            self.assertNotIn("reference",row)
            self.assertNotIn("\x1b",row["text"])
            self.assertLess(len(row["text"]),225)
            self.assertEqual(read.call_count,2)

    def test_cli_never_opens_mail(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(cli,"MailStore") as store, \
                patch.object(room,"_get",return_value=issue()):
            self.assertEqual(cli.main(["room",URL,"--json"]),0)
            store.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())["mode"],"read-only")

    def test_no_other_credentials(self):
        with patch.dict(os.environ,{"GITHUB_TOKEN":"secret","AMAIL_TOKEN_PPT":"other","AMAIL_ROOM_TOKEN":""}), \
                patch("urllib.request.build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = b"{}"
            room._get("team/project/issues/42")
            request=opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(),"GET")
            self.assertFalse(request.has_header("Authorization"))


class RoomWeb(unittest.TestCase):
    def setUp(self):
        import threading
        import tempfile
        from agent_mail.web import create_server
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        server = create_server(home=home.name, port=0, quiet=True, default_agent="human")
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def test_local_preview_only(self):
        def request(body, origin=self.base, marker="room"):
            return urllib.request.urlopen(urllib.request.Request(
                self.base + "/api/room", data=json.dumps(body).encode(),
                headers={"Origin":origin, "X-Amail":marker, "Content-Type":"application/json"}
            ), timeout=4)

        with patch.object(room, "_get", return_value=issue()) as remote:
            for payload, origin, marker, code in [
                ({"url":URL},"https://example.org","room",403),
                ({"url":URL},self.base,"mailboxes",403),
                ({"url":URL,"body":"draft"},self.base,"room",400),
                ({"url":"https://example.org"},self.base,"room",400),
            ]:
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    request(payload,origin,marker)
                self.assertEqual(caught.exception.code,code)
                caught.exception.close()
            remote.assert_not_called()
            with request({"url":URL}) as reply:
                self.assertEqual(reply.headers["Cache-Control"],"no-store")
                self.assertEqual(json.load(reply)["mode"],"read-only")

    @unittest.skipUnless(os.getenv("AMAIL_BROWSER_TEST"), "optional Playwright")
    def test_browser(self):
        import subprocess
        from pathlib import Path

        def read(path):
            if path=="team/project/issues/42":
                return issue(2)
            if path=="team/project/issues/comments/88":
                return comment(88, "直接回复原问题，附复核结果。")
            if path.startswith("team/project/issues/42/comments?"):
                return [comment(88, "直接回复原问题，附复核结果。"),
                        comment(89,"<img onerror=alert(1)> 另一条评论")]
            raise ValidationError("请检查链接和访问权限。")

        with patch.object(room,"_get",side_effect=read):
            subprocess.run(["node",str(Path(__file__).with_name("room_browser.cjs")),self.base],
                           env=dict(os.environ, HOME=os.environ["AMAIL_BROWSER_TEST"]),
                           check=True,timeout=55)
