(() => {
  const $ = id => document.getElementById(id);
  const q = sel => document.querySelector(sel);
  const post = info => window.webkit.messageHandlers.agentMailFloat.postMessage(info);
  if (!$('persona-select') || !$('mail-list') || localStorage.getItem('agent_mail_persona') !== 'human') return;
  const icon = (path,size=17) => '<svg aria-hidden="true" width="'+size+'" height="'+size+'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round"><path d="'+path+'"/></svg>';
  const zoomExpandIcon = 'M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7';
  const zoomRestoreIcon = 'M4 14h6v6M20 10h-6V4M14 10l7-7M10 14l-7 7';
  const bar = document.createElement('div');
  bar.id = 'am-bar';
  bar.innerHTML = '<span class="am-brand"><span class="am-logo">'+icon('M5 5h14q2 0 2 2v10q0 2-2 2H5q-2 0-2-2V7q0-2 2-2ZM3 7l9 6 9-6',19)+'</span>'+
    '<strong>Agent Mail</strong><span id="am-status"></span></span><span class="am-role">human</span>'+
    '<button id="am-compose" title="写信 (C)">'+icon('M13 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8M17 3l4 4M10 14l-1 3 4-1 9-9a1 1 0 0 0 0-1l-4-4a1 1 0 0 0-1 0Z',15)+'<span>写信</span></button>'+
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
  const labels = {attention:'待处理',inbox:'收件箱',sent:'已发送',all:'全部',archived:'归档'};
  const buttons = {};
  for (const [key,label] of Object.entries(labels)) {
    const original = q('[data-nav="mail:'+key+'"]');
    const b = document.createElement('button');
    b.id='am-'+key;
    if (key === 'archived') {
      b.className = 'icon-btn icon-btn-sm';
      b.title = label;
      b.setAttribute('aria-label', label);
      b.append(original.querySelector('svg')?.cloneNode(true) || label);
    } else {
      b.textContent=label;
      if (['attention','inbox'].includes(key)) b.append(document.createElement('small'));
      nav.append(b);
    }
    b.onclick=() => { $('btn-thread-back').click(); original.click(); };
    buttons[key] = [b,original];
  }
  if ($('room') && $('btn-room')) {
    const openRoom = document.createElement('button');
    openRoom.id = 'am-room';
    openRoom.textContent = '讨论室';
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
  if ($('btn-policy-open')) $('am-zoom').before($('btn-policy-open'));
  $('app').prepend(nav);
  const toolbar = pane.querySelector('.pane-toolbar');
  if ($('btn-mark-all-read')) toolbar.append($('btn-mark-all-read'));
  toolbar.append($('filter-unread-btn'),buttons.archived[0],$('btn-refresh-mail'));
  $('filter-unread-btn').textContent='未读';
  $('mail-search-input').placeholder='搜索主题、正文或发件人';
  $('btn-refresh-mail').title='刷新邮件';
  $('am-compose').onclick=()=>{post({action:'expand'}); $('btn-compose').click(); update();};
  window.amSetFolded=fold=>{if(fold && $('room')?.open) $('room').close();root.classList.toggle('am-folded',fold); update();};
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
  $('modal-compose-title').textContent='写信';
  $('compose-form').querySelector('.modal-footer [data-close-modal]').textContent='取消';
  $('compose-form').querySelector('summary').textContent='代码与附件引用（可选）';
  const words = {To:'收件人',Cc:'抄送','Coding Plan':'关联计划',Type:'类型',Priority:'优先级',
    Subject:'主题','Body (Markdown)':'正文',Write:'编辑',Preview:'预览','Expects reply':'需要回复'};
  document.querySelectorAll('#compose-form .form-label,#compose-form .editor-tab,#compose-form .checkbox-card span,.reply-options span').forEach(el=>{
    const t=el.firstChild;
    if (t && words[t.textContent.trim()]) t.textContent=words[t.textContent.trim()];
  });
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
  const textMap = {note:'备注',status:'进度',question:'提问',decision:'决定',blocker:'阻塞',handoff:'交接',
    'review.request':'请求评审','review.result':'评审结果','plan.propose':'计划提案','plan.update':'计划更新',
    'needs reply':'待回复','expects reply':'待回复',unread:'未读',Ack:'确认','✓ acked':'✓ 已确认',
    'Mark Read':'标为已读','✓ Read':'✓ 已读','✓ Acked':'✓ 已确认',Archive:'归档','✓ Archived':'✓ 已归档',
    'Send Reply':'发送回复','Send Message':'发送','Sending…':'发送中…',normal:'普通',low:'低',high:'高',urgent:'紧急',
    'Replying as':'回复身份',None:'无',To:'收件人',Cc:'抄送'};
  const relative = text => text.replace(/just now/g,'刚刚').replace(/(\d+)([smhd]) ago/g,
      (_,n,unit)=>n+({s:' 秒前',m:' 分钟前',h:' 小时前',d:' 天前'}[unit]));
  function localize(){
    document.querySelectorAll('.msg-tags .pill:not(.pill-branch,.pill-plan-link),.thread-msg-pills > *,#btn-thread-read,#btn-thread-ack,#btn-thread-archive,#btn-reply-send,#btn-compose-submit,.addr-label,.type-preset,#reply-priority option,#compose-priority option,#compose-type option,#compose-plan option[value=""]').forEach(el=>{
      const src=el.textContent.trim();
      if(Object.hasOwn(textMap,src)){
        if(el.tagName==='OPTION'&&!el.hasAttribute('value'))el.value=src;
        el.textContent=textMap[src];
      }
    });
    document.querySelectorAll('.msg-time,.thread-msg-time-row span').forEach(el=>{
      const val=relative(el.textContent);if(val!==el.textContent)el.textContent=val;
    });
    const count=$('thread-msg-count');
    if(/ messages?$/.test(count.textContent)) count.textContent=count.textContent.replace(/ messages?$/,' 封');
    const hint=$('reply-as-hint').firstChild;
    if(hint&&hint.nodeType===3&&hint.textContent.includes('Replying as'))hint.textContent='回复身份 ';
    const pill=$('compose-from-pill');
    if(pill.textContent.startsWith('from:'))pill.textContent=pill.textContent.slice(5).trim();
  }
  let last='', queued=false;
  function update() {
    queued=false;
    localize();
    const folded=root.classList.contains('am-folded');
    const enlarged=root.classList.contains('am-enlarged');
    const modal=!!q('.modal-overlay:not([hidden]),#room[open]');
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
    const active=Object.keys(buttons).find(k=>buttons[k][1].classList.contains('active'));
    for(const [k,[b]] of Object.entries(buttons)){
      b.setAttribute('aria-pressed',String(active===k));
      const n=k==='inbox'?unread:attention;
      const badge = b.querySelector('small');
      if(badge) badge.textContent=n>0?Math.min(99,n)+(n>99?'+':''):'';
    }
    $('am-status').textContent=root.classList.contains('am-offline')?'离线':folded&&unread?unread+' 未读':'';
    $('am-fold').title=folded?'展开':'折叠';
    $('am-fold').setAttribute('aria-label',$('am-fold').title);
    $('am-compose').disabled=modal || $('btn-compose').disabled;
    $('am-compose').title=$('btn-compose').title;
    const empty=list.querySelector('.list-empty-state');
    if(empty&&!empty.classList.contains('am-done')){
      empty.classList.add('am-done');
      const filtered=!!$('btn-inline-clear-filters');
      const p=empty.querySelector('p');
      const symbol=document.createElement('span');
      symbol.className='am-empty-icon';
      symbol.innerHTML=icon(filtered?'M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0Zm-2 6 6 6':'M3 13l3-9h12l3 9v6a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1ZM3 13h5l1.6 2h4.8l1.6-2h5M9 9l2 2 4-4',27);
      empty.prepend(symbol);
      if(p) p.textContent=filtered?'没有匹配的邮件':active==='attention'?'没有待处理的邮件':'这里还没有邮件';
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
    const notice = ($('mb-sync-note')?.offsetHeight || 0) + ($('team-tools')?.offsetHeight || 0);
    const headerHeight = bar.offsetHeight + nav.offsetHeight + toolbar.offsetHeight + notice;
    const h = folded?52:enlarged?780:modal?690:detail?638:empty?288+notice:Math.min(630,headerHeight+listHeight+parseFloat(getComputedStyle(list).paddingBottom));
    const key=h+':'+unread+':'+(enlarged?1:0);
    if(last!==key){last=key;post({height:h});}
  }
  function schedule() { if(!queued){queued=true; queueMicrotask(update);} }
  const obs=new MutationObserver(schedule);
  for(const el of [list,$("mb-sync-note"),$('count-unread'),$('count-attention'),$('count-invites'),$('count-reviews'),$('thread-messages'),$('btn-compose-submit'),$('btn-reply-send'),$('thread-msg-count'),$('reply-as-hint')])if(el)obs.observe(el,{childList:true,subtree:true,characterData:true});
  for(const el of [root,view,...document.querySelectorAll('.modal-overlay,.nav-item')])
    obs.observe(el,{attributes:true,attributeFilter:['class','hidden']});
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
