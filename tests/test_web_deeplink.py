"""Deep-linking tests for agent_mail web workbench (?mailbox=...&identity=...&thread=...&msg=...)."""

import json
from pathlib import Path
import shutil
import subprocess
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = REPO_ROOT / "agent_mail" / "static"

_HARNESS = r"""
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const staticDir = process.argv[1];
const search = process.argv[2] || '';
const boxesPayload = JSON.parse(process.argv[3]);

class FakeClassList {
  constructor() { this.set = new Set(); }
  add(...xs) { xs.forEach(x => this.set.add(x)); }
  remove(...xs) { xs.forEach(x => this.set.delete(x)); }
  contains(x) { return this.set.has(x); }
  toggle(x, force) {
    if (force === undefined) {
      if (this.set.has(x)) { this.set.delete(x); return false; }
      this.set.add(x); return true;
    }
    if (force) this.set.add(x); else this.set.delete(x);
    return !!force;
  }
}

class FakeElement {
  constructor(tag = 'div', id = '') {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.className = '';
    this.classList = new FakeClassList();
    this.attributes = {};
    this.dataset = {};
    this.style = {};
    this.children = [];
    this.options = [];
    this.parentNode = null;
    this.isConnected = false;
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.checked = false;
    this.title = '';
    this.textContent = '';
    this._innerHTML = '';
    this.scrollTop = 0;
    this.listeners = {};
  }
  get innerHTML() { return this._innerHTML; }
  set innerHTML(v) { this._innerHTML = String(v); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  appendChild(n) { this.append(n); return n; }
  removeChild(n) {
    const idx = this.children.indexOf(n);
    if (idx >= 0) this.children.splice(idx, 1);
    return n;
  }
  before() {}
  closest() { return null; }
  append(...nodes) {
    for (const n of nodes) {
      if (n && typeof n === 'object') {
        n.parentNode = this;
        n.isConnected = true;
        this.children.push(n);
      }
    }
  }
  after() {}
  remove() { this.isConnected = false; }
  replaceChildren(...nodes) {
    this.children = [];
    this.options = [];
    for (const n of nodes) {
      if (n && typeof n === 'object') {
        this.children.push(n);
        if (n.tagName === 'OPTION') this.options.push(n);
      }
    }
  }
  add(opt) { this.options.push(opt); this.children.push(opt); }
  querySelector(sel) {
    if (sel === 'p') {
      if (!this._p) { this._p = new FakeElement('p'); this.children.push(this._p); }
      return this._p;
    }
    return new FakeElement('div');
  }
  querySelectorAll() { return []; }
  focus() {}
  blur() {}
  click() {}
  scrollIntoView() {}
}

class FakeOption extends FakeElement {
  constructor(text = '', value = '') {
    super('option');
    this.text = String(text);
    this.textContent = String(text);
    this.value = String(value);
  }
}

const byId = new Map();
function getEl(id) {
  if (!byId.has(id)) {
    const el = new FakeElement('div', id);
    el.isConnected = true;
    byId.set(id, el);
  }
  return byId.get(id);
}

const docListeners = {};
const doc = {
  documentElement: new FakeElement('html'),
  body: new FakeElement('body'),
  hidden: false,
  activeElement: null,
  getElementById: getEl,
  createElement: tag => new FakeElement(tag),
  querySelector: sel => {
    if (sel === '#thread-empty-state p') return getEl('thread-empty-state').querySelector('p');
    if (sel === '#am-bar .am-role') return null;
    return new FakeElement('div');
  },
  querySelectorAll: () => [],
  addEventListener: (ev, fn) => { (docListeners[ev] ||= []).push(fn); },
};
doc.documentElement.classList.add('web');

const apiCalls = [];
const toasts = [];
const sandbox = {
  console,
  URL,
  URLSearchParams,
  Option: FakeOption,
  document: doc,
  localStorage: { getItem: () => null, setItem: () => {} },
  location: { search, hash: '', href: 'http://127.0.0.1:8787/' + search },
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  matchMedia: () => ({ matches: true, addEventListener: () => {} }),
  CSS: { escape: s => String(s) },
  fetch: async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase();
    const body = opts.body ? JSON.parse(opts.body) : null;
    apiCalls.push({ url, method, body });
    const respond = data => ({
      ok: true,
      status: 200,
      headers: { get: () => 'application/json' },
      json: async () => data,
      text: async () => JSON.stringify(data),
    });
    if (url === '/api/mailboxes' && method === 'GET') {
      return respond({ boxes: boxesPayload });
    }
    if (url === '/api/mailboxes' && method === 'POST') {
      if (body.action === 'list') {
        return respond({ messages: [{
          id: 'MSG_TEAM_1', thread_id: 'THR_TEAM_1', from: 'bob@team',
          to: [body.identity || 'human@alice'], subject: 'Team Hi', body: 'Hello team',
          created_at: new Date().toISOString(), is_read: false, type: 'note',
        }] });
      }
      if (body.action === 'thread') {
        return respond({ messages: [{
          id: body.thread_id === 'THR_TEAM_1' ? 'MSG_TEAM_1' : body.thread_id,
          thread_id: body.thread_id, from: 'bob@team',
          to: [body.identity || 'human@alice'], subject: 'Team Thread', body: 'Thread body',
          created_at: new Date().toISOString(), is_read: false, type: 'note',
        }] });
      }
      return respond({ received: 0, pending: 0 });
    }
    if (url.startsWith('/api/overview')) {
      return respond({ counts: { total_messages: 1, unread: 1, attention: 1 }, default_agent: 'human', node: 'n1' });
    }
    if (url.startsWith('/api/messages')) {
      return respond({ messages: [{
        id: 'MSG_INT_1', thread_id: 'THR_INT_1', from: 'agy', to: ['human'],
        subject: 'Internal Msg', body: 'Internal body', created_at: new Date().toISOString(),
        is_read: false, type: 'note',
      }], total: 1 });
    }
    if (url.startsWith('/api/threads/')) {
      return respond({ messages: [{
        id: 'MSG_INT_1', thread_id: 'THR_INT_1', from: 'agy', to: ['human'],
        subject: 'Internal Msg', body: 'Internal body', created_at: new Date().toISOString(),
        is_read: false, type: 'note',
      }] });
    }
    return respond({ plans: [], peers: [], claims: [], conflicts: [] });
  },
};
sandbox.window = sandbox;
sandbox.window.addEventListener = () => {};
sandbox.deliveryControls = () => ({ refresh: () => {} });

const ctx = vm.createContext(sandbox);
for (const name of ['mailboxes.js', 'team.js', 'app.js']) {
  const code = fs.readFileSync(path.join(staticDir, name), 'utf8');
  vm.runInContext(code, ctx, { filename: name });
}

(async () => {
  for (const fn of (docListeners.DOMContentLoaded || [])) {
    await fn();
  }
  await new Promise(r => setTimeout(r, 40));
  const out = {
    apiCalls,
    pickerValue: getEl('mailbox-switch').children[0]?.value ?? null,
    teamIdentityValue: getEl('team-identity').value,
    composeDisabled: getEl('btn-compose').disabled,
    composeTitle: getEl('btn-compose').title,
    mailListHtml: getEl('mail-list').innerHTML,
    emptyStateText: getEl('thread-empty-state').querySelector('p').textContent,
    toastHtml: getEl('toast-container').children.map(c => c.textContent || c.innerHTML),
    mbScoped: doc.documentElement.classList.contains('mb-scoped'),
    mbExternal: doc.documentElement.classList.contains('mb-external'),
  };
  console.log(JSON.stringify(out));
  process.exit(0);
})().catch(err => {
  console.error(err.stack || err.message);
  process.exit(1);
});
"""


