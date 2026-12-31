import Cocoa
import WebKit
extension PanelApp {
    func runChecks() {
        Task { @MainActor in
            let folder = URL(fileURLWithPath: CommandLine.arguments[2])
            @MainActor func wait(_ condition:String, _ action:String="") async throws {
                if !action.isEmpty { _ = try await web.evaluateJavaScript(action+";true") }
                for _ in 0..<35 {
                    try await Task.sleep(nanoseconds:100_000_000)
                    if (try? await web.evaluateJavaScript(condition)) as? Bool == true {
                        print("OK",condition); return
                    }
                }
                print("FAILED",condition,"window",panel.frame.size,"hidden",web.isHidden)
                print(try await web.evaluateJavaScript("document.body.innerText.slice(0,480)") ?? "")
                exit(1)
            }
            // Use AppKit events: DOM click() bypasses first-mouse handling.
            @MainActor func firstClick(_ selector: String) async throws {
                // WebKit needs an ordered window. Keep the fixture invisible and
                // send events directly to it, never to the system event queue.
                panel.alphaValue = 0
                panel.ignoresMouseEvents = true
                panel.orderFrontRegardless()
                try await Task.sleep(nanoseconds:160_000_000)
                defer { panel.orderOut(nil) }
                let js = """
                    (() => {
                        const target = document.querySelector('\(selector)');
                        window.fixtureClicks = 0;
                        if (window._fixtureClickHandler) {
                            document.removeEventListener('click', window._fixtureClickHandler, true);
                        }
                        window._fixtureClickHandler = e => {
                            if (e.isTrusted && e.target.closest('\(selector)')) window.fixtureClicks++;
                        };
                        // A visibility refresh can replace individual mail cards.
                        document.addEventListener('click', window._fixtureClickHandler, true);
                        const r = target.getBoundingClientRect();
                        return [r.left+r.width/2, r.top+r.height/2];
                    })()
                    """
                let point = try await web.evaluateJavaScript(js) as! [CGFloat]
                let local = NSPoint(x:point[0], y:web.isFlipped ? point[1] : web.bounds.height-point[1])
                let pos = web.convert(local, to:nil)
                let hit = panel.contentView!.hitTest(pos)!
                precondition(!panel.isKeyWindow && hit.isDescendant(of:web))
                for type in [NSEvent.EventType.leftMouseDown, .leftMouseUp] {
                    let event = NSEvent.mouseEvent(with:type, location:pos, modifierFlags:[],
                        timestamp:ProcessInfo.processInfo.systemUptime, windowNumber:panel.windowNumber,
                        context:nil, eventNumber:1, clickCount:1, pressure:type == .leftMouseDown ? 1 : 0)!
                    if type == .leftMouseDown && !hit.acceptsFirstMouse(for:event) {
                        print("FAILED: first click rejected",selector,Swift.type(of:hit))
                        exit(1)
                    }
                    panel.sendEvent(event)
                }
                try await wait("window.fixtureClicks === 1")
            }
            @MainActor func snap(_ name:String) async throws {
                try await Task.sleep(nanoseconds:300_000_000)
                let image = try await web.takeSnapshot(configuration:nil)
                let rep = NSBitmapImageRep(data:image.tiffRepresentation!)!
                try rep.representation(using:.png, properties:[:])!.write(to:folder.appendingPathComponent("demo-"+name+".png"))
            }
            do {
                try await wait("document.querySelectorAll('#mail-list .msg-card').length===4 && !!document.querySelector('#am-bar')")
                _ = try await web.evaluateJavaScript("window.I=id=>document.getElementById(id);window.Q=s=>document.querySelector(s);true")
                try await wait("I('persona-select').value==='human' && I('persona-select').disabled && I('count-unread').textContent==='4'")
                try await wait("!!I('am-zoom') && Q('#am-bar .mb-pick')?.options.length===4 && Q('.mb-pick').getBoundingClientRect().left>118 && I('am-bar').scrollWidth<=390")
                try await wait("I('room').open && innerHeight>400","I('am-room').click()")
                try await wait("Q('#room-feed article') && !I('room-reply').hidden",
                    "I('room-url').value='https://github.com/example/project/issues/42';I('room-open').requestSubmit()")
                try await wait("Q('.room-back-btn') && Q('#room-feed .room-comment .room-comment-author')?.textContent==='researcher'")
                try await wait("I('room').scrollWidth<=innerWidth && I('room-copy').getBoundingClientRect().bottom<=innerHeight")
                try await wait("getComputedStyle(I('app')).visibility==='hidden' && getComputedStyle(I('room')).visibility==='visible'")
                try await wait("Q('#room-feed .room-comment .room-comment-body').innerText.includes('离线恢复后只投递一次') && Q('#room-feed .room-comment .room-comment-link').href.endsWith('#issuecomment-88')")
                try await snap("room")
                try await wait("!I('hub').hidden", "I('hub-toggle').click()")
                try await wait("I('hub-feed').innerText.includes('researcher')",
                    "I('hub-repo').value='example/project';I('hub-open').requestSubmit()")
                try await wait("Q('#hub-tabs [data-kind=discussions]') && !Q('#hub-tabs [data-kind=branches]') && I('room').scrollWidth<=innerWidth")
                try await snap("hub")
                try await wait("I('hub').hidden && !I('room-reply').hidden","I('hub-toggle').click()")
                try await wait("window.amHasDraft()", "I('room-body').value='本地草稿';I('room-body').dispatchEvent(new Event('input'))")
                try await wait("!I('room').open", "I('room-body').value='';I('room-body').dispatchEvent(new Event('input'));I('room-close').click()")
                try await wait("!Q('.mb-panel') && Q('#mail-list .msg-card .mb-source') && I('am-compose').disabled && I('am-nav').offsetHeight>0","window.originalList=I('mail-list');Q('.mb-pick').value='all';Q('.mb-pick').dispatchEvent(new Event('change'))")
                try await wait("I('mail-list')===originalList && Q('.list-empty-state') && innerHeight===288 && I('am-nav').offsetHeight>0 && !I('am-compose').disabled","Q('.mb-pick').selectedIndex=2;Q('.mb-pick').dispatchEvent(new Event('change'))")
                try await snap("external")
                try await wait("!I('modal-compose').hidden && I('mb-recipient').value==='partner' && I('compose-cc').offsetHeight===0","I('btn-compose').click()")
                try await wait("I('modal-compose').hidden && !Q('.mb-pick').disabled","Q('#compose-form [data-close-modal]').click()")
                try await wait("!I('team-tools').hidden && I('team-identity').value==='human@alice' && innerHeight>288", "Q('.mb-pick').selectedIndex=3;Q('.mb-pick').dispatchEvent(new Event('change'))")
                try await wait("I('count-unread').textContent==='1' && I('mail-list').innerText.includes('团队公告')")
                try await wait("I('persona-select').value==='cc@alice'", "I('team-identity').value='cc@alice';I('team-identity').dispatchEvent(new Event('change'))")
                try await wait("I('count-unread').textContent==='1' && I('mail-list').innerText.includes('团队公告')")
                try await wait("!I('modal-team').hidden && I('team-new').hidden", "I('team-people').click()")
                try await wait("I('modal-team').hidden && !Q('.mb-pick').disabled", "Q('#modal-team [data-close-modal]').click()")
                try await wait("!I('modal-compose').hidden && !I('team-to-filter').hidden && !I('mb-recipient').value", "I('btn-compose').click()")
                try await wait("I('mb-recipient').options.length===2 && I('mb-recipient').options[1].value==='cc@bob'", "I('team-to-filter').value='bob';I('team-to-filter').dispatchEvent(new Event('input'))")
                try await wait("I('modal-compose').hidden && !Q('.mb-pick').disabled", "Q('#compose-form [data-close-modal]').click()")
                try await wait("I('mail-list')===originalList && document.querySelectorAll('#mail-list .msg-card').length===4 && !I('am-compose').disabled","Q('.mb-pick').value='internal';Q('.mb-pick').dispatchEvent(new Event('change'))")
                guard let glass = panel.contentView as? NSGlassEffectView else { fatalError("no glass") }
                precondition(glass.cornerRadius == 26 && glass.layer?.cornerCurve == .continuous && !panel.hasShadow)
                #if compiler(>=6.4)
                if #available(macOS 27.0, *) { precondition(glass.effectIsInteractive) }
                #endif
                precondition(glass.contentView === web.superview && !panel.isOpaque && web.underPageBackgroundColor.alphaComponent == 0)
                precondition((web.value(forKey:"drawsBackground") as? Bool) == false)
                try await wait("['html','#app','.main-stage','#mail-list-pane','#mail-list'].every(s=>getComputedStyle(Q(s)).backgroundColor==='rgba(0, 0, 0, 0)')")
                let bounds = NSScreen.screens.first!.visibleFrame.insetBy(dx:5,dy:5)
                let rect = NSRect(x:bounds.midX.rounded()-90,y:bounds.maxY-38,width:180,height:38)
                @MainActor func host(_ visible:Bool, _ expanded:Bool=false, _ r:NSRect?=nil) -> Notification {
                    Notification(name:Island.host,userInfo:["visible":visible,"expanded":expanded,"frame":NSStringFromRect(r ?? rect)])
                }
                @MainActor func command(_ action:String,_ target:String="mail") -> Notification {
                    Notification(name:Island.command,userInfo:["target":target,"action":action,"frame":NSStringFromRect(rect)])
                }
                @MainActor func replacing(_ note: Notification) -> Notification {
                    var info = note.userInfo!
                    info["mailReplacesIsland"] = true
                    return Notification(name: note.name, userInfo: info)
                }
                precondition(island.status.online && island.status.unread == 5)
                hostChanged(host(true))
                finishStartup()
                precondition(!island.presented && island.anchor == rect && grip.isHidden)
                commandReceived(command("show","other"))
                commandReceived(command("ack"))
                commandReceived(Notification(name:Island.command,userInfo:["target":"mail","action":"show","frame":"bad"]))
                precondition(!island.presented)
                commandReceived(command("show"))
                precondition(island.status.expanded && abs(panel.frame.maxY-rect.minY+6)<1 && !panel.isKeyWindow)
                let shifted = rect.offsetBy(dx:45,dy:-10)
                hostChanged(host(true,false,shifted))
                precondition(abs(panel.frame.midX-shifted.midX)<1 && abs(panel.frame.maxY-shifted.minY+6)<1)
                hostChanged(host(true))
                hostChanged(replacing(host(true)))
                precondition(island.status.expanded && abs(panel.frame.maxY-rect.maxY)<1)
                commandReceived(replacing(command("hide")))
                hostChanged(replacing(host(true)))
                precondition(!island.presented && !island.status.expanded && grip.isHidden)
                commandReceived(replacing(command("show")))
                precondition(abs(panel.frame.midX-rect.midX)<1 && abs(panel.frame.maxY-rect.maxY)<1)
                let noEcho = island.simulatedPosts.count
                for _ in 0..<5 { hostChanged(replacing(host(true))) }
                precondition(island.simulatedPosts.count == noEcho && island.status.expanded)
                hostChanged(replacing(host(true,false,shifted)))
                precondition(abs(panel.frame.midX-shifted.midX)<1 && abs(panel.frame.maxY-shifted.maxY)<1)
                hostChanged(host(true,false,shifted))
                precondition(!island.replacesIsland && abs(panel.frame.maxY-shifted.minY+6)<1)
                hostChanged(replacing(host(true)))
                print("OK island replacement, no feedback loop, legacy host fallback")
                var review = replacing(command("show")).userInfo!
                review["review"] = true
                commandReceived(Notification(name:Island.command, userInfo:review))
                try await wait("!I('modal-reviews').hidden && I('review-active').getAttribute('aria-pressed')==='true'")
                try await wait("I('modal-reviews').hidden", "Q('#modal-reviews .modal-close').click()")
                recordReviews(3, 1)
                recordReviews(2, 3)
                precondition(island.simulatedPosts.last?["reviews"] as? Int == 3)
                precondition(island.simulatedPosts.last?["confirmations"] as? Int == 1)
                precondition(island.status.unread == 5)
                recordReviews(0, 0)
                print("OK independent approval counts and read-only review command")
                // Simulate an idle minute. Even unchanged counts have to keep
                // the host slot alive. Extra layout events must not echo.
                let idlePosts = island.simulatedPosts.count
                let overview = island.lastOverview, reviews = island.lastReviews
                let lastStatus = island.status
                for tick in 1...30 {
                    island.lastPublish = Date().addingTimeInterval(-2)
                    hostChanged(replacing(host(true)))
                    hostChanged(replacing(host(true)))
                    precondition(island.simulatedPosts.count == idlePosts + tick)
                    precondition(island.status == lastStatus && island.anchor == rect)
                    precondition(island.lastOverview == overview && island.lastReviews == reviews)
                }
                print("OK idle shared mail presence independent of polling, no layout echoes")
                let before = island.simulatedPosts.count
                heartbeat()
                precondition(island.simulatedPosts.count == before)
                heartbeat(at: Date().addingTimeInterval(Island.keepaliveInterval + 1))
                precondition(island.simulatedPosts.count == before+1)
                for data in island.simulatedPosts {
                    precondition(Set(data.keys)==["unread","room_unread","expanded","online","reviews","confirmations"] && PropertyListSerialization.propertyList(data,isValidFor:.binary))
                }
                @MainActor func shortcut(_ code: UInt16, up: Bool = false, shift: Bool = false) -> NSEvent {
                    NSEvent.keyEvent(with: up ? .keyUp : .keyDown, location:.zero, modifierFlags:shift ? .shift : [],
                        timestamp:ProcessInfo.processInfo.systemUptime,windowNumber:panel.windowNumber,context:nil,
                        characters:"",charactersIgnoringModifiers:"",isARepeat:false,keyCode:code)!
                }
                panel.alphaValue = 0
                panel.orderFrontRegardless()
                precondition(!panel.handleIslandKey(shortcut(48)))
                var movable = replacing(host(true)).userInfo!
                movable["panelDrag"] = true
                let dragHost = Notification(name:Island.host,userInfo:movable)
                hostChanged(dragHost)
                precondition(!grip.isHidden && glass.layer?.masksToBounds == true &&
                             glass.layer?.cornerRadius == 26 && !panel.hasShadow)
                let origin = panel.frame
                let first = NSPoint(x:origin.minX+53,y:origin.maxY-24)
                let last = NSPoint(x:first.x+52,y:first.y-31)
                let initial = island.simulatedPosts.count
                @MainActor func dragEvent(_ type:NSEvent.EventType, _ point:NSPoint) {
                    let event = NSEvent.mouseEvent(with:type,location:panel.convertPoint(fromScreen:point),
                        modifierFlags:[],timestamp:ProcessInfo.processInfo.systemUptime,
                        windowNumber:panel.windowNumber,context:nil,eventNumber:0,clickCount:1,pressure:1)!
                    panel.sendEvent(event)
                }
                dragEvent(.leftMouseDown,first)
                dragEvent(.leftMouseDragged,last)
                hostChanged(dragHost)
                resize(requested)
                precondition(panel.frame == origin.offsetBy(dx:52,dy:-31) && island.simulatedPosts.count == initial)
                dragEvent(.leftMouseUp,last)
                let drop = island.simulatedPosts.last!
                precondition(island.simulatedPosts.count == initial+1 && Set(drop.keys) == ["source","frame"] &&
                             drop["source"] as? String == "mail" && Island.frame(drop["frame"]) == panel.frame &&
                             island.status.expanded && island.dragAnchor == nil)
                print("OK Mail title drag survives heartbeat, sends one drop and clips expanded glass")
                var attached = host(true).userInfo!
                attached["focusNavigation"] = true
                hostChanged(Notification(name:Island.host,userInfo:attached))
                var focus = command("show").userInfo!
                focus["focus"] = true
                commandReceived(Notification(name:Island.command,userInfo:focus))
                precondition(panel.isKeyWindow && panel.handleIslandKey(shortcut(48,shift:true)))
                precondition(island.simulatedPosts.last?["direction"] as? String == "previous")
                precondition(!panel.handleIslandKey(shortcut(48,up:true)))
                panel.editing = true
                precondition(!panel.handleIslandKey(shortcut(48)))
                panel.editing = false
                panel.composing = true
                precondition(!panel.handleIslandKey(shortcut(53)))
                panel.composing = false
                panel.resignKey()
                hostChanged(Notification(name:Island.host,userInfo:attached))
                precondition(!panel.handleIslandKey(shortcut(48)))
                panel.focusIsland()
                precondition(panel.handleIslandKey(shortcut(53)) && !panel.handleIslandKey(shortcut(53,up:true)))
                precondition(!island.presented)
                panel.orderOut(nil)
                print("OK Mail click focus, Tab, editor, IME, blur, heartbeat and Escape")
                hostChanged(host(true,true))
                hostChanged(host(true))
                precondition(!island.presented)
                hostChanged(host(false))
                precondition(!grip.isHidden && island.presented && island.folded && !island.status.expanded)
                try await wait("innerHeight===52")
                precondition(glass.cornerRadius == 25 && glass.layer?.masksToBounds == true && !panel.hasShadow)
                try await wait("innerHeight>400","I('am-fold').click()")
                precondition(glass.cornerRadius == 26 && glass.layer?.masksToBounds == true && glass.layer?.cornerRadius == 26 && !panel.hasShadow)
                try await wait("getComputedStyle(Q('.msg-card')).borderRadius==='13px' && getComputedStyle(I('am-nav')).borderRadius==='11px'")
                try await wait("I('am-nav').scrollWidth<=I('am-nav').clientWidth && I('am-bar').scrollWidth<=innerWidth")
                try await wait("I('mail-list').scrollHeight<=I('mail-list').clientHeight+1 || innerHeight>=630")
                for x in [-1280.0,-960,-200] {
                    for y in [-240.0,120,410] {
                        let screen = NSRect(x:-1280,y:-240,width:1280,height:700)
                        let hostRect = NSRect(x:x,y:y,width:160,height:38)
                        let result = Island.layout(hostRect,in:screen,height:690)
                        precondition(screen.contains(result) && !result.intersects(hostRect))
                        let replacement = Island.layout(hostRect,in:screen,height:720,replacesIsland:true)
                        precondition(screen.contains(replacement) && replacement.height == screen.height)
                        let wide = Island.layout(hostRect,in:screen,height:780,panelWidth:enlargedWidth,replacesIsland:true)
                        precondition(screen.contains(wide) && wide.width == min(enlargedWidth, screen.width))
                    }
                }
                print("OK native glass, startup, host and command filtering, heartbeat, geometry")
                // Bound text contrast on both extremes of the glass backdrop.
                let originalTheme = try await web.evaluateJavaScript("document.documentElement.dataset.theme") as! String
                for theme in ["dark","light"] {
                    _ = try await web.evaluateJavaScript("document.documentElement.dataset.theme='\(theme)'")
                    try await Task.sleep(nanoseconds:200_000_000)
                    let check = #"""
                    (() => {
                      const rgba = css => {
                        const parts = css.match(/[\d.]+/g).map(Number);
                        return css.startsWith('color(srgb ') ? parts.map((v,i)=>i<3 ? 255*v : v) : parts;
                      };
                      const over = (base, [r,g,b,a=1]) => [r,g,b].map((x,i)=>x*a+base[i]*(1-a));
                      const lum = rgb => rgb.reduce((n,x,i)=>{
                        const s=x/255;
                        return n+[.2126,.7152,.0722][i]*(s<=.04045?s/12.92:((s+.055)/1.055)**2.4);
                      }, .05);
                      const alpha = rgba(getComputedStyle(document.body).backgroundColor)[3];
                      const reduced = matchMedia('(prefers-contrast: more), (prefers-reduced-transparency: reduce)').matches;
                      if (!(reduced ? alpha >= .95 : alpha >= .25 && alpha <= .35))
                        throw Error('Unexpected glass fill: '+alpha);
                      const cases = [];
                      const theme = getComputedStyle(document.documentElement);
                      const active = getComputedStyle(Q('#am-nav [aria-pressed=true]'));
                      const token = name => {
                        const span = document.createElement('span');
                        span.style.color = theme.getPropertyValue(name);
                        document.body.append(span);
                        const color = getComputedStyle(span).color;
                        span.remove();
                        return color;
                      };
                      if (active.color !== token('--accent-text') || active.backgroundColor !== token('--accent-soft')
                          || !getComputedStyle(Q('.am-logo')).backgroundImage.includes(token('--accent')))
                        throw Error('Web palette mismatch');
                      const probe = document.createElement('div');
                      probe.className='list-empty-state';
                      probe.innerHTML='<p>没有待处理的邮件</p><button>查看收件箱</button>';
                      I('mail-list').append(probe);
                      const badges = document.createElement('div');
                      badges.innerHTML='<span class="pill pill-acked">✓ 已确认</span><span class="pill pill-type-neutral">进度</span>';
                      Q('#mail-list .msg-card').append(badges);
                      for (const el of document.querySelectorAll('.list-empty-state p,.list-empty-state button,.msg-subject,.msg-preview,.msg-time,.msg-recipients-text,.agent-badge.agent-sm,.pill,#am-nav button,#am-bar strong,.am-role,#am-compose,#mail-search-input,#btn-mark-all-read,#filter-unread-btn,#am-archived,#btn-refresh-mail')) {
                        if (!el.getClientRects().length) continue;
                        const stack=[];
                        for(let cur=el;cur;cur=cur.parentElement) stack.unshift(rgba(getComputedStyle(cur).backgroundColor));
                        const style=getComputedStyle(el,el.id==='mail-search-input'?'::placeholder':null);
                        // The fill covers the inner half of the stroke. Require a pixel outside.
                        if (style.paintOrder.startsWith('stroke') && parseFloat(style.webkitTextStrokeWidth)*devicePixelRatio>=2)
                          stack.push(rgba(style.webkitTextStrokeColor));
                        const color=rgba(style.color);
                        for (const level of [0,255]) {
                          const bg=stack.reduce(over,[level,level,level]);
                          const ratio=lum(over(bg,color))/lum(bg);
                          cases.push([Math.max(ratio,1/ratio), el.className||el.id||el.tagName, level]);
                        }
                      }
                      probe.remove();
                      badges.remove();
                      if (cases.length < 30) throw Error('Missing fixture text');
                      return cases.sort((a,b)=>a[0]-b[0])[0];
                    })()
                    """#
                    let minCase = try await web.evaluateJavaScript(check) as! [Any]
                    print("Contrast minimum", theme, minCase)
                    guard let ratio = minCase[0] as? Double, ratio >= 4.5 else { exit(1) }
                    _ = try await web.evaluateJavaScript("document.documentElement.style.backgroundColor='white'")
                    try await snap("white-"+theme)
                    _ = try await web.evaluateJavaScript("document.documentElement.style.backgroundColor=''")
                }
                _ = try await web.evaluateJavaScript("document.documentElement.dataset.theme='\(originalTheme)'")
                try await snap("inbox")
                if ProcessInfo.processInfo.environment["AMAIL_NATIVE_PREVIEW"] == "1" {
                    panel.ignoresMouseEvents = true
                    panel.orderFrontRegardless()
                    try await Task.sleep(nanoseconds:2_500_000_000)
                    panel.orderOut(nil)
                }
                precondition(booted && panel.level == .floating && !panel.hidesOnDeactivate)
                try await wait("innerHeight===52", "I('am-fold').click()")
                try await wait("innerHeight>400", "I('am-fold').click()")
                try await wait("!!Q('.pane-toolbar #btn-mark-all-read + #filter-unread-btn + #btn-refresh-mail') && !I('btn-mark-all-read').hidden")
                try await firstClick("#am-more")
                try await wait("!I('more-menu-popover').hidden && I('am-more').getAttribute('aria-expanded')==='true' && innerHeight>=540")
                try await firstClick("[data-menu-nav=\"mail:sent\"]")
                try await wait("I('more-menu-popover').hidden && !!Q('.am-done') && innerHeight===288")
                try await snap("empty")
                try await firstClick("#am-more")
                try await wait("!I('more-menu-popover').hidden && innerHeight>=540")
                try await firstClick("[data-menu-nav=\"mail:archived\"]")
                try await wait("I('more-menu-popover').hidden && !!Q('.am-done') && innerHeight===288")
                try await wait("!!Q('.msg-card') && !I('mail-list').innerText.includes('PRIVATE_FIXTURE') && I('am-inbox').ariaPressed==='true'","I('am-inbox').click()")
                try await wait("I('mail-list').childElementCount===1 && I('mail-list').innerText.includes('时间')","I('mail-search-input').value='本周'; I('mail-search-input').dispatchEvent(new Event('input'))")
                try await wait("I('mail-list').childElementCount===4","I('btn-search-clear').click()")
                hostChanged(replacing(host(true)))
                commandReceived(replacing(command("hide")))
                commandReceived(replacing(command("show")))
                try await firstClick("#mail-list .msg-card")
                try await wait("!I('thread-active-shell').hidden && I('thread-messages').innerText.includes('评审')")
                precondition(abs(panel.frame.maxY-rect.maxY)<1 && island.replacesIsland)
                try await snap("detail")
                try await wait("window.amHasDraft()","I('reply-body').value='模拟回复'")
                try await wait("!I('modal-compose').hidden && I('compose-from-pill').innerText.includes('human')","I('am-compose').click()")
                try await wait("getComputedStyle(I('app')).visibility==='hidden' && getComputedStyle(Q('#modal-compose .modal-card')).backgroundColor==='rgba(0, 0, 0, 0)'")
                precondition(abs(panel.frame.maxY-rect.maxY)<1 && island.replacesIsland)
                try await snap("compose")
                hostChanged(host(false))
                try await wait("innerHeight===52","I('compose-body').value='草稿';I('am-fold').click()")
                hostChanged(replacing(host(true)))
                precondition(!island.presented)
                commandReceived(replacing(command("show")))
                try await wait("innerHeight>500 && I('compose-body').value==='草稿'")
                commandReceived(replacing(command("hide")))
                hostChanged(replacing(host(true)))
                precondition(!island.presented && !island.status.expanded)
                recordCount(nil)
                precondition(!island.status.online && island.status.unread == 5)
                await refreshCount()
                precondition(island.status.online && island.status.unread == 5 && !island.presented)
                let legacy = try await Self.ownerCounts { path in
                    if path == "api/mailboxes?unread=1&reviews=1" {
                        return (200, Data(#"{"boxes":[{"unread":1,"counts_by_identity":{"cc@alice":{"unread":1}}},{"unread":2}]}"#.utf8))
                    }
                    precondition(path == "api/overview?agent=human")
                    return (200, Data(#"{"counts":{"unread":4}}"#.utf8))
                }
                precondition(legacy.unread == 7 && legacy.reviews == nil)
                let result = try await Self.ownerCounts { _ in
                    (200, Data(#"{"unread":9,"reviews":2,"confirmations":1}"#.utf8))
                }
                precondition(result.reviews == 2 && result.confirmations == 1 && result.unread == 9)
                let failed = try? await Self.ownerCounts { _ in (503, Data()) }
                precondition(failed == nil)
                print("OK hidden owner total includes team broadcast once, legacy counts, failed refresh")
                commandReceived(replacing(command("show")))
                try await wait("I('compose-body').value==='草稿' && I('reply-body').value==='模拟回复'","I('am-fold').click()")
                precondition(!island.presented && !island.folded)
                let seen = island.lastSeen!
                expire(at:seen.addingTimeInterval(6))
                precondition(island.anchor != nil)
                expire(at:seen.addingTimeInterval(6.1))
                precondition(island.anchor == nil && !island.replacesIsland && island.presented && island.folded)
                try await wait("innerHeight===52")
                try await wait("innerHeight>500 && I('compose-body').value==='草稿' && I('reply-body').value==='模拟回复'","I('am-fold').click()")
                hostChanged(host(true))
                precondition(island.status.expanded)
                panel.onHide?()
                precondition(!island.presented)
                toggle()
                precondition(island.status.expanded)
                hostChanged(host(false))
                precondition(island.presented && !island.folded && island.anchor == nil)
                try await wait("I('compose-body').value==='草稿' && I('reply-body').value==='模拟回复'")
                // Enlarge / restore two-column layout while preserving drafts and fold behavior.
                try await wait("I('modal-compose').hidden","Q('#compose-form [data-close-modal]').click()")
                let expectedWide = min(enlargedWidth, bounds.width)
                try await wait("document.documentElement.classList.contains('am-enlarged') && I('am-zoom').title==='还原' && Math.abs(innerWidth-\(Int(expectedWide)))<=1 && I('mail-list-pane').getBoundingClientRect().width>200 && I('mail-detail-pane').getBoundingClientRect().width>300 && I('mail-detail-pane').getBoundingClientRect().left>=I('mail-list-pane').getBoundingClientRect().right-1","I('am-zoom').click()")
                precondition(enlarged && zoomItem?.title == "还原悬浮窗" && abs(panel.frame.width - expectedWide) < 1)
                try await snap("enlarged")
                try await wait("innerHeight===52 && innerWidth===390","I('am-fold').click()")
                precondition(island.folded && enlarged && abs(panel.frame.width - compactWidth) < 1 && abs(panel.frame.height - 52) < 1)
                try await wait("document.documentElement.classList.contains('am-enlarged') && Math.abs(innerWidth-\(Int(expectedWide)))<=1 && innerHeight>600","I('am-fold').click()")
                precondition(!island.folded && enlarged && abs(panel.frame.width - expectedWide) < 1)
                try await wait("!document.documentElement.classList.contains('am-enlarged') && I('am-zoom').title==='放大' && innerWidth===390 && I('reply-body').value==='模拟回复'","I('am-zoom').click()")
                precondition(!enlarged && zoomItem?.title == "放大悬浮窗" && abs(panel.frame.width - compactWidth) < 1)
                print("OK enlarge/restore two-column layout, fold while enlarged, draft preserved")
                present(false)
                hostChanged(host(true))
                hostChanged(host(false))
                precondition(!island.presented)
                recordCount(123)
                precondition(island.simulatedPosts.last?["unread"] as? Int == 123)
                print("OK hidden counts, shared fold, timeout, drafts, manual visibility")
                print("Agent Mail Float integration passed")
                exit(0)
            } catch {print(error);exit(1)}
        }
    }
}
