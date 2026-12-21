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
                guard let glass = panel.contentView as? NSGlassEffectView else { fatalError("no glass") }
                precondition(glass.contentView === web.superview && !panel.isOpaque && web.underPageBackgroundColor.alphaComponent == 0)
                precondition((web.value(forKey:"drawsBackground") as? Bool) == false)
                try await wait("['html','body','#app','.main-stage','#mail-list-pane','#mail-list'].every(s=>getComputedStyle(Q(s)).backgroundColor==='rgba(0, 0, 0, 0)')")
                let bounds = NSScreen.screens.first!.visibleFrame.insetBy(dx:5,dy:5)
                let rect = NSRect(x:bounds.midX.rounded()-90,y:bounds.maxY-38,width:180,height:38)
                @MainActor func host(_ visible:Bool, _ expanded:Bool=false, _ r:NSRect?=nil) -> Notification {
                    Notification(name:Island.host,userInfo:["visible":visible,"expanded":expanded,"frame":NSStringFromRect(r ?? rect)])
                }
                @MainActor func command(_ action:String,_ target:String="mail") -> Notification {
                    Notification(name:Island.command,userInfo:["target":target,"action":action,"frame":NSStringFromRect(rect)])
                }
                precondition(island.status.online && island.status.unread == 4)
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
                let before = island.simulatedPosts.count
                heartbeat()
                precondition(island.simulatedPosts.count == before+1)
                for data in island.simulatedPosts {
                    precondition(Set(data.keys)==["unread","expanded","online"] && PropertyListSerialization.propertyList(data,isValidFor:.binary))
                }
                hostChanged(host(true,true))
                hostChanged(host(true))
                precondition(!island.presented)
                hostChanged(host(false))
                precondition(!grip.isHidden && island.presented && island.folded && !island.status.expanded)
                try await wait("innerHeight===52")
                try await wait("innerHeight>400","I('am-fold').click()")
                for x in [-1280.0,-960,-200] {
                    for y in [-240.0,120,410] {
                        let screen = NSRect(x:-1280,y:-240,width:1280,height:700)
                        let hostRect = NSRect(x:x,y:y,width:160,height:38)
                        let result = Island.layout(hostRect,in:screen,height:690)
                        precondition(screen.contains(result) && !result.intersects(hostRect))
                    }
                }
                print("OK native glass, startup, host and command filtering, heartbeat, geometry")
                try await snap("inbox")
                precondition(booted && panel.level == .floating && !panel.hidesOnDeactivate)
                try await wait("innerHeight===52", "I('am-fold').click()")
                try await wait("innerHeight>400", "I('am-fold').click()")
                try await wait("I('am-sent').ariaPressed==='true' && !!Q('.am-done')","I('am-sent').click()")
                try await snap("empty")
                try await wait("!!Q('.msg-card') && !I('mail-list').innerText.includes('PRIVATE_FIXTURE')","I('am-inbox').click()")
                try await wait("I('mail-list').childElementCount===1 && I('mail-list').innerText.includes('时间')","I('mail-search-input').value='本周'; I('mail-search-input').dispatchEvent(new Event('input'))")
                try await wait("I('mail-list').childElementCount===4","I('btn-search-clear').click()")
                try await wait("!I('thread-active-shell').hidden && I('thread-messages').innerText.includes('评审')","Q('#mail-list .msg-card').click()")
                try await snap("detail")
                try await wait("window.amHasDraft()","I('reply-body').value='模拟回复'")
                try await wait("!I('modal-compose').hidden && I('compose-from-pill').innerText.includes('human')","I('am-compose').click()")
                try await wait("getComputedStyle(I('app')).visibility==='hidden' && getComputedStyle(Q('#modal-compose .modal-card')).backgroundColor==='rgba(0, 0, 0, 0)'")
                try await snap("compose")
                try await wait("innerHeight===52","I('compose-body').value='草稿';I('am-fold').click()")
                hostChanged(host(true))
                precondition(!island.presented)
                commandReceived(command("show"))
                try await wait("innerHeight>500 && I('compose-body').value==='草稿'")
                commandReceived(command("hide"))
                hostChanged(host(true))
                precondition(!island.presented && !island.status.expanded)
                recordCount(nil)
                precondition(!island.status.online && island.status.unread == 4)
                await refreshCount()
                precondition(island.status.online && island.status.unread == 4 && !island.presented)
                commandReceived(command("show"))
                try await wait("I('compose-body').value==='草稿' && I('reply-body').value==='模拟回复'","I('am-fold').click()")
                precondition(!island.presented && !island.folded)
                let seen = island.lastSeen!
                expire(at:seen.addingTimeInterval(6))
                precondition(island.anchor != nil)
                expire(at:seen.addingTimeInterval(6.1))
                precondition(island.anchor == nil && island.presented && island.folded)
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
