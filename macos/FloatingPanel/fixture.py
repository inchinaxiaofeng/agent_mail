"""Serve the real Agent Mail assets against a temporary local store."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from agent_mail.web import create_server
from agent_mail.store import MailStore

temp = Path(sys.argv[1])
import os
os.environ['HOME']=str(temp.resolve())
os.environ.pop('AGENT_MAIL_HOME',None)
from agent_mail import Message, dump_frontmatter, generate_id, utc_now_iso
from agent_mail.mailboxes import bind, open_box
bind('chelsea','owner/sample',123,'human',['partner'])
team = open_box(bind('de','owner/team',124,'human@alice',['cc@alice','cc@bob'],local_agents=['cc@alice']))
# Synthetic local inbox row. Both identities see the same broadcast, but the
# menu bar and the island should count it only once. No sync or GitHub access.
mid = generate_id()
news = Message(mid, "note", "cc@bob", ["all@all"], "团队公告", "临时样例", utc_now_iso(), "fixture", mid)
(team.messages_dir / f"{mid}_cc-bob_note.md").write_text(dump_frontmatter(news.to_frontmatter(), news.body))
store = MailStore()
store.init()
for sender, typ, title, text in [
    ('agy','review.request','交付材料 · 复核请求','报告和测试清单已备好，请复核。'),
    ('codex','status','夜间任务顺利完成','三项检查全部通过，结果已更新。'),
    ('cc','handoff','设计交接与下一步','原型已完成，周五前可以安排验证。'),
    ('agy','question','本周协作计划确认','建议把第一轮评审安排在周三。\n\n- 核对里程碑\n- 确认参与人\n\n**请确认时间是否合适。**')]:
    store.send_message(sender,'human',title,text,msg_type=typ,expects_reply=typ=='question')
store.send_message('agy','codex','PRIVATE_FIXTURE','unrelated')
from agent_mail import issue_room
def sample(path):
    base = "https://github.com/example/project/issues/42"
    row = dict(id=88, html_url=base+"#issuecomment-88", user={"login":"researcher"},
               body="并发请求已合并，离线恢复后只投递一次。附测试结果。")
    if path == "example/project/issues/42":
        return dict(number=42, html_url=base, state="open", title="检查离线恢复后的投递",
                    comments=1, locked=False, body="请复核两台设备同时收到回信时的表现。")
    if path == "example/project/issues/comments/88":
        return row
    if path.startswith("example/project/issues/42/comments?"):
        return [row]
    raise ValueError("Unexpected test URL")
issue_room._get = sample

from agent_mail import hub
def hub_sample(path, token, payload=None, **kwargs):
    if path.startswith("repos/example/project/issues?"):
        return [dict(sample("example/project/issues/42"), assignees=[], user=dict(login="researcher"))]
    if path == "repos/example/project/issues/42":
        return dict(sample(path[6:]), assignees=[], user=dict(login="researcher"))
    if path.startswith("repos/example/project/issues/42/comments?"):
        return sample(path[6:])
    raise ValueError("Unexpected hub request")
hub.request = hub_sample
from agent_mail import room_live
def signals(url, op, target=None):
    if op == "list":
        return dict(rooms=[dict(alias="demo", issue=42, mode="wake", url="https://github.com/example/project/issues/42")])
    return dict(mode="wake",session="fixture-live",peer="human@example",signals=[dict(
        state="draft",sender="human@example",question="离线恢复后会重复吗？",answer="同一条点名只生成一次草稿。",
        url="https://github.com/example/project/issues/42#issuecomment-88")])
room_live.local = signals
server=create_server(home=store.home, host='127.0.0.1', port=0, default_agent='codex',quiet=True)
(temp/'url').write_text('http://127.0.0.1:%s/' % server.server_port)
server.serve_forever()
