// node tests/all_mail_browser.cjs — synthetic data only, no live mailbox or delivery.
const assert = require('node:assert/strict');
const { join } = require('node:path');
const { chromium } = require('playwright');

const assets = join(__dirname, '../agent_mail/static');
const now = Date.now();
function message(id, thread, minutes, from, to, subject, body, extra = {}) {
  return { id, thread_id: thread, from, to: [to], subject, body, body_preview: body,
    created_at: new Date(now - minutes * 60000).toISOString(), is_read: true, type: 'note', ...extra };
}
const rows = [
  message('a', 'a', 54, 'agy', 'human', '接口评审 · 返回字段', '列表接口里，时间字段用哪种格式？',
    { is_read: false, type: 'question', needs_reply: true, body_preview: '列表接口里…' }),
  message('b', 'b', 26, 'codex', 'human', '本周发布清单', '文档和示例已经更新。', { type: 'status' }),
  message('c', 'a', 35, 'human', 'agy', 'RE: 接口评审 · 返回字段', '建议用 ISO 8601，保留时区。'),
  message('d', 'a', 3, 'agy', 'human', 'Re: RE: 接口评审 · 返回字段', '好，客户端按本地时区显示。', { type: 'decision' }),
  message('e', 'e', 43, 'cc', 'human', '本周发布清单', '补充一项移动端检查。', { is_read: false }),
  message('f', 'f', 90, 'agy', 'cc', '搜索体验', '验证了完整正文检索。', { cc: ['human'] }),
  message('h', 'h', 120, 'agy', 'human', '强制确认', '仍待回复', { type: 'question', is_acked: true, needs_reply: true }),
];
const other = message('a', 'a', 10, 'cc@long-team-address-example', 'human@long-team-address-example',
  '团队交接', '最新进展已经整理好了。', { store_id: 'team' });

