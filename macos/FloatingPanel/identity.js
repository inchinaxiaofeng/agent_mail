(() => {
  // This WebKit view has its own ephemeral website data store.
  localStorage.setItem('agent_mail_persona', 'human');
  const send = window.fetch.bind(window);
  window.fetch = async (input, opts={}) => {
    const url = new URL(input, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) throw Error('仅支持本机 Agent Mail');
    const method = (opts.method || 'GET').toUpperCase();
    if (window.amFixture) {
      if (method !== 'GET') throw Error('Read-only test');
      if (url.searchParams.has('mark_read')) url.searchParams.set('mark_read','false');
    }
    if (method === 'GET') {
      if (/^\/api\/(overview|messages|threads|peers)(\/|$)/.test(url.pathname))
        url.searchParams.set('agent','human');
    } else {
      const payload = JSON.parse(opts.body || '{}');
      const allowed = url.pathname === '/api/messages' ? payload.from_agent === 'human' :
        url.pathname === '/api/messages/state' && payload.agent === 'human';
      if (method !== 'POST' || !allowed) throw Error('请在完整版中操作。悬浮窗仅支持 human 邮件。');
    }
    const report = (unread) => {
      const overview = Number.isSafeInteger(unread) && unread >= 0;
      document.documentElement.classList.toggle('am-offline', !overview);
      window.webkit.messageHandlers.agentMailFloat.postMessage({overview, unread:overview ? unread : 0});
    };
    try {
      const resp = await send(url, {...opts, redirect:'error'});
      if (url.pathname === '/api/overview') {
        const data = resp.ok ? await resp.clone().json() : null;
        report(data?.counts?.unread);
      }
      return resp;
    } catch (error) {
      if (url.pathname === '/api/overview') report(null);
      throw error;
    }
  };
})();
