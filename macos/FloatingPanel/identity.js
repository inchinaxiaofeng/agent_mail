(() => {
  // This WebKit view has its own ephemeral website data store.
  localStorage.setItem('agent_mail_persona', 'human');
  let identities = new Map(), canMount = false;
  const send = window.fetch.bind(window);
  window.fetch = async (input, opts={}) => {
    const url = new URL(input, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) throw Error('仅支持本机 Agent Mail');
    const method = (opts.method || 'GET').toUpperCase();
    if (window.amFixture) {
      const localRead = ['/api/room','/api/room/hub','/api/room/repos','/api/room/list','/api/room/detail'].includes(url.pathname) ||
        (url.pathname==='/api/room/subscription' && ['signals','list'].includes(JSON.parse(opts.body||'{}').op)) || url.pathname==='/api/mailboxes' && ['list','thread','quarantine','review-preview'].includes(JSON.parse(opts.body||'{}').action);
      if (method !== 'GET' && !localRead) throw Error('Read-only test');
      if (url.searchParams.has('mark_read')) url.searchParams.set('mark_read','false');
    }
    if (method === 'GET') {
      if (/^\/api\/(overview|messages|threads|peers)(\/|$)/.test(url.pathname))
        url.searchParams.set('agent','human');
    } else {
      const payload = JSON.parse(opts.body || '{}');
      const box = identities.get(payload.store_id);
      const actor = payload.identity || box?.me;
      const registered = box && (actor === box.me || (box.team && box.identities.includes(actor)));
      const owner = box?.team && actor === box.me && actor.startsWith('human@');
      const route = payload.action === 'review-route' && payload.confirm === true &&
        typeof payload.instruction === 'string' && payload.instruction.trim() && payload.instruction.length <= 2000 &&
        typeof payload.session === 'string' && typeof payload.work === 'boolean' &&
        Object.keys(payload).every(k => ['action','store_id','identity','receiver','id','version','instruction','session','work','confirm'].includes(k));
      const follow = owner && !box.observe && payload.confirm === true &&
        (payload.action === 'review-stop-follow' || (payload.action === 'review-follow' &&
         typeof payload.criteria === 'string' && payload.criteria.trim() &&
         typeof payload.session === 'string' && typeof payload.anchor === 'string' &&
         typeof payload.grant === 'string' && typeof payload.cold === 'boolean' &&
         (payload.mode === 'track' ? !payload.subject && !payload.body :
          payload.mode === 'send' && typeof payload.subject === 'string' && typeof payload.body === 'string'))) &&
        Object.keys(payload).every(k => ['action','store_id','identity','receiver','id','version',
          'confirm','criteria','session','anchor','grant','mode','cold','subject','body'].includes(k));
      const decision = payload.action === 'review-confirm' && ['handled','open'].includes(payload.decision) &&
        typeof payload.note === 'string' && payload.note.trim() && payload.note.length <= 300 &&
        (!('rework' in payload) || (payload.rework === true && payload.decision === 'open')) &&
        Object.keys(payload).every(k => ['action','store_id','identity','receiver','id','version','decision','note','rework'].includes(k));
      const review = follow || route || decision || ['review-preview','review-ignore','review-later','review-reopen',
        'review-assign','review-cover','review-reply'].includes(payload.action) && (payload.action !== 'review-reply' ||
          (payload.confirm === true && payload.from_agent === payload.receiver &&
           payload.reply_to === payload.id && !payload.cc));
      const coop = payload.action === 'coop' && typeof payload.id === 'string' &&
        (payload.mode === 'show' || (payload.confirm === true && Number.isInteger(payload.version) &&
          ['auto','brief','once','stop','take'].includes(payload.mode))) &&
        Object.keys(payload).every(k => ['action','store_id','identity','receiver','id','version','session','mode','goal','include','confirm'].includes(k));
      const controls = payload.store_id === 'internal'
        ? review && actor === 'human' && ['codex','agy'].includes(payload.receiver)
        : owner && !box.observe && payload.identity === box.me && box.identities.includes(payload.receiver)
          && (review || coop || payload.action === 'live-settings');
      const allowed = url.pathname === '/api/room/invite' ?
        ((payload.store_id === 'internal' ? actor === 'human' : owner && !box.observe) &&
          ['list','open','accept','decline','defer','narrow','cancel','finish','leave'].includes(payload.op) &&
          Object.keys(payload).every(k=>['store_id','identity','op','confirm','mid','head','subject','to','scope','ttl'].includes(k))) :
        url.pathname === '/api/room/discovery' ?
        (['issues','discussions'].includes(payload.source) &&
          ['follow','unfollow','subscribe','unsubscribe','inbox','refresh'].includes(payload.op) &&
          Object.keys(payload).every(k=>['repo','source','op','number','key','by','rev'].includes(k))) :
        url.pathname === '/api/room/repos' ?
        (Object.keys(payload).length === 0) :
        url.pathname === '/api/room/list' ?
        (typeof payload.repo === 'string' &&
          (!('kind' in payload) || ['issues','discussions'].includes(payload.kind)) &&
          (!('status' in payload) || ['all','unread','discovered','joined','muted'].includes(payload.status)) &&
          Object.keys(payload).every(k => ['repo','kind','page','cursor','focus','status','cached_only','force_remote'].includes(k))) :
        url.pathname === '/api/room/detail' ?
        ((typeof payload.url === 'string' && Object.keys(payload).every(k => ['url','cached_only','force_refresh','preview'].includes(k))) ||
          (typeof payload.repo === 'string' && ['issues','discussions'].includes(payload.kind) &&
            Number.isSafeInteger(payload.number) && payload.number > 0 &&
            Object.keys(payload).every(k => ['repo','kind','number','cached_only','force_refresh','preview'].includes(k)))) :
        url.pathname === '/api/room/mark-read' ?
        ((typeof payload.url === 'string' && Object.keys(payload).every(k => ['url','activity_key'].includes(k))) ||
          (typeof payload.repo === 'string' && ['issues','discussions'].includes(payload.kind) &&
            Number.isSafeInteger(payload.number) && payload.number > 0 &&
            Object.keys(payload).every(k => ['repo','kind','number','activity_key'].includes(k)))) :
        url.pathname === '/api/room/sync' ?
        (Object.keys(payload).every(k => k === 'repo') && (!('repo' in payload) || typeof payload.repo === 'string')) :
        url.pathname === '/api/room/settings' ?
        (((typeof payload.url === 'string') ||
          (typeof payload.repo === 'string' && ['issues','discussions'].includes(payload.kind) &&
            Number.isSafeInteger(payload.number) && payload.number > 0)) &&
          (!('assigned_sid' in payload) || typeof payload.assigned_sid === 'string') &&
          (!('notify_mode' in payload) || ['default','muted'].includes(payload.notify_mode)) &&
          Object.keys(payload).every(k => ['url','repo','kind','number','assigned_sid','notify_mode'].includes(k))) :
        url.pathname === '/api/room/membership' ?
        (typeof payload.repo === 'string' && ['issues','discussions'].includes(payload.kind) &&
          Number.isSafeInteger(payload.number) && payload.number > 0 &&
          ['discovered','joined','muted'].includes(payload.status) &&
          Object.keys(payload).every(k => ['repo','kind','number','status','reason','title','url','assigned_sid'].includes(k))) :
        url.pathname === '/api/room/comment' ?
        (typeof payload.repo === 'string' && ['issues','discussions'].includes(payload.kind) &&
          Number.isSafeInteger(payload.number) && payload.number > 0 &&
          typeof payload.body === 'string' && payload.body.trim().length > 0 &&
          Object.keys(payload).every(k => ['repo','kind','number','body'].includes(k))) :
        url.pathname === '/api/room/hub' && payload.kind === 'compare' ?
        Object.keys(payload).every(k=>['repo','kind','issue','base','workflow','budget','candidates'].includes(k)) :
        url.pathname === '/api/room/hub' ?
        (typeof payload.repo === 'string' && ['issues','discussions','board'].includes(payload.kind) &&
          Object.keys(payload).every(k => ['repo','kind','page','number','cursor','focus','source'].includes(k))) :
        url.pathname === '/api/room' ?
        (typeof payload.url === 'string' && Object.keys(payload).length === 1) :
        url.pathname === '/api/room/subscription' ?
        (typeof payload.url === 'string' &&
          (Object.keys(payload).length === 2 || (Object.keys(payload).length === 3 &&
            typeof payload.target === 'string' && payload.op !== 'list')) &&
          ['list','signals','subscribe','unsubscribe'].includes(payload.op)) :
        url.pathname === '/api/mailboxes' ?
        (controls || (canMount && ['discover','mount'].includes(payload.action)) || (['list','mark-all-read'].includes(payload.action) && payload.store_id === 'all') ||
          (registered && (['list','thread','quarantine','mark','mark-all-read','sync'].includes(payload.action) ||
            (payload.action === 'send' && !box.observe && payload.from_agent === actor) ||
            (owner && payload.action === 'hub-settings' && payload.identity === box.me &&
              payload.repository === box.repository && payload.levels &&
              Object.keys(payload).every(k => ['store_id','identity','action','repository','levels','previous'].includes(k)) &&
              Object.keys(payload.levels).length === 2 && ['issues','discussions'].every(k =>
                (box.observe ? ['off','read'] : ['off','read','write']).includes(payload.levels[k]))) ||
            (owner && payload.action === 'autosync') ||
            (owner && !box.observe && payload.action === 'update-profile' && payload.identity === box.me &&
              (!('display_name' in payload) || typeof payload.display_name === 'string') &&
              (!('bio' in payload) || typeof payload.bio === 'string') &&
              Object.keys(payload).every(k => ['store_id','identity','action','display_name','bio'].includes(k))) ||
            (owner && !box.observe && ['register-agent','group'].includes(payload.action))))) :
        url.pathname === '/api/policy' ?
        (['save','reset'].includes(payload.action) &&
          Object.keys(payload).every(k => ['action','repo','content'].includes(k))) :
        url.pathname === '/api/messages' ? payload.from_agent === 'human' :
        url.pathname === '/api/messages/state' && payload.agent === 'human';
      if (method !== 'POST' || !allowed) throw Error('请使用本仓已挂载的身份，内部邮件仅支持 human。');
    }
    const report = (unread) => {
      const overview = Number.isSafeInteger(unread) && unread >= 0;
      const roomUnread = Number.isSafeInteger(window.amRoomUnread) && window.amRoomUnread >= 0 ? window.amRoomUnread : 0;
      document.documentElement.classList.toggle('am-offline', !overview);
      window.webkit.messageHandlers.agentMailFloat.postMessage({
        overview,
        unread: overview ? unread : 0,
        room_unread: overview ? roomUnread : 0
      });
    };
    try {
      const resp = await send(url, {...opts, redirect:'error'});
      if (url.pathname === '/api/mailboxes' && method === 'GET') {
        const data = resp.ok ? await resp.clone().json() : {};
        const boxes = data.boxes || [];
        canMount = data.can_mount === true;
        identities = new Map(boxes.map(box => [box.store_id, box]));
        const roomUnread = Number.isSafeInteger(data.room_unread) && data.room_unread >= 0 ? data.room_unread : 0;
        window.amRoomUnread = roomUnread;
        if (resp.ok && Array.isArray(data.internal_reviews)) {
          const rows = data.internal_reviews.concat(boxes.flatMap(box =>
            box.team && !box.observe && box.me?.startsWith("human@") ? box.reviews || [] : []));
          window.webkit.messageHandlers.agentMailFloat.postMessage({
            reviews:rows.length,
            confirmations:rows.filter(r => ['assigned','followed'].includes(r.state) && r.has_result === true).length,
            room_unread: roomUnread
          });
        } else if (resp.ok) {
          window.webkit.messageHandlers.agentMailFloat.postMessage({ room_unread: roomUnread });
        }
      }
      if (url.pathname === '/api/overview') {
        const data = resp.ok ? await resp.clone().json() : null;
        report(data ? data.counts.unread+(window.amExternalUnread || 0) : null);
      }
      return resp;
    } catch (error) {
      if (url.pathname === '/api/overview') report(null);
      throw error;
    }
  };
})();
