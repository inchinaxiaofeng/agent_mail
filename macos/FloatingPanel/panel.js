(() => {
  const $ = id => document.getElementById(id);
  const q = sel => document.querySelector(sel);
  const post = info => window.webkit.messageHandlers.agentMailFloat.postMessage(info);
  if (!$('persona-select') || !$('mail-list') || localStorage.getItem('agent_mail_persona') !== 'human') return;
  const icon = (path,size=17) => '<svg aria-hidden="true" width="'+size+'" height="'+size+'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="'+path+'"/></svg>';
  const zoomExpandIcon = 'M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7';
  const zoomRestoreIcon = 'M4 14h6v6M20 10h-6V4M14 10l7-7M10 14l-7 7';
  const moreDotsIcon = '<svg aria-hidden="true" width="15" height="15" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="2"/><circle cx="12" cy="12" r="2"/><circle cx="19" cy="12" r="2"/></svg>';
  const bar = document.createElement('div');
  bar.id = 'am-bar';
  bar.innerHTML = '<span class="am-brand"><span class="am-logo">'+icon('M5 5h14q2 0 2 2v10q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM3 7l9 6 9-6',19)+'</span>'+
    '<strong>Agent Mail</strong><span id="am-status"></span></span><span class="am-role">human</span>'+
    '<button id="am-compose" title="写信 (C)">'+icon('M13 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8M17 3l4 4M10 14l-1 3 4-1 9-9a1 1 0 0 0 0-1l-4-4a1 1 0 0 0-1 0Z',15)+'<span>写信</span></button>'+
    '<button id="am-more" title="更多操作" aria-haspopup="menu" aria-expanded="false" aria-controls="more-menu-popover">'+moreDotsIcon+'</button>'+
    '<button id="am-zoom" title="放大">'+icon(zoomExpandIcon,15)+'</button>'+
    '<button id="am-fold" title="折叠">'+icon('M6 15l6-6 6 6')+'</button>'+
    '<button id="am-hide" title="隐藏 (⌘W)">'+icon('M6 6l12 12M18 6L6 18',16)+'</button>';
  document.body.prepend(bar);
  window.dispatchEvent(new Event('am-bar-ready'));
  bar.querySelectorAll('button').forEach(b=>b.setAttribute('aria-label',b.title));
  $('persona-select').disabled = true;
  const root = document.documentElement;
  const nav = document.createElement('nav');
  nav.id = 'am-nav';
  const list = $('mail-list'), view = $('view-mail'), pane = $('mail-list-pane');
  const labels = {inbox:'收件箱',attention:'待办'};
  const buttons = {};
  for (const [key,label] of Object.entries(labels)) {
    const original = q('[data-nav="mail:'+key+'"]');
    const b = document.createElement('button');
    b.id='am-'+key;
    b.textContent=label;
    b.append(document.createElement('small'));
    nav.append(b);
    b.onclick=() => { $('btn-thread-back').click(); original.click(); };
    buttons[key] = [b,original];
  }
  if ($('room') && $('btn-room')) {
    const openRoom = document.createElement('button');
    openRoom.id = 'am-room';
    openRoom.textContent = '讨论室';
    const roomBadge = document.createElement('small');
    roomBadge.id = 'am-room-badge';
    roomBadge.hidden = true;
    openRoom.append(roomBadge);
    openRoom.onclick = () => $('btn-room').click();
    nav.append(openRoom);
  }
  const invites = document.createElement('button');
  invites.id = 'am-invites';
  invites.title = '待处理邀请';
  invites.hidden = true;
  invites.onclick = () => $('btn-invites').click();
  nav.append(invites);
  const reviews = document.createElement('button');
  reviews.id = 'am-reviews';
  reviews.title = '人工审查';
  reviews.hidden = true;
  reviews.setAttribute('aria-haspopup','dialog');
  reviews.setAttribute('aria-controls','modal-reviews');
  reviews.setAttribute('aria-live','polite');
  reviews.onclick = () => {
    if (root.classList.contains('am-folded')) post({action:'expand'});
    ($('review-alert') || $('btn-reviews')).click();
  };
  $('am-compose').before(reviews);
  const moreMenu = $('more-menu-popover');
  if (moreMenu) {
    document.body.append(moreMenu);
    $('am-more').onclick = e => {
      e.stopPropagation();
      if (root.classList.contains('am-folded')) post({action:'expand'});
      const nextOpen = moreMenu.hidden;
      moreMenu.hidden = !nextOpen;
      $('am-more').setAttribute('aria-expanded', String(nextOpen));
    };
    document.addEventListener('click', e => {
      if (!moreMenu.hidden && !moreMenu.contains(e.target) && !$('am-more').contains(e.target)) {
        moreMenu.hidden = true;
        $('am-more').setAttribute('aria-expanded', 'false');
      }
    });
  } else {
    $('am-more').hidden = true;
  }
  $('app').prepend(nav);
  const toolbar = pane.querySelector('.pane-toolbar');
  if ($('btn-mark-all-read')) toolbar.append($('btn-mark-all-read'));
  toolbar.append($('filter-unread-btn'),$('btn-refresh-mail'));
  $('filter-unread-btn').textContent='未读';
  $('mail-search-input').placeholder='搜索主题、正文或发件人';
  $('btn-refresh-mail').title='刷新邮件';
  $('am-compose').onclick=()=>{post({action:'expand'}); $('btn-compose').click(); update();};
  window.amSetFolded=fold=>{
    if(fold && $('room')?.open) $('room').close();
    if(fold && moreMenu && !moreMenu.hidden){
      moreMenu.hidden=true;
      $('am-more')?.setAttribute('aria-expanded','false');
    }
    root.classList.toggle('am-folded',fold);
    update();
  };
  window.amSetEnlarged=enlarged=>{
    root.classList.toggle('am-enlarged',enlarged);
    const btn=$('am-zoom');
    if(btn){
      btn.innerHTML=icon(enlarged?zoomRestoreIcon:zoomExpandIcon,15);
      btn.title=enlarged?'还原':'放大';
      btn.setAttribute('aria-label',btn.title);
    }
    update();
  };
  window.amHasDraft=()=>window.amRoomDraft?.() || window.amBoxDraft || (!$('modal-team').hidden && !$('team-editor').hidden) || !!$('reply-body').value || !$('modal-compose').hidden ||
    !!q('#review-editor:not([hidden]) textarea#review-input')?.value ||
    ['compose-subject','compose-body','compose-to-input','compose-cc'].some(id=>!!$(id).value);
  $('am-zoom').onclick=()=>post({action:'zoom'});
  $('am-fold').onclick=()=>post({action:'fold'});
  $('am-hide').onclick=()=>post({action:'hide'});
  $('btn-thread-back').title='返回列表';
  $('mail-search-input').setAttribute('aria-label','搜索邮件');
  $('reply-body').placeholder='回复消息…  ⌘ + Enter 发送';
  $('reply-to-input').placeholder='收件人';
  $('reply-cc-input').placeholder='抄送';
  $('compose-to-input').placeholder='输入收件人并回车';
  $('compose-cc').placeholder='可选';
  $('compose-subject').placeholder='主题';
  $('compose-body').placeholder='写下消息…  支持 Markdown';
  const reply = $('reply-form');
  const expand=document.createElement('button');
  expand.id='am-options'; expand.type='button'; expand.textContent='收件人和选项';
  expand.onclick=()=>reply.classList.toggle('am-expanded');
  reply.querySelector('.reply-dock-footer').prepend(expand);
  $('reply-body').addEventListener('focus',()=>{ if(root.classList.contains('am-folded')) $('am-fold').click(); });
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', event => {
    root.dataset.theme = event.matches ? 'dark' : 'light';
  });
  const css=document.createElement('style');
  css.textContent=window.__amCSS;
  document.head.append(css);
  let last='', queued=false;
  function update() {
    queued=false;
    const folded=root.classList.contains('am-folded');
    const enlarged=root.classList.contains('am-enlarged');
    const modal=!!q('.modal-overlay:not([hidden]),#room[open]');
    const menuOpen=!!(moreMenu && !moreMenu.hidden);
    const detail=view.classList.contains('mobile-detail-open') || view.hidden;
    const unread=Number($('count-unread').textContent)||0;
    const attention=Number($('count-attention').textContent)||0;
    if ($('btn-invites')) {
      invites.hidden = $('btn-invites').hidden;
      invites.textContent = '邀请 ' + $('count-invites').textContent;
      invites.disabled = modal;
    }
    if ($('btn-reviews')) {
      const count = Number($('count-reviews').textContent) || 0;
      const badge = $('review-alert') || $('btn-reviews');
      reviews.hidden = badge.hidden;
      const ready = Number(badge.dataset.confirmCount) || 0;
      const label = $('btn-reviews').hidden ? '待审' :
        ready ? '待确认 ' + (ready > 99 ? '99+' : ready) : '待审 ' + (count > 99 ? '99+' : count);
      reviews.classList.toggle('has-results', ready > 0);
      if (reviews.textContent !== label) reviews.textContent = label;
      reviews.title = badge.title || '所有邮箱 · 待审 ' + count + ' 封 · 查看审查记录';
      reviews.setAttribute('aria-haspopup', badge.getAttribute('aria-haspopup') || 'dialog');
      reviews.classList.toggle('has-items', count > 0);
      reviews.disabled = modal;
    }
    const active=Object.keys(buttons).find(k=>buttons[k][1]?.classList.contains('active'));
    for(const [k,[b]] of Object.entries(buttons)){
      b.setAttribute('aria-pressed',String(active===k));
      const n=k==='inbox'?unread:attention;
      const badge = b.querySelector('small');
      if(badge) badge.textContent=n>0?Math.min(99,n)+(n>99?'+':''):'';
    }
    const roomBadge = $('am-room-badge');
    const countRoom = $('count-room');
    if (roomBadge && countRoom) {
      const raw = String(countRoom.textContent || '').trim();
      const rn = raw.endsWith('+') ? 100 : (Number(raw) || 0);
      const hideRoom = countRoom.hidden || rn <= 0;
      roomBadge.hidden = hideRoom;
      roomBadge.textContent = hideRoom ? '' : (rn > 99 ? '99+' : String(rn));
    }
    $('am-status').textContent=root.classList.contains('am-offline')?'离线':folded&&unread?unread+' 未读':'';
    $('am-fold').title=folded?'展开':'折叠';
    $('am-fold').setAttribute('aria-label',$('am-fold').title);
    $('am-compose').disabled=modal || $('btn-compose').disabled;
    $('am-compose').title=$('btn-compose').title;
    if ($('am-more')) $('am-more').disabled=modal;
    const empty=list.querySelector('.list-empty-state');
    if(empty&&!empty.classList.contains('am-done')){
      empty.classList.add('am-done');
      const filtered=!!$('btn-inline-clear-filters');
      const p=empty.querySelector('p');
      const symbol=document.createElement('span');
      symbol.className='am-empty-icon';
      symbol.innerHTML=icon(filtered?'M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0Zm-2 6 6 6':'M3 13l3-9h12l3 9v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1ZM3 13h5l1.6 2h4.8l1.6-2h5M9 9l2 2 4-4',27);
      empty.prepend(symbol);
      if(p) p.textContent=filtered?'没有匹配的邮件':active==='attention'?'没有待办邮件':'这里还没有邮件';
      if(filtered) $('btn-inline-clear-filters').textContent='清除筛选';
      else if($('btn-inline-compose')){
        const link=$('btn-inline-compose');
        link.disabled=active!=='attention' && $('btn-compose').disabled;
        link.textContent=link.disabled?$('btn-compose').title:active==='attention'?'查看收件箱 →':'写一封信 →';
        if(active==='attention')link.addEventListener('click',e=>{e.stopImmediatePropagation();$('am-inbox').click()},true);
      }
    }
    // Include the actual tile gaps and footer inset so a short list never clips its last row.
    const rows = Array.from(list.children).slice(0,4);
    const listHeight = rows.reduce((n,v)=>n+v.getBoundingClientRect().height+parseFloat(getComputedStyle(v).marginTop),0);
    const notice = ($('mb-sync-note')?.offsetHeight || 0) + ($('team-tools')?.offsetHeight || 0) + ($('system-notices-wrap')?.offsetHeight || 0);
    const headerHeight = bar.offsetHeight + nav.offsetHeight + toolbar.offsetHeight + notice;
    const baseH = folded?52:enlarged?780:modal?690:detail?638:empty?288+notice:Math.min(630,headerHeight+listHeight+parseFloat(getComputedStyle(list).paddingBottom));
    const h = (!folded && menuOpen) ? Math.max(baseH, 540) : baseH;
    const key=h+':'+unread+':'+(enlarged?1:0);
    if(last!==key){last=key;post({height:h});}
  }
  function schedule() { if(!queued){queued=true; queueMicrotask(update);} }
  const obs=new MutationObserver(schedule);
  for(const el of [list,$("mb-sync-note"),$("system-notices-wrap"),$('count-unread'),$('count-attention'),$('count-room'),$('count-invites'),$('count-reviews'),$('thread-messages'),$('btn-compose-submit'),$('btn-reply-send'),$('thread-msg-count'),$('reply-as-hint')])if(el)obs.observe(el,{childList:true,subtree:true,characterData:true});
  for(const el of [root,view,moreMenu,$('count-room'),...document.querySelectorAll('.modal-overlay,.nav-item')])
    if(el)obs.observe(el,{attributes:true,attributeFilter:['class','hidden']});
  // A handoff can finish without changing the total pending count.
  if ($('review-alert')) obs.observe($('review-alert'),{attributes:true,attributeFilter:['data-confirm-count','hidden','title']});
  if ($('room')) obs.observe($('room'),{attributes:true,attributeFilter:['open']});
  // The native panel only needs focus state, never input content.
  const updateEditing = () => post({editing:!!document.activeElement?.matches('input,textarea,select,[contenteditable="true"]')});
  document.addEventListener('focusin',updateEditing,true);
  document.addEventListener('focusout',()=>queueMicrotask(updateEditing),true);
  document.addEventListener('compositionstart',()=>post({composing:true}),true);
  document.addEventListener('compositionend',()=>post({composing:false}),true);
  updateEditing();
  // Keep the native grip clear and preserve drafts on collapse.
  document.addEventListener('keydown',e=>{
    if(root.classList.contains('am-folded')&&!e.metaKey) e.stopImmediatePropagation();
  },true);
  window.addEventListener('load',()=>{
    if($('persona-select').value==='human' && $('persona-select').disabled)post({role:'human'});
  });
  update();
})();