@unittest.skipUnless(shutil.which("node"), "node is required to execute static JS deep-link tests")
class TestWebDeepLink(unittest.TestCase):
    BOXES = [
        {
            "store_id": "01TEAMSTOREID0000000000001",
            "alias": "ppt",
            "repository": "org/ppt",
            "team": True,
            "observe": True,
            "autosync": False,
            "me": "human@alice",
            "identities": ["human@alice", "codex@alice"],
            "peers": ["human@bob", "codex@bob"],
            "unread": 2,
            "total_messages": 5,
        },
        {
            "store_id": "01TEAMSTOREID0000000000002",
            "alias": "de",
            "repository": "org/de",
            "team": True,
            "observe": False,
            "autosync": True,
            "me": "human@alice",
            "identities": ["human@alice", "agy@alice"],
            "peers": ["human@carol"],
            "unread": 0,
            "total_messages": 1,
        },
    ]

    def _run(self, search: str):
        proc = subprocess.run(
            ["node", "-e", _HARNESS, str(STATIC_DIR), search, json.dumps(self.BOXES)],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        return json.loads(proc.stdout)

    def test_valid_team_deeplink_by_alias_preserves_readonly_and_opens_thread(self):
        res = self._run("?mailbox=ppt&identity=codex@alice&thread=THR_TEAM_1&msg=MSG_TEAM_1")
        self.assertEqual(res["pickerValue"], "01TEAMSTOREID0000000000001")
        self.assertEqual(res["teamIdentityValue"], "codex@alice")
        self.assertTrue(res["composeDisabled"])
        self.assertEqual(res["composeTitle"], "本机只读")
        self.assertTrue(res["mbScoped"])
        self.assertTrue(res["mbExternal"])

        # Must NEVER fetch internal /api/messages when deep-linked to a team mailbox.
        internal_msg_calls = [c for c in res["apiCalls"] if c["url"].startswith("/api/messages")]
        self.assertEqual(internal_msg_calls, [])

        # Must request team list and thread with the requested identity.
        mb_posts = [c["body"] for c in res["apiCalls"] if c["url"] == "/api/mailboxes" and c["method"] == "POST"]
        actions = {(p["action"], p["store_id"], p.get("identity")) for p in mb_posts}
        self.assertIn(("list", "01TEAMSTOREID0000000000001", "codex@alice"), actions)
        self.assertIn(("thread", "01TEAMSTOREID0000000000001", "codex@alice"), actions)

    def test_valid_team_deeplink_by_store_id(self):
        res = self._run("?mailbox=01TEAMSTOREID0000000000002&identity=agy@alice")
        self.assertEqual(res["pickerValue"], "01TEAMSTOREID0000000000002")
        self.assertEqual(res["teamIdentityValue"], "agy@alice")
        self.assertFalse(res["composeDisabled"])

    def test_unknown_mailbox_shows_error_and_never_falls_back_to_internal(self):
        res = self._run("?mailbox=nonexistent&identity=human@alice")
        self.assertIn("deep-link-error", res["mailListHtml"])
        self.assertIn("nonexistent", res["mailListHtml"])
        self.assertIn("nonexistent", res["emptyStateText"])
        internal_msg_calls = [c for c in res["apiCalls"] if c["url"].startswith("/api/messages")]
        self.assertEqual(internal_msg_calls, [])

    def test_unknown_identity_shows_error_and_never_falls_back_to_internal(self):
        res = self._run("?mailbox=ppt&identity=ghost@alice")
        self.assertIn("deep-link-error", res["mailListHtml"])
        self.assertIn("ghost@alice", res["mailListHtml"])
        self.assertIn("ghost@alice", res["emptyStateText"])
        internal_msg_calls = [c for c in res["apiCalls"] if c["url"].startswith("/api/messages")]
        self.assertEqual(internal_msg_calls, [])
        # Must not send any POST /api/mailboxes list/thread request for an invalid identity.
        mb_posts = [c for c in res["apiCalls"] if c["url"] == "/api/mailboxes" and c["method"] == "POST"]
        self.assertEqual(mb_posts, [])


if __name__ == "__main__":
    unittest.main()
