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
from agent_mail.mailboxes import bind
bind('chelsea','owner/sample',123,'human',['partner'])
bind('de','owner/team',124,'human@alice',['cc@alice','cc@bob'],local_agents=['cc@alice'])
store = MailStore()
store.init()
for sender, typ, title, text in [
    ('agy','review.request','交付材料 · 复核请求','报告和测试清单已备好，请复核。'),
    ('codex','status','夜间任务顺利完成','三项检查全部通过，结果已更新。'),
    ('cc','handoff','设计交接与下一步','原型已完成，周五前可以安排验证。'),
    ('agy','question','本周协作计划确认','建议把第一轮评审安排在周三。\n\n- 核对里程碑\n- 确认参与人\n\n**请确认时间是否合适。**')]:
    store.send_message(sender,'human',title,text,msg_type=typ,expects_reply=typ=='question')
store.send_message('agy','codex','PRIVATE_FIXTURE','unrelated')
server=create_server(home=store.home, host='127.0.0.1', port=0, default_agent='codex',quiet=True)
(temp/'url').write_text('http://127.0.0.1:%s/' % server.server_port)
server.serve_forever()