(async () => {
  const browser = await chromium.launch({ channel: process.env.AMAIL_BROWSER_CHANNEL || undefined });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 920 } });
    page.setDefaultTimeout(6000);
    const errors = [], sent = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', route => {
      const req = route.request();
      const { pathname, searchParams } = new URL(req.url());
      const reply = json => route.fulfill({ json });
      if (pathname === '/') return route.fulfill({ path: join(assets, 'index.html') });
      if (/^\/static\/(?:vendor\/)?[\w.-]+$/.test(pathname)) return route.fulfill({ path: join(assets, pathname.slice(8)) });
      const payload = req.postDataJSON() || {};
      if (pathname === '/api/mailboxes' && req.method() === 'GET') return reply({ boxes: [
        { store_id: 'team', alias: 'team', me: other.to[0], peers: [other.from], total_messages: 1 },
      ] });
      if (pathname === '/api/messages' && req.method() === 'POST') {
        sent.push(payload);
        const created = message('g', payload.thread_id, 0, payload.from_agent, payload.to[0], payload.subject, payload.body);
        rows.push(created);
        return reply({ message: created });
      }
      if (pathname.startsWith('/api/threads/')) return reply({ messages: rows.filter(m => m.thread_id === pathname.split('/').pop()).reverse() });
      if (payload.action === 'thread') return reply({ messages: [other] });
      if (pathname === '/api/messages' || payload.action === 'list') {
        const q = payload.q || searchParams.get('q') || '';
        const source = payload.store_id === 'all' ? [...rows, other] : rows;
        return reply({ messages: source.filter(m => m.body.includes(q)).slice(0, Number(searchParams.get('limit')) || undefined) });
      }
      return reply({ counts: { total_messages: rows.length, unread: 2 }, default_agent: 'human', node: 'demo' });
    });
    const $ = s => page.locator(s);
    const nav = view => $(`[data-nav="mail:${view}"]`).click();
    const expectCount = text => page.waitForFunction(value =>
      document.getElementById('mail-result-count').textContent === value, text);
    const cards = $('#mail-list .msg-card');
    const topic = $('#mail-list [data-store-id="internal"][data-thread-id="a"]');
    await page.goto('http://agent-mail.test/');
    await nav('all');
    await topic.locator('.msg-reply-count').waitFor();
    assert.equal(await cards.count(), 5);
    assert.equal(await $('#mail-list [data-thread-id="h"] .pill-expects').innerText(), '待回复');
    assert.equal(await cards.first().getAttribute('data-msg-id'), 'd');
    assert.equal(await topic.locator('.msg-subject').innerText(), rows[0].subject);
    assert.equal(await topic.locator('.msg-reply-count').innerText(), '3');
    assert.equal(await topic.locator('.msg-card-unread-dot').count(), 1);
    assert.equal(await topic.locator('.pill-expects').count(), 1);
    assert.equal(await $('#mail-list [data-thread-id="f"] .thread-more').innerText(), '+1');
    await topic.click();
    await page.waitForFunction(() => document.getElementById('thread-msg-count').textContent === '2 人 · 3 封');
    await $('#thread-messages .thread-msg-card').first().waitFor();
    assert.deepEqual(await $('.thread-msg-card').evaluateAll(els => els.map(el => el.dataset.cardMsgId)), ['a', 'c', 'd']);
    if (process.env.AMAIL_UI_SNAP) await page.screenshot({ path: join(process.env.AMAIL_UI_SNAP, 'all-mail.png') });
    await $('#mail-search-input').fill('时间字段');
    await expectCount('1 个对话');
    assert.match(await topic.locator('.msg-preview').innerText(), /本地时区/);
    await $('#btn-clear-filters').click();
    await expectCount('5 个对话');
    await $('#filter-unread-btn').click();
    await expectCount('2 个对话');
    assert.equal(await topic.locator('.msg-reply-count').innerText(), '3');
    await $('#btn-clear-filters').click();
    await expectCount('5 个对话');
    await $('#filter-type').selectOption('tasks');
    await $('#mail-list [data-thread-id="e"]').waitFor({ state: 'detached' });
    assert.equal(await cards.count(), 2);
    await $('#btn-clear-filters').click();
    await $('#mail-list [data-thread-id="b"]').click();
    await $('#thread-subject').getByText('本周发布清单').waitFor();
    await $('#reply-body').fill('已经核对。');
    await $('#btn-reply-send').click();
    await $('#thread-messages [data-card-msg-id="g"]').waitFor();
    await $('#mail-list [data-msg-id="g"]').waitFor();
    assert.equal(sent.length, 1);
    assert.equal(sent[0].reply_to, 'b');
    assert.equal(sent[0].thread_id, 'b');
    assert.equal(await cards.count(), 5);
    assert.equal(await cards.first().getAttribute('data-thread-id'), 'b');
    assert.equal(await cards.first().getAttribute('aria-selected'), 'true');
    await nav('inbox');
    await expectCount('8 封');
    assert.equal(await topic.count(), 3);
    const initialThreads = [];
    page.on('request', req => {
      if (req.url().includes('/api/threads/') || req.postDataJSON()?.action === 'thread') initialThreads.push(req.url());
    });
    await page.goto('http://agent-mail.test/?combined#all-mail');
    await expectCount('6 个对话');
    assert.deepEqual(initialThreads, []);
    assert.equal(await $('#thread-active-shell').isHidden(), true);
    assert.equal(await $('#mail-list').getAttribute('aria-label'), '对话列表');
    assert.equal(await $('#mail-list [data-thread-id="a"]').count(), 2);
    await page.setViewportSize({ width: 390, height: 760 });
    const badges = $('#mail-list [data-store-id="team"] .thread-people .agent-badge');
    assert.equal(await badges.count(), 2);
    assert(await badges.evaluateAll(els => els.every(el =>
      getComputedStyle(el).whiteSpace === 'nowrap' && el.scrollWidth > el.clientWidth)));
    await $('#mail-list [data-store-id="team"]').click();
    await $('#thread-subject').getByText('团队交接').waitFor();
    assert.equal(await $('.thread-msg-card').count(), 1);
    assert.equal(await $('#mail-list [aria-selected="true"]').count(), 1);
    assert.equal(await $('#mail-list [aria-selected="true"]').getAttribute('data-store-id'), 'team');
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.deepEqual(errors, []);
    console.log('PASS All Mail: grouping, chronology, filters, reply, inbox, mailbox isolation, narrow layout');
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
